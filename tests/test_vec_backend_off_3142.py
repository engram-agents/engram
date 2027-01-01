"""The sqlite-vec backend turning off is said out loud (issue #3142).

On a Python built without loadable SQLite extensions (python.org macOS
builds) `_load_vec_extension` turned the backend off and printed nothing.

  C1  turning the backend off prints exactly one stderr line per process;
      success prints nothing; never raises; return/flag behaviour unchanged.
  C2  causes are told apart: no enable_load_extension / the load failed
      (exception type, no paths). A missing module already prints at import.
  C3  engram_vec_probe: never-raising probe on a fresh in-memory connection,
      sharing classification and wording with the loader.
  C4  session-start substrate health: ok adds nothing; off is a warning;
      unknown is informational; a tree without the module still starts.

Every cell uses fake connections and an injected module, so it runs the same
on a Python with and without extension loading.
"""

import importlib.util
import io
import json
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import engram_core as core
import engram_vec_probe as vp

_REPO_ROOT = Path(__file__).resolve().parents[1]
_HOOK_PATH = _REPO_ROOT / "src" / "engram" / "hooks" / "claude" / "engram-session-start-hook.py"

# #4029: in-process hook loads run inside this window (sys.path / sys.modules restored).
pytestmark = pytest.mark.usefixtures("isolate_hook_loads")

SECRET = "/opt/private-dir/vec0.dylib"


class _NoLoaderConn:
    """A connection of a Python built without loadable extensions."""

    def close(self):
        pass


class _LoaderConn(_NoLoaderConn):
    def __init__(self):
        self.calls = []

    def enable_load_extension(self, flag):
        self.calls.append(flag)


class _Vec:
    def __init__(self, raises=None):
        self.raises = raises
        self.loaded = []

    def load(self, conn):
        if self.raises is not None:
            raise self.raises
        self.loaded.append(conn)


class _OperationalError(Exception):
    pass


def _boom():
    return _Vec(raises=_OperationalError(f"cannot open {SECRET}"))


@pytest.fixture
def backend(monkeypatch):
    """A fresh process as far as the loader is concerned."""

    def set_module(module):
        monkeypatch.setattr(core, "_sqlite_vec", module)
        monkeypatch.setattr(core, "_VEC_BACKEND_AVAILABLE", module is not None)
        monkeypatch.setattr(core, "_vec_off_notice", threading.Lock())
        return module

    return set_module


def _stderr_lines(capsys):
    out = capsys.readouterr()
    assert out.out == ""  # stdout is the MCP / hook channel
    return out.err.splitlines()


# ---------------------------------------------------------------- C1 / C2 loader


def test_success_is_silent(backend, capsys):
    vec = backend(_Vec())
    conn = _LoaderConn()
    assert core._load_vec_extension(conn) is True
    assert conn.calls == [True, False] and vec.loaded == [conn]
    assert core._VEC_BACKEND_AVAILABLE is True
    assert _stderr_lines(capsys) == []


def test_no_loader_says_so_once(backend, capsys):
    backend(_Vec())
    assert core._load_vec_extension(_NoLoaderConn()) is False
    assert core._VEC_BACKEND_AVAILABLE is False
    lines = _stderr_lines(capsys)
    assert len(lines) == 1, lines
    assert "enable_load_extension" in lines[0]
    assert "built without loadable SQLite extensions" in lines[0]
    assert core._load_vec_extension(_NoLoaderConn()) is False
    assert _stderr_lines(capsys) == []


def test_load_failure_names_type_not_path(backend, capsys):
    backend(_boom())
    assert core._load_vec_extension(_LoaderConn()) is False
    assert core._VEC_BACKEND_AVAILABLE is False
    lines = _stderr_lines(capsys)
    assert len(lines) == 1, lines
    assert "_OperationalError" in lines[0]
    assert SECRET not in lines[0] and "private-dir" not in lines[0]
    assert "enable_load_extension" not in lines[0]


def test_one_line_per_process_even_if_flag_is_reset(backend, monkeypatch, capsys):
    backend(_Vec())
    core._load_vec_extension(_NoLoaderConn())
    monkeypatch.setattr(core, "_VEC_BACKEND_AVAILABLE", True)
    assert core._load_vec_extension(_NoLoaderConn()) is False
    assert len(_stderr_lines(capsys)) == 1


def test_missing_module_is_not_announced_again(backend, capsys):
    backend(None)
    assert core._load_vec_extension(_LoaderConn()) is False
    assert _stderr_lines(capsys) == []


@pytest.mark.parametrize("stream", ["broken", "none"])
def test_unwritable_stderr_never_raises_or_leaks_to_stdout(backend, monkeypatch, capsys, stream):
    backend(_Vec())
    broken = MagicMock()
    broken.write.side_effect = OSError("closed")
    monkeypatch.setattr(sys, "stderr", broken if stream == "broken" else None)
    assert core._load_vec_extension(_NoLoaderConn()) is False
    assert capsys.readouterr().out == ""


# ---------------------------------------------------------------- C3 probe


def _probe(conn=None, module=None, connect_raises=None, import_raises=None):
    seen = []

    def connect(database, *a, **k):
        seen.append(database)
        if connect_raises is not None:
            raise connect_raises
        return conn

    def import_module(name):
        assert name == "sqlite_vec"
        if import_raises is not None:
            raise import_raises
        return module

    result = vp.probe_vec(connect=connect, import_module=import_module)
    assert all(d == ":memory:" for d in seen), seen
    return result


def test_probe_ok():
    conn = _LoaderConn()
    assert _probe(conn=conn, module=_Vec()) == ("ok", "")
    assert conn.calls == [True, False]


def test_probe_no_loader():
    status, reason = _probe(conn=_NoLoaderConn(), module=_Vec())
    assert status == "no_loader"
    assert "built without loadable SQLite extensions" in reason


def test_probe_no_module():
    status, reason = _probe(conn=_LoaderConn(), import_raises=ImportError(SECRET))
    assert status == "no_module"
    assert "sqlite_vec" in reason and "private-dir" not in reason


def test_probe_load_failed():
    status, reason = _probe(conn=_LoaderConn(), module=_boom())
    assert status == "load_failed"
    assert "_OperationalError" in reason and "private-dir" not in reason


def test_probe_unknown_when_no_connection():
    status, reason = _probe(module=_Vec(), connect_raises=OSError(SECRET))
    assert status == "unknown"
    assert "OSError" in reason and "private-dir" not in reason


def test_probe_default_arguments_never_raise():
    status, _ = vp.probe_vec()
    assert status in ("ok", "no_loader", "no_module", "load_failed")


@pytest.mark.parametrize("conn,module", [(_NoLoaderConn(), _Vec()), (_LoaderConn(), _boom())])
def test_probe_and_loader_use_the_same_words(backend, capsys, conn, module):
    backend(module)
    core._load_vec_extension(conn)
    _, reason = _probe(conn=conn, module=module)
    assert reason in _stderr_lines(capsys)[0]


@pytest.mark.parametrize("status,code", [
    ("ok", 0), ("no_loader", 1), ("no_module", 1), ("load_failed", 1), ("unknown", 3),
])
def test_probe_command_line(monkeypatch, capsys, status, code):
    monkeypatch.setattr(vp, "probe_vec", lambda: (status, "" if status == "ok" else "why"))
    assert vp.main() == code
    out = capsys.readouterr().out
    assert out.startswith(f"sqlite-vec probe: {status}")
    assert ("why" in out) is (status != "ok")


# ---------------------------------------------------------------- C4 hook


def _load_hook(monkeypatch, engram_home: Path, path: Path = _HOOK_PATH):
    monkeypatch.setenv("ENGRAM_HOME", str(engram_home))
    stub_ct = MagicMock()
    stub_ct.write_baseline = MagicMock(return_value=None)
    monkeypatch.setitem(sys.modules, "context_tracker", stub_ct)
    sys.modules.pop("engram_session_start_hook", None)
    spec = importlib.util.spec_from_file_location("engram_session_start_hook", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_main(monkeypatch, mod, tmp_path: Path) -> str:
    # platform=codex defers the MCP pgrep probe, so only this wiring varies.
    hooks_dir = tmp_path / "plugin-runtime" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / "engram-session-start-hook.py").write_text("# test hook path\n")
    (hooks_dir.parent / "platform.json").write_text(json.dumps({"platform": "codex"}))
    monkeypatch.setattr(mod, "__file__", str(hooks_dir / "engram-session-start-hook.py"))
    stdin = json.dumps({"session_id": "s-vec", "source": "startup",
                        "transcript_path": str(tmp_path / "t.jsonl")})
    buf = io.StringIO()
    with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin.encode()))):
        with patch("sys.stdout", buf):
            mod.main()
    return json.loads(buf.getvalue().strip())["hookSpecificOutput"]["additionalContext"]


@pytest.fixture
def hook(tmp_path, monkeypatch):
    home = tmp_path / "engram"
    (home / "sessions").mkdir(parents=True)
    module = _load_hook(monkeypatch, home)
    # The viz liveness probe asks the host's service manager and can add its own
    # warning line when the host is busy.
    monkeypatch.setattr(module, "_check_viz_server_health",
                        lambda *a: ("not-configured", None))
    return module


def test_main_ok_adds_nothing(tmp_path, monkeypatch, hook):
    monkeypatch.setattr(hook, "_probe_vec", lambda: ("ok", ""))
    ctx = _run_main(monkeypatch, hook, tmp_path)
    assert "sqlite-vec" not in ctx
    assert "ENGRAM substrate health" not in ctx


@pytest.mark.parametrize("status", ["no_loader", "no_module", "load_failed"])
def test_main_off_is_a_warning(tmp_path, monkeypatch, hook, status):
    monkeypatch.setattr(hook, "_probe_vec", lambda: (status, f"cause of {status}"))
    ctx = _run_main(monkeypatch, hook, tmp_path)
    lines = ctx.splitlines()
    header = next(i for i, ln in enumerate(lines)
                  if ln.startswith("⚠️  ENGRAM substrate health:"))
    at = lines.index(f"  sqlite-vec: OFF (cause of {status})")
    assert at > header
    assert "semantic search still works" in lines[at + 1]
    assert "slower pure-Python fallback" in lines[at + 1]
    assert "sqlite-vec probe: unknown" not in ctx


@pytest.mark.parametrize("probe", [
    lambda: ("unknown", "probe error (OSError)"),
    lambda: (_ for _ in ()).throw(RuntimeError(SECRET)),
    lambda: ("some-new-status", "x" * 5000),
    None,
], ids=["unknown", "raises", "unrecognised", "module-absent"])
def test_main_cannot_tell_is_info_not_warning(tmp_path, monkeypatch, hook, probe):
    monkeypatch.setattr(hook, "_probe_vec", probe)
    ctx = _run_main(monkeypatch, hook, tmp_path)
    mine = [ln for ln in ctx.splitlines() if "sqlite-vec" in ln]
    assert len(mine) == 1, mine
    assert mine[0].startswith("ℹ️  ENGRAM substrate health: sqlite-vec probe: unknown (")
    assert len(mine[0]) <= 260 and "private-dir" not in ctx
    assert "⚠️" not in ctx


def test_hook_loads_in_a_tree_without_the_module(tmp_path, monkeypatch):
    home = tmp_path / "engram"
    (home / "sessions").mkdir(parents=True)
    monkeypatch.setitem(sys.modules, "engram_vec_probe", None)  # import raises
    mod = _load_hook(monkeypatch, home)
    assert mod._probe_vec is None
    ctx = _run_main(monkeypatch, mod, tmp_path)
    assert "sqlite-vec probe: unknown" in ctx


def test_hook_uses_the_shared_probe(hook):
    assert Path(hook._probe_vec.__code__.co_filename).resolve() == Path(vp.__file__).resolve()
