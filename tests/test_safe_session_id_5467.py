"""#5467: a session_id becomes a file name only if it passes `engram_log_emitter.is_safe_session_id`.

Covers the log emitter, the three hooks' fire records and the session-start hook's write sites.
The hooks, by file name so the per-PR test selector picks this file when one changes:
engram-surface-hook.py, engram-user-identity-hook.py, engram-lesson-tripwire-hook.py, engram-session-start-hook.py.
Every file lives under pytest's tmp_path; the ENGRAM home is nested a few levels down so that a
`../../..` escape still lands inside the tree each cell compares.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import engram_log_emitter as el

# #4029: in-process hook loads run inside this window (sys.path / sys.modules restored).
pytestmark = pytest.mark.usefixtures("isolate_hook_loads")

_HOOKS = Path(__file__).resolve().parents[1] / "src" / "engram" / "hooks" / "claude"

UNSAFE = {
    "parent": "../x",
    "issue-repro": "../../../escaped",
    "slash": "a/b",
    "dotdot": "..",
    "leading-dot": ".hidden",
    "backslash": "a\\b",
    "nul": "a\x00b",
    "control": "a\x1bb",
    "trailing-newline": "abc\n",
    "empty": "",
    "too-long": "x" * 129,
    "none": None,
    "non-ascii-letter": "caf\u00e9",
    "non-ascii-digit": "a\u0663",
    "leading-dash": "-abc",
    "leading-underscore": "_abc",
}
SAFE = {
    "uuid": "0c0de000-1b2c-4d3e-8f40-5a6b7c8d9e0f",
    "max-length": "y" * 128,
    "punctuation": "a.b-c_d",
    "inner-dots": "a..b",
    "mixed-case": "AbC-9_Z",
}


def _cells(table):
    return pytest.mark.parametrize("sid", list(table.values()), ids=list(table))


def _tree(root: Path) -> dict:
    """Every entry under root, with each file's bytes."""
    return {str(p.relative_to(root)): (p.read_bytes() if p.is_file() else None) for p in root.rglob("*")}


def _reset(monkeypatch):
    monkeypatch.setattr(el, "_EMITTER_INSTANCE", None)
    monkeypatch.setattr(el, "_UNSAFE_SESSION_ID_WARNED", False, raising=False)


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "a" / "b" / "c" / "home"
    h.mkdir(parents=True)
    (h / "config.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("ENGRAM_HOME", str(h))
    monkeypatch.delenv("ENGRAM_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    _reset(monkeypatch)
    return h


# --- the one definition -------------------------------------------------------------------


@_cells(UNSAFE)
def test_helper_rejects(sid):
    assert el.is_safe_session_id(sid) is False


@_cells(SAFE)
def test_helper_accepts(sid):
    assert el.is_safe_session_id(sid) is True


# --- the emitter --------------------------------------------------------------------------


@_cells(UNSAFE)
def test_an_unsafe_id_writes_nothing_and_warns_once(sid, home, tmp_path, capsys):
    before = _tree(tmp_path)
    first = el.Emitter.init(sid, "", initial_turn=1)
    assert first.emit("engram.test.thing", 1, {}) is None
    assert first.emit("engram.test.thing", 2, {}) is None
    second = el.Emitter.init(sid, "", initial_turn=1)
    assert second.emit("engram.test.thing", 1, {}) is None
    # a second construction in the same process stays quiet too
    assert el.Emitter("../other", "", 1, home / "logs").emit("engram.test.thing", 1, {}) is None
    assert el.Emitter.init("../another", "", initial_turn=1) is first

    assert _tree(tmp_path) == before
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1, err
    assert "session_id" in err
    assert "\x00" not in err and "\x1b" not in err


def test_the_warning_shows_only_a_bounded_repr(home, capsys):
    el.Emitter.init("../\x1b" + "z" * 5000, "", initial_turn=1)
    err = capsys.readouterr().err
    assert "'../\\x1b" in err
    assert len(err) < 300


def test_a_mismatched_unsafe_id_is_not_printed_raw(home, capsys):
    el.Emitter.init("sess_A", "", initial_turn=1)
    el.Emitter.init("../\x1b" + "z" * 5000, "", initial_turn=1)
    err = capsys.readouterr().err
    assert "sess_A" in err
    assert "\x1b" not in err
    assert len(err.splitlines()) == 1
    assert len(err) < 300


@_cells(SAFE)
def test_a_safe_id_writes_the_same_files_as_before(sid, home, capsys):
    emitter = el.Emitter.init(sid, "", initial_turn=1)
    assert emitter.emit("engram.test.thing", 1, {}) is not None
    assert emitter.emit("engram.test.thing", 2, {}) is not None
    written = sorted(p.name for p in (home / "logs" / "sessions").iterdir())
    assert written == [f"{sid}.l1.jsonl", f"{sid}.l2.jsonl"]
    assert capsys.readouterr().err == ""


def test_a_disabled_emitter_stays_silent(home, tmp_path, capsys):
    before = _tree(tmp_path)
    emitter = el.Emitter("../x", "", 1, None)
    assert emitter.emit("engram.test.thing", 1, {}) is None
    assert _tree(tmp_path) == before
    assert capsys.readouterr().err == ""


# --- the three hooks' fire records --------------------------------------------------------

_FIRE_BEGIN = {
    "engram-surface-hook": lambda mod: mod._fire_begin((False, False), time.perf_counter()),
    "engram-user-identity-hook": lambda mod: mod._fire_begin(False, time.perf_counter()),
    "engram-lesson-tripwire-hook": lambda mod: mod._fire_begin(False),
}


def _load_hook(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_") + "_5467", _HOOKS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("hook", list(_FIRE_BEGIN))
@pytest.mark.parametrize("sid", ["../../escape", "abc\n", None], ids=["escape", "trailing-newline", "absent"])
def test_hook_records_an_unsafe_or_absent_id_as_unknown(hook, sid, home, monkeypatch):
    mod = _load_hook(hook)
    _reset(monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": sid})))
    assert _FIRE_BEGIN[hook](mod)["emitter"] is not None
    logs = home / "logs" / "sessions"
    assert [p.name for p in logs.iterdir()] == ["unknown.l1.jsonl"]
    events = [json.loads(line) for line in (logs / "unknown.l1.jsonl").read_text().splitlines()]
    assert [(e["sessionId"], e["event_type"]) for e in events] == [("unknown", "engram.hook.start")]


@pytest.mark.parametrize("hook", list(_FIRE_BEGIN))
def test_hook_keeps_a_safe_id(hook, home, monkeypatch):
    mod = _load_hook(hook)
    _reset(monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": SAFE["uuid"]})))
    _FIRE_BEGIN[hook](mod)
    assert [p.name for p in (home / "logs" / "sessions").iterdir()] == [f"{SAFE['uuid']}.l1.jsonl"]


# --- the session-start hook's write sites -------------------------------------------------

_BAD_FOR_PATH = {k: UNSAFE[k] for k in ("parent", "issue-repro", "leading-dot", "trailing-newline", "too-long")}


@pytest.fixture
def start_hook(home, monkeypatch):
    stub = MagicMock()
    stub.write_baseline = MagicMock(return_value=None)
    monkeypatch.setitem(sys.modules, "context_tracker", stub)
    (home / "sessions").mkdir()
    return _load_hook("engram-session-start-hook")


def _hook_input(sid, tmp_path):
    return {"session_id": sid, "transcript_path": str(tmp_path / "t.jsonl"), "source": "startup"}


@_cells(_BAD_FOR_PATH)
def test_write_marker_skips_an_unsafe_id(sid, start_hook, tmp_path):
    before = _tree(tmp_path)
    assert start_hook.write_marker(_hook_input(sid, tmp_path)) is None
    assert _tree(tmp_path) == before


def test_write_marker_still_writes_a_safe_id(start_hook, home, tmp_path):
    assert start_hook.write_marker(_hook_input(SAFE["uuid"], tmp_path))["session_id"] == SAFE["uuid"]
    assert (home / "sessions" / f"{SAFE['uuid']}.json").is_file()


def test_persist_injected_through_leaves_a_file_outside_sessions_alone(start_hook, home, tmp_path):
    (home / "evil.json").write_text('{"k": 1}', encoding="utf-8")
    before = _tree(tmp_path)
    start_hook._persist_injected_through(str(home), "../evil", "2000-01-01T00:00:00Z")
    assert _tree(tmp_path) == before


def test_persist_injected_through_still_writes_a_safe_id(start_hook, home):
    marker = home / "sessions" / "sess_A.json"
    marker.write_text('{"k": 1}', encoding="utf-8")
    start_hook._persist_injected_through(str(home), "sess_A", "2000-01-01T00:00:00Z")
    assert json.loads(marker.read_text())["injected_through"] == "2000-01-01T00:00:00Z"


@pytest.fixture
def commit_repo(tmp_path, start_hook, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    env = dict(os.environ, GIT_AUTHOR_NAME="Alice", GIT_AUTHOR_EMAIL="alice@example.com",
               GIT_COMMITTER_NAME="Alice", GIT_COMMITTER_EMAIL="alice@example.com")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-q", "-m", "one"],
                   cwd=repo, check=True, env=env)
    monkeypatch.setattr(start_hook, "PIECE_C_REPOS", [str(repo)])
    return repo


@_cells(_BAD_FOR_PATH)
def test_piece_c_sidecar_skips_an_unsafe_id(sid, start_hook, commit_repo, tmp_path):
    before = _tree(tmp_path / "a")
    assert start_hook.piece_c_git_log(sid) == ""
    assert _tree(tmp_path / "a") == before


def test_piece_c_sidecar_still_writes_a_safe_id(start_hook, commit_repo, home):
    assert "written to" in start_hook.piece_c_git_log("sess_A")
    assert (home / "sessions" / "sess_A-piece-c.txt").is_file()


def test_write_sites_still_refuse_a_path_when_the_runtime_import_fails(start_hook, home, tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "engram_log_emitter", None)  # any import of it now raises
    before = _tree(tmp_path)
    assert start_hook.write_marker(_hook_input("../x", tmp_path)) is None
    assert _tree(tmp_path) == before
    assert start_hook.write_marker(_hook_input("sess_A", tmp_path)) is not None
    assert (home / "sessions" / "sess_A.json").is_file()


# --- the degraded mirror accepts exactly what the one definition accepts -------------------

_PARITY = [(v, True) for v in SAFE.values()] + [(v, False) for v in UNSAFE.values()] + [
    (v, False) for v in ("a\nb", "a b", "\u00e9")
]


@pytest.mark.parametrize("blocked", [False, True], ids=["normal-import", "blocked-import"])
@pytest.mark.parametrize("value,accepted", _PARITY, ids=[ascii(v)[:24] for v, _ in _PARITY])
def test_session_start_check_matches_the_helper(value, accepted, blocked, start_hook, monkeypatch):
    if blocked:
        monkeypatch.setitem(sys.modules, "engram_log_emitter", None)  # any import of it now raises
    assert el.is_safe_session_id(value) is accepted
    assert start_hook._session_id_names_a_file(value) is accepted
