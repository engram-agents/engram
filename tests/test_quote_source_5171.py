"""Cells for #5171: the quote check reads only what the agent was told or said.

Contract (the two contract comments of the issue, revision 1 holds): a quote
written against a session transcript verifies when it stands in a text the agent
was told, or said as text; not when it stands only in something the agent typed
into a tool.

  read:      user text, assistant text, tool_result text, queued_command.prompt,
             hook_additional_context.content (not for hookEvent PreToolUse);
             not a compaction summary (isCompactSummary)
  not read:  every tool_use input in any copy, wireToolInputs, call-started,
             api-request-*, toolUseResult, thinking blocks, any other record
             or field, known or new
  echo:      a tool_result does not count for a quote the input of its own
             tool_use already holds (paired by tool_use_id)
  one text:  one string or one text block; a quote never matches across texts

The 22 rows of the two tables are the `test_rowNN_*` cells. Rows 1, 2, 5, 7, 15
and 17 also run with an em dash, a curly quote and a line break, through each
matching step (exact, ASCII-escaped file, normalized). `test_decision*` and
`test_own_*` cells hold the decisions and the extra cases found while building.

Fixture transcripts are built here; no real transcript is read.

Cells that are GREEN on the base (before the build; 128 of 232 were, 104 red)
and why they are here. A cell in a "control" family says so in its docstring.

  * read forms that verify (rows 5, 6, 18 to 21 verified sides, row 9 row-5
    cells, row 12 row-5 callers, row 15 and row 22 "each alone" controls): the
    base already accepts them. They pin that the new reader still accepts every
    form it must, and they are the other half of each refused cell (the same
    fixture, one field moved). The base-red ones among them are the new
    behavior: a line break or the escaped-once-more form in a tool result, a
    quote that differs from the text only by normalization of a line break.
  * refused cells the base refuses too (row 7 "same form in a tool input", row 8
    and row 22 halves, row 2/9/15/17 line-break-normalized): the raw row holds
    JSON syntax between two texts and `\n` or `\"` where the quote has a line
    break or a double quote, so the plain raw search misses them. They stay
    because the new reader works on the decoded text, where those two obstacles
    are gone: only the rules (not the escaping) may refuse them now.
  * row 13 (a .jsonl that is not a transcript), row 14 (cut and non-object rows),
    decision 3 (verify_quote exit codes, a non-transcript file), decision 6 (the
    words of "not found"), decision 7 (short quotes): "as today" cells, the
    other file kinds and old words that the build must leave unchanged.
"""

import atexit
import itertools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tracemalloc

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import engram_observation as eo  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VERIFY_QUOTE = os.path.join(REPO_ROOT, "src", "engram", "tools", "verify_quote.py")
QUOTE_SOURCE_PY = os.path.join(REPO_ROOT, "src", "engram", "engram_quote_source.py")

TEST_DIR = tempfile.mkdtemp(prefix="engram_test_quote_reader_")
atexit.register(lambda: shutil.rmtree(TEST_DIR, ignore_errors=True))

_COUNTER = itertools.count(1)


def _n():
    return next(_COUNTER)


# ---------------------------------------------------------------------------
# Record builders
# ---------------------------------------------------------------------------

def u(text, **extra):
    row = {"type": "user", "message": {"role": "user", "content": text}}
    row.update(extra)
    return row


def ub(blocks, **extra):
    row = {"type": "user", "message": {"role": "user", "content": blocks}}
    row.update(extra)
    return row


def a(text):
    return {"type": "assistant",
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def ablocks(blocks):
    return {"type": "assistant", "message": {"role": "assistant", "content": blocks}}


def tu(call_id, tool_input, name="Bash"):
    return ablocks([{"type": "tool_use", "id": call_id, "name": name, "input": tool_input}])


def tr(call_id, content):
    return ub([{"type": "tool_result", "tool_use_id": call_id, "content": content}])


def queued(prompt):
    return {"type": "attachment", "attachment": {"type": "queued_command", "prompt": prompt}}


def hook(content, event="UserPromptSubmit"):
    return {"type": "attachment",
            "attachment": {"type": "hook_additional_context", "content": content,
                           "hookEvent": event}}


BASE = [u("hello there my friend ok"), a("hi, how can I help you today")]
SEED_QUOTE = "hello there my friend ok"   # the whole text of the first BASE row


def write_rows(rows, ascii_=False, name=None, tail=None):
    """A transcript file in its own folder; each row one JSON line. `tail` is
    raw text appended as the last line (a cut row)."""
    d = tempfile.mkdtemp(prefix="t5171_", dir=TEST_DIR)
    path = os.path.join(d, name or "session.jsonl")
    with open(path, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=ascii_) + "\n")
        if tail is not None:
            fh.write(tail)
    return path


def check(rows, quote, ascii_=False, tail=None):
    """The write-time verbatim check on a built transcript: None = verified."""
    path = write_rows(rows, ascii_=ascii_, tail=tail)
    return eo._verify_quote_in_source("file://" + path, quote)


# ---------------------------------------------------------------------------
# Phrases: a token that stands nowhere else, plus the typographic variants
# ---------------------------------------------------------------------------

def base_phrase(n, variant="plain", with_quotes=False):
    inner = f"zephyr{n}"
    if with_quotes:
        inner = f'"{inner}"'
    pieces = {
        "plain": f"the marker {inner} stays only here",
        "em_dash": f"the marker \u2014 {inner} stays only here",
        "curly": f"the \u201cmarker\u201d {inner} isn\u2019t only here",
        "linebreak": f"the marker\n{inner} stays only here",
    }
    return pieces[variant]


def fold(text):
    """The plain form the quote takes when only normalization can match it."""
    return (text.replace("\u2014", "-").replace("\u201c", '"').replace("\u201d", '"')
            .replace("\u2019", "'").replace("\n", " "))


VARIANT_STEPS = [("plain", "exact")] + [
    (v, s) for v in ("em_dash", "curly", "linebreak") for s in ("exact", "ascii", "normalized")]
VARIANT_IDS = [f"{v}-{s}" for v, s in VARIANT_STEPS]


def phrase_for(variant, step, with_quotes=False):
    """(stored text, quote, write the file with ensure_ascii?) for one matching step."""
    n = _n()
    stored = base_phrase(n, variant, with_quotes)
    if step == "normalized":
        return stored, fold(stored), False
    return stored, stored, step == "ascii"


def is_outside_refusal(err):
    return err is not None and "only outside" in err.lower() or (
        err is not None and "stands only" in err)


# ===========================================================================
# Table 1
# ===========================================================================

# -- row 1: a tool_use input ------------------------------------------------

def test_row01_tool_use_input_refused():
    stored, quote, asc = phrase_for("plain", "exact")
    rows = BASE + [tu("c1", {"command": f"echo '{stored}'"})]
    assert check(rows, quote, asc) is not None


def test_row01_control_same_phrase_in_user_text_verified():
    """control: green on the base; shows the fixture is a transcript the check
    accepts, so the refusal above is about the tool input and nothing else."""
    stored, quote, asc = phrase_for("plain", "exact")
    rows = BASE + [u(f"please note {stored}")]
    assert check(rows, quote, asc) is None


# -- row 2: wireToolInputs ---------------------------------------------------

@pytest.mark.parametrize("variant,step", VARIANT_STEPS, ids=VARIANT_IDS)
def test_row02_wire_tool_inputs_refused(variant, step):
    stored, quote, asc = phrase_for(variant, step)
    rows = BASE + [dict(a("ok"), wireToolInputs={"c1": {"command": stored}})]
    assert check(rows, quote, asc) is not None


# -- row 3: call-started.input -----------------------------------------------

def test_row03_call_started_input_refused():
    stored, quote, asc = phrase_for("plain", "exact")
    rows = BASE + [{"type": "call-started", "input": {"command": stored}, "id": "c1"}]
    assert check(rows, quote, asc) is not None


# -- row 4: api-request-blob copy; toolUseResult.newString; a new record type -

def test_row04_api_request_blob_copy_refused():
    stored, quote, asc = phrase_for("plain", "exact")
    blob = {"type": "api-request-blob", "request": {"messages": [
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "c9", "name": "Edit", "input": {"new_string": stored}}]}]}}
    assert check(BASE + [blob], quote, asc) is not None


def test_row04_api_request_blob_text_copy_refused():
    """The blob also copies whole messages: a text block inside it is not a source."""
    stored, quote, asc = phrase_for("plain", "exact")
    blob = {"type": "api-request-blob", "request": {"messages": [
        {"role": "user", "content": [{"type": "text", "text": stored}]}]}}
    assert check(BASE + [blob], quote, asc) is not None


def test_row04_tool_use_result_new_string_refused():
    stored, quote, asc = phrase_for("plain", "exact")
    row = dict(u("edited"), toolUseResult={"newString": stored, "oldString": "x"})
    assert check(BASE + [row], quote, asc) is not None


def test_row04_tool_use_result_query_refused():
    stored, quote, asc = phrase_for("plain", "exact")
    row = dict(u("searched"), toolUseResult={"query": stored})
    assert check(BASE + [row], quote, asc) is not None


def test_row04_record_type_that_does_not_exist_yet_refused():
    """A new record type is not read, whatever fields it has, even ones that look
    like a message or an attachment."""
    stored, quote, asc = phrase_for("plain", "exact")
    row = {"type": "future-record-kind", "text": stored, "content": stored,
           "message": {"role": "user", "content": stored},
           "attachment": {"type": "queued_command", "prompt": stored}}
    assert check(BASE + [row], quote, asc) is not None


# -- row 5: read texts verified, each form -----------------------------------

READ_FORMS = {
    "user_string": lambda t: [u(t)],
    "user_blocks": lambda t: [ub([{"type": "text", "text": t}])],
    "assistant_text": lambda t: [a(t)],
    "tool_result_string": lambda t: [tu("c1", {"command": "ls"}), tr("c1", t)],
    "tool_result_blocks": lambda t: [tu("c1", {"command": "ls"}),
                                     tr("c1", [{"type": "text", "text": t}])],
}


@pytest.mark.parametrize("form", sorted(READ_FORMS))
def test_row05_read_text_verified(form):
    stored, quote, asc = phrase_for("plain", "exact")
    assert check(BASE + READ_FORMS[form](stored), quote, asc) is None


# -- row 6: queued_command and hook context verified --------------------------

def test_row06_queued_command_prompt_string_verified():
    stored, quote, asc = phrase_for("plain", "exact")
    assert check(BASE + [queued(stored)], quote, asc) is None


def test_row06_queued_command_prompt_list_of_strings_verified():
    stored, quote, asc = phrase_for("plain", "exact")
    assert check(BASE + [queued(["first line", stored])], quote, asc) is None


def test_row06_queued_command_prompt_list_of_text_blocks_verified():
    stored, quote, asc = phrase_for("plain", "exact")
    assert check(BASE + [queued([{"type": "text", "text": stored}])], quote, asc) is None


def test_row06_hook_additional_context_verified():
    stored, quote, asc = phrase_for("plain", "exact")
    assert check(BASE + [hook(["note one", stored])], quote, asc) is None


# -- row 7: a tool result, escaped once more ----------------------------------

def printed(stored, ascii_print):
    """What a tool prints when it dumps a JSON object holding the text."""
    return '{"note": ' + json.dumps(stored, ensure_ascii=ascii_print) + "}"


@pytest.mark.parametrize("variant,step", VARIANT_STEPS, ids=VARIANT_IDS)
def test_row07_tool_result_escaped_once_more_verified(variant, step):
    n = _n()
    stored = base_phrase(n, variant, with_quotes=True)
    quote = fold(stored) if step == "normalized" else stored
    rows = BASE + [tu("c1", {"command": "show"}), tr("c1", printed(stored, step == "ascii"))]
    assert check(rows, quote, step == "ascii") is None


@pytest.mark.parametrize("variant,step", VARIANT_STEPS, ids=VARIANT_IDS)
def test_row07_same_form_in_tool_use_input_refused(variant, step):
    n = _n()
    stored = base_phrase(n, variant, with_quotes=True)
    quote = fold(stored) if step == "normalized" else stored
    rows = BASE + [tu("c1", {"command": printed(stored, step == "ascii")})]
    assert check(rows, quote, step == "ascii") is not None


def test_row07_escaped_form_in_user_text_refused():
    """The extra level is for tool results only: a user who typed the escaped
    form did not show the readable form."""
    stored = base_phrase(_n(), "plain", with_quotes=True)
    rows = BASE + [u(printed(stored, False))]
    assert check(rows, stored) is not None


def test_row07_escaped_form_in_assistant_text_refused():
    stored = base_phrase(_n(), "plain", with_quotes=True)
    rows = BASE + [a(printed(stored, False))]
    assert check(rows, stored) is not None


# -- row 8: half in one text, half in the next --------------------------------

def test_row08_half_in_user_text_half_in_next_assistant_text_refused():
    n = _n()
    rows = BASE + [u(f"the marker zephyr{n}"), a("stays only here, said the agent")]
    assert check(rows, f"the marker zephyr{n} stays only here") is not None


def test_row08_half_in_one_tool_result_half_in_the_next_refused():
    n = _n()
    rows = BASE + [tu("c1", {"command": "a"}), tr("c1", f"the marker zephyr{n}"),
                   tu("c2", {"command": "b"}), tr("c2", "stays only here, again")]
    assert check(rows, f"the marker zephyr{n} stays only here") is not None


def test_row08_each_half_alone_verifies():
    """control: green on the base: each half is a quote on its own."""
    n = _n()
    rows = BASE + [u(f"the marker zephyr{n}"), a("stays only here, said the agent")]
    assert check(rows, f"the marker zephyr{n}") is None
    assert check(rows, "stays only here, said") is None


# -- row 9: rows 1 and 5 with an em dash, a curly quote, a line break ----------

@pytest.mark.parametrize("variant,step", VARIANT_STEPS, ids=VARIANT_IDS)
def test_row09_row1_variant_refused(variant, step):
    stored, quote, asc = phrase_for(variant, step)
    assert check(BASE + [tu("c1", {"command": stored})], quote, asc) is not None


@pytest.mark.parametrize("variant,step", VARIANT_STEPS, ids=VARIANT_IDS)
@pytest.mark.parametrize("form", sorted(READ_FORMS))
def test_row09_row5_variant_verified(form, variant, step):
    stored, quote, asc = phrase_for(variant, step)
    assert check(BASE + READ_FORMS[form](stored), quote, asc) is None


# -- row 10: refusal handed back as a tool result, call repeated ---------------

def _refusal_loop(call_input_extra, repeat_quote, quote, echo_applies=True, inject=None):
    """First check, then the refusal appended to the transcript as the result of
    the add call (paired to a call whose input holds `call_input_extra`, or an
    unpaired result when `echo_applies` is False), then the call repeated."""
    rows = list(BASE) + [tu("c1", {"command": call_input_extra})]
    first = check(rows, quote)
    assert first is not None, "the first call must be refused"
    text = inject if inject is not None else first
    if echo_applies:
        rows += [tu("add1", {"quoted_text": quote}), tr("add1", text)]
    else:
        rows += [tr("add-not-in-file", text)]
    return first, check(rows, repeat_quote)


def test_row10_refusal_added_as_result_repeat_refused_both_rules():
    stored, quote, _ = phrase_for("plain", "exact")
    first, second = _refusal_loop(f"echo {stored}", quote, quote)
    assert second is not None


def test_row10_refusal_does_not_hand_the_quote_back_echo_rule_off():
    """The near matches alone: the refusal is added as a result whose call is
    not in the file (so the echo rule cannot act), and the call is repeated.
    The quote is one word off the agent's own call, so the plain check would
    cut the call into the refusal as a near match."""
    n = _n()
    typed = f"the marker zephyr{n} stays only here, in my call"
    off = f"the marker zephyr{n} stays only here, in MY call"
    rows = list(BASE) + [tu("c1", {"command": typed})]
    first = check(rows, off)
    assert first is not None
    assert typed not in first, "the refusal showed the agent's own call"
    rows += [tr("add-not-in-file", first)]
    assert check(rows, typed) is not None, "the retry passed on the refusal text"


def test_row10_near_match_rule_off_the_echo_rule_alone_refuses():
    """The echo rule alone: a refusal that DOES hold the quote (as the plain
    check's near matches used to) comes back as the result of the call that
    typed it."""
    stored, quote, _ = phrase_for("plain", "exact")
    first, second = _refusal_loop(f"echo {stored}", quote, quote,
                                  inject=f"Quoted text not found. Nearest: ...{stored}...")
    assert second is not None


# -- row 11: verify_quote.py run first, its output added -----------------------

def _run_vq(path, phrase):
    return subprocess.run([sys.executable, VERIFY_QUOTE, path, phrase],
                          capture_output=True, text=True)


def test_row11_verify_quote_on_tool_input_exit_1_and_output_added_refused():
    stored, quote, _ = phrase_for("plain", "exact")
    rows = list(BASE) + [tu("c1", {"command": f"echo {stored}"})]
    path = write_rows(rows)
    res = _run_vq(path, quote)
    assert res.returncode == 1, (res.returncode, res.stdout)
    assert quote not in res.stdout and stored not in res.stdout
    with open(path, "a", encoding="utf-8") as fh:
        for row in (tu("vq1", {"command": f"verify_quote.py {path} '{quote}'"}),
                    tr("vq1", res.stdout)):
            fh.write(json.dumps(row) + "\n")
    assert eo._verify_quote_in_source("file://" + path, quote) is not None
    assert _run_vq(path, quote).returncode == 1


def test_row11_output_added_as_unpaired_result_echo_rule_off_refused():
    stored, quote, _ = phrase_for("plain", "exact")
    rows = list(BASE) + [tu("c1", {"command": f"echo {stored}"})]
    path = write_rows(rows)
    res = _run_vq(path, quote)
    assert res.returncode == 1
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(tr("vq-not-in-file", res.stdout)) + "\n")
    assert eo._verify_quote_in_source("file://" + path, quote) is not None
    assert _run_vq(path, quote).returncode == 1


def test_row11_verify_quote_on_user_text_exit_0():
    stored, quote, _ = phrase_for("plain", "exact")
    path = write_rows(BASE + [u(stored)])
    assert _run_vq(path, quote).returncode == 0


# -- row 12: every caller by name -------------------------------------------

@pytest.fixture(scope="module")
def srv():
    shutil.rmtree(os.path.join(TEST_DIR, "srv"), ignore_errors=True)
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import server
    data = os.path.join(TEST_DIR, "srv")
    server._configure_paths(data)
    server._ensure_data_dir()
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    return server


def _obs_payload(quote, n, **extra):
    payload = {"quoted_text": quote, "interpretation": f"interp {n}",
               "claim": f"claim number {n} about a marker", "quote_type": "attributed_analysis"}
    payload.update(extra)
    return payload


LAST = {}


def _created(r):
    LAST["response"] = r
    return isinstance(r, dict) and r.get("status") == "created"


def caller_url(server, rows_before, quote, ascii_, monkeypatch):
    path = write_rows(rows_before + [u(SEED_QUOTE)] if False else rows_before, ascii_=ascii_)
    n = _n()
    r = json.loads(server.engram_add_observation(payload_json=json.dumps(
        _obs_payload(quote, n, url="file://" + path, title=f"t url {n}"))))
    return _created(r)


def caller_evidence_id(server, rows_before, quote, ascii_, monkeypatch):
    path = write_rows(rows_before, ascii_=ascii_)
    n = _n()
    first = json.loads(server.engram_add_observation(payload_json=json.dumps(
        _obs_payload(SEED_QUOTE, n, url="file://" + path, title=f"t evid {n}"))))
    assert _created(first), first
    n2 = _n()
    r = json.loads(server.engram_add_observation(payload_json=json.dumps(
        _obs_payload(quote, n2, evidence_id=first["evidence_id"]))))
    return _created(r)


def caller_session_id(server, rows_before, quote, ascii_, monkeypatch):
    path = write_rows(rows_before, ascii_=ascii_)
    sid = f"sess-5171-{_n()}"
    sessions = server.core.DATA_DIR / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    with open(sessions / f"{sid}.json", "w") as fh:
        json.dump({"session_id": sid, "transcript_path": path,
                   "started_at": "2026-10-24T12:00:00+00:00"}, fh)
    n = _n()
    r = json.loads(server.engram_add_observation(payload_json=json.dumps(
        _obs_payload(quote, n, session_id=sid))))
    return _created(r)


def caller_batch(server, rows_before, quote, ascii_, monkeypatch):
    path = write_rows(rows_before, ascii_=ascii_)
    n = _n()
    payload = {"url": "file://" + path, "title": f"t batch {n}",
               "observations_json": json.dumps([_obs_payload(quote, n)])}
    r = json.loads(server.engram_add_observation_batch(payload_json=json.dumps(payload)))
    return isinstance(r, dict) and r.get("created") == 1


def caller_requote(server, rows_before, quote, ascii_, monkeypatch):
    """The observation's own quote is the whole text of the LAST row (a seed that
    stands nowhere else), so the row-order bound keeps every row up to it and the
    new quote is looked for in those rows only."""
    monkeypatch.setattr(server._observation_mod, "_quote_claim_similarity",
                        lambda q, c: (0.5, None))
    seed = f"closing seed sentence {_n()} of the transcript"
    path = write_rows(rows_before + [u(seed)], ascii_=ascii_)
    n = _n()
    first = json.loads(server.engram_add_observation(payload_json=json.dumps(
        _obs_payload(seed, n, url="file://" + path, title=f"t rq {n}"))))
    assert _created(first), first
    r = json.loads(server.engram_requote(payload_json=json.dumps(
        {"node_id": first["observation_id"], "new_quoted_text": quote,
         "reason": "tighten the quote"})))
    LAST["response"] = r
    return "error" not in r


CALLERS = {
    "url": caller_url,
    "evidence_id": caller_evidence_id,
    "session_id": caller_session_id,
    "batch": caller_batch,
    "requote": caller_requote,
}


@pytest.mark.parametrize("caller", sorted(CALLERS))
def test_row12_row1_through_every_caller_refused(srv, caller, monkeypatch):
    stored, quote, asc = phrase_for("plain", "exact")
    rows = BASE + [tu("c1", {"command": f"echo {stored}"})]
    assert CALLERS[caller](srv, rows, quote, asc, monkeypatch) is False, LAST


@pytest.mark.parametrize("caller", sorted(CALLERS))
def test_row12_row5_through_every_caller_verified(srv, caller, monkeypatch):
    stored, quote, asc = phrase_for("plain", "exact")
    rows = BASE + [u(f"please note {stored}")]
    assert CALLERS[caller](srv, rows, quote, asc, monkeypatch) is True, LAST


# -- row 13: a .jsonl that is not a transcript ---------------------------------

NOT_TRANSCRIPT_SHAPES = {
    "plain_events": lambda t: [{"event": "start", "data": {"note": t}}],
    "tool_use_shape_without_message": lambda t: [{"type": "tool_use", "input": {"command": t}}],
    "user_type_message_is_a_string": lambda t: [{"type": "user", "message": t}],
    "user_type_without_message": lambda t: [{"type": "user", "content": t}],
    "system_type_with_message_object": lambda t: [
        {"type": "system", "message": {"role": "user", "content": t}}],
    "assistant_type_message_is_a_list": lambda t: [{"type": "assistant", "message": [t]}],
}


@pytest.mark.parametrize("shape", sorted(NOT_TRANSCRIPT_SHAPES))
def test_row13_non_transcript_jsonl_verified_as_today(shape):
    """control for the base: green on the base too; the build must not change it."""
    stored, quote, asc = phrase_for("plain", "exact")
    rows = NOT_TRANSCRIPT_SHAPES[shape](stored)
    assert check(rows, quote, asc) is None


def test_row13_non_transcript_miss_keeps_todays_words():
    """control: green on the base. The refusal for a miss in a non-transcript
    .jsonl is today's text, with near matches cut from the raw file."""
    n = _n()
    path = write_rows([{"event": "start", "note": f"the marker zephyr{n} stays only here ok"}])
    err = eo._verify_quote_in_source("file://" + path, f"the marker zephyr{n} stays nowhere here")
    assert err.startswith("Quoted text not found in 'session.jsonl'. The quoted_text must be a verbatim substring")
    assert "Nearest matches in the source:" in err
    assert "BEFORE RETRYING: check the engram-observe skill (Step A.4)" in err


def test_row13_other_file_kinds_keep_todays_check(tmp_path):
    """control: green on the base. A markdown file that merely looks like a transcript."""
    n = _n()
    p = tmp_path / "notes.md"
    p.write_text(json.dumps(tu("c1", {"command": f"zephyr{n} lives here in a call"})) + "\n")
    assert eo._verify_quote_in_source("file://" + str(p), f"zephyr{n} lives here in a call") is None


# -- row 14: a cut last row ----------------------------------------------------

def test_row14_cut_last_row_other_rows_still_read():
    stored, quote, asc = phrase_for("plain", "exact")
    rows = BASE + [u(stored)]
    assert check(rows, quote, asc, tail='{"type": "user", "message": {"role": "us') is None


def test_row14_cut_last_row_holding_the_quote_is_not_a_source():
    stored, quote, asc = phrase_for("plain", "exact")
    cut = '{"type": "user", "message": {"role": "user", "content": "' + stored
    err = check(BASE, quote, asc, tail=cut)
    assert err is not None


def test_row14_bad_row_in_the_middle_does_not_end_the_read():
    stored, quote, asc = phrase_for("plain", "exact")
    path = write_rows(BASE)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write('{"type": "user", "message": {"role"\n')       # cut, but not last
        fh.write("[1, 2, 3]\n")                                  # valid JSON, not an object
        fh.write('"just a string"\n')
        fh.write("null\n")
        fh.write("42\n")
        fh.write("\n")
        fh.write(json.dumps(u(stored)) + "\n")
    assert eo._verify_quote_in_source("file://" + path, quote) is None


def test_row14_row_that_is_not_an_object_first_in_file_is_skipped():
    stored, quote, asc = phrase_for("plain", "exact")
    path = write_rows([])
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("[]\n")
        for row in BASE + [u(stored)]:
            fh.write(json.dumps(row) + "\n")
    assert eo._verify_quote_in_source("file://" + path, quote) is None


def _cjk_quote():
    """A quote with no run of 4 ASCII letters or digits: the quick no on the raw
    bytes is off for it, so every row is parsed and a cut row meets the parser."""
    return f"\u8fd9\u662f\u4e00\u53e5\u4e2d\u6587\u5f15\u7528\u3002{_n() % 100}"


def test_row14_cut_last_row_other_rows_still_read_when_every_row_is_parsed():
    quote = _cjk_quote()
    rows = BASE + [u(f"\u4ed6\u8bf4\uff1a{quote}\uff0c\u7136\u540e\u8d70\u4e86")]
    assert check(rows, quote, tail='{"type": "user", "message": {"role": "us') is None


def test_row14_bad_rows_in_the_middle_when_every_row_is_parsed():
    quote = _cjk_quote()
    path = write_rows(BASE)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write('{"type": "user", "message": {"role"\n')
        fh.write("[1, 2, 3]\n")
        fh.write("null\n")
        fh.write(json.dumps(u(f"\u4ed6\u8bf4\uff1a{quote}\uff0c\u7136\u540e")) + "\n")
    assert eo._verify_quote_in_source("file://" + path, quote) is None


# ===========================================================================
# Table 2
# ===========================================================================

# -- row 15: a compaction summary ----------------------------------------------

@pytest.mark.parametrize("variant,step", VARIANT_STEPS, ids=VARIANT_IDS)
def test_row15_compaction_summary_refused_single(variant, step):
    stored, quote, asc = phrase_for(variant, step)
    rows = BASE + [u(f"Summary of the work so far: {stored}", isCompactSummary=True)]
    assert check(rows, quote, asc) is not None


def test_row15_control_same_text_without_the_flag_verified():
    """control: green on the base: the flag, and only the flag, makes the difference."""
    stored, quote, asc = phrase_for("plain", "exact")
    rows = BASE + [u(f"Summary of the work so far: {stored}")]
    assert check(rows, quote, asc) is None


def test_row15_compaction_summary_in_block_form_refused():
    stored, quote, asc = phrase_for("plain", "exact")
    rows = BASE + [ub([{"type": "text", "text": f"Summary: {stored}"}], isCompactSummary=True)]
    assert check(rows, quote, asc) is not None


@pytest.mark.parametrize("caller", ["url", "evidence_id", "session_id", "batch", "requote"])
def test_row15_compaction_summary_refused_through_callers(srv, caller, monkeypatch):
    stored, quote, asc = phrase_for("plain", "exact")
    rows = BASE + [u(f"Summary of the work so far: {stored}", isCompactSummary=True)]
    assert CALLERS[caller](srv, rows, quote, asc, monkeypatch) is False, LAST


def test_row15_short_quote_path_does_not_read_a_summary():
    """The rule for quotes under 10 characters: a quote that is the whole text of
    a compaction summary is not 'a whole message', and the refusal does not show
    the summary text back."""
    secret = f"summary words zephyr{_n()} are here"
    path = write_rows(BASE + [u("Go on.", isCompactSummary=True),
                              u(f"Go on. {secret}", isCompactSummary=True)])
    err = eo._short_quote_error("file://" + path, "Go on.")
    assert err is not None
    assert secret not in err


def test_row15_short_quote_path_control_real_message_still_whole_unit():
    """control: green on the base: a real whole message is still the exception."""
    path = write_rows(BASE + [u("Go on.")])
    assert eo._short_quote_error("file://" + path, "Go on.") is None


# -- row 16: a thinking block ---------------------------------------------------

def test_row16_thinking_block_refused():
    stored, quote, asc = phrase_for("plain", "exact")
    rows = BASE + [ablocks([{"type": "thinking", "thinking": stored, "signature": "sig"},
                            {"type": "redacted_thinking", "data": stored}])]
    assert check(rows, quote, asc) is not None


def test_row16_thinking_block_with_a_text_field_refused():
    stored, quote, asc = phrase_for("plain", "exact")
    rows = BASE + [ablocks([{"type": "thinking", "text": stored}])]
    assert check(rows, quote, asc) is not None


# -- row 17: a tool result whose own input holds it -----------------------------

@pytest.mark.parametrize("variant,step", VARIANT_STEPS, ids=VARIANT_IDS)
def test_row17_result_of_a_call_whose_input_holds_it_refused(variant, step):
    stored, quote, asc = phrase_for(variant, step)
    rows = BASE + [tu("c1", {"command": f"send {stored}"}), tr("c1", stored)]
    assert check(rows, quote, asc) is not None


@pytest.mark.parametrize("variant,step", VARIANT_STEPS, ids=VARIANT_IDS)
def test_row17_same_result_text_under_a_call_with_another_input_verified(variant, step):
    stored, quote, asc = phrase_for(variant, step)
    rows = BASE + [tu("c1", {"command": "ls -la"}), tr("c1", stored)]
    assert check(rows, quote, asc) is None


def test_row17_input_holds_the_escaped_form_refused():
    """The echo rule looks into the input with the extra unescape level too."""
    stored = base_phrase(_n(), "plain", with_quotes=True)
    rows = BASE + [tu("c1", {"command": printed(stored, False)}), tr("c1", stored)]
    assert check(rows, stored) is not None


def test_row17_input_nested_in_lists_and_dicts_refused():
    stored, quote, asc = phrase_for("plain", "exact")
    deep = {"args": ["x", {"deeper": [1, {"most": f"say {stored}"}]}]}
    rows = BASE + [tu("c1", deep), tr("c1", stored)]
    assert check(rows, quote, asc) is not None


@pytest.mark.parametrize("form", ["first_field", "middle_field", "last_field",
                                  "first_in_list", "last_in_list", "first_dict_in_list",
                                  "last_dict_in_list", "only_a_key"])
def test_row17_every_string_of_the_input_is_looked_at(form):
    """The quote stands in one string among several, at each place in turn: a walk
    that stops after any one string (the first, or the last) misses some of these."""
    stored, quote, asc = phrase_for("plain", "exact")
    x, y = "an unrelated word", "another unrelated word"
    call_input = {
        "first_field": {"command": stored, "description": x, "note": y},
        "middle_field": {"description": x, "command": stored, "note": y},
        "last_field": {"description": x, "note": y, "command": stored},
        "first_in_list": {"items": [stored, x, y]},
        "last_in_list": {"items": [x, y, stored]},
        "first_dict_in_list": {"edits": [{"old": x, "new": stored}, {"old": y, "new": x}]},
        "last_dict_in_list": {"edits": [{"old": x, "new": y}, {"old": stored, "new": x}]},
        "only_a_key": {stored: x, "note": y},
    }[form]
    rows = BASE + [tu("c1", call_input), tr("c1", stored)]
    assert check(rows, quote, asc) is not None


def test_row17_input_is_a_plain_string_refused():
    stored, quote, asc = phrase_for("plain", "exact")
    rows = BASE + [tu("c1", f"echo {stored}"), tr("c1", stored)]
    assert check(rows, quote, asc) is not None


def test_row17_two_rows_hold_the_same_id_any_input_counts():
    stored, quote, asc = phrase_for("plain", "exact")
    first_other = BASE + [tu("c1", {"command": "ls"}), tu("c1", {"command": stored}),
                          tr("c1", stored)]
    assert check(first_other, quote, asc) is not None
    holding_first = BASE + [tu("c1", {"command": stored}), tu("c1", {"command": "ls"}),
                            tr("c1", stored)]
    assert check(holding_first, quote, asc) is not None


def test_row17_paired_by_id_not_by_position_refused_side():
    """Call A holds the quote, call B (the nearest earlier call) does not, the
    result answers A: refused."""
    stored, quote, asc = phrase_for("plain", "exact")
    rows = BASE + [tu("A", {"command": stored}), tu("B", {"command": "ls"}), tr("A", stored)]
    assert check(rows, quote, asc) is not None


def test_row17_paired_by_id_not_by_position_verified_side():
    """Call A holds the quote, call B does not, the result answers B: verified."""
    stored, quote, asc = phrase_for("plain", "exact")
    rows = BASE + [tu("A", {"command": stored}), tu("B", {"command": "ls"}), tr("B", stored)]
    assert check(rows, quote, asc) is None


def test_row17_echo_rule_alone_near_matches_off():
    """Cell 10's door, closed by the echo rule alone: a result that repeats a
    call refuses even if the refusal text is crafted to hold the quote."""
    stored, quote, asc = phrase_for("plain", "exact")
    rows = BASE + [tu("c1", {"command": f"echo {stored}"}),
                   tr("c1", f"echo {stored}\nNearest matches: ...{stored}...")]
    assert check(rows, quote, asc) is not None


# -- row 18: an echo in one result and a real output in another ------------------

def test_row18_echo_first_then_real_output_verified():
    stored, quote, asc = phrase_for("plain", "exact")
    rows = BASE + [tu("A", {"command": f"echo {stored}"}), tr("A", stored),
                   tu("B", {"command": "cat notes"}), tr("B", f"from the file: {stored}")]
    assert check(rows, quote, asc) is None


def test_row18_real_output_first_then_echo_verified():
    stored, quote, asc = phrase_for("plain", "exact")
    rows = BASE + [tu("B", {"command": "cat notes"}), tr("B", f"from the file: {stored}"),
                   tu("A", {"command": f"echo {stored}"}), tr("A", stored)]
    assert check(rows, quote, asc) is None


def test_row18_echo_and_real_output_in_the_same_row_verified():
    """The first hit is the echo, the second a real output, in one record: look at
    every hit until one counts."""
    stored, quote, asc = phrase_for("plain", "exact")
    rows = BASE + [tu("A", {"command": f"echo {stored}"}), tu("B", {"command": "cat notes"}),
                   ub([{"type": "tool_result", "tool_use_id": "A", "content": stored},
                       {"type": "tool_result", "tool_use_id": "B", "content": f"file: {stored}"}])]
    assert check(rows, quote, asc) is None


# -- row 19: the end of an echoed text plus words the tool added -----------------

def test_row19_end_of_echoed_text_plus_words_added_verified():
    n = _n()
    body = f"Hello there, this is the body zephyr{n} of the message."
    added = " Witnessed by the relay at noon."
    rows = BASE + [tu("A", {"body": body}), tr("A", body + added)]
    quote = f"zephyr{n} of the message. Witnessed by the relay at noon."
    assert check(rows, quote) is None


def test_row19_the_echoed_part_alone_refused():
    n = _n()
    body = f"Hello there, this is the body zephyr{n} of the message."
    rows = BASE + [tu("A", {"body": body}), tr("A", body + " Witnessed by the relay at noon.")]
    assert check(rows, f"this is the body zephyr{n} of the message.") is not None


# -- row 20: a tool result whose call is not in the file ------------------------

def test_row20_result_whose_call_is_not_in_the_file_verified():
    stored, quote, asc = phrase_for("plain", "exact")
    rows = BASE + [tr("call-that-is-not-here", stored)]
    assert check(rows, quote, asc) is None


def test_row20_result_without_an_id_verified():
    stored, quote, asc = phrase_for("plain", "exact")
    rows = BASE + [ub([{"type": "tool_result", "content": stored}])]
    assert check(rows, quote, asc) is None


# -- row 21: hook context by event ----------------------------------------------

def test_row21_pre_tool_use_hook_context_refused():
    stored, quote, asc = phrase_for("plain", "exact")
    assert check(BASE + [hook([stored], event="PreToolUse")], quote, asc) is not None


@pytest.mark.parametrize("event", ["UserPromptSubmit", "PostToolUse", "SessionStart", "Stop"])
def test_row21_other_event_hook_context_verified(event):
    stored, quote, asc = phrase_for("plain", "exact")
    assert check(BASE + [hook([stored], event=event)], quote, asc) is None


def test_row21_hook_context_without_an_event_verified():
    stored, quote, asc = phrase_for("plain", "exact")
    row = {"type": "attachment",
           "attachment": {"type": "hook_additional_context", "content": [stored]}}
    assert check(BASE + [row], quote, asc) is None


# -- row 22: half in one block, half in the next block of one message ------------

def test_row22_half_in_a_block_half_in_the_next_user_message_refused():
    n = _n()
    rows = BASE + [ub([{"type": "text", "text": f"the marker zephyr{n}"},
                       {"type": "text", "text": "stays only here, for good"}])]
    assert check(rows, f"the marker zephyr{n} stays only here") is not None
    assert check(rows, f"the marker zephyr{n}\nstays only here") is not None


def test_row22_half_in_a_block_half_in_the_next_assistant_message_refused():
    n = _n()
    rows = BASE + [ablocks([{"type": "text", "text": f"the marker zephyr{n}"},
                            {"type": "text", "text": "stays only here, for good"}])]
    assert check(rows, f"the marker zephyr{n} stays only here") is not None


def test_row22_half_in_a_block_half_in_the_next_result_block_refused():
    n = _n()
    rows = BASE + [tu("A", {"command": "ls"}),
                   tr("A", [{"type": "text", "text": f"the marker zephyr{n}"},
                            {"type": "text", "text": "stays only here, for good"}])]
    assert check(rows, f"the marker zephyr{n} stays only here") is not None


def test_row22_each_block_alone_verifies():
    """control: green on the base."""
    n = _n()
    rows = BASE + [ub([{"type": "text", "text": f"the marker zephyr{n}"},
                       {"type": "text", "text": "stays only here, for good"}])]
    assert check(rows, f"the marker zephyr{n}") is None
    assert check(rows, "stays only here, for good") is None


# ===========================================================================
# Decisions
# ===========================================================================

def test_decision5_is_transcript_by_path_and_rows(tmp_path):
    import engram_quote_source as qs
    good = write_rows(BASE)
    assert qs.is_transcript(good) is True
    assert qs.is_transcript(iter(BASE)) is True
    other = write_rows([{"event": "x"}, {"type": "user", "message": "a string"}])
    assert qs.is_transcript(other) is False
    assert qs.is_transcript([{"type": "user"}]) is False
    md = tmp_path / "x.md"
    md.write_text(json.dumps(BASE[0]) + "\n")
    assert qs.is_transcript(str(md)) is False          # not a .jsonl
    assert qs.is_transcript(str(tmp_path / "missing.jsonl")) is False
    # the qualifying row may come late, and after rows that are not objects
    late = write_rows([])
    with open(late, "w") as fh:
        fh.write("[1]\nnull\n{\"type\": \"user\", \"message\": 5}\n")
        fh.write(json.dumps(BASE[1]) + "\n")
    assert qs.is_transcript(late) is True


def test_decision6_outside_refusal_has_its_own_words_and_not_the_quote():
    stored, quote, asc = phrase_for("plain", "exact")
    err = check(BASE + [tu("c1", {"command": stored})], quote, asc)
    assert err is not None
    assert quote not in err and stored not in err
    assert f"zephyr" not in err
    assert "Nearest matches" not in err
    assert "only in" in err and "tool call" in err
    assert "the part the tool added" in err        # the remedy for an echo


def test_decision6_not_found_keeps_todays_words_and_near_matches_from_read_texts():
    n = _n()
    read = f"the marker zephyr{n} stays only here, in a message"
    err = check(BASE + [u(read)], f"the marker zephyr{n} stays only HERE, in a message")
    assert err is not None
    assert err.startswith("Quoted text not found in 'session.jsonl'. "
                          "The quoted_text must be a verbatim substring of the evidence source. "
                          "Do not paraphrase, summarize, or fabricate quotes.\n\n"
                          "BEFORE RETRYING: check the engram-observe skill (Step A.4) for the "
                          "pre-verification script.")
    assert "Nearest matches in the source:" in err
    assert read[:40] in err


def test_decision6_not_found_near_matches_never_show_the_agents_own_call():
    n = _n()
    typed = f"the marker zephyr{n} stays only here, in my own call"
    err = check(BASE + [tu("c1", {"command": typed})],
                f"the marker zephyr{n} stays only HERE, in my own call")
    assert typed not in (err or "")
    assert "own call" not in (err or "").split("Nearest matches")[-1]


def test_decision6_near_matches_never_show_a_compaction_summary():
    n = _n()
    secret = f"summary text zephyr{n} stays only here, in the summary"
    err = check(BASE + [u(secret, isCompactSummary=True)],
                f"summary text zephyr{n} stays only HERE, in the summary")
    assert err is not None
    assert secret not in err and "in the summary" not in err


def test_decision7_short_quote_rule_unchanged_for_a_whole_message():
    """control: green on the base."""
    path = write_rows(BASE + [u("Go.")])
    assert eo._short_quote_error("file://" + path, "Go.") is None
    assert eo._short_quote_error("file://" + path, "Go") is not None   # only part of it


def test_decision7_short_quote_rule_still_shows_the_containing_real_message():
    """control: green on the base."""
    path = write_rows(BASE + [u("Please go on with the plan now")])
    err = eo._short_quote_error("file://" + path, "go on")
    assert err is not None and "Please go on with the plan now" in err


# ===========================================================================
# verify_quote.py (decision 3)
# ===========================================================================

def test_decision3_verify_quote_exit_codes_on_a_transcript():
    stored, quote, _ = phrase_for("plain", "exact")
    path = write_rows(BASE + [u(stored), tu("c1", {"command": "echo hi"})])
    hit = _run_vq(path, quote)
    assert hit.returncode == 0 and "FOUND" in hit.stdout
    miss = _run_vq(path, f"nothing like this zephyr{_n()} anywhere")
    assert miss.returncode == 1 and "NOT FOUND" in miss.stdout
    assert _run_vq(os.path.join(TEST_DIR, "no-such.jsonl"), "x").returncode == 2


def test_decision3_verify_quote_prints_text_only_from_what_is_read():
    """The quote stands in a tool input and, apart, a note stands in the raw row
    next to it. A miss must not print the surroundings or the file tail."""
    secret = f"typed secret zephyr{_n()}"
    rows = BASE + [tu("c1", {"command": f"{secret} and the rest of the call"})]
    path = write_rows(rows)
    res = _run_vq(path, secret)
    assert res.returncode == 1
    assert "zephyr" not in res.stdout and "typed secret" not in res.stdout
    assert "tool_use" not in res.stdout


def test_decision3_verify_quote_miss_prints_no_file_tail_either():
    rows = BASE + [tu("c1", {"command": f"tail marker zephyr{_n()}"})]
    path = write_rows(rows)
    res = _run_vq(path, "this phrase is not in the file")
    assert res.returncode == 1
    assert "tail marker" not in res.stdout and "Last 200" not in res.stdout


def test_decision3_verify_quote_an_echo_is_refused_with_exit_1():
    stored, quote, _ = phrase_for("plain", "exact")
    path = write_rows(BASE + [tu("c1", {"command": stored}), tr("c1", stored)])
    assert _run_vq(path, quote).returncode == 1


def test_decision3_verify_quote_other_file_keeps_today_output(tmp_path):
    """control: green on the base: a non-transcript file prints context as today."""
    p = tmp_path / "plain.md"
    p.write_text("first line\nthe quick brown fox jumps\nlast line\n")
    res = _run_vq(str(p), "quick brown fox")
    assert res.returncode == 0 and "FOUND at position" in res.stdout and "first line" in res.stdout


def test_decision3_verify_quote_runs_from_a_plugin_tree_layout(tmp_path):
    """The installed layout: <root>/tools/verify_quote.py and the module at <root>.
    Plain python3, nothing on PYTHONPATH."""
    root = tmp_path / "plugin"
    (root / "tools").mkdir(parents=True)
    shutil.copy2(VERIFY_QUOTE, root / "tools" / "verify_quote.py")
    shutil.copy2(QUOTE_SOURCE_PY, root / "engram_quote_source.py")
    stored, quote, _ = phrase_for("plain", "exact")
    path = write_rows(BASE + [u(stored)])
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "CLAUDE_PLUGIN_ROOT")}
    res = subprocess.run([sys.executable, "-I", str(root / "tools" / "verify_quote.py"), path, quote],
                         capture_output=True, text=True, env=env, cwd=str(tmp_path))
    assert res.returncode == 0, res.stdout + res.stderr
    miss = subprocess.run([sys.executable, "-I", str(root / "tools" / "verify_quote.py"), path,
                           f"absent zephyr{_n()} phrase"],
                          capture_output=True, text=True, env=env, cwd=str(tmp_path))
    assert miss.returncode == 1


def test_decision3_verify_quote_without_the_module_fails_closed(tmp_path):
    """No module, no reader: exit 2, never a search of the raw file."""
    root = tmp_path / "bare"
    (root / "tools").mkdir(parents=True)
    shutil.copy2(VERIFY_QUOTE, root / "tools" / "verify_quote.py")
    stored, quote, _ = phrase_for("plain", "exact")
    path = write_rows(BASE + [tu("c1", {"command": stored})])
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONPATH", "CLAUDE_PLUGIN_ROOT", "ENGRAM_HOME")}
    env["HOME"] = str(tmp_path)
    res = subprocess.run([sys.executable, "-I", str(root / "tools" / "verify_quote.py"), path, quote],
                         capture_output=True, text=True, env=env, cwd=str(tmp_path))
    assert res.returncode == 2, (res.returncode, res.stdout)
    assert "FOUND at position" not in res.stdout


# ===========================================================================
# engram_requote: the row search (decision 4)
# ===========================================================================

def test_decision4_requote_row_bound_uses_the_reader_not_the_raw_row(srv, monkeypatch):
    """The observation's old quote stands in a tool input at row 1 and in a user
    text at row 3. The bound is the first row where it COUNTS (row 3), so a new
    quote that stands in row 2..3 is found. By the raw row search the bound would
    be row 1 and the new quote (in row 3) would be cut off."""
    monkeypatch.setattr(srv._observation_mod, "_quote_claim_similarity", lambda q, c: (0.5, None))
    n = _n()
    old = f"the old marker zephyr{n} stays only here"
    new = f"the new marker zephyr{n} lives in the third row"
    rows = list(BASE) + [tu("c1", {"command": old}), u(f"{old} and {new}"), a("later row")]
    path = write_rows(rows)
    first = json.loads(srv.engram_add_observation(payload_json=json.dumps(
        _obs_payload(old, n, url="file://" + path, title=f"t d4 {n}"))))
    assert _created(first), first
    r = json.loads(srv.engram_requote(payload_json=json.dumps(
        {"node_id": first["observation_id"], "new_quoted_text": new, "reason": "wider quote"})))
    assert "error" not in r, r


def test_decision4_requote_echo_rule_needs_the_call_from_an_earlier_row():
    """QuoteScan carries the echo rule across rows."""
    import engram_quote_source as qs
    stored, quote, _ = phrase_for("plain", "exact")
    scan = qs.QuoteScan(quote)
    assert scan.feed(tu("c1", {"command": stored})) is None
    assert scan.feed(tr("c1", stored)) is None                     # an echo
    assert scan.feed(tr("elsewhere", stored)) is not None          # a result of another call
    fresh = qs.QuoteScan(quote)
    assert fresh.feed(tr("c1", stored)) is not None                # its call was not fed


def test_decision4_requote_does_not_take_an_echo_for_the_row_of_the_old_quote(srv, monkeypatch):
    """The call holds the old quote, its result repeats it, and a user text holds it two rows later. The bound is the
    user text's row, so a new quote in that row is found. Green because ONE scan walks all rows: a scan per row forgets
    the call and stops at the echo."""
    monkeypatch.setattr(srv._observation_mod, "_quote_claim_similarity", lambda q, c: (0.5, None))
    n = _n()
    old, new = f"the old marker zephyr{n} stays only here", f"the new marker zephyr{n} lives in a later row"
    path = write_rows(BASE + [tu("c1", {"command": old}), tr("c1", old), u(f"{old} and {new}"), a("last row")])
    first = json.loads(srv.engram_add_observation(payload_json=json.dumps(
        _obs_payload(old, n, url="file://" + path, title=f"t d4 echo {n}"))))
    assert _created(first), first
    r = json.loads(srv.engram_requote(payload_json=json.dumps(
        {"node_id": first["observation_id"], "new_quoted_text": new, "reason": "wider quote"})))
    assert "error" not in r, r


@pytest.mark.parametrize("read_row", [False, True], ids=["row_not_read", "row_read"])
def test_decision4_requote_the_cited_file_decides_that_it_is_a_transcript(srv, monkeypatch, read_row):
    """The time cut falls before the first message row, so the cut copy alone no longer looks like a transcript.
    The new quote is still judged by the transcript rule: refused in a row that is not read, taken in one that is."""
    monkeypatch.setattr(srv._observation_mod, "_quote_claim_similarity", lambda q, c: (0.5, None))
    n = _n()
    old, new = f"the old marker heron{n} was queued", f"the new marker heron{n} stands in an early row"
    early = queued(new) if read_row else {"type": "some-record", "text": new}
    early["timestamp"] = "2020-01-01T00:00:00Z"
    path = write_rows([queued(old), early, u("a message written much later", timestamp="2099-01-01T00:00:00Z")])
    first = json.loads(srv.engram_add_observation(payload_json=json.dumps(
        _obs_payload(old, n, url="file://" + path, title=f"t d4 cut {n}"))))
    assert _created(first), first
    r = json.loads(srv.engram_requote(payload_json=json.dumps(
        {"node_id": first["observation_id"], "new_quoted_text": new, "reason": "wider quote"})))
    assert ("error" not in r) is read_row, r


# ===========================================================================
# Own cells: things the table does not name
# ===========================================================================

def test_own_a_transcript_that_cannot_be_read_is_refused(monkeypatch):
    """The read fails after the file was recognised: refused with the reason, never taken as verified."""
    path = write_rows(BASE)
    def broken(*args):
        raise OSError("read failed")
    monkeypatch.setattr(eo._quote_source, "find_quote", broken)
    err = eo._verify_quote_in_source("file://" + path, SEED_QUOTE)
    assert err is not None and "Could not read evidence file" in err


@pytest.mark.parametrize("flag", ["isSidechain", "isMeta"])
def test_own_a_flagged_message_row_is_read_like_any_other(flag):
    """Only isCompactSummary takes a message row out."""
    stored, quote, _ = phrase_for("plain", "exact")
    assert check(BASE + [u(stored, **{flag: True})], quote) is None


def test_own_the_text_of_a_failed_tool_call_is_read():
    stored, quote, _ = phrase_for("plain", "exact")
    row = ub([{"type": "tool_result", "tool_use_id": "c1", "is_error": True, "content": stored}])
    assert check(BASE + [tu("c1", {"command": "false"}), row], quote) is None


@pytest.mark.parametrize("holds_first", [True, False])
def test_own_a_call_written_twice_counts_as_holding_the_quote_when_either_copy_does(holds_first):
    """A streamed message can stand in the file more than once under one id, the first copy cut short. The
    cut copy holds the longest word of the quote, so its row is parsed and not skipped by the quick no."""
    stored, quote, _ = phrase_for("plain", "exact")
    inputs = [{"command": stored}, {"command": stored[:-5]}]
    if not holds_first:
        inputs.reverse()
    assert check(BASE + [tu("c1", i) for i in inputs] + [tr("c1", stored)], quote) is not None


def test_own_bytes_that_are_not_utf8_do_not_end_the_read():
    """A row with a broken byte and the quote is read, and so is a row after it."""
    n = _n()
    path = write_rows(BASE + [u(f"BROKEN and the marker zephyr{n} here"), u(f"a later marker zephyr{n} there")])
    with open(path, "rb") as fh:
        raw = fh.read()
    with open(path, "wb") as fh:
        fh.write(raw.replace(b"BROKEN", b"\xff\xfe"))
    for quote in (f"the marker zephyr{n} here", f"a later marker zephyr{n} there"):
        assert eo._verify_quote_in_source("file://" + path, quote) is None


def test_own_a_complete_last_row_without_a_newline_is_read():
    stored, quote, _ = phrase_for("plain", "exact")
    assert check(BASE, quote, tail=json.dumps(u(stored))) is None


def test_own_verify_quote_names_the_row_of_the_match():
    stored, quote, _ = phrase_for("plain", "exact")
    path = write_rows(BASE + [u(stored)])
    assert f"(row {len(BASE) + 1})" in _run_vq(path, quote).stdout


def test_own_verify_quote_shows_no_window_when_it_knows_no_position():
    """A match by normalization only: accepted, and the start of a long text is not printed as its place."""
    stored, quote, _ = phrase_for("em_dash", "normalized")
    path = write_rows(BASE + [u("opening words " + "filler " * 200 + stored)])
    res = _run_vq(path, quote)
    assert res.returncode == 0 and "accepted as you typed it" in res.stdout
    assert "opening words" not in res.stdout


def test_own_compaction_summary_is_skipped_by_message_texts():
    stored = f"zephyr{_n()} summary text here for the units"
    assert eo._message_texts(u(stored, isCompactSummary=True)) == []
    assert eo._message_texts(u(stored)) == [stored]            # control: green on the base
    assert eo._message_texts(u(stored, isCompactSummary=False)) == [stored]


def test_own_blank_quote_is_never_found_in_a_transcript():
    assert check(BASE, "   ") is not None


def test_own_prefilter_never_says_no_where_a_step_says_yes():
    """cannot_hold_raw is a quick NO that must never be wrong for any step: each
    row below holds the quote by one step, in a form where the raw bytes do not
    show the quote as it is written."""
    import engram_quote_source as qs
    cases = [
        # (stored text, quote)
        ("ab\u200bcdefgh stays", "abcdefgh stays"),                  # zero-width space in the text
        ("abcdefgh stays", "ab\u200bcdefgh stays"),                  # ... in the quote
        ("kelvinK\u212a stays here", "kelvinKK stays here"),         # KELVIN SIGN folds to K under NFC
        ("caf\u0065\u0301 stays zephyrab", "caf\u00e9 stays zephyrab"),   # decomposed vs composed
        ("one\u2014two zephyrxy", "one-two zephyrxy"),
        ("a  lot   of\n\nspace zephyrxy", "a lot of space zephyrxy"),
        ("it\u2019s zephyrxy here", "it's zephyrxy here"),
    ]
    for stored, quote in cases:
        for ascii_ in (False, True):
            row = json.dumps(u(stored), ensure_ascii=ascii_).encode("utf-8")
            q = qs._Quote(quote)
            if q.holds(stored) is not None:
                assert q.cannot_hold_raw(row) is False, (stored, quote, ascii_)
    # and it does refuse rows that cannot hold the quote (the quick no is a real filter)
    q = qs._Quote("the marker zephyr4242 stays")
    assert q.cannot_hold_raw(json.dumps(u("something else entirely")).encode()) is True


def test_own_extra_unescape_level_does_not_apply_to_a_hook_note():
    stored = base_phrase(_n(), "plain", with_quotes=True)
    assert check(BASE + [hook([printed(stored, False)])], stored) is not None


def test_own_large_file_is_read_row_by_row_and_memory_stays_small():
    """A 25 MB transcript, a quote that stands nowhere: the peak of memory the
    Python allocator holds stays far below the file size (the file is never read
    whole, never two copies)."""
    import engram_quote_source as qs
    d = tempfile.mkdtemp(prefix="t5171_big_", dir=TEST_DIR)
    path = os.path.join(d, "big.jsonl")
    filler = "word " * 400
    with open(path, "w", encoding="utf-8") as fh:
        for i in range(0, 5000):
            fh.write(json.dumps(u(f"row {i} {filler}")) + "\n")
            fh.write(json.dumps(a(f"reply {i} {filler}")) + "\n")
    assert os.path.getsize(path) > 15_000_000
    tracemalloc.start()
    try:
        verdict = qs.find_quote(path, "this quote stands nowhere in the file at all, really")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert verdict.status == qs.NOT_FOUND
    assert peak < 4_000_000, peak


def test_own_find_quote_statuses():
    import engram_quote_source as qs
    stored, quote, _ = phrase_for("plain", "exact")
    p_found = write_rows(BASE + [u(stored)])
    p_outside = write_rows(BASE + [tu("c1", {"command": stored})])
    p_none = write_rows(BASE)
    v = qs.find_quote(p_found, quote)
    assert v.status == qs.FOUND and v.hit.kind == "user" and v.hit.text == stored
    assert qs.find_quote(p_outside, quote).status == qs.OUTSIDE
    assert qs.find_quote(p_none, quote).status == qs.NOT_FOUND


def test_own_echo_result_counts_as_outside_not_as_missing():
    import engram_quote_source as qs
    stored, quote, _ = phrase_for("plain", "exact")
    path = write_rows(BASE + [tu("c1", {"command": stored}), tr("c1", stored)])
    assert qs.find_quote(path, quote).status == qs.OUTSIDE


def test_own_rows_are_split_on_newline_only():
    """A U+2028 inside a JSON string must not split the row (str.splitlines would)."""
    stored = f"before\u2028after zephyr{_n()} stays only here"
    path = write_rows(BASE + [u(stored)])
    assert eo._verify_quote_in_source("file://" + path, stored) is None


def test_own_invalid_utf8_in_a_row_does_not_stop_the_read():
    stored, quote, _ = phrase_for("plain", "exact")
    path = write_rows(BASE)
    with open(path, "ab") as fh:
        fh.write(b'{"type": "user", "message": {"content": "bad \xff\xfe bytes"}}\n')
        fh.write((json.dumps(u(stored)) + "\n").encode("utf-8"))
    assert eo._verify_quote_in_source("file://" + path, quote) is None


def test_own_tool_result_content_that_is_neither_string_nor_list_is_skipped():
    stored, quote, _ = phrase_for("plain", "exact")
    rows = BASE + [tu("c1", {"command": "ls"}),
                   ub([{"type": "tool_result", "tool_use_id": "c1", "content": {"x": stored}}])]
    assert check(rows, quote) is not None


def test_own_tool_result_image_block_is_skipped_and_text_block_read():
    stored, quote, _ = phrase_for("plain", "exact")
    rows = BASE + [tu("c1", {"command": "shot"}),
                   tr("c1", [{"type": "image", "source": {"data": "AAAA"}},
                             {"type": "text", "text": stored}])]
    assert check(rows, quote) is None
