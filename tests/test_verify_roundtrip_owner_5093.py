"""engram-alpha#5093 (part of #2652, ledger rows 3, 5, 6) -- the `engram_backup.py` CLI and the live store.

Behind ONE flag, `engramd.engram_backup_cli_reads_via_owner` (default OFF), the two CLI verbs that read a
store, `verify <src_db>` and `dump <src_db> <out_sql>`, ask the engramd owner for ONE snapshot into a 0700
temp dir when `<src_db>` is this home's store, run on THAT copy and remove it. `verify_roundtrip()` and
`dump_stripped()` stay "path in, result out": no flag logic, no owner contact. The gate lives in the CLI.
The third verb, `rebuild-fts <db>`, writes in place, so no snapshot can serve it: it REFUSES this home's
store, always, whatever the flag says (ledger row 5's rewrite is S-2, out of scope here).

Contract. Every V cell runs once per verb ("verify" is V1-V9, "dump" is D1-D9: the same cells, the same ids
with the verb as the parameter):

  V1  flag OFF / absent / malformed config / another flag ON / the retired round-1 flag name ON / flag
      unreadable: exactly today's output and exit 0, the owner never contacted.
  V2  flag ON, src_db is this home's store, owner answers: ONE snapshot into a 0700 temp dir, the run is of
      THAT copy, today's output shape, exit 0, temp dir removed, the live store never opened.
  V3  flag ON, src_db is any OTHER file: the direct path, the owner never contacted.
  V4  flag ON, store is this home's, owner DOWN: exit 1, ONE stderr line naming the reason and that the live
      store was not read, nothing on stdout, temp dir removed, no fallback to a direct read.
  V5  the same when the owner REFUSES.      V6  ... INDETERMINATE (dropped; Rejected indeterminate).
  V7  ... answers Ok but MALFORMED (a different path, a non-dict, no file).
  V8  the direct function raises: the exception propagates, the temp dir is removed anyway.
  V9  the direct function called directly: unchanged (signature, result, no owner contact even flag ON).
  D+  (dump only) on any failure `out_sql` is not created, and an existing one keeps its bytes.

  R1  rebuild-fts on a COPY behaves exactly as today.
  R2  on this home's store it is refused (exit 2, one stderr line naming "copy"); the file's bytes and the
      FTS index are UNCHANGED (the live index is made stale first, so a rebuild WOULD change it).
  R3  the refusal does not depend on the flag (absent, false, true), and contacts no owner.
  R4  a symlink to the live store and a relative spelling of its path are refused (resolved paths).
  R5  a copy that merely shares the basename `knowledge.db` in another directory is NOT refused.

Two controls make "the live store is never opened" discriminate rather than merely pass:
  (a) the owner's snapshot and the live store hold DIFFERENT numbers of nodes, so what the run reports says
      which file was read;
  (b) the live file is made unreadable (chmod 000) in V2 and V4-V7; the flag-OFF run on that same setup is
      shown to FAIL on the file, so the file really was unreadable.
"""

from __future__ import annotations

import contextlib
import hashlib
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
FLAG_KEY = "engram_backup_cli_reads_via_owner"
RETIRED_FLAG_KEY = "verify_roundtrip_reads_via_owner"  # round 1's name: it must switch nothing on any more
TMP_PREFIX = ".engram-cli-owner-"
N_LIVE = 30   # nodes in the live store
N_SNAP = 12   # nodes in the owner's snapshot: DIFFERENT, so what a run reports says which file was read
assert N_LIVE != N_SNAP

VERBS = ["verify", "dump"]
DIRECT_FN = {"verify": "verify_roundtrip", "dump": "dump_stripped"}
LINE_RE = {
    "verify": re.compile(r"^round-trip OK: nodes=(\d+) fts_hits=(\d+) dump=\d+\.\d\dMB stmts=\d+\n$"),
    "dump": re.compile(r"^dump: \d+ stmts, \d+\.\d\d MB \(fts_excluded=\w+ vec_excluded=\w+\)\n$"),
}
NODE_INSERT = re.compile(r'^INSERT INTO "nodes" ', re.MULTILINE)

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


@pytest.fixture(autouse=True)
def _private_system_tmpdir(monkeypatch, tmp_path_factory):
    """The CLI sweeps stale `.engram-cli-owner-*` dirs from the system temp dir at the start of every run (#5105),
    so a cell that runs `verify`/`dump` and asserts an empty stderr must not look at the HOST's real temp dir: a
    real orphan there would redden it once. Point TMPDIR (and the cached tempfile.tempdir) at a per-test dir."""
    d = tmp_path_factory.mktemp("systmp")
    monkeypatch.setenv("TMPDIR", str(d))
    monkeypatch.setattr(tempfile, "tempdir", None)
    yield d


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
    consistent view, which differs from the live file here so that reading the live file would report a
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


def set_flag(home: Path, value=True, key: str = FLAG_KEY) -> None:
    (home / "config.json").write_text(json.dumps({"engramd": {key: value}}), encoding="utf-8")


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = engram_backup._main(argv)
    return rc, out.getvalue(), err.getvalue()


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


class Verb:
    """What differs between the two verbs, so every cell is written once."""

    def __init__(self, name: str, home: Path):
        self.name = name
        self.out = home / "out.sql"

    def argv(self, src) -> list:
        return ["verify", str(src)] if self.name == "verify" else ["dump", str(src), str(self.out)]

    def nodes(self, so: str) -> int:
        """How many nodes the run covered: verify prints it; dump's file holds one INSERT per node."""
        if self.name == "verify":
            return int(LINE_RE["verify"].match(so).group(1))
        return len(NODE_INSERT.findall(self.out.read_text(encoding="utf-8")))

    def direct_line(self, path, scratch: Path) -> str:
        """The line today's CLI prints for `path`, computed by the direct function and the CLI's own format."""
        if self.name == "verify":
            rep = engram_backup.verify_roundtrip(str(path))
            return (f"round-trip OK: nodes={rep['nodes']} fts_hits={rep['fts_hits']} "
                    f"dump={rep['bytes']/1024/1024:.2f}MB stmts={rep['statements']}\n")
        stats = engram_backup.dump_stripped(str(path), str(scratch / "expect.sql"))
        return (f"dump: {stats['statements']} stmts, {stats['bytes']/1024/1024:.2f} MB "
                f"(fts_excluded={stats['fts_excluded']} vec_excluded={stats['vec_excluded']})\n")


@pytest.fixture(params=VERBS)
def verb(request, home):
    return Verb(request.param, home)


# ---- V1: flag OFF is today's behaviour -------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["false", "absent_config", "malformed_config", "non_boolean", "other_key_on",
                                  "retired_name_on"])
def test_v1_flag_off_is_todays_line_and_never_contacts_the_owner(home, live, view, monkeypatch, verb, mode):
    if mode == "false":
        set_flag(home, False)
    elif mode == "malformed_config":
        (home / "config.json").write_text("{not json", encoding="utf-8")
    elif mode == "non_boolean":
        set_flag(home, "yes")
    elif mode == "other_key_on":
        set_flag(home, True, key="backup_reads_via_owner")
    elif mode == "retired_name_on":
        set_flag(home, True, key=RETIRED_FLAG_KEY)
    want = verb.direct_line(live, home)
    spy = Spy().install(monkeypatch)
    with ViewOwner(home, view) as owner:
        rc, so, se = run_cli(verb.argv(live))
    assert rc == 0 and se == "", (rc, so, se)
    assert so == want, (so, want)
    assert verb.nodes(so) == N_LIVE
    assert_no_owner_contact(owner)
    assert vr_tmpdirs(spy) == []


def test_v1_a_flag_that_cannot_be_read_is_off_with_the_resolvers_one_stderr_line(home, live, view, monkeypatch, verb):
    set_flag(home)  # ON in the config, but the runtime bundle that reads it is broken
    import tools._owner_read as owner_read  # the module the CLI reaches the resolver through

    def broken(name):
        raise ImportError("planted: no runtime bundle")

    monkeypatch.setattr(owner_read, "import_runtime", broken)
    want = verb.direct_line(live, home)
    with ViewOwner(home, view) as owner:
        rc, so, se = run_cli(verb.argv(live))
    assert rc == 0 and so == want, (rc, so, se)
    assert se.count("\n") == 1 and se.startswith(f"engramd.{FLAG_KEY}: engramd_owner_flags failed: "), se
    assert_no_owner_contact(owner)


# ---- V2: flag ON, this home's store, owner answers -------------------------------------------------------

def check_v2(home, live, view, monkeypatch, verb, src=None):
    """`src` is the spelling of the store handed to the CLI (default: the live path itself)."""
    set_flag(home)
    spy = Spy().install(monkeypatch)
    with ViewOwner(home, view) as owner:
        rc, so, se = run_cli(verb.argv(live if src is None else src))
    assert rc == 0 and se == "", (rc, so, se)
    assert LINE_RE[verb.name].match(so), so
    got = verb.nodes(so)
    assert got == N_SNAP, f"covered nodes={got}: the run is not of the owner's snapshot ({N_SNAP})"
    assert len(owner.snapshot_requests) == 1, owner.snapshot_requests
    dest = owner.snapshot_requests[0]
    tmp = Path(dest).parent
    assert tmp.name.startswith(TMP_PREFIX), tmp
    assert owner.dest_dir_modes == [0o700], owner.dest_dir_modes
    assert not tmp.exists(), "the temp dir with the full-store copy was not removed"
    assert vr_tmpdirs(spy) == [str(tmp)]
    assert live_connects(spy, live) == [], spy.connects
    assert any(str(tmp) in c for c in spy.connects), ("vacuous: the CLI never opened the snapshot", spy.connects)


def test_v2_flag_on_runs_on_the_owners_snapshot_and_never_opens_the_live_store(home, live, view, monkeypatch, verb):
    check_v2(home, live, view, monkeypatch, verb)


@needs_non_root
def test_v2_with_the_live_file_unreadable_the_run_still_succeeds(home, live, view, monkeypatch, verb):
    with unreadable(live):
        check_v2(home, live, view, monkeypatch, verb)


@needs_non_root
def test_v2_control_the_same_unreadable_setup_with_the_flag_off_fails_on_the_file(home, live, view, monkeypatch, verb):
    set_flag(home, False)
    with unreadable(live):
        with pytest.raises(sqlite3.OperationalError):
            run_cli(verb.argv(live))


def test_v2_the_real_script_entry_point_does_the_same(home, live, view, verb):
    """The CLI as the repair script and an operator run it: `python engram_backup.py <verb> ...` in a child
    process (the script-mode import of tools._owner_read, not the in-process one)."""
    set_flag(home)
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "CLAUDE_PLUGIN_ROOT", "ENGRAM_RUNTIME_DIR")}
    with ViewOwner(home, view) as owner:
        r = subprocess.run([sys.executable, str(ENGRAM_BACKUP), *verb.argv(live)],
                           capture_output=True, text=True, env=env, cwd=str(home), timeout=120)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert LINE_RE[verb.name].match(r.stdout), r.stdout
    assert verb.nodes(r.stdout) == N_SNAP
    assert len(owner.snapshot_requests) == 1
    assert not Path(owner.snapshot_requests[0]).parent.exists()


# ---- V2b: the store is recognised by its RESOLVED path, not by its spelling ------------------------------

def test_v2b_a_symlink_to_the_store_is_served_from_the_owner_snapshot(home, live, view, monkeypatch, tmp_path, verb):
    link = tmp_path / "link.db"
    link.symlink_to(live)
    check_v2(home, live, view, monkeypatch, verb, src=str(link))


def test_v2b_a_relative_spelling_of_the_store_is_served_from_the_owner_snapshot(home, live, view, monkeypatch, tmp_path, verb):
    elsewhere = tmp_path / "cwd"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    rel = os.path.relpath(live, elsewhere)
    assert not os.path.isabs(rel) and rel != str(live)
    check_v2(home, live, view, monkeypatch, verb, src=rel)


def test_v2b_control_a_copy_sharing_the_basename_elsewhere_is_not_served_from_the_owner(home, live, view, monkeypatch, tmp_path, verb):
    set_flag(home)
    sub = tmp_path / "elsewhere"
    sub.mkdir()
    copy = str(shutil.copy(live, sub / "knowledge.db"))
    spy = Spy().install(monkeypatch)
    with ViewOwner(home, view) as owner:
        rc, so, se = run_cli(verb.argv(copy))
    assert rc == 0 and se == "" and verb.nodes(so) == N_LIVE, (rc, so, se)
    assert_no_owner_contact(owner)
    assert vr_tmpdirs(spy) == []


# ---- V1b: the flag cannot be read at all (the CLI's own except branch) ----------------------------------

CANNOT_READ_LINE = f"engramd.{FLAG_KEY}: engramd_owner_flags failed: "


def test_v1b_a_relative_engram_home_reads_off_with_one_stderr_line_and_the_direct_path(home, live, view, monkeypatch, tmp_path, verb):
    other = str(shutil.copy(live, tmp_path / "copy.db"))
    want = verb.direct_line(other, home)
    monkeypatch.setenv("ENGRAM_HOME", "relative/home")
    with ViewOwner(home, view) as owner:
        rc, so, se = run_cli(verb.argv(other))
    assert rc == 0 and so == want and verb.nodes(so) == N_LIVE, (rc, so, se)
    assert se == CANNOT_READ_LINE + "ValueError\n", se
    assert_no_owner_contact(owner)


def test_v1b_an_unimportable_owner_read_helper_reads_off_with_one_stderr_line_and_the_direct_path(home, live, view, monkeypatch, tmp_path, verb):
    import tools

    other = str(shutil.copy(live, tmp_path / "copy.db"))
    want = verb.direct_line(other, home)
    set_flag(home)
    monkeypatch.delattr(tools, "_owner_read", raising=False)
    monkeypatch.setitem(sys.modules, "tools._owner_read", None)  # `from tools import _owner_read` now raises ImportError
    with ViewOwner(home, view) as owner:
        rc, so, se = run_cli(verb.argv(other))
    assert rc == 0 and so == want and verb.nodes(so) == N_LIVE, (rc, so, se)
    assert se == CANNOT_READ_LINE + "ModuleNotFoundError\n", se
    assert_no_owner_contact(owner)


# ---- V3: any other file is read directly ---------------------------------------------------------------

def test_v3_flag_on_another_file_takes_the_direct_path_and_never_contacts_the_owner(home, live, view, monkeypatch, tmp_path, verb):
    set_flag(home)
    other = str(shutil.copy(live, tmp_path / "copy.db"))
    want = verb.direct_line(other, home)
    spy = Spy().install(monkeypatch)
    with ViewOwner(home, view) as owner:
        rc, so, se = run_cli(verb.argv(other))
    assert rc == 0 and se == "" and so == want and verb.nodes(so) == N_LIVE, (rc, so, se)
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


def check_failure(home, live, view, monkeypatch, verb, behavior, reason):
    set_flag(home)
    spy = Spy().install(monkeypatch)
    if behavior is None:  # owner DOWN: nothing listens on the socket
        rc, so, se = run_cli(verb.argv(live))
        owner = None
    else:
        with ViewOwner(home, view, behavior) as owner:
            rc, so, se = run_cli(verb.argv(live))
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
def test_v4_to_v7_an_untrustworthy_snapshot_is_exit_1_with_one_line_and_no_fallback(home, live, view, monkeypatch, verb, case):
    _id, behavior, reason = case
    check_failure(home, live, view, monkeypatch, verb, behavior, reason)


@needs_non_root
@pytest.mark.parametrize("case", FAILURES, ids=[c[0] for c in FAILURES])
def test_v4_to_v7_with_the_live_file_unreadable_the_refusal_is_the_same(home, live, view, monkeypatch, verb, case):
    """A direct fallback would die on the unreadable file with a traceback instead of this clean refusal."""
    _id, behavior, reason = case
    with unreadable(live):
        check_failure(home, live, view, monkeypatch, verb, behavior, reason)


@pytest.mark.parametrize("out_state", ["absent", "existing"])
@pytest.mark.parametrize("case", FAILURES, ids=[c[0] for c in FAILURES])
def test_d_a_failed_dump_does_not_create_or_modify_out_sql(home, live, view, monkeypatch, case, out_state):
    """The dump verb's own obligation: out_sql is the operator's file, so a refusal leaves it as it was."""
    dump = Verb("dump", home)
    before = None
    if out_state == "existing":
        dump.out.write_bytes(b"-- the operator's previous dump\n")
        before = dump.out.read_bytes()
    _id, behavior, reason = case
    check_failure(home, live, view, monkeypatch, dump, behavior, reason)
    if out_state == "absent":
        assert not dump.out.exists(), "a failed dump created out_sql"
    else:
        assert dump.out.read_bytes() == before, "a failed dump modified out_sql"
    assert not list(home.glob(".engram-bk-*")), "a temp copy of the store was left beside the source"


# ---- V8: the exception propagates, the temp dir goes anyway --------------------------------------------

def test_v8_a_direct_function_failure_propagates_and_the_temp_dir_is_removed(home, live, view, monkeypatch, verb):
    set_flag(home)
    seen = []

    def boom(path, *a, **k):
        seen.append(path)
        raise AssertionError("planted divergence")

    monkeypatch.setattr(engram_backup, DIRECT_FN[verb.name], boom)
    spy = Spy().install(monkeypatch)
    with ViewOwner(home, view) as owner:
        with pytest.raises(AssertionError, match="planted divergence"):
            run_cli(verb.argv(live))
    assert len(owner.snapshot_requests) == 1, "the CLI never asked the owner for a snapshot"
    assert seen == [owner.snapshot_requests[0]], (seen, owner.snapshot_requests)  # the copy, never the live path
    tmps = vr_tmpdirs(spy)
    assert len(tmps) == 1 and not Path(tmps[0]).exists(), tmps


# ---- V9: the direct functions are untouched ------------------------------------------------------------

def test_v9_the_direct_function_called_directly_is_path_in_result_out_and_never_contacts_the_owner(home, live, view, monkeypatch, verb):
    import inspect

    fn = getattr(engram_backup, DIRECT_FN[verb.name])
    want = ["src_db_path"] if verb.name == "verify" else ["src_db_path", "out_sql_path", "dumped_at"]
    assert list(inspect.signature(fn).parameters) == want
    set_flag(home)  # even with the flag ON: the function has no flag logic
    spy = Spy().install(monkeypatch)
    with ViewOwner(home, view) as owner:
        res = fn(str(live)) if verb.name == "verify" else fn(str(live), str(verb.out))
    assert (res["nodes"] == N_LIVE) if verb.name == "verify" else (res["statements"] > 0), res
    assert_no_owner_contact(owner)
    assert vr_tmpdirs(spy) == []


# ---- R1-R5: rebuild-fts refuses this home's store ------------------------------------------------------

def fts_hits(path: Path) -> int:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return conn.execute("SELECT count(*) FROM nodes_fts WHERE nodes_fts MATCH 'migration'").fetchone()[0]
    finally:
        conn.close()


def sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@pytest.fixture
def stale_live(live):
    """The live store with its FTS index emptied: a rebuild would change both its bytes and its hits."""
    conn = sqlite3.connect(str(live))
    conn.execute("INSERT INTO nodes_fts(nodes_fts) VALUES('delete-all')")
    conn.commit()
    conn.close()
    assert fts_hits(live) == 0, "the fixture failed to make the index stale"
    return live


def checkpointed_sha(path: Path) -> str:
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    return sha(path)


def test_r1_control_rebuild_fts_on_a_copy_behaves_as_today(home, stale_live, tmp_path):
    copy = tmp_path / "copy.db"
    shutil.copy(stale_live, copy)
    rc, so, se = run_cli(["rebuild-fts", str(copy)])
    assert (rc, so, se) == (0, "FTS rebuilt\n", ""), (rc, so, se)
    assert fts_hits(copy) == N_LIVE, "the control did not rebuild: R2's 'unchanged' would prove nothing"


def assert_refused(rc, so, se):
    assert rc == 2, (rc, so, se)
    assert so == "", so
    assert se.endswith("\n") and se.count("\n") == 1 and "copy" in se, f"not ONE stderr line naming 'copy': {se!r}"


def test_r2_this_homes_store_is_refused_and_left_unchanged(home, stale_live, monkeypatch):
    before = (checkpointed_sha(stale_live), fts_hits(stale_live))
    spy = Spy().install(monkeypatch)
    rc, so, se = run_cli(["rebuild-fts", str(stale_live)])
    assert_refused(rc, so, se)
    assert live_connects(spy, stale_live) == [], spy.connects
    assert (sha(stale_live), fts_hits(stale_live)) == before


@pytest.mark.parametrize("flag", ["absent", False, True])
def test_r3_the_refusal_does_not_depend_on_the_flag_and_asks_no_owner(home, stale_live, view, flag):
    if flag != "absent":
        set_flag(home, flag)
    before = (checkpointed_sha(stale_live), fts_hits(stale_live))
    with ViewOwner(home, view) as owner:
        rc, so, se = run_cli(["rebuild-fts", str(stale_live)])
    assert_refused(rc, so, se)
    assert_no_owner_contact(owner)
    assert (sha(stale_live), fts_hits(stale_live)) == before


def test_r4_a_symlink_to_the_store_is_refused(home, stale_live, tmp_path):
    link = tmp_path / "link.db"
    link.symlink_to(stale_live)
    before = (checkpointed_sha(stale_live), fts_hits(stale_live))
    rc, so, se = run_cli(["rebuild-fts", str(link)])
    assert_refused(rc, so, se)
    assert (sha(stale_live), fts_hits(stale_live)) == before


def test_r4_a_relative_spelling_of_the_store_is_refused(home, stale_live, tmp_path, monkeypatch):
    elsewhere = tmp_path / "cwd"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    rel = os.path.relpath(stale_live, elsewhere)
    assert not os.path.isabs(rel) and rel != str(stale_live)
    before = (checkpointed_sha(stale_live), fts_hits(stale_live))
    rc, so, se = run_cli(["rebuild-fts", rel])
    assert_refused(rc, so, se)
    assert (sha(stale_live), fts_hits(stale_live)) == before


def test_r5_control_a_copy_sharing_the_basename_in_another_directory_is_not_refused(home, stale_live, tmp_path):
    sub = tmp_path / "elsewhere"
    sub.mkdir()
    copy = sub / "knowledge.db"
    shutil.copy(stale_live, copy)
    rc, so, se = run_cli(["rebuild-fts", str(copy)])
    assert (rc, so, se) == (0, "FTS rebuilt\n", ""), (rc, so, se)
    assert fts_hits(copy) == N_LIVE


def test_r6_when_it_cannot_be_told_whether_the_path_is_the_store_it_refuses(home, stale_live, tmp_path, monkeypatch):
    """A relative ENGRAM_HOME: the home cannot be resolved, so `rebuild-fts` refuses (exit 2, one `refused:`
    line, nothing changed) rather than guess."""
    copy = tmp_path / "copy.db"
    shutil.copy(stale_live, copy)
    before = (checkpointed_sha(copy), fts_hits(copy))
    monkeypatch.setenv("ENGRAM_HOME", "relative/home")
    rc, so, se = run_cli(["rebuild-fts", str(copy)])
    assert rc == 2 and so == "", (rc, so, se)
    assert se.startswith("refused:") and se.endswith("\n") and se.count("\n") == 1 and "copy" in se, se
    assert (sha(copy), fts_hits(copy)) == before


def test_r7_a_hard_link_to_the_store_is_refused_and_the_store_left_unchanged(home, stale_live):
    """A hard link has its own realpath but IS the store's inode: rebuilding it rewrites the live store."""
    sub = home / "linkdir"
    sub.mkdir()
    link = sub / "hard.db"
    os.link(stale_live, link)
    assert os.path.realpath(link) != os.path.realpath(stale_live) and os.path.samefile(link, stale_live)
    before = (checkpointed_sha(stale_live), fts_hits(stale_live))
    rc, so, se = run_cli(["rebuild-fts", str(link)])
    assert_refused(rc, so, se)
    assert (sha(stale_live), fts_hits(stale_live)) == before


def test_r7_control_a_real_copy_is_not_refused_as_a_hard_link(home, stale_live):
    sub = home / "linkdir"
    sub.mkdir()
    copy = sub / "copy.db"
    shutil.copy(stale_live, copy)
    assert not os.path.samefile(copy, stale_live)
    rc, so, se = run_cli(["rebuild-fts", str(copy)])
    assert (rc, so, se) == (0, "FTS rebuilt\n", ""), (rc, so, se)
    assert fts_hits(copy) == N_LIVE


def test_r8_a_link_to_a_store_that_does_not_exist_yet_is_refused_and_creates_nothing(home, tmp_path):
    """With the samefile check, the resolved-path test is the only one that sees a path whose target is not
    there yet (samefile needs both files). A dangling link to this home's store would otherwise make the
    rebuild CREATE the live store."""
    live = home / "knowledge.db"
    assert not live.exists()
    link = tmp_path / "dangling.db"
    link.symlink_to(live)
    rc, so, se = run_cli(["rebuild-fts", str(link)])
    assert_refused(rc, so, se)
    assert not live.exists(), "the rebuild created the live store through the link"


def test_r9_a_nonexistent_path_is_not_refused_as_cannot_tell_while_the_store_exists(home, stale_live, tmp_path):
    """The samefile guard (both paths must exist) keeps a missing `db` out of the "cannot tell" refusal.
    Pins existing behaviour (green on the unmodified code, so no red-before-code); asserts only that it is not refused, and says
    nothing about what the command then does with the missing file."""
    missing = tmp_path / "does-not-exist.db"
    assert not missing.exists() and stale_live.exists()
    before = (checkpointed_sha(stale_live), fts_hits(stale_live))
    rc, so, se = run_cli(["rebuild-fts", str(missing)])
    assert rc != 2 and "refused:" not in se, (rc, so, se)
    assert (sha(stale_live), fts_hits(stale_live)) == before  # and the store was never touched


def test_r9_control_the_same_cell_on_a_real_copy_still_behaves_as_r1(home, stale_live, tmp_path):
    copy = tmp_path / "copy.db"
    shutil.copy(stale_live, copy)
    rc, so, se = run_cli(["rebuild-fts", str(copy)])
    assert (rc, so, se) == (0, "FTS rebuilt\n", ""), (rc, so, se)
    assert fts_hits(copy) == N_LIVE
