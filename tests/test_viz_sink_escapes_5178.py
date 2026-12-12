"""engram#5178: the health-v2 Detail view and the Curve Workbench put no raw text into markup.

Three kinds of cell:

* `fmtNum` and `checkpointLabelHTML` are run under node, extracted by name from the real scripts
  (the page scripts are IIFEs, so the functions are not importable);
* every group-C / group-D / group-E sink is checked at source level: the operand sits inside
  `escAttr(` (or `Number(`) in the sink expression the walker itself finds, not at a fixed line;
* the walker cells live in `test_viz_html_sinks_5100s4r5.py`.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent))

import viz_sink_walker as w  # noqa: E402

STATIC = w.VIZ / "static"
DETAIL = "static/health-detail.js"
BENCH = "static/health-workbench.js"
FILES = (DETAIL, BENCH)
CURVE = STATIC / "health-workbench-curve.js"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed; the source-level cells still run")

_CFG = w.Cfg(indirect_keys=("html",))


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


def _run_node(rel: str, body: str):
    """Run `body` in node with `escAttr`, `fmtNum`, `checkpointLabelHTML` of `rel` in scope and
    `formatCheckpointLabel` from the curve module; `body` prints one JSON value."""
    src = _text(rel)
    code = (
        f"const {{formatCheckpointLabel}} = require({json.dumps(str(CURVE))});\n"
        + "\n".join(_func(src, n) for n in ("escAttr", "fmtNum", "checkpointLabelHTML"))
        + "\n" + body
    )
    out = subprocess.run([NODE, "-e", code], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


# ---- fmtNum -------------------------------------------------------------------------------------


@needs_node
@pytest.mark.parametrize("rel", FILES)
def test_fmtNum_escapes_a_non_number_and_leaves_numbers_and_dashes(rel):
    got = _run_node(rel, "console.log(JSON.stringify([fmtNum('<img src=x onerror=1>'), "
                         "fmtNum('a\"b'), fmtNum(1234.5), fmtNum(null), fmtNum(undefined)]));")
    assert "<" not in got[0] and ">" not in got[0] and "&lt;img" in got[0], got[0]
    assert '"' not in got[1], got[1]
    assert got[2] == "1,234.5"
    assert got[3] == "--" and got[4] == "--"


# ---- checkpointLabelHTML --------------------------------------------------------------------------

_AGE_CLASS = {DETAIL: "detail-chkpt-age", BENCH: "chkpt-age"}


def _iso_ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S+00:00")


@needs_node
@pytest.mark.parametrize("rel", FILES)
@pytest.mark.parametrize("days,suffix", [(10, "(10 d ago)"), (3, "(72 h ago)")])
def test_checkpointLabelHTML_escapes_the_mode_and_turn_and_keeps_the_age_span(rel, days, suffix):
    prov = {"written_at": _iso_ago(days), "checkpoint_mode": "<b>x</b>", "turn": '"><script>'}
    out = _run_node(rel, f"console.log(JSON.stringify(checkpointLabelHTML({json.dumps(prov)})));")
    assert "<b>" not in out and "<script>" not in out, out
    assert "&lt;b&gt;" in out, out
    cls = _AGE_CLASS[rel]
    assert out.count(f'<span class="{cls}">') == 1, out
    assert f'<span class="{cls}"> {suffix}</span>' in out, out
    assert out.count("<span") == 1 and out.count("</span>") == 1, out


@needs_node
@pytest.mark.parametrize("rel", FILES)
def test_checkpointLabelHTML_escapes_a_label_without_the_age_suffix(rel):
    prov = {"written_at": _iso_ago(0), "checkpoint_mode": "<b>x</b>", "turn": 5}
    out = _run_node(rel, f"console.log(JSON.stringify(checkpointLabelHTML({json.dumps(prov)})));")
    assert "<b>" not in out and "&lt;b&gt;" in out and "<span" not in out, out


@needs_node
@pytest.mark.parametrize("rel", FILES)
def test_checkpointLabelHTML_with_no_written_at_is_no_snapshot(rel):
    got = _run_node(rel, "console.log(JSON.stringify([checkpointLabelHTML({}), "
                         "checkpointLabelHTML({checkpoint_mode: 'x'}), checkpointLabelHTML(null)]));")
    assert got == ["no snapshot"] * 3


# ---- the operand sits inside its escape, at the sink the walker finds ------------------------------


def _mask(expr: str) -> str:
    """`expr` with the inside of every string literal blanked (same length), so a word in a literal
    is not taken for an operand."""
    out, i = list(expr), 0
    while i < len(expr):
        if expr[i] in "'\"":
            j = w._skip_literal(expr, i)
            for k in range(i + 1, j - 1):
                out[k] = " "
            i = j
        else:
            i += 1
    return "".join(out)


def _nearest_call(masked: str, at: int) -> str:
    """The name of the nearest enclosing call of the text at `at` (plain grouping parens skipped)."""
    depth = 0
    for k in range(at - 1, -1, -1):
        c = masked[k]
        if c in ")]}":
            depth += 1
        elif c in "([{":
            if depth:
                depth -= 1
                continue
            if c == "(":
                m = re.search(r"([A-Za-z_$][\w$]*)\s*$", masked[:k])
                if m:
                    return m.group(1)
            if c == "{":
                return ""
    return ""


def _occurrences(rel: str, operand: str):
    """[(line, nearest enclosing call name)] of every whole-word `operand` that is printed from a
    sink expression."""
    js = w.script_text(w.VIZ / rel)
    rx = re.compile(r"(?<![\w.$])" + re.escape(operand) + r"(?![\w$])")
    out = []
    for line, _kind, expr in w.sinks(js, _CFG):
        masked = _mask(expr)
        for m in rx.finditer(masked):
            # a comparison, an operand of arithmetic or an index yields no text of its own: it is
            # not printed as itself
            before, after = masked[:m.start()], masked[m.end():]
            if (re.match(r"\s*[!=]==", after) or re.match(r"\s*[*/]", after)
                    or re.search(r"[*/]\s*$|[!=]==\s*$", before)
                    or (before.endswith("[") and after.startswith("]"))):
                continue
            out.append((line, _nearest_call(masked, m.start())))
    return out


# (file, operand, wrapper, how many sinks hold it): group C, D (escAttr) and E (numOrDash, #5195:
# a finite number or `--`, tests/test_viz_missing_number_dash_5195.py runs it under node)
_ESCAPED = [
    (DETAIL, "aspect.reference_metric", "escAttr", 1),
    (BENCH, "snap.reason", "escAttr", 1),
    (BENCH, "aspect.name", "escAttr", 1),
    (BENCH, "stagedRef", "escAttr", 1),
    (BENCH, "signal", "escAttr", 1),
    (BENCH, "metric.aspect", "escAttr", 1),
    (BENCH, "row.definition.formula", "escAttr", 1),
    (BENCH, "num.label", "escAttr", 1),
    (BENCH, "den.label", "escAttr", 1),
    (BENCH, "series.error", "escAttr", 1),
    (BENCH, "series.version", "escAttr", 1),
    (BENCH, "state.agent", "escAttr", 3),
    (BENCH, "state.editWarnings[signal]", "escAttr", 1),
    (BENCH, "aspect.points", "numOrDash", 1),
    (BENCH, "cd.input_domain[0]", "numOrDash", 1),
    (BENCH, "cd.input_domain[1]", "numOrDash", 1),
    (BENCH, "cd.output_range[0]", "numOrDash", 1),
    (BENCH, "cd.output_range[1]", "numOrDash", 1),
]
_CELLS = [(rel, op, wrap, n, i) for rel, op, wrap, n in _ESCAPED for i in range(n)]


@pytest.mark.parametrize("rel,operand,wrapper,total,nth", _CELLS,
                         ids=[f"{r.split('/')[-1]}:{o}#{i}" for r, o, _, _, i in _CELLS])
def test_the_operand_sits_inside_its_escape_at_the_sink(rel, operand, wrapper, total, nth):
    found = _occurrences(rel, operand)
    assert len(found) == total, f"{rel}: {operand!r} is in {len(found)} sinks, expected {total}: {found}"
    line, call = found[nth]
    assert call == wrapper, f"{rel}:{line}: {operand!r} is not inside {wrapper}( at its sink"
