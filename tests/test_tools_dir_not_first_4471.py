"""#4471: importing a tools module must not hide the src/forum package.

`src/engram/tools/` holds `forum.py` (the CLI). A tools module that puts
its own folder FIRST on `sys.path` makes the bare name `forum` resolve to
that CLI file for the rest of the process, so a later `import forum.server`
fails with "'forum' is not a package". The reported case was
`tools/test_forum_cli.py` run before `tests/test_baton.py` (9 red cells);
the trigger is any in-process import of such a module.

The cells pin the ordering property itself, as the issue's trace asked:
after loading each module the way the tests load it, `forum` still
resolves to the package.

Bounds: B1 covers the eight modules that used the exact spelling
`sys.path.insert(0, str(Path(__file__).resolve().parent))`. Three
extensionless scripts insert the same folder under another name
(`engram-snapshot`, `secret-env`, `secret-put`) and are left as they are:
`engram-snapshot` imports the CLI by the bare name `forum` on purpose, so
appending would change what it imports in-process. S1 is a text check on
that one spelling, not an analysis of every way to edit `sys.path`
(tests/test_syspath_shadow_guard.py guards the test files).

B1 runs each module twice: with src/ FIRST on `sys.path` (as
tests/conftest.py arranges) and with src/ LAST. The second placement is the
one that tells an append from an insert at any index above 0: with src/
first, `sys.path.insert(1, ...)` still lands after src/ and passes.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = REPO_ROOT / "src" / "engram" / "tools"

_MODULES = [
    "_status_derive.py",
    "baton-migrate-to-coord-store.py",
    "baton.py",
    "engram-loop-gate.py",
    "engram-mode.py",
    "forum.py",
    "ia.py",
    "secrets_check.py",
]

# Loads one tools module by file path (as the direct-import tests do), with
# src/ and the repo root on sys.path (as tests/conftest.py and
# tools/test_forum_cli.py arrange), then reports what `forum` resolves to.
_PROBE = r"""
import importlib.machinery, importlib.util, sys
root, src, path, where = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
if where == "first":
    sys.path[:0] = [src, root]
else:
    sys.path.extend([src, root])
loader = importlib.machinery.SourceFileLoader("probe_mod", path)
spec = importlib.util.spec_from_loader("probe_mod", loader)
mod = importlib.util.module_from_spec(spec)
loader.exec_module(mod)
if hasattr(mod, "_default_home"):
    try:
        mod._default_home()   # secrets_check edits sys.path only in here
    except Exception:
        pass
spec = importlib.util.find_spec("forum")
print("PACKAGE" if spec.submodule_search_locations else "MODULE " + str(spec.origin))
"""


@pytest.mark.parametrize("where", ["first", "last"])
@pytest.mark.parametrize("name", _MODULES)
def test_b1_forum_stays_the_package_after_import(name, where, tmp_path):
    path = TOOLS_DIR / name
    assert path.is_file(), path
    env = {"HOME": str(tmp_path), "ENGRAM_HOME": str(tmp_path / "eh"),
           "PATH": "/usr/bin:/bin"}
    r = subprocess.run(
        [sys.executable, "-I", "-c", _PROBE, str(REPO_ROOT),
         str(REPO_ROOT / "src"), str(path), where],
        capture_output=True, text=True, timeout=60, cwd=tmp_path, env=env,
    )
    assert r.returncode == 0, r.stderr[-2000:]
    assert r.stdout.strip().splitlines()[-1] == "PACKAGE", (
        f"after loading {name} (src/ {where}), 'forum' resolves to {r.stdout.strip()}"
    )


def test_s1_no_tools_module_puts_its_own_folder_first():
    needle = "sys.path.insert(0, str(Path(__file__).resolve().parent))"
    hits = [
        f"{p.relative_to(REPO_ROOT)}:{i}"
        for p in sorted(TOOLS_DIR.glob("*.py"))
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if line.strip() == needle
    ]
    assert hits == [], hits
