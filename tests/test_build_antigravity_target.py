"""Tests for the ``antigravity`` build target (#3074).

The bundle shape follows the vendor's plugin docs: a manifest at
``.antigravity-plugin/plugin.json`` with no keys outside the vendor schema, a
root ``mcp_config.json``, a root ``hooks.json`` in the vendor's native format
(the model record hook and the context hook), no Claude Code ``.mcp.json`` or
``hooks/hooks.json``, no agents and no output styles. Skills that name Claude
Code things carry a note. The F10 tests cover the build side of the model
record.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys

import pytest

from tools.engine import build as engine

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MANIFEST = os.path.join(REPO_ROOT, "src", "build", "packaging", "tiers.json")

SCHEMA_URL = "https://antigravity.google/schemas/v1/plugin.json"

# The property names of the vendor's manifest schema (additionalProperties: false).
VENDOR_MANIFEST_KEYS = {
    "$schema", "name", "displayName", "description", "version", "disabled",
    "logo", "suggestedPrompts", "skills", "author", "homepage", "repository",
    "license", "keywords", "extensions",
}

# This test's own copy of the token table, in table order. It is checked
# against the profile, and matched with this file's own rules.
NAMES = [
    "ScheduleWakeup", "CronCreate", "CronList", "CronDelete", "TaskCreate",
    "TaskUpdate", "TaskList", "TaskStop", "SendMessage", "AskUserQuestion",
    "EnterPlanMode", "ExitPlanMode", "TodoWrite", "Monitor", "ToolSearch",
    "Agent", "WebFetch", "WebSearch", "subagent_type", "run_in_background",
    "CLAUDE_PLUGIN_ROOT", "CLAUDE_PROJECT_DIR", "CLAUDE_CODE_SESSION_ID",
    "~/.claude/", "/loop", "/reload-plugins",
]
TOOL_ONLY = {"Agent"}

NOTE_PREFIX = (
    "> Written for Claude Code. This harness's documentation does not list "
    "these names as its own: "
)


def _expected_names(text: str) -> list[str]:
    """The table names a skill text uses, found without the build's matcher."""
    words = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text))
    found = []
    for name in NAMES:
        if name in TOOL_ONLY:
            forms = (f"`{name}`", f"`{name}(")
            bare = re.search(rf"\b{name}(\(|[ -]tool\b)", text)
            hit = any(f in text for f in forms) or bare is not None
        elif name.startswith("/"):
            # a slash command stands alone; inside a file path it does not
            tokens = re.split(r"[\s`()\[\]{},;:'\"*|<>]+", text)
            hit = name in (t.rstrip(".!?") for t in tokens)
        elif name.startswith("~"):
            hit = name in text
        else:
            hit = name in words
        if hit:
            found.append(name)
    return found


RECORD_HOOK = "engram-agy-model-record.py"
RECORD_REPORT = "engram-model-record-report.py"
RECORD_COMMAND = f'"$HOME/.engram/venv/bin/python3" -B ./hooks/{RECORD_HOOK}'
CONTEXT_HOOK = "engram-agy-context.py"
CONTEXT_COMMAND = f'"$HOME/.engram/venv/bin/python3" -B ./hooks/{CONTEXT_HOOK}'


def _context_hooks(prefix: str = "") -> dict:
    return {
        event: [{"type": "command", "command": f"{prefix}{CONTEXT_COMMAND} {event}", "timeout": timeout}]
        for event, timeout in (("SessionStart", 55), ("PreInvocation", 20))
    }


def _hooks_json(command: str) -> dict:
    return {
        "engram-model-record": {"PostToolUse": [{
            "matcher": "call_mcp_tool|mcp_.*",
            "hooks": [{"type": "command", "command": command, "timeout": 10}],
        }]},
        "engram-context": _context_hooks(),
    }


def _build(out: str, target: str = "antigravity", tier: str = "convenience", **kw) -> str:
    engine.build_plugin(
        repo_root=REPO_ROOT, plugin_root=out, tier=tier, target=target, **kw
    )
    return out


def _read(path: str) -> str:
    with open(path, encoding="utf-8", newline="") as f:
        return f.read()


def _json(path: str):
    return json.loads(_read(path))


def _skills(root: str) -> set[str]:
    return set(os.listdir(os.path.join(root, "skills")))


def _hook_scripts(root: str) -> set[str]:
    return {
        f for f in os.listdir(os.path.join(root, "hooks"))
        if f.endswith((".py", ".sh"))
    }


@pytest.fixture(scope="module")
def bundles(tmp_path_factory):
    """(antigravity, claude-code) convenience bundles."""
    base = tmp_path_factory.mktemp("agy")
    return (
        _build(str(base / "agy")),
        _build(str(base / "cc"), target="claude-code"),
    )


# ---------------------------------------------------------------------------
# generated files
# ---------------------------------------------------------------------------


def test_plugin_manifest_shape(bundles):
    agy, _ = bundles
    manifest = _json(os.path.join(agy, ".antigravity-plugin", "plugin.json"))
    assert set(manifest) == {"$schema", "name", "version", "description"}
    assert set(manifest) <= VENDOR_MANIFEST_KEYS
    assert manifest["$schema"] == SCHEMA_URL
    assert manifest["name"] == "engram"
    assert manifest["version"] == _json(os.path.join(agy, "plugin.json"))["version"]
    assert manifest["description"]


def test_mcp_config_shape_without_engram_home(bundles):
    agy, _ = bundles
    assert _json(os.path.join(agy, "mcp_config.json")) == {
        "mcpServers": {
            "engram": {
                "command": "bash",
                "args": ["${PLUGIN_ROOT}/launch-engram-server.sh"],
            }
        }
    }


def test_mcp_config_env_with_engram_home(tmp_path):
    agy = _build(str(tmp_path / "out"), engram_home="/srv/engram-home")
    server = _json(os.path.join(agy, "mcp_config.json"))["mcpServers"]["engram"]
    assert server["env"] == {"ENGRAM_HOME": "/srv/engram-home"}
    assert set(server) == {"command", "args", "env"}


def test_no_claude_plugin_root_in_generated_files(bundles):
    agy, _ = bundles
    for rel in (".antigravity-plugin/plugin.json", "mcp_config.json"):
        assert "CLAUDE_PLUGIN_ROOT" not in _read(os.path.join(agy, rel)), rel


def test_generated_files_are_recorded(bundles):
    agy, _ = bundles
    record = _json(os.path.join(agy, ".engram-build-manifest.json"))
    assert record["target"] == "antigravity"
    shipped = record["shipped_paths"]
    assert ".antigravity-plugin/plugin.json" in shipped
    assert "mcp_config.json" in shipped
    assert "hooks/hooks.json" not in shipped
    assert not [p for p in shipped if p.startswith(("agents/", "output-styles/"))]


# ---------------------------------------------------------------------------
# what is and is not in the bundle
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tier", ["essential", "convenience", "dev"])
def test_absent_and_present(tmp_path, tier):
    agy = _build(str(tmp_path / "agy"), tier=tier)
    cc = _build(str(tmp_path / "cc"), target="claude-code", tier=tier)
    for rel in (".mcp.json", "hooks/hooks.json", "agents", "output-styles"):
        assert not os.path.exists(os.path.join(agy, rel)), rel
    for rel in ("launch-engram-server.sh", "plugin.json", "platform.json"):
        assert os.path.isfile(os.path.join(agy, rel)), rel
    claude_code_only = {"engram-seat-stamp-hook.py"}
    assert claude_code_only <= _hook_scripts(cc)
    assert _hook_scripts(agy) == _hook_scripts(cc) - claude_code_only | {RECORD_HOOK, CONTEXT_HOOK}
    assert _hook_scripts(agy)
    assert _skills(agy) == _skills(cc)


def test_hooks_skip_is_logged_once(tmp_path, capsys):
    _build(str(tmp_path / "out"))
    lines = [
        line for line in capsys.readouterr().out.splitlines()
        if "consistency check skipped" in line
    ]
    assert len(lines) == 1, lines


# ---------------------------------------------------------------------------
# skill notes
# ---------------------------------------------------------------------------


def test_profile_table_matches_this_test():
    profile = engine.load_platform_profile(REPO_ROOT, "antigravity")
    table = profile["unavailable_names"]
    assert [e if isinstance(e, str) else e["name"] for e in table] == NAMES
    assert {e["name"] for e in table if not isinstance(e, str) and e.get("tool_only")} == TOOL_ONLY


def test_note_is_on_exactly_the_matching_skills(bundles):
    agy, cc = bundles
    affected, clean = set(), set()
    for skill in sorted(_skills(agy)):
        source = _read(os.path.join(cc, "skills", skill, "SKILL.md"))
        built = _read(os.path.join(agy, "skills", skill, "SKILL.md"))
        names = _expected_names(source)
        if not names:
            clean.add(skill)
            assert built == source, skill
            continue
        affected.add(skill)
        assert source.startswith("---\n"), skill
        end = source.index("\n---\n", 3) + len("\n---\n")
        note = NOTE_PREFIX + ", ".join(names) + ".\n"
        assert built == source[:end] + note + source[end:], skill
    assert affected, "no skill matched the table"
    assert clean, "every skill matched the table"


def test_names_the_vendor_documents_stay_out_of_the_table():
    table = engine.load_platform_profile(REPO_ROOT, "antigravity")["unavailable_names"]
    listed = {e if isinstance(e, str) else e["name"] for e in table}
    # The vendor documents these as its own commands, so do not add them back.
    assert not listed & {"/compact", "/mcp", "/plugin", "/context"}


@pytest.mark.parametrize(
    "skill, names",
    [
        ("engram-sleep", ["Monitor", "run_in_background"]),
        ("engram-deep-research", ["WebFetch", "WebSearch", "/loop"]),
        ("engram-trust-tier", ["CLAUDE_CODE_SESSION_ID"]),
    ],
)
def test_built_skill_note_lists_names(bundles, skill, names):
    agy, _ = bundles
    built = _read(os.path.join(agy, "skills", skill, "SKILL.md"))
    notes = [line for line in built.splitlines() if line.startswith(NOTE_PREFIX)]
    assert len(notes) == 1, skill
    listed = notes[0][len(NOTE_PREFIX):].rstrip(".").split(", ")
    assert set(names) <= set(listed), listed


@pytest.mark.parametrize(
    "text, expected",
    [
        ("The Agent (a person) replied.", []),
        ("Monitor the run.", ["Monitor"]),
        ("monitor the run.", []),
        ("Use `Monitor` here.", ["Monitor"]),
        ("Use the Monitor tool.", ["Monitor"]),
        ("Agent(subagent_type='x')", ["Agent", "subagent_type"]),
        ("skills/loop and tools/reload-plugins are paths", []),
        ("see /loop.md and /reload-plugins.py", []),
        ("run /loop. Then `/reload-plugins` again", ["/loop", "/reload-plugins"]),
        ("run /compact, /mcp, /plugin and /context", []),
        ("`/loop`", ["/loop"]),
        ("a /loop prompt", ["/loop"]),
        ("~/.engram/loop-mode.json", []),
        ("$HOME/.engram}/loop-scratch.md", []),
        ("/loop-mode.json", []),
        ("in ~/.claude/CLAUDE.md under ${CLAUDE_PLUGIN_ROOT}", ["CLAUDE_PLUGIN_ROOT", "~/.claude/"]),
        ("MyTodoWriter and TaskCreated", []),
        ("MyTodoWrite", []),
        ("an Agent-tool call", ["Agent"]),
    ],
)
def test_build_matcher_cases(text, expected):
    table = engine.load_platform_profile(REPO_ROOT, "antigravity")["unavailable_names"]
    assert engine.find_unavailable_names(text, table) == expected


# ---------------------------------------------------------------------------
# refusals
# ---------------------------------------------------------------------------


def test_unknown_target_refused_by_build_plugin(tmp_path, monkeypatch):
    # A profile exists for it, so only the missing build arm can refuse.
    monkeypatch.setattr(
        engine, "load_platform_profile", lambda *_a: {"platform": "nonesuch"}
    )
    out = tmp_path / "out"
    out.mkdir()
    (out / "keep").write_text("x")
    with pytest.raises(RuntimeError, match="Unknown target"):
        _build(str(out), target="nonesuch")
    assert sorted(os.listdir(out)) == ["keep"]


def _cli(*args: str) -> "subprocess.CompletedProcess":
    return subprocess.run(
        [sys.executable, "-m", "tools.engine.cli", "build",
         "--allow-branch", "--allow-untagged", *args],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120,
    )


def test_cli_refuses_unknown_target(tmp_path):
    result = _cli("--target", "nonesuch", "--output", str(tmp_path / "out"))
    assert result.returncode == 1
    assert "Unknown --target" in result.stderr
    assert "antigravity" in result.stderr
    assert not (tmp_path / "out").exists()


def test_cli_accepts_antigravity(tmp_path):
    result = _cli("--target", "antigravity", "--output", str(tmp_path / "out"))
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "out" / "mcp_config.json").is_file()


def test_cli_help_names_antigravity():
    assert "antigravity" in _cli("--help").stdout


@pytest.mark.parametrize("typo", ["agent/", "agent", "hooks/hook.json", "output-style/"])
def test_exclude_entry_matching_nothing_is_an_error(tmp_path, monkeypatch, typo):
    real = engine.load_platform_profile

    def with_typo(repo_root, target):
        profile = real(repo_root, target)
        profile["exclude"] = profile["exclude"] + [typo]
        return profile

    monkeypatch.setattr(engine, "load_platform_profile", with_typo)
    with pytest.raises(RuntimeError, match="matches nothing"):
        _build(str(tmp_path / "out"))


def test_exclude_entry_matching_only_the_manifest_path_is_honoured():
    entry = {"path": "agents/helper.md", "dest": "elsewhere/helper.md"}
    kept, dropped = engine.apply_exclude(
        {"mechanisms": [entry]}, [entry], ["agents/"]
    )
    assert kept == []
    assert dropped == {"agents/helper.md"}


def test_exclude_entry_matching_only_the_destination_is_honoured():
    entry = {"path": "elsewhere/helper.md", "dest": "agents/helper.md"}
    kept, dropped = engine.apply_exclude(
        {"mechanisms": [entry]}, [entry], ["agents/"]
    )
    assert kept == []
    assert dropped == {"elsewhere/helper.md"}


def test_note_on_a_skill_without_frontmatter_is_refused(tmp_path):
    skill = tmp_path / "bare" / "SKILL.md"
    skill.parent.mkdir()
    skill.write_bytes(b"Monitor the run.\n")
    with pytest.raises(RuntimeError, match="no frontmatter"):
        engine.add_skill_notes(str(tmp_path), ["Monitor"])
    assert skill.read_bytes() == b"Monitor the run.\n"


def test_missing_hooks_json_still_fails_for_claude_code(tmp_path, monkeypatch):
    real = engine.check_hooks_consistency

    def delete_then_check(plugin_root):
        os.remove(os.path.join(plugin_root, "hooks", "hooks.json"))
        return real(plugin_root)

    monkeypatch.setattr(engine, "check_hooks_consistency", delete_then_check)
    with pytest.raises(FileNotFoundError):
        _build(str(tmp_path / "out"), target="claude-code")


# ---------------------------------------------------------------------------
# F10: the model record's hooks.json and manifest entries
# ---------------------------------------------------------------------------


def test_f10_exact_hooks_json(bundles):
    agy, _ = bundles
    assert _json(os.path.join(agy, "hooks.json")) == _hooks_json(RECORD_COMMAND)
    record = _json(os.path.join(agy, ".engram-build-manifest.json"))
    assert "hooks.json" in record["shipped_paths"]
    for rel in ("hooks.json", f"hooks/{RECORD_HOOK}", f"tools/{RECORD_REPORT}"):
        assert os.path.isfile(os.path.join(agy, rel)), rel


@pytest.mark.parametrize("tier", ["essential", "dev"])
def test_f10_record_files_ship_in_every_tier(tmp_path, tier):
    agy = _build(str(tmp_path / "out"), tier=tier)
    assert os.path.isfile(os.path.join(agy, "hooks", RECORD_HOOK))
    assert os.path.isfile(os.path.join(agy, "tools", RECORD_REPORT))


def test_f10_engram_home_reaches_the_hook_through_sh(tmp_path):
    home = tmp_path / "a home with 'quote' and $HOME and space"
    home.mkdir()
    agy = _build(str(tmp_path / "out"), tier="essential", engram_home=str(home))
    command = _json(os.path.join(agy, "hooks.json"))["engram-model-record"]["PostToolUse"][0]["hooks"][0]["command"]
    assert command == f"ENGRAM_HOME={shlex.quote(str(home))} {RECORD_COMMAND}"
    assert _json(os.path.join(agy, "hooks.json"))["engram-context"] == _context_hooks(
        f"ENGRAM_HOME={shlex.quote(str(home))} ")
    server = _json(os.path.join(agy, "mcp_config.json"))["mcpServers"]["engram"]
    assert server["env"] == {"ENGRAM_HOME": str(home)}

    # the command names the venv python under $HOME: stand one in
    python = tmp_path / "user" / ".engram" / "venv" / "bin" / "python3"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in ("ENGRAM_HOME", "CLAUDE_PLUGIN_ROOT")}
    env["HOME"] = str(tmp_path / "user")
    payload = {"toolCall": {"id": "c", "name": "mcp_engram_engram_ask"},
               "result": json.dumps({"question_id": "qu_7001"}), "modelName": "claude-opus-4-8"}
    proc = subprocess.run(["sh", "-c", command], input=json.dumps(payload), capture_output=True,
                          text=True, cwd=agy, env=env, timeout=60)
    assert (proc.returncode, proc.stdout.strip()) == (0, "{}"), proc.stderr
    line = json.loads((home / "model-record" / "agy.jsonl").read_text())
    assert line["node_id"] == "qu_7001"


@pytest.mark.parametrize("bad", ["", "relative/home", "~/home", "/a\nhome", "/a\x7fhome", "/a\x85home"],
                         ids=["empty", "relative", "tilde", "newline", "del", "c1"])
def test_f10_bad_engram_home_is_refused(tmp_path, bad):
    out = tmp_path / "out"
    out.mkdir()
    (out / "keep").write_text("x")
    with pytest.raises(RuntimeError, match="engram-home"):
        _build(str(out), engram_home=bad)
    assert sorted(os.listdir(out)) == ["keep"]


def test_f10_build_fails_when_the_script_is_missing(tmp_path):
    manifest = engine.load_manifest(MANIFEST)
    manifest["mechanisms"] = [e for e in manifest["mechanisms"] if not e["path"].endswith(RECORD_HOOK)]
    with pytest.raises(RuntimeError, match=RECORD_HOOK):
        _build(str(tmp_path / "out"), manifest=manifest)


@pytest.mark.parametrize("command", ["true", '"$HOME/.engram/venv/bin/python3" -B ./hook.py'])
def test_f10_build_fails_when_no_command_names_a_hook(tmp_path, monkeypatch, command):
    monkeypatch.setattr(engine, "antigravity_hook_command", lambda *_a: command)
    with pytest.raises(RuntimeError, match="names no hook"):
        _build(str(tmp_path / "out"))


def test_f10_gate_reads_commands_at_any_depth(tmp_path):
    (tmp_path / "hooks").mkdir()
    (tmp_path / "hooks" / "present.py").write_text("")
    data = {"a": {"b": [{"c": [{"command": "./hooks/present.py"}, {"command": "./hooks/absent.sh"}]}]}}
    (tmp_path / "hooks.json").write_text(json.dumps(data))
    assert engine.check_native_hooks(str(tmp_path), "hooks.json") == ["absent.sh"]


@pytest.mark.parametrize("targets", [["antigravty"], ["antigravity", "nonesuch"], "antigravity", []],
                         ids=["typo", "one-unknown", "not-a-list", "empty"])
def test_f10_bad_targets_entry_is_an_error(tmp_path, targets):
    manifest = engine.load_manifest(MANIFEST)
    entry = next(e for e in manifest["mechanisms"] if e["path"].endswith(RECORD_HOOK))
    entry["targets"] = targets
    out = tmp_path / "out"
    out.mkdir()
    (out / "keep").write_text("x")
    with pytest.raises(RuntimeError, match="targets"):
        # for another target too: a wrong name must not just drop the file
        _build(str(out), target="claude-code", manifest=manifest)
    assert sorted(os.listdir(out)) == ["keep"]


def test_f10_bad_targets_are_an_error_at_a_tier_that_leaves_the_entry_out(tmp_path):
    manifest = engine.load_manifest(MANIFEST)
    entry = next(e for e in manifest["mechanisms"] if e["path"].endswith(RECORD_HOOK))
    entry["targets"], entry["tier"] = ["antigravty"], "convenience"
    with pytest.raises(RuntimeError, match="targets"):
        _build(str(tmp_path / "out"), tier="essential", manifest=manifest)


@pytest.mark.parametrize("target", ["claude-code", "codex"])
def test_f10_other_targets_lack_the_record_files(tmp_path, target):
    out = _build(str(tmp_path / "out"), target=target, tier="dev")
    for rel in (f"hooks/{RECORD_HOOK}", f"tools/{RECORD_REPORT}", "hooks.json"):
        assert not os.path.exists(os.path.join(out, rel)), rel
    shipped = _json(os.path.join(out, ".engram-build-manifest.json"))["shipped_paths"]
    assert not [p for p in shipped if RECORD_HOOK in p or RECORD_REPORT in p]
    assert RECORD_HOOK not in _read(os.path.join(out, "hooks", "hooks.json"))
