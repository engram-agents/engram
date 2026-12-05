#!/usr/bin/env bash
# engram-fix-git-backup.sh — ONE-TIME cleanup for existing ENGRAM installs
#
# Existing installs may have a bloated ~/.engram/.git (under $ENGRAM_HOME) from:
#   (a) Binary files tracked: knowledge.db, *.db-wal, *.db-shm, *.bak, diary.db
#   (b) knowledge.sql containing full ~384-float embedding vectors per node
#       (~79 MB per commit, no delta compression → .git balloons to GBs)
#
# This script creates a clean, embedding-stripped git history from scratch.
# It is SAFE (never deletes or mutates knowledge.db) and IDEMPOTENT.
#
# Usage:
#   bash tools/engram-fix-git-backup.sh              # live run
#   bash tools/engram-fix-git-backup.sh --dry-run    # preview only, no changes
#
# Env vars:
#   ENGRAM_HOME   ENGRAM data directory (default: ~/.engram)
#   PYTHON_BIN    Python interpreter (default: $HOME/.engram/venv/bin/python if
#                 present, else python3 with a warning about sqlite_vec)
#
# Steps:
#   0. Refuse unless knowledge.db exists (safety gate)
#   1. Create out-of-tree safety snapshot of knowledge.db (Python sqlite3.backup API)
#      and verify node count matches live DB
#   2. Write / refresh .gitignore with canonical patterns
#   3. Regenerate knowledge.sql embedding-stripped (pure-Python: backup→null→dump)
#   4. Verify stripped dump rebuilds losslessly (node/edge/edit_history counts)
#      BEFORE touching git
#   5. Drop old git history + fresh git init + add (respecting .gitignore)
#      Verify NO *.db/*.log/junk staged before commit
#      Create clean root commit
#   6. Print the force-push command for the operator to run manually
#      (never auto-force-push — destructive on shared remote)
#
# ENGRAM data (knowledge.db and friends) is NEVER deleted or mutated.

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
# Configuration
# ---------------------------------------------------------------------------
ENGRAM_HOME="${ENGRAM_HOME:-$HOME/.engram}"
# Resolve python: honour explicit $PYTHON_BIN override; else prefer the ENGRAM
# venv (which has sqlite_vec); else fall back to system python3 with a warning.
if [[ -z "${PYTHON_BIN:-}" ]]; then
    if [[ -x "$HOME/.engram/venv/bin/python" ]]; then
        PYTHON_BIN="$HOME/.engram/venv/bin/python"
    else
        PYTHON_BIN="python3"
        echo "[engram-fix-git-backup] WARNING: venv python not found at $HOME/.engram/venv/bin/python; falling back to system python3 — the SQL dump may fail on vec0 tables if sqlite_vec is missing." >&2
    fi
fi
DRY_RUN=0

# Resolve the engram_backup.py module (same dir as this script's repo root)
ENGRAM_BACKUP="$(dirname "$(readlink -f "$0")")/../engram_backup.py"
if [[ ! -f "$ENGRAM_BACKUP" ]]; then
    echo "[engram-fix-git-backup] ERROR: engram_backup.py not found at $ENGRAM_BACKUP" >&2
    exit 1
fi
# Resolve the engram_core.py module (same fixed one-level window as engram_backup.py: src/engram/tools ->
# src/engram, <plugin>/tools -> <plugin>). Checked here, before any step writes anything (#4506).
ENGRAM_CORE="$(dirname "$(readlink -f "$0")")/../engram_core.py"
if [[ ! -f "$ENGRAM_CORE" ]]; then
    echo "[engram-fix-git-backup] ERROR: engram_core.py not found at $ENGRAM_CORE" >&2
    exit 1
fi
PY="$PYTHON_BIN"

# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------
for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        -h|--help)
            sed -n '2,/^set -euo/p' "$0" | grep '^#' | sed 's/^# \?//'
            exit 0
            ;;
        *)
            echo "Unknown argument: $arg" >&2
            echo "Usage: $0 [--dry-run]" >&2
            exit 1
            ;;
    esac
done

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
TS=$(date -u '+%Y%m%dT%H%M%SZ')

log()  { echo "[engram-fix-git-backup] $*"; }
warn() { echo "[engram-fix-git-backup] WARNING: $*" >&2; }
die()  { echo "[engram-fix-git-backup] ERROR: $*" >&2; exit 1; }

dry_or_run() {
    if [[ $DRY_RUN -eq 1 ]]; then
        echo "  [DRY-RUN] would run: $*"
    else
        "$@"
    fi
}

# ---------------------------------------------------------------------------
# Step 0: Preflight checks
# ---------------------------------------------------------------------------
log "Preflight checks..."

DB_PATH="$ENGRAM_HOME/knowledge.db"
if [[ ! -f "$DB_PATH" ]]; then
    die "knowledge.db not found at $DB_PATH — refusing to proceed (no data to protect)"
fi

if ! command -v git &>/dev/null; then
    die "git not found in PATH — install git and retry"
fi

log "ENGRAM_HOME : $ENGRAM_HOME"
log "DB_PATH     : $DB_PATH"
log "DRY_RUN     : $([[ $DRY_RUN -eq 1 ]] && echo yes || echo no)"

# ---------------------------------------------------------------------------
# Owner snapshot flag (#2652 tools-10)
# ---------------------------------------------------------------------------
# engramd.fix_git_backup_reads_via_owner (default OFF), read ONLY through the shared resolver
# (_owner_read.flag_applies: $ENGRAM_HOME/config.json, never ~/.engram unless that IS $ENGRAM_HOME). ON: the
# live knowledge.db is never opened. ONE engramd owner snapshot is written straight to $SAFETY_SNAPSHOT and
# feeds the safety check, the dump (step 3) and the verify (step 4). OFF: exactly the commands below, as
# before this flag existed. An absent or malformed config reads OFF silently; a flag that cannot be read at
# all reads OFF with one stderr line (the shared resolver's own behaviour).
OWNER_FLAG_KEY="fix_git_backup_reads_via_owner"
OWNER_FLAG_DOTTED="engramd.$OWNER_FLAG_KEY"
TOOLS_DIR="$(dirname "$(readlink -f "$0")")"
OWNER_PY='import sys
# insert(0), never append: under `python -c` sys.path[0] is the cwd, which must not outrank the real helper.
sys.path.insert(0, sys.argv[1])
def build():
    from pathlib import Path
    import _owner_read as o
    class SnapshotError(Exception):
        pass
    spec = o.OwnerReadSpec(
        flag_key="fix_git_backup_reads_via_owner",
        error_cls=SnapshotError,
        home=o.engram_home(),
        never_empty="Did not fall back to reading the live store directly: no safety snapshot was taken.",
    )
    return o, spec, SnapshotError, Path
if sys.argv[2] == "flag":
    try:
        o, spec, _err, Path = build()
        print("1" if o.flag_applies(spec, Path(sys.argv[3])) else "0")
    except (Exception, SystemExit) as exc:
        # One stable line, class name only (the flag_applies convention); the outcome is OFF.
        cls = "".join(ch if ch.isprintable() else "?" for ch in type(exc).__name__)[:80]
        sys.stderr.write("engramd.fix_git_backup_reads_via_owner: flag read failed (" + cls + "); reading as OFF\n")
        print("0")
else:
    o, spec, SnapshotError, Path = build()
    try:
        o.snapshot(spec, Path(sys.argv[3]))
    except SnapshotError as exc:
        print(exc, file=sys.stderr)
        sys.exit(3)'
OWNER_FLAG=$(ENGRAM_HOME="$ENGRAM_HOME" "$PY" -c "$OWNER_PY" "$TOOLS_DIR" flag "$DB_PATH") || OWNER_FLAG=0
[[ "$OWNER_FLAG" == "1" ]] || OWNER_FLAG=0
# The file steps 3 and 4 read: the live store, or (flag ON) the one quiesced snapshot.
DUMP_SRC="$DB_PATH"

# ---------------------------------------------------------------------------
# Step 1: Out-of-tree safety snapshot
# ---------------------------------------------------------------------------
SAFETY_SNAPSHOT="$HOME/.engram-db-safety-$TS.db"
log ""
log "Step 1: Creating safety snapshot at $SAFETY_SNAPSHOT"

if [[ $OWNER_FLAG -eq 1 ]]; then
    # Flag ON: the live store is not opened. The owner stages the copy next to dest, fsyncs and renames it
    # into place, so it is asked for the final operator path directly (no temp dir, no move).
    DUMP_SRC="$SAFETY_SNAPSHOT"
    if [[ $DRY_RUN -eq 1 ]]; then
        echo "  [DRY-RUN] would ask the engramd owner for a snapshot at $SAFETY_SNAPSHOT ($OWNER_FLAG_DOTTED is on; the live store is not opened)"
        echo "  [DRY-RUN] would verify the snapshot: PRAGMA quick_check returns ok and SELECT count(*) FROM nodes > 0"
    else
        if ! SNAP_ERR=$(ENGRAM_HOME="$ENGRAM_HOME" "$PY" -c "$OWNER_PY" "$TOOLS_DIR" snapshot "$SAFETY_SNAPSHOT" 2>&1); then
            die "$OWNER_FLAG_DOTTED is on and the engramd owner snapshot failed: $SNAP_ERR -- A file may exist at $SAFETY_SNAPSHOT; if it does it may or may not be complete and must not be trusted. The live store was not read and nothing after step 1 ran — aborting"
        fi
        log "  $OWNER_FLAG_DOTTED is on: the live comparison is dropped (the owner quiesces the copy, so a live count could only race concurrent writes); checking the copy itself"
        if ! SNAP_CHECK=$("$PY" -c "
import sqlite3, sys
from pathlib import Path
stage = 'PRAGMA quick_check'
try:
    conn = sqlite3.connect(Path(sys.argv[1]).resolve().as_uri() + '?mode=ro', uri=True)
    rows = conn.execute('PRAGMA quick_check').fetchall()
    if rows != [('ok',)]:
        print('PRAGMA quick_check did not return exactly ok: ' + '; '.join(str(r[0]) for r in rows[:5]))
        sys.exit(1)
    stage = 'SELECT count(*) FROM nodes'
    n = conn.execute('SELECT count(*) FROM nodes').fetchone()[0]
except sqlite3.Error as exc:
    print(stage + ' failed on the snapshot: ' + type(exc).__name__ + ': ' + str(exc))
    sys.exit(1)
if n <= 0:
    print('the snapshot holds no nodes (SELECT count(*) FROM nodes = ' + str(n) + ')')
    sys.exit(1)
print(n)
" "$SAFETY_SNAPSHOT" 2>&1); then
            die "Safety snapshot at $SAFETY_SNAPSHOT failed its checks: $SNAP_CHECK — aborting before step 2"
        fi
        log "  Safety snapshot verified: quick_check ok, $SNAP_CHECK nodes"
    fi
elif [[ $DRY_RUN -eq 1 ]]; then
    echo "  [DRY-RUN] would run: $PY -c 'import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()' $DB_PATH $SAFETY_SNAPSHOT"
    echo "  [DRY-RUN] would verify: node count in snapshot matches live DB"
else
    "$PY" -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" "$DB_PATH" "$SAFETY_SNAPSHOT"
    if [[ ! -f "$SAFETY_SNAPSHOT" ]]; then
        die "Safety snapshot was not created — aborting"
    fi

    # Verify node count matches
    LIVE_NODES=$("$PY" -c "import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute('SELECT count(*) FROM nodes').fetchone()[0])" "$DB_PATH")
    SNAP_NODES=$("$PY" -c "import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute('SELECT count(*) FROM nodes').fetchone()[0])" "$SAFETY_SNAPSHOT")
    if [[ "$LIVE_NODES" != "$SNAP_NODES" ]]; then
        die "Node count mismatch: live=$LIVE_NODES snap=$SNAP_NODES — snapshot is corrupted, aborting"
    fi
    log "  Safety snapshot verified: $LIVE_NODES nodes match"
fi

# ---------------------------------------------------------------------------
# Step 2: Write / refresh .gitignore
# ---------------------------------------------------------------------------
# The pattern list is NOT kept here (#4506): a literal copy drifted to 14 of 25 entries and "repaired" a home
# by removing the rest (secrets/, *api-key*, forum-token, backups/, ...). It comes only from engram_core:
# --dry-run prints engram_core.ENGRAM_GITIGNORE_PATTERNS; a live run calls
# engram_core._ensure_engram_gitignore(Path(ENGRAM_HOME)) and inherits its semantics: a .gitignore that
# already holds every pattern is left untouched (hand-added lines survive), and a rewrite preserves
# hand-added `!` negations. That function swallows OSError and returns None, so the script re-reads the file
# itself and dies (before step 3) unless every pattern is there as an exact line.
# insert(0), never append: under `python -c` sys.path[0] is the cwd, which must not outrank the real module.
# The only path added is the fixed one-level window $TOOLS_DIR/.. (no upward walk).
log ""
log "Step 2: Writing canonical .gitignore"

GITIGNORE_PATH="$ENGRAM_HOME/.gitignore"
GITIGNORE_PY='import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
import engram_core
patterns = list(engram_core.ENGRAM_GITIGNORE_PATTERNS)
if sys.argv[2] == "dry":
    for p in patterns:
        print("    " + p)
    sys.exit(0)
eh = Path(sys.argv[3])
engram_core._ensure_engram_gitignore(eh)
try:
    have = {ln.strip() for ln in (eh / ".gitignore").read_text(encoding="utf-8").splitlines()}
except OSError as exc:
    print("cannot read " + str(eh / ".gitignore") + " after the write: " + type(exc).__name__ + ": " + str(exc))
    sys.exit(1)
missing = [p for p in patterns if p not in have]
if missing:
    print(str(eh / ".gitignore") + " is missing " + str(len(missing)) + " canonical pattern(s) after the write: " + ", ".join(missing))
    sys.exit(1)'

if [[ $DRY_RUN -eq 1 ]]; then
    echo "  [DRY-RUN] would ensure .gitignore holds the canonical patterns (engram_core.ENGRAM_GITIGNORE_PATTERNS; a complete file is left untouched):"
    GI_OUT=$("$PY" -c "$GITIGNORE_PY" "$TOOLS_DIR/.." dry) || die "could not read the canonical .gitignore patterns from $ENGRAM_CORE"
    echo "$GI_OUT"
else
    GI_ERR=$(ENGRAM_HOME="$ENGRAM_HOME" "$PY" -c "$GITIGNORE_PY" "$TOOLS_DIR/.." live "$ENGRAM_HOME" 2>&1) \
        || die ".gitignore was not brought up to the canonical patterns: $GI_ERR -- aborting before step 3"
    log "  .gitignore ensured ($GITIGNORE_PATH)"
fi

# ---------------------------------------------------------------------------
# Step 3: Generate embedding-stripped knowledge.sql
# ---------------------------------------------------------------------------
log ""
log "Step 3: Generating embedding-stripped knowledge.sql"

SQL_PATH="$ENGRAM_HOME/knowledge.sql"

if [[ $DRY_RUN -eq 1 ]]; then
    echo "  [DRY-RUN] would run: $PY $ENGRAM_BACKUP dump $DUMP_SRC $SQL_PATH"
else
    "$PY" "$ENGRAM_BACKUP" dump "$DUMP_SRC" "$SQL_PATH"

    SQL_SIZE=$(du -sh "$SQL_PATH" 2>/dev/null | awk '{print $1}' || echo "unknown")
    log "  knowledge.sql generated: $SQL_SIZE"

    # Git tracks the dump as statement-aligned parts under knowledge.sql.d/ (#5017); the local knowledge.sql stays
    # one file. A split failure aborts here, before Step 5 removes the old history. insert(0), never append:
    # under `python -c` sys.path[0] is the cwd, which must not outrank the real module.
    SPLIT_PY='import sys
sys.path.insert(0, sys.argv[1])
import engram_backup
engram_backup.split_dump(sys.argv[2], sys.argv[3])'
    SPLIT_ERR=$("$PY" -c "$SPLIT_PY" "$(dirname "$ENGRAM_BACKUP")" "$SQL_PATH" "$ENGRAM_HOME/knowledge.sql.d" 2>&1) \
        || die "could not split $SQL_PATH into knowledge.sql.d: $SPLIT_ERR -- aborting before step 5"
    log "  knowledge.sql.d generated (statement-aligned parts + MANIFEST.json)"

    # `git add` skips ignored files inside a directory without an error, so a rule such as *.sql would leave the
    # rebuilt repo with a manifest and no parts. Check while the old history still exists; with no .git there is
    # no history to lose, and the index check after the add in Step 5 still refuses.
    if [[ -d "$ENGRAM_HOME/.git" ]]; then
        IGNORED_PY='import sys
sys.path.insert(0, sys.argv[1])
import engram_backup
print(" ".join(engram_backup.split_parts_ignored(sys.argv[2], sys.argv[3])))'
        IGNORED_PARTS=$("$PY" -c "$IGNORED_PY" "$(dirname "$ENGRAM_BACKUP")" "$ENGRAM_HOME" "$ENGRAM_HOME/knowledge.sql.d" 2>&1) \
            || die "could not check knowledge.sql.d against .gitignore: $IGNORED_PARTS -- aborting before step 5"
        [[ -z "$IGNORED_PARTS" ]] \
            || die "an ignore rule in .gitignore matches knowledge.sql.d/ files ($IGNORED_PARTS), so git would commit the split dump without them; remove the rule (for example *.sql) and re-run -- aborting before step 5, the old history is untouched"
    fi
fi

# ---------------------------------------------------------------------------
# Step 4: Verify the stripped dump rebuilds losslessly
# ---------------------------------------------------------------------------
log ""
log "Step 4: Verifying lossless rebuild from stripped dump"

if [[ $DRY_RUN -eq 1 ]]; then
    echo "  [DRY-RUN] would run: $PY $ENGRAM_BACKUP verify $DUMP_SRC"
else
    "$PY" "$ENGRAM_BACKUP" verify "$DUMP_SRC"
    log "  PASS: lossless round-trip verified by engram_backup.verify_roundtrip"
fi

# ---------------------------------------------------------------------------
# Step 5: Drop old git history + fresh git init + clean commit
# ---------------------------------------------------------------------------
log ""
log "Step 5: Replacing git history with a clean root commit"

GIT_DIR="$ENGRAM_HOME/.git"

if [[ $DRY_RUN -eq 1 ]]; then
    echo "  [DRY-RUN] would: rm -rf .git && git init && git add explicit files && verify no *.db staged && git commit"
else
    # Remove existing git history (the bloated one)
    if [[ -d "$GIT_DIR" ]]; then
        log "  Removing old .git history..."
        rm -rf "$GIT_DIR"
    fi

    # Fresh init
    log "  Running git init..."
    git -C "$ENGRAM_HOME" init -q
    git -C "$ENGRAM_HOME" config user.email "engram@local"
    git -C "$ENGRAM_HOME" config user.name "KG Memory"

    # Stage only the tracked files (same set as _commit_snapshot), minus anything the .gitignore ignores
    # (#4506, mirroring _commit_snapshot's #731 filter): the canonical list ignores session_log.md, and
    # `git add` of an ignored path exits 1 -- here, AFTER .git was removed. Never `add -f`. check-ignore rc
    # 0 = ignored (skip), 1 = not ignored (add), anything else = a git error: die rather than carry on,
    # because the old history is already gone.
    STAGED_FILES=()
    SKIPPED_IGNORED=()
    # Sets IGNORED=1/0 for a path relative to $ENGRAM_HOME.
    is_ignored() {
        local rc=0
        git -C "$ENGRAM_HOME" check-ignore -q -- "$1" || rc=$?
        case $rc in
            0) IGNORED=1 ;;
            1) IGNORED=0 ;;
            *) die "git check-ignore failed (exit $rc) on '$1' after the old .git was removed -- aborting" ;;
        esac
    }
    # The single knowledge.sql is gitignored: git tracks the parts in knowledge.sql.d/ (#5017). The line goes in
    # BEFORE the loop so .gitignore is staged with it, and a plain `git status` stays clean of the local file.
    if ! grep -qxF '/knowledge.sql' "$ENGRAM_HOME/.gitignore" 2>/dev/null; then
        if [[ -s "$ENGRAM_HOME/.gitignore" ]] && [[ -n "$(tail -c1 "$ENGRAM_HOME/.gitignore")" ]]; then
            echo >> "$ENGRAM_HOME/.gitignore"
        fi
        echo '/knowledge.sql' >> "$ENGRAM_HOME/.gitignore"
    fi
    for fname in "graph_snapshot.md" "session_log.md" "config.json" "warm-briefing.md" ".gitignore"; do
        if [[ -f "$ENGRAM_HOME/$fname" ]]; then
            is_ignored "$fname"
            if [[ $IGNORED -eq 1 ]]; then
                SKIPPED_IGNORED+=("$fname")
                continue
            fi
            git -C "$ENGRAM_HOME" add -- "$fname"
            STAGED_FILES+=("$fname")
        fi
    done

    # Stage the split dump, removals included (a fresh repo has none, but the form is the one the nap uses).
    if [[ -d "$ENGRAM_HOME/knowledge.sql.d" ]]; then
        git -C "$ENGRAM_HOME" add -A -- knowledge.sql.d || die "git add of knowledge.sql.d failed after the old .git was removed -- aborting"
        MISSING_PY='import sys
sys.path.insert(0, sys.argv[1])
import engram_backup
print(" ".join(engram_backup.split_parts_not_in_index(sys.argv[2])))'
        MISSING_PARTS=$("$PY" -c "$MISSING_PY" "$(dirname "$ENGRAM_BACKUP")" "$ENGRAM_HOME" 2>&1) \
            || die "could not check the staged knowledge.sql.d: $MISSING_PARTS -- aborting before the commit"
        [[ -z "$MISSING_PARTS" ]] \
            || die "knowledge.sql.d is incomplete in the index ($MISSING_PARTS not staged; an ignore rule matches them) -- aborting before the commit"
        STAGED_FILES+=("knowledge.sql.d")
    fi

    # Stage diary contents (excluding .key and __pycache__)
    if [[ -d "$ENGRAM_HOME/diary" ]]; then
        while IFS= read -r -d '' f; do
            basename_f=$(basename "$f")
            if [[ "$basename_f" != ".key" ]] && [[ "$f" != *__pycache__* ]]; then
                rel="diary/$basename_f"
                is_ignored "$rel"
                if [[ $IGNORED -eq 1 ]]; then
                    SKIPPED_IGNORED+=("$rel")
                    continue
                fi
                git -C "$ENGRAM_HOME" add -- "$rel" 2>/dev/null || true
                STAGED_FILES+=("$rel")
            fi
        done < <(find "$ENGRAM_HOME/diary" -maxdepth 1 -type f -print0 2>/dev/null)
    fi

    if [[ ${#SKIPPED_IGNORED[@]} -gt 0 ]]; then
        log "  skipped (gitignored): ${SKIPPED_IGNORED[*]}"
    fi

    if [[ ${#STAGED_FILES[@]} -eq 0 ]]; then
        die "No files to commit — something went wrong"
    fi

    log "  Staged: ${STAGED_FILES[*]}"

    # Safety: verify NO *.db or *.log or *.bak files are staged
    STAGED_STATUS=$(git -C "$ENGRAM_HOME" status --porcelain)
    JUNK_STAGED=$(echo "$STAGED_STATUS" | grep -E '\.(db|log|bak|db-wal|db-shm|db-journal)$' || true)
    if [[ -n "$JUNK_STAGED" ]]; then
        die "Binary/log files were staged despite .gitignore — aborting:\n$JUNK_STAGED"
    fi

    # Commit
    git -C "$ENGRAM_HOME" commit -q -m "[fix-git-backup] clean root commit — embedding-stripped SQL dump, binary files gitignored (engram-fix-git-backup.sh $TS)"
    COMMIT_SHA=$(git -C "$ENGRAM_HOME" rev-parse HEAD)
    log "  Clean root commit: $COMMIT_SHA"
fi

# ---------------------------------------------------------------------------
# Step 6: Print force-push command (operator runs manually)
# ---------------------------------------------------------------------------
log ""
log "Step 6: Force-push command (DO NOT AUTO-RUN — operator must execute manually)"
log ""

REMOTE_URL=$(git -C "$ENGRAM_HOME" remote get-url origin 2>/dev/null || echo "<remote-url>")
CURRENT_BRANCH=$(git -C "$ENGRAM_HOME" rev-parse --abbrev-ref HEAD 2>/dev/null || echo "main")

echo "============================================================"
echo "  To update the remote, run:"
echo ""
echo "    git -C $ENGRAM_HOME push --force origin $CURRENT_BRANCH"
echo ""
echo "  Remote: $REMOTE_URL"
echo "  Branch: $CURRENT_BRANCH"
echo "============================================================"
echo ""
log "Safety snapshot preserved at: $SAFETY_SNAPSHOT"
log ""
log "Next step: run 'python tools/engram-regenerate-embeddings.py' to restore semantic search."
log "Done."
