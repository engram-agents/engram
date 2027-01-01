"""The engramd owner's durable write ledger (#5298, unit S-4.0 of #2652).

One table in the store, `owner_write_ledger`, keyed (method, request_id), replaces the owner's in-memory
dedupe stores, so a retry of the same request_id after an owner restart replays instead of writing twice.
The table is created by the store's one-time setup (`engram_core`, the ledger's schema rung); this module
holds what the owner needs around it. The replies and refusals themselves are built in `engramd_owner`.

A ROW holds the params digest (SHA-256 of the canonical JSON of the validated params, without the id), the
reply as committed, the read-back verdict and the commit time. Only a committed outcome gets a row, written
in the same transaction as the write; a refusal or a rollback leaves none. The row is committed with the
verdict `pending` and the read-back verdict is written by a second commit: a row still `pending` replays as
committed-but-unverified, never as verified.

ONE recording op has its effect outside the store's transaction: cascade_unblock_start and
cascade_unblock_end write the unblock-run FILE. The row is inserted first, in a transaction that is still
open (so a missing table refuses before the file is touched), and committed right after the file write. A
crash between the file write and that commit leaves no row, so a retry of the same request_id re-runs the
op: a start replaces its own run and names it in `replaced`, and an end answers `ended: null`. Neither
creates a duplicate in the store.

A reply over LEDGER_REPLY_CAP_BYTES is not stored: the row keeps the digest and a replay answers
`replayed_unreproducible`, never a truncated reply.

RETENTION is by age only (LEDGER_RETENTION_SECONDS), on the wall clock; there is no count cap. The prune
refuses (deletes nothing) whenever more than the window has passed since its last run, a forward clock jump or an
idle gap alike; a smaller jump counts as real age, so a row can go that much early. A row can hold node ids from a reply for the whole window, also for a node retracted since.
The snapshot views exclude the table. The text dump the backup commits to git (`engram_backup.dump_stripped`)
keeps its CREATE TABLE and none of its rows, so git history holds no ledger row. A store restored from that dump
has an empty ledger: a request_id sent before the restore is not replayed, so a retry of it runs again. A binary
copy of the store keeps the rows.

LOCKS: the unblock ops hold the store's write lock (their open transaction) and the owner's `_owner_lock`
across the run file's read, write and fsyncs, so other writers wait for that. Lock order: `_unblock_lock`,
then `_owner_lock`.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import NamedTuple

LEDGER_TABLE = "owner_write_ledger"
LEDGER_RETENTION_SECONDS = 7 * 24 * 3600
LEDGER_REPLY_CAP_BYTES = 16 * 1024
LEDGER_PRUNE_INTERVAL_SECONDS = 3600.0
LEDGER_ROWS_WARN = 100_000  # an alarm on disk growth; nothing is ever evicted for it
LEDGER_SETTLE_WAIT_SECONDS = 0.5  # how long the verdict update waits for a competing writer
PENDING = "pending"  # committed, no read-back verdict recorded yet

#: The recall-summaries tool, which the owner runs one entry per write (#5473). It is no create: it hands out no id.
SUMMARIES_WRITE_OP = "engram_set_recall_summaries"

#: The in-place-update and edge tools the owner runs (#5437). Each op is named for its tool.
TOOL_WRITE_OPS = frozenset({
    "engram_update_task", "engram_update_lesson", "engram_update_person", "engram_set_trust_tier",
    "engram_set_person_lineage", "engram_add_special_moment", "engram_activate_goal", "engram_deactivate_goal",
    "engram_link_about", "engram_add_edge", "engram_remove_edge", "engram_retype_edge",
    "engram_lesson_register_incident", "engram_register_exemplar", SUMMARIES_WRITE_OP,
})

#: The focus tools the owner runs (unit S-4.2 of #2652, #5449), each op named for its tool, behind their own flag.
FOCUS_WRITE_OPS = frozenset({
    "engram_focus", "engram_unfocus", "engram_focus_save", "engram_focus_load", "engram_focus_swap",
    "engram_focus_delete_set",
})

#: The tools that CREATE a node the owner runs (unit S-4.3 of #2652), each op named for its tool, behind their own
#: flag. A create hands out an id, so a replay of a row with no read-back verdict still answers with its reply.
CREATE_WRITE_OPS = frozenset({"engram_ask", "engram_goal_tension", "engram_add_conjecture", "engram_contradict",
                              "engram_add_axiom", "engram_add_definition", "engram_add_goal", "engram_derive",
                              "engram_add_trust_signal", "engram_add_person", "engram_add_cornerstone",
                              "engram_add_task", "engram_report_feeling", "engram_add_observation",
                              "engram_add_lesson"})

#: The tool ops whose call carries a vector block (`embedding`) and runs under the index-table guard. Every create op
#: does, and the recall-summaries op, which is no create.
VECTOR_WRITE_OPS = frozenset(CREATE_WRITE_OPS) | {SUMMARIES_WRITE_OP}

#: The create ops whose call carries its vectors as `blocks`, one block per role of the rows it can make, and not as
#: one `embedding` block. Each has its own exact wire set, and is refused `embedding`; the others are refused `blocks`.
BLOCKS_WRITE_OPS = frozenset({"engram_add_observation"})

#: The tool ops whose call also carries `server_facts`, a closed block of what the server read about its own process.
#: It is part of the params digest.
FACT_WRITE_OPS = frozenset({"engram_report_feeling"})

#: Every op in the owner's WRITE_METHODS is in exactly one of these two.
RECORDING_OPS = frozenset({
    "use_reward", "fill_embeddings", "publish_prepared_embeddings", "cascade_unblock_start", "cascade_unblock_end",
}) | TOOL_WRITE_OPS | FOCUS_WRITE_OPS | CREATE_WRITE_OPS
OFF_LEDGER_OPS = {
    "advance_moment_cursor": "a compare-and-set: a retry reads the cursor and decides",
    "finish_embedding_regen": "idempotent: a rebuild and a flag write",
    "ensure_setup": "idempotent setup under the owner lock; it takes no request_id",
}


def _whole_reply(response: dict) -> dict:
    return response


#: Each recording op's minimal replayable form. Today's ops replay their whole reply (it carries ids, counts
#: and scores, no node text); an op whose reply carries free text declares a narrower form here.
MINIMAL_FORMS = {op: _whole_reply for op in RECORDING_OPS}


def _tool_write_form(response: dict) -> dict:
    """A tool write's stored form: its reply without any free text (`engram_tool_writes.minimal_form`), and the
    names of the post-commit calls to run again on a replay."""
    import engram_tool_writes  # lazy: that module imports this one
    result = response["result"]
    return {"status": "ok", "result": {
        "tool": result["tool"],
        "form": engram_tool_writes.minimal_form(result["tool"], result["reply"], result.get("trace_index")),
        "post": result["post"],
    }}


MINIMAL_FORMS.update({op: _tool_write_form for op in TOOL_WRITE_OPS | FOCUS_WRITE_OPS | CREATE_WRITE_OPS})

# --- the statements. The ledger columns a guarded op may touch are exactly the ones these name. ------------

LOOKUP_SQL = f"SELECT params_digest, reply, verdict FROM {LEDGER_TABLE} WHERE method = ? AND request_id = ?"
PRESENT_SQL = f"SELECT 1 FROM {LEDGER_TABLE} WHERE method = ? AND request_id = ?"
INSERT_SQL = (f"INSERT INTO {LEDGER_TABLE} (method, request_id, params_digest, reply, verdict, committed_at)"
              " VALUES (?, ?, ?, ?, ?, ?)")
SETTLE_SQL = f"UPDATE {LEDGER_TABLE} SET reply = ?, verdict = ? WHERE method = ? AND request_id = ?"
_GUARDED_READ_COLUMNS = frozenset({"method", "request_id"})
_GUARDED_UPDATE_COLUMNS = frozenset({"reply", "verdict"})


def admits(action_code, arg1, arg2, db_name, trigger_or_view) -> bool:
    """The authorizer shapes a RECORDING op's guard adds to its own allowlist: INSERT into the ledger, UPDATE of
    `reply` / `verdict`, and the reads of the two key columns. Nothing else, and nothing from a trigger.
    The authorizer sees actions, tables and columns, not statement shapes (it admits an UPDATE with no WHERE);
    the trace tests pin the statements."""
    if trigger_or_view is not None or db_name != "main" or arg1 != LEDGER_TABLE:
        return False
    if action_code == sqlite3.SQLITE_INSERT:
        return True
    if action_code == sqlite3.SQLITE_UPDATE:
        return arg2 in _GUARDED_UPDATE_COLUMNS
    if action_code == sqlite3.SQLITE_READ:
        return arg2 in _GUARDED_READ_COLUMNS
    return False


def is_table_missing(exc: BaseException) -> bool:
    """True for exactly SQLite's 'no such table' answer about the ledger table."""
    return isinstance(exc, sqlite3.OperationalError) and str(exc) in (
        f"no such table: {LEDGER_TABLE}", f"no such table: main.{LEDGER_TABLE}")


class Entry(NamedTuple):
    method: str
    request_id: str
    digest: str

    @property
    def key(self) -> tuple:
        # bytes, so every id the owner's one id check accepts (a lone surrogate included) can be bound
        return (self.method, self.request_id.encode("utf-8", "surrogatepass"))


def params_digest(params) -> str:
    return hashlib.sha256(json.dumps(params, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()


def encode_reply(method: str, response: "dict | None") -> "str | None":
    """The stored text of `response`, or None when its minimal form is over the cap. Key order is kept, so a
    replay is byte-equal; the length is that of the canonical form (the same separators and escapes)."""
    if response is None:
        return None
    text = json.dumps(MINIMAL_FORMS[method](response), separators=(",", ":"))
    return text if len(text) <= LEDGER_REPLY_CAP_BYTES else None


def agent_payload(envelope):
    """What the server may render to the agent from an owner envelope: a copy without the replay marks and the
    read-back verdict, at any depth."""
    if isinstance(envelope, dict):
        return {k: agent_payload(v) for k, v in envelope.items() if k not in ("duplicate", "replayed", "verdict")}
    if isinstance(envelope, list):
        return [agent_payload(v) for v in envelope]
    return envelope


# --- retention ----------------------------------------------------------------------------------------

_PRUNE_KEY = ("", b"prune")  # the state row: no write method is named ""


def prune(conn: sqlite3.Connection, now: float) -> "tuple[str, int, int]":
    """Delete rows older than the retention window -> (outcome, rows left, reply bytes left). The caller holds
    the owner lock and no transaction is open. Outcomes: `empty` (nothing to do, nothing written), `pruned`,
    `refused` (more than the window has passed since the last run, by a clock jump or an idle gap: nothing is
    deleted), `held`
    (still inside the window that follows a refusal). After a refusal a whole window must pass before anything
    is deleted, so no row is lost for having been stamped by the old clock. A jump of at most the window is not
    detected and counts as age."""
    count, newest = conn.execute(
        f"SELECT COUNT(*), MAX(committed_at) FROM {LEDGER_TABLE} WHERE method <> ''").fetchone()
    if not count:
        return ("empty", 0, 0)
    conn.execute("BEGIN IMMEDIATE")
    state = conn.execute(f"SELECT committed_at, reply FROM {LEDGER_TABLE} WHERE method = ? AND request_id = ?",
                         _PRUNE_KEY).fetchone()
    last = state[0] if state is not None else newest
    hold_until = json.loads(state[1])["hold_until"] if state is not None else 0.0
    if now - last > LEDGER_RETENTION_SECONDS:
        outcome, hold_until = "refused", now + LEDGER_RETENTION_SECONDS
    elif now < hold_until:
        outcome = "held"
    else:
        outcome, hold_until = "pruned", 0.0
        conn.execute(f"DELETE FROM {LEDGER_TABLE} WHERE method <> '' AND committed_at < ?",
                     (now - LEDGER_RETENTION_SECONDS,))
    conn.execute(f"INSERT OR REPLACE INTO {LEDGER_TABLE} (method, request_id, params_digest, reply, verdict,"
                 " committed_at) VALUES (?, ?, '', ?, '', ?)",
                 (*_PRUNE_KEY, json.dumps({"hold_until": hold_until}), now))
    conn.commit()
    left, size = conn.execute(
        f"SELECT COUNT(*), COALESCE(SUM(LENGTH(reply)), 0) FROM {LEDGER_TABLE} WHERE method <> ''").fetchone()
    return (outcome, left, size)
