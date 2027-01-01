"""engram#5100 slice 2: the narrow projection writer (`engram_snapshot_narrow`).

Contract (cells written before the implementation; each was seen red against a stub):

N1  The built file's tables and columns equal `NARROW_SCHEMA` exactly, both ways.
N2  Canary: a unique string planted in every store column outside `INPUT_ALLOWLIST` (and in
    the allowlisted text columns that only yield a flag) is nowhere in the built file's raw
    bytes; no -wal / -shm / -journal beside it.
N3  Read audit, by BEHAVIOUR: a build whose query also reads `claim`, or `nodes_fts`, raises
    and publishes nothing; shrinking the allowlist by any one entry makes the build raise
    (so every entry is needed); the connection's authorizer is gone afterwards.
N4  Surrogates: `sid` is exactly 1..N, every edge / marker sid resolves, two builds of one
    store differ in assignment but not in the multiset of node rows apart from `sid`.
N5  Agreement with the readers on one fixture and one frozen clock: presence flags vs the
    health measurements, calibration vs `get_calibration_data`, window counts and the marker
    histogram vs the engine, edit counts and health trend vs `viz.data.health`; with rows
    exactly at, 1 s before and 1 s after each cutoff.
N6  Enum keys: a reasoning_type / source_class / quote_type / type outside its enum lands
    under `unrecognized`; valid keys keep their own; defaults as in calibration.py; the
    enums are read from where they are defined (a value added there is honoured).
N6b One reference time: a clock that advances on every call changes nothing.
N7  One transaction: a node + edge inserted by another connection mid-build show up in the
    built file as neither or both; a build entered inside a transaction raises.
N8  `publish_narrow`: view != narrow is refused with `view_not_narrow`; a narrow config in a
    correctly-moded directory publishes a file that passes N1 and N2.
"""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import engram_confidence as ec  # noqa: E402
import engram_core as core  # noqa: E402
import engram_snapshot_narrow as nr  # noqa: E402
import engram_snapshot_publish as sp  # noqa: E402
from health import engine as health_engine  # noqa: E402
from health import measurements as hm  # noqa: E402
from test_snapshot_publish_5100 import _cfg, _mkdir  # noqa: E402
from viz.data import calibration as viz_cal  # noqa: E402
from viz.data import health as viz_health  # noqa: E402
from viz.data import snapshot_reader  # noqa: E402
import viz_snapshot_fixtures as fx  # noqa: E402
from snapshot_conn_guard_5176 import snapshot_conn_guard, track  # noqa: E402,F401

DENIED = "prohibited|not authorized"  # SQLite's two words for an authorizer refusal
CANARY = "CNRY-7f3c91ab-DO-NOT-LEAK"
NOW = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)
FMT = "%Y-%m-%dT%H:%M:%SZ"


def _z(dt):
    return dt.strftime(FMT)


C24 = NOW - timedelta(hours=24)
C168 = NOW - timedelta(hours=168)
SEC = timedelta(seconds=1)


class _FrozenDT(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz is not None else NOW.replace(tzinfo=None)


# --- the fixture store (the project's real schema) -----------------------------------------


def _insert(c, table, **cols):
    names = ",".join(cols)
    c.execute(f"INSERT INTO {table} ({names}) VALUES ({','.join('?' * len(cols))})",
              list(cols.values()))


def _nid(i, canary):
    return f"ob_{canary}_{i:03d}" if canary else f"n{i:03d}"


def _make_store(tmp_path, *, canary=None, name="store"):
    """A real-schema store with ~50 nodes; returns (db_path, owner-style connection)."""
    d = Path(tmp_path) / name
    d.mkdir()
    orig = core.DATA_DIR
    os.environ.setdefault("ENGRAM_NO_EMBEDDINGS", "1")
    core._configure_paths(str(d))
    try:
        core._ensure_data_dir()
        core._get_db().close()
    finally:
        core._configure_paths(orig)
    db = str(d / "knowledge.db")
    c = track(sqlite3.connect(db))
    c.row_factory = sqlite3.Row
    cn = canary or "x"

    summaries = ["a paraphrase", "", "  \n\t ", None]
    keywords = ['["alpha","beta"]', "[]", "not json at all", '{"k": 1}', None, ""]
    if canary:
        summaries[0] = f"summary {canary}"
        keywords[0] = f'["{canary}"]'
        keywords[2] = f"{canary} not json"
        keywords[3] = f'{{"k": "{canary}"}}'
    evidences = [f"ev_{cn}", "", None]

    def node(i, ntype, created, *, conf=0.8, current=1, status="active", qt=None, meta=None,
             sc_meta=True):
        _insert(
            c, "nodes",
            id=_nid(i, canary), type=ntype, created_at=created, confidence=conf,
            is_current=current, status=status, quote_type=qt,
            claim=f"claim {cn}", quoted_text=f"quote {cn}", interpretation=f"interp {cn}",
            source_url=f"https://{cn}.example/x", source_title=cn, source_domain=cn,
            source_date=cn, source_accessed=cn, content_snippet=cn, logical_chain=cn,
            predicted_event=cn, resolution_timeframe=cn, resolved_by=cn,
            supersedes=cn, superseded_by=cn, confidence_history=cn,
            memory_status=cn, source_type=cn, reported_state=cn, trigger_text=cn,
            categorical_tag=cn, nudge_source=cn, ctx_claude_md_sha=cn, ctx_skill_md_sha=cn,
            ctx_session_id=cn, question_category=cn, question_lacks=cn,
            last_assessed_at=cn, focused_at=cn, focus_reason=cn, trust_tier=cn,
            trust_signal_kind=cn, standpoint_author_id=cn, standpoint_collection_id=cn,
            standpoint_override_tag=cn, standpoint_lineage=cn, standpoint_architecture=cn,
            fs_class=cn,
            lifetime=cn,
            embedding=(f"emb {cn}" if i % 2 else None),
            recall_summary=summaries[i % len(summaries)],
            recall_keywords=keywords[i % len(keywords)],
            evidence_id=evidences[i % len(evidences)],
            metadata=meta,
        )

    base = _z(NOW - timedelta(days=3))
    old = _z(NOW - timedelta(days=30))
    i = 0
    qts = ["hard_data", "official_statement", "attributed_analysis", "editorial",
           "unnamed_source", "personal_communication", "counterfactual_inference"]
    scs = ["external", "introspective", "user_stated", None, "BAD", "[1]", None]
    for k in range(14):
        i += 1
        sc = scs[k % len(scs)]
        if sc is None:
            meta = None if k % 2 else json.dumps({"other": cn})
        elif sc == "BAD":
            meta = json.dumps("just a string")  # valid JSON, not an object (the store's CHECK)
        elif sc == "[1]":
            meta = "[1]"
        else:
            meta = json.dumps({"source_class": sc, "extra": cn})
        node(i, "observation_factual", base if k % 3 else old, conf=0.35 + 0.05 * k,
             qt=qts[k % len(qts)], meta=meta, current=0 if k == 5 else 1,
             status="retracted" if k == 7 else "active")
    rts = ["deductive_modus_ponens", "inductive_generalization", "abductive_best_explanation",
           None, "authority_expert", "inductive_analogy", "deductive_conjunction"]
    for k in range(10):
        i += 1
        rt = rts[k % len(rts)]
        meta = (json.dumps({"reasoning_type": rt, "extra": cn}) if rt
                else json.dumps({"x": cn}))  # no reasoning_type: the legacy_untyped default
        if k == 8:
            meta = None  # NULL metadata: excluded by the reader's metadata filter
        node(i, "derivation", base if k % 2 else old, conf=0.4 + 0.05 * k, meta=meta)
    for t, n in (("conjecture", 3), ("lesson", 3), ("axiom", 2), ("definition", 2)):
        for k in range(n):
            i += 1
            node(i, t, base, conf=0.5 + 0.1 * k, meta=json.dumps({"x": cn}))
    for t in ("question", "question", "evidence", "person"):
        i += 1
        node(i, t, base, conf=None, current=1)
    # boundary rows: exactly at, one second before and after each cutoff
    for label, cut in (("24", C24), ("168", C168)):
        for delta in (-SEC, timedelta(0), SEC):
            i += 1
            node(i, "observation_factual", _z(cut + delta), conf=0.6 + 0.01 * i,
                 qt="hard_data", meta=json.dumps({"source_class": "external"}))
    # a fractional-second stamp one half second after the 24 h cutoff: the readers compare it
    # as a STRING ('.' sorts before 'Z'), so it is OUT of the window although later in time
    i += 1
    node(i, "observation_factual", C24.strftime("%Y-%m-%dT%H:%M:%S") + ".500Z", conf=0.77,
         qt="editorial", meta=json.dumps({"source_class": "introspective"}))
    n_nodes = i

    ids = [_nid(k, canary) for k in range(1, n_nodes + 1)]
    rels = ["supported_by", "supersedes", "contradicts", "derives_from"]
    for k in range(12):
        _insert(c, "edges", source_id=ids[k], target_id=ids[k + 5], relation=rels[k % 4],
                created_at=_z(NOW - timedelta(hours=k)), metadata=json.dumps({"n": cn}))
    for j, delta in enumerate((-SEC, timedelta(0), SEC)):
        _insert(c, "edges", source_id=ids[0], target_id=ids[30 + j], relation="supersedes",
                created_at=_z(C24 + delta), metadata=json.dumps({"n": cn}))
    _insert(c, "edges", source_id=ids[0], target_id="ghost-node", relation="supported_by",
            created_at=_z(NOW), metadata=None)

    def marker(node_id, event, created, *, status="pending", op="supersede"):
        _insert(c, "cascade_markers", node_id=node_id, cascade_event=event, root_node=cn,
                root_op=op, status=status, created_at=created, resolution_replacement_id=cn,
                resolved_at=(cn if status == "resolved" else None))

    for k, delta in enumerate((timedelta(days=7), timedelta(days=8) - SEC,
                               timedelta(days=8), timedelta(days=8) + SEC,
                               timedelta(days=130), timedelta(0), -timedelta(days=2))):
        marker(ids[k], f"ev{k}", _z(NOW - delta), op="retract" if k % 2 else "supersede")
    marker(ids[0], "ev_res", _z(NOW), status="resolved")
    marker(ids[1], "ev_bad", "not-a-date")
    marker(ids[5], "ev_noncur", _z(NOW - timedelta(days=40)))  # node k=5 is not current
    c.execute("PRAGMA foreign_keys=OFF")
    marker("ghost-node", "ev_ghost", _z(NOW - timedelta(days=2)))

    edit_cut = (NOW - timedelta(days=7)).isoformat()
    edit_stamps = [
        edit_cut, edit_cut.replace("+00:00", "Z"), (NOW - timedelta(days=7, seconds=1)).isoformat(),
        (NOW - timedelta(days=7) + SEC).isoformat(), (NOW - timedelta(days=2)).isoformat(),
        _z(NOW - timedelta(days=2)), _z(NOW - timedelta(days=1)), _z(NOW - timedelta(days=1)),
        _z(NOW - timedelta(days=40)),
    ]
    for k, ts in enumerate(edit_stamps):
        _insert(c, "edit_history", timestamp=ts, turn=k, action=("created", "superseded")[k % 2],
                node_id=ids[k], node_type=cn, details=json.dumps({"d": cn}))

    for k in range(25):
        m = {"health_score": 60 + k, "structure": {"total_current": 100 + k, "junk": cn},
             "free_text": cn}
        if k == 24:
            m = {"free_text": cn}  # missing keys: the reader defaults them to 0
        _insert(c, "diagnostic_history", timestamp=f"2026-11-{k + 1:02d}T10:{k:02d}:00Z",
                turn=k, checkpoint_mode="nap", metrics=json.dumps(m))
    c.commit()
    return db, c


@pytest.fixture
def store(tmp_path):
    db, c = _make_store(tmp_path)
    try:
        yield db, c
    finally:
        c.close()


@pytest.fixture
def canary_store(tmp_path):
    db, c = _make_store(tmp_path, canary=CANARY)
    try:
        yield db, c
    finally:
        c.close()


@pytest.fixture
def frozen_readers(monkeypatch):
    monkeypatch.setattr(viz_cal, "datetime", _FrozenDT)
    monkeypatch.setattr(health_engine, "datetime", _FrozenDT)


def _build(conn, tmp_path, name="out.db", now=NOW):
    out = str(Path(tmp_path) / name)
    nr.write_narrow(conn, out, now=now)
    return out


def _ref(conn, tmp_path):
    """The reader oracle: the viz readers now take an open snapshot, so the reference for the
    narrow file is the OWN view of the same store, published by the real own writer and opened
    through viz's own-view reader (engram#5100 slice 4). The own view carries the full store
    columns, so calibration is still recomputed from the nodes and the readers' windows still
    apply; the edit counts and the health trend are the own writer's tables."""
    home = Path(tmp_path) / "store"
    fx.publish_own(home, conn, now=NOW)
    return snapshot_reader.open_own(str(home), uid=os.getuid(), now=NOW)


def _rows(path, table):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        cols = [r[1] for r in c.execute(f"PRAGMA table_info({table})")]
        return [dict(zip(cols, r)) for r in c.execute(f"SELECT * FROM {table}")]
    finally:
        c.close()


def _schema_of(path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        out = {}
        for (name,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                 "AND name NOT LIKE 'sqlite_%'"):
            out[name] = tuple((r[1], r[2]) for r in c.execute(f"PRAGMA table_info({name})"))
        extra = c.execute("SELECT type, name FROM sqlite_master WHERE type NOT IN ('table')"
                          ).fetchall()
        return out, extra
    finally:
        c.close()


def _assert_schema_exact(path):
    got, extra = _schema_of(path)
    want = {t: tuple(cols) for t, cols in nr.NARROW_SCHEMA.items()}
    assert got == want
    assert extra == []


def _assert_no_sidecars(path):
    for s in ("-wal", "-shm", "-journal"):
        assert not os.path.lexists(path + s), s


def _assert_no_canary(path):
    data = Path(path).read_bytes()
    assert CANARY.encode() not in data
    assert b"CNRY" not in data


# --- N1 -------------------------------------------------------------------------------------


def test_n1_schema_equals_narrow_schema_exactly(store, tmp_path):
    db, c = store
    _assert_schema_exact(_build(c, tmp_path))


def test_n1_schema_is_the_spec_table():
    assert {t: tuple(n for n, _ in cols) for t, cols in nr.NARROW_SCHEMA.items()} == {
        "nodes": ("sid", "type", "status", "is_current", "confidence", "quote_type",
                  "has_evidence", "has_embedding", "has_recall_summary",
                  "has_recall_keywords"),
        "edges": ("source_sid", "target_sid", "relation"),
        "cascade_markers": ("node_sid", "root_op"),
        "cascade_age_histogram": ("label", "count"),
        "window_counts": ("name", "count"),
        "calibration": ("window", "dimension", "key", "n", "mean", "p25", "p50", "p75", "p90",
                        "p95"),
        "edit_counts": ("day", "action", "count"),
        "health_trend": ("turn", "timestamp", "health_score", "total_current"),
        "stats_state": ("state",),
        "stats_window": ("name", "window_start", "window_end", "first_turn", "last_turn"),
        "snapshot_meta": ("view", "schema_version", "built_at", "interval_minutes"),
    }


def test_n1_the_check_catches_an_extra_table_or_column(store, tmp_path):
    db, c = store
    out = _build(c, tmp_path)
    x = track(sqlite3.connect(out))
    x.execute("ALTER TABLE nodes ADD COLUMN claim TEXT")
    x.commit()
    x.close()
    with pytest.raises(AssertionError):
        _assert_schema_exact(out)
    x = track(sqlite3.connect(out))
    x.execute("CREATE TABLE extra_t (v TEXT)")
    x.commit()
    x.close()
    with pytest.raises(AssertionError):
        _assert_schema_exact(out)


# --- N2 -------------------------------------------------------------------------------------


def test_n2_canary_scan_finds_a_planted_canary():
    """Positive control: the byte scan used below can say no."""
    p = Path(tempfile.mkdtemp()) / "c.db"
    x = track(sqlite3.connect(p))
    x.execute("CREATE TABLE t (v TEXT)")
    x.execute("INSERT INTO t VALUES (?)", (CANARY,))
    x.commit()
    x.close()
    with pytest.raises(AssertionError):
        _assert_no_canary(str(p))
    shutil.rmtree(p.parent)


def test_n2_canary_in_every_off_list_column_is_absent_from_the_file(canary_store, tmp_path):
    db, c = canary_store
    # the fixture really holds the canary where the cell claims (control on the fixture)
    held = c.execute("SELECT COUNT(*) FROM nodes WHERE claim LIKE ? AND metadata LIKE ? "
                     "AND recall_summary LIKE ? AND id LIKE ?",
                     (f"%{CANARY}%",) * 4).fetchone()[0]
    assert held > 0
    for table, col in (("edit_history", "details"), ("edit_history", "node_id"),
                       ("edit_history", "node_type"), ("diagnostic_history", "metrics"),
                       ("edges", "metadata"), ("cascade_markers", "root_node"),
                       ("cascade_markers", "resolution_replacement_id")):
        assert c.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} LIKE ?",
                         (f"%{CANARY}%",)).fetchone()[0] > 0, (table, col)
    cols = [r[1] for r in c.execute("PRAGMA table_info(nodes)") if r[2] == "TEXT"]
    for col in cols:
        if ("nodes", col) not in nr.INPUT_ALLOWLIST:
            n = c.execute(f"SELECT COUNT(*) FROM nodes WHERE {col} LIKE ?",
                          (f"%{CANARY}%",)).fetchone()[0]
            assert n > 0, col
    # canary under the two metadata keys the calibration reads
    c.execute("UPDATE nodes SET metadata = ? WHERE type='observation_factual' AND "
              "id LIKE '%_001'", (json.dumps({"source_class": CANARY}),))
    c.execute("UPDATE nodes SET metadata = ? WHERE type='derivation' AND id LIKE '%_015'",
              (json.dumps({"reasoning_type": CANARY}),))
    # canary as an edge's relation (the store has no CHECK on edges.relation; the build is
    # what bounds it)
    c.execute("UPDATE edges SET relation = ? WHERE rowid = (SELECT MIN(rowid) FROM edges)",
              (CANARY,))
    c.commit()
    assert c.execute("SELECT COUNT(*) FROM edges WHERE relation = ?", (CANARY,)).fetchone()[0]
    out = _build(c, tmp_path)
    _assert_no_canary(out)
    _assert_no_sidecars(out)
    _assert_schema_exact(out)
    # and the build did not simply skip the store: the flags are populated
    assert any(r["has_recall_summary"] for r in _rows(out, "nodes"))
    assert any(r["has_recall_keywords"] for r in _rows(out, "nodes"))


def test_n2_no_record_timestamp_in_any_table(store, tmp_path):
    db, c = store
    out = _build(c, tmp_path)
    data = Path(out).read_bytes()
    stamps = set()
    for table in ("nodes", "edges", "cascade_markers"):
        stamps |= {r[0] for r in c.execute(f"SELECT created_at FROM {table}")}
    stamps -= {_z(NOW)}
    assert len(stamps) > 20
    for s_ in stamps:
        assert s_.encode() not in data, s_
    assert [r["built_at"] for r in _rows(out, "snapshot_meta")] == [_z(NOW)]


# --- N3 -------------------------------------------------------------------------------------


def _publish_dir(tmp_path, name="pubdir"):
    d = _mkdir(tmp_path, name)
    return d, _cfg(d)


def test_n3_a_query_that_also_reads_claim_fails_the_build_and_publishes_nothing(
        store, tmp_path, monkeypatch):
    db, c = store
    d, cfg = _publish_dir(tmp_path)
    monkeypatch.setattr(nr, "_SQL_NODES", nr._SQL_NODES + " WHERE claim IS NOT 'zzz'")
    res = nr.publish_narrow(cfg, c, now=NOW)
    assert not res.ok and res.reason == "writer_failed"
    assert re.search(DENIED, res.detail)
    assert not os.path.lexists(os.path.join(d, "latest.db"))


def test_n3_a_query_that_reads_nodes_fts_fails_the_build_and_publishes_nothing(
        store, tmp_path, monkeypatch):
    db, c = store
    d, cfg = _publish_dir(tmp_path)
    monkeypatch.setattr(
        nr, "_SQL_NODES",
        nr._SQL_NODES + " WHERE EXISTS (SELECT 1 FROM nodes_fts WHERE claim IS NOT 'zzz')")
    res = nr.publish_narrow(cfg, c, now=NOW)
    assert not res.ok and res.reason == "writer_failed"
    assert re.search(DENIED, res.detail)
    assert not os.path.lexists(os.path.join(d, "latest.db"))


def test_n3_a_table_added_later_is_refused_not_merely_unlisted(store, tmp_path, monkeypatch):
    db, c = store
    c.execute("CREATE TABLE brand_new_later (secret TEXT)")
    c.execute("INSERT INTO brand_new_later VALUES ('s')")
    c.commit()
    monkeypatch.setattr(nr, "_SQL_EDGES",
                        nr._SQL_EDGES + " WHERE EXISTS (SELECT 1 FROM brand_new_later "
                                        "WHERE secret IS NOT 'zzz')")
    with pytest.raises(sqlite3.DatabaseError, match=DENIED):
        _build(c, tmp_path)


def _allowlist_entries():
    return sorted(nr.INPUT_ALLOWLIST)


@pytest.mark.parametrize("entry", _allowlist_entries(), ids=lambda e: f"{e[0]}.{e[1]}")
def test_n3_every_allowlist_entry_is_needed(store, tmp_path, monkeypatch, entry):
    """Shrinking the allowlist by one entry breaks the build: the list is exact, not padded."""
    db, c = store
    monkeypatch.setattr(nr, "INPUT_ALLOWLIST", frozenset(nr.INPUT_ALLOWLIST - {entry}))
    with pytest.raises(sqlite3.DatabaseError, match=DENIED):
        _build(c, tmp_path)


def test_n3_the_allowlist_never_names_record_text_columns():
    off = {"claim", "quoted_text", "interpretation", "source_url", "source_title",
           "content_snippet", "logical_chain", "predicted_event", "trust_tier",
           "reported_state", "trigger_text", "categorical_tag", "nudge_source", "details",
           "node_type"}
    assert not {col for _, col in nr.INPUT_ALLOWLIST} & off
    assert ("nodes", "claim") not in nr.INPUT_ALLOWLIST
    assert not any(t == "nodes_fts" for t, _ in nr.INPUT_ALLOWLIST)


def test_n3_the_connection_is_usable_unrestricted_after_a_build_and_after_a_failure(
        store, tmp_path, monkeypatch):
    db, c = store
    _build(c, tmp_path)
    assert c.execute("SELECT claim FROM nodes LIMIT 1").fetchone() is not None
    assert not c.in_transaction
    monkeypatch.setattr(nr, "_SQL_NODES", nr._SQL_NODES + " WHERE claim IS NOT 'zzz'")
    with pytest.raises(sqlite3.DatabaseError, match=DENIED):
        _build(c, tmp_path, name="again.db")
    assert c.execute("SELECT claim FROM nodes LIMIT 1").fetchone() is not None
    assert not c.in_transaction


def test_n3_a_function_outside_the_builds_own_set_is_refused(store, tmp_path, monkeypatch):
    db, c = store
    monkeypatch.setattr(nr, "_SQL_EDGES", nr._SQL_EDGES + " WHERE randomblob(1) IS NOT NULL")
    with pytest.raises(sqlite3.DatabaseError, match=DENIED):
        _build(c, tmp_path)


# --- N4 -------------------------------------------------------------------------------------


def test_n4_sids_are_exactly_1_to_n_and_every_reference_resolves(store, tmp_path):
    db, c = store
    out = _build(c, tmp_path)
    nodes = _rows(out, "nodes")
    sids = [r["sid"] for r in nodes]
    n_store = c.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
    assert sorted(sids) == list(range(1, n_store + 1))
    sidset = set(sids)
    edges = _rows(out, "edges")
    assert len(edges) == c.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
    for e in edges:
        assert e["source_sid"] in sidset
        assert e["target_sid"] in sidset or e["target_sid"] is None
    assert sum(1 for e in edges if e["target_sid"] is None) == 1  # the ghost endpoint
    markers = _rows(out, "cascade_markers")
    assert len(markers) == c.execute(
        "SELECT COUNT(*) FROM cascade_markers WHERE status='pending'").fetchone()[0]
    for m in markers:
        assert m["node_sid"] in sidset or m["node_sid"] is None
    assert sum(1 for m in markers if m["node_sid"] is None) == 1


def test_n4_row_order_does_not_replay_the_stores_insertion_order(store, tmp_path):
    db, c = store
    out = _build(c, tmp_path)
    got = [(r["type"], r["confidence"], r["status"]) for r in _rows(out, "nodes")]
    store_order = [(r[0], None if r[1] is None else round(r[1], 2), r[2]) for r in c.execute(
        "SELECT type, confidence, status FROM nodes ORDER BY rowid")]  # confidence: 2 dp
    assert sorted(map(repr, got)) == sorted(map(repr, store_order))
    assert got != store_order


def test_n4_two_builds_differ_in_sids_but_not_in_node_rows(store, tmp_path):
    db, c = store
    assert c.execute("SELECT COUNT(*) FROM nodes").fetchone()[0] >= 20
    a = _build(c, tmp_path, "a.db")
    b = _build(c, tmp_path, "b.db")
    strip = lambda path: sorted(  # noqa: E731
        repr(tuple((k, v) for k, v in sorted(r.items()) if k != "sid"))
        for r in _rows(path, "nodes"))
    assert strip(a) == strip(b)
    ea = [(r["source_sid"], r["target_sid"], r["relation"]) for r in _rows(a, "edges")]
    eb = [(r["source_sid"], r["target_sid"], r["relation"]) for r in _rows(b, "edges")]
    assert ea != eb
    assert [r["sid"] for r in _rows(a, "nodes")] != [r["sid"] for r in _rows(b, "nodes")] or ea != eb


def test_n4_surrogates_are_a_permutation_not_sorted_order():
    seen = {tuple(nr._new_surrogates(30)) for _ in range(5)}
    assert all(sorted(p) == list(range(1, 31)) for p in seen)
    assert len(seen) > 1
    assert any(list(p) != sorted(p) for p in seen)


# --- N5 -------------------------------------------------------------------------------------


def _claim_bearing_flag_zero_counts(path):
    cb = set(core.CLAIM_BEARING_TYPES)
    rows = [r for r in _rows(path, "nodes") if r["is_current"] == 1 and r["type"] in cb]
    return (sum(1 for r in rows if not r["has_recall_summary"]),
            sum(1 for r in rows if not r["has_recall_keywords"]),
            sum(1 for r in rows if not r["has_embedding"]))


def test_n5_presence_flags_agree_with_the_health_measurements(store, tmp_path, frozen_readers):
    db, c = store
    out = _build(c, tmp_path)
    s, k, e = _claim_bearing_flag_zero_counts(out)
    assert s == hm.m_claim_bearing_without_recall_summary(c) > 0
    assert k == hm.m_claim_bearing_without_recall_keywords(c) > 0
    assert e == hm.m_claim_bearing_null_embedding(c) > 0


def test_n5_flag_rules_per_row(store, tmp_path):
    db, c = store
    out = _build(c, tmp_path)
    want = {}
    for r in c.execute("SELECT id, recall_summary, recall_keywords, evidence_id, embedding "
                       "FROM nodes"):
        summ = r["recall_summary"]
        try:
            kw = json.loads(r["recall_keywords"]) if r["recall_keywords"] else None
        except ValueError:
            kw = None
        want[r["id"]] = (int(summ is not None and bool(summ.strip())),
                         int(isinstance(kw, list) and len(kw) > 0),
                         int(r["evidence_id"] is not None), int(r["embedding"] is not None))
    got = sorted((r["has_recall_summary"], r["has_recall_keywords"], r["has_evidence"],
                  r["has_embedding"]) for r in _rows(out, "nodes"))
    assert got == sorted(want.values())
    # the whitespace-only summary and the malformed keywords are really in the fixture
    assert any(v[0] == 0 for v in want.values()) and any(v[1] == 0 for v in want.values())
    assert any(r[0] and not r[0].strip() for r in c.execute(
        "SELECT recall_summary FROM nodes"))  # a whitespace-only summary is in the fixture


def test_n5_calibration_rows_equal_the_readers_output(store, tmp_path, frozen_readers):
    db, c = store
    out = _build(c, tmp_path)
    ref = viz_cal.get_calibration_data(_ref(c, tmp_path))
    assert "error" not in ref
    want = []
    for window in ("corpus", "this_turn", "rolling_7"):
        for dim in ("by_type", "by_quote_type", "by_reasoning_type", "by_source_class"):
            for key, st in ref[window][dim].items():
                want.append((window, dim, key, st["n"], st.get("mean"), st.get("p25"),
                             st.get("p50"), st.get("p75"), st.get("p90"), st.get("p95")))
    got = [(r["window"], r["dimension"], r["key"], r["n"], r["mean"], r["p25"], r["p50"],
            r["p75"], r["p90"], r["p95"]) for r in _rows(out, "calibration")]
    assert sorted(got, key=repr) == sorted(want, key=repr)
    # the windows really differ (so a wrong cutoff cannot pass by accident)
    ns = {w: sum(st["n"] for st in ref[w]["by_type"].values())
          for w in ("corpus", "this_turn", "rolling_7")}
    assert ns["corpus"] > ns["rolling_7"] > ns["this_turn"] > 0
    assert any(r["n"] == 0 and r["mean"] is None for r in _rows(out, "calibration"))


def test_n5_by_type_keys_are_the_readers_and_node_types(store, tmp_path, frozen_readers):
    db, c = store
    ref = viz_cal.get_calibration_data(_ref(c, tmp_path))
    assert tuple(ref["corpus"]["by_type"]) == tuple(nr._CONFIDENCE_BEARING_TYPES)
    assert set(nr._CONFIDENCE_BEARING_TYPES) <= set(core.VALID_NODE_TYPES)


def test_n5_window_counts_and_marker_histogram_equal_the_engine(store, tmp_path,
                                                                 frozen_readers):
    db, c = store
    out = _build(c, tmp_path)
    act = health_engine._activity_diagnostics(c)
    wc = {r["name"]: r["count"] for r in _rows(out, "window_counts")}
    assert wc == {"nodes_created_last_24h": act["nodes_created_last_24h"],
                  "supersede_edges_last_24h": act["supersede_edges_last_24h"]}
    assert wc["nodes_created_last_24h"] > 0 and wc["supersede_edges_last_24h"] > 0
    ref = health_engine._cascade_marker_age_diagnostics(c, 0)["histogram_turns"]
    got = {r["label"]: r["count"] for r in _rows(out, "cascade_age_histogram")}
    assert got == ref
    assert sum(ref.values()) >= 6
    # the marker-age day boundary is exercised: 7 d and 8 d - 1 s fall in 0-7, 8 d in 8-14
    assert ref["0-7"] >= 3 and ref["8-14"] >= 2 and ref["121+"] >= 1


def test_n5_boundary_rows_at_each_cutoff(store, tmp_path, frozen_readers):
    """Rows exactly at, 1 s before, 1 s after each cutoff, plus a fractional stamp."""
    db, c = store
    out = _build(c, tmp_path)
    wc = {r["name"]: r["count"] for r in _rows(out, "window_counts")}

    def at_least(cut):
        return c.execute("SELECT COUNT(*) FROM nodes WHERE created_at >= ?",
                         (cut,)).fetchone()[0]

    expect = at_least(_z(C24))
    assert wc["nodes_created_last_24h"] == expect
    assert at_least(_z(C24 - SEC)) > expect > at_least(_z(C24 + SEC))  # a shifted cutoff shows
    cal = {(r["window"], r["dimension"], r["key"]): r for r in _rows(out, "calibration")}
    sql = ("SELECT COUNT(*) FROM nodes WHERE type = 'observation_factual' AND is_current = 1 "
           "AND (status IS NULL OR status != 'retracted') AND confidence IS NOT NULL "
           "AND created_at >= ?")
    for window, cut in (("this_turn", C24), ("rolling_7", C168)):
        n = c.execute(sql, (_z(cut),)).fetchone()[0]
        assert cal[(window, "by_type", "observation_factual")]["n"] == n
        assert c.execute(sql, (_z(cut - SEC),)).fetchone()[0] > n
        assert c.execute(sql, (_z(cut + SEC),)).fetchone()[0] < n


def test_n5_edit_counts_and_health_trend_equal_viz_health(store, tmp_path, frozen_readers):
    db, c = store
    out = _build(c, tmp_path)
    ref = viz_health.get_health_data(_ref(c, tmp_path))
    assert "error" not in ref, ref
    want = sorted((day, act, n) for day, acts in ref["edit_by_day"].items()
                  for act, n in acts.items())
    got = sorted((r["day"], r["action"], r["count"]) for r in _rows(out, "edit_counts"))
    assert got == want and want
    want_t = [(t["turn"], t["timestamp"], t["health_score"], t["total_nodes"])
              for t in ref["health_trend"]]
    got_t = [(r["turn"], r["timestamp"], r["health_score"], r["total_current"])
             for r in _rows(out, "health_trend")]
    assert got_t == want_t and len(want_t) == 20
    assert want_t[-1][2] == 0 and want_t[-1][3] == 0  # the keys-missing row defaults to 0


def test_n5_edit_cutoff_is_the_readers_string_compare(store, tmp_path, frozen_readers):
    db, c = store
    out = _build(c, tmp_path)
    cut = (NOW - timedelta(days=7)).isoformat()
    n_total = sum(r["count"] for r in _rows(out, "edit_counts"))
    n_ref = c.execute("SELECT COUNT(*) FROM edit_history WHERE timestamp > ?",
                      (cut,)).fetchone()[0]
    assert n_total == n_ref


def test_n5_node_rows_carry_the_stores_values(store, tmp_path):
    db, c = store
    out = _build(c, tmp_path)
    want = sorted((r["type"], r["status"], r["is_current"], r["confidence"], r["quote_type"])
                  for r in c.execute("SELECT type, status, is_current, confidence, quote_type "
                                     "FROM nodes"))
    got = sorted((r["type"], r["status"], r["is_current"], r["confidence"], r["quote_type"])
                 for r in _rows(out, "nodes"))
    key = lambda t: tuple("" if v is None else v for v in t)  # noqa: E731
    # nodes.confidence is rounded to 2 decimals in the file (round 6); the rest is as stored
    want = [(t, s, cur, None if cf is None else round(cf, 2), q) for t, s, cur, cf, q in want]
    assert sorted(got, key=key) == sorted(want, key=key)
    assert len(got) == len(want) > 40  # every node, current or not


# --- N6 -------------------------------------------------------------------------------------


def _enum_fixture(c):
    c.execute("UPDATE nodes SET quote_type = ? WHERE id = 'n002'", (CANARY,))
    c.execute("UPDATE nodes SET metadata = ? WHERE id = 'n003'",
              (json.dumps({"source_class": CANARY}),))
    c.execute("UPDATE nodes SET metadata = ? WHERE id = 'n016'",
              (json.dumps({"reasoning_type": CANARY}),))
    c.execute("UPDATE nodes SET metadata = ? WHERE id = 'n017'",
              (json.dumps({"reasoning_type": ["x"]}),))
    c.execute("UPDATE nodes SET metadata = ? WHERE id = 'n004'",
              (json.dumps({"source_class": None}),))
    c.execute("UPDATE nodes SET type = ? WHERE id = 'n027'", (CANARY,))
    c.commit()


def test_n6_off_enum_values_land_under_unrecognized_and_never_in_the_file(store, tmp_path):
    db, c = store
    _enum_fixture(c)
    out = _build(c, tmp_path)
    _assert_no_canary(out)
    cal = _rows(out, "calibration")
    keys = {(r["dimension"], r["key"]) for r in cal}
    assert ("by_reasoning_type", "unrecognized") in keys
    assert ("by_source_class", "unrecognized") in keys
    assert ("by_quote_type", "unrecognized") in keys
    rt = {r["key"] for r in cal if r["dimension"] == "by_reasoning_type"}
    sc = {r["key"] for r in cal if r["dimension"] == "by_source_class"}
    qt = {r["key"] for r in cal if r["dimension"] == "by_quote_type"}
    assert rt <= set(ec.REASONING_TYPES) | {"legacy_untyped", "unrecognized"}
    assert sc <= set(ec.VALID_SOURCE_CLASSES) | {"unrecognized"}
    assert qt <= set(ec.VALID_QUOTE_TYPES) | {"unrecognized"}
    assert "legacy_untyped" in rt and "external" in sc
    assert {r["type"] for r in _rows(out, "nodes")} <= set(core.VALID_NODE_TYPES) | {
        "unrecognized"}
    assert any(r["type"] == "unrecognized" for r in _rows(out, "nodes"))
    assert {r["quote_type"] for r in _rows(out, "nodes")} - {None} <= set(
        ec.VALID_QUOTE_TYPES) | {"unrecognized"}


def test_n6_valid_values_keep_their_own_keys_and_counts_add_up(store, tmp_path,
                                                               frozen_readers):
    db, c = store
    ref = viz_cal.get_calibration_data(_ref(c, tmp_path))["corpus"]
    _enum_fixture(c)
    out = _build(c, tmp_path)
    cal = {(r["window"], r["dimension"], r["key"]): r for r in _rows(out, "calibration")}
    for dim in ("by_reasoning_type", "by_source_class", "by_quote_type"):
        total = sum(r["n"] for (w, d, k), r in cal.items() if w == "corpus" and d == dim)
        assert total >= 1
    assert ("corpus", "by_source_class", "introspective") in cal
    assert ("corpus", "by_quote_type", "hard_data") in cal
    # the off-enum observation's confidence stays counted, under unrecognized
    sc_total = sum(r["n"] for (w, d, k), r in cal.items()
                   if w == "corpus" and d == "by_source_class")
    expect_sc = c.execute(
        "SELECT COUNT(*) FROM nodes WHERE type = 'observation_factual' AND is_current = 1 "
        "AND (status IS NULL OR status != 'retracted') AND confidence IS NOT NULL "
        "AND metadata IS NOT NULL").fetchone()[0]
    assert sc_total == expect_sc > sum(v["n"] for v in ref["by_source_class"].values())


def test_n6_the_enums_are_read_from_where_they_are_defined(store, tmp_path, monkeypatch):
    db, c = store
    c.execute("UPDATE nodes SET metadata = ? WHERE id = 'n016'",
              (json.dumps({"reasoning_type": "brand_new_kind"}),))
    c.execute("UPDATE nodes SET metadata = ? WHERE id = 'n003'",
              (json.dumps({"source_class": "brand_new_class"}),))
    c.execute("UPDATE nodes SET quote_type = 'brand_new_qt' WHERE id = 'n002'")
    c.execute("UPDATE nodes SET type = 'brand_new_type' WHERE id = 'n027'")
    c.commit()
    before = _build(c, tmp_path, "before.db")
    assert not any(r["key"] == "brand_new_kind" for r in _rows(before, "calibration"))
    monkeypatch.setattr(ec, "REASONING_TYPES", set(ec.REASONING_TYPES) | {"brand_new_kind"})
    monkeypatch.setattr(ec, "VALID_SOURCE_CLASSES",
                        set(ec.VALID_SOURCE_CLASSES) | {"brand_new_class"})
    monkeypatch.setattr(ec, "VALID_QUOTE_TYPES", set(ec.VALID_QUOTE_TYPES) | {"brand_new_qt"})
    monkeypatch.setattr(core, "VALID_NODE_TYPES", set(core.VALID_NODE_TYPES)
                        | {"brand_new_type"})
    after = _build(c, tmp_path, "after.db")
    keys = {r["key"] for r in _rows(after, "calibration")}
    assert {"brand_new_kind", "brand_new_class", "brand_new_qt"} <= keys
    assert "brand_new_type" in {r["type"] for r in _rows(after, "nodes")}


def test_n6_defaults_behave_as_in_calibration_py(store, tmp_path, frozen_readers):
    db, c = store
    out = _build(c, tmp_path)
    ref = viz_cal.get_calibration_data(_ref(c, tmp_path))["corpus"]
    assert "legacy_untyped" in ref["by_reasoning_type"] and "external" in ref["by_source_class"]
    cal = {(r["dimension"], r["key"]): r for r in _rows(out, "calibration")
           if r["window"] == "corpus"}
    assert cal[("by_reasoning_type", "legacy_untyped")]["n"] == \
        ref["by_reasoning_type"]["legacy_untyped"]["n"]
    assert cal[("by_source_class", "external")]["n"] == ref["by_source_class"]["external"]["n"]


def test_n6_the_empty_quote_type_is_skipped_like_the_reader(store, tmp_path, frozen_readers):
    db, c = store
    c.execute("UPDATE nodes SET quote_type = '' WHERE id = 'n001'")
    c.commit()
    out = _build(c, tmp_path)
    ref = viz_cal.get_calibration_data(_ref(c, tmp_path))["corpus"]["by_quote_type"]
    got = {r["key"]: r["n"] for r in _rows(out, "calibration")
           if r["window"] == "corpus" and r["dimension"] == "by_quote_type"}
    assert got == {k: v["n"] for k, v in ref.items()}


# --- N6b ------------------------------------------------------------------------------------


def test_n6b_the_build_reads_the_clock_once(store, tmp_path, monkeypatch):
    db, c = store
    monkeypatch.setattr(nr, "_new_surrogates", lambda n: list(range(n, 0, -1)))
    monkeypatch.setattr(nr, "_utcnow", lambda: NOW)
    fixed = nr.write_narrow(c, str(tmp_path / "fixed.db"))
    assert fixed is None
    ticks = {"n": 0}

    def advancing():
        ticks["n"] += 1
        return NOW + timedelta(hours=7 * ticks["n"])

    monkeypatch.setattr(nr, "_utcnow", advancing)
    nr.write_narrow(c, str(tmp_path / "adv.db"))
    assert ticks["n"] == 1
    a = (tmp_path / "fixed.db").read_bytes()
    b = (tmp_path / "adv.db").read_bytes()
    # the first tick is NOW + 7 h; build the reference at that same instant
    monkeypatch.setattr(nr, "_utcnow", lambda: NOW + timedelta(hours=7))
    nr.write_narrow(c, str(tmp_path / "ref.db"))
    assert b == (tmp_path / "ref.db").read_bytes()
    assert a != b  # the instant matters (so equality above is a real check)


# --- N7 -------------------------------------------------------------------------------------


def test_n7_a_write_by_another_connection_mid_build_is_neither_or_both(store, tmp_path,
                                                                        monkeypatch):
    db, c = store
    n0 = c.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
    e0 = c.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
    real = nr._authorizer
    fired = {"n": 0}

    def hooked(action, a1, a2, db_name, src):
        if action == sqlite3.SQLITE_READ and a1 == "edges" and fired["n"] == 0:
            fired["n"] = 1
            other = track(sqlite3.connect(db, timeout=0))
            other.execute("INSERT INTO nodes (id, type, created_at, is_current, status) "
                          "VALUES ('zz_new', 'lesson', '2026-12-09T11:00:00Z', 1, 'active')")
            other.execute("INSERT INTO edges (source_id, target_id, relation, created_at) "
                          "VALUES ('zz_new', 'n001', 'supported_by', '2026-12-09T11:00:00Z')")
            other.commit()
            other.close()
        return real(action, a1, a2, db_name, src)

    monkeypatch.setattr(nr, "_authorizer", hooked)
    out = _build(c, tmp_path)
    assert fired["n"] == 1
    dn = len(_rows(out, "nodes")) - n0
    de = len(_rows(out, "edges")) - e0
    assert dn == de and dn in (0, 1)
    # and the store really did change (the hook ran for real)
    assert c.execute("SELECT COUNT(*) FROM nodes").fetchone()[0] == n0 + 1


def test_n7_entry_inside_a_transaction_raises_and_leaves_it_alone(store, tmp_path):
    db, c = store
    c.execute("BEGIN")
    assert c.in_transaction
    with pytest.raises(RuntimeError, match="transaction"):
        _build(c, tmp_path)
    assert c.in_transaction
    c.execute("ROLLBACK")


def test_n7_a_failed_build_leaves_no_open_transaction(store, tmp_path, monkeypatch):
    db, c = store
    monkeypatch.setattr(nr, "_SQL_NODES", nr._SQL_NODES + " WHERE claim IS NOT 'zzz'")
    with pytest.raises(sqlite3.DatabaseError, match=DENIED):
        _build(c, tmp_path)
    assert not c.in_transaction


# --- file hygiene ---------------------------------------------------------------------------


def test_the_file_has_no_sidecars_and_is_a_single_closed_file(store, tmp_path):
    db, c = store
    out = _build(c, tmp_path)
    _assert_no_sidecars(out)
    x = track(sqlite3.connect(f"file:{out}?mode=ro", uri=True))
    assert x.execute("PRAGMA journal_mode").fetchone()[0] in ("delete", "off")
    x.close()


def test_plain_tuple_row_factory_connection_also_works(store, tmp_path):
    db, c = store
    plain = sqlite3.connect(db)
    try:
        out = _build(plain, tmp_path, "plain.db")
        _assert_schema_exact(out)
    finally:
        plain.close()


def test_naive_now_is_taken_as_utc(store, tmp_path):
    db, c = store
    a = _build(c, tmp_path, "a.db", now=NOW)
    b = _build(c, tmp_path, "b.db", now=NOW.replace(tzinfo=None))
    assert _rows(a, "window_counts") == _rows(b, "window_counts")
    assert _rows(a, "snapshot_meta") == _rows(b, "snapshot_meta")


# --- N8 -------------------------------------------------------------------------------------


def test_n8_view_must_be_narrow(store, tmp_path):
    db, c = store
    assert "view_not_narrow" in sp.REASONS
    d, cfg = _publish_dir(tmp_path)
    res = nr.publish_narrow(_cfg(d, view="full"), c, now=NOW)
    assert not res.ok and res.reason == "view_not_narrow"
    assert os.listdir(d) == []


def test_n8_disabled_config_is_slice_1s_disabled(store, tmp_path):
    db, c = store
    res = nr.publish_narrow(sp.PublishConfig(enabled=False), c, now=NOW)
    assert not res.ok and res.reason == "disabled"


def test_n8_a_narrow_config_publishes_a_file_that_passes_n1_and_n2(canary_store, tmp_path):
    db, c = canary_store
    d, cfg = _publish_dir(tmp_path)
    res = nr.publish_narrow(cfg, c, now=NOW)
    assert res.ok and res.reason == "published", res
    latest = os.path.join(d, "latest.db")
    _assert_schema_exact(latest)
    _assert_no_canary(latest)
    _assert_no_sidecars(latest)
    assert sorted(os.listdir(d)) == ["latest.db"]


def test_n8_a_failing_build_is_a_writer_refusal_and_leaves_the_destination(store, tmp_path):
    db, c = store
    d, cfg = _publish_dir(tmp_path)
    c.execute("BEGIN")
    res = nr.publish_narrow(cfg, c, now=NOW)
    c.execute("ROLLBACK")
    assert not res.ok and res.reason == "writer_failed" and "transaction" in res.detail
    assert os.listdir(d) == []


def test_module_is_stdlib_plus_project_only():
    import ast
    src = Path(nr.__file__).read_text()
    tree = ast.parse(src)
    tops = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            tops |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.module:
            tops.add(n.module.split(".")[0])
    stdlib = set(sys.stdlib_module_names)
    assert tops - stdlib <= {"engram_confidence", "engram_core",
                             "engram_snapshot_publish", "engram_snapshot_stats",
                             "health"}, tops - stdlib
    # no second connection to the store, and no real random in place of SystemRandom
    assert "sqlite3.connect" in src  # the OUTPUT file
    assert "SystemRandom" in src
    assert "import random" in src or "from random" in src
    _ = random


# --- round 2: engine function, relation enum, root_op, edge order, timestamp wording ---------


def test_r2_the_supersede_count_is_one_engine_function_the_writer_calls(store, tmp_path,
                                                                        monkeypatch):
    """The narrow writer does not carry its own copy of the engine's supersede-count query:
    it calls the engine's function (so the edge-liveness guard's one allow-list entry covers
    both, and no parameter-binding trick is needed to get past that guard)."""
    db, c = store
    cut = _z(NOW - timedelta(hours=24))
    want = c.execute("SELECT COUNT(*) FROM edges WHERE relation = 'supersedes' "
                     "AND created_at >= ?", (cut,)).fetchone()[0]
    assert want > 0
    assert health_engine.supersede_edges_since(c, cut) == want
    seen = []

    def fake(conn, cutoff_iso):
        seen.append(cutoff_iso)
        return 4242

    monkeypatch.setattr(health_engine, "supersede_edges_since", fake)
    out = _build(c, tmp_path)
    assert seen == [cut]  # called once, with the writer's own reference-time cutoff
    wc = {r["name"]: r["count"] for r in _rows(out, "window_counts")}
    assert wc["supersede_edges_last_24h"] == 4242


def test_r2_the_activity_diagnostics_use_the_same_engine_function(store, monkeypatch):
    db, c = store
    monkeypatch.setattr(health_engine, "supersede_edges_since", lambda conn, cutoff: 4243)
    assert health_engine._activity_diagnostics(c)["supersede_edges_last_24h"] == 4243


def test_r2_the_writer_holds_no_relation_parameter_binding():
    """No `relation = ?` anywhere in the writer: binding the relation as a parameter is the
    one shape the edge-liveness guard documents it cannot see."""
    src = Path(nr.__file__).read_text()
    assert not re.search(r"relation\s*(=|IN|in)\s*\(?\s*\?", src)
    assert "'supersedes'" not in src and '"supersedes"' not in src


def test_r2_edge_relations_are_checked_against_the_stores_enum(store, tmp_path):
    db, c = store
    c.execute("UPDATE edges SET relation = ? WHERE rowid = (SELECT MIN(rowid) FROM edges)",
              (CANARY,))
    c.commit()
    out = _build(c, tmp_path)
    _assert_no_canary(out)
    rels = [r["relation"] for r in _rows(out, "edges")]
    assert rels.count("unrecognized") == 1
    assert set(rels) - {"unrecognized"} <= set(core.VALID_RELATIONS)
    assert {"supersedes", "contradicts", "derives_from", "supported_by"} <= set(rels)


def test_r2_the_relation_enum_is_read_from_where_it_is_defined(store, tmp_path, monkeypatch):
    db, c = store
    c.execute("UPDATE edges SET relation = 'brand_new_relation' "
              "WHERE rowid = (SELECT MIN(rowid) FROM edges)")
    c.commit()
    assert "brand_new_relation" not in {r["relation"] for r in
                                        _rows(_build(c, tmp_path, "before.db"), "edges")}
    monkeypatch.setattr(core, "VALID_RELATIONS", set(core.VALID_RELATIONS)
                        | {"brand_new_relation"})
    assert "brand_new_relation" in {r["relation"] for r in
                                    _rows(_build(c, tmp_path, "after.db"), "edges")}


def test_r2_the_store_refuses_an_off_list_root_op(store, tmp_path):
    """cascade_markers.root_op is copied raw because the STORE bounds it (a CHECK in the
    table definition). Pin that: the fixture's store refuses an off-list value, and the same
    insert with a listed value is accepted (so the refusal is the CHECK, not another rule)."""
    db, c = store
    base = dict(node_id="n001", cascade_event="ev_probe", root_node="x", status="pending",
                created_at=_z(NOW))
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        _insert(c, "cascade_markers", root_op=CANARY, **base)
    c.rollback()
    _insert(c, "cascade_markers", root_op="retract", **base)
    c.rollback()
    out = _build(c, tmp_path)
    assert {r["root_op"] for r in _rows(out, "cascade_markers")} <= {"retract", "supersede"}


def test_r2_edges_and_markers_are_written_in_surrogate_order_not_store_order(store, tmp_path):
    db, c = store
    out = _build(c, tmp_path)
    edges = [(r["source_sid"], r["target_sid"], r["relation"]) for r in _rows(out, "edges")]
    assert len(edges) >= 15
    key = lambda e: (e[0] or 0, e[1] or 0, str(e[2]))  # noqa: E731
    assert edges == sorted(edges, key=key)
    markers = [(r["node_sid"], r["root_op"]) for r in _rows(out, "cascade_markers")]
    assert len(markers) >= 6
    assert markers == sorted(markers, key=lambda m: (m[0] or 0, str(m[1])))
    # control: the same edges in the STORE's order are not sorted by sid (the sids are a
    # random permutation), so a store-order write cannot pass the check above
    nodes_by_store = [r[0] for r in c.execute("SELECT id FROM nodes ORDER BY rowid")]
    sid_of = dict(zip(nodes_by_store, nr._new_surrogates(len(nodes_by_store))))
    store_edges = [(sid_of[s], sid_of.get(t), rel) for s, t, rel in c.execute(
        "SELECT source_id, target_id, relation FROM edges ORDER BY id")]
    assert store_edges != sorted(store_edges, key=key)


_TS_LIKE = re.compile(r"\d{4}-\d{2}-\d{2}")


def test_r2_dates_in_the_file_live_only_in_the_documented_columns(store, tmp_path):
    db, c = store
    out = _build(c, tmp_path)
    where = set()
    x = sqlite3.connect(f"file:{out}?mode=ro", uri=True)
    try:
        for table, cols in nr.NARROW_SCHEMA.items():
            for col, _t in cols:
                for (v,) in x.execute(f'SELECT "{col}" FROM "{table}"'):
                    if isinstance(v, str) and _TS_LIKE.search(v):
                        where.add((table, col))
    finally:
        x.close()
    trend = [r["timestamp"] for r in _rows(out, "health_trend") if r["timestamp"]]
    days = [r["day"] for r in _rows(out, "edit_counts") if r["day"]]
    # slice 5b: `stats_window` names the build time and the two window starts (the build's own clock,
    # not a record's), the way `snapshot_meta.built_at` does
    assert where == {("health_trend", "timestamp"), ("edit_counts", "day"),
                     ("snapshot_meta", "built_at"), ("stats_window", "window_start"),
                     ("stats_window", "window_end")}
    assert trend and all(re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", t) for t in trend)
    assert days and all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) for d in days)


def test_r2_the_docstring_says_exactly_which_timestamps_leave():
    doc = " ".join((nr.__doc__ or "").split())
    assert "No node, edge or marker timestamp leaves the store" in doc
    assert "`health_trend.timestamp` keeps the checkpoint time to the minute" in doc
    assert "`edit_counts.day` keeps the day" in doc
    assert "the health page displays exactly those" in doc
    assert "`snapshot_meta.built_at` is the build's own time" in doc


# =======================================================================================================================================
# Round 3: nodes.status and edit_history.action are bounded by what the CODE fixes, each with a
# drift cell that is shown able to fail.
#
#   nodes.status   -> STATUS_KEYS = every status literal the readers test; anything else is `other`
#   edit action    -> EDIT_ACTIONS = every literal the code writes; anything else is `other`
# =======================================================================================================================================

import ast  # noqa: E402

_SRC = Path(nr.__file__).resolve().parent
_READER_FILES = sorted((_SRC / "health").glob("*.py")) + [
    _SRC / "viz" / "data" / "health.py", _SRC / "viz" / "data" / "calibration.py",
    _SRC / "viz" / "data" / "health_v2.py"]

# nodes.status in SQL: `status = 'x'`, `status != 'x'`, `status [NOT] IN ('x', ...)`; a leading
# `n.` is the nodes alias, any other qualifier (cm. / m.) is cascade_markers' own column.
_SQL_STATUS_CMP = re.compile(r"(?<![\w.])(?:n\.)?status\s*(?:!=|<>|=)\s*'([^']*)'", re.I)
_SQL_STATUS_IN = re.compile(r"(?<![\w.])(?:n\.)?status\s+(?:NOT\s+)?IN\s*\(([^)]*)\)", re.I)


def _docstring_ids(tree):
    ids = set()
    for n in ast.walk(tree):
        if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = n.body
            if (body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                ids.add(id(body[0].value))
    return ids


def _strs(node):
    """The string constants of a Constant, or of a Tuple / List / Set of them."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return [e.value for e in node.elts
                if isinstance(e, ast.Constant) and isinstance(e.value, str)]
    return []


def _status_literals(source):
    """{literal: [line, ...]}: every nodes.status value a reader compares against, found in
    (a) SQL string literals (docstrings excluded), (b) `x["status"] ==/!=/in/not in <literals>`,
    (c) the resolved-status tuple of every `_resolution_rate(type, (...))` call.

    It does NOT see every way a reader can test a status: a parameter-bound `status = ?`, a
    placeholder `IN`, a local alias (`st = r["status"]`), `.get("status")`, attribute access,
    a reversed comparison, SQL built by concatenation or an f-string, or an alias other than
    `n.`. Today's readers use none of these; the scan is a drift check on the idioms they do
    use, not a proof that no reader tests another status."""
    tree = ast.parse(source)
    skip = _docstring_ids(tree)
    found: dict = {}

    def add(value, line):
        found.setdefault(value, []).append(line)

    for n in ast.walk(tree):
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in skip:
            for m in _SQL_STATUS_CMP.finditer(n.value):
                add(m.group(1), n.lineno)
            for m in _SQL_STATUS_IN.finditer(n.value):
                for lit in re.findall(r"'([^']*)'", m.group(1)):
                    add(lit, n.lineno)
        elif isinstance(n, ast.Compare):
            left = n.left
            if (isinstance(left, ast.Subscript) and isinstance(left.slice, ast.Constant)
                    and left.slice.value == "status"):
                for comp in n.comparators:
                    for lit in _strs(comp):
                        add(lit, n.lineno)
        elif isinstance(n, ast.Call):
            f = n.func
            if isinstance(f, ast.Name) and f.id == "_resolution_rate" and len(n.args) >= 2:
                for lit in _strs(n.args[1]):
                    add(lit, n.lineno)
    return found


def _reader_status_literals():
    out: dict = {}
    for p in _READER_FILES:
        for lit, lines in _status_literals(p.read_text()).items():
            out.setdefault(lit, []).extend((p.name, ln) for ln in lines)
    return out


def test_r3_status_keys_are_exactly_the_status_values_the_readers_test():
    found = _reader_status_literals()
    assert found, "the scan found nothing: the scan, not the readers, is broken"
    assert set(found) <= set(nr.STATUS_KEYS), {k: v for k, v in found.items()
                                               if k not in nr.STATUS_KEYS}
    assert set(nr.STATUS_KEYS) <= set(found), set(nr.STATUS_KEYS) - set(found)  # no stale key


def test_r3_the_status_scan_can_fail_on_a_planted_reader():
    base = _status_literals('X = "SELECT 1 FROM nodes WHERE status = \'retracted\'"')
    assert set(base) == {"retracted"}
    planted = _status_literals(
        'A = "SELECT 1 FROM nodes WHERE status = \'zz_new_one\'"\n'
        'B = "SELECT 1 FROM nodes n WHERE n.status NOT IN (\'open\', \'zz_new_two\')"\n'
        'C = "SELECT 1 FROM cascade_markers m WHERE m.status = \'pending\'"\n'
        'def f(rows, conn):\n'
        '    _ = [r for r in rows if r["status"] in ("zz_new_three", "active")]\n'
        '    return _resolution_rate("question", ("resolved", "zz_new_four"))\n')
    assert {"zz_new_one", "zz_new_two", "zz_new_three", "zz_new_four"} <= set(planted)
    assert "pending" not in planted  # another table's status column is not nodes.status
    # and the real drift cell turns red when handed such a reader
    assert not set(planted) <= set(nr.STATUS_KEYS)
    # a docstring that merely describes a query is not a reader
    assert not _status_literals('def f():\n    """WHERE status = \'zz_doc\'"""\n')


def test_r3_other_is_not_a_status_any_reader_tests():
    assert nr.OTHER == "other"
    assert nr.OTHER not in nr.STATUS_KEYS
    assert nr.OTHER not in _reader_status_literals()
    # the check can fail: a reader that tests 'other' is reported
    assert nr.OTHER in _status_literals(
        'A = "SELECT 1 FROM nodes WHERE status NOT IN (\'open\', \'other\')"')


def _plant_unlisted_statuses(c):
    """Every status the readers test (spelled out here, not taken from the module), the
    canary and another unlisted value, and NULL, on a node of each type the readers count."""
    n = 0
    for t in ("question", "conjecture", "prediction", "contradiction"):
        for st in (CANARY, "zz_unlisted", None, "active", "partially_resolved", "open",
                   "resolved", "supported", "refuted", "confirmed", "disconfirmed",
                   "retracted"):
            n += 1
            c.execute("INSERT INTO nodes (id, type, created_at, is_current, status) "
                      "VALUES (?, ?, ?, 1, ?)", (f"st_{t}_{n}", t, _z(NOW - timedelta(days=2)), st))
    c.commit()


# the readers' own status queries, as they run on the store; every column they use is in the
# file's `nodes` table too, so the same text runs on both
_READER_COUNTS = {
    "retracted": "SELECT COUNT(*) FROM nodes WHERE status = 'retracted'",
    "not_retracted_current": ("SELECT COUNT(*) FROM nodes WHERE is_current = 1 "
                              "AND (status IS NULL OR status != 'retracted')"),
    "q_not_open_active": ("SELECT COUNT(*) FROM nodes WHERE type = 'question' "
                          "AND status NOT IN ('open', 'active')"),
    "c_not_open_active": ("SELECT COUNT(*) FROM nodes WHERE type = 'conjecture' "
                          "AND status NOT IN ('open', 'active')"),
    "contradiction_open": ("SELECT COUNT(*) FROM nodes WHERE type = 'contradiction' "
                           "AND is_current = 1 AND status IN ('active', 'partially_resolved')"),
    "question_resolved": ("SELECT COUNT(*) FROM nodes WHERE type = 'question' "
                          "AND status IN ('resolved', 'partially_resolved')"),
    "conjecture_resolved": ("SELECT COUNT(*) FROM nodes WHERE type = 'conjecture' AND status "
                            "IN ('resolved', 'supported', 'refuted')"),
    "prediction_resolved": ("SELECT COUNT(*) FROM nodes WHERE type = 'prediction' AND status IN "
                            "('confirmed', 'disconfirmed', 'resolved', 'partially_resolved')"),
    "contradiction_resolved": ("SELECT COUNT(*) FROM nodes WHERE type = 'contradiction' "
                               "AND status IN ('resolved', 'partially_resolved')"),
}


def test_r3_every_reader_count_by_status_agrees_between_store_and_file(canary_store, tmp_path):
    db, c = canary_store
    _plant_unlisted_statuses(c)
    assert c.execute("SELECT COUNT(*) FROM nodes WHERE status = ?", (CANARY,)).fetchone()[0] >= 4
    out = _build(c, tmp_path)
    _assert_no_canary(out)
    f = sqlite3.connect(f"file:{out}?mode=ro", uri=True)
    try:
        for name, sql in _READER_COUNTS.items():
            assert f.execute(sql).fetchone()[0] == c.execute(sql).fetchone()[0], name
        # the planted rows are really counted by some of them (the agreement is not 0 == 0)
        assert c.execute(_READER_COUNTS["q_not_open_active"]).fetchone()[0] >= 2
        # per-status: listed values keep their own count, NULL stays NULL, the rest is `other`
        store_by = {}
        for (st,) in c.execute("SELECT status FROM nodes"):
            key = st if (st is None or st in nr.STATUS_KEYS) else nr.OTHER
            store_by[key] = store_by.get(key, 0) + 1
        file_by = {}
        for (st,) in f.execute("SELECT status FROM nodes"):
            file_by[st] = file_by.get(st, 0) + 1
        assert file_by == store_by
        for lit in ("active", "partially_resolved", "open", "resolved", "supported", "refuted",
                    "confirmed", "disconfirmed", "retracted"):  # spelled out, not the module's
            assert file_by.get(lit, 0) == c.execute(
                "SELECT COUNT(*) FROM nodes WHERE status = ?", (lit,)).fetchone()[0] > 0, lit
        assert file_by.get(nr.OTHER, 0) >= 8
        assert "zz_unlisted" not in file_by and CANARY not in file_by
    finally:
        f.close()


def test_r3_a_status_the_readers_test_is_kept_and_an_unlisted_one_is_other(store, tmp_path):
    db, c = store
    c.execute("UPDATE nodes SET status = 'zz_unlisted' WHERE id = 'n003'")
    c.execute("UPDATE nodes SET status = NULL WHERE id = 'n004'")
    c.commit()
    out = _build(c, tmp_path)
    got = {r["status"] for r in _rows(out, "nodes")}
    assert nr.OTHER in got and None in got and "zz_unlisted" not in got
    assert got - {None, nr.OTHER} <= set(nr.STATUS_KEYS)
    assert {"active", "retracted"} <= got


# --- the edit-history action ------------------------------------------------------------------

_INSERT_ACTION = re.compile(
    r"INTO\s+edit_history\s*\(([^)]*)\)\s*VALUES\s*\(([^)]*)\)", re.I | re.S)


def _action_literals(node):
    """The strings an action argument can be: a string, or a conditional between two strings;
    None for anything else."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if (isinstance(node, ast.IfExp) and isinstance(node.body, ast.Constant)
            and isinstance(node.body.value, str) and isinstance(node.orelse, ast.Constant)
            and isinstance(node.orelse.value, str)):
        return [node.body.value, node.orelse.value]
    return None


def _enclosing_functions(tree):
    owner: dict = {}

    def walk(node, fn):
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
            owner[id(child)] = inner
            walk(child, inner)
    walk(tree, None)
    return owner


def _log_edit_scan(source):
    """(literals {value: [line]}, bad [line]) over every call of a function named `_log_edit`
    (by AST: `_log_edit(...)` or `x._log_edit(...)`). The action is the second positional or
    the `action=` keyword. A string, or a conditional between two strings, is a literal;
    anything else is `bad`, except a call that forwards `*args` from inside a function that is
    itself named `_log_edit` (a wrapper; its own callers are scanned)."""
    tree = ast.parse(source)
    owner = _enclosing_functions(tree)
    lits: dict = {}
    bad: list = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        f = n.func
        name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
        if name != "_log_edit":
            continue
        arg = n.args[1] if len(n.args) >= 2 else next(
            (k.value for k in n.keywords if k.arg == "action"), None)
        if arg is None:
            if owner.get(id(n)) == "_log_edit" and any(isinstance(a, ast.Starred) for a in n.args):
                continue
            bad.append(n.lineno)
            continue
        vals = _action_literals(arg)
        if vals is None:
            bad.append(n.lineno)
            continue
        for v in vals:
            lits.setdefault(v, []).append(n.lineno)
    return lits, bad


def _direct_insert_scan(source):
    """Writers of edit_history that do not go through `_log_edit`, by their SQL text:
    (literals {value: [line]}, dynamic [(function name, line)]). The action is the entry of
    VALUES (...) at the position of `action` in the column list: a quoted literal is read; a
    `?` is dynamic (the value comes from a parameter)."""
    tree = ast.parse(source)
    owner = _enclosing_functions(tree)
    lits: dict = {}
    dynamic: list = []
    for n in ast.walk(tree):
        if not (isinstance(n, ast.Constant) and isinstance(n.value, str)):
            continue
        for m in _INSERT_ACTION.finditer(n.value):
            cols = [c.strip() for c in m.group(1).split(",")]
            vals = [v.strip() for v in m.group(2).split(",")]
            if "action" not in cols or len(cols) != len(vals):
                dynamic.append(("<unparsed>", n.lineno))
                continue
            v = vals[cols.index("action")]
            if len(v) >= 2 and v[0] == v[-1] == "'":
                lits.setdefault(v[1:-1], []).append(n.lineno)
            else:
                dynamic.append((owner.get(id(n)), n.lineno))
    return lits, dynamic


# The only writers of edit_history whose action is a parameter. `_log_edit` (three definitions:
# the core one, and the mirrors in two operator tools) takes it from the caller, whose literal is
# scanned; `_update_task_impl` builds `status_<old>_to_<new>` itself, so those actions are not
# listed and land under `other`.
_DYNAMIC_ACTION_WRITERS = {"_log_edit", "_update_task_impl"}


def _code_written_actions():
    lits: dict = {}
    bad: list = []
    dynamic: list = []
    for p in sorted(_SRC.rglob("*.py")):
        rel = str(p.relative_to(_SRC))
        src = p.read_text()
        a, b = _log_edit_scan(src)
        for k, v in a.items():
            lits.setdefault(k, []).extend((rel, ln) for ln in v)
        bad += [(rel, ln) for ln in b]
        a, d = _direct_insert_scan(src)
        for k, v in a.items():
            lits.setdefault(k, []).extend((rel, ln) for ln in v)
        dynamic += [(rel, fn, ln) for fn, ln in d]
    return lits, bad, dynamic


def test_r3_edit_actions_are_exactly_the_literals_the_code_writes():
    lits, bad, dynamic = _code_written_actions()
    assert not bad, f"an action that is not a literal: {bad}"
    assert set(lits) == set(nr.EDIT_ACTIONS), (
        sorted(set(lits) - set(nr.EDIT_ACTIONS)), sorted(set(nr.EDIT_ACTIONS) - set(lits)))
    assert len(lits) > 30  # the scan really walked the package
    assert {fn for _f, fn, _l in dynamic} <= _DYNAMIC_ACTION_WRITERS, dynamic
    assert nr.OTHER not in nr.EDIT_ACTIONS


def test_r3_the_log_edit_scan_can_fail():
    ok_lits, ok_bad = _log_edit_scan(
        "def f(conn):\n    core._log_edit(conn, 'a_one', 1, 't')\n"
        "    _log_edit(conn, 'a_two' if x else 'a_three', 1, 't')\n"
        "    core._log_edit(\n        conn,\n        action='a_four', node_id=1, node_type='t')\n")
    assert set(ok_lits) == {"a_one", "a_two", "a_three", "a_four"} and not ok_bad
    # a non-literal argument is reported by line
    _, bad = _log_edit_scan("def f(conn, act):\n    core._log_edit(conn, act, 1, 't')\n")
    assert bad == [2]
    _, bad = _log_edit_scan("def f(conn):\n    _log_edit(conn, 'a' + 'b', 1, 't')\n"
                            "    _log_edit(conn, f'x_{1}', 1, 't')\n"
                            "    _log_edit(conn, 'a' if x else y, 1, 't')\n")
    assert bad == [2, 3, 4]
    # a *args forward is exempt only inside a function that is itself `_log_edit`
    _, bad = _log_edit_scan("def _log_edit(*a, **k):\n    return core._log_edit(*a, **k)\n")
    assert not bad
    _, bad = _log_edit_scan("def g(*a):\n    return core._log_edit(*a)\n")
    assert bad == [2]
    # a planted new literal is a literal the set does not hold
    lits, _ = _log_edit_scan("def f(conn):\n    _log_edit(conn, 'zz_new_action', 1, 't')\n")
    assert set(lits) - set(nr.EDIT_ACTIONS) == {"zz_new_action"}


def test_r3_the_direct_insert_scan_can_fail():
    lits, dyn = _direct_insert_scan(
        "def a(c):\n    c.execute(\"INSERT INTO edit_history (timestamp, action, node_id) \"\n"
        "              \"VALUES (?, 'zz_direct', ?)\")\n"
        "def b(c, act):\n    c.execute('INSERT INTO edit_history (timestamp, action, node_id) "
        "VALUES (?, ?, ?)', (1, act, 2))\n")
    assert set(lits) == {"zz_direct"} and [fn for fn, _ in dyn] == ["b"]
    assert "zz_direct" not in nr.EDIT_ACTIONS
    assert "b" not in _DYNAMIC_ACTION_WRITERS  # so the real cell would name it


def test_r3_the_real_source_has_the_known_dynamic_writers_and_only_those():
    _lits, _bad, dynamic = _code_written_actions()
    assert {fn for _f, fn, _l in dynamic} == _DYNAMIC_ACTION_WRITERS, dynamic


def _plant_unlisted_actions(c):
    for k, act in enumerate((CANARY, "zz_unlisted_action", "status_planned_to_done",
                             "created", "superseded")):
        _insert(c, "edit_history", timestamp=_z(NOW - timedelta(days=1, hours=k)), turn=k,
                action=act, node_id="n001", node_type="x", details="{}")
    c.commit()


def test_r3_an_unlisted_edit_action_is_other_and_never_in_the_file(store, tmp_path,
                                                                    frozen_readers):
    db, c = store
    _plant_unlisted_actions(c)
    out = _build(c, tmp_path)
    _assert_no_canary(out)
    got = {}
    for r in _rows(out, "edit_counts"):
        got[(r["day"], r["action"])] = r["count"]
    acts = {a for _d, a in got}
    assert nr.OTHER in acts and acts - {nr.OTHER} <= set(nr.EDIT_ACTIONS)
    assert CANARY not in acts and "zz_unlisted_action" not in acts
    assert "status_planned_to_done" not in acts
    # the listed actions count exactly as the health page counts them
    ref = viz_health.get_health_data(_ref(c, tmp_path))
    want = {(day, act): n for day, acts_ in ref["edit_by_day"].items()
            for act, n in acts_.items() if act in nr.EDIT_ACTIONS}
    assert {k: v for k, v in got.items() if k[1] != nr.OTHER} == want and want
    # and nothing is lost: the other bucket holds exactly the unlisted rows
    unl = sum(n for acts_ in ref["edit_by_day"].values() for a, n in acts_.items()
              if a not in nr.EDIT_ACTIONS)
    assert sum(v for k, v in got.items() if k[1] == nr.OTHER) == unl >= 3


def test_r3_the_docstring_states_what_now_bounds_status_and_action():
    doc = " ".join((nr.__doc__ or "").split())
    assert "open text channel" not in doc
    assert "STATUS_KEYS" in doc and "EDIT_ACTIONS" in doc
    assert "drift" in doc and "`other`" in doc


# --- round 4: the two numeric columns of `nodes` are not a channel --------------------------
# SQLite column affinity lets a TEXT (or BLOB) value sit in an INTEGER / REAL column, in the
# store and in the output file alike. Every value copied into the file must therefore have the
# type its column declares, or be NULL.


def _plant_off_type_numbers(c, tag="r4"):
    """Insert current nodes whose numeric columns hold a canary string, a blob, or a number of
    the wrong kind. Returns the ids inserted. The store accepts all of them (by affinity)."""
    base = _z(NOW - timedelta(days=3))
    rows = [
        # (suffix, type, confidence, is_current, metadata)
        ("conf_text_der", "derivation", CANARY, 1,
         json.dumps({"reasoning_type": "inductive_generalization"})),
        ("conf_text_obs", "observation_factual", CANARY, 1,
         json.dumps({"source_class": "external"})),
        ("conf_text_lesson", "lesson", CANARY, 1, None),
        ("conf_blob", "derivation", sqlite3.Binary(CANARY.encode()), 1,
         json.dumps({"reasoning_type": "deductive_modus_ponens"})),
        ("cur_text", "observation_factual", 0.9, CANARY,
         json.dumps({"source_class": "external"})),
        ("cur_blob", "observation_factual", 0.9, sqlite3.Binary(CANARY.encode()), None),
        ("cur_two", "observation_factual", 0.9, 2, None),
        ("cur_half", "observation_factual", 0.9, 0.5, None),
        ("both_text", "derivation", CANARY, CANARY, json.dumps({"x": "y"})),
    ]
    ids = []
    for suffix, ntype, conf, cur, meta in rows:
        nid = f"{tag}_{suffix}"
        ids.append(nid)
        _insert(c, "nodes", id=nid, type=ntype, created_at=base, confidence=conf,
                is_current=cur, status="active",
                quote_type="hard_data" if ntype == "observation_factual" else None,
                metadata=meta)
    c.commit()
    return ids


def test_r4_the_store_accepts_off_type_numbers_by_affinity(store):
    """Control on the fixture: the planted values really sit in the numeric columns as TEXT /
    BLOB (so the build, not the store, is what has to bound them)."""
    db, c = store
    _plant_off_type_numbers(c)
    got = {r[0]: (r[1], r[2]) for r in c.execute(
        "SELECT id, typeof(confidence), typeof(is_current) FROM nodes WHERE id LIKE 'r4_%'")}
    assert got["r4_conf_text_der"][0] == "text"
    assert got["r4_conf_blob"][0] == "blob"
    assert got["r4_cur_text"][1] == "text"
    assert got["r4_cur_blob"][1] == "blob"
    assert got["r4_cur_half"][1] == "real"
    assert got["r4_both_text"] == ("text", "text")


def test_r4_a_canary_in_confidence_and_is_current_is_absent_from_the_file(store, tmp_path):
    db, c = store
    _plant_off_type_numbers(c)
    out = _build(c, tmp_path)  # the build must not raise
    _assert_no_canary(out)
    _assert_no_sidecars(out)
    _assert_schema_exact(out)
    assert len(_rows(out, "nodes")) > 50  # and the build did not simply skip the store


def test_r4_a_non_number_confidence_is_null_and_a_non_flag_is_current_is_null(store, tmp_path):
    db, c = store
    _plant_off_type_numbers(c)
    out = _build(c, tmp_path)
    rows = _rows(out, "nodes")
    assert {r["is_current"] for r in rows} <= {0, 1, None}
    fixture_null = c.execute("SELECT COUNT(*) FROM nodes WHERE id NOT LIKE 'r4_%' AND "
                             "confidence IS NULL").fetchone()[0]
    # five planted rows hold a text / blob confidence; the other NULLs are the fixture's
    assert sum(r["confidence"] is None for r in rows) == fixture_null + 5
    # planted is_current of text, blob, 2, 0.5, text: five rows, all NULL in the file
    assert sum(r["is_current"] is None for r in rows) == 5


def test_r4_is_current_one_and_zero_and_real_confidence_are_copied_as_stored(store, tmp_path):
    db, c = store
    out = _build(c, tmp_path)
    key = lambda r: (r[0], -1 if r[1] is None else r[1])  # noqa: E731
    want = sorted(((cur, None if cf is None else round(cf, 2))  # confidence: 2 dp (round 6)
                   for cur, cf in c.execute("SELECT is_current, confidence FROM nodes")),
                  key=key)
    got = sorted(((r["is_current"], r["confidence"]) for r in _rows(out, "nodes")), key=key)
    assert want == got
    assert {r[0] for r in got} == {0, 1}


def test_r4_a_text_confidence_is_skipped_by_calibration_exactly_as_a_null_is(store, tmp_path):
    """The calibration reads confidence through its own SQL; a stray text value must neither
    raise (sum over a str) nor count (AVG treats text as 0, COUNT(*) counts the row)."""
    db, c = store
    _plant_off_type_numbers(c)
    with_text = _rows(_build(c, tmp_path, "text.db"), "calibration")
    c.execute("UPDATE nodes SET confidence = NULL WHERE id LIKE 'r4_%' AND "
              "typeof(confidence) IN ('text', 'blob')")
    c.commit()
    as_null = _rows(_build(c, tmp_path, "null.db"), "calibration")
    assert with_text == as_null and with_text


_DECLARED = {"INTEGER": {"integer"}, "REAL": {"real"}, "TEXT": {"text"}}


def _assert_every_value_has_its_declared_type(path):
    x = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        for table, cols in nr.NARROW_SCHEMA.items():
            for col, ctype in cols:
                seen = {t for (t,) in x.execute(
                    f'SELECT DISTINCT typeof("{col}") FROM "{table}"')}
                assert seen - {"null"} <= _DECLARED[ctype], (table, col, ctype, seen)
    finally:
        x.close()


def test_r4_every_column_of_the_built_file_holds_only_its_declared_type_or_null(store,
                                                                              tmp_path):
    db, c = store
    _assert_every_value_has_its_declared_type(_build(c, tmp_path, "plain.db"))
    with_interval = str(Path(tmp_path) / "interval.db")
    nr.write_narrow(c, with_interval, now=NOW, interval_minutes=30)  # slice 3: the new column
    _assert_every_value_has_its_declared_type(with_interval)
    assert _rows(with_interval, "snapshot_meta")[0]["interval_minutes"] == 30
    _plant_off_type_numbers(c)
    # off-type values in the other columns a stored value reaches
    c.execute("UPDATE edges SET relation = 5 WHERE rowid = (SELECT MIN(rowid) FROM edges)")
    c.execute("UPDATE nodes SET type = x'41' WHERE id = 'r4_cur_two'")
    c.execute("UPDATE nodes SET status = 7 WHERE id = 'r4_cur_half'")
    c.execute("UPDATE diagnostic_history SET turn = ? WHERE id = (SELECT MAX(id) FROM "
              "diagnostic_history)", (CANARY,))
    c.commit()
    out = _build(c, tmp_path, "planted.db")
    _assert_every_value_has_its_declared_type(out)
    _assert_no_canary(out)


def test_r4_the_type_check_can_fail(tmp_path):
    p = Path(tmp_path) / "bad.db"
    x = track(sqlite3.connect(str(p)))
    for table, cols in nr.NARROW_SCHEMA.items():
        x.execute(f'CREATE TABLE "{table}" ({", ".join(f"{n} {t}" for n, t in cols)})')
    x.execute("INSERT INTO nodes (sid, confidence) VALUES (1, ?)", (CANARY,))
    x.commit()
    x.close()
    with pytest.raises(AssertionError):
        _assert_every_value_has_its_declared_type(str(p))


def test_r4_a_non_ascii_digit_is_not_a_date(store, tmp_path):
    """\\d matches any Unicode decimal digit; a stored stamp written in another script's
    digits must not pass as a date (the two date columns are ASCII-only)."""
    db, c = store
    arabic = "".join(chr(0x0660 + int(ch)) if ch.isdigit() else ch
                     for ch in (NOW - timedelta(days=1)).isoformat())
    _insert(c, "edit_history", timestamp=arabic, turn=900, action="created", node_id="n001",
            node_type="x", details="{}")
    _insert(c, "diagnostic_history", timestamp=arabic[:16] + ":00Z", turn=901,
            checkpoint_mode="nap", metrics=json.dumps({"health_score": 1}))
    c.commit()
    out = _build(c, tmp_path)
    days = [r["day"] for r in _rows(out, "edit_counts")]
    stamps = [r["timestamp"] for r in _rows(out, "health_trend")]
    assert days and stamps
    assert all(d is None or d.isascii() for d in days)
    assert all(s is None or s.isascii() for s in stamps)
    assert any(d is None for d in days) and any(s is None for s in stamps)


# =======================================================================================================================================
# Round 5: the round-1 review's folds.
#
#   root_op is bounded in code (not by the store's CHECK, which a connection can switch off)
#   the two date columns hold a real date / minute inside the window the page shows, else NULL
#   has_evidence follows the readers' rule (`evidence_id IS NOT NULL`)
#   a failing COMMIT rolls back and leaves the owner's connection out of a transaction
#   two docstring claims are narrowed, and the slice-3 hand-off is written down
# =======================================================================================================================================

_CORE_SRC = Path(core.__file__).resolve()
_ROOT_OP_CHECK = re.compile(
    r"root_op\s+TEXT\s+NOT\s+NULL\s+CHECK\s*\(\s*root_op\s+IN\s*\(([^)]*)\)\s*\)")


def _check_lists(source):
    """The `IN (...)` value set of every `root_op ... CHECK (root_op IN (...))` in `source`."""
    return [set(re.findall(r"'([^']*)'", m.group(1))) for m in _ROOT_OP_CHECK.finditer(source)]


def _plant_root_ops(c):
    """Markers whose root_op the store's CHECK would refuse, inserted with the CHECK switched
    off on this connection (what a writer with store access can do)."""
    c.execute("PRAGMA ignore_check_constraints=1")
    try:
        for k, val in enumerate((CANARY, sqlite3.Binary(CANARY.encode()), 5, "")):
            _insert(c, "cascade_markers", node_id=f"n{20 + k:03d}", cascade_event=f"ev_r5_{k}",
                    root_node="x", root_op=val, status="pending", created_at=_z(NOW))
        c.commit()
    finally:
        c.execute("PRAGMA ignore_check_constraints=0")


def test_r5_a_root_op_the_store_check_would_refuse_never_reaches_the_file(store, tmp_path):
    db, c = store
    _plant_root_ops(c)
    planted = c.execute("SELECT COUNT(*) FROM cascade_markers WHERE cascade_event LIKE "
                        "'ev_r5_%'").fetchone()[0]
    assert planted == 4  # the bypass worked: the store holds all four off-list values
    out = _build(c, tmp_path)
    _assert_no_canary(out)
    ops = [r["root_op"] for r in _rows(out, "cascade_markers")]
    assert ops.count(nr.UNRECOGNIZED) == 4
    assert set(ops) <= {"retract", "supersede", nr.UNRECOGNIZED}
    assert {"retract", "supersede"} <= set(ops)  # the listed values keep their own


def test_r5_root_ops_equal_the_value_set_of_both_create_statements():
    """The tuple is local (the store's definition is SQL text), so it is pinned to BOTH
    CREATE TABLE statements that carry the CHECK."""
    lists = _check_lists(_CORE_SRC.read_text())
    assert len(lists) == 2, lists  # the migration's table and the fresh-install table
    for found in lists:
        assert found == set(nr.ROOT_OPS), (found, nr.ROOT_OPS)
    assert len(set(nr.ROOT_OPS)) == len(nr.ROOT_OPS)


def test_r5_the_root_op_drift_check_can_fail():
    assert _check_lists("root_op TEXT NOT NULL CHECK (root_op IN ('retract', 'supersede'))") == [
        {"retract", "supersede"}]
    assert _check_lists("root_op TEXT NOT NULL CHECK (root_op IN ('retract', 'zz_new'))") == [
        {"retract", "zz_new"}]
    assert _check_lists("root_op TEXT") == []


def test_r5_the_docstring_no_longer_says_root_op_is_copied_raw():
    doc = " ".join((nr.__doc__ or "").split())
    assert "copied as stored" not in doc
    assert "`cascade_markers.root_op`" in doc and "ROOT_OPS" in doc


# --- the dates ------------------------------------------------------------------------------

_CUT_DAY = (NOW - timedelta(days=7)).date().isoformat()  # 2026-12-02: the day the cutoff is in
_TODAY = NOW.date().isoformat()


@pytest.mark.parametrize("value, kept", [
    ("2999-99-99", False),            # matches the digit pattern, is no date
    ("9999-12-31", False),            # a date, in the far future
    ("2026-12-01", False),            # the day before the day the cutoff falls in
    ("2026-02-30", False),            # not a calendar day
    ("2026-13-01", False),
    ("2026-12-10", False),            # tomorrow
    ("2026-12-05\n", False),          # the old `$` accepted a trailing newline
    ("٢٠٢٦-12-05", False),  # non-ASCII digits
    ("", False), (None, False), (20261205, False), (b"2026-12-05", False),
    (_CUT_DAY, True),                 # inclusive of the day the cutoff falls in
    ("2026-12-05", True),
    (_TODAY, True),                   # inclusive of today
])
def test_r5_an_edit_day_is_kept_only_when_it_is_a_date_inside_the_window(value, kept):
    assert nr._window_day(value, NOW) == (value if kept else None)


@pytest.mark.parametrize("value, kept", [
    ("2999-01-01T00:00", False), ("9999-12-31T23:59", False),
    ("2026-12-09T12:06", False),      # beyond the tolerance
    ("2026-13-01T00:00", False), ("2026-12-09T25:00", False), ("2026-12-09T12:60", False),
    ("2026-02-30T10:00", False), ("2026-12-09T10:00\n", False),
    ("٢٠٢٦-12-09T10:00", False), ("", False), (None, False), (5, False),
    ("2026-12-09T11:59", True), ("2026-12-09 11:59", True), ("2026-12-09T12:00", True),
    ("2026-12-09T12:05", True),       # the tolerance's edge is kept
    ("2020-01-01T00:00", True),       # a past checkpoint is never out of range
])
def test_r5_a_checkpoint_minute_is_kept_only_when_it_is_a_minute_not_in_the_future(value, kept):
    assert nr._checkpoint_minute(value, NOW) == (value if kept else None)


def test_r5_the_checkpoint_tolerance_is_small_and_named():
    assert timedelta(0) < nr.CHECKPOINT_SKEW <= timedelta(minutes=10)


def _plant_bad_dates(c):
    for k, ts in enumerate(("2999-99-99T00:00:00+00:00", "9999-12-31T00:00:00+00:00",
                            "2026-12-10T00:00:00+00:00", "2026-13-40T00:00:00+00:00")):
        _insert(c, "edit_history", timestamp=ts, turn=800 + k, action="created",
                node_id="n001", node_type="x", details="{}")
    for k, ts in enumerate(("2999-01-01T00:00:00Z", "9999-12-31T23:59:00Z",
                            "2026-12-09T12:06:00Z")):
        _insert(c, "diagnostic_history", timestamp=ts, turn=850 + k, checkpoint_mode="nap",
                metrics=json.dumps({"health_score": 1, "structure": {"total_current": 1}}))
    c.commit()


def test_r5_planted_far_and_future_dates_are_null_in_the_file(store, tmp_path):
    db, c = store
    _plant_bad_dates(c)
    out = _build(c, tmp_path)
    days = [r["day"] for r in _rows(out, "edit_counts") if r["day"]]
    stamps = [r["timestamp"] for r in _rows(out, "health_trend") if r["timestamp"]]
    assert days and stamps
    assert all(_CUT_DAY <= d <= _TODAY for d in days), days
    for bad in ("2999", "9999", "2026-12-10", "2026-13"):
        assert not any(bad in d for d in days), (bad, days)
    # the three planted checkpoints are in the last 20 (highest ids) and are all NULL
    last = _rows(out, "health_trend")[-3:]
    assert [r["timestamp"] for r in last] == [None, None, None]
    # NULL-ing the day loses no edit: the totals still equal the reader's query
    cut = (NOW - timedelta(days=7)).isoformat()
    assert sum(r["count"] for r in _rows(out, "edit_counts")) == c.execute(
        "SELECT COUNT(*) FROM edit_history WHERE timestamp > ?", (cut,)).fetchone()[0]


def test_r5_the_dates_of_the_ordinary_fixture_are_unchanged(store, tmp_path, frozen_readers):
    """The window bound drops nothing the page shows: the file still equals viz.data.health."""
    db, c = store
    out = _build(c, tmp_path)
    ref = viz_health.get_health_data(_ref(c, tmp_path))
    want = sorted((day, act, n) for day, acts in ref["edit_by_day"].items()
                  for act, n in acts.items())
    assert sorted((r["day"], r["action"], r["count"]) for r in _rows(out, "edit_counts")) == want
    assert [r["timestamp"] for r in _rows(out, "health_trend")] == [
        t["timestamp"] for t in ref["health_trend"]]


# --- has_evidence / has_embedding follow the readers ----------------------------------------


def _file_without_evidence_count(path):
    return sum(1 for r in _rows(path, "nodes")
               if r["is_current"] == 1 and r["type"] in ("observation_factual",
                                                         "observation_predictive")
               and not r["has_evidence"])


def test_r5_has_evidence_agrees_with_the_readers_including_an_empty_string(store, tmp_path):
    db, c = store
    _insert(c, "nodes", id="r5_ev_empty", type="observation_factual", created_at=_z(NOW),
            confidence=0.8, is_current=1, status="active", quote_type="hard_data",
            evidence_id="", metadata=None)
    _insert(c, "nodes", id="r5_ev_null", type="observation_predictive", created_at=_z(NOW),
            confidence=0.8, is_current=1, status="active", evidence_id=None, metadata=None)
    c.commit()
    assert c.execute("SELECT COUNT(*) FROM nodes WHERE evidence_id = ''").fetchone()[0] >= 2
    out = _build(c, tmp_path)
    # the readers: m_observations_without_evidence_id and metrics.uncited are `IS NULL`
    n_reader = hm.m_observations_without_evidence_id(c)
    assert _file_without_evidence_count(out) == n_reader > 0
    # and on every node: the flag is 1 exactly when evidence_id IS NOT NULL
    n_present = c.execute("SELECT COUNT(*) FROM nodes WHERE evidence_id IS NOT NULL"
                          ).fetchone()[0]
    assert sum(r["has_evidence"] for r in _rows(out, "nodes")) == n_present


def test_r5_has_embedding_agrees_with_the_readers_including_an_empty_blob(store, tmp_path,
                                                                        frozen_readers):
    """The flag was already `IS NOT NULL`; this pins it to the measurement, empty blob too."""
    db, c = store
    c.execute("UPDATE nodes SET embedding = zeroblob(0) WHERE id IN "
              "(SELECT id FROM nodes WHERE embedding IS NULL AND is_current = 1 "
              "AND type = 'lesson' LIMIT 1)")
    c.commit()
    assert c.execute("SELECT COUNT(*) FROM nodes WHERE length(embedding) = 0"
                     ).fetchone()[0] == 1
    out = _build(c, tmp_path)
    _s, _k, e = _claim_bearing_flag_zero_counts(out)
    assert e == hm.m_claim_bearing_null_embedding(c) > 0
    n_present = c.execute("SELECT COUNT(*) FROM nodes WHERE embedding IS NOT NULL"
                          ).fetchone()[0]
    assert sum(r["has_embedding"] for r in _rows(out, "nodes")) == n_present


# --- COMMIT is inside the rollback guard ----------------------------------------------------


class _CommitFails(sqlite3.Connection):
    def execute(self, sql, *a, **k):
        if sql.strip().upper() == "COMMIT":
            raise sqlite3.OperationalError("disk I/O error (planted)")
        return super().execute(sql, *a, **k)


def test_r5_a_failing_commit_rolls_back_and_the_error_propagates(store, tmp_path):
    db, _c = store
    c = sqlite3.connect(db, factory=_CommitFails)
    try:
        with pytest.raises(sqlite3.OperationalError, match="planted"):
            _build(c, tmp_path)
        assert not c.in_transaction
        # and the authorizer is gone: a column outside the allow-list reads again
        assert c.execute("SELECT claim FROM nodes LIMIT 1").fetchone() is not None
        assert not os.path.exists(str(Path(tmp_path) / "out.db"))
    finally:
        c.close()


# --- two narrowed claims and the slice-3 hand-off, in the docstrings ------------------------


def test_r5_the_status_drift_claim_names_what_it_catches_and_what_it_does_not():
    doc = " ".join((nr.__doc__ or "").split())
    for form in ("quoted status literals in SQL strings", 'direct comparisons of `x["status"]`',
                 "`_resolution_rate` tuples"):
        assert form in doc, form
    assert "does not catch every way a reader can test a status" in doc
    scan = " ".join((_status_literals.__doc__ or "").split())
    assert "does NOT see" in scan and "parameter" in scan and ".get(" in scan


def test_r5_the_node_linkage_claim_is_narrowed_to_the_id():
    doc = " ".join((nr.__doc__ or "").split())
    assert "one node cannot be followed across builds" not in doc
    assert "cannot link one node across builds" in doc
    assert "content" in doc and "distinctive confidence" in doc


def test_r5_the_docstring_hands_slice_3_the_connection_rules():
    doc = " ".join((nr.__doc__ or "").split())
    assert "exclusively" in doc and "dedicated read connection" in doc
    assert "drops any authorizer" in doc


# =======================================================================================================================================
# Round 6: the security seat's ruling on confidence, and one UTC `now`.
#
#   nodes.confidence is rounded to 2 decimals in the file; the calibration table is NOT (it is
#   computed from the raw values), and a cell proves the two do not get mixed
#   `now` is converted to UTC once, so every cutoff is built from one UTC value
#   the slice-3 notes the security seat asked for are in the docstring
# =======================================================================================================================================

import struct  # noqa: E402


def _double_bytes(x):
    """How SQLite stores a REAL on disk: 8 bytes, big-endian IEEE 754."""
    return struct.pack(">d", x)


def _plant_confidences(c, values, *, current, tag="r6"):
    """One observation_factual node per value. With current=0 the node is excluded from every
    calibration filter (`is_current = 1`), so the only place its confidence can reach is
    `nodes.confidence`."""
    ids = []
    for k, v in enumerate(values):
        nid = f"{tag}_{k}"
        ids.append(nid)
        _insert(c, "nodes", id=nid, type="observation_factual",
                created_at=_z(NOW - timedelta(days=2)), confidence=v, is_current=current,
                status="active", quote_type="hard_data",
                metadata=json.dumps({"source_class": "external"}))
    c.commit()
    return ids


def test_r6_the_byte_scan_can_find_a_stored_double(tmp_path):
    """Instrument check: the scan used below finds a REAL in a SQLite file, and does not find
    one that is not there."""
    path = str(tmp_path / "probe.db")
    x = track(sqlite3.connect(path))
    x.execute("CREATE TABLE t (v REAL)")
    x.execute("INSERT INTO t VALUES (0.392)")
    x.commit()
    x.close()
    data = Path(path).read_bytes()
    assert _double_bytes(0.392) in data
    assert _double_bytes(0.39) not in data


def test_r6_a_distinctive_confidence_is_two_decimals_and_nothing_finer_is_in_the_file(store,
                                                                                       tmp_path):
    db, c = store
    _plant_confidences(c, [0.392, 0.3920001], current=0)
    # the finer values really are in the store (so their absence below is the build's doing)
    assert c.execute("SELECT COUNT(*) FROM nodes WHERE confidence IN (0.392, 0.3920001)"
                     ).fetchone()[0] == 2
    out = _build(c, tmp_path)
    planted = [r["confidence"] for r in _rows(out, "nodes") if r["is_current"] == 0
               and r["confidence"] is not None and abs(r["confidence"] - 0.39) < 0.005]
    assert planted == [0.39, 0.39]
    data = Path(out).read_bytes()
    for raw in (0.392, 0.3920001):
        assert _double_bytes(raw) not in data, raw  # the finer value is not in the file bytes
        assert repr(raw).encode() not in data, raw  # nor as text
    assert _double_bytes(0.39) in data  # the rounded value is (the scan can see a REAL here)


@pytest.mark.parametrize("raw, want", [
    (0.392, 0.39), (0.3920001, 0.39), (0.395, 0.4), (0.385, 0.39), (0.005, 0.01),
    (0.994999, 0.99), (0.5, 0.5), (1, 1), (0, 0), (1e-9, 0.0)])
def test_r6_rounding_is_pythons_round_at_two_decimals(store, tmp_path, raw, want):
    """The rule is `round(x, 2)` as Python does it (on the exact binary value: 0.395 is stored
    a hair above half, so it goes to 0.4; 0.385 is a hair above half, so 0.39)."""
    assert round(raw, 2) == want
    db, c = store
    base = sorted(map(repr, (r["confidence"] for r in _rows(_build(c, tmp_path, "base.db"),
                                                             "nodes"))))
    _plant_confidences(c, [raw], current=0)
    got = sorted(map(repr, (r["confidence"] for r in _rows(_build(c, tmp_path, "new.db"),
                                                            "nodes"))))
    for v in base:
        got.remove(v)
    assert got == [repr(float(want))]  # a REAL column: 1 is stored, and read back, as 1.0


def test_r6_a_null_or_non_number_confidence_stays_null(store, tmp_path):
    db, c = store
    _plant_off_type_numbers(c)
    rows = _rows(_build(c, tmp_path), "nodes")
    assert sum(r["confidence"] is None for r in rows) == c.execute(
        "SELECT COUNT(*) FROM nodes WHERE confidence IS NULL OR typeof(confidence) IN "
        "('text', 'blob')").fetchone()[0]
    assert all(v is None or round(v, 2) == v for v in (r["confidence"] for r in rows))


def test_r6_two_builds_of_the_same_store_agree_on_every_node_confidence_to_two_decimals(
        store, tmp_path):
    db, c = store
    _plant_confidences(c, [0.392, 0.3920001, 0.395, 0.385, 0.7777], current=1)
    a = _build(c, tmp_path, "a.db")
    b = _build(c, tmp_path, "b.db")
    ca = sorted(r["confidence"] for r in _rows(a, "nodes") if r["confidence"] is not None)
    cb = sorted(r["confidence"] for r in _rows(b, "nodes") if r["confidence"] is not None)
    assert ca == cb and len(ca) > 40
    assert all(round(v, 2) == v for v in ca)
    strip = lambda path: sorted(  # noqa: E731
        repr(tuple((k, v) for k, v in sorted(r.items()) if k != "sid"))
        for r in _rows(path, "nodes"))
    assert strip(a) == strip(b)  # and the whole node row, once the sid is dropped


def _reader_calibration(c, tmp_path):
    ref = viz_cal.get_calibration_data(_ref(c, tmp_path))
    assert "error" not in ref
    want = []
    for window in ("corpus", "this_turn", "rolling_7"):
        for dim in ("by_type", "by_quote_type", "by_reasoning_type", "by_source_class"):
            for key, st in ref[window][dim].items():
                want.append((window, dim, key, st["n"], st.get("mean"), st.get("p25"),
                             st.get("p50"), st.get("p75"), st.get("p90"), st.get("p95")))
    return sorted(want, key=repr)


def _plant_finer_than_two_decimals(c):
    """Current nodes whose raw confidence has more than two decimals (each ends in 49, so
    rounding to 2 dp moves it down by 0.0049), in every calibration bucket family and in the
    24 h, 7 d and corpus windows. Enough of them per type that the rounded-input mean differs
    from the raw-input mean at the 3 dp the table keeps."""
    soon = _z(NOW - timedelta(hours=1))
    mid = _z(NOW - timedelta(days=3))
    spec = [
        ("observation_factual", 0.3949, soon, "hard_data", {"source_class": "external"}),
        ("observation_factual", 0.4549, mid, "hard_data", {"source_class": "user_stated"}),
        ("observation_factual", 0.5149, mid, "editorial", {"source_class": "introspective"}),
        ("observation_factual", 0.5749, soon, "editorial", {"source_class": "external"}),
        ("derivation", 0.6249, soon, None, {"reasoning_type": "inductive_generalization"}),
        ("derivation", 0.7149, mid, None, {"reasoning_type": "deductive_modus_ponens"}),
        ("derivation", 0.4349, mid, None, {"reasoning_type": "inductive_generalization"}),
        ("derivation", 0.5349, soon, None, {"reasoning_type": "deductive_modus_ponens"}),
        ("conjecture", 0.3349, mid, None, {"x": 1}),
        ("conjecture", 0.4449, soon, None, {"x": 1}),
        ("conjecture", 0.2549, mid, None, {"x": 1}),
        ("lesson", 0.4449, soon, None, {"x": 1}),
        ("lesson", 0.3649, mid, None, {"x": 1}),
        ("lesson", 0.2849, soon, None, {"x": 1}),
    ]
    for k, (ntype, conf, created, qt, meta) in enumerate(spec):
        _insert(c, "nodes", id=f"r6cal_{k}", type=ntype, created_at=created, confidence=conf,
                is_current=1, status="active", quote_type=qt, metadata=json.dumps(meta))
    c.commit()


def test_r6_calibration_is_computed_from_raw_confidence_not_the_rounded_column(
        store, tmp_path, frozen_readers):
    db, c = store
    _plant_finer_than_two_decimals(c)
    out = _build(c, tmp_path)
    got = sorted(((r["window"], r["dimension"], r["key"], r["n"], r["mean"], r["p25"], r["p50"],
                   r["p75"], r["p90"], r["p95"]) for r in _rows(out, "calibration")), key=repr)
    assert got == _reader_calibration(c, tmp_path)  # the reader works on the raw values
    # the control: had the calibration been fed the rounded values, it would differ
    for ntype in ("derivation", "conjecture", "lesson", "observation_factual"):
        raw = [r[0] for r in c.execute(
            "SELECT confidence FROM nodes WHERE type = ? AND is_current = 1 AND "
            "(status IS NULL OR status != 'retracted') AND typeof(confidence) IN "
            "('integer','real')", (ntype,))]
        row = [r for r in _rows(out, "calibration") if (r["window"], r["dimension"], r["key"])
               == ("corpus", "by_type", ntype)][0]
        assert row["mean"] == round(sum(raw) / len(raw), 3)
        assert row["mean"] != round(sum(round(v, 2) for v in raw) / len(raw), 3), ntype


def test_r6_the_per_node_column_and_the_calibration_table_are_not_interchangeable(store,
                                                                                   tmp_path):
    """What the docstring tells slice 4: do not recompute calibration from nodes.confidence."""
    db, c = store
    _plant_finer_than_two_decimals(c)
    out = _build(c, tmp_path)
    conf = [r["confidence"] for r in _rows(out, "nodes") if r["type"] == "derivation"
            and r["is_current"] == 1 and r["status"] != "retracted"
            and r["confidence"] is not None]
    cal = [r for r in _rows(out, "calibration") if (r["window"], r["dimension"], r["key"])
           == ("corpus", "by_type", "derivation")][0]
    assert cal["mean"] != round(sum(conf) / len(conf), 3)


# --- one UTC `now` --------------------------------------------------------------------------


@pytest.mark.parametrize("hours", [-5, 9, 5.5])
def test_r6_a_now_in_another_zone_gives_the_same_file_as_the_same_instant_in_utc(
        store, tmp_path, monkeypatch, hours):
    db, c = store
    monkeypatch.setattr(nr, "_new_surrogates", lambda n: list(range(n, 0, -1)))
    local = NOW.astimezone(timezone(timedelta(hours=hours)))
    assert local == NOW and local.utcoffset() != timedelta(0)  # the same instant, another zone
    a = _build(c, tmp_path, "utc.db", now=NOW)
    b = _build(c, tmp_path, "local.db", now=local)
    assert Path(a).read_bytes() == Path(b).read_bytes()
    assert _rows(a, "snapshot_meta")[0]["built_at"] == _z(NOW)


# --- the docstring ---------------------------------------------------------------------------


def _doc():
    return " ".join((nr.__doc__ or "").split())


def test_r6_the_docstring_says_confidence_is_rounded_and_what_that_does_and_does_not_do():
    doc = _doc()
    assert "unrounded" not in doc
    assert "Rounding `nodes.confidence` to 2 decimals" in doc
    assert "reduces cross-build linkage but does not fix it" in doc
    assert "can still be unique" in doc
    assert "computed from the raw confidences" in doc
    assert "never recompute calibration from `nodes.confidence`" in doc
    assert "would disagree" in doc
    assert "Slice 4 drops the column if no converted reader needs per-node confidence" in doc


def test_r6_the_docstring_gives_slice_3_the_three_notes():
    doc = _doc()
    assert "health.engine.supersede_edges_since" in doc
    assert "its column set is coupled to INPUT_ALLOWLIST" in doc
    assert "changing one needs the other" in doc
    assert "security condition" in doc and "not a convenience" in doc
    assert "owes a cell for it" in doc
    assert "up to the 5-minute skew AFTER `snapshot_meta.built_at`" in doc
    assert "not an upper bound for it" in doc
    assert "converted to UTC once" in doc
