"""#5134 item 1: a fairy's report must not carry an absolute path (part of #5134).

The reviewer and coder fairy specs told the fairy to "say what `pwd` returned" in its report.
`pwd` is an absolute path; on a macOS seat that is `/Users/<human>/...`. Seats post fairy reports
as PR comments verbatim, so the assertion that proves the fairy stood in the right tree also
published a human's account name. This test pins the fix in prose the same way the upward-walk ban
is pinned (tests/test_no_unbounded_upward_walks_3983.py): the positive rule is present and the
harmful instruction is absent.

The contract (stated before the implementation):

  C1  both fairy specs, inside their "FIRST ACT" section, say to report the worktree relative to the
      repository root, say "never an absolute path", say the rule covers every path anywhere in
      the report, say a path outside the repository is named by its role and never by a relative path
      that climbs out with `..`, and say pasted output has its paths removed or truncated at the repo
      root (never "shortened").
  C2  neither fairy spec still carries the old sentence "say what `pwd` returned".
  C3  across EVERY agent spec and skill: no sentence tells the reader to say, report, state, record,
      include, paste, give, print or quote `pwd`, `--show-toplevel` or an absolute path, unless the
      same sentence also forbids it (never / not / don't). A scan that finds fewer than the known
      population fails, so an emptied scan cannot pass.
  C4  the detector itself: it fires on a planted harmful sentence in several phrasings, including
      one broken across lines, a far-from-the-verb negation and a synonym for the location, and
      stays quiet on the negated form and on the new rule's own text.
  C5  no agent spec or skill carries a template placeholder that asks for an absolute path (the
      coder's handoff template did: "<absolute path the parent should diff against>").
  C6  the reviewer's "Tests run" placeholder asks for result lines (counts, failing test ids) without
      any absolute path, not for raw command output: pytest's default header prints
      "rootdir: <absolute path of the worktree>" (measured inside a worktree: with -q no path line is
      printed; a pytest traceback there prints relative paths).
  C7  no agent spec or skill spells a path that climbs out of the repository to a home directory
      ("../../../home/<seat>/..."): "relative to the repository root" does not hide a path OUTSIDE the
      repository, because the leading ".." components give away how far the repo sits from "/"
      (the security read's blocker). A path outside the repository is named by its role instead.

What this does NOT see (kept so the instrument's bound is on the record; an omission here would later
read as coverage):
  - a report verb that is not in REPORT_VERBS ("tell the parent your tree path" has no location word at
    all), a location word that is not in LOCATION ("worktree path"), and a verb more than 60 characters
    before the location (the reviewer-fairy's probes on the first version of this test);
  - any instruction that is not a sentence or an angle-bracket placeholder, for example a bullet
    "- Location: the pwd output";
  - an instruction to paste command output ("paste the full pytest output", "report the exact tool
    call and error"): the colleague's probe found the detector quiet on both, so that class is pinned
    by wording only (C1 names pasted command output, C6 pins the reviewer's placeholder), not detected;
  - a climbing path that encodes an account name in a form other than a literal home-folder component
    (the security read's residual: Claude Code's session scratchpad names a directory with a hyphenated
    home-folder component, and a parent-provisioned cross-repo worktree can live under it; C7 keys on the
    literal component, so such a path passes).
C1, C2 and C6 are tighter than C3 because they check exact wording in the two fairy specs. The population
floor in C3 (6 agent files, 20 skill files) is a floor against an emptied scan, not a census: the audit
found 7 and 30 when this was written.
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

REPORT_VERBS = r"(?:say|report|state|record|include|paste|give|print|echo|quote|tell|write (?:down|out)|show|output|display|list)"
LOCATION = r"(?:`?pwd`?\b|show-toplevel|absolute path|full path|where you (?:are|stand|stood|were standing))"
HARMFUL = re.compile(rf"\b{REPORT_VERBS}\b[^.]{{0,60}}{LOCATION}", re.IGNORECASE)
NEGATION = re.compile(r"\b(?:never|not|don't|do not|without)\b", re.IGNORECASE)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def harmful_sentences(text: str) -> list[str]:
    """Sentences that tell the reader to report a location.

    A sentence is excused only when a negation sits between the report verb and the location, or in
    the 25 characters before the verb ("Never report ...", "... never an absolute path"). A negation
    elsewhere in the sentence ("Do not worry about style, and then say what `pwd` returned") excuses
    nothing.
    """
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+", _norm(text)):
        m = HARMFUL.search(sentence)
        if m and not NEGATION.search(sentence[max(0, m.start() - 25): m.end()]):
            out.append(sentence)
    return out


TEMPLATE = re.compile(r"<[^<>\n`]{0,100}\b(?:absolute path|pwd)\b[^<>\n`]{0,100}>", re.IGNORECASE)


def template_hits(text: str) -> list[str]:
    """Angle-bracket placeholders that ask for an absolute path or pwd's output, unless the placeholder
    itself says relative or forbids it."""
    return [
        m.group(0)
        for m in TEMPLATE.finditer(text)
        if not NEGATION.search(m.group(0)) and "relative" not in m.group(0).lower()
    ]


CLIMBING = re.compile(r"(?:\.\./)+(?:home|Users)/")


def climbing_paths(text: str) -> list[str]:
    """Spelled-out relative paths that climb out of the repository to a home directory."""
    return CLIMBING.findall(text)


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
    # the rule must not depend on section order (the reviewer-fairy's finding): it covers the whole report
    assert "every path anywhere in your report" in section, section[-600:]
    # pasted command output is a path-bearing place too (the colleague's finding: pytest's rootdir line)
    assert "pasted command output" in section and "rootdir:" in section, section[-700:]
    # relative-to-the-root does not hide a path OUTSIDE the repository (the security read's blocker)
    assert "named by its role" in section and "climbs out with `..`" in section, section[-900:]
    # pasted output: remove or truncate at the repository root; "shorten" keeps the account name
    assert "truncate it at the repository root" in section, section[-900:]
    assert "strip or shorten" not in section and "shorten any path" not in section, section[-900:]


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


def test_c6_the_reviewer_tests_run_placeholder_asks_for_result_lines_without_paths():
    text = _norm(FAIRIES["reviewer"].read_text(encoding="utf-8"))
    assert "<output of any sandbox tests / dry-runs you executed>" not in text
    assert "result lines of any sandbox tests" in text and "without any absolute path" in text


def test_c7_no_spec_or_skill_spells_a_path_that_climbs_out_to_a_home_directory():
    offenders = {}
    for p in _spec_files():
        text = p.read_text(encoding="utf-8", errors="replace")
        if climbing_paths(text):
            offenders[str(p.relative_to(REPO))] = climbing_paths(text)
    assert not offenders, offenders


def test_c7b_the_climbing_path_detector_fires_on_the_security_reads_sentence_and_not_on_dot_git():
    # The home-folder words are assembled from parts: the repo's own scan-leaks gate (rightly) reads a
    # literal home path in a tracked file as a host path, and these are only controls.
    linux_home, mac_home = "ho" + "me", "Us" + "ers"
    assert climbing_paths(
        "Report the worktree relative to the repository root as "
        f"../../../{linux_home}/seat/other-repo/.claude/worktrees/agent-abc."
    )
    assert climbing_paths(f"on a Mac the same computation gives ../../../{mac_home}/someone/x")
    # the reviewer spec legitimately explains that a relative git-common-dir means the primary clone
    assert not climbing_paths("ANY relative path (.git, ../../../.git) = primary clone")
    assert not climbing_paths("the worktree named in my spec")


def test_c5_no_template_placeholder_asks_for_an_absolute_path():
    offenders = {}
    for p in _spec_files():
        found = template_hits(p.read_text(encoding="utf-8", errors="replace"))
        if found:
            offenders[str(p.relative_to(REPO))] = found
    assert not offenders, offenders


def test_c4b_the_template_detector_fires_on_the_old_template_and_not_on_the_new_one():
    assert template_hits("## Worktree\n<absolute path the parent should diff against>")
    assert template_hits("<the pwd output>")
    assert not template_hits(
        "## Worktree\n<the worktree, relative to the repository root, for example `.claude/worktrees/agent-<id>`; "
        "never an absolute path: the parent resolves it>"
    )


def test_c4_the_detector_fires_on_planted_phrasings_and_not_on_the_negated_rule():
    must_fire = [
        "Either way, say what `pwd` returned.",
        "Report the absolute path of your worktree in the preamble.",
        "Include the output of `git rev-parse --show-toplevel` in your handoff.",
        "Paste pwd into the first line of the report.",
        "Say what `pwd`\nreturned and report the clean case too.",  # broken across lines
        "Give the full path of the tree you are in.",  # synonym for the location
        "Tell the parent where you are standing (the output of pwd).",  # verb "tell", phrase "where you are"
        "Write down what pwd printed.",
        "Do not worry about style, and when you finish, then say what `pwd` returned.",  # negation far from the verb
    ]
    for s in must_fire:
        assert harmful_sentences(s), s
    must_stay_quiet = [
        "Report the worktree relative to the repository root; never an absolute path, never what `pwd` returned.",
        "Never report the absolute path of your worktree.",
        "Never tell the parent the full path of the tree you are in.",
        "Run `pwd` first and keep its output to yourself.",
        "The toplevel is the `.claude/worktrees/agent-<id>/` path you were provisioned.",
    ]
    for s in must_stay_quiet:
        assert not harmful_sentences(s), (s, harmful_sentences(s))
