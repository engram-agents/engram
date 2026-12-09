"""#4340 (B): all three LAUNCH paths set the same explicit `umask 027`.

Contract (written before the code):
  C1  the agentctl shared session prologue (the text every Claude launch branch
      runs in the target shell) carries an explicit `umask 027`
  C2  the `~/.runtime/start.sh` that agent-bootstrap's heredoc renders carries
      `umask 027` before its `exec` line
  C3  deploy/autostart/agent-session-launch.sh sets `umask 027` near the top,
      after `set -euo pipefail` and before its first writer (tmux)
  C4  control: the extractor distinguishes old text (no umask line) from new
      text, so C1-C3 can fail rather than being self-satisfying
  C5  the mode arithmetic that motivates 027 in a setgid group directory:
      022 -> 0644, 027 -> 0640, 002 -> 0664, measured with a real open()
  C6  the launch paths agree on one value (027): the prologue, start.sh, the
      autostart launcher and the managed-Codex branch. A drift back to 022 in
      any one of them reddens here, rather than silently making a file's mode
      depend on how the seat was launched.
  C7  EFFECT, not text: the launcher's umask reaches the process it execs.
      A `( umask 027 )` subshell, or a `umask 027` in a branch that never
      runs, satisfies the text cells C3/C6 while leaving the exec'd process
      at the caller's umask.
  C8  the managed-Codex branch (`_codex_managed_session`) sets `umask 027`
      before it launches. It returns from cmd_session BEFORE the Claude
      prologue is built, so it gets no umask from C1. The cell reads that
      function's OWN span: the prologue carries an identical `umask 027`,
      and a whole-file search would stay green when this branch regresses.

The effect cell lives in this file, where the #4340 (B) contract is stated,
but reuses the #4328 autostart harness (`_launch` copies the real launcher,
stubs tmux and now records the umask the stub inherited). That keeps the
contract in one place instead of splitting it across two test modules.

The four other `umask 022` sites in tools/agentctl are WRITERS (the share-log
append and the share/unshare state writers); they are deliberately out of this
contract and remain 022.
"""
from __future__ import annotations

import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

# Reuse the existing prologue harness (it runs the exact text the launch
# branches use) instead of inventing a second one.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_agentctl_session_prologue import _prologue_text  # noqa: E402
from test_autostart_runtime_env_4328 import (  # noqa: E402
    INHERITED_UMASK_KEY,
    _launch as _launch_autostart,
)

REPO = Path(__file__).resolve().parent.parent
AGENTCTL = REPO / "tools" / "agentctl"
BOOTSTRAP = REPO / "tools" / "agent-bootstrap"
AUTOSTART = REPO / "deploy" / "autostart" / "agent-session-launch.sh"

START_SH_OPENER = 'cat >"$USER_HOME/.runtime/start.sh" <<\'RUN\'\n'
UMASK_RE = re.compile(r"(?m)^[ \t]*umask[ \t]+([0-7]{3})\b")


def _umask_values(text: str) -> set[str]:
    return set(UMASK_RE.findall(text))


def _line_without_comment(line: str) -> str:
    """One shell line's code: a full-line or trailing `#` comment is removed.

    `#` starts a comment at the beginning of a word, so a `#` glued to a word
    (no preceding whitespace) is kept. Approximate for a `#` inside a quoted
    string preceded by whitespace; no such case precedes an anchor here.
    """
    if line.lstrip().startswith("#"):
        return ""
    m = re.search(r"(?:^|\s)#", line)
    return line[: m.start()] if m else line


def _first_code_index(text: str, needle: str) -> int:
    """Byte offset of the first line whose CODE (comments removed) contains `needle`."""
    offset = 0
    for line in text.splitlines(keepends=True):
        if needle in _line_without_comment(line):
            return offset
        offset += len(line)
    raise AssertionError(f"no code line contains {needle!r}")


def _render_start_sh(home: Path) -> Path:
    """Execute agent-bootstrap's real start.sh heredoc into a temp HOME.

    The heredoc is single-quoted, so its body is literal; running the actual
    `cat >... <<'RUN' ... RUN` block (rather than re-typing the content) is
    what the generator does and keeps the cell tied to the artifact.
    """
    text = BOOTSTRAP.read_text()
    assert text.count(START_SH_OPENER) == 1, START_SH_OPENER
    rest = text.split(START_SH_OPENER, 1)[1]
    lines = rest.splitlines(keepends=True)
    ends = [i for i, ln in enumerate(lines) if ln == "RUN\n"]
    assert ends, "RUN terminator not found"
    body = "".join(lines[: ends[0]])

    out = home / ".runtime" / "start.sh"
    out.parent.mkdir(parents=True, exist_ok=True)
    block = START_SH_OPENER + body + "RUN\n"
    proc = subprocess.run(
        ["bash", "-c", block],
        env={"PATH": "/usr/bin:/bin", "USER_HOME": str(home)},
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert out.is_file(), "the heredoc did not create start.sh"
    return out


# --- C1-C3: each launch path, asserted from its artifact -------------------

def test_c1_agentctl_prologue_sets_umask_027():
    text = _prologue_text()
    assert _umask_values(text) == {"027"}, text


def test_c2_start_sh_rendered_from_the_bootstrap_heredoc_sets_umask_027_before_exec(tmp_path):
    script = _render_start_sh(tmp_path).read_text()
    assert _umask_values(script) == {"027"}, script
    assert script.index("umask 027") < _first_code_index(script, "exec "), script


def test_c3_autostart_launcher_sets_umask_027_before_its_first_writer():
    text = AUTOSTART.read_text()
    assert _umask_values(text) == {"027"}, text
    pos = text.index("umask 027")
    assert pos > text.index("set -euo pipefail"), "umask must follow the strict-mode line"
    assert pos < _first_code_index(text, "tmux "), "umask must precede tmux (the first writer)"


# --- C4: the extractor can tell the old artifacts from the new ------------

def test_c4_extractor_distinguishes_old_text_without_a_umask_line():
    old_start_sh = (
        "#!/bin/bash\n"
        "# Adapter: invoke claude. All flags forwarded.\n"
        'exec env -u ANTHROPIC_API_KEY claude "$@"\n'
    )
    old_launcher = "#!/bin/bash\nset -euo pipefail\ntmux new-session\n"
    assert _umask_values(old_start_sh) == set()
    assert _umask_values(old_launcher) == set()
    assert _umask_values("umask 027\n") == {"027"}
    assert _umask_values("umask 022\n") == {"022"}


# --- C5: the mode arithmetic that motivates 027 ---------------------------

@pytest.mark.parametrize(
    "umask,expected",
    [(0o022, 0o644), (0o027, 0o640), (0o002, 0o664)],
)
def test_c5_file_mode_under_each_umask_in_a_setgid_group_directory(tmp_path, umask, expected):
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o2770)
    assert stat.S_IMODE(shared.stat().st_mode) & 0o2000, "setgid bit was not preserved"

    created = shared / "created"
    code = (
        "import os, sys\n"
        f"os.umask({umask!r})\n"
        "fd = os.open(sys.argv[1], os.O_CREAT | os.O_WRONLY, 0o666)\n"
        "os.close(fd)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code, str(created)],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert stat.S_IMODE(created.stat().st_mode) == expected


# --- C6: no path may drift on its own -------------------------------------

def test_c6_the_launch_paths_agree_on_umask_027(tmp_path):
    paths = {
        "agentctl prologue": _umask_values(_prologue_text()),
        "start.sh": _umask_values(_render_start_sh(tmp_path).read_text()),
        "autostart launcher": _umask_values(AUTOSTART.read_text()),
        # C8 pins THIS branch's own span and the ordering before its launch;
        # C6 includes it so the agreement property has no stale population.
        "managed Codex branch": _umask_values(_codex_branch_body()),
    }
    assert all(values == {"027"} for values in paths.values()), paths


# --- C7: the launcher's umask reaches the process it execs ----------------

@pytest.mark.skipif(sys.platform != "linux",
                    reason="runs the Linux autostart launcher (GNU stat -c)")
def test_c7_the_launcher_hands_umask_0027_to_the_child_it_execs(tmp_path):
    proc, child = _launch_autostart(tmp_path, run_user=None, start_umask="0022")
    assert proc.returncode == 0, proc.stderr
    assert child is not None, "tmux stub never reached"
    assert child[INHERITED_UMASK_KEY] == "0027"


# --- C8: the managed-Codex branch, which bypasses the Claude prologue -----

def _codex_branch_body() -> str:
    """The `_codex_managed_session` span, keyed on the function name alone.

    A whole-file or whole-region search would also match the prologue's
    `umask 027` (and this function's sibling blocks), so a mutant on the
    Codex line could leave the cell green.
    """
    text = AGENTCTL.read_text()
    m = re.search(r"^_codex_managed_session\(\) \{\n.*?^\}\n", text, re.S | re.M)
    assert m, "_codex_managed_session body not found"
    return m.group(0)


def test_c8_codex_managed_branch_sets_umask_027_before_it_launches():
    body = _codex_branch_body()
    assert _umask_values(body) == {"027"}, body
    # CODE-only index: the branch's comment above the line mentions
    # "umask 027", and `body.index(...)` would anchor on that comment and make
    # the ordering assertion vacuous.
    pos = _first_code_index(body, "umask 027")
    launches = [i for i in (body.find("exec codex"),
                            body.find("tmux new-session")) if i != -1]
    assert launches, "no Codex launch form found in the branch"
    assert pos < min(launches), "umask 027 must precede the Codex launch"


def test_c8b_the_code_index_ignores_a_comment_mentioning_umask_027():
    """A comment naming `umask 027` cannot satisfy the ordering anchor."""
    comment_only = "# our umask 027 note\nexec codex\n"
    with pytest.raises(AssertionError):
        _first_code_index(comment_only, "umask 027")
    mixed = "# our umask 027 note\numask 027\nexec codex\n"
    assert _first_code_index(mixed, "umask 027") == len("# our umask 027 note\n")
    # A trailing comment naming it on a code line is ignored too.
    trailing = "exec codex  # umask 027 note\numask 027\n"
    assert _first_code_index(trailing, "umask 027") == len("exec codex  # umask 027 note\n")
