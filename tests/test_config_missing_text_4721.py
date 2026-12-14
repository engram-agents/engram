"""engram#4721 item 2: ConfigMissingError keeps its recovery text when
engram_file_guard cannot be imported.

The message is built through the lazy ``_fg()`` import (the backup infix and the
backup listing).  Before the fix, a layout without engram_file_guard turned the
absent-config raise into ModuleNotFoundError and lost the recovery text.

Each cell runs in a fresh interpreter so the blocked import cannot leak into
other tests' module cache.  The arm blocks the import (``sys.modules[...] = None``
makes ``import engram_file_guard`` raise ImportError) and first proves the block
holds; the control runs the same code with the module importable.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "engram"

CHILD = r"""
import json, sys
block = sys.argv[1] == "block"
if block:
    sys.modules["engram_file_guard"] = None
import engram_config_io as c
try:
    import engram_file_guard  # noqa: F401
    guard_importable = True
except ImportError:
    guard_importable = False
try:
    e = c.ConfigMissingError(sys.argv[2])
    out = {"type": type(e).__name__, "is_fnf": isinstance(e, FileNotFoundError), "msg": str(e)}
except BaseException as exc:  # the pre-fix failure: ModuleNotFoundError here
    out = {"type": type(exc).__name__, "is_fnf": False, "msg": str(exc)}
out["guard_importable"] = guard_importable
print(json.dumps(out))
"""


def _run(mode: str, cfg: Path) -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC)
    r = subprocess.run(
        [sys.executable, "-c", CHILD, mode, str(cfg)],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_blocked_file_guard_keeps_recovery_text(tmp_path):
    cfg = tmp_path / "config.json"
    out = _run("block", cfg)
    assert out["guard_importable"] is False, "the arm must really block engram_file_guard"
    assert out["type"] == "ConfigMissingError", out
    assert out["is_fnf"] is True
    msg = out["msg"]
    assert str(cfg) in msg
    assert "No backups could be listed" in msg
    assert "engram_file_guard could not be imported: ModuleNotFoundError" in msg
    assert "cp -p <the backup you chose>" in msg
    assert "write-default-config.py" in msg


def test_control_importable_file_guard_unchanged(tmp_path):
    cfg = tmp_path / "config.json"
    out = _run("allow", cfg)
    assert out["guard_importable"] is True
    assert out["type"] == "ConfigMissingError", out
    msg = out["msg"]
    assert "No backups could be listed" not in msg
    assert "No backup was found beside it" in msg
    assert "config.json.engram-backup.<UTC stamp>" in msg
    assert "cp -p <the backup you chose>" in msg


def test_control_backups_listed_when_present(tmp_path):
    cfg = tmp_path / "config.json"
    backup = tmp_path / "config.json.engram-backup.20261201T000000Z"
    backup.write_text(json.dumps({"self_lineage": "x:y"}))
    out = _run("allow", cfg)
    assert "Backups beside it, newest first:" in out["msg"]
    assert backup.name in out["msg"]
