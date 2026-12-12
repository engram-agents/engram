"""The narrow snapshot projection writer (engram#5100, slice 2, owner side).

The viz dashboard must stop reading other seats' live stores (see engram_snapshot_publish).
This module builds the file a seat's owner publishes for the "narrow" view: a small, new
SQLite file that carries the numbers the dashboard pages need and no record text. It is NOT
wired into the owner (a later slice adds the trigger). Stdlib plus two project modules that
define the enums it validates against (engram_confidence at import; engram_core and
health.engine lazily, at build time, so importing this module pulls nothing heavy).

    write_narrow(conn, path, *, now=None)   build the file at `path` from the owner's open
                                            store connection `conn`
    publish_narrow(cfg, conn, *, now=None)  refuse unless cfg.view is "narrow", then hand
                                            write_narrow to slice 1's publish()

What the file holds is exactly `NARROW_SCHEMA` (eleven tables, plus the stats panel tables of
`engram_snapshot_stats` when the owner publishes it with a readable event-log index), and what
the build may read of the store is exactly `INPUT_ALLOWLIST`, enforced by a deny-by-default SQLite authorizer on
the very connection the build reads through: any other (table, column), including a table
added to the store later and the full-text index, is refused and the build raises.

What the file does and does not say:
  * It names no record text: no claim, quote, interpretation, source, recall text, evidence
    id, node id or embedding. Recall summaries, recall keywords, evidence and embeddings
    appear only as 0/1 presence flags, by the same rules the health measurements use.
  * It is NOT silent about who the material came from. `source_class = user_stated` marks
    the nodes whose source is the human, and the calibration table carries that bucket.
  * No node, edge or marker timestamp leaves the store. Two dates do, because the health page
    displays exactly those: `health_trend.timestamp` keeps the checkpoint time to the minute
    (first sixteen characters, kept only when they are a real minute-resolution stamp that is
    not later than the build's `now` plus a few minutes of clock tolerance) and
    `edit_counts.day` keeps the day (first ten characters of an edit's timestamp, kept only
    when it is a real calendar day inside the 7-day window the edit query selects, from the
    day the cutoff falls in to today), both as `viz.data.health` groups them; a value that is
    not such a date is NULL. `snapshot_meta.built_at` is the build's own time, not a record's.
    Marker ages feed only the age histogram.
  * `sid` is a per-build surrogate: the integers 1..N assigned by a random permutation, used
    in `nodes`, `edges` and `cascade_markers` and discarded after the build, so the id alone
    cannot link one node across builds and the id sequence does not date anything. Rows of
    each table are written in sid order, not store order, for the same reason. It does not
    hide content: a node's type, flags and a distinctive confidence (a derivation carries an
    arbitrary float) can still match one node across two builds, and its status changes can
    be watched that way. Rounding `nodes.confidence` to 2 decimals (Python's `round`) reduces
    cross-build linkage but does not fix it: the rounded value together with type, status,
    is_current, quote_type and the flags can still be unique to one node. The calibration table
    is computed from the raw confidences, so a reader must never recompute calibration from
    `nodes.confidence` (the 2-decimal per-node values and the raw-derived means would disagree).
    Slice 4 drops the column if no converted reader needs per-node confidence.
  * The health-v2 panel's history (the health-snapshot JSON files in the seat's home) is
    outside the store and outside this file.

Schema version 3 (slice 5b) added the stats tables. `stats_state` and `stats_window` are always
present (a direct `write_narrow` has no index and says `no_index`); the panel tables (`stats_total`,
`stats_surface`, `stats_hooks`, `stats_tools`, `stats_cohort`, `stats_error_counts`) exist only when
`stats_state` is `ok`. A reader must accept version 2 (none of them: the stats page says "not
available from this snapshot") and version 3 (read a panel table only when the state is `ok`, test
each table by name); `engram_snapshot_stats` carries the whole rule.

Calibration is precomputed here, by the owner, for three windows (corpus, this_turn = last
24 h, rolling_7 = last 168 h) exactly as `viz.data.calibration._conf_dist_for_window` does:
same filters, same percentile function, same rounding, same `legacy_untyped` / `external`
defaults, same empty-type placeholder rows. ONE DIVERGENCE: every bucket key is a member of a
documented enum (a node type, `engram_confidence.VALID_QUOTE_TYPES`, `.REASONING_TYPES`,
`.VALID_SOURCE_CLASSES`, plus the default `legacy_untyped`); a value outside its enum is
counted under the key `unrecognized`, never under its raw string. calibration.py turns any
string in `metadata` into a bucket key, which would make `metadata` a text channel into the
file. The same rule bounds the raw `type` and `quote_type` columns copied into `nodes` and
`edges.relation` (against `engram_core.VALID_RELATIONS`). `cascade_markers.root_op` is checked
against `ROOT_OPS`, the two values of the store's CHECK, in code, because a connection can
switch that CHECK off; a test parses both CREATE TABLE statements and pins the tuple to them.
`nodes.status` and `edit_counts.action` have neither a store CHECK nor one constant,
so each is bounded by what the code itself fixes, and anything else is written as `other`:
  * `nodes.status` is kept when it is in `STATUS_KEYS` (or NULL): exactly the status values
    the readers (health measurements, metrics and engine, and the viz health, calibration and
    health_v2 data modules) compare against. Folding every unlisted value into one key leaves
    every `=`, `IN` and `NOT IN` those readers compute unchanged, as long as `other` is not
    itself a value any reader tests; a test asserts that. A drift test scans those reader
    files and fails when it finds a status literal that is not in `STATUS_KEYS`. It detects
    quoted status literals in SQL strings, direct comparisons of `x["status"]`, and the
    `_resolution_rate` tuples. It does not catch every way a reader can test a status (a
    parameter-bound `status = ?`, `.get("status")`, a local alias, SQL built by
    concatenation, and others pass unseen), and it scans only the reader files named above.
  * `edit_counts.action` is kept when it is in `EDIT_ACTIONS`: exactly the string literals the
    code writes into `edit_history` (every `_log_edit` call site, plus the direct INSERTs that
    name a literal action). A drift test scans the package by AST and fails when a call site's
    action is not a literal, or when the literals found differ from `EDIT_ACTIONS`. The task
    status-change rows (`status_<old>_to_<new>`) are built at run time, so they are `other`.
SQLite lets a TEXT or BLOB value sit in an INTEGER or REAL column, so a numeric column is a
channel unless it is bounded too: `nodes.is_current` is written as 1 or 0 when the store holds
exactly that integer and NULL otherwise, `nodes.confidence` is written only when it is a
number (else NULL; a number is rounded to 2 decimals), and the calibration reads only numeric confidences (a text one is skipped
as a NULL is). A test checks `typeof()` of every column of the built file against its
declared type. The two date columns accept ASCII digits only, and only a real date in range.
`drift_by_type` is not computed: a reader derives it from `corpus` and `this_turn`.

One reference time: `now` is taken ONCE at the start (or passed in), converted to UTC once, and
every cutoff derives from that UTC value; cutoffs are formatted `%Y-%m-%dT%H:%M:%SZ` and compared as strings, the way the
readers compare them (the edit-history cutoff is the readers' `isoformat()` string).

One read transaction (BEGIN ... COMMIT) covers the whole extraction, so every table describes
the same store state. A connection already inside a transaction is refused: that state is not
ours to commit. A failure anywhere between BEGIN and COMMIT, the COMMIT included, rolls back.
The output file is written afterwards, with journal_mode=DELETE and closed before returning,
so no -wal / -shm / -journal sits beside it.

For the caller (slice 3, the owner's publish thread): the build installs an authorizer and
opens a transaction on the connection it is given. While it runs, any other statement on that
connection is denied or joins the read transaction, so the caller must hold that connection
exclusively for the whole build (its lock held), or pass a dedicated read connection. When the
build ends it calls `set_authorizer(restore_authorizer)`; with the default None that drops any
authorizer the caller had set on that connection, so a caller that has one passes it.
`snapshot_meta.interval_minutes` (schema_version 2) is the publisher's interval, so a reader
computes staleness from the file alone; `built_at` is the freshness stamp (there is no separate
publish time).
Since slice 5 the read transaction is `ReadSession` (this module), of which `write_narrow` is the
single-view use: the owner builds the narrow, the own and the shared full view from ONE session, each
under its own authorizer (`make_authorizer`), and `_write_file(path, data, schema)` writes any of them
(engram_snapshot_views).
Three more notes for slice 3. `health.engine.supersede_edges_since` runs under this module's
authorizer, so its column set is coupled to INPUT_ALLOWLIST: changing one needs the other.
Holding the store connection exclusively for the whole build is a security condition, not a
convenience, and slice 3 owes a cell for it. `health_trend.timestamp` may sit up to the
5-minute skew AFTER `snapshot_meta.built_at`, so `built_at` is not an upper bound for it.
"""

from __future__ import annotations

import json
import random
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import engram_confidence as _conf
import engram_snapshot_stats as _stats
from engram_snapshot_publish import PublishConfig, PublishResult, publish

VIEW = "narrow"
SCHEMA_VERSION = 3
UNRECOGNIZED = "unrecognized"
LEGACY_UNTYPED = "legacy_untyped"
OTHER = "other"  # the one key every unlisted nodes.status / edit action is written as

# Every nodes.status value a reader tests (equality, IN, NOT IN), read off the readers:
#   active, partially_resolved   health/measurements.py (m_contradictions_open), health/metrics.py
#                                (open contradiction rate), viz/data/health.py (resolution rates)
#   open                         viz/data/health.py (question / conjecture resolution rates)
#   resolved, supported, refuted, confirmed, disconfirmed
#                                health/engine.py `_resolution_rate` callers' tuples
#   retracted                    viz/data/health.py, viz/data/calibration.py
# `OTHER` is not one of them (a test pins that), so folding every other value into it changes
# no result a reader computes. A test scans the reader files and fails if they gain a literal.
STATUS_KEYS: frozenset[str] = frozenset({
    "active", "partially_resolved", "open", "resolved", "supported", "refuted", "confirmed",
    "disconfirmed", "retracted"})

# Every literal action the code writes into edit_history: the first literal-or-conditional
# argument of each `_log_edit` call in the package, and the direct INSERTs that name a literal
# (`retract_backfill`). A test scans the package by AST and fails on drift in either direction.
EDIT_ACTIONS: frozenset[str] = frozenset({
    "about_migrated", "cascade_acknowledged", "cascade_resolved", "created", "edge_added",
    "edge_removed", "edge_retyped", "focused", "lesson_field_updated", "person_field_updated",
    "predicted_by_migrated", "prediction_decomposed", "reopened", "requoted",
    "resolution_recomputed", "resolved", "retract_backfill", "retracted",
    "self_anchor_transferred", "special_moment_added", "stale_flagged", "superseded",
    "support_lost", "support_lost_cleared", "supported_by_migrated",
    "surgical_cascade_recompute", "surgical_edge_add", "surgical_edge_remove",
    "surgical_field_patch", "surgical_metadata_patch", "surgical_recompute_confidence",
    "tainted", "trust_tier_set", "unfocused"})

# The output file. One constant: the CREATE statements are built from it.
NARROW_SCHEMA: dict[str, tuple[tuple[str, str], ...]] = {
    "nodes": (("sid", "INTEGER"), ("type", "TEXT"), ("status", "TEXT"),
              ("is_current", "INTEGER"), ("confidence", "REAL"), ("quote_type", "TEXT"),
              ("has_evidence", "INTEGER"), ("has_embedding", "INTEGER"),
              ("has_recall_summary", "INTEGER"), ("has_recall_keywords", "INTEGER")),
    "edges": (("source_sid", "INTEGER"), ("target_sid", "INTEGER"), ("relation", "TEXT")),
    "cascade_markers": (("node_sid", "INTEGER"), ("root_op", "TEXT")),
    "cascade_age_histogram": (("label", "TEXT"), ("count", "INTEGER")),
    "window_counts": (("name", "TEXT"), ("count", "INTEGER")),
    "calibration": (("window", "TEXT"), ("dimension", "TEXT"), ("key", "TEXT"),
                    ("n", "INTEGER"), ("mean", "REAL"), ("p25", "REAL"), ("p50", "REAL"),
                    ("p75", "REAL"), ("p90", "REAL"), ("p95", "REAL")),
    "edit_counts": (("day", "TEXT"), ("action", "TEXT"), ("count", "INTEGER")),
    "health_trend": (("turn", "INTEGER"), ("timestamp", "TEXT"), ("health_score", "REAL"),
                     ("total_current", "INTEGER")),
    **_stats.STATE_SCHEMA,
    "snapshot_meta": (("view", "TEXT"), ("schema_version", "INTEGER"), ("built_at", "TEXT"),
                      ("interval_minutes", "INTEGER")),
}

# What the build may read of the store. The node SELECT below is built from _NODE_OUT_COLS;
# the other entries are the columns the remaining statements name (filters, grouping, the
# calibration inputs).
_NODE_OUT_COLS = ("id", "type", "status", "is_current", "confidence", "quote_type",
                  "evidence_id", "embedding", "recall_summary", "recall_keywords")
_READS: dict[str, tuple[str, ...]] = {
    "nodes": _NODE_OUT_COLS + ("created_at", "metadata"),
    "edges": ("source_id", "target_id", "relation", "created_at"),
    "cascade_markers": ("node_id", "root_op", "status", "created_at"),
    "edit_history": ("timestamp", "action"),
    "diagnostic_history": ("id", "turn", "timestamp", "metrics"),
}
INPUT_ALLOWLIST: frozenset[tuple[str, str]] = frozenset(
    (table, col) for table, cols in _READS.items() for col in cols)

# SQL functions the build's own statements call (everything else is denied).
_ALLOWED_FUNCTIONS = frozenset({"avg", "count", "substr", "typeof"})

# The reader's own fixed by_type key set (viz.data.calibration._conf_dist_for_window keeps it
# as a function-local tuple, so it cannot be imported; a test compares it to the reader).
_CONFIDENCE_BEARING_TYPES = ("observation_factual", "derivation", "conjecture", "lesson",
                             "axiom", "definition")

# The two values the store's own CHECK allows for cascade_markers.root_op. The definition is SQL
# text in engram_core (two CREATE TABLE statements), so this is a local copy, and a test parses
# both statements and asserts they carry exactly this set. A connection can switch the CHECK off
# (PRAGMA ignore_check_constraints), so the build checks the value itself.
ROOT_OPS = ("retract", "supersede")

# A checkpoint is stamped by the owner's own clock before the build reads it, so it cannot lie in
# the future. The tolerance only absorbs a clock stepped back a little (an NTP correction)
# between the checkpoint and the build; it is not there to police skew.
CHECKPOINT_SKEW = timedelta(minutes=5)

_TS_FMT = "%Y-%m-%dT%H:%M:%SZ"
_DAY_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})", re.ASCII)
_MINUTE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})", re.ASCII)

_SQL_NODES = "SELECT " + ", ".join(
    "embedding IS NOT NULL" if c == "embedding" else c for c in _NODE_OUT_COLS) + " FROM nodes"
_SQL_EDGES = "SELECT source_id, target_id, relation FROM edges"
_SQL_MARKERS = "SELECT node_id, root_op FROM cascade_markers WHERE status = 'pending'"
_SQL_MARKER_AGES = (
    "SELECT m.created_at FROM cascade_markers m JOIN nodes n ON n.id = m.node_id "
    "WHERE m.status = 'pending' AND n.is_current = 1")
_SQL_NODES_CREATED = "SELECT COUNT(*) FROM nodes WHERE created_at >= ?"
_SQL_EDITS = ("SELECT SUBSTR(timestamp, 1, 10) AS day, action, COUNT(*) FROM edit_history "
              "WHERE timestamp > ? GROUP BY day, action ORDER BY day")
_SQL_TREND = "SELECT turn, timestamp, metrics FROM diagnostic_history ORDER BY id DESC LIMIT 20"

_BASE_FILTER = " AND is_current = 1 AND (status IS NULL OR status != 'retracted')"
# A confidence the calibration may use: a number. SQLite lets a TEXT or BLOB value sit in the
# REAL column; such a row is skipped exactly as a NULL is (it would otherwise raise in sum()
# or be averaged as 0 by AVG), and `nodes.confidence` is NULL for it in the file.
_NUMERIC_CONF = " AND typeof(confidence) IN ('integer', 'real')"


def _utcnow() -> datetime:
    """The build's one clock read (tests replace this)."""
    return datetime.now(timezone.utc)


def _normalize_now(now):
    """`now` (default: the one clock read) as an aware UTC datetime."""
    if now is None:
        now = _utcnow()
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)  # one zone for every cutoff, the edit-history one too


def _new_surrogates(n: int) -> list[int]:
    """A random permutation of 1..n (the per-build sids, handed out in store order)."""
    perm = list(range(1, n + 1))
    random.SystemRandom().shuffle(perm)
    return perm


# --- the read audit -----------------------------------------------------------------------


def _decide(action, arg1, arg2, dbname, allowed):
    """Deny by default. SELECT and the transaction ops are the build's own; a READ passes only
    for a (table, column) in `allowed`, on `main`; a function only if the build calls it."""
    if action == sqlite3.SQLITE_READ:
        if dbname == "main" and (arg1, arg2) in allowed:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_TRANSACTION):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION:
        return (sqlite3.SQLITE_OK if str(arg2).lower() in _ALLOWED_FUNCTIONS
                else sqlite3.SQLITE_DENY)
    return sqlite3.SQLITE_DENY


def _authorizer(action, arg1, arg2, dbname, source):
    """The narrow build's authorizer: reads only INPUT_ALLOWLIST (looked up at call time)."""
    return _decide(action, arg1, arg2, dbname, INPUT_ALLOWLIST)


def make_authorizer(allowlist):
    """The same discipline over another set of (table, column) pairs: the own and the shared full
    view build their authorizers from their own lists (engram_snapshot_views)."""
    allowed = frozenset(allowlist)

    def authorizer(action, arg1, arg2, dbname, source):
        return _decide(action, arg1, arg2, dbname, allowed)

    return authorizer


# --- extraction ---------------------------------------------------------------------------


def _percentile(sorted_vals: list, p: float) -> float:
    """p-th percentile of a pre-sorted list, linear interpolation. The same algorithm as
    viz.data.calibration._viz_percentile (a test compares the two on the fixture)."""
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_vals[0]
    idx = (p / 100.0) * (n - 1)
    lo = int(idx)
    hi = lo + 1
    if hi >= n:
        return sorted_vals[-1]
    frac = idx - lo
    return sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo])


def _enum_key(value, allowed) -> str:
    return value if isinstance(value, str) and value in allowed else UNRECOGNIZED


def _window_day(value, now: datetime):
    """`value` when it is a real calendar day (ASCII digits) inside the 7-day window the edit
    query selects, relative to `now`: from the day the cutoff falls in to today, both
    inclusive. Anything else (a non-date such as 2999-99-99, a day outside the window, a
    non-string) is None."""
    if not isinstance(value, str):
        return None
    m = _DAY_RE.fullmatch(value)
    if m is None:
        return None
    try:
        day = datetime(int(m[1]), int(m[2]), int(m[3])).date()
    except ValueError:
        return None
    now_utc = now.astimezone(timezone.utc)
    first = (now_utc - timedelta(days=7)).date()
    return value if first <= day <= now_utc.date() else None


def _checkpoint_minute(value, now: datetime):
    """`value` when it is a real minute-resolution stamp (ASCII digits) that is not later than
    `now` plus CHECKPOINT_SKEW (a checkpoint cannot be in the future). Else None."""
    if not isinstance(value, str):
        return None
    m = _MINUTE_RE.fullmatch(value)
    if m is None:
        return None
    try:
        stamp = datetime(*(int(g) for g in m.groups()), tzinfo=timezone.utc)
    except ValueError:
        return None
    return value if stamp <= now.astimezone(timezone.utc) + CHECKPOINT_SKEW else None


def _bounded(value, listed):
    """NULL stays NULL; a listed string is kept; everything else is `OTHER`."""
    if value is None:
        return None
    return value if isinstance(value, str) and value in listed else OTHER


def _metadata_field(raw, field, default):
    """json.loads the metadata blob the way the reader does; a non-object is {}."""
    try:
        meta = json.loads(raw)
        if not isinstance(meta, dict):
            meta = {}
        return meta.get(field, default)
    except (json.JSONDecodeError, TypeError):
        return default


def _conf_dist_for_window(conn, created_at_filter: str, filter_args: list, enums) -> dict:
    """viz.data.calibration._conf_dist_for_window with enum-checked bucket keys."""
    _, qt_ok, rt_ok, sc_ok = enums

    by_type: dict = {}
    for ntype in _CONFIDENCE_BEARING_TYPES:
        rows = conn.execute(
            "SELECT confidence FROM nodes WHERE type = ?" + _BASE_FILTER + created_at_filter
            + _NUMERIC_CONF + " ORDER BY confidence ASC",
            [ntype] + filter_args,
        ).fetchall()
        confidences = [r[0] for r in rows]
        if not confidences:
            by_type[ntype] = {"n": 0, "mean": None, "p25": None, "p50": None,
                              "p75": None, "p90": None, "p95": None}
            continue
        n = len(confidences)
        by_type[ntype] = {
            "n": n,
            "mean": round(sum(confidences) / n, 3),
            "p25": round(_percentile(confidences, 25), 2),
            "p50": round(_percentile(confidences, 50), 2),
            "p75": round(_percentile(confidences, 75), 2),
            "p90": round(_percentile(confidences, 90), 2),
            "p95": round(_percentile(confidences, 95), 2),
        }

    by_quote_type: dict = {}
    unrec_n, unrec_sum = 0, 0.0
    for qt, n, mean_conf in conn.execute(
        "SELECT quote_type, COUNT(*), AVG(confidence) FROM nodes "
        "WHERE type = 'observation_factual'" + _BASE_FILTER + created_at_filter
        + _NUMERIC_CONF + " AND quote_type IS NOT NULL GROUP BY quote_type",
        filter_args,
    ).fetchall():
        if not qt:
            continue
        if isinstance(qt, str) and qt in qt_ok:
            by_quote_type[qt] = {"n": n, "mean": round(mean_conf, 3)}
        else:
            unrec_n += n
            unrec_sum += n * mean_conf
    if unrec_n:
        by_quote_type[UNRECOGNIZED] = {"n": unrec_n, "mean": round(unrec_sum / unrec_n, 3)}

    rt_buckets: dict = {}
    for confidence, metadata in conn.execute(
        "SELECT confidence, metadata FROM nodes WHERE type = 'derivation'" + _BASE_FILTER
        + created_at_filter + _NUMERIC_CONF + " AND metadata IS NOT NULL",
        filter_args,
    ).fetchall():
        rtype = _metadata_field(metadata, "reasoning_type", None)
        key = LEGACY_UNTYPED if not rtype else _enum_key(rtype, rt_ok)
        rt_buckets.setdefault(key, []).append(confidence)
    by_reasoning_type = {k: {"n": len(v), "mean": round(sum(v) / len(v), 3)}
                         for k, v in rt_buckets.items()}

    sc_buckets: dict = {}
    for confidence, metadata in conn.execute(
        "SELECT confidence, metadata FROM nodes WHERE type = 'observation_factual'"
        + _BASE_FILTER + created_at_filter
        + _NUMERIC_CONF + " AND metadata IS NOT NULL",
        filter_args,
    ).fetchall():
        key = _enum_key(_metadata_field(metadata, "source_class", "external"), sc_ok)
        sc_buckets.setdefault(key, []).append(confidence)
    by_source_class = {k: {"n": len(v), "mean": round(sum(v) / len(v), 3)}
                       for k, v in sc_buckets.items()}

    return {"by_type": by_type, "by_quote_type": by_quote_type,
            "by_reasoning_type": by_reasoning_type, "by_source_class": by_source_class}


def _presence_summary(raw) -> int:
    """Present = non-NULL and non-empty after strip() (m_claim_bearing_without_recall_summary)."""
    if raw is None:
        return 0
    if isinstance(raw, str):
        return 1 if raw.strip() else 0
    return 1


def _presence_keywords(raw) -> int:
    """Present = JSON that parses to a non-empty list (m_claim_bearing_without_recall_keywords)."""
    if not raw:
        return 0
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return 0
    return 1 if isinstance(parsed, list) and len(parsed) > 0 else 0


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _round_confidence(value):
    """The per-node column: a bounded number rounded to 2 decimals (NULL stays NULL). Only the
    `nodes` rows use this; the calibration reads the raw values and must keep doing so."""
    number = _number(value)
    return None if number is None else round(number, 2)


def _flag(value):
    """The integer 1 or 0 as stored; anything else (NULL, text, blob, another number) is NULL."""
    if isinstance(value, int) and not isinstance(value, bool) and value in (0, 1):
        return value
    return None


def _no_such_table(exc: sqlite3.OperationalError) -> bool:
    return "no such table" in str(exc)


def _enums(core):
    """(node types, quote types, reasoning types, source classes), each read from where it is
    defined."""
    return (set(core.VALID_NODE_TYPES), set(_conf.VALID_QUOTE_TYPES),
            set(_conf.REASONING_TYPES) | {LEGACY_UNTYPED}, set(_conf.VALID_SOURCE_CLASSES))


def _extract_edit_counts(conn, now: datetime) -> list:
    """The edit-history aggregate: (day, action, count) rows, as `viz.data.health` groups them."""
    edit_cut = (now - timedelta(days=7)).isoformat()  # the reader's own format
    edit_counts: dict = {}
    try:
        for day, action, count in conn.execute(_SQL_EDITS, (edit_cut,)).fetchall():
            day = _window_day(day, now)
            action = _bounded(action, EDIT_ACTIONS)
            edit_counts[(day, action)] = edit_counts.get((day, action), 0) + count
    except sqlite3.OperationalError as exc:
        if not _no_such_table(exc):
            raise
    return sorted(((d, a, c) for (d, a), c in edit_counts.items()),
                  key=lambda t: (t[0] or "", str(t[1])))


def _extract_trend(conn, now: datetime) -> list:
    """The diagnostic-history aggregate: the last 20 checkpoints' bounded numbers."""
    trend = []
    try:
        for turn, ts, metrics in reversed(conn.execute(_SQL_TREND).fetchall()):
            try:
                m = json.loads(metrics)
            except (TypeError, ValueError):
                m = None
            m = m if isinstance(m, dict) else None
            structure = m.get("structure", {}) if m is not None else None
            trend.append((
                turn if isinstance(turn, int) and not isinstance(turn, bool) else None,
                _checkpoint_minute(ts[:16] if isinstance(ts, str) else None, now),
                _number(m.get("health_score", 0)) if m is not None else None,
                _number(structure.get("total_current", 0))
                if isinstance(structure, dict) else None))
    except sqlite3.OperationalError as exc:
        if not _no_such_table(exc):
            raise
    return trend


def _extract_aggregates(conn, now: datetime, enums) -> dict:
    """The tables computed from the store that carry no node, edge or marker identity:
    cascade_age_histogram, window_counts, calibration, edit_counts, health_trend. The narrow and
    the shared full view write these same rows, from this one function."""
    from health import engine as health_engine  # lazy: the engine's own age buckets

    cut24 = (now - timedelta(hours=24)).strftime(_TS_FMT)
    cut168 = (now - timedelta(hours=168)).strftime(_TS_FMT)

    # the engine's marker-age histogram: its buckets, its population, its age rule
    buckets = health_engine._CASCADE_MARKER_AGE_BUCKETS_TURNS
    histogram = {label: 0 for label, _, _ in buckets}
    for (raw,) in conn.execute(_SQL_MARKER_AGES).fetchall():
        try:
            created = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except (TypeError, ValueError, AttributeError):
            continue
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        age = max(int((now - created).total_seconds() // 86400), 0)
        for label, lo, hi in buckets:
            if age >= lo and (hi is None or age <= hi):
                histogram[label] += 1
                break

    window_counts = [
        ("nodes_created_last_24h", conn.execute(_SQL_NODES_CREATED, (cut24,)).fetchone()[0]),
        # the engine's own function: one supersede-count query, not a copy of it here
        ("supersede_edges_last_24h", health_engine.supersede_edges_since(conn, cut24)),
    ]

    calibration = []
    for window, flt, args in (("corpus", "", []),
                              ("this_turn", " AND created_at >= ?", [cut24]),
                              ("rolling_7", " AND created_at >= ?", [cut168])):
        dist = _conf_dist_for_window(conn, flt, args, enums)
        for dim in ("by_type", "by_quote_type", "by_reasoning_type", "by_source_class"):
            for key, st in dist[dim].items():
                calibration.append((window, dim, key, st["n"], st.get("mean"), st.get("p25"),
                                    st.get("p50"), st.get("p75"), st.get("p90"),
                                    st.get("p95")))

    return {
        "cascade_age_histogram": list(histogram.items()),
        "window_counts": window_counts,
        "calibration": calibration,
        "edit_counts": _extract_edit_counts(conn, now),
        "health_trend": _extract_trend(conn, now),
    }


def _extract(conn, now: datetime, stats=None) -> dict:
    """Every table's rows, read through `conn` inside the caller's transaction. `stats` is the
    event-log read of the same build (`engram_snapshot_stats.StatsRead`); without one, the file says
    `no_index`."""
    import engram_core as core  # lazy: the node-type and relation enums live there

    enums = _enums(core)
    type_ok, qt_ok = enums[0], enums[1]
    relation_ok = set(core.VALID_RELATIONS)

    # nodes (every row, current or not) and the per-build surrogates
    raw_nodes = conn.execute(_SQL_NODES).fetchall()
    perm = _new_surrogates(len(raw_nodes))
    sids = {r[0]: perm[i] for i, r in enumerate(raw_nodes)}
    nodes = []
    for i, r in enumerate(raw_nodes):
        _id, ntype, status, is_current, confidence, qt, evidence, has_emb, summ, kw = r
        nodes.append((
            perm[i], _enum_key(ntype, type_ok), _bounded(status, STATUS_KEYS),
            _flag(is_current), _round_confidence(confidence),
            None if qt is None else _enum_key(qt, qt_ok),
            0 if evidence is None else 1, 1 if has_emb else 0,  # IS NOT NULL, as the readers
            _presence_summary(summ), _presence_keywords(kw)))
    nodes.sort(key=lambda row: row[0])

    edges = sorted(
        ((sids.get(s), sids.get(t), _enum_key(rel, relation_ok))
         for s, t, rel in conn.execute(_SQL_EDGES).fetchall()),
        key=lambda e: (e[0] or 0, e[1] or 0, str(e[2])))
    markers = sorted(
        ((sids.get(n), _enum_key(op, ROOT_OPS))
         for n, op in conn.execute(_SQL_MARKERS).fetchall()),
        key=lambda m: (m[0] or 0, str(m[1])))

    agg = _extract_aggregates(conn, now, enums)

    return {
        "nodes": nodes,
        "edges": edges,
        "cascade_markers": markers,
        **agg,
        **_stats.table_rows(VIEW, stats if stats is not None else _stats.no_index(now)),
        # the last column is the publisher's interval; write_narrow fills it (NULL for a direct build)
        "snapshot_meta": [(VIEW, SCHEMA_VERSION, now.strftime(_TS_FMT), None)],
    }


# --- the output file ----------------------------------------------------------------------


def _write_file(path: str, data: dict, schema: "dict | None" = None) -> None:
    """The one writer of a view's file: `schema` is {table: ((column, declared type), ...)} (the
    narrow view's `NARROW_SCHEMA` when None), `data` {table: rows}. The narrow, the own and the
    shared full view all write through this."""
    if schema is None:  # the narrow schema, and the stats panel tables the build found (only when `ok`)
        schema = {**NARROW_SCHEMA, **{t: c for t, c in _stats.panel_schema(VIEW).items()
                                      if t in data}}
    out = sqlite3.connect(path)
    try:
        out.execute("PRAGMA journal_mode=DELETE")
        for table, cols in schema.items():
            decl = ", ".join(f'"{name}" {ctype}' for name, ctype in cols)
            out.execute(f'CREATE TABLE "{table}" ({decl})')
        for table, cols in schema.items():
            marks = ",".join("?" * len(cols))
            out.executemany(f'INSERT INTO "{table}" VALUES ({marks})', data[table])
        out.commit()
    finally:
        out.close()


def _rollback(conn) -> None:
    try:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass


_PROGRESS_STEPS = 100  # SQLite VM instructions between two looks at the build deadline


class ReadSession:
    """ONE read transaction on the owner's connection, shared by every view built in one pass.

    `with ReadSession(conn, first_authorizer, deadline=..., restore_authorizer=...) as s:` begins
    the transaction under `first_authorizer`, and `s.run(authorizer, fn)` runs `fn(conn)` under
    that view's own authorizer inside it, so a write that lands between two views' reads cannot
    show in the second. Leaving the block commits (a failing COMMIT rolls back and raises); an
    exception inside rolls back. On every exit the progress handler is cleared and the caller's
    `restore_authorizer` is put back (None removes any authorizer; if putting it back fails, the
    last view's authorizer stays on `conn`, which fails closed, and the error propagates).
    `write_narrow` is the single-view use of this class: its behaviour is the one it always had."""

    def __init__(self, conn, first_authorizer, *, deadline=None, restore_authorizer=None):
        self.conn = conn
        self._first = first_authorizer
        self._deadline = deadline
        self._restore = restore_authorizer
        self._armed = False

    def __enter__(self):
        conn = self.conn
        if conn.in_transaction:
            raise RuntimeError("the store connection is already in a transaction, expected none "
                               "(the caller's transaction is not ours to commit)")
        conn.set_authorizer(self._first)
        try:
            if self._deadline is not None:
                deadline = self._deadline
                conn.set_progress_handler(lambda: 1 if time.monotonic() >= deadline else 0,
                                          _PROGRESS_STEPS)
                self._armed = True
            conn.execute("BEGIN")
        except BaseException:
            self._finish()
            raise
        return self

    def run(self, authorizer, fn):
        self.conn.set_authorizer(authorizer)
        return fn(self.conn)

    def _finish(self):
        try:
            if self._armed:
                self.conn.set_progress_handler(None, 0)
                self._armed = False
        finally:
            self.conn.set_authorizer(self._restore)

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                try:
                    self.conn.execute("COMMIT")
                except BaseException:
                    _rollback(self.conn)  # a failing COMMIT leaves the transaction open: end it
                    raise
            else:
                _rollback(self.conn)
        finally:
            self._finish()
        return False


def write_narrow(conn, path, *, now=None, interval_minutes=None, deadline=None,
                 restore_authorizer=None) -> None:
    """Build the narrow file at `path` from the owner's open store connection `conn`.

    `now` defaults to the current UTC time, read once. Raises if `conn` is already inside a
    transaction, if the build reads anything outside INPUT_ALLOWLIST, or on any store error.

    `interval_minutes` is the publisher's configured interval, written to `snapshot_meta` so a
    reader can compute staleness from the file alone; the publish path always passes it, and a
    direct call without it writes NULL. `deadline` is an absolute `time.monotonic()` value: a
    progress handler armed for the extraction aborts it (the build raises) once it has passed,
    and is cleared again on every exit. It bounds the extraction only: the later `_write_file`
    writes a file whose size is already fixed by the rows in memory, to a local path, and cannot
    be interrupted (nothing bounds it but that fixed size). `restore_authorizer` is what the
    build puts back on `conn` when the extraction ends, success or failure: the caller's own
    authorizer (the owner passes its internal one); None, the default, removes any authorizer.
    If putting it back fails, the build authorizer stays on `conn` (fail closed) and the error
    propagates.
    """
    if conn.in_transaction:
        raise RuntimeError("the store connection is already in a transaction, expected none "
                           "(the caller's transaction is not ours to commit)")
    if interval_minutes is not None and (type(interval_minutes) is not int
                                         or interval_minutes <= 0):
        raise ValueError(f"interval_minutes is {interval_minutes!r}, expected a positive int "
                         "or None")
    now = _normalize_now(now)
    with ReadSession(conn, _authorizer, deadline=deadline,
                     restore_authorizer=restore_authorizer) as session:
        data = session.run(_authorizer, lambda c: _extract(c, now))
    data["snapshot_meta"] = [row[:3] + (interval_minutes,) for row in data["snapshot_meta"]]
    _write_file(path, data)


def publish_narrow(cfg: PublishConfig, conn, *, now=None, deadline=None,
                   restore_authorizer=None) -> PublishResult:
    """Publish the narrow view through slice 1's publish(); any other view is refused.

    `cfg.interval_minutes` goes into `snapshot_meta`. `deadline` and `restore_authorizer` are
    write_narrow's. The writer is handed slice 1's STAGED path (a `.publish-tmp` file in the
    publish directory), never `latest.db`: staging plus the final `os.replace` is what makes a
    kill mid-build safe. The old `latest.db` stays whole, and the half-written staged file is
    left for `sweep_stale_staged`. Nobody may "simplify" the staging away.
    """
    if cfg.view != VIEW:
        return PublishResult(False, "view_not_narrow",
                             f"snapshot_publish.view is {cfg.view!r}, expected {VIEW!r} "
                             "for the narrow writer", None)
    return publish(cfg, lambda p: write_narrow(
        conn, p, now=now, interval_minutes=cfg.interval_minutes, deadline=deadline,
        restore_authorizer=restore_authorizer))
