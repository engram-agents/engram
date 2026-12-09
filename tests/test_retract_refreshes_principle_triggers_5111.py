"""#5111: a revision refreshes the derived principle-trigger registry.

The surface hook reads ONLY ``principle_triggers.json`` for the lesson /
axiom / cornerstone / goal tripwires (``engram-surface-hook.py``, the
``PRINCIPLE_TRIGGERS_PATH`` read). The registry is rebuilt by
``_register_exemplar_impl``, ``_update_lesson_impl``, the cornerstone and
task paths, and unconditionally once at server startup (#1740) -- but the
retract and supersede implementations never rebuilt it, so a retracted
principle kept firing until something unrelated happened to rebuild.

Measured live on 2026-12-09: a lesson was minted, then retracted as a
duplicate (the tool returned ``{"status": "retracted"}`` with zero taints),
and the tripwire served the retracted lesson's nudge on the next two
prompts. A manual ``_rebuild_principle_triggers()`` removed it.

Contract:
  C1  retracting a lesson removes it from ``principle_triggers.json``.
  C2  superseding a lesson leaves the successor in the registry and the
      predecessor out of it.
  C3  a REFUSED retract does not rebuild: the registry is only refreshed
      after the graph change actually committed.
  C4  a failing rebuild does not fail the revision. The retract still
      returns success and reports ``cache_rebuild`` with status "error",
      mirroring ``_register_exemplar_impl``'s best-effort shape.
"""

import atexit
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

TEST_DIR = tempfile.mkdtemp(prefix="engram_test_retract_5111_")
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


def _seed_observation(server):
    payload = {
        "url": "https://example.com/a",
        "title": "A",
        "quoted_text": "Test quote.",
        "interpretation": "Test interp.",
        "claim": "Test claim.",
        "quote_type": "attributed_analysis",
    }
    r = json.loads(server.engram_add_observation(payload_json=json.dumps(payload)))
    return r["observation_id"]


def _seed_lesson(server, incident_id, claim):
    payload = {
        "claim": claim,
        "incident_ids": incident_id,
        "scaffolding_nudge": "nudge for the test lesson",
        "logical_chain": "the incident led to this lesson",
    }
    r = json.loads(server.engram_add_lesson(payload_json=json.dumps(payload)))
    assert "error" not in r, r
    return r["lesson_id"]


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


# ── C1 — retract removes the lesson from the live registry ────────────────


def test_c1_retracting_a_lesson_removes_it_from_the_registry():
    server = fresh_server()
    ob = _seed_observation(server)
    lesson = _seed_lesson(server, ob, "A lesson that will be retracted.")

    assert lesson in _principle_ids(_registry()), (
        "fixture precondition: the new lesson is in the registry before the retract"
    )

    r = json.loads(server.engram_retract(payload_json=json.dumps({
        "node_id": lesson,
        "error_type": "duplicate",
        "reason": "duplicate of an existing lesson",
        "replacement_absent_because": "NONE_BECAUSE_DUPLICATE",
    })))
    assert "error" not in r, r
    assert (r.get("cache_rebuild") or {}).get("status") == "rebuilt", (
        "the refresh outcome must be surfaced, not just performed"
    )

    assert lesson not in _principle_ids(_registry()), (
        "a retracted lesson must not remain in the registry the hook reads"
    )


# ── C2 — supersede moves the registry to the successor ────────────────────


def test_c2_superseding_a_lesson_registers_the_successor_only():
    server = fresh_server()
    ob = _seed_observation(server)
    old = _seed_lesson(server, ob, "The lesson before the revision.")
    new = _seed_lesson(server, ob, "The lesson after the revision.")

    r = json.loads(server.engram_supersede(payload_json=json.dumps({
        "old_node_id": old,
        "new_node_id": new,
        "supersede_reason": "clarified",
    })))
    assert "error" not in r, r
    assert (r.get("cache_rebuild") or {}).get("status") == "rebuilt", (
        "the refresh outcome must be surfaced, not just performed"
    )

    ids = _principle_ids(_registry())
    assert new in ids, "the successor must be in the registry"
    assert old not in ids, "the superseded lesson must not be"


# ── C3 — a refused retract must not rebuild ───────────────────────────────


def test_c3_refused_retract_does_not_rebuild_the_registry(monkeypatch):
    server = fresh_server()
    import engram_core as core

    calls = []
    real = core._rebuild_principle_triggers

    def counting():
        calls.append(1)
        return real()

    monkeypatch.setattr(core, "_rebuild_principle_triggers", counting)

    ob = _seed_observation(server)
    lesson = _seed_lesson(server, ob, "Retracted once, then refused.")

    # Minting the lesson rebuilds the registry too, so count only from here.
    calls.clear()

    first = json.loads(server.engram_retract(payload_json=json.dumps({
        "node_id": lesson,
        "error_type": "duplicate",
        "reason": "first retract succeeds",
        "replacement_absent_because": "NONE_BECAUSE_DUPLICATE",
    })))
    assert "error" not in first, first
    assert len(calls) == 1, "the successful retract rebuilds exactly once"

    second = json.loads(server.engram_retract(payload_json=json.dumps({
        "node_id": lesson,
        "error_type": "duplicate",
        "reason": "second retract is refused (already non-current)",
        "replacement_absent_because": "NONE_BECAUSE_DUPLICATE",
    })))
    assert "error" in second, second
    assert len(calls) == 1, "a refused retract must not rebuild"


# ── C4 — a failing rebuild cannot fail the revision ───────────────────────

def test_c4_a_failing_rebuild_does_not_fail_the_retract(monkeypatch):
    server = fresh_server()
    import engram_core as core

    def boom():
        raise RuntimeError("registry unwritable")

    monkeypatch.setattr(core, "_rebuild_principle_triggers", boom)

    ob = _seed_observation(server)
    lesson = _seed_lesson(server, ob, "Retracted while the rebuild is broken.")

    r = json.loads(server.engram_retract(payload_json=json.dumps({
        "node_id": lesson,
        "error_type": "duplicate",
        "reason": "the retract itself must still succeed",
        "replacement_absent_because": "NONE_BECAUSE_DUPLICATE",
    })))
    assert "error" not in r, r
    assert r.get("status") == "retracted", r
    rebuild = r.get("cache_rebuild") or {}
    assert rebuild.get("status") == "error", r
    assert "registry unwritable" in json.dumps(rebuild), r


# ── C5 — the refresh is type-agnostic, not principle-only ─────────────────


def test_c5_retracting_the_trigger_observation_removes_its_registry_entry():
    """Retracting an INCIDENT changes the registry too, by removing a trigger.

    This is why the refresh is unconditional rather than conditioned on
    `type in ("lesson", "cornerstone")` -- the shape issue #5111 itself
    suggested. A type-conditioned rebuild passes every other cell in this
    file, because they all revise a lesson, and would miss exactly the case
    that motivated going unconditional: the registry's keyspace is the
    TRIGGER node, so retiring an observation retires an entry.
    """
    server = fresh_server()
    ob = _seed_observation(server)
    _seed_lesson(server, ob, "A lesson whose trigger observation is retracted.")

    assert ob in _registry(), (
        "fixture precondition: the incident observation is a registry trigger key"
    )

    r = json.loads(server.engram_retract(payload_json=json.dumps({
        "node_id": ob,
        "error_type": "duplicate",
        "reason": "duplicate incident observation",
        "replacement_absent_because": "NONE_BECAUSE_DUPLICATE",
    })))
    assert "error" not in r, r

    assert ob not in _registry(), (
        "retracting the trigger observation must drop its key from the registry; "
        "a type-conditioned refresh would leave it firing"
    )
