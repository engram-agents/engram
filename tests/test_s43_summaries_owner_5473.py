"""S-4.3 cells for `engram_set_recall_summaries`, leg 1 (#5473): the owner side, on the wire.

Written BEFORE the implementation. One request writes ONE entry: summary, keywords and vector (or the refresh mark),
in one transaction, or it is refused whole with a closed reason and leaves nothing behind. The cell numbers are the
ones of the design table; N1 to N7 are the cells added by the build brief.
"""
from __future__ import annotations

import builtins
import io
import json
import socket
import sqlite3
import threading

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import ABSENT, execute, ledger_rows, query, store_rows, tool_writes, wire
from _s43_harness import (DIMENSION, PLANT, block_vector_store, env, failure_block, fake_vector, flag_row,
                          leftover_flag, params, reply_of, sha, skip_settle_once, vec_rows)
from test_s43_ask_owner_5473 import VERBS, VEC_CHUNK, _chunks, _indexed, _seed_vectors, index_rows

__all__ = ["env"]  # the module fixture, from the harness

TOOL = "engram_set_recall_summaries"
FLAG_KEY = "summaries_via_owner"
MARK = "embedding_refresh_pending"
SUMMARY = f"{PLANT}-summary the two counts differ by run"
KEYWORDS = [f"{PLANT}-kw-alpha", f"{PLANT}-kw-beta", f"{PLANT}-kw-gamma"]
OWNER_FAULTS = {"unavailable", "internal_error", "busy"}
#: Every reason a refused entry can carry: the one table of the body, and the owner's own parameter refusals.
BODY_REASONS = {"not_found", "not_current", "malformed_metadata", "recipe_changed", "epoch_changed", "invalid_vector",
                "empty_text", "check_failed", "no_vector_block", "invalid_params", "invalid_payload", "invalid_entry"}
PARAM_REASONS = {"invalid_params", "bad_dimension", "non_finite", "unusable_norm"}
# built at run time: a keyword of this shape is what the validator refuses, and no id may sit in committed text
NODE_ID_SHAPED = "o" + "b" + "_" + "1234"
PENDING_REASONS = {"unavailable", "text", "embed", "store", "embedding", "mirror", "canonical"}


# --- payloads, blocks, reading the store ----------------------------------------------------------------------------


def entry(node, summary=SUMMARY, keywords=None) -> dict:
    return {"node_id": node, "recall_summary": summary,
            "recall_keywords": list(KEYWORDS if keywords is None else keywords)}


def text_of(home, e) -> str:
    """The text the vector is made from, written here by hand and not taken from the product: an observation's
    claim, the summary on a new line, the keywords after a space."""
    rows = query(home, "SELECT claim FROM nodes WHERE id = ?", (str(e.get("node_id")).strip(),))
    return f"{rows[0][0] if rows else ''}\n{e['recall_summary']} {' '.join(e['recall_keywords'])}"


def vblock(env, e, **changes) -> dict:
    text = text_of(env.home, e)
    return {"vector": fake_vector(text), "text_sha256": sha(text), "epoch": env.epoch(), **changes}


def send(env, o, e, rid, block=None, payload=None) -> dict:
    """One `engram_set_recall_summaries` request on the owner's socket, as the server would send it."""
    payload = {"summaries": [e]} if payload is None else payload
    block = vblock(env, e) if block is None else block
    return wire(o, TOOL, params(json.dumps(payload), block, rid), rid)


SKIPPED = {"skipped": True}


class State:
    def __init__(self, home, node):
        (self.summary, self.keywords, self.tightening, self.missing, self.embedding,
         self.metadata) = query(home, "SELECT recall_summary, recall_keywords, needs_tightening, summary_missing, "
                                      "embedding, metadata FROM nodes WHERE id = ?", (node,))[0]

    @property
    def mark(self):
        return json.loads(self.metadata or "{}").get(MARK) if isinstance(json.loads(self.metadata or "{}"), dict) \
            else None


def seed_old(env, node, mirror=True) -> None:
    """The node already has a vector (and a mirror row), made from its old text, and both "needs work" marks."""
    execute(env.home, "UPDATE nodes SET embedding = ?, needs_tightening = 1, summary_missing = 1 WHERE id = ?",
            (json.dumps(fake_vector("old")), node))
    if mirror and env.core._VEC_BACKEND_AVAILABLE:
        _seed_vectors(env, 0, ids=[node])


def mirror_of(env, node):
    return vec_rows(env, node)


def snapshot(env) -> tuple:
    return store_rows(env.home), index_rows(env), ledger_rows(env.home, TOOL)


def assert_never_new_summary_beside_old_vector(env, node, before: State) -> None:
    """Cell 11, run after every cell that writes: a new summary comes with a new vector or with the node's mark."""
    after = State(env.home, node)
    if after.summary != before.summary:
        assert after.embedding != before.embedding or after.mark is not None, (before.embedding, after.__dict__)


def rejected(answer, reason) -> dict:
    assert answer["status"] == "rejected" and answer["reason"] == reason, answer
    assert answer.get("detail") and answer.get("remedy"), answer
    assert PLANT not in json.dumps(answer), answer
    return answer


def need_vec(env):
    if not env.core._VEC_BACKEND_AVAILABLE:
        pytest.skip("no vector extension on this seat")


# --- the flag and the registries ------------------------------------------------------------------------------------


def test_the_summaries_flag_is_off_by_default(tmp_path):
    """Mutant: the key added to DEFAULT_ON."""
    import engramd_owner_flags as flags

    assert FLAG_KEY not in flags.DEFAULT_ON
    config = tmp_path / "config.json"
    assert flags.flag_on(FLAG_KEY, config) is False
    config.write_text(json.dumps({"engramd": {"creates_via_owner": True, "updates_via_owner": True}}))
    assert flags.flag_on(FLAG_KEY, config) is False  # another flag being ON does not switch this tool over


def test_the_flag_key_of_the_tool_is_its_own(env):
    """Mutant: `_tool_write_flag_key` left at the update flag."""
    assert env.srv._tool_write_flag_key(TOOL) == FLAG_KEY
    assert env.srv._tool_write_flag_key("engram_ask") == "creates_via_owner"
    assert env.srv._tool_write_flag_key("engram_link_about") == "updates_via_owner"


def test_the_op_is_a_vector_op_and_no_create(env):
    """Mutant: the op listed in `CREATE_WRITE_OPS` (it would be asked for an id, and given the create allowlist)."""
    tw = tool_writes()
    assert TOOL in env.lg.TOOL_WRITE_OPS and TOOL in env.lg.VECTOR_WRITE_OPS
    assert TOOL not in env.lg.CREATE_WRITE_OPS and TOOL not in tw.CREATE_WRITES and TOOL not in tw.CREATED_ID_KEYS
    assert TOOL in env.eo.WRITE_METHODS and TOOL in env.lg.RECORDING_OPS and TOOL in env.lg.MINIMAL_FORMS
    assert env.lg.VECTOR_WRITE_OPS == env.lg.CREATE_WRITE_OPS | {TOOL}


@requires_linux_owner
def test_the_op_is_served_as_a_write(env):
    env.arm()
    with env.owner() as o:
        assert TOOL in o._methods and o._method_kinds.get(TOOL) == "write"


def test_n3_the_pending_reasons_are_this_set(env):
    """Mutant: a reason added or dropped in `publish_embedding` without the set."""
    import engram_embedding_publish as publish

    assert set(publish.REFRESH_PENDING_REASONS) == PENDING_REASONS


def test_n2_the_closed_reasons_are_one_set_and_share_no_name_with_an_owner_fault(env):
    """The reasons of a refused entry, `unavailable`, `internal_error` and `busy` mean different things to the
    caller: the first are final for that entry, `busy` is retried and `internal_error` stops the batch."""
    import engram_recall_summaries as rs

    table = set(rs.ENTRY_REFUSALS)
    assert table == BODY_REASONS, (sorted(table - BODY_REASONS), sorted(BODY_REASONS - table))
    assert not (table | PARAM_REASONS) & OWNER_FAULTS
    for reason, (detail, remedy) in rs.ENTRY_REFUSALS.items():
        assert detail and remedy and PLANT not in detail + remedy, reason
    for reason in ("recipe_changed", "epoch_changed", "no_vector_block", "invalid_vector"):
        assert FLAG_KEY in rs.ENTRY_REFUSALS[reason][1] or reason == "invalid_vector", reason
        assert "creates_via_owner" not in rs.ENTRY_REFUSALS[reason][1], reason


def test_the_reply_fields_are_declared_scalars(env):
    """Mutant: a free-text field in the reply declared `scalar`."""
    tw = tool_writes()
    assert tw.REPLY_FIELDS[TOOL] == {k: "scalar" for k in
                                     ("status", "node_id", "embedding_refresh", "embedding_refresh_reason")}
    assert tw.retry_class(TOOL, {"summaries": []}) == "converges" and tw.READ_TOOLS[TOOL] == "engram_inspect"
    assert TOOL not in tw.POST_COMMIT_TOOLS


# --- the writes (cells 1 to 11) -------------------------------------------------------------------------------------


@requires_linux_owner
def test_a_good_vector_writes_summary_keywords_and_both_copies(env):
    """Cell 1, owner part. Mutant: the claim alone embedded (the vector is of another text)."""
    need_vec(env)
    env.arm()
    node = env.ids["o0"]
    seed_old(env, node)
    before = State(env.home, node)
    e = entry(node)
    with env.owner() as o:
        answer = send(env, o, e, "cell-good")
    assert answer["status"] == "ok" and answer.get("verdict") == "durable", answer
    assert reply_of(answer) == {"status": "ok", "node_id": node, "embedding_refresh": "refreshed"}
    after = State(env.home, node)
    assert (after.summary, json.loads(after.keywords)) == (SUMMARY, KEYWORDS)
    assert (after.tightening, after.missing) == (0, 0)
    vector = fake_vector(text_of(env.home, e))
    assert json.loads(after.embedding) == vector and after.mark is None
    assert mirror_of(env, node) == [env.core._sqlite_vec.serialize_float32(vector)]
    assert len(ledger_rows(env.home, TOOL)) == 1
    assert_never_new_summary_beside_old_vector(env, node, before)


@requires_linux_owner
def test_cell3_a_replay_changes_nothing_and_answers_the_same(env):
    """Cell 3. The first answer was lost: the same id and payload again. Mutant: the replay decided after the write."""
    env.arm()
    e = entry(env.ids["o0"])
    with env.owner() as o:
        fresh = send(env, o, e, "cell-replay")
        stored = snapshot(env)
        replay = send(env, o, e, "cell-replay", block=vblock(env, e, vector=fake_vector("another bit")))
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
    assert reply_of(replay) == reply_of(fresh)
    assert snapshot(env) == stored and len(ledger_rows(env.home, TOOL)) == 1


@requires_linux_owner
def test_cell4_the_same_id_with_another_summary_is_a_reused_id(env):
    """Cell 4. Mutant: the entry left out of the digest."""
    env.arm()
    e = entry(env.ids["o0"])
    with env.owner() as o:
        send(env, o, e, "cell-reuse")
        stored = snapshot(env)
        reused = send(env, o, entry(env.ids["o0"], summary=f"{PLANT}-another"), "cell-reuse",
                      block=vblock(env, e))
    rejected_ = reused["status"] == "rejected" and reused["reason"] == "request_id_reused"
    assert rejected_, reused
    assert snapshot(env) == stored


@requires_linux_owner
def test_cell5_a_claim_changed_since_the_read_refuses_the_entry_whole(env):
    """Cell 5. The vector is of the claim as it was. Nothing changes, the old summary is still there. Mutant: the
    hash check skipped."""
    need_vec(env)
    env.arm()
    node = env.ids["o0"]
    seed_old(env, node)
    e = entry(node)
    block = vblock(env, e)
    execute(env.home, "UPDATE nodes SET claim = ? WHERE id = ?", ("A claim that was edited after the read.", node))
    before, state = snapshot(env), State(env.home, node)
    with env.owner() as o:
        answer = send(env, o, e, "cell-claim", block=block)
    rejected(answer, "recipe_changed")
    assert snapshot(env) == before and State(env.home, node).__dict__ == state.__dict__
    assert_never_new_summary_beside_old_vector(env, node, state)


@requires_linux_owner
@pytest.mark.parametrize("change", [{"model": f"{PLANT}-other-model"}, {"dimension": 768},
                                    {"normalisation": f"{PLANT}-other"}])
def test_cell6_another_embedding_model_refuses_the_entry_whole(env, change):
    """Cell 6. Mutant: the epoch check skipped."""
    env.arm()
    node = env.ids["o0"]
    seed_old(env, node, mirror=False)
    e = entry(node)
    before = snapshot(env)
    with env.owner() as o:
        block = vblock(env, e)
        block["epoch"] = {**block["epoch"], **change}
        answer = send(env, o, e, "cell-epoch", block=block)
    rejected(answer, "epoch_changed")
    assert snapshot(env) == before and State(env.home, node).summary is None


#: (name, block change, the owner's own refusal reason). The vector rules run before the transaction.
BAD_VECTORS = {
    "short": (lambda v: v[:-1], "bad_dimension"),
    "nan": (lambda v: [float("nan")] + v[1:], "non_finite"),
    "zero": (lambda v: [0.0] * DIMENSION, "unusable_norm"),
    "string": (lambda v: ["0.5"] + v[1:], "invalid_params"),
}


@requires_linux_owner
@pytest.mark.parametrize("kind", sorted(BAD_VECTORS))
def test_a_vector_the_store_cannot_hold_is_refused_before_any_write(env, kind):
    """The owner's own vector rules keep their names (they join the closed set)."""
    env.arm()
    node = env.ids["o0"]
    seed_old(env, node, mirror=False)
    e = entry(node)
    change, reason = BAD_VECTORS[kind]
    before = snapshot(env)
    with env.owner() as o:
        block = vblock(env, e)
        block["vector"] = change(block["vector"])
        rejected(send(env, o, e, "cell-vec", block=block), reason)
    assert snapshot(env) == before


@requires_linux_owner
@pytest.mark.parametrize("where", ["vector", "epoch", "skipped", "failure"])
def test_a_block_with_one_unknown_key_is_refused_and_writes_nothing(env, where):
    """The three kinds of block are closed: a good block with one more key is no block. Two checks refuse it
    with the same answer, so either one hides a fault of the other on the wire. The cell sends the block, then asks
    each check directly: the owner's check of the request (`_create_block_ok`) and the body's own (`_block_kind`).
    Mutants: a subset test in place of the equality, in either."""
    import engram_recall_summaries as rs
    import engramd_owner

    env.arm()
    node = env.ids["o0"]
    seed_old(env, node, mirror=False)
    e = entry(node)
    before = snapshot(env)
    with env.owner() as o:
        block = {"skipped": dict(SKIPPED), "failure": failure_block()}.get(where) or vblock(env, e)
        assert engramd_owner._create_block_ok(block)  # the control: the block is good without the key
        (block["epoch"] if where == "epoch" else block)[f"{PLANT}-key"] = 1
        assert not engramd_owner._create_block_ok(block)
        rejected(send(env, o, e, "cell-block-key", block=block), "invalid_params")
    assert snapshot(env) == before
    conn = env.core._get_db()
    try:
        with pytest.raises(env.core.PreparedVectorRefused) as refused:
            rs.write_summary_entry(conn, node, e["recall_summary"], e["recall_keywords"], block=block)
        assert refused.value.reason == "invalid_params" and not conn.in_transaction
    finally:
        conn.rollback()
        conn.close()
    assert snapshot(env) == before


@requires_linux_owner
def test_a_vector_that_is_no_vector_of_this_store_is_refused_whole(env, monkeypatch):
    """`invalid_vector`: refused whole, where flag OFF would write the summary and mark the vector pending. A vector
    that passes the owner's rules but not the primitive's is not reachable by the wire, so the check is driven
    through the body with the owner's rules stood in for."""
    env.arm()
    node = env.ids["o0"]
    seed_old(env, node, mirror=False)
    e = entry(node)
    before = snapshot(env)
    import engram_embedding_publish as publish

    monkeypatch.setattr(env.core, "prepared_vector_refusal", lambda vector: None)
    with env.owner() as o:
        block = vblock(env, e, vector=fake_vector("x")[:-1])
        answer = send(env, o, e, "cell-invalid", block=block)
    rejected(answer, "invalid_vector")
    assert snapshot(env) == before and publish.REFRESH_PENDING_REASONS


@requires_linux_owner
@pytest.mark.parametrize("name", ["not_found", "not_current", "padded_id"])
def test_cell7_n1_a_refusal_of_the_body_leaves_no_row_and_no_mark(env, name):
    """Cell 7 (trap 1): the body refuses after the node was read, or after the UPDATE ran. The owner aborts it: no
    ledger row, no mark, no change in the history. The SAME id with a good entry then runs. Mutant: the owner's
    caller catches the refusal and returns a reply."""
    env.arm()
    node = {"not_found": "no-such-node", "not_current": env.ids["o4"], "padded_id": f" {env.ids['o0']} "}[name]
    e = entry(node)
    before = snapshot(env)
    with env.owner() as o:
        answer = send(env, o, e, "cell-refused", block=vblock(env, entry(env.ids["o0"])))
        rejected(answer, "not_current" if name == "not_current" else "not_found")
        assert snapshot(env) == before
        good = entry(env.ids["o0"])
        assert send(env, o, good, "cell-refused")["status"] == "ok"


@requires_linux_owner
def test_cell7_a_refusal_after_the_update_rolls_the_update_back(env):
    """The refusal that comes after the summary UPDATE ran (`recipe_changed`): the UPDATE, its text-index writes and
    the history are gone, the ledger holds nothing."""
    need_vec(env)
    env.arm()
    node = env.ids["o0"]
    seed_old(env, node)
    e = entry(node)
    block = vblock(env, e, text_sha256=sha("another text"))
    before, state = snapshot(env), State(env.home, node)
    with env.owner() as o:
        rejected(send(env, o, e, "cell-late", block=block), "recipe_changed")
    assert snapshot(env) == before and State(env.home, node).__dict__ == state.__dict__
    assert ledger_rows(env.home, TOOL) == []


@requires_linux_owner
@pytest.mark.parametrize("kind,reason", [("skipped", "unavailable"), ("failure", "embed")])
def test_cell8_without_a_vector_the_summary_is_kept_the_old_vector_stays_and_the_mark_is_set(env, kind, reason):
    """Cell 8. Mutant: nothing written."""
    need_vec(env)
    env.arm()
    node = env.ids["o0"]
    seed_old(env, node)
    old, mirror = State(env.home, node).embedding, mirror_of(env, node)
    before = State(env.home, node)
    block = SKIPPED if kind == "skipped" else failure_block()
    with env.owner() as o:
        answer = send(env, o, entry(node), "cell-down", block=block)
    assert reply_of(answer) == {"status": "ok", "node_id": node, "embedding_refresh": "pending",
                                "embedding_refresh_reason": reason}
    after = State(env.home, node)
    assert after.summary == SUMMARY and after.embedding == old and mirror_of(env, node) == mirror
    assert after.mark["reason"] == reason and (after.tightening, after.missing) == (0, 0)
    assert PLANT not in json.dumps(after.mark) and PLANT not in json.dumps(answer.get("result", {}).get("reply"))
    assert_never_new_summary_beside_old_vector(env, node, before)


@requires_linux_owner
def test_cell9_a_failed_store_step_keeps_the_summary_and_marks_the_vector(env):
    """Cell 9. The owner's own store step fails (a trigger on the vector column): same as cell 8. Mutant: the
    failure swallowed."""
    need_vec(env)
    env.arm()
    node = env.ids["o0"]
    seed_old(env, node)
    block_vector_store(env.home)
    before = State(env.home, node)
    mirror = mirror_of(env, node)
    with env.owner() as o:
        answer = send(env, o, entry(node), "cell-store")
    reply = reply_of(answer)
    assert reply["embedding_refresh"] == "pending" and reply["embedding_refresh_reason"] in PENDING_REASONS, reply
    after = State(env.home, node)
    assert after.summary == SUMMARY and after.embedding == before.embedding and mirror_of(env, node) == mirror
    assert after.mark["reason"] == reply["embedding_refresh_reason"]
    assert PLANT not in json.dumps(answer) and PLANT not in repr(ledger_rows(env.home, TOOL))
    assert_never_new_summary_beside_old_vector(env, node, before)


@requires_linux_owner
def test_cell10_a_good_vector_clears_the_nodes_own_mark_and_no_other(env):
    """Cell 10. Mutant: the mark never cleared (or every node's)."""
    need_vec(env)
    env.arm()
    mark = json.dumps({MARK: {"reason": "embed", "stage": "strict_refresh", "at": "2026-01-01T00:00:00Z"}})
    for node in (env.ids["o0"], env.ids["o1"]):
        execute(env.home, "UPDATE nodes SET metadata = ? WHERE id = ?", (mark, node))
    before = State(env.home, env.ids["o0"])
    with env.owner() as o:
        answer = send(env, o, entry(env.ids["o0"]), "cell-clear")
    assert reply_of(answer)["embedding_refresh"] == "refreshed"
    assert State(env.home, env.ids["o0"]).mark is None
    assert State(env.home, env.ids["o1"]).mark is not None
    assert_never_new_summary_beside_old_vector(env, env.ids["o0"], before)


# --- metadata, the payload and the entry (cells 12, 17, 18, 28, N1) --------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("raw", ["[1, 2]", '"text"', "not json", "7"])
@pytest.mark.parametrize("kind", ["vector", "skipped", "failure"])
def test_cell12_metadata_that_is_no_object_is_refused_by_name_before_the_update(env, raw, kind):
    """Cell 12. For every kind of block, so that a refusal is told from a rollback: with a skipped block the mark
    would replace the metadata. Nothing changes. Mutant: the metadata repaired in the owner."""
    env.arm()
    node = env.ids["o0"]
    conn = sqlite3.connect(str(env.home / "knowledge.db"))
    try:
        conn.execute("DROP TRIGGER nodes_metadata_json_guard_update")
        conn.execute("DROP TRIGGER nodes_metadata_json_guard_insert")
        conn.execute("UPDATE nodes SET metadata = ? WHERE id = ?", (raw, node))
        conn.commit()
    finally:
        conn.close()
    before = snapshot(env)
    block = {"vector": None, "skipped": SKIPPED, "failure": failure_block()}[kind]
    e = entry(node)
    with env.owner() as o:
        answer = send(env, o, e, "cell-meta", block=(vblock(env, e) if kind == "vector" else block))
    rejected(answer, "malformed_metadata")
    assert snapshot(env) == before and query(env.home, "SELECT metadata FROM nodes WHERE id = ?", (node,)) == [(raw,)]


def test_cell12_flag_off_repairs_the_metadata_as_today(env, monkeypatch):
    """Cell 12, the OFF side: the strict refresh with a failing embedder replaces it and warns."""
    env.arm()
    node = env.ids["o0"]
    conn = sqlite3.connect(str(env.home / "knowledge.db"))
    try:
        conn.execute("DROP TRIGGER nodes_metadata_json_guard_update")
        conn.execute("UPDATE nodes SET metadata = '[1, 2]' WHERE id = ?", (node,))
        conn.commit()
    finally:
        conn.close()
    env.embedder(monkeypatch, fail=-1)
    env.set_flag(ABSENT, FLAG_KEY)
    reply = json.loads(env.call(TOOL, json.dumps({"summaries": [entry(node)]})))
    assert reply["failed"] == 0 and reply["applied"] == 1, reply
    assert isinstance(json.loads(State(env.home, node).metadata), dict)


BAD_PAYLOADS = {
    "two_entries": lambda i: {"summaries": [entry(i["o0"]), entry(i["o1"])]},
    "no_entry": lambda i: {"summaries": []},
    "not_a_list": lambda i: {"summaries": entry(i["o0"])},
    "summaries_file": lambda i: {"summaries_file": "/tmp/anything.json"},
    "file_beside_entries": lambda i: {"summaries": [entry(i["o0"])], "summaries_file": "/tmp/anything.json"},
    "failures": lambda i: {"summaries": [entry(i["o0"])], "failures": [{"node_id": "x"}]},
    "unknown_key": lambda i: {"summaries": [entry(i["o0"])], f"{PLANT}-extra": 1},
    "no_summaries": lambda i: {},
    "a_list": lambda i: [entry(i["o0"])],
}


@requires_linux_owner
@pytest.mark.parametrize("name", sorted(BAD_PAYLOADS))
def test_cell17_the_owner_refuses_a_payload_that_is_not_one_entry(env, name):
    """Cell 17. The owner never receives a path, a second entry or a key it does not know, and says which key. It
    never repeats a value. Mutant: the server trusted."""
    env.arm()
    before = snapshot(env)
    payload = BAD_PAYLOADS[name](env.ids)
    with env.owner() as o:
        answer = send(env, o, entry(env.ids["o0"]), "cell-payload", payload=payload)
    assert answer["status"] == "rejected" and answer["reason"] == "invalid_payload", answer
    assert "/tmp/anything" not in json.dumps(answer) and answer.get("remedy"), answer
    if name in ("summaries_file", "file_beside_entries", "failures"):
        assert ("summaries_file" if "file" in name else "failures") in answer["detail"], answer
    if name == "unknown_key":
        assert f"{PLANT}-extra" in answer["detail"] and PLANT not in answer["detail"].replace(f"{PLANT}-extra", "")
    assert snapshot(env) == before


@requires_linux_owner
def test_cell17_a_payload_that_is_no_json_is_refused(env):
    env.arm()
    before = snapshot(env)
    with env.owner() as o:
        answer = wire(o, TOOL, params("{not json", vblock(env, entry(env.ids["o0"])), "cell-nojson"), "cell-nojson")
    assert answer["status"] == "rejected" and answer["reason"] == "invalid_payload", answer
    assert snapshot(env) == before


INVALID_ENTRIES = {
    "no_summary": (lambda n: {"node_id": n, "recall_keywords": KEYWORDS}, "recall_summary"),
    "empty_summary": (lambda n: entry(n, summary="  "), "recall_summary"),
    "long_summary": (lambda n: entry(n, summary=f"{PLANT}-" + "s" * 200), "recall_summary"),
    "two_keywords": (lambda n: entry(n, keywords=[f"{PLANT}-kw-a", f"{PLANT}-kw-b"]), "recall_keywords"),
    "keyword_not_str": (lambda n: entry(n, keywords=[f"{PLANT}-kw-a", f"{PLANT}-kw-b", 7]), "recall_keywords"),
    "keyword_too_long": (lambda n: entry(n, keywords=[f"{PLANT}-kw-a", f"{PLANT}-kw-b", f"{PLANT}-" + "k" * 40]),
                         "recall_keywords"),
    "duplicate_keyword": (lambda n: entry(n, keywords=[f"{PLANT}-kw-a", f"{PLANT}-kw-b", f"{PLANT}-kw-a"]),
                          "recall_keywords"),
    "id_as_keyword": (lambda n: entry(n, keywords=[NODE_ID_SHAPED, f"{PLANT}-kw-b", f"{PLANT}-kw-c"]), "recall_keywords"),
    "blank_id": (lambda n: entry("  "), "node_id"),
    "lone_surrogate_summary": (lambda n: entry(n, summary="a lone \ud800 surrogate"), "recall_summary"),
    "lone_surrogate_id": (lambda n: entry("node-\ud800"), "node_id"),
}


@requires_linux_owner
@pytest.mark.parametrize("name", sorted(INVALID_ENTRIES))
def test_n1_cell28_an_invalid_entry_is_refused_with_its_field_and_no_text(env, name, caplog):
    """N1 and cell 28, owner part: `invalid_entry` and the field name, never the validator's text, which quotes
    keywords. Nothing is written, in the reply, the ledger or the log; the next request still runs. A lone
    surrogate in the summary or the id is refused the same way."""
    env.arm()
    make, field = INVALID_ENTRIES[name]
    e = make(env.ids["o0"])
    before = snapshot(env)
    caplog.set_level(0)
    with env.owner() as o:
        answer = wire(o, TOOL, params(json.dumps({"summaries": [e]}), vblock(env, entry(env.ids["o0"])), "cell-invalid"),
                      "cell-invalid")
        assert answer["status"] == "rejected" and answer["reason"] == "invalid_entry", answer
        assert field in answer["detail"] and answer.get("remedy"), answer
        for text in (PLANT, NODE_ID_SHAPED, "surrogate", "recall_keywords[", "got "):
            assert text not in json.dumps(answer).replace(field, ""), (text, answer)
        assert snapshot(env) == before
        assert send(env, o, entry(env.ids["o0"]), "cell-next")["status"] == "ok"
    assert PLANT not in caplog.text and NODE_ID_SHAPED not in caplog.text


@requires_linux_owner
def test_cell18_an_entry_with_another_key_is_refused_by_name_and_a_padded_id_names_no_node(env):
    """Cell 18, owner part: the server strips the id and sends the three keys; sent directly, the owner refuses the
    extra key by name (not its value) and does not strip the id."""
    env.arm()
    before = snapshot(env)
    extra = {**entry(env.ids["o0"]), f"{PLANT}-key": f"{PLANT}-value"}
    with env.owner() as o:
        answer = send(env, o, extra, "cell-extra", block=vblock(env, entry(env.ids["o0"])))
        assert answer["status"] == "rejected" and answer["reason"] == "invalid_entry", answer
        assert f"{PLANT}-key" in answer["detail"] and f"{PLANT}-value" not in json.dumps(answer), answer
        padded = entry(f"  {env.ids['o0']}  ")
        rejected(send(env, o, padded, "cell-padded", block=vblock(env, entry(env.ids["o0"]))), "not_found")
    assert snapshot(env) == before


@requires_linux_owner
def test_a_lone_surrogate_in_a_keyword_is_stored_as_escaped_json_as_flag_off_does(env, monkeypatch):
    """The keywords column holds escaped JSON, so a keyword that cannot be encoded does not stop the row. Flag OFF
    writes it and marks the vector; flag ON with the vector the server could not make does the same. Both pin."""
    keywords = [f"{PLANT}-kw-a", f"{PLANT}-kw-b", "kw-\ud800-c"]
    env.arm()
    env.embedder(monkeypatch, fail=-1)
    env.set_flag(ABSENT, FLAG_KEY)
    off = json.loads(env.call(TOOL, json.dumps({"summaries": [entry(env.ids["o0"], keywords=keywords)]})))
    assert off["failed"] == 0 and off["applied"] == 1, off
    off_state = State(env.home, env.ids["o0"])
    env.arm()
    with env.owner() as o:
        answer = send(env, o, entry(env.ids["o0"], keywords=keywords), "cell-kw", block=failure_block())
    on = reply_of(answer)
    on_state = State(env.home, env.ids["o0"])
    assert on["embedding_refresh"] == "pending" == off["ok"][0]["embedding_refresh"], (on, off)
    assert on["embedding_refresh_reason"] == off["ok"][0]["embedding_refresh_reason"], (on, off)
    assert (on_state.summary, on_state.keywords) == (off_state.summary, off_state.keywords)
    assert on_state.mark["reason"] == off_state.mark["reason"] and on_state.embedding == off_state.embedding


# --- the text index (cell 25) and the ledger (cell 21) --------------------------------------------------------------


def _fts(home, word) -> list:
    return sorted(r[0] for r in query(home, "SELECT id FROM nodes WHERE rowid IN "
                                            "(SELECT rowid FROM nodes_fts WHERE nodes_fts MATCH ?)", (word,)))


@requires_linux_owner
def test_cell25_after_a_rewrite_the_old_words_no_longer_match_and_the_new_ones_do(env):
    """Cell 25 (trap 2): the summary UPDATE fires the text-index resync, which the allowlist must admit. Mutant:
    the trigger's writes denied."""
    env.arm()
    node = env.ids["o0"]
    old = [f"{PLANT}-oldwordone", f"{PLANT}-oldwordtwo", f"{PLANT}-oldwordthree"]
    with env.owner() as o:
        assert send(env, o, entry(node, summary="the first summary oldmarkerword", keywords=old), "cell-fts-1")[
            "status"] == "ok"
        assert node in _fts(env.home, "oldmarkerword")
        assert send(env, o, entry(node, summary="the second summary newmarkerword"), "cell-fts-2")["status"] == "ok"
    assert node not in _fts(env.home, "oldmarkerword") and node in _fts(env.home, "newmarkerword")


@requires_linux_owner
@pytest.mark.parametrize("kind", ["good", "skipped", "refused", "reused"])
def test_cell21_no_text_of_the_entry_is_in_a_ledger_column_a_refusal_or_a_log_line(env, kind, caplog):
    """Cell 21: a marker word in the summary and in the keywords is in no ledger column, no refusal and no log line.
    Mutant: the whole reply stored, with the summary in it."""
    env.arm()
    caplog.set_level(0)
    node = env.ids["o0"]
    e = entry(node, summary=f"{PLANT}-marker-summary the counts", keywords=[f"{PLANT}-marker-a", f"{PLANT}-marker-b",
                                                                           f"{PLANT}-marker-c"])
    with env.owner() as o:
        if kind == "refused":
            answer = send(env, o, e, "cell-text", block=vblock(env, e, text_sha256=sha("another")))
        else:
            answer = send(env, o, e, "cell-text", block=SKIPPED if kind == "skipped" else None)
        if kind == "reused":
            answer = send(env, o, entry(node, summary=f"{PLANT}-marker-other the counts"), "cell-text",
                          block=vblock(env, e))
    text = json.dumps(answer) + repr(ledger_rows(env.home, TOOL)) + caplog.text
    if kind == "reused":
        assert answer["reason"] == "request_id_reused"
    else:
        assert (answer["status"], answer.get("reason")) == (("rejected", "recipe_changed") if kind == "refused"
                                                            else ("ok", None)), answer
    assert PLANT not in text, [line for line in text.split() if PLANT in line]


@requires_linux_owner
def test_cell23_the_store_wide_embedding_flag_never_changes(env):
    """Cell 23. This tool sets and clears the node's own mark only. Embedder down, then up, a failed store step, a
    skipped block: the store's restore flag row is as it was. Mutant: the create's store function used."""
    need_vec(env)
    env.arm()
    leftover_flag(env.home, "per-node-failures (cell)", all_embedded=False)
    flag = flag_row(env.home)
    with env.owner() as o:
        for n, block in enumerate((failure_block(), SKIPPED, None)):
            e = entry(env.ids[f"o{n}"])
            assert send(env, o, e, f"cell-flag-{n}", block=block)["status"] == "ok"
            assert flag_row(env.home) == flag, n
    env.arm()
    leftover_flag(env.home, "per-node-failures (cell)", all_embedded=False)
    flag = flag_row(env.home)
    block_vector_store(env.home)
    with env.owner() as o:
        assert send(env, o, entry(env.ids["o0"]), "cell-flag-store")["status"] == "ok"
    assert flag_row(env.home) == flag


@requires_linux_owner
def test_cell24_without_the_shadow_table_guard_the_remedy_names_this_tools_flag(env, monkeypatch):
    """Cell 24. Mutant: the create's fixed text."""
    monkeypatch.setattr(env.eo, "_set_shadow_table_guard", lambda conn, on: None)
    env.arm()
    before = snapshot(env)
    with env.owner() as o:
        answer = send(env, o, entry(env.ids["o0"]), "cell-nodefence")
    assert answer["status"] == "rejected" and answer["reason"] == "create_guard_unavailable", answer
    assert FLAG_KEY in answer["remedy"] and "creates_via_owner" not in json.dumps(answer), answer
    assert snapshot(env) == before


@requires_linux_owner
def test_the_shadow_table_guard_is_off_again_after_a_write(env):
    env.arm()
    with env.owner() as o:
        before = o._owner_conn.getconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE)
        assert send(env, o, entry(env.ids["o0"]), "cell-restore")["status"] == "ok"
        assert o._owner_conn.getconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE) == before is False


# --- the body inside the owner's lock (cell 16, N7) ------------------------------------------------------------------


class Forbidden:
    """Stands in for the embedder: any call is recorded and raises."""

    def __init__(self):
        self.calls = []

    def is_available(self):
        self.calls.append("is_available")
        raise AssertionError("the embedder was asked inside the owner")

    def embed(self, *a, **k):
        self.calls.append("embed")
        raise AssertionError("the embedder was asked inside the owner")

    def revive(self, *a, **k):
        self.calls.append("revive")
        raise AssertionError("the embedder was asked inside the owner")

    _revive_cooldown: dict = {}


@requires_linux_owner
@pytest.mark.parametrize("kind", ["vector", "skipped", "failure", "refused"])
def test_n7_the_embedder_is_never_called_in_the_owner(env, monkeypatch, kind):
    """N7: the model must not run under the write lock, for any kind of block. Mutant: `block=None` passed to the
    one-entry write (compute mode)."""
    env.arm()
    forbidden = Forbidden()
    monkeypatch.setattr(env.core, "_embedder", forbidden)
    e = entry(env.ids["o0"])
    block = {"vector": None, "skipped": SKIPPED, "failure": failure_block(),
             "refused": vblock(env, e, text_sha256=sha("other"))}[kind]
    with env.owner() as o:
        answer = send(env, o, e, "cell-never", block=(vblock(env, e) if kind == "vector" else block))
    assert forbidden.calls == [], forbidden.calls
    assert (answer["status"], answer.get("reason")) == (("rejected", "recipe_changed") if kind == "refused"
                                                        else ("ok", None)), answer


@requires_linux_owner
def test_n7_a_missing_lent_block_is_a_refusal_never_compute_mode(env, monkeypatch):
    """No lent block in the body: refused by name, the embedder never asked, nothing written."""
    env.arm()
    forbidden = Forbidden()
    monkeypatch.setattr(env.core, "_embedder", forbidden)
    import contextlib

    monkeypatch.setattr(env.core, "prepared_embedding", lambda block: contextlib.nullcontext())
    before = snapshot(env)
    with env.owner() as o:
        answer = send(env, o, entry(env.ids["o0"]), "cell-nolent")
    rejected(answer, "no_vector_block")
    assert forbidden.calls == [] and snapshot(env) == before


@requires_linux_owner
@pytest.mark.parametrize("kind", ["vector", "skipped", "failure"])
def test_cell16_the_body_opens_nothing_of_its_own(env, monkeypatch, kind):
    """Cell 16 (owner part): while the body runs under the lock, no store connection of its own, no socket, no
    second lock and no file under the home except `config.json` (read for the epoch). Mutant: a file opened."""
    import os

    env.arm()
    home, tw = env.home, tool_writes()
    inside, violations = threading.local(), []

    def active():
        return getattr(inside, "on", False)

    def guard(label, real):
        def call(*a, **k):
            if active():
                violations.append((label, repr(a[:1])))
            return real(*a, **k)
        return call

    def open_guard(real):
        def call(file, *a, **k):
            if active() and str(file).startswith(str(home)) and not str(file).endswith("config.json"):
                violations.append(("open", os.path.basename(str(file))))
            return real(file, *a, **k)
        return call

    real_run = tw.run_body

    def run_body(*a, **k):
        inside.on = True
        try:
            return real_run(*a, **k)
        finally:
            inside.on = False

    monkeypatch.setattr(tw, "run_body", run_body)
    e = entry(env.ids["o0"])
    block = {"vector": vblock(env, e), "skipped": SKIPPED, "failure": failure_block()}[kind]
    with env.owner() as o:
        monkeypatch.setattr(sqlite3, "connect", guard("sqlite3.connect", sqlite3.connect))
        monkeypatch.setattr(socket.socket, "connect", guard("socket.connect", socket.socket.connect))
        monkeypatch.setattr(o, "_owner_write", guard("_owner_write", o._owner_write))
        monkeypatch.setattr(builtins, "open", open_guard(builtins.open))
        monkeypatch.setattr(io, "open", open_guard(io.open))
        try:
            answer = send(env, o, e, "cell-sweep", block=block)
        finally:
            monkeypatch.undo()
    assert answer["status"] == "ok" and violations == [], (answer, violations)


# --- the read-back (snapshot) ---------------------------------------------------------------------------------------

UNDONE = {
    "summary_changed": "UPDATE nodes SET recall_summary = 'changed behind the owner' WHERE id = '{node}'",
    "keywords_changed": "UPDATE nodes SET recall_keywords = '[\"x\"]' WHERE id = '{node}'",
    "tightening_back": "UPDATE nodes SET needs_tightening = 1 WHERE id = '{node}'",
    "missing_back": "UPDATE nodes SET summary_missing = 1 WHERE id = '{node}'",
    "vector_changed": "UPDATE nodes SET embedding = '[0.5]' WHERE id = '{node}'",
    "mark_gone": "UPDATE nodes SET metadata = '{{}}' WHERE id = '{node}'",
}


@requires_linux_owner
@pytest.mark.parametrize("name", sorted(UNDONE))
def test_a_write_that_does_not_read_back_is_not_durable(env, monkeypatch, name):
    """The fresh connection sees one piece of the write changed: the answer is not `durable`, names the node and
    carries no text of the entry. Mutant: the summary (or the keywords, the marks, the vector) left out of the
    read-back."""
    env.arm()
    node = env.ids["o0"]
    real, done = env.eo.EngramdOwner._ledger_fresh_connection, []
    home = env.home

    def tampered(self):
        if not done:
            conn = sqlite3.connect(str(home / "knowledge.db"))
            try:
                if conn.execute("SELECT 1 FROM nodes WHERE id = ? AND recall_summary IS NOT NULL", (node,)).fetchone():
                    conn.execute(UNDONE[name].format(node=node))
                    conn.commit()
                    done.append(name)
            finally:
                conn.close()
        return real(self)

    monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_fresh_connection", tampered)
    if name == "mark_gone":
        execute(env.home, "UPDATE nodes SET metadata = ? WHERE id = ?", (json.dumps({"k": 1}), node))
    with env.owner() as o:
        e = entry(node, summary=f"{PLANT}-summary", keywords=[f"{PLANT}-k1", f"{PLANT}-k2", f"{PLANT}-k3"])
        answer = send(env, o, e, "cell-readback", block=SKIPPED if name == "mark_gone" else None)
    assert done and answer["status"] == "ok" and answer["verdict"] != "durable", (done, answer)
    assert node in json.dumps(answer) and PLANT not in json.dumps(answer), answer
    assert PLANT not in repr(ledger_rows(env.home, TOOL))


@requires_linux_owner
@pytest.mark.parametrize("where", ["payload", "entry"])
def test_a_long_key_name_is_cut_in_the_refusal(env, where):
    """A refusal names the unknown key, at most 64 characters of it. Mutant: the cut left out (either place)."""
    env.arm()
    e, long_key = entry(env.ids["o0"]), "k" * 5000
    payload = {"summaries": [e], long_key: 1} if where == "payload" else {"summaries": [{**e, long_key: 1}]}
    with env.owner() as o:
        answer = send(env, o, e, "cell-long-key", payload=payload)
    text = json.dumps(answer)
    assert answer["status"] == "rejected" and "k" * 64 in text and "k" * 65 not in text, text[:400]


def test_the_snapshot_holds_hashes_of_the_texts_and_never_the_texts(env):
    """What the read-back keeps in memory for a node: the sha256 of the two texts, not the texts."""
    env.arm()
    node = env.ids["o0"]
    execute(env.home, "UPDATE nodes SET recall_summary = ?, recall_keywords = ? WHERE id = ?",
            (f"{PLANT}-stored-summary", json.dumps([f"{PLANT}-stored-keyword"]), node))
    conn = sqlite3.connect(str(env.home / "knowledge.db"))
    try:
        snap = tool_writes().summaries_snapshot(conn, [node])
    finally:
        conn.close()
    assert snap and PLANT not in repr(snap)
    assert sha(f"{PLANT}-stored-summary") in repr(snap) and sha(json.dumps([f"{PLANT}-stored-keyword"])) in repr(snap)


# --- the pending replay and the id (N6) ------------------------------------------------------------------------------


@requires_linux_owner
def test_n6_the_op_hands_out_no_id_so_a_pending_row_is_a_refusal_on_replay(env, monkeypatch):
    """N6: only a create answers `ok` on a pending replay. Mutant: the pending-replay branch taken for this op."""
    env.arm()
    skip_settle_once(env, monkeypatch)
    e = entry(env.ids["o0"])
    with env.owner() as o:
        first = send(env, o, e, "cell-pending")
        assert first["status"] == "ok", first
        replay = send(env, o, e, "cell-pending")
    assert replay["status"] == "rejected" and replay["reason"] == "readback_mismatch", replay
    assert replay["commit"] == "committed_unverified", replay
    assert [r["verdict"] for r in ledger_rows(env.home, TOOL)] == ["pending"]


# --- the sites part 1 moved from "is a create" to "carries a vector" (N4) ----------------------------------------------


@requires_linux_owner
def test_n4_site_param_check_takes_the_vector_block(env):
    """The owner's parameter check admits `embedding` for this op and refuses a stray key. Mutant: the check asks
    `CREATE_WRITE_OPS`."""
    env.arm()
    e = entry(env.ids["o0"])
    before = snapshot(env)
    with env.owner() as o:
        bad = params(json.dumps({"summaries": [e]}), vblock(env, e), "cell-param")
        bad["caller"] = "someone"
        answer = wire(o, TOOL, bad, "cell-param")
        assert answer["status"] == "rejected" and answer["reason"] == "invalid_params", answer
        assert "embedding" in answer["detail"]
        assert send(env, o, e, "cell-param")["status"] == "ok"
    assert snapshot(env) != before


@requires_linux_owner
def test_n4_site_block_read_gives_the_body_its_block(env):
    """A skipped block reaches the body: the entry is written and marked. Mutant: the block read for creates only
    (the body gets none and refuses)."""
    env.arm()
    node = env.ids["o0"]
    with env.owner() as o:
        answer = send(env, o, entry(node), "cell-block", block=SKIPPED)
    assert reply_of(answer)["embedding_refresh_reason"] == "unavailable", answer
    assert State(env.home, node).mark["reason"] == "unavailable"


@requires_linux_owner
def test_n4_site_vec0_is_loaded_before_the_write(env):
    """A good vector reaches the mirror: the vector extension is loaded on the owner's connection before the
    authorizer goes on. Mutant: the load for creates only (the mirror step fails and the entry is `pending`)."""
    need_vec(env)
    env.arm()
    node = env.ids["o0"]
    with env.owner() as o:
        answer = send(env, o, entry(node), "cell-vec0")
    assert reply_of(answer)["embedding_refresh"] == "refreshed", answer
    assert len(mirror_of(env, node)) == 1


@requires_linux_owner
def test_n4_site_shadow_guard_is_on_while_the_op_runs(env, monkeypatch):
    """A statement the allowlist admits by name for the text index's own writes is stopped by SQLite's defensive
    mode. Mutant: the guard turned on for creates only."""
    ran, raised = [], []

    def planted(payload_json, finish):
        conn = env.core._get_db()
        ran.append(True)
        try:
            conn.execute("INSERT INTO nodes_fts_data VALUES (999999999, x'00')")
        except sqlite3.Error as exc:
            raised.append(str(exc))
            raise
        conn.commit()
        return finish(json.dumps({"status": "ok"}))

    env.arm()
    indexes = index_rows(env)
    monkeypatch.setattr(tool_writes(), TOOL, planted, raising=False)
    with env.owner() as o:
        answer = send(env, o, entry(env.ids["o0"]), "cell-guard")
    assert ran and raised and answer["status"] != "ok", (ran, raised, answer)
    assert index_rows(env) == indexes


@requires_linux_owner
def test_n4_site_shadow_tables_of_the_mirror_are_marked(env, monkeypatch):
    """The vector mirror's shadow tables are marked when the schema is parsed again, so the guard covers them. A
    statement the allowlist admits by name for vec0's own insert is stopped. Mutant: the marking for creates
    only."""
    need_vec(env)
    ran, raised = [], []

    def planted(payload_json, finish):
        conn = env.core._get_db()
        ran.append(True)
        try:
            conn.execute("INSERT INTO vec_nodes_rowids (id) VALUES ('cell-planted')")
        except sqlite3.Error as exc:
            raised.append(str(exc))
            raise
        conn.commit()
        return finish(json.dumps({"status": "ok"}))

    env.arm()
    indexes = index_rows(env)
    monkeypatch.setattr(tool_writes(), TOOL, planted, raising=False)
    with env.owner() as o:
        answer = send(env, o, entry(env.ids["o0"]), "cell-mark")
    assert ran and raised and answer["status"] != "ok", (ran, raised, answer)
    assert index_rows(env) == indexes


# --- the authorizer (cell 26, N5) ------------------------------------------------------------------------------------

#: What the op writes, measured with a recording authorizer on the real schema, as (verb, table, column, trigger).
#: Statements the text index and the vector mirror make themselves carry no trigger.
NODE_COLUMNS = ("recall_summary", "recall_keywords", "needs_tightening", "summary_missing", "embedding", "metadata")


def _record(env, monkeypatch) -> set:
    seen: set = set()
    real = env.eo._tool_write_allows

    def recording(tool):
        inner = real(tool)

        def allows(action, arg1, arg2, db, trigger):
            if action in VERBS:
                seen.add((VERBS[action], arg1, arg2 if action == sqlite3.SQLITE_UPDATE else None, trigger))
            elif action == sqlite3.SQLITE_SAVEPOINT:
                seen.add(("savepoint", arg2, None, None))
            elif action == sqlite3.SQLITE_PRAGMA:
                seen.add(("pragma", arg1, arg2, None))
            return inner(action, arg1, arg2, db, trigger)

        return allows

    monkeypatch.setattr(env.eo, "_tool_write_allows", recording)
    return seen


def _states(env, monkeypatch):
    """The three states of the mirror row, a chunk border, and an entry that stays pending: each runs the op once."""
    need_vec(env)
    node = lambda: env.ids["o0"]  # noqa: E731
    for state in ("present", "absent", "border_add", "border_replace", "pending", "pending_with_mark", "merge"):
        env.arm()
        if state == "present":
            seed_old(env, node())
        elif state == "border_add":
            _seed_vectors(env, VEC_CHUNK)
            assert _chunks(env) == 1
        elif state == "border_replace":
            _seed_vectors(env, VEC_CHUNK - 1)
            _seed_vectors(env, 0, ids=[node()])
            assert _chunks(env) == 1
        elif state == "pending_with_mark":
            execute(env.home, "UPDATE nodes SET metadata = ? WHERE id = ?",
                    (json.dumps({MARK: {"reason": "embed", "stage": "strict_refresh", "at": "x"}}), node()))
        with env.owner() as o:
            block = SKIPPED if state.startswith("pending") or state == "merge" else None
            # a segment merge of the text index: FTS5 rewrites its segments from the sixteenth small one of a level
            for n in range(20 if state == "merge" else 1):
                e = entry(node(), summary=f"{SUMMARY} number {n} w{n}a w{n}b")
                answer = send(env, o, e, f"cell-state-{state}-{n}", block=block)
                assert answer["status"] == "ok", (state, n, answer)
        if state == "border_add":
            assert _chunks(env) == 2
        yield state


@requires_linux_owner
def test_cell26_the_op_writes_exactly_what_the_measured_list_says(env, monkeypatch):
    """Cell 26 (trap 2 and 3), measured, never copied from a create: the recorded statements of the op, over a
    mirror row present, absent, at a chunk border (add and replace) and for an entry left pending, are the list."""
    seen = _record(env, monkeypatch)
    list(_states(env, monkeypatch))
    expected = EXPECTED_WRITES
    assert seen == expected, (sorted(seen - expected, key=repr), sorted(expected - seen, key=repr))


#: The measurement above, by hand: the recorded statements of the op (the owner's own list is compared to it below).
EXPECTED_WRITES = (
    {("update", "nodes", c, None) for c in NODE_COLUMNS}
    | {("insert", "nodes_fts", None, "nodes_fts_rewrite_resync")}
    # the text index's own shadow writes; the deletes are FTS5 merging its segments
    | {(v, t, None, None) for v in ("insert", "delete") for t in ("nodes_fts_data", "nodes_fts_idx", "nodes_fts_docsize")}
    # the mirror: a stored row's vector updated in place, a missing row inserted, and the chunk rows when a new chunk
    # opens. No delete on any vector table.
    | {("update", "vec_nodes", "embedding", None)}
    | {("insert", t, None, None)
       for t in ("vec_nodes", "vec_nodes_rowids", "vec_nodes_chunks", "vec_nodes_vector_chunks00")}
    | {("update", "vec_nodes_rowids", c, None) for c in ("chunk_id", "chunk_offset")}
    | {("pragma", "data_version", None, None), ("savepoint", "recall_summary_vector_refresh", None, None)})


@requires_linux_owner
def test_the_only_row_of_a_chunk_is_replaced_in_place(env):
    """The only row of a chunk is updated where it is, so vec0 drops no chunk and needs no delete the list lacks.
    Mutant: the mirror step deletes the row and inserts it again (the entry is then refused)."""
    need_vec(env)
    env.arm()
    node = env.ids["o0"]
    seed_old(env, node, mirror=False)
    _seed_vectors(env, 0, ids=[node])
    before = mirror_of(env, node)
    with env.owner() as o:
        answer = send(env, o, entry(node), "cell-lone")
    assert answer["status"] == "ok" and answer["verdict"] == "durable", answer
    after = mirror_of(env, node)
    assert len(after) == len(before) == 1 and after != before and _chunks(env) == 1


@requires_linux_owner
def test_cell26_the_allowlist_admits_exactly_the_measured_list(env):
    """The owner's authorizer asked about every write of the real schema, with each trigger. Mutant: a table
    admitted by family name."""
    allows = env.eo._tool_write_allows(TOOL)
    env.arm()
    need_vec(env)
    env.core._db_setup_done_paths.add(str((env.home / "knowledge.db").resolve()))
    conn = env.core._get_db()
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        columns = {t: [r[1] for r in conn.execute("SELECT * FROM pragma_table_info(?)", (t,))] for t in tables}
        triggers = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")]
    finally:
        conn.close()
    for extra in ("nodes_fts_vocab", "nodes_fts_content", "vec_nodes_info", "vec_nodes_auxiliary",
                  "vec_nodes_vector_chunks01", "vec_nodes_metadatachunks00"):
        columns.setdefault(extra, ["id"])
    admitted = set()
    for table, cols in columns.items():
        for trigger in (None, "another_trigger", *triggers):
            for code in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE):
                if allows(code, table, None, "main", trigger):
                    admitted.add((VERBS[code], table, None, trigger))
            admitted |= {("update", table, c, trigger) for c in cols
                         if allows(sqlite3.SQLITE_UPDATE, table, c, "main", trigger)}
    writes = {w for w in EXPECTED_WRITES if w[0] in ("insert", "update", "delete")}
    assert admitted == {w for w in writes if w[1] in columns}, (sorted(admitted - writes, key=repr),
                                                                  sorted(writes - admitted, key=repr))
    for write in writes:  # never in another database
        code = {v: k for k, v in VERBS.items()}[write[0]]
        assert not allows(code, write[1], write[2], "temp", write[3]), write
    for code in (sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_ATTACH):
        assert not allows(code, "nodes", None, "main", None), code
    assert allows(sqlite3.SQLITE_PRAGMA, "data_version", None, "main", None)
    assert not allows(sqlite3.SQLITE_PRAGMA, "journal_mode", None, "main", None)
    assert not allows(sqlite3.SQLITE_PRAGMA, "data_version", "1", "main", None)
    for verb in ("BEGIN", "RELEASE", "ROLLBACK"):
        assert allows(sqlite3.SQLITE_SAVEPOINT, verb, "recall_summary_vector_refresh", None, None)
        assert not allows(sqlite3.SQLITE_SAVEPOINT, verb, "engram_use_restamp", None, None)
        assert not allows(sqlite3.SQLITE_SAVEPOINT, verb, "another", None, None)


@requires_linux_owner
def test_the_lender_admits_the_three_long_spellings_of_the_refresh_savepoint_only(env, monkeypatch):
    """The lent connection takes this op's savepoint in exactly the three long forms and no short one."""
    env.arm()
    seen = {}

    def planted(payload_json, finish):
        conn = env.core._get_db()
        name = "recall_summary_vector_refresh"
        for form in (f"SAVEPOINT {name}", f"ROLLBACK TO SAVEPOINT {name}", f"RELEASE SAVEPOINT {name}",
                     f"RELEASE {name}", f"ROLLBACK TO {name}", "SAVEPOINT another", "SAVEPOINT engram_use_restamp"):
            try:
                conn.execute(form)
                seen[form] = True
            except Exception:  # noqa: BLE001 -- the lender's refusal is not a sqlite error
                seen[form] = False
        conn.commit()
        return finish(json.dumps({"status": "ok"}))

    monkeypatch.setattr(tool_writes(), TOOL, planted, raising=False)
    with env.owner() as o:
        send(env, o, entry(env.ids["o0"]), "cell-spell")
    assert [f for f, ok in seen.items() if ok] == [
        "SAVEPOINT recall_summary_vector_refresh", "ROLLBACK TO SAVEPOINT recall_summary_vector_refresh",
        "RELEASE SAVEPOINT recall_summary_vector_refresh"], seen


@requires_linux_owner
@pytest.mark.parametrize("statement", [
    "UPDATE nodes SET claim = 'changed'",
    "UPDATE nodes SET trust_tier = 'our_side'",
    "UPDATE nodes SET status = 'retracted'",
    "DELETE FROM nodes",
    "INSERT INTO edges (source_id, target_id, relation, created_at) VALUES ('a', 'b', 'about', 'x')",
    "UPDATE edges SET relation = 'about'",
    "INSERT INTO edit_history (node_id, field, old_value, new_value, changed_at) VALUES ('a', 'b', 'c', 'd', 'e')",
    "UPDATE sequences SET last_num = 0",
    "UPDATE embedding_restore_state SET not_fully_restored = 1",
    "INSERT INTO embedding_restore_state VALUES (7, 1, 3, 'x', 'y')",
    "DELETE FROM owner_write_ledger",
    "DELETE FROM focus_sets",
    "UPDATE focus_state SET active_set_name = 'x'",
    "DROP TABLE sequences",
    "DELETE FROM nodes_fts",
    "DELETE FROM nodes_fts_data",
    "DELETE FROM nodes_fts_docsize",
    "UPDATE nodes_fts_config SET v = v",
    "INSERT INTO nodes_fts(nodes_fts) VALUES ('delete-all')",
    "DELETE FROM vec_nodes",
    "DELETE FROM vec_nodes_chunks",
    "DELETE FROM vec_nodes_vector_chunks00",
    "DELETE FROM vec_nodes_rowids",
    "UPDATE vec_nodes_rowids SET id = id",
    "INSERT INTO vec_nodes_chunks (size, validity, rowids) VALUES (1024, x'00', x'00')",
])
def test_n5_a_planted_statement_outside_the_list_is_refused_at_the_statement(env, monkeypatch, statement):
    """One statement per table family, driven through the op: the statement ITSELF must raise (a planted body is
    refused for other reasons too, so the op's answer alone would not say). Nothing changes."""
    ran, raised = [], []

    def planted(payload_json, finish):
        conn = env.core._get_db()
        ran.append(True)
        try:
            conn.execute(statement)
        except sqlite3.Error as exc:
            raised.append(str(exc))
            raise
        conn.commit()
        return finish(json.dumps({"status": "ok"}))

    env.arm()
    if " vec_" in statement:
        need_vec(env)
    before, indexes = store_rows(env.home), index_rows(env)
    monkeypatch.setattr(tool_writes(), TOOL, planted, raising=False)
    with env.owner() as o:
        answer = send(env, o, entry(env.ids["o0"]), "cell-plant")
    assert ran and raised and answer["status"] != "ok", (ran, raised, answer)
    assert store_rows(env.home) == before and index_rows(env) == indexes and ledger_rows(env.home, TOOL) == []


def test_the_flag_remedy_texts_name_this_tools_flag(env):
    """Trap 8: every fixed text of a refusal of this tool that tells the reader to turn a flag off names
    `summaries_via_owner`."""
    import engram_recall_summaries as rs

    for reason, (detail, remedy) in rs.ENTRY_REFUSALS.items():
        assert "creates_via_owner" not in detail + remedy, reason
        assert "updates_via_owner" not in detail + remedy, reason
