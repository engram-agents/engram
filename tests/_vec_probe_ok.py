"""Pin the sqlite-vec probe to "ok" for tests that run the session-start hook (#3142).

The hook asks `engram_vec_probe.probe_vec` whether this Python can load sqlite-vec and adds a
warning when it cannot, so its output differs between hosts. A test that is not about that
warning pins the answer here. Only `probe_vec` is replaced: `load_vec`, which engram_core's
loader uses, stays real. tests/test_vec_backend_off_3142.py must not use this.

Pick by how the test runs the hook:
  in this process: import the autouse fixture `vec_probe_ok`, or call `pin_vec_probe` before
    the hook is loaded (the hook binds the function when it loads);
  in a child, from a runtime copied to a temp tree: `pin_vec_probe_in_tree(root)`;
  in a child, from the source tree: put `CHILD_PRELOAD` at the top of the child's runner.
"""
import importlib
from pathlib import Path

import pytest

_PROBE_SOURCE = Path(__file__).resolve().parent.parent / "src" / "engram" / "engram_vec_probe.py"

# Loaded by file path, so the child's sys.path stays what the test made it.
CHILD_PRELOAD = f"""
import importlib.util as _vu, sys as _vs
_vspec = _vu.spec_from_file_location("engram_vec_probe", {str(_PROBE_SOURCE)!r})
_vmod = _vu.module_from_spec(_vspec)
_vspec.loader.exec_module(_vmod)
_vmod.probe_vec = lambda *a, **k: ("ok", "")
_vs.modules["engram_vec_probe"] = _vmod
"""


def _probe_ok(connect=None, import_module=None):
    return "ok", ""


def pin_vec_probe(monkeypatch) -> None:
    monkeypatch.setattr(importlib.import_module("engram_vec_probe"), "probe_vec", _probe_ok)


def pin_vec_probe_in_tree(root) -> None:
    """Redefine `probe_vec` at the end of the copy of the probe module under `root`."""
    path = Path(root) / "engram_vec_probe.py"
    assert path.is_file() and path.resolve() != _PROBE_SOURCE, path
    with path.open("a", encoding="utf-8") as fh:
        fh.write('\n\ndef probe_vec(connect=None, import_module=None):\n    return "ok", ""\n')


@pytest.fixture(autouse=True)
def vec_probe_ok(monkeypatch):
    pin_vec_probe(monkeypatch)
