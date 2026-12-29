"""Contract tests for #5501: memory.tier2_max_nodes keeps one job.

The setting sets the anchor that normalises importance in the ranking; it limits nothing.
Every cell runs on a graph under the setting's value and, where it applies, on one over it.

  C1  search and hints: ids, order and composite score are those of the code before the change,
      and no reply or tool text says below_tier_floor
  C2  checkpoint (reply and log line), reflect (full and slim) and diagnose report one
      searchable count, the number of current notes search can reach
  C3  two values of the setting on one graph: counts, reflect lists and /api/meta are identical;
      over the limit the anchor differs
  C4  importance_anchor: smallest positive importance under the limit, the Nth note's over it,
      1.0 on an empty graph; stats and diagnose agree
  C5  a new history row has no recall_set_continuity and has count_basis; the row directly
      before it loses its stored id list and nothing else
  C6  reflect's same-source list is ordered by the source's highest importance, then by id
  C7  the anchor function is called from the ranking and from engram_stats only

The PINNED_* rows of C1 were recorded by running these fixtures on the code before the change
(commit c0f9ead21).
"""

from __future__ import annotations

import ast
import atexit
import importlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
from conftest import fresh_module  # noqa: E402

import engram_core  # noqa: E402,F401
import engram_query  # noqa: E402

TEST_DIR = tempfile.mkdtemp(prefix="engram_test_limit_anchor_5501_")
atexit.register(lambda: shutil.rmtree(TEST_DIR, ignore_errors=True))

SRC = Path(__file__).resolve().parent.parent / "src" / "engram"
_NOW = "2026-01-01T00:00:00"
QUERY = "lantern quartz harbor"
UNDER, OVER = 10000, 5  # the fixture graph holds 26 searchable notes


class _Embedder:
    """is_available()=True; every text embeds to the first axis of 3 dimensions."""

    def is_available(self):
        return True

    def embed(self, text, model_name):
        return [1.0, 0.0, 0.0]

    @staticmethod
    def cosine_similarity(a, b):
        dot = sum(x * y for x, y in zip(a, b))
        na = sum(x * x for x in a) ** 0.5
        nb = sum(x * x for x in b) ** 0.5
        return 0.0 if na == 0 or nb == 0 else dot / (na * nb)


def _set_limit(core, max_nodes):
    Path(core.CONFIG_PATH).write_text(
        json.dumps({"memory": {"decay_base": 1.014, "current_turn": 0, "tier2_max_nodes": max_nodes}}),
        encoding="utf-8",
    )


def _fresh(max_nodes):
    """A clean store with `tier2_max_nodes` in its config.json; return (server, core)."""
    if os.path.exists(TEST_DIR):
        shutil.rmtree(TEST_DIR)
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    fresh_module(engram_query)
    server = importlib.import_module("server")
    core = sys.modules["engram_core"]
    server._configure_paths(TEST_DIR)
    server._ensure_data_dir()
    _set_limit(core, max_nodes)
    core._embedder = _Embedder()
    return server, core


def _insert(conn, nid, claim, importance, *, ntype="observation_factual", vector=None,
            confidence=0.85, evidence_id=None, current=1):
    conn.execute(
        "INSERT INTO nodes (id, type, claim, created_at, is_current, status, confidence, "
        "importance_score, utility_score, quote_type, evidence_id, embedding, metadata) "
        "VALUES (?,?,?,?,?,NULL,?,?,0.0,?,?,?,?)",
        (nid, ntype, claim, _NOW, current, confidence, importance, "hard_data", evidence_id,
         None if vector is None else json.dumps(vector), "{}"),
    )


def _graph(core):
    """26 searchable current notes, one zero-importance, plus evidence and a superseded note."""
    conn = core._get_db()
    _insert(conn, "n_key_a", "lantern quartz harbor lantern quartz", 4.0, vector=[0.98, 0.2, 0.0])
    _insert(conn, "n_key_b", "lantern quartz harbor beacon at night", 0.3, vector=[0.88, 0.48, 0.0])
    _insert(conn, "n_key_c", "quartz harbor ledger of the old port", 2.0, vector=[0.62, 0.0, 0.78])
    _insert(conn, "n_key_d", "lantern festival by the river", 1.0, vector=[0.54, 0.84, 0.0])
    _insert(conn, "n_mean_a", "a lamp of clear crystal at the quay", 3.0, vector=[0.95, 0.0, 0.3])
    _insert(conn, "n_zero", "lantern quartz harbor with no weight", 0.0, vector=[0.7, 0.7, 0.0])
    _insert(conn, "n_def", "harbor lantern: the light at a port entrance", 1.5,
            ntype="definition", vector=[0.92, 0.39, 0.0], confidence=None)
    for i in range(12):
        _insert(conn, f"n_other_{i:02d}", f"unrelated kitchen recipe number {i}", 1.0 + i / 10)
    _insert(conn, "n_old_dv", "an old weakly grounded conclusion", 0.6, ntype="derivation", confidence=0.3)
    # three sources; the highest importance among a source's notes runs against id order
    for ev, pair in (("ev_1", (0.5, 0.4)), ("ev_2", (1.2, 0.2)), ("ev_3", (3.5, 0.25))):
        _insert(conn, ev, f"source {ev}", 0.05, ntype="evidence", confidence=None)
        for i, importance in enumerate(pair):
            _insert(conn, f"n_{ev}_{i}", f"reading {i} of {ev}", importance, evidence_id=ev)
    _insert(conn, "n_gone", "lantern quartz harbor superseded", 0.01, current=0)
    conn.commit()
    conn.close()


def _built(max_nodes):
    server, core = _fresh(max_nodes)
    _graph(core)
    return server, core


def _searchable(core):
    conn = core._get_db()
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM nodes WHERE is_current = 1 AND type != 'evidence'").fetchone()[0]
    finally:
        conn.close()


def _total_current(core):
    conn = core._get_db()
    try:
        return conn.execute("SELECT COUNT(*) FROM nodes WHERE is_current = 1").fetchone()[0]
    finally:
        conn.close()


def _checkpoint(server, tool="engram_checkpoint"):
    reply = json.loads(getattr(server, tool)(payload_json=json.dumps({"message": "t"})))
    assert "error" not in reply, reply
    return reply


def _reflect(server, monkeypatch):
    """(full report, the slim reply)."""
    lifecycle = sys.modules["engram_lifecycle"]
    full = {}
    slim = lifecycle._slim_reflect_briefing

    def spy(report):
        full.update(report)
        return slim(report)

    monkeypatch.setattr(lifecycle, "_slim_reflect_briefing", spy)
    reply = json.loads(lifecycle._reflect_impl(5))
    monkeypatch.setattr(lifecycle, "_slim_reflect_briefing", slim)
    return full, reply


# ── C1 ──────────────────────────────────────────────────────────────────────

def _hint_rows(server):
    reply = json.loads(server._query_mod._surface_impl(query=QUERY, top_k=10, semantic=True))
    return [(m["id"], m["signals"]["composite_score"]) for m in reply["matched_meta"]], reply


def _search_rows(server, core):
    conn = core._get_db()
    try:
        found = server._query_mod._search_nodes(conn, QUERY)
    finally:
        conn.close()
    return [(n["id"], n["composite_score"]) for n in found["results"]]


def _assert_rows(got, pinned):
    assert [i for i, _ in got] == [i for i, _ in pinned], got
    for (nid, score), (_, want) in zip(got, pinned):
        if want is None:
            assert score is None, nid
        else:
            assert score == pytest.approx(want, rel=1e-9), nid


_UNDER_ROWS = [("n_key_a", 1.1), ("n_mean_a", 1.02512), ("n_zero", 1.0), ("n_key_b", 1.0075),
               ("n_key_c", 0.65331), ("n_key_d", 0.5543199999999999), ("n_def", None)]
_OVER_ROWS = [("n_key_a", 1.01), ("n_zero", 1.0), ("n_key_b", 1.00075), ("n_mean_a", 0.960752),
              ("n_key_c", 0.625311), ("n_key_d", 0.542152), ("n_def", None)]
PINNED = {UNDER: {"search": _UNDER_ROWS, "hints": _UNDER_ROWS},
          OVER: {"search": _OVER_ROWS, "hints": _OVER_ROWS}}


@pytest.mark.parametrize("limit", [UNDER, OVER], ids=["under", "over"])
def test_c1_search_and_hints_rank_as_before(limit):
    server, core = _built(limit)
    _assert_rows(_search_rows(server, core), PINNED[limit]["search"])
    _assert_rows(_hint_rows(server)[0], PINNED[limit]["hints"])


@pytest.mark.parametrize("limit", [UNDER, OVER], ids=["under", "over"])
def test_c1_no_reply_and_no_tool_text_says_below_tier_floor(limit):
    server, _core = _built(limit)
    _rows, hints = _hint_rows(server)
    assert "below_tier_floor" not in json.dumps(hints)
    for extra in ({}, {"summary_top_k": 0}, {"return_debug": True}):
        payload = {"query": QUERY, "refresh_recall": False, **extra}
        reply = server.engram_query(payload_json=json.dumps(payload))
        assert "n_key_b" in reply, reply  # premise: a note under the anchor over the limit is returned
        assert "below_tier_floor" not in reply, reply
    assert "below_tier_floor" not in server.engram_query.__doc__


# ── C2 ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("limit", [UNDER, OVER], ids=["under", "over"])
def test_c2_checkpoint_counts_every_searchable_note(limit):
    server, core = _built(limit)
    want = {"searchable": _searchable(core), "total_current": _total_current(core), "decay_base": 1.014}
    assert want["searchable"] == 26, want
    for tool in ("engram_checkpoint", "engram_advance_turn"):
        reply = _checkpoint(server, tool)
        assert reply["memory_counts"] == want, reply
        assert "memory_tiers" not in reply
    log = Path(core.LOG_PATH).read_text(encoding="utf-8")
    line = f"**Memory:** searchable={want['searchable']}, total={want['total_current']}\n"
    assert log.count(line) == 2, log
    assert "queryable" not in log and "Memory tiers" not in log


@pytest.mark.parametrize("limit", [UNDER, OVER], ids=["under", "over"])
def test_c2_reflect_counts_every_searchable_note(monkeypatch, limit):
    server, core = _built(limit)
    want = {"searchable": _searchable(core), "total_current": _total_current(core), "current_turn": 0}
    full, slim = _reflect(server, monkeypatch)
    for report in (full, slim):
        assert report["memory_counts"] == want, report.get("memory_counts")
        assert "memory_tiers" not in report


@pytest.mark.parametrize("limit", [UNDER, OVER], ids=["under", "over"])
def test_c2_diagnose_counts_every_searchable_note(limit):
    server, core = _built(limit)
    memory = json.loads(server.engram_diagnose())["memory"]
    assert memory["counts"] == {"searchable": _searchable(core), "total_current": _total_current(core)}
    assert "tiers" not in memory


# ── C3 ──────────────────────────────────────────────────────────────────────

def _view(server, core, monkeypatch):
    """(everything that must not depend on the setting, the anchor)."""
    from viz import agents as viz_agents
    from viz.data import config as viz_config_data

    diagnosed = json.loads(server.engram_diagnose())["memory"]
    anchor = diagnosed.pop("importance_anchor")
    full, slim = _reflect(server, monkeypatch)
    lists = {k: v for k, v in full.items() if isinstance(v, list) and k != "recommended_actions"}
    saved, home = viz_agents.AGENTS, os.environ.get("ENGRAM_HOME")
    try:
        os.environ["ENGRAM_HOME"] = TEST_DIR
        viz_agents.AGENTS = {"me": viz_agents._entry("me", label="Me", own=True)}
        meta = viz_config_data._resolve_agent_config("me")
    finally:
        viz_agents.AGENTS = saved
        if home is None:
            os.environ.pop("ENGRAM_HOME", None)
        else:
            os.environ["ENGRAM_HOME"] = home
    stats = json.loads(server.engram_stats(json.dumps({"sections": ["memory"]})))["memory"]
    stats.pop("importance_anchor")
    checkpoint = _checkpoint(server)["memory_counts"]
    return {"diagnose": diagnosed["counts"], "reflect": full["memory_counts"], "lists": lists,
            "meta": meta, "stats": stats, "checkpoint": checkpoint}, anchor


@pytest.mark.parametrize("values", [(10000, 5000), (OVER, 10), (OVER, 10000)],
                         ids=["under", "over", "over-and-under"])
def test_c3_the_setting_changes_the_anchor_and_nothing_else(monkeypatch, values):
    server, core = _built(values[0])
    first, anchor_first = _view(server, core, monkeypatch)
    _set_limit(core, values[1])
    second, anchor_second = _view(server, core, monkeypatch)
    assert first["meta"]["source"] == "config", first["meta"]  # premise: the own config was read
    assert "tier2_max_nodes" not in first["meta"], first["meta"]
    for key in first:
        assert first[key] == second[key], key
    if min(values) < 26:
        assert anchor_first != anchor_second, (anchor_first, anchor_second)
    else:
        assert anchor_first == anchor_second


# ── C4 ──────────────────────────────────────────────────────────────────────

def _anchors(server):
    stats = json.loads(server.engram_stats(json.dumps({"sections": ["memory"]})))["memory"]
    diagnosed = json.loads(server.engram_diagnose())["memory"]
    for memory in (stats, diagnosed):
        assert "tier2_threshold" not in json.dumps(memory), memory
    return stats["importance_anchor"], diagnosed["importance_anchor"]


def _weights(core):
    conn = core._get_db()
    try:
        return sorted((r[0] for r in conn.execute(
            "SELECT importance_score FROM nodes WHERE is_current = 1 AND type != 'evidence'")), reverse=True)
    finally:
        conn.close()


def test_c4_under_the_limit_the_anchor_is_the_smallest_positive_importance():
    server, core = _built(UNDER)
    stats, diagnosed = _anchors(server)
    assert stats == min(w for w in _weights(core) if w > 0) == 0.2
    assert diagnosed == round(stats, 4)


def test_c4_over_the_limit_the_anchor_is_the_nth_importance():
    server, core = _built(OVER)
    stats, diagnosed = _anchors(server)
    assert stats == _weights(core)[OVER - 1] == 2.0
    assert diagnosed == round(stats, 4)


def test_c4_an_empty_score_at_the_nth_place_counts_as_no_cutoff():
    server, core = _fresh(2)
    conn = core._get_db()
    for i, importance in enumerate((2.0, None, None)):
        _insert(conn, f"n_{i}", f"note {i}", importance)
    conn.commit()
    conn.close()
    assert _anchors(server) == (2.0, 2.0)


# json.dumps writes inf and nan as Infinity and NaN, which the config reader accepts.
@pytest.mark.parametrize("limit", [10000.5, 1e19, float("inf"), float("nan"), 10**19],
                         ids=["fraction", "1e19", "inf", "nan", "int-1e19"])
def test_c4_an_odd_number_under_the_limit_leaves_the_anchor_alone(limit):
    server, _core = _built(limit)
    assert _anchors(server) == (0.2, 0.2)


def test_c4_a_fraction_over_the_limit_acts_as_its_whole_part():
    server, core = _built(2.5)
    stats, diagnosed = _anchors(server)
    assert stats == diagnosed == _weights(core)[1]


def test_c4_engram_query_answers_under_a_setting_too_large_for_sqlite():
    server, _core = _built(1e19)
    reply = server.engram_query(payload_json=json.dumps({"query": QUERY, "refresh_recall": False}))
    assert "n_key_a" in reply, reply


@pytest.mark.parametrize("limit", [UNDER, OVER], ids=["under", "over"])
def test_c4_on_an_empty_graph_the_anchor_is_one(limit):
    server, _core = _fresh(limit)
    assert _anchors(server) == (1.0, 1.0)


# ── C5 ──────────────────────────────────────────────────────────────────────

def _old_metrics(jaccard):
    return {"health_score": 71, "structure": {"total_current": 3},
            "recall_set_continuity": {"checkpoint_mode": "nap", "tier2_ids": ["a", "b"], "set_size": 2,
                                      "jaccard": jaccard, "reason": None}}


def _add_row(core, text):
    conn = core._get_db()
    cur = conn.execute(
        "INSERT INTO diagnostic_history (timestamp, turn, checkpoint_mode, metrics) VALUES (?, 0, 'nap', ?)",
        (_NOW, text))
    conn.commit()
    conn.close()
    return cur.lastrowid


def _rows(core):
    conn = core._get_db()
    try:
        return {r[0]: r[1] for r in conn.execute("SELECT id, metrics FROM diagnostic_history ORDER BY id")}
    finally:
        conn.close()


TOOLS = ["engram_checkpoint", "engram_advance_turn"]


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("limit", [UNDER, OVER], ids=["under", "over"])
def test_c5_a_new_row_has_count_basis_and_no_continuity(limit, tool):
    server, core = _built(limit)
    reply = _checkpoint(server, tool)
    assert reply["diagnostic_snapshot"]["stored"] is True, reply
    assert "recall_set_continuity" not in reply["diagnostic_snapshot"]
    (metrics,) = [json.loads(t) for t in _rows(core).values()]
    assert metrics["count_basis"] == "all_searchable"
    assert "recall_set_continuity" not in metrics


@pytest.mark.parametrize("tool", TOOLS)
def test_c5_only_the_row_directly_before_loses_its_id_list(tool):
    server, core = _built(UNDER)
    older = _add_row(core, json.dumps(_old_metrics(0.9)))
    before = _add_row(core, json.dumps(_old_metrics(0.5)))
    assert _checkpoint(server, tool)["diagnostic_snapshot"]["stored"] is True
    rows = _rows(core)
    want = _old_metrics(0.5)
    del want["recall_set_continuity"]["tier2_ids"]
    assert json.loads(rows[before]) == want
    assert json.loads(rows[older]) == _old_metrics(0.9)


@pytest.mark.parametrize("text", ["{not json", "[1, 2]", '{"recall_set_continuity": 3}'],
                         ids=["broken", "a-list", "not-a-block"])
def test_c5_an_unreadable_row_before_does_not_break_the_checkpoint(text):
    server, core = _built(UNDER)
    before = _add_row(core, text)
    assert _checkpoint(server)["diagnostic_snapshot"]["stored"] is True
    rows = _rows(core)
    assert rows[before] == text and len(rows) == 2, rows


def test_c5_a_failing_strip_does_not_break_the_checkpoint():
    server, core = _built(UNDER)
    _add_row(core, json.dumps(_old_metrics(0.5)))
    conn = core._get_db()
    conn.execute("CREATE TRIGGER no_update BEFORE UPDATE ON diagnostic_history "
                 "BEGIN SELECT RAISE(ABORT, 'refused'); END")
    conn.commit()
    conn.close()
    assert _checkpoint(server)["diagnostic_snapshot"]["stored"] is True
    assert len(_rows(core)) == 2


# ── C6 ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("limit", [UNDER, OVER], ids=["under", "over"])
def test_c6_sources_come_in_order_of_their_highest_importance(monkeypatch, limit):
    server, core = _built(limit)
    conn = core._get_db()
    # ties with ev_1 (highest note 0.5): the id decides
    _insert(conn, "ev_0", "source ev_0", 0.05, ntype="evidence", confidence=None)
    for i, importance in enumerate((0.5, 0.45)):
        _insert(conn, f"n_ev_0_{i}", f"reading {i} of ev_0", importance, evidence_id="ev_0")
    conn.commit()
    conn.close()
    full, _slim = _reflect(server, monkeypatch)
    assert [r["evidence_id"] for r in full["same_source_review"]] == ["ev_3", "ev_2", "ev_0", "ev_1"]


# ── C7 ──────────────────────────────────────────────────────────────────────

def _calls(name):
    found = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if called == name:
                found.append(path.relative_to(SRC).as_posix())
    return found


def test_c7_the_anchor_is_called_from_the_ranking_and_from_stats_only():
    assert sorted(set(_calls("_importance_anchor"))) == ["engram_query.py", "engram_stats.py"]
    assert _calls("_importance_anchor").count("engram_query.py") == 1
    for gone in ("_get_tier_threshold", "_get_min_queryable_importance", "_compute_recall_set_continuity"):
        assert not [p for p in SRC.rglob("*.py") if gone in p.read_text(encoding="utf-8")], gone


def test_c7_the_viewer_has_one_tier():
    for rel in ("viz/static/graph.js", "viz/templates/graph.html", "viz/data/config.py"):
        text = (SRC / rel).read_text(encoding="utf-8")
        for gone in ("TIER2_MAX", "tierMap", "computeTiers", "tier2_max_nodes", "show-tier-opacity"):
            assert gone not in text, (rel, gone)
