"""#4271 (part of): a partial covering index for the calibration read.

`engram_stats._confidence_by_type` reads one number from each live, confidence-bearing node, but had to
load the whole wide row to get it. `idx_nodes_calibration` holds exactly the columns that read needs,
under the read's own filter. It is created by the every-start setup (`_run_db_one_time_setup`) once some
row matches that filter, with no `user_version` change: a failed build costs a slow read, never a start.

Contract (written before the implementation). Each cell says what makes it red.

  C1  PLAN PIN. The statements `_confidence_by_type` really sends (captured off the connection) plan as
      `COVERING INDEX idx_nodes_calibration`, all-time and day window, with no statistics, fresh ANALYZE
      and stale statistics. Red: index absent; filter reworded (its own control cell).
  C2  CONFINEMENT. No registered read template changes its plan when the index is added. Red: an index
      other statements also pick up (the wide, unfiltered one is the control cell).
  C3  SAME ANSWERS with and without the index, on rows including retracted, superseded and
      NULL-confidence nodes, against values computed here in plain Python.
  C4  FRESH = UPGRADED: same index name and SQL, same `user_version`. Red: index only on fresh stores,
      a version bump.
  C5  A FAILED BUILD IS HARMLESS, `setup_via_owner` off and on: `user_version` unchanged, setup returns,
      one stderr line names the index, the owner starts. Red: the exception gets out, silent failure.
  C6  THE NEXT START BUILDS IT; a further run builds nothing and prints nothing about it.
  C7  NO MATCHING ROW, NO INDEX, no stderr; a later start creates it once a row matches. Red: unconditional
      build. The nap cell is why: SQLite 3.45.1 writes no statistics row for an empty index, so every nap
      would re-analyze.
  C8  AN EXISTING INDEX STAYS, whatever the rows say. Red: a drop when nothing matches.
  C9  A FAILED PROBE is one stderr line and setup returns. Red: the exception gets out, silent failure.

C2 covers the registered read templates only (`engramd_read_templates.json`), not the other static
statements on `nodes`: no enumeration of those exists in this repository. Its stale statistics describe
1500 rows; see the tiny-statistics cell for why.

No timing assertions: the plan is the contract.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import statistics
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_ENGRAM = str(REPO_ROOT / "src" / "engram")
_TESTS_DIR = str(Path(__file__).resolve().parent)
for _p in (_SRC_ENGRAM, _TESTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from conftest import fresh_module  # noqa: E402
from _owner_platform import requires_linux_owner  # noqa: E402

import engram_core  # noqa: E402
import engram_lifecycle  # noqa: E402
import engram_stats  # noqa: E402
import engramd_client as ec  # noqa: E402
import engramd_owner as eo  # noqa: E402
import engramd_read_registry as registry  # noqa: E402

TEMPLATES = REPO_ROOT / "src" / "engram" / "engramd_read_templates.json"
INDEX_ROWS_SQL = "SELECT name, sql FROM sqlite_master WHERE type='index' ORDER BY name"
NOW = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
STATS_STATES = ["no_stat1", "analyzed", "stale_stat1"]
BAD_SQL = "CREATE INDEX IF NOT EXISTS idx_nodes_calibration ON nodes(no_such_column)"


# ----------------------------------------------------------------- helpers


def _const(core, name: str):
    if not hasattr(core, name):
        pytest.fail(f"engram_core.{name} is missing: the calibration index is not implemented")
    return getattr(core, name)


def _new_core(home: Path):
    """A fresh engram_core pointed at `home`: what a newly started process sees."""
    core = fresh_module(engram_core)
    core._configure_paths(str(home))
    core._ensure_data_dir()
    return core


@pytest.fixture
def home(monkeypatch):
    d = tempfile.mkdtemp(prefix="ci-")  # short: the owner's AF_UNIX socket lives under it
    monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")
    monkeypatch.delenv("ENGRAM_SKIP_PRE_MIGRATION_BACKUP", raising=False)
    try:
        yield Path(d)
    finally:
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def core(home):
    """A store built by the real ladder."""
    mod = _new_core(home)
    mod._get_db().close()
    return mod


def _open(core) -> sqlite3.Connection:
    conn = sqlite3.connect(str(core.DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def _query(core, sql, params=()):
    conn = sqlite3.connect(str(core.DB_PATH))
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _execute(core, *statements):
    conn = sqlite3.connect(str(core.DB_PATH))
    try:
        for sql in statements:
            conn.execute(sql)
        conn.commit()
    finally:
        conn.close()


def _setup(core):
    """The every-start setup again, on the store as it is now."""
    conn = _open(core)
    try:
        core._run_db_one_time_setup(conn)
        conn.commit()
    finally:
        conn.close()


def _version(core) -> int:
    return _query(core, "PRAGMA user_version")[0][0]


def _index_names(core) -> list:
    return [n for n, _ in _query(core, INDEX_ROWS_SQL)]


def _plan(core, sql, params=()) -> list:
    return [r[3] for r in _query(core, "EXPLAIN QUERY PLAN " + sql, params)]


def _ts(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _insert(core, rows):
    """rows: (id, type, confidence, created_at, is_current, status)."""
    conn = sqlite3.connect(str(core.DB_PATH))
    try:
        conn.executemany(
            "INSERT INTO nodes (id, type, claim, confidence, created_at, is_current, status) "
            "VALUES (?, ?, 'claim', ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def _rows(n: int, prefix: str = "n") -> list:
    """Mixed rows over every confidence-bearing type: live, retracted, superseded, NULL confidence,
    NULL status, and ages on both sides of each stats window."""
    types = list(engram_stats._CONFIDENCE_BEARING_TYPES) + ["question"]
    ages_h = [1, 30, 200, 900]
    out = []
    for i in range(n):
        conf = None if i % 11 == 0 else ((i * 7) % 90 + 10) / 100
        status = ["active", None, "retracted", "active", "superseded"][i % 5]
        current = 0 if i % 13 == 0 else 1  # 13: coprime with the type cycle, so every type has live rows
        created = _ts(NOW - timedelta(hours=ages_h[(i // 3) % 4], seconds=i))
        out.append((f"{prefix}{i:05d}", types[i % len(types)], conf, created, current, status))
    return out


def _populate(core, stats: str, stale_rows: int = 0):
    """`stale_rows` 0: stale statistics describe a tiny, one-type, all-retracted table. Otherwise they
    describe that many mixed rows."""
    assert not _query(core, "SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'"), "never ANALYZEd"
    if stats == "stale_stat1":
        _insert(core, _rows(stale_rows, "s") if stale_rows else
                [(f"s{i}", "axiom", 0.5, _ts(NOW), 1, "retracted") for i in range(20)])
        _execute(core, "ANALYZE")
    _insert(core, _rows(3000))
    _execute(core, _const(core, "CALIBRATION_INDEX_SQL"))  # not setup: it rewrites some seeded rows
    if stats == "analyzed":
        _execute(core, "ANALYZE")


class _Recorder:
    """Stands in for the connection and keeps every (sql, params) the function sends."""

    def __init__(self, conn):
        self.conn = conn
        self.sent: list = []

    def execute(self, sql, params=()):
        self.sent.append((sql, list(params)))
        return self.conn.execute(sql, params)


def _captured(core, mode: str) -> list:
    conn = sqlite3.connect(str(core.DB_PATH))
    try:
        rec = _Recorder(conn)
        engram_stats._confidence_by_type(rec, *engram_stats._window_for_mode(mode, NOW))
    finally:
        conn.close()
    assert len(rec.sent) == len(engram_stats._CONFIDENCE_BEARING_TYPES), rec.sent
    return rec.sent


def _uses_index(core, plan: list) -> bool:
    return any(f"COVERING INDEX {_const(core, 'CALIBRATION_INDEX_NAME')}" in d for d in plan)


# ----------------------------------------------------------------- C1


@pytest.mark.parametrize("stats", STATS_STATES)
@pytest.mark.parametrize("mode", ["all", "1-turn"])
def test_c1_the_sent_statements_plan_the_covering_index(core, stats, mode):
    _populate(core, stats)
    for sql, params in _captured(core, mode):
        plan = _plan(core, sql, params)
        assert _uses_index(core, plan), f"{mode}/{stats}: {sql!r} plans as {plan}"


@pytest.mark.parametrize("stats", STATS_STATES)
@pytest.mark.parametrize("mode", ["all", "1-turn"])
def test_c1_control_a_reworded_filter_loses_the_index(core, stats, mode):
    """The same answer, spelled differently, is no longer implied by the index's filter. (`<>` for
    `!=` would NOT do: SQLite parses the two identically.)"""
    _populate(core, stats)
    old = "(status IS NULL OR status != 'retracted')"
    for sql, params in _captured(core, mode):
        assert sql.count(old) == 1, sql
        reworded = sql.replace(old, "coalesce(status, '') != 'retracted'")
        assert not _uses_index(core, _plan(core, reworded, params)), reworded


# ----------------------------------------------------------------- C2


def _templates() -> list:
    return [e["sql"] for e in json.loads(TEMPLATES.read_text())["templates"]]


def _template_plans(core) -> dict:
    conn = sqlite3.connect(str(core.DB_PATH))
    try:
        return {
            sql: [r[3] for r in conn.execute(
                "EXPLAIN QUERY PLAN " + sql, [None] * registry._scanner_placeholder_count(sql))]
            for sql in _templates()
        }
    finally:
        conn.close()


def _changed_plans(core, stats: str, create_sql: str, stale_rows: int = 1500) -> list:
    """Templates whose plan differs between the store without and with `create_sql`'s index."""
    name = _const(core, "CALIBRATION_INDEX_NAME")
    _populate(core, stats, stale_rows)
    _execute(core, f"DROP INDEX IF EXISTS {name}")
    if stats == "analyzed":
        _execute(core, "ANALYZE")
    without = _template_plans(core)
    _execute(core, create_sql)
    assert name in _index_names(core)
    if stats == "analyzed":
        _execute(core, "ANALYZE")
    with_index = _template_plans(core)
    assert len(without) == len(_templates()) > 0
    return [(sql, without[sql], with_index[sql]) for sql in without if without[sql] != with_index[sql]]


@pytest.mark.parametrize("stats", STATS_STATES)
def test_c2_no_registered_read_template_changes_its_plan(core, stats):
    assert _changed_plans(core, stats, _const(core, "CALIBRATION_INDEX_SQL")) == []


@pytest.mark.parametrize("stats", STATS_STATES)
def test_c2_control_the_wide_index_changes_template_plans(core, stats):
    wide = (f"CREATE INDEX {_const(core, 'CALIBRATION_INDEX_NAME')} "
            "ON nodes(type, confidence, created_at, is_current, status, id)")
    assert _changed_plans(core, stats, wide) != []


def test_c2_under_tiny_stale_statistics_no_template_picks_the_new_index(core):
    """Why C2's stale statistics describe more than 1000 rows. SQLite raises a table's row estimate to
    about 1000 when an index on it has no statistics row, so on a table whose statistics say fewer, ANY
    newly added index (an unrelated one too) changes other statements' plans. The bound that holds there:
    none of the changed plans is one that uses this index."""
    name = _const(core, "CALIBRATION_INDEX_NAME")
    changed = _changed_plans(core, "stale_stat1", _const(core, "CALIBRATION_INDEX_SQL"), stale_rows=0)
    assert not [(sql, after) for sql, _, after in changed if any(name in d for d in after)]


# ----------------------------------------------------------------- C3


def _expected(rows: list, mode: str) -> dict:
    hours = {"all": None, "1-turn": 24, "7-turn": 168, "30-turn": 720}[mode]
    cutoff = None if hours is None else _ts(NOW - timedelta(hours=hours))
    out: dict = {}
    for ntype in engram_stats._CONFIDENCE_BEARING_TYPES:
        vals = sorted(
            conf for _, t, conf, created, current, status in rows
            if t == ntype and current == 1 and status != "retracted" and conf is not None
            and (cutoff is None or created >= cutoff)
        )
        if not vals:
            continue
        cuts = statistics.quantiles(vals, n=100, method="inclusive") if len(vals) > 1 else vals * 99
        out[ntype] = {"n": len(vals), "mean": round(sum(vals) / len(vals), 3)}
        out[ntype].update({f"p{p}": cuts[p - 1] for p in (25, 50, 75, 90, 95)})  # unrounded
    return out


def _assert_matches(got: dict, expected: dict):
    """`n` and `mean` exactly. A percentile must be a two-decimal rounding of the unrounded value: a value
    that sits on a half (0.935) may round either way, because two correct float formulas differ there."""
    assert got.keys() == expected.keys()
    for mode in expected:
        have, want = got[mode]["by_type"], expected[mode]["by_type"]
        assert have.keys() == want.keys(), mode
        for ntype, stats in want.items():
            assert have[ntype].keys() == stats.keys()
            for key, value in stats.items():
                if key.startswith("p"):
                    value = pytest.approx(value, abs=0.005 + 1e-9)
                assert have[ntype][key] == value, (mode, ntype, key)


def test_c3_same_answers_with_and_without_the_index(core):
    name = _const(core, "CALIBRATION_INDEX_NAME")
    rows = _rows(1200)
    assert any(r[2] is None for r in rows) and any(r[4] == 0 for r in rows)
    assert any(r[5] == "retracted" for r in rows) and any(r[5] is None for r in rows)
    _insert(core, rows)
    _execute(core, _const(core, "CALIBRATION_INDEX_SQL"))  # not setup: it rewrites some seeded rows

    def answers():
        conn = sqlite3.connect(str(core.DB_PATH))
        try:
            return engram_stats.confidence_by_type(conn, engram_stats.STATS_MODES, NOW)
        finally:
            conn.close()

    expected = {m: {"by_type": _expected(rows, m)} for m in engram_stats.STATS_MODES}
    for m in expected:  # a type with no live row would leave its answers unchecked
        assert set(expected[m]["by_type"]) == set(engram_stats._CONFIDENCE_BEARING_TYPES), m
    assert name in _index_names(core)
    assert _uses_index(core, _plan(core, *_captured(core, "all")[0]))
    with_index = answers()
    _execute(core, f"DROP INDEX {name}")
    without_index = answers()
    assert with_index == without_index
    _assert_matches(with_index, expected)


# ----------------------------------------------------------------- C4


def test_c4_a_fresh_store_and_an_upgraded_one_end_with_the_same_index(core, home):
    name = _const(core, "CALIBRATION_INDEX_NAME")
    assert name == "idx_nodes_calibration"  # the ruled name
    _insert(core, _rows(50))
    _setup(core)
    fresh = _query(core, INDEX_ROWS_SQL)
    assert name in [n for n, _ in fresh]
    assert _version(core) == core.LATEST_SCHEMA_VERSION

    # the file an earlier build left behind: schema 12, no such index, with rows in it
    _execute(core, f"DROP INDEX {name}", "PRAGMA user_version = 12")
    upgraded = _new_core(home)
    upgraded._get_db().close()
    assert _query(upgraded, INDEX_ROWS_SQL) == fresh  # same names AND same SQL
    assert _version(upgraded) == 12


# ----------------------------------------------------------------- C5 / C6


def _as_before_the_index(core):
    """A current-schema store that does not have the index yet."""
    _execute(core, "DROP INDEX IF EXISTS idx_nodes_calibration")
    _insert(core, _rows(50))


def _owner_starts(home: Path):
    """Start a real owner and prove it answers on its socket; then stop it."""
    owner = eo.EngramdOwner(home, request_deadline=2.0)
    owner.start(install_signal_handlers=False)
    try:
        pinged = ec.read("ping", {}, timeout=5.0, socket_path=ec.socket_path_for_home(home))
        assert isinstance(pinged, ec.Ok), pinged
    finally:
        owner.stop()


def _set_flag(home: Path, flag: bool):
    (home / "config.json").write_text(json.dumps({"engramd": {"setup_via_owner": flag}}))


def _start(home: Path, via_owner: bool, monkeypatch, *, broken: bool):
    """One start of the seat. Flag ON: the owner runs setup. Flag OFF: the server runs setup, then
    the owner starts. `broken` makes only the calibration statement fail."""
    _set_flag(home, via_owner)
    core = _new_core(home)
    with monkeypatch.context() as m:
        if broken:
            m.setattr(core, "CALIBRATION_INDEX_SQL", BAD_SQL, raising=False)
        if not via_owner:
            core._get_db().close()
        _owner_starts(home)
    return core


def _index_lines(err: str) -> list:
    return [line for line in err.splitlines() if "idx_nodes_calibration" in line]


@pytest.mark.owner_schema_gate_real
@requires_linux_owner
@pytest.mark.parametrize("via_owner", [False, True], ids=["flag_off", "flag_on"])
def test_c5_c6_a_failed_build_is_harmless_and_the_next_start_builds_it(
    core, home, monkeypatch, capsys, via_owner
):
    _as_before_the_index(core)
    before = _version(core)
    capsys.readouterr()

    failed = _start(home, via_owner, monkeypatch, broken=True)  # returns: the owner started
    lines = _index_lines(capsys.readouterr().err)
    assert len(lines) == 1 and "FAILED" in lines[0], lines
    assert _version(failed) == before
    assert "idx_nodes_calibration" not in _index_names(failed)

    # C6: a normal start builds it
    built = _start(home, via_owner, monkeypatch, broken=False)
    assert "idx_nodes_calibration" in _index_names(built)
    assert _version(built) == before
    assert _index_lines(capsys.readouterr().err) == []
    rootpage = "SELECT rootpage FROM sqlite_master WHERE name='idx_nodes_calibration'"
    built_at = _query(built, rootpage), _query(built, "PRAGMA schema_version")

    # and a further one changes nothing
    again = _start(home, via_owner, monkeypatch, broken=False)
    assert (_query(again, rootpage), _query(again, "PRAGMA schema_version")) == built_at
    assert _index_lines(capsys.readouterr().err) == []


def test_c5_setup_itself_returns_when_the_engine_refuses_the_build(core, capsys):
    """The same, on the function itself, with a real engine-level refusal (not a patched string)."""
    name = _const(core, "CALIBRATION_INDEX_NAME")
    _as_before_the_index(core)
    before = _version(core)
    conn = _open(core)
    conn.set_authorizer(
        lambda action, arg1, *_: sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_CREATE_INDEX and arg1 == name else sqlite3.SQLITE_OK
    )
    capsys.readouterr()
    try:
        core._run_db_one_time_setup(conn)  # must not raise
    finally:
        conn.set_authorizer(None)
        conn.close()
    lines = _index_lines(capsys.readouterr().err)
    assert len(lines) == 1 and "FAILED" in lines[0], lines
    assert _version(core) == before
    assert name not in _index_names(core)


def test_c6_setup_builds_once_then_does_nothing(core, capsys):
    name = _const(core, "CALIBRATION_INDEX_NAME")
    _as_before_the_index(core)
    creates: list = []

    def run():
        conn = _open(core)

        def watch(action, arg1, *_):
            if action == sqlite3.SQLITE_CREATE_INDEX and arg1 == name:
                creates.append(arg1)
            return sqlite3.SQLITE_OK

        conn.set_authorizer(watch)
        try:
            core._run_db_one_time_setup(conn)
        finally:
            conn.set_authorizer(None)
            conn.close()

    capsys.readouterr()
    run()
    assert creates == [name] and name in _index_names(core)
    run()
    assert creates == [name]  # no second build
    assert _index_lines(capsys.readouterr().err) == []


# ----------------------------------------------------------------- C7 / C8 / C9


def _unmatched_rows() -> list:
    """One row per way of falling outside the index's filter."""
    ts = _ts(NOW)
    return [
        ("u-retracted", "axiom", 0.5, ts, 1, "retracted"),
        ("u-superseded", "axiom", 0.5, ts, 0, "active"),
        ("u-no-confidence", "question", None, ts, 1, "active"),
    ]


@pytest.mark.parametrize("rows", [[], _unmatched_rows()], ids=["empty", "only_unmatched"])
def test_c7_no_matching_row_means_no_index_until_one_exists(core, capsys, rows):
    name = _const(core, "CALIBRATION_INDEX_NAME")
    _insert(core, rows)
    capsys.readouterr()
    _setup(core)
    assert name not in _index_names(core)
    assert _index_lines(capsys.readouterr().err) == []

    _insert(core, [("m", "axiom", 0.5, _ts(NOW), 1, None)])
    _setup(core)
    assert name in _index_names(core)


def test_c7_a_nap_on_a_store_with_no_matching_row_leaves_drifted_stats_alone(core):
    lc = fresh_module(engram_lifecycle)
    lc.core._configure_paths(str(core.DB_PATH.parent))
    _insert(core, [(f"a{i}", "axiom", None, _ts(NOW), 1, "active") for i in range(400)])
    _setup(core)
    # SQLite >= 3.46 writes a "0 0" row for an empty partial index and 3.45.1 writes none. Delete it,
    # so this cell meets the older engine's statistics on every version.
    _execute(core, "ANALYZE", "DELETE FROM sqlite_stat1 WHERE idx='idx_nodes_calibration'")
    _insert(core, [(f"b{i}", "axiom", None, _ts(NOW), 1, "active") for i in range(800)])
    rows_seen = "SELECT stat FROM sqlite_stat1 WHERE idx='idx_nodes_created_at'"
    before = _query(core, rows_seen)
    assert before[0][0].split()[0] == "400"
    lc._checkpoint_internal("t", advance_turn=False)
    assert _query(core, rows_seen) == before, "the nap ran a full ANALYZE"


def test_c8_an_existing_index_stays_when_no_row_matches(core):
    name = _const(core, "CALIBRATION_INDEX_NAME")
    _execute(core, _const(core, "CALIBRATION_INDEX_SQL"))
    _insert(core, _unmatched_rows())
    before = _query(core, INDEX_ROWS_SQL)
    _setup(core)
    assert name in _index_names(core)
    assert _query(core, INDEX_ROWS_SQL) == before


def test_c9_a_failing_probe_does_not_stop_setup(core, monkeypatch, capsys):
    name = _const(core, "CALIBRATION_INDEX_NAME")
    _as_before_the_index(core)
    before = _version(core)
    monkeypatch.setattr(core, "CALIBRATION_INDEX_WHERE", "no_such_column = 1", raising=False)
    capsys.readouterr()
    _setup(core)  # must not raise
    lines = _index_lines(capsys.readouterr().err)
    assert len(lines) == 1 and "FAILED" in lines[0], lines
    assert name not in _index_names(core)
    assert _version(core) == before
