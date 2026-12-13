"""engram#5100 slice 4, round 4, group A (1): no text from a published file reaches `innerHTML`
unescaped on the health page.

Contract: every string or number that comes out of a snapshot file and is interpolated into an
`innerHTML` or svg `innerHTML` template in `health.html` goes through `esc()` (a string) or a
number formatter that returns a number or a dash. The known sources: `nodes.type` (the
`node_counts` keys), `edges.relation` (the `edge_counts` keys), `edit_counts.day` / `.action` /
`.count`, `health_trend.turn` / `.health_score` (the `current_turn`, the trend svg's `<title>`),
the error text, the live tile's `as_of`, and the calibration payload's keys and counts. On the
server side the health data loader coerces its numbers to an int, a float or None (like
`stats.py` `_num`) and cleans its labels, so a file's text never reaches the payload as markup.

Two layers, so a cell can tell which one failed:

  * the CLIENT cells hand the page a hostile payload directly (the server layer bypassed) and read
    what the page's real script wrote under node: removing one `esc()` is red here;
  * the PIPELINE cells plant the markup in a real narrow and a real full snapshot file, read it with
    the real loader and run the page on the result: a payload string with a `<`, or a number that
    stays text, is red here.
"""

from __future__ import annotations

import copy
import json
import math
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent.parent / "src" / "engram"))
sys.path.append(str(Path(__file__).resolve().parent))

from viz.data import health as viz_health  # noqa: E402
import viz_health_page_node as page  # noqa: E402
import viz_snapshot_fixtures as fx  # noqa: E402

# The clock the planted stores are built at. Frozen, so no cell below depends on the day it runs:
# the fixture writes its edit row at NOW - 1 day and its trend row at NOW - 3h (engram#5198).
NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)

PLANT = "<img src=x onerror=alert(1)>"
needs_node = pytest.mark.skipif(page.NODE is None, reason="node not installed")

CLEAN = {"backup_capability": {"available": True}, "current_turn": 12,
         "node_counts": {"observation_factual": {"total": 4, "current": 3}},
         "total_nodes": 4, "total_current": 3,
         "edge_counts": {"cites": 2}, "total_edges": 2,
         "confidence_distribution": {"0.8-1.0": 3}, "tainted": 0, "stale": 0, "retracted": 0,
         "orphans": 0, "embedding_pct": 50.0, "feeling_reports": 0, "questions_total": 0,
         "questions_resolved": 0, "conjectures_total": 0, "conjectures_resolved": 0,
         "edit_by_day": {"2026-12-11": {"created": 2}},
         "health_trend": [{"turn": 11, "timestamp": "2026-12-11T10:00", "health_score": 80.0,
                           "total_nodes": 3},
                          {"turn": 12, "timestamp": "2026-12-12T10:00", "health_score": 88.0,
                           "total_nodes": 3}],
         "health_score": 88.0}
CLEAN_V2 = {"available": True, "has_snapshot": False, "health_score": 88.0, "turn": 12,
            "as_of": "2026-12-12T10:00:00Z", "live": False}
CLEAN_CAL = {"corpus": {"by_type": {"derivation": {"n": 3, "p25": 0.5, "p50": 0.6, "p75": 0.7,
                                                   "mean": 0.6}},
                        "by_quote_type": {"hard_data": {"n": 2, "mean": 0.9}},
                        "by_reasoning_type": {"deductive_modus_ponens": {"n": 1, "mean": 0.7}}},
             "drift_by_type": {"derivation": {"delta": 0.1, "this_turn_p50": 0.7,
                                              "corpus_p50": 0.6, "n_this_turn": 2}}}


def _planted(path, value=PLANT):
    """A deep copy of CLEAN with `value` put at `path` (a list of keys / indexes)."""
    d = copy.deepcopy(CLEAN)
    node = d
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return d


def _rename(path, old):
    """CLEAN with the key `old` of the dict at `path` renamed to the planted text."""
    d = copy.deepcopy(CLEAN)
    node = d
    for key in path:
        node = node[key]
    node[PLANT] = node.pop(old)
    return d


# source -> (the payload that plants the markup there, is the planted text a STRING sink: it must
# come out escaped and visible)
_CLIENT = {
    "node type key": (_rename(["node_counts"], "observation_factual"), True),
    "node count (current)": (_planted(["node_counts", "observation_factual", "current"]), False),
    "node count (total)": (_planted(["node_counts", "observation_factual", "total"]), False),
    "edge relation key": (_rename(["edge_counts"], "cites"), True),
    "edge count": (_planted(["edge_counts", "cites"]), False),
    "edit day": (_rename(["edit_by_day"], "2026-12-11"), True),
    "edit action": (_rename(["edit_by_day", "2026-12-11"], "created"), True),
    "edit count": (_planted(["edit_by_day", "2026-12-11", "created"]), False),
    "trend turn": (_planted(["health_trend", 1, "turn"]), False),
    "trend health_score": (_planted(["health_trend", 1, "health_score"]), False),
    "current_turn": (_planted(["current_turn"]), False),
    "confidence bucket count": (_planted(["confidence_distribution", "0.8-1.0"]), False),
    "confidence bucket key": (_rename(["confidence_distribution"], "0.8-1.0"), True),
}


def _calibration(path, rename=None):
    c = copy.deepcopy(CLEAN_CAL)
    node = c
    for key in path[:-1] if rename is None else path:
        node = node[key]
    if rename is None:
        node[path[-1]] = PLANT
    else:
        node[PLANT] = node.pop(rename)
    return c


_CAL = {
    "quote type key": (_calibration(["corpus", "by_quote_type"], "hard_data"), True),
    "quote type n": (_calibration(["corpus", "by_quote_type", "hard_data", "n"]), False),
    "reasoning type key": (_calibration(["corpus", "by_reasoning_type"], "deductive_modus_ponens"),
                           True),
    "reasoning type n": (_calibration(["corpus", "by_reasoning_type", "deductive_modus_ponens",
                                       "n"]), False),
    "drift type key": (_calibration(["drift_by_type"], "derivation"), True),
    "drift n_this_turn": (_calibration(["drift_by_type", "derivation", "n_this_turn"]), False),
    "type n": (_calibration(["corpus", "by_type", "derivation", "n"]), False),
    # (a text `this_turn_p50` is not a cell: `.toFixed` throws and the page draws nothing)
}


def _written(out):
    return (out["cards"] or "") + "\n" + (out["trend_svg"] or "")


# --- the client layer ----------------------------------------------------------------------------


@needs_node
def test_r4_ga1_the_clean_payload_renders_and_the_cells_below_are_not_vacuous(tmp_path):
    out = page.run_page(CLEAN, CLEAN_V2, CLEAN_CAL, tmp_path=tmp_path)
    cards = out["cards"]
    assert "Overview" in cards and "Node Types" in cards and "Edge Types" in cards
    assert "Edit Activity" in cards and "Health Score Trend" in cards
    assert "Confidence Calibration" in cards
    assert "<circle" in out["trend_svg"] and "Turn 12" in out["trend_svg"]
    assert "Turn 12" in cards and "last checkpoint, as of 2026-12-12T10:00:00Z" in cards


@needs_node
@pytest.mark.parametrize("source", sorted(_CLIENT))
def test_r4_ga1_client_a_planted_value_reaches_the_page_as_text_never_markup(source, tmp_path):
    data, is_string = _CLIENT[source]
    out = page.run_page(data, CLEAN_V2, CLEAN_CAL, tmp_path=tmp_path)
    written = _written(out)
    assert "Overview" in written, "the page did not render"
    assert "<img" not in written.lower(), source
    if is_string:
        assert "&lt;img" in written, f"{source}: the text is shown escaped"


@needs_node
@pytest.mark.parametrize("source", sorted(_CAL))
def test_r4_ga1_client_a_planted_calibration_value_reaches_the_page_as_text_never_markup(
        source, tmp_path):
    cal, is_string = _CAL[source]
    out = page.run_page(CLEAN, CLEAN_V2, cal, tmp_path=tmp_path)
    written = _written(out)
    assert "Confidence Calibration" in written, "the calibration card did not render"
    assert "<img" not in written.lower(), source
    if is_string:
        assert "&lt;img" in written


@needs_node
def test_r4_ga1_client_the_error_text_reaches_the_page_as_text(tmp_path):
    out = page.run_page({"error": PLANT, "backup_capability": {"available": True}}, CLEAN_V2,
                        None, tmp_path=tmp_path)
    assert "<img" not in out["cards"].lower()
    assert "&lt;img" in out["cards"]


@needs_node
def test_r4_ga1_client_the_live_tiles_as_of_reaches_the_page_as_text(tmp_path):
    v2 = {**CLEAN_V2, "as_of": PLANT}
    out = page.run_page(CLEAN, v2, None, tmp_path=tmp_path)
    assert "<img" not in out["cards"].lower() and "&lt;img" in out["cards"]
    # and a refusal reason with markup, on the unavailable branch of the same tile
    v2 = {"available": False, "has_snapshot": False, "reason": PLANT}
    out = page.run_page(CLEAN, v2, None, tmp_path=tmp_path)
    assert "<img" not in out["cards"].lower() and "&lt;img" in out["cards"]


# --- the server layer: the loader's payload ------------------------------------------------------


class _Stub:
    """A snapshot over a modified copy of a real published file."""

    def __init__(self, snap, conn):
        self.conn, self.view, self.built_at = conn, snap.view, snap.built_at
        self.schema_version = getattr(snap, "schema_version", None)
        self._fresh = snap.freshness()

    def freshness(self):
        return self._fresh


def _open(tmp_path, view, now=NOW):
    from viz.data import snapshot_reader as sr
    root = fx.make_root(tmp_path)
    seat = fx.seed_seat(tmp_path, root, "zed", view=view, index="events", now=now)
    seat.conn.close()
    return sr.open_shared(root, "zed")


def _day(when):
    return when.strftime("%Y-%m-%d")


def _modified(snap, tmp_path, *statements):
    dst = Path(tmp_path) / f"copy-{abs(hash(statements))}.db"
    shutil.copy(snap.path, dst)
    c = sqlite3.connect(dst)
    for st in statements:
        c.execute(st)
    c.commit()
    return _Stub(snap, c)


def _strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _strings(v)


_Q = PLANT.replace("'", "''")
# A trend row an hour AFTER the fixture's own (NOW - 3h), so it is the last one the loader reads
# whatever day the suite runs.
_TREND_AT = (NOW + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
_TREND_ROW = "INSERT INTO health_trend VALUES ({turn}, '" + _TREND_AT + "', {score}, 6)"
# source -> (statements that plant it, how the payload carries the value: (getter, must be None))
_SOURCES = {
    "nodes.type": ([f"UPDATE nodes SET type = '{_Q}'"], None),
    "edges.relation": ([f"UPDATE edges SET relation = '{_Q}'"], None),
    "edit_counts.day": ([f"UPDATE edit_counts SET day = '{_Q}'"], None),
    "edit_counts.action": ([f"UPDATE edit_counts SET action = '{_Q}'"], None),
    "edit_counts.count": ([f"UPDATE edit_counts SET count = '{_Q}'"],
                          lambda d: [c for acts in d["edit_by_day"].values()
                                     for c in acts.values()]),
    "health_trend.turn": ([_TREND_ROW.format(turn=f"'{_Q}'", score=77.0)],
                          lambda d: [d["current_turn"], d["health_trend"][-1]["turn"],
                                     d["health_score_detail"]["turn"]]),
    "health_trend.health_score": ([_TREND_ROW.format(turn=9, score=f"'{_Q}'")],
                                  lambda d: [d["health_score"]]),
}


@pytest.mark.parametrize("view", ["narrow", "full"])
@pytest.mark.parametrize("source", sorted(_SOURCES))
def test_r4_ga1_payload_a_planted_value_never_reaches_the_payload_as_markup_or_text_number(
        view, source, tmp_path):
    statements, getter = _SOURCES[source]
    with _open(tmp_path, view) as snap:
        d = viz_health.get_health_data(_modified(snap, tmp_path, *statements))
    assert "error" not in d, d
    assert not [s for s in _strings(d) if "<" in s], d
    if getter is not None:
        assert all(v is None for v in getter(d)), (source, getter(d))


@pytest.mark.parametrize("view", ["narrow", "full"])
def test_r4_ga1_payload_the_clean_numbers_survive_the_coercion(view, tmp_path):
    with _open(tmp_path, view) as snap:
        d = viz_health.get_health_data(snap)
    assert d["current_turn"] == 3 and d["health_score"] == 71.0
    assert d["health_trend"][0]["turn"] == 3 and d["health_trend"][0]["health_score"] == 71.0
    assert d["edit_by_day"] == {_day(NOW - timedelta(days=1)): {"created": 1}}
    assert d["health_score_detail"]["turn"] == 3
    assert d["node_counts"] and all(isinstance(c["current"], int) for c in d["node_counts"].values())


@pytest.mark.parametrize("bad", ["9e999", "-9e999"])
def test_r4_ga1_payload_an_infinite_number_is_none(bad, tmp_path):
    with _open(tmp_path, "narrow") as snap:
        d = viz_health.get_health_data(_modified(
            snap, tmp_path, f"UPDATE edit_counts SET count = {bad}",
            _TREND_ROW.format(turn=bad, score=bad)))
    assert d["current_turn"] is None and d["health_score"] is None
    assert all(c is None for acts in d["edit_by_day"].values() for c in acts.values())
    assert d["health_trend"][-1]["turn"] is None
    assert all(isinstance(t["health_score"], (int, float)) and math.isfinite(t["health_score"])
               for t in d["health_trend"])


@pytest.mark.parametrize("view", ["narrow", "full"])
@pytest.mark.parametrize("now", [datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc),
                                 datetime(2027, 6, 1, 12, 0, tzinfo=timezone.utc),
                                 datetime(2024, 2, 29, 23, 30, tzinfo=timezone.utc)],
                         ids=["2026-12-12", "2027-06-01", "2024-02-29-leap-late"])
def test_r4_ga1_payload_the_planted_row_and_the_edit_day_follow_the_store_clock(
        view, now, tmp_path):
    """Control for the day-independence of the cells above: the store is built at `now`, one trend
    row is planted an hour later, and the payload reads the day and the row off THAT clock. A
    store that ignores `now`, or a planted row that does not sort last, is red here. The leap-day
    value is the near-midnight case: now + 1h is already 2024-03-01."""
    with _open(tmp_path, view, now=now) as snap:
        at = (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
        row = f"INSERT INTO health_trend VALUES (987, '{at}', 55.0, 6)"
        d = viz_health.get_health_data(_modified(snap, tmp_path, row))
    assert "error" not in d, d
    assert d["edit_by_day"] == {_day(now - timedelta(days=1)): {"created": 1}}
    assert d["health_trend"][-1]["turn"] == 987


def test_r4_ga1_payload_two_labels_that_clean_to_the_same_text_add_up(tmp_path):
    """Cleaning a label must not drop a count: two types that read the same once cleaned are one
    key holding both."""
    with _open(tmp_path, "narrow") as snap:
        before = viz_health.get_health_data(snap)
        d = viz_health.get_health_data(_modified(
            snap, tmp_path, "UPDATE nodes SET type = '<a>' WHERE sid % 2 = 0",
            "UPDATE nodes SET type = '>a<' WHERE sid % 2 = 1"))
    assert sum(c["total"] for c in d["node_counts"].values()) == before["total_nodes"]
    assert d["total_nodes"] == before["total_nodes"]
    assert len(d["node_counts"]) == 1


# --- the pipeline: file -> loader -> page ---------------------------------------------------------


@needs_node
@pytest.mark.parametrize("view", ["narrow", "full"])
@pytest.mark.parametrize("source", sorted(_SOURCES))
def test_r4_ga1_pipeline_a_planted_value_in_a_snapshot_file_is_not_markup_on_the_page(
        view, source, tmp_path):
    statements, _getter = _SOURCES[source]
    with _open(tmp_path, view) as snap:
        d = viz_health.get_health_data(_modified(snap, tmp_path, *statements))
    assert "error" not in d, d
    json.dumps(d)  # the payload is plain JSON
    out = page.run_page(d, CLEAN_V2, None, tmp_path=tmp_path)
    written = _written(out)
    assert "Overview" in written, "the page did not render"
    assert "<img" not in written.lower(), (view, source)
