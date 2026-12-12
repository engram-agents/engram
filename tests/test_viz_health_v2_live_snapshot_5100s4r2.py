"""engram#5100 slice 4, round 2: `/api/health/v2/live` answers the own-seat or shared-seat CURRENT
health from the open snapshot, never from a live store.

Written BEFORE the code (contract-first). The contract, from the contract author: "from the
snapshot, never a live store. Use the latest point of the published `health_trend` table as the
current score, labelled 'as of <snapshot_meta.built_at>' so nobody reads it as live; if the file has
no health_trend row, 'not available from this snapshot'. History and series as you have them."

    available file  -> {"available": True, "health_score": <as stored>, "turn": <as stored>,
                        "as_of": <snapshot_meta.built_at, verbatim>, "source": "snapshot",
                        "live": False, ...}
    no table / no row -> {"available": False, "reason": "not available from this snapshot", ...}

"Latest" is meant to be the row `viz.data.health.get_health_data` already treats as latest: the
last of `ORDER BY timestamp, turn` over `health_trend`. What the cells below prove, and no more:
  * the newest row by timestamp is not the last row of the file and not the oldest (the
    `TREND` cells), so a selection by row order, or by the first row, goes red;
  * on a population whose file order, timestamp order and turn order all differ, this endpoint and
    `get_health_data` name the same row (`test_the_selection_is_the_health_pages_selection`);
  * two rows with the SAME timestamp: the higher turn wins, whatever their order in the file (the
    tie cell), so a selection by timestamp alone goes red.
They do not prove that no other selection agrees on these inputs: only the shapes above are pinned.
"""

from __future__ import annotations

import argparse
import builtins
import io
import json
import os
import shutil
import sqlite3
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import viz_snapshot_fixtures as fx  # noqa: E402

UNAVAILABLE = "not available from this snapshot"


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


@pytest.fixture
def HV():
    from viz.data import health_v2
    return health_v2


def _trend_rows(conn, rows):
    """Checkpoints added AFTER the one `make_store` wrote (id 1: turn 3, 3 hours ago, score 71).
    `rows` is [(turn, hours_ago, score)], in insertion (id) order."""
    now = fx.utcnow()
    for turn, ago, score in rows:
        conn.execute(
            "INSERT INTO diagnostic_history (timestamp, turn, checkpoint_mode, metrics) "
            "VALUES (?,?,?,?)",
            (fx._z(now - timedelta(hours=ago)), turn, "nap",
             json.dumps({"health_score": score, "structure": {"total_current": 6}})))
    conn.commit()


# id order: 1 (turn 3, -3h, 71)   2 (turn 9, -1h, 88: the LATEST by timestamp)
#           3 (turn 1, -48h, 40: the OLDEST by timestamp, and the last by id)
TREND = [(9, 1, 88), (1, 48, 40)]


def _world(tmp_path, monkeypatch, agents, *, own_view="narrow", trend=TREND, clear_trend=False):
    """The own seat `sol` (own file + shared file `own_view`) and a shared seat `zed`."""
    root = fx.make_root(tmp_path)
    home, conn = fx.make_store(tmp_path, "sol-home", agent_name="sol")
    zhome, zconn = fx.make_store(tmp_path, "zed-home", agent_name="zed")
    for c in (conn, zconn):
        if clear_trend:
            c.execute("DELETE FROM diagnostic_history")
            c.commit()
        _trend_rows(c, trend)
    own = fx.publish_own(home, conn)
    fx.publish_shared(root, "sol", conn, view=own_view)
    zed = fx.publish_shared(root, "zed", zconn, view="full")
    monkeypatch.setenv("ENGRAM_HOME", str(home))
    agents.configure_agents_from_args(_args(root))
    return {"root": root, "home": home, "own": own, "sol_shared": os.path.join(root, "sol", "latest.db"),
            "zed": zed}


def _built_at(path):
    c = sqlite3.connect(path)
    try:
        return c.execute("SELECT built_at FROM snapshot_meta").fetchone()[0]
    finally:
        c.close()


def _edit(path, *statements):
    mode = os.stat(path).st_mode & 0o7777  # the reader checks the mode: put it back as it was
    os.chmod(path, 0o600)
    c = sqlite3.connect(path)
    for st in statements:
        c.execute(st)
    c.commit()
    c.close()
    os.chmod(path, mode)


@pytest.mark.parametrize("seat", ["sol", "zed"])
def test_the_latest_trend_row_by_timestamp_then_turn_wins(tmp_path, monkeypatch, agents, HV, seat):
    _world(tmp_path, monkeypatch, agents)
    d = HV.get_health_v2_live_data(seat)
    assert d["available"] is True
    assert d["health_score"] == 88.0 and d["turn"] == 9  # not the oldest (40 / turn 1), not id order


def test_as_of_is_the_snapshots_built_at_verbatim_never_the_rows_time(tmp_path, monkeypatch,
                                                                      agents, HV):
    w = _world(tmp_path, monkeypatch, agents)
    own = HV.get_health_v2_live_data("sol")
    assert own["as_of"] == _built_at(w["own"])
    zed = HV.get_health_v2_live_data("zed")
    assert zed["as_of"] == _built_at(w["zed"])
    trend_ts = sqlite3.connect(w["own"]).execute(
        "SELECT timestamp FROM health_trend WHERE turn = 9").fetchone()[0]
    assert own["as_of"] != trend_ts


@pytest.mark.parametrize("seat", ["sol", "zed"])
def test_it_is_never_labelled_live(tmp_path, monkeypatch, agents, HV, seat):
    _world(tmp_path, monkeypatch, agents)
    d = HV.get_health_v2_live_data(seat)
    assert d["live"] is False and d["source"] == "snapshot" and d["as_of"]
    assert d["has_snapshot"] is False  # no composed health-v2 score is claimed (the page's gate)
    assert "as of" in d["reason"] and d["as_of"] in d["reason"] and "not live" in d["reason"]


def test_every_registered_seat_is_served_from_its_own_file(tmp_path, monkeypatch, agents, HV):
    _world(tmp_path, monkeypatch, agents)
    # make the files differ: the own seat's latest score, the shared seat's latest score
    own = HV.get_health_v2_live_data("sol")
    zed = HV.get_health_v2_live_data("zed")
    assert (own["health_score"], zed["health_score"]) == (88.0, 88.0)
    path = os.path.join(tmp_path, "snaproot", "zed", "latest.db")
    _edit(path, "UPDATE health_trend SET health_score = 12 WHERE turn = 9")
    assert HV.get_health_v2_live_data("zed")["health_score"] == 12.0
    assert HV.get_health_v2_live_data("sol")["health_score"] == 88.0


def test_an_empty_health_trend_is_the_unavailable_shape(tmp_path, monkeypatch, agents, HV):
    _world(tmp_path, monkeypatch, agents, trend=[], clear_trend=True)
    for seat in ("sol", "zed"):
        d = HV.get_health_v2_live_data(seat)
        assert d["available"] is False and d["reason"] == UNAVAILABLE, d
        assert "health_score" not in d and d.get("live") is not True


@pytest.mark.parametrize("which,seat", [("own", "sol"), ("zed", "zed")])
def test_a_file_without_the_health_trend_table_is_the_unavailable_shape(tmp_path, monkeypatch,
                                                                         agents, HV, which, seat):
    w = _world(tmp_path, monkeypatch, agents)
    _edit(w[which], "DROP TABLE health_trend")
    d = HV.get_health_v2_live_data(seat)
    assert d["available"] is False and d["reason"] == UNAVAILABLE, d
    assert "health_score" not in d


def test_the_own_seat_reads_its_own_file_and_never_a_second_one(tmp_path, monkeypatch, agents, HV):
    w = _world(tmp_path, monkeypatch, agents)
    _edit(w["sol_shared"], "DROP TABLE health_trend")  # the own seat's SHARED file: not its page
    d = HV.get_health_v2_live_data("sol")
    assert d["available"] is True and d["health_score"] == 88.0


def test_a_null_or_text_score_is_returned_as_stored_never_raises(tmp_path, monkeypatch, agents, HV):
    w = _world(tmp_path, monkeypatch, agents)
    _edit(w["own"], "UPDATE health_trend SET health_score = NULL WHERE turn = 9")
    d = HV.get_health_v2_live_data("sol")
    assert d["available"] is True and d["health_score"] is None and d["turn"] == 9
    _edit(w["zed"], "UPDATE health_trend SET health_score = 'n/a' WHERE turn = 9")
    d = HV.get_health_v2_live_data("zed")
    assert d["available"] is True and d["health_score"] == "n/a" and d["turn"] == 9


def test_an_unknown_seat_and_an_unavailable_file_are_not_available(tmp_path, monkeypatch, agents,
                                                                    HV):
    w = _world(tmp_path, monkeypatch, agents)
    d = HV.get_health_v2_live_data("nobody")
    assert d["available"] is False and "Unknown agent" in d["reason"]
    os.unlink(w["zed"])
    d = HV.get_health_v2_live_data("zed")
    assert d["available"] is False and d["reason"] == UNAVAILABLE and d["has_snapshot"] is False


def test_it_opens_only_the_snapshot_and_writes_nothing(tmp_path, monkeypatch, agents, HV):
    w = _world(tmp_path, monkeypatch, agents)
    allowed = {str(w["own"]), str(w["zed"])}
    seen = []
    real_connect, real_open, real_io = sqlite3.connect, builtins.open, io.open

    def spy(real):
        def f(p, *a, **k):
            seen.append(str(p))
            return real(p, *a, **k)
        return f

    before_tree = sorted(str(p) for p in Path(tmp_path).rglob("*"))
    before_bytes = {p: Path(p).read_bytes() for p in allowed}
    monkeypatch.setattr(sqlite3, "connect", spy(real_connect))
    monkeypatch.setattr(builtins, "open", spy(real_open))
    monkeypatch.setattr(io, "open", spy(real_io))
    for seat in ("sol", "zed"):
        HV.get_health_v2_live_data(seat)
    monkeypatch.undo()
    assert seen, "the spy saw nothing: it is not wired"
    stray = [s for s in seen if not any(a in s for a in allowed)]
    assert not stray, stray
    assert not any("knowledge.db" in s or "health-snapshots" in s for s in seen), seen
    assert sorted(str(p) for p in Path(tmp_path).rglob("*")) == before_tree
    assert {p: Path(p).read_bytes() for p in allowed} == before_bytes


def test_the_old_live_builders_are_still_gone(HV):
    for name in ("_build_live_health_v2_payload", "_InFlightLiveBuild", "_live_build_inflight"):
        assert not hasattr(HV, name), name


@pytest.mark.parametrize("seat", ["sol", "zed"])
def test_the_selection_is_the_health_pages_selection(tmp_path, monkeypatch, agents, HV, seat):
    """The page's `get_health_data` and this endpoint name the same latest row, for rows whose
    file order, timestamp order and turn order all differ."""
    from viz.data import health as H
    _world(tmp_path, monkeypatch, agents, trend=[(2, 1, 77), (9, 48, 55), (4, 24, 66)])
    monkeypatch.setattr(H, "get_sql_backup_capability", lambda: {})  # the probe makes temp files
    with agents.resolve_snapshot(seat) as res:
        page = H.get_health_data(res.snapshot)
    live = HV.get_health_v2_live_data(seat)
    assert (live["turn"], live["health_score"]) == (page["current_turn"], page["health_score"])
    assert (live["turn"], live["health_score"]) == (2, 77.0)


@pytest.mark.parametrize("seat", ["sol", "zed"])
def test_two_rows_with_the_same_timestamp_the_higher_turn_wins_whatever_the_file_order(
        tmp_path, monkeypatch, agents, HV, seat):
    """The tie-break of `ORDER BY timestamp, turn`: the file lists turn 9 BEFORE turn 1, both at
    one timestamp, newer than every other row. `ORDER BY timestamp` alone leaves the tie to file
    order and picks the LAST row (turn 1); the contract's order picks turn 9. The page's own
    selection agrees."""
    from viz.data import health as H
    w = _world(tmp_path, monkeypatch, agents)
    stamp = fx._z(fx.utcnow() + timedelta(minutes=1))
    for path in (w["own"], w["zed"]):
        _edit(path, f"UPDATE health_trend SET timestamp = '{stamp}' WHERE turn IN (9, 1)")
        c = sqlite3.connect(path)
        order = [r[0] for r in c.execute("SELECT turn FROM health_trend ORDER BY rowid")]
        c.close()
        assert order.index(9) < order.index(1), order  # the file lists the higher turn first
    d = HV.get_health_v2_live_data(seat)
    assert (d["turn"], d["health_score"]) == (9, 88.0), d
    monkeypatch.setattr(H, "get_sql_backup_capability", lambda: {})
    with agents.resolve_snapshot(seat) as res:
        page = H.get_health_data(res.snapshot)
    assert (d["turn"], d["health_score"]) == (page["current_turn"], page["health_score"])
