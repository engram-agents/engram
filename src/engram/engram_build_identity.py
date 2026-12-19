"""Which build a tree is, and whether a running owner is from it (#5318, part of #2652).

The build writes `build_stamp` and `build_commit` into the plugin root's manifest. The owner reads
them once at start and reports them in `ping`; a caller reads the INSTALLED tree's manifest and
compares the two. Both sides get the same shape checks: the owner's reply is self-reported and
untrusted, and a token that fails them is never echoed. A match is only a staleness signal: it is
not authentication and waives no other check. Stdlib only.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import NamedTuple

from engram_regular_io import open_regular_text

MANIFEST_FILENAME = ".engram-build-manifest.json"
MAX_MANIFEST_BYTES = 1_048_576  # a real manifest is a list of shipped paths, far below this

_SHAPES = {
    "build_stamp": re.compile(r"[0-9]{14}"),
    "build_commit": re.compile(r"g?[0-9a-f]{7,40}"),  # "g": compute_build_version's all-digit form
}

EQUAL = "equal"
STALE = "stale"
UNKNOWN = "unknown"

STALE_LINE = ("ENGRAM: the running owner daemon is from a different build than the installed tree; "
              "restart the owner.")
UNKNOWN_LINE = "ENGRAM: cannot tell which build the running owner daemon is from; restart the owner."


class BuildCheck(NamedTuple):
    outcome: str  # EQUAL, STALE or UNKNOWN
    line: "str | None"  # None only for EQUAL


def _well_formed(key: str, value) -> bool:
    return isinstance(value, str) and _SHAPES[key].fullmatch(value) is not None


def shape_identity(source) -> dict:
    """The well-formed identity tokens in `source`, and nothing else; {} if it is not a dict."""
    if not isinstance(source, dict):
        return {}
    return {key: source[key] for key in _SHAPES if _well_formed(key, source.get(key))}


def read_manifest_identity(tree_dir: "str | Path") -> dict:
    """The identity tokens of the manifest directly in `tree_dir` (never searched for elsewhere).
    A missing, unreadable, non-regular, oversized, non-JSON or non-object manifest gives {}."""
    try:
        with open_regular_text(Path(tree_dir) / MANIFEST_FILENAME, encoding="utf-8") as f:
            data = f.buffer.read(MAX_MANIFEST_BYTES + 1)
        if len(data) > MAX_MANIFEST_BYTES:
            return {}
        return shape_identity(json.loads(data.decode("utf-8")))
    except (OSError, ValueError, RecursionError):
        return {}


def compare_build_identity(owner_reply, tree_identity) -> BuildCheck:
    """Compare a `ping` result with the installed tree's manifest identity. Equality only.

    STALE: a token well-formed on both sides differs. Otherwise UNKNOWN unless the stamp is
    well-formed on both sides and the commit is either well-formed on both or absent from both (a
    token that was sent but is malformed is not an absent one). That last clause holds only for raw
    input: both real producers (the owner and read_manifest_identity) drop malformed values first, so
    through them a commit malformed on both sides leaves a stamp-only comparison."""
    owner, tree = shape_identity(owner_reply), shape_identity(tree_identity)
    if any(key in owner and key in tree and owner[key] != tree[key] for key in _SHAPES):
        return BuildCheck(STALE, STALE_LINE)
    sent = [side for side in (owner_reply, tree_identity) if isinstance(side, dict) and "build_commit" in side]
    commit_settled = not sent or ("build_commit" in owner and "build_commit" in tree)
    if "build_stamp" in owner and "build_stamp" in tree and commit_settled:
        return BuildCheck(EQUAL, None)
    return BuildCheck(UNKNOWN, UNKNOWN_LINE)
