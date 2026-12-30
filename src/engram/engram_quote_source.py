"""engram_quote_source: what counts as a source in a session transcript (#5171).

A quote written into an observation must stand in something the agent was TOLD
or SAID as text; not in something the agent typed into a tool. This module is
the one place that knows that rule. Everybody who asks "is this quote in that
transcript" asks `find_quote` (or feeds a `QuoteScan`): the write-time check,
`engram_requote` and the `verify_quote.py` tool.

Standard library only. No engram_core, no store, no config: the tool runs from
a plain `python3`, from a checkout or from the installed plugin tree.

What is read (a "text" is one string, or one text block; texts are never
joined, and a quote never matches across two texts):

  * the text of a user or assistant message (not a compaction summary,
    which the model wrote itself: `isCompactSummary`)
  * the text blocks of a `tool_result`
  * an `attachment` of type `queued_command`: its `prompt`
  * an `attachment` of type `hook_additional_context`: its `content`, unless
    `hookEvent` is `PreToolUse` (that text is built from the pending call)

Nothing else is a source: not any `tool_use` input in any copy, not
`wireToolInputs`, `call-started`, `api-request-*`, `toolUseResult`, thinking
blocks, nor any record type or field that is not named above, known or new.

One more rule (the echo rule): a `tool_result` does not count for a quote that
the input of its own `tool_use` already holds. The two are paired by the
`tool_use_id`. A result whose call is not in the file is read.
"""

from __future__ import annotations

import json
import os
import re
from typing import Iterator, List, NamedTuple, Optional, Tuple

# The three matching helpers below moved here from engram_observation.py
# unchanged; engram_observation imports the names back.


def _normalize_for_equivalence(text: str) -> str:
    """Normalize text for equivalence-class quote matching (#1287).

    Applied SYMMETRICALLY to both the quote and the source, so it can only
    forgive presentational differences — never let a paraphrase pass, since
    differing words survive normalization. Folds: Unicode NFC; curly→straight
    quotes; em/en/figure-dash→hyphen; non-breaking & thin unicode spaces→space;
    zero-width space→removed; all whitespace runs (incl. newlines/tabs)→single
    space; strips ends.

    NOTE: deliberately does NOT support elision/ellipsis skipping — see #1287.
    """
    import unicodedata
    import re
    t = unicodedata.normalize("NFC", text)
    # Curly / typographic quotes → ASCII
    t = t.translate({
        0x2018: 0x27, 0x2019: 0x27, 0x201A: 0x27, 0x201B: 0x27,  # ' ' ‚ ‛ -> '
        0x2032: 0x27,                                              # prime ′ -> '
        0x201C: 0x22, 0x201D: 0x22, 0x201E: 0x22, 0x201F: 0x22,  # " " „ ‟ -> "
        0x2033: 0x22,                                              # double prime ″ -> "
    })
    # Dashes → hyphen-minus
    t = t.translate({0x2012: 0x2D, 0x2013: 0x2D, 0x2014: 0x2D, 0x2015: 0x2D})
    # Non-breaking / specialty spaces → regular space; zero-width → removed
    t = (t.replace(" ", " ")   # NO-BREAK SPACE
          .replace(" ", " ")   # NARROW NO-BREAK SPACE
          .replace(" ", " ")   # THIN SPACE
          .replace(" ", " ")   # FIGURE SPACE
          .replace("​", ""))   # ZERO WIDTH SPACE
    # Collapse all whitespace runs (incl. newlines, tabs) to a single space; strip
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _escape_for_source(text: str, file_path: str) -> str:
    """Escape text to match how it appears in a source file's raw content.

    Different file formats encode special characters differently.
    This function transforms human-readable text into the escaped form
    that would appear in the raw file, enabling direct substring search
    without parsing the entire file.

    Uses ensure_ascii=False so non-ASCII characters (em dashes, accented
    letters, CJK, etc.) are preserved as UTF-8 — matching modern JSON
    writers. The verify function tries the ASCII-escaped form as a fallback.
    """
    if file_path.endswith((".jsonl", ".json")):
        # JSON escaping: quotes become \", newlines become \\n, etc.
        # json.dumps wraps in quotes — strip them to get the inner escaped form.
        # ensure_ascii=False preserves Unicode chars as literal UTF-8.
        return json.dumps(text, ensure_ascii=False)[1:-1]
    # Future: XML/HTML escaping, etc.
    return text  # Plain text, markdown, code — no escaping needed


def _decode_from_source(text: str, file_path: str) -> str:
    """Decode escaped text from a source file back to human-readable form.

    Reverse of _escape_for_source: takes a substring extracted from a raw
    file and decodes format-specific escaping back to plain text.

    Uses regex instead of json.loads because the input is a partial fragment
    (not a valid JSON string) — it may contain structural characters like
    "},{"uuid": that would cause json.loads to fail.
    """
    if file_path.endswith((".jsonl", ".json")):
        import re
        _JSON_UNESC = {
            '"': '"', '\\': '\\', '/': '/', 'n': '\n',
            'r': '\r', 't': '\t', 'b': '\b', 'f': '\f',
        }
        return re.sub(
            r'\\(.)',
            lambda m: _JSON_UNESC.get(m.group(1), '\\' + m.group(1)),
            text,
        )
    return text


# ---------------------------------------------------------------------------
# Reading rows
# ---------------------------------------------------------------------------

_TRANSCRIPT_SUFFIX = ".jsonl"
# A hook note for this event is built from the input of the pending call, so
# it can repeat what the agent typed: it is not read.
_HOOK_EVENT_NOT_READ = "PreToolUse"


class SourceText(NamedTuple):
    """One text of a transcript that counts as a source."""
    kind: str                 # "user", "assistant", "tool_result", "queued_command", "hook"
    text: str
    call_id: Optional[str]    # the tool_use_id a tool_result answers; None for any other kind


def iter_raw_rows(path: str) -> Iterator[bytes]:
    """The rows of a file, one at a time, as bytes (split at b"\\n" only).
    Nothing but the current row is held in memory: a transcript can be over a
    gigabyte. OSError reaches the caller."""
    with open(path, "rb") as fh:
        for raw in fh:
            yield raw


def parse_row(raw) -> Optional[dict]:
    """The row as a dict, or None when it is not one: a cut row (the last row
    of a transcript still being written), a blank line, or valid JSON that is
    not an object. The caller goes on to the next row."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    raw = raw.strip()
    if not raw:
        return None
    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def _is_message_row(obj) -> bool:
    return (isinstance(obj, dict) and obj.get("type") in ("user", "assistant")
            and isinstance(obj.get("message"), dict))


def is_transcript(source) -> bool:
    """Decision 5 of #5171: a `.jsonl` file is a session transcript when at
    least one row is an object with `type` `user` or `assistant` and a
    `message` object. Any other `.jsonl`, and every other file, keeps the
    plain check.

    `source` is a path, or an iterable of parsed rows. For a path the file is
    read row by row and the read stops at the first row that qualifies. A file
    that cannot be read is not a transcript here (the caller meets the same
    error on its own read).
    """
    if isinstance(source, (str, os.PathLike)):
        path = os.fspath(source)
        if not path.endswith(_TRANSCRIPT_SUFFIX):
            return False
        try:
            for raw in iter_raw_rows(path):
                # Only a row that names a message and one of the two roles can
                # qualify, and a JSON writer does not escape these letters.
                if (b'"message"' in raw
                        and (b'"user"' in raw or b'"assistant"' in raw)
                        and _is_message_row(parse_row(raw))):
                    return True
        except OSError:
            return False
        return False
    return any(_is_message_row(obj) for obj in source)


def _text_blocks(content) -> Iterator[str]:
    """The text of each `text` block of a content list (nothing else)."""
    if isinstance(content, list):
        for block in content:
            if (isinstance(block, dict) and block.get("type") == "text"
                    and isinstance(block.get("text"), str)):
                yield block["text"]


def row_texts(obj) -> Iterator[SourceText]:
    """The texts of ONE parsed row that count as a source, before the echo rule
    (that one needs the quote and the rows before this one: see QuoteScan).

    The one reader. A row that is not an object, or of a record type that is not
    named here, yields nothing, and so does a field that is not named here.
    """
    if not isinstance(obj, dict):
        return
    rtype = obj.get("type")
    if rtype in ("user", "assistant"):
        # A compaction summary is written by the model; it repeats what the
        # model typed into tools. Not a source.
        if obj.get("isCompactSummary") is True:
            return
        msg = obj.get("message")
        if not isinstance(msg, dict):
            return
        content = msg.get("content")
        if isinstance(content, str):
            yield SourceText(rtype, content, None)
            return
        if not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" and isinstance(block.get("text"), str):
                yield SourceText(rtype, block["text"], None)
            elif btype == "tool_result":
                cid = block.get("tool_use_id")
                cid = cid if isinstance(cid, str) else None
                inner = block.get("content")
                if isinstance(inner, str):
                    yield SourceText("tool_result", inner, cid)
                else:
                    for text in _text_blocks(inner):
                        yield SourceText("tool_result", text, cid)
        return
    if rtype == "attachment":
        att = obj.get("attachment")
        if not isinstance(att, dict):
            return
        atype = att.get("type")
        if atype == "queued_command":
            prompt = att.get("prompt")
            if isinstance(prompt, str):
                yield SourceText("queued_command", prompt, None)
            elif isinstance(prompt, list):
                for item in prompt:
                    if isinstance(item, str):
                        yield SourceText("queued_command", item, None)
                    elif (isinstance(item, dict) and item.get("type") in (None, "text")
                          and isinstance(item.get("text"), str)):
                        yield SourceText("queued_command", item["text"], None)
        elif atype == "hook_additional_context":
            if att.get("hookEvent") == _HOOK_EVENT_NOT_READ:
                return
            content = att.get("content")
            if isinstance(content, str):
                yield SourceText("hook", content, None)
            elif isinstance(content, list):
                for item in content:
                    if isinstance(item, str):
                        yield SourceText("hook", item, None)


def row_calls(obj) -> Iterator[Tuple[str, object]]:
    """(tool_use id, input) for each `tool_use` block of one parsed row. Two
    rows can hold the same id (a streamed message is written more than once):
    the caller keeps every one."""
    if not _is_message_row(obj):
        return
    content = obj["message"].get("content")
    if isinstance(content, list):
        for block in content:
            if (isinstance(block, dict) and block.get("type") == "tool_use"
                    and isinstance(block.get("id"), str)):
                yield block["id"], block.get("input")


def _walk_strings(value) -> Iterator[str]:
    """Every string in a JSON value, keys included, at any depth."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

# ASCII letters and digits except k and K: the Unicode KELVIN SIGN (U+212A)
# becomes an ASCII K under the NFC step of the normalization, the one
# non-ASCII character that turns into an ASCII letter or digit (checked over
# all code points). Used by the quick no in _Quote.cannot_hold_raw.
_PREFILTER_RUN_RE = re.compile(r"[A-HJ-Za-hj-z0-9]+")
_PREFILTER_MIN_RUN = 4
_RAW_ZERO_WIDTH_MARKS = (b"u200", b"\xe2\x80\x8b")  # `\u200b` in any case, or the character itself


class _Quote:
    """A quote and the forms it is matched in. One text matches when, by the
    steps of the plain verbatim check (read on the decoded text, because the
    transcript row is parsed):

      1. exact: the quote is a substring. This also covers a transcript written
         with ensure_ascii=True, because parsing undoes that escaping.
      2. normalized: the equivalence normalization (curly quotes, dashes,
         spaces, whitespace runs, NFC) of the quote is a substring of the
         normalized text.

    A `tool_result` gets one more level (decision 1 of #5171, and the echo
    rule, which uses the same steps on the call's input): a tool that printed
    JSON shows the text escaped once more, and the quote is the readable form.
    There the text is also read with that escaping undone, and the ASCII-escaped
    form of the quote is looked for in the text as it stands.
    """

    def __init__(self, quote: str) -> None:
        self.quote = quote
        self.ascii_form = json.dumps(quote, ensure_ascii=True)[1:-1]
        self.norm = _normalize_for_equivalence(quote)
        runs = _PREFILTER_RUN_RE.findall(self.norm)
        longest = max(runs, key=len) if runs else ""
        self.run = longest.encode("ascii") if len(longest) >= _PREFILTER_MIN_RUN else None

    def cannot_hold_raw(self, raw: bytes) -> bool:
        """A quick NO on the raw bytes of one row: True only when NO string of
        the row can match under any step above, so the row need not be parsed.
        It is allowed because it cannot be wrong for a step:
          * every step needs the longest run `R` of ASCII letters and digits of
            the normalized quote (without k and K) to stand, in one piece, in
            the normalized text or, for the extra level, in the text or its
            unescaped form;
          * normalization changes no such character into another and creates
            none, except KELVIN SIGN (left out of the run's alphabet) and it
            only REMOVES the zero-width space, which is why a row that
            holds a zero-width space in either form (the character, or `u200`
            from `\\u200b`) is never refused here;
          * unescaping only drops a backslash and turns `\\n`-like pairs into
            a control character, never joins or creates letters;
          * JSON writers do not escape ASCII letters and digits, so `R` stands
            in the row's bytes exactly when it stands in the decoded string.
        A quote with no such run of at least 4 characters is never refused here.
        """
        if self.run is None or self.run in raw:
            return False
        return not any(mark in raw for mark in _RAW_ZERO_WIDTH_MARKS)

    def holds(self, text: str, extra_level: bool = False) -> Optional[Tuple[str, int]]:
        """(the text form that matched, index of the quote in it or -1), or None."""
        if not self.norm:
            return None  # a blank quote is never in a transcript
        at = text.find(self.quote)
        if at >= 0:
            return text, at
        forms = [text]
        if extra_level:
            unescaped = _decode_from_source(text, "x.jsonl")
            if unescaped != text:
                at = unescaped.find(self.quote)
                if at >= 0:
                    return unescaped, at
                forms.append(unescaped)
            if self.ascii_form != self.quote and self.ascii_form in text:
                return text, text.find(self.ascii_form)
        for form in forms:
            if self.norm in _normalize_for_equivalence(form):
                return form, -1
        return None

    def anywhere(self, obj, tested=()) -> bool:
        """True when ANY string of a parsed row, key or value, at any depth,
        matches (with the extra level). This decides "stands only outside the
        read texts"; it says nothing about a source. `tested` holds the ids of
        strings of this row that were already tried WITH the extra level and did
        not match (the same objects, so identity is enough): they are not tried
        twice, which halves the work on a large transcript."""
        return any(self.holds(s, extra_level=True) for s in _walk_strings(obj)
                   if id(s) not in tested)

    def anywhere_raw(self, raw: bytes) -> bool:
        """The same for a row that cannot be parsed (a cut last row): the quote
        as it would be written in a JSON string, by the exact and the ASCII form."""
        text = raw.decode("utf-8", errors="replace")
        return (_escape_for_source(self.quote, "x.jsonl") in text
                or self.ascii_form in text)


class Hit(NamedTuple):
    """A text of the transcript that holds the quote and counts."""
    kind: str
    text: str     # the form of the text that matched
    at: int       # index of the quote in `text`, or -1 when only the normalized form matched
    row: int      # 0-based index of the row (set by find_quote; QuoteScan.feed leaves -1)


class QuoteScan:
    """Feeds rows, in file order, to the one reader and the echo rule, for ONE
    quote.

    The echo rule needs the call a result answers, and that call stands in an
    EARLIER row than the result. The scan therefore remembers, from the rows it
    was fed so far, the id of every `tool_use` whose input holds the quote (any
    string of the input, same steps incl. the extra level); a `tool_result` for
    such an id is skipped. A result whose call has not been fed (it is not in the
    file) is read. So: feed EVERY row, in file order (a caller that skips rows
    may only skip rows that cannot hold the quote, see `cannot_hold_raw`), and
    never feed the same scan from two files.

    Memory: one set of ids, not the inputs.
    """

    def __init__(self, quote: str) -> None:
        self.q = _Quote(quote)
        self.echo_ids: set = set()
        self.outside = False   # True once a string outside the read texts held the quote

    def feed(self, obj) -> Optional[Hit]:
        """The first read text of this row that holds the quote and is not an
        echo, or None. Looks at every text of the row until one counts."""
        if not isinstance(obj, dict):
            return None
        tested: set = set()   # ids of strings of this row tried with the extra level, no match
        for call_id, call_input in row_calls(obj):
            if call_id in self.echo_ids:
                continue
            for s in _walk_strings(call_input):
                if self.q.holds(s, extra_level=True):
                    self.echo_ids.add(call_id)
                    break
                tested.add(id(s))
        for src in row_texts(obj):
            if src.kind == "tool_result" and src.call_id in self.echo_ids:
                continue
            extra = src.kind == "tool_result"
            found = self.q.holds(src.text, extra_level=extra)
            if found:
                return Hit(src.kind, found[0], found[1], -1)
            if extra:
                tested.add(id(src.text))
        if not self.outside and self.q.anywhere(obj, tested):
            self.outside = True
        return None

    def feed_line(self, raw) -> Optional[Hit]:
        """feed() for one raw row (bytes or str), with the quick no and the
        parse. A row that cannot be parsed holds nothing that is read."""
        if isinstance(raw, str):
            raw = raw.encode("utf-8", errors="replace")
        if self.q.cannot_hold_raw(raw):
            return None
        obj = parse_row(raw)
        if obj is None:
            if not self.outside and self.q.anywhere_raw(raw):
                self.outside = True
            return None
        return self.feed(obj)


# ---------------------------------------------------------------------------
# The answer
# ---------------------------------------------------------------------------

FOUND = "found"
OUTSIDE = "outside"
NOT_FOUND = "not_found"


class Verdict(NamedTuple):
    status: str                 # FOUND, OUTSIDE (found only outside the read texts) or NOT_FOUND
    hit: Optional[Hit]          # the text that counted (FOUND only)
    near: List[dict]            # near matches from the read texts (NOT_FOUND only)


def find_quote(path: str, quote: str) -> Verdict:
    """The one answer for a transcript file: is the quote in a text that counts?

    FOUND: it stands in a read text that is not an echo. OUTSIDE: it stands
    somewhere in the file, but in no text that counts (a tool input, a copy of
    one, a compaction summary, a thinking block, a record that is not a source,
    an echo, a cut row). NOT_FOUND: it stands nowhere; `near` holds the nearest
    word runs, cut from the texts that are read and from nowhere else.

    The file is read row by row. The file is never searched as a whole, not even
    for a quick yes. A row is not parsed only when `cannot_hold_raw` says no.
    OSError reaches the caller.
    """
    scan = QuoteScan(quote)
    for idx, raw in enumerate(iter_raw_rows(path)):
        hit = scan.feed_line(raw)
        if hit is not None:
            return Verdict(FOUND, hit._replace(row=idx), [])
    if scan.outside:
        return Verdict(OUTSIDE, None, [])
    return Verdict(NOT_FOUND, None, near_matches(path, quote, scan.echo_ids))


def near_matches(path: str, quote: str, echo_ids=frozenset(),
                 max_matches: int = 3, context_chars: int = 150) -> List[dict]:
    """Word runs of the quote found in the read texts, with some context.

    Like the plain check's near matches (the longest run of consecutive words
    that stands in the source, at least 15 characters; up to `max_matches` of that
    length) but over the texts that count: one text at a time, never the raw
    file, and never a tool result that answers a call whose input holds the
    quote (`echo_ids`). A near match therefore cannot show the agent's own call
    or a compaction summary back to it.
    """
    words = quote.split()
    if not words:
        return []
    best_len = 0
    matches: List[dict] = []
    for raw in iter_raw_rows(path):
        obj = parse_row(raw)
        if obj is None:
            continue
        for src in row_texts(obj):
            if src.kind == "tool_result" and src.call_id in echo_ids:
                continue
            text = src.text
            if not any(w in text for w in words):
                continue
            found_here: List[dict] = []
            for length in range(len(words), max(best_len, 1) - 1, -1):
                for start in range(len(words) - length + 1):
                    fragment = " ".join(words[start:start + length])
                    idx = text.find(fragment)
                    if idx != -1 and len(fragment) >= 15:
                        found_here.append({
                            "matched_words": length,
                            "total_words": len(words),
                            "context": _context(text, idx, len(fragment), context_chars),
                        })
                        if len(found_here) >= max_matches:
                            break
                if found_here:
                    break
            if not found_here:
                continue
            length = found_here[0]["matched_words"]
            if length > best_len:
                best_len = length
                matches = []
            if length == best_len:
                matches.extend(found_here[: max_matches - len(matches)])
    return matches[:max_matches]


def _context(text: str, idx: int, length: int, context_chars: int) -> str:
    """The text around a match, trimmed to word boundaries (as the plain check does)."""
    ctx_start = max(0, idx - context_chars)
    ctx_end = min(len(text), idx + length + context_chars)
    ctx = text[ctx_start:ctx_end]
    if ctx_start > 0:
        space = ctx.find(" ")
        if space != -1 and space < context_chars:
            ctx = ctx[space + 1:]
    if ctx_end < len(text):
        space = ctx.rfind(" ")
        if space != -1 and space > len(ctx) - context_chars:
            ctx = ctx[:space]
    return ctx
