"""Every line the owner writes to its log starts with a UTC timestamp (#5058, part of #2652).

Contract (the issue is the source): with the owner started through its service entry (`main()`),
a record logged by ANY logger in the process, and every direct stderr line, is written as
`[YYYY-MM-DDTHH:MM:SSZ] <message>` with the message byte-identical to before; the level threshold
is unchanged (WARNING and above); importing the module configures nothing; times are UTC whatever TZ.
The cells start the REAL owner in a subprocess, stderr redirected into a log file as the launcher does.
"""
from __future__ import annotations

import ast
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _owner_platform import requires_supported_owner  # noqa: E402
from _owner_store import stamp_current_schema  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "engram"
OWNER_PY = SRC / "engramd_owner.py"
STAMP_RE = re.compile(r"^\[\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\] ")
TIMEOUT = 40.0


@pytest.fixture
def home():
    base = Path(os.path.realpath(tempfile.mkdtemp(prefix="k", dir="/tmp")))
    try:
        yield base
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _env(home, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("ENGRAM_") and k != "TZ"}
    env.update({"ENGRAM_HOME": str(home), "ENGRAM_NO_EMBEDDINGS": "1", "PYTHONDONTWRITEBYTECODE": "1"})
    env.update(extra)
    return env


def _serve(home, **env_extra):
    """Start the real owner (service entry), wait for `listening on`, SIGTERM it; return the log lines and
    the epoch seconds taken just before the start."""
    log = home / "engramd-owner.log"
    t0 = time.time()
    with open(log, "wb") as lf:
        p = subprocess.Popen([sys.executable, str(OWNER_PY)], stdout=subprocess.DEVNULL, stderr=lf,
                             stdin=subprocess.DEVNULL, env=_env(home, **env_extra), start_new_session=True)
        try:
            deadline = time.monotonic() + TIMEOUT
            while time.monotonic() < deadline:
                if b"listening on" in log.read_bytes():
                    break
                if p.poll() is not None:
                    pytest.fail(f"the owner exited early (rc {p.returncode}): {log.read_text()[-600:]}")
                time.sleep(0.1)
            else:
                pytest.fail(f"the owner never said `listening on`: {log.read_text()[-600:]}")
        finally:
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
            try:
                p.wait(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()
    return log.read_text(encoding="utf-8").splitlines(), t0


def _seed(home):
    # A store with no tables: the registry drops every template (one warning each, its own module logger);
    # an unusable unblock-runs file makes the engramd_owner logger write one error at start.
    stamp_current_schema(home / "knowledge.db")
    (home / "unblock-runs.json").write_text("{{{not json", encoding="utf-8")


# ---- C1 + C2 + C5, one real owner -------------------------------------------------------------

@requires_supported_owner
def test_c1_every_line_from_every_logger_carries_the_utc_prefix(home):
    _seed(home)
    lines, _ = _serve(home)
    assert lines, "the owner wrote nothing"
    bad = [ln for ln in lines if not STAMP_RE.match(ln)]
    assert not bad, bad[:3]
    bodies = [STAMP_RE.sub("", ln, count=1) for ln in lines]
    # the read registry's own module logger (the registry case):
    assert any(b.startswith("dropping template ") for b in bodies), bodies[:5]
    # the engramd_owner logger (the owner case):
    assert any(b.startswith("unblock runs: the state file is unusable") for b in bodies), bodies[:5]
    # C2: the direct stderr line carries it too
    assert any(re.fullmatch(r"\[engramd\] listening on \S+ \(pid \d+\)", b) for b in bodies), bodies[-3:]


@requires_supported_owner
def test_c1b_a_logged_error_is_written_once_not_twice(home):
    _seed(home)
    lines, _ = _serve(home)
    hits = [ln for ln in lines if "unblock runs: the state file is unusable" in ln]
    assert len(hits) == 1, hits  # the logger.error and the old print() both reached stderr


@requires_supported_owner
def test_c5_the_prefix_is_utc_whatever_the_host_zone(home):
    _seed(home)
    lines, t0 = _serve(home, TZ="Pacific/Kiritimati")  # UTC+14: a local-time prefix is far off
    first = lines[0]
    assert STAMP_RE.match(first), first
    import calendar
    got = calendar.timegm(time.strptime(first[1:21], "%Y-%m-%dT%H:%M:%SZ"))
    assert -2 <= got - t0 <= 60, (first[:22], got - t0)


# ---- C3 level threshold, through the real main() -----------------------------------------------

_C3_CODE = """
import logging, sys
sys.path.insert(0, %r)
import engramd_owner as eo
def fake_start(self, install_signal_handlers=False):
    lg = logging.getLogger("some.other.module")
    lg.info("info-record-not-written")
    lg.warning("warning-record-written")
    lg.error("error-record-written")
    raise eo.OwnerPidfileNotRegular("boom")
eo.EngramdOwner.start = fake_start
raise SystemExit(eo.main([]))
""" % str(SRC)


def test_c3_the_threshold_is_unchanged_info_is_not_written(home):
    r = subprocess.run([sys.executable, "-c", _C3_CODE], capture_output=True, text=True, env=_env(home),
                       timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    assert r.returncode == 4, r
    assert "info-record-not-written" not in r.stderr
    bodies = [STAMP_RE.sub("", ln, count=1) for ln in r.stderr.splitlines()]
    assert "warning-record-written" in bodies and "error-record-written" in bodies, r.stderr
    assert all(STAMP_RE.match(ln) for ln in r.stderr.splitlines()), r.stderr
    assert "[engramd] boom" in bodies, bodies


_C3B_CODE = """
import logging, sys
sys.path.insert(0, %r)
import engramd_owner as eo
def fake_start(self, install_signal_handlers=False):
    lg = logging.getLogger("some.chatty.module")
    lg.setLevel(logging.INFO)   # a logger that lowers its OWN level must still not reach the log
    lg.info("chatty-info-not-written")
    lg.warning("chatty-warning-written")
    raise eo.OwnerPidfileNotRegular("boom")
eo.EngramdOwner.start = fake_start
raise SystemExit(eo.main([]))
""" % str(SRC)


def test_c3b_a_logger_that_sets_its_own_level_to_info_stays_below_the_threshold(home):
    """Review round 1: the handler itself carries the WARNING floor, so the threshold does not depend on
    every module's logger staying at its default level."""
    r = subprocess.run([sys.executable, "-c", _C3B_CODE], capture_output=True, text=True, env=_env(home),
                       timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    assert r.returncode == 4, r
    assert "chatty-info-not-written" not in r.stderr, r.stderr
    assert "chatty-warning-written" in [STAMP_RE.sub("", ln, count=1) for ln in r.stderr.splitlines()], r.stderr


_C4B_CODE = """
import logging, sys
sys.path.insert(0, %r)
import engramd_owner as eo
def fake_start(self, install_signal_handlers=False):
    raise eo.OwnerPidfileNotRegular("boom")
eo.EngramdOwner.start = fake_start
before = list(logging.getLogger().handlers)
eo.main([]); eo.main([])      # twice: the handler never stacks and never outlives the call
print(before == list(logging.getLogger().handlers), len(logging.getLogger().handlers))
""" % str(SRC)


def test_c4b_main_leaves_the_root_logger_as_it_found_it(home):
    """Review round 1: an in-process caller of main() (the tests) gets its logging back when it returns."""
    r = subprocess.run([sys.executable, "-c", _C4B_CODE], capture_output=True, text=True, env=_env(home),
                       timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    assert r.stdout.strip().endswith("True 0"), (r.stdout, r.stderr)


# ---- C4 import configures nothing ---------------------------------------------------------------

def test_c4_importing_the_module_adds_no_root_handler():
    code = ("import logging, sys; sys.path.insert(0, %r); before = list(logging.getLogger().handlers); "
            "import engramd_owner; after = list(logging.getLogger().handlers); "
            "print(before == after, len(after))" % str(SRC))
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=TIMEOUT)
    assert r.stdout.strip() == "True 0", (r.stdout, r.stderr)


# ---- C2 static: no bare print(..., file=sys.stderr) in the owner module --------------------------

def test_c2_no_bare_print_to_stderr_in_the_owner_module():
    tree = ast.parse(OWNER_PY.read_text(encoding="utf-8"))
    bare = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
            for kw in node.keywords:
                if kw.arg == "file" and ast.unparse(kw.value) == "sys.stderr":
                    bare.append(node.lineno)
    assert not bare, f"bare print(..., file=sys.stderr) at lines {bare}: use _stderr_line() so it carries the UTC prefix"
