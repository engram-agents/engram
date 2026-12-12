"""engram#5100 slice 4, round 4, group D: a test that hands a temp root to the snapshot reader
resolves it first.

The reader refuses a root path with a symlink in it (the `..` and symlink checks on the root and the
chain above it), and on a Mac `tempfile.mkdtemp()` returns a path under `/var/...`, which is a symlink
to `/private/var/...`. A test that passed the raw temp path to `snapshot_root`, `list_seats`,
`open_shared` or `check_root` therefore failed there and nowhere else. The contract: such a test
resolves it first, `os.path.realpath(tempfile.mkdtemp(...))` (or the realpath of a
`TemporaryDirectory().name`). The reader is not weakened to make them pass.

The cell reproduces the Mac condition on any host: `TMPDIR` is a symlink to a real directory, and the
test files that build a temp root for the reader run under it. (pytest's own `tmp_path` is already
resolved, so the files that use only it are not affected; the five sites below are the raw `tempfile`
ones.)
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent

# file -> the number of raw tempfile roots in it that reach the reader
SITES = {
    "test_viz_server_stats.py": 1,
    "test_viz_server_autodetect.py": 1,
    "test_viz_server_main_dispatch.py": 1,
    "test_viz_moments.py": 2,
}


@pytest.mark.parametrize("name", sorted(SITES))
def test_r4_gd_every_raw_temp_root_that_reaches_the_reader_is_resolved(name):
    """Static half: each raw `tempfile` root in these files sits inside `os.path.realpath(...)`."""
    text = (TESTS / name).read_text(encoding="utf-8")
    assert text.count("os.path.realpath(") >= SITES[name], name


def test_r4_gd_the_four_files_pass_with_tmpdir_a_symlink(tmp_path):
    """Dynamic half, the Mac condition: TMPDIR points at a symlink to a real directory."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    os.symlink(real, link)
    files = [str(TESTS / n) for n in sorted(SITES)]
    env = {**os.environ, "TMPDIR": str(link)}
    out = subprocess.run([sys.executable, "-m", "pytest", *files, "-q", "-p", "no:cacheprovider",
                          "-x"], capture_output=True, text=True, env=env, cwd=str(ROOT))
    tail = (out.stdout + out.stderr)[-1500:]
    assert out.returncode == 0, tail
    assert re.search(r"\d+ passed", out.stdout), tail
