"""Cells for #5297 (unit S-3a of #2652), phase 1: the FOUR pure-read tools run in the owner.

Written BEFORE the implementation (contract-first). The four tools: engram_stats, engram_list_focused,
engram_focus_sets, engram_list.
NOT moved (they stay on the server, asserted absent from the owner): engram_query_pattern (two of its
patterns embed text and the owner has no embedder; it moves with S-3b), engram_surface, engram_sign,
engram_cascade_frontier, and three tools the design seat and the merge seat took out of S-3a on 12-18:
engram_scan_emergence and engram_embedding_cluster (each computes pairwise cosine similarity, which the owner's
statement deadline cannot stop, holding the single tool-read lock for its whole run; scan_emergence is issue 5323,
embedding_cluster uses the one-pass similarity matrix and has not joined yet) and engram_diagnose (not a pure store
read: it starts a git subprocess and reads the calling process's inputs; issue 5297 ruling). One parametrised
exclusion guard pins the three.

The contract (design seat ruling B, three conditions; design note v2 decisions D1-D3):
  * The four bodies live, byte for byte, in `engram_tool_reads` (a module that imports neither `server`
    nor `fastmcp`); the decorated wrappers stay in `server` with the same name, signature and docstring.
  * Flag `engramd.tool_reads_via_owner` (default OFF, read through `engramd_owner_flags.flag_on` only):
    OFF runs the body in this process; ON asks the owner. ON never falls back to a direct read.
  * ON, before any tool op: a store-identity check on the ping (`realpath` on both sides).
  * The owner runs the bare body under `engram_core.lend_connection` with a READ `LentConnection` over a
    dedicated, lazily opened `query_only` connection.

Cells (each names the ONE guard it pins; the mutants of the PR are named in the comments):
  3a   old = new            OFF vs ON through a real owner, byte-equal under a written normalisation, equal
                            stores; every ON run is under the EMBEDDER TRAP (m11)
  3a-pin  bodies byte-pinned  (m3: a body moved with one changed character)
  3b   zero direct opens    the moved bodies open knowledge.db zero times in the server process; the schema
                            bootstrap is the named exception and is bounded to once per path
  4    owner down           `unavailable` with both guidance fields (m1 fallback, m8 empty field)
  5    refusing / timing out `rejected` vs `unavailable` (m9 swapped)
  5b   store identity       (m2 DB_PATH-only shortcut, m10 no realpath)
  8    latency (opt-in)     A/A then A/B, per family, interval gate (Amendment 1)
  schema / import weight / method table / write attempt / owner lifecycle / flag sweep
"""
from __future__ import annotations

import ast
import inspect
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import platform
import random
import socket
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import traceback
from pathlib import Path

import pytest

from _owner_platform import requires_linux_owner

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
SRC = REPO / "src" / "engram"
FIXTURES = TESTS / "fixtures"
SCHEMA_FIXTURE = FIXTURES / "s3a_tool_schema_5297.json"
BODY_PINS_FIXTURE = FIXTURES / "s3a_body_pins_5297.json"

FLAG_KEY = "tool_reads_via_owner"
ABSENT = object()

# tool -> takes a payload_json string argument
TOOLS = {
    "engram_stats": True,
    "engram_list_focused": False,
    "engram_focus_sets": False,
    "engram_list": True,
}
# Registered nowhere in the owner (asserted absent from its method table). engram_query_pattern leaves S-3a
# whole (two patterns embed text); engram_sign and engram_cascade_frontier read the calling process's environment or
# ask the owner. The EXCLUDED three stay server-side, exactly as on dev: scan_emergence and embedding_cluster
# compute pairwise similarity, which the owner's statement deadline cannot stop, diagnose is not a pure store read (it starts a
# git subprocess and reads the calling process's inputs). All of them are untouched controls.
EXCLUDED = ("engram_scan_emergence", "engram_embedding_cluster", "engram_diagnose")
CONTROLS = ("engram_query_pattern", "engram_surface", "engram_sign", "engram_cascade_frontier") + EXCLUDED

# ---- the payload sequence per tool: (payload or None, expect_error) ----------------------------------------
# `@ids` is replaced by the fixture's node ids. An invalid-JSON payload and an unknown field are in every
# payload-taking tool's sequence, so `_parse_payload`'s own error replies are compared byte for byte too.
SEQUENCE = {
    "engram_stats": [
        ("{}", False), ('{"mode": "7-turn"}', False), ('{"sections": ["structure", "edges"]}', False),
        ("not json", True), ('{"bogus": 1}', False),  # engram_stats ignores unknown fields (measured on dev)
        ('{"mode": "bogus"}', True),
    ],
    # the three EXCLUDED tools are not moved (controls): their payloads drive the exclusion guard, the family control
    # and the volatile-field cell, never cell 3a
    "engram_diagnose": [(None, False)],
    "engram_scan_emergence": [
        ("", False), ("{}", False),
        ('{"min_cluster_size": 2, "similarity_threshold": 0.5, "focus": "all"}', False),
        ("not json", True), ('{"bogus": 1}', True),
    ],
    "engram_list_focused": [(None, False)],
    "engram_focus_sets": [(None, False)],
    "engram_list": [
        ("{}", False), ('{"node_type": "observation_factual", "limit": 3}', False),
        ('{"sort_by": "created", "limit": 2}', False), ("not json", True), ('{"bogus": 1}', True),
    ],
    "engram_embedding_cluster": [  # an EXCLUDED tool: the exclusion guard and the family control use the first payload
        ('{"node_ids": "@ids"}', False), ('{"node_ids": "@ids", "threshold": 0.9}', False),
        ("not json", True), ('{"bogus": 1}', True), ('{"node_ids": "@ids", "threshold": 7}', True),
    ],
}

# ---- the normalisation of cell 3a: EVERY volatile field, by name; nothing else may differ -------------------
# Two fields, by path (measured: the SAME arm run twice, one second apart, differs in these and nowhere else):
#   engram_diagnose  /tool_timing        read from the server's own timing database, which the SERVER-side timing
#                                        wrapper writes after every tool call (tool_timing stays server-side), so
#                                        two calls differ in its call counts (diagnose is EXCLUDED from S-3a now; the
#                                        exclusion guard compares its flag-ON and flag-OFF replies under this);
#   engram_stats     /window/cutoff_iso  "now minus N hours" of the requested window (mode != "all"): a clock reading.
VOLATILE_PATHS = {
    "engram_diagnose": (("tool_timing",),),
    "engram_stats": (("window", "cutoff_iso"),),
}


def normalise(tool: str, text: str) -> str:
    try:
        obj = json.loads(text)
    except ValueError:
        return text
    for path in VOLATILE_PATHS.get(tool, ()):
        node = obj
        for key in path[:-1]:
            node = node.get(key) if isinstance(node, dict) else None
        if isinstance(node, dict):
            node.pop(path[-1], None)
    return json.dumps(obj)


# ===================================================================================================== fixture


class Env:
    """A real server wired to a scratch store (a few nodes, a self person, a focus list, a saved set, embeddings
    on five nodes), plus helpers. Module state of `server` and every `engram_*` module is swapped for a fresh
    import and restored afterwards, so no other file sees this one's modules."""

    def __init__(self, n_obs: int = 8):
        self.n_obs = n_obs
        self._saved = {k: v for k, v in sys.modules.items() if k == "server" or k.startswith("engram_")}
        for k in self._saved:
            del sys.modules[k]
        self.mp = pytest.MonkeyPatch()
        self.mp.setenv("ENGRAM_NO_EMBEDDINGS", "1")
        self.mp.setenv("ENGRAM_NO_POLARITY", "1")
        import server
        self.srv = server
        self.core = sys.modules["engram_core"]
        # Not `.resolve()`d: the owner socket lives under the home and a macOS TMPDIR is already long
        # (the AF_UNIX path limit is 103 bytes there); the identity check resolves both sides itself.
        self.base = Path(tempfile.mkdtemp(prefix="s3a-"))
        self.home = self.base / "h"
        server._configure_paths(str(self.home))
        server._ensure_data_dir()
        self.ids = []
        for i in range(n_obs):
            r = json.loads(server.engram_add_observation(payload_json=json.dumps({
                "url": f"https://example.com/s3a{i}", "title": "S3a source",
                "quoted_text": f"Fixture claim number {i}.", "interpretation": "Test interpretation.",
                "claim": f"Fixture claim number {i}.", "quote_type": "attributed_analysis"})))
            assert "observation_id" in r, r
            self.ids.append(r["observation_id"])
        assert json.loads(server.engram_add_person(payload_json=json.dumps({"name": "Fx", "is_self": True})))
        for nid in self.ids[:5]:
            assert json.loads(server.engram_link_about(payload_json=json.dumps({"node_id": nid})))["status"] == "linked"
        d = json.loads(server.engram_derive(payload_json=json.dumps({
            "claim": "Fixture derivation.", "supporting_ids": self.ids[:2],
            "logical_chain": "Both fixture claims hold.", "reasoning_type": "deductive_modus_ponens"})))
        assert "derivation_id" in d, d
        conn = sqlite3.connect(str(self.home / "knowledge.db"))
        vecs = {0: [1, 0.1, 0, 0, 0, 0, 0, 0], 1: [0.9, 0.2, 0, 0, 0, 0, 0, 0], 2: [1, 0, 0.1, 0, 0, 0, 0, 0],
                3: [0, 1, 0, 0, 0, 0, 0, 0], 4: [0, 0.9, 0.1, 0, 0, 0, 0, 0]}
        for k, v in vecs.items():
            conn.execute("UPDATE nodes SET embedding=? WHERE id=?", (json.dumps(v), self.ids[k]))
        conn.commit()
        conn.close()
        server.engram_focus(payload_json=json.dumps({"node_ids": self.ids[0], "reason": "fixture"}))
        server.engram_focus_save(payload_json=json.dumps({"name": "fxset"}))
        self.set_flag(ABSENT)
        import engramd_client as ec
        import engramd_owner as eo
        self.ec, self.eo = ec, eo

    # -- flag --------------------------------------------------------------------------------------
    def set_flag(self, value):
        """value: True / False / any other JSON value (written as is) / ABSENT (key removed)."""
        path = self.home / "config.json"
        cfg = json.loads(path.read_text()) if path.exists() else {}
        section = cfg.setdefault("engramd", {})
        if value is ABSENT:
            section.pop(FLAG_KEY, None)
        else:
            section[FLAG_KEY] = value
        tmp = path.with_name("config.json.tmp")
        tmp.write_text(json.dumps(cfg), encoding="utf-8")
        os.replace(tmp, path)

    # -- calls ---------------------------------------------------------------------------------------
    def payload(self, text):
        if text is None:
            return None
        return text.replace('"@ids"', json.dumps(self.ids))

    def call(self, tool: str, payload):
        fn = getattr(self.srv, tool)
        return fn() if payload is None else fn(payload_json=payload)

    def tool_reads(self):
        return sys.modules["engram_tool_reads"]

    # -- the store ---------------------------------------------------------------------------------
    def digest(self) -> str:
        """sha256 of the whole logical dump of the store, through a read-only connection of its own."""
        conn = sqlite3.connect(f"{(self.home / 'knowledge.db').as_uri()}?mode=ro", uri=True)
        try:
            # On an interpreter that can load the vector extension, the store carries the vec0 virtual table, and a
            # plain connection cannot dump it ("no such module: vec0"): load the extension when it is importable.
            try:
                import sqlite_vec
                conn.enable_load_extension(True)
                sqlite_vec.load(conn)
                conn.enable_load_extension(False)
            except (ImportError, AttributeError, sqlite3.OperationalError):
                pass  # no loadable extension on this interpreter: the store then has no vec0 table either
            h = hashlib.sha256()
            for line in conn.iterdump():
                h.update(line.encode("utf-8", "surrogatepass"))
            return h.hexdigest()
        finally:
            conn.close()

    # -- an owner on this home ---------------------------------------------------------------------
    @contextlib.contextmanager
    def owner(self, **kw):
        o = self.eo.EngramdOwner(self.home, **kw)
        o.start(install_signal_handlers=False)
        try:
            yield o
        finally:
            o.stop()

    def close(self):
        self.mp.undo()
        for k in [k for k in sys.modules if k == "server" or k.startswith("engram_")]:
            del sys.modules[k]
        sys.modules.update(self._saved)
        import shutil
        shutil.rmtree(self.base, ignore_errors=True)


@pytest.fixture(scope="module")
def fx():
    env = Env()
    try:
        yield env
    finally:
        env.close()


@pytest.fixture(autouse=True)
def _flag_off_between_cells(request):
    """Every cell starts with the flag key absent (= OFF) and the embedder untouched."""
    if "fx" in request.fixturenames:
        request.getfixturevalue("fx").set_flag(ABSENT)
    yield


# ---- spies --------------------------------------------------------------------------------------------------


class OpenSpy:
    """Counts how often THIS thread (the server's side of the call) opens knowledge.db or asks for a
    connection through `core._get_db`, each record carrying the stack so it can be attributed:
      * `from_body`   : a frame of `engram_tool_reads.py` is on the stack (a MOVED body asked);
      * `in_call`     : any record on the calling thread (between the wrapper's entry and its return);
      * `bootstrap`   : the records whose stack holds `_ensure_schema_bootstrap` (the named exception);
      * `attributed`  : in_call minus bootstrap: what the bodies are accountable for.
    The owner runs in this process on its own threads: its records carry another thread id and are not the
    server's."""

    def __init__(self, fx: Env, mp: pytest.MonkeyPatch):
        self.records = []
        self.tid = threading.get_ident()
        real_connect = sqlite3.connect
        real_get_db = fx.core._get_db
        spy = self

        def rec(kind):
            stack = [(os.path.basename(f.filename), f.name) for f in traceback.extract_stack()[:-2]]
            spy.records.append((kind, threading.get_ident(), stack))

        def spy_connect(*a, **k):
            target = str(a[0]) if a else str(k.get("database", ""))
            if "knowledge.db" in target:
                rec("connect")
            return real_connect(*a, **k)

        def spy_get_db(*a, **k):
            rec("get_db")
            return real_get_db(*a, **k)

        mp.setattr(sqlite3, "connect", spy_connect)
        mp.setattr(fx.core, "_get_db", spy_get_db)

    def _mine(self):
        return [r for r in self.records if r[1] == self.tid]

    @property
    def in_call(self):
        return self._mine()

    @property
    def bootstrap(self):
        return [r for r in self._mine() if any(name == "_ensure_schema_bootstrap" for _, name in r[2])]

    @property
    def attributed(self):
        return [r for r in self._mine() if not any(name == "_ensure_schema_bootstrap" for _, name in r[2])]

    @property
    def from_body(self):
        return [r for r in self._mine() if any(fn == "engram_tool_reads.py" for fn, _ in r[2])]


@pytest.fixture
def spy(fx, monkeypatch):
    return OpenSpy(fx, monkeypatch)


# The functions on EmbeddingManager a moved body may call under the trap. MEASURED, not guessed: a runtime trace that
# wrapped every function the class defines (and `core._semantic_search`) and ran each of the four moved tools' payload
# sequence, flag OFF and flag ON through a real owner, found NO call from any of the four. So the allowlist is EMPTY:
# everything defined on the class is trapped, `cosine_similarity` included. (The excluded engram_embedding_cluster
# is the one tool that does reach it: that is why it left S-3a with its pairwise loop.)
TRAP_ALLOWLIST = frozenset()


def embedder_functions(core) -> set:
    """Every non-dunder function (plain, static or class method) defined on `EmbeddingManager`, ENUMERATED AT TEST
    TIME from the class, never from a hand-kept list: a method added later is trapped by default."""
    names = set()
    # Limit: a non-function member (a `property`, say) is not enumerated. None exists today; if one is added that can
    # reach the model, this enumeration must grow to cover it (and the guard cell below will not notice by itself).
    for name, member in vars(core.EmbeddingManager).items():
        if name.startswith("__") and name.endswith("__"):
            continue
        if isinstance(member, (staticmethod, classmethod)) or inspect.isfunction(member):
            names.add(name)
    return names


def trap_embedder(fx: Env, monkeypatch):
    """The EMBEDDER TRAP (design seat, 12-18, amended). The owner has no embedder: a body that reached one would
    silently return empty candidates there. So EVERY function defined on `EmbeddingManager` except the allowlist
    RAISES (never returns False / empty: a quiet trap would let such a body pass), and so does
    `core._semantic_search`. The existing embedder instance and class are patched; no stub object replaces them.
    Returns the set of trapped names, for the guard cell."""
    core = fx.core

    def boom(*a, **k):
        raise AssertionError("EMBEDDER TRAP: a tool body reached the embedder")

    trapped = embedder_functions(core) - TRAP_ALLOWLIST
    for name in sorted(trapped):
        monkeypatch.setattr(core.EmbeddingManager, name, boom)
    monkeypatch.setattr(core, "_semantic_search", boom)
    return trapped


def test_the_trap_covers_every_embedder_function_except_the_allowlist(fx, monkeypatch):
    """Guard cell. The trapped set equals the class's functions minus the allowlist, so a method added to
    `EmbeddingManager` later is trapped by default instead of slipping past a hand-kept list; every trapped function
    raises when called through the EXISTING instance, and the instance is the original object (no stub). The
    allowlist is empty (measured by a runtime trace of the four tools), so `cosine_similarity` is trapped too."""
    core = fx.core
    before_instance = core._embedder
    expected = embedder_functions(core) - TRAP_ALLOWLIST
    trapped = trap_embedder(fx, monkeypatch)
    assert trapped == expected and trapped, (trapped, expected)
    assert {"is_available", "embed", "embed_batch", "_load_model", "revive", "cosine_similarity"} <= trapped, trapped
    assert core._embedder is before_instance
    for name in sorted(trapped):
        with pytest.raises(AssertionError, match="EMBEDDER TRAP"):
            getattr(core._embedder, name)()
    with pytest.raises(AssertionError, match="EMBEDDER TRAP"):
        core._semantic_search()


# ===================================================================================================== 3a


@requires_linux_owner
@pytest.mark.parametrize("tool", sorted(TOOLS))
def test_3a_old_equals_new_through_a_real_owner(fx, tool, monkeypatch):
    """Cell 3a. One fixture store, one payload sequence per tool: the flag-OFF reply (the body in this process)
    equals the flag-ON reply (the body in a real owner, over the socket) byte for byte under `normalise`, and the
    store is equal after both arms. Every ON run is under the embedder trap: a body that needs the embedder
    raises in the owner, the reply is then a `rejected` envelope, and this cell is red (m11)."""
    fx.call("engram_stats", "{}")  # the one-time setup and the schema bootstrap run before the first digest
    before = fx.digest()
    off = {}
    for payload, expect_error in SEQUENCE[tool]:
        p = fx.payload(payload)
        off[payload] = fx.call(tool, p)
        parsed = json.loads(off[payload])
        assert ("error" in parsed) == expect_error, (tool, payload, off[payload][:200])
    assert fx.digest() == before, "the flag-OFF arm changed the store"
    fx.set_flag(True)
    served = []
    with fx.owner() as o:
        real_dispatch = o._dispatch

        def recording_dispatch(request, deadline):
            served.append(request.get("method"))
            return real_dispatch(request, deadline)

        o._dispatch = recording_dispatch
        trap_embedder(fx, monkeypatch)
        for payload, expect_error in SEQUENCE[tool]:
            p = fx.payload(payload)
            on = fx.call(tool, p)
            assert json.loads(on).get("status") not in ("unavailable", "rejected"), (tool, payload, on[:300])
            assert normalise(tool, on) == normalise(tool, off[payload]), (tool, payload)
    # the ON arm really went through the owner: the identity ping, then the tool op, once per call
    assert served == ["ping", tool] * len(SEQUENCE[tool]), served
    assert fx.digest() == before, "the flag-ON arm changed the store"


SCAN_PAYLOAD = '{"min_cluster_size": 2, "similarity_threshold": 0.5, "focus": "all"}'


class RecordingOwner:
    """An owner on this home whose dispatch records every method it is asked for."""

    def __init__(self, o):
        self.served = []
        real_dispatch = o._dispatch

        def recording_dispatch(request, deadline):
            self.served.append(request.get("method"))
            return real_dispatch(request, deadline)

        o._dispatch = recording_dispatch


# For each EXCLUDED tool: (payload or None, the dev function the body runs through, as (owner-of-attribute, name)
# looked up on the freshly imported modules, how many times it is called by ONE tool call, a check that the reply is
# real work and not an empty or error reply). The spy is on a function of the DEV body path, so it sees the body run
# IN THIS PROCESS: `_scan_emergence_impl` (server), `_get_db` (server's forwarder, which the dev body of
# embedding_cluster calls once), `_diagnose_impl` (engram_stats, called by diagnose's dev wrapper).
EXCLUDED_CALLS = {
    "engram_scan_emergence": (SCAN_PAYLOAD, lambda fx: fx.srv, "_scan_emergence_impl",
                              lambda r: r["pool_size"] == 5 and r["cluster_count"] >= 1 and r["clusters"]),
    "engram_embedding_cluster": ('{"node_ids": "@ids"}', lambda fx: fx.srv, "_get_db",
                                 lambda r: r["clusters"] and r["pair_count"] == 10 and len(r["unembedded"]) == 3),
    "engram_diagnose": (None, lambda fx: fx.srv._stats_mod, "_diagnose_impl",
                        lambda r: isinstance(r, dict) and r),
}


def _same_reply(tool, a, b):
    """Byte-equal, except for the named volatile fields of `normalise` (diagnose's tool_timing)."""
    return normalise(tool, a) == normalise(tool, b) if tool in VOLATILE_PATHS else a == b


@requires_linux_owner
@pytest.mark.parametrize("tool", EXCLUDED)
def test_3a_exclusion_guard_an_excluded_tool_is_served_server_side_and_never_reaches_the_owner(fx, monkeypatch, tool):
    """Cell 3a (EXCLUSION GUARD, design seat rulings 12-18; merge seat's ruling on diagnose). `engram_scan_emergence`,
    `engram_embedding_cluster` and `engram_diagnose` are NOT S-3a tools: the first two compute pairwise similarity, which
    the owner's statement deadline cannot stop, diagnose is not a pure store read (a git subprocess, the calling process's inputs). With
    the flag ON and an owner up, a call to any of them
      (a) runs dev's body IN THIS PROCESS (a spy on the dev body path sees exactly one call) and the reply equals the
          flag-OFF reply (under `normalise` for diagnose's one volatile field) and is real work, not an error;
      (b) sends the owner NOTHING: the methods the owner served during that call are an EMPTY list (not even the
          identity ping, since the flag-ON path is never entered for the tool), so `served` has no such method;
      (c) is not registered in the owner (`_methods`, `_method_kinds`, `TOOL_READ_METHODS`, `TOOL_READS`), so a direct
          ask of the owner is an `unknown_operation`.
    A change that routes any of them through the owner, or re-registers it there, turns this cell red."""
    payload_text, target_of, attr, real_work = EXCLUDED_CALLS[tool]
    fx.call("engram_stats", "{}")
    payload = fx.payload(payload_text)
    off = fx.call(tool, payload)
    reply_off = json.loads(off)
    assert reply_off.get("status") not in ("unavailable", "rejected") and "error" not in reply_off, off[:300]
    assert real_work(reply_off), reply_off
    fx.set_flag(True)
    impl_calls = []
    target = target_of(fx)
    real_impl = getattr(target, attr)

    def spy_impl(*a, **k):
        impl_calls.append(1)
        return real_impl(*a, **k)

    with fx.owner() as o:
        rec = RecordingOwner(o)
        monkeypatch.setattr(target, attr, spy_impl)
        on = fx.call(tool, payload)
        monkeypatch.setattr(target, attr, real_impl)
        served_by_the_call = list(rec.served)
        registered = (tool in o._methods, tool in o._method_kinds)
        params = {} if payload is None else {"payload_json": payload}
        direct = fx.ec.read(tool, params, timeout=10.0, socket_path=o.socket_path)
    assert _same_reply(tool, on, off), (tool, on[:300], off[:300])
    assert impl_calls == [1], f"the dev body did not run in this process, exactly once: {impl_calls}"
    assert tool not in served_by_the_call, served_by_the_call
    assert served_by_the_call == [], served_by_the_call  # the flag-ON path sends nothing for this tool
    assert registered == (False, False), registered
    assert isinstance(direct, fx.ec.Rejected) and direct.reason == "unknown_operation", direct
    assert tool not in fx.eo.TOOL_READ_METHODS
    assert tool not in fx.tool_reads().TOOL_READS


# the control tools that run on the fixture store with a payload: (payload text or None)
FAMILY_CONTROL_PAYLOADS = {
    "engram_query_pattern": json.dumps({"pattern_name": "stale_load_bearing"}),
    "engram_scan_emergence": SCAN_PAYLOAD,
    "engram_embedding_cluster": '{"node_ids": "@ids"}',
    "engram_diagnose": None,
}


@requires_linux_owner
@pytest.mark.parametrize("tool", sorted(FAMILY_CONTROL_PAYLOADS))
def test_3a_family_control_the_unmoved_tools_run_here_and_equal_flag_off_with_the_flag_on(fx, tool):
    """Cell 3a-family control. The untouched controls that run on the fixture store (`engram_query_pattern` and the
    three EXCLUDED tools) give the same reply with the flag ON and an owner up as with the flag OFF, and the owner is
    never asked for them: they are not on the owner route. A control routed through the owner (or one that asks the
    owner's identity ping) turns this cell red."""
    payload = fx.payload(FAMILY_CONTROL_PAYLOADS[tool])
    fx.call("engram_stats", "{}")
    off = fx.call(tool, payload)
    fx.set_flag(True)
    with fx.owner() as o:
        rec = RecordingOwner(o)
        on = fx.call(tool, payload)
    assert rec.served == [], rec.served
    assert json.loads(on).get("status") not in ("unavailable", "rejected"), on[:300]
    assert _same_reply(tool, on, off)


def test_3a_the_normalisation_names_every_volatile_field_and_nothing_else(fx):
    """The volatile fields are exactly `VOLATILE_PATHS` (over the four moved tools and engram_diagnose, whose one volatile
    field the exclusion guard normalises): with the SAME arm run twice, a second apart (so a
    clock-derived field cannot hide inside one tick), every reply of every tool is byte-equal under `normalise`,
    and byte-equal without it for every tool that names no volatile path. A third volatile field would make this
    red (and cell 3a would be hiding it)."""
    fx.call("engram_stats", "{}")
    tools = sorted(TOOLS) + ["engram_diagnose"]  # diagnose is excluded from S-3a but its one volatile field stays pinned
    first = {(t, p): fx.call(t, fx.payload(p)) for t in tools for p, _ in SEQUENCE[t]}
    time.sleep(1.2)
    for tool in tools:
        for payload, _ in SEQUENCE[tool]:
            a, b = first[(tool, payload)], fx.call(tool, fx.payload(payload))
            assert normalise(tool, a) == normalise(tool, b), (tool, payload)
            if tool not in VOLATILE_PATHS:
                assert a == b, (tool, payload)


# ---- 3a-pin: the bodies are byte-pinned to dev's -------------------------------------------------------------


def _body_text(path: Path, name: str):
    src = path.read_text(encoding="utf-8")
    lines = src.splitlines(keepends=True)
    fn = {n.name: n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef)}[name]
    body = fn.body
    if isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant) \
            and isinstance(body[0].value.value, str):
        body = body[1:]
    return fn, "".join(lines[body[0].lineno - 1:fn.end_lineno])


@pytest.mark.parametrize("tool", sorted(TOOLS))
def test_3a_pin_the_moved_body_is_byte_equal_to_devs(tool):
    """Cell 3a (pin). Flag OFF and flag ON both run the MOVED body, so only a pin taken from dev can tell that
    a body moved with one changed character (m3). The fixture holds the sha256 of each body's source text
    (the statements after the docstring) and its signature, captured from dev's server.py before the move."""
    pins = json.loads(BODY_PINS_FIXTURE.read_text())
    fn, text = _body_text(SRC / "engram_tool_reads.py", tool)
    assert hashlib.sha256(text.encode("utf-8")).hexdigest() == pins[tool]["sha256"], (
        f"{tool}: the body in engram_tool_reads.py differs from dev's body in server.py")
    assert text.count("\n") == pins[tool]["lines"]
    assert ast.unparse(fn.args) == pins[tool]["signature"]
    assert (ast.unparse(fn.returns) if fn.returns else None) == pins[tool]["returns"]


# ===================================================================================================== 3b


def _only_bodies_count(spy: OpenSpy):
    return len(spy.attributed)


@requires_linux_owner
@pytest.mark.parametrize("tool", sorted(TOOLS))
def test_3b_zero_direct_opens_from_the_moved_bodies_with_the_flag_on(fx, spy, tool):
    """Cell 3b. Flag ON, owner up: this process opens knowledge.db (and asks `core._get_db`) ZERO times from
    the moved bodies: attributed to the body by its frame, or by the window between the wrapper's entry and its
    return. The schema bootstrap of the timing wrapper is the NAMED EXCEPTION and is excluded by its frame
    (`_ensure_schema_bootstrap`); it is bounded by the next cell. The same spy sees > 0 with the flag OFF."""
    payload = fx.payload(SEQUENCE[tool][0][0])
    fx.call(tool, payload)  # warm: setup and bootstrap done
    spy.records.clear()
    fx.call(tool, payload)
    assert len(spy.attributed) > 0 and len(spy.from_body) > 0, "the spy cannot see a flag-OFF direct open"
    fx.set_flag(True)
    with fx.owner():
        # the owner starts on THIS thread in these cells: its own start-up opens are not the bodies'
        spy.records.clear()
        reply = fx.call(tool, payload)
    assert json.loads(reply).get("status") not in ("unavailable", "rejected"), reply[:300]
    assert spy.from_body == [], spy.from_body
    assert spy.attributed == [], [(k, [n for _, n in s][-4:]) for k, _, s in spy.attributed]


@requires_linux_owner
def test_3b_the_schema_bootstrap_opens_at_most_once_per_process_per_store_path(fx, spy):
    """Cell 3b (the named exception, bounded). The timing wrapper's `_ensure_schema_bootstrap` opens the store
    on the first tool call of a path: NOT moved, NOT made eager (engram-pkg's init depends on that lazy
    per-call trigger). Across many calls with the flag ON it must open at most ONCE."""
    fx.srv._schema_bootstrap_paths.clear()
    fx.set_flag(True)
    with fx.owner():
        spy.records.clear()  # the owner starts on this thread: its own start-up opens are not the bodies'
        fx.call("engram_list", "{}")
        first = len(spy.bootstrap)
        assert first > 0, "the bootstrap did not run on the first call: the exception is not being measured"
        assert spy.attributed == [], "a body opened the store"
        for _ in range(6):
            fx.call("engram_list", "{}")
            fx.call("engram_stats", "{}")
    assert len(spy.bootstrap) == first, "the schema bootstrap opened the store again after its first call"


def test_3b_the_flag_off_run_is_the_direct_path(fx, spy):
    """Cell 3b (control). With the flag key absent and an owner nowhere, every tool runs in this process."""
    fx.call("engram_list", "{}")
    spy.records.clear()
    reply = fx.call("engram_list", "{}")
    assert json.loads(reply)["status"] == "ok" and len(spy.from_body) > 0


# ===================================================================================================== 4


def _guidance(reply: dict):
    for key in ("agent_steps", "human_steps"):
        v = reply.get(key)
        assert isinstance(v, list) and v and all(isinstance(s, str) and s.strip() for s in v), (key, v)


@pytest.mark.parametrize("tool", sorted(TOOLS))
def test_4_owner_down_flag_on_is_unavailable_with_both_guidance_fields(fx, spy, tool):
    """Cell 4. Flag ON, nothing listening: `unavailable` (never a fallback to a direct read) with BOTH guidance
    fields (what the agent can do; what it must ask its user to do), zero opens from the bodies, nothing written.
    m1 (fall back to a direct read when nothing is listening) and m8 (one guidance field empty) turn THIS cell
    red and no other."""
    payload = fx.payload(SEQUENCE[tool][0][0])
    fx.call(tool, payload)
    before = fx.digest()
    spy.records.clear()
    fx.set_flag(True)
    reply = json.loads(fx.call(tool, payload))
    assert reply["status"] == "unavailable", reply
    assert reply["tool"] == tool
    _guidance(reply)
    assert reply["reason"] == "down"
    assert "error" in reply and "engram" in reply["error"].lower()
    assert spy.from_body == [] and spy.attributed == []
    assert fx.digest() == before


def test_4_flag_off_with_the_owner_down_is_todays_path_byte_for_byte(fx):
    """Cell 4 (control). Flag OFF and nothing listening: the reply is the direct body's, unchanged."""
    first = fx.call("engram_list", "{}")
    fx.set_flag(False)
    assert fx.call("engram_list", "{}") == first
    fx.set_flag(ABSENT)
    assert fx.call("engram_list", "{}") == first


# ===================================================================================================== 5


@requires_linux_owner
def test_5_owner_reached_and_refusing_is_rejected_not_unavailable(fx, spy):
    """Cell 5. The owner answers and refuses: `rejected` with the OWNER's reason, a different type from
    `unavailable`; zero direct opens. (m9 swaps the two for a timeout.)"""
    fx.call("engram_list", "{}")
    fx.set_flag(True)
    with fx.owner() as o:
        spy.records.clear()  # the owner starts on this thread: its own start-up opens are not the bodies'
        o._methods["engram_list"] = lambda params, deadline: {
            "status": "rejected", "reason": "cell_refusal", "detail": "the cell says no", "remedy": "none"}
        reply = json.loads(fx.call("engram_list", "{}"))
    assert reply["status"] == "rejected" and reply["reason"] == "cell_refusal", reply
    assert "the cell says no" in json.dumps(reply)
    assert "agent_steps" not in reply
    assert spy.from_body == [] and spy.attributed == []


@requires_linux_owner
def test_5_owner_reached_but_timing_out_is_unavailable(fx, spy, monkeypatch):
    """Cell 5. The owner is reached but does not answer inside the bound: `unavailable` (reason `timeout`) with
    both guidance fields; zero direct opens."""
    fx.call("engram_list", "{}")
    fx.set_flag(True)
    monkeypatch.setattr(fx.srv, "TOOL_READ_OWNER_TIMEOUT_S", 0.8)
    with fx.owner(request_deadline=0.5) as o:
        spy.records.clear()  # the owner starts on this thread: its own start-up opens are not the bodies'
        o._methods["engram_list"] = lambda params, deadline: (time.sleep(1.6), {"status": "ok", "result": "{}"})[1]
        reply = json.loads(fx.call("engram_list", "{}"))
    assert reply["status"] == "unavailable" and reply["reason"] == "timeout", reply
    _guidance(reply)
    assert spy.from_body == [] and spy.attributed == []


@requires_linux_owner
def test_5_an_ok_answer_that_is_not_a_string_is_rejected_owner_answer_malformed(fx, spy):
    """Cell 5 (colleague read: the success-shape branch was unpinned). The owner answers the TOOL op with an Ok whose
    result is a dict, not the tool's reply string (the ping stays real): `rejected` with reason
    `owner_answer_malformed`, no direct read, zero direct opens, and the dict is NOT stringified into a reply.
    Mutant: `if True: return str(answer.result)` in the success branch turns this red."""
    fx.call("engram_list", "{}")
    fx.set_flag(True)
    with fx.owner() as o:
        spy.records.clear()  # the owner starts on this thread: its own start-up opens are not the bodies'
        o._methods["engram_list"] = lambda params, deadline: {"status": "ok", "result": {"not": "a string"}}
        reply = json.loads(fx.call("engram_list", "{}"))
    assert reply["status"] == "rejected" and reply["reason"] == "owner_answer_malformed", reply
    assert "a string" not in json.dumps(reply.get("result", "")), reply
    assert spy.from_body == [] and spy.attributed == []


def test_5_the_client_waits_past_the_owners_request_deadline(fx):
    """Cell 5 (inequality pin, as the write path pins its own): the timeout the server passes must exceed the
    owner's request deadline, so the owner's typed answer arrives before the client gives up."""
    assert fx.srv.TOOL_READ_OWNER_TIMEOUT_S > fx.eo.DEFAULT_REQUEST_DEADLINE


# ===================================================================================================== 5b


class FakeOwner:
    """A listener on this home's owner socket that answers `ping` with a chosen result and records every op.
    Any other op is answered with `tool_answer` (a canned `ok` string) when given, else refused."""

    def __init__(self, home: Path, ec, ping_result, tool_answer=None):
        self.path = ec.socket_path_for_home(home)
        self.ping_result = ping_result
        self.tool_answer = tool_answer
        self.ops = []
        os.makedirs(self.path.parent, mode=0o700, exist_ok=True)
        if self.path.exists():
            self.path.unlink()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(str(self.path))
        self.sock.listen(8)
        self.sock.settimeout(0.2)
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
                self.ops.append(req.get("method"))
                if req.get("method") == "ping":
                    reply = {"status": "ok", "result": self.ping_result}
                elif self.tool_answer is not None:
                    reply = {"status": "ok", "result": self.tool_answer}
                else:
                    reply = {"status": "rejected", "reason": "fake", "detail": "fake owner", "remedy": "none"}
                conn.sendall((json.dumps(reply) + "\n").encode())
            except Exception:
                pass
            finally:
                conn.close()

    def close(self):
        self._stop.set()
        self.thread.join(timeout=3)
        self.sock.close()
        with contextlib.suppress(OSError):
            self.path.unlink()


@pytest.fixture
def fake_owner(fx):
    made = []

    def make(ping_result, tool_answer=None):
        f = FakeOwner(fx.home, fx.ec, ping_result, tool_answer)
        made.append(f)
        return f

    yield make
    for f in made:
        f.close()


def test_5b_an_owner_serving_another_store_is_rejected_naming_both_paths_and_no_op_is_sent(fx, spy, fake_owner):
    """Cell 5b. An owner on this home's socket whose ping names ANOTHER store: `rejected`, naming both paths;
    no tool op reaches it; zero direct opens. The ONLY thing wrong here is the ping's `store_path` (the
    socket, the flag, and this process's DB_PATH under the home are all fine), so a check that compares only
    `DB_PATH` to `home/knowledge.db` (m2) sends the op and turns this cell red, and no other."""
    fx.call("engram_list", "{}")
    spy.records.clear()
    other = str(fx.base / "elsewhere" / "knowledge.db")
    owner = fake_owner({"contract_version": "1.5", "store_path": other}, tool_answer=json.dumps({"canned": True}))
    fx.set_flag(True)
    reply = json.loads(fx.call("engram_list", "{}"))
    assert reply["status"] == "rejected", reply
    text = json.dumps(reply)
    assert other in text and str(fx.core.DB_PATH) in text, text
    assert owner.ops == ["ping"], owner.ops
    assert spy.from_body == [] and spy.attributed == []


@pytest.mark.parametrize("ping_result", [
    {"contract_version": "1.5"},
    {"contract_version": "1.5", "store_path": 7},
    {"contract_version": "1.5", "store_path": None},
    "not a dict",
], ids=["no-store-path", "int-store-path", "null-store-path", "not-a-dict"])
def test_5b_a_ping_with_no_string_store_path_is_rejected(fx, spy, fake_owner, ping_result):
    """Cell 5b. The ping must NAME the store as a string; anything else is `rejected` (fail closed), the op
    is never sent."""
    fx.call("engram_list", "{}")
    spy.records.clear()
    owner = fake_owner(ping_result, tool_answer=json.dumps({"canned": True}))
    fx.set_flag(True)
    reply = json.loads(fx.call("engram_list", "{}"))
    assert reply["status"] == "rejected", reply
    assert owner.ops == ["ping"], owner.ops
    assert spy.attributed == []


@pytest.mark.parametrize("spelling", ["symlink", "dotdot"])
def test_5b_an_honest_owner_spelling_the_same_file_differently_is_accepted(fx, fake_owner, spelling):
    """Cell 5b. `realpath` on BOTH sides: an owner that spells this very file through a symlink or a `..`
    path is honest and is ACCEPTED (the op is sent and its answer returned). Without realpath (m10) it is
    refused and this cell is red."""
    if spelling == "symlink":
        alias = fx.base / "alias"
        alias.symlink_to(fx.home, target_is_directory=True)
        spelled = str(alias / "knowledge.db")
    else:
        (fx.home / "sub").mkdir(exist_ok=True)
        spelled = str(fx.home / "sub" / ".." / "knowledge.db")
    canned = json.dumps({"canned": spelling})
    owner = fake_owner({"contract_version": "1.5", "store_path": spelled}, tool_answer=canned)
    fx.set_flag(True)
    reply = fx.call("engram_list", "{}")
    assert reply == canned, reply
    assert owner.ops == ["ping", "engram_list"], owner.ops


# ---- the shared store-identity helper ------------------------------------------------------------------------


def test_5b_the_store_identity_check_is_one_shared_helper(fx):
    """Cell 5b (shared helper, not a third copy). `_ask_owner_for_store_class` and the new transport both
    call the ONE helper in engram_core; neither carries its own `realpath` comparison of the ping's path."""
    core_tree = ast.parse((SRC / "engram_core.py").read_text())
    server_tree = ast.parse((SRC / "server.py").read_text())

    def calls_of(tree, fname):
        fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == fname)
        names = {c.func.id if isinstance(c.func, ast.Name) else c.func.attr
                 for c in ast.walk(fn) if isinstance(c, ast.Call) and isinstance(c.func, (ast.Name, ast.Attribute))}
        return fn, names

    ask_fn, ask_calls = calls_of(core_tree, "_ask_owner_for_store_class")
    assert "_owner_store_identity" in ask_calls
    transport_fn, transport_calls = calls_of(server_tree, "_tool_read_via_owner")
    assert "_owner_store_identity" in transport_calls
    for fn in (ask_fn, transport_fn):
        assert "realpath" not in {c.func.attr for c in ast.walk(fn)
                                  if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)}, fn.name


def test_5b_the_helper_verdicts(fx, tmp_path, monkeypatch):
    """The helper's own table: same file (plain, symlink, `..`), different file, no string path, a path that
    cannot be compared (an OSError from `realpath`, as `_ask_owner_for_store_class` always handled it)."""
    core = fx.core
    db = tmp_path / "knowledge.db"
    db.write_bytes(b"")
    link_dir = tmp_path / "ln"
    link_dir.symlink_to(tmp_path, target_is_directory=True)
    (tmp_path / "d").mkdir()
    assert core._owner_store_identity({"store_path": str(db)}, db)[0] == "same"
    assert core._owner_store_identity({"store_path": str(link_dir / "knowledge.db")}, db)[0] == "same"
    assert core._owner_store_identity({"store_path": str(tmp_path / "d" / ".." / "knowledge.db")}, db)[0] == "same"
    verdict, detail = core._owner_store_identity({"store_path": str(tmp_path / "other.db")}, db)
    assert verdict == "different" and str(tmp_path / "other.db") in detail and str(db) in detail
    for bad in ({}, {"store_path": 3}, {"store_path": None}, "x", None, []):
        assert core._owner_store_identity(bad, db)[0] == "unnamed"
    def refuse(path):
        raise OSError(5, "cell: cannot resolve")

    monkeypatch.setattr(core.os.path, "realpath", refuse)
    verdict, detail = core._owner_store_identity({"store_path": str(db)}, db)
    assert verdict == "uncomparable" and "OSError" in detail


# ===================================================================================================== m12 flag


def test_flag_is_read_through_the_shared_resolver_only(fx):
    """m12. The key is read through `engramd_owner_flags.flag_on` and nothing else: (a) behaviour: a written
    non-boolean (`"true"`, `1`) is OFF, a key that is not written is OFF (it is not a default-ON key), only
    the JSON boolean `true` is ON; (b) source: the key's name appears once as the module constant, and the
    one reader calls `flag_on` with it and parses no config itself."""
    flags = sys.modules.get("engramd_owner_flags") or __import__("engramd_owner_flags")
    cfg = fx.home / "config.json"
    for value, expected in ((True, True), (False, False), ("true", False), (1, False), (None, False), (ABSENT, False)):
        fx.set_flag(value)
        assert flags.flag_on(FLAG_KEY, cfg) is expected, value
        assert fx.srv._tool_reads_flag_on() is expected, value
    assert FLAG_KEY not in flags.DEFAULT_ON
    assert FLAG_KEY.endswith(flags.OWNER_FLAG_SUFFIX)
    tree = ast.parse((SRC / "server.py").read_text())
    literals = [n for n in ast.walk(tree) if isinstance(n, ast.Constant) and n.value == FLAG_KEY]
    assert len(literals) == 1, "the flag key is spelled more than once in server.py (a per-tool reader?)"
    reader = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_tool_reads_flag_on")
    assert any(isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr == "flag_on"
               for c in ast.walk(reader))
    assert not any(isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                   and c.func.attr in ("load", "loads", "read_config_json") for c in ast.walk(reader))
    fx.set_flag(ABSENT)


def test_flag_on_starts_an_owner_for_the_launcher(fx):
    """The launcher's SessionStart fallback asks `any_owner_flag_on` ("does anything on this seat need an
    owner?"), matched by the `*_via_owner` pattern: the new key is found by it with no edit there."""
    flags = __import__("engramd_owner_flags")
    fx.set_flag(True)
    assert FLAG_KEY in flags.owner_flags_on(fx.home / "config.json")
    fx.set_flag(ABSENT)
    assert FLAG_KEY not in flags.owner_flags_on(fx.home / "config.json")


# ===================================================================================================== schema


def _dump_tools(srv):
    names = list(TOOLS) + list(CONTROLS)
    tools = {t.name: t for t in asyncio.run(srv.mcp.list_tools())}
    return {n: {"name": tools[n].name, "description": tools[n].description, "input_schema": tools[n].parameters}
            for n in names}


def test_schema_the_four_moved_tools_and_the_seven_controls_equal_devs(fx):
    """Schema (A.2). The tool list the agent sees for the four moved tools and the seven untouched controls
    (engram_query_pattern, engram_surface, engram_sign, engram_cascade_frontier, engram_scan_emergence,
    engram_embedding_cluster, engram_diagnose: eleven tools in all) (name, description, input schema) equals the list
    captured from dev (a committed fixture, regenerated from dev's own server.py, never edited by hand). A changed
    wrapper docstring (m4) or signature turns this red."""
    assert len(TOOLS) == 4 and len(CONTROLS) == 7
    want = json.loads(SCHEMA_FIXTURE.read_text())
    got = json.loads(json.dumps(_dump_tools(fx.srv)))
    assert sorted(got) == sorted(want)
    for name in sorted(want):
        assert got[name] == want[name], name


# ===================================================================================================== import weight


def test_import_weight_the_owner_tool_read_path_loads_neither_server_nor_fastmcp(tmp_path):
    """Import weight (A). In a FRESH interpreter, the owner's lazy loader of the tool-read module imports
    neither `server` nor `fastmcp` (m5: the owner imports `server`)."""
    home = tmp_path / "h"
    home.mkdir()
    code = textwrap.dedent(f"""
        import sys
        sys.path.insert(0, {str(SRC)!r})
        import engramd_owner as eo
        mod = eo._engram_tool_reads({str(home)!r})
        assert mod.__name__ == "engram_tool_reads", mod
        bad = [m for m in ("server", "fastmcp") if m in sys.modules]
        assert not bad, bad
        print("ok")
    """)
    env = dict(os.environ, ENGRAM_HOME=str(home), ENGRAM_NO_EMBEDDINGS="1")
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, env=env, timeout=120)
    assert done.returncode == 0 and done.stdout.strip().endswith("ok"), (done.stdout[-500:], done.stderr[-800:])


# ===================================================================================================== method table


def test_method_table_the_four_are_registered_as_reads_and_the_seven_controls_are_not(fx, tmp_path):
    """Method table. Each of the four, and `engram_surface`, `engram_query` and `engram_query_pattern` since #5438, is
    in `_methods` and `_method_kinds` as `read` and NOT in `NO_STORE_METHODS` (so the displacement guard covers it);
    `engram_sign`, `engram_cascade_frontier`, `engram_scan_emergence`, `engram_embedding_cluster` and
    `engram_diagnose` are registered NOWHERE (m7)."""
    o = fx.eo.EngramdOwner(tmp_path / "h")
    embedding = {"engram_surface": True, "engram_query": True, "engram_query_pattern": True}  # #5438
    for tool in [*TOOLS, *embedding]:
        assert tool in o._methods, tool
        assert o._method_kinds.get(tool) == "read", tool
        assert tool not in fx.eo.NO_STORE_METHODS, tool
    for tool in [t for t in CONTROLS if t not in embedding]:
        assert tool not in o._methods and tool not in o._method_kinds, tool
        assert tool not in fx.eo.NO_STORE_METHODS
    assert len(TOOLS) == 4 and len(CONTROLS) == 7
    assert dict(fx.eo.TOOL_READ_METHODS) == {**TOOLS, **embedding}
    assert set(fx.eo.EMBEDDING_READ_METHODS) == set(embedding)
    assert dict(fx.tool_reads().TOOL_READS) == {**TOOLS, **embedding}


# ===================================================================================================== the wire


@requires_linux_owner
def test_wire_params_are_exact(fx):
    """Wire (B). `{"payload_json": <str>}` for the tools that take one, `{}` for the two that take none;
    anything else is a named `invalid_params` and nothing runs. The result is the body's return string."""
    with fx.owner() as o:
        sock = o.socket_path
        for tool, takes in TOOLS.items():
            if takes:
                bad = [{}, {"payload_json": 5}, {"payload_json": "{}", "extra": 1}, {"extra": 1}]
                good = {"payload_json": fx.payload(SEQUENCE[tool][0][0])}
            else:
                bad = [{"payload_json": "{}"}, {"extra": 1}]
                good = {}
            for params in bad:
                res = fx.ec.read(tool, params, timeout=10.0, socket_path=sock)
                assert isinstance(res, fx.ec.Rejected) and res.reason == "invalid_params", (tool, params, res)
            res = fx.ec.read(tool, good, timeout=10.0, socket_path=sock)
            assert isinstance(res, fx.ec.Ok) and isinstance(res.result, str), (tool, res)
            json.loads(res.result)


# ===================================================================================================== owner failures


@requires_linux_owner
def test_a_body_that_raises_is_rejected_with_the_type_and_a_fixed_message_and_the_detail_stays_in_the_log(fx, caplog):
    """Owner (B). A body that raises: `rejected`, reason `tool_read_body_failed`, the exception TYPE and a fixed
    message on the wire; the detail (which may carry paths or row data) goes to the owner's log only."""
    tr = fx.tool_reads()
    real = tr.engram_list

    def boom(payload_json="{}"):
        raise ValueError("secret detail /private/path 4242")

    tr.engram_list = boom
    try:
        with fx.owner() as o, caplog.at_level(logging.WARNING, logger="engramd_owner"):
            res = fx.ec.read("engram_list", {"payload_json": "{}"}, timeout=10.0, socket_path=o.socket_path)
    finally:
        tr.engram_list = real
    assert isinstance(res, fx.ec.Rejected) and res.reason == "tool_read_body_failed", res
    wire = json.dumps([res.reason, res.detail, res.remedy])
    assert "ValueError" in wire and "secret detail" not in wire and "4242" not in wire, wire
    assert "secret detail" in caplog.text


@requires_linux_owner
def test_a_write_attempt_in_a_body_is_refused_at_the_statement_and_the_store_is_unchanged(fx):
    """A write attempt (B, D2). A body that tries to WRITE (injected by monkeypatching the moved body) is refused
    at the statement, the reply is the named `tool_read_write_refused` rejection (distinct from a body that
    raised), and the store is byte-identical afterwards. Also when the body swallows the refusal. (m6: the read
    connection loses its guards.)"""
    tr = fx.tool_reads()
    real = tr.engram_list
    before = fx.digest()

    def writer(payload_json="{}"):
        conn = fx.core._get_db()
        conn.execute("INSERT INTO nodes (id, type, claim, created_at) VALUES ('written-by-a-read-tool', 'observation_factual', 'x', 'now')")
        conn.commit()
        return "{}"

    def swallower(payload_json="{}"):
        conn = fx.core._get_db()
        try:
            conn.execute("DELETE FROM nodes")
        except Exception:
            pass
        return "{}"

    try:
        with fx.owner() as o:
            for body in (writer, swallower):
                tr.engram_list = body
                res = fx.ec.read("engram_list", {"payload_json": "{}"}, timeout=10.0, socket_path=o.socket_path)
                assert isinstance(res, fx.ec.Rejected) and res.reason == "tool_read_write_refused", (body.__name__, res)
                assert fx.digest() == before
    finally:
        tr.engram_list = real
    assert fx.digest() == before


@requires_linux_owner
def test_a_non_string_or_oversize_answer_is_a_named_rejection(fx, monkeypatch):
    """Owner (B). The wire result is the body's return STRING: anything else is `tool_read_result_malformed`;
    a string over the owner's read-response bound is `result_too_large` (never sent, never read by the client as
    an outage)."""
    tr = fx.tool_reads()
    real = tr.engram_list
    try:
        with fx.owner() as o:
            tr.engram_list = lambda payload_json="{}": {"not": "a string"}
            res = fx.ec.read("engram_list", {"payload_json": "{}"}, timeout=10.0, socket_path=o.socket_path)
            assert isinstance(res, fx.ec.Rejected) and res.reason == "tool_read_result_malformed", res
            monkeypatch.setattr(fx.eo, "MAX_READ_RESPONSE_BYTES", 100)
            tr.engram_list = lambda payload_json="{}": "x" * 500
            res = fx.ec.read("engram_list", {"payload_json": "{}"}, timeout=10.0, socket_path=o.socket_path)
            assert isinstance(res, fx.ec.Rejected) and res.reason == "result_too_large", res
    finally:
        tr.engram_list = real


@requires_linux_owner
@pytest.mark.parametrize("tool", sorted(TOOLS))
def test_a_body_closing_the_lent_connection_closes_nothing_for_real(fx, monkeypatch, tool):
    """Cell 9 behaviour through the lender, for EVERY moved body. Measured: each of the four bodies reaches a
    `close()` on the connection it asked `_get_db` for; on the LENT connection `close()` is a no-op, so the owner's
    dedicated connection stays usable and the next call answers the same. The cell COUNTS the closes (a spy on
    `LentConnection.close`, so it cannot pass vacuously on a body that never closes): at least one per tool.
    (It replaces the embedding_cluster-only cell, which left S-3a with that tool: no moved body is left that closes
    nothing, and the diagnose-only pin of its two read-only side databases went with diagnose.)"""
    closes = []
    real_close = fx.core.LentConnection.close

    def counting_close(self, *a, **k):
        closes.append(1)
        return real_close(self, *a, **k)

    payload = fx.payload(SEQUENCE[tool][0][0])
    off = fx.call(tool, payload)
    fx.set_flag(True)
    with fx.owner() as o:
        monkeypatch.setattr(fx.core.LentConnection, "close", counting_close)
        for _ in range(3):
            assert normalise(tool, fx.call(tool, payload)) == normalise(tool, off)
        monkeypatch.setattr(fx.core.LentConnection, "close", real_close)
        conn = o._tool_read_conn
        assert conn is not None
        assert conn.execute("SELECT count(*) FROM nodes").fetchone()[0] > 0  # still open
    assert len(closes) >= 3, f"{tool}: the cell saw {len(closes)} closes on the lent connection over three calls"


# ===================================================================================================== lifecycle


@requires_linux_owner
def test_the_tool_read_connection_is_lazy_dedicated_and_closed_at_stop(fx):
    """Lifecycle (B). The connection is opened lazily (none before the first tool op), is its own object (never
    the owner-internal or the client-read connection), and is closed with the others at stop."""
    o = fx.eo.EngramdOwner(fx.home)
    o.start(install_signal_handlers=False)
    try:
        assert o._tool_read_conn is None
        res = fx.ec.read("engram_list_focused", {}, timeout=10.0, socket_path=o.socket_path)
        assert isinstance(res, fx.ec.Ok)
        conn = o._tool_read_conn
        assert conn is not None and conn is not o._owner_conn and conn is not o._client_read_conn
        assert conn.row_factory is sqlite3.Row
    finally:
        o.stop()
    assert o._tool_read_conn is None
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


@requires_linux_owner
def test_the_tool_read_connection_is_parked_not_closed_on_a_displaced_substrate(fx):
    """Lifecycle (B), the displaced case: where `_client_read_conn` must NOT be closed, neither may this one
    (a clean close of a stale holder checkpoints an orphan WAL over newer data): it is parked."""
    o = fx.eo.EngramdOwner(fx.home)
    o.start(install_signal_handlers=False)
    keep_before = len(fx.eo._DISPLACED_CONNECTIONS_KEEPALIVE)
    res = fx.ec.read("engram_focus_sets", {}, timeout=10.0, socket_path=o.socket_path)
    assert isinstance(res, fx.ec.Ok)
    conn = o._tool_read_conn
    o._displaced = True
    try:
        o.stop()
        assert any(conn is c for c in fx.eo._DISPLACED_CONNECTIONS_KEEPALIVE[keep_before:]), "not parked"
        assert conn.execute("SELECT 1").fetchone()[0] == 1, "a displaced owner closed the connection"
    finally:
        for c in fx.eo._DISPLACED_CONNECTIONS_KEEPALIVE[keep_before:]:
            with contextlib.suppress(Exception):
                c.close()
        del fx.eo._DISPLACED_CONNECTIONS_KEEPALIVE[keep_before:]
        with contextlib.suppress(Exception):
            o._release_maint_lock()


@requires_linux_owner
def test_a_request_after_stop_is_not_served_and_opens_nothing(fx):
    """Lifecycle (B). Once the owner is stopping, a tool read answers `owner_stopping` and never lazily opens
    a connection that nothing would close."""
    o = fx.eo.EngramdOwner(fx.home)
    o.start(install_signal_handlers=False)
    o.stop()
    out = o._handle_tool_read("engram_list_focused", {}, time.monotonic() + 5.0)
    assert out["status"] == "rejected" and out["reason"] == "owner_stopping", out
    assert o._tool_read_conn is None


# ===================================================================================================== controls


@requires_linux_owner
def test_query_pattern_stays_on_the_server_and_its_telemetry_gains_one_line_per_call_on_both_paths(fx):
    """Control (design seat ruling 12-17): `engram_query_pattern` is NOT moved. With the flag OFF and ON, it
    runs on the server, appends exactly one telemetry line per call, and the owner never receives it."""
    tele = Path(fx.core.DATA_DIR) / "pattern_query_telemetry.jsonl"
    payload = json.dumps({"pattern_name": "stale_load_bearing"})

    def lines():
        return len(tele.read_text().splitlines()) if tele.exists() else 0

    base = lines()
    fx.srv.engram_query_pattern(payload_json=payload)
    assert lines() == base + 1
    fx.set_flag(True)
    with fx.owner() as o:
        seen = []
        real = o._dispatch

        def dispatch(request, deadline):
            seen.append(request.get("method"))
            return real(request, deadline)

        o._dispatch = dispatch
        fx.srv.engram_query_pattern(payload_json=payload)
    assert lines() == base + 2
    assert "engram_query_pattern" not in seen


# ===================================================================================================== sweep


def test_sweep_no_body_obtains_a_connection_except_through_the_seam():
    """Sweep (A.3). In the module of moved bodies no line opens a connection: no `sqlite3.connect`, no `sqlite3`
    import, and (since engram_embedding_cluster, the one body that called `_get_db` itself, left S-3a) no `_get_db`
    call or forwarder either: each of the four bodies hands off to a family module (`engram_stats`, `engram_focus`,
    `engram_query`), whose own connection comes from `engram_core._get_db`, the seam a lender replaces (cell 3b counts
    the opens at run time). A body that starts opening a connection of its own turns this red."""
    src = (SRC / "engram_tool_reads.py").read_text()
    tree = ast.parse(src)
    assert not any(isinstance(n, ast.Attribute) and n.attr == "connect" for n in ast.walk(tree)), "a body connects"
    assert "import sqlite3" not in src
    assert not any(isinstance(n, ast.Name) and n.id == "_get_db" for n in ast.walk(tree)), "a body asks _get_db itself"
    assert not any(isinstance(n, ast.FunctionDef) and n.name == "_get_db" for n in ast.walk(tree))
    for tool in TOOLS:
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == tool)
        assert not any(isinstance(n, ast.Attribute) and n.attr == "connect" for n in ast.walk(fn)), tool


def test_the_module_text_and_the_owner_comment_say_why_diagnose_stays_on_the_server():
    """The reason is written where a later reader looks for it: the shared module's text and the comment above the
    owner's method table. Wrong build: the old text, which gave only the lock as the reason (the reason that ended
    with the join of issue 5325) and would let a later change move the tool for that reason alone."""
    module_text = (REPO / "src" / "engram" / "engram_tool_reads.py").read_text().split("Why a module of its own")[0]
    owner = (REPO / "src" / "engram" / "engramd_owner.py").read_text()
    owner_text = owner.split("TOOL_READ_METHODS = {")[0][-2500:]
    for name, text in (("engram_tool_reads.py", module_text), ("engramd_owner.py", owner_text)):
        assert "engram_diagnose" in text, name
        for words in ("git ls-files", "subprocess", "ENGRAM_HOME", "5297"):
            assert words in text, (name, words)
        assert "make its neighbours' queued reads give up" not in text, name


def test_the_ledger_carries_the_owner_connection_and_the_six_named_leftovers():
    """Ledger (e). The owner's new tool-read connection has its Section 2 row, and the six leftovers each have a
    row with an owner unit: (1) `engram_cascade_frontier`'s remaining store read stays on the server in S-3a;
    (2) the timing wrapper's schema bootstrap stays server-side; (3) `engram_query_pattern` stays on the server
    (two of its patterns embed text and the owner has no embedder) and moves with S-3b; (4) `engram_scan_emergence`
    stays on the server (its cosine loop cannot be interrupted by the owner's deadline; issue 5323) and joins the owner
    route in the unit after that issue; (5) `engram_embedding_cluster` stays on the server and joins in a later unit,
    after its loop uses the one-pass similarity matrix (PR 5324); (6) `engram_diagnose` stays on the server for good in
    S-3a (ruling of 2026-12-26, issue 5297): its call tree runs a `git ls-files` subprocess when the data home is a
    git repository and reads inputs of the calling process (HOME, the ENGRAM_HOME variable), so it is not a pure store
    read; a split of its body is its own design, if the end state needs it."""
    text = (REPO / "docs" / "internal" / "2652-migration-ledger.md").read_text()
    rows = [line for line in text.splitlines() if line.startswith("|")]
    assert any("_tool_read_connection()" in r and "sqlite3.connect(" in r for r in rows)
    leftover = {key: [r for r in rows if "S-3a leftover " + key + "," in r] for key in ("1", "2", "3", "4", "5", "6")}
    assert all(len(v) == 1 for v in leftover.values()), leftover
    assert "engram_cascade_frontier" in leftover["1"][0]
    assert "_ensure_schema_bootstrap" in leftover["2"][0] and "moves the server-side writes" in leftover["2"][0]
    assert "engram_query_pattern" in leftover["3"][0] and "S-3b" in leftover["3"][0] and "embed" in leftover["3"][0]
    assert "engram_scan_emergence" in leftover["4"][0] and "5323" in leftover["4"][0] and "the unit after #5323" in leftover["4"][0]
    assert "engram_embedding_cluster" in leftover["5"][0] and "one-pass similarity matrix" in leftover["5"][0] \
        and "a later unit" in leftover["5"][0]
    assert "engram_diagnose" in leftover["6"][0] and "5325" in leftover["6"][0]
    for words in ("git ls-files", "subprocess", "HOME", "ENGRAM_HOME", "2026-12-26", "none in S-3a"):
        assert words in leftover["6"][0], words
    assert "the follow-up unit of #5325" not in leftover["6"][0], "the old plan still stands in the ledger"
    s3a_text = " ".join(r for r in rows if "S-3a" in r)
    assert "seven" not in s3a_text and "six pure-read" not in s3a_text and "the six " not in s3a_text, "a stale tool count"


# ===================================================================================================== 8 latency
# Cell 8 is a MEASUREMENT, not a regression cell. Everything below was written, bands and seed included,
# BEFORE the first run, and is never tuned after seeing results (Amendment 1, pre-registered).
#   * Per tool family (list-like / analytics): N_CALLS calls per arm, interleaved in a seeded random
#     order, after WARMUP warm calls per arm, on a fixture store of LAT_OBS observations; source layout.
#   * The gate is an INTERVAL: a 95% bootstrap interval (RESAMPLES resamples, seed SEED) of each delta
#     (ON minus OFF, at p50 and at p95); the cell PASSES only if the interval's UPPER bound is under the band.
#   * NOISE CONTROL FIRST: an A/A pass (OFF vs OFF, same harness, same N, same seed scheme). Its interval's
#     upper bound must sit well inside the band (<= AA_P50_MS at p50 and <= AA_P95_MS at p95), else the family
#     reports `INSTRUMENT NOT SENSITIVE ENOUGH`: neither a pass nor a fail.
#   * When ANY family reports it, the cell is NON-GATING (a skip with the table printed, naming those families), never a
#     plain pass; only a run in which every family is sensitive and passes is a gating pass (`_fold_verdicts`).
#   * The platform is recorded with every row; the band applies per platform.
# Opt-in: `ENGRAM_S3A_LATENCY=1` (and marked `timing`, so a tracer skips it loudly). Not in the default selection.
# N per arm. 200 is the pre-registered value (Amendment 1). The opt-in env var lowers it ONLY for the real-store run,
# where a heavier scan call costs seconds (the override was introduced for `engram_scan_emergence`, about 3 s on a store
# of 3,000 nodes, which is no longer in this cell) and 200 interleaved calls per arm and pass could take an hour; a run
# at another N says so in its printed header.
PREREGISTERED_N = 200
N_FLOOR = 20  # an override below the warm-up count would print zero-width intervals and a silent A/A control


def _n_calls() -> int:
    """The override is parsed defensively: anything that is not an integer of at least `N_FLOOR` is ignored (a bad
    value must not break collection of the file, nor weaken the gate down to one sample)."""
    raw = os.environ.get("ENGRAM_S3A_LATENCY_N")
    try:
        n = int(raw) if raw else PREREGISTERED_N
    except ValueError:
        return PREREGISTERED_N
    return n if n >= N_FLOOR else PREREGISTERED_N


N_CALLS = _n_calls()
N_OVERRIDDEN = N_CALLS != PREREGISTERED_N  # a run at another N is a MEASUREMENT, never a gate
WARMUP = 20
SEED = 20261217
RESAMPLES = 1000
BAND_P50_MS = 15.0
BAND_P95_MS = 40.0
AA_P50_MS = 5.0
AA_P95_MS = 15.0
LAT_OBS = 120
FAMILIES = {
    "list-like": [("engram_list", "{}"), ("engram_list", '{"node_type": "observation_factual", "limit": 20}'),
                  ("engram_list_focused", None), ("engram_focus_sets", None)],
    # engram_diagnose and engram_embedding_cluster left S-3a (with engram_scan_emergence): the `scans` family held only
    # embedding_cluster and is gone, `analytics` holds stats alone; bands, N, seed, resamples and A/A limits unchanged
    "analytics": [("engram_stats", "{}")],
}

V_PASS = "PASS"
V_MISSED = "BAND MISSED"
V_INSENSITIVE = "INSTRUMENT NOT SENSITIVE ENOUGH"


def _fold_verdicts(verdicts: dict, overridden: bool):
    """Fold the per-family verdicts into the cell's outcome: -> (outcome, reason), outcome one of
      "pass"        every family is sensitive and passed: the ONLY gating pass;
      "fail"        a SENSITIVE family missed its band (a family reports BAND MISSED only if its A/A control was
                    sensitive), whatever the others say;
      "non-gating"  the run says nothing the gate can stand on: some family (or all) is INSTRUMENT NOT SENSITIVE ENOUGH
                    and none missed, or the N override is on (a measurement, never the pre-registered gate).
    A mixed run (one family insensitive, the rest PASS) is NOT a plain pass: a green cell would hide that a family went
    unmeasured (Aleph's colleague-read suggestion). `verdicts` maps family -> V_PASS / V_MISSED / V_INSENSITIVE."""
    missed = [f for f, v in verdicts.items() if v == V_MISSED]
    insensitive = [f for f, v in verdicts.items() if v == V_INSENSITIVE]
    if overridden:
        return "non-gating", f"N override of the pre-registered {PREREGISTERED_N}: a measurement, never the gate"
    if missed:
        return "fail", f"latency band missed for {missed}"
    if insensitive:
        return "non-gating", f"INSTRUMENT NOT SENSITIVE ENOUGH for {insensitive}: neither a pass nor a fail"
    return "pass", ""


def test_8_the_verdict_folding_only_an_all_sensitive_all_pass_run_is_a_gating_pass():
    """Cell 8 (verdict folding; no timing). All PASS -> pass; any BAND MISSED -> fail (also beside an insensitive family);
    some insensitive and the rest PASS -> NON-GATING (the case a plain pass would have hidden); all insensitive ->
    non-gating; the N override -> non-gating whatever the families say. The reason names the insensitive families."""
    P, M, I = V_PASS, V_MISSED, V_INSENSITIVE
    assert _fold_verdicts({"a": P, "b": P}, False) == ("pass", "")
    assert _fold_verdicts({"a": P}, False) == ("pass", "")
    assert _fold_verdicts({"a": P, "b": M}, False)[0] == "fail"
    assert _fold_verdicts({"a": M}, False)[0] == "fail"
    assert _fold_verdicts({"a": I, "b": M}, False)[0] == "fail"  # a sensitive family missed: still a failure
    out, why = _fold_verdicts({"list-like": P, "analytics": I}, False)
    assert out == "non-gating" and "analytics" in why and "list-like" not in why, (out, why)
    out, why = _fold_verdicts({"list-like": I, "analytics": I}, False)
    assert out == "non-gating" and "list-like" in why and "analytics" in why, (out, why)
    assert _fold_verdicts({"a": P, "b": P}, True)[0] == "non-gating"
    assert _fold_verdicts({"a": M, "b": I}, True)[0] == "non-gating"
    assert _fold_verdicts({"a": I}, True)[0] == "non-gating"
    assert list(FAMILIES) == ["list-like", "analytics"], "the families are list-like and analytics"


def test_8_the_n_override_is_parsed_defensively_and_cannot_fall_below_its_floor(monkeypatch):
    """Cell 8's N override (real-store run only). Unset, empty, non-integer, and below-floor values all give the
    pre-registered N (a bad value must neither break collection nor weaken the gate to one sample); a valid value at
    or above the floor is used, and `N_OVERRIDDEN` marks that run non-gating."""
    for raw, expected in [(None, 200), ("", 200), ("abc", 200), ("1.5", 200), ("1", 200), ("19", 200),
                          ("20", 20), ("40", 40), ("200", 200)]:
        if raw is None:
            monkeypatch.delenv("ENGRAM_S3A_LATENCY_N", raising=False)
        else:
            monkeypatch.setenv("ENGRAM_S3A_LATENCY_N", raw)
        assert _n_calls() == expected, (raw, expected)


def _pct(values, q):
    s = sorted(values)
    k = (len(s) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def _delta_interval(a, b, q, rng):
    """(point, lo, hi): the delta of the q-quantile of b over a, and its 95% bootstrap interval."""
    point = _pct(b, q) - _pct(a, q)
    deltas = []
    for _ in range(RESAMPLES):
        ra = [a[rng.randrange(len(a))] for _ in a]
        rb = [b[rng.randrange(len(b))] for _ in b]
        deltas.append(_pct(rb, q) - _pct(ra, q))
    deltas.sort()
    return point, deltas[int(0.025 * RESAMPLES)], deltas[min(int(0.975 * RESAMPLES), RESAMPLES - 1)]


def _measure(fx, tools, flag_a, flag_b, seed):
    """Interleaved A/B timings in ms: arm A runs with the flag `flag_a`, arm B with `flag_b`."""
    rng = random.Random(seed)
    a, b = [], []

    def timed(flag, k):
        tool, payload = tools[k % len(tools)]
        p = fx.payload(payload)
        fx.set_flag(flag)
        t0 = time.perf_counter()
        reply = fx.call(tool, p)
        ms = (time.perf_counter() - t0) * 1000.0
        # a measurement of a failing call is not a measurement: every timed reply must be the tool's own answer
        parsed = json.loads(reply)
        assert isinstance(parsed, dict) and "error" not in parsed and parsed.get("status") not in (
            "unavailable", "rejected"), (tool, flag, reply[:300])
        return ms

    for k in range(WARMUP):
        timed(flag_a, k)
        timed(flag_b, k)
    for k in range(N_CALLS):
        order = [(flag_a, a), (flag_b, b)]
        rng.shuffle(order)
        for flag, bucket in order:
            bucket.append(timed(flag, k))
    return a, b


@requires_linux_owner
@pytest.mark.timing
@pytest.mark.skipif(os.environ.get("ENGRAM_S3A_LATENCY") != "1",
                    reason="cell 8 is a measurement: set ENGRAM_S3A_LATENCY=1 to run it (not in the default selection)")
def test_8_latency_delta_per_family_flag_off_vs_flag_on(fx, capsys):
    """Cell 8 (A6, Amendment 1). Prints one row per family and arm pair, with the platform; asserts the
    interval gate; a run in which ANY family's A/A noise control says the instrument is not sensitive enough, or that
    uses the N override, is NON-GATING (a skip, table printed): see `_fold_verdicts`."""
    real_store = os.environ.get("ENGRAM_S3A_LATENCY_STORE")
    if real_store:
        # REAL-STORE MODE (lead's ruling 12-18: a toy store can pass for the wrong reason): the fixture's
        # knowledge.db is replaced by a copy of the given store, taken through the SQLite backup API (WAL-aware,
        # source opened read-only). `@ids` becomes the first 50 embedded node ids of that store.
        src = sqlite3.connect(f"file:{real_store}?mode=ro", uri=True)
        dst = sqlite3.connect(str(fx.home / "knowledge.db"))
        src.backup(dst)
        n_nodes = dst.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
        fx.ids = [r[0] for r in dst.execute("SELECT id FROM nodes WHERE embedding IS NOT NULL ORDER BY id LIMIT 50")]
        dst.close()
        src.close()
        # a copy taken at an older schema must be migrated before the owner will start on it: forget this path's
        # once-per-process setup mark so the next direct open runs the migration ladder on the copy
        fx.core._db_setup_done_paths.clear()
        fx.call("engram_stats", "{}")
        store_desc = f"a copy of a real store, {n_nodes} nodes"
    else:
        for i in range(LAT_OBS):  # the module's own store is grown in place; this cell runs last in the file
            fx.srv.engram_add_observation(payload_json=json.dumps({
                "url": f"https://example.com/lat{i}", "title": "Latency source",
                "quoted_text": f"Latency claim number {i}.", "interpretation": "Latency fixture.",
                "claim": f"Latency claim number {i}.", "quote_type": "attributed_analysis"}))
        store_desc = f"{LAT_OBS + 8} observations"
    plat = f"{sys.platform} {platform.platform()} python {platform.python_version()} ({platform.python_implementation()})"
    rows, verdicts = [], {}
    # The ON arm talks to a REAL owner PROCESS (not a thread of this one: a thread would leave out the scheduler
    # hops of a cross-process round trip). The calls it makes are counted on the client side.
    served = []
    real_read = fx.ec.read

    def counting_read(method, params, **kw):
        served.append(method)
        return real_read(method, params, **kw)

    fx.ec.read = counting_read
    try:
        with real_owner_process(fx):
            rows, verdicts = _measure_all(fx, plat, served)
    finally:
        fx.ec.read = real_read
    fx.set_flag(ABSENT)
    _print_cell_8(capsys, rows, store_desc)
    outcome, reason = _fold_verdicts(verdicts, N_OVERRIDDEN)
    assert outcome != "fail", f"{reason}: see the printed table (a finding, not a changed band)"
    if outcome == "non-gating":
        pytest.skip(f"NON-GATING: {reason} (the table above is the measurement)")


@contextlib.contextmanager
def real_owner_process(fx):
    """`python engramd_owner.py` on the fixture home, until the ping answers; terminated afterwards (a process
    this cell started, stopped by its own handle)."""
    errlog = tempfile.TemporaryFile()
    proc = subprocess.Popen([sys.executable, str(SRC / "engramd_owner.py")], env=dict(os.environ, ENGRAM_HOME=str(fx.home)),
                            stdout=subprocess.DEVNULL, stderr=errlog)
    sock = fx.ec.socket_path_for_home(fx.home)
    try:
        deadline = time.monotonic() + 60
        while True:
            if proc.poll() is not None:
                errlog.seek(0)
                raise AssertionError(f"the owner process exited {proc.returncode}: {errlog.read()[-800:]!r}")
            if isinstance(fx.ec.read("ping", {}, timeout=1.0, socket_path=sock), fx.ec.Ok):
                break
            assert time.monotonic() < deadline, "the owner process never answered its ping"
            time.sleep(0.1)
        yield proc
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        errlog.close()


def _measure_all(fx, plat, served):
    """-> (rows, verdicts): one printed row per family, and family -> V_PASS / V_MISSED / V_INSENSITIVE for
    `_fold_verdicts`. The numbers are computed exactly as before; only the folding moved out."""
    rows, verdicts = [], {}
    for family, tools in FAMILIES.items():
        rng = random.Random(SEED)
        n0 = len(served)
        aa_a, aa_b = _measure(fx, tools, False, False, SEED)
        assert len(served) == n0, "the A/A pass reached the owner: both arms must be the direct path"
        aa50 = _delta_interval(aa_a, aa_b, 0.50, rng)
        aa95 = _delta_interval(aa_a, aa_b, 0.95, rng)
        ab_a, ab_b = _measure(fx, tools, False, True, SEED)
        # the ON arm really went through the owner: one ping and one tool op per call (warm-up included)
        ops = served[n0:]
        assert ops.count("ping") == N_CALLS + WARMUP and len(ops) == 2 * (N_CALLS + WARMUP), (family, len(ops))
        ab50 = _delta_interval(ab_a, ab_b, 0.50, rng)
        ab95 = _delta_interval(ab_a, ab_b, 0.95, rng)
        sensitive = aa50[2] <= AA_P50_MS and aa95[2] <= AA_P95_MS
        verdict = V_INSENSITIVE if not sensitive else (
            V_PASS if ab50[2] < BAND_P50_MS and ab95[2] < BAND_P95_MS else V_MISSED)
        absolute = (_pct(ab_a, 0.50), _pct(ab_a, 0.95), _pct(ab_b, 0.50), _pct(ab_b, 0.95))
        verdicts[family] = verdict  # only the pre-registered N gates: `_fold_verdicts` takes N_OVERRIDDEN
        if N_OVERRIDDEN:
            verdict += f" [OVERRIDE of pre-registered N={PREREGISTERED_N}: NON-GATING]"
        rows.append((family, plat, aa50, aa95, ab50, ab95, verdict, absolute))
    return rows, verdicts


def _print_cell_8(capsys, rows, store_desc):
    with capsys.disabled():
        if N_OVERRIDDEN:
            print(f"\ncell 8 OVERRIDE: N={N_CALLS} per arm instead of the pre-registered {PREREGISTERED_N}: "
                  "every verdict below is NON-GATING (a measurement, not the pre-registered gate)")
        print(f"\ncell 8: N={N_CALLS} per arm, warmup={WARMUP}, seed={SEED}, resamples={RESAMPLES}, store={store_desc}, "
              f"bands p50<{BAND_P50_MS} ms p95<{BAND_P95_MS} ms, A/A <= {AA_P50_MS}/{AA_P95_MS} ms, owner = a real process")
        for family, plat_, aa50, aa95, ab50, ab95, verdict, absolute in rows:
            f = lambda t: f"{t[0]:+.2f} [{t[1]:+.2f}, {t[2]:+.2f}]"  # noqa: E731
            print(f"  {family:10s} | {plat_} | A/A p50 {f(aa50)} p95 {f(aa95)} | A/B p50 {f(ab50)} p95 {f(ab95)} | {verdict}")
            print(f"  {'':10s}   absolute ms, direct p50/p95 {absolute[0]:.2f}/{absolute[1]:.2f}, owner p50/p95 "
                  f"{absolute[2]:.2f}/{absolute[3]:.2f}")
