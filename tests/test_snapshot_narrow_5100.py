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
    c = sqlite3.connect(db)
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
        _insert(c, "edit_history", timestamp=ts, turn=k, action=("add_node", "supersede")[k % 2],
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
    monkeypatch.setattr(viz_health, "datetime", _FrozenDT)
    monkeypatch.setattr(health_engine, "datetime", _FrozenDT)


def _build(conn, tmp_path, name="out.db", now=NOW):
    out = str(Path(tmp_path) / name)
    nr.write_narrow(conn, out, now=now)
    return out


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
        "snapshot_meta": ("view", "schema_version", "built_at"),
    }


def test_n1_the_check_catches_an_extra_table_or_column(store, tmp_path):
    db, c = store
    out = _build(c, tmp_path)
    x = sqlite3.connect(out)
    x.execute("ALTER TABLE nodes ADD COLUMN claim TEXT")
    x.commit()
    x.close()
    with pytest.raises(AssertionError):
        _assert_schema_exact(out)
    x = sqlite3.connect(out)
    x.execute("CREATE TABLE extra_t (v TEXT)")
    x.commit()
    x.close()
    with pytest.raises(AssertionError):
        _assert_schema_exact(out)


# --- N2 -------------------------------------------------------------------------------------


def test_n2_canary_scan_finds_a_planted_canary():
    """Positive control: the byte scan used below can say no."""
    p = Path(tempfile.mkdtemp()) / "c.db"
    x = sqlite3.connect(p)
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
    store_order = [(r[0], r[1], r[2]) for r in c.execute(
        "SELECT type, confidence, status FROM nodes ORDER BY rowid")]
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
                         int(bool(r["evidence_id"])), int(r["embedding"] is not None))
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
    ref = viz_cal.get_calibration_data(db)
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


def test_n5_by_type_keys_are_the_readers_and_node_types(store, frozen_readers):
    db, c = store
    ref = viz_cal.get_calibration_data(db)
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
    ref = viz_health.get_health_data(db)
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
    ref = viz_cal.get_calibration_data(db)["corpus"]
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
    ref = viz_cal.get_calibration_data(db)["corpus"]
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
    ref = viz_cal.get_calibration_data(db)["corpus"]["by_quote_type"]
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
            other = sqlite3.connect(db, timeout=0)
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
    x = sqlite3.connect(f"file:{out}?mode=ro", uri=True)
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
                             "engram_snapshot_publish", "health"}, tops - stdlib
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


def test_r2_dates_in_the_file_live_only_in_the_three_documented_columns(store, tmp_path):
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
    assert where == {("health_trend", "timestamp"), ("edit_counts", "day"),
                     ("snapshot_meta", "built_at")}
    assert trend and all(re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", t) for t in trend)
    assert days and all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) for d in days)


def test_r2_the_docstring_says_exactly_which_timestamps_leave():
    doc = " ".join((nr.__doc__ or "").split())
    assert "No node, edge or marker timestamp leaves the store" in doc
    assert "`health_trend.timestamp` keeps the checkpoint time to the minute" in doc
    assert "`edit_counts.day` keeps the day" in doc
    assert "the health page displays exactly those" in doc
    assert "`snapshot_meta.built_at` is the build's own time" in doc
