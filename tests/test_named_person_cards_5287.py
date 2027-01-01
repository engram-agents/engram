"""Contract cells for name-matched person cards in auto-recall (#5287, part A).

Written from the contract BEFORE the implementation. A person NAMED in the
prompt gets a one-line card (name, pronouns, relation), whatever the prompt's
similarity to the node. The daemon (`_surface_impl`) selects; the surface hook
only renders.

Contract (the cells below pin it):
  * ONE matcher, `core.person_term_matches(term, text_lower)`: case-insensitive,
    "not next to an ASCII letter, digit or underscore" (CJK-safe). The
    observation Stage-1 person-mention scan calls it (no second copy).
  * `named_persons` beside `special_nodes`: current person nodes named by
    `name` (any length) or `aliases` for which
    `core.person_alias_counts` is true (3+ chars, or 2 CJK chars; never one in
    `core.COMMON_WORD_ALIASES`); self-anchor excluded; `trust_tier` is never
    read. Items `{id, name, pronouns, relation}` in order of each person's
    earliest match; cap `core.MAX_NAMED_PERSON_CARDS` (4) with
    `named_persons_overflow` (present only when > 0).
  * A carded person WITHOUT special moments is removed from `special_nodes`
    BEFORE the [:3] slice. One with moments stays (that entry renders and
    rotates the moment). A person cut by the card cap is never removed.
  * Hook: the recall block renders `  👤 name — pronouns ·
    relation`, a fixed "pronouns not recorded: use the name" slot when
    pronouns are empty, an overflow line, and touches no ledger.

Known limitation pinned by C16: matching is case-INSENSITIVE for every term,
so "sol said so" names a person called "Sol" (as the observation scan always did).
"""

from __future__ import annotations

import atexit
import importlib.util
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

TEST_DIR = tempfile.mkdtemp(prefix="engram_test_named_person_cards_5287_")
atexit.register(lambda: shutil.rmtree(TEST_DIR, ignore_errors=True))

# The hook module is loaded in-process; keep sys.path / sys.modules restored.
pytestmark = pytest.mark.usefixtures("isolate_hook_loads")

NOT_RECORDED = "pronouns not recorded: use the name"


def fresh_server():
    if os.path.exists(TEST_DIR):
        shutil.rmtree(TEST_DIR)
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    os.environ["ENGRAM_NO_POLARITY"] = "1"
    import server
    server._configure_paths(TEST_DIR)
    server._ensure_data_dir()
    return server


def _load_hook_module():
    hook_path = PROJECT_ROOT / "src" / "engram" / "hooks" / "claude" / "engram-surface-hook.py"
    spec = importlib.util.spec_from_file_location("engram_surface_hook_cards_5287_test", str(hook_path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _db():
    import engram_core as core
    return core._get_db()


def _person(srv, name, *, aliases=None, pronouns="", relation="", tier=None,
            is_self=False, current=True):
    payload = {"name": name, "relation": relation or "colleague"}
    if pronouns:
        payload["pronouns"] = pronouns
    if aliases:
        payload["aliases"] = aliases
    r = json.loads(srv.engram_add_person(payload_json=json.dumps(payload)))
    assert "error" not in r, r
    pid = r["person_id"]
    conn = _db()
    try:
        if is_self:
            row = conn.execute("SELECT metadata FROM nodes WHERE id=?", (pid,)).fetchone()
            meta = json.loads(row["metadata"])
            meta["is_self"] = True
            conn.execute("UPDATE nodes SET metadata=? WHERE id=?", (json.dumps(meta), pid))
        if tier is not None:
            conn.execute("UPDATE nodes SET trust_tier=? WHERE id=?", (tier, pid))
        if not current:
            conn.execute("UPDATE nodes SET is_current=0 WHERE id=?", (pid,))
        conn.commit()
    finally:
        conn.close()
    return pid


def _blank_relation(srv, pid):
    """Remove relation/role from a person's metadata (relation is '' for the card)."""
    conn = _db()
    try:
        row = conn.execute("SELECT metadata FROM nodes WHERE id=?", (pid,)).fetchone()
        meta = json.loads(row["metadata"])
        meta.pop("relation", None)
        meta.pop("role", None)
        conn.execute("UPDATE nodes SET metadata=? WHERE id=?", (json.dumps(meta), pid))
        conn.commit()
    finally:
        conn.close()


def _set_relation(srv, pid, text):
    conn = _db()
    try:
        row = conn.execute("SELECT metadata FROM nodes WHERE id=?", (pid,)).fetchone()
        meta = json.loads(row["metadata"])
        meta["relation"] = text
        conn.execute("UPDATE nodes SET metadata=? WHERE id=?", (json.dumps(meta), pid))
        conn.commit()
    finally:
        conn.close()


def _axiom(srv, claim):
    r = json.loads(srv.engram_add_axiom(payload_json=json.dumps(
        {"claim": claim, "basis": "test axiom basis for the named person cards"})))
    assert "error" not in r, r
    return r["axiom_id"]


def _surface(srv, query):
    r = json.loads(srv.engram_surface(payload_json=json.dumps(
        {"query": query, "top_k": 15, "semantic": False})))
    return r


def _named(srv, query):
    return _surface(srv, query).get("named_persons", [])


def _named_ids(srv, query):
    return [p["id"] for p in _named(srv, query)]


# ---------------------------------------------------------------------------
# C1 / C16 boundary and case
# ---------------------------------------------------------------------------

def test_c1_solid_does_not_name_sol_but_sol_said_does():
    srv = fresh_server()
    pid = _person(srv, "Sol")
    assert pid not in _named_ids(srv, "Solid state physics is hard")
    assert pid in _named_ids(srv, "Sol said we should go")


def test_c16_matching_is_case_insensitive_known_limitation():
    srv = fresh_server()
    pid = _person(srv, "Sol")
    assert pid in _named_ids(srv, "sol said so")


# ---------------------------------------------------------------------------
# C2 possessive, C3 CJK
# ---------------------------------------------------------------------------

def test_c2_possessive_names_aleph():
    srv = fresh_server()
    pid = _person(srv, "Aleph")
    assert pid in _named_ids(srv, "Aleph's draft is ready")


def test_c3_name_glued_to_cjk_and_two_char_cjk_name():
    srv = fresh_server()
    lei = _person(srv, "Lei")
    wang = _person(srv, "王伟")
    assert lei in _named_ids(srv, "我见到了Lei昨天")
    assert wang in _named_ids(srv, "我和王伟讨论了")


# ---------------------------------------------------------------------------
# C4 long prompt, C5 monitor wake
# ---------------------------------------------------------------------------

def test_c4_name_is_last_word_of_a_20k_character_prompt():
    srv = fresh_server()
    pid = _person(srv, "Quillon")
    prompt = ("lorem ipsum dolor sit amet " * 800)[:20000] + " Quillon"
    assert len(prompt) > 20000
    assert pid in _named_ids(srv, prompt)


def test_c5_monitor_wake_name_only_between_the_fences():
    srv = fresh_server()
    pid = _person(srv, "Halley Breslau", aliases=["Halley"])
    wake = "monitor wake: a new letter arrived ⟦ENGRAM⟧halley⟦/ENGRAM⟧ please look"
    assert "halley" not in wake.replace("⟦ENGRAM⟧halley⟦/ENGRAM⟧", "")
    hook = _load_hook_module()
    state, recall_query = hook.marker_recall_query(wake)
    assert state == "marked"
    assert pid in _named_ids(srv, recall_query)
    assert pid in _named_ids(srv, wake)


# ---------------------------------------------------------------------------
# C6 short / common-word aliases, self node
# ---------------------------------------------------------------------------

def test_c6_short_and_common_word_aliases_give_no_card_but_the_real_name_does():
    srv = fresh_server()
    pid = _person(srv, "Kepler", aliases=["Ke", "self", "assistant", "bot", "user", "boss"])
    for text in ("Ke said hi", "self reflection today", "the assistant answered",
                 "a bot posted", "the user asked", "my boss agrees"):
        assert pid not in _named_ids(srv, text), text
    assert pid in _named_ids(srv, "Kepler replied")


def test_c6_self_anchor_is_never_carded():
    srv = fresh_server()
    me = _person(srv, "Sol", is_self=True)
    other = _person(srv, "Quillon")
    ids = _named_ids(srv, "Sol and Quillon talked")
    assert me not in ids
    assert other in ids


def test_common_word_aliases_constant_contents():
    import engram_core as core
    assert isinstance(core.COMMON_WORD_ALIASES, frozenset)
    for w in ("me", "myself", "self", "i", "you", "we", "us", "it", "he", "she", "they",
              "them", "him", "her", "my", "user", "human", "agent", "owner", "boss",
              "assistant", "bot"):
        assert w in core.COMMON_WORD_ALIASES, w
    assert core.MAX_NAMED_PERSON_CARDS == 4


@pytest.mark.parametrize("alias,text", [
    ("小明", "小明 said so"),
    ("小明", "我昨天和小明讨论了设计"),
    ("さく", "今日はさくに会った"),
    ("ユキ", "ユキさんが来た"),
    ("민준", "어제 민준을 만났다"),
], ids=["han-alone", "han-glued", "hiragana", "katakana", "hangul"])
def test_c6_two_character_cjk_alias_gives_a_card(alias, text):
    srv = fresh_server()
    pid = _person(srv, "Placeholder", aliases=[alias])
    assert pid in _named_ids(srv, text)


@pytest.mark.parametrize("alias,text", [
    ("明", "我和明讨论了"),
    ("明A", "明A said so"),
    ("Ян", "Ян said so"),
    ("Zé", "Zé said so"),
    ("Ke", "Ke said hi"),
], ids=["one-cjk", "mixed", "cyrillic", "accented-latin", "ascii"])
def test_c6_other_short_aliases_give_no_card(alias, text):
    srv = fresh_server()
    pid = _person(srv, "Placeholder", aliases=[alias])
    assert pid not in _named_ids(srv, text)
    assert pid in _named_ids(srv, "Placeholder replied"), "control: the name still works"


def test_c6_alias_predicate():
    import engram_core as core
    f = core.person_alias_counts
    # two CJK characters: Han (basic, extension A, extension B, compatibility,
    # the iteration mark), kana (full, small-extension, halfwidth), Hangul
    for alias in ("小明", "\u3400\u4dbf", "\U00020000\U00030000", "\uf900明", "佐々",
                  "さく", "ユー", "\u31f0ク", "\uff95\uff77", "민준"):
        assert f(alias) is True, repr(alias)
    # one character never counts; neither does a non-CJK or mixed pair, CJK
    # punctuation, a combining kana mark, or Hangul jamo
    for alias in ("", "明", "a", "Ke", "明A", "A明", "Ян", "Zé", "。。", "、明", "・ア",
                  "か\u3099", "\u1100\u1161"):
        assert f(alias) is False, repr(alias)
    assert f("Kep") is True and f("Яна") is True
    assert f("Bot") is False and f("SELF") is False


# ---------------------------------------------------------------------------
# C8 trust tier is never read
# ---------------------------------------------------------------------------

def test_c8_every_tier_gets_a_card_and_no_tier_is_in_the_output():
    srv = fresh_server()
    ids = {
        "unknown": _person(srv, "Aldous", tier="unknown"),
        "known_external": _person(srv, "Bertram", tier="known_external"),
        "our_side": _person(srv, "Cosima", tier="our_side"),
    }
    out = _surface(srv, "Aldous Bertram Cosima met")
    got = [p["id"] for p in out["named_persons"]]
    assert got == [ids["unknown"], ids["known_external"], ids["our_side"]]
    for p in out["named_persons"]:
        assert set(p) == {"id", "name", "pronouns", "relation"}
    hook = _load_hook_module()
    cards = _card_lines(hook.format_nudge(out))
    assert len(cards) == 3
    for tier in ("unknown", "known_external", "our_side", "trust_tier", "tier"):
        assert not any(tier in line for line in cards)


# ---------------------------------------------------------------------------
# C9 cap, order, overflow
# ---------------------------------------------------------------------------

def test_c9_five_named_first_four_in_prompt_order_with_overflow():
    srv = fresh_server()
    names = ["Aldous", "Bertram", "Cosima", "Delphine", "Evander"]
    pid = {n: _person(srv, n) for n in names}
    out = _surface(srv, "Evander then Cosima then Aldous then Delphine then Bertram")
    got = [p["id"] for p in out["named_persons"]]
    assert got == [pid["Evander"], pid["Cosima"], pid["Aldous"], pid["Delphine"]]
    assert out["named_persons_overflow"] == 1


def test_c9_no_overflow_key_at_or_under_the_cap():
    srv = fresh_server()
    for n in ("Aldous", "Bertram", "Cosima", "Delphine"):
        _person(srv, n)
    out = _surface(srv, "Aldous Bertram Cosima Delphine")
    assert len(out["named_persons"]) == 4
    assert "named_persons_overflow" not in out


def test_earliest_match_of_any_vocabulary_term_orders_the_person():
    srv = fresh_server()
    a = _person(srv, "Aldous", aliases=["Zebulon"])
    b = _person(srv, "Bertram")
    # Zebulon (Aldous's alias) comes first in the prompt, Bertram second, then Aldous by name.
    assert _named_ids(srv, "Zebulon met Bertram and Aldous") == [a, b]


# ---------------------------------------------------------------------------
# C10 no duplicate in special_nodes
# ---------------------------------------------------------------------------

def test_c10_named_person_leaves_special_nodes_and_another_special_takes_the_slot():
    srv = fresh_server()
    pid = _person(srv, "Quillon", relation="zebrafish researcher")
    for i in range(4):
        _axiom(srv, f"zebrafish axiom number {i} about striped fish seen by Quillon")
    unnamed = _surface(srv, "zebrafish")
    assert pid in [n["id"] for n in unnamed["special_nodes"]], "precondition: person is a special"
    named = _surface(srv, "zebrafish Quillon")
    ids = [n["id"] for n in named["special_nodes"]]
    assert [p["id"] for p in named["named_persons"]] == [pid]
    assert pid not in ids
    assert len(ids) == 3


def _add_moment(srv, pid, text):
    anchor = json.loads(srv.engram_add_observation(payload_json=json.dumps({
        "claim": "anchor claim", "quoted_text": "anchor claim", "interpretation": "interp",
        "quote_type": "hard_data", "url": "https://example.com/anchor", "title": "anchor"})))
    assert "error" not in anchor, anchor
    r = json.loads(srv.engram_add_special_moment(payload_json=json.dumps(
        {"person_id": pid, "description": text, "node_id": anchor["observation_id"]})))
    assert "error" not in r, r


def test_c10_named_person_with_moments_is_carded_and_stays_in_special_nodes():
    """The special moment is rendered and rotated from the special_nodes entry."""
    srv = fresh_server()
    pid = _person(srv, "Quillon", relation="zebrafish researcher")
    _add_moment(srv, pid, "The night the tank light stayed on.")
    for i in range(4):
        _axiom(srv, f"zebrafish axiom number {i} about striped fish seen by Quillon")
    out = _surface(srv, "zebrafish Quillon")
    assert [p["id"] for p in out["named_persons"]] == [pid]
    entry = next((e for e in out["special_nodes"] if e["id"] == pid), None)
    assert entry is not None, [e["id"] for e in out["special_nodes"]]
    assert entry["special_moment_cursor"] == 0
    assert len(out["special_nodes"]) == 3
    hook = _load_hook_module()
    hook.ENGRAM_HOME = TEST_DIR
    hook.CONFIG_PATH = os.path.join(TEST_DIR, "config.json")
    hook.KNOWLEDGE_DB_PATH = os.path.join(TEST_DIR, "knowledge.db")
    text = hook.format_nudge(out, session_id="sess-moment")
    assert len(_card_lines(text)) == 1
    assert "The night the tank light stayed on." in text


def test_c10_person_cut_by_the_card_cap_is_not_removed_from_special_nodes():
    """A named person with no card (overflow) keeps their special_nodes entry."""
    srv = fresh_server()
    names = ["Aldous", "Bertram", "Cosima", "Delphine", "Evander"]
    pid = {n: _person(srv, n) for n in names[:4]}
    # The keyword search needs every term, so the fifth person's claim carries all five.
    pid["Evander"] = _person(srv, "Evander", relation="liaison to Aldous Bertram Cosima Delphine")
    out = _surface(srv, "Aldous Bertram Cosima Delphine Evander")
    assert [p["id"] for p in out["named_persons"]] == [pid[n] for n in names[:4]]
    assert out["named_persons_overflow"] == 1
    assert [e["id"] for e in out["special_nodes"]] == [pid["Evander"]]


# ---------------------------------------------------------------------------
# C11 not current
# ---------------------------------------------------------------------------

def test_nobody_named_adds_no_key():
    """The response shape is unchanged when the query names nobody."""
    srv = fresh_server()
    _person(srv, "Quillon")
    for query in ("colleague", "nothing in the graph says this"):
        out = _surface(srv, query)
        assert "named_persons" not in out, query
        assert "named_persons_overflow" not in out, query


def test_c11_non_current_person_is_never_named():
    srv = fresh_server()
    gone = _person(srv, "Quillon", current=False)
    here = _person(srv, "Bertram")
    ids = _named_ids(srv, "Quillon said to Bertram")
    assert here in ids, "control: a current person is named"
    assert gone not in ids


# ---------------------------------------------------------------------------
# C12 one matcher in core, observation goes through it
# ---------------------------------------------------------------------------

def test_c12_core_matcher_rule():
    import engram_core as core
    f = core.person_term_matches
    assert f("sol", "sol said") is True
    assert f("sol", "solid state") is False
    assert f("aleph", "aleph's draft") is True
    assert f("lei", "我见到了lei昨天") is True
    assert f("王伟", "我和王伟讨论了") is True
    assert f("sol", "a_sol") is False
    assert f("SOL", "sol said") is True  # term is lower-cased
    assert f("", "anything") is False


def test_c12_observation_person_mentions_go_through_core_matcher(monkeypatch):
    srv = fresh_server()
    _person(srv, "Valentina")

    def add_obs(claim, n):
        return json.loads(srv.engram_add_observation(payload_json=json.dumps({
            "claim": claim, "quoted_text": f"{claim[:20]} quote {n}",
            "interpretation": "interp", "quote_type": "personal_communication",
            "url": f"https://example.com/c12-{n}", "title": f"c12 {n}",
        })))

    first = add_obs("Valentina reviewed the design today", 1)
    assert any(p["person_name"] == "Valentina" for p in first.get("person_mentions", []))
    import engram_core as core
    monkeypatch.setattr(core, "person_term_matches", lambda term, text: False)
    second = add_obs("Valentina reviewed the other design again", 2)
    assert "person_mentions" not in second


# ---------------------------------------------------------------------------
# HOOK cells: all through format_nudge, the hook's recall-block renderer
# ---------------------------------------------------------------------------

def _result(*persons, overflow=0, match_count=1):
    r = {"match_count": match_count, "special_nodes": [], "top_claims": [],
         "named_persons": list(persons)}
    if overflow:
        r["named_persons_overflow"] = overflow
    return r


def _card(name="Halley", pronouns="", relation="", pid="pn_9001"):
    return {"id": pid, "name": name, "pronouns": pronouns, "relation": relation}


def _card_lines(text):
    return [line for line in text.split("\n") if line.startswith("  👤 ")]


def test_c7_empty_pronouns_print_the_fixed_slot_and_filled_pronouns_print_as_given():
    hook = _load_hook_module()
    text = hook.format_nudge(_result(
        _card("Halley", "", ""), _card("Zephyr", "they/them", "counterpart", "pn_9002")))
    assert _card_lines(text) == [
        f"  👤 Halley — {NOT_RECORDED}",
        "  👤 Zephyr — they/them · counterpart",
    ]
    assert "unknown" not in text.lower()


def test_c7_relation_with_empty_pronouns_keeps_the_slot():
    hook = _load_hook_module()
    text = hook.format_nudge(_result(_card("Halley", "", "teammate")))
    assert _card_lines(text) == [f"  👤 Halley — {NOT_RECORDED} · teammate"]


def test_cards_come_before_the_specials_block_and_outside_its_slots():
    hook = _load_hook_module()
    r = _result(_card("Halley"))
    r["special_nodes"] = [
        {"id": f"ax_900{i}", "type": "axiom", "claim": f"axiom {i}", "recall_keywords": ["k"]}
        for i in range(3)
    ]
    r["match_count"] = 4
    text = hook.format_nudge(r)
    assert len(_card_lines(text)) == 1
    assert text.index("👤") < text.index("Specials:")
    for i in range(3):
        assert f"ax_900{i}" in text


def test_cards_render_when_the_search_matched_no_node():
    """End to end: a name the keyword search cannot see (glued to CJK text)."""
    srv = fresh_server()
    pid = _person(srv, "Lei", pronouns="he/him")
    result = _surface(srv, "我见到了Lei昨天")
    assert [p["id"] for p in result.get("named_persons", [])] == [pid]
    hook = _load_hook_module()
    assert _card_lines(hook.format_nudge(result)) == ["  👤 Lei — he/him · colleague"]


def test_no_match_and_no_named_person_renders_nothing():
    hook = _load_hook_module()
    assert hook.format_nudge({"match_count": 0, "named_persons": []}) == ""


def test_c9_hook_prints_one_overflow_line_after_the_cards():
    hook = _load_hook_module()
    persons = [_card(f"Person{i}", pid=f"pn_900{i}") for i in range(4)]
    lines = _card_lines(hook.format_nudge(_result(*persons, overflow=1)))
    assert len(lines) == 5
    assert lines[-1] == "  👤 (+1 more people named)"


def test_c13_no_named_persons_key_renders_no_card_and_never_raises():
    hook = _load_hook_module()
    for extra in ({}, {"named_persons": None}, {"named_persons": "junk"},
                  {"named_persons": [None, 3]}):
        r = {"match_count": 1, "special_nodes": [], "top_claims": [], **extra}
        text = hook.format_nudge(r)
        assert "ENGRAM Recall" in text
        assert "👤" not in text


def test_c14_long_fields_are_clipped_with_an_ellipsis_and_the_line_is_bounded():
    hook = _load_hook_module()
    text = hook.format_nudge(_result(_card("N" * 90, "p" * 90, "r" * 250)))
    (line,) = _card_lines(text)
    assert ("r" * 40 + "…") in line and ("r" * 41) not in line
    assert ("N" * 40 + "…") in line and ("N" * 41) not in line
    assert ("p" * 30 + "…") in line and ("p" * 31) not in line
    assert len(line) <= 160


def test_c14_a_newline_in_a_field_does_not_split_the_card():
    hook = _load_hook_module()
    text = hook.format_nudge(_result(_card("Halley", "they/\nthem", "team\nmate")))
    assert _card_lines(text) == ["  👤 Halley — they/ them · team mate"]


def test_c15_card_printed_even_when_the_node_is_in_the_shown_ledger():
    srv = fresh_server()
    pid = _person(srv, "Quillon", pronouns="she/her")
    hook = _load_hook_module()
    hook.ENGRAM_HOME = TEST_DIR
    hook.CONFIG_PATH = os.path.join(TEST_DIR, "config.json")
    hook.KNOWLEDGE_DB_PATH = os.path.join(TEST_DIR, "knowledge.db")
    for _ in range(6):
        hook._append_surface_ledger_entry("sess-1", [pid], k=20)

    def ledger_mentions():
        return Path(hook._surface_ledger_path()).read_text().count(pid)

    before = ledger_mentions()
    assert before == 6
    for _ in range(2):
        text = hook.format_nudge(
            _result(_card("Quillon", "she/her", "colleague", pid)), session_id="sess-1")
        assert _card_lines(text) == ["  👤 Quillon — she/her · colleague"]
    assert ledger_mentions() <= before, "a card must not write the ledger"


# ---------------------------------------------------------------------------
# A carded person is not listed a second time anywhere in the block
# ---------------------------------------------------------------------------

def _isolated_hook():
    hook = _load_hook_module()
    os.makedirs(TEST_DIR, exist_ok=True)
    hook.ENGRAM_HOME = TEST_DIR
    hook.CONFIG_PATH = os.path.join(TEST_DIR, "config.json")
    hook.KNOWLEDGE_DB_PATH = os.path.join(TEST_DIR, "knowledge.db")
    ledger = Path(hook._surface_ledger_path())
    if ledger.exists():
        ledger.unlink()
    return hook


def _meta_result(pid, *, keywords, not_recalled=True):
    """A card-only person who is also in matched_meta / matched_ids, as the daemon sends them."""
    r = _result(_card("Quillon", "she/her", "colleague", pid))
    r["matched_meta"] = [{"id": pid, "type": "person", "recall_keywords": keywords}]
    r["matched_ids"] = [pid]
    r["age"] = {"not_recalled_recently": [pid] if not_recalled else []}
    return r


@pytest.mark.parametrize("session_id", [None, "sess-dup"], ids=["no-session", "session"])
@pytest.mark.parametrize("keywords,not_recalled", [
    (["quillon", "fish"], True),    # "Worth revisiting" with a session, "Others" without
    (["quillon", "fish"], False),   # "Others"
    ([], False),                    # the bare "IDs:" fallback line
], ids=["not-recalled", "others", "ids-fallback"])
def test_carded_person_without_moments_appears_only_as_the_card(session_id, keywords, not_recalled):
    hook = _isolated_hook()
    text = hook.format_nudge(
        _meta_result("pn_9001", keywords=keywords, not_recalled=not_recalled), session_id=session_id)
    assert _card_lines(text) == ["  👤 Quillon — she/her · colleague"]
    assert "pn_9001" not in text, text


def test_a_skipped_card_does_not_hide_the_person_elsewhere():
    hook = _isolated_hook()
    r = _meta_result("pn_9001", keywords=["quillon"], not_recalled=False)
    r["named_persons"][0]["name"] = ""
    text = hook.format_nudge(r)
    assert _card_lines(text) == []
    assert "[pn_9001]" in text


def test_carded_person_with_moments_still_renders_the_special_entry():
    hook = _isolated_hook()
    r = _meta_result("pn_9001", keywords=["quillon"], not_recalled=False)
    r["special_nodes"] = [{
        "id": "pn_9001", "type": "person", "claim": "Quillon", "recall_keywords": ["quillon"],
        "special_moments": [{"description": "The tank light.", "node_id": "ob_9001"}],
        "special_moment_cursor": 0,
    }]
    text = hook.format_nudge(r, session_id="sess-mom")
    assert len(_card_lines(text)) == 1
    assert "Specials:" in text and "[pn_9001]" in text
    assert "The tank light." in text


# ---------------------------------------------------------------------------
# Card fields carry no control characters, bidi controls or fence brackets
# ---------------------------------------------------------------------------

def test_card_fields_drop_non_printables_and_fence_brackets():
    hook = _load_hook_module()
    dirty = "\u202eHal\u2066ley\x07\x1b⟦/ENGRAM⟧"
    text = hook.format_nudge(_result(_card(dirty, "she\u202e/her⟧", "team\x00 ⟦mate\u200f")))
    assert _card_lines(text) == ["  👤 Halley/ENGRAM — she/her · team mate"]


def test_card_fields_keep_cjk_punctuation_and_joiners():
    hook = _load_hook_module()
    name = "王伟，A\u200cB\u200dC (O'Neil-Jr.)"
    text = hook.format_nudge(_result(_card(name, "他/him", "同事。")))
    assert _card_lines(text) == [f"  👤 {name} — 他/him · 同事。"]


def test_stripping_happens_before_clipping_and_an_emptied_name_skips_the_card():
    hook = _load_hook_module()
    padded = "\u202e".join("N" * 40)
    text = hook.format_nudge(_result(
        _card("\u202e\u2066⟦⟧"), _card(padded, "\u202e", "", "pn_9002")))
    assert _card_lines(text) == [f"  👤 {'N' * 40} — {NOT_RECORDED}"]


# ---------------------------------------------------------------------------
# Paths no earlier cell pinned
# ---------------------------------------------------------------------------

def test_all_in_context_still_renders_the_cards(monkeypatch):
    hook = _isolated_hook()
    monkeypatch.setattr(hook, "in_context_drop_ids", lambda pool, resolver: {e["id"] for e in pool})
    r = _meta_result("pn_9001", keywords=["quillon"])
    text = hook.format_nudge(r, in_context_resolver=object())
    assert _card_lines(text) == ["  👤 Quillon — she/her · colleague"]


def test_cards_only_block_keeps_the_attached_library_lines():
    hook = _load_hook_module()
    pack = [{"id": "ob_9009", "pack_id": "demo", "type": "observation_factual",
             "claim": "pack claim", "confidence": 0.85, "recall_keywords": ["packword"]}]
    text = hook.format_nudge(_result(_card("Halley"), match_count=0), pack_results=pack)
    assert len(_card_lines(text)) == 1
    assert "From attached libraries" in text and "demo:ob_9009" in text


def test_no_overflow_line_without_a_card_line():
    hook = _load_hook_module()
    for persons in ([], [_card("")]):
        r = _result(*persons)
        r["named_persons_overflow"] = 2
        assert "👤" not in hook.format_nudge(r)


def test_empty_name_matched_by_alias_shows_the_node_id():
    srv = fresh_server()
    pid = _person(srv, "Placeholder", aliases=["Quillon"])
    conn = _db()
    try:
        row = conn.execute("SELECT metadata FROM nodes WHERE id=?", (pid,)).fetchone()
        meta = json.loads(row["metadata"])
        meta["name"] = ""
        conn.execute("UPDATE nodes SET metadata=? WHERE id=?", (json.dumps(meta), pid))
        conn.commit()
    finally:
        conn.close()
    assert [p["name"] for p in _named(srv, "Quillon replied")] == [pid]


def test_a_failing_name_scan_leaves_recall_intact(monkeypatch):
    srv = fresh_server()
    _person(srv, "Quillon")
    axiom = _axiom(srv, "zebrafish axiom about striped fish")
    import engram_core as core

    def boom(term, text_lower):
        raise RuntimeError("scan failure")

    monkeypatch.setattr(core, "person_term_position", boom)
    out = _surface(srv, "zebrafish")
    assert "named_persons" not in out
    assert axiom in [e["id"] for e in out["special_nodes"]]


def test_the_scan_reads_the_query_not_the_embed_query():
    srv = fresh_server()
    pid = _person(srv, "Quillon")

    def surface(query, embed_query):
        return json.loads(srv.engram_surface(payload_json=json.dumps(
            {"query": query, "embed_query": embed_query, "top_k": 15, "semantic": False})))

    assert "named_persons" not in surface("colleague", "Quillon said this earlier")
    assert [p["id"] for p in surface("Quillon", "nothing here")["named_persons"]] == [pid]
