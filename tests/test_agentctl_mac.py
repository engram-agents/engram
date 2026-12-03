"""Tests for tools/agentctl-mac -- the lightweight macOS sibling of
tools/agentctl's `session` subcommand.

Runs against the REAL script via subprocess (--dry-run mode, so nothing
actually execs claude/codex). This deliberately does NOT mock or stub the
shared verbs it calls into (tools/agentctl's __expand-session-args /
__detect-platform-as-self) -- the whole point of this script is that it
reuses those verbs directly, so a real subprocess run is the only way to
catch an integration break between the two scripts (e.g. the exact bash-3.2
nameref/mapfile/empty-array incompatibilities found and fixed while building
this: see the header comment in tools/agentctl-mac).

House rules (same as test_agentctl_session_args.py): every test is a real
discriminator, no `or True`, no asserts over self-constructed values.
"""
from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path

import pytest
from _short_socket import MAX_SOCKET_PATH_BYTES, short_socket_path

AGENTCTL_MAC = Path(__file__).resolve().parent.parent / "tools" / "agentctl-mac"
AGENTCTL_LINUX = Path(__file__).resolve().parent.parent / "tools" / "agentctl"


def _run(*args: str) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["bash", str(AGENTCTL_MAC), *args],
        capture_output=True,
        text=True,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr


# ---------------------------------------------------------------------------
# Argument validation
# ---------------------------------------------------------------------------

def test_missing_subcommand_errors():
    rc, out, err = _run()
    assert rc == 2
    assert not out
    assert "session" in err.lower()


def test_unknown_subcommand_errors():
    rc, out, err = _run("health")
    assert rc == 2
    assert not out


def test_missing_agent_name_errors():
    rc, out, err = _run("session")
    assert rc == 2
    assert not out
    assert "agent name" in err.lower()


# ---------------------------------------------------------------------------
# attach subcommand
#
# `claude agents --json` output is real, live, and not something these tests
# control -- so only the parts that are deterministic regardless of what
# background sessions happen to exist are exercised directly via subprocess
# (argument validation). The zero-match error path is a real discriminator
# IF `claude` is on PATH in this environment; if it is not, the equivalent
# "claude CLI not found" path is exercised instead (equally real, equally
# deterministic, and doesn't require fabricating a `claude agents --json`
# fixture this suite doesn't control).
# ---------------------------------------------------------------------------

_CLAUDE_ON_PATH = shutil.which("claude") is not None

# A name virtually guaranteed not to match any real background claude
# session in any environment this test runs in.
_ABSENT_AGENT_NAME = "test-agentctl-mac-attach-nonexistent-xyz123"


def test_attach_missing_agent_name_errors():
    rc, out, err = _run("attach")
    assert rc == 2
    assert not out
    assert "agent name" in err.lower()


def test_attach_unknown_extra_args_error():
    rc, out, err = _run("attach", "luria", "--bogus-flag")
    assert rc == 2
    assert not out
    assert "unknown extra args" in err.lower()


def test_attach_unknown_extra_args_after_dry_run_error():
    rc, out, err = _run("attach", "luria", "--dry-run", "--bogus-flag")
    assert rc == 2
    assert not out
    assert "unknown extra args" in err.lower()


@pytest.mark.skipif(not _CLAUDE_ON_PATH, reason="claude not on PATH in this environment")
def test_attach_zero_match_errors_and_lists_active_sessions():
    rc, out, err = _run("attach", _ABSENT_AGENT_NAME, "--dry-run")
    assert rc == 1
    assert not out
    assert "no background claude session" in err.lower()
    assert _ABSENT_AGENT_NAME in err
    assert "active sessions" in err.lower()


@pytest.mark.skipif(_CLAUDE_ON_PATH, reason="claude IS on PATH in this environment -- covered by the zero-match test instead")
def test_attach_claude_not_on_path_errors():
    rc, out, err = _run("attach", _ABSENT_AGENT_NAME, "--dry-run")
    assert rc == 1
    assert not out
    assert "claude" in err.lower()
    assert "not found" in err.lower()


# ---------------------------------------------------------------------------
# attach: the live GNU-screen session `<agent>-autoboot` comes FIRST
#
# The morning boot runs the agent as an INTERACTIVE claude inside a detached
# screen session; interactive entries in `claude agents --json` carry no `id`,
# so `claude attach` cannot reach them -- only `screen -r/-x` can. These tests
# fake `screen` and `claude` as tiny executables in a tmp bin dir.
# ---------------------------------------------------------------------------

_BG_JSON = (
    '[{"kind":"background","id":"bg12345","name":"luria-autoboot-20261126",'
    '"state":"done","startedAt":1}]'
)


def _screen_ls_text(*rows: str) -> str:
    if not rows:
        return "No Sockets found in /var/folders/fake.\n"
    body = "".join(f"\t{r}\n" for r in rows)
    return f"There are screens on:\n{body}{len(rows)} Sockets in /var/folders/fake.\n"


def _attach_env(
    tmp_path: Path,
    *,
    screen_rows: list[str] | None = None,  # None => no screen on PATH
    screen_rc: int = 0,
    claude_json: str | None = None,  # None => no claude on PATH
) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    log.touch()
    # Minimal PATH: only the tools the script needs, so "screen/claude absent"
    # is real even though the host has them.
    for tool in ("bash", "python3", "sed", "dirname", "readlink", "cat", "env", "uname", "sort", "tr", "grep", "awk"):
        found = shutil.which(tool)
        if found:
            (bin_dir / tool).symlink_to(found)
    if screen_rows is not None:
        (tmp_path / "screen_ls.txt").write_text(_screen_ls_text(*screen_rows), encoding="utf-8")
        screen = bin_dir / "screen"
        screen.write_text(
            "#!/bin/bash\n"
            'if [ "$1" = "-ls" ]; then cat "$FAKE_SCREEN_LS"; exit "$FAKE_SCREEN_RC"; fi\n'
            'echo "screen $*" >> "$FAKE_LOG"\n'
            "exit 0\n"
        )
        screen.chmod(0o755)
    if claude_json is not None:
        (tmp_path / "agents.json").write_text(claude_json, encoding="utf-8")
        claude = bin_dir / "claude"
        claude.write_text(
            "#!/bin/bash\n"
            'if [ "$1" = "agents" ]; then cat "$FAKE_AGENTS_JSON"; exit 0; fi\n'
            'echo "claude $*" >> "$FAKE_LOG"\n'
            "exit 0\n"
        )
        claude.chmod(0o755)
    return {
        "PATH": str(bin_dir),
        "HOME": str(tmp_path),
        "FAKE_LOG": str(log),
        "FAKE_SCREEN_LS": str(tmp_path / "screen_ls.txt"),
        "FAKE_SCREEN_RC": str(screen_rc),
        "FAKE_AGENTS_JSON": str(tmp_path / "agents.json"),
    }


def _run_attach(env: dict[str, str], *args: str) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["bash", str(AGENTCTL_MAC), "attach", *args],
        capture_output=True,
        text=True,
        env=env,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr


def test_attach_detached_screen_session_uses_screen_r(tmp_path):
    env = _attach_env(tmp_path, screen_rows=["81653.luria-autoboot\t(Detached)"], claude_json=_BG_JSON)
    rc, out, err = _run_attach(env, "luria", "--dry-run")
    assert rc == 0
    assert out == "screen -r 81653.luria-autoboot"


def test_attach_attached_screen_session_uses_screen_x(tmp_path):
    env = _attach_env(tmp_path, screen_rows=["81653.luria-autoboot\t(Attached)"], claude_json=_BG_JSON)
    rc, out, err = _run_attach(env, "luria", "--dry-run")
    assert rc == 0
    assert out == "screen -x 81653.luria-autoboot"


def test_attach_screen_exec_without_dry_run_runs_screen(tmp_path):
    env = _attach_env(tmp_path, screen_rows=["81653.luria-autoboot\t(Detached)"])
    rc, out, err = _run_attach(env, "luria")
    assert rc == 0
    assert (tmp_path / "calls.log").read_text().strip() == "screen -r 81653.luria-autoboot"


@pytest.mark.parametrize(
    "name", ["luria2-autoboot", "xluria-autoboot", "luria-autoboot-old", "luria"]
)
def test_attach_screen_name_match_is_strict(tmp_path, name):
    env = _attach_env(tmp_path, screen_rows=[f"4242.{name}\t(Detached)"], claude_json=_BG_JSON)
    rc, out, err = _run_attach(env, "luria", "--dry-run")
    assert rc == 0
    # Fell through to the background path, never to the lookalike screen.
    assert out == "claude attach bg12345"


def test_attach_dead_screen_session_ignored_and_falls_through(tmp_path):
    env = _attach_env(tmp_path, screen_rows=["4242.luria-autoboot\t(Dead ???)"], claude_json=_BG_JSON)
    rc, out, err = _run_attach(env, "luria", "--dry-run")
    assert rc == 0
    assert out == "claude attach bg12345"
    # Never silent: the skipped exact-name row is named before falling through.
    assert "4242.luria-autoboot" in err
    assert "Dead ???" in err
    assert "skipped" in err


def test_attach_dead_plus_detached_attaches_detached_without_skip_line(tmp_path):
    env = _attach_env(
        tmp_path,
        screen_rows=["4242.luria-autoboot\t(Dead ???)", "100.luria-autoboot\t(Detached)"],
        claude_json=_BG_JSON,
    )
    rc, out, err = _run_attach(env, "luria", "--dry-run")
    assert rc == 0
    assert out == "screen -r 100.luria-autoboot"
    assert "skipped" not in err


def test_attach_fall_through_with_no_exact_name_row_is_silent_on_stderr(tmp_path):
    env = _attach_env(
        tmp_path,
        screen_rows=["4242.luria2-autoboot\t(Dead ???)", "7.other\t(Detached)"],
        claude_json=_BG_JSON,
    )
    rc, out, err = _run_attach(env, "luria", "--dry-run")
    assert rc == 0
    assert out == "claude attach bg12345"
    assert "skipped" not in err
    assert err == ""


def test_attach_multi_screen_row_is_ignored_and_falls_through(tmp_path):
    # Multiuser rows are deliberately not handled: pin that they are ignored.
    env = _attach_env(tmp_path, screen_rows=["12.luria-autoboot\t(Multi, detached)"], claude_json=_BG_JSON)
    rc, out, err = _run_attach(env, "luria", "--dry-run")
    assert rc == 0
    assert out == "claude attach bg12345"
    assert "12.luria-autoboot" in err
    assert "Multi, detached" in err
    assert "skipped" in err


def _bin_bash_is_3x() -> bool:
    try:
        proc = subprocess.run(["/bin/bash", "--version"], capture_output=True, text=True)
    except OSError:
        return False
    return "version 3." in proc.stdout


@pytest.mark.skipif(not _bin_bash_is_3x(), reason="/bin/bash missing or not bash 3.x")
def test_attach_detached_screen_session_under_bin_bash_3x(tmp_path):
    env = _attach_env(tmp_path, screen_rows=["81653.luria-autoboot\t(Detached)"], claude_json=_BG_JSON)
    proc = subprocess.run(
        ["/bin/bash", str(AGENTCTL_MAC), "attach", "luria", "--dry-run"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == "screen -r 81653.luria-autoboot"


def test_attach_screen_ls_nonzero_falls_through(tmp_path):
    env = _attach_env(tmp_path, screen_rows=[], screen_rc=1, claude_json=_BG_JSON)
    rc, out, err = _run_attach(env, "luria", "--dry-run")
    assert rc == 0
    assert out == "claude attach bg12345"


def test_attach_screen_ls_exit_1_with_live_session_still_attaches(tmp_path):
    # macOS screen 4.00.03 exits 1 from `screen -ls` even when sessions exist
    # (measured), so a non-zero rc must NOT by itself mean "no session".
    env = _attach_env(
        tmp_path, screen_rows=["81653.luria-autoboot\t(Detached)"], screen_rc=1, claude_json=_BG_JSON
    )
    rc, out, err = _run_attach(env, "luria", "--dry-run")
    assert rc == 0
    assert out == "screen -r 81653.luria-autoboot"


def test_attach_screen_not_on_path_falls_through(tmp_path):
    env = _attach_env(tmp_path, screen_rows=None, claude_json=_BG_JSON)
    assert not (tmp_path / "bin" / "screen").exists()
    rc, out, err = _run_attach(env, "luria", "--dry-run")
    assert rc == 0
    assert out == "claude attach bg12345"


def test_attach_multiple_screen_matches_pick_highest_pid_and_name_the_rest(tmp_path):
    env = _attach_env(
        tmp_path,
        screen_rows=[
            "900.luria-autoboot\t(Detached)",
            "81653.luria-autoboot\t(Detached)",
            "1200.luria-autoboot\t(Attached)",
        ],
        claude_json=_BG_JSON,
    )
    rc, out, err = _run_attach(env, "luria", "--dry-run")
    assert rc == 0
    assert out == "screen -r 81653.luria-autoboot"
    assert "900.luria-autoboot" in err
    assert "1200.luria-autoboot" in err
    assert "Attached" in err


def test_attach_bg_flag_skips_screen_lookup(tmp_path):
    env = _attach_env(tmp_path, screen_rows=["81653.luria-autoboot\t(Detached)"], claude_json=_BG_JSON)
    rc, out, err = _run_attach(env, "luria", "--bg", "--dry-run")
    assert rc == 0
    assert out == "claude attach bg12345"


def test_attach_screen_path_works_without_claude_on_path(tmp_path):
    env = _attach_env(tmp_path, screen_rows=["81653.luria-autoboot\t(Detached)"], claude_json=None)
    assert not (tmp_path / "bin" / "claude").exists()
    rc, out, err = _run_attach(env, "luria", "--dry-run")
    assert rc == 0
    assert out == "screen -r 81653.luria-autoboot"


def test_attach_zero_match_anywhere_names_the_screen_check(tmp_path):
    env = _attach_env(tmp_path, screen_rows=["4242.other-autoboot\t(Detached)"], claude_json="[]")
    rc, out, err = _run_attach(env, "luria", "--dry-run")
    assert rc == 1
    assert not out
    assert "no background claude session" in err.lower()
    assert "active sessions" in err.lower()
    assert "luria-autoboot" in err
    assert "screen" in err.lower()


def test_attach_unknown_arg_still_exits_2_with_screen_present(tmp_path):
    env = _attach_env(tmp_path, screen_rows=["81653.luria-autoboot\t(Detached)"], claude_json=_BG_JSON)
    rc, out, err = _run_attach(env, "luria", "--bogus-flag")
    assert rc == 2
    assert "unknown extra args" in err.lower()


# ---------------------------------------------------------------------------
# Dry-run: base command + platform default
# ---------------------------------------------------------------------------

def test_dry_run_no_flags_uses_a_detected_supported_platform():
    rc, out, _ = _run("session", "luria", "--dry-run")
    assert rc == 0
    assert out.split()[0] in ("claude", "codex")


def test_dry_run_explicit_codex_platform():
    rc, out, _ = _run("session", "luria", "--platform", "codex", "--dry-run")
    assert rc == 0
    assert out.split()[0] == "codex"


def test_dry_run_platform_equals_form():
    rc, out, _ = _run("session", "luria", "--platform=codex", "--dry-run")
    assert rc == 0
    assert out.split()[0] == "codex"


def test_invalid_platform_override_errors():
    rc, out, err = _run("session", "luria", "--platform", "gemini", "--dry-run")
    assert rc != 0
    assert not out
    assert "claude or codex" in err.lower()


# ---------------------------------------------------------------------------
# Alias-bundle expansion (delegated to tools/agentctl __expand-session-args --
# these pin that the delegation actually happens end-to-end, not just that
# the standalone verb works in isolation)
# ---------------------------------------------------------------------------

def test_drc_bundle_expands_all_three():
    rc, out, _ = _run("session", "luria", "-drc", "--platform", "claude", "--dry-run")
    assert rc == 0
    assert "--dangerously-skip-permissions" in out
    assert "--remote-control" in out
    assert "luria" in out
    assert "--continue" in out


def test_agent_name_flows_into_remote_control():
    rc, out, _ = _run("session", "clio", "-r", "--platform", "claude", "--dry-run")
    assert rc == 0
    assert "--remote-control" in out
    words = out.split()
    idx = words.index("--remote-control")
    assert words[idx + 1] == "clio"


def test_codex_d_expands_to_bypass_approvals():
    rc, out, _ = _run("session", "luria", "-d", "--platform", "codex", "--dry-run")
    assert rc == 0
    assert "--dangerously-bypass-approvals-and-sandbox" in out
    assert "--dangerously-skip-permissions" not in out


def test_codex_resume_with_bypass_is_rejected_by_shared_expansion():
    rc, out, err = _run("session", "luria", "-dc", "--platform", "codex", "--dry-run")
    assert rc != 0
    assert not out
    assert "remote resume forbids permission override" in err.lower()


def test_codex_globally_prefixed_resume_with_bypass_is_rejected_by_shared_expansion():
    rc, out, err = _run(
        "session",
        "luria",
        "-d",
        "--platform",
        "codex",
        "--dry-run",
        "--config",
        "foo=bar",
        "resume",
        "--last",
    )
    assert rc != 0
    assert not out
    assert "remote resume forbids permission override" in err.lower()
    assert "requested bypass was not applied" in err.lower()
    assert "no session was resumed" in err.lower()


def test_codex_prompt_after_dashdash_does_not_trigger_remote_resume_guard():
    """A literal -- is Codex's prompt boundary, not wrapper-only syntax."""
    rc, out, err = _run(
        "session",
        "luria",
        "--platform",
        "codex",
        "--dry-run",
        "--",
        "resume",
        "--dangerously-bypass-approvals-and-sandbox",
    )
    assert rc == 0, err
    assert out.split() == [
        "codex",
        "--",
        "resume",
        "--dangerously-bypass-approvals-and-sandbox",
    ]


def test_codex_r_is_silently_consumed_for_compatibility():
    rc, out, err = _run("session", "luria", "-r", "--platform", "codex", "--dry-run")
    assert rc == 0
    assert out.split() == ["codex"]
    assert "-r" not in out
    assert "--remote-control" not in out
    assert not err


# ---------------------------------------------------------------------------
# --as-self / --no-share: must be true no-ops, never forwarded to the
# platform binary (regression test for a real bug found by reviewer-fairy
# review on #1834 -- these previously fell through to the passthrough
# default and ended up verbatim in the expanded command, which the real
# claude/codex binary would then reject as an unknown flag).
# ---------------------------------------------------------------------------

def test_as_self_is_absorbed_not_forwarded():
    rc, out, _ = _run("session", "luria", "--as-self", "--platform", "claude", "--dry-run")
    assert rc == 0
    assert out.split() == ["claude"]


def test_no_share_is_absorbed_not_forwarded():
    rc, out, _ = _run("session", "luria", "--no-share", "--platform", "claude", "--dry-run")
    assert rc == 0
    assert out.split() == ["claude"]


def test_as_self_and_no_share_compose_with_real_flags():
    rc, out, _ = _run("session", "luria", "--as-self", "-d", "--no-share", "--platform", "claude", "--dry-run")
    assert rc == 0
    words = out.split()
    assert words == ["claude", "--dangerously-skip-permissions"]


# ---------------------------------------------------------------------------
# --local: third and last flag in tools/agentctl's _parse_session_flags set.
# Same bug class as --as-self/--no-share (found by a second reviewer-fairy
# pass, via this repo's sibling-completeness-check convention) -- but the
# correct behavior here is NOT silent absorption, it's the same deprecated-
# no-op stderr notice tools/agentctl itself prints (tools/agentctl:303-304).
# ---------------------------------------------------------------------------

def test_local_absorbed_with_deprecation_notice():
    rc, out, err = _run("session", "luria", "--local", "--platform", "claude", "--dry-run")
    assert rc == 0
    assert out.split() == ["claude"]
    assert "deprecated" in err.lower()


def test_local_composes_with_real_flags():
    rc, out, err = _run("session", "luria", "--local", "-d", "--platform", "claude", "--dry-run")
    assert rc == 0
    assert out.split() == ["claude", "--dangerously-skip-permissions"]
    assert "deprecated" in err.lower()


def test_unrecognized_alias_char_errors_loudly():
    rc, out, err = _run("session", "luria", "-x", "--dry-run")
    assert rc != 0
    assert not out
    assert "x" in err


# ---------------------------------------------------------------------------
# --charge-file: explicitly rejected (not silently ignored)
# ---------------------------------------------------------------------------

def test_charge_file_rejected_loudly():
    rc, out, err = _run("session", "luria", "--charge-file", "/tmp/x.md", "--dry-run")
    assert rc != 0
    assert not out
    assert "charge-file" in err.lower()
    assert "not supported" in err.lower()


def test_charge_file_equals_form_also_rejected():
    rc, out, err = _run("session", "luria", "--charge-file=/tmp/x.md", "--dry-run")
    assert rc != 0
    assert not out
    assert "charge-file" in err.lower()


# ---------------------------------------------------------------------------
# --cd
# ---------------------------------------------------------------------------

def test_cd_nonexistent_dir_errors():
    rc, out, err = _run("session", "luria", "--cd", "/definitely/not/a/real/dir", "--dry-run")
    assert rc != 0
    assert "does not exist" in err.lower() or "no such file" in err.lower()


def test_cd_real_dir_succeeds():
    rc, out, _ = _run("session", "luria", "--cd", "/tmp", "--platform", "claude", "--dry-run")
    assert rc == 0
    assert out.split()[0] == "claude"


# ---------------------------------------------------------------------------
# -- passthrough boundary: agentctl-mac's own flags (--dry-run, --platform,
# --cd, --charge-file) stop being parsed once a literal `--` is seen; the one
# exception under test here is --dry-run itself, which necessarily must come
# BEFORE `--` (there is no way to request dry-run output for something that
# by definition never executes past the boundary you're testing).
# ---------------------------------------------------------------------------

def test_passthrough_args_after_dashdash_land_verbatim():
    rc, out, _ = _run("session", "luria", "-d", "--platform", "claude", "--dry-run", "--", "--resume", "abc123")
    assert rc == 0
    words = out.split()
    assert "--dangerously-skip-permissions" in words
    assert "--resume" in words
    assert "abc123" in words


def test_dashdash_separator_is_forwarded_as_platform_prompt_boundary():
    """The literal `--` must reach Codex as its prompt boundary."""
    rc, out, _ = _run("session", "luria", "--dry-run", "--", "--resume", "abc123")
    assert rc == 0
    assert "--" in out.split()


def test_dry_run_after_dashdash_is_passthrough_not_intercepted():
    """A --dry-run appearing AFTER the -- boundary is passthrough content for
    the platform binary, not agentctl-mac's own flag -- so it must actually
    execute (or at least not be silently swallowed as if it were the real
    --dry-run flag). We can't safely let it exec claude in a test, so this
    is asserted indirectly: real execution with a nonexistent PATH binary
    would fail differently than dry-run's clean zero-exit print path.  Here
    we just confirm the word survives into the pre-exec argument list by
    combining with a real --dry-run BEFORE the boundary and checking both
    --dry-run instances didn't collapse into one no-op parse (the earlier
    one still produced dry-run output rather than an exec attempt).
    """
    rc, out, _ = _run("session", "luria", "--dry-run", "--", "--dry-run", "--resume", "x")
    assert rc == 0
    # The first --dry-run (ours) fires -> clean printed line, exit 0.
    # The second --dry-run (passthrough) must appear verbatim in that output.
    words = out.split()
    assert "--dry-run" in words
    assert "--resume" in words
    assert "x" in words


# ---------------------------------------------------------------------------
# Completeness derivation: agentctl-mac must recognize every flag
# tools/agentctl's _parse_session_flags does, not just the ones a fairy
# happened to test. Three one-flag fixes in a row (#1834 -> #1836 --as-self/
# --no-share -> #1837 --local) is a pattern, not a coincidence -- each was
# found by a SEPARATE ad-hoc sweep. This test derives the required set from
# tools/agentctl's own source instead of hardcoding it, so a 7th upstream
# flag added later fails CI here rather than silently leaking to the
# platform binary the way the first three did.
#
# Deliberately NOT "reject unknown flags" -- the permissive passthrough is
# correct and load-bearing (claude/codex have their own flags this script
# has never heard of, e.g. --resume). The guard is narrower: every flag
# tools/agentctl's OWN flag namespace recognizes must also be recognized
# here (in a case-label sense -- absorbed, rejected, or otherwise handled --
# not necessarily identically), so that namespace can never silently drift
# out of sync again.
# ---------------------------------------------------------------------------

_CASE_LABEL_RE = re.compile(r'^\s*((?:--[a-z][a-z-]*(?:=\*)?\|?)+)\)', re.MULTILINE)


def _flags_from_case_labels(text: str) -> set[str]:
    """Extract the base --flag names (no `=*` suffix, `|`-bundles split) from
    every case-label line in `text`. Excludes the bare `--` separator and the
    `*)` catch-all (neither is a real flag name)."""
    flags: set[str] = set()
    for match in _CASE_LABEL_RE.finditer(text):
        for alt in match.group(1).split("|"):
            alt = alt.rstrip("*").rstrip("=")
            if alt and alt != "--":
                flags.add(alt)
    return flags


def _parse_session_flags_body() -> str:
    """Isolate just the _parse_session_flags function body from
    tools/agentctl -- the ONLY function whose flag namespace agentctl-mac
    needs to mirror (not the whole file's every case statement, which
    includes unrelated subcommands like health/share/spawn)."""
    text = AGENTCTL_LINUX.read_text()
    start = text.index("_parse_session_flags() {")
    end = text.index("\n}\n", start)
    return text[start:end]


def test_agentctl_mac_covers_every_parse_session_flags_flag():
    upstream_flags = _flags_from_case_labels(_parse_session_flags_body())
    # Sanity: fail loudly if the extraction itself is broken (e.g. tools/
    # agentctl's function signature changed shape) rather than silently
    # passing on an empty set.
    assert upstream_flags == {
        "--platform", "--local", "--no-share", "--as-self", "--cd", "--charge-file",
    }, f"extraction found an unexpected flag set: {upstream_flags!r}"

    mac_text = AGENTCTL_MAC.read_text()
    mac_flags = _flags_from_case_labels(mac_text)
    missing = upstream_flags - mac_flags
    assert not missing, (
        f"tools/agentctl-mac does not recognize {missing!r} from tools/agentctl's "
        "_parse_session_flags -- it will fall through to the passthrough default "
        "and leak verbatim to the platform binary, the exact bug class fixed in "
        "#1836/#1837. Add a case for it in tools/agentctl-mac (absorb, reject, or "
        "otherwise handle -- doesn't have to match tools/agentctl's own behavior "
        "exactly, just must not silently fall through)."
    )


# ---------------------------------------------------------------------------
# Codex managed daemon + one-TUI topology
#
# The Mac wrapper is single-user but must not make a separate local Codex
# app-server. These tests stub only Codex and tmux and exercise the wrapper's
# real Codex hand-off to agentctl's portable managed-session core.
# ---------------------------------------------------------------------------


def _make_unix_socket(path: Path) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(path))
    return sock


def _write_mac_codex_stubs(tmp_path: Path) -> tuple[Path, Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    tmux_state = tmp_path / "tmux-running"
    (bin_dir / "codex").write_text(
        "#!/bin/bash\n"
        "set -eu\n"
        "{ printf 'codex'; printf ' %q' \"$@\"; printf '\\n'; } >> \"$FAKE_LOG\"\n"
        "if [[ \"${1:-}\" == app-server && \"${2:-}\" == daemon && \"${3:-}\" == start ]]; then exit \"${FAKE_START_RC:-0}\"; fi\n"
        "if [[ \"${1:-}\" == app-server && \"${2:-}\" == daemon && \"${3:-}\" == version ]]; then\n"
        "  if [[ \"${FAKE_VERSION_RC:-0}\" != 0 ]]; then exit \"$FAKE_VERSION_RC\"; fi\n"
        "  if [[ -n \"${FAKE_VERSION_OUTPUT+x}\" ]]; then printf '%s\\n' \"$FAKE_VERSION_OUTPUT\"; else printf '{\\\"socketPath\\\": \\\"%s\\\"}\\n' \"$FAKE_SOCKET\"; fi\n"
        "  exit 0\n"
        "fi\n"
        "printf 'unexpected fake codex invocation\\n' >&2; exit 99\n",
        encoding="utf-8",
    )
    (bin_dir / "tmux").write_text(
        "#!/bin/bash\n"
        "set -eu\n"
        "{ printf 'tmux'; printf ' %q' \"$@\"; printf '\\n'; } >> \"$FAKE_LOG\"\n"
        "case \"${1:-}\" in\n"
        "  has-session) test -f \"$FAKE_TMUX_STATE\" ;;\n"
        "  new-session) touch \"$FAKE_TMUX_STATE\" ;;\n"
        "  set-option) exit 0 ;;\n"
        "  attach) exit 0 ;;\n"
        "  display-message) printf '%s\\n' \"${FAKE_TMUX_NAME:-other-session}\" ;;\n"
        "  *) printf 'unexpected fake tmux invocation\\n' >&2; exit 98 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    for path in bin_dir.iterdir():
        path.chmod(0o755)
    return bin_dir, log, tmux_state


def _run_managed_mac_codex(
    tmp_path: Path,
    *args: str,
    session_exists: bool = False,
    start_rc: int = 0,
    version_output: str | None = None,
    socket_is_real: bool = True,
) -> tuple[subprocess.CompletedProcess[str], str, Path]:
    with short_socket_path() as socket_path:
        return _run_managed_mac_codex_at(
            tmp_path,
            socket_path,
            *args,
            session_exists=session_exists,
            start_rc=start_rc,
            version_output=version_output,
            socket_is_real=socket_is_real,
        )


def _run_managed_mac_codex_at(
    tmp_path: Path,
    socket_path: Path,
    *args: str,
    session_exists: bool,
    start_rc: int,
    version_output: str | None,
    socket_is_real: bool,
) -> tuple[subprocess.CompletedProcess[str], str, Path]:
    sock = _make_unix_socket(socket_path) if socket_is_real else None
    if not socket_is_real:
        socket_path.write_text("not a socket", encoding="utf-8")
    try:
        bin_dir, log, tmux_state = _write_mac_codex_stubs(tmp_path)
        if session_exists:
            tmux_state.touch()
        cwd = tmp_path / "project"
        cwd.mkdir()
        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_LOG": str(log),
            "FAKE_SOCKET": str(socket_path),
            "FAKE_TMUX_STATE": str(tmux_state),
            "FAKE_START_RC": str(start_rc),
        }
        if version_output is not None:
            env["FAKE_VERSION_OUTPUT"] = version_output
        proc = subprocess.run(
            ["bash", str(AGENTCTL_MAC), "session", "luria", "--platform", "codex", "--cd", str(cwd), *args],
            capture_output=True,
            text=True,
            env=env,
        )
        return proc, log.read_text(encoding="utf-8") if log.exists() else "", cwd
    finally:
        if sock is not None:
            sock.close()


def test_short_socket_path_stays_under_the_af_unix_limit_even_with_a_long_tmpdir(tmp_path, monkeypatch):
    """The helper's socket path must not depend on tmp_path/TMPDIR length (#3292)."""
    long_tmp = tmp_path / ("x" * 120)
    long_tmp.mkdir()
    # tempfile caches its default dir, so setenv("TMPDIR") alone would be a no-op
    # once gettempdir() has run; set the cache itself so a helper that falls back
    # to the default tempdir (drops dir="/tmp") lands in the long dir and fails.
    monkeypatch.setattr(tempfile, "tempdir", str(long_tmp))
    with short_socket_path() as path:
        assert len(os.fsencode(path)) < MAX_SOCKET_PATH_BYTES
        sock = _make_unix_socket(path)  # a real bind, as macOS would do
        sock.close()
    assert not path.parent.exists()


def test_mac_codex_ensures_verified_daemon_then_starts_remote_tui_in_cwd(tmp_path):
    proc, calls, cwd = _run_managed_mac_codex(tmp_path, "-c")
    assert proc.returncode == 0, proc.stderr
    lines = calls.splitlines()
    assert lines[:2] == ["codex app-server daemon start", "codex app-server daemon version"]
    new_session = next(line for line in lines if line.startswith("tmux new-session"))
    assert f"-c {cwd}" in new_session
    assert "\\'codex\\'\\ \\'--remote\\'\\ \\'unix://" in new_session
    assert "\\'resume\\'\\ \\'--last\\'" in new_session
    assert "tmux set-option -t agent-luria mouse on" in lines
    assert "tmux attach -t agent-luria" in lines
    assert not any(line.startswith("codex --remote") for line in lines)


def test_mac_codex_reuses_existing_tui_by_attaching_without_second_session(tmp_path):
    proc, calls, _ = _run_managed_mac_codex(tmp_path, session_exists=True)
    assert proc.returncode == 0, proc.stderr
    assert "codex app-server daemon start" in calls
    assert "codex app-server daemon version" in calls
    assert "tmux new-session" not in calls
    assert "tmux set-option -t agent-luria mouse on" in calls
    assert "tmux attach -t agent-luria" in calls


def test_mac_codex_rejects_continue_against_existing_tui(tmp_path):
    proc, calls, _ = _run_managed_mac_codex(tmp_path, "-c", session_exists=True)
    assert proc.returncode != 0
    assert "already running; cannot apply new session/resume arguments" in proc.stderr
    assert "tmux new-session" not in calls
    assert "tmux attach" not in calls


def test_mac_codex_non_socket_daemon_report_fails_without_local_fallback(tmp_path):
    proc, calls, _ = _run_managed_mac_codex(tmp_path, socket_is_real=False)
    assert proc.returncode != 0
    assert "but it is not a Unix socket" in proc.stderr
    assert "codex app-server daemon start" in calls
    assert "codex app-server daemon version" in calls
    assert "tmux" not in calls
    assert "codex --remote" not in calls


def test_mac_codex_daemon_start_failure_never_launches_tui(tmp_path):
    proc, calls, _ = _run_managed_mac_codex(tmp_path, start_rc=1)
    assert proc.returncode != 0
    assert "could not ensure the managed Codex app-server" in proc.stderr
    assert calls.splitlines() == ["codex app-server daemon start"]
    assert "tmux" not in calls
