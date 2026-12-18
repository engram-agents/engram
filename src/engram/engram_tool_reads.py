"""The BODIES of seven pure-read MCP tools, moved byte for byte out of `server.py` (#5297, unit S-3a of #2652).

The seven: engram_stats, engram_diagnose, engram_scan_emergence, engram_list_focused, engram_focus_sets,
engram_list, engram_embedding_cluster. NOT here (they stay on the server): engram_query_pattern (two of its patterns
embed text and the owner has no embedder; it moves whole with S-3b), engram_surface, engram_sign (its body reads the
CALLING process's environment and plugin root) and engram_cascade_frontier (it already asks the owner).

Why a module of its own (design seat ruling B, three conditions):

  1. The bodies are moved, not rewritten: every function below carries the statements of the body it had in
     `server.py`, character for character (tests/test_s3a_tool_reads_5297.py pins their sha256 against dev's), and the
     module supplies the names they use under the aliases they had there: `core` (engram_core), `_query_mod`
     (engram_query), `_stats_mod`, `_focus_mod`, `_epistemic_mod`, `_get_db`, `_parse_payload`, the three `*_FIELDS`
     constants, and the `_scan_emergence_impl` / `_list_impl` / `_decode_embedding` forwarders. `server.py` imports
     `_parse_payload` and the constants back from here.
  2. The decorated wrappers stay in `server.py` with the SAME name, signature and docstring (the tool schema the agent
     sees is built from them). The wrapper runs the body here in this process (flag `engramd.tool_reads_via_owner` OFF,
     the default) or asks the engramd owner to run it (flag ON).
  3. The connection seam is `engram_core._get_db`: a caller that LENDS a connection (`engram_core.lend_connection`)
     makes every `_get_db()` in a body return it. In the owner that is a `LentConnection.for_read` over a dedicated
     `query_only` connection, so the same body that opens the store directly in `server` reads on the owner's connection
     there. No body opens a connection of its own to `knowledge.db`; `engram_diagnose` also opens the tool-timing and
     the records databases read-only (other files; in the owner it reads the owner's view of the same files).

This module must import NEITHER `server` NOR `fastmcp`: the owner imports it (lazily, `engramd_owner._engram_tool_reads`)
and must stay free of the MCP stack (a cell asserts it in a fresh interpreter). `tool_timing` stays SERVER-side: the
owner runs the bare body and the wrapper in `server` records the timing around the whole call, owner hop included.
"""
import json

import engram_core as core
import engram_epistemic as _epistemic_mod
import engram_focus as _focus_mod
import engram_query as _query_mod
import engram_stats as _stats_mod

# tool -> does it take a `payload_json` string argument (the wire params of the owner method are
# {"payload_json": <that string>} for True, {} for False). `engramd_owner.TOOL_READ_METHODS` is the owner's own copy
# (the owner cannot import this module at start-up); a cell pins the two equal.
TOOL_READS = {
    "engram_stats": True,
    "engram_diagnose": False,
    "engram_scan_emergence": True,
    "engram_list_focused": False,
    "engram_focus_sets": False,
    "engram_list": True,
    "engram_embedding_cluster": True,
}


def run_body(tool, *args):
    """Run the body of one of the seven tools by name: `server.py`'s wrapper (flag OFF) and the owner's tool-read
    methods (flag ON) both come through here, so the two arms call the very same function. KeyError for any other name.

    STATIC calls, one per tool (no `getattr`, no table of functions): the telemetry gate of tests/test_tiers_manifest.py
    refuses an undeclared dynamic dispatch. Each call looks the body up in this module's globals at CALL time, so a cell
    that replaces a body on the module (to inject a write, a raise, a wrong type) is what both callers run."""
    if tool == "engram_stats":
        return engram_stats(*args)
    if tool == "engram_diagnose":
        return engram_diagnose(*args)
    if tool == "engram_scan_emergence":
        return engram_scan_emergence(*args)
    if tool == "engram_list_focused":
        return engram_list_focused(*args)
    if tool == "engram_focus_sets":
        return engram_focus_sets(*args)
    if tool == "engram_list":
        return engram_list(*args)
    if tool == "engram_embedding_cluster":
        return engram_embedding_cluster(*args)
    raise KeyError(tool)


# The compat forwarders `server.py` has under the same names (so the moved bodies read the same here).
def _get_db(*args, **kwargs):
    return core._get_db(*args, **kwargs)


def _scan_emergence_impl(*args, **kwargs):
    return _epistemic_mod._scan_emergence_impl(*args, **kwargs)


def _list_impl(*args, **kwargs):
    return _query_mod._list_impl(*args, **kwargs)


def _decode_embedding(*args, **kwargs):
    return _query_mod._decode_embedding(*args, **kwargs)


def _parse_payload(payload_json):
    """Parse a tool's payload_json string into a dict.

    Returns (params, None) on success, or (None, <error-envelope-json-str>) on
    failure. Catches TypeError (non-str payload) alongside JSONDecodeError so a
    non-string payload returns the standard error envelope instead of an uncaught
    exception (issue #1683). Error strings are byte-identical to the prior inline
    blocks — this is behavior-preserving except that TypeError is now caught.

    alpha#1944 — pops "override_lesson" before returning, if present. It is a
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
    params.pop("override_lesson", None)
    return params, None


_SCAN_EMERGENCE_FIELDS = frozenset({
    "min_cluster_size", "similarity_threshold", "focus", "node_type_filter",
})

_LIST_FIELDS = frozenset({
    "node_type", "status", "sort_by", "sort_order", "limit", "filters_json",
    "fields_json", "unlimited", "include_superseded",
})

_EMBEDDING_CLUSTER_FIELDS = frozenset({
    "node_ids", "threshold", "min_cluster_size",
})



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


def engram_diagnose() -> str:
    """The body of the `engram_diagnose` tool (the quantitative health audit), moved from server.py unchanged (#5297).

    The decorated wrapper in `server.py` keeps the tool's name, signature and docstring.
    Besides the store (through `_get_db`) it opens the tool-timing and the records databases READ-ONLY by
    direct connect: they are not `knowledge.db`. Run in the owner, it reads the owner's view of those two
    files: the same uid, the same files, `core.DATA_DIR` being the owner's home.
    """
    return _stats_mod._diagnose_impl()


def engram_scan_emergence(payload_json: str = "") -> str:
    """The body of the `engram_scan_emergence` tool (the scan for emergent cornerstone candidates), moved from server.py unchanged (#5297).

    The decorated wrapper in `server.py` keeps the tool's name, signature and docstring.
    `core._embedder.cosine_similarity` is a STATIC pure function on stored vectors: no model is loaded.
    """
    payload_json = payload_json or "{}"
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _SCAN_EMERGENCE_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_SCAN_EMERGENCE_FIELDS)}"
        })

    return _scan_emergence_impl(**params)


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


def engram_embedding_cluster(payload_json: str) -> str:
    """The body of the `engram_embedding_cluster` tool (the clustering of given node ids by their stored embeddings), moved from server.py unchanged (#5297).

    The decorated wrapper in `server.py` keeps the tool's name, signature and docstring.
    It asks `_get_db` for a connection and CLOSES nothing it was not handed; on a lent connection `close()` is
    a no-op (`engram_core.LentConnection`), so the lender's connection survives the call.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err
    unknown = set(params.keys()) - _EMBEDDING_CLUSTER_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields: {sorted(unknown)}. "
                     f"Allowed: {sorted(_EMBEDDING_CLUSTER_FIELDS)}"
        })
    if "node_ids" not in params:
        return json.dumps({"error": "payload_json must include required field 'node_ids'"})
    node_ids = params["node_ids"]
    if not isinstance(node_ids, list) or not all(isinstance(x, str) for x in node_ids):
        return json.dumps({"error": "'node_ids' must be a list of strings"})
    if len(node_ids) > 500:
        return json.dumps({"error": f"Too many node_ids ({len(node_ids)}); max 500"})

    threshold = float(params.get("threshold", 0.55))
    if not (0.0 <= threshold <= 1.0):
        return json.dumps({"error": f"'threshold' must be in [0.0, 1.0]; got {threshold}"})
    min_cluster_size = int(params.get("min_cluster_size", 2))
    if min_cluster_size < 1:
        return json.dumps({"error": f"'min_cluster_size' must be >= 1; got {min_cluster_size}"})

    try:
        conn = _get_db()
    except Exception as e:
        return json.dumps({"error": f"DB unavailable: {e}"})

    # Fetch stored embeddings.
    placeholders = ",".join("?" * len(node_ids)) if node_ids else "NULL"
    rows = conn.execute(
        f"SELECT id, embedding FROM nodes WHERE id IN ({placeholders})",
        node_ids,
    ).fetchall() if node_ids else []

    id_to_vec: dict[str, list[float]] = {}
    for row in rows:
        vec = _decode_embedding(row["embedding"])
        if vec is not None:
            id_to_vec[row["id"]] = vec

    unembedded = [nid for nid in node_ids if nid not in id_to_vec]
    embedded_ids = list(id_to_vec.keys())

    # Union-find clustering (transitive closure).
    parent: dict[str, str] = {nid: nid for nid in embedded_ids}

    def _find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(x: str, y: str) -> None:
        px, py = _find(x), _find(y)
        if px != py:
            parent[py] = px

    pair_count = 0
    n = len(embedded_ids)
    for i in range(n):
        for j in range(i + 1, n):
            a, b = embedded_ids[i], embedded_ids[j]
            sim = core.EmbeddingManager.cosine_similarity(id_to_vec[a], id_to_vec[b])
            pair_count += 1
            if sim >= threshold:
                _union(a, b)

    # Collect groups.
    groups: dict[str, list[str]] = {}
    for nid in embedded_ids:
        root = _find(nid)
        groups.setdefault(root, []).append(nid)

    clusters = sorted(
        [g for g in groups.values() if len(g) >= min_cluster_size],
        key=lambda g: -len(g),
    )
    singletons = [
        nid for nid in embedded_ids
        if len(groups[_find(nid)]) < min_cluster_size
    ]

    return json.dumps({
        "clusters": clusters,
        "singletons": singletons,
        "unembedded": unembedded,
        "pair_count": pair_count,
        "embedding_model": core.DEFAULT_EMBEDDING_MODEL,
    })
