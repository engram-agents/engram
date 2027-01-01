"""Shared helpers for the cells of the owner's `engram_add_observation` op (#5473, part of #2652).

Built on `_s43_harness` (same throwaway homes, in-process owner, deterministic embedder). What differs for this
tool is here: the closed payload, the blocks by role the server would compute, and readers for the rows a call
makes. The names the cells assert are written once, below.
"""
from __future__ import annotations

import json
import sqlite3

from _s41_harness import query, wire
from _s43_harness import PLANT, FakeEmbedder, fake_vector, sha

OBS = "engram_add_observation"  # owner method name = tool name
BLOCKS_KEY = "blocks"  # the params key that carries the blocks by role
ROLES = ("observation", "evidence", "prediction")
ID_KEY = "observation_id"
FACTUAL, PREDICTIVE = "observation_factual", "observation_predictive"
URL_NEW = "https://example.com/obs-cell-new"
URL_FOUND = "https://example.com/s41-0"  # a row the template holds
EVENT = f"{PLANT}-the event will happen"

#: The refusal words of the op's own checks, written by hand. The other words a call can be refused with are the
#: core's (`no_block_for_role`, `unknown_role`, `invalid_blocks`, `recipe_changed`, `epoch_changed`, ...).
OWN_REFUSALS = frozenset({
    "invalid_field", "unexpected_prediction_block", "author_not_current", "author_outside_form", "config_unreadable",
    "evidence_vanished"})
#: Names the owner gives a FAULT of a write (not a refusal of the call).
OWNER_FAULTS = frozenset({
    "tool_body_rolled_back", f"{OBS}_write_failed", "committed_reply_unbuildable", "create_guard_unavailable",
    "tool_write_runtime_unavailable", "internal_error", "request_id_reused"})


def payload(**changes) -> dict:
    """A complete, good payload: a new url, a factual observation. `changes` replace fields. The two flags of the
    summary follow from it, as the server works them out, unless `changes` names them."""
    base = {
        "evidence_form": "url", "evidence_id": "", "evidence_url": URL_NEW, "evidence_title": f"{PLANT}-title",
        "evidence_domain": "example.com", "evidence_source_date": "", "node_type": FACTUAL,
        "claim": f"{PLANT}-claim of the cell", "quoted_text": f"{PLANT}-a quote of some length",
        "interpretation": f"{PLANT}-interpretation", "quote_type": "attributed_analysis", "source_class": "external",
        "git_sha": "", "content_hash": "", "standpoint_author_id": "", "standpoint_collection_id": "",
        "standpoint_override_tag": "", "standpoint_lineage": "", "standpoint_architecture": "", "fs_class": None,
        "recall_summary": "", "recall_keywords": None, "needs_tightening": False, "summary_missing": True,
        "lifetime": None, "evidence_type": "", "original_url": "", "predicted_event": "", "resolution_timeframe": "",
        "similar_outcome": {"ran": "full", "reason": None},
    }
    summary = changes.get("recall_summary", "")
    if isinstance(summary, str):
        base["summary_missing"], base["needs_tightening"] = not summary.strip(), len(summary.strip()) > 140
    return {**base, **changes}


def by_id(env, url: str = URL_FOUND, **changes) -> dict:
    """The payload that cites the evidence row of `url` by its id, with the url the quote was checked against."""
    return payload(evidence_form="id", evidence_id=evidence_id_of(env, url), evidence_url=url, evidence_title="",
                   evidence_domain="", **changes)


def predictive(**changes) -> dict:
    return payload(**{"node_type": PREDICTIVE, "predicted_event": EVENT, "resolution_timeframe": "soon", **changes})


def evidence_id_of(env, url: str) -> str:
    return query(env.home, "SELECT id FROM nodes WHERE type = 'evidence' AND source_url = ?", (url,))[0][0]


def text_of(env, role: str, p: dict) -> str:
    """The text the row of `role` holds, as the server makes the vector from it."""
    core = env.core
    if role == "evidence":
        return core._embedding_text_from_fields("evidence", None, source_title=p["evidence_title"])
    if role == "prediction":
        return core._embedding_text_from_fields("prediction", None, predicted_event=p["predicted_event"])
    keywords = json.dumps(p["recall_keywords"]) if p["recall_keywords"] else None
    return core._embedding_text_from_fields(p["node_type"], p["claim"], p["recall_summary"] or None, keywords)


def blocks_for(env, p: dict, roles=ROLES) -> dict:
    """The blocks by role of a call, made as the server makes them (`prepare_write_embedding`), for the roles asked
    for that the payload can use."""
    out = {}
    for role in roles:
        if role == "prediction" and not (p["node_type"] == PREDICTIVE and p["predicted_event"]):
            continue
        if role == "evidence" and p["evidence_form"] != "url":
            continue
        out[role] = env.core.prepare_write_embedding(text_of(env, role, p))
    return out


def params(p: dict, blocks: "dict | None", rid: str, payload_json: "str | None" = None) -> dict:
    return {"payload_json": json.dumps(p) if payload_json is None else payload_json, "request_id": rid,
            BLOCKS_KEY: blocks}


def send(env, owner, p: dict, rid: str, blocks="auto", payload_json: "str | None" = None, **wire_kw) -> dict:
    """One `engram_add_observation` request on the owner's socket, as the server would send it."""
    use = blocks_for(env, p) if blocks == "auto" else blocks
    return wire(owner, OBS, params(p, use, rid, payload_json), rid, **wire_kw)


def reply_of(answer: dict) -> dict:
    assert answer["status"] == "ok", answer
    return json.loads(answer["result"]["reply"])


def vector_blocks(env, mp, p: dict, **embedder_kw) -> dict:
    """Blocks of the payload made with the deterministic embedder installed for the call."""
    env.embedder(mp, **embedder_kw)
    return blocks_for(env, p)


def failing(detail: str = f"RuntimeError('{PLANT}-embedder-down')") -> dict:
    return {"failure": {"detail": detail, "revive_attempted_at": "2026-01-01T00:00:00+00:00",
                        "revive_result": "still-failing", "next_revive_not_before": "2026-01-01T00:05:00+00:00"}}


# --- reading the store ------------------------------------------------------------------------------------------


def rows_of(home, node_type: str) -> list:
    return query(home, "SELECT id, claim, source_url, source_title, predicted_event, metadata, confidence, "
                       "standpoint_author_id, quote_type FROM nodes WHERE type = ? ORDER BY id", (node_type,))


def count(home, node_type: str) -> int:
    return query(home, "SELECT COUNT(*) FROM nodes WHERE type = ?", (node_type,))[0][0]


def counts(home) -> dict:
    return {t: count(home, t) for t in ("observation_factual", "observation_predictive", "evidence", "prediction")}


def sequences(home) -> list:
    return query(home, "SELECT * FROM sequences ORDER BY 1")


def edit_turns(home, node_id: str) -> list:
    return [r[0] for r in query(home, "SELECT turn FROM edit_history WHERE node_id = ? ORDER BY id", (node_id,))]


def metadata_of(home, node_id: str):
    return query(home, "SELECT metadata FROM nodes WHERE id = ?", (node_id,))[0][0]


def set_metadata(home, node_id: str, value) -> None:
    conn = sqlite3.connect(str(home / "knowledge.db"))
    try:
        conn.execute("UPDATE nodes SET metadata = ? WHERE id = ?", (value, node_id))
        conn.commit()
    finally:
        conn.close()


def set_config(home, **sections) -> None:
    path = home / "config.json"
    cfg = json.loads(path.read_text()) if path.exists() else {}
    for name, values in sections.items():
        cfg.setdefault(name, {}).update(values)
    path.write_text(json.dumps(cfg), encoding="utf-8")


__all__ = [n for n in dir() if not n.startswith("_")] + ["FakeEmbedder", "fake_vector", "sha"]
