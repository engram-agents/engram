"""#5182 Part 1: the installer lists the self-reload mod in the local marketplace, switched off.

The mod (tools/engram-selfreload) is a Claude Code mod. When the built tree carries it and the
target is claude-code, marketplace.json gets a second plugins entry for it. The installer never
writes an enabled value, a pluginConfigs block or an enabledPlugins entry for it: a person
switches it on.
"""

import hashlib
import json
import subprocess

from test_install_local_marketplace import (  # noqa: F401  (harness is REUSED, not copied; the autouse fixture applies here too)
    INSTALLER,
    REPO_ROOT,
    _env,
    _isolate_login_home,
    _login_home,
    _write_fake_plugin,
)

MOD_PLUGIN_JSON = {
    "name": "engram-selfreload",
    "version": "0.1.0",
    "userConfig": {"enabled": {"type": "boolean", "default": False}},
}


def _build(tmp_path, *, with_mod, platform="claude-code"):
    build_root = tmp_path / "build" / "plugin"
    _write_fake_plugin(build_root, platform=platform)
    if with_mod:
        mod = build_root / "tools" / "engram-selfreload" / ".claude-plugin"
        mod.mkdir(parents=True)
        (mod / "plugin.json").write_text(json.dumps(MOD_PLUGIN_JSON))
    return build_root


def _install(tmp_path, build_root, target="claude-code"):
    subprocess.run(
        ["bash", str(INSTALLER), "--target", target, "--skip-build", "--skip-add",
         "--allow-branch", "--allow-untagged"],
        cwd=REPO_ROOT,
        env=_env(tmp_path, ENGRAM_BUILD_DIR=build_root),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    path = tmp_path / "marketplace" / ".claude-plugin" / "marketplace.json"
    return json.loads(path.read_text())


def _names(manifest):
    return [p["name"] for p in manifest["plugins"]]


def test_1_mod_listed_and_source_inside_installed_tree(tmp_path):
    manifest = _install(tmp_path, _build(tmp_path, with_mod=True))
    assert _names(manifest) == ["engram", "engram-selfreload"]
    entry = manifest["plugins"][1]
    market = tmp_path / "marketplace"
    resolved = (market / entry["source"]).resolve()
    assert resolved.is_relative_to((market / "plugins" / "engram").resolve())
    assert (resolved / ".claude-plugin" / "plugin.json").is_file()
    assert entry["version"] == "0.1.0"
    assert entry["category"] == "development"
    assert entry["author"] == {"name": "engram-agents"}


def test_2_no_mod_folder_lists_only_engram(tmp_path):
    # A seat that installed the mod and then rebuilds without it keeps its enabledPlugins
    # entry; the README says to uninstall first.
    manifest = _install(tmp_path, _build(tmp_path, with_mod=False))
    assert _names(manifest) == ["engram"]


def test_2b_codex_target_never_lists_the_claude_code_mod(tmp_path):
    manifest = _install(tmp_path, _build(tmp_path, with_mod=True, platform="codex"), target="codex")
    assert _names(manifest) == ["engram"]


def test_3_second_run_still_one_entry(tmp_path):
    build_root = _build(tmp_path, with_mod=True)
    _install(tmp_path, build_root)
    manifest = _install(tmp_path, build_root)
    assert _names(manifest).count("engram-selfreload") == 1
    assert _names(manifest) == ["engram", "engram-selfreload"]


def test_4_entry_carries_no_switch_and_settings_untouched(tmp_path):
    """Covers the installer's OWN writes only. `claude plugin marketplace add` is skipped
    (--skip-add) and is known to rewrite settings.json in a real run; the live half of this
    is the acceptance cell, not this test."""
    settings = _login_home(tmp_path) / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    seed = b'{"model": "x",\n "enabledPlugins": {"engram@engram-local": true}}\n'
    settings.write_bytes(seed)
    manifest = _install(tmp_path, _build(tmp_path, with_mod=True))
    entry = next(p for p in manifest["plugins"] if p["name"] == "engram-selfreload")
    for key in ("enabled", "userConfig", "pluginConfigs", "enabledPlugins"):
        assert key not in entry
    assert settings.read_bytes() == seed


def test_4b_no_settings_file_is_created(tmp_path):
    _install(tmp_path, _build(tmp_path, with_mod=True))
    assert not (_login_home(tmp_path) / ".claude" / "settings.json").exists()


def test_5_engram_entry_identical_with_and_without_mod(tmp_path):
    with_mod = _install(tmp_path, _build(tmp_path, with_mod=True))["plugins"][0]
    without = tmp_path / "without"
    without.mkdir()
    # a second scratch ENGRAM_HOME so both runs write their own manifest
    no_mod = _install(without, _build(without, with_mod=False))["plugins"][0]
    assert with_mod == no_mod
    assert hashlib.sha256(json.dumps(with_mod, sort_keys=True).encode()).hexdigest() == \
        hashlib.sha256(json.dumps(no_mod, sort_keys=True).encode()).hexdigest()


def test_6_real_mod_is_off_by_default():
    """Pins: the mod is off by default."""
    real = json.loads((REPO_ROOT / "tools" / "engram-selfreload" / ".claude-plugin" / "plugin.json").read_text())
    assert real["userConfig"]["enabled"]["default"] is False
