"""``repo_watch.py feedback-draft`` and ``feedback-seen`` -- website feedback mail into an issue draft.

feedback-draft turns one feedback mail, saved by hand as a small JSON file, into an issue draft for
a hand read before posting. It removes the sender's own name and address within its documented
limits (below) and flags other contact-shaped text; it removes nothing else personal, so the hand
read decides what is posted. It reads two local files and writes only its --out file. It never calls
the network, never runs a program, and never converts HTML.

    --mail FILE    {"subject": str, "message_id": str, "text_plain": str or null}
    --redact FILE  {"from_name": str (may be ""), "from_address": str}
    --out FILE     the draft, as JSON: kind, component, repo, template, title, body, marker,
                   dropped_lines, redactions, flags

The subject must be one of nine exact strings; anything else is drafted as "unrecognised" with no
repository or template. The title is built from the parsed subject only, never from reader text.
Body line 1 is the marker (``feedback-mail: `` + 16 hex characters of the SHA-256 of the
Message-ID); the raw Message-ID is never written. The reader's text, with line endings made LF and
normalised to NFC (as is every redaction term):
  - quoted-reply lines, "On ... wrote:" lines and header-like lines are dropped;
  - every other occurrence of the sender's address, its local part, each 3+-character piece of the
    local part split on ._-+ and each 3+-character letter piece of those split at digits, the full
    name (unless it is one letter or digit), its name tokens of 3+ letters (2+ characters in Han,
    Hiragana, Katakana or Hangul), every 2+-character part of a 2- to 12-character segment of the
    name written wholly in those scripts (a run such as Lisaさん splits into Lisa, a Latin token,
    and さん), the letter runs of 2+ letters of the name and of the local part joined two or more
    consecutive at a time, in either order, with nothing, _, . or -, and a name holding one of
    those scripts with its whitespace removed is replaced in place by [removed],
    case-insensitively. A letter run includes its combining marks (राहुल is one run). A full name,
    its whitespace-free form, a token or a part holding Han, Hiragana, Katakana or Hangul matches
    anywhere. The rest split by case: a term holding a letter and no cased letter (Thai, Arabic,
    Hebrew, Devanagari ...) also matches anywhere, as those scripts attach words and clitics to a
    name (ومحمد, สมชายบอกว่า); a term with a cased letter (Latin, Greek, Cyrillic ...) matches as a
    whole word: the character on each side is no word continuation (a letter, digit, _ or visible
    combining mark; a Han, kana or Hangul character is none, so Lisa is a whole word in 我是Lisa).
    A cased term, the full name among them, is taken together with any digits directly before or
    after it. The draft is posted publicly, so removing too much is accepted, too little is not;
  - remaining email-shaped and phone-shaped strings are flagged, not removed, and so is a
    [removed] directly followed by @ and a domain or directly preceded by a local part and @.
    Two addresses joined with no separator (x@ex.com.y@ex.com) are counted as one email flag; the
    line is still flagged;
  - control, format, surrogate and line or paragraph separator characters other than newline and
    tab, the variation selectors and the Hangul fillers are shown as \\u{XXXX} and flagged;
and it is fenced with a backtick fence longer than any backtick run it contains.
The output reports dropped line numbers and per-line redaction counts, never the removed text.

Known limits of the redaction (each pinned by a test_known_limit_ cell); these forms are kept:
  - fullwidth Latin (Ａｎａ is not matched by Ana), and halfwidth katakana (ﾔﾏﾀﾞ by ヤマダ);
  - a display name in one script with the text in another (王小明 and Wang Xiaoming);
  - ß against SS (Strauß and STRAUSS);
  - a 2-letter Latin name on its own (Li in "Thanks, Li" for Li Wei);
  - a part of an unspaced run longer than 12 characters, and a 1-character part on its own;
  - accents dropped (Jose for José), inflected forms (Anas for Ana) and nicknames (Bob for Robert);
  - a handle from an initial (alima), a 1-letter run joined (obrien for O'Brien), or a join that
    skips a run (analima for Ana Maria Lima);
  - the address's domain on its own (sunnyvalehome.net for me@sunnyvalehome.net);
  - a cased term followed by a visible combining mark (Lima + U+0331): the mark makes it a
    different written word, and the hand read sees the draft;
  - the name's letters spaced out (L I S A for Lisa);
  - the name's letters separated by dots (L.i.s.a for Lisa).

feedback-seen reads a repository's issues in all states and prints ``seen #N`` for each whose body's
first line is exactly the given marker, or ``not seen``. It only reads, through ``gh api -X GET``.

Usage (this module has no command line of its own; repo_watch.py loads it)
    repo_watch.py feedback-draft --mail FILE --redact FILE --out FILE
    repo_watch.py feedback-seen --repo OWNER/NAME --marker 'feedback-mail: <16 hex>'

Exit codes: 0 the draft was written / the read was complete (seen or not seen); 2 usage error;
3 refusal (message on stderr starting ``ERROR:``): bad input data, no plain text, a NUL character,
a body over 60000 characters, a name, address or text over its limit (a from_name over 200
characters or of more than 10 letter runs of 2+ letters, a from_address over 254 characters or with
more than 10 such runs before its last @, a mail text over 60000 characters before stripping), or a
read that failed or is incomplete. On a refusal the --out file is neither created nor changed, and
feedback-seen prints nothing on stdout.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path

BODY_LIMIT = 60000
# The sender chooses the name and the address, so their size is bounded before any term is built:
# the joins grow with the square of the letter runs, the other term builders with the length.
# Design choices, not quotations of a standard.
MAX_JOIN_RUNS = 10
NAME_LIMIT = 200
ADDRESS_LIMIT = 254
PAGE_SIZE = 100
API_PREFIX = "https://api.github.com/"
REMOVED = "[removed]"
SENTENCE = ("Sent by email to the site's feedback address and filed by hand. The reader's words "
            "follow; parts of the sender's name and address are removed.")
_ROUTES = {
    "problem": ("engram-agents/riemann-explained", "1-broken.yml"),
    "wish": ("engram-agents/riemann-explained", "4-wish.yml"),
    "reading": ("engram-agents/riemann-readings", "2-reading.yml"),
}
_COMPONENTS = ("Home", "A reading", "The sky (the map of stars)")
# The closed set: exact strings, no trimming, no case folding.
SUBJECTS = {f"engram-agents.org feedback: {kind} ({component})": (kind, component)
            for kind in _ROUTES for component in _COMPONENTS}
MAIL_KEYS = {"subject": (str,), "message_id": (str,), "text_plain": (str, type(None))}
REDACT_KEYS = {"from_name": (str,), "from_address": (str,)}

_STRUCTURAL = (
    re.compile(r"^\s*>", re.IGNORECASE),
    re.compile(r"^\s*On\b.*\bwrote:\s*$", re.IGNORECASE),
    re.compile(r"^\s*(From|To|Cc|Bcc|Sent|Date|Subject|Reply-To)\s*:", re.IGNORECASE),
)
# The lookbehind starts the local part only at the start of its run: a start inside the run sees
# the same @ and domain, so it is rejected at once rather than rescanned (linear, not quadratic).
_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*"
                    r"\.[A-Za-z]{2,}")
_PHONE = re.compile(r"\+?\(?\d(?:[ .()-]{0,2}\d)+")
# A name token holding an unspaced-script character needs only this many characters (Latin keeps 3).
# One is too few: a one-character surname such as 王 would remove a common character everywhere.
_UNSPACED_TOKEN_FLOOR = 2
# A whitespace-separated run of an unspaced name longer than this gives no parts: it bounds the
# term count (a run of n characters gives about n*n/2 parts), and no real unspaced name is longer.
_UNSPACED_RUN_LIMIT = 12
# Joined handles are built from letter runs of at least this many letters (Li Wei gives liwei).
_JOIN_RUN_FLOOR = 2
_JOIN_SEPARATORS = ("", "_", ".", "-")
# Han, Hiragana, Katakana and Hangul: scripts written with no space between words, so a name token
# holding one of their characters is matched with no word boundary.
_UNSPACED_RANGES = (
    (0x1100, 0x11FF), (0x2E80, 0x2FDF), (0x3005, 0x3007), (0x3021, 0x3029), (0x3038, 0x303B),
    (0x3040, 0x30FF), (0x3130, 0x318F), (0x31F0, 0x31FF), (0x3400, 0x4DBF), (0x4E00, 0x9FFF),
    (0xA960, 0xA97F), (0xAC00, 0xD7FF), (0xF900, 0xFAFF), (0xFF66, 0xFFDC), (0x20000, 0x323AF),
)


def _class_of(ranges) -> str:
    """A regex character-class body for (lo, hi) code-point ranges."""
    return "".join(re.escape(chr(lo)) + ("-" + re.escape(chr(hi)) if hi > lo else "")
                   for lo, hi in ranges)


# Marks that render as nothing (default-ignorable: the grapheme joiner, Khmer inherent vowels,
# Mongolian and other variation selectors). They are no word continuation, so Ana<U+034F>Lima is
# still two words, as it was before marks counted.
_IGNORABLE_MARKS = ((0x034F, 0x034F), (0x17B4, 0x17B5), (0x180B, 0x180D), (0x180F, 0x180F),
                    (0xFE00, 0xFE0F), (0xE0100, 0xE01EF))


def _mark_ranges() -> list:
    """The code points of categories Mn, Mc and Me other than _IGNORABLE_MARKS, as ranges.

    Python's re has no \\p{M}, so the boundary classes are built from this list.
    """
    ranges, start = [], None
    for cp in range(sys.maxunicode + 2):
        mark = (cp <= sys.maxunicode and unicodedata.category(chr(cp)) in ("Mn", "Mc", "Me")
                and not any(lo <= cp <= hi for lo, hi in _IGNORABLE_MARKS))
        if mark and start is None:
            start = cp
        elif not mark and start is not None:
            ranges.append((start, cp - 1))
            start = None
    return ranges


# The word boundary, built as explicit classes once at load. A "word continuation" character is a
# letter, a digit, _ or a visible combining mark (Mn, Mc, Me). For a term holding no unspaced-script
# character, an unspaced-script character is not one: a Latin name written next to Han or kana
# is a whole word (我是Lisa). A term holding one keeps every word character as a continuation.
_UNSPACED_CLASS = _class_of(_UNSPACED_RANGES)
_MARK_CLASS = _class_of(_mark_ranges())
_CONTINUATION = f"[^\\W{_UNSPACED_CLASS}]|(?![{_UNSPACED_CLASS}])[{_MARK_CLASS}]"
_CONTINUATION_UNSPACED = f"[\\w{_MARK_CLASS}]"
_LETTER = f"(?:[^\\W\\d_]|[{_MARK_CLASS}])"  # a letter or a combining mark (राहुल is one run)
_NAME_TOKEN = re.compile(f"{_LETTER}{{3,}}")
_LETTER_RUN = re.compile(f"{_LETTER}+")
_EDGE = re.compile(f"[\\w{_MARK_CLASS}]")
# A [removed] that was part of an address: [removed]@domain, or local@[removed].
_REMOVED_EMAIL = re.compile(re.escape(REMOVED) + r"@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"
                            + r"|(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@" + re.escape(REMOVED))

# Shown escaped though not of a hidden category: variation selectors (category Mn) and the Hangul
# fillers (category Lo), each of which renders as nothing.
_HIDDEN_CATEGORIES = ("Cc", "Cf", "Cs", "Zl", "Zp")
_HIDDEN_RANGES = ((0xFE00, 0xFE0F), (0xE0100, 0xE01EF))
_HIDDEN_POINTS = frozenset({0x115F, 0x1160, 0x3164, 0xFFA0})
_MARKER_RE = re.compile(r"feedback-mail: [0-9a-f]{16}\Z")
_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/(?!\.\.?\Z)[A-Za-z0-9._-]+\Z")
_LINK_RE = re.compile(r"<([^<>]*)>([^<]*)")
_REL_NEXT_RE = re.compile(r';\s*rel="?next"?(?=[\s;,]|$)')


class IntegrityError(Exception):
    """The draft is refused, or a read could not be completed. Never treated as an empty result."""


def _clean(text: str) -> str:
    """repo_watch.clean, copied: this module loads without repo_watch, as the triage module does.

    One line with no control, format, surrogate or separator characters.
    """
    out = []
    for ch in text:
        if ch in "\t\n\v\f\r\x85  ":
            out.append(" ")
        elif unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Zl", "Zp"):
            out.append(ch)
    return " ".join("".join(out).split())


# ───────────────────────────── input files ─────────────────────────────

def _unique_keys(pairs: list) -> dict:
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("a key appears twice")
    return dict(pairs)


def read_object(flag: str, path: str, keys: dict) -> dict:
    """A JSON object with exactly ``keys``, each of one of its listed types."""
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        raise IntegrityError(f"{flag} {path} cannot be read ({exc})") from exc
    if not isinstance(value, dict):
        raise IntegrityError(f"{flag} {path}: not a JSON object")
    if set(value) != set(keys):
        raise IntegrityError(f"{flag} {path}: the keys must be exactly {', '.join(sorted(keys))}")
    for key, kinds in keys.items():
        if not isinstance(value[key], kinds):
            raise IntegrityError(f"{flag} {path}: {key!r} has the wrong type")
    return value


# ───────────────────────────── the draft ─────────────────────────────

def parse_subject(subject: str) -> tuple:
    """(kind, component, repo, template); kind "unrecognised" and the rest None outside the set."""
    if subject not in SUBJECTS:
        return "unrecognised", None, None, None
    kind, component = SUBJECTS[subject]
    return (kind, component, *_ROUTES[kind])


def marker_for(message_id: str) -> str:
    return "feedback-mail: " + hashlib.sha256(message_id.encode("utf-8")).hexdigest()[:16]


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _bounded(term: str, digits: str = "") -> str:
    """The term with the one word boundary (see _CONTINUATION) on each side that ends in a word
    character or mark; ``digits`` is put between the boundary and the term on both sides.

    An uncased term that is not unspaced gets neither: it matches anywhere (see _uncased).
    """
    if _uncased(term) and not _unspaced(term):
        return re.escape(term)
    cont = _CONTINUATION_UNSPACED if _unspaced(term) else _CONTINUATION
    left = f"(?<!{cont}){digits}" if _EDGE.match(term) else ""
    right = f"{digits}(?!{cont})" if _EDGE.match(term[-1:]) else ""
    return left + re.escape(term) + right


def _term_pattern(term: str) -> str:
    """The term, as a whole word on each side where that side is a word character."""
    return _bounded(term)


def _name_pattern(name: str) -> str:
    """The full name: a plain substring, with no word boundary (names are written without spaces)."""
    return re.escape(name)


def _uncased(term: str) -> bool:
    """Holds a letter and no cased letter (Thai, Arabic, Hebrew, Devanagari ...).

    Those scripts attach words and clitics to a name (ومحمد, สมชายบอกว่า), so a word boundary would
    keep it; the boundary is for cased scripts, where Li must not match inside link.
    """
    return any(ch.isalpha() for ch in term) and all(ch.lower() == ch.upper() for ch in term)


def _unspaced(term: str) -> bool:
    """Holds a character of a script written without spaces between words (Han, kana, Hangul)."""
    return any(lo <= ord(ch) <= hi for ch in term for lo, hi in _UNSPACED_RANGES)


def _segments(run: str) -> list:
    """The run split into maximal segments of unspaced and of other characters (Lisaさん: Lisa, さん)."""
    return ["".join(seg) for _, seg in itertools.groupby(run, key=_unspaced)]


def _name_tokens(name: str) -> list:
    """Letter runs of 3+ letters, or of 2+ characters when the run holds an unspaced character.

    A run mixing an unspaced script with another also gives each other-script segment of 3+
    letters, as an ordinary Latin token (李Wei gives Wei).
    """
    tokens = []
    for run in _LETTER_RUN.findall(name):
        if _unspaced(run):
            if len(run) >= _UNSPACED_TOKEN_FLOOR:
                tokens.append(run)
            tokens.extend(seg for seg in _segments(run)
                          if not _unspaced(seg) and _NAME_TOKEN.fullmatch(seg))
        elif _NAME_TOKEN.fullmatch(run):
            tokens.append(run)
    return tokens


def _latin_pattern(term: str) -> str:
    """A term as a whole word, with any digits directly before or after it (ana_lima92, 92lima)."""
    return _bounded(term, r"\d*")


def _unspaced_parts(name: str) -> set:
    """Every 2+-character part of each 2- to 12-character unspaced segment of a whitespace run.

    Every character of a part is unspaced: a mixed run (Lisaさん) is split into segments first,
    so no Latin fragment (is, sa) becomes a no-boundary term.
    """
    parts = set()
    for run in name.split():
        for seg in _segments(run):
            if _unspaced(seg) and _UNSPACED_TOKEN_FLOOR <= len(seg) <= _UNSPACED_RUN_LIMIT:
                parts.update(seg[i:j] for i in range(len(seg))
                             for j in range(i + _UNSPACED_TOKEN_FLOOR, len(seg) + 1))
    return parts


def _join_runs(text: str) -> list:
    """The letter runs of 2+ letters: what _joins joins, and what MAX_JOIN_RUNS counts."""
    return [run for run in _LETTER_RUN.findall(text) if len(run) >= _JOIN_RUN_FLOOR]


def _joins(name: str) -> set:
    """Consecutive letter runs of 2+ letters, two or more at a time, joined in either order."""
    runs = _join_runs(name)
    joined = set()
    for i in range(len(runs)):
        for j in range(i + 2, len(runs) + 1):
            for seq in (runs[i:j], runs[i:j][::-1]):
                joined.update(sep.join(seq) for sep in _JOIN_SEPARATORS)
    return joined


def _local_pieces(local: str) -> set:
    """Pieces of 3+ characters of the local part split on ._-+, and their letter pieces of 3+."""
    pieces = set()
    for part in re.split(r"[._+-]", local):
        if len(part) >= 3:
            pieces.add(part)
        pieces.update(re.findall(r"\D{3,}", part))  # split at every letter/digit change
    return pieces


def _one_character(name: str) -> bool:
    """A single letter or digit: as a term it would remove that character everywhere."""
    return len(name) == 1 and name.isalnum()


def _check_sender(from_name: str, from_address: str) -> None:
    """Refuse a name or address whose redaction terms would cost more than the bound.

    Runs before any term or pattern is built. The message names the field and the limit, never
    the text.
    """
    if len(from_name) > NAME_LIMIT:
        raise IntegrityError(f"the redact file's from_name is {len(from_name)} characters, "
                             f"over the limit of {NAME_LIMIT}")
    if len(from_address) > ADDRESS_LIMIT:
        raise IntegrityError(f"the redact file's from_address is {len(from_address)} characters, "
                             f"over the limit of {ADDRESS_LIMIT}")
    runs = len(_join_runs(_nfc(from_name)))
    if runs > MAX_JOIN_RUNS:
        raise IntegrityError(f"the redact file's from_name has {runs} letter runs, "
                             f"over the limit of {MAX_JOIN_RUNS}")
    runs = len(_join_runs(_nfc(from_address).rpartition("@")[0]))
    if runs > MAX_JOIN_RUNS:
        raise IntegrityError(f"the redact file's from_address has {runs} letter runs in its local "
                             f"part, over the limit of {MAX_JOIN_RUNS}")


def _redaction_re(from_name: str, from_address: str):
    """One pattern for every redaction term, longest first; None when there is no term."""
    from_name, from_address = _nfc(from_name), _nfc(from_address)
    local = from_address.rpartition("@")[0]
    patterns = {from_address: _term_pattern(from_address)}
    if len(local) >= 3:
        patterns[local] = _term_pattern(local)
    latin = _local_pieces(local) | _joins(from_name) | _joins(local)  # ana.lima@ gives ana_lima
    for term in latin:
        patterns[term] = _term_pattern(term) if _unspaced(term) else _latin_pattern(term)
    for token in _name_tokens(from_name):
        patterns[token] = re.escape(token) if _unspaced(token) else _latin_pattern(token)
    for part in _unspaced_parts(from_name):  # 山田太郎 gives 山田, 太郎, 田太, ...
        patterns[part] = re.escape(part)
    patterns.pop("", None)
    compact = "".join(from_name.split())
    if _unspaced(from_name) and not _one_character(compact):  # 山田 太郎 written as 山田太郎
        patterns[compact] = _name_pattern(compact)
    if from_name.strip() and not _one_character(from_name.strip()):
        # Unspaced: matched anywhere. Otherwise bounded like a Latin term, so Li or Eve never
        # matches inside link or every.
        patterns[from_name] = (_name_pattern(from_name) if _unspaced(from_name)
                               else _latin_pattern(from_name))
    if not patterns:
        return None
    ordered = sorted(patterns, key=lambda t: (-len(t), t))  # longest first: the address before its parts
    return re.compile("|".join(patterns[t] for t in ordered), re.IGNORECASE)


def strip(lines: list, from_name: str, from_address: str) -> list:
    """Drop structural lines and redact the sender in place.

    ``lines`` is a list of (line number, text); the kept lines are returned with their numbers.
    """
    pattern = _redaction_re(from_name, from_address)
    kept = []
    for number, text in lines:
        if any(rx.search(text) for rx in _STRUCTURAL):
            continue
        kept.append((number, pattern.sub(REMOVED, text) if pattern else text))
    return kept


def _is_hidden(ch: str) -> bool:
    if ch in "\n\t":
        return False
    cp = ord(ch)
    return (unicodedata.category(ch) in _HIDDEN_CATEGORIES or cp in _HIDDEN_POINTS
            or any(lo <= cp <= hi for lo, hi in _HIDDEN_RANGES))


def _escape_hidden(text: str) -> str:
    return "".join(f"\\u{{{ord(ch):04X}}}" if _is_hidden(ch) else ch for ch in text)


def _phones(text: str) -> int:
    return sum(len(re.sub(r"\D", "", m.group())) >= 7 for m in _PHONE.finditer(text))


def build_draft(mail: dict, redact: dict) -> dict:
    """The whole draft, or IntegrityError. Nothing is written here."""
    if not mail["message_id"]:
        raise IntegrityError("the mail has an empty message_id")
    if not redact["from_address"]:
        raise IntegrityError("the redact file has an empty from_address")
    _check_sender(redact["from_name"], redact["from_address"])
    text = mail["text_plain"]
    if text is None:
        raise IntegrityError("the mail has no plain text (decline an HTML-only mail by hand)")
    if "\x00" in text:
        raise IntegrityError("the mail's text contains a NUL character")
    text = _nfc(text.replace("\r\n", "\n").replace("\r", "\n"))
    if len(text) > BODY_LIMIT:  # before stripping: the text is the sender's, of any size
        raise IntegrityError(f"the mail's text is {len(text)} characters, "
                             f"over the limit of {BODY_LIMIT}")
    numbered =list(enumerate(text.split("\n"), start=1))
    kept = strip(numbered, redact["from_name"], redact["from_address"])
    if not "\n".join(line for _, line in kept).strip():
        raise IntegrityError("no plain text is left after stripping")

    original = dict(numbered)
    kept_numbers = {number for number, _ in kept}
    dropped = [number for number, _ in numbered if number not in kept_numbers]
    redactions, flags, fenced = [], [], []
    for number, line in kept:
        count = line.count(REMOVED) - original[number].count(REMOVED)
        if count > 0:
            redactions.append({"line": number, "count": count})
        emails = len(_EMAIL.findall(line)) + len(_REMOVED_EMAIL.findall(line))
        flags += [{"line": number, "kind": "email"}] * emails
        flags += [{"line": number, "kind": "phone"}] * _phones(line)
        flags += [{"line": number, "kind": "hidden"}] * sum(map(_is_hidden, line))
        fenced.append(_escape_hidden(line))

    inner = "\n".join(fenced)
    longest = max((len(run) for run in re.findall(r"`+", inner)), default=0)
    fence = "`" * max(3, longest + 1)
    kind, component, repo, template = parse_subject(mail["subject"])
    marker = marker_for(mail["message_id"])
    body = "\n".join([marker, SENTENCE, "", fence, inner, fence])
    if len(body) > BODY_LIMIT:
        raise IntegrityError(f"the body is {len(body)} characters, over the limit of {BODY_LIMIT}")
    title = ("Feedback by email: unrecognised subject" if component is None
             else f"Feedback by email: {kind} ({component})")
    return {"kind": kind, "component": component, "repo": repo, "template": template,
            "title": title, "body": body, "marker": marker, "dropped_lines": dropped,
            "redactions": redactions, "flags": flags}


def _write_atomic(path: str, text: str) -> None:
    # The draft holds a reader's words before they are posted: 0600, like repo_watch's own files.
    target = Path(path)
    try:
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except OSError as exc:
        raise IntegrityError(f"cannot write {path} ({exc})") from exc


def draft_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="repo_watch.py feedback-draft",
        description="Turn one saved feedback mail into an issue draft for a hand read before posting. "
                    "It removes the sender's own name and address within its documented limits and "
                    "flags other contact-shaped text; it removes nothing else personal, so the hand "
                    "read decides what is posted. Reads the two input files and writes only --out; "
                    "no network.")
    parser.add_argument("--mail", required=True,
                        help='JSON file {"subject", "message_id", "text_plain"}')
    parser.add_argument("--redact", required=True,
                        help='JSON file {"from_name", "from_address"}: the sender, removed from the text '
                             'within the documented limits')
    parser.add_argument("--out", required=True, help="file the draft is written to (JSON, mode 0600)")
    args = parser.parse_args(argv)
    try:
        mail = read_object("--mail", args.mail, MAIL_KEYS)
        redact = read_object("--redact", args.redact, REDACT_KEYS)
        draft = build_draft(mail, redact)
        _write_atomic(args.out, json.dumps(draft, indent=2) + "\n")
    except IntegrityError as exc:
        print(f"ERROR: {_clean(str(exc))}", file=sys.stderr)
        return 3
    print(f"draft written: kind {draft['kind']}, repo {draft['repo'] or 'none'}, "
          f"dropped lines {len(draft['dropped_lines'])}, "
          f"redactions {sum(r['count'] for r in draft['redactions'])}, flags {len(draft['flags'])}")
    return 0


# ───────────────────────────── feedback-seen: the one network seam ─────────────────────────────

def _gh(argv: list[str]) -> str:
    """Run ``gh <argv>`` and return its standard output."""
    what = " ".join(argv[:4])
    try:
        proc = subprocess.run(["gh", *argv], capture_output=True, text=True, encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise IntegrityError(f"{what}: gh could not be run ({exc})") from exc
    if proc.returncode != 0:
        raise IntegrityError(f"{what}: gh exited {proc.returncode}: {(proc.stderr or '')[:200]}")
    return proc.stdout


def _get_argv(path: str, params: dict) -> list[str]:
    argv = ["api", "-X", "GET", path, "-i"]
    for key, value in params.items():
        argv += ["-f", f"{key}={value}"]
    return argv


def _with_headers(what: str, text: str) -> tuple[list, str]:
    parts = re.split(r"\r?\n\r?\n", text, maxsplit=1)
    if len(parts) != 2 or not parts[0].startswith("HTTP/"):
        raise IntegrityError(f"{what}: the response has no HTTP headers")
    lines = (line.partition(":") for line in parts[0].splitlines()[1:])
    return [(name.strip().lower(), value.strip()) for name, colon, value in lines if colon], parts[1]


def _next_url(what: str, headers: list) -> str | None:
    links = [value for key, value in headers if key == "link"]
    if not links:
        return None
    value = ", ".join(links)
    entries = _LINK_RE.findall(value)
    if not value.startswith("<") or not entries:
        raise IntegrityError(f"{what}: the Link header cannot be read")
    following = {url for url, params in entries if _REL_NEXT_RE.search(params)}
    if len(following) > 1:
        raise IntegrityError(f"{what}: the Link header names two next pages")
    if not following:
        return None
    url = following.pop()
    if not url.startswith(API_PREFIX):
        raise IntegrityError(f"{what}: the next link points away from the GitHub API: {url[:200]}")
    return url


def _rest_pass(path: str, params: dict) -> tuple[list, int]:
    argv = _get_argv(path, {**params, "per_page": PAGE_SIZE})
    items: list = []
    followed: set = set()
    pages = 0
    while True:
        headers, body = _with_headers(path, _gh(argv))
        try:
            value = json.loads(body)
        except (ValueError, RecursionError) as exc:
            raise IntegrityError(f"{path}: output was not JSON ({exc})") from exc
        if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
            raise IntegrityError(f"{path}: expected a list of objects")
        items.extend(value)
        pages += 1
        url = _next_url(path, headers)
        if url is None:
            return items, pages
        if url in followed:
            raise IntegrityError(f"{path}: the next link repeats: {url[:200]}")
        followed.add(url)
        argv = _get_argv(url, {})


# _rest_pass and _rest_all are a copy of repo_watch's pager, so this module loads on its own. The
# copy drops repo_watch's retry after HTTP 500, 502, 503 or 504, deliberately: here a server error
# ends in exit 3, never in "not seen". A follow-up (issue 5051) will share one pager between the two.
def _rest_all(path: str, params: dict) -> list:
    """Every item of a list endpoint; a list of more than one page is read twice (see repo_watch)."""
    items, pages = _rest_pass(path, params)
    if pages > 1:
        items += _rest_pass(path, params)[0]
    return items


def find_seen(repo: str, marker: str) -> list[int]:
    """Numbers of the repository's issues (all states) whose body's first line is the marker."""
    path = f"repos/{repo}/issues"
    found = set()
    for item in _rest_all(path, {"state": "all"}):
        number, body = item.get("number"), item.get("body", "")
        if not isinstance(number, int) or isinstance(number, bool) or not isinstance(body, (str, type(None))):
            raise IntegrityError(f"{path}: an item has no usable number or body")
        if body and marker in body and re.split(r"\r\n|\n|\r", body, maxsplit=1)[0] == marker:
            found.add(number)
    return sorted(found)


def _marker_arg(value: str) -> str:
    if not _MARKER_RE.match(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not 'feedback-mail: ' and 16 lowercase hex")
    return value


def seen_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="repo_watch.py feedback-seen",
        description="Read-only: is there an issue (any state) whose body's first line is this marker?")
    parser.add_argument("--repo", required=True, help="OWNER/NAME")
    parser.add_argument("--marker", required=True, type=_marker_arg,
                        help="'feedback-mail: ' and 16 lowercase hex characters")
    args = parser.parse_args(argv)
    if not _REPO_RE.match(args.repo):
        parser.error(f"--repo: {args.repo!r} is not owner/name")
    try:
        numbers = find_seen(args.repo, args.marker)
    except IntegrityError as exc:
        print(f"ERROR: {_clean(str(exc))}", file=sys.stderr)
        return 3
    print("\n".join(f"seen #{n}" for n in numbers) if numbers else "not seen")
    return 0
