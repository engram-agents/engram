"""Three cells that scan the whole shipped tree, moved here out of slow files.

Each one lists every shipped file and asserts something about all of them, so a change to a file it
never names can turn it red. It therefore belongs to the guard set of PR-MERGE-POLICY "Owner merge"
item 4, which runs on every PR. The files they came from take 40 to 90 s each, almost none of it in
the scan, so the scans live here and the slow files stay off that list. The cells themselves are
unchanged:

  * from test_backup_push_budget_5032.py: every caller of the push helper is listed;
  * from test_s3b_embedding_reads_5438.py: nothing shipped writes or defaults the embedding setting;
  * from test_tripwire_blocking_gate_3945.py (the scanning half of T13): the removed Bash form of the
    lesson override is named nowhere under src/engram.

Stdlib only.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src" / "engram"
EMBED_FLAG = "embedding_reads_via_owner"


def test_every_push_call_site_is_listed_here():
    """A new caller, in any module, must choose a budget on purpose."""
    root, calls = REPO_ROOT / "src" / "engram", []
    for path in sorted(root.rglob("*.py")):
        for args in re.findall(r"(?<!def )\b_push_head_ensuring_upstream\(([^\n]*)\n", path.read_text(encoding="utf-8")):
            calls.append((path.relative_to(root).as_posix(), args))
    assert calls == [("engram_core.py", ")")] * 2 + [
        ("engram_snapshot_worker.py", "timeout=engram_core.GIT_PUSH_TIMEOUT)")]


def test_g_no_shipped_step_writes_or_defaults_the_setting():
    """G (contract 12, control). Only the server, the owner and the tool-body module read the setting; three more files
    name it once each, in a message that says when sqlite-vec is off. It is not on the default-ON list: no install or
    upgrade step, template or script can turn it on by name. Mutant: an installer or upgrade step that writes it, a
    second naming line in a message-only file, or a `DEFAULT_ON` entry."""
    repo = SRC.parent.parent
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=repo, capture_output=True, check=True).stdout
    naming = []
    for rel in listed.decode("utf-8").split("\0"):
        if not rel or rel.startswith(("tests/", "docs/")) or not (repo / rel).is_file():
            continue
        if EMBED_FLAG.encode() in (repo / rel).read_bytes():
            naming.append(rel)
    message_only = ["src/engram/engram_core.py", "src/engram/hooks/claude/engram-session-start-hook.py",
                    "src/engram/skills/claude/engram-health-exam/SKILL.md"]
    assert sorted(naming) == sorted(message_only + ["src/engram/engram_tool_reads.py", "src/engram/engramd_owner.py",
                                                    "src/engram/server.py"]), naming
    for rel in message_only:
        assert (repo / rel).read_bytes().count(EMBED_FLAG.encode()) == 1, rel
    sys.path.insert(0, str(SRC))
    try:
        import engramd_owner_flags
    finally:
        sys.path.remove(str(SRC))
    assert EMBED_FLAG not in engramd_owner_flags.DEFAULT_ON


def test_t13_the_removed_bash_form_is_named_nowhere():
    """T13 of #3945, the scanning half: no shipped file names the removed Bash form of the lesson override."""
    token = ("ENGRAM_" + "OVERRIDE").encode()
    holders = [str(p.relative_to(REPO_ROOT)) for p in SRC.rglob("*")
               if p.is_file() and "__pycache__" not in p.parts and token in p.read_bytes()]
    assert holders == []
