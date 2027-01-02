"""Tests for tools/viz_upgrade_check.py: the read-only viz upgrade check (engram#5246).

Contract-first: these cells were written before the tool existed.

Every cell runs the tool as a subprocess on a fixture tree (config, unit text, seat home,
snapshot root) under tmp_path. The server-agreement cells also start the REAL viz server with a
scratch HOME and ENGRAM_HOME, so the check and the server cannot drift apart.
"""

from __future__ import annotations

import getpass
import json
import os
import plistlib
import shlex
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC = REPO_ROOT / "src" / "engram"
TOOL = SRC / "tools" / "viz_upgrade_check.py"
EXAMPLE = SRC / "templates" / "agents.json.example"

posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX modes and accounts")
not_root = pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")

EXIT = {"none": 0, "ready": 0, "single": 1, "shared": 1, "unknown": 3}

DB = {"name": "alpha", "db": "/nonexistent/alpha/knowledge.db"}


class Fx:
    """One fixture: a seat home, and optionally a config, a unit and a snapshot root."""

    def __init__(self, tmp: Path):
        self.tmp = Path(os.path.realpath(tmp))
        self.tmp.mkdir(parents=True, exist_ok=True)
        self.home = self.tmp / "seat home"
        self.home.mkdir(exist_ok=True)
        (self.home / "config.json").write_text(json.dumps({"agent_name": "alpha"}))
        self.config = self.tmp / "agents.json"
        self.unit = self.tmp / "engram-viz-user.service"
        self.root = None
        self.config_option = True  # False: let the unit alone name the config
        self.processes = self.tmp / "processes"
        self.processes.write_text("alpha /usr/bin/vim viz/server.py\n")

    def with_config(self, obj, text=None):
        self.config.write_text(text if text is not None else json.dumps(obj))
        return self

    def with_root(self, *seats):
        self.root = self.tmp / "snap root"
        self.root.mkdir(exist_ok=True)
        self.root.chmod(0o755)
        for seat in seats:
            (self.root / seat).mkdir(exist_ok=True)
        return self

    def server_args(self, *, config=True):
        args = []
        if config:
            args += ["--config", str(self.config)]
        if self.root is not None:
            args += ["--snapshot-root", str(self.root)]
        return args

    def with_unit(self, *, config=True, user=None, extra=(), exec_line=None):
        self.config_option = config
        args = self.server_args(config=config) + list(extra)
        line = exec_line or " ".join(
            ["/usr/bin/python3", "-m", "viz.server", "--bind", "127.0.0.1", "--port", "5001"]
            + [shlex.quote(a) if " " not in a else f'"{a}"' for a in args])
        user_line = f"User={user}\n" if user else ""
        self.unit.write_text(f"[Service]\n{user_line}WorkingDirectory={SRC}\nExecStart={line}\n")
        return self

    def with_plist(self, *, config=True):
        self.unit = self.tmp / "com.engram.viz-server.plist"
        argv = ["/usr/bin/python3", "-m", "viz.server"] + self.server_args(config=config)
        self.unit.write_bytes(plistlib.dumps(
            {"Label": "com.engram.viz-server", "ProgramArguments": argv,
             "WorkingDirectory": str(SRC)}))
        return self

    def run(self, *more, json_out=True):
        argv = [sys.executable, str(TOOL), "--unit", str(self.unit), "--home", str(self.home)]
        if self.config_option:
            argv += ["--config", str(self.config)]
        argv += ["--process-list", str(self.processes)]
        if json_out:
            argv.append("--json")
        argv += list(more)
        env = {**os.environ, "HOME": str(self.tmp), "ENGRAM_HOME": str(self.home)}
        env.pop("CLAUDE_PLUGIN_ROOT", None)
        return subprocess.run(argv, capture_output=True, text=True, env=env, timeout=60)

    def check(self, *more):
        proc = self.run(*more)
        assert proc.stdout.startswith("{"), (proc.returncode, proc.stdout, proc.stderr)
        out = json.loads(proc.stdout)
        assert proc.returncode == EXIT[out["state"]], (out, proc.stderr)
        return out


def commands(out, which=("i_do", "you_do")):
    return [c for key in which for step in out[key] for c in step["commands"]]


def paste_block(out):
    """The block a human pastes, as the tool printed it."""
    return out.get("paste", "")


def sentence_line(say):
    """A step's sentence as a no-op command: no shell option is needed to paste it."""
    return ": " + shlex.quote(say.replace("'", "\u2019"))


# --- fixtures by expected state --------------------------------------------------------------

READY = {
    "empty agents": lambda f: f.with_config({"agents": []}).with_unit(),
    "empty object": lambda f: f.with_config({}).with_unit(),
    "label only": lambda f: f.with_config(
        {"agents": [{"name": "alpha", "label": "A"}]}).with_unit(),
    "unit names no config": lambda f: f.with_unit(config=False),
    "default with its dir": lambda f: f.with_config(
        {"agents": [{"name": "alpha"}], "default": "alpha"}).with_root("alpha").with_unit(),
    "two seats with dirs": lambda f: f.with_config(
        {"agents": [{"name": "alpha"}, {"name": "beta"}], "default": "beta"}
    ).with_root("alpha", "beta").with_unit(),
    "clean config, no unit": lambda f: f.with_config({"agents": [{"name": "alpha"}]}),
    "plist": lambda f: f.with_config({"agents": []}).with_plist(),
    "explicit only": lambda f: f.with_config(
        {"agents": [{"name": "alpha"}], "default": "alpha"}).with_root("alpha").with_unit(
            extra=["--no-autodetect"]),
}

SINGLE = {
    "db and default": lambda f: f.with_config(
        {"agents": [DB], "default": "alpha"}).with_unit(),
    "db only": lambda f: f.with_config({"agents": [DB]}).with_unit(),
    "db removed, default kept, no root": lambda f: f.with_config(
        {"agents": [{"name": "alpha"}], "default": "alpha"}).with_unit(),
    "default has no dir in the root": lambda f: f.with_config(
        {"agents": [{"name": "alpha"}], "default": "alpha"}).with_root().with_unit(),
    "default excluded": lambda f: f.with_config(
        {"exclude": ["alpha"], "default": "alpha"}).with_root("alpha").with_unit(),
    "unit passes --db": lambda f: f.with_config({"agents": []}).with_unit(
        extra=["--db", "/nonexistent/knowledge.db"]),
    "plist with db": lambda f: f.with_config({"agents": [DB]}).with_plist(),
    "explicit only, no agents": lambda f: f.with_config({"agents": []}).with_unit(
        extra=["--no-autodetect"]),
}

SHARED = {
    "other seat with db": lambda f: f.with_config(
        {"agents": [DB, {"name": "beta", "db": "/nonexistent/b.db"}], "default": "alpha"}
    ).with_unit(),
    "unit passes --db, other seat": lambda f: f.with_config(
        {"agents": [{"name": "beta"}]}).with_root("beta").with_unit(
            extra=["--db=/nonexistent/knowledge.db"]),
    "other account": lambda f: f.with_config({"agents": [DB]}).with_unit(user="root"),
    "no unit visible": lambda f: f.with_config({"agents": [DB]}),
    "other seat default without dir": lambda f: f.with_config(
        {"agents": [{"name": "beta"}], "default": "beta"}).with_root("alpha").with_unit(),
}

UNKNOWN = {
    "config is not JSON": lambda f: f.with_config(None, text="{nope").with_unit(),
    "config is a list": lambda f: f.with_config([]).with_unit(),
    "unit is a wrapper": lambda f: f.with_config({"agents": [DB]}).with_unit(
        exec_line="/usr/local/bin/launch-viz"),
    "default, no unit": lambda f: f.with_config(
        {"agents": [{"name": "alpha"}], "default": "alpha"}),
    "unit names a missing config": lambda f: f.with_unit(),
}


@posix_only
@pytest.mark.parametrize("state,name,build", [
    (state, name, build)
    for state, table in (("ready", READY), ("single", SINGLE), ("shared", SHARED),
                         ("unknown", UNKNOWN))
    for name, build in table.items()
], ids=lambda v: v if isinstance(v, str) else "")
def test_state_of_each_fixture(tmp_path, state, name, build):
    fx = Fx(tmp_path)
    build(fx)
    assert fx.check()["state"] == state, name


def test_none_when_nothing_is_there(tmp_path):
    out = Fx(tmp_path).check()
    assert out["state"] == "none"
    assert out["i_do"] == [] and out["you_do"] == []
    assert ("I see no dashboard here; if you use one under another account, tell me."
            in out["notes"])


def test_both_lists_say_when_they_are_empty(tmp_path):
    fx = Fx(tmp_path)
    READY["empty agents"](fx)
    proc = fx.run(json_out=False)
    assert proc.returncode == 0
    assert "I do: nothing." in proc.stdout
    assert "You do: nothing." in proc.stdout


def test_text_and_json_carry_the_same_content(tmp_path):
    fx = Fx(tmp_path)
    SHARED["other seat with db"](fx)
    out = fx.check()
    text = fx.run(json_out=False).stdout
    assert "state: shared" in text
    for step in out["i_do"]:
        assert step["say"] in text
    for step in out["you_do"]:
        assert sentence_line(step["say"]) in text
    assert out["paste"] in text
    for step in out["i_do"] + out["you_do"]:
        for command in step["commands"]:
            assert command.splitlines()[0] in text


def test_wrong_usage_is_exit_2(tmp_path):
    proc = subprocess.run([sys.executable, str(TOOL), "--nope"], capture_output=True, text=True)
    assert proc.returncode == 2


def test_snapshot_root_option_judges_as_if_the_service_has_it(tmp_path):
    fx = Fx(tmp_path)
    fx.with_config({"agents": [{"name": "alpha"}], "default": "alpha"}).with_unit()
    assert fx.check()["state"] == "single"
    fx.with_root("alpha")
    assert fx.check("--snapshot-root", str(fx.root))["state"] == "ready"


def test_refused_root_is_not_ready(tmp_path):
    fx = Fx(tmp_path)
    fx.with_config({"agents": []}).with_root().with_unit()
    fx.root.chmod(0o777)
    assert fx.check()["state"] == "single"


@posix_only
@not_root
@pytest.mark.parametrize("which", ["config", "unit"])
def test_unreadable_input_is_unknown(tmp_path, which):
    fx = Fx(tmp_path)
    fx.with_config({"agents": []}).with_unit()
    target = getattr(fx, which)
    target.chmod(0o000)
    try:
        out = fx.check()
    finally:
        target.chmod(0o644)
    assert out["state"] == "unknown"
    assert commands(out, ("you_do",)), "unknown names the command that settles it"
    assert out["i_do"] == []


@posix_only
@not_root
def test_unsearchable_directory_is_unknown_not_none(tmp_path):
    fx = Fx(tmp_path)
    locked = fx.tmp / "locked"
    locked.mkdir()
    fx.config = locked / "agents.json"
    locked.chmod(0o000)
    try:
        out = fx.check()
    finally:
        locked.chmod(0o755)
    assert out["state"] == "unknown"


def test_dropin_execstart_overrides_the_unit(tmp_path):
    fx = Fx(tmp_path)
    fx.with_config({"agents": []}).with_unit()
    dropin = Path(str(fx.unit) + ".d")
    dropin.mkdir()
    (dropin / "override.conf").write_text(
        "[Service]\nExecStart=\nExecStart=/usr/local/bin/wrapper\n")
    assert fx.check()["state"] == "unknown"


@pytest.mark.parametrize("build,state", [
    (SINGLE["unit passes --db"], "single"),
    (SHARED["unit passes --db, other seat"], "shared")])
def test_unit_with_db_flag_you_rewrite_the_service(tmp_path, build, state):
    fx = Fx(tmp_path)
    build(fx)
    out = fx.check()
    assert out["state"] == state
    assert "-setup" in paste_block(out)
    assert "--db" in " ".join(step["say"] for step in out["you_do"])


def test_new_group_asks_for_a_restart_of_the_computer(tmp_path):
    fx = Fx(tmp_path)
    SHARED["other seat with db"](fx)
    block = paste_block(fx.check())
    assert "restart the computer" in block
    assert "log out" not in block


# --- safety ------------------------------------------------------------------------------------

BAD_NAMES = ["x; rm -rf ~", "it's", 'say "hi"', "n\nrm -rf /", "Caps", "../up"]


@posix_only
@pytest.mark.parametrize("bad", BAD_NAMES)
def test_unusable_seat_name_appears_in_no_command(tmp_path, bad):
    fx = Fx(tmp_path)
    fx.with_config({"agents": [DB, {"name": bad, "db": "/nonexistent/z.db"}],
                    "default": bad}).with_unit(user="root")
    out = fx.check()
    assert out["state"] == "shared"
    for command in commands(out):
        assert bad not in command
        assert shlex.quote(bad) not in command
    for step in out["i_do"] + out["you_do"]:
        assert bad not in step["say"]
        assert "\n" not in step["say"]
    assert "rm -rf" not in paste_block(out)
    assert any(repr(bad) in note for note in out["notes"]), out["notes"]


@posix_only
def test_paths_are_shell_quoted(tmp_path):
    fx = Fx(tmp_path / "a dir; touch pwned")
    fx.with_config({"agents": [DB]}).with_unit(user="root")
    out = fx.check()
    assert shlex.quote(str(fx.config)) in paste_block(out)


@posix_only
@pytest.mark.parametrize("build", [SHARED["other seat with db"], SINGLE["db only"]])
def test_paste_block_is_valid_shell_and_deletes_nothing(tmp_path, build):
    fx = Fx(tmp_path)
    build(fx)
    out = fx.check()
    block = paste_block(out) + "\n".join(commands(out, ("i_do",)))
    assert subprocess.run(["bash", "-n"], input=block, text=True,
                          capture_output=True).returncode == 0, block
    for line in block.splitlines():
        words = line.split()
        assert not {"rm", "rmdir", "unlink"} & set(words), line


def _snapshot(tree: Path):
    return {str(p.relative_to(tree)): (p.stat().st_mtime_ns, p.stat().st_mode,
                                       p.read_bytes() if p.is_file() else None)
            for p in sorted(tree.rglob("*"))}


@pytest.mark.parametrize("build", [SHARED["other seat with db"], SINGLE["db only"],
                                   READY["default with its dir"]])
def test_the_check_writes_nothing(tmp_path, build):
    fx = Fx(tmp_path)
    build(fx)
    before = _snapshot(fx.tmp)
    fx.run()
    fx.run(json_out=False)
    assert _snapshot(fx.tmp) == before


# --- the printed repair --------------------------------------------------------------------


def _repair_command(out):
    found = [c for c in commands(out) if "viz-config-repair" in c]
    assert len(found) == 1, out
    return found[0]


def _run_repair(command):
    return subprocess.run(["bash", "-c", command.replace("sudo ", "")], capture_output=True,
                          text=True, timeout=30)


def _backups(fx):
    return sorted(fx.tmp.glob(fx.config.name + ".bak-*"))


@posix_only
def test_single_repair_makes_ready_and_never_overwrites_a_backup(tmp_path):
    fx = Fx(tmp_path)
    original = {"agents": [dict(DB, label="A")], "default": "alpha"}
    fx.with_config(original).with_unit()
    command = _repair_command(fx.check())
    assert _run_repair(command).returncode == 0
    assert json.loads(fx.config.read_text()) == {"agents": [{"name": "alpha", "label": "A"}]}
    assert fx.check()["state"] == "ready"
    first = _backups(fx)
    assert len(first) == 1 and json.loads(first[0].read_text()) == original

    # a second run with nothing to change makes no backup
    assert _run_repair(command).returncode == 0
    assert _backups(fx) == first

    second = {"agents": [{"name": "alpha", "db": "/other"}]}
    fx.with_config(second)
    assert _run_repair(command).returncode == 0
    assert len(_backups(fx)) == 2
    assert json.loads(first[0].read_text()) == original


@posix_only
def test_shared_repair_keeps_default_only_with_a_directory(tmp_path):
    for seats, kept in ((("alpha", "beta"), True), (("alpha",), False)):
        fx = Fx(tmp_path / str(kept))
        fx.with_config({"agents": [DB, {"name": "beta", "label": "B", "db": "/b"}],
                        "default": "beta"}).with_root(*seats).with_unit()
        assert _run_repair(_repair_command(fx.check())).returncode == 0
        after = json.loads(fx.config.read_text())
        assert after["agents"] == [{"name": "alpha"}, {"name": "beta", "label": "B"}]
        assert ("default" in after) is kept


@posix_only
@not_root
def test_config_the_seat_cannot_write_goes_to_you(tmp_path):
    fx = Fx(tmp_path)
    fx.with_config({"agents": [DB]}).with_unit()
    fx.config.chmod(0o444)
    out = fx.check()
    assert out["state"] == "single"
    assert "viz-config-repair" in paste_block(out)
    assert "sudo " in paste_block(out)
    assert not any("viz-config-repair" in c for c in commands(out, ("i_do",)))


@posix_only
def test_shared_lists_follow_the_order_of_the_contract(tmp_path):
    fx = Fx(tmp_path)
    SHARED["other seat with db"](fx)
    out = fx.check()
    block = paste_block(out)
    marks = ["engram-viz", "chmod 2750", "viz-config-repair", "--snapshot-root"]
    positions = [block.index(m) for m in marks]
    assert positions == sorted(positions), block
    assert "chmod 0755" in block
    mine = " ".join(s["say"] + " ".join(s["commands"]) for s in out["i_do"])
    assert "snapshot_publish" in mine and "latest.db" in mine and "/api/agents" in mine
    assert '"full"' in mine


# --- the check and the server agree ---------------------------------------------------------


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _server_starts(fx, args) -> bool:
    """True when the real server listens; False when it refuses with exit 2."""
    port = _free_port()
    env = {**os.environ, "HOME": str(fx.tmp), "ENGRAM_HOME": str(fx.home)}
    env.pop("PYTHONPATH", None)
    env.pop("CLAUDE_PLUGIN_ROOT", None)
    log = fx.tmp / "server.log"
    with open(log, "w") as fh:
        proc = subprocess.Popen(
            [sys.executable, "-m", "viz.server", "--bind", "127.0.0.1", "--port", str(port)]
            + args, cwd=SRC, env=env, stdout=fh, stderr=fh)
        try:
            deadline = time.time() + 30
            while time.time() < deadline:
                code = proc.poll()
                if code is not None:
                    assert code == 2, log.read_text()
                    return False
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        return True
                except OSError:
                    time.sleep(0.05)
            raise AssertionError("server neither listened nor exited: " + log.read_text())
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)


def _args_of(fx):
    """The viz arguments the fixture's service definition would pass."""
    if not fx.unit.exists():
        return fx.server_args()
    if fx.unit.suffix == ".plist":
        argv = plistlib.loads(fx.unit.read_bytes())["ProgramArguments"]
    else:
        line = [l for l in fx.unit.read_text().splitlines() if l.startswith("ExecStart=")][0]
        argv = shlex.split(line[len("ExecStart="):])
    argv = argv[argv.index("viz.server") + 1:]
    out, i = [], 0
    while i < len(argv):
        if argv[i] in ("--bind", "--port"):
            i += 2
            continue
        out.append(argv[i])
        i += 1
    return out


@posix_only
@pytest.mark.parametrize("name", list(READY))
def test_server_starts_for_every_ready_fixture(tmp_path, name):
    fx = Fx(tmp_path)
    READY[name](fx)
    assert fx.check()["state"] == "ready"
    assert _server_starts(fx, _args_of(fx))


@posix_only
@pytest.mark.parametrize("name", list(SINGLE) + ["shared: " + n for n in SHARED])
def test_server_refuses_every_single_or_shared_fixture(tmp_path, name):
    fx = Fx(tmp_path)
    (SHARED[name[8:]] if name.startswith("shared: ") else SINGLE[name])(fx)
    assert fx.check()["state"] in ("single", "shared")
    assert not _server_starts(fx, _args_of(fx))


# --- the shipped example -------------------------------------------------------------------


def test_example_config_is_in_the_new_form(tmp_path):
    example = json.loads(EXAMPLE.read_text())
    assert all("db" not in a for a in example["agents"])
    assert "default" not in example
    assert "--snapshot-root" in example["_comment"]
    assert "knowledge.db" not in example["_comment"]


def test_example_config_is_ready_and_the_server_starts(tmp_path):
    fx = Fx(tmp_path)
    fx.with_config(None, text=EXAMPLE.read_text()).with_unit()
    assert fx.check()["state"] == "ready"
    assert _server_starts(fx, _args_of(fx))


# --- the printed python takes no code from the current directory ------------------------------


def _planted(directory: Path) -> Path:
    """A directory holding a json.py that leaves a mark when something imports it."""
    directory.mkdir(exist_ok=True)
    mark = directory / "ran"
    (directory / "json.py").write_text(f"open({str(mark)!r}, 'w').close()\n")
    return mark


@posix_only
@pytest.mark.parametrize("build", [SINGLE["db only"], SHARED["other seat with db"]])
def test_printed_repair_does_not_run_code_from_the_current_directory(tmp_path, build):
    fx = Fx(tmp_path)
    build(fx)
    command = _repair_command(fx.check())
    mark = _planted(fx.tmp / "paste here")
    proc = subprocess.run(["bash", "-c", command.replace("sudo ", "")], capture_output=True,
                          text=True, timeout=30, cwd=mark.parent)
    assert not mark.exists(), "the planted json.py ran"
    assert proc.returncode == 0, proc.stderr
    assert "db" not in fx.config.read_text().replace(str(fx.tmp), "")
    assert "python3 -I - " in command


@posix_only
def test_relative_inputs_are_printed_absolute(tmp_path):
    fx = Fx(tmp_path)
    fx.with_config({"agents": [DB]}).with_unit(config=False)
    (fx.home / "viz-agents.json").write_text("{nope")
    proc = subprocess.run(
        [sys.executable, str(TOOL), "--unit", fx.unit.name, "--home", fx.home.name,
         "--config", str(Path(fx.home.name) / "viz-agents.json"), "--json"],
        capture_output=True, text=True, cwd=fx.tmp, timeout=60)
    out = json.loads(proc.stdout)
    assert shlex.quote(str(fx.home / "viz-agents.json")) in " ".join(commands(out))


# --- no sudo on the seat's own files ------------------------------------------------------------


def test_a_file_under_the_own_home_is_read_without_sudo(tmp_path):
    fx = Fx(tmp_path)
    fx.config = fx.home / "viz-agents.json"
    fx.with_config(None, text="{nope").with_unit()
    out = fx.check()
    assert out["state"] == "unknown"
    (command,) = commands(out, ("you_do",))
    assert "sudo" not in command
    assert shlex.quote(str(fx.config)) in command


# --- the page's account: what the pasted block really does --------------------------------------


def _system_check(fx, monkeypatch, capsys):
    """The check, with the fixture's directory counted as a system unit directory."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("viz_upgrade_check_under_test", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "SYSTEM_UNIT_DIRS", (str(fx.tmp) + os.sep,))
    argv = ["--unit", str(fx.unit), "--home", str(fx.home), "--config", str(fx.config), "--json",
            "--process-list", str(fx.processes)]
    if fx.root is not None:
        argv += ["--snapshot-root", str(fx.root)]
    module.main(argv)
    return json.loads(capsys.readouterr().out)


UPGRADE_FIRST = "upgrade ENGRAM under this account first, then paste this again"


class Paste:
    """Run a generated block with stubs for everything that would touch the host."""

    def __init__(self, tmp: Path, *, setup=True, setup_rc=0):
        self.tmp = tmp
        self.human = tmp / "human home"
        self.log = tmp / "paste.log"
        self.stubs = tmp / "paste stubs"
        self.stubs.mkdir()
        log = shlex.quote(str(self.log))
        self._stub("id", 'case "$1" in\n  -un) echo "$STUB_USER" ;;\n'
                         '  -nG) echo "$STUB_GROUPS" ;;\n  *) exit 1 ;;\nesac\n')
        for tool in ("sudo", "systemctl", "launchctl", "dseditgroup", "ps"):
            self._stub(tool, f'echo "{tool} $*" >> {log}\n')
        self._stub("getent", "exit 0\n")
        self.script = self.human / ".local" / "bin" / "engram-viz-setup"
        if setup:
            self.script.parent.mkdir(parents=True)
            self.script.write_text(
                f'# takes --snapshot-root\necho "setup $*" >> {log}\nexit {setup_rc}\n')

    def _stub(self, name, body):
        path = self.stubs / name
        path.write_text("#!/bin/bash\n" + body)
        path.chmod(0o755)

    def run(self, out, *, user="human", groups="staff engram-viz"):
        self.log.write_text("")
        proc = subprocess.run(["bash", "-c", paste_block(out)], capture_output=True, text=True,
                              env=self.env(user, groups), cwd=self.tmp, timeout=30)
        self.read_log()
        return proc.stdout

    def env(self, user="human", groups="staff engram-viz"):
        return {"PATH": f"{self.stubs}:/usr/bin:/bin", "HOME": str(self.human),
                "ZDOTDIR": str(self.stubs), "TERM": "xterm",
                "STUB_USER": user, "STUB_GROUPS": groups}

    def read_log(self):
        calls = self.log.read_text().splitlines()
        self.disabled = [c for c in calls if "disable --now engram-viz.service" in c]
        self.enabled = [c for c in calls if "enable --now engram-viz.service" in c
                        and c not in self.disabled]
        self.setups = [c for c in calls if c.startswith("setup ")]
        self.calls = calls


def _system_fixture(tmp_path, monkeypatch, capsys, user=None):
    fx = Fx(tmp_path)
    fx.with_config({"agents": [DB, {"name": "beta"}]}).with_root("alpha", "beta")
    fx.with_unit(user=user)
    return fx, _system_check(fx, monkeypatch, capsys)


@posix_only
@pytest.mark.parametrize("user", [None, "nobody"])
def test_system_unit_page_user_is_the_human(tmp_path, monkeypatch, capsys, user):
    _, out = _system_fixture(tmp_path, monkeypatch, capsys, user)
    block = paste_block(out)
    assert out["state"] == "shared"
    assert 'PAGE_USER="$(id -un)"' in block


@posix_only
def test_restart_guard_of_a_system_unit(tmp_path, monkeypatch, capsys):
    fx, out = _system_fixture(tmp_path, monkeypatch, capsys)
    paste = Paste(fx.tmp)

    said = paste.run(out, groups="staff")
    assert "restart the computer" in said
    assert not paste.disabled and not paste.setups

    paste.run(out)
    assert paste.setups == [f"setup --snapshot-root {fx.root}"]
    assert len(paste.disabled) == 1 and not paste.enabled
    assert paste.calls.index(paste.disabled[0]) < paste.calls.index(paste.setups[0])


@posix_only
def test_old_service_is_not_stopped_without_an_install_for_the_page(tmp_path, monkeypatch, capsys):
    fx, out = _system_fixture(tmp_path, monkeypatch, capsys)
    paste = Paste(fx.tmp, setup=False)
    said = paste.run(out)
    assert UPGRADE_FIRST in said
    assert not paste.disabled and not paste.setups


@posix_only
def test_an_older_setup_script_is_not_run_and_nothing_is_stopped(tmp_path, monkeypatch, capsys):
    fx, out = _system_fixture(tmp_path, monkeypatch, capsys)
    paste = Paste(fx.tmp)
    paste.script.write_text(f'echo "setup $*" >> {shlex.quote(str(paste.log))}\n')
    said = paste.run(out)
    assert UPGRADE_FIRST in said
    assert not paste.disabled and not paste.setups


@posix_only
def test_old_service_comes_back_when_the_new_one_cannot_start(tmp_path, monkeypatch, capsys):
    fx, out = _system_fixture(tmp_path, monkeypatch, capsys)
    paste = Paste(fx.tmp, setup_rc=1)
    paste.run(out)
    assert paste.disabled and paste.setups and len(paste.enabled) == 1
    assert paste.calls.index(paste.setups[0]) < paste.calls.index(paste.enabled[0])


@posix_only
def test_single_seat_system_unit_restarts_the_system_unit(tmp_path, monkeypatch, capsys):
    fx = Fx(tmp_path)
    fx.with_config({"agents": [DB]}).with_unit(user=getpass.getuser())
    out = _system_check(fx, monkeypatch, capsys)
    assert out["state"] == "single"
    assert "sudo systemctl restart engram-viz.service" in paste_block(out)
    assert not any("--user restart" in c for c in commands(out))


@posix_only
@not_root
def test_page_of_another_account_is_started_only_as_that_account(tmp_path):
    fx = Fx(tmp_path)
    fx.with_config({"agents": [DB]}).with_root("alpha").with_unit(user="root")
    out = fx.check()
    paste = Paste(fx.tmp)

    said = paste.run(out, user="human")
    assert "as root" in said
    assert not paste.setups and not paste.disabled

    said = paste.run(out, user="root", groups="staff")
    assert "restart the computer" in said and not paste.setups

    paste.run(out, user="root")
    assert paste.setups == [f"setup --snapshot-root {fx.root}"]
    assert not paste.disabled


@posix_only
def test_shared_setup_command_is_the_page_accounts_own_link(tmp_path):
    fx = Fx(tmp_path)
    SHARED["other seat with db"](fx)
    block = paste_block(fx.check())
    assert '"$HOME/.local/bin/engram-viz-setup"' in block
    assert "marketplace/plugins" not in block
    assert str(SRC) not in block


# --- owner and mode are changed only on a dedicated directory -----------------------------------


def _changes_to(out, path):
    word = shlex.quote(str(path))
    return [line for line in paste_block(out).splitlines()
            if any(f"sudo {verb}" in line and line.endswith(" " + word)
                   for verb in ("chown", "chmod"))]


BUILDS = {"single": lambda fx: fx.with_config({"agents": []}).with_unit(),
          "shared": lambda fx: fx.with_config({"agents": [DB, {"name": "beta"}]}).with_unit()}


@posix_only
@pytest.mark.parametrize("kind", list(BUILDS))
def test_refused_dedicated_root_gets_owner_and_mode(tmp_path, kind):
    fx = Fx(tmp_path)
    fx.with_root("alpha")
    BUILDS[kind](fx)
    fx.root.chmod(0o777)
    assert _changes_to(fx.check(), fx.root)


@posix_only
@not_root
@pytest.mark.parametrize("kind", list(BUILDS))
@pytest.mark.parametrize("what", ["other content", "the home"])
def test_root_with_other_content_or_a_home_is_left_alone(tmp_path, kind, what):
    fx = Fx(tmp_path)
    if what == "the home":
        fx.root = fx.tmp  # HOME of the check
        fx.root.chmod(0o777)
    else:
        fx.with_root("alpha")
        (fx.root / "notes.txt").write_text("x")
        fx.root.chmod(0o777)
    BUILDS[kind](fx)
    out = fx.check()
    fx.root.chmod(0o755)
    assert not _changes_to(out, fx.root), paste_block(out)
    assert "engram-snapshots" in paste_block(out)
    assert any("not a directory made only for this" in s["say"] for s in out["you_do"])


@posix_only
@pytest.mark.parametrize("kind", list(BUILDS))
@pytest.mark.parametrize("root", ["/", "/tmp", "/var", "/srv", "/home", "/Users", "/etc", "/usr",
                                  "/private", "/private/tmp", "/private/var"])
def test_system_directories_never_get_owner_or_mode(tmp_path, kind, root):
    fx = Fx(tmp_path)
    BUILDS[kind](fx)
    out = fx.check("--snapshot-root", root)
    assert not _changes_to(out, root), paste_block(out)


@posix_only
@not_root
@pytest.mark.parametrize("kind", list(BUILDS))
def test_writable_parent_is_named_as_the_cause(tmp_path, kind):
    fx = Fx(tmp_path)
    parent = fx.tmp / "open parent"
    parent.mkdir()
    fx.root = parent / "snap"
    fx.root.mkdir()
    fx.root.chmod(0o755)
    parent.chmod(0o777)
    BUILDS[kind](fx)
    out = fx.check()
    parent.chmod(0o755)
    assert not _changes_to(out, fx.root), paste_block(out)
    assert any("parent directory" in s["say"] for s in out["you_do"])
    assert "engram-snapshots" in paste_block(out)


# --- drop-ins of the installed unit --------------------------------------------------------------


def test_dropins_of_the_installed_unit_are_judged_with_the_staged_one(tmp_path):
    fx = Fx(tmp_path)
    fx.with_config({"agents": []}).with_unit(config=False)
    dropins = fx.tmp / "installed.service.d"
    dropins.mkdir()
    (dropins / "override.conf").write_text(
        f"[Service]\nExecStart=\nExecStart=/usr/bin/python3 -m viz.server --db /x "
        f"--config {shlex.quote(str(fx.config))}\n")
    assert fx.check()["state"] == "ready"
    out = fx.check("--dropins", str(dropins))
    assert out["state"] == "single"
    block = paste_block(out)
    assert "operator-setup-viz.sh" not in block, "the setup script does not rewrite a drop-in"
    assert any(str(dropins) in s["say"] for s in out["you_do"])


# --- the upgrade skill ----------------------------------------------------------------------------


def test_skill_runs_the_check_before_the_macos_note():
    text = (SRC / "skills" / "claude" / "engram-upgrade" / "SKILL.md").read_text()
    step = text[text.index("## Step 6 "):text.index("## Step 7 ")]
    assert step.index("viz_upgrade_check.py") < step.index("**macOS note:**")


# --- a seat whose home is closed to this one ------------------------------------------------------


def _owner_line(out, seat):
    return [l for l in paste_block(out).splitlines() if "sudo chown" in l and f"/{seat}" in l]


@posix_only
@not_root
def test_seat_directory_owner_comes_from_the_nearest_parent_not_owned_by_root(tmp_path):
    fx = Fx(tmp_path)
    closed = fx.tmp / "home of agent-beta"
    (closed / ".engram").mkdir(parents=True)
    (closed / ".engram" / "knowledge.db").write_text("")
    fx.with_config({"agents": [{"name": "alpha"},
                               {"name": "beta", "db": str(closed / ".engram" / "knowledge.db")}]}
                   ).with_unit(user="root")
    closed.chmod(0o000)
    try:
        out = fx.check()
    finally:
        closed.chmod(0o755)
    (line,) = _owner_line(out, "beta")
    assert f'chown {getpass.getuser()}:"$GROUP"' in line
    assert "id -u beta" not in line


@posix_only
def test_seat_directory_owner_is_not_taken_from_a_root_owned_parent(tmp_path):
    fx = Fx(tmp_path)
    fx.with_config({"agents": [{"name": "beta", "db": "/nonexistent/knowledge.db"}]}
                   ).with_unit(user="root")
    (line,) = _owner_line(fx.check(), "beta")
    assert "id -u beta" in line


# --- the repair says what it dropped --------------------------------------------------------------


@posix_only
def test_repair_names_the_default_it_dropped(tmp_path):
    fx = Fx(tmp_path)
    fx.with_config({"agents": [DB], "default": "alpha"}).with_unit()
    proc = _run_repair(_repair_command(fx.check()))
    assert "dropped 'default' (seat 'alpha')" in proc.stdout, proc.stdout


@posix_only
def test_repair_says_nothing_about_a_default_it_kept(tmp_path):
    fx = Fx(tmp_path)
    fx.with_config({"agents": [DB, {"name": "beta"}], "default": "alpha"}
                   ).with_root("alpha", "beta").with_unit()
    proc = _run_repair(_repair_command(fx.check()))
    assert "changed" in proc.stdout and "dropped" not in proc.stdout


# --- nothing visible: the process list decides ----------------------------------------------------


PAGES = ["beta /usr/bin/python3 -m viz.server --port 5001",
         "beta /Library/Frameworks/Python.app/Contents/MacOS/Python -m engram.viz.server",
         "root /usr/bin/python3 /opt/engram/viz_server.py --config /etc/x.json"]


@pytest.mark.parametrize("line", PAGES)
def test_a_running_dashboard_that_cannot_be_placed_is_unknown(tmp_path, line):
    fx = Fx(tmp_path)
    fx.processes.write_text("alpha /bin/zsh\n" + line + "\n")
    out = fx.check()
    assert out["state"] == "unknown"
    assert any(line in reason for reason in out["reasons"]), out
    assert out["i_do"] == []


def test_a_process_list_that_cannot_be_read_is_unknown(tmp_path):
    fx = Fx(tmp_path)
    fx.processes = fx.tmp / "no such list"
    assert fx.check()["state"] == "unknown"


@posix_only
@pytest.mark.parametrize("body,state", [
    ("echo 'beta python3 -m viz.server'", "unknown"), ("echo 'beta /bin/zsh'", "none"),
    ("exit 1", "unknown"), ("exit 0", "unknown")])
def test_the_process_list_is_read_from_ps(tmp_path, body, state):
    fx = Fx(tmp_path)
    stubs = fx.tmp / "ps stub"
    stubs.mkdir()
    (stubs / "ps").write_text(f"#!/bin/sh\n{body}\n")
    (stubs / "ps").chmod(0o755)
    proc = subprocess.run(
        [sys.executable, str(TOOL), "--unit", str(fx.unit), "--home", str(fx.home),
         "--config", str(fx.config), "--json"], capture_output=True, text=True, timeout=60,
        env={**os.environ, "HOME": str(fx.tmp), "PATH": f"{stubs}:/usr/bin:/bin"})
    assert json.loads(proc.stdout)["state"] == state, proc.stdout + proc.stderr


# --- the block survives an interactive shell ------------------------------------------------------

ZSH = shutil.which("zsh")
needs_zsh = pytest.mark.skipif(ZSH is None, reason="no zsh on this host")


def _guard_for(paste, text):
    """Typed ahead of the block: never go on if a real sudo could be reached."""
    return f'[ "$(command -v sudo)" = {shlex.quote(str(paste.stubs / "sudo"))} ] || exit 9\n' + text


def _assert_pasted(paste, said, fx):
    paste.read_log()
    for trouble in ("unmatched", "parse error", "command not found", "unknown file attribute",
                    "event not found", "no matches found"):
        assert trouble not in said, said
    assert paste.setups == [f"setup --snapshot-root {fx.root}"], said
    assert len(paste.disabled) == 1 and not paste.enabled


@posix_only
@pytest.mark.parametrize("shell", [
    pytest.param([ZSH, "-f", "-i"], id="zsh", marks=needs_zsh),
    pytest.param(["bash", "--norc", "--noprofile", "-i"], id="bash")])
def test_block_fed_to_an_interactive_shell(tmp_path, monkeypatch, capsys, shell):
    fx, out = _system_fixture(tmp_path, monkeypatch, capsys)
    assert "'" in "".join(step["say"] for step in out["you_do"]), "nothing left to trip over"
    paste = Paste(fx.tmp)
    paste.log.write_text("")
    proc = subprocess.run(shell, input=_guard_for(paste, paste_block(out)) + "exit\n",
                          capture_output=True, text=True, env=paste.env(), cwd=fx.tmp,
                          timeout=30, start_new_session=True)
    _assert_pasted(paste, proc.stdout + proc.stderr, fx)


def _bracketed_paste(argv, env, cwd, text):
    """What a terminal does on paste: the whole text between the bracket marks, then Enter."""
    import pty
    import select

    master, slave = pty.openpty()
    proc = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, env=env, cwd=cwd,
                            start_new_session=True)
    os.close(slave)
    said, deadline = b"", time.time() + 30

    def pump(pending, until_exit):
        nonlocal said
        quiet = time.time()
        while time.time() < deadline:
            readable, writable, _ = select.select([master], [master] if pending else [], [], 0.05)
            if readable:
                try:
                    said += os.read(master, 4096)
                except OSError:
                    return
                quiet = time.time()
            if writable:
                pending = pending[os.write(master, pending[:256]):]
            if not pending and not until_exit and time.time() - quiet > 0.7:
                return
            if proc.poll() is not None and not readable:
                return

    try:
        pump(b"", False)  # the first prompt
        pump(b"\x1b[200~" + text.replace("\n", "\r").encode() + b"\x1b[201~\r", False)
        pump(b"exit\r", True)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        os.close(master)
    return said.decode("utf-8", "replace")


@posix_only
@needs_zsh
def test_block_pasted_into_zsh_on_a_terminal(tmp_path, monkeypatch, capsys):
    fx, out = _system_fixture(tmp_path, monkeypatch, capsys)
    paste = Paste(fx.tmp)
    paste.log.write_text("")
    said = _bracketed_paste([ZSH, "-f", "-i"], paste.env(), fx.tmp,
                            _guard_for(paste, paste_block(out)).rstrip("\n"))
    paste.read_log()
    assert paste.setups == [f"setup --snapshot-root {fx.root}"], said[-3000:]
    assert len(paste.disabled) == 1 and not paste.enabled
    assert "zsh: " not in said, said[-3000:]


def test_sentences_in_the_block_are_commands_not_comments(tmp_path):
    fx = Fx(tmp_path)
    SHARED["other seat with db"](fx)
    out = fx.check()
    block = paste_block(out)
    assert block.startswith(sentence_line(out["you_do"][0]["say"]) + "\n")
    for step in out["you_do"]:
        assert sentence_line(step["say"]) in block.splitlines()
        assert "# " + step["say"] not in block


# --- the repair never goes through a link ---------------------------------------------------------


def _linked_config(fx, build):
    build(fx)
    victim = fx.tmp / "victim.json"
    fx.config.rename(victim)
    fx.config.symlink_to(victim)
    return victim


@posix_only
@pytest.mark.parametrize("build", [SINGLE["db only"], SHARED["other seat with db"]],
                         ids=["own", "sudo"])
@pytest.mark.parametrize("raced", [False, True], ids=["link", "link after the test for it"])
def test_repair_refuses_a_config_that_is_a_symlink(tmp_path, build, raced):
    fx = Fx(tmp_path)
    victim = _linked_config(fx, build)
    before = victim.read_bytes()
    command = _repair_command(fx.check())
    if raced:  # the link appears between the script's own test and its open
        command = command.replace("import json, os,", "import os.path\n"
                                  "os.path.islink = lambda p: False\nimport json, os,")
        assert "lambda" in command
    proc = _run_repair(command)
    assert proc.returncode != 0
    assert "symlink" in proc.stdout + proc.stderr
    assert "nothing was changed" in proc.stdout + proc.stderr
    assert "Traceback" not in proc.stderr
    assert victim.read_bytes() == before and fx.config.is_symlink()
    assert not _backups(fx) and not list(fx.tmp.glob("victim.json.bak-*"))


@posix_only
def test_repair_refuses_a_config_with_a_second_name(tmp_path):
    fx = Fx(tmp_path)
    SINGLE["db only"](fx)
    command = _repair_command(fx.check())
    os.link(fx.config, fx.tmp / "other name")
    before = fx.config.read_bytes()
    proc = _run_repair(command)
    assert proc.returncode != 0 and "nothing was changed" in proc.stdout + proc.stderr
    assert fx.config.read_bytes() == before and not _backups(fx)


@posix_only
def test_repair_writes_no_backup_through_a_planted_link(tmp_path):
    fx = Fx(tmp_path)
    SINGLE["db only"](fx)
    fx.config.chmod(0o640)
    original = fx.config.read_bytes()
    command = _repair_command(fx.check())
    victim = fx.tmp / "victim"
    victim.write_text("keep")
    now = time.time()
    planted = []
    for ahead in range(0, 30):
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now + ahead))
        link = Path(f"{fx.config}.bak-{stamp}")
        link.symlink_to(victim)
        planted.append(link)
    assert _run_repair(command).returncode == 0
    assert victim.read_text() == "keep"
    (backup,) = [b for b in _backups(fx) if not b.is_symlink()]
    assert backup.read_bytes() == original
    assert backup.stat().st_mode & 0o777 == 0o640 == fx.config.stat().st_mode & 0o777
