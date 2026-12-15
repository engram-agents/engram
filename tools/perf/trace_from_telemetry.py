#!/usr/bin/env python3
"""Generate a synthetic-but-realistic MCP replay trace from a target ENGRAM graph.

Part of the replay-bench harness (blueprint §6, docs/internal/perf/optimization-blueprint.md,
umbrella #1668). Produces a JSONL trace of `{"tool_name": ..., "params": {...},
"ts": ...}` calls that `replay_bench.py` replays against a sandboxed copy of the
same graph.

Call-mix source: the `tool_timing` table of `<data-dir>/tool_timing.db` (schema: id,
timestamp, tool_name, duration_ms, status, turn; `PRAGMA user_version` 1; written by the
server since #2652 unit S-1). This table has NO stored call parameters — it is used ONLY
to derive a realistic call-mix / frequency / rough-ordering distribution across tools.
The old `tool_timing` table inside knowledge.db is never read, not even as a fallback: its rows stop at the
S-1 deploy, so mixing them in would weight the call mix toward pre-S-1 usage (point the tool at an old
snapshot for that history). No rows (file absent, user_version not 1, no matching rows) is not an error:
a warning names the reason and the call mix falls back to uniform.

Param synthesis is a SEPARATE step from tool_timing (since tool_timing carries no
params): real node IDs are sampled from the `nodes` table (id, type columns only)
for ID-taking tools. Free-text query strings are synthesized from a small fixed
set of generic templates.

CONTENT-ANONYMIZATION REQUIREMENT: this module never reads or copies `claim`,
`quoted_text`, `interpretation`, or any other free-text content column into the
trace. Real node IDs are structural identifiers (safe to reuse); real claim/quote
text is never touched. Only `id` and `type` are selected from the `nodes` table.

v1 tool scope (READ_TOOLS below) is deliberately read-only — see
docs/internal/perf/optimization-blueprint.md §1: reads are ~10x the cost of writes in the
current telemetry, so that's where today's perf story lives. Write-tool payload
synthesis (engram_add_observation, engram_derive, ...) is out of scope for v1 —
fabricating a realistic claim/quote is a different, harder problem.
"""

import argparse
import json
import random
import sqlite3
import sys
from pathlib import Path

# The store-path classifier (#3962). Repo-root tools/_owner_read.py is a symlink into src/engram/tools/; the repo
# root (two parents up from tools/perf/) is appended, never inserted at 0 (#2565).
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.append(str(_REPO_ROOT))
from tools import _owner_read as owner_read  # noqa: E402

# The read-heavy tools that are both the actual perf story (per the blueprint's
# telemetry table) and have an honest, content-anonymized synthesis path.
READ_TOOLS = (
    "engram_inspect",
    "engram_query",
    "engram_surface",
    "engram_list",
    "engram_get_subgraph",
)

# Tools whose payload needs a real node_id sampled from the target graph.
NODE_ID_TOOLS = frozenset({"engram_inspect", "engram_get_subgraph"})

# A handful of varied synthetic query strings for query/surface payloads. Plain
# generic phrases — never derived from any real node's claim/quote text.
SYNTHETIC_QUERY_TEMPLATES = (
    "recent observations about testing",
    "derivation confidence calibration",
    "quote verification provenance",
    "memory tier decay behavior",
    "contradiction resolution history",
    "trust pool advisory checks",
    "focus mode node lifecycle",
    "semantic surface daemon latency",
    "recall summary generation",
    "axiom and cornerstone review",
)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    cur = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)
    )
    return cur.fetchone() is not None


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    """Open db_path strictly read-only (mode=ro URI) — this module only ever
    issues SELECTs, but a plain sqlite3.connect() still opens read-write by
    default, which is worth avoiding on principle if --data-dir is ever
    pointed at a live directory rather than the read-only copy this harness
    recommends (see replay_bench.py's _copy_data_dir docstring for the
    parallel caveat on the copy side)."""
    return sqlite3.connect(Path(db_path).absolute().as_uri() + "?mode=ro", uri=True)


_TOOL_TIMING_FILE = "tool_timing.db"
_TOOL_TIMING_USER_VERSION = 1  # the only layout this reader knows (same rule as engram_stats)


def _open_tool_timing_ro(data_dir: Path):
    """Open `<data_dir>/tool_timing.db` strictly read-only; never create it (#5056).

    The same verdicts as `engram_stats._open_tool_timing_ro` on a usable file, an absent file, an unknown
    `user_version` and an unreadable file (that helper reads `core.DATA_DIR` and pulls in the whole server
    stack, so the rule is copied here, not imported; tests/test_trace_from_telemetry_tool_timing_5056.py keeps
    the two in agreement). One deliberate difference: a dangling symlink at the path is refused here (the
    #3962 store-path check, as for knowledge.db), where `engram_stats` calls it absent. Returns `(conn, None)` for a usable file, else `(None, marker)` with
    `marker["file"]` one of `absent`, `unknown_user_version`, `unreadable` and `marker["reason"]` the text
    the warning prints. A path that exists but is not a usable store (FIFO, directory, loop, unsearchable
    parent) is NOT absent: owner_read.StoreUnusable propagates (#3962).
    """
    path = Path(data_dir) / _TOOL_TIMING_FILE
    try:
        owner_read.check_store_path(path)
    except FileNotFoundError:
        return None, {"file": "absent", "reason": f"{_TOOL_TIMING_FILE} is absent"}
    conn = None
    try:
        conn = _connect_ro(path)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == _TOOL_TIMING_USER_VERSION:
            # a version-1 file the writer could not have produced may lack the table or the columns read below
            conn.execute("SELECT timestamp, tool_name FROM tool_timing LIMIT 0")
    except sqlite3.Error as exc:
        if conn is not None:
            conn.close()
        return None, {"file": "unreadable", "reason": f"{_TOOL_TIMING_FILE} is unreadable: {exc}"}
    if version != _TOOL_TIMING_USER_VERSION:
        conn.close()
        return None, {"file": "unknown_user_version",
                      "reason": f"{_TOOL_TIMING_FILE} user_version {version} is not "
                                f"{_TOOL_TIMING_USER_VERSION}"}
    return conn, None


def _load_call_mix(data_dir: Path, tools=READ_TOOLS) -> tuple[list[str], str | None]:
    """Return `(tool_names, reason)`: tool_name values from `<data_dir>/tool_timing.db`, restricted to
    `tools`, ordered by (timestamp, id) to approximate the real call sequence.

    No rows is not an error: an absent file, a `user_version` other than 1, an unreadable file or no
    matching rows gives `([], reason)` and the caller falls back to a uniform distribution. A path that
    exists but is unusable (FIFO, directory, loop, unsearchable parent) is NOT absent:
    owner_read.StoreUnusable propagates (#3962). The old `tool_timing` table in knowledge.db is never read.
    """
    conn, marker = _open_tool_timing_ro(data_dir)
    if conn is None:
        return [], marker["reason"]
    try:
        placeholders = ",".join("?" * len(tools))
        try:
            rows = conn.execute(
                f"SELECT tool_name FROM tool_timing WHERE tool_name IN ({placeholders}) "
                f"ORDER BY timestamp, id",
                list(tools),
            ).fetchall()
        except sqlite3.Error as exc:
            return [], f"{_TOOL_TIMING_FILE} is unreadable: {exc}"
    finally:
        conn.close()
    mix = [row[0] for row in rows]
    return mix, (None if mix else "no matching rows")


def _sample_node_ids(db_path: Path, limit: int = 2000) -> tuple[list[str], list[str]]:
    """Return (all real node ids, distinct node types) from the nodes table.

    Only `id` and `type` columns are read — never claim/quoted_text/interpretation
    (content-anonymization requirement). Returns ([], []) if knowledge.db or the
    nodes table is missing.  An unusable store raises owner_read.StoreUnusable
    (#3962), never the empty answer.
    """
    try:
        owner_read.check_store_path(db_path)
    except FileNotFoundError:
        return [], []
    conn = _connect_ro(db_path)
    try:
        if not _table_exists(conn, "nodes"):
            return [], []
        cur = conn.execute("SELECT id, type FROM nodes LIMIT ?", (int(limit),))
        rows = cur.fetchall()
        ids = [row[0] for row in rows]
        types = sorted({row[1] for row in rows if row[1]})
        return ids, types
    finally:
        conn.close()


def _expand_to_n(seq: list[str], n: int) -> list[str]:
    """Expand/contract a real call-mix sequence to exactly n entries.

    len(seq) >= n: systematic (evenly-spaced) sample, preserving relative order.
    len(seq) <  n: tile the sequence (repeat in order) until length n.

    Deterministic — both branches are pure index arithmetic, no randomness
    involved (an earlier `rng` parameter here was unused and has been removed).
    """
    if not seq:
        return []
    if len(seq) >= n:
        return [seq[int(i * len(seq) / n)] for i in range(n)]
    reps = -(-n // len(seq))  # ceil division
    return (seq * reps)[:n]


def _synthesize_params(tool_name: str, node_ids: list[str], node_types: list[str],
                        rng: random.Random) -> dict:
    if tool_name in NODE_ID_TOOLS:
        return {"node_id": rng.choice(node_ids)}
    if tool_name in ("engram_query", "engram_surface"):
        return {"query": rng.choice(SYNTHETIC_QUERY_TEMPLATES)}
    if tool_name == "engram_list":
        if node_types and rng.random() < 0.5:
            return {"node_type": rng.choice(node_types)}
        return {}
    raise ValueError(f"No param-synthesis rule for tool {tool_name!r}")


def generate_trace(data_dir, out_path, n_calls: int = 300, seed: int | None = None) -> int:
    """Generate a replay trace JSONL at out_path, sampled from data_dir's graph.

    Args:
        data_dir: path to an ENGRAM data dir (knowledge.db for node ids, tool_timing.db for the call mix).
        out_path: destination JSONL path (parent dirs created if needed).
        n_calls: number of calls to write.
        seed: optional RNG seed for reproducible synthesis.

    Returns:
        Number of calls written (== n_calls, unless n_calls <= 0).

    Raises:
        RuntimeError: if the graph has no nodes at all (nothing to sample —
            every in-scope tool needs at least a query template or a node id,
            and node id tools can't run with zero real nodes to draw from; if
            node_ids is empty every remaining tool still works off synthetic
            query templates, so this only fires when node sampling AND the
            remaining non-node-id tool set are both unusable).
    """
    data_dir = Path(data_dir)
    db_path = data_dir / "knowledge.db"
    rng = random.Random(seed)

    node_ids, node_types = _sample_node_ids(db_path)
    call_mix, mix_reason = _load_call_mix(data_dir)

    usable_tools = list(READ_TOOLS)
    if not node_ids:
        usable_tools = [t for t in usable_tools if t not in NODE_ID_TOOLS]
        print(
            f"[trace_from_telemetry] WARNING: no real node ids found in {db_path} "
            f"— dropping {sorted(NODE_ID_TOOLS)} from the call mix.",
            file=sys.stderr,
        )
    # Currently unreachable given today's READ_TOOLS/NODE_ID_TOOLS constants —
    # there are always non-node-id tools (engram_query/engram_surface/
    # engram_list) left in usable_tools even when node_ids is empty and
    # NODE_ID_TOOLS is dropped above. This is a defensive guard against a
    # FUTURE edit to those constants that makes READ_TOOLS all node-id tools,
    # not dead code to delete.
    if not usable_tools:
        raise RuntimeError(
            f"No usable tools remain for {db_path} — graph has no nodes at all."
        )

    call_mix = [t for t in call_mix if t in usable_tools]

    if call_mix:
        sequence = _expand_to_n(call_mix, n_calls)
    else:
        print(
            f"[trace_from_telemetry] WARNING: no tool_timing rows found for "
            f"{sorted(READ_TOOLS)} in {data_dir / _TOOL_TIMING_FILE} "
            f"({mix_reason or 'rows only for tools dropped for lack of node ids'}) — falling back to a uniform "
            f"call mix over {usable_tools}.",
            file=sys.stderr,
        )
        sequence = [rng.choice(usable_tools) for _ in range(max(n_calls, 0))]

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w") as f:
        for i, tool_name in enumerate(sequence):
            params = _synthesize_params(tool_name, node_ids, node_types, rng)
            f.write(json.dumps({"tool_name": tool_name, "params": params, "ts": i}) + "\n")
    return len(sequence)


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(
        description="Generate a synthetic replay trace from an ENGRAM graph's telemetry."
    )
    parser.add_argument("--data-dir", required=True,
                         help="Path to an ENGRAM data dir to sample from: node ids come from its "
                              "knowledge.db, the call mix from its tool_timing.db.")
    parser.add_argument("--out", required=True, help="Output trace.jsonl path.")
    parser.add_argument("--n-calls", type=int, default=300,
                         help="Number of calls to synthesize (default 300).")
    parser.add_argument("--seed", type=int, default=None,
                         help="Optional RNG seed for reproducible synthesis.")
    args = parser.parse_args(argv)

    try:
        n = generate_trace(args.data_dir, args.out, n_calls=args.n_calls, seed=args.seed)
    except owner_read.StoreUnusable as exc:
        # An unusable store must not look like an empty one: no trace is written (#3960 rule).
        print(f"[trace_from_telemetry] {exc}", file=sys.stderr)
        raise SystemExit(1)
    print(f"[trace_from_telemetry] Wrote {n} calls to {args.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
