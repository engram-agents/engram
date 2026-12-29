"""#4019: "is this node older than that one" is decided by the number in the id, not by the wall clock.

A time service may set the wall clock back between two creations. The later node then has the earlier stamp, and
supersede and retract refused a valid pair. Within one id prefix the number comes from one counter, so it is the
creation order. Across prefixes the stamps still decide, and there the two rules together are not one order (found
in the design read). A circle made only of replacements cannot close: a node that was replaced is no
longer current, and only a current node may be a replacement. With a derivation in it a circle can close in the stored
edges, but never among current nodes, because a replacement edge ends at a node that is not current. add_edge has no such
guard and keeps the stamps.
"""
import atexit
import importlib
import itertools
import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
from conftest import fresh_module  # noqa: E402

import engram_core  # noqa: E402,F401
import engram_revision  # noqa: E402

TEST_DIR = tempfile.mkdtemp(prefix="engram_test_creation_order_4019_")
atexit.register(lambda: shutil.rmtree(TEST_DIR, ignore_errors=True))
T0 = datetime(2026, 12, 28, 13, 0, 0, tzinfo=timezone.utc)


class Store:
    """A fresh store whose clock the test sets by hand."""

    def __init__(self, monkeypatch):
        shutil.rmtree(TEST_DIR, ignore_errors=True)
        monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")
        self.rev = fresh_module(engram_revision)
        for name in ("observation", "derive", "stats"):
            setattr(self, name, importlib.import_module(f"engram_{name}"))
        self.core = sys.modules["engram_core"]
        self.core._configure_paths(TEST_DIR)
        self.core._ensure_data_dir()
        self.seconds = 0.0
        monkeypatch.setattr(self.core, "_now", lambda: (T0 + timedelta(seconds=self.seconds)).isoformat())
        self.n = 0

    def ob(self, at):
        self.seconds, self.n = at, self.n + 1
        r = json.loads(self.observation._add_observation_impl(
            url=f"https://example.com/{self.n}", title=f"Source {self.n}", quoted_text=f"quoted words number {self.n}",
            interpretation=f"reading {self.n}", claim=f"claim number {self.n}", quote_type="attributed_analysis"))
        assert "error" not in r, r
        return r["observation_id"]

    def dv(self, at, premise):
        self.seconds, self.n = at, self.n + 1
        r = json.loads(self.derive._derive_impl(
            claim=f"derived claim {self.n}", supporting_ids=premise, logical_chain=f"chain {self.n}",
            reasoning_type="deductive_modus_ponens"))
        assert "error" not in r, r
        return r["derivation_id"]

    def sql(self, statement, *args):
        conn = self.core._get_db()
        try:
            rows = conn.execute(statement, args).fetchall()
            conn.commit()
            return rows
        finally:
            conn.close()

    def node(self, node_id, node_type, at):
        """A bare row, for the paths where only the id, the type and the stamp matter."""
        self.sql("INSERT INTO nodes (id, type, claim, created_at, status) VALUES (?, ?, ?, ?, 'active')",
                 node_id, node_type, f"claim of {node_id}", (T0 + timedelta(seconds=at)).isoformat())
        return node_id

    def supersede(self, old, new):
        return json.loads(self.rev._supersede_impl(old_node_id=old, new_node_id=new, supersede_reason="r"))

    def retract(self, node, replacement):
        return json.loads(self.rev._retract_impl(
            node_id=node, error_type="wrong_citation", reason="r", replacement_id=replacement))


@pytest.fixture
def store(monkeypatch):
    return Store(monkeypatch)


# The clock of the second node: later, equal, or set back.
STEPS = [pytest.param(1.0, id="later"), pytest.param(0.0, id="equal"), pytest.param(-0.7, id="clock-set-back")]


@pytest.mark.parametrize("second_at", STEPS)
@pytest.mark.parametrize("verb", ["supersede", "retract"])
def test_the_node_made_later_may_replace(store, verb, second_at):
    old, new = store.ob(10.0), store.ob(10.0 + second_at)
    r = getattr(store, verb)(old, new)
    assert "error" not in r, r


@pytest.mark.parametrize("second_at", STEPS)
@pytest.mark.parametrize("verb", ["supersede", "retract"])
def test_the_node_made_earlier_may_not_replace(store, verb, second_at):
    older, newer = store.ob(10.0), store.ob(10.0 + second_at)
    r = getattr(store, verb)(newer, older)
    assert "error" in r and "was created" in r["error"], r
    assert store.sql("SELECT is_current FROM nodes WHERE id = ?", newer)[0][0] == 1


def test_the_refusal_does_not_blame_the_clock_when_the_ids_decide(store):
    older, newer = store.ob(10.0), store.ob(9.0)
    for verb in (store.supersede, store.retract):
        error = verb(newer, older)["error"]
        assert "id" in error and "clock" not in error, error


@pytest.mark.parametrize("replacement_at, accepted", [(11.0, True), (10.0, True), (9.3, False)])
def test_across_prefixes_the_stamps_decide_as_before(store, replacement_at, accepted):
    base = store.ob(1.0)
    old = store.ob(10.0)
    replacement = store.dv(replacement_at, base)
    r = store.retract(old, replacement)
    assert ("error" not in r) is accepted, r
    if not accepted:
        assert "clock" in r["error"] and "create the replacement again" in r["error"], r
        stamps = [store.sql("SELECT created_at FROM nodes WHERE id = ?", n)[0][0] for n in (replacement, old)]
        assert f"(at {stamps[0]} and {stamps[1]})" in r["error"], r  # in the order the sentence names the nodes


def test_numbers_are_compared_as_numbers(store):
    before = store.core.created_before
    assert before("ob_9999", "b", "ob_10000", "a") and not before("ob_10000", "a", "ob_9999", "b")


PAIRS = [("ob_0001", "ob_0002"), ("ob_9999", "ob_10000"), ("ob_0007", "ob_0007"), ("ob_0001", "dv_0002"),
         ("ob_x1", "ob_0002"), ("ob_", "ob_0001"), ("plain", "plain2"), ("ob_1_2", "ob_1_3"), ("_1", "_2"),
         ("ob_\u0661", "ob_0002")]


@pytest.mark.parametrize("stamps", [("a", "b"), ("b", "a"), ("a", "a")])
@pytest.mark.parametrize("pair", PAIRS + [(b, a) for a, b in PAIRS])
def test_the_sql_form_gives_the_same_answer_as_the_function(store, pair, stamps):
    conn = sqlite3.connect(":memory:")
    try:
        got = conn.execute(
            f"SELECT {store.core.created_before_sql('s', 't')} FROM (SELECT ? AS id, ? AS created_at) s, "
            "(SELECT ? AS id, ? AS created_at) t", (pair[0], stamps[0], pair[1], stamps[1])).fetchone()[0]
    finally:
        conn.close()
    assert bool(got) is store.core.created_before(pair[0], stamps[0], pair[1], stamps[1])


# --- the two rules together are not one order ---------------------------------------------------------------------

EDGES = [("tk_0002", "tk_0001"), ("qu_0001", "tk_0002"), ("tk_0001", "qu_0001")]  # (replacement, replaced)


@pytest.mark.parametrize("first_verb", ["supersede", "retract"])
@pytest.mark.parametrize("order", list(itertools.permutations(range(3))))
def test_no_circle_of_replacements_after_a_clock_step(store, order, first_verb):
    """Three nodes: by the rule each one is older than the next. Whichever two replacements come first, the
    third is refused because its replacement is no longer current."""
    stamps = {"tk_0001": 10.7, "tk_0002": 10.0, "qu_0001": 10.3}
    for node_id, at in stamps.items():
        store.node(node_id, "task" if node_id.startswith("tk") else "question", at)
    for new, old in EDGES:
        assert not store.core.created_before(
            new, str(stamps[new]), old, str(stamps[old])), "each edge alone passes the rule"
    results = []
    for i in order:
        new, old = EDGES[i]
        verb = store.supersede if first_verb == "supersede" and i == 0 else store.retract  # supersede keeps the type
        results.append(verb(old, new))
    refused = [r["error"] for r in results if "error" in r]
    assert refused and "is not current" in refused[-1], results
    replaced = store.sql("SELECT COUNT(*) FROM edges WHERE relation IN ('supersedes', 'retracts')")[0][0]
    assert replaced == 3 - len(refused) < 3


def test_a_circle_with_a_derivation_in_it_is_never_among_current_nodes(store):
    """A known limit, found in the design read: after a clock step a retract whose replacement has another prefix may
    name an older node (the stamps decide, as before #4019). With the supersede before it, three stored edges then form
    a circle. Two of its nodes are no longer current, so the graph of current nodes stays free of circles."""
    other = store.ob(1.0)
    observation = store.ob(10.5)
    first = store.dv(10.7, observation)
    second = store.dv(10.0, other)  # after the step
    assert "error" not in store.supersede(old=first, new=second)
    assert "error" not in store.retract(second, observation)
    circle = [(first, "derives_from", observation), (observation, "retracts", second), (second, "supersedes", first)]
    for edge in circle:
        assert store.sql("SELECT COUNT(*) FROM edges WHERE source_id = ? AND relation = ? AND target_id = ?",
                         *edge)[0][0] == 1, edge
    conn = store.core._get_db()
    try:
        report = importlib.import_module("engram_dag_conformance").check_dag_conformance(conn)
    finally:
        conn.close()
    assert report["cycle_found"] is False
    assert json.loads(store.stats._diagnose_impl())["structure"]["dag_violations"] == 0


# --- the two reports ----------------------------------------------------------------------------------------------

def _reports(store, caplog):
    count = json.loads(store.stats._diagnose_impl())["structure"]["dag_violations"]
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        conn = store.core._get_db()
        try:
            store.core._run_db_one_time_setup(conn)
        finally:
            conn.close()
    return count, [m for m in caplog.messages if "DAG violation" in m]


def test_an_accepted_pair_is_not_reported(store, caplog):
    old, new = store.ob(10.0), store.ob(9.3)
    assert "error" not in store.supersede(old, new)
    assert _reports(store, caplog) == (0, [])


def test_a_pair_against_the_id_order_is_reported(store, caplog):
    """Stamps that look right do not hide it."""
    a, b = store.node("tk_0001", "task", 11.0), store.node("tk_0002", "task", 10.0)
    store.sql("INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, 'subtask_of', ?)",
              a, b, store.core._now())
    count, lines = _reports(store, caplog)
    assert count == 1 and len(lines) == 1


# --- two processes ------------------------------------------------------------------------------------------------

def test_two_connections_number_in_the_order_they_write(store):
    """The second connection cannot draw a number while the first has drawn one and not committed."""
    store.ob(1.0)
    first, second = store.core._get_db(), store.core._get_db()
    try:
        second.execute("PRAGMA busy_timeout = 50")
        one = store.core._next_id(first, "observation_factual")
        with pytest.raises(sqlite3.OperationalError):
            store.core._next_id(second, "observation_factual")
        first.commit()
        two = store.core._next_id(second, "observation_factual")
        second.commit()
    finally:
        first.close()
        second.close()
    # The stamps say the opposite of the numbers; the larger number is the replacement, in one direction only.
    for node_id, at in ((one, 10.7), (two, 10.0)):
        store.node(node_id, "observation_factual", at)
    refused = store.supersede(old=two, new=one)
    assert "was created before" in refused.get("error", ""), refused
    accepted = store.supersede(old=one, new=two)
    assert "error" not in accepted, accepted
