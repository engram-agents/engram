"""The one parser for the checkpoint headers in `session_log.md` (engram#5100 slice 3).

Two processes read the latest checkpoint header: the MCP server (the warm-briefing advisory) and the
engramd owner (the snapshot publish trigger). Both import this function, so they cannot disagree on what
a header is. Stdlib only; never imports engram_core or the server.

Both modes of `engram_lifecycle._checkpoint_internal` append a header: `## Nap (turn N) — <ts>` for a
nap, `## Turn N — <ts>` for a sleep / advance_turn. `<ts>` is `core._now()[:19]`, an always-UTC string
with no offset suffix (for example `2026-09-19T12:16:00`).
"""

from __future__ import annotations

import re
from pathlib import Path

CHECKPOINT_HEADER_RE = re.compile(
    r"^## (?:Nap \(turn \d+\)|Turn \d+) — (\S+)", re.MULTILINE
)


def last_checkpoint_timestamp(log_path: Path) -> str | None:
    """Returns the timestamp string from the MOST RECENT nap-or-sleep
    checkpoint header already present in session_log.md (both `_checkpoint_internal`
    modes write one — "## Nap (turn N) — <ts>" for a nap, "## Turn N — <ts>"
    for a sleep/advance_turn), or None if the file doesn't exist, can't be
    read, or contains no such header yet (e.g. a brand-new install).

    NEVER RAISES -- advisory-only, same philosophy as
    _compute_warm_briefing_advisory itself.

    The server's caller MUST call this BEFORE triggering a new checkpoint write (i.e.
    before _nap_impl / _checkpoint_internal runs) -- _checkpoint_internal
    appends its OWN header to this same file, so calling this helper
    afterward would return the checkpoint's own timestamp instead of the
    PREVIOUS one, making every advisory computation compare a nap against
    itself (always non-stale, defeating the whole fix).
    """
    try:
        with open(log_path, "r", encoding="utf-8") as f:
            content = f.read()
        matches = list(CHECKPOINT_HEADER_RE.finditer(content))
        if matches:
            return matches[-1].group(1)
    except Exception:
        pass
    return None
