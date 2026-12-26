"""Contract cells for #4651 Part B's snapshot-only preview.

The first preview slice accepts an operator-named, already-frozen SQLite
snapshot.  It must never open a live store, or create SQLite sidecars beside
the snapshot.  All stores below are disposable fixtures.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL_PATH = REPO_ROOT / "src" / "engram" / "tools" / "engram-repair-embeddings.py"


def load_tool():
    spec = importlib.util.spec_from_file_location("repair_embeddings_preview", TOOL_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


SCHEMA = """
CREATE TABLE nodes (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    claim TEXT,
    source_title TEXT,
    predicted_event TEXT,
    recall_summary TEXT,
    recall_keywords TEXT,
    metadata TEXT,
    embedding TEXT,
    is_current INTEGER NOT NULL
);
CREATE TABLE vec_nodes (node_id TEXT PRIMARY KEY, embedding BLOB);
"""


def make_snapshot(path: Path, rows: list[tuple[str, str, int]], *, wal_header: bool = False) -> Path:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        for node_id, claim, is_current in rows:
            conn.execute(
                "INSERT INTO nodes (id, type, claim, metadata, embedding, is_current) VALUES (?, 'observation', ?, '{}', NULL, ?)",
                (node_id, claim, is_current),
            )
        conn.commit()
        if wal_header:
            assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
    finally:
        conn.close()
    return path


def home_with_live_store(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    make_snapshot(home / "knowledge.db", [("live", "not the snapshot", 1)])
    return home


def sidecars(path: Path) -> set[str]:
    return {entry.name for entry in path.parent.iterdir() if entry.name.startswith(path.name + "-")}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


_ENCODER_ATTEMPTS = "ENCODER_IMPORT_ATTEMPTS="


def guarded_preview_cli(tool_path: Path, snapshot: Path, home: Path):
    """Run the real CLI while recording and blocking every encoder-stack import."""
    env = os.environ | {"ENGRAM_HOME": str(home)}
    source_root = str(REPO_ROOT / "src" / "engram")
    env["PYTHONPATH"] = source_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    bootstrap = r'''
import builtins
import json
import runpy
import sys

tool_path, snapshot = sys.argv[1:]
blocked = {"torch", "sentence_transformers", "transformers", "onnxruntime", "fastembed", "tokenizers"}
attempts = []
real_import = builtins.__import__

def guarded_import(name, *args, **kwargs):
    if name.split(".", 1)[0] in blocked:
        attempts.append(name)
        raise ImportError("encoder stack imports are forbidden in preview")
    return real_import(name, *args, **kwargs)

builtins.__import__ = guarded_import
exit_code = 1
try:
    sys.argv = [tool_path, "--snapshot", snapshot]
    try:
        runpy.run_path(tool_path, run_name="__main__")
    except SystemExit as exc:
        exit_code = 0 if exc.code is None else int(exc.code)
finally:
    print("ENCODER_IMPORT_ATTEMPTS=" + json.dumps(attempts), file=sys.stderr)
if attempts:
    raise SystemExit(97)
raise SystemExit(exit_code)
'''
    completed = subprocess.run(
        [sys.executable, "-c", bootstrap, str(tool_path), str(snapshot)],
        env=env, text=True, capture_output=True, check=False,
    )
    markers = [line for line in completed.stderr.splitlines() if line.startswith(_ENCODER_ATTEMPTS)]
    assert len(markers) == 1, completed.stderr
    return completed, json.loads(markers[0].removeprefix(_ENCODER_ATTEMPTS))


def test_preview_inventory_is_snapshot_scoped_and_excludes_historical(tmp_path):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot = make_snapshot(
        tmp_path / "release-copy.db",
        [("z", "last", 1), ("historical", "do not include", 0), ("a", "first", 1)],
    )
    before_hash = sha256(snapshot)
    before_sidecars = sidecars(snapshot)
    live_before = sha256(home / "knowledge.db")

    result = tool.preview_snapshot(snapshot, home)

    assert result.eligible == (
        ("a", sha256_text("first")),
        ("z", sha256_text("last")),
    )
    assert result.current_scanned == 2
    assert result.historical == 1
    assert result.snapshot == {"path": str(snapshot.resolve()), "bytes": snapshot.stat().st_size, "sha256": sha256(snapshot)}
    assert result.description == "Counts describe the named snapshot, not the live store now."
    assert sha256(snapshot) == before_hash
    assert sidecars(snapshot) == before_sidecars
    assert sha256(home / "knowledge.db") == live_before


def test_cli_preview_never_attempts_encoder_imports_and_detects_a_swallowed_wrong_build(tmp_path):
    home = home_with_live_store(tmp_path)
    snapshot = make_snapshot(tmp_path / "release-copy.db", [("node", "text", 1)])

    completed, attempts = guarded_preview_cli(TOOL_PATH, snapshot, home)

    assert completed.returncode == 0, completed.stderr
    assert attempts == []
    assert json.loads(completed.stdout)["eligible"] == 1

    wrong_tools = tmp_path / "wrong-build" / "tools"
    wrong_tools.mkdir(parents=True)
    wrong_tool = wrong_tools / TOOL_PATH.name
    source = TOOL_PATH.read_text(encoding="utf-8")
    marker = "import argparse\n"
    assert source.count(marker) == 1
    wrong_tool.write_text(
        source.replace(
            marker,
            marker + "try:\n    import sentence_transformers\nexcept ImportError:\n    pass\n",
        ),
        encoding="utf-8",
    )
    shutil.copy2(TOOL_PATH.with_name("_embedding_repair_inventory.py"), wrong_tools)

    wrong, wrong_attempts = guarded_preview_cli(wrong_tool, snapshot, home)

    assert wrong.returncode == 97
    assert wrong_attempts == ["sentence_transformers"]


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.mark.parametrize("kind", ["path", "symlink", "hardlink"])
def test_preview_refuses_the_live_store_and_all_aliases(tmp_path, kind):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    live = home / "knowledge.db"
    if kind == "path":
        input_path = live
    elif kind == "symlink":
        input_path = tmp_path / "live-link.db"
        input_path.symlink_to(live)
    else:
        input_path = tmp_path / "live-hardlink.db"
        os.link(live, input_path)

    with pytest.raises(tool.PreviewRefused, match="live store"):
        tool.preview_snapshot(input_path, home)


@pytest.mark.parametrize("suffix", ["-wal", "-journal"])
def test_preview_rejects_nonempty_hot_sidecars_without_opening_or_creating_sidecars(tmp_path, suffix):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot = make_snapshot(tmp_path / "release-copy.db", [("a", "first", 1)])
    sidecar = Path(str(snapshot) + suffix)
    sidecar.write_bytes(b"hot sidecar bytes")
    before = sidecars(snapshot)
    before_hash = sha256(snapshot)

    with pytest.raises(tool.PreviewRefused, match=f"non-empty {suffix}"):
        tool.preview_snapshot(snapshot, home)

    assert sidecars(snapshot) == before
    assert sha256(snapshot) == before_hash


def test_preview_wal_header_copy_creates_no_sidecars(tmp_path):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot = make_snapshot(tmp_path / "release-copy.db", [("a", "first", 1)], wal_header=True)
    before = sidecars(snapshot)
    before_hash = sha256(snapshot)

    tool.preview_snapshot(snapshot, home)

    assert sidecars(snapshot) == before
    assert sha256(snapshot) == before_hash


def test_preview_refuses_a_vectorless_dump_instead_of_calling_it_empty(tmp_path):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot = tmp_path / "stripped.db"
    conn = sqlite3.connect(snapshot)
    try:
        conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, claim TEXT, is_current INTEGER NOT NULL)")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(tool.PreviewRefused, match="vector-bearing schema"):
        tool.preview_snapshot(snapshot, home)


def test_preview_refuses_missing_vec_nodes_on_an_otherwise_valid_nodes_schema(tmp_path):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot = make_snapshot(tmp_path / "missing-vec.db", [("node", "text", 1)])
    conn = sqlite3.connect(snapshot)
    try:
        conn.execute("DROP TABLE vec_nodes")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(tool.PreviewRefused, match="vector-bearing schema"):
        tool.preview_snapshot(snapshot, home)


def test_preview_refuses_a_nodes_view_with_the_required_column_names(tmp_path):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot = tmp_path / "nodes-view.db"
    conn = sqlite3.connect(snapshot)
    try:
        conn.executescript(SCHEMA.replace("CREATE TABLE nodes", "CREATE TABLE node_source", 1))
        conn.execute("CREATE VIEW nodes AS SELECT * FROM node_source")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(tool.PreviewRefused, match="vector-bearing schema"):
        tool.preview_snapshot(snapshot, home)


def test_preview_refuses_a_corrupt_snapshot_instead_of_calling_it_empty(tmp_path):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot = tmp_path / "corrupt.db"
    snapshot.write_bytes(b"not sqlite")

    with pytest.raises(tool.PreviewRefused, match="schema or integrity|cannot read"):
        tool.preview_snapshot(snapshot, home)


def test_preview_refuses_an_integrity_check_failure_in_an_otherwise_readable_snapshot(tmp_path, monkeypatch):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot = make_snapshot(tmp_path / "constraint-violation.db", [("node", "text", 1)])
    conn = sqlite3.connect(snapshot)
    try:
        conn.execute("CREATE TABLE integrity_probe (value INTEGER CHECK (value > 0))")
        conn.execute("PRAGMA ignore_check_constraints = ON")
        conn.execute("INSERT INTO integrity_probe VALUES (0)")
        conn.commit()
    finally:
        conn.close()

    with sqlite3.connect(snapshot) as readable:
        assert readable.execute("SELECT value FROM integrity_probe").fetchall() == [(0,)]

    real_connect = tool.sqlite3.connect

    class IntegrityFailureConnection:
        def __init__(self, connection):
            self._connection = connection

        def execute(self, statement, *args, **kwargs):
            if statement == "PRAGMA integrity_check":
                return type("Result", (), {"fetchall": lambda self: [("CHECK constraint failed",)]})()
            return self._connection.execute(statement, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._connection, name)

    monkeypatch.setattr(
        tool.sqlite3,
        "connect",
        lambda *args, **kwargs: IntegrityFailureConnection(real_connect(*args, **kwargs)),
    )
    with pytest.raises(tool.PreviewRefused, match="integrity_check"):
        tool.preview_snapshot(snapshot, home)


def test_apply_is_explicitly_refused_even_with_otherwise_complete_arguments(tmp_path):
    tool = load_tool()
    with pytest.raises(SystemExit):
        tool.parse_args(["--apply", "--snapshot", str(tmp_path / "x.db")])


def test_private_manifest_is_versioned_and_excludes_claim_text_and_vectors(tmp_path):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot = make_snapshot(tmp_path / "release-copy.db", [("node", "private claim text", 1)])
    private = tmp_path.parent / f"{tmp_path.name}-private"
    private.mkdir(mode=0o700)

    manifest = tool.write_private_manifest(tool.preview_snapshot(snapshot, home), private / "preview.json", home)

    raw = manifest.read_text(encoding="utf-8")
    record = __import__("json").loads(raw)
    assert manifest.stat().st_mode & 0o777 == 0o600
    assert record["version"] == 1
    assert set(("target", "route", "epoch", "runtime", "recipe", "snapshot", "eligible")) <= set(record)
    assert record["eligible"] == [{"id": "node", "recipe_sha256": sha256_text("private claim text")}]
    assert "private claim text" not in raw
    assert '"claim"' not in raw
    assert '"vector"' not in raw


def test_manifest_retains_private_exclusion_ids_and_reasons_but_public_result_only_has_counts(tmp_path):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot = make_snapshot(
        tmp_path / "release-copy.db",
        [("eligible-secret", "usable", 1), ("excluded-secret", "historical", 0)],
    )
    private = tmp_path.parent / f"{tmp_path.name}-private"
    private.mkdir(mode=0o700)
    preview = tool.preview_snapshot(snapshot, home)
    manifest = tool.write_private_manifest(preview, private / "preview.json", home)

    assert json.loads(manifest.read_text())["excluded"] == [{"id": "excluded-secret", "reason": "historical"}]
    public = json.dumps(tool._public_result(preview), sort_keys=True)
    assert "excluded-secret" not in public
    assert "eligible-secret" not in public


def test_manifest_refuses_snapshot_and_live_sidecars_and_store_directory_aliases(tmp_path):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot = make_snapshot(tmp_path / "release-copy.db", [("node", "text", 1)])
    preview = tool.preview_snapshot(snapshot, home)
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    snapshot_dir_alias = tmp_path / "snapshot-dir-alias"
    snapshot_dir_alias.symlink_to(tmp_path, target_is_directory=True)
    home_dir_alias = tmp_path / "home-dir-alias"
    home_dir_alias.symlink_to(home, target_is_directory=True)

    for destination in (
        snapshot,
        Path(str(snapshot) + "-wal"),
        home / "knowledge.db",
        Path(str(home / "knowledge.db") + "-shm"),
        snapshot_dir_alias / "manifest.json",
        home_dir_alias / "manifest.json",
    ):
        with pytest.raises(tool.PreviewRefused):
            tool.write_private_manifest(preview, destination, home)


def test_manifest_refuses_a_portable_samefile_alias_of_the_live_store_directory(tmp_path, monkeypatch):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot_dir = tmp_path / "snapshot-store"
    snapshot_dir.mkdir()
    snapshot = make_snapshot(snapshot_dir / "release-copy.db", [("node", "text", 1)])
    preview = tool.preview_snapshot(snapshot, home)
    alias = tmp_path / "case-alias"
    alias.mkdir(mode=0o700)
    original_samefile = os.path.samefile

    def samefile_with_controlled_alias(left, right):
        if {Path(left).name, Path(right).name} == {"case-alias", "home"}:
            return True
        return original_samefile(left, right)

    monkeypatch.setattr(tool.os.path, "samefile", samefile_with_controlled_alias)
    with pytest.raises(tool.PreviewRefused, match="distinct"):
        tool.write_private_manifest(preview, alias / "preview.json", home)


def test_manifest_refuses_case_insensitive_spelling_of_live_home_when_supported(tmp_path):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    home.chmod(0o700)
    snapshot_dir = tmp_path / "snapshot-store"
    snapshot_dir.mkdir()
    snapshot = make_snapshot(snapshot_dir / "release-copy.db", [("node", "text", 1)])
    preview = tool.preview_snapshot(snapshot, home)
    upper_home = tmp_path / "HOME"
    if not upper_home.exists() or not os.path.samefile(home, upper_home):
        pytest.skip("volume is case-sensitive")

    with pytest.raises(tool.PreviewRefused, match="distinct|sidecar"):
        tool.write_private_manifest(preview, upper_home / "knowledge.db-wal", home)


def test_manifest_refuses_resolved_target_directory_of_a_symlinked_live_store(tmp_path):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    target_dir = tmp_path / "live-target"
    target_dir.mkdir(mode=0o700)
    target_dir.chmod(0o700)
    target = make_snapshot(target_dir / "target.db", [("live", "target", 1)])
    (home / "knowledge.db").unlink()
    (home / "knowledge.db").symlink_to(target)
    snapshot_dir = tmp_path / "snapshot-store"
    snapshot_dir.mkdir()
    snapshot = make_snapshot(snapshot_dir / "release-copy.db", [("node", "text", 1)])
    preview = tool.preview_snapshot(snapshot, home)

    with pytest.raises(tool.PreviewRefused, match="distinct"):
        tool.write_private_manifest(preview, target_dir / "preview.json", home)


def test_manifest_refuses_existing_or_relative_output_and_nonprivate_directory(tmp_path):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot_dir = tmp_path / "snapshot-store"
    snapshot_dir.mkdir()
    snapshot = make_snapshot(snapshot_dir / "release-copy.db", [("node", "text", 1)])
    preview = tool.preview_snapshot(snapshot, home)
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    private.chmod(0o700)
    manifest = private / "preview.json"
    tool.write_private_manifest(preview, manifest, home)
    original = manifest.read_bytes()

    with pytest.raises(tool.PreviewRefused, match="replace"):
        tool.write_private_manifest(preview, manifest, home)
    assert manifest.read_bytes() == original
    with pytest.raises(tool.PreviewRefused, match="absolute"):
        tool.write_private_manifest(preview, Path("relative-preview.json"), home)

    public = tmp_path / "public"
    public.mkdir(mode=0o755)
    public.chmod(0o755)
    with pytest.raises(tool.PreviewRefused, match="private"):
        tool.write_private_manifest(preview, public / "preview.json", home)


def test_preview_refuses_when_snapshot_changes_during_the_read(tmp_path, monkeypatch):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot = make_snapshot(tmp_path / "release-copy.db", [("node", "text", 1)])

    def mutating_recipe():
        def recipe(conn, node_id):
            bytes_before = bytearray(snapshot.read_bytes())
            bytes_before[-1] ^= 1
            snapshot.write_bytes(bytes_before)
            return "text", sha256_text("text")
        return recipe

    monkeypatch.setattr(tool, "_canonical_recipe", mutating_recipe)
    before_hash = sha256(snapshot)
    before_size = snapshot.stat().st_size
    with pytest.raises(tool.PreviewRefused, match="changed while it was read"):
        tool.preview_snapshot(snapshot, home)
    assert snapshot.stat().st_size == before_size
    assert sha256(snapshot) != before_hash


def test_preview_accepts_a_real_vec0_snapshot(tmp_path):
    sqlite_vec = pytest.importorskip("sqlite_vec")
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot = tmp_path / "real-vec0.db"
    conn = sqlite3.connect(snapshot)
    try:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.executescript(
            SCHEMA.replace(
                "CREATE TABLE vec_nodes (node_id TEXT PRIMARY KEY, embedding BLOB);",
                """CREATE VIRTUAL TABLE vec_nodes USING vec0(
                    node_id TEXT PRIMARY KEY,
                    embedding float[384] distance_metric=cosine
                );""",
            )
        )
        conn.execute(
            "INSERT INTO nodes (id, type, claim, metadata, embedding, is_current) VALUES ('node', 'observation', 'text', '{}', NULL, 1)"
        )
        conn.commit()
    finally:
        conn.close()

    assert tool.preview_snapshot(snapshot, home).eligible == (("node", sha256_text("text")),)


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_cli_default_and_explicit_dry_run_make_no_artifact_or_store_change(tmp_path, extra):
    home = home_with_live_store(tmp_path)
    snapshot = make_snapshot(tmp_path / "release-copy.db", [("node", "text", 1)])
    snapshot_before = sha256(snapshot)
    live_before = sha256(home / "knowledge.db")
    home_entries_before = sorted(entry.name for entry in home.iterdir())
    env = os.environ | {"ENGRAM_HOME": str(home)}
    completed = subprocess.run(
        [sys.executable, str(TOOL_PATH), "--snapshot", str(snapshot), *extra],
        env=env, text=True, capture_output=True, check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert "manifest" not in json.loads(completed.stdout)
    assert sha256(snapshot) == snapshot_before
    assert sha256(home / "knowledge.db") == live_before
    assert sorted(entry.name for entry in home.iterdir()) == home_entries_before
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["home", "release-copy.db"]


def test_cli_refuses_a_missing_snapshot_without_creating_it_or_sidecars(tmp_path):
    home = home_with_live_store(tmp_path)
    missing = tmp_path / "missing-release-copy.db"
    env = os.environ | {"ENGRAM_HOME": str(home)}

    completed = subprocess.run(
        [sys.executable, str(TOOL_PATH), "--snapshot", str(missing)],
        env=env, text=True, capture_output=True, check=False,
    )

    assert completed.returncode == 2
    assert completed.stdout == ""
    assert "refused:" in completed.stderr
    assert not missing.exists()
    assert not Path(str(missing) + "-wal").exists()
    assert not Path(str(missing) + "-shm").exists()
    assert not Path(str(missing) + "-journal").exists()
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["home"]

    wrong_tools = tmp_path / "wrong-empty-success" / "tools"
    wrong_tools.mkdir(parents=True)
    wrong_tool = wrong_tools / TOOL_PATH.name
    source = TOOL_PATH.read_text(encoding="utf-8")
    marker = "    args = parse_args(argv)\n"
    assert source.count(marker) == 1
    wrong_tool.write_text(
        source.replace(
            marker,
            marker + "    if not args.snapshot.exists():\n        print(json.dumps({'eligible': 0}))\n        return 0\n",
        ),
        encoding="utf-8",
    )
    shutil.copy2(TOOL_PATH.with_name("_embedding_repair_inventory.py"), wrong_tools)

    wrong, wrong_attempts = guarded_preview_cli(wrong_tool, missing, home)

    assert wrong.returncode == 0
    assert wrong_attempts == []
    assert json.loads(wrong.stdout) == {"eligible": 0}


def test_cli_has_no_engram_home_override_and_refuses_apply_before_writing(tmp_path):
    home = home_with_live_store(tmp_path)
    snapshot = make_snapshot(tmp_path / "release-copy.db", [("node", "text", 1)])
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    env = os.environ | {"ENGRAM_HOME": str(home)}
    completed = subprocess.run(
        [sys.executable, str(TOOL_PATH), "--apply", "--snapshot", str(snapshot), "--manifest", str(private / "preview.json")],
        env=env, text=True, capture_output=True, check=False,
    )

    assert completed.returncode == 2
    assert "--apply" in completed.stderr
    assert not (private / "preview.json").exists()
    with pytest.raises(SystemExit):
        load_tool().parse_args(["--engram-home", str(home), "--snapshot", str(snapshot)])
