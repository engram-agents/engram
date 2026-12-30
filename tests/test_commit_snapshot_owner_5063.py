"""engram-alpha#5063 (unit B-2 of #2652) -- a checkpoint reads ONE owner snapshot.

A checkpoint (`_commit_snapshot`, async and sync) opens the live store three times today, each through
`Connection.backup()`: the per-turn durable snapshot (ledger row 15, async), the `knowledge.sql` dump (row 3,
sync) and the daily binary ladder (row 12, both). Behind `engramd.commit_snapshot_reads_via_owner` (default
OFF) it asks the owner for ONE `snapshot` and feeds all three from that copy. Every result dict carries
`snapshot_path`: `direct (flag off)` | `owner` | `direct (owner down)` | `refused (<the owner's answer>)`
(and `direct (emergency)` / `direct (degraded)` for the two paths this unit leaves alone).

The ten contract cells of the issue, written BEFORE the implementation (each red on the pre-B-2 code):

  1  equality: flag-ON `knowledge.sql` == flag-OFF, line 1 (the dump marker) stripped; sync, and async through
     `engram_snapshot_worker._regenerate_derived_files`. The control shows the instrument is not blind.
  2  zero open: flag ON, owner answering -> no NEW sqlite connect on the live store from the server process
     (the server's held connection is exempt). Its positive control: flag OFF opens it.
  3  owner down -> the direct path, `direct (owner down)`.
  4  owner up but failing -> `refused (...)`, never direct. The `Unavailable` set is GENERATED from the
     client's own `UNAVAILABLE_REASONS` minus `down`, so a new reason lands here without an edit.
  5  consistent under concurrent writes (a REAL owner).
  6  the durable per-turn file: renamed into place by the owner, the pending directory fsynced by the
     checkpoint after the owner returns (a REAL owner).
  7  a stray `.<name>.<random>.snapshot-tmp` in pending/ is ignored by the worker's seeding and reclaim.
  8  the ladder file is a copy of the checkpoint's own snapshot; one owner call per checkpoint.
  9  emergency / degraded stay on the direct path with the flag ON.
  10 flag OFF: `snapshot_path == "direct (flag off)"` and the result dicts gain ONLY that key.

Fakes are at the wire (tests/_fake_owner.py `SnapshotOwner`, one definition for the three snapshot users)
wherever a wire behaviour exists. A reason code that has no wire spelling (local, internal, busy,
busy_or_stuck, ...) is injected one layer up, at `engramd_client.read`'s return, because that is the only way
to make the cell cover a code nobody has written a wire fake for yet.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

from _fake_owner import SnapshotOwner, Spy, live_connects
from _owner_platform import requires_supported_owner

REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_ENGRAM = str(REPO_ROOT / "src" / "engram")
for _p in (str(REPO_ROOT), _SRC_ENGRAM):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import engramd_client  # noqa: E402  (collection-time: the generated reason set below)
import engramd_owner as eo  # noqa: E402

FLAG_KEY = "commit_snapshot_reads_via_owner"
SEED_SQL = b"-- an older dump, byte for byte\nSELECT 'old';\n"
SNAP_RE = re.compile(r"snapshot-(\d+)-(\d+)\.db$")
N_BASE = 50

# Every key a flag-OFF checkpoint's result carries on the pre-B-2 code (measured on origin/dev 4f4ddcb5,
# the same fixture, flag OFF, nap): the result dicts gain ONLY `snapshot_path` (cell 10).
# git_gc is in neither: the snapshot paths no longer run it, the checkpoint does (#2652).
SYNC_KEYS_PRE_B2 = {"commit_message", "commit_sha", "db_backup", "files_committed", "git_committed",
                    "read_mark", "remote_push", "sql_dump"}
ASYNC_KEYS_PRE_B2 = {"async", "binary_backup", "db_backup", "enqueued_seq", "enqueued_turn", "git_committed",
                     "read_mark", "snapshot_lag"}


# ---- the harness -----------------------------------------------------------------------------------

class RecordingConn:
    """Delegating wrapper over the server's real connection that records the SQL it was asked to run."""

    def __init__(self, real):
        self._real = real
        self.executed: list[str] = []

    def execute(self, sql, *args, **kwargs):
        self.executed.append(sql)
        return self._real.execute(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._real, name)

    def restart_issued(self) -> bool:
        return any("wal_checkpoint" in s.lower() for s in self.executed)


def _staged_split(args):
    split = Path(sys.modules["engram_core"].DATA_DIR) / "knowledge.sql.d"
    if args[:1] == ("ls-files",) and "knowledge.sql.d/" in args:
        return "\0".join(f"knowledge.sql.d/{p.name}" for p in sorted(split.iterdir())) if split.is_dir() else ""
    if args[:2] == ("cat-file", "blob") and args[-1] == ":knowledge.sql.d/MANIFEST.json":
        return (split / "MANIFEST.json").read_text(encoding="utf-8")
    return None


def _fake_git(*args, **kwargs):
    r = mock.MagicMock()
    r.returncode = 1 if args and args[0] == "check-ignore" else 0
    r.stdout = "M knowledge.sql" if args and args[0] == "status" else ""
    staged = _staged_split(args)
    if staged is not None:
        r.stdout = staged
    r.stderr = ""
    return r


class Env:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        for key in list(sys.modules):
            if key == "server" or key.startswith("engram_"):
                del sys.modules[key]
        os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
        os.environ["ENGRAM_NO_DB_GUARDS"] = "1"
        import server
        self.server = server
        server._configure_paths(tmp)
        server._ensure_data_dir()
        self.core = server.core
        self.core._git_available = True  # bypass git init; _git is mocked per call
        import engram_snapshot_worker as sw
        self.sw = sw
        self.conn = server._get_db()
        # How this store gets the schema version the owner requires (#3753): server._get_db() runs
        # engram_core._run_db_one_time_setup, the real migration ladder, so the store lands at the latest
        # version and needs no stamp. Asserted, so a change that stopped doing so fails here and not at
        # owner start.
        # (The token _run_db_one_time_setup above is also what tests/test_owner_test_stamp_discipline_3753.py
        # test_5 reads as this module's evidence; keep the sentence if you reword the comment.)
        assert self.conn.execute("PRAGMA user_version").fetchone()[0] == self.core.LATEST_SCHEMA_VERSION
        for i in range(N_BASE):
            self.conn.execute(
                "INSERT OR IGNORE INTO nodes (id, type, claim, created_at) VALUES (?, 'observation', ?, ?)",
                (f"ob_{i:04d}", f"claim {i}", f"2026-01-01T00:00:{i % 60:02d}"))
        for i in range(1, N_BASE):
            self.conn.execute(
                "INSERT OR IGNORE INTO edges (source_id, target_id, relation, created_at) "
                "VALUES (?, ?, 'supports', ?)", (f"ob_{i:04d}", f"ob_{i - 1:04d}", "2026-01-02T00:00:00"))
        self.conn.commit()
        self.sql_path = tmp / "knowledge.sql"
        self.db_path = tmp / "knowledge.db"
        self.ladder_dir = tmp / "db-backup"

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass

    # -- the flag
    def set_flag(self, value=True, *, raw: str | None = None):
        cfg = self.tmp / "config.json"
        if raw is not None:
            cfg.write_text(raw, encoding="utf-8")
            return
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if value is None:
            data.pop("engramd", None)
        else:
            data["engramd"] = {FLAG_KEY: value}
        cfg.write_text(json.dumps(data), encoding="utf-8")

    # -- running a checkpoint (git, the push, the worker thread and git gc are stubbed; the owner is not)
    @contextlib.contextmanager
    def patched(self):
        with mock.patch.object(self.core, "_git", side_effect=_fake_git), \
             mock.patch.object(self.core, "_push_head_ensuring_upstream", return_value=_fake_git()), \
             mock.patch.object(self.sw, "_data_dir", lambda: self.tmp), \
             mock.patch.object(self.sw, "start_worker"), \
             mock.patch.object(self.sw, "enqueue_job") as enq, \
             mock.patch.object(self.core, "_maybe_run_daily_git_gc", return_value={"skipped": True}):
            self.enqueued = enq
            yield

    def sync(self, conn=None, mode="nap", skip_checkpoint=False):
        with self.patched():
            return self.core._commit_snapshot_sync(conn or self.conn, "t", mode, skip_checkpoint)

    def async_(self, conn=None, mode="nap", skip_checkpoint=False):
        with self.patched():
            return self.core._commit_snapshot_async(conn or self.conn, "t", mode, skip_checkpoint)

    def dispatch(self, conn=None, mode="nap", skip_checkpoint=False):
        with self.patched():
            return self.core._commit_snapshot(conn or self.conn, "t", mode, skip_checkpoint)

    def regenerate(self, capture: dict):
        with self.patched():
            self.sw._regenerate_derived_files(Path(capture["path"]), capture.get("captured_at"))

    def ladder_files(self) -> list:
        return sorted(p.name for p in self.ladder_dir.glob("knowledge-*.db")) if self.ladder_dir.exists() else []

    def dump_without_marker(self) -> str:
        lines = self.sql_path.read_text(encoding="utf-8").split("\n")
        assert lines[0].startswith("-- engram-dumped-at: "), lines[0]
        return "\n".join(lines[1:])


def make_env(long_path: bool = False) -> Env:
    # AF_UNIX addresses are short (<= 103 bytes on macOS), so the data dir is under /tmp, never the system
    # temp dir. `long_path` makes it LONGER than the limit instead (the path_too_long wire case).
    base = Path(tempfile.mkdtemp(prefix="ck5063-", dir="/tmp"))
    tmp = base
    if long_path:
        tmp = base / ("a" * 60) / ("b" * 60)
        tmp.mkdir(parents=True)
    env = Env(tmp)
    env.base = base
    return env


@pytest.fixture
def env():
    e = make_env()
    try:
        yield e
    finally:
        e.close()
        shutil.rmtree(e.base, ignore_errors=True)


@pytest.fixture
def long_env():
    e = make_env(long_path=True)
    try:
        yield e
    finally:
        e.close()
        shutil.rmtree(e.base, ignore_errors=True)


@contextlib.contextmanager
def real_owner(home: Path):
    owner = eo.EngramdOwner(home, request_deadline=10.0)
    owner.start(install_signal_handlers=False)
    try:
        yield owner
    finally:
        owner.stop()


def sha256(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def node_count(path) -> int:
    c = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        return c.execute("SELECT count(*) FROM nodes").fetchone()[0]
    finally:
        c.close()


# ---- cell 1: equality ------------------------------------------------------------------------------

def test_cell1_sync_owner_dump_equals_direct_dump_modulo_the_marker_line(env):
    env.set_flag(False)
    off = env.sync(skip_checkpoint=True)
    assert off["snapshot_path"] == "direct (flag off)"
    off_dump = env.dump_without_marker()
    assert "ob_0049" in off_dump and "claim 7" in off_dump  # not vacuous: the dump holds the store
    env.sql_path.unlink()
    env.set_flag(True)
    with SnapshotOwner(env.tmp, "ok") as owner:
        on = env.sync(skip_checkpoint=True)
    assert on["snapshot_path"] == "owner" and len(owner.snapshot_requests) == 1
    assert env.dump_without_marker() == off_dump


def test_cell1_async_owner_dump_equals_direct_dump_modulo_the_marker_line(env):
    env.set_flag(False)
    off = env.async_(skip_checkpoint=True)
    assert off["snapshot_path"] == "direct (flag off)"
    env.regenerate(off["binary_backup"])
    off_dump = env.dump_without_marker()
    assert "ob_0049" in off_dump
    env.sql_path.unlink()
    env.set_flag(True)
    with SnapshotOwner(env.tmp, "ok") as owner:
        on = env.async_(skip_checkpoint=True)
        assert on["snapshot_path"] == "owner" and len(owner.snapshot_requests) == 1
    env.regenerate(on["binary_backup"])
    assert env.dump_without_marker() == off_dump


def test_cell1_control_the_comparison_is_not_blind(env):
    # Two flag-OFF runs on one store agree (so the normalisation leaves nothing else to differ), and an owner
    # that drops a table's rows from its snapshot is told apart from the direct dump.
    env.set_flag(False)
    env.sync(skip_checkpoint=True)
    first = env.dump_without_marker()
    env.sync(skip_checkpoint=True)
    assert env.dump_without_marker() == first
    env.sql_path.unlink()
    env.set_flag(True)
    with SnapshotOwner(env.tmp, "drop_edges") as owner:
        on = env.sync(skip_checkpoint=True)
    assert on["snapshot_path"] == "owner" and owner.snapshot_requests
    assert env.dump_without_marker() != first


# ---- cell 2: zero open -----------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["sync", "async"])
def test_cell2_flag_on_owner_answering_opens_the_live_store_zero_times(env, monkeypatch, path):
    env.set_flag(True)
    with SnapshotOwner(env.tmp, "ok") as owner:
        spy = Spy().install(monkeypatch)
        res = getattr(env, "sync" if path == "sync" else "async_")()
    assert res["snapshot_path"] == "owner" and len(owner.snapshot_requests) == 1
    assert live_connects(spy, env.db_path) == [], spy.connects


@pytest.mark.parametrize("path", ["sync", "async"])
def test_cell2_positive_control_flag_off_does_open_the_live_store(env, monkeypatch, path):
    env.set_flag(False)
    spy = Spy().install(monkeypatch)
    getattr(env, "sync" if path == "sync" else "async_")()
    assert len(live_connects(spy, env.db_path)) >= 1, (
        "the instrument saw no live open on the direct path: it is broken, so every zero is void")


# ---- cell 3: owner down -> direct ------------------------------------------------------------------

def test_cell3_owner_down_sync_takes_the_direct_path(env, monkeypatch):
    env.set_flag(True)
    spy = Spy().install(monkeypatch)
    res = env.sync()
    assert res["snapshot_path"] == "direct (owner down)"
    assert "sql_dump_error" not in res and res["sql_dump"]
    assert env.sql_path.stat().st_size > 0 and env.ladder_files()
    assert len(live_connects(spy, env.db_path)) >= 1  # it really went direct


def test_cell3_owner_down_async_takes_the_direct_path(env, monkeypatch):
    env.set_flag(True)
    spy = Spy().install(monkeypatch)
    res = env.async_()
    assert res["snapshot_path"] == "direct (owner down)"
    cap = res["binary_backup"]
    assert "error" not in cap and Path(cap["path"]).is_file()
    assert len(live_connects(spy, env.db_path)) >= 1


# ---- cell 4: owner up but failing -> refused, never direct -----------------------------------------

def _seed_state(env: Env) -> bytes:
    env.sql_path.write_bytes(SEED_SQL)
    return SEED_SQL


def _assert_refused(env: Env, res, rec: RecordingConn, spy: Spy, err: str, ladder_before: list) -> None:
    assert isinstance(res, dict), res
    label = res["snapshot_path"]
    assert label.startswith("refused (") and label.endswith(")") and len(label) > len("refused ()"), label
    assert live_connects(spy, env.db_path) == [], spy.connects          # no open of knowledge.db
    assert env.sql_path.read_bytes() == SEED_SQL                         # knowledge.sql byte-identical
    assert env.ladder_files() == ladder_before                           # no new ladder file
    assert not rec.restart_issued(), rec.executed                        # RESTART skipped (the _dump_error gate)
    assert "sql_dump_error" in res and "sql_dump" not in res             # reported like a failed dump
    lines = [ln for ln in err.splitlines() if ln.strip()]
    assert len(lines) == 1 and "CRITICAL" in lines[0], lines             # one stderr line ...
    assert label[len("refused ("):-1] in lines[0], (label, lines)        # ... naming the owner's answer


def _refusal_run(env, monkeypatch, capsys, owner=None):
    _seed_state(env)
    ladder_before = env.ladder_files()
    rec = RecordingConn(env.conn)
    spy = Spy().install(monkeypatch)
    capsys.readouterr()
    res = env.dispatch(conn=rec)
    err = capsys.readouterr().err
    _assert_refused(env, res, rec, spy, err, ladder_before)
    return res


WIRE_BEHAVIORS = ["rejected", "indeterminate", "garbage", "drop", "other_dest", "non_dict", "no_file", "hang"]


@pytest.mark.parametrize("behavior", WIRE_BEHAVIORS)
def test_cell4_wire_answers_other_than_a_good_ok_are_refused(env, monkeypatch, capsys, behavior):
    env.set_flag(True)
    # `hang` is the wire spelling of Unavailable(timeout): the client waits its own snapshot timeout.
    assert hasattr(env.core, "COMMIT_SNAPSHOT_OWNER_TIMEOUT_SECONDS"), "the checkpoint's owner timeout is not a named knob"
    monkeypatch.setattr(env.core, "COMMIT_SNAPSHOT_OWNER_TIMEOUT_SECONDS", 1.0, raising=False)
    with SnapshotOwner(env.tmp, behavior) as owner:
        res = _refusal_run(env, monkeypatch, capsys)
    assert owner.snapshot_requests, "the owner was never asked: the flag path was not taken"
    if behavior == "hang":
        assert "timeout" in res["snapshot_path"]


def test_cell4_path_too_long_on_the_wire_is_refused(long_env, monkeypatch, capsys):
    env = long_env
    assert len(str(env.tmp / "run" / "engramd.sock")) > 107
    env.set_flag(True)
    res = _refusal_run(env, monkeypatch, capsys)
    assert "path_too_long" in res["snapshot_path"]


UNAVAILABLE_REASONS_BUT_DOWN = [r for r in engramd_client.UNAVAILABLE_REASONS if r != "down"]


def test_cell4_the_generated_set_is_not_empty_and_is_the_clients_own():
    assert UNAVAILABLE_REASONS_BUT_DOWN and "down" not in UNAVAILABLE_REASONS_BUT_DOWN
    assert set(UNAVAILABLE_REASONS_BUT_DOWN) | {"down"} == set(engramd_client.UNAVAILABLE_REASONS)
    # every code the client can build today is in it (a spot check against the table the client keeps)
    for code in ("timeout", "protocol", "busy", "busy_or_stuck", "path_too_long"):
        assert code in UNAVAILABLE_REASONS_BUT_DOWN, code


def _inject(monkeypatch, result_factory):
    """Make `engramd_client.read("snapshot", ...)` answer `result_factory()`; every other method is untouched.
    One layer above the wire, used only for what no wire fake can spell."""
    client = importlib.import_module("engramd_client")
    real = client.read

    def read(method, params, **kw):
        if method == "snapshot":
            return result_factory(client)
        return real(method, params, **kw)

    monkeypatch.setattr(client, "read", read)


@pytest.mark.parametrize("reason", UNAVAILABLE_REASONS_BUT_DOWN)
def test_cell4_every_unavailable_reason_but_down_is_refused(env, monkeypatch, capsys, reason):
    env.set_flag(True)
    _inject(monkeypatch, lambda c: c.Unavailable(
        socket_path="x", bound=1.0, agent_steps=["a"], human_steps=["h"], detail="injected", reason=reason))
    res = _refusal_run(env, monkeypatch, capsys)
    assert reason in res["snapshot_path"], res["snapshot_path"]


@pytest.mark.parametrize("reason,commit", [
    ("snapshot_failed", None), ("deadline_exceeded", None), ("deadline_exceeded", "indeterminate"),
    ("contract_version", None), ("invalid_timeout", None), ("request_too_large", None),
    ("request_not_serializable", None), ("invalid_destination", None), ("busy", None),
    ("down", None),  # review r1: an owner's OWN reason string "down" on a Rejected is not "no owner is listening"
])
def test_cell4_rejected_in_any_form_is_refused(env, monkeypatch, capsys, reason, commit):
    env.set_flag(True)
    _inject(monkeypatch, lambda c: c.Rejected(reason=reason, detail="d", remedy="r", commit=commit))
    res = _refusal_run(env, monkeypatch, capsys)
    assert reason in res["snapshot_path"], res["snapshot_path"]


def test_cell4_an_unexpected_error_after_the_flag_is_on_is_refused_not_a_direct_ladder_open(env, monkeypatch):
    """Review r1: once the flag is ON, an exception that is not the owner's answer (here the private temp
    directory's creation failing with a non-OSError) must not leave the label 'direct (flag off)' and let the
    ladder open the live store."""
    import tempfile
    env.set_flag(True)
    _seed_state(env)
    ladder_before = env.ladder_files()
    real = tempfile.mkdtemp

    def boom(*a, **kw):
        if str(kw.get("prefix", "")).startswith(".engram-ckpt-owner-"):
            raise RuntimeError("injected: not an OSError")
        return real(*a, **kw)

    monkeypatch.setattr(tempfile, "mkdtemp", boom)
    rec = RecordingConn(env.conn)
    spy = Spy().install(monkeypatch)
    res = env.sync(conn=rec)  # the sync path: that is where the dump, the ladder and the temp directory live
    assert isinstance(res, dict), res
    assert res["snapshot_path"].startswith("refused ("), res["snapshot_path"]
    assert live_connects(spy, env.db_path) == [], spy.connects
    assert env.sql_path.read_bytes() == SEED_SQL
    assert env.ladder_files() == ladder_before
    assert not rec.restart_issued(), rec.executed


def test_cell4_a_malformed_ok_is_refused(env, monkeypatch, capsys):
    env.set_flag(True)
    _inject(monkeypatch, lambda c: c.Ok(result=None))
    _refusal_run(env, monkeypatch, capsys)


def test_cell4_owner_down_is_not_in_the_refused_set(env, monkeypatch):
    # The pairing the discriminating mutant needs: `down` is the ONE answer that falls back to direct, so a
    # fall-back-on-anything implementation keeps this green and turns the cells above red.
    env.set_flag(True)
    spy = Spy().install(monkeypatch)
    res = env.dispatch()
    assert res["snapshot_path"] == "direct (owner down)"
    assert len(live_connects(spy, env.db_path)) >= 1


# ---- cell 5: consistent under concurrent writes (a REAL owner) -------------------------------------

class _BackupProbe:
    """Stands in for the owner's `_owner_conn`: everything is delegated, but `backup()` calls `on_step` from its
    progress callback (once per owner step). That is where a writer is made to commit MID-BACKUP, so the overlap
    is certain instead of a matter of timing."""

    def __init__(self, real, on_step):
        self._real = real
        self._on_step = on_step
        self.steps = 0

    def backup(self, target, *, pages=-1, progress=None, name="main", sleep=0.250):
        def wrapped(status, remaining, total):
            self.steps += 1
            self._on_step(self.steps)
            if progress is not None:
                progress(status, remaining, total)
        return self._real.backup(target, pages=pages, progress=wrapped, name=name, sleep=sleep)

    def __getattr__(self, name):
        return getattr(self._real, name)


@requires_supported_owner
def test_cell5_snapshot_is_consistent_while_a_writer_commits(env):
    # Padding so the owner's backup takes several steps (it copies 100 pages per step).
    env.conn.executemany(
        "INSERT INTO nodes (id, type, claim, created_at) VALUES (?, 'observation', ?, '2026-01-05T00:00:00')",
        [(f"ob_pad{i:05d}", "p" * 1500) for i in range(500)])
    env.conn.commit()
    env.set_flag(True)
    base_nodes = env.conn.execute("SELECT count(*) FROM nodes").fetchone()[0]
    base_edges = env.conn.execute("SELECT count(*) FROM edges").fetchone()[0]
    writes = []

    def write_one():  # its own connection, in its own thread: a writer that is not the owner and not the server's
        wc = sqlite3.connect(str(env.db_path), timeout=30)
        try:
            i = len(writes) + 1
            wc.execute("INSERT INTO nodes (id, type, claim, created_at) VALUES (?, 'observation', 'w', "
                       "'2026-02-01T00:00:00')", (f"ob_w{i:05d}",))
            wc.execute("INSERT INTO edges (source_id, target_id, relation, created_at) "
                       "VALUES (?, 'ob_0000', 'supports', '2026-02-01T00:00:00')", (f"ob_w{i:05d}",))
            wc.commit()
            writes.append(i)
        finally:
            wc.close()

    def on_step(n):
        if n == 2:  # mid-backup: the writer commits (one node and one edge, together)
            t = threading.Thread(target=write_one)
            t.start()
            t.join(10)
            assert not t.is_alive()

    with real_owner(env.tmp) as owner:
        probe = _BackupProbe(owner._owner_conn, on_step)
        owner._owner_conn = probe
        res = env.async_(skip_checkpoint=True)
        owner._owner_conn = probe._real
    assert res["snapshot_path"] == "owner", res
    assert probe.steps >= 2 and len(writes) == 1, "no commit landed mid-backup: the cell proves nothing"
    snap = Path(res["binary_backup"]["path"])
    c = sqlite3.connect(snap.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        assert c.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        nodes = c.execute("SELECT count(*) FROM nodes").fetchone()[0]
        edges = c.execute("SELECT count(*) FROM edges").fetchone()[0]
    finally:
        c.close()
    # the writer's commit adds one node and one edge together, so a torn copy breaks edges - nodes; and the
    # count is one the writer's sequence passed through (before its commit, or after), never in between
    assert edges - nodes == base_edges - base_nodes, (nodes, edges)
    assert nodes in (base_nodes, base_nodes + 1), (nodes, base_nodes)


# ---- cell 6: the durable per-turn file (a REAL owner) ----------------------------------------------

@requires_supported_owner
def test_cell6_the_per_turn_file_is_renamed_into_place_and_the_pending_dir_fsynced_after(env, monkeypatch):
    env.set_flag(True)
    events: list = []
    main_thread = threading.get_ident()
    real_replace, real_fsync = os.replace, os.fsync
    pending = env.sw._pending_dir()
    pending_ino = os.stat(pending).st_ino
    appeared = {}

    def replace(src, dst, *a, **k):
        if os.path.dirname(os.fspath(dst)) == str(pending) and SNAP_RE.search(os.fspath(dst)):
            events.append(("replace", os.path.basename(os.fspath(src)), os.path.basename(os.fspath(dst)),
                           os.path.exists(dst)))
        return real_replace(src, dst, *a, **k)

    def fsync(fd):
        try:
            st = os.fstat(fd)
            if stat.S_ISDIR(st.st_mode) and st.st_ino == pending_ino:
                events.append(("fsync-pending", threading.get_ident() == main_thread))
        except OSError:
            pass
        return real_fsync(fd)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(os, "fsync", fsync)
    stop = threading.Event()

    def poll():  # a file that ever shows up at the final name must already be a complete snapshot
        while not stop.is_set():
            for p in pending.glob("snapshot-*-*.db"):
                if p.name not in appeared:
                    try:
                        c = sqlite3.connect(p.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
                        try:
                            appeared[p.name] = (c.execute("PRAGMA integrity_check").fetchall(),
                                                c.execute("SELECT count(*) FROM nodes").fetchone()[0])
                        finally:
                            c.close()
                    except sqlite3.Error as e:
                        appeared[p.name] = ("partial", str(e))
            time.sleep(0.0005)

    with real_owner(env.tmp):
        t = threading.Thread(target=poll, daemon=True)
        t.start()
        try:
            res = env.async_(skip_checkpoint=True)
            time.sleep(0.05)
        finally:
            stop.set()
            t.join(10)
    assert res["snapshot_path"] == "owner", res
    cap = res["binary_backup"]
    final = Path(cap["path"])
    assert final.parent == pending and SNAP_RE.search(final.name)
    st = os.lstat(final)
    assert stat.S_ISREG(st.st_mode) and cap["bytes"] == st.st_size and cap["fsynced"] is True
    replaces = [e for e in events if e[0] == "replace" and e[2] == final.name]
    assert len(replaces) == 1, events
    _, src_name, _, existed = replaces[0]
    assert src_name.startswith(".") and src_name.endswith(".snapshot-tmp") and not existed, replaces
    # the checkpoint (the main thread) fsyncs the pending directory AFTER the owner's rename
    idx = events.index(replaces[0])
    assert any(e == ("fsync-pending", True) for e in events[idx + 1:]), events
    assert appeared.get(final.name) == ([("ok",)], N_BASE), appeared
    assert not list(pending.glob("*.snapshot-tmp"))


# ---- cell 7: a stray owner temp file is ignored ----------------------------------------------------

def test_cell7_a_stray_owner_temp_file_is_not_picked_up_by_seeding_or_reclaim(env):
    sw = env.sw
    with mock.patch.object(sw, "_data_dir", lambda: env.tmp):
        pending = sw._pending_dir()
        strays = [pending / ".snapshot-99-99.db.k2j3h4.snapshot-tmp",
                  pending / ".set-aside-98-98.db.zz9y8x.snapshot-tmp"]
        for s in strays:
            s.write_bytes(b"half a snapshot")
        base_seq = sw._max_seq_on_disk()
        assert base_seq == 0, "a dot-led temp name moved the on-disk seq"
        sw._seed_seq_counter()
        assert sw._seq_counter == 0
        assert sw._reclaim_orphan_snapshots(grace_secs=0.0) == 0
        assert all(s.exists() and s.read_bytes() == b"half a snapshot" for s in strays)
        assert sw.next_seq() == 1  # not 100
        assert sw._pending_jobs() == [] and sw._set_aside_entries() == []
        # not vacuous: the SAME names minus the dot ARE seen (the globs do read this directory)
        (pending / "snapshot-5-7.db").write_bytes(b"x")
        assert sw._max_seq_on_disk() == 7


# ---- cell 8: the ladder comes from the same copy ---------------------------------------------------

def _insert_after_the_owner_answers(env: Env, owner: SnapshotOwner):
    """After the owner has copied the store and before the checkpoint goes on, the live store changes: a
    ladder file made from the LIVE store (not the checkpoint's snapshot) then differs from the snapshot."""
    def hook(dest):
        c = sqlite3.connect(str(env.db_path), timeout=30)
        try:
            c.execute("INSERT OR IGNORE INTO nodes (id, type, claim, created_at) VALUES ('ob_late', "
                      "'observation', 'after the snapshot', '2026-03-01T00:00:00')")
            c.commit()
        finally:
            c.close()
    owner.on_answer = hook


@pytest.mark.parametrize("path", ["sync", "async"])
def test_cell8_the_ladder_is_a_copy_of_the_checkpoints_snapshot_and_one_owner_call_each(env, path):
    env.set_flag(True)
    run = env.sync if path == "sync" else env.async_
    with SnapshotOwner(env.tmp, "ok") as owner:
        _insert_after_the_owner_answers(env, owner)
        first = run(skip_checkpoint=True)
        assert len(owner.snapshot_requests) == 1, owner.snapshot_requests   # one call, ladder included
        ladder = env.ladder_files()
        assert len(ladder) == 1
        assert sha256(env.ladder_dir / ladder[0]) == owner.written_sha256[0]
        assert node_count(env.ladder_dir / ladder[0]) == N_BASE             # the snapshot, not the live store
        second = run(skip_checkpoint=True)
        assert len(owner.snapshot_requests) == 2                            # its own snapshot, nothing more
    assert first["snapshot_path"] == second["snapshot_path"] == "owner"
    assert env.ladder_files() == ladder                                     # the same day: no second ladder file
    assert first["db_backup"]["path"] == str(env.ladder_dir / ladder[0])
    assert second["db_backup"] == {"skipped": "same-day copy exists", "path": str(env.ladder_dir / ladder[0])}
    assert not [p for p in env.ladder_dir.iterdir() if p.name.startswith(".engram-ckpt")], "temp dir left behind"


def test_cell8_a_copy_the_dump_cannot_read_writes_no_ladder_file(env, capsys):
    # The owner answered well-formed Ok, but the file is not a database (a fake that corrupts it). The dump fails
    # loudly, and no ladder file is made from the copy: the same-day skip would otherwise keep it all day.
    env.set_flag(True)
    env.sql_path.write_bytes(SEED_SQL)
    rec = RecordingConn(env.conn)
    with SnapshotOwner(env.tmp, "corrupt") as owner:
        res = env.sync(conn=rec)
    assert res["snapshot_path"] == "owner" and len(owner.snapshot_requests) == 1
    assert "sql_dump_error" in res and "sql_dump" not in res
    assert env.sql_path.read_bytes() == SEED_SQL
    assert env.ladder_files() == [] and res["db_backup"].get("skipped"), res["db_backup"]
    assert not rec.restart_issued()
    assert "CRITICAL" in capsys.readouterr().err


# ---- cell 9: unchanged outside scope ---------------------------------------------------------------

def test_cell9_emergency_takes_the_direct_path_with_the_flag_on(env, monkeypatch):
    env.set_flag(True)
    with SnapshotOwner(env.tmp, "ok") as owner:
        spy = Spy().install(monkeypatch)
        res = env.dispatch(mode="emergency")
    assert res["snapshot_path"] == "direct (emergency)"
    assert owner.requests == [], "the owner was contacted on the emergency path"
    assert len(live_connects(spy, env.db_path)) >= 1 and env.sql_path.stat().st_size > 0


def test_cell9_a_degraded_marker_takes_the_direct_path_with_the_flag_on(env, monkeypatch):
    env.set_flag(True)
    import engram_walguard
    engram_walguard.write_degraded_marker(env.tmp, {"reason": "test marker"})
    with SnapshotOwner(env.tmp, "ok") as owner:
        spy = Spy().install(monkeypatch)
        res = env.dispatch(mode="nap")
    assert res["snapshot_path"] == "direct (degraded)"
    assert owner.requests == []
    assert len(live_connects(spy, env.db_path)) >= 1 and env.sql_path.stat().st_size > 0


def test_cell9_emergency_wins_over_degraded(env):
    env.set_flag(True)
    import engram_walguard
    engram_walguard.write_degraded_marker(env.tmp, {"reason": "test marker"})
    assert env.dispatch(mode="emergency")["snapshot_path"] == "direct (emergency)"


# ---- cell 10: flag OFF is the pre-B-2 behaviour ----------------------------------------------------

# A malformed config.json makes the ASYNC path raise ConfigUnreadableError in its own `_get_current_turn()` on
# the pre-B-2 code too, flag or no flag, so that pair is not a flag-OFF checkpoint at all and is not generated.
@pytest.mark.parametrize("state,path", [
    (st, pa) for st in ["absent", "false", "string-true", "one", "malformed", "wrong-shape"]
    for pa in ["sync", "async"] if (st, pa) != ("malformed", "async")])
def test_cell10_flag_off_results_gain_only_snapshot_path_and_the_owner_is_never_asked(env, monkeypatch, state, path):
    if state == "absent":
        env.set_flag(None)
    elif state == "false":
        env.set_flag(False)
    elif state == "string-true":
        env.set_flag("true")
    elif state == "one":
        env.set_flag(1)
    elif state == "malformed":
        env.set_flag(raw="{not json")
    else:
        env.set_flag(raw='{"engramd": ["not", "a", "dict"]}')
    with SnapshotOwner(env.tmp, "ok") as owner:
        spy = Spy().install(monkeypatch)
        res = getattr(env, "sync" if path == "sync" else "async_")()
    assert owner.requests == [], "the owner was contacted although the flag is not the boolean true"
    assert res["snapshot_path"] == "direct (flag off)"
    expected = SYNC_KEYS_PRE_B2 if path == "sync" else ASYNC_KEYS_PRE_B2
    assert set(res) == expected | {"snapshot_path"}, set(res) ^ (expected | {"snapshot_path"})
    assert len(live_connects(spy, env.db_path)) >= 1


def test_cell10_the_flag_is_read_from_the_data_dir_config_only(env, monkeypatch):
    # a decoy in the default home must not turn it on
    env.set_flag(None)
    decoy = Path(tempfile.mkdtemp(prefix="ck5063-home-", dir="/tmp"))
    try:
        (decoy / ".engram").mkdir()
        (decoy / ".engram" / "config.json").write_text(json.dumps({"engramd": {FLAG_KEY: True}}))
        monkeypatch.setenv("HOME", str(decoy))
        with SnapshotOwner(env.tmp, "ok") as owner:
            res = env.sync()
        assert owner.requests == [] and res["snapshot_path"] == "direct (flag off)"
    finally:
        shutil.rmtree(decoy, ignore_errors=True)
