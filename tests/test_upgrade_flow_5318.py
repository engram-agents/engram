"""Tests for tools/upgrade_flow.py: the upgrade log and the fixed checks of an upgrade (#5318).

Contract-first: these cells were written before the tool existed.

Every cell runs the tool as a subprocess out of a scratch tree in the INSTALLED (flattened) layout,
against a scratch ENGRAM home, with a fake `systemctl` first on PATH, so no cell reads this seat's
units, store or plugin.
"""

import ast
import datetime
import grp
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC = REPO_ROOT / "src" / "engram"
SKILL = SRC / "skills" / "claude" / "engram-upgrade" / "SKILL.md"

STEPS = ("before-rebuild", "after-rebuild", "before-reconnect", "before-owner-restart", "after-verify")
OLD = {"build_stamp": "20260101000000", "build_commit": "aaaaaaa1"}
NEW = {"build_stamp": "20260202000000", "build_commit": "bbbbbbb2"}

_COPIES = {
    "tools/upgrade_flow.py": "tools/upgrade_flow.py",
    "tools/__init__.py": "tools/__init__.py",
    "tools/_owner_read.py": "tools/_owner_read.py",
    "tools/engramd-owner-home-key.sh": "tools/engramd-owner-home-key.sh",
    "hooks/claude/_session_probe.py": "hooks/_session_probe.py",
    "hooks/claude/_hooklib.py": "hooks/_hooklib.py",
    "engram_build_identity.py": "engram_build_identity.py",
    "engram_regular_io.py": "engram_regular_io.py",
    "engram_snapshot_publish.py": "engram_snapshot_publish.py",
    "engramd_remedy.py": "engramd_remedy.py",
    "engram_snapshot_views.py": "engram_snapshot_views.py",
    "engram_snapshot_narrow.py": "engram_snapshot_narrow.py",
    "engram_snapshot_stats.py": "engram_snapshot_stats.py",
    "engram_confidence.py": "engram_confidence.py",
}

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="systemd unit counts are Linux-only")
not_root = pytest.mark.skipif(os.geteuid() == 0, reason="root searches any directory")

_FAKE_SYSTEMCTL = """#!/bin/sh
cat "$FAKE_UNIT_FILE"
"""


class Seat:
    def __init__(self, tmp: Path):
        self.root = tmp / "plugin"
        self.home = tmp / "home"
        self.user_home = tmp / "user"
        self.bin = tmp / "bin"
        self.unit_file = tmp / "unit.props"
        for d in (self.root, self.home, self.user_home, self.bin):
            d.mkdir()
        for src, dst in _COPIES.items():
            target = self.root / dst
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(SRC / src, target)
        fake = self.bin / "systemctl"
        fake.write_text(_FAKE_SYSTEMCTL)
        fake.chmod(0o755)
        self.build(OLD)
        self.unit(0)

    def build(self, identity):
        manifest = self.root / ".engram-build-manifest.json"
        if identity is None:
            manifest.unlink(missing_ok=True)
        elif isinstance(identity, str):
            manifest.write_text(identity)
        else:
            manifest.write_text(json.dumps(identity))

    def unit(self, nrestarts, load="loaded"):
        self.unit_file.write_text(f"NRestarts={nrestarts}\nActiveState=active\nLoadState={load}\n")

    def snapshots(self, mode):
        d = self.home / "snapshots"
        d.mkdir(exist_ok=True)
        d.chmod(mode)
        return d

    def run(self, *args, platform=None, env_extra=None):
        env = {k: v for k, v in os.environ.items() if k not in ("ENGRAM_HOME", "CLAUDE_PLUGIN_ROOT", "PYTHONPATH")}
        env.update(HOME=str(self.user_home), ENGRAM_HOME=str(self.home), FAKE_UNIT_FILE=str(self.unit_file),
                   PATH=str(self.bin) + os.pathsep + env.get("PATH", ""), PYTHONDONTWRITEBYTECODE="1")
        env.update(env_extra or {})
        tool = str(self.root / "tools" / "upgrade_flow.py")
        argv = [sys.executable, tool, *args]
        if platform:
            # ctypes.util first: under a faked platform it would load another OS's modules
            code = ("import ctypes.util, runpy, sys; sys.platform = %r; sys.argv = sys.argv[1:]; "
                    "runpy.run_path(sys.argv[0], run_name='__main__')" % platform)
            argv = [sys.executable, "-c", code, tool, *args]
        return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)

    def open_log(self, **kw):
        return self.run("open-log", **kw)

    def checks(self, step="after-verify", **kw):
        return self.run("checks", "--step", step, **kw)

    def logs(self):
        d = self.home / "upgrade-logs"
        return sorted(d.iterdir()) if d.is_dir() else []

    def records(self, index=-1):
        return [json.loads(line) for line in self.logs()[index].read_text().splitlines()]

    def transitions(self):
        return [r for i in range(len(self.logs())) for r in self.records(i) if "to_build" in r]


@pytest.fixture
def seat(tmp_path):
    s = Seat(tmp_path)
    yield s
    s.home.chmod(0o700)


def _ok(done):
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def _lines(done):
    return done.stdout.splitlines()


def _kept(done):
    """open-log that records nothing because a window is already open: its own exit code, 4."""
    assert done.returncode == 4, done.stdout + done.stderr
    assert "already open" in done.stdout
    return done.stdout


# -- the closed set of steps --------------------------------------------------------------------


def test_unknown_step_is_a_named_error_and_writes_nothing(seat):
    done = seat.checks("after-lunch")
    assert done.returncode != 0
    assert "unknown-step" in done.stderr and "after-lunch" in done.stderr
    assert not (seat.home / "upgrade-logs").exists()


@pytest.mark.parametrize("step", STEPS)
def test_every_named_step_is_accepted_and_labels_its_lines(seat, step):
    _ok(seat.open_log())
    _ok(seat.checks(step))
    assert step in [r["step"] for r in seat.records()]
    assert all(r["step"] in STEPS for r in seat.records())


def test_one_log_for_the_window(seat):
    _ok(seat.open_log())
    for step in STEPS[1:]:
        _ok(seat.checks(step))
    assert len(seat.logs()) == 1
    assert [r["step"] for r in seat.records()][0] == "before-rebuild"
    assert set(r["step"] for r in seat.records()) == set(STEPS)


# -- open-log -----------------------------------------------------------------------------------


@linux_only
def test_open_log_records_from_build_and_restarts_before(seat):
    seat.unit(3)
    _ok(seat.open_log())
    (record,) = seat.records()
    assert record["step"] == "before-rebuild"
    assert record["from_build"] == OLD
    assert record["nrestarts"] == 3


@linux_only
def test_second_open_log_never_overwrites(seat):
    seat.unit(3)
    _ok(seat.open_log())
    before = seat.logs()[0].read_text()
    seat.build(NEW)
    seat.unit(9)
    _kept(seat.open_log())
    assert len(seat.logs()) == 1
    assert seat.logs()[0].read_text() == before
    _ok(seat.checks())
    (line,) = seat.transitions()
    assert line["from_build"] == OLD and line["to_build"] == NEW


def test_a_passing_after_verify_ends_the_window(seat):
    _ok(seat.open_log())
    seat.build(NEW)
    _ok(seat.checks())
    first = seat.logs()[0].read_text()
    assert "already open" not in _ok(seat.open_log())
    assert len(seat.logs()) == 2
    assert seat.logs()[0].read_text() == first
    assert seat.records()[0]["from_build"] == NEW


def test_a_passing_intermediate_step_does_not_end_the_window(seat):
    _ok(seat.open_log())
    _ok(seat.checks("after-rebuild"))
    _kept(seat.open_log())


def test_a_blocked_after_verify_does_not_end_the_window(seat):
    _ok(seat.open_log())
    seat.snapshots(0o755)
    assert seat.checks().returncode == 1
    _kept(seat.open_log())


# -- a window with no open record is not an open window -------------------------------------------


@linux_only
@pytest.mark.parametrize("step", STEPS[1:-1])
def test_open_log_starts_a_new_window_after_a_middle_step_made_one(seat, step):
    seat.unit(3)
    _ok(seat.checks(step))
    old = seat.logs()[0].read_bytes()
    seat.build(NEW)
    seat.unit(6)
    out = _ok(seat.open_log())
    assert "already open" not in out
    assert [p.name for p in seat.logs()] == ["window-000001.jsonl", "window-000002.jsonl"]
    assert seat.logs()[0].read_bytes() == old
    (record,) = seat.records()
    assert record["event"] == "open" and record["step"] == "before-rebuild"
    assert record["from_build"] == NEW and record["nrestarts"] == 6


@pytest.mark.parametrize("content", [b"", b"not json\n", b'{"step": "before-rebuild", "event": "op'])
def test_open_log_leaves_a_window_it_cannot_find_an_open_record_in_and_starts_the_next(seat, content):
    (seat.home / "upgrade-logs").mkdir()
    old = seat.home / "upgrade-logs" / "window-000007.jsonl"
    old.write_bytes(content)
    _ok(seat.open_log())
    assert [p.name for p in seat.logs()] == ["window-000007.jsonl", "window-000008.jsonl"]
    assert old.read_bytes() == content
    assert seat.records()[0]["event"] == "open"
    assert seat.records()[0]["from_build"] == OLD


@linux_only
@pytest.mark.parametrize("content", [b"", b"not json\n"])
def test_a_window_with_no_records_keeps_the_restart_count_even_with_an_unknown_build(seat, content):
    (seat.home / "upgrade-logs").mkdir()
    (seat.home / "upgrade-logs" / "window-000001.jsonl").write_bytes(content)
    seat.build(None)
    seat.unit(4)
    _ok(seat.open_log())
    assert seat.records()[0]["nrestarts"] == 4


def test_after_that_open_log_later_steps_append_to_the_new_window(seat):
    _ok(seat.checks("after-rebuild"))
    old = seat.logs()[0].read_bytes()
    _ok(seat.open_log())
    for step in STEPS[1:]:
        _ok(seat.checks(step))
    assert len(seat.logs()) == 2
    assert seat.logs()[0].read_bytes() == old
    assert [r["step"] for r in seat.records()] == [*STEPS, "after-verify"]
    (line,) = seat.transitions()
    assert line["from_build"] == "unknown"
    assert "already open" not in _ok(seat.open_log())


def test_middle_steps_with_no_open_log_still_share_one_window(seat):
    for step in STEPS[1:-1]:
        _ok(seat.checks(step))
    assert len(seat.logs()) == 1
    assert [r["step"] for r in seat.records()] == list(STEPS[1:-1])


def test_a_window_with_an_open_record_is_kept_byte_identical_after_a_middle_step(seat):
    _ok(seat.open_log())
    _ok(seat.checks("before-reconnect"))
    old = seat.logs()[0].read_bytes()
    _kept(seat.open_log())
    assert len(seat.logs()) == 1
    assert seat.logs()[0].read_bytes() == old


def test_the_module_docstring_lists_exit_code_4():
    doc = ast.get_docstring(ast.parse((SRC / "tools" / "upgrade_flow.py").read_text(encoding="utf-8")))
    codes = " ".join(doc[doc.index("Exit codes:"):].split())
    assert "4 open-log recorded nothing" in codes


# -- no false baseline after a window that was never opened ----------------------------------------


def _baseline(seat):
    record = seat.records()[0]
    assert record["event"] == "open"
    return record["from_build"], record["nrestarts"]


@linux_only
def test_a_rerun_after_the_rebuild_records_no_false_baseline(seat):
    seat.build(NEW)  # the first upgrade onto the tool: rebuilt, open-log was skipped
    seat.unit(4)
    _ok(seat.checks("after-rebuild"))
    seat.unit(6)
    out = _ok(seat.open_log())  # Step 3 run again
    assert "build unknown, owner unit restarts unknown" in out
    assert _baseline(seat) == ("unknown", "unknown")
    out = _ok(seat.checks())
    assert "owner unit restarts: before unknown, after 6" in out
    (line,) = seat.transitions()
    assert line["from_build"] == "unknown" and line["to_build"] == NEW


@linux_only
def test_any_record_of_the_installed_build_is_enough(seat):
    seat.unit(4)
    _ok(seat.checks("after-rebuild"))
    seat.build(NEW)
    _ok(seat.checks("before-reconnect"))
    seat.build(OLD)  # matches the first record only
    _ok(seat.open_log())
    assert _baseline(seat) == ("unknown", "unknown")


@linux_only
def test_a_later_record_of_the_installed_build_is_enough(seat):
    seat.unit(4)
    _ok(seat.checks("after-rebuild"))
    seat.build(NEW)
    _ok(seat.checks("before-reconnect"))
    _ok(seat.open_log())
    assert _baseline(seat) == ("unknown", "unknown")


@linux_only
def test_an_orphan_of_another_build_keeps_the_real_values(seat):
    seat.unit(4)
    _ok(seat.checks("after-rebuild"))
    _ok(seat.checks("before-reconnect"))
    seat.build(NEW)
    seat.unit(6)
    _ok(seat.open_log())
    assert _baseline(seat) == (NEW, 6)


@linux_only
def test_the_logged_build_is_shaped_before_it_is_compared(seat):
    _ok(seat.checks("after-rebuild"))
    log = seat.logs()[0]
    (record,) = seat.records()
    record["build"] = {**OLD, "extra": "x"}
    log.write_text(json.dumps(record) + "\n")
    _ok(seat.open_log())
    assert _baseline(seat) == ("unknown", "unknown")


@linux_only
def test_an_unknown_installed_build_with_an_orphan_gives_unknown_restarts(seat):
    seat.unit(4)
    _ok(seat.checks("after-rebuild"))
    seat.build(None)
    _ok(seat.open_log())
    assert _baseline(seat) == ("unknown", "unknown")


@linux_only
def test_a_closed_window_with_no_open_record_keeps_the_real_values(seat):
    seat.unit(4)
    _ok(seat.checks())  # the first upgrade, verified
    _ok(seat.open_log())  # the next one, same build installed
    assert _baseline(seat) == (OLD, 4)


# -- the transition line ------------------------------------------------------------------------


def test_transition_line_once_per_window_across_a_block(seat):
    _ok(seat.open_log())
    seat.build(NEW)
    snapshots = seat.snapshots(0o755)
    assert seat.checks().returncode == 1
    assert seat.checks().returncode == 1
    snapshots.chmod(0o700)
    _ok(seat.checks())
    (line,) = seat.transitions()
    assert set(line) == {"step", "event", "from_build", "to_build", "at"}
    assert line["from_build"] == OLD and line["to_build"] == NEW and line["at"]


def test_a_rerun_after_a_pass_adds_no_second_transition(seat):
    _ok(seat.open_log())
    seat.build(NEW)
    _ok(seat.checks())
    _ok(seat.checks())
    assert len(seat.transitions()) == 1
    assert len(seat.logs()) == 1


def test_only_after_verify_writes_the_transition(seat):
    _ok(seat.open_log())
    for step in STEPS[:-1]:
        _ok(seat.checks(step))
    assert seat.transitions() == []


# -- the snapshot directory ---------------------------------------------------------------------


@pytest.mark.parametrize("mode", [0o750, 0o755, 0o770, 0o600])
def test_a_snapshot_directory_that_is_not_0700_blocks_and_leads_with_the_action(seat, mode):
    d = seat.snapshots(mode)
    done = seat.checks()
    assert done.returncode == 1
    first = _lines(done)[0]
    assert first.startswith("BLOCK: ") and "chmod u=rwx,go=,ug-s,-t " in first and str(d) in first
    assert "dir_wrong_mode" in done.stdout
    assert (d.stat().st_mode & 0o7777) == mode  # the tool changes nothing
    d.chmod(0o700)


def test_a_0700_snapshot_directory_passes(seat):
    seat.snapshots(0o700)
    out = _ok(seat.checks())
    assert "BLOCK" not in out


def test_an_absent_snapshot_directory_passes_and_is_not_created(seat):
    """The publisher creates it at 0700 when it is absent (engram_snapshot_views._ensure_own_dir)."""
    out = _ok(seat.checks())
    assert "BLOCK" not in out
    assert not (seat.home / "snapshots").exists()


@pytest.mark.parametrize("shape,reason", [("symlink", "dir_symlink"), ("file", "dir_not_directory")])
def test_what_else_the_publisher_refuses_blocks_too(seat, shape, reason):
    path = seat.home / "snapshots"
    if shape == "symlink":
        (seat.home / "elsewhere").mkdir(mode=0o700)
        path.symlink_to(seat.home / "elsewhere")
    else:
        path.write_text("x")
    done = seat.checks()
    assert done.returncode == 1
    assert _lines(done)[0].startswith("BLOCK: ") and reason in done.stdout


def test_a_bad_own_db_blocks(seat):
    d = seat.snapshots(0o700)
    (d / "own.db").mkdir()
    done = seat.checks()
    assert done.returncode == 1 and "dest_not_regular" in done.stdout


@not_root
def test_a_directory_that_cannot_be_stat_ed_is_a_stop_not_a_pass(seat):
    seat.snapshots(0o700)
    seat.home.chmod(0o600)  # listable, not searchable
    done = seat.checks()
    assert done.returncode != 0
    assert _lines(done)[0].startswith("BLOCK: ")


def test_a_check_that_cannot_run_is_a_stop_not_a_pass(seat):
    seat.snapshots(0o700)  # an absent directory never needs the publisher's module
    (seat.root / "engram_snapshot_publish.py").unlink()
    done = seat.checks()
    assert done.returncode == 1
    assert _lines(done)[0].startswith("BLOCK: ")


def test_an_absent_home_is_a_stop(seat):
    done = seat.checks(env_extra={"ENGRAM_HOME": str(seat.home / "nope")})
    assert done.returncode != 0
    assert _lines(done)[0].startswith("BLOCK: ")


def test_the_block_applies_at_after_verify_only(seat):
    seat.snapshots(0o755)
    for step in STEPS[:-1]:
        assert "BLOCK" not in _ok(seat.checks(step))


# -- the printed remedy works --------------------------------------------------------------------


def _printed_command(done):
    first = _lines(done)[0]
    assert first.startswith("BLOCK: run: "), done.stdout
    return first[len("BLOCK: run: "):first.index("; then ")]


@pytest.mark.parametrize("mode", [0o2750, 0o1777, 0o4755, 0o2700])
def test_running_the_printed_command_clears_the_block(seat, mode):
    """GNU chmod keeps a directory's setgid bit under a numeric mode, so `chmod 700` would loop."""
    d = seat.snapshots(mode)
    done = seat.checks()
    assert done.returncode == 1
    subprocess.run(["sh", "-c", _printed_command(done)], check=True)
    _ok(seat.checks())
    assert (d.stat().st_mode & 0o7777) == 0o700


# -- the shared publish directory is <home>/snapshots --------------------------------------------


def _shared_config(seat, **extra):
    block = {"enabled": True, "dir": str(seat.home / "snapshots"),
             "reader_group": grp.getgrgid(os.getegid()).gr_name, **extra}
    (seat.home / "config.json").write_text(json.dumps({"snapshot_publish": block}))


def _shared_dir(seat, mode):
    d = seat.snapshots(0o700)
    os.chown(d, -1, os.getegid())
    d.chmod(mode)
    return d


@pytest.mark.parametrize("mode", [0o750, 0o2750])
@pytest.mark.parametrize("extra", [{}, {"own_view": False}])
def test_a_shared_publish_directory_is_judged_as_the_shared_one(seat, mode, extra):
    _shared_config(seat, **extra)
    d = _shared_dir(seat, mode)
    out = _ok(seat.checks())
    assert "BLOCK" not in out
    assert (d.stat().st_mode & 0o7777) == mode


@pytest.mark.parametrize("mode", [0o700, 0o2770, 0o1750, 0o4750])
def test_the_printed_command_for_a_shared_directory_keeps_it_shared(seat, mode):
    _shared_config(seat)
    d = _shared_dir(seat, mode)
    done = seat.checks()
    assert done.returncode == 1
    subprocess.run(["sh", "-c", _printed_command(done)], check=True)
    _ok(seat.checks())
    assert (d.stat().st_mode & 0o777) == 0o750


def test_an_absent_shared_directory_blocks_because_the_publisher_does_not_create_it(seat):
    _shared_config(seat)
    done = seat.checks()
    assert done.returncode == 1
    assert "dir_missing" in done.stdout and "mode 700" not in done.stdout


def test_a_symlink_to_the_configured_shared_directory_is_the_shared_one(seat):
    real = seat.home / "published"
    real.mkdir()
    os.chown(real, -1, os.getegid())
    real.chmod(0o750)
    (seat.home / "snapshots").symlink_to(real)
    _shared_config(seat, dir=str(real))
    assert "BLOCK" not in _ok(seat.checks())


def test_an_unknown_reader_group_points_at_the_config_not_the_directory(seat):
    _shared_config(seat, reader_group="no-such-group-5318")
    _shared_dir(seat, 0o750)
    done = seat.checks()
    assert done.returncode == 1 and "group_unknown" in done.stdout
    first = _lines(done)[0]
    assert "no-such-group-5318" in first and "reader_group" in first and "config.json" in first
    assert "real directory" not in first


def test_a_shared_directory_elsewhere_leaves_the_own_view_rule(seat):
    _shared_config(seat, dir=str(seat.home / "elsewhere"))
    seat.snapshots(0o750)
    assert seat.checks().returncode == 1


def test_a_plan_that_cannot_be_asked_is_a_stop(seat):
    seat.snapshots(0o700)
    (seat.root / "engram_snapshot_views.py").unlink()
    done = seat.checks()
    assert done.returncode == 1
    assert "check_unavailable" in done.stdout and "chmod" not in done.stdout


@pytest.mark.parametrize("config", ["not json", '{"snapshot_publish": {"enabled": "yes"}}'])
def test_an_unusable_publish_config_blocks_without_a_chmod(seat, config):
    """The publisher then publishes nothing and which kind the directory is cannot be told."""
    (seat.home / "config.json").write_text(config)
    seat.snapshots(0o750)
    done = seat.checks()
    assert done.returncode == 1
    assert "config.json" in _lines(done)[0] and "chmod" not in done.stdout


def test_the_own_db_remedy_promises_nothing(seat):
    d = seat.snapshots(0o700)
    (d / "own.db").mkdir()
    first = _lines(seat.checks())[0]
    assert str(d / "own.db") in first and "rebuild" not in first


def _wait_for_a_later_stamp(previous, timeout=30.0):
    """Return once the UTC stamp sorts strictly after `previous`; the wall clock can step back."""
    deadline = time.monotonic() + timeout
    while datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ") <= previous:
        assert time.monotonic() < deadline, f"the clock did not pass {previous} in {timeout} s"
        time.sleep(0.05)


def test_the_already_open_message_says_how_to_set_the_window_aside(seat):
    """A rename, so the record is kept; a second one must not overwrite the first."""
    kept, previous = [], ""
    for _ in range(2):
        _ok(seat.open_log())
        _wait_for_a_later_stamp(previous)  # the kept name carries the second
        out = _kept(seat.open_log())
        (log,) = [p for p in seat.logs() if p.name.endswith(".jsonl")]
        content = log.read_text()
        assert "delete" not in out
        command = next(line for line in out.splitlines() if "run: " in line).split("run: ", 1)[1]
        subprocess.run(["sh", "-c", command.split("; then ")[0]], check=True)
        assert not log.exists()
        kept.append(content)
        previous = command.split("; then ")[0].rsplit(".abandoned-", 1)[1].strip("'")
    assert sorted(p.read_text() for p in seat.logs()) == sorted(kept)
    assert "already open" not in _ok(seat.open_log())


# -- restart counts -----------------------------------------------------------------------------


@linux_only
def test_equal_counts_are_reported(seat):
    seat.unit(2)
    _ok(seat.open_log())
    out = _ok(seat.checks())
    assert "owner unit restarts: before 2, after 2" in out
    assert "INCREASED" not in out


@linux_only
def test_an_increase_is_named_and_does_not_block(seat):
    seat.unit(2)
    _ok(seat.open_log())
    seat.unit(5)
    out = _ok(seat.checks())
    assert "before 2, after 5" in out and "INCREASED by 3" in out


@linux_only
def test_a_unit_that_is_not_loaded_is_unknown_never_zero(seat):
    """A missing unit answers NRestarts=0 with LoadState=not-found (the hook-launched shape)."""
    seat.unit(0, load="not-found")
    _ok(seat.open_log())
    assert seat.records()[0]["nrestarts"] == "unknown"
    out = _ok(seat.checks())
    assert "before unknown, after unknown" in out


@linux_only
def test_an_unreadable_after_count_is_unknown(seat):
    seat.unit(2)
    _ok(seat.open_log())
    seat.unit("garbage")
    out = _ok(seat.checks())
    assert "before 2, after unknown" in out and "INCREASED" not in out


@linux_only
def test_a_count_that_went_down_is_not_reported_as_healthy(seat):
    seat.unit(5)
    _ok(seat.open_log())
    seat.unit(1)
    out = _ok(seat.checks())
    assert "before 5, after 1" in out and "counter was reset" in out


def test_not_linux_is_unknown(seat):
    _ok(seat.open_log(platform="darwin"))
    assert seat.records()[0]["nrestarts"] == "unknown"
    out = _ok(seat.checks(platform="darwin"))
    assert "before unknown, after unknown" in out


# -- the first upgrade onto this tool -----------------------------------------------------------


@linux_only
def test_checks_without_a_window_still_checks_and_records_unknowns(seat):
    seat.unit(4)
    seat.build(NEW)
    out = _ok(seat.checks())
    assert "before unknown, after 4" in out
    (line,) = seat.transitions()
    assert line["from_build"] == "unknown" and line["to_build"] == NEW
    assert [r["step"] for r in seat.records()] == ["after-verify", "after-verify"]


def test_checks_without_a_window_still_blocks(seat):
    seat.snapshots(0o755)
    done = seat.checks()
    assert done.returncode == 1 and _lines(done)[0].startswith("BLOCK: ")
    assert seat.checks().returncode == 1
    assert len(seat.transitions()) == 1 and len(seat.logs()) == 1


def test_a_later_upgrade_without_open_log_gets_its_own_window(seat):
    _ok(seat.open_log())
    _ok(seat.checks())
    seat.build(NEW)
    _ok(seat.checks())
    assert len(seat.logs()) == 2
    assert seat.transitions()[-1]["from_build"] == "unknown"
    assert seat.transitions()[-1]["to_build"] == NEW


# -- identity -----------------------------------------------------------------------------------


@pytest.mark.parametrize("manifest", [None, "not json", "[]", {"build_stamp": "soon", "build_commit": "x y"}])
def test_an_unreadable_or_malformed_identity_is_recorded_as_unknown(seat, manifest):
    seat.build(manifest)
    _ok(seat.open_log())
    assert seat.records()[0]["from_build"] == "unknown"
    out = _ok(seat.checks())
    assert seat.transitions()[0]["to_build"] == "unknown"
    assert "build: unknown -> unknown" in out


def test_a_tampered_log_value_is_never_echoed(seat):
    _ok(seat.open_log())
    record = seat.records()[0]
    record["from_build"] = {"build_stamp": "\x1b[31mEVIL"}
    record["nrestarts"] = "EVIL"
    seat.logs()[0].write_text(json.dumps(record) + "\n")
    out = _ok(seat.checks())
    assert "EVIL" not in out
    assert seat.transitions()[0]["from_build"] == "unknown"


def test_a_torn_last_line_does_not_swallow_the_next_record(seat):
    _ok(seat.open_log())
    log = seat.logs()[0]
    log.write_text(log.read_text() + '{"step": "after-reb')
    _ok(seat.checks())
    last = json.loads(log.read_text().splitlines()[-1])
    assert last["step"] == "after-verify"
    assert "already open" not in _ok(seat.open_log())


def test_the_one_record_appended_after_a_torn_line_is_still_readable(seat):
    """One intermediate step appends exactly one record, so a missing newline cannot hide behind a
    second record that lands on its own line."""
    _ok(seat.open_log())
    log = seat.logs()[0]
    log.write_text(log.read_text() + '{"step": "after-reb')
    _ok(seat.checks("before-reconnect"))
    readable = []
    for line in log.read_text().splitlines():
        try:
            readable.append(json.loads(line)["step"])
        except ValueError:
            pass
    assert readable == ["before-rebuild", "before-reconnect"]


_UNTELLING_CHECK = """

def check_destination(cfg, spec=SHARED_DEST):
    return PublishResult(%s, %s, "stub", None)
"""


@pytest.mark.parametrize("ok", ["None", "1", "'yes'"])
@pytest.mark.parametrize("reason", ["'checked'", "None"])
def test_a_verdict_that_is_neither_true_nor_false_blocks(seat, ok, reason):
    seat.snapshots(0o700)
    module = seat.root / "engram_snapshot_publish.py"
    module.write_text(module.read_text() + _UNTELLING_CHECK % (ok, reason))
    done = seat.checks()
    assert done.returncode == 1, done.stdout + done.stderr
    assert _lines(done)[0].startswith("BLOCK: ")
    assert "check_unavailable" not in done.stdout  # the stub was really asked


def test_the_log_directory_is_created_private(seat):
    old = os.umask(0o022)  # inherited by the tool; a tighter umask would hide a looser mode
    try:
        _ok(seat.open_log())
    finally:
        os.umask(old)
    assert ((seat.home / "upgrade-logs").stat().st_mode & 0o7777) == 0o700


# -- an unwritable log --------------------------------------------------------------------------


def test_an_unwritable_log_is_loud_and_the_verdict_is_still_printed(seat):
    (seat.home / "upgrade-logs").write_text("a file where the directory goes")
    done = seat.checks()
    assert done.returncode != 0
    assert "log-error" in done.stderr
    assert "snapshots directory: ok" in done.stdout


def test_a_block_is_still_the_first_line_when_the_log_fails(seat):
    (seat.home / "upgrade-logs").write_text("x")
    seat.snapshots(0o755)
    done = seat.checks()
    assert done.returncode == 1
    assert _lines(done)[0].startswith("BLOCK: ") and "log-error" in done.stderr


def test_open_log_that_cannot_write_is_loud(seat):
    (seat.home / "upgrade-logs").write_text("x")
    done = seat.open_log()
    assert done.returncode != 0 and "log-error" in done.stderr


def test_a_relative_home_is_refused(seat):
    done = seat.checks(env_extra={"ENGRAM_HOME": "rel/home"})
    assert done.returncode != 0 and "ENGRAM_HOME" in done.stderr
    assert "Traceback" not in done.stderr


# -- bounds -------------------------------------------------------------------------------------


def test_a_healthy_run_prints_a_few_short_lines(seat):
    _ok(seat.open_log())
    done = seat.checks()
    _ok(done)
    assert len(_lines(done)) <= 6 and done.stderr == ""
    assert all(len(line) <= 300 for line in _lines(done))


def test_the_tool_leaves_the_store_and_the_session_baseline_alone(seat):
    (seat.home / "knowledge.db").write_bytes(b"not a database")
    baseline = seat.home / "owner-restart-count.json"
    baseline.write_text('{"nrestarts": 7}')
    _ok(seat.open_log())
    _ok(seat.checks())
    assert (seat.home / "knowledge.db").read_bytes() == b"not a database"
    assert baseline.read_text() == '{"nrestarts": 7}'
    assert sorted(p.name for p in seat.home.iterdir()) == ["knowledge.db", "owner-restart-count.json",
                                                           "upgrade-logs"]


# -- the skill ----------------------------------------------------------------------------------


def _section(text, start, end):
    return text[text.index(start):text.index(end)]


def test_the_skill_opens_the_log_before_the_rebuild_and_checks_in_verify():
    text = SKILL.read_text(encoding="utf-8")
    step3 = _section(text, "## Step 3 ", "## Step 4 ")
    assert step3.index('upgrade_flow.py" open-log') < step3.index('--target "$TARGET"')
    assert "first upgrade" in step3
    step8 = _section(text, "## Step 8 ", "## Step 9 ")
    assert 'upgrade_flow.py" checks --step after-verify' in step8
    assert "BLOCK" in step8


def _bash_blocks(text):
    return [b.split("```")[0] for b in text.split("```bash")[1:]]


def _tool_steps():
    tree = ast.parse((SRC / "tools" / "upgrade_flow.py").read_text(encoding="utf-8"))
    (value,) = [n.value for n in tree.body
                if isinstance(n, ast.Assign) and [getattr(x, "id", None) for x in n.targets] == ["STEPS"]]
    return ast.literal_eval(value)


def _call(step):
    """The call that records `step` in a skill block; open-log stands for the first step."""
    return 'upgrade_flow.py" ' + ("open-log" if step == _tool_steps()[0] else f"checks --step {step}")


def test_every_step_of_the_tool_has_a_call_in_the_skill():
    blocks = _bash_blocks(SKILL.read_text(encoding="utf-8"))
    missing = [s for s in _tool_steps() if not any(_call(s) in b for b in blocks)]
    assert missing == []


def test_every_skill_block_that_calls_the_tool_is_self_contained():
    """Each shell block is a fresh shell."""
    export = 'export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"'
    root = 'ROOT="${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}"'
    blocks = [b for b in _bash_blocks(SKILL.read_text(encoding="utf-8")) if "upgrade_flow.py" in b]
    assert len(blocks) == len(_tool_steps())
    assert all(export in b and root in b for b in blocks)


def _run_block(block, tmp_path, with_tool):
    """Run one skill block with a scratch plugin root and HOME; the fake venv python records calls."""
    root, home, calls = tmp_path / "root", tmp_path / "home", tmp_path / "calls"
    (root / "tools").mkdir(parents=True)
    if with_tool:
        (root / "tools" / "upgrade_flow.py").write_text("")
    python = home / ".engram" / "venv" / "bin" / "python3"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/sh\necho "$@" >> "$CALLS"\n')
    python.chmod(0o755)
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "ENGRAM_HOME": str(home / ".engram"),
           "CLAUDE_PLUGIN_ROOT": str(root), "CALLS": str(calls)}
    done = subprocess.run(["bash", "-c", block], env=env, cwd=tmp_path, capture_output=True, text=True,
                          timeout=60)
    return done, calls.read_text() if calls.exists() else ""


@pytest.mark.parametrize("step", STEPS[:-1])
def test_a_block_before_verify_skips_a_tree_without_the_tool(tmp_path, step):
    (block,) = [b for b in _bash_blocks(SKILL.read_text(encoding="utf-8")) if _call(step) in b]
    done, calls = _run_block(block, tmp_path / "without", with_tool=False)
    assert done.returncode == 0, done.stderr
    assert "skipped" in done.stdout
    assert calls == ""
    done, calls = _run_block(block, tmp_path / "with", with_tool=True)
    assert "upgrade_flow.py" in calls and "skipped" not in done.stdout  # the recorder can see a call


def test_each_middle_step_is_recorded_before_the_action_it_names():
    text = SKILL.read_text(encoding="utf-8")
    step3 = _section(text, "## Step 3 ", "## Step 4 ")
    assert step3.index('--target "$TARGET"') < step3.index(_call("after-rebuild"))
    step5 = _section(text, "## Step 5 ", "## Step 5.5 ")
    assert step5.index(_call("before-reconnect")) < step5.index("**Which route")
    owner = _section(text, "### (b) engramd owner", "### (c) Gate")
    assert owner.index("**Neither:**") < owner.index(_call("before-owner-restart")) < owner.index("**(b1)")


def test_the_skill_states_what_the_block_does_not_check():
    step8 = _section(SKILL.read_text(encoding="utf-8"), "## Step 8 ", "## Step 9 ")
    assert ".gitignore" in step8
    assert "only when that directory exists" in step8


@pytest.mark.parametrize("source", ["engram_snapshot_publish.py", "engram_snapshot_views.py",
                                    "engram_build_identity.py", "tools/upgrade_flow.py"])
def test_a_change_to_what_the_tool_reads_selects_these_cells(source):
    rows = json.loads((SRC / "packaging" / "test-map.json").read_text(encoding="utf-8"))["mappings"]
    globs = [g for r in rows if r["path_prefix_or_glob"] == source for g in r["test_globs"]]
    assert "tests/test_upgrade_flow_5318.py" in globs
