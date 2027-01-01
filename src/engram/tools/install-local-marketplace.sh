#!/usr/bin/env bash
# install-local-marketplace.sh — assembles a local ENGRAM plugin marketplace
# from build/plugin/ and optionally registers it with the host CLI.
#
# OUTPUT: $ENGRAM_HOME/marketplace/ (default ~/.engram/marketplace/)
#   .claude-plugin/
#     marketplace.json          marketplace manifest pointing at plugins/engram
#   plugins/
#     engram/                   = contents of build/plugin/ (the assembled plugin tree)
#       .mcp.json
#       plugin.json
#       server.py
#       bootstrap.py
#       launch-engram-server.sh
#       hooks/
#       skills/
#       agents/
#       ...
#
# Then runs `claude plugin marketplace add $ENGRAM_HOME/marketplace` for Claude
# Code targets. Codex targets are installed with `codex plugin add engram@engram-local`.
#
# USAGE:
#   bash tools/install-local-marketplace.sh [--help] [--skip-add] [--skip-build] [--target <claude-code|codex>]
#
# OPTIONS:
#   --help        Show this help and exit.
#   --skip-add    Assemble the marketplace tree but skip the
#                 `claude plugin marketplace add` step.
#   --skip-build  Skip the internal build-plugin.sh invocation entirely.
#                 Use this when the caller has already built build/plugin/ with
#                 the correct flags (e.g., migrate-to-plugin.sh Step 2) and you
#                 do not want this script to clobber that build with a flagless
#                 rebuild.  build/plugin/plugin.json must already exist.
#   --target T    Build target: claude-code (default) or codex.
#
# PRECONDITIONS:
#   - Repo cloned + this script run from the repo root.
#   - build/plugin/ already assembled via `bash tools/build-plugin.sh`. If it
#     doesn't exist, this script invokes build-plugin.sh first.
#   - Phase 0 prereqs done (venv at ~/.engram/venv/ with requirements
#     installed). This script does NOT install Python deps — see README.md.
#
# WHY A LOCAL MARKETPLACE?
#   Claude Code's `/plugin install <path>` slash command does NOT accept
#   raw local paths — it only resolves plugin references via a registered
#   marketplace. A "marketplace" in this context can be a LOCAL DIRECTORY
#   containing .claude-plugin/marketplace.json + plugins/<name>/. This
#   script assembles such a directory at $ENGRAM_HOME/marketplace/ so the
#   user can install via the canonical `/plugin install engram` once the
#   marketplace is registered.
#
# IDEMPOTENT: re-running cleans + reassembles the marketplace tree.
#
# EXIT CODES:
#   0   finished; nothing was left undone.
#   1   failed (an error line says why; a venv or embedding-model failure also exits 1).
#   2   ENGRAM_HOME is not an absolute path.
#   10  FINISHED, WITH ITEMS NOT DONE. The marketplace was assembled, but one or more steps were
#       skipped (the install_tier persist step refused to change config.json; a Codex agent file
#       could not be installed). The run does not stop at the first one: it collects them and ends
#       with a block that lists each item and what the user should do. Code 10 is not a "retry"
#       signal: running the installer again changes nothing until the cause in the block is fixed.
#       A caller shows the user that block; it does not loop on this code.

set -euo pipefail

# A RELATIVE ENGRAM_HOME is refused (alpha #3863): it would resolve against the calling process's cwd, a
# different home for every process. Unset or empty means unset; a leading ~ is expanded against $HOME and
# re-exported (~user is not expanded: it is not absolute, so it is refused). Checked before anything else
# runs; `return` covers a script that is sourced, `exit` one that is executed.
if [ -n "${ENGRAM_HOME-}" ]; then
    _eh_raw="$ENGRAM_HOME"
    case "$ENGRAM_HOME" in
        "~") ENGRAM_HOME="${HOME-}"; export ENGRAM_HOME ;;
        "~/"*) ENGRAM_HOME="${HOME-}/${ENGRAM_HOME#"~/"}"; export ENGRAM_HOME ;;
    esac
    case "$ENGRAM_HOME" in
        /*) ;;
        *)
            printf "ENGRAM_HOME must be an absolute path, got '%s'\n" "$_eh_raw" >&2
            unset _eh_raw
            return 2 2>/dev/null || exit 2 ;;
    esac
    unset _eh_raw
fi

log() { printf '[install-local-marketplace] %s\n' "$*"; }
die() { printf '[install-local-marketplace] ERROR: %s\n' "$*" >&2; exit 1; }

# Venv-provisioning failure flag + EXIT-trap surfacing. The installer has
# several early `exit 0` short-circuits (--skip-add, codex-not-found, the
# codex plugin path) that fire BEFORE the end of the script, so an end-of-
# script check would be unreachable from those paths. A runtime-requirements
# install failure (see the tier-aware venv block) must surface as a non-zero
# exit on EVERY path — a successful exit over a venv that can't start the
# server is the silent-broken-venv failure mode this PR exists to prevent
# (Lei, 2026-08-10). The trap catches all exits; it is a no-op when the
# venv block never flagged (the normal case).
_venv_fail=0

# The temp folder holding the pre-add snapshot of the user's Claude files (#4628); removed by the
# EXIT trap on every path. Empty when no snapshot was taken.
_cc_snap=""

# Items the run could not do. The run goes on past each one and ends with a block that lists them
# (see _report_not_done), then exits EXIT_NOT_DONE: neither a silent warning nor an abort half way.
EXIT_NOT_DONE=10
_not_done=""
_not_done_n=0
# not_done "<what was not done>" "<what the user should do about it>"
not_done() {
  _not_done_n=$((_not_done_n + 1))
  _not_done="${_not_done}  ${_not_done_n}. $1"$'\n'"     What to do: $2"$'\n'
}
_report_not_done() {
  [[ -n "${_not_done:-}" ]] || return 0
  log ""
  log "═══════════════════════════════════════════════════════════════════"
  log " ITEMS NOT DONE ($_not_done_n)"
  log "═══════════════════════════════════════════════════════════════════"
  log "The marketplace step finished, but these items were not done:"
  log ""
  # Strip the trailing newline here, not inside the heredoc: bash 3.2 does not expand $'\n' in a
  # heredoc body, so the list would end with an extra empty line there.
  local _nd_body="${_not_done%$'\n'}"
  while IFS= read -r _nd_line; do log "$_nd_line"; done <<EOF_ND
${_nd_body}
EOF_ND
  log ""
  log "Show this list to the user. Running the installer again does not fix an item until its cause is fixed."
  if [[ "${1:-0}" -eq 0 && "${_venv_fail:-0}" != "1" ]]; then
    log "Exit code $EXIT_NOT_DONE means: finished, with items not done."
  fi
}

# One EXIT trap for every path. The installer has several early `exit 0` short-circuits
# (--skip-add, codex-not-found, the codex plugin path) that fire BEFORE the end of the script, so an
# end-of-script check would be unreachable from those paths; the trap catches all exits.
_exit_trap() {
  local rc=$?
  if [[ -n "${_cc_snap:-}" ]]; then
    # `|| true`: under set -e a failed rm would abort this trap and change the exit code
    rm -rf "$_cc_snap" || true
  fi
  _report_not_done "$rc"
  if [[ "${_venv_fail:-0}" == "1" ]]; then
    log ""
    log "ERROR: venv runtime-requirements provisioning failed."
    log "       The MCP server may not start until the venv is repaired."
    log "       Re-run this installer to retry, or inspect the pip output above."
    exit 1
  fi
  if [[ "$rc" -eq 0 && -n "${_not_done:-}" ]]; then
    exit "$EXIT_NOT_DONE"
  fi
}
trap _exit_trap EXIT

usage() {
  cat <<'EOF'
Usage: bash tools/install-local-marketplace.sh [--help] [--skip-add] [--skip-build] [--target <claude-code|codex>] [--allow-branch] [--allow-untagged]

Assembles a local ENGRAM marketplace at $ENGRAM_HOME/marketplace/ from
build/plugin/. With --target claude-code it registers via `claude plugin marketplace add`;
with --target codex it installs via `codex plugin add engram@engram-local`.

Options:
  --help            Show this help and exit.
  --skip-add        Assemble but skip the `claude plugin marketplace add` step.
  --skip-build      Skip the internal build-plugin.sh invocation. Use when the
                    caller has already built build/plugin/ with the correct flags.
                    build/plugin/plugin.json must already exist.
  --target T        Build target to pass through when not using --skip-build:
                    claude-code (default) or codex.
  --allow-branch    Allow building from a PR/feature branch (overrides #794's guard; 'dev' and 'main' always allowed).
                    Use only for deliberate branch builds (e.g. metric-eval checkouts).
  --allow-untagged  Allow building from a commit that carries no deployable tag
                    (overrides the tag guard, #2586). Deployable tags are v* and
                    deploy/* at HEAD — the same set the health-snapshot versioning
                    gate (#2563) treats as the deployable predecessors. Use only for
                    a deliberate untagged deploy (e.g. certifying an unreleased
                    merge commit); .deployed-version records alpha_tag=none.

Exit codes:
  0    finished; nothing left undone.
  1    failed (an error line says why).
  10   finished, WITH ITEMS NOT DONE: the marketplace was assembled, but a step was skipped (the
       install_tier persist step refused to change config.json, or a Codex agent file could not
       be installed). The run ends with a block that lists each item and what to do. Show that
       block to the user. Code 10 is not a retry signal: running again fixes nothing until the
       cause in the block is fixed.

After running:
  $ENGRAM_HOME/marketplace/.claude-plugin/marketplace.json
  $ENGRAM_HOME/marketplace/plugins/engram/...

Then in a Claude Code session:
  /plugin install engram

Or for Codex:
  bash tools/install-local-marketplace.sh --target codex

To upgrade later:
  cd path/to/engram
  git pull
  bash tools/install-local-marketplace.sh    # builds + re-assembles, idempotent
  # then in Claude Code:
  /plugin marketplace update engram-local
  /plugin -> Installed -> engram plugin (not the MCP under it) -> Update now
  /mcp -> engram -> Reconnect
  # or in Codex:
  bash tools/install-local-marketplace.sh --target codex
EOF
  exit 0
}

SKIP_ADD=0
SKIP_BUILD=0
TARGET="claude-code"
ALLOW_BRANCH=0
ALLOW_UNTAGGED=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --help|-h) usage ;;
    --skip-add) SKIP_ADD=1; shift ;;
    --skip-build) SKIP_BUILD=1; shift ;;
    --allow-branch) ALLOW_BRANCH=1; shift ;;
    --allow-untagged) ALLOW_UNTAGGED=1; shift ;;
    --target)
      [[ $# -ge 2 ]] || die "--target requires a value: claude-code or codex"
      TARGET="$2"
      shift 2
      ;;
    --target=*) TARGET="${1#--target=}"; shift ;;
    *) die "Unknown argument: $1. Run with --help for usage." ;;
  esac
done
case "$TARGET" in
  claude-code|codex) ;;
  *) die "Invalid --target: $TARGET (expected claude-code or codex)" ;;
esac

_self="$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || echo "${BASH_SOURCE[0]}")"
# #4099: a bare `VAR="$(cmd)"` carries cmd's exit status, so under `set -e` a
# failing git (e.g. 128 "detected dubious ownership" on a checkout owned by
# another user) would exit the script HERE, silently, before the guard below
# could print anything. Test the assignment in an `if` so the guard is
# reachable; on failure re-run git once to capture its own words (no temp file).
_git_root_err=""
if ! REPO_ROOT="$(git -C "$(dirname "$_self")" rev-parse --show-toplevel 2>/dev/null)"; then
  REPO_ROOT=""
  _git_root_err="$(git -C "$(dirname "$_self")" rev-parse --show-toplevel 2>&1 || true)"
fi
if [ -z "$REPO_ROOT" ]; then
  echo "install-local-marketplace: ERROR — could not resolve repo root via git" >&2
  [ -z "$_git_root_err" ] || printf '%s\n' "$_git_root_err" >&2
  case "$_git_root_err" in
    *"dubious ownership"*)
      # git names the exact path it refused; fall back to the script's directory.
      _unsafe_path="$(printf '%s\n' "$_git_root_err" | sed -n "s/.*repository at '\([^']*\)'.*/\1/p" | sed -n '1p')"
      [ -n "$_unsafe_path" ] || _unsafe_path="$(dirname "$_self")"
      echo "install-local-marketplace: this checkout is owned by another user. To trust it, run:" >&2
      echo "    git config --global --add safe.directory '$_unsafe_path'" >&2
      ;;
  esac
  exit 1
fi
if [[ ! -f "$REPO_ROOT/src/engram/server.py" ]]; then
  die "Must be run from the repo root (expected src/engram/server.py at $REPO_ROOT/src/engram/server.py)"
fi

# Raw tags are diagnostics only. Authorization comes solely from the shared
# Python refresh-and-check wrapper below, so the shell and engine cannot drift.
DEPLOY_TAGS="$(git -C "$REPO_ROOT" tag --points-at HEAD 2>/dev/null | grep -E '^(v|deploy/)' || true)"

# Refresh is bounded inside refresh_and_check_deployable_tag_at() by Python's
# private POSIX fetch group, so seats need no timeout/gtimeout binary. A failed
# refresh still uses LOCAL cached origin/dev or origin/main refs; that does not
# prove current remote history (a remote force-rewind is not observable here).
# Parse before invoking the wrapper so malformed config never becomes an
# offline/local-ref authorization fallback.
# `${var:-default}` would silently turn an explicitly empty setting into the
# default.  Keep unset as the default but pass an empty supplied value to the
# validator so "missing number" is a loud configuration error.
if [[ "${ENGRAM_INSTALL_FETCH_TIMEOUT_SECS+x}" == "x" ]]; then
  FETCH_TIMEOUT_INPUT="$ENGRAM_INSTALL_FETCH_TIMEOUT_SECS"
else
  FETCH_TIMEOUT_INPUT="15"
fi
if ! FETCH_TIMEOUT_SECS="$(PYTHONPATH="$REPO_ROOT" python3 -c "
from src.build.engine.deploy_tag import parse_timeout_seconds
import sys
try:
    print(parse_timeout_seconds(sys.argv[1]))
except ValueError:
    sys.exit(2)
" "$FETCH_TIMEOUT_INPUT")"; then
  die "Invalid ENGRAM_INSTALL_FETCH_TIMEOUT_SECS '$FETCH_TIMEOUT_INPUT': expected a positive finite decimal with optional s/m/h/d suffix."
fi
DEPLOYABLE_TAG=""
if [[ -n "$DEPLOY_TAGS" ]] && ! DEPLOYABLE_TAG="$(PYTHONPATH="$REPO_ROOT" python3 -c "
from src.build.engine.deploy_tag import refresh_and_check_deployable_tag_at
import sys
print(refresh_and_check_deployable_tag_at(sys.argv[1], timeout=float(sys.argv[2])) or '')
" "$REPO_ROOT" "$FETCH_TIMEOUT_SECS")"; then
  die "Could not evaluate deployable tag after validating ENGRAM_INSTALL_FETCH_TIMEOUT_SECS."
fi

# #794 branch guard: refuse builds from PR/feature branches unless --allow-branch is set,
# OR HEAD is at a deployable tag that is merged history, or an accepted -rcN (#5213), (the #2586/#2711 exception above).
# Valid production branches: 'dev' (private dev source) and 'main' (public release branch).
# Every other branch — PR branches, feature branches, etc. — requires --allow-branch to override
# (or a deploy-tag checkout, which needs no flag at all).
CURRENT_BRANCH="$(git -C "$REPO_ROOT" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
if [[ "$CURRENT_BRANCH" != "dev" && "$CURRENT_BRANCH" != "main" && -z "$DEPLOYABLE_TAG" && $ALLOW_BRANCH -eq 0 ]]; then
  die "Source repo is on branch '$CURRENT_BRANCH', not 'dev' (private dev) or 'main' (public release). Building from a PR/feature branch can deploy unmerged code. Pass --allow-branch to override (e.g. for metric-eval checkouts), or check out a deployable tag (v*/deploy/*) that is merged into origin/dev or origin/main — no flag needed for that. A release-candidate tag vX.Y.Z-rcN is also deployable, when origin has that tag on this commit and HEAD is on origin/release/X.Y.Z (the tag's own version); if a candidate was refused, the 'deploy-tag: rc candidate ... refused' line printed above names the check that failed. Guard per #794 (tag exception per #2586/#2711, release-candidate tag per #5213)."
fi

# #2586/#3103 tag guard: refuse builds unless the shared wrapper confirms
# HEAD carries a deployable tag merged into locally available origin/dev or
# origin/main history — not merely "does a deployable-pattern tag point at
# HEAD" (DEPLOY_TAGS non-empty). Before
# #3103 this guard decided on DEPLOY_TAGS alone, independent of ancestry —
# so a same-named LOCAL tag on an unmerged/unpushed commit (e.g. a local
# 'dev' checkout with an unpushed child commit tagged v9.9.9) passed this
# guard even though the #794 guard's own shared-wrapper result,
# a few lines above, had already determined HEAD is NOT confirmed-merged —
# the shell and the engine's `cli run upgrade` path (which routes entirely
# through refresh_and_check_deployable_tag_at()) disagreed on exactly this
# case. Three distinct cases now, not two:
#   1. No tag at all (DEPLOY_TAGS empty) — refuse; "not a tagged commit".
#   2. Tag present AND confirmed ancestor (DEPLOYABLE_TAG non-empty) — proceed.
#   3. Tag present but NOT confirmed ancestor (genuinely unmerged/unpushed,
#      OR local tracked refs are absent/do not contain it) — refuse, but say so
#      accurately: the tag exists, it just isn't confirmed merged into
#      origin/dev/origin/main, so the guard doesn't claim "not a tagged
#      commit" when it plainly is.
#
# This sits before the --target dispatch so both Claude and Codex install
# paths get it — the guard lives in the script, not in the engram-upgrade
# skill (see #2586's issue body).
#
# TODO(#2586 follow-up): a future `--verify` mode (compare the deployed tree
# to the recorded tag's source) must apply the build's template substitution
# before diffing, or its first result on every seat is a false positive
# (start-engram-daemon.sh's {{PYTHON}} token is the concrete example Borges
# measured) — and it must name its baseline (the seat's own recorded
# alpha_tag, never the dev tip) in its own output, or a fully-consistent seat
# reads as drifted against the wrong reference.
ALPHA_UNTAGGED_OVERRIDE_FIRED=0
if [[ -z "$DEPLOYABLE_TAG" ]]; then
  SHORT_SHA="$(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)"
  NEAREST_TAG="$(git -C "$REPO_ROOT" describe --tags --abbrev=0 2>/dev/null || echo none)"
  if [[ -z "$DEPLOY_TAGS" ]]; then
    TAG_GUARD_MSG="HEAD ($SHORT_SHA) is not a tagged commit (deployable tags = v* and deploy/*; nearest by ancestry: $NEAREST_TAG). The health-snapshot versioning gate (engram-alpha#2563) treats tags as the deployable set; snapshots written from untagged code are invisible to it and can orphan your health history. Rebuild from a tag (git fetch --tags origin first if your tags are stale), or pass --allow-untagged to proceed anyway — the deploy log repeats this warning and .deployed-version records alpha_tag=none. Guard per #2586."
  else
    TAG_GUARD_MSG="HEAD ($SHORT_SHA) carries a deployable-looking tag ($DEPLOY_TAGS) but that tag is NOT confirmed to be merged into locally available origin/dev or origin/main (nearest by ancestry: $NEAREST_TAG) — treating HEAD as unconfirmed merged history, same as the #794 guard above. This can mean the tag is on genuinely unmerged/unpushed work, or that local tracked refs are absent or do not contain it. The health-snapshot versioning gate (engram-alpha#2563) treats CONFIRMED-merged tags as the deployable set; snapshots written from unconfirmed code are invisible to it and can orphan your health history. Push/merge this commit into origin/dev or origin/main and re-fetch (A release-candidate tag vX.Y.Z-rcN is also deployable, when origin has that tag on this commit and HEAD is on origin/release/X.Y.Z (the tag's own version); if a candidate was refused, the 'deploy-tag: rc candidate ... refused' line printed above names the check that failed.), or pass --allow-untagged to proceed anyway — the deploy log repeats this warning and .deployed-version records alpha_tag=none. Guard per #2586/#3103."
  fi
  if [[ $ALLOW_UNTAGGED -eq 0 ]]; then
    die "$TAG_GUARD_MSG"
  else
    log "WARNING: $TAG_GUARD_MSG"
    ALPHA_UNTAGGED_OVERRIDE_FIRED=1
  fi
  ALPHA_TAG="none"
else
  ALPHA_TAG="$DEPLOYABLE_TAG"
  log "Deployable tag(s) at HEAD: $ALPHA_TAG"
fi

# "clean" or "dirty": the one read of the working tree, used for alpha_dirty in .deployed-version
# AND (#5061) for the build-epoch decision before the build. Untracked files do not count.
# Fail closed (#5085): a `git status` that exits non-zero prints nothing, which must not read as
# clean, so the exit status is checked as well as the output.
_worktree_state() {
  local _status_out
  if ! _status_out="$(git -C "$REPO_ROOT" status --porcelain --untracked-files=no 2>/dev/null)"; then
    printf 'dirty\n'
  elif [[ -n "$_status_out" ]]; then
    printf 'dirty\n'
  else
    printf 'clean\n'
  fi
}

ENGRAM_HOME="${ENGRAM_HOME:-$HOME/.engram}"
MARKETPLACE_ROOT="$ENGRAM_HOME/marketplace"
PLUGIN_SRC="${ENGRAM_BUILD_DIR:-$REPO_ROOT/build/plugin}"

# Build the plugin tree unless --skip-build was passed.
#
# When called standalone (no --skip-build), read $ENGRAM_HOME/config.json for
# install_tier and pass the matching flag to build-plugin.sh.
# This mirrors the build_flags pattern in migrate-to-plugin.sh (step2_install_plugin)
# and makes this script self-sufficient: any caller gets a config-correct build
# rather than a silent convenience default.
#
# When called with --skip-build (e.g., from migrate-to-plugin.sh after it has
# already run build-plugin.sh with the correct flags), the existing build/plugin/
# tree is used directly — no second flagless rebuild that would clobber the first.
if [[ $SKIP_BUILD -eq 1 ]]; then
  log "Skipping build-plugin.sh invocation (--skip-build)"
else
  # Assemble build flags from config.json (same pattern as migrate-to-plugin.sh).
  build_flags=()
  _cfg="$ENGRAM_HOME/config.json"
  if [[ -f "$_cfg" ]]; then
    # Read install_tier via python3, not jq (#2955) — python3 is
    # already a hard requirement of this script (see the config-persist block
    # below), so there is nothing left to require a system jq binary for.
    # The value is printed as one stdout line. On ANY parse error this block
    # prints a clear message to stderr and exits non-zero — the same
    # fail-loud contract the old jq path got for free from `set -e`, just
    # with a cleaner message than a raw traceback.
    # PORTABILITY LANDMINE (#2979): bash 3.2 (macOS's system bash) requires an
    # EVEN total count of literal ' characters across this heredoc's body when
    # the heredoc is nested in a $(...) command substitution like this one --
    # an odd count (even from an English apostrophe in a comment!) desyncs
    # bash 3.2's naive quote-balance scan for the substitution's closing paren
    # and produces a spurious syntax error dozens of lines later. Count single
    # quotes before adding/editing any comment or string inside this heredoc.
    if ! _tier_out="$(python3 - "$_cfg" <<'PY'
import json, sys
path = sys.argv[1]
try:
    with open(path) as f:
        d = json.load(f)
    if not isinstance(d, dict):
        raise ValueError(f"expected a JSON object at the top level, got {type(d).__name__}")
    # #2965: the TOP LEVEL was type-checked above; the VALUES were not, so a
    # well-formed config with a wrong-typed value (install_tier: 0, an int
    # whose str() is non-empty) silently passed the `-z` fallback check
    # further down and dropped dev requirements with no signal --
    # exactly the outcome issue #2951 says absence should never
    # produce. Reject a present-but-wrong-typed value the same fail-loud way
    # a malformed file is already rejected, rather than let it degrade to a
    # convenience default.
    # Match jq install_tier // empty semantics: only null/missing falls back
    # to empty -- an already-empty-string value passes through as itself.
    tier = d.get("install_tier")
    if tier is not None and tier is not False and not isinstance(tier, str):
        raise ValueError(f"install_tier must be a string (or null/absent/false), got {type(tier).__name__}: {tier!r}")
    if tier is None or tier is False:
        tier = ""
    # Reviewer catch (#2958, Mira): this block hands tier to bash as a
    # stdout line, split via `sed -n '1p'` (see below) --
    # unlike the old single-jq-argument path, a value containing an embedded
    # newline is silently split across MULTIPLE lines and the sed split then
    # truncates it to just its first line, with everything after the
    # newline dropped from the pipeline with no error. Reject it here
    # instead, matching the fail-loud contract already used above. `tier` is
    # a raw string straight out of config.json, so it is the value at risk.
    if "\n" in tier:
        raise ValueError(
            "install_tier must not contain a newline "
            f"(got {tier!r})"
        )
except Exception as e:
    # Reviewer-fairy round 1 (#2955): the ORIGINAL version of this block only
    # wrapped the open()+json.load() call, so a syntactically-valid-but-wrong-
    # shape config (e.g. a bare JSON array or string at the top level) still
    # aborted the script (d.get() raised AttributeError, uncaught, non-zero
    # exit -- fail-loud held) but with a raw Python traceback instead of this
    # clean one-line message. Widened to cover every failure mode with the
    # SAME message, matching the safety property this whole block exists for.
    print(f"[install-local-marketplace] ERROR: failed to parse {path}: {e}", file=sys.stderr)
    sys.exit(1)
print(tier)
PY
    )"; then
      exit 1
    fi
    _tier="$(printf '%s\n' "$_tier_out" | sed -n '1p')"
    [[ -n "$_tier" ]] && build_flags+=("--tier" "$_tier")
  fi
  build_flags+=("--target" "$TARGET")
  # build-plugin.sh (tools/engine/cli.py) carries its OWN independent #794
  # branch guard, unrelated to the one above — passing our local tag/ancestor
  # exception here too (not just $ALLOW_BRANCH) is what actually makes a
  # deploy-tag checkout build end-to-end without --allow-branch; otherwise
  # this guard would pass while the engine's own guard still refuses one
  # call downstream. #2711.
  [[ $ALLOW_BRANCH -eq 1 || -n "$DEPLOYABLE_TAG" ]] && build_flags+=("--allow-branch")
  # Mirror: forward --allow-untagged too, for the same #2711-class reason —
  # cli.py build's own #3092 tag guard is independent of this script's
  # #2586 guard above, so the override must be forwarded explicitly or an
  # explicit --allow-untagged deploy fails one call downstream.
  [[ $ALLOW_UNTAGGED -eq 1 ]] && build_flags+=("--allow-untagged")
  # ── Build epoch (#5061, #4327) ─────────────────────────────────────────────
  # A reproducible build stamp (SOURCE_DATE_EPOCH = HEAD's committer time) only where the content
  # is a signed, clean tag: the tag guard confirmed a deployable tag (v* / deploy/*), HEAD IS that
  # tag's commit, the tree is clean (read as alpha_dirty reads it, below, but before the build),
  # and no override flag was passed. Development rebuilds keep the clock stamp, so each one has a
  # unique version. A value the caller already set is kept: it lands in the built version string,
  # so a wrong one changes the digest and shows as a mismatch at the gate, never silently.
  # The variable is handed to the build call ONLY (never exported here): no later step sees it.
  _epoch_ok=0
  if [[ $ALLOW_UNTAGGED -eq 0 && $ALLOW_BRANCH -eq 0 && -n "$DEPLOYABLE_TAG" && "$(_worktree_state)" == "clean" ]]; then
    _head_oid="$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || true)"
    if [[ -n "$_head_oid" ]]; then
      # DEPLOYABLE_TAG is the wrapper's comma-joined, sorted list; every tag must peel to HEAD.
      # (`git tag --points-at` already peels, so this re-check is defence in depth.)
      _all_peel=1
      IFS=, read -r -a _epoch_tags <<<"$DEPLOYABLE_TAG"
      for _epoch_tag in "${_epoch_tags[@]}"; do
        _tag_oid="$(git -C "$REPO_ROOT" rev-parse "refs/tags/${_epoch_tag}^{}" 2>/dev/null || true)"
        [[ "$_tag_oid" == "$_head_oid" ]] || _all_peel=0
      done
      _epoch_ok=$_all_peel
    fi
  fi
  _build_env=()
  if [[ -n "${SOURCE_DATE_EPOCH-}" ]]; then
    log "build epoch: $SOURCE_DATE_EPOCH (from the caller's SOURCE_DATE_EPOCH)"
  elif [[ $_epoch_ok -eq 1 ]]; then
    _build_epoch="$(git -C "$REPO_ROOT" log -1 --format=%ct HEAD)"
    log "build epoch: $_build_epoch (committer time of $DEPLOYABLE_TAG)"
    _build_env=("SOURCE_DATE_EPOCH=$_build_epoch")
  else
    log "build epoch: none (not a clean confirmed deploy tag; the build uses the clock)"
  fi
  log "Building plugin tree (target: $TARGET, flags: ${build_flags[*]:-none})"
  env ${_build_env[@]+"${_build_env[@]}"} bash "$REPO_ROOT/tools/build-plugin.sh" ${build_flags[@]+"${build_flags[@]}"}
fi

if [[ ! -f "$PLUGIN_SRC/plugin.json" ]]; then
  die "$PLUGIN_SRC/plugin.json missing — build-plugin.sh did not assemble correctly"
fi

if [[ $SKIP_BUILD -eq 1 ]]; then
  if [[ ! -f "$PLUGIN_SRC/platform.json" ]]; then
    die "--skip-build cannot verify target: $PLUGIN_SRC/platform.json missing. Rebuild with tools/install-local-marketplace.sh --target $TARGET or pass a build tree with platform.json."
  fi
  BUILT_TARGET="$(python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('platform',''))" "$PLUGIN_SRC/platform.json")"
  if [[ "$BUILT_TARGET" != "$TARGET" ]]; then
    die "--skip-build target mismatch: $PLUGIN_SRC/platform.json is '$BUILT_TARGET' but --target is '$TARGET'. Rebuild with tools/install-local-marketplace.sh --target $TARGET or pass the matching --target."
  fi
fi

log "Cleaning $MARKETPLACE_ROOT"
rm -rf "$MARKETPLACE_ROOT"
mkdir -p "$MARKETPLACE_ROOT/.claude-plugin"
mkdir -p "$MARKETPLACE_ROOT/plugins/engram"

log "Copying $PLUGIN_SRC/ -> $MARKETPLACE_ROOT/plugins/engram/"
cp -a "$PLUGIN_SRC/." "$MARKETPLACE_ROOT/plugins/engram/"

PLUGIN_VERSION="$(python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('version','0.1.0'))" "$PLUGIN_SRC/plugin.json")"

# #5182: list the self-reload mod (a Claude Code mod nested in the built tree) as a second
# plugin, switched off. The installer writes no enabled value, pluginConfigs or enabledPlugins
# entry for it: a person installs it and sets Enabled. SELFRELOAD_ENTRY is empty (and the
# manifest bytes unchanged) when the folder is absent or the target is not claude-code.
SELFRELOAD_ENTRY=""
SELFRELOAD_MANIFEST="$MARKETPLACE_ROOT/plugins/engram/tools/engram-selfreload/.claude-plugin/plugin.json"
if [[ "$TARGET" == "claude-code" && -f "$SELFRELOAD_MANIFEST" ]]; then
  SELFRELOAD_VERSION="$(python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('version','0.1.0'))" "$SELFRELOAD_MANIFEST")"
  SELFRELOAD_ENTRY=",
    {
      \"name\": \"engram-selfreload\",
      \"description\": \"ENGRAM self-reload mod (#4327): agent-run upgrade steps. Off until a person switches it on.\",
      \"source\": \"./plugins/engram/tools/engram-selfreload\",
      \"version\": \"$SELFRELOAD_VERSION\",
      \"category\": \"development\",
      \"author\": {
        \"name\": \"engram-agents\"
      }
    }"
fi

log "Writing $MARKETPLACE_ROOT/.claude-plugin/marketplace.json (engram@${PLUGIN_VERSION})"
cat > "$MARKETPLACE_ROOT/.claude-plugin/marketplace.json" <<EOF
{
  "\$schema": "https://json.schemastore.org/claude-code-marketplace.json",
  "name": "engram-local",
  "version": "1.0.0",
  "description": "Local ENGRAM plugin marketplace assembled from build/plugin/ by tools/install-local-marketplace.sh",
  "owner": {
    "name": "engram-agents"
  },
  "plugins": [
    {
      "name": "engram",
      "description": "ENGRAM - Protocol-governed knowledge graph memory for Claude Code agents",
      "source": "./plugins/engram",
      "version": "$PLUGIN_VERSION",
      "category": "development",
      "author": {
        "name": "engram-agents"
      },
      "homepage": "https://github.com/engram-agents/engram",
      "tags": ["memory", "knowledge-graph", "mcp", "agent", "epistemics"]
    }$SELFRELOAD_ENTRY
  ]
}
EOF

if ! python3 -c "import json; json.load(open('$MARKETPLACE_ROOT/.claude-plugin/marketplace.json'))" 2>/dev/null; then
  die "marketplace.json failed JSON parse"
fi

log "Marketplace assembled at $MARKETPLACE_ROOT"

# ── Version marker ─────────────────────────────────────────────────────────────
# Refresh ~/.engram/.deployed-version (under $ENGRAM_HOME) so the plugin path maintains the same
# forensics anchor the retired scatter upgrader (deploy.sh) kept (which commit
# is my running code from?). Without this the marker goes stale after every
# plugin upgrade — the engram-upgrade skill's change-set review
# (deployed..target) and post-upgrade verification both anchor on it. Same
# format the scatter-era writer used.
# Capture the OLD sha BEFORE overwriting the marker — used below to detect
# whether src/engram/hooks/hooks.json changed in this upgrade (/reload-plugins re-reads it; #3268).
OLD_ALPHA_SHA="$(grep '^alpha_sha=' "$ENGRAM_HOME/.deployed-version" 2>/dev/null | cut -d= -f2- || true)"
ALPHA_SHA="$(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)"
ALPHA_BRANCH="$(git -C "$REPO_ROOT" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
ALPHA_DIRTY="$(_worktree_state)"
{
  printf 'alpha_sha=%s\n' "$ALPHA_SHA"
  printf 'alpha_branch=%s\n' "$ALPHA_BRANCH"
  printf 'alpha_tag=%s\n' "$ALPHA_TAG"
  if [[ $ALPHA_UNTAGGED_OVERRIDE_FIRED -eq 1 ]]; then
    printf 'alpha_untagged_override=1\n'
  fi
  printf 'alpha_dirty=%s\n' "$ALPHA_DIRTY"
  printf 'deployed_at=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  printf 'deployed_from=%s\n' "$REPO_ROOT"
} > "$ENGRAM_HOME/.deployed-version"
log "Version marker refreshed: $ENGRAM_HOME/.deployed-version (alpha_sha=$ALPHA_SHA)"

# ── Stale long-lived processes (#3938) ───────────────────────────────────────
# The install restarts nothing: the engramd owner and the surface daemon keep running the code they
# started with. Right after an install every running process is older than the deploy BY
# CONSTRUCTION, so this is informational (exit 0 always) and can never fail the install; the gate
# that fails is check_stale_processes.py without --informational, run by the engram-upgrade skill
# after the restarts. A missing or crashing tool costs one warning line.
_stale_tool="$(dirname "$_self")/check_stale_processes.py"
if [[ -f "$_stale_tool" ]] && command -v python3 &>/dev/null; then
  log "Long-lived processes that still run pre-deploy code (restart each one named STALE; see the engram-upgrade skill):"
  if ! ENGRAM_HOME="$ENGRAM_HOME" python3 "$_stale_tool" --informational 2>&1 | sed 's/^/[install-local-marketplace]   /'; then
    log "WARNING: check_stale_processes.py could not run; restart the engramd owner and the surface daemon by hand (engram-upgrade skill)."
  fi
else
  log "WARNING: check_stale_processes.py not found beside this script; restart the engramd owner and the surface daemon by hand (engram-upgrade skill)."
fi

# ── Persist install choices to config.json (bug 4, #1244) ────────────────────
# Write install_tier back to config.json so the next upgrade
# can read them without the user needing to re-specify explicit flags.
# Only runs in the non-skip-build path: --skip-build callers managed their own
# flags and their choices are not visible here.
if [[ $SKIP_BUILD -eq 0 ]] && [[ -n "${_cfg:-}" ]] && [[ -f "${_cfg}" ]] && command -v python3 &>/dev/null; then
  # The write goes through the one file guard of this checkout (MERGE class: install_tier is the
  # one key written, every other key keeps its value and order, a changed file is backed up
  # first, an unchanged one is not touched, a file that does not parse is refused and left as is).
  # A refusal does not stop the run and is not hidden: it is collected as an item NOT done and
  # listed in the block at the end of the run (exit code 10). The tier is only remembered for the
  # next upgrade, so nothing else depends on it. The reason line is kept (stderr) for that block.
  _persist_err="$(mktemp "${TMPDIR:-/tmp}/install-local-marketplace-persist.XXXXXX")"
  # Exit codes of the block: 0 saved or nothing to do; 1 refused (file untouched, or its old contents
  # put back); 3 refused and the put-back failed too, so the file may be incomplete. The sentence in
  # the block at the end follows the code, because "left exactly as it was" is false for 3.
  _persist_rc=0
  python3 - "${_cfg}" "${_tier:-}" "$REPO_ROOT/src/engram" 2>"$_persist_err" <<'PY' || _persist_rc=$?
import sys
path, tier, guard_dir = sys.argv[1], sys.argv[2], sys.argv[3]
if not tier:
    sys.exit(0)
sys.dont_write_bytecode = True
sys.path.insert(0, guard_dir)
import engram_file_guard as fg
from pathlib import Path
try:
    result = fg.apply_merge(Path(path), {'install_tier': tier}, filename='config.json')
except fg.WriteRefused as exc:
    # The guard says which state the file is in; this line must not claim more than that.
    if exc.outcome == 'may_be_incomplete':
        print(f"[install-local-marketplace] config.json may be incomplete: {exc}", file=sys.stderr)
        sys.exit(3)
    if exc.outcome == 'restored':
        print(f"[install-local-marketplace] config.json write failed and its previous contents were put back: {exc}", file=sys.stderr)
        sys.exit(1)
    print(f"[install-local-marketplace] config.json left unchanged: {exc}", file=sys.stderr)
    sys.exit(1)
except (fg.MergeRefused, OSError, SystemExit) as exc:
    print(f"[install-local-marketplace] config.json left unchanged: {exc}", file=sys.stderr)
    sys.exit(1)
if result != 'unchanged':
    print(f"[install-local-marketplace] config.json updated: install_tier={tier}")
PY
  if [[ $_persist_rc -eq 0 ]]; then
    cat "$_persist_err" >&2
  elif [[ $_persist_rc -eq 3 ]]; then
    cat "$_persist_err" >&2
    not_done "install_tier may not have been saved to ${_cfg} ($(tail -n 1 "$_persist_err" | sed 's/^\[install-local-marketplace\] //')). The file may be incomplete." \
             "restore that file from the backup named above, then run this installer again; until then the next upgrade does not remember the tier."
  else
    cat "$_persist_err" >&2
    not_done "install_tier was not saved to ${_cfg} ($(tail -n 1 "$_persist_err" | sed 's/^\[install-local-marketplace\] //')). The file was left exactly as it was." \
             "fix that file, or move it aside, then run this installer again; until then the next upgrade does not remember the tier."
  fi
  rm -f "$_persist_err"
fi

# ── Tier-aware venv provisioning (Lei 2026-08-10, #576/#578) ──────────────────
# Keep the runtime venv's installed packages in sync with the chosen install
# tier on EVERY install/upgrade, so a new release that adds a dependency
# auto-installs it instead of leaving the user's venv broken after upgrade
# (Lei, 2026-08-10: "making the venv updated with the tier config in every
# upgrade is actually the desired behavior").
#
# The venv lives at ~/.engram/venv/ — canonical since #578's plugin port
# colocated all engram state under ENGRAM_HOME=~/.engram (per #576). The
# pre-plugin ~/.engram-venv hyphen path was retired then; agent-bootstrap now
# creates the venv at the same slash path.
#
# All tiers need the runtime requirements (fastmcp etc.) to run the server;
# the dev tier additionally installs requirements-dev.txt (runtime + pytest)
# so the local test runner (tools/run-all-tests.sh --engram-only) works out
# of the box. `pip install -r` is a no-op when the installed versions already
# satisfy the spec, so re-running on every upgrade is cheap and safe. Runs
# for --skip-build callers too: a venv kept in sync is independent of whether
# this run rebuilt the plugin tree.
_ENGRAM_VENV_PY="$HOME/.engram/venv/bin/python"

# #4103: pre-warm the embedding model so the MCP server does not die at its first
# start (server.py refuses to start with the model uncached). Everything model-
# related comes from the runtime in the plugin tree just assembled, never from a
# string here: the model name from engram_core._get_embedding_config (falling back
# to its DEFAULT_EMBEDDING_MODEL), "already cached" from server._embedding_cache_status
# (the server's own startup predicate), the download through
# engram_core._embedder._load_model (same kwargs as the server), and success is
# reported only if that same predicate is True AFTER the load. HF_HOME and
# HF_HUB_CACHE pass through untouched; this runs as the installing user, so the
# cache it fills is the one the server will read. A path-shaped model name is never
# downloaded. Any failure sets _venv_fail so every exit path exits non-zero.
# The snippet is a plain stdin heredoc (not $(...)-nested), so the #2979 quote-parity
# landmine does not apply to it.
_prewarm_embedding_model() {
  local _plugin_dir="$MARKETPLACE_ROOT/plugins/engram"
  local _rc=0
  ENGRAM_HOME="$ENGRAM_HOME" "$_ENGRAM_VENV_PY" - "$_plugin_dir" "$_ENGRAM_VENV_PY" <<'PY' || _rc=$?
import os
import sys

plugin_dir, venv_py = sys.argv[1], sys.argv[2]
TAG = "[install-local-marketplace] "


def say(msg):
    print(TAG + msg, flush=True)


def cache_dir():
    for var in ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE"):
        if os.environ.get(var):
            return os.environ[var]
    if os.environ.get("HF_HOME"):
        return os.path.join(os.environ["HF_HOME"], "hub")
    try:
        from huggingface_hub import constants
        return str(constants.HF_HUB_CACHE)
    except Exception:
        return os.path.join(os.path.expanduser("~"), ".cache", "huggingface", "hub")


def remedy(model):
    # The server's own helper: a pinned model is fetched by the loader's
    # pinned path, an unpinned one by name (a by-name fetch would not satisfy
    # the pinned cache check).
    helper = getattr(server, "_embedding_prewarm_command", None)
    if helper is not None:
        return helper(model)
    import shlex
    return (
        shlex.quote(venv_py) + " -c "
        + shlex.quote("from sentence_transformers import SentenceTransformer; "
                      + "SentenceTransformer(" + repr(model) + ")")
    )


sys.path.insert(0, plugin_dir)
try:
    import engram_core as core
    import server
except Exception as exc:
    say("ERROR: pre-warm cannot import the runtime from " + plugin_dir + ": "
        + type(exc).__name__ + ": " + str(exc))
    say("       The venv may be missing runtime packages; re-run this installer after fixing the pip output above.")
    sys.exit(3)

model = core._get_embedding_config().get("model", core.DEFAULT_EMBEDDING_MODEL)

if server._embedding_cache_status(model):
    say("pre-warm: " + model + " already cached under " + cache_dir())
    sys.exit(0)

if server._looks_like_local_model_path(model):
    say("ERROR: pre-warm: embedding model path " + model + " does not exist or is not a usable model directory;")
    say("       a path is never downloaded. Fix embedding.model in config.json (an absolute path with modules.json or config.json).")
    sys.exit(4)

say("embedding model " + model + " is not cached under " + cache_dir() + "; downloading once")
core._embedder._load_model(model)
if core._embedder._model is None:
    say("ERROR: pre-warm: could not download embedding model " + model + " (cache dir tried: " + cache_dir() + ").")
    say("       The MCP server will not start until it is cached. With network access, run:")
    say("         " + remedy(model))
    sys.exit(5)
# The loader succeeding is not the server's start-up test: re-ask the server's own predicate.
if not server._embedding_cache_status(model):
    say("ERROR: pre-warm: could not download embedding model " + model + " (cache dir tried: " + cache_dir() + ").")
    say("       The model loaded but is not where the server looks (for example SENTENCE_TRANSFORMERS_HOME is set),")
    say("       so the MCP server would still refuse to start. Unset it, or fill the server's cache with:")
    say("         " + remedy(model))
    sys.exit(5)
say("pre-warm: " + model + " downloaded to " + cache_dir())
PY
  if [[ $_rc -ne 0 ]]; then
    log "WARN: embedding model pre-warm failed (continuing install; will exit non-zero)"
    _venv_fail=1
  fi
}

if [[ -f "$_ENGRAM_VENV_PY" ]] && command -v python3 &>/dev/null; then
  # #2951: these two reads used to swallow ANY parse failure and silently
  # resolve to convenience, dropping the dev/forum
  # requirements with no signal. Fail loud instead, matching the
  # _tier_out block's contract above (#2955/#2958) -- absence of the
  # value means "something is wrong", never "convenience".
  # A well-formed config that simply omits install_tier (or has it as
  # null) still resolves to empty string here, exactly like the sibling
  # block, so the existing `[[ -z ... ]] && _eff_tier="convenience"` line
  # below keeps doing the legitimate-default job -- only a parse/type
  # failure takes the new sys.exit(1) path. Kept as TWO separate python3
  # calls (not merged into one heredoc like the _ma_tier_out block) --
  # deliberate minimal-diff scope: this fix makes the existing two calls
  # fail loud, it does not restructure them.
  # #4100: a MISSING config.json is the fresh-install default (the earlier
  # build-flag read treats it the same way), not a parse failure -- a
  # bootstrap-spawned seat has this venv before any config exists. Only a
  # PRESENT file goes through the fail-loud reads below, so #2951/#2965's
  # "a parse/type failure is never silently the default" is unchanged.
  if [[ ! -e "$ENGRAM_HOME/config.json" && ! -L "$ENGRAM_HOME/config.json" ]]; then
    log "$ENGRAM_HOME/config.json does not exist yet (fresh install): using the fresh-install default (tier convenience) for venv provisioning"
    _eff_tier="convenience"
  else
  if ! _eff_tier="$(python3 -c "import json,sys
path = sys.argv[1]
try:
    with open(path) as f:
        d = json.load(f)
    if not isinstance(d, dict):
        raise ValueError('expected a JSON object at the top level, got ' + type(d).__name__)
    tier = d.get('install_tier')
    # #2965: reject a present-but-wrong-typed value (e.g. an int/list/dict)
    # instead of letting it fall through non-empty and silently defeat the
    # [[ -z ... ]] && _eff_tier=convenience fallback below.
    if tier is not None and tier is not False and not isinstance(tier, str):
        raise ValueError('install_tier must be a string (or null/absent/false), got ' + type(tier).__name__ + ': ' + repr(tier))
    if tier is None or tier is False:
        tier = ''
except Exception as e:
    print('[install-local-marketplace] ERROR: failed to parse ' + path + ': ' + str(e), file=sys.stderr)
    sys.exit(1)
print(tier)
" "$ENGRAM_HOME/config.json")"; then
    exit 1
  fi
  [[ -z "$_eff_tier" ]] && _eff_tier="convenience"
  fi
  _runtime_req="$REPO_ROOT/requirements/requirements.txt"
  if [[ -f "$_runtime_req" ]]; then
    log "Provisioning venv at $HOME/.engram/venv (tier: $_eff_tier)"
    # A failed RUNTIME-requirements install leaves the MCP server unable to
    # start — the exact "broken venv after upgrade" this block exists to
    # prevent. We let the rest of the install complete (marketplace + hooks
    # are already assembled) but flag it so the script exits non-zero at the
    # end — unattended/cron upgrades key on exit code and would otherwise
    # report success over a broken server (Lei, 2026-08-10).
    if "$_ENGRAM_VENV_PY" -m pip install --quiet -r "$_runtime_req"; then
      # Only after the runtime packages are in (#4103): pre-warm the embedding model.
      _prewarm_embedding_model
    else
      log "WARN: venv runtime-requirements install failed (continuing install; will exit non-zero)"
      _venv_fail=1
    fi
  fi
  if [[ "$_eff_tier" == "dev" ]]; then
    _dev_req="$REPO_ROOT/requirements/requirements-dev.txt"
    if [[ -f "$_dev_req" ]]; then
      log "Dev tier: installing test dependencies into $HOME/.engram/venv"
      # A failed DEV-requirements install (pytest etc.) only breaks the local
      # test runner — the server still runs on the runtime reqs above. Failing
      # the whole install over a missing test dep would block a working
      # server update, so this is WARN-and-continue only (NOT flagged).
      "$_ENGRAM_VENV_PY" -m pip install --quiet -r "$_dev_req" \
        || log "WARN: venv dev-requirements install failed (continuing; server still runs)"
    fi
  fi
  if [[ "$_eff_tier" == "dev" ]]; then
    _forum_req="$REPO_ROOT/src/forum/requirements.txt"
    if [[ -f "$_forum_req" ]]; then
      log "Dev tier: installing forum package dependencies into $HOME/.engram/venv"
      # A failed FORUM-requirements install (Flask, bleach, beautifulsoup4,
      # html5lib, markdown-it-py, sentence-transformers, huggingface_hub,
      # sqlite-vec) only affects local forum-test collection (src/forum/tests/)
      # — the server still runs on the runtime reqs above. Failing the whole
      # install over a missing forum-test dep would block a working server
      # update, so this is WARN-and-continue only (NOT flagged), matching the
      # dev-requirements install above.
      "$_ENGRAM_VENV_PY" -m pip install --quiet -r "$_forum_req" \
        || log "WARN: venv forum-requirements install failed (continuing; server still runs)"
    else
      # #2951 (Kepler, folded into the same rc2 item): a missing forum-
      # requirements file used to silently no-op with zero log output,
      # unlike the install-failed case above which does WARN. A
      # dev-tier seat with no forum requirements file is a real gap
      # (forum tests silently unrunnable), so surface it the same way.
      log "WARN: dev tier but $_forum_req not found -- forum/coordination package dependencies were not installed (continuing; server still runs, forum tooling may be unavailable)"
    fi
  fi
fi

# ── Hook-registration-change detection ────────────────────────────────────────
# /mcp reconnect reloads the MCP server but NOT the hook registration;
# /reload-plugins re-reads it in-session (measured for an addition, #1892,
# and a removal, #3265 — one seat each).  A full Claude Code restart is the
# fallback only if a registration demonstrably does not take effect (a
# removed hook that still errors on a dangling file, an added hook that does
# not fire).  Wording corrected by #3268; the old banner said MUST restart.
if [[ -n "$OLD_ALPHA_SHA" ]] && git -C "$REPO_ROOT" cat-file -e "${OLD_ALPHA_SHA}^{commit}" 2>/dev/null && ! git -C "$REPO_ROOT" diff --quiet "$OLD_ALPHA_SHA" HEAD -- src/engram/hooks/hooks.json 2>/dev/null; then
  echo ""
  echo "  ⚠️  HOOK REGISTRATION CHANGED in this upgrade."
  echo "      Run /reload-plugins (after /plugin marketplace update) to re-read the hook set;"
  echo "      /mcp reconnect alone reloads the MCP server, not the hook registration."
  echo "      Restart Claude Code fully only if a hook demonstrably does not take effect"
  echo "      (a removed hook still erroring, or an added hook not firing)."
  echo ""
fi

if [[ $SKIP_ADD -eq 1 ]]; then
  log "Skipping host CLI marketplace registration (--skip-add)"
  if [[ "$TARGET" == "codex" ]]; then
    log "To install in Codex: codex plugin add engram@engram-local"
  else
    log "To register manually: claude plugin marketplace add $MARKETPLACE_ROOT"
    log "Then in a Claude Code session: /plugin install engram"
  fi
  exit 0
fi

if [[ "$TARGET" == "codex" ]]; then
  if ! command -v codex >/dev/null 2>&1; then
    log "WARN: 'codex' not on PATH - cannot install the plugin automatically"
    log "      Run manually in Codex: codex plugin add engram@engram-local"
    exit 0
  fi

  CODEX_HOME="${CODEX_HOME:-$HOME/.codex}"
  # Normalize lexically (rather than resolving symlinks) before trusting the
  # hook-provided cache root.  The compat cleanup below may remove and replace
  # OLD_CODEX_PLUGIN_CACHE_DIR, so it must only ever receive a direct child of
  # this plugin's versioned cache directory.
  # PORTABILITY LANDMINE (#2979): this heredoc is $(...)-nested like the one at
  # line 343 -- keep the total literal ' count across its body EVEN or bash 3.2
  # breaks with a spurious syntax error dozens of lines later. See line 343's
  # full comment for why.
  CODEX_CACHE_PARENT="$(python3 - "$CODEX_HOME/plugins/cache/engram-local/engram" <<'PY'
import os
import sys
print(os.path.abspath(os.path.normpath(sys.argv[1])))
PY
)"

  # Resolve the active cache path BEFORE `codex plugin add`.  Codex may remove
  # that directory while replacing its versioned cache, so discovering only
  # after the add leaves no path to preserve for hooks in this live session.
  # Prefer the hook-provided root when it is a direct child of this plugin's
  # cache; otherwise, fall back to the newest development cache directory.
  # A raw prefix check would accept traversal or nested paths and let the
  # compat cleanup modify paths outside that set.  Plain release caches are
  # not eligible fallbacks because this cleanup replaces its selected path.
  OLD_CODEX_PLUGIN_CACHE_DIR=""
  if [[ -n "${CLAUDE_PLUGIN_ROOT:-}" ]]; then
    # Same $(...)-nested-heredoc landmine as line 714/343 (#2979) -- keep the
    # literal ' count in this body EVEN.
    NORMALIZED_CLAUDE_PLUGIN_ROOT="$(python3 - "$CLAUDE_PLUGIN_ROOT" <<'PY'
import os
import sys
print(os.path.abspath(os.path.normpath(sys.argv[1])))
PY
)"
    if [[ "$(dirname "$NORMALIZED_CLAUDE_PLUGIN_ROOT")" == "$CODEX_CACHE_PARENT" ]] && [[ -d "$NORMALIZED_CLAUDE_PLUGIN_ROOT" ]]; then
      OLD_CODEX_PLUGIN_CACHE_DIR="$NORMALIZED_CLAUDE_PLUGIN_ROOT"
    fi
  fi
  if [[ -z "$OLD_CODEX_PLUGIN_CACHE_DIR" && -d "$CODEX_CACHE_PARENT" ]]; then
    # Same $(...)-nested-heredoc landmine as line 714/343 (#2979) -- keep the
    # literal ' count in this body EVEN.
    OLD_CODEX_PLUGIN_CACHE_DIR="$(python3 - "$CODEX_CACHE_PARENT" <<'PY'
import os
import re
import sys

root = sys.argv[1]

def version_key(name: str) -> tuple[int, ...]:
    parts = re.split(r"[^0-9]+", name)
    return tuple(int(part) for part in parts if part)

candidates = [
    os.path.join(root, name)
    for name in os.listdir(root)
    if re.fullmatch(r".+-dev\..+", name) and os.path.isdir(os.path.join(root, name))
]
if candidates:
    candidates.sort(key=lambda path: (version_key(os.path.basename(path)), os.path.basename(path)))
    print(candidates[-1])
PY
)"
  fi
  if [[ -n "$OLD_CODEX_PLUGIN_CACHE_DIR" ]]; then
    log "Capturing active Codex cache path for in-session compat: $OLD_CODEX_PLUGIN_CACHE_DIR"
  fi

  log "Installing/updating plugin with Codex"
  codex plugin add engram@engram-local

  # Codex 0.137.0 does not expand ${CLAUDE_PLUGIN_ROOT} in plugin .mcp.json
  # command strings at MCP startup.  Patch the installed cache entry to the
  # absolute cache path so the next session can spawn ENGRAM reliably.
  CODEX_PLUGIN_CACHE_DIR=""
  if [[ -d "$CODEX_CACHE_PARENT" ]]; then
    # Same $(...)-nested-heredoc landmine as line 714/343 (#2979) -- keep the
    # literal ' count in this body EVEN.
    CODEX_PLUGIN_CACHE_DIR="$(python3 - "$CODEX_CACHE_PARENT" <<'PY'
import os
import re
import sys

root = sys.argv[1]

def version_key(name: str) -> tuple[int, ...]:
    parts = re.split(r"[^0-9]+", name)
    return tuple(int(part) for part in parts if part)

candidates = [
    os.path.join(root, name)
    for name in os.listdir(root)
    if os.path.isdir(os.path.join(root, name))
]
if candidates:
    candidates.sort(key=lambda path: (version_key(os.path.basename(path)), os.path.basename(path)))
    print(candidates[-1])
PY
)"
  fi
  # Create compatibility symlinks from stale ENGRAM cache dirs to the new one.
  # An in-session Codex upgrade can leave hook registrations pointing at the
  # old path, blocking shell commands until the session restarts.  Symlinking
  # old → new keeps current sessions alive while the new hook code runs.
  if [[ -n "$CODEX_PLUGIN_CACHE_DIR" ]]; then
    CACHE_PARENT="$(dirname "$CODEX_PLUGIN_CACHE_DIR")"
    NEW_BASE="$(basename "$CODEX_PLUGIN_CACHE_DIR")"
    if [[ -z "$NEW_BASE" ]]; then
      log "WARN: could not derive new cache basename — skipping compat symlink step"
    else
      shopt -s nullglob
      # Version-agnostic: matches "<base>-dev.<stamp>.<sha>" for ANY base
      # version (0.1.0, 0.2.0, future bumps), not just 0.1.0. The "-dev."
      # substring keeps this from matching a plain (non-dev) release-tagged
      # cache dir that might otherwise sit alongside these in $CACHE_PARENT.
      for old_dir in "$CACHE_PARENT"/*-dev.*; do
        [[ -e "$old_dir" || -L "$old_dir" ]] || continue
        [[ "$(basename "$old_dir")" == "$NEW_BASE" ]] && continue
        [[ "$old_dir" == "$OLD_CODEX_PLUGIN_CACHE_DIR" ]] && continue
        log "Symlinking stale cache dir for in-session compat: $(basename "$old_dir") -> $NEW_BASE"
        rm -rf "$old_dir"
        ln -s "$CODEX_PLUGIN_CACHE_DIR" "$old_dir"
      done
      shopt -u nullglob

      # The immediately preceding live cache can have been removed by `codex
      # plugin add`, so it will not appear in the stale-dir scan above. Restore
      # that exact path only after the new cache exists, including across
      # consecutive dev upgrades where the prior compatibility link was gone.
      if [[ -n "$OLD_CODEX_PLUGIN_CACHE_DIR" && "$OLD_CODEX_PLUGIN_CACHE_DIR" != "$CODEX_PLUGIN_CACHE_DIR" ]]; then
        log "Symlinking prior live cache for in-session compat: $(basename "$OLD_CODEX_PLUGIN_CACHE_DIR") -> $NEW_BASE"
        rm -rf "$OLD_CODEX_PLUGIN_CACHE_DIR"
        ln -s "$CODEX_PLUGIN_CACHE_DIR" "$OLD_CODEX_PLUGIN_CACHE_DIR"
      fi
    fi
  fi

  if [[ -n "$CODEX_PLUGIN_CACHE_DIR" && -f "$CODEX_PLUGIN_CACHE_DIR/.mcp.json" ]]; then
    log "Patching Codex plugin MCP command -> $CODEX_PLUGIN_CACHE_DIR/launch-engram-server.sh"
    python3 - "$CODEX_PLUGIN_CACHE_DIR/.mcp.json" "$CODEX_PLUGIN_CACHE_DIR/launch-engram-server.sh" <<'PY'
import json
import sys
path, command = sys.argv[1:3]
with open(path, encoding="utf-8") as f:
    data = json.load(f)
data.setdefault("mcpServers", {}).setdefault("engram", {})["command"] = command
with open(path, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2)
    f.write("\n")
PY
  else
    log "WARN: could not locate installed Codex plugin cache .mcp.json for absolute command patch"
  fi

  CODEX_AGENTS_DIR="$CODEX_HOME/agents"
  if compgen -G "$MARKETPLACE_ROOT/plugins/engram/agents/*.toml" > /dev/null; then
    log "Installing Codex custom-agent TOML files -> $CODEX_AGENTS_DIR"
    mkdir -p "$CODEX_AGENTS_DIR"

    # Codex custom agents are config layers.  Plugin MCP tool allow/deny policy
    # must target the plugin-provided server namespace, not top-level
    # [mcp_servers.*] transport tables.  The text is rewritten for that BEFORE it
    # is written, then written through the one file guard of this checkout: a
    # file that is already there and differs from what would be written may hold
    # the user's edits, so it is saved to a time-stamped backup first, and each
    # backup is printed as "backup: <file> -> <backup>". These are ENGRAM's own
    # file names, so no question is asked (one per upgrade would train a reflex yes).
    _codex_err="$(mktemp "${TMPDIR:-/tmp}/install-local-marketplace-codex.XXXXXX")"
    if ! python3 - "$MARKETPLACE_ROOT/plugins/engram/agents" "$CODEX_AGENTS_DIR" "$REPO_ROOT/src/engram" 2>"$_codex_err" <<'PY'
import sys
from pathlib import Path
src_dir, dest_dir, guard_dir = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
sys.dont_write_bytecode = True
sys.path.insert(0, guard_dir)
import engram_file_guard as fg
OLD = "[mcp_servers.engram]"
NEW = "[plugins.\"engram@engram-local\".mcp_servers.engram]"
items = []
for src in sorted(src_dir.glob("*.toml")):
    text = src.read_text(encoding="utf-8")
    if src.name.startswith("engram-"):
        text = text.replace(OLD, NEW)
    items.append(fg.Item(dest_dir / src.name, text))
try:
    fg.apply(fg.plan(items), fg.Consent(all_paths=True))
except (fg.Refused, SystemExit) as exc:
    print(f"[install-local-marketplace] Codex agent files NOT installed: {exc}", file=sys.stderr)
    sys.exit(1)
PY
    then
      cat "$_codex_err" >&2
      not_done "the Codex custom-agent files were not all installed into ${CODEX_AGENTS_DIR} ($(tail -n 1 "$_codex_err" | sed 's/^\[install-local-marketplace\] //')). Nothing was overwritten without a backup." \
               "fix the cause named there (for example, a folder sitting where a file should be), then run: bash tools/install-local-marketplace.sh --target codex"
    else
      cat "$_codex_err" >&2
    fi
    rm -f "$_codex_err"
  else
    log "WARN: no Codex custom-agent TOML files found in $MARKETPLACE_ROOT/plugins/engram/agents"
  fi
else
  if ! command -v claude >/dev/null 2>&1; then
    log "WARN: 'claude' not on PATH - cannot register the marketplace automatically"
    log "      Run manually: claude plugin marketplace add $MARKETPLACE_ROOT"
    log "      Then in a Claude Code session: /plugin install engram"
    exit 0
  fi

  # #4628: `claude plugin marketplace add` rewrites two of the user's own files and prints nothing
  # about it. Snapshot them first, name every key it changed or removed afterwards, and keep a copy
  # of the old file when something would be lost. The helper never fails (it exits 0 whatever
  # happens), and `claude`'s own exit status is still the script's: it is held across the report
  # and re-raised, so `set -e` behaves as it did before. The CLI honours CLAUDE_CONFIG_DIR.
  _cc_home="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
  _cc_files=("$_cc_home/plugins/known_marketplaces.json" "$_cc_home/settings.json")
  _cc_diff="$(dirname "$_self")/claude_config_diff.py"
  if [[ -f "$_cc_diff" ]] && command -v python3 >/dev/null 2>&1; then
    if _cc_snap="$(mktemp -d "${TMPDIR:-/tmp}/install-local-marketplace-claude-snap.XXXXXX" 2>/dev/null)"; then
      python3 "$_cc_diff" snapshot --dest "$_cc_snap" "${_cc_files[@]}" || true
    else
      _cc_snap=""
    fi
  fi

  log "Registering marketplace with Claude Code"
  _cc_rc=0
  claude plugin marketplace add "$MARKETPLACE_ROOT" || _cc_rc=$?

  if [[ -n "$_cc_snap" ]]; then
    python3 "$_cc_diff" report --snapshot "$_cc_snap" --backup-root "$ENGRAM_HOME/install-backups" "${_cc_files[@]}" || true
  fi
  if [[ "$_cc_rc" -ne 0 ]]; then
    exit "$_cc_rc"
  fi
fi

log ""
log "═══════════════════════════════════════════════════════════════════"
if [[ "$TARGET" == "codex" ]]; then
  log " Codex marketplace installed/updated. Next steps:"
  log "═══════════════════════════════════════════════════════════════════"
  log ""
  log "  Restart or resume Codex so hooks/MCP reload the upgraded plugin cache."
  log "  If hook trust changed, approve the refreshed hook definitions when prompted."
  log ""
  log " To upgrade later in Codex:"
  log "   cd path/to/engram"
  log "   git pull"
  log "   bash tools/install-local-marketplace.sh --target codex"
else
  log " Marketplace registered. Next steps (in a Claude Code session):"
  log "═══════════════════════════════════════════════════════════════════"
  log ""
  log "  1. /plugin install engram      # install from the local marketplace"
  log "                                 #   If this reports 'Plugin not found',"
  log "                                 #   the plugin is already registered from"
  log "                                 #   a previous install — run step 2 with"
  log "                                 #   /plugin enable engram@engram-local"
  log "  2. /plugin enable  engram      # ENABLE — local marketplace plugins"
  log "                                 #   ship DISABLED by default; this"
  log "                                 #   step is REQUIRED to activate."
  log "  3. Restart Claude Code so MCP picks up the now-enabled plugin."
  log ""
  log " (Empirically verified: 2026-05-31 Chromebook trial. The /plugin"
  log "  install step alone leaves the plugin in disabled state — the"
  log "  user must explicitly /plugin enable engram.)"
  log ""
  log " To upgrade later:"
  log "   cd path/to/engram"
  log "   git pull"
  log "   bash tools/install-local-marketplace.sh"
  log "   # then in Claude Code:"
  log "   1. /plugin marketplace update engram-local"
  log "   2. /plugin -> Installed -> engram plugin (not the MCP entry under it) -> Update now"
  log "   3. /mcp -> engram -> Reconnect"
fi
