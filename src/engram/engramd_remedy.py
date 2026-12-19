"""The remedy an owner's behind-schema refusal (exit 5) names (#5318 slice 2). Stdlib only.

Two axes, each detected from evidence or reported as unknown, never assumed:

  tree      `.engram-build-manifest.json` in the owner's directory -> plugin;
            a `hooks/claude/` directory there -> source.
  launcher  SYSTEMD_EXEC_PID equals this process's pid AND /proc/self/cgroup shows this home's
            engramd-owner-<key>.service under a user manager -> systemd unit;
            XPC_SERVICE_NAME equals this home's owner label -> launchd job;
            ENGRAMD_OWNER_LAUNCHED_BY is "session-hook" -> session hook.
            INVOCATION_ID is not evidence, and neither is a SYSTEMD_EXEC_PID naming another
            process: children of any unit inherit both.

An axis that is unknown says `shape unknown: <axis>` and gets the generic step; the other axis keeps
its own step. The text never promises that the owner recovers without the second step.

`remedy_text` may raise; the caller keeps its refusal and uses its own generic wording.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

LAUNCHED_BY_ENV = "ENGRAMD_OWNER_LAUNCHED_BY"  # set by _engramd_owner_hook_io.launch
LAUNCHED_BY_HOOK = "session-hook"
_LABEL_PREFIX = "com.engram.engramd-owner."
_KEY_HELPER_BOUND_SECONDS = 5.0

_CGROUP_PATH = "/proc/self/cgroup"
_CGROUP_READ_CAP = 64 * 1024

# Every step ends with a tool call: the server runs the store's setup on its first tool call, not at connect.
_MIGRATE = {
    "plugin": "reconnect the engram MCP server (/mcp in Claude Code), then call any engram tool "
              "(for example engram_stats)",
    "source": "restart server.py from this source tree, then call any engram tool",
    None: "restart whatever runs server.py, then call any engram tool",
}


def migrate_step(tree: str | None) -> str:
    """The step that migrates the store on a `detect_tree` shape (fixed text)."""
    return _MIGRATE[tree]


def detect_tree(tree_dir) -> str | None:
    """"plugin", "source" or None. Looks in `tree_dir` only, never above it."""
    tree_dir = Path(tree_dir)
    if (tree_dir / ".engram-build-manifest.json").is_file():
        return "plugin"
    if (tree_dir / "hooks" / "claude").is_dir():
        return "source"
    return None


def _home_key(home: Path, env, tree_dir, timeout: float | None = None) -> str | None:
    """The owner's home key from tools/engramd-owner-home-key.sh, the one derivation; None if it fails."""
    done = subprocess.run(
        ["bash", str(Path(tree_dir) / "tools" / "engramd-owner-home-key.sh"), str(home)],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
        env=dict(env), timeout=_KEY_HELPER_BOUND_SECONDS if timeout is None else timeout,
    )
    key = done.stdout.strip()
    return key if done.returncode == 0 and re.fullmatch(r"[0-9a-f]{8}", key) else None


def owner_unit_name(home, *, env, tree_dir, timeout: float) -> str | None:
    """This home's owner unit name, for a caller that is NOT the owner and so must not detect a shape.
    None if the key cannot be derived; raises on timeout."""
    key = _home_key(Path(home), env, tree_dir, timeout)
    return f"engramd-owner-{key}.service" if key else None


def _in_user_unit(unit: str) -> bool:
    """True iff the cgroup file shows this process inside `unit` below a `user@<uid>.service`. A file that
    cannot be read gives False, so the restart command is unknown."""
    try:
        with open(_CGROUP_PATH, encoding="utf-8", errors="replace") as fh:
            text = fh.read(_CGROUP_READ_CAP)
    except OSError:
        return False
    for line in text.splitlines():
        parts = line.partition(":")[2].partition(":")[2].split("/")
        for i, part in enumerate(parts):
            if part.startswith("user@") and part.endswith(".service"):
                return unit in parts[i + 1:]
    return False


def restart_step(store_path, *, env, pid: int, tree_dir) -> str | None:
    """The owner restart for the detected launcher; None if it cannot be detected or named.

    SYSTEMD_EXEC_PID is set by systemd 248 or later (from its documentation; the version is not checked
    here), so an owner under an older systemd reports unknown."""
    home = Path(store_path).parent
    if env.get("SYSTEMD_EXEC_PID") == str(pid):
        key = _home_key(home, env, tree_dir)
        if key is None or not _in_user_unit(f"engramd-owner-{key}.service"):
            return None
        return f"systemctl --user restart engramd-owner-{key}.service"
    label = env.get("XPC_SERVICE_NAME", "")
    if label.startswith(_LABEL_PREFIX):
        key = _home_key(home, env, tree_dir)
        if key is None or label != _LABEL_PREFIX + key:
            return None
        return f"launchctl kickstart -k gui/{os.getuid()}/{label}"
    if env.get(LAUNCHED_BY_ENV) == LAUNCHED_BY_HOOK:
        return "the next session start launches it (this process has exited; nothing to kill)"
    return None


def remedy_text(store_path, *, env, pid: int, tree_dir) -> str:
    """One line: the migrating step, then the owner restart, for the detected shape."""
    tree = detect_tree(tree_dir)
    restart = restart_step(store_path, env=env, pid=pid, tree_dir=tree_dir)
    unknown = [axis for axis, value in (("tree", tree), ("launcher", restart)) if value is None]
    shape = f"shape unknown: {', '.join(unknown)}. " if unknown else ""
    then = f"Then restart the owner: {restart}" if restart else "Then restart the owner the way it was started"
    return f"{shape}First migrate the store: {migrate_step(tree)}. {then}"
