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
import stat
import subprocess
import sys
import time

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
    with pytest.raises(engram_backup.DumpJoinError, match=rf"part {re.escape(victim)} .*sha256 mismatch"):
        engram_backup.join_dump(str(split_out))


def test_join_refuses_reordered_manifest(split_out):
    m = _manifest(split_out)
    m["parts"][1], m["parts"][2] = m["parts"][2], m["parts"][1]
    swapped = m["parts"][2]["name"]  # the entry that now sorts before its predecessor
    _write_manifest(split_out, m)
    # The joined-total message also lists every part name: only the order check says "out of order".
    with pytest.raises(engram_backup.DumpJoinError, match=rf"part {re.escape(swapped)} is out of order"):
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
def _age(path, minutes):
    t = time.time() - minutes * 60
    os.utime(path, (t, t))


def test_stale_siblings_cleaned(dump, tmp_path):
    for n in (".knowledge.sql.d.tmp-x", ".knowledge.sql.d.old-y", "unrelated"):
        (tmp_path / n).mkdir()
        (tmp_path / n / "f").write_text("x")
    _age(tmp_path / ".knowledge.sql.d.tmp-x", 11)  # a tmp younger than 10 minutes is kept (see below)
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
    b = bytearray(p.read_bytes())
    b[len(b) // 2] ^= 0x01  # same length: only the per-part sha256 check can name this part
    p.write_bytes(bytes(b))
    run("add", "-A")
    run("commit", "-q", "-m", "edited")
    with pytest.raises(engram_backup.DumpJoinError, match=rf"part {re.escape(victim)} .*sha256 mismatch"):
        engram_backup.join_dump_from_git(_git_text(repo), "HEAD", repo_dir=str(repo))


# ---------------------------------------------------------------------------------------------------------------
# Round 2
# ---------------------------------------------------------------------------------------------------------------

def _old_or_tmp(parent):
    return sorted(n for n in os.listdir(parent) if ".old-" in n or ".tmp-" in n)


# R1: a crash between the two renames leaves out_dir missing and the only copy in .old-*
def _crash_state(dump, tmp_path, old_name=".knowledge.sql.d.old-x"):
    out = tmp_path / "knowledge.sql.d"
    _split(dump, out)
    snap = _snapshot_tree(out)
    os.rename(out, tmp_path / old_name)
    assert not out.exists()
    return out, snap


def test_crash_recovery_failed_split_restores_old_parts(dump, tmp_path):
    out, snap = _crash_state(dump, tmp_path)
    with pytest.raises(engram_backup.DumpSplitError):
        _split(dump, out, cap=40)  # oversize statement: the new split fails
    assert out.is_dir()
    assert _snapshot_tree(out) == snap
    assert _old_or_tmp(tmp_path) == []


def test_crash_recovery_successful_split_replaces_parts(dump, tmp_path):
    out, snap = _crash_state(dump, tmp_path)
    other = tmp_path / "other.sql"
    other.write_bytes(dump.read_bytes().replace(b"claim number 3 ", b"claim NUMBER 3 "))
    _split(other, out)
    assert engram_backup.join_dump(str(out)) == other.read_bytes()
    assert _snapshot_tree(out) != snap
    assert _old_or_tmp(tmp_path) == []


def test_crash_recovery_two_olds_refused_nothing_deleted(dump, tmp_path):
    out, snap = _crash_state(dump, tmp_path, ".knowledge.sql.d.old-a")
    shutil.copytree(tmp_path / ".knowledge.sql.d.old-a", tmp_path / ".knowledge.sql.d.old-b")
    with pytest.raises(engram_backup.DumpSplitError) as ei:
        _split(dump, out)
    assert ".knowledge.sql.d.old-a" in str(ei.value) and ".knowledge.sql.d.old-b" in str(ei.value)
    assert not out.exists()
    assert _snapshot_tree(tmp_path / ".knowledge.sql.d.old-a") == snap
    assert _snapshot_tree(tmp_path / ".knowledge.sql.d.old-b") == snap


def test_old_siblings_removed_when_out_dir_present(dump, tmp_path):
    out = tmp_path / "knowledge.sql.d"
    _split(dump, out)
    (tmp_path / ".knowledge.sql.d.old-z").mkdir()
    _split(dump, out)
    assert not (tmp_path / ".knowledge.sql.d.old-z").exists()


# R2: prefixes follow out_dir's name; a young tmp may belong to a live concurrent run
def test_fresh_tmp_survives_old_tmp_removed(dump, tmp_path):
    for n in (".knowledge.sql.d.tmp-fresh", ".knowledge.sql.d.tmp-aged"):
        (tmp_path / n).mkdir()
        (tmp_path / n / "f").write_text("x")
    _age(tmp_path / ".knowledge.sql.d.tmp-aged", 11)
    _split(dump, tmp_path / "knowledge.sql.d")
    assert (tmp_path / ".knowledge.sql.d.tmp-fresh" / "f").exists()
    assert not (tmp_path / ".knowledge.sql.d.tmp-aged").exists()


def test_siblings_of_a_different_out_dir_name_survive(dump, tmp_path):
    for n in (".knowledge.sql.d.tmp-x", ".knowledge.sql.d.old-y", ".kn.d.tmp-q", ".kn.d.old-q"):
        (tmp_path / n).mkdir()
        _age(tmp_path / n, 11)
    _split(dump, tmp_path / "kn.d")
    assert (tmp_path / ".knowledge.sql.d.tmp-x").exists() and (tmp_path / ".knowledge.sql.d.old-y").exists()
    assert not (tmp_path / ".kn.d.tmp-q").exists() and not (tmp_path / ".kn.d.old-q").exists()
    assert engram_backup.join_dump(str(tmp_path / "kn.d")) == dump.read_bytes()


# R3: byte-exactness
_BASE = "BEGIN TRANSACTION;\nCREATE TABLE t (x TEXT);\nINSERT INTO \"t\" VALUES('a');\nCOMMIT;\n"
_ROUND_TRIP = {
    "crlf": _BASE.replace("\n", "\r\n"),
    "no_final_newline": _BASE.rstrip("\n"),
    "bom": "﻿" + _BASE,
    "fake_create_table": _BASE.replace("VALUES('a')", "VALUES('x\nCREATE TABLE fake (x);\ny')"),
    "fake_create_index": _BASE.replace("VALUES('a')", "VALUES('x\nCREATE INDEX i ON t(x);\ny')"),
    "semicolon_in_comment": _BASE.replace("INSERT", "-- a; b; c\nINSERT"),
    "trigger_inner_semicolons": _BASE.replace(
        "COMMIT;",
        "CREATE TRIGGER tr AFTER INSERT ON t BEGIN INSERT INTO t VALUES(1); INSERT INTO t VALUES(2); END;\nCOMMIT;",
    ),
    "lone_cr": _BASE.replace("VALUES('a')", "VALUES('a\rb')"),
    "no_marker": _BASE,
    "marker": "-- engram-dumped-at: 2026-01-01T00:00:00Z\n" + _BASE,
}


@pytest.mark.parametrize("case", sorted(_ROUND_TRIP))
def test_round_trip_byte_exact(tmp_path, case):
    src = tmp_path / "k.sql"
    src.write_bytes(_ROUND_TRIP[case].encode("utf-8"))
    out = tmp_path / "knowledge.sql.d"
    _split(src, out, cap=400)
    assert engram_backup.join_dump(str(out)) == src.read_bytes()


def test_fake_create_table_inside_value_does_not_cut(tmp_path):
    src = tmp_path / "k.sql"
    src.write_bytes(_ROUND_TRIP["fake_create_table"].encode("utf-8"))
    out = tmp_path / "knowledge.sql.d"
    _split(src, out, cap=400)
    assert [n[5:-4] for n in _names(out)] == ["head", "t"]


_REFUSED = {
    "non_utf8": b"BEGIN TRANSACTION;\nINSERT INTO t VALUES('\xff\xfe');\nCOMMIT;\n",
    "comment_only_tail": (_BASE + "-- trailing comment\n").encode(),
    "empty": b"",
    "nul": _BASE.replace("'a'", "'a\0b'").encode(),
}


@pytest.mark.parametrize("case", sorted(_REFUSED))
def test_refusals_write_nothing(tmp_path, case):
    src = tmp_path / "k.sql"
    src.write_bytes(_REFUSED[case])
    out = tmp_path / "knowledge.sql.d"
    with pytest.raises(engram_backup.DumpSplitError):
        _split(src, out)
    assert not out.exists()
    assert os.listdir(tmp_path) == ["k.sql"]


# R4: git
def _git_repo_noautocrlf(path):
    run = _git_repo(path)
    run("config", "core.autocrlf", "false")
    return run


def test_committed_split_keeps_crlf_and_non_ascii_bytes(tmp_path):
    original = (
        "BEGIN TRANSACTION;\r\nCREATE TABLE t (x TEXT);\r\n"
        "INSERT INTO \"t\" VALUES('café 日本\r\nline2');\r\nCOMMIT;\r\n"
    ).encode("utf-8")
    src = tmp_path / "k.sql"
    src.write_bytes(original)
    repo = tmp_path / "repo"
    run = _git_repo_noautocrlf(repo)
    _split(src, repo / "knowledge.sql.d", cap=400)
    run("add", "-A")
    run("commit", "-q", "-m", "split")
    assert engram_backup.read_committed_dump("HEAD", repo_dir=str(repo)) == original


_BAD_NAMES = ["../x.sql", "a/b.sql", "/abs.sql", "0001-a.sql\n", "٠٠٠١-a.sql"]


@pytest.mark.parametrize("bad", _BAD_NAMES)
def test_join_refuses_bad_part_names_in_directory(split_out, bad):
    m = _manifest(split_out)
    m["parts"][1]["name"] = bad
    _write_manifest(split_out, m)
    with pytest.raises(engram_backup.DumpJoinError, match="invalid part name"):
        engram_backup.join_dump(str(split_out))


@pytest.mark.parametrize("bad", _BAD_NAMES)
def test_join_refuses_bad_part_names_in_git(dump, tmp_path, bad):
    repo = tmp_path / "repo"
    run = _git_repo_noautocrlf(repo)
    out = repo / "knowledge.sql.d"
    _split(dump, out)
    m = _manifest(out)
    m["parts"][1]["name"] = bad
    _write_manifest(out, m)
    run("add", "-A")
    run("commit", "-q", "-m", "bad name")
    with pytest.raises(engram_backup.DumpJoinError, match="invalid part name"):
        engram_backup.join_dump_from_git(_git_text(repo), "HEAD", repo_dir=str(repo))


# R6: a git failure is not "missing"
def _real_bytes_git(repo):
    def run(*args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
    return run


def test_git_error_reading_a_part_is_not_reported_as_missing(dump, tmp_path):
    repo = tmp_path / "repo"
    run = _git_repo_noautocrlf(repo)
    out = repo / "knowledge.sql.d"
    _split(dump, out)
    victim = _manifest(out)["parts"][1]["name"]
    run("add", "-A")
    run("commit", "-q", "-m", "split")
    real = _real_bytes_git(repo)

    def flaky(*args):
        if args[0] == "cat-file" and args[-1].endswith("/" + victim):
            return subprocess.CompletedProcess(args, 128, b"", b"fatal: unable to read blob\nsecond line")
        return real(*args)

    with pytest.raises(engram_backup.DumpJoinError) as ei:
        engram_backup.join_dump_from_git(_git_text(repo), "HEAD", repo_dir=str(repo), git_bytes=flaky)
    msg = str(ei.value)
    assert f"git could not read part {victim}: fatal: unable to read blob" in msg
    assert "missing" not in msg and "second line" not in msg


def test_git_part_absent_from_tree_is_reported_missing(dump, tmp_path):
    repo = tmp_path / "repo"
    run = _git_repo_noautocrlf(repo)
    out = repo / "knowledge.sql.d"
    _split(dump, out)
    victim = _manifest(out)["parts"][1]["name"]
    os.unlink(out / victim)
    run("add", "-A")
    run("commit", "-q", "-m", "dropped a part")
    with pytest.raises(engram_backup.DumpJoinError, match=rf"part {re.escape(victim)} is missing"):
        engram_backup.join_dump_from_git(_git_text(repo), "HEAD", repo_dir=str(repo))


# Nits
@pytest.mark.parametrize("kind", ["file", "symlink"])
def test_out_dir_that_is_not_a_directory_is_refused(dump, tmp_path, kind):
    out = tmp_path / "knowledge.sql.d"
    target = tmp_path / "elsewhere"
    if kind == "file":
        out.write_text("not a dir")
    else:
        target.mkdir()
        (target / "keep").write_text("x")
        os.symlink(target, out)
    with pytest.raises(engram_backup.DumpSplitError):
        _split(dump, out)
    assert out.is_symlink() == (kind == "symlink")
    if kind == "file":
        assert out.read_text() == "not a dir"
    else:
        assert (target / "keep").read_text() == "x"
    assert _old_or_tmp(tmp_path) == []


def test_rev_starting_with_dash_is_refused_before_git_is_called(tmp_path):
    def never(*a, **k):
        raise AssertionError("git must not be called")

    with pytest.raises(ValueError):
        engram_backup.join_dump_from_git(never, "--output=x", repo_dir=str(tmp_path), git_bytes=never)
    with pytest.raises(ValueError):
        engram_backup.read_committed_dump("-x", repo_dir=str(tmp_path))


# ---- Round 3: memory bound and file modes ------------------------------------------------------------------

_MEM_SCRIPT = r"""
import os, resource, sys
src_dir, sql_path, out_dir = sys.argv[1:4]
sys.path.insert(0, src_dir)
import engram_backup

# Build a ~40 MB dump a few KB at a time, so building it does not raise the process's high-water mark.
row = "INSERT INTO t%d VALUES(%d,'" + "v" * 180 + "');\n"
with open(sql_path, "wb") as f:
    f.write(b"-- engram-dumped-at: 2026-01-01T00:00:00.000000Z\nBEGIN TRANSACTION;\n")
    for t in range(4):
        f.write(("CREATE TABLE t%d (a, b);\n" % t).encode())
        buf = []
        for i in range(48000):
            buf.append(row % (t, i))
            if len(buf) == 500:
                f.write("".join(buf).encode())
                buf = []
        f.write("".join(buf).encode())
    f.write(b"COMMIT;\n")
size = os.path.getsize(sql_path)


def rss():
    v = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return v if sys.platform == "darwin" else v * 1024


import tracemalloc

# The assertion is the tracemalloc peak (Python allocations, where the full copies live; deterministic).
# ru_maxrss is only reported: it is a process-wide high-water mark and noisy.
before = rss()
tracemalloc.start()
res = engram_backup.split_dump(sql_path, out_dir, cap_bytes=12 * 1024 * 1024)
peak = tracemalloc.get_traced_memory()[1]
tracemalloc.stop()
after = rss()
print(size, peak, before, after, res["parts"])
"""


def test_split_peak_memory_is_a_small_multiple_of_the_input(tmp_path):
    src_dir = os.path.dirname(os.path.abspath(engram_backup.__file__))
    proc = subprocess.run(
        [sys.executable, "-c", _MEM_SCRIPT, src_dir, str(tmp_path / "big.sql"), str(tmp_path / "big.sql.d")],
        capture_output=True, text=True, timeout=600,
    )
    assert proc.returncode == 0, proc.stderr
    size, peak, before, after, parts = (int(x) for x in proc.stdout.split())
    assert size > 36 * 1024 * 1024 and parts > 4, (size, parts)
    print(f"input={size} tracemalloc_peak={peak} ratio={peak / size:.2f} rss_before={before} rss_after={after}")
    assert peak <= 3 * size, f"peak traced memory {peak} bytes is {peak / size:.1f}x the {size}-byte input"


# ---- Round 4: part memory independent of character width ---------------------------------------------------

# CPython stores a str at 1, 2 or 4 bytes per character, set by its widest character, so one emoji makes a whole
# decoded part 4 bytes/char. One big table (like a real "nodes" table) holds a share of astral and BMP rows.
_WIDE_MEM_SCRIPT = r"""
import os, sys
src_dir, sql_path, out_dir = sys.argv[1:4]
sys.path.insert(0, src_dir)
import engram_backup

sizes = [95000, 32000, 32000, 32000]  # rows per table: t0 is ~60% of the dump
with open(sql_path, "wb") as f:
    f.write(b"-- engram-dumped-at: 2026-01-01T00:00:00.000000Z\nBEGIN TRANSACTION;\n")
    for t, n in enumerate(sizes):
        f.write(("CREATE TABLE t%d (a, b);\n" % t).encode())
        buf = []
        for i in range(n):
            v = "v" * 180
            if i % 40 == 0:
                v = "\U0001F331" + v
            elif i % 9 == 0:
                v = "é中" + v
            buf.append("INSERT INTO t%d VALUES(%d,'%s');\n" % (t, i, v))
            if len(buf) == 500:
                f.write("".join(buf).encode())
                buf = []
        f.write("".join(buf).encode())
    f.write(b"COMMIT;\n")
size = os.path.getsize(sql_path)

import tracemalloc

tracemalloc.start()
res = engram_backup.split_dump(sql_path, out_dir, cap_bytes=24 * 1024 * 1024)
peak = tracemalloc.get_traced_memory()[1]
tracemalloc.stop()
print(size, peak, res["parts"], res["largest_part"])
"""

# One emoji in one SMALL table; every big table is pure ASCII. Any path that decodes the whole file (or a whole big
# part) into one str would widen it to 4 bytes/char and blow the bound.
_ONE_EMOJI_MEM_SCRIPT = r"""
import os, sys
src_dir, sql_path, out_dir = sys.argv[1:4]
sys.path.insert(0, src_dir)
import engram_backup

with open(sql_path, "wb") as f:
    f.write(b"-- engram-dumped-at: 2026-01-01T00:00:00.000000Z\nBEGIN TRANSACTION;\n")
    f.write("CREATE TABLE small (a, b);\nINSERT INTO small VALUES(1,'\U0001F331');\n".encode())
    for t, n in enumerate([60000, 60000, 60000]):
        f.write(("CREATE TABLE t%d (a, b);\n" % t).encode())
        buf = []
        for i in range(n):
            buf.append("INSERT INTO t%d VALUES(%d,'%s');\n" % (t, i, "v" * 180))
            if len(buf) == 500:
                f.write("".join(buf).encode())
                buf = []
        f.write("".join(buf).encode())
    f.write(b"COMMIT;\n")
size = os.path.getsize(sql_path)

import tracemalloc

tracemalloc.start()
res = engram_backup.split_dump(sql_path, out_dir, cap_bytes=24 * 1024 * 1024)
peak = tracemalloc.get_traced_memory()[1]
tracemalloc.stop()
print(size, peak, res["parts"], res["largest_part"])
"""


def _run_mem(script, tmp_path):
    src_dir = os.path.dirname(os.path.abspath(engram_backup.__file__))
    proc = subprocess.run(
        [sys.executable, "-c", script, src_dir, str(tmp_path / "w.sql"), str(tmp_path / "w.sql.d")],
        capture_output=True, text=True, timeout=600,
    )
    assert proc.returncode == 0, proc.stderr
    return (int(x) for x in proc.stdout.split())


def test_split_peak_memory_follows_the_part_not_the_character_width(tmp_path):
    size, peak, parts, largest = _run_mem(_WIDE_MEM_SCRIPT, tmp_path)
    assert size > 30 * 1024 * 1024 and parts >= 4, (size, parts)
    print(f"input={size} largest_part={largest} peak={peak} x_input={peak / size:.2f} x_part={peak / largest:.2f}")
    assert peak <= 3 * size, f"peak {peak} bytes is {peak / size:.2f}x the {size}-byte wide-character input"
    bound = 3 * largest + 8 * 1024 * 1024
    assert peak <= bound, f"peak {peak} bytes is over 3x the largest part ({largest}) + 8 MiB = {bound}"


def test_one_emoji_in_a_small_part_does_not_widen_the_big_ascii_parts(tmp_path):
    size, peak, parts, largest = _run_mem(_ONE_EMOJI_MEM_SCRIPT, tmp_path)
    assert size > 30 * 1024 * 1024 and parts >= 4, (size, parts)
    print(f"input={size} largest_part={largest} peak={peak} x_input={peak / size:.2f}")
    assert peak <= 3 * size, f"peak {peak} bytes is {peak / size:.2f}x the {size}-byte input"


def _wide_dump_bytes() -> bytes:
    lines = ["-- engram-dumped-at: 2026-01-01T00:00:00.000000Z\n", "BEGIN TRANSACTION;\n"]
    lines.append("INSERT INTO meta VALUES('pre','café');\n")
    for t in ("a", "b", "c"):
        lines.append("CREATE TABLE %s (x, y);\n" % t)
        for i in range(40):
            val = {0: "\U0001F331 sprout", 1: "é中", 2: "plain", 3: "multi\nline;\n\U0001F600 'q'';"}[i % 4]
            lines.append("INSERT INTO %s VALUES(%d,'%s%s');\n" % (t, i, val, "z" * (i * 7)))
    lines.append("CREATE INDEX i1 ON a(x);\n")
    lines.append("COMMIT;\n")
    return "".join(lines).encode("utf-8")


# [name, sha256] of each part, computed once from the round-3 code (03c5f392), cap 1500.
_WIDE_PINNED = [
    ["0000-head.sql", "03bd951c8bfe96843c5799690193bcf3f637a0192b1d0a54b9bbdfcc9d2257ad"],
    ["0001-a.sql", "23267a53df12cb2fa1d1ca3f7d447fda2cf935d206316d512c3e5318763fe6c6"],
    ["0002-a-2.sql", "4a5b70b1ec86f6f771ef04aa63ea320b61a0dce1a38844d840bdf4c50b21486e"],
    ["0003-a-3.sql", "932e84b54b34a4be6712724ffb61ad9636e721838d7aab246e6e6e7f4e2a8e54"],
    ["0004-a-4.sql", "7a8c6cd69689ab588c9091503c6233b9adffae5ebfa920a454861769ef21584a"],
    ["0005-a-5.sql", "5fe852e684473f12e19dec403b85b311dbe49786d530261590f6760c569cea6b"],
    ["0006-a-6.sql", "20c6b05ad15c364569cddd9b81c8454d1ee15f605c0f0c9aa44f590d663d2ce9"],
    ["0007-a-7.sql", "5887a6aee6f6763a415dece0ad08a9118e46797edcf5adc1b42502c5d944c79a"],
    ["0008-b.sql", "f7e9864fc1dd25cb8deb90ab5e0002f9a12e10406bf3ed849f73156e9d716cf4"],
    ["0009-b-2.sql", "d618aa969afc5064c9a17ae4ebfdd4936bbed1834f824322e65c7edca57b7bee"],
    ["0010-b-3.sql", "9af158b513205e5cc38da12a6726023f036640213447f3885a1673e7ac44f930"],
    ["0011-b-4.sql", "20f9b29a39b009064fe9d8a214afb41d25010ea33d5d98c075beb4565a89a367"],
    ["0012-b-5.sql", "61555208d218307bece83bab3cf26829c3f1e96de726e8a22defac52ea4048c2"],
    ["0013-b-6.sql", "3e0ab52a4181000f4687eee3b349c3301c3216bdc0c792fad833ee6157930ed4"],
    ["0014-b-7.sql", "5887a6aee6f6763a415dece0ad08a9118e46797edcf5adc1b42502c5d944c79a"],
    ["0015-c.sql", "c9fc46fa122444318e07fa9edc7a5a44d84a99424e4c7bf674aded6f32f68abc"],
    ["0016-c-2.sql", "5196cdd59a4f649ecc828d7ce92bc4e8beb545e279bc816207eabff4dcfd7ff0"],
    ["0017-c-3.sql", "1e323c3b61183ff2fbf707a4f4c202de4b17d46b4c0540d2d0dfc0efdf174f0d"],
    ["0018-c-4.sql", "0f179278dd9b995636873648588acc68ac3a9bf8c7b1f097ba99f2e63ab45545"],
    ["0019-c-5.sql", "8e71b483610adde37997710be9d26e396b7f72625eaa26e1b871c09a82820fe1"],
    ["0020-c-6.sql", "561e5af7fe94f75597e62eba62cb103f4833fcdceae301350aa0d8918d7cd77e"],
    ["0021-c-7.sql", "5887a6aee6f6763a415dece0ad08a9118e46797edcf5adc1b42502c5d944c79a"],
    ["0022-tail.sql", "7e55e1a21456e8b8813b939f8f2d4fe5d18bca2187c49cfb55fc524de5344395"],
    ["MANIFEST.json", "de0ced8fff9aa8e363042ffdb3dc04708a1f1afa2bcec0077e0d39e508b842cd"],
]


def test_wide_character_parts_are_byte_identical_to_round_3(tmp_path):
    sql = tmp_path / "wide.sql"
    sql.write_bytes(_wide_dump_bytes())
    out = tmp_path / "wide.sql.d"
    engram_backup.split_dump(str(sql), str(out), cap_bytes=1500)
    got = [[n, hashlib.sha256((out / n).read_bytes()).hexdigest()] for n in sorted(os.listdir(out))]
    assert got == _WIDE_PINNED


def _mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def _with_umask(mask, fn):
    old = os.umask(mask)
    try:
        return fn()
    finally:
        os.umask(old)


@pytest.mark.parametrize("mask", [0o022, 0o077, 0o000])
@pytest.mark.parametrize(
    "dump_mode,dir_mode", [(0o600, 0o700), (0o644, 0o755), (0o640, 0o750), (0o444, 0o755), (0o400, 0o700)]
)
def test_modes_follow_the_dump(dump, tmp_path, mask, dump_mode, dir_mode):
    os.chmod(dump, dump_mode)
    out = tmp_path / "knowledge.sql.d"
    _with_umask(mask, lambda: _split(dump, out))
    assert _mode(out) == dir_mode
    names = os.listdir(out)
    assert engram_backup.SPLIT_MANIFEST_NAME in names and len(names) > 2
    for n in names:
        assert _mode(out / n) == dump_mode, n


def test_read_only_dump_resplits_leave_no_old_sibling(dump, tmp_path):
    # A dump without owner write must not yield a directory its owner cannot clean: without owner write on the
    # directory, the swapped-out old directory cannot be removed and every re-split leaves a full copy behind.
    os.chmod(dump, 0o444)
    out = tmp_path / "knowledge.sql.d"
    for _ in range(3):
        _with_umask(0o022, lambda: _split(dump, out))
    leftovers = sorted(p.name for p in tmp_path.iterdir() if p.name.startswith(".knowledge.sql.d."))
    assert leftovers == []
    assert _mode(out) & 0o700 == 0o700


def test_existing_out_dir_without_owner_write_is_repaired(dump, tmp_path):
    # A directory an earlier build left at 0555 keeps its other bits but gets owner rwx back, and the re-split
    # removes the old copy instead of leaking it.
    out = tmp_path / "knowledge.sql.d"
    os.chmod(dump, 0o444)
    _with_umask(0o022, lambda: _split(dump, out))
    os.chmod(out, 0o555)
    _with_umask(0o022, lambda: _split(dump, out))
    assert _mode(out) == 0o755
    leftovers = sorted(p.name for p in tmp_path.iterdir() if p.name.startswith(".knowledge.sql.d."))
    assert leftovers == []


def test_stale_old_sibling_without_owner_write_is_removed(dump, tmp_path):
    # The state an earlier build leaves behind: a swapped-out copy at 0555 that it could not remove.
    out = tmp_path / "knowledge.sql.d"
    _with_umask(0o022, lambda: _split(dump, out))
    stale = tmp_path / ".knowledge.sql.d.old-deadbeef0000"
    stale.mkdir()
    (stale / "0000-head.sql").write_text("BEGIN TRANSACTION;\n")
    os.chmod(stale, 0o555)
    _with_umask(0o022, lambda: _split(dump, out))
    assert not stale.exists()


def test_existing_out_dir_keeps_its_mode_across_a_resplit(dump, tmp_path):
    out = tmp_path / "knowledge.sql.d"
    out.mkdir()
    os.chmod(out, 0o750)
    os.chmod(dump, 0o600)
    _with_umask(0o022, lambda: _split(dump, out))
    assert _mode(out) == 0o750
    assert all(_mode(out / n) == 0o600 for n in os.listdir(out))
    _with_umask(0o077, lambda: _split(dump, out))
    assert _mode(out) == 0o750
