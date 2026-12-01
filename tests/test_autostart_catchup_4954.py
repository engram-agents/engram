"""Bounded boot-time catch-up for the agent autostart (#4954).

`agent-sessions.timer` fires at 08:15 America/New_York with Persistent=false. A boot
that reaches timers.target after the moment used to lose the day's sessions silently.
`deploy/autostart/agent-sessions-catchup.sh` makes an explicit, bounded decision once
per boot. Contract (checks evaluated in this order, first match decides):

  E  error (stderr, non-zero, never starts): bad moment/cutoff/delay/NOW (non-digits,
     more than 12 digits), cutoff not after moment, `date` failing, empty or not
     resolving America/New_York (zone must read EST/EDT), `systemctl show` failing or
     lacking LoadState=, a target that is not loaded, a target ActiveState that is
     empty/missing or not a known word, a delay above 3600 s, or an unreadable
     LastTriggerUSecMonotonic (empty or missing) once the decision reaches it.
     Leading zeros in NOW/DELAY are normalised (10#), never read as octal.
  1  timer-off      timer LoadState != loaded or ActiveState != active (any hour)
  2  early          now < today's moment
  3  timer-fired    LastTriggerUSecMonotonic is anything but exactly 0
  4  already-active target ActiveState active/activating/reloading/refreshing
  5  too-late       now >= cutoff; line carries the manual start command
  6  catch-up       target ActiveState inactive/failed/deactivating (an allow-list), else
                    E; then: sleep DELAY, RE-READ both units and re-apply rows 1, 3, 4 (a
                    stand-down then is the outcome of that row, its detail saying it was
                    found after the settle delay; unreadable -> E), then ONE
                    `start --no-block agent-sessions.target`

Exactly one stdout line per run, printed after the final decision; on a failed start the
outcome line is printed BEFORE the start call, so stdout still carries exactly one line.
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
  # Nth read of the same unit: STUB_<U>_OUT<N>/RC<N> if set, else the base value.
  case "$2" in
    agent-sessions.timer) u=TIMER;;
    agent-sessions.target) u=TARGET;;
    *) exit 99;;
  esac
  n=$(grep -c "^systemctl show $2" "$STUB_LOG")
  o="STUB_${u}_OUT"; r="STUB_${u}_RC"
  if [ "$n" -ge 2 ]; then
    o2="STUB_${u}_OUT$n"; r2="STUB_${u}_RC$n"
    [ -n "${!o2+x}" ] && o="$o2"
    [ -n "${!r2+x}" ] && r="$r2"
  fi
  printf '%s' "${!o}"; exit "${!r:-0}"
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

    def _run(now, timer=None, target=None, timer_rc=0, target_rc=0, start_rc=0, delay="0",
             timer2=None, target2=None, timer_rc2=None, target_rc2=None, front_path=None, **env):
        log.write_text("")
        e = {
            "PATH": (f"{front_path}:" if front_path else "") + f"{bindir}:{os.environ['PATH']}",
            "STUB_LOG": str(log),
            "STUB_TIMER_OUT": timer if timer is not None else timer_out(),
            "STUB_TARGET_OUT": target if target is not None else target_out(),
            "STUB_TIMER_RC": str(timer_rc),
            "STUB_TARGET_RC": str(target_rc),
            "STUB_START_RC": str(start_rc),
            "AGENT_SESSIONS_CATCHUP_NOW": now,
        }
        # Second read of a unit (the recheck after the settle delay); unset = same as the first.
        for key, val in (("STUB_TIMER_OUT2", timer2), ("STUB_TARGET_OUT2", target2),
                         ("STUB_TIMER_RC2", timer_rc2), ("STUB_TARGET_RC2", target_rc2)):
            if val is not None:
                e[key] = str(val)
        if delay is not None:
            e["AGENT_SESSIONS_CATCHUP_DELAY"] = delay
        e.update(env)
        p = subprocess.run(["bash", str(SCRIPT)], env=e, capture_output=True, text=True, timeout=30)
        calls = [line for line in log.read_text().splitlines() if line]
        p.calls = calls  # ONE ordered log: sleeps and systemctl calls in the order made
        p.shows = [c for c in calls if c.startswith("systemctl show")]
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


@pytest.mark.parametrize("st", ["inactive", "failed", "deactivating"])
def test_row4_allowed_target_states_start_once(run, st):
    # Allow-list (not exclusion): not started / a previous start failed / being stopped.
    p = run(ny("2026-01-15 09:00:00"), target=target_out(active=st))
    assert p.returncode == 0, p.stderr
    assert outcome(p) == "catch-up", st
    assert len(p.starts) == 1


@pytest.mark.parametrize("st", ["reloading", "refreshing"])
def test_row4_reloading_and_refreshing_are_already_active(run, st):
    p = run(ny("2026-01-15 09:00:00"), target=target_out(active=st))
    assert p.returncode == 0 and outcome(p) == "already-active"
    assert st in p.stdout  # the detail names the state it saw
    assert_no_start(p)


@pytest.mark.parametrize("st", ["", "???", "maintenance"])
def test_error_target_state_not_on_allow_list(run, st):
    p = run(ny("2026-01-15 09:00:00"), target=target_out(active=st))
    assert_error(p)
    assert p.stdout == ""
    assert f"'{st}'" in p.stderr  # stderr names the value


@pytest.mark.parametrize("st", ["", "???", "maintenance"])
def test_recheck_target_state_not_on_allow_list_is_error(run, st):
    # Fine at the first decision, odd only after the settle delay.
    p = run(ny(LATE), target2=target_out(active=st))
    assert_error(p)
    assert p.stdout == ""
    assert p.sleeps == ["sleep 0"]


@pytest.mark.parametrize("st", ["reloading", "refreshing"])
def test_recheck_reloading_and_refreshing_are_already_active(run, st):
    p = run(ny(LATE), target2=target_out(active=st))
    assert p.returncode == 0 and outcome(p) == "already-active"
    assert "settle delay" in p.stdout
    assert_no_start(p)


# NOTE (equivalent mutant, by design): the target-LOAD check appears twice, once as its own
# explicit `die` and once in the final guard (defence in depth). Removing only the explicit
# check leaves every cell green because the guard repeats it; the cells go red only when
# BOTH are removed. Do not "fix" that by deleting one of the two. The same holds for the
# target-state allow-list (explicit `case` plus the final guard).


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


# ---- A. arithmetic errors can never fall through to a start ---------------------------

@pytest.mark.parametrize("now", ["08", "09", "0000000000", "000000000008"])
def test_leading_zero_tiny_now_is_error_never_octal_never_start(run, now):
    # Chosen behaviour, pinned: leading zeros are read as DECIMAL (10#), then judged. A NOW this
    # small is epoch second 8 or 0: the New York day is 1969-12-31 and its moment is a NEGATIVE
    # epoch, which the script rejects as not epoch digits. So: non-zero, no start, and the failure
    # is that range check, never bash's "value too great for base" octal error.
    p = run(now)
    assert_error(p)
    assert "too great for base" not in p.stderr
    assert "expected epoch digits" in p.stderr


@pytest.mark.parametrize("stamp,expect", [("2026-01-15 07:00:00", "early"),
                                          ("2026-01-15 09:00:00", "catch-up"),
                                          ("2026-01-15 21:00:00", "too-late")])
def test_leading_zero_real_now_is_judged_as_decimal(run, stamp, expect):
    # Padding must not change the verdict (a digit 8 or 9 in the epoch would break octal reading).
    for pad in ("0", "00"):  # 10-digit epoch + pad stays within the 12-char bound
        p = run(pad + ny(stamp))
        assert p.returncode == 0, p.stderr
        assert outcome(p) == expect
        assert len(p.starts) == (1 if expect == "catch-up" else 0)


@pytest.mark.parametrize("now", ["1" * 13, "1" * 30, "0" * 13, "9" * 30])
def test_error_oversized_now(run, now):
    assert_error(run(now))


@pytest.mark.parametrize("delay,expect", [("08", "sleep 8"), ("09", "sleep 9"), ("000", "sleep 0"),
                                          ("0120", "sleep 120")])
def test_leading_zero_delay_is_decimal(run, delay, expect):
    p = run(ny("2026-01-15 09:00:00"), delay=delay)
    assert p.returncode == 0, p.stderr
    assert outcome(p) == "catch-up"
    assert p.sleeps == [expect]
    assert len(p.starts) == 1


@pytest.mark.parametrize("delay", ["1" * 13, "9" * 30])
def test_error_oversized_delay(run, delay):
    assert_error(run(ny("2026-01-15 09:00:00"), delay=delay))


def test_delay_at_cap_3600_accepted(run):
    p = run(ny("2026-01-15 09:00:00"), delay="3600")
    assert p.returncode == 0, p.stderr
    assert outcome(p) == "catch-up"
    assert p.sleeps == ["sleep 3600"]
    assert len(p.starts) == 1


@pytest.mark.parametrize("delay", ["3601", "99999999999", "0003601"])
def test_error_delay_above_cap(run, delay):
    p = run(ny("2026-01-15 09:00:00"), delay=delay)
    assert_error(p)
    assert "3600" in p.stderr  # names the limit
    assert p.sleeps == []


def test_failed_date_is_error_row(run, tmp_path):
    # A `date` that fails (here: prints nothing, exits 1) must be an error, never a start.
    d = tmp_path / "baddate"
    d.mkdir()
    (d / "date").write_text("#!/bin/bash\nexit 1\n")
    (d / "date").chmod(0o755)
    p = run(ny("2026-01-15 09:00:00"), front_path=str(d))
    assert p.returncode != 0 and PREFIX in p.stderr
    assert_no_start(p)


def test_empty_date_output_is_error_row(run, tmp_path):
    d = tmp_path / "emptydate"
    d.mkdir()
    (d / "date").write_text("#!/bin/bash\nexit 0\n")
    (d / "date").chmod(0o755)
    p = run(ny("2026-01-15 09:00:00"), front_path=str(d))
    assert p.returncode != 0 and PREFIX in p.stderr
    assert_no_start(p)


# ---- B. recheck after the settle delay ------------------------------------------------

LATE = "2026-01-15 09:00:00"


def test_recheck_unchanged_starts_once_after_rereading_state(run):
    p = run(ny(LATE), delay="5")
    assert p.returncode == 0 and outcome(p) == "catch-up"
    assert len(p.starts) == 1
    sleep_at = p.calls.index("sleep 5")
    assert len([c for c in p.calls[:sleep_at] if c.startswith("systemctl show agent-sessions.timer")]) == 1
    assert len([c for c in p.calls[sleep_at:] if c.startswith("systemctl show agent-sessions.timer")]) == 1
    assert len([c for c in p.calls[sleep_at:] if c.startswith("systemctl show agent-sessions.target")]) == 1


def test_recheck_timer_fired_during_sleep(run):
    p = run(ny(LATE), timer2=timer_out(trig="1min 3s"))
    assert p.returncode == 0 and outcome(p) == "timer-fired"
    assert "settle delay" in p.stdout
    assert_no_start(p)


def test_recheck_target_active_during_sleep(run):
    for st in ("active", "activating"):
        p = run(ny(LATE), target2=target_out(active=st))
        assert p.returncode == 0 and outcome(p) == "already-active", st
        assert "settle delay" in p.stdout
        assert_no_start(p)


def test_recheck_timer_turned_off_during_sleep(run):
    p = run(ny(LATE), timer2=timer_out(active="inactive"))
    assert p.returncode == 0 and outcome(p) == "timer-off"
    assert "settle delay" in p.stdout
    assert_no_start(p)


def test_recheck_timer_unloaded_during_sleep(run):
    p = run(ny(LATE), timer2=timer_out(load="not-found", active="inactive"))
    assert outcome(p) == "timer-off"
    assert_no_start(p)


@pytest.mark.parametrize("kw", [
    {"timer_rc2": 1}, {"target_rc2": 1},
    {"timer2": timer_out(load=None)}, {"target2": target_out(load=None)},
    {"timer2": timer_out(trig="")}, {"timer2": timer_out(trig=None)},
    {"target2": target_out(active=None)}, {"target2": target_out(load="not-found")},
])
def test_recheck_unreadable_after_sleep_is_error_no_start(run, kw):
    p = run(ny(LATE), **kw)
    assert_error(p)
    assert p.stdout == ""


def test_recheck_stand_down_prints_exactly_one_line(run):
    p = run(ny(LATE), timer2=timer_out(trig="9s"))
    assert len(p.stdout.splitlines()) == 1


def test_no_recheck_outside_catch_up(run):
    p = run(ny("2026-01-15 07:00:00"))
    assert len(p.shows) == 2  # one read per unit, no sleep, no second read


# ---- C. mutation gaps: ordering, zone pin, LoadState ------------------------------------

def test_sleep_precedes_start_in_one_ordered_log(run):
    p = run(ny(LATE), delay="7")
    assert [c for c in p.calls if c.startswith(("sleep", "systemctl start"))] == [
        "sleep 7", "systemctl start --no-block agent-sessions.target"]


def test_recheck_sits_between_sleep_and_start(run):
    p = run(ny(LATE), delay="7")
    i, j = p.calls.index("sleep 7"), p.calls.index("systemctl start --no-block agent-sessions.target")
    assert any(c.startswith("systemctl show") for c in p.calls[i:j])


ZONES = ["Asia/Tokyo", "UTC", "Pacific/Kiritimati", "America/Los_Angeles"]


@pytest.mark.parametrize("zone", ZONES)
@pytest.mark.parametrize("stamp,expect", [
    ("2026-01-15 08:14:59", "early"),        # moment line pin
    ("2026-01-15 19:59:59", "catch-up"),     # cutoff line pin
    ("2026-01-15 20:00:00", "too-late"),
    ("2026-01-15 21:30:00", "too-late"),     # day line pin (UTC/Tokyo day is already the next one)
    ("2026-07-15 08:14:59", "early"),
    ("2026-07-15 19:59:59", "catch-up"),
])
def test_decision_ignores_process_timezone(run, zone, stamp, expect):
    p = run(ny(stamp), TZ=zone)
    assert p.returncode == 0, p.stderr
    assert outcome(p) == expect


@pytest.mark.parametrize("load", ["not-found", "masked", "error", "bad-setting"])
def test_row1_timer_loadstate_alone_decides(run, load):
    # ActiveState=active with a LoadState that is not 'loaded' (inconsistent, but possible input).
    p = run(ny(LATE), timer=timer_out(load=load, active="active"))
    assert p.returncode == 0 and outcome(p) == "timer-off"
    assert_no_start(p)


# ---- D. smaller points ------------------------------------------------------------------

def test_error_when_new_york_zone_does_not_resolve(run, tmp_path):
    # glibc reads TZDIR; an empty one makes 'America/New_York' fall back to UTC SILENTLY
    # (date prints zone 'America', exit 0). The script must notice and fail closed.
    empty = tmp_path / "emptytz"
    empty.mkdir()
    probe = subprocess.run(["date", "-d", "@0", "+%Z"], capture_output=True, text=True,
                           env={**os.environ, "TZ": "America/New_York", "TZDIR": str(empty)})
    if probe.stdout.strip() in ("EST", "EDT"):
        pytest.skip("this platform's date ignores TZDIR; the fallback cannot be reproduced via the environment")
    p = run(ny(LATE), TZDIR=str(empty))
    assert_error(p)
    assert "zone" in p.stderr


@pytest.mark.parametrize("load", ["not-found", "masked", "error"])
def test_error_target_not_loaded(run, load):
    p = run(ny(LATE), target=target_out(load=load, active="inactive"))
    assert_error(p)
    assert p.stdout == ""


def test_unit_does_not_order_on_network_online():
    text = "\n".join(_unit_lines())
    assert "network-online" not in text
    ls = _unit_lines()
    assert any(ln.startswith("After=") and "umwelt-world.service" in ln for ln in ls)


def test_unit_states_no_start_timeout():
    assert "TimeoutStartSec=infinity" in _unit_lines()
