"""engram#5100 slice 4, round 4, group B: the tainted / stale badge of the graph page's detail panel
escapes every id it joins.

Contract: in `graph.js` `renderDetailBody`, every element of `tainted_by`, every element of
`stale_by` and every value of `stale_replacement` is `escHtml`'d before it is joined into the string
handed to `insertAdjacentHTML`. The three come out of a published file's `cascade_markers` table
(`root_node`) and `nodes.superseded_by`, which the owner copies as they are.

The own view and the shared full view are read by the same `get_graph` (the own view differs only in
the columns it carries beyond the full view's), so both are cells here: a marker row in the own file
and one in the full file reach the badge the same way. The narrow view serves no graph page.

Harness (like `tests/test_viz_type_panel_4388.py`): the real source of `renderDetailBody`, brace-matched
out of the served `graph.js` and cut at the point where it turns to the type-specific fields
(`function field(`), plus the real `escHtml`, `isRetracted`, `isTainted` and `isStale`, run under node
against a body that records every fragment `insertAdjacentHTML` is given.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent.parent / "src" / "engram"))
sys.path.append(str(Path(__file__).resolve().parent))

from viz.data import graph as viz_graph  # noqa: E402
import viz_snapshot_fixtures as fx  # noqa: E402

NODE = shutil.which("node")
GRAPH_JS = Path(__file__).resolve().parent.parent / "src" / "engram" / "viz" / "static" / "graph.js"
PLANT = "<img src=x onerror=alert(1)>"
PLANT2 = "<img src=y onerror=alert(2)>"  # the second element of a list: every element is escaped
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed")
STAMP = "2026-12-10T15:37:19Z"


def _function(js, name):
    start = js.index("function " + name + "(")
    i = js.index("{", start)
    depth = 0
    while i < len(js):
        if js[i] == "{":
            depth += 1
        elif js[i] == "}":
            depth -= 1
            if depth == 0:
                return js[start:i + 1]
        i += 1
    raise AssertionError("unbalanced braces for " + name)


def _badge_source(js):
    """renderDetailBody up to the type-specific fields: the badges are all that is in it."""
    full = _function(js, "renderDetailBody")
    return full[:full.index("  function field(")] + "\n}"


def _run_badge(d, js=None):
    """The fragments `renderDetailBody` hands to `insertAdjacentHTML` for the node `d`."""
    js = GRAPH_JS.read_text(encoding="utf-8") if js is None else js
    code = "\n".join([
        "const calls = [];",
        "const body = {innerHTML: '', insertAdjacentHTML(where, html) { calls.push(html); }};",
        "const document = {getElementById: () => body};",
        _function(js, "escHtml"), _function(js, "isRetracted"), _function(js, "isTainted"),
        _function(js, "isStale"), _badge_source(js),
        "renderDetailBody(JSON.parse(process.env.BADGE_NODE));",
        "console.log(JSON.stringify(calls));",
    ])
    out = subprocess.run([NODE, "-e", code], capture_output=True, text=True,
                         env={**os.environ, "BADGE_NODE": json.dumps(d)})
    assert out.returncode == 0, out.stderr[-1500:]
    return json.loads(out.stdout)


class _Stub:
    def __init__(self, snap, conn):
        self.conn, self.view, self.built_at = conn, snap.view, snap.built_at
        self.schema_version = getattr(snap, "schema_version", None)


def _open(tmp_path, view):
    from viz.data import snapshot_reader as sr
    root = fx.make_root(tmp_path)
    seat = fx.seed_seat(tmp_path, root, "zed", view="full", own=(view == "own"))
    home = seat.home
    seat.conn.close()
    if view == "own":
        return sr.open_own(str(home), uid=os.geteuid())
    return sr.open_shared(root, "zed")


def _marker(node, root, op):
    return (f"INSERT INTO cascade_markers VALUES ('{node}', '{root.replace(chr(39), chr(39) * 2)}', "
            f"'{op}', 'pending', '{STAMP}')")


def _node_payload(snap, tmp_path, *statements, node_id="n000"):
    dst = Path(tmp_path) / f"copy-{abs(hash(statements))}.db"
    shutil.copy(snap.path, dst)
    c = sqlite3.connect(dst)
    c.execute("DELETE FROM cascade_markers")
    for st in statements:
        c.execute(st)
    c.commit()
    d = viz_graph.get_node(_Stub(snap, c), node_id)
    assert d and "error" not in d, d
    return d


# source -> (statements, the payload field it must reach the page through). Two elements each, both
# markup, so a join that escapes only the first (or only the last) element is red.
_PLANTS = {
    "tainted_by": ([_marker("n000", PLANT, "retract"), _marker("n000", PLANT2, "retract")],
                   "tainted_by"),
    "stale_by": ([_marker("n000", PLANT, "supersede"), _marker("n000", PLANT2, "supersede")],
                 "stale_by"),
    "stale_replacement": ([_marker("n000", "n001", "supersede"), _marker("n000", "n002", "supersede"),
                           f"UPDATE nodes SET superseded_by = '{PLANT}' WHERE id = 'n001'",
                           f"UPDATE nodes SET superseded_by = '{PLANT2}' WHERE id = 'n002'"],
                          "stale_replacement"),
}


@needs_node
def test_r4_gb_a_clean_marker_shows_the_ids_in_the_badge(tmp_path):
    """The control for the cells below: the badge shows the ids it is given, so a cell that finds
    no markup is not looking at an empty badge."""
    d = {"id": "n000", "is_current": 1, "status": "active", "tainted_by": ["ob_1", "ob_2"],
         "stale_by": ["ob_3"], "stale_replacement": {"ob_3": "ob_9"}}
    out = " ".join(_run_badge(d))
    assert "Tainted by: ob_1, ob_2" in out
    assert "premise ob_3 superseded by ob_9" in out


@needs_node
@pytest.mark.parametrize("view", ["full", "own"])
@pytest.mark.parametrize("source", sorted(_PLANTS))
def test_r4_gb_a_marker_planted_in_the_file_reaches_the_badge_as_text_never_markup(
        view, source, tmp_path):
    statements, field = _PLANTS[source]
    with _open(tmp_path, view) as snap:
        d = _node_payload(snap, tmp_path, *statements)
    # the planted text really is in the payload field the badge reads (the cell is not vacuous)
    carried = d[field]
    carried = carried if isinstance(carried, list) else list(carried.values())
    assert PLANT in carried and PLANT2 in carried, d
    fragments = _run_badge(d)
    joined = "\n".join(fragments)
    assert ("Tainted by" if source == "tainted_by" else "Stale") in joined
    assert "<img" not in joined.lower(), (view, source, joined)
    assert "&lt;img" in joined, "the planted text is shown, escaped"


def test_r4_gb_the_own_views_cascade_marker_source_is_the_full_views(tmp_path):
    """Own view check: the own file's `cascade_markers` has the full view's five columns, and
    `get_graph` reads both through the one query (`SELECT node_id, root_node, root_op ... WHERE
    status = 'pending'`), so no second source feeds `tainted_by` / `stale_by`."""
    cols = {}
    for view in ("full", "own"):
        (tmp_path / view).mkdir()
        with _open(tmp_path / view, view) as s:
            cols[view] = [r[1] for r in s.conn.execute("PRAGMA table_info(cascade_markers)")]
    assert cols["own"] == cols["full"] == ["node_id", "root_node", "root_op", "status", "created_at"]
    src = Path(viz_graph.__file__).read_text(encoding="utf-8")
    assert src.count("FROM cascade_markers") == 1


# ---- round 5, group C: the relation-count row counts a relation named like an Object member ------

_RELATIONS = ["constructor", "toString", "__proto__", "contains"]


def _relation_block(js):
    """The real `// Edge relation counts` block of the stats panel, cut out of the served graph.js."""
    start = js.index("// Edge relation counts")
    return js[start:js.index("const ts = new Date()", start)]


def _run_relations(relations, js=None):
    """The fragments the relation-count block hands to `insertAdjacentHTML` for these edges."""
    js = GRAPH_JS.read_text(encoding="utf-8") if js is None else js
    code = "\n".join([
        "const calls = [];",
        "const sd = {insertAdjacentHTML(where, html) { calls.push(html); }};",
        "const data = {edges: JSON.parse(process.env.REL_EDGES).map(r => ({relation: r}))};",
        _function(js, "escHtml"),
        _relation_block(js),
        "console.log(JSON.stringify(calls));",
    ])
    out = subprocess.run([NODE, "-e", code], capture_output=True, text=True,
                         env={**os.environ, "REL_EDGES": json.dumps(relations)})
    assert out.returncode == 0, out.stderr[-1500:]
    return json.loads(out.stdout)


@needs_node
def test_r5_gc_a_relation_named_like_an_object_member_counts_as_a_number():
    import re
    for rel in _RELATIONS:
        (html,) = _run_relations([rel, rel])
        assert re.findall(r'<span class="v">([^<]*)</span>', html) == ["2"], (rel, html)
        assert f'<span class="k">{rel}</span>' in html


@needs_node
def test_r5_gc_counts_of_several_relations_stay_separate():
    import re
    (html,) = _run_relations(["constructor", "contains", "constructor", "toString"])
    assert re.findall(r'<span class="k">([^<]*)</span><span class="v">([^<]*)</span>', html) == [
        ("constructor", "2"), ("contains", "1"), ("toString", "1")]


def test_r5_gc_the_relation_counts_start_from_an_object_with_no_prototype():
    js = GRAPH_JS.read_text(encoding="utf-8")
    assert "const byRelation = Object.create(null);" in _relation_block(js)
