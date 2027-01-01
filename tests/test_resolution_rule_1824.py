"""The one resolution rule (#1824 coverage on a question's `resolves` edge, #5562 the outcome on the
edge of a conjecture or prediction), one cell per row of the design and the three design notes.

Cells (the name of each test carries its cell):

  a-g   the design comment of 2026-11-03: a partial at high confidence, a full one below it, a re-call that
        changes coverage, a superseded partial, a call without coverage, a legacy edge, one rule for resolve
        and the reconciler
  1-9   design note v1 (#5562): retract / supersede / start-up give the older verdict back; the latest
        stated verdict decides, not the highest confidence; old edges read their outcome from history; an
        old edge with no known outcome keeps the status and leaves the pointer empty; the disagreement line;
        a partly answered question is on the agenda and in both nightly patterns; refusals; one rule for all
        kinds and all writers
  10-15 revision 1: a repeat call is a no-op only when the edge already decides; the drill transitions
        (11, 12); the report of old edges (13); an old edge called again with another coverage (14); the
        time of an edge (15)
  16-17 revision 2: the supersede reply names a turned verdict; the start-up pass turns it once
  18-22 metadata merge and refusal; time stamps in two forms; one transaction; wrong types of coverage;
        contradiction and goal_tension unchanged
  23-25 the callers: no question resolve call without coverage in the shipped tree; the dream master's
        findings; needs_tightening only on a real status change
  37-39 review round 2: a repeat call repairs a live but wrong pointer; metadata that cannot be read is not "no
        metadata"; a kept status may be the removed node's
  26-36 found by wrong versions the cells above let through: ties; a stored value or history row that states no
        verdict; a stamp without a zone; the start-up backfill and the repeat call's repair; the reply lines

Old edges are written the way the old code wrote them (an edge without metadata plus its `resolved` history
row), never by calling the new code and deleting keys. Fixtures use a temporary store only.
"""

import atexit
import hashlib
import importlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
from conftest import fresh_module  # noqa: E402

import engram_core  # noqa: E402
import engram_derive  # noqa: E402
import engram_epistemic  # noqa: E402
import engram_observation  # noqa: E402
import engram_revision  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "engram"
TEST_DIR = tempfile.mkdtemp(prefix="engram_test_resolution_rule_1824_")
atexit.register(lambda: shutil.rmtree(TEST_DIR, ignore_errors=True))

THRESHOLD = 0.7
_SEQ = [0]

# Times for the old edges (an instant each), all in the past of the store's clock.
T1, T2, T3, T4, T5 = ("2026-01-01T00:00:01+00:00", "2026-02-01T00:00:01+00:00", "2026-03-01T00:00:01+00:00",
                      "2026-04-01T00:00:01+00:00", "2026-05-01T00:00:01+00:00")


# ------------------------------------------------------------------ fixtures


def _env():
    if os.path.exists(TEST_DIR):
        shutil.rmtree(TEST_DIR)
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    rev = fresh_module(engram_revision)
    obs = importlib.import_module("engram_observation")
    derive = importlib.import_module("engram_derive")
    epi = importlib.import_module("engram_epistemic")
    core = sys.modules["engram_core"]
    core._configure_paths(TEST_DIR)
    core._ensure_data_dir()
    core._get_db().close()
    return rev, obs, derive, epi, core


def _ob(obs, claim="A source claim."):
    _SEQ[0] += 1
    r = json.loads(obs._add_observation_impl(
        url=f"https://example.com/s{_SEQ[0]}", title=f"S{_SEQ[0]}", quoted_text=claim,
        interpretation=f"I: {claim}", claim=claim, quote_type="hard_data"))
    assert "observation_id" in r, r
    return r["observation_id"]


def _sql(core, sql, args=()):
    c = sqlite3.connect(str(core.DB_PATH))
    try:
        c.execute(sql, args)
        c.commit()
    finally:
        c.close()


def _q1(core, sql, args=()):
    c = sqlite3.connect(str(core.DB_PATH))
    c.row_factory = sqlite3.Row
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


def _dv(derive, core, ob, claim, conf=None):
    r = json.loads(derive._derive_impl(
        claim=claim, supporting_ids=ob, logical_chain=f"Chain: {claim}",
        reasoning_type="deductive_modus_ponens", use_contested=True))
    assert "derivation_id" in r, r
    if conf is not None:
        _sql(core, "UPDATE nodes SET confidence = ? WHERE id = ?", (conf, r["derivation_id"]))
    return r["derivation_id"]


def _question(derive, text="Is it so?"):
    r = json.loads(derive._ask_impl(question=text))
    assert "question_id" in r, r
    return r["question_id"]


def _conjecture(epi, text="A hunch."):
    r = json.loads(epi._add_conjecture_impl(claim=text, basis="b"))
    return r["conjecture_id"]


def _prediction(obs):
    _SEQ[0] += 1
    r = json.loads(obs._add_observation_impl(
        url=f"https://example.com/p{_SEQ[0]}", title=f"P{_SEQ[0]}", quoted_text="Signal predicts the event.",
        interpretation="Signal predicts the event.", claim=f"Event E{_SEQ[0]} will occur.",
        quote_type="attributed_analysis", is_predictive=True, predicted_event=f"Event E{_SEQ[0]} occurs."))
    assert "prediction_id" in r, r
    return r["prediction_id"]


def _contradiction(derive, obs):
    a, b = _ob(obs, "Claim P holds under the stated test."), _ob(obs, "Claim P does not hold under the stated test.")
    r = json.loads(derive._contradict_impl(node_id_a=a, node_id_b=b, description="P holds and does not."))
    assert "contradiction_id" in r, r
    return r["contradiction_id"]


def _goal_tension(core, epi):
    ids = []
    for t in ("Goal one.", "Goal two."):
        r = json.loads(importlib.import_module("engram_tasks")._add_goal_impl(claim=t, motivation="Test."))
        assert "goal_id" in r, r
        ids.append(r["goal_id"])
    r = json.loads(epi._goal_tension_impl(goal_id_a=ids[0], goal_id_b=ids[1], description="They pull apart."))
    assert "tension_id" in r, r
    return r["tension_id"]


def _resolve(rev, target, resolver, coverage=None, outcome=None):
    kw = {}
    if coverage is not None:
        kw["coverage"] = coverage
    if outcome is not None:
        kw["prediction_outcome"] = outcome
    return json.loads(rev._resolve_impl(target_id=target, resolving_node_id=resolver, **kw))


def _node(core, nid):
    return _q1(core, "SELECT id, type, status, resolved_by, needs_tightening FROM nodes WHERE id = ?", (nid,))[0]


def _state(core, nid):
    r = _node(core, nid)
    return r["status"], r["resolved_by"]


def _edge(core, src, tgt):
    rows = _q1(core, "SELECT id, created_at, metadata FROM edges WHERE source_id = ? AND target_id = ? "
                     "AND relation = 'resolves'", (src, tgt))
    return rows[0] if rows else None


def _meta(core, src, tgt):
    e = _edge(core, src, tgt)
    return json.loads(e["metadata"]) if e and e["metadata"] else {}


def _rows(core, action, node=None):
    sql, args = "SELECT id, timestamp, details FROM edit_history WHERE action = ?", [action]
    if node:
        sql += " AND node_id = ?"
        args.append(node)
    return _q1(core, sql + " ORDER BY id", args)


def _recompute(core, target, cause="test"):
    conn = core._get_db()
    try:
        res = core._recompute_resolution_target(conn, target, THRESHOLD, cause=cause)
        conn.commit()
        return res
    finally:
        conn.close()


def _reconcile(core):
    conn = core._get_db()
    try:
        return core._reconcile_resolution_targets(conn)
    finally:
        conn.close()


def _backfill(core):
    conn = core._get_db()
    try:
        return core._backfill_resolved_by(conn)
    finally:
        conn.close()


def _old_edge(core, target, resolver, outcome=None, created_at=T1, history_at=None, coverage=None):
    """An edge as the old code wrote it: no metadata, plus its `resolved` history row (the old row keeps
    `resolved_by` = the resolver of the call for the categorical kinds). `coverage` is only for the cells that
    need a writer other than the old code."""
    meta = json.dumps({"coverage": coverage}) if coverage else None
    _sql(core, "INSERT INTO edges (source_id, target_id, relation, created_at, metadata) "
               "VALUES (?, ?, 'resolves', ?, ?)", (resolver, target, created_at, meta))
    if history_at is not None:
        details = {"resolved_by": resolver, "resolution_status": outcome}
        _sql(core, "INSERT INTO edit_history (timestamp, turn, action, node_id, node_type, details) "
                   "VALUES (?, 0, 'resolved', ?, ?, ?)", (history_at, target, "conjecture", json.dumps(details)))


def _set_state(core, nid, status, resolved_by):
    _sql(core, "UPDATE nodes SET status = ?, resolved_by = ? WHERE id = ?", (status, resolved_by, nid))


def _stated(core, src, tgt, outcome, stated_at, created_at=T1):
    """An edge as the NEW code writes it, with a chosen stated time (the clock would tie or order them)."""
    _sql(core, "INSERT INTO edges (source_id, target_id, relation, created_at, metadata) "
               "VALUES (?, ?, 'resolves', ?, ?)",
         (src, tgt, created_at, json.dumps({"outcome": outcome, "stated_at": stated_at})))


def _retract(rev, nid):
    r = json.loads(rev._retract_impl(node_id=nid, error_type="other", reason="r",
                                     replacement_absent_because="NONE_BECAUSE_UNKNOWN",
                                     replacement_absent_note="test fixture"))
    assert "error" not in r, r
    return r


def _supersede(rev, old, new):
    r = json.loads(rev._supersede_impl(old_node_id=old, new_node_id=new, supersede_reason="test"))
    assert r.get("status") == "superseded", r
    return r


def _two_derivations(derive, core, obs, c1=0.9, c2=0.8):
    ob = _ob(obs)
    return _dv(derive, core, ob, "Resolver one.", c1), _dv(derive, core, ob, "Resolver two.", c2)


# ------------------------------------------------------------------ a-g, the design comment


def test_cell_a_a_partial_edge_at_high_confidence_leaves_the_question_partially_resolved():
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    d, _ = _two_derivations(derive, core, obs, 0.92)
    r = _resolve(rev, q, d, coverage="partial")
    assert r["status"] == "resolution_created", r
    assert r["resolution_status"] == "partially_resolved", r
    assert _state(core, q) == ("partially_resolved", d)
    assert _meta(core, d, q)["coverage"] == "partial"


def test_cell_b_a_full_answer_below_a_partial_one_keeps_the_pointer_on_the_full_one_until_a_full_one_reaches_the_gate():
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    ob = _ob(obs)
    partial = _dv(derive, core, ob, "Eliminates one option.", 0.602)
    full = _dv(derive, core, ob, "Settles it outright.", 0.590)
    _resolve(rev, q, partial, coverage="partial")
    _resolve(rev, q, full, coverage="full")
    assert _state(core, q) == ("partially_resolved", full)  # the complete answer is not hidden by 0.012
    full2 = _dv(derive, core, ob, "A second full answer.", 0.75)
    _resolve(rev, q, full2, coverage="full")
    assert _state(core, q) == ("resolved", full2)


def test_cell_c_a_partial_edge_called_again_as_full_resolves_and_the_same_value_is_a_no_op():
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    d, _ = _two_derivations(derive, core, obs, 0.8)
    _resolve(rev, q, d, coverage="partial")
    assert _state(core, q) == ("partially_resolved", d)
    util = _q1(core, "SELECT utility_score FROM nodes WHERE id = ?", (d,))[0][0]
    r = _resolve(rev, q, d, coverage="full")
    assert r["status"] == "resolution_updated", r
    assert _state(core, q) == ("resolved", d)
    assert _meta(core, d, q)["coverage"] == "full"
    assert _q1(core, "SELECT utility_score FROM nodes WHERE id = ?", (d,))[0][0] == util  # no second reward
    before = (_edge(core, d, q)["metadata"], len(_rows(core, "resolved", q)))
    r2 = _resolve(rev, q, d, coverage="full")
    assert r2["status"] == "no_op", r2
    assert (_edge(core, d, q)["metadata"], len(_rows(core, "resolved", q))) == before


def test_cell_d_a_superseded_partial_resolver_rewired_as_partial_never_gives_resolved():
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    ob = _ob(obs)
    old = _dv(derive, core, ob, "Answers the mechanical half.", 0.372)
    new = _dv(derive, core, ob, "Answers the mechanical half, restated.", 0.92)
    _resolve(rev, q, old, coverage="partial")
    _supersede(rev, old, new)
    assert _state(core, q) == ("open", None)
    _resolve(rev, q, new, coverage="partial")
    assert _state(core, q) == ("partially_resolved", new)


def test_cell_e_a_question_without_coverage_is_refused_with_nothing_written_and_a_prediction_needs_none():
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    d, _ = _two_derivations(derive, core, obs, 0.9)
    r = _resolve(rev, q, d)
    assert "error" in r and "coverage" in r["error"] and "'full'" in r["error"] and "'partial'" in r["error"], r
    assert _edge(core, d, q) is None and _state(core, q) == ("open", None)
    assert _rows(core, "resolved", q) == []
    p = _prediction(obs)
    ok = _resolve(rev, p, d, outcome="confirmed")
    assert ok["status"] == "resolution_created" and ok["resolution_status"] == "confirmed", ok


def test_cell_f_a_legacy_edge_without_coverage_counts_as_full_so_nothing_changes_at_deploy():
    rev, obs, derive, epi, core = _env()
    q_hi, q_lo = _question(derive, "High?"), _question(derive, "Low?")
    hi, lo = _two_derivations(derive, core, obs, 0.92, 0.5)
    _old_edge(core, q_hi, hi, created_at=T1)
    _old_edge(core, q_lo, lo, created_at=T1)
    _set_state(core, q_hi, "resolved", hi)
    _set_state(core, q_lo, "partially_resolved", lo)
    assert _recompute(core, q_hi)["action"] == "unchanged"
    assert _recompute(core, q_lo)["action"] == "unchanged"
    assert _reconcile(core) == [] and _backfill(core) == 0
    _set_state(core, q_hi, "open", None)  # and a recompute from nothing gives the old answer
    assert _recompute(core, q_hi)["after_status"] == "resolved"


EDGE_SETS = [
    [(0.92, "partial")],
    [(0.602, "partial"), (0.590, "full")],
    [(0.602, "partial"), (0.590, "full"), (0.75, "full")],
    [(0.5, "full")],
    [(0.8, "full"), (0.9, "partial")],
    [(0.9, "partial"), (0.95, "partial")],
]


@pytest.mark.parametrize("edges", EDGE_SETS, ids=lambda e: "-".join(f"{c}{k[0]}" for c, k in e))
def test_cell_g_resolve_and_the_start_up_reconciler_give_the_same_status_and_pointer_for_the_same_edges(edges):
    rev, obs, derive, epi, core = _env()
    ob = _ob(obs)
    q1, q2 = _question(derive, "Via resolve?"), _question(derive, "Via the reconciler?")
    for i, (conf, cov) in enumerate(edges):
        d = _dv(derive, core, ob, f"Resolver {i}.", conf)
        _resolve(rev, q1, d, coverage=cov)
        _old_edge(core, q2, d, coverage=cov, created_at=f"2026-01-0{i + 1}T00:00:00+00:00")
    _set_state(core, q2, "resolved", "dv_9999")  # a dead pointer: the reconciler's candidate
    changed = _reconcile(core)
    assert [c["id"] for c in changed] == [q2]
    s1, s2 = _state(core, q1), _state(core, q2)
    assert s1 == s2, (s1, s2)


# ------------------------------------------------------------------ 1-9, design note v1


@pytest.mark.parametrize("route", ["retract", "supersede", "startup"])
def test_cell_1_taking_the_later_verdict_away_gives_back_the_earlier_one(route):
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    a, b = _two_derivations(derive, core, obs, 0.5, 0.9)
    _resolve(rev, cj, a, outcome="supported")
    _resolve(rev, cj, b, outcome="refuted")
    assert _state(core, cj) == ("refuted", b)
    if route == "retract":
        _retract(rev, b)
    elif route == "supersede":
        succ = _dv(derive, core, _ob(obs), "Resolver two, restated.", 0.9)
        _supersede(rev, b, succ)
    else:
        _sql(core, "UPDATE nodes SET is_current = 0 WHERE id = ?", (b,))
        assert len(_reconcile(core)) == 1
    assert _state(core, cj) == ("supported", a)


def test_cell_2_the_later_verdict_decides_though_the_earlier_one_has_the_higher_confidence():
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    a, b = _two_derivations(derive, core, obs, 0.95, 0.60)
    _resolve(rev, cj, a, outcome="supported")
    _resolve(rev, cj, b, outcome="refuted")
    assert _state(core, cj) == ("refuted", b)


def test_cell_2_the_stated_time_decides_not_the_order_the_edges_were_written_in():
    """The later verdict has the LOWER confidence and its edge was inserted FIRST (lower id, older created_at)."""
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    later_low, earlier_high = _two_derivations(derive, core, obs, 0.60, 0.95)
    _stated(core, later_low, cj, "refuted", T4, created_at=T1)
    _stated(core, earlier_high, cj, "supported", T2, created_at=T3)
    _set_state(core, cj, "open", None)
    _recompute(core, cj)
    assert _state(core, cj) == ("refuted", later_low)


def test_cell_3_a_second_call_that_changes_the_outcome_of_the_older_edge_makes_it_the_latest():
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    a, b = _two_derivations(derive, core, obs, 0.5, 0.9)
    _resolve(rev, cj, a, outcome="supported")
    _resolve(rev, cj, b, outcome="refuted")
    r = _resolve(rev, cj, a, outcome="refuted")  # the OLDER edge now says refuted
    assert r["status"] == "resolution_updated", r
    assert _state(core, cj) == ("refuted", a)
    assert _meta(core, a, cj)["outcome"] == "refuted"
    assert "earlier_resolver_disagrees" not in r  # both live resolvers now agree


def test_cell_4_two_old_edges_without_metadata_read_their_outcome_from_their_own_history_row():
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    a, b = _two_derivations(derive, core, obs, 0.5, 0.9)
    _old_edge(core, cj, a, "supported", created_at=T1, history_at=T1)
    _old_edge(core, cj, b, "refuted", created_at=T2, history_at=T2)  # the LATEST row of the target is B's
    _set_state(core, cj, "refuted", b)
    _retract(rev, b)
    assert _state(core, cj) == ("supported", a)
    assert _edge(core, a, cj)["metadata"] is None  # read, never written


def test_cell_4_a_resolver_with_two_resolved_rows_gives_the_outcome_of_the_latest_one():
    """Two `resolved` rows name the same (target, resolver) pair: the LATER row is that edge's outcome."""
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    a, _ = _two_derivations(derive, core, obs, 0.9, 0.5)
    _old_edge(core, cj, a, "supported", created_at=T1, history_at=T1)
    later = {"resolved_by": a, "resolution_status": "refuted"}
    _sql(core, "INSERT INTO edit_history (timestamp, turn, action, node_id, node_type, details) "
               "VALUES (?, 0, 'resolved', ?, 'conjecture', ?)", (T3, cj, json.dumps(later)))
    _set_state(core, cj, "open", None)
    _recompute(core, cj)
    assert _state(core, cj) == ("refuted", a)


def test_cell_5_an_old_edge_with_no_known_outcome_keeps_the_status_and_leaves_the_pointer_empty():
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    known, unknown = _two_derivations(derive, core, obs, 0.5, 0.9)
    third = _dv(derive, core, _ob(obs), "A third resolver.", 0.7)
    _old_edge(core, cj, known, "supported", created_at=T1, history_at=T1)
    _old_edge(core, cj, unknown, None, created_at=T2)  # no metadata, no history row
    _old_edge(core, cj, third, "refuted", created_at=T3, history_at=T3)
    _set_state(core, cj, "refuted", third)
    r = _retract(rev, third)
    assert _state(core, cj) == ("refuted", None)  # the status is kept, no pointer at a verdict nobody recorded
    assert r["resolution_unknown_outcome"] == [{"target_id": cj, "resolving_node_id": unknown}], r
    row = json.loads(_rows(core, "resolution_recomputed", cj)[-1]["details"])
    assert row["unknown_outcome_resolver"] == unknown
    for _ in range(2):  # and every later start leaves it alone
        assert _backfill(core) == 0 and _reconcile(core) == []
        assert _state(core, cj) == ("refuted", None)


def test_cell_6_the_call_that_creates_a_disagreement_names_the_earlier_resolver_and_an_agreeing_call_does_not():
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    a, b = _two_derivations(derive, core, obs, 0.9, 0.8)
    c = _dv(derive, core, _ob(obs), "A third resolver.", 0.7)
    first = _resolve(rev, cj, a, outcome="supported")
    assert "earlier_resolver_disagrees" not in first
    second = _resolve(rev, cj, b, outcome="refuted")
    assert second["earlier_resolver_disagrees"] == [{"resolving_node_id": a, "outcome": "supported"}], second
    note = second["earlier_resolver_disagrees_note"]
    assert "engram_retract" in note and "engram_supersede" in note and "engram_contradict" in note
    _retract(rev, b)
    agreeing = _resolve(rev, cj, c, outcome="supported")
    assert "earlier_resolver_disagrees" not in agreeing and "earlier_resolver_disagrees_note" not in agreeing


def test_cell_7_a_partly_answered_question_is_in_the_reflect_agenda_and_in_both_nightly_patterns(monkeypatch):
    rev, obs, derive, epi, core = _env()
    import engram_lifecycle
    import engram_query
    q = _question(derive, "does category three exempt seed axioms via the basis string check")
    other = _question(derive, "does category three exempt seed axioms via the basis string check for cornerstones")
    d = _dv(derive, core, _ob(obs), "Category three exempts seed axioms via the basis string check.", 0.92)
    _resolve(rev, q, d, coverage="partial")
    _resolve(rev, other, d, coverage="partial")
    assert _state(core, q) == ("partially_resolved", d)
    agenda = json.loads(engram_lifecycle._reflect_impl())
    assert q in [e["id"] for e in agenda["open_questions"]]
    conn = core._get_db()
    try:
        assert q in [r[0] for r in engram_query._open_question_rows(conn)]

        def stub(conn_, text, top_k=10, min_similarity=0.3, type_filter=None, importance_threshold=0.0,
                 include_superseded=False):
            return [{"id": q, "type": "question", "claim": "x", "confidence": 0.5, "quote_type": None,
                     "similarity": 0.9}]
        monkeypatch.setattr(engram_query.core, "_semantic_search", stub)
        echoed = engram_query._pattern_recent_resolution_echo(
            conn, dict(engram_query.PATTERN_QUERY_PRESETS["high_recall"]))
        assert q in [c["id"] for c in echoed]
    finally:
        conn.close()


def test_cell_8_a_question_without_coverage_is_refused_by_name_and_coverage_on_another_kind_names_its_own_argument():
    rev, obs, derive, epi, core = _env()
    q, cj, ct = _question(derive), _conjecture(epi), _contradiction(derive, obs)
    d, _ = _two_derivations(derive, core, obs)
    r = _resolve(rev, q, d)
    assert "coverage" in r["error"] and "'full'" in r["error"] and "'partial'" in r["error"], r
    on_cj = _resolve(rev, cj, d, coverage="full", outcome="supported")
    assert "error" in on_cj and "prediction_outcome" in on_cj["error"], on_cj
    on_ct = _resolve(rev, ct, d, coverage="full")
    assert "error" in on_ct and "contradiction" in on_ct["error"] and "coverage" in on_ct["error"], on_ct
    for t in (q, cj, ct):
        assert _edge(core, d, t) is None and _node(core, t)["resolved_by"] is None
    assert _rows(core, "resolved") == []


@pytest.mark.parametrize("kind", ["question", "conjecture", "prediction", "contradiction", "goal_tension"])
@pytest.mark.parametrize("route", ["recompute", "backfill", "startup", "retract", "supersede"])
def test_cell_9_every_kind_gets_one_status_and_one_pointer_from_every_writer(kind, route):
    rev, obs, derive, epi, core = _env()
    target = {"question": lambda: _question(derive), "conjecture": lambda: _conjecture(epi),
              "prediction": lambda: _prediction(obs), "contradiction": lambda: _contradiction(derive, obs),
              "goal_tension": lambda: _goal_tension(core, epi)}[kind]()
    ob = _ob(obs)
    first = _dv(derive, core, ob, "First resolver.", 0.9)
    second = _dv(derive, core, ob, "Second resolver.", 0.6)
    outcomes = {"conjecture": ("supported", "refuted"), "prediction": ("confirmed", "refuted")}.get(kind, (None, None))
    cov = "full" if kind == "question" else None
    _resolve(rev, target, first, coverage=cov, outcome=outcomes[0])
    reference = _state(core, target)
    _resolve(rev, target, second, coverage=cov, outcome=outcomes[1])
    both = _state(core, target)
    if route == "recompute":
        _set_state(core, target, "resolved" if both[0] != "resolved" else "open", "ob_0000")
        _recompute(core, target)
        assert _state(core, target) == both
    elif route == "backfill":
        _set_state(core, target, both[0], None)
        _backfill(core)
        assert _state(core, target) == both
    elif route == "startup":
        _set_state(core, target, both[0], "dv_9999")
        _reconcile(core)
        assert _state(core, target) == both
    else:
        if route == "retract":
            _retract(rev, second)
        else:
            _supersede(rev, second, _dv(derive, core, _ob(obs), "Second, restated.", 0.6))
        assert _state(core, target) == reference


# ------------------------------------------------------------------ 10-15, revision 1


def test_cell_10_a_repeat_call_is_a_no_op_only_when_that_edge_already_decides():
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    a, b = _two_derivations(derive, core, obs, 0.9, 0.5)
    _resolve(rev, cj, a, outcome="supported")
    _resolve(rev, cj, b, outcome="refuted")
    assert _state(core, cj) == ("refuted", b)
    again = _resolve(rev, cj, a, outcome="supported")  # the same outcome, but A does not decide any more
    assert again["status"] == "resolution_updated", again
    assert _state(core, cj) == ("supported", a)
    rows = len(_rows(core, "resolved", cj))
    stated = _meta(core, a, cj)["stated_at"]
    once_more = _resolve(rev, cj, a, outcome="supported")
    assert once_more["status"] == "no_op", once_more
    assert len(_rows(core, "resolved", cj)) == rows and _meta(core, a, cj)["stated_at"] == stated


def test_cell_14_an_old_question_edge_at_high_confidence_called_again_with_partial_turns_resolved_into_partial():
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    d, _ = _two_derivations(derive, core, obs, 0.92)
    _old_edge(core, q, d, created_at=T1, history_at=T1, outcome="resolved")
    _set_state(core, q, "resolved", d)
    r = _resolve(rev, q, d, coverage="partial")
    assert r["status"] == "resolution_updated", r
    assert _state(core, q) == ("partially_resolved", d)
    # a missing stored value is never "the same value": full on a legacy edge also writes it
    q2 = _question(derive, "Another?")
    _old_edge(core, q2, d, created_at=T1)
    _set_state(core, q2, "resolved", d)
    r2 = _resolve(rev, q2, d, coverage="full")
    assert r2["status"] == "resolution_updated" and _meta(core, d, q2)["coverage"] == "full", r2
    assert _state(core, q2) == ("resolved", d)


@pytest.mark.parametrize("case", ["stated_at_beats_history", "history_beats_created_at", "created_at_last"])
def test_cell_15_the_time_of_an_edge_is_stated_at_else_its_history_row_else_created_at(case):
    """In each case the WINNER has the lower confidence and its edge was inserted first, so a rule by
    confidence, by edge id or by the wrong tier of time gives the other answer."""
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    loser, winner = _two_derivations(derive, core, obs, 0.9, 0.5)
    plain = "INSERT INTO edges (source_id, target_id, relation, created_at, metadata) VALUES (?, ?, 'resolves', ?, ?)"
    if case == "stated_at_beats_history":
        _stated(core, winner, cj, "refuted", T5, created_at=T1)  # stated latest, written first
        _old_edge(core, cj, loser, "supported", created_at=T5, history_at=T3)  # created late, row says T3
    elif case == "history_beats_created_at":
        _old_edge(core, cj, winner, "refuted", created_at=T1, history_at=T4)  # created early, row says T4
        _sql(core, plain, (loser, cj, T3, json.dumps({"outcome": "supported"})))  # no stated_at, no row: T3
    else:
        _sql(core, plain, (winner, cj, T4, json.dumps({"outcome": "refuted"})))  # nothing but created_at: T4
        _old_edge(core, cj, loser, "supported", created_at=T1, history_at=T2)
    _set_state(core, cj, "open", None)
    _recompute(core, cj)
    assert _state(core, cj) == ("refuted", winner)


# ------------------------------------------------------------------ 16-17, revision 2


def test_cell_16_a_supersede_reply_names_the_turned_verdict_the_successor_and_the_wiring_call():
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    a, b = _two_derivations(derive, core, obs, 0.9, 0.5)
    _resolve(rev, cj, a, outcome="supported")
    _resolve(rev, cj, b, outcome="refuted")
    succ = _dv(derive, core, _ob(obs), "Resolver two, restated.", 0.9)
    r = _supersede(rev, b, succ)
    turned = r["resolution_turned"]
    assert turned == [{"target_id": cj, "target_type": "conjecture", "status_before": "refuted",
                       "status_after": "supported", "decided_by": a, "successor": succ,
                       "wire_call": turned[0]["wire_call"]}], turned
    call = turned[0]["wire_call"]
    assert call.startswith("engram_resolve(") and cj in call and succ in call and "refuted" in call
    # a supersede that changes no verdict carries no such line
    cj2 = _conjecture(epi, "Another hunch.")
    c, d = _two_derivations(derive, core, obs, 0.9, 0.5)
    _resolve(rev, cj2, c, outcome="supported")
    _resolve(rev, cj2, d, outcome="supported")
    r2 = _supersede(rev, c, _dv(derive, core, _ob(obs), "Resolver, restated.", 0.9))
    assert "resolution_turned" not in r2, r2
    # retract says the same, without a successor
    cj3 = _conjecture(epi, "A third hunch.")
    e, f = _two_derivations(derive, core, obs, 0.9, 0.5)
    _resolve(rev, cj3, e, outcome="supported")
    _resolve(rev, cj3, f, outcome="refuted")
    r3 = _retract(rev, f)
    assert r3["resolution_turned"][0]["status_before"] == "refuted" and r3["resolution_turned"][0]["decided_by"] == e
    assert "successor" not in r3["resolution_turned"][0]


def test_cell_17_the_start_up_pass_turns_a_verdict_whose_pointer_is_dead_once_and_never_again():
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    a, b = _two_derivations(derive, core, obs, 0.9, 0.5)
    _old_edge(core, cj, a, "supported", created_at=T1, history_at=T1)
    _old_edge(core, cj, b, "refuted", created_at=T2, history_at=T2)
    _set_state(core, cj, "refuted", b)
    _sql(core, "UPDATE nodes SET is_current = 0, superseded_by = ? WHERE id = ?", (a, b))
    first = _reconcile(core)
    assert [c["id"] for c in first] == [cj]
    assert _state(core, cj) == ("supported", a)
    rows = _rows(core, "resolution_recomputed", cj)
    assert len(rows) == 1 and json.loads(rows[0]["details"])["cause"] == "startup_reconcile"
    assert _reconcile(core) == [] and len(_rows(core, "resolution_recomputed", cj)) == 1


# ------------------------------------------------------------------ 18-22


def test_cell_18_metadata_that_holds_another_key_keeps_it_and_one_that_is_not_an_object_is_refused():
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    d, e = _two_derivations(derive, core, obs, 0.9, 0.9)
    _sql(core, "INSERT INTO edges (source_id, target_id, relation, created_at, metadata) "
               "VALUES (?, ?, 'resolves', ?, ?)", (d, q, T1, json.dumps({"note": "keep me"})))
    r = _resolve(rev, q, d, coverage="partial")
    assert r["status"] == "resolution_updated", r
    assert _meta(core, d, q)["note"] == "keep me" and _meta(core, d, q)["coverage"] == "partial"
    r2 = _resolve(rev, q, d, coverage="full")
    assert _meta(core, d, q)["note"] == "keep me" and _meta(core, d, q)["coverage"] == "full", r2
    for bad in ('["a list"]', "not json at all", '"a string"', "5"):
        q2 = _question(derive, f"Bad metadata {bad}?")
        _sql(core, "INSERT INTO edges (source_id, target_id, relation, created_at, metadata) "
                   "VALUES (?, ?, 'resolves', ?, ?)", (e, q2, T1, bad))
        before = (_edge(core, e, q2)["metadata"], _state(core, q2), len(_rows(core, "resolved", q2)))
        err = _resolve(rev, q2, e, coverage="full")
        assert "error" in err and "metadata" in err["error"], err
        assert (_edge(core, e, q2)["metadata"], _state(core, q2), len(_rows(core, "resolved", q2))) == before


def test_cell_19_stamps_in_two_forms_are_compared_as_instants_and_the_same_instant_goes_to_the_higher_edge_id():
    rev, obs, derive, epi, core = _env()
    x, y = _two_derivations(derive, core, obs, 0.9, 0.5)
    # as text 'Z' sorts after '.', but 10:00:00.5 is the later instant
    cj = _conjecture(epi, "Text order or time?")
    _stated(core, x, cj, "supported", "2026-03-01T10:00:00Z")
    _stated(core, y, cj, "refuted", "2026-03-01T10:00:00.500000+00:00")
    _recompute(core, cj)
    assert _state(core, cj) == ("refuted", y)
    # the same instant written two ways: the higher edge id (the later insert) decides
    cj2 = _conjecture(epi, "Same instant?")
    _stated(core, x, cj2, "supported", "2026-03-01T10:00:00Z")
    _stated(core, y, cj2, "refuted", "2026-03-01T11:00:00+01:00")
    _recompute(core, cj2)
    assert _state(core, cj2) == ("refuted", y)
    cj3 = _conjecture(epi, "Same instant, other order?")
    _stated(core, y, cj3, "refuted", "2026-03-01T11:00:00+01:00")
    _stated(core, x, cj3, "supported", "2026-03-01T10:00:00Z")
    _recompute(core, cj3)
    assert _state(core, cj3) == ("supported", x)
    # no fraction against a fraction, and the older old-style stamp of a history row
    cj4 = _conjecture(epi, "History row in another form?")
    _old_edge(core, cj4, x, "supported", created_at="2026-03-01T10:00:00.9Z", history_at="2026-03-01T10:00:00.9Z")
    _old_edge(core, cj4, y, "refuted", created_at="2026-03-01T10:00:01+00:00", history_at="2026-03-01T10:00:01+00:00")
    _recompute(core, cj4)
    assert _state(core, cj4) == ("refuted", y)


@pytest.mark.parametrize("target_kind", ["insert", "update"])
@pytest.mark.parametrize("where", ["after_the_status_write", "reward", "history_row"])
def test_cell_20_a_failure_after_the_edge_write_leaves_edge_status_and_history_as_before(target_kind, where,
                                                                                         monkeypatch):
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    d, e = _two_derivations(derive, core, obs, 0.9, 0.9)
    if target_kind == "update":
        _resolve(rev, q, d, coverage="partial")
    before = (_edge(core, d, q), _state(core, q), len(_rows(core, "resolved", q)),
              _q1(core, "SELECT utility_score FROM nodes WHERE id = ?", (d,))[0][0])
    new_coverage = "full"
    if where == "after_the_status_write":
        real = core._recompute_resolution_target

        def boom(*a, **k):
            real(*a, **k)
            raise RuntimeError("after the status write")
        monkeypatch.setattr(core, "_recompute_resolution_target", boom)
    elif where == "reward":
        if target_kind == "update":
            pytest.skip("an update gives no reward: nothing to fail")

        def boom(*a, **k):
            raise RuntimeError("reward")
        monkeypatch.setattr(core, "_utility_reward", boom)
    else:
        _sql(core, "CREATE TRIGGER no_resolved_row BEFORE INSERT ON edit_history WHEN NEW.action = 'resolved' "
                   "BEGIN SELECT RAISE(ABORT, 'history refused'); END")
    r = _resolve(rev, q, d, coverage=new_coverage)
    assert "error" in r and "rolled back" in r["error"], r
    after = (_edge(core, d, q), _state(core, q), len(_rows(core, "resolved", q)),
             _q1(core, "SELECT utility_score FROM nodes WHERE id = ?", (d,))[0][0])
    assert [tuple(x) if hasattr(x, "keys") else x for x in after] == \
        [tuple(x) if hasattr(x, "keys") else x for x in before]


@pytest.mark.parametrize("bad", ["Full", "FULL", "true", True, 1, ["full"], {"full": 1}, "", " full", "part"])
def test_cell_21_a_wrong_value_or_type_of_coverage_is_refused_and_so_is_coverage_on_another_kind(bad):
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    d, _ = _two_derivations(derive, core, obs)
    r = json.loads(rev._resolve_impl(target_id=q, resolving_node_id=d, coverage=bad))
    assert "error" in r and "coverage" in r["error"], r
    assert _edge(core, d, q) is None and _state(core, q) == ("open", None)
    cj, pr, ct = _conjecture(epi), _prediction(obs), _contradiction(derive, obs)
    for target, kw in ((cj, {"prediction_outcome": "supported"}), (pr, {"prediction_outcome": "confirmed"}), (ct, {})):
        r2 = json.loads(rev._resolve_impl(target_id=target, resolving_node_id=d, coverage="full", **kw))
        assert "error" in r2 and "coverage" in r2["error"], r2
        assert _edge(core, d, target) is None


CONTRADICTION_TABLE = [  # (resolver confidences, expected status, index of the pointer)
    ([0.9], "resolved", 0), ([0.5], "partially_resolved", 0), ([0.5, 0.9], "resolved", 1),
    ([0.9, 0.5], "resolved", 0), ([0.3, 0.6], "partially_resolved", 1), ([0.7], "resolved", 0),
    ([0.69], "partially_resolved", 0),
]


@pytest.mark.parametrize("kind", ["contradiction", "goal_tension"])
@pytest.mark.parametrize("confs,status,idx", CONTRADICTION_TABLE, ids=lambda v: str(v))
def test_cell_22_a_contradiction_and_a_goal_tension_give_the_same_result_through_resolve_and_recompute(
        kind, confs, status, idx):
    rev, obs, derive, epi, core = _env()
    ob = _ob(obs)
    t_resolve = _contradiction(derive, obs) if kind == "contradiction" else _goal_tension(core, epi)
    t_recompute = _contradiction(derive, obs) if kind == "contradiction" else _goal_tension(core, epi)
    ids = [_dv(derive, core, ob, f"Resolver {i}.", c) for i, c in enumerate(confs)]
    for d in ids:
        r = _resolve(rev, t_resolve, d)
        assert "error" not in r, r
        _old_edge(core, t_recompute, d, created_at=T1)
    _set_state(core, t_recompute, "open", None)
    _recompute(core, t_recompute)
    assert _state(core, t_resolve) == (status, ids[idx])
    assert _state(core, t_recompute) == (status, ids[idx])


# ------------------------------------------------------------------ 23-25


_CALL = re.compile(r"engram_resolve")


def question_resolve_calls_without_coverage(text: str) -> list:
    """Every `engram_resolve` mention whose paragraph window names a question (`qu_`) as the target and
    states no `coverage`. A window is the text from the mention to the next blank line, at most 500 characters."""
    hits = []
    for m in _CALL.finditer(text):
        window = text[m.start(): m.start() + 500].split("\n\n")[0]
        if re.search(r"\bqu_[A-Za-z0-9]+", window) and "coverage" not in window:
            hits.append(window.strip().splitlines()[0][:120])
    return hits


def test_cell_23_a_question_resolve_call_without_coverage_in_the_shipped_tree_fails_the_pin():
    planted = "Resolve it:\n\nengram_resolve(target_id=qu_0042, resolving_node_id=dv_0007)\n"
    assert question_resolve_calls_without_coverage(planted), "the pin must find a planted example"
    fixed = planted.replace("dv_0007)", 'dv_0007, coverage="full")')
    assert question_resolve_calls_without_coverage(fixed) == []
    other_kinds = 'engram_resolve(target_id=ct_0042, resolving_node_id=dv_0007)\n'
    assert question_resolve_calls_without_coverage(other_kinds) == []
    found = {}
    roots = [SRC / "skills", SRC / "agents", SRC / "tools", SRC / "server.py", SRC / "engram_client.py",
             SRC / "engram_query.py", SRC / "engram_lifecycle.py", SRC / "engram_revision.py",
             REPO / "docs" / "handbook", REPO / "README-AGENT.md", REPO / "USER_GUIDE.md"]
    for root in roots:
        files = [root] if root.is_file() else [p for p in root.rglob("*") if p.is_file()
                                              and p.suffix in (".md", ".py", ".json", ".txt")]
        for p in files:
            hits = question_resolve_calls_without_coverage(p.read_text(encoding="utf-8", errors="replace"))
            if hits:
                found[str(p.relative_to(REPO))] = hits
    assert found == {}, found


def test_cell_24_the_dream_masters_question_finding_without_coverage_is_listed_for_the_awake_seat_not_wired():
    from tools import dream_master_batch as dmb
    base = {"node_snapshot": {}, "suggestion": "s", "rationale": "r"}
    findings = [
        dict(base, node_id="qu_0001", target_id="qu_0001", action="resolve"),
        dict(base, node_id="qu_0002", target_id="qu_0002", action="resolve", coverage="whole"),
        dict(base, node_id="qu_0003", target_id="qu_0003", action="resolve", coverage="Full"),
        dict(base, node_id="qu_0004", target_id="qu_0004", action="resolve", coverage="full"),
        dict(base, node_id="qu_0005", target_id="qu_0005", action="resolve", coverage="partial"),
        dict(base, node_id="ct_0001", target_id="ct_0001", action="resolve"),
        dict(base, node_id="cj_0001", target_id="cj_0001", action="resolve"),
    ]
    buckets = dmb.bucket_findings([{"fairy_id": "f", "findings": findings}])
    wired = [f["node_id"] for f in buckets["resolutions"]]
    listed = {f["node_id"]: f for f in buckets["adjudicate"]}
    assert wired == ["qu_0004", "qu_0005", "ct_0001", "cj_0001"], wired
    assert sorted(listed) == ["qu_0001", "qu_0002", "qu_0003"], sorted(listed)
    for f in listed.values():
        assert "coverage" in f["_adjudicate_reason"] and "never inferred" in f["_adjudicate_reason"]
        assert f["_routed_via"] == "action"
    assert sum(len(v) for v in buckets.values()) == len(findings)  # never dropped


def test_cell_25_needs_tightening_is_set_only_when_the_status_really_changes():
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    d, e = _two_derivations(derive, core, obs, 0.9, 0.9)
    _sql(core, "UPDATE nodes SET recall_summary = 'Open: is it so?', needs_tightening = 0 WHERE id = ?", (q,))
    _resolve(rev, q, d, coverage="partial")  # open -> partially_resolved: a real change
    assert _node(core, q)["needs_tightening"] == 1
    _sql(core, "UPDATE nodes SET needs_tightening = 0 WHERE id = ?", (q,))
    _resolve(rev, q, e, coverage="partial")  # a second partial resolver: status stays
    assert _state(core, q)[0] == "partially_resolved" and _node(core, q)["needs_tightening"] == 0
    _resolve(rev, q, d, coverage="full")  # partially_resolved -> resolved: a real change again
    assert _node(core, q)["needs_tightening"] == 1


def test_cell_25_a_pointer_that_moves_while_the_status_stays_does_not_flag_the_summary():
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    d, e = _two_derivations(derive, core, obs, 0.8, 0.95)
    _sql(core, "UPDATE nodes SET recall_summary = 'Open: is it so?', needs_tightening = 0 WHERE id = ?", (q,))
    _resolve(rev, q, d, coverage="full")
    assert _state(core, q) == ("resolved", d)
    _sql(core, "UPDATE nodes SET needs_tightening = 0 WHERE id = ?", (q,))
    _resolve(rev, q, e, coverage="full")  # the stronger full resolver takes the pointer; the status is the same
    assert _state(core, q) == ("resolved", e) and _node(core, q)["needs_tightening"] == 0


def test_cell_26_two_full_resolvers_at_the_same_confidence_keep_the_pointer_on_the_one_wired_first():
    """Decision taken where the brief is silent: a tie goes to the lowest edge id, in either order of calls."""
    rev, obs, derive, epi, core = _env()
    q1, q2 = _question(derive, "First?"), _question(derive, "Second?")
    d, e = _two_derivations(derive, core, obs, 0.9, 0.9)
    _resolve(rev, q1, d, coverage="full")
    _resolve(rev, q1, e, coverage="full")
    assert _state(core, q1) == ("resolved", d)
    _resolve(rev, q2, e, coverage="full")
    _resolve(rev, q2, d, coverage="full")
    assert _state(core, q2) == ("resolved", e)


def test_cell_27_a_stored_coverage_that_is_neither_value_is_never_read_as_full():
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    a, _ = _two_derivations(derive, core, obs, 0.95, 0.5)
    _old_edge(core, q, a, coverage="mostly")
    _recompute(core, q)
    assert _state(core, q) == ("partially_resolved", a)


@pytest.mark.parametrize("case", ["a_backfilled_row", "a_word_outside_the_kinds_set"])
def test_cell_28_what_is_not_a_stated_outcome_of_this_kind_counts_as_unknown(case):
    """A `backfilled` history row carries the target's status of that day, not a call's outcome; and a stored
    word another kind uses is not an outcome of a conjecture. Neither may become the verdict."""
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    a, _ = _two_derivations(derive, core, obs, 0.9, 0.5)
    if case == "a_backfilled_row":
        _old_edge(core, cj, a, created_at=T1)
        _sql(core, "INSERT INTO edit_history (timestamp, turn, action, node_id, node_type, details) "
                   "VALUES (?, 0, 'resolved', ?, 'conjecture', ?)",
             (T2, cj, json.dumps({"resolved_by": a, "resolution_status": "supported", "backfilled": True})))
    else:
        _stated(core, a, cj, "confirmed", T2)  # a prediction's word
    _set_state(core, cj, "refuted", None)
    res = _recompute(core, cj)
    assert _state(core, cj) == ("refuted", None)
    assert res["unknown_outcome_resolver"] == a


def test_cell_29_a_history_row_belongs_to_the_resolver_of_the_call_not_to_the_winner_it_names():
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    winner, caller = _two_derivations(derive, core, obs, 0.9, 0.5)
    _old_edge(core, cj, winner, "supported", created_at=T1, history_at=T1)
    _old_edge(core, cj, caller, created_at=T2)
    _sql(core, "INSERT INTO edit_history (timestamp, turn, action, node_id, node_type, details) "
               "VALUES (?, 0, 'resolved', ?, 'conjecture', ?)",
         (T3, cj, json.dumps({"resolved_by": winner, "resolution_status": "refuted",
                              "resolving_node_id": caller})))
    _set_state(core, cj, "open", None)
    _recompute(core, cj)
    assert _state(core, cj) == ("refuted", caller)


def test_cell_30_a_stated_time_without_a_zone_is_read_as_utc_not_dropped():
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    a, b = _two_derivations(derive, core, obs, 0.5, 0.9)
    _stated(core, a, cj, "refuted", T3.replace("+00:00", ""))  # the later one; its edge is as old as the other
    _stated(core, b, cj, "supported", T2)
    _recompute(core, cj)
    assert _state(core, cj) == ("refuted", a)


def test_cell_31_the_start_up_backfill_leaves_a_resolved_node_without_a_live_resolver_alone():
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    _set_state(core, q, "resolved", None)  # closed by hand: no resolver edge at all
    assert _backfill(core) == 0
    assert _state(core, q) == ("resolved", None)
    assert _rows(core, "resolution_recomputed", q) == []


@pytest.mark.parametrize("pointer", ["empty", "dead"])
def test_cell_32_a_repeat_call_repairs_a_pointer_that_names_no_live_node_and_the_repair_is_stored(pointer):
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    a, dead = _two_derivations(derive, core, obs, 0.9, 0.8)
    _resolve(rev, q, a, coverage="full")
    _sql(core, "UPDATE nodes SET is_current = 0 WHERE id = ?", (dead,))
    _set_state(core, q, "resolved", None if pointer == "empty" else dead)
    r = _resolve(rev, q, a, coverage="full")
    assert r["status"] == "no_op", r
    assert _state(core, q) == ("resolved", a)  # read through another connection: it was committed


def test_cell_33_a_reply_names_a_turn_only_when_the_verdict_turned_and_an_unknown_outcome_from_both_verbs():
    rev, obs, derive, epi, core = _env()
    # the pointer moves, the verdict does not: no "turned" line
    cj = _conjecture(epi)
    a, b = _two_derivations(derive, core, obs, 0.9, 0.5)
    _resolve(rev, cj, a, outcome="supported")
    _resolve(rev, cj, b, outcome="supported")
    r = _retract(rev, b)
    assert _state(core, cj) == ("supported", a)
    assert "resolution_turned" not in r and "resolution_turned_prompt" not in r, r
    # what is left has no recorded outcome: supersede says so, as retract does (cell 5)
    cj2 = _conjecture(epi, "Another hunch.")
    unknown, last = _two_derivations(derive, core, obs, 0.9, 0.5)
    _old_edge(core, cj2, unknown, created_at=T1)
    _old_edge(core, cj2, last, "refuted", created_at=T3, history_at=T3)
    _set_state(core, cj2, "refuted", last)
    r2 = _supersede(rev, last, _dv(derive, core, _ob(obs), "Resolver two, restated.", 0.9))
    assert _state(core, cj2) == ("refuted", None)
    assert r2["resolution_unknown_outcome"] == [{"target_id": cj2, "resolving_node_id": unknown}], r2


def test_cell_34_the_disagreement_line_names_no_resolver_whose_outcome_is_unknown():
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    unknown, b = _two_derivations(derive, core, obs, 0.9, 0.5)
    _old_edge(core, cj, unknown, created_at=T1)
    r = _resolve(rev, cj, b, outcome="refuted")
    assert _state(core, cj) == ("refuted", b)
    assert "earlier_resolver_disagrees" not in r, r


def test_cell_35_an_outcome_on_a_kind_that_takes_none_is_refused_with_nothing_written():
    rev, obs, derive, epi, core = _env()
    d, _ = _two_derivations(derive, core, obs)
    for target, kw in ((_question(derive), {"coverage": "full"}), (_contradiction(derive, obs), {}),
                       (_goal_tension(core, epi), {})):
        before = _state(core, target)
        r = _resolve(rev, target, d, outcome="confirmed", **kw)
        assert "error" in r and "prediction_outcome" in r["error"], r
        assert _edge(core, d, target) is None and _state(core, target) == before


@pytest.mark.parametrize("stored,shown", [("full", '"coverage": "full"'), (None, '"coverage": "<full or partial>"')])
def test_cell_36_the_wiring_call_of_a_question_carries_the_stored_coverage_and_never_a_guess(stored, shown):
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    low, high = _two_derivations(derive, core, obs, 0.6, 0.9)
    _old_edge(core, q, low, coverage="partial")
    _old_edge(core, q, high, coverage=stored)
    _recompute(core, q)
    assert _state(core, q) == ("resolved", high)
    r = _supersede(rev, high, _dv(derive, core, _ob(obs), "Resolver two, restated.", 0.9))
    assert _state(core, q) == ("partially_resolved", low)
    assert shown in r["resolution_turned"][0]["wire_call"], r


def test_cell_13_a_relative_engram_home_ends_as_a_short_refusal_not_a_traceback(capsys, monkeypatch, tmp_path):
    copy = tmp_path / "copy.db"
    sqlite3.connect(str(copy)).close()
    monkeypatch.setenv("ENGRAM_HOME", "relative/home")
    assert _load_report().main(["--db", str(copy), "--json"]) == 2
    err = capsys.readouterr().err
    assert "ENGRAM_HOME" in err and "Traceback" not in err and len(err.splitlines()) == 1


# ------------------------------------------------------------------ 11, 12: the restore drill


def _load_drill_helpers():
    spec = importlib.util.spec_from_file_location("test_restore_drill_4647_for_1824", _TESTS_DIR + "/test_restore_drill_4647.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def rdt():
    return _load_drill_helpers()


@pytest.fixture(autouse=True)
def _drill_embedder(request):
    if "rdt" in request.fixturenames:
        rdt_mod = request.getfixturevalue("rdt")
        old = rdt_mod.rd._embed_texts
        rdt_mod.rd._embed_texts = rdt_mod.stub_embed
        yield
        rdt_mod.rd._embed_texts = old
    else:
        yield


def _drill_pointer_case(rdt, tmp_path, name, row_action, row_at):
    h = rdt.make_home(tmp_path, name)
    rdt._dump_with(h, "UPDATE nodes SET status='supported', resolved_by='ob_0002' WHERE id='ob_0001'")
    rdt.live_exec(h, "UPDATE nodes SET status='supported', resolved_by=NULL WHERE id='ob_0001'")
    if row_action:
        rdt._edit(h, row_action, "ob_0001", row_at)
    return rdt.drill(h, tmp_path / (name + "-s"))


def test_cell_11_a_pointer_emptied_while_the_status_is_kept_passes_only_with_its_recompute_row_after_the_dump(
        rdt, tmp_path):
    ok = _drill_pointer_case(rdt, tmp_path, "ok", "resolution_recomputed", rdt.T_AFTER)
    assert ok.exit_code == 0, ok.failures
    assert rdt.lc(ok, "resolved_by")["passed"] == 1
    assert "resolved_by: value -> NULL (status kept)" in ok.lifecycle_transitions
    assert "unknown outcome" in ok.lifecycle_transitions["resolved_by: value -> NULL (status kept)"]["reason"]
    none = _drill_pointer_case(rdt, tmp_path, "none", None, None)
    assert none.exit_code == 1 and rdt._hits(none, "column resolved_by", "no audit record")
    other_row = _drill_pointer_case(rdt, tmp_path, "other", "resolved", rdt.T_AFTER)
    assert other_row.exit_code == 1, "a `resolved` row is not the recompute row this transition is bound to"
    before = _drill_pointer_case(rdt, tmp_path, "before", "resolution_recomputed", rdt.T_BEFORE)
    assert before.exit_code == 1 and rdt.lc(before, "resolved_by")["failed_before_dump"] == 1
    # and a pointer emptied while the status MOVES is still not this transition
    h = rdt.make_home(tmp_path, "moved")
    rdt._dump_with(h, "UPDATE nodes SET status='supported', resolved_by='ob_0002' WHERE id='ob_0001'")
    rdt.live_exec(h, "UPDATE nodes SET status='refuted', resolved_by=NULL WHERE id='ob_0001'")
    rdt._edit(h, "resolution_recomputed", "ob_0001", rdt.T_AFTER)
    moved = rdt.drill(h, tmp_path / "moved-s")
    assert moved.exit_code == 1 and rdt._hits(moved, "column resolved_by")


def test_cell_12_one_outcome_changed_to_another_by_a_recompute_passes_with_its_row_and_fails_without_it(
        rdt, tmp_path):
    def case(name, action):
        h = rdt.make_home(tmp_path, name)
        rdt._dump_with(h, "UPDATE nodes SET status='refuted', resolved_by='ob_0003' WHERE id='ob_0001'")
        rdt.live_exec(h, "UPDATE nodes SET status='supported', resolved_by='ob_0002' WHERE id='ob_0001'")
        if action:
            rdt._edit(h, action[0], "ob_0001", action[1])
        return rdt.drill(h, tmp_path / (name + "-s"))
    ok = case("ok", ("resolution_recomputed", rdt.T_AFTER))
    assert ok.exit_code == 0, ok.failures
    reason = ok.lifecycle_transitions["refuted -> supported"]["reason"]
    assert "latest live resolver" in reason
    assert case("none", None).exit_code == 1
    assert case("before", ("resolution_recomputed", rdt.T_BEFORE)).exit_code == 1


def test_cell_11_12_the_writers_table_names_what_the_code_now_does_and_no_resolution_writer_is_left_without_a_row(rdt):
    gaps = " ".join(rdt.rd.NO_AUDIT_WRITERS)
    assert "_backfill_resolved_by" not in gaps and "_resolve_impl" not in gaps, gaps
    assert "_run_db_one_time_setup" in gaps and "_backfill_source_type" in gaps
    doc = rdt.rd.__doc__
    assert "_backfill_resolved_by" in doc and "resolution_recomputed" in doc
    src = (SRC / "tools" / "restore_drill.py").read_text()
    assert "AUDIT ROW: NO. A KNOWN GAP (see NO_AUDIT_WRITERS).                              FORWARD" not in src
    assert "unknown outcome" in src


# ------------------------------------------------------------------ 13: the report of old edges


def _load_report():
    path = SRC / "tools" / "question_coverage_report.py"
    spec = importlib.util.spec_from_file_location("question_coverage_report_for_1824", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_cell_13_the_report_finds_a_planted_old_edge_lists_none_with_coverage_and_says_what_it_read(capsys, monkeypatch):
    rev, obs, derive, epi, core = _env()
    monkeypatch.setenv("ENGRAM_HOME", str(Path(core.DB_PATH).parent))
    ob = _ob(obs)
    planted_q, plain_q, covered_q, low_q, dead_q = (_question(derive, t) for t in (
        "Planted?", "Plain?", "Covered?", "Low?", "Dead?"))
    partial_words = _dv(derive, core, ob, "This settles the mechanical half; the residual still open needs a human.", 0.92)
    plain = _dv(derive, core, ob, "This settles the whole question.", 0.92)
    covered = _dv(derive, core, ob, "This answers a part of it; the rest remains open.", 0.92)
    low = _dv(derive, core, ob, "A partial answer.", 0.5)
    _old_edge(core, planted_q, partial_words)
    _old_edge(core, plain_q, plain)
    _old_edge(core, covered_q, covered, coverage="partial")
    _old_edge(core, low_q, low)
    dead = _dv(derive, core, ob, "This settles one part; the residual is still open here too.", 0.92)
    _old_edge(core, dead_q, dead)
    for q, d in ((planted_q, partial_words), (plain_q, plain), (covered_q, covered), (low_q, low), (dead_q, dead)):
        _set_state(core, q, "resolved", d)
    _sql(core, "UPDATE nodes SET is_current = 0 WHERE id = ?", (dead,))  # not a live resolver: not listed, not counted
    live = str(core.DB_PATH)
    db = str(Path(live).with_name("copy-for-the-report.db"))
    shutil.copyfile(live, db)  # the tool takes a COPY: it refuses this home's live store
    before = _sha(db)
    report = _load_report()
    result = report.scan(db)
    assert [c["question_id"] for c in result["candidates"]] == [planted_q], result
    assert result["candidates"][0]["resolver_id"] == partial_words
    assert result["edges_examined"] == 2  # planted + plain: old, live, at or above the threshold
    assert result["edges_without_coverage"] == 3
    assert "word search" in result["caveat"] and "miss" in result["caveat"]
    assert report.main(["--db", db, "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["edges_examined"] == 2 and [c["question_id"] for c in out["candidates"]] == [planted_q]
    assert report.main(["--db", db]) == 0
    text = capsys.readouterr().out
    assert planted_q in text and plain_q not in text and covered_q not in text
    assert "looked at 2" in text and "can miss" in text
    assert _sha(db) == before, "the report wrote to the store"
    assert report.main(["--db", live, "--json"]) == 2, "the live store must be refused"
    assert "live store" in capsys.readouterr().err


# ------------------------------------------------------------------ damaged values in stored JSON (review round 1)
DAMAGED = [["refuted"], {"refuted": 1}, 5, True, None, "Refuted"]


def _set_meta(core, src, tgt, meta):
    _sql(core, "UPDATE edges SET metadata = ? WHERE source_id = ? AND target_id = ? AND relation = 'resolves'",
         (json.dumps(meta), src, tgt))


@pytest.mark.parametrize("value", DAMAGED, ids=repr)
@pytest.mark.parametrize("route", ["resolve", "retract", "startup", "backfill"])
def test_a_damaged_outcome_on_an_edge_counts_as_unknown_and_stops_no_route(route, value):
    """GREEN BECAUSE a stored outcome that is no known word is read as none: the edge's own history row gives it.
    Wrong build: a bare `value in words`, which raises TypeError on a list or an object (at the start of the server
    too)."""
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    a, b = _two_derivations(derive, core, obs)
    _old_edge(core, cj, a, outcome="supported", created_at=T1, history_at=T1)
    _set_meta(core, a, cj, {"outcome": value})
    if route == "resolve":
        assert _resolve(rev, cj, b, outcome="refuted").get("resolution_status") == "refuted"
        assert _state(core, cj) == ("refuted", b)
        return
    if route == "retract":
        assert _resolve(rev, cj, b, outcome="refuted").get("resolution_status") == "refuted"
        _retract(rev, b)
    elif route == "startup":
        c = _dv(derive, core, _ob(obs), "Resolver three.", 0.9)
        _set_state(core, cj, "refuted", c)
        _sql(core, "UPDATE nodes SET is_current = 0 WHERE id = ?", (c,))
        assert [r["id"] for r in _reconcile(core)] == [cj]
    else:
        _set_state(core, cj, "supported", None)
        assert _backfill(core) == 1
    assert _state(core, cj) == ("supported", a)


@pytest.mark.parametrize("value", DAMAGED, ids=repr)
def test_a_damaged_outcome_in_the_history_row_counts_as_unknown(value):
    """GREEN BECAUSE the history row's word goes through the same check: no known outcome keeps the status and
    leaves the pointer empty."""
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    a, _ = _two_derivations(derive, core, obs)
    _old_edge(core, cj, a, outcome=value, created_at=T1, history_at=T1)
    _set_state(core, cj, "supported", None)
    res = _recompute(core, cj)
    assert res["unknown_outcome_resolver"] == a and _state(core, cj) == ("supported", None)


@pytest.mark.parametrize("value", [["partial"], {"partial": 1}, 5, None, "Partial"], ids=repr)
def test_a_damaged_coverage_never_closes_a_question_and_a_new_call_repairs_it(value):
    """GREEN BECAUSE a value that is no known word is not `full` (as cell 27), whatever its type: it raises nowhere,
    the call a reply suggests shows the placeholder and not the damaged value, and calling again with a real value
    repairs the edge. Wrong build: the damaged value put into the suggested call."""
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    a, _ = _two_derivations(derive, core, obs)
    assert _resolve(rev, q, a, coverage="full")["resolution_status"] == "resolved"
    _set_meta(core, a, q, {"coverage": value})
    _recompute(core, q)
    assert _state(core, q) == ("partially_resolved", a)
    conn = core._get_db()
    try:
        assert core._resolver_edge_verdict(conn, q, a) == {"coverage": None}
    finally:
        conn.close()
    assert _resolve(rev, q, a, coverage="full")["resolution_status"] == "resolved"
    assert _meta(core, a, q)["coverage"] == "full"


def test_the_disagreement_note_names_the_one_that_decides_when_it_is_not_this_call():
    """GREEN BECAUSE the sentence is built from what the rule decided. Another edge with a time in the future still
    decides after this call. Wrong build: `this call ... is the latest, so it decides` for every call."""
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    a, b = _two_derivations(derive, core, obs)
    _stated(core, a, cj, "supported", "2999-01-01T00:00:00+00:00")
    _set_state(core, cj, "supported", a)
    r = _resolve(rev, cj, b, outcome="refuted")
    note = r["earlier_resolver_disagrees_note"]
    assert _state(core, cj) == ("supported", a) and r["resolution_status"] == "supported"
    assert "so it decides" not in note and f"resolved_by: {a}" in note, note


def test_the_disagreement_note_says_the_status_is_kept_when_the_latest_edge_has_no_known_outcome():
    """GREEN BECAUSE the third state has its own sentence. Wrong build: `that one still decides (resolved_by:
    None)`, though nothing decides there."""
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    ob = _ob(obs)
    a, b, c = (_dv(derive, core, ob, f"Resolver {n}.", 0.9) for n in ("one", "two", "three"))
    _stated(core, a, cj, "supported", T1)
    _stated(core, c, cj, None, "2999-01-01T00:00:00+00:00")
    _set_state(core, cj, "supported", a)
    r = _resolve(rev, cj, b, outcome="refuted")
    note = r["earlier_resolver_disagrees_note"]
    assert r["unknown_outcome_resolver"] == c and _state(core, cj) == ("supported", None)
    assert "decides" not in note and "None" not in note and c in note and "status is kept (supported)" in note, note


def test_the_report_reads_past_an_edge_whose_metadata_nests_too_deep():
    """GREEN BECAUSE such an edge counts as one without coverage. Wrong build: `RecursionError` ends the report."""
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    a, _ = _two_derivations(derive, core, obs)
    _old_edge(core, q, a)
    _sql(core, "UPDATE edges SET metadata = ? WHERE source_id = ? AND target_id = ?", ("[" * 200000, a, q))
    db = str(Path(str(core.DB_PATH)).with_name("deep-copy-for-the-report.db"))
    shutil.copyfile(str(core.DB_PATH), db)
    assert _load_report().scan(db, threshold=THRESHOLD)["edges_without_coverage"] == 1


def test_the_turned_prompt_says_nothing_of_a_last_call_for_a_question():
    """GREEN BECAUSE the prompt says what the rule did (it decided from the resolvers that are left), which is true
    for every kind."""
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    a, b = _two_derivations(derive, core, obs)
    _resolve(rev, q, a, coverage="full")
    _resolve(rev, q, b, coverage="partial")
    r = _retract(rev, a)
    assert _state(core, q) == ("partially_resolved", b)
    assert "last call" not in r["resolution_turned_prompt"]
    assert "from the live resolvers that are left" in r["resolution_turned_prompt"]


def test_the_backfill_applies_the_whole_rule_to_a_node_without_a_pointer_and_leaves_a_history_row():
    """The release text says this: an empty `resolved_by` gets the rule at the next start, status included."""
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    a, _ = _two_derivations(derive, core, obs, 0.4, 0.8)
    _old_edge(core, q, a, created_at=T1)
    _set_state(core, q, "resolved", None)
    assert _backfill(core) == 1 and _state(core, q) == ("partially_resolved", a)
    assert len(_rows(core, "resolution_recomputed", q)) == 1
    assert _backfill(core) == 0


# ------------------------------------------------------------------ a repeat call, a blob, a kept status (review round 2)
@pytest.mark.parametrize("kind", ["conjecture", "prediction", "question", "contradiction", "goal_tension"])
def test_cell_37_a_repeat_call_repairs_a_pointer_that_is_live_but_not_what_the_rule_says(kind):
    """The state the old code could leave (#5562): the pointer names a LIVE resolver that does not decide. The
    natural repair, the deciding call again, must repair it, say so, and write one history row; the same call once
    more writes nothing. Wrong build: the repair runs only for an empty or dead pointer."""
    rev, obs, derive, epi, core = _env()
    if kind in ("conjecture", "prediction"):
        target = _conjecture(epi) if kind == "conjecture" else _prediction(obs)
        first, last = ("supported", "refuted") if kind == "conjecture" else ("confirmed", "refuted")
        wrong, right = _two_derivations(derive, core, obs, 0.9, 0.5)
        _stated(core, wrong, target, first, T1)
        _stated(core, right, target, last, T2)
        call, status = {"outcome": last}, last
    else:
        target = {"question": lambda: _question(derive), "contradiction": lambda: _contradiction(derive, obs),
                  "goal_tension": lambda: _goal_tension(core, epi)}[kind]()
        right, wrong = _two_derivations(derive, core, obs, 0.9, 0.8)
        call = {"coverage": "full"} if kind == "question" else {}
        _resolve(rev, target, right, **call)
        _resolve(rev, target, wrong, **call)
        status = "resolved"
    _set_state(core, target, status, wrong)
    before = len(_rows(core, "resolution_recomputed", target))
    r = _resolve(rev, target, right, **call)
    assert r["status"] == "no_op", r
    assert _state(core, target) == (status, right)
    rows = _rows(core, "resolution_recomputed", target)
    assert len(rows) == before + 1
    details = json.loads(rows[-1]["details"])
    assert (details["before_resolved_by"], details["after_resolved_by"]) == (wrong, right)
    assert "repaired" in r["message"] and wrong in r["message"], r
    edge = _edge(core, right, target)
    history = _q1(core, "SELECT count(*) AS n FROM edit_history")[0]["n"]
    again = _resolve(rev, target, right, **call)
    assert again["status"] == "no_op" and "repaired" not in again["message"], again
    assert _q1(core, "SELECT count(*) AS n FROM edit_history")[0]["n"] == history
    assert tuple(_edge(core, right, target)) == tuple(edge)


def test_cell_37_a_repeat_call_repairs_the_status_of_a_question_whose_resolver_lost_confidence():
    """Its pointer is right and live; only the STATUS no longer follows the rule."""
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    a, _ = _two_derivations(derive, core, obs, 0.9, 0.8)
    _resolve(rev, q, a, coverage="full")
    _sql(core, "UPDATE nodes SET confidence = 0.4 WHERE id = ?", (a,))
    r = _resolve(rev, q, a, coverage="full")
    assert _state(core, q) == ("partially_resolved", a)
    assert r["status"] == "no_op" and r["target_status"] == "partially_resolved" and "repaired" in r["message"], r


@pytest.mark.parametrize("before,after,confidence", [("resolved", "partially_resolved", 0.4),
                                                     ("partially_resolved", "resolved", 0.9)])
def test_cell_37_the_bears_on_prompt_of_a_repair_speaks_of_the_repaired_status(before, after, confidence):
    """One reply never says two things about the same question. Wrong build: the prompt is worded from the row that
    was read before the repair."""
    rev, obs, derive, epi, core = _env()
    q, claim = _question(derive), _conjecture(epi)
    a, _ = _two_derivations(derive, core, obs, 0.9, 0.8)
    _resolve(rev, q, a, coverage="full")
    _sql(core, "INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, 'bears_on', ?)",
         (q, claim, T1))
    _sql(core, "UPDATE nodes SET confidence = ? WHERE id = ?", (confidence, a))
    _set_state(core, q, before, a)
    r = _resolve(rev, q, a, coverage="full")
    assert r["status"] == "no_op" and r["target_status"] == after and "repaired" in r["message"], r
    assert [b["target_id"] for b in r["bears_on"]] == [claim], r
    again = _resolve(rev, q, a, coverage="full")
    assert "repaired" not in again["message"], again
    assert r["bears_on_prompt"] == again["bears_on_prompt"], r


UNREADABLE = ['{"coverage": "full"', '["full"]', '"full"', "5", "null", "[" * 200000]


@pytest.mark.parametrize("raw", UNREADABLE, ids=["truncated", "array", "string", "number", "null", "too_deep"])
@pytest.mark.parametrize("route", ["recompute", "retract", "startup"])
def test_cell_38_metadata_that_cannot_be_read_is_not_no_metadata_and_never_closes_a_question(raw, route):
    """`no coverage key` means full only for an edge whose metadata can be read (or that has none). Wrong build: the
    lenient reader turns every unreadable text into an empty object, which counts as full."""
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    a, b = _two_derivations(derive, core, obs, 0.95, 0.9)
    _resolve(rev, q, a, coverage="partial")
    _sql(core, "UPDATE edges SET metadata = ? WHERE source_id = ? AND target_id = ?", (raw, a, q))
    if route == "recompute":
        _set_state(core, q, "open", None)
        _recompute(core, q)
    else:
        assert _resolve(rev, q, b, coverage="full")["resolution_status"] == "resolved"
        if route == "retract":
            _retract(rev, b)
        else:
            _sql(core, "UPDATE nodes SET is_current = 0 WHERE id = ?", (b,))
            assert [r["id"] for r in _reconcile(core)] == [q]
    assert _state(core, q) == ("partially_resolved", a)
    refused = _resolve(rev, q, a, coverage="full")
    assert "not a JSON object" in refused["error"], refused
    assert _state(core, q) == ("partially_resolved", a)
    assert _edge(core, a, q)["metadata"] == raw


@pytest.mark.parametrize("raw", [None, "", "  ", "{}", '{"note": "x"}'], ids=["null", "empty", "blank", "object", "other"])
def test_cell_38_an_edge_without_a_coverage_key_that_can_be_read_still_counts_as_full(raw):
    rev, obs, derive, epi, core = _env()
    q = _question(derive)
    a, _ = _two_derivations(derive, core, obs, 0.95, 0.9)
    _old_edge(core, q, a)
    _sql(core, "UPDATE edges SET metadata = ? WHERE source_id = ? AND target_id = ?", (raw, a, q))
    _recompute(core, q)
    assert _state(core, q) == ("resolved", a)


@pytest.mark.parametrize("verb", ["retract", "supersede"])
def test_cell_39_a_kept_status_is_named_as_possibly_the_verdict_of_the_node_just_removed(verb):
    """The status stays `refuted` though the node that said so is gone and what is left states nothing: the reply
    says where the word may come from and how to state it again."""
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    old, last = _two_derivations(derive, core, obs, 0.9, 0.5)
    _old_edge(core, cj, old, created_at=T1)
    _old_edge(core, cj, last, "refuted", created_at=T3, history_at=T3)
    _set_state(core, cj, "refuted", last)
    if verb == "retract":
        r = _retract(rev, last)
    else:
        r = _supersede(rev, last, _dv(derive, core, _ob(obs), "Resolver two, restated.", 0.9))
    assert _state(core, cj) == ("refuted", None)
    text = r["resolution_unknown_prompt"]
    assert f"{cj}: 'refuted'" in text and old in text and f"may be the verdict of {last}" in text, text
    assert "engram_resolve" in text and "prediction_outcome" in text, text


def test_cell_39_no_kept_status_no_such_sentence():
    rev, obs, derive, epi, core = _env()
    cj = _conjecture(epi)
    a, b = _two_derivations(derive, core, obs, 0.9, 0.5)
    _resolve(rev, cj, a, outcome="supported")
    _resolve(rev, cj, b, outcome="refuted")
    assert "resolution_unknown_prompt" not in _retract(rev, b)


def test_the_drill_reads_past_history_details_and_metadata_that_nest_too_deep(rdt):
    """GREEN BECAUSE both readers count such a text as unreadable. Wrong build: `RecursionError` ends the drill."""
    from types import SimpleNamespace
    deep = "[" * 200000
    live = sqlite3.connect(":memory:")
    live.execute("CREATE TABLE edit_history (node_id TEXT, action TEXT, timestamp TEXT, details TEXT)")
    live.executemany("INSERT INTO edit_history VALUES ('ob_0001', 'field_patch', ?, ?)",
                     [(T1, json.dumps({"field": "claim"})), (T2, deep)])
    found = rdt.rd._edit_stamp(SimpleNamespace(live=live, has_edit_history=True), "ob_0001", ("field_patch",), field="claim")
    assert found == rdt.rd._parse_time(T1)
    meta, error = rdt.rd._parse_metadata(deep)
    assert meta == {} and "not valid JSON" in error
