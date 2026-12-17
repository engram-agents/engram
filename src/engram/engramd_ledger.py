"""The engramd owner's durable write ledger (#5298, unit S-4.0 of #2652).

Skeleton: constants and no-op seams only; nothing uses it yet.
"""

from __future__ import annotations

LEDGER_TABLE = "owner_write_ledger"
LEDGER_RETENTION_SECONDS = 7 * 24 * 3600
LEDGER_REPLY_CAP_BYTES = 16 * 1024
RECORDING_OPS: frozenset = frozenset()
OFF_LEDGER_OPS: dict = {}
MINIMAL_FORMS: dict = {}


def agent_payload(envelope: dict) -> dict:
    """What the server may render to the agent from an owner envelope."""
    return envelope
