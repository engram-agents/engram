"""engram#5100 slice 4: the viz registry, the launch refusals and the pages, contract cells.

Written BEFORE the code (contract-first), after the reader's own cells
(`test_viz_snapshot_reader_5100s4.py`). Contract: issue comments 7603357110, 7603385907,
7629568944, 7629607250 and the parent's rulings (crossing 55500): the own seat's home comes from
the home resolver only; a seat that is not the own seat never has its config.json opened; `--db`
and a config `db` entry are refused at startup naming the flag and `--snapshot-root`; the stats
page never opens `logs/index.db`.

The registry as these cells name it (`viz.agents`):

    configure_agents_from_args(args)    args has .snapshot_root .config .db .no_autodetect
    discover_agents(snapshot_root=None) {name: {"name","label","snapshot","unavailable"}}
    get_agents_meta()                   one entry per seat: available / reason / view / built_at / stale
    resolve_snapshot(name, now=None)    -> Resolved: .snapshot .reason .notes .own_refusal (a ctx manager)

G launch and registry; O the own seat and its labels; P the pages by view; C config isolation;
S stats; W workbench.
"""

from __future__ import annotations

import argparse
import builtins
import io
import os
import sqlite3
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import engram_snapshot_views as views  # noqa: E402
import viz_snapshot_fixtures as fx  # noqa: E402

UID = os.geteuid()


def _args(root=None, config=None, db=None, no_autodetect=False):
    return argparse.Namespace(snapshot_root=root, config=config, db=db,
                              no_autodetect=no_autodetect)


class _NoServer:
    """Stands in for ThreadingHTTPServer in the launch-refusal cells: a refusal must come first,
    and a launch that was not refused must fail loudly, never bind a port and serve."""

    def __init__(self, *a, **k):
        raise AssertionError("the server was started: the launch was not refused")


@pytest.fixture
def agents(monkeypatch):
    from viz import agents as a
    saved = (dict(a.AGENTS), a.DEFAULT_AGENT, a._AGENT_STARTUP_MODE, a._AGENT_STARTUP_CONFIG,
             a._AGENT_CACHE_TS, getattr(a, "SNAPSHOT_ROOT", None))
    yield a
    (a.AGENTS, a.DEFAULT_AGENT, a._AGENT_STARTUP_MODE, a._AGENT_STARTUP_CONFIG,
     a._AGENT_CACHE_TS) = saved[:5]
    a.SNAPSHOT_ROOT = saved[5]


@pytest.fixture
def sr():
    from viz.data import snapshot_reader
    return snapshot_reader


def _own_world(tmp_path, monkeypatch, *, name="sol", own=True, view="narrow", others=("zed",),
               config=None):
    """A root with the own seat and some other seats; ENGRAM_HOME is the own seat's home."""
    root = fx.make_root(tmp_path)
    me = fx.seed_seat(tmp_path, root, name, view=view, own=own, config=config)
    peers = [fx.seed_seat(tmp_path, root, o, view="narrow") for o in others]
    monkeypatch.setenv("ENGRAM_HOME", str(me.home))
    return root, me, peers


# --- G: launch refusals and the registry ------------------------------------------------------


@pytest.mark.parametrize("kind", ["dir", "file", "snapshot"])
def test_g_db_is_refused_outright_for_any_value_naming_the_flag_and_the_replacement(
        agents, tmp_path, kind):
    home, conn = fx.make_store(tmp_path, "h")
    if kind == "dir":
        val = str(home)
    elif kind == "file":
        val = str(home / "knowledge.db")
    else:
        root = fx.make_root(tmp_path)
        val = fx.seed_seat(tmp_path, root, "sol", view="narrow").shared  # even a snapshot file
    with pytest.raises(ValueError) as ei:
        agents.configure_agents_from_args(_args(db=val))
    msg = str(ei.value)
    assert "--db" in msg and "--snapshot-root" in msg


def test_g_main_exits_2_on_db_and_names_the_flag(agents, tmp_path, capsys, monkeypatch):
    from viz import server
    monkeypatch.setattr(server, "ThreadingHTTPServer", _NoServer)
    monkeypatch.setattr(sys, "argv", ["viz_server", "--db", str(tmp_path / "knowledge.db")])
    with pytest.raises(SystemExit) as ei:
        server.main()
    assert ei.value.code == 2
    err = capsys.readouterr().err
    assert "--db" in err and "--snapshot-root" in err


def test_g_a_config_db_entry_is_refused_at_startup_and_on_merge(agents, tmp_path):
    cfg = tmp_path / "viz.json"
    cfg.write_text('{"agents": [{"name": "x", "db": "/some/knowledge.db"}]}')
    with pytest.raises(ValueError) as ei:
        agents._load_config(str(cfg))
    assert "db" in str(ei.value) and "--snapshot-root" in str(ei.value)
    with pytest.raises(ValueError) as ei:
        agents._merge_config_over_discovered({}, str(cfg))
    assert "'db'" in str(ei.value) and "--snapshot-root" in str(ei.value)
    with pytest.raises(ValueError):
        agents.configure_agents_from_args(_args(config=str(cfg), no_autodetect=True))


def test_g_a_config_override_of_a_label_without_db_is_still_fine(agents, tmp_path, monkeypatch):
    root, me, peers = _own_world(tmp_path, monkeypatch)
    cfg = tmp_path / "viz.json"
    cfg.write_text('{"agents": [{"name": "zed", "label": "Zed Z"}], "exclude": []}')
    agents.configure_agents_from_args(_args(root=root, config=str(cfg)))
    assert agents.AGENTS["zed"]["label"] == "Zed Z"


def test_g_a_wrong_root_is_refused_at_startup_naming_the_argument(agents, tmp_path, monkeypatch):
    root, me, peers = _own_world(tmp_path, monkeypatch)
    os.chmod(root, 0o777)
    with pytest.raises(ValueError) as ei:
        agents.configure_agents_from_args(_args(root=root))
    assert "--snapshot-root" in str(ei.value) and "root_writable" in str(ei.value)
    with pytest.raises(ValueError) as ei:
        agents.configure_agents_from_args(_args(root=str(tmp_path / "missing")))
    assert "--snapshot-root" in str(ei.value)


def _symlinked_root_path(tmp_path):
    """`<tmp>/lnk` is a symlink to a real directory holding `snaproot`: the given root path has a
    symlink component above the root itself."""
    real = tmp_path / "real"
    real.mkdir()
    fx.make_root(real)
    lnk = tmp_path / "lnk"
    os.symlink(str(real), str(lnk))
    return str(lnk), str(lnk / "snaproot")


def test_g_a_symlinked_component_in_the_given_root_path_is_refused_at_startup_naming_it(
        agents, tmp_path, monkeypatch):
    lnk, given = _symlinked_root_path(tmp_path)
    with pytest.raises(ValueError) as ei:
        agents.configure_agents_from_args(_args(root=given))
    msg = str(ei.value)
    assert "--snapshot-root" in msg and "root_path_symlink" in msg
    assert f"root path component {lnk} is a symlink; resolve the path and pass the real path" in msg


@pytest.mark.parametrize("module", ["server", "workbench"])
def test_g_main_exits_2_on_a_symlinked_root_path_component_and_names_it(
        agents, tmp_path, capsys, monkeypatch, module):
    import importlib
    mod = importlib.import_module(f"viz.{module}")
    lnk, given = _symlinked_root_path(tmp_path)
    monkeypatch.setattr(mod, "ThreadingHTTPServer" if module == "server" else "HTTPServer",
                        _NoServer)
    monkeypatch.setattr(sys, "argv", ["viz", "--snapshot-root", given])
    with pytest.raises(SystemExit) as ei:
        mod.main()
    assert ei.value.code == 2
    err = capsys.readouterr().err
    assert "--snapshot-root" in err and lnk in err and "resolve the path and pass the real path" in err


def test_g_a_missing_component_in_the_given_root_path_is_refused_at_startup_not_a_traceback(
        agents, tmp_path):
    with pytest.raises(ValueError) as ei:
        agents.configure_agents_from_args(_args(root=str(tmp_path / "nope" / "snaproot")))
    assert "--snapshot-root" in str(ei.value) and "root_missing" in str(ei.value)
    assert str(tmp_path / "nope") in str(ei.value)


def test_g_a_live_knowledge_db_in_a_scanned_home_is_never_registered_or_opened(
        agents, tmp_path, monkeypatch):
    root, me, peers = _own_world(tmp_path, monkeypatch)
    # live homes sit right beside, with a knowledge.db and a config.json each
    scan = tmp_path / "scan"
    scan.mkdir()
    for n in ("liveone", "livetwo"):
        h = scan / f".engram-{n}"
        h.mkdir()
        (h / "knowledge.db").write_bytes(b"not even a database")
        (h / "config.json").write_text(f'{{"agent_name": "{n}"}}')
    seen = []
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: seen.append(str(a[0])) or real(*a, **k))
    monkeypatch.setenv("HOME", str(scan))
    agents.configure_agents_from_args(_args(root=root))
    found = agents.discover_agents(snapshot_root=root)
    meta = agents.get_agents_meta()
    for entry in list(agents.AGENTS.values()) + list(found.values()) + meta:
        assert "db" not in entry, entry
    assert "liveone" not in agents.AGENTS and "livetwo" not in agents.AGENTS
    assert not any("knowledge.db" in s for s in seen), seen
    assert seen  # the snapshot files were opened (the spy is wired)


def test_g_discovery_lists_the_roots_seats_with_the_snapshot_path_and_no_db(
        agents, tmp_path, monkeypatch):
    root, me, peers = _own_world(tmp_path, monkeypatch)
    found = agents.discover_agents(snapshot_root=root)
    assert sorted(found) == ["sol", "zed"]
    assert found["zed"]["snapshot"] == os.path.join(root, "zed", "latest.db")
    assert found["zed"]["unavailable"] is None


def test_g_discovery_without_a_root_finds_nothing_and_opens_nothing(agents, monkeypatch):
    seen = []
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: seen.append(a) or real(*a, **k))
    assert agents.discover_agents() == {}
    assert seen == []


def test_g_the_agents_list_shows_each_seat_with_its_reason_when_unavailable(
        agents, tmp_path, monkeypatch):
    root, me, peers = _own_world(tmp_path, monkeypatch)
    os.mkdir(os.path.join(root, "Bad Name"))
    agents.configure_agents_from_args(_args(root=root))
    by = {e["name"]: e for e in agents.get_agents_meta()}
    assert by["zed"]["available"] is True and by["zed"]["current_node_count"] == 6
    assert by["zed"]["view"] == "narrow" and by["zed"]["built_at"]
    assert by["zed"]["stale"] is False and by["zed"]["future"] is False
    bad = by["Bad Name"]
    assert bad["available"] is False and bad["error"] == "unavailable: name"
    assert bad["current_node_count"] == 0


def test_g_every_seat_is_listed_with_the_reason_when_the_root_itself_is_refused(
        agents, tmp_path, monkeypatch):
    root, me, peers = _own_world(tmp_path, monkeypatch)
    agents.configure_agents_from_args(_args(root=root))
    os.chmod(root, 0o777)  # replaced or loosened after startup
    agents._AGENT_CACHE_TS = 0.0
    metas = agents.get_agents_meta()
    assert metas, "the own seat is still listed"
    assert all(e["available"] is False or e["name"] == "sol" for e in metas)
    assert any("root_writable" in (e.get("error") or "") for e in metas)


# --- O: the own seat and its labels ---------------------------------------------------------


def test_o_the_own_seat_reads_its_own_view_other_seats_their_shared_file(
        agents, sr, tmp_path, monkeypatch):
    root, me, peers = _own_world(tmp_path, monkeypatch, own=True)
    agents.configure_agents_from_args(_args(root=root))
    with agents.resolve_snapshot("sol") as r:
        assert r.snapshot.view == "own" and r.notes == [] and r.own_refusal is None
    with agents.resolve_snapshot("zed") as r:
        assert r.snapshot.view == "narrow"


def test_o_an_own_view_present_but_refused_is_named_and_the_shared_view_is_labelled(
        agents, sr, tmp_path, monkeypatch):
    root, me, peers = _own_world(tmp_path, monkeypatch, own=True)
    os.chmod(me.own, 0o644)
    agents.configure_agents_from_args(_args(root=root))
    with agents.resolve_snapshot("sol") as r:
        assert r.own_refusal is not None and r.own_refusal.reason == "own_file_mode"
        assert r.snapshot.view == "narrow"  # the shared file, shown...
        text = " ".join(r.notes)
        assert "in place of the refused own view" in text and "own_file_mode" in text


def test_o_an_own_view_present_but_refused_with_no_shared_file_is_unavailable_with_the_reason(
        agents, sr, tmp_path, monkeypatch):
    root = fx.make_root(tmp_path)
    me = fx.seed_seat(tmp_path, root, "sol", view=None, own=True)
    monkeypatch.setenv("ENGRAM_HOME", str(me.home))
    os.chmod(me.own, 0o644)
    agents.configure_agents_from_args(_args(root=root))
    with agents.resolve_snapshot("sol") as r:
        assert r.snapshot is None and "own_file_mode" in r.reason


OFF_CASES = [
    ({"snapshot_publish": {"enabled": False}}, "off_enabled_false", "snapshot_publish.enabled"),
    ({"snapshot_publish": {"enabled": True, "own_view": False, "dir": "/x", "reader_group": "g"}},
     "off_own_view_false", "snapshot_publish.own_view"),
    ({"snapshot_publish": "not an object"}, "off_config_invalid", "config"),
]


@pytest.mark.parametrize("cfg,state,setting", OFF_CASES)
def test_o_the_own_view_switched_off_says_why_in_words_naming_the_setting(
        agents, sr, tmp_path, monkeypatch, cfg, state, setting):
    root = fx.make_root(tmp_path)
    me = fx.seed_seat(tmp_path, root, "sol", view="narrow", own=False, config=cfg)
    monkeypatch.setenv("ENGRAM_HOME", str(me.home))
    assert views.plan_from_home(me.home).own_state == state
    agents.configure_agents_from_args(_args(root=root))
    with agents.resolve_snapshot("sol") as r:
        assert r.own_refusal is None
        assert r.snapshot.view == "narrow"  # the shared view, no error, no empty graph
        text = " ".join(r.notes)
        assert "does not publish its own view" in text and setting in text
        assert "in place of the refused" not in text  # off is not a refusal


def test_o_off_non_local_fs_and_isolation_refused_name_their_off_reason(
        agents, sr, tmp_path, monkeypatch):
    plan = views.PublishPlan(False, None, "off_non_local_fs",
                             "non_local_fs: /h is on filesystem type 'nfs'; set "
                             "snapshot_publish.own_view to true to publish the own view anyway")
    plan2 = views.PublishPlan(False, None, "off_isolation_refused",
                              "own_not_isolated: dir is shared", None)
    for p in (plan, plan2):
        msg = sr.own_off_message(p)
        assert "does not publish its own view" in msg and p.off_reason in msg


def test_o_no_usable_own_view_and_not_off_is_not_published_yet_not_an_error(
        agents, sr, tmp_path, monkeypatch):
    root, me, peers = _own_world(tmp_path, monkeypatch, own=False)
    os.chmod(me.home, 0o755)
    agents.configure_agents_from_args(_args(root=root))
    with agents.resolve_snapshot("sol") as r:
        assert r.own_refusal is None and r.snapshot.view == "narrow"


def test_o_another_seats_own_file_and_home_are_never_touched(agents, sr, tmp_path, monkeypatch):
    root, me, peers = _own_world(tmp_path, monkeypatch, own=True)
    zed = peers[0]
    fx.publish_own(zed.home, zed.conn)
    seen_files = []
    real_open = builtins.open
    real_sqlite = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: seen_files.append(str(a[0])) or real_sqlite(*a, **k))
    agents.configure_agents_from_args(_args(root=root))
    with agents.resolve_snapshot("zed"):
        pass
    agents.get_agents_meta()
    assert not any(str(zed.home) in s for s in seen_files)


# --- P: the pages, by view -------------------------------------------------------------------


PAGE_TABLE = {
    # page: {view: supported?}
    "agents": {"own": True, "full": True, "narrow": True},
    "health": {"own": True, "full": True, "narrow": True},
    "health_v2": {"own": True, "full": True, "narrow": True},
    "calibration": {"own": True, "full": True, "narrow": True},
    "graph": {"own": True, "full": True, "narrow": False},
    "search": {"own": True, "full": True, "narrow": False},
    "moments": {"own": True, "full": False, "narrow": False},
    "stats": {"own": True, "full": True, "narrow": True},
}


@pytest.mark.parametrize("page", sorted(PAGE_TABLE))
@pytest.mark.parametrize("view", ["own", "full", "narrow"])
def test_p_the_page_table_by_view_is_amendment_2s(sr, page, view):
    msg = sr.not_available(page, view)
    if PAGE_TABLE[page][view]:
        assert msg is None
    else:
        assert msg == {
            ("graph", "narrow"): "not available from a narrow snapshot",
            ("search", "narrow"): "not available from a narrow snapshot",
            ("moments", "narrow"): "not available from a narrow snapshot",
            ("moments", "full"): "not available in a shared view",
        }[(page, view)]


_COUNTER = iter(range(10_000))


def _snap(sr, tmp_path, monkeypatch, view):
    base = tmp_path / f"{view}-{next(_COUNTER)}"
    base.mkdir()
    root = fx.make_root(base)
    if view == "own":
        me = fx.seed_seat(base, root, "sol", view=None, own=True)
        return sr.open_own(me.home)
    fx.seed_seat(base, root, "sol", view=view)
    return sr.open_shared(root, "sol")


@pytest.mark.parametrize("view", ["own", "full", "narrow"])
def test_p_health_renders_from_each_view_with_the_same_numbers(sr, tmp_path, monkeypatch, view):
    from viz.data import health as H
    with _snap(sr, tmp_path, monkeypatch, view) as snap:
        d = H.get_health_data(snap)
    assert "error" not in d, d
    assert d["total_current"] == 6 and d["total_nodes"] == 6
    assert sum(v["total"] for v in d["node_counts"].values()) == 6
    assert d["edge_counts"] == {"supported_by": 5} and d["total_edges"] == 5
    assert d["stale"] == 1 and d["tainted"] == 0 and d["orphans"] == 0
    assert d["edit_by_day"] and d["health_trend"] and d["health_trend"][-1]["health_score"] == 71.0
    assert d["snapshot"]["view"] == view and d["snapshot"]["built_at"]
    assert "stale" in d["snapshot"] and "future" in d["snapshot"]
    assert "knowledge.db" not in str(d)


def test_p_health_embedding_pct_is_not_carried_in_the_full_view(sr, tmp_path, monkeypatch):
    from viz.data import health as H
    with _snap(sr, tmp_path, monkeypatch, "full") as snap:
        d = H.get_health_data(snap)
    assert d["embedding_pct"] is None


@pytest.mark.parametrize("view", ["own", "full", "narrow"])
def test_p_calibration_renders_from_each_view(sr, tmp_path, monkeypatch, view):
    from viz.data import calibration as C
    with _snap(sr, tmp_path, monkeypatch, view) as snap:
        d = C.get_calibration_data(snap)
    assert "error" not in d, d
    for key in ("corpus", "this_turn", "rolling_7", "drift_by_type"):
        assert key in d
    assert d["corpus"]["by_type"]["derivation"]["n"] == 1
    assert d["snapshot"]["view"] == view


def test_p_calibration_numbers_agree_across_the_views_of_one_store(sr, tmp_path, monkeypatch):
    from viz.data import calibration as C
    root = fx.make_root(tmp_path)
    me = fx.seed_seat(tmp_path, root, "sol", view="narrow", own=True)
    with sr.open_own(me.home) as own, sr.open_shared(root, "sol") as narrow:
        a = C.get_calibration_data(own)["corpus"]["by_type"]
        b = C.get_calibration_data(narrow)["corpus"]["by_type"]
    assert {k: v["n"] for k, v in a.items()} == {k: v["n"] for k, v in b.items()}


def test_p_graph_from_a_narrow_snapshot_is_not_available_and_reads_nothing(
        sr, tmp_path, monkeypatch):
    from viz.data import graph as G, moments as M
    with _snap(sr, tmp_path, monkeypatch, "narrow") as snap:
        seen = []
        snap.conn.set_trace_callback(seen.append)
        g = G.get_graph_index(snap)
        s = G.search_nodes(snap, "claim")
        n = G.get_node(snap, "n000")
        m = M.load_moments(snap)
        hm = M.has_moments(snap)
    assert g["nodes"] == [] and g["unavailable"] == "not available from a narrow snapshot"
    assert s["results"] == [] and s["unavailable"] == "not available from a narrow snapshot"
    assert n is None or n.get("unavailable")
    assert m["groups"] == [] and m["unavailable"] == "not available from a narrow snapshot"
    assert hm is False
    assert seen == []  # no statement at all after the open's own meta check


def test_p_graph_from_the_own_view_renders_every_field(sr, tmp_path, monkeypatch):
    from viz.data import graph as G
    with _snap(sr, tmp_path, monkeypatch, "own") as snap:
        g = G.get_graph_index(snap)
        node = G.get_node(snap, "n000")
        s = G.search_nodes(snap, "claim number 3")
    assert len(g["nodes"]) == 6 and len(g["edges"]) == 5
    assert node["claim"] == "claim number 0" and node["quoted_text"] == "quote 0"
    assert [r["id"] for r in s["results"]] == ["n003"]
    assert "unavailable" not in g


def test_p_graph_from_the_full_view_says_not_in_a_shared_view_never_empty(
        sr, tmp_path, monkeypatch):
    from viz.data import graph as G
    with _snap(sr, tmp_path, monkeypatch, "full") as snap:
        g = G.get_graph_index(snap)
        node = G.get_node(snap, "n000")
        s = G.search_nodes(snap, "claim number 3")
    assert len(g["nodes"]) == 6 and len(g["edges"]) == 5
    assert node["claim"] == "claim number 0"
    for field in ("quoted_text", "interpretation", "content_snippet", "logical_chain",
                  "recall_summary", "recall_keywords", "source_url", "metadata"):
        assert node[field] == "not in a shared view", field
    assert [r["id"] for r in s["results"]] == ["n003"]


def test_p_moments_from_the_own_view_render_and_from_a_full_view_are_not_available(
        sr, tmp_path, monkeypatch):
    from viz.data import moments as M
    with _snap(sr, tmp_path, monkeypatch, "full") as snap:
        m = M.load_moments(snap)
        assert M.has_moments(snap) is False
    assert m["groups"] == [] and m["unavailable"] == "not available in a shared view"
    with _snap(sr, tmp_path, monkeypatch, "own") as snap:
        m = M.load_moments(snap)
        assert isinstance(m["groups"], list) and "unavailable" not in m


def test_p_the_agents_list_count_comes_from_the_file_for_every_view(sr, tmp_path, monkeypatch):
    from viz import agents as A
    for view in ("own", "full", "narrow"):
        with _snap(sr, tmp_path, monkeypatch, view) as snap:
            assert A.node_count(snap) == 6


# --- S: stats ---------------------------------------------------------------------------------


def test_s_a_file_without_the_5b_tables_says_not_available_from_this_snapshot(
        sr, tmp_path, monkeypatch):
    """A narrow 2 file (which the reader still accepts) has no stats tables."""
    from viz.data import stats as S
    root = fx.make_root(tmp_path)
    fx.seed_seat(tmp_path, root, "sol", view="narrow")
    c = sqlite3.connect(os.path.join(root, "sol", "latest.db"))
    c.execute("DROP TABLE stats_state")
    c.commit()
    c.close()
    with sr.open_shared(root, "sol") as snap:
        d = S.get_stats_data(snap)
    assert d["empty"] is True and d["reason"] == "not available from this snapshot"


def test_s_a_stats_state_that_names_no_index_is_shown_in_words(sr, tmp_path, monkeypatch):
    """The fixture publishes through the real writer; a seat with no logs/index.db gets the
    state `no_index` and the page says why in words."""
    from viz.data import stats as S
    root = fx.make_root(tmp_path)
    fx.seed_seat(tmp_path, root, "sol", view="narrow")
    with sr.open_shared(root, "sol") as snap:
        d = S.get_stats_data(snap)
    assert d["empty"] is True
    assert "no_index" in d["reason"] and "index" in d["reason"].replace("no_index", "")


def test_s_the_stats_page_never_opens_a_logs_index_db(agents, sr, tmp_path, monkeypatch):
    from viz.data import stats as S
    root, me, peers = _own_world(tmp_path, monkeypatch, own=True)
    for h in [me.home, peers[0].home]:
        (h / "logs").mkdir(exist_ok=True)
        (h / "logs" / "index.db").write_bytes(b"x")
    seen = []
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: seen.append(str(a[0])) or real(*a, **k))
    real_open = builtins.open
    opened = []

    def spy_open(f, *a, **k):
        opened.append(str(f))
        return real_open(f, *a, **k)

    monkeypatch.setattr(builtins, "open", spy_open)
    agents.configure_agents_from_args(_args(root=root))
    for name in ("sol", "zed"):
        with agents.resolve_snapshot(name) as r:
            S.get_stats_data(r.snapshot)
    assert not any("index.db" in s for s in seen + opened), (seen, opened)


def test_s_the_stats_module_has_no_log_index_resolver_left(sr):
    from viz.data import stats as S
    assert not hasattr(S, "_resolve_logs_index")


# --- C: config isolation ---------------------------------------------------------------------


def test_c_another_seats_config_json_is_never_opened(agents, sr, tmp_path, monkeypatch):
    from viz.data import config as K, health_v2 as HV
    root, me, peers = _own_world(tmp_path, monkeypatch, own=True)
    zed = peers[0]
    (Path(root) / "zed" / "config.json").write_text('{"memory": {"tier2_max_nodes": 77}}')  # a decoy
    agents.configure_agents_from_args(_args(root=root))
    opened = []
    real_open = builtins.open
    real_io = io.open

    def spy(f, *a, **k):
        opened.append(str(f))
        return real_open(f, *a, **k)

    monkeypatch.setattr(builtins, "open", spy)
    monkeypatch.setattr(io, "open", spy)
    cfg = K.get_config_data("zed")
    meta = K._resolve_agent_config("zed")
    w = K.write_config_key("zed", "memory.tier2_max_nodes", 123)
    HV.get_health_v2_data("zed")
    HV.get_health_v2_live_data("zed")
    HV.get_health_v2_series("zed")
    with agents.resolve_snapshot("zed") as r:
        from viz.data import health as H
        H.get_health_data(r.snapshot)
    mine = str(me.home / "config.json")
    assert not any(str(zed.home) in p for p in opened), opened
    assert not any(p.endswith("config.json") and p != mine for p in opened), opened
    assert cfg["annotated"] is None and "not available from a snapshot" in cfg["error"]
    assert w["ok"] is False and "not available from a snapshot" in w["error"]
    assert meta["tier2_max_nodes"] == 10000 and meta["decay_base"] == 1.014
    assert "default" in meta["source"] and "not that seat's" in meta["source"]


def test_c_the_own_seats_config_comes_from_the_resolver_home_and_a_write_goes_there_only(
        agents, sr, tmp_path, monkeypatch):
    from viz.data import config as K
    root, me, peers = _own_world(tmp_path, monkeypatch, own=True)
    agents.configure_agents_from_args(_args(root=root))
    cfg = K.get_config_data("sol")
    assert cfg["config_path"] == str(me.home / "config.json") and cfg.get("annotated")
    meta = K._resolve_agent_config("sol")
    assert meta["source"] == "config"
    before = (peers[0].home / "config.json").read_bytes()
    w = K.write_config_key("sol", "memory.tier2_max_nodes", 2222)
    assert w["ok"] is True, w
    assert (peers[0].home / "config.json").read_bytes() == before
    assert '"tier2_max_nodes": 2222' in (me.home / "config.json").read_text()


def test_c_no_site_derives_a_home_from_a_db_path_any_more(sr):
    import inspect
    from viz.data import config as K, health as H, health_v2 as HV, stats as S
    for mod in (K, H, HV, S):
        src = inspect.getsource(mod)
        assert "dirname(os.path.abspath(db_path))" not in src
        assert 'agent_meta.get("db"' not in src and "info[\"db\"]" not in src


# --- H: health v2 -------------------------------------------------------------------------------


def test_h_health_v2_for_a_seat_that_is_not_the_own_seat_is_not_available_from_a_snapshot(
        agents, sr, tmp_path, monkeypatch):
    from viz.data import health_v2 as HV
    root, me, peers = _own_world(tmp_path, monkeypatch, own=True)
    agents.configure_agents_from_args(_args(root=root))
    d = HV.get_health_v2_data("zed")
    assert d["has_snapshot"] is False and "not available from a snapshot" in d["reason"]
    # the live score is the one health-v2 page a shared seat IS served, from its own file
    d = HV.get_health_v2_live_data("zed")
    assert d["available"] is True and d["live"] is False and d["as_of"] and d["source"] == "snapshot"
    d = HV.get_health_v2_series("zed")
    assert "not available from a snapshot" in str(d)


def test_h_the_live_score_never_opens_a_live_store(agents, sr, tmp_path, monkeypatch):
    from viz.data import health_v2 as HV
    root, me, peers = _own_world(tmp_path, monkeypatch, own=True)
    agents.configure_agents_from_args(_args(root=root))
    seen = []
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: seen.append(str(a[0])) or real(*a, **k))
    d = HV.get_health_v2_live_data("sol")
    assert not any("knowledge.db" in s for s in seen)
    assert d["live"] is False and d["source"] == "snapshot" and "not live" in d["reason"]


# --- W: workbench ------------------------------------------------------------------------------


def test_w_the_workbench_takes_the_same_flags_and_refuses_db_the_same_way(
        agents, tmp_path, capsys, monkeypatch):
    from viz import workbench
    monkeypatch.setattr(workbench, "HTTPServer", _NoServer)
    monkeypatch.setattr(sys, "argv", ["viz_workbench", "--db", str(tmp_path / "knowledge.db")])
    with pytest.raises(SystemExit) as ei:
        workbench.main()
    assert ei.value.code == 2
    err = capsys.readouterr().err
    assert "--db" in err and "--snapshot-root" in err


@pytest.mark.parametrize("module", ["server", "workbench"])
def test_w_both_entry_points_accept_snapshot_root_and_print_the_snapshot_not_a_db(
        agents, tmp_path, capsys, monkeypatch, module):
    import importlib
    from unittest import mock
    mod = importlib.import_module(f"viz.{module}")
    root, me, peers = _own_world(tmp_path, monkeypatch, own=True)
    monkeypatch.setattr(sys, "argv", ["x", "--snapshot-root", root, "--port", "0"])
    attr = "ThreadingHTTPServer" if module == "server" else "HTTPServer"
    with mock.patch.object(mod, attr) as srv:
        srv.return_value.serve_forever.side_effect = KeyboardInterrupt
        mod.main()
    out = capsys.readouterr().out
    assert os.path.join(root, "zed", "latest.db") in out
    assert "knowledge.db" not in out


# --- L: the launch lines and the records ------------------------------------------------------


def test_l_no_launch_line_in_the_repo_still_passes_db_to_viz():
    import re
    repo = Path(__file__).resolve().parent.parent
    pat = re.compile(r"viz[./_](?:server|workbench)[^\n]*--db\b")
    skip = {"test_viz_registry_pages_5100s4.py"}
    bad = []
    for sub in ("src", "tools", "deploy", "docs", "README.md", "README-AGENT.md", "USER_GUIDE.md"):
        p = repo / sub
        files = [p] if p.is_file() else [f for f in p.rglob("*") if f.is_file()
                                            and f.suffix in (".py", ".md", ".sh", ".service", ".plist", ".json", ".txt", ".yml")]
        for f in files:
            if f.name in skip or "CHANGELOG" in f.name or "upgrade" in f.name.lower():
                continue
            try:
                text = f.read_text(errors="ignore")
            except OSError:
                continue
            for line in text.splitlines():
                if pat.search(line) and "refus" not in line.lower() and "no longer" not in line.lower():
                    bad.append(f"{f.relative_to(repo)}: {line.strip()[:100]}")
    assert not bad, bad
