"""Cells for the owner's read op `engram_add_observation_read` (piece 3a of #5473, part of #2652): the three facts an
observation write needs from the store (the author check, the evidence row, the similar observations) in ONE read.

Written BEFORE the implementation. The names the cells rely on:
  * `engramd_owner.INTERNAL_READ_METHODS` (the op's own declaration; it is not a key of `TOOL_READ_METHODS`),
    `SIMILAR_SEARCH_DEADLINE_S` (1.0) and `SIMILAR_SEARCH_MARGIN_S` (0.25), the owner's `_arm_read_deadline`;
  * `engram_core.SIMILAR_READ_ONLY_REASONS` (`deadline`, `too_large`), beside `SIMILAR_NOT_RUN_REASONS`;
  * `engram_observation.SIMILAR_OBSERVATION_SEARCH`: the one constant both callers of the search read;
  * `engram_tool_reads._author_block`, `_evidence_block`, `_similar_block` are NOT patched here: the cells patch
    the lower-level functions the body calls (`core._similar_existing_matches`, `core._similarity_probe_vector`,
    `core._semantic_search`, `engram_idf.extract_keywords`, `observation._find_person_repair_hint`).
Wire: params exactly {claim, author_id, evidence, vectors}; reply {"status": "ok", "result": <json text>} with
{"author", "evidence", "similar": {"ran", "reason", "matches"}}.

The clock: a stop is made deterministic by moving the OWNER's clock forward in the calling thread only, for the
length of one slow statement (`Skew`), so no cell sleeps and no short statement is stopped by chance.
"""
from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import sys
import threading
import time
import uuid

import pytest

from _owner_platform import requires_linux_owner
from test_s3a_tool_reads_5297 import ABSENT, real_owner_process
from test_s3b_embedding_reads_5438 import SURFACE, EmbedEnv, QUERY_TEXT, _SLOW_SQL, standin

pytestmark = requires_linux_owner

OP = "engram_add_observation_read"
CLAIM = "amber basalt cobalt dune ember"  # BOTH and the filler row hold every word; the semantic-only row lacks one
FILLERS = " ".join(f"filler{n:03d}" for n in range(60))
MARK_CLAIM, MARK_AUTHOR, MARK_URL = "zebra5473claim", "zebra5473author", "https://example.com/zebra5473url"
TYPES = {"observation_factual", "observation_predictive"}
COLUMNS = ("evidence_id", "recall_summary", "recall_keywords")  # written out here on purpose: the op must equal them
AUTHOR_KEYS, EVIDENCE_KEYS, SIMILAR_KEYS = {"shape_ok", "current", "hint"}, {"id", "source_url", "source_type"}, {
    "ran", "reason", "matches"}


# ===================================================================================================== the store


class ReadEnv(EmbedEnv):
    """The embedder-up store, plus: three observations that make a keyword match, a semantic match and one that is
    both; the people and the evidence rows the facts are read from."""

    def __init__(self):
        super().__init__(graph=False)
        try:
            self._plant()
        except BaseException:
            self.close()
            raise

    def _obs(self, claim: str, n: int) -> str:
        reply = json.loads(self.srv.engram_add_observation(payload_json=json.dumps({
            "url": f"https://example.com/read{n}", "title": f"Read source {n}", "quoted_text": claim,
            "interpretation": "Test interpretation.", "claim": claim, "quote_type": "attributed_analysis"})))
        assert "observation_id" in reply, reply
        return reply["observation_id"]

    def _clone(self, node_id: str, **change) -> None:
        conn = sqlite3.connect(str(self.home / "knowledge.db"))
        conn.row_factory = sqlite3.Row
        try:
            values = dict(conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone())
            values.update(change)
            conn.execute(f"INSERT INTO nodes ({','.join(values)}) VALUES ({','.join('?' * len(values))})",
                         list(values.values()))
            conn.commit()
        finally:
            conn.close()

    def _plant(self):
        self.both = self._obs(CLAIM, 1)  # a keyword match and a semantic match at once
        self.filler = self._obs(f"{CLAIM} {FILLERS}", 2)  # every word, but far in meaning: keyword only
        self.sem = self._obs("amber basalt cobalt dune", 3)  # one word short: semantic only
        old = self._obs(f"{CLAIM} dormant", 4)  # not current: in no list
        self.sql("UPDATE nodes SET is_current = 0 WHERE id = ?", (old,))
        self.tool("engram_ask", question=CLAIM)  # another type with the same words: in no list
        self.embed_all()
        # after the vectors, so the stored vectors stay claim-only and the three rows differ in these columns
        self.sql("UPDATE nodes SET recall_summary = ?, recall_keywords = ? WHERE id = ?",
                 ("summary of both", json.dumps(["kb1", "kb2"]), self.both))
        self.sql("UPDATE nodes SET recall_summary = ? WHERE id = ?", ("summary of filler", self.filler))
        self.sql("UPDATE nodes SET recall_keywords = ? WHERE id = ?", (json.dumps(["ks"]), self.sem))
        # people
        self.self_person = self.sql("SELECT id FROM nodes WHERE type = 'person'")[0][0]
        self.person = json.loads(self.srv.engram_add_person(payload_json=json.dumps({"name": "Quillon Marsh"})))[
            "person_id"]
        self.old_person = json.loads(self.srv.engram_add_person(payload_json=json.dumps({"name": "Odalys Vern"})))[
            "person_id"]
        self.sql("UPDATE nodes SET is_current = 0 WHERE id = ?", (self.old_person,))
        self._clone(self.both, id="pn_7777", is_current=0)  # a pn_ id of a node that is not a person
        # evidence
        self.ev = self.sql("SELECT id FROM nodes WHERE type = 'evidence' AND source_url = ?",
                           ("https://example.com/read1",))[0][0]
        self.sql("UPDATE nodes SET source_type = 'document' WHERE id = ?", (self.ev,))
        self._clone(self.ev, id="ev-dup-new", source_url="https://example.com/dup", created_at="2026-02-02T00:00:00",
                    source_type="conversation")  # newest by date, LOWEST rowid
        self._clone(self.ev, id="ev-dup-old", source_url="https://example.com/dup", created_at="2026-01-01T00:00:00",
                    source_type="file")  # older, higher rowid
        self._clone(self.ev, id="ev-tie-low", source_url="https://example.com/tie", created_at="2026-03-03T00:00:00",
                    source_type="web_page")  # tied date, lower rowid
        self._clone(self.ev, id="ev-tie-high", source_url="https://example.com/tie", created_at="2026-03-03T00:00:00",
                    source_type="file")  # tied date, HIGHER rowid
        self._clone(self.ev, id="ev-gone", source_url="https://example.com/gone", is_current=0,
                    source_type="document")  # superseded
        self._clone(self.ev, id="ev-bare", source_url=None, source_type=None)  # neither column filled
        self.embed_all()

    def sql(self, sql, args=()):
        return self._sql(sql, args)

    def direct_matches(self, claim: str, vector="standin") -> list:
        """What the helper returns for `claim` on this store, called straight (the one the op must equal)."""
        conn = self.core._get_db()
        try:
            return self.core._similar_existing_matches(
                conn, claim, probe_vector=standin(claim) if vector == "standin" else vector,
                type_filter=set(TYPES), extra_columns=COLUMNS)
        finally:
            conn.close()

    def hint(self, offending: str):
        conn = self.core._get_db()
        try:
            return sys.modules["engram_observation"]._find_person_repair_hint(conn, offending)
        finally:
            conn.close()


@pytest.fixture(scope="module")
def fx():
    env = ReadEnv()
    try:
        yield env
    finally:
        env.close()


@contextlib.contextmanager
def recording_locks(o):
    real = o._light.lock, o._heavy.lock
    o._light.lock, o._heavy.lock = RecLock(), RecLock()
    try:
        yield
        assert o._light.lock.timeouts == [] and o._heavy.lock.timeouts == [], "a lock was taken"
    finally:
        o._light.lock, o._heavy.lock = real


# ===================================================================================================== the wire


def params(env, claim=CLAIM, author_id=None, evidence="default", vectors="default") -> dict:
    return {
        "claim": claim, "author_id": author_id,
        "evidence": {"id": env.ev} if evidence == "default" else evidence,
        "vectors": env.vectors(claim) if vectors == "default" else vectors,
    }


def ask(env, owner, p: dict, seconds: float = 20.0) -> dict:
    """One request into the owner's dispatch; its EXECUTION deadline is `seconds` from now."""
    return owner._dispatch({
        "contract_version": env.ec.CONTRACT_VERSION, "method": OP, "params": p, "request_id": uuid.uuid4().hex,
    }, time.monotonic() + env.eo.READ_RESPONSE_RESERVE + seconds)


def result(reply: dict) -> dict:
    assert reply.get("status") == "ok", reply
    return json.loads(reply["result"])


def refused(reply: dict, reason: str) -> bool:
    return reply.get("status") == "rejected" and reply.get("reason") == reason and "result" not in reply


def facts(body: dict) -> dict:
    return {"author": body["author"], "evidence": body["evidence"]}


def similar(body: dict) -> dict:
    return body["similar"]


class RecLock:
    """A stand-in for a lane's lock that records every acquire."""

    def __init__(self):
        self.inner, self.timeouts = threading.Lock(), []

    def acquire(self, blocking=True, timeout=-1):
        self.timeouts.append(timeout)
        return self.inner.acquire(blocking, timeout)

    def release(self):
        self.inner.release()

    def locked(self):
        return self.inner.locked()


@contextlib.contextmanager
def running(target):
    out: list = []
    thread = threading.Thread(target=lambda: out.append(target()), daemon=True)
    thread.start()
    try:
        yield out
    finally:
        thread.join(timeout=30)
        assert not thread.is_alive(), "the thread did not end"


def lane_of(env, owner) -> str:
    conn = env.core._get_db()
    for lane in (owner._light, owner._heavy):
        if lane.lent is not None and conn is lane.lent:
            return lane.name
    return "none"


class Skew:
    """The owner's clock, moved forward in the CALLING thread only while `ahead()` is open. A statement run inside it
    that lasts long enough to reach the progress handler is stopped by whatever deadline is armed then; a statement
    outside it is not."""

    def __init__(self, eo, monkeypatch):
        self.thread, self.offset, real = threading.get_ident(), 0.0, eo.time
        skew = self

        class Clock:
            def monotonic(self_):
                return real.monotonic() + (skew.offset if threading.get_ident() == skew.thread else 0.0)

            def __getattr__(self_, name):
                return getattr(real, name)

        monkeypatch.setattr(eo, "time", Clock())

    @contextlib.contextmanager
    def ahead(self, seconds: float = 1000.0):
        self.offset = seconds
        try:
            yield
        finally:
            self.offset = 0.0

    def slow(self, conn) -> None:
        """One slow statement under the moved clock: it is stopped (sqlite3.OperationalError) by the armed deadline."""
        with self.ahead():
            conn.execute(_SLOW_SQL).fetchall()


class Proxy:
    """Wraps the connection the helper is given: `action(conn)` runs before a statement whose text holds `needle`."""

    def __init__(self, conn, needle, action):
        self._conn, self._needle, self._action = conn, needle, action

    def execute(self, sql, *a, **k):
        if self._needle in sql:
            self._action(self._conn)
        return self._conn.execute(sql, *a, **k)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def through_proxy(env, monkeypatch, needle, action):
    """The helper is handed a Proxy of the connection it would have got."""
    real = env.core._similar_existing_matches

    def wrapped(conn, *a, **k):
        return real(Proxy(conn, needle, action), *a, **k)

    monkeypatch.setattr(env.core, "_similar_existing_matches", wrapped)


def log_text(caplog) -> str:
    """Every line any logger wrote, message, arguments and traceback text."""
    out = []
    for r in caplog.records:
        out.append(r.getMessage())
        if r.exc_info:
            out.append(logging.Formatter().formatException(r.exc_info))
        if r.exc_text:
            out.append(r.exc_text)
    return "\n".join(out)


def healthy(env):
    """-> the facts and the similar block of the untouched op for the default params."""
    with env.owner() as o:
        body = result(ask(env, o, params(env)))
    return body


# ===================================================================================================== controls


def test_control_the_store_holds_the_three_kinds_of_match(fx):
    """The cells below compare with this list; it must hold a keyword match, a semantic match and one that is both,
    and none of the distractors (another type, a row that is not current)."""
    direct = fx.direct_matches(CLAIM)
    by_id = {m["id"]: m for m in direct}
    assert by_id[fx.both]["match_type"] == "keyword", direct  # the semantic copy of it is dropped
    assert by_id[fx.filler]["match_type"] == "keyword"
    assert by_id[fx.sem]["match_type"] == "semantic" and by_id[fx.sem]["similarity"] > 0.4
    assert len(direct) == 3, direct
    assert len({m["evidence_id"] for m in direct}) == 3
    outcome: dict = {}
    conn = fx.core._get_db()
    try:
        fx.core._similar_existing_matches(conn, CLAIM, probe_vector=standin(CLAIM), type_filter=set(TYPES),
                                          extra_columns=COLUMNS, outcome=outcome)
    finally:
        conn.close()
    assert outcome == {"ran": "full", "reason": None}


# ===================================================================================================== the shape (R8)


@requires_linux_owner
def test_r8_the_reply_has_exactly_these_keys_at_every_level(fx):
    with fx.owner() as o:
        reply = ask(fx, o, params(fx, author_id=fx.person))
    assert set(reply) == {"status", "result"}
    body = result(reply)
    assert set(body) == {"author", "evidence", "similar"}
    assert set(body["author"]) == AUTHOR_KEYS
    assert set(body["evidence"]) == EVIDENCE_KEYS
    assert set(body["similar"]) == SIMILAR_KEYS
    assert body["similar"]["matches"], "the store has matches: the key sets below would not be looked at"
    for m in body["similar"]["matches"]:
        expected = {"id", "claim", "confidence", "match_type", *COLUMNS} | ({"similarity"} if m[
            "match_type"] == "semantic" else set())
        assert set(m) == expected, m


@requires_linux_owner
def test_r8_null_author_and_missing_evidence_keep_their_keys(fx):
    with fx.owner() as o:
        body = result(ask(fx, o, params(fx, evidence={"id": "no-such-row"})))
    assert body["author"] is None and body["evidence"] is None and set(body) == {"author", "evidence", "similar"}


# ===================================================================================================== author (R6, 6, 7)


AUTHOR_CASES = [
    "null", "namespaced", "current", "superseded", "missing", "not_a_person", "bad_near", "bad_far", "newline",
    "bad_non_person_id", "upper_case", "blank_before",
]


def expected_author(env, case):
    return {
        "null": (None, None),
        "namespaced": ("orcid:0000-0002-1825-0097", {"shape_ok": True, "current": None, "hint": None}),
        "current": (env.person, {"shape_ok": True, "current": True, "hint": None}),
        "superseded": (env.old_person, {"shape_ok": True, "current": False, "hint": None}),
        "missing": ("pn_9999", {"shape_ok": True, "current": False, "hint": None}),
        "not_a_person": ("pn_7777", {"shape_ok": True, "current": False, "hint": None}),
        "bad_near": ("Quilon Marsh", {"shape_ok": False, "current": None, "hint": env.hint("Quilon Marsh")}),
        "bad_far": ("zzzzqqqq", {"shape_ok": False, "current": None, "hint": env.hint("zzzzqqqq")}),
        "newline": (f"{env.person}\n", {"shape_ok": True, "current": False, "hint": None}),
        "bad_non_person_id": (env.both, {"shape_ok": False, "current": None, "hint": env.hint(env.both)}),
        # an id that is nearly right is a bad shape, as in the gate: never tidied up and then looked up
        "upper_case": (env.person.upper(), {"shape_ok": False, "current": None, "hint": env.hint(env.person.upper())}),
        "blank_before": (f" {env.person}", {"shape_ok": False, "current": None, "hint": env.hint(f" {env.person}")}),
    }[case]


@requires_linux_owner
@pytest.mark.parametrize("case", AUTHOR_CASES)
def test_r6_the_author_object_is_this_whole_object(fx, case):
    """Each whole object compared. Wrong builds: `current` asked for a namespaced id (False, not null); the hint
    sent for a good shape; the hint left out; `current` asked without the type; a hint for a bad shape of `null`."""
    author_id, expected = expected_author(fx, case)
    with fx.owner() as o:
        body = result(ask(fx, o, params(fx, author_id=author_id)))
    assert body["author"] == expected, (case, body["author"])


def test_r6_the_hints_are_the_two_sentences_the_gate_has_today(fx):
    near, far = fx.hint("Quilon Marsh"), fx.hint("zzzzqqqq")
    assert near.startswith("Did you mean") and fx.person in near and "Quillon Marsh" in near, near
    assert far.startswith("No existing person node's name/aliases resembles this ID"), far
    assert near != far


@requires_linux_owner
def test_r6_a_bad_shape_with_no_person_at_all_has_a_null_hint(fx):
    """The helper answers None when no person is current; the op sends null, never a made-up sentence."""
    ids = [r[0] for r in fx.sql("SELECT id FROM nodes WHERE type = 'person' AND is_current = 1")]
    for pid in ids:
        fx.sql("UPDATE nodes SET is_current = 0 WHERE id = ?", (pid,))
    try:
        with fx.owner() as o:
            body = result(ask(fx, o, params(fx, author_id="zzzzqqqq")))
    finally:
        for pid in ids:
            fx.sql("UPDATE nodes SET is_current = 1 WHERE id = ?", (pid,))
    assert body["author"] == {"shape_ok": False, "current": None, "hint": None}


@requires_linux_owner
def test_6_the_hint_is_built_in_the_owner_and_only_for_a_bad_shape(fx, monkeypatch):
    """The hint's builder runs for a bad shape and for no other id. Wrong build: for every id."""
    observation = sys.modules["engram_observation"]
    real, calls = observation._find_person_repair_hint, []
    monkeypatch.setattr(observation, "_find_person_repair_hint", lambda *a: calls.append(a[1]) or real(*a))
    with fx.owner() as o:
        for author_id in (None, fx.person, "orcid:1", "pn_9999", "zzzzqqqq"):
            ask(fx, o, params(fx, author_id=author_id))
    assert calls == ["zzzzqqqq"], calls


@requires_linux_owner
def test_8_the_op_does_not_read_the_hard_gate_setting(fx):
    """The server decides what the hard gate setting means; the op answers the same with the gate off. Wrong build:
    the body reads the setting and answers null."""
    path = fx.home / "config.json"
    cfg = json.loads(path.read_text())
    off = {**cfg, "standpoint": {"author_id_hard_gate": False}}
    path.write_text(json.dumps(off), encoding="utf-8")
    try:
        with fx.owner() as o:
            body = result(ask(fx, o, params(fx, author_id="zzzzqqqq")))
    finally:
        path.write_text(json.dumps(cfg), encoding="utf-8")
    assert body["author"] == {"shape_ok": False, "current": None, "hint": fx.hint("zzzzqqqq")}


# ===================================================================================================== evidence (R5, 10, 11)


def row_of(env, node_id):
    r = env.sql("SELECT id, source_url, source_type FROM nodes WHERE id = ?", (node_id,))[0]
    return {"id": r[0], "source_url": r[1], "source_type": r[2]}


@requires_linux_owner
def test_10_an_evidence_id_gives_the_row_with_its_source_type(fx):
    with fx.owner() as o:
        body = result(ask(fx, o, params(fx)))
    assert body["evidence"] == row_of(fx, fx.ev) == {
        "id": fx.ev, "source_url": "https://example.com/read1", "source_type": "document"}


@requires_linux_owner
@pytest.mark.parametrize("which", ["missing", "observation", "person"])
def test_10_an_id_with_no_evidence_row_gives_null(fx, which):
    """Missing, and the id of a node of another type. Wrong build: the type test dropped (the observation's row)."""
    target = {"missing": "ev-none", "observation": fx.both, "person": fx.person}[which]
    with fx.owner() as o:
        body = result(ask(fx, o, params(fx, evidence={"id": target})))
    assert body["evidence"] is None


@requires_linux_owner
@pytest.mark.parametrize("before, after", [(" ", ""), ("", " "), ("", "\n")])
def test_10_an_evidence_id_is_taken_raw(fx, before, after):
    """No clean-up of the id, as for the url: a blank beside a stored id is a different id. Wrong build: strip it."""
    with fx.owner() as o:
        body = result(ask(fx, o, params(fx, evidence={"id": f"{before}{fx.ev}{after}"})))
    assert body["evidence"] is None


@requires_linux_owner
def test_10_an_empty_column_of_the_evidence_row_stays_null(fx):
    """A row with no url and no source type. Wrong builds: a default source type; an empty text for the url."""
    with fx.owner() as o:
        body = result(ask(fx, o, params(fx, evidence={"id": "ev-bare"})))
    assert body["evidence"] == {"id": "ev-bare", "source_url": None, "source_type": None}


@requires_linux_owner
def test_a_blank_claim_and_a_blank_author_are_not_refused_as_empty(fx):
    """Only the empty text is refused as a param. A blank author is a bad shape, with the gate's sentence. Wrong
    builds: strip before the test for empty."""
    with fx.owner() as o:
        blank_claim = result(ask(fx, o, params(fx, claim=" ")))
        blank_author = result(ask(fx, o, params(fx, author_id=" ")))
    assert blank_claim["evidence"] == row_of(fx, fx.ev)
    assert blank_author["author"] == {"shape_ok": False, "current": None, "hint": fx.hint(" ")}


@requires_linux_owner
def test_r5_a_superseded_evidence_row_by_id_is_found(fx):
    """By id the row is read whether or not it is current. Wrong build: `is_current = 1` added."""
    with fx.owner() as o:
        body = result(ask(fx, o, params(fx, evidence={"id": "ev-gone"})))
    assert body["evidence"] == row_of(fx, "ev-gone") and fx.sql(
        "SELECT is_current FROM nodes WHERE id = 'ev-gone'")[0][0] == 0


@requires_linux_owner
def test_r5_a_superseded_evidence_row_by_url_is_found(fx):
    """Today's url look-up filters on the type and nothing else. Wrong build: `is_current = 1` added."""
    with fx.owner() as o:
        body = result(ask(fx, o, params(fx, evidence={"url": "https://example.com/gone"})))
    assert body["evidence"] == row_of(fx, "ev-gone")


@requires_linux_owner
def test_11_two_rows_with_one_url_give_the_newest_by_date(fx):
    """The newest `created_at` is the row with the LOWER rowid here. Wrong builds: no order; rowid first."""
    with fx.owner() as o:
        body = result(ask(fx, o, params(fx, evidence={"url": "https://example.com/dup"})))
    assert body["evidence"] == row_of(fx, "ev-dup-new") and body["evidence"]["source_type"] == "conversation"


@requires_linux_owner
def test_r5_equal_dates_give_the_higher_rowid(fx):
    """Wrong build: `ORDER BY created_at DESC` alone (no tie-break), or ascending rowid."""
    with fx.owner() as o:
        body = result(ask(fx, o, params(fx, evidence={"url": "https://example.com/tie"})))
    assert body["evidence"] == row_of(fx, "ev-tie-high") and body["evidence"]["source_type"] == "file"


@requires_linux_owner
@pytest.mark.parametrize("url", ["https://example.com/no-such-page", "https://example.com/dup/", " https://example.com/dup",
                                 "HTTPS://EXAMPLE.COM/DUP"])
def test_12_a_url_with_no_row_is_null_and_the_url_is_taken_raw(fx, url):
    """The raw url, no clean-up: a near miss of a stored url is a different url. Wrong build: strip, lowercase or
    drop the slash before looking it up."""
    with fx.owner() as o:
        body = result(ask(fx, o, params(fx, evidence={"url": url})))
    assert body["evidence"] is None


@requires_linux_owner
def test_the_evidence_look_up_only_reads_the_type_evidence(fx):
    """An observation's own url is no evidence row: the url of a row of another type gives null."""
    fx.sql("UPDATE nodes SET source_url = ? WHERE id = ?", ("https://example.com/not-evidence", fx.both))
    try:
        with fx.owner() as o:
            body = result(ask(fx, o, params(fx, evidence={"url": "https://example.com/not-evidence"})))
    finally:
        fx.sql("UPDATE nodes SET source_url = NULL WHERE id = ?", (fx.both,))
    assert body["evidence"] is None


# ===================================================================================================== similar (R7, 5)


@requires_linux_owner
def test_r7_the_matches_are_what_the_helper_returns_on_the_same_store(fx):
    """Order and keys included, for a store with a keyword match, a semantic match and one that is both. Wrong
    builds: another type filter; other columns; the probe made from another text."""
    expected = json.loads(json.dumps(fx.direct_matches(CLAIM)))
    with fx.owner() as o:
        body = result(ask(fx, o, params(fx)))
    assert similar(body) == {"ran": "full", "reason": None, "matches": expected}
    assert {m["match_type"] for m in expected} == {"keyword", "semantic"}


@requires_linux_owner
def test_r7_the_search_uses_the_one_constant_the_write_uses(fx, monkeypatch):
    """What the write calls the helper with and what the op calls it with are equal (the type filter and the three
    columns), read off the helper's own arguments."""
    core = fx.core
    seen = []
    real = core._similar_existing_matches

    def spy(conn, claim, **kwargs):
        seen.append((claim, kwargs["type_filter"], tuple(kwargs["extra_columns"])))
        return real(conn, claim, **kwargs)

    monkeypatch.setattr(core, "_similar_existing_matches", spy)
    with fx.owner() as o:
        ask(fx, o, params(fx))
    assert seen == [(CLAIM, TYPES, COLUMNS)], seen
    seen.clear()
    reply = json.loads(fx.srv.engram_add_observation(payload_json=json.dumps({
        "url": "https://example.com/read-spy", "title": "Spy", "quoted_text": "a quote that is long enough",
        "interpretation": "Test.", "claim": "a claim about nothing that matches", "quote_type": "attributed_analysis"})))
    assert "observation_id" in reply, reply
    assert [(t, c) for _, t, c in seen] == [(TYPES, COLUMNS)], seen
    assert sys.modules["engram_observation"].SIMILAR_OBSERVATION_SEARCH["type_filter"] == TYPES


@requires_linux_owner
def test_5_the_embedder_down_gives_the_keyword_half_only(fx):
    """`available: false`, no text: keyword matches, `ran: keywords`. Wrong build: refuse the read."""
    expected = json.loads(json.dumps(fx.direct_matches(CLAIM, vector=None)))
    assert {m["match_type"] for m in expected} == {"keyword"} and len(expected) == 2
    with fx.owner() as o:
        body = result(ask(fx, o, params(fx, vectors=fx.vectors(available=False))))
    assert similar(body) == {"ran": "keywords", "reason": "no_query_vector", "matches": expected}


@requires_linux_owner
def test_3_no_vector_index_keeps_the_keyword_matches(fx, monkeypatch):
    """The lane's index did not load: the keyword matches are listed, `ran` says keywords, the reason is the
    helper's. Wrong build: the old `except` (empty list)."""
    monkeypatch.setattr(fx.eo, "_load_tool_read_vec", lambda *a: False)
    expected = json.loads(json.dumps(fx.direct_matches(CLAIM, vector=None)))
    with fx.owner() as o:
        reply = ask(fx, o, params(fx))
        assert o._heavy.vec_failed
    body = result(reply)
    assert similar(body) == {"ran": "keywords", "reason": "vector_index_unavailable", "matches": expected}
    assert len(expected) == 2


@requires_linux_owner
def test_the_op_never_asks_for_the_index_to_answer(fx, monkeypatch):
    """No `must_have_index`: with the index missing the facts still come (control for the cell above)."""
    monkeypatch.setattr(fx.eo, "_load_tool_read_vec", lambda *a: False)
    with fx.owner() as o:
        body = result(ask(fx, o, params(fx, author_id=fx.person)))
    assert body["author"]["current"] is True and body["evidence"]["id"] == fx.ev


# ===================================================================================================== R1: the search fails, the facts stay


def search_failures(fx, monkeypatch):
    """name -> (a function that puts the failure in, the similar block's ran and reason)."""
    core = fx.core

    def keyword_raises():
        through_proxy(fx, monkeypatch, "FROM nodes_fts fts", lambda c: (_ for _ in ()).throw(
            sqlite3.OperationalError(f"boom {CLAIM}")))

    def semantic_raises():
        monkeypatch.setattr(core, "_semantic_search", lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError(f"boom {CLAIM}")))

    def both_raise():
        keyword_raises()
        semantic_raises()

    def probe_raises():
        monkeypatch.setattr(core, "_similarity_probe_vector", lambda claim: (_ for _ in ()).throw(
            RuntimeError(f"boom {claim}")))

    def no_index():
        monkeypatch.setattr(fx.eo, "_load_tool_read_vec", lambda *a: False)

    def helper_raises():
        monkeypatch.setattr(core, "_similar_existing_matches", lambda *a, **k: (_ for _ in ()).throw(
            ValueError(f"boom {CLAIM}")))

    return {
        "keyword_half": (keyword_raises, ("semantic", "keyword_search_failed")),
        "semantic_half": (semantic_raises, ("keywords", "search_failed")),
        "both_halves": (both_raise, ("none", "search_failed")),
        "probe": (probe_raises, ("none", "search_failed")),
        "no_index": (no_index, ("keywords", "vector_index_unavailable")),
        "helper": (helper_raises, ("none", "search_failed")),
    }


@requires_linux_owner
@pytest.mark.parametrize("failure", ["keyword_half", "semantic_half", "both_halves", "probe", "no_index", "helper"])
@pytest.mark.parametrize("author", [None, "current", "bad"])
def test_r1_each_fact_is_read_with_the_search_failing_in_each_way(fx, monkeypatch, failure, author):
    """The facts equal the untouched read's, every time, and the search says what ran. Wrong builds: a search
    failure refuses the read; the facts read after the search (a failed search loses them)."""
    author_id = {None: None, "current": fx.person, "bad": "Quilon Marsh"}[author]
    with fx.owner() as o:
        untouched = result(ask(fx, o, params(fx, author_id=author_id)))
    put_in, (ran, reason) = search_failures(fx, monkeypatch)[failure]
    put_in()
    with fx.owner() as o:
        reply = ask(fx, o, params(fx, author_id=author_id))
    body = result(reply)
    assert facts(body) == facts(untouched)
    assert body["evidence"] is not None
    assert (similar(body)["ran"], similar(body)["reason"]) == (ran, reason), similar(body)
    assert reason in fx.core.SIMILAR_NOT_RUN_REASONS
    if ran == "none":
        assert similar(body)["matches"] == []
    else:
        assert similar(body)["matches"], "a half that ran keeps its matches"


@requires_linux_owner
def test_r1_a_failing_search_is_not_a_failure_of_the_read_in_the_log(fx, monkeypatch, caplog):
    """A caught search failure is a fact of the reply, not an owner error line."""
    caplog.set_level(logging.DEBUG)
    search_failures(fx, monkeypatch)["probe"][0]()
    with fx.owner() as o:
        result(ask(fx, o, params(fx)))
    assert "tool_read_body_failed" not in log_text(caplog) and "the body raised" not in log_text(caplog)


@requires_linux_owner
@pytest.mark.parametrize("column", ["claim", "recall_summary", "recall_keywords"])
def test_r1_a_matched_note_that_json_cannot_carry_costs_the_list_not_the_facts(fx, column):
    """A damaged row (bytes where text belongs) comes back from the search without an error and cannot be written as
    JSON. Wrong build: the list is first written with the whole reply, so one such note refuses every read it matches."""
    with fx.owner() as o:
        untouched = result(ask(fx, o, params(fx)))
    assert similar(untouched)["ran"] == "full"
    stored = fx.sql(f"SELECT {column} FROM nodes WHERE id = ?", (fx.both,))[0][0]
    try:
        fx.sql(f"UPDATE nodes SET {column} = ? WHERE id = ?", (b"\xff\xfe", fx.both))
        with pytest.raises(TypeError):  # control: the search does return the damaged row
            json.dumps(fx.direct_matches(CLAIM))
        with fx.owner() as o:
            reply = ask(fx, o, params(fx))
    finally:
        fx.sql(f"UPDATE nodes SET {column} = ? WHERE id = ?", (stored, fx.both))
    body = result(reply)
    assert facts(body) == facts(untouched)
    assert similar(body) == {"ran": "none", "reason": "search_failed", "matches": []}
    with fx.owner() as o:
        assert result(ask(fx, o, params(fx))) == untouched, "the store is as it was for the next cell"


# ===================================================================================================== the three exceptions that stay defects


@requires_linux_owner
@pytest.mark.parametrize("name", ["VectorNotLent", "LentVectorError"])
def test_the_lent_vector_errors_are_a_defect_not_an_empty_search(fx, monkeypatch, name):
    """Present meaning kept: a missing lent vector is a refusal of the read, never `ran: none`. Wrong build: every
    exception of the search becomes `search_failed`."""
    exc = fx.core.VectorNotLent(CLAIM) if name == "VectorNotLent" else fx.core.LentVectorError("x")

    def probe(claim):
        raise exc

    monkeypatch.setattr(fx.core, "_similarity_probe_vector", probe)
    with fx.owner() as o:
        reply = ask(fx, o, params(fx))
    assert refused(reply, "tool_read_body_failed"), reply


@requires_linux_owner
@pytest.mark.parametrize("where", ["search", "facts"])
def test_13_a_write_from_the_body_is_refused_by_name(fx, monkeypatch, where):
    """A write from the search (which the helper swallows) or from the facts: refused, nothing written. Wrong
    builds: a write connection; the search part catches the refusal."""
    before = fx.digest()
    if where == "search":
        real = fx.core._similar_existing_matches

        def writing(conn, *a, **k):
            try:
                conn.execute("INSERT INTO nodes (id, type) VALUES ('zz_1', 'observation_factual')")
            finally:
                return real(conn, *a, **k)

        monkeypatch.setattr(fx.core, "_similar_existing_matches", writing)
    else:
        monkeypatch.setattr(sys.modules["engram_observation"], "_find_person_repair_hint",
                            lambda conn, offending: conn.execute("DELETE FROM nodes"))
    with fx.owner() as o:
        reply = ask(fx, o, params(fx, author_id="zzzzqqqq"))
    assert refused(reply, "tool_read_write_refused"), reply
    assert fx.digest() == before


@requires_linux_owner
def test_13_a_write_from_the_search_that_raises_to_the_body_is_refused_too(fx, monkeypatch):
    def writing(conn, *a, **k):
        conn.execute("UPDATE nodes SET claim = 'x'")

    monkeypatch.setattr(fx.core, "_similar_existing_matches", writing)
    with fx.owner() as o:
        reply = ask(fx, o, params(fx))
    assert refused(reply, "tool_read_write_refused"), reply


@requires_linux_owner
def test_13_a_lent_connection_error_nobody_recorded_still_refuses_the_read(fx, monkeypatch):
    """The third exception the search lets go: raised bare (no recorded write), it is still a refusal of the read, not
    a `search_failed`. Wrong build: it is caught with the others (the recorded kind is then found by the lender's
    count, so only this form tells the two builds apart)."""
    def failing(*a, **k):
        raise fx.core.LentConnectionError("a defect of the lender")

    monkeypatch.setattr(fx.core, "_similar_existing_matches", failing)
    with fx.owner() as o:
        reply = ask(fx, o, params(fx))
    assert refused(reply, "tool_read_write_refused"), reply


# ===================================================================================================== deadlines (4, R2, R3, R4)


def armed_calls(fx, monkeypatch):
    """Every `_arm_read_deadline` call: (deadline, the stopped list)."""
    calls, real = [], fx.eo._arm_read_deadline

    def spy(conn, deadline, *, n=fx.eo.PROGRESS_HANDLER_INSTRUCTION_COUNT, stopped=None):
        calls.append((deadline, stopped))
        return real(conn, deadline, n=n, stopped=stopped)

    monkeypatch.setattr(fx.eo, "_arm_read_deadline", spy)
    return calls


def test_the_search_deadline_constants_are_the_chosen_ones(fx):
    assert fx.eo.SIMILAR_SEARCH_DEADLINE_S == 1.0 and fx.eo.SIMILAR_SEARCH_MARGIN_S == 0.25


@requires_linux_owner
def test_4_the_search_is_given_its_own_deadline_and_the_outer_one_comes_back(fx, monkeypatch):
    """Far request deadline: the search's is now + 1 s, on its own list. Then the outer deadline AND the outer list
    are back. Wrong builds: one deadline for all; the outer list not restored; the outer deadline not restored."""
    calls = armed_calls(fx, monkeypatch)
    with fx.owner() as o:
        t0 = time.monotonic()
        result(ask(fx, o, params(fx), seconds=60.0))
        t1 = time.monotonic()
    outer, own, back = calls
    assert t0 + 1.0 <= own[0] <= t1 + 1.0 + 0.5, (own[0] - t0)
    assert own[0] < outer[0] - 50
    assert own[1] is not outer[1] and own[1] == []
    assert back[0] == outer[0] and back[1] is outer[1] and back[1] == []


@requires_linux_owner
def test_4_near_the_request_deadline_the_search_stops_a_margin_before_it(fx, monkeypatch):
    """Request deadline 2 s away, the search's own limit 5 s: the search's is the request's minus 0.25 s. Wrong build:
    no min."""
    monkeypatch.setattr(fx.eo, "SIMILAR_SEARCH_DEADLINE_S", 5.0)
    calls = armed_calls(fx, monkeypatch)
    with fx.owner() as o:
        reply = ask(fx, o, params(fx), seconds=2.0)
    result(reply)
    outer, own, _back = calls
    assert own[0] == pytest.approx(outer[0] - 0.25, abs=1e-6), (own[0], outer[0])


@requires_linux_owner
def test_4_when_the_search_moment_is_already_past_nothing_is_searched(fx, monkeypatch):
    """The search's deadline is not in the future: no probe, no helper, `ran: none`, `reason: deadline`, the facts
    sent. Wrong build: search anyway, or refuse the read."""
    monkeypatch.setattr(fx.eo, "SIMILAR_SEARCH_MARGIN_S", 1000.0)
    spy = []
    for name in ("_similarity_probe_vector", "_similar_existing_matches"):
        monkeypatch.setattr(fx.core, name, lambda *a, **k: spy.append(1))
    with fx.owner() as o:
        body = result(ask(fx, o, params(fx, author_id=fx.person)))
    assert spy == []
    assert similar(body) == {"ran": "none", "reason": "deadline", "matches": []}
    assert body["author"]["current"] is True and body["evidence"]["id"] == fx.ev


STOPS = ["keyword_half", "semantic_half", "word_splitting", "probe"]


def put_in_stop(fx, monkeypatch, skew, where):
    """Puts one stopped statement in the search, in the place named."""
    slow = skew.slow
    if where == "keyword_half":
        through_proxy(fx, monkeypatch, "FROM nodes_fts fts", slow)
    elif where == "semantic_half":
        through_proxy(fx, monkeypatch, "vec_nodes", slow)
    elif where == "word_splitting":
        idf = sys.modules["engram_idf"]
        monkeypatch.setattr(idf, "extract_keywords", lambda conn, *a, **k: slow(conn))
    else:
        real = fx.core._similarity_probe_vector

        def probe(claim):
            try:
                slow(fx.core._get_db())
            except sqlite3.OperationalError:
                pass  # the stop is swallowed by what runs it: the probe still returns its vector
            return real(claim)

        monkeypatch.setattr(fx.core, "_similarity_probe_vector", probe)


@requires_linux_owner
@pytest.mark.parametrize("where", STOPS)
def test_4_and_r4_a_stop_in_the_search_says_deadline_and_the_facts_arrive(fx, monkeypatch, where):
    """The search stopped in one place (the keyword half only, the semantic half only, the word splitting that
    swallows the stop, the probe): `reason: deadline`, never `full`, the facts as in the untouched read, the read
    not refused. The semantic half stopped is reported by the helper as `vector_index_unavailable`: the
    reason comes from the search's own list. Wrong builds: the reason from the helper; one deadline for all; a
    helper answer of `full` trusted."""
    with fx.owner() as o:
        untouched = result(ask(fx, o, params(fx, author_id=fx.person)))
    skew = Skew(fx.eo, monkeypatch)
    put_in_stop(fx, monkeypatch, skew, where)
    with fx.owner() as o:
        reply = ask(fx, o, params(fx, author_id=fx.person))
    body = result(reply)
    assert facts(body) == facts(untouched)
    block = similar(body)
    assert block["reason"] == "deadline", block
    keywords = json.loads(json.dumps(fx.direct_matches(CLAIM, vector=None)))
    if where == "keyword_half":  # the semantic half alone: the row that is both is listed as a semantic match
        assert block["ran"] == "semantic"
        assert {m["id"] for m in block["matches"]} == {fx.both, fx.sem}
        assert {m["match_type"] for m in block["matches"]} == {"semantic"}
    elif where == "semantic_half":  # the keyword half alone, kept
        assert (block["ran"], block["matches"]) == ("keywords", keywords)
    else:
        # the stop was swallowed on the way (the word splitting; the probe), the helper says `full`, and the answer
        # is dropped: a list that cannot be told from a complete one is worse than none
        assert (block["ran"], block["matches"]) == ("none", [])


@requires_linux_owner
@pytest.mark.parametrize("claim, left", [(CLAIM, ["both", "filler"]), ("filler000 filler001 absentword", [])])
@pytest.mark.parametrize("where", ["keyword_half", "word_splitting"])
def test_4_a_stop_with_the_embedder_down_still_says_deadline(fx, monkeypatch, where, claim, left):
    """Two causes at once: no vector was lent, and the search was stopped. `no_query_vector` alone would tell the
    writer that the keyword half is complete. Wrong build: the stop replaces only a reason that is not
    `no_query_vector`."""
    # A word is a search word of its own from an IDF of 4 on, which needs about 55 notes; on this small store the
    # untouched search would be the every-word query already, and the stop would change nothing.
    idf = sys.modules["engram_idf"]
    real = idf.extract_keywords
    monkeypatch.setattr(idf, "extract_keywords", lambda conn, text, **k: real(conn, text, **{**k, "min_idf": 0.0}))
    p = params(fx, claim=claim, author_id=fx.person, vectors=fx.vectors(available=False))
    with fx.owner() as o:
        untouched = result(ask(fx, o, p))
    assert similar(untouched)["reason"] == "no_query_vector", "control: without the stop"
    assert fx.filler in {m["id"] for m in similar(untouched)["matches"]}, "control: the untouched read finds the row"
    skew = Skew(fx.eo, monkeypatch)
    put_in_stop(fx, monkeypatch, skew, where)
    with fx.owner() as o:
        body = result(ask(fx, o, p))
    assert facts(body) == facts(untouched)
    assert similar(body)["reason"] == "deadline" and similar(body)["ran"] != "full", similar(body)
    # a stop in the word splitting leaves the query that needs EVERY word of the claim: the rows that hold them all are
    # still listed, and a row that holds only two of the three words, found by the untouched read, is not
    expected = {getattr(fx, name) for name in left} if where == "word_splitting" else set()
    assert {m["id"] for m in similar(body)["matches"]} == expected


@requires_linux_owner
def test_r3_a_stop_during_the_facts_is_the_deadline_refusal(fx, monkeypatch):
    """A statement of the FACTS stopped by the request deadline, also when the body swallows the interrupt:
    `deadline_exceeded` for the whole read, today's answer. Wrong build: the facts under the search's own list."""
    skew = Skew(fx.eo, monkeypatch)
    observation = sys.modules["engram_observation"]

    def hint(conn, offending):
        try:
            skew.slow(conn)
        except sqlite3.OperationalError:
            return None  # swallowed
        return "never"

    monkeypatch.setattr(observation, "_find_person_repair_hint", hint)
    with fx.owner() as o:
        reply = ask(fx, o, params(fx, author_id="zzzzqqqq"))
    assert refused(reply, "deadline_exceeded"), reply


@requires_linux_owner
def test_r3_a_stop_during_the_search_is_not_the_deadline_refusal(fx, monkeypatch):
    skew = Skew(fx.eo, monkeypatch)
    through_proxy(fx, monkeypatch, "FROM nodes_fts fts", skew.slow)
    with fx.owner() as o:
        reply = ask(fx, o, params(fx))
    assert reply["status"] == "ok" and similar(result(reply))["reason"] == "deadline"


@requires_linux_owner
@pytest.mark.parametrize("search_end", ["returns", "raises", "raises_not_a_stop"])
def test_r2_the_outer_deadline_is_back_after_the_search(fx, monkeypatch, search_end):
    """A slow statement placed AFTER the search is still stopped by the request deadline (so the read is refused),
    also after a search that raised. Wrong builds: the handler not put back; put back without the outer list; put
    back only when the search returned."""
    skew = Skew(fx.eo, monkeypatch)
    if search_end == "raises":
        monkeypatch.setattr(fx.core, "_similarity_probe_vector", lambda claim: (_ for _ in ()).throw(
            RuntimeError("boom")))
    elif search_end == "raises_not_a_stop":
        monkeypatch.setattr(fx.core, "_similar_existing_matches", lambda *a, **k: (_ for _ in ()).throw(
            ValueError("boom")))
    tool_reads = sys.modules["engram_tool_reads"]
    real_json = tool_reads.json

    class Shim:
        def dumps(self_, obj, *a, **k):
            if isinstance(obj, dict) and "similar" in obj:
                try:
                    skew.slow(fx.core._get_db())  # after the search: the OUTER deadline must stop this
                except sqlite3.OperationalError:
                    pass  # swallowed: only the outer list tells the owner
            return real_json.dumps(obj, *a, **k)

        def __getattr__(self_, name):
            return getattr(real_json, name)

    monkeypatch.setattr(tool_reads, "json", Shim())
    with fx.owner() as o:
        reply = ask(fx, o, params(fx))
    assert refused(reply, "deadline_exceeded"), reply


@requires_linux_owner
@pytest.mark.parametrize("error", ["VectorNotLent", "LentVectorError"])
def test_r2_the_outer_deadline_is_put_back_when_an_exception_leaves_the_search(fx, monkeypatch, error):
    """The two exceptions the search lets go (defects) leave through the search's deadline: the outer handler and list
    are put back on the way out all the same. Wrong build: put back only when the search ended well."""
    calls = armed_calls(fx, monkeypatch)
    exc = fx.core.VectorNotLent(CLAIM) if error == "VectorNotLent" else fx.core.LentVectorError("x")
    monkeypatch.setattr(fx.core, "_similarity_probe_vector", lambda claim: (_ for _ in ()).throw(exc))
    with fx.owner() as o:
        reply = ask(fx, o, params(fx))
    assert refused(reply, "tool_read_body_failed"), reply
    outer, own, back = calls
    assert own[1] is not outer[1] and back[0] == outer[0] and back[1] is outer[1]


@requires_linux_owner
def test_r2_the_next_request_on_the_lane_has_no_stale_handler(fx, monkeypatch):
    """After a search that was stopped, a statement the lane runs without a deadline runs to its end, and the next
    request answers in full."""
    skew = Skew(fx.eo, monkeypatch)
    through_proxy(fx, monkeypatch, "FROM nodes_fts fts", skew.slow)
    with fx.owner() as o:
        assert similar(result(ask(fx, o, params(fx))))["reason"] == "deadline"
        with skew.ahead():
            assert o._heavy.conn.execute(_SLOW_SQL).fetchone()[0] == 200000
        monkeypatch.undo()
        again = result(ask(fx, o, params(fx)))
    assert similar(again)["ran"] == "full" and similar(again)["reason"] is None


# ===================================================================================================== too large (16, R9)


def sized(fx, monkeypatch, limit):
    monkeypatch.setattr(fx.eo, "MAX_READ_RESPONSE_BYTES", limit)


@requires_linux_owner
@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_16_and_r9_one_byte_under_at_and_over_the_limit(fx, monkeypatch, delta):
    """The reply's own byte count, as the shared check counts it. At the limit and over it: whole. One byte under:
    `matches: []`, `ran: none`, `reason: too_large`, the facts kept. Wrong builds: refuse the read; compare with
    `>=`; drop the facts."""
    with fx.owner() as o:
        whole = ask(fx, o, params(fx, author_id=fx.person))["result"]
    size = len(whole.encode("utf-8", "surrogatepass"))
    sized(fx, monkeypatch, size + delta)
    with fx.owner() as o:
        reply = ask(fx, o, params(fx, author_id=fx.person))
    body = result(reply)
    kept = json.loads(whole)
    if delta >= 0:
        assert reply["result"] == whole
    else:
        assert facts(body) == facts(kept) and facts(body)["evidence"] is not None
        assert similar(body) == {"ran": "none", "reason": "too_large", "matches": []}
        assert len(reply["result"].encode("utf-8")) <= size + delta


@requires_linux_owner
def test_16_when_even_the_facts_do_not_fit_the_shared_refusal_answers(fx, monkeypatch):
    sized(fx, monkeypatch, 40)
    with fx.owner() as o:
        reply = ask(fx, o, params(fx))
    assert refused(reply, "result_too_large"), reply


@requires_linux_owner
def test_16_a_large_claim_in_the_matches_is_dropped_not_the_facts(fx, monkeypatch):
    """The real case: a match with a very long claim, a limit between the facts and the whole."""
    fx.sql("UPDATE nodes SET claim = claim || ? WHERE id = ?", (" " + "long " * 2000, fx.filler))
    try:
        with fx.owner() as o:
            whole = ask(fx, o, params(fx))["result"]
            sized(fx, monkeypatch, len(whole.encode()) - 1)
            body = result(ask(fx, o, params(fx)))
    finally:
        fx.sql("UPDATE nodes SET claim = ? WHERE id = ?", (f"{CLAIM} {FILLERS}", fx.filler))
    assert similar(body) == {"ran": "none", "reason": "too_large", "matches": []} and body["evidence"]["id"] == fx.ev


def test_the_two_reasons_of_this_op_are_named_and_do_not_overlap_the_helpers(fx):
    own = fx.core.SIMILAR_READ_ONLY_REASONS
    assert own == frozenset({"deadline", "too_large"})
    assert not own & fx.core.SIMILAR_NOT_RUN_REASONS


@requires_linux_owner
def test_every_reason_the_op_gives_is_in_the_two_named_sets(fx, monkeypatch):
    seen = set()
    allowed = fx.core.SIMILAR_READ_ONLY_REASONS | fx.core.SIMILAR_NOT_RUN_REASONS
    for failure in search_failures(fx, monkeypatch):
        with monkeypatch.context() as m:
            search_failures(fx, m)[failure][0]()
            with fx.owner() as o:
                seen.add(similar(result(ask(fx, o, params(fx))))["reason"])
    assert seen and seen <= allowed, seen


# ===================================================================================================== params (15, R10)


def bad(fx, **change):
    p = params(fx)
    p.update(change)
    return p


PARAM_FAULTS = []
for _key, _values in {
    "claim": [None, 5, 1.5, True, [], {}, "", ["a"]],
    "author_id": [5, True, [], {}, "", ["a"]],
    "evidence": [None, "x", 5, True, [], {}, {"id": ""}, {"url": ""}, {"id": 5}, {"id": True}, {"id": None},
                 {"url": []}, {"id": "a", "url": "b"}, {"id": "a", "extra": 1}, {"id": "a", "url": ""},
                 {"other": "a"}, {"ID": "a"}],
}.items():
    PARAM_FAULTS += [(_key, v) for v in _values]


@requires_linux_owner
@pytest.mark.parametrize("key,value", PARAM_FAULTS, ids=[f"{k}-{n}" for n, (k, _v) in enumerate(PARAM_FAULTS)])
def test_r10_a_wrong_value_is_refused_by_name_before_any_lock(fx, key, value):
    """Each type wrong for each key (bool, int, list, empty string among them): `invalid_params` naming the KEY,
    before a lock is taken, and no value in the reply. Wrong builds: bool taken for a string; an empty string
    accepted; extra keys of `evidence` accepted."""
    with fx.owner() as up, recording_locks(up):
        reply = ask(fx, up, bad(fx, **{key: value}))
    assert refused(reply, "invalid_params"), reply
    assert key in reply["detail"], reply
    text = json.dumps(reply)
    assert CLAIM not in text and fx.ev not in text


@requires_linux_owner
def test_r10_a_param_block_with_two_faults_names_both_and_no_value(fx, caplog):
    caplog.set_level(logging.DEBUG)
    p = params(fx)
    p["claim"], p["author_id"] = 5, ["x", MARK_AUTHOR]
    p["evidence"] = {"id": MARK_URL, "url": MARK_URL}
    with fx.owner() as up, recording_locks(up):
        reply = ask(fx, up, p)
    assert refused(reply, "invalid_params")
    for key in ("claim", "author_id", "evidence"):
        assert key in reply["detail"], reply
    for mark in (MARK_AUTHOR, MARK_URL):
        assert mark not in json.dumps(reply) and mark not in log_text(caplog)


@requires_linux_owner
@pytest.mark.parametrize("change", [
    {"extra": 1}, {"payload_json": "{}"}, {"request_id": "abc"}, {"author": "x"}, {"claims": "x"},
], ids=["unknown_key", "payload_json", "request_id", "start_of_a_known_key", "longer_than_a_known_key"])
def test_15_an_unknown_key_is_refused_by_name(fx, change):
    with fx.owner() as o:
        reply = ask(fx, o, {**params(fx), **change})
    assert refused(reply, "invalid_params") and next(iter(change)) in reply["detail"], reply


@requires_linux_owner
@pytest.mark.parametrize("missing", ["claim", "author_id", "evidence", "vectors"])
def test_15_a_missing_key_is_refused_by_name(fx, missing):
    p = params(fx)
    del p[missing]
    with fx.owner() as o:
        reply = ask(fx, o, p)
    assert refused(reply, "invalid_params") and missing in reply["detail"], reply


@requires_linux_owner
@pytest.mark.parametrize("params_value", [None, [], "x", 5])
def test_15_params_that_are_not_an_object_are_refused(fx, params_value):
    with fx.owner() as o:
        reply = o._dispatch({"contract_version": fx.ec.CONTRACT_VERSION, "method": OP, "params": params_value,
                             "request_id": "r"}, time.monotonic() + 20)
    assert refused(reply, "invalid_params"), reply


def vector_cases(fx):
    good = fx.vectors(CLAIM)
    other = fx.vectors("some other text")
    return {
        "other_text": other,
        "extra_text": fx.vectors(CLAIM, "another text"),
        "two_same_texts": {**good, "texts": [CLAIM, CLAIM], "data": good["data"] * 2},
        "text_with_unavailable": {**good, "available": False},
        "no_text_with_available": {**good, "texts": [], "data": []},
        "text_in_other_case": fx.vectors(CLAIM.upper()),
        "text_with_space": fx.vectors(CLAIM + " "),
        "none": None, "list": [], "string": "x", "empty_object": {},
        "extra_key": {**good, "extra": 1},
        "missing_key": {k: v for k, v in good.items() if k != "data"},
        "bad_base64": {**good, "data": ["!!!"]},
        "short_vector": {**good, "data": [good["data"][0][:20]]},
        "available_not_bool": {**good, "available": 1},
        "texts_not_list": {**good, "texts": CLAIM},
    }


@requires_linux_owner
@pytest.mark.parametrize("case", [
    "other_text", "extra_text", "two_same_texts", "text_with_unavailable", "no_text_with_available",
    "text_in_other_case", "text_with_space", "none", "list", "string", "empty_object", "extra_key", "missing_key",
    "bad_base64", "short_vector", "available_not_bool", "texts_not_list"])
def test_15_a_vector_block_that_is_not_the_claims_is_refused_by_name_before_any_lock(fx, case):
    """The block's texts are exactly [claim] when `available`, and none when not. Wrong builds: any text accepted
    (a search of one text by keyword and another by vector); two texts accepted."""
    block = vector_cases(fx)[case]
    with fx.owner() as up, recording_locks(up):
        reply = ask(fx, up, params(fx, vectors=block))
    assert refused(reply, "invalid_vectors"), reply
    assert "some other text" not in json.dumps(reply) and CLAIM not in json.dumps(reply)


@requires_linux_owner
def test_14_a_vector_of_another_model_is_refused_by_name_and_nothing_is_written(fx):
    """The one refusal about content. Wrong build: the model test skipped."""
    before = fx.digest()
    block = fx.vectors(CLAIM, model="another-model")
    with fx.owner() as o:
        reply = ask(fx, o, params(fx, vectors=block))
    assert refused(reply, "model_mismatch"), reply
    assert "another-model" not in json.dumps(reply)
    assert fx.digest() == before


@requires_linux_owner
def test_14_a_wrong_model_with_no_vector_is_refused_too(fx):
    block = fx.vectors(available=False, model="another-model")
    with fx.owner() as o:
        assert refused(ask(fx, o, params(fx, vectors=block)), "model_mismatch")


# ===================================================================================================== logs (17)


def marked_params(fx):
    return params(fx, claim=f"{MARK_CLAIM} {CLAIM}", author_id=MARK_AUTHOR, evidence={"url": MARK_URL})


def assert_no_mark(caplog, *extra):
    text = log_text(caplog)
    for mark in (MARK_CLAIM, MARK_AUTHOR, MARK_URL, *extra):
        assert mark not in text, (mark, text[-600:])


@requires_linux_owner
def test_17_the_marker_words_are_in_no_log_line_of_a_plain_read(fx, caplog):
    caplog.set_level(logging.DEBUG)
    with fx.owner() as o:
        result(ask(fx, o, marked_params(fx)))
    assert_no_mark(caplog)


@requires_linux_owner
def test_17_the_near_person_of_the_hint_and_an_evidence_id_are_in_no_log_line(fx, caplog):
    """The two forms the marker cells do not hold: a hint that names a person of the store (their id and name), and an
    evidence given by id. Wrong builds: the hint logged where it is built; the evidence id logged where it is read."""
    caplog.set_level(logging.DEBUG)
    with fx.owner() as o:
        body = result(ask(fx, o, params(fx, author_id="Quilon Marsh", evidence={"id": "zebra5473evidence"})))
    assert fx.person in body["author"]["hint"] and "Quillon Marsh" in body["author"]["hint"]  # the control
    assert_no_mark(caplog, fx.person, "Quillon Marsh", "Quilon Marsh", "zebra5473evidence")


@requires_linux_owner
@pytest.mark.parametrize("form", ["author_current", "author_unknown_id", "author_namespaced", "evidence_id_found",
                                  "evidence_url_found", "vector_model"])
def test_17_no_form_of_an_input_is_in_a_log_line(fx, caplog, form):
    """The forms of each input that the cells above do not send: an author id of good shape (a person, nobody) or with
    a namespace, an evidence that IS in the store (by id, by url), and the model named with the vectors. Wrong builds:
    the author logged when it is found; the evidence row logged when it is found; the model logged on its refusal."""
    caplog.set_level(logging.DEBUG)
    sent, change = {
        "author_current": (fx.person, {"author_id": fx.person}),
        "author_unknown_id": ("pn_5473", {"author_id": "pn_5473"}),
        "author_namespaced": ("orcid:zebra5473", {"author_id": "orcid:zebra5473"}),
        "evidence_id_found": (fx.ev, {"evidence": {"id": fx.ev}}),
        "evidence_url_found": ("https://example.com/dup", {"evidence": {"url": "https://example.com/dup"}}),
        "vector_model": ("zebra5473model", {"vectors": fx.vectors(CLAIM, model="zebra5473model")}),
    }[form]
    with fx.owner() as o:
        reply = ask(fx, o, params(fx, **{"evidence": {"url": MARK_URL}, **change}))
    if form == "vector_model":
        assert refused(reply, "model_mismatch"), reply
    else:  # controls: the row is found exactly in the forms that say so
        body = result(reply)
        assert (body["evidence"] is not None) == form.startswith("evidence"), body
        assert (form == "author_current") == bool(body["author"] and body["author"]["current"]), body
        assert not form.startswith("author") or body["author"]["shape_ok"], body
    assert_no_mark(caplog, sent)


@requires_linux_owner
@pytest.mark.parametrize("scenario", ["deadline", "too_large", "semantic_raises_with_claim", "probe_raises_with_claim",
                                      "helper_raises_with_claim", "keyword_raises_with_claim",
                                      "serialize_raises_with_claim", "embedder_raises_with_claim", "refused_params"])
def test_17_the_marker_words_are_in_no_log_line_after_each_path(fx, monkeypatch, caplog, scenario):
    """Checked again after the deadline and the too-large paths, and with each search part forced to raise with the
    claim's own text. Wrong builds: log the params; let the search raise; the core's two catch-alls print `%s` of
    the exception."""
    caplog.set_level(logging.DEBUG)
    claim = f"{MARK_CLAIM} {CLAIM}"
    core = fx.core
    p = marked_params(fx)
    if scenario == "deadline":
        through_proxy(fx, monkeypatch, "FROM nodes_fts fts", Skew(fx.eo, monkeypatch).slow)
    elif scenario == "too_large":
        sized(fx, monkeypatch, 300)
    elif scenario == "semantic_raises_with_claim":
        monkeypatch.setattr(core, "_semantic_search", lambda *a, **k: (_ for _ in ()).throw(RuntimeError(claim)))
    elif scenario == "probe_raises_with_claim":
        monkeypatch.setattr(core, "_similarity_probe_vector", lambda c: (_ for _ in ()).throw(RuntimeError(c)))
    elif scenario == "helper_raises_with_claim":
        monkeypatch.setattr(core, "_similar_existing_matches", lambda *a, **k: (_ for _ in ()).throw(ValueError(claim)))
    elif scenario == "keyword_raises_with_claim":
        through_proxy(fx, monkeypatch, "FROM nodes_fts fts", lambda c: (_ for _ in ()).throw(
            sqlite3.OperationalError(claim)))
    elif scenario == "serialize_raises_with_claim":
        monkeypatch.setattr(core._sqlite_vec, "serialize_float32", lambda v: (_ for _ in ()).throw(RuntimeError(claim)))
    elif scenario == "embedder_raises_with_claim":
        monkeypatch.setattr(core._embedder, "is_available", lambda: (_ for _ in ()).throw(RuntimeError(claim)))
    else:
        p["claim"] = 5
        p["evidence"] = {"url": MARK_URL, "id": MARK_AUTHOR}
    with fx.owner() as o:
        reply = ask(fx, o, p)
    assert reply["status"] in ("ok", "rejected")
    assert_no_mark(caplog)


@requires_linux_owner
def test_17_a_facts_body_that_raises_with_a_parameter_in_its_message_logs_no_text(fx, monkeypatch, caplog):
    """The owner's own catch-all for a body that raised logs the exception's text today; for this op it must log the
    type only (the facts' look-ups build no message from a parameter, but a defect might). Wrong build: today's line."""
    caplog.set_level(logging.DEBUG)
    observation = sys.modules["engram_observation"]
    monkeypatch.setattr(observation, "_find_person_repair_hint", lambda conn, offending: (_ for _ in ()).throw(
        RuntimeError(f"cannot hint for {offending}")))
    with fx.owner() as o:
        reply = ask(fx, o, marked_params(fx))
    assert refused(reply, "tool_read_body_failed"), reply
    assert "RuntimeError" in json.dumps(reply)
    assert_no_mark(caplog)
    assert "RuntimeError" in log_text(caplog), "the type is logged"


@requires_linux_owner
@pytest.mark.parametrize("fact", ["evidence_by_id", "evidence_by_url", "author"])
def test_r3_a_fact_that_cannot_be_read_refuses_the_read_and_is_never_null(fx, monkeypatch, fact):
    """A database error while a fact is read is a refusal of the read, not a stop and not an empty answer: null means
    "no such row", and a writer that is told so writes a second evidence row, or refuses a person who exists. Wrong
    build: a look-up that catches the error and answers null (or false)."""
    import engram_tool_reads as tool_reads
    block, needle = (("_author_block", "type = 'person'") if fact == "author" else ("_evidence_block", "type = 'evidence'"))
    evidence = {"url": "https://example.com/dup"} if fact == "evidence_by_url" else {"id": fx.ev}
    p = params(fx, author_id=fx.person, evidence=evidence)
    with fx.owner() as o:
        untouched = result(ask(fx, o, p))
    assert untouched["evidence"] is not None and untouched["author"]["current"] is True, "control: both rows are there"
    real, seen = getattr(tool_reads, block), []

    def broken(_conn):
        seen.append(fact)
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(tool_reads, block, lambda conn, arg: real(Proxy(conn, needle, broken), arg))
    with fx.owner() as o:
        reply = ask(fx, o, p)
    assert seen == [fact], "the error was put into this look-up"
    assert refused(reply, "tool_read_body_failed"), reply
    assert "result" not in reply


@requires_linux_owner
def test_17_the_owner_over_its_socket_logs_none_of_the_marker_words(fx, caplog):
    caplog.set_level(logging.DEBUG)
    with fx.owner() as o:
        got = fx.ec.read(OP, marked_params(fx), timeout=20.0, socket_path=o.socket_path)
        assert isinstance(got, fx.ec.Ok), got
        bad_one = fx.ec.read(OP, {**marked_params(fx), MARK_AUTHOR: 1}, timeout=20.0, socket_path=o.socket_path)
        assert isinstance(bad_one, fx.ec.Rejected) and bad_one.reason == "invalid_params", bad_one
    assert_no_mark(caplog)


def test_17_semantic_search_logs_the_type_of_its_failure_only(fx, monkeypatch, caplog):
    """`_semantic_search`'s catch-all. Wrong build: `%s` of the exception."""
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(fx.core._sqlite_vec, "serialize_float32", lambda v: (_ for _ in ()).throw(
        RuntimeError(f"cannot search {MARK_CLAIM}")))
    conn = fx.core._get_db()
    try:
        assert fx.core._semantic_search(conn, MARK_CLAIM, query_vector=standin(CLAIM)) == []
    finally:
        conn.close()
    text = log_text(caplog)
    assert "_semantic_search failed (RuntimeError)" in text and MARK_CLAIM not in text, text


def test_17_the_probe_vector_logs_the_type_of_its_failure_only(fx, monkeypatch, caplog):
    """`_similarity_probe_vector`'s catch-all. Wrong build: `%s` of the exception."""
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(fx.core._embedder, "is_available", lambda: (_ for _ in ()).throw(
        RuntimeError(f"cannot embed {MARK_CLAIM}")))
    assert fx.core._similarity_probe_vector(MARK_CLAIM) is None
    text = log_text(caplog)
    assert "_similarity_probe_vector failed (RuntimeError)" in text and MARK_CLAIM not in text, text


# ===================================================================================================== registration, lanes, the rest


def test_the_op_is_declared_a_read_and_in_no_write_or_ledger_set(fx):
    eo = fx.eo
    lg = sys.modules.get("engramd_ledger") or __import__("engramd_ledger")
    assert OP in eo.INTERNAL_READ_METHODS
    assert OP not in eo.TOOL_READ_METHODS and OP not in eo.EMBEDDING_READ_METHODS
    assert OP not in fx.tool_reads().TOOL_READS
    assert OP not in eo.WRITE_METHODS and OP not in eo.WIRE_REQUEST_ID_METHODS and OP not in lg.MINIMAL_FORMS
    assert all(row.tool != OP for row in eo.MEASURED_LIGHT)
    with fx.owner() as o:
        assert OP in o._methods and o._method_kinds[OP] == "read"


@requires_linux_owner
def test_the_op_runs_on_the_heavy_lane_and_only_there(fx, monkeypatch):
    seen = []
    real = fx.core._similarity_probe_vector
    monkeypatch.setattr(fx.core, "_similarity_probe_vector", lambda c: seen.append(lane_of(fx, o)) or real(c))
    with fx.owner() as o:
        result(ask(fx, o, params(fx)))
        assert o._light.conn is None, "the light lane was opened"
    assert seen == ["heavy"]


@requires_linux_owner
def test_r11_another_clients_light_lane_read_is_answered_while_this_read_holds_the_heavy_lane(fx, monkeypatch):
    """Wrong build: the op on the light lane."""
    entered, release = threading.Event(), threading.Event()
    real = fx.core._similarity_probe_vector
    lanes = []

    def blocking(claim):
        lanes.append(lane_of(fx, o))
        entered.set()
        assert release.wait(30)
        return real(claim)

    monkeypatch.setattr(fx.core, "_similarity_probe_vector", blocking)
    with fx.owner() as o:
        with running(lambda: ask(fx, o, params(fx))) as slow:
            assert entered.wait(30)
            try:
                reply = fx.ask(o, SURFACE, json.dumps({
                    "query": QUERY_TEXT, "top_k": 10, "semantic": True, "include_query_embedding": True}),
                    fx.vectors(QUERY_TEXT))
                assert slow == [], "the op ended before the recall was asked"
                assert reply["status"] == "ok" and json.loads(reply["result"])["match_count"] >= 1, reply
                assert o._heavy.lock.locked()
            finally:
                release.set()
    assert lanes == ["heavy"] and result(slow[0])["evidence"]["id"] == fx.ev


@requires_linux_owner
def test_a_stopping_owner_refuses_the_op_by_name(fx):
    with fx.owner() as o:
        o._heavy.closed = True
        reply = ask(fx, o, params(fx))
        o._heavy.closed = False
    assert refused(reply, "owner_stopping"), reply


@requires_linux_owner
def test_the_remedies_of_the_op_name_no_flag_that_does_not_govern_it(fx):
    """No flag governs this op yet: its refusals do not tell the caller to set one. The tools keep theirs."""
    with fx.owner() as o:
        texts = [json.dumps(o._vector_index_unavailable(OP)), json.dumps(o._tool_read_body_failed(OP, RuntimeError("x")))]
        controls = [json.dumps(o._vector_index_unavailable("engram_surface")),
                    json.dumps(o._tool_read_body_failed("engram_stats", RuntimeError("x")))]
    for text in texts:
        assert "via_owner" not in text, text
    assert all("via_owner" in text for text in controls), controls


@requires_linux_owner
def test_the_read_writes_nothing_and_asks_for_no_request_id(fx):
    before = fx.digest()
    with fx.owner() as o:
        reply = ask(fx, o, params(fx, author_id=fx.person))
    assert "request_id" not in reply and "commit" not in reply
    assert fx.digest() == before


@requires_linux_owner
def test_the_whole_over_the_real_socket(fx):
    """One run on the real whole: the client, the socket, the owner."""
    expected = json.loads(json.dumps(fx.direct_matches(CLAIM)))
    with fx.owner() as o:
        got = fx.ec.read(OP, params(fx, author_id=fx.person, evidence={"url": "https://example.com/dup"}),
                         timeout=30.0, socket_path=o.socket_path)
    assert isinstance(got, fx.ec.Ok), got
    body = json.loads(got.result)
    assert body == {
        "author": {"shape_ok": True, "current": True, "hint": None},
        "evidence": row_of(fx, "ev-dup-new"),
        "similar": {"ran": "full", "reason": None, "matches": expected},
    }


@requires_linux_owner
def test_the_whole_in_a_real_owner_process_without_a_model(fx):
    """A real owner process holds no model: it answers on the lent block alone, and with `available: false` it
    searches by keywords."""
    keywords = json.loads(json.dumps(fx.direct_matches(CLAIM, vector=None)))
    with real_owner_process(fx):
        got = fx.ec.read(OP, params(fx, author_id=fx.person, vectors=fx.vectors(available=False)), timeout=60.0,
                         socket_path=fx.ec.socket_path_for_home(fx.home))
    assert isinstance(got, fx.ec.Ok), got
    body = json.loads(got.result)
    assert body["similar"] == {"ran": "keywords", "reason": "no_query_vector", "matches": keywords}
    assert body["author"]["current"] is True and body["evidence"]["id"] == fx.ev


@requires_linux_owner
def test_the_displacement_self_check_guards_the_op(monkeypatch):
    """Last in the file, on a store of its own: an owner that saw its substrate displaced never releases the store's
    maintenance lock, so no other owner could start on that store afterwards."""
    env = ReadEnv()
    try:
        walguard = env.eo.engram_walguard
        spy = []
        monkeypatch.setattr(env.core, "_similarity_probe_vector", lambda c: spy.append(1))

        def displaced(path):
            raise walguard.SubstrateDisplaced({"reason": "test"}, "n/a")

        monkeypatch.setattr(walguard, "assert_not_displaced", displaced)
        with env.owner() as o:
            reply = ask(env, o, params(env))
        assert refused(reply, "substrate_displaced") and spy == [], reply
    finally:
        env.close()
