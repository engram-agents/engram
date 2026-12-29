"""bootstrap.py seeds directly, and never beside a live owner (#5473, part of #2652).

Contract (written before the implementation):
  * The seeds are written by this process, whatever `engramd.creates_via_owner` says.
  * Bootstrap holds the store-maintenance lock of its store while it backs up, links and seeds. A held lock is
    refused with that lock's exit status, before any backup, link or seed, and frees nothing it does not hold.
  * Creating a missing home directory is the only act before the lock.
  * The lock is free again when seeding is over, also when seeding failed.
  * The check for an existing agent is made again under the lock.
  * While it seeds, an owner of the store does not start.

Every run uses a temporary HOME and ENGRAM_HOME. The plugin directory the cells run from is a copy of bootstrap.py
beside links to the other source files, plus a `plugin.json`, so the plugin links are made as in an install.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from _owner_platform import requires_linux_owner
from _s43_harness import env

__all__ = ["env"]

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC = REPO_ROOT / "src" / "engram"
REFUSED_EXIT = 6  # the store-maintenance refusal's exit status
REFUSED = "[bootstrap] REFUSED:"
SAID = "no memory was seeded and no file was replaced"
USER_MD = b"my own instructions\n"


@pytest.fixture(scope="module")
def plugin(tmp_path_factory) -> Path:
    """A plugin-shaped directory: bootstrap.py copied (it takes its own directory as the plugin root), the rest
    linked, and a plugin.json."""
    root = tmp_path_factory.mktemp("plugin")
    for entry in SRC.iterdir():
        if entry.name not in ("bootstrap.py", "plugin.json", "__pycache__"):
            (root / entry.name).symlink_to(entry)
    shutil.copy2(SRC / "bootstrap.py", root / "bootstrap.py")
    (root / "plugin.json").write_text("{}", encoding="utf-8")
    return root


def _environ(base: Path, home: Path, **extra) -> dict:
    out = dict(os.environ)
    for key in ("ENGRAM_BOOTSTRAP", "FORCE", "FORCE_RESEED_EMPTY", "ENGRAM_BOOTSTRAP_SKIP_SYMLINKS"):
        out.pop(key, None)
    out.update({
        "HOME": str(base), "ENGRAM_HOME": str(home), "CLAUDE_HOME": str(base / ".claude"),
        "CODEX_HOME": str(base / ".codex"), "ALPHA_DIR": str(REPO_ROOT), "ALPHA_TEMPLATES_DIR": str(SRC / "templates"),
        "PYTHON_BIN": sys.executable, "TARGET": "claude", "ENGRAM_NO_EMBEDDINGS": "1", "ENGRAM_NO_POLARITY": "1",
        "PYTHONDONTWRITEBYTECODE": "1", **extra,
    })
    return out


def _run(plugin: Path, base: Path, home: Path, *args, **extra):
    return subprocess.run([sys.executable, str(plugin / "bootstrap.py"), *args], env=_environ(base, home, **extra),
                          capture_output=True, text=True, timeout=120)


def _graph(home: Path) -> "tuple[list, list]":
    """The seeded nodes and edges, without the timestamps."""
    conn = sqlite3.connect(f"{(home / 'knowledge.db').as_uri()}?mode=ro", uri=True)
    try:
        nodes = conn.execute("SELECT id, type, claim, status, confidence, logical_chain, metadata, importance_base "
                             "FROM nodes ORDER BY id").fetchall()
        edges = conn.execute("SELECT source_id, target_id, relation FROM edges ORDER BY 1, 2, 3").fetchall()
    finally:
        conn.close()
    return nodes, edges


def _listing(root: Path) -> list:
    """Every entry under `root`, with a file's bytes and a link's target."""
    out = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            out.append((str(path.relative_to(root)), "link", os.readlink(path)))
        elif path.is_file():
            out.append((str(path.relative_to(root)), "file", path.read_bytes()))
        else:
            out.append((str(path.relative_to(root)), "other", None))
    return out


def _flag_on(home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.json").write_text(json.dumps({"engramd": {"creates_via_owner": True}}), encoding="utf-8")


def _user_claude_md(base: Path) -> Path:
    md = base / ".claude" / "CLAUDE.md"
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_bytes(USER_MD)
    return md


@contextlib.contextmanager
def _held(home: Path):
    """The store's maintenance lock, held under the role `owner` by this process."""
    import engram_core

    home.mkdir(parents=True, exist_ok=True)
    fd = engram_core.acquire_store_maint_lock(str(home / "knowledge.db"), engram_core.STORE_MAINT_OWNER_ROLE)
    try:
        yield
    finally:
        engram_core.release_store_maint_lock(fd)


def _assert_refused(run) -> None:
    assert run.returncode == REFUSED_EXIT, (run.returncode, run.stdout, run.stderr)
    lines = run.stderr.splitlines()
    [at] = [n for n, line in enumerate(lines) if line.startswith(REFUSED)]
    assert SAID in lines[at], lines[at]
    said = "\n".join(lines[at:])
    assert "held for maintenance" in said and "stop:" in said and "start:" in said, said
    assert "nothing was created" not in said, said
    assert "Creating seed graph" not in run.stdout and "saved " not in run.stdout, run.stdout


# --- direct -----------------------------------------------------------------------------------------------------


def test_with_the_flag_on_and_no_owner_the_seed_graph_is_the_same(plugin, tmp_path):
    """Wrong build: bootstrap back on the server wrappers, which then ask an owner that is not there."""
    graphs = []
    for name, flag in (("off", False), ("on", True)):
        base = tmp_path / name
        home = base / ".engram"
        home.mkdir(parents=True)
        if flag:
            _flag_on(home)
        run = _run(plugin, base, home)
        assert run.returncode == 0, run.stdout + run.stderr
        graphs.append(_graph(home))
    assert graphs[0] == graphs[1]
    nodes, edges = graphs[1]
    assert sorted(n[1] for n in nodes) == ["axiom"] * 3 + ["definition"] * 2 + ["goal"], nodes
    assert len(edges) == 2 and {e[2] for e in edges} == {"about"}, edges


def test_control_a_first_install_into_a_missing_home_gives_the_full_seed_graph(plugin, tmp_path):
    """Green on the base. Wrong build: the lock taken before the directory is made."""
    home = tmp_path / "not" / "there" / ".engram"
    run = _run(plugin, tmp_path, home)
    assert run.returncode == 0, run.stdout + run.stderr
    nodes, edges = _graph(home)
    assert len(nodes) == 6 and len(edges) == 2, (nodes, edges)
    assert (home / "tools").is_symlink() and (home / "hooks").is_symlink(), "the plugin links are made"


# --- never beside a live owner ----------------------------------------------------------------------------------


def test_a_held_lock_is_refused_before_any_backup_link_or_seed(plugin, tmp_path):
    """The reachable case: `knowledge.db` moved aside while its owner runs. Wrong builds: the lock not taken; taken
    after the backups."""
    home = tmp_path / ".engram"
    md = _user_claude_md(tmp_path)
    with _held(home):
        before = _listing(home)
        run = _run(plugin, tmp_path, home, "--force")
        _assert_refused(run)
        assert _listing(home) == before
    assert md.read_bytes() == USER_MD
    assert [p.name for p in md.parent.iterdir()] == ["CLAUDE.md"], "a backup was written"
    assert not (home / "knowledge.db").exists()


def test_an_empty_store_with_force_is_refused_while_the_lock_is_held(plugin, tmp_path):
    home = tmp_path / ".engram"
    with _held(home):
        sqlite3.connect(str(home / "knowledge.db")).close()
        run = _run(plugin, tmp_path, home, FORCE="1")
        _assert_refused(run)
    conn = sqlite3.connect(str(home / "knowledge.db"))
    try:
        assert conn.execute("SELECT name FROM sqlite_master").fetchall() == []
    finally:
        conn.close()


def _unusable(run, home: Path) -> str:
    """The refusal of a run whose lock cannot be used at all; nothing seeded."""
    assert run.returncode == REFUSED_EXIT, (run.returncode, run.stdout, run.stderr)
    assert REFUSED in run.stderr and SAID in run.stderr, run.stderr
    assert "stop:" not in run.stderr and "Creating seed graph" not in run.stdout, run.stdout + run.stderr
    assert not (home / "knowledge.db").exists()
    return run.stderr


def test_a_planted_lock_path_is_refused(plugin, tmp_path):
    """Wrong builds: another exit code for a lock that cannot be used; seeding without the lock."""
    home = tmp_path / ".engram"
    home.mkdir()
    planted = home / "knowledge.db.maint.lockdir"
    planted.write_text("not a directory", encoding="utf-8")
    before = _listing(home)
    said = _unusable(_run(plugin, tmp_path, home), home)
    assert "Fix or remove that path" in said, said
    assert _listing(home) == before


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root writes to a read-only directory")
def test_a_read_only_home_is_told_to_make_it_writable(plugin, tmp_path):
    """Wrong build: the shared text for report tools, which says to run on a copy of the store."""
    home = tmp_path / ".engram"
    home.mkdir()
    home.chmod(0o555)
    try:
        said = _unusable(_run(plugin, tmp_path, home), home)
        assert f"Make {home} writable" in said, said
        assert "report" not in said and "copy the store" not in said, said
        assert _listing(home) == []
    finally:
        home.chmod(0o755)


@requires_linux_owner
def test_a_running_owner_whose_store_was_moved_aside_refuses_bootstrap(plugin, tmp_path, env):
    """A real owner in this process, not a bare lock."""
    env.arm()
    home = env.home
    with env.owner():
        for suffix in ("", "-wal", "-shm"):
            if (home / f"knowledge.db{suffix}").exists():
                (home / f"knowledge.db{suffix}").rename(home / f"moved.db{suffix}")
        run = _run(plugin, tmp_path, home)
        _assert_refused(run)
        assert not (home / "knowledge.db").exists() and not (home / "tools").is_symlink()


# --- released, and held against an owner ------------------------------------------------------------------------

#: Runs bootstrap's main() in one process, so that "free" is asked while that process still lives: a lock that is
#: never released would be seen. argv: plugin directory, mode. Prints one JSON line last.
_DRIVER = r"""
import json, subprocess, sys
sys.path.insert(0, sys.argv[1])
plugin_dir, mode = sys.argv[1], sys.argv[2]
sys.argv = ["bootstrap.py"] + (["--force"] if mode == "seeded_meanwhile" else [])
import bootstrap
import engram_core as core

db = str(bootstrap.ENGRAM_HOME / "knowledge.db")
out = {"held_while_seeding": [], "owner_start": None, "raised": None}


def free():
    try:
        fd = core.acquire_store_maint_lock(db, "cell")
    except core.StoreMaintLockError:
        return False
    core.release_store_maint_lock(fd)
    return True


OWNER = '''
import sys
sys.path.insert(0, sys.argv[1])
import engramd_owner as eo
owner = eo.EngramdOwner(sys.argv[2])
try:
    owner.start(install_signal_handlers=False)
except Exception as exc:
    print(type(exc).__name__)
else:
    owner.stop()
    print("started")
'''

stamp, stamps = core._stamp_new_node, []


def watched(*a, **k):
    stamps.append(True)
    out["held_while_seeding"].append(not free())
    if mode == "owner_start" and len(stamps) == 1:
        a[0].commit()  # let the owner read the schema, as it would between two seeds
        out["owner_start"] = subprocess.run(
            [sys.executable, "-c", OWNER, plugin_dir, str(bootstrap.ENGRAM_HOME)], capture_output=True,
            text=True, timeout=60).stdout.strip()
    if mode == "fail_seeding" and len(stamps) == 3:
        raise RuntimeError("cell: seeding fails in the middle")
    return stamp(*a, **k)


core._stamp_new_node = watched
if mode == "seeded_meanwhile":
    hold = bootstrap._hold_store

    def seeded_first(db_path):
        import os
        os.environ["ENGRAM_BOOTSTRAP"] = "1"
        try:
            bootstrap.create_seed_graph()  # another run seeds between the first check and the lock
        finally:
            os.environ.pop("ENGRAM_BOOTSTRAP", None)
        return hold(db_path)

    bootstrap._hold_store = seeded_first
if mode == "fail_backup":
    def broken(*a, **k):
        raise SystemExit("cell: a backup cannot be written")
    bootstrap.fg.save_backups = broken
try:
    bootstrap.main()
except BaseException as exc:
    out["raised"] = str(exc)
out["seeds"] = len(stamps)
out["free_after"] = free()
print(json.dumps(out))
"""


def _drive(plugin: Path, base: Path, mode: str) -> dict:
    home = base / ".engram"
    home.mkdir(parents=True, exist_ok=True)
    run = subprocess.run([sys.executable, "-c", _DRIVER, str(plugin), mode], env=_environ(base, home),
                         capture_output=True, text=True, timeout=180)
    assert run.returncode == 0, run.stdout + run.stderr
    return json.loads(run.stdout.splitlines()[-1])


@pytest.mark.parametrize("mode", ["good", "fail_seeding", "fail_backup"])
def test_the_lock_is_free_after_seeding_also_when_it_failed(plugin, tmp_path, mode):
    """Wrong builds: not released on failure; never released."""
    out = _drive(plugin, tmp_path, mode)
    assert out["free_after"] is True, out
    assert out["seeds"] == {"good": 6, "fail_seeding": 3, "fail_backup": 0}[mode], out
    assert (out["raised"] is None) == (mode == "good"), out


def test_a_store_seeded_between_the_check_and_the_lock_is_refused(plugin, tmp_path):
    """Wrong build: the existing-agent check made only before the lock."""
    md = _user_claude_md(tmp_path)
    out = _drive(plugin, tmp_path, "seeded_meanwhile")
    home = tmp_path / ".engram"
    assert "already exists" in (out["raised"] or "") and "(6 nodes)" in out["raised"], out
    assert out["seeds"] == 6 and len(_graph(home)[0]) == 6, out
    assert md.read_bytes() == USER_MD and [p.name for p in md.parent.iterdir()] == ["CLAUDE.md"], "a backup"
    assert not (home / "tools").is_symlink() and not (home / "hooks").is_symlink(), "a plugin link"
    assert out["free_after"] is True, out


def test_a_forced_run_on_an_empty_store_says_so_once(plugin, tmp_path):
    """Wrong build: the notice printed by both checks."""
    home = tmp_path / ".engram"
    home.mkdir()
    sqlite3.connect(str(home / "knowledge.db")).close()
    run = _run(plugin, tmp_path, home, FORCE="1")
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.count("FORCE=1 on empty DB") == 1, run.stdout
    assert len(_graph(home)[0]) == 6


def test_the_lock_is_held_for_every_seed(plugin, tmp_path):
    """Wrong build: the lock not taken, or given up before the seeding."""
    out = _drive(plugin, tmp_path, "good")
    assert out["held_while_seeding"] == [True] * 6, out


@requires_linux_owner
def test_an_owner_does_not_start_while_bootstrap_seeds(plugin):
    with tempfile.TemporaryDirectory(prefix="bl-") as short:  # an owner's socket path has a length limit
        out = _drive(plugin, Path(short), "owner_start")
    assert out["owner_start"] == "OwnerStoreMaintenance", out
