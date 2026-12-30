"""A fault at each statement of the write leaves nothing (part of #5473, PR A; row 13 of the brief's table).

`arm_fault` counts the statements run through `connection.execute` from the first write statement to the first
COMMIT, on every connection, and makes the n-th one raise `sqlite3.OperationalError` before it runs. The counts below
were MEASURED (first on the body before the cut); a change in the number of statements is a change of the write and must be
looked at, so the count is pinned.

What the code does with a failing statement (measured, kept as it is):
  * a statement that is not one of the three kinds in `ABSORBED_KINDS` raises out of the call, and the store is then
    as it was (for the batch: the failed item left nothing, the item before it stays);
  * the three kinds are best-effort by design and the call goes on, commits and answers normally: the store of the
    vector (`UPDATE nodes SET embedding`, answered with an `embedding_failure` block), its mirror in `vec_nodes`, and
    the history row (`INSERT INTO edit_history`).
So "nothing written" is asserted for every statement that is not in that set, and the set itself is pinned.
"""
import contextlib
import io
import sqlite3
import sys

import pytest

import observation_recorder_5473 as rec
from observation_recorder_5473 import P, build_env, fx_evidence, snapshot
from test_observation_one_transaction_5473 import CLAIM, INTERP, QUOTE, TITLE, URL

# family -> statements counted on a clean run
# (batch_second_item: only the statements while item two runs)
ABSORBED_KINDS = {"UPDATE nodes SET embedding", "SELECT 1 FROM vec_nodes", "INSERT INTO vec_nodes",
                  "INSERT INTO edit_history"}
# After the cut each count is one higher than measured on the old body (25, 12, 39, 12): the write step reads the
# evidence row's source_type in every call, where the old body read it only when there were similar matches.
MEASURED = {"new_url": 26, "found_url": 13, "predictive_new_event_metadata": 40, "batch_second_item": 13}


def kind_of(sql: str) -> str:
    """The statement as a short name: one of ABSORBED_KINDS when it starts with one, else its first four words."""
    for kind in ABSORBED_KINDS:
        if sql.startswith(kind):
            return kind
    return " ".join(sql.split()[:4])


def run_family(family, tmp_path, mp, target):
    env = build_env(tmp_path, mp)
    knobs = rec.arm_recorder(env)
    obs = env.obs
    if family == "found_url":
        fx_evidence(env)
    only_item = 1 if family == "batch_second_item" else None
    state = rec.arm_fault(env, target, only_item=only_item)
    before = snapshot(env)
    error, reply = None, None
    with contextlib.redirect_stderr(io.StringIO()):
        try:
            if family == "batch_second_item":
                items = [rec.item(claim=CLAIM), rec.item(claim=CLAIM + " Second item.")]
                reply = obs._add_observation_batch_impl(observations_json=rec.items_json(items), url=URL, title=TITLE)
            elif family == "predictive_new_event_metadata":
                reply = obs._add_observation_impl(**P(is_predictive=True, predicted_event=rec.EVENT,
                                                      resolution_timeframe="by autumn", evidence_type="web_page"))
            else:
                reply = obs._add_observation_impl(**P())
        except sqlite3.OperationalError as exc:
            error = exc
    return env, state, before, error, reply, knobs


@pytest.mark.parametrize("family", sorted(MEASURED))
def test_a_fault_at_every_statement_of_the_write_leaves_nothing(family, tmp_path_factory, monkeypatch):
    """Green because every row of the write is in the one transaction: a statement that fails and is not one of the
    pinned best-effort kinds raises out of the call, and the connection's close leaves the store (and the anchoring log
    and the events) as it was; for the batch, only the failed item is gone."""
    with monkeypatch.context() as mp:
        env, state, _, error, reply, _ = run_family(family, tmp_path_factory.mktemp("clean"), mp, 0)
    total = state["n"]
    assert error is None, error
    assert total == MEASURED[family], f"{family}: {total} statements counted, pinned {MEASURED[family]}"
    kinds_raised, kinds_absorbed = set(), set()
    for n in range(1, total + 1):
        with monkeypatch.context() as mp:
            env, state, before, error, reply, knobs = run_family(family, tmp_path_factory.mktemp(f"f{n}"), mp, n)
            changes = rec.delta(before, snapshot(env))
        kind = kind_of(state["faulted"])
        if error is None:
            kinds_absorbed.add(kind)
            assert kind in ABSORBED_KINDS, (family, n, kind, reply)
            assert changes, (family, n, kind)
            continue
        kinds_raised.add(kind)
        assert isinstance(error, sqlite3.OperationalError), (family, n, error)
        assert kind not in ABSORBED_KINDS, (family, n, kind, "raised")
        if family == "batch_second_item":
            added = changes.get("nodes", {}).get("added", [])
            assert sorted(r["type"] for r in added) == ["evidence", "observation_factual"], (n, added)
            assert [r["claim"] for r in added if r["type"] == "observation_factual"] == [CLAIM], (n, added)
            assert len(rec._anchoring_lines(env)) == 1, n
        else:
            assert changes == {}, (family, n, kind, changes)
            assert rec._anchoring_lines(env) == [] and knobs.emitted == [], (family, n)
    assert kinds_absorbed <= ABSORBED_KINDS and kinds_raised.isdisjoint(ABSORBED_KINDS)
