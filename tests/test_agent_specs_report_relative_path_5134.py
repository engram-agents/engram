"""#5134 item 1: a fairy's report must not carry an absolute path (part of #5134).

The reviewer and coder fairy specs told the fairy to "say what `pwd` returned" in its report.
`pwd` is an absolute path; on a macOS seat that is `/Users/<human>/...`. Seats post fairy reports
as PR comments verbatim, so the assertion that proves the fairy stood in the right tree also
published a human's account name. This test pins the fix in prose the same way the upward-walk ban
is pinned (tests/test_no_unbounded_upward_walks_3983.py): the positive rule is present and the
harmful instruction is absent.

The contract (stated before the implementation):

  C1  both fairy specs, inside their "FIRST ACT" section, say to report the worktree relative to the
      repository root and say "never an absolute path".
  C2  neither fairy spec still carries the old sentence "say what `pwd` returned".
  C3  across EVERY agent spec and skill: no sentence tells the reader to say, report, state, record,
      include, paste, give, print or quote `pwd`, `--show-toplevel` or an absolute path, unless the
      same sentence also forbids it (never / not / don't). A scan that finds fewer than the known
      population fails, so an emptied scan cannot pass.
  C4  the detector itself: it fires on a planted harmful sentence in several phrasings, including
      one broken across lines, and stays quiet on the negated form and on the new rule's own text.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
AGENTS_DIR = REPO / "src" / "engram" / "agents"
SKILLS_DIR = REPO / "src" / "engram" / "skills"
FAIRIES = {
    "reviewer": AGENTS_DIR / "claude" / "engram-pr-reviewer.md",
    "coder": AGENTS_DIR / "claude" / "engram-coder-fairy.md",
}

REPORT_VERBS = r"(?:say|report|state|record|include|paste|give|print|echo|quote)"
LOCATION = r"(?:`?pwd`?\b|show-toplevel|absolute path)"
HARMFUL = re.compile(rf"\b{REPORT_VERBS}\b[^.]{{0,60}}{LOCATION}", re.IGNORECASE)
NEGATION = re.compile(r"\b(?:never|not|don't|do not|without)\b", re.IGNORECASE)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def harmful_sentences(text: str) -> list[str]:
    """Sentences that tell the reader to report a location, with no negation in the sentence."""
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+", _norm(text)):
        if HARMFUL.search(sentence) and not NEGATION.search(sentence):
            out.append(sentence)
    return out


def first_act_section(text: str) -> str:
    m = re.search(r"^## FIRST ACT.*?(?=^## )", text, re.DOTALL | re.MULTILINE)
    assert m, "no '## FIRST ACT' section found"
    return m.group(0)


def _spec_files() -> list[Path]:
    agents = [p for p in sorted(AGENTS_DIR.rglob("*")) if p.is_file() and p.suffix in {".md", ".toml"}]
    skills = [p for p in sorted(SKILLS_DIR.rglob("*.md")) if p.is_file()]
    return agents + skills


@pytest.mark.parametrize("name", sorted(FAIRIES))
def test_c1_first_act_says_to_report_the_worktree_relative_to_the_repo_root(name):
    section = _norm(first_act_section(FAIRIES[name].read_text(encoding="utf-8")))
    assert "relative to the repository root" in section, section[-600:]
    assert "never an absolute path" in section, section[-600:]


@pytest.mark.parametrize("name", sorted(FAIRIES))
def test_c2_the_old_instruction_to_say_what_pwd_returned_is_gone(name):
    text = _norm(FAIRIES[name].read_text(encoding="utf-8"))
    assert "say what `pwd` returned" not in text
    assert not harmful_sentences(text), harmful_sentences(text)


def test_c3_no_agent_spec_or_skill_tells_the_reader_to_report_a_location():
    files = _spec_files()
    agents = [p for p in files if AGENTS_DIR in p.parents]
    skills = [p for p in files if SKILLS_DIR in p.parents]
    # not vacuous: the population audited when this was written was 7 agent files and 30 skill files
    assert len(agents) >= 6 and len(skills) >= 20, (len(agents), len(skills))
    offenders = {}
    for p in files:
        found = harmful_sentences(p.read_text(encoding="utf-8", errors="replace"))
        if found:
            offenders[str(p.relative_to(REPO))] = [s[:160] for s in found]
    assert not offenders, offenders


def test_c4_the_detector_fires_on_planted_phrasings_and_not_on_the_negated_rule():
    must_fire = [
        "Either way, say what `pwd` returned.",
        "Report the absolute path of your worktree in the preamble.",
        "Include the output of `git rev-parse --show-toplevel` in your handoff.",
        "Paste pwd into the first line of the report.",
        "Say what `pwd`\nreturned and report the clean case too.",  # broken across lines
    ]
    for s in must_fire:
        assert harmful_sentences(s), s
    must_stay_quiet = [
        "Report the worktree relative to the repository root; never an absolute path, never what `pwd` returned.",
        "Never report the absolute path of your worktree.",
        "Run `pwd` first and keep its output to yourself.",
        "The toplevel is the `.claude/worktrees/agent-<id>/` path you were provisioned.",
    ]
    for s in must_stay_quiet:
        assert not harmful_sentences(s), (s, harmful_sentences(s))
