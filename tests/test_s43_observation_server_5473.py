"""S-4.3 cells for `engram_add_observation`, part 2 (#5473): what the agent sees from the server, flag ON
(`engramd.observation_single_via_owner`) against flag OFF.

Written BEFORE the implementation, from the cells of the contract (numbers in the docstrings are the cells' numbers).
A flag-ON cell first asserts that the owner was asked (and in which order), so it cannot pass on a server that ignores
the flag. Each docstring names the wrong build the cell is there to catch. The flag-OFF side of a comparison is the
direct path; that path is pinned to the recordings made before it was cut (`test_observation_recorded_5473.py`), and
the text of every OFF refusal here is compared with what the same call says alone.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import subprocess

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import ABSENT, OpenSpy, execute, ledger_rows, normalised, query, served, store_rows
from _s43_harness import env  # noqa: F401  (the module fixture)
from _s43_observation_harness import (
    ASKED, FLAG, GHOST_EV, GHOST_PN, MARK, NX_HOST, OTHER_EV, PLANTED_EV, READ, TOOL, Plant, both, count, counts,
    dns_stub, evidence_id_of, install_embedder, match, on_arm, rows_of, run_off, run_on, set_metadata, texts_made,
    tool_payload)
from test_s43_ask_server_5473 import _answers, _lost

__all__ = ["env"]

pytestmark = requires_linux_owner

S41 = "https://example.com/s41-0"  # a row the template holds
EVENT = "The pool will reopen in spring."
QUOTE = tool_payload()["quoted_text"]
CLAIM = tool_payload()["claim"]
TITLE = tool_payload()["title"]


@pytest.fixture(autouse=True)
def _dns(monkeypatch):
    dns_stub(monkeypatch)


# --- helpers ------------------------------------------------------------------------------------------------------


def evid(env, n=0) -> str:
    return evidence_id_of(env, f"https://example.com/s41-{n}")


def meta(raw):
    return lambda env: set_metadata(env.home, evid(env), raw)


def source_file(env, name="five-page.md") -> str:
    folder = env.base / "sources"
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_text(f"Header line.\n{QUOTE}\nFooter line.\n", encoding="utf-8")
    return "file://" + str(path)


def session(env):
    """A session marker and its transcript, in the current home."""
    folder = env.base / "sources"
    folder.mkdir(exist_ok=True)
    path = folder / "five-session.jsonl"
    path.write_text(json.dumps({"type": "user", "text": QUOTE}) + "\n", encoding="utf-8")
    (env.home / "sessions").mkdir(exist_ok=True)
    (env.home / "sessions" / "five-session.json").write_text(json.dumps(
        {"session_id": "five-session", "transcript_path": str(path), "started_at": "2026-07-10T12:00:00+00:00"}))


def config(**top):
    def setup(env):
        path = env.home / "config.json"
        cfg = json.loads(path.read_text()) if path.exists() else {}
        cfg.update(top)
        path.write_text(json.dumps(cfg), encoding="utf-8")
    return setup


def twin(env, **changes):
    """An observation with the claim of `tool_payload()` from another source, filed by the direct path."""
    reply = json.loads(env.call(TOOL, json.dumps(tool_payload(url="https://older.example.org/p", title="Older",
                                                             **changes))))
    assert reply["status"] == "created", reply
    return reply["observation_id"]


def chain(*setups):
    def run(env):
        for s in setups:
            s(env)
    return run


def sql(*statements):
    def setup(env):
        conn = sqlite3.connect(str(env.home / "knowledge.db"))
        try:
            for text, args in statements:
                assert conn.execute(text, args).rowcount >= 1, text
            conn.commit()
        finally:
            conn.close()
    return setup


def second_row_of_s41(env):
    env.srv._add_evidence_impl(url="https://twin.example.org/p", title="Twin")
    sql(("UPDATE nodes SET source_url = ? WHERE type = 'evidence' AND source_url = ?",
         (S41, "https://twin.example.org/p")))(env)


def same(env, monkeypatch, payload, **kw):
    """Run `payload` OFF and ON on two copies of one store. Asserts: the owner was asked in the fixed order, equal
    replies (key order and all) and equal stores. Returns (off, on) as dicts."""
    off, on, off_home, on_home, _off_fake, _on_fake, seen = both(env, monkeypatch, payload, **kw)
    assert seen == ASKED, seen
    assert normalised(on, on_home) == normalised(off, off_home)
    assert store_rows(on_home) == store_rows(off_home)
    return json.loads(off), json.loads(on)


def no_id_leak(reply: dict) -> None:
    assert "creates_via_owner" not in json.dumps(reply), reply


# --- 1. the same answers ON and OFF (the main cell) -------------------------------------------------------------------

_SIX = lambda env: [  # noqa: E731  every grade: same-source duplicate, same-source distinct, keyword same, three others
    match(1, 0.9, evid(env)), match(2, 0.7, evid(env)), match(3, None, evid(env), "keyword"),
    match(4, 0.8, OTHER_EV), match(5, 0.55, OTHER_EV), match(6, 0.45, OTHER_EV), match(7, None, OTHER_EV, "keyword"),
    match(8, 0.97, OTHER_EV), match(9, 0.5, OTHER_EV), match(10, 0.46, OTHER_EV), match(11, 0.47, OTHER_EV),
    match(12, 0.44, OTHER_EV), match(13, 0.43, OTHER_EV)]
_PRED = dict(is_predictive=True, predicted_event=EVENT, resolution_timeframe="by june")

def old_prediction(env):
    env.call(TOOL, json.dumps(tool_payload(url="https://older.example.org/p", title="Older",
                                           claim="An earlier claim about the pool.", **_PRED)))


C1 = [
    ("url_new", lambda env: tool_payload(), {}),
    ("url_reused", lambda env: tool_payload(url=S41), {}),
    ("by_id", lambda env: tool_payload(url="", title="", evidence_id=evid(env)), {}),
    ("session", lambda env: tool_payload(url="", title="", session_id="five-session", quote_type=None),
     dict(setup=session)),
    ("file_new", lambda env: tool_payload(url=source_file(env), title="a local page"), {}),
    ("pdf_url", lambda env: tool_payload(url="https://pdf.example.org/paper.pdf", title="A paper"), {}),
    ("predictive_new", lambda env: tool_payload(**_PRED), {}),
    ("predictive_new_reused_url", lambda env: tool_payload(url=S41, **_PRED), {}),
    ("predictive_linked", lambda env: tool_payload(claim="Another claim about the pool.", **_PRED),
     dict(setup=lambda env: env.call(TOOL, json.dumps(tool_payload(
         url="https://older.example.org/p", title="Older", claim="An earlier claim about the pool.", **_PRED))))),
    ("predictive_hint", lambda env: tool_payload(predicted_event=EVENT), {}),
    ("conflicts", lambda env: tool_payload(url="", title="", evidence_id=evid(env), evidence_type="pdf",
                                           original_url="https://orig.example.org/x"),
     dict(setup=meta(json.dumps({"evidence_type": "web_page", "original_url": "https://old.example.org/y"})))),
    ("metadata_merged", lambda env: tool_payload(url=S41, evidence_type="pdf", original_url="https://orig.example.org/x"),
     dict(setup=meta("{}"))),
    ("metadata_replaced", lambda env: tool_payload(url=S41, evidence_type="pdf"), dict(setup=meta("[1, 2]"))),
    ("mentions", lambda env: tool_payload(claim="Gia PLANT-name said the quantity rose nine percent."), {}),
    ("summary_and_keywords", lambda env: tool_payload(recall_summary="a short line", recall_keywords=["alpha", "beta"]), {}),
    ("summary_over_target", lambda env: tool_payload(recall_summary="s" * 150), {}),
    ("lifetime_given", lambda env: tool_payload(lifetime="LASTING"), {}),
    ("introspective", lambda env: tool_payload(source_class="introspective"), {}),
    ("hard_data", lambda env: tool_payload(quote_type="hard_data", claim="The count reached 99 in 2031."), {}),
    ("author_person", lambda env: tool_payload(standpoint_author_id=env.ids["person"]), {}),
    ("author_namespaced", lambda env: tool_payload(standpoint_author_id="orcid:0000-0001-2345-6789"), {}),
    ("standpoint_all", lambda env: tool_payload(
        standpoint_collection_id="collection-a", standpoint_override_tag="a-tag", standpoint_lineage="anthropic:opus",
        standpoint_architecture="human", fs_class="frozen"), {}),
    ("yellow_card", lambda env: tool_payload(), dict(setup=config(yellow_domains=[
        {"domain": "five.example.org", "reason": "planted", "engram_node": ""}]))),
    ("emb_observation_fails", lambda env: tool_payload(), dict(embedder=lambda t: t == CLAIM)),
    ("emb_evidence_fails", lambda env: tool_payload(), dict(embedder=lambda t: t == TITLE)),
    ("emb_prediction_fails", lambda env: tool_payload(**_PRED), dict(embedder=lambda t: t == EVENT)),
    ("emb_observation_fails_reused_url", lambda env: tool_payload(url=S41), dict(embedder=lambda t: t == CLAIM)),
    ("emb_all_fail", lambda env: tool_payload(**_PRED), dict(embedder="down")),
    ("emb_none", lambda env: tool_payload(**_PRED), dict(embedder="none")),
    ("similar_every_grade", lambda env: tool_payload(url=S41), dict(plant=Plant(_SIX))),
    ("similar_every_grade_new_url", lambda env: tool_payload(), dict(plant=Plant(_SIX))),
    ("similar_incomplete", lambda env: tool_payload(), dict(plant=Plant(lambda env: [], "keywords", "no_query_vector"))),
    ("similar_incomplete_with_list", lambda env: tool_payload(url=S41),
     dict(plant=Plant(_SIX, "semantic", "keyword_search_failed"))),
    ("similar_real_search", lambda env: tool_payload(), dict(setup=twin)),
    ("url_with_two_rows", lambda env: tool_payload(url=S41), dict(setup=second_row_of_s41)),
    ("metadata_same_value", lambda env: tool_payload(url=S41, evidence_type="pdf"),
     dict(setup=meta(json.dumps({"evidence_type": "pdf"})))),
    ("predictive_old_one_not_current", lambda env: tool_payload(claim="Another claim about the pool.", **_PRED),
     dict(setup=chain(old_prediction, sql((
         "UPDATE nodes SET is_current = 0 WHERE type = 'prediction' AND predicted_event = ?", (EVENT,)))))),
]


@pytest.mark.parametrize("name,payload,kw", C1, ids=[c[0] for c in C1])
def test_c1_the_same_answer_and_the_same_rows_on_and_off(env, monkeypatch, name, payload, kw):
    """(1, the main cell) Two copies of one store, one call each. Equal JSON text (ids and times aside) and equal
    rows. Wrong builds: a key moved or left out (`prediction_id`, `metadata_replaced`, a conflict shown as null); a
    failure block not rendered like today's; a hint graded from the read's evidence id; a list that holds the new
    observation (the search after the write)."""
    off, on = same(env, monkeypatch, payload(env), **kw)
    assert off["status"] == "created", off
    if name == "similar_real_search":
        assert on["similar_existing"] and on["observation_id"] not in [m["id"] for m in on["similar_existing"]], on
    if name == "mentions":
        assert on["person_mentions"], on
    # A rule both paths share is not seen by comparing them: these forms say the answer itself.
    if name == "url_with_two_rows":
        newest = query(env.home, "SELECT id FROM nodes WHERE type = 'evidence' AND source_url = ? "
                                 "ORDER BY created_at DESC, rowid DESC", (S41,))
        assert len(newest) == 2 and on["evidence_id"] == newest[0][0], on
    if name == "metadata_same_value":
        assert "evidence_type_conflict" not in on, on
    if name == "predictive_old_one_not_current":
        states = query(env.home, "SELECT is_current FROM nodes WHERE type = 'prediction' AND predicted_event = ? "
                                 "ORDER BY is_current", (EVENT,))
        assert [r[0] for r in states] == [0, 1], states
    if name.startswith("emb_") and name not in ("emb_none",):
        assert any(k.endswith("embedding_failure") for k in on), on


NULL_FIELDS = ["original_url", "evidence_type", "resolution_timeframe", "standpoint_author_id",
               "standpoint_collection_id", "standpoint_override_tag", "standpoint_lineage",
               "standpoint_architecture", "source_date", "domain"]


@pytest.mark.parametrize("field", NULL_FIELDS)
def test_c1b_a_null_in_an_optional_text_field_is_taken_and_stores_the_same_row(env, monkeypatch, field):
    """(1b) The direct path takes a null there; the op refuses one with a remedy that does not help. Wrong build:
    the null goes to the op as it is (the call is refused)."""
    off, on = same(env, monkeypatch, tool_payload(**{field: None}))
    assert on["status"] == "created", on


def committed_file(env) -> str:
    """The url of a file that is committed in a git repository of its own, so that its version is stored."""
    folder = env.base / "committed"
    path = folder / "page.md"
    if not path.exists():
        folder.mkdir()
        path.write_text(f"Header line.\n{QUOTE}\nFooter line.\n", encoding="utf-8")
        for args in (["init", "-q"], ["add", "page.md"],
                     ["-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-q", "-m", "page"]):
            subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True)
    return "file://" + str(path)


@pytest.mark.parametrize("form", ["url", "id"])
def test_c1c_the_version_of_a_committed_file_is_stored_as_today(env, monkeypatch, form):
    """(1) The commit and the hash of the cited file reach the stored row, by url and by id. Wrong build: one of the
    two left out of the request, or sent empty (every other source here has neither)."""
    url = committed_file(env)
    if form == "url":
        payload, setup = tool_payload(url=url, title="a local page"), None
    else:
        def setup(env):
            env.call(TOOL, json.dumps(tool_payload(url=url, title="a local page", claim="An earlier claim.")))
        env.arm()
        env.set_flag(ABSENT, key=FLAG)
        install_embedder(env, monkeypatch)
        setup(env)
        payload = tool_payload(url="", title="", evidence_id=evidence_id_of(env, url))
    _off, on = same(env, monkeypatch, payload, setup=setup)
    assert on["status"] == "created", on
    head = subprocess.run(["git", "-C", url[len("file://"):].rsplit("/", 1)[0], "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    [stored] = query(env.home, "SELECT metadata FROM nodes WHERE id = ?", (on["observation_id"],))
    assert head in stored[0] and '"content_hash"' in stored[0], stored


@pytest.mark.parametrize("cited_by", ["url", "id"])
@pytest.mark.parametrize("form", ["copy_outside_the_repository", "an_older_commit_named"])
def test_c1h_the_version_inputs_of_the_caller_reach_the_stored_row(env, monkeypatch, form, cited_by):
    """(1) `source_repo` with `repo_path` (the cited file is a copy outside the repository that holds it) and an
    explicit `git_sha`. Wrong build: one of the three dropped on the way, so that the copy is refused as not
    committed, or the newest commit is stored in place of the one the caller named. By url and by id, because the
    version is read at a different place for each."""
    committed = committed_file(env)[len("file://"):]
    folder = committed.rsplit("/", 1)[0]

    def git(*args):
        return subprocess.run(["git", "-C", folder, "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    named = git("rev-parse", "HEAD")
    if form == "copy_outside_the_repository":
        url, inputs = source_file(env, "page-copy.md"), dict(source_repo=folder, repo_path="page.md")
    else:
        git("commit", "-q", "--allow-empty", "-m", "a later commit")
        assert git("rev-parse", "HEAD") != named
        url, inputs = "file://" + committed, dict(git_sha=named)
    if cited_by == "url":
        payload, setup = tool_payload(url=url, title="a local page", **inputs), None
    else:
        def setup(env):
            env.call(TOOL, json.dumps(tool_payload(url=url, title="a local page", claim="An earlier claim.", **inputs)))
        env.arm()
        env.set_flag(ABSENT, key=FLAG)
        install_embedder(env, monkeypatch)
        setup(env)
        payload = tool_payload(url="", title="", evidence_id=evidence_id_of(env, url), **inputs)
    _off, on = same(env, monkeypatch, payload, setup=setup)
    assert on["status"] == "created", on
    [stored] = query(env.home, "SELECT metadata FROM nodes WHERE id = ?", (on["observation_id"],))
    assert named in stored[0] and '"content_hash"' in stored[0], stored


def test_c1d_the_domain_and_date_the_caller_gave_are_the_ones_stored(env, monkeypatch):
    """(1) Wrong build: the domain worked out from the url although the caller gave one; the date dropped."""
    _off, on = same(env, monkeypatch, tool_payload(domain="given.example.net", source_date="2026-01-02"))
    [row] = query(env.home, "SELECT source_domain, source_date FROM nodes WHERE id = ?", (on["evidence_id"],))
    assert tuple(row) == ("given.example.net", "2026-01-02"), tuple(row)


def test_c1e_the_outcome_of_the_search_goes_to_the_owner_as_the_read_gave_it(env, monkeypatch):
    """(1) The owner's stored reply says whether the list is complete. Wrong build: the request always says `full`."""
    plant = Plant(lambda env: [], "keywords", "no_query_vector")
    with monkeypatch.context() as m:
        _on, _home, _fake, seen = run_on(env, m, json.dumps(tool_payload()), plant=plant)
    sent = json.loads(dict(seen.calls)[TOOL]["payload_json"])
    assert sent["similar_outcome"] == {"ran": "keywords", "reason": "no_query_vector"}, sent["similar_outcome"]


def test_c1g_the_contradiction_alert_is_the_same_with_polarity_on(env, monkeypatch):
    """Wrong build: the alert asked with other matches, or only on the direct path."""
    monkeypatch.delenv("ENGRAM_NO_POLARITY", raising=False)
    monkeypatch.setattr(env.core._nli_classifier, "score_batch", lambda pairs, model: [0.99] * len(pairs))
    off, on = same(env, monkeypatch, tool_payload(), setup=config(polarity={"enabled": True}), plant=Plant(_SIX))
    assert "POLARITY_ALERT" in json.dumps(off) and "POLARITY_ALERT" in json.dumps(on)


@pytest.mark.parametrize("changes", [{}, dict(quote_type="bogus"), dict(standpoint_author_id=GHOST_PN)],
                         ids=["success", "free_refusal", "late_refusal"])
def test_c1f_the_warning_about_a_degraded_store_is_on_every_answer_as_today(env, monkeypatch, changes):
    """(1) Wrong build: the answer rebuilt on the server, or a refusal of the prepare step, without the warning."""
    monkeypatch.setattr(env.srv, "_walguard_degraded_banner", lambda *a, **k: "PLANTED WARNING")
    off, on, off_home, on_home, *_ = both(env, monkeypatch, tool_payload(**changes))
    assert json.loads(on)["_walguard_warning"] == "PLANTED WARNING", on
    assert normalised(on, on_home) == normalised(off, off_home)


# --- 2. every refusal of prepare, ON = OFF text for text ------------------------------------------------------------------

#: One wrong argument each, decided without the store.
FREE = {
    "not_bool": dict(is_predictive="false"),
    "recall_long": dict(recall_summary="r" * 300),
    "session_and_url": dict(session_id="five-session"),
    "session_unknown": dict(url="", title="", session_id="no-such-session"),
    "missing_claim": dict(claim=""),
    "bad_quote_type": dict(quote_type="bogus"),
    "bad_source_class": dict(source_class="bogus"),
    "bad_lineage": dict(standpoint_lineage="Bad Lineage"),
    "bad_arch": dict(standpoint_architecture="quantum"),
    "bad_fs_class": dict(fs_class="bogus"),
    "bad_lifetime": dict(lifetime="forever"),
    "bad_evidence_type": dict(evidence_type="bogus"),
    "nul_claim": dict(claim="a\x00b"),
    "no_source": dict(url="", title=""),
    "no_title": dict(title=""),
    "blank_url": dict(url="   "),
    "file_missing": dict(url="file:///no-such-folder-five/page.md", title="a local page"),
    "file_quote_absent": dict(url=lambda env: source_file(env), title="a local page",
                              quoted_text="A quote that is not in the file at all."),
    "short_quote": dict(quoted_text="short"),
}
#: Those that the direct path decides BEFORE its author gate; the others come after it there.
BEFORE_AUTHOR_GATE = {"not_bool", "recall_long", "session_and_url", "session_unknown", "missing_claim",
                      "bad_quote_type", "bad_source_class", "bad_lineage", "bad_arch"}
#: Those that need the store: the author, the id, the row of a url (so the checks of a NEW url).
LATE = {
    "author_shape": (dict(standpoint_author_id="John Smith"), {}),
    "author_dangling": (dict(standpoint_author_id=GHOST_PN), {}),
    "evidence_unknown_id": (dict(url="", title="", evidence_id=GHOST_EV), {}),
    "ev_short_quote": (dict(url="", title="", evidence_id="EVID", quoted_text="short"), {}),
    "bad_scheme": (dict(url="conversation://x"), {}),
    "bad_host": (dict(url=f"https://{NX_HOST}/page"), {}),
    "no_tld": (dict(url="https://localhost/page"), {}),
    "ev_file_quote_absent": (dict(url="", title="", evidence_id="FILEEV", quoted_text="A quote that is not in the file."),
                             {"setup": lambda env: env.call(TOOL, json.dumps(tool_payload(
                                 url=source_file(env), title="a local page")))}),
}


def resolve(env, changes: dict) -> dict:
    out = {}
    for key, value in changes.items():
        if callable(value):
            value = value(env)
        if value == "EVID":
            value = evid(env)
        if value == "FILEEV":
            value = evidence_id_of(env, source_file(env))
        out[key] = value
    return out


def refused_pair(env, monkeypatch, changes, kw, calls_on):
    """(off text, on text, on home) of one refused call; nothing is written on either path, and the owner is asked
    exactly `calls_on`."""
    before = store_rows(env.template)
    with monkeypatch.context() as m:
        setup = kw.get("setup")
        # the payload is resolved on the arm it runs on: a setup may make the row it names
        home = env.arm()
        env.set_flag(ABSENT, key=FLAG)
        install_embedder(env, m)
        if setup:
            setup(env)
        text = json.dumps(tool_payload(**resolve(env, changes)))
        off = env.call(TOOL, text)
        off_rows = store_rows(home)
    with monkeypatch.context() as m:
        on, on_home, _fake, seen = run_on(env, m, text, setup=setup)
    assert seen == calls_on, seen
    assert json.loads(off).get("error") and json.loads(on).get("error"), (off, on)
    assert normalised(on, on_home) == normalised(off, home)
    assert store_rows(on_home) == off_rows
    if not setup:
        assert off_rows == before
    return normalised(off, home), normalised(on, on_home)


@pytest.mark.parametrize("name", sorted(FREE))
def test_c2_a_refusal_that_needs_no_store_is_the_same_text_and_never_reaches_the_owner(env, monkeypatch, name):
    """(2) ON = OFF text for text, nothing written, and no request at all (no ping, no read). Wrong build: the
    store-free check made after the read (a request reaches the owner), or worded differently."""
    refused_pair(env, monkeypatch, FREE[name], {"setup": session} if name == "session_and_url" else {}, [])


@pytest.mark.parametrize("name", sorted(LATE))
def test_c2_a_refusal_that_needs_the_store_is_the_same_text_after_one_read(env, monkeypatch, name):
    """(2) ON = OFF text for text. The read was made (and only it); the write was not. Wrong build: a refusal worded
    by the server from the read, not as today; or a request for the write after it."""
    changes, kw = LATE[name]
    refused_pair(env, monkeypatch, changes, kw, ["ping", READ])


@pytest.mark.parametrize("author", [GHOST_PN, "John Smith"])
@pytest.mark.parametrize("name", sorted(FREE))
def test_c2_a_wrong_author_and_a_store_free_mistake_name_the_store_free_one_ON_and_todays_answer_OFF(
        env, monkeypatch, name, author):
    """(2, pairs) ON: the store-free mistake is named and no request reaches the owner (the author, which needs the
    store, waits). OFF: today's answer, which is the author's for a mistake the direct path checks after its gate.
    Wrong build: an author gate that still stands before the store-free checks."""
    setup = {"setup": session} if name == "session_and_url" else {}
    alone_off, alone_on = refused_pair(env, monkeypatch, FREE[name], setup, [])
    with monkeypatch.context() as m:
        home = env.arm()
        env.set_flag(ABSENT, key=FLAG)
        install_embedder(env, m)
        if setup:
            setup["setup"](env)
        pair = {**FREE[name], "standpoint_author_id": author}
        text = json.dumps(tool_payload(**resolve(env, pair)))
        off = env.call(TOOL, text)
    with monkeypatch.context() as m:
        on, on_home, _fake, seen = run_on(env, m, text, setup=setup.get("setup"))
    assert seen == [], seen
    assert normalised(on, on_home) == alone_on
    if name in BEFORE_AUTHOR_GATE:
        assert normalised(off, home) == alone_off
    else:
        assert "standpoint_author_id" in json.loads(off)["error"], off  # today: the author is named first


def test_c2b_a_url_with_a_row_that_would_fail_its_checks_now_is_still_reused(env, monkeypatch):
    """(2b) A url is not validated again once it has a row. Wrong build: the url checks made before the read, or for
    a url that has a row."""
    url = f"https://{NX_HOST}/old-page"

    def plant_row(env):
        execute(env.home, "INSERT INTO nodes (id, type, created_at, source_url, source_title, source_domain, "
                          "source_accessed, metadata, source_type) VALUES (?, 'evidence', "
                          "'2026-01-01T00:00:00+00:00', ?, 'Old page', ?, '2026-01-01T00:00:00+00:00', '{}', 'web_page')",
                (PLANTED_EV, url, NX_HOST))

    off, on = same(env, monkeypatch, tool_payload(url=url, title="Old page"), setup=plant_row)
    assert on["evidence_id"] == PLANTED_EV and on["status"] == "created", on


def test_c2c_an_unknown_evidence_id_says_the_same_with_no_vector(env, monkeypatch):
    """(2c) No vector at all (no embedder): the same text as with a vector. Wrong build: a refusal that depends on
    the claim's vector having been made."""
    payload = tool_payload(url="", title="", evidence_id=GHOST_EV)
    texts = []
    for embedder in (None, "none"):
        with monkeypatch.context() as m:
            on, home, _fake, seen = run_on(env, m, json.dumps(payload), embedder=embedder)
        assert seen == ["ping", READ], seen
        texts.append(normalised(on, home))
    with monkeypatch.context() as m:
        off, off_home, _ = run_off(env, m, json.dumps(payload))
    assert texts[0] == texts[1] == normalised(off, off_home), texts


def test_c2d_with_the_hard_gate_off_the_author_is_a_warning_only_and_no_request_names_it(env, monkeypatch):
    """(2d) `author_id_hard_gate` false: a display name is a warning; a dangling pn is no refusal; the read is asked
    with a null author (its `current` and `hint` are not used). Wrong build: the author is sent, or refused."""
    gate_off = config(standpoint={"author_id_hard_gate": False})
    for author in ("John Smith", GHOST_PN):
        off, on, off_home, on_home, _a, _b, seen = both(
            env, monkeypatch, tool_payload(standpoint_author_id=author), setup=gate_off)
        assert seen == ASKED and normalised(on, on_home) == normalised(off, off_home), seen
        read = dict(seen.calls)[READ]
        assert read["author_id"] is None, read
        said = json.loads(on)
        assert said["status"] == "created" and (("warnings" in said) == (author == "John Smith")), said


# --- 3. opens of the store in the server --------------------------------------------------------------------------------


def test_c3_the_server_opens_the_store_zero_times_over_success_refusal_and_lost_answer(env, monkeypatch):
    """(3) Flag ON: no connection to knowledge.db is opened on the server's thread, for a created observation, a
    refusal that needed the read, and an answer that was lost (and the call sent again). Control: OFF opens more than
    0. Wrong build: one of the direct path's opens (the author gate, the plan, the main connection) left in."""
    with monkeypatch.context() as m:
        env.arm()
        env.set_flag(ABSENT, key=FLAG)
        install_embedder(env, m)
        spy = OpenSpy(env, m)
        env.call(TOOL, json.dumps(tool_payload()))
        assert spy.records, "the spy cannot see a flag-OFF open"
    with monkeypatch.context() as m:
        with on_arm(env, m) as (o, _fake):
            spy = OpenSpy(env, m)
            good = json.loads(env.call(TOOL, json.dumps(tool_payload())))
            refused = json.loads(env.call(TOOL, json.dumps(tool_payload(standpoint_author_id=GHOST_PN))))
            _answers(env, m, _lost(env, o))
            lost = json.loads(env.call(TOOL, json.dumps(tool_payload(url=S41, claim="A third claim about the page."))))
        assert good["status"] == "created" and "error" in refused and lost["status"] == "created", (good, refused, lost)
        assert spy.records == [], spy.records


ROUTES = C1 + [
    ("committed_file", lambda env: tool_payload(url=committed_file(env), title="a local page"), {}),
    ("copy_outside_the_repository", lambda env: tool_payload(
        url=source_file(env, "page-copy.md"), title="a local page",
        source_repo=committed_file(env)[len("file://"):].rsplit("/", 1)[0], repo_path="page.md"), {}),
]


@pytest.mark.parametrize("name,payload,kw", ROUTES, ids=[c[0] for c in ROUTES])
def test_c3b_no_form_of_the_call_makes_the_server_open_the_store(env, monkeypatch, name, payload, kw):
    """(3) The same count, for every form of the table of (1) and two forms with a stored version: each takes its own
    way through the preparation. Wrong build: an open left on one way only (a row cited by id, a session, a file, a
    prediction), which the three calls of the cell above do not take."""
    body, kw = json.dumps(payload(env)), dict(kw)
    plant = kw.pop("plant", None)
    with monkeypatch.context() as m:
        with on_arm(env, m, **kw) as (o, _fake):
            if plant:
                plant.on(env, m)
            spy = OpenSpy(env, m)
            reply = json.loads(env.call(TOOL, body))
            assert served(o) == ASKED, served(o)
            assert reply["status"] == "created", reply
            assert spy.records == [], spy.records


# --- 4. the promised one: the embedder is down and the first answer is lost ----------------------------------------------


def test_c4_embedder_down_first_answer_lost_one_observation_and_both_sends_are_equal_byte_for_byte(env, monkeypatch):
    """(4) The blocks are made once, before the first send: the resend carries the same request, byte for byte, and
    the store holds one observation. Wrong build: the blocks made again for the resend (a revive and a retry give
    another failure block)."""
    with on_arm(env, monkeypatch, embedder="down") as (o, fake):
        before = count(env.home, "observation_factual")
        _answers(env, monkeypatch, _lost(env, o))
        reply = json.loads(env.call(TOOL, json.dumps(tool_payload(**_PRED))))
        ops = [p for method, p in o.seen if method == TOOL]
        assert len(ops) == 2, served(o)
        assert json.dumps(ops[0], sort_keys=True) == json.dumps(ops[1], sort_keys=True)
        assert count(env.home, "observation_predictive") == 1 and count(env.home, "observation_factual") == before
    assert reply["status"] == "created" and reply["embedding_failure"], reply


# --- 5. model runs --------------------------------------------------------------------------------------------------------


def test_c5_a_call_makes_no_more_model_runs_than_off_and_a_store_free_refusal_none(env, monkeypatch):
    """(5) The same texts are embedded ON as OFF, and never more often: a plain claim is embedded once ON (its probe
    vector serves as the observation's own, since the stored text is the claim), twice OFF; a call with recall fields
    as often as OFF (the stored text is another). A reused url embeds no title. A store-free refusal embeds nothing.
    Wrong build: the claim or the title embedded an extra time; a model run before a store-free check."""
    plain = tool_payload()
    fields = tool_payload(recall_summary="a short line", recall_keywords=["alpha", "beta"])
    for payload, equal in ((plain, False), (fields, True), (tool_payload(url=S41), False)):
        off, on, _oh, _nh, off_fake, on_fake, seen = both(env, monkeypatch, payload)
        assert seen == ASKED
        a, b = texts_made(off_fake), texts_made(on_fake)
        assert set(a) == set(b) and len(b) <= len(a), (a, b)
        if equal:
            assert sorted(a) == sorted(b), (a, b)
        if payload["url"] == S41:
            assert TITLE not in b, b
    off, on, _oh, _nh, off_fake, on_fake, seen = both(env, monkeypatch, tool_payload(quote_type="bogus"))
    assert texts_made(off_fake) == texts_made(on_fake) == [] and seen == [], seen


def test_c5b_the_embedding_epoch_is_read_before_any_vector_is_made(env, monkeypatch):
    """(5) A model that changes while the vector is made must be refused by the owner, not stored under the new epoch:
    so the epoch is taken BEFORE the first vector, as the lesson tool does. Wrong build: the epoch is read after the
    probe vector, or after the vectors of the write."""
    import engram_embedding_publish as publish
    order = []
    real_epoch = publish.current_epoch
    with on_arm(env, monkeypatch) as (o, _fake):
        real_probe = env.core._similarity_probe_vector
        real_block = env.core.prepare_write_embedding
        monkeypatch.setattr(publish, "current_epoch", lambda *a, **k: (order.append("epoch"), real_epoch(*a, **k))[1])
        monkeypatch.setattr(env.core, "_similarity_probe_vector",
                            lambda *a, **k: (order.append("vector"), real_probe(*a, **k))[1])
        monkeypatch.setattr(env.core, "prepare_write_embedding",
                            lambda *a, **k: (order.append("vector"), real_block(*a, **k))[1])
        reply = json.loads(env.call(TOOL, json.dumps(tool_payload(recall_summary="a short line"))))
    assert reply["status"] == "created", reply
    assert "epoch" in order and "vector" in order and order.index("epoch") < order.index("vector"), order


def test_c5c_an_epoch_that_cannot_be_read_does_not_stop_the_call_and_sends_no_probe_vector(env, monkeypatch):
    """(5) The epoch is only for the probe vector's write block. Without it the call still succeeds, and the
    observation's vector is made by the write step (the claim is embedded by it, not taken from the search). Wrong build:
    the call is refused, or a block with no epoch is sent."""
    import engram_embedding_publish as publish

    def broken(*a, **k):
        raise OSError("no epoch")

    with on_arm(env, monkeypatch) as (o, fake):
        monkeypatch.setattr(publish, "current_epoch", broken)
        reply = json.loads(env.call(TOOL, json.dumps(tool_payload())))
        made = texts_made(fake)
    assert reply["status"] == "created", reply
    assert made.count(CLAIM) >= 2, made  # the search's, then the write step's own (once only when the probe is taken over)


# --- 6. capitals, edge spaces, non-Latin letters --------------------------------------------------------------------------


def test_c6_a_claim_with_capitals_edge_spaces_and_non_latin_letters_gets_the_full_similar_list(env, monkeypatch):
    """(6) The text lent with the read is exactly the claim that is sent. Wrong build: a lent text that is stripped or
    lower-cased (the owner refuses the whole read). A lower-case fixture hid this once."""
    claim = "  Die Stra\u00dfe nach \u6771\u4eac was BUILT in 1958, says \u00dcber Tower  "
    off, on = same(env, monkeypatch, tool_payload(claim=claim), setup=lambda env: twin(env, claim=claim))
    assert on["similar_existing"] and "similar_existing_incomplete" not in on, on


# --- 7. every failure word of the read ------------------------------------------------------------------------------------

WORDS = [("client_unavailable", "ImportError"), ("client_raised", "OSError"), ("owner_unavailable", "timeout"),
         ("owner_store_mismatch", "different"), ("owner_refused", "deadline_exceeded"), ("answer_unusable", "")]


def refusal_for(env, monkeypatch, word, cause):
    with on_arm(env, monkeypatch) as (o, _fake):
        before = store_rows(env.home)
        monkeypatch.setattr(env.srv, "_internal_read_via_owner",
                            lambda method, params: (None, env.srv.InternalReadFailure(word, cause)))
        reply = json.loads(env.call(TOOL, json.dumps(tool_payload())))
        assert TOOL not in served(o), served(o)
        assert store_rows(env.home) == before
    return reply


@pytest.mark.parametrize("word,cause", WORDS, ids=[w for w, _ in WORDS])
def test_c7_each_failure_word_of_the_read_refuses_the_call_and_names_this_flag(env, monkeypatch, word, cause):
    """(7) No write, no second path, and the flag the reply names is `observation_single_via_owner`. Wrong build: the
    write goes on without the facts; the reply names `creates_via_owner`."""
    reply = refusal_for(env, monkeypatch, word, cause)
    assert reply.get("error") and reply.get("remedy"), reply
    assert FLAG in json.dumps(reply), reply
    no_id_leak(reply)
    assert "nothing was written" in json.dumps(reply).lower(), reply


def test_c7_the_six_words_have_six_sentences_and_six_remedies(env, monkeypatch):
    """(7) Each word its own sentence and remedy. Wrong build: one text for all of them."""
    replies = [refusal_for(env, monkeypatch, word, cause) for word, cause in WORDS]
    assert len({r["error"] for r in replies}) == 6, [r["error"] for r in replies]
    assert len({r["remedy"] for r in replies}) == 6, replies


def test_c7_an_owner_that_does_not_know_the_read_says_restart_it_or_switch_this_flag_off(env, monkeypatch):
    """(7) `owner_refused` + `unknown_operation`. Wrong build: the client's own remedy, which names no flag."""
    reply = refusal_for(env, monkeypatch, "owner_refused", "unknown_operation")
    text = json.dumps(reply)
    assert "restart the owner" in text and f"engramd.{FLAG} to false" in text, reply
    no_id_leak(reply)


@pytest.mark.parametrize("claim,cause", [(123, "invalid_params"), (float("nan"), "request_not_serializable")],
                         ids=["a_number", "not_a_number"])
def test_c7_a_claim_the_read_does_not_take_says_check_the_values_first(env, monkeypatch, claim, cause):
    """(7) Nothing is patched: the claim is no text, and the real read refuses it. The reply names the cause and this
    tool's own flag, and nothing is written. Wrong build: the remedy blames the builds first."""
    with on_arm(env, monkeypatch) as (o, _fake):
        before = store_rows(env.home)
        reply = json.loads(env.call(TOOL, json.dumps(tool_payload(claim=claim))))
        assert TOOL not in served(o) and store_rows(env.home) == before, served(o)
    assert reply["status"] == "rejected" and cause in reply["error"], reply
    assert reply["remedy"].startswith("check the values of this call") and f"engramd.{FLAG} to false" in reply["remedy"], reply


def test_c7_a_refused_read_carries_the_warning_about_a_degraded_store(env, monkeypatch):
    """(7) Wrong build: the one refusal the server words itself leaves the warning out."""
    monkeypatch.setattr(env.srv, "_walguard_degraded_banner", lambda *a, **k: "PLANTED WARNING")
    assert refusal_for(env, monkeypatch, *WORDS[0])["_walguard_warning"] == "PLANTED WARNING"


GOOD_AUTHOR = {"shape_ok": True, "current": True, "hint": None}
BAD_FACTS = {
    "no_author_key": (True, lambda a: a.pop("author")),
    "author_null_though_sent": (True, lambda a: a.update(author=None)),
    "author_a_list": (True, lambda a: a.update(author=[GOOD_AUTHOR])),
    "author_without_current": (True, lambda a: a.update(author={"shape_ok": True, "hint": None})),
    "author_though_none_sent": (False, lambda a: a.update(author=GOOD_AUTHOR)),
    "no_evidence_key": (False, lambda a: a.pop("evidence")),
    "evidence_a_list": (False, lambda a: a.update(evidence=[])),
    "evidence_without_url": (False, lambda a: a.update(evidence={"id": OTHER_EV})),
    "evidence_without_id": (False, lambda a: a.update(evidence={"source_url": S41})),
}


@pytest.mark.parametrize("name", sorted(BAD_FACTS))
def test_c7_an_answer_without_its_promised_facts_refuses_the_call_and_is_not_read_as_no_such_row(
        env, monkeypatch, name):
    """(7) Wrong build: the call raises on the odd answer, or takes a missing fact for "no such row"."""
    with_author, spoil = BAD_FACTS[name]
    payload = tool_payload(standpoint_author_id=env.ids["person"] if with_author else "")
    with on_arm(env, monkeypatch) as (o, _fake):
        real, before = env.srv._internal_read_via_owner, store_rows(env.home)

        def odd(method, params):
            answer, failure = real(method, params)
            assert failure is None, failure
            spoil(answer)
            return answer, None

        monkeypatch.setattr(env.srv, "_internal_read_via_owner", odd)
        reply = json.loads(env.call(TOOL, json.dumps(payload)))
        assert TOOL not in served(o) and store_rows(env.home) == before, served(o)
    assert reply["status"] == "rejected" and reply["reason"] == "answer_unusable", reply


# --- 8. every refusal of the op reaches the agent with its remedy -----------------------------------------------------------

OP_WORDS = ["invalid_field", "unexpected_prediction_block", "author_not_current", "author_outside_form",
            "config_unreadable", "evidence_vanished", "no_block_for_role", "unknown_role", "recipe_changed",
            "epoch_changed", "changed_concurrently", "invalid_blocks", "invalid_params", "create_guard_unavailable",
            "tool_write_runtime_unavailable"]


@pytest.mark.parametrize("word", OP_WORDS)
def test_c8_a_refusal_of_the_op_reaches_the_agent_with_its_remedy_and_names_no_other_flag(env, monkeypatch, word):
    """(8) The owner's own remedy is shown, and nothing names `creates_via_owner`. Wrong build: the flag of the other
    creates in the text; the remedy lost."""
    with on_arm(env, monkeypatch) as (o, _fake):
        monkeypatch.setattr(env.ec, "write", lambda method, params, **kw: env.ec.Rejected(
            word, f"detail of {word}", f"REMEDY-{word}", request_id=kw.get("request_id")))
        reply = json.loads(env.call(TOOL, json.dumps(tool_payload())))
    assert reply["status"] == "rejected" and reply["reason"] == word, reply
    assert f"REMEDY-{word}" in reply["remedy"], reply
    no_id_leak(reply)


def test_c8_an_owner_that_does_not_know_the_op_is_told_to_restart_or_switch_this_flag_off(env, monkeypatch):
    """(8) `unknown_operation` on the write. Wrong build: the remedy names `creates_via_owner`."""
    with on_arm(env, monkeypatch) as (o, _fake):
        monkeypatch.setattr(env.ec, "write", lambda method, params, **kw: env.ec.Rejected(
            "unknown_operation", "no such op", "the client's own remedy", request_id=kw.get("request_id")))
        reply = json.loads(env.call(TOOL, json.dumps(tool_payload())))
    assert f"engramd.{FLAG} to false" in reply["remedy"] and "restart the owner" in reply["remedy"], reply
    no_id_leak(reply)


def test_c8_a_real_refusal_of_the_owner_an_author_retired_between_the_read_and_the_write(env, monkeypatch):
    """(8) The owner checks the author again under its lock. The remedy is the op's own; nothing is written. Wrong
    build: the remedy is lost or names another flag."""
    with on_arm(env, monkeypatch) as (o, _fake):
        real = env.srv._internal_read_via_owner
        person = env.ids["person"]

        def retire_after_read(method, params):
            got = real(method, params)
            execute(env.home, "UPDATE nodes SET is_current = 0 WHERE id = ?", (person,))
            return got

        monkeypatch.setattr(env.srv, "_internal_read_via_owner", retire_after_read)
        before = counts(env.home)
        reply = json.loads(env.call(TOOL, json.dumps(tool_payload(standpoint_author_id=person))))
        assert counts(env.home) == before
    assert reply["reason"] == "author_not_current" and "current person node" in reply["remedy"], reply
    no_id_leak(reply)


def test_c8_a_committed_write_with_no_reply_names_the_search_not_the_owners_remedy(env, monkeypatch):
    """(8) `committed_reply_unbuildable` has no id: the answer names the search for the claim, and the owner's own
    remedy ("read the current state back") does not come through. Wrong build: the owner's remedy shown."""
    with on_arm(env, monkeypatch) as (o, _fake):
        monkeypatch.setattr(env.ec, "write", lambda method, params, **kw: env.ec.Rejected(
            "committed_reply_unbuildable", "the reply could not be built", "read the current state back",
            request_id=kw.get("request_id"), commit="committed"))
        reply = json.loads(env.call(TOOL, json.dumps(tool_payload())))
    assert "engram_query" in reply["remedy"] and "claim" in reply["remedy"], reply
    assert "read the current state back" not in reply["remedy"], reply
    assert "already committed" in reply["error"], reply
    no_id_leak(reply)


def test_c8_the_shared_caller_names_this_flag_and_keeps_every_other_tools_flag(env):
    """(8) Two traps of the shared caller. The flag of this tool is its own; the other creates keep theirs. Wrong
    build: `_tool_write_flag_key` answers `creates_via_owner` for the observation tool (it is in CREATE_WRITES)."""
    assert env.srv._tool_write_flag_key(TOOL) == FLAG
    assert env.srv._tool_write_flag_key("engram_ask") == "creates_via_owner"
    assert env.srv._tool_write_flag_key("engram_update_task") == "updates_via_owner"


def test_c8_the_blocks_go_under_blocks_and_a_call_without_them_is_refused(env, monkeypatch):
    """(8) The caller's set of blocks is sent under `blocks`, never under `embedding` (the owner refuses that by
    name), and the request holds exactly payload_json, request_id and blocks. A call without blocks is refused before
    anything is sent, and never makes a block itself. Wrong build: the block under `embedding`; a fall through to
    the create's own block."""
    with on_arm(env, monkeypatch) as (o, _fake):
        reply = json.loads(env.call(TOOL, json.dumps(tool_payload(**_PRED))))
        [params] = [p for method, p in o.seen if method == TOOL]
        assert set(params) == {"payload_json", "request_id", "blocks"}, sorted(params)
        assert set(params["blocks"]) == {"observation", "evidence", "prediction"}, sorted(params["blocks"])
        assert reply["status"] == "created", reply
        o.seen.clear()
        made = []
        monkeypatch.setattr(env.srv, "_create_embedding_block", lambda *a, **k: made.append(a) or ({}, None))
        refused = json.loads(env.srv._tool_write_via_owner(TOOL, json.dumps({"claim": "x"})))
        assert refused["status"] == "rejected" and not made and TOOL not in served(o), (refused, served(o))
        no_id_leak(refused)


def test_c8_the_request_is_exactly_the_closed_set_of_fields_and_never_what_the_owner_works_out(env, monkeypatch):
    """(8) The op's payload holds exactly `OBSERVATION_OP_FIELDS`. Wrong build: a field of the direct path's write
    sent along (`confidence`, `quote_verified`, `evidence_metadata`, `evidence_new`), or one left out."""
    with on_arm(env, monkeypatch) as (o, _fake):
        env.call(TOOL, json.dumps(tool_payload()))
        [params] = [p for method, p in o.seen if method == TOOL]
    sent = json.loads(params["payload_json"])
    assert set(sent) == set(env.srv._observation_mod.OBSERVATION_OP_FIELDS), sorted(sent)
    assert not set(sent) & {"confidence", "quote_verified", "evidence_metadata", "evidence_new"}


def test_c8_a_reused_url_sends_its_title_and_no_evidence_block_and_an_id_sends_the_url_it_was_checked_against(env, monkeypatch):
    """(8) The two forms of the evidence in the request. Wrong build: the evidence block made for a row that exists;
    the title dropped from the url form; the url dropped from the id form."""
    with on_arm(env, monkeypatch) as (o, _fake):
        env.call(TOOL, json.dumps(tool_payload(url=S41)))
        env.call(TOOL, json.dumps(tool_payload(url="", title="", evidence_id=evid(env), claim="Another claim.")))
        ops = [p for method, p in o.seen if method == TOOL]
    first, second = (json.loads(p["payload_json"]) for p in ops)
    assert first["evidence_form"] == "url" and first["evidence_id"] == "" and first["evidence_title"] == TITLE, first
    assert "evidence" not in ops[0]["blocks"], sorted(ops[0]["blocks"])
    assert second["evidence_form"] == "id" and second["evidence_url"] == S41 and second["evidence_title"] == "", second
    assert second["evidence_domain"] == "" and second["evidence_source_date"] == "", second


# --- 9. the answer raises after the commit -----------------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["_observation_answer", "_observation_tail"])
def test_c9_an_answer_that_cannot_be_built_after_the_commit_still_names_the_ids_and_says_not_to_repeat(
        env, monkeypatch, where):
    """(9) The rows are there. The reply names them, says it is written and the hints could not be built, and says not
    to repeat the call. Wrong build: an error with no id (the agent repeats and makes a second observation)."""
    with on_arm(env, monkeypatch) as (o, _fake):
        mod = env.srv._observation_mod

        def boom(*a, **k):
            raise RuntimeError("planted failure")

        monkeypatch.setattr(mod, where, boom)
        reply = json.loads(env.call(TOOL, json.dumps(tool_payload(**_PRED))))
        [(obs_id, *_)] = rows_of(env.home, "observation_predictive")[-1:]
        ev_id = evidence_id_of(env, tool_payload()["url"])
    text = json.dumps(reply)
    assert count(env.home, "observation_predictive") == 1 and obs_id in text and ev_id in text, reply
    assert "written" in text and "hints could not be built" in text and "do not repeat" in text.lower(), reply
    assert reply.get("prediction_id") and "planted failure" not in text, reply


def test_c9_an_anchoring_line_that_cannot_be_written_does_not_cost_the_answer(env, monkeypatch):
    """(9) The line is written after the commit. Wrong build: its error leaves the tool, with no id."""
    def boom(*a, **k):
        raise OSError("planted failure")

    with on_arm(env, monkeypatch):
        monkeypatch.setattr(env.srv._observation_mod, "_write_anchoring_log", boom)
        reply = json.loads(env.call(TOOL, json.dumps(tool_payload())))
    assert reply["status"] == "created" and reply["observation_id"], reply


def _anchoring_lines(env) -> list:
    """The lines of the anchoring log now (the template's own lines are in it already)."""
    path = env.home / "anchoring_advisory.jsonl"
    return path.read_text().splitlines() if path.exists() else []


# --- 10. the read-back fails ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("verdict,status", [("not_durable", "failed_not_durable"),
                                            ("indeterminate", "durability_indeterminate")])
def test_c10_a_read_back_that_fails_gives_the_closed_failure_answer_with_roles_and_no_event(
        env, monkeypatch, verdict, status):
    """(10) The ids this call made, each with its role, one sentence for the whole call, no event, and the anchoring
    line still written once with the reply's confidence. Wrong build: the success answer; an event for a write that
    did not verify; no anchoring line."""
    with on_arm(env, monkeypatch) as (o, _fake):
        monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_verdict", lambda self, *a, **k: verdict)
        events = []
        mod = env.srv._observation_mod
        monkeypatch.setattr(mod, "emit_if_initialized", lambda **kw: events.append(kw) or "uid")
        start = len(_anchoring_lines(env))
        reply = json.loads(env.call(TOOL, json.dumps(tool_payload())))
        lines = [json.loads(l) for l in (env.home / "anchoring_advisory.jsonl").read_text().splitlines()]
        lines = lines[start:]
    assert reply["status"] == status and events == [], (reply, events)
    roles = {c["role"]: c["id"] for c in reply["created"]}
    assert set(roles) == {"observation", "evidence"}, reply
    assert [l["node_id"] for l in lines] == [roles["observation"]] and lines[0]["confidence"] == 0.7, lines
    assert "similar_existing" not in reply and "anchoring_advisory" not in reply, reply


def test_c10_the_event_and_the_anchoring_line_come_once_for_a_durable_success_even_from_the_resend(env, monkeypatch):
    """(10) Once per call, also when the answer came from the resend. Wrong build: one per send, or none from a
    resend."""
    with on_arm(env, monkeypatch) as (o, _fake):
        events = []
        mod = env.srv._observation_mod
        monkeypatch.setattr(mod, "emit_if_initialized", lambda **kw: events.append(kw) or "uid")
        _answers(env, monkeypatch, _lost(env, o))
        start = len(_anchoring_lines(env))
        reply = json.loads(env.call(TOOL, json.dumps(tool_payload())))
        lines = _anchoring_lines(env)[start:]
    assert reply["status"] == "created" and len(events) == 1 and len(lines) == 1, (reply, events, lines)
    assert events[0]["data"]["result_node_id"] == reply["observation_id"], events


# --- 11. the batch stays on the direct path --------------------------------------------------------------------------------


def test_c11_flag_on_the_batch_and_the_impl_still_run_in_the_server_and_never_ask_the_owner(env, monkeypatch):
    """(11) The flag moves the single tool only. Wrong build: the batch (or the shared impl, which the batch calls)
    taking the owner path."""
    batch = json.dumps({"observations_json": json.dumps([
        {"quoted_text": QUOTE, "interpretation": "Reads as a rise.", "claim": "First batch claim about the page.",
         "quote_type": "attributed_analysis"}, {
        "quoted_text": QUOTE, "interpretation": "Reads as a rise.", "claim": "Second batch claim about the page.",
        "quote_type": "attributed_analysis"}]), "url": "https://five.example.org/batch", "title": "A batch page"})
    with on_arm(env, monkeypatch) as (o, _fake):
        spy = OpenSpy(env, monkeypatch)
        reply = json.loads(env.srv.engram_add_observation_batch(payload_json=batch))
        direct = json.loads(env.srv._add_observation_impl(**tool_payload(url=S41, claim="A direct claim.")))
        assert served(o) == [], served(o)
        assert spy.records, "the batch must open the store"
    assert direct["status"] == "created" and "error" not in reply, (reply, direct)


# --- 12. the flag is read for each call ---------------------------------------------------------------------------------------


def test_c12_a_flag_changed_between_two_calls_is_followed_by_the_second(env, monkeypatch):
    """(12) ON, then OFF, then ON again, on one store and one owner. Wrong build: the flag read once (at import or
    at the first call)."""
    with on_arm(env, monkeypatch) as (o, _fake):
        for n, flag in enumerate((True, False, True, ABSENT)):
            env.set_flag(flag, key=FLAG)
            o.seen.clear()
            reply = json.loads(env.call(TOOL, json.dumps(tool_payload(claim=f"Claim number {n} about the page."))))
            assert reply["status"] == "created", reply
            assert (served(o) == ASKED) == (flag is True), (n, flag, served(o))


# --- 13. another writer adds the evidence row between the read and the write ----------------------------------------------------


def test_c13_a_row_added_between_the_read_and_the_write_is_reused_and_the_hints_follow_the_written_id(env, monkeypatch):
    """(13) `same_evidence` comes from the id that was WRITTEN. Wrong build: from the id the read knew (none), so the
    match of the same source is graded as another source."""
    with on_arm(env, monkeypatch) as (o, _fake):
        real = env.srv._internal_read_via_owner
        added = {}

        def racing(method, params):
            answer, failure = real(method, params)
            assert answer["evidence"] is None
            added["id"] = json.loads(env.srv._add_evidence_impl(url=tool_payload()["url"], title="Raced"))["evidence_id"]
            answer = {**answer, "similar": {"ran": "full", "reason": None, "matches": [match(1, 0.7, added["id"])]}}
            return answer, failure

        monkeypatch.setattr(env.srv, "_internal_read_via_owner", racing)
        reply = json.loads(env.call(TOOL, json.dumps(tool_payload())))
    assert reply["evidence_id"] == added["id"], reply
    [hit] = reply["similar_existing"]
    assert hit["severity"] == "distinct_from_same_source", hit
    assert count(env.home, "evidence") == count(env.template, "evidence") + 1


def test_c13b_a_prediction_added_between_the_read_and_the_write_is_linked_not_made_again(env, monkeypatch):
    """Wrong build: a second prediction row for one event."""
    with on_arm(env, monkeypatch) as (o, _fake):
        real = env.srv._internal_read_via_owner

        def racing(method, params):
            out = real(method, params)
            env.srv._add_observation_impl(**tool_payload(url="https://older.example.org/p", title="Older",
                                                         claim="A racing claim.", **_PRED))
            return out

        monkeypatch.setattr(env.srv, "_internal_read_via_owner", racing)
        reply = json.loads(env.call(TOOL, json.dumps(tool_payload(**_PRED))))
    assert reply["status"] == "created", reply
    assert count(env.home, "prediction") == count(env.template, "prediction") + 1


# --- 14. the direct path closes what it opens ------------------------------------------------------------------------------------


class Counted:
    """A connection that counts its own close."""

    def __init__(self, conn, box):
        self._conn, self._box = conn, box
        box["opened"] += 1

    def close(self):
        self._box["closed"] += 1
        return self._conn.close()

    def __enter__(self):
        return self._conn.__enter__()

    def __exit__(self, *exc):
        return self._conn.__exit__(*exc)

    def __getattr__(self, name):
        return getattr(self._conn, name)


@pytest.mark.parametrize("changes", [{}, {"standpoint_author_id": GHOST_PN}, {"standpoint_author_id": "John Smith"},
                                     {"url": "", "title": "", "evidence_id": GHOST_EV}, {"quote_type": "bogus"},
                                     {"url": "https://localhost/x"}], ids=["success", "dangling", "shape", "id_unknown",
                                                                         "free", "bad_url"])
def test_c14_the_direct_path_closes_as_many_connections_as_it_opens(env, monkeypatch, changes):
    """(14) Flag OFF, every way out of the prepare step. Wrong build: a connection left open by the new branches of
    the step that the direct path shares."""
    env.arm()
    env.set_flag(ABSENT, key=FLAG)
    install_embedder(env, monkeypatch)
    box = {"opened": 0, "closed": 0}
    real = env.core._get_db
    monkeypatch.setattr(env.core, "_get_db", lambda *a, **k: Counted(real(*a, **k), box))
    env.call(TOOL, json.dumps(tool_payload(**changes)))
    assert box["opened"] == box["closed"], box
    assert box["opened"] >= 1 or changes.get("quote_type"), box


# --- 15. no marker word on stderr or in the log -----------------------------------------------------------------------------------


def marked() -> dict:
    return tool_payload(
        url=f"https://five.example.org/{MARK}-page", title=f"{MARK}-title", domain=f"{MARK}.example.org",
        source_date="2026-01-01", quoted_text=f"The {MARK}-quote says the quantity rose by nine percent.",
        interpretation=f"{MARK}-interpretation", claim=f"{MARK}-claim about the quantity.",
        recall_summary=f"{MARK}-summary", recall_keywords=[f"{MARK}-keyword"], standpoint_collection_id=f"{MARK}-collection",
        standpoint_override_tag=f"{MARK}-tag", original_url=f"https://orig.example.org/{MARK}",
        is_predictive=True, predicted_event=f"{MARK}-event", resolution_timeframe=f"{MARK}-timeframe")


def test_c15_a_planted_word_in_every_text_field_is_on_no_stderr_line_and_in_no_log_record(env, monkeypatch, capsys,
                                                                                         caplog):
    """(15) After a success, a refusal that needed the read, and a lost answer. Wrong build: a note or a log line
    that quotes a field (the claim of a failed read, a refusal's detail)."""
    caplog.set_level(logging.DEBUG)
    with on_arm(env, monkeypatch, embedder="down") as (o, _fake):
        capsys.readouterr()
        good = json.loads(env.call(TOOL, json.dumps(marked())))
        refused = json.loads(env.call(TOOL, json.dumps({**marked(), "url": "", "title": "",
                                                        "evidence_id": f"ev_{MARK}"})))
        _answers(env, monkeypatch, _lost(env, o), _lost(env, o))
        lost = json.loads(env.call(TOOL, json.dumps({**marked(), "claim": f"{MARK}-another claim."})))
        err = capsys.readouterr().err
    assert good["status"] == "created" and "error" in refused and lost["status"] == "unavailable", (good, refused, lost)
    assert MARK not in err and MARK not in caplog.text, (err, caplog.text)


# --- 16. over one MiB ----------------------------------------------------------------------------------------------------------------


def test_c16_a_request_over_one_mib_is_refused_and_says_which_fields_to_shorten(env, monkeypatch):
    """(16) The write is too large with its quote: refused, nothing written, and the text names the fields. Wrong
    build: the client's "shrink the request" alone."""
    with on_arm(env, monkeypatch) as (o, _fake):
        before = counts(env.home)
        reply = json.loads(env.call(TOOL, json.dumps(tool_payload(quoted_text="q" * (1024 * 1024 + 10)))))
        assert counts(env.home) == before
    assert reply["status"] == "rejected" and reply["reason"] == "request_too_large", reply
    for name in ("quoted_text", "interpretation", "claim"):
        assert name in reply["remedy"], reply
    assert "nothing was written" in json.dumps(reply), reply


def test_c16_a_claim_too_large_for_the_read_is_refused_before_any_write_and_named(env, monkeypatch):
    """(16) The claim travels twice with the read (as the claim and as the lent text). Wrong build: the read fails
    with no word about the claim, or the write goes on."""
    with on_arm(env, monkeypatch) as (o, _fake):
        before = counts(env.home)
        reply = json.loads(env.call(TOOL, json.dumps(tool_payload(claim="c" * (600 * 1024)))))
        assert counts(env.home) == before and TOOL not in served(o), served(o)
    assert "claim" in json.dumps(reply) and FLAG in json.dumps(reply), reply
    no_id_leak(reply)
