"""Cells for tools/engram-selfreload/bin/selfreload_replace.py (engram-alpha#5326): the helper that
stops the session's own memory server. Contract-first: written before the helper existed.

Real processes. A WRAPPER process stands in for `claude`: it spawns the fake memory servers and it
spawns the helper, so "the helper's own parent" is a real pid and so is "the server's parent".

SAFETY. This host runs live memory servers. Three things keep this file away from them:
the seat home is a tmp directory (no live server.py has that realpath), the servers are children of
the wrapper, and every helper run goes through `driver.py`, which replaces os.kill with a version
that REFUSES any target that is not a descendant of this pytest process (and fails the cell). The
guard holds under a mutated helper too. Nothing here matches a process by name.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the first replace helper is Linux only (#5326)")

REPO = Path(__file__).resolve().parent.parent
HELPER_SRC = REPO / "tools" / "engram-selfreload" / "bin" / "selfreload_replace.py"
SESSION = "sess-1"

FAKE_SERVER = """\
import os, signal, sys, time
if os.environ.get("FAKE_IGNORE_TERM"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
trigger = os.environ.get("FAKE_EXEC_TRIGGER")
print("ready", flush=True)
while True:
    if trigger and os.path.exists(trigger) and len(sys.argv) == 1:
        os.execv(sys.executable, [sys.executable, sys.argv[0], "extra"])
    time.sleep(0.02)
"""

WRAPPER = """\
import json, os, subprocess, sys
kids = {}
for line in sys.stdin:
    req = json.loads(line)
    env = dict(os.environ, **req.get("env", {}))
    if req["op"] == "spawn":
        p = subprocess.Popen(req["argv"], executable=req.get("executable"), env=env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
        ready = p.stdout.readline().strip()
        kids[p.pid] = p
        out = {"pid": p.pid, "ready": ready}
    elif req["op"] == "run":
        r = subprocess.run(req["argv"], env=env, capture_output=True, text=True, timeout=60)
        out = {"code": r.returncode, "stdout": r.stdout, "stderr": r.stderr}
    else:
        out = {"returncode": kids[req["pid"]].poll()}
    print(json.dumps(out), flush=True)
for p in kids.values():
    if p.poll() is None:
        p.kill()
    p.wait()
"""

# Runs the helper with a signal guard and the few seams a real process cannot produce (platform, uid,
# a change of identity between the listing and the signal).
DRIVER = """\
import importlib.util, os, signal, sys, time
root = int(os.environ["GUARD_ROOT"])
log = os.environ["GUARD_LOG"]
real_kill = os.kill

def descends(pid):
    for _ in range(64):
        if pid == root:
            return True
        try:
            with open("/proc/%d/stat" % pid) as f:
                pid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return False
        if pid <= 1:
            return False
    return False

def refuse(what):
    with open(log, "a") as f:
        f.write(what + "\\n")
    raise RuntimeError("test guard: " + what)

def guarded(pid, sig):
    if sig != 0 and not (pid > 1 and pid != root and descends(pid)):
        refuse("kill %r %r" % (pid, sig))
    with open(log + ".sent", "a") as f:
        if sig != 0:
            f.write("%d %d\\n" % (pid, sig))
    real_kill(pid, sig)

os.kill = guarded
os.killpg = lambda *a: refuse("killpg %r" % (a,))
if hasattr(signal, "pidfd_send_signal"):
    signal.pidfd_send_signal = lambda *a: refuse("pidfd_send_signal %r" % (a,))
helper = sys.argv[1]
if os.environ.get("FAKE_PLATFORM"):
    sys.platform = os.environ["FAKE_PLATFORM"]
if os.environ.get("FAKE_UID"):
    os.getuid = lambda: int(os.environ["FAKE_UID"])
spec = importlib.util.spec_from_file_location("helper_under_test", helper)
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod
spec.loader.exec_module(mod)
shift = os.environ.get("LISTED_TICK_SHIFT")
if shift:
    # the listing saw another start tick than the one the pid has now (a reused pid)
    listed = mod.find_server

    def find_shifted(*a, **kw):
        found = listed(*a, **kw)
        return found._replace(ticks=found.ticks + int(shift))

    mod.find_server = find_shifted
fake_stat = os.environ.get("FAKE_STAT")
if fake_stat:
    # What the helper's own reads of /proc/<pid>/stat show: `zombie:<pid>` at once; `unreadable` and
    # `new-tick` only after the TERM was sent. A real process cannot be put in these states safely.
    import builtins, io
    sent = []
    guarded_kill = os.kill

    def kill_and_note(pid, sig):
        guarded_kill(pid, sig)
        if sig == signal.SIGTERM:
            sent.append(pid)

    os.kill = kill_and_note

    def fake_open(path, *a, **kw):
        parts = str(path).split("/")
        if parts[1:2] != ["proc"] or parts[-1] != "stat" or len(parts) != 4 or not parts[2].isdigit():
            return builtins.open(path, *a, **kw)
        pid = int(parts[2])
        if fake_stat == "unreadable" and pid in sent:
            raise PermissionError(13, "Permission denied")
        with builtins.open(path, *a, **kw) as fh:
            text = fh.read()
        head, rest = text.rsplit(")", 1)
        fields = rest.split()
        if fake_stat == "zombie:%d" % pid:
            fields[0] = "Z"
        if fake_stat == "new-tick" and pid in sent:
            fields[19] = str(int(fields[19]) + 1)
        return io.StringIO(head + ") " + " ".join(fields))

    mod.open = fake_open
change = os.environ.get("CHANGE_AFTER_LISTING")
if change:
    real_find = mod.find_server

    def find_then_change(*a, **kw):
        found = real_find(*a, **kw)
        open(change, "w").close()
        deadline = time.time() + 10
        while time.time() < deadline:
            with open("/proc/%d/cmdline" % found.pid, "rb") as f:
                if f.read().endswith(b"extra\\0"):
                    break
            time.sleep(0.01)
        return found

    mod.find_server = find_then_change
sys.exit(mod.main(sys.argv[2:]))
"""


def _install(home: Path) -> Path:
    """The slice of the installed tree the helper reads, under `home`. Returns the helper's installed path."""
    root = home / "marketplace" / "plugins" / "engram"
    bindir = root / "tools" / "engram-selfreload" / "bin"
    bindir.mkdir(parents=True)
    (root / "server.py").write_text(FAKE_SERVER)
    for name in ("engram_regular_io.py", "engram_config_io.py", "engram_snapshot_backlog.py"):
        shutil.copy(REPO / "src" / "engram" / name, root / name)
    for name in ("__init__.py", "_owner_read.py", "check_stale_processes.py"):
        shutil.copy(REPO / "src" / "engram" / "tools" / name, root / "tools" / name)
    if HELPER_SRC.exists():
        shutil.copy(HELPER_SRC, bindir / "selfreload_replace.py")
    return bindir / "selfreload_replace.py"


def _stamp(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


class Wrapper:
    def __init__(self, script: Path):
        self.p = subprocess.Popen([sys.executable, str(script)], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True)

    def ask(self, **req) -> dict:
        self.p.stdin.write(json.dumps(req) + "\n")
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def close(self):
        self.p.stdin.close()
        self.p.wait(timeout=30)


class Seat:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.home = tmp / "seat"
        self.helper = _install(self.home)
        self.mod_root = self.helper.parent.parent
        self.server = self.home / "marketplace" / "plugins" / "engram" / "server.py"
        (tmp / "wrapper.py").write_text(WRAPPER)
        (tmp / "driver.py").write_text(DRIVER)
        self.log = tmp / "guard.log"
        self.wrappers: list[Wrapper] = []
        self.claude = self.new_wrapper()
        now = datetime.now(timezone.utc)
        self.update_row(now - timedelta(seconds=120))
        self.checkpoint(checkpoint_at=_stamp(now - timedelta(seconds=60)))

    def queue(self, *entries: dict):
        """The snapshot worker's own queue file, which the record cannot stand in for."""
        d = self.home / "db-backup" / ".pending"
        d.mkdir(parents=True, exist_ok=True)
        (d / "queue.jsonl").write_text("".join(json.dumps(e) + "\n" for e in entries))

    def new_wrapper(self) -> Wrapper:
        w = Wrapper(self.tmp / "wrapper.py")
        self.wrappers.append(w)
        return w

    def update_row(self, when: datetime, **over):
        rows = self.home / "selfreload" / "rows"
        rows.mkdir(parents=True, exist_ok=True)
        t = int(when.timestamp() * 1000)
        row = {"t": t, "session_id": SESSION, "step": "update", "outcome": "ok", **over}
        (rows / f"{t:014d}-00001-update.json").write_text(json.dumps(row) + "\n")

    def checkpoint(self, raw: str | None = None, **over):
        d = self.home / "compact"
        d.mkdir(parents=True, exist_ok=True)
        rec = {"checkpoint_at": _stamp(datetime.now(timezone.utc)), "session_id": SESSION, "backup_ok": True,
               "snapshot_backlog": {"status": "ok", "line": None, "lines": [], "set_aside": []}}
        rec.update(over)
        (d / "last-checkpoint.json").write_text(json.dumps(rec) if raw is None else raw)

    def spawn(self, argv=None, *, wrapper=None, env=None, executable=None) -> int:
        w = wrapper or self.claude
        r = w.ask(op="spawn", argv=argv or [sys.executable, str(self.server)], env=env or {},
                  executable=executable)
        assert r["ready"] == "ready", r
        return r["pid"]

    def alive(self, pid: int, wrapper=None) -> bool:
        return (wrapper or self.claude).ask(op="poll", pid=pid)["returncode"] is None

    def run(self, cmd: str, *extra: str, helper: Path | None = None, mod_root: Path | None = None,
            home: str | None = None, env=None, wait: str = "3") -> dict:
        argv = [sys.executable, str(self.tmp / "driver.py"), str(helper or self.helper), cmd,
                "--seat-home", home if home is not None else str(self.home),
                "--mod-root", str(mod_root or self.mod_root)]
        if cmd in ("check", "stop"):
            argv += ["--session", SESSION]
        if cmd in ("stop", "confirm"):
            argv += ["--wait-s", wait]
        argv += list(extra)
        full = {"GUARD_ROOT": str(os.getpid()), "GUARD_LOG": str(self.log), **(env or {})}
        r = self.claude.ask(op="run", argv=argv, env=full)
        assert not self.log.exists(), "the helper aimed a signal outside this test: " + self.log.read_text()
        return r

    def signals(self) -> str:
        p = Path(str(self.log) + ".sent")
        return p.read_text() if p.exists() else ""

    def last(self) -> dict:
        return json.loads((self.home / "selfreload" / "last-replace.txt").read_text())

    def has_last(self) -> bool:
        return (self.home / "selfreload" / "last-replace.txt").exists()


@pytest.fixture
def seat(tmp_path):
    s = Seat(tmp_path)
    yield s
    for w in s.wrappers:
        w.close()


def _refused(seat: Seat, r: dict, *pids: int, wrapper=None):
    assert r["code"] == 1, r
    assert "selfreload_replace: refused:" in r["stderr"], r
    assert "stopped_pid=" not in r["stdout"], r
    assert seat.signals() == ""
    for pid in pids:
        assert seat.alive(pid, wrapper), "a refusal must leave the process alive"
    assert not seat.has_last(), "a run that neither signalled nor tried to writes no last-replace.txt"


def _ticks(pid: int) -> int:
    with open(f"/proc/{pid}/stat") as f:
        return int(f.read().rsplit(")", 1)[1].split()[19])


# ---------------------------------------------------------------- the one that is stopped


def test_stops_the_one_server_term_only_and_says_which(seat):
    pid = seat.spawn()
    ticks = _ticks(pid)
    r = seat.run("stop")
    assert r["code"] == 0, r
    assert r["stdout"].splitlines() == [f"stopped_pid={pid}", f"stopped_ticks={ticks}"]
    assert seat.claude.ask(op="poll", pid=pid)["returncode"] == -15
    assert seat.signals() == f"{pid} 15\n"


def test_check_passes_and_signals_nothing(seat):
    pid = seat.spawn()
    r = seat.run("check")
    assert r["code"] == 0, r
    assert seat.signals() == ""
    assert seat.alive(pid)


def test_decoys_beside_the_real_server_are_left_alone(seat):
    other = seat.tmp / "other"
    other.mkdir()
    (other / "server.py").write_text(FAKE_SERVER)
    decoy = seat.spawn([sys.executable, str(other / "server.py")])
    pid = seat.spawn()
    r = seat.run("stop")
    assert r["code"] == 0, r
    assert f"stopped_pid={pid}" in r["stdout"]
    assert seat.alive(decoy)


def test_framework_interpreter_argv_shape_passes_identity(seat):
    fw = seat.tmp / "Python.framework" / "Python.app" / "Contents" / "MacOS"
    fw.mkdir(parents=True)
    (fw / "Python").symlink_to(sys.executable)
    pid = seat.spawn([str(fw / "Python"), str(seat.server)])
    r = seat.run("stop")
    assert r["code"] == 0, r
    assert f"stopped_pid={pid}" in r["stdout"]


# ---------------------------------------------------------------- identity refusals


@pytest.mark.parametrize("case", ["other-path", "dotdot-other", "prefix-sibling", "third-element", "not-python"])
def test_a_process_that_is_not_this_homes_server_is_refused(seat, case):
    other = seat.tmp / "other"
    other.mkdir()
    (other / "server.py").write_text(FAKE_SERVER)
    executable = None
    if case == "other-path":
        argv = [sys.executable, str(other / "server.py")]
    elif case == "dotdot-other":
        argv = [sys.executable, f"{seat.home}/../other/server.py"]
    elif case == "prefix-sibling":
        sibling = Path(str(seat.home) + "2") / "marketplace" / "plugins" / "engram"
        sibling.mkdir(parents=True)
        (sibling / "server.py").write_text(FAKE_SERVER)
        argv = [sys.executable, str(sibling / "server.py")]
    elif case == "third-element":
        argv = [sys.executable, str(seat.server), "extra"]
    else:
        argv, executable = ["vim", str(seat.server)], sys.executable
    pid = seat.spawn(argv, executable=executable)
    _refused(seat, seat.run("stop"), pid)


def test_zero_matches_is_refused(seat):
    _refused(seat, seat.run("stop"))


def test_two_matches_under_the_same_parent_are_refused(seat):
    # The session's own Bash child is exactly this case: same parent, same argv.
    a, b = seat.spawn(), seat.spawn()
    r = seat.run("stop")
    _refused(seat, r, a, b)
    assert "2" in r["stderr"], r


def test_right_script_under_another_parent_is_refused(seat):
    elsewhere = seat.new_wrapper()
    pid = seat.spawn(wrapper=elsewhere)
    _refused(seat, seat.run("stop"), pid, wrapper=elsewhere)


def test_a_process_of_another_uid_is_refused(seat):
    pid = seat.spawn()
    _refused(seat, seat.run("stop", env={"FAKE_UID": str(os.getuid() + 1)}), pid)


def test_a_home_that_cannot_be_read_is_refused(seat):
    pid = seat.spawn()
    _refused(seat, seat.run("stop", home=str(seat.tmp / "nope")), pid)


def test_identity_changed_between_the_listing_and_term_sends_no_signal(seat):
    trigger = seat.tmp / "exec-now"
    pid = seat.spawn(env={"FAKE_EXEC_TRIGGER": str(trigger)})
    r = seat.run("stop", env={"CHANGE_AFTER_LISTING": str(trigger)})
    assert r["code"] == 2, r
    assert "stopped_pid=" not in r["stdout"]
    assert seat.signals() == ""
    assert seat.alive(pid)
    assert seat.last()["outcome"] == "error"


# ---------------------------------------------------------------- exit confirmation


def test_a_server_that_ignores_term_is_an_error_and_is_not_killed(seat):
    pid = seat.spawn(env={"FAKE_IGNORE_TERM": "1"})
    r = seat.run("stop", wait="0.5")
    assert r["code"] == 2, r
    assert "stopped_pid=" not in r["stdout"]
    assert seat.signals() == f"{pid} 15\n"  # TERM once, never KILL
    assert seat.alive(pid)
    assert seat.last()["outcome"] == "error"
    assert seat.last()["stopped_pid"] == pid


def test_a_different_ps_start_text_does_not_make_a_live_process_gone(seat):
    pid = seat.spawn(env={"FAKE_IGNORE_TERM": "1"})
    fake = seat.tmp / "fakebin"
    fake.mkdir()
    counter = seat.tmp / "ps-count"
    (fake / "ps").write_text(f'#!/bin/sh\necho x >> "{counter}"\necho "Sat Dec 19 08:07:$(wc -l < "{counter}") 2026"\n')
    (fake / "ps").chmod(0o755)
    r = seat.run("stop", wait="0.5", env={"PATH": f"{fake}:{os.environ['PATH']}"})
    assert r["code"] == 2, r
    assert seat.alive(pid)


# ---------------------------------------------------------------- platform and position


@pytest.mark.parametrize("platform", ["darwin", "win32", "freebsd14", "linux2"])
def test_a_platform_that_is_not_linux_is_refused(seat, platform):
    pid = seat.spawn()
    for cmd in ("check", "stop"):
        _refused(seat, seat.run(cmd, env={"FAKE_PLATFORM": platform}), pid)


def test_a_plugin_cache_copy_is_refused(seat):
    pid = seat.spawn()
    cache = seat.tmp / "cache" / "engram-selfreload"
    shutil.copytree(seat.mod_root, cache)
    copy = cache / "bin" / "selfreload_replace.py"
    for r in (seat.run("stop", helper=copy), seat.run("stop", mod_root=cache),
              seat.run("stop", helper=copy, mod_root=cache)):
        _refused(seat, r, pid)
        assert "installed tree" in r["stderr"], r


# ---------------------------------------------------------------- saved first


def _cp(**over):
    return lambda s: s.checkpoint(**over)


def _no_record(s):
    (s.home / "compact" / "last-checkpoint.json").unlink()


def _no_update_row(s):
    shutil.rmtree(s.home / "selfreload" / "rows")


def _update_row(**over):
    def f(s):
        _no_update_row(s)
        s.update_row(datetime.now(timezone.utc) - timedelta(seconds=120), **over)
    return f


def _bad_row(s):
    (s.home / "selfreload" / "rows" / "99999999999999-00001-x.json").write_text("{ not json")


BACKLOG = {"status": "backlog", "line": "x", "lines": ["x"], "set_aside": []}
CHECKPOINT_CASES = {
    "missing": _no_record,
    "unparseable": _cp(raw="{ not json"),
    "not-an-object": _cp(raw="[1]"),
    "backup-failed": _cp(backup_ok=False),
    "backup-not-boolean": _cp(backup_ok="true"),
    "pending-backlog": _cp(snapshot_backlog=BACKLOG),
    "queue-unreadable": _cp(snapshot_backlog={**BACKLOG, "status": "unreadable"}),
    "no-backlog-field": _cp(snapshot_backlog=None),
    "no-timestamp": _cp(checkpoint_at=None),
    "bad-timestamp": _cp(checkpoint_at="yesterday"),
    "yesterdays-ok": lambda s: s.checkpoint(checkpoint_at=_stamp(datetime.now(timezone.utc) - timedelta(days=1))),
    "older-than-the-update": lambda s: s.checkpoint(
        checkpoint_at=_stamp(datetime.now(timezone.utc) - timedelta(seconds=180))),
    "no-update-row": _no_update_row,
    "update-of-another-session": _update_row(session_id="someone-else"),
    "update-not-ok": _update_row(outcome="error"),
    "unparseable-row": _bad_row,
}


@pytest.mark.parametrize("case", list(CHECKPOINT_CASES))
def test_not_saved_since_this_sessions_update_is_refused(seat, case):
    pid = seat.spawn()
    CHECKPOINT_CASES[case](seat)
    for cmd in ("check", "stop"):
        r = seat.run(cmd)
        _refused(seat, r, pid)
        assert "checkpoint, then call replace again" in r["stderr"], r


def test_the_latest_ok_update_row_is_the_bound(seat):
    pid = seat.spawn()
    seat.update_row(datetime.now(timezone.utc) - timedelta(seconds=30))  # later than the checkpoint
    _refused(seat, seat.run("stop"), pid)


def test_a_set_aside_job_is_not_a_pending_one(seat):
    seat.spawn()
    seat.checkpoint(snapshot_backlog={**BACKLOG, "status": "set_aside"})
    r = seat.run("stop")
    assert r["code"] == 0, r


# ---------------------------------------------------------------- the queue itself (the record holds no count)


def _job(age_s: float = 0.0, seq: int = 1) -> dict:
    return {"type": "job", "turn": 1, "seq": seq, "ts": time.time() - age_s}


def _directory_queue(s):
    (s.home / "db-backup" / ".pending" / "queue.jsonl").mkdir(parents=True)


QUEUE_CASES = {
    "young-job": lambda s: s.queue(_job()),
    "young-job-after-a-done-one": lambda s: s.queue(_job(seq=1), {"type": "done", "turn": 1, "seq": 1}, _job(seq=2)),
    "young-job-beside-a-set-aside-one": lambda s: s.queue(
        _job(seq=1), {"type": "set_aside", "turn": 1, "seq": 1, "reason": "x"}, _job(seq=2)),
    "old-job": lambda s: s.queue(_job(age_s=3600)),
    "a-directory": _directory_queue,
    "not-utf8": lambda s: (s.queue(), (s.home / "db-backup" / ".pending" / "queue.jsonl").write_bytes(b"\xff\n")),
    "job-without-a-time": lambda s: s.queue({"type": "job", "turn": 1, "seq": 1}),
}


PENDING_CASES = {"young-job", "young-job-after-a-done-one", "young-job-beside-a-set-aside-one", "old-job"}


@pytest.mark.parametrize("case", list(QUEUE_CASES))
def test_a_pending_or_unreadable_snapshot_queue_is_refused(seat, case):
    pid = seat.spawn()
    QUEUE_CASES[case](seat)  # the record still says `ok`
    for cmd in ("check", "stop"):
        r = seat.run(cmd)
        _refused(seat, r, pid)
        assert "snapshot queue" in r["stderr"], r
        if case in PENDING_CASES:
            # a new checkpoint queues a new job: telling the agent to checkpoint would loop
            assert "wait a few seconds, then call replace again; do not checkpoint again" in r["stderr"], r
            assert "checkpoint, then call replace again" not in r["stderr"], r
        else:
            assert "checkpoint, then call replace again" in r["stderr"], r


@pytest.mark.parametrize("entries", [
    (), ({"type": "job", "turn": 1, "seq": 1, "ts": 1.0}, {"type": "done", "turn": 1, "seq": 1}),
], ids=["empty", "all-done"])
def test_a_queue_with_nothing_pending_passes(seat, entries):
    seat.spawn()
    seat.queue(*entries)
    r = seat.run("stop")
    assert r["code"] == 0, r


def test_an_installed_tree_without_the_queue_reader_is_refused(seat):
    pid = seat.spawn()
    (seat.home / "marketplace" / "plugins" / "engram" / "engram_snapshot_backlog.py").unlink()
    _refused(seat, seat.run("stop"), pid)


def test_a_queue_reader_that_raises_is_refused(seat):
    pid = seat.spawn()
    reader = seat.home / "marketplace" / "plugins" / "engram" / "engram_snapshot_backlog.py"
    reader.write_text("def read_backlog(engram_home):\n    raise RuntimeError('boom')\n")
    for cmd in ("check", "stop"):
        r = seat.run(cmd)
        _refused(seat, r, pid)
        assert ("the snapshot queue cannot be read (RuntimeError); checkpoint, then call replace again"
                in r["stderr"]), r


# ---------------------------------------------------------------- narrow cells, each against one wrong rule


def test_a_server_launched_by_the_grandparent_does_not_count(seat):
    # this pytest process is the wrapper's parent, so it is the helper's grandparent
    p = subprocess.Popen([sys.executable, str(seat.server)], stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "ready"
        r = seat.run("stop")
        assert r["code"] == 1, r
        assert seat.signals() == ""
        assert p.poll() is None
    finally:
        p.kill()
        p.wait()


@pytest.mark.parametrize("server_side, home_side", [("real", "link"), ("link", "real")])
def test_a_symlinked_seat_home_still_finds_its_server(seat, server_side, home_side):
    link = seat.tmp / "link"
    link.symlink_to(seat.home)
    homes = {"real": seat.home, "link": link}
    under = Path("marketplace") / "plugins" / "engram"
    pid = seat.spawn([sys.executable, str(homes[server_side] / under / "server.py")])
    home = homes[home_side]
    r = seat.run("stop", home=str(home), mod_root=home / under / "tools" / "engram-selfreload")
    assert r["code"] == 0, r
    assert f"stopped_pid={pid}" in r["stdout"]


def test_a_path_that_only_looks_like_the_server_after_normpath_is_refused(seat):
    # <home>/hop/../marketplace/... collapses textually to this home's server and resolves to another file
    other = seat.tmp / "other"
    (other / "deep").mkdir(parents=True)
    (other / "marketplace" / "plugins" / "engram").mkdir(parents=True)
    (other / "marketplace" / "plugins" / "engram" / "server.py").write_text(FAKE_SERVER)
    (seat.home / "hop").symlink_to(other / "deep")
    pid = seat.spawn([sys.executable, f"{seat.home}/hop/../marketplace/plugins/engram/server.py"])
    _refused(seat, seat.run("stop"), pid)


def test_a_listed_pid_that_now_has_another_start_tick_is_not_signalled(seat):
    pid = seat.spawn()
    r = seat.run("stop", env={"LISTED_TICK_SHIFT": "-1"})
    assert r["code"] == 2, r
    assert seat.signals() == ""
    assert seat.alive(pid)


def test_an_unreadable_stat_after_term_is_not_an_exit(seat):
    pid = seat.spawn(env={"FAKE_IGNORE_TERM": "1"})
    r = seat.run("stop", wait="0.5", env={"FAKE_STAT": "unreadable"})
    assert r["code"] == 2, r
    assert "stopped_pid=" not in r["stdout"]
    assert seat.alive(pid)


def test_a_pid_that_has_another_start_tick_after_term_is_gone(seat):
    seat.spawn(env={"FAKE_IGNORE_TERM": "1"})
    r = seat.run("stop", wait="0.5", env={"FAKE_STAT": "new-tick"})
    assert r["code"] == 0, r


def test_confirm_does_not_count_a_process_its_stat_calls_a_zombie(seat):
    # A synthetic state: a real zombie also has an empty cmdline, so the argv rule already refuses it.
    pid = seat.spawn()
    r = seat.run("confirm", "--stopped-pid", "999999999", "--after-tick", "0", wait="0.3",
                 env={"FAKE_STAT": f"zombie:{pid}"})
    assert r["code"] == 1, r
    assert "new_pid=" not in r["stdout"]


@pytest.mark.parametrize("millis", [0, 500])
def test_a_checkpoint_in_the_same_second_as_the_update_row_is_refused(seat, millis):
    pid = seat.spawn()
    second = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=60)
    shutil.rmtree(seat.home / "selfreload" / "rows")
    seat.update_row(second + timedelta(milliseconds=millis))
    seat.checkpoint(checkpoint_at=_stamp(second))
    _refused(seat, seat.run("stop"), pid)


# ---------------------------------------------------------------- the new server


def _confirm(seat, pid, ticks, wait="3"):
    return seat.run("confirm", "--stopped-pid", str(pid), "--after-tick", str(ticks), wait=wait)


def test_confirm_finds_a_server_born_after_the_stopped_one(seat):
    old = seat.spawn()
    ticks = _ticks(old)
    assert seat.run("stop")["code"] == 0
    time.sleep(0.05)
    new = seat.spawn()
    r = _confirm(seat, old, ticks)
    assert r["code"] == 0, r
    assert r["stdout"].splitlines() == [f"new_pid={new}"]
    assert seat.alive(new)
    assert seat.last()["outcome"] == "ok"
    assert seat.last()["new_pid"] == new


def test_confirm_does_not_count_a_server_born_before_the_stopped_one(seat):
    older = seat.spawn()
    r = _confirm(seat, 999999999, _ticks(older), wait="0.3")
    assert r["code"] == 1, r
    assert "new_pid=" not in r["stdout"]
    assert seat.last()["outcome"] == "no_server"
    assert seat.alive(older)


def test_confirm_with_two_newer_servers_is_not_a_confirmation(seat):
    a, b = seat.spawn(), seat.spawn()
    r = _confirm(seat, 999999999, 0, wait="0.3")
    assert r["code"] == 1, r
    assert seat.last()["outcome"] == "no_server"
    assert seat.alive(a) and seat.alive(b)


def test_confirm_does_not_count_a_server_under_another_parent(seat):
    elsewhere = seat.new_wrapper()
    seat.spawn(wrapper=elsewhere)
    r = _confirm(seat, 999999999, 0, wait="0.3")
    assert r["code"] == 1, r
    assert seat.last()["outcome"] == "no_server"


# ---------------------------------------------------------------- last-replace.txt


def test_last_replace_holds_outcome_pids_and_time_and_nothing_else(seat):
    pid = seat.spawn()
    assert seat.run("stop")["code"] == 0
    rec = seat.last()
    assert set(rec) == {"outcome", "stopped_pid", "new_pid", "time"}
    assert rec["outcome"] == "stopped"
    assert rec["stopped_pid"] == pid and rec["new_pid"] is None
    datetime.strptime(rec["time"], "%Y-%m-%dT%H:%M:%SZ")
    assert sorted(p.name for p in (seat.home / "selfreload").iterdir()) == ["last-replace.txt", "rows"]


def test_a_record_that_cannot_be_written_refuses_before_the_signal(seat):
    pid = seat.spawn()
    (seat.home / "selfreload" / "last-replace.txt").mkdir()
    r = seat.run("stop")
    assert r["code"] == 1, r
    assert "last-replace.txt" in r["stderr"], r
    assert seat.signals() == ""
    assert seat.alive(pid)
