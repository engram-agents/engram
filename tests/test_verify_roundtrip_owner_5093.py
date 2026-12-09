"""engram-alpha#5093 (part of #2652, ledger row 6) -- `engram_backup.py verify <src_db>` reads one owner snapshot.

Behind `engramd.verify_roundtrip_reads_via_owner` (default OFF) the CLI verify command, when `<src_db>` is
this home's store, asks the engramd owner for ONE snapshot into a 0700 temp dir, runs `verify_roundtrip` on
THAT copy and removes the copy. `verify_roundtrip()` itself stays "path in, report out": no flag logic, no
owner contact. The gate lives in the CLI (`_main`), the way U15's `_main_via_owner` does.

Contract (each cell written before the implementation; V1, V3, V9 are green on the unmodified code, V2 and
V4-V8 are red):

  V1  flag OFF / absent / malformed config / flag unreadable: exactly today's line and exit 0, the owner
      never contacted.
  V2  flag ON, src_db is this home's store, owner answers: ONE snapshot into a 0700 temp dir, the report is of
      THAT copy, the line has V1's shape, exit 0, temp dir removed, the live store never opened.
  V3  flag ON, src_db is any OTHER file: the direct path, the owner never contacted.
  V4  flag ON, store is this home's, owner DOWN: exit 1, ONE stderr line naming the reason and that the live
      store was not read, nothing on stdout, temp dir removed, no fallback to a direct read.
  V5  the same when the owner REFUSES (a typed Rejected).
  V6  the same when the answer is INDETERMINATE (connection dropped; Rejected with commit "indeterminate").
  V7  the same when the owner answers Ok but MALFORMED (a different path, a non-dict, no file).
  V8  flag ON, verify_roundtrip raises: the exception propagates, the temp dir is removed anyway.
  V9  verify_roundtrip(path) called directly: unchanged (signature, report, no owner contact even flag ON).

Two controls make "the live store is never opened" discriminate rather than merely pass:
  (a) the owner's snapshot and the live store hold DIFFERENT numbers of nodes, so the printed `nodes=N` says
      which file was read;
  (b) the live file is made unreadable (chmod 000) in V2 and V4-V7; the flag-OFF run on that same setup is
      shown to FAIL on the file, so the file really was unreadable.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from _fake_owner import SnapshotOwner, Spy, live_connects

REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_ENGRAM = str(REPO_ROOT / "src" / "engram")
if _SRC_ENGRAM not in sys.path:
    sys.path.insert(0, _SRC_ENGRAM)

import engram_backup  # noqa: E402
import engram_core  # noqa: E402

ENGRAM_BACKUP = REPO_ROOT / "src" / "engram" / "engram_backup.py"
FLAG_KEY = "verify_roundtrip_reads_via_owner"
TMP_PREFIX = ".engram-vr-owner-"
N_LIVE = 30   # nodes in the live store
N_SNAP = 12   # nodes in the owner's snapshot: DIFFERENT, so a printed nodes=N says which file was read
assert N_LIVE != N_SNAP

LINE_RE = re.compile(r"^round-trip OK: nodes=(\d+) fts_hits=(\d+) dump=\d+\.\d\dMB stmts=\d+\n$")

needs_non_root = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="chmod 000 does not stop root from reading"
)


@pytest.fixture(autouse=True)
def _restore_imports():
    mods, path = dict(sys.modules), list(sys.path)
    yield
    for name in [n for n in sys.modules if n not in mods]:
        del sys.modules[name]
    for name, mod in mods.items():
        if sys.modules.get(name) is not mod:
            sys.modules[name] = mod
    sys.path[:] = path


@pytest.fixture
def home(monkeypatch):
    """A temp ENGRAM_HOME (short, under /tmp: an AF_UNIX path is <= 104 bytes) and a temp HOME, so a red run
    can never reach the real seat's store."""
    d = Path(tempfile.mkdtemp(prefix="vr5093-", dir="/tmp"))
    fake_home = Path(tempfile.mkdtemp(prefix="vr5093-home-", dir="/tmp"))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("ENGRAM_HOME", str(d))
    monkeypatch.delenv("ENGRAM_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    try:
        yield d
    finally:
        for p in (d, fake_home):
            for f in p.rglob("*"):
                with contextlib.suppress(OSError):
                    f.chmod(0o700 if f.is_dir() else 0o600)
            shutil.rmtree(p, ignore_errors=True)


def make_store(path: Path, nodes: int) -> Path:
    old = os.environ.get("ENGRAM_HOME")
    os.environ["ENGRAM_HOME"] = str(path.parent)
    try:
        conn = sqlite3.connect(str(path))
        conn.row_factory = sqlite3.Row
        engram_core._run_db_one_time_setup(conn)
        conn.row_factory = None
        for i in range(nodes):
            conn.execute(
                "INSERT INTO nodes (id, type, claim, quoted_text, created_at) VALUES (?, 'observation', ?, ?, ?)",
                (f"ob_{i:04d}", f"claim {i} migration", f"quote {i}" if i % 3 == 0 else None,
                 f"2026-01-01T00:00:{i:02d}"))
        for i in range(1, nodes):
            conn.execute(
                "INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, 'supports', ?)",
                (f"ob_{i:04d}", f"ob_{i - 1:04d}", "2026-01-02T00:00:00"))
        conn.commit()
        conn.close()
    finally:
        if old is None:
            os.environ.pop("ENGRAM_HOME", None)
        else:
            os.environ["ENGRAM_HOME"] = old
    return path


@pytest.fixture
def live(home):
    return make_store(home / "knowledge.db", N_LIVE)


@pytest.fixture
def view(home):
    """The store as the OWNER sees it: a different node count from the live file."""
    return make_store(home / "owner-view.db", N_SNAP)


class ViewOwner(SnapshotOwner):
    """A SnapshotOwner whose snapshot is a copy of `view_db`, not of home/knowledge.db: the owner's own
    consistent view, which differs from the live file here so that reading the live file would print a
    different node count (control a)."""

    def __init__(self, home, view_db, behavior="ok"):
        super().__init__(home, behavior)
        self.view_db = Path(view_db)

    def _copy(self, dest: str, *, drop_edges=False) -> None:
        src = sqlite3.connect(self.view_db.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            dst = sqlite3.connect(dest)
            try:
                src.backup(dst)
                if drop_edges:
                    dst.execute("DELETE FROM edges")
                    dst.commit()
            finally:
                dst.close()
        finally:
            src.close()


def set_flag(home: Path, value=True) -> None:
    (home / "config.json").write_text(json.dumps({"engramd": {FLAG_KEY: value}}), encoding="utf-8")


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = engram_backup._main(argv)
    return rc, out.getvalue(), err.getvalue()


def fmt(rep: dict) -> str:
    """The line the CLI prints today for a report (copied from the CLI so a changed shape is red)."""
    return (f"round-trip OK: nodes={rep['nodes']} fts_hits={rep['fts_hits']} "
            f"dump={rep['bytes']/1024/1024:.2f}MB stmts={rep['statements']}\n")


@contextlib.contextmanager
def unreadable(path: Path):
    path.chmod(0)
    try:
        yield
    finally:
        path.chmod(0o600)


def vr_tmpdirs(spy: Spy) -> list:
    return [p for (p, _d, prefix) in spy.mkdtemps if prefix == TMP_PREFIX]


def assert_no_owner_contact(owner) -> None:
    assert owner.requests == [], owner.requests


# ---- V1: flag OFF is today's behaviour -------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["false", "absent_config", "malformed_config", "non_boolean", "other_key_on"])
def test_v1_flag_off_is_todays_line_and_never_contacts_the_owner(home, live, view, monkeypatch, mode):
    if mode == "false":
        set_flag(home, False)
    elif mode == "malformed_config":
        (home / "config.json").write_text("{not json", encoding="utf-8")
    elif mode == "non_boolean":
        set_flag(home, "yes")
    elif mode == "other_key_on":
        (home / "config.json").write_text(json.dumps({"engramd": {"backup_reads_via_owner": True}}), encoding="utf-8")
    want = fmt(engram_backup.verify_roundtrip(str(live)))
    spy = Spy().install(monkeypatch)
    with ViewOwner(home, view) as owner:
        rc, so, se = run_cli(["verify", str(live)])
    assert rc == 0 and se == "", (rc, so, se)
    assert so == want and f"nodes={N_LIVE} " in so, (so, want)
    assert_no_owner_contact(owner)
    assert vr_tmpdirs(spy) == []


def test_v1_a_flag_that_cannot_be_read_is_off_with_the_resolvers_one_stderr_line(home, live, view, monkeypatch):
    set_flag(home)  # ON in the config, but the runtime bundle that reads it is broken
    import tools._owner_read as owner_read  # the module the CLI reaches the resolver through

    def broken(name):
        raise ImportError("planted: no runtime bundle")

    monkeypatch.setattr(owner_read, "import_runtime", broken)
    want = fmt(engram_backup.verify_roundtrip(str(live)))
    with ViewOwner(home, view) as owner:
        rc, so, se = run_cli(["verify", str(live)])
    assert rc == 0 and so == want, (rc, so, se)
    assert se.count("\n") == 1 and se.startswith(f"engramd.{FLAG_KEY}: engramd_owner_flags failed: "), se
    assert_no_owner_contact(owner)


# ---- V2: flag ON, this home's store, owner answers -------------------------------------------------------

def check_v2(home, live, view, monkeypatch):
    set_flag(home)
    spy = Spy().install(monkeypatch)
    with ViewOwner(home, view) as owner:
        rc, so, se = run_cli(["verify", str(live)])
    assert rc == 0 and se == "", (rc, so, se)
    m = LINE_RE.match(so)
    assert m, so
    assert int(m.group(1)) == N_SNAP, f"printed nodes={m.group(1)}: the report is not of the owner's snapshot ({N_SNAP})"
    assert len(owner.snapshot_requests) == 1, owner.snapshot_requests
    dest = owner.snapshot_requests[0]
    tmp = Path(dest).parent
    assert tmp.name.startswith(TMP_PREFIX), tmp
    assert owner.dest_dir_modes == [0o700], owner.dest_dir_modes
    assert not tmp.exists(), "the temp dir with the full-store copy was not removed"
    assert vr_tmpdirs(spy) == [str(tmp)]
    assert live_connects(spy, live) == [], spy.connects
    assert any(str(tmp) in c for c in spy.connects), ("vacuous: the CLI never opened the snapshot", spy.connects)


def test_v2_flag_on_verifies_the_owners_snapshot_and_never_opens_the_live_store(home, live, view, monkeypatch):
    check_v2(home, live, view, monkeypatch)


@needs_non_root
def test_v2_with_the_live_file_unreadable_the_run_still_succeeds(home, live, view, monkeypatch):
    with unreadable(live):
        check_v2(home, live, view, monkeypatch)


@needs_non_root
def test_v2_control_the_same_unreadable_setup_with_the_flag_off_fails_on_the_file(home, live, view, monkeypatch):
    set_flag(home, False)
    with unreadable(live):
        with pytest.raises(sqlite3.OperationalError):
            run_cli(["verify", str(live)])


def test_v2_the_real_script_entry_point_does_the_same(home, live, view):
    """The CLI as the repair script and an operator run it: `python engram_backup.py verify <db>` in a child
    process (the script-mode import of tools._owner_read, not the in-process one)."""
    set_flag(home)
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "CLAUDE_PLUGIN_ROOT", "ENGRAM_RUNTIME_DIR")}
    with ViewOwner(home, view) as owner:
        r = subprocess.run([sys.executable, str(ENGRAM_BACKUP), "verify", str(live)],
                           capture_output=True, text=True, env=env, cwd=str(home), timeout=120)
    assert r.returncode == 0, (r.stdout, r.stderr)
    m = LINE_RE.match(r.stdout)
    assert m and int(m.group(1)) == N_SNAP, r.stdout
    assert len(owner.snapshot_requests) == 1
    assert not Path(owner.snapshot_requests[0]).parent.exists()


# ---- V3: any other file is read directly ---------------------------------------------------------------

def test_v3_flag_on_another_file_takes_the_direct_path_and_never_contacts_the_owner(home, live, view, monkeypatch, tmp_path):
    set_flag(home)
    other = str(shutil.copy(live, tmp_path / "copy.db"))
    want = fmt(engram_backup.verify_roundtrip(other))
    spy = Spy().install(monkeypatch)
    with ViewOwner(home, view) as owner:
        rc, so, se = run_cli(["verify", other])
    assert rc == 0 and se == "" and so == want and f"nodes={N_LIVE} " in so, (rc, so, se)
    assert_no_owner_contact(owner)
    assert vr_tmpdirs(spy) == []


# ---- V4-V7: flag ON, this home's store, the owner does not give a trustworthy snapshot -------------------

NOT_READ = re.compile(r"not reading the store directly|did not fall back to reading the live store", re.IGNORECASE)

FAILURES = [
    # (id, owner behavior, a word the one stderr line must carry to name the reason)
    ("v4_down", None, "down"),
    ("v5_rejected", "rejected", "snapshot_failed"),
    ("v6_indeterminate_rejected", "indeterminate", "indeterminate"),
    ("v6_connection_dropped", "drop", "indeterminate"),
    ("v7_other_dest", "other_dest", "malformed"),
    ("v7_non_dict", "non_dict", "malformed"),
    ("v7_no_file", "no_file", "no regular file"),
]


def check_failure(home, live, view, monkeypatch, behavior, reason):
    set_flag(home)
    spy = Spy().install(monkeypatch)
    if behavior is None:  # owner DOWN: nothing listens on the socket
        rc, so, se = run_cli(["verify", str(live)])
        owner = None
    else:
        with ViewOwner(home, view, behavior) as owner:
            rc, so, se = run_cli(["verify", str(live)])
        assert len(owner.snapshot_requests) == 1, "the CLI never asked the owner for a snapshot"
    assert rc == 1, (rc, so, se)
    assert so == "", so
    assert se.endswith("\n") and se.count("\n") == 1, f"not ONE stderr line: {se!r}"
    assert se.startswith("error:") and reason in se.lower(), (reason, se)
    assert NOT_READ.search(se), f"does not say the live store was not read: {se!r}"
    assert live_connects(spy, live) == [], spy.connects  # no fallback to a direct read
    tmps = vr_tmpdirs(spy)
    assert len(tmps) == 1 and not Path(tmps[0]).exists(), tmps
    # the file at dest_path is never opened, whatever the owner left there
    assert not any(tmps[0] in c for c in spy.connects) and not any(tmps[0] in o for o in spy.opens), (spy.connects, spy.opens)


@pytest.mark.parametrize("case", FAILURES, ids=[c[0] for c in FAILURES])
def test_v4_to_v7_an_untrustworthy_snapshot_is_exit_1_with_one_line_and_no_fallback(home, live, view, monkeypatch, case):
    _id, behavior, reason = case
    check_failure(home, live, view, monkeypatch, behavior, reason)


@needs_non_root
@pytest.mark.parametrize("case", FAILURES, ids=[c[0] for c in FAILURES])
def test_v4_to_v7_with_the_live_file_unreadable_the_refusal_is_the_same(home, live, view, monkeypatch, case):
    """A direct fallback would die on the unreadable file with a traceback instead of this clean refusal."""
    _id, behavior, reason = case
    with unreadable(live):
        check_failure(home, live, view, monkeypatch, behavior, reason)


# ---- V8: the exception propagates, the temp dir goes anyway --------------------------------------------

def test_v8_a_verify_roundtrip_failure_propagates_and_the_temp_dir_is_removed(home, live, view, monkeypatch):
    set_flag(home)
    seen = []

    def boom(path):
        seen.append(path)
        raise AssertionError("planted divergence")

    monkeypatch.setattr(engram_backup, "verify_roundtrip", boom)
    spy = Spy().install(monkeypatch)
    with ViewOwner(home, view) as owner:
        with pytest.raises(AssertionError, match="planted divergence"):
            run_cli(["verify", str(live)])
    assert len(owner.snapshot_requests) == 1, "the CLI never asked the owner for a snapshot"
    assert seen == [owner.snapshot_requests[0]], (seen, owner.snapshot_requests)  # the copy, never the live path
    tmps = vr_tmpdirs(spy)
    assert len(tmps) == 1 and not Path(tmps[0]).exists(), tmps


# ---- V9: verify_roundtrip itself is untouched -----------------------------------------------------------

def test_v9_verify_roundtrip_called_directly_is_path_in_report_out_and_never_contacts_the_owner(home, live, view, monkeypatch):
    import inspect

    assert list(inspect.signature(engram_backup.verify_roundtrip).parameters) == ["src_db_path"]
    set_flag(home)  # even with the flag ON: the function has no flag logic
    spy = Spy().install(monkeypatch)
    with ViewOwner(home, view) as owner:
        rep = engram_backup.verify_roundtrip(str(live))
    assert rep["nodes"] == N_LIVE and set(rep) >= {"nodes", "fts_hits", "bytes", "statements"}, rep
    assert_no_owner_contact(owner)
    assert vr_tmpdirs(spy) == []
