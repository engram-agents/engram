"""The BODIES of the MCP tools the engramd owner can run, moved byte for byte out of `server.py`: four pure-read tools
(#5297, unit S-3a of #2652) and three that embed text (#5438, unit S-3b).

The four: engram_stats, engram_list_focused, engram_focus_sets, engram_list. The three: engram_surface, engram_query
and engram_query_pattern. The owner has no embedding model: for the three, the caller computes the vectors and LENDS
them (`engram_core.lend_vectors`). The server routes `engram_surface` and `engram_query_pattern` there (flag
`engramd.embedding_reads_via_owner`); `engram_query` has an owner method the server does not route (it writes on every
hit). A query_pattern call cannot know its texts in advance: `pattern_texts` names them for the owner.
NOT here (they stay on the server):
engram_sign (its body reads the CALLING process's environment and plugin root), engram_cascade_frontier
(it already asks the owner), engram_scan_emergence and engram_embedding_cluster (each computes pairwise cosine similarity,
which the owner's statement deadline cannot stop, holding the single tool-read lock for its whole run; scan_emergence is
tracked in issue 5323, embedding_cluster now uses the one-pass similarity matrix and has not joined yet) and engram_diagnose
(it is not a pure read of the store: its call tree starts a `git ls-files` subprocess when the data home is a git
repository, and it reads inputs of the calling process, namely its HOME and its ENGRAM_HOME environment variable; ruled
on 2026-12-26 on issue 5297 that it stays on the server. The speed reason for moving it ended with the join of issue
5325; a split of its body, with the database part in the owner, is its own design if the end state needs it).

Why a module of its own (design seat ruling B, three conditions):

  1. The bodies are moved, not rewritten: every function below carries the statements of the body it had in
     `server.py`, character for character (tests/test_s3a_tool_reads_5297.py pins their sha256 against dev's), and the
     module supplies the names they use under the aliases they had there: `_query_mod`
     (engram_query), `_stats_mod`, `_focus_mod`, `_parse_payload`, the
     constants `_LIST_FIELDS`, `_SURFACE_FIELDS`, `_QUERY_FIELDS`, and the forwarders `_list_impl`,
     `_surface_impl`, `_query_impl`, `_query_pattern_impl`, `_walguard_degraded_banner`. `server.py` imports
     `_parse_payload` and the constants back from here.
  2. The decorated wrappers stay in `server.py` with the SAME name, signature and docstring (the tool schema the agent
     sees is built from them). The wrapper runs the body here in this process (the tool's flag,
     `engramd.tool_reads_via_owner` or `engramd.embedding_reads_via_owner`, OFF, the default) or asks the engramd
     owner to run it (flag ON).
  3. The connection seam is `engram_core._get_db`: a caller that LENDS a connection (`engram_core.lend_connection`)
     makes every `_get_db()` in a body return it. In the owner that is a `LentConnection.for_read` over one of two dedicated
     `query_only` connections (the lanes `light` and `heavy`), so the same body that opens the store directly in `server` reads on the owner's connection
     there. No body opens a connection of its own to `knowledge.db`.

This module must import NEITHER `server` NOR `fastmcp`: the owner imports it (lazily, `engramd_owner._engram_tool_reads`)
and must stay free of the MCP stack (a cell asserts it in a fresh interpreter). `tool_timing` stays SERVER-side: the
owner runs the bare body and the wrapper in `server` records the timing around the whole call, owner hop included.
"""
import json
import re

import engram_core as _core
import engram_epistemic as _epistemic_mod
import engram_focus as _focus_mod
import engram_observation as _observation_mod
import engram_query as _query_mod
import engram_stats as _stats_mod

# tool -> does it take a `payload_json` string argument (the wire params of the owner method are
# {"payload_json": <that string>} for True, {} for False). `engramd_owner.TOOL_READ_METHODS` is the owner's own copy
# (the owner cannot import this module at start-up); a cell pins the two equal.
TOOL_READS = {
    "engram_stats": True,
    "engram_list_focused": False,
    "engram_focus_sets": False,
    "engram_list": True,
    "engram_surface": True,
    "engram_query": True,
    "engram_query_pattern": True,
}


def run_body(tool, *args):
    """Run the body of one of the four pure-read tools by name: `server.py`'s wrapper (flag OFF) and the owner's tool-read
    methods (flag ON) both come through here, so the two arms call the very same function. KeyError for any other name.

    STATIC calls, one per tool (no `getattr`, no table of functions): the telemetry gate of tests/test_tiers_manifest.py
    refuses an undeclared dynamic dispatch. Each call looks the body up in this module's globals at CALL time, so a cell
    that replaces a body on the module (to inject a write, a raise, a wrong type) is what both callers run."""
    if tool == "engram_stats":
        return engram_stats(*args)
    if tool == "engram_list_focused":
        return engram_list_focused(*args)
    if tool == "engram_focus_sets":
        return engram_focus_sets(*args)
    if tool == "engram_list":
        return engram_list(*args)
    raise KeyError(tool)


def run_embedding_body(tool, payload_json):
    """The owner's dispatch for the bodies that embed text (#5438). Not part of `run_body`, and `server.py`
    calls these bodies directly: the telemetry gate follows static calls, and a server wrapper that reached a
    dispatcher holding `engram_query` would count as reaching that tool's telemetry site."""
    if tool == "engram_surface":
        return engram_surface(payload_json)
    if tool == "engram_query":
        return engram_query(payload_json)
    if tool == "engram_query_pattern":
        return engram_query_pattern(payload_json)
    raise KeyError(tool)


# The owner's own reads for the observation write (piece 3a) and the lesson write (step 6) of #5473: not tools, so not
# keys of TOOL_READS. The owner runs them through the same lane, lock, deadline and size rules as the tool reads
# (`engramd_owner.INTERNAL_READ_METHODS`).
ADD_OBSERVATION_READ = "engram_add_observation_read"
ADD_LESSON_READ = "engram_add_lesson_read"


def run_internal_body(tool, args, window, max_bytes):
    """The owner's dispatch for its own reads. `args` are the read's own, in its order; `window` is the owner's context
    manager for the search's own deadline; `max_bytes` the reply size limit the owner enforces on every read. KeyError
    for any other name."""
    if tool == ADD_OBSERVATION_READ:
        return add_observation_read(*args, window, max_bytes)
    if tool == ADD_LESSON_READ:
        return add_lesson_read(*args, window, max_bytes)
    raise KeyError(tool)


def pattern_texts(conn, payload_json):
    """The texts the `engram_query_pattern` body would embed for this payload, on `conn`. For a payload whose body
    has just asked for a text that was not lent, so it parsed and named a known pattern."""
    params, _ = _parse_payload(payload_json)
    return _query_mod._pattern_texts(conn, **params)


def _routing_params(payload_json):
    """The params of `payload_json` for the owner's three questions below, or None: the body refuses it, or parsing
    it raises. They are asked outside the body's error guard, so nothing may leave here; the body then meets the same
    payload and answers for it."""
    try:
        params, err = _parse_payload(payload_json)
    except Exception:  # noqa: BLE001 -- e.g. ValueError (a very long integer), RecursionError (deep nesting)
        return None
    return None if err else params


def surface_asks_semantic(payload_json):
    """For the owner (#5297): True iff the `engram_surface` body would run this payload and search by embedding.
    False for a payload the body refuses, and for `"semantic": false` (exactly JSON false): neither needs the
    vector index."""
    params = _routing_params(payload_json)
    if params is None or set(params) - _SURFACE_FIELDS or "query" not in params:
        return False
    return params.get("semantic", True) is not False


def query_asks_semantic(payload_json):
    """`surface_asks_semantic` for `engram_query`, which has no `semantic` field: every call it runs searches."""
    params = _routing_params(payload_json)
    return not (params is None or set(params) - _QUERY_FIELDS or "query" not in params)


def pattern_needs_index(payload_json):
    """For the owner (#5297): True iff the `engram_query_pattern` body would run this payload and its pattern
    searches by embedding. A payload the body refuses, or fails on, is False, so it gets the body's own answer."""
    params = _routing_params(payload_json)
    if params is None or set(params) - _QUERY_PATTERN_FIELDS:
        return False
    name, preset = params.get("pattern_name"), params.get("preset", "balanced")
    if not isinstance(name, str) or name not in _query_mod.EMBEDDING_PATTERNS:
        return False
    if not isinstance(preset, str) or preset not in _query_mod.PATTERN_QUERY_PRESETS:
        return False
    try:
        _query_mod._pattern_params(preset, **{
            k: v for k, v in params.items() if k.endswith("_override")})
    except TypeError:
        return False  # an override the body cannot compare
    return True


def hold_pattern_telemetry(into):
    """`engram_query.hold_pattern_telemetry`, for the owner."""
    return _query_mod.hold_pattern_telemetry(into)


# The compat forwarders `server.py` has under the same names (so the moved bodies read the same here).
def _list_impl(*args, **kwargs):
    return _query_mod._list_impl(*args, **kwargs)


def _surface_impl(*args, **kwargs):
    return _query_mod._surface_impl(*args, **kwargs)


def _query_impl(*args, **kwargs):
    return _query_mod._query_impl(*args, **kwargs)


def _query_pattern_impl(*args, **kwargs):
    return _query_mod._query_pattern_impl(*args, **kwargs)


def _walguard_degraded_banner():
    return _core._walguard_degraded_banner()


def _parse_payload(payload_json):
    """Parse a tool's payload_json string into a dict.

    Returns (params, None) on success, or (None, <error-envelope-json-str>) on
    failure. Catches TypeError (non-str payload) alongside JSONDecodeError so a
    non-string payload returns the standard error envelope instead of an uncaught
    exception (issue #1683). Error strings are byte-identical to the prior inline
    blocks — this is behavior-preserving except that TypeError is now caught.

    alpha#1944 — takes "override_lesson" out before returning, if present
    (`_take_override_lesson`, which refuses a value of another shape). It is a
    reserved field: engram-lesson-tripwire-hook.py's PreToolUse deny gate reads
    it directly off the RAW tool_input (before the server ever sees the call)
    to let a single overridden call through a "blocking" lesson. By the time
    _parse_payload runs, the hook has already made its allow/deny decision —
    the field has done its job and would otherwise fail every tool's own
    unknown-field check (each tool's allowlist has no reason to know this
    name). Stripped here, centrally, rather than added to every tool's
    allowlist: one choke point instead of a per-tool list nobody keeps
    current. No-op for the vast majority of calls, which never carry it.
    """
    try:
        params = json.loads(payload_json)
    except (json.JSONDecodeError, TypeError) as e:
        return None, json.dumps({"error": f"Invalid JSON in payload_json: {e}"})
    if not isinstance(params, dict):
        return None, json.dumps({"error": "payload_json must be a JSON object"})
    err = _take_override_lesson(params)
    if err:
        return None, err
    return params, None


def _take_override_lesson(params):
    """Remove "override_lesson" from the parsed payload `params`. The value is a string or a list of strings.

    Returns None, or the error envelope for any other value. The envelope names the field and holds no value.
    """
    if "override_lesson" not in params:
        return None
    value = params.pop("override_lesson")
    if isinstance(value, str) or (isinstance(value, list) and all(isinstance(v, str) for v in value)):
        return None
    return json.dumps({"error": "override_lesson must be a string or a list of strings"})


_LIST_FIELDS = frozenset({
    "node_type", "status", "sort_by", "sort_order", "limit", "filters_json",
    "fields_json", "unlimited", "include_superseded",
})

_SURFACE_FIELDS = frozenset({
    "query", "top_k", "semantic", "embed_query", "include_query_embedding",
})

_QUERY_FIELDS = frozenset({
    "query", "types", "min_confidence", "include_superseded",
    "top_k", "return_debug", "summary_top_k", "refresh_recall",
})

_QUERY_PATTERN_FIELDS = frozenset({
    "pattern_name", "preset", "cosine_threshold_override",
    "top_k_override", "min_confidence_override", "summary_top_k",
})


def _author_block(conn, author_id):
    """The author check the observation write makes, as three facts. None for no author. `current` is asked only for
    a `pn_<digits>` id, with the query the write's gate uses; a namespaced id is outside the graph and a badly shaped
    one is not looked up, so both give None. The hint is the gate's own sentence, built only for a bad shape; its
    builder answers a database error with None, as it does for the write, so a null hint does not prove that nobody
    is close."""
    if author_id is None:
        return None
    if not _observation_mod._STABLE_ID_RE.match(author_id):
        return {"shape_ok": False, "current": None,
                "hint": _observation_mod._find_person_repair_hint(conn, author_id)}
    current = None
    if re.match(r"^pn_\d+$", author_id):
        current = conn.execute(
            "SELECT id FROM nodes WHERE id = ? AND type = 'person' AND is_current = 1", (author_id,)
        ).fetchone() is not None
    return {"shape_ok": True, "current": current, "hint": None}


def _evidence_block(conn, evidence):
    """The evidence row the write would use, or None. By id: the row of that id if it is an evidence node, current or
    not. By url: the newest evidence row with exactly this url (a tie in `created_at` goes to the later row), the same
    filter as the write's own look-up (the type, nothing else). The row's metadata is not sent: the write reads it
    again under its own lock."""
    if "id" in evidence:
        row = conn.execute(
            "SELECT id, source_url, source_type FROM nodes WHERE id = ? AND type = 'evidence'", (evidence["id"],)
        ).fetchone()
    else:
        row = _observation_mod.evidence_row_for_url(conn, evidence["url"])
    if row is None:
        return None
    return {"id": row["id"], "source_url": row["source_url"], "source_type": row["source_type"]}


def _similar_block(conn, claim, window, search):
    """The advisory list of similar nodes (`search` says of which kind), under the search's own deadline. It never costs the facts: any
    failure of the search is a `ran` and a `reason`, except the three exceptions that are defects or write attempts
    (a vector that was not lent, a vector the lender cannot use, a write on the read connection), which go on up.
    A stop recorded by the search's own deadline always gives the reason `deadline`, whatever the helper says, and a
    helper that still says `full` after a stop (the word splitting swallows one) is not trusted: its list is dropped.
    A stop in the word splitting falls back to a query that needs every word of the claim, so with no semantic half a
    `keywords` list with the reason `deadline` can be shorter than the write's own; what it holds are true matches."""
    with window() as own:
        if own is None:
            return {"ran": "none", "reason": "deadline", "matches": []}
        ran, reason, matches = "none", "search_failed", []
        try:
            probe_vector = _core._similarity_probe_vector(claim)
            outcome = {}
            matches = _core._similar_existing_matches(
                conn, claim, probe_vector=probe_vector, outcome=outcome, **search)
            ran, reason = outcome.get("ran", "none"), outcome.get("reason", "search_failed")
            json.dumps(matches)  # a matched note with a value JSON cannot carry fails here, not in the whole reply
        except (_core.VectorNotLent, _core.LentVectorError, _core.LentConnectionError):
            raise
        except Exception:  # noqa: BLE001 -- advisory: nothing it raises may cost the facts, or quote a parameter
            ran, reason, matches = "none", "search_failed", []
    if own:
        reason = "deadline"
        if ran in ("full", "none"):
            ran, matches = "none", []
    return {"ran": ran, "reason": reason, "matches": matches}


def add_observation_read(claim, author_id, evidence, window, max_bytes):
    """The body of `engram_add_observation_read`: the three facts an observation write needs from the store, in one read
    (#5473). Author, then evidence, then the search, so a failure of the advisory search never costs the facts. A reply
    that does not fit `max_bytes` loses its list, with the reason `too_large`, never its facts. Returns the JSON text."""
    conn = _core._get_db()
    reply = {
        "author": _author_block(conn, author_id),
        "evidence": _evidence_block(conn, evidence),
        "similar": _similar_block(conn, claim, window, _observation_mod.SIMILAR_OBSERVATION_SEARCH),
    }
    return _internal_reply_text(reply, max_bytes)


def add_lesson_read(claim, window, max_bytes):
    """The body of `engram_add_lesson_read`: the similar lessons a lesson write shows its caller, and nothing else
    (#5473, step 6). Returns the JSON text."""
    conn = _core._get_db()
    return _internal_reply_text(
        {"similar": _similar_block(conn, claim, window, _epistemic_mod.SIMILAR_LESSON_SEARCH)}, max_bytes)


def _internal_reply_text(reply, max_bytes):
    """The JSON text of an internal read's reply; one that does not fit `max_bytes` loses its list, and says so."""
    text = json.dumps(reply)
    if len(text.encode("utf-8", "surrogatepass")) > max_bytes:
        reply["similar"] = {"ran": "none", "reason": "too_large", "matches": []}
        text = json.dumps(reply)
    return text


def engram_stats(payload_json: str = "{}") -> str:
    """The body of the `engram_stats` tool (the graph-level statistics, sectioned and windowed), moved from server.py unchanged (#5297).

    The decorated wrapper in `server.py` keeps the tool's name, signature and docstring.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err

    mode = params.get("mode", "all")
    sections_param = params.get("sections", None)

    _VALID_MODES = {"all", "1-turn", "7-turn", "30-turn"}
    if mode not in _VALID_MODES:
        return json.dumps({
            "error": f"Invalid mode '{mode}'. Must be one of: {sorted(_VALID_MODES)}"
        })

    # Section name validation is handled inside _stats_impl (engram_stats.py).
    # engram-alpha#2940: engram_stats DOES compute "health_score" (plus a
    # sibling "health_score_detail" object) when that section is requested,
    # reading the latest health-v2 checkpoint via
    # health.engine.read_latest_composed_summary() -- the same source
    # engram_diagnose uses. health_score is None when no checkpoint has
    # ever been written (never a fabricated live number).
    if sections_param is not None:
        if not isinstance(sections_param, list):
            return json.dumps({"error": "sections must be a list of strings"})
        if not all(isinstance(s, str) for s in sections_param):
            return json.dumps({"error": "sections must be a list of strings"})

    return _stats_mod._stats_impl(mode=mode, sections=sections_param)


def engram_list_focused() -> str:
    """The body of the `engram_list_focused` tool (the active focus list), moved from server.py unchanged (#5297).

    The decorated wrapper in `server.py` keeps the tool's name, signature and docstring.
    """
    return _focus_mod._list_focused_impl()


def engram_focus_sets() -> str:
    """The body of the `engram_focus_sets` tool (the saved focus-set bookmarks), moved from server.py unchanged (#5297).

    The decorated wrapper in `server.py` keeps the tool's name, signature and docstring.
    """
    return _focus_mod._focus_sets_impl()


def engram_list(payload_json: str = "{}") -> str:
    """The body of the `engram_list` tool (the mechanical filter/scan over node columns), moved from server.py unchanged (#5297).

    The decorated wrapper in `server.py` keeps the tool's name, signature and docstring.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err
    unknown = set(params.keys()) - _LIST_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_LIST_FIELDS)}"
        })
    return _list_impl(**params)


def engram_surface(payload_json: str) -> str:
    """The body of the `engram_surface` tool (the shallow recall nudge), moved from server.py unchanged (#5438).

    The decorated wrapper in `server.py` keeps the tool's name, signature and docstring.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err
    unknown = set(params.keys()) - _SURFACE_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_SURFACE_FIELDS)}"
        })
    if "query" not in params:
        return json.dumps({"error": "payload_json must include required field 'query'"})
    result_dict = json.loads(_surface_impl(**params))
    banner = _walguard_degraded_banner()
    if banner:
        result_dict["_walguard_warning"] = banner
    return json.dumps(result_dict)


def engram_query(payload_json: str) -> str:
    """The body of the `engram_query` tool (the deliberate search), moved from server.py unchanged (#5438), without the
    `engram.telemetry.reached` record, which the decorated wrapper in `server.py` writes before calling this.

    The wrapper keeps the tool's name, signature and docstring.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err
    unknown = set(params.keys()) - _QUERY_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_QUERY_FIELDS)}"
        })
    if "query" not in params:
        return json.dumps({"error": "payload_json must include required field 'query'"})
    return _query_impl(**params)


def engram_query_pattern(payload_json: str) -> str:
    """The body of the `engram_query_pattern` tool (the named graph-pattern scans), moved from server.py unchanged
    (#5438), without the `engram.telemetry.reached` record, which the decorated wrapper in `server.py` writes.

    The wrapper keeps the tool's name, signature and docstring.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err
    unknown = set(params.keys()) - _QUERY_PATTERN_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_QUERY_PATTERN_FIELDS)}"
        })
    if "pattern_name" not in params:
        return json.dumps({"error": "payload_json must include required field 'pattern_name'"})
    return _query_pattern_impl(**params)
