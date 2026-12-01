"""#4957: the backup temp copy leaves no -wal/-shm behind, and old orphans are swept.

Contract (written before the fix; see the issue):

(a) ``dump_stripped`` leaves nothing named ``.engram-bk-*`` (main, -wal, -shm,
    -journal) in the source's directory on ANY exit path, and the original
    exception propagates unchanged. One cell per stage after the copy exists,
    plus the success path.
(b) The copy never runs in WAL: right after the backup ``journal_mode`` is set to
    DELETE, and anything but 'delete' RAISES.
(c) ``reclaim_orphan_backup_temps`` is a bounded, dry-run-by-default repair for
    installs that already leaked; each rule below has its own cell. Reached only
    from the ``reclaim-temps`` CLI subcommand (never automatically).
"""

import os
import sqlite3
import sys
import time

import pytest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_TESTS_DIR))
import engram_backup  # noqa: E402

DAY = 86400


# --------------------------------------------------------------------------
# (a) + (b): dump_stripped
# --------------------------------------------------------------------------


class _Boom(Exception):
    pass


def _make_wal_db(path):
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    conn.execute("CREATE TABLE nodes (id INTEGER PRIMARY KEY, claim TEXT, embedding BLOB)")
    conn.executemany(
        "INSERT INTO nodes (claim, embedding) VALUES (?, ?)",
        [(f"c{i}", b"\x00\x01") for i in range(50)],
    )
    conn.commit()
    conn.close()


class _Shim:
    """Stands in for the module's ``sqlite3`` name: every connect() gets our Connection subclass."""

    def __init__(self, conn_cls):
        self._cls = conn_cls

    def __getattr__(self, name):
        return getattr(sqlite3, name)

    def connect(self, path, *a, **k):
        k.setdefault("factory", self._cls)
        return sqlite3.connect(path, *a, **k)


def _install_shim(monkeypatch, stage, src_path, boom):
    def is_copy(p):
        return os.path.basename(str(p)).startswith(".engram-bk-")

    class Conn(sqlite3.Connection):
        def __init__(self, path, *a, **k):
            super().__init__(path, *a, **k)
            self._p = str(path)

        def backup(self, target, **kw):
            super().backup(target, **kw)
            if stage == "backup" and self._p == src_path:
                raise boom

        def execute(self, sql, *a):
            if stage == "journal_not_delete" and sql.startswith("PRAGMA journal_mode"):
                return super().execute("SELECT 'wal'")
            cur = super().execute(sql, *a)
            if stage == "update" and sql.startswith("UPDATE nodes") and is_copy(self._p):
                raise boom  # after the real write: the first write to the copy has happened
            return cur

        def commit(self):
            super().commit()
            if stage == "commit" and is_copy(self._p):
                raise boom

        def close(self):
            super().close()
            if stage.startswith("plant") and is_copy(self._p):
                with open(self._p + stage[len("plant"):], "wb") as fh:
                    fh.write(b"stray")

        def iterdump(self):
            if stage == "iterdump" and is_copy(self._p):
                raise boom
            return super().iterdump()

    monkeypatch.setattr(engram_backup, "sqlite3", _Shim(Conn))


STAGES = ["backup", "drop_plan", "update", "commit", "iterdump", "verify", "replace"]


def _leftovers(d):
    return sorted(n for n in os.listdir(d) if n.startswith(".engram-bk-"))


@pytest.fixture
def dump_env(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    src = str(work / "knowledge.db")
    _make_wal_db(src)
    return src, str(work), str(out_dir / "knowledge.sql")


@pytest.mark.parametrize("stage", STAGES)
def test_a_no_temp_survives_a_failure_at_each_stage(stage, dump_env, monkeypatch):
    src, work, out = dump_env
    boom = _Boom(f"boom at {stage}")
    if stage in ("backup", "update", "commit", "iterdump"):
        _install_shim(monkeypatch, stage, src, boom)
    elif stage == "drop_plan":
        def f(conn):
            raise boom
        monkeypatch.setattr(engram_backup, "_derived_drop_plan", f)
    elif stage == "verify":
        def f(*a, **k):
            raise boom
        monkeypatch.setattr(engram_backup, "_verify_dump_restores", f)
    elif stage == "replace":
        real = os.replace

        def f(a, b, *x, **k):
            if os.path.basename(a).startswith(".engram-sql-"):
                raise boom
            return real(a, b, *x, **k)
        monkeypatch.setattr(engram_backup.os, "replace", f)
    with pytest.raises(_Boom, match=f"^boom at {stage}$") as ei:
        engram_backup.dump_stripped(src, out)
    assert ei.value is boom
    assert _leftovers(work) == []


@pytest.mark.parametrize("sfx", ["-wal", "-shm", "-journal"])
def test_a_a_sidecar_the_connection_did_not_remove_is_unlinked_too(sfx, dump_env, monkeypatch):
    """Defence in depth: with the journal switch the copy makes no -wal/-shm, but the cleanup must
    still remove each sidecar name itself. A stray one, planted right after the copy's connection
    closes, stands in for a close that left one behind."""
    src, work, out = dump_env
    boom = _Boom("boom after close")
    _install_shim(monkeypatch, "plant" + sfx, src, boom)

    def fail(*a, **k):
        raise boom

    monkeypatch.setattr(engram_backup, "_verify_dump_restores", fail)
    with pytest.raises(_Boom):
        engram_backup.dump_stripped(src, out)
    assert _leftovers(work) == []


def _deny_unlink_of(monkeypatch, suffix):
    """Make os.unlink raise PermissionError for names ending in ``suffix`` on .engram-bk-* files only."""
    real = os.unlink

    def f(p, *x, **k):
        base = os.path.basename(str(p))
        if base.startswith(".engram-bk-") and base.endswith(suffix):
            raise PermissionError(13, "Permission denied", str(p))
        return real(p, *x, **k)

    monkeypatch.setattr(engram_backup.os, "unlink", f)


@pytest.mark.parametrize("suffix", ["-journal", ".snap.db"])
def test_a_cleanup_failure_after_a_successful_dump_is_a_warning_not_an_error(suffix, dump_env, monkeypatch, capsys):
    src, work, out = dump_env
    _deny_unlink_of(monkeypatch, suffix)
    stats = engram_backup.dump_stripped(src, out)  # must not raise
    assert stats["verified_nodes"] == 50 and os.path.getsize(out) > 0
    err = capsys.readouterr().err
    assert "[engram backup]" in err and suffix in err and "Permission denied" in err


def test_a_cleanup_failure_never_replaces_the_original_exception(dump_env, monkeypatch, capsys):
    src, work, out = dump_env
    _install_shim(monkeypatch, "iterdump", src, ValueError("boom"))
    _deny_unlink_of(monkeypatch, "-journal")
    with pytest.raises(ValueError, match="^boom$") as ei:
        engram_backup.dump_stripped(src, out)
    assert type(ei.value) is ValueError
    err = capsys.readouterr().err
    assert "[engram backup]" in err and "-journal" in err


def test_a_no_temp_survives_a_normal_return(dump_env):
    src, work, out = dump_env
    stats = engram_backup.dump_stripped(src, out)
    assert stats["verified_nodes"] == 50
    assert _leftovers(work) == []


def test_b_the_copy_is_never_wal_while_the_dump_runs(dump_env, monkeypatch):
    src, work, out = dump_env
    seen = {}
    real = engram_backup._verify_dump_restores

    def spy(*a, **k):
        seen["names"] = os.listdir(work)
        return real(*a, **k)

    monkeypatch.setattr(engram_backup, "_verify_dump_restores", spy)
    engram_backup.dump_stripped(src, out)
    names = seen["names"]
    assert any(n.startswith(".engram-bk-") and n.endswith(".snap.db") for n in names)  # the probe saw the copy
    assert [n for n in names if n.startswith(".engram-bk-") and n.endswith(("-wal", "-shm"))] == []


def test_b_a_non_delete_journal_mode_raises(dump_env, monkeypatch):
    src, work, out = dump_env
    _install_shim(monkeypatch, "journal_not_delete", src, _Boom("unused"))
    with pytest.raises(RuntimeError, match="journal_mode"):
        engram_backup.dump_stripped(src, out)
    assert _leftovers(work) == []
    assert not os.path.exists(out)


# --------------------------------------------------------------------------
# (c): reclaim_orphan_backup_temps
# --------------------------------------------------------------------------


def _mk(d, name, age_s=0, size=10):
    p = os.path.join(str(d), name)
    with open(p, "wb") as fh:
        fh.write(b"x" * size)
    t = time.time() - age_s
    os.utime(p, (t, t))
    return p


def _reclaim(d, **kw):
    return engram_backup.reclaim_orphan_backup_temps(str(d), **kw)


NEAR_MISSES = [
    ".engram-bk-x.snap.db.bak",
    "engram-bk-x.snap.db-wal",
    ".engram-bk-owner-ab12",
    "snapshot-1-2.db-wal",
    "queue.jsonl",
    "knowledge.db-wal",
    ".engram-bk-x.snap.db-wal.old",
    ".engram-bk-.snap.db-wal",
    # `$` would match before a trailing newline; a name ending in one is not a backup temp (round 3).
    ".engram-bk-x.snap.db\n",
    ".engram-bk-x.snap.db-wal\n",
    ".engram-bk-x.snap.db-shm\n",
    ".engram-bk-x.snap.db-journal\n",
]


@pytest.mark.parametrize("bad", ["missing", "file", "symlink"])
def test_c1_refuses_a_bad_directory(tmp_path, bad):
    real = tmp_path / "real"
    real.mkdir()
    victim = _mk(real, ".engram-bk-aaa.snap.db-wal", age_s=30 * DAY)
    if bad == "missing":
        target = tmp_path / "nope"
    elif bad == "file":
        target = tmp_path / "afile"
        target.write_text("x")
    else:
        target = tmp_path / "link"
        target.symlink_to(real)
    with pytest.raises(ValueError):
        _reclaim(target, apply=True)
    assert os.path.exists(victim)


def test_c2_non_recursive(tmp_path):
    sub = tmp_path / "sub"
    sub.mkdir()
    inner = _mk(sub, ".engram-bk-aaa.snap.db-wal", age_s=30 * DAY)
    rep = _reclaim(tmp_path, apply=True)
    assert rep["candidates"] == 0 and os.path.exists(inner)


def test_c3_a_symlink_with_a_matching_name_is_never_unlinked(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    target = _mk(outside, "precious", age_s=30 * DAY)
    d = tmp_path / "d"
    d.mkdir()
    link = d / ".engram-bk-aaa.snap.db-wal"
    link.symlink_to(target)
    old_main_link = d / ".engram-bk-bbb.snap.db"
    old_main_link.symlink_to(target)
    rep = _reclaim(d, apply=True)
    assert rep["candidates"] == 0 and rep["deleted"] == 0
    assert os.path.islink(link) and os.path.islink(old_main_link) and os.path.exists(target)


def test_c3_a_path_that_does_not_resolve_inside_the_directory_is_not_unlinked(tmp_path, monkeypatch):
    """The pre-unlink containment check: dirname(realpath(path)) must equal realpath(directory)."""
    a = _mk(tmp_path, ".engram-bk-aaa.snap.db-wal", age_s=3 * DAY)
    b = _mk(tmp_path, ".engram-bk-bbb.snap.db-wal", age_s=3 * DAY)
    real = os.path.realpath

    def fake(p, *x, **k):
        if os.path.basename(str(p)) == ".engram-bk-aaa.snap.db-wal":
            return "/somewhere/else/" + os.path.basename(str(p))
        return real(p, *x, **k)

    monkeypatch.setattr(engram_backup.os.path, "realpath", fake)
    rep = _reclaim(tmp_path, apply=True)
    assert rep["errors"] == 1 and rep["deleted"] == 1
    assert os.path.exists(a) and not os.path.exists(b)


def test_c4_only_a_full_name_match_is_touched(tmp_path):
    for n in NEAR_MISSES:
        _mk(tmp_path, n, age_s=60 * DAY)
    rep = _reclaim(tmp_path, apply=True)
    assert rep["candidates"] == 0 and rep["deleted"] == 0
    assert sorted(os.listdir(tmp_path)) == sorted(NEAR_MISSES)


@pytest.mark.parametrize("sfx", ["-wal", "-shm", "-journal"])
def test_c5_sidecar_candidate_only_when_main_absent_and_old(tmp_path, sfx):
    old = _mk(tmp_path, f".engram-bk-old1.snap.db{sfx}", age_s=2 * DAY)
    young = _mk(tmp_path, f".engram-bk-young1.snap.db{sfx}", age_s=60)
    rep = _reclaim(tmp_path, apply=True, include_mains=False)
    assert rep["candidates"] == 1 and rep["deleted"] == 1
    assert not os.path.exists(old) and os.path.exists(young)


def test_c5_a_sidecar_whose_main_exists_is_never_a_candidate_on_this_rule(tmp_path):
    _mk(tmp_path, ".engram-bk-live1.snap.db", age_s=60)  # young main: a dump may be running
    wal = _mk(tmp_path, ".engram-bk-live1.snap.db-wal", age_s=30 * DAY)
    rep = _reclaim(tmp_path, apply=True)
    assert rep["candidates"] == 0 and os.path.exists(wal)


def test_c6_old_main_and_its_sidecars_go_whatever_their_age(tmp_path):
    main = _mk(tmp_path, ".engram-bk-aaa.snap.db", age_s=10 * DAY)
    jr = _mk(tmp_path, ".engram-bk-aaa.snap.db-journal", age_s=60)
    young_main = _mk(tmp_path, ".engram-bk-bbb.snap.db", age_s=2 * DAY)  # under 7 days
    rep = _reclaim(tmp_path, apply=True)
    assert rep["candidates"] == 2 and rep["deleted"] == 2
    assert not os.path.exists(main) and not os.path.exists(jr) and os.path.exists(young_main)


def test_c6_no_mains_switch_leaves_old_mains_and_their_sidecars(tmp_path):
    main = _mk(tmp_path, ".engram-bk-aaa.snap.db", age_s=10 * DAY)
    jr = _mk(tmp_path, ".engram-bk-aaa.snap.db-journal", age_s=10 * DAY)
    rep = _reclaim(tmp_path, apply=True, include_mains=False)
    assert rep["candidates"] == 0 and os.path.exists(main) and os.path.exists(jr)


def test_c7_dry_run_is_the_default_and_deletes_nothing(tmp_path):
    a = _mk(tmp_path, ".engram-bk-aaa.snap.db-wal", age_s=3 * DAY, size=100)
    b = _mk(tmp_path, ".engram-bk-aaa.snap.db-shm", age_s=3 * DAY, size=50)
    _mk(tmp_path, "queue.jsonl")
    rep = _reclaim(tmp_path)
    assert rep["scanned"] == 3 and rep["candidates"] == 2 and rep["candidate_bytes"] == 150
    assert rep["deleted"] == 0 and rep["deleted_bytes"] == 0 and rep["skipped_reason"] is None
    assert os.path.exists(a) and os.path.exists(b)
    assert sorted(rep["sample"]) == [".engram-bk-aaa.snap.db-shm", ".engram-bk-aaa.snap.db-wal"]


def test_c7_the_sample_is_bounded(tmp_path):
    for i in range(30):
        _mk(tmp_path, f".engram-bk-a{i}.snap.db-wal", age_s=3 * DAY)
    rep = _reclaim(tmp_path)
    assert rep["candidates"] == 30 and len(rep["sample"]) == 20


def test_c8_over_the_cap_deletes_nothing(tmp_path):
    paths = [_mk(tmp_path, f".engram-bk-a{i}.snap.db-wal", age_s=3 * DAY) for i in range(5)]
    rep = _reclaim(tmp_path, apply=True, cap=3)
    assert rep["deleted"] == 0 and rep["candidates"] == 5
    assert "5 candidates > cap 3" in rep["skipped_reason"] and "--allow-over-cap" in rep["skipped_reason"]
    assert all(os.path.exists(p) for p in paths)
    rep = _reclaim(tmp_path, apply=True, cap=3, allow_over_cap=True)
    assert rep["deleted"] == 5 and rep["skipped_reason"] is None
    assert not any(os.path.exists(p) for p in paths)


def test_c9_an_unlink_error_is_counted_never_raised(tmp_path, monkeypatch):
    a = _mk(tmp_path, ".engram-bk-aaa.snap.db-wal", age_s=3 * DAY)
    b = _mk(tmp_path, ".engram-bk-bbb.snap.db-wal", age_s=3 * DAY)
    real = os.unlink
    calls = []

    def flaky(p, *x, **k):
        calls.append(p)
        if p == a:
            raise PermissionError("denied")
        return real(p, *x, **k)

    monkeypatch.setattr(engram_backup.os, "unlink", flaky)
    rep = _reclaim(tmp_path, apply=True)
    assert rep["errors"] == 1 and rep["deleted"] == 1
    assert calls.count(a) == 1  # never retried
    assert os.path.exists(a) and not os.path.exists(b)
    assert any("denied" in m for m in rep["error_messages"])


def _appear_after_count_pass(monkeypatch, d, name, age_s=3 * DAY):
    """A matching, already-old file appears in ``d`` right after the count pass (the first scandir)."""
    real = os.scandir
    state = {"n": 0}

    def f(p, *a, **k):
        state["n"] += 1
        if state["n"] == 2:  # the first delete pass opens the directory a second time
            _mk(d, name, age_s=age_s)
        return real(p, *a, **k)

    monkeypatch.setattr(engram_backup.os, "scandir", f)


def test_c8_a_file_that_appears_after_the_count_pass_is_not_deleted(tmp_path, monkeypatch):
    a = _mk(tmp_path, ".engram-bk-aaa.snap.db-wal", age_s=3 * DAY)
    b = _mk(tmp_path, ".engram-bk-bbb.snap.db-wal", age_s=3 * DAY)
    _appear_after_count_pass(monkeypatch, tmp_path, ".engram-bk-new1.snap.db-wal")
    rep = _reclaim(tmp_path, apply=True)
    assert rep["candidates"] == 2 and rep["deleted"] == 2
    assert not os.path.exists(a) and not os.path.exists(b)
    assert os.path.exists(tmp_path / ".engram-bk-new1.snap.db-wal")
    assert rep["skipped_new"] == 1 and rep["deleted"] <= rep["candidates"]


class _Ordered:
    """Context-managed iterator over a directory listing in a fixed order (the platform's own order varies)."""

    def __init__(self, real_it, key):
        self._real_it = real_it
        self._key = key

    def __enter__(self):
        self._entries = sorted(self._real_it.__enter__(), key=self._key)
        return iter(self._entries)

    def __exit__(self, *exc):
        return self._real_it.__exit__(*exc)


def _appear_with_fixed_order(monkeypatch, d, name, new_last):
    """Like ``_appear_after_count_pass``, but the delete passes list ``name`` last (or first) on every platform."""
    real = os.scandir
    state = {"n": 0}

    def key(entry):
        is_new = entry.name == name
        return (is_new if new_last else not is_new, entry.name)

    def f(p, *a, **k):
        state["n"] += 1
        if state["n"] == 1:
            return real(p, *a, **k)
        if state["n"] == 2:  # the first delete pass opens the directory a second time
            _mk(d, name, age_s=3 * DAY)
        return _Ordered(real(p, *a, **k), key)

    monkeypatch.setattr(engram_backup.os, "scandir", f)


@pytest.mark.parametrize("new_last", [True, False])
def test_c8_a_new_file_is_counted_in_skipped_new_whatever_the_listing_order(tmp_path, monkeypatch, new_last):
    a = _mk(tmp_path, ".engram-bk-aaa.snap.db-wal", age_s=3 * DAY)
    b = _mk(tmp_path, ".engram-bk-bbb.snap.db-wal", age_s=3 * DAY)
    _appear_with_fixed_order(monkeypatch, tmp_path, ".engram-bk-new1.snap.db-wal", new_last)
    rep = _reclaim(tmp_path, apply=True)
    assert rep["candidates"] == 2 and rep["deleted"] == 2
    assert not os.path.exists(a) and not os.path.exists(b)
    assert os.path.exists(tmp_path / ".engram-bk-new1.snap.db-wal")
    assert rep["skipped_new"] == 1


def test_c8_over_the_cap_with_allow_the_total_never_exceeds_the_count(tmp_path, monkeypatch):
    for i in range(4):
        _mk(tmp_path, f".engram-bk-a{i}.snap.db-wal", age_s=3 * DAY)
    _appear_after_count_pass(monkeypatch, tmp_path, ".engram-bk-new1.snap.db-wal")
    rep = _reclaim(tmp_path, apply=True, cap=2, allow_over_cap=True)
    assert rep["candidates"] == 4 and rep["deleted"] <= rep["candidates"]
    assert len([n for n in os.listdir(tmp_path) if n.startswith(".engram-bk-")]) == 1  # 5 existed, 4 deleted


def test_c8_a_vanished_candidate_does_not_let_a_new_file_take_its_slot(tmp_path, monkeypatch):
    """Counted names are remembered (candidates <= cap), so a counted file removed by someone else between the
    passes is skipped quietly and a file that appeared in the gap is never deleted in its place."""
    a = _mk(tmp_path, ".engram-bk-aaa.snap.db-wal", age_s=3 * DAY)
    b = _mk(tmp_path, ".engram-bk-bbb.snap.db-wal", age_s=3 * DAY)
    planted = tmp_path / ".engram-bk-new1.snap.db-wal"
    real = os.scandir
    state = {"n": 0}

    def f(p, *x, **k):
        state["n"] += 1
        if state["n"] == 2:
            os.unlink(a)  # counted, then removed by someone else
            _mk(tmp_path, planted.name, age_s=3 * DAY)
        return real(p, *x, **k)

    monkeypatch.setattr(engram_backup.os, "scandir", f)
    rep = _reclaim(tmp_path, apply=True)
    assert rep["candidates"] == 2 and rep["deleted"] == 1 and rep["errors"] == 0
    assert not os.path.exists(b) and os.path.exists(planted)
    assert rep["skipped_new"] == 1


def test_c8_over_cap_with_allow_deletes_every_current_candidate(tmp_path):
    """The explicit over-cap mode's own contract: every candidate that still classifies at sweep time goes."""
    paths = [_mk(tmp_path, f".engram-bk-a{i}.snap.db-wal", age_s=3 * DAY) for i in range(5)]
    keep = _mk(tmp_path, "queue.jsonl")
    rep = _reclaim(tmp_path, apply=True, cap=2, allow_over_cap=True)
    assert rep["candidates"] == 5 and rep["deleted"] == 5 and rep["skipped_reason"] is None
    assert not any(os.path.exists(p) for p in paths) and os.path.exists(keep)


def test_c4_a_newline_suffixed_sidecar_beside_a_live_main_is_never_touched(tmp_path):
    main = _mk(tmp_path, ".engram-bk-live1.snap.db", age_s=60)
    nl = [_mk(tmp_path, f".engram-bk-live1.snap.db{sfx}\n", age_s=60 * DAY) for sfx in ("-wal", "-shm", "-journal")]
    rep = _reclaim(tmp_path, apply=True)
    assert rep["candidates"] == 0 and rep["deleted"] == 0
    assert os.path.exists(main) and all(os.path.exists(p) for p in nl)


@pytest.mark.parametrize("extra,skipped", [(0, False), (1, True)])
def test_c8_exactly_at_the_cap_deletes_and_one_over_skips(tmp_path, extra, skipped):
    paths = [_mk(tmp_path, f".engram-bk-a{i}.snap.db-wal", age_s=3 * DAY) for i in range(3 + extra)]
    rep = _reclaim(tmp_path, apply=True, cap=3)
    assert rep["candidates"] == 3 + extra
    if skipped:
        assert rep["deleted"] == 0 and rep["skipped_reason"] and all(os.path.exists(p) for p in paths)
    else:
        assert rep["deleted"] == 3 and rep["skipped_reason"] is None and not any(os.path.exists(p) for p in paths)


def test_c10_healthy_install_has_no_candidates(tmp_path):
    names = [
        "queue.jsonl",
        "snapshot-1-2.db",
        "snapshot-1-2.db-wal",
        "snapshot-1-2.db-shm",
        ".engram-bk-live1.snap.db",
        ".engram-bk-live1.snap.db-journal",
    ]
    for n in names:
        _mk(tmp_path, n, age_s=30)
    rep = _reclaim(tmp_path, apply=True)
    assert rep["candidates"] == 0 and rep["deleted"] == 0
    assert sorted(os.listdir(tmp_path)) == sorted(names)


def test_c_positive_control_removes_exactly_the_orphans(tmp_path):
    d = tmp_path / "d"
    d.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    target = _mk(outside, "precious", age_s=30 * DAY)
    gone = [
        _mk(d, ".engram-bk-orph1.snap.db-wal", age_s=3 * DAY),
        _mk(d, ".engram-bk-orph1.snap.db-shm", age_s=3 * DAY),
        _mk(d, ".engram-bk-oldm1.snap.db", age_s=10 * DAY),
        _mk(d, ".engram-bk-oldm1.snap.db-journal", age_s=10 * DAY),
    ]
    kept = [_mk(d, n, age_s=60 * DAY) for n in NEAR_MISSES]
    (d / ".engram-bk-link1.snap.db-wal").symlink_to(target)
    rep = _reclaim(d, apply=True)
    assert rep["deleted"] == 4 and rep["errors"] == 0
    assert not any(os.path.exists(p) for p in gone)
    assert all(os.path.exists(p) for p in kept)
    assert os.path.islink(d / ".engram-bk-link1.snap.db-wal") and os.path.exists(target)


# --------------------------------------------------------------------------
# (c) CLI
# --------------------------------------------------------------------------


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / "db-backup" / ".pending").mkdir(parents=True)
    monkeypatch.setenv("ENGRAM_HOME", str(h))
    return h


def test_cli_dry_run_reports_both_default_directories(home, capsys):
    a = _mk(home, ".engram-bk-aaa.snap.db-wal", age_s=3 * DAY, size=100)
    b = _mk(home / "db-backup" / ".pending", ".engram-bk-bbb.snap.db-shm", age_s=3 * DAY, size=50)
    rc = engram_backup._main(["reclaim-temps"])
    out = capsys.readouterr().out
    assert rc == 0
    assert str(home) in out and str(home / "db-backup" / ".pending") in out
    assert ".engram-bk-aaa.snap.db-wal" in out and ".engram-bk-bbb.snap.db-shm" in out
    assert "dry run" in out.lower()
    assert os.path.exists(a) and os.path.exists(b)


def test_cli_apply_deletes_in_both_directories(home, capsys):
    a = _mk(home, ".engram-bk-aaa.snap.db-wal", age_s=3 * DAY)
    b = _mk(home / "db-backup" / ".pending", ".engram-bk-bbb.snap.db-shm", age_s=3 * DAY)
    keep = _mk(home, "knowledge.db-wal", age_s=3 * DAY)
    assert engram_backup._main(["reclaim-temps", "--apply"]) == 0
    assert not os.path.exists(a) and not os.path.exists(b) and os.path.exists(keep)


def test_cli_dir_overrides_the_defaults(home, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    a = _mk(home, ".engram-bk-aaa.snap.db-wal", age_s=3 * DAY)
    b = _mk(other, ".engram-bk-bbb.snap.db-wal", age_s=3 * DAY)
    assert engram_backup._main(["reclaim-temps", "--apply", "--dir", str(other)]) == 0
    assert os.path.exists(a) and not os.path.exists(b)


def test_cli_no_mains_switch(home):
    m = _mk(home, ".engram-bk-aaa.snap.db", age_s=10 * DAY)
    assert engram_backup._main(["reclaim-temps", "--apply", "--no-mains"]) == 0
    assert os.path.exists(m)
    assert engram_backup._main(["reclaim-temps", "--apply"]) == 0
    assert not os.path.exists(m)


def test_cli_cap_skip_exits_zero_and_deletes_nothing(home, capsys):
    ps = [_mk(home, f".engram-bk-a{i}.snap.db-wal", age_s=3 * DAY) for i in range(4)]
    rc = engram_backup._main(["reclaim-temps", "--apply", "--cap", "2"])
    out = capsys.readouterr().out
    assert rc == 0 and "cap 2" in out and "--allow-over-cap" in out
    assert all(os.path.exists(p) for p in ps)
    assert engram_backup._main(["reclaim-temps", "--apply", "--cap", "2", "--allow-over-cap"]) == 0
    assert not any(os.path.exists(p) for p in ps)


def test_cli_a_symlinked_target_is_refused_nonzero(home, tmp_path, capsys):
    real = tmp_path / "real"
    real.mkdir()
    victim = _mk(real, ".engram-bk-aaa.snap.db-wal", age_s=3 * DAY)
    link = tmp_path / "link"
    link.symlink_to(real)
    rc = engram_backup._main(["reclaim-temps", "--apply", "--dir", str(link)])
    err = capsys.readouterr().err
    assert rc != 0 and "symlink" in err
    assert os.path.exists(victim)


def test_cli_a_symlinked_data_directory_is_refused(tmp_path, monkeypatch, capsys):
    real = tmp_path / "real"
    (real / "db-backup" / ".pending").mkdir(parents=True)
    victim = _mk(real, ".engram-bk-aaa.snap.db-wal", age_s=3 * DAY)
    link = tmp_path / "homelink"
    link.symlink_to(real)
    monkeypatch.setenv("ENGRAM_HOME", str(link))
    rc = engram_backup._main(["reclaim-temps", "--apply"])
    assert rc != 0 and "symlink" in capsys.readouterr().err
    assert os.path.exists(victim)


def test_cli_a_missing_data_directory_is_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ENGRAM_HOME", str(tmp_path / "nope"))
    assert engram_backup._main(["reclaim-temps"]) != 0
    assert "does not exist" in capsys.readouterr().err


def test_cli_a_missing_pending_directory_is_skipped_not_refused(tmp_path, monkeypatch, capsys):
    h = tmp_path / "h"
    h.mkdir()
    monkeypatch.setenv("ENGRAM_HOME", str(h))
    assert engram_backup._main(["reclaim-temps"]) == 0


def test_cli_apply_exits_1_when_a_candidate_could_not_be_removed(home, monkeypatch, capsys):
    a = _mk(home, ".engram-bk-aaa.snap.db-wal", age_s=3 * DAY)
    real = os.unlink

    def deny(p, *x, **k):
        if os.path.basename(str(p)) == ".engram-bk-aaa.snap.db-wal":
            raise PermissionError(13, "Permission denied", str(p))
        return real(p, *x, **k)

    monkeypatch.setattr(engram_backup.os, "unlink", deny)
    rc = engram_backup._main(["reclaim-temps", "--apply"])
    out = capsys.readouterr().out
    assert rc == 1 and "error:" in out and "Permission denied" in out
    assert os.path.exists(a)


def test_cli_dry_run_and_clean_apply_still_exit_zero(home):
    _mk(home, ".engram-bk-aaa.snap.db-wal", age_s=3 * DAY)
    assert engram_backup._main(["reclaim-temps"]) == 0
    assert engram_backup._main(["reclaim-temps", "--apply"]) == 0
