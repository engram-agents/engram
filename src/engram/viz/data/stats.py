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

import os
import sqlite3
from pathlib import Path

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
    "error": "the owner could not read its log index when it published, so the file carries no "
             "stats panels",
}


def get_stats_data(snapshot) -> dict:
    """The stats page from an open snapshot (`viz.data.snapshot_reader.Snapshot`).

    The five panels are counts the OWNER computes at publish from its own log index and writes
    into the snapshot (slice 5b tables, merged: `stats_state`, `stats_window` and the `stats_*` panel
    tables). This reader never opens a seat's `logs/index.db`, the own seat's included, so there
    is no second kind of live read beside the snapshot path. A file without those tables says
    "not available from this snapshot"; a file whose `stats_state` names why it has no panels
    says so in words. Empty-data states are explicit so the UI renders a placeholder rather than
    a blank card.
    """
    conn = snapshot.conn
    try:
        has_state = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='stats_state'"
        ).fetchone()
        if not has_state:
            return {"empty": True, "reason": STATS_TABLES_ABSENT}
        row = conn.execute("SELECT state FROM stats_state").fetchone()
        state = row[0] if row else None
    except sqlite3.Error as exc:
        return {"empty": True, "reason": f"{STATS_TABLES_ABSENT} ({exc})"}
    if state != "ok":
        words = _STATE_WORDS.get(state, f"the file says its stats state is {state!r}")
        return {"empty": True, "reason": f"{state}: {words}"}
    # `ok`: the panel tables are present (the 5b writer has merged). Rendering them is not built
    # in this slice; say so rather than show nothing. Follow-up, to be scoped with the contract
    # author.
    return {"empty": True,
            "reason": f"{STATS_TABLES_ABSENT}: the file carries stats panels, but this viz "
                      "version does not read them yet"}
