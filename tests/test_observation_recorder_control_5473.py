"""The control of the recorder (part of #5473, PR A): it must be able to say NO.

For each compared surface ONE difference is planted in the code under replay, and the case is replayed twice, once
as it is and once with the plant. The recorder must name the planted surface as different, and name no surface
for two replays that are the same. A plant is a wrapper installed in the case's setup; it changes only what its
cell says. (Some plants reach a second surface on the way; the cell then asserts the planted one is among those named
and lists the others it expects.)

The case is `pred_event_new`: a predictive call on a new url, which writes the three rows, an edge, history rows, and
hands one event to the emitter.
"""
import sqlite3
import sys

import pytest

import observation_recorder_5473 as rec
from observation_cases_5473 import CASES

CASE = next(c for c in CASES if c.name == "pred_event_new")


def planted(case, plant):
    def setup(env):
        ctx = case.setup(env) if case.setup else {}
        plant(env)
        return ctx

    return rec.Case(case.name + "+plant", case.call, setup)


def _wrap_stamp(env, after):
    real = env.core._stamp_new_node

    def stamp(conn, node_id, *a, **k):
        out = real(conn, node_id, *a, **k)
        after(conn, node_id)
        return out

    env.mp.setattr(env.core, "_stamp_new_node", stamp)


def p_reply_key_order(env):
    real = env.core._strip_agent_facing
    env.mp.setattr(env.core, "_strip_agent_facing", lambda obj: dict(reversed(list(real(obj).items()))))


def p_node_column(env):
    _wrap_stamp(env, lambda conn, nid: conn.execute(
        "UPDATE nodes SET importance_base = importance_base + 0.125 WHERE id = ?", (nid,)))


def p_extra_edge(env):
    real = env.core._insert_cites_edge

    def edge(conn, source, target, now):
        real(conn, source, target, now)
        conn.execute("INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, 'supports', ?)",
                     (source, target, now))

    env.mp.setattr(env.core, "_insert_cites_edge", edge)


def p_history_detail(env):
    real = env.core._log_edit
    env.mp.setattr(env.core, "_log_edit", lambda conn, action, nid, ntype, details, *a, **k: real(
        conn, action, nid, ntype, {**details, "planted": 1}, *a, **k))


def p_burn_an_id(env):
    _wrap_stamp(env, lambda conn, nid: env.core._next_id(conn, "lesson"))


def p_restore_state(env):
    _wrap_stamp(env, lambda conn, nid: conn.execute(
        "INSERT INTO embedding_restore_state (singleton_key, not_fully_restored, null_count, cause, updated_at) "
        "VALUES (1, 1, 7, 'planted', 'x') ON CONFLICT(singleton_key) DO UPDATE SET null_count = 7"))


def p_anchoring_line(env):
    real = env.obs._log_anchoring_advisory
    env.mp.setattr(env.obs, "_log_anchoring_advisory", lambda entry: real({**entry, "planted": True}))


def p_event_data(env):
    real = env.obs.emit_if_initialized

    def emit(**kw):
        return real(**{**kw, "data": {**kw["data"], "result_status": "planted"}})

    env.mp.setattr(env.obs, "emit_if_initialized", emit)


def p_extra_embedder_call(env):
    real = env.core._similarity_probe_vector

    def probe(claim):
        env.core._embedder.embed("a planted extra text", "any-model")
        return real(claim)

    env.mp.setattr(env.core, "_similarity_probe_vector", probe)


def p_stderr_line(env):
    real = env.obs._anchoring_measurement

    def measure(*a, **k):
        print("a planted line", file=sys.stderr)
        return real(*a, **k)

    env.mp.setattr(env.obs, "_anchoring_measurement", measure)


def p_fixture_row(env):
    rec.fx_person(env, "A Planted Person")


# surface -> (plant, the other surfaces this plant is expected to reach, if any)
PLANTS = {
    "reply": (p_reply_key_order, ()),
    "nodes": (p_node_column, ()),
    "edges": (p_extra_edge, ()),
    "edit_history": (p_history_detail, ()),
    "sequences": (p_burn_an_id, ()),
    "embedding_restore_state": (p_restore_state, ()),
    "anchoring_log": (p_anchoring_line, ()),
    "events": (p_event_data, ()),
    "calls": (p_extra_embedder_call, ()),
    "stderr": (p_stderr_line, ()),
    "fixture": (p_fixture_row, ()),
}


def _replay_twice(tmp_path_factory, plain, other):
    out = []
    for i, case in enumerate((plain, other)):
        with pytest.MonkeyPatch.context() as mp:
            out.append(rec.replay(case, tmp_path_factory.mktemp(f"control{i}"), mp))
    return out


def test_two_replays_of_the_same_case_name_no_difference(tmp_path_factory):
    a, b = _replay_twice(tmp_path_factory, CASE, CASE)
    assert rec.differing_surfaces(a, b) == []


def test_the_plants_cover_every_compared_surface():
    assert sorted(PLANTS) == sorted(rec.SURFACES)


@pytest.mark.parametrize("surface", sorted(PLANTS))
def test_a_planted_difference_on_one_surface_is_named(surface, tmp_path_factory):
    plant, also = PLANTS[surface]
    clean, dirty = _replay_twice(tmp_path_factory, CASE, planted(CASE, plant))
    named = rec.differing_surfaces(clean, dirty)
    assert surface in named, f"a difference planted on {surface} was not seen: {named}"
    assert sorted(named) == sorted([surface, *also]), named


@pytest.mark.parametrize("surface", sorted(PLANTS))
def test_the_stored_recording_names_a_planted_difference_too(surface, tmp_path_factory):
    """The same plants, against the STORED recording (the data file, its string table and its loader), not against a
    second replay: a loader that dropped a surface, or a table that put a string back wrong, would show here."""
    recorded = rec.load_recordings()[CASE.name]
    plant, also = PLANTS[surface]
    with pytest.MonkeyPatch.context() as mp:
        dirty = rec.replay(planted(CASE, plant), tmp_path_factory.mktemp("stored"), mp)
    assert sorted(rec.differing_surfaces(recorded, dirty)) == sorted([surface, *also])


def test_the_stored_recording_equals_a_clean_replay(tmp_path_factory):
    recorded = rec.load_recordings()[CASE.name]
    with pytest.MonkeyPatch.context() as mp:
        clean = rec.replay(CASE, tmp_path_factory.mktemp("stored-clean"), mp)
    assert rec.differing_surfaces(recorded, clean) == []
