"""engram#5100 slice 4, round 3, group 3 (A-2): one named state for a page read error.

Contract (amendment 3, item 2): wherever a page read raises sqlite3.Error on a file that passed
the reader checks (a table dropped or a column lost after publish, a version this viz cannot
read), the page payload carries ONE state:

    error == "unavailable: snapshot of version N cannot be read by this viz"

with N the file's own schema version, and the view (the page and the snapshot's view) named in
`detail`. No old "start the MCP server first" remedy, no "Schema not initialised yet", no raw SQLite
text, no crash. Pages: health, calibration, the graph index, search, one node, moments, the stats
page, and the live health score (health v2).

A cell drops a table the page reads AFTER publish (a real file edit), reads the page through the
real HTTP handler, and asserts that exact state.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent.parent / "src" / "engram"))
sys.path.append(str(Path(__file__).resolve().parent))

import viz_snapshot_fixtures as fx  # noqa: E402


def _args(root):
    return argparse.Namespace(snapshot_root=root, config=None, db=None, no_autodetect=False)


@pytest.fixture
def agents():
    from viz import agents as a
    saved = (dict(a.AGENTS), a.DEFAULT_AGENT, a._AGENT_STARTUP_MODE, a._AGENT_STARTUP_CONFIG,
             a._AGENT_CACHE_TS, getattr(a, "SNAPSHOT_ROOT", None))
    yield a
    (a.AGENTS, a.DEFAULT_AGENT, a._AGENT_STARTUP_MODE, a._AGENT_STARTUP_CONFIG,
     a._AGENT_CACHE_TS) = saved[:5]
    a.SNAPSHOT_ROOT = saved[5]


@pytest.fixture
def http_get():
    from http.server import ThreadingHTTPServer
    from viz.server import Handler
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    def get(path):
        c = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=20)
        try:
            c.request("GET", path)
            r = c.getresponse()
            body = r.read()
            return r.status, (json.loads(body) if body else None)
        finally:
            c.close()

    yield get
    server.shutdown()
    server.server_close()
    t.join(5)


def _break(path, *statements):
    """Edit a published file in place (it is `immutable` for the reader, a plain file to us)."""
    os.chmod(path, 0o600)
    c = sqlite3.connect(path)
    for st in statements:
        c.execute(st)
    c.commit()
    c.close()


def _version(path):
    c = sqlite3.connect(path)
    try:
        return c.execute("SELECT schema_version FROM snapshot_meta").fetchone()[0]
    finally:
        c.close()


def _world(tmp_path, monkeypatch, agents, *, own=True, view="full"):
    root = fx.make_root(tmp_path)
    me = fx.seed_seat(tmp_path, root, "sol", view=view, own=own)
    monkeypatch.setenv("ENGRAM_HOME", str(me.home))
    agents.configure_agents_from_args(_args(root))
    return me


def _state(n):
    return f"unavailable: snapshot of version {n} cannot be read by this viz"


OLD_TEXT = ("Schema not initialised", "start the MCP server", "Could not read the snapshot",
            "no such table", "no such column", "syntax error", "OperationalError")


# A page read that raises: (id, url, the page's name as `detail` gives it, which file, what to break)
# `which` picks the file: "own" the own view, "shared" the seat's shared file for a seat that is
# not the own seat (agent `zed`).
_CASES = [
    ("graph-nodes", "/api/graph", "graph", "own", ["DROP TABLE nodes"]),
    ("graph-edges", "/api/graph", "graph", "own", ["DROP TABLE edges"]),
    ("graph-nodes-full", "/api/graph", "graph", "shared", ["DROP TABLE nodes"]),
    ("health-nodes", "/api/health", "health", "own", ["DROP TABLE nodes"]),
    ("health-edges", "/api/health", "health", "own", ["DROP TABLE edges"]),
    ("health-health_trend", "/api/health", "health", "own", ["DROP TABLE health_trend"]),
    ("health-edit_counts", "/api/health", "health", "shared", ["DROP TABLE edit_counts"]),
    ("health-cascade_markers", "/api/health", "health", "own",
     ["DROP TABLE cascade_markers"]),
    ("calibration-nodes-own", "/api/calibration", "calibration", "own",
     ["DROP TABLE nodes"]),
    ("calibration-calibration-shared", "/api/calibration", "calibration", "shared",
     ["DROP TABLE calibration"]),
    ("search-nodes", "/api/search?q=claim", "search", "own", ["DROP TABLE nodes"]),
    ("node-nodes", "/api/node?id=n000", "graph", "own", ["DROP TABLE nodes"]),
    ("moments-nodes", "/api/moments", "moments", "own",
     ["DROP TABLE nodes", "CREATE VIEW nodes AS SELECT * FROM gone_after_publish"]),
    ("stats-state", "/api/stats", "stats", "own",
     ["DROP TABLE stats_state", "CREATE TABLE stats_state (lost_its_state_column TEXT)"]),
    ("live-health_trend-column", "/api/health/v2/live", "health live score", "own",
     ["DROP TABLE health_trend", "CREATE TABLE health_trend (turn INTEGER, health_score REAL)"]),
]


@pytest.mark.parametrize("cid,url,page,which,edits", _CASES, ids=[c[0] for c in _CASES])
def test_r3_g3_a_page_read_error_on_an_accepted_file_is_the_one_named_state(
        cid, url, page, which, edits, agents, tmp_path, monkeypatch, http_get):
    me = _world(tmp_path, monkeypatch, agents)
    if which == "own":
        agent, path = "sol", me.own
    else:
        root = agents.SNAPSHOT_ROOT
        zed = fx.seed_seat(tmp_path, root, "zed", view="full")
        zed.conn.close()
        agents._AGENT_CACHE_TS = 0.0
        agents.configure_agents_from_args(_args(root))
        agent, path = "zed", zed.shared
    _break(path, *edits)
    status, payload = http_get(f"{url}{'&' if '?' in url else '?'}agent={agent}")
    assert status == 200, (status, payload)
    n = _version(path)
    assert payload["error"] == _state(n), payload
    assert payload.get("unavailable") == "snapshot_unreadable", payload
    assert f"{page} page" in payload["detail"] and f"schema version {n}" in payload["detail"], payload
    blob = json.dumps(payload)
    assert not [t for t in OLD_TEXT if t in blob], payload


def test_r3_g3_the_state_names_the_view_the_file_and_the_version_n_the_files_own(
        agents, tmp_path, monkeypatch, http_get):
    me = _world(tmp_path, monkeypatch, agents)
    _break(me.own, "DROP TABLE nodes")
    _status, payload = http_get("/api/health?agent=sol")
    n = _version(me.own)
    assert payload["error"] == _state(n)
    assert "own view" in payload["detail"] and "health" in payload["detail"]
    assert payload["snapshot"]["schema_version"] == n and payload["snapshot"]["view"] == "own"


def test_r3_g3_the_version_before_the_current_one_is_named_by_its_own_number(
        agents, tmp_path, monkeypatch, http_get):
    """An accepted older file (version N-1) that a page cannot read says N-1, not the constant."""
    me = _world(tmp_path, monkeypatch, agents)
    current = _version(me.own)
    if current < 2:
        pytest.skip("no version before the current one for this view")
    _break(me.own, f"UPDATE snapshot_meta SET schema_version = {current - 1}", "DROP TABLE nodes")
    _status, payload = http_get("/api/graph?agent=sol")
    assert payload["error"] == _state(current - 1), payload


def test_r3_g3_the_raw_sqlite_text_is_logged_not_sent(agents, tmp_path, monkeypatch, http_get,
                                                       caplog):
    me = _world(tmp_path, monkeypatch, agents)
    _break(me.own, "DROP TABLE edges")
    import logging
    with caplog.at_level(logging.WARNING):
        _status, payload = http_get("/api/graph?agent=sol")
    assert "no such table" not in json.dumps(payload)
    assert any("no such table" in r.getMessage() for r in caplog.records), \
        "the SQLite text should reach the server log"


def test_r3_g3_a_readable_file_still_reads_normally(agents, tmp_path, monkeypatch, http_get):
    _world(tmp_path, monkeypatch, agents)
    for url in ("/api/graph", "/api/health", "/api/calibration", "/api/stats",
                "/api/search?q=claim", "/api/node?id=n000", "/api/health/v2/live"):
        status, payload = http_get(f"{url}{'&' if '?' in url else '?'}agent=sol")
        assert status == 200 and payload.get("unavailable") != "snapshot_unreadable", (url, payload)
