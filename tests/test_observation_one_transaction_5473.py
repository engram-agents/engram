"""One transaction for an observation and its new evidence row (part of #5473).

Before this change, `engram_add_observation` with a NEW url wrote the evidence row
on its own connection and committed it, then wrote the observation on a second
one. A refusal or an error in between left an orphan evidence row. Two writers of
the same new url could also each create a row.

Contract (C1-C7 of the spec):
  C1  evidence row, observation row, edge, history rows and id counters: one
      transaction. Nothing is left behind after a refusal or an exception.
  C2  no vector is computed between the first write and the commit (the
      prediction's own vector and the polarity check stay where they were).
  C3  validation keeps its order and texts; the DNS look-up is never inside the
      transaction.
  C4  after the one commit both ids are read back: evidence first
      (claim_field="source_url"), then the observation.
  C5  the anchoring line is written after the commit, only for a committed
      observation; a failure to log never fails the write.
  C6  `engram_add_evidence` alone is exactly as before.
  C7  the url is looked up again INSIDE the write transaction (after BEGIN
      IMMEDIATE) and that answer decides.

The recorder puts two kinds of event in ONE list: SQL statements from the
connection's trace callback, and calls into the stub embedder / DNS / read-back.
Cells that were already green on the code before this change are named as
controls in their docstring.
"""

import hashlib
import json
import math
import os
import socket
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

URL = "https://one-txn.example.org/page"
TITLE = "One transaction evidence page"
QUOTE = "The cited page says the quantity rose by nine percent."
CLAIM = "The quantity rose nine percent according to the page."
INTERP = "Reads as a rise in the quantity."

_WRITE_VERBS = ("BEGIN", "INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER")


# accents, CJK, and characters outside the basic plane
FANCY = {"title": "Caf\u00e9 \u5b9e\u8df5\u51fa\u771f\u77e5 \U0001f331",
         "claim": "The caf\u00e9 page says \u5b9e\u8df5\u51fa\u771f\u77e5 grew \U0001f331 by nine percent.",
         "recall_summary": "Caf\u00e9 \u5b9e\u8df5 \U0001f331",
         "recall_keywords": ["caf\u00e9", "\u5b9e\u8df5", "\U0001f331"]}


def _nid(prefix: str, number: int) -> str:
    return f"{prefix}_{number:04d}"


def _vec(text: str) -> list:
    """A deterministic 384-d unit vector that differs per text."""
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    raw = [((digest[i % 32] + 3 * i) % 17 - 8) / 8.0 or 0.125 for i in range(384)]
    norm = math.sqrt(sum(x * x for x in raw))
    return [x / norm for x in raw]


class Rec:
    """One ordered list of everything the cells reason about."""

    def __init__(self):
        self.events = []

    # --- views -----------------------------------------------------------
    def sql(self):
        return [(i, e) for i, e in enumerate(self.events) if e[0] == "sql"]

    @staticmethod
    def is_write(event) -> bool:
        if event[0] != "sql":
            return False
        words = event[2].lstrip().split(None, 1)
        return bool(words) and words[0].upper() in _WRITE_VERBS

    def first_write(self):
        for i, e in enumerate(self.events):
            if self.is_write(e):
                return i
        return None

    def commits(self):
        return [i for i, e in enumerate(self.events)
                if e[0] == "sql" and e[2].strip().upper() == "COMMIT"]

    def index_of(self, kind, pred=lambda e: True):
        for i, e in enumerate(self.events):
            if e[0] == kind and pred(e):
                return i
        return None

    def embeds_inside_a_write_window(self):
        """Embedder calls made after a write statement and before the commit/rollback."""
        inside, hits = False, []
        for e in self.events:
            if e[0] == "sql":
                verb = e[2].lstrip().split(None, 1)
                verb = verb[0].upper() if verb else ""
                if verb in _WRITE_VERBS:
                    inside = True
                elif verb in ("COMMIT", "ROLLBACK"):
                    inside = False
            elif e[0] == "embed" and inside:
                hits.append(e[1])
        return hits


class Env:
    def __init__(self, server, core, obs, rec, monkeypatch, tmp_path):
        self.server, self.core, self.obs = server, core, obs
        self.rec, self.mp, self.tmp = rec, monkeypatch, tmp_path

    # --- stubs -----------------------------------------------------------
    def arm_embedder(self, fail_for=None, on_embed=None):
        core, rec = self.core, self.rec
        self.mp.setattr(core._embedder, "is_available", lambda: True)

        def embed(text, model):
            rec.events.append(("embed", text))
            if on_embed:
                on_embed(text)
            if fail_for and fail_for(text):
                raise RuntimeError("stub embedder down")
            return _vec(text)

        self.mp.setattr(core._embedder, "embed", embed)
        self.mp.setattr(core._embedder, "revive", lambda name: None)
        core._embedder._revive_cooldown.clear()
        core._embedder._failed_models.clear()

    def arm_dns(self, on_dns=None, error=None):
        rec = self.rec

        def getaddrinfo(host, *a, **k):
            rec.events.append(("dns", host))
            if on_dns:
                on_dns(host)
            if error is not None:
                raise error
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

        self.mp.setattr(socket, "getaddrinfo", getaddrinfo)

    def arm_trace(self):
        core, rec = self.core, self.rec
        real = core._get_db
        counter = {"n": 0}

        def traced():
            conn = real()
            counter["n"] += 1
            tag = counter["n"]
            conn.set_trace_callback(lambda sql, tag=tag: rec.events.append(("sql", tag, sql)))
            return conn

        self.mp.setattr(core, "_get_db", traced)

    def arm_readback_recorder(self, override=None):
        core, rec = self.core, self.rec
        real = core.verify_write_durability

        def verify(conn, node_id, claim_field="claim"):
            rec.events.append(("verify", node_id, claim_field))
            if override is not None:
                got = override(node_id, claim_field)
                if got is not None:
                    return got
            return real(conn, node_id, claim_field=claim_field)

        self.mp.setattr(core, "verify_write_durability", verify)

    def arm_log_recorder(self, boom=False):
        obs, rec = self.obs, self.rec
        real = obs._log_anchoring_advisory

        def log(entry):
            rec.events.append(("log", entry.get("node_id")))
            if boom:
                raise RuntimeError("log disk full")
            return real(entry)

        self.mp.setattr(obs, "_log_anchoring_advisory", log)

    def arm_similar_recorder(self):
        core, rec = self.core, self.rec
        real = core._similar_existing_matches

        def similar(*a, **k):
            rec.events.append(("similar",))
            return real(*a, **k)

        self.mp.setattr(core, "_similar_existing_matches", similar)

    # --- reads from a SECOND connection ---------------------------------
    def query(self, sql, params=()):
        conn = sqlite3.connect(str(self.core.DB_PATH))
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def sequences(self):
        return {r["node_type"]: r["last_num"] for r in self.query("SELECT node_type, last_num FROM sequences")}

    def history_count(self):
        return self.query("SELECT count(*) AS n FROM edit_history")[0]["n"]

    def evidence_rows(self, url=URL):
        return self.query("SELECT * FROM nodes WHERE type = 'evidence' AND source_url = ?", (url,))

    def node(self, node_id):
        rows = self.query("SELECT * FROM nodes WHERE id = ?", (node_id,))
        return rows[0] if rows else None

    def add_trigger_refusing_observations(self, node_type="observation_factual"):
        conn = sqlite3.connect(str(self.core.DB_PATH))
        try:
            conn.execute(
                "CREATE TRIGGER boom_on_observation BEFORE INSERT ON nodes "
                f"WHEN NEW.type = '{node_type}' "
                "BEGIN SELECT RAISE(ABORT, 'boom'); END")
            conn.commit()
        finally:
            conn.close()

    def switch_embedding_model(self):
        cfg = json.loads(self.core.CONFIG_PATH.read_text())
        cfg["embedding"] = {"model": "another-embedding-model"}
        self.core.CONFIG_PATH.write_text(json.dumps(cfg))

    def restore_flag(self):
        return [tuple(r) for r in self.query("SELECT * FROM embedding_restore_state")]

    # --- calls ------------------------------------------------------------
    def payload(self, **over):
        p = dict(url=URL, title=TITLE, quoted_text=QUOTE, interpretation=INTERP,
                 claim=CLAIM, quote_type="attributed_analysis")
        p.update(over)
        return p

    def observe(self, **over):
        return json.loads(self.server.engram_add_observation(payload_json=json.dumps(self.payload(**over))))

    def observe_impl(self, **over):
        return json.loads(self.obs._add_observation_impl(**self.payload(**over)))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.delenv("ENGRAM_NO_EMBEDDINGS", raising=False)
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import server
    server._configure_paths(str(tmp_path))
    server._ensure_data_dir()
    core = sys.modules["engram_core"]
    obs = server._observation_mod
    core._get_db().close()  # create the store outside any recording
    e = Env(server, core, obs, Rec(), monkeypatch, tmp_path)
    e.arm_dns()
    e.arm_embedder()  # never the real model: a cell that needs another behaviour arms its own
    return e


# ---------------------------------------------------------------------------
# 1. both rows, both ids read back after the ONE commit
# ---------------------------------------------------------------------------

def test_new_url_one_commit_then_both_ids_read_back_evidence_first(env):
    env.arm_trace()
    env.arm_readback_recorder()
    r = env.observe()
    assert r.get("status") == "created", r
    ev_id, ob_id = r["evidence_id"], r["observation_id"]
    assert env.node(ev_id) is not None and env.node(ob_id) is not None
    commits = env.rec.commits()
    assert len(commits) == 1, f"one transaction means one COMMIT, got {commits}: {env.rec.events}"
    verifies = [(i, e) for i, e in enumerate(env.rec.events) if e[0] == "verify"]
    assert [e[1] for _, e in verifies] == [ev_id, ob_id]
    assert verifies[0][1][2] == "source_url" and verifies[1][1][2] == "claim"
    assert all(i > commits[0] for i, _ in verifies), "both read-backs come after the commit"
    assert "evidence_embedding_failure" not in r and "embedding_failure" not in r


def test_reused_evidence_is_not_read_back_control(env):
    """Control: green before the change too. Evidence that was only reused is not read back."""
    first = env.observe()
    assert first.get("status") == "created", first
    env.arm_readback_recorder()
    second = env.observe(claim="A second claim about the same page content.")
    assert second.get("status") == "created", second
    assert second["evidence_id"] == first["evidence_id"]
    verified = [e[1] for e in env.rec.events if e[0] == "verify"]
    assert verified == [second["observation_id"]]


def test_evidence_durability_failure_names_both_ids(env):
    """(d) A failed evidence read-back answers with the evidence id AND the observation id."""
    core = env.core
    env.arm_readback_recorder(
        override=lambda nid, field: (core.DURABILITY_NOT_DURABLE, {"same_conn": False, "fresh_conn": False})
        if field == "source_url" else None)
    r = env.observe()
    assert r.get("status") == "failed_not_durable", r
    assert r["evidence_id"].startswith("ev_")
    assert r["observation_id"].startswith("ob_")
    assert "error" in r and "durability" in r


# ---------------------------------------------------------------------------
# 1b. the text of each vector is the text of the row as stored
# ---------------------------------------------------------------------------

def test_vector_texts_are_the_stored_rows_texts_after_normalising_keywords(env):
    """Control: green before the change too (the old store step embedded from the stored row).
    After the change the vectors are made BEFORE the rows exist, so a text that differs
    from the row makes the store step refuse by name and this cell goes red."""
    env.arm_embedder()
    r = env.observe(recall_summary="Short recall line",
                    recall_keywords=["  alpha ", "alpha", "beta", ""])
    assert r.get("status") == "created", r
    assert "embedding_failure" not in r and "evidence_embedding_failure" not in r
    ob = env.node(r["observation_id"])
    assert json.loads(ob["recall_keywords"]) == ["alpha", "beta"]  # the body normalised them
    expected_obs_text = f"{CLAIM}\nShort recall line alpha beta"
    texts = [e[1] for e in env.rec.events if e[0] == "embed"]
    assert TITLE in texts and expected_obs_text in texts
    assert json.loads(ob["embedding"]) == _vec(expected_obs_text)
    ev = env.node(r["evidence_id"])
    assert ev["source_title"] == TITLE
    assert json.loads(ev["embedding"]) == _vec(TITLE)


def test_non_ascii_texts_are_the_stored_rows_texts_control(env):
    env.arm_embedder()
    r = env.observe(**FANCY)
    assert r.get("status") == "created", r
    assert "embedding_failure" not in r and "evidence_embedding_failure" not in r
    assert json.loads(env.node(r["evidence_id"])["embedding"]) == _vec(FANCY["title"])
    expected = f"{FANCY['claim']}\n{FANCY['recall_summary']} {' '.join(FANCY['recall_keywords'])}"
    assert json.loads(env.node(r["observation_id"])["embedding"]) == _vec(expected)


# ---------------------------------------------------------------------------
# 2. a failure after the evidence insert leaves nothing
# ---------------------------------------------------------------------------

def test_failure_after_the_evidence_insert_leaves_no_row_no_counter_no_history(env):
    env.arm_embedder()
    env.add_trigger_refusing_observations()
    before_seq, before_hist = env.sequences(), env.history_count()
    with pytest.raises(sqlite3.Error):
        env.observe_impl()
    assert env.evidence_rows() == [], "no orphan evidence row"
    assert env.sequences() == before_seq, "no id was used"
    assert env.history_count() == before_hist, "no history row"
    assert env.query("SELECT count(*) AS n FROM nodes WHERE type LIKE 'observation%'")[0]["n"] == 0


def test_insert_evidence_row_neither_commits_nor_reads_back(env):
    env.arm_trace()
    env.arm_readback_recorder()
    plan = env.obs._evidence_plan(url=URL, title=TITLE)
    assert env.rec.first_write() is None, "the plan writes nothing"
    conn = env.core._get_db()
    try:
        ev_id, created, _outcome = env.obs._insert_evidence_row(conn, plan)
        assert created is True and ev_id.startswith("ev_")
        assert conn.in_transaction
        assert env.rec.commits() == []
        assert not [e for e in env.rec.events if e[0] == "verify"]
        assert env.evidence_rows() == [], "not visible from a second connection before the commit"
    finally:
        conn.rollback()
        conn.close()
    assert env.evidence_rows() == []


# ---------------------------------------------------------------------------
# 3. engram_add_evidence alone is exactly as before
# ---------------------------------------------------------------------------

def test_add_evidence_alone_reply_commits_and_reads_back_control(env):
    """Control: green before the change too. Replies are the ones the code before this change gave."""
    file_url = f"file://{env.tmp / 'source.md'}"
    (env.tmp / "source.md").write_text("Local source text for the evidence row.\n")
    env.arm_readback_recorder()

    new = json.loads(env.server.engram_add_evidence(
        payload_json=json.dumps({"url": file_url, "title": "Local source"})))
    ev_id = new["evidence_id"]
    assert new == {"status": "created", "evidence_id": ev_id, "domain": "",
                   "source_date": None, "in_trust_pool": False}, new
    rows = env.query("SELECT source_url, source_title FROM nodes WHERE id = ?", (ev_id,))
    assert rows and rows[0]["source_url"] == file_url, "visible from a second connection"
    assert [e for e in env.rec.events if e[0] == "verify"] == [("verify", ev_id, "source_url")]

    again = json.loads(env.server.engram_add_evidence(
        payload_json=json.dumps({"url": file_url, "title": "Local source"})))
    assert again == {"status": "already_exists", "evidence_id": ev_id,
                     "message": f"Evidence node {ev_id} already registered for this URL."}, again

    blank = json.loads(env.server.engram_add_evidence(payload_json=json.dumps({"url": file_url, "title": " "})))
    assert blank == {"error": "title is required and cannot be empty."}
    scheme = json.loads(env.server.engram_add_evidence(
        payload_json=json.dumps({"url": "conversation://x", "title": "T"})))
    assert scheme["error"].startswith("Unrecognized URL scheme in 'conversation://x'."), scheme


# ---------------------------------------------------------------------------
# 4/5. no vector inside the write window; the similarity search before the first write
# ---------------------------------------------------------------------------

def test_no_embedder_call_between_the_first_write_and_the_commit(env):
    env.arm_embedder()
    env.arm_trace()
    r = env.observe()
    assert r.get("status") == "created", r
    texts = [e[1] for e in env.rec.events if e[0] == "embed"]
    assert TITLE in texts and CLAIM in texts, "the stub was really used"
    assert env.rec.embeds_inside_a_write_window() == []
    first_write = env.rec.first_write()
    assert env.rec.index_of("embed", lambda e: e[1] == TITLE) < first_write
    assert env.rec.index_of("embed", lambda e: e[1].startswith(CLAIM)) < first_write


def test_no_embedder_call_inside_the_write_window_for_a_known_url(env):
    first = env.observe()
    assert first.get("status") == "created", first
    env.arm_embedder()
    env.arm_trace()
    env.rec.events.clear()
    second = env.observe(claim="Another claim about the same page content here.")
    assert second.get("status") == "created" and second["evidence_id"] == first["evidence_id"], second
    assert env.rec.index_of("embed") is not None, "the stub was really used"
    assert env.rec.first_write() is not None
    assert env.rec.embeds_inside_a_write_window() == []


def test_reused_evidence_prepares_no_evidence_vector(env):
    first = env.observe()
    assert first.get("status") == "created", first
    env.arm_embedder()
    env.rec.events.clear()
    second = env.observe(claim="Another claim about the same page content here.")
    assert second.get("status") == "created", second
    assert TITLE not in [e[1] for e in env.rec.events if e[0] == "embed"]


def test_similarity_search_runs_before_the_first_write(env):
    env.arm_embedder()
    env.arm_trace()
    env.arm_similar_recorder()
    r = env.observe()
    assert r.get("status") == "created", r
    similar = env.rec.index_of("similar")
    assert similar is not None
    assert similar < env.rec.first_write(), env.rec.events


# ---------------------------------------------------------------------------
# 6. the anchoring line
# ---------------------------------------------------------------------------

def _anchoring_lines(env):
    path = Path(env.core.DATA_DIR) / "anchoring_advisory.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def test_no_anchoring_line_when_the_observation_insert_fails_control(env):
    """Control: green before the change too (the old code failed before it logged)."""
    env.add_trigger_refusing_observations()
    with pytest.raises(sqlite3.Error):
        env.observe_impl()
    assert _anchoring_lines(env) == []


def test_no_anchoring_line_when_the_write_rolls_back_after_the_measurement(env):
    """The prediction insert fails AFTER the advisory was measured: the old code had
    already written its line, the new code writes none because nothing committed."""
    env.add_trigger_refusing_observations(node_type="prediction")
    with pytest.raises(sqlite3.Error):
        env.observe_impl(is_predictive=True, predicted_event="The level is passed by year end.",
                         resolution_timeframe="2027-12-31")
    assert _anchoring_lines(env) == []
    assert env.evidence_rows() == []


def test_one_anchoring_line_after_the_commit_with_id_and_stamp(env):
    env.arm_trace()
    env.arm_log_recorder()
    r = env.observe()
    assert r.get("status") == "created", r
    logged = [(i, e) for i, e in enumerate(env.rec.events) if e[0] == "log"]
    assert len(logged) == 1
    assert logged[0][0] > max(env.rec.commits()), "the line comes after the commit"
    lines = _anchoring_lines(env)
    assert len(lines) == 1
    assert lines[0]["node_id"] == r["observation_id"] and lines[0]["ts"]
    assert list(lines[0])[:2] == ["ts", "node_id"], "same key order as before"
    assert "anchoring_advisory" in r


def test_a_failure_to_log_never_fails_the_write_control(env):
    """Control: green before the change too."""
    env.arm_log_recorder(boom=True)
    r = env.observe()
    assert r.get("status") == "created", r
    assert env.node(r["observation_id"]) is not None


# ---------------------------------------------------------------------------
# 7. the evidence vector fails, the observation vector works
# ---------------------------------------------------------------------------

def test_evidence_vector_failure_has_its_own_key(env):
    env.arm_embedder(fail_for=lambda text: text == TITLE)
    r = env.observe()
    assert r.get("status") == "created", r
    assert "embedding_failure" not in r, r
    block = r["evidence_embedding_failure"]
    assert block["status"] == "failed" and block["node_id"] == r["evidence_id"]
    assert block["message"].startswith(f"{r['evidence_id']}: ")
    assert env.node(r["evidence_id"])["embedding"] is None
    assert env.node(r["observation_id"])["embedding"] is not None


def test_evidence_vector_fails_then_the_observation_is_refused_leaves_nothing(env):
    """The restore flag is written in the SHARED transaction. A flag helper that commits would
    leave the evidence row, the flag and the used ids behind."""
    env.arm_embedder(fail_for=lambda text: text == TITLE)
    env.add_trigger_refusing_observations()
    before = (env.sequences(), env.history_count(), env.restore_flag())
    with pytest.raises(sqlite3.IntegrityError, match="boom"):
        env.observe_impl()
    assert env.evidence_rows() == []
    assert (env.sequences(), env.history_count(), env.restore_flag()) == before


def test_a_refusal_survives_a_lent_connection_that_refuses_rollback(env):
    """The owner rolls a lent connection back itself; any other rollback error still shows."""
    class Lent:
        error = env.core.LentConnectionRollback("the owner rolls back")

        def rollback(self):
            raise self.error

    lent = Lent()
    env.obs._roll_back_own(lent)
    lent.error = sqlite3.OperationalError("disk")
    with pytest.raises(sqlite3.OperationalError):
        env.obs._roll_back_own(lent)


def test_embedder_unavailable_writes_both_rows_without_a_failure_control(env):
    env.mp.setattr(env.core._embedder, "is_available", lambda: False)
    before = env.restore_flag()
    r = env.observe()
    assert r.get("status") == "created", r
    assert "embedding_failure" not in r and "evidence_embedding_failure" not in r
    assert env.node(r["evidence_id"])["embedding"] is None
    assert env.node(r["observation_id"])["embedding"] is None
    assert env.restore_flag() == before


def test_an_empty_vector_keeps_its_detail_text_control(env):
    env.arm_embedder()
    env.mp.setattr(env.core._embedder, "embed", lambda text, model: None)
    r = env.observe()
    assert r.get("status") == "created", r
    assert r["embedding_failure"]["detail"] == "embed() returned empty/None"


# ---------------------------------------------------------------------------
# 8. a row with the same url added by ANOTHER connection after the first look-up
# ---------------------------------------------------------------------------

def _add_row_from_another_connection(env, ev_id, metadata='{"evidence_type": "web_page"}'):
    def on_dns(_host):
        conn = sqlite3.connect(str(env.core.DB_PATH))
        try:
            conn.execute(
                "INSERT INTO nodes (id, type, created_at, source_url, source_title, source_domain, metadata) "
                "VALUES (?, 'evidence', ?, ?, ?, ?, ?)",
                (ev_id, "2026-01-01T00:00:00Z", URL, "Other writer title", "one-txn.example.org",
                 metadata))
            conn.commit()
        finally:
            conn.close()
    return on_dns


def test_same_url_added_concurrently_is_reused_not_duplicated(env):
    ev_id = _nid("ev", 900)
    env.arm_embedder()
    env.arm_dns(on_dns=_add_row_from_another_connection(env, ev_id))
    before_seq = env.sequences()
    out = {}
    r = env.observe_impl(evidence_type="pdf", _evidence_created_out=out)
    assert r.get("status") == "created", r
    assert r["evidence_id"] == ev_id
    assert len(env.evidence_rows()) == 1
    assert out == {"created": False}
    assert r["evidence_type_conflict"] == {"existing": "web_page", "attempted": "pdf"}
    cites = env.query("SELECT target_id FROM edges WHERE source_id = ? AND relation = 'cites'",
                      (r["observation_id"],))
    assert [c["target_id"] for c in cites] == [ev_id]
    assert env.node(ev_id)["embedding"] is None, "the prepared evidence vector is stored nowhere"
    assert env.query("SELECT count(*) AS n FROM nodes WHERE type = 'evidence' AND embedding IS NOT NULL")[0]["n"] == 0
    assert env.sequences().get("ev") == before_seq.get("ev"), "no evidence id was used"


def test_metadata_lands_on_a_concurrently_added_row_that_has_none(env):
    ev_id = _nid("ev", 900)
    env.arm_dns(on_dns=_add_row_from_another_connection(env, ev_id, metadata=None))
    r = env.observe_impl(evidence_type="pdf", original_url="https://one-txn.example.org/first")
    assert r.get("status") == "created" and r["evidence_id"] == ev_id, r
    assert "evidence_type_conflict" not in r
    meta = json.loads(env.node(ev_id)["metadata"])
    assert meta["evidence_type"] == "pdf" and meta["original_url"] == "https://one-txn.example.org/first"


def test_add_evidence_alone_reuses_a_concurrently_added_row(env):
    """The standalone tool shares the insert, so it takes the same answer: the row that is there wins.
    Before this change it created a second row for the url."""
    ev_id = _nid("ev", 900)
    env.arm_dns(on_dns=_add_row_from_another_connection(env, ev_id))
    before_seq = env.sequences()
    r = json.loads(env.server.engram_add_evidence(payload_json=json.dumps({"url": URL, "title": TITLE})))
    assert r == {"status": "already_exists", "evidence_id": ev_id,
                 "message": f"Evidence node {ev_id} already registered for this URL."}, r
    assert len(env.evidence_rows()) == 1
    assert env.sequences().get("ev") == before_seq.get("ev"), "no evidence id was used"


def test_second_lookup_is_after_begin_immediate_and_before_the_insert(env):
    env.arm_trace()
    r = env.observe()
    assert r.get("status") == "created", r
    events = env.rec.events
    begin = next(i for i, e in enumerate(events)
                 if e[0] == "sql" and e[2].strip().upper().startswith("BEGIN IMMEDIATE"))
    conn_tag = events[begin][1]
    insert = next(i for i, e in enumerate(events)
                  if e[0] == "sql" and e[1] == conn_tag and e[2].lstrip().upper().startswith("INSERT INTO NODES"))
    lookups = [i for i, e in enumerate(events)
               if e[0] == "sql" and e[1] == conn_tag and "source_url" in e[2]
               and "type = 'evidence'" in e[2] and e[2].lstrip().upper().startswith("SELECT")
               and i < insert]
    assert lookups, "a look-up of the url ran on the writing connection"
    assert begin < max(lookups) < insert, events


# ---------------------------------------------------------------------------
# 9. batch: first item fails after the evidence insert, second succeeds
# ---------------------------------------------------------------------------

def test_batch_first_item_fails_second_item_creates_the_one_row(env):
    first_claim, second_claim = "First batch claim about the page.", "Second batch claim about the page."
    fired = {"done": False}

    def on_embed(text):
        # The evidence vector is made first; the model changes while the observation's is made.
        if text == first_claim and not fired["done"] and ("embed", TITLE) in env.rec.events:
            fired["done"] = True
            env.switch_embedding_model()  # the first item's write is refused at the store step

    env.arm_embedder(on_embed=on_embed)
    items = [
        {"quoted_text": QUOTE, "interpretation": INTERP, "claim": first_claim, "quote_type": "attributed_analysis"},
        {"quoted_text": QUOTE, "interpretation": INTERP, "claim": second_claim, "quote_type": "attributed_analysis"},
    ]
    out = json.loads(env.obs._add_observation_batch_impl(
        observations_json=json.dumps(items), url=URL, title=TITLE))
    res = out["results"]
    assert "error" in res[0] and res[0].get("status") != "created", res[0]
    assert res[1]["status"] == "created", res[1]
    assert out["evidence_created"] is True
    assert len(env.evidence_rows()) == 1
    assert res[1]["evidence_id"] == env.evidence_rows()[0]["id"] == out["evidence_id"]
    cites = env.query("SELECT source_id FROM edges WHERE target_id = ? AND relation = 'cites'",
                      (out["evidence_id"],))
    assert [c["source_id"] for c in cites] == [res[1]["observation_id"]]


# ---------------------------------------------------------------------------
# 10. url refusals: before any write, texts unchanged, DNS outside any transaction
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url, start", [
    ("conversation://made-up", "Failed to create evidence node: Unrecognized URL scheme in 'conversation://made-up'."),
    ("https://session-transcript/x", "Failed to create evidence node: Invalid hostname 'session-transcript' in URL"),
    ("http://localhost/x", "Failed to create evidence node: Cannot cite a localhost URL directly"),
])
def test_url_refusals_write_nothing_and_keep_their_text_control(env, url, start):
    """Control: green before the change too."""
    env.arm_trace()
    before = env.sequences()
    r = env.observe(url=url)
    assert r["error"].startswith(start), r
    assert env.rec.first_write() is None
    assert env.sequences() == before


def test_dns_refusal_writes_nothing_and_keeps_its_text_control(env):
    """Control: green before the change too."""
    env.arm_dns(error=socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided"))
    env.arm_trace()
    r = env.observe()
    assert r["error"].startswith(
        "Failed to create evidence node: DNS resolution failed for 'one-txn.example.org'"), r
    assert env.rec.first_write() is None
    assert env.rec.index_of("dns") is not None


def test_dns_lookup_is_before_the_first_write_control(env):
    """Control: green before the change too."""
    env.arm_trace()
    r = env.observe()
    assert r.get("status") == "created", r
    assert env.rec.index_of("dns") < env.rec.first_write()


# ---------------------------------------------------------------------------
# 11. predictive observation: the prediction gets its OWN vector
# ---------------------------------------------------------------------------

def test_prediction_gets_its_own_vector_not_the_observations(env):
    env.arm_embedder()
    event = "The index closes above the stated level by year end."
    r = env.observe(is_predictive=True, predicted_event=event, resolution_timeframe="2027-12-31")
    assert r.get("status") == "created", r
    assert "embedding_failure" not in r and "prediction_embedding_failure" not in r, r
    ob = env.node(r["observation_id"])
    pred = env.node(r["prediction_id"])
    assert json.loads(ob["embedding"]) == _vec(CLAIM)
    assert json.loads(pred["embedding"]) == _vec(event)
    assert ob["embedding"] != pred["embedding"]


# ---------------------------------------------------------------------------
# visible changes (e) and the refusal of a vector that does not belong to the row
# ---------------------------------------------------------------------------

def test_store_failure_reports_the_fixed_code_not_the_exception_text(env):
    """(e) The vector was made but could not be stored: the detail is EMBED_STORE_FAILED_CODE."""
    core = env.core
    env.arm_embedder()
    real = core._store_embedding_vector

    def store(conn, node_id, vector):
        if node_id.startswith("ob_"):
            return core.EmbeddingOutcome(status="failed", node_id=node_id, stage="store",
                                         detail="OperationalError('database is locked')")
        return real(conn, node_id, vector)

    env.mp.setattr(core, "_store_embedding_vector", store)
    r = env.observe()
    assert r.get("status") == "created", r
    assert r["embedding_failure"]["detail"] == core.EMBED_STORE_FAILED_CODE
    assert "locked" not in json.dumps(r["embedding_failure"])


def test_model_changed_between_vector_and_write_refuses_with_nothing_written(env):
    """(e) The embedding model changed in config.json after the vector was made."""
    # The evidence vector is made first; the model changes while the observation's is made.
    env.arm_embedder(on_embed=lambda text: env.switch_embedding_model()
                     if text == CLAIM and ("embed", TITLE) in env.rec.events else None)
    before_seq, before_hist = env.sequences(), env.history_count()
    r = env.observe()
    assert r["error"].startswith("nothing was written: "), r
    assert "status" not in r
    assert env.evidence_rows() == []
    assert env.sequences() == before_seq and env.history_count() == before_hist
    assert env.query("SELECT count(*) AS n FROM nodes WHERE type LIKE 'observation%'")[0]["n"] == 0
    assert _anchoring_lines(env) == []


def test_refused_prepared_vector_for_the_observation_alone_rolls_the_evidence_back(env):
    core = env.core
    env.arm_embedder()
    real = core._store_prepared_embedding

    def store(conn, node_id, block):
        if node_id.startswith("ob_"):
            raise core.PreparedVectorRefused("recipe_changed", "the vector is not of the text of the node as written",
                                             "unused")
        return real(conn, node_id, block)

    env.mp.setattr(core, "_store_prepared_embedding", store)
    before_seq = env.sequences()
    r = env.observe()
    assert r == {"error": "nothing was written: the vector is not of the text of the node as written"}, r
    assert env.evidence_rows() == []
    assert env.sequences() == before_seq
