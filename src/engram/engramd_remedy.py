"""The remedy an owner's behind-schema refusal (exit 5) names (#5318 slice 2). Stdlib only.

Two axes, each detected from evidence or reported as unknown, never assumed:

  tree      `.engram-build-manifest.json` in the owner's directory -> plugin;
            a `hooks/claude/` directory there -> source.
  launcher  SYSTEMD_EXEC_PID equals this process's pid -> systemd unit;
            XPC_SERVICE_NAME is an owner label -> launchd job;
            ENGRAMD_OWNER_LAUNCHED_BY is "session-hook" -> session hook.
            INVOCATION_ID is not evidence, and neither is a SYSTEMD_EXEC_PID naming another
            process: children of any unit inherit both.

If either axis is unknown the text says `shape unknown: <axis>` and gives both generic steps.
The text never promises that the owner recovers without the second step.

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

_MIGRATE = {
    "plugin": "restart the surface daemon or reconnect the engram MCP server (/mcp in Claude Code)",
    "source": "restart whatever runs server.py or the surface daemon from this source tree",
}


def detect_tree(tree_dir) -> str | None:
    """"plugin", "source" or None. Looks in `tree_dir` only, never above it."""
    tree_dir = Path(tree_dir)
    if (tree_dir / ".engram-build-manifest.json").is_file():
        return "plugin"
    if (tree_dir / "hooks" / "claude").is_dir():
        return "source"
    return None


def detect_launcher(env, pid: int) -> str | None:
    """"unit", "launchd", "hook" or None."""
    if env.get("SYSTEMD_EXEC_PID") == str(pid):
        return "unit"
    if env.get("XPC_SERVICE_NAME", "").startswith(_LABEL_PREFIX):
        return "launchd"
    if env.get(LAUNCHED_BY_ENV) == LAUNCHED_BY_HOOK:
        return "hook"
    return None


def _home_key(home: Path, env, tree_dir) -> str | None:
    """The owner's home key from tools/engramd-owner-home-key.sh, the one derivation; None if it fails."""
    done = subprocess.run(
        ["bash", str(Path(tree_dir) / "tools" / "engramd-owner-home-key.sh"), str(home)],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
        env=dict(env), timeout=_KEY_HELPER_BOUND_SECONDS,
    )
    key = done.stdout.strip()
    return key if done.returncode == 0 and re.fullmatch(r"[0-9a-f]{8}", key) else None


def _restart_step(launcher: str | None, home: Path, env, tree_dir) -> str | None:
    """The restart command for a detected launcher; None if there is none or it cannot be named."""
    if launcher == "hook":
        return "the next session start launches it (this process has exited; nothing to kill)"
    if launcher is None:
        return None
    key = _home_key(home, env, tree_dir)
    if key is None:
        return None
    if launcher == "unit":
        return f"systemctl --user restart engramd-owner-{key}.service"
    return f"launchctl kickstart -k gui/{os.getuid()}/{_LABEL_PREFIX}{key}"


def remedy_text(store_path, *, env, pid: int, tree_dir) -> str:
    """One line: the migrating step, then the owner restart, for the detected shape."""
    tree = detect_tree(tree_dir)
    restart = _restart_step(detect_launcher(env, pid), Path(store_path).parent, env, tree_dir)
    unknown = [axis for axis, value in (("tree", tree), ("launcher", restart)) if value is None]
    if unknown:
        return (f"shape unknown: {', '.join(unknown)}. First migrate the store: restart the surface daemon "
                f"or whatever runs server.py. Then restart the owner the way it was started")
    return f"First migrate the store: {_MIGRATE[tree]}. Then restart the owner: {restart}"
