"""Every ENGRAM tool that takes `payload_json` accepts `override_lesson` (part of #3944).

The lesson-tripwire hook lets a refused call pass when the retry carries a top-level `override_lesson` in
payload_json. So the contract is:

  C1. For every registered tool that takes `payload_json`, a call with the key is answered as the same call without it.
  C2. The value is a string or a list of strings. Any other value gets an error that names the field, and nothing
      is written.
  C3. The key does not reach the tool's body.
  C4. A tool that takes no payload_json is grouped by its schema, and the two groups are all registered tools.

The tools are taken from `server.mcp.list_tools()` and called with `server.mcp.call_tool`, the way the server calls
them. Each arm is a fresh copy of one template store, so two arms start from the same ids.

Some parts of an answer differ between two equal arms and are normalised: timestamps (the ISO form and the
compact `YYYYMMDD_HHMMSS` form), the path of the arm's home, and the values of the keys in `_RUN_KEYS` (ages,
elapsed times, and what races the checkpoint's background commit: the health series, the git housekeeping result
and the snapshot lag). No id is normalised.

No network: DNS and internet sockets are blocked for the whole module. No model: `ENGRAM_NO_EMBEDDINGS=1`.
`engram_requote` refuses without a quote-claim similarity, so that one function is replaced by a constant.
The unblock-run tools keep their run in the owner: the arms that compare answers start one for them even with the
flags off, and their wrong values have a cell of their own, which also looks at the run's file.
"""
from __future__ import annotations

import ast
import asyncio
import json
import re
import socket
import sqlite3
from pathlib import Path

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import Env, served, store_rows

SERVER_PY = Path(__file__).resolve().parents[1] / "src" / "engram" / "server.py"
KEY = "override_lesson"
STRING_FORM = "ls_0000: checked, this call is safe"
LIST_FORM = ["ls_0000: checked, this call is safe", "ls_0000: a second reason"]
MALFORMED = [("number", 5), ("float", 1.5), ("boolean", True), ("object", {"ls_0000": "x"}), ("null", None),
             ("list_with_number", ["ls_0000: x", 3]), ("zero", 0), ("false", False), ("empty_object", {})]
#: The whole answer to a malformed value: it names the field and repeats nothing of the value.
REFUSAL = {"error": f"{KEY} must be a string or a list of strings"}
OWNER_FLAGS = ("updates_via_owner", "focus_via_owner", "creates_via_owner", "tool_reads_via_owner",
               "embedding_reads_via_owner", "summaries_via_owner", "observation_single_via_owner")
SESSION = "11111111-2222-3333-4444-555555555555"
#: Their run is state of the owner process: with no owner up they refuse, whatever the flags say.
NEEDS_OWNER = {"engram_cascade_start_unblock", "engram_cascade_end_unblock"}
#: In the owner's read registry, but the server's own tool runs it in the server process whatever the flags say.
#: Its owner path is compared on the owner's socket.
SERVER_RUNS_ITSELF = {"engram_query"}
#: A tool the owner has the op for, and the server does not send yet (#5473): none now. A name here is compared as
#: "the owner is NOT asked", and goes red for a tool the server does send.
NOT_SENT_YET: set = set()
LINE = "Alpha fixture sentence number {n} says the count is {n}."


# --- the fixture --------------------------------------------------------------------------------------------


class OverrideEnv(Env):
    """The S-4.1 environment (in-process owner, arms, restored modules) over a template of its own: file evidence
    only, so no name is resolved, and one valid target for every tool."""

    def _ok(self, tool, **payload) -> dict:
        reply = json.loads(getattr(self.srv, tool)(payload_json=json.dumps(payload)))
        assert "error" not in reply, (tool, reply)
        return reply

    def _build(self) -> dict:
        self.srv._configure_paths(str(self.template))
        self.srv._ensure_data_dir()
        source = self.base / "source.txt"
        source.write_text("\n".join(LINE.format(n=n) for n in range(40)) + "\n", encoding="utf-8")
        i = {"url": source.as_uri()}

        def observe(n, **extra):
            return self._ok("engram_add_observation", url=i["url"], title="Fixture source",
                            quoted_text=f"Alpha fixture sentence number {n} says", interpretation="Fixture reading.",
                            claim=LINE.format(n=n), quote_type="hard_data", **extra)["observation_id"]

        for n in range(20):
            i[f"o{n}"] = observe(n)
        i["evidence"] = self._query("SELECT evidence_id FROM nodes WHERE id = ?", (i["o0"],))[0][0]
        self._ok("engram_add_person", name="Fx", is_self=True)
        i["person"] = self._ok("engram_add_person", name="Gia Fixture")["person_id"]
        i["lesson"] = self._ok(
            "engram_add_lesson", claim="Read the fixture output first.", incident_ids=f"{i['o1']},{i['o2']}",
            scaffolding_nudge="Read the output.", logical_chain="Both incidents skipped the output.")["lesson_id"]
        i["cornerstone"] = self._ok(
            "engram_add_cornerstone", tag="fixture", title="Fixture cornerstone", new_frame="new frame",
            prior_frame="old frame", triggering_experience="a fixture", supporting_ids=i["o3"])["cornerstone_id"]
        i["goal"] = self._ok("engram_add_goal", claim="Fixture goal one", motivation="fixture")["goal_id"]
        i["goal_paused"] = self._ok("engram_add_goal", claim="Fixture goal two", motivation="fixture")["goal_id"]
        self._ok("engram_deactivate_goal", goal_id=i["goal_paused"], reason="paused by the fixture")
        i["task"] = self._ok("engram_add_task", description="Fixture task", goal_id=i["goal"])["task_id"]

        def derive(claim, premises):
            return self._ok("engram_derive", claim=claim, supporting_ids=[i[p] for p in premises],
                            logical_chain="Both fixture claims hold.",
                            reasoning_type="deductive_modus_ponens")["derivation_id"]

        i["derivation"] = derive("Fixture derivation.", ["o4", "o5"])
        i["flagged"] = derive("Fixture derivation on a premise that is later retracted.", ["o6", "o7"])
        i["question"] = self._ok("engram_ask", question="What does the fixture count?")["question_id"]
        self._ok("engram_link_about", node_id=i["o8"], person_id=i["person"])
        self._ok("engram_retract", node_id=i["o6"], error_type="other", reason="fixture retraction",
                 replacement_absent_because="NONE_BECAUSE_NO_SUCCESSOR")
        self._ok("engram_focus", node_ids=[i["o9"]], reason="fixture")
        self._ok("engram_focus_save", name="fixture-set")
        conn = sqlite3.connect(str(self.template / "knowledge.db"))
        try:
            # a loose `cites` edge for the retype tool, stored vectors for the cluster tool (no model needed),
            # and the table a real store has for the restore flag
            conn.execute("INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, 'cites', ?)",
                         (i["o10"], i["lesson"], "2026-01-01T00:00:00+00:00"))
            for n, node in enumerate((i["o11"], i["o12"])):
                conn.execute("UPDATE nodes SET embedding = ? WHERE id = ?",
                             (json.dumps([1.0 if k == n else 0.5 for k in range(384)]), node))
            self.core._ensure_embedding_restore_state_table(conn)
            conn.commit()
        finally:
            conn.close()
        self.core._rebuild_incidents_cache()
        self.core._rebuild_cornerstone_anchors_cache()
        self.core._rebuild_principle_triggers()
        self._write_signature_inputs()
        self._checkpoint(self.template)
        return i

    def _query(self, sql, args=()):
        conn = sqlite3.connect(str(self.home / "knowledge.db"))
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    def _write_signature_inputs(self) -> None:
        """What `engram_sign` reads: the config names, the session marker and the transcript's model row."""
        transcript = self.base / "transcript.jsonl"
        transcript.write_text(json.dumps({"type": "assistant", "message": {
            "role": "assistant", "model": "claude-opus-4-8"}}) + "\n", encoding="utf-8")
        (self.template / "config.json").write_text(json.dumps({
            "signature_emoji": "F", "display_name": "Fx", "primary_user": "Fixture Human",
            "self_lineage": "anthropic:opus"}), encoding="utf-8")
        sessions = self.template / "sessions"
        sessions.mkdir(exist_ok=True)
        (sessions / f"{SESSION}.json").write_text(json.dumps({
            "session_id": SESSION, "transcript_path": str(transcript)}), encoding="utf-8")

    def owner_flags_on(self) -> None:
        path = self.home / "config.json"
        cfg = json.loads(path.read_text(encoding="utf-8"))
        cfg["engramd"] = {flag: True for flag in OWNER_FLAGS}
        path.write_text(json.dumps(cfg), encoding="utf-8")


def _no_network(mp) -> None:
    def refuse(*a, **k):
        raise AssertionError("a cell tried to use the network")

    mp.setattr(socket, "getaddrinfo", refuse)
    real_connect = socket.socket.connect

    def connect(sock, address):
        if sock.family != socket.AF_UNIX:
            refuse()
        return real_connect(sock, address)

    mp.setattr(socket.socket, "connect", connect)


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    _no_network(mp)
    mp.chdir(tmp_path_factory.mktemp("empty-cwd"))
    for name in ("CLAUDE_SESSION_ID", "ANTHROPIC_SESSION_ID"):
        mp.delenv(name, raising=False)
    mp.setenv("CLAUDE_CODE_SESSION_ID", SESSION)
    plugin_root = tmp_path_factory.mktemp("plugin-root")
    (plugin_root / "plugin.json").write_text(json.dumps({"version": "0.0.0"}), encoding="utf-8")
    mp.setenv("CLAUDE_PLUGIN_ROOT", str(plugin_root))
    e = None
    try:
        e = OverrideEnv()
        # engram_requote's only need of a model; a constant, so that neither direction is a decrease
        mp.setattr(e.srv._observation_mod, "_quote_claim_similarity", lambda quote, claim: (0.5, None))
        yield e
    finally:
        if e is not None:
            e.close()
        mp.undo()


# --- one minimal valid payload per tool -------------------------------------------------------------------


def _edge(i, source, target, relation):
    return {"source_id": i[source], "target_id": i[target], "relation": relation}


PAYLOADS = {
    "engram_add_observation": lambda i: {
        "url": i["url"], "title": "Fixture source", "quoted_text": "Alpha fixture sentence number 30 says",
        "interpretation": "Fixture reading.", "claim": "The count is 30.", "quote_type": "hard_data"},
    "engram_requote": lambda i: {
        "node_id": i["o13"], "new_quoted_text": "Alpha fixture sentence number 13 says the count is 13.",
        "reason": "the whole sentence"},
    "engram_add_observation_batch": lambda i: {
        "url": i["url"], "title": "Fixture source", "observations_json": json.dumps([{
            "quoted_text": "Alpha fixture sentence number 31 says", "interpretation": "Fixture reading.",
            "claim": "The count is 31.", "quote_type": "hard_data"}])},
    "engram_surface": lambda i: {"query": "fixture count"},
    "engram_inspect": lambda i: {"node_id": i["o0"]},
    "engram_query": lambda i: {"query": "fixture count"},
    "engram_get_subgraph": lambda i: {"node_id": i["derivation"]},
    "engram_cascade_frontier": lambda i: {},
    "engram_cascade_start_unblock": lambda i: {"node_ids": [i["flagged"]]},
    "engram_cascade_end_unblock": lambda i: {},
    "engram_cascade_resolve": lambda i: {"node_id": i["flagged"], "resolution_kind": "retracted",
                                         "error_type": "other", "note": "re-checked",
                                         "replacement_absent_because": "NONE_BECAUSE_NO_SUCCESSOR"},
    "engram_checkpoint": lambda i: {"message": "fixture checkpoint"},
    "engram_nap": lambda i: {"message": "fixture nap"},
    "engram_advance_turn": lambda i: {"message": "fixture turn"},
    "engram_reflect": lambda i: {},
    "engram_stats": lambda i: {},
    "engram_sign": lambda i: {},
    "engram_history": lambda i: {},
    "engram_add_axiom": lambda i: {"claim": "A fixture axiom.", "basis": "fixture"},
    "engram_add_definition": lambda i: {"term": "fixture-term", "definition": "a word of the fixture"},
    "engram_add_conjecture": lambda i: {"claim": "The count may repeat.", "basis": "fixture"},
    "engram_add_goal": lambda i: {"claim": "A third fixture goal", "motivation": "fixture"},
    "engram_deactivate_goal": lambda i: {"goal_id": i["goal"], "reason": "fixture"},
    "engram_activate_goal": lambda i: {"goal_id": i["goal_paused"], "reason": "fixture"},
    "engram_add_person": lambda i: {"name": "Hal Fixture"},
    "engram_update_person": lambda i: {"node_id": i["person"], "updates": {"relation": "peer"}, "reason": "fixture"},
    "engram_add_special_moment": lambda i: {"person_id": i["person"], "node_id": i["o0"], "description": "moment"},
    "engram_set_trust_tier": lambda i: {"target_pn": i["person"], "tier": "known_external"},
    "engram_set_person_lineage": lambda i: {"target_pn": i["person"], "model_id": "claude-opus-4-8"},
    "engram_add_trust_signal": lambda i: {"subject_pn": i["person"], "source_obs_id": i["o0"], "kind": "reliability",
                                          "polarity": 0.5, "weight": 0.5, "claim": "Gia checked the count."},
    "engram_add_cornerstone": lambda i: {
        "tag": "fixture-two", "title": "Second cornerstone", "new_frame": "new", "prior_frame": "old",
        "triggering_experience": "a fixture", "supporting_ids": i["o15"]},
    "engram_outgrow_cornerstone": lambda i: {
        "old_cornerstone_id": i["cornerstone"], "new_new_frame": "newer frame",
        "new_triggering_experience": "a second fixture", "new_supporting_ids": i["o15"], "new_title": "Outgrown"},
    "engram_link_about": lambda i: {"node_id": i["o16"], "person_id": i["person"]},
    "engram_remove_edge": lambda i: _edge(i, "o1", "lesson", "exemplifies"),
    "engram_add_edge": lambda i: _edge(i, "o16", "lesson", "exemplifies"),
    "engram_retype_edge": lambda i: {**_edge(i, "o10", "lesson", "cites"), "new_relation": "exemplifies",
                                     "reason": "fixture"},
    "engram_scan_emergence": lambda i: {},
    "engram_goal_tension": lambda i: {"goal_id_a": i["goal"], "goal_id_b": i["goal_paused"],
                                      "description": "speed against care"},
    "engram_add_lesson": lambda i: {
        "claim": "Check the fixture count first.", "incident_ids": f"{i['o17']},{i['o18']}",
        "scaffolding_nudge": "Count first.", "logical_chain": "Both incidents skipped the count."},
    "engram_lesson_register_incident": lambda i: {"lesson_id": i["lesson"], "incident_id": i["o19"], "note": "again"},
    "engram_update_lesson": lambda i: {"node_id": i["lesson"], "updates": {"scaffolding_nudge": "Read it."},
                                       "reason": "fixture"},
    "engram_register_exemplar": lambda i: {"target_id": i["cornerstone"], "exemplar_id": i["o0"], "note": "one"},
    "engram_add_task": lambda i: {"description": "A second fixture task", "goal_id": i["goal"]},
    "engram_update_task": lambda i: {"task_id": i["task"], "new_status": "active"},
    "engram_report_feeling": lambda i: {"reported_state": "calm", "trigger": "the fixture"},
    "engram_derive": lambda i: {
        "claim": "A second fixture derivation.", "supporting_ids": [i["o14"], i["o15"]],
        "logical_chain": "Both fixture claims hold.", "reasoning_type": "deductive_modus_ponens"},
    "engram_contradict": lambda i: {"node_id_a": i["o14"], "node_id_b": i["o15"], "description": "they differ"},
    "engram_ask": lambda i: {"question": "Why does the fixture count?"},
    "engram_resolve": lambda i: {"target_id": i["question"], "resolving_node_id": i["o14"], "coverage": "full"},
    "engram_supersede": lambda i: {"old_node_id": i["o16"], "new_node_id": i["o17"], "supersede_reason": "newer"},
    "engram_retract": lambda i: {"node_id": i["o18"], "error_type": "other", "reason": "fixture",
                                 "replacement_absent_because": "NONE_BECAUSE_NO_SUCCESSOR"},
    "engram_focus": lambda i: {"node_ids": [i["o0"]], "reason": "fixture"},
    "engram_unfocus": lambda i: {"node_ids": [i["o9"]]},
    "engram_focus_save": lambda i: {"name": "second-set"},
    "engram_focus_load": lambda i: {"name": "fixture-set"},
    "engram_focus_swap": lambda i: {"save_as": "second-set", "load": "fixture-set"},
    "engram_focus_delete_set": lambda i: {"name": "fixture-set"},
    "engram_set_recall_summaries": lambda i: {"summaries": [{
        "node_id": i["o0"], "recall_summary": "The count is zero.",
        "recall_keywords": ["fixture", "count", "zero"]}]},
    "engram_list": lambda i: {},
    "engram_query_pattern": lambda i: {"pattern_name": "stale_load_bearing"},
    "engram_embedding_cluster": lambda i: {"node_ids": [i["o11"], i["o12"]]},
}


# --- calling and comparing ----------------------------------------------------------------------------------


def _tools(env) -> dict:
    return {t.name: t for t in asyncio.run(env.srv.mcp.list_tools())}


def _takes_payload(tool) -> bool:
    return "payload_json" in tool.parameters.get("properties", {})


def _payload_tools(env) -> list:
    return sorted(name for name, tool in _tools(env).items() if _takes_payload(tool))


def _call(env, tool: str, payload: dict) -> str:
    """The answer's text, as a client of the server gets it. A raised tool error is its message."""
    try:
        result = asyncio.run(env.srv.mcp.call_tool(tool, {"payload_json": json.dumps(payload)}))
    except Exception as exc:  # noqa: BLE001 -- reported by the cell, with the tool's name
        return f"RAISED {type(exc).__name__}: {exc}"
    return "".join(block.text for block in result.content)


_STAMP = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(\.\d+)?(Z|\+00:00)?|\d{8}[_T-]\d{6}(_\d+)?Z?")
#: Reply keys whose value is a measurement of the run, not of the call.
_RUN_KEYS = {"created_ago", "created_minutes_ago", "newest_ago", "oldest_ago", "elapsed_seconds", "health_series",
             "git_gc", "snapshot_lag"}


def _without_run_values(value):
    if isinstance(value, dict):
        return {k: "<RUN>" if k in _RUN_KEYS else _without_run_values(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_without_run_values(v) for v in value]
    return value


def _normalised(text: str, home: Path) -> str:
    try:
        text = json.dumps(_without_run_values(json.loads(text)))
    except ValueError:
        pass
    return _STAMP.sub("<TS>", text.replace(str(home), "<HOME>"))


def _why_not_success(answer: str) -> "str | None":
    if answer.startswith("RAISED "):
        return answer
    try:
        reply = json.loads(answer)
    except ValueError:
        return f"the answer is not JSON: {answer[:200]}"
    if not isinstance(reply, dict):
        return None
    if "error" in reply:
        return answer[:400]
    if reply.get("status") in ("refused", "rejected", "unavailable", "blocked_tainted", "blocked_stale",
                               "duplicate"):
        return answer[:400]
    if reply.get("errors") or reply.get("failed"):
        return answer[:400]
    return None


def _one_arm(env, tool: str, extra: dict, *, owner: bool) -> tuple:
    """(normalised answer, why it did not succeed, whether the owner ran the tool)."""
    env.arm()
    payload = {**PAYLOADS[tool](env.ids), **extra}
    if owner:
        env.owner_flags_on()
    elif tool not in NEEDS_OWNER:
        answer = _call(env, tool, payload)
        return _normalised(answer, env.home), _why_not_success(answer), None
    with env.owner() as o:
        answer = _call(env, tool, payload)
        asked = tool in served(o)
    return _normalised(answer, env.home), _why_not_success(answer), asked


def _compare(env, tools: list, value, *, owner: bool = False) -> list:
    """One line for each tool that does not answer the call with the key as it answers the call without it."""
    failures = []
    for tool in tools:
        if tool not in PAYLOADS:
            failures.append(f"{tool}: no payload entry in PAYLOADS")
            continue
        plain, why, asked = _one_arm(env, tool, {}, owner=owner)
        if why is not None:
            failures.append(f"{tool}: the payload WITHOUT the key did not succeed: {why}")
            continue
        if owner and asked == (tool in SERVER_RUNS_ITSELF | NOT_SENT_YET):
            failures.append(f"{tool}: the owner was {'' if asked else 'not '}asked to run it")
            continue
        keyed, _why, asked = _one_arm(env, tool, {KEY: value}, owner=owner)
        if owner and asked == (tool in SERVER_RUNS_ITSELF | NOT_SENT_YET):
            failures.append(f"{tool}: the owner was {'' if asked else 'not '}asked to run it (with the key)")
        if keyed != plain:
            at = next((n for n, (a, b) in enumerate(zip(plain, keyed)) if a != b), min(len(plain), len(keyed)))
            window = slice(max(0, at - 200), at + 200)
            failures.append(f"{tool}: differs at {at}\n    without: {plain[window]}\n    with:    {keyed[window]}")
    return failures


def _is_refusal(answer: str) -> bool:
    try:
        return json.loads(answer) == REFUSAL
    except ValueError:
        return False


def _malformed(env, tools: list, *, owner: bool = False) -> list:
    """One line for each (tool, value) that is not refused by naming the field, and one for each tool that wrote."""
    failures = []
    for tool in tools:
        if tool not in PAYLOADS:
            failures.append(f"{tool}: no payload entry in PAYLOADS")
            continue
        env.arm()
        if owner:
            env.owner_flags_on()
        before = store_rows(env.home)
        with env.owner() if owner else _no_owner():
            for label, value in MALFORMED:
                answer = _call(env, tool, {**PAYLOADS[tool](env.ids), KEY: value})
                if not _is_refusal(answer):
                    failures.append(f"{tool} [{label}]: not refused by name: {answer[:200]}")
        if store_rows(env.home) != before:
            changed = sorted(t for t, rows in store_rows(env.home).items() if rows != before.get(t))
            failures.append(f"{tool}: the store changed: {changed}")
    return failures


class _no_owner:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


def _report(failures: list) -> None:
    assert not failures, f"{len(failures)} failures:\n" + "\n".join(failures)


# --- the cells ----------------------------------------------------------------------------------------------


def test_t0_the_two_groups_are_all_registered_tools(env):
    """C4. The groups come from the schema. The count from list_tools() agrees with the decorators in server.py."""
    decorated = [
        node.name for node in ast.parse(SERVER_PY.read_text(encoding="utf-8")).body
        if isinstance(node, ast.FunctionDef) and any(
            isinstance(d, ast.Call) and ast.unparse(d.func) == "mcp.tool" for d in node.decorator_list)]
    tools = _tools(env)
    with_payload = _payload_tools(env)
    without = sorted(name for name, tool in tools.items() if not _takes_payload(tool))
    print(f"\ntools from list_tools(): {len(tools)}; @mcp.tool decorators in server.py: {len(decorated)}")
    print(f"take payload_json: {len(with_payload)}; take none: {len(without)} {without}")
    assert len(tools) == len(decorated) and sorted(tools) == sorted(decorated)
    assert set(with_payload) | set(without) == set(tools) and not set(with_payload) & set(without)
    assert set(PAYLOADS) == set(with_payload), (
        f"no payload entry: {sorted(set(with_payload) - set(PAYLOADS))}; "
        f"entry for no tool: {sorted(set(PAYLOADS) - set(with_payload))}")


def test_t1_the_string_form_is_answered_as_without_the_key(env):
    """C1."""
    _report(_compare(env, _payload_tools(env), STRING_FORM))


def test_t2_the_list_form_is_answered_as_without_the_key(env):
    """C1."""
    _report(_compare(env, _payload_tools(env), LIST_FORM))


def test_t3_a_malformed_value_is_refused_by_name_and_writes_nothing(env):
    """C2."""
    _report(_malformed(env, _payload_tools(env)))


@requires_linux_owner
@pytest.mark.parametrize("tool", sorted(NEEDS_OWNER))
def test_t3_a_malformed_value_leaves_the_unblock_run_alone(env, tool):
    """C2 for the two tools whose state is a file of the owner and no row. A run is active: a start would replace
    its targets, an end would remove it."""
    env.arm()
    run_file = env.home / "unblock-runs.json"
    with env.owner():
        started = _call(env, "engram_cascade_start_unblock", {"node_ids": [env.ids["flagged"], env.ids["derivation"]]})
        assert _why_not_success(started) is None, started
        before = run_file.read_bytes()
        for label, value in MALFORMED:
            answer = _call(env, tool, {**PAYLOADS[tool](env.ids), KEY: value})
            assert _is_refusal(answer), (label, answer)
            assert run_file.read_bytes() == before, label
        answer = _call(env, tool, PAYLOADS[tool](env.ids))
        assert _why_not_success(answer) is None and run_file.read_bytes() != before, answer


@pytest.mark.parametrize("value", ["", []], ids=["empty_string", "empty_list"])
def test_t3_an_empty_value_has_the_right_shape(env, value):
    """C2, the edge: whether a value names a lesson is the hook's question. One read, one create, and the tool that
    parses for itself."""
    _report(_compare(env, ["engram_inspect", "engram_ask", "engram_set_recall_summaries"], value))


def test_t3_the_key_beside_a_summaries_file(env):
    """C1 and C2 for the other input form of engram_set_recall_summaries: the list comes from a file, the key from
    the payload."""
    tool, answers = "engram_set_recall_summaries", []
    path = env.base / "summaries.json"
    path.write_text(json.dumps(PAYLOADS[tool](env.ids)), encoding="utf-8")
    for extra in ({}, {KEY: STRING_FORM}, {KEY: LIST_FORM}):
        env.arm()
        before = store_rows(env.home)
        answer = _call(env, tool, {"summaries_file": str(path), **extra})
        assert _why_not_success(answer) is None and store_rows(env.home) != before, answer
        answers.append(_normalised(answer, env.home))
    assert answers[0] == answers[1] == answers[2]
    env.arm()
    before = store_rows(env.home)
    for label, value in MALFORMED:
        answer = _call(env, tool, {"summaries_file": str(path), KEY: value})
        assert _is_refusal(answer), (label, answer)
    assert store_rows(env.home) == before


@pytest.mark.parametrize("tool,body", [("engram_inspect", "_inspect_impl"), ("engram_ask", "_ask_impl")],
                         ids=["read", "create"])
def test_t4_the_key_does_not_reach_the_body(env, monkeypatch, tool, body):
    """C3, on one read and one create: what the body is called with."""
    env.arm()
    real, seen = getattr(env.srv, body), []

    def spy(*args, **kwargs):
        seen.append(dict(kwargs))
        return real(*args, **kwargs)

    monkeypatch.setattr(env.srv, body, spy)
    answer = _call(env, tool, {**PAYLOADS[tool](env.ids), KEY: STRING_FORM})
    assert _why_not_success(answer) is None, answer
    assert seen and all(KEY not in kwargs for kwargs in seen), seen


def test_t4_the_key_does_not_reach_the_summaries_body(env, monkeypatch):
    """C3, on engram_set_recall_summaries. Its body reads the payload itself, so the spy is on the dict it reads:
    the key is gone from it when the call ends."""
    import sys
    module = sys.modules["engram_recall_summaries"]
    env.arm()
    parsed = []

    class SpyJson:
        def __getattr__(self, name):
            return getattr(json, name)

        def loads(self, text, *args, **kwargs):
            value = json.loads(text, *args, **kwargs)
            if isinstance(value, dict) and "summaries" in value:
                parsed.append(value)
            return value

    monkeypatch.setattr(module, "json", SpyJson())
    answer = _call(env, "engram_set_recall_summaries",
                   {**PAYLOADS["engram_set_recall_summaries"](env.ids), KEY: STRING_FORM})
    assert _why_not_success(answer) is None, answer
    assert len(parsed) == 1 and KEY not in parsed[0], parsed


def _owner_tools(env) -> list:
    """The tools with an owner path, from the owner's own method registries."""
    registered = set(env.eo.WRITE_METHODS) | set(env.eo.TOOL_READ_METHODS)
    return sorted(set(_payload_tools(env)) & registered)


@requires_linux_owner
def test_t5_with_the_owner_flags_on_the_key_changes_no_answer(env):
    """C1 through the owner, both forms of the value."""
    tools = _owner_tools(env)
    print(f"\nowner-path tools ({len(tools)}): {tools}")
    assert tools
    _report(_compare(env, tools, STRING_FORM, owner=True) + _compare(env, tools, LIST_FORM, owner=True))


@requires_linux_owner
def test_t5_on_the_owner_socket_the_key_changes_no_answer(env):
    """C1 for the tools the server does not send to the owner: the same request on the owner's socket. The owner's
    read connection is read-only, so the call asks for no refresh of the recall stamps."""
    failures = []
    for tool in sorted(SERVER_RUNS_ITSELF):
        answers = []
        for extra in ({}, {KEY: STRING_FORM}, {KEY: LIST_FORM}):
            env.arm()
            env.owner_flags_on()
            text = json.dumps({**PAYLOADS[tool](env.ids), "refresh_recall": False, **extra})
            params = {"payload_json": text, "vectors": env.srv._surface_vectors(text)}
            with env.owner() as o:
                reply = env.ec.read(tool, params, timeout=8.0, socket_path=env.ec.socket_path_for_home(env.home))
                assert tool in served(o), served(o)
            assert isinstance(reply, env.ec.Ok), reply
            answers.append(_normalised(reply.result, env.home))
        assert _why_not_success(answers[0]) is None, answers[0]
        failures += [f"{tool}: differs: {a[:600]} / {answers[0][:600]}" for a in answers[1:] if a != answers[0]]
    _report(failures)


@requires_linux_owner
def test_t5_with_the_owner_flags_on_a_malformed_value_is_refused(env):
    """C2 through the owner."""
    _report(_malformed(env, _owner_tools(env), owner=True))
