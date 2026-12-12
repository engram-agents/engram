"""Fire records of the lesson-tripwire hook (part of #2652).

Written BEFORE the implementation. Contract: every fire writes one `engram.hook.start`
(top of main) and one `engram.hook.fire` (every exit path) through the structured emitter;
a start with no end after the registered timeout is a killed fire; `tools/tripwire_fire_report.py`
counts them from the emitter's raw JSONL log. Each cell names the mutant that must turn it red.
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from test_tripwire_owner_read_3665 import load_hook, make_store, run_main, set_config

REPO_ROOT = Path(__file__).resolve().parent.parent
_HOOK_PATH = REPO_ROOT / "src" / "engram" / "hooks" / "claude" / "engram-lesson-tripwire-hook.py"
_HOOKS_JSON = REPO_ROOT / "src" / "engram" / "hooks" / "hooks.json"
_REPORT_PATH = REPO_ROOT / "tools" / "tripwire_fire_report.py"
_SRC_ENGRAM = str(REPO_ROOT / "src" / "engram")

pytestmark = pytest.mark.usefixtures("isolate_hook_loads")

MATCH_CMD = "echo tripwirepat zebrafoo"
NOMATCH_CMD = "echo nothing matches here at all"
HOOK = "engram-lesson-tripwire-hook"
START_KEYS = {"hook_name", "fire_id", "flag_on"}
END_KEYS = {"hook_name", "hook_type", "fire_id", "duration_ms", "outcome", "nudge_count", "flag_on"}
OUTCOMES = {"nudges", "empty", "failed", "budget_exhausted", "error"}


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
def home():
    d = Path(tempfile.mkdtemp(prefix="tfr-"))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _reset_emitter():
    m = sys.modules.get("engram_log_emitter")
    if m is not None:
        m._EMITTER_INSTANCE = None


def _log_events(home: Path) -> list:
    out = []
    for p in sorted((home / "logs" / "sessions").glob("*.l1.jsonl")) if (home / "logs" / "sessions").is_dir() else []:
        for line in p.read_text().splitlines():
            if line.strip():
                out.append(json.loads(line))
    return out


def records(home: Path):
    """(starts, ends): the data dicts of this hook's two events."""
    ev = [e for e in _log_events(home) if (e.get("data") or {}).get("hook_name") == HOOK]
    return ([e["data"] for e in ev if e["event_type"] == "engram.hook.start"],
            [e["data"] for e in ev if e["event_type"] == "engram.hook.fire"])


def fire(home, monkeypatch, cmd=MATCH_CMD, flag=False, arrange=None):
    make_store(home) if not (home / "knowledge.db").exists() else None
    set_config(home, flag=flag)
    mod = load_hook(home, monkeypatch)
    if arrange:
        arrange(mod)
    _reset_emitter()
    run = run_main(mod, cmd)
    _reset_emitter()
    return mod, run


def load_report():
    spec = importlib.util.spec_from_file_location("tripwire_fire_report_t", str(_REPORT_PATH))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- (d) exact key sets, (C) pairing ------------------------------------------------------

def test_d_exact_key_sets_and_pairing(home, monkeypatch):
    """Both records carry exactly the declared keys (no tool name, prompt, path, node id, no
    exit_code), and one fire's start and end share a fire_id; two fires differ.
    Mutants: tool name added to the end record -> key set red; a fresh uuid at exit -> pairing
    red; a constant fire_id -> distinctness red."""
    fire(home, monkeypatch, MATCH_CMD)
    fire(home, monkeypatch, NOMATCH_CMD)
    starts, ends = records(home)
    assert len(starts) == 2 and len(ends) == 2
    assert all(set(s) == START_KEYS for s in starts), starts
    assert all(set(e) == END_KEYS for e in ends), ends
    assert all(e["hook_type"] == "PreToolUse" and e["hook_name"] == HOOK for e in ends)
    assert [s["fire_id"] for s in starts] == [e["fire_id"] for e in ends]
    assert starts[0]["fire_id"] != starts[1]["fire_id"]
    blob = json.dumps(starts + ends)
    for forbidden in ("tripwirepat", "zebrafoo", "Bash", str(home)):
        assert forbidden not in blob
    assert not re.search(r"\b[a-z]{2}_\d{4}\b", blob)  # no node id


def test_outcome_values_are_a_closed_set(home, monkeypatch):
    """Every outcome observed over a spread of fires lies in the closed set; a crash in the
    body is `error`. Mutant: a new or free-text outcome value -> red."""
    fire(home, monkeypatch, MATCH_CMD)
    fire(home, monkeypatch, NOMATCH_CMD)
    fire(home, monkeypatch, MATCH_CMD, flag=True)  # owner down
    fire(home, monkeypatch, MATCH_CMD, arrange=lambda m: setattr(m, "build_match_views", None))
    _, ends = records(home)
    assert {e["outcome"] for e in ends} <= OUTCOMES
    assert "error" in {e["outcome"] for e in ends}


# --- (b) flag off writes the pair too -----------------------------------------------------

def test_b_flag_off_writes_the_pair(home, monkeypatch):
    """Flag OFF: one start and one end, `flag_on: false` on both. Mutant: emit only when the
    flag is on -> no records -> red."""
    fire(home, monkeypatch, NOMATCH_CMD, flag=False)
    starts, ends = records(home)
    assert len(starts) == 1 and len(ends) == 1
    assert starts[0]["flag_on"] is False and ends[0]["flag_on"] is False


# --- (e) three distinguishable outcomes ---------------------------------------------------

def test_e_match_nomatch_owner_failure_are_distinguishable(home, monkeypatch):
    """A match -> nudges (k>=1); no match -> empty (0); flag on with no owner -> failed.
    Mutant: map failed to empty -> the third fire reads empty -> red."""
    fire(home, monkeypatch, MATCH_CMD)
    fire(home, monkeypatch, NOMATCH_CMD)
    fire(home, monkeypatch, MATCH_CMD, flag=True)
    _, ends = records(home)
    got = [(e["outcome"], e["nudge_count"], e["flag_on"]) for e in ends]
    assert got[0][0] == "nudges" and got[0][1] >= 1 and got[0][2] is False
    assert got[1] == ("empty", 0, False)
    assert got[2][0] == "failed" and got[2][2] is True


# --- (f) budget exhausted -----------------------------------------------------------------

def test_f_budget_exhausted(home, monkeypatch):
    """The per-fire owner budget runs out -> `budget_exhausted`. Mutant: drop that branch
    (it reads `failed`) -> red."""
    from _fake_owner import FakeOwner
    make_store(home)
    set_config(home, flag=True)
    mod = load_hook(home, monkeypatch)
    monkeypatch.setattr(mod, "OWNER_FIRE_BUDGET_S", 0.0)
    _reset_emitter()
    with FakeOwner(home):
        run_main(mod, MATCH_CMD)
    _reset_emitter()
    _, ends = records(home)
    assert [e["outcome"] for e in ends] == ["budget_exhausted"]


# --- (c) unwritable log: the hook is unchanged --------------------------------------------

def _stdout_exit(root, name, monkeypatch, prep=None, arrange=None):
    """One fire in its own fresh home (the hook keeps per-home state): (stdout, exit)."""
    h = root / name
    h.mkdir()
    make_store(h)
    if prep:
        prep(h)
    _, run = fire(h, monkeypatch, MATCH_CMD, arrange=arrange)
    return (run.stdout, run.exc), h


def test_c_unwritable_or_raising_emitter_changes_nothing(home, monkeypatch):
    """stdout and the exit are byte-identical whether the log is writable, unwritable, or the
    emitter raises on init or on emit. Mutant: let an emitter exception propagate -> red."""
    import engram_log_emitter as el

    def unwritable(h):
        (h / "logs").write_text("not a directory")

    def raising_init(mod):
        monkeypatch.setattr(el.Emitter, "init", classmethod(lambda cls, *a, **k: (_ for _ in ()).throw(OSError("x"))))

    def raising_emit(mod):
        monkeypatch.setattr(el.Emitter, "emit", lambda self, *a, **k: (_ for _ in ()).throw(RuntimeError("x")))

    base, h0 = _stdout_exit(home, "base", monkeypatch)
    assert base[0] and base[1] == "SystemExit(0)"
    assert len(records(h0)[0]) == 1  # the writable case did write its record
    assert _stdout_exit(home, "unwritable", monkeypatch, prep=unwritable)[0] == base
    assert _stdout_exit(home, "init", monkeypatch, arrange=raising_init)[0] == base
    assert _stdout_exit(home, "emit", monkeypatch, arrange=raising_emit)[0] == base


# --- (a) killed fire, (F) synchronous end write: child processes ---------------------------

_WRAPPER = textwrap.dedent("""
    import importlib.util, os, signal, sys, time
    sys.dont_write_bytecode = True
    sys.path.insert(0, os.environ["T_SRC"])
    spec = importlib.util.spec_from_file_location("hk", os.environ["T_HOOK"])
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    mode = sys.argv[1]
    if mode == "hang":
        m.load_tripwires = lambda *a, **k: time.sleep(120)
    elif mode == "die_after_end":
        import engram_log_emitter as el
        orig = el.Emitter.emit
        def emit(self, *a, **k):
            et = k.get("event_type") or a[0]
            r = orig(self, *a, **k)
            if et == "engram.hook.fire":
                os.kill(os.getpid(), signal.SIGKILL)
            return r
        el.Emitter.emit = emit
    m.main()
""")


def _spawn(home: Path, mode: str):
    script = home / "wrapper.py"
    script.write_text(_WRAPPER)
    env = dict(os.environ, ENGRAM_HOME=str(home), T_SRC=_SRC_ENGRAM, T_HOOK=str(_HOOK_PATH),
               PYTHONDONTWRITEBYTECODE="1")
    for k in ("ENGRAM_RUNTIME_DIR", "CLAUDE_PLUGIN_ROOT"):
        env.pop(k, None)
    p = subprocess.Popen([sys.executable, "-B", str(script), mode], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True)
    p.stdin.write(json.dumps({"session_id": "s-child", "transcript_path": "", "tool_name": "Bash",
                              "tool_input": {"command": MATCH_CMD}}))
    p.stdin.close()
    return p


def _wait_for(home: Path, event_type: str, proc, limit=25.0) -> bool:
    end = time.time() + limit
    while time.time() < end:
        if any(e["event_type"] == event_type for e in _log_events(home)):
            return True
        if proc.poll() is not None:
            return any(e["event_type"] == event_type for e in _log_events(home))
        time.sleep(0.05)
    return False


def _later(minutes=10) -> datetime:
    return datetime.now(timezone.utc) + timedelta(minutes=minutes)


def test_a_killed_fire_is_one_start_no_end_and_counted(home, monkeypatch):
    """SIGKILL after the start record, before exit: one start, no end, the report counts one
    killed fire. Mutant: write the start only after the owner work (or never) -> no start
    record appears -> red."""
    make_store(home)
    p = _spawn(home, "hang")
    try:
        assert _wait_for(home, "engram.hook.start", p), "no start record before the owner work"
    finally:
        p.kill()
        p.wait(timeout=20)
    starts, ends = records(home)
    assert len(starts) == 1 and ends == []
    rep = load_report().build_report(home, "2000-01-01T00:00:00Z", now=_later(), hooks_json=_HOOKS_JSON)
    assert rep["killed"] == 1 and rep["fault"] == 1 and rep["started"] == 1


def test_f_end_write_is_synchronous(home, monkeypatch):
    """The child dies the instant the end record's write returns: the report counts the fire
    as ended, not killed. Mutant: the end written from a deferred/daemon thread after main
    returns -> the record is lost -> red."""
    make_store(home)
    p = _spawn(home, "die_after_end")
    p.wait(timeout=30)
    assert p.returncode == -signal.SIGKILL, (p.returncode, p.stderr.read())
    starts, ends = records(home)
    assert len(starts) == 1 and len(ends) == 1
    rep = load_report().build_report(home, "2000-01-01T00:00:00Z", now=_later(), hooks_json=_HOOKS_JSON)
    assert rep["killed"] == 0 and sum(rep["ended"].values()) == 1


# --- (g), (D), (E), (H): the report --------------------------------------------------------

def _ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _plant(home: Path, rows: list, name="s-plant"):
    d = home / "logs" / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    with open(d / f"{name}.l1.jsonl", "a") as f:
        for et, when, data in rows:
            f.write(json.dumps({"ts": _ts(when), "sessionId": name, "turn": 1, "uuid": "u", "parentUuid": None,
                                "event_type": et, "tool_use_id": None, "level": 1, "data": data}) + "\n")


def _start(fid, when, flag=False):
    return ("engram.hook.start", when, {"hook_name": HOOK, "fire_id": fid, "flag_on": flag})


def _end(fid, when, outcome, flag=False, n=0):
    return ("engram.hook.fire", when, {"hook_name": HOOK, "hook_type": "PreToolUse", "fire_id": fid,
                                       "duration_ms": 5, "outcome": outcome, "nudge_count": n, "flag_on": flag})


def _hooks_json(path: Path, timeouts):
    regs = [{"matcher": "x", "hooks": [{"type": "command",
            "command": f'py "${{CLAUDE_PLUGIN_ROOT}}/hooks/{HOOK}.py"', "timeout": t}]} for t in timeouts]
    regs.append({"matcher": "y", "hooks": [{"type": "command", "command": "py other.py", "timeout": 99}]})
    path.write_text(json.dumps({"hooks": {"PreToolUse": regs}}))
    return path


def test_g_report_counts_killed_ends_and_faults(home, tmp_path):
    """Planted: ends of each outcome, an owner-flag-off failure (not a fault), two orphans
    (one older than the timeout, one younger). Exactly one killed, one in flight; fault =
    flag-on failed + flag-on budget_exhausted + killed. Mutant: orphans compared against no
    age -> two killed -> red."""
    now = datetime.now(timezone.utc)
    old, young = now - timedelta(seconds=60), now - timedelta(seconds=1)
    rows = []
    for fid, outcome, flag in [("a", "nudges", False), ("b", "empty", False), ("c", "failed", True),
                               ("d", "budget_exhausted", True), ("e", "error", False), ("f", "failed", False)]:
        rows += [_start(fid, old, flag), _end(fid, old, outcome, flag)]
    rows += [_start("orph-old", old), _start("orph-young", young)]
    _plant(home, rows)
    hj = _hooks_json(tmp_path / "hooks.json", [3])
    rep = load_report().build_report(home, "2000-01-01T00:00:00Z", now=now, hooks_json=hj)
    assert rep["state"] == "ok"
    assert rep["started"] == 8
    assert rep["ended"] == {"nudges": 1, "empty": 1, "failed": 2, "budget_exhausted": 1, "error": 1}
    assert rep["killed"] == 1 and rep["in_flight"] == 1
    assert rep["fault"] == 2 + 1  # (failed, on) + (budget_exhausted, on) + killed


def test_d_end_without_start_is_its_own_line(home, tmp_path):
    """A planted end with no start is counted on its own line: not killed, not dropped.
    Mutant: fold it into killed (or drop it) -> red."""
    now = datetime.now(timezone.utc)
    t = now - timedelta(seconds=30)
    _plant(home, [_start("s1", t), _end("s1", t, "empty"), _end("lone", t, "nudges", n=2)])
    mod = load_report()
    rep = mod.build_report(home, "2000-01-01T00:00:00Z", now=now, hooks_json=_hooks_json(tmp_path / "h.json", [3]))
    assert rep["ends_without_start"] == 1 and rep["killed"] == 0
    assert rep["ended"]["nudges"] == 0 and sum(rep["ended"].values()) == 1  # the lone end is not in the table
    assert "ends without a start: 1" in mod.format_report(rep)


def test_e_timeout_is_the_max_over_registrations_and_is_printed(home, tmp_path):
    """Three registrations (3, 7, 5) plus an unrelated hook (99): the max, 7, is used and
    printed; an orphan 6 s old is therefore NOT killed. Mutant: first registration only (3)
    -> the orphan reads killed -> red."""
    now = datetime.now(timezone.utc)
    t = now - timedelta(seconds=6)
    _plant(home, [_start("o", t)])
    mod = load_report()
    rep = mod.build_report(home, "2000-01-01T00:00:00Z", now=now, hooks_json=_hooks_json(tmp_path / "h.json", [3, 7, 5]))
    assert rep["timeout_s"] == 7 and rep["killed"] == 0 and rep["in_flight"] == 1
    assert "timeout used: 7" in mod.format_report(rep)


def test_h_named_empty_states_print_no_fault_count(home, tmp_path):
    """No log directory; no records in the window; records but no start at all: each prints
    its own named line and no fault count or zero table. Mutant: print the zero table -> red."""
    mod = load_report()
    hj = _hooks_json(tmp_path / "h.json", [3])
    now = datetime.now(timezone.utc)
    # 1: no log directory
    rep = mod.build_report(home, "2000-01-01T00:00:00Z", now=now, hooks_json=hj)
    text = mod.format_report(rep)
    assert rep["state"] == "no_log_dir" and "no log directory" in text.lower()
    # 2: a log directory, nothing of this hook inside the window
    _plant(home, [_start("old", now - timedelta(days=30))])
    rep2 = mod.build_report(home, _ts(now - timedelta(days=1)), now=now, hooks_json=hj)
    text2 = mod.format_report(rep2)
    assert rep2["state"] == "no_records" and "no records in the window" in text2.lower()
    # 3: records in the window, but no start at all
    _plant(home, [_end("x", now - timedelta(seconds=5), "empty")])
    rep3 = mod.build_report(home, _ts(now - timedelta(days=1)), now=now, hooks_json=hj)
    text3 = mod.format_report(rep3)
    assert rep3["state"] == "no_starts" and "records before the emitter, not counted" in text3
    for t in (text, text2, text3):
        assert "fault" not in t.lower() and "fires started" not in t.lower() and "killed" not in t.lower()
        assert ": 0" not in t
    assert all("fault" not in r for r in (rep, rep2, rep3))


def test_stdin_object_is_left_alone(home, monkeypatch):
    """A harness that owns sys.stdin across fires (the A6 latency arm swaps a per-thread stand-in)
    must find the same object after main(). Mutant: main() rebinds sys.stdin -> red."""
    import io
    make_store(home)
    set_config(home, flag=False)
    mod = load_hook(home, monkeypatch)
    stdin = io.StringIO(json.dumps({"session_id": "s-stdin", "tool_name": "Bash",
                                    "tool_input": {"command": NOMATCH_CMD}}))
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    _reset_emitter()
    with contextlib.suppress(SystemExit):
        mod.main()
    _reset_emitter()
    assert sys.stdin is stdin


def _since(now, seconds):
    return _ts(now - timedelta(seconds=seconds))


def test_path_line_counts_starts_by_flag(home, tmp_path):
    """`fires by path` over the starts in the window: all-direct, all-owner, mixed, and a flag_on that
    is neither true nor false on its own line. Mutant: drop the line -> red."""
    mod = load_report()
    hj = _hooks_json(tmp_path / "h.json", [3])
    now = datetime.now(timezone.utc)
    t = now - timedelta(seconds=30)
    cases = {"direct": ([False] * 3, 3, 0, 0), "owner": ([True] * 2, 0, 2, 0),
             "mixed": ([True, False, False, "yes"], 2, 1, 1)}
    for name, (flags, direct, owner, other) in cases.items():
        h = home / name
        _plant(h, [_start(f"{name}{i}", t, f) for i, f in enumerate(flags)])
        rep = mod.build_report(h, "2000-01-01T00:00:00Z", now=now, hooks_json=hj)
        assert (rep["direct"], rep["via_owner"], rep["flag_other"]) == (direct, owner, other), name
        text = mod.format_report(rep)
        assert f"fires by path: via_owner={owner} direct={direct}" in text
        assert f"flag_on neither true nor false: {other}" in text


def test_error_with_flag_on_is_a_fault_flag_off_is_not(home, tmp_path):
    """fault = (flag_on AND outcome in {failed, budget_exhausted, error}) + killed. Mutant: leave
    `error` out of the outcome set -> red."""
    mod = load_report()
    hj = _hooks_json(tmp_path / "h.json", [3])
    now = datetime.now(timezone.utc)
    t = now - timedelta(seconds=30)
    _plant(home, [_start("off", t, False), _end("off", t, "error", False), _start("on", t, True)])
    base = mod.build_report(home, "2000-01-01T00:00:00Z", now=now, hooks_json=hj)
    assert base["killed"] == 1 and base["fault"] == 1  # the open start is killed; the flag-off error adds nothing
    _plant(home, [_end("on", t, "error", True)])
    rep = mod.build_report(home, "2000-01-01T00:00:00Z", now=now, hooks_json=hj)
    assert rep["killed"] == 0 and rep["fault"] == 1  # the flag-on error is the one fault


def test_straddling_fire_is_paired_not_an_end_without_start(home, tmp_path):
    """A start 1 s before --since with its end inside the window: paired. The 'records before the
    emitter' state needs no start at or after (since - timeout). Mutant: pair from `since` -> red."""
    mod = load_report()
    hj = _hooks_json(tmp_path / "h.json", [3])
    now = datetime.now(timezone.utc)
    since = _since(now, 60)
    _plant(home, [_start("s", now - timedelta(seconds=61)), _end("s", now - timedelta(seconds=59), "empty")])
    rep = mod.build_report(home, since, now=now, hooks_json=hj)
    assert rep["state"] == "ok" and rep["ends_without_start"] == 0 and rep["ended"]["empty"] == 1
    # a start older than (since - timeout): the end is alone, and no start is in reach
    h2 = home / "far"
    _plant(h2, [_start("s", now - timedelta(seconds=100)), _end("s", now - timedelta(seconds=59), "empty")])
    assert mod.build_report(h2, since, now=now, hooks_json=hj)["state"] == "no_starts"


MALFORMED = ["[]", "null", '"x"', "{", ""]


@pytest.mark.parametrize("raw", MALFORMED)
def test_malformed_payload_still_leaves_one_start_and_one_end(raw, home, monkeypatch):
    """A malformed or non-object payload must not skip the emitter: exactly one start and one end.
    Mutant: the session-id parse back inside the emitter's try -> no records -> red."""
    import io
    make_store(home)
    set_config(home, flag=False)
    mod = load_hook(home, monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    _reset_emitter()
    try:
        mod.main()
    except BaseException:  # the hook's existing handling of such input is not under test here
        pass
    _reset_emitter()
    starts, ends = records(home)
    assert len(starts) == 1 and len(ends) == 1
    assert starts[0]["fire_id"] == ends[0]["fire_id"] and ends[0]["outcome"] in OUTCOMES
    if raw in ("[]", "null", '"x"'):
        assert ends[0]["outcome"] == "error"


def test_naive_since_is_utc_not_local(monkeypatch):
    """A --since with no offset is UTC. Under a non-UTC TZ, '2026-01-01T00:00:00' is 00:00Z.
    Mutant: a naive timestamp read as local time -> red."""
    if not hasattr(time, "tzset"):
        pytest.skip("no tzset")
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    try:
        got = load_report()._parse_ts("2026-01-01T00:00:00")
    finally:
        monkeypatch.undo()
        time.tzset()
    assert got == datetime(2026, 1, 1, tzinfo=timezone.utc)


class _FakeEmitter:
    def __init__(self):
        self.sent = []

    def emit(self, **kw):
        self.sent.append(kw["data"])


def _outcome(monkeypatch, *, error=False, nudges=0, failure=None, loader=False):
    mod = load_hook_plain(monkeypatch)
    em = _FakeEmitter()
    mod._FIRE = {"emitter": em, "id": "x", "flag_on": True, "t0": time.perf_counter(), "nudges": nudges, "error": error}
    mod._OWNER_RUN = {"failure": failure} if failure is not None else {}
    monkeypatch.setattr(mod, "LOADER_FAILURES", [{"loader": "l"}] if loader else [])
    mod._fire_end(mod._FIRE)
    return em.sent[0]["outcome"]


def load_hook_plain(monkeypatch):
    home = Path(tempfile.mkdtemp(prefix="tfr-p-"))
    monkeypatch.setenv("ENGRAM_HOME", str(home))
    spec = importlib.util.spec_from_file_location("tripwire_hook_prec", str(_HOOK_PATH))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_outcome_precedence_error_budget_failed_nudges_empty(monkeypatch):
    """A fire that is two things reads the higher one: error > budget_exhausted > failed > nudges >
    empty, one pair per cell. Mutant: nudges ahead of error/failed -> red."""
    budget = {"kind": "budget_exhausted"}
    other = {"kind": "unavailable"}
    assert _outcome(monkeypatch, error=True, failure=budget, nudges=2) == "error"
    assert _outcome(monkeypatch, failure=budget, loader=True, nudges=2) == "budget_exhausted"
    assert _outcome(monkeypatch, failure=other, nudges=2) == "failed"
    assert _outcome(monkeypatch, loader=True, nudges=2) == "failed"
    assert _outcome(monkeypatch, nudges=2) == "nudges"
    assert _outcome(monkeypatch) == "empty"


def test_deny_counts_as_one_nudge(home, monkeypatch):
    """A blocking deny surfaced a lesson: outcome nudges, nudge_count 1. Mutant: no count on the
    deny path -> empty/0 -> red."""
    _, run = fire(home, monkeypatch, "echo tripwirepat blockpat zebrafoo")
    assert run.denied
    _, ends = records(home)
    assert (ends[0]["outcome"], ends[0]["nudge_count"]) == ("nudges", 1)


def test_per_fire_state_is_reset_after_every_fire(home, monkeypatch):
    """After main() the per-fire module state is cleared. Mutant: leave _FIRE_RAW / _FIRE_FLAG /
    _FIRE set -> the next fire could see this one's payload or flag -> red."""
    mod, _ = fire(home, monkeypatch, MATCH_CMD)
    assert (mod._FIRE, mod._FIRE_FLAG, mod._FIRE_RAW) == (None, None, None)
