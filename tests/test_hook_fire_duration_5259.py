"""Per-fire start and fire records of the surface hook and the user-identity hook (#5259, part of #2652).

Written BEFORE the implementation. Contract (the issue owners'; each cell names the mutant that must
turn it red):

  * ONE `engram.hook.start` when the hook begins (after the flag read and the emitter init at the top of
    main()), and EXACTLY ONE `engram.hook.fire` on every exit the process itself reaches: normal, owner
    refusal / failure, early return (empty prompt, "/" or "!" prompt, no people), unparseable stdin, an
    exit by sys.exit(n), and an escaping exception (which still propagates; exit_code 1). A harness kill
    leaves a start with no fire: that is the countable kill the v0.6.0 speed measurement (M2) needs.
  * Closed key sets. start: {hook_name, fire_id, flag_on}; fire: {hook_name, hook_type, fire_id,
    duration_ms, exit_code, flag_on}; the surface hook adds write_flag_on to both. No prompt, node or
    person content, no stdout_bytes / stderr_bytes / outcome. fire_id is shared by the start and the fire
    of one fire and differs between fires.
  * Flag off still writes both records (flag_on false). flag_on is the READS flag; write_flag_on is the
    surface hook's writes flag; both are read once per fire, only through engramd_owner_flags.flag_on.
  * exit_code: 0 normally; the SystemExit code on sys.exit(n) (None counts as 0; a non-int, non-None code
    is 1, as the interpreter exits); 1 when an exception escapes.
  * Fail-soft: an emitter that cannot be imported, cannot init, or raises on emit changes nothing the hook
    prints, its exit code, or an escaping exception. stdin is read ONCE per fire and sys.stdin itself is
    left alone.

The Stop hook (src/engram/hooks/claude/engram-stop-hook.py) joins under the same contract (scope addition
of the contract's reviewer): its existing end-of-main `engram.hook.fire` row keeps every field it has
(hook_name, hook_type "Stop", duration_ms, exit_code, stdout_bytes, stderr_bytes) and gains fire_id and
flag_on; the emit moves into a finally so a muted fire, an idle-suppressed fire and an owner-failure
report write the row too, and a nudging fire writes ONE row; nothing new reaches stdout. flag_on is
stop_reads_via_owner. A fire's duration covers the flagged maturity read where it happens.

Mutants (M1..M21 of the issue) are named in each docstring; the full table is in the PR report.
"""
from __future__ import annotations

import contextlib
import io
import importlib.util
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import types
import copy
from pathlib import Path
from unittest.mock import patch

import pytest

from _fake_owner import FakeOwner
from test_surface_owner_read_3821 import daemon_result, make_surface_store, PROMPT as SURFACE_PROMPT
from test_tripwire_owner_read_3665 import _add
from test_stop_hook_owner_read_3664 import make_store as stop_make_store, set_config as stop_set_config
from test_user_identity_owner_read_3197 import ALICE, BOB, make_real_store, meta

REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_ENGRAM = str(REPO_ROOT / "src" / "engram")
_HOOKS = REPO_ROOT / "src" / "engram" / "hooks" / "claude"
_UI_PATH = _HOOKS / "engram-user-identity-hook.py"
_SF_PATH = _HOOKS / "engram-surface-hook.py"
_STOP_PATH = _HOOKS / "engram-stop-hook.py"

from _copied_store import copied_store  # noqa: E402,F401

pytestmark = pytest.mark.usefixtures("isolate_hook_loads", "copied_store")

SID = "s-5259"
HEX32 = re.compile(r"^[0-9a-f]{32}$")
CANARIES = ("Canary5259Prompt", "Canary5259Name", "Canary5259Desc", "Canary5259Person", "Canary5259Role",
            "Canary5259Body")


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
    d = Path(tempfile.mkdtemp(prefix="hfd-"))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _reset_emitter():
    m = sys.modules.get("engram_log_emitter")
    if m is not None:
        m._EMITTER_INSTANCE = None


def _log_files(home: Path):
    d = home / "logs" / "sessions"
    return sorted(d.glob("*.l1.jsonl")) if d.is_dir() else []


def _events(home: Path) -> list:
    out = []
    for p in _log_files(home):
        for line in p.read_text().splitlines():
            if line.strip():
                out.append(json.loads(line))
    return out


def records(home: Path, hook_name: str):
    """(starts, fires): the data dicts of this hook's two event types, in file order."""
    ev = [e for e in _events(home) if (e.get("data") or {}).get("hook_name") == hook_name]
    return ([e["data"] for e in ev if e["event_type"] == "engram.hook.start"],
            [e["data"] for e in ev if e["event_type"] == "engram.hook.fire"])


def hook_event_lines(home: Path) -> str:
    """The raw text of every start/fire line of any hook (a whole-line search, not a parsed one)."""
    out = []
    for p in _log_files(home):
        for line in p.read_text().splitlines():
            if '"engram.hook.start"' in line or '"engram.hook.fire"' in line:
                out.append(line)
    return "\n".join(out)


class Res:
    def __init__(self, stdout, stderr, exc):
        self.stdout, self.stderr, self.exc = stdout, stderr, exc

    @property
    def code(self):
        if isinstance(self.exc, SystemExit):
            return self.exc.code
        return None


def ended_ok(res: Res) -> bool:
    """The fire ended the way a healthy one does: it returned, or exited 0."""
    return res.exc is None or (isinstance(res.exc, SystemExit) and res.exc.code in (0, None))


def run_hook(mod, raw: str) -> Res:
    out, err = io.StringIO(), io.StringIO()
    exc = None
    with patch("sys.stdin", io.StringIO(raw)), patch("sys.stdout", out), patch("sys.stderr", err):
        try:
            mod.main()
        except BaseException as e:  # noqa: BLE001 -- the exit / crash is part of the behaviour under test
            exc = e
    return Res(out.getvalue(), err.getvalue(), exc)


def outcome(res: Res, *homes: Path):
    """What a caller can observe of an exit: the printed bytes (a home path in them reads as <H>) and how
    it ended."""
    e = res.exc
    out = res.stdout
    for h in homes:
        out = out.replace(str(h), "<H>")
    # #5193, #5565: the surface hook's loud line carries three real elapsed figures (owner time used, wall time
    # since the hook started, and E of `failed E ms into the B ms fire budget`); they differ between two real
    # fires, so the first two read as <clocks> and E alone as <E> here.
    out = re.sub(r"owner time used \d+ ms, wall \d+ ms since hook start", "<clocks>", out)
    out = re.sub(r"(; failed )\d+( ms into the \d+ ms fire budget)", r"\1<E>\2", out)
    return (out, None if e is None else (type(e).__name__, e.code if isinstance(e, SystemExit) else str(e)))


# --- the two hooks, behind one adapter --------------------------------------------------------

def _person_rows(people):
    return [{"id": p[0], "claim": p[1], "logical_chain": p[2], "metadata": p[3]} for p in people]


CANARY_PERSON = ("pn_0099", "Canary5259Person", "Canary5259Desc profile line",
                 meta("Canary5259Name", ["c5259"], "Canary5259Role"))


class UI:
    name = "user-identity"
    hook_name = "engram-user-identity-hook"
    path = _UI_PATH
    write_flag = False
    normal_prompt = "Alice: hello there"
    canary_prompt = "Canary5259Name: Canary5259Prompt hello"
    early_codes = {"empty": 0, "slash": 0, "bang": 0, "badstdin": 0}
    people = [ALICE, BOB]

    def prepare(self, home, mp, reads=False, writes=False, people=None, canary=False):
        people = list(self.people if people is None else people)
        if canary:
            people.append(CANARY_PERSON)
        make_real_store(home, people)
        (home / "config.json").write_text(json.dumps({"engramd": {"user_identity_reads_via_owner": reads}}))
        mp.setenv("ENGRAM_HOME", str(home))
        mp.delenv("ENGRAM_RUNTIME_DIR", raising=False)
        spec = importlib.util.spec_from_file_location("engram_user_identity_hook_5259", str(self.path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod._people_for_seam = _person_rows(people)
        return mod

    def raw(self, prompt, sid=SID):
        return json.dumps({"prompt": prompt, "session_id": sid, "transcript_path": ""})

    @contextlib.contextmanager
    def owner_answers(self, home, mod, mp):
        rows = mod._people_for_seam
        mp.setattr(mod, "read_people_via_owner", lambda: (rows, None))
        yield

    def refusal_seam(self, mod, mp):
        """The owner REFUSES: the loud block, exit 0 (the same path as an owner that is down)."""
        block = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                        "additionalContext": "[ENGRAM: the engramd owner REFUSED the read]"}}
        mp.setattr(mod, "read_people_via_owner", lambda: (None, block))

    def slow(self, mod, mp, seconds):
        rows = mod._people_for_seam

        def slow_people(*a, **k):
            time.sleep(seconds)
            return list(rows)
        mp.setattr(mod, "get_person_nodes", slow_people)
        mp.setattr(mod, "read_people_via_owner", lambda: (slow_people(), None))

    def exit_seam(self, mod, mp, code):
        def go(*a, **k):
            raise SystemExit(code)
        mp.setattr(mod, "detect_speaker", go)

    def boom(self, mod, mp):
        def go(*a, **k):
            raise RuntimeError("boom-5259")
        mp.setattr(mod, "detect_speaker", go)

    def block_child(self):
        return "m.get_person_nodes = lambda: time.sleep(120)"


class SF:
    name = "surface"
    hook_name = "engram-surface-hook"
    path = _SF_PATH
    write_flag = True
    normal_prompt = SURFACE_PROMPT
    canary_prompt = "please check Canary5259Prompt handling of the common baseline filler text in this repository"
    early_codes = {"empty": 0, "slash": 0, "bang": 0, "badstdin": 1}

    def prepare(self, home, mp, reads=False, writes=False, people=None, canary=False):
        make_surface_store(home)
        if canary:
            conn = sqlite3.connect(str(home / "knowledge.db"))
            _add(conn, "ob_0123", "observation", "Canary5259Body claim text")
            _add(conn, "pn_0099", "person", "Canary5259Person", {"special_moment_cursor": 0})
            conn.commit()
            conn.close()
        (home / "config.json").write_text(json.dumps(
            {"engramd": {"surface_reads_via_owner": reads, "surface_writes_via_owner": writes}}))
        mp.setenv("ENGRAM_HOME", str(home))
        (home / "h").mkdir(exist_ok=True)
        mp.setenv("HOME", str(home / "h"))
        mp.delenv("ENGRAM_RUNTIME_DIR", raising=False)
        mp.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
        spec = importlib.util.spec_from_file_location("engram_surface_hook_5259", str(self.path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        result = daemon_result(False)
        if canary:
            result["top_claims"].insert(0, {"id": "ob_0123", "type": "observation_factual",
                                            "claim": "Canary5259Body claim text", "confidence": 0.85,
                                            "recall_summary": "Canary5259Body summary", "recall_keywords": ["kw"],
                                            "created_ago": "1h ago"})
            result["matched_ids"].append("ob_0123")
            result["match_count"] += 1
            result["matched_meta"].append({"id": "ob_0123", "type": "observation_factual", "recall_keywords": ["kw"]})
        mod.query_daemon = lambda *a, **k: copy.deepcopy(result)
        mod._check_mcp_write_tool_marker = lambda h: (True, None)
        mod.write_telemetry_record = lambda *a, **k: None
        return mod

    def raw(self, prompt, sid=SID):
        return json.dumps({"prompt": prompt, "session_id": sid, "transcript_path": ""})

    @contextlib.contextmanager
    def owner_answers(self, home, mod, mp):
        with FakeOwner(home):
            yield

    def refusal_seam(self, mod, mp):
        """Flag on and no owner process: the hook's own owner-unavailable notice (the refusal)."""

    def slow(self, mod, mp, seconds):
        result = daemon_result(False)

        def slow_daemon(*a, **k):
            time.sleep(seconds)
            return copy.deepcopy(result)
        mp.setattr(mod, "query_daemon", slow_daemon)

    def exit_seam(self, mod, mp, code):
        def go(*a, **k):
            raise SystemExit(code)
        mp.setattr(mod, "read_prompt_counter", go)

    def boom(self, mod, mp):
        def go(*a, **k):
            raise RuntimeError("boom-5259")
        mp.setattr(mod, "read_prompt_counter", go)

    def block_child(self):
        return "m.query_daemon = lambda *a, **k: time.sleep(120)"


ADAPTERS = [UI(), SF()]
BOTH = pytest.mark.parametrize("A", ADAPTERS, ids=[a.name for a in ADAPTERS])


def start_keys(A):
    return {"hook_name", "fire_id", "flag_on"} | ({"write_flag_on"} if A.write_flag else set())


def fire_keys(A):
    return {"hook_name", "hook_type", "fire_id", "duration_ms", "exit_code", "flag_on"} | (
        {"write_flag_on"} if A.write_flag else set())


def fire(A, home, mp, *, reads=False, writes=False, prompt=None, raw=None, owner=False, arrange=None,
         canary=False, people=None, sid=SID):
    """One main() in `home`. Returns (mod, Res). `owner`: an answering owner for the flag-on read."""
    mod = A.prepare(home, mp, reads=reads, writes=writes, people=people, canary=canary)
    if arrange:
        arrange(mod, mp)
    _reset_emitter()
    payload = raw if raw is not None else A.raw(A.normal_prompt if prompt is None else prompt, sid=sid)
    cm = A.owner_answers(home, mod, mp) if owner else contextlib.nullcontext()
    with cm:
        res = run_hook(mod, payload)
    _reset_emitter()
    return mod, res


def one_pair(A, home):
    starts, fires = records(home, A.hook_name)
    assert len(starts) == 1 and len(fires) == 1, (starts, fires)
    return starts[0], fires[0]


# --- normal fire, flag off: the closed key sets ------------------------------------------------

@BOTH
def test_normal_fire_flag_off_writes_one_closed_pair(A, home, monkeypatch):
    """Flag off still writes the pair: exactly the declared keys, flag_on False (surface also
    write_flag_on False), hook_type UserPromptSubmit, a plain int duration >= 0, exit_code 0, one shared
    hex fire_id, the start before the fire. Mutants: M12 (no start) / M1-M3 are red elsewhere; M4 flag_on
    hard-coded False is red in the flag-on cells; M7/M16 (a prompt snippet), a stdout_bytes key, or an
    `outcome` key -> the key-set assertion is red."""
    _, res = fire(A, home, monkeypatch)
    assert ended_ok(res), res.exc
    s, f = one_pair(A, home)
    assert set(s) == start_keys(A) and set(f) == fire_keys(A)
    assert s["hook_name"] == f["hook_name"] == A.hook_name and f["hook_type"] == "UserPromptSubmit"
    assert type(f["duration_ms"]) is int and f["duration_ms"] >= 0
    assert type(f["exit_code"]) is int and f["exit_code"] == 0
    assert s["flag_on"] is False and f["flag_on"] is False
    if A.write_flag:
        assert s["write_flag_on"] is False and f["write_flag_on"] is False
    assert HEX32.match(s["fire_id"]) and s["fire_id"] == f["fire_id"]
    kinds = [e["event_type"] for e in _events(home) if (e.get("data") or {}).get("hook_name") == A.hook_name]
    assert kinds == ["engram.hook.start", "engram.hook.fire"]


# --- flag state ---------------------------------------------------------------------------------

@BOTH
def test_flag_on_owner_answering_records_flag_true_in_both_records(A, home, monkeypatch):
    """The owner answers with the reads flag on: one pair, flag_on True in the start AND the fire.
    Mutants: M4 flag_on hard-coded False -> red; the start read before the fire's flag differs -> red."""
    _, res = fire(A, home, monkeypatch, reads=True, owner=True)
    assert ended_ok(res), (res.exc, res.stderr)
    s, f = one_pair(A, home)
    assert s["flag_on"] is True and f["flag_on"] is True
    assert s["flag_on"] == f["flag_on"]


@pytest.mark.parametrize("reads,writes", [(False, False), (True, False), (False, True), (True, True)])
def test_surface_two_flags_are_recorded_independently(reads, writes, home, monkeypatch):
    """Reads alone, writes alone, both, neither: flag_on tracks the reads flag and write_flag_on the
    writes flag, in both records. Mutants: M5 write_flag_on copied from the reads flag -> red on the
    (True, False) and (False, True) rows; M4 -> red on the reads rows."""
    _, res = fire(SF(), home, monkeypatch, reads=reads, writes=writes)
    assert isinstance(res.exc, SystemExit), res.exc
    s, f = one_pair(SF(), home)
    for rec in (s, f):
        assert rec["flag_on"] is reads and rec["write_flag_on"] is writes


@BOTH
def test_the_flag_is_read_once_per_fire_and_only_through_flag_on(A, home, monkeypatch):
    """The records carry the flag as engramd_owner_flags.flag_on answered it: a stub that returns True
    for the hook's own key (and records every key it was asked) turns flag_on True; no other route is
    read. Mutant: reading config.json by another route (here the stub is bypassed) -> the stub's answer
    is not what the record says -> red."""
    mod = A.prepare(home, monkeypatch, reads=False, writes=False)
    asked = []

    def flag_on(key, path):
        asked.append(key)
        return key in ("surface_reads_via_owner", "user_identity_reads_via_owner")

    monkeypatch.setattr(mod, "_import_owner_flags", lambda: types.SimpleNamespace(flag_on=flag_on))
    A.refusal_seam(mod, monkeypatch)
    _reset_emitter()
    run_hook(mod, A.raw(A.normal_prompt))
    _reset_emitter()
    s, f = one_pair(A, home)
    assert s["flag_on"] is True and f["flag_on"] is True
    if A.write_flag:
        assert s["write_flag_on"] is False and f["write_flag_on"] is False
    assert asked and set(asked) <= {"surface_reads_via_owner", "surface_writes_via_owner",
                                    "user_identity_reads_via_owner"}


# --- refusal / owner failure ----------------------------------------------------------------------

@BOTH
def test_refusal_with_the_flag_on_writes_the_pair_and_leaves_stdout_unchanged(A, home, monkeypatch):
    """The owner is down (no owner process): the hook prints its loud block and exits 0, and the pair is
    written with flag_on True. The stdout is the same as with the emitter disabled. Mutants: M1 (emit only
    on normal return, no finally) and M2 (skip the emit on the refusal exit) -> THIS cell red while the
    normal-path cell stays green."""
    on_home = _fresh(home, "on")
    _, res = fire(A, on_home, monkeypatch, reads=True)
    assert ended_ok(res), (res.exc, res.stderr)
    s, f = one_pair(A, on_home)
    assert s["flag_on"] is True and f["flag_on"] is True and f["exit_code"] == 0
    assert ("UNAVAILABLE" in res.stdout) if A is ADAPTERS[0] else ("could NOT be read" in res.stdout)
    # byte-identical to the same fire with the emitter disabled
    import engram_log_emitter as el
    base_home = _fresh(home, "base")
    monkeypatch.setattr(el.Emitter, "init", classmethod(lambda cls, *a, **k: None))
    _, base = fire(A, base_home, monkeypatch, reads=True)
    assert outcome(res, on_home) == outcome(base, base_home)


@BOTH
def test_refusal_returned_by_the_owner_seam_writes_the_pair(A, home, monkeypatch):
    """A refusal the hook itself reports (user-identity: read_people_via_owner returns the failure
    block; surface: no owner): one pair, flag_on True, exit 0. Mutants: M1, M2 -> red."""
    _, res = fire(A, home, monkeypatch, reads=True, arrange=A.refusal_seam)
    assert ended_ok(res), res.exc
    s, f = one_pair(A, home)
    assert s["flag_on"] is True and f["flag_on"] is True and f["exit_code"] == 0


# --- every early exit ----------------------------------------------------------------------------------

EARLY = {
    "empty": lambda A: A.raw(""),
    "slash": lambda A: A.raw("/clear"),
    "bang": lambda A: A.raw("!ls"),
    "badstdin": lambda A: "{not json",
}


@BOTH
@pytest.mark.parametrize("which", list(EARLY))
def test_every_early_exit_writes_one_pair_with_the_hooks_own_exit_code(A, which, home, monkeypatch):
    """Empty prompt, "/" prompt, "!" prompt, unparseable stdin: one start and one fire each; exit_code is
    what the hook exits with (surface: 1 on unparseable stdin; user-identity prints {} and exits 0) and
    the process exit code is unchanged. Mutants: M3 (skip the emit on the early returns) and M1 -> red;
    M8 (the finally swallows the SystemExit) -> the process-exit assertion is red."""
    _, res = fire(A, home, monkeypatch, raw=EARLY[which](A))
    want = A.early_codes[which]
    assert isinstance(res.exc, SystemExit) and res.code == want, (res.exc, res.code)
    s, f = one_pair(A, home)
    assert f["exit_code"] == want and type(f["exit_code"]) is int
    assert s["fire_id"] == f["fire_id"]


@BOTH
def test_an_early_exit_with_the_flag_on_records_the_flag(A, home, monkeypatch):
    """The flag state is the fire's own even on a path that leaves before the hook used it: a "/" prompt
    with the reads flag on records flag_on True in both records. Mutants: M4; a flag resolved only on the
    normal path (False on early exits) -> red."""
    _, res = fire(A, home, monkeypatch, reads=True, prompt="/clear")
    assert ended_ok(res)
    s, f = one_pair(A, home)
    assert s["flag_on"] is True and f["flag_on"] is True


def test_user_identity_no_people_writes_one_pair(home, monkeypatch):
    """A store with no person nodes: the hook prints {} and exits 0; one pair. Mutants: M3, M1 -> red."""
    A = UI()
    _, res = fire(A, home, monkeypatch, people=[])
    assert ended_ok(res) and json.loads(res.stdout) == {}
    s, f = one_pair(A, home)
    assert f["exit_code"] == 0 and f["flag_on"] is False


# --- exit codes ----------------------------------------------------------------------------------------------

@BOTH
@pytest.mark.parametrize("code,want", [(None, 0), (7, 7), ("a message", 1)], ids=["none", "seven", "string"])
def test_exit_code_is_the_systemexit_code_and_the_exit_is_unchanged(A, code, want, home, monkeypatch):
    """sys.exit(n) mid-hook: exit_code is n (None -> 0; a string code is 1, as the interpreter exits) and
    the SystemExit that leaves main() carries the ORIGINAL code. Mutants: M8 (the finally swallows or
    rewrites the SystemExit) -> the propagated code assertion is red; exit_code fixed 0 -> the 7 row red."""
    _, res = fire(A, home, monkeypatch, arrange=lambda m, mp: A.exit_seam(m, mp, code))
    assert isinstance(res.exc, SystemExit) and res.exc.code == code, res.exc
    _, f = one_pair(A, home)
    assert f["exit_code"] == want and type(f["exit_code"]) is int


@BOTH
def test_an_escaping_exception_propagates_and_is_exit_code_1(A, home, monkeypatch):
    """An exception injected after the flags: it still escapes main() (same type and message), and the
    pair says exit_code 1. Mutants: M9 (an emit exception propagates) -> red in the fail-soft cell; a
    `finally` that swallows the exception -> res.exc is None -> red; M1 -> no fire record -> red."""
    _, res = fire(A, home, monkeypatch, arrange=A.boom)
    assert type(res.exc) is RuntimeError and str(res.exc) == "boom-5259", res.exc
    s, f = one_pair(A, home)
    assert f["exit_code"] == 1 and s["fire_id"] == f["fire_id"]


# --- duration ------------------------------------------------------------------------------------------------

@BOTH
def test_duration_is_real_and_measured_from_the_start_of_main(A, home, monkeypatch):
    """A 60 ms stall inside the fire: duration_ms >= 50 (and well under a second). Mutants: M6 (duration
    fixed 0) -> red; the clock read at the emit instead of the start -> ~0 -> red."""
    _, res = fire(A, home, monkeypatch, arrange=lambda m, mp: A.slow(m, mp, 0.06))
    assert ended_ok(res), res.exc
    _, f = one_pair(A, home)
    assert 50 <= f["duration_ms"] < 3000, f["duration_ms"]


# --- no content ----------------------------------------------------------------------------------------------

@BOTH
@pytest.mark.parametrize("reads", [False, True], ids=["flag-off", "refusal"])
def test_no_prompt_or_node_content_in_either_record(A, reads, home, monkeypatch):
    """A canary in the prompt, a person node's name and description, and a node body appears in the
    stdout (so the run is live) but nowhere in the start or fire lines; the key sets are closed.
    Mutants: M7 / M16 (a prompt snippet in the data) -> red; any node text in the data -> red."""
    _, res = fire(A, home, monkeypatch, reads=reads, prompt=A.canary_prompt, canary=True)
    assert ended_ok(res), res.exc
    if not reads:
        assert "Canary5259" in res.stdout, "anti-vacuity: the canary must be live in the run"
    lines = hook_event_lines(home)
    assert lines.count("\n") >= 1  # at least a start and a fire
    for c in CANARIES:
        assert c not in lines, c
    s, f = one_pair(A, home)
    assert set(s) == start_keys(A) and set(f) == fire_keys(A)


# --- fail-soft -----------------------------------------------------------------------------------------------

def _fresh(root: Path, name: str) -> Path:
    h = root / name
    h.mkdir()
    return h


def _emitter_variants(monkeypatch):
    import engram_log_emitter as el
    orig_emit = el.Emitter.emit

    def init_raises(m, mp):
        mp.setattr(el.Emitter, "init", classmethod(lambda cls, *a, **k: (_ for _ in ()).throw(OSError("x"))))

    def emit_raises(m, mp):
        # Only the two hook records raise: the surface hook's own pre-existing emit sites do not guard
        # against an emit() that raises (the real one never does), and that is not under test here.
        def emit(self, *a, **k):
            if (k.get("event_type") or (a[0] if a else "")) in ("engram.hook.start", "engram.hook.fire"):
                raise RuntimeError("x")
            return orig_emit(self, *a, **k)
        mp.setattr(el.Emitter, "emit", emit)

    def start_emit_raises(m, mp):
        def emit(self, *a, **k):
            if (k.get("event_type") or (a[0] if a else "")) == "engram.hook.start":
                raise RuntimeError("x")
            return orig_emit(self, *a, **k)
        mp.setattr(el.Emitter, "emit", emit)

    def import_raises(m, mp):
        mp.setitem(sys.modules, "engram_log_emitter", None)

    return {"init": init_raises, "emit": emit_raises, "start-emit": start_emit_raises, "import": import_raises}


@BOTH
@pytest.mark.parametrize("variant", ["init", "emit", "start-emit", "import"])
@pytest.mark.parametrize("mode", ["normal", "refusal", "exit", "crash"])
def test_a_failing_emitter_changes_nothing_the_hook_does(A, variant, mode, home, monkeypatch):
    """Emitter import raising, Emitter.init raising, emit raising (both records, or only the start): the
    hook's stdout and its exit (the SystemExit code, or the escaping exception) equal the run with a
    healthy emitter, and nothing new escapes. Mutants: M9 (an emit exception propagates) -> red; M8 -> the
    exit differs -> red. (start-emit raising only: the fire is still written, asserted below.)"""
    import engram_log_emitter  # noqa: F401 -- imported before the patch so the hook sees the same module
    arrange_for = {
        "normal": lambda m, mp: None,
        "refusal": A.refusal_seam,
        "exit": lambda m, mp: A.exit_seam(m, mp, 3),
        "crash": A.boom,
    }[mode]
    reads = mode == "refusal"
    _, healthy = fire(A, _fresh(home, "healthy"), monkeypatch, reads=reads, arrange=arrange_for)
    broken_arrange = _emitter_variants(monkeypatch)[variant]

    def both(m, mp):
        arrange_for(m, mp)
        broken_arrange(m, mp)

    broken_home = _fresh(home, "broken")
    _, broken = fire(A, broken_home, monkeypatch, reads=reads, arrange=both)
    assert outcome(broken) == outcome(healthy), (outcome(broken), outcome(healthy))
    if variant == "start-emit":
        starts, fires = records(broken_home, A.hook_name)
        assert starts == [] and len(fires) == 1


# --- what outcome() compares in the loud line (#5565) ----------------------------------------------------------

def _loud_fire(monkeypatch, elapsed_ms, *, bound_s=0.37, budget_s=3.0, reason="timeout") -> Res:
    """A Res whose stdout carries the surface hook's loud line, its `bound` and `failed ... fire budget`
    clauses written by the real formatter. No clock: every figure is given."""
    monkeypatch.syspath_prepend(str(_HOOKS))
    from _hooklib import owner_bound_elapsed_text
    clause = owner_bound_elapsed_text(types.SimpleNamespace(bound=bound_s), elapsed_ms, budget_s)
    line = (f"the engramd owner read failed at search (unavailable, reason: {reason}{clause}; "
            f"owner time used 4 ms, wall 9 ms since hook start). ")
    return Res(json.dumps({"additionalContext": line}), "", None)


@pytest.mark.parametrize("first,second", [(0, 1), (9, 1250)])
def test_outcome_ignores_the_elapsed_figure_of_the_fire_budget_clause(first, second, monkeypatch):
    """Two fires that differ only in E of `failed E ms into the B ms fire budget` are the same outcome.
    Mutant: E left unmasked -> red."""
    a, b = _loud_fire(monkeypatch, first), _loud_fire(monkeypatch, second)
    assert a.stdout != b.stdout, "the formatter must print E, or this cell shows nothing"
    assert outcome(a) == outcome(b)


@pytest.mark.parametrize("change", [{"budget_s": 2.0}, {"bound_s": 0.5}, {"reason": "refused"},
                                    {"elapsed_ms": None}], ids=["budget", "bound", "reason", "no-clause"])
def test_outcome_still_compares_the_rest_of_the_fire_budget_clause(change, monkeypatch):
    """The budget B, the `bound N ms` figure, the reason words and whether the elapsed clause is there at
    all each make a different outcome. Mutants: a mask that swallows B -> the budget cell red; one that
    removes the whole clause -> the budget and no-clause cells red."""
    args = {"elapsed_ms": 1, **change}
    assert outcome(_loud_fire(monkeypatch, 1)) != outcome(_loud_fire(monkeypatch, **args))


# --- one row per fire --------------------------------------------------------------------------------------

@BOTH
def test_two_fires_in_one_process_give_two_distinct_pairs_with_fresh_state(A, home, monkeypatch):
    """Two main() calls in one process (the existing suites do this): two distinct fire_ids, two pairs,
    each start paired with its own fire in order; the second fire is not timed from the first's start.
    The first fire stalls 80 ms, and the second's recorded duration must fit inside the measured length of
    its own call: timed from the first's start it would record at least 80 ms more than its own time.
    Mutants: M10 (per-fire state not reset: the second fire reuses the first's t0 or id) -> red; M11 (a
    second emit per fire) -> red; M15 (two starts) -> red."""
    mod = A.prepare(home, monkeypatch)
    A.slow(mod, monkeypatch, 0.08)
    _reset_emitter()
    r1 = run_hook(mod, A.raw(A.normal_prompt))
    A.slow(mod, monkeypatch, 0.0)
    began = time.perf_counter()
    r2 = run_hook(mod, A.raw(A.normal_prompt))
    second_ms = (time.perf_counter() - began) * 1000
    _reset_emitter()
    assert ended_ok(r1) and ended_ok(r2), (r1.exc, r2.exc)
    kinds = [(e["event_type"], e["data"]["fire_id"]) for e in _events(home)
             if (e.get("data") or {}).get("hook_name") == A.hook_name]
    assert len(kinds) == 4 and kinds[0][0] == kinds[2][0] == "engram.hook.start"
    assert kinds[0][1] == kinds[1][1] and kinds[2][1] == kinds[3][1] and kinds[0][1] != kinds[2][1]
    _, fires = records(home, A.hook_name)
    assert fires[0]["duration_ms"] >= 70 and fires[1]["duration_ms"] <= second_ms, (
        [f["duration_ms"] for f in fires], second_ms)


@BOTH
def test_per_fire_state_does_not_leak_into_a_later_direct_call(A, home, monkeypatch):
    """After a fire, a later call of the hook's body reads ITS stdin, not the previous fire's text, and
    leaves no record state behind. Mutants: M10 (the pre-read stdin text or the fire state not cleared in
    the finally) -> the second body run parses the first payload -> red."""
    mod = A.prepare(home, monkeypatch)
    _reset_emitter()
    run_hook(mod, A.raw(A.normal_prompt))
    _reset_emitter()
    other = A.raw("/clear")
    out = io.StringIO()
    with patch("sys.stdin", io.StringIO(other)), patch("sys.stdout", out):
        with pytest.raises(SystemExit):
            mod._main_impl()
    # the "/clear" payload exits through the slash-prompt branch with `{}`; the first payload would not
    assert json.loads(out.getvalue().strip().splitlines()[-1]) == {}


@BOTH
def test_rows_of_other_hooks_are_not_counted_as_this_hooks(A, home, monkeypatch):
    """Both hooks fire into one home and one session: each hook's records() sees exactly its own pair.
    Mutant: a wrong or constant hook_name -> red."""
    other = SF() if A is ADAPTERS[0] else UI()
    h = home
    fire(other, h, monkeypatch)
    _reset_emitter()
    A.prepare  # noqa: B018 -- documents the order: the second hook loads into the same home below
    mod = A.prepare(_fresh(home, "second"), monkeypatch)
    # same session log: point the second hook at the first home's store/config/log
    monkeypatch.setenv("ENGRAM_HOME", str(h))
    _reset_emitter()
    res = run_hook(load_again(A, monkeypatch), A.raw(A.normal_prompt))
    _reset_emitter()
    assert ended_ok(res) or res.code == 1
    mine = records(h, A.hook_name)
    theirs = records(h, other.hook_name)
    assert len(mine[0]) == 1 and len(mine[1]) == 1 and len(theirs[0]) == 1 and len(theirs[1]) == 1
    assert mine[0][0]["fire_id"] != theirs[0][0]["fire_id"]


def load_again(A, mp):
    spec = importlib.util.spec_from_file_location("engram_hook_again_5259", str(A.path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if A.write_flag:
        mod.query_daemon = lambda *a, **k: copy.deepcopy(daemon_result(False))
        mod._check_mcp_write_tool_marker = lambda h: (True, None)
        mod.write_telemetry_record = lambda *a, **k: None
    return mod


# --- the stdout differential --------------------------------------------------------------------------------

@BOTH
@pytest.mark.parametrize("mode", ["normal", "refusal"])
def test_stdout_is_byte_identical_with_the_emitter_enabled_and_disabled(A, mode, home, monkeypatch):
    """The same fire with a healthy emitter and with Emitter.init returning None: identical stdout and
    exit. Mutant: M-any change to what the hook prints (e.g. a record line on stdout) -> red."""
    import engram_log_emitter as el
    reads = mode == "refusal"
    _, on = fire(A, _fresh(home, "on"), monkeypatch, reads=reads, prompt=A.normal_prompt)
    monkeypatch.setattr(el.Emitter, "init", classmethod(lambda cls, *a, **k: None))
    _, off = fire(A, _fresh(home, "off"), monkeypatch, reads=reads, prompt=A.normal_prompt)
    assert on.stdout and outcome(on, home / "on") == outcome(off, home / "off")
    assert records(home / "on", A.hook_name)[1], "the enabled run must have written its record"
    assert records(home / "off", A.hook_name) == ([], [])


# --- stdin: read once, and left alone ----------------------------------------------------------------------

class _ReadOnce(io.StringIO):
    """A stdin that answers the first read() with the payload and every later read() with ''."""

    def __init__(self, text):
        super().__init__(text)
        self._served = False

    def read(self, *a):
        if self._served:
            return ""
        self._served = True
        return super().read(*a)


@BOTH
def test_stdin_is_read_once_per_fire(A, home, monkeypatch):
    """The payload is read exactly once (a stdin that is empty after its first read still gives a normal
    fire: the prompt is seen, the session id is the payload's). Mutant: M17 (stdin read twice, the second
    read empty) -> unparseable input: surface exits 1, user-identity prints {} -> red."""
    mod = A.prepare(home, monkeypatch)
    _reset_emitter()
    out = io.StringIO()
    code = 0
    with patch("sys.stdin", _ReadOnce(A.raw(A.normal_prompt))), patch("sys.stdout", out):
        try:
            mod.main()
        except SystemExit as e:
            code = e.code
    _reset_emitter()
    assert code in (0, None), code
    if A is ADAPTERS[0]:
        assert "pn_0001" in out.getvalue() or "Alice" in out.getvalue(), out.getvalue()
    s, f = one_pair(A, home)
    assert f["exit_code"] == 0
    assert any(p.name == f"{SID}.l1.jsonl" for p in _log_files(home))


@BOTH
def test_stdin_object_is_left_alone(A, home, monkeypatch):
    """A caller that owns sys.stdin across fires finds the same object after main(). Mutant: main()
    rebinds sys.stdin -> red."""
    mod = A.prepare(home, monkeypatch)
    stdin = io.StringIO(A.raw(A.normal_prompt))
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    _reset_emitter()
    with contextlib.suppress(SystemExit):
        mod.main()
    _reset_emitter()
    assert sys.stdin is stdin


# --- session id ------------------------------------------------------------------------------------------------

@BOTH
@pytest.mark.parametrize("payload_sid", ["../../escape", "has space", 123, None, "x" * 200],
                         ids=["traversal", "space", "int", "none", "long"])
def test_an_unsafe_or_missing_session_id_is_unknown(A, payload_sid, home, monkeypatch):
    """The session id names the log file, so it must pass the safe-id check or be `unknown`. Mutant: the
    raw payload value used as the id -> a file named after it (or no record) -> red."""
    raw = json.dumps({"prompt": A.normal_prompt, "session_id": payload_sid, "transcript_path": ""})
    _, res = fire(A, home, monkeypatch, raw=raw)
    assert ended_ok(res), res.exc
    holders = [p.name for p in _log_files(home)
               if any('"engram.hook.fire"' in ln and A.hook_name in ln for ln in p.read_text().splitlines())]
    assert holders == ["unknown.l1.jsonl"], holders
    assert not (home / "logs" / "escape.l1.jsonl").exists()


# --- a killed fire: a real process, SIGKILLed mid-fire -------------------------------------------------------

_WRAPPER = textwrap.dedent("""
    import importlib.util, os, sys, time
    sys.dont_write_bytecode = True
    sys.path.insert(0, os.environ["T_SRC"])
    spec = importlib.util.spec_from_file_location("hk", os.environ["T_HOOK"])
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    {block}
    m.main()
""")


def _wait_for(home: Path, event_type: str, proc, limit=25.0) -> bool:
    end = time.time() + limit
    while time.time() < end:
        if any(e["event_type"] == event_type for e in _events(home)):
            return True
        if proc.poll() is not None:
            return any(e["event_type"] == event_type for e in _events(home))
        time.sleep(0.05)
    return False


@BOTH
def test_a_killed_fire_is_one_start_and_no_fire(A, home, monkeypatch):
    """The hook is held mid-fire (the work after the start blocks) and SIGKILLed: the log holds one start
    for that fire_id and NO fire. Mutants: M14 (the start written at the END of main) -> no start is
    ever written before the kill -> red; M12 (no start) -> red; M1 irrelevant (a kill runs no finally)."""
    A.prepare(home, monkeypatch)  # the store and config; the child loads its own copy
    script = home / "wrapper.py"
    script.write_text(_WRAPPER.format(block=A.block_child()))
    env = dict(os.environ, ENGRAM_HOME=str(home), HOME=str(home / "h"), T_SRC=_SRC_ENGRAM, T_HOOK=str(A.path),
               PYTHONDONTWRITEBYTECODE="1")
    (home / "h").mkdir(exist_ok=True)
    for k in ("ENGRAM_RUNTIME_DIR", "CLAUDE_PLUGIN_ROOT"):
        env.pop(k, None)
    p = subprocess.Popen([sys.executable, "-B", str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, env=env, text=True)
    p.stdin.write(A.raw(A.normal_prompt, sid="s-child"))
    p.stdin.close()
    try:
        assert _wait_for(home, "engram.hook.start", p), "no start record before the work was held"
        assert p.poll() is None, "the child was meant to be held mid-fire"
    finally:
        p.send_signal(signal.SIGKILL)
        p.wait(timeout=20)
    starts, fires = records(home, A.hook_name)
    assert len(starts) == 1 and fires == []
    assert HEX32.match(starts[0]["fire_id"]) and set(starts[0]) == start_keys(A)


# =====================================================================================================
# The Stop hook
# =====================================================================================================

STOP = "engram-stop-hook"
STOP_START_KEYS = {"hook_name", "fire_id", "flag_on"}
STOP_FIRE_KEYS = {"hook_name", "hook_type", "fire_id", "duration_ms", "exit_code", "flag_on",
                  "stdout_bytes", "stderr_bytes"}
STOP_THRESHOLD = 10
NUDGE_TEXT_PREFIX = "[ENGRAM Write Check:"


def stop_payload(sid=SID, active=False, extra=None, transcript=""):
    doc = {"session_id": sid, "transcript_path": transcript, "stop_hook_active": active}
    doc.update(extra or {})
    return json.dumps(doc)


def stop_prepare(home, mp, *, current, flag):
    stop_make_store(home, current)
    stop_set_config(home, flag=flag, threshold=STOP_THRESHOLD)
    mp.setenv("ENGRAM_HOME", str(home))
    mp.delenv("ENGRAM_RUNTIME_DIR", raising=False)
    mp.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    spec = importlib.util.spec_from_file_location("engram_stop_hook_5259", str(_STOP_PATH))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def stop_fire(home, mp, *, current, flag=False, raw=None, arrange=None, owner=False):
    mod = stop_prepare(home, mp, current=current, flag=flag)
    if arrange:
        arrange(mod, mp)
    _reset_emitter()
    cm = FakeOwner(home) if owner else contextlib.nullcontext()
    with cm:
        res = run_hook(mod, stop_payload() if raw is None else raw)
    _reset_emitter()
    return mod, res


def stop_pair(home):
    starts, fires = records(home, STOP)
    assert len(starts) == 1 and len(fires) == 1, (starts, fires)
    return starts[0], fires[0]


def _stop_closed(s, f):
    assert set(s) == STOP_START_KEYS and set(f) == STOP_FIRE_KEYS, (set(s), set(f))
    assert f["hook_type"] == "Stop" and f["hook_name"] == s["hook_name"] == STOP
    assert HEX32.match(s["fire_id"]) and s["fire_id"] == f["fire_id"]
    assert type(f["duration_ms"]) is int and f["duration_ms"] >= 0
    assert type(f["exit_code"]) is int and f["exit_code"] == 0
    assert type(f["flag_on"]) is bool and s["flag_on"] == f["flag_on"]


def test_stop_muted_by_the_maturity_gate_flag_off_writes_one_pair(home, monkeypatch):
    """A mature graph mutes the fire (nothing on stdout) and the pair is written, flag_on False: the gap
    the issue names (0 rows in 14 days). Mutants: M19 (emit only on the nudge path, the old behaviour) ->
    red; M12 (no start) -> red; M18 is red on the nudge cell only."""
    _, res = stop_fire(home, monkeypatch, current=20)
    assert ended_ok(res) and res.stdout == ""
    s, f = stop_pair(home)
    _stop_closed(s, f)
    assert f["flag_on"] is False and f["stdout_bytes"] == 0 and f["stderr_bytes"] == 0


def test_stop_muted_by_the_maturity_gate_flag_on_writes_one_pair_with_flag_true(home, monkeypatch):
    """The flagged owner read answers and the gate mutes: one pair, flag_on True. Mutants: M19 -> red;
    M21 (flag_on copied from a different flag) / hard-coded False -> red."""
    _, res = stop_fire(home, monkeypatch, current=20, flag=True, owner=True)
    assert ended_ok(res) and res.stdout == "", (res.exc, res.stdout)
    s, f = stop_pair(home)
    _stop_closed(s, f)
    assert s["flag_on"] is True and f["flag_on"] is True


def test_stop_idle_suppression_writes_one_pair(home, monkeypatch):
    """Below the threshold but idle-suppressed: no stdout, one pair. Mutants: M19 -> red."""
    def suppress(mod, mp):
        mp.setattr(mod, "_should_suppress", lambda tp: True)
        mp.setattr(mod, "_update_state", lambda tp: None)
    _, res = stop_fire(home, monkeypatch, current=5, arrange=suppress)
    assert ended_ok(res) and res.stdout == ""
    s, f = stop_pair(home)
    _stop_closed(s, f)


@pytest.mark.parametrize("active", [False, True], ids=["block", "chain-already-told"])
def test_stop_owner_failure_report_writes_one_pair_and_the_same_stdout(active, home, monkeypatch):
    """Flag on, no owner: the hook reports the failure (a block, or one stderr line when stop_hook_active
    is true) and the pair is written with flag_on True. stdout is what the hook printed before (the
    stop_hook_active-true fire prints nothing: a Stop hook must not re-trigger a turn). Mutants: M19 and M2
    -style skip on the failure path -> red."""
    _, res = stop_fire(home, monkeypatch, current=20, flag=True, raw=stop_payload(active=active))
    assert ended_ok(res)
    if active:
        assert res.stdout == "" and "already reported in this stop chain" in res.stderr
    else:
        assert "UNAVAILABLE" in json.loads(res.stdout)["reason"]
    s, f = stop_pair(home)
    _stop_closed(s, f)
    assert s["flag_on"] is True


def test_stop_a_failing_flag_helper_on_a_fire_that_never_reads_the_flag_adds_no_failure_report(home, monkeypatch):
    """The gate is disabled (threshold 0), so on this fire the hook itself never asks the flag helper
    anything, and the helper cannot even be imported. main() reads the flag once for the records; that read
    sets the helper's failure slot, and main() must put the slot back: left set, the nudge path would print
    the failure line (stderr, plus the agent-visible block) that this hook never printed on such a fire.
    Pin: the plain nudge, nothing on stderr, no failure word in stdout, the pair written with flag_on False.
    Mutant: dropping the slot restore in main() -> red here (the new file and the two neighbouring stop-hook
    files stayed green without this cell)."""
    def gate_off_helper_broken(mod, mp):
        def boom():
            raise RuntimeError("helper-import-5259")
        mp.setattr(mod, "_read_node_threshold", lambda: 0)
        mp.setattr(mod, "_import_owner_flags", boom)
        mp.setattr(mod, "_should_suppress", lambda tp: False)
        mp.setattr(mod, "_update_state", lambda tp: None)
    _, res = stop_fire(home, monkeypatch, current=20, arrange=gate_off_helper_broken)
    assert ended_ok(res)
    out = json.loads(res.stdout)
    assert out["decision"] == "block" and out["reason"].startswith(NUDGE_TEXT_PREFIX), res.stdout
    assert "owner flag helper failed" not in res.stdout and res.stderr == "", (res.stdout, res.stderr)
    s, f = stop_pair(home)
    _stop_closed(s, f)
    assert s["flag_on"] is False and f["stdout_bytes"] == len(out["reason"].encode("utf-8"))


def test_stop_nudge_writes_exactly_one_row_with_the_existing_fields(home, monkeypatch):
    """A nudging fire: ONE fire row (not two), carrying every field it had (stdout_bytes = the nudge
    text's UTF-8 length, stderr_bytes 0, hook_type Stop) plus fire_id and flag_on. Mutants: M18 (the old
    end-of-main emit left beside the new finally) -> two rows -> red HERE only; M20 (duration measured only
    around the nudge render) -> red in the muted-duration cell."""
    _, res = stop_fire(home, monkeypatch, current=5)
    assert ended_ok(res)
    out = json.loads(res.stdout)
    assert out["decision"] == "block" and out["reason"].startswith(NUDGE_TEXT_PREFIX)
    s, f = stop_pair(home)
    _stop_closed(s, f)
    assert f["stdout_bytes"] == len(out["reason"].encode("utf-8")) and f["stderr_bytes"] == 0
    assert f["flag_on"] is False


def test_stop_an_unparseable_payload_still_writes_one_pair(home, monkeypatch):
    """The payload cannot be parsed: the hook carries on with session `unknown` (as before); one pair.
    Mutants: M19, M12 -> red."""
    _, res = stop_fire(home, monkeypatch, current=20, raw="{not json")
    assert ended_ok(res)
    s, f = stop_pair(home)
    _stop_closed(s, f)
    assert [p.name for p in _log_files(home) if STOP in p.read_text()] == ["unknown.l1.jsonl"]


def test_stop_an_escaping_exception_propagates_and_is_exit_code_1(home, monkeypatch):
    """The maturity gate crashes with something that is not an owner failure: it still escapes main(), and
    the pair says exit_code 1. Mutants: a finally that swallows it -> red; M19 / M1 -> red."""
    def crash(mod, mp):
        def go():
            raise RuntimeError("boom-5259")
        mp.setattr(mod, "_maturity_muted", go)
    _, res = stop_fire(home, monkeypatch, current=20, arrange=crash)
    assert type(res.exc) is RuntimeError and str(res.exc) == "boom-5259"
    s, f = stop_pair(home)
    assert f["exit_code"] == 1 and s["fire_id"] == f["fire_id"] and set(f) == STOP_FIRE_KEYS


def test_stop_the_flagged_read_is_timed_on_the_muted_path(home, monkeypatch):
    """The point of the issue: a 60 ms owner count on a MUTED fire shows in duration_ms (>= 50). Mutants:
    M20 (duration measured only around the nudge render) and M6 (fixed 0) -> red; M19 -> no row -> red."""
    def slow_owner(mod, mp):
        mp.setattr(mod, "_read_count_via_owner", lambda: (time.sleep(0.06) or 20))
    _, res = stop_fire(home, monkeypatch, current=20, flag=True, arrange=slow_owner)
    assert ended_ok(res) and res.stdout == ""
    s, f = stop_pair(home)
    assert 50 <= f["duration_ms"] < 3000, f["duration_ms"]
    assert f["flag_on"] is True


def test_stop_the_flag_is_read_only_through_the_hooks_flag_helper(home, monkeypatch):
    """flag_on is what engramd_owner_flags.flag_on answers for stop_reads_via_owner (a stub that says True
    for that key only): the records say True. Mutants: M21 (flag_on copied from a different flag), a config
    read by another route -> red."""
    asked = []

    def stub(mod, mp):
        def flag_on(key, path):
            asked.append(key)
            return key == "stop_reads_via_owner"
        mp.setattr(mod, "_import_owner_flags", lambda: types.SimpleNamespace(flag_on=flag_on))
        mp.setattr(mod, "_read_count_via_owner", lambda: 20)
    _, res = stop_fire(home, monkeypatch, current=20, flag=False, arrange=stub)
    assert ended_ok(res)
    s, f = stop_pair(home)
    assert s["flag_on"] is True and f["flag_on"] is True
    assert asked and set(asked) == {"stop_reads_via_owner"}


@pytest.mark.parametrize("mode", ["muted", "nudge", "failure", "active-failure"])
def test_stop_stdout_is_byte_identical_with_the_emitter_enabled_and_disabled(mode, home, monkeypatch):
    """Muted, nudging, failure-report and stop_hook_active-true failure fires print the same bytes with a
    healthy emitter and with Emitter.init returning None (and nothing new reaches stdout). Mutant: any
    record text or extra line on stdout -> red."""
    import engram_log_emitter as el
    current, flag, active = {"muted": (20, False, False), "nudge": (5, False, False),
                             "failure": (20, True, False), "active-failure": (20, True, True)}[mode]
    raw = stop_payload(active=active)
    _, on = stop_fire(_fresh(home, "on"), monkeypatch, current=current, flag=flag, raw=raw)
    monkeypatch.setattr(el.Emitter, "init", classmethod(lambda cls, *a, **k: None))
    _, off = stop_fire(_fresh(home, "off"), monkeypatch, current=current, flag=flag, raw=raw)
    assert outcome(on, home / "on") == outcome(off, home / "off")
    assert on.stderr.replace(str(home / "on"), "<H>") == off.stderr.replace(str(home / "off"), "<H>")
    assert len(records(home / "on", STOP)[1]) == 1 and records(home / "off", STOP) == ([], [])
    if mode == "active-failure":
        assert on.stdout == ""


def test_stop_no_payload_content_in_either_record(home, monkeypatch):
    """A canary in a payload field and in the transcript path appears in neither record; the key sets are
    closed. Mutants: M7 / M16 (a payload snippet in the data) -> red."""
    raw = stop_payload(extra={"prompt": "Canary5259Prompt", "last_assistant_message": "Canary5259Body"},
                       transcript="/nonexistent/Canary5259Name/t.jsonl")
    _, res = stop_fire(home, monkeypatch, current=5, raw=raw)
    assert ended_ok(res)
    lines = hook_event_lines(home)
    assert lines.count("\n") >= 1
    for c in CANARIES:
        assert c not in lines, c
    s, f = stop_pair(home)
    assert set(s) == STOP_START_KEYS and set(f) == STOP_FIRE_KEYS


@pytest.mark.parametrize("variant", ["init", "emit", "start-emit", "import"])
@pytest.mark.parametrize("mode", ["nudge", "muted", "crash"])
def test_stop_a_failing_emitter_changes_nothing_the_hook_does(mode, variant, home, monkeypatch):
    """Emitter import / init / emit (both records, or only the start) failing: stdout and the exit are the
    healthy run's. Mutants: M9 (an emit exception propagates), M8 -> red."""
    import engram_log_emitter  # noqa: F401
    current = 5 if mode == "nudge" else 20

    def crash(mod, mp):
        if mode == "crash":
            def go():
                raise RuntimeError("boom-5259")
            mp.setattr(mod, "_maturity_muted", go)
    _, healthy = stop_fire(_fresh(home, "healthy"), monkeypatch, current=current, arrange=crash)
    broken_arrange = _emitter_variants(monkeypatch)[variant]
    broken_home = _fresh(home, "broken")
    _, broken = stop_fire(broken_home, monkeypatch, current=current,
                          arrange=lambda m, mp: (crash(m, mp), broken_arrange(m, mp)))
    assert outcome(broken) == outcome(healthy)
    if variant == "start-emit":
        starts, fires = records(broken_home, STOP)
        assert starts == [] and len(fires) == 1


def test_stop_two_fires_in_one_process_give_two_distinct_pairs(home, monkeypatch):
    """Two main() calls in one process: two fire_ids, two pairs, the second not timed from the first's
    start. The first fire stalls 80 ms, and the second's recorded duration must fit inside the measured
    length of its own call: timed from the first's start it would record at least 80 ms more than its own
    time. Mutants: M10, M11 (a second emit per fire), M15 (two starts) -> red."""
    mod = stop_prepare(home, monkeypatch, current=20, flag=False)
    _reset_emitter()
    monkeypatch.setattr(mod, "_read_node_threshold", lambda: (time.sleep(0.08) or STOP_THRESHOLD))
    r1 = run_hook(mod, stop_payload())
    monkeypatch.setattr(mod, "_read_node_threshold", lambda: STOP_THRESHOLD)
    began = time.perf_counter()
    r2 = run_hook(mod, stop_payload())
    second_ms = (time.perf_counter() - began) * 1000
    _reset_emitter()
    assert ended_ok(r1) and ended_ok(r2)
    kinds = [(e["event_type"], e["data"]["fire_id"]) for e in _events(home)
             if (e.get("data") or {}).get("hook_name") == STOP]
    assert len(kinds) == 4 and kinds[0][0] == kinds[2][0] == "engram.hook.start"
    assert kinds[0][1] == kinds[1][1] and kinds[2][1] == kinds[3][1] and kinds[0][1] != kinds[2][1]
    _, fires = records(home, STOP)
    assert fires[0]["duration_ms"] >= 70 and fires[1]["duration_ms"] <= second_ms, (
        [f["duration_ms"] for f in fires], second_ms)


def test_stop_a_killed_fire_is_one_start_and_no_fire(home, monkeypatch):
    """The hook is held in the maturity gate and SIGKILLed: one start, no fire. Mutants: M14 (start
    written at the end of main), M12 -> red."""
    stop_prepare(home, monkeypatch, current=20, flag=False)
    script = home / "wrapper.py"
    script.write_text(_WRAPPER.format(block="m._maturity_muted = lambda: time.sleep(120)"))
    env = dict(os.environ, ENGRAM_HOME=str(home), T_SRC=_SRC_ENGRAM, T_HOOK=str(_STOP_PATH),
               PYTHONDONTWRITEBYTECODE="1")
    for k in ("ENGRAM_RUNTIME_DIR", "CLAUDE_PLUGIN_ROOT"):
        env.pop(k, None)
    p = subprocess.Popen([sys.executable, "-B", str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, env=env, text=True)
    p.stdin.write(stop_payload(sid="s-child"))
    p.stdin.close()
    try:
        assert _wait_for(home, "engram.hook.start", p), "no start record before the work was held"
        assert p.poll() is None
    finally:
        p.send_signal(signal.SIGKILL)
        p.wait(timeout=20)
    starts, fires = records(home, STOP)
    assert len(starts) == 1 and fires == []
    assert set(starts[0]) == STOP_START_KEYS and HEX32.match(starts[0]["fire_id"])


def test_stop_stdin_is_read_once_and_left_alone(home, monkeypatch):
    """The payload is read once (a stdin empty after its first read still gives the payload's session id)
    and sys.stdin is the same object afterwards. Mutant: M17 (stdin read twice) -> the record lands under
    `unknown` -> red."""
    mod = stop_prepare(home, monkeypatch, current=20, flag=False)
    _reset_emitter()
    stdin = _ReadOnce(stop_payload())
    with patch("sys.stdin", stdin), patch("sys.stdout", io.StringIO()):
        mod.main()
        assert sys.stdin is stdin
    _reset_emitter()
    assert [p.name for p in _log_files(home) if STOP in p.read_text()] == [f"{SID}.l1.jsonl"]
    stop_pair(home)
