"""engram#4992: engram-sleep must not delete the in-session morning-wake cron, and must notice when it is gone.

On 12-02 a seat ran Step 3.5(b) ("CronDelete the loop's cron job") by deleting every cron in its session,
the in-session recurring morning-wake cron included, and stayed dark the next morning. These cells pin the
two passages the issue's closing condition names, read from the skill file itself:

  * Step 3.5(b) cancels only the loop's own pacer: it lists the session's crons with
    tools/enumerate_session_crons.py, keeps `kind: morning-wake`, keeps any cron it cannot identify, and no
    longer carries the old unqualified instruction;
  * Step 9.75 checks the recurring morning-wake cron on every path and says `MORNING WAKE NOT ARMED` when it
    is gone.

The keep/cancel decision itself is the tool's, pinned by tests/test_enumerate_session_crons.py.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL = REPO_ROOT / "src" / "engram" / "skills" / "claude" / "engram-sleep" / "SKILL.md"


def _section(heading_prefix: str) -> str:
    """The text of the `### <heading_prefix>...` section, up to the next `### ` heading."""
    text = SKILL.read_text(encoding="utf-8")
    start = text.index(f"### {heading_prefix}")
    nxt = text.find("\n### ", start + 4)
    return text[start:nxt if nxt != -1 else len(text)]


def test_step_3_5_cancels_only_the_loops_pacer_keyed_on_kind():
    """Mutation: restore the old 'CronDelete the loop's cron job' line, or drop the morning-wake keep row,
    or drop the unidentified-cron keep row -> red."""
    s = _section("Step 3.5")
    assert "CronDelete the loop's cron job" not in s
    assert "enumerate_session_crons.py" in s
    assert re.search(r"\|\s*`morning-wake`\s*\|\s*\*\*keep\*\*", s)
    assert re.search(r"no loop-meta line at all\s*\|\s*\*\*keep\*\*", s)
    assert "`stop: true`" in s
    # the decision never rests on prompt text or on being the only cron
    assert "never from \"it is the only cron\"" in s


def test_step_9_75_checks_the_recurring_morning_wake_and_fails_loud():
    """Mutation: drop the morning-wake check from Step 9.75 -> red."""
    s = _section("Step 9.75")
    assert "MORNING WAKE NOT ARMED" in s
    assert "enumerate_session_crons.py" in s
    assert "RECURRING" in s
