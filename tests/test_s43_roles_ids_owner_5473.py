"""The owner takes a SET of vector blocks by role, and follows several new ids (part of #5473, F1 piece 3b, PR 1).

Written after the code; what each cell catches was shown with wrong versions. No tool sends a set yet and no wire field carries one: the cells call
`_tool_write_execute` through the owner's own write scaffold, with a stand-in body where a body must stamp by role.
Each docstring names the wrong build the cell is there for. "Never embeds" is a counter on the embedder.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import ledger_rows, query, store_rows, tool_writes
from _s43_harness import env  # noqa: F401  (the module fixture)
from test_prepared_roles_5473 import ROLES, TEXTS, add_row, blk, distinct

TOOL = "engram_ask"  # the carrier: a create op whose body the cells replace
NEW, OLD_TITLE = "PLANT-new-title", "PLANT-old-title"


# --- pure: the ids a create follows and the read-back of them -------------------------------------------------------


def _old_snapshot(tw, conn, ids, node_id):
    """The create snapshot as it was before this change, written here by hand."""
    claim = [tuple(r) for r in conn.execute("SELECT type, claim FROM nodes WHERE id = ?", (node_id,)).fetchall()]
    return claim + tw.write_snapshot(conn, sorted(set(ids) | {node_id}))


@pytest.fixture
def store(env):
    env.arm()
    conn = sqlite3.connect(str(env.home / "knowledge.db"))
    try:
        yield conn
    finally:
        conn.close()


def _trio(env, conn):
    """A new observation row, a new evidence row and a new prediction row with planted texts, and their ids."""
    ids = {r: add_row(env, conn, r, f"PLANT-{r}-text") for r in ROLES}
    conn.execute("UPDATE nodes SET source_url = 'https://PLANT.example.org/x' WHERE id = ?", (ids["evidence"],))
    conn.commit()
    return ids


def test_control_one_id_gives_what_it_always_gave(env, store):
    """CONTROL (R7). For every node of the store that is not an evidence or prediction row, the snapshot of one id
    (as a list or as a bare id) equals the hand-written old formula. Wrong build: a changed shape for one id."""
    tw = tool_writes()
    nodes = store.execute("SELECT id FROM nodes WHERE type NOT IN ('evidence', 'prediction')").fetchall()
    assert len(nodes) > 10
    for (node_id,) in nodes:
        ids = [node_id, "something-else"]
        want = _old_snapshot(tw, store, ids, node_id)
        assert tw.create_snapshot(store, ids, [node_id]) == want
        assert tw.create_snapshot(store, ids, node_id) == want


def test_control_every_create_still_declares_one_id_and_follows_it(env, store):
    """CONTROL (R7). For every tool in CREATE_WRITES `created_ids` is the one id of `CREATED_ID_KEYS`; a reply
    without it is the KeyError it was."""
    tw = tool_writes()
    assert tw.MENTIONED_ID_KEYS == {"engram_add_observation": ("evidence_id", "prediction_id")}
    any_id = store.execute("SELECT id FROM nodes LIMIT 1").fetchone()[0]
    for tool in sorted(tw.CREATE_WRITES):
        # an id a tool declares as MENTIONED must be a real node id; any other `evidence_id` is not read
        reply = {tw.CREATED_ID_KEYS[tool]: any_id, "evidence_id": "ignored",
                 **{key: any_id for key in tw.MENTIONED_ID_KEYS.get(tool, ())}}
        assert tw.created_ids(store, tool, reply) == [any_id]
        with pytest.raises(KeyError):
            tw.created_ids(store, tool, {})


@pytest.mark.parametrize("form", ["observation_only", "with_evidence", "with_evidence_and_prediction"])
def test_each_new_row_is_noticed_alone(env, store, form):
    """R7. Observation only, observation + new evidence, observation + new evidence + new prediction: each row,
    lost or changed ALONE, changes the snapshot; the same state twice does not. Evidence: url, title, metadata
    each alone. Prediction: its event. Wrong build: only the first id followed; or the evidence/prediction text not
    held; or a claim read for rows that have none."""
    tw = tool_writes()
    ids = _trio(env, store)
    new = {"observation_only": ["observation"], "with_evidence": ["observation", "evidence"],
           "with_evidence_and_prediction": list(ROLES)}[form]
    new_ids = [ids[r] for r in new]
    mentioned = [ids["evidence"], ids["prediction"]]  # the reply mentions them whether they are followed or not
    base = tw.create_snapshot(store, mentioned, new_ids)
    assert tw.create_snapshot(store, mentioned, new_ids) == base
    changes = {"observation lost": ("DELETE FROM nodes WHERE id = ?", ids["observation"], True),
               "observation claim": ("UPDATE nodes SET claim = 'PLANT-other' WHERE id = ?", ids["observation"], True),
               "evidence lost": ("DELETE FROM nodes WHERE id = ?", ids["evidence"], True),
               "evidence url": ("UPDATE nodes SET source_url = 'https://PLANT.example.org/y' WHERE id = ?",
                                ids["evidence"], "evidence" in new),
               "evidence title": ("UPDATE nodes SET source_title = 'PLANT-other' WHERE id = ?", ids["evidence"],
                                  "evidence" in new),
               "evidence metadata": ("UPDATE nodes SET metadata = '{\"k\": 1}' WHERE id = ?", ids["evidence"], True),
               "prediction lost": ("DELETE FROM nodes WHERE id = ?", ids["prediction"], True),
               "prediction event": ("UPDATE nodes SET predicted_event = 'PLANT-other' WHERE id = ?",
                                    ids["prediction"], "prediction" in new)}
    for name, (sql, node_id, noticed) in changes.items():
        store.execute("SAVEPOINT cell")
        store.execute(sql, (node_id,))
        after = tw.create_snapshot(store, mentioned, new_ids)
        store.execute("ROLLBACK TO cell")
        store.execute("RELEASE cell")
        # a row the reply mentions is noticed when it is lost or its metadata changes; its texts only when followed
        assert (after != base) == noticed, (form, name)


@pytest.mark.parametrize("role", ROLES)
def test_a_new_row_the_reply_does_not_mention_is_followed_whole(env, store, role):
    """R7 (written after the code, from a peer's wrong version). `new_ids` alone is enough: with nothing in `ids` a
    change of the metadata of each new row, which its own text does not show, changes the snapshot. Wrong build:
    `write_snapshot` given only the first new id."""
    tw = tool_writes()
    ids = _trio(env, store)
    new_ids = [ids[r] for r in ROLES]
    base = tw.create_snapshot(store, [], new_ids)
    store.execute("UPDATE nodes SET metadata = '{\"k\": 1}' WHERE id = ?", (ids[role],))
    assert tw.create_snapshot(store, [], new_ids) != base


def test_the_snapshot_holds_the_evidence_and_prediction_texts_as_digests_only(env, store):
    """R7. The url and title of an evidence row and the event of a prediction are held as sha256 only. Wrong
    build: the text itself in the snapshot (it is compared and dropped, never stored or returned)."""
    tw = tool_writes()
    ids = _trio(env, store)
    held = repr(tw.create_snapshot(store, [], [ids["evidence"], ids["prediction"]]))
    assert "PLANT" not in held.replace("PLANT-observation-text", "")
    assert tw._digest("PLANT-evidence-text") in held and tw._digest("PLANT-prediction-text") in held


def test_a_mentioned_old_row_is_no_error_and_is_followed(env, store, monkeypatch):
    """R7 (`evidence_id` present but the row is OLD; `prediction_id` linked to an existing one). No error: the ids
    are ones the call mentions. Wrong build: an id that predates the call refused, or called new."""
    tw = tool_writes()
    ids = _trio(env, store)
    monkeypatch.setitem(tw.CREATED_ID_KEYS, TOOL, "observation_id")
    monkeypatch.setitem(tw.MENTIONED_ID_KEYS, TOOL, ("evidence_id", "prediction_id"))
    reply = {"observation_id": ids["observation"], "evidence_id": ids["evidence"], "prediction_id": ids["prediction"]}
    assert tw.created_ids(store, TOOL, reply) == [ids["observation"], ids["evidence"], ids["prediction"]]


def test_a_declared_key_the_reply_lacks_is_skipped(env, store, monkeypatch):
    """R7 key absent."""
    tw = tool_writes()
    ids = _trio(env, store)
    monkeypatch.setitem(tw.CREATED_ID_KEYS, TOOL, "observation_id")
    monkeypatch.setitem(tw.MENTIONED_ID_KEYS, TOOL, ("evidence_id", "prediction_id"))
    assert tw.created_ids(store, TOOL, {"observation_id": ids["observation"]}) == [ids["observation"]]
    assert tw.created_ids(store, TOOL, {"observation_id": ids["observation"], "prediction_id": ids["prediction"]}) \
        == [ids["observation"], ids["prediction"]]


@pytest.mark.parametrize("value", [None, "", 7, 7.5, True, [], {}, "not-an-id", "ob_12", "ob_" + "0001 ", "OB_" + "0001",
                                   "PLANT-secret-value"])
def test_a_declared_value_that_is_no_node_id_is_an_error_by_name(env, store, monkeypatch, value):
    """R7 (null, empty, a number, not shaped like a node id). The error names the key and does not repeat the
    value. Wrong build: `str(value)` looked up and skipped; a loose match."""
    tw = tool_writes()
    ids = _trio(env, store)
    monkeypatch.setitem(tw.CREATED_ID_KEYS, TOOL, "observation_id")
    monkeypatch.setitem(tw.MENTIONED_ID_KEYS, TOOL, ("evidence_id",))
    with pytest.raises(tw.CreatedIdRefused) as caught:
        tw.created_ids(store, TOOL, {"observation_id": ids["observation"], "evidence_id": value})
    assert "evidence_id" in str(caught.value) and "PLANT-secret" not in str(caught.value)


def test_a_declared_id_that_no_row_has_is_an_error_by_name_and_a_lost_row_never_holds(env, store, monkeypatch):
    """R7. An id shaped right that no row has is refused; and after a followed row is lost the snapshot differs."""
    tw = tool_writes()
    ids = _trio(env, store)
    monkeypatch.setitem(tw.CREATED_ID_KEYS, TOOL, "observation_id")
    monkeypatch.setitem(tw.MENTIONED_ID_KEYS, TOOL, ("evidence_id",))
    missing = "ev_" + "9" * 6
    with pytest.raises(tw.CreatedIdRefused) as caught:
        tw.created_ids(store, TOOL, {"observation_id": ids["observation"], "evidence_id": missing})
    assert "evidence_id" in str(caught.value) and missing not in str(caught.value)
    before = tw.create_snapshot(store, [], [ids["observation"], ids["evidence"]])
    store.execute("DELETE FROM nodes WHERE id = ?", (ids["evidence"],))
    assert tw.create_snapshot(store, [], [ids["observation"], ids["evidence"]]) != before


# --- the owner, with a set -----------------------------------------------------------------------------------------


def _text(i):
    return json.dumps({"question": f"PLANT-question {i}"})


def _entry(env, rid, text):
    return env.lg.Entry(TOOL, rid, env.lg.params_digest({"payload_json": text}))


def run(env, o, *, blocks=None, block=None, rid="cell-1", text=None):
    """`_tool_write_execute` inside the owner's own write scaffold, as `_handle_tool_write` runs it, with an
    allowlist that admits every statement (the carrier's own list does not know the new rows)."""
    tw, text = tool_writes(), text or _text(rid)
    entry = _entry(env, rid, text)
    return o._owner_write(
        TOOL, time.monotonic() + 30, lambda: env.eo._UseRewardGuard(allows=lambda *a: True, records=True),
        lambda conn, guard: o._tool_write_execute(conn, guard, tw, entry, text, block, blocks=blocks),
        intercept=None, busy_remedy="retry")


class Body:
    """The stand-in body: three rows, each stamped with its role. `tamper` runs after the rows exist."""

    def __init__(self, env, mp, roles=ROLES, tamper=None, mentioned=True):
        self.env, self.roles, self.tamper, self.ran, self.ids = env, roles, tamper, 0, {}
        tw = tool_writes()
        mp.setitem(tw.CREATED_ID_KEYS, TOOL, "observation_id")
        if mentioned:
            mp.setitem(tw.MENTIONED_ID_KEYS, TOOL, ("evidence_id", "prediction_id"))
        mp.setitem(env.lg.MINIMAL_FORMS, TOOL, lambda response: {"status": "ok"})
        mp.setattr(tw, "run_body", self)

    def __call__(self, tool, payload_json, finish=None):
        self.ran += 1
        core = self.env.core
        conn = core._get_db()
        for role in self.roles:
            self.ids[role] = add_row(self.env, conn, role, f"PLANT-{role}-body")
        for role in self.roles:
            core._stamp_new_node(conn, self.ids[role], role=role)
        if self.tamper:
            self.tamper(conn, self.ids)
        conn.commit()
        reply = {"status": "created", "observation_id": self.ids["observation"]}
        if "evidence" in self.ids:
            reply["evidence_id"] = self.ids["evidence"]
        if "prediction" in self.ids:
            reply["prediction_id"] = self.ids["prediction"]
        return finish(json.dumps(reply)) if finish else json.dumps(reply)


def body_blocks():
    texts = {r: f"PLANT-{r}-body" for r in ROLES}
    return {r: {**blk(t), "vector": distinct(r)} for r, t in texts.items()}


def nothing_written(env, before):
    assert store_rows(env.home) == before and ledger_rows(env.home, TOOL) == []


@requires_linux_owner
def test_a_set_of_three_blocks_is_stored_by_role_and_nothing_embeds(env, monkeypatch):
    """R1, R4. Three blocks with three vectors that are of no text: each stand-in row holds the vector of its own
    role, the verdict is durable, one ledger row, and the embedder was never called."""
    env.arm()
    fake = env.embedder(monkeypatch)
    body = Body(env, monkeypatch)
    with env.owner() as o:
        answer = run(env, o, blocks=body_blocks())
    assert answer["status"] == "ok" and answer["verdict"] == env.eo.LEDGER_DURABLE, answer
    got = {r: json.loads(query(env.home, "SELECT embedding FROM nodes WHERE id = ?", (body.ids[r],))[0][0])
           for r in ROLES}
    assert got == {r: distinct(r) for r in ROLES}
    logged = query(env.home, "SELECT node_id FROM edit_history WHERE action = 'created' ORDER BY id")
    assert sorted(row[0] for row in logged if row[0] in body.ids.values()) == sorted(body.ids.values())  # one each
    assert len(ledger_rows(env.home, TOOL)) == 1 and fake.embeds == []


@requires_linux_owner
def test_a_create_that_stamps_with_no_role_is_refused_inside_a_set(env, monkeypatch):
    """R2, R5. The real body of `engram_ask` stamps with no role: inside a set it is refused with the reason of its
    own, nothing is written, no ledger row, and the embedder is never called. Wrong build: such a stamp embeds."""
    env.arm()
    fake = env.embedder(monkeypatch)
    before = store_rows(env.home)
    with env.owner() as o:
        answer = run(env, o, blocks=body_blocks())
    assert answer["status"] == "rejected" and answer["reason"] == "stamp_names_no_role", answer
    nothing_written(env, before)
    assert fake.embeds == []


@requires_linux_owner
@pytest.mark.parametrize("missing", ROLES + ("all",))
def test_a_set_without_a_role_the_body_stamps_is_refused_by_name(env, monkeypatch, missing):
    """R2, R5 (one role of three; the empty set). Refused with the named reason, nothing kept, no ledger row, the
    embedder never called. Wrong build: the missing role embeds; the refusal is `tool_body_rolled_back`."""
    env.arm()
    fake = env.embedder(monkeypatch)
    Body(env, monkeypatch)
    blocks = {} if missing == "all" else {r: b for r, b in body_blocks().items() if r != missing}
    before = store_rows(env.home)
    with env.owner() as o:
        answer = run(env, o, blocks=blocks)
    assert answer["status"] == "rejected" and answer["reason"] == "no_block_for_role", answer
    first = "observation" if missing == "all" else missing  # the first stamp that finds no block
    assert answer["detail"] == f"the call has no vector block for its {first} row", answer
    nothing_written(env, before)
    assert fake.embeds == []


@requires_linux_owner
@pytest.mark.parametrize("roles", [("observation",), ("observation", "evidence"), ("observation", "prediction")])
def test_a_block_the_call_turns_out_not_to_need_is_left_unused(env, monkeypatch, roles):
    """R1, R5. The sender prepares all three blocks, and the body makes fewer rows (the evidence row was there
    already; no prediction). The write succeeds, the rows it made hold their own vectors, and nothing embeds. Wrong
    build: a block no stamp took refuses the call."""
    env.arm()
    fake = env.embedder(monkeypatch)
    body = Body(env, monkeypatch, roles=roles)
    with env.owner() as o:
        answer = run(env, o, blocks=body_blocks())
    assert answer["status"] == "ok" and answer["verdict"] == env.eo.LEDGER_DURABLE, answer
    assert set(body.ids) == set(roles)
    for role in roles:
        stored = query(env.home, "SELECT embedding FROM nodes WHERE id = ?", (body.ids[role],))[0][0]
        assert json.loads(stored) == distinct(role), role
    assert len(ledger_rows(env.home, TOOL)) == 1 and fake.embeds == []


@requires_linux_owner
def test_a_role_sent_with_a_null_value_is_a_role_with_no_block(env, monkeypatch):
    """R2, R4 at the owner. A null role the body does not stamp is left alone and the write succeeds; a null role it
    does stamp is refused by name. Wrong build: the check before BEGIN takes the null for a block that is no block
    (`invalid_blocks`)."""
    env.arm()
    fake = env.embedder(monkeypatch)
    only = {"observation": body_blocks()["observation"], "evidence": None, "prediction": None}
    before = store_rows(env.home)
    with env.owner() as o:
        Body(env, monkeypatch)
        refused = run(env, o, blocks=only, rid="stamped")
        assert refused["status"] == "rejected" and refused["reason"] == "no_block_for_role", refused
        nothing_written(env, before)
        Body(env, monkeypatch, roles=("observation",))
        answer = run(env, o, blocks=only, rid="not-stamped")
    assert answer["status"] == "ok" and answer["verdict"] == env.eo.LEDGER_DURABLE, answer
    assert fake.embeds == []


@requires_linux_owner
def test_an_unknown_role_is_refused_before_the_body_runs(env, monkeypatch):
    """R3. An unknown role beside good blocks: refused by name before BEGIN (the body never ran), nothing written.
    The refusal does not repeat the role name."""
    env.arm()
    body = Body(env, monkeypatch)
    before = store_rows(env.home)
    with env.owner() as o:
        answer = run(env, o, blocks={**body_blocks(), "PLANT-role": body_blocks()["evidence"]})
    assert answer["status"] == "rejected" and answer["reason"] == "unknown_role", answer
    assert "PLANT" not in json.dumps(answer) and body.ran == 0
    nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("bad", ["a string", [0.1] * 383, [], [True] + [0.1] * 383, ["x"] + [0.1] * 383,
                                 [float("nan")] + [0.1] * 383, [1e39] * 384, [0.0] * 384])
@pytest.mark.parametrize("role", ROLES)
def test_a_bad_vector_in_any_role_is_refused_before_begin(env, monkeypatch, role, bad):
    """R4, R5, B bad vectors. The shape check runs on EVERY vector of the set, for each role and not only the
    first: the refusal is the one the single block gets (`prepared_vector_refusal`), the body never runs, nothing is
    written. Wrong build: only the observation block (or only the first) checked."""
    env.arm()
    body = Body(env, monkeypatch)
    core = env.core
    reason = core.prepared_vector_refusal(bad) if isinstance(bad, list) else "invalid_blocks"  # not a list: the shape gate
    assert reason is not None
    blocks = body_blocks()
    blocks[role] = {**blocks[role], "vector": bad}
    before = store_rows(env.home)
    with env.owner() as o:
        answer = run(env, o, blocks=blocks)
    assert answer["status"] == "rejected" and answer["reason"] == reason, answer
    assert body.ran == 0
    nothing_written(env, before)


@requires_linux_owner
def test_a_block_that_is_no_block_is_refused_before_the_body_runs(env, monkeypatch):
    """R3, R4 input shape. A block with no kind (`{}`), a list, a string: refused by name, the body never ran.
    Wrong build: a KeyError inside the body that comes back as a generic failure."""
    env.arm()
    body = Body(env, monkeypatch)
    before = store_rows(env.home)
    with env.owner() as o:
        for i, bad in enumerate(({}, {"vector": "x"}, [], "block")):
            answer = run(env, o, blocks={**body_blocks(), "evidence": bad}, rid=f"bad-{i}")
            assert answer["status"] == "rejected" and answer["reason"] == "invalid_blocks", (bad, answer)
    assert body.ran == 0
    nothing_written(env, before)


@requires_linux_owner
def test_control_the_single_block_is_checked_as_before(env, monkeypatch):
    """CONTROL (R4, R6). With no set the one block still gets the same vector refusal and no more."""
    env.arm()
    body = Body(env, monkeypatch)
    before = store_rows(env.home)
    bad = {**blk("x"), "vector": [0.1] * 12}
    with env.owner() as o:
        answer = run(env, o, block=bad)
    assert answer["status"] == "rejected" and answer["reason"] == "bad_dimension" and body.ran == 0, answer
    nothing_written(env, before)


@requires_linux_owner
def test_two_blocks_swapped_are_refused_by_text_and_nothing_is_kept(env, monkeypatch):
    """R1, R4, R5. The evidence and prediction blocks swapped: the stamp refuses `recipe_changed` and the owner
    answers that reason, not 'body rolled back'. Nothing kept, no ledger row."""
    env.arm()
    Body(env, monkeypatch)
    blocks = body_blocks()
    blocks["evidence"], blocks["prediction"] = blocks["prediction"], blocks["evidence"]
    before = store_rows(env.home)
    with env.owner() as o:
        answer = run(env, o, blocks=blocks)
    assert answer["status"] == "rejected" and answer["reason"] == "recipe_changed", answer
    nothing_written(env, before)


@requires_linux_owner
def test_the_named_changed_concurrently_reaches_the_owners_answer(env, monkeypatch):
    """R5. A body that raises `changed_concurrently` on the lent connection: the owner answers that reason.
    CONTROL beside it: the helper called the old way on the lent connection is still the generic 'body rolled
    back' answer (other callers of the helper are unchanged)."""
    env.arm()
    tw, core = tool_writes(), env.core
    monkeypatch.setitem(env.lg.MINIMAL_FORMS, TOOL, lambda response: {"status": "ok"})
    before = store_rows(env.home)
    for raising, reason in ((True, "changed_concurrently"), (False, "tool_body_rolled_back")):
        def body(tool, payload_json, finish=None, raising=raising):
            add_row(env, core._get_db(), "evidence")
            return finish(core.changed_concurrently_refusal(core._get_db(), "Evidence node", "x", raise_on_lent=raising))
        monkeypatch.setattr(tw, "run_body", body)
        with env.owner() as o:
            answer = run(env, o, rid=f"cc-{raising}")
        assert answer["status"] == "rejected" and answer["reason"] == reason, answer
        nothing_written(env, before)


@requires_linux_owner
def test_a_declared_id_no_row_has_is_a_named_failure_and_nothing_is_kept(env, monkeypatch):
    """R7. The reply names an evidence id no row has: the write fails by name before the commit, nothing kept."""
    env.arm()
    tw = tool_writes()
    Body(env, monkeypatch)
    real = tw.run_body

    def lying(tool, payload_json, finish=None):
        reply = json.loads(real(tool, payload_json))
        reply["evidence_id"] = "ev_" + "9" * 6
        return finish(json.dumps(reply))

    monkeypatch.setattr(tw, "run_body", lying)
    before = store_rows(env.home)
    with env.owner() as o:
        answer = run(env, o, blocks=body_blocks())
    assert answer["status"] == "rejected" and answer["reason"] == f"{TOOL}_write_failed", answer
    assert "CreatedIdRefused" in answer["detail"] and "9999" not in answer["detail"]
    nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("what", ["none", "observation", "evidence", "prediction"])
def test_a_row_changed_after_the_commit_is_not_durable_each_alone(env, monkeypatch, what):
    """R7 at the owner. After the commit one new row is changed through another connection before the read-back:
    the verdict is `durable` only when nothing changed. Wrong build: only the first id followed, or the evidence
    and prediction text not held."""
    env.arm()
    tw = tool_writes()
    body = Body(env, monkeypatch)
    real, calls = tw.create_snapshot, []

    def snapshot(conn, ids, new_ids):
        calls.append(1)
        if len(calls) == 2 and what != "none":
            column = {"observation": ("claim", "observation_id"), "evidence": ("source_title", "evidence_id"),
                      "prediction": ("predicted_event", "prediction_id")}[what]
            other = sqlite3.connect(str(env.home / "knowledge.db"))
            other.execute(f"UPDATE nodes SET {column[0]} = 'PLANT-changed' WHERE id = ?",
                          (body.ids[what],))
            other.commit()
            other.close()
        return real(conn, ids, new_ids)

    monkeypatch.setattr(tw, "create_snapshot", snapshot)
    with env.owner() as o:
        answer = run(env, o, blocks=body_blocks())
    assert answer["status"] == "ok", answer
    assert (answer["verdict"] == env.eo.LEDGER_DURABLE) == (what == "none"), (what, answer["verdict"])


# --- the owed fixes of #5563 ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("internal", ["engram_add_lesson_read", "engram_add_observation_read"])
def test_the_internal_read_failure_says_only_the_type_is_in_the_log(env, caplog, internal):
    """The detail of an internal read that raised no longer says 'the detail is in the owner log': the log holds the
    exception type only, and the cell reads the log to check it. CONTROL for the other branch: a tool read keeps
    its wording and its flag remedy."""
    eo = env.eo
    assert eo.INTERNAL_READ_METHODS == {"engram_add_lesson_read", "engram_add_observation_read"}  # a third joins the list above
    with caplog.at_level(logging.WARNING, logger="engramd_owner"):
        out = eo.EngramdOwner._tool_read_body_failed(None, internal, RuntimeError("PLANT-quoted-parameter"))
    assert out["reason"] == "tool_read_body_failed"
    assert "the detail is in the owner log" not in out["detail"]
    assert "exception type" in out["detail"] and "PLANT" not in out["detail"]
    assert "RuntimeError" in caplog.text and "PLANT" not in caplog.text
    other = eo.EngramdOwner._tool_read_body_failed(None, "a_tool_read", RuntimeError("x"))
    assert "the detail is in the owner log" in other["detail"] and "tool_reads_via_owner" in other["remedy"]
