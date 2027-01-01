"""Contract cells for the two shared functions the gate helper needs from the gate module
(baton board slice 4, spec section 5, last part): `pr_terminal_state` and `pr_author_refusal`
in src/engram/tools/baton_gate.py, and the forum's call to the moved author check.

Written BEFORE the implementation (contract-first). The contract:

  pr_terminal_state(pr_number, repo) -> str
    "merged" | "closed" | "open" | "unknown". Never raises. The slug and the number are
    checked before any spawn (as `_pr_identity` does). Reads through `_gh_read_json`, the
    module's one spawn point. Same answers as the forum's `board_projects._gh_pr_state` on
    the same recorded `gh` answers (the board keeps its own copy on purpose: it must not
    import the gate; the one known difference is the 15 s limit against the board's 10 s).

  pr_author_refusal(repo, number, login, participants, colleague, login_map) -> Optional[str]
    PURE: no read, no map loading, no logging. None when the login is empty, the map is None,
    the login is in no mapped agent, or a mapped owner of it is a participant or the colleague.
    Otherwise the sentence the forum has always given, from "PR <repo>#<number> was opened by"
    to its end. The forum's `_pr_exists_refusal` MOVED this logic: it calls the function and
    puts `<route> <id>: ` in front, and no copy stays in server.py. The forum's list of names
    it needs from the gate module gets `pr_author_refusal` (and not `pr_terminal_state`).

Identities and repository names here are SYNTHETIC.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GATE_SRC = ROOT / "src" / "engram" / "tools" / "baton_gate.py"
BOARD_SRC = ROOT / "src" / "forum" / "board_projects.py"
SERVER_SRC = ROOT / "src" / "forum" / "server.py"

REPO = "example-org/example-repo"
SENTENCE_TAIL = ("who is not on this baton's participants. The PR belongs to someone not on "
                 "the baton -- check the number.")


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def gate():
    return _load("baton_gate_author_and_state", GATE_SRC)


@pytest.fixture
def board():
    return _load("board_projects_author_and_state", BOARD_SRC)


# ---------------------------------------------------------------------------
# pr_terminal_state
# ---------------------------------------------------------------------------

class _Spawns:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        return self.result


def _read(gate, monkeypatch, result):
    sp = _Spawns(result)
    monkeypatch.setattr(gate, "_gh_read_json", sp)
    return sp


def test_terminal_reads_one_state_through_the_one_spawn_point(gate, monkeypatch):
    sp = _read(gate, monkeypatch, ({"state": "MERGED"}, None))
    assert gate.pr_terminal_state("9", REPO) == "merged"
    assert sp.calls == [["pr", "view", "9", "--json", "state", "--repo", REPO]]


@pytest.mark.parametrize("state,want", [
    ("MERGED", "merged"), ("CLOSED", "closed"), ("OPEN", "open"),
    ("merged", "merged"), ("Closed", "closed"),
])
def test_terminal_maps_the_three_states(gate, monkeypatch, state, want):
    _read(gate, monkeypatch, ({"state": state}, None))
    assert gate.pr_terminal_state("9", REPO) == want


@pytest.mark.parametrize("body", [
    {"state": "DRAFT"}, {"state": ""}, {"state": None}, {"state": 7}, {"state": ["OPEN"]},
    {}, {"other": "OPEN"}, [], "OPEN", None, 5,
])
def test_terminal_a_state_github_does_not_have_is_unknown(gate, monkeypatch, body):
    _read(gate, monkeypatch, (body, None))
    assert gate.pr_terminal_state("9", REPO) == "unknown"


@pytest.mark.parametrize("reason", [
    "gh timed out after 15s", "gh not found on PATH", "Could not resolve to a PullRequest",
    "gh returned unparseable JSON",
])
def test_terminal_an_unreadable_pr_is_unknown(gate, monkeypatch, reason):
    _read(gate, monkeypatch, (None, reason))
    assert gate.pr_terminal_state("9", REPO) == "unknown"


@pytest.mark.parametrize("number,repo", [
    ("9", "not a slug"), ("9", "owner/.."), ("9", None), ("9", ""), ("x9", REPO), ("", REPO),
    ("٣", REPO), (9, REPO), (None, REPO), ("9", 5),
])
def test_terminal_invalid_inputs_are_unknown_with_no_spawn(gate, monkeypatch, number, repo):
    sp = _read(gate, monkeypatch, ({"state": "MERGED"}, None))
    spawned = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: spawned.append(a))
    assert gate.pr_terminal_state(number, repo) == "unknown"
    assert sp.calls == [] and spawned == []


@pytest.mark.parametrize("exc", [subprocess.TimeoutExpired("gh", 15), FileNotFoundError("gh"), OSError("x"),
                                 RuntimeError("anything else")])
def test_terminal_never_raises_through_the_real_reader(gate, monkeypatch, exc):
    def boom(*a, **kw):
        raise exc
    monkeypatch.setattr(subprocess, "run", boom)
    assert gate.pr_terminal_state("9", REPO) == "unknown"


def test_terminal_never_raises_even_if_the_reader_does(gate, monkeypatch):
    def boom(args):
        raise RuntimeError("reader broke")
    monkeypatch.setattr(gate, "_gh_read_json", boom)
    assert gate.pr_terminal_state("9", REPO) == "unknown"


def test_terminal_no_service_identity_means_no_spawn(gate, monkeypatch):
    # The module's own spawn point refuses before any process starts when the service
    # identity is on and holds no token: the state must be unknown, with zero spawns.
    gate.configure_service_github_identity(environ={"GH_TOKEN": ""}, config_dir="")
    spawned = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: spawned.append(a))
    assert gate.pr_terminal_state("9", REPO) == "unknown"
    assert spawned == []


# -- parity with the board's own read, on the same recorded gh answers ----------

def _cp(cmd, rc=0, out="", err=""):
    return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr=err)


RECORDED = {
    "merged": lambda c: _cp(c, 0, json.dumps({"state": "MERGED"})),
    "closed": lambda c: _cp(c, 0, json.dumps({"state": "CLOSED"})),
    "open": lambda c: _cp(c, 0, json.dumps({"state": "OPEN"})),
    "lower_case": lambda c: _cp(c, 0, json.dumps({"state": "merged"})),
    "padded_output": lambda c: _cp(c, 0, "  " + json.dumps({"state": "OPEN"}) + "\n"),
    "draft": lambda c: _cp(c, 0, json.dumps({"state": "DRAFT"})),
    "empty_state": lambda c: _cp(c, 0, json.dumps({"state": ""})),
    "null_state": lambda c: _cp(c, 0, json.dumps({"state": None})),
    "int_state": lambda c: _cp(c, 0, json.dumps({"state": 7})),
    "no_state": lambda c: _cp(c, 0, json.dumps({"number": 9})),
    "list_body": lambda c: _cp(c, 0, "[]"),
    "string_body": lambda c: _cp(c, 0, '"OPEN"'),
    "not_json": lambda c: _cp(c, 0, "this is not json"),
    "empty_output": lambda c: _cp(c, 0, ""),
    "exit_one": lambda c: _cp(c, 1, "", "boom"),
    "not_found": lambda c: _cp(c, 1, "", "Could not resolve to a PullRequest"),
    "gh_missing": lambda c: (_ for _ in ()).throw(FileNotFoundError("gh")),
    "timeout": lambda c: (_ for _ in ()).throw(subprocess.TimeoutExpired("gh", 10)),
    "os_error": lambda c: (_ for _ in ()).throw(OSError("exec")),
}


@pytest.mark.parametrize("case", sorted(RECORDED))
def test_terminal_parity_with_the_boards_pr_state(gate, board, monkeypatch, case):
    calls = []

    def fake_run(cmd, *a, **kw):
        calls.append((list(cmd), kw))
        return RECORDED[case](cmd)

    monkeypatch.setattr(subprocess, "run", fake_run)
    from_gate = gate.pr_terminal_state("9", REPO)
    from_board = board._gh_pr_state("9", REPO)
    assert from_gate == from_board, (from_gate, from_board)
    assert len(calls) == 2
    # Both read the same thing about the same PR in the same repository.
    for cmd, _kw in calls:
        assert cmd[:4] == ["gh", "pr", "view", "9"] and "state" in cmd and REPO in cmd
    # The one known difference: the gate's spawn point allows 15 s, the board's read 10 s.
    assert calls[0][1]["timeout"] == 15 and calls[1][1]["timeout"] == 10


def test_terminal_parity_is_not_vacuous(gate, board, monkeypatch):
    # Control: the table has all four answers, so equal-by-both-unknown cannot pass every case.
    seen = set()
    for case, answer in RECORDED.items():
        monkeypatch.setattr(subprocess, "run", lambda cmd, *a, _a=answer, **kw: _a(cmd))
        seen.add(gate.pr_terminal_state("9", REPO))
    assert seen == {"merged", "closed", "open", "unknown"}


# ---------------------------------------------------------------------------
# pr_author_refusal
# ---------------------------------------------------------------------------

LOGIN_MAP = {"agent-author": ["gh-author"], "agent-colleague": ["gh-colleague", "gh-colleague-alt"],
             "agent-other": ["gh-other"], "agent-twin-a": ["gh-twin"], "agent-twin-b": ["gh-twin"]}
PARTS = ["agent-author", "agent-seat"]


def _refusal(gate, login="gh-other", parts=PARTS, colleague="agent-colleague", login_map=LOGIN_MAP):
    return gate.pr_author_refusal(REPO, "9001", login, parts, colleague, login_map)


def test_author_the_sentence_is_the_forums_sentence_byte_for_byte(gate):
    assert _refusal(gate) == (
        f"PR {REPO}#9001 was opened by GitHub user 'gh-other' (agent-other), {SENTENCE_TAIL}")


def test_author_every_owner_of_the_login_is_named_sorted(gate):
    got = _refusal(gate, login="gh-twin")
    assert got == f"PR {REPO}#9001 was opened by GitHub user 'gh-twin' (agent-twin-a, agent-twin-b), {SENTENCE_TAIL}"


def test_author_the_login_is_stripped_and_lower_cased(gate):
    assert _refusal(gate, login="  GH-Other \n") == _refusal(gate, login="gh-other")


@pytest.mark.parametrize("parts", [["agent-other"], ["Agent-Other"], [" agent-other "], ["x", "agent-other"]])
def test_author_on_the_baton_as_a_participant_is_none(gate, parts):
    assert _refusal(gate, parts=parts) is None


@pytest.mark.parametrize("colleague", ["agent-other", "Agent-Other", "  agent-other  "])
def test_author_that_is_only_the_colleague_is_none(gate, colleague):
    # The colleague is not among the participants here: the check must still count them.
    assert _refusal(gate, parts=["agent-author"], colleague=colleague) is None


def test_author_that_is_neither_participant_nor_colleague_is_refused(gate):
    assert _refusal(gate, parts=["agent-author"], colleague="agent-colleague") is not None


@pytest.mark.parametrize("colleague", [None, "", "   "])
def test_author_a_missing_colleague_adds_nobody(gate, colleague):
    assert _refusal(gate, colleague=colleague) is not None
    assert _refusal(gate, parts=["agent-other"], colleague=colleague) is None


@pytest.mark.parametrize("parts", [None, [], (), set()])
def test_author_none_or_empty_participants_count_nobody(gate, parts):
    assert _refusal(gate, parts=parts) is not None                      # the colleague is not the author
    assert _refusal(gate, parts=parts, colleague="agent-other") is None  # but the colleague alone is enough


def test_author_a_participant_entry_that_is_none_does_not_raise(gate):
    assert _refusal(gate, parts=[None, "agent-other"]) is None
    assert _refusal(gate, parts=[None]) is not None


@pytest.mark.parametrize("login", ["", "   ", None, 5, b"gh-other"])
def test_author_an_empty_or_non_text_login_is_none(gate, login):
    assert _refusal(gate, login=login) is None


@pytest.mark.parametrize("login_map", [None, {}])
def test_author_no_map_or_an_empty_map_is_none(gate, login_map):
    assert _refusal(gate, login_map=login_map) is None


def test_author_a_login_the_map_does_not_know_is_none(gate):
    assert _refusal(gate, login="someone-unmapped") is None


def test_author_is_pure_no_read_no_load_no_log(gate, monkeypatch, caplog):
    def boom(*a, **k):
        raise AssertionError("the pure author check touched the outside")
    import builtins
    with monkeypatch.context() as m:       # undone before pytest's own teardown touches the disk
        for name in ("_gh_read_json", "_pr_identity", "_load_login_map", "_resolve_pool_sentinel"):
            m.setattr(gate, name, boom)
        m.setattr(subprocess, "run", boom)
        m.setattr(os, "open", boom)
        m.setattr(builtins, "open", boom)
        m.setattr(builtins, "print", boom)
        with caplog.at_level(0):
            assert _refusal(gate) is not None
            assert _refusal(gate, parts=["agent-other"]) is None
    assert caplog.records == []


def test_author_does_not_change_what_it_is_given(gate):
    parts, lm = list(PARTS), {k: list(v) for k, v in LOGIN_MAP.items()}
    _refusal(gate, parts=parts, login_map=lm)
    assert parts == PARTS and lm == LOGIN_MAP


def test_author_accepts_the_real_login_map_class(gate):
    lm = gate.LoginMap({"agent-other": ["gh-other"]})
    assert _refusal(gate, login_map=lm, parts=["agent-author"]) is not None


# ---------------------------------------------------------------------------
# The forum calls the moved check and keeps no copy of it
# ---------------------------------------------------------------------------

def _function_text(src: str, name: str) -> str:
    start = src.index(f"def {name}(")
    m = re.search(r"\n(?:def |class |@)", src[start + 1:])
    return src[start:start + 1 + m.start()] if m else src[start:]


def test_forum_server_keeps_no_copy_of_the_author_check():
    src = SERVER_SRC.read_text()
    assert "was opened by" not in src, "the author sentence is still in server.py"
    body = _function_text(src, "_pr_exists_refusal")
    assert "gate.pr_author_refusal(" in body
    for fragment in ("owners", "present", "logins", ".intersection("):
        assert fragment not in body, f"a piece of the author logic stays in _pr_exists_refusal: {fragment}"


def test_forum_loader_requires_pr_author_refusal_and_not_pr_terminal_state():
    src = SERVER_SRC.read_text()
    m = re.search(r"missing = \[n for n in \(([^)]*)\)\s+if not callable", src)
    assert m, "the loader's tuple of required names was not found"
    names = re.findall(r'"([^"]+)"', m.group(1))
    assert names == ["advance_gate", "bound_repo", "pr_author_refusal"], names
    assert "pr_terminal_state" not in names


CHILD = r'''
import json, os, subprocess, sys, tempfile, importlib.util
src, tests_dir, tools_dir = sys.argv[1:4]
sys.path[:0] = [src, tests_dir]
sys.path.append(tools_dir)
mode = json.loads(sys.stdin.read())
import pytest
out = {}
if mode["mode"] == "loader":
    from forum import server
    real = importlib.util.spec_from_file_location
    gate_text = open(mode["gate"]).read()
    for drop in mode["drops"]:
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "baton_gate.py")
            open(p, "w").write(gate_text + (f"\ndel {drop}\n" if drop else "\n"))
            def sub(name, loc, *a, **k):
                return real(name, p, *a, **k)
            mp = pytest.MonkeyPatch()
            mp.setattr(importlib.util, "spec_from_file_location", sub)
            server._BATON_GATE_MODULE_CACHE.clear()
            mod = server._load_baton_gate()
            mp.undo()
            server._BATON_GATE_MODULE_CACHE.clear()
            out[drop or "none"] = mod is not None
else:
    from test_baton_advance_api import World, AUTHOR, COLLEAGUE, OTHER, SEAT, REPO, SENTINEL
    from forum import server
    from flask import Flask
    from forum.tests.auth_plumbing import wrap_client
    mp = pytest.MonkeyPatch()
    _real_client = Flask.test_client
    mp.setattr(Flask, "test_client", lambda self, *a, **k: wrap_client(_real_client(self, *a, **k)))
    with tempfile.TemporaryDirectory() as d:
        from pathlib import Path
        world = World(Path(d), mp, with_map=not mode.get("no_map"))
        gate = world.gate
        out["rows"] = []
        for case in mode["cases"]:
            seen = []
            if case.get("stub") is not None:
                def stub(repo, number, login, participants, colleague, login_map, _s=case["stub"]):
                    seen.append({"repo": repo, "number": number, "login": login,
                                 "participants": list(participants), "colleague": colleague,
                                 "login_map_is_none": login_map is None})
                    return _s
                mp.setattr(gate, "pr_author_refusal", stub, raising=True)
            mp.setattr(gate, "_pr_identity", lambda n, r, _c=case: tuple(_c["identity"]), raising=True)
            body = {"agent": AUTHOR, "project_id": case["pid"], "title": "t", "status": "in-progress",
                    "turn": AUTHOR, "turn_reason": "r", "participants": [AUTHOR, COLLEAGUE, SENTINEL],
                    "colleague": COLLEAGUE, "author": AUTHOR, "github": f"pr/{REPO}/{case['number']}"}
            r = world.client.post("/api/projects", json=body)
            row = {"status": r.status_code, "error": (r.get_json() or {}).get("error"), "seen": seen}
            if case.get("direct"):
                lm = None if mode.get("no_map") else gate._load_login_map(
                    str(world.map_path), extra_trusted_uids=(os.getuid(),), trust_anchor=str(Path(d)))
                row["direct"] = gate.pr_author_refusal(
                    REPO, case["number"], case["identity"][1], [AUTHOR, COLLEAGUE, SENTINEL], COLLEAGUE, lm)
            out["rows"].append(row)
            mp.undo()
            # the World's own patches were undone with it; put them back for the next case
            gate._POOL_SENTINEL_CACHE.clear()
            mp.setattr(gate, "_resolve_pool_sentinel", lambda *a, **kw: SENTINEL)
print(json.dumps(out))
'''


def _child(payload):
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL")}
    env["FORUM_NO_EMBEDDINGS"] = "1"       # the forum suite's own default: no embedding model is loaded
    res = subprocess.run(
        [sys.executable, "-I", "-c", CHILD, str(ROOT / "src"), str(ROOT / "src" / "forum" / "tests"),
         str(ROOT / "src" / "engram" / "tools")],
        input=json.dumps(payload), capture_output=True, text=True, env=env, cwd=str(ROOT), timeout=120)
    assert res.returncode == 0, res.stderr[-3000:]
    return json.loads(res.stdout.strip().splitlines()[-1])


# The forum's own test world (src/forum/tests/test_baton_advance_api.py) names; the map there
# gives example-gh-other to the "other" agent, who is not on the baton's participants.
ROUTE = "POST /api/projects (init)"


def test_forum_init_route_calls_the_gate_function_and_puts_its_own_prefix_in_front():
    out = _child({"mode": "route", "cases": [
        {"pid": "PR-9001", "number": "9001", "identity": ["exists", "example-gh-other"],
         "stub": "THE-GATE-SENTENCE"}]})
    row = out["rows"][0]
    assert row["status"] == 422
    assert row["error"] == f"{ROUTE} PR-9001: THE-GATE-SENTENCE"
    assert len(row["seen"]) == 1
    seen = row["seen"][0]
    assert seen["repo"] == REPO and seen["number"] == "9001" and seen["login"] == "example-gh-other"
    assert seen["colleague"] == "example-agent-colleague"
    assert "example-agent-author" in seen["participants"] and seen["login_map_is_none"] is False


def test_forum_init_route_text_equals_prefix_plus_the_gate_function_and_the_old_sentence():
    out = _child({"mode": "route", "cases": [
        {"pid": "PR-9001", "number": "9001", "identity": ["exists", "example-gh-other"], "direct": True}]})
    row = out["rows"][0]
    assert row["status"] == 422 and row["direct"] is not None
    assert row["error"] == f"{ROUTE} PR-9001: {row['direct']}"
    assert row["direct"].startswith(f"PR {REPO}#9001 was opened by GitHub user 'example-gh-other' (")
    assert row["direct"].endswith(SENTENCE_TAIL)


def test_forum_init_route_passes_a_none_refusal_through_and_a_missing_map_as_none():
    out = _child({"mode": "route", "cases": [
        {"pid": "PR-9001", "number": "9001", "identity": ["exists", "example-gh-author"], "stub": None,
         "direct": True}]})
    assert out["rows"][0]["status"] == 201 and out["rows"][0]["direct"] is None
    out = _child({"mode": "route", "no_map": True, "cases": [
        {"pid": "PR-9001", "number": "9001", "identity": ["exists", "example-gh-other"], "stub": None}]})
    assert out["rows"][0]["status"] == 201
    out = _child({"mode": "route", "no_map": True, "cases": [
        {"pid": "PR-9001", "number": "9001", "identity": ["exists", "example-gh-other"], "stub": "X"}]})
    assert out["rows"][0]["seen"][0]["login_map_is_none"] is True


def test_forum_loader_closes_the_gate_when_pr_author_refusal_is_missing():
    out = _child({"mode": "loader", "gate": str(GATE_SRC),
                  "drops": ["", "pr_author_refusal", "pr_terminal_state", "bound_repo", "advance_gate"]})
    assert out["none"] is True, "the control: a complete gate module loads"
    assert out["pr_author_refusal"] is False
    assert out["bound_repo"] is False and out["advance_gate"] is False
    assert out["pr_terminal_state"] is True, "the forum does not call pr_terminal_state, so it must not require it"
