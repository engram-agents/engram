"""Contract cells for #5318 slice 2: the owner's behind-schema refusal (exit 5) names the remedy.

The line keeps the store path and both versions, then gives, in this order: (1) the step that migrates
the store, (2) "then restart the owner" in the form the launcher takes. Two axes are detected, never
assumed: the tree (plugin | source) and the launcher (systemd unit | launchd job | session hook). An
axis that cannot be detected says `shape unknown: <axis>` and gives both generic steps. The text never
promises self-heal, and a detection error never replaces the refusal or changes exit 5.

No cell starts, stops or signals a real owner or unit; every home is a temporary directory.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

import pytest

from _owner_platform import requires_linux_owner

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC = REPO_ROOT / "src" / "engram"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import engram_core  # noqa: E402
import engramd_owner as eo  # noqa: E402

LATEST = engram_core.LATEST_SCHEMA_VERSION
HOOK_IO = SRC / "hooks" / "claude" / "_engramd_owner_hook_io.py"
KEY_HELPER = SRC / "tools" / "engramd-owner-home-key.sh"
LAUNCH_VARS = ("SYSTEMD_EXEC_PID", "XPC_SERVICE_NAME", "ENGRAMD_OWNER_LAUNCHED_BY", "INVOCATION_ID")
SELF_HEAL = ("will retry", "will start", "by itself", "no action", "automatically", "supervisor")

pytestmark = pytest.mark.owner_schema_gate_real


@pytest.fixture
def home(monkeypatch):
    for name in LAUNCH_VARS:  # the test runner's own launcher must not leak into a cell
        monkeypatch.delenv(name, raising=False)
    d = tempfile.mkdtemp(prefix="r18-")
    try:
        conn = sqlite3.connect(os.path.join(d, "knowledge.db"))
        conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY)")
        conn.execute(f"PRAGMA user_version = {LATEST - 1}")
        conn.commit()
        conn.close()
        yield Path(d)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _tree(tmp_path: Path, kind: str) -> Path:
    """A minimal owner tree of `kind`, carrying a copy of the real home-key helper."""
    root = tmp_path / f"tree-{kind}"
    (root / "tools").mkdir(parents=True)
    shutil.copy(KEY_HELPER, root / "tools" / KEY_HELPER.name)
    if kind == "plugin":
        (root / ".engram-build-manifest.json").write_text("{}")
        (root / "hooks").mkdir()  # the flattened layout: hooks/, no hooks/claude/
    elif kind == "source":
        (root / "hooks" / "claude").mkdir(parents=True)
    return root


def _key(home: Path) -> str:
    return hashlib.sha256(os.fsencode(os.path.realpath(home))).hexdigest()[:8]


def _cgroup(monkeypatch, directory: Path, text: str | None) -> None:
    """Point the module's cgroup file at `text` (None: a file that cannot be read)."""
    import engramd_remedy

    path = Path(directory) / "cgroup"
    if text is not None:
        path.write_text(text)
    monkeypatch.setattr(engramd_remedy, "_CGROUP_PATH", str(path), raising=False)


def _user_unit(unit: str) -> str:
    return f"0::/user.slice/user-1000.slice/user@1000.service/app.slice/{unit}\n"


def _set_launcher(monkeypatch, launcher: str, home: Path, directory: Path) -> None:
    if launcher == "unit":
        monkeypatch.setenv("SYSTEMD_EXEC_PID", str(os.getpid()))
        _cgroup(monkeypatch, directory, _user_unit(f"engramd-owner-{_key(home)}.service"))
    elif launcher == "launchd":
        monkeypatch.setenv("XPC_SERVICE_NAME", f"com.engram.engramd-owner.{_key(home)}")
    elif launcher == "hook":
        monkeypatch.setenv("ENGRAMD_OWNER_LAUNCHED_BY", "session-hook")


def _refusal(monkeypatch, tmp_path, home: Path, tree: str, launcher: str) -> str:
    """The real gate's refusal, with the owner's tree directory pointed at a fixture tree."""
    monkeypatch.setattr(eo, "_OWNER_TREE_DIR", _tree(tmp_path, tree), raising=False)
    _set_launcher(monkeypatch, launcher, home, tmp_path)
    with pytest.raises(eo.OwnerStoreBehindSchema) as ei:
        eo._require_store_schema_current(home / "knowledge.db")
    msg = str(ei.value)
    assert "\n" not in msg, msg
    assert str(home / "knowledge.db") in msg, msg
    assert f"schema version {LATEST - 1}" in msg and f"requires {LATEST}" in msg, msg
    for promise in SELF_HEAL:
        assert promise not in msg.lower(), (promise, msg)
    low = msg.lower()
    assert 0 <= low.find("migrate the store") < low.find("then restart the owner"), msg
    return msg


PLUGIN_MIGRATE = ("reconnect the engram MCP server (/mcp in Claude Code), then call any engram tool "
                  "(for example engram_stats)")
SOURCE_MIGRATE = "restart server.py from this source tree, then call any engram tool"
UNKNOWN_MIGRATE = "restart whatever runs server.py, then call any engram tool"
UNKNOWN_RESTART = "restart the owner the way it was started"


def test_plugin_unit(monkeypatch, tmp_path, home):
    msg = _refusal(monkeypatch, tmp_path, home, "plugin", "unit")
    assert PLUGIN_MIGRATE in msg, msg
    assert f"systemctl --user restart engramd-owner-{_key(home)}.service" in msg, msg
    assert "shape unknown" not in msg, msg


def test_plugin_launchd(monkeypatch, tmp_path, home):
    msg = _refusal(monkeypatch, tmp_path, home, "plugin", "launchd")
    assert PLUGIN_MIGRATE in msg, msg
    assert f"launchctl kickstart -k gui/{os.getuid()}/com.engram.engramd-owner.{_key(home)}" in msg, msg
    assert "systemctl" not in msg and "shape unknown" not in msg, msg


def test_plugin_hook(monkeypatch, tmp_path, home):
    msg = _refusal(monkeypatch, tmp_path, home, "plugin", "hook")
    assert PLUGIN_MIGRATE in msg, msg
    assert "the next session start launches it" in msg and "nothing to kill" in msg, msg
    assert "systemctl" not in msg and "launchctl" not in msg and "shape unknown" not in msg, msg


def test_source_tree(monkeypatch, tmp_path, home):
    msg = _refusal(monkeypatch, tmp_path, home, "source", "unit")
    assert SOURCE_MIGRATE in msg, msg
    assert "/mcp" not in msg and "shape unknown" not in msg, msg
    assert f"engramd-owner-{_key(home)}.service" in msg, msg


@pytest.mark.parametrize("tree,migrate", [("plugin", PLUGIN_MIGRATE), ("source", SOURCE_MIGRATE)])
def test_unknown_launcher_keeps_the_trees_migrate_step(monkeypatch, tmp_path, home, tree, migrate):
    msg = _refusal(monkeypatch, tmp_path, home, tree, "none")
    assert "shape unknown: launcher." in msg and migrate in msg and UNKNOWN_RESTART in msg, msg
    assert "systemctl" not in msg and "launchctl" not in msg and "surface daemon" not in msg, msg


def test_unknown_tree_keeps_a_known_restart_command(monkeypatch, tmp_path, home):
    msg = _refusal(monkeypatch, tmp_path, home, "neither", "unit")
    assert "shape unknown: tree." in msg and UNKNOWN_MIGRATE in msg, msg
    assert f"systemctl --user restart engramd-owner-{_key(home)}.service" in msg, msg
    assert UNKNOWN_RESTART not in msg and "/mcp" not in msg, msg


def test_both_axes_unknown(monkeypatch, tmp_path, home):
    msg = _refusal(monkeypatch, tmp_path, home, "neither", "none")
    assert "shape unknown: tree, launcher." in msg and UNKNOWN_MIGRATE in msg and UNKNOWN_RESTART in msg, msg
    assert "/mcp" not in msg and "systemctl" not in msg and "launchctl" not in msg, msg


@pytest.mark.parametrize("cgroup", [
    "0::/system.slice/engramd-owner-{key}.service\n",                                   # a SYSTEM unit
    "0::/user.slice/user-1000.slice/user@1000.service/app.slice/other.service\n",        # another unit
    "0::/user.slice/user-1000.slice/user@1000.service/app.slice/engramd-owner-00000000.service\n",
    "0::/user.slice/user-1000.slice/session-3.scope\n",
    "",
    None,                                                                                # unreadable
], ids=["system-unit", "other-unit", "other-home", "session-scope", "empty", "unreadable"])
def test_a_unit_is_named_only_when_the_cgroup_shows_this_homes_user_unit(monkeypatch, tmp_path, home, cgroup):
    monkeypatch.setenv("SYSTEMD_EXEC_PID", str(os.getpid()))
    _cgroup(monkeypatch, tmp_path, None if cgroup is None else cgroup.replace("{key}", _key(home)))
    msg = _refusal(monkeypatch, tmp_path, home, "plugin", "none")
    assert "shape unknown: launcher." in msg and "systemctl" not in msg, msg


def test_a_cgroup_v1_systemd_line_is_read(monkeypatch, tmp_path, home):
    unit = f"engramd-owner-{_key(home)}.service"
    monkeypatch.setenv("SYSTEMD_EXEC_PID", str(os.getpid()))
    _cgroup(monkeypatch, tmp_path,
            f"2:cpu:/user.slice\n1:name=systemd:/user.slice/user-1000.slice/user@1000.service/{unit}\n")
    msg = _refusal(monkeypatch, tmp_path, home, "plugin", "none")
    assert f"systemctl --user restart {unit}" in msg, msg


@pytest.mark.parametrize("label", ["com.engram.engramd-owner.00000000", "com.engram.surface-daemon.{key}"],
                         ids=["another-homes-owner", "surface-daemon"])
def test_only_this_homes_owner_label_is_a_launchd_owner(monkeypatch, tmp_path, home, label):
    monkeypatch.setenv("XPC_SERVICE_NAME", label.replace("{key}", _key(home)))
    msg = _refusal(monkeypatch, tmp_path, home, "plugin", "none")
    assert "shape unknown: launcher." in msg and "launchctl" not in msg, msg


def test_a_manifest_only_in_the_parent_directory_is_not_a_plugin_tree(monkeypatch, tmp_path, home):
    parent = tmp_path / "outer"
    (parent / "tree").mkdir(parents=True)
    (parent / ".engram-build-manifest.json").write_text("{}")
    monkeypatch.setattr(eo, "_OWNER_TREE_DIR", parent / "tree")
    monkeypatch.setenv("ENGRAMD_OWNER_LAUNCHED_BY", "session-hook")
    with pytest.raises(eo.OwnerStoreBehindSchema) as ei:
        eo._require_store_schema_current(home / "knowledge.db")
    assert "shape unknown: tree." in str(ei.value) and "/mcp" not in str(ei.value), str(ei.value)


def test_the_key_helper_call_is_bounded(monkeypatch, tmp_path, home):
    import engramd_remedy

    assert 0 < engramd_remedy._KEY_HELPER_BOUND_SECONDS <= 5.0
    monkeypatch.setattr(engramd_remedy, "_KEY_HELPER_BOUND_SECONDS", 0.5)
    tree = _tree(tmp_path, "plugin")
    (tree / "tools" / KEY_HELPER.name).write_text("exec sleep 20\n")
    monkeypatch.setattr(eo, "_OWNER_TREE_DIR", tree)
    monkeypatch.setenv("XPC_SERVICE_NAME", f"com.engram.engramd-owner.{_key(home)}")
    began = time.monotonic()
    with pytest.raises(eo.OwnerStoreBehindSchema) as ei:
        eo._require_store_schema_current(home / "knowledge.db")
    assert time.monotonic() - began < 10
    assert "shape unknown:" in str(ei.value) and "launchctl" not in str(ei.value), str(ei.value)


@pytest.mark.parametrize("name,value", [
    ("INVOCATION_ID", "0123456789abcdef0123456789abcdef"),
    ("SYSTEMD_EXEC_PID", "1"),            # inherited from a parent unit: not this process
    ("XPC_SERVICE_NAME", "0"),            # what a macOS terminal carries
    ("XPC_SERVICE_NAME", "com.example.agent"),
    ("ENGRAMD_OWNER_LAUNCHED_BY", "someone-else"),
])
def test_inherited_or_foreign_evidence_is_unknown(monkeypatch, tmp_path, home, name, value):
    monkeypatch.setenv(name, value)
    msg = _refusal(monkeypatch, tmp_path, home, "plugin", "none")
    assert "shape unknown: launcher." in msg, msg


def test_the_supervisors_own_evidence_beats_an_inherited_marker(monkeypatch, tmp_path, home):
    monkeypatch.setenv("ENGRAMD_OWNER_LAUNCHED_BY", "session-hook")
    msg = _refusal(monkeypatch, tmp_path, home, "plugin", "unit")
    assert "systemctl --user restart" in msg, msg


def test_an_unnameable_unit_is_unknown_not_guessed(monkeypatch, tmp_path, home):
    tree = _tree(tmp_path, "plugin")
    (tree / "tools" / KEY_HELPER.name).write_text("exit 1\n")
    monkeypatch.setattr(eo, "_OWNER_TREE_DIR", tree, raising=False)
    _set_launcher(monkeypatch, "unit", home, tmp_path)
    with pytest.raises(eo.OwnerStoreBehindSchema) as ei:
        eo._require_store_schema_current(home / "knowledge.db")
    msg = str(ei.value)
    assert "shape unknown: launcher." in msg and "systemctl" not in msg, msg


def test_the_real_source_tree_is_detected_as_source(monkeypatch, tmp_path, home):
    _set_launcher(monkeypatch, "hook", home, tmp_path)
    with pytest.raises(eo.OwnerStoreBehindSchema) as ei:
        eo._require_store_schema_current(home / "knowledge.db")
    assert SOURCE_MIGRATE in str(ei.value), str(ei.value)


@pytest.mark.parametrize("failure", ["raises", "not_importable"])
@requires_linux_owner
def test_a_detection_error_keeps_the_refusal_and_exit_5(monkeypatch, home, capsys, failure):
    if failure == "raises":
        import engramd_remedy

        def boom(*_a, **_k):
            raise RuntimeError("planted\nsecond line")

        monkeypatch.setattr(engramd_remedy, "restart_step", boom)
    else:
        monkeypatch.setitem(sys.modules, "engramd_remedy", None)
    monkeypatch.setenv("ENGRAM_HOME", str(home))
    monkeypatch.setattr(eo.EngramdOwner, "wait_forever", lambda self: pytest.fail("owner started"))
    assert eo.main([]) == eo.EXIT_STORE_BEHIND_SCHEMA == 5
    err = capsys.readouterr().err.strip()
    assert len(err.splitlines()) == 1 and "planted" not in err, err
    assert f"schema version {LATEST - 1}" in err and f"requires {LATEST}" in err, err
    assert "shape unknown: tree, launcher." in err, err
    assert 0 <= err.lower().find("migrate the store") < err.lower().find("then restart the owner"), err


HOME_CHARS = 120
QUOTING_FLAGS = {k: True for k in ("session_start_reads_via_owner", "stop_reads_via_owner",
                                   "surface_reads_via_owner", "user_identity_reads_via_owner")}


@pytest.mark.parametrize("platform", ["floor", "claude-code"])
@pytest.mark.parametrize("wrapper", ["generic", "no-gui"])
def test_the_hook_delivers_the_whole_remedy(monkeypatch, tmp_path, wrapper, platform):
    """The real gate's line, appended by the launched owner, read back by refusal_since, composed by
    start-engramd-owner.sh and delivered by report(): the whole migrate step and the whole restart step
    must be in the injected context, for a 120-character ENGRAM_HOME with several flags on."""
    from test_owner_launcher_3663 import Seat, context_lines
    from test_owner_launchd_3709 import DSeat

    for name in LAUNCH_VARS:
        monkeypatch.delenv(name, raising=False)
    base = Path(tempfile.mkdtemp(prefix="h18-"))
    try:
        seat = Seat(base) if wrapper == "generic" else DSeat(base / "seat")
        if platform == "claude-code":
            (seat.plugin / "platform.json").write_text('{"platform": "claude-code"}')
        eh = seat.eh.resolve()
        while len(str(eh)) < HOME_CHARS:
            eh = eh / ("d" * min(40, max(1, HOME_CHARS - len(str(eh)) - 1)))
        eh.mkdir(parents=True)
        conn = sqlite3.connect(str(eh / "knowledge.db"))
        conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY)")
        conn.execute(f"PRAGMA user_version = {LATEST - 1}")
        conn.commit()
        conn.close()
        (eh / "config.json").write_text(json.dumps({"engramd": QUOTING_FLAGS}))
        monkeypatch.setattr(eo, "_OWNER_TREE_DIR", _tree(tmp_path, "plugin"))
        monkeypatch.setenv("ENGRAMD_OWNER_LAUNCHED_BY", "session-hook")  # what launch() sets
        with pytest.raises(eo.OwnerStoreBehindSchema) as ei:
            eo._require_store_schema_current(eh / "knowledge.db")
        line = f"[engramd] {ei.value}"
        quoted = "'" + line.replace("'", "'\\''") + "'"
        seat.pre_script.write_text(f"printf '%s\\n' {quoted} >&2\nexit 5\n")
        extra = {"ENGRAM_HOME": str(eh)}
        if wrapper == "generic":
            seat.systemctl("nobus")
            r = seat.run(extra_env=extra)
            out = r.stdout
        else:
            seat.launchctl("no_gui_domain")
            _rc, out, _err, _ = seat.run_timed(extra, limit=20.0)
        delivered = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        logged = [ln for ln in (eh / "engramd-owner.log").read_text().splitlines()
                  if "[start-engramd-owner]" in ln and "Its last line:" in ln]
        assert len(logged) == 1, (out, logged)
        composed = logged[0].split("[start-engramd-owner] ", 1)[1]
        print(f"composed={len(composed)} quoted={len(str(ei.value))} wrapper={wrapper}")
        assert composed.startswith("OWNER REFUSED") == (wrapper == "no-gui"), composed
        migrate = f"First migrate the store: {PLUGIN_MIGRATE}."
        restart = ("Then restart the owner: the next session start launches it "
                   "(this process has exited; nothing to kill)")
        assert migrate in delivered, (len(composed), delivered)
        assert restart in delivered, (len(composed), delivered)
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_the_hook_launchers_child_carries_the_marker_and_no_supervisor_evidence(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("hook_io_5318_launch", HOOK_IO)
    hio = importlib.util.module_from_spec(spec)
    monkeypatch.syspath_prepend(str(HOOK_IO.parent))
    spec.loader.exec_module(hio)
    monkeypatch.setenv("SYSTEMD_EXEC_PID", "12345")
    monkeypatch.setenv("XPC_SERVICE_NAME", "com.engram.engramd-owner.0123abcd")
    stub = tmp_path / "stub_owner.py"
    stub.write_text(
        "import os\n"
        "for n in ('ENGRAMD_OWNER_LAUNCHED_BY', 'SYSTEMD_EXEC_PID', 'XPC_SERVICE_NAME', 'ENGRAM_HOME'):\n"
        "    print(n + '=' + os.environ.get(n, '<unset>'))\n")
    result = hio.launch(str(tmp_path), sys.executable, str(stub))
    os.waitpid(int(result.split()[0]), 0)
    assert (tmp_path / "engramd-owner.log").read_text().splitlines() == [
        "ENGRAMD_OWNER_LAUNCHED_BY=session-hook",
        "SYSTEMD_EXEC_PID=<unset>",
        "XPC_SERVICE_NAME=<unset>",
        f"ENGRAM_HOME={tmp_path}",
    ]
    assert os.environ["SYSTEMD_EXEC_PID"] == "12345"  # the launcher's own environment is untouched


def test_an_inherited_exec_pid_inside_the_right_unit_is_not_this_process(monkeypatch, tmp_path, home):
    """The cgroup alone would pass (a child of the unit): SYSTEMD_EXEC_PID must name THIS process."""
    monkeypatch.setenv("SYSTEMD_EXEC_PID", "1")
    _cgroup(monkeypatch, tmp_path, _user_unit(f"engramd-owner-{_key(home)}.service"))
    msg = _refusal(monkeypatch, tmp_path, home, "plugin", "none")
    assert "shape unknown: launcher." in msg and "systemctl" not in msg, msg


def test_the_first_service_part_must_be_the_user_manager(monkeypatch, tmp_path, home):
    """A unit nested below some other `.service` (not `user@<uid>.service`) is not a user unit."""
    monkeypatch.setenv("SYSTEMD_EXEC_PID", str(os.getpid()))
    _cgroup(monkeypatch, tmp_path,
            f"0::/system.slice/runner.service/engramd-owner-{_key(home)}.service\n")
    msg = _refusal(monkeypatch, tmp_path, home, "plugin", "none")
    assert "shape unknown: launcher." in msg and "systemctl" not in msg, msg
