"""S-4.3 cells for `engram_add_observation_batch`, part 2 of #5473, batch half: what the agent sees from the server with
`engramd.observation_batch_via_owner` ON against OFF.

The numbers in the docstrings are the cells' names (B1 ... B18). A flag-ON cell first asserts that the owner was asked,
so it cannot pass on a server that ignores the flag. Each docstring names the wrong build the cell is there to catch.
The flag-OFF side of a comparison is the direct path, which the recordings of the direct batch pin
(`test_observation_recorded_5473.py`). Host look-ups are patched: no cell uses the network, and every owner is the
in-process one of the harness on a throwaway home.
"""
from __future__ import annotations

import contextlib
import json
import socket
import subprocess
import sys

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import ABSENT, OpenSpy, normalised, query, served, store_rows
from _s43_harness import env  # noqa: F401  (the module fixture)
from _s43_observation_harness import (
    ASKED, NX_HOST, READ, TOOL, counts, dns_stub, evidence_id_of, install_embedder, texts_made, tool_payload)
from test_s43_observation_server_5473 import committed_file, config, evid, source_file

__all__ = ["env"]

pytestmark = requires_linux_owner

BATCH = "engram_add_observation_batch"
BATCH_FLAG = "observation_batch_via_owner"
SINGLE_FLAG = "observation_single_via_owner"
URL = "https://five.example.org/batch-page"
TITLE = "A page for the batch"
S41 = "https://example.com/s41-0"  # a row the template holds
QUOTE = tool_payload()["quoted_text"]


LATE = pytest.MonkeyPatch()  # patches made in the middle of a call (after item 1); undone after each cell


@pytest.fixture(autouse=True)
def _dns(monkeypatch):
    dns_stub(monkeypatch)
    yield
    LATE.undo()


# --- the payloads -------------------------------------------------------------------------------------------------


def item(n, **changes) -> dict:
    return {"quoted_text": QUOTE, "interpretation": "Reads as a rise.", "claim": f"Batch claim number {n} about the page.",
            "quote_type": "attributed_analysis", **changes}


def bad(n) -> dict:
    """An item the prepare step refuses before any read of the owner."""
    return item(n, quote_type="not-a-quote-type")


def bp(items, **top) -> dict:
    """A batch payload on a url (a new one unless `top` says another)."""
    return {"observations_json": json.dumps(items), "url": URL, "title": TITLE, **top}


def by_id(items, evidence_id, **top) -> dict:
    return {"observations_json": json.dumps(items), "evidence_id": evidence_id, **top}


# --- the arms -----------------------------------------------------------------------------------------------------


def _flags(env, flags) -> None:
    for key in (SINGLE_FLAG, BATCH_FLAG):
        env.set_flag(True if key in flags else ABSENT, key=key)


def run_off(env, mp, text, *, setup=None, embedder=None, flags=()):
    """One batch call on a fresh copy of the store with the batch flag absent. Returns (reply, home, embedder)."""
    home = env.arm()
    _flags(env, flags)
    fake = install_embedder(env, mp, embedder)
    if setup:
        setup(env)
    _BASE["n"] = counts(home)["observation_factual"]
    return env.call(BATCH, text), home, fake


@contextlib.contextmanager
def arm_on(env, mp, *, flags=(BATCH_FLAG,), setup=None, embedder=None, owner=True):
    """A fresh copy of the store, `flags` ON, and (unless `owner` is False) an owner. `setup` runs before the flags
    are set. Yields (owner or None, embedder)."""
    env.arm()
    _flags(env, ())
    fake = install_embedder(env, mp, embedder)
    if setup:
        setup(env)
    _flags(env, flags)
    _BASE["n"] = counts(env.home)["observation_factual"]
    if not owner:
        yield None, fake
        return
    with env.owner() as o:
        o.seen.clear()
        yield o, fake


def call_on(env, mp, payload, **kw):
    """(reply text, home, what the owner served, its (method, params) pairs, embedder) of one batch call, flag ON."""
    with arm_on(env, mp, **kw) as (o, fake):
        reply = env.call(BATCH, payload if isinstance(payload, str) else json.dumps(payload))
        return reply, env.home, served(o), list(o.seen), fake


def same(env, monkeypatch, payload, **kw):
    """The batch OFF and ON on two copies of one store. Asserts equal replies (key order and all) and equal stores.
    Returns (off, on, what the owner served) with the replies parsed."""
    text = json.dumps(payload)
    with monkeypatch.context() as m:
        off, off_home, _fake = run_off(env, m, text, **kw)
    with monkeypatch.context() as m:
        on, on_home, seen, _calls, _fake = call_on(env, m, text, **kw)
    assert normalised(on, on_home) == normalised(off, off_home)
    assert store_rows(on_home) == store_rows(off_home)
    return json.loads(off), json.loads(on), seen


def rows(reply: dict) -> list:
    return reply["results"]


# --- faults on the client of the server ---------------------------------------------------------------------------


def unavailable(env, rid=None, reason="down"):
    return env.ec.Unavailable("sock", 1.0, ["a"], ["h"], request_id=rid, reason=reason)


def patch_client(env, mp, read=None, write=None) -> dict:
    """Wraps `ec.read` and `ec.write` of the server. `read(method, n, real)` / `write(method, n, real, kw)` get the
    number of earlier calls of the same method and `real()`, which runs the real call; they return an answer, or None
    for the real one. Returns the log of calls."""
    real_read, real_write = env.ec.read, env.ec.write
    log = {"read": [], "write": []}

    def on_read(method, params, **kw):
        n = log["read"].count(method)
        log["read"].append(method)
        got = read(method, n, lambda: real_read(method, params, **kw)) if read else None
        return got if got is not None else real_read(method, params, **kw)

    def on_write(method, params, **kw):
        n = log["write"].count(method)
        log["write"].append(method)
        got = write(method, n, lambda: real_write(method, params, **kw), kw) if write else None
        return got if got is not None else real_write(method, params, **kw)

    mp.setattr(env.ec, "read", on_read)
    mp.setattr(env.ec, "write", on_write)
    return log


def after_first(env, mp, mutate, on=True) -> None:
    """Runs `mutate(env)` once, right after the first item has been written: on the item writer of the owner's path
    (`on`) or on the direct one."""
    done = []
    mod = env.srv._observation_mod
    owner, name = (env.srv, "_observation_batch_item_via_owner") if on else (mod, "_add_observation_impl")
    real = getattr(owner, name)

    def inner(**item):
        out = real(**item)
        if not done:
            done.append(True)
            mutate(env)
        return out

    mp.setattr(owner, name, inner)


def sql(env, statement, args=()) -> None:
    import sqlite3
    conn = sqlite3.connect(str(env.home / "knowledge.db"))
    try:
        conn.execute(statement, args)
        conn.commit()
    finally:
        conn.close()


_BASE = {}


def observations(env) -> int:
    """Observations made since the arm was set up (the template holds some of its own)."""
    return counts(env.home)["observation_factual"] - _BASE.get("n", 0)


def ids_after(env, mp, url, setup, **kw):
    """The evidence id of `url` after `setup` has run on a scratch copy (ids are the same on every copy)."""
    env.arm()
    _flags(env, ())
    install_embedder(env, mp, kw.get("embedder"))
    setup(env)
    return evidence_id_of(env, url)


# --- B1. the same replies and the same rows ON and OFF ----------------------------------------------------------------

THREE = lambda env: bp([item(1), item(2), item(3)])  # noqa: E731


def _mixed(env):
    return bp([item(1, lifetime="LASTING"), item(2), item(3, lifetime="STATE"), item(4, recall_summary="short")])


FORMS = [
    ("two_on_one_new_url", lambda env: bp([item(1), item(2)]), {}),
    ("url_with_a_row", lambda env: bp([item(1), item(2)], url=S41), {}),
    ("by_id", lambda env: by_id([item(1), item(2)], evid(env)), {}),
    ("refused_first", lambda env: bp([bad(1), item(2), item(3)]), {}),
    ("refused_middle", lambda env: bp([item(1), bad(2), item(3)]), {}),
    ("refused_last", lambda env: bp([item(1), item(2), bad(3)]), {}),
    ("all_refused", lambda env: bp([bad(1), bad(2)]), {}),
    ("empty_list", lambda env: bp([]), {}),
    ("not_an_object", lambda env: bp([item(1), 5, item(3)]), {}),
    ("missing_field", lambda env: bp([item(1), {"claim": "Only a claim."}, item(3)]), {}),
    ("lifetime_given_and_missing", _mixed, {}),
    ("predictive_item", lambda env: bp([item(1, is_predictive=True, predicted_event="The pool will reopen in spring."),
                                        item(2)]), {}),
    ("yellow_card", lambda env: bp([item(1), item(2)]), dict(setup=config(yellow_domains=[
        {"domain": "five.example.org", "reason": "planted", "engram_node": ""}]))),
    ("file_url", lambda env: bp([item(1), item(2)], url=source_file(env), title="a local page"), {}),
    ("committed_file", lambda env: bp([item(1), item(2)], url=committed_file(env), title="a local page"), {}),
    ("domain_and_date", lambda env: bp([item(1), item(2)], domain="given.example.net", source_date="2026-01-02"), {}),
]


@pytest.mark.parametrize("name,payload,kw", FORMS, ids=[f[0] for f in FORMS])
def test_b1_the_same_replies_and_the_same_rows_on_and_off(env, monkeypatch, name, payload, kw):
    """B1. Two copies of one store, one call each: equal JSON text (times aside) and equal rows. Wrong builds: a key
    moved or left out of a row or of the batch; a second evidence row for the url; an item written twice; a row that
    says something else for a refused item."""
    off, on, seen = same(env, monkeypatch, payload(env), **kw)
    assert on.get("status") == "batch_complete" or "error" in on, on
    assert seen.count(TOOL) == on.get("created", 0), (seen, on)
    if name in ("two_on_one_new_url", "url_with_a_row", "by_id", "file_url", "committed_file", "domain_and_date",
                "yellow_card"):
        assert seen == ASKED * 2 and on["created"] == 2, (seen, on)
    if name in ("two_on_one_new_url", "file_url"):
        assert query(env.home, "SELECT COUNT(*) FROM nodes WHERE type = 'evidence' AND source_url = ?",
                     (URL if name == "two_on_one_new_url" else payload(env)["url"],))[0][0] == 1
    if name.startswith("refused"):
        assert [r.get("status") for r in rows(on)].count("created") == 2, on
    if name == "empty_list":
        assert seen == [] and on["total"] == 0, (seen, on)
    if name == "yellow_card":
        assert "yellow_card_warning" in on and all("yellow_card_warning" not in r for r in rows(on)), on


VERSION_FORMS = ["copy_outside_the_repository", "an_older_commit_named", "committed_file"]


@pytest.mark.parametrize("cited_by", ["url", "id"])
@pytest.mark.parametrize("form", VERSION_FORMS)
def test_b1_the_version_inputs_of_the_batch_reach_every_stored_row_by_url_and_by_id(env, monkeypatch, form, cited_by):
    """B1. `git_sha`, `content_hash`, `source_repo` and `repo_path` are given once for the batch, on a committed file,
    cited by its url and by its evidence id (the id is what every item after the first cites). Wrong build: one of
    them dropped on one route (the copy is refused as not committed, or the newest commit is stored in place of the
    named one, or no hash is stored)."""
    committed = committed_file(env)[len("file://"):]
    folder = committed.rsplit("/", 1)[0]

    def git(*args):
        return subprocess.run(["git", "-C", folder, "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    named = git("rev-parse", "HEAD")
    if form == "copy_outside_the_repository":
        url, inputs = source_file(env, "page-copy.md"), dict(source_repo=folder, repo_path="page.md")
    elif form == "an_older_commit_named":
        git("commit", "-q", "--allow-empty", "-m", "a later commit")
        assert git("rev-parse", "HEAD") != named
        url, inputs = "file://" + committed, dict(git_sha=named)
    else:
        url, inputs = "file://" + committed, {}
    setup = None
    if cited_by == "url":
        payload = bp([item(1), item(2)], url=url, title="a local page", **inputs)
    else:
        def setup(env):
            env.call("engram_add_observation", json.dumps(tool_payload(
                url=url, title="a local page", claim="An earlier claim.", **inputs)))
        payload = by_id([item(1), item(2)], ids_after(env, monkeypatch, url, setup), **inputs)
    off, on, seen = same(env, monkeypatch, payload, **({"setup": setup} if setup else {}))
    assert on["created"] == 2 and seen == ASKED * 2, (on, seen)
    for r in rows(on):
        [stored] = query(env.home, "SELECT metadata FROM nodes WHERE id = ?", (r["observation_id"],))
        assert (named if form != "committed_file" else "") in stored[0] and '"content_hash"' in stored[0], stored


# --- B2. each item sees the items before it ---------------------------------------------------------------------------


def test_b2_an_item_that_repeats_the_claim_of_the_first_finds_it_in_its_similar_list(env, monkeypatch):
    """B2. One read for each item, made after the write before it. Wrong build: one read for the whole batch (item 2's
    list cannot hold item 1, and the two replies differ from OFF)."""
    claim = "The quantity rose nine percent in the survey."
    off, on, seen = same(env, monkeypatch, bp([item(1, claim=claim), item(2, claim=claim)]))
    first, second = rows(on)
    assert seen == ASKED * 2 and first["status"] == second["status"] == "created", (seen, on)
    assert first["observation_id"] in [m["id"] for m in second["similar_existing"]], second
    assert seen.count(READ) == 2


# --- B3. the server opens the store nowhere ---------------------------------------------------------------------------


@pytest.mark.parametrize("name,payload,kw", FORMS, ids=[f[0] for f in FORMS])
def test_b3_no_form_of_the_batch_makes_the_server_open_the_store(env, monkeypatch, name, payload, kw):
    """B3. Zero opens of knowledge.db on the server's thread, over every form of B1. Wrong build: the look-up of the
    url before the loop (`_evidence_row_id_for_url`), or any open of the direct path left in."""
    body, kw = json.dumps(payload(env)), dict(kw)
    with monkeypatch.context() as m:
        with arm_on(env, m, **kw) as (o, _fake):
            spy = OpenSpy(env, m)
            reply = json.loads(env.call(BATCH, body))
            assert "error" not in reply, reply
            assert spy.records == [], spy.records
            assert reply["created"] == served(o).count(TOOL)


def test_b3_the_spy_sees_the_opens_of_the_direct_batch(env, monkeypatch):
    """B3, the control: the same spy on the batch with the flag OFF sees opens, so an empty record means none."""
    with monkeypatch.context() as m:
        env.arm()
        _flags(env, ())
        install_embedder(env, m)
        spy = OpenSpy(env, m)
        reply = json.loads(env.call(BATCH, json.dumps(bp([item(1)]))))
        assert reply["created"] == 1 and spy.records, (reply, spy.records)


# --- B4. the owner goes away ------------------------------------------------------------------------------------------


def test_b4_an_owner_that_is_away_before_item_1_stops_the_batch_at_item_1(env, monkeypatch):
    """B4. No owner: item 1 says why (its own error), items 2 and 3 are `not_attempted`, nothing is written, and the
    owner is asked for one read only. Wrong build: the loop goes on (three reads), or the later items say nothing."""
    with monkeypatch.context() as m:
        with arm_on(env, m, owner=False):
            reads = []
            real = env.srv._internal_read_via_owner
            m.setattr(env.srv, "_internal_read_via_owner", lambda *a, **k: reads.append(a) or real(*a, **k))
            before = observations(env)
            reply = json.loads(env.call(BATCH, json.dumps(THREE(env))))
            assert observations(env) == before
    first, second, third = rows(reply)
    assert len(reads) == 1 and reply["created"] == 0 and reply["total"] == 3, (reads, reply)
    assert first["index"] == 0 and first["status"] == "rejected" and "nothing was written" in first["error"], first
    assert BATCH_FLAG in json.dumps(first) and SINGLE_FLAG not in json.dumps(first), first
    assert [r["status"] for r in (second, third)] == ["not_attempted"] * 2 and second["index"] == 1, reply
    assert second["error"] == third["error"] and "not attempted" in second["error"], reply


def test_b4_an_owner_that_goes_away_after_the_read_of_item_2_stops_there(env, monkeypatch):
    """B4. Item 1 is written; the owner is gone when item 2 is to be written (nothing was sent): item 2 is
    `unavailable` with its own error, item 3 is `not_attempted`. Wrong build: the loop goes on to item 3."""
    with monkeypatch.context() as m:
        with arm_on(env, m) as (o, _fake):
            gone = []

            def read(method, n, real):
                if gone:
                    return unavailable(env)
                answer = real()
                if method == READ and n == 1:
                    gone.append(True)
                return answer

            patch_client(env, m, read=read)
            reply = json.loads(env.call(BATCH, json.dumps(THREE(env))))
            assert observations(env) == 1
    first, second, third = rows(reply)
    assert first["status"] == "created" and second["status"] == "unavailable", reply
    assert third["status"] == "not_attempted" and reply["created"] == 1, reply
    assert BATCH_FLAG in json.dumps(second) and SINGLE_FLAG not in json.dumps(second), second


def test_b4_an_owner_that_goes_away_after_the_commit_of_item_2_leaves_it_unknown_and_stops(env, monkeypatch):
    """B4. Item 2 commits, its answer is lost and the resend finds nobody: item 2 is `unknown` (never
    `not_attempted`), says so, and item 3 is `not_attempted`. Wrong builds: the unknown item shown as not attempted;
    the loop goes on."""
    with monkeypatch.context() as m:
        with arm_on(env, m) as (o, _fake):
            def write(method, n, real, kw):
                if n == 1:
                    real()  # the owner commits, and the answer never arrives
                    return unavailable(env, kw.get("request_id"), "timeout")
                if n == 2:
                    return unavailable(env, kw.get("request_id"), "down")
                return None

            patch_client(env, m, write=write)
            reply = json.loads(env.call(BATCH, json.dumps(THREE(env))))
            assert observations(env) == 2  # item 2 IS in the store
    first, second, third = rows(reply)
    assert first["status"] == "created" and reply["created"] == 1, reply
    assert second["status"] != "not_attempted" and "unknown" in second["error"].lower(), second
    assert "may have committed" in second["error"], second
    assert third["status"] == "not_attempted", reply


# --- B5. a busy owner -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["read", "write"])
def test_b5_a_busy_owner_gives_that_item_its_own_error_and_the_batch_goes_on(env, monkeypatch, where):
    """B5. `busy` (a refusal, nothing written) on item 2 of 3, once at the read and once at the write: item 2 has its
    own error, items 1 and 3 are written, no row is `not_attempted`. Wrong build: the loop stops."""
    busy = lambda rid=None: env.ec.Rejected("busy", "the owner was busy; nothing was committed", "retry", request_id=rid)  # noqa: E731
    with monkeypatch.context() as m:
        with arm_on(env, m) as (o, _fake):
            if where == "read":
                patch_client(env, m, read=lambda method, n, real: busy() if method == READ and n == 1 else None)
            else:
                patch_client(env, m, write=lambda method, n, real, kw: busy(kw.get("request_id")) if n == 1 else None)
            reply = json.loads(env.call(BATCH, json.dumps(THREE(env))))
            assert observations(env) == 2
    first, second, third = rows(reply)
    assert [first["status"], third["status"]] == ["created", "created"] and reply["created"] == 2, reply
    assert second["status"] == "rejected" and second["index"] == 1 and "nothing was written" in second["error"], second
    assert all(r["status"] != "not_attempted" for r in rows(reply)), reply


# --- B6. committed and not confirmed ----------------------------------------------------------------------------------


def unconfirmed_ack(env, real):
    """The real write, answered as committed with a read-back that did not confirm."""
    answer = real()
    return env.ec.Ok({**answer.result, "verdict": "indeterminate"}, answer.request_id)


def test_b6_an_item_committed_and_not_confirmed_is_not_sent_again_and_the_batch_goes_on(env, monkeypatch):
    """B6. Item 2 of 3 commits and the read-back does not confirm it: its row says exactly that, item 3 is written,
    and item 2 was sent once. Wrong builds: item 2 sent again (a second observation); the loop stops."""
    with monkeypatch.context() as m:
        with arm_on(env, m) as (o, _fake):
            patch_client(env, m, write=lambda method, n, real, kw: unconfirmed_ack(env, real) if n == 1 else None)
            reply = json.loads(env.call(BATCH, json.dumps(THREE(env))))
            sent = [p["request_id"] for method, p in o.seen if method == TOOL]
            assert observations(env) == 3
    first, second, third = rows(reply)
    assert len(sent) == 3 and len(set(sent)) == 3, sent
    assert [first["status"], third["status"]] == ["created", "created"] and reply["created"] == 2, reply
    assert second["status"] == "durability_indeterminate" and "committed" in second["error"], second
    assert "do not repeat" in second["error"].lower(), second
    assert all(r["status"] != "not_attempted" for r in rows(reply)), reply


# --- B7. a lost answer ------------------------------------------------------------------------------------------------


def test_b7_the_answer_to_item_2_is_lost_once_and_it_is_written_once(env, monkeypatch):
    """B7. The write of item 2 commits and its answer is lost; the server sends the same request again and the owner
    answers from its ledger. Wrong build: the resend carries a new request id (item 2 is written twice)."""
    with monkeypatch.context() as m:
        with arm_on(env, m) as (o, _fake):
            def write(method, n, real, kw):
                if n == 1:
                    real()
                    return unavailable(env, kw.get("request_id"), "timeout")
                return None

            patch_client(env, m, write=write)
            reply = json.loads(env.call(BATCH, json.dumps(THREE(env))))
            sent = [p["request_id"] for method, p in o.seen if method == TOOL]
            assert observations(env) == 3
    assert reply["created"] == 3 and all(r["status"] == "created" for r in rows(reply)), reply
    assert len(sent) == 4 and sent[1] == sent[2] and len(set(sent)) == 3, sent


# --- B8. a url that is refused ----------------------------------------------------------------------------------------


def uncommitted_file(env) -> str:
    """A file url that the committed-before-cite check refuses: a file in a repository, not committed."""
    folder = env.base / "uncommitted"
    path = folder / "page.md"
    if not path.exists():
        folder.mkdir()
        subprocess.run(["git", "-C", str(folder), "init", "-q"], check=True, capture_output=True)
        path.write_text(f"Header line.\n{QUOTE}\nFooter line.\n", encoding="utf-8")
    return "file://" + str(path)


def count_lookups(mp) -> list:
    """Every host the patched resolver is asked for."""
    hosts, real = [], socket.getaddrinfo

    def getaddrinfo(host, *a, **k):
        hosts.append(host)
        return real(host, *a, **k)

    mp.setattr(socket, "getaddrinfo", getaddrinfo)
    return hosts


def test_b8a_a_bad_file_url_with_a_bad_first_item_gives_the_same_top_level_error_and_asks_the_owner_nothing(
        env, monkeypatch):
    """B8a. The file check runs before the loop on both paths: the same `{"error": ...}` alone, zero requests to the
    owner. Wrong build: the file check moved into the loop (the first item's own error comes back instead)."""
    payload = bp([bad(1), item(2)], url=uncommitted_file(env), title="a local page")
    off, on, seen = same(env, monkeypatch, payload)
    assert list(on) == ["error"] and "committed" in on["error"].lower(), on
    assert seen == [], seen


@pytest.mark.parametrize("items", ["one", "three", "three_earlier_refused"])
def test_b8b_a_bad_web_url_is_the_top_level_error_alone_and_the_host_is_looked_up_once(env, monkeypatch, items):
    """B8b. The first item that reaches the owner's read finds no row and the url fails its checks, with nothing
    written: today's top-level error alone, the loop ends, one look-up of the host. Wrong build: the error once for
    each item (or the look-up once for each)."""
    batch = {"one": [item(1)], "three": [item(1), item(2), item(3)],
             "three_earlier_refused": [bad(1), bad(2), item(3)]}[items]
    payload = bp(batch, url=f"https://{NX_HOST}/page")
    with monkeypatch.context() as m:
        off, off_home, _ = run_off(env, m, json.dumps(payload))
    with monkeypatch.context() as m:
        hosts = count_lookups(m)
        on, on_home, seen, _calls, _ = call_on(env, m, payload)
    assert normalised(on, on_home) == normalised(off, off_home)
    reply = json.loads(on)
    assert list(reply) == ["error"] and "DNS resolution failed" in reply["error"], reply
    assert hosts == [NX_HOST], hosts
    assert seen == ["ping", READ], seen  # one read: the prepare step of item 1 refuses the url, nothing is sent after it


def test_b8c_a_bad_web_url_with_every_item_refused_before_the_read_gives_the_item_errors(env, monkeypatch):
    """B8c. No item reaches the check, so the N item errors come back and not the url's error: a KNOWN difference from
    OFF, stated in the docstring. Wrong build: an answer nobody documented (the url's error, or no rows)."""
    payload = bp([bad(1), bad(2)], url=f"https://{NX_HOST}/page")
    with monkeypatch.context() as m:
        hosts = count_lookups(m)
        on, _home, seen, _calls, _ = call_on(env, m, payload)
    reply = json.loads(on)
    assert "error" not in reply and reply["total"] == 2 and reply["created"] == 0, reply
    assert [list(r) for r in rows(reply)] == [["error", "index"]] * 2, reply
    assert seen == [] and hosts == [], (seen, hosts)
    with monkeypatch.context() as m:
        off, _home, _ = run_off(env, m, json.dumps(payload))
    assert list(json.loads(off)) == ["error"]  # the difference, in the open
    assert "KNOWN" in env.srv._observation_mod._add_observation_batch_impl.__doc__


def test_b8c_an_empty_list_with_a_bad_web_url_is_the_empty_batch(env, monkeypatch):
    """B8c. No item, no check: the empty batch (OFF answers the url's error). Wrong build: an undocumented answer."""
    payload = bp([], url=f"https://{NX_HOST}/page")
    on, _home, seen, _calls, _ = call_on(env, monkeypatch, payload)
    reply = json.loads(on)
    assert reply["status"] == "batch_complete" and reply["total"] == 0 and rows(reply) == [], reply
    assert seen == []


# --- B9. the store changes after item 1 ---------------------------------------------------------------------------------


def twin_row(env):
    env.srv._add_evidence_impl(url="https://twin.example.org/p", title="Twin")
    sql(env, "UPDATE nodes SET source_url = ? WHERE type = 'evidence' AND source_url = ?",
        (URL, "https://twin.example.org/p"))


def url_changed(env):
    sql(env, "UPDATE nodes SET source_url = ? WHERE type = 'evidence' AND source_url = ?",
        ("https://changed.example.org/x", URL))


def row_deleted_and_url_failing(env):
    sql(env, "DELETE FROM nodes WHERE type = 'evidence' AND source_url = ?", (URL,))
    real = socket.getaddrinfo

    def getaddrinfo(host, *a, **k):
        if host == "five.example.org":
            raise socket.gaierror(socket.EAI_NONAME, "no such name")
        return real(host, *a, **k)

    LATE.setattr(socket, "getaddrinfo", getaddrinfo)


@pytest.mark.parametrize("mutate", [twin_row, url_changed, row_deleted_and_url_failing],
                         ids=["a_newer_second_row", "the_url_of_the_row_changed", "row_deleted_and_url_failing"])
def test_b9_a_change_of_the_evidence_row_after_item_1_is_answered_as_off_answers_it(env, monkeypatch, mutate):
    """B9. After item 1 the store changes under the batch. Items 2 and 3 cite the row by the id item 1 gave, on both
    paths, so ON = OFF; in the last form item 1 is `created` and the later ones say "not found". Wrong build: an
    exception or a top-level error after a commit (the url looked up or planned again)."""
    replies = []
    for on in (False, True):
        LATE.undo()  # what the direct arm patched in the middle of its call must not reach the owner's arm
        with monkeypatch.context() as m:
            if on:
                with arm_on(env, m) as (o, _fake):
                    after_first(env, m, mutate, True)
                    replies.append((env.call(BATCH, json.dumps(THREE(env))), env.home))
            else:
                env.arm()
                _flags(env, ())
                install_embedder(env, m)
                after_first(env, m, mutate, False)
                replies.append((env.call(BATCH, json.dumps(THREE(env))), env.home))
    (off, off_home), (on, on_home) = replies
    assert normalised(on, on_home) == normalised(off, off_home)
    assert store_rows(on_home) == store_rows(off_home)
    reply = json.loads(on)
    assert "error" not in reply and rows(reply)[0]["status"] == "created", reply
    if mutate is row_deleted_and_url_failing:
        assert [r["error"] for r in rows(reply)[1:]] == [f"Evidence node '{reply['evidence_id']}' not found."] * 2, reply
        assert reply["created"] == 1


# --- B10. events ------------------------------------------------------------------------------------------------------


def capture_events(env, mp) -> list:
    events = []
    mp.setattr(env.srv._observation_mod, "emit_if_initialized", lambda **kw: events.append(kw) or "uid")
    return events


def kinds(events) -> list:
    return [e["data"]["tool_name"] for e in events]


def test_b10_one_event_for_each_created_item_and_one_for_the_batch(env, monkeypatch):
    """B10. Wrong build: a count that leaves out items (the events of the items after the first, or of the batch)."""
    with monkeypatch.context() as m:
        with arm_on(env, m):
            events = capture_events(env, m)
            reply = json.loads(env.call(BATCH, json.dumps(bp([item(1), bad(2), item(3)]))))
    assert reply["created"] == 2
    assert kinds(events).count("engram_add_observation") == 2 and kinds(events).count(BATCH) == 1, kinds(events)
    [batch] = [e for e in events if e["data"]["tool_name"] == BATCH]
    assert batch["data"]["batch_total"] == 3 and batch["data"]["batch_created"] == 2, batch


def test_b10_the_batch_event_is_also_made_when_the_loop_stops_early(env, monkeypatch):
    """B10. Item 1 is written and item 2 meets an owner that is gone: the event of item 1 and the event of the batch,
    which counts the three items and the one created. Wrong build: no batch event for a batch that stopped."""
    with monkeypatch.context() as m:
        with arm_on(env, m):
            events = capture_events(env, m)
            patch_client(env, m, write=lambda method, n, real, kw: unavailable(env, kw.get("request_id")) if n == 1 else None)
            reply = json.loads(env.call(BATCH, json.dumps(THREE(env))))
    assert [r["status"] for r in rows(reply)] == ["created", "unavailable", "not_attempted"], reply
    assert kinds(events).count("engram_add_observation") == 1 and kinds(events).count(BATCH) == 1, kinds(events)
    [batch] = [e for e in events if e["data"]["tool_name"] == BATCH]
    assert batch["data"]["batch_total"] == 3 and batch["data"]["batch_created"] == 1, batch
    assert batch["data"]["batch_error_count"] == 2, batch


# --- B11. the embedder is down ------------------------------------------------------------------------------------------


def test_b11_an_embedder_that_is_down_is_revived_no_more_often_than_off_revives_it(env, monkeypatch):
    """B11. Three items, the embedder down for the whole call: the revive attempts are no more than the direct batch
    makes. Wrong build: one revive for each item."""
    text = json.dumps(THREE(env))
    with monkeypatch.context() as m:
        _off, _home, off_fake = run_off(env, m, text, embedder="down")
    with monkeypatch.context() as m:
        on, _home, seen, _calls, on_fake = call_on(env, m, text, embedder="down")
    assert json.loads(on)["created"] == 3 and seen == ASKED * 3, seen
    assert len(on_fake.revives) <= len(off_fake.revives), (len(on_fake.revives), len(off_fake.revives))


# --- B12. the two flags ---------------------------------------------------------------------------------------------------


def one_batch_and_one_single(env, mp, flags):
    """(what the owner served for the batch, what it served for a single call) with `flags` ON."""
    with arm_on(env, mp, flags=flags) as (o, _fake):
        reply = json.loads(env.call(BATCH, json.dumps(bp([item(1), item(2)]))))
        assert reply["created"] == 2, reply
        batch = served(o)
        o.seen.clear()
        single = json.loads(env.call("engram_add_observation", json.dumps(tool_payload(claim="A single claim."))))
        assert single["status"] == "created", single
        return batch, served(o)


@pytest.mark.parametrize("flags,batch_asked,single_asked", [
    ((), False, False), ((SINGLE_FLAG,), False, True), ((BATCH_FLAG,), True, False),
    ((SINGLE_FLAG, BATCH_FLAG), True, True)], ids=["neither", "single_only", "batch_only", "both"])
def test_b12_each_flag_moves_its_own_tool_and_no_other(env, monkeypatch, flags, batch_asked, single_asked):
    """B12. Neither, each alone, both. Wrong build: one flag moves the other tool."""
    batch, single = one_batch_and_one_single(env, monkeypatch, flags)
    assert batch == (ASKED * 2 if batch_asked else []), batch
    assert single == (ASKED if single_asked else []), single


@pytest.mark.parametrize("start,then,asked", [(True, ABSENT, 3), (ABSENT, True, 0)], ids=["on_then_off", "off_then_on"])
def test_b12_a_flag_changed_in_the_middle_of_a_batch_has_no_effect_on_it(env, monkeypatch, start, then, asked):
    """B12. The flag is read once for the call, in the tool function. Wrong build: the flag read for each item (the
    items after the change go the other way)."""
    with monkeypatch.context() as m:
        with arm_on(env, m, flags=(BATCH_FLAG,) if start is True else ()) as (o, _fake):
            after_first(env, m, lambda env: env.set_flag(then, key=BATCH_FLAG), start is True)
            reply = json.loads(env.call(BATCH, json.dumps(THREE(env))))
            assert served(o) == ASKED * asked, served(o)
    assert reply["created"] == 3, reply


# --- B13. an item the store or the request cannot take -------------------------------------------------------------------


@pytest.mark.parametrize("name,middle", [
    ("a_lone_surrogate_in_a_keyword", lambda: item(2, recall_keywords=["a\ud800b"])),
    ("a_lone_surrogate_in_the_claim", lambda: item(2, claim="A claim with a lone \ud800 surrogate.")),
    ("a_quote_over_one_mib", lambda: item(2, quoted_text="q" * (1024 * 1024 + 10))),
    ("a_claim_too_large_for_the_read", lambda: item(2, claim="c" * (600 * 1024)))])
def test_b13_an_item_that_cannot_be_written_is_refused_alone_and_the_others_are_written(env, monkeypatch, name, middle):
    """B13. Item 2 of 3 is one the store or the request cannot take: its own error, items 1 and 3 written, no row
    `not_attempted`. Wrong build: the batch ends at the refused item."""
    with monkeypatch.context() as m:
        with arm_on(env, m) as (o, _fake):
            reply = json.loads(env.call(BATCH, json.dumps(bp([item(1), middle(), item(3)]))))
            assert observations(env) == 2
    first, second, third = rows(reply)
    assert [first["status"], third["status"]] == ["created", "created"] and reply["created"] == 2, reply
    assert "error" in second and second["status"] != "created", second
    assert all(r["status"] != "not_attempted" for r in rows(reply)), reply


# --- B14. every refusal word ----------------------------------------------------------------------------------------------

#: The hand-written list of the words the observation op refuses one call with (`OBSERVATION_REFUSED_REASONS`), each
#: with a case below. A word added to the set with no case here fails `test_b14_the_cases_are_the_sets`.
REFUSED_WORDS = {
    "invalid_field", "unexpected_prediction_block", "author_not_current", "author_outside_form", "config_unreadable",
    "evidence_vanished", "invalid_blocks", "unknown_role", "no_block_for_role", "stamp_names_no_role", "epoch_changed",
    "recipe_changed", "changed_concurrently", "invalid_params", "bad_dimension", "non_finite", "unusable_norm",
    "vector_not_prepared", "invalid_vector", "busy", "tool_body_rolled_back", "request_too_large",
    "request_not_serializable"}
#: The words that say the owner cannot serve the op here: the batch stops at them.
NOT_SERVED_WORDS = {"owner_store_mismatch", "unknown_operation", "unregistered_template", "create_guard_unavailable",
                    "vector_index_unavailable"}


#: The words a read of the facts is refused with for the values of one call.
READ_REFUSED_WORDS = {"invalid_params", "invalid_vectors", "request_too_large", "request_not_serializable", "busy"}


def test_b14_the_cases_are_the_sets(env):
    """B14. Fails when either set gains or loses a word with no case here. Wrong build: a word added to the set
    that nothing runs."""
    mod = env.srv
    assert mod.OBSERVATION_REFUSED_REASONS == REFUSED_WORDS, (
        sorted(mod.OBSERVATION_REFUSED_REASONS ^ REFUSED_WORDS))
    assert mod.OBSERVATION_NOT_SERVED_REASONS == NOT_SERVED_WORDS, (
        sorted(mod.OBSERVATION_NOT_SERVED_REASONS ^ NOT_SERVED_WORDS))
    assert not REFUSED_WORDS & NOT_SERVED_WORDS


def refusing(env, word):
    body = json.dumps({"error": f"body error for {word}"}) if word == "tool_body_rolled_back" else f"detail of {word}"
    return lambda method, n, real, kw: env.ec.Rejected(word, body, f"REMEDY-{word}", request_id=kw.get("request_id")) \
        if n == 1 else None


@pytest.mark.parametrize("word", sorted(REFUSED_WORDS))
def test_b14_a_known_refusal_of_item_2_is_its_own_error_and_item_3_is_written(env, monkeypatch, word):
    """B14. Each refusal word of the op on item 2 of 3: that item has its own error, item 3 is written. Wrong build:
    a known refusal stops the loop (it reads as `unknown`, with item 3 not attempted)."""
    with monkeypatch.context() as m:
        with arm_on(env, m):
            patch_client(env, m, write=refusing(env, word))
            reply = json.loads(env.call(BATCH, json.dumps(THREE(env))))
            assert observations(env) == 2
    first, second, third = rows(reply)
    assert [first["status"], third["status"]] == ["created", "created"], reply
    assert "error" in second and second.get("status") != "not_attempted", second
    assert reply["created"] == 2 and all(r.get("status") != "not_attempted" for r in rows(reply)), reply


@pytest.mark.parametrize("word", sorted(NOT_SERVED_WORDS - {"owner_store_mismatch", "vector_index_unavailable",
                                                            "unregistered_template"}))
def test_b14_a_word_that_says_the_owner_does_not_serve_the_op_stops_the_batch(env, monkeypatch, word):
    """B14. The write of item 2 answers that the owner cannot serve this op: item 2 has its own error, item 3 is
    `not_attempted`. Wrong build: the loop goes on and meets the same refusal again."""
    with monkeypatch.context() as m:
        with arm_on(env, m):
            patch_client(env, m, write=refusing(env, word))
            reply = json.loads(env.call(BATCH, json.dumps(THREE(env))))
    first, second, third = rows(reply)
    assert first["status"] == "created" and "error" in second and third["status"] == "not_attempted", reply


def test_b14_a_word_of_no_known_kind_is_unknown_and_stops_the_batch(env, monkeypatch):
    """B14. A reason the op does not know, refused by the owner: read as `unknown`, so the batch stops there and the
    later item is `not_attempted`. Wrong build: an unknown word treated as a refusal (the loop goes on)."""
    with monkeypatch.context() as m:
        with arm_on(env, m):
            patch_client(env, m, write=refusing(env, "a_word_nobody_knows"))
            reply = json.loads(env.call(BATCH, json.dumps(THREE(env))))
    first, second, third = rows(reply)
    assert first["status"] == "created" and second["status"] != "not_attempted", reply
    assert third["status"] == "not_attempted", reply


@pytest.mark.parametrize("fault", ["raises", "no_json", "no_word", "word_of_no_kind"])
def test_b14_an_item_that_says_nothing_usable_of_its_outcome_is_unknown_and_stops_the_batch(env, monkeypatch, fault):
    """B14. Item 2 was committed, and then the path of the item raised, or answered with a text that is no JSON, or
    left the outcome empty, or named a word no table holds. In each, the batch stops: item 3 is `not_attempted` and
    was not sent, item 2 is not called `not_attempted`, and item 1 alone counts as created. Wrong build: any of the
    four taken for a refusal (the loop goes on, and the caller repeats an item that is in the store)."""
    with monkeypatch.context() as m:
        with arm_on(env, m):
            real, calls = env.srv._add_observation_via_owner, []

            def second_goes_wrong(params, outcome=None, flag_key=None):
                calls.append(params["claim"])
                text = real(params, outcome, flag_key)
                if len(calls) != 2:
                    return text
                outcome.clear()
                if fault == "raises":
                    raise RuntimeError("planted after the commit")
                if fault == "word_of_no_kind":
                    outcome["word"] = "a_word_nobody_knows"
                return "no json" if fault == "no_json" else json.dumps({"error": "planted"})

            m.setattr(env.srv, "_add_observation_via_owner", second_goes_wrong)
            reply = json.loads(env.call(BATCH, json.dumps(THREE(env))))
            assert observations(env) == 2 and len(calls) == 2
    first, second, third = rows(reply)
    assert first["status"] == "created" and third["status"] == "not_attempted", reply
    assert reply["created"] == 1 and "error" in second and second.get("status") != "not_attempted", reply
    if fault in ("raises", "no_json"):  # the item has no answer of its own: the batch says what is not known
        assert second["status"] == "unknown" and "may have been written" in second["error"], reply


def test_b14_the_words_of_a_failed_read_place_as_the_table_says(env):
    """B14. The five reasons about the call itself refuse one item; another store, an owner that does
    not know the read and one with no vector index stop the batch; every other failed read stops it too, and none is `unknown`. Wrong build: a failed
    read placed as `unknown` or as a refusal that lets the loop go on."""
    Fail = env.srv.InternalReadFailure
    place = env.srv._observation_read_outcome
    assert env.srv.OBSERVATION_READ_REFUSED_REASONS == READ_REFUSED_WORDS
    for cause in sorted(READ_REFUSED_WORDS):
        assert place(Fail("owner_refused", cause)) == ("refused", cause), cause
    for cause in sorted(NOT_SERVED_WORDS - {"owner_store_mismatch"}):
        assert place(Fail("owner_refused", cause)) == ("not_served", cause), cause
    assert place(Fail("owner_store_mismatch", "different")) == ("not_served", "owner_store_mismatch")
    for failure in (Fail("client_unavailable", "ImportError"), Fail("client_raised", "OSError"),
                    Fail("owner_unavailable", "timeout"), Fail("answer_unusable", ""),
                    Fail("owner_refused", "deadline_exceeded")):
        assert place(failure) == ("unavailable", None), failure


@pytest.mark.parametrize("claim,cause", [(123, "invalid_params"), (float("nan"), "request_not_serializable")],
                         ids=["a_number", "not_a_number"])
def test_b14_a_claim_the_read_does_not_take_is_refused_alone_and_item_3_is_written(env, monkeypatch, claim, cause):
    """B14. Nothing is patched: item 2 of 3 has a claim that is no text, and the real read refuses it. Its error names
    the cause and tells the caller to check the values; items 1 and 3 are written. Wrong builds: the refusal stops the
    batch; the remedy blames the builds first."""
    with monkeypatch.context() as m:
        with arm_on(env, m):
            reply = json.loads(env.call(BATCH, json.dumps(bp([item(1), item(2, claim=claim), item(3)]))))
            assert observations(env) == 2
    first, second, third = rows(reply)
    assert [first["status"], third["status"]] == ["created", "created"] and reply["created"] == 2, reply
    assert second["status"] == "rejected" and cause in second["error"], second
    assert second["remedy"].startswith("check the values of this call") and BATCH_FLAG in second["remedy"], second


# --- B15. the size limit --------------------------------------------------------------------------------------------------


def test_b15_fifty_items_pass(env, monkeypatch):
    """B15. Wrong build: a limit one too low."""
    with monkeypatch.context() as m:
        reply, _home, seen, _calls, _ = call_on(env, m, bp([item(n) for n in range(50)]))
    reply = json.loads(reply)
    assert reply["total"] == 50 and reply["created"] == 50 and seen == ASKED * 50, reply


def test_b15_fifty_one_items_are_refused_whole_before_any_request_or_vector(env, monkeypatch):
    """B15. One top-level `error` that names the limit, that nothing was written and the split; zero requests to the
    owner, zero vectors made. Wrong build: the limit checked after the url check (or after the first vector)."""
    with monkeypatch.context() as m:
        with arm_on(env, m) as (o, fake):
            before = store_rows(env.home)
            reply = json.loads(env.call(BATCH, json.dumps(bp([item(n) for n in range(51)]))))
            assert served(o) == [] and texts_made(fake) == [], (served(o), texts_made(fake))
            assert store_rows(env.home) == before
    assert list(reply) == ["error"], reply
    assert "51" in reply["error"] and "50" in reply["error"] and "nothing was written" in reply["error"], reply
    assert "split" in reply["error"].lower(), reply


def test_b15_fifty_one_items_with_a_bad_url_give_the_size_error(env, monkeypatch):
    """B15. The limit comes before the url check: the size error, no look-up of the host. Wrong build: the url's error."""
    payload = bp([item(n) for n in range(51)], url=f"https://{NX_HOST}/page")
    plain = json.loads(call_on(env, monkeypatch, bp([item(n) for n in range(51)]))[0])
    with monkeypatch.context() as m:
        hosts = count_lookups(m)
        reply = json.loads(call_on(env, m, payload)[0])
    assert reply == plain and "DNS" not in reply["error"] and hosts == [], (reply, hosts)


def test_b15_flag_off_takes_fifty_one(env, monkeypatch):
    """B15. The limit is enforced with the flag ON only. Wrong build: the limit in the direct path too."""
    with monkeypatch.context() as m:
        off, _home, _ = run_off(env, m, json.dumps(bp([bad(n) for n in range(51)])))
    reply = json.loads(off)
    assert "error" not in reply and reply["total"] == 51 and len(rows(reply)) == 51, reply


def test_b15_the_public_docstring_says_fifty_for_both_states(env):
    assert "Send at most 50 items per call" in env.srv.engram_add_observation_batch.__doc__


# --- B16. every text names the batch's flag --------------------------------------------------------------------------------

READ_WORDS = [("client_unavailable", "ImportError"), ("client_raised", "OSError"), ("owner_unavailable", "timeout"),
              ("owner_store_mismatch", "different"), ("owner_refused", "deadline_exceeded"),
              ("owner_refused", "unknown_operation"), ("owner_refused", "request_too_large"),
              ("owner_refused", "invalid_params"), ("owner_refused", "request_not_serializable"),
              ("owner_refused", "busy"), ("answer_unusable", "")]


def names_only_the_batch_flag(text) -> None:
    text = text if isinstance(text, str) else json.dumps(text)
    assert BATCH_FLAG in text, text
    assert SINGLE_FLAG not in text and "creates_via_owner" not in text and "updates_via_owner" not in text, text


@pytest.mark.parametrize("word,cause", READ_WORDS, ids=[f"{w}-{c}" for w, c in READ_WORDS])
def test_b16_each_failure_of_the_read_names_the_batch_flag_and_not_the_single_one(env, monkeypatch, word, cause):
    """B16. The six words of the read, and the causes with a text of their own, through a batch of one item.
    Wrong build: `_observation_read_refusal` still names the single tool's flag."""
    with monkeypatch.context() as m:
        with arm_on(env, m) as (o, _fake):
            m.setattr(env.srv, "_internal_read_via_owner",
                      lambda method, params: (None, env.srv.InternalReadFailure(word, cause)))
            reply = json.loads(env.call(BATCH, json.dumps(bp([item(1)]))))
            assert TOOL not in served(o)
    names_only_the_batch_flag(rows(reply)[0])


def via_owner(env, **kw):
    """The shared caller, as the batch calls it: the batch's key, and a set of blocks."""
    return json.loads(env.srv._tool_write_via_owner(TOOL, json.dumps({"claim": "x"}), blocks={},
                                                    flag_key=BATCH_FLAG, **kw))


def _no_client(env, m):
    m.setitem(sys.modules, "engramd_client", None)


def _client_raises(env, m):
    def boom(*a, **k):
        raise OSError("planted")

    m.setattr(env.ec, "socket_path_for_home", boom)


def _owner_gone(env, m):
    patch_client(env, m, read=lambda method, n, real: unavailable(env))


def _owner_of_another_store(env, m):
    m.setattr(env.core, "_owner_store_identity", lambda result: ("different", "the planted path"))


def _write_refused_with(reason):
    def install(env, m):
        patch_client(env, m, write=lambda method, n, real, kw: env.ec.Rejected(
            reason, "detail", "the owner's own remedy, naming engramd.observation_single_via_owner",
            request_id=kw.get("request_id")))
    return install


def _answer_lost_twice(env, m):
    patch_client(env, m, write=lambda method, n, real, kw: unavailable(env, kw.get("request_id"), "timeout"))


def _answer_unusable(env, m):
    patch_client(env, m, write=lambda method, n, real, kw: object())


WRITE_SITES = {
    "client_unavailable": _no_client, "client_raised": _client_raises, "owner_gone": _owner_gone,
    "another_store": _owner_of_another_store, "unknown_operation": _write_refused_with("unknown_operation"),
    "create_guard_unavailable": _write_refused_with("create_guard_unavailable"),
    "answer_lost_twice": _answer_lost_twice, "owner_answer_unusable": _answer_unusable}


@pytest.mark.parametrize("site", sorted(WRITE_SITES))
def test_b16_each_text_of_the_shared_caller_names_the_batch_flag(env, monkeypatch, site):
    """B16. Every way out of `_tool_write_via_owner` whose text names a flag (the unavailable reply's two lines, the
    other store, an owner that does not know the op, the owner's guard refusal, an answer that cannot be used), with
    the batch's key passed in. Wrong build: one text left behind on `_tool_write_flag_key(tool)`, or an owner's
    remedy passed on as it is (its `create_guard_unavailable` names the single tool's flag)."""
    with monkeypatch.context() as m:
        with arm_on(env, m):
            WRITE_SITES[site](env, m)
            reply = via_owner(env)
    names_only_the_batch_flag(reply)


def test_b16_the_create_guard_remedy_of_a_real_owner_names_the_batch_flag_in_the_row(env, monkeypatch):
    """B16. End to end, the owner's own words: a Python that cannot guard the index tables. They name the single
    tool's key; the row names the batch's. Wrong build: the owner's remedy shown as it is."""
    import engramd_owner
    with monkeypatch.context() as m:
        with arm_on(env, m):
            m.setattr(engramd_owner, "_set_shadow_table_guard", lambda conn, on: None)
            reply = json.loads(env.call(BATCH, json.dumps(bp([item(1)]))))
    [row] = rows(reply)
    assert row["reason"] == "create_guard_unavailable" and "Python 3.12" in row["remedy"], reply
    names_only_the_batch_flag(row)


@pytest.mark.parametrize("tool,flag,other", [(BATCH, BATCH_FLAG, SINGLE_FLAG), (TOOL, SINGLE_FLAG, BATCH_FLAG)])
def test_b16_a_real_refusal_of_a_vector_of_another_text_names_the_flag_of_the_tool_called(
        env, monkeypatch, tool, flag, other):
    """B16. The owner itself refuses a vector that is not of the row's text (`recipe_changed`). The core words that
    remedy for the creates; the caller of either observation tool must be told the key of the tool it called. Wrong
    build: the core's remedy shown as it is (it names `creates_via_owner`, which moves neither tool)."""
    with monkeypatch.context() as m:
        with arm_on(env, m, flags=(flag,)):
            real = env.ec.write

            def other_text(method, params, **kw):
                params["blocks"]["observation"]["text_sha256"] = "0" * 64
                return real(method, params, **kw)

            m.setattr(env.ec, "write", other_text)
            reply = json.loads(env.call(tool, json.dumps(bp([item(1)]) if tool == BATCH else tool_payload())))
            assert observations(env) == 0
    row = rows(reply)[0] if tool == BATCH else reply
    assert row["reason"] == "recipe_changed" and f"engramd.{flag} to false" in row["remedy"], reply
    assert "creates_via_owner" not in json.dumps(reply) and other not in json.dumps(reply), reply


def test_b16_the_sites_are_enumerated_no_text_keeps_the_tool_s_own_key(env):
    """B16. The two functions read the tool's own key once, at their top, and every text uses that one name. Wrong
    build: a text that asks `_tool_write_flag_key(tool)` again (a site with no case above)."""
    import inspect
    for fn in (env.srv._tool_write_via_owner, env.srv._tool_write_unavailable):
        source = inspect.getsource(fn)
        assert source.count("_tool_write_flag_key(") == 1, fn.__name__
    assert inspect.getsource(env.srv._tool_write_via_owner).count("engramd.{flag}") == 3
    assert inspect.getsource(env.srv._tool_write_unavailable).count("engramd.{flag}") == 2
    assert inspect.getsource(env.srv._observation_read_refusal).count("flag_key or") == 1


def test_b16_the_single_tool_keeps_its_own_key_in_every_text(env, monkeypatch):
    """B16, the other side: with no key passed the single tool's own key is named, as before."""
    with monkeypatch.context() as m:
        with arm_on(env, m, flags=(SINGLE_FLAG,)):
            _answer_unusable(env, m)
            reply = env.srv._tool_write_via_owner(TOOL, json.dumps({"claim": "x"}), blocks={})
    assert SINGLE_FLAG in reply and BATCH_FLAG not in reply, reply


# --- B17. committed and not confirmed: what counts as written ---------------------------------------------------------------


def lost_readback_with_id(env):
    return lambda method, n, real, kw: unconfirmed_ack(env, real) if n == 0 else None


def lost_readback_without_id(env):
    def write(method, n, real, kw):
        if n != 0:
            return None
        real()
        return env.ec.Rejected("readback_mismatch", "COMMITTED but UNVERIFIED", "inspect", request_id=kw.get("request_id"),
                               commit="committed_unverified")
    return write


def test_b17_an_unconfirmed_item_without_an_id_after_a_written_one_keeps_the_batch_s_answer(env, monkeypatch):
    """B17. Item 1 is written; item 2 commits, and its answer names no evidence row; item 3 is written. The batch answers
    with all three rows and the id of item 1. Wrong build: the missing id compared with the known one (the call ends in
    an error, the caller sees no row, and repeats items that are in the store)."""
    with monkeypatch.context() as m:
        with arm_on(env, m):
            second_only = lost_readback_without_id(env)
            patch_client(env, m, write=lambda method, n, real, kw: second_only(method, 0, real, kw) if n == 1 else None)
            reply = json.loads(env.call(BATCH, json.dumps(THREE(env))))
            assert observations(env) == 3
    assert "error" not in reply and reply["created"] == 2 and reply["total"] == 3, reply
    first, second, third = rows(reply)
    assert [first["status"], third["status"]] == ["created", "created"], reply
    assert second["status"] not in ("created", "not_attempted") and "COMMITTED" in json.dumps(second).upper(), second
    assert reply["evidence_id"] == first["evidence_id"] == third["evidence_id"], reply


def url_fails_now(env):
    real = socket.getaddrinfo

    def getaddrinfo(host, *a, **k):
        if host == "five.example.org":
            raise socket.gaierror(socket.EAI_NONAME, "no such name")
        return real(host, *a, **k)

    LATE.setattr(socket, "getaddrinfo", getaddrinfo)


def remove_row_and_fail_url(env):
    sql(env, "DELETE FROM nodes WHERE type = 'evidence' AND source_url = ?", (URL,))
    url_fails_now(env)


@pytest.mark.parametrize("name,fault", [("with_the_evidence_id", lost_readback_with_id),
                                        ("without_the_evidence_id", lost_readback_without_id)])
def test_b17_an_unconfirmed_item_counts_as_written_so_a_url_that_fails_later_is_no_top_level_error(
        env, monkeypatch, name, fault):
    """B17. Item 1 of 3 commits and is not confirmed, once with and once without the evidence id in its answer; then
    the evidence row is removed and the url fails its checks. No top-level error: item 1 says committed and not
    confirmed, items 2 and 3 carry their own errors. Wrong build: "nothing written" decided by counting `created`
    (the url's error comes back alone, over a committed item)."""
    with monkeypatch.context() as m:
        with arm_on(env, m):
            patch_client(env, m, write=fault(env))
            after_first(env, m, remove_row_and_fail_url, True)
            reply = json.loads(env.call(BATCH, json.dumps(THREE(env))))
    assert "error" not in reply and reply["created"] == 0 and reply["total"] == 3, reply
    first, second, third = rows(reply)
    assert first["status"] == "durability_indeterminate" and "committed" in first["error"], first
    assert "error" in second and "error" in third and second["index"] == 1 and third["index"] == 2, reply
    assert all(r.get("status") not in ("created", "not_attempted") for r in rows(reply)), reply
    if name == "with_the_evidence_id":
        assert "not found" in second["error"] and "not found" in third["error"], reply  # cited by the id it named
        assert reply["evidence_id"] is not None
    else:
        assert "Failed to create evidence node" in second["error"] and "Failed to create evidence node" in third["error"]
        assert reply["evidence_id"] is None


def test_b17_without_the_id_and_with_the_row_still_there_item_2_finds_it_by_its_url(env, monkeypatch):
    """B17. Item 1 committed and its answer named no evidence id; the row is there, so item 2 finds it by the url, and
    the top-level `evidence_id` is the one of the first item that was confirmed.
    Wrong build: the first item's (unconfirmed) answer taken as the row, or no id at all."""
    with monkeypatch.context() as m:
        with arm_on(env, m):
            patch_client(env, m, write=lost_readback_without_id(env))
            reply = json.loads(env.call(BATCH, json.dumps(THREE(env))))
            [row] = query(env.home, "SELECT id FROM nodes WHERE type = 'evidence' AND source_url = ?", (URL,))
    first, second, third = rows(reply)
    assert first["status"] == "durability_indeterminate", first
    assert second["status"] == third["status"] == "created" and reply["created"] == 2, reply
    assert second["evidence_id"] == row[0] == reply["evidence_id"], (reply, row)
    assert reply["evidence_created"] is False, reply


# --- B18. the warning about a degraded store ---------------------------------------------------------------------------------


def test_b18_the_warning_about_a_degraded_store_is_once_at_the_top_and_on_no_item(env, monkeypatch):
    """B18. The same replies ON and OFF, with the warning once at batch level. Wrong build: a warning on each item
    (the single path attaches it to each reply)."""
    monkeypatch.setattr(env.srv, "_walguard_degraded_banner", lambda *a, **k: "PLANTED WARNING")
    off, on, seen = same(env, monkeypatch, THREE(env))
    assert seen == ASKED * 3 and on["_walguard_warning"] == "PLANTED WARNING", on
    assert all("_walguard_warning" not in r for r in rows(on)), on
    assert json.dumps(on).count("PLANTED WARNING") == 1


def test_b18_the_warning_is_on_the_top_level_error_of_a_refused_list_too(env, monkeypatch):
    monkeypatch.setattr(env.srv, "_walguard_degraded_banner", lambda *a, **k: "PLANTED WARNING")
    reply = json.loads(call_on(env, monkeypatch, bp([item(n) for n in range(51)]))[0])
    assert reply["_walguard_warning"] == "PLANTED WARNING" and "error" in reply
