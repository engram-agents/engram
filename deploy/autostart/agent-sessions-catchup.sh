#!/usr/bin/env bash
# agent-sessions-catchup.sh — once-per-boot, bounded catch-up for a missed
# agent-sessions.timer moment (engram issue #4954).
#
# agent-sessions.timer fires daily at 08:15 America/New_York with
# Persistent=false (deliberate: systemd's own catch-up has no upper bound, so a
# 23:00 reboot would start every session). If an early boot step is slow enough
# that timers.target is reached AFTER the moment, the timer never fires that
# day. This script, run once per boot by agent-sessions-catchup.service, makes
# the explicit decision instead: start agent-sessions.target if, and only if,
# the moment was missed and it is still inside a bounded window.
#
# SECURITY / TRUST: runs as root at boot. It reads NOTHING except the clock,
# its own environment (set from the root-owned /etc/default/agent-sessions-catchup
# via the unit), and `systemctl show` output. No file under any home directory,
# no agent-writable path. The only action it can take is
# `systemctl start --no-block agent-sessions.target`.
#
# Prints EXACTLY ONE outcome line on stdout:
#   agent-sessions-catchup: <outcome>: <plain-words detail>
# Errors go to stderr with the same prefix, exit non-zero, and never start
# anything (fail closed).
#
# Settings (environment; defaults in parentheses):
#   AGENT_SESSIONS_CATCHUP_MOMENT  HH:MM, America/New_York (08:15) — must equal
#                                  the OnCalendar time of agent-sessions.timer
#   AGENT_SESSIONS_CATCHUP_UNTIL   HH:MM cutoff, same zone and day (20:00)
#   AGENT_SESSIONS_CATCHUP_DELAY   whole seconds to wait before a catch-up start (120)
#   AGENT_SESSIONS_CATCHUP_NOW     epoch seconds; TEST SEAM, production never sets it
#
# Decision order (first match wins):
#   timer-off       timer not loaded+active: the operator's off switch, any hour
#   early           now < today's moment: the timer will fire
#   timer-fired     timer already fired this boot (LastTriggerUSecMonotonic != 0)
#   already-active  agent-sessions.target is active or activating
#   too-late        now >= cutoff: start by hand if wanted
#   catch-up        otherwise: sleep DELAY, then start the target once

set -euo pipefail

PFX="agent-sessions-catchup"

err() { echo "$PFX: $*" >&2; }
die() { err "$*"; exit 1; }
say() { echo "$PFX: $1: $2"; }

MOMENT="${AGENT_SESSIONS_CATCHUP_MOMENT-08:15}"
UNTIL="${AGENT_SESSIONS_CATCHUP_UNTIL-20:00}"
DELAY="${AGENT_SESSIONS_CATCHUP_DELAY-120}"
NOW="${AGENT_SESSIONS_CATCHUP_NOW-$(date +%s)}"

HHMM_RE='^([01][0-9]|2[0-3]):[0-5][0-9]$'
[[ "$MOMENT" =~ $HHMM_RE ]] || die "AGENT_SESSIONS_CATCHUP_MOMENT must be HH:MM (00:00-23:59), got '$MOMENT'"
[[ "$UNTIL" =~ $HHMM_RE ]] || die "AGENT_SESSIONS_CATCHUP_UNTIL must be HH:MM (00:00-23:59), got '$UNTIL'"
[[ "$DELAY" =~ ^[0-9]+$ ]] || die "AGENT_SESSIONS_CATCHUP_DELAY must be a non-negative whole number of seconds, got '$DELAY'"
[[ "$NOW" =~ ^[0-9]+$ ]] || die "current time must be whole epoch seconds, got '$NOW'"
# Same-day HH:MM strings of equal width compare correctly as text.
[[ "$UNTIL" > "$MOMENT" ]] || die "cutoff $UNTIL must be strictly after moment $MOMENT"

# `systemctl show` exits 0 even for a unit that does not exist, so exit status
# alone proves nothing: LoadState= must be present, and is checked below.
show() { systemctl show "$@" 2>/dev/null; }
prop() { # prop <name> <show-output>: value of the first NAME= line; return 1 if no such line
    local line
    while IFS= read -r line; do
        if [[ "$line" == "$1="* ]]; then printf '%s' "${line#"$1="}"; return 0; fi
    done <<<"$2"
    return 1
}

timer_show="$(show agent-sessions.timer -p LoadState -p ActiveState -p LastTriggerUSecMonotonic)" \
    || die "'systemctl show agent-sessions.timer' failed; not starting anything"
timer_load="$(prop LoadState "$timer_show")" || die "no LoadState in 'systemctl show agent-sessions.timer'; not starting anything"
target_show="$(show agent-sessions.target -p LoadState -p ActiveState)" \
    || die "'systemctl show agent-sessions.target' failed; not starting anything"
target_load="$(prop LoadState "$target_show")" || die "no LoadState in 'systemctl show agent-sessions.target'; not starting anything"

timer_active="$(prop ActiveState "$timer_show" || true)"
if [[ "$timer_load" != "loaded" || "$timer_active" != "active" ]]; then
    say timer-off "agent-sessions.timer is not loaded and active (load=$timer_load, active=${timer_active:-unknown}); no catch-up"
    exit 0
fi

NYDAY="$(TZ=America/New_York date -d "@$NOW" +%F)"
moment_epoch="$(TZ=America/New_York date -d "$NYDAY $MOMENT" +%s)"
until_epoch="$(TZ=America/New_York date -d "$NYDAY $UNTIL" +%s)"

if (( NOW < moment_epoch )); then
    say early "it is before $MOMENT New York time; the timer will start the sessions"
    exit 0
fi

# Only the exact value 0 means "not fired since boot". Empty or missing is
# unreadable state: fail closed rather than guess either way.
trig="$(prop LastTriggerUSecMonotonic "$timer_show")" \
    || die "no LastTriggerUSecMonotonic line in 'systemctl show agent-sessions.timer'; cannot tell whether the timer fired; not starting anything"
[[ -n "$trig" ]] || die "LastTriggerUSecMonotonic is empty; cannot tell whether the timer fired; not starting anything"
if [[ "$trig" != "0" ]]; then
    say timer-fired "agent-sessions.timer already fired this boot; nothing to catch up"
    exit 0
fi

target_active="$(prop ActiveState "$target_show")" \
    || die "no ActiveState in 'systemctl show agent-sessions.target'; not starting anything"
if [[ "$target_active" == "active" || "$target_active" == "activating" ]]; then
    say already-active "agent-sessions.target is already $target_active; nothing to do"
    exit 0
fi

if (( NOW >= until_epoch )); then
    say too-late "the $MOMENT moment was missed and it is past the $UNTIL cutoff; to start the sessions by hand run: systemctl start agent-sessions.target"
    exit 0
fi

say catch-up "the $MOMENT moment was missed this boot; starting agent-sessions.target after a ${DELAY}s settle delay"
sleep "$DELAY"
systemctl start --no-block agent-sessions.target \
    || die "'systemctl start --no-block agent-sessions.target' failed"
