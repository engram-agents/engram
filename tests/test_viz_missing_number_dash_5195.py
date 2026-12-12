"""engram#5195: the health-v2 Detail view and the Curve Workbench print `--` for a value that is not a
finite number, never `0` or `NaN`.

Contract of `numOrDash(v)`, one copy in each of the two page scripts (they share no module):

* returns `v` itself when `typeof v === "number" && isFinite(v)` (so a declared zero stays `0`);
* returns the string `"--"` for everything else: null, undefined, NaN, Infinity, any string
  (numeric strings too), booleans, objects, arrays.

Three kinds of cell, in the manner of `test_viz_sink_escapes_5178.py`:

* the helper is run under node, extracted by name from the real script (the page scripts are IIFEs);
* each site is RENDERED: the smallest real expression is cut out of the shipped source line (not
  typed again here) and run under node with the operand set to null, to "abc" and to a real number.
  The page-level builders need a DOM and the 5178 test runs none, so the expression itself is run
  with `aspect` / `cd` / `aScore` in scope, not the builder;
* a count cell: no `Number(` stands on a line that prints one of these operands, and each operand
  is wrapped by `numOrDash(` the expected number of times.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent))

import viz_sink_walker as w  # noqa: E402

DETAIL = "static/health-detail.js"
BENCH = "static/health-workbench.js"
FILES = (DETAIL, BENCH)
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed; the source-level cells still run")


def _text(rel: str) -> str:
    return (w.VIZ / rel).read_text(encoding="utf-8")


def _func(src: str, name: str) -> str:
    start = src.index(f"function {name}(")
    brace = src.index("{", src.index(")", start))
    depth = 0
    for i in range(brace, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
    raise AssertionError(f"unbalanced braces for {name}")


def _run(code: str):
    out = subprocess.run([NODE, "-e", code], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


# ---- the helper ------------------------------------------------------------------------------------

_KEPT = ["0", "1.5", "-2"]
_DASHED = ["null", "undefined", "NaN", "Infinity", "-Infinity", "'5'", "'abc'", "''", "true", "false",
           "{}", "[]", "[3]"]


@needs_node
@pytest.mark.parametrize("rel", FILES)
def test_numOrDash_keeps_a_finite_number_and_zero_stays_zero(rel):
    # the helper must exist in the shipped script: _func raises when it is missing
    js = _func(_text(rel), "numOrDash")
    got = _run(js + "\nconsole.log(JSON.stringify([" + ", ".join(f"numOrDash({v})" for v in _KEPT) + "]));")
    assert got == [0, 1.5, -2], got


@needs_node
@pytest.mark.parametrize("rel", FILES)
@pytest.mark.parametrize("value", _DASHED)
def test_numOrDash_returns_a_dash_for_anything_that_is_not_a_finite_number(rel, value):
    js = _func(_text(rel), "numOrDash")
    got = _run(js + f"\nconsole.log(JSON.stringify(numOrDash({value})));")
    assert got == "--", (value, got)


# ---- the sites, rendered from the shipped expression -------------------------------------------------


def _line_with(src: str, marker: str) -> str:
    hits = [ln for ln in src.splitlines() if marker in ln]
    assert len(hits) == 1, f"{marker!r} is on {len(hits)} lines, expected 1"
    return hits[0]


def _expr_detail_pts() -> str:
    line = _line_with(_text(DETAIL), 'class: "detail-atile-pts"')
    m = re.search(r"html: (.*) \}\)\);\s*$", line)
    assert m, line
    return m.group(1)


def _expr_bench_pts() -> str:
    line = _line_with(_text(BENCH), '" pts",')
    m = re.search(r"html: (.*),\s*$", line)
    assert m, line
    return m.group(1)


def _expr_bench_domain(which: str) -> str:
    """The parenthesised `(cd ? "[" + ... + "]" : "the declared ...")` operand of the sub text."""
    line = _line_with(_text(BENCH), f"cd.{which}[0]")
    m = re.search(r"\+ (\(cd \? .*\))\s*$", line)
    assert m, line
    return m.group(1)


def _render(rel: str, expr: str, scope: str):
    src = _text(rel)
    helper = _func(src, "numOrDash") if "function numOrDash(" in src else ""
    return _run(helper + "\n" + scope + f"\nconsole.log(JSON.stringify({expr}));")


_BAD = ["null", "'abc'"]


@needs_node
@pytest.mark.parametrize("pts", _BAD)
def test_detail_pts_span_prints_a_dash_for_a_missing_declaration(pts):
    out = _render(DETAIL, _expr_detail_pts(), f"const aspect = {{points: {pts}}};")
    assert out == "-- pts declared", out


@needs_node
@pytest.mark.parametrize("pts,expect", [("3", "3.0 pts declared"), ("0", "0.0 pts declared"),
                                        ("2.25", "2.3 pts declared")])
def test_detail_pts_span_keeps_the_old_text_for_a_number(pts, expect):
    assert _render(DETAIL, _expr_detail_pts(), f"const aspect = {{points: {pts}}};") == expect


@needs_node
@pytest.mark.parametrize("pts", _BAD)
def test_workbench_pts_span_prints_a_dash_for_a_missing_declaration(pts):
    out = _render(BENCH, _expr_bench_pts(), f"const aspect = {{points: {pts}}}; const aScore = null;")
    assert out.endswith(" / -- pts"), out
    assert " / 0 pts" not in out, out


@needs_node
@pytest.mark.parametrize("pts,score,expect", [("3", "0.5", "&rarr; 1.5 / 3 pts"),
                                              ("0", "0.5", "&rarr; 0.0 / 0 pts"),
                                              ("4", "null", "&rarr; -- / 4 pts")])
def test_workbench_pts_span_keeps_the_old_text_for_a_number(pts, score, expect):
    out = _render(BENCH, _expr_bench_pts(), f"const aspect = {{points: {pts}}}; const aScore = {score};")
    assert out == expect, out


@needs_node
@pytest.mark.parametrize("score", ["0.5", "0"])
@pytest.mark.parametrize("pts", ["null", "'abc'", "undefined"])
def test_workbench_pts_span_arrow_value_is_a_dash_when_the_declaration_is_missing(pts, score):
    """`aScore * aspect.points` is 0 for null points and NaN for a string; neither is a score."""
    out = _render(BENCH, _expr_bench_pts(), f"const aspect = {{points: {pts}}}; const aScore = {score};")
    assert out == "&rarr; -- / -- pts", out


@needs_node
@pytest.mark.parametrize("pts,score,expect", [("25", "0.5", "&rarr; 12.5 / 25 pts"),
                                              ("0", "0.5", "&rarr; 0.0 / 0 pts")])
def test_workbench_pts_span_arrow_value_is_a_number_for_a_declared_number_even_zero(pts, score, expect):
    out = _render(BENCH, _expr_bench_pts(), f"const aspect = {{points: {pts}}}; const aScore = {score};")
    assert out == expect, out


@needs_node
@pytest.mark.parametrize("pts", ["null", "'abc'", "3"])
def test_workbench_pts_span_arrow_value_is_a_dash_when_the_score_is_null(pts):
    out = _render(BENCH, _expr_bench_pts(), f"const aspect = {{points: {pts}}}; const aScore = null;")
    assert out.startswith("&rarr; -- / "), out


def _stmt_bench_pip() -> str:
    """The real `var pip = ...;` statement of the workbench strip, cut out of the source."""
    src = _text(BENCH)
    start = src.index("var pip = ")
    return src[start:src.index('qs("#wb-pip")', start)]


def _pip(points: list[str], scored: list[bool] | None = None):
    scored = scored if scored is not None else [True] * len(points)
    aspects = "[" + ", ".join(f"{{points: {p}}}" for p in points) + "]"
    comp = "[" + ", ".join(f"{{score: {1 if s else 'null'}}}" for s in scored) + "]"
    scope = (f"const state = {{model: {{model_defs: {{aspects: {aspects}}}}}}}; "
             f"const composed = {{aspects: {comp}}};\n")
    src = _text(BENCH)
    helper = _func(src, "numOrDash") if "function numOrDash(" in src else ""
    return _run(helper + "\n" + scope + _stmt_bench_pip() + "\nconsole.log(JSON.stringify(pip));")


@needs_node
@pytest.mark.parametrize("bad", ["null", "'abc'", "undefined"])
@pytest.mark.parametrize("pos", [0, 1])
def test_workbench_pip_is_a_dash_when_any_scored_aspect_has_no_points(bad, pos):
    pts = ["25", "75"]
    pts[pos] = bad
    assert _pip(pts) == "--"


@needs_node
@pytest.mark.parametrize("pts,expect", [(["25", "75"], 100), ([], 0), (["25", "0", "75"], 100),
                                        (["0"], 0), (["1.5", "2.5"], 4)])
def test_workbench_pip_is_the_sum_when_every_scored_aspect_has_points(pts, expect):
    assert _pip(pts) == expect


@needs_node
def test_workbench_pip_ignores_an_aspect_that_is_not_scored():
    """The strip counts the scored aspects only, so a missing declaration on an unscored one is not in it."""
    assert _pip(["25", "null", "75"], [True, False, True]) == 100


# (which array, index, the text the sub text prints with every other operand a real number)
_DOMAIN_CELLS = [("input_domain", 0), ("input_domain", 1), ("output_range", 0), ("output_range", 1)]
_BASE = {"input_domain": [0, 1], "output_range": [0, 1]}


def _cd(which: str, idx: int, value: str) -> str:
    parts = {k: [str(x) for x in v] for k, v in _BASE.items()}
    parts[which][idx] = value
    return "const cd = {" + ", ".join(f"{k}: [{', '.join(v)}]" for k, v in parts.items()) + "};"


@needs_node
@pytest.mark.parametrize("which,idx", _DOMAIN_CELLS)
@pytest.mark.parametrize("bad", _BAD)
def test_workbench_sub_text_prints_a_dash_for_the_one_missing_bound(which, idx, bad):
    out = _render(BENCH, _expr_bench_domain(which), _cd(which, idx, bad))
    want = "[--, 1]" if idx == 0 else "[0, --]"
    assert out == want, out


@needs_node
@pytest.mark.parametrize("which,idx", _DOMAIN_CELLS)
@pytest.mark.parametrize("good,text", [("0", "0"), ("0.5", "0.5"), ("-3", "-3")])
def test_workbench_sub_text_keeps_the_old_text_for_a_number(which, idx, good, text):
    out = _render(BENCH, _expr_bench_domain(which), _cd(which, idx, good))
    base = [str(x) for x in _BASE[which]]
    base[idx] = text
    assert out == "[" + ", ".join(base) + "]", out


@needs_node
@pytest.mark.parametrize("which", ["input_domain", "output_range"])
def test_workbench_sub_text_keeps_its_fallback_sentence_without_a_curve(which):
    out = _render(BENCH, _expr_bench_domain(which), "const cd = null;")
    assert out == f"the declared {'input domain' if which == 'input_domain' else 'output range'}", out


# ---- the count cell ---------------------------------------------------------------------------------

# (file, operand, exactly how many times it is wrapped by numOrDash)
_WRAPPED = [
    (DETAIL, "aspect.points", 1),
    (BENCH, "aspect.points", 2),   # the arrow value guard and the printed points
    (BENCH, "cd.input_domain[0]", 1),
    (BENCH, "cd.input_domain[1]", 1),
    (BENCH, "cd.output_range[0]", 1),
    (BENCH, "cd.output_range[1]", 1),
    (BENCH, "a.points", 1),   # the pip sum of the strip
]


def test_no_number_operand_is_left_unwrapped_in_the_four_places():
    """Zero unwrapped `Number(` on a line that prints one of the operands, per file."""
    left = []
    for rel in FILES:
        ops = [o for r, o, _ in _WRAPPED if r == rel]
        for n, line in enumerate(_text(rel).splitlines(), 1):
            if any(o in line for o in ops) and "Number(" in line:
                left.append(f"{rel}:{n}: {line.strip()}")
    assert left == [], left


@pytest.mark.parametrize("rel,operand,count", _WRAPPED,
                         ids=[f"{r.split('/')[-1]}:{o}" for r, o, _ in _WRAPPED])
def test_each_operand_is_wrapped_by_numOrDash(rel, operand, count):
    got = len(re.findall(r"numOrDash\(\s*" + re.escape(operand) + r"\s*\)", _text(rel)))
    assert got == count, f"{rel}: numOrDash({operand}) appears {got} times, expected {count}"
