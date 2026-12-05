"""#4967 seat-side half: the Stop hook that blocks a turn when the
monitor-supervisor this session armed is down.

Every cell runs the real hook as a subprocess against a transcript fixture and
a STUBBED `monitor-supervisor.py` (pointed at through an env var). The real
supervisor is never run. The stub logs each invocation, so "the check did not
run" is asserted from the log, not inferred from silence.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / "src" / "engram" / "hooks" / "claude" / "engram-supervisor-liveness-stop.py"

SUP_CMD = 'UMWELT_BELL_QUIET_ARM=1 python3 "/x/tools/monitor-supervisor.py" --purpose collab-loop'
SUP_CHECK_CMD = 'python3 "/x/tools/monitor-supervisor.py" --check'

STUB = """\
import os, sys, time
with open(os.environ["STUB_LOG"], "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
time.sleep(float(os.environ.get("STUB_SLEEP", "0")))
sys.stdout.write(os.environ.get("STUB_OUT", ""))
sys.exit(int(os.environ.get("STUB_EXIT", "0")))
"""

FAIL_OUT = (
    "supervisor: FAIL pid=? pidfile missing\n"
    "updates:    FAIL pid=? status stale\n"
    "mention:    FAIL pid=? status stale\n"
    "bell:       FAIL pid=? status stale\n"
    "CHECK FAIL 4/4 failed\n"
)


def _use(tid, name, inp):
    return {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": tid, "name": name, "input": inp}]}}


def _res(tid, text):
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tid, "content": text}]}}


def _arm(tid, task, cmd=SUP_CMD):
    return [_use(tid, "Monitor", {"command": cmd, "description": "sup", "timeout_ms": 1800000}),
            _res(tid, f"Monitor started (task {task}, expires in 30m unless the source ends first).")]


def _stop(tid, task):
    return [_use(tid, "TaskStop", {"task_id": task}), _res(tid, "stopped")]


class Env:
    def __init__(self, tmp_path):
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.stub = tmp_path / "stub-supervisor.py"
        self.stub.write_text(STUB)
        self.log = tmp_path / "stub.log"
        self.transcript = tmp_path / "t.jsonl"
        self.transcript.write_text("")
        self.out = ""
        self.exit = 0
        self.sleep = "0"
        self.extra_env = {}

    def append(self, records):
        with self.transcript.open("a") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")

    def runs(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def stop(self, **payload_extra):
        payload = {"session_id": "sess-1", "transcript_path": str(self.transcript)}
        payload.update(payload_extra)
        env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_PLUGIN_ROOT",)}
        env.update({
            "ENGRAM_HOME": str(self.home),
            "ENGRAM_MONITOR_SUPERVISOR_SCRIPT": str(self.stub),
            "STUB_LOG": str(self.log),
            "STUB_OUT": self.out,
            "STUB_EXIT": str(self.exit),
            "STUB_SLEEP": self.sleep,
        })
        env.update(self.extra_env)
        cp = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload),
                            capture_output=True, text=True, env=env, timeout=30)
        assert cp.returncode == 0, cp.stderr
        return cp

    def blocked(self, cp):
        if not cp.stdout.strip():
            return None
        d = json.loads(cp.stdout)
        assert d["decision"] == "block"
        return d["reason"]


@pytest.fixture(autouse=True)
def _restore_process_state(isolate_hook_loads):
    """#2565 / #4029: cells that load the hook or engram_core in process must leave
    `sys.path` and `sys.modules` as they found them (the repo's hook-load window)."""
    yield


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def armed(env, tid="tu1", task="tk1", cmd=SUP_CMD):
    """Append an arm and run the ARMING turn's Stop, which must not run the check (round 3)."""
    before = len(env.runs())
    env.append(_arm(tid, task, cmd))
    cp = env.stop()
    assert cp.stdout.strip() == "" and len(env.runs()) == before


def test_a_armed_check_passes_no_block(env):
    armed(env)
    env.out, env.exit = "CHECK PASS 0/4 failed\n", 0
    cp = env.stop()
    assert env.blocked(cp) is None and cp.stdout.strip() == ""
    assert env.runs() == ["--check"]


def test_b_armed_check_fails_blocks_with_line_and_rearm_step(env):
    armed(env)
    env.out, env.exit = FAIL_OUT, 1
    reason = env.blocked(env.stop())
    assert reason is not None
    assert "not running" in reason
    assert "CHECK FAIL 4/4 failed" in reason
    assert "UMWELT_BELL_QUIET_ARM=1" in reason
    assert "--check" in reason and "CHECK PASS" in reason
    assert "could not verify" not in reason


def test_b2_quoted_lines_are_bounded(env):
    armed(env)
    env.out, env.exit = ("x FAIL " + "y" * 5000 + "\n") * 10, 1
    reason = env.blocked(env.stop())
    assert reason is not None and len(reason) < 3000


def test_b3_a_stopped_item_line_is_quoted_in_the_detail(env):
    """A terminal child stop renders `STOPPED ...`, which carries no `FAIL`; the
    quoted detail must still name it alongside the ordinary FAIL lines.
    Mutation: quote only lines containing FAIL -> the STOPPED line is dropped
    and only `CHECK FAIL 2/4 failed` is quoted -> red."""
    armed(env)
    env.out = ("bell:       STOPPED terminal exit 2\n"
               "updates:    FAIL pid=123 not alive\n"
               "CHECK FAIL 2/4 failed\n")
    env.exit = 1
    reason = env.blocked(env.stop())
    assert reason is not None
    assert "STOPPED terminal exit 2" in reason
    assert "updates:    FAIL pid=123 not alive" in reason
    assert "CHECK FAIL 2/4 failed" in reason


def test_b4_a_stopped_terminal_child_names_a_live_supervisor_and_no_rearm(env):
    """A bell that stopped on its terminal auth exit leaves the supervisor RUNNING:
    it just answered `--check`. The reason must say so, name the stopped child, and
    must NOT claim the supervisor is dead or prescribe the unconditional re-arm -- a
    re-arm before the cause is fixed repeats the same login failure one layer up. It
    must never prescribe re-enrollment from this path.

    Mutation: return the generic fail sentence for a STOPPED detail -> "is not
    running" and the re-arm sentence reappear -> red."""
    armed(env)
    env.out = ("bell:       STOPPED terminal exit 2\n"
               "CHECK FAIL 1/4 failed\n")
    env.exit = 1
    reason = env.blocked(env.stop())
    assert reason is not None
    assert "stopped" in reason.lower() and "terminal" in reason
    assert "is running" in reason
    assert "Re-arm the same Monitor command now" not in reason
    assert "is not running" not in reason
    assert "re-enroll" not in reason and "bind_client_agent" not in reason


def test_b5_a_generic_fail_keeps_the_rearm_sentence(env):
    """Control for b4: a generic dead child (no STOPPED item line) still gets
    today's reason, including the unconditional re-arm sentence."""
    armed(env)
    env.out = ("bell:       FAIL pid=123 not alive\n"
               "CHECK FAIL 1/4 failed\n")
    env.exit = 1
    reason = env.blocked(env.stop())
    assert reason is not None
    assert "is not running" in reason
    assert "Re-arm the same Monitor command now" in reason


def test_c_taskstop_of_the_arm_means_no_check(env):
    env.append(_arm("tu1", "tk1") + _stop("tu2", "tk1"))
    env.out, env.exit = FAIL_OUT, 1
    cp = env.stop()
    assert cp.stdout.strip() == ""
    assert env.runs() == []


def test_c2_taskstop_in_a_later_delta_is_remembered(env):
    armed(env)
    env.out, env.exit = "CHECK PASS\n", 0
    env.stop()
    assert env.runs() == ["--check"]
    env.append(_stop("tu2", "tk1"))
    env.exit = 1
    assert env.stop().stdout.strip() == ""
    assert env.runs() == ["--check"]  # unchanged: no second check


def test_d_no_arm_no_check(env):
    env.append([_use("tu1", "Bash", {"command": "ls"}), _res("tu1", "ok")])
    env.exit = 1
    assert env.stop().stdout.strip() == ""
    assert env.runs() == []


def test_e_repeated_fails_stay_silent_then_new_arm_blocks_again(env):
    armed(env)
    env.out, env.exit = FAIL_OUT, 1
    assert env.blocked(env.stop()) is not None
    assert env.blocked(env.stop()) is None  # FAIL after FAIL: silent (checks still run)
    assert env.blocked(env.stop()) is None
    assert len(env.runs()) == 3
    armed(env, "tu9", "tk9")  # a new arm resets last_check; its arming turn does not check
    assert env.blocked(env.stop()) is not None
    assert len(env.runs()) == 4


def test_s_fail_fail_pass_fail_blocks_on_each_transition(env):
    armed(env)
    env.out, env.exit = FAIL_OUT, 1
    assert env.blocked(env.stop()) is not None   # first failure
    assert env.blocked(env.stop()) is None       # FAIL after FAIL
    env.out, env.exit = "CHECK PASS\n", 0
    assert env.blocked(env.stop()) is None       # PASS clears
    env.out, env.exit = FAIL_OUT, 1
    assert env.blocked(env.stop()) is not None   # pass -> fail blocks again
    assert env.blocked(env.stop()) is None


def test_s2_unverified_counts_as_a_failure_for_the_rule(env):
    armed(env)
    env.stub.unlink()
    assert env.blocked(env.stop()) is not None   # unverified: block
    assert env.blocked(env.stop()) is None       # unverified again: silent
    env.stub.write_text(STUB)
    env.out, env.exit = FAIL_OUT, 1
    assert env.blocked(env.stop()) is not None   # unverified -> fail: a different kind, blocks (round 4)


def test_y_unverified_then_fail_blocks_fail_then_unverified_blocks(env):
    armed(env)
    env.stub.unlink()
    assert env.blocked(env.stop()) is not None   # unverified
    env.stub.write_text(STUB)
    env.out, env.exit = FAIL_OUT, 1
    reason = env.blocked(env.stop())
    assert reason is not None and "not running" in reason   # unverified -> fail
    assert env.blocked(env.stop()) is None       # fail -> fail
    env.stub.unlink()
    reason = env.blocked(env.stop())
    assert reason is not None and "could not verify" in reason   # fail -> unverified
    assert env.blocked(env.stop()) is None       # unverified -> unverified


def test_z_armed_paths_are_expanded(env, tmp_path):
    home = tmp_path / "fakehome"
    home.mkdir()
    env.extra_env = {"HOME": str(home)}
    cmd = 'python3 /x/tools/monitor-supervisor.py --pidfile $HOME/x.pid --status-file ~/y.json'
    armed(env, cmd=cmd)
    env.stop()
    assert env.runs() == ["--check --pidfile %s/x.pid --status-file %s/y.json" % (home, home)]


def test_z2_a_stopped_arm_stops_writing_but_a_rearm_is_found(env):
    armed(env)
    env.append(_stop("tu2", "tk1"))
    env.stop()  # records the stop (a write)
    state = env.home / ".supervisor-liveness-sess-1.json"
    before = (state.read_bytes(), state.stat().st_mtime_ns)
    for i in range(2):
        time.sleep(0.01)
        env.append([_use("tb%d" % i, "Bash", {"command": "ls"}), _res("tb%d" % i, "ok")])
        env.stop()
        assert (state.read_bytes(), state.stat().st_mtime_ns) == before
    assert env.runs() == []
    env.append(_arm("tu9", "tk9"))
    assert env.stop().stdout.strip() == "" and env.runs() == []   # re-arm seen, not checked yet
    env.out, env.exit = FAIL_OUT, 1
    assert env.blocked(env.stop()) is not None
    assert env.runs() == ["--check"]


def test_t_arm_in_this_delta_is_not_checked_until_the_next_run(env):
    env.append(_arm("tu1", "tk1"))
    env.out, env.exit = FAIL_OUT, 1
    cp = env.stop()
    assert cp.stdout.strip() == "" and env.runs() == []
    assert env.blocked(env.stop()) is not None
    assert env.runs() == ["--check"]


def test_u_the_check_gets_the_armed_pidfile_and_status_file(env):
    cmd = 'UMWELT_BELL_QUIET_ARM=1 python3 "/x/tools/monitor-supervisor.py" --pidfile /x/p --status-file=/x/s'
    armed(env, cmd=cmd)
    env.stop()
    assert env.runs() == ["--check --pidfile /x/p --status-file /x/s"]


def test_u2_equals_form_pidfile_and_quoted_path(env):
    cmd = "python3 /x/tools/monitor-supervisor.py --pidfile='/x/with space/p'"
    armed(env, cmd=cmd)
    env.stop()
    assert env.runs() == ["--check --pidfile /x/with space/p"]


def test_u3_default_arm_passes_no_extra_flags(env):
    armed(env)
    env.stop()
    assert env.runs() == ["--check"]


def test_v_a_session_with_no_arm_writes_no_state_file(env):
    env.append([_use("tu1", "Bash", {"command": "ls"}), _res("tu1", "ok")])
    env.stop()
    env.stop()
    assert list(env.home.glob(".supervisor-liveness-*")) == []
    armed(env)
    assert (env.home / ".supervisor-liveness-sess-1.json").is_file()


def test_w_old_state_files_are_pruned_on_a_writing_run(env):
    old = env.home / ".supervisor-liveness-old.json"
    recent = env.home / ".supervisor-liveness-recent.json"
    other = env.home / "unrelated.json"
    for f in (old, recent, other):
        f.write_text("{}")
    now = time.time()
    os.utime(old, (now - 8 * 86400, now - 8 * 86400))
    os.utime(other, (now - 8 * 86400, now - 8 * 86400))
    os.utime(recent, (now - 86400, now - 86400))
    # A non-writing run (no arm) prunes nothing.
    env.append([_use("tu0", "Bash", {"command": "ls"})])
    env.stop()
    assert old.exists()
    armed(env)
    assert not old.exists()
    assert recent.exists() and other.exists()
    assert (env.home / ".supervisor-liveness-sess-1.json").exists()


def test_w2_the_current_sessions_old_state_is_never_pruned(env):
    armed(env)
    cur = env.home / ".supervisor-liveness-sess-1.json"
    os.utime(cur, (time.time() - 30 * 86400,) * 2)
    env.append([_use("tu5", "Bash", {"command": "ls"})])
    env.stop()
    assert cur.exists()


def test_x_the_state_file_name_is_in_the_canonical_ignore_list():
    import fnmatch
    sys.path.insert(0, str(REPO / "src" / "engram"))
    try:
        import engram_core
    finally:
        sys.path.remove(str(REPO / "src" / "engram"))
    name = ".supervisor-liveness-sess-1.json"
    assert any(fnmatch.fnmatch(name, p) for p in engram_core.ENGRAM_GITIGNORE_PATTERNS)


def test_f_check_invocations_are_not_arms(env):
    env.append([
        _use("tu1", "Monitor", {"command": SUP_CHECK_CMD}), _res("tu1", "Monitor started (task tkc, expires)"),
        _use("tu2", "Bash", {"command": SUP_CHECK_CMD}), _res("tu2", "CHECK FAIL"),
        _use("tu3", "Bash", {"command": SUP_CMD}), _res("tu3", "Monitor started (task tkb, expires)"),
    ])
    env.exit = 1
    assert env.stop().stdout.strip() == ""
    assert env.stop().stdout.strip() == ""
    assert env.runs() == []


@pytest.mark.parametrize("mode", ["timeout", "missing"])
def test_g_check_cannot_run_blocks_could_not_verify(env, mode):
    armed(env)
    if mode == "timeout":
        env.sleep = "30"
    else:
        env.stub.unlink()
    reason = env.blocked(env.stop())
    assert reason is not None and "could not verify" in reason
    assert "UMWELT_BELL_QUIET_ARM=1" in reason


def test_h_second_stop_reads_only_new_bytes(env):
    armed(env)
    size = env.transcript.stat().st_size
    # Destroy the already-scanned region (same length). A re-scan would find no arm.
    env.transcript.write_bytes(b"#" * size)
    env.append([_use("tu2", "Bash", {"command": "ls"}), _res("tu2", "ok")])
    env.exit, env.out = 1, FAIL_OUT
    reason = env.blocked(env.stop())
    assert reason is not None  # the arm was remembered from state
    assert len(env.runs()) == 1


def test_i_stop_hook_active_is_silent(env):
    env.append(_arm("tu1", "tk1"))
    env.exit = 1
    assert env.stop(stop_hook_active=True).stdout.strip() == ""
    assert env.runs() == []


def test_i2_stop_hook_active_runs_no_check_even_for_a_held_failing_arm(env):
    """Cell i passes even without the early return (its arm is new in the delta, so no check runs anyway).
    Here the arm is already held in state and the check would FAIL: only stop_hook_active keeps it quiet."""
    armed(env)
    env.out, env.exit = FAIL_OUT, 1
    assert env.stop(stop_hook_active=True).stdout.strip() == ""
    assert env.runs() == []
    assert env.blocked(env.stop()) is not None  # control: the same state does block without the flag
    assert len(env.runs()) == 1


@pytest.mark.skipif(os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="needs POSIX permissions and a non-root user")
def test_i3_a_failed_state_save_means_no_block(env):
    """The docstring's promise: state is saved BEFORE the block is printed, so a failed save is no block
    (not a block repeated every turn). The home directory is made read-only after arming, so the state
    loads but the save (a temp file in that directory) fails."""
    armed(env)
    env.out, env.exit = FAIL_OUT, 1
    env.home.chmod(0o500)
    try:
        cp = env.stop()
        assert cp.stdout.strip() == "", cp.stdout
        assert len(env.runs()) == 1  # the check did run and fail: only the save stopped the block
        assert "not blocking" in cp.stderr
    finally:
        env.home.chmod(0o700)
    assert env.blocked(env.stop()) is not None  # control: with a writable home the same state blocks


def test_j_taskstop_of_a_different_task_does_not_stop_the_arm(env):
    env.append(_arm("tu1", "tk1") + _stop("tu2", "other"))
    env.stop()  # arming turn
    env.out, env.exit = FAIL_OUT, 1
    assert env.blocked(env.stop()) is not None
    assert len(env.runs()) == 1


def test_k_result_in_a_later_delta_still_gets_its_task_id(env):
    """The tool_use can land in one delta and its result in the next."""
    env.append(_arm("tu1", "tk1")[:1])
    env.out, env.exit = FAIL_OUT, 1
    env.stop()  # arming turn: no check
    env.append(_arm("tu1", "tk1")[1:] + _stop("tu2", "tk1"))
    assert env.stop().stdout.strip() == ""
    assert env.runs() == []  # the task id arrived late, so the TaskStop still matched


def test_l_bad_payload_never_blocks(env):
    env.append(_arm("tu1", "tk1"))
    cp = subprocess.run([sys.executable, str(HOOK)], input="{not json", capture_output=True, text=True,
                        env={**os.environ, "ENGRAM_HOME": str(env.home)}, timeout=30)
    assert cp.returncode == 0 and cp.stdout.strip() == ""


def test_m_unexpected_exception_is_fail_safe(env):
    env.append(_arm("tu1", "tk1"))
    # A state path that is a directory makes the state read/write fail; the hook must not crash.
    (env.home / ".supervisor-liveness-sess-1.json").mkdir()
    env.exit = 1
    cp = env.stop()
    assert cp.returncode == 0 and cp.stdout.strip() == ""


# --- bounded scans (first run / oversized delta) -----------------------------------------------
# In-process: the module constant and read_delta are patched, so these load the hook as a module.

import importlib.util  # noqa: E402


def _load_hook():
    spec = importlib.util.spec_from_file_location("sup_liveness_hook_4967", HOOK)
    mod = importlib.util.module_from_spec(spec)
    saved = list(sys.path)  # the hook inserts its own dir into sys.path; do not leak it
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path[:] = saved
    return mod


def _filler(n, pad=200):
    return [_use("f%d" % i, "Bash", {"command": "echo " + "x" * pad}) for i in range(n)]


def _write(path, records):
    with open(path, "ab") as f:
        for r in records:
            f.write((json.dumps(r) + "\n").encode())


class Scan:
    def __init__(self, tmp_path, monkeypatch, name="big.jsonl", limit=4096):
        self.mod = _load_hook()
        monkeypatch.setattr(self.mod, "FIRST_SCAN_BYTES", limit, raising=False)
        self.limit = limit
        self.path = str(tmp_path / name)
        open(self.path, "wb").close()
        self.state = self.mod._fresh_state()
        self.requested = []
        real = self.mod.read_delta

        def spy(p, start, end):
            self.requested.append(end - start)
            return real(p, start, end)

        monkeypatch.setattr(self.mod, "read_delta", spy)

    def run(self):
        self.mod._apply_records(self.state, self.mod._read_new_records(self.state, self.path))


def test_k_first_run_on_big_transcript_is_bounded_and_finds_a_late_arm(tmp_path, monkeypatch):
    sc = Scan(tmp_path, monkeypatch)
    _write(sc.path, _filler(100) + _arm("tuA", "tkA"))
    assert os.path.getsize(sc.path) > 3 * sc.limit
    sc.run()
    assert sc.requested and max(sc.requested) <= sc.limit
    assert sc.state["arm"] == {"tool_use_id": "tuA", "task_id": "tkA", "args": []}
    assert sc.state["byte_offset"] == os.path.getsize(sc.path)


def test_l_arm_before_the_tail_is_not_seen_but_a_later_arm_is(tmp_path, monkeypatch):
    sc = Scan(tmp_path, monkeypatch)
    _write(sc.path, _arm("tuOld", "tkOld") + _filler(100))
    sc.run()
    assert sc.requested and max(sc.requested) <= sc.limit
    assert sc.state["arm"] is None  # documented trade: no check until the next arm
    _write(sc.path, _arm("tuNew", "tkNew"))
    sc.run()
    assert sc.state["arm"] == {"tool_use_id": "tuNew", "task_id": "tkNew", "args": []}


def test_m_partial_record_at_the_scan_start_is_skipped(tmp_path, monkeypatch):
    sc = Scan(tmp_path, monkeypatch)
    # A long line whose tail is itself valid JSON text (an embedded arm). The cut lands inside
    # it, and the partial must be skipped, not parsed into a false arm.
    fake_arm = json.dumps(_arm("tuFake", "tkFake")[0])
    long_line = json.dumps({"type": "assistant", "pad": "y" * 3000, "x": fake_arm})
    _write(sc.path, _filler(30))
    with open(sc.path, "ab") as f:
        f.write((long_line + "\n").encode())
    sc.run()  # must not raise
    assert sc.state["arm"] is None
    # No newline anywhere in the tail (one giant record): skipped, not mis-parsed.
    sc2 = Scan(tmp_path, monkeypatch, name="one-line.jsonl")
    with open(sc2.path, "wb") as f:
        f.write(json.dumps({"pad": "z" * (3 * sc2.limit)}).encode() + b"\n")
    sc2.run()
    assert sc2.state["arm"] is None
    assert sc2.state["byte_offset"] == os.path.getsize(sc2.path)


def test_n_oversized_later_delta_is_bounded_and_keeps_the_held_arm(tmp_path, monkeypatch):
    sc = Scan(tmp_path, monkeypatch)
    _write(sc.path, _arm("tuA", "tkA"))
    sc.run()
    assert sc.state["arm"]["task_id"] == "tkA"
    sc.requested.clear()
    _write(sc.path, _filler(100))  # delta far above the limit
    sc.run()
    assert sc.requested and max(sc.requested) <= sc.limit
    assert sc.state["arm"] == {"tool_use_id": "tuA", "task_id": "tkA", "args": []}
    assert sc.state["byte_offset"] == os.path.getsize(sc.path)


# --- sentinel: must stay LAST in the file; runs after every cell above ---------------------------


def test_zz_sentinel_no_cell_left_src_engram_ahead_of_the_repo_root():
    """Mirrors the #2565 guard: after the other cells ran in this process, `import tools`
    must still resolve to the repo-root package (conftest keeps src/engram on sys.path,
    behind the repo root, by design; it is the ORDER that must hold)."""
    import importlib.util
    mod = sys.modules.get("tools")
    if mod is not None and getattr(mod, "__file__", None):
        actual = os.path.dirname(os.path.abspath(mod.__file__))
    else:
        actual = os.path.dirname(os.path.abspath(importlib.util.find_spec("tools").origin))
    assert actual == str(REPO / "tools")
