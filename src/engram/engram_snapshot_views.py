"""The own view and the shared full view (engram#5100, slice 5, owner side).

Two more files a seat's owner can publish, beside the narrow one (engram_snapshot_narrow), and the
rules that decide which of them a seat gets. Nothing here reads a page: the readers are converted
by a later slice. What is here is the writer.

    own     the seat's own full view, `<home>/snapshots/own.db`. On by default. Mode 0600 in a
            0700 directory, never in a shared directory, never with a reader group. Carries what
            the seat's own pages read today (`OWN_ALLOWLIST`), `metadata`, `trust_tier` and the
            feeling fields included, because its one reader is the seat's own account.
    full    the shared full view, published as the seat's `latest.db` when
            `snapshot_publish.view` is "full" (an opt-in). An ALLOW-list of (table, column)
            pairs (`SHARED_FULL_ALLOWLIST`), never a subtraction: a column added to `nodes` later
            is unpublished until someone lists it. It carries `claim` and the structural columns,
            and NEVER `trust_tier`, `metadata`, a feeling field, `quoted_text`, `interpretation`,
            `content_snippet`, `logical_chain`, `recall_summary` or `recall_keywords`.

What the files are. `own.db` is a derived projection of the seat's store, rebuildable in one pass,
and never a store: no code path opens anything under `snapshots/` as a store, because restoring it
as one would lose the embeddings, the full-text index and both history tables. Its two consumers
are named so that neither half is dropped: the READER opens it (read-only, by the seat's own
pages), the BACKUP skips it (the code that creates `snapshots/` writes a `.gitignore` inside it
holding `*` and `!.gitignore`, so the exclusion lives with the thing it excludes).

The switch (`plan_from_home`):

    no `snapshot_publish` block      own on, shared off
    `enabled: false`                 everything off
    `enabled: true`                  own on unless `own_view: false`; shared as configured
                                     (`view` "narrow" or "full")
    a block that is present but      own OFF and shared off, the config's own reason
    invalid (`config_invalid`)       (`config_invalid` / `config_unreadable`) logged and kept in
                                     the plan, so a typo never reads as a deliberate off

A block that is present but names no `enabled` is "not enabled" (slice 1's reading): shared off,
and `own_view` alone decides the own view. A home on a filesystem that is not a local disk gets no
own view unless `own_view: true` is explicit (file modes protect nothing against a sync provider or
a network mount), and the reason is logged. The check is an ALLOW-list (`LOCAL_FS_TYPES`), because a
deny-list of nfs and cifs would pass sshfs, 9p, virtiofs and every sync provider's FUSE mount:
  * macOS: "apfs" and "hfs" (the local disk filesystems `statfs` names), plus "tmpfs". Anything
    else, including "nfs", "smbfs", "afpfs", "webdav" and every osxfuse/macfuse mount, is non-local.
  * Linux: "ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs", "zfs", "tmpfs" (read from the mount
    table). "overlay" is NOT listed: its lower layers can sit on anything, so a container's home
    needs the explicit opt-in. Anything unrecognised, or a probe that fails, is non-local.
A type check cannot see a sync client that watches a local folder (a Dropbox or iCloud folder on
the local disk): that case is outside what a filesystem type can say.

`own.db` never carries a group and never goes into a shared directory, under any config key: a
config that names `own_reader_group`, an `own_dir` other than `<home>/snapshots`, or a shared `dir`
that IS `<home>/snapshots` turns the own view off with the named reason `own_not_isolated`.

Build and write cost, stated so nobody lowers a floor later thinking it is free. Each publish
rewrites `own.db` (and the shared file) with a staged write, two syncs and a directory sync, at
start, at the interval and at every checkpoint. TWO floors bound that, and they bound different
things; both apply to the combined build of both views:
  * PUBLISH_MIN_GAP_S = 300 (engramd_owner): the minimum gap, in seconds, between two builds
    that a checkpoint or a retry causes (the start and interval publishes are not delayed by it).
  * _INTERVAL_MIN = 15 (engram_snapshot_publish): the lowest `interval_minutes` the config
    accepts. A seat with no block publishes every `_INTERVAL_DEFAULT` = 60 minutes.

One read snapshot. Both views are built from ONE read transaction on the owner's connection
(`engram_snapshot_narrow.ReadSession`), each under its own deny-by-default authorizer, so a write
that lands between the two builds cannot make the two files disagree. Each file then has its own
staged write through slice 1's write order, parameterised (`engram_snapshot_publish.DestSpec`):
the own path differs in three values only (directory mode 0700, file mode 0600, no group check).
A failure in one view is returned with its view name and does not stop the other.

The stats panels (slice 5b, `engram_snapshot_stats`). Every file also carries the stats page's panels as
aggregates, read at publish from the seat's own event-log index as a SECOND, read-only connection
(never the owner's store connection), with every window measured from the build time: panels 1 to 4
in every view, and panel 5 as rows in the own view only (`stats_errors`) and as per-name counts in the
shared ones (`stats_error_counts`). `stats_state` names why a file has no panels (`no_index`,
`no_events_table`, `no_events`, `error`); a stats failure never stops a graph view and is returned as
every result's `stats_error` (the exception class name). The own and the full file are schema_version 2
(1 before), the narrow file 3 (2 before); the reader's acceptance rule is in `engram_snapshot_stats`.

Every refusal is named: `VIEW_REASONS` here, and slice 1's `REASONS` for the destination checks.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import dataclasses
import os
import re
import sqlite3
import stat
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

import engram_regular_io as rio
import engram_snapshot_narrow as nr
import engram_snapshot_publish as sp
import engram_snapshot_stats as sx

OWN_VIEW = "own"
FULL_VIEW = "full"
OWN_SCHEMA_VERSION = 2
FULL_SCHEMA_VERSION = 2
OWN_DIRNAME = "snapshots"
OWN_FILE = "own.db"
GITIGNORE_BODY = "*\n!.gitignore\n"

# Refusals made here (slice 1's `REASONS` holds the destination ones; `own_not_isolated` is in both).
VIEW_REASONS = frozenset({
    "schema_drift", "own_not_isolated", "gitignore_failed", "dir_create_failed", "build_error",
    "non_local_fs"})


class Row(NamedTuple):
    """One allow-listed (table, column): the page and reader function that read it, and whether
    the column is "where present" (`optional`): an optional column the source lacks is left out of
    the file and logged nowhere as an error; a REQUIRED one the source lacks refuses the build as
    `schema_drift`."""
    table: str
    column: str
    reader: str
    optional: bool = False


@dataclass(frozen=True)
class ViewSpec:
    view: str
    schema_version: int
    rows: tuple  # the columns CARRIED into the file
    derived: tuple  # the columns only READ, to compute what the file carries (never carried)
    dest: object  # sp.DestSpec


def _rows(table, reader, columns, optional=False):
    return tuple(Row(table, c, reader, optional) for c in columns)


_G = "graph: viz.data.graph.get_graph"
_GS = "graph search: viz.data.graph.search_nodes"
_NODE_TEXT = _rows(
    "nodes", _G + " (base_cols; the detail panel via get_node)",
    ("source_url", "source_title", "source_domain", "source_accessed", "content_snippet",
     "evidence_id", "quoted_text", "interpretation", "predicted_event", "resolution_timeframe",
     "resolved_by", "logical_chain", "confidence_history"))

# --- the own view: exactly what the seat's own pages read today ---------------------------------
_OWN_ROWS = (
    Row("nodes", "id", "graph: viz.data.graph.get_graph (base_cols, ORDER BY id); moments: "
        "viz.data.moments._scan_persons; health: health.engine measurements (node ids)"),
    Row("nodes", "type", "graph: viz.data.graph.get_graph; calibration: "
        "viz.data.calibration._conf_dist_for_window; health: viz.data.health.get_health_data"),
    Row("nodes", "claim", "graph: viz.data.graph.get_graph; graph search: "
        "viz.data.graph.search_nodes; moments: viz.data.moments._node_summary"),
    Row("nodes", "created_at", "graph: viz.data.graph.get_graph; graph search: "
        "viz.data.graph.search_nodes (ORDER BY); calibration: "
        "viz.data.calibration.get_calibration_data (window filter)"),
    Row("nodes", "status", "graph: viz.data.graph.get_graph; graph search: search_nodes; "
        "calibration: _conf_dist_for_window; health: viz.data.health.get_health_data"),
    Row("nodes", "confidence", "graph: viz.data.graph.get_graph; graph search: search_nodes; "
        "calibration: _conf_dist_for_window; health: viz.data.health.get_health_data"),
    Row("nodes", "is_current", "graph: viz.data.graph.get_graph; graph search: search_nodes; "
        "calibration: _conf_dist_for_window; health: viz.data.health.get_health_data; moments: "
        "viz.data.moments._scan_persons"),
    Row("nodes", "quote_type", "graph: viz.data.graph.get_graph; calibration: "
        "viz.data.calibration._conf_dist_for_window (by_quote_type)"),
    Row("nodes", "supersedes", _G + " (base_cols)"),
    Row("nodes", "superseded_by", _G + " (base_cols; replacement_of for stale markers)"),
    Row("nodes", "metadata", "graph: viz.data.graph.get_graph (base_cols; _index_node term); "
        "moments: viz.data.moments._scan_persons (special_moments, name, relation); calibration: "
        "_conf_dist_for_window (reasoning_type, source_class)"),
) + _NODE_TEXT + (
    # extra_cols of get_graph: present only on a store of a later schema version
    Row("nodes", "importance_base", _G + " (extra_cols)", True),
    Row("nodes", "importance_score", _G + " (extra_cols; _index_node)", True),
    Row("nodes", "recall_turn", _G + " (extra_cols)", True),
    Row("nodes", "recall_count", _G + " (extra_cols)", True),
    Row("nodes", "memory_status", _G + " (extra_cols)", True),
    Row("nodes", "source_class", _G + " (extra_cols)", True),
    Row("nodes", "utility_score", _G + " (extra_cols)", True),
    Row("nodes", "reported_state", _G + " (extra_cols; feeling report)", True),
    Row("nodes", "trigger_text", _G + " (extra_cols; feeling report)", True),
    Row("nodes", "categorical_tag", _G + " (extra_cols; feeling report)", True),
    Row("nodes", "intensity_hint", _G + " (extra_cols; feeling report)", True),
    Row("nodes", "nudge_source", _G + " (extra_cols; feeling report)", True),
    Row("nodes", "recall_summary", "graph: viz.data.graph.get_graph (extra_cols); moments: "
        "viz.data.moments._node_summary; health: health.engine measurements (presence)", True),
    Row("nodes", "recall_keywords", "graph: viz.data.graph.get_graph (extra_cols); health: "
        "health.engine measurements (presence)", True),
    Row("nodes", "trust_tier", "moments: viz.data.moments._scan_persons (tier_col)", True),
    Row("edges", "id", _G + " (edges ORDER BY id)"),
    Row("edges", "source_id", "graph: viz.data.graph.get_graph; health: viz.data.health."
        "get_health_data (orphans), health.engine measurements (edge liveness)"),
    Row("edges", "target_id", "graph: viz.data.graph.get_graph; health: viz.data.health."
        "get_health_data (orphans), health.engine measurements (edge liveness)"),
    Row("edges", "relation", "graph: viz.data.graph.get_graph; health: viz.data.health."
        "get_health_data (edge_counts), health.engine._activity_diagnostics"),
    Row("edges", "created_at", "graph: viz.data.graph.get_graph; health: health.engine."
        "supersede_edges_since"),
    Row("cascade_markers", "node_id", "graph: viz.data.graph.get_graph (tainted_by, stale_by); "
        "health: viz.data.health.get_health_data (tainted, stale)"),
    Row("cascade_markers", "root_node", _G + " (tainted_by, stale_by, stale_replacement)"),
    Row("cascade_markers", "root_op", "graph: viz.data.graph.get_graph; health: viz.data.health."
        "get_health_data (tainted vs stale)"),
    Row("cascade_markers", "status", "graph: viz.data.graph.get_graph (pending); health: "
        "viz.data.health.get_health_data, health.engine marker ages"),
    Row("cascade_markers", "created_at", "health: health.engine._cascade_marker_age_diagnostics"),
)

# Read to compute what the own file carries; never carried as such.
_OWN_DERIVED = (
    Row("nodes", "embedding", "health: viz.data.health.get_health_data (embedding_pct) and "
        "health.engine embedding_coverage read only whether it is NULL: the file carries the "
        "`has_embedding` flag, never the blob"),
    Row("edit_history", "timestamp", "health: viz.data.health.get_health_data (edit_by_day), "
        "carried as the day-level `edit_counts` aggregate", True),
    Row("edit_history", "action", "health: viz.data.health.get_health_data (edit_by_day), "
        "carried as the bounded `edit_counts` aggregate", True),
    Row("diagnostic_history", "id", "health: viz.data.health.get_health_data (trend order)", True),
    Row("diagnostic_history", "turn", "health: viz.data.health.get_health_data (trend)", True),
    Row("diagnostic_history", "timestamp", "health: viz.data.health.get_health_data (trend)", True),
    Row("diagnostic_history", "metrics", "health: viz.data.health.get_health_data (trend; two "
        "numbers read out of it)", True),
)

# --- the shared full view: an allow-list, never a subtraction ------------------------------------
_FULL_ROWS = (
    Row("nodes", "id", "graph: viz.data.graph.get_graph / _index_node (id)"),
    Row("nodes", "type", "graph: viz.data.graph.get_graph / _index_node (type)"),
    Row("nodes", "claim", "graph: viz.data.graph.get_graph / _index_node (label); graph search: "
        "viz.data.graph.search_nodes"),
    Row("nodes", "created_at", "graph: viz.data.graph.get_graph / _index_node (created_at)"),
    Row("nodes", "status", "graph: viz.data.graph.get_graph / _index_node (status)"),
    Row("nodes", "confidence", "graph: viz.data.graph.get_graph / _index_node (confidence)"),
    Row("nodes", "is_current", "graph: viz.data.graph.get_graph / _index_node (is_current)"),
    Row("nodes", "supersedes", "graph: viz.data.graph.get_graph (the supersession chain)"),
    Row("nodes", "superseded_by", "graph: viz.data.graph.get_graph (replacement_of for stale "
        "markers)"),
    Row("nodes", "quote_type", "calibration: viz.data.calibration._conf_dist_for_window "
        "(by_quote_type); graph: viz.data.graph.get_graph"),
    Row("nodes", "importance_score", "graph: viz.data.graph._index_node (importance_score)",
        True),
    Row("edges", "source_id", "graph: viz.data.graph.get_graph"),
    Row("edges", "target_id", "graph: viz.data.graph.get_graph"),
    Row("edges", "relation", "graph: viz.data.graph.get_graph"),
    Row("edges", "created_at", "graph: viz.data.graph.get_graph"),
    Row("cascade_markers", "node_id", "graph: viz.data.graph.get_graph (tainted_by, stale_by)"),
    Row("cascade_markers", "root_node", "graph: viz.data.graph.get_graph (stale_replacement)"),
    Row("cascade_markers", "root_op", "graph: viz.data.graph.get_graph (tainted vs stale)"),
    Row("cascade_markers", "status", "graph: viz.data.graph.get_graph (pending only)"),
    Row("cascade_markers", "created_at", "health: health.engine._cascade_marker_age_diagnostics"),
)

# Read, never carried. `nodes.metadata` is read ONLY by the calibration aggregate, which writes two
# enum-bounded bucket keys (reasoning_type, source_class) and nothing else out of it: the narrow
# view's own rule (engram_snapshot_narrow, "calibration.py turns any string in metadata into a
# bucket key ... bounded to an enum"). The edit and diagnostic tables are read for the aggregates.
_FULL_DERIVED = (
    Row("nodes", "metadata", "calibration: viz.data.calibration._conf_dist_for_window "
        "(reasoning_type and source_class only, enum-bounded as in the narrow view)"),
    Row("edit_history", "timestamp", "health: viz.data.health.get_health_data (edit_by_day), "
        "carried as the day-level `edit_counts` aggregate", True),
    Row("edit_history", "action", "health: viz.data.health.get_health_data (edit_by_day), "
        "carried as the bounded `edit_counts` aggregate", True),
    Row("diagnostic_history", "id", "health: viz.data.health.get_health_data (trend order)", True),
    Row("diagnostic_history", "turn", "health: viz.data.health.get_health_data (trend)", True),
    Row("diagnostic_history", "timestamp", "health: viz.data.health.get_health_data (trend)", True),
    Row("diagnostic_history", "metrics", "health: viz.data.health.get_health_data (trend; two "
        "numbers read out of it)", True),
)

# Tables no view carries or reads, named so that a later row for one of them is a visible change. The write
# ledger (#5298) holds reply fields that can outlive a retraction.
EXCLUDED_TABLES = frozenset({"owner_write_ledger"})

VIEW_SPECS: dict = {
    OWN_VIEW: ViewSpec(OWN_VIEW, OWN_SCHEMA_VERSION, _OWN_ROWS, _OWN_DERIVED, sp.OWN_DEST),
    FULL_VIEW: ViewSpec(FULL_VIEW, FULL_SCHEMA_VERSION, _FULL_ROWS, _FULL_DERIVED, sp.SHARED_DEST),
}


def _pairs(rows):
    return frozenset((r.table, r.column) for r in rows)


def _readers(rows):
    return {(r.table, r.column): r.reader for r in rows}


OWN_ALLOWLIST = _pairs(_OWN_ROWS)
OWN_READERS = _readers(_OWN_ROWS)
OWN_DERIVED_READS = _pairs(_OWN_DERIVED)
OWN_DERIVED_READERS = _readers(_OWN_DERIVED)
SHARED_FULL_ALLOWLIST = _pairs(_FULL_ROWS)
SHARED_FULL_READERS = _readers(_FULL_ROWS)
SHARED_FULL_DERIVED_READS = _pairs(_FULL_DERIVED)
SHARED_FULL_DERIVED_READERS = _readers(_FULL_DERIVED)

# The tables of the full file that are aggregates (nr.NARROW_SCHEMA's own rows, same computation).
# Slice 5b added the stats tables (engram_snapshot_stats): the shared file never carries panel 5's rows
# (`stats_errors` is the own view's alone), so it is not named here.
FULL_AGGREGATE_TABLES = ("cascade_age_histogram", "window_counts", "calibration", "edit_counts",
                         "health_trend") + sx.STATE_TABLES + sx.SHARED_DATA_TABLES
_OWN_AGGREGATE_TABLES = ("edit_counts", "health_trend")
META_COLUMNS = ("view", "schema_version", "built_at", "interval_minutes", "note")
FULL_META_COLUMNS = META_COLUMNS
_META_SCHEMA = (("view", "TEXT"), ("schema_version", "INTEGER"), ("built_at", "TEXT"),
                ("interval_minutes", "INTEGER"), ("note", "TEXT"))

OWN_NOTE = ("derived projection of this seat's store, rebuildable in one pass; not a store, so "
            "never restore it as one (it lacks the embeddings, the full-text index and both "
            "history tables); readable by this account only; skipped by backup")
FULL_NOTE = ("derived projection of this seat's graph for the opted-in reader group, rebuildable "
             "in one pass; carries claims and structure, and no quoted_text, interpretation, "
             "content_snippet, logical_chain, recall_summary, recall_keywords, trust_tier, "
             "metadata or feeling field")


# --- the local-filesystem allow-list ----------------------------------------------------------

# Why these and no others. The list names the filesystems that are a disk (or memory) inside THIS
# machine and that this code has seen name themselves that way: macOS `statfs` reports the boot and
# data volumes as "apfs" (and older or external volumes as "hfs"); Linux's mount table names the
# usual disk filesystems below, and "tmpfs" is memory on both. Everything a network or a sync
# provider can sit behind (nfs, smbfs/cifs, afpfs, webdav, 9p, virtiofs, vboxsf, every fuse.* and
# macfuse/osxfuse mount, overlay) is simply absent from the list, which is the point of an
# allow-list: a type nobody thought of is treated as non-local, never as local.
LOCAL_FS_TYPES = {
    "darwin": frozenset({"apfs", "hfs", "tmpfs"}),
    "linux": frozenset({"ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs", "zfs", "tmpfs"}),
}


def is_local_fs(fs_type, platform=None) -> bool:
    """True only for a type on the platform's allow-list. An unknown type, an empty one, None (the
    probe failed) and a platform with no list are all non-local."""
    plat = platform or sys.platform
    key = "darwin" if plat == "darwin" else ("linux" if plat.startswith("linux") else None)
    return bool(key and isinstance(fs_type, str) and fs_type in LOCAL_FS_TYPES[key])


def _mountinfo_fs_type(text, path):
    """The filesystem type of the longest mount point that is a prefix of `path`, read from the
    text of /proc/self/mountinfo. None when nothing matches."""
    best, best_len = None, -1
    for line in text.splitlines():
        parts = line.split(" ")
        if "-" not in parts[6:]:
            continue
        sep = parts.index("-", 6)
        if len(parts) < sep + 2 or len(parts) < 5:
            continue
        mount = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), parts[4])
        mp = mount.rstrip("/")
        if path == mount or path.startswith(mp + "/") or mount == "/":
            if len(mount) >= best_len:  # on a tie the later line is the visible (stacked) one
                best, best_len = parts[sep + 1], len(mount)
    return best


def _darwin_fs_type(path):
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    fn = getattr(libc, "statfs$INODE64", None) or libc.statfs
    buf = ctypes.create_string_buffer(2300)  # struct statfs is 2168 bytes; f_fstypename at 72
    if fn(os.fsencode(path), buf) != 0:
        return None
    return buf.raw[72:88].split(b"\0", 1)[0].decode("ascii", "replace") or None


def _fs_type(path):
    """The filesystem type name `path` lives on, or None when it cannot be told (tests replace
    this)."""
    try:
        real = os.path.realpath(path)
        if sys.platform == "darwin":
            return _darwin_fs_type(real)
        if sys.platform.startswith("linux"):
            with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as fh:
                return _mountinfo_fs_type(fh.read(), real)
    except Exception:
        return None
    return None


# --- the switch --------------------------------------------------------------------------------


@dataclass(frozen=True)
class PublishPlan:
    """What a seat publishes. `own_state` is one of: default_on, explicit_on, off_enabled_false,
    off_own_view_false, off_config_invalid, off_non_local_fs, off_isolation_refused. `off_reason`
    is the named reason when the own view is off for a reason a human must be told (empty when it
    is on or was switched off by the seat's own setting)."""
    own: bool
    shared: "sp.PublishConfig | None"
    own_state: str
    off_reason: str = ""
    own_cfg: "sp.PublishConfig | None" = None
    interval_minutes: int = sp._INTERVAL_DEFAULT
    home: str = ""

    @property
    def tick_cfg(self):
        """The config the owner's publish thread ticks on: the shared one, else the own one."""
        return self.shared if self.shared is not None else self.own_cfg


def plan_from_home(home) -> PublishPlan:
    """Read `<home>/config.json` and decide, by the switch table in the module docstring."""
    home = os.fspath(home)
    own_dir = os.path.join(home, OWN_DIRNAME)
    cfg, refusal = sp.read_publish_config(os.path.join(home, "config.json"))
    if cfg is None:
        return PublishPlan(False, None, "off_config_invalid",
                           f"{refusal.reason}: {refusal.detail}", None,
                           sp._INTERVAL_DEFAULT, home)
    shared = cfg if cfg.enabled else None
    interval = cfg.interval_minutes if cfg.enabled else sp._INTERVAL_DEFAULT
    if cfg.enabled_explicit is False:
        return PublishPlan(False, None, "off_enabled_false", "", None, interval, home)
    if cfg.own_view is False:
        return PublishPlan(False, shared, "off_own_view_false", "", None, interval, home)

    own_cfg = sp.PublishConfig(enabled=True, dir=own_dir, reader_group=None, view=OWN_VIEW,
                               interval_minutes=interval)
    why = _isolation_refusal(cfg, own_dir)
    if why:
        return PublishPlan(False, shared, "off_isolation_refused", f"own_not_isolated: {why}",
                           None, interval, home)
    if cfg.own_view is True:
        return PublishPlan(True, shared, "explicit_on", "", own_cfg, interval, home)
    fs = _fs_type(home)
    if not is_local_fs(fs):
        return PublishPlan(
            False, shared, "off_non_local_fs",
            f"non_local_fs: {home} is on filesystem type {fs!r}, which is not on this platform's "
            "local-disk list (file modes protect nothing against a sync provider or a network "
            "mount); set snapshot_publish.own_view to true to publish the own view anyway",
            None, interval, home)
    return PublishPlan(True, shared, "default_on", "", own_cfg, interval, home)


def _same_path(a, b):
    return os.path.realpath(a) == os.path.realpath(b)


def _isolation_refusal(cfg, own_dir):
    """The reason the config asks for something `own.db` never does, or None."""
    if cfg.own_reader_group:
        return (f"snapshot_publish.own_reader_group is {cfg.own_reader_group!r}: own.db never "
                "carries a reader group")
    if cfg.own_dir is not None and (not isinstance(cfg.own_dir, str)
                                    or not _same_path(cfg.own_dir, own_dir)):
        return (f"snapshot_publish.own_dir is {cfg.own_dir!r}: own.db lives only at {own_dir} "
                "and never in a shared directory")
    if cfg.enabled and isinstance(cfg.dir, str) and _same_path(cfg.dir, own_dir):
        return (f"the shared publish directory {cfg.dir} is the own view's directory: own.db "
                "never goes into a shared directory")
    return None


# --- the read, per view ------------------------------------------------------------------------


def _safe_type(declared):
    m = re.match(r"[A-Za-z]+", declared or "")
    return m.group(0).upper() if m else ""


def _schema_authorizer(action, arg1, arg2, dbname, source):
    """The schema read: `PRAGMA table_info` and the transaction ops, nothing else."""
    if action == sqlite3.SQLITE_PRAGMA:
        return sqlite3.SQLITE_OK if arg1 == "table_info" else sqlite3.SQLITE_DENY
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_TRANSACTION):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _inspect(conn, tables) -> dict:
    """{table: {column: declared type}} for each table (empty when the table is absent)."""
    have = {}
    for table in sorted(tables):
        have[table] = {r[1]: r[2] for r in conn.execute(f'PRAGMA table_info("{table}")')}
    return have


def _resolve(spec, have):
    """(carried columns per table in list order, [missing required pairs]). The existence check:
    every required (table, column) the view names, carried or only read, must exist in the source
    schema. An optional ("where present") one that is absent is left out; it is never invented."""
    cols, missing = {}, []
    for row in spec.rows:
        table = have.get(row.table) or {}
        if row.column in table:
            cols.setdefault(row.table, []).append((row.column, _safe_type(table[row.column])))
        elif not row.optional:
            missing.append(f"{row.table}.{row.column}")
    for row in spec.derived:
        if row.column not in (have.get(row.table) or {}) and not row.optional:
            missing.append(f"{row.table}.{row.column}")
    return cols, missing


def _quoted(columns):
    return ", ".join('"' + c + '"' for c in columns)


def _plain(rows):
    return [tuple(r) for r in rows]


def _meta(view, version, now, interval, note):
    return [(view, version, now.strftime(nr._TS_FMT), interval, note)]


def _extract_own(conn, now, cols):
    """The own view's tables, read inside the caller's transaction and under the own authorizer."""
    node_cols = [c for c, _ in cols["nodes"]]
    edge_cols = [c for c, _ in cols["edges"]]
    marker_cols = [c for c, _ in cols["cascade_markers"]]
    nodes = conn.execute(f"SELECT {_quoted(node_cols)}, embedding IS NOT NULL "
                         "FROM nodes ORDER BY id").fetchall()
    return {
        "nodes": _plain(nodes),
        "edges": _plain(conn.execute(
            f"SELECT {_quoted(edge_cols)} FROM edges ORDER BY id").fetchall()),
        "cascade_markers": _plain(conn.execute(
            f"SELECT {_quoted(marker_cols)} FROM cascade_markers").fetchall()),
        "edit_counts": nr._extract_edit_counts(conn, now),
        "health_trend": nr._extract_trend(conn, now),
    }


def _extract_full(conn, now, cols):
    """The shared full view's tables: the allow-listed columns, and the narrow view's aggregates."""
    import engram_core as core  # lazy: the enums the aggregates bound their keys by

    node_cols = [c for c, _ in cols["nodes"]]
    edge_cols = [c for c, _ in cols["edges"]]
    marker_cols = [c for c, _ in cols["cascade_markers"]]
    data = {
        "nodes": _plain(conn.execute(
            f"SELECT {_quoted(node_cols)} FROM nodes ORDER BY id").fetchall()),
        "edges": _plain(conn.execute(
            f"SELECT {_quoted(edge_cols)} FROM edges "
            "ORDER BY source_id, target_id, relation").fetchall()),
        "cascade_markers": _plain(conn.execute(
            f"SELECT {_quoted(marker_cols)} FROM cascade_markers "
            "ORDER BY node_id, root_op, created_at").fetchall()),
    }
    data.update(nr._extract_aggregates(conn, now, nr._enums(core)))
    return data


def _file_schema(view, cols, stats):
    """{table: ((column, type), ...)} of the file: the carried columns (the own nodes table also
    holds `has_embedding`), the aggregate tables as the narrow schema declares them, and the stats
    tables of this build's `stats` read (the state tables always, the panels only when `ok`)."""
    schema = {t: tuple(c) for t, c in cols.items()}
    if view == OWN_VIEW:
        schema["nodes"] = schema["nodes"] + (("has_embedding", "INTEGER"),)
        names = _OWN_AGGREGATE_TABLES
    else:
        names = tuple(n for n in FULL_AGGREGATE_TABLES if n in nr.NARROW_SCHEMA
                      and n not in sx.STATE_TABLES)
    for name in names:
        schema[name] = nr.NARROW_SCHEMA[name]
    schema.update(sx.STATE_SCHEMA)
    schema.update(sx.data_schema(view, stats))
    schema["snapshot_meta"] = _META_SCHEMA
    return schema


# --- the publish -------------------------------------------------------------------------------


@dataclass(frozen=True)
class ViewResult:
    view: str
    ok: bool
    reason: str
    detail: str
    path: "str | None" = None
    first: bool = False  # the first successful publish of this view's file on this seat
    stats_error: str = ""  # the exception CLASS NAME when this build's index read failed, else ""


def _between_extractions():
    """Called after the first view's read and before the next one's, inside the one transaction
    (a no-op; a test injects a write here to prove the two views still agree)."""


def _ensure_own_dir(path):
    """Create `<home>/snapshots` at 0700 when it does not exist. An existing one is left for the
    destination checks to judge, never changed here. Returns a refusal detail or None."""
    try:
        os.lstat(path)
        return None
    except FileNotFoundError:
        pass
    except OSError as exc:
        return f"cannot stat {path}: {type(exc).__name__}: {exc}"
    try:
        os.mkdir(path, 0o700)
        os.chmod(path, 0o700)  # the process umask must not decide the mode
    except FileExistsError:
        return None
    except OSError as exc:
        return f"cannot create {path}: {type(exc).__name__}: {exc}"
    return None


def _ensure_gitignore(directory):
    """Write `<snapshots>/.gitignore` (`*` and `!.gitignore`) so the backup skips everything in the
    directory except the ignore file itself. Run only after the directory passed its checks.
    Returns a refusal detail or None."""
    p = os.path.join(directory, ".gitignore")
    want = GITIGNORE_BODY.encode()
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        st = None
    except OSError as exc:
        return f"cannot stat {p}: {type(exc).__name__}: {exc}"
    if st is None:
        try:
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                os.write(fd, want)
            finally:
                os.close(fd)
        except OSError as exc:
            return f"cannot write {p}: {type(exc).__name__}: {exc}"
        return None
    if not stat.S_ISREG(st.st_mode):
        return f"{p} is not a regular file (mode {oct(st.st_mode)}), expected a regular file"
    try:
        with open(p, "rb") as fh:
            if fh.read(4096) == want:
                return None
        # The strict writer: refuses a symlink, a hard link or any non-regular file BEFORE it
        # truncates, so a link never carries the rewrite to a file outside the directory.
        rio.write_regular_bytes_synced(p, want)
    except rio.NotRegularFile as exc:
        return f"refusing to rewrite {p}: {exc}"
    except OSError as exc:
        return f"cannot write {p}: {type(exc).__name__}: {exc}"
    return None


@dataclass
class _Job:
    view: str  # the name results carry: narrow, full or own
    cfg: "sp.PublishConfig"
    spec: "sp.DestSpec"
    authorizer: object
    kind: str  # narrow | own | full
    data: "dict | None" = None
    schema: "dict | None" = None


def _fail(view, reason, detail):
    return ViewResult(view, False, reason, detail, None)


def _prepare_own(plan):
    """Create the own directory if needed, check it, write its ignore file. -> ViewResult | None."""
    cfg = plan.own_cfg
    detail = _ensure_own_dir(cfg.dir)
    if detail:
        return _fail(OWN_VIEW, "dir_create_failed", detail)
    chk = sp.check_destination(cfg, sp.OWN_DEST)
    if not chk.ok:
        return _fail(OWN_VIEW, chk.reason, chk.detail)
    detail = _ensure_gitignore(cfg.dir)
    if detail:
        return _fail(OWN_VIEW, "gitignore_failed", detail)
    return None


def _stats_deadline(deadline):
    """The stats read gets a third of what is left of the build's deadline, so a slow index can end
    in a named `error` state but never starve the graph views of their time."""
    if deadline is None:
        return None
    start = time.monotonic()
    return start + max(deadline - start, 0.0) / 3


@dataclass
class _Prepared:
    """One build between its three stages: what `prepare_publish` found, what `read_publish` adds to the
    jobs, and what `write_publish` turns into results. `outcome` holds a view's result once it has one;
    a job with a result is not read or written again."""
    plan: "PublishPlan"
    now: object
    deadline: "float | None"
    order: list
    jobs: list
    outcome: dict
    stats: object = None


def prepare_publish(plan, now=None, deadline=None, index_path=None) -> _Prepared:
    """The stage before the store read; it takes no store connection. Destination checks, the own
    directory and its `.gitignore`, then the stats read (`engram_snapshot_stats`, slice 5b) from
    `index_path` (default `<home>/logs/index.db`), a SECOND, read-only connection, with every window
    measured from `now`. `now` (default the current time, read once, here) is the one time of the whole
    build: stats and graph. The store is read later, so a view may say it is slightly older than its
    rows. The stats read never raises and never stops a graph view: a failure is the file's `stats_state`
    `error`, and the exception's class name is every result's `stats_error`."""
    prep = _Prepared(plan, nr._normalize_now(now), deadline, [], [], {})
    if plan.shared is not None:
        view = plan.shared.view  # "narrow" or "full"
        prep.order.append(view)
        chk = sp.check_destination(plan.shared)
        if not chk.ok:
            prep.outcome[view] = _fail(view, chk.reason, chk.detail)
        elif view == "narrow":
            prep.jobs.append(_Job(view, plan.shared, sp.SHARED_DEST, nr._authorizer, "narrow"))
        else:
            prep.jobs.append(_Job(view, plan.shared, sp.SHARED_DEST, _authorizer_for(FULL_VIEW),
                                  FULL_VIEW))
    if plan.own and plan.own_cfg is not None:
        prep.order.append(OWN_VIEW)
        refused = _prepare_own(plan)
        if refused is not None:
            prep.outcome[OWN_VIEW] = refused
        else:
            prep.jobs.append(_Job(OWN_VIEW, plan.own_cfg, sp.OWN_DEST, _authorizer_for(OWN_VIEW),
                                  OWN_VIEW))
    if prep.jobs:
        if index_path is None and plan.home:
            index_path = os.path.join(plan.home, "logs", "index.db")
        prep.stats = sx.collect(index_path, prep.now, deadline=_stats_deadline(deadline))
    return prep


def read_publish(prep, conn, restore_authorizer=None) -> None:
    """The store read, the only stage that touches `conn`: one read snapshot for every job of `prep`, the
    rows left on the jobs. The caller holds `conn` exclusively for this call; `restore_authorizer` and
    the connection rules are `engram_snapshot_narrow.write_narrow`'s, and `prep.deadline` cuts the read
    off. Nothing of `conn` is kept: the later stages work on the rows alone."""
    if prep.jobs:
        _read_all(prep.plan, conn, prep.jobs, prep.outcome, prep.now, prep.deadline, restore_authorizer,
                  prep.stats)


def write_publish(prep, before_view=None) -> list:
    """The file steps, one per view that was read, and the list of every view's ViewResult, the shared
    view first, then own. It needs no store connection.

    `before_view(view)`, when given, is asked before EACH view's file step. It returns None to go on, or
    (reason, detail): then this view and all later ones are not written, each with that failed result,
    and it is not asked again. A view already published stays published. There is a window between the
    check and the rename inside the file step; it is accepted. Nothing cuts a file step off."""
    refusal = None
    for job in prep.jobs:
        if job.view in prep.outcome:
            continue
        if refusal is None and before_view is not None:
            refusal = before_view(job.view)
        if refusal is not None:
            prep.outcome[job.view] = _fail(job.view, *refusal)
            continue
        prep.outcome[job.view] = _publish_job(prep.plan, job)
    results = [prep.outcome[v] for v in prep.order]
    if prep.stats is not None and prep.stats.error:
        results = [dataclasses.replace(r, stats_error=prep.stats.error) for r in results]
    return results


def publish_plan(plan, conn, *, now=None, deadline=None, restore_authorizer=None,
                 index_path=None):
    """Build and publish every view `plan` asks for, from ONE read snapshot of `conn`. Returns a
    list of ViewResult, the shared view first, then own. Never raises for a failure of one view:
    each failure is that view's result. `deadline`, `restore_authorizer` and the connection rules
    are `engram_snapshot_narrow.write_narrow`'s (the caller holds `conn` exclusively).

    It is `prepare_publish`, `read_publish` and `write_publish` in one call, for a caller that does not
    need to hold its lock over the read alone; the owner calls the three itself (engram#5514)."""
    prep = prepare_publish(plan, now, deadline, index_path)
    read_publish(prep, conn, restore_authorizer)
    return write_publish(prep)


def _authorizer_for(view):
    spec = VIEW_SPECS[view]
    return nr.make_authorizer(_pairs(spec.rows) | _pairs(spec.derived))


def _read_all(plan, conn, jobs, outcome, now, deadline, restore_authorizer, stats):
    """The one read snapshot: schema check, then each job's extraction under its own authorizer."""
    interval = plan.interval_minutes
    tables = {r.table for j in jobs if j.kind != "narrow"
              for r in VIEW_SPECS[j.kind].rows + VIEW_SPECS[j.kind].derived}
    try:
        with nr.ReadSession(conn, _schema_authorizer if tables else jobs[0].authorizer,
                            deadline=deadline, restore_authorizer=restore_authorizer) as session:
            have = session.run(_schema_authorizer, lambda c: _inspect(c, tables)) if tables else {}
            first = True
            for job in jobs:
                if not first:
                    _between_extractions()
                first = False
                try:
                    if job.kind == "narrow":
                        data = session.run(job.authorizer, lambda c: nr._extract(c, now, stats))
                        data["snapshot_meta"] = [row[:3] + (job.cfg.interval_minutes,)
                                                 for row in data["snapshot_meta"]]
                        job.data, job.schema = data, nr.NARROW_SCHEMA
                        continue
                    spec = VIEW_SPECS[job.kind]
                    cols, missing = _resolve(spec, have)
                    if missing:
                        outcome[job.view] = _fail(
                            job.view, "schema_drift",
                            f"the {job.kind} view names {missing} but the store has no such "
                            "(table, column): a required column is missing, so nothing is "
                            "published")
                        continue
                    extract = _extract_own if job.kind == OWN_VIEW else _extract_full
                    data = session.run(job.authorizer, lambda c: extract(c, now, cols))
                    note = OWN_NOTE if job.kind == OWN_VIEW else FULL_NOTE
                    data["snapshot_meta"] = _meta(job.kind, spec.schema_version, now, interval,
                                                  note)
                    data.update(sx.table_rows(job.kind, stats))
                    job.data, job.schema = data, _file_schema(job.kind, cols, stats)
                except Exception as exc:
                    outcome[job.view] = _fail(job.view, "build_error",
                                              f"{type(exc).__name__}: {exc}")
    except Exception as exc:
        for job in jobs:
            if job.view not in outcome:
                outcome[job.view] = _fail(job.view, "build_error",
                                          f"{type(exc).__name__}: {exc}")


_META_READ_STEPS = 20000  # SQLite VM steps between two progress-handler calls: a read past one call is aborted


def _path_identity(dest):
    """(device, inode) of what `dest` names now (following a link), or None."""
    try:
        st = os.stat(dest)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _existing_view(dest):
    """The view recorded in the published file at `dest` (see `_existing_meta`): None when there is
    no file, "" when there is one that is not a readable snapshot, else its `snapshot_meta.view`."""
    meta = _existing_meta(dest)
    return None if meta is None else meta[0]


_UNREADABLE = ("", None)  # `_existing_meta` of a file that is not a readable snapshot


def _existing_meta(dest):
    """(view, schema_version) recorded in the published file at `dest`: its `snapshot_meta.view` and
    `snapshot_meta.schema_version` (an int, or None when it is NULL or not an int), read through a
    read-only open that is closed before anything is published. None when there is no file (so
    nothing to compare), ("", None) when there is one that is not a readable snapshot (a symlink, a
    non-regular file, a file with another link or another owner, not a database, no
    `snapshot_meta`, or a path that names a different inode at either identity check, before
    SQLite's open or after the read): an unreadable file is a different view. What is checked is the
    path's inode at those two moments; a swap to another inode and back between them passes both.

    The file is opened by descriptor (`O_NOFOLLOW`, `O_NONBLOCK`) and judged by `fstat` on that
    descriptor: a regular file, one link, the seat's own uid. `O_NONBLOCK` protects only that first
    `os.open`: a FIFO planted at the path returns at once and is refused as not regular. SQLite's
    own open of the PATH, after the identity check, can still block if the path is swapped to a
    FIFO in between; that swap needs the seat's own uid, the same boundary as the ledger row on
    planted files, and neither the identity compare nor the progress handler runs while it blocks.
    SQLite then opens the PATH, not `/dev/fd/<n>` (that works on macOS, but it is a magic link on
    Linux that SQLite's own path resolution may follow back to the real path, and no Linux host was
    available to show otherwise). So the path's (device, inode) is compared to the descriptor's
    immediately before and after the read, and any mismatch is a different view. The open is
    immutable, so the read never creates `-wal`/`-shm` beside a file other readers check for sidecars. The `snapshot_meta` read is
    bounded: `trusted_schema` off and `query_only` on before the SELECT, and a progress handler
    that aborts a read past `_META_READ_STEPS` VM steps (a hostile view over a recursive query),
    which is an OperationalError and so a different view."""
    try:
        fd = os.open(dest, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError:  # a symlink (ELOOP), no permission, any other refusal
        return _UNREADABLE
    conn = None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid():
            return _UNREADABLE
        ident = (st.st_dev, st.st_ino)
        if _path_identity(dest) != ident:
            return _UNREADABLE
        uri = Path(os.path.abspath(dest)).as_uri() + "?mode=ro&immutable=1"
        conn = sqlite3.connect(uri, uri=True)
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA query_only=ON")
        conn.set_progress_handler(lambda: 1, _META_READ_STEPS)
        row = conn.execute("SELECT view, schema_version FROM snapshot_meta LIMIT 1").fetchone()
        if _path_identity(dest) != ident:
            return _UNREADABLE
        if not row or not isinstance(row[0], str):
            return _UNREADABLE
        version = row[1] if isinstance(row[1], int) and not isinstance(row[1], bool) else None
        return (row[0], version)
    except Exception:
        return _UNREADABLE
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def _publish_job(plan, job):
    dest = os.path.join(job.cfg.dir, job.spec.dest_name)
    # narrow and full both publish as latest.db, so "first" is decided on (view, schema version): a
    # different view, or a file written under an older schema (an upgrade adds tables under an opt-in
    # given for the older ones), is a first publish. A file with no readable version counts as older.
    # The narrow view has a flag but no disclosure line (`first_publish_message` returns None for it).
    before = _existing_meta(dest)
    want = nr.SCHEMA_VERSION if job.kind == "narrow" else VIEW_SPECS[job.kind].schema_version

    def writer(path):
        if job.kind == "narrow":
            nr._write_file(path, job.data)  # the narrow schema plus whichever stats tables `data` holds
        else:
            nr._write_file(path, job.data, job.schema)

    try:
        res = sp.publish(job.cfg, writer, job.spec)
    except Exception as exc:
        return _fail(job.view, "build_error", f"{type(exc).__name__}: {exc}")
    return ViewResult(job.view, res.ok, res.reason, res.detail, res.path,
                      first=bool(res.ok and (before is None or before[0] != job.kind
                                             or before[1] is None or before[1] < want)))


def first_publish_message(view, path, home) -> "str | None":
    """The one line logged the first time a view's file is published on a seat (None for narrow)."""
    if view == OWN_VIEW:
        return (f"snapshot publish: first own-view publish at {path}: a derived projection of "
                "this seat's store, readable by this account only and skipped by backup. Turn it "
                f"off with snapshot_publish.own_view = false (JSON), or every view with "
                f"snapshot_publish.enabled = false, in {os.path.join(str(home), 'config.json')}")
    if view == FULL_VIEW:
        # built from `_FULL_ROWS` and `FULL_AGGREGATE_TABLES`, so the line cannot drift from the allow-list
        by_table: dict = {}
        for row in _FULL_ROWS:
            by_table.setdefault(row.table, []).append(row.column)
        parts = {"nodes": "each node", "edges": "each edge", "cascade_markers": "each cascade marker"}
        carried = "; ".join(f"for {parts.get(t, t)}: {', '.join(cols)}" for t, cols in by_table.items())
        return (f"snapshot publish: first shared full view published at {path} for the reader "
                f"group. It carries, {carried}; and the aggregate tables "
                f"{', '.join(FULL_AGGREGATE_TABLES)} (day-level edit counts, calibration and "
                "cascade-age aggregates, the health trend, the event-log counts by hook name and tool name, "
                "and error counts by name). It does not carry quoted_text, "
                "interpretation, content_snippet, logical_chain, recall_summary, recall_keywords, "
                "trust_tier, metadata or any feeling field. "
                "Turn it off by setting snapshot_publish.view to narrow, or enabled to false")
    return None
