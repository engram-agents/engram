"""Contract tests for slice 1 of the #2652 owner write-path stress test (job B): the `--stress` mode of
tools/engramd_batch_a_acceptance.py and the window-open marker of tools/engramd_stage_profile.py.

Written BEFORE the implementation (contract-first, docs/internal/CONTRACT-FIRST-TESTS.md). The contracts
(design: engram#2652, Borges v1 and Zephyr's A1-A6):

  C-a   `--stress` refuses (exit 2, a named reason) wherever the existing C1 refuses, before anything runs.
  C-b   a kill scenario whose window-open marker never appeared is BLIND, never PASS.
  C-c   the verdicts are exactly PASS / red / BLIND / NOT A PASS; below the liveness floor is NOT A PASS,
        never red or PASS; an m1 that stays green on S2 is BLIND.
  C-c2  a campaign with a forced replay and zero O6 comparisons is BLIND.
  C-d   a hook-style client's outcome is written from OUTSIDE the hook: start stamp, then an outcome line
        after the reap. A start stamp with no outcome line is `killed`, never "found nothing".
  C-e   an op with no effect rule fails the run before it starts, naming it; the table is generated from
        the owner's WRITE_METHODS.
  C-f   the ack log is written AND fsynced before the client acts on the reply; a client killed between
        the reply and the write leaves a shortfall that is reported as `lost`.
  C-g   m1 is today's code, not a hand edit: the harness asserts the text it claims to run is present
        (for m1: the in-memory use_reward dedupe), and a mutant that did not apply is refused.

Every test docstring names the plausible-wrong implementation it must turn red under. The mutations that
were actually run are listed in the PR body.

The integration cells drive a REAL owner (a scratch store built by the A6 tool's own builder); nothing here
touches a live ENGRAM home.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL_PATH = Path(os.environ.get("BATCH_A_ACCEPTANCE_PATH") or REPO_ROOT / "tools" / "engramd_batch_a_acceptance.py")
PROFILE_PATH = REPO_ROOT / "tools" / "engramd_stage_profile.py"
A6_PATH = REPO_ROOT / "tools" / "engramd_a6_latency.py"
SRC_TREE = REPO_ROOT / "src" / "engram"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def script():
    return _load(TOOL_PATH, "engramd_batch_a_acceptance_stress")


@pytest.fixture
def profile():
    return _load(PROFILE_PATH, "engramd_stage_profile_stress")


def _short_dir(prefix="st-") -> Path:
    """A SHORT scratch directory: the AF_UNIX path limit is 103 bytes on macOS, and pytest's tmp_path is longer."""
    return Path(tempfile.mkdtemp(prefix=prefix))


# --------------------------------------------------------------------------------------------------
# the window-open marker (stage_profile --inject-fn)
# --------------------------------------------------------------------------------------------------

class _Target:
    calls = 0

    @staticmethod
    def work(x):
        _Target.calls += 1
        return x + 1


def test_marker_is_written_and_fsynced_before_the_injected_delay_sleeps(profile, tmp_path, monkeypatch):
    """The marker line is on disk, and fsynced, at the moment the injected sleep begins. Red under an
    implementation that writes the marker AFTER the sleep (the harness would then kill before it can see the
    window) or that skips the fsync."""
    marker = tmp_path / "windows.jsonl"
    seen = {}
    fsyncs = []
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (fsyncs.append(fd), real_fsync(fd))[1])

    def fake_sleep(s):
        seen["text"] = marker.read_text() if marker.exists() else None
        seen["fsyncs_before_sleep"] = len(fsyncs)
    monkeypatch.setattr(profile.time, "sleep", fake_sleep)

    mod = type(sys)("fake_mod")
    mod.fn = lambda x: x * 2
    profile._inject_into_function({"fake_mod": mod}, "fake_mod:fn", 0.5, marker=marker)
    assert mod.fn(21) == 42
    assert seen["text"], "the marker was not on disk when the sleep began"
    row = json.loads(seen["text"].splitlines()[0])
    assert row["target"] == "fake_mod:fn" and row["n"] == 1 and isinstance(row["pid"], int)
    assert seen["fsyncs_before_sleep"] >= 1, "the marker must be fsynced before the delay sleeps"


def test_the_marker_is_written_after_the_real_call_has_run(profile, tmp_path, monkeypatch):
    """S2 (suggestion). The window is open only once the real call has done its work (a commit, a read-back): the
    marker must show that side effect already happened. Red under a marker written BEFORE `real(...)` returns (a
    kill on it would land before the thing the scenario names)."""
    marker = tmp_path / "windows.jsonl"
    effects = []
    seen = {}
    real_write = profile._write_window_marker

    def spy(path, target, n):
        seen["effects_at_marker"] = list(effects)
        real_write(path, target, n)
    monkeypatch.setattr(profile, "_write_window_marker", spy)
    monkeypatch.setattr(profile.time, "sleep", lambda s: None)
    mod = type(sys)("fake_mod")
    mod.fn = lambda: effects.append("committed")
    profile._inject_into_function({"fake_mod": mod}, "fake_mod:fn", 0.1, marker=marker)
    mod.fn()
    assert seen["effects_at_marker"] == ["committed"]


def test_marker_counts_calls_per_target_and_appends(profile, tmp_path, monkeypatch):
    """Each call of the injected function adds one line, numbered 1, 2, ... per target (the harness tells a
    pre-commit call from a post-commit one by the ordinal). Red under a marker that overwrites the file or
    always writes n=1."""
    marker = tmp_path / "windows.jsonl"
    monkeypatch.setattr(profile.time, "sleep", lambda s: None)
    mod = type(sys)("fake_mod")
    mod.a = lambda: 1
    mod.b = lambda: 2
    profile._inject_into_function({"fake_mod": mod}, "fake_mod:a", 0.1, marker=marker)
    profile._inject_into_function({"fake_mod": mod}, "fake_mod:b", 0.1, marker=marker)
    mod.a(); mod.a(); mod.b()
    rows = [json.loads(ln) for ln in marker.read_text().splitlines()]
    assert [(r["target"], r["n"]) for r in rows] == [("fake_mod:a", 1), ("fake_mod:a", 2), ("fake_mod:b", 1)]


def test_without_a_marker_the_injection_behaves_as_before(profile, tmp_path, monkeypatch):
    """No marker path given: no file, no extra fsync, the delay still happens after the call. Red under a
    change that makes the marker mandatory (every existing --inject-fn user would break)."""
    slept = []
    monkeypatch.setattr(profile.time, "sleep", lambda s: slept.append(s))
    mod = type(sys)("fake_mod")
    mod.fn = lambda: 7
    profile._inject_into_function({"fake_mod": mod}, "fake_mod:fn", 0.25)
    assert mod.fn() == 7 and slept == [0.25]


# --------------------------------------------------------------------------------------------------
# C-f: the ack log
# --------------------------------------------------------------------------------------------------

class _Ok:  # stands in for engramd_client.Ok (the classifier reads the class NAME and the attributes)
    def __init__(self, result, request_id=None):
        self.result, self.request_id = result, request_id


class _Unavailable:
    def __init__(self, reason, request_id=None):
        self.reason, self.request_id = reason, request_id


class _Rejected:
    def __init__(self, reason, commit=None, request_id=None):
        self.reason, self.commit, self.request_id = reason, commit, request_id


for _cls, _name in ((_Ok, "Ok"), (_Unavailable, "Unavailable"), (_Rejected, "Rejected")):
    _cls.__name__ = _name


def test_reply_classes_are_the_six_named_ones(script):
    """The ack log's reply classes are exactly ok / replayed / rejected / unavailable / indeterminate / timeout."""
    assert script.REPLY_CLASSES == ("ok", "replayed", "rejected", "unavailable", "indeterminate", "timeout")


@pytest.mark.parametrize("method,result,retry,expected", [
    ("use_reward", _Ok({"duplicate": False, "updated": ["n"]}), False, "ok"),
    ("use_reward", _Ok({"duplicate": True, "updated": ["n"]}), True, "replayed"),
    ("advance_moment_cursor", _Ok({"applied": True, "cursor": 1, "reason": None}), False, "ok"),
    # the stale answer to a RETRY of the same from_cursor is the CAS replay (the owner returns status ok,
    # applied False, reason stale, cursor from+1): a typed answer, not a refusal
    ("advance_moment_cursor", _Ok({"applied": False, "cursor": 1, "reason": "stale"}), True, "replayed"),
    # the same stale answer to a FIRST attempt is not a replay: still an ok answer, never `rejected`
    ("advance_moment_cursor", _Ok({"applied": False, "cursor": 1, "reason": "stale"}), False, "ok"),
    ("use_reward", _Rejected("write_denied"), False, "rejected"),
    ("use_reward", _Rejected("readback_mismatch", commit="committed_unverified"), False, "indeterminate"),
    ("use_reward", _Unavailable("down"), False, "unavailable"),
    ("use_reward", _Unavailable("busy"), False, "unavailable"),
    ("use_reward", _Unavailable("protocol"), False, "indeterminate"),
    ("use_reward", _Unavailable("timeout"), False, "timeout"),
])
def test_classify_reply(script, method, result, retry, expected):
    """Each engramd_client result lands in exactly one class. Red under a classifier that calls every
    Unavailable `unavailable` (a mid-flight owner death is INDETERMINATE: the write may have committed), that
    treats `applied: False` as `rejected`, or that never produces `replayed`."""
    cls, fields = script.classify_reply(method, result, retry=retry)
    assert cls == expected
    assert cls in script.REPLY_CLASSES and isinstance(fields, dict)


def test_the_ack_line_is_on_disk_and_fsynced_before_the_client_acts_on_the_reply(script, tmp_path, monkeypatch):
    """C-f. By the time `act` (the client's use of the reply) runs, the line is in the file and fsync has been
    called. Red under a wrapper that hands the reply to the client first and logs afterwards."""
    log = script.AckLog(tmp_path / "c0.jsonl")
    fsyncs = []
    real = os.fsync
    monkeypatch.setattr(script, "_ack_fsync", lambda fd: (fsyncs.append(fd), real(fd))[1])
    state = {}

    def act(reply):
        state["lines"] = (tmp_path / "c0.jsonl").read_text().splitlines()
        state["fsyncs"] = len(fsyncs)

    reply, entry = script.call_with_ack(
        log, client="c0", seq=0, call_id="c0-j0", attempt=1, method="use_reward",
        params={"node_ids": ["n1"]}, request_id="r1", send=lambda: _Ok({"duplicate": False}, "r1"), act=act)
    assert len(state["lines"]) == 1 and json.loads(state["lines"][0])["class"] == "ok"
    assert state["fsyncs"] >= 1


def test_every_call_writes_a_line_failures_included(script, tmp_path):
    """Lines are tagged, never filtered: an Unavailable and a Rejected each write one. Red under a wrapper that
    logs only the good acks."""
    log = script.AckLog(tmp_path / "c1.jsonl")
    for seq, res in enumerate([_Unavailable("down"), _Rejected("write_denied"), _Ok({"duplicate": False})]):
        script.call_with_ack(log, client="c1", seq=seq, call_id=f"c1-j{seq}", attempt=1, method="use_reward",
                             params={}, request_id=f"r{seq}", send=lambda res=res: res)
    lines = [json.loads(ln) for ln in (tmp_path / "c1.jsonl").read_text().splitlines()]
    assert [ln["class"] for ln in lines] == ["unavailable", "rejected", "ok"]
    for key in ("client", "seq", "call_id", "attempt", "method", "request_id", "params_digest", "class",
                "fields", "t_send", "t_reply"):
        assert key in lines[0], key


_KILLED_CLIENT = r'''
import importlib.util, os, signal, sys
spec = importlib.util.spec_from_file_location("acc", sys.argv[1])
acc = importlib.util.module_from_spec(spec); spec.loader.exec_module(acc)
class Ok:
    def __init__(self, r): self.result, self.request_id = r, None
Ok.__name__ = "Ok"
def die_on_second(entry):
    if entry["seq"] == 1:
        os.kill(os.getpid(), signal.SIGKILL)   # between the reply and the ack line
acc._ack_after_reply_hook = die_on_second
log = acc.AckLog(sys.argv[2])
for seq in range(3):
    acc.call_with_ack(log, client="c0", seq=seq, call_id="c0-j%d" % seq, attempt=1, method="use_reward",
                      params={}, request_id="r%d" % seq, send=lambda: Ok({"duplicate": False}))
'''


def test_a_client_killed_between_reply_and_fsync_is_reported_under_lost(script, tmp_path):
    """C-f / A5. The client dies after the reply of call 1 and before its line: the file holds one line, the
    parent launched three calls, so `lost` is 2 (the killed call and the one never launched). Red under a
    `lost` that is computed from the log alone (it would report 0), and under a wrapper that writes the line
    before the reply is in hand (no shortfall to report)."""
    child = tmp_path / "child.py"
    child.write_text(_KILLED_CLIENT)
    path = tmp_path / "c0.jsonl"
    proc = subprocess.run([sys.executable, str(child), str(TOOL_PATH), str(path)], timeout=60)
    assert proc.returncode == -signal.SIGKILL
    assert len(script.read_ack_lines(path)) == 1
    assert script.lost_report({"c0": 3}, {"c0": path}) == {"c0": 2}
    assert script.lost_report({"c0": 1}, {"c0": path}) == {"c0": 0}, "no shortfall when every launched call has its line"


def test_read_ack_lines_skips_a_torn_last_line(script, tmp_path):
    """A client killed mid-write can leave half a line: it is not a line. Red under a reader that raises or
    counts the fragment."""
    p = tmp_path / "c.jsonl"
    p.write_text(json.dumps({"seq": 0}) + "\n" + '{"seq": 1, "cla')
    assert [r["seq"] for r in script.read_ack_lines(p)] == [0]


# --------------------------------------------------------------------------------------------------
# C-d: a hook-style client's outcome comes from OUTSIDE the call
# --------------------------------------------------------------------------------------------------

def test_a_hook_that_exits_zero_with_empty_stdout_is_an_outcome_not_a_kill(script, tmp_path):
    """C-d. Start stamp, then an outcome line with the exit code; empty stdout plus exit 0 is `exited`, and
    must not read as killed. Red under an outcome inferred from the hook's own output."""
    log = tmp_path / "hook.jsonl"
    out = script.run_hook_client([sys.executable, "-c", "pass"], call_id="h0", log_path=log, timeout=30)
    assert out["outcome"] == "exited" and out["exit"] == 0
    lines = [json.loads(ln) for ln in log.read_text().splitlines()]
    assert [ln["kind"] for ln in lines] == ["start", "outcome"]
    assert script.hook_outcomes(log)["h0"]["outcome"] == "exited"


def test_a_hook_killed_by_a_signal_is_reported_with_the_signal(script, tmp_path):
    """The reaped outcome names the signal. Red under an outcome that reports only exit codes."""
    log = tmp_path / "hook.jsonl"
    out = script.run_hook_client([sys.executable, "-c", "import os,signal;os.kill(os.getpid(),signal.SIGKILL)"],
                                 call_id="h1", log_path=log, timeout=30)
    assert out["outcome"] == "signaled" and out["signal"] == signal.SIGKILL
    assert script.hook_outcomes(log)["h1"]["signal"] == signal.SIGKILL


_KILLED_WRAPPER = r'''
import importlib.util, sys
spec = importlib.util.spec_from_file_location("acc", sys.argv[1])
acc = importlib.util.module_from_spec(spec); spec.loader.exec_module(acc)
acc.run_hook_client([sys.executable, "-c", "import time; time.sleep(4)"], call_id="h2", log_path=sys.argv[2], timeout=30)
'''


def test_a_start_stamp_with_no_outcome_line_is_reported_as_killed(script, tmp_path):
    """C-d. The wrapper is SIGKILLed while its hook runs: the file holds a start stamp and no outcome. That is
    `killed`, never "found nothing". Red under an implementation that writes the start stamp together with
    the outcome (no stamp survives) or that reports a missing outcome as an empty result."""
    log = tmp_path / "hook.jsonl"
    child = tmp_path / "wrapper.py"
    child.write_text(_KILLED_WRAPPER)
    proc = subprocess.Popen([sys.executable, str(child), str(TOOL_PATH), str(log)])
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not (log.exists() and log.read_text().strip()):
        time.sleep(0.05)
    proc.kill()
    proc.wait(timeout=10)
    got = script.hook_outcomes(log)
    assert got["h2"]["outcome"] == "killed", got
    assert "found nothing" not in json.dumps(got).lower()


# --------------------------------------------------------------------------------------------------
# C-e: the effect table
# --------------------------------------------------------------------------------------------------

def test_slice_one_has_rules_for_exactly_the_two_methods(script):
    """Slice 1 carries effect rules for use_reward and advance_moment_cursor and nothing else. Red under a
    table that stubs the other five with a pass-everything rule."""
    assert set(script.effect_rules()) == {"use_reward", "advance_moment_cursor"}


# Removed-test: tests/test_engramd_stress_slice1.py::test_the_real_owners_other_five_write_methods_are_the_uncovered_ones — renamed to ..._other_six_...: S-2 PR2 (#2652) adds the owner write op ensure_setup, so the uncovered set is six
def test_the_real_owners_other_six_write_methods_are_the_uncovered_ones(script):
    """The table is checked against the owner's own WRITE_METHODS (read from the tree under test): the six
    other write methods are the uncovered ones (the five before S-2 PR2, plus `ensure_setup`). Red under a
    hand-typed list (it cannot follow the owner)."""
    wm = script.load_write_methods(SRC_TREE, sys.executable)
    assert {"use_reward", "advance_moment_cursor"} <= set(wm)
    assert script.uncovered_write_methods(wm) == sorted(set(wm) - {"use_reward", "advance_moment_cursor"})
    assert "ensure_setup" in script.uncovered_write_methods(wm)
    assert len(script.uncovered_write_methods(wm)) == 6


def test_an_op_without_a_rule_is_refused_naming_it(script):
    """C-e. Asking for an op with no rule is refused and the message names it (and only it). Red under a gate
    that silently drops the op or that names the whole table."""
    wm = frozenset({"use_reward", "advance_moment_cursor", "fill_embeddings", "cascade_unblock_end"})
    with pytest.raises(script.Refused) as exc:
        script.require_effect_rules(["use_reward", "fill_embeddings"], wm)
    assert "fill_embeddings" in str(exc.value) and "cascade_unblock_end" not in str(exc.value)
    script.require_effect_rules(["use_reward", "advance_moment_cursor"], wm)  # both ruled: no raise


def test_an_op_the_owner_does_not_have_is_refused_too(script):
    """A name that is not an owner write method at all is refused, not run as a no-op. Red under a gate that
    checks only the rule table."""
    wm = frozenset({"use_reward", "advance_moment_cursor"})
    with pytest.raises(script.Refused) as exc:
        script.require_effect_rules(["use_reward", "no_such_op"], wm)
    assert "no_such_op" in str(exc.value)


def _fake_live(tmp_path) -> Path:
    home = tmp_path / "seat-home"
    home.mkdir()
    db = sqlite3.connect(str(home / "knowledge.db"))
    db.execute("create table nodes (id text primary key, type text, is_current integer, claim text, metadata text)")
    db.commit()
    db.close()
    return home


def _fake_owner_tree(tmp_path, write_methods) -> Path:
    tree = tmp_path / "tree"
    tree.mkdir(exist_ok=True)
    (tree / "engramd_owner.py").write_text(f"WRITE_METHODS = frozenset({sorted(write_methods)!r})\n")
    return tree


def test_the_refusal_comes_before_anything_runs_and_names_the_ops(script, tmp_path, capsys):
    """C-e end to end on a fake tree whose owner declares a method this build has never heard of: the run is
    refused (exit 2) naming it, no scratch directory is left, nothing is created in the live home. Red under
    a table hand-copied from today's owner (the new method would not be seen)."""
    live = _fake_live(tmp_path)
    tree = _fake_owner_tree(tmp_path, ["use_reward", "advance_moment_cursor", "brand_new_op"])
    base = tmp_path / "scratch"
    base.mkdir()
    before = sorted(p.name for p in live.iterdir())
    rc = script.main(["--stress", "--live-home", str(live), "--tree", str(tree), "--python", sys.executable,
                      "--scratch-base", str(base), "--stress-ops", "use_reward,brand_new_op"])
    err = capsys.readouterr().err
    assert rc == 2 and "brand_new_op" in err and "refus" in err.lower()
    assert "no effect rule: brand_new_op" in err and "not an owner write method" not in err, (
        "the owner's own table lists the op, so it is refused for lacking a RULE, not for being unknown")
    assert list(base.iterdir()) == [] and sorted(p.name for p in live.iterdir()) == before


# --------------------------------------------------------------------------------------------------
# C-a: the live-store refusals, under --stress
# --------------------------------------------------------------------------------------------------

@pytest.fixture
def fake_live(tmp_path):
    return _fake_live(tmp_path)


def _stress_run(script, tmp_path, live, extra=(), report=None, base=None):
    tree = _fake_owner_tree(tmp_path, ["use_reward", "advance_moment_cursor"])
    base = base if base is not None else tmp_path / "scratch"
    base.mkdir(exist_ok=True)
    argv = ["--stress", "--live-home", str(live), "--tree", str(tree), "--python", sys.executable,
            "--scratch-base", str(base)]
    if report is not None:
        argv += ["--report", str(report)]
    return script.main(argv + list(extra))


def _no_scratch(tmp_path):
    return list((tmp_path / "scratch").iterdir()) == []


def test_c1_scratch_base_inside_the_live_home_is_refused_under_stress(script, tmp_path, fake_live, capsys):
    """C-a, the scratch-root case. Red under a --stress path that decides where its scratch lives before the
    C1 pre-flight."""
    before = sorted(p.name for p in fake_live.iterdir())
    rc = _stress_run(script, tmp_path, fake_live, base=fake_live)  # the scratch base IS the live home
    err = capsys.readouterr().err
    assert rc == 2 and "refus" in err.lower() and "live" in err.lower()
    assert sorted(p.name for p in fake_live.iterdir()) == before


def test_c1_a_run_file_naming_the_live_store_is_refused_under_stress(script, tmp_path, fake_live, capsys):
    """C-a, the argv-names-the-live-store case: the one operator-supplied path --stress adds is the run file
    (written before the run), and it is held to the --report rule. Red under a run file written wherever it
    is told."""
    rc = _stress_run(script, tmp_path, fake_live, extra=["--stress-run-file", str(fake_live / "knowledge.db")])
    err = capsys.readouterr().err
    assert rc == 2 and "refus" in err.lower() and "--stress-run-file" in err
    rc = _stress_run(script, tmp_path, fake_live, extra=["--stress-run-file", str(fake_live / "sub" / "run.json")])
    assert rc == 2 and "live home" in capsys.readouterr().err


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_c1_report_naming_the_store_or_a_sibling_is_refused_under_stress(script, tmp_path, fake_live, capsys, suffix):
    """C-a, the --report-is-the-store cases (and the -wal/-shm/-journal siblings). The store is untouched and
    no scratch directory is made. Red under a --stress path that writes its report wherever it is told."""
    import hashlib
    db = fake_live / "knowledge.db"
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    rc = _stress_run(script, tmp_path, fake_live, report=fake_live / ("knowledge.db" + suffix))
    err = capsys.readouterr().err
    assert rc == 2 and "--report" in err and "live" in err.lower()
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    assert _no_scratch(tmp_path)


def test_c1_report_inside_the_live_home_is_refused_under_stress(script, tmp_path, fake_live, capsys):
    """C-a, the inside-the-live-home case. Red under a guard of the store file names only."""
    for target in (fake_live / "report.json", fake_live / "sub" / "dir" / "report.json"):
        rc = _stress_run(script, tmp_path, fake_live, report=target)
        assert rc == 2 and "live home" in capsys.readouterr().err, target


def test_c1_report_through_a_symlink_to_the_store_is_refused_under_stress(script, tmp_path, fake_live, capsys):
    """C-a, the symlink case: realpath first. Red under a path compared as written."""
    link = tmp_path / "innocent.json"
    link.symlink_to(fake_live / "knowledge.db")
    assert _stress_run(script, tmp_path, fake_live, report=link) == 2
    assert "--report" in capsys.readouterr().err


def test_c1_report_naming_a_non_regular_file_is_refused_under_stress(script, tmp_path, fake_live, capsys):
    """C-a, the existing-directory / FIFO case."""
    fifo = tmp_path / "pipe"
    os.mkfifo(str(fifo))
    adir = tmp_path / "adir"
    adir.mkdir()
    for target in (adir, fifo):
        assert _stress_run(script, tmp_path, fake_live, report=target) == 2, target
        assert "regular" in capsys.readouterr().err


def test_c1_report_inside_the_scratch_base_is_refused_under_stress(script, tmp_path, fake_live, capsys):
    """C-a, the report-inside-the-directory-the-run-deletes case."""
    (tmp_path / "scratch").mkdir()
    rc = _stress_run(script, tmp_path, fake_live, report=tmp_path / "scratch" / "bA-guess" / "report.json")
    assert rc == 2 and "scratch" in capsys.readouterr().err


def test_c1_siblings_of_a_symlinked_live_store_are_refused_under_stress(script, tmp_path, fake_live, capsys):
    """C-a, the live knowledge.db that is a symlink to a store outside the home (its siblings sit outside the
    home too, so only the sibling rule refuses them)."""
    elsewhere = tmp_path / "store-elsewhere"
    elsewhere.mkdir()
    (fake_live / "knowledge.db").rename(elsewhere / "store.db")
    (fake_live / "knowledge.db").symlink_to(elsewhere / "store.db")
    for suffix in ("", "-wal", "-shm", "-journal"):
        rc = _stress_run(script, tmp_path, fake_live, report=elsewhere / ("store.db" + suffix))
        assert rc == 2 and "--report" in capsys.readouterr().err, suffix


# --------------------------------------------------------------------------------------------------
# C-c: the verdicts
# --------------------------------------------------------------------------------------------------

def _verdict(script, **over):
    base = dict(marker_seen=True, kill_scenario=True, forced_replay=True, o6_comparisons=1, acked_fraction=1.0,
                floor=0.75, control=False, reds=[])
    base.update(over)
    return script.decide_verdict(**base)[0]


def test_the_verdict_set_is_exactly_four(script):
    """C-c. Red under a fifth verdict (or a renamed one)."""
    assert script.STRESS_VERDICTS == ("PASS", "red", "BLIND", "NOT A PASS")


def test_a_clean_run_is_pass_and_a_red_one_is_red(script):
    """The two plain cases. Red under a decider that never says red."""
    assert _verdict(script) == "PASS"
    assert _verdict(script, reds=["O1: node n1 touched twice"]) == "red"


def test_a_kill_scenario_without_its_marker_is_blind_never_pass(script):
    """C-b. Everything else clean, the marker absent: BLIND. Red under a decider that ignores the marker."""
    assert _verdict(script, marker_seen=False) == "BLIND"
    assert _verdict(script, marker_seen=False, reds=["O1: x"]) == "BLIND", "a red read from a run whose kill did not land is not a finding"


def test_a_scenario_with_no_kill_needs_no_marker(script):
    """The marker is the KILL scenarios' control; a scenario that kills nothing is not BLIND for lacking one.
    Red under a decider that always demands it."""
    assert _verdict(script, marker_seen=False, kill_scenario=False, forced_replay=False) == "PASS"


def test_below_the_liveness_floor_is_not_a_pass_never_red_or_pass(script):
    """C-c / A1. Below the floor with nothing wrong, and below the floor WITH a red: both NOT A PASS (the
    oracle never got to run; calling it red would hide a hang behind a defect). Red under a decider that
    lets a red outrank the floor, or that has no floor."""
    assert _verdict(script, acked_fraction=0.5) == "NOT A PASS"
    assert _verdict(script, acked_fraction=0.5, reds=["O1: x"]) == "NOT A PASS"
    assert _verdict(script, acked_fraction=0.75) == "PASS", "at the floor is not below it"


def test_a_control_that_stays_green_is_blind(script):
    """C-c. m1 on S2/use_reward must be red; green is BLIND. Red under a decider that reads a green control
    as PASS."""
    assert _verdict(script, control=True) == "BLIND"
    assert _verdict(script, control=True, reds=["O1: n1 touched twice"]) == "red"


def test_a_control_red_for_another_reason_is_blind_not_fired(script):
    """B2. The control fires only if O1 is among its reds. Red by O4, O5, O6 or a survival count alone says the
    oracle that must see m1 (O1) did not: BLIND, and the reason says so. Red under a decider that counts any red
    as the control firing."""
    for other in (["O4 after_kill: integrity=bad"], ["O6 1 replayed ack(s) differ"], ["O5 after_restart: total"],
                  ["S2: 0 write(s) survived the kill, expected 1"]):
        verdict, why = script.decide_verdict(**dict(marker_seen=True, kill_scenario=True, forced_replay=True,
                                                    o6_comparisons=1, acked_fraction=1.0, floor=0.75,
                                                    control=True, reds=other))
        assert verdict == "BLIND" and "not by O1" in why, (other, verdict, why)
    assert _verdict(script, control=True, reds=["O6 x", "O1 after_restart: node n1 touched 2 time(s)"]) == "red"


def _cell_row(cid, verdict, control=False):
    return {"id": cid, "verdict": verdict, "control": control}


def test_a_campaign_with_zero_cells_is_blind(script):
    """B1. Nothing ran, so nothing was shown: BLIND (exit 7), never PASS / exit 0. Red under a campaign verdict
    that is PASS when no cell is red."""
    verdict, why, code = script.campaign_verdict([])
    assert verdict == "BLIND" and code == script.EXIT_STRESS_BLIND and "no cells" in why


def test_a_campaign_without_the_control_cell_is_blind_naming_it(script):
    """B1 / design section 4: a campaign whose mutant is not shown red is BLIND. Every cell clean but no
    S2/use_reward cell: BLIND naming the missing control. With the control present and red: PASS. Red under a
    campaign that passes on the cells it happened to run."""
    verdict, why, code = script.campaign_verdict([_cell_row("S1/use_reward", "PASS")])
    assert verdict == "BLIND" and "S2/use_reward" in why and code == script.EXIT_STRESS_BLIND
    verdict, _why, code = script.campaign_verdict([_cell_row("S1/use_reward", "red"),
                                                    _cell_row("S1/advance_moment_cursor", "PASS")])
    assert verdict == "BLIND" and code == script.EXIT_STRESS_BLIND, "a red cell does not make up for a missing control"
    ok = script.campaign_verdict([_cell_row("S1/use_reward", "PASS"), _cell_row("S2/use_reward", "red", True)])
    assert ok[0] == "PASS" and ok[2] == 0


def test_a_campaign_of_only_the_control_is_blind_saying_so(script):
    """C1. The control red and nothing else: the oracle was shown to see m1 and nothing about anything else, so
    exit 0 would claim more than was shown. BLIND, exit 7, the reason says only the control ran. Red under a
    campaign that passes on the control alone."""
    verdict, why, code = script.campaign_verdict([_cell_row("S2/use_reward", "red", True)])
    assert verdict == "BLIND" and code == script.EXIT_STRESS_BLIND and "only the control" in why


def test_the_control_with_a_clean_cell_passes_and_other_verdicts_are_unchanged(script):
    """C2 + C3. Control + one clean non-control cell: PASS exit 0. Control + a BLIND cell: BLIND by that cell;
    + a red cell: red; + a NOT A PASS cell: NOT A PASS (it is not a cell that ran and passed). Red under a rule
    that makes the new check outrank or replace these."""
    ctl = _cell_row("S2/use_reward", "red", True)
    assert script.campaign_verdict([ctl, _cell_row("S1/use_reward", "PASS")])[::2] == ("PASS", 0)
    v = script.campaign_verdict([ctl, _cell_row("S1/use_reward", "BLIND")])
    assert v[0] == "BLIND" and "S1/use_reward" in v[1] and "only the control" not in v[1]
    v = script.campaign_verdict([ctl, _cell_row("S1/use_reward", "red")])
    assert v[0] == "red" and v[2] == 1
    v = script.campaign_verdict([ctl, _cell_row("S1/use_reward", "NOT A PASS")])
    assert v[0] == "NOT A PASS" and v[2] == script.EXIT_STRESS_NOT_A_PASS


def test_the_only_the_control_check_sits_after_missing_control_and_before_red(script):
    """C6. Precedence: BLIND cell, NOT A PASS cell, missing control, ONLY THE CONTROL, red, PASS. Pinned at both
    seams: a control-only list that ALSO has no control cell cannot exist, so the seam with `missing control` is
    a list whose only cell is a non-control red (missing control wins over red: BLIND naming S2/use_reward), and
    the seam with `red` is control + a red non-control (red wins: the control is not alone). Red under the new
    check placed before the missing-control check or after the red check."""
    v = script.campaign_verdict([_cell_row("S1/use_reward", "red")])
    assert v[0] == "BLIND" and "did not run" in v[1] and "only the control" not in v[1]
    v = script.campaign_verdict([_cell_row("S2/use_reward", "red", True), _cell_row("S1/use_reward", "red")])
    assert v[0] == "red"
    v = script.campaign_verdict([_cell_row("S2/use_reward", "BLIND", True)])
    assert v[0] == "BLIND" and "S2/use_reward" in v[1] and "only the control" not in v[1], "a BLIND cell first"


def _rep_for_print(**over):
    rep = {"seat": "s", "builds": {"harness": "1", "client": "1", "owner": "1"}, "deployed_tag": "t", "tree": "x",
           "run_file": {"store_source": "src", "n": 4, "seed": 1, "mix": {}, "floors": {}}, "run_file_path": "r",
           "pre_run_o4": None, "cells": [], "campaign": {"verdict": "BLIND", "control_fired": False, "exit": 7},
           "not_in_slice_1": ["S0", "O2"], "uncovered_write_methods": ["fill_embeddings", "cascade_unblock_end"]}
    rep.update(over)
    return rep


def test_the_printed_report_names_what_slice_one_did_not_cover(script):
    """C5. One printed line starting `not covered in slice 1:` lists the not-in-slice items and the uncovered
    write methods, and says the vector part of O4 reads not_applicable when the store has no vec_nodes. Red under
    a printed report without the line (the JSON alone is not what a reader of the summary sees)."""
    text = script.format_stress_report(_rep_for_print())
    (line,) = [ln for ln in text.splitlines() if ln.startswith("not covered in slice 1:")]
    for item in ("S0", "O2", "fill_embeddings", "cascade_unblock_end", "not_applicable", "vec_nodes"):
        assert item in line, item


def test_a_control_only_run_exits_seven_with_the_control_still_red_and_the_line_printed(seat_home, tmp_path, capsys):
    """C4 (the run Sol did). `--stress --stress-scenarios S2 --stress-ops use_reward` on a real scratch owner:
    exit 7, the control row still reads `red`, and the printed summary (no --report) carries the not-covered
    line. Red under a campaign that exits 0 on the control alone."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress_ctl")
    base = _short_dir()
    rc = script.main(["--stress", "--live-home", str(seat_home), "--tree", str(SRC_TREE), "--python", sys.executable,
                      "--scratch-base", str(base), "--stress-run-file", str(tmp_path / "run.json"),
                      "--stress-scenarios", "S2", "--stress-ops", "use_reward"])
    shutil.rmtree(base, ignore_errors=True)
    out = capsys.readouterr().out
    assert rc == script.EXIT_STRESS_BLIND
    assert any(ln.startswith("red") and "S2/use_reward" in ln for ln in out.splitlines()), out
    # slice 2: a real run's report is a slice-2 report, so the printed line says `slice 2` (the synthetic report of
    # test_the_printed_report_names_what_slice_one_did_not_cover has no slice key and still prints `slice 1`)
    assert any(ln.startswith("not covered in slice 2:") for ln in out.splitlines())
    assert "only the control" in out


def _cursor_db(path):
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, type TEXT, is_current INTEGER, utility_score REAL, "
                 "metadata TEXT)")
    rows = [("p_a", '{"special_moment_cursor": 7}'),          # (a) valid JSON, integer cursor
            ("p_b", '{"name": "x"}'),                         # (b) valid JSON, no key
            ("p_c", '{"special_moment_cursor": "seven"}'),    # (c) valid JSON, string value
            ("p_d", "this is not json {{{"),                  # (d) not JSON at all
            ("p_e", None)]                                    # (e) NULL
    conn.executemany("INSERT INTO nodes VALUES (?, 'person', 1, 0.0, ?)", rows)
    conn.commit()
    return conn


# expected by hand: the integer for (a); 0 for every other shape
_EXPECTED_CURSORS = {"p_a": 7, "p_b": 0, "p_c": 0, "p_d": 0, "p_e": 0}


def test_the_cursor_read_gives_the_integer_or_zero_and_never_raises_on_a_non_json_blob(script, tmp_path):
    """T2. Both cursor queries (the module-level reading query and the workload picker's) return the integer for
    valid JSON with an integer special_moment_cursor and 0 for a missing key, a string value, a non-JSON blob and
    NULL; a non-JSON blob must not abort the query. Expected values are written by hand. Red under an ELSE branch
    that is not 0, or a read that raises on the blob."""
    conn = _cursor_db(tmp_path / "k.db")
    assert {r[0]: r[1] for r in conn.execute(script._CURSOR_READ_SQL)} == _EXPECTED_CURSORS
    conn.close()
    plan = script.pick_workload(tmp_path / "k.db", ["advance_moment_cursor"], 3, 1, 1)
    # the picker keeps only person nodes whose metadata is a JSON object, in id order: (a), (b), (c)
    assert plan["people"] == [("p_a", 7), ("p_b", 0), ("p_c", 0)]


def test_the_cli_with_no_ops_does_not_exit_zero(seat_home, tmp_path):
    """B1 end to end: `--stress --stress-ops ,` runs zero cells and must not exit 0 (it is BLIND, exit 7). Red
    under a campaign that is PASS for an empty run."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress_empty")
    rc, rep, _ = _real_run(script, seat_home, tmp_path, extra=["--stress-ops", ","])
    assert rc == script.EXIT_STRESS_BLIND and rep["cells"] == [] and rep["campaign"]["verdict"] == "BLIND"


def test_a_forced_replay_with_zero_o6_comparisons_is_blind(script):
    """C-c2 / A3. Red under a decider that skips the O6 count."""
    assert _verdict(script, forced_replay=True, o6_comparisons=0) == "BLIND"
    assert _verdict(script, forced_replay=False, o6_comparisons=0) == "PASS"


def test_the_floor_is_read_from_the_run_file_written_before_the_run(script, tmp_path):
    """A1. The floor the verdict uses is the one in the run file as written to disk BEFORE the run. Red under
    a floor computed after the traffic."""
    rf = script.write_run_file(tmp_path / "run.json", seed=7, n=4, calls_per_client=2,
                               scenarios=["S1", "S2"], floors={"S1": 0.8, "S2": 0.6}, delay_s=0.5,
                               ops=["use_reward"], store_source="fixture")
    assert json.loads(rf.read_text())["floors"] == {"S1": 0.8, "S2": 0.6}
    assert script.read_floor(rf, "S2") == 0.6 and script.read_floor(rf, "S1") == 0.8
    with pytest.raises(script.Refused):
        script.write_run_file(tmp_path / "bad.json", seed=7, n=4, calls_per_client=2, scenarios=["S1"],
                              floors={}, delay_s=0.5, ops=["use_reward"], store_source="fixture")


# --------------------------------------------------------------------------------------------------
# the oracle: O1, O5, O6 on synthetic readings
# --------------------------------------------------------------------------------------------------

def _q(script, u, k):
    for _ in range(k):
        u = round(u + 0.1 * (1.0 - u), 6)
    return u


def _calls(*specs):
    return [{"call_id": cid, "node_ids": nodes, "acked": acked, "request_id": cid} for cid, nodes, acked in specs]


def test_o1_every_acked_write_is_present_exactly_once(script):
    """O1 on use_reward: an acked call whose node moved once is clean; moved twice (the m1 double apply) is
    red; not moved (an acked write that is absent) is red. Red under a rule that only checks `moved at all`."""
    before = {"n1": 0.0, "n2": 0.0, "n3": 0.0}
    calls = _calls(("a", ["n1"], True), ("b", ["n2"], True), ("c", ["n3"], True))
    ok = script.oracle_use_reward(before, {"n1": _q(script, 0, 1), "n2": _q(script, 0, 1), "n3": _q(script, 0, 1)}, calls)
    assert ok["o1"] == [] and ok["o5"] == []
    twice = script.oracle_use_reward(before, {"n1": _q(script, 0, 2), "n2": _q(script, 0, 1), "n3": _q(script, 0, 1)}, calls)
    assert twice["o1"] and "n1" in twice["o1"][0] and "a" in twice["o1"][0]
    absent = script.oracle_use_reward(before, {"n1": 0.0, "n2": _q(script, 0, 1), "n3": _q(script, 0, 1)}, calls)
    assert absent["o1"] and "a" in absent["o1"][0]


def test_o3_an_unacked_write_may_be_present_once_or_absent_but_not_twice(script):
    """O3 allowance inside O1: unacked is 0 or 1 apply (whole), never 2. Red under a rule that forbids the
    present case (it would call an honest commit-before-the-reply-was-lost a defect) or allows any count."""
    before = {"n1": 0.0}
    calls = _calls(("a", ["n1"], False))
    assert script.oracle_use_reward(before, {"n1": 0.0}, calls)["o1"] == []
    assert script.oracle_use_reward(before, {"n1": _q(script, 0, 1)}, calls)["o1"] == []
    assert script.oracle_use_reward(before, {"n1": _q(script, 0, 2)}, calls)["o1"]


def test_o1_an_unexplained_utility_value_is_red(script):
    """A node whose value is no number of Q-updates from its start is red (it names the node). Red under a
    rule that fits the nearest count."""
    # 0.11 sits next to one Q-update (0.1): a rule that fits the nearest count would call it clean
    out = script.oracle_use_reward({"n1": 0.0}, {"n1": 0.11}, _calls(("a", ["n1"], True)))
    assert out["o1"] and "n1" in out["o1"][0] and "whole number" in out["o1"][0]


def test_o5_a_touch_outside_the_plan_is_red(script):
    """O5: touch counts equal acked touches over the WHOLE table, so a node nobody asked to touch that moved is
    red. Red under an O5 that only looks at the planned nodes."""
    before = {"n1": 0.0, "stray": 0.0}
    out = script.oracle_use_reward(before, {"n1": _q(script, 0, 1), "stray": _q(script, 0, 1)}, _calls(("a", ["n1"], True)))
    assert out["o5"] and "stray" in out["o5"][0]
    assert out["o1"] == []


def test_o1_for_the_cursor_counts_distinct_advances(script):
    """O1 on advance_moment_cursor: with two chained calls resolved, the cursor ends at start + 2; a third
    advance (a CAS that did not hold) is red; one short is red. Red under a rule that accepts any cursor >= start."""
    calls = [{"call_id": "p-j0", "person_id": "p", "from_cursor": 0, "resolved": True},
             {"call_id": "p-j1", "person_id": "p", "from_cursor": 1, "resolved": True}]
    assert script.oracle_cursor({"p": 0}, {"p": 2}, calls)["o1"] == []
    assert script.oracle_cursor({"p": 0}, {"p": 3}, calls)["o1"]
    assert script.oracle_cursor({"p": 0}, {"p": 1}, calls)["o1"]
    unresolved = [dict(calls[0], resolved=False), dict(calls[1], resolved=False)]
    assert script.oracle_cursor({"p": 0}, {"p": 1}, unresolved)["o1"] == []
    assert script.oracle_cursor({"p": 0}, {"p": 3}, unresolved)["o1"]


def test_o5_for_the_cursor_flags_a_person_nobody_advanced(script):
    """O5 on the cursor: a person outside the plan whose cursor moved is red."""
    calls = [{"call_id": "p-j0", "person_id": "p", "from_cursor": 0, "resolved": True}]
    out = script.oracle_cursor({"p": 0, "q": 5}, {"p": 1, "q": 6}, calls)
    assert out["o5"] and "q" in out["o5"][0]


def test_o6_a_replay_is_byte_equal_to_the_original_ack_modulo_the_duplicate_flag(script):
    """O6. The replayed ack carries duplicate True by design; every other byte must match the original. Red
    under a comparator that ignores the rows (the double apply changes them) or compares the duplicate flag."""
    orig = {"status": "ok", "result": {"updated": ["n"], "bumped": 1, "restamped": 1, "restamp_error": None,
                                       "rows": {"n": {"utility_score": 0.1, "importance_score": 0.5, "recall_turn": 0}},
                                       "duplicate": False}}
    good = json.loads(json.dumps(orig))
    good["result"]["duplicate"] = True
    assert script.o6_compare("use_reward", orig, good)["equal"] is True
    bad = json.loads(json.dumps(good))
    bad["result"]["rows"]["n"]["utility_score"] = 0.19
    cmp_ = script.o6_compare("use_reward", orig, bad)
    assert cmp_["equal"] is False and cmp_["kind"] == "bytes"


def test_o6_for_the_cursor_compares_the_cursor_not_the_bytes(script):
    """The CAS replay (applied False, stale) can never be byte-equal to the original (applied True); what must
    agree is the cursor both name. Red under a comparator that demands bytes (every cursor replay would be
    red) or that never compares."""
    orig = {"applied": True, "cursor": 1, "reason": None}
    assert script.o6_compare("advance_moment_cursor", orig, {"applied": False, "cursor": 1, "reason": "stale"})["equal"]
    assert not script.o6_compare("advance_moment_cursor", orig, {"applied": False, "cursor": 2, "reason": "stale"})["equal"]


# --------------------------------------------------------------------------------------------------
# C-g: m1 is today's code; a mutant must prove it applied
# --------------------------------------------------------------------------------------------------

def test_m1_premise_holds_on_todays_owner(script):
    """C-g. Today's use_reward holds its dedupe in memory: the premise check passes on this tree. Red under a
    check that is vacuous in the other direction (see the next test)."""
    script.m1_premise_check(SRC_TREE)


def test_m1_premise_check_refuses_an_owner_without_the_in_memory_dedupe(script, tmp_path):
    """C-g. A tree whose use_reward no longer holds the in-memory dedupe is not m1: the harness refuses and
    says so (a future S-4.0 flip is noticed, not silently run as m1). Red under a check that always passes."""
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "engramd_owner.py").write_text("class EngramdOwner:\n    pass\n")
    with pytest.raises(script.HarnessError) as exc:
        script.m1_premise_check(tree)
    assert "m1" in str(exc.value) and "in-memory" in str(exc.value)


def test_assert_text_present_names_what_is_missing(script, tmp_path):
    """C-g / A6. The text a mutant claims to have applied is checked in the file: present passes, absent
    raises MutantNotApplied naming the label. Red under an assertion that checks nothing."""
    f = tmp_path / "x.py"
    f.write_text("alpha = 1\n")
    script.assert_text_present(f, "alpha = 1", "m-test")
    with pytest.raises(script.MutantNotApplied) as exc:
        script.assert_text_present(f, "alpha = 2", "m-test")
    assert "m-test" in str(exc.value)


def test_loading_engram_backup_leaves_no_bytecode_in_the_tree(script, tmp_path, monkeypatch):
    """S1 (suggestion). The tree under test (possibly the deployed plugin) is read, never written: importing its
    engram_backup must not drop a __pycache__ there, and the interpreter's flag is restored afterwards. Red under
    a loader that imports with bytecode writing on."""
    tree = tmp_path / "tree"
    tree.mkdir()
    for name in ("engram_backup.py", "engram_regular_io.py"):
        shutil.copy(SRC_TREE / name, tree / name)
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.delitem(sys.modules, "engram_regular_io", raising=False)
    try:
        script._load_engram_backup(tree)
        assert sys.dont_write_bytecode is False, "the flag must be put back"
        assert not list(tree.rglob("*.pyc")) and not (tree / "__pycache__").exists()
    finally:
        sys.modules.pop("engram_regular_io", None)
        sys.path[:] = [p for p in sys.path if p != str(tree)]


def test_diff_states_reports_what_differs_between_two_readings(script):
    """S3 (suggestion). The recovery finding is the diff of two readings: a changed utility, a moved cursor and a
    changed node count are each reported; identical readings report nothing. Red under a diff that returns []."""
    a = {"util": {"n1": 0.1, "n2": 0.0}, "cursors": {"p": 1}, "node_count": 2}
    b = {"util": {"n1": 0.19, "n2": 0.0}, "cursors": {"p": 2}, "node_count": 3}
    out = script._diff_states(a, b)
    assert len(out) == 3 and any("utility" in s for s in out) and any("cursor" in s for s in out) \
        and any("node count 2 -> 3" in s for s in out)
    assert script._diff_states(a, a) == []


def test_the_kill_selects_the_exact_ordinal_and_reports_an_overshoot(script):
    """S4 (suggestion). The kill lands on marker n == kill_n. A reading that has already moved PAST it (n above,
    none equal) is an overshoot: no kill and a named reason, never a kill in a later window. Red under `n >= kill_n`."""
    rows = [{"target": "t", "n": 1}, {"target": "t", "n": 2}, {"target": "other", "n": 2}]
    assert script.select_kill_marker(rows, "t", 2) == (rows[1], False)
    assert script.select_kill_marker(rows[:1], "t", 2) == (None, False), "not yet open"
    assert script.select_kill_marker([{"target": "t", "n": 3}], "t", 2) == (None, True), "overshot"
    assert script.select_kill_marker([{"target": "other", "n": 9}], "t", 1) == (None, False)


def test_the_exit_codes_and_the_liveness_floor_are_documented(script):
    """S5 (suggestion). Exit codes 6 (NOT A PASS) and 7 (BLIND) and the --stress flags are in the --help epilog,
    and the module docstring says the floor is computed after the retry (so NOT A PASS needs a restarted owner
    that fails to answer) and that a hang is HarnessError exit 4. Red under an epilog or docstring without them."""
    epi = script._EXIT_EPILOG
    assert "6  " in epi and "NOT A PASS" in epi and "7  " in epi and "BLIND" in epi and "--stress" in epi
    doc = script.__doc__
    assert "after the retry" in doc and "exit 4" in doc and "--stress" in doc


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True,
                   env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                            GIT_COMMITTER_EMAIL="t@t"))


def test_a_mutant_tree_is_a_shared_clone_with_the_edit_applied_and_the_source_untouched(script, tmp_path):
    """A6. The mutant is built in a scratch `--shared` clone, the edit is present in the clone and NOT in the
    source repo, and an edit whose old text is absent is refused (nothing was applied). Red under a build that
    edits the source tree in place, or that applies nothing without saying so."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-q", cwd=repo)
    (repo / "owner.py").write_text("dedupe = 'memory'\n")
    _git("add", ".", cwd=repo)
    _git("commit", "-q", "-m", "x", cwd=repo)
    dest = tmp_path / "mutant"
    out = script.build_mutant_tree(repo, dest, [("owner.py", "dedupe = 'memory'", "dedupe = 'ledger'")], label="m-test")
    assert (out / "owner.py").read_text() == "dedupe = 'ledger'\n"
    assert (repo / "owner.py").read_text() == "dedupe = 'memory'\n"
    assert (out / ".git" / "objects" / "info" / "alternates").exists(), "must be a --shared clone"
    with pytest.raises(script.MutantNotApplied):
        script.build_mutant_tree(repo, tmp_path / "mutant2", [("owner.py", "no such text", "x")], label="m-bad")


def test_two_mutants_with_identical_failure_output_count_as_nothing_applied(script):
    """A6. Identical failure signatures are flagged for every mutant that shares one; distinct ones are not.
    Red under a comparison that never flags."""
    assert script.flag_identical_failures({"m2": "sig-a", "m3": "sig-a", "m4": "sig-b"}) == ["m2", "m3"]
    assert script.flag_identical_failures({"m2": "sig-a", "m3": "sig-b"}) == []


def test_a_run_whose_tree_is_no_longer_m1_is_refused_before_it_starts(script, tmp_path, capsys):
    """C-g at run level: a tree whose use_reward has lost the in-memory dedupe is refused (exit 4, naming m1)
    before any scratch directory exists, never run under the name m1. Red under a run that skips the premise
    check."""
    live = _fake_live(tmp_path)
    tree = _fake_owner_tree(tmp_path, ["use_reward", "advance_moment_cursor"])
    base = tmp_path / "scratch"
    base.mkdir()
    rc = script.main(["--stress", "--live-home", str(live), "--tree", str(tree), "--python", sys.executable,
                      "--scratch-base", str(base), "--stress-ops", "use_reward", "--stress-scenarios", "S2"])
    assert rc == script.EXIT_HARNESS and "m1" in capsys.readouterr().err
    assert list(base.iterdir()) == []


# --------------------------------------------------------------------------------------------------
# A4: the FTS index holds exactly the indexable nodes, as ID SETS
# --------------------------------------------------------------------------------------------------

@pytest.fixture
def fts_store(tmp_path):
    a6 = _load(A6_PATH, "engramd_a6_latency_stress_fts")
    home = a6.make_test_store(nodes=30, people=2)
    conn = sqlite3.connect(str(home / "knowledge.db"))
    yield conn
    conn.close()
    shutil.rmtree(home, ignore_errors=True)


def test_a_clean_index_is_ok_as_sets(script, fts_store):
    """The fixture index holds exactly the indexable nodes. Red under a check that is red on a clean store."""
    eb = script._load_engram_backup(SRC_TREE)
    out = script.fts_id_sets(fts_store, eb)
    assert out["ok"] is True and out["indexable"] == out["indexed"] > 0


def test_one_missing_and_one_stale_docsize_row_have_equal_counts_but_the_sets_are_red(script, fts_store):
    """A4. One indexable node missing from the index and one stale docsize row (an id that is no node) keep the
    COUNTS equal; the set difference names both. Red under a count comparison (the plausible-wrong check, and the
    only one `count(*)` on the external-content table could ever do)."""
    eb = script._load_engram_backup(SRC_TREE)
    rowid = fts_store.execute("SELECT rowid FROM nodes ORDER BY rowid LIMIT 1").fetchone()[0]
    fts_store.execute("DELETE FROM nodes_fts_docsize WHERE id = ?", (rowid,))
    fts_store.execute("INSERT INTO nodes_fts_docsize(id, sz) VALUES (999999, x'00')")
    fts_store.commit()
    out = script.fts_id_sets(fts_store, eb)
    assert out["indexable"] == out["indexed"], "the counts agree: only the id sets can see this"
    assert out["ok"] is False and out["missing"] == [rowid] and out["extra"] == [999999]


def test_a_superseded_node_left_in_the_index_is_red_by_the_shared_predicate(script, fts_store):
    """A4. 'Indexable' is `_fts_row_predicates`' answer (not retracted AND still current, #2746), never an inline
    guess: a node superseded behind the sync trigger's back is in the index and must not be. Red under a check
    that treats only retracted nodes as non-indexable."""
    eb = script._load_engram_backup(SRC_TREE)
    fts_store.execute("DROP TRIGGER IF EXISTS nodes_fts_supersede_remove")
    fts_store.execute("UPDATE nodes SET is_current = 0 WHERE id = 'n_000001'")
    fts_store.commit()
    out = script.fts_id_sets(fts_store, eb)
    assert out["ok"] is False and out["n_extra"] == 1 and out["n_missing"] == 0


# --------------------------------------------------------------------------------------------------
# integration: real owner, real kill (S1 and S2 on today's code = m1)
# --------------------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def seat_home():
    a6 = _load(A6_PATH, "engramd_a6_latency_stress")
    home = a6.make_test_store(nodes=80, people=5)
    yield home
    shutil.rmtree(home, ignore_errors=True)


def _real_run(script, seat_home, tmp_path, extra=(), tree=SRC_TREE):
    base = _short_dir()
    rep = tmp_path / "report.json"
    rc = script.main(["--stress", "--live-home", str(seat_home), "--tree", str(tree), "--report", str(rep),
                      "--python", sys.executable, "--scratch-base", str(base),
                      "--stress-run-file", str(tmp_path / "run.json")] + list(extra))
    leftover = list(base.iterdir())
    shutil.rmtree(base, ignore_errors=True)
    return rc, json.loads(rep.read_text()) if rep.exists() else None, leftover


@pytest.fixture(scope="module")
def full_run(seat_home, tmp_path_factory):
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress_full")
    tmp = tmp_path_factory.mktemp("full")
    # slice 2 made the default campaign S1..S6 (tests/test_engramd_stress_slice2.py runs that one); this fixture
    # keeps running slice 1's own campaign, named explicitly
    rc, rep, leftover = _real_run(script, seat_home, tmp, extra=["--stress-scenarios", "S1,S2"])
    return {"rc": rc, "rep": rep, "leftover": leftover, "tmp": tmp}


def _cell(run, cell_id):
    (c,) = [c for c in run["rep"]["cells"] if c["id"] == cell_id]
    return c


# Removed-test: tests/test_engramd_stress_slice1.py::test_default_run_has_the_four_cells_and_names_its_run_file — renamed to ..._the_slice_one_campaign_has_the_four_cells_...: slice 2 (#2652) makes the DEFAULT campaign S1..S6, so slice 1's four-cell assertion now runs on the explicit `--stress-scenarios S1,S2`; the default campaign is pinned in tests/test_engramd_stress_slice2.py
def test_the_slice_one_campaign_has_the_four_cells_and_names_its_run_file(full_run):
    """The slice-1 campaign (`--stress-scenarios S1,S2`) is S1 and S2 on each of the two methods, with N=4 and a
    fixed seed written in the run file before the run. Red under a campaign that drops a cell or a run file that is
    missing."""
    rep = full_run["rep"]
    assert rep is not None, "no report written"
    assert sorted(c["id"] for c in rep["cells"]) == ["S1/advance_moment_cursor", "S1/use_reward",
                                                      "S2/advance_moment_cursor", "S2/use_reward"]
    rf = json.loads((full_run["tmp"] / "run.json").read_text())
    assert rf["n"] == 4 and isinstance(rf["seed"], int) and set(rf["floors"]) == {"S1", "S2"}
    assert rep["run_file"]["seed"] == rf["seed"]
    assert full_run["leftover"] == [], "the scratch directory must be removed"


def test_s1_kill_before_commit_leaves_the_write_absent_and_the_retry_applies_once(full_run):
    """S1 on use_reward: the first reading (copy straight after the kill) shows no applied write, every
    planned call is acked after the restart, each applied once. Red under a kill that lands after the commit
    (the write would be present) or a harness that never retries."""
    c = _cell(full_run, "S1/use_reward")
    assert c["verdict"] == "PASS", c["reasons"]
    assert c["marker"]["seen"] is True
    assert c["readings"]["after_kill"]["touches_total"] == 0
    assert c["liveness"]["acked_fraction"] == 1.0 and c["lost"] == 0
    assert c["o1"]["ok"] and c["o5"]["ok"] and c["o4"]["reading1"]["ok"] and c["o4"]["reading2"]["ok"]


def test_s2_kill_after_commit_double_applies_on_todays_code_so_o1_is_red(full_run):
    """C-g / m1: kill after COMMIT, restart, same-id retry applies a second time because the dedupe died with
    the process. O1 is red on today's code, and that red is the CONTROL: the cell is marked control, its
    verdict is `red`, and the campaign counts the control as fired, not as a failure. Red under an oracle that
    cannot see the second apply."""
    c = _cell(full_run, "S2/use_reward")
    assert c["control"] is True and c["verdict"] == "red"
    assert not c["o1"]["ok"] and any("twice" in p or "2" in p for p in c["o1"]["problems"])
    assert c["readings"]["after_kill"]["touches_total"] == 1, "S2: exactly the committed-before-the-reply write survived the kill"
    assert full_run["rep"]["campaign"]["control_fired"] is True


def test_s2_produces_an_o6_comparison_and_it_is_unequal_on_todays_code(full_run):
    """A3 / C-c2: the forced replay produced a comparison (so the campaign is not BLIND), and on m1 the retry's
    ack differs from the reconstructed original (rows are double-bumped). Red under an S2 with no comparison."""
    c = _cell(full_run, "S2/use_reward")
    assert c["o6"]["comparisons"] >= 1 and c["o6"]["equal"] == 0 and c["o6"]["mismatches"]


def test_s2_on_the_cursor_is_clean_because_the_compare_and_set_makes_a_replay_harmless(full_run):
    """S2 on advance_moment_cursor: the retry after the restart finds from+1 and answers stale; one effect.
    Verdict PASS, with an O6 comparison of kind cursor. Red under a harness that treats the stale answer as
    a refusal or a double apply."""
    c = _cell(full_run, "S2/advance_moment_cursor")
    assert c["verdict"] == "PASS", c["reasons"]
    assert c["readings"]["after_kill"]["touches_total"] == 1
    assert c["o6"]["comparisons"] >= 1 and c["o6"]["equal"] == c["o6"]["comparisons"]
    assert c["acks"].get("replayed", 0) >= 1, "the stale answer to the retry is class `replayed`"


def test_the_two_readings_and_their_diff_are_reported(full_run):
    """A2: the copy taken straight after the kill and the original after one restart and a clean stop are both
    read, and what the restart changed is reported as a recovery finding (never a repair). Red under a harness
    that reads only once."""
    for c in full_run["rep"]["cells"]:
        assert set(c["readings"]) >= {"after_kill", "after_restart"}
        assert "recovery_findings" in c and isinstance(c["recovery_findings"], list)
        assert c["o4"]["reading1"]["integrity_check"] == "ok" and c["o4"]["reading1"]["foreign_key_check"] == []
        assert c["o4"]["reading1"]["fts"]["status"] == "ok"
        assert c["o4"]["reading1"]["fts_id_sets"]["ok"] is True


def test_the_campaign_verdict_and_exit(full_run):
    """The campaign is PASS when every non-control cell passed and the control fired (exit 0); the control cell
    still reads `red` in its own row. Red under a campaign that reports the control's red as the campaign's."""
    camp = full_run["rep"]["campaign"]
    assert camp["verdict"] == "PASS" and full_run["rc"] == 0 and camp["exit"] == 0


def test_the_control_fires_by_o1_and_the_campaign_passes_on_it(full_run):
    """B2, at the verdict level. The S2/use_reward control is red BECAUSE O1 fired (a reason starting `O1 ` is
    among its reds), and the campaign verdict is PASS on that. Red under the reviewer's mutation in
    oracle_use_reward (`elif k < lo or k > hi:` -> `elif k < lo:`): O1 goes quiet, the control is red only by O5
    and O6, the cell reads BLIND and the campaign BLIND (exit 7), not PASS."""
    c = _cell(full_run, "S2/use_reward")
    assert c["verdict"] == "red" and any(r.startswith("O1 ") for r in c["reasons"]), c["reasons"]
    assert full_run["rep"]["campaign"]["verdict"] == "PASS"


def test_the_acks_count_by_class_and_the_report_names_each_process_build(full_run):
    """The ack classes are counted per cell and the report names the SQLite build of each process (client and
    owner separately), the store source and N. Red under a report that pools them."""
    rep = full_run["rep"]
    for key in ("harness", "client", "owner"):
        assert rep["builds"][key]
    assert rep["run_file"]["n"] == 4 and rep["run_file"]["store_source"]
    c = _cell(full_run, "S1/use_reward")
    assert sum(c["acks"].values()) >= 8 and set(c["acks"]) <= {"ok", "replayed", "rejected", "unavailable",
                                                               "indeterminate", "timeout"}


def test_a_window_that_never_opens_is_blind_not_pass(seat_home, tmp_path):
    """C-b. S1 on use_reward with the injected delay aimed at a function the workload never reaches: the marker
    never appears, nothing is killed, every call is acked, and the cell is BLIND (exit 7). Red under a harness
    that reads the clean acks as PASS."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress_b")
    rc, rep, _ = _real_run(script, seat_home, tmp_path, extra=[
        "--stress-scenarios", "S1", "--stress-ops", "use_reward",
        "--stress-inject-override", json.dumps({"S1/use_reward": "engramd_owner:emc.advance_moment_cursor"}),
        "--stress-marker-wait", "2"])
    (c,) = rep["cells"]
    assert c["verdict"] == "BLIND" and c["marker"]["seen"] is False
    assert rep["campaign"]["verdict"] == "BLIND" and rc == script.EXIT_STRESS_BLIND


def test_s2_with_the_retry_suppressed_has_zero_o6_comparisons_and_is_blind(seat_home, tmp_path):
    """C-c2. A forced replay that produced no comparison is BLIND. Red under a harness that counts a retry-less
    S2 as PASS."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress_c2")
    rc, rep, _ = _real_run(script, seat_home, tmp_path, extra=[
        "--stress-scenarios", "S2", "--stress-ops", "use_reward", "--stress-suppress-retry"])
    (c,) = rep["cells"]
    assert c["o6"]["comparisons"] == 0 and c["verdict"] == "BLIND"
    assert rc == script.EXIT_STRESS_BLIND


def test_a_run_that_acks_almost_nothing_is_not_a_pass(seat_home, tmp_path):
    """C-c / A1 end to end: S1 with the retry suppressed leaves every call unacked (the owner is dead and never
    restarted for them), the kill landed (marker seen), nothing is wrong that the oracle could see, and the
    cell is NOT A PASS (exit 6), never PASS. Red under a floor-less harness (it would say PASS: nothing
    acked, nothing wrong)."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress_a1")
    rc, rep, _ = _real_run(script, seat_home, tmp_path, extra=[
        "--stress-scenarios", "S1", "--stress-ops", "use_reward", "--stress-suppress-retry"])
    (c,) = rep["cells"]
    assert c["verdict"] == "NOT A PASS" and c["marker"]["seen"] is True
    assert c["liveness"]["acked_fraction"] < c["liveness"]["floor"]
    assert rc == script.EXIT_STRESS_NOT_A_PASS


def test_a_scratch_owner_with_a_persistent_dedupe_is_green_on_s2_so_the_control_goes_blind(seat_home, tmp_path):
    """C-c, and the instrument's PASS path. A tree whose use_reward dedupe survives a restart (a stand-in for
    the S-4.0 ledger, built here by editing a COPY of the owner; the in-memory dedupe line is kept, so the m1
    premise text check still passes) answers the retry as a true replay: O1 clean, one O6 comparison and it is
    equal. Because the m1 control then stays green, the campaign is BLIND. Red under an oracle that calls every
    S2 red (it would not discriminate) and under a campaign that reads a green control as PASS."""
    tree = tmp_path / "tree"
    shutil.copytree(SRC_TREE, tree, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    owner = tree / "engramd_owner.py"
    text = owner.read_text()
    # 1. the id of the call being made is remembered UNDER the owner lock (set in dedupe_check, which runs there)
    a_old = "        fingerprint = _use_reward_fingerprint(node_ids, action)\n"
    # 2. the ledger row is written and fsynced just BEFORE the commit (a real ledger is in the same
    #    transaction; a file written one statement earlier is the closest stand-in the op authorizer allows)
    b_old = "            expected = self._use_reward_read_rows(conn, unique_ids)\n"
    # 3. a same-id retry that finds no in-memory entry consults the ledger and answers from the committed rows
    c_old = "            prior = self._use_reward_seen.get(request_id)\n            if prior is None:\n                return None\n"
    for old in (a_old, b_old, c_old):
        assert text.count(old) == 1, old
    a_new = a_old
    b_new = b_old + (
        "            import json as _j, os as _os\n"
        "            with open(_os.path.join(str(self.engram_home), 'ur-ledger.jsonl'), 'a') as _f:\n"
        "                _f.write(_j.dumps({'rid': self._cur_rid, 'fp': _use_reward_fingerprint(node_ids, action).hex()}) + '\\n')\n"
        "                _f.flush(); _os.fsync(_f.fileno())\n")
    c_new = (
        "            self._cur_rid = request_id\n"
        "            prior = self._use_reward_seen.get(request_id)\n"
        "            if prior is None:\n"
        "                import json as _j, os as _os\n"
        "                _p = _os.path.join(str(self.engram_home), 'ur-ledger.jsonl')\n"
        "                if _os.path.exists(_p):\n"
        "                    for _ln in open(_p):\n"
        "                        _r = _j.loads(_ln)\n"
        "                        if _r['rid'] == request_id:\n"
        "                            _rows = self._use_reward_read_rows(self._owner_conn, list(dict.fromkeys(node_ids)))\n"
        "                            prior = {'fp': bytes.fromhex(_r['fp']), 'response': {'status': 'ok', 'result': {\n"
        "                                'updated': list(_rows), 'bumped': len(_rows), 'restamped': len(_rows),\n"
        "                                'restamp_error': None, 'rows': _rows, 'duplicate': False}}}\n"
        "                            self._use_reward_seen[request_id] = prior\n"
        "            if prior is None:\n                return None\n")
    owner.write_text(text.replace(a_old, a_new).replace(b_old, b_new).replace(c_old, c_new))
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress_g")
    rc, rep, _ = _real_run(script, seat_home, tmp_path, tree=tree, extra=[
        "--stress-scenarios", "S2", "--stress-ops", "use_reward"])
    (c,) = rep["cells"]
    assert c["o1"]["ok"], c["o1"]["problems"]
    assert c["o6"]["comparisons"] >= 1 and c["o6"]["equal"] == c["o6"]["comparisons"], c["o6"]
    assert c["control"] is True and c["verdict"] == "BLIND"
    assert rep["campaign"]["verdict"] == "BLIND" and rc == script.EXIT_STRESS_BLIND


@pytest.mark.parametrize("scenario,override,expect,verdict,exit_code", [
    # S1 aimed at a call that runs only AFTER the commit: the write survives a kill the scenario says it cannot
    # (the cell is red; the campaign is BLIND, exit 7, because an S1-only run never showed the control red)
    ("S1", "engramd_owner:EngramdOwner._moment_cursor_readback", "survived", "red", 7),
    # S2 aimed at a call BEFORE the commit: nothing survives a kill the scenario says lands after it. The retry is
    # then a fresh apply, not a replay, so the forced replay has no comparison and BLIND outranks red; the
    # expectation is still named in the reasons.
    ("S2", "engramd_owner:emc.advance_moment_cursor", "expected 1", "BLIND", 7),
])
def test_a_window_that_lands_on_the_wrong_side_of_the_commit_is_named(seat_home, tmp_path, scenario, override,
                                                                      expect, verdict, exit_code):
    """The scenario's own expectation is an oracle too: S1 expects the killed write ABSENT, S2 expects exactly the
    committed-before-the-reply write PRESENT, read from the copy taken straight after the kill. A window opened on
    the wrong side of COMMIT (the marker is seen) is named in the reasons, and its verdict is red (S1) or BLIND
    (S2, whose forced replay then never happened). Red under a harness that checks only O1/O4/O5/O6 (every one of
    them is satisfied by that run)."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress_win")
    rc, rep, _ = _real_run(script, seat_home, tmp_path, extra=[
        "--stress-scenarios", scenario, "--stress-ops", "advance_moment_cursor",
        "--stress-inject-override", json.dumps({f"{scenario}/advance_moment_cursor": override})])
    (c,) = rep["cells"]
    assert c["marker"]["seen"] is True and c["verdict"] == verdict, (c["verdict"], c["reasons"])
    assert any(expect in r for r in c["reasons"]), c["reasons"]
    assert rc == exit_code


def test_legacy_index_pollution_is_printed_rebuilt_and_the_run_starts_from_a_clean_index(tmp_path, capsys):
    """A4. A copied real store can carry index pollution from before #2746. The harness prints the mismatch it
    finds, rebuilds the COPY's index with rebuild_fts_index, reads again and runs from a clean index, so old
    pollution never passes as a defect the run introduced (and every O4 reading is clean). Red under a harness
    that runs on the polluted copy (O4 red from the first reading) or that rebuilds silently."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress_pre")
    a6 = _load(A6_PATH, "engramd_a6_latency_stress_pre")
    home = a6.make_test_store(nodes=40, people=5)
    try:
        conn = sqlite3.connect(str(home / "knowledge.db"))
        conn.execute("DROP TRIGGER IF EXISTS nodes_fts_supersede_remove")
        conn.execute("UPDATE nodes SET is_current = 0 WHERE id = 'n_000001'")
        conn.commit()
        conn.close()
        rc, rep, _ = _real_run(script, home, tmp_path, extra=["--stress-scenarios", "S1", "--stress-ops", "use_reward"])
    finally:
        shutil.rmtree(home, ignore_errors=True)
    out = capsys.readouterr().out
    assert "legacy index pollution" in out and "1 row(s) indexed that should not be" in out
    assert "legacy index pollution" in rep["pre_run_o4"]["note"] and "clean after the rebuild" in rep["pre_run_o4"]["note"]
    (c,) = rep["cells"]
    assert c["verdict"] == "PASS" and c["o4"]["reading1"]["fts_id_sets"]["ok"] and c["o4"]["reading2"]["fts_id_sets"]["ok"]
    # the cell is clean, but an S1-only run never showed the m1 control red: the CAMPAIGN is BLIND (exit 7)
    assert rep["campaign"]["verdict"] == "BLIND" and "S2/use_reward" in rep["campaign"]["reason"]
    assert rc == script.EXIT_STRESS_BLIND
