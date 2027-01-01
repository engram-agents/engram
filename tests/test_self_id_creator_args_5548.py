"""A hierarchy or grounding argument that names the node being created is like any other unknown id (#5548).

`add_task`, `add_cornerstone` and `outgrow_cornerstone` insert their node first and only then look the given ids up,
so a guessed next id passed the check and an edge from the node to itself was written. Each call keeps what it does
with an unknown id: `parent_task_id` refuses the whole call, while the two cornerstone arguments leave the id unlinked
and report it in `missing_supporting_ids`. `add_task` and `add_cornerstone` are also run on the engramd owner's path;
`outgrow_cornerstone` has no owner-served path.
"""
from __future__ import annotations

import json

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import ABSENT, query
from _s43_harness import FLAG_KEY, env
from test_self_context_id_5524 import UNKNOWN, _next_id, _out_edges, _utility

__all__ = ["env"]  # the module fixture, from the harness


@pytest.fixture
def direct(env):
    env.arm()
    env.set_flag(ABSENT)
    return env


def _call(env, tool: str, **payload) -> dict:
    return json.loads(env.call(tool, json.dumps(payload)))


def _exists(env, node_id: str) -> bool:
    return query(env.home, "SELECT COUNT(*) FROM nodes WHERE id = ?", (node_id,)) != [(0,)]


def _metadata(env, node_id: str) -> dict:
    return json.loads(query(env.home, "SELECT metadata FROM nodes WHERE id = ?", (node_id,))[0][0])


def _count(env, table: str) -> int:
    return query(env.home, f"SELECT COUNT(*) FROM {table}")[0][0]


def _check_task(env) -> tuple:
    goal = _call(env, "engram_add_goal", claim="reach it", motivation="why")["goal_id"]
    parent = _call(env, "engram_add_task", description="an earlier task")["task_id"]
    rest = {"description": "do the thing", "goal_id": goal, "implements_ids": env.ids["o0"]}

    unknown = _call(env, "engram_add_task", parent_task_id=UNKNOWN, **rest)
    assert unknown == {"error": f"Parent task '{UNKNOWN}' not found or not a task."}
    before = (_count(env, "nodes"), _count(env, "edges"), _utility(env, env.ids["o0"]), _utility(env, goal))

    guess = _next_id(env, "task")
    reply = _call(env, "engram_add_task", parent_task_id=guess, **rest)

    assert reply == {"error": unknown["error"].replace(UNKNOWN, guess)}
    assert not _exists(env, guess)
    assert _out_edges(env, guess) == []
    assert (_count(env, "nodes"), _count(env, "edges"), _utility(env, env.ids["o0"]), _utility(env, goal)) == before

    # An earlier task, which shares the refused id's prefix, is still a parent.
    made = _call(env, "engram_add_task", parent_task_id=parent, **rest)
    assert made["task_id"] == guess and made["parent_task"] == parent, made
    assert (parent, "subtask_of") in _out_edges(env, guess)
    assert _metadata(env, parent)["scope"] == "milestone"
    assert _metadata(env, guess)["scope"] == "routine"
    return reply, made


def test_a_task_naming_itself_as_parent_is_refused_like_an_unknown_parent(direct):
    _check_task(direct)


@requires_linux_owner
def test_a_task_naming_itself_as_parent_gets_the_same_replies_under_the_owner(direct):
    env = direct
    off = _check_task(env)
    env.arm()  # a new store, so both paths guess the same id
    env.set_flag(True, FLAG_KEY)
    with env.owner() as owner:
        on = _check_task(env)
        assert [m for m, _ in owner.seen].count("engram_add_task") == 4, [m for m, _ in owner.seen]
    assert on == off and [list(reply) for reply in on] == [list(reply) for reply in off]


def _cornerstone(env, **payload) -> dict:
    return _call(env, "engram_add_cornerstone", tag="t", title="a title", new_frame="a frame", **payload)


def _check_cornerstone(env) -> dict:
    real = env.ids["o0"]
    seed = _cornerstone(env)["cornerstone_id"]  # an earlier node with the self id's prefix
    control = _cornerstone(env, supporting_ids=",".join([real, seed, UNKNOWN]))
    before = (_utility(env, real), _utility(env, seed))

    guess = _next_id(env, "cornerstone")
    reply = _cornerstone(env, supporting_ids=",".join([real, guess, seed, UNKNOWN, guess]))

    assert reply["cornerstone_id"] == guess, reply  # or the cell guessed wrong and shows nothing
    assert reply["supporting_nodes"] == [real, seed] == control["supporting_nodes"]
    assert reply["missing_supporting_ids"] == [guess, UNKNOWN, guess]
    assert _out_edges(env, guess) == _out_edges(env, control["cornerstone_id"])
    assert _out_edges(env, guess) == sorted([(real, "supported_by"), (seed, "supported_by")])
    assert _utility(env, guess) == _utility(env, control["cornerstone_id"])
    assert _utility(env, real) > before[0] and _utility(env, seed) > before[1]
    return reply


def test_a_cornerstone_naming_itself_as_support_reports_it_missing(direct):
    _check_cornerstone(direct)


@requires_linux_owner
def test_a_cornerstone_naming_itself_as_support_gets_the_same_reply_under_the_owner(direct):
    env = direct
    off = _check_cornerstone(env)
    env.arm()  # a new store, so both paths guess the same id
    env.set_flag(True, FLAG_KEY)
    with env.owner() as owner:
        on = _check_cornerstone(env)
        assert [m for m, _ in owner.seen].count("engram_add_cornerstone") == 3, [m for m, _ in owner.seen]
    assert on == off and list(on) == list(off)


def test_an_outgrowth_naming_itself_as_support_reports_it_missing(direct):
    env = direct
    real, inherited = env.ids["o0"], env.ids["o1"]
    seed = _cornerstone(env)["cornerstone_id"]
    old = [_cornerstone(env, supporting_ids=inherited)["cornerstone_id"] for _ in range(2)]

    def outgrow(old_id: str, support: list) -> dict:
        return _call(env, "engram_outgrow_cornerstone", old_cornerstone_id=old_id, new_new_frame="a newer frame",
                     new_supporting_ids=",".join(support))

    control = outgrow(old[0], [real, seed, UNKNOWN])
    guess = _next_id(env, "cornerstone")
    reply = outgrow(old[1], [real, guess, seed, UNKNOWN, guess])

    assert reply["new_cornerstone_id"] == guess, reply
    assert reply["supporting_nodes_linked"] == [inherited, real, seed] == control["supporting_nodes_linked"]
    assert reply["missing_supporting_ids"] == [guess, UNKNOWN]
    assert reply["additional_supports"] == [real, guess, seed, UNKNOWN, guess]  # the echo of what was passed
    supports = sorted((t, r) for t, r in _out_edges(env, guess) if r == "supported_by")
    assert supports == sorted((i, "supported_by") for i in (inherited, real, seed))
    assert guess not in [target for target, _ in _out_edges(env, guess)]
    assert _utility(env, guess) == _utility(env, control["new_cornerstone_id"])
