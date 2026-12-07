"""`refusal_since` reads the owner's lines once they carry a UTC prefix (#5058, consumer side).

#3775's launcher helper quotes the owner's last `[engramd] ` line. The owner's lines now read
`[<UTC>] [engramd] ...`, so the helper must strip ONE optional `[YYYY-MM-DDTHH:MM:SSZ] ` first, and the
hook's own report lines (`[<UTC>] [start-engramd-owner] ...`) must still not count. The hand-typed-line
cells below pin the parsing; the end-to-end cell feeds the helper a line written by the REAL owner
through its service entry (the formatter `main()` installs), which is the gap that let this break
silently: the #3775 tests only ever fed it lines somebody typed.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))
REPO = TESTS.parent
SRC = REPO / "src" / "engram"
sys.path.insert(0, str(SRC / "hooks" / "claude"))
import _engramd_owner_hook_io as hio  # noqa: E402

TS = "2026-12-07T13:45:09Z"
REASON = "refusing to start: the store is behind the schema this owner needs; the supervisor will retry"


@pytest.fixture
def home():
    base = Path(os.path.realpath(tempfile.mkdtemp(prefix="k", dir="/tmp")))
    try:
        yield base
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _quote(home: Path, *lines: str) -> str:
    (home / "engramd-owner.log").write_text("".join(ln + "\n" for ln in lines), encoding="utf-8")
    return hio.refusal_since(str(home), "0")


def test_a_prefixed_owner_refusal_is_quoted_without_prefix_or_timestamp(home):
    assert _quote(home, f"[{TS}] [engramd] {REASON}") == REASON.rstrip(". ")


def test_a_prefixed_listening_line_is_not_quoted(home):
    assert _quote(home, f"[{TS}] [engramd] listening on /x/run/engramd.sock (pid 4242)") == ""


def test_a_prefixed_hook_report_line_is_not_quoted(home):
    assert _quote(home, f"[{TS}] [start-engramd-owner] UNSUPERVISED: engramd_owner launched (pid 1)") == ""


def test_an_unprefixed_owner_line_still_counts(home):
    assert _quote(home, f"[engramd] {REASON}") == REASON


def test_a_prefixed_line_older_than_an_unprefixed_one_loses_to_the_last_line(home):
    assert _quote(home, f"[{TS}] [engramd] first", "[engramd] second") == "second"
    assert _quote(home, "[engramd] first", f"[{TS}] [engramd] second") == "second"


@pytest.mark.parametrize("prefix", [
    "[2026-12-07T13:45:09] ",      # no Z
    "[2026-12-07 13:45:09Z] ",     # space for T
    "[2026-12-07T13:45Z] ",        # no seconds
    "[2026-12-07T13:45:09Z]",      # no space after
    "[2026-12-07T13:45:09Z]  ",    # two spaces: ONE optional prefix, not a trim
    "[x] ",
    "2026-12-07T13:45:09Z ",       # no brackets
    f"[{TS}] [{TS}] ",             # only ONE prefix is stripped
])
def test_a_malformed_or_doubled_prefix_does_not_count(home, prefix):
    assert _quote(home, f"{prefix}[engramd] {REASON}") == ""


# ---- end to end: the REAL owner refusal, through main(), then refusal_since ----------------------

def test_e2e_a_real_owner_refusal_line_is_found_by_refusal_since(home):
    os.mkfifo(str(home / "knowledge.db"))  # a planted FIFO store: a real start() refusal, exit 4
    log = home / "engramd-owner.log"
    env = {k: v for k, v in os.environ.items() if not k.startswith("ENGRAM_")}
    env.update({"ENGRAM_HOME": str(home), "ENGRAM_NO_EMBEDDINGS": "1", "PYTHONDONTWRITEBYTECODE": "1"})
    with open(log, "wb") as lf:
        r = subprocess.run([sys.executable, str(SRC / "engramd_owner.py")], stdout=subprocess.DEVNULL, stderr=lf,
                           stdin=subprocess.DEVNULL, env=env, timeout=40)
    assert r.returncode == 4, (r.returncode, log.read_text())
    raw = [ln for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    owner_lines = [ln for ln in raw if re.match(r"^\[\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\] \[engramd\] ", ln)]
    assert owner_lines, f"the real owner wrote no `[<UTC>] [engramd] ` line: {raw}"
    expected = " ".join(re.sub(r"^\[[^\]]+\] \[engramd\] ", "", owner_lines[-1]).split()).rstrip(". ")
    assert "fifo" in expected.lower(), expected
    assert hio.refusal_since(str(home), "0") == expected
