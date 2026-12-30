"""A damaged transcript line does not end a Stop hook (#5457).

Contract, for engram-utility-credit-mention-stop.py and engram-deference-detector-stop.py, which both
read a line through _stophooklib.py (transcript_message, block_text):

* whatever one line holds, the hook ends with 0 and prints nothing, on stdout and on stderr;
* the good lines before and after the damaged one are still used, and so is what is readable in a line
  whose damage is one byte or one text block;
* the turn boundary of the utility hook still holds.

Each case runs the real hook in a subprocess with a temporary HOME and ENGRAM_HOME, and looks at what
the hook leaves behind: the utility scores, or the pending deference note.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parent.parent / "src" / "engram" / "hooks" / "claude"
UTILITY = HOOKS / "engram-utility-credit-mention-stop.py"
DEFERENCE = HOOKS / "engram-deference-detector-stop.py"
SID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
ASK = "Should I proceed?"


def _line(kind, content):
    return json.dumps({"type": kind, "message": {"role": kind, "content": content}}).encode()


def _text(text):
    return {"type": "text", "text": text}


# Lines with nothing left to use.
LOST = {
    "a number": b"5",
    "a list": b"[1, 2]",
    "a string": b'"assistant"',
    "null": b"null",
    "cut in half": b'{"type": "assistant", "message": {"content": "ob_0',
    "message is a number": b'{"type": "assistant", "message": 5}',
    "message is a string": b'{"type": "assistant", "message": "ob_0003"}',
    "message is a list": b'{"type": "assistant", "message": [1]}',
    "user message is a number": b'{"type": "user", "message": 5}',
    "content is a number": b'{"type": "assistant", "message": {"content": 5}}',
    "content is an object": b'{"type": "assistant", "message": {"content": {"text": "ob_0003"}}}',
    "content is true": b'{"type": "assistant", "message": {"content": true}}',
    "nested too deeply": b'{"type": "assistant", "message": {"content": ' + b"[" * 200_000 + b"]" * 200_000 + b"}}",
    "only bad bytes": b"\xff\xfe\x80",
}


def _partly(text):
    """Lines that are damaged and still hold `text`."""
    return {
        "a byte that is not UTF-8": _line("assistant", [_text("caf@ " + text)]).replace(b"@", b"\xe9"),
        "a text that is a number": _line("assistant", [{"type": "text", "text": 5}, _text(text)]),
        "a text that is a list": _line("assistant", [{"type": "text", "text": [1]}, _text(text)]),
        "a block that is a number": _line("assistant", [5, _text(text)]),
    }


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home" / ".engram"
    h.mkdir(parents=True)
    return h


def _run(hook, home, lines):
    transcript = home.parent / "transcript.jsonl"
    transcript.write_bytes(b"\n".join(lines) + b"\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ENGRAM_", "CLAUDE_"))}
    env.update(HOME=str(home.parent), ENGRAM_HOME=str(home), ENGRAM_NO_EMBEDDINGS="1")
    r = subprocess.run([sys.executable, str(hook)], env=env, capture_output=True, text=True, timeout=60,
                       input=json.dumps({"session_id": SID, "transcript_path": str(transcript)}))
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "")


def _credited(home, lines):
    ids = ["ob_0001", "ob_0002", "ob_0003", "ob_0009"]
    db = home / "knowledge.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, utility_score REAL)")
        conn.executemany("INSERT INTO nodes VALUES (?, 0.0)", [(i,) for i in ids])
    conn.close()
    _run(UTILITY, home, lines)
    conn = sqlite3.connect(db)
    got = {i for i, score in conn.execute("SELECT id, utility_score FROM nodes") if score > 0}
    conn.close()
    return got


def _turn(damaged):
    return [_line("assistant", [_text("the turn before: ob_0009")]), _line("user", "go on"),
            _line("assistant", [_text("first ob_0001")]), damaged,
            _line("assistant", [_text("then ob_0002")])]


@pytest.mark.parametrize("name", LOST)
def test_utility_hook_skips_the_line_and_credits_the_others(home, name):
    assert _credited(home, _turn(LOST[name])) == {"ob_0001", "ob_0002"}


@pytest.mark.parametrize("name", _partly(""))
def test_utility_hook_credits_what_is_readable_in_the_line(home, name):
    assert _credited(home, _turn(_partly("ob_0003")[name])) == {"ob_0001", "ob_0002", "ob_0003"}


def _deference_hits(home, lines):
    (home / "loop-mode.json").write_text(json.dumps({"kind": "heartbeat", "owner": SID}))
    _run(DEFERENCE, home, lines)
    notes = list(home.rglob("deference-detected.json"))
    return json.loads(notes[0].read_text())["hit_count"] if notes else 0


@pytest.mark.parametrize("name", LOST)
@pytest.mark.parametrize("place", ["before", "after"])
def test_deference_hook_skips_the_line_and_reads_the_last_good_message(home, name, place):
    ask = _line("assistant", [_text(ASK)])
    lines = [LOST[name], ask] if place == "before" else [ask, LOST[name]]
    assert _deference_hits(home, lines) > 0


@pytest.mark.parametrize("name", _partly(""))
def test_deference_hook_reads_what_is_readable_in_the_line(home, name):
    assert _deference_hits(home, [_line("assistant", "done"), _partly(ASK)[name]]) > 0


# What may not be read out of a line. Each of these is a wrong version that every cell above let through.
@pytest.mark.parametrize("content", [
    [{"type": "text", "text": "ob_00@03"}],  # the bad byte is replaced; dropped, it would join an id nobody wrote
    [{"type": "text", "text": ["ob_0003"]}],  # a text that is not a string is no text, not its printed form
])
def test_utility_hook_credits_no_id_that_the_text_does_not_hold(home, content):
    line = _line("assistant", content).replace(b"@", b"\xe9")
    assert _credited(home, _turn(line)) == {"ob_0001", "ob_0002"}


def test_utility_hook_reads_a_message_that_is_a_plain_string(home):
    assert _credited(home, _turn(_line("assistant", "plain ob_0003"))) == {"ob_0001", "ob_0002", "ob_0003"}


def test_deference_hook_reads_a_message_that_is_a_plain_string(home):
    assert _deference_hits(home, [_line("assistant", ASK)]) > 0


def test_deference_hook_does_not_take_the_users_words_for_the_agents(home):
    assert _deference_hits(home, [_line("assistant", "done"), _line("user", ASK)]) == 0
