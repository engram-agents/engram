"""The stats panels as aggregates the owner publishes (engram#5100, slice 5b, owner side).

The stats page reads counts by hook name, tool name and turn from the seat's event-log index
(`<home>/logs/index.db`). A reader must not open another seat's index, its own included, so the
owner computes the five panels at publish and writes them into each snapshot file. This module is
that computation: `collect()` reads the index, the views write what `table_rows()` says.

THE SOURCE. The index is opened read-only for the build only (`open_index`, through the viz
package's one read-only opener, `immutable=1`), as a SECOND connection beside the graph views'
read of the store, and closed before the publish. `immutable=1` is what `viz.data.stats` does for
the same file and the same reasons: the index is WAL mode, and a reader that cannot write the
`-shm` sidecar must not try. It is safe only because (1) the indexer drains the WAL after every
pass, so committed rows normally sit in the main file, BEST-EFFORT, not a guarantee (under
contention the checkpoint returns busy without raising and the `-wal` survives): a build landing
in that window usually sees a SHORT COUNT. SQLite documents wrong results or `SQLITE_CORRUPT` for an
immutable file that changes under the read, so a torn read can also land as the named state `error`
(see NAMED STATES), never as a failure of the graph views; either way the next publish self-heals;
and (2) the connection lives for one build, so the promise that the file does not change cannot go
stale. A connection that was pooled across builds would go silently stale; this one never is.

The connection carries a deny-by-default authorizer (`INDEX_ALLOWLIST`): a read of exactly the
(table, column) pairs below passes, and anything else is refused by name ("not authorized"), as
`engram_snapshot_narrow` does for the store. NOT admitted: `data` (a tool's own arguments, free
text that can hold a user's words), `sessionId`, `tool_use_id`, `uuid`, and every other column of
`events` and every other table. Only `PRAGMA table_info(events)` is allowed besides the reads.

    events.level                  every query: L1 events only (the privacy invariant)
    events.event_type             which panel an event belongs to
    events.ts                     the 7-day and 24-hour windows
    events.turn                   panel 4, the last ten turns
    events.daemon_latency_ms      panel 1
    events.fallback_to_fts        panel 1
    events.hook_name              panels 2 and 5
    events.hook_duration_ms       panel 2
    events.hook_exit_code         panels 2 and 5 (the error predicate)
    events.tool_name              panels 3 and 5
    events.result_status          panels 3 and 5 (the error predicate)

THE PANELS, per file (every file holds panels 1 to 4; panel 5 differs by view):

    stats_total        events           L1 events, all time
    stats_surface      panel 1          fires, latency min / avg / max, fallback count (7 days)
    stats_hooks        panel 2          per hook: fires, average duration, error count (7 days)
    stats_tools        panel 3          per (tool, status): count (7 days)
    stats_cohort       panel 4          per turn of the last ten: events, surface fires, tool
                                        calls, hook fires
    stats_errors       panel 5, OWN     up to 25 rows from the last 24 hours: ts, event_type,
                                        hook_name or tool_name (one of them), result_status,
                                        hook_exit_code (an integer; the own view only)
    stats_error_counts panel 5, SHARED  counts of error events by hook_name and by tool_name over
                                        the same 24 hours; no rows, because per-event times and
                                        names are an activity trace of another seat

THE ERROR PREDICATE, named once (`TOOL_ERROR_EVENT`, `TOOL_ERROR_STATUSES`, `HOOK_ERROR_EVENT`,
`HOOK_ERROR_SQL`): a tool error is `event_type = 'engram.tool.engram_call'` with `result_status` in
(error, blocked_tainted, blocked_stale, rejected); a hook error is `event_type = 'engram.hook.fire'`
with `hook_exit_code` not null and not 0. It is computed at build time from the source and never
from a carried column, so a view that carries no exit code still counts a hook error, and a
missing code can never read as "no error".

NAMES. `hook_name`, `tool_name` and `result_status` are bounded to `[a-z0-9_.-]{1,64}` before they
become a key or a cell in any view; anything else is counted under `other`. That bounds the
keyspace and keeps control, newline, zero-width and bidi characters out of every file. The bound
is a CHARSET AND LENGTH FILTER, not a provenance guarantee: a lowercase string of 64 characters or
fewer passes it wherever it came from, so that no carried column can hold a tool's arguments rests
on the emitters (which write names and statuses, never arguments) as well as on this filter. It
bounds the shape of a key, not the NUMBER of distinct keys: `stats_hooks`, `stats_tools` and
`stats_error_counts` have no cap on distinct names (names come from emitters, a small set).
A NULL name in an error count is `other` too (an error is never dropped); in panels 2 and 3 a NULL
name is left out, as the page does. The own view's panel-5 ROWS keep a NULL name as NULL (one row
per event, both name columns NULL for it), so for a NULL-named error the counts (which say `other`)
and the own rows grouped by name differ in that one key.

WINDOWS. Every window is measured from the BUILD time passed in (never SQLite's `now`), so a file
says what was true when it was built, and each file names them in `stats_window`: `build`,
`last_7_days` (panels 1 to 3), `last_24_hours` (panel 5) and `last_10_turns` (panel 4; first and
last turn). Times are written as the event log writes them (`%Y-%m-%dT%H:%M:%S.mmmZ`, UTC) so the
comparison is the same string comparison the log's own order uses.

NAMED STATES. `stats_state.state` is one of `STATES`: `ok`, `no_index` (no `logs/index.db`),
`no_events_table` (a database without an `events` table), `no_events` (no L1 events) or `error`
(the read failed). Only `ok` carries the panels; every other state publishes `stats_state` and
`stats_window` and NO panel table, so an absent index never reads as zero counts or a healthy seat.
A stats failure never stops the graph views: the views publish, `stats_state` says `error`, and the
owner logs `stats_error <ExceptionClass>` at every publish it affects. The message is built from
the exception CLASS NAME only, never from its text, because SQLite error texts can echo a value.

THE READER'S RULE (for the slice that converts the readers). A reader must accept:
  * narrow schema_version 2 (before this slice): no `stats_state`, no `stats_window`, no `stats_*`
    table. The stats page shows "not available from this snapshot".
  * narrow schema_version 3 (this slice): `stats_state` and `stats_window` always present. Read the
    `stats_*` panel tables only when `stats_state.state` is `ok`; for any other state show the
    state by name ("not available from this snapshot" with the reason), never a zero.
  * own and full schema_version 1 (before): as version 2 of the narrow file. Own and full
    schema_version 2: as narrow version 3, plus the panel-5 rule above (the own file has
    `stats_errors`, the shared files `stats_error_counts`).
A reader must test for each table by name and treat an absent one as "not available".
"""

from __future__ import annotations

import re
import sqlite3
import time
from datetime import timedelta, timezone
from typing import NamedTuple

OK = "ok"
NO_INDEX = "no_index"
NO_EVENTS_TABLE = "no_events_table"
NO_EVENTS = "no_events"
ERROR = "error"
STATES = (OK, NO_INDEX, NO_EVENTS_TABLE, NO_EVENTS, ERROR)

OTHER = "other"
NAME_RE = re.compile(r"[a-z0-9_.-]{1,64}")
ERROR_CLASS_RE = re.compile(r"[A-Za-z0-9_]{1,64}")
TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z", re.ASCII)

SURFACE_EVENT = "engram.surface.fire"
HOOK_ERROR_EVENT = "engram.hook.fire"
TOOL_ERROR_EVENT = "engram.tool.engram_call"
TOOL_ERROR_STATUSES = ("error", "blocked_tainted", "blocked_stale", "rejected")
HOOK_ERROR_SQL = "hook_exit_code IS NOT NULL AND hook_exit_code != 0"
OWN_ERROR_ROWS = 25
COHORT_TURNS = 10

# What the build may read of the index: the columns the stats page reads, and nothing else.
INDEX_ALLOWLIST: frozenset = frozenset(("events", c) for c in (
    "level", "event_type", "daemon_latency_ms", "fallback_to_fts", "ts", "hook_name",
    "hook_duration_ms", "hook_exit_code", "tool_name", "result_status", "turn"))

_ALLOWED_FUNCTIONS = frozenset({"avg", "coalesce", "count", "max", "min", "sum"})

# --- the output tables ---------------------------------------------------------------------

STATE_SCHEMA = {
    "stats_state": (("state", "TEXT"),),
    "stats_window": (("name", "TEXT"), ("window_start", "TEXT"), ("window_end", "TEXT"),
                     ("first_turn", "INTEGER"), ("last_turn", "INTEGER")),
}
_COMMON_DATA_SCHEMA = {
    "stats_total": (("events", "INTEGER"),),
    "stats_surface": (("fires", "INTEGER"), ("latency_min_ms", "INTEGER"),
                      ("latency_avg_ms", "REAL"), ("latency_max_ms", "INTEGER"),
                      ("fallback_count", "INTEGER")),
    "stats_hooks": (("hook_name", "TEXT"), ("fires", "INTEGER"), ("avg_duration_ms", "REAL"),
                    ("error_count", "INTEGER")),
    "stats_tools": (("tool_name", "TEXT"), ("result_status", "TEXT"), ("n", "INTEGER")),
    "stats_cohort": (("turn", "INTEGER"), ("events", "INTEGER"), ("surface_fires", "INTEGER"),
                     ("tool_calls", "INTEGER"), ("hook_fires", "INTEGER")),
}
_OWN_ONLY_SCHEMA = {
    "stats_errors": (("ts", "TEXT"), ("event_type", "TEXT"), ("hook_name", "TEXT"),
                     ("tool_name", "TEXT"), ("result_status", "TEXT"),
                     ("hook_exit_code", "INTEGER")),
}
_SHARED_ONLY_SCHEMA = {
    "stats_error_counts": (("kind", "TEXT"), ("name", "TEXT"), ("count", "INTEGER")),
}
OWN_DATA_TABLES = tuple(_COMMON_DATA_SCHEMA) + tuple(_OWN_ONLY_SCHEMA)
SHARED_DATA_TABLES = tuple(_COMMON_DATA_SCHEMA) + tuple(_SHARED_ONLY_SCHEMA)
STATE_TABLES = tuple(STATE_SCHEMA)
OWN_VIEW = "own"


# --- the queries (every one filters level = 1, the subquery of panel 4 included) --------------

_SQL_TOTAL = "SELECT COUNT(*) FROM events WHERE level = 1"
_SQL_SURFACE = (
    "SELECT COUNT(*), MIN(daemon_latency_ms), AVG(daemon_latency_ms), MAX(daemon_latency_ms), "
    "SUM(fallback_to_fts) FROM events WHERE event_type = ? AND level = 1 AND ts > ?")
_SQL_HOOKS = (
    "SELECT hook_name, COUNT(*), SUM(hook_duration_ms), COUNT(hook_duration_ms), "
    f"SUM(CASE WHEN {HOOK_ERROR_SQL} THEN 1 ELSE 0 END) "
    "FROM events WHERE event_type = ? AND level = 1 AND ts > ? AND hook_name IS NOT NULL "
    "GROUP BY hook_name")
_SQL_TOOLS = (
    "SELECT tool_name, result_status, COUNT(*) FROM events "
    "WHERE event_type = ? AND level = 1 AND ts > ? AND tool_name IS NOT NULL "
    "GROUP BY tool_name, result_status")
_SQL_TURN_FLOOR = "SELECT COALESCE(MAX(turn), 0) - 10 FROM events WHERE level = 1"
_SQL_COHORT = (
    "SELECT turn, COUNT(*), "
    "SUM(CASE WHEN event_type = 'engram.surface.fire' THEN 1 ELSE 0 END), "
    "SUM(CASE WHEN event_type = 'engram.tool.engram_call' THEN 1 ELSE 0 END), "
    "SUM(CASE WHEN event_type = 'engram.hook.fire' THEN 1 ELSE 0 END) "
    "FROM events WHERE level = 1 AND turn > (" + _SQL_TURN_FLOOR + ") "
    "GROUP BY turn ORDER BY turn DESC")
_IN = ", ".join("?" * len(TOOL_ERROR_STATUSES))
_SQL_TOOL_ERRORS = (
    "SELECT tool_name, COUNT(*) FROM events WHERE level = 1 AND ts > ? AND event_type = ? "
    f"AND result_status IN ({_IN}) GROUP BY tool_name")
_SQL_HOOK_ERRORS = (
    "SELECT hook_name, COUNT(*) FROM events WHERE level = 1 AND ts > ? AND event_type = ? "
    f"AND {HOOK_ERROR_SQL} GROUP BY hook_name")
_SQL_ERROR_ROWS = (
    "SELECT ts, event_type, hook_name, tool_name, result_status, hook_exit_code FROM events "
    "WHERE level = 1 AND ts > ? AND ("
    f"(event_type = ? AND result_status IN ({_IN})) OR (event_type = ? AND {HOOK_ERROR_SQL})) "
    f"ORDER BY ts DESC LIMIT {OWN_ERROR_ROWS}")


# --- bounding ---------------------------------------------------------------------------------


def bound_name(value):
    """A hook name, tool name or status as it may appear in a file: NULL stays NULL, a string of
    `[a-z0-9_.-]{1,64}` is kept, anything else (control, newline, zero-width and bidi characters,
    a long string, a non-string) is `other`."""
    if value is None:
        return None
    return value if isinstance(value, str) and NAME_RE.fullmatch(value) else OTHER


def _bound_ts(value):
    return value if isinstance(value, str) and TS_RE.fullmatch(value) else None


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _error_name(exc) -> str:
    """The exception's class name, bounded. Never its text: SQLite error texts can echo a value."""
    name = type(exc).__name__
    return name if ERROR_CLASS_RE.fullmatch(name) else "Error"


# --- the read ---------------------------------------------------------------------------------


def _authorizer(action, arg1, arg2, dbname, source):
    """Deny by default. A READ passes only for a pair in INDEX_ALLOWLIST on `main`; SELECT and the
    transaction ops are the build's own; a function only if a query here calls it; the one pragma
    is `table_info(events)` (does the table exist)."""
    if action == sqlite3.SQLITE_READ:
        if dbname == "main" and (arg1, arg2) in INDEX_ALLOWLIST:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_TRANSACTION):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION:
        return (sqlite3.SQLITE_OK if str(arg2).lower() in _ALLOWED_FUNCTIONS
                else sqlite3.SQLITE_DENY)
    if action == sqlite3.SQLITE_PRAGMA:
        return (sqlite3.SQLITE_OK if arg1 == "table_info" and arg2 == "events"
                else sqlite3.SQLITE_DENY)
    return sqlite3.SQLITE_DENY


def open_index(path):
    """The index at `path`, read-only (`immutable=1`, see the module docstring) under the
    deny-by-default authorizer. Raises sqlite3.OperationalError (caused by FileNotFoundError when
    the file is absent) when it cannot be opened. The caller closes it."""
    try:
        from viz.data.sqlite_ro import connect_ro
    except ImportError:
        from engram.viz.data.sqlite_ro import connect_ro
    conn = connect_ro(path, immutable=True)
    try:
        conn.set_authorizer(_authorizer)
    except BaseException:
        conn.close()
        raise
    return conn


class Window(NamedTuple):
    name: str
    start: "str | None"
    end: "str | None"
    first_turn: "int | None" = None
    last_turn: "int | None" = None


class StatsRead(NamedTuple):
    """What one build read. `state` is one of STATES; `error` is the exception class name when it
    is `error`, else ''. The panels are empty unless the state is `ok`."""
    state: str
    error: str
    windows: tuple
    total: int = 0
    surface: tuple = ()
    hooks: tuple = ()
    tools: tuple = ()
    cohort: tuple = ()
    error_rows: tuple = ()
    error_counts: tuple = ()


def _stamp(dt) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _utc(now):
    return now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)


def _windows(now, cohort=None):
    built = _stamp(now)
    first, last = cohort if cohort else (None, None)
    return (Window("build", built, built),
            Window("last_7_days", _stamp(now - timedelta(days=7)), built),
            Window("last_24_hours", _stamp(now - timedelta(hours=24)), built),
            Window("last_10_turns", None, None, first, last))


def _empty(state, now, error=""):
    return StatsRead(state, error, _windows(now))


def _merge(rows, keyfn):
    out: dict = {}
    for row in rows:
        key = keyfn(row)
        out.setdefault(key, []).append(row)
    return out


def _read_panels(conn, now) -> StatsRead:
    """The five panels, from `conn` (authorized, read-only), every window from `now`."""
    c7 = _stamp(now - timedelta(days=7))
    c24 = _stamp(now - timedelta(hours=24))
    total = conn.execute(_SQL_TOTAL).fetchone()[0]

    f, mn, avg, mx, fb = conn.execute(_SQL_SURFACE, (SURFACE_EVENT, c7)).fetchone()
    surface = ((_int(f) or 0, _num(mn), None if _num(avg) is None else round(avg, 1), _num(mx),
                _int(fb) or 0),)

    hooks: dict = {}
    for name, fires, dsum, dn, errs in conn.execute(_SQL_HOOKS, (HOOK_ERROR_EVENT, c7)):
        h = hooks.setdefault(bound_name(name), [0, 0, 0, 0])
        h[0] += fires
        h[1] += _num(dsum) or 0
        h[2] += dn
        h[3] += _int(errs) or 0
    hook_rows = tuple(sorted(
        ((n, h[0], round(h[1] / h[2], 1) if h[2] else None, h[3]) for n, h in hooks.items()),
        key=lambda r: (-r[1], r[0])))

    tools: dict = {}
    for name, status, n in conn.execute(_SQL_TOOLS, (TOOL_ERROR_EVENT, c7)):
        key = (bound_name(name), bound_name(status))
        tools[key] = tools.get(key, 0) + n
    tool_rows = tuple(sorted(((n, s, c) for (n, s), c in tools.items()),
                             key=lambda r: (r[0], -r[2], str(r[1]))))

    floor = conn.execute(_SQL_TURN_FLOOR).fetchone()[0]
    cohort = tuple(
        (_int(t), n, _int(s) or 0, _int(tc) or 0, _int(hf) or 0)
        for t, n, s, tc, hf in conn.execute(_SQL_COHORT))
    turn_range = (floor + 1, floor + COHORT_TURNS) if _int(floor) is not None else None

    counts: dict = {}
    for kind, sql, event in (("tool", _SQL_TOOL_ERRORS, TOOL_ERROR_EVENT),
                             ("hook", _SQL_HOOK_ERRORS, HOOK_ERROR_EVENT)):
        args = (c24, event) + (TOOL_ERROR_STATUSES if kind == "tool" else ())
        for name, n in conn.execute(sql, args):
            key = (kind, bound_name(name) or OTHER)  # a NULL name is still an error: `other`
            counts[key] = counts.get(key, 0) + n
    count_rows = tuple((k, n, c) for (k, n), c in sorted(counts.items()))

    rows = []
    for ts, etype, hname, tname, status, code in conn.execute(
            _SQL_ERROR_ROWS, (c24, TOOL_ERROR_EVENT) + TOOL_ERROR_STATUSES + (HOOK_ERROR_EVENT,)):
        is_hook = etype == HOOK_ERROR_EVENT
        rows.append((_bound_ts(ts), etype,
                     bound_name(hname) if is_hook else None,
                     None if is_hook else bound_name(tname),
                     bound_name(status), _int(code) if is_hook else None))

    return StatsRead(OK, "", _windows(now, turn_range), total, surface, hook_rows, tool_rows,
                     cohort, tuple(rows), count_rows)


def collect(index_path, now, *, deadline=None) -> StatsRead:
    """Read the index at `index_path` as of the build time `now` and return what it holds, or the
    named state that says why it holds nothing. NEVER raises: a failure is the state `error`
    with the exception's class name. `deadline` is an absolute `time.monotonic()` value that aborts
    the read (a failure like any other)."""
    now = _utc(now)
    conn = None
    try:
        if not index_path:
            return _empty(NO_INDEX, now)
        try:
            conn = open_index(index_path)
        except sqlite3.OperationalError as exc:
            if isinstance(exc.__cause__, FileNotFoundError):
                return _empty(NO_INDEX, now)
            raise
        if deadline is not None:
            conn.set_progress_handler(lambda: 1 if time.monotonic() >= deadline else 0, 100)
        if not conn.execute("PRAGMA table_info(events)").fetchall():
            return _empty(NO_EVENTS_TABLE, now)
        if conn.execute(_SQL_TOTAL).fetchone()[0] == 0:
            return _empty(NO_EVENTS, now)
        return _read_panels(conn, now)
    except Exception as exc:
        return _empty(ERROR, now, _error_name(exc))
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def no_index(now) -> StatsRead:
    """The read of a build that was given no index (a direct `write_narrow`)."""
    return _empty(NO_INDEX, _utc(now))


# --- what the files carry -------------------------------------------------------------------------


def panel_schema(view) -> dict:
    """{table: columns} of every panel table a file of `view` can carry: panels 1 to 4 and the
    view's own panel 5 form (rows for the own view, counts for a shared one)."""
    extra = _OWN_ONLY_SCHEMA if view == OWN_VIEW else _SHARED_ONLY_SCHEMA
    return {**_COMMON_DATA_SCHEMA, **extra}


def data_schema(view, read) -> dict:
    """The panel tables a file of `view` carries for `read`: none unless the state is `ok`."""
    return panel_schema(view) if read.state == OK else {}


def table_rows(view, read) -> dict:
    """{table: rows} for `view`: `stats_state` and `stats_window` always, the panel tables when ok."""
    rows = {
        "stats_state": [(read.state,)],
        "stats_window": [tuple(w) for w in read.windows],
    }
    if read.state != OK:
        return rows
    rows.update({
        "stats_total": [(read.total,)],
        "stats_surface": [read.surface[0]],
        "stats_hooks": [tuple(r) for r in read.hooks],
        "stats_tools": [tuple(r) for r in read.tools],
        "stats_cohort": [tuple(r) for r in read.cohort],
    })
    if view == OWN_VIEW:
        rows["stats_errors"] = [tuple(r) for r in read.error_rows]
    else:
        rows["stats_error_counts"] = [tuple(r) for r in read.error_counts]
    return rows
