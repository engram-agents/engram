"""#2652 ledger row 44 (part of #2652) -- the health exam's FTS ranking-path check no longer opens the live store
from a pasted snippet. `tools/fts_integrity_check.py` runs it, behind `engramd.fts_integrity_reads_via_owner`
(default OFF), and `check_fts_integrity` gains an optional time limit.

Contract (each cell written before the tool existed):

  L1  `check_fts_integrity(conn, time_limit_s=...)`: when the limit is reached the sweep stops and returns
      {'status': 'partial', 'reason': 'time limit', 'probed_terms': N, 'total_terms': M} with N < M, never 'ok'
  L2  the existing PARTIAL (unprobed) shape and the 'ok' shape are unchanged, with no limit and with a limit that
      is not reached
  L3  confirmed damage found before the limit is still a 'mismatch' (the limit never downgrades a finding)
  F0  flag OFF: a direct `mode=ro` open (one), the 30 s limit and the full sweep (probe_k=None) are what run,
      one route line, one sidecar line that says "may"
  F1  the direct route's connection is `mode=ro`: on a FRESH autocommit connection `PRAGMA user_version = <its
      current value>` fails SQLITE_READONLY (mutation: drop `?mode=ro` -> the pragma succeeds)
  F2  flag ON, the owner answers ping: a snapshot into a fresh private (0700) temp dir is checked `mode=ro`,
      the live store is never opened, and the dir is gone on every exit (a planted mid-check failure included)
  F3  flag ON, ping Unavailable `down`: `SKIP fts-integrity: owner down; ...`, the SKIP exit code, the store
      never opened, no snapshot asked for
  F4  flag ON, anything else (Rejected; Unavailable timeout/protocol/path_too_long/local/busy/busy_or_stuck;
      a ping that raises; a snapshot INDETERMINATE or refused): `SKIP fts-integrity: owner state inconclusive
      (<reason>)`, the SKIP exit code, the store never opened
  F5  no route copies the store file: no shutil copy*, and the store path is never opened as a file
  D1  SKILL.md Step 5.5 runs the tool (no `sqlite3.connect(` left there) and names the SKIP and the
      PARTIAL (time limit) verdicts
  D2  ledger: row 44 is behind-flag and names its flag, row 44 carries the sidecar sentence and the stated
      exclusion, row 43 stays direct with the one-sentence note, and the ledger checker passes
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import unquote

import pytest

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "engram"
TOOL = SRC / "tools" / "fts_integrity_check.py"
SKILL = SRC / "skills" / "claude" / "engram-health-exam" / "SKILL.md"
LEDGER = REPO / "docs" / "internal" / "2652-migration-ledger.md"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import engram_backup  # noqa: E402

FLAG_KEY = "fts_integrity_reads_via_owner"
SKIP_LINE_DOWN = ("SKIP fts-integrity: owner down; a direct read waits on the maintainer's owner-down slot")


# ----------------------------------------------------------------------------------------------- fixtures

def build_fts_store(path, words=None, wal=False):
    """A minimal ENGRAM-shaped store: nodes + external-content nodes_fts + nodes_fts_vocab + sync trigger."""
    words = words or ["apple", "banana", "cherry", "damson", "elder", "fig", "grape", "hazel", "iris", "juniper"]
    con = sqlite3.connect(str(path))
    if wal:
        con.execute("PRAGMA journal_mode=WAL")
    con.executescript(
        """
        CREATE TABLE nodes (id TEXT PRIMARY KEY, claim TEXT, quoted_text TEXT, interpretation TEXT,
                            status TEXT DEFAULT 'current');
        CREATE VIRTUAL TABLE nodes_fts USING fts5(claim, quoted_text, interpretation,
                                                  content='nodes', content_rowid='rowid');
        CREATE VIRTUAL TABLE nodes_fts_vocab USING fts5vocab('nodes_fts', 'row');
        CREATE TRIGGER nodes_fts_insert AFTER INSERT ON nodes BEGIN
            INSERT INTO nodes_fts(rowid, claim, quoted_text, interpretation)
            VALUES (new.rowid, new.claim, new.quoted_text, new.interpretation);
        END;
        """
    )
    for i, w in enumerate(words):
        con.execute("INSERT INTO nodes(id, claim, quoted_text, interpretation) VALUES (?,?,?,?)",
                    ("ob_%d" % i, "claim %s" % w, "", ""))
    con.commit()
    con.close()
    return Path(path)


@pytest.fixture
def home(monkeypatch):
    d = Path(tempfile.mkdtemp(prefix="fi-", dir="/tmp")).resolve()
    monkeypatch.setenv("ENGRAM_HOME", str(d))
    monkeypatch.setenv("HOME", str(d))
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def set_flag(home, value=True):
    (home / "config.json").write_text(json.dumps({"engramd": {FLAG_KEY: value}}), encoding="utf-8")


# Every sqlite3.connect and every file open made by the thread running the tool is recorded.
_CONNECTS = []
_FILE_OPENS = []
_WATCH = {"thread": None, "paused": False}


def _audit(event, args):
    if _WATCH["thread"] is None or _WATCH["paused"] or threading.get_ident() != _WATCH["thread"]:
        return
    if event == "sqlite3.connect":
        _CONNECTS.append(str(args[0]))
    elif event == "open":
        _FILE_OPENS.append(str(args[0]))


sys.addaudithook(_audit)


def _target_path(target):
    bare = target[5:].split("?", 1)[0] if target.startswith("file:") else target
    return os.path.realpath(unquote(bare))


def live_opens(home):
    live = os.path.realpath(str(home / "knowledge.db"))
    return [t for t in _CONNECTS if _target_path(t) == live]


def load_tool():
    assert TOOL.exists(), "tools/fts_integrity_check.py does not exist yet (ledger row 44)"
    spec = importlib.util.spec_from_file_location("fts_integrity_check_row44", str(TOOL))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run(home, argv, capsys, patch=None):
    """(exit code, stdout, stderr) of one in-process tool run; opens are left in _CONNECTS / _FILE_OPENS.
    `patch(mod)` may replace names on the freshly loaded tool module before it runs."""
    mod = load_tool()
    if patch is not None:
        patch(mod)
    del _CONNECTS[:]
    del _FILE_OPENS[:]
    _WATCH["thread"] = threading.get_ident()
    capsys.readouterr()
    try:
        try:
            rc = mod.main(list(argv))
        except SystemExit as exc:
            rc = exc.code
    finally:
        _WATCH["thread"] = None
    out = capsys.readouterr()
    return (0 if rc is None else rc), out.out, out.err


def _unavailable(reason):
    def make(client):
        return client.Unavailable(socket_path="/x/engramd.sock", bound=1.0, agent_steps=["retry"],
                                  human_steps=["restart"], detail="d", reason=reason)
    return make


class Owner:
    """An in-process stand-in for the owner's client: `engramd_client.read` is replaced. A snapshot is a sqlite
    backup of the fixture (never a file copy), made with the tool-thread watch paused so only the TOOL's own
    opens are recorded."""

    def __init__(self, monkeypatch, home, ping=None, snapshot=None):
        import engramd_client as client
        self.client = client
        self.home = home
        self.calls = []
        self.snapshot_dests = []
        self.ping = ping or (lambda c: c.Ok(result={"contract_version": 1, "store_path": str(home / "knowledge.db")}))
        self.snapshot = snapshot or self._backup
        monkeypatch.setattr(client, "read", self._read)

    def _backup(self, c, dest):
        _WATCH["paused"] = True
        try:
            src = sqlite3.connect(str(self.home / "knowledge.db"))
            dst = sqlite3.connect(dest)
            src.backup(dst)
            dst.close()
            src.close()
        finally:
            _WATCH["paused"] = False
        return c.Ok(result={"dest_path": dest})

    def _read(self, method, params, **kw):
        self.calls.append(method)
        if method == "ping":
            answer = self.ping(self.client)
            if isinstance(answer, BaseException):
                raise answer
            return answer
        assert method == "snapshot", method
        dest = params["dest_path"]
        self.snapshot_dests.append(dest)
        return self.snapshot(self.client, dest)


# ----------------------------------------------------------------------------------------------- L1 - L3

def _poisoning_factory(db_path, poisoned, stage):
    class _Conn(sqlite3.Connection):
        def execute(self, sql, *a, **kw):
            params = a[0] if a else ()
            if "MATCH" in sql and params and params[0] in poisoned:
                ranked = "ORDER BY rank" in sql
                if (stage == "ranked") == ranked:
                    raise sqlite3.DatabaseError("database disk image is malformed")
            return super().execute(sql, *a, **kw)
    return sqlite3.connect(str(db_path), factory=_Conn)


def _fake_clock(monkeypatch):
    """engram_backup.time.monotonic returns 0, 1, 2, ... one tick per call."""
    ticks = iter(range(10_000))

    class _T:
        monotonic = staticmethod(lambda: float(next(ticks)))
    monkeypatch.setattr(engram_backup, "time", _T)


def _has_limit_param():
    assert "time_limit_s" in inspect.signature(engram_backup.check_fts_integrity).parameters, \
        "check_fts_integrity has no time_limit_s parameter yet"


def test_l1_a_reached_limit_is_partial_time_limit_never_ok(tmp_path, monkeypatch):
    _has_limit_param()
    db = build_fts_store(tmp_path / "s.db")
    con = sqlite3.connect(str(db))
    _fake_clock(monkeypatch)
    result = engram_backup.check_fts_integrity(con, time_limit_s=3.5)
    total = con.execute("SELECT count(*) FROM nodes_fts_vocab").fetchone()[0]
    assert result["status"] == "partial" and result["reason"] == "time limit", result
    assert 0 < result["probed_terms"] < result["total_terms"] == total, result
    assert result["status"] != "ok"


def test_l4_a_limit_reached_with_exactly_one_term_left_is_still_partial(tmp_path, monkeypatch):
    """The last term: tick 0 sets the deadline, tick k is the check before term k, so a limit of total - 0.5
    stops before the final term. One term never probed must not read as ok."""
    _has_limit_param()
    db = build_fts_store(tmp_path / "s.db")
    con = sqlite3.connect(str(db))
    total = con.execute("SELECT count(*) FROM nodes_fts_vocab").fetchone()[0]
    _fake_clock(monkeypatch)
    result = engram_backup.check_fts_integrity(con, time_limit_s=total - 0.5)
    assert result["status"] == "partial" and result["reason"] == "time limit", result
    assert result["probed_terms"] == total - 1 and result["total_terms"] == total, result


def test_l5_a_clock_exactly_at_the_deadline_stops_the_sweep_before_that_term(tmp_path, monkeypatch):
    """The boundary of the deadline test (`>=`, not `>`). Tick 0 sets the deadline at k; the check before term j
    sees tick j, so term k sees tick k == deadline exactly. At the boundary the sweep must stop: k - 1 terms
    probed. A `>` test would probe term k too (probed_terms == k)."""
    _has_limit_param()
    db = build_fts_store(tmp_path / "s.db")
    con = sqlite3.connect(str(db))
    total = con.execute("SELECT count(*) FROM nodes_fts_vocab").fetchone()[0]
    k = total // 2
    assert 1 < k < total, total
    _fake_clock(monkeypatch)
    result = engram_backup.check_fts_integrity(con, time_limit_s=k)
    assert result["status"] == "partial" and result["reason"] == "time limit", result
    assert result["probed_terms"] == k - 1 and result["total_terms"] == total, result


def test_l2_unchanged_shapes_without_a_limit_and_with_a_limit_not_reached(tmp_path):
    _has_limit_param()
    db = build_fts_store(tmp_path / "s.db")
    con = sqlite3.connect(str(db))
    total = con.execute("SELECT count(*) FROM nodes_fts_vocab").fetchone()[0]
    assert engram_backup.check_fts_integrity(con) == {"status": "ok", "probed_terms": total}
    assert engram_backup.check_fts_integrity(con, time_limit_s=1e9) == {"status": "ok", "probed_terms": total}
    # the existing PARTIAL (unprobed) shape: one plain-match failure, no limit reached
    bad = _poisoning_factory(db, {'"apple"'}, "plain")
    plain = engram_backup.check_fts_integrity(bad)
    assert plain["status"] == "partial" and "reason" not in plain and plain["probed_terms"] == total
    assert [u["term"] for u in plain["unprobed"]] == ["apple"] and plain["unprobed"][0]["stage"] == "plain_match"
    again = engram_backup.check_fts_integrity(_poisoning_factory(db, {'"apple"'}, "plain"), time_limit_s=1e9)
    assert again == plain


def test_l3_confirmed_damage_before_the_limit_stays_a_mismatch(tmp_path, monkeypatch):
    _has_limit_param()
    db = build_fts_store(tmp_path / "s.db")
    con = _poisoning_factory(db, {'"apple"', '"banana"', '"cherry"', '"damson"', '"elder"', '"fig"', '"grape"',
                                  '"hazel"', '"iris"', '"juniper"', '"claim"'}, "ranked")
    _fake_clock(monkeypatch)
    result = engram_backup.check_fts_integrity(con, time_limit_s=6.5)
    assert result["status"] == "mismatch" and result["problems"], result


# ----------------------------------------------------------------------------------------------- F0, F1

def test_f0_flag_off_reads_direct_ro_with_the_limit_and_the_full_sweep(home, capsys, monkeypatch):
    build_fts_store(home / "knowledge.db")
    seen = {}
    real = engram_backup.check_fts_integrity

    def spy(conn, *a, **kw):
        seen.update(kw)
        seen["args"] = a
        return real(conn, *a, **kw)
    monkeypatch.setattr(engram_backup, "check_fts_integrity", spy)
    rc, out, err = run(home, [], capsys)
    assert rc == 0, (out, err)
    assert "'status': 'ok'" in out, out
    assert seen.get("time_limit_s") == 30 and seen.get("probe_k") is None and seen["args"] == (), seen
    opens = live_opens(home)
    assert len(opens) == 1 and "mode=ro" in opens[0], opens
    lines = [ln for ln in err.splitlines() if ln.startswith("fts_integrity_check:")]
    assert lines[0].startswith("fts_integrity_check: path=direct-ro"), err
    side = [ln for ln in lines if "-wal" in ln and "-shm" in ln]
    assert len(side) == 1 and " may " in side[0] and "need no cleanup" in side[0], err
    assert len(lines) == 2, err


@pytest.mark.parametrize("wal", [False, True])
def test_f1_the_direct_routes_connection_cannot_write_even_a_pragma(home, wal):
    db = build_fts_store(home / "knowledge.db", wal=wal)
    mod = load_tool()
    probe = mod._open_direct(db)  # fresh connection, one probe
    try:
        probe.isolation_level = None  # autocommit
        current = probe.execute("PRAGMA user_version").fetchone()[0]
        with pytest.raises(sqlite3.OperationalError) as ei:
            probe.execute("PRAGMA user_version = %d" % current)
    finally:
        probe.close()
    code = getattr(ei.value, "sqlite_errorname", None)
    if code is not None:
        assert code == "SQLITE_READONLY", code
    else:
        assert str(ei.value) == "attempt to write a readonly database", str(ei.value)


# ----------------------------------------------------------------------------------------------- F2

def test_f2_flag_on_checks_an_owner_snapshot_in_a_private_dir_and_never_opens_the_store(home, capsys, monkeypatch):
    build_fts_store(home / "knowledge.db")
    set_flag(home)
    owner = Owner(monkeypatch, home)
    seen = {}
    real = engram_backup.check_fts_integrity

    def spy(conn, *a, **kw):
        db_file = [r[2] for r in conn.execute("PRAGMA database_list")][0]
        parent = Path(db_file).parent
        seen["dir"] = parent
        seen["mode"] = stat.S_IMODE(os.stat(parent).st_mode)
        seen["db"] = db_file
        seen["kw"] = kw
        return real(conn, *a, **kw)
    monkeypatch.setattr(engram_backup, "check_fts_integrity", spy)
    rc, out, err = run(home, [], capsys)
    assert rc == 0, (out, err)
    assert "'status': 'ok'" in out and "path=owner-snapshot" in err, (out, err)
    assert owner.calls == ["ping", "snapshot"], owner.calls
    assert live_opens(home) == [], "flag ON and a live owner: the live store is never opened"
    assert seen["mode"] == 0o700, oct(seen["mode"])
    assert seen["kw"].get("time_limit_s") == 30 and seen["kw"].get("probe_k") is None
    assert seen["db"] == owner.snapshot_dests[0] or os.path.realpath(seen["db"]) == os.path.realpath(owner.snapshot_dests[0])
    snap_opens = [t for t in _CONNECTS if "mode=ro" in t]
    assert len(snap_opens) == 1 and _target_path(snap_opens[0]) == os.path.realpath(owner.snapshot_dests[0]), _CONNECTS
    assert not seen["dir"].exists(), "the private dir is removed on a normal exit"
    assert "-wal" not in err, "the sidecar line belongs to the direct route only"


def test_f2_the_private_dir_is_removed_when_the_check_fails_midway(home, capsys, monkeypatch):
    build_fts_store(home / "knowledge.db")
    set_flag(home)
    Owner(monkeypatch, home)
    seen = {}

    def boom(conn, *a, **kw):
        seen["dir"] = Path([r[2] for r in conn.execute("PRAGMA database_list")][0]).parent
        assert seen["dir"].exists()
        raise RuntimeError("planted failure mid-check")
    monkeypatch.setattr(engram_backup, "check_fts_integrity", boom)
    rc, out, err = run(home, [], capsys)
    assert rc == load_tool().UNAVAILABLE_EXIT and "fts_integrity_check: RuntimeError: planted failure" in err, (rc, err)
    assert not seen["dir"].exists(), "removed on EVERY exit, a failing one included"


# ----------------------------------------------------------------------------------------------- F3, F4

def test_f3_flag_on_owner_down_skips_and_never_opens_or_asks_for_a_snapshot(home, capsys, monkeypatch):
    build_fts_store(home / "knowledge.db")
    set_flag(home)
    owner = Owner(monkeypatch, home, ping=_unavailable("down"))
    rc, out, err = run(home, [], capsys)
    assert out.strip().splitlines() == [SKIP_LINE_DOWN], out
    skip = load_tool().SKIP_EXIT
    assert rc == skip and skip not in (0, 1, 2), rc
    assert live_opens(home) == [] and owner.calls == ["ping"], (owner.calls, _CONNECTS)


@pytest.mark.parametrize("reason", ["timeout", "protocol", "path_too_long", "local", "busy", "busy_or_stuck"])
def test_f4_every_other_unavailable_reason_is_inconclusive(home, capsys, monkeypatch, reason):
    build_fts_store(home / "knowledge.db")
    set_flag(home)
    owner = Owner(monkeypatch, home, ping=_unavailable(reason))
    rc, out, err = run(home, [], capsys)
    assert out.strip().splitlines() == ["SKIP fts-integrity: owner state inconclusive (%s)" % reason], out
    assert rc == load_tool().SKIP_EXIT
    assert live_opens(home) == [] and owner.calls == ["ping"]


def test_f4_a_rejected_ping_is_inconclusive(home, capsys, monkeypatch):
    build_fts_store(home / "knowledge.db")
    set_flag(home)
    Owner(monkeypatch, home, ping=lambda c: c.Rejected(reason="contract_mismatch", detail="old", remedy="restart"))
    rc, out, err = run(home, [], capsys)
    assert out.startswith("SKIP fts-integrity: owner state inconclusive (") and "contract_mismatch" in out, out
    assert rc == load_tool().SKIP_EXIT and live_opens(home) == []


def test_f4_a_ping_that_raises_is_inconclusive(home, capsys, monkeypatch):
    build_fts_store(home / "knowledge.db")
    set_flag(home)
    Owner(monkeypatch, home, ping=lambda c: OSError("boom"))
    rc, out, err = run(home, [], capsys)
    assert out.startswith("SKIP fts-integrity: owner state inconclusive (") and rc == load_tool().SKIP_EXIT
    assert live_opens(home) == []


@pytest.mark.parametrize("kind", ["unavailable_timeout", "indeterminate", "refused", "malformed"])
def test_f4_a_snapshot_that_is_not_a_clean_success_is_inconclusive_and_cleans_up(home, capsys, monkeypatch, kind):
    build_fts_store(home / "knowledge.db")
    set_flag(home)
    made = []

    def snap(c, dest):
        made.append(Path(dest).parent)
        Path(dest).write_bytes(b"partial")  # a possibly-partial file the tool must not trust
        if kind == "unavailable_timeout":
            return _unavailable("timeout")(c)
        if kind == "indeterminate":
            return c.Rejected(reason="deadline_exceeded", detail="d", remedy="r", commit="indeterminate")
        if kind == "refused":
            return c.Rejected(reason="busy", detail="d", remedy="r")
        return c.Ok(result={"dest_path": "/elsewhere"})
    Owner(monkeypatch, home, snapshot=snap)
    rc, out, err = run(home, [], capsys)
    assert out.startswith("SKIP fts-integrity: owner state inconclusive ("), out
    assert rc == load_tool().SKIP_EXIT
    assert live_opens(home) == [] and not [t for t in _CONNECTS if "mode=ro" in t], \
        "a snapshot that is not a clean success is never opened"
    assert made and not made[0].exists()


# ----------------------------------------------------------------------------------------------- F5

@pytest.mark.parametrize("route", ["off", "snapshot", "down"])
def test_f5_no_route_copies_the_store_file_or_opens_it_as_a_file(home, capsys, monkeypatch, route):
    build_fts_store(home / "knowledge.db")
    copies = []
    for name in ("copy", "copy2", "copyfile", "copyfileobj", "copytree", "move"):
        monkeypatch.setattr(shutil, name, lambda *a, _n=name, **k: copies.append(_n))
    if route != "off":
        set_flag(home)
        Owner(monkeypatch, home, ping=_unavailable("down") if route == "down" else None)
    run(home, [], capsys)
    assert copies == [], copies
    live = os.path.realpath(str(home / "knowledge.db"))
    assert [p for p in _FILE_OPENS if os.path.realpath(p) == live] == [], _FILE_OPENS
    src = TOOL.read_text()
    assert not re.search(r"shutil\.(copy|copy2|copyfile|copyfileobj|copytree)\b", src.replace("shutil.rmtree", "")), \
        "the tool never calls shutil copy*"


# ----------------------------------------------------------------------------------------------- X: exit codes

def _direct_conn(factory_args):
    return lambda mod: setattr(mod, "_open_direct", lambda p: _poisoning_factory(p, *factory_args))


ALL_TERMS = {'"claim"', '"apple"', '"banana"', '"cherry"', '"damson"', '"elder"', '"fig"', '"grape"', '"hazel"',
             '"iris"', '"juniper"'}


@pytest.mark.parametrize("status,expected_rc,how", [
    ("ok", 0, None),
    ("mismatch", 1, (ALL_TERMS, "ranked")),
    ("partial", 3, ({'"apple"'}, "plain")),
])
def test_x1_each_answer_status_maps_to_its_exit_code_through_main(home, capsys, status, expected_rc, how):
    db = build_fts_store(home / "knowledge.db")
    patch = None if how is None else (lambda mod: setattr(mod, "_open_direct",
                                                          lambda p: _poisoning_factory(db, *how)))
    rc, out, err = run(home, [], capsys, patch=patch)
    assert ("'status': '%s'" % status) in out, out
    assert rc == expected_rc, (status, rc, out)


def test_x1_status_unavailable_is_exit_4_through_main(home, capsys):
    con = sqlite3.connect(str(home / "knowledge.db"))
    con.execute("CREATE TABLE nodes (id TEXT)")  # a store with no nodes_fts: the probe cannot run
    con.commit()
    con.close()
    rc, out, err = run(home, [], capsys)
    assert "'status': 'unavailable'" in out and rc == 4, (rc, out)


def test_x1_the_time_limit_partial_is_exit_3_through_main(home, capsys, monkeypatch):
    build_fts_store(home / "knowledge.db")
    _fake_clock(monkeypatch)
    rc, out, err = run(home, [], capsys, patch=lambda mod: setattr(mod, "TIME_LIMIT_S", 3.5))
    assert "'reason': 'time limit'" in out and rc == 3, (rc, out)


def test_x2_a_file_that_is_not_a_database_is_exit_4(home, capsys):
    bad = home / "garbage.db"
    bad.write_bytes(b"this is not a sqlite database" * 50)
    rc, out, err = run(home, ["--db", str(bad)], capsys)
    assert "'status': 'unavailable'" in out and rc == 4, (rc, out, err)


def test_x2_a_home_with_no_store_is_exit_6(home, capsys):
    rc, out, err = run(home, [], capsys)
    assert rc == 6 and "FileNotFoundError" in err and out == "", (rc, out, err)


def test_x2_a_relative_engram_home_is_exit_2(home, capsys, monkeypatch):
    monkeypatch.setenv("ENGRAM_HOME", "relative/home")
    rc, out, err = run(home, [], capsys)
    assert rc == 2 and "ENGRAM_HOME must be an absolute path" in err and out == "", (rc, out, err)


def test_x3_argparse_usage_error_still_exits_2_unchanged(home, capsys):
    rc, out, err = run(home, ["--no-such-flag"], capsys)
    assert rc == 2 and "usage:" in err, (rc, err)


def _raise(exc):
    def _f(*a, **k):
        raise exc
    return _f


def test_x4_an_unexpected_error_on_the_snapshot_route_exits_4_and_removes_the_dir(home, capsys, monkeypatch):
    build_fts_store(home / "knowledge.db")
    set_flag(home)
    owner = Owner(monkeypatch, home)
    rc, out, err = run(home, [], capsys, patch=lambda mod: setattr(
        mod, "_open_snapshot", _raise(sqlite3.OperationalError("planted open failure"))))
    assert rc == 4 and "fts_integrity_check: OperationalError: planted open failure" in err, (rc, err)
    assert owner.snapshot_dests and not Path(owner.snapshot_dests[0]).parent.exists()
    assert len([ln for ln in err.splitlines() if "OperationalError" in ln]) == 1


def test_x4_an_import_error_in_the_check_on_the_snapshot_route_exits_4_and_removes_the_dir(home, capsys, monkeypatch):
    build_fts_store(home / "knowledge.db")
    set_flag(home)
    owner = Owner(monkeypatch, home)
    rc, out, err = run(home, [], capsys, patch=lambda mod: setattr(mod, "_check", _raise(ImportError("no module"))))
    assert rc == 4 and "fts_integrity_check: ImportError: no module" in err, (rc, err)
    assert owner.snapshot_dests and not Path(owner.snapshot_dests[0]).parent.exists()


def test_x4_an_import_error_in_the_check_on_the_direct_route_exits_4(home, capsys):
    build_fts_store(home / "knowledge.db")
    rc, out, err = run(home, [], capsys, patch=lambda mod: setattr(mod, "_check", _raise(ImportError("no module"))))
    assert rc == 4 and "fts_integrity_check: ImportError: no module" in err, (rc, err)


@pytest.mark.parametrize("answer", [{"status": "weird"}, None, "ok", {"no_status": 1}])
def test_x5_an_unknown_status_or_a_non_dict_answer_exits_4_never_1(home, capsys, monkeypatch, answer):
    build_fts_store(home / "knowledge.db")
    patch = lambda mod: monkeypatch.setattr(engram_backup, "check_fts_integrity", lambda *a, **k: answer)  # noqa: E731
    rc, out, err = run(home, [], capsys, patch=patch)
    assert rc == 4, (answer, rc, out, err)
    assert rc != 1


# ----------------------------------------------------------------------------------------------- D1, D2

def test_d1_skill_step_55_runs_the_tool_and_names_the_two_new_verdicts():
    text = SKILL.read_text()
    start = text.index("## Step 5.5")
    step = text[start:text.index("\n---\n", start)]
    assert "sqlite3.connect(" not in step, "Step 5.5 must not hand the agent a connect of the store"
    assert "fts_integrity_check.py" in step
    assert re.search(r"\*\*SKIP[^*]*\*\*", step) and "not a pass" in step
    assert "PARTIAL (time limit)" in step and "N of M" in step
    flat = " ".join(step.split())  # the prose is hard-wrapped
    assert "none of them showed damage" in flat and "`unprobed` terms that could not be probed" in flat
    assert "all came back clean" not in flat
    assert "Exit 4 also covers an unexpected tool error" in flat
    assert "30 s" in step


def _ledger_row(n):
    for ln in LEDGER.read_text().splitlines():
        if re.match(r"^\|\s*%d\s*\|\s*`" % n, ln):
            return ln
    raise AssertionError("no ledger row %d" % n)


def test_d2_ledger_row_44_is_behind_flag_row_43_stays_direct_and_the_ceiling_is_13():
    # The name is kept for a stable test id; the number in it ("13") is historical. This cell pins no global number:
    # the ledger's direct ceiling moves with every PR that moves a row onto a flag, and `check_2652_ledger.py` (run in
    # `test_d2_the_ledger_checker_passes` below) already refuses a ledger whose ceiling differs from its direct count.
    # Row 43 (the schema-version snippet) left the ledger with its connect line in #2652 row 43's PR.
    r44 = _ledger_row(44)
    cells = [c.strip() for c in r44.strip().strip("|").split("|")]
    assert "behind-flag" in cells and "direct" not in cells, cells
    assert FLAG_KEY in r44 and "fts_integrity_check.py" in r44
    assert "may" in r44 and "-wal" in r44 and "-shm" in r44 and "0-byte" in r44
    assert "`selftest --smoke` runs the pytest suite on fixtures; not audited for live-store opens by this unit" in r44
    text = LEDGER.read_text()
    assert not re.search(r"^\| 43 \|", text, re.M), "row 43 has no connect line left"


def test_d2_the_ledger_checker_passes():
    proc = subprocess.run([sys.executable, str(REPO / "tools" / "check_2652_ledger.py"), "--root", str(REPO)],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
