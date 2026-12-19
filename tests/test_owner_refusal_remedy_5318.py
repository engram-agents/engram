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
import os
import shutil
import sqlite3
import sys
import tempfile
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


def _set_launcher(monkeypatch, launcher: str) -> None:
    if launcher == "unit":
        monkeypatch.setenv("SYSTEMD_EXEC_PID", str(os.getpid()))
    elif launcher == "launchd":
        monkeypatch.setenv("XPC_SERVICE_NAME", "com.engram.engramd-owner.0123abcd")
    elif launcher == "hook":
        monkeypatch.setenv("ENGRAMD_OWNER_LAUNCHED_BY", "session-hook")


def _refusal(monkeypatch, tmp_path, home: Path, tree: str, launcher: str) -> str:
    """The real gate's refusal, with the owner's tree directory pointed at a fixture tree."""
    monkeypatch.setattr(eo, "_OWNER_TREE_DIR", _tree(tmp_path, tree), raising=False)
    _set_launcher(monkeypatch, launcher)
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


PLUGIN_MIGRATE = "restart the surface daemon or reconnect the engram MCP server (/mcp in Claude Code)"
SOURCE_MIGRATE = "restart whatever runs server.py or the surface daemon from this source tree"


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


@pytest.mark.parametrize("tree,launcher,axis", [
    ("neither", "unit", "tree"),
    ("plugin", "none", "launcher"),
    ("source", "none", "launcher"),
    ("neither", "none", "tree, launcher"),
])
def test_unknown_shape(monkeypatch, tmp_path, home, tree, launcher, axis):
    msg = _refusal(monkeypatch, tmp_path, home, tree, launcher)
    assert f"shape unknown: {axis}." in msg, msg
    assert "restart the surface daemon or whatever runs server.py" in msg, msg
    assert "restart the owner the way it was started" in msg, msg
    assert "/mcp" not in msg and "systemctl" not in msg and "launchctl" not in msg, msg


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
    _set_launcher(monkeypatch, "unit")
    with pytest.raises(eo.OwnerStoreBehindSchema) as ei:
        eo._require_store_schema_current(home / "knowledge.db")
    msg = str(ei.value)
    assert "shape unknown: launcher." in msg and "systemctl" not in msg, msg


def test_the_real_source_tree_is_detected_as_source(monkeypatch, home):
    _set_launcher(monkeypatch, "hook")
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

        monkeypatch.setattr(engramd_remedy, "detect_launcher", boom)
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


@pytest.mark.parametrize("launcher", ["unit", "launchd", "hook", "none"])
@pytest.mark.parametrize("tree", ["plugin", "source", "neither"])
def test_the_session_hooks_quote_keeps_both_steps(monkeypatch, tmp_path, tree, launcher):
    """The hook quotes the owner's line clipped at 400 characters: for an ordinary home length
    (a 38-character store path) the clip must not cut the remedy."""
    spec = importlib.util.spec_from_file_location("hook_io_5318", HOOK_IO)
    hio = importlib.util.module_from_spec(spec)
    monkeypatch.syspath_prepend(str(HOOK_IO.parent))
    spec.loader.exec_module(hio)
    for name in LAUNCH_VARS:
        monkeypatch.delenv(name, raising=False)
    _set_launcher(monkeypatch, launcher)
    import engramd_remedy

    text = engramd_remedy.remedy_text(
        tmp_path / "knowledge.db", env=os.environ, pid=os.getpid(), tree_dir=_tree(tmp_path, tree))
    line = (f"the store at /var/lib/some-seat/engram/knowledge.db is at schema version {LATEST - 1}, "
            f"but this owner requires {LATEST}. {text}")
    assert len(line) <= hio.REFUSAL_CLIP_CHARS, (len(line), line)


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
