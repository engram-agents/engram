"""engram#5100 slice 4, round 3, group 2 (A-1): the visible half of the freshness contract.

Contract (ruling 1, amendment 2 [C], item 5): every page that shows snapshot data renders the
snapshot's `built_at`, a "stale" mark, a "future" mark and the payload `notes`, including "shown in
place of the refused own view". One shared snippet, `static/snapshot-banner.js`, used by every
such page: graph, health, stats and moments. (Calibration has no page of its own: the health and
stats pages show its numbers beside their own payload's mark. The config page shows no snapshot
data at all: it says "not available from a snapshot" for every seat but the own one and reads that
seat's config.json, so it carries no mark.)

The payload names these as `snapshot.built_at`, `snapshot.stale`, `snapshot.future` and `notes`
(`Handler._page`); a seat with no snapshot carries `notes` and the named `unavailable` reason.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent.parent / "src" / "engram"))
sys.path.append(str(Path(__file__).resolve().parent))

import viz_health_page_node as health_page  # noqa: E402
import viz_snapshot_fixtures as fx  # noqa: E402

NODE = shutil.which("node")
VIZ = Path(__file__).resolve().parent.parent / "src" / "engram" / "viz"
BANNER_JS = VIZ / "static" / "snapshot-banner.js"
BANNER_SRC = "/static/snapshot-banner.js"

# page -> (route, the file holding the page's own script, the payload variable it passes)
PAGES = {
    "graph": ("/", VIZ / "static" / "graph.js"),
    "health": ("/health", VIZ / "templates" / "health.html"),
    "stats": ("/stats", VIZ / "templates" / "stats.html"),
    "moments": ("/moments", VIZ / "static" / "moments.js"),
}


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


def _readers():
    from viz.data import graph, health, moments, stats
    return {"graph": (graph.get_graph_index, {"nodes": [], "edges": []}),
            "health": (health.get_health_data, {}),
            "stats": (stats.get_stats_data, {}),
            "moments": (moments.load_moments, {"groups": []})}


def _payload(page, agent="sol"):
    from viz.server import Handler
    reader, base = _readers()[page]
    return Handler._page(None, agent, reader, base)


def _world(tmp_path, monkeypatch, agents, *, now=None, own_mode=None):
    """The own seat with its own view and a shared full view, both published at `now`."""
    root = fx.make_root(tmp_path)
    me = fx.seed_seat(tmp_path, root, "sol", view="full", own=True, now=now)
    if own_mode is not None:
        os.chmod(me.own, own_mode)
    monkeypatch.setenv("ENGRAM_HOME", str(me.home))
    agents.configure_agents_from_args(_args(root))
    return me


# --- the snippet itself, executed -----------------------------------------------------------------

_FAKE_DOM = r"""
function El(tag) { this.tag = tag; this.children = []; this.attrs = {}; this.style = {};
  this.parentNode = null; this._text = ''; this.className = ''; }
El.prototype.setAttribute = function (k, v) { this.attrs[k] = String(v); };
El.prototype.getAttribute = function (k) { return this.attrs[k]; };
Object.defineProperty(El.prototype, 'textContent', {
  get: function () { return this._text + this.children.map(c => c.textContent).join(''); },
  set: function (v) { this._text = String(v); this.children = []; } });
El.prototype.appendChild = function (c) { c.parentNode = this; this.children.push(c); return c; };
El.prototype.remove = function () { if (this.parentNode) {
  this.parentNode.children = this.parentNode.children.filter(x => x !== this); } };
El.prototype.insertAdjacentElement = function (where, e) {
  var p = this.parentNode, i = p.children.indexOf(this); e.parentNode = p;
  p.children.splice(where === 'afterend' ? i + 1 : i, 0, e); return e; };
var body = new El('body'), nav = new El('div'); nav.attrs.class = 'nav'; body.appendChild(nav);
global.document = {
  body: body, createElement: function (t) { return new El(t); },
  getElementById: function (id) { var f = null; (function w(e) { if (e.attrs.id === id) f = e;
    e.children.forEach(w); })(body); return f; },
  querySelector: function (sel) { return sel === '.nav' ? nav : null; } };
global.window = global;
"""


def _run_banner(payload, call="show"):
    """Execute the shipped snippet under node over `payload`: the marks it describes and the text
    it put on the page."""
    code = (_FAKE_DOM + "require('vm');\n"
            + "eval(require('fs').readFileSync(" + json.dumps(str(BANNER_JS)) + ", 'utf8'));\n"
            + "var p = " + json.dumps(payload) + ";\n"
            + "var lines = window.engramSnapshotBanner.describe(p);\n"
            + "window.engramSnapshotBanner.show(p);\n"
            + "var host = document.getElementById('snapshot-banner');\n"
            + "console.log(JSON.stringify({lines: lines, "
            + "shown: host ? host.textContent : null, "
            + "marks: host ? host.children.map(c => c.attrs['data-mark']) : [], "
            + "after_nav: host ? body.children.indexOf(host) === 1 : null}));\n")
    out = subprocess.run([NODE, "-e", code], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


needs_node = pytest.mark.skipif(NODE is None, reason="node not installed; static checks still run")


@needs_node
def test_r3_g2_a_fresh_snapshot_shows_built_at_and_no_stale_or_future_mark():
    r = _run_banner({"snapshot": {"built_at": "2026-12-01T10:00:00Z", "stale": False,
                                  "future": False, "view": "full"}, "notes": []})
    assert "2026-12-01T10:00:00Z" in r["shown"]
    assert r["marks"] == ["built_at"] and r["after_nav"] is True


@needs_node
def test_r3_g2_a_stale_snapshot_shows_the_stale_mark():
    r = _run_banner({"snapshot": {"built_at": "2026-12-01T10:00:00Z", "stale": True,
                                  "future": False}, "notes": []})
    assert "stale" in r["marks"] and "future" not in r["marks"]
    assert "STALE" in r["shown"]


@needs_node
def test_r3_g2_a_future_snapshot_shows_the_future_mark_and_no_stale_mark():
    r = _run_banner({"snapshot": {"built_at": "2099-01-01T00:00:00Z", "stale": False,
                                  "future": True}, "notes": []})
    assert "future" in r["marks"] and "stale" not in r["marks"]
    assert "FUTURE" in r["shown"] and "2099-01-01T00:00:00Z" in r["shown"]


@needs_node
def test_r3_g2_the_in_place_of_note_is_shown_verbatim():
    note = "shown in place of the refused own view (own_file_mode: /h/own.db has mode 0o644)"
    r = _run_banner({"snapshot": {"built_at": "2026-12-01T10:00:00Z", "stale": False,
                                  "future": False}, "notes": [note]})
    assert "note" in r["marks"] and note in r["shown"]


@needs_node
def test_r3_g2_a_seat_with_no_snapshot_still_shows_its_notes():
    r = _run_banner({"error": "unavailable: x", "notes": ["this seat's own view is not published yet"]})
    assert "this seat's own view is not published yet" in r["shown"]
    assert "built_at" not in r["marks"]


@needs_node
def test_r3_g2_a_payload_with_nothing_to_say_shows_no_banner():
    r = _run_banner({"groups": []})
    assert r["lines"] == [] and r["shown"] is None


@needs_node
def test_r3_g2_the_file_text_in_a_note_is_text_never_markup():
    """`textContent` only: the note carries text out of a published file (a detail string)."""
    src = BANNER_JS.read_text()
    assert "innerHTML" not in src and "insertAdjacentHTML" not in src
    plant = "<img src=x onerror=alert(1)>"
    r = _run_banner({"notes": [plant]})
    assert plant in r["shown"]  # shown as the characters, by textContent


@needs_node
def test_r3_g2_a_second_show_replaces_the_banner_it_does_not_stack():
    code = (_FAKE_DOM + "eval(require('fs').readFileSync(" + json.dumps(str(BANNER_JS))
            + ", 'utf8'));\nvar B = window.engramSnapshotBanner;\n"
            "B.show({snapshot:{built_at:'A', stale:true, future:false}, notes:[]});\n"
            "B.show({snapshot:{built_at:'B', stale:false, future:false}, notes:[]});\n"
            "var hosts = body.children.filter(c => c.attrs.id === 'snapshot-banner');\n"
            "console.log(JSON.stringify({n: hosts.length, text: hosts[0].textContent}));\n")
    out = json.loads(subprocess.run([NODE, "-e", code], capture_output=True, text=True,
                                    check=True).stdout)
    assert out["n"] == 1 and "B" in out["text"] and "STALE" not in out["text"]


# --- the pages: every one that shows snapshot data uses the one snippet ----------------------------


@pytest.mark.parametrize("page", list(PAGES))
def test_r3_g2_the_page_loads_the_shared_snippet_and_hands_it_its_payload(page):
    from viz import routes
    route, script_file = PAGES[page]
    served = routes.PAGE_ROUTES[route]
    assert served.count(f'<script src="{BANNER_SRC}"></script>') == 1, page
    # the snippet is loaded BEFORE the script that calls it (graph, moments: their own file;
    # health, stats: the inline script, which starts its fetch on load)
    own_script = {"graph": "/static/graph.js", "moments": "/static/moments.js"}.get(page)
    first_user = served.index(own_script) if own_script else served.index("_withAgent")
    assert served.index(BANNER_SRC) < first_user, page
    if page == "health":
        return  # its inline script is RUN under node, on both branches: the cell below
    src = script_file.read_text()
    calls = [ln for ln in src.splitlines() if "engramSnapshotBanner" in ln and ".show(" in ln]
    assert calls, f"{page}: its script never calls engramSnapshotBanner.show(...)"
    # it hands over the payload the page fetched (`data`), nothing else
    assert all(re.search(r"engramSnapshotBanner\.show\(\s*data\s*\)", ln) for ln in calls), calls
    # and it does so before the page can return on an error: nothing between the parse of the
    # response and the call returns
    at = src.index("engramSnapshotBanner.show(")
    since_parse = src[src.rindex(".json()", 0, at):at]
    assert not re.search(r"\breturn\b", since_parse), page


_HEALTH_OK = {"backup_capability": {"available": True}, "current_turn": 3, "node_counts": {},
              "total_nodes": 0, "total_current": 0, "edge_counts": {}, "total_edges": 0,
              "confidence_distribution": {}, "tainted": 0, "stale": 0, "retracted": 0, "orphans": 0,
              "embedding_pct": None, "feeling_reports": 0, "questions_total": 0,
              "questions_resolved": 0, "conjectures_total": 0, "conjectures_resolved": 0,
              "edit_by_day": {}, "health_trend": [], "health_score": 71.0,
              "snapshot": {"built_at": "2026-12-01T10:00:00Z", "stale": True, "future": False},
              "notes": ["shown in place of the refused own view (own_file_mode: /h/own.db)"]}


@needs_node
@pytest.mark.parametrize("branch", ["success", "error"])
def test_r4_gc_the_health_page_hands_the_banner_its_payload_on_both_branches(branch, tmp_path):
    """The health page's inline script, run under node: `engramSnapshotBanner.show(data)` is called
    with the payload the page fetched whether the payload is a read (success branch) or an error
    (the branch that returns early), so a seat with no readable snapshot still shows its notes."""
    data = dict(_HEALTH_OK)
    if branch == "error":
        data = {"error": "unavailable: snapshot of version 3 cannot be read by this viz",
                "notes": ["this seat's own view is not published yet"],
                "backup_capability": {"available": True}}
    out = health_page.run_page(data, None, None, tmp_path=tmp_path)
    assert out["banner_calls"] == 1, (branch, out["banner_calls"])
    assert out["banner_payloads"][0] == data
    # the branch really ran: the success branch drew the cards, the error branch the error text
    if branch == "success":
        assert "Overview" in out["cards"]
    else:
        assert "cannot be read by this viz" in out["cards"] and "Overview" not in out["cards"]


def test_r3_g2_the_snippet_is_one_static_file_in_the_flat_static_directory():
    assert BANNER_JS.is_file() and BANNER_JS.parent == VIZ / "static"
    import json as _json
    tiers = _json.loads((Path(__file__).resolve().parent.parent / "src" / "build" / "packaging"
                         / "tiers.json").read_text())
    entries = [e for e in tiers["mechanisms"] if e.get("path") == "viz/static/snapshot-banner.js"]
    assert len(entries) == 1 and entries[0]["tier"] == "convenience"


# --- the payload the snippet reads, from the real readers, for every page ---------------------------


@pytest.mark.parametrize("page", list(PAGES))
def test_r3_g2_a_stale_file_reaches_the_page_marked_stale(page, agents, tmp_path, monkeypatch):
    _world(tmp_path, monkeypatch, agents, now=fx.utcnow() - timedelta(hours=3))
    p = _payload(page)
    assert p["snapshot"]["stale"] is True and p["snapshot"]["future"] is False
    assert p["snapshot"]["built_at"]
    if NODE:
        r = _run_banner(p)
        assert "stale" in r["marks"] and p["snapshot"]["built_at"] in r["shown"]


@pytest.mark.parametrize("page", list(PAGES))
def test_r3_g2_a_future_file_reaches_the_page_marked_future(page, agents, tmp_path, monkeypatch):
    _world(tmp_path, monkeypatch, agents, now=fx.utcnow() + timedelta(hours=3))
    p = _payload(page)
    assert p["snapshot"]["future"] is True and p["snapshot"]["stale"] is not True
    if NODE:
        r = _run_banner(p)
        assert "future" in r["marks"] and "stale" not in r["marks"]


@pytest.mark.parametrize("page", ["graph", "health", "stats"])
def test_r3_g2_a_refused_own_view_reaches_the_page_labelled_in_place_of(
        page, agents, tmp_path, monkeypatch):
    _world(tmp_path, monkeypatch, agents, own_mode=0o644)
    p = _payload(page)
    assert p["snapshot"]["view"] == "full" and p["snapshot"]["kind"] == "shared"
    text = " ".join(p["notes"])
    assert "shown in place of the refused own view" in text and "own_file_mode" in text
    if NODE:
        r = _run_banner(p)
        assert "shown in place of the refused own view" in r["shown"] and "note" in r["marks"]


def test_r3_g2_the_moments_page_with_a_refused_own_view_carries_the_label_too(
        agents, tmp_path, monkeypatch):
    _world(tmp_path, monkeypatch, agents, own_mode=0o644)
    p = _payload("moments")
    assert "shown in place of the refused own view" in " ".join(p["notes"])
    if NODE:
        assert "shown in place of the refused own view" in _run_banner(p)["shown"]
