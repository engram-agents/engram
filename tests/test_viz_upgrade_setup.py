"""operator-setup-viz.sh and the snapshot root (engram#5246).

Contract-first: these cells were written before the change.

Same technique as tests/test_operator_setup_viz.py: a patched copy of the script over a fake
plugin tree, a fake HOME, and stub launchctl/systemctl/uname. The python stub passes the import
gates and runs real scripts with the real interpreter, so the bundled check really runs.
"""

from __future__ import annotations

import json
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from test_operator_setup_viz import (
    SETUP_SCRIPT, TEMPLATE_DIR, _make_env, _make_fake_plugin, _make_patched_script, _write_stub)

SRC = Path(__file__).resolve().parent.parent / "src" / "engram"

# The Linux branch's config path is the real /etc one: do not judge a real host's file.
no_etc_config = pytest.mark.skipif(
    os.path.exists("/etc/engram-viz/agents.json"), reason="this host has a real viz config")


class Host:
    def __init__(self, tmp: Path, os_name: str):
        self.tmp = Path(os.path.realpath(tmp))
        self.home = self.tmp / "home"
        self.engram = self.home / ".engram"
        self.engram.mkdir(parents=True)
        (self.engram / "config.json").write_text(json.dumps({"agent_name": "alpha"}))
        self.plugin = self.tmp / "plugin" / "engram"
        _make_fake_plugin(self.plugin)
        shutil.copytree(SRC / "viz", self.plugin / "viz", dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__"))
        (self.plugin / "tools").mkdir()
        shutil.copy(SRC / "tools" / "viz_upgrade_check.py", self.plugin / "tools")
        for module in ("engram_home_resolver.py", "engram_regular_io.py"):
            shutil.copy(SRC / module, self.plugin)
        self.stubs = self.tmp / "stubs"
        self.stubs.mkdir()
        self.calls = self.tmp / "service-calls.log"
        _write_stub(self.stubs, "python3", textwrap.dedent(f"""\
            #!/usr/bin/env bash
            [[ "$1" == "-c" ]] && exit 0
            exec {shlex.quote(sys.executable)} "$@"
            """))
        _write_stub(self.stubs, "uname", f"#!/usr/bin/env bash\necho {os_name}\n")
        for tool in ("launchctl", "systemctl"):
            _write_stub(self.stubs, tool, textwrap.dedent(f"""\
                #!/usr/bin/env bash
                echo "{tool} $@" >> {shlex.quote(str(self.calls))}
                echo active
                exit 0
                """))
        self.script = self.tmp / "setup.sh"
        _make_patched_script(str(self.plugin), self.script)
        units = self.home / ".config" / "systemd" / "user"
        self.unit = units / "engram-viz-user.service"
        self.workbench = units / "engram-workbench-user.service"
        self.plist = self.home / "Library" / "LaunchAgents" / "com.engram.viz-server.plist"

    def root(self, name="snap root"):
        root = self.tmp / name
        root.mkdir(exist_ok=True)
        root.chmod(0o755)
        return root

    def run(self, *args, cwd=None):
        env = _make_env(str(self.stubs), str(self.home), engram_home=str(self.engram))
        env.pop("CLAUDE_PLUGIN_ROOT", None)
        return subprocess.run(["bash", str(self.script), *args], capture_output=True, text=True,
                              env=env, timeout=120, cwd=cwd)

    def ok(self, *args):
        proc = self.run(*args)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        return proc.stdout

    def plist_root(self):
        argv = plistlib.loads(self.plist.read_bytes())["ProgramArguments"]
        return argv[argv.index("--snapshot-root") + 1] if "--snapshot-root" in argv else None


def unit_root(path: Path):
    line = [l for l in path.read_text().splitlines() if l.startswith("ExecStart=")][0]
    argv = shlex.split(line[len("ExecStart="):])
    return argv[argv.index("--snapshot-root") + 1] if "--snapshot-root" in argv else None


def test_darwin_writes_the_root_and_keeps_it(tmp_path):
    host = Host(tmp_path, "Darwin")
    root = host.root()
    host.ok("--snapshot-root", str(root))
    assert host.plist_root() == str(root)
    out = host.ok()
    assert host.plist_root() == str(root)
    assert "keeping" in out.lower() and str(root) in out


def test_darwin_without_a_root_adds_none(tmp_path):
    host = Host(tmp_path, "Darwin")
    host.ok()
    assert host.plist_root() is None


@no_etc_config
def test_linux_writes_the_root_in_both_units_and_keeps_it(tmp_path):
    host = Host(tmp_path, "Linux")
    root = host.root()
    host.ok(f"--snapshot-root={root}")
    assert unit_root(host.unit) == str(root) == unit_root(host.workbench)
    host.ok()
    assert unit_root(host.unit) == str(root) == unit_root(host.workbench)


@no_etc_config
def test_workbench_keeps_its_own_installed_root(tmp_path):
    host = Host(tmp_path, "Linux")
    host.ok()
    root = host.root("bench-root")
    text = host.workbench.read_text().replace(
        "--port 5021", f"--port 5021 --snapshot-root {root}")
    host.workbench.write_text(text)
    host.ok()
    assert unit_root(host.workbench) == str(root)
    assert unit_root(host.unit) is None


@pytest.mark.parametrize("name", ["engram-viz-user.service.template",
                                  "engram-workbench-user.service.template"])
def test_units_do_not_loop_on_a_refused_config(name):
    assert "\nRestartPreventExitStatus=2\n" in (TEMPLATE_DIR / name).read_text()


@pytest.mark.parametrize("order", [("--dry-run", "--snapshot-root"),
                                   ("--snapshot-root", "--dry-run")])
def test_dry_run_with_a_root_in_any_order_installs_nothing(tmp_path, order):
    host = Host(tmp_path, "Darwin")
    args = []
    for flag in order:
        args += [flag, str(host.root())] if flag == "--snapshot-root" else [flag]
    assert "No changes made" in host.ok(*args)
    assert not host.plist.exists()


@pytest.mark.parametrize("bad", ["relative/dir", "/a|b", "/a&b", "/a\\b", '/a"b', "/a%b",
                                 "/a$b", "/a<b", "/a>b", "/a\nb", ""])
def test_unusable_root_is_refused(tmp_path, bad):
    host = Host(tmp_path, "Darwin")
    assert host.run("--snapshot-root", bad).returncode == 2
    assert not host.plist.exists()


@pytest.mark.parametrize("args", [("--nope",), ("--snapshot-root",), ("extra",)])
def test_unknown_or_incomplete_arguments_are_refused(tmp_path, args):
    host = Host(tmp_path, "Darwin")
    assert host.run(*args).returncode == 2
    assert not host.plist.exists()


def test_repair_needed_stops_before_the_service_is_touched(tmp_path):
    host = Host(tmp_path, "Darwin")
    host.ok()
    before = host.plist.read_bytes()
    host.calls.write_text("")
    (host.engram / "viz-agents.json").write_text(json.dumps(
        {"agents": [{"name": "alpha", "db": "/x"}]}))
    proc = host.run()
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "state: single" in proc.stdout
    assert "I do:" in proc.stdout and "You do:" in proc.stdout
    assert host.plist.read_bytes() == before
    assert host.calls.read_text() == ""
    assert list(host.plist.parent.iterdir()) == [host.plist]


def test_unknown_is_printed_and_setup_continues(tmp_path):
    host = Host(tmp_path, "Darwin")
    (host.engram / "viz-agents.json").write_text("{nope")
    out = host.ok()
    assert "state: unknown" in out
    assert "could not be checked" in out
    assert host.plist.exists()


def test_rerun_takes_db_out_of_the_service(tmp_path):
    host = Host(tmp_path, "Darwin")
    root = host.root()
    host.ok("--snapshot-root", str(root))
    host.plist.write_text(host.plist.read_text().replace(
        "<string>--config</string>",
        "<string>--db</string><string>/x/knowledge.db</string><string>--config</string>"))
    host.ok()
    argv = plistlib.loads(host.plist.read_bytes())["ProgramArguments"]
    assert "--db" not in argv
    assert host.plist_root() == str(root)


def test_unreadable_installed_unit_does_not_lose_the_root(tmp_path):
    host = Host(tmp_path, "Darwin")
    host.plist.parent.mkdir(parents=True)
    host.plist.write_text("<?xml broken")
    proc = host.run()
    assert proc.returncode != 0
    assert "--snapshot-root" in proc.stderr
    assert host.plist.read_text() == "<?xml broken"
    # and the advice works
    root = host.root()
    host.ok("--snapshot-root", str(root))
    assert host.plist_root() == str(root)


def test_unusable_kept_root_can_be_replaced(tmp_path):
    host = Host(tmp_path, "Darwin")
    root = host.root()
    host.ok("--snapshot-root", str(root))
    host.plist.write_text(host.plist.read_text().replace(str(root), "relative/root"))
    proc = host.run()
    assert proc.returncode != 0 and "--snapshot-root" in proc.stderr
    host.ok("--snapshot-root", str(root))
    assert host.plist_root() == str(root)


@no_etc_config
def test_linux_broken_units_are_replaced_when_the_root_is_given(tmp_path):
    host = Host(tmp_path, "Linux")
    host.unit.parent.mkdir(parents=True)
    for unit in (host.unit, host.workbench):
        unit.write_text("[Service]\nExecStart=/usr/local/bin/wrapper\n")
    assert host.run().returncode != 0
    root = host.root()
    host.ok("--snapshot-root", str(root))
    assert unit_root(host.unit) == str(root) == unit_root(host.workbench)


def test_installed_dropin_is_judged_with_the_staged_unit(tmp_path):
    host = Host(tmp_path, "Linux")
    config = host.tmp / "agents.json"
    config.write_text(json.dumps({"agents": []}))
    dropins = Path(str(host.unit) + ".d")
    dropins.mkdir(parents=True)
    (dropins / "override.conf").write_text(
        "[Service]\nExecStart=\nExecStart=/usr/bin/python3 -m viz.server --db /x "
        f"--config {shlex.quote(str(config))}\n")
    proc = host.run()
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert not host.unit.exists()
    assert "restart" not in host.calls.read_text()


def test_import_gate_takes_no_code_from_the_current_directory(tmp_path):
    host = Host(tmp_path, "Darwin")
    (host.plugin / "health").mkdir(exist_ok=True)
    (host.plugin / "health" / "__init__.py").write_text("")
    (host.plugin / "health" / "engine.py").write_text("import json\n")
    (host.plugin / "tools" / "__init__.py").write_text("")
    (host.plugin / "tools" / "config_schema.py").write_text("SCHEMA = {}\n")
    _write_stub(host.stubs, "python3",
                f'#!/usr/bin/env bash\nexec {shlex.quote(sys.executable)} "$@"\n')
    here = host.tmp / "paste here"
    here.mkdir()
    mark = here / "ran"
    (here / "json.py").write_text(f"open({str(mark)!r}, 'w').close()\n")
    host.run("--dry-run", cwd=here)
    assert not mark.exists(), "the planted json.py ran"
