"""The registration of the seat stamp's hook (#4766): which events run it, and in which builds."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NAME = "engram-seat-stamp-hook.py"
EVENTS = {"Stop", "PostToolUse", "PostToolUseFailure", "StopFailure"}


def registered(config):
    """-> [(event, matcher, entry)] of each entry that runs the hook."""
    return [(event, group.get("matcher"), entry) for event, groups in config["hooks"].items() for group in groups
            for entry in group["hooks"] if NAME in entry["command"]]


def built(tmp_path, target):
    env = {k: v for k, v in os.environ.items() if not k.startswith("ENGRAM_")}
    done = subprocess.run([sys.executable, "-m", "tools.engine.cli", "build", "--allow-branch", "--allow-untagged", "--target", target,
                           "--tier", "essential", "--output", str(tmp_path / target)], capture_output=True, text=True, cwd=ROOT, env=env, timeout=300)
    assert done.returncode == 0, done.stderr
    found = list((tmp_path / target).rglob("hooks/hooks.json"))
    assert len(found) == 1
    return found[0]


def test_each_of_the_four_events_runs_the_hook_once_for_every_tool_and_failure():
    found = registered(json.loads((ROOT / "src/engram/hooks/hooks.json").read_text()))
    assert sorted(event for event, _, _ in found) == sorted(EVENTS)
    for _, matcher, entry in found:
        assert matcher is None
        assert entry == {"type": "command", "command": '{{PYTHON}} "${CLAUDE_PLUGIN_ROOT}/hooks/' + NAME + '"', "timeout": 5}


def test_the_claude_code_build_registers_and_ships_it(tmp_path):
    path = built(tmp_path, "claude-code")
    assert {event for event, _, _ in registered(json.loads(path.read_text()))} == EVENTS
    assert (path.parent / NAME).is_file()


def test_the_codex_build_has_neither_the_hook_nor_the_events_codex_does_not_know(tmp_path):
    path = built(tmp_path, "codex")
    config = json.loads(path.read_text())
    assert registered(config) == [] and not (path.parent / NAME).exists()
    assert not {"PostToolUseFailure", "StopFailure"} & set(config["hooks"])


@pytest.mark.parametrize("event", sorted(EVENTS))
def test_the_hook_handles_each_event_it_is_registered_for(event):
    import engram_seat_stamp as stamp
    assert event in stamp.REFRESHES or event == "StopFailure"
