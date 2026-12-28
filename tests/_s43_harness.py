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
