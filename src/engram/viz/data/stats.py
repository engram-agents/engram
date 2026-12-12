"""viz.data.stats — the stats page's data for /api/stats.

engram#5100 slice 4: the five panels are counts the OWNER computes at publish and writes into
its snapshot (slice 5b); this module reads those tables from an open snapshot and never opens a
seat's ``logs/index.db``. Until a file carries the tables the page says "not available from this
snapshot". ``_bounded_parents`` / ``_find_indexer_dir`` below are kept as the pinned copies
``tests/test_bounded_sibling_lookups_3983.py`` compares; nothing in this module uses them to
open anything.

No HTTP, no HTML -- unit-testable in isolation.
"""

from __future__ import annotations

import math
import os
import re
import sqlite3
from pathlib import Path

from . import snapshot_reader as _sr

# Inline copy, not an import: viz/data modules import only the viz package; no tree-root module is guaranteed on sys.path (see the guarded engram_log_indexer import).
# Pinned identical to every other copy by tests/test_bounded_sibling_lookups_3983.py.
def _bounded_parents(here):
    """Directories to search for a sibling runtime file: `here`'s own directory
    up to and INCLUDING its own tree root, nearest first, never above it (#3983).
    The tree root is the nearest ancestor holding engram_core.py (the plugin root
    installed, src/engram/ in a source checkout; an essential-tier file, so every
    build ships it).  server.py is no marker: viz/server.py exists.  With no
    engram_core.py above, only the own directory and its parent are searched
    (the conservative case).  An unreadable directory is skipped
    (never taken for the root), so the walk still ends at the first readable root."""
    chain = []
    for d in here.parents:
        chain.append(d)
        try:
            if (d / "engram_core.py").exists():
                return chain
        except OSError:
            continue  # unreadable: not a root we can see; keep climbing
    return chain[:2]


def _find_indexer_dir(start: Path) -> Path | None:
    """Walk upward from *start* to find the nearest ancestor directory that
    itself contains ``engram_log_indexer.py`` -- the directory to report in
    the "index.db missing" error hint (``python3 <dir>/engram_log_indexer.py``).
    Works whether this module is running from the source tree
    (``src/engram/viz/data/stats.py``, target ``src/engram/``) or a
    built/deployed plugin tree (``plugin_root/viz/data/stats.py``, target
    ``plugin_root/``) -- see data/config.py's ``_find_tools_parent`` for the
    identical pattern applied to a different sibling file. Returns ``None``
    if not found, OR if every candidate directory is unreadable --
    ``Path.is_file()`` raises ``OSError`` (not ``False``) in that case, and
    this function runs at bare module-import time, so the walk must never
    raise (same never-raises shape as _hooklib.resolve_runtime_dir,
    engram-alpha#2671). Guards PER CANDIDATE, not the whole walk in one
    try/except: if the nearest candidate happens to be the unreadable one,
    a whole-walk guard would abort before ever checking a further,
    normally-readable ancestor -- discarding a candidate that would have
    resolved (engram-alpha#2671 review round). The caller falls back to
    ``Path(__file__).resolve().parent`` (this file's own directory) in
    either not-found case -- the same not-quite-right-but-harmless hint
    the original would give if run from an unexpected location, never
    raises.
    """
    for candidate in _bounded_parents(start):  # own tree only (#3983)
        try:
            found = (candidate / "engram_log_indexer.py").is_file()
        except OSError:
            continue
        if found:
            return candidate
    return None


_THIS_DIR = _find_indexer_dir(Path(__file__).resolve()) or Path(__file__).resolve().parent


STATS_TABLES_ABSENT = "not available from this snapshot"

_STATE_WORDS = {
    "no_index": "the seat has no log index (logs/index.db) to count from, so the file carries "
                "no stats panels",
    "no_events_table": "the seat's log index has no events table yet, so the file carries no "
                       "stats panels",
    "no_events": "the seat's log index holds no L1 events yet, so the file carries no stats "
                 "panels",
    "error": "the owner could not read its log index when it published, so the file carries no "
             "stats panels",
}


_ERROR_DETAIL_EVENT = "engram.tool.engram_call"

_REASON_MAX = 80
_UNSAFE_REASON_CHARS = re.compile(r"[^A-Za-z0-9_ .,:()/-]")


def _num(v):
    """A number the page may show: an int or a finite float, else None. A bool, text, bytes, NaN
    and an infinity are None: a published file's text in a numeric column never reaches the
    payload as text (the page puts numbers into HTML, so the payload keeps them numbers)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


def _is_text(v) -> bool:
    return isinstance(v, (str, bytes))


def _reason_text(text, limit: int) -> str:
    """The file's text, made safe to put in a reason: printable ASCII with no HTML
    metacharacter, at most `limit` characters."""
    if isinstance(text, bytes):
        text = text.decode("ascii", "replace")
    return _UNSAFE_REASON_CHARS.sub("?", str(text))[:limit]


def _has_table(conn, name: str) -> bool:
    """True when the file has a table of exactly this name (tested by NAME, never by a query of
    the table itself, so an absent table cannot raise or read as a zero)."""
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (name,)).fetchone() is not None


def _panel(conn, table: str, read):
    """`read(conn)` over `table` when the file has it, else None ("not available" for that panel
    only). A table whose columns are not the published ones is the same: None, never a zero."""
    try:
        if not _has_table(conn, table):
            return None
        return read(conn)
    except sqlite3.Error:
        return None


def _surface(conn):
    row = conn.execute("SELECT fires, latency_min_ms, latency_avg_ms, latency_max_ms, "
                       "fallback_count FROM stats_surface").fetchone()
    if row is None:
        return None
    fires, lo, avg, hi, fallback = row
    if _is_text(fires) or _is_text(fallback):
        return None  # text in a count: this panel is "not available", nothing is computed on it
    fires, fallback = _num(fires) or 0, _num(fallback) or 0
    avg = _num(avg)
    return {
        "fires_7d": fires,
        "latency_min_ms": _num(lo),
        "latency_avg_ms": round(avg, 1) if avg is not None else None,
        "latency_max_ms": _num(hi),
        "fallback_count_7d": fallback,
        "fallback_pct": (100.0 * fallback / fires) if fires else 0.0,
    }


def _total(conn):
    row = conn.execute("SELECT events FROM stats_total").fetchone()
    return _num(row[0]) if row else None


def _hooks(conn):
    return [{"hook_name": r[0], "fires_7d": _num(r[1]),
             "avg_duration_ms": None if _num(r[2]) is None else round(_num(r[2]), 1),
             "error_count_7d": _num(r[3])}
            for r in conn.execute("SELECT hook_name, fires, avg_duration_ms, error_count "
                                  "FROM stats_hooks ORDER BY fires DESC, hook_name")]


def _tools(conn):
    return [{"tool_name": r[0], "result_status": r[1], "n": _num(r[2])}
            for r in conn.execute("SELECT tool_name, result_status, n FROM stats_tools "
                                  "ORDER BY tool_name, n DESC, result_status")]


def _cohort(conn):
    return [{"turn": _num(r[0]), "events": _num(r[1]), "surface_fires": _num(r[2]),
             "tool_calls": _num(r[3]), "hook_fires": _num(r[4])}
            for r in conn.execute("SELECT turn, events, surface_fires, tool_calls, hook_fires "
                                  "FROM stats_cohort ORDER BY turn DESC")]


def _error_rows(conn):
    """Panel 5 of the OWN view: the rows, in the old page's shape (`detail` is the tool's status or
    the hook's exit code)."""
    return [{"ts": r[0], "event_type": r[1], "tool_name": r[3], "hook_name": r[2],
             "detail": r[4] if r[1] == _ERROR_DETAIL_EVENT else f"exit_code={_num(r[5])}"}
            for r in conn.execute("SELECT ts, event_type, hook_name, tool_name, result_status, "
                                  "hook_exit_code FROM stats_errors ORDER BY ts DESC, rowid")]


def _error_counts(conn):
    """Panel 5 of a SHARED view: counts only (kind, name, count)."""
    return [{"kind": r[0], "name": r[1], "count": _num(r[2])}
            for r in conn.execute("SELECT kind, name, count FROM stats_error_counts "
                                  "ORDER BY kind, count DESC, name")]


def _windows(conn):
    return [{"name": r[0], "window_start": r[1], "window_end": r[2], "first_turn": _num(r[3]),
             "last_turn": _num(r[4])}
            for r in conn.execute("SELECT name, window_start, window_end, first_turn, last_turn "
                                  "FROM stats_window ORDER BY rowid")]


def get_stats_data(snapshot) -> dict:
    """The stats page from an open snapshot (`viz.data.snapshot_reader.Snapshot`).

    The five panels are counts the OWNER computes at publish from its own log index and writes
    into the snapshot (slice 5b tables). This reader never opens a seat's `logs/index.db`, the own
    seat's included, and never a second connection: it uses `snapshot.conn` only. The reader's rule
    is the module docstring of `engram_snapshot_stats` ("THE READER'S RULE"), applied in this order:

    1. no `stats_state` table (narrow 2, own/full 1): "not available from this snapshot".
    2. `stats_state` is not `ok`: the state in words. Such a file publishes NO panel table, so none
       is read, and an absent one is never turned into zero counts.
    3. `ok`: each panel table is tested by NAME; an absent (or unreadable) one makes that panel
       None, never a zero. The keys and value shapes are the pre-slice page's (`total_events`,
       `surface`, `hooks`, `tools`, `cohort`), plus `as_of` (the file's `snapshot_meta.built_at`)
       and `windows` (`stats_window`: what period each panel covers). Panel 5 is `errors` (rows,
       the OWN view only) or `error_counts` (counts, the shared views only), never both.
    """
    conn = snapshot.conn
    try:
        if not _has_table(conn, "stats_state"):
            return {"empty": True, "reason": STATS_TABLES_ABSENT}
        row = conn.execute("SELECT state FROM stats_state").fetchone()
        state = row[0] if row else None
    except sqlite3.Error as exc:
        # A read that raises on an accepted file is the one named state, never SQLite's text.
        state = _sr.unreadable_state(snapshot, "stats", exc)
        return {"empty": True, "reason": state["error"], **state}
    if state != "ok":
        if isinstance(state, str) and state in _STATE_WORDS:
            return {"empty": True, "reason": f"{state}: {_STATE_WORDS[state]}"}
        # Not a state this viz knows: say so, with at most a short safe fragment of what the file
        # said, so the page never shows (or sends) the file's own text unescaped.
        head = "unknown: this viz does not know the stats state in the file ("
        room = _REASON_MAX - len(head) - 1
        return {"empty": True, "reason": head + _reason_text(state, room) + ")"}
    out: dict = {
        "as_of": getattr(snapshot, "built_at", None),
        "windows": _panel(conn, "stats_window", _windows),
        "total_events": _panel(conn, "stats_total", _total),
        "surface": _panel(conn, "stats_surface", _surface),
        "hooks": _panel(conn, "stats_hooks", _hooks),
        "tools": _panel(conn, "stats_tools", _tools),
        "cohort": _panel(conn, "stats_cohort", _cohort),
    }
    if snapshot.view == "own":
        out["errors"] = _panel(conn, "stats_errors", _error_rows)
    else:
        out["error_counts"] = _panel(conn, "stats_error_counts", _error_counts)
    return out
