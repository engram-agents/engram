"""Shared harness for the unit S-4.3 cells, first tool `engram_ask` (#5473, part of #2652): node creation runs in
the owner.

Built on the S-4.1 harness (`_s41_harness`): same throwaway homes, in-process owner, spies and fake owner. What
differs for creation is here: the flag, the names the spec leaves open, a deterministic fake embedder, the params
block that carries the server's vector, and the payloads.

The names the spec does not fix were chosen with the cells and are written ONCE, in the block below.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import threading

import pytest

from _s41_harness import ABSENT, Env, execute, query, wire

# --- the names the cells assert ---------------------------------------------------------------------------------

FLAG_KEY = "creates_via_owner"  # fixed by the spec: `engramd.creates_via_owner`, default OFF
TOOL = "engram_ask"  # owner method name = tool name
REGISTRY = "CREATE_WRITES"  # in `engram_tool_writes`: container whose `set()` holds the creating tools
TEXT_BUILDER = "_embedding_text_from_fields"  # in `engram_core`: the pure text rule both sides call
PARAM_BLOCK = "embedding"  # the params key beside payload_json and request_id; not in the digest
BLOCK_VECTOR, BLOCK_SHA, BLOCK_EPOCH = "vector", "text_sha256", "epoch"  # a computed vector
BLOCK_FAILURE = "failure"  # the server's embedder failed: the outcome's fields
BLOCK_SKIPPED = "skipped"  # the server has no embedder: {"skipped": true}
REASON_TEXT = "recipe_changed"  # the publish primitive's own name for a text mismatch
REASON_EPOCH = "epoch_changed"  # the publish primitive's own name for another model / dimension
REASON_DIMENSION = "bad_dimension"  # the owner's existing parameter-refusal class
REASON_BLOCK = "invalid_params"  # a malformed params block, refused as a parameter and not by the body
REASON_NON_FINITE = "non_finite"  # the owner's existing parameter-refusal class
REASON_NORM = "unusable_norm"  # no cosine distance: the squared L2 norm is zero or beyond float32

#: Fixed by the design read (comment 8133666409 on #5473): the search a reply names when it can give no id, and the
#: sentence a committed-but-unverified create keeps.
SEARCH_TOOL = "engram_query"
CITE_SENTENCE = "Do NOT cite it until re-verified"

PLANT = "PLANT"
DIMENSION = 384
REACHED_EVENT = "engram.telemetry.reached"  # the wrapper-level event; C6 excludes it by name


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fake_vector(text: str) -> list:
    """A deterministic vector of the store's dimension, exact in float32."""
    seed = hashlib.sha256(text.encode("utf-8")).digest()
    return [(seed[n % 32] + n) % 251 / 256.0 for n in range(DIMENSION)]


class FakeEmbedder:
    """Stands in for `engram_core._embedder`. `fail`: how many embed calls raise (-1 = all of them).
    `vector`: a function replacing the good vector. Every call records the thread that made it."""

    def __init__(self, fail: int = 0, message: str = f"{PLANT}-embedder-down", vector=None):
        self.fail, self.message, self.vector = fail, message, vector or fake_vector
        self.embeds, self.revives = [], []
        self._revive_cooldown: dict = {}
        self.on_revive = None

    def is_available(self):
        return True

    def embed(self, text, _model):
        self.embeds.append((text, threading.get_ident()))
        if self.fail:
            self.fail -= 1 if self.fail > 0 else 0
            raise RuntimeError(self.message)
        return self.vector(text)

    def revive(self, model):
        self.revives.append((model, threading.get_ident()))
        if self.on_revive:
            self.on_revive()
        return True


#: Vectors of finite, in-range numbers that have no KNN distance (the rule of `engram_embedding_publish`).
NO_DISTANCE_VECTORS = {"zero": [0.0] * DIMENSION, "overflow_norm": [3.0e38] * DIMENSION,
                       "underflow_norm": [1e-200] * DIMENSION}
#: The largest kind that is accepted: every element equal, the squared norm just inside the float32 maximum.
BOUNDARY_VECTOR = [(3.4028234663852886e38 / DIMENSION) ** 0.5 * 0.999] * DIMENSION


# --- payloads -----------------------------------------------------------------------------------------------------


def plain(i) -> dict:
    return {"question": f"{PLANT}-question what is measured?"}


def full(i) -> dict:
    """Every field, with the padding and repeats the body normalises: the question is NOT stripped, the context
    ids are stripped and kept in order with repeats (one names no node), `bears_on` is stripped and deduplicated."""
    return {"question": f"  {PLANT}-question what is measured?  ",
            "context_ids": f" {i['o0']} , {PLANT}-no-such-node ,{i['o1']}, {i['o0']}",
            "category": "research", "lacks": "synthesis",
            "bears_on": f"{i['o2']}, {i['o2']} ,{i['o3']}"}


def other(i) -> dict:
    return {**full(i), "question": f"{PLANT}-another question?"}


def refused_missing(i) -> dict:
    return {**full(i), "bears_on": f"{i['o2']},no-such-node"}


PAYLOADS = [("plain", plain), ("full", full)]

#: (name, payload): every refusal of the body. Retracted and wrong-type targets need the arm prepared (`prepare`).
REFUSALS = [
    ("empty_question", lambda i: {"question": "   "}),
    ("bad_category", lambda i: {**full(i), "category": f"{PLANT}-category"}),
    ("bad_lacks", lambda i: {**full(i), "lacks": f"{PLANT}-lacks"}),
    ("bears_on_missing", refused_missing),
    ("bears_on_not_current", lambda i: {**full(i), "bears_on": i["o4"]}),
    ("bears_on_wrong_type", lambda i: {**full(i), "bears_on": i["person"]}),
]


# --- the store ------------------------------------------------------------------------------------------------------


class AskEnv(Env):
    """The S-4.1 store, plus the restore-flag table a real store has. `o4` is made not current in every arm, for
    the refusal that needs it."""

    def _build(self) -> dict:
        i = super()._build()
        conn = sqlite3.connect(str(self.template / "knowledge.db"))
        try:
            self.core._ensure_embedding_restore_state_table(conn)
            conn.execute("UPDATE nodes SET is_current = 0 WHERE id = ?", (i["o4"],))
            conn.commit()
        finally:
            conn.close()
        self._checkpoint(self.template)
        return i

    def set_flag(self, value, key: str = FLAG_KEY):
        path = self.home / "config.json"
        cfg = json.loads(path.read_text()) if path.exists() else {}
        section = cfg.setdefault("engramd", {})
        if value is ABSENT:
            section.pop(key, None)
        else:
            section[key] = value
        path.write_text(json.dumps(cfg), encoding="utf-8")

    def embedder(self, mp, **kw) -> FakeEmbedder:
        fake = FakeEmbedder(**kw)
        mp.setattr(self.core, "_embedder", fake)
        return fake

    def epoch(self) -> dict:
        publish = sys.modules.get("engram_embedding_publish")
        if publish is None:
            import engram_embedding_publish as publish
        e = publish.current_epoch()
        return {"model": e.model, "dimension": e.dimension, "normalisation": e.normalisation}

    def block(self, payload: dict, **changes) -> dict:
        """The params block of a good vector for `payload`, as the server computes it."""
        text = payload.get("question", "")
        return {BLOCK_VECTOR: fake_vector(text), BLOCK_SHA: sha(text), BLOCK_EPOCH: self.epoch(), **changes}


def failure_block(detail: str = f"RuntimeError('{PLANT}-embedder-down')") -> dict:
    return {BLOCK_FAILURE: {"detail": detail, "revive_attempted_at": "2026-01-01T00:00:00+00:00",
                            "revive_result": "still-failing",
                            "next_revive_not_before": "2026-01-01T00:05:00+00:00"}}


def params(payload_json: str, block: dict, rid: str) -> dict:
    return {"payload_json": payload_json, "request_id": rid, PARAM_BLOCK: block}


def send(env, owner, payload: dict, rid: str, block: "dict | None" = None, payload_json: "str | None" = None) -> dict:
    """One `engram_ask` request on the owner's socket, as the server would send it."""
    text = payload_json if payload_json is not None else json.dumps(payload)
    return wire(owner, TOOL, params(text, env.block(payload) if block is None else block, rid), rid)


def reply_of(answer: dict) -> dict:
    assert answer["status"] == "ok", answer
    return json.loads(answer["result"]["reply"])


def skip_settle_once(env, mp) -> None:
    """The first committed write keeps its row `pending`. Every later settle runs for real, so a replay that
    settles the row is seen."""
    real, skipped = env.eo.EngramdOwner._ledger_settle, []

    def settle(self, *a, **k):
        if not skipped:
            skipped.append(True)
            return None
        return real(self, *a, **k)

    mp.setattr(env.eo.EngramdOwner, "_ledger_settle", settle)


# --- reading the store ------------------------------------------------------------------------------------------


def questions(home) -> list:
    return query(home, "SELECT id, claim, embedding FROM nodes WHERE type = 'question' ORDER BY id")


def edges_from(home, node_id) -> list:
    return sorted(query(home, "SELECT target_id, relation FROM edges WHERE source_id = ?", (node_id,)))


def utility(home, node_id) -> float:
    return query(home, "SELECT utility_score FROM nodes WHERE id = ?", (node_id,))[0][0] or 0.0


def flag_row(home) -> list:
    return query(home, "SELECT not_fully_restored, null_count, cause, updated_at FROM embedding_restore_state")


def leftover_flag(home, cause: str = "write-embed-failed: left over", all_embedded: bool = True) -> None:
    """A restore flag from an earlier failure. `all_embedded`: give every other current node a vector, so the
    recount after a good write finds no debt."""
    if all_embedded:
        execute(home, "UPDATE nodes SET embedding = ? WHERE embedding IS NULL", (json.dumps(fake_vector("x")),))
    execute(home, "INSERT OR REPLACE INTO embedding_restore_state VALUES (1, 1, 3, ?, '2026-01-01T00:00:00+00:00')",
            (cause,))


def block_vector_store(home) -> None:
    """The vector's own store step fails, on either path: a trigger on `nodes.embedding`."""
    execute(home, f"CREATE TRIGGER cell_block_vector BEFORE UPDATE OF embedding ON nodes "
                  f"BEGIN SELECT RAISE(ABORT, '{PLANT}-store'); END")


def vec_rows(env, node_id) -> "list | None":
    """The vector mirror's row for `node_id`; None where this seat has no vector extension."""
    if not env.core._VEC_BACKEND_AVAILABLE:
        return None
    env.core._db_setup_done_paths.add(str((env.home / "knowledge.db").resolve()))
    conn = env.core._get_db()
    try:
        return [bytes(r[0]) for r in conn.execute("SELECT embedding FROM vec_nodes WHERE node_id = ?", (node_id,))]
    finally:
        conn.close()


@pytest.fixture(scope="module")
def env():
    e = AskEnv()
    try:
        yield e
    finally:
        e.close()


# --- the second tool: `engram_goal_tension` -------------------------------------------------------------------
# Additions only: nothing above this line changes meaning. The template's two goals (`goal`, `goal_paused`) are the
# pair; the body does not look at a goal's lifecycle state.

TENSION = "engram_goal_tension"  # owner method name = tool name
TENSION_ID = "tension_id"
NOT_ANALYZED = "Not analyzed yet"  # today's fixed reply text for a call with no analysis
TRIGGERS_FILE = "principle_triggers.json"


def tension_text(payload: dict) -> str:
    """The claim today's body stores, written here by hand and not taken from the product: the description, and the
    analysis joined on when it is non-empty. Nothing is stripped."""
    text = payload["description"]
    if payload.get("analysis"):
        text += f"\n\nRoot cause analysis: {payload['analysis']}"
    return text


def gt_plain(i) -> dict:
    return {"goal_id_a": i["goal"], "goal_id_b": i["goal_paused"], "description": f"{PLANT}-desc speed against care"}


def gt_full(i) -> dict:
    """Both texts, padded: the body strips neither."""
    return {"goal_id_a": i["goal"], "goal_id_b": i["goal_paused"],
            "description": f"  {PLANT}-desc speed against care  ",
            "analysis": f"  {PLANT}-cause both claim the same hour\n  "}


def gt_other(i) -> dict:
    return {**gt_full(i), "description": f"{PLANT}-desc another tension"}


#: `analysis` in each of the shapes today's body tells apart: absent, empty, null (all "not analyzed") and blank but
#: non-empty (stored and joined as it is).
GT_PAYLOADS = [
    ("plain", gt_plain),
    ("full", gt_full),
    ("empty_analysis", lambda i: {**gt_plain(i), "analysis": ""}),
    ("null_analysis", lambda i: {**gt_plain(i), "analysis": None}),
    ("blank_analysis", lambda i: {**gt_plain(i), "analysis": "  "}),
    ("reversed_goals", lambda i: {**gt_full(i), "goal_id_a": i["goal_paused"], "goal_id_b": i["goal"]}),
]

_A_REQUIRED = "goal_id_a is required and cannot be empty."
_B_REQUIRED = "goal_id_b is required and cannot be empty."
_D_REQUIRED = "description is required and cannot be empty."


def _not_found(node_id: str) -> str:
    return f"Node '{node_id}' not found."


def _not_a_goal(node_id: str, node_type: str) -> str:
    return (f"Protocol violation: engram_goal_tension can only link goal nodes. Node '{node_id}' is type "
            f"'{node_type}'. For factual contradictions, use engram_contradict instead.")


#: (name, payload, today's exact error). The rows with two faults fix the ORDER of the checks: the three required
#: fields, then both nodes exist, then both are goals, then they differ.
GT_REFUSALS = [
    ("a_absent", lambda i: {k: v for k, v in gt_full(i).items() if k != "goal_id_a"}, lambda i: _A_REQUIRED),
    ("a_empty", lambda i: {**gt_full(i), "goal_id_a": ""}, lambda i: _A_REQUIRED),
    ("a_blank", lambda i: {**gt_full(i), "goal_id_a": "   "}, lambda i: _A_REQUIRED),
    ("b_empty", lambda i: {**gt_full(i), "goal_id_b": ""}, lambda i: _B_REQUIRED),
    ("b_blank", lambda i: {**gt_full(i), "goal_id_b": " \n "}, lambda i: _B_REQUIRED),
    ("description_absent", lambda i: {k: v for k, v in gt_full(i).items() if k != "description"},
     lambda i: _D_REQUIRED),
    ("description_blank", lambda i: {**gt_full(i), "description": "   "}, lambda i: _D_REQUIRED),
    ("a_missing", lambda i: {**gt_full(i), "goal_id_a": "no-such-a"}, lambda i: _not_found("no-such-a")),
    ("b_missing", lambda i: {**gt_full(i), "goal_id_b": "no-such-b"}, lambda i: _not_found("no-such-b")),
    ("a_padded", lambda i: {**gt_full(i), "goal_id_a": f" {i['goal']} "}, lambda i: _not_found(f" {i['goal']} ")),
    ("a_not_goal", lambda i: {**gt_full(i), "goal_id_a": i["o0"]}, lambda i: _not_a_goal(i["o0"], "observation_factual")),
    ("b_not_goal", lambda i: {**gt_full(i), "goal_id_b": i["person"]}, lambda i: _not_a_goal(i["person"], "person")),
    ("itself", lambda i: {**gt_full(i), "goal_id_b": i["goal"]},
     lambda i: "Cannot create tension between a goal and itself."),
    ("order_a_before_b_required", lambda i: {**gt_full(i), "goal_id_a": "", "goal_id_b": ""},
     lambda i: _A_REQUIRED),
    ("order_b_before_description", lambda i: {**gt_full(i), "goal_id_b": "", "description": ""},
     lambda i: _B_REQUIRED),
    ("order_description_before_lookup", lambda i: {**gt_full(i), "goal_id_a": "no-such-a", "description": " "},
     lambda i: _D_REQUIRED),
    ("order_both_missing", lambda i: {**gt_full(i), "goal_id_a": "no-such-a", "goal_id_b": "no-such-b"},
     lambda i: _not_found("no-such-a")),
    ("order_existence_before_type", lambda i: {**gt_full(i), "goal_id_a": i["o0"], "goal_id_b": "no-such-b"},
     lambda i: _not_found("no-such-b")),
    ("order_type_a_before_b", lambda i: {**gt_full(i), "goal_id_a": i["o0"], "goal_id_b": i["person"]},
     lambda i: _not_a_goal(i["o0"], "observation_factual")),
    ("order_type_before_itself", lambda i: {**gt_full(i), "goal_id_a": i["o0"], "goal_id_b": i["o0"]},
     lambda i: _not_a_goal(i["o0"], "observation_factual")),
    ("order_missing_before_itself", lambda i: {**gt_full(i), "goal_id_a": "no-such-a", "goal_id_b": "no-such-a"},
     lambda i: _not_found("no-such-a")),
]


def gt_refused(i) -> dict:
    """One refusal that needs the store."""
    return {**gt_full(i), "goal_id_b": "no-such-b"}


def gt_block(env, payload: dict, **changes) -> dict:
    """The params block of a good vector for `payload`, as the server computes it."""
    text = tension_text(payload) if isinstance(payload.get("description"), str) else ""
    return {BLOCK_VECTOR: fake_vector(text), BLOCK_SHA: sha(text), BLOCK_EPOCH: env.epoch(), **changes}


def gt_send(env, owner, payload: dict, rid: str, block: "dict | None" = None) -> dict:
    """One `engram_goal_tension` request on the owner's socket, as the server would send it."""
    block = gt_block(env, payload) if block is None else block
    return wire(owner, TENSION, params(json.dumps(payload), block, rid), rid)


def tensions(home) -> list:
    return query(home, "SELECT id, claim, embedding FROM nodes WHERE type = 'goal_tension' ORDER BY id")


def tension_edges(i) -> list:
    """What `edges_from` gives for a new tension between the two template goals."""
    return sorted([(i["goal"], "tensions"), (i["goal_paused"], "tensions")])


def cached_principles(home, node_id) -> list:
    """The principle ids the tripwire cache on disk holds for `node_id` (a new tension is a trigger of both its
    goals once the cache has been rebuilt after the commit)."""
    path = home / TRIGGERS_FILE
    if not path.exists():
        return []
    return sorted(e["principle_id"] for e in json.loads(path.read_text()).get(node_id, []))


# --- the third tool: `engram_add_conjecture` ------------------------------------------------------------------
# Additions only: nothing above this line changes meaning. It differs from the two tools above in three ways: the
# embedded text folds in the normalised recall summary and keywords, the cited nodes are rewarded, and the reply may
# carry `recall_summary_overrun`.

CONJECTURE = "engram_add_conjecture"  # owner method name = tool name
CJ_ID = "conjecture_id"
CJ_OVERRUN = "recall_summary_overrun"
RECALL_TARGET = 140  # today's recall_summary target, written here by hand
CONFIDENCE_ERROR = "initial_confidence must be a number in [0.10, 0.60]."
_CLAIM_REQUIRED = "claim is required and cannot be empty."
_BASIS_REQUIRED = "basis is required and cannot be empty."


def cj_summary(payload: dict) -> str:
    """The summary today's body stores: stripped; anything that is no string counts as absent."""
    value = payload.get("recall_summary")
    return value.strip() if isinstance(value, str) else ""


def cj_keywords(payload: dict) -> list:
    """The keywords today's body stores: strings only, trimmed, empties and repeats dropped, at most six; anything
    that is no list counts as none."""
    raw = payload.get("recall_keywords")
    out: list = []
    for kw in raw if isinstance(raw, list) else []:
        if isinstance(kw, str) and kw.strip() and kw.strip() not in out:
            out.append(kw.strip())
    return out[:6]


def cj_text(payload: dict) -> str:
    """The text today's row is embedded from, written here by hand and not taken from the product: the claim as
    typed, the stored summary on a new line, the stored keywords after a space."""
    text = payload["claim"]
    if cj_summary(payload):
        text += "\n" + cj_summary(payload)
    if cj_keywords(payload):
        text += " " + " ".join(cj_keywords(payload))
    return text


def cj_plain(i) -> dict:
    return {"claim": f"{PLANT}-claim memory stands in for scale", "basis": f"{PLANT}-basis worth a test"}


def cj_full(i) -> dict:
    """Every field, with what the body normalises: the claim and basis are NOT stripped; the context ids are
    stripped and kept in order with repeats (one names no node); the summary is stripped; the keywords are trimmed,
    deduplicated, emptied of non-strings and capped at six."""
    return {"claim": f"  {PLANT}-claim memory stands in for scale  ",
            "basis": f"  {PLANT}-basis worth a test\n ",
            "initial_confidence": 0.55,
            "context_ids": f" {i['o0']} , {PLANT}-no-such-node ,{i['o1']}, {i['o0']}",
            "recall_summary": f"  {PLANT}-summary memory for scale  ",
            "recall_keywords": [f" {PLANT}-kw1 ", f"{PLANT}-kw2", f"{PLANT}-kw1", "  ", 7, "kw-é3", "kw4",
                                "kw5", "kw6", "kw7-past-the-cap"]}


def cj_other(i) -> dict:
    return {**cj_full(i), "claim": f"{PLANT}-claim another one"}


CJ_PAYLOADS = [
    ("plain", cj_plain),
    ("full", cj_full),
    ("overrun", lambda i: {**cj_plain(i), "recall_summary": "s" * 200}),
    ("padded_to_look_long", lambda i: {**cj_plain(i), "recall_summary": " " * 100 + "s" * 100 + " " * 100}),
    ("padded_overrun", lambda i: {**cj_plain(i), "recall_summary": " " * 9 + "s" * 150 + " " * 9}),
    ("string_confidence", lambda i: {**cj_plain(i), "initial_confidence": "0.30"}),
    ("confidence_over", lambda i: {**cj_plain(i), "initial_confidence": 5}),
    ("confidence_under", lambda i: {**cj_plain(i), "initial_confidence": -1}),
    ("list_context", lambda i: {**cj_plain(i), "context_ids": [i["o1"], i["o0"]]}),
    ("keywords_only", lambda i: {**cj_plain(i), "recall_keywords": ["kw-a", "kw-b"]}),
]


def _too_long(n: int) -> str:
    return f"recall_summary is {n} chars — the limit is {RECALL_TARGET}: \"{'s' * n}\""


#: (name, payload, today's exact error). The rows with two faults fix the ORDER of the checks: claim, basis, the
#: summary's length, the confidence. None of them looks at the store.
CJ_REFUSALS = [
    ("claim_absent", lambda i: {k: v for k, v in cj_full(i).items() if k != "claim"}, lambda i: _CLAIM_REQUIRED),
    ("claim_blank", lambda i: {**cj_full(i), "claim": " \n "}, lambda i: _CLAIM_REQUIRED),
    ("claim_null", lambda i: {**cj_full(i), "claim": None}, lambda i: _CLAIM_REQUIRED),
    ("basis_absent", lambda i: {k: v for k, v in cj_full(i).items() if k != "basis"}, lambda i: _BASIS_REQUIRED),
    ("basis_blank", lambda i: {**cj_full(i), "basis": "   "}, lambda i: _BASIS_REQUIRED),
    ("summary_too_long", lambda i: {**cj_full(i), "recall_summary": "s" * 280}, lambda i: _too_long(280)),
    ("confidence_word", lambda i: {**cj_full(i), "initial_confidence": f"{PLANT}-high"},
     lambda i: CONFIDENCE_ERROR),
    ("confidence_null", lambda i: {**cj_full(i), "initial_confidence": None}, lambda i: CONFIDENCE_ERROR),
    ("confidence_list", lambda i: {**cj_full(i), "initial_confidence": [0.3]}, lambda i: CONFIDENCE_ERROR),
    ("order_claim_before_basis", lambda i: {**cj_full(i), "claim": "", "basis": ""}, lambda i: _CLAIM_REQUIRED),
    ("order_basis_before_summary", lambda i: {**cj_full(i), "basis": "", "recall_summary": "s" * 280},
     lambda i: _BASIS_REQUIRED),
    ("order_summary_before_confidence",
     lambda i: {**cj_full(i), "recall_summary": "s" * 280, "initial_confidence": "x"}, lambda i: _too_long(280)),
]


def cj_refused(i) -> dict:
    """One refusal of a call the server can embed for: the claim is good, the confidence is not."""
    return {**cj_full(i), "initial_confidence": f"{PLANT}-high"}


def cj_block(env, payload: dict, **changes) -> dict:
    """The params block of a good vector for `payload`, as the server computes it."""
    text = cj_text(payload) if isinstance(payload.get("claim"), str) else ""
    return {BLOCK_VECTOR: fake_vector(text), BLOCK_SHA: sha(text), BLOCK_EPOCH: env.epoch(), **changes}


def cj_send(env, owner, payload: dict, rid: str, block: "dict | None" = None) -> dict:
    """One `engram_add_conjecture` request on the owner's socket, as the server would send it."""
    block = cj_block(env, payload) if block is None else block
    return wire(owner, CONJECTURE, params(json.dumps(payload), block, rid), rid)


def conjectures(home) -> list:
    return query(home, "SELECT id, claim, embedding FROM nodes WHERE type = 'conjecture' ORDER BY id")


def cj_edges(i) -> list:
    """What `edges_from` gives for a `cj_full` conjecture: two `about` edges, the unknown id and the repeat
    dropped."""
    return sorted([(i["o0"], "about"), (i["o1"], "about")])


def cj_utility(env) -> dict:
    """The utility of the nodes `cj_full` cites (`o0` twice, `o1` once) and of one it does not."""
    return {key: utility(env.home, env.ids[key]) for key in ("o0", "o1", "o2")}


def block_reward(home, node_id) -> None:
    """The reward's own UPDATE fails, on either path: a trigger on the cited node's utility."""
    execute(home, f"CREATE TRIGGER cell_block_reward BEFORE UPDATE OF utility_score ON nodes "
                  f"WHEN OLD.id = '{node_id}' BEGIN SELECT RAISE(ABORT, '{PLANT}-reward'); END")


# --- the fourth tool: `engram_contradict` ---------------------------------------------------------------------
# Additions only: nothing above this line changes meaning. It differs from the three tools above: the claim joins two
# of the call's texts, both named nodes are read, checked and rewarded, the reply carries their claims, and the body
# emits a tool event.

CONTRADICT = "engram_contradict"  # owner method name = tool name
CT_ID = "contradiction_id"
NOT_CURRENT_NO_SUCCESSOR = ("It has no current successor (retracted, or the supersede chain ends non-current) — filing "
                            "a contradiction against a retracted node has no epistemic effect.")
_CT_A_REQUIRED = "node_id_a is required and cannot be empty."
_CT_B_REQUIRED = "node_id_b is required and cannot be empty."


def ct_text(payload: dict) -> str:
    """The claim today's body stores, written here by hand and not taken from the product: the description, and the
    root cause joined on when it is truthy. Nothing is stripped; a root cause that is no string is formatted in."""
    text = payload["description"]
    if payload.get("root_cause"):
        text += f"\n\nRoot cause analysis: {payload['root_cause']}"
    return text


def ct_plain(i) -> dict:
    return {"node_id_a": i["o0"], "node_id_b": i["o1"], "description": f"{PLANT}-desc the two counts differ"}


def ct_full(i) -> dict:
    """Both texts, padded: the body strips neither."""
    return {"node_id_a": i["o0"], "node_id_b": i["o1"], "description": f"  {PLANT}-desc the two counts differ  ",
            "root_cause": f"  {PLANT}-cause they count different runs\n  "}


def ct_other(i) -> dict:
    return {**ct_full(i), "description": f"{PLANT}-desc another conflict"}


#: `root_cause` in each of the shapes the body tells apart, and a claim-bearing side that is no observation.
CT_PAYLOADS = [
    ("plain", ct_plain),
    ("full", ct_full),
    ("empty_root_cause", lambda i: {**ct_plain(i), "root_cause": ""}),
    ("null_root_cause", lambda i: {**ct_plain(i), "root_cause": None}),
    ("blank_root_cause", lambda i: {**ct_plain(i), "root_cause": "  "}),
    ("reversed_sides", lambda i: {**ct_full(i), "node_id_a": i["o1"], "node_id_b": i["o0"]}),
    ("derivation_side", lambda i: {**ct_full(i), "node_id_a": i["derivation"]}),
]


def _ct_missing(node_id: str) -> str:
    return f"Node '{node_id}' not found."


def _ct_wrong_type(node_id: str, node_type: str) -> str:
    return ("Protocol violation: contradictions can only link claim-bearing nodes (observations, derivations, "
            f"theories, axioms, conjectures). Node '{node_id}' is type '{node_type}'. Extract observations from "
            "evidence sources first, then flag contradictions between those observations.")


def _ct_not_current(node_id: str, hint: str = NOT_CURRENT_NO_SUCCESSOR) -> str:
    return f"Node '{node_id}' is not current (superseded or retracted). {hint}"


def _ct_successor(node_id: str) -> str:
    return f"Its current successor is '{node_id}' — contradict that node instead."


#: the refusal of one node named twice (issue 5513, fixed in the shared body by its own change): the wording is that
#: change's, so only this phrase is asserted.
TWO_NODES = "two different nodes"


def ct_is_refusal(reply: str, error: str) -> bool:
    """`reply` (the tool's reply string) is exactly a refusal saying `error`. For `TWO_NODES` the phrase is enough."""
    said = json.loads(reply)
    if error != TWO_NODES:
        return reply == json.dumps({"error": error})
    return set(said) == {"error"} and TWO_NODES in said["error"].lower()


def mark_superseded(home, old: str, new: str) -> None:
    execute(home, "UPDATE nodes SET is_current = 0, superseded_by = ? WHERE id = ?", (new, old))


def _no_prepare(home, i) -> None:
    return None


#: (name, payload, the error, prepare(home, ids)). The error is today's exact text, except `TWO_NODES`. `o4` is not
#: current in every arm. The `order_` rows carry two faults and fix the ORDER of the checks: the three required
#: fields, the two ids differ, both nodes exist (a then b), both are claim-bearing (a then b), both are current (a
#: then b).
CT_REFUSALS = [
    ("a_absent", lambda i: {k: v for k, v in ct_full(i).items() if k != "node_id_a"}, lambda i: _CT_A_REQUIRED),
    ("a_empty", lambda i: {**ct_full(i), "node_id_a": ""}, lambda i: _CT_A_REQUIRED),
    ("a_blank", lambda i: {**ct_full(i), "node_id_a": "   "}, lambda i: _CT_A_REQUIRED),
    ("a_null", lambda i: {**ct_full(i), "node_id_a": None}, lambda i: _CT_A_REQUIRED),
    ("a_zero", lambda i: {**ct_full(i), "node_id_a": 0}, lambda i: _CT_A_REQUIRED),
    ("b_empty", lambda i: {**ct_full(i), "node_id_b": ""}, lambda i: _CT_B_REQUIRED),
    ("b_blank", lambda i: {**ct_full(i), "node_id_b": " \n "}, lambda i: _CT_B_REQUIRED),
    ("description_absent", lambda i: {k: v for k, v in ct_full(i).items() if k != "description"},
     lambda i: _D_REQUIRED),
    ("description_blank", lambda i: {**ct_full(i), "description": "   "}, lambda i: _D_REQUIRED),
    ("a_missing", lambda i: {**ct_full(i), "node_id_a": "no-such-a"}, lambda i: _ct_missing("no-such-a")),
    ("b_missing", lambda i: {**ct_full(i), "node_id_b": "no-such-b"}, lambda i: _ct_missing("no-such-b")),
    ("a_padded", lambda i: {**ct_full(i), "node_id_a": f" {i['o0']} "}, lambda i: _ct_missing(f" {i['o0']} ")),
    ("a_wrong_type", lambda i: {**ct_full(i), "node_id_a": i["person"]},
     lambda i: _ct_wrong_type(i["person"], "person")),
    ("b_wrong_type", lambda i: {**ct_full(i), "node_id_b": i["goal"]}, lambda i: _ct_wrong_type(i["goal"], "goal")),
    ("a_retracted", lambda i: {**ct_full(i), "node_id_a": i["o4"]}, lambda i: _ct_not_current(i["o4"])),
    ("b_retracted", lambda i: {**ct_full(i), "node_id_b": i["o4"]}, lambda i: _ct_not_current(i["o4"])),
    ("a_superseded", lambda i: {**ct_full(i), "node_id_a": i["o2"]},
     lambda i: _ct_not_current(i["o2"], _ct_successor(i["o3"])), lambda home, i: mark_superseded(home, i["o2"], i["o3"])),
    ("b_superseded", lambda i: {**ct_full(i), "node_id_b": i["o2"]},
     lambda i: _ct_not_current(i["o2"], _ct_successor(i["o3"])), lambda home, i: mark_superseded(home, i["o2"], i["o3"])),
    ("chain_ends_not_current", lambda i: {**ct_full(i), "node_id_a": i["o2"]}, lambda i: _ct_not_current(i["o2"]),
     lambda home, i: mark_superseded(home, i["o2"], i["o4"])),
    ("same_node_twice", lambda i: {**ct_full(i), "node_id_b": i["o0"]}, lambda i: TWO_NODES),
    ("same_retracted_node_twice", lambda i: {**ct_full(i), "node_id_a": i["o4"], "node_id_b": i["o4"]},
     lambda i: TWO_NODES),
    ("same_wrong_type_node_twice", lambda i: {**ct_full(i), "node_id_a": i["person"], "node_id_b": i["person"]},
     lambda i: TWO_NODES),
    ("order_a_before_b_required", lambda i: {**ct_full(i), "node_id_a": "", "node_id_b": ""},
     lambda i: _CT_A_REQUIRED),
    ("order_b_before_description", lambda i: {**ct_full(i), "node_id_b": "", "description": ""},
     lambda i: _CT_B_REQUIRED),
    ("order_description_before_lookup", lambda i: {**ct_full(i), "node_id_a": "no-such-a", "description": " "},
     lambda i: _D_REQUIRED),
    ("order_description_before_same_node", lambda i: {**ct_full(i), "node_id_b": i["o0"], "description": ""},
     lambda i: _D_REQUIRED),
    ("order_same_node_before_lookup", lambda i: {**ct_full(i), "node_id_a": "no-such-a", "node_id_b": "no-such-a"},
     lambda i: TWO_NODES),
    ("order_both_missing", lambda i: {**ct_full(i), "node_id_a": "no-such-a", "node_id_b": "no-such-b"},
     lambda i: _ct_missing("no-such-a")),
    ("order_existence_before_type", lambda i: {**ct_full(i), "node_id_a": i["person"], "node_id_b": "no-such-b"},
     lambda i: _ct_missing("no-such-b")),
    ("order_type_a_before_b", lambda i: {**ct_full(i), "node_id_a": i["person"], "node_id_b": i["goal"]},
     lambda i: _ct_wrong_type(i["person"], "person")),
    ("order_type_before_current", lambda i: {**ct_full(i), "node_id_a": i["o4"], "node_id_b": i["person"]},
     lambda i: _ct_wrong_type(i["person"], "person")),
    ("order_current_a_before_b", lambda i: {**ct_full(i), "node_id_a": i["o4"], "node_id_b": i["o2"]},
     lambda i: _ct_not_current(i["o4"]), lambda home, i: mark_superseded(home, i["o2"], i["o3"])),
]
CT_REFUSALS = [row if len(row) == 4 else (*row, _no_prepare) for row in CT_REFUSALS]

#: the refusals decided from the params alone: the server can know them without opening the store.
CT_PARAM_ONLY_REFUSALS = ("a_absent", "a_empty", "a_blank", "a_null", "a_zero", "b_empty", "b_blank",
                          "description_absent", "description_blank", "same_node_twice",
                          "order_description_before_same_node", "order_same_node_before_lookup")
#: the rows refused for naming one node twice. The server may refuse them itself or let the owner run the body.
CT_SAME_NODE = ("same_node_twice", "same_retracted_node_twice", "same_wrong_type_node_twice",
                "order_same_node_before_lookup")


def ct_refused(i) -> dict:
    """One refusal that needs the store."""
    return {**ct_full(i), "node_id_b": "no-such-b"}


def ct_block(env, payload: dict, **changes) -> dict:
    """The params block of a good vector for `payload`, as the server computes it."""
    text = ct_text(payload) if isinstance(payload.get("description"), str) else ""
    return {BLOCK_VECTOR: fake_vector(text), BLOCK_SHA: sha(text), BLOCK_EPOCH: env.epoch(), **changes}


def ct_send(env, owner, payload: dict, rid: str, block: "dict | None" = None) -> dict:
    """One `engram_contradict` request on the owner's socket, as the server would send it."""
    block = ct_block(env, payload) if block is None else block
    return wire(owner, CONTRADICT, params(json.dumps(payload), block, rid), rid)


def contradictions(home) -> list:
    return query(home, "SELECT id, claim, embedding FROM nodes WHERE type = 'contradiction' ORDER BY id")


def claim_of(home, node_id) -> str:
    return query(home, "SELECT claim FROM nodes WHERE id = ?", (node_id,))[0][0]


def ct_edges(a: str, b: str) -> list:
    """What `edges_from` gives for a new contradiction between `a` and `b`."""
    return sorted([(a, "contradicts"), (b, "contradicts")])


def ct_utility(env) -> dict:
    """The utility of the two sides `ct_full` names and of one node it does not."""
    return {key: utility(env.home, env.ids[key]) for key in ("o0", "o1", "o2")}


# --- the fifth tool: `engram_derive` ---------------------------------------------------------------------------
# Additions only: nothing above this line changes meaning. It differs from the four tools above: the body can refuse
# a call as BLOCKED, which starts an unblock run; the reply has three fields read back from the store; and the body
# emits a tool event on the blocked path as well as on the created one.

DERIVE = "engram_derive"  # owner method name = tool name
DV_ID = "derivation_id"
UNBLOCK_SESSION = "cell-server-session"
STAMP = "2026-01-01T00:00:00+00:00"
ARCH = "cell-arch-sentinel"  # lower case: the warning lowercases the stored value


#: The owner read that gives the pending count of an active unblock run (ruled on #5473: a run's targets in, the
#: count out). The names were chosen with the cells: the op, its one parameter and its one result key.
PENDING_COUNT_READ = "cascade_unblock_pending_count"
PENDING_COUNT_PARAM = "targets"
PENDING_COUNT_KEY = "remaining_pending"


def dv_text(payload: dict) -> str:
    """The text today's row is embedded from: the claim as typed, the stored summary, the stored keywords. The same
    rule as `cj_text`. The logical chain and the warrant are not part of it."""
    return cj_text(payload)


def dv_plain(i) -> dict:
    return {"claim": f"{PLANT}-claim both premises hold", "supporting_ids": f"{i['o0']},{i['o1']}",
            "logical_chain": f"{PLANT}-chain both were read", "reasoning_type": "deductive_modus_ponens"}


def dv_full(i) -> dict:
    """Every field, with what the body normalises. The context ids hold one good id twice and one unknown id, and
    their passed order (o3 before o2) is not the id order."""
    return {"claim": f"  {PLANT}-claim both premises hold  ",
            "supporting_ids": f" {i['o1']} , {i['o0']}, ",
            "logical_chain": f"  {PLANT}-chain " + "long reasoning " * 30,
            "reasoning_type": "abductive_best_explanation",
            "context_ids": f" {i['o3']} , {PLANT}-no-such-node ,{i['o2']}, {i['o3']}",
            "warrant": f"  {PLANT}-warrant what is read is known  ",
            "use_stale": True,
            "recall_summary": f"  {PLANT}-summary premises hold  ",
            "recall_keywords": [f" {PLANT}-kw1 ", f"{PLANT}-kw2", f"{PLANT}-kw1", "  ", 7, "kw-é3"]}


def dv_other(i) -> dict:
    return {**dv_full(i), "claim": f"{PLANT}-claim another one"}


def _without(payload: dict, *keys) -> dict:
    return {k: v for k, v in payload.items() if k not in keys}


DV_PAYLOADS = [
    ("plain", dv_plain),
    ("full", dv_full),
    ("default_type", lambda i: _without(dv_plain(i), "reasoning_type")),
    ("legacy_mode", lambda i: {**_without(dv_plain(i), "reasoning_type"), "derivation_mode": "corroboration"}),
    ("one_premise", lambda i: {**dv_plain(i), "supporting_ids": i["o0"],
                               "reasoning_type": "inductive_generalization"}),
    ("list_ids", lambda i: {**dv_plain(i), "supporting_ids": [i["o1"], i["o0"]], "context_ids": [i["o2"]]}),
    ("overrun", lambda i: {**dv_plain(i), "recall_summary": "s" * 200}),
    ("context_is_premise", lambda i: {**dv_plain(i), "context_ids": i["o0"]}),
    ("empty_chain", lambda i: {**dv_plain(i), "logical_chain": ""}),  # stays accepted beside the #5520 refusals
]


# --- the states that block a derivation -------------------------------------------------------------------------


def mark(home, node_id: str, root: str, root_op: str) -> None:
    """A pending cascade marker on `node_id`: `retract` blocks it as tainted, `supersede` as stale."""
    execute(home, "INSERT INTO cascade_markers (node_id, cascade_event, root_node, root_op, status, created_at) "
                  "VALUES (?, ?, ?, ?, 'pending', ?)", (node_id, f"cell:{root}", root, root_op, STAMP))


def retract_row(home, node_id: str) -> None:
    execute(home, "UPDATE nodes SET status = 'retracted', is_current = 0, metadata = ? WHERE id = ?",
            (json.dumps({"retraction_reason": f"{PLANT}-reason it was wrong"}), node_id))


def open_contradiction(home, node_id: str, ct_id: str = "ct_cell") -> None:
    execute(home, "INSERT INTO nodes (id, type, claim, created_at, status) "
                  "VALUES (?, 'contradiction', 'cell dispute', ?, 'active')", (ct_id, STAMP))
    execute(home, "INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, 'contradicts', ?)",
            (ct_id, node_id, STAMP))


def _tainted_marker(home, i):
    retract_row(home, i["o7"])
    mark(home, i["o0"], i["o7"], "retract")


def _stale_marker(home, i):
    mark_superseded(home, i["o6"], i["o5"])
    mark(home, i["o1"], i["o6"], "supersede")


def _mixed(home, i):
    """Of five cited premises two are targets: `o0` (tainted) and `o1` (stale). `o2` is retracted and `o3` is
    superseded, each with a marker too; `o5` is clean."""
    retract_row(home, i["o7"])
    mark(home, i["o0"], i["o7"], "retract")
    mark_superseded(home, i["o6"], i["o5"])
    mark(home, i["o1"], i["o6"], "supersede")
    mark(home, i["o2"], i["o7"], "retract")
    retract_row(home, i["o2"])
    mark(home, i["o3"], i["o6"], "supersede")
    mark_superseded(home, i["o3"], i["o5"])


def _cites(*keys):
    return lambda i: {**dv_plain(i), "supporting_ids": ",".join(i[k] for k in keys)}


#: (name, payload, status of the refusal, prepare(home, ids), the keys of the unblock targets).
DV_BLOCKED = [
    ("tainted_marker", _cites("o0", "o2"), "blocked_tainted", _tainted_marker, ("o0",)),
    ("stale_marker", _cites("o1", "o2"), "blocked_stale", _stale_marker, ("o1",)),
    ("mixed", _cites("o0", "o1", "o2", "o3", "o5"), "blocked_tainted", _mixed, ("o0", "o1")),
    ("retracted_premise", _cites("o0", "o2"), "blocked_tainted", lambda h, i: retract_row(h, i["o0"]), ()),
    ("superseded_premise", _cites("o0", "o2"), "blocked_stale",
     lambda h, i: mark_superseded(h, i["o0"], i["o1"]), ()),
    ("contradicted", _cites("o0", "o2"), "blocked_contradicted", lambda h, i: open_contradiction(h, i["o0"]), ()),
    ("tainted_use_stale", lambda i: {**_cites("o1", "o2")(i), "use_stale": True}, "blocked_stale", _stale_marker,
     ("o1",)),
]


# --- the other refusals ----------------------------------------------------------------------------------------


def _bad_bool(field):
    return lambda i: {**dv_plain(i), field: "false"}


#: (name, payload, a phrase of today's error). The `order_` rows carry two faults and fix the ORDER of the checks:
#: use_stale, use_contested, warrant, the summary, the reasoning type, the ids, existence, then the type.
DV_REFUSALS = [
    ("use_stale_string", _bad_bool("use_stale"), "use_stale must be a JSON boolean"),
    ("use_contested_string", _bad_bool("use_contested"), "use_contested must be a JSON boolean"),
    ("warrant_number", lambda i: {**dv_plain(i), "warrant": 5}, "warrant must be a string"),
    ("summary_too_long", lambda i: {**dv_plain(i), "recall_summary": "s" * 280}, "recall_summary is 280 chars"),
    ("bad_reasoning_type", lambda i: {**dv_plain(i), "reasoning_type": f"{PLANT}-type"}, "Invalid reasoning_type"),
    ("no_ids", lambda i: _without(dv_plain(i), "supporting_ids"), "At least one supporting node ID"),
    ("blank_ids", lambda i: {**dv_plain(i), "supporting_ids": " , ,"}, "At least one supporting node ID"),
    ("missing", lambda i: {**dv_plain(i), "supporting_ids": f"{i['o0']},no-such-a"}, "not found: no-such-a"),
    ("wrong_type", lambda i: {**dv_plain(i), "supporting_ids": f"{i['o0']},{i['person']}"},
     "can only cite claim-bearing nodes"),
    ("order_stale_before_contested", lambda i: {**_bad_bool("use_stale")(i), "use_contested": "x"},
     "use_stale must be"),
    ("order_contested_before_warrant", lambda i: {**_bad_bool("use_contested")(i), "warrant": 5},
     "use_contested must be"),
    ("order_warrant_before_summary", lambda i: {**dv_plain(i), "warrant": 5, "recall_summary": "s" * 280},
     "warrant must be a string"),
    ("order_summary_before_type", lambda i: {**dv_plain(i), "recall_summary": "s" * 280, "reasoning_type": "x"},
     "recall_summary is 280 chars"),
    ("order_type_before_ids", lambda i: {**dv_plain(i), "reasoning_type": "x", "supporting_ids": ""},
     "Invalid reasoning_type"),
    ("order_missing_before_type", lambda i: {**dv_plain(i), "supporting_ids": f"{i['person']},no-such-a"},
     "not found: no-such-a"),
    # #5520: the body refuses these before it opens the store.
    ("number_chain", lambda i: {**dv_plain(i), "logical_chain": 5}, "logical_chain must be a string, got int"),
    ("null_chain", lambda i: {**dv_plain(i), "logical_chain": None}, "logical_chain must be a string, got NoneType"),
    ("chain_list", lambda i: {**dv_plain(i), "logical_chain": ["x"]}, "logical_chain must be a string, got list"),
    ("empty_claim", lambda i: {**dv_plain(i), "claim": ""}, "claim is required and cannot be empty."),
    ("claim_list", lambda i: {**dv_plain(i), "claim": ["x"]}, "claim is required and cannot be empty."),
    ("same_premise_twice", lambda i: {**dv_plain(i), "supporting_ids": f"{i['o0']},{i['o0']}"},
     "supporting_ids names the same node more than once"),
]
#: the refusals decided from the params alone: the server can know them without opening the store.
DV_PARAM_ONLY_REFUSALS = tuple(name for name, _p, _e in DV_REFUSALS
                               if name not in ("missing", "wrong_type", "order_missing_before_type"))


def dv_refused(i) -> dict:
    """One refusal that needs the store."""
    return {**dv_full(i), "supporting_ids": f"{i['o0']},no-such-b"}


def dv_block(env, payload: dict, **changes) -> dict:
    """The params block of a good vector for `payload`, as the server computes it."""
    text = dv_text(payload) if isinstance(payload.get("claim"), str) else ""
    return {BLOCK_VECTOR: fake_vector(text), BLOCK_SHA: sha(text), BLOCK_EPOCH: env.epoch(), **changes}


def dv_send(env, owner, payload: dict, rid: str, block: "dict | None" = None) -> dict:
    """One `engram_derive` request on the owner's socket, as the server would send it."""
    block = dv_block(env, payload) if block is None else block
    return wire(owner, DERIVE, params(json.dumps(payload), block, rid), rid)


def derivations(env) -> list:
    """The derivations the call under test made: the template's own one is left out."""
    return query(env.home, "SELECT id, claim, embedding FROM nodes WHERE type = 'derivation' AND id != ? "
                           "ORDER BY id", (env.ids["derivation"],))


def dv_edges(env, payload: dict) -> list:
    """What `edges_from` gives for the new derivation of a good payload of `DV_PAYLOADS`."""
    def split(value):
        value = ",".join(value) if isinstance(value, list) else (value or "")
        return [s.strip() for s in value.split(",") if s.strip()]

    context = {c for c in split(payload.get("context_ids"))
               if query(env.home, "SELECT 1 FROM nodes WHERE id = ?", (c,))}
    return sorted([(s, "derives_from") for s in split(payload["supporting_ids"])]
                  + [(c, "about") for c in context])


def dv_utility(env) -> dict:
    """The utility of the two premises of `dv_plain` / `dv_full` and of two nodes that are only context."""
    return {key: utility(env.home, env.ids[key]) for key in ("o0", "o1", "o2", "o3")}


# --- step 1: `engram_add_axiom`, `engram_add_definition`, `engram_add_goal` -----------------------------------
# Additions only: nothing above this line changes meaning. One record per tool, with everything written by hand:
# the payloads, today's refusals, the text each vector is made from, today's reply and today's row.

AXIOM, DEFINITION, GOAL = "engram_add_axiom", "engram_add_definition", "engram_add_goal"
BASIC_TOOLS = (AXIOM, DEFINITION, GOAL)

ID_KEYS = {AXIOM: "axiom_id", DEFINITION: "definition_id", GOAL: "goal_id"}
ID_PREFIXES = {AXIOM: "ax_", DEFINITION: "df_", GOAL: "gl_"}
NODE_TYPES = {AXIOM: "axiom", DEFINITION: "definition", GOAL: "goal"}
#: The payload field a create's reply tells the agent to search with.
SEARCH_FIELDS = {AXIOM: "claim", DEFINITION: "term", GOAL: "claim"}
#: The payload fields today's reply echoes, in its order.
ECHOED = {AXIOM: ("claim",), DEFINITION: ("term", "definition"), GOAL: ("claim", "motivation")}


def _messy_context(i) -> str:
    """Stripped, kept in order with a repeat; one id names no node."""
    return f" {i['o0']} , {PLANT}-no-such-node ,{i['o1']}, {i['o0']}"


def ax_plain(i) -> dict:
    return {"claim": f"{PLANT}-claim measure before claiming", "basis": f"{PLANT}-basis adopted as a floor"}


def ax_full(i) -> dict:
    return {"claim": f"  {PLANT}-claim measure before claiming  ", "basis": f"  {PLANT}-basis adopted\n ",
            "context_ids": _messy_context(i)}


def df_plain(i) -> dict:
    return {"term": f"{PLANT}-term", "definition": f"{PLANT}-definition one execution of the harness"}


def df_full(i) -> dict:
    return {"term": f"  {PLANT}-term ", "definition": f" {PLANT}-definition one execution\n",
            "context_ids": _messy_context(i), "recall_summary": f"  {PLANT}-summary a run  ",
            "recall_keywords": [f" {PLANT}-kw1 ", f"{PLANT}-kw2", f"{PLANT}-kw1", "  ", 7, "kw-é3", "kw4", "kw5",
                                "kw6", "kw7-past-the-cap"]}


def gl_plain(i) -> dict:
    return {"claim": f"{PLANT}-claim know what is not known", "motivation": f"{PLANT}-motivation calibration"}


def gl_full(i) -> dict:
    return {"claim": f"  {PLANT}-claim know what is not known  ", "motivation": f" {PLANT}-motivation calibration\n",
            "context_ids": _messy_context(i)}


def _list_context(base):
    return lambda i: {**base(i), "context_ids": [i["o1"], i["o0"]]}


BASIC_PLAIN = {AXIOM: ax_plain, DEFINITION: df_plain, GOAL: gl_plain}
BASIC_FULL = {AXIOM: ax_full, DEFINITION: df_full, GOAL: gl_full}

#: (tool, name, payload)
BASIC_PAYLOADS = [(tool, name, payload) for tool in BASIC_TOOLS for name, payload in (
    ("plain", BASIC_PLAIN[tool]), ("full", BASIC_FULL[tool]), ("list_context", _list_context(BASIC_PLAIN[tool])))
] + [(DEFINITION, "overrun", lambda i: {**df_plain(i), "recall_summary": "s" * 200}),
     (DEFINITION, "padded_to_look_long",
      lambda i: {**df_plain(i), "recall_summary": " " * 100 + "s" * 100 + " " * 100}),
     (DEFINITION, "padded_overrun",
      lambda i: {**df_plain(i), "recall_summary": " " * 9 + "s" * 150 + " " * 9}),
     (DEFINITION, "keywords_only", lambda i: {**df_plain(i), "recall_keywords": ["kw-a", "kw-b"]})]


def _required(field: str) -> str:
    return f"{field} is required and cannot be empty."


def _refusals(tool, first: str, second: str) -> list:
    full = BASIC_FULL[tool]
    return [(tool, name, payload, lambda i, e=error: e) for name, payload, error in (
        (f"{first}_absent", lambda i: {k: v for k, v in full(i).items() if k != first}, _required(first)),
        (f"{first}_blank", lambda i: {**full(i), first: " \n "}, _required(first)),
        (f"{first}_null", lambda i: {**full(i), first: None}, _required(first)),
        (f"{second}_absent", lambda i: {k: v for k, v in full(i).items() if k != second}, _required(second)),
        (f"{second}_blank", lambda i: {**full(i), second: "   "}, _required(second)),
        (f"order_{first}_before_{second}", lambda i: {**full(i), first: "", second: ""}, _required(first)),
    )]


_DF_TOO_LONG = f"recall_summary is 280 chars — the limit is {RECALL_TARGET}: \"{'s' * 280}\""

#: (tool, name, payload, today's exact error). None of them looks at the store.
BASIC_REFUSALS = (_refusals(AXIOM, "claim", "basis") + _refusals(DEFINITION, "term", "definition")
                  + _refusals(GOAL, "claim", "motivation") + [
    (DEFINITION, "summary_too_long", lambda i: {**df_full(i), "recall_summary": "s" * 280}, lambda i: _DF_TOO_LONG),
    (DEFINITION, "order_definition_before_summary",
     lambda i: {**df_full(i), "definition": "", "recall_summary": "s" * 280},
     lambda i: _required("definition"))])


def basic_context(payload: dict) -> list:
    """The cited ids as today's body reads them."""
    given = payload.get("context_ids", "")
    if isinstance(given, list):
        given = ",".join(str(x) for x in given)
    return [s.strip() for s in (given or "").split(",") if s.strip()]


def basic_text(tool: str, payload: dict) -> str:
    """The text today's row is embedded from, written here by hand: an axiom's or goal's claim as typed; a
    definition's `term: definition`, then its stored summary and keywords."""
    if tool != DEFINITION:
        return payload["claim"]
    text = f"{payload['term']}: {payload['definition']}"
    if cj_summary(payload):
        text += "\n" + cj_summary(payload)
    if cj_keywords(payload):
        text += " " + " ".join(cj_keywords(payload))
    return text


def basic_reply(tool: str, payload: dict, node_id: str) -> dict:
    """Today's success reply, key for key in its order."""
    reply = {"status": "created", ID_KEYS[tool]: node_id, **{k: payload[k] for k in ECHOED[tool]}}
    if tool == AXIOM:
        reply["confidence"] = 1.0
    reply["context_nodes"] = basic_context(payload)
    if tool == DEFINITION and len(cj_summary(payload)) > RECALL_TARGET:
        reply[CJ_OVERRUN] = (f"recall_summary {len(cj_summary(payload))} chars > {RECALL_TARGET} target "
                             "(soft-accepted, flagged needs_tightening)")
    return reply


BASIC_ROW_SQL = ("SELECT type, claim, logical_chain, status, confidence, metadata, recall_summary, recall_keywords, "
                 "needs_tightening, summary_missing, importance_base FROM nodes WHERE id = ?")


def basic_row(tool: str, payload: dict) -> tuple:
    """Today's stored row, in the column order of `BASIC_ROW_SQL`. Every one is anchored at importance 2.0."""
    if tool == AXIOM:
        return ("axiom", payload["claim"], payload["basis"], "active", 1.0, "{}", None, None, None, None, 2.0)
    if tool == GOAL:
        return ("goal", payload["claim"], payload["motivation"], "open", None,
                json.dumps({"motivation": payload["motivation"]}), None, None, None, None, 2.0)
    summary, keywords = cj_summary(payload), cj_keywords(payload)
    return ("definition", basic_text(tool, {"term": payload["term"], "definition": payload["definition"]}), None,
            "active", None, json.dumps({"term": payload["term"], "definition": payload["definition"]}),
            summary or None, json.dumps(keywords) if keywords else None, int(len(summary) > RECALL_TARGET),
            int(not summary), 2.0)


def basic_block(env, tool: str, payload: dict, **changes) -> dict:
    """The params block of a good vector for `payload`, as the server computes it."""
    try:
        text = basic_text(tool, payload)
    except KeyError:
        text = ""
    if not isinstance(text, str):
        text = ""
    return {BLOCK_VECTOR: fake_vector(text), BLOCK_SHA: sha(text), BLOCK_EPOCH: env.epoch(), **changes}


def basic_send(env, owner, tool: str, payload: dict, rid: str, block: "dict | None" = None) -> dict:
    """One request on the owner's socket, as the server would send it."""
    block = basic_block(env, tool, payload) if block is None else block
    return wire(owner, tool, params(json.dumps(payload), block, rid), rid)


def nodes_of(env, tool: str) -> list:
    """(id, claim, embedding) of the nodes of `tool`'s type the call added: the template's own are left out."""
    rows = query(env.home, "SELECT id, claim, embedding FROM nodes WHERE type = ? ORDER BY id", (NODE_TYPES[tool],))
    known = set(env.ids.values())
    return [r for r in rows if r[0] not in known]


def basic_edges(payload: dict, i: dict) -> list:
    """What `edges_from` gives: one `about` edge per cited node that exists."""
    return sorted((c, "about") for c in set(basic_context(payload)) if c in set(i.values()))


# --- step 2: `engram_add_trust_signal`, then `engram_add_person` ----------------------------------------------
# Additions only: nothing above this line changes meaning. One record per tool in the tables below, written by hand:
# the payloads, today's refusals, the text each vector is made from, today's reply and today's row. The cells of
# both tools are one body, parametrised over `STEP2_TOOLS`.

TRUST_SIGNAL = "engram_add_trust_signal"
STEP2_TOOLS: tuple = ()
S2_ID_KEYS: dict = {}
S2_ID_PREFIXES: dict = {}
S2_NODE_TYPES: dict = {}
S2_SEARCH_FIELDS: dict = {}  # the payload field a create's reply tells the agent to search with
S2_PLAIN: dict = {}
S2_FULL: dict = {}
S2_PAYLOADS: list = []  # (tool, name, payload)
S2_REFUSALS: list = []  # (tool, name, payload, today's exact reply as a function of the ids, embeds_nothing)
S2_BODIES: dict = {}  # the body each tool runs, as (module, function)
S2_TEXT: dict = {}  # payload -> the text today's row is embedded from
S2_WRONG_TEXTS: list = []  # (tool, name, the text a server with one wrong rule would have embedded)
S2_REPLY: dict = {}  # (payload, node id, ids) -> today's success reply, key for key in its order
S2_ROW_SQL: dict = {}
S2_ROW: dict = {}
S2_EDGES: dict = {}  # (payload, ids) -> what `edges_from` gives
S2_REWARDED: dict = {}  # (payload, ids) -> the ids among o0..o2 that the call rewards
S2_HISTORY: dict = {}  # (payload, ids) -> the `edit_history` rows of the new node: (action, node type, details)
S2_REPLY_CLASSES: dict = {}  # reply path -> class
S2_MARKED: dict = {}  # ids -> a payload with a different marker in every text field the caller can type


def _payload_without(base, key):
    return lambda i: {k: v for k, v in base(i).items() if k != key}


def _with(base, **changes):
    return lambda i: {**base(i), **changes}


def _error(text):
    return lambda i: {"error": text if isinstance(text, str) else text(i)}


def s2_block(env, tool: str, payload: dict, **changes) -> dict:
    """The params block of a good vector for `payload`, as the server computes it."""
    try:
        text = S2_TEXT[tool](payload)
    except (KeyError, AttributeError, TypeError):
        text = ""
    if not isinstance(text, str):
        text = ""
    return {BLOCK_VECTOR: fake_vector(text), BLOCK_SHA: sha(text), BLOCK_EPOCH: env.epoch(), **changes}


def s2_send(env, owner, tool: str, payload: dict, rid: str, block: "dict | None" = None) -> dict:
    """One request on the owner's socket, as the server would send it."""
    block = s2_block(env, tool, payload) if block is None else block
    return wire(owner, tool, params(json.dumps(payload), block, rid), rid)


def template_ids(env) -> set:
    return {r[0] for r in query(env.template, "SELECT id FROM nodes")}


def s2_nodes(env, tool: str) -> list:
    """(id, claim, embedding) of the nodes of `tool`'s type the call added: the template's own are left out."""
    rows = query(env.home, "SELECT id, claim, embedding FROM nodes WHERE type = ? ORDER BY id",
                 (S2_NODE_TYPES[tool],))
    known = template_ids(env)
    return [r for r in rows if r[0] not in known]


def history(home, node_id) -> list:
    rows = query(home, "SELECT action, node_type, details FROM edit_history WHERE node_id = ? ORDER BY id", (node_id,))
    return [(action, node_type, json.loads(details)) for action, node_type, details in rows]


# --- the trust signal -----------------------------------------------------------------------------------------


def ts_plain(i) -> dict:
    return {"subject_pn": i["person"], "source_obs_id": i["o0"], "kind": f"{PLANT}-alignment", "polarity": 0.5,
            "weight": 0.25, "claim": f"{PLANT}-claim a mild alignment signal"}


def ts_full(i) -> dict:
    """Padded texts (nothing is stripped), and the two numbers as text at the ends of their ranges."""
    return {"subject_pn": i["person"], "source_obs_id": i["o1"], "kind": f"  {PLANT}-friction ", "polarity": "-1",
            "weight": "1.0", "claim": f"  {PLANT}-claim a friction signal\n "}


_TS_FIELDS = ("subject_pn", "source_obs_id", "kind", "polarity", "weight", "claim")


def _ts_missing(*fields) -> str:
    return f"Missing required fields: {list(fields)}"


def _ts_range(name: str, value: str, low: str) -> str:
    return f"{name} {value} is out of range. Must be in [{low}, 1.0]."


STEP2_TOOLS += (TRUST_SIGNAL,)
S2_ID_KEYS[TRUST_SIGNAL] = "trust_signal_id"
S2_ID_PREFIXES[TRUST_SIGNAL] = "ts_"
S2_NODE_TYPES[TRUST_SIGNAL] = "trust_signal"
S2_SEARCH_FIELDS[TRUST_SIGNAL] = "claim"
S2_PLAIN[TRUST_SIGNAL] = ts_plain
S2_FULL[TRUST_SIGNAL] = ts_full
S2_BODIES[TRUST_SIGNAL] = ("engram_trust", "_add_trust_signal_impl")
S2_PAYLOADS += [(TRUST_SIGNAL, name, payload) for name, payload in (
    ("plain", ts_plain), ("full", ts_full),
    # A bool is accepted as 1.0 today and a number as text too: kept.
    ("bool_polarity", _with(ts_plain, polarity=True)),
    ("bool_weight", _with(ts_plain, weight=False)),
    ("text_polarity", _with(ts_plain, polarity="0.5")),
    ("text_weight", _with(ts_plain, weight=" 0.75 ")),
    ("blank_kind", _with(ts_plain, kind="  ")),
    ("number_claim", _with(ts_plain, claim=7)),
    ("bool_claim", _with(ts_plain, claim=True)),
    ("float_claim", _with(ts_plain, claim=2.5)),
    ("large_float_claim", _with(ts_plain, claim=1e20)),
    # More digits than a double keeps: the row holds the helper's text, not SQLite's own rounding.
    ("long_float_claim", _with(ts_plain, claim=540300.1930874635)))]
S2_REFUSALS += [(TRUST_SIGNAL, name, payload, _error(error), embeds_nothing) for name, payload, error, embeds_nothing in (
    [(f"{f}_absent", _payload_without(ts_full, f), _ts_missing(f), f == "claim") for f in _TS_FIELDS]
    + [("claim_empty", _with(ts_full, claim=""), _ts_missing("claim"), True),
       ("claim_null", _with(ts_full, claim=None), _ts_missing("claim"), True),
       # Refused since this step: a string of white space only, and a float that is not finite, count as missing.
       ("claim_blank", _with(ts_full, claim="   "), _ts_missing("claim"), True),
       ("claim_newlines", _with(ts_full, claim=" \n\t "), _ts_missing("claim"), True),
       ("claim_nan", _with(ts_full, claim=float("nan")), _ts_missing("claim"), True),
       ("claim_inf", _with(ts_full, claim=float("inf")), _ts_missing("claim"), True),
       ("claim_minus_inf", _with(ts_full, claim=float("-inf")), _ts_missing("claim"), True),
       # Missing today too.
       ("claim_zero", _with(ts_full, claim=0), _ts_missing("claim"), True),
       ("claim_false", _with(ts_full, claim=False), _ts_missing("claim"), True),
       ("claim_empty_list", _with(ts_full, claim=[]), _ts_missing("claim"), True),
       ("polarity_null", _with(ts_full, polarity=None), _ts_missing("polarity"), False),
       ("all_absent", lambda i: {}, _ts_missing(*_TS_FIELDS), True),
       ("polarity_word", _with(ts_full, polarity=f"{PLANT}-high"), "polarity must be a number.", False),
       ("weight_list", _with(ts_full, weight=[1]), "weight must be a number.", False),
       ("polarity_over", _with(ts_full, polarity=1.5), _ts_range("polarity", "1.5", "-1.0"), False),
       ("polarity_under", _with(ts_full, polarity=-2), _ts_range("polarity", "-2.0", "-1.0"), False),
       ("polarity_nan", _with(ts_full, polarity=float("nan")), _ts_range("polarity", "nan", "-1.0"), False),
       ("polarity_inf", _with(ts_full, polarity=float("inf")), _ts_range("polarity", "inf", "-1.0"), False),
       ("weight_over", _with(ts_full, weight=2), _ts_range("weight", "2.0", "0.0"), False),
       ("weight_under", _with(ts_full, weight=-0.1), _ts_range("weight", "-0.1", "0.0"), False),
       ("weight_nan_text", _with(ts_full, weight="nan"), _ts_range("weight", "nan", "0.0"), False),
       ("weight_minus_inf", _with(ts_full, weight=float("-inf")), _ts_range("weight", "-inf", "0.0"), False),
       ("subject_missing", _with(ts_full, subject_pn="no-such-pn"), "subject_pn 'no-such-pn' not found.", False),
       ("subject_not_person", lambda i: {**ts_full(i), "subject_pn": i["o0"]},
        lambda i: f"subject_pn '{i['o0']}' is type 'observation_factual', not 'person'.", False),
       ("source_missing", _with(ts_full, source_obs_id="no-such-ob"), "source_obs_id 'no-such-ob' not found.",
        False),
       ("source_not_observation", lambda i: {**ts_full(i), "source_obs_id": i["person"]},
        lambda i: (f"source_obs_id '{i['person']}' is type 'person', not an observation type. Must be "
                   "observation_factual or observation_predictive."), False),
       ("order_range_before_lookup", _with(ts_full, polarity=3, subject_pn="no-such-pn"),
        _ts_range("polarity", "3.0", "-1.0"), False),
       ("order_subject_before_source", _with(ts_full, subject_pn="no-such-pn", source_obs_id="no-such-ob"),
        "subject_pn 'no-such-pn' not found.", False)])]


#: The stored text of each float the payloads use.
_TS_FLOAT_TEXT = {2.5: "2.5", 1e20: "1.0e+20", 540300.1930874635: "540300.193087463"}


def _ts_text(payload: dict) -> str:
    """The claim as typed. A number is stored, and so embedded, as SQLite writes it: 7 as "7", True as "1"."""
    claim = payload["claim"]
    if isinstance(claim, str):
        return claim
    return _TS_FLOAT_TEXT[claim] if isinstance(claim, float) else str(int(claim))


S2_TEXT[TRUST_SIGNAL] = _ts_text
S2_WRONG_TEXTS += [
    (TRUST_SIGNAL, "claim_stripped", lambda p: p["claim"].strip()),
    (TRUST_SIGNAL, "kind_joined", lambda p: p["kind"] + ": " + p["claim"]),
]
S2_REPLY[TRUST_SIGNAL] = lambda payload, node_id, i: {"status": "created", "trust_signal_id": node_id}
S2_ROW_SQL[TRUST_SIGNAL] = ("SELECT type, claim, status, confidence, trust_signal_kind, trust_signal_polarity, "
                            "trust_signal_weight, importance_base FROM nodes WHERE id = ?")
S2_ROW[TRUST_SIGNAL] = lambda p: ("trust_signal", _ts_text(p), "active", None, p["kind"], float(p["polarity"]),
                                  float(p["weight"]), 0.0)
S2_EDGES[TRUST_SIGNAL] = lambda p, i: sorted([(p["subject_pn"], "about"), (p["source_obs_id"], "derives_from")])
S2_REWARDED[TRUST_SIGNAL] = lambda p, i: set()
S2_HISTORY[TRUST_SIGNAL] = lambda p, i: [
    ("created", "trust_signal", {"confidence": None}),
    ("created", "trust_signal", {"subject_pn": p["subject_pn"], "source_obs_id": p["source_obs_id"],
                                 "kind": p["kind"], "polarity": float(p["polarity"]), "weight": float(p["weight"])})]
S2_REPLY_CLASSES[TRUST_SIGNAL] = {"status": "scalar", "trust_signal_id": "scalar"}
S2_MARKED[TRUST_SIGNAL] = lambda i: {**ts_plain(i), "claim": "SENTINEL-claim", "kind": "SENTINEL-kind"}


# --- the person -----------------------------------------------------------------------------------------------

PERSON = "engram_add_person"
_PN_NAME = f"{PLANT}-name Nia"


def pn_plain(i) -> dict:
    return {"name": _PN_NAME}


def pn_full(i) -> dict:
    """Every field, padded: the body strips each text."""
    return {"name": f"  {_PN_NAME}  ", "relation": f"  {PLANT}-colleague ", "pronouns": f" {PLANT}-they ",
            "trust_tier": " known_external ", "aliases": [f" {PLANT}-al ", "", "  ", f"{PLANT}-bea", 7],
            "location_contact": f" {PLANT}-somewhere ", "birthday": " 1990-06-15 ",
            "lineage": f" {PLANT}-lineage ", "architecture": f" {PLANT}-architecture ",
            "first_session_date": " 2026-01-01 ", "context_ids": _messy_context(i), "is_self": False}


def person_relation(payload: dict) -> str:
    """`relation`, or the deprecated `role` when the relation is empty, stripped."""
    for key in ("relation", "role"):
        if (payload.get(key) or "").strip():
            return payload[key].strip()
    return ""


def person_aliases(payload: dict) -> list:
    given = payload.get("aliases")
    if isinstance(given, list):
        return [str(a).strip() for a in given if str(a).strip()]
    return [s.strip() for s in (given or "").split(",") if s.strip()]


def person_text(payload: dict) -> str:
    name, relation = payload["name"].strip(), person_relation(payload)
    return f"{name} — {relation}" if relation else name


ROLE_WARNING = "'role' is deprecated — use 'relation' instead. Value accepted and stored as 'relation'."


def _person_reply(payload: dict, node_id: str, i: dict) -> dict:
    reply = {"status": "created", "person_id": node_id, "name": payload["name"].strip(),
             "relation": person_relation(payload), "aliases": person_aliases(payload),
             "context_nodes": basic_context(payload)}
    if payload.get("role") and not payload.get("relation"):
        reply["deprecation_warning"] = ROLE_WARNING
    return reply


def _person_row(payload: dict) -> tuple:
    meta = {"name": payload["name"].strip(), "aliases": person_aliases(payload), "special_moments": [],
            "field_traces": {}}
    if person_relation(payload):
        meta["relation"] = person_relation(payload)
    for key in ("pronouns", "trust_tier", "location_contact", "birthday", "lineage", "architecture",
                "first_session_date"):
        if (payload.get(key) or "").strip():
            meta[key] = payload[key].strip()
    if payload.get("is_self"):
        meta["is_self"] = True
    tier = (payload.get("trust_tier") or "").strip() or "unknown"
    return ("person", person_text(payload), "active", None, json.dumps(meta), tier, 2.0)


_NAME_REQUIRED = "name is required and cannot be empty."
_TIERS = "self, primary_user, user_family, our_side, known_external, unknown, suspect"
TIER_NOT_A_STRING = "trust_tier must be a string."
IS_SELF_NOT_A_BOOL = "is_self must be a JSON boolean (true/false), not a string or other type."


def tier_refusal(tier: str) -> str:
    """Today's text for a tier at or above the threshold."""
    remedy = ("add_person(is_self=True), then engram_set_trust_tier(tier='self')" if tier == "self"
              else "create the person, then engram_set_trust_tier")
    return (f"trust_tier '{tier}' is at or above the internal-circle threshold (rank 3) and cannot be granted at "
            "creation time — it would bypass the primary-user approval gate enforced by engram_set_trust_tier. "
            f"No node was created. Remedy: {remedy}.")


def self_exists(i) -> dict:
    """`i["self"]`: the template's self-anchor, put there by the cells."""
    return {"error": f"Self-anchor person node already exists: {i['self']}. Only one self-node is permitted.",
            "existing_self_id": i["self"]}


STEP2_TOOLS += (PERSON,)
S2_ID_KEYS[PERSON] = "person_id"
S2_ID_PREFIXES[PERSON] = "pn_"
S2_NODE_TYPES[PERSON] = "person"
S2_SEARCH_FIELDS[PERSON] = "name"
S2_PLAIN[PERSON] = pn_plain
S2_FULL[PERSON] = pn_full
S2_BODIES[PERSON] = ("engram_trust", "_add_person_impl")
S2_PAYLOADS += [(PERSON, name, payload) for name, payload in (
    ("plain", pn_plain), ("full", pn_full),
    ("csv_aliases", _with(pn_plain, aliases=f" {PLANT}-al , {PLANT}-bea ,, {PLANT}-al")),
    ("role_only", _with(pn_plain, role=f"  {PLANT}-role ")),
    ("role_and_relation", _with(pn_plain, relation=f"{PLANT}-relation", role=f"{PLANT}-role")),
    ("blank_relation_with_role", _with(pn_plain, relation="  ", role=f"{PLANT}-role")),
    # A filled relation is enough: the body never looks at the role, whatever its type.
    ("relation_and_number_role", _with(pn_plain, relation=f"{PLANT}-relation", role=5)),
    ("relation_and_list_role", _with(pn_plain, relation=f"{PLANT}-relation", role=["x"])),
    ("empty_tier", _with(pn_plain, trust_tier="")),
    ("blank_tier", _with(pn_plain, trust_tier="   ")),
    ("null_tier", _with(pn_plain, trust_tier=None)),
    ("unknown_tier_word", _with(pn_plain, trust_tier="unknown")),
    ("suspect", _with(pn_plain, trust_tier="suspect")),
    ("list_context", lambda i: {**pn_plain(i), "context_ids": [i["o1"], i["o0"]]}))]
S2_REFUSALS += [(PERSON, name, payload, error, embeds_nothing) for name, payload, error, embeds_nothing in (
    [("name_absent", _payload_without(pn_full, "name"), _error(_NAME_REQUIRED), True),
     ("name_empty", _with(pn_full, name=""), _error(_NAME_REQUIRED), True),
     ("name_blank", _with(pn_full, name=" \n "), _error(_NAME_REQUIRED), True),
     ("name_null", _with(pn_full, name=None), _error(_NAME_REQUIRED), True),
     ("tier_not_known", _with(pn_full, trust_tier=f" {PLANT}-tier "),
      _error(f"Invalid trust_tier '{PLANT}-tier'. Must be one of: {_TIERS}"), True)]
    + [(f"tier_{t}", _with(pn_full, trust_tier=t), _error(tier_refusal(t)), True)
       for t in ("self", "primary_user", "user_family", "our_side")]
    + [("tier_padded", _with(pn_full, trust_tier="  our_side "), _error(tier_refusal("our_side")), True)]
    + [(f"tier_is_{kind}", _with(pn_full, trust_tier=value), _error(TIER_NOT_A_STRING), True)
       for kind, value in (("list", ["our_side"]), ("dict", {"tier": "our_side"}), ("true", True), ("false", False),
                           ("zero", 0), ("empty_list", []), ("empty_dict", {}))]
    + [(f"is_self_{kind}", _with(pn_full, is_self=value), _error(IS_SELF_NOT_A_BOOL), True)
       for kind, value in (("text_false", "false"), ("text_true", "true"), ("one", 1), ("zero", 0), ("null", None))]
    + [("self_exists", _with(pn_full, is_self=True), self_exists, False),
       ("order_is_self_before_name", _with(pn_full, is_self="x", name=""), _error(IS_SELF_NOT_A_BOOL), True),
       ("order_name_before_tier", _with(pn_full, name="", trust_tier="our_side"), _error(_NAME_REQUIRED), True),
       # Since this step the tier is refused before the fields that follow it are read; these raised before.
       ("order_tier_before_aliases", _with(pn_full, trust_tier="self", aliases=5), _error(tier_refusal("self")), True),
       ("order_tier_before_pronouns", _with(pn_full, trust_tier=f"{PLANT}-tier", pronouns=5),
        _error(f"Invalid trust_tier '{PLANT}-tier'. Must be one of: {_TIERS}"), True),
       # the look in the store comes first, so this one is not decided from the call alone
       ("order_self_before_tier", _with(pn_full, is_self=True, trust_tier="our_side"), self_exists, False)])]

S2_TEXT[PERSON] = person_text
S2_WRONG_TEXTS += [
    (PERSON, "relation_left_out", lambda p: p["name"].strip()),
    (PERSON, "name_not_stripped", lambda p: f"{p['name']} — {person_relation(p)}"),
    (PERSON, "relation_not_stripped", lambda p: f"{p['name'].strip()} — {p['relation']}"),
    (PERSON, "aliases_joined", lambda p: f"{person_text(p)} " + " ".join(person_aliases(p))),
]
S2_REPLY[PERSON] = _person_reply
S2_ROW_SQL[PERSON] = "SELECT type, claim, status, confidence, metadata, trust_tier, importance_base FROM nodes WHERE id = ?"
S2_ROW[PERSON] = _person_row
S2_EDGES[PERSON] = basic_edges
S2_REWARDED[PERSON] = lambda p, i: set(basic_context(p)) & {i["o0"], i["o1"], i["o2"]}
S2_HISTORY[PERSON] = lambda p, i: [("created", "person", {"confidence": None})]
S2_REPLY_CLASSES[PERSON] = {"status": "scalar", "person_id": "scalar", "name": "echo", "relation": "echo",
                            "aliases": "echo", "context_nodes": "echo", "deprecation_warning": "echo"}
S2_MARKED[PERSON] = lambda i: {
    "name": "SENTINEL-name", "relation": "SENTINEL-relation", "role": "SENTINEL-role",
    "pronouns": "SENTINEL-pronouns", "trust_tier": "known_external", "aliases": "SENTINEL-alias",
    "location_contact": "SENTINEL-contact", "birthday": "SENTINEL-birthday", "lineage": "SENTINEL-lineage",
    "architecture": "SENTINEL-architecture", "first_session_date": "SENTINEL-date",
    "context_ids": f"{i['o0']},SENTINEL-context"}


# --- step 3: `engram_add_cornerstone` -----------------------------------------------------------------------------
# Additions only: nothing above this line changes meaning. Written by hand: the payloads, today's refusals, today's
# reply, row, edges and rewards. The cells are in `test_s43_cornerstone_owner_5473` and `..._server_5473`.

CORNERSTONE = "engram_add_cornerstone"  # owner method name = tool name
CS_ID = "cornerstone_id"
_CS_TAG, _CS_TITLE, _CS_FRAME = f"{PLANT}-tag", f"{PLANT}-title measure first", f"{PLANT}-new-frame"
_CS_LISTS = ("supporting_nodes", "missing_supporting_ids", "non_current_supporting_ids")


def cs_plain(i) -> dict:
    return {"tag": _CS_TAG, "title": _CS_TITLE, "new_frame": _CS_FRAME}


def cs_mixed_ids(i) -> str:
    """Linked (o0, o1), missing (two ids) and not current (o4), each given twice (one missing id once), mixed."""
    return (f" {i['o0']} , {PLANT}-gone ,{i['o4']}, {i['o0']},, {i['o1']}, {PLANT}-gone, {i['o4']},"
            f"{PLANT}-other, {i['o1']}")


def cs_full(i) -> dict:
    """Every field, padded: the body strips no text. One parent is given twice, with a blank entry between."""
    return {"tag": f"  {_CS_TAG} ", "title": f"  {_CS_TITLE}  ", "new_frame": f" {_CS_FRAME}\n ",
            "prior_frame": f" {PLANT}-prior ", "triggering_experience": f"{PLANT}-trigger ",
            "supporting_ids": cs_mixed_ids(i),
            "generalized_by": f" {i['goal']} , ,{i['cornerstone']},{i['goal']} "}


def cs_other(i) -> dict:
    return {**cs_full(i), "title": f"{PLANT}-another title"}


CS_PAYLOADS = [
    ("plain", cs_plain),
    ("full", cs_full),
    ("empty_optionals", lambda i: {**cs_plain(i), "prior_frame": "", "triggering_experience": "",
                                   "supporting_ids": "", "generalized_by": ""}),
    ("null_optionals", lambda i: {**cs_plain(i), "prior_frame": None, "triggering_experience": None,
                                  "supporting_ids": None, "generalized_by": None}),
    ("odd_prior_and_trigger", lambda i: {**cs_plain(i), "prior_frame": 5, "triggering_experience": {"a": [1]}}),
    ("list_ids", lambda i: {**cs_plain(i), "supporting_ids": [i["o1"], f"{PLANT}-gone", i["o1"]],
                            "generalized_by": [i["goal_paused"], i["goal_paused"]]}),
    ("csv_inside_a_list", lambda i: {**cs_plain(i), "supporting_ids": [f"{i['o0']},{i['o1']}", 7]}),
    ("only_missing", lambda i: {**cs_plain(i), "supporting_ids": f"{PLANT}-gone,{PLANT}-gone"}),
    ("only_not_current", lambda i: {**cs_plain(i), "supporting_ids": f"{i['o4']},{i['o4']}"}),
    ("parents_only", lambda i: {**cs_plain(i), "generalized_by": f"{i['cornerstone']},{i['goal']}"}),
    # C9: one id in both fields.
    ("same_id_both", lambda i: {**cs_plain(i), "supporting_ids": i["goal"], "generalized_by": i["goal"]}),
]


def cs_ids(value) -> list:
    """An id field as today's body splits it."""
    if isinstance(value, list):
        value = ",".join(str(x) for x in value)
    return [s.strip() for s in (value or "").split(",") if s.strip()]


def cs_lists(payload: dict, i: dict) -> tuple:
    """(linked, missing, not current) as today's body gives them: a linked id given again is in no list, a missing or
    not-current one is in its list again. `o4` is the one id that is not current."""
    linked, missing, non_current = [], [], []
    for sid in cs_ids(payload.get("supporting_ids")):
        if sid == i["o4"]:
            non_current.append(sid)
        elif sid not in set(i.values()):
            missing.append(sid)
        elif sid not in linked:
            linked.append(sid)
    return linked, missing, non_current


def cs_parents(payload: dict) -> list:
    return list(dict.fromkeys(cs_ids(payload.get("generalized_by"))))


def cs_reply(payload: dict, node_id: str, i: dict) -> dict:
    """Today's success reply, key for key in its order."""
    linked, missing, non_current = cs_lists(payload, i)
    reply = {"status": "created", CS_ID: node_id, "tag": payload["tag"], "title": payload["title"],
             "supporting_nodes": linked, "missing_supporting_ids": missing}
    if non_current:
        reply["non_current_supporting_ids"] = non_current
    if cs_parents(payload):
        reply["generalized_by"] = cs_parents(payload)
    return reply


CS_ROW_SQL = ("SELECT type, claim, status, confidence, metadata, importance_base FROM nodes WHERE id = ?")


def cs_row(payload: dict) -> tuple:
    meta = {"tag": payload["tag"], "title": payload["title"], "prior_frame": payload.get("prior_frame", ""),
            "new_frame": payload["new_frame"], "triggering_experience": payload.get("triggering_experience", "")}
    return ("cornerstone", payload["title"], "active", None, json.dumps(meta), 2.0)


def cs_edges(payload: dict, i: dict) -> tuple:
    """(edges leaving the new node as `edges_from` gives them, (source, relation) of those reaching it)."""
    return (sorted((s, "supported_by") for s in cs_lists(payload, i)[0]),
            sorted((p, "generalizes") for p in cs_parents(payload)))


def edges_into(home, node_id) -> list:
    return sorted(query(home, "SELECT source_id, relation FROM edges WHERE target_id = ?", (node_id,)))


def cs_parent_missing(parent: str) -> str:
    return f"generalized_by parent '{parent}' not found."


def cs_parent_not_current(parent: str) -> str:
    return (f"generalized_by parent '{parent}' is not current (retracted or superseded). Use "
            f"engram_inspect('{parent}') to find the current successor.")


def cs_parent_wrong_type(parent: str, node_type: str) -> str:
    return (f"'generalizes' does not accept a {node_type} -> cornerstone pair (parent '{parent}'). Allowed source "
            "types for a cornerstone target: ['axiom', 'cornerstone', 'goal'].")


def _cs_refusals() -> list:
    rows = []
    for field in ("tag", "title", "new_frame"):
        error = _required(field)
        rows += [(f"{field}_absent", _payload_without(cs_full, field), _error(error), True),
                 (f"{field}_blank", _with(cs_full, **{field: " \n "}), _error(error), True),
                 (f"{field}_null", _with(cs_full, **{field: None}), _error(error), True),
                 (f"{field}_zero", _with(cs_full, **{field: 0}), _error(error), True)]
    rows += [
        ("order_tag_before_title", _with(cs_full, tag="", title=""), _error(_required("tag")), True),
        ("order_title_before_new_frame", _with(cs_full, title="", new_frame=""), _error(_required("title")), True),
        ("parent_missing", _with(cs_full, generalized_by=f"{PLANT}-no-parent"),
         _error(cs_parent_missing(f"{PLANT}-no-parent")), False),
        ("parent_after_a_good_one", lambda i: {**cs_full(i), "generalized_by": f"{i['goal']},{PLANT}-no-parent"},
         _error(cs_parent_missing(f"{PLANT}-no-parent")), False),
        ("parent_not_current", lambda i: {**cs_full(i), "generalized_by": i["o4"]},
         _error(lambda i: cs_parent_not_current(i["o4"])), False),
        ("parent_wrong_type", lambda i: {**cs_full(i), "generalized_by": i["person"]},
         _error(lambda i: cs_parent_wrong_type(i["person"], "person")), False),
    ]
    return rows


#: (name, payload, today's exact reply as a function of the ids, embeds_nothing)
CS_REFUSALS = _cs_refusals()

CS_WRONG_TEXTS = [
    ("title_stripped", lambda p: p["title"].strip()),
    ("tag_joined", lambda p: f"{p['tag']}: {p['title']}"),
    ("frame_joined", lambda p: f"{p['title']}\n{p['new_frame']}"),
]

CS_REPLY_CLASSES = {"status": "scalar", CS_ID: "scalar", "tag": "echo", "title": "echo", "supporting_nodes": "echo",
                    "missing_supporting_ids": "echo", "non_current_supporting_ids": "echo", "generalized_by": "echo"}


def cs_marked(i) -> dict:
    """A marker word in every text field the caller can type. (A parent that does not exist refuses the call, so
    `generalized_by` holds real ids only.)"""
    return {"tag": "SENTINEL-tag", "title": "SENTINEL-title", "new_frame": "SENTINEL-frame",
            "prior_frame": "SENTINEL-prior", "triggering_experience": "SENTINEL-trigger",
            "supporting_ids": f"{i['o0']},SENTINEL-missing,SENTINEL-missing,{i['o4']},{i['o0']}",
            "generalized_by": i["goal"]}


def cs_block(env, payload: dict, **changes) -> dict:
    """The params block of a good vector for `payload`, as the server computes it."""
    text = payload.get("title")
    text = text if isinstance(text, str) else ""
    return {BLOCK_VECTOR: fake_vector(text), BLOCK_SHA: sha(text), BLOCK_EPOCH: env.epoch(), **changes}


def cs_send(env, owner, payload: dict, rid: str, block: "dict | None" = None) -> dict:
    """One `engram_add_cornerstone` request on the owner's socket, as the server would send it."""
    block = cs_block(env, payload) if block is None else block
    return wire(owner, CORNERSTONE, params(json.dumps(payload), block, rid), rid)


def cs_nodes(env) -> list:
    """(id, claim, embedding) of the cornerstones the call added: the template's own is left out."""
    rows = query(env.home, "SELECT id, claim, embedding FROM nodes WHERE type = 'cornerstone' ORDER BY id")
    known = template_ids(env)
    return [r for r in rows if r[0] not in known]


def all_utility(env) -> dict:
    """The utility of every node of the template."""
    return {node_id: utility(env.home, node_id) for node_id in template_ids(env)}


# --- `engram_add_task` -------------------------------------------------------------------------------------------
# Additions only: nothing above this line changes meaning. The template's goal (`goal`) and task (`task`, which
# serves it, scope routine) are the targets.

TASK = "engram_add_task"  # owner method name = tool name
TK_ID = "task_id"
_TK_DESC = f"{PLANT}-desc measure the thing"


def tk_plain(i) -> dict:
    return {"description": _TK_DESC}


def tk_goal(i) -> dict:
    return {"description": _TK_DESC, "goal_id": i["goal"]}


def tk_parent(i) -> dict:
    return {"description": _TK_DESC, "parent_task_id": i["task"]}


def tk_full(i) -> dict:
    """Every field. The description is padded (the body strips none of it); one implemented id is given twice and one
    names no node."""
    return {"description": f"  {_TK_DESC}  ", "goal_id": i["goal"],
            "implements_ids": f" {i['o0']} , {PLANT}-gone ,{i['o1']},, {i['o0']}",
            "parent_task_id": i["task"], "scope": "milestone"}


def tk_other(i) -> dict:
    return {**tk_full(i), "description": f"{PLANT}-desc another"}


TK_PAYLOADS = [
    ("plain", tk_plain),
    ("goal", tk_goal),
    ("parent", tk_parent),
    ("full", tk_full),
    ("empty_optionals", lambda i: {**tk_plain(i), "goal_id": "", "implements_ids": "", "parent_task_id": ""}),
    ("null_optionals", lambda i: {**tk_plain(i), "goal_id": None, "implements_ids": None, "parent_task_id": None}),
    ("routine", lambda i: {**tk_plain(i), "scope": "routine"}),
    ("list_implements", lambda i: {**tk_plain(i), "implements_ids": [i["o0"], f"{PLANT}-gone", i["o0"]]}),
    ("only_missing", lambda i: {**tk_plain(i), "implements_ids": f"{PLANT}-gone,{PLANT}-gone"}),
    ("goal_among_implements", lambda i: {**tk_goal(i), "implements_ids": f"{i['goal']},{i['o0']},{i['goal']}"}),
]


def tk_implements(payload: dict) -> list:
    return cs_ids(payload.get("implements_ids"))


def tk_reply(payload: dict, node_id: str, i: dict) -> dict:
    """Today's success reply, key for key in its order, for targets that are current."""
    scope = payload.get("scope", "routine")
    reply = {"status": "created", TK_ID: node_id, "description": payload["description"], "scope": scope,
             "task_status": "planned", "importance_base": 2.0}
    if payload.get("goal_id"):
        reply["serves_goal"] = payload["goal_id"]
    if tk_implements(payload):
        reply["implements"] = tk_implements(payload)
    if payload.get("parent_task_id"):
        reply["parent_task"] = payload["parent_task_id"]
    return reply


TK_ROW_SQL = "SELECT type, claim, status, metadata, importance_base FROM nodes WHERE id = ?"


def tk_row(payload: dict) -> tuple:
    return ("task", payload["description"], "planned", json.dumps({"scope": payload.get("scope", "routine")}), 2.0)


def tk_edges(payload: dict, i: dict) -> list:
    """The edges leaving the new task, as `edges_from` gives them, for targets that are current."""
    known = set(i.values())
    edges = {(x, "about") for x in tk_implements(payload) if x in known}
    if payload.get("goal_id"):
        edges.add((payload["goal_id"], "serves"))
    if payload.get("parent_task_id"):
        edges.add((payload["parent_task_id"], "subtask_of"))
    return sorted(edges)


def tk_rewarded(payload: dict, i: dict) -> set:
    """The nodes a create rewards: the current goal and each implemented node that exists."""
    cited = set(tk_implements(payload)) & set(i.values())
    if payload.get("goal_id"):
        cited.add(payload["goal_id"])
    return cited


def tk_post(payload: dict) -> list:
    """The post-commit calls of a create whose goal is current."""
    return [["triggers"], ["reset", payload["goal_id"]]] if payload.get("goal_id") else []


_TK_DESC_REQUIRED = "description is required and cannot be empty."


def _tk_bad_scope(scope) -> str:
    return f"Invalid scope '{scope}'. Must be 'milestone' or 'routine'."


def _tk_no_parent(parent: str) -> str:
    return f"Parent task '{parent}' not found or not a task."


#: (name, payload, today's exact reply as a function of the ids, embeds_nothing)
TK_REFUSALS = [
    ("description_absent", _payload_without(tk_full, "description"), _error(_TK_DESC_REQUIRED), True),
    ("description_blank", _with(tk_full, description=" \n "), _error(_TK_DESC_REQUIRED), True),
    ("description_null", _with(tk_full, description=None), _error(_TK_DESC_REQUIRED), True),
    ("scope_unknown", _with(tk_full, scope="sometime"), _error(_tk_bad_scope("sometime")), True),
    ("scope_null", _with(tk_full, scope=None), _error(_tk_bad_scope(None)), True),
    ("order_description_before_scope", _with(tk_full, description="", scope="x"), _error(_TK_DESC_REQUIRED), True),
    ("goal_missing", _with(tk_full, goal_id=f"{PLANT}-no-goal"), _error(f"Goal '{PLANT}-no-goal' not found."), False),
    ("goal_not_a_goal", lambda i: {**tk_full(i), "goal_id": i["o0"]},
     _error(lambda i: f"'{i['o0']}' is not a goal node."), False),
    ("parent_missing", _with(tk_full, parent_task_id=f"{PLANT}-no-parent"),
     _error(_tk_no_parent(f"{PLANT}-no-parent")), False),
    ("parent_not_a_task", lambda i: {**tk_full(i), "parent_task_id": i["o0"]},
     _error(lambda i: _tk_no_parent(i["o0"])), False),
    ("order_goal_before_parent", _with(tk_full, goal_id=f"{PLANT}-no-goal", parent_task_id=f"{PLANT}-no-parent"),
     _error(f"Goal '{PLANT}-no-goal' not found."), False),
]

TK_REPLY_CLASSES = {"status": "scalar", TK_ID: "scalar", "scope": "scalar", "task_status": "scalar",
                    "importance_base": "scalar", "description": "echo", "serves_goal": "echo",
                    "non_current_goal_id": "echo", "implements": "echo", "parent_task": "echo",
                    "non_current_parent_task_id": "echo"}


def tk_marked(i) -> dict:
    return {"description": "SENTINEL-desc", "goal_id": i["goal"],
            "implements_ids": f"SENTINEL-missing,{i['o0']},SENTINEL-missing", "parent_task_id": i["task"]}


def tk_block(env, payload: dict, **changes) -> dict:
    """The params block of a good vector for `payload`, as the server computes it."""
    text = payload.get("description")
    text = text if isinstance(text, str) else ""
    return {BLOCK_VECTOR: fake_vector(text), BLOCK_SHA: sha(text), BLOCK_EPOCH: env.epoch(), **changes}


def tk_send(env, owner, payload: dict, rid: str, block: "dict | None" = None) -> dict:
    """One `engram_add_task` request on the owner's socket, as the server would send it."""
    block = tk_block(env, payload) if block is None else block
    return wire(owner, TASK, params(json.dumps(payload), block, rid), rid)


def tk_nodes(env) -> list:
    """(id, claim, embedding) of the tasks the call added: the template's own is left out."""
    rows = query(env.home, "SELECT id, claim, embedding FROM nodes WHERE type = 'task' ORDER BY id")
    known = template_ids(env)
    return [r for r in rows if r[0] not in known]


# --- `engram_report_feeling` ---------------------------------------------------------------------------------------
# Additions only: nothing above this line changes meaning. The one create whose call carries a second block beside the
# vector: `server_facts`, what the MCP server read about its own process.

FEELING = "engram_report_feeling"  # owner method name = tool name
FL_ID = "feeling_id"
FL_FACTS_KEY = "server_facts"
FL_REASON_FACTS = "invalid_server_facts"
FL_HEDGE = "I reported feeling: "
FL_FINGERPRINT_KEYS = ("ctx_claude_md_sha", "ctx_skill_md_sha", "ctx_turn", "ctx_session_id", "ctx_had_prior_summary")
_FL_STATE = f"{PLANT}-state a quiet relief"
_FL_TRIGGER = f"{PLANT}-trigger a cell passed"

#: A block with a value in every field, so a field that is dropped or swapped shows.
FL_FACTS = {"nudge_source": "nap_checkpoint", "ctx_claude_md_sha": "0123456789abcdef" * 2 + "01234567",
            "ctx_skill_md_sha": "dirty", "ctx_turn": 41, "ctx_session_id": "cell-session",
            "ctx_had_prior_summary": True}


def fl_facts(**changes) -> dict:
    return {**FL_FACTS, **changes}


def fl_plain(i) -> dict:
    return {"reported_state": _FL_STATE, "trigger": _FL_TRIGGER}


def fl_full(i) -> dict:
    """Every field, with what the body normalises: the texts and the tag are stripped; the context ids are split,
    one names no node and one is given twice."""
    return {"reported_state": f"  {_FL_STATE}  ", "trigger": f"  {_FL_TRIGGER}\n", "categorical_tag": f" {PLANT}-tag ",
            "intensity_hint": "0.5", "context_ids": f" {i['o0']} , {PLANT}-gone ,{i['o1']}, {i['o0']}"}


def fl_hedged(i) -> dict:
    return {**fl_plain(i), "reported_state": f"{FL_HEDGE}{_FL_STATE}"}


FL_PAYLOADS = [
    ("plain", fl_plain),
    ("full", fl_full),
    ("hedged_state", fl_hedged),
    ("null_optionals", lambda i: {**fl_plain(i), "categorical_tag": None, "intensity_hint": None, "context_ids": None}),
    ("empty_optionals", lambda i: {**fl_plain(i), "categorical_tag": "", "context_ids": ""}),
    ("blank_tag", lambda i: {**fl_plain(i), "categorical_tag": "  ", "intensity_hint": -1.0}),
    ("list_ids", lambda i: {**fl_plain(i), "context_ids": [i["goal"], f"{PLANT}-gone", i["goal"]],
                            "intensity_hint": 0}),
    ("only_missing", lambda i: {**fl_plain(i), "context_ids": f"{PLANT}-gone,{PLANT}-gone", "intensity_hint": 1}),
]


def fl_intensity(payload: dict) -> "float | None":
    """What today's body stores for an accepted `intensity_hint`."""
    value = payload.get("intensity_hint", -1.0)
    if value is None or float(value) != float(value) or float(value) < 0.0:
        return None
    return float(value)


def fl_context(payload: dict, i: dict) -> list:
    """The ids that get an edge, in the call's order, each once."""
    known = set(i.values())
    return [x for x in dict.fromkeys(cs_ids(payload.get("context_ids"))) if x in known]


def fl_tag(payload: dict) -> "str | None":
    tag = payload.get("categorical_tag")
    return tag.strip() if tag else None


def fl_reply(payload: dict, node_id: str, i: dict, facts: dict) -> dict:
    """Today's success reply, key for key in its order."""
    return {"status": "created", FL_ID: node_id, "claim": FL_HEDGE + payload["reported_state"].strip(),
            "no_confidence": True, "nudge_source": facts["nudge_source"], "categorical_tag": fl_tag(payload),
            "intensity_hint": fl_intensity(payload), "context_nodes": fl_context(payload, i),
            "context_fingerprint": {key: facts[key] for key in FL_FINGERPRINT_KEYS}}


FL_ROW_SQL = ("SELECT type, claim, reported_state, trigger_text, categorical_tag, intensity_hint, nudge_source, "
              "ctx_claude_md_sha, ctx_skill_md_sha, ctx_turn, ctx_session_id, ctx_had_prior_summary, confidence, "
              "importance_base FROM nodes WHERE id = ?")


def fl_row(payload: dict, facts: dict) -> tuple:
    prior = facts["ctx_had_prior_summary"]
    return ("feeling_report", FL_HEDGE + payload["reported_state"].strip(), payload["reported_state"].strip(),
            payload["trigger"].strip(), fl_tag(payload), fl_intensity(payload), facts["nudge_source"],
            facts["ctx_claude_md_sha"], facts["ctx_skill_md_sha"], facts["ctx_turn"], facts["ctx_session_id"],
            None if prior is None else int(prior), None, 2.0)


def fl_edges(payload: dict, i: dict) -> list:
    return sorted((x, "about") for x in fl_context(payload, i))


def fl_vector_text(payload: dict) -> str:
    """The text today's row is embedded from: the claim without the hedge it starts with, taken off once."""
    return (FL_HEDGE + payload["reported_state"].strip()).removeprefix(FL_HEDGE)


_FL_STATE_REQUIRED = "reported_state is required and cannot be empty."
_FL_TRIGGER_REQUIRED = "trigger is required and cannot be empty."

#: (name, payload, today's exact reply as a function of the ids)
FL_REFUSALS = [
    ("state_absent", _payload_without(fl_full, "reported_state"), _error(_FL_STATE_REQUIRED)),
    ("state_blank", _with(fl_full, reported_state=" \n "), _error(_FL_STATE_REQUIRED)),
    ("state_null", _with(fl_full, reported_state=None), _error(_FL_STATE_REQUIRED)),
    ("trigger_absent", _payload_without(fl_full, "trigger"), _error(_FL_TRIGGER_REQUIRED)),
    ("trigger_blank", _with(fl_full, trigger="  "), _error(_FL_TRIGGER_REQUIRED)),
    ("intensity_above", _with(fl_full, intensity_hint=1.01),
     _error("intensity_hint must be in [0.0, 1.0], got 1.01.")),
    ("intensity_text", _with(fl_full, intensity_hint="x"),
     _error("intensity_hint must be a number in [0.0, 1.0] or -1.0 to omit, got str: 'x'.")),
    ("order_state_first", _with(fl_full, reported_state="", trigger="", intensity_hint="x"),
     _error(_FL_STATE_REQUIRED)),
    ("order_trigger_before_intensity", _with(fl_full, trigger="", intensity_hint="x"), _error(_FL_TRIGGER_REQUIRED)),
]

FL_REPLY_CLASSES = {"status": "scalar", FL_ID: "scalar", "no_confidence": "scalar", "context_nodes": "scalar",
                    "claim": "echo", "nudge_source": "echo", "categorical_tag": "echo", "intensity_hint": "echo",
                    "context_fingerprint.ctx_session_id": "echo", "context_fingerprint.ctx_turn": "echo"}


def fl_block(env, payload: dict, **changes) -> dict:
    """The params block of a good vector for `payload`, as the server computes it."""
    state = payload.get("reported_state")
    text = fl_vector_text(payload) if isinstance(state, str) else ""
    return {BLOCK_VECTOR: fake_vector(text), BLOCK_SHA: sha(text), BLOCK_EPOCH: env.epoch(), **changes}


def fl_params(env, payload: dict, rid: str, block: "dict | None" = None, facts=None) -> dict:
    block = fl_block(env, payload) if block is None else block
    return {**params(json.dumps(payload), block, rid), FL_FACTS_KEY: fl_facts() if facts is None else facts}


def fl_send(env, owner, payload: dict, rid: str, block: "dict | None" = None, facts=None) -> dict:
    """One `engram_report_feeling` request on the owner's socket, as the server would send it."""
    return wire(owner, FEELING, fl_params(env, payload, rid, block, facts), rid)


def fl_nodes(env) -> list:
    """(id, claim, embedding) of the feeling reports the calls added."""
    return query(env.home, "SELECT id, claim, embedding FROM nodes WHERE type = 'feeling_report' ORDER BY id")


def fl_marker(env):
    return env.home / "feeling-nudge-active.json"


def fl_arm_marker(env, source: str = "post_compact", age: int = 2, raw: "bytes | None" = None) -> bytes:
    """A marker that is `age` turns old, with a field no writer of today would give it, so a marker written anew
    cannot equal it byte for byte."""
    if raw is None:
        turn = env.core._get_current_turn()
        raw = (json.dumps({"source": source, "fired_at_turn": turn - age, "ttl_turns": 5,
                           "cell": f"{source} é"}) + "\n").encode("utf-8")
    fl_marker(env).write_bytes(raw)
    return raw


# --- step 6: `engram_add_lesson` --------------------------------------------------------------------------------
# Additions only: nothing above this line changes meaning. It differs from the tools above: the server first asks the
# owner for the similar lessons (`engram_add_lesson_read`) and puts the list into the reply itself, so nothing here
# holds a similar key. Every expectation is written by hand.

LESSON = "engram_add_lesson"  # owner method name = tool name
LS_READ = "engram_add_lesson_read"
LS_ID = "lesson_id"
#: The reply keys the server adds from its own read; no other reply ever holds them.
LS_SIMILAR_KEYS = ("similar_existing_lessons", "consolidation_hint", "similar_existing_incomplete")
LS_HINT = ("Similar lesson(s) found. Consider superseding the existing lesson and linking all incidents to the new, "
           "consolidated version. More incidents = more matching surface area.")
LS_UNARMED = ("This lesson has no action-moment pattern (situation_pattern), so it will surface through recall or "
              "the incident-match tripwire, not at the action moment when a matching command is about to run. Its "
              "claim reads as command-shaped; add one with engram_update_lesson if you want it to fire at the "
              "action moment. That is fine to skip if the lesson is meant to be recall-only.")
LS_CLASSES = {"inductive_generalization": "inductive_corroboration", "abductive_best_explanation": "abductive",
              "deductive_modus_ponens": "deductive"}


def ls_plain(i) -> dict:
    return {"claim": f"{PLANT}-lesson-claim read the output before judging", "incident_ids": i["o0"],
            "scaffolding_nudge": f"{PLANT}-nudge read it first", "logical_chain": f"{PLANT}-chain it was skipped"}


def ls_full(i) -> dict:
    """Every field, with what the body normalises: incident ids stripped and deduplicated; context ids stripped and
    kept in order with repeats (one names no node); the texts are NOT stripped."""
    return {"claim": f"  {PLANT}-lesson-claim read the output before judging  ",
            "incident_ids": f" {i['o0']} , {i['o3']}, {i['o0']}",
            "scaffolding_nudge": f"  {PLANT}-nudge read it first  ",
            "logical_chain": f"  {PLANT}-chain it was skipped twice\n",
            "reasoning_type": "abductive_best_explanation",
            "context_ids": f" {i['o5']} , {PLANT}-no-such-node ,{i['o6']}, {i['o5']}",
            "situation_pattern": r"git\s+push\s+--force", "bypass_prose_check": False,
            "prevention_type": "shadow", "tripwire_priority": "high",
            "recall_summary": f"  {PLANT}-summary read first  ",
            "recall_keywords": [f" {PLANT}-kw1 ", f"{PLANT}-kw2", f"{PLANT}-kw1", "  ", 7, "kw-é3"],
            "generalized_by": f" {i['cornerstone']} , {i['lesson']},{i['cornerstone']}"}


def ls_command(i) -> dict:
    """A command-shaped claim with no pattern: the reply carries `unarmed_warning`."""
    return {**ls_plain(i), "claim": f"{PLANT}-lesson-claim run `git status` before `git push`"}


LS_PAYLOADS = [
    ("plain", ls_plain),
    ("full", ls_full),
    ("command", ls_command),
    ("overrun", lambda i: {**ls_plain(i), "recall_summary": "s" * 200}),
    ("null_type", lambda i: {**ls_plain(i), "reasoning_type": None}),
    ("empty_type", lambda i: {**ls_plain(i), "reasoning_type": ""}),
    ("list_context", lambda i: {**ls_plain(i), "context_ids": [i["o6"], i["o5"]]}),
    ("incident_not_current", lambda i: {**ls_plain(i), "incident_ids": i["o4"]}),
]


def _ls_csv(value) -> list:
    value = ",".join(str(x) for x in value) if isinstance(value, list) else (value or "")
    return [s.strip() for s in value.split(",") if s.strip()]


def ls_summary(payload: dict) -> str:
    value = payload.get("recall_summary")
    return value.strip() if isinstance(value, str) else ""


def ls_text(payload: dict) -> str:
    """The text today's row is embedded from: the claim as typed, the stored summary, the stored keywords."""
    return cj_text(payload)


def ls_reply(payload: dict, node_id: str) -> dict:
    """Today's success reply, key for key in its order, without the keys of the similar search."""
    rtype = payload.get("reasoning_type", "inductive_generalization")
    reply = {"status": "created", LS_ID: node_id, "claim": payload["claim"], "reasoning_type": rtype,
             "reasoning_class": LS_CLASSES.get(rtype, "unknown"),
             "scaffolding_nudge": payload["scaffolding_nudge"],
             "prevention_type": payload.get("prevention_type", "advisory"),
             "tripwire_priority": payload.get("tripwire_priority", "normal"),
             "incident_nodes": list(dict.fromkeys(_ls_csv(payload["incident_ids"]))),
             "context_nodes": _ls_csv(payload.get("context_ids")), "importance_anchored": True}
    if _ls_csv(payload.get("generalized_by")):
        reply["generalized_by"] = list(dict.fromkeys(_ls_csv(payload["generalized_by"])))
    if not payload.get("situation_pattern") and "`git status`" in payload["claim"]:
        reply["unarmed_warning"] = LS_UNARMED
    if len(ls_summary(payload)) > RECALL_TARGET:
        reply[CJ_OVERRUN] = (f"recall_summary {len(ls_summary(payload))} chars > {RECALL_TARGET} target "
                             "(soft-accepted, flagged needs_tightening)")
    return reply


def ls_edges(payload: dict, i: dict) -> list:
    """What `edges_from` gives for the new lesson: its `about` edges. The other edges point AT the lesson."""
    return sorted((c, "about") for c in set(_ls_csv(payload.get("context_ids"))) if c in set(i.values()))


def ls_incoming(payload: dict) -> list:
    return sorted([(s, "exemplifies") for s in set(_ls_csv(payload["incident_ids"]))]
                  + [(p, "generalizes") for p in set(_ls_csv(payload.get("generalized_by")))])


def edges_to(home, node_id) -> list:
    return sorted(query(home, "SELECT source_id, relation FROM edges WHERE target_id = ?", (node_id,)))


def _ls_mark_not_current(*keys):
    def prepare(home, i):
        for key in keys:
            execute(home, "UPDATE nodes SET is_current = 0 WHERE id = ?", (i[key],))
    return prepare


def _ls(**changes):
    return lambda i: {**ls_full(i), **{k: (v(i) if callable(v) else v) for k, v in changes.items()}}


def _ls_without(key):
    return lambda i: {k: v for k, v in ls_full(i).items() if k != key}


#: (name, payload, a phrase of today's error, decided by the payload alone, prepare). The `order_` rows carry two
#: faults, one row for each neighbouring pair of checks.
LS_REFUSALS = [
    ("claim_absent", _ls_without("claim"), "claim is required", True),
    ("incidents_blank", _ls(incident_ids="  "), "incident_ids is required", True),
    ("nudge_null", _ls(scaffolding_nudge=None), "scaffolding_nudge is required", True),
    ("chain_empty", _ls(logical_chain=""), "logical_chain is required", True),
    ("bad_reasoning_type", _ls(reasoning_type=f"{PLANT}-type"), "Invalid reasoning_type", True),
    ("bad_prevention", _ls(prevention_type=None), "Invalid prevention_type", True),
    ("bad_priority", _ls(tripwire_priority="low"), "Invalid tripwire_priority", True),
    ("blocking", _ls(prevention_type="blocking"), "cannot be minted directly", True),
    ("summary_too_long", _ls(recall_summary="s" * 280), "recall_summary is 280 chars", True),
    ("bypass_string", _ls(bypass_prose_check="false"), "bypass_prose_check must be a JSON boolean", True),
    ("bad_pattern", _ls(situation_pattern="("), "not a valid regex", True),
    ("prose_pattern", _ls(situation_pattern="a b c d e f g h i j"), "looks like prose", True),
    ("no_ids", _ls(incident_ids=" , ,"), "At least one incident observation ID", True),
    ("missing", _ls(incident_ids=lambda i: f"{i['o0']},no-such-a,no-such-a"), "not found: no-such-a, no-such-a",
     False),
    ("wrong_type", _ls(incident_ids=lambda i: f"{i['person']},{i['person']}"), "must be claim-bearing", False),
    ("parent_missing", _ls(generalized_by="no-such-parent"), "parent 'no-such-parent' not found", False),
    ("parent_not_current", _ls(), "is not current", False, _ls_mark_not_current("cornerstone")),
    ("parent_wrong_pair", _ls(generalized_by=lambda i: i["o1"]), "does not accept a", False),
    ("order_claim_incidents", _ls(claim="", incident_ids=""), "claim is required", True),
    ("order_incidents_nudge", _ls(incident_ids="", scaffolding_nudge=""), "incident_ids is required", True),
    ("order_nudge_chain", _ls(scaffolding_nudge="", logical_chain=""), "scaffolding_nudge is required", True),
    ("order_chain_type", _ls(logical_chain="", reasoning_type="x"), "logical_chain is required", True),
    ("order_type_prevention", _ls(reasoning_type="x", prevention_type="x"), "Invalid reasoning_type", True),
    ("order_prevention_priority", _ls(prevention_type="x", tripwire_priority="x"), "Invalid prevention_type", True),
    ("order_priority_blocking", _ls(tripwire_priority="x", prevention_type="blocking"), "Invalid tripwire_priority",
     True),
    ("order_blocking_summary", _ls(prevention_type="blocking", recall_summary="s" * 280), "cannot be minted", True),
    ("order_summary_bypass", _ls(recall_summary="s" * 280, bypass_prose_check="x"), "recall_summary is 280", True),
    ("order_bypass_pattern", _ls(bypass_prose_check="x", situation_pattern="("), "bypass_prose_check must be", True),
    ("order_pattern_ids", _ls(situation_pattern="(", incident_ids=","), "not a valid regex", True),
    ("order_ids_parent", _ls(incident_ids=",", generalized_by="no-such-parent"), "At least one incident", True),
    ("order_missing_wrong_type", _ls(incident_ids=lambda i: f"{i['person']},no-such-a"), "not found: no-such-a",
     False),
    ("order_wrong_type_parent", _ls(incident_ids=lambda i: i["person"], generalized_by="no-such-parent"),
     "must be claim-bearing", False),
    ("order_parents", _ls(generalized_by=lambda i: f"{i['o1']},no-such-parent"), "does not accept a", False),
]
LS_REFUSALS = [row if len(row) == 5 else (*row, _no_prepare) for row in LS_REFUSALS]


def ls_block(env, payload: dict, **changes) -> dict:
    """The params block of a good vector for `payload`, as the server computes it."""
    text = ls_text(payload) if isinstance(payload.get("claim"), str) else ""
    return {BLOCK_VECTOR: fake_vector(text), BLOCK_SHA: sha(text), BLOCK_EPOCH: env.epoch(), **changes}


def ls_send(env, owner, payload: dict, rid: str, block: "dict | None" = None) -> dict:
    """One `engram_add_lesson` request on the owner's socket, as the server would send it."""
    block = ls_block(env, payload) if block is None else block
    return wire(owner, LESSON, params(json.dumps(payload), block, rid), rid)


def ls_nodes(env) -> list:
    """(id, claim, embedding) of the lessons the call added: the template's own is left out."""
    rows = query(env.home, "SELECT id, claim, embedding FROM nodes WHERE type = 'lesson' AND id != ? ORDER BY id",
                 (env.ids["lesson"],))
    return rows


LS_ROW_SQL = ("SELECT type, claim, logical_chain, confidence, metadata, recall_summary, recall_keywords, "
              "needs_tightening, summary_missing, importance_base FROM nodes WHERE id = ?")


def ls_row(payload: dict) -> tuple:
    rtype = payload.get("reasoning_type", "inductive_generalization")
    meta = {"reasoning_type": rtype, "reasoning_class": LS_CLASSES.get(rtype, "unknown"),
            "scaffolding_nudge": payload["scaffolding_nudge"],
            "prevention_type": payload.get("prevention_type", "advisory"),
            "tripwire_priority": payload.get("tripwire_priority", "normal")}
    if payload.get("situation_pattern"):
        meta["situation_pattern"] = payload["situation_pattern"]
    summary, keywords = ls_summary(payload), cj_keywords(payload)
    return ("lesson", payload["claim"], payload["logical_chain"], None, json.dumps(meta), summary or None,
            json.dumps(keywords) if keywords else None, int(len(summary) > RECALL_TARGET), int(not summary), 2.0)


def incident_index(home) -> dict:
    path = home / "error_incidents.json"
    return json.loads(path.read_text()) if path.exists() else {}


def ls_marked(i) -> dict:
    return {"claim": "SENTINEL-claim run `git status` first", "incident_ids": i["o0"],
            "scaffolding_nudge": "SENTINEL-nudge", "logical_chain": "SENTINEL-chain",
            "context_ids": f"SENTINEL-missing,{i['o5']}", "situation_pattern": "SENTINEL-pattern",
            "recall_summary": "SENTINEL-summary"}
