"""Cells for tools/engram-selfreload/bin/selfreload_replace.py (engram-alpha#5326): the helper that
stops the session's own memory server. Contract-first: written before the helper existed.

Real processes. A WRAPPER process stands in for `claude`: it spawns the fake memory servers and it
spawns the helper, so "the helper's own parent" is a real pid and so is "the server's parent".

SAFETY. This host runs live memory servers. Three things keep this file away from them:
the seat home is a tmp directory (no live server.py has that realpath), the servers are children of
the wrapper, and every helper run goes through `driver.py`, which replaces os.kill with a version
that REFUSES any target that is not a descendant of this pytest process (and fails the cell). The
guard holds under a mutated helper too. Nothing here matches a process by name.

Linux and macOS. The helper reads the process table with /proc on Linux and with libproc + sysctl on macOS
(the same identity rule). The seams a real process cannot produce differ per platform, so the DRIVER has one
version of each for the platform it runs on. On macOS the guard is PROVEN FIRST: the `guard_proven` fixture
(which every `seat` depends on) runs the driver against processes this file spawned and fails the whole file
before any stop cell if the guard lets a non-descendant through. The cells that need only byte fixtures or
fake seams (the parsers, the EPERM and ESRCH mapping, the pid-list rules) run on every platform.
"""
from __future__ import annotations

import ctypes
import errno
import importlib.util
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import engram_pidfile  # the shared KERN_PROCARGS2 parse; tests/conftest.py puts src/engram on sys.path

DARWIN = sys.platform == "darwin"
pytestmark = pytest.mark.skipif(sys.platform not in ("linux", "darwin"),
                                reason="the replace helper reads the process table on Linux and macOS only (#5326)")
only_darwin = pytest.mark.skipif(not DARWIN, reason="reads the real macOS process table")

REPO = Path(__file__).resolve().parent.parent
HELPER_SRC = REPO / "tools" / "engram-selfreload" / "bin" / "selfreload_replace.py"
SESSION = "sess-1"

FAKE_SERVER = """\
import os, signal, sys, time
if os.environ.get("FAKE_IGNORE_TERM"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
trigger = os.environ.get("FAKE_EXEC_TRIGGER")
print("ready", flush=True)
if os.environ.get("FAKE_EXIT_AFTER"):
    time.sleep(float(os.environ["FAKE_EXIT_AFTER"]))
    sys.exit(0)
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
import ctypes, importlib.util, os, signal, subprocess, sys, time  # ctypes first: it reads sys.platform at import
root = int(os.environ["GUARD_ROOT"])
log = os.environ["GUARD_LOG"]
real_kill = os.kill
IS_DARWIN = sys.platform == "darwin"  # read before FAKE_PLATFORM can change it

def parent_of(pid):
    if IS_DARWIN:
        # absolute path: a test puts a fake `ps` first on PATH
        out = subprocess.run(["/bin/ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True,
                             timeout=10)
        if out.returncode != 0:
            raise ValueError("no such process")
        return int(out.stdout.strip())
    with open("/proc/%d/stat" % pid) as f:
        return int(f.read().rsplit(")", 1)[1].split()[1])

def descends(pid):
    for _ in range(64):
        if pid == root:
            return True
        try:
            pid = parent_of(pid)
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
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
probe = os.environ.get("GUARD_PROBE")
if probe:
    # the guard's own proof: aim one TERM at a pid the test spawned, report whether the guard let it through
    try:
        os.kill(int(probe), signal.SIGTERM)
        print("sent")
    except RuntimeError:
        print("refused")
    sys.exit(0)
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
    # What the helper's own reads of the process table show: `zombie:<pid>` at once; `unreadable` and
    # `new-tick` only after the TERM was sent; `eperm-recheck` only after the listing. A real process cannot
    # be put in these states safely.
    sent = []
    guarded_kill = os.kill

    def kill_and_note(pid, sig):
        guarded_kill(pid, sig)
        if sig == signal.SIGTERM:
            sent.append(pid)

    os.kill = kill_and_note

if fake_stat and not IS_DARWIN:
    import builtins, io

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

if fake_stat and IS_DARWIN:
    import errno
    real_call = mod._pidinfo_call
    after_listing = []

    def fake_call(pid):
        n, info, err = real_call(pid)
        if after_listing or (fake_stat == "unreadable" and pid in sent):
            return 0, info, errno.EPERM  # what libproc says for a process it will not show
        if n > 0 and fake_stat == "zombie:%d" % pid:
            info.pbi_status = 5  # SZOMB
        if n > 0 and fake_stat == "new-tick" and pid in sent:
            info.pbi_start_tvusec += 1
        return n, info, err

    mod._pidinfo_call = fake_call
    if fake_stat == "eperm-recheck":
        listed_once = mod.find_server

        def find_then_hide(*a, **kw):
            found = listed_once(*a, **kw)
            after_listing.append(True)
            return found

        mod.find_server = find_then_hide
change = os.environ.get("CHANGE_AFTER_LISTING")
if change:
    real_find = mod.find_server

    def has_extra(pid):
        if IS_DARWIN:
            out = subprocess.run(["/bin/ps", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True,
                                 text=True, timeout=10)
            return out.stdout.strip().endswith("extra")
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            return f.read().endswith(b"extra\\0")

    def find_then_change(*a, **kw):
        found = real_find(*a, **kw)
        open(change, "w").close()
        deadline = time.time() + 10
        while time.time() < deadline:
            if has_extra(found.pid):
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
    for name in ("engram_regular_io.py", "engram_config_io.py", "engram_snapshot_backlog.py", "engram_pidfile.py"):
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


SLEEPER = [sys.executable, "-c", "import time; time.sleep(120)"]


@pytest.fixture(scope="module")
def guard_proven(tmp_path_factory):
    """The signal guard, proven against processes THIS fixture spawned, before any cell that can stop a process.
    Targets are only ever the two sleepers below (children of this pytest process); a guard that fails lets
    one of them take a TERM and nothing else. Returns the evidence for the cell that asserts it."""
    tmp = tmp_path_factory.mktemp("guard")
    (tmp / "driver.py").write_text(DRIVER)
    a = subprocess.Popen(SLEEPER)
    b = subprocess.Popen(SLEEPER)
    c = subprocess.Popen(SLEEPER)
    evidence = {}
    try:
        def probe(root: int, target: int, name: str) -> str:
            log = tmp / (name + ".log")
            r = subprocess.run([sys.executable, str(tmp / "driver.py"), "unused"], capture_output=True, text=True,
                               timeout=30, env={**os.environ, "GUARD_ROOT": str(root), "GUARD_LOG": str(log),
                                                "GUARD_PROBE": str(target)})
            assert r.returncode == 0, r
            evidence[name] = (r.stdout.strip(), log.exists())
            return r.stdout.strip()

        # not a descendant of the root: the sleeper `b` is a child of pytest, the root here is the sleeper `a`
        refused = probe(a.pid, b.pid, "non-descendant")
        survived = b.poll() is None
        # a pid that does not exist is not a descendant either
        refused_none = probe(os.getpid(), 999999999, "no-such-pid")
        # the positive control: a child of the root is let through, so the refusals above are not a dead guard
        allowed = probe(os.getpid(), c.pid, "descendant")
        c.wait(timeout=10)
        evidence["summary"] = (refused, survived, refused_none, allowed, c.returncode)
        if (refused, survived, refused_none, allowed, c.returncode) != ("refused", True, "refused", "sent", -15):
            pytest.fail("the signal guard does not work on this platform: %r; no stop cell may run" % (evidence,),
                        pytrace=False)
        yield evidence
    finally:
        for proc in (a, b, c):
            if proc.poll() is None:
                proc.kill()
            proc.wait()


@pytest.fixture
def seat(tmp_path, guard_proven):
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


# struct proc_bsdinfo of <sys/proc_info.h>, written out by hand here (not taken from the helper) so a layout
# slip in the helper is not silently shared with the test: 12 u32, comm[16], name[32], 5 u32, i32, 2 u64.
BSDINFO = struct.Struct("=12I16s32s5IiQQ")


def _darwin_pidinfo(pid: int):
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    lib.proc_pidinfo.restype = ctypes.c_int
    buf = ctypes.create_string_buffer(BSDINFO.size)
    ctypes.set_errno(0)
    n = lib.proc_pidinfo(pid, 3, 0, buf, BSDINFO.size)  # PROC_PIDTBSDINFO
    return n, BSDINFO.unpack(buf.raw) if n == BSDINFO.size else None, ctypes.get_errno()


def _ticks(pid: int) -> int:
    """The start tick the way the helper must report it: Linux, field 22 of /proc/<pid>/stat; macOS, the start
    time in microseconds."""
    if DARWIN:
        n, fields, err = _darwin_pidinfo(pid)
        assert n == BSDINFO.size, (n, err)
        return fields[-2] * 10**6 + fields[-1]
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


def _interpreter_that_keeps_argv0() -> str:
    """An interpreter whose process shows the argv[0] it was given. On macOS the framework `python3` is a stub
    that re-executes Python.app's binary with argv[0] rewritten to that binary's path (the shape the live server
    has), so a process started through it can never be called "vim"; the binary inside the app does not."""
    if not DARWIN:
        return sys.executable
    app = Path(sys.base_prefix) / "Resources" / "Python.app" / "Contents" / "MacOS" / "Python"
    if not app.exists():
        pytest.skip("no Python.app binary under sys.base_prefix to start without the re-exec")
    return str(app)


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
        argv, executable = ["vim", str(seat.server)], _interpreter_that_keeps_argv0()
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


@pytest.mark.parametrize("platform", ["win32", "freebsd14", "linux2", "cygwin", "aix"])
def test_a_platform_that_is_not_linux_or_macos_is_refused(seat, platform):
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


# ================================================================ the signal guard, proven first

def test_the_signal_guard_refuses_a_non_descendant_and_lets_a_descendant_through(guard_proven):
    """Every cell below that stops a process depends on `guard_proven`; this cell reads what it saw. The guard
    was aimed only at sleepers this file spawned: one that is not under the guard's root (refused, still
    alive), a pid that does not exist (refused), and one that is (let through: the control that shows the
    refusals are not a guard that refuses everything)."""
    assert guard_proven["non-descendant"] == ("refused", True)  # refused, and the refusal was logged
    assert guard_proven["no-such-pid"] == ("refused", True)
    assert guard_proven["descendant"] == ("sent", False)
    assert guard_proven["summary"] == ("refused", True, "refused", "sent", -15)


# ================================================================ the macOS reader, on byte fixtures and fake seams
# These run on every platform: they call the reader's parsers and mappings directly, with the libproc and sysctl
# calls replaced by seams. No process is read and none is signalled.

PLUGIN_ROOT = "/seat/marketplace/plugins/engram"
FIXED_UID, FIXED_PARENT = 501, 4000
SERVER_ARGV = ["/usr/bin/python3", PLUGIN_ROOT + "/server.py"]
FRAMEWORK = "/Library/Frameworks/Python.framework/Versions/3.12/Resources/Python.app/Contents/MacOS/Python"
START_SEC, START_USEC = 1_766_000_000, 123_456


@pytest.fixture
def mod():
    spec = importlib.util.spec_from_file_location("helper_under_pure_test", HELPER_SRC)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    module._pidfile = engram_pidfile  # what load_matcher sets from the installed tree
    yield module
    sys.modules.pop(spec.name, None)


@pytest.fixture
def matcher():
    path = REPO / "src" / "engram" / "tools" / "check_stale_processes.py"
    spec = importlib.util.spec_from_file_location("matcher_under_pure_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(spec.name, None)


def _procargs(argv, env=(), exec_path=None, pad=None, argc=None) -> bytes:
    """A KERN_PROCARGS2 buffer: int argc, exec path, NUL padding, argc strings, then the environment. The padding
    is the measured one (argv[0] at the next multiple of 8 after the path's NUL, counted from after argc) unless
    `pad` forces 1 + pad NULs."""
    path = (argv[0] if exec_path is None else exec_path).encode()
    nuls = -(-(len(path) + 1) // 8) * 8 - len(path) if pad is None else 1 + pad
    out = struct.pack("i", len(argv) if argc is None else argc)
    out += path + b"\0" * nuls
    out += b"".join(a.encode() + b"\0" for a in argv)
    return out + b"".join(e.encode() + b"\0" for e in env)


class FakeTable:
    """The libc calls of the macOS reader, replaced. `rows` map a pid to a record or to a call result."""

    def __init__(self, mod):
        self.mod = mod
        self.rows: dict[int, tuple] = {}
        self.args: dict[int, object] = {}
        self.argv_asked: list[int] = []
        self.sizes: list[int] = []

    def add(self, pid, *, ppid=FIXED_PARENT, uid=FIXED_UID, status=2, args=SERVER_ARGV, usec=START_USEC):
        info = self.mod._BsdInfo()
        info.pbi_pid, info.pbi_ppid, info.pbi_uid, info.pbi_status = pid, ppid, uid, status
        info.pbi_start_tvsec, info.pbi_start_tvusec = START_SEC, usec
        self.rows[pid] = ("ok", info)
        if args is not None:
            self.args[pid] = _procargs(args) if isinstance(args, list) else args
        return pid

    def fail(self, pid, n, err):
        self.rows[pid] = ("call", n, err)

    def pidinfo(self, pid):
        row = self.rows.get(pid, ("call", 0, errno.ESRCH))
        if row[0] == "ok":
            return ctypes.sizeof(self.mod._BsdInfo), row[1], 0
        return row[1], self.mod._BsdInfo(), row[2]

    def procargs(self, pid, size):
        self.argv_asked.append(pid)
        self.sizes.append(size)
        row = self.args.get(pid, errno.ESRCH)
        return (0, row, 0) if isinstance(row, bytes) else (-1, b"", row)

    def listpids(self, capacity):
        if capacity == 0:
            return len(self.rows), [], 0
        pids = sorted(self.rows)[:capacity]
        return len(pids), pids, 0

    def install(self, monkeypatch):
        monkeypatch.setattr(self.mod, "_darwin", lambda: True)
        monkeypatch.setattr(self.mod, "_pidinfo_call", lambda pid: self.pidinfo(pid))
        monkeypatch.setattr(self.mod, "_procargs_call", lambda pid, size: self.procargs(pid, size))
        monkeypatch.setattr(self.mod, "_argmax_call", lambda: (0, 1 << 20, 0))
        monkeypatch.setattr(self.mod, "_listpids_call", lambda capacity: self.listpids(capacity))
        monkeypatch.setattr(os, "getuid", lambda: FIXED_UID)
        monkeypatch.setattr(os, "getppid", lambda: FIXED_PARENT)
        return self


@pytest.fixture
def table(mod, monkeypatch):
    return FakeTable(mod).install(monkeypatch)


def _identity(mod, matcher, pid):
    return mod.identity(pid, FIXED_PARENT, PLUGIN_ROOT, matcher)


# ---- contract 6: the KERN_PROCARGS2 parse is exact

def _argv(raw: bytes):
    """The shared parse, as the helper hands it on: strings, or None."""
    parts = engram_pidfile.procargs2_argv(raw)
    return None if parts is None else [os.fsdecode(x) for x in parts]


def test_the_argument_parse_takes_exactly_argc_strings_and_never_reads_the_environment():
    env = ["PATH=/usr/bin", "DECOY=" + PLUGIN_ROOT + "/server.py", "LAST=1"]
    assert _argv(_procargs(SERVER_ARGV, env=env)) == SERVER_ARGV
    assert _argv(_procargs(SERVER_ARGV[:1], env=env)) == SERVER_ARGV[:1]


def test_an_environment_string_that_ends_in_server_py_is_not_an_argument(mod, matcher, table):
    # one argument short of the server shape, with the server path sitting in the environment
    table.add(10, args=_procargs(["/usr/bin/python3"], env=[PLUGIN_ROOT + "/server.py"]))
    assert _identity(mod, matcher, 10) is None
    # and the server shape with the same string in the environment is still exactly two elements
    table.add(11, args=_procargs(SERVER_ARGV, env=[PLUGIN_ROOT + "/server.py"]))
    assert _identity(mod, matcher, 11) == (11, START_SEC * 10**6 + START_USEC)


def test_an_empty_argument_after_argv0_is_still_an_argument():
    assert _argv(_procargs(["/usr/bin/python3", ""], env=["A=b"])) == ["/usr/bin/python3", ""]
    assert _argv(_procargs(["/usr/bin/python3", "", "x"])) == ["/usr/bin/python3", "", "x"]


def test_an_empty_argument_does_not_make_a_third_element_pass_as_two(mod, matcher, table):
    table.add(12, args=_procargs(SERVER_ARGV + [""]))
    assert _identity(mod, matcher, 12) is None


SEAT_SERVER = PLUGIN_ROOT + "/server.py"
# Clio's shape: argv ['', <abs python>] and the exact server path as the FIRST environment string. A parse that
# skips every NUL after the exec path swallows the empty argv[0] and reads [<abs python>, <server path>].
EMPTY_ARGV0 = _procargs(["", "/usr/bin/python3"], env=[SEAT_SERVER, "A=b"], exec_path="/usr/bin/python3")


def test_an_empty_argv0_is_never_parsed():
    assert engram_pidfile.procargs2_argv(EMPTY_ARGV0) is None


def test_an_empty_argv0_with_the_server_path_in_the_environment_never_matches(mod, matcher, table):
    table.add(15, args=EMPTY_ARGV0)
    assert mod.read_argv(15) is None
    assert _identity(mod, matcher, 15) is None
    assert mod.matches(PLUGIN_ROOT, matcher) == []


@pytest.mark.parametrize("raw", [
    pytest.param(_procargs(["/p", "a", "b"], argc=4), id="argc-4-three-strings"),
    pytest.param(_procargs(["/p", "a"])[:-1], id="last-string-unterminated"),
    pytest.param(struct.pack("i", 1) + b"/p\0" + b"\0" * 5, id="no-strings-at-all"),
    pytest.param(struct.pack("i", 1) + b"/p", id="no-nul-after-the-path"),
    pytest.param(b"\x02\0", id="shorter-than-argc"),
    pytest.param(b"", id="empty"),
    pytest.param(_procargs(["/p", "a"], argc=-1), id="negative-argc"),
    pytest.param(struct.pack("i", 2) + b"/p\0x\0\0\0\0\0" + b"/p\0a\0", id="padding-not-all-nul"),
    pytest.param(_procargs(["/p", "a"], pad=8), id="padding-wider-than-the-rule"),
    pytest.param(_procargs(["/usr/bin/python3", "a"], pad=0), id="padding-narrower-than-the-rule"),
])
def test_a_buffer_the_measured_rule_does_not_recognise_is_not_parsed(raw):
    assert engram_pidfile.procargs2_argv(raw) is None


def test_a_truncated_buffer_is_not_read_by_the_reader(mod, matcher, table):
    table.add(13, args=_procargs(SERVER_ARGV)[:-9])  # cut inside the second argument
    assert mod.read_argv(13) is None
    assert _identity(mod, matcher, 13) is None


def test_the_framework_python_shape_passes_identity(mod, matcher, table):
    argv = [FRAMEWORK, PLUGIN_ROOT + "/server.py"]
    table.add(14, args=_procargs(argv, exec_path=FRAMEWORK, env=["HOME=/Users/x"]))
    found = _identity(mod, matcher, 14)
    assert found is not None and found.pid == 14


def test_the_identity_rule_is_the_linux_rule(mod, matcher, table):
    other = PLUGIN_ROOT.replace("/seat/", "/other/")
    table.add(20, args=[SERVER_ARGV[0], other + "/server.py"])        # another home
    table.add(21, args=[SERVER_ARGV[0], "server.py"])                 # not absolute
    table.add(22, args=["/usr/bin/vim", PLUGIN_ROOT + "/server.py"])  # not a python
    table.add(23, args=SERVER_ARGV + ["extra"])                       # three elements
    table.add(24, args=SERVER_ARGV[:1])                               # one element
    for pid in (20, 21, 22, 23, 24):
        assert _identity(mod, matcher, pid) is None, pid
    table.add(26)
    assert _identity(mod, matcher, 26) is not None


# ---- contract 8: ticks are the start time in microseconds

def test_ticks_are_the_start_time_in_microseconds(mod, matcher, table):
    table.add(30)
    found = _identity(mod, matcher, 30)
    assert found.ticks == START_SEC * 10**6 + START_USEC
    assert re.fullmatch(r"(?:0|[1-9][0-9]{0,18})", str(found.ticks))  # the mod's TICKS pattern
    assert found.ticks < 2**53  # a JS Number holds it exactly
    table.add(31, usec=START_USEC + 1)
    assert _identity(mod, matcher, 31).ticks == found.ticks + 1


# ---- contract 2: uid first, then state and parent, then argv

def test_the_arguments_are_asked_only_about_this_accounts_live_children_of_the_parent(mod, matcher, table):
    table.fail(1, 0, errno.EPERM)                       # root's
    table.add(2, uid=FIXED_UID + 1)                     # another account's, readable
    table.add(3, ppid=FIXED_PARENT + 1)                 # another parent
    table.add(4, status=5)                              # a zombie record
    table.add(6)                                        # ours
    # 5 does not exist (ESRCH): no row
    found = mod.matches(PLUGIN_ROOT, matcher)
    assert [f.pid for f in found] == [6]
    assert table.argv_asked == [6], "KERN_PROCARGS2 was asked about a process that is not this account's child"


# ---- contract 3: EPERM is "not ours" only in the enumeration

def test_eperm_in_the_enumeration_is_skipped_not_refused(mod, matcher, table):
    table.fail(1, 0, errno.EPERM)
    table.add(2)
    assert _identity(mod, matcher, 1) is None
    assert [f.pid for f in mod.matches(PLUGIN_ROOT, matcher)] == [2]


def test_eperm_in_the_exit_check_is_not_gone(mod, matcher, table):
    table.add(40)
    found = _identity(mod, matcher, 40)
    table.fail(40, 0, errno.EPERM)
    with pytest.raises(mod.Refused):
        mod._stat(40, matcher)  # the shared per-pid reader never turns EPERM into "no such process"
    assert mod.gone(found, matcher) is False


def test_eperm_in_the_pre_signal_reread_is_not_the_same_process(mod, matcher, table):
    table.add(41)
    found = _identity(mod, matcher, 41)
    table.fail(41, 0, errno.EPERM)
    assert _identity(mod, matcher, 41) != found  # stop() raises Failed on this and sends no signal


# ---- contract 4: ESRCH is gone / not present; a zombie reads as gone

def test_esrch_is_gone_and_not_present(mod, matcher, table):
    table.add(50)
    found = _identity(mod, matcher, 50)
    del table.rows[50]  # proc_pidinfo: 0 with ESRCH
    assert mod._stat(50, matcher) is None
    assert _identity(mod, matcher, 50) is None
    assert mod.gone(found, matcher) is True


def test_a_process_that_exits_between_the_two_reads_is_not_present(mod, matcher, table):
    table.add(51)
    del table.args[51]  # the argument read gets ESRCH
    assert _identity(mod, matcher, 51) is None


def test_a_zombie_record_reads_as_state_z_and_never_matches(mod, matcher, table):
    table.add(52, status=5)
    assert mod._stat(52, matcher)[0] == "Z"
    assert _identity(mod, matcher, 52) is None
    table.add(53)
    found = _identity(mod, matcher, 53)
    table.add(53, status=5)
    assert mod.gone(found, matcher) is True


def test_a_changed_start_time_is_gone(mod, matcher, table):
    table.add(54)
    found = _identity(mod, matcher, 54)
    table.add(54, usec=START_USEC + 5)
    assert mod.gone(found, matcher) is True
    table.add(54)
    assert mod.gone(found, matcher) is False


# ---- contract 5: proc_pidinfo must fill the whole record

BAD_RETURNS = [
    pytest.param(0, errno.EIO, id="zero-with-eio"),
    pytest.param(-1, errno.EIO, id="minus-one-with-eio"),
    pytest.param(0, 0, id="zero-with-no-errno"),
    pytest.param(40, 0, id="short"),
    pytest.param(40, errno.ESRCH, id="short-with-a-stale-esrch"),
    pytest.param(200, 0, id="larger"),
    pytest.param(0, errno.EACCES, id="zero-with-eacces"),
]


@pytest.mark.parametrize("n, err", BAD_RETURNS)
def test_a_proc_pidinfo_return_that_is_not_the_whole_record_refuses(mod, matcher, table, monkeypatch, n, err):
    table.add(60)
    looks_right = table.rows[60][1]  # a record that LOOKS like the server but was not filled by the call
    monkeypatch.setattr(mod, "_pidinfo_call", lambda pid: (n, looks_right, err))
    with pytest.raises(mod.Refused):
        _identity(mod, matcher, 60)
    with pytest.raises(mod.Refused):
        mod._stat(60, matcher)
    assert mod.gone(mod.Found(60, 1), matcher) is False  # unreadable is not gone


@pytest.mark.parametrize("n, err", [(0, errno.EIO), (40, 0), (-1, errno.EIO)])
def test_a_bad_proc_pidinfo_return_in_the_enumeration_refuses_it_is_not_a_skip(mod, matcher, table, n, err):
    table.add(61)
    table.fail(62, n, err)
    with pytest.raises(mod.Refused):
        mod.matches(PLUGIN_ROOT, matcher)


# ---- contract 6 (the call): size from ARGMAX, retry once on ENOMEM, refuse otherwise

def _scripted(table, monkeypatch, script):
    """A procargs seam that answers from `script`, a list of (rc, raw, err), and remembers the sizes asked."""
    calls = list(script)

    def procargs(pid, size):
        table.sizes.append(size)
        return calls.pop(0)

    monkeypatch.setattr(table.mod, "_procargs_call", procargs)


def test_the_buffer_is_sized_from_argmax_and_enomem_is_retried_once_larger(mod, table, monkeypatch):
    _scripted(table, monkeypatch, [(-1, b"", errno.ENOMEM), (0, _procargs(SERVER_ARGV), 0)])
    assert mod.read_argv(70) == SERVER_ARGV
    assert table.sizes[0] == 1 << 20 and table.sizes[1] > table.sizes[0]


def test_enomem_twice_refuses(mod, table, monkeypatch):
    _scripted(table, monkeypatch, [(-1, b"", errno.ENOMEM)] * 2)
    with pytest.raises(mod.Refused):
        mod.read_argv(71)
    assert len(table.sizes) == 2  # once, larger, and no more


@pytest.mark.parametrize("err", [errno.EPERM, errno.EINVAL, errno.EIO])
def test_a_failed_argument_read_refuses(mod, table, monkeypatch, err):
    _scripted(table, monkeypatch, [(-1, b"", err)])
    with pytest.raises(mod.Refused):
        mod.read_argv(72)


def test_a_short_successful_argument_read_is_not_an_argv(mod, table, monkeypatch):
    _scripted(table, monkeypatch, [(0, b"\x02\0", 0)])
    assert mod.read_argv(73) is None  # the shared rule does not recognise it: never a match, never signalled


def test_a_failed_argmax_refuses(mod, table, monkeypatch):
    monkeypatch.setattr(mod, "_argmax_call", lambda: (-1, 0, errno.EPERM))
    with pytest.raises(mod.Refused):
        mod.read_argv(74)


# ---- the shared parse: one rule in one place (#5326 round 2)

RAW_CASES = [
    pytest.param(_procargs(SERVER_ARGV, env=["A=b"]), id="server-shape"),
    pytest.param(_procargs([FRAMEWORK, SEAT_SERVER], exec_path=FRAMEWORK), id="framework-shape"),
    pytest.param(_procargs(["/usr/bin/python3", ""], env=["A=b"]), id="empty-second-argument"),
    pytest.param(EMPTY_ARGV0, id="empty-argv0"),
    pytest.param(_procargs(["/p", "a"])[:-1], id="unterminated-last"),
    pytest.param(_procargs(["/p", "a"], pad=8), id="wide-padding"),
    pytest.param(b"\x02\0", id="short"),
    pytest.param(b"", id="empty"),
]


@pytest.mark.parametrize("raw", RAW_CASES)
def test_the_helper_and_the_pidfile_reader_agree_on_every_buffer(mod, table, monkeypatch, raw):
    _scripted(table, monkeypatch, [(0, raw, 0)])
    shared = engram_pidfile.procargs2_argv(raw)
    assert mod.read_argv(80) == (None if shared is None else [os.fsdecode(x) for x in shared])


@pytest.mark.parametrize("raw", RAW_CASES)
def test_the_pidfile_command_line_is_the_shared_parse_joined(monkeypatch, raw):
    monkeypatch.setattr(engram_pidfile, "_darwin_procargs2", lambda pid: (raw, 0))
    shared = engram_pidfile.procargs2_argv(raw)
    want = None if shared is None else b" ".join(shared).decode("utf-8", "replace")
    assert engram_pidfile._read_process_cmdline_darwin(1) == want


def test_a_relative_argv1_never_passes_whatever_the_cwd(mod, matcher, table, monkeypatch, tmp_path):
    # `server.py`, relative, read from a helper whose cwd IS the plugin root: its realpath equals the seat's
    # server, so only the absolute-path check keeps it out (the Linux reader has the same check)
    monkeypatch.chdir(tmp_path)
    table.add(16, args=_procargs(["/usr/bin/python3", "server.py"]))
    assert mod.identity(16, FIXED_PARENT, str(tmp_path), matcher) is None
    # the same record with the absolute path passes, so the cell is not trivially None
    table.add(17, args=_procargs(["/usr/bin/python3", str(tmp_path / "server.py")]))
    assert mod.identity(17, FIXED_PARENT, str(tmp_path), matcher) is not None


def test_a_pbi_pid_that_is_not_the_pid_asked_about_refuses(mod, matcher, table):
    table.add(18)
    table.rows[18][1].pbi_pid = 19  # the kernel answered for another process
    with pytest.raises(mod.Refused):
        mod.read_bsdinfo(18)
    with pytest.raises(mod.Refused):
        _identity(mod, matcher, 18)
    with pytest.raises(mod.Refused):
        mod.matches(PLUGIN_ROOT, matcher)


def test_the_installed_trees_pidfile_reader_is_loaded_before_any_signal(seat):
    (seat.home / "marketplace" / "plugins" / "engram" / "engram_pidfile.py").unlink()
    pid = seat.spawn()
    r = seat.run("stop")
    _refused(seat, r, pid)
    assert "process matcher cannot be loaded" in r["stderr"], r


# ---- contract 7: the pid list is whole or it refuses

def test_the_pid_list_is_sized_by_a_probe_with_headroom(mod, monkeypatch):
    asked = []

    def call(capacity):
        asked.append(capacity)
        return (7, [], 0) if capacity == 0 else (7, [3, 4, 5, 6, 7, 8, 9], 0)

    monkeypatch.setattr(mod, "_listpids_call", call)
    assert mod._list_pids_darwin() == [3, 4, 5, 6, 7, 8, 9]
    assert asked[0] == 0 and asked[1] > 7


def test_a_pid_list_that_filled_the_buffer_is_retried_larger(mod, monkeypatch):
    asked = []

    def call(capacity):
        asked.append(capacity)
        if capacity == 0:
            return 10, [], 0
        n = capacity if len(asked) == 2 else 12  # the first sized call comes back full, the second does not
        return n, list(range(1, n + 1)), 0

    monkeypatch.setattr(mod, "_listpids_call", call)
    assert mod._list_pids_darwin() == list(range(1, 13))
    assert asked[2] > asked[1]


def test_a_pid_list_that_fills_the_buffer_twice_is_refused(mod, monkeypatch):
    monkeypatch.setattr(mod, "_listpids_call",
                        lambda c: (10, [], 0) if c == 0 else (c, list(range(1, c + 1)), 0))
    with pytest.raises(mod.Refused):
        mod._list_pids_darwin()


@pytest.mark.parametrize("fail_at", [0, 1])
def test_a_pid_list_call_that_fails_is_refused(mod, monkeypatch, fail_at):
    state = []

    def call(capacity):
        state.append(capacity)
        if len(state) - 1 == fail_at:
            return -1, [], errno.EPERM
        return (5, [], 0) if capacity == 0 else (5, [1, 2, 3, 4, 5], 0)

    monkeypatch.setattr(mod, "_listpids_call", call)
    with pytest.raises(mod.Refused):
        mod._list_pids_darwin()


def test_a_match_list_is_never_built_from_a_partial_table(mod, matcher, table, monkeypatch):
    table.add(80)
    monkeypatch.setattr(mod, "_listpids_call",
                        lambda c: (10, [], 0) if c == 0 else (c, [80] * c, 0))
    with pytest.raises(mod.Refused):
        mod.matches(PLUGIN_ROOT, matcher)


# ---- contract 10: the platform guard

@pytest.mark.parametrize("platform, accepted", [
    ("linux", True), ("darwin", True), ("win32", False), ("freebsd14", False), ("linux2", False),
    ("cygwin", False), ("aix", False)])
def test_the_platform_guard_accepts_linux_and_darwin_only(mod, monkeypatch, capsys, platform, accepted):
    monkeypatch.setattr(sys, "platform", platform)
    assert mod.main(["no-such-command"]) == 1  # past the guard it is a usage refusal; before it, the platform one
    err = capsys.readouterr().err
    assert ("usage:" in err) is accepted, err
    assert (f"not on {platform}" in err) is (not accepted), err


# ================================================================ the macOS reader on real processes (darwin only)

@only_darwin
def test_every_libc_call_has_argtypes_restype_and_errno(mod):
    lib = mod._libc()
    for name in ("proc_pidinfo", "proc_listallpids", "sysctl"):
        fn = getattr(lib, name)
        assert fn.argtypes is not None and fn.restype is not None, name
        assert fn._flags_ & ctypes._FUNCFLAG_USE_ERRNO, name


@only_darwin
def test_the_real_reader_agrees_with_an_independent_read_of_this_process(mod, matcher):
    me = os.getpid()
    state, ppid, ticks = mod._stat(me, matcher)
    assert ppid == os.getppid()
    assert ticks == _ticks(me)
    assert state != "Z"
    # a real child, with an empty argument and a server.py-looking string in its environment
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "", "x"],
                             env={**os.environ, "DECOY": "/x/server.py"})
    try:
        argv = mod.read_argv(child.pid)
        assert argv[1:] == ["-c", "import time; time.sleep(60)", "", "x"], argv
        assert os.path.basename(argv[0]) == os.path.basename(sys.executable)
        assert mod._stat(child.pid, matcher)[1] == me
    finally:
        child.kill()
        child.wait()


# execve(2) from ctypes, so the environment can hold a bare string (a dict-based os.execve writes NAME=value).
RAW_EXEC = """\
import ctypes, os, sys
lib = ctypes.CDLL(None, use_errno=True)
lib.execve.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_char_p), ctypes.POINTER(ctypes.c_char_p)]
exe, argv, env = sys.argv[1], sys.argv[2].split("|"), sys.argv[3].split("|")
vec = lambda xs: (ctypes.c_char_p * (len(xs) + 1))(*[x.encode() for x in xs], None)
lib.execve(exe.encode(), vec(argv), vec(env))
sys.exit("execve failed, errno %d" % ctypes.get_errno())
"""


def _blind_nul_skip(raw: bytes) -> list[bytes]:
    """The parse this PR started with: skip every NUL after the exec path, then take argc strings."""
    (argc,) = struct.unpack("i", raw[:4])
    pos = raw.index(b"\0", 4)
    while raw[pos] == 0:
        pos += 1
    out = []
    for _ in range(argc):
        end = raw.index(b"\0", pos)
        out.append(raw[pos:end])
        pos = end + 1
    return out


@only_darwin
def test_a_real_process_with_an_empty_argv0_and_the_server_path_in_its_environment_never_matches(
        seat, mod, matcher):
    """Clio's shape, made real: argv ['', <a python-named script>], environment [<this seat's server.py>] and
    nothing else, started by raw execve as a direct child of the helper's parent (the wrapper)."""
    fake = seat.tmp / "fake"
    fake.mkdir()
    (fake / "python3").write_text("echo ready\n/bin/sleep 120\n")
    (seat.tmp / "raw_exec.py").write_text(RAW_EXEC)
    pid = seat.spawn([sys.executable, str(seat.tmp / "raw_exec.py"), "/bin/sh", "|" + str(fake / "python3"),
                      str(seat.server)])
    # control: this IS the attack shape, so the old blind parse would have passed it
    _, raw, err = mod._procargs_call(pid, mod._argmax_call()[1])
    assert err == 0
    assert struct.unpack("i", raw[:4])[0] == 2
    assert _blind_nul_skip(raw)[:2] == [str(fake / "python3").encode(), str(seat.server).encode()]
    # the claim: it is neither read nor matched, by the reader or by the helper run on the real table
    assert mod.read_argv(pid) is None
    wrapper_pid = seat.claude.p.pid
    assert mod.identity(pid, wrapper_pid, str(seat.server.parent), matcher) is None
    r = seat.run("check")
    _refused(seat, r, pid)
    assert "0 processes match" in r["stderr"], r
    assert engram_pidfile.procargs2_argv(raw) is None  # and the shared rule says why: an empty argv[0]


@only_darwin
def test_a_real_enumeration_meets_eperm_and_skips_it(mod, matcher):
    n, _, err = _darwin_pidinfo(1)
    if n == BSDINFO.size:
        pytest.skip("this account can read pid 1; there is no EPERM to meet")
    assert (n, err) == (0, errno.EPERM)
    with pytest.raises(mod.Refused):
        mod._stat(1, matcher)  # the per-pid reader reports it
    assert mod.identity(1, os.getppid(), PLUGIN_ROOT, matcher) is None  # the enumeration skips it
    pids = mod._list_pids_darwin()
    assert 1 in pids and os.getpid() in pids


@only_darwin
def test_a_real_zombie_reads_as_gone_and_is_never_a_match(seat, mod, matcher):
    """The pinned shape: a child that has exited and has not been reaped (its parent, the wrapper, has not
    polled). proc_pidinfo answers ESRCH for it, the same as for a reaped process."""
    pid = seat.spawn(env={"FAKE_EXIT_AFTER": "0.2"})
    deadline = time.monotonic() + 10
    out = ""
    while time.monotonic() < deadline:
        out = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
        if out.strip().startswith("Z"):
            break
        time.sleep(0.05)
    assert out.strip().startswith("Z"), f"the child never became a zombie: {out!r}"
    assert mod._stat(pid, matcher) is None
    r = seat.run("check")
    _refused(seat, r)
    assert "0 processes match" in r["stderr"], r
    r = seat.run("confirm", "--stopped-pid", "999999999", "--after-tick", "0", wait="0.3")
    assert r["code"] == 1 and "new_pid=" not in r["stdout"], r


@only_darwin
def test_eperm_at_the_prestop_reread_sends_no_signal(seat):
    pid = seat.spawn()
    r = seat.run("stop", env={"FAKE_STAT": "eperm-recheck"})
    assert r["code"] == 2, r
    assert "stopped_pid=" not in r["stdout"]
    assert seat.signals() == ""
    assert seat.alive(pid)
    assert seat.last()["outcome"] == "error"


@only_darwin
def test_a_run_that_meets_other_accounts_processes_still_finds_its_one_server(seat):
    """Every real darwin run walks the whole table, EPERM and all; this one says so in its own name."""
    pid = seat.spawn()
    r = seat.run("check")
    assert r["code"] == 0, r
    assert seat.alive(pid)
