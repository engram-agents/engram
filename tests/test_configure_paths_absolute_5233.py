"""Contract cells for #5233 (part of #5097): `_configure_paths` takes an absolute data_dir only.

Written BEFORE the implementation (contract-first, #3045).

A relative data_dir would make the path globals depend on the working directory at call time, and the
failing-owner negative cache key (`str(Path(DB_PATH).resolve())`) would be the only thing standing between two
different stores reached by the same relative spelling. No non-test caller passes one today; the function now
refuses it, before any assignment. Expansion of `~` belongs to the callers (`EngramClient`, `engram_home()`).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_ENGRAM = str(REPO_ROOT / "src" / "engram")
if _SRC_ENGRAM not in sys.path:
    sys.path.insert(0, _SRC_ENGRAM)

import engram_core  # noqa: E402

_PATH_GLOBALS = (
    "DATA_DIR", "DB_PATH", "SNAPSHOT_PATH", "CONFIG_PATH", "LOG_PATH", "FEELING_NUDGE_MARKER",
    "ERROR_INCIDENTS_PATH", "CORNERSTONE_ANCHORS_PATH", "PRINCIPLE_TRIGGERS_PATH",
    "_walguard_last_check", "_walguard_startup_done", "_walguard_disabled_logged",
)


def _snapshot() -> dict:
    return {name: getattr(engram_core, name) for name in _PATH_GLOBALS}


@pytest.fixture(autouse=True)
def _restore_paths():
    original = engram_core.DATA_DIR
    sandbox = engram_core._SANDBOX_ACTIVE
    yield
    engram_core._configure_paths(original)
    engram_core._SANDBOX_ACTIVE = sandbox


def test_a1_a_relative_data_dir_is_refused_with_the_value_and_the_reason():
    with pytest.raises(ValueError) as exc:
        engram_core._configure_paths("rel/dir")
    assert str(exc.value) == "data_dir must be an absolute path, got 'rel/dir'"
    assert "absolute path" in str(exc.value) and repr("rel/dir") in str(exc.value)


def test_a2_the_refusal_changes_no_path_global_and_no_walguard_state():
    before = _snapshot()
    for bad in ("rel/dir", Path("rel/dir"), "~/x", ""):
        with pytest.raises(ValueError):
            engram_core._configure_paths(bad)
        assert _snapshot() == before, bad


def test_a3_a_tilde_path_is_refused_not_expanded():
    with pytest.raises(ValueError) as exc:
        engram_core._configure_paths("~/x")
    assert "'~/x'" in str(exc.value)


def test_a4_a_relative_sandbox_dir_is_refused_before_anything_is_created(tmp_path, monkeypatch):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    before = _snapshot()
    active = engram_core._SANDBOX_ACTIVE
    with pytest.raises(ValueError):
        with engram_core.engram_sandbox(data_dir="rel/dir"):
            pytest.fail("the sandbox body ran")
    assert list(cwd.iterdir()) == [], "the sandbox created something before refusing"
    assert _snapshot() == before
    assert engram_core._SANDBOX_ACTIVE == active


def test_a5_control_an_absolute_data_dir_behaves_as_before(tmp_path):
    engram_core._configure_paths(tmp_path)
    assert engram_core.DATA_DIR == tmp_path
    assert engram_core.DB_PATH == tmp_path / "knowledge.db"
    target = tmp_path / "s"
    with engram_core.engram_sandbox(data_dir=target) as got:
        assert got == target
        assert engram_core.DATA_DIR == target
        assert engram_core._SANDBOX_ACTIVE is True
    assert engram_core.DATA_DIR == tmp_path
