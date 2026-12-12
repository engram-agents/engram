"""Run the health page's real inline script under node, with a stub DOM and a stub `fetch` that
answers each of the page's three requests from the payloads a cell hands in (engram#5100 slice 4,
round 4). The script runs exactly as the browser would load it: `loadHealth()` fires on load, the
three `fetch(...).then(r => r.json())` calls resolve, and the page renders or takes its error
branch. What comes back is what the page wrote: the cards' markup, the trend svg's markup, the
loading line, and every payload `engramSnapshotBanner.show(...)` was handed.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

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
const shown = [];
const answers = {data: JSON.parse(process.env.PAGE_DATA), cal: JSON.parse(process.env.PAGE_CAL),
                 v2: JSON.parse(process.env.PAGE_V2)};
function fetchStub(url) {
  const which = url.indexOf('/api/health/v2/live') === 0 ? 'v2'
    : url.indexOf('/api/calibration') === 0 ? 'cal' : 'data';
  return Promise.resolve({json: () => Promise.resolve(answers[which])});
}
const sandbox = {document, console, window: null, URL, localStorage: {getItem() { return null; },
  setItem() {}}, fetch: fetchStub, setTimeout, setInterval() {}, Math, Number,
  String, Array, JSON, Object, Promise, Date, isFinite, parseInt, parseFloat, history: {replaceState() {}},
  engramSnapshotBanner: {show(p) { shown.push(p); }}};
sandbox.window = sandbox;
sandbox.window.location = {href: 'http://x/health', search: ''};
vm.createContext(sandbox);
vm.runInContext(require('fs').readFileSync(process.env.PAGE_SCRIPT, 'utf8'), sandbox);
setTimeout(() => {
  console.log(JSON.stringify({cards: els['cards'] ? els['cards'].innerHTML : null,
    trend_svg: els['trend-svg'] ? els['trend-svg'].innerHTML : null,
    loading: els['loading'] ? els['loading'].textContent : null,
    dashboard_display: els['dashboard'] ? els['dashboard'].style.display : null,
    banner_calls: shown.length, banner_payloads: shown}));
}, 60);
"""


def page_script(text: "str | None" = None) -> str:
    """The page's inline script (the one block without a `src`), from `text` or the file."""
    text = HEALTH.read_text(encoding="utf-8") if text is None else text
    blocks = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", text, re.S)
    assert len(blocks) == 1, len(blocks)
    return blocks[0]


def run_page(data, v2=None, cal=None, *, tmp_path, html_text=None) -> dict:
    """Load the page with these three payloads (/api/health, /api/health/v2/live, /api/calibration)
    and return what it wrote. `html_text` runs a different copy of the page (a mutant)."""
    script = Path(tmp_path) / "health-inline-script.js"
    script.write_text(page_script(html_text), encoding="utf-8")
    env = {**os.environ, "PAGE_SCRIPT": str(script), "PAGE_DATA": json.dumps(data),
           "PAGE_V2": json.dumps(v2), "PAGE_CAL": json.dumps(cal)}
    out = subprocess.run([NODE, "-e", _HARNESS], capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stderr[-1500:]
    return json.loads(out.stdout)
