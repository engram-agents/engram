---
name: engram-health-exam
description: 'Post-upgrade systematic self-health exam. Run this checklist after any ENGRAM upgrade (or whenever runtime health is in doubt) to confirm the operational layer is alive before resuming work. Covers: MCP server round-trip, hook delivery, surface daemon + semantic recall, viz server, DB schema/migration, config sanity, and tier integrity. Complements selftest.py (code-correctness) — this is the runtime/operational layer, not the test suite.'
---

# ENGRAM Health Exam — Post-Upgrade Checklist

`selftest.py` tells you the *code* is correct. This skill tells you the *running install* is alive.
The implemented-≠-shipped-≠-alive gap is the #824/#840 class of silent failures: a hook that fires but
doesn't deliver, a daemon that restarts with a bad socket, a viz server that crashed overnight.
**Run this after every upgrade, and any time "something feels off."**

**How to use this skill:**

- Work through steps in order.
- Each step has a PASS criterion and a FAIL/REMEDIATION note.
- Stop at the first FAIL and remediate before continuing — a downstream check that passes on a broken
  foundation is misleading.
- The exam is **advisory** — it does not block work if one check fails, but loud failures should be
  investigated before trusting the corresponding mechanism.

**Primary trigger:** after each `engram-upgrade` run (Step 7 in that skill points here).

---

## Step 0 — Plugin tree and compatibility links

The live plugin tree must exist. Legacy helper paths may be symlinks, but a
symlink can survive while its old install target disappears, so `test -L`
alone is not enough to call it healthy.

```bash
test -d "${ENGRAM_HOME:-$HOME/.engram}"/marketplace/plugins/engram
# Loop variable is `p`, never `path`: in zsh `path` is a tied array bound to
# $PATH, so `for path in ...` wipes PATH for the rest of the shell (#3068).
for p in tools hooks; do
  target=$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "${ENGRAM_HOME:-$HOME/.engram}/$p" 2>/dev/null) || target=""
  if [ -e "${ENGRAM_HOME:-$HOME/.engram}/$p" ] && [ -n "$target" ] && [ -e "$target" ]; then
      echo "PASS: ${ENGRAM_HOME:-$HOME/.engram}/$p -> $target"
  else
      echo "FAIL: ${ENGRAM_HOME:-$HOME/.engram}/$p is absent, dangling, or unresolvable"
  fi
  # `test -e` and `test -L` are builtins, so this still answers even if the resolver above died.
  # Gated on -e as well as -L: an ABSENT path is not "a real directory", and the
  # pinned-scatter remediation is the wrong fix for a path that simply is not there.
  if [ -e "${ENGRAM_HOME:-$HOME/.engram}/$p" ] && [ ! -L "${ENGRAM_HOME:-$HOME/.engram}/$p" ]; then
      echo "NOTE: ${ENGRAM_HOME:-$HOME/.engram}/$p is a real directory, not a symlink — see engram-upgrade's pinned-scatter remediation"
  fi
done
```

**PASS:** the plugin tree exists and both compatibility paths resolve to
existing targets. **FAIL:** either path is absent, dangling, or unresolvable
(a `NOTE:` line means the path is a real directory rather than a symlink — it
resolves, but it is pinned to whatever it last held). Repoint a dangling
symlink to `${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram/<path>`; preserve a real
directory and follow `engram-upgrade`'s pinned-scatter remediation instead of
replacing it blindly.

---

## Step 1 — MCP server round-trip

Call `engram_stats`. The MCP server must answer and the graph DB must be readable.

```
engram_stats({})
```

**PASS:** the response includes a non-empty `node_counts_by_type` mapping and a
numeric `health_score` without error. (`health_score` is currently reported on
a 0–100 scale; see #2940 for the old-vs-v2 formula-surface decision.)

**FAIL:** the tool call errors, times out, or returns an empty response.

Remediation:
```bash
# Check if the server process is running
# -u: own seat only; never -a — on Darwin -a re-admits ancestors, so the else branch never fires (#2132/#2133).
if pids=$(pgrep -u "$(id -u)" -f "launch-engram-server.sh|engram/server.py"); then
    echo "$pids"
else
    rc=$?
    [ "$rc" -eq 1 ] && echo "server process not found" || echo "could not check: pgrep exited $rc"
fi

# Attempt manual restart (plugin install):
"${ENGRAM_HOME:-$HOME/.engram}"/marketplace/plugins/engram/launch-engram-server.sh &
# Then reconnect MCP: /mcp in Claude Code
```

---

## Step 2 — Session-start hook delivery

The SessionStart hook writes a per-session marker. Verify it fired AND delivered context to this session.

```bash
# Check that the current session marker exists (hook wrote it):
ls -t "${ENGRAM_HOME:-$HOME/.engram}"/sessions/ | head -5

# Inspect the newest marker. The hook writes a fresh marker; it does not touch
# warm-briefing.md, so that file's mtime is not a delivery signal.
marker=$(ls -t "${ENGRAM_HOME:-$HOME/.engram}"/sessions/*.json 2>/dev/null | head -1)
python3 -m json.tool "$marker"
```

**PASS:** a `.json` session marker file exists for the current session (most-recent by mtime); the session
banner in your current context included ENGRAM identity content (the model-gate line, graph stats, or the
warm-briefing pointer).

**FAIL:** no session marker exists for the current session, or the session banner was absent / empty.

Remediation — this is the #824 muted-stdout class:
```bash
# Check the hook's recent output in the session log:
tail -20 "${ENGRAM_HOME:-$HOME/.engram}"/sessions/$(ls -t "${ENGRAM_HOME:-$HOME/.engram}"/sessions/ | head -1)

# Verify the hook is registered in the plugin hooks config:
cat "${ENGRAM_HOME:-$HOME/.engram}"/marketplace/plugins/engram/hooks/hooks.json | python3 -m json.tool | grep -A3 "session"
```

---

## Step 3 — UserPromptSubmit hook delivery (forum-surfaced cursor)

The forum-prompt hook (`engram-forum-prompt-hook.py`) fires on every prompt and updates `${ENGRAM_HOME:-$HOME/.engram}/forum-surfaced-cursor.txt`.

```bash
# Check the surfaced cursor timestamp (portable across GNU/Linux and macOS):
python3 -c "import os,sys,time; p=sys.argv[1]+'/forum-surfaced-cursor.txt'; print(time.ctime(os.path.getmtime(p)), p)" "${ENGRAM_HOME:-$HOME/.engram}"

# And confirm the surface hook is registered:
cat "${ENGRAM_HOME:-$HOME/.engram}"/marketplace/plugins/engram/hooks/hooks.json | python3 -m json.tool | grep -A3 "UserPromptSubmit"
```

**PASS:** `forum-surfaced-cursor.txt` exists and its mtime is from this session (within the last
~5 minutes of real time).

**FAIL:** the file is absent, or its mtime is from a prior day/session — the hook is registered but
not delivering.

Remediation — same muted-stdout class:
```bash
# Check if the daemon is running (surface hook depends on it):
# -u: own seat only; never -a — on Darwin -a re-admits ancestors, so the else branch never fires (#2132/#2133).
if pids=$(pgrep -u "$(id -u)" -f "engram-surface-daemon"); then
    echo "$pids"
else
    rc=$?
    [ "$rc" -eq 1 ] && echo "daemon not running" || echo "could not check: pgrep exited $rc"
fi
# Restart the daemon if absent (it auto-restarts on next hook fire if the start-daemon script is registered):
bash "${ENGRAM_HOME:-$HOME/.engram}"/marketplace/plugins/engram/hooks/start-engram-daemon.sh
```

---

## Step 4 — Surface daemon alive + semantic recall

The surface daemon powers semantic recall. Test it directly.

```bash
# Check the daemon process:
# -u: own seat only; never -a — on Darwin -a re-admits ancestors (else branch never fires), so take argv from ps (#2132/#2133).
if pids=$(pgrep -u "$(id -u)" -f "engram-surface-daemon"); then
    ps -ww -o pid=,args= -p "$(echo "$pids" | tr '\n' ',' | sed 's/,$//')"
else
    rc=$?
    [ "$rc" -eq 1 ] && echo "daemon not running" || echo "could not check: pgrep exited $rc"
fi
```

`pgrep` only shows the daemon is alive, not that it runs the current code. Run the staleness gate beside it (#3938); it compares the start time of the engramd owner, the surface daemon and the MCP server with `deployed_at`:

```bash
"$HOME/.engram/venv/bin/python3" "${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram/tools/check_stale_processes.py"; echo "exit $?"
```

**FAIL:** exit 1 (a `STALE` line: that process started before the last deploy and still runs the old code), or exit 2 (`.deployed-version` unreadable, nothing judged). Remediation: the restart steps in the `engram-upgrade` skill, Step 5.5, then run the gate again. Exit 3 (no STALE, but a process is `NOT_RUNNING` or `UNVERIFIED`) is a FAIL unless the only such line is `owner: NOT_RUNNING` on a seat that has no engramd owner, as confirmed by the `engram-upgrade` skill's Step 5.5(b) check (accept that line only after running it; do not accept it on assertion). A missing pidfile is never read as clean.

Then call `engram_query` with a term you know is in the graph (any recent topic):

```
engram_query({"payload_json": "{\"query\": \"<a term from your recent work>\", \"top_k\": 3}"})
```

**PASS:** daemon process exists; `engram_query` returns ≥ 1 result (semantic recall working).

**FAIL — daemon not running:** semantic recall falls back to FTS-only (weaker recall, no embedding-based
matches). Not a hard block, but degrades surfacing quality.

Remediation:
```bash
bash "${ENGRAM_HOME:-$HOME/.engram}"/marketplace/plugins/engram/hooks/start-engram-daemon.sh
# Wait 10s, then re-check pgrep
```

**FAIL — query returns empty (but daemon is running):** possible embedding mismatch after an upgrade
that changed the embedding model.
```bash
# Re-generate embeddings (takes a few minutes on a large graph):
"$HOME/.engram/venv/bin/python3" "${ENGRAM_HOME:-$HOME/.engram}"/marketplace/plugins/engram/tools/engram-regenerate-embeddings.py
```

---

## Step 4.5 — sqlite-vec backend

sqlite-vec is the fast vector index for semantic search. A Python built without loadable SQLite
extensions cannot load it. Run the probe with the venv python (stdlib only; it uses an in-memory
connection and never opens `knowledge.db`):

```bash
"$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/engram_vec_probe.py"; echo "exit $?"
```

**PASS:** `sqlite-vec probe: ok` (exit 0).

**WARN (exit 1):** the backend is off. Semantic search still works, on the slower pure-Python fallback,
except for reads the engramd owner serves (`engramd.embedding_reads_via_owner` on): the owner does not
use that loop, so there a semantic read is answered from keywords only or refused.
The status names the cause:

- `no_loader`: this Python's `sqlite3` has no `enable_load_extension` (built without loadable SQLite
  extensions).
- `no_module`: the `sqlite_vec` module cannot be imported in the venv.
- `load_failed`: the module imports but loading it failed; the reason names the exception type.

Report it to your user. Changing the venv's Python or packages is their decision.

**UNKNOWN (exit 3, status `unknown`):** the probe could not tell. It is not a pass. Any other exit, or
no `sqlite-vec probe:` line, means the probe did not run; report that too.

---

## Step 5 — DB schema and migration integrity

Call `engram_diagnose` to check for schema anomalies.

```
engram_diagnose({})
```

**PASS:** `engram_diagnose` returns structured `structure`, `epistemic`, and
`memory` sections without a tool error. Its `health_score` is numeric. Do not
require it to equal the viz health-v2 score while #2940 is unresolved: they are
currently different live formula surfaces.

**FAIL:** the tool errors, returns an empty response, or omits those core
sections. Proceed to the manual schema check.

```bash
# Check what schema version the DB is at (stored in the SQLite user_version pragma), through the plugin's typed read.
# It prints one integer on stdout and one `store_read: path=...` line on stderr:
"$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/store_read.py" user-version; echo "exit $?"
# Check what version the installed code expects (look for the migration sentinel):
grep -n "user_version <\|PRAGMA user_version =" \
    "${ENGRAM_HOME:-$HOME/.engram}"/marketplace/plugins/engram/engram_core.py | head -5
```

`engramd.store_read_reads_via_owner` is ON by default: with a live owner the tool asks the owner for the same number
through the typed `user_version` method. With the flag written `false` in `config.json` (the opt-out) it opens the
store read-only instead.

**`exit 3` is not a pass; report it.** It means the owner refused, or its answer could not be used, and the owner's
answer is printed on stderr (an owner that predates the method says to restart the owner). The tool never falls back
to opening the store beside a live owner, so a refused read is a finding about the owner, not a version number. Exit 2
(a usage error, or an ENGRAM home given as a relative path), exit 1
(the store is not a usable store) and exit 4 (a healthy store a read-only open cannot read) are findings too; the
cause is named on stderr.

If the DB user_version doesn't match the code's constant, a migration is needed — contact Lei. Schema
migrations touch the graph and require deliberate action.

---

## Step 5.5 — FTS ranking-path integrity

`nodes_fts` is an external-content FTS5 table: the index stores tokens/positions only, and *ranking* a
match (`ORDER BY rank`, which `engram_query` and `_similar_existing_matches`'s dedup check both use)
reads auxiliary data to score it. If that data has desynced for one term's postings, ranking raises
SQLite's generic `database disk image is malformed` *for that term* — while `PRAGMA quick_check` still
says "ok", plain `MATCH` (no ranking) still works, and every other term ranks fine. So this is invisible
to every check this exam already runs, and stays silent until a real query happens to rank the one bad
term (engram-alpha#2678, forum #398).

Run the plugin's tool (stdlib only; it never writes the store, and runs the full-vocabulary sweep with a 30 s
limit). It prints one route line on stderr and the answer dict on stdout:

```bash
"$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/fts_integrity_check.py"; echo "exit $?"
```

Which route it takes depends on the flag `engramd.fts_integrity_reads_via_owner` (default OFF). Flag OFF: one
read-only (`mode=ro`) open of the store, as this step always did; it prints one note line, because that open
can leave an empty `-wal` and a 32 KiB `-shm` beside a closed WAL store (measured on SQLite 3.49.1; "may", not
"will"). They carry no data and need no cleanup. Flag ON: the engramd owner makes a snapshot into a private
temp directory and the check runs on that, so the live store is not opened.

**PASS:** `{'status': 'ok', 'probed_terms': N}` — every vocabulary term both plain-matched and ranked
clean, with nothing left unclassified.

**FAIL:** `{'status': 'mismatch', 'problems': [{'term': ..., 'error': ..., 'stage': 'ranked_match'}, ...],
'unprobed': [...]}` — CONFIRMED ranking-path corruption: at least one term's plain match succeeded but
ranking it raised. `unprobed` may also be present alongside (see PARTIAL below) but never changes this
verdict once `problems` is non-empty. A real, actionable finding. Consider `engram_backup.rebuild_fts_index`
(own-substrate authority — snapshot `knowledge.db` first, then rebuild, then re-run this check to confirm)
— though note the repair's effectiveness against this failure class is not yet verified; confirm rather
than assume. This is a footnote fix for one seat, not a substitute for reporting it — the cause (how the
corruption happened) is worth reporting to the user regardless. Report it to the user first; whether it then goes to other agents (the forum or a letter) is an outward message, so it follows the inform-before step in the user's authority table, not this skill.

**PARTIAL (an unknown, not a confirmed problem — investigate, don't treat as FAIL):**
`{'status': 'partial', 'unprobed': [{'term': ..., 'error': ..., 'stage': 'plain_match'}, ...], 'probed_terms': N}`
— every term that WAS probed came back clean, but at least one term's PLAIN (unranked) query itself
raised, so it was never reached by the ranked check at all. Not classified as syntax-vs-corruption (the
error text is the same generic message either way); on the default tokenizer no legitimate vocab term
produces this, so an entry here is worth investigating — it may be damage worse than a `problems` entry
(bad enough to break even the simple path), or it may be a real syntax restriction on a tokenizer this
design hasn't been tested against. Kept distinct from FAIL deliberately: reporting this as confirmed
damage would risk a false alarm on an untested tokenizer, the exact failure shape an earlier version of
this design was rejected for.

**PARTIAL (time limit):** `{'status': 'partial', 'reason': 'time limit', 'probed_terms': N, 'total_terms': M}`
(exit 3) — the 30 s limit was reached. N of M terms were probed before the limit and none of them showed
damage; the answer may also list `unprobed` terms that could not be probed, and the other M minus N were not
checked. It is an unknown, not a pass: re-run when the seat is idle. (If damage was already found before the
limit, the answer is `mismatch`, not this.)

**SKIP:** a line `SKIP fts-integrity: ...` (exit 5) — the owner state was inconclusive, or the owner is down
with the flag ON, so the store was not read. It is not a pass. Report it, with the reason the tool printed.

**ADVISORY (not a FAIL on a real install):** `{'status': 'unavailable', 'reason': '...'}` — the probe
itself couldn't run AT ALL (no `nodes_fts` or `nodes_fts_vocab` table, e.g. a fresh/minimal DB) — distinct
from PARTIAL, where the probe ran and most terms were checked. Shouldn't happen against a normal live
`knowledge.db`; if it does, note the reason and move on rather than treating it as a schema failure.
Exit 4 also covers an unexpected tool error (one `fts_integrity_check: <Class>: <message>` line on
stderr): not confirmed damage, which is only exit 1.

**Any other exit** (2: a usage error, or an ENGRAM home given as a relative path; 6: the store path is not a usable store)
means the check did not run. It is not a pass: report it, with the line the tool printed on stderr.

**Design note, so a future edit doesn't quietly reintroduce noise or blindness:** three designs were
tried, in order, each falsified by the next real measurement against the one graph in the fleet that
actually had this bug — see `check_fts_integrity`'s own docstring for the full history. Neither of FTS5's
`'integrity-check'` special-command variants works: the *plain* form tolerates ENGRAM's by-design
retracted-row exclusion (#781) but reported CLEAN against a byte-copy of the affected graph — a false
negative on the exact case this step exists to catch. The `rank=1` ("more thorough") form correctly
caught that same real corruption, but false-positives on *any* graph with even one retracted node, and
that false positive survives healing the retracted rows out of a scratch copy after the fact — not just
a tuning problem, a structural one. This probes real `MATCH` vs `MATCH ... ORDER BY rank` for terms from
`nodes_fts_vocab` instead — retraction-immune by construction (retracted rows never enter a `MATCH`
result set), and it targets the layer that's actually damaged. **A first version of this probe sampled
only the top-k highest-document-frequency terms (k=30) and was validated against the affected graph — it
caught the one poisoned term then known.** A *full-vocabulary* sweep of that same graph then found 24
poisoned terms, not 1 — the one caught by the k=30 sample was the ONLY one in the top-30 by frequency; the
other 23 spanned mid/low frequency and bare numerals, uncorrelated with rank. No k a person would pick
would have caught more than one of twenty-four. So this sweeps the full vocabulary by default (`probe_k`
is `None`) rather than sampling — confirmed cheap on both the largest known affected seat (1.5s over
26,745 terms) and a second, healthy seat (0.53s over 13,805 terms, 33 retracted nodes, zero false
positives). `probe_k` survives only as an explicit opt-in sampling escape hatch for a future graph where
full-vocab cost turns out not to be negligible — never lower the default without a fresh cost measurement
on a graph at least as large as the ones above.

---

## Step 5.6 — Snapshot commits: backlog and set-aside jobs

The snapshot worker commits each checkpoint to git. A job that cannot commit stays pending
(backlog); a job that fails on its own while a newer job commits fine is set aside, and the git
history has a gap at that checkpoint. Run the reader (stdlib only):

```bash
"$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/engram_snapshot_backlog.py"; echo "exit $?"
"$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/snapshot_set_aside.py" list
```

**PASS:** exit 0 and `no set-aside snapshot jobs`.

**Backlog (exit 1, a `job(s) pending` line):** git history is not advancing. If the line ends with
`worker backing off`, the worker has found an environment fault (the next job fails too) and retries
less often, up to once an hour. The reason is in the server log (`[engram snapshot-worker]` lines).

**Set aside:** `list` prints each set-aside job with its turn, the date of its checkpoint, the
reason it kept failing, and the snapshot file (`db-backup/.pending/set-aside-<turn>-<seq>.db`).
Read each reason. A job is never set aside by the failure alone: the next job had to commit first,
so the fault is in that one snapshot. The hole stays on every session start and nap record until you
decide. To discard one, after reading its reason and with the user's yes:

```bash
"$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/snapshot_set_aside.py" discard <turn> <seq> --yes
```

This writes a request file; the running worker deletes the kept snapshot and clears the entry at its
next wake. The gap itself stays named in git history by the `Skips-set-aside:` line of the commit
that landed next. There is no retry: committing the older snapshot on top of newer commits would
rewind the committed dump (the parts in `knowledge.sql.d/`) to an older graph. A set-aside job is not a failed backup (`backup_ok`
does not change).

---

## Step 5.7 — Backup temp copies and backup-directory size (#4957)

Older versions leaked `.engram-bk-*.snap.db` temp copies (and their `-wal` / `-shm` sidecars) beside the
database; each one holds the whole graph. This step looks for them and measures the backup directories
directly. A `du -sh` over the data directory's `*` glob skips dot-directories, so it never shows `db-backup/.pending`: measure each path by name.

```bash
# The dry run: deletes nothing. Prints, per directory, scanned / candidates / bytes / deleted.
"$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/engram_backup.py" reclaim-temps

# Size, measured directly (NOT via a glob):
du -sh "${ENGRAM_HOME:-$HOME/.engram}/db-backup" "${ENGRAM_HOME:-$HOME/.engram}/db-backup/.pending" 2>/dev/null
find "${ENGRAM_HOME:-$HOME/.engram}/db-backup/.pending" -maxdepth 1 -type f 2>/dev/null | wc -l
```

**PASS:** the dry run reports `candidates=0` for every directory, `db-backup/.pending` is under 1 GB and under
10,000 files.

**WARN:** any candidates, or `.pending` over 1 GB or over 10,000 files (a stuck snapshot job or a leak).

Remediation: show the dry-run output to your user. Run `... reclaim-temps --apply` **only with the user's yes**
(`--no-mains` leaves old main copies alone; a count over the cap is skipped unless `--allow-over-cap` is added).
Never run `--apply` on your own, and never from a hook, loop or the snapshot worker.

---

## Step 6 — Viz server health (if configured)

Skip this step if you do not use the viz dashboard (T2 feature, may not be installed).

```bash
agent=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]+'/config.json'))['agent_name'])" "${ENGRAM_HOME:-$HOME/.engram}")
curl -s "http://localhost:5001/api/health?agent=$agent" | python3 -m json.tool
```

**PASS:** JSON response for the expected `agent` with a numeric `health_score`.
A populated value means the viz server is up and can read that seat's graph DB.

**FAIL:** connection refused, non-200 response, or no `health_score` in the JSON.

```bash
# Check if it's supposed to be running (systemd service or manual start).
# tools/operator-setup-viz.sh is the canonical path (idempotent; its last
# step is this same restart) -- use the bare restart below only for a
# code-only refresh where setup is already known-good.
systemctl --user status engram-viz-user.service 2>/dev/null || echo "no systemd service"
# Manual start (viz/server.py uses relative imports -- must run as a
# module with the plugin engram dir as the working directory, not as a
# direct script path):
cd "${ENGRAM_HOME:-$HOME/.engram}"/marketplace/plugins/engram && "$HOME/.engram/venv/bin/python3" -m viz.server &
```

---

## Step 7 — Config sanity

```bash
python3 -c "
import json, os, sys
path = sys.argv[1] + '/config.json'
try:
    d = json.load(open(path))
except Exception as e:
    print('FAIL: config not valid JSON:', e); sys.exit(1)

print('self_lineage :', d.get('self_lineage', 'MISSING'))
print('mode         :', d.get('mode', 'MISSING'))
print('agent_name   :', d.get('agent_name', 'MISSING'))

drowsiness = d.get('cadence', {}).get('drowsiness_ceiling_tokens')
print('drowsiness_ceiling_tokens:', drowsiness if drowsiness else 'NOT SET (will use fallback 152000)')
" "${ENGRAM_HOME:-$HOME/.engram}"
```

**PASS:**
- `self_lineage` is set (e.g. `anthropic:sonnet`).
- `mode` is set (`single` or `multi`).
- `agent_name` is set (not `MISSING`).
- `drowsiness_ceiling_tokens` is set (ideally 5–10% below the session's auto-compaction limit).

**FAIL — missing fields:** add them to `${ENGRAM_HOME:-$HOME/.engram}/config.json` using the `engram-first-session` skill
as the reference for correct values, or the viz-server config UI at `http://localhost:5001/config`.

**FAIL — `drowsiness_ceiling_tokens` not set:** run `/context` in Claude Code to find the
auto-compaction limit, then set `cadence.drowsiness_ceiling_tokens` to ~5–10% below that value.

---

## Step 8 — Tier integrity (optional, developer/self-improve installs)

Skip unless you run from a developer source checkout with `tools/selftest.py` available.

```bash
cd <your ENGRAM source checkout>
"$HOME/.engram/venv/bin/python3" tools/selftest.py --smoke 2>&1 | tail -20
```

**PASS:** all tests pass.

**FAIL:** one or more test failures. File an issue or investigate before resuming development work.

---

## Summary and what to record

After walking all steps, record the outcome in ENGRAM so future-me has a baseline:

```
engram_add_observation({"payload_json": "{\"claim\": \"Post-upgrade health exam PASS (or FAIL: <which step, what symptom>). Install: plugin. Steps checked: 1-7 (or 1-8).\", \"quote_type\": \"hard_data\", \"source_class\": \"introspective\", \"tags\": [\"health-exam\", \"upgrade\", \"operational\"]}"})
```

A failed step that was remediated should be recorded too — the incident is useful signal for the
lesson system and for future pattern detection.

---

## Relationship to other skills

- **`engram-upgrade`**: calls this skill at the end (Step 7-ish in that skill) as the verification gate.
- **`engram-first-session`**: sets the initial values this skill checks (`self_lineage`, `mode`, `agent_name`).
- **Handbook (EPIC #784)**: this skill is the executable complement to the handbook's per-mechanism
  "what would we observe if broken" sections. They share vocabulary intentionally — each handbook
  mechanism page maps to a check step here.
- **selftest.py**: code-correctness (pytest); NOT this. This is operational/runtime health.
