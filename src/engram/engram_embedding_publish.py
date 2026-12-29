"""engram_embedding_publish — the shared strict embedding-publication primitive (#4651 part A).

ONE function, two entry modes, one verification:

- compute mode (``prepared=None``): the strict summary-write refresh as merged
  in #4739 — encode the node's current recipe, store it, verify both vector
  stores, restore both and record debt on any failure.
- prepared mode: the vector arrives already encoded. It never calls the
  embedder, its availability probe, or ``core._compute_and_store_embedding``;
  encoding is the ONLY thing it skips. It first runs six ordered checks (the
  first failure defers and writes nothing), then publishes through the same
  store step, the same verification, the same rollback and the same single
  debt-clearer as compute mode.

The CALLER must hold an open write transaction before calling (the owner opens
BEGIN IMMEDIATE first); the checks and the write are atomic only under that
lock. The module never issues BEGIN or COMMIT itself and uses a SAVEPOINT, which
nests inside the caller's transaction. With no open caller transaction the
SAVEPOINT is outermost and its RELEASE commits, so a later rollback does not
undo the publish; that is a violated precondition, not a feature.

HOUSE RULES (mirror engram_core.py § HOUSE RULES):
- Access shared state ONLY via ``import engram_core as core; core.NAME`` — never
  via ``from engram_core import NAME``.
- This module must not import server.py (acyclic: server → family → core).
- No module-level mutable assignments — all state lives in engram_core.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import engram_core as core

EMBED_DIMENSION = 384
EMBED_NORMALISATION = "model-default"
# The embedder calls model.encode(text, convert_to_numpy=True) with NO
# normalize_embeddings argument (engram_core, EmbeddingManager.embed). The token
# names that call. If that call changes, this token MUST change with it.

_FLOAT32_MAX = 3.4028234663852886e38  # largest finite float32

_EMBEDDING_REFRESH_PENDING = "embedding_refresh_pending"
_SAVEPOINT = "recall_summary_vector_refresh"
_MARKER_OPERATION = "engram_set_recall_summaries"

# Every reason a pending result can carry: `_pending_reason`, `_failure_reason` and the two in `publish_embedding`.
REFRESH_PENDING_REASONS = frozenset({
    "unavailable", "text", "embed", "store", "embedding", "mirror", "canonical",
})


@dataclass(frozen=True)
class EmbeddingEpoch:
    model: str
    dimension: int
    normalisation: str


@dataclass(frozen=True)
class PreparedVector:
    vector: list
    text_sha256: str
    epoch: EmbeddingEpoch


@dataclass(frozen=True)
class PublishResult:
    node_id: str
    status: str  # "refreshed" | "pending" | "deferred"
    reason: Optional[str]
    vector_changed: Optional[bool]
    mirror_changed: Optional[bool]
    debt_cleared: bool
    warning: Optional[str]


def current_epoch() -> EmbeddingEpoch:
    model = core._get_embedding_config().get("model", core.DEFAULT_EMBEDDING_MODEL)
    return EmbeddingEpoch(model=model, dimension=EMBED_DIMENSION,
                          normalisation=EMBED_NORMALISATION)


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def current_recipe(conn, node_id: str) -> tuple:
    """(text, sha256 of that text): what part B encodes and hashes at encode time."""
    text = core._embedding_text_for_node(conn, node_id)
    return text, text_sha256(text)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _vec_store_exists(conn) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'vec_nodes'"
    ).fetchone() is not None


def _set_embedding_refresh_marker(conn, node_id: str, metadata_raw, *, reason: str) -> Optional[str]:
    """Persist strict-refresh debt while preserving unrelated metadata keys."""
    metadata, warning = core._metadata_dict_for_write(
        metadata_raw, node_id, _MARKER_OPERATION
    )
    metadata[_EMBEDDING_REFRESH_PENDING] = {
        "reason": reason, "stage": "strict_refresh", "at": _utc_now(),
    }
    if conn.execute(
        "UPDATE nodes SET metadata = ? WHERE id = ?", (json.dumps(metadata), node_id)
    ).rowcount != 1:
        raise RuntimeError("could not persist embedding refresh debt marker")
    return warning


def _clear_embedding_refresh_marker(conn, node_id: str, metadata_raw) -> Optional[str]:
    """The sole debt-clearer: a verified strict refresh of this one node."""
    if _EMBEDDING_REFRESH_PENDING not in core._metadata_dict(metadata_raw):
        return None
    metadata, warning = core._metadata_dict_for_write(
        metadata_raw, node_id, _MARKER_OPERATION
    )
    metadata.pop(_EMBEDDING_REFRESH_PENDING, None)
    if conn.execute(
        "UPDATE nodes SET metadata = ? WHERE id = ?", (json.dumps(metadata), node_id)
    ).rowcount != 1:
        raise RuntimeError("could not clear embedding refresh debt marker")
    return warning


def _pending_reason(outcome) -> str:
    if outcome.status == "skipped":
        return "unavailable"
    if outcome.stage in {"text", "embed", "store"}:
        return outcome.stage
    return "embedding"


def _deferred(node_id: str, reason: str) -> PublishResult:
    return PublishResult(node_id=node_id, status="deferred", reason=reason,
                         vector_changed=None, mirror_changed=None, debt_cleared=False, warning=None)


def _usable_norm(vector) -> bool:
    """The norm half of the vector rule, for a list of finite in-range numbers: the squared L2 norm in float64 is
    greater than zero and at most the largest finite float32. Zero (or an underflow to zero) has no direction; above
    the float32 maximum the float32 arithmetic inside the KNN distance overflows. Either way the stored row would
    have no KNN distance while both read-backs say it is fine."""
    squared_norm = math.fsum(float(item) * float(item) for item in vector)
    return 0.0 < squared_norm <= _FLOAT32_MAX


def _valid_vector(vector) -> bool:
    """True iff `vector` is a usable prepared vector. "Valid" means all of: a list of exactly EMBED_DIMENSION
    elements, each an int or a float and not a bool; each finite and within the float32 range; and a non-zero norm that
    does not overflow float32 arithmetic. The norm rule is on the squared L2 norm computed in float64: it must be
    greater than zero (an all-zero vector, or one whose squares all underflow, has no cosine distance) and no greater
    than the largest finite float32 (the KNN distance squares in float32, so a larger one overflows and the row gets
    no distance). A normal unit-norm vector, and any vector whose squared norm stays within the float32 maximum,
    pass. One rule for both routes (the in-process caller and the owner op)."""
    if not isinstance(vector, list) or len(vector) != EMBED_DIMENSION:
        return False
    for item in vector:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return False
        try:
            finite = math.isfinite(item)
        except OverflowError:  # an int too large to convert to float
            return False
        # Explicit magnitude bound on the float value (not a bytes round trip):
        # a finite float64 beyond the float32 range would serialize to infinity.
        # Underflow (e.g. 1e-320) goes to 0.0, which is finite, so it is accepted.
        if not finite or abs(item) > _FLOAT32_MAX:
            return False
    return _usable_norm(vector)


def _epoch_matches(prepared_epoch, now: Optional[EmbeddingEpoch] = None) -> bool:
    if now is None:
        now = current_epoch()
    missing = object()
    return (
        getattr(prepared_epoch, "model", missing) == now.model
        and getattr(prepared_epoch, "dimension", missing) == now.dimension
        and getattr(prepared_epoch, "normalisation", missing) == now.normalisation
    )


def _metadata_is_object_or_null(raw) -> bool:
    if raw is None:
        return True
    if not isinstance(raw, str):
        return False
    try:
        return isinstance(json.loads(raw), dict)
    except (TypeError, ValueError):
        return False


def _prepared_deferral(conn, node_id: str, prepared: PreparedVector,
                       epoch: Optional[EmbeddingEpoch] = None) -> Optional[str]:
    """The six ordered prepared-mode checks; the first failure names the reason. `epoch` is the caller's one read of
    the current epoch for the whole call (None: read it here, lazily, at check 4)."""
    row = conn.execute(
        "SELECT is_current, metadata FROM nodes WHERE id = ?", (node_id,)
    ).fetchone()
    if row is None or row[0] != 1:
        return "not_current"
    text = core._embedding_text_for_node(conn, node_id)
    if not text:
        return "empty_text"
    if text_sha256(text) != prepared.text_sha256:
        return "recipe_changed"
    if not _epoch_matches(prepared.epoch, epoch):
        return "epoch_changed"
    if not _valid_vector(prepared.vector):
        return "invalid_vector"
    if not _metadata_is_object_or_null(row[1]):
        return "malformed_metadata"
    return None


def _failure_reason(conn, node_id: str, outcome, expected_vector) -> tuple[Optional[str], Optional[bytes]]:
    """Verify a store/compute outcome; returns (reason, verified mirror bytes)."""
    if outcome.status != "embedded":
        return _pending_reason(outcome), None
    if not outcome.vec_mirror_ok:
        return "mirror", None
    row = conn.execute("SELECT embedding FROM nodes WHERE id = ?", (node_id,)).fetchone()
    stored = row[0] if row else None
    if expected_vector is not None and stored != json.dumps(expected_vector):
        return "canonical", None
    try:
        vector = json.loads(stored) if row else None
    except (TypeError, json.JSONDecodeError):
        vector = None
    if not isinstance(vector, list) or not vector:
        return "canonical", None
    if _vec_store_exists(conn):
        # Do not accept the core helper's normal-write tolerance or its
        # wrong-dimension mirror bypass in this strict path.
        if (not core._VEC_BACKEND_AVAILABLE or core._sqlite_vec is None
                or len(vector) != EMBED_DIMENSION):
            return "mirror", None
        try:
            mirror = conn.execute(
                "SELECT embedding FROM vec_nodes WHERE node_id = ?", (node_id,)
            ).fetchone()
        except Exception:
            return "mirror", None
        if mirror is None or mirror[0] != core._sqlite_vec.serialize_float32(vector):
            return "mirror", None
        return None, bytes(mirror[0])
    return None, None


def _row_metadata(conn, node_id: str):
    row = conn.execute("SELECT metadata FROM nodes WHERE id = ?", (node_id,)).fetchone()
    return row[0] if row else None


def mark_refresh_pending(conn, node_id: str, *, reason: str) -> PublishResult:
    """Set this node's own refresh debt mark and return the `pending` result for it.

    Writes the node's metadata only; it opens no savepoint and rolls nothing back. A reason outside
    REFRESH_PENDING_REASONS raises ValueError before anything is written."""
    if not isinstance(reason, str) or reason not in REFRESH_PENDING_REASONS:
        raise ValueError("unknown refresh pending reason")
    warning = _set_embedding_refresh_marker(conn, node_id, _row_metadata(conn, node_id), reason=reason)
    return PublishResult(node_id=node_id, status="pending", reason=reason,
                         vector_changed=None, mirror_changed=None, debt_cleared=False, warning=warning)


def publish_embedding(conn, node_id: str, *,
                      prepared: Optional[PreparedVector] = None,
                      epoch: Optional[EmbeddingEpoch] = None) -> PublishResult:
    """Publish one node's embedding, strictly; see the module docstring.

    Precondition: the caller holds an open write transaction (BEGIN IMMEDIATE);
    the checks and the write are atomic only under that lock. This function
    issues no BEGIN or COMMIT; it uses a SAVEPOINT that nests in the caller's
    transaction. With no open caller transaction the SAVEPOINT is outermost and
    RELEASE commits.

    ``prepared`` must be a ``PreparedVector``; wire-shape validation of
    untrusted input belongs to the caller (the owner op), not to this function.

    ``epoch`` (prepared mode only) is the caller's ONE read of ``current_epoch()``
    for a whole batch; None means "read it here". The prepared ``text_sha256`` is
    compared exactly against the lowercase hex digest ``text_sha256()`` returns: an
    uppercase-hex but otherwise correct hash defers as ``recipe_changed`` (strict
    on purpose; the caller computes the hash with the same function).

    An exception raised inside a prepared-mode check (an unreadable or corrupt
    config, a failing text read) does not escape: that item defers as
    ``check_failed`` with nothing written, so one bad check never costs a batch.
    """
    expected_vector = None
    if prepared is not None:
        try:
            reason = _prepared_deferral(conn, node_id, prepared, epoch)
        except Exception:
            return _deferred(node_id, "check_failed")
        if reason is not None:
            return _deferred(node_id, reason)
        expected_vector = prepared.vector

    conn.execute(f"SAVEPOINT {_SAVEPOINT}")
    reason = None
    before_embedding = None
    before_mirror = None
    after_embedding = None
    after_mirror = None
    has_mirror_store = False
    try:
        before = conn.execute("SELECT embedding FROM nodes WHERE id = ?", (node_id,)).fetchone()
        before_embedding = before[0] if before else None
        has_mirror_store = _vec_store_exists(conn)
        if has_mirror_store:
            try:
                mirror = conn.execute(
                    "SELECT embedding FROM vec_nodes WHERE node_id = ?", (node_id,)
                ).fetchone()
                before_mirror = None if mirror is None else bytes(mirror[0])
            except Exception:
                reason = "mirror"
        if reason is None:
            if prepared is None:
                outcome = core._compute_and_store_embedding(conn, node_id)
            else:
                outcome = core._store_embedding_vector(conn, node_id, expected_vector)
            reason, after_mirror = _failure_reason(conn, node_id, outcome, expected_vector)
            after = conn.execute("SELECT embedding FROM nodes WHERE id = ?", (node_id,)).fetchone()
            after_embedding = after[0] if after else None
    except Exception:  # savepoint makes unexpected compute/verify failure non-destructive
        if reason is None:
            reason = "embedding"

    if reason is not None:
        # The long spellings: a lent connection admits those exact statements and no others.
        conn.execute(f"ROLLBACK TO SAVEPOINT {_SAVEPOINT}")
        conn.execute(f"RELEASE SAVEPOINT {_SAVEPOINT}")
        return mark_refresh_pending(conn, node_id, reason=reason)

    conn.execute(f"RELEASE SAVEPOINT {_SAVEPOINT}")
    metadata_raw = _row_metadata(conn, node_id)
    had_marker = _EMBEDDING_REFRESH_PENDING in core._metadata_dict(metadata_raw)
    warning = _clear_embedding_refresh_marker(conn, node_id, metadata_raw)
    return PublishResult(node_id=node_id, status="refreshed", reason=None,
                         vector_changed=after_embedding != before_embedding,
                         mirror_changed=after_mirror != before_mirror if has_mirror_store else False,
                         debt_cleared=had_marker, warning=warning)
