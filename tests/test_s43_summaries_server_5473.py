"""S-4.3 cells for `engram_set_recall_summaries`, leg 2 (#5473): what the agent sees from the server, flag ON against
flag OFF.

Written BEFORE the implementation. With the flag ON the server reads the nodes it needs through the owner (one read
per chunk of at most 50 distinct ids), embeds each entry's new text, and sends ONE write per entry, each with its own
request id. A flag-ON cell first asserts that the owner was asked, so it cannot pass on a server that ignores the flag.
The cell numbers are the ones of the design table; S1 to S8 are the cells added by the build brief.
"""
from __future__ import annotations

import ast
import contextlib
import inspect
import json
import logging
import textwrap

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import ABSENT, FakeOwner, OpenSpy, execute, ledger_rows, normalised, query, served, store_rows
from _s43_harness import FakeEmbedder, PLANT, env, fake_vector, flag_row, leftover_flag, vec_rows
from test_s43_summaries_owner_5473 import BODY_REASONS, SUMMARY, TOOL, State, entry, seed_old, text_of

__all__ = ["env"]  # the module fixture, from the harness

pytestmark = requires_linux_owner

FLAG_KEY = "summaries_via_owner"
READ_SQL = ("SELECT id, is_current, type, claim, source_title, predicted_event FROM nodes "
            "WHERE id IN (SELECT value FROM json_each(?))")
WORDS = ("written", "unverified", "refused", "unavailable", "not_served", "unknown")
UNKNOWN_SAID = "outcome unknown: it may have been written"
SITE = "server.py:_summaries_node_rows"


# --- the two arms ---------------------------------------------------------------------------------------------------


@contextlib.contextmanager
def on(env):
    """A fresh arm, the summaries flag ON, with its owner (every request it gets is in `.seen`)."""
    env.arm()
    env.set_flag(True, key=FLAG_KEY)
    with env.owner() as o:
        yield o


def call(env, entries, **extra) -> dict:
    return json.loads(env.call(TOOL, json.dumps({"summaries": entries, **extra})))


def nodes(env, n=8) -> list:
    return [env.ids[f"o{i}"] for i in range(n)]


class Down(FakeEmbedder):
    """An embedder that is down for any text that holds `DOWN`, and good for every other."""

    def embed(self, text, _model):
        self.embeds.append((text, 0))
        if "DOWN" in text:
            raise RuntimeError(f"{PLANT}-embedder-down")
        return self.vector(text)


def make_embedder(kind):
    """`kind`: 0 good, -1 always down, "selective" down for a text with DOWN in it, an int n: n failures first."""
    def factory(env, m):
        if kind == "selective":
            fake = Down()
            m.setattr(env.core, "_embedder", fake)
            return fake
        return env.embedder(m, fail=kind)
    return factory


def run_arm(env, mp, entries, arm, *, prepare=None, embedder=0, extra=None, raw=None):
    """One call on a fresh copy of the template. `arm` is "off" or "on". Returns what the cells compare."""
    with mp.context() as m:
        if arm == "off":
            home = env.arm()
            env.set_flag(ABSENT, key=FLAG_KEY)
            owner = contextlib.nullcontext(None)
        else:
            owner = on(env)
        with owner as o:
            home = env.home
            if prepare:
                prepare(env)
            fake = make_embedder(embedder)(env, m)
            if o is not None:
                o.seen.clear()
            text = raw(env) if callable(raw) else (raw if raw is not None else
                                                   json.dumps({"summaries": entries, **(extra or {})}))
            reply = env.call(TOOL, text)
            seen = list(o.seen) if o is not None else []
            return {"text": reply, "reply": json.loads(normalised(reply, home)), "store": store_rows(home),
                    "vec": {n: vec_rows(env, n) for n in nodes(env)}, "embeds": [t for t, _ in fake.embeds],
                    "revives": len(fake.revives), "seen": seen, "home": home, "flag": flag_row(home)}


def both(env, mp, entries, **kw) -> tuple:
    off = run_arm(env, mp, entries, "off", **kw)
    return off, run_arm(env, mp, entries, "on", **kw)


def asked_for(on_run, n_writes) -> None:
    """The owner was asked: its identity once up front, a read, and `n_writes` writes of the tool, in that order."""
    methods = [m for m, _ in on_run["seen"]]
    assert methods.count(TOOL) == n_writes and "read" in methods and methods[0] == "ping", methods
    assert methods.index("read") < methods.index(TOOL) if n_writes else True, methods


def seed_all(*picks):
    def prepare(env):
        for p in picks:
            seed_old(env, env.ids[p])
    return prepare


# --- controls and the one place that decides (flag OFF) -------------------------------------------------------------


def test_control_flag_off_never_asks_the_owner(env, monkeypatch):
    """With the flag absent or false the owner is not asked, and the reply is the tool's own."""
    replies = []
    for value in (ABSENT, False):
        env.arm()
        env.set_flag(value, key=FLAG_KEY)
        env.embedder(monkeypatch)
        with env.owner() as o:
            replies.append(normalised(env.call(TOOL, json.dumps({"summaries": [entry(env.ids["o0"])]})), env.home))
            assert served(o) == [], served(o)
        assert ledger_rows(env.home, TOOL) == []
    assert replies[0] == replies[1] and json.loads(replies[0])["applied"] == 1, replies[0]


def test_the_flag_is_its_own_not_another_flags(env, monkeypatch):
    """A seat with the update or create flag ON is not switched over by this tool's upgrade."""
    env.arm()
    env.set_flag(True, key="creates_via_owner")
    env.set_flag(True, key="updates_via_owner")
    env.embedder(monkeypatch)
    with env.owner() as o:
        reply = call(env, [entry(env.ids["o0"])])
        assert served(o) == [] and reply["applied"] == 1, served(o)


# --- cell 20: the read template ---------------------------------------------------------------------------------------


def test_cell20_the_read_template_is_these_bytes_in_this_column_order(env):
    """Cell 20. The committed registry holds exactly this statement, with its one site; the owner answers it with
    these six columns in this order, as reported (no filter, no refusal). Mutant: a column added."""
    import hashlib
    from pathlib import Path

    path = Path(env.srv.__file__).with_name("engramd_read_templates.json")
    registry = json.loads(path.read_text(encoding="utf-8"))
    hits = [t for t in registry["templates"] if t["sql"] == READ_SQL]
    assert len(hits) == 1 and hits[0]["key"] == hashlib.sha256(READ_SQL.encode("utf-8")).hexdigest(), hits
    assert hits[0]["sites"] == [SITE], hits[0]["sites"]
    seen = []

    class Reader:
        def execute(self, sql, params=()):
            seen.append((sql, params))
            return type("Cursor", (), {"fetchall": staticmethod(lambda: [])})()

    env.srv._summaries_node_rows(Reader(), ["a", "b"])
    assert seen == [(READ_SQL, (json.dumps(["a", "b"]),))], seen  # the server runs these bytes, the ids bound as one list
    node, gone = env.ids["o0"], env.ids["o4"]
    with on(env) as o:
        answer = env.ec.read("read", {"sql": READ_SQL, "args": [json.dumps([node, gone, "no-such-node"])]},
                             socket_path=o.socket_path)
    assert isinstance(answer, env.ec.Ok), answer
    rows = {r[0]: r for r in answer.result}
    assert set(rows) == {node, gone}, rows  # it reports what is there; the missing id is no row
    assert rows[node] == [node, 1, "observation_factual", "Fixture claim number 0.", rows[node][4], rows[node][5]]
    assert rows[gone][1] == 0 and all(len(r) == 6 for r in rows.values())


# --- cell 29: flag OFF is today's, byte for byte ----------------------------------------------------------------------

#: The replies of the tool with the flag OFF, on a fixed set of calls, recorded on the code BEFORE this change. `<o0>`
#: and `<home>` stand for the fixture's ids and its home.
def _raw(entries, **extra):
    return lambda env: json.dumps({"summaries": entries(env), **extra})


def _plain(env):
    return [entry(env.ids["o0"]), entry(env.ids["o1"], summary="a second summary", keywords=["k-one", "k-two", "k-three"])]


def _file_call(env):
    path = env.home / "summaries.json"
    path.write_text(json.dumps({"summaries": _plain(env), "failures": [{"node_id": "x", "reason": "r"}]}))
    return json.dumps({"summaries_file": str(path)})


def _metadata_list(env):
    execute(env.home, "UPDATE nodes SET metadata = ? WHERE id = ?", ("[1, 2]", env.ids["o1"]))


def _nothing(env):
    return None


#: name -> (builder of the payload text, prepare, embedder kind)
RECORDED_CALLS = {
    "three_good": (_raw(lambda e: good_entries(e, 3)), seed_all("o0", "o1", "o2"), 0),
    "embedder_down": (_raw(lambda e: good_entries(e, 2)), seed_all("o0", "o1"), -1),
    "invalid_first_missing_second": (_raw(lambda e: [entry("no-such-node"), {"node_id": e.ids["o0"], "recall_summary": "",
                                                                         "recall_keywords": ["a"]}, entry(e.ids["o1"])]),
                                     _nothing, 0),
    "missing_and_superseded": (_raw(lambda e: [entry(e.ids["o4"]), entry("no-such-node"), entry(e.ids["o2"])]),
                               _nothing, 0),
    "same_node_twice": (_raw(lambda e: [entry(e.ids["o0"], summary="one one"), entry(e.ids["o0"], summary="two two")]),
                        seed_all("o0"), 0),
    "padded_id_and_extra_key": (_raw(lambda e: [{**entry(e.ids["o0"]), "node_id": f" {e.ids['o0']} ", "extra": 1}]),
                                _nothing, 0),
    "metadata_is_a_list": (_raw(lambda e: good_entries(e, 2)), _metadata_list, 0),
    "failures_echoed": (_raw(lambda e: _plain(e), failures=[{"node_id": "z", "reason": "r"}]), _nothing, 0),
    "from_a_file": (_file_call, _nothing, 0),
    "empty_list": (lambda env: json.dumps({"summaries": []}), _nothing, 0),
    "not_json": (lambda env: "{nope", _nothing, 0),
    "not_an_object": (lambda env: "[1]", _nothing, 0),
    "no_summaries": (lambda env: "{}", _nothing, 0),
    "both_inline_and_file": (lambda env: json.dumps({"summaries": [], "summaries_file": "/x.json"}), _nothing, 0),
    "relative_file": (lambda env: json.dumps({"summaries_file": "x.json"}), _nothing, 0),
    "missing_file": (lambda env: json.dumps({"summaries_file": "/no/such/file.json"}), _nothing, 0),
}
RECORDED_REPLIES = {
    'three_good': '{"ok": [{"node_id": "<o0>", "embedding_refresh": "refreshed"}, {"node_id": "<o1>", "embedding_refresh": "refreshed"}, {"node_id": "<o2>", "embedding_refresh": "refreshed"}], "errors": [], "applied": 3, "failed": 0, "pre_flight_failures": [], "needs_reembed": []}',
    'embedder_down': '{"ok": [{"node_id": "<o0>", "embedding_refresh": "pending", "embedding_refresh_reason": "embed"}, {"node_id": "<o1>", "embedding_refresh": "pending", "embedding_refresh_reason": "embed"}], "errors": [], "applied": 2, "failed": 0, "pre_flight_failures": [], "needs_reembed": ["<o0>", "<o1>"]}',
    'invalid_first_missing_second': '{"ok": [{"node_id": "<o1>", "embedding_refresh": "refreshed"}], "errors": [{"node_id": "<o0>", "error": "recall_summary must be a non-empty string", "field": "recall_summary"}, {"node_id": "no-such-node", "error": "node not found"}], "applied": 1, "failed": 2, "pre_flight_failures": [], "needs_reembed": []}',
    'missing_and_superseded': '{"ok": [{"node_id": "<o2>", "embedding_refresh": "refreshed"}], "errors": [{"node_id": "<o4>", "error": "node is not current (superseded)"}, {"node_id": "no-such-node", "error": "node not found"}], "applied": 1, "failed": 2, "pre_flight_failures": [], "needs_reembed": []}',
    'same_node_twice': '{"ok": [{"node_id": "<o0>", "embedding_refresh": "refreshed"}, {"node_id": "<o0>", "embedding_refresh": "refreshed"}], "errors": [], "applied": 2, "failed": 0, "pre_flight_failures": [], "needs_reembed": []}',
    'padded_id_and_extra_key': '{"ok": [{"node_id": "<o0>", "embedding_refresh": "refreshed"}], "errors": [], "applied": 1, "failed": 0, "pre_flight_failures": [], "needs_reembed": []}',
    'metadata_is_a_list': '{"ok": [{"node_id": "<o0>", "embedding_refresh": "refreshed"}, {"node_id": "<o1>", "embedding_refresh": "refreshed"}], "errors": [], "applied": 2, "failed": 0, "pre_flight_failures": [], "needs_reembed": []}',
    'failures_echoed': '{"ok": [{"node_id": "<o0>", "embedding_refresh": "refreshed"}, {"node_id": "<o1>", "embedding_refresh": "refreshed"}], "errors": [], "applied": 2, "failed": 0, "pre_flight_failures": [{"node_id": "z", "reason": "r"}], "needs_reembed": []}',
    'from_a_file': '{"ok": [{"node_id": "<o0>", "embedding_refresh": "refreshed"}, {"node_id": "<o1>", "embedding_refresh": "refreshed"}], "errors": [], "applied": 2, "failed": 0, "pre_flight_failures": [{"node_id": "x", "reason": "r"}], "needs_reembed": [], "summaries_file": "<home>/summaries.json"}',
    'empty_list': '{"ok": [], "errors": [], "applied": 0, "failed": 0, "pre_flight_failures": [], "needs_reembed": []}',
    'not_json': '{"error": "invalid JSON in payload_json", "got": "{nope"}',
    'not_an_object': '{"error": "payload_json must have \'summaries\' as a list"}',
    'no_summaries': '{"error": "payload_json must have \'summaries\' as a list"}',
    'both_inline_and_file': '{"error": "payload_json must not include both \'summaries\' and \'summaries_file\' \\u2014 ambiguous input, applying nothing"}',
    'relative_file': '{"error": "\'summaries_file\' must be an absolute path \\u2014 the MCP server runs as its own long-lived process whose working directory is not guaranteed to match the calling agent\'s cwd, so a relative path could silently resolve to the wrong file", "got": "x.json"}',
    'missing_file': '{"error": "summaries_file not found: /no/such/file.json"}',
}


def test_cell29_flag_off_every_reply_is_what_it_was(env, monkeypatch):
    """Cell 29. Each recorded call, flag OFF, gives the recorded reply byte for byte. Mutant: the `ok` and `errors`
    keys in another order."""
    assert RECORDED_CALLS and set(RECORDED_CALLS) == set(RECORDED_REPLIES)
    for name, (builder, prepare, embedder) in RECORDED_CALLS.items():
        run = run_arm(env, monkeypatch, None, "off", prepare=prepare, embedder=embedder, raw=builder)
        text = run["text"].replace(str(run["home"]), "<home>")
        for key, value in sorted(env.ids.items(), key=lambda kv: -len(kv[1])):
            text = text.replace(value, f"<{key}>")
        assert text == RECORDED_REPLIES[name], name


# --- cells 1, 2: the text, the vector (both arms) ---------------------------------------------------------------------


def good_entries(env, n=3, **kw) -> list:
    return [entry(env.ids[f"o{i}"], summary=f"{SUMMARY} {i}", keywords=[f"kw-a{i}", f"kw-b{i}", f"kw-c{i}"], **kw)
            for i in range(n)]


def test_cell1_three_good_entries_end_equal_with_byte_equal_vectors(env, monkeypatch):
    """Cell 1. Equal replies, stores and vector mirror rows; the owner was asked once for each of the three. Mutant:
    the claim alone is embedded (the vector is of another text, so the owner refuses)."""
    entries = good_entries(env)
    off, on_ = both(env, monkeypatch, entries, prepare=seed_all("o0", "o1", "o2"))
    asked_for(on_, 3)
    assert on_["reply"] == off["reply"] and on_["reply"]["applied"] == 3 and on_["reply"]["errors"] == []
    assert [i["embedding_refresh"] for i in on_["reply"]["ok"]] == ["refreshed"] * 3
    assert on_["store"] == off["store"] and on_["vec"] == off["vec"]
    for n, e in enumerate(entries):
        assert json.loads(query(on_["home"], "SELECT embedding FROM nodes WHERE id = ?", (e["node_id"],))[0][0]) \
            == fake_vector(text_of(on_["home"], e)), n


def test_cell2_the_keywords_are_in_the_text_as_the_stored_json_string(env, monkeypatch):
    """Cell 2. The text each vector is made from is the claim, the summary on a new line, the keywords after a space:
    the same on both arms. Mutant: the list is passed where the stored JSON string is expected (the keywords drop
    out of the text)."""
    entries = good_entries(env, 2)
    off, on_ = both(env, monkeypatch, entries)
    expected = [text_of(on_["home"], e) for e in entries]
    assert on_["embeds"] == expected and off["embeds"] == expected, (on_["embeds"], expected)
    assert all(" ".join(e["recall_keywords"]) in t for e, t in zip(entries, expected))
    assert on_["reply"] == off["reply"] and on_["reply"]["applied"] == 2


# --- cell 3: a lost answer is resent with the same id --------------------------------------------------------------------


def lost(env, owner):
    return lambda rid: env.ec.Unavailable(str(owner.socket_path), 1.0, ["a"], ["h"], request_id=rid, reason="timeout")


def answers(env, mp, *replacements):
    """Every write still reaches the owner and runs. The n-th answer the server gets is `replacements[n]` (a function of
    the request id) instead of the owner's own; a None, and every later answer, is the owner's own. Returns the sends."""
    real, sends = env.ec.write, []

    def patched(method, params, **kw):
        answer = real(method, params, **kw)
        n = len(sends)
        sends.append((method, kw.get("request_id"), params))
        if n < len(replacements) and replacements[n] is not None:
            return replacements[n](kw.get("request_id"))
        return answer

    mp.setattr(env.ec, "write", patched)
    return sends


def test_cell3_a_lost_answer_is_resent_with_the_same_id_and_changes_nothing_more(env, monkeypatch):
    """Cell 3, server part. The owner wrote and the answer was lost: the server sends the SAME request id and params
    again, the owner replays, and the agent sees what a call with no loss shows. Mutant: a new id on the resend (the
    owner would run the write again and leave a second ledger row)."""
    entries = good_entries(env, 2)
    plain = run_arm(env, monkeypatch, entries, "on")
    with on(env) as o:
        env.embedder(monkeypatch)
        sends = answers(env, monkeypatch, None, lost(env, o))
        reply = json.loads(normalised(env.call(TOOL, json.dumps({"summaries": entries})), env.home))
        rows = ledger_rows(env.home, TOOL)
    assert len(sends) == 3, sends
    assert sends[1][1] == sends[2][1] and sends[1][2] == sends[2][2] and sends[0][1] != sends[1][1], sends
    assert reply == plain["reply"] and len(rows) == 2, (reply, rows)


# --- cell 8: the embedder is down (both arms) ------------------------------------------------------------------------


def test_cell8_the_embedder_down_keeps_the_summary_and_the_old_vector_and_sets_the_mark(env, monkeypatch):
    """Cell 8. Summary written, old vector kept, the node's own mark set, `needs_reembed` names it: the same on both
    arms. Mutant: nothing written for an entry whose vector failed."""
    entries = good_entries(env, 2)
    off, on_ = both(env, monkeypatch, entries, prepare=seed_all("o0", "o1"), embedder=-1)
    asked_for(on_, 2)
    assert on_["reply"] == off["reply"] and on_["store"] == off["store"] and on_["vec"] == off["vec"]
    assert on_["reply"]["needs_reembed"] == [e["node_id"] for e in entries]
    assert [i["embedding_refresh"] for i in on_["reply"]["ok"]] == ["pending"] * 2
    for e in entries:
        state = State(on_["home"], e["node_id"])
        assert state.summary == e["recall_summary"] and state.mark is not None
        assert json.loads(state.embedding) == fake_vector("old")


# --- cell 12: metadata that is not an object ---------------------------------------------------------------------------


def listed_metadata(env):
    execute(env.home, "UPDATE nodes SET metadata = ? WHERE id = ?", ("[1, 2]", env.ids["o1"]))


def test_cell12_metadata_that_is_a_list_is_refused_by_name_on_and_replaced_off(env, monkeypatch):
    """Cell 12. ON: that entry is refused by name, the node is unchanged, the others are written. OFF: today's
    replace-and-warn. The first of the changelog's three differences. Mutant: the owner repairs it."""
    entries = good_entries(env, 3)
    off, on_ = both(env, monkeypatch, entries, prepare=listed_metadata)
    bad = entries[1]["node_id"]
    assert off["reply"]["applied"] == 3 and off["reply"]["errors"] == [], off["reply"]
    assert on_["reply"]["applied"] == 2 and "warnings" not in on_["reply"]
    [row] = on_["reply"]["errors"]
    assert row["node_id"] == bad and row["reason"] == "malformed_metadata" and row["error"], row
    assert on_["reply"]["failed"] == 1 and "[1, 2]" not in json.dumps(on_["reply"])
    assert query(on_["home"], "SELECT metadata, recall_summary FROM nodes WHERE id = ?", (bad,)) == [("[1, 2]", None)]
    assert [i["node_id"] for i in on_["reply"]["ok"]] == [entries[0]["node_id"], entries[2]["node_id"]]


# --- cell 13: the same node twice --------------------------------------------------------------------------------------


@pytest.mark.parametrize("second_down", [False, True], ids=["good_then_down", "down_then_good"])
def test_cell13_the_last_entry_of_a_node_wins_for_text_vector_and_needs_reembed(env, monkeypatch, second_down):
    """Cell 13. The same node twice: the row holds the last summary, the vector is of the last text, and
    `needs_reembed` follows the last entry. Mutant: the first vector reused for the second entry."""
    node = env.ids["o0"]
    good, down = entry(node, summary="second summary"), entry(node, summary="DOWN summary")
    entries = [good, down] if second_down else [down, good]
    off, on_ = both(env, monkeypatch, entries, prepare=seed_all("o0"), embedder="selective")
    assert on_["reply"] == off["reply"] and on_["store"] == off["store"] and on_["vec"] == off["vec"]
    reply = on_["reply"]
    assert [i["embedding_refresh"] for i in reply["ok"]] == (["refreshed", "pending"] if second_down
                                                             else ["pending", "refreshed"])
    assert reply["needs_reembed"] == ([node] if second_down else [])
    state = State(on_["home"], node)
    assert state.summary == entries[-1]["recall_summary"]
    if second_down:
        assert json.loads(state.embedding) == fake_vector(text_of(on_["home"], good)) and state.mark is not None
    else:
        assert json.loads(state.embedding) == fake_vector(text_of(on_["home"], good)) and state.mark is None


# --- cell 14: the owner goes away after entry k --------------------------------------------------------------------------


def test_cell14_an_owner_gone_after_entry_k_leaves_k_written_once_and_the_rest_not_attempted(env, monkeypatch):
    """Cell 14. After the second write the owner stops: those two exist once, the other three say `not attempted`,
    nothing is sent for them, and `applied + failed` is the number of entries. Mutant: go on trying."""
    entries = good_entries(env, 5)
    with on(env) as o:
        env.embedder(monkeypatch)
        real, sends = env.ec.write, []

        def stopping(method, params, **kw):
            answer = real(method, params, **kw)
            sends.append(kw.get("request_id"))
            if len(sends) == 2:
                o.stop()
            return answer

        monkeypatch.setattr(env.ec, "write", stopping)
        reply = call(env, entries)
        rows = ledger_rows(env.home, TOOL)
    assert len(sends) == 2 and len(rows) == 2, (sends, rows)
    assert [i["node_id"] for i in reply["ok"]] == [e["node_id"] for e in entries[:2]] and reply["applied"] == 2
    assert reply["failed"] == 3 and reply["applied"] + reply["failed"] == 5, reply
    stopper, *rest = reply["errors"]
    assert stopper["node_id"] == entries[2]["node_id"] and stopper["reason"] == "unavailable", stopper
    assert FLAG_KEY in stopper["error"] and "creates_via_owner" not in stopper["error"], stopper
    assert [r["node_id"] for r in rest] == [e["node_id"] for e in entries[3:]]
    assert all(r["reason"] == "not_attempted" and r["error"].startswith("not attempted") and
               "nothing was sent" in r["error"] for r in rest), rest
    for e in entries[2:]:
        assert State(env.home, e["node_id"]).summary is None


# --- cell 15: the outcome is not known ---------------------------------------------------------------------------------


def test_cell15_an_unknown_outcome_is_said_in_those_words_and_never_not_attempted(env, monkeypatch):
    """Cell 15. Entry 2: the answer is lost and the resend's answer is lost. That entry says the outcome is unknown, the
    entries after it say `not attempted`. Mutant: the two states merged."""
    entries = good_entries(env, 4)
    with on(env) as o:
        env.embedder(monkeypatch)
        sends = answers(env, monkeypatch, None, lost(env, o), lost(env, o))
        reply = call(env, entries)
    assert len(sends) == 3 and sends[1][1] == sends[2][1], sends
    assert [i["node_id"] for i in reply["ok"]] == [entries[0]["node_id"]]
    assert reply["failed"] == 3 and reply["applied"] + reply["failed"] == 4
    unknown, *rest = reply["errors"]
    assert unknown["node_id"] == entries[1]["node_id"] and UNKNOWN_SAID in unknown["error"], unknown
    assert unknown["reason"] == "outcome_unknown" and "not attempted" not in unknown["error"], unknown
    assert [r["reason"] for r in rest] == ["not_attempted"] * 2
    assert State(env.home, entries[1]["node_id"]).summary == entries[1]["recall_summary"]  # it WAS written


# --- cell 18: an extra key and a padded id (both arms) -------------------------------------------------------------------


def test_cell18_an_extra_key_and_a_padded_id_are_answered_the_same_on_both_arms(env, monkeypatch):
    """Cell 18, server part: the extra key is accepted today, so it is not refused here and not sent; the id is sent
    stripped. Mutant: the entry passed through as it is (the owner refuses the extra key)."""
    padded = {**entry(env.ids["o0"]), "node_id": f"  {env.ids['o0']}\n", "extra": f"{PLANT}-extra"}
    off, on_ = both(env, monkeypatch, [padded])
    asked_for(on_, 1)
    assert on_["reply"] == off["reply"] and on_["store"] == off["store"], (on_["reply"], off["reply"])
    assert on_["reply"]["applied"] == 1 and on_["reply"]["ok"][0]["node_id"] == env.ids["o0"]


# --- cell 19: what the server sends ------------------------------------------------------------------------------------


def test_cell19_the_payload_the_server_sends_holds_exactly_the_three_keys(env, monkeypatch):
    """Cell 19. Params are exactly {payload_json, request_id, embedding}; the payload is exactly one entry of the three
    known keys under `summaries`, the id stripped; a fresh request id for each entry and each call; no path, no
    `failures`. Mutant: the entry passed through; the path or the failures sent on; one id for the batch."""
    padded = {**entry(env.ids["o0"]), "node_id": f" {env.ids['o0']} ", "extra": "x"}
    other = entry(env.ids["o1"])
    ids = []
    for _ in range(2):
        with on(env) as o:
            env.embedder(monkeypatch)
            reply = call(env, [padded, other], failures=[{"node_id": "z", "reason": "FAILS-why"}])
            sent = [p for m, p in o.seen if m == TOOL]
        assert reply["applied"] == 2 and len(sent) == 2, reply
        for params, e in zip(sent, (entry(env.ids["o0"]), other)):
            assert set(params) == {"payload_json", "request_id", "embedding"}, sorted(params)
            assert json.loads(params["payload_json"]) == {"summaries": [e]}, params["payload_json"]
            assert set(params["embedding"]) == {"vector", "text_sha256", "epoch"}
            ids.append(params["request_id"])
        assert "FAILS" not in json.dumps(sent)
    assert len(set(ids)) == 4 and all(0 < len(i.encode()) <= 128 for i in ids), ids


# --- cell 22: the order of the errors ------------------------------------------------------------------------------------


def test_cell22_invalid_entries_come_first_in_errors_on_both_arms(env, monkeypatch):
    """Cell 22. A missing node comes before an invalid entry in the call, and still after it in `errors`. Mutant:
    the validation moved inside the loop."""
    entries = [entry("no-such-node"), {"node_id": env.ids["o0"], "recall_summary": "", "recall_keywords": ["a"]},
               entry(env.ids["o1"])]
    off, on_ = both(env, monkeypatch, entries)
    assert on_["reply"] == off["reply"], (on_["reply"], off["reply"])
    assert [r["node_id"] for r in on_["reply"]["errors"]] == [env.ids["o0"], "no-such-node"]
    assert on_["reply"]["applied"] == 1 and on_["reply"]["failed"] == 2
    assert on_["reply"]["errors"][1] == {"node_id": "no-such-node", "error": "node not found"}
    asked_for(on_, 1)


def test_a_missing_and_a_superseded_node_are_todays_words_and_send_no_write(env, monkeypatch):
    """The two answers the server gives itself, from the read: today's words, no `reason` key, no write."""
    entries = [entry("no-such-node"), entry(env.ids["o4"]), entry(env.ids["o0"])]
    off, on_ = both(env, monkeypatch, entries)
    assert on_["reply"] == off["reply"] and on_["reply"]["errors"] == [
        {"node_id": "no-such-node", "error": "node not found"},
        {"node_id": env.ids["o4"], "error": "node is not current (superseded)"}]
    asked_for(on_, 1)


# --- cell 23: the store-wide flag is never touched ----------------------------------------------------------------------


@pytest.mark.parametrize("embedder", [-1, 0], ids=["embedder_down", "embedder_up"])
def test_cell23_the_store_wide_embedding_flag_is_never_changed(env, monkeypatch, embedder):
    """Cell 23. A leftover flag from an earlier create stays exactly as it was, with the embedder down and with it up:
    both arms. Mutant: the create's store function used for the vector (it sets or clears the flag)."""
    def prepare(env_):
        leftover_flag(env_.home, "write-embed-failed: left over", all_embedded=embedder == 0)

    entries = good_entries(env, 2)
    off, on_ = both(env, monkeypatch, entries, prepare=prepare, embedder=embedder)
    asked_for(on_, 2)
    assert on_["flag"] == off["flag"] and on_["flag"][0][2] == "write-embed-failed: left over", on_["flag"]
    assert on_["store"] == off["store"]


# --- cell 24: the remedy names this tool's flag -----------------------------------------------------------------------


NOT_SERVED = ["unknown_operation", "create_guard_unavailable", "vec_unavailable", "vector_index_unavailable"]


@pytest.mark.parametrize("reason", NOT_SERVED)
def test_cell24_every_remedy_names_the_summaries_flag_never_the_creates_flag(env, monkeypatch, reason):
    """Cell 24, server part. The owner cannot serve this tool here: the entry that stopped the loop says so, names
    `summaries_via_owner` and never `creates_via_owner`. Mutant: today's fixed text, which names the create flag."""
    entries = good_entries(env, 2)
    with on(env):
        env.embedder(monkeypatch)
        answers_ = {"n": 0}

        def refusing(method, params, **kw):
            answers_["n"] += 1
            return env.ec.Rejected(reason, "the cell says no", "none", request_id=kw.get("request_id"))

        monkeypatch.setattr(env.ec, "write", refusing)
        reply = call(env, entries)
    assert answers_["n"] == 1 and reply["applied"] == 0 and reply["failed"] == 2, reply
    stopper, rest = reply["errors"]
    assert stopper["reason"] == reason and FLAG_KEY in stopper["error"], stopper
    assert "creates_via_owner" not in json.dumps(reply) and "updates_via_owner" not in json.dumps(reply)
    assert rest["reason"] == "not_attempted"


# --- cell 27: one revive for a batch --------------------------------------------------------------------------------------


def test_cell27_twenty_entries_with_a_dead_embedder_make_one_revive(env, monkeypatch):
    """Cell 27. The cooldown keeps a dead embedder to one revive for the whole batch; with OFF there is none. Mutant:
    a revive for every entry."""
    current = [f"o{n}" for n in range(8) if n != 4]  # o4 is not current in every arm
    entries = [entry(env.ids[current[i % 7]], summary=f"{SUMMARY} {i}") for i in range(20)]
    off, on_ = both(env, monkeypatch, entries, embedder=-1)
    assert on_["revives"] == 1 and off["revives"] == 0, (on_["revives"], off["revives"])
    assert on_["reply"]["applied"] == 20 and {i["embedding_refresh_reason"] for i in on_["reply"]["ok"]} == {"embed"}
    assert on_["reply"] == off["reply"]
    asked_for(on_, 20)


# --- cell 28: a summary that cannot be stored ----------------------------------------------------------------------------


def test_cell28_a_lone_surrogate_costs_its_own_entry_and_not_the_batch(env, monkeypatch):
    """Cell 28. The middle of three summaries cannot be stored as UTF-8: the other two are written on both arms, and
    that node is unchanged. Mutant: that entry ends the batch."""
    entries = good_entries(env, 3)
    raw = json.dumps({"summaries": entries}).replace(entries[1]["recall_summary"], "bad \\ud800 summary")
    assert "\\ud800" in raw
    off, on_ = both(env, monkeypatch, None, raw=raw, prepare=seed_all("o0", "o1", "o2"))
    bad = entries[1]["node_id"]
    for run in (off, on_):
        assert [i["node_id"] for i in run["reply"]["ok"]] == [entries[0]["node_id"], entries[2]["node_id"]], run["reply"]
        assert [r["node_id"] for r in run["reply"]["errors"]] == [bad] and run["reply"]["failed"] == 1
        assert State(run["home"], bad).summary is None
    assert on_["store"] == off["store"] and on_["vec"] == off["vec"]
    assert on_["reply"]["errors"][0]["reason"] == "invalid_entry"
    asked_for(on_, 3)


# --- the three differences from OFF, each as it will be written in the changelog ---------------------------------------


def test_diff2_a_vector_of_another_dimension_refuses_the_entry_on_and_marks_it_pending_off(env, monkeypatch):
    """The second difference. A model that gives vectors of another dimension: ON refuses that entry whole (nothing
    sent, nothing written); OFF writes the summary and marks the vector pending."""
    def short(text):
        return fake_vector(text)[:-1]

    entries = good_entries(env, 2)

    def factory(env_, m):
        fake = FakeEmbedder(vector=short)
        m.setattr(env_.core, "_embedder", fake)
        return fake

    def arm(which):
        with monkeypatch.context() as m:
            if which == "off":
                env.arm()
                env.set_flag(ABSENT, key=FLAG_KEY)
                owner = contextlib.nullcontext(None)
            else:
                owner = on(env)
            with owner as o:
                factory(env, m)
                return json.loads(env.call(TOOL, json.dumps({"summaries": entries}))), env.home, o and list(o.seen)

    off, off_home, _ = arm("off")
    on_, on_home, seen = arm("on")
    assert [i["embedding_refresh"] for i in off["ok"]] == ["pending", "pending"] and off["failed"] == 0, off
    assert on_["applied"] == 0 and on_["failed"] == 2, on_
    assert [r["reason"] for r in on_["errors"]] == ["bad_dimension", "bad_dimension"], on_
    assert [m for m, _ in seen].count(TOOL) == 0 and all(State(on_home, e["node_id"]).summary is None for e in entries)
    assert all(State(off_home, e["node_id"]).summary == e["recall_summary"] for e in entries)


def test_diff3_a_dead_embedder_may_be_revived_on_so_refreshed_stands_where_off_says_pending(env, monkeypatch):
    """The third difference. The embedder fails once and then works: ON revives it in the server before the write and
    gets `refreshed`; OFF has no revive inside the write and says `pending`."""
    entries = good_entries(env, 1)
    off, on_ = both(env, monkeypatch, entries, embedder=1)
    assert [i["embedding_refresh"] for i in off["reply"]["ok"]] == ["pending"] and off["revives"] == 0
    assert [i["embedding_refresh"] for i in on_["reply"]["ok"]] == ["refreshed"] and on_["revives"] == 1
    assert on_["reply"]["needs_reembed"] == [] and off["reply"]["needs_reembed"] == [entries[0]["node_id"]]


# --- the reply: the banner is attached once ------------------------------------------------------------------------------


def test_the_degraded_store_banner_is_attached_once_to_the_whole_reply(env, monkeypatch):
    """Every owner answer says the banner may be attached; the reply of the tool carries it once."""
    monkeypatch.setattr(env.srv, "_walguard_degraded_banner", lambda: "BANNER-TEXT")
    with on(env):
        env.embedder(monkeypatch)
        text = env.call(TOOL, json.dumps({"summaries": good_entries(env, 3)}))
    assert text.count("BANNER-TEXT") == 1 and json.loads(text)["_walguard_warning"] == "BANNER-TEXT"
    assert json.loads(text)["applied"] == 3


# --- S1: every row of the outcome table ---------------------------------------------------------------------------------


def ack(params, refresh="refreshed", reason=None, **over) -> dict:
    nid = json.loads(params["payload_json"])["summaries"][0]["node_id"]
    body = {"status": "ok", "node_id": nid, "embedding_refresh": refresh}
    if reason:
        body["embedding_refresh_reason"] = reason
    return {"reply": json.dumps(body), "banner": True, "duplicate": False, "verdict": "durable", **over}


class Wire:
    """Stands in for the client's write (and, where asked, for one ping): every send is recorded, and each is answered
    from its node's script, or well. A script item is a function of (client, request id, params), an exception to raise,
    or an answer."""

    def __init__(self, env, mp, scripts=None, ping_at=None, ping=None):
        self.env, self.sends, self.pings = env, [], 0
        self.scripts = {k: list(v) for k, v in (scripts or {}).items()}
        self.ping_at, self.ping = ping_at, ping
        real_read, ec = env.ec.read, env.ec

        def write(method, params, **kw):
            nid = json.loads(params["payload_json"])["summaries"][0]["node_id"]
            self.sends.append((nid, kw.get("request_id"), params))
            script = self.scripts.get(nid)
            item = script.pop(0) if script else None
            rid = kw.get("request_id")
            if item is None:
                return ec.Ok(ack(params), rid)
            if isinstance(item, BaseException):
                raise item
            return item(ec, rid, params) if callable(item) else item

        def read(method, params, **kw):
            if method == "ping":
                self.pings += 1
                if self.pings == self.ping_at:
                    if isinstance(self.ping, BaseException):
                        raise self.ping
                    return self.ping(ec) if callable(self.ping) else self.ping
            return real_read(method, params, **kw)

        mp.setattr(ec, "write", write)
        mp.setattr(ec, "read", read)

    def sent_to(self, node):
        return [s for s in self.sends if s[0] == node]


def timeout(reason="timeout"):
    return lambda ec, rid, p: ec.Unavailable("/x", 1.0, ["a"], ["h"], request_id=rid, reason=reason)


def refuse(reason, commit=None):
    return lambda ec, rid, p: ec.Rejected(reason, "the cell's detail", "the cell's remedy", request_id=rid, commit=commit)


def ok_with(**over):
    return lambda ec, rid, p: ec.Ok(ack(p, **over), rid)


def ok_without_a_verdict(ec, rid, p):
    return ec.Ok({k: v for k, v in ack(p).items() if k != "verdict"}, rid)


def ok_raw(result):
    return lambda ec, rid, p: ec.Ok(result, rid)


def elsewhere(ec):
    return ec.Ok({"contract_version": ec.CONTRACT_VERSION, "store_path": "/elsewhere/knowledge.db"}, None)


def ping_unavailable(ec):
    return ec.Unavailable("/x", 1.0, ["a"], ["h"], reason="timeout")


def ping_rejected(ec):
    return ec.Rejected("contract_version", "the cell's detail", "the cell's remedy")


ENTRY_REASONS = sorted(BODY_REASONS)
REFUSED_REASONS = ENTRY_REASONS + ["busy", "bad_dimension", "non_finite", "unusable_norm", "tool_body_rolled_back",
                                   "request_too_large", "request_not_serializable"]

#: name -> (script for entry 2's sends, ping answer or None, word, reason, sends to entry 2, goes on after it).
#: `reason` is what `outcome["reason"]` holds: the closed reason the loop prints, or None.
ROWS = {
    "written": ([], None, "written", None, 1, True),
    "written_after_a_lost_answer": ([timeout()], None, "written", None, 2, True),
    "unverified_not_read_back": ([ok_with(verdict="indeterminate")], None, "unverified", None, 1, True),
    "unverified_not_durable": ([ok_with(verdict="not_durable")], None, "unverified", None, 1, True),
    "unverified_verdict_key_missing": ([ok_without_a_verdict], None, "unverified", None, 1, True),
    "unverified_rejected_after_commit": ([refuse("readback_mismatch", "committed_unverified")], None,
                                         "unverified", None, 1, True),
    "unverified_committed_rejection": ([refuse("committed_reply_unbuildable", "committed")], None,
                                       "unverified", None, 1, True),
    "unverified_lost_then_unverified": ([timeout(), refuse("readback_mismatch", "committed_unverified")], None,
                                        "unverified", None, 2, True),
    "unverified_ok_without_a_reply": ([ok_raw({})], None, "unverified", None, 1, True),
    "unverified_ok_not_a_dict": ([ok_raw("fine")], None, "unverified", None, 1, True),
    **{f"refused_{r}": ([refuse(r)], None, "refused", r, 1, True) for r in REFUSED_REASONS},
    # the body's own refusal: nothing was written. The loop has no words for it, so it stops, and never says committed
    "refused_null_verdict": ([ok_with(verdict=None)], None, "refused", None, 1, False),
    "unavailable_down": ([timeout("down")], None, "unavailable", None, 1, False),
    # reasons the client gives before it has sent a byte; the last two when the owner takes no new connection
    **{f"unavailable_{r}": ([timeout(r)], None, "unavailable", None, 1, False)
       for r in ("permission", "path_too_long", "local", "busy", "busy_or_stuck")},
    "unavailable_ping_gone": ([], ping_unavailable, "unavailable", None, 0, False),
    "unavailable_ping_raises": ([], RuntimeError("cell"), "unavailable", None, 0, False),
    "unavailable_ping_refused": ([], ping_rejected, "unavailable", None, 0, False),
    "not_served_another_store": ([], elsewhere, "not_served", "owner_store_mismatch", 0, False),
    **{f"not_served_{r}": ([refuse(r)], None, "not_served", r, 1, False) for r in NOT_SERVED},
    "unknown_both_sends_lost": ([timeout(), timeout()], None, "unknown", None, 2, False),
    "unknown_resend_null_verdict": ([timeout(), ok_with(verdict=None)], None, "unknown", None, 2, False),
    "unknown_resend_refused": ([timeout(), refuse("busy")], None, "unknown", None, 2, False),
    "unknown_resend_owner_busy": ([timeout(), timeout("busy")], None, "unknown", None, 2, False),
    "unknown_resend_too_large": ([timeout(), refuse("request_too_large")], None, "unknown", None, 2, False),
    "unknown_resend_owner_gone": ([timeout(), timeout("down")], None, "unknown", None, 2, False),
    "unknown_protocol": ([timeout("protocol"), timeout("protocol")], None, "unknown", None, 2, False),
    "unknown_internal_error": ([refuse("internal_error")], None, "unknown", None, 1, False),
    "unknown_client_internal": ([timeout("internal")], None, "unknown", None, 1, False),
    "unknown_unusable_answer": ([object()], None, "unknown", None, 1, False),
    "unknown_client_raised_after_send": ([RuntimeError("cell")], None, "unknown", None, 1, False),
    "unknown_commit_indeterminate": ([refuse("deadline_exceeded", "indeterminate")], None, "unknown", None, 1, False),
    "unknown_a_reason_nobody_placed": ([refuse("a_reason_nobody_placed")], None, "unknown", None, 1, False),
    "unknown_request_id_reused": ([refuse("request_id_reused")], None, "unknown", None, 1, False),
}
ROW_IDS = sorted(ROWS)


def three(env) -> list:
    return [entry(env.ids[f"o{i}"], summary=f"{SUMMARY} {i}", keywords=[f"kw-a{i}", f"kw-b{i}", f"kw-c{i}"])
            for i in range(3)]


@pytest.mark.parametrize("name", ROW_IDS)
def test_s1_the_function_sets_the_word_of_its_row_and_nothing_else_changes(env, monkeypatch, name):
    """S1, the function. One write through `_tool_write_via_owner` with a stub client: the closed word, the closed
    reason, and the number of sends. Mutant: a row's word changed (see the table)."""
    script, ping, word, reason, sends, _goes_on = ROWS[name]
    e = three(env)[1]
    payload = json.dumps({"summaries": [e]})
    with on(env):
        wire = Wire(env, monkeypatch, {e["node_id"]: script}, ping_at=1 if ping is not None else None, ping=ping)
        outcome, acks = {}, []
        text = env.srv._tool_write_via_owner(TOOL, payload, acks, outcome, {"skipped": True})
    assert isinstance(text, str)
    assert outcome.get("word") == word and outcome.get("reason") == reason, (outcome, word, reason)
    assert len(wire.sends) == sends, wire.sends
    if name.startswith("written"):
        assert len(acks) == 1 and acks[0][1] == (name == "written_after_a_lost_answer"), acks
    elif name in ("refused_null_verdict", "unknown_resend_null_verdict"):  # the owner answered ok
        assert len(acks) == 1, acks
    elif word in ("refused", "unavailable", "not_served", "unknown"):
        assert acks == [], acks


@pytest.mark.parametrize("name", ROW_IDS)
def test_s1_the_loop_prints_the_rows_error_and_goes_on_or_stops(env, monkeypatch, name):
    """S1, the loop. Three entries, the middle one scripted: its error, whether the third is sent, how many writes were
    sent, and `applied + failed` is three. Mutant: a stop that goes on, or a go-on that stops."""
    script, ping, word, reason, sends, goes_on = ROWS[name]
    entries = three(env)
    with on(env):
        env.embedder(monkeypatch)
        # the loop pings once before its first request, then once for each write
        wire = Wire(env, monkeypatch, {entries[1]["node_id"]: script}, ping_at=3 if ping is not None else None,
                    ping=ping)
        reply = call(env, entries)
    first, second, third = (e["node_id"] for e in entries)
    assert reply["applied"] + reply["failed"] == 3, reply
    assert len(wire.sent_to(second)) == sends and len(wire.sent_to(first)) == 1
    assert len(wire.sent_to(third)) == (1 if goes_on else 0), wire.sends
    errors = {r["node_id"]: r for r in reply["errors"]}
    ok_ids = [i["node_id"] for i in reply["ok"]]
    assert first in ok_ids and first not in errors
    if word == "written":
        assert ok_ids == [first, second, third] and reply["errors"] == []
        return
    assert second not in ok_ids
    row = errors[second]
    if reason in ("not_found", "not_current"):  # today's words, and no `reason` key
        assert row == {"node_id": second, "error": "node not found" if reason == "not_found"
                       else "node is not current (superseded)"}, row
        assert third in ok_ids
        return
    assert set(row) == {"node_id", "error", "reason"} and row["error"], row
    if word == "refused" and reason:
        assert row["reason"] == reason and third in ok_ids and third not in errors
    elif word == "unverified":
        assert row["reason"] == "unverified" and "not confirmed" in row["error"] and "committed" in row["error"]
        assert third in ok_ids and reply["needs_reembed"] == [second]
    else:
        assert third not in ok_ids and errors[third]["reason"] == "not_attempted"
        assert errors[third]["error"].startswith("not attempted") and "nothing was sent" in errors[third]["error"]
        said_unknown = word in ("unknown", "refused")  # a refusal with no reason has no words of its own here
        assert UNKNOWN_SAID in row["error"] if said_unknown else FLAG_KEY in row["error"]
        if said_unknown:
            assert row["reason"] == "outcome_unknown" and "not attempted" not in row["error"]
        elif word == "not_served":
            assert row["reason"] == reason
        else:
            assert row["reason"] == "unavailable"
    assert "creates_via_owner" not in json.dumps(reply)


def test_s1_an_ok_whose_reply_cannot_be_read_is_unverified_in_the_loop(env, monkeypatch):
    """The function says `written` for an ok with a reply string; a reply that is no usable item is committed without a
    usable reply, so the loop puts it with the unverified ones and never into `ok`."""
    entries = three(env)
    for bad in ("not json", json.dumps([1]), json.dumps({"status": "ok"}),
                json.dumps({"status": "ok", "embedding_refresh": "sideways"})):
        with on(env):
            env.embedder(monkeypatch)
            Wire(env, monkeypatch, {entries[1]["node_id"]: [ok_raw({"reply": bad, "verdict": "durable"})]})
            reply = call(env, entries)
        assert [r["reason"] for r in reply["errors"]] == ["unverified"], (bad, reply)
        assert reply["needs_reembed"] == [entries[1]["node_id"]] and reply["applied"] == 2, reply


def test_s1_a_client_that_raises_before_the_send_stops_with_nothing_sent(env, monkeypatch):
    """The loop's own part: the client's ping raises before anything is sent. Nothing is written, every entry is told so."""
    entries = three(env)
    with on(env):
        env.embedder(monkeypatch)
        wire = Wire(env, monkeypatch, ping_at=1, ping=RuntimeError("cell"))
        reply = call(env, entries)
    assert wire.sends == [] and reply["applied"] == 0 and reply["failed"] == 3
    assert [r["reason"] for r in reply["errors"]] == ["unavailable", "not_attempted", "not_attempted"], reply


def test_s1_a_client_that_raises_after_the_send_is_an_unknown_outcome(env, monkeypatch):
    """The write call raises once it is sent: the loop says the outcome is unknown and stops."""
    entries = three(env)
    with on(env):
        env.embedder(monkeypatch)
        wire = Wire(env, monkeypatch, {entries[0]["node_id"]: [RuntimeError("cell")]})
        reply = call(env, entries)
    assert len(wire.sends) == 1 and reply["applied"] == 0 and reply["failed"] == 3
    assert reply["errors"][0]["reason"] == "outcome_unknown" and UNKNOWN_SAID in reply["errors"][0]["error"]
    assert [r["reason"] for r in reply["errors"][1:]] == ["not_attempted"] * 2


def test_s1_a_reply_that_cannot_be_built_after_the_owners_ok_is_an_unknown_outcome(env, monkeypatch):
    """The owner committed entry 2 and building the reply raises. The loop holds no reply, so it says the outcome is
    unknown and stops; the row shows the write did land. Mutant: the word noted before the reply is built, which
    calls the entry written."""
    entries = three(env)
    real = env.srv._tool_write_reply

    def reply_of(tool, payload_json, result):
        if json.loads(payload_json)["summaries"][0]["node_id"] == entries[1]["node_id"]:
            raise RuntimeError("cell")
        return real(tool, payload_json, result)

    with on(env):
        env.embedder(monkeypatch)
        monkeypatch.setattr(env.srv, "_tool_write_reply", reply_of)
        reply = call(env, entries)
    assert [i["node_id"] for i in reply["ok"]] == [entries[0]["node_id"]], reply
    unknown, rest = reply["errors"]
    assert unknown["node_id"] == entries[1]["node_id"] and unknown["reason"] == "outcome_unknown", unknown
    assert UNKNOWN_SAID in unknown["error"] and rest["reason"] == "not_attempted", reply
    assert State(env.home, entries[1]["node_id"]).summary == entries[1]["recall_summary"]  # it WAS written
    assert State(env.home, entries[2]["node_id"]).summary != entries[2]["recall_summary"]


def test_s1_the_function_places_a_client_that_raises_by_whether_it_had_sent(env, monkeypatch):
    """The function, not the loop: a client that raises before anything is sent is `unavailable`; one that raises once
    the request is sent is `unknown`. Mutant: either word for both."""
    e = three(env)[1]
    payload = json.dumps({"summaries": [e]})
    with on(env):
        with monkeypatch.context() as mp:
            def raising(*a, **k):
                raise RuntimeError("cell")

            mp.setattr(env.ec, "socket_path_for_home", raising)
            before = {}
            env.srv._tool_write_via_owner(TOOL, payload, [], before, {"skipped": True})
        with monkeypatch.context() as mp:
            Wire(env, mp, {e["node_id"]: [RuntimeError("cell")]})
            after = {}
            env.srv._tool_write_via_owner(TOOL, payload, [], after, {"skipped": True})
    assert before == {"word": "unavailable", "reason": None} and after == {"word": "unknown", "reason": None}, (before, after)


@pytest.mark.parametrize("answer,reason", [("down", "unavailable"), ("unregistered_template", "unregistered_template"),
                                           ("unknown_operation", "unknown_operation")])
def test_s1_a_read_that_cannot_be_answered_stops_before_any_write(env, monkeypatch, answer, reason):
    """The chunk's read fails: nothing is written, the first entry of the chunk says why and the rest are not attempted;
    a read the owner does not know is `not_served`. Mutant: the read's failure reads as 'node not found'."""
    entries = three(env)
    with on(env):
        env.embedder(monkeypatch)
        real = env.ec.read
        reads = []

        def read(method, params, **kw):
            if method == "read":
                reads.append(1)
                if answer == "down":
                    return env.ec.Unavailable("/x", 1.0, ["a"], ["h"], reason="down")
                return env.ec.Rejected(answer, "the cell", "none")
            return real(method, params, **kw)

        monkeypatch.setattr(env.ec, "read", read)
        sends = []
        monkeypatch.setattr(env.ec, "write", lambda *a, **k: sends.append(1))
        reply = call(env, entries)
    assert reads == [1] and sends == [] and reply["applied"] == 0 and reply["failed"] == 3, (reads, reply)
    assert [r["reason"] for r in reply["errors"]] == [reason, "not_attempted", "not_attempted"], reply
    assert FLAG_KEY in reply["errors"][0]["error"] and "not found" not in json.dumps(reply)


# --- S2: an unverified entry is never sent again -----------------------------------------------------------------------


def test_s2_an_unverified_entry_is_not_sent_again_the_next_one_runs_and_its_node_needs_reembed(env, monkeypatch):
    """S2, with the real owner: the read-back of the second write comes back `indeterminate`. That entry says it is
    committed and not confirmed, is sent once, the third runs, and the node is in `needs_reembed`. Mutant: sent
    again under a new id; the node left out of `needs_reembed`."""
    entries = three(env)
    verdicts = iter(["durable", "indeterminate", "durable"])
    with on(env) as o:
        env.embedder(monkeypatch)
        monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_verdict", lambda self, *a, **k: next(verdicts))
        sends = answers(env, monkeypatch)
        reply = call(env, entries)
        rows = ledger_rows(env.home, TOOL)
    second = entries[1]["node_id"]
    assert len(sends) == 3 and len(rows) == 3, (len(sends), len(rows))
    assert [i["node_id"] for i in reply["ok"]] == [entries[0]["node_id"], entries[2]["node_id"]]
    [row] = reply["errors"]
    assert row["node_id"] == second and row["reason"] == "unverified" and "not confirmed" in row["error"], row
    assert reply["needs_reembed"] == [second] and reply["applied"] + reply["failed"] == 3
    assert State(env.home, second).summary == entries[1]["recall_summary"]


def test_s2_a_later_good_write_of_the_same_node_decides_needs_reembed(env, monkeypatch):
    """The last WRITTEN entry of a node decides; an unverified one after it puts the node in."""
    node = env.ids["o0"]
    first, second = entry(node, summary="first"), entry(node, summary="second")
    for order, verdicts, expected in (([first, second], ["indeterminate", "durable"], []),
                                      ([first, second], ["durable", "indeterminate"], [node])):
        v = iter(verdicts)
        with on(env):
            env.embedder(monkeypatch)
            monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_verdict", lambda self, *a, **k: next(v))
            reply = call(env, order)
        assert reply["needs_reembed"] == expected, (verdicts, reply)


# --- S3: no store is opened by this process ---------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["good", "embedder_down", "refused_and_missing", "owner_gone"])
def test_s3_the_server_opens_the_store_zero_times_with_the_flag_on(env, monkeypatch, kind):
    """S3. Counted with the flag ON: the read, the text, the vector, the failure and the stop included. The same call
    with the flag OFF does open it (the spy can see). Mutant: the rows read from the store; the vector computed with
    today's wrapper on this process's own connection."""
    entries = good_entries(env, 3)
    if kind == "refused_and_missing":
        entries = [entry("no-such-node"), entry(env.ids["o4"]), *entries[:1]]
    env.arm()
    env.set_flag(ABSENT, key=FLAG_KEY)
    env.embedder(monkeypatch)
    env.call(TOOL, json.dumps({"summaries": entries}))  # the one-time bootstrap, outside the count
    spy = OpenSpy(env, monkeypatch)
    env.call(TOOL, json.dumps({"summaries": entries}))
    assert spy.records, "the spy cannot see a flag-OFF open"
    with on(env) as o:
        env.embedder(monkeypatch, fail=-1 if kind == "embedder_down" else 0)
        if kind == "owner_gone":
            o.stop()
        spy.records.clear()
        reply = call(env, entries)
    assert spy.records == [], spy.records
    assert reply["applied"] + reply["failed"] == 3


# --- S4: an owner of another store gets nothing -----------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["another_store", "unnamed"])
def test_s4_an_owner_of_another_store_is_sent_no_read_and_no_write(env, monkeypatch, kind):
    """S4. Its identity is asked first; if it is not this store's, nothing else is sent: the read must not come from
    another store either. Mutant: the read sent before the identity is checked."""
    env.arm()
    env.set_flag(True, key=FLAG_KEY)
    env.embedder(monkeypatch)
    ping = {"contract_version": env.ec.CONTRACT_VERSION}
    if kind == "another_store":
        ping["store_path"] = str(env.base / "elsewhere" / "knowledge.db")
    owner = FakeOwner(env, ping)
    try:
        reply = call(env, three(env))
    finally:
        owner.close()
    assert owner.methods() == ["ping"], owner.methods()
    assert reply["applied"] == 0 and reply["failed"] == 3, reply
    assert [r["reason"] for r in reply["errors"]] == ["owner_store_mismatch", "not_attempted", "not_attempted"]
    assert FLAG_KEY in reply["errors"][0]["error"]


# --- S5: the read, in chunks of at most 50 distinct ids -----------------------------------------------------------------------


def reads(o) -> list:
    return [json.loads(p["args"][0]) for m, p in o.seen if m == "read"]


def test_s5_fifty_one_distinct_ids_make_two_reads_of_fifty_and_one(env, monkeypatch):
    """S5. Mutant: one read of all; chunks of 25."""
    entries = [entry(f"no-such-{n:02d}") for n in range(51)]
    with on(env) as o:
        env.embedder(monkeypatch)
        reply = call(env, entries)
    assert [len(r) for r in reads(o)] == [50, 1], [len(r) for r in reads(o)]
    assert reply["failed"] == 51 and reply["applied"] == 0 and TOOL not in served(o)


def test_s5_an_id_twice_in_a_chunk_is_asked_once_and_chunks_count_distinct_ids(env, monkeypatch):
    """S5. Sixty entries over thirty ids make ONE read of thirty. Mutant: no de-duplication; chunks counted in entries."""
    ids = [f"no-such-{n:02d}" for n in range(30)]
    with on(env) as o:
        env.embedder(monkeypatch)
        call(env, [entry(i) for i in ids * 2])
        first = reads(o)
    assert [sorted(r) for r in first] == [sorted(ids)], [len(r) for r in first]
    assert len(set(first[0])) == len(first[0])
    with on(env) as o:
        env.embedder(monkeypatch)
        call(env, [entry(i) for i in ids[:2]] * 3)
    assert reads(o) == [ids[:2]], reads(o)


def test_s5_the_read_is_asked_just_before_its_chunk_and_the_same_node_is_read_again_only_in_a_later_chunk(env, monkeypatch):
    """The read of chunk two comes after the writes of chunk one. Mutant: every chunk read up front."""
    real_ids = nodes(env)
    entries = [entry(real_ids[0])] + [entry(f"no-such-{n:02d}") for n in range(49)] + [entry(real_ids[1])]
    with on(env) as o:
        env.embedder(monkeypatch)
        reply = call(env, entries)
    order = [m for m, _ in o.seen]
    assert [len(r) for r in reads(o)] == [50, 1] and reply["applied"] == 2, reply
    assert order.index(TOOL) < len(order) - 1 - order[::-1].index("read"), order


# --- S6: every return path of the function sets the word ------------------------------------------------------------------------


def test_s6_every_return_of_the_write_transport_goes_through_the_one_setter(env):
    """S6, by the source. Every `return` in `_tool_write_via_owner` is `return _done(outcome, <word>, ...)`: the word is
    a closed one or a call of a placing function, and the setter is the only way out. A new return that skips it, or a
    word outside the closed set, turns this red. Mutant: one return made bare."""
    src = textwrap.dedent(inspect.getsource(env.srv._tool_write_via_owner))
    tree = ast.parse(src)
    func = tree.body[0]
    assert [a.arg for a in func.args.args][:3] == ["tool", "payload_json", "acks"] and "outcome" in [
        a.arg for a in func.args.args]
    returns = [n for n in ast.walk(func) if isinstance(n, ast.Return)]
    assert len(returns) >= 12, len(returns)
    placers = {"_place_rejected", "_place_unavailable", "_place_ok", "_place_raised"}
    for r in returns:
        v = r.value
        assert isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id == "_done", ast.dump(r)[:200]
        assert isinstance(v.args[0], ast.Name) and v.args[0].id == "outcome", ast.dump(r)[:200]
        word = v.args[1]
        if isinstance(word, ast.Constant):
            assert word.value in WORDS, word.value
        else:
            assert isinstance(word, ast.Call) and word.func.id in placers, ast.dump(word)[:200]
    # a word is never set twice: the setter replaces, it does not add
    done = env.srv._done
    box = {}
    done(box, "refused", "t", "busy")
    done(box, "written", "t")
    assert box == {"word": "written", "reason": None}


def test_s6_the_placing_functions_only_ever_give_a_closed_word(env):
    """The placing functions over every kind of answer, and the reasons they place."""
    ec, srv = env.ec, env.srv
    answers_ = [ec.Ok(ack({"payload_json": json.dumps({"summaries": [{"node_id": "x"}]})}), "r"), ec.Ok({}, "r"),
                ec.Ok(None, "r"), object(), None]
    for sent in (True, False):
        for resent in (True, False):
            for a in answers_:
                word, _reason = srv._place_ok(a, resent) if isinstance(a, ec.Ok) else ("unknown", None)
                assert word in WORDS
            for reason in ("down", "timeout", "protocol", "internal", "permission", "weird"):
                assert srv._place_unavailable(ec.Unavailable("/x", 1.0, ["a"], ["h"], reason=reason), sent,
                                              resent)[0] in WORDS
            for reason in REFUSED_REASONS + NOT_SERVED + ["weird", "internal_error", "request_id_reused", ""]:
                for commit in (None, "committed", "committed_unverified", "indeterminate", "weird"):
                    got = srv._place_rejected(ec.Rejected(reason, "d", "r", commit=commit), sent, resent)
                    assert got[0] in WORDS and (got[0] != "written"), (reason, commit, got)


# --- S7: no text of an entry in any error, log line or ledger row -----------------------------------------------------------------


@pytest.mark.parametrize("kind", ["good", "refused", "unverified", "unknown", "unavailable", "embedder_down"])
def test_s7_an_entry_text_is_in_no_error_no_log_line_and_no_ledger_row(env, monkeypatch, caplog, capsys, kind):
    """S7. A plant in the summary and in the keywords, sent so that each kind of outcome happens. Nowhere in the reply
    (the errors included), the ledger, the log or stderr. Mutant: the summary in a stopper's error; an exception's text
    in a row."""
    plant = f"{PLANT}-secret-words"
    entries = [entry(env.ids[f"o{i}"], summary=f"{plant} {i}", keywords=[f"{plant}-a", f"{plant}-b", f"{plant}-c"])
               for i in range(3)]
    caplog.set_level(logging.DEBUG)
    with on(env) as o:
        env.embedder(monkeypatch, fail=-1 if kind == "embedder_down" else 0)
        if kind == "refused":
            listed_metadata(env)
            execute(env.home, "UPDATE nodes SET metadata = ? WHERE id = ?", ("[1]", entries[0]["node_id"]))
        if kind == "unverified":
            monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_verdict", lambda self, *a, **k: "indeterminate")
        if kind == "unknown":
            answers(env, monkeypatch, None, lost(env, o), lost(env, o))
        if kind == "unavailable":
            real = env.ec.write

            def die(method, params, **kw):
                o.stop()
                return real(method, params, **kw)

            monkeypatch.setattr(env.ec, "write", die)
        reply = env.call(TOOL, json.dumps({"summaries": entries}))
        rows = ledger_rows(env.home, TOOL)
    out = capsys.readouterr()
    for place, text in (("reply", reply), ("ledger", json.dumps(rows, default=str)), ("log", caplog.text),
                        ("stderr", out.err), ("stdout", out.out)):
        assert plant not in text, place
    assert json.loads(reply)["applied"] + json.loads(reply)["failed"] == 3
    if kind in ("good", "embedder_down", "unverified", "unknown"):
        assert len(rows) >= 1


# --- the surviving mutant: the dispatch of the vector block ------------------------------------------------------------------------


def test_the_write_carries_the_vector_block_because_the_op_is_a_vector_op(env, monkeypatch):
    """Every request to the owner carries `embedding`, which the owner refuses the call without. Mutant: the dispatch in
    `_tool_write_via_owner` asks `CREATE_WRITE_OPS` where it asks `VECTOR_WRITE_OPS` (this op is no create)."""
    with on(env) as o:
        env.embedder(monkeypatch)
        reply = call(env, good_entries(env, 2))
        sent = [p for m, p in o.seen if m == TOOL]
    assert reply["applied"] == 2 and reply["errors"] == [], reply
    assert all("embedding" in p for p in sent) and len(sent) == 2


# --- S8: the replies of the other owner tools are not touched ------------------------------------------------------------------------


def test_s8_the_other_tools_get_the_text_they_always_got_with_or_without_an_outcome(env, monkeypatch):
    """`_tool_write_via_owner` called as the other tools call it, and called with an `outcome`, returns the same text for
    every kind of answer: the word is a side channel. Mutant: the word changes the text."""
    env.arm()
    env.set_flag(True, key="updates_via_owner")
    payload = json.dumps({"source_id": env.ids["o0"], "target_id": env.ids["o1"], "relation": "supports"})
    ec = env.ec
    answers_ = {
        "ok": lambda rid: ec.Ok({"reply": json.dumps({"status": "ok"}), "banner": True, "duplicate": False,
                                 "verdict": "durable"}, rid),
        "not_durable": lambda rid: ec.Ok({"reply": json.dumps({"status": "ok"}), "banner": True, "duplicate": False,
                                          "verdict": "not_durable"}, rid),
        "down": lambda rid: ec.Unavailable("/x", 1.0, ["a"], ["h"], request_id=rid, reason="down"),
        "refused": lambda rid: ec.Rejected("busy", "the cell", "none", request_id=rid),
        "unknown": lambda rid: ec.Rejected("internal_error", "the cell", "none", request_id=rid),
        "unusable": lambda rid: object(),
    }
    with env.owner():
        for name, make in answers_.items():
            monkeypatch.setattr(ec, "write", lambda m, p, make=make, **kw: make(kw.get("request_id")))
            plain = env.srv._tool_write_via_owner("engram_add_edge", payload)
            box = {}
            asked = env.srv._tool_write_via_owner("engram_add_edge", payload, None, box)
            assert plain == asked and box["word"] in WORDS, (name, plain, asked, box)

# --- cells for mutants that survived the parent's own round ----------------------------------------------------------


@pytest.mark.parametrize("reason", ["busy", "not_found", "vec_unavailable"])
def test_s1_an_indeterminate_commit_is_unknown_whatever_the_reason(env, monkeypatch, reason):
    """A reason that would be a refusal or `not_served`, with the owner's own `commit: indeterminate`: the outcome is
    unknown and the batch stops. Mutant: the reason decides before the commit does."""
    entries = three(env)
    with on(env):
        env.embedder(monkeypatch)
        wire = Wire(env, monkeypatch, {entries[1]["node_id"]: [refuse(reason, "indeterminate")]})
        reply = call(env, entries)
    assert [n for n, _, _ in wire.sends] == [e["node_id"] for e in entries[:2]], wire.sends
    assert [r["reason"] for r in reply["errors"]] == ["outcome_unknown", "not_attempted"], reply
    assert UNKNOWN_SAID in reply["errors"][0]["error"] and reply["needs_reembed"] == [], reply


def ack_with(**changed):
    """An ok whose reply is the good one with `changed` fields (a None takes the field out)."""
    def answer(ec, rid, params):
        result = ack(params)
        body = {**json.loads(result["reply"]), **changed}
        result["reply"] = json.dumps({k: v for k, v in body.items() if v is not None})
        return ec.Ok(result, rid)
    return answer


@pytest.mark.parametrize("changed", [
    {"node_id": "another-node"}, {"node_id": None}, {"status": "error"}, {"status": None},
    {"embedding_refresh": "pending"},
    {"embedding_refresh": "pending", "embedding_refresh_reason": f"{PLANT}-free-text"},
    {"embedding_refresh": "pending", "embedding_refresh_reason": ["embed"]},
], ids=["another_node", "no_node", "status_error", "no_status", "pending_without_reason", "pending_open_reason",
        "pending_reason_a_list"])
def test_s1_an_ack_that_does_not_fit_its_entry_is_unverified(env, monkeypatch, changed):
    """The owner committed, and its reply is of another node, is no ok, or gives a pending reason outside the closed set:
    that entry is `unverified`, never `ok`, none of the reply's words are passed on, and the batch goes on. Mutants: the
    node, the status or the reason not looked at."""
    entries = three(env)
    with on(env):
        env.embedder(monkeypatch)
        Wire(env, monkeypatch, {entries[1]["node_id"]: [ack_with(**changed)]})
        reply = call(env, entries)
    assert [i["node_id"] for i in reply["ok"]] == [entries[0]["node_id"], entries[2]["node_id"]], reply
    assert [(r["node_id"], r["reason"]) for r in reply["errors"]] == [(entries[1]["node_id"], "unverified")], reply
    assert reply["needs_reembed"] == [entries[1]["node_id"]]
    assert PLANT not in json.dumps(reply) and "another-node" not in json.dumps(reply), reply


@pytest.mark.parametrize("node_type,column", [("evidence", "source_title"), ("prediction", "predicted_event")])
def test_the_text_of_a_node_whose_words_are_not_its_claim_is_the_same_on_both_arms(env, monkeypatch, node_type, column):
    """An evidence node is embedded by its title and a prediction by its event, so the read must bring both. Mutant:
    either column left out (the vector is of another text)."""
    words = f"the words of the {column}"

    def prepare(env_):
        execute(env_.home, f"UPDATE nodes SET type = ?, {column} = ? WHERE id = ?", (node_type, words, env_.ids["o0"]))

    e = entry(env.ids["o0"])
    off, on_ = both(env, monkeypatch, [e], prepare=prepare)
    asked_for(on_, 1)
    expected = f"{words}\n{e['recall_summary']} {' '.join(e['recall_keywords'])}"
    assert on_["embeds"] == [expected] and off["embeds"] == [expected], (on_["embeds"], off["embeds"])
    assert on_["reply"] == off["reply"] and on_["reply"]["applied"] == 1, on_["reply"]
    assert on_["store"] == off["store"] and on_["vec"] == off["vec"]


def test_a_lone_surrogate_in_a_keyword_ends_the_same_on_both_arms(env, monkeypatch):
    """The row keeps the keywords as escaped JSON, so such a keyword can be stored; only the summary cannot. Mutant: the
    keywords counted in the text a row must be able to hold."""
    raw = json.dumps({"summaries": [entry(env.ids["o0"], keywords=["KW-HERE", "b", "c"])]}).replace(
        "KW-HERE", "bad \\ud800 word")
    assert "\\ud800" in raw
    off, on_ = both(env, monkeypatch, None, raw=raw)
    assert on_["reply"] == off["reply"] and on_["reply"]["applied"] == 1, (on_["reply"], off["reply"])
    assert on_["store"] == off["store"] and on_["vec"] == off["vec"]


def test_s2_an_unknown_outcome_does_not_put_the_node_into_needs_reembed(env, monkeypatch):
    """Nobody knows whether that entry was written, so nothing is claimed about its vector; its own error says what to do.
    Mutant: an unknown entry counted with the unverified ones."""
    entries = three(env)
    with on(env):
        env.embedder(monkeypatch)
        Wire(env, monkeypatch, {entries[1]["node_id"]: [timeout(), timeout()]})
        reply = call(env, entries)
    assert reply["errors"][0]["reason"] == "outcome_unknown" and reply["needs_reembed"] == [], reply

@pytest.mark.parametrize("bad", [lambda n: (n, 1, "observation_factual", "claim", None),
                                 lambda n: [n, 1, "observation_factual", "claim", None, None],
                                 lambda n: (7, 1, "observation_factual", "claim", None, None)],
                         ids=["five_columns", "a_list", "id_not_text"])
def test_s5_a_read_whose_rows_have_another_shape_stops_before_any_write(env, monkeypatch, bad):
    """Rows that are not the six columns the read asks for are no answer: nothing is written, and no entry is called
    missing. Mutant: the shape not checked."""
    entries = three(env)
    with on(env):
        env.embedder(monkeypatch)
        wire = Wire(env, monkeypatch)
        monkeypatch.setattr(env.srv, "_summaries_node_rows", lambda reader, ids: {n: bad(n) for n in ids})
        reply = call(env, entries)
    assert wire.sends == [] and reply["applied"] == 0 and reply["failed"] == 3, reply
    assert [r["reason"] for r in reply["errors"]] == ["unavailable", "not_attempted", "not_attempted"], reply


@pytest.mark.parametrize("fails", [False, True], ids=["answered", "raised"])
def test_s5_the_read_connection_is_closed_before_the_first_write(env, monkeypatch, fails):
    """The connection of a chunk's read is closed whether the read answered or raised. Mutant: the reader left open."""
    seen = []
    real = env.ec.OwnerReadConnection

    class Watched(real):
        def close(self):
            seen.append("close")
            return super().close()

    with on(env):
        env.embedder(monkeypatch)
        monkeypatch.setattr(env.ec, "OwnerReadConnection", Watched)
        if fails:
            def raising(reader, ids):
                raise RuntimeError("cell")
            monkeypatch.setattr(env.srv, "_summaries_node_rows", raising)
        real_write = env.ec.write

        def write(*a, **k):
            seen.append("write")
            return real_write(*a, **k)

        monkeypatch.setattr(env.ec, "write", write)
        call(env, good_entries(env, 2))
    assert seen == (["close"] if fails else ["close", "write", "write"]), seen


@pytest.mark.parametrize("name", ["not_durable", "indeterminate", "committed_unverified", "internal_error", "timeout"])
def test_s7_the_transports_own_text_names_the_node_and_carries_no_words_of_the_entry(env, monkeypatch, name):
    """The loop drops the text `_tool_write_via_owner` returns and uses its own words, so no reply of the tool shows it.
    It must still be clean, for a caller that does use it. Mutant: the summary put into the failure reply's subject."""
    e = entry(env.ids["o0"], summary=f"{PLANT}-summary", keywords=[f"{PLANT}-a", f"{PLANT}-b", f"{PLANT}-c"])
    script = {"not_durable": [ok_with(verdict="not_durable")], "indeterminate": [ok_with(verdict="indeterminate")],
              "committed_unverified": [refuse("readback_mismatch", "committed_unverified")],
              "internal_error": [refuse("internal_error")], "timeout": [timeout(), timeout()]}[name]
    with on(env):
        Wire(env, monkeypatch, {e["node_id"]: script})
        text = env.srv._tool_write_via_owner(TOOL, json.dumps({"summaries": [e]}), [], {}, {"skipped": True})
    assert PLANT not in text, text
    if name not in ("internal_error", "timeout"):
        assert e["node_id"] in text, text


def test_s1_every_reason_placed_as_not_reached_is_one_the_client_gives_as_unavailable(env):
    """The set holds reasons of `Unavailable` only, and exactly those the client gives before anything is sent. The
    others (no answer in time, a broken exchange, a fault inside the client) may come after the send. Mutants: a
    `Rejected` reason in the set, where it is never looked up; `busy` left out, so that a call that never connected
    reads as an unknown outcome."""
    maybe_sent = {"timeout", "protocol", "internal"}
    assert env.srv._UNAVAILABLE_NOT_REACHED == set(env.ec.UNAVAILABLE_REASONS) - maybe_sent


def test_s1_a_request_the_client_itself_refuses_as_too_large_is_that_entrys_error(env, monkeypatch):
    """The REAL client, with its size limit lowered for the second entry's write only: it refuses before it opens a
    socket. The entry says so and that nothing was sent, and the batch goes on. Mutant: the reason not placed, which
    reads "it may have been written" and stops."""
    entries = three(env)
    with on(env) as o:
        env.embedder(monkeypatch)
        real = env.ec.write

        def write(method, params, **kw):
            with monkeypatch.context() as m:
                if entries[1]["node_id"] in params["payload_json"]:
                    m.setattr(env.ec, "MAX_REQUEST_BYTES", 100)
                return real(method, params, **kw)

        monkeypatch.setattr(env.ec, "write", write)
        reply = call(env, entries)
        assert [m for m, _ in o.seen].count(TOOL) == 2, o.seen
    assert [i["node_id"] for i in reply["ok"]] == [entries[0]["node_id"], entries[2]["node_id"]], reply
    [row] = reply["errors"]
    assert row["node_id"] == entries[1]["node_id"] and row["reason"] == "request_too_large", row
    assert "nothing was sent" in row["error"] and UNKNOWN_SAID not in row["error"], row


def test_s1_the_unavailable_words_also_fit_an_owner_that_is_up_but_busy(env, monkeypatch):
    """A busy owner is up: the words must not only say "start the owner"."""
    entries = three(env)
    with on(env):
        env.embedder(monkeypatch)
        Wire(env, monkeypatch, {entries[1]["node_id"]: [timeout("busy")]})
        reply = call(env, entries)
    assert "busy" in reply["errors"][0]["error"] and FLAG_KEY in reply["errors"][0]["error"], reply
