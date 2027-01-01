#!/usr/bin/env python3
"""cohort_dispatch.py — Batch-summary cohort orchestration for the sleep cycle.

Five subcommands drive the mechanical pipeline for batch-summary cohort
orchestration:

  prepare         Sample/chunk a cohort into per-chunk payload files.
  verify-in       Pre-flight integrity checks on a cohort before dispatch.
  validate        Validate per-chunk agent output; split clean vs failures.
                  Exit 0 = final_payload.json written (no failures; ids the
                  fairy returned that were never sent are discarded and listed
                  as `unexpected` in the summary + stderr, never retried).
                  Exit 1 = retry_payload.json written with previous_error
                  fields for the retry fairy (holds only the failures).
                  Exit 2 = pipeline/validate error: neither file is written.
                  A final/retry file present after validate was always written
                  by THIS run (stale copies are deleted at the start).
  incorporate     Merge retry fairy output → final_payload.json.
                  When still_failing is non-empty: writes retry_payload.json
                  (same schema as validate's, for the next retry round).
                  When still_failing is empty: DELETES retry_payload.json so
                  the retry loop exits on [ -f retry_payload.json ].
                  Also writes unfixable.json + increments attempt_count.
  incorporate-retry  Alias for incorporate (backward compat).

Architecture rationale (Lei 2026-05-27):
  - Validation failures are retried by re-dispatching a fairy, NOT by
    mechanical script fixes. Quality of recall_summary / recall_keywords
    is critical because they surface in recall_surface and many node-rendering
    tools. One extra batch round is a reasonable price for quality.
  - This script does NOT modify LLM output. It validates, packages retry
    context, and packages the final payload. All content modification is
    done by the LLM (initial fairy or retry fairy).
  - Fairies receive a short dispatch prompt naming input/output file paths;
    they Read the payload file and Write the output file. No inline payload
    embedding in the prompt.

Empirical basis: N=15 worst-case batch at 37K tokens / 1 sub-agent turn
produces summaries with cosine similarity within in-sample variance of the
serial-pattern ground truth (mean Δ cosine = +0.043, pooled stdev = 0.118).
Token reduction vs serial: ~95% for a 50-node / 4-chunk cohort.

Usage:
    python -m tools.cohort_dispatch prepare --ids <comma-sep-ids> --out <dir>
    python -m tools.cohort_dispatch prepare --ids-file <path> --out <dir> [--chunk-size 15]
    python -m tools.cohort_dispatch verify-in --out <dir>
    python -m tools.cohort_dispatch validate --out <dir>
    python -m tools.cohort_dispatch incorporate --retry-output <path> --out <dir>
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import sqlite3
import sys
import textwrap
import traceback
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Locate SSoT modules — support both "run as module" and direct invocation
# ---------------------------------------------------------------------------

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.recall_summary_validator import validate_summary_entry  # noqa: E402
from tools.recall_summary_payload import PayloadBuilder  # noqa: E402
from tools import _owner_read as owner_read  # noqa: E402
# (recall_summary_prompts TYPE_GUIDANCE/KEYWORD_GUIDANCE no longer needed in
# dispatch prompts — guidance now lives exclusively in the fairy's agent spec)

# ---------------------------------------------------------------------------
# The store path has ONE definition: the shared owner-read helper's ENGRAM_HOME
# resolution (U14, #3862). `--db` overrides it; there is no module-level default
# to go stale, because the home is resolved when the parser is built.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Node fields fetched from SQLite (read-only)
# ---------------------------------------------------------------------------

# recall_summary added (#1952 PR3): the cohort now includes needs_tightening
# nodes (an existing over-limit summary flagged for review), not just
# summary-absent stragglers — the fairy needs to SEE the existing summary to
# tighten it rather than regenerate blind. See _build_payload_entry below.
# ONE column tuple builds both the SELECT list and the positional-to-dict mapping: the owner returns
# rows as positional lists, so the two must never disagree (U14, #3862).
# status / resolved_by added (#5510): the payload tells the fairy a node's outcome and what resolved it.
_NODE_FIELDS = (
    "id", "type", "claim", "quoted_text", "interpretation", "recall_summary",
    "predicted_event", "resolution_timeframe", "status", "resolved_by",
)
_NODE_COLUMNS = ", ".join(_NODE_FIELDS)

# The one statement `_fetch_nodes` sends: the registry's admitted variable-list form (R7), the id list as
# ONE json parameter. Registered under the site `tools/cohort_dispatch.py:_fetch_nodes`; the text is pinned
# byte for byte in tests/test_cohort_owner_read_3862.py. No per-id placeholder, so no 999-variable ceiling.
# A plain literal (the read-template scanner resolves literals, not f-strings); the import-time check below
# is what keeps its SELECT list and `_NODE_FIELDS` from ever disagreeing.
_FETCH_NODES_SQL = (
    "SELECT id, type, claim, quoted_text, interpretation, recall_summary, predicted_event, "
    "resolution_timeframe, status, resolved_by FROM nodes WHERE id IN (SELECT value FROM json_each(?))"
)
if _FETCH_NODES_SQL != f"SELECT {_NODE_COLUMNS} FROM nodes WHERE id IN (SELECT value FROM json_each(?))":
    raise RuntimeError("cohort_dispatch: _FETCH_NODES_SQL and _NODE_FIELDS disagree")

# The statuses that record an OUTCOME (#5510): a node in one of these was settled by another node, and its
# summary must say so. ONE definition, in step with the engine's VALID_PREDICTION_OUTCOMES and
# VALID_CONJECTURE_OUTCOMES (src/engram/engram_revision.py) plus resolved / partially_resolved for
# questions and contradictions; a test compares this set with those, because the tool must not import the
# engine at run time.
_OUTCOME_STATUSES = frozenset({
    "resolved", "partially_resolved", "confirmed", "partially_confirmed",
    "refuted", "partially_refuted", "supported", "inconclusive",
})

# --- owner read (#3862) ------------------------------------------------------
OWNER_FLAG_KEY = "cohort_dispatch_reads_via_owner"


class CohortOwnerReadError(RuntimeError):
    """The owner could not give the cohort's rows (flag ON). Raised instead of returning an empty or short
    list: `_fetch_nodes` skips missing ids silently, so an empty answer would read downstream as "these
    nodes do not exist" and the cohort would shrink without an error (the #3045 silent-drop class)."""


def _owner_spec() -> "owner_read.OwnerReadSpec":
    return owner_read.OwnerReadSpec(
        flag_key=OWNER_FLAG_KEY,
        error_cls=CohortOwnerReadError,
        home=owner_read.engram_home(),
        never_empty="Not answering from an empty list: that would read as 'these nodes do not exist'.",
    )


class ForeignOwnedFileError(RuntimeError):
    """Raised when a scratch file communicated between steps is owned by a
    different uid than the current process.

    On a host shared with other agents, a fixed/predictable scratch path (bare
    `/tmp/<generic-name>`) can be written by one agent, denied to a second
    (mode 644 -> write forbidden, read permitted), and then silently *read*
    by that second agent -- feeding one agent's node-ID cohort into another
    agent's dispatch with no error at all (see #2075). Refusing to read a
    file this process does not own converts that silent cross-agent read
    into a loud, immediate failure instead.
    """


def _check_file_owner(path: Path) -> None:
    """Fail loudly if `path` is not owned by the current process's uid.

    Only meaningful on POSIX; `os.stat` is unavailable/meaningless on
    platforms without a uid concept (e.g. Windows), so the check is skipped
    there rather than raising a spurious error. NOTE (#2110 review): this
    skip fails OPEN on such platforms — acceptable only because no Windows
    install path exists today (Linux/macOS matrix); revisit toward
    fail-closed if that ever changes.
    """
    if not hasattr(os, "getuid"):
        return
    st = os.stat(path)
    file_uid = st.st_uid
    my_uid = os.getuid()
    if file_uid != my_uid:
        raise ForeignOwnedFileError(
            f"refusing to read {path}: owned by uid {file_uid}, "
            f"this process is uid {my_uid}. This looks like a shared-/tmp "
            f"scratch-filename collision with another agent (see #2075) -- "
            f"the file may contain another agent's data, not yours. "
            f"Use a per-agent path under $ENGRAM_HOME/tmp/ (default $HOME/.engram/tmp/) instead of a "
            f"shared, predictable /tmp path."
        )


def _check_owner_rows(spec: "owner_read.OwnerReadSpec", rows: list, node_ids: list[str]) -> None:
    """The owner's rows are positional lists whose cells the client has checked only as scalars; this query's
    schema is checked HERE, because `dict(zip(...))` would silently truncate a short row and a row of nulls
    would read as "no such node". A row is: exactly len(_NODE_FIELDS) cells, a string id that was asked for,
    a string type, and every other cell a string or null. Anything else raises: a malformed answer is an
    error, never a manufactured missing-node result."""
    wanted = set(node_ids)
    for row in rows:
        ok = (
            isinstance(row, (list, tuple))
            and len(row) == len(_NODE_FIELDS)
            and isinstance(row[0], str) and row[0] in wanted
            and isinstance(row[1], str)
            and all(c is None or isinstance(c, str) for c in row[2:])
        )
        if not ok:
            raise CohortOwnerReadError(
                "the engramd owner answered a row that does not match the node schema "
                f"({len(_NODE_FIELDS)} text cells, an id that was asked for); retry once the owner is "
                f"healthy, or set engramd.{spec.flag_key} to false to read the store directly. {spec.never_empty}"
            )


def _owner_applies(db_path: Path) -> bool:
    """True iff the owner flag is ON and `db_path` is THIS home's store."""
    return owner_read.flag_applies(_owner_spec(), db_path)


def _fetch_nodes(db_path: Path, node_ids: list[str], use_owner: bool | None = None) -> list[dict]:
    """Read node content from ENGRAM SQLite. Read-only (the direct path opens mode=ro).

    Behind engramd.cohort_dispatch_reads_via_owner (default OFF) the read goes to the engramd owner when
    `db_path` is this home's store. Flag ON and the owner down, refusing or answering malformed RAISES
    CohortOwnerReadError: never `[]`, never a partial list, never a direct fallback.

    `use_owner`: None (default) reads the flag here, once. A caller that has already decided (verify-in
    needs the answer for its own db_path.exists() precondition) passes that decision so the flag is read
    ONCE per run (#3871); then this function does not read it. The caller already decided, via
    `owner_read.flag_applies` (which also applies the this-home's-store rule): never pass a value computed
    any other way."""
    spec = _owner_spec()
    if use_owner is None:
        use_owner = owner_read.flag_applies(spec, db_path)
    if use_owner:
        owner_read.ping(spec)  # the owner's answer replaces the db_path.exists() precondition
    # Flag OFF: `open_reader` runs `check_store_path` first (#3960); nothing happens in between.
    conn = owner_read.open_reader(spec, db_path, use_owner)
    try:
        rows = conn.execute(_FETCH_NODES_SQL, (json.dumps(node_ids),)).fetchall()
    finally:
        conn.close()
    if use_owner:
        _check_owner_rows(spec, rows, node_ids)
    by_id = {r[0]: dict(zip(_NODE_FIELDS, r)) for r in rows}
    # Return in the same order as input IDs; skip silently if not found
    return [by_id[nid] for nid in node_ids if nid in by_id]


# Safely-degrading type map for claim fallback (#1966): some node types store
# their real content in a different column than `claim` — predictions predate
# the claim-keyed convention the rest of the graph uses, and store their
# content in `predicted_event` instead. "Safely-degrading" (not
# "property-based" — a type absent from this map degrades to the pre-#1966
# behavior, an empty claim, rather than being resolved from some inferred
# property): extend this map for future types with the same shape; never
# special-case a type inline in _resolve_claim itself.
#
# Upstream coupling, worth stating explicitly: this map's completeness
# depends on the sleep skill's cohort-selection filter (`type != 'evidence'`,
# engram-sleep Step 5) already excluding evidence nodes before a payload
# entry is ever built — evidence nodes are legitimately claim-less by design
# and are not, and must not become, an entry in this map. If that filter is
# ever rewritten to be property-based (selecting on claim-emptiness rather
# than an enumerated type list), it must not key on "claim is empty" alone —
# that would re-admit evidence nodes into the cohort with no real content to
# summarize, the opposite of what #1966 fixes for predictions.
_CLAIM_FALLBACK_FIELD = {"prediction": "predicted_event"}


def _resolve_claim(node: dict) -> str:
    """Resolve the claim-equivalent text for a payload entry (#1966).

    Prefers `claim`. Falls back to a per-type alternate field (see
    _CLAIM_FALLBACK_FIELD) only when `claim` is empty/NULL and the node's
    type has a known fallback mapping. A type with no fallback mapping and
    an empty claim returns "" exactly as before — the required-fields check
    in cmd_verify_in is what should catch a genuinely claim-less node; this
    function must not silently invent content for a type nobody has mapped.

    When a fallback fires and the node carries `resolution_timeframe`
    (predictions only, today), the timeframe is appended to the resolved
    text — "predicted X, resolves by DATE" is exactly the recall-scent a
    summary should carry as the resolution window approaches (Kepler,
    engram-alpha#2226 comment). This folds the timeframe into the claim text
    rather than adding a separate payload field, since the summary fairy
    already just reads `claim` and needs no change to pick this up.
    """
    claim = node.get("claim") or ""
    if claim:
        return claim
    fallback_field = _CLAIM_FALLBACK_FIELD.get(node.get("type"))
    if not fallback_field:
        return ""
    fallback_value = node.get(fallback_field) or ""
    if not fallback_value:
        return ""
    timeframe = node.get("resolution_timeframe")
    if timeframe:
        return f"{fallback_value} (resolves by {timeframe})"
    return fallback_value


def _build_payload_entry(node: dict, resolver: Optional[dict] = None) -> dict:
    """Build one payload entry, signaling review-mode vs author-mode (#1952 PR3).

    recall_keywords is never included — the fairy always generates fresh
    keywords regardless of cohort reason.

    recall_summary is included ONLY when the node already has one (a
    needs_tightening node: an existing over-limit summary flagged for
    review). Its presence in the payload IS the signal to the fairy: TIGHTEN
    this existing summary rather than author a fresh one from scratch (see
    the fairy's agent spec, "Reviewing vs authoring"). A legacy-straggler /
    summary_missing node (recall_summary IS NULL) gets no recall_summary key
    at all — author-mode, same as pre-#1952-PR3 behavior.

    Outcome (#5510): when the node's stored `status` is one of `_OUTCOME_STATUSES`, the entry also carries
    `status` (as stored) and, when `resolver` (the row of the node named in `nodes.resolved_by`) is given,
    `resolved_by` = {"id", "type", "text"}: `text` is the resolver's recall_summary if it has one, else its
    claim-equivalent text. Any other node gets exactly the entry it always got. Pure: reads its arguments only.
    """
    entry: dict = {
        "id": node["id"],
        "type": node["type"],
        "claim": _resolve_claim(node),
    }
    if node.get("quoted_text"):
        entry["quoted_text"] = node["quoted_text"]
    if node.get("interpretation"):
        entry["interpretation"] = node["interpretation"]
    if node.get("recall_summary"):
        entry["recall_summary"] = node["recall_summary"]
    if node.get("status") in _OUTCOME_STATUSES:
        entry["status"] = node["status"]
        if resolver is not None:
            entry["resolved_by"] = {
                "id": resolver["id"],
                "type": resolver["type"],
                "text": resolver.get("recall_summary") or _resolve_claim(resolver),
            }
    return entry


# ---------------------------------------------------------------------------
# Prompt builder
# ---------------------------------------------------------------------------


def _build_initial_prompt(
    payload_path: str,
    output_path: str,
    *,
    fresh_total: int | None = None,
    backfill_matched: int | None = None,
    backfill_taken: int | None = None,
) -> str:
    """Build the short dispatch prompt for a fresh batch-summary-fairy.

    The prompt names the input payload file to Read and the output file to
    Write. Per-type guidance, summary rules, keyword rules, and output schema
    live in the fairy's agent spec (engram-batch-summary-fairy.md) — this
    prompt does NOT duplicate them.

    When all three stats params are provided (non-None), a ## Cohort context
    block is appended showing fresh_total, backfill_matched, and backfill_taken,
    making the cap-binding status visible at dispatch time (engram-alpha#2981).
    When any is None the block is omitted — callers that don't pass stats get
    the old prompt unchanged (backward-compat).

    Size: ≤1000 chars regardless of cohort/payload size (no inline payload).
    """
    base = textwrap.dedent(f"""\
        You are dispatched as `engram-batch-summary-fairy`.

        1. Read your input payload from: {payload_path}
        2. Follow all rules in your agent spec (engram-batch-summary-fairy.md) to generate
           recall_summary + recall_keywords for each node in the payload.
        3. Write your output JSON to: {output_path}

        The output must be a single JSON object: {{"items": [...]}}
        Write it to the output path above. Return a brief confirmation naming
        both paths when done.
    """)
    if fresh_total is None or backfill_matched is None or backfill_taken is None:
        return base
    return textwrap.dedent(f"""\
        You are dispatched as `engram-batch-summary-fairy`.

        1. Read your input payload from: {payload_path}
        2. Follow all rules in your agent spec (engram-batch-summary-fairy.md) to generate
           recall_summary + recall_keywords for each node in the payload.
        3. Write your output JSON to: {output_path}

        The output must be a single JSON object: {{"items": [...]}}
        Write it to the output path above.

        ## Cohort context (for your awareness — no action required)
        - Today's new nodes (fresh, since last sleep): {fresh_total}
        - Backfill pool (matched in backlog query): {backfill_matched}
        - Backfill taken (capped at 60): {backfill_taken}

        Return a brief confirmation naming both paths when done.
    """)


def _build_retry_prompt(
    retry_payload_path: str,
    output_path: str,
    failures: list[dict],
) -> str:
    """Build the short dispatch prompt for a retry batch-summary-fairy.

    The prompt names the retry payload file to Read (contains only the failed
    nodes) and the output file to Write. Per-type guidance + rules live in the
    fairy's agent spec. The failure context (node IDs + errors) is included
    inline so the fairy knows what to avoid.

    Each entry in `failures` has: node_id, error (str), previous_error (str, optional).
    Size: short stub + failure list, still much smaller than the old inline-payload prompt.
    """
    n = len(failures)
    failure_lines = []
    for f in failures:
        error_text = f.get("previous_error") or f.get("error", "unknown error")
        failure_lines.append(
            f"- node_id: {f['node_id']}\n"
            f"  previous_error: {error_text}"
        )
    failure_block = "\n\n".join(failure_lines)

    return textwrap.dedent(f"""\
        You are dispatched as `engram-batch-summary-fairy` on a RETRY pass.

        The previous attempt produced output that failed validation for {n} node(s).
        Regenerate ONLY those nodes, avoiding the cited errors.

        ## Previous attempt failures

        {failure_block}

        ## Instructions

        1. Read the retry payload from: {retry_payload_path}
           (Contains only the failed nodes, each with a `previous_error` field showing what to avoid.)
        2. Follow all rules in your agent spec (engram-batch-summary-fairy.md) to regenerate
           recall_summary + recall_keywords for each node, avoiding the previous errors.
        3. Write your output JSON to: {output_path}

        The output must be a single JSON object: {{"items": [...]}} with only the {n} retried entries.
        Write it to the output path above. Return a brief confirmation naming both paths when done.
    """)


# ---------------------------------------------------------------------------
# Subcommand: prepare
# ---------------------------------------------------------------------------


def cmd_prepare(args: argparse.Namespace) -> int:
    """Sample/chunk a cohort; write per-chunk payload files.

    Outputs to stdout a JSON manifest listing chunk directories.
    No prompt.md is written — the dispatcher constructs the short prompt inline
    at dispatch time using paths from the manifest.
    Exit code: 0.

    Optional --fresh-total N / --backfill-total M (mechanical truncation gate):
    the caller (typically the engram-sleep skill) may pass the raw node counts
    from the two engram_list queries that built the cohort. Both must be
    provided together; once the id list is resolved (post-dedup), if
    len(ids) != N + M, prepare fails loudly instead of silently chunking a
    truncated cohort. Omitting both leaves behavior byte-identical to before
    these flags existed. On mismatch, nothing is written (no chunk dirs, no
    payload files, no manifest.json).

    --fresh-total 0 --backfill-total 0 with an empty id list is the proven-zero
    path: both populations are confirmed empty, so prepare exits 0 with an
    empty_cohort: true manifest rather than the usual "no node IDs" error.

    Optional --expect-total N (consistency check): when ALL THREE of
    --fresh-total, --backfill-total, and --expect-total are given, prepare
    verifies that --expect-total equals fresh + min(backfill, 60). A mismatch
    exits 2 immediately so a caller that pre-computes the capped total cannot
    silently disagree with the raw counts. Omit --expect-total to skip this
    check.
    """
    # Resolve node IDs
    node_ids: list[str]
    if args.ids is not None:
        # `--ids ""` is an explicit "empty list" signal, not a fall-through to
        # stdin.  Check `is not None` rather than truthiness so a caller that
        # passes an empty string is not silently redirected to stdin.
        node_ids = [i.strip() for i in args.ids.split(",") if i.strip()]
    elif args.ids_file:
        ids_path = Path(args.ids_file)
        # Guard against a shared/predictable scratch path silently handing
        # us another agent's cohort (#2075) -- refuse a foreign-owned file
        # rather than reading it.
        _check_file_owner(ids_path)
        node_ids = [ln.strip() for ln in ids_path.read_text().splitlines() if ln.strip()]
    else:
        # Read from stdin
        node_ids = [ln.strip() for ln in sys.stdin.read().splitlines() if ln.strip()]

    # Pair gate: --fresh-total and --backfill-total must be provided together.
    if (args.fresh_total is None) != (args.backfill_total is None):
        present = "--fresh-total" if args.fresh_total is not None else "--backfill-total"
        missing = "--backfill-total" if args.fresh_total is not None else "--fresh-total"
        print(
            f"error: {present} requires {missing} — "
            "both population counts must be provided together",
            file=sys.stderr,
        )
        return 2
    if args.expect_total is not None and args.fresh_total is None:
        print(
            "error: --expect-total requires --fresh-total and --backfill-total",
            file=sys.stderr,
        )
        return 2

    # Proven-zero path: --fresh-total 0 --backfill-total 0 with genuinely
    # empty IDs is a confirmed empty cohort, not an error — the caller
    # verified both populations are empty. Emit a marker manifest and exit 0.
    if (
        args.fresh_total is not None
        and args.backfill_total is not None
        and args.fresh_total == 0
        and args.backfill_total == 0
        and not node_ids
    ):
        # Consistency check applies even on the skip path.
        if args.expect_total is not None and args.expect_total != 0:
            print(
                f"error: --expect-total {args.expect_total} disagrees with "
                f"computed total 0 (fresh=0 + min(backfill=0, 60))",
                file=sys.stderr,
            )
            return 2
        out_dir = Path(args.out)
        out_dir.mkdir(parents=True, exist_ok=True)
        manifest = {
            "empty_cohort": True,
            "total_nodes": 0,
            "total_chunks": 0,
            "chunk_size": args.chunk_size,
            "out_dir": str(out_dir),
            "attempt_count": 0,
            "fresh_total": args.fresh_total,          # 0 on this path
            "backfill_total": args.backfill_total,    # 0 on this path
            "backfill_taken": (
                None
                if args.backfill_total is None
                else min(args.backfill_total, 60)
            ),
            "chunks": [],
        }
        manifest_path = out_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2))
        print(json.dumps(manifest, indent=2))
        return 0

    if not node_ids:
        print("error: no node IDs provided (use --ids, --ids-file, or stdin)", file=sys.stderr)
        return 1

    # Dedup while preserving order; warn so the caller knows input was noisy.
    deduped = list(dict.fromkeys(node_ids))
    if len(deduped) < len(node_ids):
        dupes = len(node_ids) - len(deduped)
        print(
            f"warning: {dupes} duplicate ID(s) removed from input list "
            f"({len(deduped)} unique IDs will be processed)",
            file=sys.stderr,
        )
    node_ids = deduped

    # Mechanical truncation gate: fail loudly if the id list doesn't match
    # the expected total when both population counts are provided.
    # Checked here — post-dedup, the earliest point at which "the final id
    # list" actually exists — and BEFORE any DB fetch or filesystem write, so
    # a mismatch leaves nothing behind to clean up.
    # The backfill half is capped at 60 before IDs are collected, so compare
    # against the capped total (fresh + min(backfill, 60)) — not the raw sum.
    if (
        args.fresh_total is not None
        and args.backfill_total is not None
        and len(node_ids) != args.fresh_total + min(args.backfill_total, 60)
    ):
        received = len(node_ids)
        expected = args.fresh_total + min(args.backfill_total, 60)
        message = (
            f"received {received} id(s) but expected {expected}"
            f" (--fresh-total {args.fresh_total}"
            f" + min(--backfill-total {args.backfill_total}, 60))"
        )
        if received == 100 and expected > received:
            message += (
                ". Received count is exactly 100 -- the most likely cause is "
                "an engram_list call that omitted `unlimited: true` and "
                "silently truncated at its default limit of 100. Re-run "
                "engram_list with unlimited: true and pass the raw counts as "
                "--fresh-total and --backfill-total."
            )
        result = {
            "passed": False,
            "error_count": 1,
            "errors": [
                {
                    "chunk": "all",
                    "check": "population_total",
                    "error": message,
                    "received": received,
                    "expected": expected,
                }
            ],
        }
        print(json.dumps(result, indent=2))
        return 1

    # Consistency check: when --expect-total is also provided, verify it
    # agrees with fresh + min(backfill, 60). A disagreement means the caller's
    # pre-computed capped total is out of sync with the raw counts — exit 2
    # loudly rather than silently proceeding with a mismatched expectation.
    if (
        args.fresh_total is not None
        and args.backfill_total is not None
        and args.expect_total is not None
    ):
        capped = args.fresh_total + min(args.backfill_total, 60)
        if args.expect_total != capped:
            print(
                f"error: --expect-total {args.expect_total} disagrees with "
                f"computed total {capped} "
                f"(fresh={args.fresh_total} + min(backfill={args.backfill_total}, 60))",
                file=sys.stderr,
            )
            return 2

    db_path = Path(args.db)
    try:
        # The owner flag is read ONCE per run (#3871): decided here, passed to both fetches.
        use_owner = _owner_applies(db_path)
        nodes = _fetch_nodes(db_path, node_ids, use_owner=use_owner)
        # Outcome nodes (#5510): the nodes that resolved them come from a second call of the same read.
        resolver_ids = list(dict.fromkeys(
            n["resolved_by"] for n in nodes
            if n.get("status") in _OUTCOME_STATUSES and n.get("resolved_by")
        ))
        resolvers = (
            {r["id"]: r for r in _fetch_nodes(db_path, resolver_ids, use_owner=use_owner)}
            if resolver_ids else {}
        )
    except (FileNotFoundError, owner_read.StoreUnusable) as exc:
        # No traceback (#3960). 1 is prepare's error code here (no artifact is written before this point).
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except sqlite3.Error as exc:
        # #3963: a regular file that is not a usable store (text file, no `nodes` table, mode 000) passes
        # `check_store_path` and fails inside SQLite. One named line, no traceback, no artifact written.
        print(f"error: cannot read the store {db_path}: {exc}", file=sys.stderr)
        return 1

    if not nodes:
        print(f"error: none of the requested nodes found in {db_path}", file=sys.stderr)
        return 1

    missing = [nid for nid in node_ids if not any(n["id"] == nid for n in nodes)]
    if missing:
        print(f"warning: {len(missing)} node(s) not found in DB: {missing[:5]}", file=sys.stderr)

    # An outcome node whose resolver cannot be named keeps its status but gets no resolved_by: say so, once.
    unresolved = [
        n["id"] for n in nodes
        if n.get("status") in _OUTCOME_STATUSES and n.get("resolved_by") not in resolvers
    ]
    if unresolved:
        print(
            f"warning: {len(unresolved)} outcome node(s) have no resolver to name (resolved_by is NULL or "
            f"names a node that is not in the store); sent with status only: {unresolved}",
            file=sys.stderr,
        )

    chunk_size: int = args.chunk_size
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    chunks: list[list[dict]] = []
    for i in range(0, len(nodes), chunk_size):
        chunks.append(nodes[i : i + chunk_size])

    manifest_chunks = []
    for idx, chunk in enumerate(chunks):
        chunk_dir = out_dir / f"chunk-{idx}"
        chunk_dir.mkdir(parents=True, exist_ok=True)

        payload = [_build_payload_entry(n, resolvers.get(n.get("resolved_by"))) for n in chunk]

        (chunk_dir / "payload.json").write_text(
            json.dumps(payload, indent=2, ensure_ascii=False)
        )

        manifest_chunks.append({
            "chunk_index": idx,
            "node_count": len(chunk),
            "node_ids": [n["id"] for n in chunk],
            "chunk_dir": str(chunk_dir),
            "payload_path": str(chunk_dir / "payload.json"),
        })

    manifest = {
        "total_nodes": len(nodes),
        "total_chunks": len(chunks),
        "chunk_size": chunk_size,
        "out_dir": str(out_dir),
        "attempt_count": 0,
        "fresh_total": args.fresh_total,          # None when --fresh-total not passed
        "backfill_total": args.backfill_total,    # None when --backfill-total not passed
        "backfill_taken": (
            None
            if args.backfill_total is None
            else min(args.backfill_total, 60)
        ),
        "chunks": manifest_chunks,
    }
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2))

    # Print manifest to stdout so parent agent can read it
    print(json.dumps(manifest, indent=2))
    return 0


# ---------------------------------------------------------------------------
# Subcommand: verify-in
# ---------------------------------------------------------------------------

_VERIFY_REQUIRED_FIELDS = ("id", "type", "claim")
_VERIFY_MAX_CHUNK_SIZE = 15


def cmd_verify_in(args: argparse.Namespace) -> int:
    """Pre-flight integrity checks on a cohort before dispatch.

    For each chunk's payload.json:
      1. Valid JSON.
      2. Every entry has required fields: id (str), type (str), claim (str).
      3. Every id resolves to a current DB row whose claim matches the payload
         (race-window check — guards against node retraction between cohort
         selection and dispatch).
      4. No duplicate IDs within a chunk OR across chunks.
      5. Chunk size <= 15.

    Exit codes:
      0 — all checks pass
      1 — one or more checks failed (structured JSON error to stdout)
      2 — missing cohort dir or manifest

    Known limitations:
        - Whitespace normalization: only strips leading/trailing whitespace.
          A node's claim re-saved with internal whitespace normalization
          (collapsed newlines/double-spaces) fires a false-positive
          integrity-check failure. Operator regenerates the cohort to recover.
        - Race window: integrity check is at verify-in time; fairy dispatch
          fires later. A retraction in the verify-in → dispatch window is
          still possible. Window is narrower than pre-verify-in but non-zero.
    """
    out_dir = Path(args.out)
    if not out_dir.exists():
        print(f"error: output directory not found: {out_dir}", file=sys.stderr)
        return 2

    manifest_path = out_dir / "manifest.json"
    if not manifest_path.exists():
        print(f"error: manifest.json not found at {manifest_path}", file=sys.stderr)
        return 2

    manifest = json.loads(manifest_path.read_text())
    db_path = Path(args.db)

    errors: list[dict] = []
    all_ids_seen: dict[str, str] = {}  # id -> "chunk-N" where first seen

    for chunk_meta in manifest["chunks"]:
        chunk_idx = chunk_meta["chunk_index"]
        chunk_label = f"chunk-{chunk_idx}"
        payload_path = Path(chunk_meta["payload_path"])

        # Check 1: valid JSON
        if not payload_path.exists():
            errors.append({
                "chunk": chunk_label,
                "check": "json_valid",
                "error": f"payload.json not found at {payload_path}",
            })
            continue

        try:
            entries = json.loads(payload_path.read_text())
        except json.JSONDecodeError as exc:
            errors.append({
                "chunk": chunk_label,
                "check": "json_valid",
                "error": f"payload.json is not valid JSON: {exc}",
            })
            continue

        if not isinstance(entries, list):
            errors.append({
                "chunk": chunk_label,
                "check": "json_valid",
                "error": f"payload.json must be a JSON array, got {type(entries).__name__}",
            })
            continue

        # Check 5: chunk size
        if len(entries) > _VERIFY_MAX_CHUNK_SIZE:
            errors.append({
                "chunk": chunk_label,
                "check": "chunk_size",
                "error": (
                    f"chunk has {len(entries)} entries, exceeds max "
                    f"{_VERIFY_MAX_CHUNK_SIZE}"
                ),
                "got": len(entries),
                "max": _VERIFY_MAX_CHUNK_SIZE,
            })

        for entry_idx, entry in enumerate(entries):
            entry_label = f"{chunk_label}/entry[{entry_idx}]"

            # Check 2: required fields. This must NOT gate id-registration
            # below (#1966): a required-fields failure on e.g. 'claim' used
            # to silently starve the content-integrity check (Check 3) of
            # this node's id via a for/else construct, which then made the
            # content-integrity check misreport a node that was never looked
            # up as "not found in DB — may have been retracted". Registration
            # and required-fields validation are now independent passes.
            for field in _VERIFY_REQUIRED_FIELDS:
                if field not in entry or not isinstance(entry[field], str) or not entry[field].strip():
                    errors.append({
                        "chunk": chunk_label,
                        "check": "required_fields",
                        "error": (
                            f"{entry_label} missing or empty required field: '{field}'"
                        ),
                        "field": field,
                        "entry_index": entry_idx,
                    })
                    break

            # Check 4: no duplicate IDs across chunks. Registration is
            # unconditional on the entry carrying a usable id string —
            # independent of whether required_fields (above) passed.
            entry_id = entry.get("id")
            if isinstance(entry_id, str) and entry_id.strip():
                if entry_id in all_ids_seen:
                    errors.append({
                        "chunk": chunk_label,
                        "check": "no_duplicates",
                        "error": (
                            f"duplicate id '{entry_id}' in {chunk_label} also seen in "
                            f"{all_ids_seen[entry_id]}"
                        ),
                        "node_id": entry_id,
                        "first_seen_in": all_ids_seen[entry_id],
                    })
                else:
                    all_ids_seen[entry_id] = chunk_label

    # Check 4b: intra-chunk duplicates — targeted per-chunk pass to complement the
    # cross-chunk pass above (which catches the first occurrence in a different chunk
    # but cannot flag duplicates that appear twice within the same chunk).
    for chunk_meta in manifest["chunks"]:
        chunk_idx = chunk_meta["chunk_index"]
        chunk_label = f"chunk-{chunk_idx}"
        payload_path = Path(chunk_meta["payload_path"])
        if not payload_path.exists():
            continue
        try:
            entries = json.loads(payload_path.read_text())
        except json.JSONDecodeError:
            continue
        if not isinstance(entries, list):
            continue
        seen_in_chunk: set[str] = set()
        for entry_idx, entry in enumerate(entries):
            if not isinstance(entry, dict) or "id" not in entry:
                continue
            nid = entry["id"]
            if nid in seen_in_chunk:
                # Only add if not already reported from the cross-chunk pass
                already_reported = any(
                    e.get("check") == "no_duplicates" and e.get("node_id") == nid
                    for e in errors
                )
                if not already_reported:
                    errors.append({
                        "chunk": chunk_label,
                        "check": "no_duplicates",
                        "error": (
                            f"duplicate id '{nid}' appears more than once within {chunk_label}"
                        ),
                        "node_id": nid,
                    })
            else:
                seen_in_chunk.add(nid)

    # Check 3: content integrity — every id resolves to a DB row with matching claim
    # With the owner flag ON the owner's answer replaces the db_path.exists() precondition.
    owner_serves = bool(all_ids_seen) and _owner_applies(db_path)
    store_present = owner_serves
    if all_ids_seen and not owner_serves:
        try:
            # Kept here: the not-found skip warning and the db_access error are decided on this one result.
            owner_read.check_store_path(db_path)
            store_present = True
        except FileNotFoundError:
            print(
                f"warning: DB path {db_path} not found — content-integrity check skipped",
                file=sys.stderr,
            )
        except owner_read.StoreUnusable as exc:
            # #3960: an uncheckable store must NEVER silently skip the integrity check: record the one db_access
            # failure here and skip the read (`store_present` stays False; no answer, so no per-node verdicts).
            errors.append({"chunk": "all", "check": "db_access", "error": str(exc)})
    if all_ids_seen and store_present:
        id_list = list(all_ids_seen.keys())
        try:
            db_nodes = _fetch_nodes(db_path, id_list, use_owner=owner_serves)
        except (FileNotFoundError, CohortOwnerReadError, owner_read.StoreUnusable) as exc:
            # ONE named failure. An owner that could not answer must not become "every id is absent":
            # the per-node "not found in DB" checks below only run on a real answer.
            errors.append({
                "chunk": "all",
                "check": "db_access",
                "error": str(exc),
            })
            db_nodes = None
        except sqlite3.Error as exc:
            # #3963: a regular file that is not a usable store. The same ONE named failure, and no answer
            # (None), never an empty one: the per-node "not found in DB" checks below only run on a real answer.
            errors.append({
                "chunk": "all",
                "check": "db_access",
                "error": f"cannot read the store {db_path}: {exc}",
            })
            db_nodes = None

        db_by_id = {n["id"]: n for n in (db_nodes or [])}

        # Build payload claim lookup: node_id -> (chunk, claim)
        payload_claims: dict[str, tuple[str, str]] = {}
        for chunk_meta in manifest["chunks"]:
            chunk_idx = chunk_meta["chunk_index"]
            chunk_label = f"chunk-{chunk_idx}"
            payload_path = Path(chunk_meta["payload_path"])
            if not payload_path.exists():
                continue
            try:
                entries = json.loads(payload_path.read_text())
            except json.JSONDecodeError:
                continue
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if isinstance(entry, dict) and "id" in entry and "claim" in entry:
                    payload_claims[entry["id"]] = (chunk_label, entry.get("claim", ""))

        # db_nodes is None only when the read itself failed (named above): no answer, so no per-node verdicts.
        for node_id, (chunk_label, payload_claim) in (payload_claims.items() if db_nodes is not None else ()):
            if node_id not in db_by_id:
                # Row genuinely absent from the fetch. After the #1966 fix
                # above (id-registration decoupled from required-fields),
                # this branch is only reachable when the row truly isn't in
                # the DB result set — no longer a false-negative path for a
                # node whose payload claim happened to be empty.
                errors.append({
                    "chunk": chunk_label,
                    "check": "content_integrity",
                    "error": f"id '{node_id}' not found in DB — may have been retracted",
                    "node_id": node_id,
                })
            else:
                # Resolve the DB side through the same fallback path as the
                # payload (#1966): a raw db_by_id[node_id]["claim"] is NULL
                # for a prediction node by design, which would otherwise
                # false-fire "claim mismatch" against every payload claim
                # correctly resolved from predicted_event.
                db_claim = _resolve_claim(db_by_id[node_id])
                if not payload_claim.strip() and not db_claim.strip():
                    # Both sides genuinely empty: a claim-less-by-design node
                    # (e.g. an unmapped type with no _CLAIM_FALLBACK_FIELD
                    # entry) reaching this check with nothing to compare.
                    # This is a cohort-membership question (required_fields
                    # already flags it), never a retraction/lifecycle claim
                    # — say so plainly rather than alarming the reader.
                    errors.append({
                        "chunk": chunk_label,
                        "check": "content_integrity",
                        "error": (
                            f"node '{node_id}' has no comparable claim content "
                            f"(type={db_by_id[node_id].get('type', '?')}) — "
                            f"nothing to verify"
                        ),
                        "node_id": node_id,
                    })
                elif db_claim.strip() != payload_claim.strip():
                    errors.append({
                        "chunk": chunk_label,
                        "check": "content_integrity",
                        "error": (
                            f"claim mismatch for '{node_id}': payload claim does not "
                            f"match DB claim (race-window: node may have been updated)"
                        ),
                        "node_id": node_id,
                        "payload_claim_prefix": payload_claim[:80],
                        "db_claim_prefix": db_claim[:80],
                    })

    if errors:
        result = {"passed": False, "error_count": len(errors), "errors": errors}
        print(json.dumps(result, indent=2))
        return 1

    result = {"passed": True, "error_count": 0, "errors": []}
    print(json.dumps(result, indent=2))
    return 0


# ---------------------------------------------------------------------------
# Subcommand: validate
# ---------------------------------------------------------------------------


def _extract_first_json_object(text: str) -> str:
    """Extract the first balanced {...} substring from text.

    Scans forward, respecting string literals (double-quoted strings with
    backslash escapes). Returns the substring from the first '{' through the
    matching '}'. Raises ValueError if no balanced object is found.

    This makes parsing robust to agents that emit a sentence before the JSON,
    e.g.: "Sure, here's the result:\n\n{...valid JSON...}\n\nLet me know..."
    """
    i = 0
    n = len(text)
    # Skip to the first '{'
    while i < n and text[i] != "{":
        i += 1
    if i >= n:
        raise ValueError("No '{' found in agent output")
    start = i
    depth = 0
    in_string = False
    while i < n:
        ch = text[i]
        if in_string:
            if ch == "\\":
                i += 2  # skip escaped character
                continue
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start : i + 1]
        i += 1
    raise ValueError(f"Unbalanced braces in agent output (depth={depth} at end)")


def _parse_agent_output(raw: str) -> list[dict]:
    """Parse the fairy's raw output string into a list of item dicts.

    The fairy should emit {"items": [...]} as a raw JSON string.
    Handles bare JSON, JSON wrapped in a markdown code fence, and responses
    where the agent emits a preamble sentence before the JSON block.

    Uses a balanced-brace scanner to extract the first {...} object, which
    makes parsing robust to arbitrary preamble or postamble text.
    """
    text = raw.strip()
    json_str = _extract_first_json_object(text)
    data = json.loads(json_str)
    if isinstance(data, dict) and "items" in data:
        return data["items"]
    # Fallback: if it's already a list
    if isinstance(data, list):
        return data
    raise ValueError(f"Unexpected agent output shape: {list(data.keys()) if isinstance(data, dict) else type(data)}")


class ReconciliationInvariantError(RuntimeError):
    """validate's own id bookkeeping is inconsistent (#3045) — a bug in
    cmd_validate, never a fairy error."""


def _assert_reconciled(
    sent_ids: list[str], clean_ids: list[str], failure_ids: list[str]
) -> None:
    """Whole-run invariant (#3045): every sent id lands in exactly one of
    clean / failures, and nothing that was not sent is clean.

    Raises ReconciliationInvariantError naming the offending ids.
    """
    from collections import Counter

    sent = Counter(sent_ids)
    seen = Counter(clean_ids) + Counter(failure_ids)
    problems: list[str] = []
    missing = sorted(i for i in sent if seen[i] == 0)
    if missing:
        problems.append(f"sent but in neither clean nor failures: {missing}")
    multiple = sorted(i for i in sent if seen[i] > sent[i])
    if multiple:
        problems.append(f"in more than one of clean/failures (or repeated): {multiple}")
    stray_clean = sorted(set(clean_ids) - set(sent))
    if stray_clean:
        problems.append(f"clean but never sent: {stray_clean}")
    if problems:
        raise ReconciliationInvariantError("; ".join(problems))


def _reconcile_chunk(
    chunk_name: str,
    sent_entries: list[dict],
    items: list[dict],
) -> tuple[list[dict], list[dict], list[dict]]:
    """Reconcile one chunk's returned items against its sent payload (#3045).

    Returns (clean, failures, unexpected). Quality is judged per item by
    validate_summary_entry; on top of that:
      - dropped (sent, not returned) -> failure "dropped: ..."
      - unexpected (returned, not sent) -> reported in `unexpected` only
      - duplicate (returned K>1 times) -> ONE failure "returned K times ..."
    """
    from collections import Counter

    entry_by_id = {e["id"]: e for e in sent_entries}
    counts = Counter(
        it.get("node_id") for it in items
        if isinstance(it, dict) and isinstance(it.get("node_id"), str)
    )
    clean: list[dict] = []
    failures: list[dict] = []
    unexpected: list[dict] = []
    dup_reported: set[str] = set()

    for item in items:
        nid = item.get("node_id") if isinstance(item, dict) else None
        if not isinstance(nid, str) or nid not in entry_by_id:
            unexpected.append({
                "node_id": nid if isinstance(nid, str) and nid else "<unknown>",
                "chunk": chunk_name,
            })
            continue
        if counts[nid] > 1:
            if nid not in dup_reported:
                dup_reported.add(nid)
                failures.append({
                    "node_id": nid,
                    "payload": entry_by_id[nid],
                    "error": f"returned {counts[nid]} times in {chunk_name}",
                })
            continue
        err = validate_summary_entry(item)
        if err is None:
            clean.append({
                "node_id": nid,
                "recall_summary": item["recall_summary"],
                "recall_keywords": item["recall_keywords"],
            })
        else:
            failures.append({
                "node_id": nid,
                "payload": entry_by_id[nid],
                "error": err["error"],
            })

    for entry in sent_entries:
        if entry["id"] not in counts:
            failures.append({
                "node_id": entry["id"],
                "payload": entry,
                "error": f"dropped: sent in {chunk_name} payload, not returned by the fairy",
            })
    return clean, failures, unexpected


class _PayloadError(Exception):
    """A chunk's sent payload is unusable (pipeline bug, not a fairy error)."""


def _load_sent_entries(payload_path: Path) -> list[dict]:
    """Read a chunk payload as a list of entries each with a string ``id``.

    Raises _PayloadError naming the problem (missing, unreadable, not a list,
    entry without a string id).
    """
    if not payload_path.exists():
        raise _PayloadError(f"payload file not found: {payload_path}")
    try:
        entries = json.loads(payload_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise _PayloadError(f"payload file unreadable ({payload_path}): {exc}") from exc
    if not isinstance(entries, list):
        raise _PayloadError(f"payload file is not a JSON list: {payload_path}")
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            raise _PayloadError(
                f"payload entry {i} has no string 'id' ({payload_path})"
            )
    return entries


def _exit_2_on_unexpected(fn):
    """Map any UNEXPECTED exception in a subcommand to exit code 2.

    An uncaught exception would exit 1 (Python's default), which the
    engram-sleep skill reads as "failures present, retry_payload.json
    written" -- so validate's exit 1 must mean exactly that. Deliberate exit
    codes (returns) pass through untouched; SystemExit / KeyboardInterrupt are
    not ``Exception`` and are not caught.
    """
    name = fn.__name__.removeprefix("cmd_").removesuffix("_retry")

    @functools.wraps(fn)
    def wrapper(args: argparse.Namespace) -> int:
        try:
            return fn(args)
        except Exception as exc:
            print(
                f"error: {name} failed unexpectedly: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            traceback.print_exc(file=sys.stderr)
            return 2

    return wrapper


@_exit_2_on_unexpected
def cmd_validate(args: argparse.Namespace) -> int:
    """Validate per-chunk agent output; write clean_items.json + failures.json.

    Reads chunk-N/agent_output.json files under --out and reconciles each
    chunk's returned node_ids against chunk-N/payload.json (#3045): dropped
    ids become failures (retried), unexpected ids are reported and never
    clean, duplicated ids are one failure.
    In manifest mode the sent ids come from each chunk's manifest
    payload_path (an unusable payload is a pipeline bug -> exit 2); without a
    manifest (ad-hoc) they come from chunk-N/payload.json and an unusable one
    only skips that chunk's reconciliation with a warning.

    Exit code: 0 = final_payload.json written (no failures; unexpected ids, if
    any, were discarded and are listed on stderr + in the summary);
    1 = failures -> retry_payload.json written (holds only the failures;
    unexpected ids are excluded and listed); 2 = usage / pipeline error or an
    internal reconciliation-invariant violation or ANY unexpected exception
    (no final/retry written; error + traceback on stderr). So exit 1 <=>
    retry_payload.json was written by this run.
    final_payload.json / retry_payload.json left by an earlier run are deleted
    first, so a file present afterwards was written by this run.
    """
    out_dir = Path(args.out)
    if not out_dir.exists():
        print(f"error: output directory not found: {out_dir}", file=sys.stderr)
        return 2
    for stale_name in ("final_payload.json", "retry_payload.json"):
        (out_dir / stale_name).unlink(missing_ok=True)

    clean_items: list[dict] = []
    failures: list[dict] = []
    unexpected: list[dict] = []
    # Ids/results of chunks actually reconciled against a readable payload
    # (#3045); the whole-run invariant is asserted over these only.
    rec_sent: list[str] = []
    rec_clean: list[str] = []
    rec_failed: list[str] = []

    # Discover chunks by reading manifest if present, else scanning dirs
    manifest_path = out_dir / "manifest.json"
    chunk_dirs: list[Path]
    # chunk_dir -> sent entries, manifest mode only (single source of truth)
    manifest_sent: Optional[dict[Path, list[dict]]] = None
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())
        # Empty-cohort manifests carry positive proof of completion — no
        # chunks to validate, so return 0 immediately rather than treating
        # zero chunk dirs as a pipeline error.
        if manifest.get("empty_cohort") is True:
            if manifest.get("chunks") != [] or manifest.get("total_nodes") != 0:
                print(
                    "error: manifest has empty_cohort: true but chunks or "
                    "total_nodes is inconsistent",
                    file=sys.stderr,
                )
                return 2
            return 0
        chunk_dirs = [Path(c["chunk_dir"]) for c in manifest["chunks"]]
        # Build a lookup: node_id → original payload entry
        _payload_lookup: dict[str, dict] = {}
        manifest_sent = {}
        for c in manifest["chunks"]:
            chunk_dir = Path(c["chunk_dir"])
            try:
                entries = _load_sent_entries(Path(c["payload_path"]))
            except _PayloadError as exc:
                print(
                    f"error: {chunk_dir.name}: {exc} (pipeline bug, not a fairy "
                    "error; no outputs written)",
                    file=sys.stderr,
                )
                return 2
            manifest_sent[chunk_dir] = entries
            for entry in entries:
                _payload_lookup[entry["id"]] = entry
    else:
        # No manifest.json: ad-hoc invocation only. _payload_lookup will be
        # empty, so retry-prompt failures carry only {"id": node_id} with no
        # claim/type context. This is acceptable for ad-hoc use but means
        # retry prompts will lack original payload detail.
        print(
            "warning: manifest.json not found — _payload_lookup is empty; "
            "retry-prompt failure entries will lack claim/type context. "
            "This path is intended for ad-hoc invocations only.",
            file=sys.stderr,
        )
        chunk_dirs = sorted(out_dir.glob("chunk-*"), key=lambda p: int(p.name.split("-")[1]))
        _payload_lookup = {}

    if not chunk_dirs:
        print(f"error: no chunk directories found under {out_dir}", file=sys.stderr)
        return 2

    for chunk_dir in chunk_dirs:
        output_file = chunk_dir / "agent_output.json"
        if not output_file.exists():
            print(
                f"warning: agent_output.json missing for {chunk_dir.name} — "
                "treating all payload IDs as missing-output failures",
                file=sys.stderr,
            )
            # Collect IDs from this chunk's payload and record as failures so
            # the dream master sees them in the dream record (not silently dropped).
            if manifest_sent is not None:
                missing_entries = manifest_sent[chunk_dir]
            else:
                try:
                    missing_entries = _load_sent_entries(chunk_dir / "payload.json")
                except _PayloadError as exc:
                    print(
                        f"warning: could not read payload for {chunk_dir.name}: {exc}",
                        file=sys.stderr,
                    )
                    missing_entries = []
            for entry in missing_entries:
                failures.append({
                    "node_id": entry["id"],
                    "payload": entry,
                    "error": (
                        f"missing output: agent_output.json absent for "
                        f"{chunk_dir.name}"
                    ),
                })
            continue

        raw = output_file.read_text()
        try:
            items = _parse_agent_output(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            print(f"error: could not parse {output_file}: {exc}", file=sys.stderr)
            # All nodes in this chunk go to failures with a parse error
            if manifest_sent is not None:
                payload_entries = manifest_sent[chunk_dir]
            else:
                try:
                    payload_entries = _load_sent_entries(chunk_dir / "payload.json")
                except _PayloadError as p_exc:
                    print(
                        f"warning: could not read payload for {chunk_dir.name}: {p_exc}",
                        file=sys.stderr,
                    )
                    payload_entries = []
            for entry in payload_entries:
                failures.append({
                    "node_id": entry["id"],
                    "payload": entry,
                    "error": f"agent_output.json parse error: {exc}",
                })
            continue

        # Reconcile returned ids against the chunk's sent payload (#3045).
        sent_entries: Optional[list[dict]]
        if manifest_sent is not None:
            sent_entries = manifest_sent[chunk_dir]
        else:
            sent_payload_path = chunk_dir / "payload.json"
            try:
                sent_entries = _load_sent_entries(sent_payload_path)
            except _PayloadError as exc:
                if sent_payload_path.exists():
                    print(f"warning: could not read payload for {chunk_dir.name}: {exc}",
                          file=sys.stderr)
                sent_entries = None
        if sent_entries is not None:
            c_clean, c_fail, c_unexp = _reconcile_chunk(chunk_dir.name, sent_entries, items)
            clean_items.extend(c_clean)
            failures.extend(c_fail)
            unexpected.extend(c_unexp)
            rec_sent.extend(e["id"] for e in sent_entries)
            rec_clean.extend(c["node_id"] for c in c_clean)
            rec_failed.extend(f["node_id"] for f in c_fail)
            continue

        print(
            f"warning: no readable payload.json for {chunk_dir.name} — cannot reconcile "
            "returned ids against sent ids; reconciliation SKIPPED for this chunk "
            "(dropped/unexpected/duplicate ids are NOT detected here)",
            file=sys.stderr,
        )
        # Validate each item (quality only)
        for item in items:
            err = validate_summary_entry(item)
            if err is None:
                clean_items.append({
                    "node_id": item["node_id"],
                    "recall_summary": item["recall_summary"],
                    "recall_keywords": item["recall_keywords"],
                })
            else:
                node_id = item.get("node_id", "<unknown>")
                failures.append({
                    "node_id": node_id,
                    "payload": _payload_lookup.get(node_id, {"id": node_id}),
                    "error": err["error"],
                })

    try:
        _assert_reconciled(rec_sent, rec_clean, rec_failed)
    except ReconciliationInvariantError as exc:
        print(
            "error: validate reconciliation invariant violated (a bug in validate, "
            f"not a fairy error): {exc}",
            file=sys.stderr,
        )
        return 2

    # Write artifacts
    (out_dir / "clean_items.json").write_text(
        json.dumps(clean_items, indent=2, ensure_ascii=False)
    )
    (out_dir / "failures.json").write_text(
        json.dumps(failures, indent=2, ensure_ascii=False)
    )

    print(json.dumps({
        "clean": len(clean_items),
        "failures": len(failures),
        "dropped": sum(1 for f in failures if f["error"].startswith("dropped:")),
        "unexpected": unexpected,
        "clean_items_path": str(out_dir / "clean_items.json"),
        "failures_path": str(out_dir / "failures.json"),
    }, indent=2))

    if unexpected:
        # Loud, but not an exit-code event on its own: the invented items are
        # discarded and nothing sent is missing, so there is nothing to retry.
        print(
            "\n!!! UNEXPECTED node_ids: the fairy returned ids that were never "
            "sent; they were DISCARDED (excluded from clean/final/retry):",
            file=sys.stderr,
        )
        for u in unexpected:
            print(f"!!!   {u['node_id']}  (chunk: {u['chunk']})", file=sys.stderr)

    # Write retry_payload.json if there are failures (retryable items)
    # retry_payload.json is in the same schema as input payload.json so it can
    # be fed straight to a re-dispatched fairy. Each item gets a previous_error
    # field so the retry fairy knows what to avoid.
    if failures:
        retry_payload = []
        for f in failures:
            payload_entry = dict(f.get("payload", {"id": f["node_id"]}))
            payload_entry["previous_error"] = f["error"]
            retry_payload.append(payload_entry)
        retry_payload_path = out_dir / "retry_payload.json"
        retry_payload_path.write_text(
            json.dumps(retry_payload, indent=2, ensure_ascii=False)
        )
        print(f"\nRetry needed: {len(failures)} nodes. retry_payload.json: {retry_payload_path}",
              file=sys.stderr)
        return 1

    # All items clean — write final_payload.json directly from clean_items.
    # The dream master unconditionally reads final_payload.json; produce it
    # here so the validate-exit-0 path (most common case) doesn't leave the
    # file absent.
    builder = PayloadBuilder()
    for item in clean_items:
        err = builder.add_summary(
            item["node_id"], item["recall_summary"], item["recall_keywords"]
        )
        if err is not None:
            # Shouldn't happen — items were already validated — but record if so.
            builder.add_failure(item["node_id"], f"re-validation rejected: {err['error']}")

    final_payload_path = out_dir / "final_payload.json"
    final_payload_path.write_text(builder.to_json())
    return 0


# ---------------------------------------------------------------------------
# Subcommand: incorporate-retry
# ---------------------------------------------------------------------------


def _normalise_retry_item_id(item: dict) -> tuple[dict, str | None]:
    """Treat a retry item keyed `id` (no `node_id`) as if `node_id` held that value (#1967).

    Returns (item, conflict). `item` is a shallow copy with `node_id` filled in when only
    `id` was given. `conflict` is an error string when both keys are present with
    different values, else None. An item with neither key is returned unchanged.
    """
    if not isinstance(item, dict) or "id" not in item:
        return item, None
    if "node_id" not in item:
        return {**item, "node_id": item["id"]}, None
    if item["node_id"] != item["id"]:
        return item, (
            f"retry item carries both keys with different values: "
            f"node_id={item['node_id']!r} vs 'id'={item['id']!r}"
        )
    return item, None


@_exit_2_on_unexpected
def cmd_incorporate_retry(args: argparse.Namespace) -> int:
    """Merge retry output + prior failures into final artifacts.

    Reads:
      --retry-output  path to the retry fairy's agent_output.json (or raw JSON)
      --out           directory containing failures.json + clean_items.json

    Writes:
      <out-dir>/final_payload.json   — engram_set_recall_summaries-ready payload
      <out-dir>/retry_payload.json   — items still failing (structurally retryable);
                                       same schema as input payload.json + previous_error
      <out-dir>/unfixable.json       — items that failed in structurally non-retryable ways
                                       (fairy invented IDs, malformed output beyond recovery)
    Updates:
      <out-dir>/clean_items.json     — CUMULATIVE clean set: prior_clean ∪ this round's
                                       newly-passing items (monotonic; len only ever grows)
      <out-dir>/failures.json        — SHRUNKEN failure pool: only this round's still-failing
                                       items, in cmd_validate's failures schema. The next
                                       retry round reads this as its prior_failures.
      <out-dir>/manifest.json        — increments attempt_count

    Cumulative-retry invariant (#1215): `cmd_validate` writes the round-0 baseline
    (clean_items.json + failures.json); `incorporate` OWNS the per-round accumulation.
    Each round persists the grown clean set and the shrunken failure pool back to those
    same files, so a multi-round retry reads the *updated* clean set + *shrunken* failures
    — never the round-0 snapshot. Without this, round N re-read round-0's clean/failures
    and silently dropped every intermediate round's fixes (clean count could regress).

    Exit code: 0 = done; 2 = usage / input error or any unexpected exception
    (error + traceback on stderr).
    """
    out_dir = Path(args.out)
    failures_path = out_dir / "failures.json"
    clean_items_path = out_dir / "clean_items.json"

    if not failures_path.exists():
        print(f"error: failures.json not found at {failures_path}", file=sys.stderr)
        return 2
    if not clean_items_path.exists():
        print(f"error: clean_items.json not found at {clean_items_path}", file=sys.stderr)
        return 2

    prior_failures: list[dict] = json.loads(failures_path.read_text())
    prior_clean: list[dict] = json.loads(clean_items_path.read_text())

    retry_output_path = Path(args.retry_output)
    if not retry_output_path.exists():
        print(f"error: retry output not found: {retry_output_path}", file=sys.stderr)
        return 2

    raw = retry_output_path.read_text()

    # Build a set of known node IDs from the prior failures so we can detect
    # invented IDs in the retry output.
    known_ids: set[str] = {f["node_id"] for f in prior_failures}

    try:
        retry_items = _parse_agent_output(raw)
        parse_failed = False
    except (json.JSONDecodeError, ValueError) as exc:
        print(f"error: could not parse retry output: {exc}", file=sys.stderr)
        parse_failed = True
        retry_items = []

    # Index retry items by node_id; detect invented IDs (unfixable)
    retry_by_id: dict[str, dict] = {}
    unfixable_items: list[dict] = []

    if parse_failed:
        # Entire output is malformed — all prior failures go to unfixable
        for f in prior_failures:
            unfixable_items.append({
                "node_id": f["node_id"],
                "reason": "retry output JSON malformed beyond per-item recovery",
            })
    else:
        for item in retry_items:
            item, key_conflict = _normalise_retry_item_id(item)
            nid = item.get("node_id", "")
            if key_conflict:
                # Item carries both `node_id` and `id` with different values (#1967)
                unfixable_items.append({"node_id": nid or "<empty>", "reason": key_conflict})
            elif not nid or nid not in known_ids:
                # Fairy invented an ID or returned an empty node_id — unfixable
                unfixable_items.append({
                    "node_id": nid or "<empty>",
                    "reason": (
                        f"fairy produced output for unknown node_id {nid!r} "
                        "(not in retry payload — invented ID)"
                    ),
                })
            else:
                retry_by_id[nid] = item

    builder = PayloadBuilder()
    still_failing: list[dict] = []  # retryable (validator error, not structural) — retry_payload schema
    newly_clean: list[dict] = []    # items this round fixed — clean_items schema (cumulative append)
    next_round_failures: list[dict] = []  # shrunken failure pool — failures.json schema for next round

    def _record_still_failing(failure: dict, node_id: str, err_text: str) -> None:
        """Append an item that is still validator-fixable to BOTH the retry_payload
        list (still_failing, payload-schema + previous_error) and the next-round
        failures pool (next_round_failures, cmd_validate's {node_id, payload, error}
        schema). Keeping the two in lockstep is what makes the failure pool shrink
        monotonically across rounds."""
        payload = failure.get("payload", {"id": node_id})
        still_failing.append({**payload, "previous_error": err_text})
        next_round_failures.append({
            "node_id": node_id,
            "payload": payload,
            "error": err_text,
        })

    # Carry forward all previously clean items
    prior_clean_revalidation_failed: set[str] = set()
    for item in prior_clean:
        err = builder.add_summary(
            item["node_id"], item["recall_summary"], item["recall_keywords"]
        )
        if err is not None:
            # Shouldn't happen — these were already validated — but record if so.
            # Exclude from the cumulative-clean write below: re-asserting an item
            # the validator now rejects would re-add it every round (it can never
            # resolve), so it must NOT count as "clean" going forward. Also surface
            # it in unfixable.json — a re-validation rejection is terminal (it lands
            # in neither the active pool nor a retry), so without this it would be
            # operator-invisible (only a builder failure in final_payload). Recording
            # it keeps the diagnostic trail complete.
            builder.add_failure(item["node_id"], f"re-validation rejected: {err['error']}")
            prior_clean_revalidation_failed.add(item["node_id"])
            unfixable_items.append({
                "node_id": item["node_id"],
                "reason": f"re-validation rejected: {err['error']}",
            })

    # For each prior failure, check if the retry fixed it
    for failure in prior_failures:
        node_id = failure["node_id"]

        # Skip if already classified as unfixable. The whole-output parse failure keeps
        # its fixed final-payload text; a per-item entry (key conflict, #1967) records
        # its own reason, so the final payload names the real cause.
        unfixable_entry = next((u for u in unfixable_items if u["node_id"] == node_id), None)
        if unfixable_entry is not None:
            builder.add_failure(
                node_id,
                "retry output malformed beyond recovery" if parse_failed
                else unfixable_entry["reason"],
            )
            continue

        if node_id in retry_by_id:
            retry_item = retry_by_id[node_id]
            err = validate_summary_entry(retry_item)
            if err is None:
                add_err = builder.add_summary(
                    retry_item["node_id"],
                    retry_item["recall_summary"],
                    retry_item["recall_keywords"],
                )
                if add_err is not None:
                    builder.add_failure(
                        node_id,
                        f"validation failed after one retry: {add_err['error']}",
                    )
                    # Still validator-fixable — goes to retry_payload for next round
                    _record_still_failing(failure, node_id, add_err["error"])
                else:
                    # Fixed this round — join the cumulative clean set
                    newly_clean.append({
                        "node_id": retry_item["node_id"],
                        "recall_summary": retry_item["recall_summary"],
                        "recall_keywords": retry_item["recall_keywords"],
                    })
            else:
                builder.add_failure(
                    node_id,
                    f"validation failed after one retry: {err['error']}",
                )
                # Still validator-fixable — goes to retry_payload for next round
                _record_still_failing(failure, node_id, err["error"])
        else:
            # Retry fairy did not produce output for this node
            builder.add_failure(
                node_id,
                "validation failed after one retry: no output produced by retry fairy",
            )
            # No output = potentially recoverable (fairy may have skipped it) — retryable
            _record_still_failing(failure, node_id, "no output produced by retry fairy")

    final_payload = builder.to_json()
    final_payload_path = out_dir / "final_payload.json"
    final_payload_path.write_text(final_payload)

    # Persist the CUMULATIVE clean set (#1215). prior_clean already holds every
    # round's accumulated fixes; append this round's newly-passing items. Dedup by
    # node_id (last-wins) defensively — prior_clean and newly_clean are disjoint by
    # construction, but a dup would otherwise double-apply downstream. len(cumulative)
    # is monotonic non-decreasing: it only ever gains newly_clean, never loses prior.
    cumulative_clean: list[dict] = []
    _seen_clean: set[str] = set()
    for item in (*prior_clean, *newly_clean):
        nid = item.get("node_id")
        # Drop any prior-clean item the validator just rejected on re-check — it is
        # no longer clean (recorded as a builder failure above), so it must not be
        # re-asserted into the cumulative clean set (would loop forever otherwise).
        if nid in prior_clean_revalidation_failed:
            continue
        if nid in _seen_clean:
            # Replace the earlier entry with the later (newly_clean) one.
            cumulative_clean = [c for c in cumulative_clean if c.get("node_id") != nid]
        else:
            _seen_clean.add(nid)
        cumulative_clean.append(item)
    (out_dir / "clean_items.json").write_text(
        json.dumps(cumulative_clean, indent=2, ensure_ascii=False)
    )

    # Persist the SHRUNKEN failure pool (#1215) — only this round's still-failing
    # items, in cmd_validate's failures schema. The next retry round reads THIS as
    # its prior_failures, so it never re-processes already-fixed items.
    (out_dir / "failures.json").write_text(
        json.dumps(next_round_failures, indent=2, ensure_ascii=False)
    )

    # Write or delete retry_payload.json.
    # File-presence semantic: retry_payload.json exists ⟺ items left to retry.
    # The retry loop (engram-sleep skill) uses [ -f retry_payload.json ] as its exit condition;
    # writing an empty list would cause the loop to run to MAX_RETRIES unnecessarily.
    retry_payload_path = out_dir / "retry_payload.json"
    if still_failing:
        retry_payload_path.write_text(json.dumps(still_failing, indent=2, ensure_ascii=False))
    else:
        retry_payload_path.unlink(missing_ok=True)

    # Write unfixable.json CUMULATIVELY (#1215). Unfixable items are terminal — once
    # an item is deemed unfixable it drops out of the active failure pool, so if this
    # file were overwritten per-round, an earlier round's unfixable items would be lost
    # (no longer in failures.json to re-surface). Merge with any prior unfixable,
    # dedup by node_id (first-wins keeps the original diagnosis).
    unfixable_path = out_dir / "unfixable.json"
    prior_unfixable: list[dict] = []
    if unfixable_path.exists():
        try:
            prior_unfixable = json.loads(unfixable_path.read_text())
        except (json.JSONDecodeError, ValueError):
            prior_unfixable = []
    unfixable_this_round = len(unfixable_items)  # before merge with prior rounds
    cumulative_unfixable: list[dict] = []
    _seen_unfixable: set[str] = set()
    for item in (*prior_unfixable, *unfixable_items):
        nid = item.get("node_id")
        if nid in _seen_unfixable:
            continue
        _seen_unfixable.add(nid)
        cumulative_unfixable.append(item)
    unfixable_items = cumulative_unfixable
    unfixable_path.write_text(json.dumps(unfixable_items, indent=2, ensure_ascii=False))

    # Increment attempt_count in manifest.json
    manifest_path = out_dir / "manifest.json"
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text())
            manifest["attempt_count"] = manifest.get("attempt_count", 0) + 1
            manifest_path.write_text(json.dumps(manifest, indent=2))
        except (json.JSONDecodeError, KeyError):
            pass  # manifest update is best-effort

    payload_data = json.loads(final_payload)
    print(json.dumps({
        "summaries": len(payload_data.get("summaries", [])),
        "failures": len(payload_data.get("failures", [])),
        "still_retryable": len(still_failing),
        "unfixable": len(unfixable_items),  # cumulative across all rounds so far
        "unfixable_this_round": unfixable_this_round,  # newly detected this round only
        "final_payload_path": str(final_payload_path),
        "retry_payload_path": str(retry_payload_path) if retry_payload_path.exists() else None,
        "unfixable_path": str(unfixable_path),
    }, indent=2))
    return 0


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # --- prepare ---
    p_prepare = sub.add_parser("prepare", help="Chunk a cohort into payload files")
    p_prepare.add_argument("--ids", help="Comma-separated node IDs")
    p_prepare.add_argument("--ids-file", help="Path to a file with one node ID per line")
    p_prepare.add_argument(
        "--out", required=True, help="Output directory for chunk-N/ subdirs"
    )
    p_prepare.add_argument(
        "--chunk-size", type=int, default=15, help="Max nodes per chunk (default 15)"
    )
    p_prepare.add_argument(
        "--db", default=str(owner_read.default_db_path()),
        help="Path to ENGRAM SQLite database (default: $ENGRAM_HOME/knowledge.db)",
    )
    p_prepare.add_argument(
        "--fresh-total",
        type=int,
        default=None,
        help=(
            "Fresh (today's-new) node count from the count stage. "
            "Must be provided together with --backfill-total. "
            "argparse rejects an empty or non-integer value loudly."
        ),
    )
    p_prepare.add_argument(
        "--backfill-total",
        type=int,
        default=None,
        help=(
            "Backfill (legacy) node count from the count stage (before cap). "
            "Must be provided together with --fresh-total. "
            "argparse rejects an empty or non-integer value loudly."
        ),
    )
    p_prepare.add_argument(
        "--expect-total",
        type=int,
        default=None,
        help=(
            "Optional consistency check: when provided alongside --fresh-total "
            "and --backfill-total, prepare verifies this equals "
            "fresh + min(backfill, 60) and exits 2 on disagreement. "
            "Omit to skip the check."
        ),
    )

    # --- verify-in ---
    p_verify = sub.add_parser(
        "verify-in",
        help="Pre-flight integrity checks on a cohort before dispatch",
    )
    p_verify.add_argument(
        "--out", required=True, help="Directory containing manifest.json + chunk-N/payload.json"
    )
    p_verify.add_argument(
        "--db", default=str(owner_read.default_db_path()),
        help="Path to ENGRAM SQLite database (default: $ENGRAM_HOME/knowledge.db)",
    )

    # --- validate ---
    p_validate = sub.add_parser(
        "validate", help="Validate chunk agent outputs; write clean_items + failures"
    )
    p_validate.add_argument(
        "--out", required=True, help="Directory containing chunk-N/agent_output.json files"
    )

    # --- incorporate / incorporate-retry (alias) ---
    for cmd_name, cmd_help in [
        ("incorporate", "Merge retry fairy output; auto-build retry_payload + unfixable artifacts"),
        ("incorporate-retry", "Alias for incorporate (backward compat)"),
    ]:
        p_retry = sub.add_parser(cmd_name, help=cmd_help)
        p_retry.add_argument(
            "--retry-output",
            required=True,
            help="Path to retry fairy's agent_output.json",
        )
        p_retry.add_argument(
            "--out", required=True,
            help="Directory containing failures.json + clean_items.json",
        )

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "prepare":
        try:
            return cmd_prepare(args)
        except (ForeignOwnedFileError, CohortOwnerReadError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    elif args.command == "verify-in":
        return cmd_verify_in(args)
    elif args.command == "validate":
        return cmd_validate(args)
    elif args.command in ("incorporate", "incorporate-retry"):
        return cmd_incorporate_retry(args)
    else:
        parser.print_help()
        return 1


if __name__ == "__main__":
    sys.exit(main())
