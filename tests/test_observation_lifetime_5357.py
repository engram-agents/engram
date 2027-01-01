"""The optional `lifetime` field on new observations (part of #5357).

A writer may say how long a new observation is worth showing: LASTING, STATE or
LOG. The value is recorded and asked for; nothing reads it to change recall,
confidence or forgetting.

Contract (written before the implementation):
   1 LASTING / STATE / LOG stored as given; lower or mixed case accepted and
     stored in capitals; surrounding spaces removed.
   2 any other non-missing value is refused with an error naming the three, and
     nothing is written; in a batch only that item is refused.
   3 missing = key absent, null, or a string empty after trimming; the column
     is NULL.
   4 when missing, a created reply has one extra key `lifetime_missing` holding
     the constant line.
   5 when given, that key is absent; the value is not echoed.
   6 batch: at most one `lifetime_missing`, on the batch reply, naming the
     created items without a value, at most ten, then "and N more".
   7 no other effect: same confidence, importance, metadata, recall order.
   8 engram_list filters on `lifetime`; a NULL row never matches a value.
   9 a store made before the column opens, gets it, keeps NULL.
  10 the labelling text in the engram-observe skill is the tested text.
  11 every path that takes observation fields accepts it (single, batch, other
     client; observations have no owner-process route).
  12 both tool texts give the same labelling rule; the texts say "observation"
     where only observations take the field.
  13 the value survives requote, retract, backup and restore, and a package
     export built back into a database.
"""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "engram"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

SKILL = SRC / "skills" / "claude" / "engram-observe" / "SKILL.md"
READER_TEXT_SHA256 = "4becd0d12816eeb4197d3d91b4af9f6cdcc43537427daf0a7c8f1c13616ede00"

SECOND_SENTENCE = (
    'Say LASTING, STATE or LOG on the next observation '
    '(engram-observe skill, "How to label a note").'
)
SINGLE_LINE = "lifetime not given. " + SECOND_SENTENCE

# The rule both tool texts must give, word for word.
RULE = (
    "Read the claim only and stop at the first yes. LASTING: any part says, as "
    "still true beyond one change or one piece of our work, how something works, "
    "a rule, decision or preference in force with no end named, a finding of a "
    "measurement or study, a fact about the world outside our work, or a moment "
    "between people, kept for its own sake. STATE: how things stand until the next step or a named end "
    "outdates it; also a rule with a named end, and what a change that is not "
    "merged does. LOG: everything else, something in our own work that happened "
    "and is over; also what one merged change does, and any change's tests and reviews, "
    "however many numbers they carry. In doubt between LASTING and the others, "
    "LASTING."
)
_LEAD = "how long the claim is worth showing. " + RULE + " Never refused when missing; "
_TAIL = " Full list in the engram-observe skill"

FIELD_TEXT = (
    "lifetime (str, optional, always provide when you can): " + _LEAD
    + "another value refuses this observation." + _TAIL + "."
)
# The batch tool lists its item fields in one comma-separated sentence, each as
# ``name (...)``, so the same words sit inside parentheses there.
BATCH_FIELD_TEXT = (
    "lifetime (always provide when you can — " + _LEAD
    + "another value refuses that item only." + _TAIL + "), recall_summary ("
)

# One claim per index, different enough that recall ordering has something to do.
CLAIMS = [
    "Granite quarry output rose during the spring survey.",
    "Granite kelp harvest yields fell during the winter survey.",
    "Granite lighthouse keepers rotate every month of the year.",
    "Granite glacier retreat accelerated near the northern fjord.",
]


def _quote(i):
    return f"Verbatim snippet number {i:02d} from the lifetime test source."


@pytest.fixture
def source(tmp_path):
    f = tmp_path / "lifetime_source.md"
    f.write_text("".join(_quote(i) + "\n" for i in range(20)))
    return f"file://{f}"


@pytest.fixture
def new_server(tmp_path, monkeypatch):
    """A factory: each call returns a freshly imported server on its own store."""
    monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")

    def make(name="store"):
        for key in list(sys.modules):
            if key == "server" or key.startswith("engram_"):
                del sys.modules[key]
        import server
        server._configure_paths(str(tmp_path / name))
        server._ensure_data_dir()
        return server

    return make


def _payload(source, i=0, **extra):
    p = {
        "url": source,
        "title": "Lifetime test source",
        "quoted_text": _quote(i),
        "interpretation": f"Interpretation number {i}.",
        "claim": CLAIMS[i % len(CLAIMS)] if i < len(CLAIMS) else f"Distinct claim number {i} about item {i}.",
        "quote_type": "hard_data",
    }
    p.update(extra)
    return p


def _add(server, source, i=0, **extra):
    return json.loads(server.engram_add_observation(
        payload_json=json.dumps(_payload(source, i, **extra))))


def _item(source, i, **extra):
    p = _payload(source, i, **extra)
    del p["url"], p["title"]
    return p


def _batch(server, items, **source_fields):
    return json.loads(server.engram_add_observation_batch(payload_json=json.dumps(
        {"observations_json": json.dumps(items), **source_fields})))


def _sql(server, query, args=()):
    conn = server.core._get_db()
    try:
        return [dict(r) for r in conn.execute(query, args).fetchall()]
    finally:
        conn.close()


def _stored(server, node_id):
    return _sql(server, "SELECT lifetime FROM nodes WHERE id = ?", (node_id,))[0]["lifetime"]


def _counts(server):
    return tuple(
        _sql(server, q)[0]["c"]
        for q in (
            "SELECT COUNT(*) AS c FROM nodes WHERE type LIKE 'observation%'",
            "SELECT COUNT(*) AS c FROM nodes WHERE type = 'evidence'",
            "SELECT COUNT(*) AS c FROM edges",
        )
    )


# ── 1: accepted values ──────────────────────────────────────────────────────

@pytest.mark.parametrize("given,stored", [
    ("LASTING", "LASTING"), ("STATE", "STATE"), ("LOG", "LOG"),
    ("lasting", "LASTING"), ("State", "STATE"), ("lOg", "LOG"),
    ("  LOG  ", "LOG"), ("\tstate\n", "STATE"),
])
def test_c1_value_is_stored_in_capitals_and_trimmed(new_server, source, given, stored):
    server = new_server()
    r = _add(server, source, lifetime=given)
    assert r.get("status") == "created", r
    assert _stored(server, r["observation_id"]) == stored


def test_c1_predictive_observation_stores_the_value(new_server, source):
    server = new_server()
    r = _add(server, source, lifetime="state", is_predictive=True,
             predicted_event="The quarry output keeps rising.")
    assert r.get("status") == "created", r
    assert r["type"] == "observation_predictive"
    assert _stored(server, r["observation_id"]) == "STATE"


# ── 2: refused values write nothing ─────────────────────────────────────────

@pytest.mark.parametrize("bad", [
    "MAYBE", "LAST", "LASTING STATE", "LOG.", "la\u017fting",
    3, 0, 1.5, True, False, [], ["LASTING"], {},
])
def test_c2_other_values_are_refused_and_nothing_is_written(new_server, source, bad):
    server = new_server()
    r = _add(server, source, lifetime=bad)
    assert "error" in r and "status" not in r, r
    for name in ("LASTING", "STATE", "LOG"):
        assert name in r["error"], r
    assert "lifetime" in r["error"], r
    assert _counts(server) == (0, 0, 0)


def test_c2_batch_refuses_only_the_bad_item(new_server, source):
    server = new_server()
    r = _batch(server, [
        _item(source, 0, lifetime="LOG"),
        _item(source, 1, lifetime="MAYBE"),
        _item(source, 2, lifetime="STATE"),
    ], url=source, title="Lifetime test source")
    assert r["created"] == 2, r
    assert [x.get("status") for x in r["results"]] == ["created", None, "created"], r
    error = r["results"][1]["error"]
    assert "LASTING" in error and "STATE" in error and "LOG" in error, r
    assert _counts(server) == (2, 1, 2)


def test_c2_batch_with_only_bad_items_writes_no_evidence(new_server, source):
    server = new_server()
    r = _batch(server, [_item(source, 0, lifetime=7)], url=source, title="Lifetime test source")
    assert r["created"] == 0, r
    assert r["results"][0]["error"].startswith("Invalid lifetime 7."), r
    assert "lifetime_missing" not in r, r
    assert _counts(server) == (0, 0, 0)
    again = _batch(server, [_item(source, 0)], url=source, title="Lifetime test source")
    assert again["created"] == 1, again


# ── 3: what counts as missing ───────────────────────────────────────────────

MISSING = [
    pytest.param({}, id="absent"),
    pytest.param({"lifetime": None}, id="null"),
    pytest.param({"lifetime": ""}, id="empty"),
    pytest.param({"lifetime": "   "}, id="spaces"),
    pytest.param({"lifetime": " \t\n"}, id="whitespace"),
]


@pytest.mark.parametrize("extra", MISSING)
def test_c3_missing_is_created_with_null(new_server, source, extra):
    server = new_server()
    r = _add(server, source, **extra)
    assert r.get("status") == "created", r
    assert _stored(server, r["observation_id"]) is None
    assert r["lifetime_missing"] == SINGLE_LINE
    assert _counts(server) == (1, 1, 1)


# ── 4 and 5: the reply ──────────────────────────────────────────────────────

@pytest.mark.parametrize("given", ["LASTING", "STATE", "LOG"])
def test_c4_c5_the_replies_differ_only_by_the_one_key(new_server, source, given):
    without = _add(new_server("without"), source)
    with_value = _add(new_server("with"), source, lifetime=given)
    assert without.pop("lifetime_missing") == SINGLE_LINE
    assert "lifetime_missing" not in with_value
    assert "lifetime" not in with_value and "lifetime" not in without
    assert with_value == without


def test_c4_a_predictive_reply_without_a_value_carries_the_line(new_server, source):
    r = _add(new_server(), source, is_predictive=True,
             predicted_event="The quarry output keeps rising.")
    assert r["lifetime_missing"] == SINGLE_LINE


def test_c4_a_refused_write_does_not_carry_the_line(new_server, source):
    server = new_server()
    r = json.loads(server.engram_add_observation(payload_json=json.dumps(
        _payload(source, quote_type="not_a_quote_type"))))
    assert "error" in r and "lifetime_missing" not in r, r


# ── 6: the batch reply ──────────────────────────────────────────────────────

def _batch_line(numbers):
    return f"lifetime not given for items {numbers}. " + SECOND_SENTENCE


def test_c6_batch_names_the_created_items_without_a_value(new_server, source):
    server = new_server()
    no_claim = _item(source, 4)
    del no_claim["claim"]
    r = _batch(server, [
        _item(source, 0),
        _item(source, 1, lifetime="LOG"),
        _item(source, 2, lifetime="MAYBE"),
        _item(source, 3, lifetime="  "),
        no_claim,
    ], url=source, title="Lifetime test source")
    assert r["created"] == 3, r
    assert r["lifetime_missing"] == _batch_line("0, 3")
    assert all("lifetime_missing" not in item for item in r["results"]), r


@pytest.mark.parametrize("missing,numbers", [
    (1, "0"),
    (10, "0, 1, 2, 3, 4, 5, 6, 7, 8, 9"),
    (11, "0, 1, 2, 3, 4, 5, 6, 7, 8, 9 and 1 more"),
    (14, "0, 1, 2, 3, 4, 5, 6, 7, 8, 9 and 4 more"),
])
def test_c6_batch_names_at_most_ten(new_server, source, missing, numbers):
    server = new_server()
    r = _batch(server, [_item(source, i) for i in range(missing)],
               url=source, title="Lifetime test source")
    assert r["created"] == missing, r
    assert r["lifetime_missing"] == _batch_line(numbers)


def test_c6_batch_with_every_value_given_has_no_line(new_server, source):
    server = new_server()
    r = _batch(server, [_item(source, 0, lifetime="log"), _item(source, 1, lifetime="STATE")],
               url=source, title="Lifetime test source")
    assert r["created"] == 2, r
    assert "lifetime_missing" not in r, r
    assert all("lifetime_missing" not in item for item in r["results"]), r


def test_c6_batch_that_cites_an_evidence_id(new_server, source):
    server = new_server()
    first = _add(server, source, 0, lifetime="LOG")
    r = _batch(server, [_item(source, 1, lifetime="STATE"), _item(source, 2)],
               evidence_id=first["evidence_id"])
    assert r["created"] == 2, r
    assert r["lifetime_missing"] == _batch_line("1")
    ids = [item["observation_id"] for item in r["results"]]
    assert [_stored(server, n) for n in ids] == ["STATE", None]


# ── 7: no other effect ──────────────────────────────────────────────────────

# Wall-clock values, and the field under test itself.
_NOT_COMPARED = {"lifetime", "created_at", "confidence_history"}


def _state_after_filing(server, source, values):
    ids = []
    for i, value in enumerate(values):
        extra = {} if value is None else {"lifetime": value}
        r = _add(server, source, i, **extra)
        assert r.get("status") == "created", r
        ids.append(r["observation_id"])
    rows = [
        {k: v for k, v in row.items() if k not in _NOT_COMPARED}
        for row in _sql(server, "SELECT * FROM nodes WHERE type LIKE 'observation%' ORDER BY id")
    ]
    history = [
        [(h["value"], h["reason"]) for h in json.loads(row["confidence_history"])]
        for row in _sql(server, "SELECT confidence_history FROM nodes "
                                "WHERE type LIKE 'observation%' ORDER BY id")
    ]
    edges = _sql(server, "SELECT source_id, target_id, relation FROM edges ORDER BY 1, 2, 3")
    found = json.loads(server.engram_query(payload_json=json.dumps(
        {"query": "granite", "return_debug": True, "refresh_recall": False})))
    order = [(n["id"], n["composite_score"]) for n in found["results"]]
    assert {i for i, _ in order} == set(ids), found
    return rows, history, edges, order


def test_c7_the_value_changes_nothing_else(new_server, source):
    bare = _state_after_filing(new_server("bare"), source, [None, None, None, None])
    labelled = _state_after_filing(new_server("labelled"), source, ["LOG", "STATE", "LASTING", "LOG"])
    for name, a, b in zip(("rows", "confidence history", "edges", "recall order"), bare, labelled):
        if name == "recall order":
            assert [i for i, _ in a] == [i for i, _ in b], name
            # the composite score has an age term read from the wall clock
            assert [s for _, s in a] == pytest.approx([s for _, s in b], rel=1e-3), name
        else:
            assert a == b, name


# ── 8: engram_list ──────────────────────────────────────────────────────────

def _list_ids(server, filters):
    r = json.loads(server.engram_list(payload_json=json.dumps(
        {"unlimited": True, "filters_json": json.dumps(filters)})))
    assert r["status"] == "ok", r
    return {n["id"] for n in r["nodes"]}


def test_c8_list_filters_on_lifetime_and_null_rows_never_match(new_server, source):
    server = new_server()
    ids = {
        value: _add(server, source, i, **({"lifetime": value} if value else {}))["observation_id"]
        for i, value in enumerate(["LASTING", "STATE", "LOG", None])
    }
    for value in ("LASTING", "STATE", "LOG"):
        assert _list_ids(server, {"field": "lifetime", "op": "eq", "value": value}) == {ids[value]}
    assert _list_ids(server, {"field": "lifetime", "op": "in",
                              "value": ["LASTING", "STATE", "LOG"]}) == {
        ids["LASTING"], ids["STATE"], ids["LOG"]}


# ── 9: an older store ───────────────────────────────────────────────────────

def test_c9_a_store_without_the_column_gets_it_and_keeps_null(new_server, source):
    server = new_server("old")
    old_id = _add(server, source, 0)["observation_id"]
    conn = server.core._get_db()
    try:
        conn.execute("ALTER TABLE nodes DROP COLUMN lifetime")
        conn.commit()
        assert "lifetime" not in {r[1] for r in conn.execute("PRAGMA table_info(nodes)")}
    finally:
        conn.close()

    server = new_server("old")  # a new process, as far as the one-time setup knows
    assert _stored(server, old_id) is None
    for value in ("LASTING", "STATE", "LOG"):
        assert _list_ids(server, {"field": "lifetime", "op": "eq", "value": value}) == set()
    new_id = _add(server, source, 1, lifetime="log")["observation_id"]
    assert _stored(server, new_id) == "LOG"
    assert _stored(server, old_id) is None


# ── 10: the labelling text ──────────────────────────────────────────────────

def test_c10_the_skill_carries_the_tested_text_byte_for_byte():
    text = SKILL.read_bytes()
    start = text.index(b"### How to label a note\n")
    end = text.index(b"\n## ", start)
    section = text[start:end].rstrip(b"\n") + b"\n"
    assert hashlib.sha256(section).hexdigest() == READER_TEXT_SHA256
    assert text.index(b"### A.5 ") < start


def test_c10_the_skill_names_the_field():
    assert "`lifetime`" in SKILL.read_text()


# ── 11: every path that takes observation fields ────────────────────────────

def test_c11_the_other_client_passes_the_field(tmp_path, monkeypatch, new_server, source):
    server = new_server("client")
    from engram_client import EngramClient, TOOL_SCHEMAS
    client = EngramClient(db_dir=str(tmp_path / "client"))
    single = client.call("engram_add_observation", _payload(source, 0, lifetime="state"))
    assert single.get("status") == "created", single
    batch = client.call("engram_add_observation_batch", {
        "url": source, "title": "Lifetime test source",
        "observations_json": json.dumps([_item(source, 1, lifetime="lasting")]),
    })
    assert batch.get("created") == 1, batch
    import server as live
    assert _stored(live, single["observation_id"]) == "STATE"
    assert _stored(live, batch["results"][0]["observation_id"]) == "LASTING"
    for tool in ("engram_add_observation", "engram_add_observation_batch"):
        described = TOOL_SCHEMAS[tool]["parameters"]["payload_json"]["description"]
        assert "lifetime" in described and "LASTING" in described, tool


TOOLS = ("engram_add_observation", "engram_add_observation_batch")


def _flat_doc(server, tool):
    return " ".join(getattr(server, tool).__doc__.split())


@pytest.mark.parametrize("tool,expected", list(zip(TOOLS, (FIELD_TEXT, BATCH_FIELD_TEXT))))
def test_c11_the_tool_text_states_the_field(new_server, tool, expected):
    assert expected in _flat_doc(new_server(), tool)


def test_c12_both_tool_texts_give_the_same_rule(new_server):
    server = new_server()
    spans = []
    for tool in TOOLS:
        doc = _flat_doc(server, tool)
        first, last = "Read the claim only", "the others, LASTING."
        assert doc.count(first) == 1 and doc.count(last) == 1, tool
        spans.append(doc[doc.index(first):doc.index(last) + len(last)])
    assert spans[0] == spans[1] == RULE


@pytest.mark.parametrize("tool", TOOLS)
def test_c12_the_other_client_says_what_the_doubt_is_between(tool):
    from engram_client import TOOL_SCHEMAS
    described = TOOL_SCHEMAS[tool]["parameters"]["payload_json"]["description"]
    assert "in doubt between LASTING and the others, LASTING" in described


@pytest.mark.parametrize("tool", TOOLS)
def test_c12_the_moment_clause_is_the_skills(new_server, tool):
    clause = "a moment between people, kept for its own sake"
    assert f"\n   - {clause}\n" in SKILL.read_text()
    assert clause in _flat_doc(new_server(), tool)


def _skill_part(start, end):
    text = SKILL.read_text()
    a = text.index(start)
    return text[a:text.index(end, a)]


def test_c12_the_skill_heading_says_observation():
    assert "### A.6 — Set `lifetime` on every observation: LASTING, STATE or LOG\n" in SKILL.read_text()


def test_c12_the_skill_section_says_how_the_field_is_passed():
    part = _skill_part("### A.6 ", "### How to label a note\n")
    body = " ".join(part.split("\n", 1)[1].split())
    for words in ("optional", "payload", "Only observations", "`engram_derive`",
                  "whole write", "letter case", "refused", "cannot be changed"):
        assert words in body, words
    assert len(body) < 400, len(body)


def test_c12_the_skill_reply_key_entry_says_observation():
    entry = _skill_part("- **`lifetime_missing`**", '("How to label a note", above).')
    assert "note" not in entry and "observation" in entry, entry


def test_c12_derive_refuses_the_whole_write_if_given_the_field(new_server, source):
    server = new_server()
    first = _add(server, source, 0, lifetime="LOG")["observation_id"]
    call = {
        "claim": "A derived claim about the quarry.", "supporting_ids": first,
        "logical_chain": "It follows from the survey.",
        "reasoning_type": "deductive_modus_ponens",
    }

    def derive(payload):
        return json.loads(server.engram_derive(payload_json=json.dumps(payload)))

    def nodes():
        return _sql(server, "SELECT COUNT(*) AS c FROM nodes")[0]["c"]

    before = nodes()
    r = derive({**call, "lifetime": "LOG"})
    assert r.get("error", "").startswith("Unknown fields in payload_json: ['lifetime']."), r
    assert nodes() == before
    # The same call without the field is accepted, so the field alone refused it.
    accepted = derive(call)
    assert "error" not in accepted, accepted
    assert nodes() == before + 1


# -- 13: the value survives -------------------------------------------------

def _labelled(server, source):
    r = _add(server, source, 0, lifetime="STATE")
    assert r.get("status") == "created", r
    return r["observation_id"]


def _lifetime_in(db_path, node_id):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT lifetime FROM nodes WHERE id = ?", (node_id,)).fetchone()[0]
    finally:
        conn.close()


def test_c13_requote_keeps_the_value(new_server, source, monkeypatch):
    server = new_server()
    node = _labelled(server, source)
    monkeypatch.setattr(server._observation_mod, "_quote_claim_similarity",
                        lambda quote, claim: (0.9, None))
    r = json.loads(server.engram_requote(payload_json=json.dumps(
        {"node_id": node, "new_quoted_text": _quote(1), "reason": "the other line"})))
    assert "error" not in r, r
    assert _sql(server, "SELECT quoted_text FROM nodes WHERE id = ?", (node,))[0]["quoted_text"] == _quote(1)
    assert _stored(server, node) == "STATE"


def test_c13_the_retracted_row_keeps_the_value(new_server, source):
    server = new_server()
    node = _labelled(server, source)
    r = json.loads(server.engram_retract(payload_json=json.dumps({
        "node_id": node, "reason": "it was never valid", "error_type": "other",
        "replacement_absent_because": "NONE_BECAUSE_NO_SUCCESSOR"})))
    assert "error" not in r, r
    row = _sql(server, "SELECT is_current, lifetime FROM nodes WHERE id = ?", (node,))[0]
    assert (row["is_current"], row["lifetime"]) == (0, "STATE")


def test_c13_backup_and_restore_keep_the_value(new_server, source, tmp_path):
    server = new_server()
    node = _labelled(server, source)
    import engram_backup
    dump, restored = tmp_path / "dump.sql", tmp_path / "restored.db"
    engram_backup.dump_stripped(str(tmp_path / "store" / "knowledge.db"), str(dump))
    conn = sqlite3.connect(restored)
    try:
        conn.executescript(dump.read_text())
    finally:
        conn.close()
    assert _lifetime_in(restored, node) == "STATE"


def test_c13_package_export_and_build_keep_the_value(new_server, source, tmp_path):
    server = new_server()
    node = _labelled(server, source)
    out = tmp_path / "package"
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PLUGIN_ROOT"}
    env["ENGRAM_HOME"] = str(tmp_path / "store")
    done = subprocess.run(
        [sys.executable, str(SRC / "tools" / "engram-pkg" / "engram-pkg"),
         "scope-export", "--nodes", node, "--out", str(out)],
        env=env, capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stdout + done.stderr
    assert _lifetime_in(out / "knowledge.db", node) == "STATE"
    # The other side gets only the .sql and builds its database from it.
    (out / "knowledge.db").unlink()
    built = subprocess.run(["bash", str(out / "scripts" / "build.sh")],
                           env=env, capture_output=True, text=True, timeout=300)
    assert built.returncode == 0, built.stdout + built.stderr
    assert _lifetime_in(out / "knowledge.db", node) == "STATE"


@pytest.mark.parametrize("view", ["recall", "deep"])
def test_inspect_shows_the_value_when_set(new_server, source, view):
    server = new_server()
    labelled = _add(server, source, 0, lifetime="LOG")["observation_id"]
    bare = _add(server, source, 1)["observation_id"]

    def node(nid):
        return json.loads(server.engram_inspect(payload_json=json.dumps(
            {"node_id": nid, "view": view})))["node"]

    assert node(labelled)["lifetime"] == "LOG"
    assert "lifetime" not in node(bare)
