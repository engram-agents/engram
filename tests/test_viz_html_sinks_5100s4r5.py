"""engram#5100 slice 4, round 4, group A (2): one static check over EVERY viz page script that turns
text into markup.

Round 3 pinned `stats.html` alone, and its walker only looked at statements that held a `<`, so
`const p50 = stats.p50;` (a trusted variable assigned raw text) walked past it. The walker is now
`tests/viz_sink_walker.py`, and this file runs it over every template and static script that
assigns `innerHTML` / `outerHTML` or calls `insertAdjacentHTML` / `document.write`, listed by glob.

The contract for a walked file: every operand that flows into a sink is a literal, an `esc()`-style
call, a number formatter that returns a number or a dash, or a variable the file's config names in
`safe_vars` AND whose every assignment passes the same check (whether or not it holds a `<`).

A file that is not walked is named below with its reason, and a file that is walked with open
findings is held to a count that can only go down.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent))

import viz_sink_walker as w  # noqa: E402

C = frozenset

_FMT = C({"esc", "fmtN", "fmtMs", "fmtPct", "fmtFixed"})

# file -> Cfg. Every `safe_vars` / `literal_fns` / `numeric_fns` entry is a promise the walker
# checks or the comment beside it names.
WALKED = {
    "templates/stats.html": w.Cfg(
        safe_calls=_FMT,
        safe_vars=C({"html", "leftHtml", "rightHtml", "tableHtml", "cardHtml", "winText", "win",
                     "errCls", "fallbackCls", "NA", "p50", "heads"}),
        html_fns=C({"naCard"}),
        min_sinks=4),
    "templates/health.html": w.Cfg(
        safe_calls=C({"esc", "fmtNum"}),
        safe_vars=C({"html", "cardHtml", "scoreValueHtml", "scoreFootHtml", "coverageHtml",
                     "unscoredNote", "reasonText", "histHtml", "qtHtml", "rtHtml", "driftHtml",
                     "pts", "p50", "p25", "p75", "mean", "cls", "sign"}),
        html_fns=C({"metric"}),  # its own `return` is walked
        # these return only fixed literals (a colour, a class name)
        literal_fns={"scoreColor": "returns one of three colour literals",
                     "confBarColor": "returns a colour literal from a fixed map, or a literal",
                     "tagClass": "returns one of five class-name literals",
                     "calDeltaClass": "returns one of three class-name literals"},
        # arithmetic over the loop index and the plotted values: a number
        numeric_fns=C({"xScale", "yScale"}),
        min_sinks=5),
}

WALKED.update({
    "static/nav.js": w.Cfg(),                  # `sel.innerHTML = ''` only; options use textContent
    "static/graph-agent-select.js": w.Cfg(),   # the same
    "templates/config.html": w.Cfg(
        safe_calls=C({"esc"}),
        safe_vars=C({"html", "advBody", "bodyClass", "gateAttr", "rowsHtml", "checked", "alertPulse",
                     "val", "ph", "step", "onChange", "disabledAttr", "reason", "node", "domain",
                     "opts", "minOpts", "hourOpts", "tipHtml", "statusHtml", "gateRowClass",
                     "dependsAttr", "critWarnHtml", "badgeHtml", "badges", "legPath"}),
        html_fns=C({"renderSection", "renderRow", "renderControl"}),
        accepted=(("adv-body", "document.getElementById('adv-body')",
                   "a DOM element in toggleAdvanced: a different variable with the name `advBody`, "
                   "never put into a template"),
                  ('<option value="${hh}"', "hh", "String() of the hour counter of a 0..23 loop"),
                  ('<option value="${mm}"', "mm", "String() of the minute counter of a 0..59 loop")),
        min_sinks=2),
})

_GRAPH_CFG = w.Cfg(
    safe_calls=C({"escHtml"}),
    safe_vars=C({"lines", "tierColor", "tierLabel", "conf", "taintedHtml", "staleHtml", "replStr"}),
    accepted=(
        ('detail-label">${label}', "label",
         "`field(label, ...)`: every call passes a string literal (pinned below)"),
        ('<span class="v">${cnt}</span>', "cnt", "a count this page computed itself: a number"),
        ('<span class="k">${label}</span>', "label",
         "a label from NODE_STYLE, which /api/schema serves from the server's own schema, "
         "not from a published file"),
        ('type-dot', "color", "a colour from NODE_STYLE (the server's own schema)"),
        ('type-dot', "label", "a label from NODE_STYLE (the server's own schema)"),
        ('relation-tag', "color", "a colour from EDGE_STYLE (the server's own schema)"),
        ('relation-tag', "otherColor", "nodeColor(): a colour from NODE_STYLE, or a literal"),
        ('edge-legend-row', "color", "a colour from EDGE_STYLE (the server's own schema)"),
        ('<span>${rel}</span>', "rel", "a relation name from EDGE_STYLE (the server's own "
                                       "schema), not an edge of the file"),
        ('Tier 2 (search)', "tierCounts[2]", "a count this page computed itself: a number"),
        ('Tier 2 (search)', "tierCounts[3]", "a count this page computed itself: a number"),
    ),
    min_sinks=30)

WALKED["static/graph.js"] = _GRAPH_CFG

# Walked files whose findings are not all closed: (config, the most findings it may have, why).
# The number may only go down; a new unescaped sink in any of them turns the cell red.
_OPEN_CFG = w.Cfg(safe_calls=C({"esc", "escAttr", "fmtPct", "fmtScore"}), indirect_keys=("html",))
OPEN = {
    "static/health-detail.js": (_OPEN_CFG, 11,
                                "the health-v2 Detail view: it was not changed by this slice, and it "
                                "builds its fragments through an `el(tag, {html: ...})` helper whose "
                                "call sites the walker follows; the 11 open sites are numbers "
                                "and names the page's own model supplies, not yet audited"),
    "static/health-workbench.js": (_OPEN_CFG, 30,
                                   "the Curve Workbench: not changed by this slice, same helper; "
                                   "its `html:` values carry seat names, aspect names and model "
                                   "text the server defines; the 30 open sites are not yet audited"),
}

# Not walked at all, with the reason.
EXCEPTIONS = {
    "static/d3.v7.9.2.min.js": "vendored third-party library (d3 v7.9.2, see d3.LICENSE.txt), "
                               "minified; not this project's code",
}


def test_every_file_that_builds_html_is_walked_or_named():
    found = set(w.files_with_sinks())
    covered = set(WALKED) | set(OPEN) | set(EXCEPTIONS)
    assert found <= covered, f"a page script builds HTML and is neither walked nor named: " \
                             f"{sorted(found - covered)}"
    assert not (covered - found), f"listed but it has no HTML sink any more: {sorted(covered - found)}"


@pytest.mark.parametrize("rel", sorted(WALKED))
def test_r4_ga2_no_text_reaches_a_sink_unescaped(rel):
    cfg = WALKED[rel]
    assert w.violations(w.VIZ / rel, cfg) == []


@pytest.mark.parametrize("rel", sorted(OPEN))
def test_r4_ga2_an_open_file_has_no_more_findings_than_it_is_held_to(rel):
    cfg, ceiling, _why = OPEN[rel]
    found = w.violations(w.VIZ / rel, cfg)
    # equal, not "at most": a closed finding lowers the number here in the same commit, so the
    # ceiling is always the true count and never slack a new unescaped sink could hide in
    assert len(found) == ceiling, f"{rel}: {len(found)} unescaped sinks, held to {ceiling}: {found}"
    assert w.sink_count(w.VIZ / rel, cfg) >= 5


def test_r4_ga2_every_field_call_in_graph_js_passes_a_literal_label():
    """The `label` accepted for `field(label, ...)` above holds only while every call passes one."""
    js = w.script_text(w.VIZ / "static/graph.js")
    calls = [m.start() for m in re.finditer(r"(?<![\w.])field\(", js)]
    assert len(calls) >= 10
    for at in calls:
        if js[max(0, at - 9):at] == "function ":
            continue
        arg = js[at + 6:at + 40].lstrip()
        # a string literal, or the one template over the forEach index: `Goal ${i + 1}`
        assert arg[0] in "'\"" or arg.startswith("`Goal ${i + 1}`,"), js[at:at + 40]


@pytest.mark.parametrize("rel", sorted(WALKED))
def test_r4_ga2_the_walker_reaches_the_sinks_at_all(rel):
    """The check above passes vacuously if the walker finds no sink."""
    assert w.sink_count(w.VIZ / rel, WALKED[rel]) >= WALKED[rel].min_sinks


@pytest.mark.parametrize("rel", sorted(WALKED))
def test_r4_ga2_every_safe_variable_is_assigned_somewhere_and_walked(rel):
    """A name in `safe_vars` that is never assigned is a stale promise."""
    cfg = WALKED[rel]
    js = w.script_text(w.VIZ / rel)
    kinds = {kind for _, kind, _ in w.sinks(js, cfg)}
    for name in cfg.safe_vars:
        assert f"var {name}" in kinds or f"push {name}" in kinds, f"{rel}: {name} is never assigned"
    for name in cfg.html_fns:
        assert f"return of {name}" in kinds, f"{rel}: function {name} has no return the walker saw"


# mutants: one change, and the walker must go red on it (file, old text, new text)
_MUTANTS = [
    # a trusted variable assigned raw file text (round 3's hole), in each file that has one
    ("templates/stats.html", "const p50 = fmtFixed(stats.p50, 2);", "const p50 = stats.p50;"),
    ("templates/health.html",
     "const p50 = stats.p50 !== null ? stats.p50.toFixed(2) : '—';", "const p50 = stats.p50;"),
    # an esc() removed, one per sink kind
    ("templates/stats.html", "esc(h.hook_name)", "h.hook_name"),
    ("templates/stats.html", "esc(t.tool_name)", "t.tool_name"),
    ("templates/stats.html", "esc(e.detail)", "e.detail"),
    ("templates/stats.html", "esc(data.error || data.reason)", "(data.error || data.reason)"),
    ("templates/stats.html", "fmtN(h.fires_7d)", "h.fires_7d"),
    ("templates/stats.html", "fmtN(c.turn)", "c.turn"),
    ("templates/stats.html", "fmtN(s.fallback_count_7d)", "s.fallback_count_7d"),
    ("templates/stats.html", "esc(ntype)", "ntype"),
    ("templates/health.html", "esc(data.error)", "data.error"),
    ("templates/health.html", "${esc(label)}", "${label}"),
    ("templates/health.html", "${esc(value)}", "${value}"),
    ("templates/health.html", "Turn ${fmtNum(d.current_turn)}", "Turn ${d.current_turn}"),
    ("templates/health.html", "${esc(day)}", "${day}"),
    ("templates/health.html", "<title>Turn ${fmtNum(t.turn)}: ${fmtNum(t.health_score)}</title>",
     "<title>Turn ${t.turn}: ${t.health_score}</title>"),
    ("templates/health.html", "esc(v2.as_of)", "v2.as_of"),
    ("templates/health.html", "<td>${esc(qt)}</td>", "<td>${qt}</td>"),
    # graph.js: the badge's three ids, the memory fields and the stats panel's relation name
    ("static/graph.js", "(d.tainted_by || []).map(escHtml).join(', ')",
     "(d.tainted_by || []).join(', ')"),
    ("static/graph.js", "const staleHtml = by.map(escHtml).join(', ');",
     "const staleHtml = by.join(', ');"),
    ("static/graph.js", "escHtml(repl[r] || '?')", "(repl[r] || '?')"),
    ("static/graph.js", "escHtml(d.memory_status)", "d.memory_status"),
    ("static/graph.js", "escHtml(d.recall_turn)", "d.recall_turn"),
    ("static/graph.js", "escHtml(d.recall_count)", "d.recall_count"),
    ("static/graph.js", "escHtml(rel)", "rel"),
]


@pytest.mark.parametrize("rel,old,new", _MUTANTS,
                         ids=[f"{r.split('/')[-1]}:{o[:34]}" for r, o, _ in _MUTANTS])
def test_r4_ga2_the_walker_goes_red_when_one_guard_is_removed(rel, old, new):
    text = (w.VIZ / rel).read_text(encoding="utf-8")
    assert text.count(old) >= 1, f"{rel} no longer holds {old!r}"
    js = w.script_of(text.replace(old, new, 1), rel.endswith(".js"))
    assert w.violations_of_text(js, WALKED[rel]), f"{rel}: removing {old!r} was not noticed"


def test_r4_ga2_a_neighbour_in_a_safe_variable_is_not_hidden_by_a_literal_in_the_same_line():
    """Neighbour of the `p50` mutant: the raw text arrives in a ternary's `else` branch, or after
    a literal, not as the whole right-hand side."""
    cfg = WALKED["templates/health.html"]
    for rhs in ("stats.p50", "'x' + stats.p50", "stats.n ? stats.p50.toFixed(2) : stats.p50",
                "stats.p50 || '—'"):
        js = f"const p50 = {rhs};\ncards.innerHTML = p50;\n"
        assert w.violations_of_text(js, cfg), rhs
    for rhs in ("'—'", "stats.p50.toFixed(2)", "stats.n ? stats.p50.toFixed(2) : '—'"):
        js = f"const p50 = {rhs};\ncards.innerHTML = p50;\n"
        assert w.violations_of_text(js, cfg) == [], rhs


def test_r4_ga2_a_template_literal_interpolation_is_walked_not_taken_as_one_literal():
    cfg = WALKED["templates/health.html"]
    assert w.violations_of_text("el.innerHTML = `<b>${x}</b>`;", cfg)
    assert w.violations_of_text("el.innerHTML = `<b>${esc(x)}</b>`;", cfg) == []
    assert w.violations_of_text("el.innerHTML = `<b>${a.map(q => `<i>${q}</i>`).join('')}</b>`;",
                                cfg), "a nested template's interpolation must be walked"
    assert w.violations_of_text("el.innerHTML = `<b>${a.map(q => `<i>${esc(q)}</i>`).join('')}</b>`;",
                                cfg) == []


# ---- round 5, group A: a safe_vars name bound any way other than `=` / `+=` / `.push(` ----------
#
# `sinks()` walks a `safe_vars` name at `name =`, `name +=` and `name.push(`. A name that is bound as a
# parameter, a loop binding, a destructuring or a catch binding is never walked, so the same name
# could carry file text into a sink while the walker stays green. `rebinds()` finds those bindings
# and `violations_of_text` reports each one as `bound <name>`.

_REBIND_CFG = w.Cfg(safe_calls=C({"esc"}), safe_vars=C({"cls"}), html_fns=C({"metric"}))

_REBIND_SHAPES = [
    ("function parameter", "function f(a, cls) { return 1; }", "function f(a, other) { return 1; }"),
    ("function parameter", "const g = function (cls) { return 1; };",
     "const g = function (other) { return 1; };"),
    ("arrow parameter", "const g = cls => 1;", "const g = other => 1;"),
    ("arrow parameter", "const g = (a, cls) => 1;", "const g = (a, other) => 1;"),
    ("for binding", "for (const cls of rows) { use(1); }", "for (const other of rows) { use(1); }"),
    ("for binding", "for (const [k, cls] of rows) { use(1); }",
     "for (const [k, other] of rows) { use(1); }"),
    ("destructuring binding", "const { a, cls } = row;", "const { a, other } = row;"),
    ("destructuring binding", "const { a: cls } = row;", "const { cls: other } = row;"),
    ("destructuring binding", "let [a, cls] = row;", "let [a, other] = row;"),
    ("catch binding", "try { f(); } catch (cls) { g(); }", "try { f(); } catch (other) { g(); }"),
]
_SHAPE_IDS = [f"{s}:{t[:24]}" for s, t, _ in _REBIND_SHAPES]


@pytest.mark.parametrize("shape,text,control", _REBIND_SHAPES, ids=_SHAPE_IDS)
def test_r5_ga1_a_safe_var_bound_in_any_other_way_is_one_violation(shape, text, control):
    assert [(n, s) for _, n, s in w.rebinds(text, _REBIND_CFG)] == [("cls", shape)]
    got = w.violations_of_text(text, _REBIND_CFG)
    assert [(k, why.split(" is a safe_vars")[0]) for _, k, why in got] == [("bound cls", "cls")]
    assert "rename one" in got[0][2] and shape in got[0][2]
    # control, same table: the binding renamed gives nothing
    assert w.rebinds(control, _REBIND_CFG) == []
    assert w.violations_of_text(control, _REBIND_CFG) == []


@pytest.mark.parametrize("text", [
    "const cls = esc(x);\nel.innerHTML = cls;",
    "let cls = 'a'; cls += 'b';",
    "// function f(cls) {}\nconst k = 1;",
    "const s = 1; cls.push(esc(x));",
    "for (const x of cls) { y(x); }",
    "const { a } = cls;",
])
def test_r5_ga1_an_assignment_a_use_or_a_comment_is_not_a_rebind(text):
    assert w.rebinds(text, _REBIND_CFG) == []


def test_r5_ga1_adding_a_rebind_does_not_change_the_sink_count():
    base = "const cls = esc(x);\nel.innerHTML = `<i>${cls}</i>`;\n"
    with_rebind = base + "function f(a, cls) { return a; }\n"
    assert len(w.sinks(with_rebind, _REBIND_CFG)) == len(w.sinks(base, _REBIND_CFG)) == 2
    assert w.violations_of_text(base, _REBIND_CFG) == []
    assert [k for _, k, _ in w.violations_of_text(with_rebind, _REBIND_CFG)] == ["bound cls"]


_HEALTH = "templates/health.html"


def _health_js(text_edit=lambda t: t):
    return w.script_of(text_edit((w.VIZ / _HEALTH).read_text(encoding="utf-8")), False)


def _edited(*pairs):
    def edit(t):
        for old, new in pairs:
            assert t.count(old) >= 1, f"health.html no longer holds {old!r}"
            t = t.replace(old, new, 1)
        return t
    return edit


def test_r5_ga1_the_real_health_page_has_no_safe_var_bound_twice():
    js = _health_js()
    assert w.rebinds(js, WALKED[_HEALTH]) == []
    assert w.violations_of_text(js, WALKED[_HEALTH]) == []


def test_r5_ga1_the_pre_fix_shape_of_metric_is_caught_by_the_walker():
    """`metric`'s third parameter named `cls` while `cls` is a safe var: this discriminates the
    WALKER change, whatever the page now says."""
    cfg = WALKED[_HEALTH]
    assert w.violations_of_text(_health_js(), cfg) == []
    js = _health_js(_edited(
        ("function metric(label, value, tone) {", "function metric(label, value, cls) {"),
        ("${esc(tone||'')}", "${esc(cls||'')}")))
    assert [k for _, k, _ in w.violations_of_text(js, cfg)] == ["bound cls"]


def test_r5_ga1_the_escape_taken_off_the_metric_tone_is_noticed():
    cfg = WALKED[_HEALTH]
    assert w.violations_of_text(_health_js(), cfg) == []
    js = _health_js(_edited(("${esc(tone||'')}", "${tone||''}")))
    got = w.violations_of_text(js, cfg)
    assert got and any("tone" in operand for _, _, operand in got), got


def test_r5_ga1_both_of_the_reviewers_edits_together_are_noticed():
    """The escape off the third parameter, and a file text (an edge relation) passed as it."""
    cfg = WALKED[_HEALTH]
    assert w.violations_of_text(_health_js(), cfg) == []
    js = _health_js(_edited(("${esc(tone||'')}", "${tone||''}"),
                            ("metric(r, c)).join('')", "metric(r, c, r)).join('')")))
    got = w.violations_of_text(js, cfg)
    assert got and any("tone" in operand for _, _, operand in got), got


def test_r5_ga1_no_walked_file_binds_a_safe_var_another_way():
    for rel, cfg in sorted(WALKED.items()):
        assert w.rebinds(w.script_text(w.VIZ / rel), cfg) == [], rel
