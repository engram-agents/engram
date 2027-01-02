"""engram_observation — family A: evidence / observation ingestion.

Extracted from server.py as part of #872 wave 9 (the LAST extraction wave).

Family A covers the provenance-guard machinery — the substrate's honesty
layer.  Three impls ride this wave:

  _add_evidence_impl      — evidence node creation with URL guards (TLD,
                            DNS, committed-before-cite).
  _add_observation_impl   — single observation with verbatim quote check,
                            per-observation file versioning, dedup/polarity.
  _add_observation_batch_impl — bulk variant sharing one evidence node.

``engram_add_evidence`` is a NON-REGISTERED tool-shaped function that was
deliberately omitted from @mcp.tool in server.py (wave-0 D7 invariant).
Its body has been extracted here as ``_add_evidence_impl``; the
non-registered delegating shell remains in server.py.  The MCP schema must
never list ``engram_add_evidence`` — gate 1 proves this.

A-local helpers (all verified A-internal — zero consumers outside family A
on the wave-7 tip):
  _get_polarity_config
  _compute_polarity_alerts
  _extract_domain
  _check_yellow_card
  _format_yellow_warning
  _escape_for_source
  _decode_from_source
  _find_near_matches
  _capture_file_version
  _verify_quote_in_source

NOT moved (already in engram_core since wave 1):
  _git_sha_for_file  — core helper
  _infer_source_type — core helper

Constants: all dedup/polarity constants (DEDUP_TOP_K, POLARITY_DEFAULT_*,
etc.) are in engram_core; family A accesses them via ``core.X`` at call time.
VALID_QUOTE_TYPES and VALID_SOURCE_CLASSES are in engram_confidence; imported
from server.py at module level and accessible via the call-chain (they are
already on the server module's namespace — family A is called FROM server
wrappers that supply these constants locally). See NXDOMAIN_ERRNOS below for
the one A-local socket-errno constant.

NXDOMAIN_ERRNOS is an A-local constant: it is computed once at import time
from socket errno codes and used exclusively by _add_evidence_impl's DNS
guard. It is not in engram_core because it requires ``import socket`` at
module level and is consumed only within this family.

House rules (wave pattern):
  - Shared state ONLY via ``import engram_core as core`` + call-time ``core.X``.
  - No ``from engram_core import`` (Rule A of the seam gate).
  - No module-level assignment of any of the 14 MUTABLE_NAMES from engram_core
    (Rule B of the seam gate).
  - Stateless module: no mutable global state beyond constants.
  - No import of server.py (acyclic: family modules must not import server).

Module / tool name collision: ``engram_add_observation`` and
``engram_add_observation_batch`` are @mcp.tool-decorated names in server.py.
Importing this module as a bare name would shadow them at delegation time.
Caller (server.py) uses the alias form::

    import engram_observation as _observation_mod
"""

from __future__ import annotations

import contextlib
import difflib
import errno
import hashlib
import json
import logging
import math
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import types
import unicodedata
from datetime import date
from datetime import datetime as _datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import engram_core as core
from engram_anchoring import anchor as _anchor_claim
from engram_anchoring import LOW_QUOTE_CLAIM_SIMILARITY
from engram_anchoring import quote_claim_similarity as _quote_claim_similarity
from engram_log_emitter import Emitter, emit_if_initialized

# alpha #2574 WS5: engram_telemetry_store.py ships at tier=convenience (WS1's
# own tiering judgment call -- src/build/packaging/tiers.json), while THIS
# file ships at tier=essential. A plain top-level import here would make an
# essential-tier module hard-depend on a convenience-tier one, breaking an
# Essential-only build (tests/test_tiers_manifest.py's
# test_import_dep_tier_consistency enforces exactly this). Guarded import +
# no-op stub keeps this module's own tool functions gating-nothing-T1
# (docs/internal/2574-telemetry-design.md §8) even if the store ships without it.
try:
    from engram_telemetry_store import write_telemetry_record
except Exception:  # pragma: no cover -- import-failure fallback
    def write_telemetry_record(manifest_id, event_type, fields=None):
        return False

# VALID_QUOTE_TYPES and VALID_SOURCE_CLASSES come from engram_confidence via
# server.py imports.  Family A receives them as arguments or via the function
# signatures it delegates to; it does not need to import engram_confidence
# directly because the validation is done here at the impl level and the
# constants are the same objects (imported once at server startup).
# Import them directly so this module is self-contained and testable in
# isolation.
from engram_confidence import VALID_QUOTE_TYPES, VALID_SOURCE_CLASSES


# ---------------------------------------------------------------------------
# A-local constants
# ---------------------------------------------------------------------------

# DNS errno values that indicate a domain definitively does not exist.
# Computed once at import time — errno codes are fixed constants, not runtime
# state.  Used only by _add_evidence_impl's DNS guard.
NXDOMAIN_ERRNOS = {
    socket.EAI_NONAME,
    getattr(socket, "EAI_NODATA", -5),  # not defined on all platforms
}

# Stable-ID pattern for standpoint_author_id (#1348 convention).
# Valid forms: pn_\d+ (in-graph person node) or <prefix>:<value> (namespaced
# string such as orcid:…, doi-author:…, domain:handle).  Compiled once at
# import time — same pattern as _LINEAGE_RE in engram_core.
_STABLE_ID_RE = re.compile(r"^pn_\d+$|^[a-z][a-z0-9-]*:.+$")

# What the similar-observation search asks the helper for: the node types it looks at and the columns each match
# carries. The write and the owner's read of the same search both pass exactly this, so they cannot drift apart.
SIMILAR_OBSERVATION_SEARCH = types.MappingProxyType({
    "type_filter": frozenset({"observation_factual", "observation_predictive"}),
    "extra_columns": ("evidence_id", "recall_summary", "recall_keywords"),
})

# Write-time quote floor (#4134, part of #4050): a quote under this many
# STRIPPED CHARACTERS is a receipt, not evidence anyone can scan. Refused unless
# it is the whole source unit (see _short_quote_error). Read at call time.
MIN_QUOTE_CHARS = 10


# ---------------------------------------------------------------------------
# A-local helpers
# ---------------------------------------------------------------------------

def _get_polarity_config() -> dict:
    """Get NLI polarity-dedup config (config.json `polarity` section).

    Returns dict with keys: enabled (bool), model (str), threshold (float),
    min_similarity_for_check (float). Falls back to defaults if config
    absent.

    `enabled` defaults to FALSE as of 2026-05-15 (per Lei: polarity
    parallel-mode — feature is not fully calibrated yet, the bake-off winner is
    a 1.5GB GPU model that's slow/unavailable on Macs without GPU, and
    issue #106 documents a high false-positive "wolf-cry" rate on real
    usage. Opt-in for users who explicitly want it AND have the hardware).
    Disabled if `ENGRAM_NO_POLARITY` env var is set (test-mode escape
    hatch so tests don't have to download a 1.5GB model).

    To enable: set `polarity.enabled = true` in `~/.engram/config.json` ($ENGRAM_HOME).
    """
    defaults = {
        "enabled": False,
        "model": core.POLARITY_DEFAULT_MODEL,
        "threshold": core.POLARITY_DEFAULT_THRESHOLD,
        "min_similarity_for_check": core.POLARITY_DEFAULT_MIN_SIMILARITY_FOR_CHECK,
    }
    if os.environ.get("ENGRAM_NO_POLARITY"):
        defaults["enabled"] = False
        return defaults
    if core.CONFIG_PATH.exists():
        try:
            config = core._config_io.read_config_json(core.CONFIG_PATH)
            user = config.get("polarity", {})
            if isinstance(user, dict):
                merged = dict(defaults)
                merged.update(user)
                return merged
        except (core._config_io.ConfigUnreadableError, OSError):
            pass
    return defaults


def _get_standpoint_config() -> dict:
    """Get standpoint write-gate config (config.json `standpoint` section).

    Returns dict with key: author_id_hard_gate (bool). Falls back to the
    default if config absent. Same read-with-fallback shape as
    _get_polarity_config — read on demand (no caching) so config edits take
    effect on the next call without a server restart.

    `author_id_hard_gate` defaults to TRUE (#1827 layer 1): the #1348
    warn-not-reject advisory was measured insufficient at n=4 seats (see the
    measurements recorded on issue #1827) — the check exists, renders, and
    the mis-stamps happen anyway. Approved ruling (recorded on #1827): hard
    gate acceptable, cross-standpoint writes are rare, correctness dominates.
    Set to false as a migration-era escape hatch to restore the pre-#1827
    warn-only behavior byte-for-byte.
    """
    defaults = {"author_id_hard_gate": True}
    if core.CONFIG_PATH.exists():
        try:
            config = core._config_io.read_config_json(core.CONFIG_PATH)
            user = config.get("standpoint", {})
            if isinstance(user, dict):
                merged = dict(defaults)
                merged.update(user)
                return merged
        except (core._config_io.ConfigUnreadableError, OSError):
            pass
    return defaults


def _find_person_repair_hint(conn: sqlite3.Connection, offending: str) -> Optional[str]:
    """Fuzzy-match an offending standpoint_author_id string against current
    person nodes' name + aliases, for the #1827 reject-message repair hint.

    Reuses the same current-person-node scan _add_observation_impl already
    runs for its Stage-1 person-mention suggestion (name/aliases from
    metadata), but compares the WHOLE offending string against each
    candidate name/alias (difflib.get_close_matches) rather than searching
    for a name inside a longer claim — offending is a short standpoint-ID
    string, not a sentence.

    Returns a rendered hint string ("did you mean pn_XXXX (<name>)? Or mint
    one: engram_add_person.") or None if no person node is current, or no
    candidate is close enough to be worth suggesting.
    """
    try:
        person_rows = conn.execute(
            "SELECT id, metadata FROM nodes WHERE type = 'person' AND is_current = 1"
        ).fetchall()
    except sqlite3.Error:
        return None

    candidates: dict[str, str] = {}  # name/alias (lowercase) -> person_id
    display: dict[str, str] = {}  # name/alias (lowercase) -> original-case name for display
    for prow in person_rows:
        pmeta = core._metadata_dict(prow["metadata"])
        pname = pmeta.get("name", "")
        paliases = pmeta.get("aliases", [])
        vocab = [pname] + (paliases if isinstance(paliases, list) else [])
        for term in vocab:
            # Non-string terms (legacy/hand-edited/migration-sourced metadata
            # can carry ints/None/dicts in aliases) must degrade to the plain
            # reject message, never crash the gate (PR #1979 review).
            if not isinstance(term, str) or not term:
                continue
            candidates[term.lower()] = prow["id"]
            display[term.lower()] = pname if isinstance(pname, str) else prow["id"]

    if not candidates:
        return None

    matches = difflib.get_close_matches(
        offending.lower(), candidates.keys(), n=1, cutoff=0.6
    )
    if not matches:
        return (
            "No existing person node's name/aliases resembles this ID. Mint "
            "one: engram_add_person."
        )
    matched_term = matches[0]
    person_id = candidates[matched_term]
    person_name = display[matched_term]
    return f"Did you mean {person_id} ({person_name})? Or mint one: engram_add_person."


def _compute_polarity_alerts(
    new_claim: str, candidates: list
) -> dict:
    """Batched polarity scoring for the action-hint loop.

    Args:
        new_claim: The claim being added.
        candidates: List of dicts with at least 'id', 'claim', 'similarity'
            (the same shape as similar_matches in _add_observation_impl).

    Returns:
        Dict mapping candidate id → POLARITY_ALERT prefix string for any
        candidate where polarity NLI fired. Candidates not in the dict had
        no alert (either filtered by sim floor, polarity disabled, or NLI
        score below threshold). All remaining candidates are scored in a
        single batched forward pass.

    Filtering preserves the same skip-on-floor optimization the per-pair
    path had: candidates with sim < min_similarity_for_check are excluded
    from the batch entirely, so we never pay NLI inference cost on truly
    unrelated pairs.

    Safe-fail: if polarity is disabled, the model fails to load, or
    score_batch returns None, returns an empty dict.
    """
    cfg = _get_polarity_config()
    # Fallback default is False to match the policy default in
    # _get_polarity_config(). In practice this is dead code because that
    # function always populates "enabled" from its defaults dict, but
    # keeping the fallback semantically aligned protects against a future
    # refactor that returns a partial dict.
    if not cfg.get("enabled", False):
        return {}
    min_sim = float(cfg.get("min_similarity_for_check", core.POLARITY_DEFAULT_MIN_SIMILARITY_FOR_CHECK))
    threshold = float(cfg.get("threshold", core.POLARITY_DEFAULT_THRESHOLD))
    model_name = cfg.get("model", core.POLARITY_DEFAULT_MODEL)

    eligible = []
    for c in candidates:
        sim = c.get("similarity")
        if sim is None or sim < min_sim:
            continue
        if not c.get("claim"):
            continue
        eligible.append(c)
    if not eligible:
        return {}

    pairs = [(new_claim, c["claim"]) for c in eligible]
    scores = core._nli_classifier.score_batch(pairs, model_name)
    if scores is None or len(scores) != len(eligible):
        return {}

    alerts = {}
    for c, p_contra in zip(eligible, scores):
        # score_batch returns floats only (None case caught above) — no
        # None-element check needed here.
        if p_contra < threshold:
            continue
        alerts[c["id"]] = (
            f"POLARITY_ALERT — NLI flags potential contradiction (p={p_contra:.2f}). "
            f"Consider engram_contradict if this claim genuinely contradicts. "
        )
    return alerts


def _extract_domain(url: str) -> str:
    """Extract domain from a URL."""
    try:
        parsed = urlparse(url)
        domain = parsed.hostname or ""
        # Remove www. prefix
        if domain.startswith("www."):
            domain = domain[4:]
        return domain
    except Exception:
        return ""


def _check_yellow_card(domain: str):
    """Return the matching yellow-card config entry (dict) or None.

    Yellow-carded domains are sources we've judged unreliable as independent
    evidence (AI-aggregators, content farms, known-hallucinating surfaces).
    Populated in ~/.engram/config.json ($ENGRAM_HOME) under `yellow_domains` as a list of
    {domain, reason, engram_node} entries. Suffix-matched like trust_pool so
    subdomains inherit the flag.
    """
    if not domain:
        return None
    try:
        config = core._config_io.read_config_json(core.CONFIG_PATH)
    except Exception:
        return None
    for entry in config.get("yellow_domains", []):
        if isinstance(entry, dict) and entry.get("domain") and domain.endswith(entry["domain"]):
            return entry
    return None


def _format_yellow_warning(match: dict) -> str:
    """Format a yellow-card warning string for inclusion in tool responses."""
    d = match.get("domain", "?")
    reason = (match.get("reason", "flagged unreliable") or "").rstrip(".")
    ref = match.get("engram_node", "")
    msg = f"YELLOW-CARD SOURCE: '{d}' — {reason}."
    if ref:
        msg += f" See {ref} for rationale."
    msg += " Track down to primary sources before treating observations rooted here as independent evidence."
    return msg


def _normalize_for_equivalence(text: str) -> str:
    """Normalize text for equivalence-class quote matching (#1287).

    Applied SYMMETRICALLY to both the quote and the source, so it can only
    forgive presentational differences — never let a paraphrase pass, since
    differing words survive normalization. Folds: Unicode NFC; curly→straight
    quotes; em/en/figure-dash→hyphen; non-breaking & thin unicode spaces→space;
    zero-width space→removed; all whitespace runs (incl. newlines/tabs)→single
    space; strips ends.

    NOTE: deliberately does NOT support elision/ellipsis skipping — see #1287.
    """
    import unicodedata
    import re
    t = unicodedata.normalize("NFC", text)
    # Curly / typographic quotes → ASCII
    t = t.translate({
        0x2018: 0x27, 0x2019: 0x27, 0x201A: 0x27, 0x201B: 0x27,  # ' ' ‚ ‛ -> '
        0x2032: 0x27,                                              # prime ′ -> '
        0x201C: 0x22, 0x201D: 0x22, 0x201E: 0x22, 0x201F: 0x22,  # " " „ ‟ -> "
        0x2033: 0x22,                                              # double prime ″ -> "
    })
    # Dashes → hyphen-minus
    t = t.translate({0x2012: 0x2D, 0x2013: 0x2D, 0x2014: 0x2D, 0x2015: 0x2D})
    # Non-breaking / specialty spaces → regular space; zero-width → removed
    t = (t.replace(" ", " ")   # NO-BREAK SPACE
          .replace(" ", " ")   # NARROW NO-BREAK SPACE
          .replace(" ", " ")   # THIN SPACE
          .replace(" ", " ")   # FIGURE SPACE
          .replace("​", ""))   # ZERO WIDTH SPACE
    # Collapse all whitespace runs (incl. newlines, tabs) to a single space; strip
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _escape_for_source(text: str, file_path: str) -> str:
    """Escape text to match how it appears in a source file's raw content.

    Different file formats encode special characters differently.
    This function transforms human-readable text into the escaped form
    that would appear in the raw file, enabling direct substring search
    without parsing the entire file.

    Uses ensure_ascii=False so non-ASCII characters (em dashes, accented
    letters, CJK, etc.) are preserved as UTF-8 — matching modern JSON
    writers. The verify function tries the ASCII-escaped form as a fallback.
    """
    if file_path.endswith((".jsonl", ".json")):
        # JSON escaping: quotes become \", newlines become \\n, etc.
        # json.dumps wraps in quotes — strip them to get the inner escaped form.
        # ensure_ascii=False preserves Unicode chars as literal UTF-8.
        return json.dumps(text, ensure_ascii=False)[1:-1]
    # Future: XML/HTML escaping, etc.
    return text  # Plain text, markdown, code — no escaping needed


def _decode_from_source(text: str, file_path: str) -> str:
    """Decode escaped text from a source file back to human-readable form.

    Reverse of _escape_for_source: takes a substring extracted from a raw
    file and decodes format-specific escaping back to plain text.

    Uses regex instead of json.loads because the input is a partial fragment
    (not a valid JSON string) — it may contain structural characters like
    "},{"uuid": that would cause json.loads to fail.
    """
    if file_path.endswith((".jsonl", ".json")):
        import re
        _JSON_UNESC = {
            '"': '"', '\\': '\\', '/': '/', 'n': '\n',
            'r': '\r', 't': '\t', 'b': '\b', 'f': '\f',
        }
        return re.sub(
            r'\\(.)',
            lambda m: _JSON_UNESC.get(m.group(1), '\\' + m.group(1)),
            text,
        )
    return text


def _find_near_matches(
    content: str, escaped: str, file_path: str, max_matches: int = 3,
    context_chars: int = 150,
) -> list[dict]:
    """Find near matches for a quote in file content.

    Splits the escaped search text into words, finds the longest consecutive
    word subsequence that appears in the content, and returns surrounding
    context. Results are decoded back to human-readable form.
    """
    words = escaped.split()
    if not words:
        return []

    # Try progressively shorter consecutive word sequences
    matches = []
    for length in range(len(words), 0, -1):
        if matches:
            break
        for start in range(len(words) - length + 1):
            fragment = " ".join(words[start:start + length])
            idx = content.find(fragment)
            if idx != -1 and len(fragment) >= 15:
                # Extract context around the match
                ctx_start = max(0, idx - context_chars)
                ctx_end = min(len(content), idx + len(fragment) + context_chars)
                raw_context = content[ctx_start:ctx_end]
                # Trim to word boundaries to avoid partial escape sequences
                if ctx_start > 0:
                    space = raw_context.find(" ")
                    if space != -1 and space < context_chars:
                        raw_context = raw_context[space + 1:]
                if ctx_end < len(content):
                    space = raw_context.rfind(" ")
                    if space != -1 and space > len(raw_context) - context_chars:
                        raw_context = raw_context[:space]
                decoded = _decode_from_source(raw_context, file_path)
                matches.append({
                    "matched_words": length,
                    "total_words": len(words),
                    "context": decoded,
                })
                if len(matches) >= max_matches:
                    break
    return matches


# Content-addressed evidence archive root (#1253). Mirrors the engram-snapshot
# CLI's resolution exactly: $ENGRAM_EVIDENCE_ARCHIVE override, else
# $ENGRAM_HOME/evidence-archive. Files here are named by their sha256 content
# hash, which makes them immutable-by-construction.
EVIDENCE_ARCHIVE_ROOT = (
    os.environ.get("ENGRAM_EVIDENCE_ARCHIVE")
    or str(core.DATA_DIR / "evidence-archive")
)


def _content_addressed_archive_hash(abs_file: str) -> str:
    """If abs_file is a content-addressed evidence-archive file whose name
    matches its actual content hash, return that hash; else return "".

    Content-addressing provides the SAME immutability guarantee the
    committed-before-cite guard exists for, by a different mechanism: the
    filename IS the sha256 of the bytes, so the cited content can never change
    without the path changing too. This lets the deferred-commit path
    (#1253, Lei's ruling) cite an archive file at content_hash time — before
    the git commit that backfills its git_sha at nap — WITHOUT losing the
    immutability the guard protects. The check is scoped to the archive root,
    so all OTHER file:// citations (working-tree files whose bytes can mutate)
    keep the commit guard unchanged.
    """
    try:
        # realpath (not abspath) resolves symlinks, so the scope check enforces
        # the tighter invariant "the actual bytes live inside the archive root"
        # — a symlink planted in the archive that points outside is rejected.
        archive_root = os.path.realpath(EVIDENCE_ARCHIVE_ROOT)
        af = os.path.realpath(abs_file)
        # Must live under the archive root (reject path-traversal / symlink-out).
        if os.path.commonpath([archive_root, af]) != archive_root:
            return ""
        # Basename stem must be a 64-char lowercase-hex sha256.
        stem = os.path.basename(af).split(".", 1)[0]
        if len(stem) != 64 or any(c not in "0123456789abcdef" for c in stem):
            return ""
        # And it must actually hash to its name (cheap re-verification; this is
        # the integrity gate that replaces the commit-freeze for archive files).
        with open(af, "rb") as fh:
            actual = hashlib.sha256(fh.read()).hexdigest()
        return actual if actual == stem else ""
    except (OSError, ValueError):
        return ""


_MAX_SYMLINK_EXPANSIONS = 40


def _resolve_with_trace(path: str) -> "tuple[str, list[str]]":
    """Resolve `path` exactly as the OS does, recording every symlink crossed.

    Returns (physical_path, links). `path` is made absolute by joining the cwd
    if relative, WITHOUT normpath/abspath: `..` is applied to the PHYSICAL path
    built so far (so `repo/link/../f.md` is the parent of what `link` points at,
    not `repo/f.md`). Each component that is a symlink is recorded as the
    absolute physical path of the LINK itself, then replaced by its target and
    the walk continues (a relative target resolves against the link's
    directory). A missing FINAL component is kept as written (the caller's
    existence check reports it); anything the OS would refuse earlier raises as
    the OS does: OSError(ENOENT) when a component that must be a directory is
    missing, OSError(ENOTDIR) when it exists but is not a directory (a trailing
    slash, `/.` or `/..` after a regular file, or a path continuing past one).
    More than _MAX_SYMLINK_EXPANSIONS links raises OSError(ELOOP), so a loop is
    a clean rejection rather than a hang.
    """
    if not os.path.isabs(path):
        path = os.path.join(os.getcwd(), path)
    pending = path.split(os.sep)[::-1]  # a stack: next component is pending[-1]
    resolved = os.sep
    links: list = []
    while pending:
        comp = pending.pop()
        # Consuming ANY further component (even "", "." or "..") means `resolved`
        # is being used as a directory; the OS refuses when it is not one.
        if not os.path.isdir(resolved):
            code = errno.ENOTDIR if os.path.lexists(resolved) else errno.ENOENT
            raise OSError(code, os.strerror(code), path)
        if comp in ("", "."):
            continue
        if comp == "..":
            resolved = os.path.dirname(resolved)
            continue
        candidate = os.path.join(resolved, comp)
        if os.path.islink(candidate):
            if len(links) >= _MAX_SYMLINK_EXPANSIONS:
                raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), path)
            links.append(candidate)
            target = os.readlink(candidate)
            if os.path.isabs(target):
                resolved = os.sep
            pending.extend(target.split(os.sep)[::-1])
        else:
            resolved = candidate
    return resolved, links


def _hash_mismatch_error(supplied: str, computed: str) -> Optional[str]:
    """Return an error message if a caller-supplied content_hash (stripped,
    compared case-insensitively) differs from the computed sha256; else None.
    An empty / whitespace-only supplied value means "none supplied" (#2222)."""
    supplied = (supplied or "").strip()
    if supplied and supplied.lower() != computed:
        return (
            f"The supplied content_hash '{supplied}' does not match the file's "
            f"bytes: the sha256 of the file is '{computed}'. The server computes "
            "the hash itself for a file:// source; omit content_hash or pass the "
            "computed value."
        )
    return None


def _capture_file_version(url: str, content_hash: str = "", git_sha: str = "", source_repo: str = "", repo_path: str = "") -> dict:
    """Validate a file:// URL is citable and capture its version state.

    Used by both evidence creation (for the "must be committed before cite"
    guard) and observation creation (for the per-observation version metadata
    introduced by the evidence-block refactor derivation). Replaces the old inline block in engram_add_evidence.

    Behavior:
      - Non file:// URLs: returns ok=True, no version data, no validation here.
      - file:// URLs that don't exist: returns error.
      - file:// URLs outside any git repo: returns ok=True, no version data
        (versioning enforcement only applies inside git).
      - file:// URLs in a git repo with uncommitted changes (untracked,
        modified, staged): returns error explaining what's wrong.
      - file:// URLs in a git repo, clean: returns ok=True with computed
        content_hash (sha256 of working-tree file) and git_sha (HEAD if not
        provided). If git_sha was provided, verifies the file exists at that
        revision; returns error if not.
      - The sha256 is always computed from the file's bytes (committed path
        and content-addressed archive path). A caller-supplied content_hash
        is compared with it, case-insensitively; a mismatch returns an error
        naming both values (#2222). On equality the computed lower-case value
        is returned.

    Returns a dict with keys:
      - ok (bool): True if validation passed
      - error (str | None): error message if ok=False
      - content_hash (str): sha256 hash, or "" if not applicable
      - git_sha (str): commit SHA, or "" if not applicable
    """
    _HONESTY_REMINDER = (
        "\n\nRemember: cheating blinds you. A fabricated URL corrupts your own memory "
        "and every future step built on it. If the real source is hard to find, "
        "raise the problem transparently — never solve it with a shortcut. (the provenance axiom)"
    )

    if not url.startswith("file://"):
        return {"ok": True, "error": None, "content_hash": "", "git_sha": ""}

    file_path = url[7:]
    if not os.path.isabs(file_path):
        return {
            "ok": False,
            "error": (
                "file:// evidence URL must be an absolute path; got relative "
                f"'{file_path}'. A relative path is cwd-dependent and not stably "
                "re-verifiable — cite the absolute path." + _HONESTY_REMINDER
            ),
            "content_hash": "",
            "git_sha": "",
        }
    try:
        physical, links = _resolve_with_trace(file_path)
    except OSError as e:
        if e.errno in (errno.ENOENT, errno.ENOTDIR):
            # The OS cannot open this path either: same rejection as a missing file.
            return {
                "ok": False,
                "error": (
                    f"File not found: '{file_path}'. Evidence URLs with file:// must "
                    "point to existing files. If citing a conversation, use the "
                    "JSONL transcript file path instead." + _HONESTY_REMINDER
                ),
                "content_hash": "",
                "git_sha": "",
            }
        return {
            "ok": False,
            "error": (
                f"Cannot resolve the symlinks in '{file_path}': {e.strerror or e} "
                "(a symlink loop, or more than "
                f"{_MAX_SYMLINK_EXPANSIONS} links on the path). Cite a path that resolves."
                + _HONESTY_REMINDER
            ),
            "content_hash": "",
            "git_sha": "",
        }
    # Both halves: the cited path as the OS opens it, and the physical path the
    # walk reached. The walk fails where the OS fails; the cited-path check is
    # defense in depth, because _verify_quote_in_source skips the quote check
    # for a cited path that does not exist.
    if not (os.path.exists(file_path) and os.path.exists(physical)):
        return {
            "ok": False,
            "error": (
                f"File not found: '{file_path}'. Evidence URLs with file:// must "
                "point to existing files. If citing a conversation, use the "
                "JSONL transcript file path instead." + _HONESTY_REMINDER
            ),
            "content_hash": "",
            "git_sha": "",
        }

    # Evidence is bytes: the physical path must be a regular file. A directory
    # (or anything else that is not a file) has no content to hash or quote, and
    # `git cat-file -e <sha>:<dir>` would succeed for it (a tree object) — so this
    # fires before any content_hash / open() / git logic, for every caller (#3393).
    if not os.path.isfile(physical):
        return {
            "ok": False,
            "error": (
                f"Evidence must be a file: '{file_path}' is not a regular file "
                f"(it resolves to '{physical}'). Cite a file inside it instead."
                + _HONESTY_REMINDER
            ),
            "content_hash": "",
            "git_sha": "",
        }

    cross_repo = bool(source_repo and repo_path)
    # When source_repo is provided, run git operations from that repo root
    # instead of the directory inferred from the file path. This lets the
    # caller verify a file against a secondary repo (e.g. the plugin source
    # tree) when the file's containing directory resolves to a different repo
    # (e.g. the ~/.engram ($ENGRAM_HOME) data repo where plugin files are untracked).
    if source_repo:
        git_cwd = os.path.abspath(source_repo)
        if not os.path.isdir(git_cwd):
            return {
                "ok": False,
                "error": f"source_repo '{source_repo}' is not a directory." + _HONESTY_REMINDER,
                "content_hash": "",
                "git_sha": "",
            }
    else:
        # The PHYSICAL directory of the file: the one place the bytes live.
        git_cwd = os.path.dirname(physical)
    _git_at = lambda cwd, *args, env=None: subprocess.run(
        [core.GIT_EXE, *args], cwd=cwd, capture_output=True, text=True, timeout=core.GIT_TIMEOUT,
        env=env,
    )
    # Link classification matches git's English "not a git repository", so it
    # runs under the C locale; the rest of the environment is inherited.
    _c_locale_env = {**os.environ, "LC_ALL": "C", "LANG": "C"}
    _file_git = lambda *args: _git_at(git_cwd, *args)

    def _reject(message: str) -> dict:
        return {"ok": False, "error": message + _HONESTY_REMINDER, "content_hash": "", "git_sha": ""}

    def _outside_repo_rejection(real_file: str) -> dict:
        # A committed in-repo symlink whose target lies outside the repo: git
        # cannot vouch for the target, so name the cause rather than let
        # `git status` (exit 128) and cat-file fail on a '../' path.
        return _reject(
            f"File '{file_path}' resolves outside the repository "
            f"(to '{real_file}'). File-based evidence must live inside "
            "the git repository so it is verifiable at the claimed revision. "
            "Cite a file that is committed inside the repo."
        )

    # Link check (#3292). The cited path was resolved ONCE, physically, above;
    # every symlink that resolution crossed is in `links`. A link outside every
    # git work tree is environment (macOS /var -> /private/var, a ~/link) and
    # is ignored. A link inside a work tree W is part of what the citation
    # relies on, so it must be tracked in W and clean there: an untracked or
    # retargeted link could otherwise vouch for committed bytes it merely
    # points at.
    in_tree_links = []  # (link path, work tree root, link path relative to it)
    if not cross_repo:
        for link in links:
            link_dir = os.path.dirname(link)
            try:
                top = _git_at(link_dir, "rev-parse", "--show-toplevel", env=_c_locale_env)
            except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
                # Fail closed: an unanswered classification is not "environment".
                return _reject(
                    f"Cannot classify the symlink '{link}' on the cited path: git "
                    f"could not be run ({type(e).__name__}). A link that cannot be "
                    "classified cannot be trusted to vouch for the file it points "
                    "at, so the citation cannot be accepted."
                )
            if top.returncode != 0:
                # Only git's genuine "not a git repository" answer makes a link
                # environment; any other failure must not read as one.
                if "not a git repository" in (top.stderr or "").lower():
                    continue
                git_err = (top.stderr or "").strip()[:300] or "no stderr output"
                return _reject(
                    f"Cannot classify the symlink '{link}' on the cited path: "
                    f"git rev-parse --show-toplevel failed (exit {top.returncode}): "
                    f"{git_err}. A link that cannot be classified cannot be trusted "
                    "to vouch for the file it points at, so the citation cannot be "
                    "accepted."
                )
            work_tree = os.path.realpath(top.stdout.strip())
            real_dir = os.path.realpath(link_dir)
            if os.path.commonpath([work_tree, real_dir]) != work_tree:
                continue
            rel_link = os.path.relpath(os.path.join(real_dir, os.path.basename(link)), work_tree)
            tracked = _git_at(work_tree, "ls-files", "--error-unmatch", "--", rel_link)
            if tracked.returncode != 0:
                return _reject(
                    f"The cited path goes through the symlink '{link}', which is "
                    f"untracked (not yet added to git) in '{work_tree}'. An uncommitted "
                    "symlink cannot vouch for the file it points at. Commit the "
                    "symlink first, or cite the file's real path."
                )
            link_status = _git_at(work_tree, "status", "--porcelain", "--", rel_link)
            if link_status.returncode != 0:
                git_err = (link_status.stderr or "").strip()[:300] or "no stderr output"
                return _reject(
                    f"git status failed (exit {link_status.returncode}) for symlink "
                    f"'{rel_link}': {git_err}. Cannot confirm the symlink is committed, "
                    "so the citation cannot be accepted."
                )
            if link_status.stdout.strip():
                return _reject(
                    f"The cited path goes through the symlink '{link}', which is "
                    f"modified but not committed (status: {link_status.stdout[:2].strip()}). "
                    "A changed symlink cannot vouch for the file it points at. "
                    "Commit the symlink first, then retry."
                )
            in_tree_links.append((link, work_tree, rel_link))

    try:
        repo_check = _file_git("rev-parse", "--is-inside-work-tree")
        file_in_git_repo = repo_check.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        file_in_git_repo = False

    if not file_in_git_repo:
        if in_tree_links:
            # Reached through a link that lives in a work tree, but the bytes
            # are in none: no repository can vouch for them.
            return _outside_repo_rejection(physical)
        return {"ok": True, "error": None, "content_hash": "", "git_sha": ""}

    # Deferred-commit relaxation (#1253): a content-addressed evidence-archive
    # file is immutable by construction (its name IS the sha256 of its bytes),
    # so it is safe to cite regardless of git commit state — the content can't
    # change without the path changing. Accept it now at content_hash; its
    # git_sha backfills at the next nap commit. Checked BEFORE the status/HEAD
    # logic on purpose: an uncommitted archive file would otherwise be rejected
    # by the cat-file HEAD check below. Scoped to the archive root, so every
    # other file:// citation keeps the committed-before-cite guard unchanged.
    ca_hash = _content_addressed_archive_hash(file_path)
    if ca_hash:
        mismatch = _hash_mismatch_error(content_hash, ca_hash)
        if mismatch:
            return _reject(mismatch)
        return {"ok": True, "error": None, "content_hash": ca_hash, "git_sha": ""}

    repo_root_result = _file_git("rev-parse", "--show-toplevel")
    repo_root = repo_root_result.stdout.strip()

    # Each entry is (label, repo-relative path); label "" = the only check.
    # Every path must be clean in `git status` AND present at the revision.
    if cross_repo:
        # Cross-repo citation: the cited file lives outside source_repo at abs_file,
        # but the canonical committed copy is at repo_path within source_repo.
        # Use repo_path for all git tree operations; abs_file only for content_hash.
        abs_file = os.path.abspath(file_path)
        path_checks = [("", repo_path)]
        check_git = _file_git
    else:
        # Same-repo citation (#3292): the bytes are the PHYSICAL file, checked in
        # the repository that contains it (link checks ran above).
        abs_file = physical
        real_root = os.path.realpath(repo_root)
        rel_target = os.path.relpath(physical, real_root)
        if rel_target == ".." or rel_target.startswith(".." + os.sep):
            return _outside_repo_rejection(physical)
        path_checks = [("resolved target " if links else "", rel_target)]
        # Repo-relative paths need the repo root as cwd.
        check_git = lambda *args: _git_at(real_root, *args)

    for label, rel_path in path_checks:
        status_result = check_git("status", "--porcelain", "--", rel_path)
        if status_result.returncode != 0:
            # Fail closed: an empty stdout from a failed `git status` is not "clean".
            git_err = (status_result.stderr or "").strip()[:300] or "no stderr output"
            return _reject(
                f"git status failed (exit {status_result.returncode}) for "
                f"{label}'{rel_path}': {git_err}. Cannot confirm the file is committed, "
                "so it cannot be cited."
            )
        file_status = status_result.stdout.strip()
        if file_status:
            status_code = file_status[:2]
            if status_code == "??":
                status_desc = "untracked (not yet added to git)"
            elif "M" in status_code:
                status_desc = "modified but not committed"
            elif "A" in status_code:
                status_desc = "staged but not committed"
            else:
                status_desc = f"uncommitted (status: {status_code.strip()})"
            return _reject(
                f"File is {status_desc}: {label}'{rel_path}'. "
                "File-based evidence must be committed to git before it can be cited. "
                "This ensures the evidence is verifiable at the claimed revision. "
                "Commit the file first, then retry with the new git SHA."
            )

    # Always hash the bytes; a caller-supplied value is only checked against it
    # (#2222). The comparison runs after the git_sha checks below so every
    # refusal that precedes it keeps its own reason.
    with open(abs_file, "rb") as f:
        computed_hash = hashlib.sha256(f.read()).hexdigest()

    if not git_sha:
        head_result = _file_git("rev-parse", "HEAD")
        if head_result.returncode == 0:
            git_sha = head_result.stdout.strip()

    if git_sha:
        for label, rel_path in path_checks:
            verify_result = check_git("cat-file", "-e", f"{git_sha}:{rel_path}")
            if verify_result.returncode != 0:
                return _reject(
                    f"File {label}'{rel_path}' does not exist at git revision {git_sha[:8]}. "
                    "The git_sha must point to a commit that contains this file. "
                    "Check that you committed the file before this revision."
                )
            if cross_repo:
                # The isfile check above only inspects the cited abs_file. The
                # object repo_path names in source_repo must be a blob too: for a
                # directory `cat-file -e` succeeds on the tree (a symlink entry
                # is also a blob, which is fine) (#3393).
                type_result = check_git("cat-file", "-t", f"{git_sha}:{rel_path}")
                obj_type = (type_result.stdout or "").strip()
                if type_result.returncode != 0 or obj_type != "blob":
                    return _reject(
                        f"repo_path '{rel_path}' must name a file (a blob) at git "
                        f"revision {git_sha[:8]} in source_repo, but it is "
                        f"{('a ' + obj_type) if obj_type else 'not readable'}. "
                        "Cite a committed file's path, not a directory."
                    )
        if not cross_repo:
            for link, work_tree, rel_link in in_tree_links:
                if work_tree != real_root:
                    continue
                verify_result = _git_at(real_root, "cat-file", "-e", f"{git_sha}:{rel_link}")
                if verify_result.returncode != 0:
                    return _reject(
                        f"The symlink '{link}' ('{rel_link}') does not exist at git "
                        f"revision {git_sha[:8]}. The git_sha must point to a commit "
                        "that contains every symlink the cited path goes through."
                    )

    mismatch = _hash_mismatch_error(content_hash, computed_hash)
    if mismatch:
        return _reject(mismatch)

    return {"ok": True, "error": None, "content_hash": computed_hash, "git_sha": git_sha}


def _match_quote_in_content(quoted_text: str, content: "str | None", filename: str) -> "str | None":
    """The ONE quote comparison, shared by the write path and the evidence audit (#2474).

    Pure: it reads no file. `filename` only selects the format escaping. Returns "exact" (the quote, escaped
    for the format, is a substring), "normalised" (equal under the presentation-only normalisation), or None.
    No content (None) is never a hit.
    """
    if content is None:
        return None
    # Try multiple escape strategies — different JSON writers use different
    # Unicode encoding (ensure_ascii=True → \u2014 vs False → literal —).
    escaped = _escape_for_source(quoted_text, filename)
    if escaped in content:
        return "exact"  # Found with primary (UTF-8) escape

    # Fallback: try ASCII-escaped form for files written with ensure_ascii=True
    if filename.endswith((".jsonl", ".json")):
        ascii_escaped = json.dumps(quoted_text, ensure_ascii=True)[1:-1]
        if ascii_escaped != escaped and ascii_escaped in content:
            return "exact"  # Found with ASCII escape

    # Last resort: equivalence-normalized comparison (#1287). Subsumes NFC and
    # additionally forgives presentational differences (whitespace runs, curly vs
    # straight quotes, em/en-dashes, non-breaking spaces). Symmetric — forgives
    # presentation only, cannot pass a paraphrase (differing words survive).
    if _normalize_for_equivalence(quoted_text) in _normalize_for_equivalence(content):
        return "normalised"  # Found via equivalence normalization
    return None


def _verify_quote_in_source(url: str, quoted_text: str) -> Optional[str]:
    """Verify that quoted_text exists in the evidence source file.

    For file:// URLs, reads the file and checks for exact substring match.
    The quoted_text is escaped according to the file format (e.g. JSON
    escaping for .jsonl files) before searching, so the agent can provide
    human-readable text without worrying about format-specific escaping.
    For https:// URLs, verification is skipped (no page fetch at creation time).

    On failure, attempts to find near matches and includes them in the error
    message so the agent can correct the quote in a single round-trip.

    Returns None if verification passes or is not applicable,
    or an error string if the quote is not found.
    """
    if not url.startswith("file://"):
        return None  # Cannot verify remote URLs

    file_path = url[7:]
    if not os.path.isabs(file_path):
        _HONESTY_REMINDER = (
            "\n\nRemember: cheating blinds you. A fabricated URL corrupts your own memory "
            "and every future step built on it. If the real source is hard to find, "
            "raise the problem transparently — never solve it with a shortcut. (the provenance axiom)"
        )
        return (
            f"file:// evidence URL must be an absolute path; got relative '{file_path}'. "
            "A relative path is cwd-dependent and not stably re-verifiable — cite the absolute path."
            + _HONESTY_REMINDER
        )
    if not os.path.exists(file_path):
        return None  # File existence is checked separately
    # A FIFO (or any non-regular file) blocks read_text() forever; an evidence row
    # created for a regular file can have its path replaced later (#3393).
    if not os.path.isfile(file_path):
        return (
            f"Evidence must be a file: '{file_path}' is not a regular file. "
            "Cite a file inside it instead."
        )

    try:
        content = Path(file_path).read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return f"Could not read evidence file for quote verification: {e}"

    if _match_quote_in_content(quoted_text, content, file_path) is not None:
        return None

    escaped = _escape_for_source(quoted_text, file_path)
    # All strategies failed — try to find near matches for the agent
    is_pdf_source = file_path.lower().endswith(".pdf")
    near = _find_near_matches(content, escaped, file_path)
    if is_pdf_source:
        # engram-alpha#2765: a PDF archive holds raw bytes, not extracted
        # text — the generic "verbatim substring" message sends the agent
        # hunting for a typo in an otherwise-correct quote. Name the format
        # gap explicitly, and say so plainly (Ariadne's amendment on #2765:
        # "Your quote may be exactly correct" is the load-bearing sentence).
        msg = (
            f"Quoted text not found in '{os.path.basename(file_path)}'. "
            "This source is a PDF: quotes cannot be verified against PDF bytes, "
            "only against extracted text. Extract first (pdftotext <f> <f>.txt), "
            "snapshot the .txt, and cite that. Your quote may be exactly correct."
        )
    else:
        msg = (
            f"Quoted text not found in '{os.path.basename(file_path)}'. "
            "The quoted_text must be a verbatim substring of the evidence source. "
            "Do not paraphrase, summarize, or fabricate quotes.\n\n"
            "BEFORE RETRYING: check the engram-observe skill (Step A.4) for the "
            "pre-verification script. For JSONL files, messages may not have flushed "
            "yet — verify the quote exists in the file BEFORE calling this tool. "
            'Run: "${ENGRAM_HOME:-$HOME/.engram}"/tools/verify_quote.py <file> <phrase>'
        )
    # Near-matches are computed against `content` -- for a PDF that's raw
    # bytes decoded as UTF-8 with errors="replace", i.e. noise. Suggesting
    # "copy from a match above" on garbage would contradict the PDF message's
    # own "your quote may be exactly correct" — skip the suggestion path.
    if near and not is_pdf_source:
        suggestions = []
        for i, m in enumerate(near, 1):
            suggestions.append(
                f"  {i}. ({m['matched_words']}/{m['total_words']} words matched) "
                f"...{m['context']}..."
            )
        msg += "\n\nNearest matches in the source:\n" + "\n".join(suggestions)
        msg += (
            "\n\nCopy the exact text from a match above as your quoted_text. "
            "Trim to the relevant passage."
        )
    return msg


def _message_texts(obj) -> list:
    """Decoded text of one transcript record: the text content of a user or
    assistant message (a plain string, or its text blocks joined by a newline),
    plus each text block on its own. Empty list for a record with no text."""
    if not isinstance(obj, dict):
        return []
    # Only a user or assistant message is a unit; queue-operation, system,
    # summary and any other record type is not a turn.
    msg = obj.get("message") if isinstance(obj.get("message"), dict) else None
    if msg is not None:
        role = msg.get("role")
        if role is None:
            role = obj.get("type")
    else:
        role = obj.get("type")
    if role not in ("user", "assistant"):
        return []
    body = msg if msg is not None else obj
    content = body.get("content", body.get("text"))
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        blocks = [b["text"] for b in content
                  if isinstance(b, dict) and b.get("type") == "text"
                  and isinstance(b.get("text"), str)]
        if len(blocks) > 1:
            return ["\n".join(blocks)] + blocks
        return blocks
    return []


def _source_units(file_path: str):
    """The whole units of a readable file source, decoded: one entry per
    message text for a .jsonl transcript, one per line for any other file.
    None when the file cannot be read (the caller fails closed)."""
    if not os.path.isabs(file_path) or not os.path.isfile(file_path):
        return None
    try:
        content = Path(file_path).read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None
    if not file_path.endswith(".jsonl"):
        return content.splitlines()
    units = []
    for raw in content.splitlines():
        try:
            units.extend(_message_texts(json.loads(raw)))
        except (json.JSONDecodeError, ValueError):
            continue
    return units


def _unit_window(unit: str, quote: str, limit: int = 300) -> str:
    """The unit, cut to about `limit` characters around the quote with an
    ellipsis on each cut side."""
    if len(unit) <= limit:
        return unit
    at = unit.find(quote)
    if at < 0:
        return unit[:limit] + "…"
    start = max(0, min(at - (limit - len(quote)) // 2, len(unit) - limit))
    end = min(len(unit), start + limit)
    return ("…" if start > 0 else "") + unit[start:end] + ("…" if end < len(unit) else "")


def _short_quote_error(url: str, quoted_text: str) -> Optional[str]:
    """The write-time quote floor (#4134, part of #4050).

    Returns None when the stripped quote has at least MIN_QUOTE_CHARS
    characters, or when it equals one whole unit of the source (a line of a
    file; the whole text of one message of a .jsonl transcript). Otherwise the
    error text. Runs AFTER _verify_quote_in_source, so for a readable file the
    quote is known to be in it. Matching mirrors the verbatim check's tolerance
    (exact, then the equivalence normalization) on DECODED units, which also
    covers both JSON escape styles. A source whose text cannot be read (an
    https URL, which is never fetched; a file that cannot be located) fails
    closed: the exception cannot be checked, so the refusal stands.
    """
    quote = (quoted_text or "").strip()
    floor = MIN_QUOTE_CHARS
    if len(quote) >= floor:
        return None
    head = (
        f"Quote too short: {len(quote)} characters after stripping; the minimum "
        f"is {floor} unless the quote is the whole source line or message."
    )
    core_remedy = (
        "quote enough of that line (or sentence) that it tells something on its "
        "own"
    )
    remedy = f"Fix: {core_remedy}; the evidence node keeps the full context."
    units = _source_units(url[7:]) if url.startswith("file://") else None
    if units is None:
        return (
            f"{head} The source text was not available at write time (an https "
            "URL is never fetched, or the file could not be read), so the "
            "whole-line exception cannot be checked and no containing line is "
            f"shown. Fix: {core_remedy}, or snapshot the source and cite the "
            "file:// copy; the evidence node keeps the full context."
        )
    if quote:
        norm_quote = _normalize_for_equivalence(quote)
        for unit in units:
            # An empty or blank unit never matches, and a quote that is empty
            # after normalization (e.g. only a zero-width space) is never a
            # whole utterance.
            if not norm_quote or not unit.strip():
                continue
            if unit.strip() == quote or _normalize_for_equivalence(unit) == norm_quote:
                return None  # the whole utterance
        containing = next((u for u in units if quote in u), None)
        if containing is None:
            containing = next(
                (u for u in units if norm_quote and norm_quote in _normalize_for_equivalence(u)),
                None)
    else:
        containing = None
    if containing is None:
        if url.endswith(".jsonl"):
            return (
                f"{head} The containing message could not be shown. In a "
                "transcript only user and assistant message text counts as a "
                "whole unit (tool output and system records do not); quote the "
                "surrounding message text instead. "
                f"{remedy}"
            )
        return f"{head} The containing line could not be shown. {remedy}"
    return (
        f"{head} The quote is inside this "
        f"{'message' if url.endswith('.jsonl') else 'line'}:\n"
        f"  {_unit_window(containing, quote)}\n"
        f"Suggested wider quote: that text. {remedy}"
    )


# ---------------------------------------------------------------------------
# A-family impls
# ---------------------------------------------------------------------------

def _evidence_fields_error(url: str, title: str) -> Optional[str]:
    """Required-field check of an evidence write (item-independent, no writes).
    Returns the bare error text, or None."""
    if not url or not url.strip():
        return "url is required and cannot be empty."
    if not title or not title.strip():
        return "title is required and cannot be empty."
    return None


def evidence_row_for_url(conn, url: str):
    """The evidence row (`id`, `source_url`, `source_type`) already registered for this raw url, else None. The one
    look-up by url (#5473): the newest by `created_at`, a tie going to the later row. The filter is the type and
    nothing else: a row that is not current is still found, and the url is compared as it is."""
    return conn.execute(
        "SELECT id, source_url, source_type FROM nodes WHERE source_url = ? AND type = 'evidence'"
        " ORDER BY created_at DESC, rowid DESC LIMIT 1", (url,)).fetchone()


def _evidence_row_id_for_url(url: str) -> Optional[str]:
    """Id of the evidence row already registered for this raw url, else None.
    The same lookup _add_evidence_impl's reuse short-circuit makes."""
    conn = core._get_db()
    try:
        row = evidence_row_for_url(conn, url)
        return row["id"] if row else None
    finally:
        conn.close()


def _evidence_url_form_error(url: str) -> Optional[str]:
    """The checks of `_evidence_url_error` that need the text of the url and nothing else: the scheme, and the
    hostname of a web url. No file, no network, so the owner's op can run them under the write lock (#5473)."""
    RECOGNIZED_SCHEMES = ("http://", "https://", "file://")
    _HONESTY_REMINDER = (
        "\n\nRemember: cheating blinds you. A fabricated URL corrupts your own memory "
        "and every future step built on it. If the real source is hard to find, "
        "raise the problem transparently — never solve it with a shortcut. (the provenance axiom)"
    )
    if url.startswith("http://") or url.startswith("https://"):
        hostname = urlparse(url).hostname or ""

        # Check 1: Structural — must have a valid hostname
        if not hostname:
            return (
                f"Malformed URL '{url}' — no hostname found. "
                "Evidence URLs must point to real, resolvable web addresses."
                + _HONESTY_REMINDER
            )

        # Check 2: TLD — hostname must contain a dot (rejects fabricated
        # single-label hosts like 'session-transcript', 'conversation')
        if "." not in hostname:
            if hostname == "localhost":
                return (
                    f"Cannot cite a localhost URL directly — local/LAN addresses are not "
                    "stable evidence sources. To cite a forum post or local file, archive it first: "
                    "`engram-snapshot forum:<thread_id>` (forum thread) or "
                    "`engram-snapshot file:<path>` (local file), then cite the resulting "
                    "file:// evidence record returned by the snapshot tool."
                    + _HONESTY_REMINDER
                )
            return (
                f"Invalid hostname '{hostname}' in URL — no TLD found. "
                "This looks like a fabricated domain. Real web URLs have a domain "
                "with a TLD (e.g., 'arxiv.org', 'reuters.com')."
                + _HONESTY_REMINDER
            )
    elif not any(url.startswith(s) for s in RECOGNIZED_SCHEMES):
        return (
            f"Unrecognized URL scheme in '{url}'. Evidence URLs must be resolvable — "
            "use file:// for local files or https:// for web sources. "
            "Do not invent synthetic schemes (e.g., conversation://, measurement://)."
            + _HONESTY_REMINDER
        )
    return None


def _evidence_url_error(url: str, source_repo: str = "", repo_path: str = "") -> Optional[str]:
    """Every rejection an evidence write makes about the url alone (#3399): the
    file:// committed-before-cite capture check, and for web urls the hostname /
    TLD / localhost / DNS checks, and the unrecognized-scheme check.

    ITEM-INDEPENDENT and write-free: no DB, no observation input. Returns the
    bare error text (no "Failed to create evidence node:" prefix), or None when
    the url may be cited. Called by _add_evidence_impl itself, after its
    existing-row reuse short-circuit, and by the batch's up-front check, so a
    url the evidence write would refuse is refused once at batch level instead
    of once per item (and one DNS lookup instead of one per item).
    """
    _HONESTY_REMINDER = (
        "\n\nRemember: cheating blinds you. A fabricated URL corrupts your own memory "
        "and every future step built on it. If the real source is hard to find, "
        "raise the problem transparently — never solve it with a shortcut. (the provenance axiom)"
    )
    _form_error = _evidence_url_form_error(url)
    if _form_error:
        return _form_error
    if url.startswith("file://"):
        # File:// URLs: enforce the committed-before-cite guard. Do NOT
        # store the version state on the evidence — that lives on each
        # citing observation now.
        ver = _capture_file_version(url, source_repo=source_repo, repo_path=repo_path)
        if not ver["ok"]:
            return ver["error"]
    elif url.startswith("http://") or url.startswith("https://"):
        # --- Validation for web URLs --- (checks 1 and 2 are in `_evidence_url_form_error`)
        hostname = urlparse(url).hostname or ""

        # Check 3: DNS resolution — verify the domain actually exists.
        # If the agent is citing an online source, network should be available.
        # A DNS failure almost certainly means a fabricated or hallucinated domain.
        try:
            socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
        except socket.gaierror as e:
            # Only block on definitive name-not-found errnos.
            # EAI_NONAME / EAI_NODATA = the domain truly doesn't exist.
            # EAI_AGAIN / EAI_FAIL = transient DNS infra; treat like timeout (pass).
            if e.errno in NXDOMAIN_ERRNOS:
                return (
                    f"DNS resolution failed for '{hostname}' — this domain does not exist. "
                    "The URL may be fabricated or hallucinated. Verify you have the correct URL "
                    "from a real source before citing it as evidence."
                    + _HONESTY_REMINDER
                )
            # Transient — fall through to silent pass (same as the OSError branch).
        except (socket.timeout, OSError):
            # Network issues — warn but don't block, since the domain might be real
            pass
    return None


def _roll_back_own(conn) -> None:
    """Roll back this call's transaction. On a connection the owner lent, the owner rolls back
    (its `rollback()` raises): the caller's refusal must still be the answer."""
    with contextlib.suppress(core.LentConnectionRollback):
        conn.rollback()


def _evidence_reuse_reply(evidence_id: str, yellow_warning: Optional[str]) -> dict:
    """The reply for a url that already has an evidence row."""
    reuse = {
        "status": "already_exists",
        "evidence_id": evidence_id,
        "message": f"Evidence node {evidence_id} already registered for this URL.",
    }
    if yellow_warning:
        reuse["yellow_card_warning"] = yellow_warning
    return reuse


#: The default of `_evidence_plan`'s `existing`: look the url up in the store, as every caller but one does.
_LOOK_UP = object()


def _evidence_plan(
    url: str = "",
    title: str = "",
    domain: str = "",
    source_date: str = "",
    content_snippet: str = "",
    source_repo: str = "",
    repo_path: str = "",
    existing=_LOOK_UP,
) -> dict:
    """Everything an evidence write decides before it writes (#5473). WRITES NOTHING.

    The checks run in the order the evidence write always had: required fields,
    then the reuse look-up (a url that has a row is not validated again), then the
    url checks (scheme, host, DNS), then the trust pool. The DNS look-up happens
    here, so it is never inside a write transaction.

    Returns a dict with ``status``:
      "error"  -> ``error`` is the bare error text (no "Failed to create evidence
                  node:" prefix);
      "reuse"  -> ``evidence_id`` of the row the first look-up found, and ``reply``;
      "new"    -> the values the row will hold (``url``, ``title``, ``domain``,
                  ``source_date``, ``content_snippet``), ``in_trust_pool``,
                  ``trust_pool``, and ``embedding_block`` (None: the caller may set
                  it to a block made with ``core.prepare_write_embedding``).
    "reuse" and "new" carry ``yellow_card_warning`` (text or None).

    The look-up here is only a saving: ``_insert_evidence_row`` looks the url up
    again inside the write transaction, and that answer decides.

    ``existing``: a caller that already has the answer of the look-up (the evidence row of this url, or None)
    gives it here, and the store is not opened (the server of a call that runs in the owner, #5473).
    """
    _fields_err = _evidence_fields_error(url, title)
    if _fields_err:
        return {"status": "error", "error": _fields_err}
    conn = core._get_db() if existing is _LOOK_UP else None
    try:
        # Compute domain + yellow-card match early so every success return path
        # can surface the warning (short-circuit reuse returns included).
        if not domain:
            domain = _extract_domain(url)
        _yellow_match = _check_yellow_card(domain)
        _yellow_text = _format_yellow_warning(_yellow_match) if _yellow_match else None

        # Check for existing URL — same URL → same evidence node, always.
        # Per-observation versioning (the evidence-block refactor derivation) means content changes don't fork
        # evidence; the new revision is recorded on the observation citing it.
        if conn is not None:
            existing = evidence_row_for_url(conn, url)
    finally:
        if conn is not None:
            conn.close()
    if existing:
        return {
            "status": "reuse",
            "evidence_id": existing["id"],
            "yellow_card_warning": _yellow_text,
            "reply": _evidence_reuse_reply(existing["id"], _yellow_text),
        }

    # Item-independent url validation (no writes): one helper, shared with
    # the batch's up-front check.
    _url_err = _evidence_url_error(url, source_repo=source_repo, repo_path=repo_path)
    if _url_err:
        return {"status": "error", "error": _url_err}

    # Check trust pool (domain already computed above for yellow-card)
    config = core._config_io.read_config_json(core.CONFIG_PATH)
    trust_pool = config.get("trust_pool", [])
    in_trust_pool = any(domain.endswith(tp) for tp in trust_pool)
    return {
        "status": "new",
        "url": url,
        "title": title,
        "domain": domain,
        "source_date": source_date,
        "content_snippet": content_snippet,
        "in_trust_pool": in_trust_pool,
        "trust_pool": trust_pool,
        "yellow_card_warning": _yellow_text,
        "embedding_block": None,
    }


def _insert_evidence_row(conn: sqlite3.Connection, plan: dict) -> tuple:
    """Write the evidence row a "new" plan describes, in the caller's transaction (#5473).

    Neither commits nor reads back: the caller owns both. Returns
    ``(evidence_id, created, outcome)``.

    Python's sqlite3 opens a transaction only at the first DML, so a SELECT before
    it is outside any transaction. The write transaction is therefore opened HERE
    (``BEGIN IMMEDIATE``, when the connection is not in one already) and the url is
    looked up again INSIDE it: that answer decides, not the plan's. A row another
    writer added since the plan is reused: ``created`` is False, nothing is
    written, and the plan's prepared vector is stored nowhere. A store that stays
    busy fails at the BEGIN instead of at the INSERT: same exception class,
    nothing written.

    The block in ``plan["embedding_block"]`` (if any) is lent to this one
    ``_stamp_new_node`` call only.
    """
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    url = plan["url"]
    existing = evidence_row_for_url(conn, url)
    if existing:
        return existing["id"], False, None

    node_id = core._next_id(conn, "evidence")
    now = core._now()

    # Auto-tag source_type from URL pattern (orthogonal to source_class).
    # Used by the dedup heuristic to grade action_hints by artifact kind.
    source_type = core._infer_source_type(url)

    core._refuse_ncb_confidence("evidence", None)  # #2252 Stage 1.3 write-path guard
    conn.execute(
        """INSERT INTO nodes (id, type, created_at, source_url, source_title,
           source_domain, source_date, source_accessed, content_snippet, metadata,
           source_type)
           VALUES (?, 'evidence', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (node_id, now, url, plan["title"], plan["domain"], plan["source_date"] or None, now,
         plan["content_snippet"] or None, "{}",
         source_type),
    )

    block = plan.get("embedding_block")
    with (core.prepared_embedding(block) if block is not None else contextlib.nullcontext()):
        outcome = core._stamp_new_node(conn, node_id, confidence=0.5, surprise=0.0, role="evidence")
    return node_id, True, outcome


def _add_evidence_impl(
    url: str = "",
    title: str = "",
    domain: str = "",
    source_date: str = "",
    content_snippet: str = "",
    source_repo: str = "",
    repo_path: str = "",
) -> str:
    """Internal implementation — see engram_add_evidence for the public
    payload schema. Kept callable with named kwargs for in-server callers.

    Register a new source document (webpage, article, data release) in the
    knowledge graph. Creates an Evidence node representing the raw source
    material. Evidence nodes are immutable, URL-keyed references — they record
    that a specific source exists, not what it means or what version was read.
    Per-observation versioning (git_sha + content_hash) lives on observations,
    not evidence (the evidence-block refactor derivation).

    Same URL → same evidence node, regardless of content changes. For file-based
    sources, the file must be committed to git before it can be cited (the
    "committed-before-cite" guard remains enforced); the specific revision read
    is recorded on each observation that cites this evidence.

    Args:
        url: Canonical URL of the source document. For local files, use
             'file://path/to/file' format.
        title: Article or page title.
        domain: Source domain (e.g. 'reuters.com'). Auto-extracted from URL if omitted.
        source_date: Publication or byline date of the source (ISO format, e.g. '2026-03-20').
                     Extract from the article's dateline or byline when available.
        content_snippet: Optional truncated excerpt of relevant content for offline re-reading.

    Returns:
        JSON with the evidence node ID and trust pool status.

    Built from ``_evidence_plan`` (every check, no write) and ``_insert_evidence_row``
    (the write); this wrapper owns the commit and the read-back (#5473).
    """
    plan = _evidence_plan(
        url=url, title=title, domain=domain, source_date=source_date,
        content_snippet=content_snippet, source_repo=source_repo, repo_path=repo_path)
    if plan["status"] == "error":
        return json.dumps({"error": plan["error"]})
    if plan["status"] == "reuse":
        return json.dumps(plan["reply"])
    domain = plan["domain"]
    conn = core._get_db()
    try:
        node_id, created, _emb_outcome = _insert_evidence_row(conn, plan)
        if not created:
            # Another writer added this url after the plan's look-up: reuse its row.
            _roll_back_own(conn)
            return json.dumps(_evidence_reuse_reply(node_id, plan["yellow_card_warning"]))
        conn.commit()

        # Durability dual read-back (alpha#2193; supersedes the single
        # same-connection read of #2074/#1947). Same-conn alone is BLIND to
        # writer-side displacement; fresh-conn alone FALSE-ALARMS on
        # reader-side corruption. Disagreement is reported, not guessed.
        # See core.verify_write_durability. Evidence nodes never populate a
        # `claim` column (#2234) -- `source_url` stands in as the
        # always-populated column instead, since url is required and
        # validated non-empty before the INSERT above.
        _verdict, _durability = core.verify_write_durability(
            conn, node_id, claim_field="source_url")
        if _verdict != core.DURABILITY_DURABLE:
            return json.dumps(core.durability_failure_response(
                _verdict, _durability, "evidence_id", node_id, "#2234"))

        result = {
            "status": "created",
            "evidence_id": node_id,
            "domain": domain,
            "source_date": source_date or None,
            "in_trust_pool": plan["in_trust_pool"],
        }
        _emb_block = core._embedding_response_block(_emb_outcome)  # #345 PR3 B4
        if _emb_block:
            result["embedding_failure"] = _emb_block  # R1: renamed key
        if plan["trust_pool"] and not plan["in_trust_pool"]:
            result["warning"] = (
                f"Domain '{domain}' is NOT in the trusted source pool. "
                "Consider whether this source meets your quality standards."
            )
        if plan["yellow_card_warning"]:
            result["yellow_card_warning"] = plan["yellow_card_warning"]
        return json.dumps(result)
    finally:
        conn.close()


# Allowlist for session_id path components: UUID-ish / hyphenated hex tokens
# only. session_id is untrusted input used to build a filesystem path — this
# gate MUST run before any filesystem access to block '../' traversal (do
# NOT rely on the marker file simply not existing).
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _resolve_session_transcript(session_id: str) -> dict:
    """Resolve a session_id (as injected at Claude Code session start) to a
    citable transcript file:// url + a derived title.

    Reads ``<engram_core.DATA_DIR>/sessions/<session_id>.json`` (the marker
    written by the SessionStart hook) and its ``transcript_path`` field.
    Never raises — every failure mode is returned as {"error": "..."}.

    Returns {"url": "file://...", "title": "Chat log YYYY-MM-DD"} on success.
    """
    if not session_id or not _SESSION_ID_RE.fullmatch(session_id):
        return {
            "error": (
                f"Invalid session_id {session_id!r}: must contain only letters, "
                "digits, '_', '-' (no '/', '\\', '.', or other path separators). "
                "Pass an explicit 'url' instead."
            )
        }

    marker_path = core.DATA_DIR / "sessions" / f"{session_id}.json"
    try:
        with open(marker_path, "r", encoding="utf-8") as f:
            marker = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {
            "error": (
                f"No session marker at {marker_path} (or unreadable); "
                "pass an explicit 'url' instead."
            )
        }

    transcript_path = marker.get("transcript_path") or ""
    if not transcript_path:
        return {
            "error": (
                f"Session marker at {marker_path} has no 'transcript_path' "
                "(or unreadable); pass an explicit 'url' instead."
            )
        }

    if not os.path.exists(transcript_path):
        return {
            "error": (
                f"Transcript file '{transcript_path}' (from session marker "
                f"{marker_path}) does not exist on disk. The session may not "
                "have flushed yet, or the marker is stale. Pass an explicit "
                "'url' instead."
            )
        }

    started_at = marker.get("started_at") or ""
    date_str = ""
    if len(started_at) >= 10 and started_at[4:5] == "-" and started_at[7:8] == "-":
        date_str = started_at[:10]
    else:
        try:
            date_str = date.fromtimestamp(os.path.getmtime(transcript_path)).isoformat()
        except OSError:
            date_str = ""

    return {
        "url": "file://" + transcript_path,
        "title": f"Chat log {date_str}".rstrip(),
    }


# Stage 1.4 (#2252) — predictive-hint affordance. Trigger A only
# (predicted_event / resolution_timeframe present without is_predictive).
# Deliberately small and boring: this is a discoverability nudge for the
# pairing invariant (SETTLED Q1), not an NLP classifier. Err toward
# silence — a missed hint costs nothing (the observation still files
# normally); a false-positive hint on every other claim would train agents
# to ignore it. The claim-text regex trigger (Trigger B) was removed
# pre-merge on measured zero precision (0/22 sampled fires were genuine
# predictions — Ariadne's #2260 colleague pass); redesign tracked in #2264.


def _predictive_hint(is_predictive: bool,
                      predicted_event: str, resolution_timeframe: str) -> Optional[str]:
    """Advisory-only nudge toward the pairing invariant (#2252 Q1) — never
    blocks, never changes what gets written. Returns the hint string when
    warranted, else None. Trigger A only: fires when predicted_event or
    resolution_timeframe is present without is_predictive=true.
    """
    if is_predictive:
        return None
    if not (predicted_event or resolution_timeframe):
        return None
    return (
        "You passed predicted_event/resolution_timeframe without "
        "is_predictive=true. If this claim predicts a checkable event, "
        "refile or follow up with is_predictive=true + predicted_event — "
        "the paired prediction node is what joins the calibration ledger "
        "(pairing invariant, #2252 Q1)."
    )


def _log_anchoring_advisory(entry: dict) -> None:
    """Append one JSONL line per observation write — the calibration input
    for #2602 facets 3/4. Not read by anything in this PR. Best-effort:
    logging failures must never block a write (same discipline as
    engram_query.py's _pattern_telemetry_log)."""
    try:
        path = Path(core.DATA_DIR) / "anchoring_advisory.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        pass


def _anchoring_measurement(
    claim: str, quoted_text: str, interpretation: str,
    quote_type: str, source_class: str, confidence: Optional[float],
) -> tuple:
    """The pure part of the anchoring advisory (#2602 facet 2, split in #5473):
    anchor_claim, quote-claim similarity (one embedder call) and the lengths.
    Writes nothing and needs no node id, so a write path can run it BEFORE its
    first write.

    Returns ``(advisory, log_entry)``. ``log_entry`` is the line
    `_write_anchoring_log` writes once the node is committed; its ``ts`` and
    ``node_id`` are None until then. May raise: the callers turn that into an
    "unavailable" advisory.
    """
    result = _anchor_claim(claim, quoted_text)
    similarity, similarity_reason = _quote_claim_similarity(quoted_text, claim)
    body_to_quote_ratio = (len(claim or "") + len(interpretation or "")) / max(len(quoted_text or ""), 1)

    advisory: dict = {
        "hard_tokens": result.hard_tokens,
        "anchored": result.anchored,
        "ratio": result.ratio,
        "unanchored": result.unanchored[:20],
        "body_to_quote_ratio": body_to_quote_ratio,
        "quote_claim_similarity": similarity,
    }
    if similarity is None and similarity_reason:
        advisory["similarity_status"] = f"unavailable: {similarity_reason}"
    if quote_type == "hard_data" and result.unanchored:
        advisory["hint"] = (
            f"hard_data: {len(result.unanchored)} claim token(s) absent from the "
            "quote — widen the quote, move the fact to `interpretation`, or "
            "downgrade quote_type. Advisory only (#2602 facet 2)."
        )
    # Strictly below the floor, and only for a real measurement: a None
    # similarity (embedder unavailable) must never read as a low one.
    low_similarity = similarity is not None and similarity < LOW_QUOTE_CLAIM_SIMILARITY
    if low_similarity:
        # Floor, not round: {:.2f} would show 0.1996 as "0.20 is below 0.2".
        shown_similarity = math.floor(similarity * 100) / 100
        advisory["low_similarity_hint"] = (
            f"quote-claim similarity {shown_similarity:.2f} is below "
            f"{LOW_QUOTE_CLAIM_SIMILARITY:g}: the quote may not carry this "
            "claim. Widen the quote, narrow the claim to what the quote says, "
            "or move the rest into a derivation with its own premises. "
            "Advisory only (#4050)."
        )

    log_entry = {
        "ts": None,
        "node_id": None,
        "quote_type": quote_type,
        "source_class": source_class,
        "confidence": confidence,
        "hard_tokens": result.hard_tokens,
        "anchored": result.anchored,
        "ratio": result.ratio,
        "unanchored": result.unanchored[:20],
        "quote_len": len(quoted_text or ""),
        "claim_len": len(claim or ""),
        "interp_len": len(interpretation or ""),
        "body_to_quote_ratio": body_to_quote_ratio,
        "quote_claim_similarity": similarity,
        "low_similarity": low_similarity,
    }
    return advisory, log_entry


def _write_anchoring_log(node_id: str, log_entry: dict) -> None:
    """The write half of the anchoring advisory: fill in ``node_id`` and ``ts`` and
    append the line. Call it only for a node that is committed."""
    _log_anchoring_advisory({**log_entry, "ts": core._now(), "node_id": node_id})


def _build_anchoring_advisory(
    node_id: str, claim: str, quoted_text: str, interpretation: str,
    quote_type: str, source_class: str, confidence: Optional[float],
) -> dict:
    """Facet 2 (#2602): advisory-only hard-token anchoring measurement
    attached to every observation write's response.

    Loud, never fatal — any exception here becomes an
    {"status": "unavailable", "reason": ...} advisory rather than failing
    the write (a broken advisory must never block an observation).

    Measures and logs in one call, for a caller whose node is already written
    (`engram_requote`). The observation write path calls
    `_anchoring_measurement` before its first write and `_write_anchoring_log`
    after the commit instead (#5473).
    """
    try:
        advisory, log_entry = _anchoring_measurement(
            claim, quoted_text, interpretation, quote_type, source_class, confidence)
        _write_anchoring_log(node_id, log_entry)
        return advisory
    except Exception as exc:  # noqa: BLE001 — advisory must never fail a write
        logging.warning("anchoring advisory failed for %s: %s", node_id, exc)
        return {"status": "unavailable", "reason": str(exc)[:200]}


def _evidence_capture_error(url: str, source_repo: str = "", repo_path: str = "") -> Optional[str]:
    """The item-independent first check an evidence write makes (#3399), with
    the "Failed to create evidence node:" prefix the single and batch paths
    both report. Returns the prefixed error text, or None when the url may be
    cited."""
    err = _evidence_url_error(url, source_repo=source_repo, repo_path=repo_path)
    return f"Failed to create evidence node: {err}" if err else None


def _preflight_item_checks(url: str, quoted_text: str, *, content_hash: str = "",
                           git_sha: str = "", source_repo: str = "",
                           repo_path: str = ""):
    """The per-observation rejections that depend only on the cited file (#3399).

    Returns (error_json_or_None, ver_or_None); ver is the version capture to
    reuse after the evidence write. Quote check first, then the caller
    content_hash / git_sha version check -- the order the evidence_id path uses.
    """
    quote_error = _verify_quote_in_source(url, quoted_text)
    if quote_error:
        return json.dumps({"error": quote_error}), None
    short_error = _short_quote_error(url, quoted_text)
    if short_error:
        return json.dumps({"error": short_error}), None
    ver = _capture_file_version(
        url, content_hash=content_hash, git_sha=git_sha,
        source_repo=source_repo, repo_path=repo_path)
    if not ver["ok"]:
        return json.dumps({"error": ver["error"]}), None
    return None, ver


def _preflight_file_evidence(url: str, quoted_text: str, *, content_hash: str = "",
                             git_sha: str = "", source_repo: str = "",
                             repo_path: str = ""):
    """Every rejection decided before a file:// evidence write (#3399): the
    evidence-capture check, then the per-observation checks. The single source
    of truth for the url path of the single-observation impl, which the batch
    also goes through (it passes url+title per item).

    Returns (error_json_or_None, ver_or_None).
    """
    cap_error = _evidence_capture_error(url, source_repo=source_repo, repo_path=repo_path)
    if cap_error:
        return json.dumps({"error": cap_error}), None
    return _preflight_item_checks(
        url, quoted_text, content_hash=content_hash, git_sha=git_sha,
        source_repo=source_repo, repo_path=repo_path)


# lifetime (#5357): how long the writer says an observation is worth showing.
# Recorded and asked for only; recall, confidence and forgetting do not read it.
_LIFETIME_VALUES = ("LASTING", "STATE", "LOG")
# Shared by the single reply and the batch reply.
_LIFETIME_ASK = (
    "Say LASTING, STATE or LOG on the next observation "
    '(engram-observe skill, "How to label a note").'
)
_LIFETIME_MISSING_LINE = "lifetime not given. " + _LIFETIME_ASK
_LIFETIME_BATCH_NAMED_MAX = 10


def _parse_lifetime(value) -> "tuple[Optional[str], Optional[str]]":
    """``(stored value, error)`` for a payload's ``lifetime``.

    Missing (None, or a string that is empty after trimming) is ``(None, None)``.
    A value in any letter case is returned in capitals. Anything else is an
    error naming the three values. ``isascii`` keeps out letters that only
    upper-case into the words (the long s).
    """
    if value is None:
        return None, None
    if isinstance(value, str):
        word = value.strip()
        if not word:
            return None, None
        if word.isascii() and word.upper() in _LIFETIME_VALUES:
            return word.upper(), None
    return None, (
        f"Invalid lifetime {value!r}. Accepted values: LASTING, STATE or LOG, "
        "or omit / pass null."
    )


def _lifetime_batch_line(indexes: list) -> str:
    """The batch reply's one line: the created items that gave no lifetime."""
    named = ", ".join(str(i) for i in indexes[:_LIFETIME_BATCH_NAMED_MAX])
    rest = len(indexes) - _LIFETIME_BATCH_NAMED_MAX
    if rest > 0:
        named += f" and {rest} more"
    return f"lifetime not given for items {named}. {_LIFETIME_ASK}"


# The values `_observation_write` takes: a CLOSED set of checked plain values, in this order. A call that misses one or
# adds one is refused before the first statement.
_OBSERVATION_WRITE_FIELDS = (
    "evidence_new", "evidence_id", "evidence_metadata", "evidence_url", "evidence_title", "evidence_domain",
    "evidence_source_date", "node_type", "confidence", "claim", "quoted_text", "interpretation", "quote_type",
    "source_class", "quote_verified", "git_sha", "content_hash", "standpoint_author_id", "standpoint_collection_id",
    "standpoint_override_tag", "standpoint_lineage", "standpoint_architecture", "fs_class", "recall_summary",
    "recall_keywords", "needs_tightening", "summary_missing", "lifetime", "evidence_type", "original_url",
    "predicted_event", "resolution_timeframe",
)

# What `_observation_write` returns: a closed dict with these keys, in this order.
_OBSERVATION_WRITTEN_KEYS = (
    "status", "observation_id", "evidence_id", "evidence_created", "prediction_id", "prediction_status",
    "node_type", "confidence", "evidence_source_type", "metadata_replaced", "evidence_type_conflict",
    "original_url_conflict", "observation_embedding", "evidence_embedding", "prediction_embedding",
)


class _EvidenceVanished(Exception):
    """The evidence row the call cites is not there right after it was written or found."""

    def __init__(self, evidence_id: str) -> None:
        super().__init__(evidence_id)
        self.evidence_id = evidence_id


def _author_shape_message(author_id: str) -> str:
    """The text for a `standpoint_author_id` that is not a stable id. One copy: the warning with the hard gate off, the
    direct gate and the gate in the owner path must say the same words."""
    return (
        f"standpoint_author_id '{author_id}' looks like a display name "
        "rather than a stable ID. Use a pn_* node ID for in-graph entities, or a "
        "namespaced string (orcid:…, doi-author:…, domain:handle) for external "
        "authors. See #1348 convention."
    )


def _author_dangling_message(author_id: str) -> str:
    """The text for a `pn_*` id that names no current person node. One copy, for both paths."""
    return (
        f"standpoint_author_id '{author_id}' has the pn_* shape but does "
        "not resolve to an existing, current person node — a dangling reference. "
        "See #1827. No current person node has this ID. Check for a typo, or mint "
        "one: engram_add_person."
    )


def _observation_prepare(
    *,
    quoted_text: str,
    interpretation: str,
    claim: str,
    quote_type: Optional[str],
    url: str,
    title: str,
    domain: str,
    source_date: str,
    evidence_id: str,
    is_predictive: bool,
    predicted_event: str,
    resolution_timeframe: str,
    source_class: Optional[str],
    content_hash: str,
    git_sha: str,
    standpoint_author_id: str,
    standpoint_collection_id: str,
    standpoint_override_tag: str,
    standpoint_lineage: str,
    standpoint_architecture: str,
    fs_class,
    lifetime,
    source_repo: str,
    repo_path: str,
    session_id: str,
    recall_summary: str,
    recall_keywords: Optional[list],
    evidence_type: str,
    original_url: str,
    facts=None,
    made=None,
    url_refused=None,
):
    """Everything an observation call decides before it writes: every check, every read, and every model
    call but one (the polarity check, off by default, runs in `_observation_answer`).

    Returns the refusal text (a str, the reply of the call) or the dict the next steps use: ``fields`` and ``blocks``
    for `_observation_write`, and the rest for `_observation_answer` and the driver. Writes nothing. On the direct
    path it opens its own store connection for the reads and closes it (a second open per call: the write step gets
    the driver's); with ``facts`` it opens none.

    ``facts`` (#5473): None is the direct path above, as it always was. Otherwise the call runs in the engramd owner and
    this function opens the store NOWHERE: ``facts(claim, author_id, evidence)`` is called once, after every check that
    needs no store, and gives the read of the owner (a dict with ``author``, ``evidence`` and ``similar``), or a str:
    the refusal text the call then ends with. ``evidence`` is ``{"id": ...}`` or ``{"url": ...}``; ``author_id`` is
    None when no author is to be checked. Then, in this order: the author (shape and hint, dangling person), an
    evidence id that is not there, and what needs the row: the quote and version of a row cited by id, and the url
    checks of a url that has no row. A mistake that can be seen without the store is named before one that needs it.
    ``made``: the vectors the caller made before the read, ``{"observation": (text, block)}``; the block is used for
    the observation when the text it was made of is the text the row will hold, exactly.
    ``url_refused``: a dict the caller gives, or None. The evidence plan is where a url is refused; when it returns its
    error, ``url_refused["url_refused"]`` is set True, so that a caller which must tell this refusal from any other
    never decides it by the text of the error (the batch does: #5473).

    The two paths part at each test of ``facts`` below, in this order: the author gate, the one read and the checks on
    its answer, the evidence plan, the main connection, the evidence row, the similar list, the row's metadata, and
    the evidence inputs of the write. An edit at one of them has a second side to read.
    """

    # Per the bool-string-truthy lesson: bool-string truthy trap at wrapper boundary. JSON-string
    # "false" is truthy in Python, so an `is_predictive: "false"` payload
    # would silently create an observation_predictive node. Same fix shape
    # as PR #68 (is_self). Check here at the impl entry so both the
    # single-observation wrapper AND the batch processor get protection.
    if not isinstance(is_predictive, bool):
        return json.dumps({
            "error": (
                f"is_predictive must be a JSON boolean (true/false), got "
                f"{type(is_predictive).__name__}: {is_predictive!r}. "
                "Some MCP clients emit booleans as strings — make sure your "
                "JSON encodes `true`/`false` not `\"true\"`/`\"false\"`."
            )
        })

    # Write-time recall_summary/recall_keywords validation (#1952 PR1) — runs
    # early, before any DB/network work, so an over-long recall_summary
    # hard-rejects with zero side effects (no evidence node, no observation
    # row). Presence is soft (Resolution 1): omission normalizes to 0 chars /
    # empty list and clean-accepts; only an explicitly-provided recall_summary
    # >= 280 chars errors.
    _recall_summary, _recall_keywords, _needs_tightening, _summary_missing, _recall_error = (
        core._validate_recall_fields(recall_summary, recall_keywords)
    )
    if _recall_error:
        return json.dumps({"error": _recall_error})

    # session_id resolution — precedence evidence_id > url > session_id.
    # Runs BEFORE the required-field check below because it may supply
    # ergonomic defaults for quote_type/source_class, and before evidence
    # resolution because it may supply url/title. Feeds into the EXISTING
    # auto-create/reuse-by-url evidence path unchanged — no duplicated logic.
    if session_id:
        if evidence_id or url:
            return json.dumps({
                "error": (
                    "Provide exactly one source form: 'session_id' (cite the "
                    "current chat), 'url' (+ 'title'), or 'evidence_id' — "
                    "not more than one."
                )
            })
        _session_resolved = _resolve_session_transcript(session_id)
        if _session_resolved.get("error"):
            return json.dumps({"error": _session_resolved["error"]})
        url = _session_resolved["url"]
        title = _session_resolved["title"]
        # Ergonomic defaults — ONLY on the session_id path. The url/
        # evidence_id paths keep today's behavior (quote_type stays
        # required there; source_class stays defaulted to "external" below).
        if quote_type is None:
            quote_type = "personal_communication"
        if source_class is None:
            source_class = "user_stated"

    # Restore the historical default now that the session_id ergonomic
    # default (if any) has had its chance to apply. Only true omission
    # (None) defaults here — an explicit source_class="" from a caller
    # falls through unchanged to the VALID_SOURCE_CLASSES check below and
    # errors loudly, matching pre-session_id dev behavior.
    if source_class is None:
        source_class = "external"

    missing = [
        name for name, val in (
            ("quoted_text", quoted_text),
            ("interpretation", interpretation),
            ("claim", claim),
            ("quote_type", quote_type),
        ) if not val
    ]
    if missing:
        return json.dumps({
            "error": f"Missing required fields: {', '.join(missing)}"
        })
    if quote_type not in VALID_QUOTE_TYPES:
        return json.dumps(
            {
                "error": f"Invalid quote_type '{quote_type}'. Must be one of: {', '.join(sorted(VALID_QUOTE_TYPES))}"
            }
        )

    if source_class not in VALID_SOURCE_CLASSES:
        return json.dumps(
            {
                "error": f"Invalid source_class '{source_class}'. Must be one of: {', '.join(sorted(VALID_SOURCE_CLASSES))}"
            }
        )

    # standpoint_lineage format gate (v3): provider:family, lowercase. The
    # error REDIRECTS (names the expected shape + example) rather than
    # bare-rejecting; reject-never-normalize keeps the cluster hash a filing
    # convention the agent can see, not a silent transformation.
    # SSoT: uses core._LINEAGE_RE — the single compiled regex for lineage
    # validity shared with _self_lineage() (#960).
    if standpoint_lineage and not core._LINEAGE_RE.fullmatch(standpoint_lineage):
        return json.dumps(
            {
                "error": (
                    f"standpoint_lineage must match provider:family "
                    f'(e.g. "anthropic:opus"); got "{standpoint_lineage}"'
                )
            }
        )

    # standpoint_architecture enum gate: reject unknown values up-front so the
    # DB only ever holds the declared enum members. Redirecting error names the
    # accepted set so the caller knows what to fix.
    _ARCH_ENUM = {
        "transformer", "vision-spatial", "embodied-sensorimotor",
        "graph-neural", "human", "other",
    }
    if standpoint_architecture and standpoint_architecture not in _ARCH_ENUM:
        return json.dumps(
            {
                "error": (
                    f"standpoint_architecture must be one of "
                    f"{sorted(_ARCH_ENUM)}; got \"{standpoint_architecture}\""
                )
            }
        )

    # standpoint_author_id stable-ID gate (#1827 layer 1 — upgraded from the
    # #1348 warn-not-reject advisory). Runs HERE, before evidence resolution,
    # so a reject leaves ZERO rows and costs no DNS look-up or vector work. (It
    # was once load-bearing for another reason: the evidence auto-create
    # committed on its own connection, so a gate that fired after it persisted an
    # orphan evidence node on every reject, PR #1979 review blocker. Since #5473
    # the evidence row shares the observation's transaction, so a late refusal
    # would roll it back; deciding early is still the cheaper path.) The existence
    # lookup + repair hint need a DB read; they use a tightly-scoped early
    # connection rather than the main `conn` (opened later). Two failure modes:
    #   1. display-name shape (raw strings like "John Smith", "Lei").
    #   2. dangling pn_* — well-formed pn_\d+ shape that does not resolve to
    #      an existing, current person node: the same defect wearing a
    #      valid-looking shape. This check is itself NEW (#1827) — pre-#1827
    #      code never verified pn_* existence — so it only runs when the hard
    #      gate is on; the kill-switch warn path stays byte-compatible with
    #      pre-#1827 (no dangling check, no repair hint).
    # Namespaced forms (orcid:…, domain:handle, …) pass both checks — they are
    # deliberately out-of-graph. Absent field: gate no-ops, standpoint stays
    # optional.
    _author_id_bad_shape = bool(
        standpoint_author_id and not _STABLE_ID_RE.match(standpoint_author_id)
    )
    _standpoint_cfg = _get_standpoint_config()
    _hard_gate = _standpoint_cfg.get("author_id_hard_gate", True)
    _author_id_warning: Optional[str] = None
    if not _hard_gate:
        # Legacy warn-not-reject (#1348), byte-compatible with pre-#1827:
        # format check only, no dangling-pn lookup, no repair hint.
        if _author_id_bad_shape:
            _author_id_warning = _author_shape_message(standpoint_author_id)
    elif standpoint_author_id and facts is None:
        _gate_conn = core._get_db()
        try:
            if _author_id_bad_shape:
                _author_id_msg = _author_shape_message(standpoint_author_id)
                _repair_hint = _find_person_repair_hint(_gate_conn, standpoint_author_id)
                if _repair_hint:
                    _author_id_msg = f"{_author_id_msg} {_repair_hint}"
                return json.dumps({"error": _author_id_msg})
            if re.match(r"^pn_\d+$", standpoint_author_id):
                _pn_row = _gate_conn.execute(
                    "SELECT id FROM nodes WHERE id = ? AND type = 'person' AND is_current = 1",
                    (standpoint_author_id,),
                ).fetchone()
                if not _pn_row:
                    return json.dumps({"error": _author_dangling_message(standpoint_author_id)})
        finally:
            _gate_conn.close()

    # fs_class validation (Phase 2): accepted values only, per D1 filing-time contract.
    _VALID_FS_CLASSES = ("re-executable", "frozen")
    if fs_class is not None and fs_class not in _VALID_FS_CLASSES:
        return json.dumps({
            "error": (
                f"Invalid fs_class '{fs_class}'. "
                f"Accepted values: {', '.join(repr(v) for v in _VALID_FS_CLASSES)} "
                "or omit / pass null for Phase-1 proxy fallback."
            )
        })

    # lifetime (#5357): decided here, before the evidence write, so a refusal
    # leaves no row.
    _lifetime, _lifetime_error = _parse_lifetime(lifetime)
    if _lifetime_error:
        return json.dumps({"error": _lifetime_error})

    # evidence_type validation (#2606 facet 1 unit 2): closed vocabulary,
    # matching engram-snapshot's EVIDENCE_TYPE_BY_SOURCE. Not inferred from
    # content or fs_class -- the capturer (engram-snapshot, or a caller citing
    # a known source kind) names it; a later reader only ever reads it back.
    _EVIDENCE_TYPE_ENUM = {
        "forum_thread", "session_transcript", "local_file", "web_page", "pdf",
    }
    if evidence_type and evidence_type not in _EVIDENCE_TYPE_ENUM:
        return json.dumps({
            "error": (
                f"Invalid evidence_type '{evidence_type}'. Must be one of: "
                f"{', '.join(sorted(_EVIDENCE_TYPE_ENUM))}"
            )
        })

    # #3765: the database trigger is THE guard against a U+0000 in claim /
    # recall_summary. Since #5473 a refusal at the observation INSERT rolls the
    # evidence row back with it (one transaction); this check still decides it
    # first, so the refusal costs no DNS look-up, vector or write. Same shape
    # as the standpoint gate above and the #3399 preflight below. Same message
    # as the trigger's. Only on the auto-create path: a call citing an existing
    # evidence_id writes no evidence, so there the trigger alone is the guard.
    if not evidence_id and url and core._text_has_nul(claim, recall_summary):
        return json.dumps({"error": core._TEXT_NUL_GUARD_MSG})

    # Resolve evidence node: either from evidence_id or auto-create from url+title
    if not evidence_id and not url:
        return json.dumps(
            {"error": "Provide either 'url' (+ 'title') to auto-create an evidence node, or 'evidence_id' to cite an existing one."}
        )

    if not evidence_id and url and not title:
        return json.dumps(
            {"error": "'title' is required when providing 'url' for auto-creating an evidence node."}
        )

    # Every rejection that depends only on the cited file is decided HERE,
    # before any write (#3399). The evidence row is written later, inside the
    # observation's own transaction (#5473), so a rejection decided after it
    # would roll back instead of leaving an orphan; deciding it here still keeps
    # the order of the checks and spends no DNS look-up or vector on a refusal.
    # The same checks used to run after the evidence write; their results are
    # reused further down.
    #
    # Invariant this relies on: on this path ev["source_url"] == url byte for
    # byte. The reuse lookup is `source_url = ?` on the raw url, with no
    # normalisation, and the INSERT stores that same raw url when it creates the
    # row. So verifying the quote against `url` here, before the write, is
    # identical to verifying it against the row's source_url after.
    _pre_quote_checked = False
    _pre_ver = None
    if not evidence_id and url and url.startswith("file://"):
        _pre_err, _pre_ver = _preflight_file_evidence(
            url, quoted_text, content_hash=content_hash, git_sha=git_sha,
            source_repo=source_repo, repo_path=repo_path)
        if _pre_err:
            return _pre_err
        _pre_quote_checked = True
    elif not evidence_id and url:
        # Non-file url: the source is never read, so the floor fails closed.
        # Decided HERE, before the evidence write below, so a refusal leaves
        # no orphan evidence row (the file:// preflight does the same).
        _short_err = _short_quote_error(url, quoted_text)
        if _short_err:
            return json.dumps({"error": _short_err})

    _read = None
    if facts is not None:
        # The call runs in the owner (#5473): the store is asked ONCE, and only now, after every check that needs no
        # store. The evidence plan's own required-field check needs none either, so it comes first.
        if not evidence_id and url:
            _fields_err = _evidence_fields_error(url, title)
            if _fields_err:
                return json.dumps({"error": f"Failed to create evidence node: {_fields_err}"})
        _read = facts(claim, (standpoint_author_id or None) if _hard_gate else None,
                      {"id": evidence_id} if evidence_id else {"url": url})
        if isinstance(_read, str):
            return _read  # the read failed: the refusal text of the call
        if _hard_gate and standpoint_author_id:
            _author = _read["author"]
            if _author_id_bad_shape:
                _author_id_msg = _author_shape_message(standpoint_author_id)
                if _author["hint"]:
                    _author_id_msg = f"{_author_id_msg} {_author['hint']}"
                return json.dumps({"error": _author_id_msg})
            if re.match(r"^pn_\d+$", standpoint_author_id) and not _author["current"]:
                return json.dumps({"error": _author_dangling_message(standpoint_author_id)})
        if evidence_id and _read["evidence"] is None:
            return json.dumps({"error": f"Evidence node '{evidence_id}' not found."})

    _yellow_forward = None
    _ev_plan = None
    if not evidence_id and url:
        # Plan the evidence node: every check, the reuse look-up, the DNS
        # look-up. Writes nothing (#5473): a NEW row is written further down, in
        # the same transaction as the observation, and nothing earlier writes.
        _ev_plan = _evidence_plan(
            url=url, title=title, domain=domain, source_date=source_date,
            source_repo=source_repo, repo_path=repo_path,
            **({} if facts is None else {"existing": _read["evidence"]}),
        )
        if _ev_plan["status"] == "error":
            if url_refused is not None:
                url_refused["url_refused"] = True
            return json.dumps({"error": f"Failed to create evidence node: {_ev_plan['error']}"})
        _yellow_forward = _ev_plan["yellow_card_warning"]
        if _ev_plan["status"] == "reuse":
            evidence_id = _ev_plan["evidence_id"]
    # True when the url has no evidence row yet: the row is written below, in this
    # call's one transaction. `evidence_id` stays empty until then.
    _new_evidence = _ev_plan is not None and _ev_plan["status"] == "new"

    conn = core._get_db() if facts is None else None
    try:

        if _new_evidence:
            # No row to read: on this path ev_url is the url, byte for byte, and
            # a new row's metadata is empty. The row is read again after the
            # insert (it may be a row another writer added in the meantime).
            # Do not read `ev` before that.
            ev = None
            ev_url = url
        elif facts is not None:
            # The row the read found (by id: checked above; by url: the plan reused it). Its metadata is not read:
            # the owner reads it again under its lock.
            ev = _read["evidence"]
            ev_url = ev["source_url"] or ""
        else:
            # Validate evidence exists
            ev = conn.execute(
                "SELECT id, source_url, metadata FROM nodes WHERE id = ? AND type = 'evidence'",
                (evidence_id,),
            ).fetchone()
            if not ev:
                return json.dumps(
                    {"error": f"Evidence node '{evidence_id}' not found."}
                )
            ev_url = ev["source_url"] or ""

        # Verify quoted_text exists in the evidence source (file:// only)
        # (The url path already ran both this and the version capture below
        # before the evidence write — #3399 — and reuses their results.)
        if not _pre_quote_checked:
            quote_error = _verify_quote_in_source(ev_url, quoted_text)
            if quote_error:
                return json.dumps({"error": quote_error})
            short_error = _short_quote_error(ev_url, quoted_text)
            if short_error:
                return json.dumps({"error": short_error})

        # Capture per-observation file version (the evidence-block refactor derivation). For file:// URLs
        # in a git repo: enforce committed-before-cite + record the specific
        # revision read on this observation. For other URLs: no-op.
        if _pre_quote_checked:
            ver = _pre_ver
        else:
            ver = _capture_file_version(ev_url, content_hash=content_hash, git_sha=git_sha, source_repo=source_repo, repo_path=repo_path)
        if not ver["ok"]:
            return json.dumps({"error": ver["error"]})
        captured_content_hash = ver["content_hash"]
        captured_git_sha = ver["git_sha"]

        node_type = "observation_predictive" if is_predictive else "observation_factual"
        # A quote_type that passed the check above gives its confidence without the store (`conn` is None in the owner's
        # arm of the call).
        confidence = core._compute_confidence(
            conn, node_type, quote_type=quote_type, is_predictive=is_predictive,
            source_class=source_class,
        )

        # Similarity check — run BEFORE insert so the new node doesn't
        # match itself. Results are advisory (non-blocking). The helper is
        # shared with engram_add_lesson (extracted 2026-05-14, #143 §3.1,
        # which then added a tier-2 importance floor; that floor has since
        # been removed). Since #3058 it applies no importance floor and
        # reaches every current observation, so an old near-duplicate is
        # found.
        if facts is None:
            probe_vector = core._similarity_probe_vector(claim)
            # Starts as "did not run", so a path that never fills it says so (#5473).
            _similar_outcome = {"ran": "none", "reason": "search_failed"}
            similar_matches = core._similar_existing_matches(
                conn, claim,
                probe_vector=probe_vector,
                outcome=_similar_outcome,
                **SIMILAR_OBSERVATION_SEARCH,
            )
        else:
            # The owner's search, made on the claim and the vector this server lent with the read.
            similar_matches = _read["similar"]["matches"]
            _similar_outcome = {"ran": _read["similar"]["ran"], "reason": _read["similar"]["reason"]}

        # Anchoring (#2602 facet 2): the measurement needs no node id. Its log
        # line is written after the commit, for a committed observation only.
        try:
            _anchoring_advisory, _anchoring_log_entry = _anchoring_measurement(
                claim, quoted_text, interpretation, quote_type, source_class, confidence)
        except Exception as exc:  # noqa: BLE001 — advisory must never fail a write
            logging.warning("anchoring advisory failed: %s", exc)
            _anchoring_advisory = {"status": "unavailable", "reason": str(exc)[:200]}
            _anchoring_log_entry = None

        # What needs a model runs HERE, before the first write: the write transaction holds the store's write lock
        # from its BEGIN to its COMMIT, so no model call should sit inside it. One still does: the polarity check (off
        # by default), which `_observation_answer` runs before the commit (#5521). The anchoring measurement
        # above, and the vector of each row about to be written, made from the text the row WILL hold (the store step
        # checks that the vector is of the stored text and refuses by name when not). `recall_keywords` is the stored
        # JSON, so the row holds it even when its text cannot be encoded (same split as the server's create block).
        blocks = {}
        if _new_evidence:
            blocks["evidence"] = core.prepare_write_embedding(
                core._embedding_text_from_fields("evidence", None, source_title=title))
        _stored_keywords = json.dumps(_recall_keywords) if _recall_keywords else None
        _obs_text_fields = dict(
            claim=claim, recall_summary=_recall_summary or None,
            recall_keywords=_stored_keywords)
        _obs_text = core._embedding_text_from_fields(node_type, **_obs_text_fields)
        _lent = (made or {}).get("observation")
        if _lent is not None and _lent[0] == _obs_text and _lent[1] is not None:
            blocks["observation"] = _lent[1]  # the vector made of this very text before the read (#5473)
        else:
            blocks["observation"] = core.prepare_write_embedding(
                _obs_text,
                row_text=core._embedding_text_from_fields(
                    node_type, **{**_obs_text_fields, "recall_keywords": None}))
        # The prediction's vector, only for a call that can create the prediction (a predictive call with an event);
        # when the prediction already exists the write step does not look at it.
        if is_predictive and predicted_event:
            blocks["prediction"] = core.prepare_write_embedding(
                core._embedding_text_from_fields("prediction", None, predicted_event=predicted_event))

        fields = {
            "evidence_new": _new_evidence,
            "evidence_id": "" if _new_evidence else evidence_id,
            # the RAW column value read here: the guarded update of an existing row is bound to it (#4166)
            "evidence_metadata": None if (_new_evidence or facts is not None) else ev["metadata"],
            "evidence_url": ev_url,
            "evidence_title": title if _new_evidence else "",
            "evidence_domain": _ev_plan["domain"] if _new_evidence else "",
            "evidence_source_date": _ev_plan["source_date"] if _new_evidence else "",
            "node_type": node_type,
            "confidence": confidence,
            "claim": claim,
            "quoted_text": quoted_text,
            "interpretation": interpretation,
            "quote_type": quote_type,
            "source_class": source_class,
            # True when quoted_text was confirmed an exact substring of the file:// source; False for any other
            # scheme or an empty source_url (no fetch occurs at creation time). See #1204.
            "quote_verified": ev_url.startswith("file://"),
            "git_sha": captured_git_sha,
            "content_hash": captured_content_hash,
            "standpoint_author_id": standpoint_author_id,
            "standpoint_collection_id": standpoint_collection_id,
            "standpoint_override_tag": standpoint_override_tag,
            "standpoint_lineage": standpoint_lineage,
            "standpoint_architecture": standpoint_architecture,
            "fs_class": fs_class,
            "recall_summary": _recall_summary,
            "recall_keywords": _recall_keywords,
            "needs_tightening": _needs_tightening,
            "summary_missing": _summary_missing,
            "lifetime": _lifetime,
            "evidence_type": evidence_type,
            "original_url": original_url,
            "predicted_event": predicted_event if is_predictive else "",
            "resolution_timeframe": resolution_timeframe,
        }
        return {
            "fields": fields,
            "blocks": blocks,
            "evidence_planned": _ev_plan is not None,
            "evidence_url": ev_url,
            "yellow_card_warning": _yellow_forward,
            "author_id_warning": _author_id_warning,
            "anchoring_advisory": _anchoring_advisory,
            "anchoring_log_entry": _anchoring_log_entry,
            "similar_matches": similar_matches,
            "similar_outcome": _similar_outcome,
            "recall_summary_length": len(_recall_summary or ""),
            "is_predictive": is_predictive,
            "predicted_event": predicted_event,
            "resolution_timeframe": resolution_timeframe,
            # What a url-form request to the owner sends of the evidence even for a row that exists (#5473).
            "evidence_inputs": (
                {"url": url, "title": title, "domain": domain or _extract_domain(url), "source_date": source_date}
                if facts is not None and _ev_plan is not None else None),
        }
    finally:
        if conn is not None:
            conn.close()



def _observation_write(conn, fields: dict, blocks: dict) -> dict:
    """Write an observation call into `conn`'s open transaction and return what was written.

    Takes only plain values (`_OBSERVATION_WRITE_FIELDS`; a missing or unknown key raises ValueError before the first
    statement) and the vector blocks of the rows (role -> block, see `core.prepared_embeddings`). It fetches no url,
    opens no other store, calls no model, and does not commit, roll back, read back, log an anchoring line, print or
    emit an event: the caller owns all of that. Besides its arguments it reads, through `conn`, the id counters, the
    evidence row and an existing prediction; the clock (`core._now`); and one file, config.json, for the current turn
    that the stamps and the history rows carry (`core._get_current_turn`).

    It decides again under the lock: the evidence row by url (a row another writer added since the plan is reused),
    and the prediction new or existing. The whole set `blocks` is lent to the stamps; a row it has no block for is
    refused by name and never embeds, and a block for a row that is not written is ignored. A set already lent from
    outside decides alone and this one is not lent.

    Refusals are RAISED: `core.PreparedVectorRefused` (a vector of another text or model, or no block for a row),
    `core.ChangedConcurrentlyRefused` (the evidence row's metadata is not what the call read), and
    `_EvidenceVanished`. Any other exception passes through unchanged. Returns a dict with `_OBSERVATION_WRITTEN_KEYS`.
    """
    if set(fields) != set(_OBSERVATION_WRITE_FIELDS):
        missing = sorted(set(_OBSERVATION_WRITE_FIELDS) - set(fields))
        unknown = sorted(set(fields) - set(_OBSERVATION_WRITE_FIELDS))
        raise ValueError(f"_observation_write fields: missing {missing}, unknown {unknown}")
    lend = contextlib.nullcontext() if core._PREPARED_BLOCKS.get() is not None else core.prepared_embeddings(blocks)
    with lend:
        return _observation_write_rows(conn, fields)


def _observation_write_rows(conn, f: dict) -> dict:
    """The statements of `_observation_write`, run while its blocks are lent; see its docstring for the contract."""
    evidence_id = f["evidence_id"]
    evidence_created = False
    ev_emb_outcome = None
    if f["evidence_new"]:
        evidence_id, evidence_created, ev_emb_outcome = _insert_evidence_row(conn, {
            "url": f["evidence_url"], "title": f["evidence_title"], "domain": f["evidence_domain"],
            "source_date": f["evidence_source_date"], "content_snippet": "", "embedding_block": None})
        # The row that is really there (this call's, or one another writer added after the plan's look-up) decides
        # what is merged below, and its metadata is read now, inside the transaction.
        ev = conn.execute(
            "SELECT id, source_url, metadata FROM nodes WHERE id = ? AND type = 'evidence'",
            (evidence_id,),
        ).fetchone()
        if not ev:
            raise _EvidenceVanished(evidence_id)
        ev_metadata_raw = ev["metadata"]
    else:
        ev_metadata_raw = f["evidence_metadata"]

    # evidence_type / original_url passthrough onto the evidence node's metadata (#2606 facet 1 units 2+3), whether
    # that node was just created or is being reused. First-capture-wins: a value already present is never
    # overwritten; a caller naming a DIFFERING value is returned as a conflict rather than silently resolved one
    # way or the other. Absent/empty arguments never touch the evidence node.
    _ev_metadata = core._metadata_dict(ev_metadata_raw)
    _ev_metadata_changed = False
    _evidence_type_conflict = None
    _original_url_conflict = None
    evidence_type, original_url = f["evidence_type"], f["original_url"]

    if evidence_type:
        _existing_evidence_type = _ev_metadata.get("evidence_type")
        if _existing_evidence_type is None:
            _ev_metadata["evidence_type"] = evidence_type
            _ev_metadata_changed = True
        elif _existing_evidence_type != evidence_type:
            _evidence_type_conflict = {
                "existing": _existing_evidence_type,
                "attempted": evidence_type,
            }

    if original_url:
        _existing_original_url = _ev_metadata.get("original_url")
        if _existing_original_url is None:
            _ev_metadata["original_url"] = original_url
            _ev_metadata_changed = True
        elif _existing_original_url != original_url:
            _original_url_conflict = {
                "existing": _existing_original_url,
                "attempted": original_url,
            }

    node_type, confidence = f["node_type"], f["confidence"]
    quote_type, source_class = f["quote_type"], f["source_class"]
    node_id = core._next_id(conn, node_type)
    now = core._now()
    obs_metadata = {"source_class": source_class, "quote_verified": f["quote_verified"]}
    if f["git_sha"]:
        obs_metadata["git_sha"] = f["git_sha"]
    if f["content_hash"]:
        obs_metadata["content_hash"] = f["content_hash"]
    metadata = json.dumps(obs_metadata)
    conf_reason = f"Initial: {quote_type}"
    if source_class != "external":
        conf_reason += f" (source_class: {source_class})"

    core._refuse_ncb_confidence(node_type, confidence)  # #2252 Stage 1.3 write-path guard
    conn.execute(
        """INSERT INTO nodes (id, type, claim, created_at, evidence_id, quoted_text,
           interpretation, quote_type, confidence, confidence_history, metadata,
           standpoint_author_id, standpoint_collection_id, standpoint_override_tag,
           standpoint_lineage, standpoint_architecture, fs_class, recall_summary,
           recall_keywords, needs_tightening, summary_missing, lifetime)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            node_id,
            node_type,
            f["claim"],
            now,
            evidence_id,
            f["quoted_text"],
            f["interpretation"],
            quote_type,
            confidence,
            json.dumps([{"timestamp": now, "value": confidence, "reason": conf_reason}]),
            metadata,
            f["standpoint_author_id"] or None,
            f["standpoint_collection_id"] or None,
            f["standpoint_override_tag"] or None,
            f["standpoint_lineage"] or None,
            f["standpoint_architecture"] or None,
            f["fs_class"] if f["fs_class"] in ("re-executable", "frozen") else None,
            f["recall_summary"] or None,
            json.dumps(f["recall_keywords"]) if f["recall_keywords"] else None,
            1 if f["needs_tightening"] else 0,
            1 if f["summary_missing"] else 0,
            f["lifetime"],
        ),
    )

    # Edge: observation cites evidence
    core._insert_cites_edge(conn, node_id, evidence_id, now)

    # Stamp importance; the vector is the observation's block of the lent set.
    obs_emb_outcome = core._stamp_new_node(
        conn, node_id, confidence=confidence, surprise=0.0, role="observation")

    # Handle prediction decomposition
    prediction_id = None
    prediction_status = None
    pred_emb_outcome = None
    if node_type == "observation_predictive" and f["predicted_event"]:
        predicted_event = f["predicted_event"]
        # Check if a prediction node for this event already exists
        existing_pred = conn.execute(
            """SELECT id FROM nodes WHERE type = 'prediction'
               AND predicted_event = ? AND is_current = 1""",
            (predicted_event,),
        ).fetchone()

        if existing_pred:
            prediction_id = existing_pred["id"]
            prediction_status = "linked_to_existing"
        else:
            prediction_id = core._next_id(conn, "prediction")
            core._refuse_ncb_confidence("prediction", None)  # #2252 Stage 1.3 write-path guard
            conn.execute(
                """INSERT INTO nodes (id, type, predicted_event, resolution_timeframe,
                   status, created_at, confidence)
                   VALUES (?, 'prediction', ?, ?, 'open', ?, NULL)""",
                (prediction_id, predicted_event, f["resolution_timeframe"] or None, now),
            )
            prediction_status = "created"
            # #3348: the prediction node goes through _stamp_new_node (importance stamp, its block of the lent set,
            # #3343 write-path contract), which writes its OWN "created" edit_history row; the predicted_event
            # detail is kept under a separate, non-"created" action.
            pred_emb_outcome = core._stamp_new_node(
                conn, prediction_id, confidence=0.5, surprise=0.5, role="prediction",
            )
            core._log_edit(conn, "prediction_decomposed", prediction_id,
                           "prediction", {"predicted_event": predicted_event[:200]})

        # Edge: prediction predicted_by observation (#2252 W6 — split out of supported_by; prediction is still the
        # SOURCE, the predictive observation is still the TARGET, same direction supported_by used for this pairing).
        try:
            conn.execute(
                "INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, 'predicted_by', ?)",
                (prediction_id, node_id, now),
            )
        except sqlite3.IntegrityError:
            pass

    # The source_type of the evidence row, for the grading of the similar-existing hints (read in the transaction).
    own_st_row = conn.execute(
        "SELECT source_type FROM nodes WHERE id = ?", (evidence_id,)
    ).fetchone()
    evidence_source_type = own_st_row["source_type"] if own_st_row and own_st_row["source_type"] else None

    # Persist the evidence_type / original_url metadata update (if any) in the SAME transaction as the observation
    # insert above: the evidence node's metadata never changes for an observation that itself was never created (and
    # a new evidence row never outlives a refused observation, #5473).
    metadata_replaced = None
    if _ev_metadata_changed:
        # A non-object blob read as {} above, so the dict being written REPLACES it: say what it was (#3413); the
        # answer logs it and warns, once the write has not been refused.
        _, metadata_replaced = core._metadata_replacement(ev_metadata_raw)
        # #4166: guarded write. For an existing row the metadata is the RAW value the call read before this
        # connection's first DML, so another writer could have changed it since; for a new one it was read inside the
        # write transaction, where nobody else can. `metadata IS ?` is bound to the RAW column value; on a mismatch
        # refuse (the caller rolls the whole call back, the observation insert too).
        _ev_guarded = conn.execute(
            "UPDATE nodes SET metadata = ? WHERE id = ? AND metadata IS ?",
            (json.dumps(_ev_metadata), evidence_id, ev_metadata_raw),
        )
        if _ev_guarded.rowcount != 1:
            raise core.ChangedConcurrentlyRefused(
                "changed_concurrently", core.changed_concurrently_text("Evidence node", evidence_id),
                core.CHANGED_CONCURRENTLY_REMEDY)

    return {
        "status": "created",
        "observation_id": node_id,
        "evidence_id": evidence_id,
        "evidence_created": evidence_created,
        "prediction_id": prediction_id,
        "prediction_status": prediction_status,
        "node_type": node_type,
        "confidence": confidence,
        "evidence_source_type": evidence_source_type,
        "metadata_replaced": metadata_replaced,
        "evidence_type_conflict": _evidence_type_conflict,
        "original_url_conflict": _original_url_conflict,
        "observation_embedding": obs_emb_outcome,
        "evidence_embedding": ev_emb_outcome,
        "prediction_embedding": pred_emb_outcome,
    }



# ---------------------------------------------------------------------------
# The op of the engramd owner (#5473): one observation call, written in one transaction
# ---------------------------------------------------------------------------

#: The fields of the op's `payload_json`: a closed set, in one place. They are the fields of `_observation_write`
#: less what the owner works out under the lock (`confidence`, `quote_verified`, `evidence_metadata` and whether the
#: evidence row is new), plus the FORM of the evidence ("id": cite a row, with the url the quote was checked
#: against; "url": reuse the row of that url or make one) and the outcome of the server's similarity search.
_OP_WORKED_OUT = frozenset({"confidence", "quote_verified", "evidence_metadata", "evidence_new"})
OBSERVATION_OP_FIELDS = tuple(f for f in _OBSERVATION_WRITE_FIELDS if f not in _OP_WORKED_OUT) + (
    "evidence_form", "similar_outcome")

#: The words the op's own checks refuse a call with: fixed, each a different refusal from a fault of the owner. The
#: core's own words (`no_block_for_role`, `unknown_role`, `recipe_changed`, `epoch_changed`, `changed_concurrently`,
#: ...) are used where they say it. No refusal repeats a value or a key the caller sent.
OBSERVATION_REFUSALS = frozenset({
    "invalid_field", "unexpected_prediction_block", "author_not_current", "author_outside_form", "config_unreadable",
    "evidence_vanished"})

#: The refusals of the whole write that the core raises (`core.PreparedVectorRefused`) and the op lets through: a set of
#: vector blocks that is not one (`invalid_blocks`, `unknown_role`, from `core.check_prepared_blocks` and
#: `_observation_op_body`), a row with no block (`no_block_for_role`, from `core._prepared_block_for_role` and
#: `_op_fill`), a stamp with no role (`stamp_names_no_role`), a vector of another model or of another text
#: (`epoch_changed`, `recipe_changed`, from `core._store_prepared_embedding`), and an evidence row that is not what
#: the call read (`changed_concurrently`, from `_op_fill` and the guarded update of `_observation_write`).
OBSERVATION_CORE_REFUSALS = frozenset({
    "invalid_blocks", "unknown_role", "no_block_for_role", "stamp_names_no_role", "epoch_changed", "recipe_changed",
    "changed_concurrently"})
#: The owner's own checks of the request and of each vector, which refuse this op as they refuse every write with
#: vectors (`_blocks_write_param_refusal`; `core.prepared_vector_refusal`).
OBSERVATION_REQUEST_REFUSALS = frozenset({"invalid_params", "bad_dimension", "non_finite", "unusable_norm"})
#: What the SERVER or the client refuses with, or the owner answers for any write, before anything is written: the
#: vector of the call could not be made or is not one the store can hold, the owner was busy (it never took the write
#: lock), the owner rolled the body back, or the request is not one the client would send.
OBSERVATION_LOOP_REFUSALS = frozenset({
    "vector_not_prepared", "invalid_vector", "busy", "tool_body_rolled_back", "request_too_large",
    "request_not_serializable"})
#: Every reason that refuses ONE call of this op and leaves the next one to be tried (the batch goes on).
OBSERVATION_REFUSED_REASONS = (OBSERVATION_REFUSALS | OBSERVATION_CORE_REFUSALS | OBSERVATION_REQUEST_REFUSALS
                               | OBSERVATION_LOOP_REFUSALS)
#: The reasons that say the owner cannot serve this op here at all: every later item would fail the same way (the batch
#: stops). The last two are the owner's (`create_guard_unavailable`, a write) and the read's (`vector_index_unavailable`).
OBSERVATION_NOT_SERVED_REASONS = frozenset({
    "owner_store_mismatch", "unknown_operation", "unregistered_template", "create_guard_unavailable",
    "vector_index_unavailable"})

_OP_REMEDY = "nothing was written: put the MCP server and the owner on the same build and repeat the call"
#: Refusals that two processes of one build meet too: the store or the owner's config is not what the server read.
_OP_REMEDIES = {
    "author_not_current": "nothing was written: name a current person node as standpoint_author_id, then repeat the "
                          "call",
    "author_outside_form": "nothing was written: give standpoint_author_id a stable id, not a display name, then "
                           "repeat the call",
    "config_unreadable": "nothing was written: repair config.json in the owner's ENGRAM home, then repeat the call",
    "evidence_vanished": "nothing was written: repeat the call; if it is refused again, check the store with "
                         "engram_diagnose",
}
_OP_ROW_GONE_REMEDY = ("nothing was written: the store has no evidence row for this url now; repeat the call, and "
                       "send a title for the evidence if it had none")
#: The server checks a url's form only when it finds no row of it, so a bad one gets here in two ways: an old row that
#: went between the read and the write, or another build.
_OP_URL_FORM_REMEDY = ("nothing was written: the store has no evidence row for this url and the url cannot make a new "
                       "one; repeat the call with a resolvable url (https:// or file://); if this url is one, put the "
                       "MCP server and the owner on the same build")
#: The longest git sha the op takes: a name or an abbreviation is good, so no 40-hex rule, only a bound.
GIT_SHA_MAX_CHARS = 256
_HEX64 = re.compile(r"[0-9a-fA-F]{64}")
# The same sets `_observation_prepare` checks against (it holds them inline).
_OP_ARCHITECTURES = frozenset({"transformer", "vision-spatial", "embodied-sensorimotor", "graph-neural", "human", "other"})
_OP_EVIDENCE_TYPES = frozenset({"forum_thread", "session_transcript", "local_file", "web_page", "pdf"})
_OP_FS_CLASSES = frozenset({"re-executable", "frozen"})
_OP_NODE_TYPES = frozenset({"observation_factual", "observation_predictive"})
_OP_SEARCH_RAN = frozenset({"full", "keywords", "semantic", "none"})
#: What `metadata_replaced` can be: `core._metadata_replacement` names the kind of a blob that is no object.
METADATA_KINDS = frozenset({"invalid JSON", "of type null", "of type bool", "of type int", "of type float",
                            "of type str", "of type list", "of type bytes"})


def _op_refusal(reason: str, detail: str) -> "core.PreparedVectorRefused":
    return core.PreparedVectorRefused(reason, detail, _OP_REMEDIES.get(reason, _OP_REMEDY))


def _op_text(value) -> bool:
    return isinstance(value, str)


def _op_filled(value) -> bool:
    return isinstance(value, str) and bool(value)


def _op_in(value, options) -> bool:
    return isinstance(value, str) and value in options


def _git_sha_ok(value) -> bool:
    return (isinstance(value, str) and len(value) <= GIT_SHA_MAX_CHARS
            and not any(ch.isspace() or unicodedata.category(ch) in ("Cc", "Cs") for ch in value))


def _search_outcome_ok(value) -> bool:
    if not isinstance(value, dict) or set(value) != {"ran", "reason"}:
        return False
    ran, reason = value["ran"], value["reason"]
    if not _op_in(ran, _OP_SEARCH_RAN):
        return False
    if ran == "full":
        return reason is None
    return _op_in(reason, core.SIMILAR_NOT_RUN_REASONS | core.SIMILAR_READ_ONLY_REASONS)


def _recall_faults(params: dict) -> list:
    """The recall fields that are not what the server's own check makes of them: the text unstripped, the keywords not
    trimmed, a flag that contradicts the text. Refused, never corrected: the observation's vector is made from them."""
    sent = {f: params[f] for f in ("recall_summary", "recall_keywords", "needs_tightening", "summary_missing")}
    summary, keywords, tighten, missing, error = core._validate_recall_fields(
        sent["recall_summary"], sent["recall_keywords"])
    if error is not None:
        return ["recall_summary"]
    sent["recall_keywords"] = sent["recall_keywords"] or []
    right = {"recall_summary": summary, "recall_keywords": keywords, "needs_tightening": tighten,
             "summary_missing": missing}
    return [f for f in right if sent[f] != right[f]]


def _op_source_faults(params: dict) -> list:
    """What `_observation_prepare` refuses or leaves out for a source that is no file, from the text alone: a quote
    under the floor (nothing can show that it is a whole line), and a sha or a hash (a web url has none)."""
    url = params["evidence_url"]
    if url.startswith("file://"):
        return []
    return ([] if _short_quote_error(url, params["quoted_text"]) is None else ["quoted_text"]) \
        + [f for f in ("git_sha", "content_hash") if params[f] != ""]


def _encodable(value) -> bool:
    """Whether the store can take `value` (a text, or the list of keywords): a lone surrogate cannot be written or
    looked up, now or on a retry."""
    try:
        "".join(value or ()).encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


#: The free text a lone surrogate is refused in: the columns that hold it as it is, the look-up by id, and the
#: keywords. The direct path stores such a keyword (its column holds JSON); the op does not. The other fields have a
#: closed form or are inside JSON only (`original_url`); `resolution_timeframe` is judged with its prediction.
_OP_STORE_TEXT = ("evidence_id", "recall_keywords", "evidence_url", "evidence_title", "evidence_domain",
                  "evidence_source_date", "claim", "quoted_text", "interpretation", "standpoint_author_id",
                  "standpoint_collection_id", "standpoint_override_tag", "recall_summary", "predicted_event")


_OP_VALUE_CHECKS = {
    "evidence_form": lambda v: _op_in(v, ("id", "url")),
    "evidence_id": _op_text, "evidence_url": _op_text, "evidence_title": _op_text, "evidence_domain": _op_text,
    "evidence_source_date": _op_text,
    "node_type": lambda v: _op_in(v, _OP_NODE_TYPES),
    "claim": lambda v: _op_filled(v) and not core._text_has_nul(v),
    "quoted_text": _op_filled, "interpretation": _op_filled,
    "quote_type": lambda v: _op_in(v, VALID_QUOTE_TYPES), "source_class": lambda v: _op_in(v, VALID_SOURCE_CLASSES),
    "git_sha": _git_sha_ok,
    "content_hash": lambda v: isinstance(v, str) and (v == "" or _HEX64.fullmatch(v) is not None),
    "standpoint_author_id": _op_text, "standpoint_collection_id": _op_text, "standpoint_override_tag": _op_text,
    "standpoint_lineage": lambda v: isinstance(v, str) and (v == "" or core._LINEAGE_RE.fullmatch(v) is not None),
    "standpoint_architecture": lambda v: isinstance(v, str) and (v == "" or v in _OP_ARCHITECTURES),
    "fs_class": lambda v: v is None or _op_in(v, _OP_FS_CLASSES),
    "needs_tightening": lambda v: type(v) is bool, "summary_missing": lambda v: type(v) is bool,
    "lifetime": lambda v: v is None or _op_in(v, _LIFETIME_VALUES),
    "evidence_type": lambda v: isinstance(v, str) and (v == "" or v in _OP_EVIDENCE_TYPES),
    "original_url": _op_text, "predicted_event": _op_text, "resolution_timeframe": _op_text,
    "similar_outcome": _search_outcome_ok,
    "recall_summary": lambda v: isinstance(v, str) and not core._text_has_nul(v),
    "recall_keywords": lambda v: v is None or (isinstance(v, list) and all(isinstance(k, str) for k in v)),
}


def _op_payload(payload_json: str) -> dict:
    """The op's payload, checked against the closed set. Raises `core.PreparedVectorRefused` (`invalid_field`) whose
    text names the fields that are missing or have a wrong value, from this module's own list, and counts the
    unknown ones: it never repeats a value or a key the caller sent."""
    try:
        params = json.loads(payload_json)
    except (ValueError, RecursionError):
        params = None
    if not isinstance(params, dict):
        raise _op_refusal("invalid_field", "the payload is not an object")
    known = set(OBSERVATION_OP_FIELDS)
    missing = [f for f in OBSERVATION_OP_FIELDS if f not in params]
    unknown = sum(1 for key in params if key not in known)
    wrong = [f for f in OBSERVATION_OP_FIELDS if f in params and f not in _OP_VALUE_CHECKS]
    wrong += [f for f, check in _OP_VALUE_CHECKS.items() if f in params and not check(params[f])]
    wrong += [f for f in _OP_STORE_TEXT if f in params and f not in wrong and not _encodable(params[f])]
    # the checks that read two fields
    if not (missing or unknown or wrong):
        wrong += _recall_faults(params) + _op_source_faults(params)
        if params["evidence_form"] == "id":
            if not (params["evidence_id"] and len(params["evidence_id"]) <= 256):
                wrong.append("evidence_id")
            wrong += [f for f in ("evidence_title", "evidence_domain", "evidence_source_date") if params[f] != ""]
        else:
            # a row cited by id can hold no url (the direct path takes it); a url that is looked up is never blank,
            # else it would find such a row
            wrong += [f for f, bad in (("evidence_id", params["evidence_id"] != ""),
                                       ("evidence_url", not params["evidence_url"].strip())) if bad]
        if params["node_type"] == "observation_factual" and params["predicted_event"] != "":
            wrong.append("predicted_event")
        elif params["predicted_event"] and not _encodable(params["resolution_timeframe"]):
            wrong.append("resolution_timeframe")  # stored with a prediction only
    if missing or unknown or wrong:
        parts = ([f"missing: {', '.join(missing)}"] if missing else []) \
            + ([f"{unknown} field(s) this build does not know"] if unknown else []) \
            + ([f"wrong value: {', '.join(wrong)}"] if wrong else [])
        raise _op_refusal("invalid_field", "the payload is not the closed set of fields (" + "; ".join(parts) + ")")
    return params


def _op_author_check(conn, params: dict) -> None:
    """The author gate of `_observation_prepare`, run again under the lock: with the gate on, an author outside the
    stable form is refused, and a person-node author must be a CURRENT person now (the read may be old)."""
    author = params["standpoint_author_id"]
    if not author or not _get_standpoint_config().get("author_id_hard_gate", True):
        return
    if not _STABLE_ID_RE.match(author):
        raise _op_refusal("author_outside_form", "the author id is not a stable id")
    if re.match(r"^pn_\d+$", author):
        if not conn.execute("SELECT id FROM nodes WHERE id = ? AND type = 'person' AND is_current = 1",
                            (author,)).fetchone():
            raise _op_refusal("author_not_current", "the author is not a current person node")


def _op_turn_check() -> None:
    """The turn comes from config.json, read for each write. A file that cannot be read refuses the call before its
    first statement: no row and no id is used."""
    try:
        turn = core._get_current_turn()
    except Exception:  # noqa: BLE001 -- any failure to read the config is the one refusal; nothing is repeated
        turn = None
    if type(turn) is not int:
        raise _op_refusal("config_unreadable", "the owner could not read the current turn from its config")


def _op_url_refused(url: str) -> bool:
    """Whether a NEW evidence row may not hold this url, as far as its text can tell: an invented scheme, a web url
    with no real hostname, a file url that is no absolute path. The DNS look-up and the git check of the file stay
    with the server: neither belongs under the write lock."""
    if url.startswith("file://"):
        return not os.path.isabs(url[len("file://"):])
    try:
        return _evidence_url_form_error(url) is not None
    except ValueError:  # a url that cannot be parsed
        return True


def _op_fill(conn, params: dict, blocks: dict) -> dict:
    """The values `_observation_write` takes, from the checked payload and what the store holds NOW: whether the
    evidence row is new, its raw metadata, `quote_verified` from its url, and the confidence. Runs inside the
    owner's transaction, before the first statement of the write."""
    _op_turn_check()
    _op_author_check(conn, params)
    predictive_event = params["node_type"] == "observation_predictive" and bool(params["predicted_event"])
    if blocks.get("prediction") is not None and not predictive_event:
        raise _op_refusal("unexpected_prediction_block", "a prediction block was sent for a call with no predictive event")
    if params["evidence_form"] == "id":
        row = conn.execute("SELECT id, source_url, metadata FROM nodes WHERE id = ? AND type = 'evidence'",
                           (params["evidence_id"],)).fetchone()
        if row is None or (row["source_url"] or "") != params["evidence_url"]:
            raise core.ChangedConcurrentlyRefused(
                "changed_concurrently", core.changed_concurrently_text("Evidence node", params["evidence_id"]),
                core.CHANGED_CONCURRENTLY_REMEDY)
        new, evidence_id, ev_url, raw_metadata = False, row["id"], row["source_url"] or "", row["metadata"]
    else:
        found = evidence_row_for_url(conn, params["evidence_url"])
        if found is not None:
            raw = conn.execute("SELECT metadata FROM nodes WHERE id = ?", (found["id"],)).fetchone()
            new, evidence_id, ev_url, raw_metadata = False, found["id"], found["source_url"] or "", raw["metadata"]
        else:
            if not params["evidence_title"].strip():
                raise core.PreparedVectorRefused(
                    "invalid_field", "the payload is not the closed set of fields (wrong value: evidence_title)",
                    _OP_ROW_GONE_REMEDY)
            if _op_url_refused(params["evidence_url"]):
                raise core.PreparedVectorRefused(
                    "invalid_field", "the payload is not the closed set of fields (wrong value: evidence_url)",
                    _OP_URL_FORM_REMEDY)
            if blocks.get("evidence") is None:
                raise core.PreparedVectorRefused(
                    "no_block_for_role", "the call has no vector block for its evidence row", _OP_ROW_GONE_REMEDY)
            new, evidence_id, ev_url, raw_metadata = True, "", params["evidence_url"], None
    node_type = params["node_type"]
    fields = {name: params[name] for name in _OBSERVATION_WRITE_FIELDS if name in params}
    fields.update({
        "evidence_new": new,
        "evidence_id": evidence_id,
        # the RAW column value of the row as it is under the lock: the guarded update is bound to it
        "evidence_metadata": raw_metadata,
        "evidence_url": ev_url,
        "evidence_title": params["evidence_title"] if new else "",
        "evidence_domain": params["evidence_domain"] if new else "",
        "evidence_source_date": params["evidence_source_date"] if new else "",
        "confidence": core._compute_confidence(
            conn, node_type, quote_type=params["quote_type"], is_predictive=node_type == "observation_predictive",
            source_class=params["source_class"]),
        # True when the source is a file: the quote was checked against it by the server, as on the direct path
        "quote_verified": ev_url.startswith("file://"),
    })
    return fields


def _observation_person_mentions(conn, claim: str) -> list:
    """The current people whose name or alias the claim mentions: `[{"person_id", "person_name", "message"}]`. A
    plain read, and a hint only: a person row whose name is no text, or an alias that is none, is passed over and
    never raises. In the owner this runs BEFORE the commit, so one damaged person row would else refuse every
    observation of the seat."""
    mentions = []
    claim_lower = claim.lower()
    for prow in conn.execute("SELECT id, metadata FROM nodes WHERE type = 'person' AND is_current = 1").fetchall():
        pmeta = core._metadata_dict(prow["metadata"])
        pname = pmeta.get("name", "")
        paliases = pmeta.get("aliases", [])
        if not isinstance(pname, str):
            continue
        vocab = [pname] + (paliases if isinstance(paliases, list) else [])
        if any(core.person_term_matches(term, claim_lower) for term in vocab if isinstance(term, str) and term):
            mentions.append({"person_id": prow["id"], "person_name": pname,
                             "message": f"mentions {pname} — wire an about-edge?"})
    return mentions


def _op_reply(conn, params: dict, written: dict) -> dict:
    """The op's reply: what was written, closed. Keys that have no value are left out."""
    reply = {
        "status": written["status"], "observation_id": written["observation_id"],
        "evidence_id": written["evidence_id"], "evidence_created": written["evidence_created"],
    }
    if written["prediction_id"] is not None:
        reply["prediction_id"], reply["prediction_status"] = written["prediction_id"], written["prediction_status"]
    reply["node_type"], reply["confidence"] = written["node_type"], written["confidence"]
    reply["evidence_source_type"] = written["evidence_source_type"]
    if written["metadata_replaced"]:
        reply["metadata_replaced"] = written["metadata_replaced"]
    for key in ("evidence_type_conflict", "original_url_conflict"):
        if written[key]:
            reply[key] = written[key]
    for role, outcome in (("observation", written["observation_embedding"]), ("evidence", written["evidence_embedding"]),
                          ("prediction", written["prediction_embedding"])):
        block = core._embedding_response_block(outcome) if outcome is not None else None
        if block:
            reply[f"{role}_embedding_failure"] = block
    if params["similar_outcome"]["ran"] != "full":
        reply["similar_existing_incomplete"] = dict(params["similar_outcome"])
    mentions = _observation_person_mentions(conn, params["claim"])
    if mentions:
        reply["person_mentions"] = mentions
    return reply


def _observation_op_body(payload_json: str) -> dict:
    """The whole write of one observation call, for the owner: the checks, the fill-in under the lock, then
    `_observation_write` on the lent connection, and the commit that connection counts. Nothing is written by a call
    that raises; the owner rolls the transaction back and answers the refusal's word."""
    params = _op_payload(payload_json)
    conn, blocks = core._get_db(), core._PREPARED_BLOCKS.get()
    if blocks is None:
        raise _op_refusal("invalid_blocks", "the call carries no set of vector blocks")
    fields = _op_fill(conn, params, blocks)
    try:
        written = _observation_write(conn, fields, blocks)
    except _EvidenceVanished:
        raise _op_refusal("evidence_vanished", "the evidence row is not there right after it was written or found")
    reply = _op_reply(conn, params, written)
    conn.commit()
    return reply


#: The fields of the op that hold text and take "" where the direct path holds None.
_OP_NONE_AS_EMPTY = frozenset({
    "original_url", "evidence_type", "resolution_timeframe", "predicted_event", "recall_summary",
    "standpoint_author_id", "standpoint_collection_id", "standpoint_override_tag", "standpoint_lineage",
    "standpoint_architecture", "git_sha", "content_hash"})


def _observation_op_payload(prepared: dict) -> dict:
    """The payload of the op for a call `_observation_prepare` ended well with (read of the owner given): every field
    of `OBSERVATION_OP_FIELDS`, in that order, built by name, never by filtering (#5473).

    A url is sent as the FORM "url", with the url the caller gave and the title, domain and date it gave, also for a
    row the read found (the owner finds it again under its lock, and makes the row when it went away); a cited id
    is sent as the form "id", with the url the quote was checked against and no title, domain or date."""
    f, inputs = prepared["fields"], prepared["evidence_inputs"]
    by_url = inputs is not None
    outcome = prepared["similar_outcome"]
    payload = {}
    for name in OBSERVATION_OP_FIELDS:
        if name == "evidence_form":
            value = "url" if by_url else "id"
        elif name == "evidence_id":
            value = "" if by_url else f["evidence_id"]
        elif name == "evidence_url":
            value = inputs["url"] if by_url else f["evidence_url"]
        elif name in ("evidence_title", "evidence_domain", "evidence_source_date"):
            value = (inputs[name.replace("evidence_", "")] or "") if by_url else ""
        elif name == "similar_outcome":
            value = {"ran": outcome["ran"], "reason": outcome["reason"]}
        else:
            value = f[name]
            if value is None and name in _OP_NONE_AS_EMPTY:
                value = ""
        payload[name] = value
    return payload


def _observation_written_from_reply(reply: dict) -> dict:
    """What `_observation_answer` takes as `written`, from the op's reply. A key the op leaves out is None here,
    as the direct path holds it; the vector outcomes are not carried (the reply has the rendered blocks)."""
    written = {key: reply.get(key) for key in _OBSERVATION_WRITTEN_KEYS}
    for key in ("observation_embedding", "evidence_embedding", "prediction_embedding"):
        written[key] = None
    return written


def _observation_raw_failures_from_reply(reply: dict) -> dict:
    """The role -> block map of `_observation_failure_blocks`, from the keys the op's reply carries."""
    return {role: reply.get(f"{role}_embedding_failure") for role in ("observation", "prediction", "evidence")}


def _observation_answer_from_reply(reply: dict, prepared: dict):
    """The answer of a call that ran in the owner, rebuilt on the server from the op's reply and what
    `_observation_prepare` gave: returns the JSON text. Raises whatever the building raises (the caller answers with
    the ids then)."""
    written = _observation_written_from_reply(reply)
    result = _observation_answer(written, prepared)
    if reply.get("person_mentions"):
        result["person_mentions"] = reply["person_mentions"]
    failures = _observation_failure_blocks(
        _observation_raw_failures_from_reply(reply), written["observation_id"], written["prediction_id"],
        written["evidence_id"], bool(written["evidence_created"]))
    return _observation_tail(result, prepared["similar_matches"], failures)


def _observation_answer(written: dict, prepared: dict) -> dict:
    """The reply of a written observation, as a dict (the driver strips and serialises it): the advisories, the
    similar-existing list graded by what was written, the warnings. Runs after the write and before the commit, so
    a refusal of the write comes first, and so the polarity check, when it is switched on, still runs under the write
    lock (#5521). Reads the store nowhere; the hints are written INTO the match dicts of
    `prepared["similar_matches"]`, which the event reads afterwards."""
    f = prepared["fields"]
    node_id, evidence_id = written["observation_id"], written["evidence_id"]
    similar_matches, _similar_outcome = prepared["similar_matches"], prepared["similar_outcome"]
    claim, ev_url = f["claim"], prepared["evidence_url"]
    quote_verified = f["quote_verified"]
    result = {
        "status": "created",
        "observation_id": node_id,
        "evidence_id": evidence_id,
        "type": written["node_type"],
        "confidence": written["confidence"],
        "source_class": f["source_class"],
        "quote_verified": quote_verified,
    }

    if not quote_verified:
        if ev_url.lower().endswith(".pdf"):
            # engram-alpha#2765: a url:-sourced PDF observation never gets
            # a page fetch at creation time, same as any other web
            # source -- but for a PDF the check could NEVER have run
            # even with a fetch (quotes verify against extracted text,
            # not raw bytes). The generic web-source caveat reads
            # identically for "we didn't fetch" and "this format can't
            # verify"; name the PDF case so it doesn't read as an
            # ordinary, softer caveat.
            result["quote_provenance_warning"] = (
                "This source is a PDF: the quote check could not run on it, and "
                "could not have, even with a page fetch — PDF quotes verify only "
                "against extracted text, never raw bytes. Extract first "
                "(pdftotext <f> <f>.txt), snapshot the .txt, and cite that for a "
                "verifiable quote. See #2765."
            )
        else:
            result["quote_provenance_warning"] = (
                "Web-sourced quoted_text is unverified at encoding — no page fetch "
                "occurs at observation creation time. The quote may not appear verbatim "
                "at the cited URL (paraphrase, page-change, paywall). For high-stakes "
                "citations, verify manually. See #1204."
            )

    # Advisory hard-token anchoring (#2602 facet 2) — attaches to every write, all quote types; never refuses, never
    # changes confidence. Measured before the first write; its log line is written after the commit.
    result["anchoring_advisory"] = prepared["anchoring_advisory"]

    # recall_summary over the 140 target (#3537) — say so in the response.
    _overrun = core._recall_summary_overrun_note(prepared["recall_summary_length"])
    if _overrun:
        result["recall_summary_overrun"] = _overrun

    if f["lifetime"] is None:
        result["lifetime_missing"] = _LIFETIME_MISSING_LINE

    if written["prediction_status"] is not None:
        result["prediction_status"] = written["prediction_status"]
        result["prediction_id"] = written["prediction_id"]


    # Attach similarity results with decision guidance.
    #
    # Action hints are graded by THREE dimensions, not just same_evidence: match_type (keyword FTS, no similarity score,
    # vs semantic cosine), the similarity score, and the source_type of the shared evidence. The old binary
    # "same_evidence → DUPLICATE" rule caused alarm fatigue because long conversation/file evidence legitimately
    # produces many distinct claims from one source; DUPLICATE now fires only for a discrete document AND high
    # similarity.

    if similar_matches:
        # The source_type of the current observation's evidence, read by the write
        own_source_type = written["evidence_source_type"] or "document"
        # Hoist config out of the per-candidate loop — for K=15 candidates
        # this avoids 15x core.CONFIG_PATH.read_text() + json.loads() per write.
        _th = core._get_thresholds_config()
        # Pre-compute polarity alerts in a single batched NLI forward pass
        # for ALL eligible candidates (those above min_similarity_for_check).
        # ~33% latency win vs per-candidate single-pair calls per the
        # bake-off v2 measurement (ModernCE-large 16.6ms single → 11.1ms
        # batched on RTX 5090).
        _polarity_alerts = _compute_polarity_alerts(claim, similar_matches)

        for m in similar_matches:
            same_ev = (m.get("evidence_id") == evidence_id)
            m["same_evidence"] = same_ev
            sim = m.get("similarity")  # None for FTS keyword-only matches

            if sim is None:
                # FTS keyword match: coarse signal, no cosine score
                if same_ev:
                    m["severity"] = "keyword_overlap_same_source"
                    m["action_hint"] = (
                        f"KEYWORD_OVERLAP_SAME_SOURCE — keyword match with {m['id']} "
                        f"in the same {own_source_type}. Inspect to decide if duplicate or distinct."
                    )
                else:
                    m["severity"] = "keyword_overlap_other_source"
                    m["action_hint"] = (
                        f"KEYWORD_OVERLAP_OTHER_SOURCE — keyword match with {m['id']} "
                        f"from a different source. Inspect to decide if corroboration."
                    )
                continue

            # Semantic match — graded by similarity AND source_type
            #
            # Discrete artifacts (document, web_page): an author writes
            # once, so high-similarity within the same source is usually a
            # duplicate worth flagging.
            #
            # Long-running sources (conversation, file): many distinct
            # claims legitimately share one source (chat logs, edited code
            # files), so DUPLICATE only fires at very high similarity.
            if same_ev:
                if own_source_type in ("document", "web_page") and sim >= 0.85:
                    m["severity"] = "duplicate"
                    m["action_hint"] = (
                        f"DUPLICATE — high-similarity ({sim:.2f}) claim from the same {own_source_type}. "
                        f"Likely the author repeating themselves. Consider retracting this new observation."
                    )
                elif own_source_type in ("conversation", "file") and sim >= 0.92:
                    m["severity"] = "duplicate"  # POSSIBLE_DUPLICATE hint
                    m["action_hint"] = (
                        f"POSSIBLE_DUPLICATE — very-high similarity ({sim:.2f}) "
                        f"with {m['id']} from the same {own_source_type}. "
                        f"Inspect both before deciding — long-running sources can repeat."
                    )
                else:
                    m["severity"] = "distinct_from_same_source"
                    m["action_hint"] = (
                        f"DISTINCT_FROM_SAME_SOURCE — same {own_source_type} source, similarity {sim:.2f}. "
                        f"Likely a different fact from a long-running source. "
                        f"Create normally if the claim adds new information."
                    )
            else:
                if sim >= float(_th["action_hint_corroborate"]):
                    m["severity"] = "corroborate"
                    m["action_hint"] = (
                        f"CORROBORATE — high-similarity ({sim:.2f}) claim from an independent source. "
                        f"Create a corroboration derivation (inductive_generalization) "
                        f"citing both {m['id']} and {node_id}."
                    )
                elif sim >= float(_th["action_hint_related"]):
                    m["severity"] = "related"
                    m["action_hint"] = (
                        f"RELATED — moderate similarity ({sim:.2f}) from a different source. "
                        f"Inspect to decide whether corroboration is warranted."
                    )
                else:
                    m["severity"] = "weak_match"
                    m["action_hint"] = (
                        f"WEAK_MATCH — low similarity ({sim:.2f}). "
                        f"Probably unrelated. Ignore unless inspection suggests otherwise."
                    )

            # Polarity NLI overlay — applies to BOTH same-source and
            # cross-source semantic matches (per Lei 2026-05-10:
            # "same source still worth marking contradiction"). Prepended
            # to whichever tier hint was set above. Pre-computed in a single
            # batched NLI call above (_compute_polarity_alerts); look up by
            # candidate id here. Candidates filtered out (sim below floor,
            # polarity disabled, model load failure, score below threshold)
            # are simply not in the dict.
            polarity_prefix = _polarity_alerts.get(m["id"])
            if polarity_prefix:
                m["severity"] = "polarity_alert"
                m["action_hint"] = polarity_prefix + m["action_hint"]

        # #4424: render by severity tier; what is not shown is counted.
        _lead, _shown, _not_shown = core._render_similar_block(similar_matches)
        result["similar_existing_lead"] = _lead
        result["similar_existing"] = _shown
        if _not_shown:
            result["similar_not_shown"] = _not_shown
        result["similar_count"] = len(similar_matches)
        result["dedup_guidance"] = (
            "Similarity-graded matches. Action hints account for source type "
            "(document vs conversation/file) and similarity score. "
            "DUPLICATE only fires for high-similarity matches in discrete documents."
        )
    # An empty similar_existing is only "nothing similar" when the search ran in full.
    if _similar_outcome["ran"] != "full":
        result["similar_existing_incomplete"] = {
            "ran": _similar_outcome["ran"], "reason": _similar_outcome["reason"]}

    if prepared["yellow_card_warning"]:
        result["yellow_card_warning"] = prepared["yellow_card_warning"]

    if prepared["author_id_warning"]:
        result["warnings"] = result.get("warnings", []) + [prepared["author_id_warning"]]

    # Stage 1.4 (#2252) — predictive-hint affordance. Advisory only: never blocks node creation, never changes any
    # existing key. Suppressed whenever is_predictive is true (the caller already used the pairing path). See
    # _predictive_hint for trigger definitions.
    _pred_hint = _predictive_hint(
        prepared["is_predictive"], prepared["predicted_event"], prepared["resolution_timeframe"])
    if _pred_hint:
        result["predictive_hint"] = _pred_hint

    # A non-object metadata blob the write replaced (#3413): logged to stderr, and warned in the reply.
    if written["metadata_replaced"]:
        result["warnings"] = result.get("warnings", []) + [
            core.report_metadata_replaced(evidence_id, written["metadata_replaced"], "engram_add_observation")]
    if written["evidence_type_conflict"]:
        result["evidence_type_conflict"] = written["evidence_type_conflict"]
    if written["original_url_conflict"]:
        result["original_url_conflict"] = written["original_url_conflict"]
    return result



def _observation_raw_failures(written: dict) -> dict:
    """The blocks `core._embedding_response_block` makes of the outcomes of a direct write: role -> block or None."""
    _pred_outcome, _ev_outcome = written["prediction_embedding"], written["evidence_embedding"]
    return {
        "observation": core._embedding_response_block(written["observation_embedding"]),
        # The prediction outcome is None on the linked_to_existing path and whenever there is no event;
        # _embedding_response_block requires a real EmbeddingOutcome, so it must not be called with None.
        "prediction": core._embedding_response_block(_pred_outcome) if _pred_outcome is not None else None,
        "evidence": core._embedding_response_block(_ev_outcome) if _ev_outcome is not None else None,
    }


def _observation_failure_blocks(raw: dict, node_id, prediction_id, evidence_id, evidence_created: bool) -> dict:
    """The blocks a reply shows for a row whose vector failed, rendered: reply key -> block, in the reply's order.
    `raw` is role -> the block `core._embedding_response_block` makes, or None (the owner's reply carries the same
    blocks, and the server of an owner call hands them in).

    #345 PR3 B4: R1 (round 2) renamed the key to "embedding_failure", which never collides with _AGENT_STRIP_KEYS'
    literal "embedding" entry (the raw vector payload strip). #3348 round 2 (Kepler's ruling on PR #3352, option B +
    rider): "embedding_failure" is the OBSERVATION node's outcome, always a dict, never a list. The prediction node's
    outcome (when the prediction was CREATED this call and its embed failed) goes in its OWN key,
    "prediction_embedding_failure", same shape. Both dicts carry "node_id", and each "message" names its own node id:
    f"{node_id}: " + <the message _embedding_response_block returned>. #5473: an evidence row created by THIS call
    whose vector failed gets its own key, same shape. Not for a reused row: its vector is not this call's to report.
    """
    out: dict = {}
    for role, key, row_id in (("observation", "embedding_failure", node_id),
                              ("prediction", "prediction_embedding_failure", prediction_id),
                              ("evidence", "evidence_embedding_failure", evidence_id)):
        block = raw.get(role)
        if block and (role != "evidence" or evidence_created):
            block = dict(block)
            block["node_id"] = row_id
            block["message"] = f"{row_id}: " + block["message"]
            out[key] = block
    return out


def _observation_tail(result: dict, similar_matches: list, failures: dict) -> str:
    """What an observation call does last, after the commit and the read-back: the event, the stripping of the answer
    for the agent, and the rendered failure blocks (`_observation_failure_blocks`). Shared by the direct path and by a
    call that ran in the owner (#5473). Returns the JSON text of the answer."""
    # --- engram.tool.engram_call event (DESIGN.md §4.2) ---
    # Emit AFTER commit per the honesty axiom (structural honesty): logging an event
    # that says "this happened" before commit succeeds would risk
    # asserting a falsehood if the commit raises.
    # Decision context: similar-existing hits + dedup hint + result.
    # emit_if_initialized is a silent no-op when the server-side emitter
    # is not yet initialized (Phase 4 will add the init path).
    _similar_count = len(similar_matches)
    _highest_sim = None
    _first_hint = None
    if similar_matches:
        sims = [m.get("similarity") for m in similar_matches if m.get("similarity") is not None]
        if sims:
            _highest_sim = max(sims)
        _first_hint = similar_matches[0].get("action_hint")
    # alpha #2574 WS5: site attestation + outcome recording +
    # protection (docs/internal/2574-telemetry-design.md §1/§4/§5). New,
    # narrowly-scoped try/except around this new code only -- see
    # engram_derive.py's _derive_impl blocked-path site for the full
    # rationale (identical shape: this function's own try/finally has
    # no except, so an uncaught raise here would propagate straight
    # out of this MCP tool call, breaching §8).
    _site = "server.engram_add_observation"
    try:
        _had_emitter = Emitter.get() is not None
        _uid = emit_if_initialized(
            event_type="engram.tool.engram_call",
            level=1,
            data={
                "tool_name": "engram_add_observation",
                "similar_existing_returned_count": _similar_count,
                "highest_similarity": _highest_sim,
                "dedup_action_hint": _first_hint,
                "result_status": result.get("status"),
                "result_node_id": result.get("observation_id"),
                "validation_warnings": (
                    [result["yellow_card_warning"]] if result.get("yellow_card_warning") else []
                ),
            },
            site="server.engram_add_observation",
        )
        write_telemetry_record(
            manifest_id=_site,
            event_type="engram.tool.engram_call",
            fields={
                "outcome": (
                    "delivered" if _uid is not None
                    else "dropped" if _had_emitter
                    else "no_emitter"
                )
            },
        )
    except Exception:
        try:
            write_telemetry_record(
                manifest_id=_site,
                event_type="engram.tool.engram_call",
                fields={"outcome": "init_failed"},
            )
        except Exception:
            pass

    _stripped = core._strip_agent_facing(result)
    _stripped.update(failures)
    return json.dumps(_stripped)


def _add_observation_impl(
    quoted_text: str = "",
    interpretation: str = "",
    claim: str = "",
    quote_type: Optional[str] = None,
    url: str = "",
    title: str = "",
    domain: str = "",
    source_date: str = "",
    evidence_id: str = "",
    is_predictive: bool = False,
    predicted_event: str = "",
    resolution_timeframe: str = "",
    source_class: Optional[str] = None,
    content_hash: str = "",
    git_sha: str = "",
    standpoint_author_id: str = "",
    standpoint_collection_id: str = "",
    standpoint_override_tag: str = "",
    standpoint_lineage: str = "",
    standpoint_architecture: str = "",
    fs_class=None,
    lifetime=None,
    source_repo: str = "",
    repo_path: str = "",
    session_id: str = "",
    recall_summary: str = "",
    recall_keywords: Optional[list] = None,
    evidence_type: str = "",
    original_url: str = "",
    _evidence_created_out: Optional[dict] = None,
) -> str:
    """Internal implementation — see engram_add_observation MCP tool for the
    public payload schema. Kept callable with named kwargs for in-server
    callers (engram_add_observation_batch, engram_retract replacement path).

    The evidence-node metadata passthrough write is guarded (#4166): it only
    lands if the evidence row's metadata is byte-identical to what this call
    read; otherwise the whole call rolls back with refusal
    `changed_concurrently`.

    NOTE on source_class default: the signature default is None (sentinel for
    "caller truly omitted it"), not "external" — this lets the session_id path
    apply its own ergonomic default (user_stated) only when the caller truly
    omitted the field, without stomping an explicit choice. Using None (not
    "") matters: a caller that explicitly passes source_class="" must still
    hit the VALID_SOURCE_CLASSES rejection below, not be silently defaulted —
    only true omission (None) triggers a default. The historical "external"
    default is restored just below when session_id is not the source.
    Callers that always pass source_class explicitly (the batch impl) are
    unaffected either way.

    ``_evidence_created_out`` is a private out-parameter for the batch impl: when
    a dict is passed, ``["created"]`` is set True iff THIS call wrote a new
    evidence row (False when it reused one). It is never part of the response.
    """

    _prepared = _observation_prepare(
        quoted_text=quoted_text,
        interpretation=interpretation,
        claim=claim,
        quote_type=quote_type,
        url=url,
        title=title,
        domain=domain,
        source_date=source_date,
        evidence_id=evidence_id,
        is_predictive=is_predictive,
        predicted_event=predicted_event,
        resolution_timeframe=resolution_timeframe,
        source_class=source_class,
        content_hash=content_hash,
        git_sha=git_sha,
        standpoint_author_id=standpoint_author_id,
        standpoint_collection_id=standpoint_collection_id,
        standpoint_override_tag=standpoint_override_tag,
        standpoint_lineage=standpoint_lineage,
        standpoint_architecture=standpoint_architecture,
        fs_class=fs_class,
        lifetime=lifetime,
        source_repo=source_repo,
        repo_path=repo_path,
        session_id=session_id,
        recall_summary=recall_summary,
        recall_keywords=recall_keywords,
        evidence_type=evidence_type,
        original_url=original_url,
    )
    if isinstance(_prepared, str):
        return _prepared
    prepared = _prepared
    similar_matches = prepared["similar_matches"]

    conn = core._get_db()
    try:
        # ---- First write. A NEW evidence row, the observation, its edge, the history rows and the id counters all
        # go into ONE transaction: a refusal or an exception from here to the commit leaves nothing.
        try:
            written = _observation_write(conn, prepared["fields"], prepared["blocks"])
        except core.ChangedConcurrentlyRefused as refused:
            if isinstance(conn, core.LentConnection):
                raise  # on a lent connection the owner answers the named reason, and rolls back
            _roll_back_own(conn)
            return core.changed_concurrently_json(refused.detail)
        except core.PreparedVectorRefused as refused:
            if isinstance(conn, core.LentConnection):
                raise  # on a lent connection the owner answers the named reason, and rolls back
            _roll_back_own(conn)
            return json.dumps({"error": f"nothing was written: {refused.detail}"})
        except _EvidenceVanished as vanished:
            return json.dumps({"error": f"Evidence node '{vanished.evidence_id}' not found."})
        node_id, evidence_id = written["observation_id"], written["evidence_id"]
        _evidence_created = written["evidence_created"]
        result = _observation_answer(written, prepared)

        conn.commit()

        # After the one commit, and only now (#5473): whether THIS call created the evidence row (the batch reads
        # it), and the anchoring line for the committed observation. A failure to log never fails the write.
        if _evidence_created_out is not None and prepared["evidence_planned"]:
            _evidence_created_out["created"] = _evidence_created
        _anchoring_log_entry = prepared["anchoring_log_entry"]
        if _anchoring_log_entry is not None:
            try:
                _write_anchoring_log(node_id, _anchoring_log_entry)
            except Exception as exc:  # noqa: BLE001 — logging must never fail a write
                logging.warning("anchoring log failed for %s: %s", node_id, exc)

        # Durability dual read-back (alpha#2193; supersedes the single
        # same-connection read of #2074/#1947). Same-conn alone is BLIND to
        # writer-side displacement; fresh-conn alone FALSE-ALARMS on
        # reader-side corruption. Disagreement is reported, not guessed.
        # See core.verify_write_durability. A row this call created is read
        # back first (evidence rows never populate `claim` (#2234), so
        # `source_url` stands in as the always-populated column); evidence that
        # was only reused is not read back.
        if _evidence_created:
            _ev_verdict, _ev_durability = core.verify_write_durability(
                conn, evidence_id, claim_field="source_url")
            if _ev_verdict != core.DURABILITY_DURABLE:
                _ev_failure = core.durability_failure_response(
                    _ev_verdict, _ev_durability, "evidence_id", evidence_id, "#2234")
                _ev_failure["observation_id"] = node_id
                return json.dumps(_ev_failure)
        _verdict, _durability = core.verify_write_durability(conn, node_id)
        if _verdict != core.DURABILITY_DURABLE:
            return json.dumps(core.durability_failure_response(
                _verdict, _durability, "observation_id", node_id, "#2074"))

        # --- Stage 1 auto-suggest: person-mention detection (§4 of person typed schema) ---
        # Scan the new claim text against name + aliases of every current person node.
        # On match, add an action-hint suggesting the caller wire an about-edge.
        #
        # CRITICAL CONSTRAINT: mentions ≠ about; name-match is necessary but not
        # sufficient — the caller confirms whether the claim is actually ABOUT the
        # person. Never auto-wire. This is a suggestion only.
        try:
            person_rows = conn.execute(
                "SELECT id, metadata FROM nodes WHERE type = 'person' AND is_current = 1"
            ).fetchall()
            person_mentions = []
            claim_lower = claim.lower()
            for prow in person_rows:
                pmeta = core._metadata_dict(prow["metadata"])
                pname = pmeta.get("name", "")
                paliases = pmeta.get("aliases", [])
                vocab = [pname] + (paliases if isinstance(paliases, list) else [])
                if any(core.person_term_matches(term, claim_lower)
                       for term in vocab if term):
                    person_mentions.append({
                        "person_id": prow["id"],
                        "person_name": pname,
                        "message": f"mentions {pname} — wire an about-edge?",
                    })
            if person_mentions:
                result["person_mentions"] = person_mentions
        except Exception:
            logging.getLogger(__name__).debug(
                "Stage-1 person-mention suggestion scan failed", exc_info=True
            )
            # Never let suggestion scan block the primary result

        # The blocks of a row whose vector failed, rendered, then the event, the stripping and the blocks' place in
        # the reply: the tail both paths share (#5473).
        _failures = _observation_failure_blocks(
            _observation_raw_failures(written), node_id, written["prediction_id"], evidence_id, _evidence_created)
        return _observation_tail(result, similar_matches, _failures)
    finally:
        conn.close()




#: The most items one batch call may hold when its items are written through the owner (#5473).
OBSERVATION_BATCH_MAX_ITEMS = 50
#: The words of an item written through the owner: the closed words of a write (`server.WRITE_OUTCOMES`) and `url_refused`
#: (the evidence plan refused the url of the call).
_BATCH_WORDS = ("written", "unverified", "refused", "url_refused", "unavailable", "not_served", "unknown")
#: The words after which no later item is sent.
_BATCH_STOP_WORDS = frozenset({"unavailable", "not_served", "unknown"})
#: The row of every item after a stop.
_BATCH_NOT_ATTEMPTED = ("not attempted: an earlier item stopped the batch and nothing was sent for this item; read "
                        "that item's error, then repeat the call for this item and the ones after it")
#: The row of an item that was sent and whose outcome is not known.
_BATCH_UNKNOWN = ("outcome unknown: this item was sent to the owner and nothing says what was done, so it may have "
                  "been written. Nothing after it was attempted. Look for it with engram_query (its claim) before "
                  "repeating it")


def _batch_word(outcome) -> str:
    """The closed word of an item's outcome (a dict with `word` and `reason`, set by the server's write of the item).
    A dict with no word, a word of no known kind, a `refused` whose reason is not one of this op's
    (`OBSERVATION_REFUSED_REASONS`), and a `not_served` whose reason is not one of `OBSERVATION_NOT_SERVED_REASONS`
    are `unknown`: the batch never treats what it cannot place as a refusal."""
    word = outcome.get("word") if isinstance(outcome, dict) else None
    reason = outcome.get("reason") if isinstance(outcome, dict) else None
    if word not in _BATCH_WORDS:
        return "unknown"
    if word == "refused" and reason is not None and reason not in OBSERVATION_REFUSED_REASONS:
        return "unknown"
    if word == "not_served" and reason not in OBSERVATION_NOT_SERVED_REASONS:
        return "unknown"
    return word


def _add_observation_batch_impl(
    observations_json: str = "",
    url: str = "",
    title: str = "",
    domain: str = "",
    source_date: str = "",
    evidence_id: str = "",
    content_hash: str = "",
    git_sha: str = "",
    source_repo: str = "",
    repo_path: str = "",
    *,
    write_item=None,
    max_items=None,
) -> str:
    """Internal implementation — see engram_add_observation_batch MCP tool for
    the public payload schema. Kept callable with named kwargs for in-server
    callers.

    Extract multiple observations from a single source in one call. Use this
    after reading a source holistically — extract ALL substantive claims at
    once rather than calling engram_add_observation repeatedly. All
    observations in the batch cite the same source.

    Source identification: provide EITHER url+title (the evidence node will be
    auto-created or reused) OR evidence_id. If both are provided, evidence_id
    takes precedence.

    Args:
        observations_json: JSON array of observation objects, each with:
            - quoted_text (required): Verbatim quote from the source
            - interpretation (required): Your reasoning about what this means
            - claim (required): Atomic, falsifiable claim
            - quote_type (required): hard_data, official_statement, attributed_analysis, counterfactual_inference, unnamed_source, personal_communication, or editorial
            - is_predictive (optional): boolean, default false
            - predicted_event (optional): if predictive, the event predicted
            - resolution_timeframe (optional): if predictive, ISO date for resolution
            - source_class (optional): 'external' (default), 'introspective', or 'user_stated'
            - standpoint_author_id (optional): Persistent cross-session entity ID for who produced this observation's source claim ("who observes" axis).
            - standpoint_collection_id (optional): Corpus or work identity for this observation's source ("vantage" axis).
            - standpoint_override_tag (optional): Free-form standpoint label when the cluster key is insufficient.
            - standpoint_lineage (optional): Training lineage "provider:family" (e.g. "anthropic:opus") for the source claim's producer. Marks the EVIDENCE SOURCE that produced the claim, not who authored this node — you always author your own nodes; lineage differs only when citing another agent's or a human's evidence.
            - standpoint_architecture (optional): Cognitive architecture of the source's producer. Enum: transformer | vision-spatial | embodied-sensorimotor | graph-neural | human | other. Tracks architectural (not just training) diversity — Class A calibration exposure.
            - recall_summary (optional but always provide when you can): ≤140-char agent-facing recall scent — compress interpretation/claim, don't start from a blank line. Not content preservation (the full claim renders on inspect); for a multi-fact observation, name the load-bearing fact or file separate observations instead. Soft-accepted up to 279 chars (flagged needs_tightening for later cleanup); rejected at 280+ chars for that one item (other items in the batch are unaffected).
            - recall_keywords (optional but always provide when you can): JSON array of 3-6 short content keywords (never rejected regardless of count).
            - lifetime (optional but always provide when you can): LASTING, STATE or LOG, how long the claim is worth showing. Another value rejects that one item.
        url: URL of the source document. The evidence node is auto-created or reused.
        title: Title of the source document (required if url is provided).
        domain: Source domain (auto-extracted from URL if omitted).
        source_date: Publication date in ISO format (e.g. '2026-03-20').
        evidence_id: ID of an existing evidence node. Use this OR url+title, not both.
        content_hash, git_sha, source_repo, repo_path: the version inputs of file-based evidence. They are given ONCE,
            here, for the whole batch: an item has no such field of its own.
        write_item: None (the direct path: each item is `_add_observation_impl`), or a callable that takes the same
            keywords as `_add_observation_impl` and returns `(text, outcome)`: the answer of the item and a dict with
            its `word` (one of `_BATCH_WORDS`) and `reason`, and, for an item that committed, the `evidence_id` and
            `evidence_created` of the owner's reply. The server passes it when `engramd.observation_batch_via_owner`
            is ON (#5473): the items are then written through the engramd owner, one read and one write each, by the
            loop below and no other. An item that is written, not confirmed, refused (for a reason of this op) or
            met a busy owner goes on; one that says the owner cannot be reached or does not serve the op, or whose
            outcome is unknown (`_batch_word`), stops it, and each item after it gets a `not_attempted` row.
        max_items: None (no limit: the direct path), or the most items a call may hold; a longer list is refused
            whole, before any url check, with one top-level `error`.

    With `write_item` the store is opened NOWHERE in this process, so a web url is not looked up before the loop: the
    first item that reaches its read of the owner answers the question, and its prepare step refuses a url the evidence
    plan refuses (`url_refused`). Nothing written so far: the batch then answers today's top-level `error` alone and
    ends. Something written (`written` or `unverified`): that item and the later ones carry their own errors. KNOWN
    DIFFERENCE from the direct path: when every item is refused before its read (or the list is empty), no item
    reaches the check, so the item errors (or the empty batch) come back and not the url's error.

    Example:
        observations_json = '[{"quoted_text": "Gold fell 9.6%", "interpretation": "Worst weekly decline", "claim": "Gold declined 9.6% this week", "quote_type": "hard_data"}]'

    Returns:
        JSON with list of created observation nodes, their confidence scores, and any predictions.
    """
    try:
        observations = json.loads(observations_json)
    except json.JSONDecodeError as e:
        return json.dumps({"error": f"Invalid JSON: {e}"})
    except TypeError:
        return json.dumps({
            "error": f"observations_json must be a JSON string, got "
                     f"{type(observations_json).__name__}"
        })

    if not isinstance(observations, list):
        return json.dumps({"error": "observations_json must be a JSON array."})

    # The size limit of the owner's arm (#5473): after the two checks above, before the url check and before any
    # vector is made. The whole list is refused, so that nothing is written by half of it.
    if max_items is not None and len(observations) > max_items:
        return json.dumps({"error": (
            f"observations_json holds {len(observations)} items and at most {max_items} are taken in one call: "
            f"nothing was written. Split the batch into calls of at most {max_items} items.")})

    # The shared evidence row is NOT written here (#3399). A url batch hands
    # url+title to the single-observation path per item. That path writes the row
    # in the SAME transaction as the item's observation (#5473) and reuses it by
    # source_url, so an item that is refused or fails leaves no row: the first
    # item that commits creates it, the later items reuse it. No per-item
    # rejection, present or future, can orphan it. A caller-supplied evidence_id
    # is cited as-is and never written or deleted here.
    resolved_evidence_id = evidence_id
    evidence_created = False
    _batch_yellow = None
    _use_url = False
    if not resolved_evidence_id and url:
        if not title:
            return json.dumps({"error": "'title' is required when providing 'url'."})
        # BATCH-LEVEL (item-independent, no write, decided once, one top-level
        # error with dev's text): a blank title, and everything
        # _evidence_url_error checks -- file:// capture, unrecognized scheme,
        # localhost / no-TLD host, NXDOMAIN. They depend on url/title alone, so
        # N items would only repeat them (and repeat the DNS lookup).
        # PER-ITEM (decided by the single path for each item, before ITS
        # evidence write): required fields, quote vs the file, version
        # (content_hash / git_sha), recall_summary, standpoint_*, fs_class, ...
        _fields_err = _evidence_fields_error(url, title)
        if _fields_err:
            return json.dumps({"error": f"Failed to create evidence node: {_fields_err}"})
        # The evidence write reuses an existing row for the url BEFORE it
        # validates the url, so a non-file url whose row exists is not
        # re-validated here either (same as dev). file:// is always checked: the
        # single path's preflight does the same, row or no row.
        if write_item is None:
            _row_exists = (not url.startswith("file://")) and _evidence_row_id_for_url(url)
            _check_url_now = not _row_exists
        else:
            # The owner's arm (#5473): this process opens the store nowhere, so a web url is not looked up here. The
            # first item that reaches its read of the owner answers whether the url has a row, and its prepare step
            # checks the url of one that has none (`url_refused` below). A file url has no row to ask for: it is
            # checked now, as the direct path does.
            _check_url_now = url.startswith("file://")
        if _check_url_now:
            _cap_error = _evidence_capture_error(url, source_repo=source_repo, repo_path=repo_path)
            if _cap_error:
                return json.dumps({"error": _cap_error})
        _use_url = True
        resolved_evidence_id = None
    elif not resolved_evidence_id:
        return json.dumps({"error": "Provide either 'url' (+ 'title') or 'evidence_id'."})

    results = []
    lifetime_missing_at = []
    created_count = 0
    committed_any = False  # an item so far ended `written` or `unverified` (the owner's arm)
    stopped = False  # an item ended in a word that stops the batch (the owner's arm)
    for i, obs in enumerate(observations):
        if stopped:
            results.append({"index": i, "status": "not_attempted", "error": _BATCH_NOT_ATTEMPTED})
            continue

        if not isinstance(obs, dict):
            results.append({"index": i, "error": "Each observation must be a JSON object."})
            continue

        required = ["quoted_text", "interpretation", "claim", "quote_type"]
        missing = [f for f in required if not obs.get(f)]
        if missing:
            results.append({"index": i, "error": f"Missing required fields: {', '.join(missing)}"})
            continue

        _ev_out = {}
        _item = dict(
            evidence_id=resolved_evidence_id or "",
            **({"url": url, "title": title, "domain": domain,
                "source_date": source_date, "_evidence_created_out": _ev_out}
               if _use_url else {}),
            quoted_text=obs["quoted_text"],
            interpretation=obs["interpretation"],
            claim=obs["claim"],
            quote_type=obs["quote_type"],
            is_predictive=obs.get("is_predictive", False),
            predicted_event=obs.get("predicted_event", ""),
            resolution_timeframe=obs.get("resolution_timeframe", ""),
            source_class=obs.get("source_class", "external"),
            content_hash=content_hash,
            git_sha=git_sha,
            standpoint_author_id=obs.get("standpoint_author_id", ""),
            standpoint_collection_id=obs.get("standpoint_collection_id", ""),
            standpoint_override_tag=obs.get("standpoint_override_tag", ""),
            standpoint_lineage=obs.get("standpoint_lineage", ""),
            standpoint_architecture=obs.get("standpoint_architecture", ""),
            fs_class=obs.get("fs_class"),
            lifetime=obs.get("lifetime"),
            source_repo=source_repo,
            repo_path=repo_path,
            recall_summary=obs.get("recall_summary", ""),
            recall_keywords=obs.get("recall_keywords"),
        )
        word = None  # the closed word of the item's outcome: the owner's arm only
        outcome = None
        if write_item is None:
            r = json.loads(_add_observation_impl(**_item))
        else:
            try:
                _text, outcome = write_item(**_item)
                r = json.loads(_text)
                if not isinstance(r, dict):
                    raise ValueError("the answer of an item is not an object")
            except Exception:  # noqa: BLE001 -- what was sent is not known: the item is `unknown`
                r, outcome = None, {}
            word = _batch_word(outcome)
            if word == "url_refused" and not committed_any:
                # The url is refused and nothing has been written in this call: today's top-level error, alone. The
                # loop ends here, so the host is looked up once.
                return json.dumps({"error": r["error"]})
            if word in ("written", "unverified"):
                committed_any = True
            if word == "written":
                created_count += 1
            if word in _BATCH_STOP_WORDS:
                stopped = True
            if word == "unknown":
                # Said in one fixed text: the answer of the item may say that nothing was written, and that is not known.
                reason = r.get("reason") if isinstance(r, dict) else None
                results.append({"index": i, "status": "unknown", "error": _BATCH_UNKNOWN,
                                **({"reason": reason} if isinstance(reason, str) else {})})
                continue
        r["index"] = i
        # The batch asks once, at batch level (#5357).
        if r.pop("lifetime_missing", None):
            lifetime_missing_at.append(i)
        if _use_url:
            if write_item is None:
                _committed = r.get("status") == "created"
                _row_id, _row_new = r.get("evidence_id"), _ev_out.get("created")
                if _committed:
                    created_count += 1
            else:
                # From the owner's own reply, never from `_ev_out`: an item that committed without being confirmed
                # still names the row it cited.
                _row_id, _row_new = outcome.get("evidence_id"), outcome.get("evidence_created")
                _committed = word in ("written", "unverified") and isinstance(_row_id, str)
            if _committed:
                # Every committed item cites the same url-keyed row: the first one
                # wrote it (or reused a pre-existing one), the rest reuse it.
                if resolved_evidence_id and _row_id != resolved_evidence_id:
                    raise RuntimeError(
                        f"batch items disagree on the shared evidence row: "
                        f"{resolved_evidence_id!r} vs {_row_id!r} (#3399)")
                resolved_evidence_id = _row_id
                if _row_new:
                    evidence_created = True
        elif write_item is None and r.get("status") == "created":
            created_count += 1
        # The batch reports the evidence warning once, at batch level; the
        # per-item shape stays what the evidence_id path always returned.
        _item_yellow = r.pop("yellow_card_warning", None) if _use_url else None
        if _item_yellow and not _batch_yellow:
            _batch_yellow = _item_yellow
        results.append(r)

    batch_result = {
        "status": "batch_complete",
        "evidence_id": resolved_evidence_id,
        "evidence_created": evidence_created,
        "total": len(observations),
        "created": created_count,
        "results": results,
    }
    if _batch_yellow:
        batch_result["yellow_card_warning"] = _batch_yellow
    if lifetime_missing_at:
        batch_result["lifetime_missing"] = _lifetime_batch_line(lifetime_missing_at)

    # --- engram.tool.engram_call event (DESIGN.md §4.2) ---
    # Batch-level summary event — one event for the entire batch MCP call.
    # Per-observation events are already emitted by _add_observation_impl above.
    # alpha #2574 WS5: this site sits with NO surrounding try at all (§0.1) --
    # a NEW try wraps it (§10: "a new try wrapping each of the two
    # no-try-at-all consumer sites"), same protective purpose and shape as
    # the try/finally sites above.
    _site = "server.engram_add_observation_batch"
    try:
        _had_emitter = Emitter.get() is not None
        _uid = emit_if_initialized(
            event_type="engram.tool.engram_call",
            level=1,
            data={
                "tool_name": "engram_add_observation_batch",
                "result_status": "batch_complete",
                "result_node_id": None,
                "batch_total": len(observations),
                "batch_created": created_count,
                "batch_error_count": len(observations) - created_count,
                "validation_warnings": (
                    [batch_result["yellow_card_warning"]]
                    if batch_result.get("yellow_card_warning")
                    else []
                ),
            },
            site="server.engram_add_observation_batch",
        )
        write_telemetry_record(
            manifest_id=_site,
            event_type="engram.tool.engram_call",
            fields={
                "outcome": (
                    "delivered" if _uid is not None
                    else "dropped" if _had_emitter
                    else "no_emitter"
                )
            },
        )
    except Exception:
        try:
            write_telemetry_record(
                manifest_id=_site,
                event_type="engram.tool.engram_call",
                fields={"outcome": "init_failed"},
            )
        except Exception:
            pass

    return json.dumps(core._strip_agent_facing(batch_result))


# ---------------------------------------------------------------------------
# engram_requote (#4135, part of #4050)
# ---------------------------------------------------------------------------

_REQUOTE_OBSERVATION_TYPES = ("observation_factual", "observation_predictive")


def _requote_refusal(code: str, message: str) -> str:
    return json.dumps({"error": message, "refusal": code})


def _requote_parse_time(value) -> "Optional[_datetime]":
    """An ISO-8601 stamp as an AWARE datetime, or None when it is missing,
    unparseable, or carries no UTC offset (a naive stamp is never guessed)."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = _datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _requote_archive_named(file_path: str) -> bool:
    """True when the file lives under the evidence-archive root and its name
    stem is a 64-char sha256 hex string, i.e. the archive CLAIMS to be named
    by its hash. `_content_addressed_archive_hash` returns "" both for such a
    file whose bytes no longer match its name and for a file that is not an
    archive file at all; this tells the two apart."""
    try:
        archive_root = os.path.realpath(EVIDENCE_ARCHIVE_ROOT)
        real = os.path.realpath(file_path)
        if os.path.commonpath([archive_root, real]) != archive_root:
            return False
    except (OSError, ValueError):
        return False
    stem = os.path.basename(real).split(".", 1)[0]
    return len(stem) == 64 and all(c in "0123456789abcdef" for c in stem)


def _requote_row_has_quote(raw_line: str, quote: str, file_path: str) -> bool:
    """Whether one transcript row holds the quote, by the verbatim check's
    tolerance (escaped raw match, then normalized match on decoded text)."""
    if _escape_for_source(quote, file_path) in raw_line:
        return True
    if json.dumps(quote, ensure_ascii=True)[1:-1] in raw_line:
        return True
    want = _normalize_for_equivalence(_decode_from_source(quote, file_path))
    if not want:
        return False
    try:
        texts = _message_texts(json.loads(raw_line))
    except (json.JSONDecodeError, ValueError):
        return False
    return any(want in _normalize_for_equivalence(t) for t in texts)


def _requote_bounded_transcript(file_path: str, created_at: str, old_quote: str):
    """The transcript rows the observation could have seen (rule c1).

    Returns (kept_raw_bytes, info, None) or (None, None, (code, message)).
    Timestamp bound when both sides are usable (the observation's created_at
    parses to an aware datetime AND at least one row carries a parseable aware
    timestamp): a row is kept when its `timestamp` is at or before created_at,
    and a row with no usable timestamp is kept while it sits before the first
    row stamped LATER than created_at. From that row on, every row is dropped,
    stamped or not (an unstamped row after it may have been written later).
    Otherwise a row-order bound: rows up to and including the first
    row that holds the observation's own (old) quote.
    """
    with open(file_path, "rb") as fh:
        raw_lines = fh.read().splitlines(keepends=True)
    decoded = [ln.decode("utf-8", errors="replace") for ln in raw_lines]
    bound = _requote_parse_time(created_at)
    stamps = []
    for text in decoded:
        stamp = None
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                stamp = _requote_parse_time(obj.get("timestamp"))
        except (json.JSONDecodeError, ValueError):
            pass
        stamps.append(stamp)
    if bound is not None and any(s is not None for s in stamps):
        kept = []
        for ln, s in zip(raw_lines, stamps):
            if s is not None and s > bound:
                break  # the cut: this row and every row after it, stamped or not
            kept.append(ln)
        info = {"version_check": "transcript_bounded", "bound": created_at,
                "bound_kind": "timestamp"}
        return b"".join(kept), info, None
    for idx, text in enumerate(decoded):
        if _requote_row_has_quote(text, old_quote, file_path):
            info = {"version_check": "transcript_bounded",
                    "bound": f"row {idx + 1}", "bound_kind": "row_order"}
            return b"".join(raw_lines[: idx + 1]), info, None
    return None, None, (
        "evidence_changed",
        f"The transcript '{file_path}' has no usable timestamps to bound the "
        "check, and the observation's current quote is no longer found in it, "
        "so no row-order bound can be set. Nothing was changed.",
    )


_REQUOTE_OWN_REPO_NOTE = (
    " engram_requote reads the revision from the evidence file's own git repo, so "
    "a node cited with source_repo/repo_path (a file outside the repo that holds "
    "the git_sha) cannot be requoted.")


def _requote_archive_tampered(file_path: str) -> Optional[str]:
    """The refusal JSON when `file_path` is an evidence-archive file named by
    its sha256 whose bytes no longer hash to that name; else None."""
    if _requote_archive_named(file_path) and not _content_addressed_archive_hash(file_path):
        return _requote_refusal(
            "evidence_changed",
            f"'{file_path}' is an evidence-archive file named by its hash, but "
            "its bytes no longer hash to that name.")
    return None


def _requote_git_revision_bytes(file_path: str, git_sha: str):
    """`git show <git_sha>:<path>` for the repo that holds the file. Returns
    (bytes, None) or (None, error_text)."""
    real = os.path.realpath(file_path)
    try:
        top = subprocess.run(
            [core.GIT_EXE, "rev-parse", "--show-toplevel"], cwd=os.path.dirname(real),
            capture_output=True, text=True, timeout=core.GIT_TIMEOUT)
        if top.returncode != 0:
            return None, (f"git revision {git_sha} of '{file_path}' cannot be read: "
                          "the file is not inside a git repository." + _REQUOTE_OWN_REPO_NOTE)
        root = os.path.realpath(top.stdout.strip())
        rel = os.path.relpath(real, root)
        shown = subprocess.run(
            [core.GIT_EXE, "show", f"{git_sha}:{rel}"], cwd=root,
            capture_output=True, timeout=core.GIT_TIMEOUT)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        return None, (f"git revision {git_sha} of '{file_path}' cannot be read: "
                      f"{type(exc).__name__}.")
    if shown.returncode != 0:
        detail = (shown.stderr or b"").decode("utf-8", errors="replace").strip()[:200]
        return None, (f"git revision {git_sha} of '{rel}' (file '{file_path}') cannot "
                      f"be read: {detail or 'git show failed'}." + _REQUOTE_OWN_REPO_NOTE)
    return shown.stdout, None


def _requote_impl(
    node_id: str = "",
    new_quoted_text: str = "",
    reason: str = "",
    by_session: Optional[str] = None,
) -> str:
    """engram_requote: replace an observation's quoted_text in place, checked
    against the SAME evidence the observation cites (#4135, part of #4050).

    Every refusal is {"error": text, "refusal": code} and changes nothing.
    Order: fields, node is a current observation, identical quote, evidence
    retrievable, version rule, verbatim, floor, move, similarity, write.
    The write is guarded on the node still holding the quote and metadata read
    at the start; if not, refusal `changed_concurrently`.
    A node cited with source_repo/repo_path cannot be requoted: the git
    revision is read from the evidence file's own repo.
    """
    for fname, fval in (("node_id", node_id), ("new_quoted_text", new_quoted_text),
                        ("reason", reason)):
        if not isinstance(fval, str) or not fval.strip():
            return json.dumps({"error": f"{fname} is required and must be a non-blank string."})

    conn = core._get_db()
    tmpdir = None
    try:
        row = conn.execute(
            "SELECT id, type, claim, quoted_text, interpretation, quote_type, confidence, "
            "metadata, evidence_id, is_current, status, created_at FROM nodes WHERE id = ?",
            (node_id,)).fetchone()
        if row is None or row["type"] not in _REQUOTE_OBSERVATION_TYPES:
            what = "does not exist" if row is None else f"is a {row['type']}"
            return _requote_refusal(
                "not_observation",
                f"'{node_id}' {what}, not an observation. engram_requote only fixes "
                "the quote of an observation.")
        if not row["is_current"] or row["status"] == "retracted":
            state = "retracted" if row["status"] == "retracted" else "superseded"
            return _requote_refusal(
                "not_current",
                f"'{node_id}' is {state}; only a current observation can be requoted.")
        old_quote = row["quoted_text"] or ""
        if new_quoted_text == old_quote:
            return _requote_refusal(
                "identical_quote",
                f"The new quote is identical to the stored quote of '{node_id}'.")

        ev = conn.execute(
            "SELECT id, source_url FROM nodes WHERE id = ? AND type = 'evidence'",
            (row["evidence_id"],)).fetchone()
        ev_label = row["evidence_id"] or "(none)"
        ev_url = (ev["source_url"] or "") if ev else ""
        if ev is None or not ev_url.startswith("file://"):
            return _requote_refusal(
                "evidence_unretrievable",
                f"Evidence '{ev_label}' has source URL '{ev_url}', which cannot be "
                "re-read: only file:// evidence is retrievable (web pages are never "
                "fetched). The quote cannot be checked against the same evidence.")
        file_path = ev_url[7:]
        if not os.path.isabs(file_path) or not os.path.isfile(file_path):
            return _requote_refusal(
                "evidence_unretrievable",
                f"Evidence '{ev_label}': the file '{file_path}' is missing or not a "
                "regular file, so the quote cannot be checked against it.")

        meta, meta_warning = core._metadata_dict_for_write(
            row["metadata"], node_id, "engram_requote")
        git_sha = meta.get("git_sha") or ""
        content_hash = meta.get("content_hash") or ""
        check_path = file_path
        version_info: dict
        if git_sha:
            data, err = _requote_git_revision_bytes(file_path, git_sha)
            if err:
                return _requote_refusal("evidence_unretrievable", err)
            tmpdir = tempfile.mkdtemp(prefix="engram_requote_")
            check_path = os.path.join(tmpdir, os.path.basename(file_path))
            with open(check_path, "wb") as fh:
                fh.write(data)
            version_info = {"git_sha": git_sha}
        elif content_hash:
            with open(file_path, "rb") as fh:
                today = hashlib.sha256(fh.read()).hexdigest()
            if today != content_hash:
                return _requote_refusal(
                    "evidence_changed",
                    f"'{file_path}' no longer matches the content the observation "
                    f"cited (recorded content_hash {content_hash}, now {today}).")
            version_info = {"content_hash": content_hash}
        elif file_path.endswith(".jsonl"):
            tampered = _requote_archive_tampered(file_path)
            if tampered:
                return tampered
            kept, version_info, bad = _requote_bounded_transcript(
                file_path, row["created_at"], old_quote)
            if bad:
                return _requote_refusal(*bad)
            tmpdir = tempfile.mkdtemp(prefix="engram_requote_")
            check_path = os.path.join(tmpdir, os.path.basename(file_path))
            with open(check_path, "wb") as fh:
                fh.write(kept)
        elif _requote_archive_named(file_path):
            tampered = _requote_archive_tampered(file_path)
            if tampered:
                return tampered
            version_info = {"version_check": "hash_name"}
        else:
            version_info = {"version_check": "none"}

        check_url = f"file://{check_path}"
        verbatim_error = _verify_quote_in_source(check_url, new_quoted_text)
        if verbatim_error:
            return _requote_refusal("not_in_source", verbatim_error)
        short_error = _short_quote_error(check_url, new_quoted_text)
        if short_error:
            return _requote_refusal("quote_too_short", short_error)

        # EXPAND when the old quote, decoded and normalized the way the
        # verbatim gate does, sits inside the new quote; else SWITCH.
        new_norm = _normalize_for_equivalence(new_quoted_text)
        old_forms = {
            _normalize_for_equivalence(_decode_from_source(old_quote, file_path)),
            _normalize_for_equivalence(old_quote),
        }
        move = "EXPAND" if any(f and f in new_norm for f in old_forms) else "SWITCH"

        claim = row["claim"] or ""
        sim_old, why_old = _quote_claim_similarity(old_quote, claim)
        sim_new, why_new = _quote_claim_similarity(new_quoted_text, claim)
        if sim_old is None or sim_new is None:
            return _requote_refusal(
                "similarity_unavailable",
                "Quote-claim similarity is unavailable "
                f"({why_old or why_new or 'no reason given'}), so the tool cannot show "
                "the new quote carries the claim at least as well. Nothing was changed.")
        if sim_new < sim_old:
            return _requote_refusal(
                "similarity_decreased",
                f"{move} lowers quote-claim similarity from {sim_old:.4f} to "
                f"{sim_new:.4f}; a requote may not make the quote carry the claim "
                "less well. Nothing was changed.")

        history = meta.get("quote_history")
        if history is None:
            history = []
        if not isinstance(history, list):
            return json.dumps({"error": f"'{node_id}' metadata.quote_history is not a list; "
                                        "nothing was changed."})
        history.append({
            "old_quote": old_quote,
            "new_quote": new_quoted_text,
            "move": move,
            "reason": reason,
            "at": core._now(),
            "by_session": by_session,
            "similarity_before": sim_old,
            "similarity_after": sim_new,
        })
        meta["quote_history"] = history
        try:
            # Guarded write: only if the node is still exactly what this call
            # read at the top (the similarity step above can be slow).
            cur = conn.execute(
                "UPDATE nodes SET quoted_text = ?, metadata = ? "
                "WHERE id = ? AND is_current = 1 AND COALESCE(status, '') != 'retracted' "
                "AND quoted_text IS ? AND metadata IS ?",
                (new_quoted_text, json.dumps(meta), node_id,
                 row["quoted_text"], row["metadata"]))
            if cur.rowcount != 1:
                return core.changed_concurrently_refusal(
                    conn, "", node_id,
                    message=f"'{node_id}' changed while this call was running (another "
                            "requote, a retract or a supersede got there first). Nothing was "
                            "changed. Re-read the node and retry.")
            core._log_edit(conn, "requoted", node_id, row["type"], {
                "move": move, "reason": reason, "old_quote": old_quote,
                "new_quote": new_quoted_text, "similarity_before": sim_old,
                "similarity_after": sim_new, **version_info,
            })
            conn.commit()
        except Exception as exc:  # noqa: BLE001 — all-or-nothing write
            conn.rollback()
            return json.dumps({"error": f"Requote failed; nothing was changed: "
                                        f"{type(exc).__name__}: {exc}"})

        result = {"status": "requoted", "node_id": node_id, "move": move, **version_info,
                  "similarity_before": sim_old, "similarity_after": sim_new}
        if meta_warning:
            result["warnings"] = [meta_warning]
        result["anchoring_advisory"] = _build_anchoring_advisory(
            node_id, claim, new_quoted_text, row["interpretation"] or "",
            row["quote_type"], str(meta.get("source_class", "")), row["confidence"])
        return json.dumps(result)
    finally:
        conn.close()
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
