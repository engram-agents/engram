"""Shared fixtures for the viz tests that need a snapshot (engram#5100 slice 4).

The viz reader opens only files an owner published. So a viz test never builds a live
`knowledge.db` and points the reader at it: it builds a store, then PUBLISHES it through slice 2's
and slice 5's real writer (`engram_snapshot_views.publish_plan`) into a real snapshot root, one
seat directory per seat, or into a home's `snapshots/` for the own view. Nothing here writes a
snapshot file by hand, so a fixture cannot drift from what the writer produces.

    root = make_root(tmp_path)                       # the snapshot root (a real directory)
    home, conn = make_store(tmp_path, "sol")         # a real-schema store plus its home
    publish_shared(root, "sol", conn, view="narrow") # <root>/sol/latest.db
    publish_own(home, conn)                          # <home>/snapshots/own.db
    seed_seat(tmp_path, root, "sol", view="full")    # all three steps, returns a Seat
"""

from __future__ import annotations

import grp
import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import engram_core as core
import engram_snapshot_publish as sp
import engram_snapshot_views as views

MY_GROUP = grp.getgrgid(os.getegid()).gr_name
_FMT = "%Y-%m-%dT%H:%M:%SZ"


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _z(dt: datetime) -> str:
    return dt.strftime(_FMT)


def make_root(tmp_path, name: str = "snaproot", mode: int = 0o755) -> str:
    """A snapshot root: a real directory the test user owns, no group or other write bit."""
    d = Path(tmp_path) / name
    d.mkdir()
    os.chmod(d, mode)
    return str(d)


def _insert(c, table, **cols):
    names = ",".join(cols)
    c.execute(f"INSERT INTO {table} ({names}) VALUES ({','.join('?' * len(cols))})",
              list(cols.values()))


INDEX_MODES = ("events", "no_events", "no_events_table", "garbage")


def make_index(home, mode: str = "events", now: "datetime | None" = None) -> Path:
    """Give a seat's home a real `logs/index.db` so the 5b writer publishes the stats state `mode`
    names: `events` (-> `ok`; a fixed, known set of L1 events, below), `no_events` (-> `no_events`),
    `no_events_table` (-> `no_events_table`) or `garbage` (-> `error`). Events are dated relative to
    `now` (default: the wall clock, which is what the writer measures its windows from)."""
    import engram_log_indexer as indexer
    now = now or datetime.now(timezone.utc)
    d = Path(home) / "logs"
    d.mkdir(exist_ok=True)
    path = d / "index.db"
    if mode == "garbage":
        path.write_bytes(b"this is not a database " * 200)
        return path
    ic = sqlite3.connect(path)
    if mode != "no_events_table":
        ic.execute(indexer._CREATE_EVENTS_TABLE)
    if mode == "events":
        n = [0]

        def ev(ago, event_type, *, turn=1, level=1, **cols):
            n[0] += 1
            t = now - ago
            row = {"uuid": f"u{n[0]}", "sessionId": "s", "turn": turn,
                   "ts": t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z",
                   "event_type": event_type, "level": level, "data": "{}"}
            row.update(cols)
            ic.execute(f"INSERT INTO events ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                       list(row.values()))

        h, day = timedelta(hours=1), timedelta(days=1)
        surface, hook, tool = "engram.surface.fire", "engram.hook.fire", "engram.tool.engram_call"
        # panel 1: three fires in the 7 days (10, 20, 60 ms; one FTS fallback), one 8 days old
        ev(1 * h, surface, turn=3, daemon_latency_ms=10, fallback_to_fts=1)
        ev(2 * h, surface, turn=3, daemon_latency_ms=20, fallback_to_fts=0)
        ev(3 * h, surface, turn=2, daemon_latency_ms=60, fallback_to_fts=0)
        ev(8 * day, surface, turn=1, daemon_latency_ms=999, fallback_to_fts=1)
        # panel 2: pre_tool fires twice (one exit 2), post_tool once
        ev(1 * h, hook, turn=3, hook_name="pre_tool", hook_exit_code=0, hook_duration_ms=10)
        ev(2 * h, hook, turn=3, hook_name="pre_tool", hook_exit_code=2, hook_duration_ms=20)
        ev(2 * h, hook, turn=2, hook_name="post_tool", hook_exit_code=0, hook_duration_ms=5)
        # panel 3 and the tool errors of panel 5
        ev(1 * h, tool, turn=3, tool_name="engram_observe", result_status="error")
        ev(2 * h, tool, turn=3, tool_name="engram_observe", result_status="ok")
        ev(2 * h, tool, turn=2, tool_name="engram_query", result_status="ok")
        # a hook error with no name at all: own rows keep the NULL, counts say `other`
        ev(4 * h, hook, turn=2, hook_name=None, hook_exit_code=1, hook_duration_ms=1)
        # an L2 event never counts
        ev(1 * h, tool, turn=9, level=2, tool_name="secret_tool", result_status="error")
    ic.commit()
    ic.close()
    return path


def make_store(tmp_path, name: str = "home", agent_name: "str | None" = None,
               nodes: int = 6, config: "dict | None" = None, rows: "list | None" = None,
               edges: "list | None" = None, index: "str | None" = None,
               now: "datetime | None" = None):
    """A real-schema store in a fresh home directory; returns (home Path, owner-style conn).

    The nodes are a few typed, confident rows with edges, one pending cascade marker, one edit and
    one diagnostic row, so every narrow table has something to carry. `agent_name` and `config`
    go into the home's config.json. With `rows` (a list of column dicts) the store holds exactly
    those nodes (`claim` defaulted, `is_current` defaulted to 1) and `edges` (a list of
    (source, target, relation) tuples, default none): the cells that pin a number build the
    population they need and publish it. `now` (default: the wall clock) is the time the rows are
    written relative to, so a caller that needs a day-independent store passes one."""
    home = Path(tmp_path) / name
    home.mkdir()
    orig = core.DATA_DIR
    os.environ.setdefault("ENGRAM_NO_EMBEDDINGS", "1")
    core._configure_paths(str(home))
    try:
        core._ensure_data_dir()
        core._get_db().close()
    finally:
        core._configure_paths(orig)
    cfg = dict(config or {})
    if agent_name is not None:
        cfg["agent_name"] = agent_name
    (home / "config.json").write_text(json.dumps(cfg))
    if index is not None:
        make_index(home, index)
    c = sqlite3.connect(str(home / "knowledge.db"))
    c.row_factory = sqlite3.Row
    now = now or utcnow()
    if rows is not None:
        for r in rows:
            r = dict(r)
            r.setdefault("claim", f"claim {r.get('id')}")
            r.setdefault("is_current", 1)
            r.setdefault("created_at", _z(now))
            _insert(c, "nodes", **r)
        for src, dst, rel in edges or []:
            _insert(c, "edges", source_id=src, target_id=dst, relation=rel, created_at=_z(now))
        c.commit()
        return home, c
    types = ["observation_factual", "derivation", "conjecture", "lesson", "axiom", "definition"]
    for i in range(nodes):
        t = types[i % len(types)]
        meta = {"source_class": "external"} if t == "observation_factual" else (
            {"reasoning_type": "deductive_modus_ponens"} if t == "derivation" else {"x": "y"})
        _insert(c, "nodes", id=f"n{i:03d}", type=t, created_at=_z(now - timedelta(hours=i)),
                confidence=0.5 + 0.05 * i, is_current=1, status="active",
                claim=f"claim number {i}", quote_type="hard_data" if i % 2 == 0 else None,
                metadata=json.dumps(meta), source_title=f"title {i}",
                quoted_text=f"quote {i}", embedding=(b"e" if i % 2 else None))
    for i in range(nodes - 1):
        _insert(c, "edges", source_id=f"n{i:03d}", target_id=f"n{i + 1:03d}",
                relation="supported_by", created_at=_z(now))
    _insert(c, "cascade_markers", node_id="n000", cascade_event="ev0", root_node="n001",
            root_op="supersede", status="pending", created_at=_z(now - timedelta(days=2)))
    _insert(c, "edit_history", timestamp=_z(now - timedelta(days=1)), turn=1, action="created",
            node_id="n000", node_type="derivation", details="{}")
    _insert(c, "diagnostic_history", timestamp=_z(now - timedelta(hours=3)), turn=3,
            checkpoint_mode="nap",
            metrics=json.dumps({"health_score": 71, "structure": {"total_current": nodes}}))
    c.commit()
    return home, c


def _mk_seat_dir(root: str, seat: str, mode: int = 0o750) -> str:
    d = Path(root) / seat
    if not d.exists():
        d.mkdir()
    os.chown(d, -1, os.getegid())
    os.chmod(d, mode)
    return str(d)


def publish_shared(root: str, seat: str, conn, *, view: str = "narrow", now=None,
                   interval: int = 15, home=None) -> str:
    """Publish the shared file `<root>/<seat>/latest.db` through the real writer. With `home` the
    writer finds that home's `logs/index.db` (the stats panels); without it the plan has no home,
    as before."""
    d = _mk_seat_dir(root, seat)
    cfg = sp.PublishConfig(enabled=True, dir=d, reader_group=MY_GROUP, view=view,
                           interval_minutes=interval)
    plan = views.PublishPlan(False, cfg, "off_own_view_false", "", None, interval,
                             "" if home is None else str(home))
    (res,) = views.publish_plan(plan, conn, now=now or utcnow())
    assert res.ok, res
    return res.path


def publish_own(home, conn, *, now=None, interval: int = 15) -> str:
    """Publish `<home>/snapshots/own.db` through the real writer."""
    home = str(home)
    own_cfg = sp.PublishConfig(enabled=True, dir=os.path.join(home, views.OWN_DIRNAME),
                               reader_group=None, view=views.OWN_VIEW, interval_minutes=interval)
    plan = views.PublishPlan(True, None, "explicit_on", "", own_cfg, interval, home)
    (res,) = views.publish_plan(plan, conn, now=now or utcnow())
    assert res.ok, res
    return res.path


@dataclass
class Seat:
    name: str
    home: Path
    conn: sqlite3.Connection
    shared: "str | None"
    own: "str | None"


def seed_seat(tmp_path, root: str, name: str, *, view: "str | None" = "narrow",
              own: bool = False, now=None, interval: int = 15, **store_kw) -> Seat:
    """A store plus whichever files are asked for: a shared file of `view` (None: none) and/or
    the own file."""
    home, conn = make_store(tmp_path, name + "-home", agent_name=name, now=now, **store_kw)
    shared = (publish_shared(root, name, conn, view=view, now=now, interval=interval,
                             home=home if store_kw.get("index") is not None else None)
              if view else None)
    own_path = publish_own(home, conn, now=now, interval=interval) if own else None
    return Seat(name, home, conn, shared, own_path)


# --- own-view worlds for the tests that drive the readers or the HTTP handler -------------------
#
# These are for the viz test files that used to hand-build a `knowledge.db` and point the reader or
# `viz.agents.AGENTS` at it. They build the same population through `make_store(rows=...)`, publish
# it through the real own writer, and either open it (`open_own_snapshot`, for a reader called
# directly) or wire it as the seat viz runs as (`wire_own`, for the HTTP handler).


def open_own_snapshot(tmp_path, rows=None, edges=None, *, name: str = "test_agent", now=None,
                      **store_kw):
    """Publish the own view of a store holding exactly `rows` and return the OPEN Snapshot (close
    it, or use it as a context manager). `rows` is a list of node column dicts."""
    from viz.data import snapshot_reader as _sr
    home, conn = make_store(tmp_path, name + "-home", agent_name=name,
                            rows=[] if rows is None else rows, edges=edges, **store_kw)
    publish_own(home, conn, now=now)
    snap = _sr.open_own(str(home), uid=os.geteuid(), now=now or utcnow())
    snap.home = home
    snap.store = conn
    return snap


def wire_own(tmp_path, rows=None, edges=None, *, name: str = "test_agent", label: str = "Test",
             now=None, **store_kw):
    """Build, publish (own view) and WIRE a seat as the one viz runs as: ENGRAM_HOME is its home,
    `viz.agents.AGENTS` holds it, nothing else. Returns (Seat, undo); call `undo()` in tearDown."""
    from viz import agents as _va
    home, conn = make_store(tmp_path, name + "-home", agent_name=name,
                            rows=[] if rows is None else rows, edges=edges, **store_kw)
    path = publish_own(home, conn, now=now)
    saved_env = os.environ.get("ENGRAM_HOME")
    saved = (_va.AGENTS, _va.DEFAULT_AGENT, _va.SNAPSHOT_ROOT, _va._AGENT_STARTUP_MODE,
             _va._AGENT_STARTUP_CONFIG, _va._AGENT_CACHE_TS)
    os.environ["ENGRAM_HOME"] = str(home)
    _va.AGENTS = {name: _va._entry(name, label=label, own=True)}
    _va.DEFAULT_AGENT = name
    _va.SNAPSHOT_ROOT = None
    _va._AGENT_STARTUP_MODE = "own_only"

    def undo():
        (_va.AGENTS, _va.DEFAULT_AGENT, _va.SNAPSHOT_ROOT, _va._AGENT_STARTUP_MODE,
         _va._AGENT_STARTUP_CONFIG, _va._AGENT_CACHE_TS) = saved
        if saved_env is None:
            os.environ.pop("ENGRAM_HOME", None)
        else:
            os.environ["ENGRAM_HOME"] = saved_env
        try:
            conn.close()
        except Exception:
            pass

    return Seat(name, home, conn, None, path), undo


def publish_home_own(home, *, now=None) -> str:
    """Publish the own view of a store that ALREADY exists under `home` (a test that builds its
    fixture through the public API, not through `make_store`). Returns the file's path."""
    conn = sqlite3.connect(str(Path(home) / "knowledge.db"))
    conn.row_factory = sqlite3.Row
    try:
        return publish_own(home, conn, now=now)
    finally:
        conn.close()


def open_home_own_snapshot(home, *, now=None):
    """`publish_home_own`, then the OPEN Snapshot of that file (close it, or use `with`)."""
    from viz.data import snapshot_reader as _sr
    publish_home_own(home, now=now)
    return _sr.open_own(str(home), uid=os.geteuid(), now=now or utcnow())


def wire_home_own(home, *, name: str = "test_agent", label: str = "Test", now=None):
    """Publish the own view of the store under `home` and wire it as the seat viz runs as.
    Returns `undo`; call it in tearDown."""
    from viz import agents as _va
    publish_home_own(home, now=now)
    saved_env = os.environ.get("ENGRAM_HOME")
    saved = (_va.AGENTS, _va.DEFAULT_AGENT, _va.SNAPSHOT_ROOT, _va._AGENT_STARTUP_MODE,
             _va._AGENT_STARTUP_CONFIG, _va._AGENT_CACHE_TS)
    os.environ["ENGRAM_HOME"] = str(home)
    _va.AGENTS = {name: _va._entry(name, label=label, own=True)}
    _va.DEFAULT_AGENT = name
    _va.SNAPSHOT_ROOT = None
    _va._AGENT_STARTUP_MODE = "own_only"

    def undo():
        (_va.AGENTS, _va.DEFAULT_AGENT, _va.SNAPSHOT_ROOT, _va._AGENT_STARTUP_MODE,
         _va._AGENT_STARTUP_CONFIG, _va._AGENT_CACHE_TS) = saved
        if saved_env is None:
            os.environ.pop("ENGRAM_HOME", None)
        else:
            os.environ["ENGRAM_HOME"] = saved_env

    return undo


def use_own_seat(home, name: str = "test", label: str = "Test"):
    """Register `name` as the seat viz runs as and point ENGRAM_HOME at `home`, for the tests of
    the per-seat files viz still serves for its own seat only (config.json, the health-snapshots
    directory) and that need no snapshot. Returns `undo`; use `addCleanup(use_own_seat(...))`."""
    from viz import agents as _va
    saved_env = os.environ.get("ENGRAM_HOME")
    saved_agents = _va.AGENTS
    os.environ["ENGRAM_HOME"] = str(home)
    _va.AGENTS = {name: _va._entry(name, label=label, own=True)}

    def undo():
        _va.AGENTS = saved_agents
        if saved_env is None:
            os.environ.pop("ENGRAM_HOME", None)
        else:
            os.environ["ENGRAM_HOME"] = saved_env

    return undo
