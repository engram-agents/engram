"""engram#5100 slice 4, round 4, group C: the live tile's `as_of`, and the two designed "not
available" states.

`as_of`. The live health tile (`/api/health/v2/live`) labels its score "last checkpoint, as of
<as_of>", where `as_of` is the open snapshot's `built_at`. That text comes out of a published file.
The reader makes markup there impossible: `built_at` must parse with the one fixed format
`%Y-%m-%dT%H:%M:%SZ` (`snapshot_reader._read_meta`), so a file whose `built_at` holds markup is
refused with the named reason `built_at` before any page reads it, and the tile then says "not
available from this snapshot" with no `as_of` at all. These cells pin THAT (the upstream refusal),
not an escape: the client-side `esc(v2.as_of)` is pinned beside it, by
`test_viz_health_escape_5100s4r5.py::test_r4_ga1_client_the_live_tiles_as_of_reaches_the_page_as_text`.
The refusal's `detail` and `unavailable` DO carry the bad `built_at` text in the payload (so an
operator can read it); no page script reads either field of the live payload as HTML.

Designed states. Two reads do not say "snapshot of version N cannot be read by this viz": a file with
no `stats_state` table (the stats page) and a file with no `health_trend` table (the live tile). They
are told apart by table NAME before anything is read. The cells pin that behaviour as it is, and that
the unreadable-state docstring says so.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent.parent / "src" / "engram"))
sys.path.append(str(Path(__file__).resolve().parent))

import viz_snapshot_fixtures as fx  # noqa: E402

PLANT = "<img src=x onerror=alert(1)>"
GOOD = "2026-12-01T10:00:00Z"
NOT_AVAILABLE = "not available from this snapshot"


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


def _edit(path, *statements):
    os.chmod(path, 0o600)
    c = sqlite3.connect(path)
    for st in statements:
        c.execute(st)
    c.commit()
    c.close()


def _world(tmp_path, monkeypatch, agents, *, edits=("own", "shared"), built_at=None, sql=()):
    root = fx.make_root(tmp_path)
    me = fx.seed_seat(tmp_path, root, "sol", view="full", own=True)
    for which in edits:
        path = me.own if which == "own" else me.shared
        stmts = list(sql)
        if built_at is not None:
            stmts.append("UPDATE snapshot_meta SET built_at = '" + built_at.replace("'", "''") + "'")
        if stmts:
            _edit(path, *stmts)
    monkeypatch.setenv("ENGRAM_HOME", str(me.home))
    agents.configure_agents_from_args(_args(root))
    return me


_BAD_BUILT_AT = [PLANT, GOOD + PLANT, PLANT + GOOD, GOOD[:-1] + PLANT, GOOD + "\n", GOOD + " "]


@pytest.mark.parametrize("bad", _BAD_BUILT_AT, ids=range(len(_BAD_BUILT_AT)))
def test_r4_gc_a_built_at_that_is_not_the_one_timestamp_format_is_refused_by_the_reader(
        bad, tmp_path):
    from viz.data import snapshot_reader as sr
    root = fx.make_root(tmp_path)
    seat = fx.seed_seat(tmp_path, root, "zed", view="full")
    seat.conn.close()
    _edit(seat.shared, "UPDATE snapshot_meta SET built_at = '" + bad.replace("'", "''") + "'")
    with pytest.raises(sr.Refused) as err:
        sr.open_shared(root, "zed")
    assert err.value.reason == "built_at"


@pytest.mark.parametrize("bad", [PLANT, GOOD + PLANT, GOOD + "\n"], ids=["bare", "suffix", "newline"])
def test_r4_gc_the_live_tile_of_a_file_with_markup_in_built_at_carries_no_as_of(
        bad, agents, tmp_path, monkeypatch):
    from viz.data import health_v2
    _world(tmp_path, monkeypatch, agents, built_at=bad)
    d = health_v2.get_health_v2_live_data("sol")
    assert d["available"] is False and d["has_snapshot"] is False
    assert "as_of" not in d and "health_score" not in d
    assert d["reason"] == NOT_AVAILABLE  # the one field the tile shows: a constant
    assert "built_at" in d["unavailable"]


def test_r4_gc_a_good_built_at_is_the_as_of_the_tile_shows(agents, tmp_path, monkeypatch):
    """The other side of the same cell: a file that parses is labelled with its own built_at."""
    from viz.data import health_v2
    _world(tmp_path, monkeypatch, agents, built_at=GOOD)
    d = health_v2.get_health_v2_live_data("sol")
    assert d["available"] is True and d["as_of"] == GOOD


# --- the two designed "not available" states ------------------------------------------------------


def test_r4_gc_a_file_with_no_stats_state_table_is_the_designed_not_available_state(
        tmp_path):
    from viz.data import snapshot_reader as sr
    from viz.data import stats
    root = fx.make_root(tmp_path)
    seat = fx.seed_seat(tmp_path, root, "zed", view="narrow", index="events")
    seat.conn.close()
    _edit(seat.shared, "DROP TABLE stats_state")
    with sr.open_shared(root, "zed") as snap:
        d = stats.get_stats_data(snap)
    assert d == {"empty": True, "reason": stats.STATS_TABLES_ABSENT}
    assert "unavailable" not in d and "error" not in d  # not the unreadable state


def test_r4_gc_a_file_with_no_health_trend_table_is_the_live_tiles_designed_not_available_state(
        agents, tmp_path, monkeypatch):
    from viz.data import health_v2
    _world(tmp_path, monkeypatch, agents, sql=["DROP TABLE health_trend"])
    d = health_v2.get_health_v2_live_data("sol")
    assert d == {"available": False, "has_snapshot": False, "reason": NOT_AVAILABLE,
                 "notes": []}


def test_r4_gc_the_unreadable_state_docstring_names_the_two_designed_states():
    from viz.data import snapshot_reader as sr
    doc = " ".join(sr.unreadable_state.__doc__.split())
    assert "designed" in doc
    assert "stats_state" in doc and "health_trend" in doc
    assert "by name" in doc.lower()
