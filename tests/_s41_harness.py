"""Shared harness for the unit S-4.1 cells (#5437, part of #2652): in-place updates and edges run in the owner.

Every store here is a throwaway home under a fresh temporary directory, with its own owner started in this
process (or in a child process for the kill cells). No real home and no live owner is touched.

THE NAMES THE CELLS ASSERT (chosen with the cells; this is the one place they are written):

  * flag `engramd.updates_via_owner` (default OFF).
  * owner method name = tool name; params exactly {"payload_json": str, "request_id": str}.
  * module `engram_tool_writes` (imports neither `server` nor `fastmcp`) with:
      TOOL_WRITES          container whose `set()` is the 14 tool names
      run_body(tool, payload_json) -> str
      RETRY_CLASSES        {tool: declaration}, one entry per tool
      retry_class(tool, params: dict) -> "refused_if_landed" | "converges" | "appends"
      READ_TOOLS           {tool: name of the read tool its failure text names}
      REPLY_FIELDS         {tool: {reply path: "echo" | "store_read" | "scalar"}}
      POST_COMMIT_TOOLS    set of tools with a post-commit part (cache rebuild, enactment reset)

A reply path is dot-joined keys; a list level adds nothing; `*` stands for any one key. A declared path covers
its whole subtree (the longest declared prefix wins).

The server is assumed to send writes through `engramd_client.write` (the client's one write function): the
replay cells pin the request id there.
"""
from __future__ import annotations

import contextlib
import importlib
import json
import os
import re
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import traceback
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
SRC = TESTS.parent / "src" / "engram"
MODULE_FILE = SRC / "engram_tool_writes.py"
FLAG_KEY = "updates_via_owner"
ABSENT = object()

#: The ONE hand-written list of the unit's tools. Everything else is generated from the registries.
EXPECTED = frozenset({
    "engram_update_task", "engram_update_lesson", "engram_update_person", "engram_set_trust_tier",
    "engram_set_person_lineage", "engram_add_special_moment", "engram_activate_goal", "engram_deactivate_goal",
    "engram_link_about", "engram_add_edge", "engram_remove_edge", "engram_retype_edge",
    "engram_lesson_register_incident", "engram_register_exemplar",
})
RETRY_CLASS_NAMES = ("refused_if_landed", "converges", "appends")
FIELD_CLASS_NAMES = ("echo", "store_read", "scalar")

#: Reply paths that hold text as it was BEFORE the write. They fit no field class; the design seat has to decide
#: them. The cells give them no class and leave them out of the comparisons that would need one.
BEFORE_WRITE_PATHS = {
    "engram_update_person": ("field_traces_delta.*.prior_value",),
    "engram_update_lesson": ("field_traces_delta.*.prior_value",),
}

PLANT = "PLANT"  # every free text the fixture and the payloads hold carries this token
LEDGER = "owner_write_ledger"
CACHE_FILES = ("error_incidents.json", "cornerstone_anchors.json", "principle_triggers.json",
               "principle-trigger-state.json")
_TS = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(\+00:00|Z)?")


# --- scenarios --------------------------------------------------------------------------------------------


class Scenario:
    """One successful write. `payload(ids)` is what the agent sends; `other(ids)` another valid payload of the
    same tool; `refused(ids)` a payload the tool itself refuses. `subject(ids)` maps a reply key to the value a
    failure reply must carry under it ("*" + n = the value anywhere); `attempted` are tuples of alternatives, one
    of which must appear as a value in the failure reply."""

    def __init__(self, name, tool, payload, other, refused, subject, attempted):
        self.name, self.tool = name, tool
        self.payload, self.other, self.refused = payload, other, refused
        self.subject, self.attempted = subject, attempted

    def __repr__(self):
        return self.name


def _edge(i, src, tgt, rel):
    return {"source_id": i[src], "target_id": i[tgt], "relation": rel}


SCENARIOS = [
    Scenario("update_task", "engram_update_task",
             lambda i: {"task_id": i["task"], "new_status": "active"},
             lambda i: {"task_id": i["task"], "new_status": "blocked"},
             lambda i: {"task_id": i["task"], "new_status": "bogus"},
             lambda i: {"task_id": i["task"]}, [("active",)]),
    Scenario("update_task_note", "engram_update_task",
             lambda i: {"task_id": i["task"], "new_status": "active", "note": f"{PLANT}-note"},
             lambda i: {"task_id": i["task"], "new_status": "done", "note": f"{PLANT}-note-other"},
             lambda i: {"task_id": "no-such-node", "new_status": "active", "note": f"{PLANT}-note"},
             lambda i: {"task_id": i["task"]}, [("active",), (f"{PLANT}-note",)]),
    Scenario("update_lesson", "engram_update_lesson",
             lambda i: {"node_id": f"  {i['lesson']}  ", "updates": {"scaffolding_nudge": f"{PLANT}-new-nudge"},
                        "reason": f"{PLANT}-reason"},
             lambda i: {"node_id": i["lesson"], "updates": {"scaffolding_nudge": f"{PLANT}-other-nudge"}},
             lambda i: {"node_id": i["person"], "updates": {"scaffolding_nudge": "x"}},
             lambda i: {"*1": i["lesson"]}, [(f"{PLANT}-new-nudge",)]),
    Scenario("update_person", "engram_update_person",
             lambda i: {"node_id": f"{i['person']}  ",
                        "updates": {"relation": f"{PLANT}-relation", "aliases": f" {PLANT}-al , {PLANT}-bea "},
                        "reason": f"{PLANT}-reason"},
             lambda i: {"node_id": i["person"], "updates": {"pronouns": f"{PLANT}-pronouns"}},
             lambda i: {"node_id": i["person"], "updates": {"trust_tier": "our_side"}},
             lambda i: {"*1": i["person"]}, [(f"{PLANT}-relation",)]),
    Scenario("set_trust_tier", "engram_set_trust_tier",
             lambda i: {"target_pn": i["person"], "tier": "known_external"},
             lambda i: {"target_pn": i["person"], "tier": "suspect"},
             lambda i: {"target_pn": i["person"], "tier": "our_side"},
             lambda i: {"*1": i["person"]}, [("known_external",)]),
    Scenario("set_person_lineage", "engram_set_person_lineage",
             lambda i: {"target_pn": i["person"], "model_id": "claude-opus-4-8"},
             lambda i: {"target_pn": i["person"], "model_id": "claude-sonnet-4-6"},
             lambda i: {"target_pn": i["person"], "model_id": ""},
             lambda i: {"*1": i["person"]}, [("claude-opus-4-8", "claude-opus")]),
    Scenario("add_special_moment", "engram_add_special_moment",
             lambda i: {"person_id": i["person"], "node_id": f" {i['o0']} ", "description": f"  {PLANT}-moment  "},
             lambda i: {"person_id": i["person"], "node_id": i["o1"], "description": f"{PLANT}-other-moment"},
             lambda i: {"person_id": i["person"], "node_id": "no-such-node", "description": f"{PLANT}-moment"},
             lambda i: {"*1": i["person"]}, [(f"{PLANT}-moment",)]),
    Scenario("activate_goal", "engram_activate_goal",
             lambda i: {"goal_id": i["goal_paused"], "reason": f"{PLANT}-reason"},
             lambda i: {"goal_id": i["goal_paused"], "reason": f"{PLANT}-other-reason"},
             lambda i: {"goal_id": i["goal"]},
             lambda i: {"*1": i["goal_paused"]}, [("active",)]),
    Scenario("deactivate_goal", "engram_deactivate_goal",
             lambda i: {"goal_id": i["goal"], "reason": f"{PLANT}-reason"},
             lambda i: {"goal_id": i["goal"], "reason": f"{PLANT}-other-reason"},
             lambda i: {"goal_id": i["goal_paused"]},
             lambda i: {"*1": i["goal"]}, [("paused",)]),
    Scenario("link_about", "engram_link_about",
             lambda i: {"node_id": i["o6"], "person_id": i["person"]},
             lambda i: {"node_id": i["o7"], "person_id": i["person"]},
             lambda i: {"node_id": i["o6"], "person_id": i["o0"]},
             lambda i: {"*1": i["o6"], "*2": i["person"]}, [("about",)]),
    Scenario("add_edge", "engram_add_edge",
             lambda i: _edge(i, "o6", "lesson", "exemplifies"),
             lambda i: _edge(i, "o7", "lesson", "exemplifies"),
             lambda i: _edge(i, "o6", "lesson", "supersedes"),
             lambda i: _edge(i, "o6", "lesson", "exemplifies"), [("exemplifies",)]),
    Scenario("remove_edge", "engram_remove_edge",
             lambda i: _edge(i, "o1", "lesson", "exemplifies"),
             lambda i: _edge(i, "o2", "lesson", "exemplifies"),
             lambda i: _edge(i, "o1", "lesson", "cites"),
             lambda i: _edge(i, "o1", "lesson", "exemplifies"), [("exemplifies",)]),
    Scenario("retype_edge_confidence", "engram_retype_edge",
             lambda i: {**_edge(i, "derivation", "o4", "derives_from"), "new_relation": "about",
                        "reason": f"{PLANT}-reason"},
             lambda i: {**_edge(i, "derivation", "o3", "derives_from"), "new_relation": "about",
                        "reason": f"{PLANT}-reason"},
             lambda i: {**_edge(i, "derivation", "o4", "derives_from"), "new_relation": "about", "reason": ""},
             lambda i: {"source_id": i["derivation"], "target_id": i["o4"]}, [("derives_from",), ("about",)]),
    Scenario("retype_edge_rebuild", "engram_retype_edge",
             lambda i: {**_edge(i, "o5", "lesson", "cites"), "new_relation": "exemplifies",
                        "reason": f"{PLANT}-reason"},
             lambda i: {**_edge(i, "o5", "lesson", "cites"), "new_relation": "about", "reason": f"{PLANT}-reason"},
             lambda i: {**_edge(i, "o5", "lesson", "cites"), "new_relation": "exemplifies", "reason": ""},
             lambda i: {"source_id": i["o5"], "target_id": i["lesson"]}, [("cites",), ("exemplifies",)]),
    Scenario("lesson_register_incident", "engram_lesson_register_incident",
             lambda i: {"lesson_id": i["lesson"], "incident_id": i["o7"], "note": f"{PLANT}-note"},
             lambda i: {"lesson_id": i["lesson"], "incident_id": i["o6"], "note": f"{PLANT}-note"},
             lambda i: {"lesson_id": i["lesson"], "incident_id": "no-such-node"},
             lambda i: {"target_id": i["lesson"], "*1": i["o7"]}, [(f"{PLANT}-note",)]),
    Scenario("register_exemplar", "engram_register_exemplar",
             lambda i: {"target_id": i["cornerstone"], "exemplar_id": i["o0"], "note": f"{PLANT}-note"},
             lambda i: {"target_id": i["cornerstone"], "exemplar_id": i["o1"], "note": f"{PLANT}-note"},
             lambda i: {"target_id": i["o1"], "exemplar_id": i["o0"]},
             lambda i: {"target_id": i["cornerstone"], "*1": i["o0"]}, [(f"{PLANT}-note",)]),
]
assert {s.tool for s in SCENARIOS} == EXPECTED

#: Calls that succeed without writing (the tool's own "nothing to do" replies). Used by the equality cells only.
NOOPS = [
    ("add_edge_exists", "engram_add_edge", lambda i: _edge(i, "o1", "lesson", "exemplifies")),
    ("remove_edge_absent", "engram_remove_edge", lambda i: _edge(i, "o6", "lesson", "exemplifies")),
    ("link_about_again", "engram_link_about", lambda i: {"node_id": i["o5"], "person_id": i["person"]}),
    ("register_exists", "engram_register_exemplar",
     lambda i: {"target_id": i["lesson"], "exemplar_id": i["o1"]}),
    ("incident_exists", "engram_lesson_register_incident",
     lambda i: {"lesson_id": i["lesson"], "incident_id": i["o1"]}),
]


def scenario(name: str) -> Scenario:
    return next(s for s in SCENARIOS if s.name == name)


# --- the module under test --------------------------------------------------------------------------------


def tool_writes():
    """`engram_tool_writes`, or an assertion that says what is missing."""
    assert MODULE_FILE.exists(), "src/engram/engram_tool_writes.py does not exist: the write bodies and their " \
                                 "registries have not been built"
    return importlib.import_module("engram_tool_writes")


# --- the store --------------------------------------------------------------------------------------------


class Env:
    """A real server over scratch homes. One template store is built with the real tools (flag OFF); `arm()`
    copies it, so two arms start from identical ids and timestamps. The `server` / `engram*` modules are fresh
    for this Env and restored afterwards."""

    def __init__(self):
        def mine(k):
            return k == "server" or k.startswith(("engram_", "engramd_"))

        self._mine = mine
        self._saved = {k: v for k, v in sys.modules.items() if mine(k)}
        for k in self._saved:
            del sys.modules[k]
        self.mp = pytest.MonkeyPatch()
        self.mp.setenv("ENGRAM_NO_EMBEDDINGS", "1")
        self.mp.setenv("ENGRAM_NO_POLARITY", "1")
        self.base = Path(tempfile.mkdtemp(prefix="s41-"))
        self.template = self.base / "t"
        self.mp.setenv("ENGRAM_HOME", str(self.template))
        import server
        import engramd_client as ec
        import engramd_owner as eo
        import engramd_ledger as lg
        self.srv, self.ec, self.eo, self.lg = server, ec, eo, lg
        self.core = sys.modules["engram_core"]
        self._n = 0
        self.home = self.template
        self.ids = self._build()

    def _ok(self, tool, **payload) -> dict:
        reply = json.loads(getattr(self.srv, tool)(payload_json=json.dumps(payload)))
        assert "error" not in reply, (tool, reply)
        return reply

    def _build(self) -> dict:
        self.srv._configure_paths(str(self.template))
        self.srv._ensure_data_dir()
        i = {}
        for n in range(8):
            i[f"o{n}"] = self._ok(
                "engram_add_observation", url=f"https://example.com/s41-{n}", title="S41 source",
                quoted_text=f"Fixture claim number {n}.", interpretation="Test interpretation.",
                claim=f"Fixture claim number {n}.", quote_type="attributed_analysis")["observation_id"]
        self._ok("engram_add_person", name="Fx", is_self=True)
        i["person"] = self._ok("engram_add_person", name=f"Gia {PLANT}-name")["person_id"]
        i["lesson"] = self._ok(
            "engram_add_lesson", claim=f"{PLANT}-lesson read the output first.",
            incident_ids=f"{i['o1']},{i['o2']}", scaffolding_nudge=f"{PLANT}-old-nudge",
            logical_chain="Both incidents skipped the output.")["lesson_id"]
        i["cornerstone"] = self._ok(
            "engram_add_cornerstone", tag="fixture", title=f"{PLANT}-cornerstone", new_frame=f"{PLANT}-new-frame",
            prior_frame="old frame", triggering_experience="a fixture", supporting_ids=i["o3"])["cornerstone_id"]
        i["goal"] = self._ok("engram_add_goal", claim=f"{PLANT}-goal one", motivation="fixture")["goal_id"]
        i["goal_paused"] = self._ok("engram_add_goal", claim=f"{PLANT}-goal two", motivation="fixture")["goal_id"]
        self._ok("engram_deactivate_goal", goal_id=i["goal_paused"], reason="paused by the fixture")
        i["task"] = self._ok("engram_add_task", description=f"{PLANT}-task claim", goal_id=i["goal"])["task_id"]
        i["derivation"] = self._ok(
            "engram_derive", claim="Fixture derivation.", supporting_ids=[i["o3"], i["o4"]],
            logical_chain="Both fixture claims hold.", reasoning_type="deductive_modus_ponens")["derivation_id"]
        self._ok("engram_link_about", node_id=i["o5"], person_id=i["person"])
        conn = sqlite3.connect(str(self.template / "knowledge.db"))
        try:
            # a loose `cites` (legacy shape) for the retype-into-exemplifies path, and a stale support_lost
            # marker so register_exemplar runs its discharge inside the same call
            conn.execute("INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, 'cites', ?)",
                         (i["o5"], i["lesson"], "2026-01-01T00:00:00+00:00"))
            meta = json.loads(conn.execute("SELECT metadata FROM nodes WHERE id=?",
                                           (i["cornerstone"],)).fetchone()[0] or "{}")
            meta["support_lost"] = True
            conn.execute("UPDATE nodes SET metadata=? WHERE id=?", (json.dumps(meta), i["cornerstone"]))
            conn.commit()
        finally:
            conn.close()
        self.core._rebuild_incidents_cache()
        self.core._rebuild_cornerstone_anchors_cache()
        self.core._rebuild_principle_triggers()
        self._checkpoint(self.template)
        return i

    @staticmethod
    def _checkpoint(home):
        conn = sqlite3.connect(str(home / "knowledge.db"))
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()

    #: Total seconds `arm()` and `close()` wait for a running snapshot worker; None is the teardown's own bound.
    worker_stop_bound_s = None
    #: Workers that did not stop in time, as (thread, home it belongs to). One list for every Env of the process,
    #: and the only record: the worker module's own `_worker_thread` is reset and reused by other code.
    _stuck_workers: list = []

    def _stop_worker(self) -> None:
        """Stop the async snapshot worker before the home is left. It reads its paths live, so a job still running
        would write into the next home's queue. Does nothing when no worker is running or refused; raises when one
        will not stop in time, and on every later call while that thread is alive."""
        stuck = Env._stuck_workers
        stuck[:] = [(thread, home) for thread, home in stuck if thread.is_alive()]
        if not stuck:
            worker = sys.modules.get("engram_snapshot_worker")
            thread = getattr(worker, "_worker_thread", None)
            if thread is None or not thread.is_alive():
                return
            # Imported here: conftest rewrites ENGRAM_HOME on import, and child processes import this module too.
            from conftest import _stop_and_reset_snapshot_worker

            bound = self.worker_stop_bound_s
            limits = {} if bound is None else {"first_join_s": min(2.0, bound), "bound_s": bound}
            _stop_and_reset_snapshot_worker(f"Env leaving {self.home}", **limits)
            if not thread.is_alive():
                return
            stuck.append((thread, self.home))
        raise RuntimeError(f"the snapshot worker of the old home {stuck[0][1]} is still running")

    def arm(self) -> Path:
        """A new copy of the template, made the current home. The old home's snapshot worker is stopped first.
        No other thread may take a checkpoint while this runs."""
        self._stop_worker()
        self._n += 1
        home = self.base / f"a{self._n}"
        shutil.copytree(self.template, home, ignore=shutil.ignore_patterns("run", "*.sock", "*.pid"))
        self.home = home
        self.mp.setenv("ENGRAM_HOME", str(home))
        self.srv._configure_paths(str(home))
        # The copy is a store that is already set up. Without this, the first direct open of each new path runs the
        # one-time setup again (cache rebuilds, the embedding restore flag), which the flag-ON server never does,
        # so the two arms would differ by the setup and not by the tool.
        self.core._db_setup_done_paths.add(str((home / "knowledge.db").resolve()))
        # Likewise the server's once-per-path schema bootstrap, which rebuilds principle_triggers.json on the first
        # tool call on a path: without this every call on an armed copy looks like it writes a cache.
        self.srv._schema_bootstrap_paths.add(str((home / "knowledge.db").resolve()))
        return home

    def close(self):
        """Stop the snapshot worker, then undo this Env. The undo runs also when the stop raises."""
        try:
            self._stop_worker()
        finally:
            self.mp.undo()
            for k in [k for k in sys.modules if self._mine(k)]:
                del sys.modules[k]
            sys.modules.update(self._saved)
            shutil.rmtree(self.base, ignore_errors=True)

    # -- flag, calls, owner -------------------------------------------------------------------------------
    def set_flag(self, value):
        path = self.home / "config.json"
        cfg = json.loads(path.read_text()) if path.exists() else {}
        section = cfg.setdefault("engramd", {})
        if value is ABSENT:
            section.pop(FLAG_KEY, None)
        else:
            section[FLAG_KEY] = value
        path.write_text(json.dumps(cfg), encoding="utf-8")

    def text(self, scen_or_payload) -> str:
        payload = scen_or_payload(self.ids) if callable(scen_or_payload) else scen_or_payload
        return json.dumps(payload)

    def call(self, tool: str, payload_json: str) -> str:
        return getattr(self.srv, tool)(payload_json=payload_json)

    @contextlib.contextmanager
    def owner(self, **kw):
        """An owner on the current home, its dispatch recorded in `.seen` as (method, params)."""
        o = self.eo.EngramdOwner(self.home, **kw)
        o.start(install_signal_handlers=False)
        o.seen = []
        real = o._dispatch

        def recording(request, deadline):
            o.seen.append((request.get("method"), request.get("params")))
            return real(request, deadline)

        o._dispatch = recording
        try:
            yield o
        finally:
            o.stop()

    @contextlib.contextmanager
    def on(self):
        """A fresh arm, flag ON, with its owner."""
        self.arm()
        self.set_flag(True)
        with self.owner() as o:
            yield o

    @contextlib.contextmanager
    def pinned_request_id(self, rid: str):
        """Every write the server sends carries `rid`, so a second identical call is a REPLAY."""
        real = self.ec.write

        def write(method, params, **kw):
            if "request_id" in params:
                params = {**params, "request_id": rid}
            kw["request_id"] = rid
            return real(method, params, **kw)

        with pytest.MonkeyPatch.context() as m:
            m.setattr(self.ec, "write", write)
            yield


def served(owner) -> list:
    return [m for m, _ in owner.seen]


def asked_owner(owner, tool: str):
    """The call went through the owner: the identity ping, then the tool op. Without this a flag-ON cell would
    pass on a server that ignores the flag."""
    got = served(owner)
    assert got == ["ping", tool], f"flag ON: the owner was not asked to run {tool}; it served {got}"


# --- reading the store --------------------------------------------------------------------------------------


def store_rows(home: Path) -> dict:
    """Every ordinary table's rows (timestamps blanked), the write ledger excluded (flag OFF has none: a named
    difference between the arms). Full-text and vector tables are left out."""
    conn = sqlite3.connect(f"{(home / 'knowledge.db').as_uri()}?mode=ro", uri=True)
    try:
        names = [n for n, sql in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table'")
                 if not str(sql).upper().startswith("CREATE VIRTUAL") and not n.startswith("sqlite_")
                 and "fts" not in n and "vec" not in n and n != LEDGER]
        return {n: sorted(_TS.sub("<TS>", repr(r)) for r in conn.execute(f'SELECT * FROM "{n}"')) for n in names}
    finally:
        conn.close()


def integrity_ok(home: Path) -> bool:
    conn = sqlite3.connect(str(home / "knowledge.db"))
    try:
        return conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def query(home: Path, sql: str, args=()) -> list:
    conn = sqlite3.connect(str(home / "knowledge.db"))
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def execute(home: Path, sql: str, args=()) -> None:
    conn = sqlite3.connect(str(home / "knowledge.db"))
    try:
        conn.execute(sql, args)
        conn.commit()
    finally:
        conn.close()


def metadata(home: Path, node_id: str) -> dict:
    return json.loads(query(home, "SELECT metadata FROM nodes WHERE id=?", (node_id,))[0][0])


def ledger_rows(home: Path, method: str) -> list:
    conn = sqlite3.connect(str(home / "knowledge.db"))
    try:
        cur = conn.execute(f"SELECT * FROM {LEDGER} WHERE method = ?", (method,))
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        conn.close()


def cache_bytes(home: Path) -> dict:
    return {n: ((home / n).read_bytes() if (home / n).exists() else None) for n in CACHE_FILES}


def normalised(text: str, home: Path) -> str:
    return _TS.sub("<TS>", text.replace(str(home), "<HOME>"))


# --- reading replies ----------------------------------------------------------------------------------------


def leaf_paths(value, prefix=()):
    """(dot path, leaf value) for every leaf; a list level adds nothing to the path."""
    if isinstance(value, dict) and value:
        for k, v in value.items():
            yield from leaf_paths(v, prefix + (str(k),))
    elif isinstance(value, list) and value:
        for v in value:
            yield from leaf_paths(v, prefix)
    else:
        yield ".".join(prefix), value


def path_matches(pattern: str, path: str) -> bool:
    """True when `pattern` covers `path` or a parent of it."""
    a, b = pattern.split("."), path.split(".")
    return len(a) <= len(b) and all(x in ("*", y) for x, y in zip(a, b))


def all_keys(value) -> set:
    if isinstance(value, dict):
        return set(value).union(*(all_keys(v) for v in value.values()), set())
    if isinstance(value, list):
        return set().union(*(all_keys(v) for v in value), set())
    return set()


def without_before_write(tool: str, text: str) -> dict:
    """The reply with the undecided before-write fields removed."""
    reply = json.loads(text)
    if tool in BEFORE_WRITE_PATHS and isinstance(reply.get("field_traces_delta"), dict):
        for entry in reply["field_traces_delta"].values():
            entry.pop("prior_value", None)
    return reply


# --- the server-side open spy -------------------------------------------------------------------------------


class OpenSpy:
    """Opens of knowledge.db (and `core._get_db` asks) on THIS thread, the schema bootstrap excepted. The
    owner's threads in the same process have other ids."""

    def __init__(self, env: Env, mp: pytest.MonkeyPatch):
        self.records, self.tid = [], threading.get_ident()
        real_connect, real_get_db = sqlite3.connect, env.core._get_db

        def note(kind):
            names = [f.name for f in traceback.extract_stack()[:-2]]
            if threading.get_ident() == self.tid and "_ensure_schema_bootstrap" not in names:
                self.records.append((kind, names[-4:]))

        def spy_connect(*a, **k):
            if "knowledge.db" in (str(a[0]) if a else str(k.get("database", ""))):
                note("connect")
            return real_connect(*a, **k)

        def spy_get_db(*a, **k):
            note("get_db")
            return real_get_db(*a, **k)

        mp.setattr(sqlite3, "connect", spy_connect)
        mp.setattr(env.core, "_get_db", spy_get_db)


# --- wire and fake owner ------------------------------------------------------------------------------------


def wire(owner, method: str, params: dict, rid: str, timeout: float = 8.0, contract_version: str = "") -> dict:
    """One request on the owner's socket; the whole reply envelope."""
    import engramd_client as ec

    msg = {"contract_version": contract_version or ec.CONTRACT_VERSION, "method": method, "params": params,
           "request_id": rid}
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(owner.socket_path))
        s.sendall((json.dumps(msg) + "\n").encode("utf-8"))
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    finally:
        s.close()
    if not data.endswith(b"\n"):
        raise ConnectionError("the owner closed without a reply")
    return json.loads(data.decode("utf-8"))


class FakeOwner:
    """A listener on the home's owner socket. `ping` answers `ping_result`; every other request is recorded and
    the connection is closed with no reply."""

    def __init__(self, env: Env, ping_result):
        self.path = env.ec.socket_path_for_home(env.home)
        self.ping_result, self.requests = ping_result, []
        os.makedirs(self.path.parent, mode=0o700, exist_ok=True)
        if self.path.exists():
            self.path.unlink()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(str(self.path))
        self.sock.listen(8)
        self.sock.settimeout(0.1)
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except (socket.timeout, OSError):
                continue
            try:
                conn.settimeout(2.0)
                data = b""
                while b"\n" not in data:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                req = json.loads(data.decode())
                self.requests.append(req)
                if req.get("method") == "ping":
                    conn.sendall((json.dumps({"status": "ok", "result": self.ping_result}) + "\n").encode())
            except Exception:
                pass
            finally:
                conn.close()

    def methods(self):
        return [r.get("method") for r in self.requests]

    def close(self):
        self._stop.set()
        self.thread.join(timeout=3)
        self.sock.close()
        with contextlib.suppress(OSError):
            self.path.unlink()
