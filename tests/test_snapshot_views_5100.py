"""engram#5100 slice 5: the own view and the shared full view (`engram_snapshot_views`), writer side.

Contract (cells written before the implementation, each seen red against dev 6123609d, where the
module did not exist; the mutant table in the PR shows each cell going red against a plausible
wrong implementation):

V1  The column tables. `SHARED_FULL_ALLOWLIST` is an allow-list of (table, column) pairs that
    holds `claim` and never `trust_tier`, `metadata`, a feeling field, `quoted_text`,
    `interpretation`, `content_snippet`, `logical_chain`, `recall_summary` or `recall_keywords`.
    `OWN_ALLOWLIST` holds exactly what the seat's own pages read (`metadata`, `trust_tier` and the
    feeling fields included) and no `embedding` blob and no history row. Every entry names the
    page and the reader function that reads it. The health engine's real reads are a subset.
V2  The existence check: a required (table, column) missing from the source refuses the build as
    `schema_drift`, logged by name at every publish it stops; an optional ("where present")
    column that is absent is left out of the file, never invented.
V3  The switch table (four rows), the first-publish log line, the non-local filesystem rule
    (an ALLOW-list of local types; an unrecognised type counts as non-local).
V4  Isolation: `own.db` is 0600 in a 0700 directory owned by the uid, never in a shared
    directory, never with a group; every wrong mode, owner or symlinked directory refuses with a
    named reason and leaves `own.db` and `latest.db` untouched.
V5  `snapshots/.gitignore` is written; git then ignores `own.db`.
V6  Canary: a marker in every column the shared full view must not carry is not in the file's
    bytes; every table of the file is checked against the allow-list.
V7  The own view carries every `OWN_ALLOWLIST` column, and no column no page reads.
V8  One read snapshot: a write landing between the two builds cannot make the files disagree.
V9  A failure in one view leaves the other published and intact.
"""

from __future__ import annotations

import dataclasses
from datetime import timedelta
import json
import logging
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import engram_snapshot_narrow as nr  # noqa: E402
import engram_snapshot_publish as sp  # noqa: E402
import engram_snapshot_stats as sx  # noqa: E402
import engram_snapshot_views as views  # noqa: E402
import engramd_owner as eo  # noqa: E402
from test_snapshot_narrow_5100 import NOW, _insert, _make_store, _rows, _schema_of  # noqa: E402
from test_snapshot_publish_5100 import MY_GROUP, _mkdir  # noqa: E402
from snapshot_conn_guard_5176 import snapshot_conn_guard, track  # noqa: E402,F401

pytestmark = pytest.mark.owner_publish_thread_real  # these cells start the publish thread for real

CANARY = "CNRY-views-9d2e41-DO-NOT-LEAK"
LOCAL_FS = "apfs" if sys.platform == "darwin" else "ext4"

# graph.get_graph lists `source_class` among its "where present" columns, but no schema the code
# creates has that column (the value lives in `metadata`): the one named exception, pinned here so
# a new absent column cannot join it silently.
KNOWN_ABSENT_OPTIONAL = frozenset({("nodes", "source_class")})

FORBIDDEN_IN_SHARED = frozenset({
    "trust_tier", "metadata", "reported_state", "trigger_text", "categorical_tag",
    "intensity_hint", "nudge_source", "quoted_text", "interpretation", "content_snippet",
    "logical_chain", "recall_summary", "recall_keywords", "embedding"})


@pytest.fixture(autouse=True)
def _local_fs(monkeypatch):
    """Every cell but the filesystem ones runs on a 'local' filesystem whatever the CI runs on."""
    monkeypatch.setattr(views, "_fs_type", lambda path: LOCAL_FS)


# --- helpers -------------------------------------------------------------------------------


def _home(tmp_path, name="home"):
    db, c = _make_store(tmp_path, name=name)
    return Path(db).parent, db, c


def _set_config(home, block=None, raw=None):
    p = Path(home) / "config.json"
    if raw is not None:
        p.write_text(raw)
    elif block is None:
        if p.exists():
            p.unlink()
    else:
        p.write_text(json.dumps({"snapshot_publish": block}))


def _shared_block(pub, view="narrow", **extra):
    blk = {"enabled": True, "dir": pub, "reader_group": MY_GROUP, "view": view,
           "interval_minutes": 15}
    blk.update(extra)
    return blk


def _plan(home, block=None, raw=None):
    _set_config(home, block, raw)
    return views.plan_from_home(Path(home))


def _own_dir(home):
    return Path(home) / "snapshots"


def _run(plan, conn, **kw):
    kw.setdefault("now", NOW)
    return views.publish_plan(plan, conn, **kw)


def _by_view(results):
    return {r.view: r for r in results}


def _bytes(path):
    return Path(path).read_bytes()


def _mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


def _cols(path, table):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return [r[1] for r in c.execute(f"PRAGMA table_info({table})")]
    finally:
        c.close()


def _full_plan(tmp_path, home, own_view=False, view="full"):
    pub = _mkdir(tmp_path)
    blk = _shared_block(pub, view=view)
    if not own_view:
        blk["own_view"] = False
    return _plan(home, blk), pub


# --- V1: the column tables ------------------------------------------------------------------


def test_v1_shared_allowlist_is_pairs_holds_claim_and_none_of_the_forbidden():
    assert ("nodes", "claim") in views.SHARED_FULL_ALLOWLIST
    assert all(isinstance(p, tuple) and len(p) == 2 for p in views.SHARED_FULL_ALLOWLIST)
    bad = {p for p in views.SHARED_FULL_ALLOWLIST if p[1] in FORBIDDEN_IN_SHARED}
    assert not bad, bad


def test_v1_shared_allowlist_is_what_the_source_says_not_a_subtraction():
    """A column added to `nodes` later is unpublished until someone lists it: the carried set is
    exactly the listed one, whatever the source schema holds."""
    assert views.SHARED_FULL_ALLOWLIST == frozenset(views.SHARED_FULL_READERS)
    assert ("nodes", "id") in views.SHARED_FULL_ALLOWLIST
    assert ("nodes", "claim") in views.SHARED_FULL_ALLOWLIST
    assert not {t for t, _ in views.SHARED_FULL_ALLOWLIST} - {"nodes", "edges", "cascade_markers"}


def test_v1_own_allowlist_carries_what_the_own_pages_read_and_nothing_else():
    own = views.OWN_ALLOWLIST
    for col in ("metadata", "trust_tier", "reported_state", "trigger_text", "categorical_tag",
                "intensity_hint", "nudge_source", "quoted_text", "interpretation", "claim",
                "recall_summary", "recall_keywords", "source_class"):
        assert ("nodes", col) in own, col
    assert ("nodes", "embedding") not in own
    assert not {t for t, _ in own} & {"edit_history", "diagnostic_history", "nodes_fts"}
    # graph.get_graph's own column lists, read off the source (the inventory's graph row)
    base = ["id", "type", "claim", "created_at", "source_url", "source_title", "source_domain",
            "source_accessed", "content_snippet", "evidence_id", "quoted_text", "interpretation",
            "quote_type", "predicted_event", "resolution_timeframe", "status", "resolved_by",
            "logical_chain", "confidence", "confidence_history", "is_current", "supersedes",
            "superseded_by", "metadata"]
    extra = ["importance_base", "importance_score", "recall_turn", "recall_count",
             "memory_status", "source_class", "utility_score", "reported_state", "trigger_text",
             "categorical_tag", "intensity_hint", "nudge_source", "recall_summary",
             "recall_keywords"]
    assert {("nodes", c) for c in base + extra} <= own
    assert {("edges", c) for c in ("source_id", "target_id", "relation", "created_at")} <= own
    assert {("cascade_markers", c) for c in ("node_id", "root_node", "root_op", "status")} <= own
    assert own == frozenset(views.OWN_READERS)


def test_v1_every_entry_names_a_page_and_a_reader_function():
    for readers in (views.OWN_READERS, views.SHARED_FULL_READERS,
                    views.OWN_DERIVED_READERS, views.SHARED_FULL_DERIVED_READERS):
        assert readers
        for pair, text in readers.items():
            assert isinstance(text, str) and ":" in text, (pair, text)
            page, reader = [s.strip() for s in text.split(":", 1)]
            assert page and reader, (pair, text)


def test_v1_derived_reads_are_named_apart_and_never_carried():
    """The shared view READS `nodes.metadata` only to bucket calibration by two enum fields; it
    is in the derived list, not in the carried list."""
    assert ("nodes", "metadata") in views.SHARED_FULL_DERIVED_READS
    assert ("nodes", "metadata") not in views.SHARED_FULL_ALLOWLIST
    assert not views.SHARED_FULL_ALLOWLIST & views.SHARED_FULL_DERIVED_READS
    assert ("nodes", "embedding") in views.OWN_DERIVED_READS
    for pair in ("recall_summary", "recall_keywords", "trust_tier", "quoted_text"):
        assert ("nodes", pair) not in views.SHARED_FULL_DERIVED_READS


def test_v1_the_health_engines_real_reads_are_inside_the_own_tables(tmp_path):
    """The inventory's one unknown (health-v2 -> health.engine): record every column its build
    reads on the real schema and require each to be carried or derived-read by the own view."""
    from health import engine as health_engine
    home, db, c = _home(tmp_path)
    seen = set()

    def record(action, a1, a2, dbname, src):
        if action == sqlite3.SQLITE_READ and a2:
            seen.add((a1, a2))
        return sqlite3.SQLITE_OK

    conn = track(sqlite3.connect(db))
    conn.set_authorizer(record)
    health_engine.build_snapshot(conn, "live", current_turn=3, embedding_enabled=False)
    conn.set_authorizer(None)
    conn.close()
    assert ("nodes", "type") in seen and ("edges", "source_id") in seen  # the recorder saw reads
    allowed = views.OWN_ALLOWLIST | views.OWN_DERIVED_READS
    assert seen <= allowed, sorted(seen - allowed)


# --- V2: the existence check ----------------------------------------------------------------


def _with_rows(monkeypatch, view, extra_rows):
    spec = views.VIEW_SPECS[view]
    monkeypatch.setitem(views.VIEW_SPECS, view,
                        dataclasses.replace(spec, rows=spec.rows + tuple(extra_rows)))


def test_v2_every_named_pair_exists_in_the_real_current_schema(tmp_path):
    home, db, c = _home(tmp_path)
    have = {}
    for table in ("nodes", "edges", "cascade_markers", "edit_history", "diagnostic_history"):
        have[table] = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
    for spec in views.VIEW_SPECS.values():
        for row in spec.rows + spec.derived:
            if (row.table, row.column) in KNOWN_ABSENT_OPTIONAL:
                assert row.optional, row  # only a "where present" column may be absent
                assert row.column not in have[row.table], row  # and the exception must still be true
                continue
            assert row.column in have[row.table], row


@pytest.mark.parametrize("view", ["own", "full"])
def test_v2_a_required_pair_missing_from_the_source_refuses_the_build(tmp_path, monkeypatch,
                                                                       view):
    home, db, c = _home(tmp_path)
    _with_rows(monkeypatch, view, [views.Row("nodes", "no_such_column", "test: nothing", False)])
    plan, pub = _full_plan(tmp_path, home, own_view=(view == "own"), view="full")
    res = _by_view(_run(plan, c))
    assert res[view].ok is False
    assert res[view].reason == "schema_drift"
    assert "nodes.no_such_column" in res[view].detail
    assert "schema_drift" in views.VIEW_REASONS
    target = Path(pub) / "latest.db" if view == "full" else _own_dir(home) / "own.db"
    assert not target.exists()


def test_v2_a_missing_required_derived_read_refuses_too(tmp_path, monkeypatch):
    home, db, c = _home(tmp_path)
    spec = views.VIEW_SPECS["full"]
    monkeypatch.setitem(views.VIEW_SPECS, "full", dataclasses.replace(
        spec, derived=spec.derived + (views.Row("nodes", "ghost", "test: nothing", False),)))
    plan, pub = _full_plan(tmp_path, home)
    res = _by_view(_run(plan, c))
    assert res["full"].reason == "schema_drift"


def test_v2_an_optional_column_that_is_absent_is_left_out_not_invented(tmp_path, monkeypatch):
    home, db, c = _home(tmp_path)
    _with_rows(monkeypatch, "own", [views.Row("nodes", "where_present_only", "test: nothing",
                                              True)])
    plan = _plan(home)
    res = _by_view(_run(plan, c))
    assert res["own"].ok is True, res["own"]
    assert "where_present_only" not in _cols(res["own"].path, "nodes")
    assert "claim" in _cols(res["own"].path, "nodes")


def test_v2_drift_refusal_is_logged_by_name_at_every_publish_it_stops(tmp_path, monkeypatch,
                                                                       caplog):
    home, db, c = _home(tmp_path)
    _with_rows(monkeypatch, "own", [views.Row("nodes", "no_such_column", "test: nothing", False)])
    owner = eo.EngramdOwner(home)
    owner._owner_conn = conn = track(sqlite3.connect(db, check_same_thread=False))
    conn.set_authorizer(eo._owner_internal_authorizer)
    t = [1000.0]
    owner._publish_clock = lambda: t[0]
    assert owner._publish_configure() is True
    with caplog.at_level(logging.INFO, logger="engramd_owner"):
        assert owner._publish_tick() == "schema_drift"
        t[0] += 400  # past the gap: the retry is a second publish
        assert owner._publish_tick() == "schema_drift"
    lines = [r.getMessage() for r in caplog.records if "schema_drift" in r.getMessage()
             and "no_such_column" in r.getMessage()]
    assert len(lines) >= 2, [r.getMessage() for r in caplog.records]
    assert all("own" in m for m in lines)
    conn.close()


# --- V3: the switch table -------------------------------------------------------------------


def test_v3_row1_no_block_means_own_on_shared_off(tmp_path):
    home, db, c = _home(tmp_path)
    for plan in (_plan(home, None), _plan(home, raw="{}"), _plan(home, raw='{"other": 1}')):
        assert plan.own is True and plan.shared is None
        assert plan.own_state == "default_on"
    assert views.plan_from_home(Path(home) / "does-not-exist").own is True


def test_v3_row1_through_the_owner_the_publish_thread_starts_for_no_block(tmp_path, monkeypatch):
    home, db, c = _home(tmp_path)
    _set_config(home, None)
    owner = eo.EngramdOwner(home)
    started = []
    monkeypatch.setattr(owner, "_publish_loop", lambda: started.append(1))
    owner._publish_start_if_configured()
    assert owner._publish_thread is not None
    owner._publish_thread.join(5)
    assert started == [1]
    assert owner._publish_cfg is not None  # own-only still has the interval to tick on


def test_v3_row2_enabled_false_means_everything_off(tmp_path, monkeypatch):
    home, db, c = _home(tmp_path)
    plan = _plan(home, {"enabled": False})
    assert plan.own is False and plan.shared is None
    assert plan.own_state == "off_enabled_false"
    owner = eo.EngramdOwner(home)
    monkeypatch.setattr(owner, "_publish_loop", lambda: None)
    owner._publish_start_if_configured()
    assert owner._publish_thread is None


def test_v3_row3_enabled_true_means_own_on_unless_own_view_false(tmp_path):
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    on = _plan(home, _shared_block(pub))
    assert on.own is True and on.shared is not None and on.shared.view == "narrow"
    assert on.own_state == "default_on"
    off = _plan(home, _shared_block(pub, own_view=False))
    assert off.own is False and off.shared is not None
    assert off.own_state == "off_own_view_false"
    full = _plan(home, _shared_block(pub, view="full"))
    assert full.shared.view == "full" and full.own is True


def test_v3_row4_a_present_but_invalid_block_means_own_off_and_shared_off_named(tmp_path, caplog):
    home, db, c = _home(tmp_path)
    for block in ({"enabled": "yes"}, {"enabled": True}, "a string", {"own_view": "no"}):
        plan = _plan(home, block)
        assert plan.own is False and plan.shared is None, block
        assert plan.own_state == "off_config_invalid", block
        assert plan.off_reason.startswith("config_invalid"), plan.off_reason
    plan = _plan(home, raw="{not json")
    assert plan.own is False and plan.own_state == "off_config_invalid"
    assert plan.off_reason.startswith("config_unreadable")
    # the owner logs the reason by name and says the own view is off with it
    _set_config(home, {"enabled": "yes"})
    owner = eo.EngramdOwner(home)
    with caplog.at_level(logging.INFO, logger="engramd_owner"):
        assert owner._publish_configure() is False
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "config_invalid" in text and "own view" in text.lower()


def test_v3_own_view_alone_in_a_block_without_enabled_decides_the_own_view(tmp_path):
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    assert _plan(home, {"own_view": False}).own is False
    assert _plan(home, {"own_view": True}).own is True
    assert _plan(home, {}).own is True
    # ...and a block without `enabled` never turns the shared view on, even when it names one
    named = {"view": "full", "dir": pub, "reader_group": MY_GROUP}
    for block in ({"own_view": False}, {"own_view": True}, {}, named):
        assert _plan(home, block).shared is None, block
    assert _plan(home, named).own is True


def test_v3_the_first_own_publish_logs_one_line_naming_the_path_and_the_switch(tmp_path, caplog):
    home, db, c = _home(tmp_path)
    _set_config(home, None)
    owner = eo.EngramdOwner(home)
    owner._owner_conn = conn = track(sqlite3.connect(db, check_same_thread=False))
    conn.set_authorizer(eo._owner_internal_authorizer)
    t = [1000.0]
    owner._publish_clock = lambda: t[0]
    assert owner._publish_configure() is True
    with caplog.at_level(logging.INFO, logger="engramd_owner"):
        assert owner._publish_tick() == "published"
        t[0] += 4000
        assert owner._publish_tick() == "published"
    first = [r.getMessage() for r in caplog.records if "first" in r.getMessage().lower()
             and "own" in r.getMessage().lower()]
    assert len(first) == 1, [r.getMessage() for r in caplog.records]
    assert str(_own_dir(home) / "own.db") in first[0]
    assert "own_view" in first[0] and "false" in first[0]
    assert (_own_dir(home) / "own.db").exists()
    conn.close()


def test_v3_the_floors_are_named_with_their_numbers_in_the_docstring():
    doc = views.__doc__
    assert "PUBLISH_MIN_GAP_S = 300" in doc
    assert "_INTERVAL_MIN = 15" in doc
    assert eo.PUBLISH_MIN_GAP_S == 300.0 and sp._INTERVAL_MIN == 15
    assert "both" in doc.lower()


# the filesystem rule ----------------------------------------------------------------------


@pytest.mark.parametrize("fstype", ["nfs", "nfs4", "cifs", "smbfs", "fuse.sshfs", "9p", "virtiofs",
                                    "fuse", "fuseblk", "osxfuse", "macfuse", "afpfs", "webdav",
                                    "weirdfs-from-the-future", "", None])
def test_v3_a_non_local_or_unrecognised_filesystem_gets_no_own_view_by_default(
        tmp_path, monkeypatch, fstype, caplog):
    home, db, c = _home(tmp_path)
    monkeypatch.setattr(views, "_fs_type", lambda path: fstype)
    plan = _plan(home, None)
    assert plan.own is False
    assert plan.own_state == "off_non_local_fs"
    assert "own_view" in plan.off_reason and repr(fstype) in plan.off_reason
    owner = eo.EngramdOwner(home)
    with caplog.at_level(logging.INFO, logger="engramd_owner"):
        assert owner._publish_configure() is False
    assert "non_local_fs" in "\n".join(r.getMessage() for r in caplog.records)


def test_v3_an_explicit_own_view_true_overrides_the_filesystem_rule(tmp_path, monkeypatch):
    home, db, c = _home(tmp_path)
    monkeypatch.setattr(views, "_fs_type", lambda path: "nfs4")
    plan = _plan(home, {"own_view": True})
    assert plan.own is True and plan.own_state == "explicit_on"


def test_v3_the_local_allowlist_per_platform_is_an_allowlist():
    assert views.is_local_fs("apfs", "darwin") and views.is_local_fs("hfs", "darwin")
    assert not views.is_local_fs("ext4", "darwin")
    for t in ("ext4", "ext3", "ext2", "xfs", "btrfs", "f2fs", "zfs", "tmpfs"):
        assert views.is_local_fs(t, "linux"), t
    assert not views.is_local_fs("apfs", "linux")
    assert views.is_local_fs("tmpfs", "darwin")
    for t in ("nfs", "cifs", "smb3", "fuse.sshfs", "fuse.s3fs", "9p", "virtiofs", "overlay",
              "vboxsf", "vmhgfs", "fuse.rclone", "ceph", "gpfs", "lustre", "ncpfs", None, ""):
        assert not views.is_local_fs(t, "linux"), t
        assert not views.is_local_fs(t, "darwin"), t
    assert views.LOCAL_FS_TYPES["darwin"] and views.LOCAL_FS_TYPES["linux"]


def test_v3_the_filesystem_probe_reads_this_hosts_real_tmp_dir(tmp_path, monkeypatch):
    monkeypatch.undo()  # the real probe, not the autouse stub
    got = views._fs_type(str(tmp_path))
    assert got is None or isinstance(got, str)
    if sys.platform == "darwin":
        assert got in ("apfs", "hfs"), got


def test_v3_linux_mountinfo_parser_takes_the_longest_mount_point(tmp_path):
    text = ("22 1 8:1 / / rw - ext4 /dev/sda1 rw\n"
            "40 22 0:35 / /mnt/share rw - fuse.sshfs me@host: rw\n"
            "41 22 0:36 / /mnt/with\\040space rw - cifs //srv/x rw\n")
    assert views._mountinfo_fs_type(text, "/srv/u/.engram") == "ext4"
    assert views._mountinfo_fs_type(text, "/mnt/share/a/b") == "fuse.sshfs"
    assert views._mountinfo_fs_type(text, "/mnt/with space/x") == "cifs"
    assert views._mountinfo_fs_type("", "/x") is None


def test_v3_stacked_mounts_on_one_mount_point_the_later_line_is_the_visible_one():
    text = ("22 1 8:1 / / rw - ext4 /dev/sda1 rw\n"
            "40 22 8:2 / /mnt/data rw - ext4 /dev/sdb1 rw\n"
            "41 22 0:35 / /mnt/data rw - fuse.sshfs me@host: rw\n")
    assert views._mountinfo_fs_type(text, "/mnt/data/x") == "fuse.sshfs"
    assert views.is_local_fs(views._mountinfo_fs_type(text, "/mnt/data/x"), "linux") is False


# --- V4: isolation --------------------------------------------------------------------------


def _own_only_plan(home):
    return _plan(home, None)


def test_v4_own_db_is_0600_in_a_0700_directory_owned_by_the_uid_with_no_group_check(tmp_path):
    home, db, c = _home(tmp_path)
    old = os.umask(0o100)  # would leave a new directory 0600: the code must not rely on the umask
    try:
        res = _by_view(_run(_own_only_plan(home), c))["own"]
    finally:
        os.umask(old)
    assert res.ok, res
    assert res.path == str(_own_dir(home) / "own.db")
    assert _mode(_own_dir(home)) == 0o700
    assert _mode(res.path) == 0o600
    assert os.lstat(_own_dir(home)).st_uid == os.geteuid()
    assert os.lstat(res.path).st_uid == os.geteuid()
    assert sorted(os.listdir(_own_dir(home))) == [".gitignore", "own.db"]


def test_v4_the_own_path_is_slice_1s_write_order_with_three_parameters():
    assert sp.OWN_DEST.dest_name == "own.db"
    assert sp.OWN_DEST.dir_modes == (0o700,)
    assert sp.OWN_DEST.file_mode == 0o600
    assert sp.OWN_DEST.check_group is False
    assert sp.SHARED_DEST.dest_name == "latest.db"
    assert sp.SHARED_DEST.dir_modes == (0o750, 0o2750)
    assert sp.SHARED_DEST.file_mode == 0o640 and sp.SHARED_DEST.check_group is True
    src = Path(views.__file__).read_text()
    assert "os.replace" not in src and "fsync" not in src  # no second write order here
    assert "sp.publish(" in src or "publish(" in src


def _seed_own_and_latest(tmp_path, home, c):
    plan, pub = _full_plan(tmp_path, home, own_view=True, view="narrow")
    res = _by_view(_run(plan, c))
    assert res["own"].ok and res["narrow"].ok, res
    own = Path(res["own"].path)
    latest = Path(pub) / "latest.db"
    return plan, pub, own, latest, (own.read_bytes(), latest.read_bytes())


def _own_only_from(plan):
    return dataclasses.replace(plan, shared=None)


@pytest.mark.parametrize("bad_mode", [0o755, 0o750, 0o770, 0o701, 0o777, 0o2700, 0o500])
def test_v4_a_wrong_directory_mode_refuses_by_name_and_touches_nothing(tmp_path, bad_mode):
    home, db, c = _home(tmp_path)
    plan, pub, own, latest, before = _seed_own_and_latest(tmp_path, home, c)
    os.chmod(_own_dir(home), bad_mode)
    took = stat.S_IMODE(os.lstat(_own_dir(home)).st_mode)
    if took != bad_mode:
        # setgid is silently dropped when the temp root's group is not one of the user's groups:
        # the directory then reads as 0700 and there is nothing wrong to refuse (#5155 item 2)
        os.chmod(_own_dir(home), 0o700)
        pytest.skip(f"chmod {oct(bad_mode)} did not take on this host's temp directory "
                    f"(the directory reads {oct(took)}): setgid dropped")
    try:
        res = _by_view(_run(_own_only_from(plan), c))["own"]
        assert res.ok is False and res.reason == "dir_wrong_mode", res
        assert res.reason in sp.REASONS
    finally:
        os.chmod(_own_dir(home), 0o700)
    assert (own.read_bytes(), latest.read_bytes()) == before
    assert not [n for n in os.listdir(_own_dir(home)) if "publish-tmp" in n]


def test_v4_with_both_views_planned_a_refused_own_view_leaves_own_db_alone_and_the_shared_view_still_publishes(
        tmp_path):
    """The other half of 'refuses and touches nothing': one view's failure does not stop the other,
    so here `latest.db` IS rewritten while `own.db` is not (the own-alone cells cannot show this)."""
    home, db, c = _home(tmp_path)
    plan, pub = _full_plan(tmp_path, home, own_view=True, view="full")
    first = _by_view(_run(plan, c))
    assert first["own"].ok and first["full"].ok, first
    own, latest = Path(first["own"].path), Path(pub) / "latest.db"
    own_before = own.read_bytes()
    built_before = _rows(str(latest), "snapshot_meta")[0]["built_at"]
    os.chmod(_own_dir(home), 0o755)
    try:
        later = _by_view(_run(plan, c, now=NOW + timedelta(minutes=30)))
    finally:
        os.chmod(_own_dir(home), 0o700)
    assert later["own"].ok is False and later["own"].reason == "dir_wrong_mode", later
    assert later["full"].ok is True, later
    assert own.read_bytes() == own_before
    assert _rows(str(latest), "snapshot_meta")[0]["built_at"] != built_before  # the shared file was rewritten
    assert not [n for n in os.listdir(_own_dir(home)) if "publish-tmp" in n]


def test_v4_a_wrong_owner_refuses_by_name_and_touches_nothing(tmp_path, monkeypatch):
    home, db, c = _home(tmp_path)
    plan, pub, own, latest, before = _seed_own_and_latest(tmp_path, home, c)
    monkeypatch.setattr(os, "geteuid", lambda: os.lstat(_own_dir(home)).st_uid + 1)
    res = _by_view(_run(_own_only_from(plan), c))["own"]
    assert res.ok is False and res.reason == "dir_wrong_owner", res
    monkeypatch.undo()
    assert (own.read_bytes(), latest.read_bytes()) == before


def test_v4_a_symlinked_directory_refuses_and_nothing_is_written_through_it(tmp_path):
    home, db, c = _home(tmp_path)
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o700)
    os.symlink(target, _own_dir(home))
    res = _by_view(_run(_own_only_plan(home), c))["own"]
    assert res.ok is False and res.reason == "dir_symlink", res
    assert os.listdir(target) == []  # not even the .gitignore went through the link


def test_v4_a_directory_that_is_a_file_or_an_own_db_that_is_not_regular_refuses(tmp_path):
    home, db, c = _home(tmp_path)
    (_own_dir(home)).write_text("a file where the directory goes")
    res = _by_view(_run(_own_only_plan(home), c))["own"]
    assert res.reason == "dir_not_directory"
    os.unlink(_own_dir(home))
    d = _own_dir(home)
    d.mkdir(mode=0o700)
    os.chmod(d, 0o700)
    (d / "elsewhere").write_bytes(b"x")
    os.symlink(d / "elsewhere", d / "own.db")
    res = _by_view(_run(_own_only_plan(home), c))["own"]
    assert res.reason == "dest_not_regular"
    assert (d / "elsewhere").read_bytes() == b"x"


def test_v4_a_wrong_file_mode_refuses_by_name_and_keeps_the_old_own_db(tmp_path, monkeypatch):
    home, db, c = _home(tmp_path)
    plan, pub, own, latest, before = _seed_own_and_latest(tmp_path, home, c)
    real = os.fchmod
    monkeypatch.setattr(os, "fchmod", lambda fd, mode: real(fd, 0o644))
    res = _by_view(_run(_own_only_from(plan), c))["own"]
    assert res.ok is False and res.reason == "staged_wrong_mode", res
    monkeypatch.undo()
    assert (own.read_bytes(), latest.read_bytes()) == before
    assert [n for n in os.listdir(_own_dir(home)) if "publish-tmp" in n] == []


def test_v4_a_config_that_puts_own_into_the_shared_directory_refuses_by_name(tmp_path, caplog):
    home, db, c = _home(tmp_path)
    shared_dir = str(_own_dir(home))
    os.mkdir(shared_dir, 0o750)
    os.chmod(shared_dir, 0o750)
    plan = _plan(home, _shared_block(shared_dir))  # the shared directory IS snapshots/
    assert plan.own is False and plan.own_state == "off_isolation_refused"
    assert plan.off_reason.startswith("own_not_isolated")
    for n, make in enumerate((lambda pub: {"own_dir": pub},  # own_dir = the shared directory
                              lambda pub: {"own_reader_group": MY_GROUP},
                              lambda pub: {"own_dir": str(tmp_path / "somewhere-else")})):
        pub = _mkdir(tmp_path, name=f"p{n}")
        extra = make(pub)
        plan = _plan(home, _shared_block(pub, **extra))
        assert plan.own is False and plan.own_state == "off_isolation_refused", extra
        assert plan.off_reason.startswith("own_not_isolated"), extra
        assert plan.shared is not None  # the shared view keeps its own configuration
    assert "own_not_isolated" in sp.REASONS and "own_not_isolated" in views.VIEW_REASONS
    # and at the primitive: own's spec refuses a group outright
    d = _own_dir(home)
    os.chmod(d, 0o700)
    cfg = sp.PublishConfig(enabled=True, dir=str(d), reader_group=MY_GROUP, view="own")
    res = sp.check_destination(cfg, sp.OWN_DEST)
    assert res.ok is False and res.reason == "own_not_isolated"
    # through the owner: logged by name
    _set_config(home, _shared_block(shared_dir))
    owner = eo.EngramdOwner(home)
    with caplog.at_level(logging.INFO, logger="engramd_owner"):
        owner._publish_configure()
    assert "own_not_isolated" in "\n".join(r.getMessage() for r in caplog.records)


def test_v4_own_never_goes_through_the_shared_spec(tmp_path, monkeypatch):
    """The own file is written under OWN_DEST: a shared-spec publish into snapshots/ would be 0750
    and group-checked; assert the spec the views module hands publish() for each view."""
    home, db, c = _home(tmp_path)
    plan, pub = _full_plan(tmp_path, home, own_view=True, view="narrow")
    seen = []
    real = sp.publish

    def spy(cfg, writer, spec=sp.SHARED_DEST):
        seen.append((cfg.dir, spec))
        return real(cfg, writer, spec)

    monkeypatch.setattr(views.sp, "publish", spy)
    _run(plan, c)
    got = {d: s for d, s in seen}
    assert got[str(_own_dir(home))] is sp.OWN_DEST
    assert got[pub] is sp.SHARED_DEST


# --- V5: the backup exclusion ---------------------------------------------------------------


def _git(args, cwd):
    env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null",
               GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "-c", "commit.gpgsign=false", *args], cwd=cwd, env=env,
                          capture_output=True, text=True, check=False)


def test_v5_gitignore_is_written_and_git_ignores_own_db(tmp_path):
    home, db, c = _home(tmp_path)
    repo = tmp_path / "git-home"
    repo.mkdir()
    assert _git(["init", "-q"], repo).returncode == 0
    plan = views.plan_from_home(repo)
    res = _by_view(_run(plan, c))["own"]
    assert res.ok, res
    gi = repo / "snapshots" / ".gitignore"
    assert gi.read_text().splitlines() == ["*", "!.gitignore"]
    # before the ignore file itself is committed it is the only thing git sees
    st = _git(["status", "--porcelain", "--untracked-files=all"], repo).stdout.split()
    assert st == ["??", "snapshots/.gitignore"], st
    assert _git(["add", "snapshots/.gitignore"], repo).returncode == 0
    assert _git(["commit", "-q", "-m", "ignore"], repo).returncode == 0
    res = _by_view(_run(plan, c))["own"]  # a second publish rewrites own.db
    assert res.ok
    out = _git(["status", "--porcelain", "--untracked-files=all"], repo)
    assert out.returncode == 0 and out.stdout == "", out.stdout
    chk = _git(["check-ignore", "-v", str(repo / "snapshots" / "own.db")], repo)
    assert chk.returncode == 0, chk
    assert "snapshots/.gitignore" in chk.stdout


def test_v5_a_gitignore_with_other_content_is_rewritten_and_a_non_regular_one_refuses(tmp_path):
    home, db, c = _home(tmp_path)
    d = _own_dir(home)
    d.mkdir(mode=0o700)
    os.chmod(d, 0o700)
    (d / ".gitignore").write_text("something-else\n")
    res = _by_view(_run(_own_only_plan(home), c))["own"]
    assert res.ok and (d / ".gitignore").read_text().splitlines() == ["*", "!.gitignore"]
    os.unlink(d / ".gitignore")
    (d / "target").write_text("x")
    os.symlink(d / "target", d / ".gitignore")
    res = _by_view(_run(_own_only_plan(home), c))["own"]
    assert res.ok is False and res.reason == "gitignore_failed", res
    assert (d / "target").read_text() == "x"


def test_v5_a_hard_linked_gitignore_refuses_and_the_other_link_is_untouched(tmp_path):
    home, db, c = _home(tmp_path)
    d = _own_dir(home)
    d.mkdir(mode=0o700)
    os.chmod(d, 0o700)
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me\n")
    os.link(outside, d / ".gitignore")
    res = _by_view(_run(_own_only_plan(home), c))["own"]
    assert res.ok is False and res.reason == "gitignore_failed", res
    assert "hard link" in res.detail, res
    assert outside.read_text() == "keep me\n"


def test_v5_the_docstring_names_both_consumers_and_the_projection_rule():
    doc = views.__doc__.lower()
    assert "reader" in doc and "backup" in doc and "skips" in doc
    assert "derived projection" in doc and "rebuildable in one pass" in doc
    assert "never a store" in doc


# --- V6: the shared full view's canary ------------------------------------------------------


def _plant_canary(c):
    carried = views.SHARED_FULL_ALLOWLIST
    planted = []
    for table in ("nodes", "edges", "cascade_markers", "edit_history", "diagnostic_history"):
        for _cid, name, ctype, _nn, _d, pk in [tuple(r) for r in
                                               c.execute(f"PRAGMA table_info({table})")]:
            if (table, name) in carried or pk:
                continue
            if ctype.upper() not in ("TEXT", "BLOB", "") and name not in FORBIDDEN_IN_SHARED:
                continue  # a numeric column the decision does not name: no text channel to test
            if name == "metadata":
                val = json.dumps({"k": CANARY, "reasoning_type": CANARY, "source_class": CANARY,
                                  "special_moments": [{"description": CANARY}]})
            elif name == "metrics":
                val = json.dumps({"health_score": 55, "structure": {"total_current": 9},
                                  "note": CANARY})
            elif ctype.upper() == "BLOB" or name == "embedding":
                val = CANARY.encode()
            else:
                val = CANARY
            try:
                if isinstance(val, str) and val == CANARY:  # unique per row: UNIQUE(node_id, event)
                    c.execute(f'UPDATE {table} SET "{name}" = ? || rowid', (val,))
                else:
                    c.execute(f'UPDATE {table} SET "{name}" = ?', (val,))
                planted.append((table, name))
            except sqlite3.IntegrityError:
                continue  # an enum-checked column (a CHECK) cannot hold free text: nothing to leak
    c.commit()
    return planted


def _assert_full_file_matches_allowlist(path):
    got, extra = _schema_of(path)
    assert extra == []
    names = set(got)
    carried_tables = {t for t, _ in views.SHARED_FULL_ALLOWLIST}
    # slice 5b: the stats panel tables exist only when the seat's event-log index was readable, so a seat
    # with none carries the state tables alone (the stats cells pin the panel tables)
    expected = carried_tables | set(views.FULL_AGGREGATE_TABLES) | {"snapshot_meta"}
    panels = set(sx.SHARED_DATA_TABLES)
    assert expected - panels <= names <= expected, names
    for table, cols in got.items():
        colnames = [n for n, _ in cols]
        assert not set(colnames) & FORBIDDEN_IN_SHARED, (table, colnames)
        if table in carried_tables:
            allowed = {c for t, c in views.SHARED_FULL_ALLOWLIST if t == table}
            assert set(colnames) <= allowed, (table, set(colnames) - allowed)
        elif table == "snapshot_meta":
            assert tuple(colnames) == views.FULL_META_COLUMNS
        else:
            want = nr.NARROW_SCHEMA.get(table) or sx.panel_schema("full")[table]
            assert tuple(cols) == tuple(want), table


def test_v6_canary_planted_in_every_column_the_shared_view_must_not_carry_is_absent(tmp_path):
    home, db, c = _home(tmp_path)
    planted = set(_plant_canary(c))
    # the control: every column the decision keeps out really holds the marker in the store
    must = {(t, col) for t in ("nodes",) for col in FORBIDDEN_IN_SHARED
            if col in {r[1] for r in c.execute("PRAGMA table_info(nodes)")}}
    assert must <= planted, must - planted
    assert {("edit_history", "action"), ("diagnostic_history", "metrics"),
            ("cascade_markers", "cascade_event")} <= planted
    assert c.execute("SELECT COUNT(*) FROM nodes WHERE metadata LIKE ?",
                     (f"%{CANARY}%",)).fetchone()[0] > 0
    plan, pub = _full_plan(tmp_path, home)
    res = _by_view(_run(plan, c))["full"]
    assert res.ok, res
    data = _bytes(res.path)
    assert CANARY.encode() not in data
    assert b"CNRY" not in data
    _assert_full_file_matches_allowlist(res.path)
    assert res.path == str(Path(pub) / "latest.db")
    assert _mode(res.path) == 0o640


def test_v6_what_the_decision_carries_is_pinned_present(tmp_path):
    home, db, c = _home(tmp_path)
    c.execute("UPDATE nodes SET claim = 'claim for ' || id")
    c.commit()
    plan, pub = _full_plan(tmp_path, home)
    res = _by_view(_run(plan, c))["full"]
    assert res.ok
    ids = [r["id"] for r in _rows(res.path, "nodes")]
    claims = {r["id"]: r["claim"] for r in _rows(res.path, "nodes")}
    assert len(ids) == c.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
    assert all(claims[i] == "claim for " + i for i in ids)
    assert b"claim for n001" in _bytes(res.path)
    # edges and markers: structural columns carried
    assert len(_rows(res.path, "edges")) == c.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
    mk = _rows(res.path, "cascade_markers")
    assert {"node_id", "root_node", "root_op", "status", "created_at"} == set(mk[0])


def test_v6_a_column_added_to_nodes_later_is_unpublished_until_listed(tmp_path):
    home, db, c = _home(tmp_path)
    c.execute("ALTER TABLE nodes ADD COLUMN zz_later TEXT")
    c.execute("UPDATE nodes SET zz_later = ?", (CANARY,))
    c.commit()
    plan, pub = _full_plan(tmp_path, home)
    res = _by_view(_run(plan, c))["full"]
    assert res.ok
    assert "zz_later" not in _cols(res.path, "nodes")
    assert CANARY.encode() not in _bytes(res.path)


def test_v6_the_aggregates_are_the_narrow_views_numbers(tmp_path):
    home, db, c = _home(tmp_path)
    plan, pub = _full_plan(tmp_path, home)
    res = _by_view(_run(plan, c))["full"]
    ref = str(tmp_path / "narrow-ref.db")
    nr.write_narrow(c, ref, now=NOW)
    for table in views.FULL_AGGREGATE_TABLES:
        if table in sx.SHARED_DATA_TABLES:
            continue  # panels: no event-log index on this seat, so none (the stats cells pin them)
        assert _rows(res.path, table) == _rows(ref, table), table
    meta = _rows(res.path, "snapshot_meta")
    assert len(meta) == 1 and meta[0]["view"] == "full"
    assert meta[0]["schema_version"] == views.FULL_SCHEMA_VERSION
    assert meta[0]["built_at"] == NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert meta[0]["interval_minutes"] == 15


def test_v6_view_full_publishes_the_full_file_as_latest_db_and_no_narrow_file(tmp_path):
    home, db, c = _home(tmp_path)
    plan, pub = _full_plan(tmp_path, home)
    results = _run(plan, c)
    assert [r.view for r in results] == ["full"]
    assert sorted(os.listdir(pub)) == ["latest.db"]
    assert _rows(str(Path(pub) / "latest.db"), "snapshot_meta")[0]["view"] == "full"


def test_v6_the_first_shared_full_publish_says_in_words_what_it_carries(tmp_path, caplog):
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    _set_config(home, _shared_block(pub, view="full", own_view=False))
    owner = eo.EngramdOwner(home)
    owner._owner_conn = conn = track(sqlite3.connect(db, check_same_thread=False))
    conn.set_authorizer(eo._owner_internal_authorizer)
    owner._publish_clock = lambda: 1000.0
    assert owner._publish_configure() is True
    with caplog.at_level(logging.INFO, logger="engramd_owner"):
        assert owner._publish_tick() == "published"
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "claim" in text and "quoted_text" in text and "not" in text
    assert "full" in text and "first" in text.lower()
    conn.close()


def test_v6_the_full_disclosure_line_names_every_carried_column_and_table_and_no_forbidden_one():
    """#5155 item 1: the line is built from the module's own rows, so it cannot drift from the
    allow-list: every carried (table, column) and every aggregate table is named in what the file
    carries, and no forbidden column name is named there (only in the 'does not carry' sentence)."""
    line = views.first_publish_message("full", "/p/latest.db", "/h")
    carries, sep, rest = line.partition("It does not carry")
    assert sep, line  # the 'does not carry' sentence stays
    # per table: the line's "for each X: a, b, c" groups, each listing exactly that table's carried
    # columns (a substring test would pass a dropped `status` or `id`, or one table's columns
    # filed under another)
    labels = {"nodes": "each node", "edges": "each edge", "cascade_markers": "each cascade marker"}
    expected: dict = {}
    for row in views._FULL_ROWS:
        expected.setdefault(labels[row.table], []).append(row.column)
    groups = re.findall(r"for (each [a-z ]+?): ([^;]*)", carries)
    assert [(label, cols.split(", ")) for label, cols in groups] == list(expected.items()), line
    flat = [c for cols in expected.values() for c in cols]
    assert sorted(flat) == sorted(column for _, column in views.SHARED_FULL_ALLOWLIST)
    for table in views.FULL_AGGREGATE_TABLES:
        assert table in carries, (table, line)
    for name in FORBIDDEN_IN_SHARED:
        assert name not in carries, (name, line)
    for name in ("quoted_text", "interpretation", "trust_tier", "metadata", "feeling field"):
        assert name in rest, (name, line)  # the 'does not carry' sentence is kept


def test_v6_the_full_disclosure_line_follows_the_rows_when_one_is_added(monkeypatch):
    extra = views.Row("nodes", "zz_new_col", "graph: test")
    monkeypatch.setattr(views, "_FULL_ROWS", views._FULL_ROWS + (extra,))
    assert "zz_new_col" in views.first_publish_message("full", "/p/latest.db", "/h")


def _first_flags(home, c, pub, view):
    """Publish `view` into `pub` for this seat (config rewritten each time); -> the shared view's result."""
    _set_config(home, _shared_block(pub, view=view, own_view=False))
    plan = views.plan_from_home(Path(home))
    (res,) = _run(plan, c)
    assert res.ok, res
    return res


def test_v6_a_seat_that_published_narrow_and_switches_to_full_still_gets_the_first_full_line(tmp_path):
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    assert _first_flags(home, c, pub, "narrow").first is True  # the file is new
    assert _first_flags(home, c, pub, "full").first is True    # same file name, different view


def test_v6_full_then_full_again_is_not_first_the_second_time(tmp_path):
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    assert _first_flags(home, c, pub, "full").first is True
    assert _first_flags(home, c, pub, "full").first is False


def test_v6_full_narrow_full_is_first_again_on_the_second_switch_to_full(tmp_path):
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    assert _first_flags(home, c, pub, "full").first is True
    assert _first_flags(home, c, pub, "narrow").first is True
    assert _first_flags(home, c, pub, "full").first is True


def test_v6_an_existing_file_that_is_not_a_readable_snapshot_counts_as_a_different_view(tmp_path):
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    assert _first_flags(home, c, pub, "full").first is True
    (Path(pub) / "latest.db").write_bytes(b"not a database at all")
    os.chmod(Path(pub) / "latest.db", 0o640)
    assert _first_flags(home, c, pub, "full").first is True


def test_v6_reading_an_existing_wal_mode_file_leaves_no_sidecar_beside_latest_db(tmp_path):
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    latest = Path(pub) / "latest.db"
    w = track(sqlite3.connect(latest))
    w.execute("PRAGMA journal_mode=WAL")
    w.execute("CREATE TABLE snapshot_meta(view TEXT, schema_version INTEGER)")
    w.execute("INSERT INTO snapshot_meta VALUES ('full', ?)", (views.FULL_SCHEMA_VERSION,))
    w.commit()
    w.close()
    for suffix in ("-wal", "-shm"):  # only latest.db itself may exist before the publish
        Path(str(latest) + suffix).unlink(missing_ok=True)
    os.chmod(latest, 0o640)
    assert sorted(n for n in os.listdir(pub) if n.startswith("latest.db")) == ["latest.db"]
    assert _first_flags(home, c, pub, "full").first is False  # the view was read: the same view
    assert sorted(n for n in os.listdir(pub) if n.startswith("latest.db")) == ["latest.db"]


def test_v6_the_owner_logs_the_full_line_on_a_narrow_to_full_switch(tmp_path, caplog):
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    assert _first_flags(home, c, pub, "narrow").ok
    _set_config(home, _shared_block(pub, view="full", own_view=False))
    owner = eo.EngramdOwner(home)
    owner._owner_conn = conn = track(sqlite3.connect(db, check_same_thread=False))
    conn.set_authorizer(eo._owner_internal_authorizer)
    owner._publish_clock = lambda: 1000.0
    assert owner._publish_configure() is True
    with caplog.at_level(logging.INFO, logger="engramd_owner"):
        assert owner._publish_tick() == "published"
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "first shared full view" in text and "quoted_text" in text
    conn.close()


def _set_published_version(path, version):
    """Rewrite the schema version a published file names (a file an earlier release wrote)."""
    mode = stat.S_IMODE(os.stat(path).st_mode)
    os.chmod(path, 0o600)
    w = track(sqlite3.connect(path))
    w.execute("UPDATE snapshot_meta SET schema_version = ?", (version,))
    w.commit()
    w.close()
    os.chmod(path, mode)


def test_v6_a_seat_publishing_full_on_an_older_schema_gets_the_first_line_again_on_upgrade(tmp_path):
    """The upgrade adds tables (the stats ones) under an opt-in given for the older ones: the line
    is decided on (view, schema version), not on the view alone."""
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    res = _first_flags(home, c, pub, "full")
    assert res.first is True
    _set_published_version(res.path, views.FULL_SCHEMA_VERSION - 1)  # an older full file is on disk
    assert _first_flags(home, c, pub, "full").first is True      # the upgrade publish: line due
    assert _first_flags(home, c, pub, "full").first is False     # the file now names this version
    _set_published_version(res.path, views.FULL_SCHEMA_VERSION + 1)  # a newer file: not an upgrade
    assert _first_flags(home, c, pub, "full").first is False


def test_v6_an_existing_file_with_no_readable_schema_version_counts_as_older(tmp_path):
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    res = _first_flags(home, c, pub, "full")
    mode = stat.S_IMODE(os.stat(res.path).st_mode)
    os.chmod(res.path, 0o600)
    w = track(sqlite3.connect(res.path))
    w.execute("UPDATE snapshot_meta SET schema_version = NULL")
    w.commit()
    w.close()
    os.chmod(res.path, mode)
    assert _first_flags(home, c, pub, "full").first is True


def _plant_untyped_meta(path, view, version):
    """Replace `snapshot_meta` in a published file with one whose columns carry no type, so the
    stored value keeps its own storage class (an INTEGER column would turn '2' and 2.0 into 2)."""
    mode = stat.S_IMODE(os.stat(path).st_mode)
    os.chmod(path, 0o600)
    w = track(sqlite3.connect(path))
    w.execute("DROP TABLE snapshot_meta")
    w.execute("CREATE TABLE snapshot_meta(view, schema_version)")
    w.execute("INSERT INTO snapshot_meta VALUES (?, ?)", (view, version))
    w.commit()
    w.close()
    os.chmod(path, mode)


@pytest.mark.parametrize("stored", ["2", "abc", 2.0, 1.5, b"2"], ids=repr)
def test_v6_a_schema_version_that_is_not_an_integer_reads_as_none_and_counts_as_older(
        tmp_path, stored):
    """A file may name its version as TEXT, a REAL or a BLOB (SQLite never returns a bool). Such a
    value reads as no version, so the publish is first and nothing is compared with it."""
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    res = _first_flags(home, c, pub, "full")
    assert views._existing_meta(res.path) == ("full", views.FULL_SCHEMA_VERSION)  # control
    _plant_untyped_meta(res.path, "full", stored)
    assert views._existing_meta(res.path) == ("full", None)
    assert _first_flags(home, c, pub, "full").first is True  # no TypeError out of the comparison
    assert _first_flags(home, c, pub, "full").first is False  # the republish names its version


@pytest.mark.parametrize("stored", [None, 7, b"full"], ids=repr)
def test_v6_a_view_name_that_is_not_text_is_an_unreadable_file(tmp_path, stored):
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    res = _first_flags(home, c, pub, "full")
    _plant_untyped_meta(res.path, stored, views.FULL_SCHEMA_VERSION)
    assert views._existing_meta(res.path) == ("", None)
    assert _first_flags(home, c, pub, "full").first is True


def test_v6_the_owner_logs_the_full_line_on_a_schema_upgrade_and_not_on_a_republish(tmp_path, caplog):
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    res = _first_flags(home, c, pub, "full")
    _set_published_version(res.path, views.FULL_SCHEMA_VERSION - 1)
    _set_config(home, _shared_block(pub, view="full", own_view=False))
    owner = eo.EngramdOwner(home)
    owner._owner_conn = conn = track(sqlite3.connect(db, check_same_thread=False))
    conn.set_authorizer(eo._owner_internal_authorizer)
    owner._publish_clock = lambda: 1000.0
    assert owner._publish_configure() is True
    with caplog.at_level(logging.INFO, logger="engramd_owner"):
        assert owner._publish_tick() == "published"
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "first shared full view" in text, text      # the older file was replaced: the line fires
    caplog.clear()
    owner._publish_clock = lambda: 5000.0
    with caplog.at_level(logging.INFO, logger="engramd_owner"):
        assert owner._publish_tick() == "published"
    assert "first shared full view" not in "\n".join(r.getMessage() for r in caplog.records)
    conn.close()


def test_v6_the_own_view_upgrade_is_first_again_and_narrow_has_a_flag_but_no_line(tmp_path):
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    narrow = _first_flags(home, c, pub, "narrow")
    assert narrow.first is True
    assert views.first_publish_message("narrow", narrow.path, home) is None  # narrow has no disclosure line
    _set_published_version(narrow.path, nr.SCHEMA_VERSION - 1)
    assert _first_flags(home, c, pub, "narrow").first is True   # flagged, still nothing to say
    assert _first_flags(home, c, pub, "narrow").first is False
    own = _by_view(_run(_own_only_plan(home), c))["own"]
    assert own.ok and own.first is True
    _set_published_version(own.path, views.OWN_SCHEMA_VERSION - 1)
    own2 = _by_view(_run(_own_only_plan(home), c))["own"]
    assert own2.ok and own2.first is True
    assert _by_view(_run(_own_only_plan(home), c))["own"].first is False


def test_v6_the_full_line_says_what_the_stats_tables_are():
    line = views.first_publish_message("full", "/p/latest.db", "/h")
    assert "event-log counts by hook name and tool name" in line, line
    assert "error counts by name" in line, line


# --- V7: the own view -----------------------------------------------------------------------


def test_v7_every_own_allowlist_column_is_in_the_file_and_values_are_the_stores(tmp_path):
    home, db, c = _home(tmp_path)
    res = _by_view(_run(_own_only_plan(home), c))["own"]
    assert res.ok
    for table in ("nodes", "edges", "cascade_markers"):
        want = {col for t, col in views.OWN_ALLOWLIST - KNOWN_ABSENT_OPTIONAL if t == table}
        assert want <= set(_cols(res.path, table)), (table, want - set(_cols(res.path, table)))
    src = {r["id"]: dict(r) for r in c.execute("SELECT * FROM nodes")}
    got = {r["id"]: r for r in _rows(res.path, "nodes")}
    assert set(got) == set(src)
    for nid, row in got.items():
        for col in ("claim", "metadata", "trust_tier", "quoted_text", "interpretation",
                    "reported_state", "trigger_text", "recall_summary", "recall_keywords",
                    "confidence", "is_current", "status"):
            assert row[col] == src[nid][col], (nid, col)
        assert row["has_embedding"] == (1 if src[nid]["embedding"] is not None else 0)


def test_v7_a_column_no_page_reads_is_absent_from_the_file(tmp_path):
    home, db, c = _home(tmp_path)
    c.execute("ALTER TABLE nodes ADD COLUMN zz_unlisted TEXT")
    c.execute("UPDATE nodes SET zz_unlisted = ?", ("ZZ-UNLISTED-MARK",))
    c.commit()
    res = _by_view(_run(_own_only_plan(home), c))["own"]
    assert res.ok
    assert "zz_unlisted" not in _cols(res.path, "nodes")
    assert b"ZZ-UNLISTED-MARK" not in _bytes(res.path)


def test_v7_no_embedding_blob_no_fts_no_raw_history_rows(tmp_path):
    home, db, c = _home(tmp_path)
    c.execute("UPDATE nodes SET embedding = ?", (b"EMB-BLOB-MARK" * 4,))
    c.execute("UPDATE edit_history SET details = ?", ("HIST-DETAIL-MARK",))
    c.commit()
    res = _by_view(_run(_own_only_plan(home), c))["own"]
    assert res.ok
    got, extra = _schema_of(res.path)
    assert extra == []
    assert set(got) == {"nodes", "edges", "cascade_markers", "edit_counts", "health_trend",
                        "snapshot_meta", "stats_state", "stats_window"}  # no index: the named state only
    assert "embedding" not in [n for n, _ in got["nodes"]]
    data = _bytes(res.path)
    assert b"EMB-BLOB-MARK" not in data and b"HIST-DETAIL-MARK" not in data
    for suffix in ("-wal", "-shm", "-journal"):
        assert not os.path.lexists(res.path + suffix)


def test_v7_the_history_aggregates_are_the_narrow_views_numbers_and_meta_says_projection(tmp_path):
    home, db, c = _home(tmp_path)
    res = _by_view(_run(_own_only_plan(home), c))["own"]
    ref = str(tmp_path / "narrow-ref.db")
    nr.write_narrow(c, ref, now=NOW)
    for table in ("edit_counts", "health_trend"):
        assert _rows(res.path, table) == _rows(ref, table), table
    meta = _rows(res.path, "snapshot_meta")
    assert len(meta) == 1
    assert meta[0]["view"] == "own"
    assert meta[0]["schema_version"] == views.OWN_SCHEMA_VERSION
    assert "derived projection" in meta[0]["note"]
    assert "rebuildable in one pass" in meta[0]["note"]
    assert "not a store" in meta[0]["note"]


def test_v7_the_authorizer_is_gone_after_a_build_of_either_view(tmp_path):
    home, db, c = _home(tmp_path)
    plan, pub = _full_plan(tmp_path, home, own_view=True)
    assert all(r.ok for r in _run(plan, c))
    # the full authorizer would deny this read, the own one the embedding read: both are gone
    assert c.execute("SELECT trust_tier, embedding FROM nodes LIMIT 1").fetchone() is not None
    assert c.in_transaction is False


def test_v7_a_build_started_inside_a_transaction_refuses_and_leaves_it_alone(tmp_path):
    home, db, c = _home(tmp_path)
    c.execute("BEGIN")
    c.execute("UPDATE nodes SET claim = claim WHERE id = 'n001'")
    res = _run(_own_only_plan(home), c)
    assert [r.ok for r in res] == [False]
    assert res[0].reason == "build_error"
    assert c.in_transaction is True
    c.rollback()


# --- V8: one read snapshot ------------------------------------------------------------------


def test_v8_a_write_between_the_two_builds_cannot_make_the_files_disagree(tmp_path, monkeypatch):
    home, db, c = _home(tmp_path)
    plan, pub = _full_plan(tmp_path, home, own_view=True)
    injected = []

    def inject():
        w = sqlite3.connect(db, timeout=0.5)
        try:
            _insert(w, "nodes", id="n_inject_999", type="lesson", created_at="2026-12-09T11:00:00Z",
                    confidence=0.5, is_current=1, status="active", claim="injected claim")
            w.commit()
            injected.append(1)
        finally:
            w.close()

    monkeypatch.setattr(views, "_between_extractions", inject)
    res = _by_view(_run(plan, c))
    assert injected == [1], "the write must have landed between the two builds"
    assert res["full"].ok and res["own"].ok
    full_ids = {r["id"] for r in _rows(res["full"].path, "nodes")}
    own_ids = {r["id"] for r in _rows(res["own"].path, "nodes")}
    assert full_ids == own_ids
    assert "n_inject_999" not in full_ids  # both saw the one snapshot taken before the write
    # control: the injection is real; the next publish (a new snapshot) sees it
    monkeypatch.setattr(views, "_between_extractions", lambda: None)
    res = _by_view(_run(plan, c))
    assert "n_inject_999" in {r["id"] for r in _rows(res["own"].path, "nodes")}
    assert "n_inject_999" in {r["id"] for r in _rows(res["full"].path, "nodes")}


# --- V9: independent failures ---------------------------------------------------------------


def _boom(*a, **k):
    raise RuntimeError("boom")


def test_v9_a_failure_in_the_own_view_leaves_the_shared_file_published_and_intact(
        tmp_path, monkeypatch):
    home, db, c = _home(tmp_path)
    plan, pub = _full_plan(tmp_path, home, own_view=True)
    monkeypatch.setattr(views, "_extract_own", _boom)
    res = _by_view(_run(plan, c))
    assert res["own"].ok is False and res["own"].reason == "build_error"
    assert "boom" in res["own"].detail
    assert res["full"].ok is True
    assert _rows(str(Path(pub) / "latest.db"), "snapshot_meta")[0]["view"] == "full"
    assert not (_own_dir(home) / "own.db").exists()


def test_v9_a_failure_in_the_shared_view_leaves_own_db_published_and_the_old_latest_intact(
        tmp_path, monkeypatch):
    home, db, c = _home(tmp_path)
    plan, pub, own, latest, before = _seed_own_and_latest(tmp_path, home, c)
    monkeypatch.setattr(nr, "_extract", _boom)
    c.execute("UPDATE nodes SET claim = 'changed' WHERE id = 'n001'")
    c.commit()
    res = _by_view(_run(plan, c))
    assert res["narrow"].ok is False and res["narrow"].reason == "build_error"
    assert res["own"].ok is True
    assert latest.read_bytes() == before[1]
    assert own.read_bytes() != before[0]  # own was rebuilt
    assert _rows(str(own), "nodes")[0]["claim"] in ("changed",) or any(
        r["claim"] == "changed" for r in _rows(str(own), "nodes"))


def test_v9_a_destination_refusal_in_one_view_does_not_stop_the_other(tmp_path):
    home, db, c = _home(tmp_path)
    plan, pub = _full_plan(tmp_path, home, own_view=True)
    os.chmod(pub, 0o777)  # the shared directory is now wrong
    try:
        res = _by_view(_run(plan, c))
    finally:
        os.chmod(pub, 0o750)
    assert res["full"].ok is False and res["full"].reason == "dir_wrong_mode"
    assert res["own"].ok is True
    # and the reverse
    os.chmod(_own_dir(home), 0o755)
    try:
        res = _by_view(_run(plan, c))
    finally:
        os.chmod(_own_dir(home), 0o700)
    assert res["own"].ok is False and res["own"].reason == "dir_wrong_mode"
    assert res["full"].ok is True


def test_v9_through_the_owner_one_failed_view_is_logged_with_its_name(tmp_path, monkeypatch,
                                                                       caplog):
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    _set_config(home, _shared_block(pub, view="full"))
    monkeypatch.setattr(views, "_extract_own", _boom)
    owner = eo.EngramdOwner(home)
    owner._owner_conn = conn = track(sqlite3.connect(db, check_same_thread=False))
    conn.set_authorizer(eo._owner_internal_authorizer)
    owner._publish_clock = lambda: 1000.0
    assert owner._publish_configure() is True
    with caplog.at_level(logging.INFO, logger="engramd_owner"):
        out = owner._publish_tick()
    assert out == "build_error"
    assert (Path(pub) / "latest.db").exists()
    lines = [r.getMessage() for r in caplog.records if "build_error" in r.getMessage()]
    assert any("own" in m for m in lines), lines
    assert conn.in_transaction is False
    conn.close()


def test_v9_the_one_snapshot_is_one_transaction_under_the_owners_lock_discipline(tmp_path):
    """Both views are built from one BEGIN ... COMMIT (the progress handler is set once)."""
    home, db, c = _home(tmp_path)
    plan, pub = _full_plan(tmp_path, home, own_view=True)
    stmts = []

    class Spy:
        def __init__(self, conn):
            self._c = conn

        def execute(self, sql, *a):
            if sql.strip().upper() in ("BEGIN", "COMMIT", "ROLLBACK"):
                stmts.append(sql.strip().upper())
            return self._c.execute(sql, *a)

        def __getattr__(self, name):
            return getattr(self._c, name)

    assert all(r.ok for r in _run(plan, Spy(c)))
    assert stmts == ["BEGIN", "COMMIT"], stmts


# --- the old start condition ----------------------------------------------------------------


def test_the_publish_start_condition_is_the_switch_table_not_view_equals_narrow(tmp_path):
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    for block, expect in ((None, True), ({"enabled": False}, False),
                          (_shared_block(pub, view="full", own_view=False), True),
                          (_shared_block(pub, own_view=False), True),
                          ({"enabled": "no"}, False)):
        _set_config(home, block)
        owner = eo.EngramdOwner(home)
        assert owner._publish_configure() is expect, block


# --- V10: the read audit (an authorizer per view) -------------------------------------------


def _extractor_that_also_reads(real, sql):
    def extract(conn, now, cols):
        conn.execute(sql).fetchall()
        return real(conn, now, cols)
    return extract


@pytest.mark.parametrize("view,attr,sql", [
    ("full", "_extract_full", "SELECT quoted_text FROM nodes"),
    ("full", "_extract_full", "SELECT trust_tier FROM nodes"),
    ("full", "_extract_full", "SELECT recall_summary FROM nodes"),
    ("full", "_extract_full", "SELECT claim FROM nodes_fts"),
    ("own", "_extract_own", "SELECT details FROM edit_history"),
    ("own", "_extract_own", "SELECT claim FROM nodes_fts"),
    ("own", "_extract_own", "SELECT type FROM sqlite_master"),
])
def test_v10_a_read_outside_the_views_lists_is_denied_and_nothing_is_published(
        tmp_path, monkeypatch, view, attr, sql):
    home, db, c = _home(tmp_path)
    plan, pub = _full_plan(tmp_path, home, own_view=(view == "own"))
    monkeypatch.setattr(views, attr, _extractor_that_also_reads(getattr(views, attr), sql))
    res = _by_view(_run(plan, c))[view]
    assert res.ok is False and res.reason == "build_error", res
    assert "not authorized" in res.detail or "prohibited" in res.detail, res.detail
    target = Path(pub) / "latest.db" if view == "full" else _own_dir(home) / "own.db"
    assert not target.exists()
    assert c.in_transaction is False


def test_v10_the_two_views_authorizers_differ_by_their_lists():
    full = views._authorizer_for("full")
    own = views._authorizer_for("own")
    read = sqlite3.SQLITE_READ
    assert own(read, "nodes", "trust_tier", "main", None) == sqlite3.SQLITE_OK
    assert full(read, "nodes", "trust_tier", "main", None) == sqlite3.SQLITE_DENY
    assert full(read, "nodes", "claim", "main", None) == sqlite3.SQLITE_OK
    assert own(read, "nodes", "embedding", "main", None) == sqlite3.SQLITE_OK  # derived: the flag
    assert full(read, "nodes", "embedding", "main", None) == sqlite3.SQLITE_DENY
    # staging: only `main` (a TEMP or attached table of the same name is never admitted)
    assert own(read, "nodes", "claim", "temp", None) == sqlite3.SQLITE_DENY
    assert full(read, "nodes", "claim", None, None) == sqlite3.SQLITE_DENY
    assert full(sqlite3.SQLITE_INSERT, "nodes", None, "main", None) == sqlite3.SQLITE_DENY
    assert full(sqlite3.SQLITE_PRAGMA, "table_info", "nodes", None, None) == sqlite3.SQLITE_DENY


class _Proxy:
    def __init__(self, conn, sentinel):
        self._c = conn
        self.effective = sentinel

    def set_authorizer(self, cb):
        self._c.set_authorizer(cb)
        self.effective = cb

    def __getattr__(self, name):
        return getattr(self._c, name)


def _sentinel(action, a1, a2, db, src):
    return sqlite3.SQLITE_OK


@pytest.mark.parametrize("fail", [False, True])
def test_v10_the_callers_authorizer_is_restored_after_the_two_views_build(tmp_path, monkeypatch,
                                                                         fail):
    home, db, c = _home(tmp_path)
    plan, pub = _full_plan(tmp_path, home, own_view=True)
    if fail:
        monkeypatch.setattr(views, "_extract_own", _boom)
    prox = _Proxy(c, None)
    _run(plan, prox, restore_authorizer=_sentinel)
    assert prox.effective is _sentinel
    assert c.in_transaction is False


def test_v10_a_deadline_aborts_the_one_read_and_clears_the_handler(tmp_path):
    import time as _t
    home, db, c = _home(tmp_path)
    plan, pub = _full_plan(tmp_path, home, own_view=True)
    seen = []
    real = c.set_progress_handler

    class P(_Proxy):
        def set_progress_handler(self, cb, n):
            seen.append((cb, n))
            return real(cb, n)

    prox = P(c, None)
    res = _run(plan, prox, deadline=_t.monotonic() - 1)
    assert [r.ok for r in res] == [False, False]
    assert all(r.reason == "build_error" for r in res)
    assert seen and seen[0][0] is not None and seen[-1] == (None, 0)
    assert not (Path(pub) / "latest.db").exists()
    assert not (_own_dir(home) / "own.db").exists()


# --- V11: the publish thread now runs on every seat by default ---------------------------------


def test_v11_the_build_releases_the_lock_it_acquired_even_if_the_attribute_is_swapped(
        tmp_path, monkeypatch):
    """A test (or a caller) that swaps `_owner_lock` while a build runs must not leave the
    original lock held: the build captures the object it acquires."""
    import threading

    class Tripwire:
        def __getattr__(self, name):
            raise AssertionError(f"touched .{name}")

    home, db, c = _home(tmp_path)
    owner = eo.EngramdOwner(home)
    owner._owner_conn = conn = track(sqlite3.connect(db, check_same_thread=False))
    original = owner._owner_lock

    real = views.read_publish

    def swapping(prep, conn_, restore_authorizer=None):
        owner._owner_lock = Tripwire()  # while the lock is held: the store read
        return real(prep, conn_, restore_authorizer)

    monkeypatch.setattr(views, "read_publish", swapping)
    assert owner._publish_configure() is True
    outcome = owner._publish_build(owner._publish_cfg)
    assert outcome[0] == "published"
    owner._owner_lock = original
    assert isinstance(original, type(threading.Lock())) or hasattr(original, "acquire")
    assert original.acquire(blocking=False), "the original lock was never released"
    original.release()
    conn.close()


# --- #5155 item 3: guards no cell pinned ------------------------------------------------------


def _age(path, seconds=7200):
    old = os.stat(path).st_mtime - seconds
    os.utime(path, (old, old))


def test_5155_the_stale_staged_sweep_of_each_view_removes_only_its_own_prefix(tmp_path):
    """Each directory holds an old `.own.db.*` and an old `.latest.db.*` staged file. The own
    view's sweep removes only the first kind and the shared view's only the second: a sweep that
    used the other view's name would leave a full-size temporary copy behind after a crash (or
    delete the neighbour's)."""
    home, db, c = _home(tmp_path)
    plan, pub = _full_plan(tmp_path, home, own_view=True, view="narrow")
    own_dir = _own_dir(home)
    os.mkdir(own_dir, 0o700)
    os.chmod(own_dir, 0o700)
    names = {"own": ".own.db.stale1.publish-tmp", "shared": ".latest.db.stale1.publish-tmp"}
    for d in (own_dir, Path(pub)):
        for n in names.values():
            p = d / n
            p.write_bytes(b"old staged copy")
            os.chmod(p, 0o600)
            _age(p)
    res = _by_view(_run(plan, c))
    assert res["own"].ok and res["narrow"].ok, res
    assert sorted(n for n in os.listdir(own_dir) if "publish-tmp" in n) == [names["shared"]]
    assert sorted(n for n in os.listdir(pub) if "publish-tmp" in n) == [names["own"]]


def test_5155_each_views_staged_file_is_named_with_its_own_destinations_prefix(
        tmp_path, monkeypatch):
    """The sweep cell above pins which files each sweep removes; this one pins that each view STAGES
    under its own destination's prefix (`.own.db.*` for the own view, `.latest.db.*` for the shared
    one), observed while the writer runs. An own view staged under the shared prefix would be swept
    by the neighbour's sweep and its crash leftover would never be swept by its own."""
    home, db, c = _home(tmp_path)
    plan, pub = _full_plan(tmp_path, home, own_view=True, view="narrow")
    seen = []
    real = nr._write_file

    def spy(path, data, schema=None):
        seen.append((os.path.dirname(path), os.path.basename(path)))
        return real(path, data, schema) if schema is not None else real(path, data)

    monkeypatch.setattr(nr, "_write_file", spy)
    res = _by_view(_run(plan, c))
    assert res["own"].ok and res["narrow"].ok, res
    by_dir = {d: n for d, n in seen}
    assert len(seen) == 2 and set(by_dir) == {str(_own_dir(home)), pub}, seen
    assert by_dir[str(_own_dir(home))].startswith(".own.db.")
    assert by_dir[pub].startswith(".latest.db.")
    for _d, name in seen:
        assert name.endswith(".publish-tmp"), name


def test_5155_existing_view_of_a_symlink_to_a_real_snapshot_is_a_different_view(tmp_path):
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    assert _first_flags(home, c, pub, "full").ok
    real = Path(pub) / "latest.db"
    assert views._existing_view(str(real)) == "full"  # control: the real file reads
    link = Path(pub) / "link.db"
    os.symlink(real, link)
    assert views._existing_view(str(link)) == ""
    assert views._existing_view(str(Path(pub) / "absent.db")) is None


def _existing_view_in_child(path, limit=5):
    """`views._existing_view(path)` in a child process with a wall-clock limit; -> its repr. A read
    that does not return within `limit` seconds fails the cell, and `subprocess.run` kills the
    child, so nothing is left blocked or spinning."""
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import engram_snapshot_views as v; "
            "print(repr(v._existing_view(sys.argv[2])))")
    try:
        out = subprocess.run([sys.executable, "-B", "-c", code,
                              os.path.dirname(views.__file__), str(path)],
                             capture_output=True, text=True, timeout=limit)
    except subprocess.TimeoutExpired:
        pytest.fail(f"_existing_view did not return within {limit} s")
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


def test_5155_existing_view_of_a_fifo_returns_a_different_view_without_blocking(tmp_path):
    fifo = tmp_path / "fifo.db"
    os.mkfifo(fifo)
    assert _existing_view_in_child(fifo) == "''"


# --- #5155 item 4: the read opens by descriptor ------------------------------------------------


def _plant(path, view="full", extra_sql=()):
    """A small snapshot file (a `snapshot_meta` row naming `view`), mode 0640."""
    c = track(sqlite3.connect(path))
    c.execute("CREATE TABLE snapshot_meta(view TEXT, schema_version INTEGER)")
    c.execute("INSERT INTO snapshot_meta VALUES (?, ?)", (view, views.FULL_SCHEMA_VERSION))
    for sql in extra_sql:
        c.execute(sql)
    c.commit()
    c.close()
    os.chmod(path, 0o640)
    return str(path)


def test_5155_existing_view_reads_a_plain_file_the_control(tmp_path):
    assert views._existing_view(_plant(tmp_path / "a.db")) == "full"


def test_5155_existing_view_of_a_file_with_a_second_link_is_a_different_view(tmp_path):
    p = _plant(tmp_path / "a.db")
    os.link(p, tmp_path / "other-name.db")
    assert views._existing_view(p) == ""


def test_5155_existing_view_of_a_file_owned_by_another_uid_is_a_different_view(tmp_path, monkeypatch):
    p = _plant(tmp_path / "a.db")
    assert views._existing_view(p) == "full"
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(p).st_uid + 1)
    assert views._existing_view(p) == ""


def _fd_ledger(monkeypatch):
    """Record every descriptor `views` opens and closes through `os`; -> (opened, closed) lists."""
    opened, closed = [], []
    real_open, real_close = os.open, os.close

    def spy_open(*a, **k):
        fd = real_open(*a, **k)
        opened.append(fd)
        return fd

    def spy_close(fd):
        closed.append(fd)
        return real_close(fd)

    monkeypatch.setattr(views.os, "open", spy_open)
    monkeypatch.setattr(views.os, "close", spy_close)
    return opened, closed


def _fd_cases(tmp_path):
    """name -> (path, expected answer) for the success, refusal and SQLite-error paths."""
    good = _plant(tmp_path / "good.db")
    real = _plant(tmp_path / "real.db")
    link = tmp_path / "link.db"
    os.symlink(real, link)
    fifo = tmp_path / "fifo.db"
    os.mkfifo(fifo)
    two = _plant(tmp_path / "two.db")
    os.link(two, tmp_path / "two-other.db")
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"this is not a database" * 50)
    return {"success": (good, "full"), "symlink": (str(link), ""), "fifo": (str(fifo), ""),
            "second link": (two, ""), "not a database": (str(junk), "")}


def test_5155_existing_view_closes_the_descriptor_it_opened_on_every_path(tmp_path, monkeypatch):
    cases = _fd_cases(tmp_path)
    cases["other uid"] = (_plant(tmp_path / "uid.db"), "")
    cases["swapped path"] = (_plant(tmp_path / "swap.db"), "")
    for name, (path, want) in cases.items():
        with monkeypatch.context() as m:
            if name == "other uid":
                m.setattr(os, "geteuid", lambda: os.stat(path).st_uid + 1)
            if name == "swapped path":
                m.setattr(views, "_path_identity", lambda dest: None)
            opened, closed = _fd_ledger(m)
            assert views._existing_view(path) == want, name
        if name == "symlink":
            assert opened == [] and closed == [], name  # O_NOFOLLOW refused: no descriptor to close
        else:
            assert len(opened) == 1 and closed == opened, (name, opened, closed)


def test_5155_existing_view_in_a_loop_leaves_the_open_descriptor_count_where_it_was(tmp_path):
    cases = _fd_cases(tmp_path)
    fd_dir = "/dev/fd" if os.path.isdir("/dev/fd") else "/proc/self/fd"
    for path, _ in cases.values():
        views._existing_view(path)  # warm anything the first call opens once
    before = len(os.listdir(fd_dir))
    for _ in range(25):
        for path, _ in cases.values():
            views._existing_view(path)
    assert len(os.listdir(fd_dir)) == before


def _spy_connect(monkeypatch, before=None):
    """Replace `sqlite3.connect` as `views` sees it: record each call, run `before` first."""
    calls = []
    real = sqlite3.connect

    def spy(*a, **k):
        calls.append(a)
        if before is not None:
            before()
        return real(*a, **k)

    monkeypatch.setattr(views.sqlite3, "connect", spy)
    return calls


def test_5155_a_swap_between_the_fstat_and_the_read_is_a_different_view(tmp_path, monkeypatch):
    """The file at the path is replaced right after the descriptor is checked: the descriptor's
    identity no longer matches the path's, so nothing is opened with SQLite at all."""
    p = _plant(tmp_path / "a.db", "full")
    other = _plant(tmp_path / "b.db", "full")
    calls = _spy_connect(monkeypatch)
    real_fstat = os.fstat
    state = {"swapped": False}

    def swapping_fstat(fd):
        st = real_fstat(fd)
        if not state["swapped"] and stat.S_ISREG(st.st_mode) and st.st_size > 0:
            state["swapped"] = True
            os.replace(other, p)
        return st

    monkeypatch.setattr(os, "fstat", swapping_fstat)
    assert views._existing_view(p) == ""
    assert state["swapped"] is True
    assert calls == []


def test_5155_a_swap_during_the_read_is_a_different_view(tmp_path, monkeypatch):
    """The file is replaced after the first identity check and before SQLite opens the path: the
    read is thrown away although the new file answers 'full'."""
    p = _plant(tmp_path / "a.db", "full")
    other = _plant(tmp_path / "b.db", "full")
    calls = _spy_connect(monkeypatch, before=lambda: os.replace(other, p))
    assert views._existing_view(p) == ""
    assert len(calls) == 1  # the control: SQLite was reached, and the answer was still refused


# --- #5155 item 5: the snapshot_meta read is bounded -------------------------------------------


def test_5155_a_snapshot_meta_view_over_a_recursive_cte_that_never_ends_is_a_different_view(tmp_path):
    p = _plant(tmp_path / "a.db", extra_sql=(
        "DROP TABLE snapshot_meta",
        "CREATE VIEW snapshot_meta AS WITH RECURSIVE r(x) AS (SELECT 1 UNION ALL SELECT x + 1 "
        "FROM r) SELECT 'full' AS view, 2 AS schema_version FROM r WHERE x < 0",))
    started = time.monotonic()
    assert _existing_view_in_child(p, limit=5) == "''"
    assert time.monotonic() - started < 5


def test_5155_the_snapshot_meta_read_sets_trusted_schema_off_and_query_only_before_the_select(
        tmp_path, monkeypatch):
    p = _plant(tmp_path / "a.db")
    seen = []
    real = sqlite3.connect

    def tracing(*a, **k):
        conn = real(*a, **k)
        conn.set_trace_callback(seen.append)
        return conn

    monkeypatch.setattr(views.sqlite3, "connect", tracing)
    assert views._existing_view(p) == "full"
    lowered = [s.lower().replace(" ", "") for s in seen]
    select = next(i for i, s in enumerate(lowered) if "fromsnapshot_meta" in s)
    assert any(s == "pragmatrusted_schema=off" for s in lowered[:select]), seen
    assert any(s == "pragmaquery_only=on" for s in lowered[:select]), seen
