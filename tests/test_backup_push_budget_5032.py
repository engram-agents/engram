"""Contract tests for #5032: the off-disk backup push has its own time budget and a ``timeout`` result.

Written before the implementation. A program named ``git`` stands in front of the real one: it answers ``push``
as the cell says and hands everything else on. The budgets are patched to fractions of a second. Only tmp-dir
repos are touched.
"""

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import engram_core
import engram_snapshot_worker as worker

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK_PATH = REPO_ROOT / "src" / "engram" / "hooks" / "claude" / "engram-session-start-hook.py"
STATUS_NAME = "backup-push-status.json"
GH001 = "remote: error: GH001: Large files detected."
STEP = "git push -u origin HEAD"

pytestmark = [pytest.mark.usefixtures("isolate_hook_loads"),
              pytest.mark.skipif(os.name == "nt", reason="the stand-in git is a shell script")]


def sh(cwd, *args):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, f"git {args} failed: {r.stderr}"
    return r.stdout.strip()


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A tmp ENGRAM home with a bare remote; ``home.push(script)`` sets what ``git push`` does."""
    h, bare = tmp_path / "home", tmp_path / "remote.git"
    h.mkdir()
    sh(tmp_path, "init", "-q", "--bare", str(bare))
    sh(h, "init", "-q", "-b", "master")
    sh(h, "config", "user.email", "t@example.invalid")
    sh(h, "config", "user.name", "t")
    (h / ".gitignore").write_text("\n".join(engram_core.ENGRAM_GITIGNORE_PATTERNS) + "\n")
    (h / "graph_snapshot.md").write_text("0\n")
    sh(h, "add", "-A")
    sh(h, "commit", "-q", "-m", "first")
    sh(h, "remote", "add", "origin", str(bare))
    monkeypatch.setattr(engram_core, "DATA_DIR", h)
    fake = tmp_path / "bin" / "git"
    fake.parent.mkdir()

    class Home:
        path = h

        @staticmethod
        def push(script):
            fake.write_text(f'#!/bin/sh\nif [ "$1" = push ]; then\n{script}\nfi\nexec {shutil.which("git")} "$@"\n')
            fake.chmod(0o755)
            monkeypatch.setattr(engram_core, "GIT_EXE", str(fake))

        @staticmethod
        def status():
            return json.loads((h / STATUS_NAME).read_text())

    return Home


def budgets(monkeypatch, short, long):
    monkeypatch.setattr(engram_core, "GIT_TIMEOUT", short)
    monkeypatch.setattr(engram_core, "GIT_PUSH_TIMEOUT", long)


def via_worker(home, n="1"):
    (home.path / "graph_snapshot.md").write_text(n + "\n")
    return worker._commit_snapshot_files("nap", n)


def via_sync(home):
    (home.path / "graph_snapshot.md").write_text("sync\n")
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    with patch.object(engram_core, "_generate_snapshot", lambda c: "# snapshot\n"), \
         patch("engram_backup.dump_stripped", return_value={}), \
         patch.object(engram_core, "_maybe_run_daily_git_gc", return_value={"skipped": True}), \
         patch.object(engram_core, "_git_available", True):
        return engram_core._commit_snapshot_sync(conn, "t", "nap", skip_checkpoint=True)


# -- the worker's push has its own budget ---------------------------------------
def test_the_push_budget_is_its_own_and_longer():
    assert engram_core.GIT_PUSH_TIMEOUT == 300
    assert engram_core.GIT_TIMEOUT == 15


def test_a_size_refusal_that_comes_after_the_old_limit_is_rejected_size(home, monkeypatch):
    budgets(monkeypatch, short=1, long=20)
    home.push(f'sleep 1.6; echo "{GH001}" >&2; exit 1')
    assert via_worker(home)["git_committed"] is True
    assert home.status()["result"] == "rejected-size"


def test_a_push_that_succeeds_after_the_old_limit_is_ok(home, monkeypatch):
    budgets(monkeypatch, short=1, long=20)
    home.push("sleep 1.6")
    assert via_worker(home)["remote_push"] == "success"
    assert home.status()["result"] == "ok"


def test_out_of_time_is_timeout_and_the_commit_stays(home, monkeypatch):
    budgets(monkeypatch, short=15, long=0.5)
    home.push("sleep 30")
    t0 = time.monotonic()
    r = via_worker(home)
    assert time.monotonic() - t0 < 10
    assert r["git_committed"] is True and r["commit_sha"] == sh(home.path, "rev-parse", "HEAD")
    assert r["remote_push"].startswith("timeout: ")
    st = home.status()
    assert st["result"] == "timeout"
    assert "did not finish within 0.5 s" in st["stderr_tail"] and STEP in st["stderr_tail"]


def test_out_of_time_leaves_no_child_and_does_not_wait_for_one(home, monkeypatch, tmp_path):
    """git's transport helper is a child that holds the output open and can go on sending."""
    budgets(monkeypatch, short=15, long=0.7)
    pidfile, late = tmp_path / "pid", tmp_path / "late"
    home.push(f'(sleep 3; touch {late}) & echo $! > {pidfile}; wait')
    t0 = time.monotonic()
    via_worker(home)
    assert time.monotonic() - t0 < 2.9
    assert home.status()["result"] == "timeout"
    assert pidfile.read_text().strip()
    time.sleep(3.2)
    assert not late.exists(), "a child of the stopped push was still running"


def test_the_last_success_survives_a_timeout(home, monkeypatch):
    budgets(monkeypatch, short=15, long=20)
    via_worker(home, "1")
    first = home.status()["last_success_utc"]
    assert first
    budgets(monkeypatch, short=15, long=0.5)
    home.push("sleep 30")
    via_worker(home, "2")
    st = home.status()
    assert (st["result"], st["last_success_utc"], st["ahead"]) == ("timeout", first, 1)


# -- what is NOT a timeout -------------------------------------------------------
@pytest.mark.parametrize("words", ["fatal: unable to access: Connection timed out", "nope",
                                   "Command timed out after 15 seconds"])
def test_a_failure_the_push_itself_reports_is_error(home, monkeypatch, words):
    budgets(monkeypatch, short=15, long=20)
    home.push(f'echo "{words}" >&2; exit 1')
    r = via_worker(home)
    assert home.status()["result"] == "error"
    assert r["remote_push"].startswith("failed: ") and words in r["remote_push"]


def test_a_git_that_cannot_start_is_error(home, monkeypatch, tmp_path):
    monkeypatch.setattr(engram_core, "GIT_EXE", str(tmp_path / "no-such-git"))
    push = engram_core._push_head_ensuring_upstream(timeout=5)
    assert push.returncode != 0
    assert engram_core._push_result(push, True) == "error"


# -- which call uses which budget ------------------------------------------------
def recorded(result_value=0):
    seen = []

    def fake(timeout=None):
        seen.append(timeout)
        return subprocess.CompletedProcess([], result_value, "", "")
    return seen, fake


def layout_only(monkeypatch):
    """The other push of each path: the layout commit is this run's whole commit."""
    monkeypatch.setattr(worker, "make_layout_commit",
                        lambda git, d: {"ok": True, "made": True, "sha": git("rev-parse", "HEAD").stdout.strip()})
    monkeypatch.setattr(worker, "stage_split_dump", lambda *a, **k: {"ok": True})


@pytest.mark.parametrize("layout", [False, True])
def test_the_worker_uses_the_long_budget(home, monkeypatch, layout):
    seen, fake = recorded()
    monkeypatch.setattr(engram_core, "_push_head_ensuring_upstream", fake)
    if layout:
        (home.path / "knowledge.sql.d").mkdir()
        (home.path / "knowledge.sql.d" / "MANIFEST.json").write_text("{}")
        sh(home.path, "add", "-A", "-f")
        sh(home.path, "commit", "-q", "-m", "parts")
        layout_only(monkeypatch)
        r = worker._commit_snapshot_files("nap", "x")
        assert r["layout_commit_sha"] == r["commit_sha"]
    else:
        r = via_worker(home)
    assert r["git_committed"] is True, r
    assert seen == [engram_core.GIT_PUSH_TIMEOUT]


def test_the_direct_path_keeps_the_short_limit_and_says_timeout(home, monkeypatch):
    budgets(monkeypatch, short=1, long=60)
    home.push("exec sleep 30")
    t0 = time.monotonic()
    r = via_sync(home)
    assert time.monotonic() - t0 < 10
    assert r["git_committed"] is True, r
    assert r["remote_push"].startswith("timeout: ") and "within 1 s" in r["remote_push"]
    assert STEP in r["remote_push"]


def test_every_push_call_site_is_listed_here():
    """A new caller must choose a budget on purpose: two in the direct path, two in the worker."""
    core = (REPO_ROOT / "src/engram/engram_core.py").read_text()
    wk = (REPO_ROOT / "src/engram/engram_snapshot_worker.py").read_text()
    assert core.count("= _push_head_ensuring_upstream()") == 2
    assert core.count("_push_head_ensuring_upstream(") == 3
    assert wk.count("_push_head_ensuring_upstream(timeout=engram_core.GIT_PUSH_TIMEOUT)") == 2
    assert wk.count("_push_head_ensuring_upstream(") == 2


# -- readers ---------------------------------------------------------------------
def test_the_view_names_the_next_step_for_a_timeout_only(home):
    for result in ("timeout", "error", "refused", "ok"):
        engram_core._write_backup_push_status(result=result, stderr="x", commit_sha="a", ahead=1, behind=0)
        view = engram_core._backup_push_view()
        assert view["result"] == result
        assert (STEP in view.get("next_step", "")) is (result == "timeout")
        assert ("next_step" in view) is (result == "timeout")


def test_a_timeout_flares_like_any_failure(home):
    view = {"result": "timeout", "last_success_utc": None, "behind": 0}
    assert engram_core._backup_push_flare(view) is True
    assert engram_core._backup_push_flare({**view, "last_success_utc": engram_core._utc_stamp()}) is False


def test_the_session_start_line_names_the_next_step(home, monkeypatch):
    budgets(monkeypatch, short=15, long=0.5)
    home.push("sleep 30")
    via_worker(home)
    monkeypatch.setenv("ENGRAM_HOME", str(home.path))
    monkeypatch.setitem(sys.modules, "context_tracker", MagicMock())
    spec = importlib.util.spec_from_file_location("engram_session_start_hook", HOOK_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    line = mod._backup_push_health_line(str(home.path))
    assert "timeout since never" in line and "\n" not in line
    assert STEP in line and "ENGRAM home" in line and "answer" in line


def test_the_step_fits_the_120_characters_the_session_start_line_keeps():
    assert len(engram_core.BACKUP_PUSH_TIMEOUT_STEP) <= 120
