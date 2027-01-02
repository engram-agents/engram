#!/usr/bin/env bash
# tools/operator-setup-viz.sh — Install the ENGRAM viz server as a persistent
# OS service, owned by and running as the human operator.
#
# Cross-platform: detects OS via `uname -s`.
#   Linux  → renders engram-viz-user.service.template and installs it as a
#             systemd user service (~/.config/systemd/user/), then enables and
#             restarts via systemctl --user.
#   Darwin → renders engram-viz-server.plist.template and installs it as a
#             LaunchAgent (~/Library/LaunchAgents/com.engram.viz-server.plist),
#             then loads it via the modern launchctl bootstrap/bootout API.
#
# This replaces the legacy system-level engram-viz.service (which ran as a
# system account and could not write per-operator configs). The service
# runs under the operator's own UID so config writes work without extra
# privilege delegation.
#
# Run-in-place design (no copying):
#   viz/ (the viz package, engram-alpha#2555), engram_stats.py, engram_core.py,
#   and tools/config_schema.py all ship TOGETHER in the plugin bundle. The
#   service runs viz.server (`python3 -m viz.server`, WorkingDirectory =
#   the plugin dir) directly from the plugin dir — no ~/.engram-viz/ copy, no
#   stale-binary risk. `-m viz.server` (not a direct `python3 viz/server.py`
#   script path) is required because viz/server.py uses relative imports to
#   reach its sibling modules (viz/agents.py, viz/shell.py, etc.) — those only
#   resolve when the file is imported as part of the `viz` package, which
#   needs the plugin dir on sys.path (what running `-m` from that cwd gives
#   you), not a bare script execution. The plugin dir is resolved from this
#   script's own real path (readlink -f follows the
#   ~/.local/bin/engram-viz-setup symlink back to the real location).
#
# Usage:
#   engram-viz-setup            # via symlink (created by this script)
#   tools/operator-setup-viz.sh # direct invocation
#   tools/operator-setup-viz.sh --dry-run  # print resolved paths + import check; don't install
#   tools/operator-setup-viz.sh --snapshot-root /abs/dir  # serve the seats of that root
#
# The snapshot root (engram#5246): --snapshot-root DIR is written into the unit
# (or plist). Without the option, a root the installed unit already has is kept.
# Before the service is touched, tools/viz_upgrade_check.py judges the service
# about to be installed; if the config needs repair it prints what to do and
# this script stops.
#
# What this script does:
#   1. Resolves PLUGIN_ENGRAM_DIR from this script's own real path.
#   2. Detects the Python interpreter (prefers plugin venv ~/.engram/venv;
#      falls back to system python3 if import gate passes).
#   3. Runs an import-verification gate: refuses to install unless the health
#      engine (`health.engine`) and config schema can be imported with the chosen
#      python + PLUGIN_ENGRAM_DIR on sys.path. Makes a silently-degraded viz
#      structurally impossible to install. The import gate runs on BOTH OSes
#      before OS detection, so a bad plugin bundle is rejected early regardless
#      of platform.
#   4a. Linux: Renders engram-viz-user.service.template and installs it into
#       ~/.config/systemd/user/. Runs daemon-reload, enable, restart via
#       systemctl --user.
#   4b. Darwin: Renders engram-viz-server.plist.template and installs it into
#       ~/Library/LaunchAgents/com.engram.viz-server.plist. If a plist already
#       exists it is backed up first. Loads via launchctl bootstrap/bootout
#       (modern API, macOS 10.11+). VIZ_CONFIG = $ENGRAM_HOME/viz-agents.json
#       (single-operator path; differs from the Linux /etc/engram-viz/ path).
#   5. Creates ~/.local/bin/engram-viz-setup symlink for convenience (both OSes).
#   6. Linux only: Suggests `sudo loginctl enable-linger $USER`.
#
# Idempotent: re-running re-enables/reloads the service harmlessly.
#
# Requirements (Linux):
#   - systemd-user bus must be active (systemctl --user is-system-running or
#     status default.target). Non-systemd Linux envs (WSL1) are unsupported.
#   - /etc/engram-viz/agents.json must exist (created separately by Lei /
#     Borges during the viz cutover sequence).
#
# Requirements (macOS):
#   - launchctl must be present (standard on any macOS install).
#   - Config file: $ENGRAM_HOME/viz-agents.json (single-operator path; the
#     launchd plist points here, not /etc/engram-viz/). Create this separately
#     before the service can serve any agent.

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

# ---------------------------------------------------------------------------
# Resolve this script's real location (follows ~/.local/bin symlink)
# ---------------------------------------------------------------------------
_self="$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || echo "${BASH_SOURCE[0]}")"

# The script lives at <plugin>/engram/tools/operator-setup-viz.sh, so:
#   dirname($_self)        = <plugin>/engram/tools/
#   dirname(dirname(...))  = <plugin>/engram/
PLUGIN_ENGRAM_DIR="$(dirname "$(dirname "$_self")")"
VIZ_PY="$PLUGIN_ENGRAM_DIR/viz/server.py"
# Module-invocation form for actually launching the server (see the
# Run-in-place design note above for why this must be `-m viz.server`, run
# with PLUGIN_ENGRAM_DIR as cwd, rather than a direct `python3 $VIZ_PY`).
VIZ_MODULE_INVOCATION="-m viz.server"

# ---------------------------------------------------------------------------
# Arguments
# ---------------------------------------------------------------------------
USAGE="usage: operator-setup-viz.sh [--dry-run|--check] [--snapshot-root /absolute/dir]"

# A root goes into a sed replacement, a systemd ExecStart and an XML plist.
# Refused: relative paths; control characters; | & \ (sed); " \ % $ (systemd);
# < > & (XML). Spaces and apostrophes are fine.
_root_usable() {
  case "$1" in
    /*) ;;
    *) printf "ERROR: the snapshot root must be an absolute path, got '%s'\n" "$1" >&2; return 1 ;;
  esac
  case "$1" in
    *[[:cntrl:]]*|*'|'*|*'&'*|*'\'*|*'"'*|*'%'*|*'$'*|*'<'*|*'>'*)
      printf '%s\n' "ERROR: the snapshot root may not contain control characters or any of | & \\ \" % \$ < >" >&2
      return 1 ;;
  esac
}

DRY_RUN=0
ROOT_OPTION=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run|--check) DRY_RUN=1 ;;
    --snapshot-root)
      if [[ $# -lt 2 ]]; then echo "ERROR: --snapshot-root needs a directory" >&2; exit 2; fi
      shift
      _root_usable "$1" || exit 2
      ROOT_OPTION="$1" ;;
    --snapshot-root=*)
      _root_usable "${1#--snapshot-root=}" || exit 2
      ROOT_OPTION="${1#--snapshot-root=}" ;;
    -h|--help) echo "$USAGE"; exit 0 ;;
    *) printf "ERROR: unknown argument '%s'\n%s\n" "$1" "$USAGE" >&2; exit 2 ;;
  esac
  shift
done

# ---------------------------------------------------------------------------
# Verify viz/server.py is present (plugin bundle integrity check)
# ---------------------------------------------------------------------------
if [[ ! -f "$VIZ_PY" ]]; then
  echo "ERROR: viz/server.py not found in plugin bundle at: $VIZ_PY" >&2
  echo "       Expected location: $PLUGIN_ENGRAM_DIR/viz/server.py" >&2
  echo "       The plugin bundle appears malformed — reinstall ENGRAM." >&2
  exit 1
fi

# ---------------------------------------------------------------------------
# Python interpreter — prefer plugin venv; fall back only if import gate passes
# ---------------------------------------------------------------------------
PLUGIN_VENV_PYTHON="$HOME/.engram/venv/bin/python3"

# Ordered preference list
PYTHON_CANDIDATES=()
if [[ -x "$PLUGIN_VENV_PYTHON" ]]; then
  PYTHON_CANDIDATES+=("$PLUGIN_VENV_PYTHON")
fi
# System python3 as last resort
SYSTEM_PY="$(command -v python3 2>/dev/null || true)"
if [[ -n "$SYSTEM_PY" ]]; then
  PYTHON_CANDIDATES+=("$SYSTEM_PY")
fi

if [[ ${#PYTHON_CANDIDATES[@]} -eq 0 ]]; then
  echo "ERROR: python3 not found. Install Python 3.10+ or create a venv at ~/.engram/venv." >&2
  exit 1
fi

# Import-verification gate — find the first candidate that passes.
# This gate runs on BOTH OSes before any OS-specific install steps.
PYTHON_BIN=""
GATE_FAILURES=""
for candidate in "${PYTHON_CANDIDATES[@]}"; do
  # Capture the candidate's stderr (stdout is discarded) so a failed gate can
  # name the real error instead of hiding it (engram-alpha#4154). The gate checks
  # what the viz server actually reaches: the health engine (`from health import
  # engine`, as viz/data/health.py does) and tools.config_schema.
  if gate_err="$(ENGRAM_DIR="$PLUGIN_ENGRAM_DIR" "$candidate" -c "import sys, os; sys.path[0] = os.environ['ENGRAM_DIR']; from health import engine; from tools.config_schema import SCHEMA" 2>&1 >/dev/null)"; then
    PYTHON_BIN="$candidate"
    break
  fi
  # Last non-empty stderr line (bash 3.2 safe: no mapfile, no tail dependency).
  gate_last=""
  while IFS= read -r gate_line; do
    if [[ -n "${gate_line//[[:space:]]/}" ]]; then
      gate_last="$gate_line"
    fi
  done <<< "$gate_err"
  GATE_FAILURES="${GATE_FAILURES}         ${candidate}: ${gate_last:-<no error output>}"$'\n'
done

if [[ -z "$PYTHON_BIN" ]]; then
  echo "ERROR: viz cannot import the health engine and tools.config_schema with any available python." >&2
  echo "       Tried: ${PYTHON_CANDIDATES[*]}" >&2
  echo "       Last error per candidate:" >&2
  printf '%s' "$GATE_FAILURES" >&2
  echo "       Refusing to install a viz that would show a wrong/zero score." >&2
  echo "       Check that the plugin venv has the engram deps:" >&2
  echo "         (cd $PLUGIN_ENGRAM_DIR && $PLUGIN_VENV_PYTHON -c \"from health import engine\")" >&2
  exit 1
fi

# ---------------------------------------------------------------------------
# Curve Workbench (:5021, engram-alpha#2894) — a SEPARATE, non-fatal gate.
#
# Unlike viz.server above, the Curve Workbench ships at DEV tier only
# (viz/workbench.py + viz/data/health_workbench.py are both "dev" in
# src/build/packaging/tiers.json) — a convenience/essential-tier install
# legitimately does NOT ship it. Failing this gate means "skip the
# workbench unit below", never "abort this script": the viz.server (:5001)
# unit above must still install on a convenience-tier build.
#
# Reuses PYTHON_BIN found above (no need to re-loop over candidates — a
# python that failed the viz.server gate already exited the script via the
# check above). `import viz.workbench` itself IS the gate: that module's own
# module-import-time check (engram-alpha#2754) already fails loud (SystemExit)
# when the dev-tier files it needs are not shipped, so this reuses the same
# self-gating mechanism the module carries rather than re-declaring the list
# of dev-tier files here.
# ---------------------------------------------------------------------------
WORKBENCH_MODULE_INVOCATION="-m viz.workbench"
WORKBENCH_SERVICE_NAME="engram-workbench-user.service"
WORKBENCH_SERVICE_DEST="$HOME/.config/systemd/user/$WORKBENCH_SERVICE_NAME"
WORKBENCH_GATE_OK=0
if ENGRAM_DIR="$PLUGIN_ENGRAM_DIR" "$PYTHON_BIN" -c "import sys, os; sys.path[0] = os.environ['ENGRAM_DIR']; import viz.workbench" 2>/dev/null; then
  WORKBENCH_GATE_OK=1
fi

echo "=== ENGRAM viz operator setup ==="
echo "  plugin engram dir: $PLUGIN_ENGRAM_DIR"
echo "  viz server:        $VIZ_PY"
echo "  python:            $PYTHON_BIN"
if [[ "$WORKBENCH_GATE_OK" -eq 1 ]]; then
  echo "  workbench (:5021):  dev tier shipped -- would install $WORKBENCH_SERVICE_DEST (Linux only)"
else
  echo "  workbench (:5021):  dev-tier files NOT shipped -- workbench unit will be skipped"
fi
echo

if [[ "$DRY_RUN" -eq 1 ]]; then
  if [[ -n "$ROOT_OPTION" ]]; then
    echo "  snapshot root:     $ROOT_OPTION"
  fi
  echo "--- dry-run: import gate passed. Would install with the above settings. ---"
  echo "--- No changes made. ---"
  exit 0
fi

# ---------------------------------------------------------------------------
# Snapshot root and the config check (engram#5246)
# ---------------------------------------------------------------------------
VIZ_CHECK="$PLUGIN_ENGRAM_DIR/tools/viz_upgrade_check.py"

# Sets KEPT_ROOT to the --snapshot-root the installed unit/plist passes, or "".
# A unit that cannot be read stops the script: rewriting it could drop a root.
# With --snapshot-root there is nothing to keep, so the installed unit is not read.
_installed_root() {
  KEPT_ROOT=""
  [[ -z "$ROOT_OPTION" ]] || return 0
  [[ -f "$1" ]] || return 0
  if [[ -f "$VIZ_CHECK" ]]; then
    if ! KEPT_ROOT="$("$PYTHON_BIN" "$VIZ_CHECK" --print-unit-root --unit "$1")"; then
      echo "ERROR: cannot tell whether $1 has a snapshot root." >&2
      echo "       Nothing was changed. Run again with --snapshot-root <dir>." >&2
      exit 1
    fi
  elif grep -q -- '--snapshot-root' "$1"; then
    echo "ERROR: $1 has a snapshot root and this bundle cannot read it back." >&2
    echo "       Nothing was changed. Run again with --snapshot-root <dir>." >&2
    exit 1
  fi
  if [[ -n "$KEPT_ROOT" ]]; then
    _root_usable "$KEPT_ROOT" || {
      echo "       (read from $1; pass --snapshot-root <dir> to replace it)" >&2
      exit 1
    }
  fi
}

# _add_root FILE DIR SED_EXPRESSION: put the root into a rendered unit or plist.
_add_root() {
  [[ -n "$2" ]] || return 0
  sed -e "$3" "$1" > "$1.new"
  cat "$1.new" > "$1"
  rm -f "$1.new"
  if ! grep -qF -- "$2" "$1"; then
    echo "ERROR: could not write the snapshot root into the rendered service file." >&2
    exit 1
  fi
}

_add_root_to_unit() {
  _add_root "$1" "$2" "/^ExecStart=/s|\$| --snapshot-root \"$2\"|"
}

# Runs the check on the rendered candidate, before anything installed is touched.
# $3: the installed unit's drop-in directory, which stays in force after the install.
_check_config() {
  if [[ ! -f "$VIZ_CHECK" ]]; then
    echo "  WARNING: $VIZ_CHECK is missing; the viz config could not be checked." >&2
    return 0
  fi
  local rc=0
  local args=(--unit "$1" --home "${ENGRAM_HOME:-$HOME/.engram}")
  if [[ -n "$2" ]]; then
    args+=(--snapshot-root "$2")
  fi
  if [[ -n "${3-}" ]]; then
    args+=(--dropins "$3")
  fi
  "$PYTHON_BIN" "$VIZ_CHECK" "${args[@]}" || rc=$?
  case "$rc" in
    0) ;;
    1)
      echo >&2
      echo "ERROR: the viz config needs repair (see above). The service was not touched." >&2
      exit 1 ;;
    *)
      echo "  WARNING: the viz config could not be checked; continuing." >&2
      echo "  The viz config could not be checked; continuing." ;;
  esac
}

STAGE_DIR="$(mktemp -d)"
trap 'rm -rf "$STAGE_DIR"' EXIT

# ---------------------------------------------------------------------------
# OS detection
# ---------------------------------------------------------------------------
OS="$(uname -s)"

# ===========================================================================
# Linux: systemd user service
# ===========================================================================
if [[ "$OS" == "Linux" ]]; then

  # Step 1: Check systemd-user availability
  echo "Step 1: Checking systemd-user availability"

  if ! command -v systemctl &>/dev/null; then
    echo "ERROR: systemctl not found. This script requires systemd on Linux." >&2
    echo "       For non-systemd environments, manage viz.server manually:" >&2
    echo "         (cd $PLUGIN_ENGRAM_DIR && $PYTHON_BIN $VIZ_MODULE_INVOCATION)" >&2
    exit 1
  fi

  if ! { systemctl --user --quiet is-system-running 2>/dev/null || \
         systemctl --user --quiet status default.target 2>/dev/null; }; then
    echo "ERROR: systemd-user bus is not active for $USER." >&2
    echo "       Ensure you are in a user session with systemd-user running." >&2
    echo "       On WSL2: run 'systemctl --user status' to diagnose." >&2
    exit 1
  fi

  echo "  systemd-user bus: active"

  # Step 2: Render and install the systemd user unit
  echo
  echo "Step 2: Installing systemd user unit"

  SERVICE_TEMPLATE="$PLUGIN_ENGRAM_DIR/templates/engram-viz-user.service.template"
  SERVICE_NAME="engram-viz-user.service"
  SERVICE_DEST="$HOME/.config/systemd/user/$SERVICE_NAME"

  if [[ ! -f "$SERVICE_TEMPLATE" ]]; then
    echo "ERROR: unit template not found: $SERVICE_TEMPLATE" >&2
    echo "       The plugin bundle appears malformed — reinstall ENGRAM." >&2
    exit 1
  fi

  _installed_root "$SERVICE_DEST"
  VIZ_ROOT="${ROOT_OPTION:-$KEPT_ROOT}"
  if [[ -z "$ROOT_OPTION" && -n "$VIZ_ROOT" ]]; then
    echo "  keeping the installed snapshot root: $VIZ_ROOT"
  fi
  # The workbench keeps a root of its own; otherwise it gets the viz server's.
  _installed_root "$WORKBENCH_SERVICE_DEST"
  WORKBENCH_ROOT="${ROOT_OPTION:-${KEPT_ROOT:-$VIZ_ROOT}}"

  STAGED="$STAGE_DIR/$SERVICE_NAME"
  sed -e "s|{{PYTHON}}|$PYTHON_BIN|g" \
      -e "s|{{PLUGIN_ENGRAM_DIR}}|$PLUGIN_ENGRAM_DIR|g" \
      "$SERVICE_TEMPLATE" > "$STAGED"
  _add_root_to_unit "$STAGED" "$VIZ_ROOT"
  _check_config "$STAGED" "$VIZ_ROOT" "$SERVICE_DEST.d"

  mkdir -p "$(dirname "$SERVICE_DEST")"
  cat "$STAGED" > "$SERVICE_DEST"

  echo "  unit → $SERVICE_DEST"

  # Step 3: daemon-reload + enable + restart
  echo
  echo "Step 3: Enabling and starting the service"

  systemctl --user daemon-reload
  systemctl --user enable "$SERVICE_NAME"
  # restart (not start): idempotent — refreshes any previously running instance
  # with the current plugin path.
  systemctl --user restart "$SERVICE_NAME"

  echo "  systemd user service: enabled + started"
  echo "  Status: $(systemctl --user is-active "$SERVICE_NAME")"

  # Step 3.5: Curve Workbench unit (engram-alpha#2894, dev tier only — see
  # the WORKBENCH_GATE_OK gate computed above, before OS detection).
  echo
  echo "Step 3.5: Installing Curve Workbench systemd user unit (dev tier)"

  if [[ "$WORKBENCH_GATE_OK" -eq 1 ]]; then
    WORKBENCH_TEMPLATE="$PLUGIN_ENGRAM_DIR/templates/engram-workbench-user.service.template"

    if [[ ! -f "$WORKBENCH_TEMPLATE" ]]; then
      echo "  WARNING: workbench unit template not found: $WORKBENCH_TEMPLATE" >&2
      echo "  Skipping the Curve Workbench unit (bundle may predate engram-alpha#2894)." >&2
    else
      mkdir -p "$(dirname "$WORKBENCH_SERVICE_DEST")"

      sed -e "s|{{PYTHON}}|$PYTHON_BIN|g" \
          -e "s|{{PLUGIN_ENGRAM_DIR}}|$PLUGIN_ENGRAM_DIR|g" \
          "$WORKBENCH_TEMPLATE" > "$WORKBENCH_SERVICE_DEST"
      _add_root_to_unit "$WORKBENCH_SERVICE_DEST" "$WORKBENCH_ROOT"

      echo "  unit → $WORKBENCH_SERVICE_DEST"

      systemctl --user daemon-reload
      systemctl --user enable "$WORKBENCH_SERVICE_NAME"
      # restart (not start): idempotent, same convention as the viz-server
      # unit above.
      systemctl --user restart "$WORKBENCH_SERVICE_NAME"

      echo "  Curve Workbench service: enabled + started"
      echo "  Status: $(systemctl --user is-active "$WORKBENCH_SERVICE_NAME")"
    fi
  else
    echo "  This install does not ship the Curve Workbench's dev-tier files"
    echo "  (viz/data/health_workbench.py and friends) -- skipping the"
    echo "  workbench unit. Build/install with the 'dev' tier to enable it."
  fi

  # Step 4: Create ~/.local/bin/engram-viz-setup convenience symlink
  echo
  echo "Step 4: Creating convenience symlink"

  mkdir -p "$HOME/.local/bin"
  ln -sf "$_self" "$HOME/.local/bin/engram-viz-setup"
  echo "  ~/.local/bin/engram-viz-setup → $_self"
  echo "  You can now run 'engram-viz-setup' from anywhere."

  echo
  echo "=== Setup complete ==="
  echo "  Viz server running at: http://127.0.0.1:5001"
  echo "  Service:               systemctl --user status $SERVICE_NAME"
  echo "  Logs:                  journalctl --user -u $SERVICE_NAME -f"
  if [[ "$WORKBENCH_GATE_OK" -eq 1 && -f "$PLUGIN_ENGRAM_DIR/templates/engram-workbench-user.service.template" ]]; then
    echo
    echo "  Curve Workbench at:    http://127.0.0.1:5021"
    echo "  Service:               systemctl --user status $WORKBENCH_SERVICE_NAME"
    echo "  Logs:                  journalctl --user -u $WORKBENCH_SERVICE_NAME -f"
  fi
  echo
  echo "  Note: For service persistence across user logout, run:"
  echo "        sudo loginctl enable-linger $USER"
  echo
  echo "  Config file expected at: /etc/engram-viz/agents.json"
  echo "  (Create this as root before the service can serve any agent.)"

# ===========================================================================
# macOS: LaunchAgent
# ===========================================================================
elif [[ "$OS" == "Darwin" ]]; then

  if ! command -v launchctl &>/dev/null; then
    echo "ERROR: launchctl not found." >&2
    echo "       This script requires launchctl on macOS." >&2
    echo "       Manage viz.server manually:" >&2
    echo "         (cd $PLUGIN_ENGRAM_DIR && $PYTHON_BIN $VIZ_MODULE_INVOCATION)" >&2
    exit 1
  fi

  PLIST_TEMPLATE="$PLUGIN_ENGRAM_DIR/templates/engram-viz-server.plist.template"
  PLIST_LABEL="com.engram.viz-server"
  AGENTS_DIR="$HOME/Library/LaunchAgents"
  PLIST_DEST="$AGENTS_DIR/$PLIST_LABEL.plist"
  ENGRAM_HOME="${ENGRAM_HOME:-$HOME/.engram}"
  # macOS single-operator config path (differs from Linux /etc/engram-viz/)
  VIZ_CONFIG="$ENGRAM_HOME/viz-agents.json"

  if [[ ! -f "$PLIST_TEMPLATE" ]]; then
    echo "ERROR: plist template not found: $PLIST_TEMPLATE" >&2
    echo "       The plugin bundle appears malformed — reinstall ENGRAM." >&2
    exit 1
  fi

  _installed_root "$PLIST_DEST"
  VIZ_ROOT="${ROOT_OPTION:-$KEPT_ROOT}"
  if [[ -z "$ROOT_OPTION" && -n "$VIZ_ROOT" ]]; then
    echo "  keeping the installed snapshot root: $VIZ_ROOT"
  fi

  STAGED="$STAGE_DIR/$PLIST_LABEL.plist"
  sed -e "s|{{PYTHON}}|$PYTHON_BIN|g" \
      -e "s|{{PLUGIN_ENGRAM_DIR}}|$PLUGIN_ENGRAM_DIR|g" \
      -e "s|{{ENGRAM_HOME}}|$ENGRAM_HOME|g" \
      -e "s|{{VIZ_CONFIG}}|$VIZ_CONFIG|g" \
      "$PLIST_TEMPLATE" > "$STAGED"
  _add_root "$STAGED" "$VIZ_ROOT" \
    "s|<string>--config</string><string>[^<]*</string>|&<string>--snapshot-root</string><string>$VIZ_ROOT</string>|"
  _check_config "$STAGED" "$VIZ_ROOT"

  mkdir -p "$AGENTS_DIR"

  # Step 1: Back up any existing plist before overwriting, then render and install
  echo "Step 1: Installing LaunchAgent plist"

  if [[ -f "$PLIST_DEST" ]]; then
    BACKUP_SUFFIX="$(date -u +%Y%m%dT%H%M%SZ)"
    BACKUP_DEST="$PLIST_DEST.bak-pre-setup-$BACKUP_SUFFIX"
    cp "$PLIST_DEST" "$BACKUP_DEST"
    echo "  existing plist backed up → $BACKUP_DEST"
  fi

  cat "$STAGED" > "$PLIST_DEST"

  echo "  plist → $PLIST_DEST"

  # Step 2: Load via modern launchctl API
  echo
  echo "Step 2: Loading via launchctl"

  # Modern bootstrap/bootout API (macOS 10.11+); load/unload are Apple-deprecated.
  # bootout targets the service by domain/label; bootstrap takes the plist path.
  launchctl bootout "gui/$(id -u)/$PLIST_LABEL" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$PLIST_DEST"

  echo "  Loaded."

  # Step 3: Create ~/.local/bin/engram-viz-setup convenience symlink
  echo
  echo "Step 3: Creating convenience symlink"

  mkdir -p "$HOME/.local/bin"
  ln -sf "$_self" "$HOME/.local/bin/engram-viz-setup"
  echo "  ~/.local/bin/engram-viz-setup → $_self"
  echo "  You can now run 'engram-viz-setup' from anywhere."

  echo
  echo "=== Setup complete ==="
  echo "  Viz server running at: http://127.0.0.1:5001"
  echo "  Status:                launchctl list | grep engram"
  echo "  Logs:                  $ENGRAM_HOME/viz-server.log"
  echo "                         $ENGRAM_HOME/viz-server.err"
  echo
  echo "  Config file expected at: $VIZ_CONFIG"
  echo "  (Create this before the service can serve any agent.)"

# ===========================================================================
# Unsupported OS
# ===========================================================================
else
  echo "ERROR: Unsupported OS: $OS" >&2
  echo "       This script supports Linux (systemd) and macOS (launchd)." >&2
  echo "       On other platforms, manage viz.server manually:" >&2
  echo "         (cd $PLUGIN_ENGRAM_DIR && $PYTHON_BIN $VIZ_MODULE_INVOCATION)" >&2
  exit 1
fi
