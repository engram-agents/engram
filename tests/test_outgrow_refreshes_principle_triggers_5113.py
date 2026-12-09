"""#5113: outgrow_cornerstone refreshes the derived registry and carries exemplars.

Same defect class as #5111, one verb over. ``principle_triggers.json`` is the
ONLY file the surface hook reads for the lesson / axiom / cornerstone / goal
tripwires, and it is derived from edges. ``_outgrow_cornerstone_impl`` retires
the predecessor (``is_current = 0``) and inserts the successor, but it never
rebuilt the registry -- so the retired frame kept being injected beside the one
that replaced it, until an unrelated principle write or a server restart.

Measured (Ariadne, on her own graph copy): the predecessor is in the registry
before the outgrow (``1``), still there after it commits, and gone only after a
manual ``_rebuild_principle_triggers()``.

There is a second half to the contract, and it is why the fix is not only the
rebuild call. The registry's keyspace is the TRIGGER node, and a cornerstone is
reached through ``exemplifies`` edges pointing at it. Outgrow already copies the
predecessor's ``supported_by`` / ``about`` / ``generalizes`` edges to the
successor -- its own docstring gives the reason: "the outgrowth is still
grounded in the same underlying experience-nodes". ``exemplifies`` is the same
relationship with the same justification, and it was the one edge family left
out. Without the copy, a rebuild alone would drop the retired cornerstone from
the hot path and leave NOTHING in its place: the trigger node's key survives
with no cornerstone entry, so the evolved principle never surfaces. The
correction would be applied and the hot path would go dark, which is the same
failure shape in a quieter register.

Contract:
  C1  a successful outgrow drops the predecessor from ``principle_triggers.json``,
      puts the successor at the same trigger key, carries the exemplar edge, KEEPS
      the predecessor's own edge (the convention is add-a-copy, not move), and
      surfaces ``cache_rebuild`` with status "rebuilt".
  C2  a REFUSED outgrow does not rebuild: the registry is only refreshed after
      the graph change actually committed.
  C3  a failing rebuild does not fail the outgrow. The write still returns
      ``status: outgrown`` and reports ``cache_rebuild`` with status "error",
      mirroring #5111's best-effort contract.
  C4  a non-current exemplar is NOT carried to the successor (it would be a dead
      trigger key), and it is reported rather than silently dropped -- the same
      convention the about / supported_by copies follow.
  C5  an exemplar whose node row is gone is reported as ``missing_exemplar_ids``,
      a bucket separate from the non-current one. Edges carry no enforcing FK, so
      an orphaned ``exemplifies`` edge is reachable exactly as #1024's
      ``missing_about_ids`` case is.
  C6  the carry copies the whole live set, not just the first exemplar -- with a
      single exemplar a ``[:1]`` mutation passes every other cell.
"""

import atexit
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

TEST_DIR = tempfile.mkdtemp(prefix="engram_test_outgrow_5113_")
atexit.register(lambda: shutil.rmtree(TEST_DIR, ignore_errors=True))


def fresh_server():
    """A configured server on a throwaway data dir, with a clean registry."""
    if os.path.exists(TEST_DIR):
        shutil.rmtree(TEST_DIR)
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import server
    server._configure_paths(TEST_DIR)
    server._ensure_data_dir()
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    return server


def _seed_observation(server, claim="An experience that exemplifies a principle."):
    payload = {
        "url": "https://example.com/a",
        "title": "A",
        "quoted_text": "Test quote.",
        "interpretation": "Test interp.",
        "claim": claim,
        "quote_type": "attributed_analysis",
    }
    r = json.loads(server.engram_add_observation(payload_json=json.dumps(payload)))
    return r["observation_id"]


def _seed_cornerstone(server, tag="test_axis", frame="The predecessor frame."):
    r = json.loads(server.engram_add_cornerstone(payload_json=json.dumps({
        "tag": tag,
        "title": "Original frame",
        "new_frame": frame,
        "triggering_experience": "Baseline for the outgrowth test.",
    })))
    assert "error" not in r, r
    return r["cornerstone_id"]


def _register_exemplar(server, target_id, exemplar_id):
    r = json.loads(server.engram_register_exemplar(payload_json=json.dumps({
        "target_id": target_id,
        "exemplar_id": exemplar_id,
        "note": "test fixture",
    })))
    assert "error" not in r, r
    return r


def _outgrow(server, old_id, frame="The successor frame."):
    return json.loads(server.engram_outgrow_cornerstone(payload_json=json.dumps({
        "old_cornerstone_id": old_id,
        "new_new_frame": frame,
        "new_triggering_experience": "Practice surfaced a refinement.",
    })))


def _registry():
    """The live registry the surface hook reads, as a dict."""
    import engram_core as core
    with open(core.PRINCIPLE_TRIGGERS_PATH, encoding="utf-8") as f:
        return json.load(f)


def _principle_ids(registry):
    """Every principle id anywhere in the registry's list-valued entries."""
    ids = set()
    for entries in registry.values():
        for e in entries:
            ids.add(e.get("principle_id"))
    return ids


# ── C1 — the predecessor leaves, the successor arrives at the same key ────


def test_c1_outgrow_replaces_the_retired_cornerstone_in_the_registry():
    server = fresh_server()
    ob = _seed_observation(server)
    old = _seed_cornerstone(server)
    _register_exemplar(server, old, ob)

    assert old in _principle_ids(_registry()), (
        "fixture precondition: the exemplar makes the successor's position "
        "visible under the predecessor before the outgrow"
    )

    r = _outgrow(server, old)
    assert "error" not in r, r
    assert r.get("status") == "outgrown", r
    new = r["new_cornerstone_id"]
    assert (r.get("cache_rebuild") or {}).get("status") == "rebuilt", (
        "the refresh outcome must be surfaced, not just performed"
    )
    assert ob in (r.get("preserved_exemplifies_edges") or []), (
        "the exemplar edge must be carried to the successor, and reported"
    )

    # The convention is "add a copy, don't delete the old": the predecessor's
    # own exemplar edges are its history and must survive the outgrow. Without
    # this assertion, a copy-and-delete implementation passes every other cell.
    import sqlite3
    import engram_core as core
    conn = sqlite3.connect(core.DB_PATH)
    try:
        kept = conn.execute(
            "SELECT COUNT(*) FROM edges WHERE source_id = ? AND target_id = ? "
            "AND relation = 'exemplifies'",
            (ob, old),
        ).fetchone()[0]
    finally:
        conn.close()
    assert kept == 1, (
        "the predecessor must KEEP its own exemplar edge; the carry is a copy"
    )

    reg = _registry()
    ids = _principle_ids(reg)
    assert old not in ids, (
        "a retired cornerstone must not remain in the registry the hook reads"
    )
    assert new in ids, (
        "the successor must occupy the predecessor's trigger position; a "
        "rebuild without the exemplar carry leaves the key with no principle"
    )
    assert [e for e in reg.get(ob, []) if e.get("principle_id") == new], (
        "the trigger key must resolve to the successor specifically"
    )


# ── C2 — a refused outgrow must not rebuild ───────────────────────────────


def test_c2_refused_outgrow_does_not_rebuild_the_registry(monkeypatch):
    server = fresh_server()
    import engram_core as core

    calls = []
    real = core._rebuild_principle_triggers

    def counting():
        calls.append(1)
        return real()

    monkeypatch.setattr(core, "_rebuild_principle_triggers", counting)

    cs = _seed_cornerstone(server)
    # Creating a cornerstone rebuilds too, so count only from here.
    calls.clear()

    ok = _outgrow(server, cs)
    assert "error" not in ok, ok
    assert len(calls) == 1, "the successful outgrow rebuilds exactly once"

    refused = _outgrow(server, cs)
    assert "error" in refused, refused
    assert len(calls) == 1, "a refused outgrow must not rebuild"


# ── C3 — a failing rebuild cannot fail the outgrow ────────────────────────


def test_c3_a_failing_rebuild_does_not_fail_the_outgrow(monkeypatch):
    server = fresh_server()
    import engram_core as core

    def boom():
        raise RuntimeError("registry unwritable")

    monkeypatch.setattr(core, "_rebuild_principle_triggers", boom)

    cs = _seed_cornerstone(server)
    r = _outgrow(server, cs)
    assert "error" not in r, r
    assert r.get("status") == "outgrown", r
    rebuild = r.get("cache_rebuild") or {}
    assert rebuild.get("status") == "error", r
    assert "registry unwritable" in json.dumps(rebuild), r


# ── C4 — a dead exemplar is not carried, and is reported ──────────────────


def test_c4_non_current_exemplar_is_not_carried_and_is_reported():
    server = fresh_server()
    dead = _seed_observation(server, claim="A retracted experience.")
    old = _seed_cornerstone(server)
    _register_exemplar(server, old, dead)

    # Retire the exemplar itself: it must not become a live-looking trigger
    # key on the successor's behalf.
    rr = json.loads(server.engram_retract(payload_json=json.dumps({
        "node_id": dead,
        "error_type": "duplicate",
        "reason": "fixture: make the exemplar non-current",
        "replacement_absent_because": "NONE_BECAUSE_DUPLICATE",
    })))
    assert "error" not in rr, rr

    r = _outgrow(server, old)
    assert "error" not in r, r
    assert dead not in (r.get("preserved_exemplifies_edges") or []), (
        "a non-current exemplar must not be copied onto the successor"
    )
    assert dead in (r.get("non_current_exemplar_ids") or []), (
        "the skipped exemplar must be reported, not silently dropped"
    )

    reg = _registry()
    assert dead not in reg, (
        "the retracted exemplar is not a live trigger key at all"
    )


# ── C5 — a dangling exemplar is reported as missing ───────────────────────


def test_c5_absent_exemplar_node_is_reported_as_missing():
    """An exemplar edge whose node row is gone is reported, not silently dropped.

    Edges carry no enforcing foreign key, so an orphaned ``exemplifies`` edge is
    reachable exactly as the ``about`` analogue is (#1024's missing_about_ids).
    """
    server = fresh_server()
    ob = _seed_observation(server)
    old = _seed_cornerstone(server)
    _register_exemplar(server, old, ob)

    import sqlite3
    import engram_core as core
    conn = sqlite3.connect(core.DB_PATH)
    try:
        conn.execute("DELETE FROM nodes WHERE id = ?", (ob,))
        conn.commit()
    finally:
        conn.close()

    r = _outgrow(server, old)
    assert "error" not in r, r
    assert ob in (r.get("missing_exemplar_ids") or []), r
    assert ob not in (r.get("preserved_exemplifies_edges") or []), (
        "a dangling exemplar must not be copied onto the successor"
    )
    assert ob not in (r.get("non_current_exemplar_ids") or []), (
        "absent and non-current are separate buckets"
    )


# ── C6 — every live exemplar is carried, not just the first ───────────────


def test_c6_carries_every_live_exemplar_not_only_the_first():
    """Outgrow copies the whole exemplar set.

    A cell with a single exemplar cannot tell "copy them all" from "copy the
    first" -- a `linked_exemplars[:1]` mutation passes every other cell in this
    file. Two live exemplars make the difference observable, in both the
    response and the registry.
    """
    server = fresh_server()
    first = _seed_observation(server, claim="First experience of the principle.")
    second = _seed_observation(server, claim="Second experience of the same principle.")
    old = _seed_cornerstone(server)
    _register_exemplar(server, old, first)
    _register_exemplar(server, old, second)

    r = _outgrow(server, old)
    assert "error" not in r, r
    new = r["new_cornerstone_id"]
    carried = r.get("preserved_exemplifies_edges") or []
    assert first in carried and second in carried, (
        f"both exemplars must be carried, got {carried}"
    )

    reg = _registry()
    for key in (first, second):
        assert [e for e in reg.get(key, []) if e.get("principle_id") == new], (
            f"the trigger key {key} must resolve to the successor"
        )
