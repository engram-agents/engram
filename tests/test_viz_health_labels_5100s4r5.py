"""engram#5100 slice 4, round 4, group E: the two contracts of the health loader's label cleaning
that no cell pinned.

(E1) A label out of the file (a node type, an edge relation, an edit day or action) is cut to at most
`_LABEL_MAX` = 80 characters, whatever it is made of.

(E2) Two raw labels that clean to one key (`a<b` and `a>b` both become `a?b`) are ONE key holding the
SUM of their counts: `node_counts` (total and current), `edge_counts`, and `edit_counts` per
(day, action). A count that is not a number adds as nothing and never erases the other's.
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent.parent / "src" / "engram"))
sys.path.append(str(Path(__file__).resolve().parent))

from viz.data import health as viz_health  # noqa: E402
import viz_snapshot_fixtures as fx  # noqa: E402

VIEWS = ["narrow", "full"]


class _Stub:
    def __init__(self, snap, conn):
        self.conn, self.view, self.built_at = conn, snap.view, snap.built_at
        self.schema_version = getattr(snap, "schema_version", None)
        self._fresh = snap.freshness()

    def freshness(self):
        return self._fresh


def _open(tmp_path, view):
    from viz.data import snapshot_reader as sr
    root = fx.make_root(tmp_path)
    seat = fx.seed_seat(tmp_path, root, "zed", view=view, index="events")
    seat.conn.close()
    return sr.open_shared(root, "zed")


def _health(snap, tmp_path, *statements):
    dst = Path(tmp_path) / f"copy-{abs(hash(statements))}.db"
    shutil.copy(snap.path, dst)
    c = sqlite3.connect(dst)
    for st in statements:
        c.execute(st)
    c.commit()
    d = viz_health.get_health_data(_Stub(snap, c))
    assert "error" not in d, d
    return d


# --- E1: the cap ----------------------------------------------------------------------------------

_LONG = [("a" * 200, "a" * 80), ("<" * 200, "?" * 80), ("x" * 79 + "<" * 121, "x" * 79 + "?")]


@pytest.mark.parametrize("raw,cleaned", _LONG, ids=["safe", "unsafe", "boundary"])
@pytest.mark.parametrize("view", VIEWS)
def test_r4_ge1_a_long_node_type_is_cut_to_80_characters(view, raw, cleaned, tmp_path):
    with _open(tmp_path, view) as snap:
        d = _health(snap, tmp_path, f"UPDATE nodes SET type = '{raw}'")
    assert list(d["node_counts"]) == [cleaned] and len(cleaned) == 80


@pytest.mark.parametrize("raw,cleaned", _LONG, ids=["safe", "unsafe", "boundary"])
@pytest.mark.parametrize("view", VIEWS)
def test_r4_ge1_a_long_edge_relation_is_cut_to_80_characters(view, raw, cleaned, tmp_path):
    with _open(tmp_path, view) as snap:
        d = _health(snap, tmp_path, f"UPDATE edges SET relation = '{raw}'")
    assert list(d["edge_counts"]) == [cleaned]


@pytest.mark.parametrize("view", VIEWS)
def test_r4_ge1_a_long_edit_day_and_action_are_cut_to_80_characters(view, tmp_path):
    with _open(tmp_path, view) as snap:
        d = _health(snap, tmp_path,
                    f"UPDATE edit_counts SET day = '{'d' * 200}', action = '{'e' * 200}'")
    assert d["edit_by_day"] == {"d" * 80: {"e" * 80: 1}}


def test_r4_ge1_a_label_of_exactly_80_characters_is_kept_whole(tmp_path):
    with _open(tmp_path, "narrow") as snap:
        d = _health(snap, tmp_path, f"UPDATE nodes SET type = '{'k' * 80}'",
                    f"UPDATE edges SET relation = '{'r' * 80}'")
    assert list(d["node_counts"]) == ["k" * 80] and list(d["edge_counts"]) == ["r" * 80]


# --- E2: labels that clean to one key add up ------------------------------------------------------


@pytest.mark.parametrize("view", VIEWS)
def test_r4_ge2_node_types_that_clean_alike_are_one_key_holding_both_totals_and_currents(
        view, tmp_path):
    with _open(tmp_path, view) as snap:
        before = _health(snap, tmp_path)
        n = before["total_nodes"]
        assert n >= 4, n
        d = _health(snap, tmp_path,
                    "UPDATE nodes SET type = 'a<b' WHERE rowid = 1",
                    "UPDATE nodes SET type = 'a>b' WHERE rowid = 2",
                    "UPDATE nodes SET type = 'a&b' WHERE rowid > 2",
                    "UPDATE nodes SET is_current = 0 WHERE rowid IN (2, 3)")
    assert list(d["node_counts"]) == ["a?b"]
    assert d["node_counts"]["a?b"] == {"total": n, "current": n - 2}
    assert d["total_nodes"] == n and d["total_current"] == n - 2


@pytest.mark.parametrize("view", VIEWS)
def test_r4_ge2_edge_relations_that_clean_alike_are_one_key_holding_the_sum(view, tmp_path):
    with _open(tmp_path, view) as snap:
        before = _health(snap, tmp_path)
        n = before["total_edges"]
        assert n >= 3, n
        d = _health(snap, tmp_path,
                    "UPDATE edges SET relation = 'c<d' WHERE rowid = 1",
                    "UPDATE edges SET relation = 'c>d' WHERE rowid > 1")
    assert d["edge_counts"] == {"c?d": n}


@pytest.mark.parametrize("view", VIEWS)
def test_r4_ge2_edit_actions_that_clean_alike_are_one_key_per_day_holding_the_sum(view, tmp_path):
    ins = "INSERT INTO edit_counts VALUES ('{day}', '{act}', {n})"
    with _open(tmp_path, view) as snap:
        d = _health(
            snap, tmp_path, "DELETE FROM edit_counts",
            # day 1: 3 + 4 + 5; day 2: a NULL first, then a number; day 3: a number, then a NULL
            ins.format(day="2026-12-01", act="x<y", n=3), ins.format(day="2026-12-01", act="x>y", n=4),
            ins.format(day="2026-12-01", act="x&y", n=5),
            ins.format(day="2026-12-02", act="x<y", n="NULL"),
            ins.format(day="2026-12-02", act="x>y", n=6),
            ins.format(day="2026-12-03", act="x<y", n=7),
            ins.format(day="2026-12-03", act="x>y", n="NULL"),
            # a different action on the same day stays its own key
            ins.format(day="2026-12-01", act="other", n=2))
    assert d["edit_by_day"] == {"2026-12-01": {"x?y": 12, "other": 2},
                                "2026-12-02": {"x?y": 6},
                                "2026-12-03": {"x?y": 7}}


def test_r4_ge2_two_labels_that_differ_only_past_the_cap_are_one_key_holding_the_sum(tmp_path):
    with _open(tmp_path, "narrow") as snap:
        n = _health(snap, tmp_path)["total_edges"]
        d = _health(snap, tmp_path, f"UPDATE edges SET relation = '{'r' * 80}1' WHERE rowid = 1",
                    f"UPDATE edges SET relation = '{'r' * 80}2' WHERE rowid > 1")
    assert d["edge_counts"] == {"r" * 80: n}


# --- round 5, group D: a confidence that is text does not blank the page ----------------------------

def _bucket(c):
    return ("0.0-0.2" if c < 0.2 else "0.2-0.4" if c < 0.4 else "0.4-0.6" if c < 0.6
            else "0.6-0.8" if c < 0.8 else "0.8-1.0")


@pytest.mark.parametrize("text", ["abc", "n/a"])  # not "0.9": a REAL column stores that as a number
@pytest.mark.parametrize("view", VIEWS)
def test_r5_gd_a_text_confidence_is_skipped_and_the_numeric_rows_are_still_bucketed(
        view, text, tmp_path):
    with _open(tmp_path, view) as snap:
        control = _health(snap, tmp_path)  # numeric rows alone
        rowid, conf = snap.conn.execute(
            "SELECT rowid, confidence FROM nodes WHERE is_current = 1 AND confidence IS NOT NULL "
            "LIMIT 1").fetchone()
        d = _health(snap, tmp_path, f"UPDATE nodes SET confidence = '{text}' WHERE rowid = {rowid}")
    assert "error" not in d and "error" not in control
    want = dict(control["confidence_distribution"])
    want[_bucket(conf)] -= 1
    assert d["confidence_distribution"] == want
    assert sum(control["confidence_distribution"].values()) >= 1
    assert d["total_nodes"] == control["total_nodes"]  # the rest of the page is still read
