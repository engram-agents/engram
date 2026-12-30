"""A count in engram_reflect's reply is a count, not a list cap (#5153).

`summary.<key>` is the true total, `summary.listed.<key>` is the number of
entries the reply shows, and a cut list's own `total` and "Showing top N of M"
hint say the same total. Every cell reads the reply of the `engram_reflect`
tool itself, on a real-schema temp graph.
"""

from __future__ import annotations

import json
import re
import sys

import pytest

TS = "2026-01-01T00:00:00Z"
MEANING = ("observations no derivation has used as a premise yet; this is normal, "
           "and says nothing about their evidence")
# Above every cap in the reply (the largest query LIMIT is 15).
ABOVE = 25


@pytest.fixture
def graph(tmp_path, monkeypatch):
    monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")
    monkeypatch.setenv("ENGRAM_NO_DB_GUARDS", "1")
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import server
    server._configure_paths(tmp_path)
    server._ensure_data_dir()
    conn = server._get_db()
    yield server, conn
    conn.close()


def _node(conn, nid, ntype, **cols):
    row = {"id": nid, "type": ntype, "claim": f"claim {nid}", "created_at": TS,
           "confidence": 0.9, "is_current": 1, **cols}
    conn.execute(
        f"INSERT INTO nodes ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
        tuple(row.values()),
    )


def _edge(conn, src, tgt, relation):
    conn.execute(
        "INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, ?, ?)",
        (src, tgt, relation, TS),
    )


def _marker(conn, nid, root_op):
    conn.execute(
        "INSERT INTO cascade_markers (node_id, cascade_event, root_node, root_op, "
        "created_at) VALUES (?, ?, 'some_root', ?, ?)",
        (nid, f"{root_op}:{nid}", root_op, TS),
    )


def _reply(graph) -> dict:
    server, conn = graph
    conn.commit()
    reply = json.loads(server.engram_reflect("{}"))
    assert "error" not in reply, reply
    return reply


def _shown(reply, name) -> list:
    value = reply.get(name, [])
    return value["shown"] if isinstance(value, dict) else value


# ── the three lists with a query LIMIT ──────────────────────────────────────


def _uncited(conn, n):
    for i in range(n):
        _node(conn, f"ob_free{i:02}", "observation_factual")
    # None of these is uncited: the count must leave them out.
    _node(conn, "dv_cites", "derivation")
    for i in range(3):
        _node(conn, f"ob_cited{i}", "observation_factual")
        _edge(conn, "dv_cites", f"ob_cited{i}", "derives_from")
    _node(conn, "pr_pairs", "prediction", status="resolved")
    for i in range(2):
        _node(conn, f"ob_paired{i}", "observation_predictive")
        _edge(conn, "pr_pairs", f"ob_paired{i}", "predicted_by")
    _node(conn, "ob_old", "observation_factual", is_current=0)


def _weak(conn, n):
    for i in range(n):
        _node(conn, f"ob_weak{i:02}", "observation_factual", confidence=0.3)
    _node(conn, "ob_weak_old", "observation_factual", confidence=0.3, is_current=0)
    _node(conn, "qu_weak", "question", confidence=0.3, status="resolved")
    _node(conn, "ob_strong", "observation_factual", confidence=0.5)


def _feelings(conn, n):
    for i in range(n):
        _node(conn, f"fl_{i:02}", "feeling_report", status="active")
    _node(conn, "fl_old", "feeling_report", status="active", is_current=0)
    _node(conn, "fl_off", "feeling_report", status="retracted")


@pytest.mark.parametrize("seed,key,rows,listed", [
    (_uncited, "uncited_observations", 20, 3),
    (_weak, "weakly_grounded", 20, 3),
    (_feelings, "recent_feeling_reports", 20, 5),
    (_uncited, "uncited_observations", 2, 2),
    (_weak, "weakly_grounded", 2, 2),
    (_feelings, "recent_feeling_reports", 2, 2),
])
def test_total_is_the_count_and_listed_is_the_reply(graph, seed, key, rows, listed):
    seed(graph[1], rows)
    reply = _reply(graph)
    assert reply["summary"][key] == rows
    assert reply["summary"]["listed"][key] == listed
    assert len(_shown(reply, key)) == listed
    if rows > listed:
        assert reply[key]["total"] == rows
        assert reply[key]["truncated"] == rows - listed
        assert f"Showing top {listed} of {rows};" in reply[key]["hint"]
    else:
        assert isinstance(reply[key], list)


# ── every summary key, above every cap ──────────────────────────────────────

# summary key -> the reply list it counts. A summary key missing here, or one
# the graph below does not fill above the caps, turns the test red.
LIST_OF = {
    "contradictions": "unresolved_contradictions",
    "open_questions": "open_questions",
    "active_goals": "active_goals",
    "goal_tensions": "unresolved_goal_tensions",
    "open_conjectures": "open_conjectures",
    "overdue_predictions": "overdue_predictions",
    "weakly_grounded": "weakly_grounded",
    "thin_support": "thin_support_derivations",
    "sources_to_review": "same_source_review",
    "uncited_observations": "uncited_observations",
    "tainted_nodes": "tainted_nodes",
    "stale_nodes": "stale_nodes",
    "retracted_nodes": "retracted_nodes",
    "support_lost_nodes": "support_lost_nodes",
    "support_lost_cleared": "support_lost_cleared",
    "support_lost_marked": "support_lost_marked",
    "recent_feeling_reports": "recent_feeling_reports",
}
# Cut lists that have no summary key: seeded with ABOVE rows each.
WITHOUT_SUMMARY_KEY = {"active_tasks", "active_lessons", "open_predictions"}


def _everything_above_the_caps(server, conn):
    unsettled = server.core.UNSETTLED_CONTRADICTION_STATUSES[0]
    flagged = json.dumps({"support_lost": True})
    for i in range(ABOVE):
        n = f"{i:02}"
        _node(conn, f"ct_{n}", "contradiction", status=unsettled)
        _node(conn, f"qu_{n}", "question", status="open")
        _node(conn, f"gl_{n}", "goal", status="open")
        _node(conn, f"gt_{n}", "goal_tension", status="open")
        _node(conn, f"cj_{n}", "conjecture", status="active")
        _node(conn, f"pr_late{n}", "prediction", status="open", resolution_timeframe="2000-01-01")
        _node(conn, f"pr_open{n}", "prediction", status="open", resolution_timeframe="2999-01-01")
        _node(conn, f"tk_{n}", "task", status="active")
        _node(conn, f"fl_{n}", "feeling_report", status="active")
        _node(conn, f"ev_{n}", "evidence")
        for side in "ab":
            _node(conn, f"ob_{side}{n}", "observation_factual", evidence_id=f"ev_{n}")
        _node(conn, f"ob_weak{n}", "observation_factual", confidence=0.3)
        _node(conn, f"dv_{n}", "derivation")
        _node(conn, f"ob_taint{n}", "observation_factual")
        _marker(conn, f"ob_taint{n}", "retract")
        _node(conn, f"ob_stale{n}", "observation_factual")
        _marker(conn, f"ob_stale{n}", "supersede")
        _node(conn, f"ob_gone{n}", "observation_factual", status="retracted", is_current=0)
        # support lost already, support regained, support lost as of this run
        _node(conn, f"cs_lost{n}", "cornerstone", metadata=flagged)
        _node(conn, f"ls_back{n}", "lesson", metadata=flagged)
        _edge(conn, f"ob_a{n}", f"ls_back{n}", "exemplifies")
        _node(conn, f"cs_new{n}", "cornerstone")
        _edge(conn, f"ob_gone{n}", f"cs_new{n}", "exemplifies")


def test_every_summary_key_counts_past_its_cap(graph):
    server, conn = graph
    _everything_above_the_caps(server, conn)
    reply = _reply(graph)
    summary = dict(reply["summary"])
    listed = summary.pop("listed")
    assert set(listed) == set(summary)
    for key, total in summary.items():
        name = LIST_OF[key]
        assert total >= ABOVE, (key, total)
        assert listed[key] == len(_shown(reply, name)), key
        assert 0 < listed[key] < total, (key, listed[key], total)


def test_every_cut_list_says_the_true_total(graph):
    server, conn = graph
    _everything_above_the_caps(server, conn)
    reply = _reply(graph)
    total_of = {name: reply["summary"][key] for key, name in LIST_OF.items()}
    total_of.update(dict.fromkeys(WITHOUT_SUMMARY_KEY, ABOVE))
    cut = {name: v for name, v in reply.items() if isinstance(v, dict) and "shown" in v}
    assert set(cut) == set(total_of)
    for name, value in cut.items():
        hint = re.match(r"Showing top (\d+) of (\d+);", value["hint"])
        assert (value["total"], int(hint[2])) == (total_of[name], total_of[name]), name
        assert int(hint[1]) == len(value["shown"]), name
        assert value["truncated"] == total_of[name] - len(value["shown"]), name


def test_empty_graph_lists_nothing(graph):
    summary = _reply(graph)["summary"]
    listed = summary.pop("listed")
    assert listed == summary == dict.fromkeys(LIST_OF, 0)


# ── what "uncited" means, and agreement with engram_diagnose ────────────────


def test_uncited_meaning_is_beside_the_list_and_in_the_action(graph):
    _uncited(graph[1], 2)
    reply = _reply(graph)
    assert reply["uncited_observations_note"] == MEANING
    actions = [a for a in reply["recommended_actions"] if "uncited observations" in a]
    assert len(actions) == 1 and MEANING in actions[0]


def test_no_uncited_list_no_note(graph):
    assert "uncited_observations_note" not in _reply(graph)


@pytest.mark.parametrize("rows", [8, 20])
def test_diagnose_and_reflect_give_one_uncited_number(graph, rows):
    # engram_diagnose is the tool that reports engram_stats.py's uncited count.
    server, conn = graph
    _uncited(conn, rows)
    reply = _reply(graph)
    diagnosed = json.loads(server.engram_diagnose())
    assert diagnosed["epistemic"]["uncited_observations"] == rows
    assert reply["summary"]["uncited_observations"] == rows
