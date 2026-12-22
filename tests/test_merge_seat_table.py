"""The merge-seat rule, bound to its copy in the umwelt repository.

The world engine may not load this repository's gate module, so it carries its own
copy of two rules: which baton is a PR baton, and which flip presents a PR for merge.
Both repositories keep one truth table, byte for byte the same file, and each tests its
own code against it. A change to either rule therefore fails here or there.

The other copy is src/umwelt/tests/data/merge_seat_flip_table.json in umwelt. No test
can read across repositories, so the file's digest is pinned below: whoever edits the
table meets the pin, and the message says what else has to change.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_TOOLS_DIR = _ROOT / "tools"
if str(_TOOLS_DIR) not in sys.path:
    sys.path.append(str(_TOOLS_DIR))

import baton_gate  # noqa: E402

TABLE_PATH = _ROOT / "tests" / "data" / "merge_seat_flip_table.json"
TABLE_SHA256 = "db429a26801998898ae46201190a150d29e5dab10dfd69395b1b2e7168f3e888"
_TABLE = json.loads(TABLE_PATH.read_text(encoding="utf-8"))
_FLIP = _TABLE["merge_seat_flip"]


def test_the_table_is_the_file_both_repositories_hold():
    got = hashlib.sha256(TABLE_PATH.read_bytes()).hexdigest()
    assert got == TABLE_SHA256, (
        "the merge-seat table changed. Put the same bytes in umwelt at "
        "src/umwelt/tests/data/merge_seat_flip_table.json, run umwelt's "
        "test_baton_rules.py, then update this digest.")


def test_the_table_covers_every_case_and_both_answers():
    """A table that lost its rows, or a rule that always gives one answer, must not pass."""
    combos = {(r["target"], r["colleague_set"], r["author_set"]) for r in _FLIP["rows"]}
    both = (True, False)
    want = {(t, c, a) for t in ("holder", "other", "human") for c in both for a in both}
    want |= {("colleague", True, a) for a in both} | {("author", c, True) for c in both}
    assert combos == want
    assert len(_FLIP["rows"]) == len(want)
    assert {r["expected"] for r in _FLIP["rows"]} == {True, False}
    assert len(_TABLE["is_pr_baton"]) >= 15  # rows are added, not dropped
    assert {r["expected"] for r in _TABLE["is_pr_baton"]} == {True, False}


@pytest.mark.parametrize(
    "row", _FLIP["rows"],
    ids=lambda r: f"{r['target']}-colleague{int(r['colleague_set'])}-author{int(r['author_set'])}")
def test_is_maintainer_flip_matches_the_table(row, monkeypatch):
    # The world asks "is this a human resident"; here the same row is the pool marker.
    monkeypatch.setattr(
        baton_gate, "_resolve_pool_sentinel", lambda *a, **kw: _FLIP["human_resident"])
    target = _FLIP["human_resident" if row["target"] == "human" else row["target"]]
    got = baton_gate._is_maintainer_flip(
        target, _FLIP["holder"],
        _FLIP["colleague"] if row["colleague_set"] else "",
        _FLIP["author"] if row["author_set"] else "")
    assert got is row["expected"]


@pytest.mark.parametrize(
    "row", _TABLE["is_pr_baton"], ids=lambda r: f"{r['baton_id']}|{r['anchor']}")
def test_is_pr_baton_matches_the_table(row):
    got = baton_gate._is_pr_baton(row["baton_id"], {"github": row["anchor"]})
    assert got is row["expected"], row["why"]


# Cells the shared table does not hold. They pin this repository's code only.

def _flip(monkeypatch, to_agent, holder, colleague, author, marker="hu"):
    monkeypatch.setattr(baton_gate, "_resolve_pool_sentinel", lambda *a, **kw: marker)
    return baton_gate._is_maintainer_flip(to_agent, holder, colleague, author)


def test_the_pool_marker_wins_over_every_exemption(monkeypatch):
    assert _flip(monkeypatch, "hu", "hu", "hu", "hu") is True


@pytest.mark.parametrize("to_agent, holder, colleague, author", [
    ("HH", "hh", "cc", "aa"),       # another case is another name
    ("h", "hh", "cc", "aa"),        # part of the holder's name
    ("aa-two", "hh", "cc", "aa"),   # a name that begins with the author's
])
def test_an_exemption_needs_the_exact_name(to_agent, holder, colleague, author, monkeypatch):
    assert _flip(monkeypatch, to_agent, holder, colleague, author) is True


def test_a_pr_id_may_carry_a_suffix():
    assert baton_gate._is_pr_baton("PR-92-paper", {"github": ""}) is True
