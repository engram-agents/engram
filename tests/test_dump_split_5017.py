"""Tests for the split / join / read functions of the knowledge dump (#5017, PR A).

``split_dump`` cuts the single dump file into statement-aligned parts under a directory with a MANIFEST;
``join_dump`` / ``join_dump_from_git`` put them back byte for byte and refuse by name on any damage;
``read_committed_dump`` reads either committed layout. Real files and a real temp git repo; no git mocks.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys

import pytest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_TESTS_DIR))
import engram_backup  # noqa: E402

TRICKY = "line one;\nline two; ';\n' end"


def _build_db(path: str) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE nodes (
            id         TEXT PRIMARY KEY,
            claim      TEXT,
            note       TEXT,
            embedding  TEXT
        );
        CREATE TABLE edges (
            src TEXT,
            dst TEXT,
            relation TEXT
        );
        CREATE INDEX idx_edges_src ON edges(src);
        """
    )
    for i in range(40):
        conn.execute(
            "INSERT INTO nodes (id, claim, note) VALUES (?, ?, ?)",
            (f"n{i}", TRICKY if i % 5 == 0 else f"claim number {i} " + "x" * 60, "a\nb;\nc"),
        )
        conn.execute("INSERT INTO edges VALUES (?, ?, 'r')", (f"n{i}", f"n{(i + 1) % 40}"))
    conn.commit()
    conn.close()


@pytest.fixture
def dump(tmp_path):
    db = tmp_path / "k.db"
    _build_db(str(db))
    sql = tmp_path / "knowledge.sql"
    engram_backup.dump_stripped(str(db), str(sql))
    return sql


SMALL_CAP = 1500


def _split(sql, out, cap=SMALL_CAP):
    return engram_backup.split_dump(str(sql), str(out), cap_bytes=cap)


def _names(d):
    return sorted(n for n in os.listdir(d) if n.endswith(".sql"))


def _snapshot_tree(d):
    return {n: open(os.path.join(d, n), "rb").read() for n in sorted(os.listdir(d))}


# 1
def test_round_trip_exact(dump, tmp_path):
    out = tmp_path / "knowledge.sql.d"
    res = _split(dump, out)
    assert any("-2" in n for n in _names(out)), "cap too large: no table spans parts"
    assert engram_backup.join_dump(str(out)) == dump.read_bytes()
    assert res["bytes"] == dump.stat().st_size
    assert res["sha256"] == hashlib.sha256(dump.read_bytes()).hexdigest()
    assert res["parts"] == len(_names(out))
    assert res["largest_part"] <= SMALL_CAP
    # Every part opens on a statement keyword, never on the tail of a statement cut in two.
    for n in _names(out):
        body = (out / n).read_text(encoding="utf-8")
        if body.startswith(engram_backup.DUMP_MARKER_PREFIX):
            body = body.split("\n", 1)[1]
        assert re.match(r"(BEGIN|CREATE|INSERT|DELETE|COMMIT|PRAGMA)\b", body), (n, body[:40])
    assert "line one;\nline two;" in dump.read_text()  # a statement-ending-looking ";\n" inside a value


# 2
def test_every_part_ends_on_complete_statement(dump, tmp_path):
    out = tmp_path / "knowledge.sql.d"
    _split(dump, out)
    for n in _names(out):
        text = (out / n).read_text(encoding="utf-8")
        assert sqlite3.complete_statement(text), n


# 3
def test_deterministic(dump, tmp_path):
    a, b = tmp_path / "a" / "knowledge.sql.d", tmp_path / "b" / "knowledge.sql.d"
    _split(dump, a)
    _split(dump, b)
    assert _snapshot_tree(a) == _snapshot_tree(b)


# 4
def test_order_and_labels(dump, tmp_path):
    out = tmp_path / "knowledge.sql.d"
    _split(dump, out)
    names = _names(out)
    assert names[0] == "0000-head.sql"
    assert [n.split("-", 1)[0] for n in names] == [f"{i:04d}" for i in range(len(names))]
    text = dump.read_text()
    labels = [n[5:-4] for n in names]
    assert sum(1 for lb in labels if lb == "nodes") == 1
    assert sum(1 for lb in labels if lb == "edges") == 1
    assert "tail" in labels  # the DB has an index
    assert labels.index("tail") == len(labels) - 1 and labels[0] == "head"
    assert "nodes-2" in labels and "nodes-3" in labels
    assert (out / names[0]).read_text().startswith(engram_backup.DUMP_MARKER_PREFIX)
    assert "CREATE INDEX" in (out / names[labels.index("tail")]).read_text()
    assert text.count("CREATE TABLE") == 2 + text.count("CREATE TABLE sqlite_")


# 5
def test_oversize_statement_refused_old_dir_untouched(dump, tmp_path):
    out = tmp_path / "knowledge.sql.d"
    _split(dump, out)
    before = _snapshot_tree(out)
    with pytest.raises(engram_backup.DumpSplitError) as ei:
        _split(dump, out, cap=40)
    assert "head" in str(ei.value) or "nodes" in str(ei.value) or "edges" in str(ei.value)
    assert _snapshot_tree(out) == before
    assert [n for n in os.listdir(tmp_path) if n.startswith(".knowledge.sql.d.")] == []


def test_oversize_names_table_and_size(tmp_path):
    sql = tmp_path / "k.sql"
    sql.write_text("BEGIN TRANSACTION;\nCREATE TABLE big (a TEXT);\n"
                   "INSERT INTO \"big\" VALUES('" + "z" * 500 + "');\nCOMMIT;\n")
    with pytest.raises(engram_backup.DumpSplitError) as ei:
        _split(sql, tmp_path / "knowledge.sql.d", cap=200)
    assert "big" in str(ei.value)
    assert not (tmp_path / "knowledge.sql.d").exists()


# 6
def test_incomplete_final_statement(dump, tmp_path):
    cut = tmp_path / "cut.sql"
    data = dump.read_bytes()
    cut.write_bytes(data[: data.rindex(b"COMMIT;") + 3])  # "COM": mid-statement
    out = tmp_path / "knowledge.sql.d"
    with pytest.raises(engram_backup.DumpSplitError):
        _split(cut, out)
    assert not out.exists()
    assert [n for n in os.listdir(tmp_path) if n.startswith(".knowledge.sql.d.")] == []


# 7
@pytest.fixture
def split_out(dump, tmp_path):
    out = tmp_path / "knowledge.sql.d"
    _split(dump, out)
    return out


def _manifest(out):
    return json.loads((out / "MANIFEST.json").read_text())


def _write_manifest(out, m):
    (out / "MANIFEST.json").write_text(json.dumps(m, sort_keys=True, indent=1) + "\n")


def test_join_refuses_missing_part(split_out):
    victim = _manifest(split_out)["parts"][1]["name"]
    os.unlink(split_out / victim)
    with pytest.raises(engram_backup.DumpJoinError, match=victim):
        engram_backup.join_dump(str(split_out))


def test_join_refuses_extra_part(split_out):
    (split_out / "9999-stray.sql").write_text("SELECT 1;\n")
    with pytest.raises(engram_backup.DumpJoinError, match="9999-stray.sql"):
        engram_backup.join_dump(str(split_out))


def test_join_refuses_edited_part(split_out):
    victim = _manifest(split_out)["parts"][1]["name"]
    p = split_out / victim
    b = bytearray(p.read_bytes())
    b[len(b) // 2] ^= 0x01
    p.write_bytes(bytes(b))
    # The per-part check must name THIS part. The joined-total check also refuses an edit, but its message
    # lists every part, so matching the bare name alone would pass with the per-part check removed.
    with pytest.raises(engram_backup.DumpJoinError, match=rf"part {re.escape(victim)} .*sha256 mismatch"):
        engram_backup.join_dump(str(split_out))


def test_join_refuses_changed_manifest_sha(split_out):
    m = _manifest(split_out)
    victim = m["parts"][1]["name"]
    m["parts"][1]["sha256"] = "0" * 64
    _write_manifest(split_out, m)
    with pytest.raises(engram_backup.DumpJoinError, match=victim):
        engram_backup.join_dump(str(split_out))


def test_join_refuses_reordered_manifest(split_out):
    m = _manifest(split_out)
    m["parts"][1], m["parts"][2] = m["parts"][2], m["parts"][1]
    swapped = m["parts"][1]["name"]
    _write_manifest(split_out, m)
    with pytest.raises(engram_backup.DumpJoinError, match=swapped):
        engram_backup.join_dump(str(split_out))


def test_join_refuses_missing_or_bad_manifest(split_out):
    (split_out / "MANIFEST.json").write_text("{not json")
    with pytest.raises(engram_backup.DumpJoinError, match="MANIFEST"):
        engram_backup.join_dump(str(split_out))
    os.unlink(split_out / "MANIFEST.json")
    with pytest.raises(engram_backup.DumpJoinError, match="MANIFEST"):
        engram_backup.join_dump(str(split_out))


def test_join_refuses_unknown_format(split_out):
    m = _manifest(split_out)
    m["format"] = 2
    _write_manifest(split_out, m)
    with pytest.raises(engram_backup.DumpJoinError, match="format"):
        engram_backup.join_dump(str(split_out))


# 8
def test_stale_siblings_cleaned(dump, tmp_path):
    for n in (".knowledge.sql.d.tmp-x", ".knowledge.sql.d.old-y", "unrelated"):
        (tmp_path / n).mkdir()
        (tmp_path / n / "f").write_text("x")
    _split(dump, tmp_path / "knowledge.sql.d")
    assert not (tmp_path / ".knowledge.sql.d.tmp-x").exists()
    assert not (tmp_path / ".knowledge.sql.d.old-y").exists()
    assert (tmp_path / "unrelated" / "f").exists()


def test_stale_cleanup_never_follows_symlinks(dump, tmp_path):
    target = tmp_path / "precious"
    target.mkdir()
    (target / "keep").write_text("x")
    os.symlink(target, tmp_path / ".knowledge.sql.d.tmp-link")
    _split(dump, tmp_path / "knowledge.sql.d")
    assert (target / "keep").exists()


# 9
def test_swap_failure_leaves_old_dir_identical(dump, tmp_path, monkeypatch):
    out = tmp_path / "knowledge.sql.d"
    _split(dump, out)
    before = _snapshot_tree(out)
    other = tmp_path / "other.sql"
    other.write_bytes(dump.read_bytes().replace(b"claim number 3 ", b"claim NUMBER 3 "))
    real_rename, real_replace = os.rename, os.replace
    state = {"n": 0}

    def boom_rename(*a, **k):
        state["n"] += 1
        if state["n"] == 1:
            raise OSError("injected")
        return real_rename(*a, **k)

    def boom_replace(*a, **k):
        state["n"] += 1
        if state["n"] == 1:
            raise OSError("injected")
        return real_replace(*a, **k)

    monkeypatch.setattr(os, "rename", boom_rename)
    monkeypatch.setattr(os, "replace", boom_replace)
    with pytest.raises(OSError):
        _split(other, out)
    monkeypatch.undo()
    assert state["n"] >= 1
    assert _snapshot_tree(out) == before
    assert [n for n in os.listdir(tmp_path) if n.startswith(".knowledge.sql.d.")] == []


def test_swap_failure_on_second_rename_rolls_back(dump, tmp_path, monkeypatch):
    out = tmp_path / "knowledge.sql.d"
    _split(dump, out)
    before = _snapshot_tree(out)
    other = tmp_path / "other.sql"
    other.write_bytes(dump.read_bytes().replace(b"claim number 3 ", b"claim NUMBER 3 "))
    real_rename, real_replace = os.rename, os.replace
    state = {"n": 0}

    def wrap(real):
        def f(*a, **k):
            state["n"] += 1
            if state["n"] == 2:
                raise OSError("injected")
            return real(*a, **k)
        return f

    monkeypatch.setattr(os, "rename", wrap(real_rename))
    monkeypatch.setattr(os, "replace", wrap(real_replace))
    with pytest.raises(OSError):
        _split(other, out)
    monkeypatch.undo()
    assert _snapshot_tree(out) == before
    assert [n for n in os.listdir(tmp_path) if n.startswith(".knowledge.sql.d.")] == []


# 10, 11
def _git_repo(path):
    path.mkdir(exist_ok=True)

    def run(*args):
        return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True)

    run("init", "-q")
    run("config", "user.email", "t@example.invalid")
    run("config", "user.name", "t")
    run("config", "commit.gpgsign", "false")
    return run


def _git_text(repo):
    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return git


def test_read_committed_split_layout(dump, tmp_path):
    repo = tmp_path / "repo"
    run = _git_repo(repo)
    _split(dump, repo / "knowledge.sql.d")
    run("add", "-A")
    run("commit", "-q", "-m", "split")
    assert engram_backup.read_committed_dump("HEAD", repo_dir=str(repo)) == dump.read_bytes()
    assert engram_backup.join_dump_from_git(_git_text(repo), "HEAD", repo_dir=str(repo)) == dump.read_bytes()


def test_read_committed_old_single_file(dump, tmp_path):
    repo = tmp_path / "repo"
    run = _git_repo(repo)
    shutil.copy(dump, repo / "knowledge.sql")
    run("add", "-A")
    run("commit", "-q", "-m", "old")
    assert engram_backup.read_committed_dump("HEAD", repo_dir=str(repo)) == dump.read_bytes()


def test_read_committed_neither_is_none(tmp_path):
    repo = tmp_path / "repo"
    run = _git_repo(repo)
    (repo / "other.txt").write_text("x")
    run("add", "-A")
    run("commit", "-q", "-m", "other")
    assert engram_backup.read_committed_dump("HEAD", repo_dir=str(repo)) is None


def test_read_committed_git_error_raises(tmp_path):
    repo = tmp_path / "repo"
    _git_repo(repo)  # no commits: HEAD does not resolve
    with pytest.raises(RuntimeError, match="git"):
        engram_backup.read_committed_dump("HEAD", repo_dir=str(repo))


def test_git_extra_part_refused(dump, tmp_path):
    repo = tmp_path / "repo"
    run = _git_repo(repo)
    _split(dump, repo / "knowledge.sql.d")
    (repo / "knowledge.sql.d" / "9999-stray.sql").write_text("SELECT 1;\n")
    run("add", "-A")
    run("commit", "-q", "-m", "extra")
    with pytest.raises(engram_backup.DumpJoinError, match="9999-stray.sql"):
        engram_backup.join_dump_from_git(_git_text(repo), "HEAD", repo_dir=str(repo))


def test_git_edited_part_refused(dump, tmp_path):
    repo = tmp_path / "repo"
    run = _git_repo(repo)
    out = repo / "knowledge.sql.d"
    _split(dump, out)
    victim = _manifest(out)["parts"][1]["name"]
    p = out / victim
    p.write_bytes(p.read_bytes() + b"-- x\n")
    run("add", "-A")
    run("commit", "-q", "-m", "edited")
    with pytest.raises(engram_backup.DumpJoinError, match=victim):
        engram_backup.join_dump_from_git(_git_text(repo), "HEAD", repo_dir=str(repo))
