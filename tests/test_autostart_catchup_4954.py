"""Bounded boot-time catch-up for the agent autostart (#4954).

`agent-sessions.timer` fires at 08:15 America/New_York with Persistent=false. A boot
that reaches timers.target after the moment used to lose the day's sessions silently.
`deploy/autostart/agent-sessions-catchup.sh` makes an explicit, bounded decision once
per boot. Contract (checks evaluated in this order, first match decides):

  E  error (stderr, non-zero, never starts): bad moment/cutoff/delay/NOW, cutoff not
     after moment, `systemctl show` failing or lacking LoadState=, or an unreadable
     LastTriggerUSecMonotonic (empty or missing) once the decision reaches it.
  1  timer-off      timer LoadState != loaded or ActiveState != active (any hour)
  2  early          now < today's moment
  3  timer-fired    LastTriggerUSecMonotonic is anything but exactly 0
  4  already-active target ActiveState active/activating
  5  too-late       now >= cutoff; line carries the manual start command
  6  catch-up       else: sleep DELAY, then ONE `start --no-block agent-sessions.target`

Exactly one stdout line per run; on a failed start the outcome line is printed BEFORE
the start call, so stdout still carries exactly one line there.
Harness: the real script as a subprocess, stub `systemctl` and `sleep` first on PATH,
each logging its argv.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="GNU `date -d`")

AUTOSTART = Path(__file__).resolve().parent.parent / "deploy" / "autostart"
SCRIPT = AUTOSTART / "agent-sessions-catchup.sh"
UNIT = AUTOSTART / "agent-sessions-catchup.service"
TIMER = AUTOSTART / "agent-sessions.timer"
PREFIX = "agent-sessions-catchup: "

SYSTEMCTL_STUB = r'''#!/bin/bash
echo "systemctl $*" >> "$STUB_LOG"
if [ "$1" = "show" ]; then
  case "$2" in
    agent-sessions.timer) printf '%s' "$STUB_TIMER_OUT"; exit "${STUB_TIMER_RC:-0}";;
    agent-sessions.target) printf '%s' "$STUB_TARGET_OUT"; exit "${STUB_TARGET_RC:-0}";;
  esac
  exit 99
fi
if [ "$1" = "start" ]; then exit "${STUB_START_RC:-0}"; fi
exit 98
'''
SLEEP_STUB = '#!/bin/bash\necho "sleep $*" >> "$STUB_LOG"\n'


def ny(stamp: str) -> str:
    """Epoch of a New York wall-clock stamp, derived with date (never hand-computed)."""
    return subprocess.check_output(
        ["date", "-d", stamp, "+%s"], env={**os.environ, "TZ": "America/New_York"}, text=True
    ).strip()


def timer_out(load="loaded", active="active", trig="0") -> str:
    lines = []
    if load is not None:
        lines.append(f"LoadState={load}")
    if active is not None:
        lines.append(f"ActiveState={active}")
    if trig is not None:
        lines.append(f"LastTriggerUSecMonotonic={trig}")
    return "\n".join(lines) + "\n"


def target_out(load="loaded", active="inactive") -> str:
    lines = []
    if load is not None:
        lines.append(f"LoadState={load}")
    if active is not None:
        lines.append(f"ActiveState={active}")
    return "\n".join(lines) + "\n"


@pytest.fixture
def run(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("systemctl", SYSTEMCTL_STUB), ("sleep", SLEEP_STUB)):
        p = bindir / name
        p.write_text(body)
        p.chmod(0o755)
    log = tmp_path / "argv.log"

    def _run(now, timer=None, target=None, timer_rc=0, target_rc=0, start_rc=0, delay="0", **env):
        log.write_text("")
        e = {
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "STUB_LOG": str(log),
            "STUB_TIMER_OUT": timer if timer is not None else timer_out(),
            "STUB_TARGET_OUT": target if target is not None else target_out(),
            "STUB_TIMER_RC": str(timer_rc),
            "STUB_TARGET_RC": str(target_rc),
            "STUB_START_RC": str(start_rc),
            "AGENT_SESSIONS_CATCHUP_NOW": now,
        }
        if delay is not None:
            e["AGENT_SESSIONS_CATCHUP_DELAY"] = delay
        e.update(env)
        p = subprocess.run(["bash", str(SCRIPT)], env=e, capture_output=True, text=True, timeout=30)
        calls = [line for line in log.read_text().splitlines() if line]
        p.starts = [c for c in calls if c.startswith("systemctl start")]
        p.sleeps = [c for c in calls if c.startswith("sleep")]
        return p

    return _run


def outcome(p):
    lines = p.stdout.splitlines()
    assert len(lines) == 1, p.stdout
    m = re.fullmatch(re.escape(PREFIX) + r"([a-z-]+): (\S.*)", lines[0])
    assert m, lines[0]
    return m.group(1)


def assert_no_start(p):
    assert p.starts == []


def test_script_is_executable_bash():
    assert SCRIPT.is_file() and os.access(SCRIPT, os.X_OK)
    assert SCRIPT.read_text().startswith(("#!/usr/bin/env bash", "#!/bin/bash"))


# ---- one cell per row --------------------------------------------------------------

def test_row6_catch_up_starts_once(run):
    p = run(ny("2026-01-15 09:00:00"))
    assert p.returncode == 0, p.stderr
    assert outcome(p) == "catch-up"
    assert p.starts == ["systemctl start --no-block agent-sessions.target"]


def test_row1_timer_off_inactive(run):
    p = run(ny("2026-01-15 09:00:00"), timer=timer_out(active="inactive"))
    assert p.returncode == 0 and outcome(p) == "timer-off"
    assert_no_start(p)


def test_row1_timer_not_found_show_exit_zero(run):
    p = run(ny("2026-01-15 09:00:00"), timer=timer_out(load="not-found", active="inactive"))
    assert p.returncode == 0 and outcome(p) == "timer-off"
    assert_no_start(p)


def test_row1_timer_off_beats_window(run):
    p = run(ny("2026-01-15 12:00:00"), timer=timer_out(active="inactive"))
    assert outcome(p) == "timer-off"
    assert_no_start(p)


def test_row1_timer_off_beats_too_late(run):
    p = run(ny("2026-01-15 23:00:00"), timer=timer_out(active="inactive"))
    assert outcome(p) == "timer-off"
    assert_no_start(p)


def test_row1_timer_off_beats_early(run):
    p = run(ny("2026-01-15 03:00:00"), timer=timer_out(active="failed"))
    assert outcome(p) == "timer-off"


def test_row2_early(run):
    p = run(ny("2026-01-15 07:00:00"))
    assert p.returncode == 0 and outcome(p) == "early"
    assert_no_start(p)


def test_row2_early_beats_fired_and_unreadable_trigger(run):
    p = run(ny("2026-01-15 07:00:00"), timer=timer_out(trig="43min 25.3s"))
    assert outcome(p) == "early"
    p = run(ny("2026-01-15 07:00:00"), timer=timer_out(trig=""))
    assert p.returncode == 0 and outcome(p) == "early"


def test_row3_timer_fired(run):
    p = run(ny("2026-01-15 09:00:00"), timer=timer_out(trig="43min 25.307386s"))
    assert p.returncode == 0 and outcome(p) == "timer-fired"
    assert_no_start(p)


def test_row3_fired_beats_target_state(run):
    # fired + target inactive + inside the window: the timer already did its job
    p = run(ny("2026-01-15 09:00:00"), timer=timer_out(trig="5s"), target=target_out(active="inactive"))
    assert outcome(p) == "timer-fired"
    assert_no_start(p)


def test_row3_fired_beats_too_late(run):
    p = run(ny("2026-01-15 22:00:00"), timer=timer_out(trig="5s"))
    assert outcome(p) == "timer-fired"


@pytest.mark.parametrize("state", ["active", "activating"])
def test_row4_already_active(run, state):
    p = run(ny("2026-01-15 09:00:00"), target=target_out(active=state))
    assert p.returncode == 0 and outcome(p) == "already-active"
    assert_no_start(p)


def test_row4_already_active_beats_too_late(run):
    p = run(ny("2026-01-15 22:00:00"), target=target_out(active="active"))
    assert outcome(p) == "already-active"


def test_row4_other_target_states_do_not_block(run):
    for st in ("inactive", "failed", "deactivating"):
        p = run(ny("2026-01-15 09:00:00"), target=target_out(active=st))
        assert outcome(p) == "catch-up", st
        assert len(p.starts) == 1


def test_row5_too_late_names_manual_command(run):
    p = run(ny("2026-01-15 21:00:00"))
    assert p.returncode == 0 and outcome(p) == "too-late"
    assert "systemctl start agent-sessions.target" in p.stdout
    assert_no_start(p)


# ---- boundaries --------------------------------------------------------------------

def test_boundary_now_equals_moment_is_catch_up(run):
    assert outcome(run(ny("2026-01-15 08:15:00"))) == "catch-up"


def test_boundary_one_second_before_moment_is_early(run):
    assert outcome(run(ny("2026-01-15 08:14:59"))) == "early"


def test_boundary_one_second_before_cutoff_is_catch_up(run):
    assert outcome(run(ny("2026-01-15 19:59:59"))) == "catch-up"


def test_boundary_now_equals_cutoff_is_too_late(run):
    p = run(ny("2026-01-15 20:00:00"))
    assert outcome(p) == "too-late"
    assert_no_start(p)


# ---- daylight time -----------------------------------------------------------------

@pytest.mark.parametrize("day", ["2026-01-15", "2026-07-15"])  # EST, EDT
def test_dst_moment_and_cutoff_are_local(run, day):
    assert outcome(run(ny(f"{day} 08:14:59"))) == "early"
    assert outcome(run(ny(f"{day} 08:15:00"))) == "catch-up"
    assert outcome(run(ny(f"{day} 19:59:59"))) == "catch-up"
    assert outcome(run(ny(f"{day} 20:00:00"))) == "too-late"


def test_calendar_day_is_new_york_not_utc(run):
    # 21:30 New York (winter) is already the next UTC day; still 'too-late' for the NY day.
    assert outcome(run(ny("2026-01-15 21:30:00"))) == "too-late"


# ---- error row (fail closed) -------------------------------------------------------

def assert_error(p):
    assert p.returncode != 0
    assert PREFIX in p.stderr
    assert PREFIX + "catch-up:" not in p.stdout
    assert_no_start(p)


@pytest.mark.parametrize("val", ["8:15", "0815", "24:00", "08:60", "08:15:00", "", "ab:cd", " 08:15", "08:15 "])
def test_error_bad_moment(run, val):
    assert_error(run(ny("2026-01-15 09:00:00"), AGENT_SESSIONS_CATCHUP_MOMENT=val))


@pytest.mark.parametrize("val", ["8:00", "25:00", "20:61", "x", ""])
def test_error_bad_cutoff(run, val):
    assert_error(run(ny("2026-01-15 09:00:00"), AGENT_SESSIONS_CATCHUP_UNTIL=val))


def test_error_cutoff_equal_to_moment(run):
    assert_error(run(ny("2026-01-15 09:00:00"), AGENT_SESSIONS_CATCHUP_MOMENT="10:00",
                     AGENT_SESSIONS_CATCHUP_UNTIL="10:00"))


def test_error_cutoff_before_moment(run):
    assert_error(run(ny("2026-01-15 09:00:00"), AGENT_SESSIONS_CATCHUP_MOMENT="10:00",
                     AGENT_SESSIONS_CATCHUP_UNTIL="09:00"))


@pytest.mark.parametrize("val", ["-1", "1.5", "abc", "", "5s"])
def test_error_bad_delay(run, val):
    assert_error(run(ny("2026-01-15 09:00:00"), delay=val))


@pytest.mark.parametrize("val", ["abc", "1.5", "", "12 34"])
def test_error_bad_now(run, val):
    assert_error(run(val))


def test_error_timer_show_fails(run):
    assert_error(run(ny("2026-01-15 09:00:00"), timer_rc=1))


def test_error_target_show_fails(run):
    assert_error(run(ny("2026-01-15 09:00:00"), target_rc=1))


def test_error_timer_no_loadstate(run):
    assert_error(run(ny("2026-01-15 09:00:00"), timer=timer_out(load=None)))


def test_error_target_no_loadstate(run):
    assert_error(run(ny("2026-01-15 09:00:00"), target=target_out(load=None)))


def test_error_beats_timer_off(run):
    assert_error(run(ny("2026-01-15 09:00:00"), timer=timer_out(active="inactive"),
                     AGENT_SESSIONS_CATCHUP_MOMENT="bad"))


def test_error_empty_last_trigger_is_not_not_fired(run):
    assert_error(run(ny("2026-01-15 09:00:00"), timer=timer_out(trig="")))


def test_error_missing_last_trigger_line(run):
    assert_error(run(ny("2026-01-15 09:00:00"), timer=timer_out(trig=None)))


# ---- delay and start failure -------------------------------------------------------

def test_default_delay_is_120(run):
    p = run(ny("2026-01-15 09:00:00"), delay=None)
    assert outcome(p) == "catch-up"
    assert p.sleeps == ["sleep 120"]
    assert len(p.starts) == 1


def test_delay_override_honoured(run):
    assert run(ny("2026-01-15 09:00:00"), delay="7").sleeps == ["sleep 7"]


def test_delay_zero_allowed(run):
    p = run(ny("2026-01-15 09:00:00"), delay="0")
    assert outcome(p) == "catch-up" and len(p.starts) == 1


def test_no_sleep_outside_catch_up(run):
    assert run(ny("2026-01-15 07:00:00"), delay="7").sleeps == []


def test_failed_start_is_nonzero_with_stderr_and_one_stdout_line(run):
    p = run(ny("2026-01-15 09:00:00"), start_rc=1)
    assert p.returncode != 0
    assert PREFIX in p.stderr
    assert len(p.starts) == 1
    assert outcome(p) == "catch-up"  # chosen: printed before the start call


# ---- timer / script drift ----------------------------------------------------------

def test_default_moment_matches_timer_oncalendar():
    cal = re.search(r"^OnCalendar=\S+ (\d\d:\d\d):00 America/New_York$", TIMER.read_text(), re.M)
    assert cal, "timer OnCalendar line not in the expected shape"
    dflt = re.search(r"AGENT_SESSIONS_CATCHUP_MOMENT:?-(\d\d:\d\d)\}", SCRIPT.read_text())
    assert dflt, "script default moment not found"
    assert dflt.group(1) == cal.group(1)


def test_script_defaults_in_effect(run):
    assert outcome(run(ny("2026-01-15 08:14:59"))) == "early"
    assert outcome(run(ny("2026-01-15 08:15:00"))) == "catch-up"
    assert outcome(run(ny("2026-01-15 20:00:00"))) == "too-late"


# ---- the unit ----------------------------------------------------------------------

def _unit_lines():
    return [ln.strip() for ln in UNIT.read_text().splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]


def test_unit_pins():
    ls = _unit_lines()
    assert "Type=oneshot" in ls
    assert any(ln.startswith("After=") and "timers.target" in ln.split("=", 1)[1].split() for ln in ls)
    assert "WantedBy=multi-user.target" in ls
    assert "ExecStart=/usr/local/lib/agentctl/autostart/agent-sessions-catchup.sh" in ls
    assert "EnvironmentFile=-/etc/default/agent-sessions-catchup" in ls


def test_unit_has_no_restart_user_or_remain():
    ls = _unit_lines()
    assert not [ln for ln in ls if ln.startswith(("Restart=", "User=", "RemainAfterExit="))]


def test_timer_still_not_persistent():
    ls = [ln.strip() for ln in TIMER.read_text().splitlines() if not ln.lstrip().startswith("#")]
    assert "Persistent=false" in ls
