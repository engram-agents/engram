"""#4989: the two copies of the read-only URI rule must agree, and a query needs a '?'.

The rule exists twice: ``_hooklib.connect_regular_ro`` enforces it at run time on ``uri_params``,
and ``tools/engramd_read_scan.py::_query_is_read_only`` applies it to the text after the first
'?' of a URI literal. Each copy has its own tests; nothing ran one list of spellings through both,
so one copy could loosen alone and stay green.

CONTRACT (these cells pin behaviour that already exists, so they are green when added; what shows
they discriminate is the mutation list in the PR, not a red-before-code run):

  A1  For every spelling in ``SPELLINGS``, the run-time rule (``connect_regular_ro(db, uri_params=s)``
      raises no ValueError) and the scan rule (``_query_is_read_only("file:q?" + s)``) give the same
      verdict.
  A2  Both verdicts equal ``ACCEPTED``, a hand-written set: exactly the spellings with one ``mode``
      key equal to ``ro`` and only [A-Za-z0-9_=&] characters. This is what catches two copies that
      drift TOGETHER.
  B1  A query needs a '?': ``_query_is_read_only`` is False for text with no '?' anywhere, and
      ``_is_read_only_arg`` is False for a parsed ``sqlite3.connect("file:q&mode=ro", uri=True)``.

Limit: the shared list feeds only the QUERY part, so it cannot see the '#'-before-'?' test of the
scan copy (that is covered by test_3861_c6e in tests/test_engramd_read_scan.py).
"""
from __future__ import annotations

import ast
import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL_PATH = REPO_ROOT / "tools" / "engramd_read_scan.py"
HOOK_DIR = REPO_ROOT / "src" / "engram" / "hooks" / "claude"
sys.path.insert(0, str(HOOK_DIR))
import _hooklib  # noqa: E402


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def tool():
    return _load("engramd_read_scan_4989", TOOL_PATH)


# One shared list. Each is a candidate `uri_params` value.
SPELLINGS = [
    "mode=ro", "mode=ro&immutable=1", "immutable=1&mode=ro",
    "mode=RO", "MODE=ro", "Mode=ro",
    "mode=ro&mode=ro", "mode=ro&mode=rw", "mode=rw&mode=ro",
    "mode=", "mode", "",
    "mode=ro&", "&mode=ro", "mode=ro&&immutable=1",
    "mod%65=rw", "mode=r%6f",
    "mode=ro#x", "x#&mode=ro", "mode=ro?x",
    "vfs=mode=ro", "mode=memory", "mode=rwc", "xmode=ro", "mode=ro&modex=rw",
    "mode==ro", "mode=ro=x",
    " mode=ro", "mode=ro ", "mode=ro\n", "mode=ro;x",
    "immutable=1", "a=b&mode=ro&c=d",
    # One real `mode=ro` plus a second key that ONLY the character allow-list refuses: without the
    # allow-list the mode parse alone accepts both, so each copy's allow-list is pinned by these two.
    "mode=ro&mod%65=rw", "mode=ro&x=%41",
]

# Written by hand, not computed from the rule: one `mode` key equal to `ro`, only [A-Za-z0-9_=&].
ACCEPTED = {
    "mode=ro", "mode=ro&immutable=1", "immutable=1&mode=ro",
    "mode=ro&", "&mode=ro", "mode=ro&&immutable=1", "a=b&mode=ro&c=d",
    "mode=ro&modex=rw",  # `modex` is another key; only `mode` itself counts
}


def _runtime_accepts(tmp_path, monkeypatch, spelling: str) -> bool:
    """True when connect_regular_ro does not refuse the spelling. sqlite3.connect is a recording
    stub and the db is a regular tmp file, so no store is opened."""
    db = tmp_path / "k.db"
    db.write_bytes(b"")
    calls = []
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: calls.append((a, k)) or object())
    try:
        _hooklib.connect_regular_ro(str(db), uri_params=spelling)
    except ValueError:
        assert calls == [], "a refused spelling must not reach sqlite3.connect"
        return False
    assert len(calls) == 1
    return True


def test_a_the_two_copies_of_the_read_only_rule_agree_and_match_the_expected_set(tool, tmp_path, monkeypatch):
    """Mutations: loosen either copy alone (e.g. compare the mode value case-insensitively) -> the
    agreement assert reds; loosen both the same way, or accept a repeated `mode` key -> the
    expected-set assert reds."""
    assert len(set(SPELLINGS)) == len(SPELLINGS)
    assert ACCEPTED <= set(SPELLINGS)
    disagreements = []
    wrong = []
    for s in SPELLINGS:
        run = _runtime_accepts(tmp_path, monkeypatch, s)
        scan = tool._query_is_read_only("file:q?" + s)
        if run != scan:
            disagreements.append((s, run, scan))
        if run != (s in ACCEPTED) or scan != (s in ACCEPTED):
            wrong.append((s, run, scan, s in ACCEPTED))
    assert disagreements == [], f"run-time and scan rules disagree: {disagreements}"
    assert wrong == [], f"verdict differs from the expected set (spelling, run, scan, expected): {wrong}"


@pytest.mark.parametrize("text", ["file:q", "file:q&mode=ro", "mode=ro", "file:q;mode=ro", ""])
def test_b_a_query_without_a_question_mark_is_not_read_only(tool, text):
    """Mutations: delete the `"?" not in text` clause -> IndexError; or also read the query with
    split("?", 1)[-1] -> the whole text becomes the query and "mode=ro" and "file:q&mode=ro" pass."""
    assert "?" not in text
    assert tool._query_is_read_only(text) is False


def test_b_the_full_path_refuses_a_connect_whose_literal_has_no_question_mark(tool):
    """Same mutations as above, through _is_read_only_arg."""
    call = ast.parse('sqlite3.connect("file:q&mode=ro", uri=True)', mode="eval").body
    assert isinstance(call, ast.Call)
    assert tool._is_read_only_arg(call) is False
    # control: the same call with the '?' is read-only, so the False above is about the '?'
    ok = ast.parse('sqlite3.connect("file:q?mode=ro", uri=True)', mode="eval").body
    assert tool._is_read_only_arg(ok) is True
