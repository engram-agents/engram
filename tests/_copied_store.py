"""Slow test files copy one empty store instead of building it for every test.

Building an empty store (`engram_core._run_db_one_time_setup` on a new file) takes most of a second
on disk; a copy takes a few milliseconds. A file opts in with

    from _copied_store import copied_store  # noqa: E402,F401
    pytestmark = pytest.mark.usefixtures("copied_store")

(added to an existing `pytestmark`, never replacing it) and is named in `COPY_FILES`. A file that
says nothing builds its stores fresh.

For the length of one test the fixture replaces `engram_core._run_db_one_time_setup`, on the copy of
`engram_core` the file uses, by a function that:

  * calls the real one, arguments unchanged, when the store is not an EMPTY file store (it holds any
    object, its `user_version` is not 0, it is in memory, or a transaction is open), or when the
    caller hands in an `outcome` dict that already holds something;
  * otherwise, the first time for a key, runs the real one on the test's own store and keeps a copy of
    the result in memory with the return value and the `outcome` dict;
  * later copies that template onto the empty store, fills `outcome` and returns the same value;
  * raises when a copy fails. It never builds instead: that would hide a broken helper as a slow test.

The key holds: whether the vector extension is loaded on the connection and switched on in
`engram_core`; the store's journal mode, page size, application id and `auto_vacuum` (the set-up
leaves them as they are, and a copy would overwrite them); whether an `outcome` was asked for; every
keyword argument; the real function object; `LATEST_SCHEMA_VERSION`; and the identity of every
callable in `engram_core`, by name. So a test that patches a function there with an object of its own
builds its own template, with its patch running, and leaves no template for a test without the patch.
Two tests that install the SAME object (a function at module level, say) share one template: the
second gets a copy, and its replacement is not called.

That is not everything the set-up's result can depend on. A callable patched on another module, or
on an object `engram_core` holds (`_embedder.is_available`, say), is not seen by the key; neither is
another object put in the place of one that is not callable (`_embedder` itself), nor a changed plain
value in `engram_core` other than the two named above (paths differ in every test, so keying on values
would end all sharing). A file whose tests patch such a thing must not opt in if the set-up reaches it
on an empty store. (`test_engramd_fill_embeddings_3879.py` patches `_embedder.is_available` and is in:
the set-up does not ask it on an empty store.)

The one thing a fresh set-up leaves that differs from store to store is the time in
`embedding_restore_state.updated_at`; it is written anew on every copy.

Order with the other fixtures: it patches one attribute through the test's own `monkeypatch`, so it
is undone in the right order with any patch a test lays on top. It changes no environment variable
and no home, and it starts no thread, so it has no order with the home switch or the snapshot worker.
It patches only an `engram_core` that is already imported: it never imports one.

Templates live in one process, never on disk and never between runs.
"""
from __future__ import annotations

import copy
import json
import sqlite3
import sys
import threading
import time
import types

import pytest

#: The test files that use `copied_store`. Closed: a new file is added here on purpose, and never one
#: that tests the set-up.
COPY_FILES = (
    "test_stop_hook_owner_read_3664.py",
    "test_session_start_owner_read_3735.py",
    "test_hook_fire_duration_5259.py",
    "test_engramd_write_ledger_5298.py",
    "test_engramd_use_reward_3822.py",
    "test_surface_owner_read_3821.py",
    "test_dream_safety_owner_read_3880.py",
    "test_engramd_moment_cursor_3856.py",
    "test_engramd_chain_3740.py",
    "test_4651_a2_owner_op.py",
    "test_utility_credit_owner_write_3822.py",
    "test_tripwire_owner_read_3665.py",
    "test_engramd_fill_embeddings_3879.py",
    "test_session_start_checkpoint_u9b_3761.py",
    "test_cohort_owner_read_3862.py",
)

#: Files that test the set-up itself, with what each of them needs the real set-up for.
NEVER_COPY = {
    "test_2184_setup_diagnostics_stderr.py": "what the set-up prints",
    "test_3075_embedding_pipeline_restore.py": "the restore check the set-up runs",
    "test_3077_embedding_regen_lease.py": "the regeneration lease the set-up reads",
    "test_3765_nul_guard.py": "the migration rung that installs the guard",
    "test_3767_setup_lock_contract.py": "the setup lock around the set-up",
    "test_calibration_index_4271.py": "the index the set-up builds",
    "test_cascade_marker_backfill.py": "the marker backfill rung",
    "test_cascade_resolved_kind_4075.py": "the table rebuild rung",
    "test_cascade_walk_iterative_4823.py": "the retract backfill rung on a deep chain",
    "test_created_at_index_3766.py": "the index rung and its self-heal",
    "test_creation_order_4019.py": "the order check the set-up logs",
    "test_engram_backup.py": "the pre-migration backup and the index repair",
    "test_engramd_owner_schema_gate_3753.py": "the backup call and the latest version",
    "test_engramd_permission_reason_5164.py": "whether a server sets up beside an owner",
    "test_engramd_stress_slice2.py": "names the setup lock code; kept fresh when in doubt",
    "test_filter_field_coverage.py": "its column list is read from a fresh store",
    "test_fts_feeling_report_fields.py": "the index migration",
    "test_fts_retract_trigger.py": "the retracted-row migration",
    "test_fts_rewrite_resync_trigger.py": "the trigger the set-up creates",
    "test_hot_path_db_guard.py": "how often the set-up runs",
    "test_lesson_confidence_ncb.py": "the backfill the set-up does",
    "test_metadata_json_write_guard_3425.py": "the quarantine rung and the guard",
    "test_migration_ladder_old_graphs_5169.py": "the migration ladder",
    "test_owner_setup_via_owner_s2.py": "the owner running the set-up",
    "test_owner_setup_via_owner_s2_pr2.py": "a server beside an owner that sets up",
    "test_owner_test_stamp_discipline_3753.py": "that the set-up leaves the latest version",
    "test_planner_stats_2732.py": "the ANALYZE after a rung",
    "test_rebuild_fts_supersede_2746.py": "the index rebuild the set-up shares",
    "test_restore_doa_781.py": "the set-up on a restored store",
    "test_restore_drill_4647.py": "the set-up on a restored store",
    "test_restore_lease_wait_5474.py": "the restore check the set-up runs",
    "test_retract_backfill_4727.py": "the retract backfill rung",
    "test_s3a_connection_seam_5297.py": "that a lent connection runs no set-up",
    "test_setup_outcome_s2.py": "the outcome the set-up reports",
    "test_setup_store_identity_5297.py": "which store gets set up",
    "test_setup_via_owner_caller_class_5097.py": "who runs the set-up",
    "test_store_maint_lock_3882.py": "the setup lock's shape",
    "test_supersede_resolution_recompute_3586.py": "the reconcile pass the set-up runs",
}

#: How long a copy keeps retrying a store another connection holds (the connection's own busy
#: timeout comes on top, once).
COPY_TIMEOUT_S = 5.0

#: Per test file: stores copied, templates built, calls handed to the real function.
COUNTS: "dict[str, dict[str, int]]" = {}

_templates: dict = {}
#: Re-entrant: a replacement wrapped around another one must not stop on its own lock.
_lock = threading.RLock()


class CopyFailed(Exception):
    """A template could not be copied onto a store in time."""


def _is_empty_file_store(conn) -> bool:
    if conn.in_transaction:
        return False
    if not conn.execute("PRAGMA database_list").fetchone()[2]:
        return False
    if conn.execute("PRAGMA user_version").fetchone()[0] != 0:
        return False
    return conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is None


def _vector_loaded(conn) -> bool:
    try:
        conn.execute("SELECT vec_version()").fetchone()
    except sqlite3.OperationalError:
        return False
    return True


def _callables(core) -> dict:
    """Every callable `core` holds now, by name. The set-up itself is left out: its replacement is
    new for each test, and the real one is in the key already."""
    return {name: value for name, value in list(vars(core).items())
            if name != "_run_db_one_time_setup" and callable(value)}


def _key(core, real, conn, outcome, kwargs, callables):
    return (
        _vector_loaded(conn),
        bool(core._VEC_BACKEND_AVAILABLE),
        *(conn.execute(f"PRAGMA {p}").fetchone()[0] for p in ("journal_mode", "page_size", "application_id", "auto_vacuum")),
        outcome is None,
        tuple(sorted(kwargs.items())),
        real,
        core.LATEST_SCHEMA_VERSION,
        # By identity: a replacement may be unhashable, or claim to equal anything.
        tuple((name, id(value)) for name, value in sorted(callables.items())),
    )


def _copy(core, template, conn) -> None:
    deadline = time.monotonic() + COPY_TIMEOUT_S

    def watch(status, remaining, total):
        # `backup` retries a busy store for ever; this is what ends it.
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and time.monotonic() > deadline:
            raise CopyFailed(f"the store stayed busy for {COPY_TIMEOUT_S} s")

    template.backup(conn, progress=watch, sleep=0.05)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'embedding_restore_state'").fetchone():
        conn.execute("UPDATE embedding_restore_state SET updated_at = ?", (core._now(),))
        conn.commit()


def _replacement(core, real, label):
    def run_the_real_one(conn, outcome, kwargs):
        if outcome is None:
            return real(conn, **kwargs)
        return real(conn, outcome, **kwargs)

    def set_up_or_copy(conn, outcome=None, **kwargs):
        counts = COUNTS.setdefault(label, {"copies": 0, "built": 0, "passed": 0})
        with _lock:
            if not outcome and _is_empty_file_store(conn):
                callables = _callables(core)
                key = _key(core, real, conn, outcome, kwargs, callables)
                kept = _templates.get(key)
                if kept is not None:
                    template, value, filled, _ = kept
                    _copy(core, template, conn)
                    if outcome is not None:
                        outcome.update(copy.deepcopy(filled))
                    counts["copies"] += 1
                    return value
                value = run_the_real_one(conn, outcome, kwargs)
                counts["built"] += 1
                # A set-up that left the store behind (a failed rung or backup) is no template.
                if conn.execute("PRAGMA user_version").fetchone()[0] >= core.LATEST_SCHEMA_VERSION:
                    template = sqlite3.connect(":memory:", check_same_thread=False)
                    conn.backup(template)
                    # `callables` is kept so that no id in the key can be reused.
                    _templates[key] = (template, value, copy.deepcopy(outcome), callables)
                return value
            counts["passed"] += 1
        return run_the_real_one(conn, outcome, kwargs)

    return set_up_or_copy


def install(monkeypatch, core, label: str) -> None:
    """Replace `core`'s set-up until `monkeypatch` is undone. `label` is what the counts go under."""
    monkeypatch.setattr(core, "_run_db_one_time_setup",
                        _replacement(core, core._run_db_one_time_setup, label))


def _cores_of(module):
    """Every `engram_core` the test module can reach: the imported one and any it holds itself."""
    found = [sys.modules.get("engram_core")]
    found += [v for v in vars(module).values()
              if isinstance(v, types.ModuleType) and v.__name__ == "engram_core"]
    return {id(m): m for m in found if m is not None}.values()


@pytest.fixture
def copied_store(request, monkeypatch):
    for core in _cores_of(request.module):
        install(monkeypatch, core, request.path.name)


class Tally:
    """A plugin for the contract cells' child run: once a file has shown that it copies, the rest of
    its tests are skipped; at the end the counts are written to `out`."""

    def __init__(self, out):
        self.out = out
        self.tests: "dict[str, dict[str, int]]" = {}
        self._stopped: "set[str]" = set()

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_setup(self, item):
        counts = COUNTS.get(item.path.name)
        if counts and counts["copies"] > counts["built"]:
            self._stopped.add(item.nodeid)
            pytest.skip("this file has already shown that it copies")

    def pytest_runtest_logreport(self, report):
        if report.nodeid in self._stopped:
            return
        name = report.nodeid.split("::")[0].rsplit("/", 1)[-1]
        tests = self.tests.setdefault(name, {"passed_tests": 0, "skipped_tests": 0})
        if report.skipped:
            tests["skipped_tests"] += 1
        elif report.passed and report.when == "call":
            tests["passed_tests"] += 1

    def pytest_sessionfinish(self):
        empty = {"copies": 0, "built": 0, "passed": 0}
        with open(self.out, "w") as fh:
            json.dump({name: {**empty, **COUNTS.get(name, {}), **tests}
                       for name, tests in self.tests.items()}, fh)
