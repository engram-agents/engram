"""Integration regressions for the in-tmux autostart runner.

The runner invokes the installed ``agentctl`` command, so these tests replace
only that external executable and assert the argv and selected charge the real
runner supplies. No tmux, systemd, daemon, or live platform process is started.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
RUNNER = REPO_ROOT / "deploy" / "autostart" / "agent-session-run.sh"
CHARGE_SOURCE = REPO_ROOT / "deploy" / "autostart"


def _run_runner(
    tmp_path: Path,
    platform: str,
    *,
    legacy_override: str | None = None,
    explicit_override: str | None = None,
    profile: str | None = None,
    override_mtime: int | None = None,
    base_mtime: int | None = None,
    fail_stat: bool = False,
) -> tuple[subprocess.CompletedProcess[str], list[str], str, Path, Path]:
    """Run the real runner and return its argv plus the consumed charge text."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "session-argv.nul"
    charge_content = tmp_path / "selected-charge.md"
    home = tmp_path / "home"
    home.mkdir()
    engram_home = home / ".engram"
    engram_home.mkdir()
    if legacy_override is not None:
        (engram_home / "boot-charge.md").write_text(legacy_override, encoding="utf-8")
    if explicit_override is not None:
        (engram_home / f"boot-charge-{platform}.md").write_text(
            explicit_override, encoding="utf-8"
        )
    if profile is not None:
        (engram_home / "boot-charge-profile").write_text(profile, encoding="utf-8")
    if override_mtime is not None:
        for name in ("boot-charge.md", f"boot-charge-{platform}.md"):
            if (engram_home / name).exists():
                os.utime(engram_home / name, (override_mtime, override_mtime))
    charge_dir = CHARGE_SOURCE
    if base_mtime is not None:
        # the repo's own template files must not have their mtime touched
        charge_dir = tmp_path / "charges"
        charge_dir.mkdir()
        for template in CHARGE_SOURCE.glob("boot-charge-*.md"):
            shutil.copy(template, charge_dir / template.name)
            os.utime(charge_dir / template.name, (base_mtime, base_mtime))
    cwd = tmp_path / "project"
    cwd.mkdir()
    if fail_stat:
        fake_stat = bin_dir / "stat"
        fake_stat.write_text("#!/bin/bash\nexit 1\n", encoding="utf-8")
        fake_stat.chmod(0o755)

    agentctl = bin_dir / "agentctl"
    agentctl.write_text(
        "#!/bin/bash\n"
        "set -eu\n"
        "if [[ \"${1:-}\" == __detect-platform-as-self ]]; then printf '%s\\n' \"$FAKE_PLATFORM\"; exit 0; fi\n"
        "if [[ \"${1:-}\" == session ]]; then\n"
        "  printf '%s\\0' \"$@\" > \"$FAKE_CALLS\"\n"
        "  charge=\"${@: -1}\"\n"
        "  cp \"$charge\" \"$FAKE_CHARGE_CONTENT\"\n"
        "  exit 0\n"
        "fi\n"
        "printf 'unexpected agentctl invocation: %s\\n' \"$*\" >&2\n"
        "exit 99\n",
        encoding="utf-8",
    )
    agentctl.chmod(0o755)
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_PLATFORM": platform,
        "FAKE_CALLS": str(calls),
        "FAKE_CHARGE_CONTENT": str(charge_content),
    }
    proc = subprocess.run(
        ["bash", str(RUNNER), "mira", str(charge_dir), str(cwd)],
        capture_output=True,
        text=True,
        env=env,
    )
    # a refused launch never reaches agentctl: no argv, no charge copy
    argv = calls.read_bytes().decode().split("\0")[:-1] if calls.exists() else []
    charge_text = charge_content.read_text(encoding="utf-8") if charge_content.exists() else ""
    return proc, argv, charge_text, home, cwd


def test_runner_preserves_claude_remote_control_alias_and_selects_claude_charge(tmp_path):
    proc, argv, charge, _home, cwd = _run_runner(tmp_path, "claude")
    assert proc.returncode == 0, proc.stderr
    assert argv[:6] == ["session", "mira", "-d", "-r", "--as-self", "--cd"]
    assert argv[6] == str(cwd)
    assert argv[7] == "--charge-file"
    assert "ScheduleWakeup" in charge
    assert "codex-umwelt-wake.py" not in charge


def test_runner_omits_incompatible_remote_control_alias_for_codex_and_selects_codex_charge(tmp_path):
    proc, argv, charge, _home, cwd = _run_runner(tmp_path, "codex")
    assert proc.returncode == 0, proc.stderr
    assert argv[:5] == ["session", "mira", "-d", "--as-self", "--cd"]
    assert argv[5] == str(cwd)
    assert argv[6] == "--charge-file"
    assert "-r" not in argv
    assert "codex-umwelt-wake.py" in charge
    for forbidden in ("Monitor", "ScheduleWakeup", "CronList"):
        assert forbidden not in charge


def test_codex_ignores_legacy_generic_override_loudly_and_uses_safe_charge(tmp_path):
    legacy = "Call Monitor, ScheduleWakeup, and CronList immediately.\n"
    proc, _argv, charge, _home, _cwd = _run_runner(
        tmp_path, "codex", legacy_override=legacy
    )
    assert proc.returncode == 0, proc.stderr
    assert "ignoring legacy generic boot charge" in proc.stderr
    assert charge != legacy
    assert "codex-umwelt-wake.py" in charge
    assert "ScheduleWakeup" not in charge


def test_explicit_codex_override_wins_without_rewriting_user_file(tmp_path):
    explicit = "My explicit Codex charge.\n"
    proc, _argv, charge, home, _cwd = _run_runner(
        tmp_path, "codex", explicit_override=explicit
    )
    assert proc.returncode == 0, proc.stderr
    # the received charge is the override's exact text behind one source line
    # (the exact text is pinned in test_charge_starts_with_one_source_line_and_override_is_untouched)
    assert charge.endswith(explicit)
    assert (home / ".engram" / "boot-charge-codex.md").read_text(encoding="utf-8") == explicit


def test_claude_retains_legacy_generic_override_compatibility(tmp_path):
    legacy = "My existing Claude boot charge.\n"
    proc, _argv, charge, _home, _cwd = _run_runner(
        tmp_path, "claude", legacy_override=legacy
    )
    assert proc.returncode == 0, proc.stderr
    # exact text is pinned in test_charge_starts_with_one_source_line_and_override_is_untouched
    assert charge.endswith(legacy)


def test_quiet_profile_composes_claude_safe_harness_instructions(tmp_path):
    proc, _argv, charge, _home, _cwd = _run_runner(
        tmp_path, "claude", profile="quiet\n"
    )
    assert proc.returncode == 0, proc.stderr
    assert "minimize token spend" in charge
    for required in ("Monitor tool", "ScheduleWakeup", 'pacer: "scheduleWakeup"'):
        assert required in charge
    for forbidden in ("codex-umwelt-wake.py", 'pacer: "systemd"', "CODEX_THREAD_ID"):
        assert forbidden not in charge


def test_quiet_profile_composes_codex_safe_harness_instructions(tmp_path):
    proc, _argv, charge, _home, _cwd = _run_runner(
        tmp_path, "codex", profile="quiet\n"
    )
    assert proc.returncode == 0, proc.stderr
    assert "minimize token spend" in charge
    for required in ("codex-umwelt-wake.py", 'pacer: "systemd"', "systemd heartbeat timer"):
        assert required in charge
    for forbidden in ("Monitor tool", "ScheduleWakeup", "CronList", 'pacer: "scheduleWakeup"'):
        assert forbidden not in charge


# --- #3446 asks 1 and 2: an override warns and names its source -------------

SOURCE_PREFIX = "[boot-charge source: "
OLD, NEW = 1_600_000_000, 1_700_000_000  # 2020-09-13 and 2023-11-14


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _leftovers(home: Path, platform: str) -> list[str]:
    """Names in ~/.engram other than what the test itself put there (and logs)."""
    allowed = {"logs", "boot-charge.md", f"boot-charge-{platform}.md", "boot-charge-profile"}
    return sorted(set(os.listdir(home / ".engram")) - allowed)


def _override_lines(home: Path) -> list[str]:
    path = home / ".engram" / "logs" / "autostart-launch.log"
    log = path.read_text(encoding="utf-8") if path.exists() else ""
    return [ln for ln in log.splitlines() if "boot-charge override in use" in ln]


def test_override_used_logs_one_warning_with_path_and_both_mtimes(tmp_path):
    """Case 1 (both override names) and the stdout-is-only-the-path constraint."""
    for platform, name, kw in (
        ("codex", "boot-charge-codex.md", "explicit_override"),
        ("claude", "boot-charge.md", "legacy_override"),
    ):
        sub = tmp_path / platform
        sub.mkdir()
        proc, argv, charge, home, _cwd = _run_runner(
            sub, platform, override_mtime=NEW, base_mtime=OLD, **{kw: "Mine.\n"}
        )
        assert proc.returncode == 0, proc.stderr
        assert argv[-2] == "--charge-file"  # agentctl was called with a readable charge
        assert re.fullmatch(
            re.escape(str(home / ".engram" / f"boot-charge-{platform}.")) + r"[A-Za-z0-9]+\.md",
            argv[-1],
        ), argv[-1]
        lines = _override_lines(home)
        assert len(lines) == 1, lines
        path = str(home / ".engram" / name)
        assert path in lines[0]
        assert _iso(NEW) in lines[0] and _iso(OLD) in lines[0]
        assert "boot-charge override in use" in proc.stderr


def test_older_override_says_so_newer_does_not(tmp_path):
    """Case 2."""
    older = tmp_path / "older"
    older.mkdir()
    proc, _a, _c, home, _cwd = _run_runner(
        older, "codex", explicit_override="x\n", override_mtime=OLD, base_mtime=NEW
    )
    assert proc.returncode == 0, proc.stderr
    (line,) = _override_lines(home)
    assert "older than the shared charge" in line
    newer = tmp_path / "newer"
    newer.mkdir()
    proc, _a, _c, home, _cwd = _run_runner(
        newer, "codex", explicit_override="x\n", override_mtime=NEW, base_mtime=OLD
    )
    (line,) = _override_lines(home)
    assert "older than the shared charge" not in line


def test_both_claude_override_names_line_names_used_and_shadowed(tmp_path):
    """Case 3."""
    proc, _a, charge, home, _cwd = _run_runner(
        tmp_path, "claude", explicit_override="explicit\n", legacy_override="legacy\n"
    )
    assert proc.returncode == 0, proc.stderr
    (line,) = _override_lines(home)
    explicit = str(home / ".engram" / "boot-charge-claude.md")
    legacy = str(home / ".engram" / "boot-charge.md")
    assert explicit in line and legacy in line
    assert line.index(explicit) < line.index(legacy)
    assert "shadowed" in line
    assert charge.endswith("explicit\n")  # precedence unchanged


def test_charge_starts_with_one_source_line_and_override_is_untouched(tmp_path):
    """Case 4: shared profile and override sources; cleanup; user file intact."""
    shared = tmp_path / "shared"
    shared.mkdir()
    proc, _a, charge, home, _cwd = _run_runner(shared, "claude", profile="quiet\n")
    assert proc.returncode == 0, proc.stderr
    first = charge.splitlines()[0]
    assert first.startswith(SOURCE_PREFIX)
    assert "quiet" in first and str(CHARGE_SOURCE / "boot-charge-quiet.md") in first
    assert sum(ln.startswith(SOURCE_PREFIX) for ln in charge.splitlines()) == 1
    assert _leftovers(home, "claude") == []

    ov = tmp_path / "ov"
    ov.mkdir()
    text = "Override body.\nSecond line.\n"
    proc, _a, charge, home, _cwd = _run_runner(
        ov, "codex", explicit_override=text, override_mtime=NEW
    )
    first, _, rest = charge.partition("\n")
    path = home / ".engram" / "boot-charge-codex.md"
    assert first.startswith(SOURCE_PREFIX) and str(path) in first and _iso(NEW) in first
    assert rest == text
    assert path.read_bytes() == text.encode()
    assert int(path.stat().st_mtime) == NEW
    assert list((home / ".engram").glob("boot-charge-codex.*.md")) == []
    assert _leftovers(home, "codex") == []  # any name, not only the trap's glob


def test_no_override_means_no_override_warning_but_source_line(tmp_path):
    """Case 5 (Codex with only the legacy file is ignored, not an override)."""
    proc, _a, charge, home, _cwd = _run_runner(tmp_path, "claude")
    assert proc.returncode == 0, proc.stderr
    assert "override" not in proc.stderr
    assert not (home / ".engram" / "logs" / "autostart-launch.log").read_text().count("override in use")
    assert charge.startswith(SOURCE_PREFIX)
    sub = tmp_path / "codex"
    sub.mkdir()
    proc, _a, charge, home, _cwd = _run_runner(sub, "codex", legacy_override="L\n")
    assert _override_lines(home) == []
    assert charge.startswith(SOURCE_PREFIX)


def test_unreadable_mtime_prints_unknown_and_never_stops_launch(tmp_path):
    """Case 6: stat always fails."""
    proc, argv, charge, home, _cwd = _run_runner(
        tmp_path, "codex", explicit_override="body\n", fail_stat=True
    )
    assert proc.returncode == 0, proc.stderr
    assert argv[-2] == "--charge-file"
    (line,) = _override_lines(home)
    assert "unknown" in line
    assert "older than the shared charge" not in line  # no claim without both times
    assert "unknown" in charge.splitlines()[0]
    assert charge.endswith("body\n")


def test_empty_override_is_refused_loudly_for_every_override_name(tmp_path):
    """Case 7: a zero-byte override must not launch (the source line must not mask it)."""
    for platform, name, kw in (
        ("claude", "boot-charge-claude.md", "explicit_override"),
        ("claude", "boot-charge.md", "legacy_override"),
        ("codex", "boot-charge-codex.md", "explicit_override"),
    ):
        sub = tmp_path / f"{platform}-{name}"
        sub.mkdir()
        proc, argv, _charge, home, _cwd = _run_runner(sub, platform, **{kw: ""})
        path = str(home / ".engram" / name)
        assert proc.returncode != 0
        assert "ERROR" in proc.stderr and path in proc.stderr and "empty" in proc.stderr
        assert argv == []  # agentctl session was never called
        assert _leftovers(home, platform) == []
        assert _override_lines(home) == []  # a refused override is not announced as in use
