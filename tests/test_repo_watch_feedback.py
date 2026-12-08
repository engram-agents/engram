"""Tests for tools/_repo_watch_feedback.py -- ``repo_watch.py feedback-draft`` and ``feedback-seen``.

Contract (each cell written before the implementation and red against the absent module):

INPUT
  IN1 --mail is {"subject": str, "message_id": str, "text_plain": str or null} and --redact is
      {"from_name": str, "from_address": str}: a missing key, an extra key, a wrong type, an
      unreadable file or invalid JSON is exit 3 with ERROR: on stderr. A missing flag is exit 2.
FEEDBACK-DRAFT
  D1  Subject, closed set: the 9 exact strings map to kind, component, repo and template; anything
      else (Re:/Fwd: prefix, trailing or extra space, other case, unknown component) is
      "unrecognised" with repo and template null, exit 0, draft still built.
  D2  Title from the parsed strings only; never reader text.
  D3  Body line 1 the marker (feedback-mail: + 16 hex of sha256(message_id)), line 2 the fixed
      sentence, line 3 blank, line 4 the fence. The raw Message-ID appears nowhere in the output.
      Empty or missing message_id is exit 3.
  D4  Strip, asserted by ABSENCE: structural lines (quoted reply, "On ... wrote:", header-like)
      are dropped; every other occurrence of the address, its local part, the full name and
      each 3+-letter name token is replaced in place by [removed]. dropped_lines and redactions
      ({line, count}) are reported, never the removed text.
      Cells 1-5 below; cell 6 is the harm direction: with the strip patched to return its input
      unchanged, cells 1-4 fail.
  D5  Remaining email-shaped and phone-shaped strings are flagged with their line, not removed;
      a 4-digit year is not flagged.
  D6  Every Cc/Cf character other than \\n and \\t is escaped as \\u{XXXX} and flagged; NUL is
      exit 3.
  D7  text_plain null, empty, or whitespace-only after stripping is exit 3.
  D8  The fence is backticks, longer than any backtick run in the text (at least 3); the reader
      text can never close it (``` and ````, trailing backticks, ~~~, CRLF and CR input).
  D9  A body over 60000 characters is exit 3. The --out file is written atomically, mode 0600,
      only after the whole draft is built; on every refusal it is not created or changed.
  D10 Offline: no subprocess, no socket (autouse fixture); a real run with a gh stub first on
      PATH never runs the stub.
  OUT --out holds exactly the ten keys; stdout is a short summary without the reader's text.
FEEDBACK-SEEN
  S1  A marker on the body's first line is "seen #N".
  S2  A marker only inside the fence (not line 1) is "not seen".
  S3  A failed or malformed read is exit 3 and never prints "not seen".
  S4  A --marker not matching ^feedback-mail: [0-9a-f]{16}$ is exit 2.
  S5  Every page is read, following the Link header's next URL.
  S6  Read-only: every gh call is ``gh api -X GET``.
DISPATCH
  R1  --help and the unknown-subcommand message name both new subcommands; the module is a
      private sibling loaded like the triage module.
REVIEW ROUND 1 FOLD (F1-F6; written before the code, red against 5d14b0b8 except F5)
  F1  The full from_name is matched as a plain substring, case-insensitive, with no word boundary.
      A 2+-character name token holding Han, Hiragana, Katakana or Hangul is also matched with no
      boundary. Harm direction: with the full name given back its boundary, the cells fail.
  F2  The reader text (after CRLF -> LF) and every redaction term are normalised to NFC.
  F3  Hidden also covers Cs, Zl, Zp, the variation selectors U+FE00-FE0F and U+E0100-E01EF, and
      the Hangul fillers U+115F, U+1160, U+3164, U+FFA0; category Mn as a whole stays readable.
  F4  The 3+-letter name tokens joined with nothing, _, . or - are removed, and so is each 3+-char
      part of the address's local part split on ._-+, even with an empty from_name.
  F5  feedback-seen refusals: an unreadable Link header, a next link off the GitHub API, and the
      second read pass each have a cell (green before the fold: they pin existing behaviour).
  F6  ERROR: messages are one cleaned line (a local copy of repo_watch.clean); JSON nested deeply
      enough to raise RecursionError is exit 3 with --out unchanged.
REVIEW ROUND 3 FOLD (K1-K7; written before the code, red against 490a640b except the limits)
  K1  Each whitespace-separated run of from_name holding an unspaced-script character, 3 to 12
      characters long, gives every contiguous part of 2+ characters as a term, with no boundary.
  K2  A Latin term (token, joined handle, local-part piece) also matches with digits directly
      before or after it, and the digits are removed with it.
  K3  Joined handles are built from every letter run of 2+ letters (Li Wei gives liwei).
  K4  The local part also splits at every letter/digit change; each letter piece of 3+ is a term.
  K5  A from_name of a single letter or digit (after NFC and trimming) is not a term.
  K6  Stated limits, each pinned by a test_known_limit_ cell asserting today's behaviour.
  K7  The sweep: joins of consecutive runs in either order are removed; the other forms found are
      limits with cells.
REVIEW ROUND 4 FOLD (B1-B5; written before the code, red against 1c86f121)
  B1  One boundary for every bounded term (tokens, joins, local-part pieces, the address, and the
      full name when it holds no unspaced-script character): the character on each side is not a
      word continuation. Continuation = letters and digits, combining marks (Mn, Mc, Me) and _;
      for a term holding no unspaced-script character, an unspaced-script character is not one.
      Letter runs of the name include combining marks, so Indic names give tokens.
  B2  Cells: a Latin name, handle or address directly next to Han or kana is removed; a
      Devanagari or Tamil name word is removed; a short Latin full name (Li, Eve) does not match
      inside other words.
  B3  The local part's letter runs are joined as K3 joins the name's (ana_lima from ana.lima@).
  B4  A [removed] directly followed by @ and a domain, or directly preceded by a local part and @,
      is flagged as an email.
FOLD 4b (U1-U5; written before the code, red against eaf5c6c5)
  U1  A term holding a letter and no cased letter (Thai, Arabic, Hebrew, Devanagari ...), and no
      unspaced-script character, has no word boundary and no digits: it matches anywhere. This
      holds for every term (full name, tokens, joins, local-part pieces). A term with a cased
      letter keeps B1's boundary; a term with no letter keeps its pattern.
  U2  Cells: a Thai, Arabic, Hebrew or attached Devanagari name is removed inside a longer word;
      in a mixed name the rule is per term (محمد anywhere, Ana still a whole word).
  U3  The Li / Eve / Kevin cells stay unchanged and green; an all-lowercase Latin term (eve)
      is cased too, and stays a whole word.
  U4  Known limit: a Latin term followed by a visible combining mark (Lima + U+0331) is kept.
FOLD 5 (C1-C8; written before the code, red against 03c9933c except the accepted boundary
cases, the correctness pair and the two limits): the cost a sender controls is bounded.
  C1  A from_name of more than 10 join runs (letter runs of 2+ letters) is exit 3 within 5 s,
      naming the field, never echoing it; --out is not created or changed.
  C2  The same for the address's local part.
  C3  Exactly 10 join runs is drafted (the tokens removed); 11 is refused. Both fields.
  C4  A from_name over 200 characters or a from_address over 254 is refused; 200 and 254 are not.
  C5  A mail text over BODY_LIMIT characters is refused before stripping, fast; at BODY_LIMIT it
      passes that check and meets the existing check on the built body.
  C6  _EMAIL and _REMOVED_EMAIL scan a long run with no @ in linear time, and still find an
      address after such a run and a space.
  C7  Known limit: a name with its letters spaced out (L I S A) is kept.
  C8  Known limit: a name with its letters separated by dots (L.i.s.a) is kept.
FOLD 7 (L1-L3; written before the text change, red against cdb66689): the label says what the
draft removes, within its bound, and never that it is safe to post.
  L1  No shipped file of this tool says "safe to post" (any case): _repo_watch_feedback.py,
      repo_watch.py, and the tiers.json note of the _repo_watch_feedback.py entry.
  L2  feedback-draft --help says "for a hand read before posting", "within its documented
      limits" and "removes nothing else personal", and its --redact help says "removed from the
      text within the documented limits".
  L3  Body line 2 is the bounded SENTENCE (D3's cell asserts it).

No test touches the network: feedback-seen tests patch the module's ``_gh`` seam, and an autouse
fixture makes subprocess.run, subprocess.Popen and socket.socket raise unless a test restores them.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

import pytest

_TOOL = Path(__file__).resolve().parent.parent / "src" / "engram" / "tools" / "repo_watch.py"
_FEEDBACK = _TOOL.with_name("_repo_watch_feedback.py")
_MODNAME = "_repo_watch_feedback_under_test"
_REAL_RUN = subprocess.run
_REAL_POPEN = subprocess.Popen
_REAL_SOCKET = socket.socket


def _load():
    """Load repo_watch by file path: a rank-0 sys.path insert would outrank src/ packages."""
    spec = importlib.util.spec_from_file_location(_MODNAME, _TOOL)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_MODNAME] = mod  # before exec_module: dataclasses resolve their module here
    spec.loader.exec_module(mod)
    return mod


repo_watch = _load()

SENTENCE = ("Sent by email to the site's feedback address and filed by hand. The reader's words "
            "follow; parts of the sender's name and address are removed.")
KINDS = {
    "problem": ("engram-agents/riemann-explained", "1-broken.yml"),
    "wish": ("engram-agents/riemann-explained", "4-wish.yml"),
    "reading": ("engram-agents/riemann-readings", "2-reading.yml"),
}
COMPONENTS = ("Home", "A reading", "The sky (the map of stars)")
SUBJECT = "engram-agents.org feedback: problem (Home)"
MID = "<CAB123.xyz@mail.example>"
OUT_KEYS = {"kind", "component", "repo", "template", "title", "body", "marker",
            "dropped_lines", "redactions", "flags"}


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError(f"network/subprocess touched: {a}")
    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(socket, "socket", boom)


@pytest.fixture
def fb():
    loader = getattr(repo_watch, "load_feedback", None)
    if loader is None:
        pytest.fail("repo_watch.load_feedback is absent")
    return loader()


class Draft:
    """One feedback-draft run: writes the two input files and calls repo_watch.main."""

    def __init__(self, tmp_path, capsys):
        self.tmp = tmp_path
        self.capsys = capsys
        self.mail = tmp_path / "mail.json"
        self.redact = tmp_path / "redact.json"
        self.out = tmp_path / "draft.json"

    def run(self, text="The button is broken.", subject=SUBJECT, message_id=MID,
            from_name="Ana Lima", from_address="ana.lima@mail.example", mail=None, redact=None):
        if mail is None:
            mail = {"subject": subject, "message_id": message_id, "text_plain": text}
        if redact is None:
            redact = {"from_name": from_name, "from_address": from_address}
        for path, value in ((self.mail, mail), (self.redact, redact)):
            path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
        self.rc = repo_watch.main(["feedback-draft", "--mail", str(self.mail), "--redact",
                                   str(self.redact), "--out", str(self.out)])
        captured = self.capsys.readouterr()
        self.stdout, self.stderr = captured.out, captured.err
        self.raw = self.out.read_text(encoding="utf-8") if self.out.exists() else None
        self.data = json.loads(self.raw) if self.rc == 0 and self.raw is not None else None
        return self

    @property
    def body(self):
        assert self.rc == 0, self.stderr
        return self.data["body"]

    def fenced(self):
        """The lines between the opening and closing fence."""
        lines = self.body.split("\n")
        fence = lines[3]
        assert re.fullmatch(r"`{3,}", fence), fence
        assert lines[-1] == fence
        return fence, lines[4:-1]


@pytest.fixture
def draft(tmp_path, capsys):
    return Draft(tmp_path, capsys)


def refused(d):
    assert d.rc == 3, (d.rc, d.stderr)
    assert d.stderr.startswith("ERROR:"), d.stderr
    return d


# ───────────────────────────── IN1 input files ─────────────────────────────

GOOD_MAIL = {"subject": SUBJECT, "message_id": MID, "text_plain": "hello"}
GOOD_REDACT = {"from_name": "Ana Lima", "from_address": "ana.lima@mail.example"}


@pytest.mark.parametrize("mail", [
    {k: v for k, v in GOOD_MAIL.items() if k != "subject"},
    {k: v for k, v in GOOD_MAIL.items() if k != "text_plain"},
    {**GOOD_MAIL, "extra": "x"},
    {**GOOD_MAIL, "subject": 7},
    {**GOOD_MAIL, "message_id": None},
    {**GOOD_MAIL, "text_plain": 12},
    ["not", "an", "object"],
    "{not json",
], ids=["no-subject", "no-text", "extra-key", "subject-int", "mid-null", "text-int", "array",
        "invalid-json"])
def test_in1_bad_mail_file_is_exit_3(draft, mail):
    refused(draft.run(mail=mail))
    assert not draft.out.exists()


@pytest.mark.parametrize("redact", [
    {"from_name": "Ana"},
    {"from_address": "a@b.example"},
    {**GOOD_REDACT, "extra": 1},
    {**GOOD_REDACT, "from_name": None},
    {**GOOD_REDACT, "from_address": 3},
    "[]",
    "{",
], ids=["no-address", "no-name", "extra-key", "name-null", "address-int", "array", "invalid-json"])
def test_in1_bad_redact_file_is_exit_3(draft, redact):
    refused(draft.run(redact=redact))
    assert not draft.out.exists()


def test_in1_unreadable_mail_file_is_exit_3(tmp_path, capsys):
    redact = tmp_path / "r.json"
    redact.write_text(json.dumps(GOOD_REDACT), encoding="utf-8")
    rc = repo_watch.main(["feedback-draft", "--mail", str(tmp_path / "absent.json"), "--redact",
                          str(redact), "--out", str(tmp_path / "o.json")])
    assert rc == 3
    assert capsys.readouterr().err.startswith("ERROR:")


@pytest.mark.parametrize("drop", ["--mail", "--redact", "--out"])
def test_in1_missing_flag_is_exit_2(tmp_path, drop):
    argv = []
    for flag in ("--mail", "--redact", "--out"):
        if flag != drop:
            argv += [flag, str(tmp_path / f"{flag[2:]}.json")]
    with pytest.raises(SystemExit) as exc:
        repo_watch.main(["feedback-draft", *argv])
    assert exc.value.code == 2


# ───────────────────────────── D1 subject ─────────────────────────────

@pytest.mark.parametrize("kind", sorted(KINDS))
@pytest.mark.parametrize("component", COMPONENTS)
def test_d1_all_nine_subjects_are_accepted(draft, kind, component):
    d = draft.run(subject=f"engram-agents.org feedback: {kind} ({component})")
    assert d.rc == 0, d.stderr
    assert (d.data["kind"], d.data["component"]) == (kind, component)
    assert (d.data["repo"], d.data["template"]) == KINDS[kind]


@pytest.mark.parametrize("subject", [
    "Re: engram-agents.org feedback: problem (Home)",
    "Fwd: engram-agents.org feedback: problem (Home)",
    "engram-agents.org feedback: problem (Home) ",
    "engram-agents.org feedback:  problem (Home)",
    "engram-agents.org feedback: Problem (Home)",
    "engram-agents.org feedback: problem (home)",
    "engram-agents.org feedback: problem (The forum)",
], ids=["re-prefix", "fwd-prefix", "trailing-space", "extra-space", "Problem-capitalised",
        "home-lowercase", "unknown-component"])
def test_d1_anything_else_is_unrecognised_and_still_drafted(draft, subject):
    d = draft.run(subject=subject)
    assert d.rc == 0, d.stderr
    assert d.data["kind"] == "unrecognised"
    assert d.data["component"] is None
    assert d.data["repo"] is None and d.data["template"] is None
    assert "The button is broken." in d.body


# ───────────────────────────── D2 title ─────────────────────────────

def test_d2_title_of_a_recognised_subject(draft):
    d = draft.run(subject="engram-agents.org feedback: wish (The sky (the map of stars))")
    assert d.data["title"] == "Feedback by email: wish (The sky (the map of stars))"


def test_d2_a_subject_carrying_an_address_or_url_never_reaches_the_title(draft):
    d = draft.run(subject="engram-agents.org feedback: problem (x@evil.example https://evil.example/p)")
    assert d.data["title"] == "Feedback by email: unrecognised subject"
    for needle in ("@", "evil", "https"):
        assert needle not in d.data["title"]


# ───────────────────────────── D3 marker ─────────────────────────────

def test_d3_marker_and_the_three_lines_before_the_fence(draft):
    d = draft.run()
    marker = "feedback-mail: " + hashlib.sha256(MID.encode("utf-8")).hexdigest()[:16]
    assert d.data["marker"] == marker
    lines = d.body.split("\n")
    assert lines[0] == marker
    assert lines[1] == SENTENCE
    assert lines[2] == ""
    assert re.fullmatch(r"`{3,}", lines[3])


def test_d3_the_raw_message_id_and_the_address_in_it_appear_nowhere(draft):
    mid = "<20261207.1234.ana.lima@mail.example>"
    d = draft.run(message_id=mid)
    assert d.rc == 0, d.stderr
    for text in (d.raw, d.stdout, d.stderr):
        assert mid not in text
        assert mid.strip("<>") not in text
        assert "ana.lima@mail.example" not in text


@pytest.mark.parametrize("mail", [{**GOOD_MAIL, "message_id": ""},
                                  {k: v for k, v in GOOD_MAIL.items() if k != "message_id"}],
                         ids=["empty", "missing"])
def test_d3_empty_or_missing_message_id_is_exit_3(draft, mail):
    refused(draft.run(mail=mail))


# ───────────────────────────── D4 strip ─────────────────────────────

def cell_1(d):
    d.run(text="My name is Ana and the button is broken", from_name="Ana Lima")
    assert "the button is broken" in d.body
    assert "Ana" not in d.body


def cell_2(d):
    d.run(text="The page is blank.\n-- \nAna Lima", from_name="Ana Lima")
    assert "Ana" not in d.body and "Lima" not in d.body
    assert "[removed]" in d.body
    assert "The page is blank." in d.body


def cell_3(d):
    d.run(text="please write to ana.lima@mail.example about it\nsigned ana.lima today",
          from_name="", from_address="ana.lima@mail.example")
    assert "ana.lima" not in d.body
    assert "mail.example" not in d.body
    for word in ("please write to", "about it", "signed", "today"):
        assert word in d.body


def cell_4(d):
    d.run(text=("Thanks for the site.\n"
                "On Mon, 1 Dec 2026 at 10:00, Sol <feedback@engram-agents.org> wrote:\n"
                "> QUOTEDWORD from the earlier mail\n"
                "From: Somebody Else <someone@else.example>\n"
                "The end."))
    assert "QUOTEDWORD" not in d.body
    assert "wrote:" not in d.body
    assert "From:" not in d.body and "someone@else.example" not in d.body
    assert "Thanks for the site." in d.body and "The end." in d.body


@pytest.mark.parametrize("cell", [cell_1, cell_2, cell_3, cell_4],
                         ids=["1-name-in-prose", "2-signature", "3-address", "4-quoted-reply"])
def test_d4_cells_1_to_4(draft, cell):
    cell(draft)


def test_d4_1_reports_line_and_count_never_the_text(draft):
    d = draft.run(text="first line\nMy name is Ana and the button is broken", from_name="Ana Lima")
    assert d.data["redactions"] == [{"line": 2, "count": 1}]
    assert d.data["dropped_lines"] == []
    assert "Ana" not in d.raw and "Lima" not in d.raw


def test_d4_4_dropped_lines_are_reported_by_number(draft):
    cell_4(draft)
    assert draft.data["dropped_lines"] == [2, 3, 4]
    assert "Somebody" not in draft.raw


@pytest.mark.parametrize("line", ["  > indented quote", "on Tuesday Bob wrote:  ",
                                  "to: x", "Reply-To : y", "BCC: z", "Sent: now", "Date: today",
                                  "Subject: s", "Cc: c"])
def test_d4_each_structural_shape_is_dropped(draft, line):
    d = draft.run(text=f"keep me\n{line}")
    assert d.data["dropped_lines"] == [2]
    assert line.strip() not in d.body


def test_d4_5_lowercase_name_token_in_prose_is_replaced_over_removal_accepted(draft):
    d = draft.run(text="the lima bean picture is missing", from_name="Ana Lima")
    assert "lima" not in d.body.lower()
    assert "the [removed] bean picture is missing" in d.body


def test_d4_tokens_shorter_than_three_letters_are_kept(draft):
    d = draft.run(text="Jo said it is broken", from_name="Jo Ng")
    assert "Jo said it is broken" in d.body


def test_d4_6_harm_direction_a_noop_strip_fails_cells_1_to_4(fb, draft, monkeypatch):
    monkeypatch.setattr(fb, "strip", lambda lines, from_name, from_address: lines)
    for cell in (cell_1, cell_2, cell_3, cell_4):
        with pytest.raises(AssertionError):
            cell(draft)


# ───────────────────────────── D5 flags ─────────────────────────────

def test_d5_a_remaining_email_address_is_flagged_and_kept(draft):
    d = draft.run(text="ok\ncc my colleague bob@other.example please")
    assert "bob@other.example" in d.body
    assert {"line": 2, "kind": "email"} in d.data["flags"]


def test_d5_two_addresses_joined_with_no_separator_are_one_email_flag_and_kept(draft):
    d = draft.run(text="write x@ex.com.y@ex.com please")
    assert d.data["flags"].count({"line": 1, "kind": "email"}) == 1
    assert d.fenced()[1] == ["write x@ex.com.y@ex.com please"]


def test_d5_two_addresses_separated_by_a_comma_are_two_email_flags(draft):
    d = draft.run(text="write x@ex.com, y@ex.com please")
    assert d.data["flags"].count({"line": 1, "kind": "email"}) == 2


@pytest.mark.parametrize("phone", ["+1 (555) 123-4567", "555.123.4567", "0171 2345678"])
def test_d5_a_phone_number_is_flagged_and_kept(draft, phone):
    d = draft.run(text=f"call me on {phone} tomorrow")
    assert phone in d.body
    assert {"line": 1, "kind": "phone"} in d.data["flags"]


def test_d5_a_four_digit_year_is_not_flagged(draft):
    d = draft.run(text="Since 2026 the page has been broken.")
    assert d.data["flags"] == []


# ───────────────────────────── D6 hidden characters ─────────────────────────────

_HIDDEN = [*range(0x202A, 0x202F), *range(0x2066, 0x206A), *range(0x200B, 0x2010), 0xFEFF]


@pytest.mark.parametrize("cp", _HIDDEN, ids=[f"U+{cp:04X}" for cp in _HIDDEN])
def test_d6_each_listed_hidden_character_is_escaped_and_flagged(draft, cp):
    d = draft.run(text=f"plain\nbe{chr(cp)}fore")
    assert chr(cp) not in d.raw
    assert f"be\\u{{{cp:04X}}}fore" in d.body
    assert {"line": 2, "kind": "hidden"} in d.data["flags"]


@pytest.mark.parametrize("ch,escape", [("\x07", "\\u{0007}"), ("\x0b", "\\u{000B}"),
                                       ("\U000E0041", "\\u{E0041}")],
                         ids=["bell", "vertical-tab", "tag-letter-astral"])
def test_d6_other_cc_and_cf_characters_use_the_same_escape(draft, ch, escape):
    d = draft.run(text=f"a{ch}b")
    assert f"a{escape}b" in d.body


def test_d6_tab_and_newline_are_kept(draft):
    d = draft.run(text="a\tb\nc")
    _, inner = d.fenced()
    assert inner == ["a\tb", "c"]
    assert d.data["flags"] == []


def test_d6_nul_is_exit_3(draft):
    refused(draft.run(text="before\x00after"))


# ───────────────────────────── D7 no plain text ─────────────────────────────

@pytest.mark.parametrize("text", [None, "", "  \n\t \n", "> only a quote\nOn Mon, x wrote:"],
                         ids=["null", "empty", "whitespace", "nothing-left-after-strip"])
def test_d7_no_plain_text_is_exit_3(draft, text):
    refused(draft.run(text=text))


# ───────────────────────────── D8 fence ─────────────────────────────

def assert_fence_holds(d):
    fence, inner = d.fenced()
    for line in inner:
        m = re.match(r" {0,3}(`+)", line)
        assert m is None or len(m.group(1)) < len(fence), (fence, line)
    return fence, inner


def test_d8_plain_text_gets_a_three_backtick_fence(draft):
    fence, inner = assert_fence_holds(draft.run(text="no ticks here"))
    assert fence == "```" and inner == ["no ticks here"]


def test_d8_text_with_three_and_four_backticks(draft):
    fence, inner = assert_fence_holds(draft.run(text="```\ncode\n````\n  ````` five"))
    assert fence == "``````"
    assert inner == ["```", "code", "````", "  ````` five"]


def test_d8_text_that_ends_in_backticks_with_no_newline(draft):
    fence, inner = assert_fence_holds(draft.run(text="it broke ```"))
    assert fence == "````"
    assert inner == ["it broke ```"]


def test_d8_a_tilde_fence_inside(draft):
    fence, inner = assert_fence_holds(draft.run(text="~~~\ninside\n~~~"))
    assert fence == "```" and inner == ["~~~", "inside", "~~~"]


@pytest.mark.parametrize("text", ["one\r\n```\r\ntwo\r\n", "one\r```\rtwo"], ids=["crlf", "cr"])
def test_d8_crlf_and_cr_input(draft, text):
    fence, inner = assert_fence_holds(draft.run(text=text))
    assert "\r" not in draft.body
    assert inner[:3] == ["one", "```", "two"]


# ───────────────────────────── D9 size and atomicity ─────────────────────────────

def _body_overhead(draft):
    probe = draft.run(text="x")
    return len(probe.body) - 1


def test_d9_a_body_of_exactly_60000_characters_is_written(draft):
    overhead = _body_overhead(draft)
    d = draft.run(text="y" * (60000 - overhead))
    assert d.rc == 0, d.stderr
    assert len(d.body) == 60000


def test_d9_a_body_over_60000_characters_is_exit_3(draft):
    overhead = _body_overhead(draft)
    draft.out.unlink()
    refused(draft.run(text="y" * (60001 - overhead)))
    assert not draft.out.exists()


REFUSALS = {
    "invalid-json": {"mail": "{"},
    "nul": {"text": "a\x00b"},
    "no-text": {"text": None},
    "empty-message-id": {"message_id": ""},
    "oversize": {"text": "z" * 70000},
    "bad-redact": {"redact": {"from_name": "x"}},
}


@pytest.mark.parametrize("why", sorted(REFUSALS))
def test_d9_a_pre_existing_out_file_survives_each_refusal(draft, why):
    draft.out.write_text("EARLIER DRAFT\n", encoding="utf-8")
    refused(draft.run(**REFUSALS[why]))
    assert draft.out.read_text(encoding="utf-8") == "EARLIER DRAFT\n"
    assert sorted(p.name for p in draft.tmp.iterdir()) == ["draft.json", "mail.json", "redact.json"]


@pytest.mark.parametrize("why", sorted(REFUSALS))
def test_d9_no_out_file_is_created_on_refusal(draft, why):
    refused(draft.run(**REFUSALS[why]))
    assert not draft.out.exists()
    assert sorted(p.name for p in draft.tmp.iterdir()) == ["mail.json", "redact.json"]


def test_d9_the_draft_is_mode_0600_and_leaves_no_temp_file(draft):
    d = draft.run()
    assert d.rc == 0, d.stderr
    assert stat.S_IMODE(os.stat(d.out).st_mode) == 0o600
    assert sorted(p.name for p in d.tmp.iterdir()) == ["draft.json", "mail.json", "redact.json"]


# ───────────────────────────── D10 offline ─────────────────────────────

def test_d10_the_fixture_is_live():
    with pytest.raises(AssertionError):
        subprocess.run(["true"])
    with pytest.raises(AssertionError):
        socket.socket()


def test_d10_subprocess_level_run_never_calls_gh(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", _REAL_RUN)
    monkeypatch.setattr(subprocess, "Popen", _REAL_POPEN)
    monkeypatch.setattr(socket, "socket", _REAL_SOCKET)
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    called = tmp_path / "gh-was-run"
    gh = stub_dir / "gh"
    gh.write_text(f"#!/bin/sh\ntouch '{called}'\nexit 9\n", encoding="utf-8")
    gh.chmod(0o755)
    mail, redact, out = tmp_path / "m.json", tmp_path / "r.json", tmp_path / "o.json"
    mail.write_text(json.dumps({**GOOD_MAIL, "text_plain": "it is broken"}), encoding="utf-8")
    redact.write_text(json.dumps(GOOD_REDACT), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_PLUGIN_ROOT", "PYTHONPATH")}
    env["PATH"] = f"{stub_dir}{os.pathsep}{env.get('PATH', '')}"
    proc = _REAL_RUN([sys.executable, str(_TOOL), "feedback-draft", "--mail", str(mail),
                      "--redact", str(redact), "--out", str(out)],
                     cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(out.read_text(encoding="utf-8"))["kind"] == "problem"
    assert not called.exists()


# ───────────────────────────── OUT ─────────────────────────────

def test_out_has_exactly_the_ten_keys(draft):
    assert set(draft.run().data) == OUT_KEYS


def test_out_stdout_is_a_summary_without_the_readers_text(draft):
    d = draft.run(text="ZQXREADERWORD is in the text\nsecond ZQXOTHER line\nkeep: me\n> q",
                  from_name="Ana Lima")
    assert d.rc == 0, d.stderr
    assert "ZQX" not in d.stdout and "ZQX" not in d.stderr
    assert "problem" in d.stdout
    assert "engram-agents/riemann-explained" in d.stdout


# ───────────────────────────── feedback-seen ─────────────────────────────

MARKER = "feedback-mail: 0123456789abcdef"
REPO = "engram-agents/riemann-explained"


def page(items, next_url=None):
    head = "HTTP/2.0 200 OK\nContent-Type: application/json"
    if next_url:
        head += f'\nLink: <{next_url}>; rel="next", <https://api.github.com/x?page=9>; rel="last"'
    return head + "\n\n" + json.dumps(items)


class FakeGH:
    def __init__(self, pages):
        self.pages = pages  # url-or-path -> response text
        self.calls = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        target = argv[3]
        if target not in self.pages:
            raise AssertionError(f"unexpected request {argv}")
        result = self.pages[target]
        if isinstance(result, Exception):
            raise result
        return result


def seen(fb, monkeypatch, capsys, pages, marker=MARKER):
    fake = FakeGH(pages)
    monkeypatch.setattr(fb, "_gh", fake)
    rc = repo_watch.main(["feedback-seen", "--repo", REPO, "--marker", marker])
    out = capsys.readouterr()
    return rc, out.out, out.err, fake


def issue(n, body):
    return {"number": n, "title": f"issue {n}", "body": body}


ISSUES = f"repos/{REPO}/issues"


def test_s1_marker_on_the_first_line_is_seen(fb, monkeypatch, capsys):
    rc, out, err, _ = seen(fb, monkeypatch, capsys, {ISSUES: page([
        issue(3, "something else"), issue(7, f"{MARKER}\n{SENTENCE}\n\n```\nhi\n```"), issue(9, None)])})
    assert rc == 0, err
    assert out == "seen #7\n"


def test_s1_a_crlf_body_still_has_the_marker_as_its_first_line(fb, monkeypatch, capsys):
    rc, out, _, _ = seen(fb, monkeypatch, capsys, {ISSUES: page([issue(4, f"{MARKER}\r\nrest")])})
    assert (rc, out) == (0, "seen #4\n")


def test_s2_marker_only_inside_the_fence_is_not_seen(fb, monkeypatch, capsys):
    body = f"feedback-mail: ffffffffffffffff\n{SENTENCE}\n\n```\n{MARKER}\n```"
    rc, out, _, _ = seen(fb, monkeypatch, capsys, {ISSUES: page([issue(5, body),
                                                                 issue(6, f"x {MARKER}")])})
    assert (rc, out) == (0, "not seen\n")


@pytest.mark.parametrize("response", ["error", "not-json", "not-a-list", "no-headers", "bad-item"])
def test_s3_a_failed_read_is_exit_3_and_never_not_seen(fb, monkeypatch, capsys, response):
    pages = {
        "error": fb.IntegrityError("gh exited 1: boom"),
        "not-json": page([]).replace("[]", "{nope"),
        "not-a-list": page({"message": "x"}),
        "no-headers": json.dumps([]),
        "bad-item": page([{"number": "seven", "body": MARKER}]),
    }
    rc, out, err, _ = seen(fb, monkeypatch, capsys, {ISSUES: pages[response]})
    assert rc == 3
    assert "not seen" not in out and out == ""
    assert err.startswith("ERROR:")


def test_s3_a_failure_on_a_later_page_is_exit_3(fb, monkeypatch, capsys):
    nxt = f"https://api.github.com/repositories/1/issues?state=all&page=2"
    rc, out, _, _ = seen(fb, monkeypatch, capsys, {
        ISSUES: page([issue(1, "a")], next_url=nxt), nxt: fb.IntegrityError("gh exited 1")})
    assert rc == 3 and out == ""


@pytest.mark.parametrize("marker", [
    "feedback-mail: 0123456789ABCDEF", "feedback-mail: 0123456789abcde",
    "feedback-mail: 0123456789abcdef0", "feedback-mail:0123456789abcdef",
    "0123456789abcdef", f"{MARKER}\n", f" {MARKER}",
])
def test_s4_a_malformed_marker_is_exit_2(fb, monkeypatch, marker):
    monkeypatch.setattr(fb, "_gh", FakeGH({}))
    with pytest.raises(SystemExit) as exc:
        repo_watch.main(["feedback-seen", "--repo", REPO, "--marker", marker])
    assert exc.value.code == 2


def test_s5_every_page_is_read(fb, monkeypatch, capsys):
    nxt = "https://api.github.com/repositories/1/issues?state=all&page=2"
    rc, out, _, fake = seen(fb, monkeypatch, capsys, {
        ISSUES: page([issue(1, "a")], next_url=nxt), nxt: page([issue(12, MARKER)])})
    assert (rc, out) == (0, "seen #12\n")
    assert any(call[3] == nxt for call in fake.calls)
    assert all(call[3] in (ISSUES, nxt) for call in fake.calls)


def test_s6_every_gh_call_is_a_get(fb, monkeypatch, capsys):
    calls = []

    def recorder(argv, *a, **k):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout=page([issue(2, MARKER)]), stderr="")
    monkeypatch.setattr(fb.subprocess, "run", recorder)
    rc = repo_watch.main(["feedback-seen", "--repo", REPO, "--marker", MARKER])
    assert rc == 0
    assert capsys.readouterr().out == "seen #2\n"
    assert calls and all(c[:4] == ["gh", "api", "-X", "GET"] for c in calls)


# ───────────────────────────── R1 dispatch ─────────────────────────────

def test_r1_help_names_the_new_subcommands(capsys):
    assert repo_watch.main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "repo_watch.py feedback-draft --mail" in out
    assert "repo_watch.py feedback-seen --repo" in out


def test_r1_unknown_subcommand_names_all_four(capsys):
    assert repo_watch.main(["nonsense"]) == 2
    err = capsys.readouterr().err
    for name in ("outside", "triage", "feedback-draft", "feedback-seen"):
        assert name in err


def test_r1_feedback_is_a_private_sibling_without_a_command_line(fb):
    path = Path(fb.__file__)
    assert path == _FEEDBACK
    assert "__main__" not in path.read_text(encoding="utf-8")


# ───────────────────────────── F1 names written without separators ─────────────────────────────

@pytest.mark.parametrize("text", ["我叫王小明按钮坏了", "我叫王小明，按钮坏了"], ids=["no-punctuation", "comma"])
def test_f1_a_chinese_name_inside_unspaced_text_is_removed(draft, text):
    d = draft.run(text=text, from_name="王小明", from_address="wxm@mail.example")
    assert "王小明" not in d.body
    assert "[removed]" in d.body
    assert "按钮坏了" in d.body


def test_f1_a_japanese_name_inside_unspaced_text_is_removed(draft):
    d = draft.run(text="山田太郎です。ボタンが壊れています", from_name="山田太郎",
                  from_address="taro@mail.example")
    assert "山田太郎" not in d.body
    assert "[removed]" in d.body
    assert "ボタンが壊れています" in d.body


def test_f1_a_two_character_chinese_name_is_removed_by_the_full_name_alone(draft):
    # 2 characters: not a name token, so only the full-name term can remove it.
    d = draft.run(text="我叫王明按钮坏了", from_name="王明", from_address="wm@mail.example")
    assert "王明" not in d.body
    assert "我叫[removed]按钮坏了" in d.body


def test_f1_a_latin_full_name_is_bounded_and_takes_digits_like_a_latin_term(draft):
    # Round 4 (B1): a full name with no unspaced-script character is a bounded term, and, like a
    # Latin token, takes digits directly before or after it. Round 1 pinned it unbounded here.
    d = draft.run(text="ticket-Ana Lima7 is broken", from_name="Ana Lima",
                  from_address="reader7@mail.example")
    assert "Ana Lima" not in d.body
    assert "ticket-[removed] is broken" in d.body


def _f1_cells(d):
    for text in ("我叫王小明按钮坏了", "我叫王小明，按钮坏了"):
        test_f1_a_chinese_name_inside_unspaced_text_is_removed(d, text)
    test_f1_a_japanese_name_inside_unspaced_text_is_removed(d)
    # K1's parts also remove a 3+-character unspaced name, so this one carries the harm direction
    # (a Latin full name is bounded since round 4, so it no longer belongs here).
    test_f1_a_two_character_chinese_name_is_removed_by_the_full_name_alone(d)


def test_f1_harm_direction_the_full_name_with_a_boundary_fails_the_cells(fb, draft, monkeypatch):
    monkeypatch.setattr(fb, "_name_pattern", fb._term_pattern)
    with pytest.raises(AssertionError):
        _f1_cells(draft)


# ───────────────────────────── F2 Unicode normalisation ─────────────────────────────

def _nfd(s):
    return unicodedata.normalize("NFD", s)


def _nfc(s):
    return unicodedata.normalize("NFC", s)


def test_f2_an_nfc_name_is_removed_from_an_nfd_body(draft):
    d = draft.run(text=f"Hola, soy {_nfd('José')}.\nFirma: {_nfd('Núñez')}", from_name="José Núñez",
                  from_address="reader7@mail.example")
    for word in ("José", "Núñez"):
        assert _nfc(word) not in d.body and _nfd(word) not in d.body
    assert d.body.count("[removed]") == 2


def test_f2_an_nfd_name_is_removed_from_an_nfc_body(draft):
    d = draft.run(text="Hola, soy José.\nFirma: Núñez", from_name=_nfd("José Núñez"),
                  from_address="reader7@mail.example")
    for word in ("José", "Núñez"):
        assert _nfc(word) not in d.body and _nfd(word) not in d.body
    assert d.body.count("[removed]") == 2


def test_f2_an_nfd_body_with_no_name_stays_readable_and_comes_out_nfc(draft):
    text = _nfc("La página está vacía")
    d = draft.run(text=_nfd(text))
    _, inner = d.fenced()
    assert inner == [text]
    assert d.body == _nfc(d.body)
    assert "\\u{" not in d.body
    assert d.data["flags"] == []


# ───────────────────────────── F3 hidden characters, widened ─────────────────────────────

_F3_HIDDEN = [0x2028, 0x2029, 0xFE00, 0xFE0F, 0xE0100, 0xE0101, 0xE01EF, 0x115F, 0x1160, 0x3164, 0xFFA0]


@pytest.mark.parametrize("cp", _F3_HIDDEN, ids=[f"U+{cp:04X}" for cp in _F3_HIDDEN])
def test_f3_each_widened_hidden_character_is_escaped_and_flagged(draft, cp):
    d = draft.run(text=f"plain\nbe{chr(cp)}fore")
    assert chr(cp) not in d.body
    assert f"be\\u{{{cp:04X}}}fore" in d.body
    assert {"line": 2, "kind": "hidden"} in d.data["flags"]


def test_f3_a_lone_surrogate_from_the_json_escape_is_escaped_and_flagged(draft):
    d = draft.run(mail='{"subject": "%s", "message_id": "%s", "text_plain": "a\\ud800b"}' % (SUBJECT, MID))
    assert "\ud800" not in d.body
    assert "a\\u{D800}b" in d.body
    assert {"line": 1, "kind": "hidden"} in d.data["flags"]


def test_f3_ordinary_combining_marks_stay_readable(draft):
    text = "नमस्ते, the button is broken"  # U+094D VIRAMA is category Mn and has no composed form
    d = draft.run(text=text)
    _, inner = d.fenced()
    assert inner == [text]
    assert d.data["flags"] == []


# ───────────────────────────── F4 joined handles ─────────────────────────────

@pytest.mark.parametrize("handle", ["ana_lima", "analima", "AnaLima", "ana-lima", "Ana.Lima"])
def test_f4_joined_name_handles_are_removed_over_removal_accepted(draft, handle):
    d = draft.run(text=f"my handle is {handle} on the forum", from_name="Ana Lima",
                  from_address="reader7@mail.example")
    assert "ana" not in d.body.lower() and "lima" not in d.body.lower()
    assert "my handle is [removed] on the forum" in d.body


@pytest.mark.parametrize("address,word", [("ana.lima@x.org", "lima"), ("ana.lima@x.org", "ana"),
                                          ("li_wei-chen+news@x.org", "chen"),
                                          ("li_wei-chen+news@x.org", "news")])
def test_f4_local_part_pieces_are_removed_with_no_name_over_removal_accepted(draft, address, word):
    d = draft.run(text=f"the {word} picture is missing", from_name="", from_address=address)
    assert word not in d.body.lower()
    assert "the [removed] picture is missing" in d.body


def test_f4_local_part_pieces_shorter_than_three_are_kept(draft):
    d = draft.run(text="li said ok is fine", from_name="", from_address="li_ok-chen@x.org")
    assert "li said ok is fine" in d.body


# ───────────────────────────── G unspaced names, and an NFD address ─────────────────────────────

def test_g1_a_spaced_cjk_name_written_unspaced_is_removed(draft):
    d = draft.run(text="山田太郎です", from_name="山田 太郎", from_address="taro@mail.example")
    assert "山田太郎" not in d.body
    assert "[removed]" in d.body


def test_g1_a_name_of_one_character_tokens_written_unspaced_is_removed(draft):
    # Neither token is a term (1 character each), so only the whitespace-free name removes it.
    d = draft.run(text="我叫王明按钮坏了", from_name="王 明", from_address="wm@mail.example")
    assert "王明" not in d.body
    assert "我叫[removed]按钮坏了" in d.body


def test_g2_a_two_character_japanese_token_on_its_own_is_removed(draft):
    d = draft.run(text="太郎です", from_name="山田 太郎", from_address="taro@mail.example")
    assert "太郎" not in d.body
    assert "[removed]です" in d.body


def test_g2_a_two_character_chinese_token_on_its_own_is_removed(draft):
    d = draft.run(text="小明说按钮坏了", from_name="王 小明", from_address="wxm@mail.example")
    assert "小明" not in d.body
    assert "[removed]说按钮坏了" in d.body


def test_g2_known_limit_a_one_character_unspaced_token_is_kept(draft):
    # A one-character surname is not a term: it would remove a common character everywhere.
    d = draft.run(text="王先生说按钮坏了", from_name="王 小明", from_address="wxm@mail.example")
    assert "王先生说按钮坏了" in d.body


def test_g3_an_nfd_from_address_is_removed_from_an_nfc_body(draft):
    address = _nfc("josé@x.org")
    d = draft.run(text=f"write to {address} about it", from_name="", from_address=_nfd(address))
    assert address not in d.body and _nfd(address) not in d.body
    assert "write to [removed] about it" in d.body


# ───────────────────────────── K every written form of the sender's name ─────────────────────────────

_K1_CELLS = [("山田太郎", "taro@mail.example", "山田です。", "[removed]です。"),
             ("王小明", "wxm@mail.example", "小明说按钮坏了", "[removed]说按钮坏了"),
             ("김민수", "kms@mail.example", "민수입니다", "[removed]입니다")]


@pytest.mark.parametrize("name,address,text,expected", _K1_CELLS, ids=["ja", "zh", "ko"])
def test_k1_a_part_of_an_unspaced_name_is_removed(draft, name, address, text, expected):
    d = draft.run(text=text, from_name=name, from_address=address)
    _, inner = d.fenced()
    assert inner == [expected]


def test_k1_a_part_spanning_two_name_parts_is_removed_over_removal_accepted(draft):
    d = draft.run(text="王小说", from_name="王小明", from_address="wxm@mail.example")
    _, inner = d.fenced()
    assert inner == ["[removed]说"]


def test_k1_a_twelve_character_run_still_gives_its_parts(draft):
    name = "アレクサンドル・ペトロフ"
    assert len(name) == 12
    d = draft.run(text="アレクです", from_name=name, from_address="ap@mail.example")
    _, inner = d.fenced()
    assert inner == ["[removed]です"]


def test_k1_a_mixed_run_gives_no_latin_fragments_and_its_latin_segment_is_a_token(draft):
    d = draft.run(text="This is broken, said Lisa. Thanks", from_name="Lisaさん",
                  from_address="reader7@mail.example")
    _, inner = d.fenced()
    assert "This is broken, said" in inner[0]
    assert "Thanks" in inner[0]
    assert "Lisa" not in inner[0]


def test_k1_a_two_character_unspaced_segment_of_a_mixed_run_is_removed_over_removal_accepted(draft):
    # The text holds さん without the full name, so only the segment's own part can remove it.
    d = draft.run(text="田中さんです。This is broken", from_name="Lisaさん",
                  from_address="reader7@mail.example")
    _, inner = d.fenced()
    assert inner == ["田中[removed]です。This is broken"]


def test_k1_a_latin_segment_after_han_is_an_ordinary_latin_token(draft):
    d = draft.run(text="Wei says hi", from_name="李Wei", from_address="reader7@mail.example")
    _, inner = d.fenced()
    assert inner == ["[removed] says hi"]


def test_known_limit_a_run_over_twelve_characters_gives_no_parts(draft):
    name = "アレクサンドル・ペトロフス"
    assert len(name) == 13
    d = draft.run(text="アレクです", from_name=name, from_address="ap@mail.example")
    _, inner = d.fenced()
    assert inner == ["アレクです"]


@pytest.mark.parametrize("handle", ["ana_lima92", "AnaLima1990", "92lima"])
def test_k2_a_latin_term_with_digits_is_removed_with_the_digits(draft, handle):
    d = draft.run(text=f"my handle is {handle} on the forum", from_name="Ana Lima",
                  from_address="reader7@mail.example")
    _, inner = d.fenced()
    assert inner == ["my handle is [removed] on the forum"]


def test_k2_digits_apart_from_the_term_are_kept(draft):
    d = draft.run(text="Lima 1990 and x7lima", from_name="Ana Lima",
                  from_address="reader7@mail.example")
    _, inner = d.fenced()
    assert inner == ["[removed] 1990 and x7lima"]


@pytest.mark.parametrize("name,handle", [("Li Wei", "liwei"), ("Li Wei", "li_wei"),
                                         ("Li Wei", "LiWei"), ("Wu Li", "wuli")])
def test_k3_a_handle_joined_from_two_letter_runs_is_removed(draft, name, handle):
    d = draft.run(text=f"my handle is {handle} on the forum", from_name=name,
                  from_address="reader7@mail.example")
    _, inner = d.fenced()
    assert inner == ["my handle is [removed] on the forum"]


@pytest.mark.parametrize("address,text,expected", [
    ("jsmith1987@x.org", "thanks, jsmith", "thanks, [removed]"),
    ("ana.lima92@x.org", "the lima picture is missing", "the [removed] picture is missing"),
])
def test_k4_a_letter_piece_of_the_local_part_split_at_digits_is_removed(draft, address, text,
                                                                         expected):
    d = draft.run(text=text, from_name="", from_address=address)
    _, inner = d.fenced()
    assert inner == [expected]


@pytest.mark.parametrize("name,text", [("A", "it is a button, broken 7 times"),
                                       (" A ", "it is a button, broken 7 times"),
                                       ("7", "it is a button, broken 7 times"),
                                       ("王", "王先生说按钮坏了")])
def test_k5_a_one_character_full_name_is_not_a_term(draft, name, text):
    d = draft.run(text=text, from_name=name, from_address="reader7@mail.example")
    _, inner = d.fenced()
    assert inner == [text]


@pytest.mark.parametrize("name,handle", [("Xiaoming Wang", "wangxiaoming"),
                                         ("Xiaoming Wang", "wang_xiaoming"),
                                         ("Mary Ann Smith", "maryann"),
                                         ("Ana Lima-Souza", "limasouza")])
def test_k7_a_handle_joined_from_consecutive_runs_in_either_order_is_removed(draft, name, handle):
    d = draft.run(text=f"my handle is {handle} on the forum", from_name=name,
                  from_address="reader7@mail.example")
    _, inner = d.fenced()
    assert inner == ["my handle is [removed] on the forum"]


# ───────────────────────────── B one word boundary ─────────────────────────────

_B2_CJK = [
    ("Lisa Wang", "reader7@mail.example", "我是Lisa，按钮坏了", "我是[removed]，按钮坏了"),
    ("Kevin", "reader7@mail.example", "Kevinです", "[removed]です"),
    ("Kevin Zhang", "reader7@mail.example", "Kevinです", "[removed]です"),
    ("Lisa Wang", "reader7@mail.example", "我是lisawang88", "我是[removed]"),
    ("Lisa Wang", "lisa.wang@x.com", "我的邮箱是lisa.wang@x.com谢谢", "我的邮箱是[removed]谢谢"),
    ("", "lisa.wang@x.com", "我是Lisa", "我是[removed]"),
]


@pytest.mark.parametrize("name,address,text,expected", _B2_CJK,
                         ids=["name-zh", "full-name-ja", "token-ja", "join-digits-zh", "address-zh", "local-piece-zh"])
def test_b2_a_latin_term_next_to_han_or_kana_is_removed(draft, name, address, text, expected):
    d = draft.run(text=text, from_name=name, from_address=address)
    _, inner = d.fenced()
    assert inner == [expected]
    assert "@x.com" not in d.body


_B2_MARKS = [
    ("राहुल शर्मा", "धन्यवाद, राहुल", "धन्यवाद, [removed]"),
    ("राहुल शर्मा", "शर्मा जी", "[removed] जी"),
    ("ராஜேஷ் குமார்", "நன்றி, ராஜேஷ்", "நன்றி, [removed]"),  # ே and ் are vowel sign / virama
]


@pytest.mark.parametrize("name,text,expected", _B2_MARKS,
                         ids=["devanagari-given", "devanagari-surname", "tamil-given"])
def test_b2_a_name_word_with_vowel_signs_is_removed(draft, name, text, expected):
    d = draft.run(text=text, from_name=name, from_address="reader7@mail.example")
    _, inner = d.fenced()
    assert inner == [expected]


@pytest.mark.parametrize("name,text", [("Li", "I like the link list"),
                                       ("Eve", "However, every event")])
def test_b2_a_short_latin_full_name_does_not_match_inside_words(draft, name, text):
    d = draft.run(text=text, from_name=name, from_address="reader7@mail.example")
    _, inner = d.fenced()
    assert inner == [text]


def test_b2_a_short_latin_full_name_is_removed_as_a_word(draft):
    d = draft.run(text="Eve wrote", from_name="Eve", from_address="reader7@mail.example")
    _, inner = d.fenced()
    assert inner == ["[removed] wrote"]


def test_u1_an_uncased_name_is_removed_inside_a_longer_word(draft):
    # Was B1's mark cell (राम kept in रामायण). Devanagari has no case, so under U1 राम matches
    # anywhere: removing too much is accepted. The mark boundary for a cased term is pinned by
    # the U4 known-limit cell (Lima + U+0331).
    d = draft.run(text="रामायण पढ़ो, राम", from_name="राम", from_address="reader7@mail.example")
    _, inner = d.fenced()
    assert inner == ["[removed]ायण पढ़ो, [removed]"]


@pytest.mark.parametrize("cp", [0x034F, 0xFE0F], ids=["U+034F-grapheme-joiner", "U+FE0F-selector"])
def test_b1_an_invisible_mark_between_two_tokens_is_no_word_continuation(draft, cp):
    # A visible mark continues a word (राहुल); one that renders as nothing must not hide a name.
    d = draft.run(text=f"Ana{chr(cp)}Lima", from_name="Ana Lima", from_address="reader7@mail.example")
    assert "Ana" not in d.body and "Lima" not in d.body


@pytest.mark.parametrize("handle", ["ana_lima", "analima"])
def test_b3_the_local_parts_letter_runs_are_joined(draft, handle):
    d = draft.run(text=f"my handle is {handle}", from_name="", from_address="ana.lima@x.org")
    _, inner = d.fenced()
    assert inner == ["my handle is [removed]"]


@pytest.mark.parametrize("name,text,expected", [
    ("Ana Lima", "write to ana.lima@gmail.com", "write to [removed]@gmail.com"),
    ("Lima", "ask ana@lima.org", "ask ana@[removed].org"),
], ids=["removed-then-at-domain", "local-at-then-removed"])
def test_b4_a_partly_removed_address_is_still_flagged_as_an_email(draft, name, text, expected):
    d = draft.run(text=text, from_name=name, from_address="reader7@mail.example")
    _, inner = d.fenced()
    assert inner == [expected]
    assert d.data["flags"] == [{"line": 1, "kind": "email"}]


# ───────────────────────────── U no boundary in uncased scripts ─────────────────────────────

_U2_UNCASED = [
    ("thai-full-name", "สมชาย", "สมชายบอกว่าปุ่มเสีย", "[removed]บอกว่าปุ่มเสีย"),
    ("thai-token", "สมชาย ใจดี", "ใจดีบอกว่า", "[removed]บอกว่า"),
    ("arabic-and", "محمد علي", "ومحمد", "و[removed]"),
    ("arabic-to", "محمد علي", "لمحمد", "ل[removed]"),
    ("arabic-attached", "محمد علي", "شكراًمحمد", "شكراً[removed]"),
    ("hebrew-and", "דוד כהן", "ודוד", "ו[removed]"),
    ("hebrew-to", "דוד כהן", "לכהן", "ל[removed]"),
    ("devanagari-attached", "राहुल शर्मा", "धन्यवादराहुल", "धन्यवाद[removed]"),
]


@pytest.mark.parametrize("name,text,expected", [c[1:] for c in _U2_UNCASED],
                         ids=[c[0] for c in _U2_UNCASED])
def test_u2_an_uncased_name_is_removed_inside_a_longer_word(draft, name, text, expected):
    d = draft.run(text=text, from_name=name, from_address="reader7@mail.example")
    _, inner = d.fenced()
    assert inner == [expected]


def test_u2_the_rule_is_per_term_in_a_mixed_name(draft):
    d = draft.run(text="ومحمد\nbanana bread\nAna wrote", from_name="Ana محمد",
                  from_address="reader7@mail.example")
    _, inner = d.fenced()
    assert inner == ["و[removed]", "banana bread", "[removed] wrote"]


@pytest.mark.parametrize("name,address", [("eve", "reader7@mail.example"), ("", "eve.lima@x.org")],
                         ids=["lowercase-full-name", "lowercase-local-piece"])
def test_u3_an_all_lowercase_latin_term_is_still_a_whole_word(draft, name, address):
    # Lower-case Latin has case: eve is not uncased, so it never matches inside every.
    d = draft.run(text="However, every event", from_name=name, from_address=address)
    _, inner = d.fenced()
    assert inner == ["However, every event"]


# Known limits (K6, K7): each cell asserts today's behaviour, so a change to it is seen.

_KNOWN_LIMITS = [
    # K6
    ("fullwidth-latin", "Ana Lima", "reader7@mail.example", "I am Ａｎａ"),
    ("other-script", "王小明", "wxm@mail.example", "Wang Xiaoming here"),
    ("sharp-s", "Strauß", "reader7@mail.example", "Signed STRAUSS"),
    ("two-letter-latin-token", "Li Wei", "reader7@mail.example", "Thanks, Li"),
    # K7
    ("accents-dropped", "José Núñez", "reader7@mail.example", "Jose Nunez here"),
    ("inflected", "Ana Lima", "reader7@mail.example", "Anas Bericht"),
    ("handle-from-an-initial", "Ana Lima", "reader7@mail.example", "my handle is alima"),
    ("one-letter-run-joined", "Sean O'Brien", "reader7@mail.example", "my handle is obrien"),
    ("join-skipping-a-run", "Ana Maria Lima", "reader7@mail.example", "my handle is analima"),
    ("nickname", "Robert Smith", "reader7@mail.example", "Bob here"),
    ("domain-on-its-own", "Ana Lima", "me@sunnyvalehome.net", "see sunnyvalehome.net"),
    ("halfwidth-katakana", "ヤマダ", "ym@mail.example", "ﾔﾏﾀﾞです"),
    # U4
    ("latin-then-visible-mark", "Ana Lima", "reader7@mail.example", "Lima\u0331 wrote"),
    # Fold 5 (C7, C8)
    ("letters-spaced-out", "Lisa Moreau", "reader7@mail.example", "Thanks, L I S A"),
    ("letters-separated-by-dots", "Lisa Moreau", "reader7@mail.example", "Thanks, L.i.s.a"),
]


@pytest.mark.parametrize("name,address,text", [c[1:] for c in _KNOWN_LIMITS],
                         ids=[c[0] for c in _KNOWN_LIMITS])
def test_known_limit_this_form_of_the_name_is_kept(draft, name, address, text):
    d = draft.run(text=text, from_name=name, from_address=address)
    _, inner = d.fenced()
    assert inner == [text]


# ───────────────────────────── F5 feedback-seen refusals ─────────────────────────────

def raw_page(link, items):
    return f"HTTP/2.0 200 OK\nContent-Type: application/json\nLink: {link}\n\n" + json.dumps(items)


class SeqGH(FakeGH):
    """Each target answers its listed responses in order (one read pass after another)."""

    def __call__(self, argv):
        self.calls.append(list(argv))
        queue = self.pages.get(argv[3])
        if not queue:
            raise AssertionError(f"unexpected request {argv}")
        return queue.pop(0)


@pytest.mark.parametrize("link", ["garbage", 'https://api.github.com/x; rel="next"'],
                         ids=["garbage", "no-angle-brackets"])
def test_f5_a_an_unreadable_link_header_is_exit_3_not_the_last_page(fb, monkeypatch, capsys, link):
    rc, out, err, _ = seen(fb, monkeypatch, capsys, {ISSUES: raw_page(link, [issue(1, "a")])})
    assert rc == 3
    assert "not seen" not in out and out == ""
    assert err.startswith("ERROR:")


@pytest.mark.parametrize("url", ["https://evil.example/repos/x/issues?page=2",
                                 "https://api.github.com.evil.example/repos/x/issues?page=2",
                                 "http://api.github.com/repos/x/issues?page=2"],
                         ids=["other-host", "lookalike-host", "plain-http"])
def test_f5_b_a_next_link_off_the_github_api_is_exit_3_and_never_fetched(fb, monkeypatch, capsys, url):
    rc, out, err, fake = seen(fb, monkeypatch, capsys, {
        ISSUES: page([issue(1, "a")], next_url=url), url: page([issue(12, MARKER)])})
    assert rc == 3
    assert "not seen" not in out and out == ""
    assert err.startswith("ERROR:")
    assert all(call[3] != url for call in fake.calls)


def test_f5_c_the_second_pass_finds_an_item_a_deletion_hid_from_the_first(fb, monkeypatch, capsys):
    # Pass 1: #12 sat at the top of page 2, and a deletion on page 1 moved it up after page 1 was read.
    nxt = "https://api.github.com/repositories/1/issues?state=all&page=2"
    fake = SeqGH({
        ISSUES: [page([issue(1, "a")], next_url=nxt), page([issue(12, MARKER)], next_url=nxt)],
        nxt: [page([issue(2, "b")]), page([issue(2, "b")])],
    })
    monkeypatch.setattr(fb, "_gh", fake)
    rc = repo_watch.main(["feedback-seen", "--repo", REPO, "--marker", MARKER])
    out = capsys.readouterr().out
    assert (rc, out) == (0, "seen #12\n")
    assert [call[3] for call in fake.calls] == [ISSUES, nxt, ISSUES, nxt]


# ───────────────────────────── F6 nits ─────────────────────────────

_F6_SAMPLES = ["plain", "a\nb", "tab\there", "\x1b[31mred\x1b[0m", "rtl‮flip", "x y z",
               "  spaced   out  ", "zero​width", "a\ud800b", "nbsp and　ideographic"]


def test_f6_the_local_clean_equals_repo_watch_clean(fb):
    for sample in _F6_SAMPLES:
        assert fb._clean(sample) == repo_watch.clean(sample), repr(sample)


def test_f6_a_feedback_seen_error_is_one_cleaned_line(fb, monkeypatch, capsys):
    def failing(argv, *a, **k):
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="\x1b[31mboom\nsecond‮line")
    monkeypatch.setattr(fb.subprocess, "run", failing)
    rc = repo_watch.main(["feedback-seen", "--repo", REPO, "--marker", MARKER])
    out = capsys.readouterr()
    assert rc == 3 and out.out == ""
    assert out.err.startswith("ERROR:") and out.err.endswith("\n")
    assert out.err.count("\n") == 1
    assert "\x1b" not in out.err and "‮" not in out.err
    assert "boom second" in out.err


def test_f6_a_feedback_draft_error_is_one_cleaned_line(tmp_path, capsys):
    redact = tmp_path / "r.json"
    redact.write_text(json.dumps(GOOD_REDACT), encoding="utf-8")
    absent = tmp_path / "ab\x1b[2Jsent\n.json"
    rc = repo_watch.main(["feedback-draft", "--mail", str(absent), "--redact", str(redact),
                          "--out", str(tmp_path / "o.json")])
    err = capsys.readouterr().err
    assert rc == 3
    assert err.startswith("ERROR:") and err.count("\n") == 1
    assert "\x1b" not in err


_DEEP = "[" * 100000 + "]" * 100000


@pytest.mark.parametrize("which", ["mail", "redact"])
def test_f6_deeply_nested_json_is_exit_3_and_out_unchanged(draft, which):
    draft.out.write_text("EARLIER DRAFT\n", encoding="utf-8")
    refused(draft.run(**{which: _DEEP}))
    assert draft.out.read_text(encoding="utf-8") == "EARLIER DRAFT\n"


def test_f6_a_deeply_nested_api_response_is_exit_3(fb, monkeypatch, capsys):
    rc, out, err, _ = seen(fb, monkeypatch, capsys, {ISSUES: page([]).replace("[]", _DEEP)})
    assert rc == 3 and out == ""
    assert err.startswith("ERROR:")


# ───────────────────────────── fold 5: the cost a sender controls ─────────────────────────────

class _TooSlow(Exception):
    pass


def _within(seconds, call):
    """call(), failing if it takes ``seconds`` of wall time or more.

    An alarm stops the call at the limit, so a red cell fails in seconds rather than running a
    quadratic build to its end.
    """
    def stop(signum, frame):
        raise _TooSlow

    previous = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    start = time.monotonic()
    try:
        result = call()
    except _TooSlow:
        pytest.fail(f"still running after {seconds} s")
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    elapsed = time.monotonic() - start
    assert elapsed < seconds, elapsed
    return result


def _join_runs(fb, text):
    """The runs _joins uses, counted with the module's own definition."""
    return [run for run in fb._LETTER_RUN.findall(text) if len(run) >= fb._JOIN_RUN_FLOOR]


def _two_letter_words(n):
    """n distinct words of two letters (Aa, Ab, ...): n join runs in 3n - 1 characters."""
    letters = "abcdefghijklmnopqrstuvwxyz"
    return [letters[i // 26].upper() + letters[i % 26] for i in range(n)]


def _check_out(draft, out):
    if out == "pre-existing":
        assert draft.out.read_text(encoding="utf-8") == "EARLIER DRAFT\n"
    else:
        assert not draft.out.exists()


@pytest.mark.parametrize("out", ["pre-existing", "absent"])
def test_c1_a_name_of_sixty_letter_runs_is_refused_fast(fb, draft, out):
    # Two-letter words keep the name under the 200-character cap, so only the run count refuses it.
    name = " ".join(_two_letter_words(60))
    assert len(_join_runs(fb, name)) == 60 and len(name) <= 200
    if out == "pre-existing":
        draft.out.write_text("EARLIER DRAFT\n", encoding="utf-8")
    d = _within(5, lambda: draft.run(from_name=name, from_address="reader7@mail.example"))
    refused(d)
    assert "from_name" in d.stderr and name not in d.stderr
    _check_out(draft, out)


@pytest.mark.parametrize("out", ["pre-existing", "absent"])
def test_c2_a_local_part_of_sixty_letter_runs_is_refused_fast(fb, draft, out):
    local = ".".join("q" + word.lower() for word in _two_letter_words(60))
    address = local + "@example.org"
    assert len(_join_runs(fb, local)) == 60 and len(address) <= 254
    if out == "pre-existing":
        draft.out.write_text("EARLIER DRAFT\n", encoding="utf-8")
    d = _within(5, lambda: draft.run(from_name="Ana Lima", from_address=address))
    refused(d)
    assert "from_address" in d.stderr and local not in d.stderr
    _check_out(draft, out)


_RUN_WORDS = ["Ana", "Bea", "Cid", "Dan", "Eli", "Fay", "Gus", "Hal", "Ivy", "Jon", "Kim"]


@pytest.mark.parametrize("runs", [10, 11])
@pytest.mark.parametrize("field", ["name", "local"])
def test_c3_ten_join_runs_are_drafted_and_eleven_refused(fb, draft, field, runs):
    words = _RUN_WORDS[:runs]
    if field == "name":
        name, address = " ".join(words), "reader7@mail.example"
        counted = name
    else:
        name, address = "", ".".join(w.lower() for w in words) + "@mail.example"
        counted = address.rpartition("@")[0]
    assert len(_join_runs(fb, counted)) == runs
    d = draft.run(text="Thanks from " + " ".join(words), from_name=name, from_address=address)
    if runs == 11:
        refused(d)
        assert ("from_name" if field == "name" else "from_address") in d.stderr
        return
    _, inner = d.fenced()
    assert re.fullmatch(r"Thanks from (\[removed\] ?)+", inner[0]), inner


@pytest.mark.parametrize("field,length", [("name", 200), ("name", 201), ("address", 254),
                                          ("address", 255)])
def test_c4_a_name_over_200_or_an_address_over_254_characters_is_refused(fb, draft, field, length):
    if field == "name":
        name, address = "Ana " + "l" * (length - 4), "reader7@mail.example"
        given, counted = name, name
    else:
        name, address = "Ana Lima", "ana." + "l" * (length - 4 - len("@mail.example")) + "@mail.example"
        given, counted = address, address.rpartition("@")[0]
    assert len(given) == length and len(_join_runs(fb, counted)) <= 10  # isolates the length cap
    d = draft.run(text="The button is broken.", from_name=name, from_address=address)
    if length in (200, 254):
        assert d.rc == 0, d.stderr
        return
    refused(d)
    assert ("from_name" if field == "name" else "from_address") in d.stderr
    assert "l" * 50 not in d.stderr


@pytest.mark.parametrize("extra", [1, 0], ids=["over", "at-limit"])
def test_c5_a_mail_text_over_the_limit_is_refused_before_stripping(fb, draft, extra):
    line = "The button is broken.\n"
    text = (line * (fb.BODY_LIMIT // len(line) + 1))[:fb.BODY_LIMIT + extra]
    assert len(text) == fb.BODY_LIMIT + extra
    d = _within(5, lambda: draft.run(text=text))
    refused(d)
    if extra:
        assert f"text is {fb.BODY_LIMIT + 1} characters" in d.stderr, d.stderr
        assert f"limit of {fb.BODY_LIMIT}" in d.stderr
    else:  # past the raw check, refused by the check on the built body
        assert "the body is" in d.stderr and "text is" not in d.stderr, d.stderr


@pytest.mark.parametrize("name", ["_EMAIL", "_REMOVED_EMAIL"])
def test_c6_an_email_scan_is_linear_in_a_long_run_with_no_at(fb, name):
    # At 03c9933c a run of 59000 characters took about 1.9 s (0.87 s at 40000, about 4x per
    # doubling); with the lookbehind it takes milliseconds. 0.5 s is a margin of about 4x either way.
    rx = getattr(fb, name)
    start = time.perf_counter()
    found = rx.findall("a" * 59000)
    elapsed = time.perf_counter() - start
    assert found == []
    assert elapsed < 0.5, elapsed


@pytest.mark.parametrize("name,tail", [("_EMAIL", " x@example.org"), ("_REMOVED_EMAIL", " x@[removed]")])
def test_c6_an_address_after_a_long_run_and_a_space_is_still_found(fb, name, tail):
    assert getattr(fb, name).findall("a" * 50000 + tail) == [tail.strip()]


# ───────────────────────────── L the draft's label ─────────────────────────────

_TIERS = _TOOL.parents[2] / "build" / "packaging" / "tiers.json"


def _shipped_label_texts():
    entries = [e for e in json.loads(_TIERS.read_text(encoding="utf-8"))["mechanisms"]
               if isinstance(e, dict) and e.get("path") == "tools/_repo_watch_feedback.py"]
    assert len(entries) == 1, entries
    return [("_repo_watch_feedback.py", _FEEDBACK.read_text(encoding="utf-8")),
            ("repo_watch.py", _TOOL.read_text(encoding="utf-8")),
            ("tiers.json note", entries[0]["note"])]


def test_l1_no_shipped_file_says_safe_to_post():
    for name, text in _shipped_label_texts():
        assert "safe to post" not in text.lower(), name


def test_l2_feedback_draft_help_states_the_bound(capsys):
    with pytest.raises(SystemExit) as exc:
        repo_watch.main(["feedback-draft", "--help"])
    assert exc.value.code == 0
    out = " ".join(capsys.readouterr().out.split())
    for phrase in ("for a hand read before posting", "within its documented limits",
                   "removes nothing else personal",
                   "removed from the text within the documented limits"):
        assert phrase in out, phrase
