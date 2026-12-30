"""Vector blocks by role, and one look-up of an evidence row by url (part of #5473, F1 piece 3b, PR 1).

Written BEFORE the code. A set of blocks keyed by role (`observation`, `evidence`, `prediction`) can be lent to the
stamps of one `with`; a stamp names its role and takes only that role's block. Inside a set a stamp with no block
for its role, or with no role, is refused by name and NEVER embeds. The one-block form is as before. The look-up
of an evidence row by url is one function.

Rules (R1 to R8) and forms are the table of the spec. Each docstring names the wrong build the cell is there for.
"Never embeds" is checked with a counter on the embedder (`env.rec`), not with a patched result.
Cells that must be green on the base commit as well say `CONTROL`.
"""
import contextlib
import json
import re
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

from test_observation_one_transaction_5473 import CLAIM, INTERP, QUOTE, TITLE, URL, _vec, env  # noqa: F401

SRC = Path(__file__).resolve().parent.parent / "src" / "engram"
ROLES = ("observation", "evidence", "prediction")
NODE_TYPES = {"observation": "observation_factual", "evidence": "evidence", "prediction": "prediction"}
TEXTS = {"observation": "the observation text of the role cells",
         "evidence": "the evidence title of the role cells",
         "prediction": "the predicted event of the role cells"}
EVENT = "the quarry will close before the end of autumn"


# --- helpers ---------------------------------------------------------------------------------------------------


def blk(text, vector_of=None, **changes):
    """A good block for `text`. `vector_of`: the text the vector is made of (default: `text` itself)."""
    import engram_embedding_publish as publish
    epoch = publish.current_epoch()
    block = {"vector": _vec(text if vector_of is None else vector_of), "text_sha256": publish.text_sha256(text),
             "epoch": {"model": epoch.model, "dimension": epoch.dimension, "normalisation": epoch.normalisation}}
    block.update(changes)
    return block


def distinct(role):
    """A vector that is of no text any row holds, so that a stored vector names the block it came from."""
    return _vec(f"vector only of the {role} block")


def add_row(env, conn, role, text=None):
    core = env.core
    text = TEXTS[role] if text is None else text
    node_id = core._next_id(conn, NODE_TYPES[role])
    now = core._now()
    if role == "evidence":
        conn.execute("INSERT INTO nodes (id, type, created_at, source_url, source_title, metadata) "
                     "VALUES (?, 'evidence', ?, ?, ?, '{}')", (node_id, now, f"https://roles.example.org/{node_id}", text))
    elif role == "prediction":
        conn.execute("INSERT INTO nodes (id, type, predicted_event, status, created_at, confidence) "
                     "VALUES (?, 'prediction', ?, 'open', ?, NULL)", (node_id, text, now))
    else:
        conn.execute("INSERT INTO nodes (id, type, claim, created_at, confidence) "
                     "VALUES (?, 'observation_factual', ?, ?, 0.5)", (node_id, text, now))
    return node_id


def stamp(env, conn, node_id, role="__absent__"):
    kwargs = {} if role == "__absent__" else {"role": role}
    return env.core._stamp_new_node(conn, node_id, confidence=0.5, surprise=0.0, **kwargs)


def stored(conn, node_id):
    raw = conn.execute("SELECT embedding FROM nodes WHERE id = ?", (node_id,)).fetchone()[0]
    return None if raw is None else json.loads(raw)


def embedded_texts(env):
    return [e[1] for e in env.rec.events if e[0] == "embed"]


def refused_reason(env, fn):
    with pytest.raises(env.core.PreparedVectorRefused) as caught:
        fn()
    return caught.value.reason


@pytest.fixture
def conn(env):
    c = env.core._get_db()
    try:
        yield c
    finally:
        c.rollback()
        c.close()


# --- A. the stamp, no set lent (R6) -------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ("__absent__",) + ROLES)
def test_control_nothing_lent_the_stamp_embeds_itself(env, conn, role):
    """CONTROL (R6; the role forms are red on the base only because `role` is not a keyword there). With nothing
    lent a stamp makes its own vector, as today, whatever role it names. Wrong build: a role-named stamp that
    refuses, or that skips the embedder, when no set is lent."""
    node_id = add_row(env, conn, "evidence")
    stamp(env, conn, node_id, role)
    assert embedded_texts(env) == [TEXTS["evidence"]]
    assert stored(conn, node_id) == _vec(TEXTS["evidence"])


@pytest.mark.parametrize("role", ("__absent__",) + ROLES)
def test_one_block_alone_is_taken_by_a_stamp_of_any_role(env, conn, role):
    """R6, R1, B good vector. The one-block form is today's: the observation body lends its own block around its
    own stamp. Without a set a stamp takes it, role or no role, and nothing is embedded. The vector is of no text,
    so the stored one can only come from the block. Wrong build: a role-named stamp that ignores a lone block."""
    node_id = add_row(env, conn, "evidence")
    block = blk(TEXTS["evidence"])
    block["vector"] = distinct("lone")
    with env.core.prepared_embedding(block):
        stamp(env, conn, node_id, role)
    assert embedded_texts(env) == []
    assert stored(conn, node_id) == distinct("lone")


# --- A. the set (R1 to R3, R5) ------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ROLES)
def test_one_block_inside_a_set_is_never_taken(env, conn, role):
    """R1. While a set is lent the set alone decides: a single block lent inside it (the observation body lends its
    own today) is not taken by a stamp whose role the set has no block for. Nothing is embedded and no vector is
    stored. Wrong build: fall back to the single block, or to the embedder, when the set lacks the role."""
    other = next(r for r in ROLES if r != role)
    node_id = add_row(env, conn, role)
    with env.core.prepared_embeddings({other: blk(TEXTS[other])}), env.core.prepared_embedding(blk(TEXTS[role])):
        assert refused_reason(env, lambda: stamp(env, conn, node_id, role)) == "no_block_for_role"
    assert embedded_texts(env) == []
    assert stored(conn, node_id) is None


@pytest.mark.parametrize("role", ROLES)
def test_the_set_wins_over_a_single_block_of_the_same_stamp(env, conn, role):
    """R1. The set has a block for the role AND a single block is lent: the set's block is stored. Wrong build:
    the single block checked first."""
    node_id = add_row(env, conn, role)
    mine, single = blk(TEXTS[role]), blk(TEXTS[role])
    mine["vector"], single["vector"] = distinct("from the set"), distinct("single")
    with env.core.prepared_embeddings({role: mine}), env.core.prepared_embedding(single):
        stamp(env, conn, node_id, role)
    assert stored(conn, node_id) == distinct("from the set")


@pytest.mark.parametrize("role", ROLES)
def test_an_empty_set_is_a_set_and_refuses_every_stamp(env, conn, role):
    """R2, A empty set, R6. `{}` is not 'nothing lent': a stamp in it is refused by name and never embeds.
    Wrong build: a truthiness test on the set (`if blocks:`) that lets an empty set fall through to the embedder."""
    node_id = add_row(env, conn, role)
    with env.core.prepared_embeddings({}):
        assert refused_reason(env, lambda: stamp(env, conn, node_id, role)) == "no_block_for_role"
    assert embedded_texts(env) == []
    assert stored(conn, node_id) is None


def test_a_stamp_with_no_role_inside_a_set_is_refused_with_a_reason_of_its_own(env, conn):
    """R2. A stamp that names no role (every create today) has no block inside a set, even a full set. Its reason
    is not the one of a missing block, so the answer says which. Wrong build: such a stamp takes any block, or
    embeds."""
    node_id = add_row(env, conn, "observation")
    full = {r: blk(TEXTS[r]) for r in ROLES}
    with env.core.prepared_embeddings(full):
        assert refused_reason(env, lambda: stamp(env, conn, node_id)) == "stamp_names_no_role"
    with env.core.prepared_embeddings({}):
        assert refused_reason(env, lambda: stamp(env, conn, node_id)) == "stamp_names_no_role"
    assert embedded_texts(env) == [] and stored(conn, node_id) is None


def test_a_stamp_with_a_role_outside_the_closed_set_is_refused(env, conn):
    """R3 on the stamp side: a role that is not one of the three is no key of any set. Wrong build: `.get(role)`
    on a name that happens to be a key, or a fall-through to the embedder."""
    node_id = add_row(env, conn, "observation")
    with env.core.prepared_embeddings({r: blk(TEXTS[r]) for r in ROLES}):
        assert refused_reason(env, lambda: stamp(env, conn, node_id, "claim")) == "unknown_role"
    assert embedded_texts(env) == []


@pytest.mark.parametrize("have", ROLES)
def test_one_role_of_three_each_in_turn(env, conn, have):
    """R1, R2, R4. The set holds one role: that role's stamp stores that role's block; the other two roles are
    refused by name and embed nothing. Wrong build: a block of another role used when the own one is missing."""
    rows = {r: add_row(env, conn, r) for r in ROLES}
    mine = blk(TEXTS[have])
    mine["vector"] = distinct(have)
    with env.core.prepared_embeddings({have: mine}):
        for role in ROLES:
            if role == have:
                stamp(env, conn, rows[role], role)
            else:
                assert refused_reason(env, lambda: stamp(env, conn, rows[role], role)) == "no_block_for_role"
    assert stored(conn, rows[have]) == distinct(have)
    assert [stored(conn, rows[r]) for r in ROLES if r != have] == [None, None]
    assert embedded_texts(env) == []


def test_all_three_each_stamp_takes_the_vector_of_its_own_role(env, conn):
    """R1, R4. Three blocks, three different texts and three different vectors: each row stores its own. Wrong
    build: the first block for every stamp, or a block looked up by the wrong role name."""
    rows = {r: add_row(env, conn, r) for r in ROLES}
    blocks = {r: {**blk(TEXTS[r]), "vector": distinct(r)} for r in ROLES}
    with env.core.prepared_embeddings(blocks):
        for role in ROLES:
            stamp(env, conn, rows[role], role)
    assert {r: stored(conn, rows[r]) for r in ROLES} == {r: distinct(r) for r in ROLES}
    assert embedded_texts(env) == []


@pytest.mark.parametrize("pair", [("observation", "evidence"), ("evidence", "prediction"),
                                  ("observation", "prediction")])
def test_two_blocks_swapped_are_refused_by_text_and_store_nothing(env, conn, pair):
    """R1, R4, R5. Two roles hold each other's block (a vector of another text): both stamps are refused as
    `recipe_changed`, the third role is unaffected. Wrong build: the text check skipped inside a set."""
    first, second = pair
    third = next(r for r in ROLES if r not in pair)
    rows = {r: add_row(env, conn, r) for r in ROLES}
    blocks = {first: blk(TEXTS[second]), second: blk(TEXTS[first]), third: blk(TEXTS[third])}
    with env.core.prepared_embeddings(blocks):
        for role in pair:
            assert refused_reason(env, lambda: stamp(env, conn, rows[role], role)) == "recipe_changed"
        stamp(env, conn, rows[third], third)
    assert stored(conn, rows[first]) is None and stored(conn, rows[second]) is None
    assert stored(conn, rows[third]) == _vec(TEXTS[third])


@pytest.mark.parametrize("role", ROLES)
def test_a_role_present_with_a_null_value_is_a_role_with_no_block(env, conn, role):
    """R2, R4. `{role: None}` has no block: refused by name, no AttributeError, no embedding. Wrong build: the
    key's presence taken as the block, or the None passed on to the store step."""
    node_id = add_row(env, conn, role)
    with env.core.prepared_embeddings({role: None}):
        assert refused_reason(env, lambda: stamp(env, conn, node_id, role)) == "no_block_for_role"
    assert embedded_texts(env) == []


def test_an_unknown_role_is_refused_by_name_when_the_set_is_lent(env):
    """R3. An unknown role beside good ones refuses the whole set before any stamp, without echoing the name that
    was sent. Wrong build: unknown keys ignored, or the refusal reason carrying the caller's text."""
    blocks = {**{r: blk(TEXTS[r]) for r in ROLES}, "unknown-role-planted": blk("x")}
    reason = refused_reason(env, lambda: env.core.prepared_embeddings(blocks).__enter__())
    assert reason == "unknown_role"
    with pytest.raises(env.core.PreparedVectorRefused) as caught:
        env.core.check_prepared_blocks(blocks)
    assert "planted" not in caught.value.detail + caught.value.remedy
    # nothing was lent by the refused call
    assert env.core.lent_prepared_embedding() is None


@pytest.mark.parametrize("bad", [None, [], "set", 7, [("observation", {})]])
def test_a_set_that_is_not_a_dict_is_refused(env, bad):
    """R3, input shape. Only a dict is a set (None lends nothing). Wrong build: a list of pairs accepted."""
    if bad is None:
        with env.core.prepared_embeddings(None):
            pass
        return
    assert refused_reason(env, lambda: env.core.check_prepared_blocks(bad)) == "invalid_blocks"


def test_none_hides_a_set_lent_outside_until_its_with_ends(env, conn):
    """R3, None inside a set (written after the code, from a peer's wrong version). Inside `prepared_embeddings(None)`
    nothing is lent, so a stamp makes its own vector; after it the outer set is lent again. Wrong build: None leaves
    the outer set lent."""
    inside, after = add_row(env, conn, "evidence"), add_row(env, conn, "evidence")
    mine = {**blk(TEXTS["evidence"]), "vector": distinct("outer")}
    with env.core.prepared_embeddings({"evidence": mine}):
        with env.core.prepared_embeddings(None):
            stamp(env, conn, inside, "evidence")
        stamp(env, conn, after, "evidence")
    assert embedded_texts(env) == [TEXTS["evidence"]]
    assert stored(conn, inside) == _vec(TEXTS["evidence"])
    assert stored(conn, after) == distinct("outer")


@pytest.mark.parametrize("value", [[], "block", 3, True])
def test_a_block_that_is_not_a_dict_is_refused_by_name(env, value):
    """R3, R4, input shape. A value other than a dict or None is refused when the set is checked."""
    assert refused_reason(env, lambda: env.core.check_prepared_blocks({"evidence": value})) == "invalid_blocks"


def test_a_block_for_a_role_no_stamp_asked_for_is_dropped_without_an_error(env, conn):
    """R3. A full set and one stamp: the other two blocks are left alone. Nothing raises, nothing is embedded."""
    node_id = add_row(env, conn, "evidence")
    with env.core.prepared_embeddings({r: blk(TEXTS[r]) for r in ROLES}):
        stamp(env, conn, node_id, "evidence")
    assert stored(conn, node_id) == _vec(TEXTS["evidence"]) and embedded_texts(env) == []


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("change", ["text", "model", "dimension", "normalisation"])
def test_a_block_of_another_text_or_model_is_refused_for_every_role(env, conn, role, change):
    """R4, R5, B another text / another model, dimension or normalisation. The epoch and the text are checked when
    a block is used, in a set as before, for EACH role and not only the first. Wrong build: the check only for the
    observation block."""
    node_id = add_row(env, conn, role)
    block = blk(TEXTS[role])
    if change == "text":
        block = blk("a text no row holds")
    else:
        block["epoch"] = {**block["epoch"], change: "changed" if change != "dimension" else 12}
    with env.core.prepared_embeddings({role: block}):
        reason = refused_reason(env, lambda: stamp(env, conn, node_id, role))
    assert reason == ("recipe_changed" if change == "text" else "epoch_changed")
    assert stored(conn, node_id) is None and embedded_texts(env) == []


@pytest.mark.parametrize("rotation", [0, 1, 2])
def test_each_roles_outcome_lands_on_that_roles_row(env, conn, rotation):
    """Note 1 of the table. A `failure` or `skipped` block is not checked against any text, so only the role name
    guards it. One role gets a vector, one a failure, one a skipped, in all three rotations, in ONE call: three
    outcomes on three rows. The restore flag is set by the failure only. Wrong build: outcomes taken in the
    order of the dict, or by the wrong role name."""
    outcomes = ["vector", "failure", "skipped"]
    outcomes = outcomes[rotation:] + outcomes[:rotation]
    kind = dict(zip(ROLES, outcomes))
    blocks = {}
    for role in ROLES:
        if kind[role] == "vector":
            blocks[role] = {**blk(TEXTS[role]), "vector": distinct(role)}
        elif kind[role] == "failure":
            blocks[role] = {"failure": {"detail": f"down-{role}", "revive_attempted_at": None,
                                        "revive_result": None, "next_revive_not_before": None}}
        else:
            blocks[role] = {"skipped": True}
    rows = {r: add_row(env, conn, r) for r in ROLES}
    status = {}
    with env.core.prepared_embeddings(blocks):
        for role in ROLES:
            status[role] = stamp(env, conn, rows[role], role).status
    assert status == {r: {"vector": "embedded", "failure": "failed", "skipped": "skipped"}[kind[r]] for r in ROLES}
    assert {r: stored(conn, rows[r]) for r in ROLES} == {
        r: (distinct(r) if kind[r] == "vector" else None) for r in ROLES}
    assert env.core._get_embedding_restore_flag(conn)["not_fully_restored"] is True
    assert embedded_texts(env) == []


def test_a_skipped_block_alone_leaves_the_row_without_a_vector_and_no_flag(env, conn):
    """B skipped: row without a vector, no restore flag."""
    node_id = add_row(env, conn, "prediction")
    with env.core.prepared_embeddings({"prediction": {"skipped": True}}):
        assert stamp(env, conn, node_id, "prediction").status == "skipped"
    assert stored(conn, node_id) is None
    assert env.core._get_embedding_restore_flag(conn)["not_fully_restored"] is False


# --- A. nesting, exceptions, threads ----------------------------------------------------------------------------


def test_a_set_inside_a_set_the_inner_decides_and_the_outer_comes_back(env, conn):
    """R1, R2, R6. The inner set alone decides while it is lent; the outer set is back after it. Wrong build:
    the two merged, or the outer lost after the inner."""
    inner_row, outer_row = add_row(env, conn, "observation"), add_row(env, conn, "evidence")
    outer = {"evidence": {**blk(TEXTS["evidence"]), "vector": distinct("outer")}}
    inner = {"observation": {**blk(TEXTS["observation"]), "vector": distinct("inner")}}
    with env.core.prepared_embeddings(outer):
        with env.core.prepared_embeddings(inner):
            assert refused_reason(env, lambda: stamp(env, conn, outer_row, "evidence")) == "no_block_for_role"
            stamp(env, conn, inner_row, "observation")
        stamp(env, conn, outer_row, "evidence")
    assert stored(conn, inner_row) == distinct("inner") and stored(conn, outer_row) == distinct("outer")


def test_after_an_exception_inside_the_with_no_set_is_left_lent(env, conn):
    """R6. The set is not left lent after the body raised. A stamp afterwards embeds itself, as with nothing
    lent. Wrong build: the lend not undone in `finally`."""
    with pytest.raises(RuntimeError):
        with env.core.prepared_embeddings({}):
            raise RuntimeError("the body failed")
    node_id = add_row(env, conn, "evidence")
    stamp(env, conn, node_id, "evidence")
    assert embedded_texts(env) == [TEXTS["evidence"]]


def test_a_set_lent_in_one_thread_is_not_lent_in_another(env, conn):
    """R1, R2, R6. The lend is for this context only. A thread that starts inside the `with` stamps with nothing
    lent: it embeds itself and is not refused. Wrong build: a module-level variable instead of a ContextVar."""
    seen = {}

    def other_thread():
        c = env.core._get_db()
        try:
            node_id = add_row(env, c, "evidence", "the evidence title of the thread")
            stamp(env, c, node_id, "evidence")
            seen["stored"] = stored(c, node_id)
            c.rollback()
        except BaseException as exc:  # noqa: BLE001 -- the cell reports it
            seen["error"] = repr(exc)
        finally:
            c.close()

    with env.core.prepared_embeddings({}):
        thread = threading.Thread(target=other_thread)
        thread.start()
        thread.join()
    assert "error" not in seen, seen
    assert seen["stored"] == _vec("the evidence title of the thread")
    assert embedded_texts(env) == ["the evidence title of the thread"]


# --- the observation body, on a connection the owner lent ---------------------------------------------------------


@contextlib.contextmanager
def lender(env, blocks):
    """What the owner does around a body: one open transaction on a real connection, lent through the seam, the
    set lent beside it. A normal exit commits, an exception rolls back, as the owner does."""
    core = env.core
    real = core._get_db()
    real.execute("BEGIN IMMEDIATE")
    lent = core.LentConnection.for_write(real, row_factory=sqlite3.Row)
    env.arm_readback_recorder(override=lambda nid, field: (core.DURABILITY_DURABLE, {}))
    try:
        with core.lend_connection(lambda: lent), core.owner_write(), core.prepared_embeddings(blocks):
            yield lent
    except BaseException:
        real.rollback()
        raise
    else:
        real.commit()
    finally:
        real.close()


def predictive(**over):
    return dict(is_predictive=True, predicted_event=EVENT, resolution_timeframe="by december", **over)


def body_blocks(claim=CLAIM, **override):
    """One block per role, of the texts the body's rows hold for a call with this claim, a new url and a predicted
    event, each with a vector that is of no text."""
    texts = {"observation": claim, "evidence": TITLE, "prediction": EVENT}
    blocks = {r: {**blk(t), "vector": distinct(r)} for r, t in texts.items()}
    blocks.update(override)
    return blocks


def rows_of(env):
    return env.query("SELECT id, type, embedding FROM nodes WHERE type IN "
                     "('evidence', 'observation_factual', 'observation_predictive', 'prediction') ORDER BY id")


def test_the_body_stamps_each_of_its_three_rows_with_the_block_of_its_own_role(env):
    """R1 at the three real stamp sites (evidence insert, observation, prediction). Three blocks whose vectors
    are of no text; each row holds the vector of its own role. The prediction's text is never given to the
    embedder by a stamp: the body's own embedder calls are its prepare step's, one per row it prepares (the
    prediction's text is made once, there, before the write; the lent set still decides what is stored). Wrong
    build: one of the three stamps names the wrong role, or none."""
    with lender(env, body_blocks()):
        reply = json.loads(env.obs._add_observation_impl(**env.payload(**predictive())))
    assert reply.get("status") == "created", reply
    vector_of = {r["id"]: json.loads(r["embedding"]) if r["embedding"] else None for r in rows_of(env)}
    assert vector_of[reply["evidence_id"]] == distinct("evidence")
    assert vector_of[reply["observation_id"]] == distinct("observation")
    assert vector_of[reply["prediction_id"]] == distinct("prediction")
    assert embedded_texts(env).count(EVENT) == 1  # made once by the prepare step; the lent block is what is stored


@pytest.mark.parametrize("missing", ROLES)
def test_a_missing_block_travels_up_as_an_exception_and_nothing_is_kept(env, missing):
    """R2, R5. A set without one role's block: the stamp raises `PreparedVectorRefused`, the body does NOT answer
    with its own error text on a lent connection, and the lender's rollback leaves nothing (no row, no id). The
    prediction's event is never embedded. Wrong build: the body catches the refusal and returns JSON; or the
    missing role falls through to the embedder."""
    before = (env.sequences(), env.history_count())
    blocks = body_blocks()
    del blocks[missing]
    with pytest.raises(env.core.PreparedVectorRefused) as caught:
        with lender(env, blocks):
            env.obs._add_observation_impl(**env.payload(**predictive()))
    assert caught.value.reason == "no_block_for_role"
    assert (env.sequences(), env.history_count()) == before
    assert rows_of(env) == []
    assert embedded_texts(env).count(EVENT) == 1  # the prepare step's, before the write


def test_two_blocks_swapped_inside_the_body_travel_up_and_nothing_is_kept(env):
    """R1, R4, R5 through the body: the observation and evidence blocks swapped: refused by text, as an exception,
    nothing kept."""
    blocks = body_blocks(observation=blk(TITLE), evidence=blk(CLAIM))
    with pytest.raises(env.core.PreparedVectorRefused) as caught:
        with lender(env, blocks):
            env.obs._add_observation_impl(**env.payload(**predictive()))
    assert caught.value.reason == "recipe_changed"
    assert rows_of(env) == []


def test_control_the_direct_path_still_answers_a_refusal_with_its_own_text(env, monkeypatch):
    """CONTROL (R5, R6). On a connection nobody lent, a refused vector still ends in the body's own error text
    with a rollback: the exception travels only on a lent connection. Wrong build: the body re-raises always."""
    def refuse(*a, **k):
        raise env.core.PreparedVectorRefused("recipe_changed", "the planted detail", "remedy")

    real = env.core._stamp_new_node
    monkeypatch.setattr(env.core, "_stamp_new_node",
                        lambda c, nid, *a, **k: refuse() if nid.startswith("ob_") else real(c, nid, *a, **k))
    reply = env.observe_impl()
    assert reply == {"error": "nothing was written: the planted detail"}
    assert rows_of(env) == []


def test_control_the_direct_path_with_no_set_is_the_same_as_before(env):
    """CONTROL (R6). A new url, a predictive call, nothing lent: three rows, each with the vector of its text
    (the prediction embeds itself, issue 5521 is not this change)."""
    reply = env.observe_impl(**predictive())
    assert reply.get("status") == "created", reply
    vectors = {r["id"]: json.loads(r["embedding"]) for r in rows_of(env)}
    assert vectors[reply["evidence_id"]] == _vec(TITLE)
    assert vectors[reply["observation_id"]] == _vec(CLAIM)
    assert vectors[reply["prediction_id"]] == _vec(EVENT)


def test_a_block_for_an_evidence_row_that_exists_is_dropped(env):
    """R3 (evidence block, but the row exists). The url has a row: the evidence stamp does not run, the unused
    block is dropped without an error, and the observation cites the old row."""
    old_evidence = env.observe_impl()["evidence_id"]
    claim = "another claim on the same page."
    with lender(env, body_blocks(claim)):
        reply = json.loads(env.obs._add_observation_impl(**env.payload(claim=claim)))
    assert reply["evidence_id"] == old_evidence
    assert len(env.query("SELECT id FROM nodes WHERE type = 'evidence'")) == 1


def test_a_block_for_an_evidence_row_another_writer_added_after_the_plan_is_dropped(env, monkeypatch):
    """R3. The plan says `new`, then a row for the url appears (here through the lent connection, the lock being
    held by the lender): the insert finds it under the lock, nothing is stamped for evidence, the block is dropped."""
    real_plan = env.obs._evidence_plan

    def plan_then_a_row_appears(*a, **k):
        plan = real_plan(*a, **k)
        assert plan["status"] == "new"
        env.core._get_db().execute(
            "INSERT INTO nodes (id, type, created_at, source_url, source_title, metadata) "
            "VALUES ('ev_appeared', 'evidence', '2026-01-01T00:00:00+00:00', ?, 'planted title', '{}')", (URL,))
        return plan

    monkeypatch.setattr(env.obs, "_evidence_plan", plan_then_a_row_appears)
    with lender(env, body_blocks()):
        reply = json.loads(env.obs._add_observation_impl(**env.payload()))
    assert reply["evidence_id"] == "ev_appeared"
    assert len(env.query("SELECT id FROM nodes WHERE type = 'evidence'")) == 1


def test_a_prediction_block_is_dropped_when_the_call_is_not_predictive(env):
    """R3 (prediction block, but not predictive)."""
    with lender(env, body_blocks()):
        reply = json.loads(env.obs._add_observation_impl(**env.payload()))
    assert reply.get("status") == "created" and "prediction_id" not in reply
    assert env.query("SELECT id FROM nodes WHERE type = 'prediction'") == []


def test_a_prediction_block_is_dropped_when_the_event_exists_already(env):
    """R3 (prediction block, event exists). The call links to the existing prediction: no stamp, no error."""
    first = json.loads(env.obs._add_observation_impl(**env.payload(**predictive())))
    claim = "a second claim about the same event."
    with lender(env, body_blocks(claim)):
        reply = json.loads(env.obs._add_observation_impl(**env.payload(claim=claim, **predictive())))
    assert reply["prediction_status"] == "linked_to_existing"
    assert reply["prediction_id"] == first["prediction_id"]


def test_changed_concurrently_by_evidence_id_travels_up_on_a_lent_connection(env, monkeypatch):
    """R5 and the helper. Evidence cited by id, its metadata changed after the body read it: on a lent connection
    the reason `changed_concurrently` reaches the owner as an exception (not a JSON text that the owner would
    turn into 'body rolled back'). Wrong build: the JSON still returned on a lent connection."""
    first = env.observe_impl()
    evidence_id = first["evidence_id"]
    real = env.core._similar_existing_matches
    state = {"done": False}

    def interfering(*a, **k):
        if not state["done"]:
            state["done"] = True
            env.core._get_db().execute("UPDATE nodes SET metadata = ? WHERE id = ?",
                                       (json.dumps({"someone_else": 1}), evidence_id))
        return real(*a, **k)

    monkeypatch.setattr(env.core, "_similar_existing_matches", interfering)
    with pytest.raises(env.core.PreparedVectorRefused) as caught:
        with lender(env, body_blocks("a claim by id.")):
            env.obs._add_observation_impl(**env.payload(url="", title="", evidence_id=evidence_id,
                                                         evidence_type="web_page", claim="a claim by id."))
    assert caught.value.reason == "changed_concurrently"
    assert evidence_id in caught.value.detail
    assert env.query("SELECT id FROM nodes WHERE claim = 'a claim by id.'") == []
    assert json.loads(env.node(evidence_id)["metadata"]) == {}


def test_control_changed_concurrently_by_evidence_id_on_the_direct_path_is_the_json_as_before(env, monkeypatch):
    """CONTROL (R5, R6): the same race on a connection nobody lent answers the JSON refusal, rows rolled back."""
    evidence_id = env.observe_impl()["evidence_id"]
    real = env.core._similar_existing_matches
    state = {"done": False}

    def interfering(*a, **k):
        if not state["done"]:
            state["done"] = True
            second = env.core._get_db()
            second.execute("UPDATE nodes SET metadata = ? WHERE id = ?", (json.dumps({"someone_else": 1}), evidence_id))
            second.commit()
            second.close()
        return real(*a, **k)

    monkeypatch.setattr(env.core, "_similar_existing_matches", interfering)
    reply = env.observe_impl(url="", title="", evidence_id=evidence_id, evidence_type="web_page", claim="by id.")
    assert reply["refusal"] == "changed_concurrently" and "changed while this call was running" in reply["error"]
    assert env.query("SELECT id FROM nodes WHERE claim = 'by id.'") == []


def test_control_the_helper_still_answers_its_own_callers_with_the_json_on_a_lent_connection(env):
    """CONTROL (R5): other callers of `changed_concurrently_refusal` (requote, the batch, the tasks) keep the JSON
    and the recorded rollback attempt on a lent connection. Wrong build: the helper raises for everyone."""
    core = env.core
    real = core._get_db()
    real.execute("BEGIN IMMEDIATE")
    lent = core.LentConnection.for_write(real, row_factory=sqlite3.Row)
    try:
        text = core.changed_concurrently_refusal(lent, "Node", "nd_planted")
        assert json.loads(text)["refusal"] == "changed_concurrently"
        assert lent.rollback_attempts == 1
    finally:
        real.rollback()
        real.close()


# --- D. one look-up of an evidence row by url (R8) ----------------------------------------------------------------


def add_evidence(env, conn, node_id, url, created_at, *, current=1, node_type="evidence"):
    conn.execute("INSERT INTO nodes (id, type, created_at, source_url, source_title, metadata, is_current) "
                 "VALUES (?, ?, ?, ?, 'a title', '{}', ?)", (node_id, node_type, created_at, url, current))


T0, T1 = "2026-01-01T00:00:00+00:00", "2026-01-02T00:00:00+00:00"


def lookup(env, url):
    conn = env.core._get_db()
    try:
        row = env.obs.evidence_row_for_url(conn, url)
        return None if row is None else row["id"]
    finally:
        conn.close()


def test_lookup_no_row_one_row_two_rows_at_different_times(env):
    """D. No row gives None, one row gives it, and of two rows the NEWER by `created_at` (inserted in the opposite
    order of their times, so that rowid and time disagree)."""
    conn = env.core._get_db()
    assert lookup(env, "https://lookup.example.org/a") is None
    add_evidence(env, conn, "ev_new", "https://lookup.example.org/a", T1)
    add_evidence(env, conn, "ev_old", "https://lookup.example.org/b", T0)
    conn.commit()
    assert lookup(env, "https://lookup.example.org/a") == "ev_new"
    add_evidence(env, conn, "ev_older", "https://lookup.example.org/a", T0)  # later rowid, earlier time
    conn.commit()
    assert lookup(env, "https://lookup.example.org/a") == "ev_new"
    conn.close()


def test_lookup_equal_created_at_gives_the_later_rowid(env):
    """D, R8. Two rows with the same time: the later rowid. Wrong build: `ORDER BY created_at DESC` alone (three
    of the four copies today), which answers the first of the tie."""
    conn = env.core._get_db()
    add_evidence(env, conn, "ev_first", "https://lookup.example.org/tie", T0)
    add_evidence(env, conn, "ev_second", "https://lookup.example.org/tie", T0)
    conn.commit()
    conn.close()
    assert lookup(env, "https://lookup.example.org/tie") == "ev_second"


def test_lookup_finds_a_row_that_is_not_current(env):
    """D. The filter is the type and nothing else: a superseded newest row is still the answer (the write reuses
    it today). Wrong build: `is_current = 1` added."""
    conn = env.core._get_db()
    add_evidence(env, conn, "ev_live", "https://lookup.example.org/gone", T0)
    add_evidence(env, conn, "ev_gone", "https://lookup.example.org/gone", T1, current=0)
    conn.commit()
    conn.close()
    assert lookup(env, "https://lookup.example.org/gone") == "ev_gone"


def test_lookup_never_finds_a_row_of_another_type(env):
    """D. A node of another type with this `source_url` is not evidence. Wrong build: the type filter dropped."""
    conn = env.core._get_db()
    add_evidence(env, conn, "ob_other", "https://lookup.example.org/typed", T1, node_type="observation_factual")
    conn.commit()
    conn.close()
    assert lookup(env, "https://lookup.example.org/typed") is None


@pytest.mark.parametrize("variant", ["https://LOOKUP.example.org/exact", "https://lookup.example.org/exact/",
                                     "https://lookup.example.org/exact ", " https://lookup.example.org/exact"])
def test_lookup_a_url_differing_in_case_slash_or_space_is_another_url(env, variant):
    """D. The look-up is exact on the raw text. Wrong build: lower-casing, `rstrip('/')`, `strip()`, or
    `COLLATE NOCASE`."""
    conn = env.core._get_db()
    add_evidence(env, conn, "ev_exact", "https://lookup.example.org/exact", T0)
    conn.commit()
    conn.close()
    assert lookup(env, "https://lookup.example.org/exact") == "ev_exact"
    assert lookup(env, variant) is None


def _two_tied_rows(env, url="https://lookup.example.org/four"):
    conn = env.core._get_db()
    add_evidence(env, conn, "ev_tie_1", url, T0)
    add_evidence(env, conn, "ev_tie_2", url, T0)
    conn.commit()
    return conn, url


def test_all_four_callers_name_the_later_rowid_for_equal_times(env):
    """R8. The batch's look-up, the plan, the insert and the read all answer `ev_tie_2` for the same tied pair.
    Wrong build: one of the four keeps its own query (three of them had no tie-break)."""
    conn, url = _two_tied_rows(env)
    conn.close()
    import engram_tool_reads
    assert env.obs._evidence_row_id_for_url(url) == "ev_tie_2"
    plan = env.obs._evidence_plan(url=url, title="a title")
    assert plan["status"] == "reuse" and plan["evidence_id"] == "ev_tie_2"
    conn = env.core._get_db()
    try:
        new_plan = {"url": url, "title": "a title", "domain": "lookup.example.org", "source_date": "",
                    "content_snippet": "", "embedding_block": None}
        assert env.obs._insert_evidence_row(conn, new_plan) == ("ev_tie_2", False, None)
        assert engram_tool_reads._evidence_block(conn, {"url": url})["id"] == "ev_tie_2"
    finally:
        conn.rollback()
        conn.close()


def test_the_query_exists_once_in_the_source():
    """R8. No second copy of the look-up by url in any module of the package. Wrong build: a copy left behind. The
    count is over the text of the statements (whitespace and quoting folded), in either order of the filters."""
    pattern = re.compile(
        r"source_url\s*=\s*\?\s*(?:\"\s*\"|')?\s*AND\s+type\s*=\s*'evidence'"
        r"|type\s*=\s*'evidence'\s+AND\s+source_url\s*=\s*\?", re.IGNORECASE)
    found = []
    for path in sorted(SRC.glob("*.py")):
        text = re.sub(r"\"\s*\n\s*\"", "", path.read_text(encoding="utf-8"))  # join adjacent string literals
        found += [path.name] * len(pattern.findall(text))
    assert found == ["engram_observation.py"], found
