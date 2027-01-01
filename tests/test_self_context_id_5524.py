"""A context id that names the node being created is like any other unknown context id (#5524).

The creator inserts its node first and only then checks whether each context id exists, so an id guessed in advance
(the next one of its prefix) passed the check and an `about` edge from the node to itself was written. The contract:
the id is silently dropped (no edge, not listed in the reply's used context, no reward), and the rest of the call is
unchanged, an ordinary unknown id included. One cell per creator that writes context edges, on the direct path, and
on the owner's path for the tools the owner serves. Each cell guesses the next id and passes it twice, among a real
one, an earlier node with the same prefix and an unknown one, so only the self id (every copy of it) may go.
"""
from __future__ import annotations

import json

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import ABSENT, query
from _s43_harness import FLAG_KEY, env

__all__ = ["env"]  # the module fixture, from the harness

UNKNOWN = "zz_9999"

# tool -> (node type, id key of the reply, context field, does the reply list every passed id?, payload(ids))
# `lists_passed`: an unknown id is listed in `context_nodes` today, and stays listed; the others list only linked ids.
CREATORS = {
    "engram_derive": ("derivation", "derivation_id", "context_ids", False, lambda i: {
        "claim": "a derived claim", "supporting_ids": f"{i['o1']},{i['o2']}", "logical_chain": "both hold"}),
    "engram_ask": ("question", "question_id", "context_ids", True, lambda i: {"question": "is it so?"}),
    "engram_add_axiom": ("axiom", "axiom_id", "context_ids", True, lambda i: {"claim": "taken", "basis": "why"}),
    "engram_add_definition": ("definition", "definition_id", "context_ids", True, lambda i: {
        "term": "a term", "definition": "what it means"}),
    "engram_add_conjecture": ("conjecture", "conjecture_id", "context_ids", True, lambda i: {
        "claim": "maybe", "basis": "a hunch"}),
    "engram_add_goal": ("goal", "goal_id", "context_ids", True, lambda i: {"claim": "reach it", "motivation": "why"}),
    "engram_add_lesson": ("lesson", "lesson_id", "context_ids", True, lambda i: {
        "claim": "check the artifact before reporting", "incident_ids": i["o1"],
        "scaffolding_nudge": "check it first", "logical_chain": "it went wrong once"}),
    "engram_add_person": ("person", "person_id", "context_ids", True, lambda i: {
        "name": "A Person", "relation": "colleague"}),
    "engram_report_feeling": ("feeling_report", "feeling_id", "context_ids", False, lambda i: {
        "reported_state": "calm", "trigger": "a quiet run"}),
    "engram_add_task": ("task", "task_id", "implements_ids", False, lambda i: {"description": "do the thing"}),
}
OWNER_TOOLS = ["engram_derive", "engram_ask", "engram_add_axiom", "engram_add_definition", "engram_add_conjecture",
               "engram_add_goal", "engram_add_person", "engram_add_task", "engram_report_feeling",
               "engram_add_lesson"]


def _next_id(env, node_type: str) -> str:
    prefix = env.core.TYPE_PREFIX[node_type]
    rows = query(env.home, "SELECT last_num FROM sequences WHERE node_type = ?", (prefix,))
    return f"{prefix}_{(rows[0][0] if rows else 0) + 1:04d}"


def _create(env, tool: str, context: list) -> dict:
    _type, _key, field, _lists, payload = CREATORS[tool]
    return json.loads(env.call(tool, json.dumps({**payload(env.ids), field: ",".join(context)})))


def _out_edges(env, node_id: str) -> list:
    return sorted(query(env.home, "SELECT target_id, relation FROM edges WHERE source_id = ?", (node_id,)))


def _utility(env, node_id: str) -> float:
    return query(env.home, "SELECT utility_score FROM nodes WHERE id = ?", (node_id,))[0][0]


def _check(env, tool: str) -> None:
    node_type, key, _field, lists_passed, _payload = CREATORS[tool]
    real = env.ids["o0"]
    # An earlier node of the same type, so it shares the self id's prefix and must stay. Context edges take a target
    # of any node type (`_insert_context_edge`), `implements_ids` included, so this holds for every creator.
    made = _create(env, tool, [])
    assert key in made, made
    seed = made[key]
    # The same call with no self id, to say what "unchanged" is.
    control = _create(env, tool, [real, seed, UNKNOWN])
    assert key in control, control
    guess = _next_id(env, node_type)
    reply = _create(env, tool, [real, guess, seed, UNKNOWN, guess])
    assert reply.get(key) == guess, reply  # or the cell guessed wrong and shows nothing

    edges = _out_edges(env, guess)
    assert (real, "about") in edges, edges
    assert (seed, "about") in edges, edges
    assert guess not in [target for target, _ in edges], edges
    assert edges == _out_edges(env, control[key])
    assert _utility(env, guess) == _utility(env, control[key])
    assert reply.get("context_nodes") == control.get("context_nodes")
    assert reply.get("implements") == control.get("implements")
    if "context_nodes" in reply:
        assert reply["context_nodes"] == ([real, seed, UNKNOWN] if lists_passed else [real, seed])


@pytest.mark.parametrize("tool", CREATORS)
def test_a_self_context_id_is_an_unknown_one_on_the_direct_path(env, tool):
    env.arm()
    env.set_flag(ABSENT)
    _check(env, tool)


@requires_linux_owner
@pytest.mark.parametrize("tool", OWNER_TOOLS)
def test_a_self_context_id_is_an_unknown_one_under_the_owner(env, tool):
    env.arm()
    env.set_flag(True, FLAG_KEY)  # off by default
    with env.owner() as owner:
        _check(env, tool)
        assert [m for m, _ in owner.seen].count(tool) == 3, [m for m, _ in owner.seen]  # the owner served all three


def test_control_a_self_id_in_bears_on_is_refused_as_not_found(env):
    """CONTROL. `bears_on` is strict and is checked before the question is inserted, so its own id is not there."""
    env.arm()
    env.set_flag(ABSENT)
    guess = _next_id(env, "question")
    reply = json.loads(env.call("engram_ask", json.dumps({"question": "is it so?", "bears_on": guess})))
    assert f"bears_on target '{guess}' not found" in reply["error"], reply
    assert query(env.home, "SELECT COUNT(*) FROM nodes WHERE id = ?", (guess,)) == [(0,)]
