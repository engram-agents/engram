"""engram#5100 slice 4, round 3, group 5: the Health Score tile shows the last checkpoint score.

`/api/health/v2/live` now answers `{"available": True, "health_score": <as stored>, "as_of":
<built_at>, "live": False, "has_snapshot": False, ...}` from the open snapshot. The tile used to
draw only a composed health-v2 score (`has_snapshot` True), which a published file never carries,
so it said "health-v2 score unavailable" for a seat whose file HAS a checkpoint score. It now shows
that score, labelled "last checkpoint, as of <as_of>", and still says "unavailable" when the file
has none.

The cell executes the page's real inline script under node with a stub DOM and calls `render`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent.parent / "src" / "engram"))

NODE = shutil.which("node")
HEALTH = Path(__file__).resolve().parent.parent / "src" / "engram" / "viz" / "templates" / "health.html"

_HARNESS = r"""
const vm = require('vm');
const els = {};
function makeEl(id) {
  const t = {style: {}, classList: {toggle() {}, add() {}, remove() {}, contains() { return false; }},
             dataset: {}, children: [], innerHTML: '', textContent: '', value: ''};
  return new Proxy(t, {
    get(o, p) {
      if (p in o) return o[p];
      if (p === 'getContext') return () => new Proxy({}, {get: () => () => {}, set: () => true});
      return () => makeEl();
    },
    set(o, p, v) { o[p] = v; return true; } });
}
const document = {
  getElementById(id) { return els[id] || (els[id] = makeEl(id)); },
  querySelector() { return makeEl(); }, querySelectorAll() { return []; },
  createElement() { return makeEl(); }, addEventListener() {}, body: makeEl() };
const sandbox = {document, console, window: null, URL, localStorage: {getItem() { return null; },
  setItem() {}}, fetch: () => new Promise(() => {}), setTimeout, setInterval() {}, Math, Number,
  String, Array, JSON, Object, Promise, Date, isFinite, parseInt, parseFloat, history: {replaceState() {}}};
sandbox.window = sandbox;
sandbox.window.location = {href: 'http://x/health', search: ''};
vm.createContext(sandbox);
vm.runInContext(require('fs').readFileSync(process.env.TILE_SCRIPT, 'utf8'), sandbox);
const d = JSON.parse(process.env.TILE_DATA), v2 = JSON.parse(process.env.TILE_V2);
sandbox.render(d, v2);
console.log(JSON.stringify({cards: els['cards'].innerHTML}));
"""

_DATA = {"backup_capability": {"available": True}, "current_turn": 12, "node_counts": {},
         "total_nodes": 0, "total_current": 0, "edge_counts": {}, "total_edges": 0,
         "confidence_distribution": {}, "tainted": 0, "stale": 0, "retracted": 0, "orphans": 0,
         "embedding_pct": None, "feeling_reports": 0, "questions_total": 0,
         "questions_resolved": 0, "conjectures_total": 0, "conjectures_resolved": 0,
         "edit_by_day": {}, "health_trend": [], "health_score": 88.0}


def _script():
    m = re.search(r"<script>(.*?)</script>", HEALTH.read_text(), re.S)
    return m.group(1)


def _render(v2, tmp_path):
    script = tmp_path / "health-inline-script.js"
    script.write_text(_script())
    env = {**os.environ, "TILE_SCRIPT": str(script), "TILE_DATA": json.dumps(_DATA),
           "TILE_V2": json.dumps(v2)}
    out = subprocess.run([NODE, "-e", _HARNESS], capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stderr[-1500:]
    return json.loads(out.stdout)["cards"]


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_r3_g5_an_available_checkpoint_score_is_shown_labelled_last_checkpoint_as_of(tmp_path):
    live = {"available": True, "has_snapshot": False, "health_score": 88.0, "turn": 12,
            "as_of": "2026-12-01T10:00:00Z", "source": "snapshot", "live": False,
            "reason": "the stored checkpoint score 88.0 as of 2026-12-01T10:00:00Z: from the "
                      "published snapshot, not live"}
    card = _render(live, tmp_path)
    assert "88.00" in card
    assert "last checkpoint, as of 2026-12-01T10:00:00Z" in card
    assert "health-v2 score unavailable" not in card
    assert "LIVE" not in card  # it is not a live recompute

    # the other side of the same cell: with no available score the tile still says unavailable
    for none in (None, {"available": False, "has_snapshot": False,
                        "reason": "not available from this snapshot"},
                 {**live, "health_score": None}, {**live, "health_score": "n/a"}):
        card = _render(none, tmp_path)
        assert "health-v2 score unavailable" in card, none
        assert "last checkpoint" not in card, none
