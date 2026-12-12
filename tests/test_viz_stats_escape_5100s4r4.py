"""engram#5100 slice 4, round 3, group 1 (R-blocker): no text from a published file reaches
`innerHTML` unescaped on the stats page.

The contract (reviewer-fairy round 2, contract-first): every numeric panel value the stats payload
carries is an int or a float (a bool, a NaN and an infinity excluded) or None, so a TEXT value in a
numeric column never reaches the payload as text; the unknown-state `reason` never holds the file's
text raw (capped at 80 characters, printable ASCII, no HTML metacharacter); a TEXT `fires` or
`fallback_count` makes the surface panel None ("not available") and raises nothing; and in
`stats.html` every interpolated string in an HTML template goes through `esc()` and every number
through a formatter that returns a number or a dash.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent.parent / "src" / "engram"))
sys.path.append(str(Path(__file__).resolve().parent))

from viz.data import stats as viz_stats_data  # noqa: E402
import viz_snapshot_fixtures as fx  # noqa: E402

PLANT = "<img src=x onerror=alert(1)>"
VIEWS = ("own", "narrow", "full")
HTML = Path(__file__).resolve().parent.parent / "src" / "engram" / "viz" / "templates" / "stats.html"


class _Stub:
    def __init__(self, conn, view, built_at):
        self.conn, self.view, self.built_at = conn, view, built_at


@pytest.fixture
def sr():
    from viz.data import snapshot_reader
    return snapshot_reader


def _open(sr, tmp_path, view):
    if view == "own":
        return fx.open_own_snapshot(tmp_path, index="events")
    root = fx.make_root(tmp_path)
    seat = fx.seed_seat(tmp_path, root, "zed", view=view, index="events")
    seat.conn.close()
    return sr.open_shared(root, "zed")


def _modified(snap, tmp_path, *statements):
    copy = Path(tmp_path) / f"copy-{abs(hash(statements))}.db"
    shutil.copy(snap.path, copy)
    c = sqlite3.connect(copy)
    for st in statements:
        c.execute(st)
    c.commit()
    return _Stub(c, snap.view, snap.built_at)


def _strings(obj):
    """Every string in a payload, keys included."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _strings(v)


def _numeric_ok(v):
    return v is None or (isinstance(v, (int, float)) and not isinstance(v, bool)
                         and math.isfinite(v))


# (table, column, view the table is in, how the payload carries that column's value)
_COLUMNS = [
    ("stats_total", "events", "narrow", lambda d: d["total_events"]),
    ("stats_surface", "latency_min_ms", "narrow", lambda d: d["surface"]["latency_min_ms"]),
    ("stats_surface", "latency_avg_ms", "narrow", lambda d: d["surface"]["latency_avg_ms"]),
    ("stats_surface", "latency_max_ms", "narrow", lambda d: d["surface"]["latency_max_ms"]),
    ("stats_hooks", "fires", "narrow", lambda d: d["hooks"][0]["fires_7d"]),
    ("stats_hooks", "avg_duration_ms", "narrow", lambda d: d["hooks"][0]["avg_duration_ms"]),
    ("stats_hooks", "error_count", "narrow", lambda d: d["hooks"][0]["error_count_7d"]),
    ("stats_tools", "n", "narrow", lambda d: d["tools"][0]["n"]),
    ("stats_cohort", "turn", "narrow", lambda d: d["cohort"][0]["turn"]),
    ("stats_cohort", "events", "narrow", lambda d: d["cohort"][0]["events"]),
    ("stats_cohort", "surface_fires", "narrow", lambda d: d["cohort"][0]["surface_fires"]),
    ("stats_cohort", "tool_calls", "narrow", lambda d: d["cohort"][0]["tool_calls"]),
    ("stats_cohort", "hook_fires", "narrow", lambda d: d["cohort"][0]["hook_fires"]),
    ("stats_error_counts", "count", "narrow", lambda d: d["error_counts"][0]["count"]),
    ("stats_window", "first_turn", "narrow", lambda d: d["windows"][0]["first_turn"]),
    ("stats_window", "last_turn", "narrow", lambda d: d["windows"][0]["last_turn"]),
    ("stats_errors", "hook_exit_code", "own", None),  # carried inside `detail`, see its own cell
]


@pytest.mark.parametrize("table,column,view,getter", _COLUMNS,
                         ids=[f"{t}.{c}" for t, c, _, _ in _COLUMNS])
def test_r3_g1_a_text_value_in_a_numeric_column_never_reaches_the_payload_as_text(
        sr, tmp_path, table, column, view, getter):
    with _open(sr, tmp_path, view) as snap:
        d = viz_stats_data.get_stats_data(
            _modified(snap, tmp_path, f"UPDATE {table} SET {column} = '{PLANT}'"))
    assert not [s for s in _strings(d) if "<" in s], d
    if getter is not None:
        assert getter(d) is None, d


def test_r3_g1_a_text_exit_code_is_not_text_in_the_error_rows_detail(sr, tmp_path):
    with _open(sr, tmp_path, "own") as snap:
        d = viz_stats_data.get_stats_data(
            _modified(snap, tmp_path, f"UPDATE stats_errors SET hook_exit_code = '{PLANT}'"))
    assert d["errors"], d
    assert not [s for s in _strings(d) if "<" in s], d


@pytest.mark.parametrize("bad", ["9e999", "-9e999"])
def test_r3_g1_an_infinite_number_is_none(sr, tmp_path, bad):
    with _open(sr, tmp_path, "narrow") as snap:
        d = viz_stats_data.get_stats_data(_modified(
            snap, tmp_path, f"UPDATE stats_total SET events = {bad}",
            f"UPDATE stats_surface SET latency_max_ms = {bad}",
            f"UPDATE stats_hooks SET avg_duration_ms = {bad}"))
    assert d["total_events"] is None
    assert d["surface"]["latency_max_ms"] is None
    assert all(h["avg_duration_ms"] is None for h in d["hooks"])


def test_r3_g1_every_number_in_a_clean_payload_is_a_plain_finite_number(sr, tmp_path):
    with _open(sr, tmp_path, "narrow") as snap:
        d = viz_stats_data.get_stats_data(snap)
    assert d["total_events"] == 11 and d["surface"]["fires_7d"] == 3  # the clean numbers survive


@pytest.mark.parametrize("view", VIEWS)
def test_r3_g1_an_unknown_state_reason_holds_none_of_the_files_text(sr, tmp_path, view):
    with _open(sr, tmp_path, view) as snap:
        for state in (PLANT, PLANT * 20, "x" * 500, "café‮\x07 odd"):
            stub = _modified(snap, tmp_path, "UPDATE stats_state SET state = ?".replace(
                "?", "'" + state.replace("'", "''") + "'"))
            d = viz_stats_data.get_stats_data(stub)
            assert d["empty"] is True
            r = d["reason"]
            assert len(r) <= 80, r
            assert all(32 <= ord(ch) < 127 for ch in r), repr(r)
            assert not any(ch in r for ch in "<>&\"'"), r


def test_r3_g1_a_non_text_state_is_unknown_not_a_crash(sr, tmp_path):
    with _open(sr, tmp_path, "narrow") as snap:
        d = viz_stats_data.get_stats_data(
            _modified(snap, tmp_path, "UPDATE stats_state SET state = 12345"))
    assert d["empty"] is True and len(d["reason"]) <= 80 and "<" not in d["reason"]


def test_r3_g1_a_sqlite_error_text_is_not_carried_raw_into_the_reason():
    class _Boom:
        def execute(self, *a, **k):
            raise sqlite3.OperationalError(f"malformed database schema ({PLANT})")

    snap = _Stub(_Boom(), "narrow", "2026-01-01T00:00:00Z")
    snap.schema_version = 3
    d = viz_stats_data.get_stats_data(snap)
    assert d["empty"] is True
    assert not any(ch in json.dumps(d) for ch in "<>"), d
    # a read that raises on an accepted file is the one named state (group 3), not SQLite's text
    assert d["reason"] == "unavailable: snapshot of version 3 cannot be read by this viz"


@pytest.mark.parametrize("view", VIEWS)
@pytest.mark.parametrize("sets", [
    f"fires = '{PLANT}'", f"fallback_count = '{PLANT}'",
    f"fires = '{PLANT}', fallback_count = '{PLANT}'", "fires = 'abc'"])
def test_r3_g1_a_text_fires_or_fallback_makes_that_panel_none_and_raises_nothing(
        sr, tmp_path, view, sets):
    with _open(sr, tmp_path, view) as snap:
        full = viz_stats_data.get_stats_data(snap)
        d = viz_stats_data.get_stats_data(_modified(snap, tmp_path,
                                                    f"UPDATE stats_surface SET {sets}"))
    assert d["surface"] is None
    for key in ("total_events", "hooks", "tools", "cohort", "windows"):
        assert d[key] == full[key] and d[key] is not None, key
    assert not [s for s in _strings(d) if "<" in s], d


def test_r3_g1_a_null_fallback_still_reads_as_zero_not_as_a_missing_panel(sr, tmp_path):
    with _open(sr, tmp_path, "narrow") as snap:
        d = viz_stats_data.get_stats_data(_modified(
            snap, tmp_path, "UPDATE stats_surface SET fires = 2, fallback_count = NULL"))
    assert d["surface"]["fallback_count_7d"] == 0 and d["surface"]["fires_7d"] == 2


# --- stats.html: the static check ----------------------------------------------------------------

_FORMATTERS = ("esc", "fmtN", "fmtMs", "fmtPct", "fmtFixed")
# Variables that only ever hold text built from literals, esc()/formatter results or each other;
# each is itself an assignment target the check walks.
_SAFE_VARS = {"html", "leftHtml", "rightHtml", "tableHtml", "cardHtml", "winText", "errCls",
              "fallbackCls", "NA", "p50", "heads"}


def _script(text):
    m = re.search(r"<script>(.*?)</script>", text, re.S)
    assert m, "stats.html has no inline script"
    return m.group(1)


def _statements(js):
    """(statement text with comments dropped, [string literals in it]) split at `;`, `{` and `}`;
    a string literal or a regex literal is kept whole so a `;` or `+` inside one never splits."""
    out, buf, lits, i, n = [], [], [], 0, len(js)
    depth = 0

    def flush():
        s = "".join(buf).strip()
        if s:
            out.append((s, list(lits)))
        buf.clear()
        lits.clear()

    while i < n:
        c = js[i]
        if js.startswith("//", i):
            i = js.find("\n", i)
            i = n if i < 0 else i
            continue
        if js.startswith("/*", i):
            i = js.find("*/", i) + 2
            continue
        if c == "/" and "".join(buf).rstrip()[-1:] in ("(", ",", "=", ":"):
            j = i + 1  # a regex literal (after `(`, `,`, `=` or `:`): skip it whole
            while j < n and js[j] != "/":
                j += 2 if js[j] == "\\" else 1
            buf.append(js[i:j + 1])
            i = j + 1
            continue
        if c in "'\"`":
            j = i + 1
            while j < n and js[j] != c:
                j += 2 if js[j] == "\\" else 1
            lits.append(js[i + 1:j])
            buf.append(js[i:j + 1])
            i = j + 1
            continue
        if c in "([":
            depth += 1
        elif c in ")]":
            depth -= 1
        if c in ";{}":  # a callback body inside `(...)` is its own statements
            flush()
            depth = 0
        else:
            buf.append(c)
        i += 1
    flush()
    return out


def _split_top(expr, sep):
    """Split at `sep` (one char) outside strings and brackets."""
    parts, depth, cur, i, n = [], 0, [], 0, len(expr)
    while i < n:
        c = expr[i]
        if c in "'\"`":
            j = i + 1
            while j < n and expr[j] != c:
                j += 2 if expr[j] == "\\" else 1
            cur.append(expr[i:j + 1])
            i = j + 1
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        if c == sep and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(c)
        i += 1
    parts.append("".join(cur).strip())
    return parts


def _is_call_of(op, names):
    m = re.match(r"(\w+)\(", op)
    if not m or m.group(1) not in names:
        return False
    depth = 0
    for k, ch in enumerate(op):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return k == len(op) - 1
    return False


def _is_literal(op):
    return len(op) >= 2 and op[0] in "'\"" and op[-1] == op[0] and len(_split_top(op, "+")) == 1 \
        and "'" not in op[1:-1].replace("\\'", "") if op[0] == "'" else \
        (len(op) >= 2 and op[0] == '"' and op[-1] == '"' and '"' not in op[1:-1].replace('\\"', ""))


def _unsafe_operands(expr):
    """Operands of a `+` chain that are neither a literal, an esc()/formatter call, a safe
    variable, nor a parenthesised group/ternary whose own operands are such."""
    bad = []
    for op in _split_top(expr, "+"):
        if not op or _is_literal(op) or _is_call_of(op, _FORMATTERS) or op in _SAFE_VARS:
            continue
        mj = re.match(r"[\w.]+\.map\((.*)\)\.join\('[^']*'\)\Z", op, re.S)
        if mj and "=>" in mj.group(1):  # list.map(x => <fragment>).join(sep): the arrow's body
            bad += _unsafe_operands(mj.group(1).split("=>", 1)[1].strip())
            continue
        if op.startswith("(") and _is_call_of("f" + op, ("f",)):
            inner = op[1:-1]
            qs = _split_top(inner, "?")
            if len(qs) == 2:
                branches = _split_top(qs[1], ":")
                for br in branches:
                    bad += _unsafe_operands(br)
            else:
                bad += _unsafe_operands(inner)
            continue
        bad.append(op)
    return bad


def _html_sink_violations(html_text):
    """Every operand, in every statement that builds an HTML fragment (a string literal holding
    `<`) or assigns innerHTML, that is not a literal, esc(...), a number formatter or a safe
    variable."""
    found = []
    for stmt, lits in _statements(_script(html_text)):
        if not (any("<" in s for s in lits) or "innerHTML" in stmt
                or "insertAdjacentHTML" in stmt):
            continue
        m = re.match(r"(?:const |let |var )?[\w.\[\]'\"()]+?\s*(\+=|=(?!=))\s*(.*)\Z", stmt, re.S)
        rhs = m.group(2) if m else stmt
        ins = re.search(r"insertAdjacentHTML\(\s*'[a-z]+'\s*,\s*(.*)\)\Z", stmt, re.S)
        if ins:
            rhs = ins.group(1)  # the fragment argument of insertAdjacentHTML
        if "=>" in rhs.split("'")[0] and rhs.lstrip().startswith("("):
            rhs = rhs.split("=>", 1)[1]
        for bad in _unsafe_operands(rhs.strip()):
            found.append((stmt[:60].replace("\n", " "), bad))
    return found


def test_r3_g1_stats_html_every_interpolation_in_an_html_template_is_escaped_or_a_number():
    text = HTML.read_text()
    assert _html_sink_violations(text) == []


def test_r3_g1_the_static_check_sees_the_html_sinks_at_all():
    """The check above can only pass vacuously if it never reached the templates."""
    text = HTML.read_text()
    seen = [stmt for stmt, lits in _statements(_script(text)) if any("<" in s for s in lits)]
    assert len(seen) >= 15, len(seen)


@pytest.mark.parametrize("old,new", [
    ("esc(h.hook_name)", "h.hook_name"),
    ("esc(t.tool_name)", "t.tool_name"),
    ("esc(e.detail)", "e.detail"),
    ("esc(data.error || data.reason)", "(data.error || data.reason)"),
    ("fmtN(h.fires_7d)", "h.fires_7d"),
    ("fmtN(c.turn)", "c.turn"),
    ("fmtN(s.fallback_count_7d)", "s.fallback_count_7d"),
    ("esc(ntype)", "ntype"),
])
def test_r3_g1_the_static_check_goes_red_when_one_esc_or_formatter_is_removed(old, new):
    text = HTML.read_text()
    assert old in text, old
    assert _html_sink_violations(text.replace(old, new, 1)), old


def test_r3_g1_the_formatters_return_a_number_or_a_dash_never_a_string_passed_through():
    """Each formatter's body tests `_isNum` first, and `_isNum` is a typeof-number test."""
    js = _script(HTML.read_text())
    gate = re.search(r"function _isNum\(v\)\s*\{([^\n]*)\}", js)
    assert gate and "typeof v === 'number'" in gate.group(1) and "isFinite" in gate.group(1)
    for name in ("fmtN", "fmtMs", "fmtPct", "fmtFixed"):
        m = re.search(r"function " + name + r"\([^)]*\)\s*\{([^\n]*)\}", js)
        assert m and m.group(1).strip().startswith("return _isNum(v) ?"), name
        assert m.group(1).rstrip().endswith("'—';"), name  # the other branch is the dash
