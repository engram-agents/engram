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
# Prints EXACTLY ONE outcome line on stdout, AFTER the final decision:
#   agent-sessions-catchup: <outcome>: <plain-words detail>
# Errors go to stderr with the same prefix, exit non-zero, and never start
# anything (fail closed). That covers every malformed or unreadable input:
# bad settings (a delay above 3600 s included), a failed or empty `date`, a time
# zone that does not resolve, `systemctl show` failing or incomplete, a target
# that is not loaded, a target ActiveState that is empty or not one of the named
# states below.
#
# FAIL-CLOSED STRUCTURE: the start sits behind positive conditions only. A
# command that fails inside an `if`/`[[ ]]`/`(( ))` condition reads as "false"
# and `set -e` does not fire, so a decision written as "start unless X, Y, Z"
# would start on any error inside X, Y or Z. Here every number is validated and
# normalised first, every comparison is computed outside a condition into an
# explicit 0/1 value that is itself checked, and the start is reached only when
# those values are exactly the ones that mean "inside the window". The same goes
# for the target's ActiveState: it is matched against an allow-list of the states
# that permit a start, never by exclusion.
#
# Settings (environment; defaults in parentheses):
#   AGENT_SESSIONS_CATCHUP_MOMENT  HH:MM, America/New_York (08:15) — must equal
#                                  the OnCalendar time of agent-sessions.timer
#   AGENT_SESSIONS_CATCHUP_UNTIL   HH:MM cutoff, same zone and day (20:00)
#   AGENT_SESSIONS_CATCHUP_DELAY   whole seconds to wait before a catch-up start (120)
#   AGENT_SESSIONS_CATCHUP_NOW     epoch seconds; TEST SEAM, production never sets it
# DELAY and NOW are digits only, at most 12 of them; leading zeros are read as
# decimal (08 is eight), never as octal. DELAY is also capped at 3600 seconds:
# above that it is an error (the clock is not re-read after the delay).
#
# Decision order (first match wins; input errors come before all of it, so a bad
# setting or a time zone that does not resolve is an error even when the timer is off):
#   timer-off       timer not loaded+active: the operator's off switch, any hour
#   early           now < today's moment: the timer will fire
#   timer-fired     timer already fired this boot (LastTriggerUSecMonotonic != 0)
#   already-active  agent-sessions.target ActiveState is active, activating,
#                   reloading or refreshing
#   too-late        now >= cutoff: start by hand if wanted
#   catch-up        target ActiveState is inactive (not started), failed (a previous
#                   start failed) or deactivating (being stopped): sleep DELAY,
#                   RECHECK, then start the target once. Any other target state
#                   (empty, maintenance, an unknown word) is an error.
# Timing: the start can land up to DELAY (at most 3600 s, default 120 s) after the
# moment the decision was first taken, so a decision just before the cutoff can
# start just after it.
#
# RECHECK: the timer has systemd's default 1-minute accuracy window, so it can
# fire during the settle delay, and a start on an already-active target would
# retry instances that failed meanwhile. After the sleep the script re-reads
# `systemctl show` for the timer and the target and applies the same decision
# again. Unreadable state is an error (non-zero, no start). If a stand-down row
# now applies, the one outcome line is that row's, its detail saying it was
# found after the settle delay, and nothing is started. The outcome line is
# printed once, after this final decision. The clock is not re-read: the cutoff
# bounds the decision to start, not the start itself.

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
NUM_RE='^[0-9]{1,12}$'
MAX_DELAY=3600
[[ "$MOMENT" =~ $HHMM_RE ]] || die "AGENT_SESSIONS_CATCHUP_MOMENT must be HH:MM (00:00-23:59), got '$MOMENT'"
[[ "$UNTIL" =~ $HHMM_RE ]] || die "AGENT_SESSIONS_CATCHUP_UNTIL must be HH:MM (00:00-23:59), got '$UNTIL'"
[[ "$DELAY" =~ $NUM_RE ]] || die "AGENT_SESSIONS_CATCHUP_DELAY must be a whole number of seconds, 1 to 12 digits, got '$DELAY'"
[[ "$NOW" =~ $NUM_RE ]] || die "current time must be whole epoch seconds, 1 to 12 digits, got '$NOW'"
# Same-day HH:MM strings of equal width compare correctly as text.
[[ "$UNTIL" > "$MOMENT" ]] || die "cutoff $UNTIL must be strictly after moment $MOMENT"
# Digits are checked and short enough not to overflow; now drop leading zeros by
# reading them as base 10 (without this, bash arithmetic reads 08 as a bad octal).
NOW="$((10#$NOW))"
DELAY="$((10#$DELAY))"
# The clock is not re-read after the delay, so the delay bounds how long after the
# cutoff a start can land. Cap it.
(( DELAY <= MAX_DELAY )) || die "AGENT_SESSIONS_CATCHUP_DELAY must be at most $MAX_DELAY seconds, got '$DELAY'"

# ---- time: all computed once, validated, in New York time -----------------------------
# If the zone database is missing or broken, GNU date silently treats the zone name
# as UTC (prints the name itself as the zone, exit 0). Check the zone really resolved.
ny_date() { TZ=America/New_York date "$@"; }
zone="$(ny_date -d "@$NOW" +%Z)" || die "date failed reading the current time in America/New_York; not starting anything"
[[ "$zone" =~ ^E[SD]T$ ]] || die "time zone America/New_York did not resolve (zone reads '${zone}', expected EST or EDT); tz database missing? not starting anything"
NYDAY="$(ny_date -d "@$NOW" +%F)" || die "date failed computing the New York day; not starting anything"
[[ "$NYDAY" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || die "date returned '$NYDAY' for the New York day; not starting anything"
moment_epoch="$(ny_date -d "$NYDAY $MOMENT" +%s)" || die "date failed computing the moment; not starting anything"
until_epoch="$(ny_date -d "$NYDAY $UNTIL" +%s)" || die "date failed computing the cutoff; not starting anything"
[[ "$moment_epoch" =~ ^[0-9]{1,12}$ ]] || die "date returned '$moment_epoch' for the moment (expected epoch digits); not starting anything"
[[ "$until_epoch" =~ ^[0-9]{1,12}$ ]] || die "date returned '$until_epoch' for the cutoff (expected epoch digits); not starting anything"
moment_epoch="$((10#$moment_epoch))"
until_epoch="$((10#$until_epoch))"

# Comparisons live OUTSIDE any condition, as explicit 0/1 values (an arithmetic
# error here aborts the script; inside an `if` it would read as false).
is_before_moment="$(( NOW < moment_epoch ? 1 : 0 ))"
is_at_or_past_cutoff="$(( NOW >= until_epoch ? 1 : 0 ))"
[[ "$is_before_moment" == 0 || "$is_before_moment" == 1 ]] || die "internal: bad comparison value; not starting anything"
[[ "$is_at_or_past_cutoff" == 0 || "$is_at_or_past_cutoff" == 1 ]] || die "internal: bad comparison value; not starting anything"

# ---- unit state --------------------------------------------------------------------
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

OUTCOME=""
DETAIL=""

# decide: read both units and set OUTCOME + DETAIL (one of the six rows). Prints
# nothing. Any unreadable input dies. OUTCOME=catch-up is set at one place only,
# the last line, and only on exact positive values.
decide() {
    local timer_show timer_load timer_active target_show target_load target_active trig
    timer_show="$(show agent-sessions.timer -p LoadState -p ActiveState -p LastTriggerUSecMonotonic)" \
        || die "'systemctl show agent-sessions.timer' failed; not starting anything"
    timer_load="$(prop LoadState "$timer_show")" || die "no LoadState in 'systemctl show agent-sessions.timer'; not starting anything"
    target_show="$(show agent-sessions.target -p LoadState -p ActiveState)" \
        || die "'systemctl show agent-sessions.target' failed; not starting anything"
    target_load="$(prop LoadState "$target_show")" || die "no LoadState in 'systemctl show agent-sessions.target'; not starting anything"

    # A failed lookup leaves this empty, which is "not active" => timer-off: safe, no start.
    timer_active="$(prop ActiveState "$timer_show" || true)"
    if [[ "$timer_load" != "loaded" || "$timer_active" != "active" ]]; then
        OUTCOME=timer-off
        DETAIL="agent-sessions.timer is not loaded and active (load=$timer_load, active=${timer_active:-unknown}); no catch-up"
        return 0
    fi

    if [[ "$is_before_moment" == 1 ]]; then
        OUTCOME=early
        DETAIL="it is before $MOMENT New York time; the timer will start the sessions"
        return 0
    fi

    # Only the exact value 0 means "not fired since boot". Empty or missing is
    # unreadable state: fail closed rather than guess either way.
    trig="$(prop LastTriggerUSecMonotonic "$timer_show")" \
        || die "no LastTriggerUSecMonotonic line in 'systemctl show agent-sessions.timer'; cannot tell whether the timer fired; not starting anything"
    [[ -n "$trig" ]] || die "LastTriggerUSecMonotonic is empty; cannot tell whether the timer fired; not starting anything"
    if [[ "$trig" != "0" ]]; then
        OUTCOME=timer-fired
        DETAIL="agent-sessions.timer already fired this boot; nothing to catch up"
        return 0
    fi

    # Starting a target that is not loaded can only fail (after the whole settle delay),
    # and an odd load state means the install is broken: say so loudly instead.
    [[ "$target_load" == "loaded" ]] || die "agent-sessions.target is not loaded (load=$target_load); not starting anything"
    target_active="$(prop ActiveState "$target_show")" \
        || die "no ActiveState in 'systemctl show agent-sessions.target'; not starting anything"
    # The target's state is matched against NAMED states, never by exclusion (an
    # exclusion would start on an empty or unknown value):
    #   active activating reloading refreshing  -> already running or starting: no start
    #   inactive failed deactivating            -> a start is allowed: not started yet; a
    #                                              previous start failed; being stopped
    #   anything else (empty, maintenance, a word nobody thought about) -> error
    case "$target_active" in
        active | activating | reloading | refreshing)
            OUTCOME=already-active
            DETAIL="agent-sessions.target is already running or starting (state $target_active); nothing to do"
            return 0
            ;;
        inactive | failed | deactivating) ;;
        *) die "agent-sessions.target has an unexpected ActiveState '$target_active'; not starting anything" ;;
    esac

    if [[ "$is_at_or_past_cutoff" == 1 ]]; then
        OUTCOME=too-late
        DETAIL="the $MOMENT moment was missed and it is past the $UNTIL cutoff; to start the sessions by hand run: systemctl start agent-sessions.target"
        return 0
    fi

    # The ONLY place catch-up is chosen: every condition below is positive and
    # exact; nothing else can reach it.
    if [[ "$timer_load" == "loaded" && "$timer_active" == "active" \
        && "$is_before_moment" == 0 && "$is_at_or_past_cutoff" == 0 \
        && "$trig" == "0" && "$target_load" == "loaded" \
        && ( "$target_active" == "inactive" || "$target_active" == "failed" \
            || "$target_active" == "deactivating" ) ]]; then
        OUTCOME=catch-up
        DETAIL="the $MOMENT moment was missed this boot; starting agent-sessions.target after a ${DELAY}s settle delay and a recheck"
        return 0
    fi
    die "internal: no decision row matched; not starting anything"
}

decide
if [[ "$OUTCOME" == "catch-up" ]]; then
    sleep "$DELAY"
    decide  # recheck: same decision on freshly read state
    if [[ "$OUTCOME" != "catch-up" ]]; then
        DETAIL="$DETAIL (found after the ${DELAY}s settle delay)"
    fi
fi

say "$OUTCOME" "$DETAIL"
if [[ "$OUTCOME" == "catch-up" ]]; then
    systemctl start --no-block agent-sessions.target \
        || die "'systemctl start --no-block agent-sessions.target' failed"
fi
