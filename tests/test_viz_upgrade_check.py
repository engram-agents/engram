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
    lines = []
    for step in out["you_do"]:
        lines.append("# " + step["say"])
        lines.extend(step["commands"])
    return "\n".join(lines) + "\n"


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


def test_both_lists_say_when_they_are_empty(tmp_path):
    proc = Fx(tmp_path).run(json_out=False)
    assert proc.returncode == 0
    assert "I do: nothing." in proc.stdout
    assert "You do: nothing." in proc.stdout


def test_text_and_json_carry_the_same_content(tmp_path):
    fx = Fx(tmp_path)
    SHARED["other seat with db"](fx)
    out = fx.check()
    text = fx.run(json_out=False).stdout
    assert "state: shared" in text
    for step in out["i_do"] + out["you_do"]:
        assert step["say"] in text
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
    assert "operator-setup-viz.sh" in paste_block(out)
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
