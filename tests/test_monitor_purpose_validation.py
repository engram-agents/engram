"""Tests for --purpose key validation in monitor shell scripts (#1307).

Verifies:
  1. forum-mention-monitor rejects purpose key with metacharacter (.) → exit 1
  2. forum-mention-monitor rejects purpose key with spaces → exit 1
  3. forum-mention-monitor accepts alphanumeric+hyphen+underscore key → not a validation exit

The "accepts valid key" test confirms the exit is NOT about --purpose validation
(the script proceeds past that gate before failing for an unrelated reason like
a missing config.json or no forum server — a different error, a different message).

(The collab-letter-monitor.sh coverage that used to live here was removed in
#2857 step 2, alongside the script itself — dead code, retired by the
2026-06-28 UCS cutover to forum DMs.)
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_FORUM_MONITOR = _REPO_ROOT / "src" / "engram" / "tools" / "forum-mention-monitor.sh"


def _run(script: Path, args: list[str], env: dict | None = None, timeout: float = 5.0):
    """Run a monitor script with given args; return (returncode, stderr_text).

    Returns (-1, stderr_so_far) on timeout — used by valid-key tests where the
    monitor enters its retry loop instead of exiting.
    """
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    # Prevent the reap step from touching any live monitors during tests.
    merged_env["COLLAB_MONITOR_NO_REAP"] = "1"
    try:
        proc = subprocess.run(
            ["bash", str(script)] + args,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=merged_env,
        )
        return proc.returncode, proc.stderr
    except subprocess.TimeoutExpired as exc:
        stderr = (exc.stderr or b"").decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return -1, stderr


# ---------------------------------------------------------------------------
# forum-mention-monitor.sh
# ---------------------------------------------------------------------------

def test_forum_monitor_rejects_metachar_in_purpose():
    """forum-mention-monitor: '.' in purpose key → exit 1, validation message."""
    rc, stderr = _run(_FORUM_MONITOR, ["--purpose", "bad.key"])
    assert rc == 1, f"Expected exit 1, got {rc}. stderr: {stderr!r}"
    assert "[a-zA-Z0-9_-]" in stderr or "alphanumeric" in stderr or "must contain" in stderr, (
        f"Expected validation error in stderr. Got: {stderr!r}"
    )


def test_forum_monitor_rejects_space_in_purpose():
    """forum-mention-monitor: space in purpose key → exit 1, validation message."""
    rc, stderr = _run(_FORUM_MONITOR, ["--purpose", "key with spaces"])
    assert rc == 1, f"Expected exit 1, got {rc}. stderr: {stderr!r}"
    assert "[a-zA-Z0-9_-]" in stderr or "alphanumeric" in stderr or "must contain" in stderr, (
        f"Expected validation error in stderr. Got: {stderr!r}"
    )


def test_forum_monitor_accepts_valid_purpose_key(tmp_path):
    """forum-mention-monitor: alphanumeric+hyphen+underscore purpose key passes validation.

    The forum-monitor enters a curl-retry loop when the forum is unreachable,
    so it never exits cleanly — the test times out intentionally (rc == -1).
    A timeout proves the script passed validation and reached the monitoring loop.
    An immediate exit-1 with the validation message would be a regression.
    """
    rc, stderr = _run(
        _FORUM_MONITOR,
        ["--purpose", "valid-key_123"],
        timeout=2.0,
    )
    # rc == -1 (timeout) is the expected success: script is alive in the retry loop.
    # rc == 1 with a validation message would be a bug.
    assert "[a-zA-Z0-9_-]" not in stderr and "must contain" not in stderr, (
        f"Got purpose-validation error for a valid key. stderr: {stderr!r}"
    )


# ---------------------------------------------------------------------------
# One rule, three places (#5378): monitor-supervisor.py refuses at startup what
# the two forum monitors would refuse, instead of restarting them forever.
# ---------------------------------------------------------------------------

_UPDATES_MONITOR = _REPO_ROOT / "src" / "engram" / "tools" / "forum-updates-monitor.sh"
_SUPERVISOR = _REPO_ROOT / "src" / "engram" / "tools" / "monitor-supervisor.py"

_ACCEPTED = ["default", "collab-loop", "valid-key_123", "A", "0", "_", "x-"]
_REFUSED = ["", " ", "key with spaces", "bad.key", "a/b", "a*", "a,b", "a$b",
            "é", "collab-loopé", "ａ", "١", "a\n", "a\tb"]


def _isolated_env(tmp_path: Path, locale: str) -> dict:
    return {
        "HOME": str(tmp_path), "ENGRAM_HOME": str(tmp_path / "engram"),
        "TMPDIR": str(tmp_path), "FORUM_URL": "http://127.0.0.1:1",
        "LC_ALL": locale,
    }


@pytest.mark.parametrize("locale", ["C", "C.UTF-8"])
@pytest.mark.parametrize("value", _REFUSED)
@pytest.mark.parametrize("script", [_FORUM_MONITOR, _UPDATES_MONITOR],
                         ids=["mention", "updates"])
def test_scripts_refuse_table(tmp_path, script, value, locale):
    rc, stderr = _run(script, ["--purpose", value],
                      env=_isolated_env(tmp_path, locale))
    assert rc == 1, f"{value!r}: rc={rc} stderr={stderr!r}"
    assert "must contain only" in stderr or "requires a value" in stderr


@pytest.mark.parametrize("value", _ACCEPTED)
@pytest.mark.parametrize("script", [_FORUM_MONITOR, _UPDATES_MONITOR],
                         ids=["mention", "updates"])
def test_scripts_accept_table(tmp_path, script, value):
    rc, stderr = _run(script, ["--purpose", value],
                      env=_isolated_env(tmp_path, "C"), timeout=1.0)
    assert "must contain only" not in stderr and "requires a value" not in stderr
    assert rc == -1, f"{value!r} should reach the poll loop: rc={rc} {stderr!r}"


def _supervisor_argv(tmp_path: Path, extra: list[str]) -> list[str]:
    """Supervisor whose three children each only leave a marker file."""
    child = tmp_path / "child.sh"
    child.write_text(
        "#!/bin/sh\n"
        f'echo "$2" > "{tmp_path}/started-$$"\n'
        "exec sleep 30\n")
    child.chmod(0o755)
    return [
        sys.executable, str(_SUPERVISOR),
        "--updates-script", str(child), "--mention-script", str(child),
        "--bell-cmd-json", json.dumps([str(child), "--purpose", "bell"]),
        "--pidfile", str(tmp_path / "sup.pid"),
        "--status-file", str(tmp_path / "status.json"),
    ] + extra


@pytest.mark.parametrize("value", _REFUSED)
def test_supervisor_refuses_table_and_starts_nothing(tmp_path, value):
    proc = subprocess.run(
        _supervisor_argv(tmp_path, [f"--purpose={value}"]),
        capture_output=True, text=True, timeout=6,
        env=dict(os.environ, **_isolated_env(tmp_path, "C.UTF-8")),
    )
    assert proc.returncode == 2, proc.stderr
    lines = proc.stderr.splitlines()
    assert len(lines) == 1, proc.stderr
    assert "[a-zA-Z0-9_-]" in lines[0] and ascii(value) in lines[0]
    assert not list(tmp_path.glob("started-*"))
    assert not (tmp_path / "sup.pid").exists()


@pytest.mark.parametrize("value", [None] + _ACCEPTED)
def test_supervisor_accepts_table_and_starts_all_children(tmp_path, value):
    extra = [] if value is None else [f"--purpose={value}"]
    proc = subprocess.Popen(
        _supervisor_argv(tmp_path, extra),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=dict(os.environ, **_isolated_env(tmp_path, "C")),
        start_new_session=True,
    )
    try:
        want = sorted(["bell"] + [value or "collab-loop"] * 2)
        got: list[str] = []
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and got != want:
            got = sorted(f.read_text().strip()
                         for f in tmp_path.glob("started-*"))
            time.sleep(0.05)
        assert got == want
    finally:
        os.killpg(proc.pid, signal.SIGKILL)  # the group this test created
        proc.wait(timeout=5)


def test_check_ignores_a_refused_purpose_and_starts_nothing(tmp_path):
    proc = subprocess.run(
        _supervisor_argv(tmp_path, ["--check", "--purpose=bad value"]),
        capture_output=True, text=True, timeout=6,
        env=dict(os.environ, **_isolated_env(tmp_path, "C")),
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert proc.stdout.startswith("CHECK FAIL supervisor not armed")
    assert not list(tmp_path.glob("started-*"))


def test_refused_purpose_does_not_reap_the_running_supervisor(tmp_path):
    """The refusal comes before the stale-supervisor reap, so a mistyped
    re-arm cannot take down a healthy instance."""
    first = subprocess.Popen(
        _supervisor_argv(tmp_path, []),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=dict(os.environ, **_isolated_env(tmp_path, "C")),
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 10
        while (time.monotonic() < deadline
               and len(list(tmp_path.glob("started-*"))) < 3):
            time.sleep(0.05)
        assert len(list(tmp_path.glob("started-*"))) == 3
        second = subprocess.run(
            _supervisor_argv(tmp_path, ["--purpose=bad value"]),
            capture_output=True, timeout=10,
            env=dict(os.environ, **_isolated_env(tmp_path, "C")),
        )
        assert second.returncode == 2, second.stderr
        time.sleep(0.5)
        assert first.poll() is None
    finally:
        os.killpg(first.pid, signal.SIGKILL)  # the group this test created
        first.wait(timeout=5)
