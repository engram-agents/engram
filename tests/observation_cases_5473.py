"""The fixed list of calls the recorder replays (part of #5473, PR A). See `observation_recorder_5473.py`.

Naming: `<family>_<what>`. The families follow the table of the spec: evidence (row 1), evidence metadata (2), metadata
changed since it was read (3), prediction (4/5), vectors (5/6), optional fields (8), reply keys (9), similar list (10),
refusals (11), failure while the reply is built (12), after the commit (14), and the same calls through the batch.
(Row 13, a fault at each statement of the write, is not recorded: its cells assert `nothing written` directly.)
"""
from __future__ import annotations

import json
from pathlib import Path

from observation_recorder_5473 import (  # noqa: F401
    CLAIM, EVENT, INTERP, QUOTE, TITLE, URL, Case, P, batch, call, call_raw, combine, fx_evidence, fx_observation,
    fx_person, fx_prediction, item, s_git_evidence, s_git_file, s_embed_fail, s_embed_unavailable, s_fault, s_file, s_file_evidence, s_found,
    s_found_meta, s_other_connection, s_polarity, s_pred, s_prepare_text_changed, s_raise, s_row_added_after_plan,
    s_session, s_similar, s_switch_model_when, s_verify, _match,
)

CASES: list = []


def add(name, call_, *setups):
    assert all(c.name != name for c in CASES), name
    CASES.append(Case(name, call_, combine(*setups) if setups else None))


EV = lambda env, ctx: ctx["ev"]  # noqa: E731
NO_URL = dict(url="", title="", evidence_id=EV)
PRED = dict(is_predictive=True, predicted_event=EVENT, resolution_timeframe="by december")

# --- 1. evidence: new url / url found by the plan / url added after the plan / evidence id / session id --------------

add("evidence_new_url", call())
add("evidence_found_url", call(), s_found)
add("evidence_by_id", call(**NO_URL), s_found)
add("evidence_session_id", call_raw(quoted_text=QUOTE, interpretation=INTERP, claim=CLAIM,
                                    session_id=lambda env, ctx: ctx["sid"]), s_session)
add("evidence_session_id_found", call_raw(quoted_text=QUOTE, interpretation=INTERP, claim=CLAIM,
                                          session_id=lambda env, ctx: ctx["sid"]), s_session,
    lambda env, ctx: {"ev": fx_evidence(env, url="file://" + str(Path(env.tmp) / "sources" / "session.jsonl"),
                                        title="Chat log 2026-07-10")})
add("evidence_added_after_plan", call(), s_row_added_after_plan())
add("evidence_added_after_plan_with_type", call(evidence_type="pdf"), s_row_added_after_plan('{"evidence_type": "web_page"}'))
add("evidence_file_new", call(url=lambda env, ctx: ctx["file"], title="a local page"), s_file)
add("evidence_file_by_id", call(**NO_URL), s_file_evidence, lambda env, ctx: ctx.update(ev=ctx["fev"]))
add("evidence_pdf_url", call(url="https://pdf.example.org/paper.pdf", title="A paper"))
add("evidence_yellow_card", call(), lambda env, ctx: env.mp.setattr(
    env.obs, "_check_yellow_card", lambda domain: {"domain": "example.org", "reason": "planted", "engram_node": ""}))

# --- 2. evidence metadata: type / url / both given; stored: none, same, different, a list, null, text -----------------
_STORED = {"none": "{}", "same": json.dumps({"evidence_type": "web_page", "original_url": "https://orig.example.org/a"}),
           "different": json.dumps({"evidence_type": "pdf", "original_url": "https://other.example.org/b"}),
           "list": "[1, 2]", "null": None, "jsonnull": "null", "text": "\"just a text\""}
_GIVEN = {"type": dict(evidence_type="web_page"), "url": dict(original_url="https://orig.example.org/a"),
          "both": dict(evidence_type="web_page", original_url="https://orig.example.org/a")}
for _g, _over in _GIVEN.items():
    for _s, _raw in _STORED.items():
        add(f"meta_{_g}_stored_{_s}", call(**_over), s_found_meta(_raw))
    add(f"meta_{_g}_new_url", call(**_over))
    add(f"meta_{_g}_by_id_stored_list", call(**NO_URL, **_over), s_found_meta("[1, 2]"))

# --- 3. metadata changed since it was read -----------------------------------------------------------------------------
_CHANGE = ("UPDATE nodes SET metadata = ? WHERE id = ?",)
add("changed_found_url", call(evidence_type="web_page"), s_found,
    s_other_connection("UPDATE nodes SET metadata = '{\"someone_else\": 1}' WHERE id = ?", lambda ctx: (ctx["ev"],)))
add("changed_by_id", call(**NO_URL, evidence_type="web_page"), s_found,
    s_other_connection("UPDATE nodes SET metadata = '{\"someone_else\": 1}' WHERE id = ?", lambda ctx: (ctx["ev"],)))
add("changed_list_stored", call(evidence_type="web_page"), s_found_meta("[1, 2]"),
    s_other_connection("UPDATE nodes SET metadata = '{\"someone_else\": 1}' WHERE id = ?", lambda ctx: (ctx["ev"],)))
add("changed_to_the_same_text_is_not_a_change", call(evidence_type="web_page"), s_found,
    s_other_connection("UPDATE nodes SET metadata = '{}' WHERE id = ?", lambda ctx: (ctx["ev"],)))
add("changed_no_metadata_write_is_not_refused", call(), s_found,
    s_other_connection("UPDATE nodes SET metadata = '{\"someone_else\": 1}' WHERE id = ?", lambda ctx: (ctx["ev"],)))
add("changed_row_deleted", call(evidence_type="web_page"), s_found,
    s_other_connection("DELETE FROM nodes WHERE id = ?", lambda ctx: (ctx["ev"],)))
add("changed_row_deleted_no_metadata_write", call(), s_found,
    s_other_connection("DELETE FROM nodes WHERE id = ?", lambda ctx: (ctx["ev"],)))

# --- 4. prediction -----------------------------------------------------------------------------------------------------
add("pred_not_predictive", call())
add("pred_predictive_without_event", call(is_predictive=True))
add("pred_event_new", call(**PRED))
add("pred_event_new_found_url", call(**PRED), s_found)
add("pred_event_exists", call(**PRED), s_pred())
add("pred_event_exists_superseded", call(**PRED), s_pred(current=0))
add("pred_no_timeframe", call(is_predictive=True, predicted_event=EVENT))
add("pred_hint_event_without_flag", call(predicted_event=EVENT))
add("pred_hint_timeframe_without_flag", call(resolution_timeframe="by december"))

# --- 5/6. vectors of the three rows ---------------------------------------------------------------------------------
add("vec_all_good", call(**PRED))
add("vec_observation_failed", call(**PRED), s_embed_fail(lambda t: t == CLAIM))
add("vec_evidence_failed", call(**PRED), s_embed_fail(lambda t: t == TITLE))
add("vec_prediction_failed_event_new", call(**PRED), s_embed_fail(lambda t: t == EVENT))
add("vec_prediction_failed_event_exists", call(**PRED), s_pred(), s_embed_fail(lambda t: t == EVENT))
add("vec_all_failed", call(**PRED), s_embed_fail(lambda t: True))
add("vec_all_skipped", call(**PRED), s_embed_unavailable)
add("vec_all_skipped_event_exists", call(**PRED), s_pred(), s_embed_unavailable)
add("vec_observation_failed_found_url", call(), s_found, s_embed_fail(lambda t: t == CLAIM))
add("vec_evidence_text_changed", call(**PRED), s_prepare_text_changed(lambda t: t == TITLE))
add("vec_observation_text_changed", call(**PRED), s_prepare_text_changed(lambda t: t == CLAIM))
add("vec_observation_text_changed_found_url", call(), s_found, s_prepare_text_changed(lambda t: t == CLAIM))
add("vec_model_changed_new_url", call(**PRED), s_switch_model_when(lambda t: t == TITLE))
add("vec_model_changed_found_url_early", call(**PRED), s_found, s_switch_model_when(lambda t: t == CLAIM))
add("vec_model_changed_found_url", call(**PRED, recall_summary="a recall line"), s_found,
    s_switch_model_when(lambda t: t.startswith(CLAIM + "\n")))
add("vec_model_changed_event_new", call(**PRED), s_found, s_switch_model_when(lambda t: t == EVENT))
add("vec_model_changed_event_exists", call(**PRED), s_found, s_pred(), s_switch_model_when(lambda t: t == EVENT))
add("vec_model_changed_event_exists_at_claim", call(**PRED), s_found, s_pred(), s_switch_model_when(lambda t: t == CLAIM))
add("vec_unencodable_event", call(is_predictive=True, predicted_event="an event \ud800 with a lone surrogate"))

# --- 8. optional fields -----------------------------------------------------------------------------------------------
_OPTIONAL_GIVEN = {
    "standpoint_author_id": "orcid:0000-0001-2345-6789", "standpoint_collection_id": "collection-a",
    "standpoint_override_tag": "a-tag", "standpoint_lineage": "anthropic:opus", "standpoint_architecture": "human",
    "fs_class": "frozen", "recall_summary": "A short recall line", "recall_keywords": ["alpha", "beta", "alpha", " "],
    "lifetime": "state", "needs_tightening": None,
}
_OPTIONAL_EMPTY = {"standpoint_author_id": "", "standpoint_collection_id": "", "standpoint_override_tag": "",
                   "standpoint_lineage": "", "standpoint_architecture": "", "fs_class": None, "recall_summary": "",
                   "recall_keywords": [], "lifetime": None}
for _k, _v in _OPTIONAL_GIVEN.items():
    if _v is not None:
        add(f"opt_given_{_k}", call(**{_k: _v}))
add("opt_empty_all", call(**_OPTIONAL_EMPTY))
add("opt_none_recall_keywords", call(recall_keywords=None))
add("opt_summary_blank", call(recall_summary="   "))
add("opt_summary_over_target", call(recall_summary="s" * 150))
add("opt_summary_needs_tightening", call(recall_summary="s" * 200))
add("opt_all_given", call(**{k: v for k, v in _OPTIONAL_GIVEN.items() if v is not None}))
add("opt_lifetime_given_no_missing_line", call(lifetime="LASTING"))
add("opt_source_class_introspective", call(source_class="introspective"))
add("opt_quote_type_hard_data", call(quote_type="hard_data", claim="The count reached 99 in 2031."))
add("opt_author_gate_off_display_name", call(standpoint_author_id="John Smith"), lambda env, ctx: env.mp.setattr(
    env.obs, "_get_standpoint_config", lambda: {"author_id_hard_gate": False}))
add("opt_author_gate_off_ok", call(standpoint_author_id="orcid:0000-0001-2345-6789"), lambda env, ctx: env.mp.setattr(
    env.obs, "_get_standpoint_config", lambda: {"author_id_hard_gate": False}))
add("opt_author_pn_exists", call(standpoint_author_id=lambda env, ctx: ctx["pn"]),
    lambda env, ctx: {"pn": fx_person(env, "Ada Marsh")})
add("opt_person_mentioned_in_claim", call(claim="Zora Quill said the quantity rose nine percent."),
    lambda env, ctx: {"pn": fx_person(env)})
add("opt_anchoring_raises", call(), s_raise("obs", "_anchoring_measurement", RuntimeError("anchoring planted failure")))
add("opt_anchoring_low_similarity", call(quoted_text="Entirely different words appear in this quote line.",
                                         claim="Something else is claimed here instead."))

# --- 9. reply keys ------------------------------------------------------------------------------------------------------
_SIM_ALL = lambda env, ctx: [  # noqa: E731
    _match(env, 1, 0.97, ctx.get("ev", "ev_9001")), _match(env, 2, 0.8, "ev_9002"), _match(env, 3, 0.55, "ev_9003"),
    _match(env, 4, 0.45, "ev_9004"), _match(env, 5, None, "ev_9005", kind="keyword"),
    _match(env, 6, None, ctx.get("ev", "ev_9001"), kind="keyword")]
add("keys_all_new_evidence",
    call(**PRED, recall_summary="s" * 150, standpoint_author_id="John Smith",
         claim="Zora Quill said the quantity rose nine percent.", url="https://pdf.example.org/paper.pdf"),
    lambda env, ctx: {"pn": fx_person(env)}, s_similar(_SIM_ALL, ran="keywords", reason="no_query_vector"),
    lambda env, ctx: env.mp.setattr(env.obs, "_get_standpoint_config", lambda: {"author_id_hard_gate": False}),
    lambda env, ctx: env.mp.setattr(env.obs, "_check_yellow_card",
                                    lambda domain: {"domain": "example.org", "reason": "planted", "engram_node": ""}),
    s_embed_fail(lambda t: True))
add("keys_all_found_evidence_conflicts",
    call(**NO_URL, evidence_type="web_page", original_url="https://orig.example.org/a", **PRED),
    s_found_meta(_STORED["different"]), s_similar(_SIM_ALL), s_polarity)
add("keys_all_found_evidence_hint_and_list",
    call(**NO_URL, evidence_type="web_page", predicted_event=EVENT, standpoint_author_id="John Smith"),
    s_found_meta("[1, 2]"), lambda env, ctx: env.mp.setattr(env.obs, "_get_standpoint_config",
                                                          lambda: {"author_id_hard_gate": False}))
add("keys_none", call(**NO_URL, lifetime="LASTING", recall_summary="a line"), s_found)

# --- 10. similar list ---------------------------------------------------------------------------------------------------
_S = lambda *ms: (lambda env, ctx: [m(env, ctx) if callable(m) else m for m in ms])  # noqa: E731
_other = lambda i, sim, kind="semantic": (lambda env, ctx: _match(env, i, sim, "ev_9100", kind=kind))  # noqa: E731
_same = lambda i, sim, kind="semantic": (lambda env, ctx: _match(env, i, sim, ctx["ev"], kind=kind))  # noqa: E731
add("similar_empty_full", call(), s_found, s_similar(_S()))
add("similar_empty_search_failed", call(), s_found, s_similar(_S(), ran="none", reason="search_failed"))
add("similar_empty_keywords_only", call(), s_found, s_similar(_S(), ran="keywords", reason="no_query_vector"))
add("similar_empty_semantic_only", call(), s_found, s_similar(_S(), ran="semantic", reason="keyword_search_failed"))
add("similar_keyword_same_source", call(), s_found, s_similar(_S(_same(1, None, "keyword"))))
add("similar_keyword_other_source", call(), s_found, s_similar(_S(_other(1, None, "keyword"))))
add("similar_duplicate_document", call(), s_found, s_similar(_S(_same(1, 0.9))))
add("similar_duplicate_web_page", call(url="https://web.example.org/a", title="Web"),
    lambda env, ctx: {"ev": fx_evidence(env, url="https://web.example.org/a", title="Web")},
    s_similar(_S(_same(1, 0.9))))
add("similar_possible_duplicate_file", call(**NO_URL), s_file_evidence, lambda env, ctx: ctx.update(ev=ctx["fev"]),
    s_similar(_S(_same(1, 0.95))))
add("similar_not_duplicate_file_below_cut", call(**NO_URL), s_file_evidence, lambda env, ctx: ctx.update(ev=ctx["fev"]),
    s_similar(_S(_same(1, 0.9))))
add("similar_distinct_same_source", call(), s_found, s_similar(_S(_same(1, 0.7))))
add("similar_corroborate", call(), s_found, s_similar(_S(_other(1, 0.8))))
add("similar_related", call(), s_found, s_similar(_S(_other(1, 0.55))))
add("similar_weak", call(), s_found, s_similar(_S(_other(1, 0.45))))
add("similar_polarity_on", call(), s_found, s_similar(_S(_other(1, 0.8), _other(2, 0.5))), s_polarity)
add("similar_polarity_on_same_source", call(), s_found, s_similar(_S(_same(1, 0.7))), s_polarity)
add("similar_new_evidence_none_same", call(), s_similar(_S(_other(1, 0.8))))
add("similar_many_every_severity", call(**PRED), s_found, s_similar(_S(
    _same(1, 0.9), _same(2, 0.7), _same(3, None, "keyword"), _other(4, 0.8), _other(5, 0.55), _other(6, 0.45),
    _other(7, None, "keyword"), _other(8, 0.9), _other(9, 0.8), _other(10, 0.8), _other(11, 0.46), _other(12, 0.47),
    _other(13, 0.44), _other(14, 0.43), _other(15, 0.42), _other(16, 0.41))), s_polarity)
add("similar_real_search", call(), lambda env, ctx: {"ev": fx_evidence(env, url="https://older.example.org/p", title="Older")},
    lambda env, ctx: {"old": fx_observation(env, CLAIM, ctx["ev"], embed=True),
                      "old2": fx_observation(env, "The quantity rose by nine percent per the older page.", ctx["ev"], embed=True)})

# --- 11. refusals: each alone, and each neighbouring pair that one call can make at once -----------------------------
# (mods, setup) per refusal, in the order the body makes the checks
SLOTS = {
    "not_bool": (dict(is_predictive="false"), None),
    "recall_long": (dict(recall_summary="r" * 300), None),
    "session_and_url": (dict(session_id="rec-session-1"), None),
    "session_unknown": (dict(url="", title="", session_id="no-such-session"), None),
    "missing_claim": (dict(claim=""), None),
    "bad_quote_type": (dict(quote_type="bogus"), None),
    "bad_source_class": (dict(source_class="bogus"), None),
    "bad_lineage": (dict(standpoint_lineage="Bad Lineage"), None),
    "bad_arch": (dict(standpoint_architecture="quantum"), None),
    "author_shape": (dict(standpoint_author_id="John Smith"), None),
    "author_dangling": (dict(standpoint_author_id="pn_9999"), None),
    "bad_fs_class": (dict(fs_class="bogus"), None),
    "bad_lifetime": (dict(lifetime="forever"), None),
    "bad_evidence_type": (dict(evidence_type="bogus"), None),
    "nul_claim": (dict(claim="a\x00b"), None),
    "no_source": (dict(url="", title=""), None),
    "no_title": (dict(title=""), None),
    "file_quote_absent": (dict(url=lambda env, ctx: ctx["file"], title="a local page",
                               quoted_text="A quote that is not in the file at all."), s_file),
    "file_missing": (dict(url="file:///no-such-folder-for-the-recorder/page.md", title="a local page"), None),
    "file_uncommitted": (dict(url=lambda env, ctx: ctx["gitfile"], title="a git page"), s_git_file(False)),
    "file_git_sha_unknown": (dict(url=lambda env, ctx: ctx["gitfile"], title="a git page", git_sha="0" * 40),
                             s_git_file(True)),
    "short_quote": (dict(quoted_text="short"), None),
    "bad_scheme": (dict(url="conversation://x"), None),
    "evidence_missing": (dict(url="", title="", evidence_id="ev_9999"), None),
    "ev_file_quote_absent": (dict(url="", title="", evidence_id=lambda env, ctx: ctx["fev"],
                                  quoted_text="A quote that is not in the file at all."), s_file_evidence),
    "ev_short_quote": (dict(url="", title="", evidence_id=EV, quoted_text="short"), s_found),
    "ev_file_uncommitted": (dict(url="", title="", evidence_id=lambda env, ctx: ctx["gev"]), s_git_evidence(False)),
}
for _name, (_mods, _setup) in SLOTS.items():
    add(f"refuse_{_name}", call(**_mods), *([_setup] if _setup else []))

_PAIRS = [
    ("not_bool", "recall_long"), ("recall_long", "session_and_url"), ("session_and_url", "session_unknown"),
    ("session_unknown", "missing_claim"), ("missing_claim", "bad_quote_type"), ("bad_quote_type", "bad_source_class"),
    ("bad_source_class", "bad_lineage"), ("bad_lineage", "bad_arch"), ("bad_arch", "author_shape"),
    ("bad_arch", "author_dangling"), ("author_shape", "bad_fs_class"), ("author_dangling", "bad_fs_class"),
    ("bad_fs_class", "bad_lifetime"), ("bad_lifetime", "bad_evidence_type"), ("bad_evidence_type", "nul_claim"),
    ("bad_evidence_type", "no_source"), ("nul_claim", "no_title"), ("no_title", "file_missing"),
    ("no_title", "short_quote"), ("short_quote", "bad_scheme"),
]
# Not made at once by any call: the two forms of the author id (one value); no url / url without title; a url
# source with the evidence id source (the plan, the id's own checks); a file url with a web url.


def _merge(first, second):
    mods = {}
    setups = []
    for name in (first, second):
        m, s = SLOTS[name]
        mods.update(m)
        if s is not None and s not in setups:
            setups.append(s)
    return mods, setups


for _a, _b in _PAIRS:
    _mods, _setups = _merge(_a, _b)
    if "no_title" in (_a, _b):
        _mods["title"] = ""  # the later slot's own title must not hide this one
    if (_a, _b) == ("session_and_url", "session_unknown"):
        _mods = dict(session_id="no-such-session")  # a url beside the session id, and a session that is not there
    add(f"refuse_pair_{_a}__{_b}", call(**_mods), *_setups)

add("refuse_pair_file_uncommitted__file_quote_absent",
    call(url=lambda env, ctx: ctx["gitfile"], title="a git page", quoted_text="A quote that is not in the file at all."),
    s_git_file(False))
add("refuse_pair_ev_file_quote_absent__ev_file_uncommitted",
    call(url="", title="", evidence_id=lambda env, ctx: ctx["gev"], quoted_text="A quote that is not in the file at all."),
    s_git_evidence(False))

# vector refusals, the vanished row, the changed row (the refusals that come with a write)
add("refuse_vector_epoch_new_url", call(), s_switch_model_when(lambda t: t == TITLE))
add("refuse_vector_epoch_found_url", call(recall_summary="a recall line"), s_found,
    s_switch_model_when(lambda t: t.startswith(CLAIM + "\n")))
add("refuse_vector_text_new_url", call(), s_prepare_text_changed(lambda t: t == TITLE))
add("refuse_vector_text_found_url", call(), s_found, s_prepare_text_changed(lambda t: t == CLAIM))
add("refuse_evidence_vanished_after_insert", call(), lambda env, ctx: env.mp.setattr(
    env.obs, "_insert_evidence_row", lambda conn, plan: ("ev_9999", True, None)))
add("refuse_changed_found_url", call(evidence_type="web_page"), s_found,
    s_other_connection("UPDATE nodes SET metadata = '{\"someone_else\": 1}' WHERE id = ?", lambda ctx: (ctx["ev"],)))
add("refuse_pair_vector_epoch__changed", call(**NO_URL, evidence_type="web_page", recall_summary="a recall line"), s_found,
    s_other_connection("UPDATE nodes SET metadata = '{\"someone_else\": 1}' WHERE id = ?", lambda ctx: (ctx["ev"],)),
    s_switch_model_when(lambda t: t.startswith(CLAIM + "\n")))
add("refuse_pair_ev_file_uncommitted__vector", call(url="", title="", evidence_id=lambda env, ctx: ctx["gev"]),
    s_git_evidence(False), s_switch_model_when(lambda t: True))

# --- 12. failure while the reply is built --------------------------------------------------------------------------
add("reply_polarity_raises", call(), s_found, s_similar(_S(_other(1, 0.8))), s_raise("obs", "_compute_polarity_alerts"))
add("reply_thresholds_raise", call(), s_found, s_similar(_S(_other(1, 0.8))),
    lambda env, ctx: setattr(env.knobs, "thresholds_raise", True))
add("reply_polarity_raises_and_metadata_changed", call(evidence_type="web_page"), s_found,
    s_similar(_S(_other(1, 0.8))), s_raise("obs", "_compute_polarity_alerts"),
    s_other_connection("UPDATE nodes SET metadata = '{\"someone_else\": 1}' WHERE id = ?", lambda ctx: (ctx["ev"],)))

# --- 14. after the commit -------------------------------------------------------------------------------------------
add("after_evidence_lost", call(), s_verify("source_url", "DURABILITY_NOT_DURABLE"))
add("after_evidence_undecided", call(), s_verify("source_url", "DURABILITY_INDETERMINATE"))
add("after_observation_lost", call(), s_verify("claim", "DURABILITY_NOT_DURABLE"))
add("after_observation_undecided", call(), s_verify("claim", "DURABILITY_INDETERMINATE"))
add("after_observation_lost_found_url", call(), s_found, s_verify("claim", "DURABILITY_NOT_DURABLE"))
add("after_both_lost", call(), lambda env, ctx: setattr(
    env.knobs, "verify_override", lambda nid, f: (env.core.DURABILITY_NOT_DURABLE, {"planted": True})))
add("after_anchoring_log_raises", call(), lambda env, ctx: setattr(env.knobs, "log_boom", True))
add("after_emit_raises", call(), s_raise("obs", "emit_if_initialized"))
add("after_telemetry_raises_too", call(), s_raise("obs", "emit_if_initialized"), s_raise("obs", "write_telemetry_record"))

# --- the same calls through the batch ----------------------------------------------------------------------------------
_B = [item("First batch claim about the page."), item("Second batch claim about the page.")]
add("batch_two_items_new_url", batch(_B))
add("batch_two_items_found_url", batch(_B), s_found)
add("batch_two_items_by_evidence_id", batch(_B, url="", title="", evidence_id=EV), s_found)
add("batch_two_items_one_new_event", batch([item(_B[0]["claim"], **PRED), item(_B[1]["claim"], **PRED)]))
add("batch_lifetime_mixed", batch([item(_B[0]["claim"], lifetime="LASTING"), item(_B[1]["claim"])]))
for _pos, _label in ((0, "first"), (1, "middle"), (2, "last")):
    _items = [item(f"Batch claim number {i} about the page.") for i in range(3)]
    _items[_pos] = dict(_items[_pos], quote_type="bogus")
    add(f"batch_refused_{_label}", batch(_items))
_items = [item(f"Batch claim number {i} about the page.") for i in range(3)]
add("batch_refused_every_item", batch([dict(i, quote_type="bogus") for i in _items]))
add("batch_refused_vector_first_then_created", batch(_B), s_switch_model_when(lambda t: t == "First batch claim about the page."))
add("batch_three_items_by_evidence_id", batch([item(_B[0]["claim"]), item(_B[1]["claim"]), item("Third batch claim about the page.")],
                                                   url="", title="", evidence_id=EV), s_found)
