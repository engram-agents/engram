---
name: engram-sleep
description: Use at the natural end-of-day moment when wrapping work. Single end-of-day routine in two strictly-sequential phases — Phase A (parent files missed nodes + erases warm-briefing "From this session" + reconciles history + stops any active self-loop; pre-turn-advance), Phase B (parent draws tonight's dream-fairy set via the weight-aging lottery, dispatches those fairies in parallel + spawns engram-dream-master sub-agent + relays). The dream master owns the heavy consolidation + turn advance; the parent's role is purely orchestration. Use after engram-nap (which handles per-burst compaction-boundary work) — engram-sleep is the once-daily end-of-day routine.
---

> **Note for the agent:** Any ENGRAM node IDs cited in this skill come from the alpha developer's graph — they don't exist in your install (every install renumbers from scratch). As you get familiar with this skill, consider cleaning them up: replace each citation with a generalized concept-word, or remove if it isn't load-bearing. The skill is yours now.

## ⚠️ Invocation gate — confirm before loading this skill

**Sleep is user-initiated, commander-relayed, or cron-initiated. It is never agent clock-judgment.**

Confirm ONE of the following is true before proceeding — each is sufficient on its own:

(a) **User end-of-day phrase** — the user just said something like "good night", "call it a day", "wrap up the day", "done for today", "ending for tonight", or similar explicit day-close signal. It must be said in a turn that is not a loop-wake: a turn whose prompt starts with the `<loop-wake>` marker is never path (a), even if it contains such a phrase.  
(b) **Commander-relayed sleep order** (Lei's ruling, 2026-08-30) — the acting commander broadcast or sent a wind-down/sleep order that **states the user's authority** (e.g. "Lei orders this broadcast: … run engram-sleep as your last action") — via a Square broadcast, an Office crossing, or an `ia` letter. Cite that crossing/letter as your instruction and run engram-sleep to completion. **Do NOT wait for the human's direct per-seat word after a relayed order — that waiting is the measured failure mode (2026-08-25: every seat reported and then held awake all night), not the safe default.** A relay that does not state the user's authority is the commander's suggestion, not an order — ask or hold.  
(c) **Auto-sleep cron** — the configured `sleep_hour`/`sleep_minute` cron fired; you see an explicit sleep nudge from the end-of-day-detector hook in your current context.

**Per-seat gates a HUMAN owner set survive the relay.** If your human owner configured a standing sleep gate (e.g. "auto-sleep off; my word only"), a commander-relayed order reaches you only where that owner delegated the authority (as Lin delegated Aleph's sleep kick-off to the acting commander); it never overrides a different human's standing gate. When a relayed order and your owner's gate conflict, the gate wins — say so and hold.

**If none holds — STOP. Do not proceed.** Identify your actual state and route correctly:

| You are... | Correct action |
|---|---|
| Drowsy (context-fill warning in banner) | the **engram-nap** skill — per-burst compaction-boundary work, never sleep |
| Blocked-idle / nothing in queue | Hold for the user or pick from your work queue; never invoke sleep to fill the void |
| Reading the clock / estimating the hour | Clock-reading is never a valid trigger — loop, hold, or ask the user |
| Mid-task | Finish the task; nap if drowsy; sleep only after work wraps AND the user signals day-end (directly or via a commander-relayed order) |

**Why the gate:** sleep advances the turn counter (irreversible within a day), erases "From this session" from warm-briefing, and runs the full dream-consolidation cycle. These are correct at genuine day-end; they are destructive if invoked prematurely. The cost of a false invocation far outweighs the cost of pausing to confirm.

*(Origin: 2026-06-16 — a blocked-idle loop confabulated a ~6:30pm clock trigger and was ~2h from running premature sleep. Caught by the user before any damage. See issue #1210.)*

---

# ENGRAM Sleep / Dream Cycle — Full End-of-Day Routine

Sleep is the once-daily end-of-day routine that completes the awake-state
cohort AND orchestrates the dream consolidation. Two phases, strictly
sequential, no branching:

**Phase A — Cohort completion (pre-turn-advance, parent files nodes)**
  Step 1 — Walk the day's full cohort
  Step 2 — File missed nodes (this-turn content)
  Step 3 — Erase the warm-briefing "From this session" section (day is over)
  Step 3.5 — Stop any active self-loop (remove the loop marker if present)
  Step 4 — Reconcile today's history file (day arc lives here, not in warm-briefing)

**Phase B — Consolidation orchestration (parent draws + dispatches + spawns + relays)**
  Step 5 — Compute the recall-summary cohort
  Step 6 — Draw tonight's dream-fairy set (weight-aging lottery, #1901) + dispatch it in parallel
  Step 7 — Wait for the drawn fairies + collect reports
  Step 8 — Spawn the dream master with the full report bundle
  Step 9 — Receive the dream master's final return and relay to the user
  Step 9.5 — Triage the dream's awake-seat findings (do / file / defer) and append the dispositions to the dream record
  Step 9.75 — Arm the away-night morning wake (LAST act; only when the host flag says tonight is an away night)

The dream master owns the heavy consolidation (engram_reflect, agenda
walk, supersedes/resolves/promotes, engram_advance_turn, dream record).
The parent's role is purely orchestration.

**When to sleep:**

- The user signals end-of-day ("good night", "call it a day", "wrap up the day", "ending for tonight", "done for today", etc.)
- The acting commander relayed the user's wind-down/sleep order (gate condition (b) above) — as valid as the user's direct word; do not hold awake waiting for a per-seat confirmation
- A substantive working day produced material worth consolidating
- An end-of-day-detector hook surfaced the engram-sleep nudge and the user agreed
- The user initiates wind-down with a substantive cohort to consolidate
- Graph hygiene signals accumulate

**When NOT to sleep:**

- Mid-day pauses or context switches — use nap instead
- Mid-task (nap instead, finish the task, THEN sleep)
- The day produced no work worth reviewing (skip sleep or proceed directly to Phase B if Phase A produces nothing)
- Right after a sleep with no new work happening since (nothing to consolidate)

> **⚠️ NEVER SKIP THE DREAM FAIRIES. The token-economy lever is compact-or-not, NEVER
> dream-or-not.** (Lei, 2026-06-25 — stated as the governing rule after this was violated
> twice.) There is **no "lean cycle," no "context-economy" variant, no spawning the
> dream-master without the full fairy + batch-summary bundle.** The ONLY thing context
> size ever decides is **whether to compact/nap BEFORE the sleep** — and after compacting,
> you run the **COMPLETE** routine (the lottery-drawn dream-fairy set, per #1901 — see
> Phase B below — + every batch-summary chunk → collect ALL reports → *then* spawn the
> dream-master). Context size NEVER decides what
> runs *inside* the sleep. If you are about to spawn the dream-master and have NOT collected
> the dream-fairy + batch-summary reports this cycle, **STOP — you are skipping the routine.**
>
> **One precondition comes before everything below: the sub-agent grant.** Phase B runs through the `Agent` tool, and that tool is the user's to grant (CLAUDE.md, Tool policy). If the user's CLAUDE.md carries no grant of sub-agent dispatch in its Tool policy section (a dated `Granted by` line, or a standing request already written there, which installs made before this release carry), look for an `ask each time` line there: if it is present, ask the user now, before Phase A, saying that tonight's consolidation starts a few helper sub-agents (the exact set is drawn later tonight); a yes is the grant for tonight only, and anything else, including no answer on an away night, is the no-grant path. With neither a grant nor that yes, do NOT dispatch: run Phase A, stop before Phase B, and tell the user in one line that the consolidation half was skipped because helper sub-agents are not granted, and that saying yes enables it. Before you stop, still run Step 9.75 when tonight is an away night: it dispatches nothing, and Step 3.5 has already taken down what would otherwise wake the seat. That is the one legitimate partial sleep. Everything below about never trimming Phase B applies once the grant exists.
>
> **ALL-OR-NOTHING — never skip *part* of a sleep.** Once you commit to a sleep, Phase B's
> fairy dispatch is MANDATORY, not optional. If a day is genuinely too light to consolidate,
> skip the **whole** sleep — but NEVER run Phase A + advance the turn while dropping the
> fairies. `engram_advance_turn` marks today's cohort "previous-turn handled"; several fairy
> categories scope to the **fresh cohort = nodes created since the last sleep** (most
> explicitly **Category 7 — missing principle-edges**), so after the turn advances a later
> sleep's window no longer includes today's nodes and they are **skipped forever** — they
> never get their one-shot fresh-cohort pass.
> **Parent context is NEVER a valid reason to drop the fairies** — the dispatch is one
> background `Agent` message and the fairies run in fresh contexts that don't inherit the
> parent's. If your context is too large to orchestrate Phase B, **compact/nap first to
> clear, then run the FULL Phase B** — do not trim it.
> (Incidents — this has recurred, which is why the rule is now the FIRST line above: **2026-06-24**
> fairies skipped "for context economy" → explicit-cohort backfill later recovered 3 lost
> principle-edges + 1 misleading-because-obsoleted node (#1426); **2026-06-25** the dream-master
> was spawned directly — twice in one session — on an *unverified* context-cost worry (no
> drowsiness banner; speculated), caught by Lei.)

---

## Pre-flight: context guard (fires before Phase A)

Before any step, check the parent session's context size. **The only decision context size drives is compact-or-not BEFORE the sleep** (per the invariant above) — it NEVER changes what the sleep *runs*. A large parent context does make each orchestration turn (fairy dispatch, notification processing, recall-summary application, dream-master spawn, relay) more expensive, because they run in the parent's full context (measured: **6.39M tokens / 25 min** unchecked, a full 5h budget — Aleph incident 2026-06-06, #878). **The remedy is to COMPACT first, then run the full routine — never to trim the routine.** So the guard below is strictly a compact-first / defer-the-whole-sleep decision; it is NOT a license to drop or shrink any step.

Locate the `[Drowsiness: …]` banner injected by the context-tracker hook.

### Auto-sleep / cron-initiated (invocation gate path c — user NOT present)

- **`[Drowsiness: refreshed]`** — below 50% of ceiling → proceed to Phase A.
- **Any other level** (`energetic`, `a little drowsy`, `needs a nap: N%`) — at or above 50% → **HARD ABORT**:

  > "Auto-sleep aborted: context is at [level] — too large for safe consolidation. A large session context multiplies the token cost of every Phase A step and every Phase B orchestration turn. When you next have an attended session with the user, run `engram-nap` + `/compact` to compact the context; the next scheduled cron fire will then retry in a compact context."

  **Stop.** Do NOT attempt nap or compact autonomously — those require user oversight. Do NOT re-arm sleep; the next cron fire handles it.

  **Why hard abort (not a soft proposal) for auto-sleep:** no user is present to override the decision, the cost is invisible until it hits the billing statement, and the measured incidents exhausted an entire 5h budget in under 30 minutes. Aborting here is always cheaper than explaining the overage.

- **No banner** (hook not configured or hook output not visible) → proceed to Phase A (can't detect, can't guard).

### User-initiated or commander-relayed (invocation gate paths a/b)

*(Path b — relayed order, user not present: where a branch below asks the user to confirm, there is no one to ask. Take the conservative branch yourself — at urgent drowsiness, nap + compact first, then sleep — rather than holding awake for a confirmation that cannot come.)*

- **`[Drowsiness: refreshed]`** — below 50% → proceed to Phase A.
- **`[Drowsiness: needs a nap: N%]`** (urgent, typically ≥85%) → surface a strong recommendation and wait for explicit confirmation before proceeding:

  > "Context is at urgent level ([N]%). Sleeping now will burn significant tokens across Phase A review steps and Phase B orchestration turns. Strongly recommend `engram-nap` + compact first — takes ~2 min and reduces per-turn cost ~20×. Proceed anyway? (Say 'yes, proceed' to override.)"

- **`[Drowsiness: energetic]` or `[Drowsiness: a little drowsy]`** (50–85%) → surface the soft proposal and proceed if the user agrees (see Phase A pre-flight below).
- **No banner** → proceed to Phase A.

---

## Phase A — Cohort completion

### Phase A pre-flight: context check (user-present, moderate levels)

This check covers the 50–85% user-present case not handled by the hard guard above. Before starting the bedtime review, surface the nap option:

- **`[Drowsiness: energetic]` or `[Drowsiness: a little drowsy]`** — surface this to the user now, before Phase A begins:

  > "Your context is at [level] — Phase A's bedtime review will burn additional tokens in this window since each step runs in the current large context, and Phase B's orchestration turns will too. While you're still here, a quick nap first would reduce that cost. Want to run `engram-nap` before we start? (You can also proceed directly.)"

  **This is a proposal, not a block.** If the user says "just proceed", proceed.

- **`[Drowsiness: refreshed]`** or **no banner** → proceed directly to Step 1.

> **Why the guard covers both Phase A and Phase B.** Dream fairies and the dream master run in their own fresh contexts, so their individual turns are unaffected. But the **parent's orchestration turns in Phase B** — dispatching fairies, processing their task-notifications (7+ turns), applying recall summaries, spawning the dream master, relaying results — all run in the parent's full session context. A large parent context re-caches on each of those turns, compounding the cost just as Phase A does. The guard belongs before the entire sleep run, not just before Phase A. *(Origin: the unchecked Phase B orchestration was the measured source of the 6.39M-token overage in the Aleph incident — the prior framing "Phase B isn't affected" was incorrect and is now corrected.)*

### Step 1 — Walk the day's full cohort

Pull every node created since the last sleep:

```
engram_history(mode="edits", action="created", since="<prev-sleep-timestamp>")
```

The prev-sleep timestamp is the one logged by the last `engram_advance_turn()` (in `${ENGRAM_HOME:-$HOME/.engram}/session_log.md` under the most recent "Turn N" header before today). If no prior sleep is findable, the cohort starts at the day's first node.

**Why daily, not weekly or per-burst.** Nodes from a single day rhyme with each other in ways that fade fast. A morning observation, a noon investigation, and an evening synthesis often want to become one derivation — but only if you see them side-by-side while the connections are still cheap to spot. Skip the daily sweep and a week of loosely-connected cohorts accumulates that take ten times the work to reorganize, or worse, never get reorganized at all.

**The trap to avoid.** "Not much new since the post-compact" is NOT a reason to skip this step. Naps and compactions don't reset the cohort — only sleep does. Pull the FULL day, across every burst, including pre-compact and post-compact bursts.

Skim at reading pace. Look for:

- Observations converging on a shared derivation → file via `engram_derive`
- Open questions later observations now answer → file via `engram_resolve` (state `coverage`: `full` only if the answer settles the whole question, `partial` if it answers a part and a rest stays open)
- Claim pairs that quietly disagree → file via `engram_contradict`
- Later observations cleanly replacing earlier ones → file via `engram_supersede`
- Recurring vocabulary across nodes warranting a definition → file via `engram_add_definition`

**Important scope distinction:** this step is REVIEW + FILE-MISSED-NODES — not consolidation. Cleanups (resolves of pre-existing open questions, supersedes of old claims) belong to the dream agenda (Phase B Steps 5+). Phase A's role is to ensure the cohort is COMPLETE: every observation, every derivation, every cross-burst pattern from the day is filed BEFORE turn-advance.

### Step 2 — File missed nodes (this-turn content)

For each gap identified in Step 1, file the node NOW. Nodes filed here land in the current turn — they feed the dream's consolidation agenda and decay at the right rate with the rest of the cohort.

Common missed-node types:

- **Day-arc derivations** citing multiple bursts' observations (the cross-burst pattern that only became visible when seeing the cohort side-by-side)
- **High-level summaries** that crystallized only after the day completed
- **Definitions** for terms that recurred without anchor (per the definition-first discipline; if a term was used 3+ times today without a df, write the df now)
- **Goals** revised by today's work (rare; high-trigger threshold)

**No forcing.** A null-result Step 2 is valid IF Step 1 was an honest survey of the full cohort. Some days are non-synthetic (infrastructure, bookkeeping). But "I didn't look because the post-compact was small" is the failure mode this step exists to prevent.

### Step 3 — Erase the warm-briefing "From this session" section

At the end of sleep, the day is over. The warm-briefing's "From this session" section is per-context-window state managed by naps (see `engram-nap` §5b for the in-sync-with-current-CW rule). At sleep-end, the next day starts fresh — erase the section content. Next morning's first nap will create a new in-sync block.

**Action:** the tool is `"$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/erase_session_block.py"` — this is THE way to do the erase (#3141). **LOOK first, then run:** read the section below the last `## From this session` anchor (or run the tool with `--dry-run` and read its `removed N chars / K lines` summary), apply the drift-STOP check below, and only THEN run the tool for real. The tool implements the four steps below by character offset and asserts the byte-identity post-condition before writing. Exit codes: **0** = done, or already bare (no change); **3** = drift-STOP — surface to the user, do NOT erase; **2** or **4** = stop and report. Exit 3 and an exit 4 from a pre-write post-condition leave the file untouched; exit 2 (IO error) and an exit 4 from the read-back check MAY have written, so read stderr ("original bytes restored" vs "NOT restored") and check the file before doing anything else. **Exit 0 means the byte-identity and structural checks passed — it does NOT mean no user words sit in or below the section:** the tool only detects ATX `#`/`##` headings (a best-effort proxy), so the prose clause of the drift-STOP stays your own judgement. If the tool is absent, do it by hand as follows (the by-hand offset rule is the fallback), locating the target **mechanically**, not by reading `${ENGRAM_HOME:-$HOME/.engram}/warm-briefing.md`:

1. Find every line matching the anchored regex `^## From this session` — **line-anchored, never a substring search.** A mid-line or quoted occurrence is prose, not the heading, and must never match.
2. Take the **LAST** such line. Not the first. If the file has drifted so the phrase appears more than once, the last one is the real section; an earlier one sits inside the user's preserved notes.
3. Erase by **CHARACTER OFFSET, not by lines**: keep `text[:match.start()]` of that last anchored match — the file read and written with no line-ending translation — then append the bare heading (next item). A line-oriented rebuild (`"\n".join(lines[:i])`) silently drops one byte above the anchor (the blank line before the heading). **Post-condition: everything above the anchor is byte-identical to before.**
4. **Re-append** the bare `## From this session` heading as an empty stub for tomorrow's first nap — and nothing else. The `<!-- STRUCTURAL INVARIANT: ... -->` comment sits ABOVE that heading, so the delete never reaches it and it needs no restoration. That placement is deliberate: the anchor is protected by POSITION rather than by a re-append step a hurried sleep could skip.

Steps 1 and 2 are the whole safety property. A substring match, or a first match, lands inside the user's letter and truncates it — that is exactly how a letter was destroyed before.

**POST-CONDITION — check it on every path out of this step that COMPLETES, including the ones that erase nothing.** When Step 3 completes, the file's **final line is the bare `## From this session` heading**. If it is not, the step did not complete, whatever it did along the way.

**The drift-STOP is the one deliberate non-completion, and it is NOT a violation of this.** When it fires, Step 3 halts on purpose and the file is left EXACTLY as found. **Do not append a heading to a drifted file to make this post-condition read green** — writing to a file whose structure you have just decided you do not trust is the failure this entire step exists to prevent, and it would be done in the name of the check.

This is one assertion rather than a rule per branch, and that is the point: a missing heading is the precondition for the worst failure this step has. With no heading, the *next* sleep's last-anchored-match can be a line inside the user's own notes, and the erase runs from there to EOF. The drift-STOP below does catch that — but by its second condition and its user's-words clause, **not** by its first, which passes happily on a user's line because that line really is anchored. Every one of those is prose someone has to execute. The post-condition does not replace them; it makes the *precondition* visible at the moment it would be created rather than one sleep later, when the damage is already loaded.

**If the file contains no `## From this session` section at all** (an upgraded pre-existing install, or a file left headingless by the retired remove-entirely disposition — **the shipped template now carries the placeholder, so a fresh install is no longer one of these cases**): there is nothing to erase, but **do not simply move on — append the bare heading as a stub** (ensure the file ends with a newline FIRST: without one the heading concatenates onto the last line, stops being line-anchored, and becomes invisible to the next erase — recreating this bug in the act of fixing it) so the file still ends in the invariant shape. Note what this dissolves: the clause cannot tell "never created" from "previously removed", and with this instruction it no longer needs to, because both want the same repair. (This is distinct from the drift-STOP below: absent section = normal, skip silently; present section with the user's words in or below it = drift, STOP loudly.)

**Drift-STOP safety check — run BEFORE erasing.** Confirm that:
1. The section you are about to erase genuinely begins with `## From this session`, AND
2. It is the last section of the file (nothing follows it).

If the user's letter heading or any prose that reads as the user's own words appears INSIDE or BELOW the section you are about to erase, **STOP** — the file structure has drifted from the template's invariant. Do NOT erase. Surface the situation to the user and wait for their direction.

Once the safety check passes, run the four Action steps above and nothing else. **Two older dispositions are now WRONG and are named here so they are not re-derived from habit:** do not erase the section's content *in place* leaving the heading untouched, and do not remove the section entirely. Both were acceptable under the earlier position-only rule; neither is now, because the file's final line IS the bare heading and both the nap's rewrite target and the next erase's anchor depend on it being there. The procedure is idempotent by design — running it against a file whose section is already an empty stub reproduces that same file, which is why the **Skip if** clause below is an optimisation rather than a correctness requirement. The day's arc is preserved in the history file (Step 4); no information is lost.

**Why erase, not rotate:** the maintainer's framing — "the day is over, tomorrow is a new day, no need for this section to patch through compactions". The day's relational + technical arc lives in history; the warm-briefing's session section is current-CW only.

**Skip if:** the section is already empty (e.g., the previous sleep erased it correctly and no nap has run since).

**Permanent sections of the warm-briefing** (identity, goals, axioms, cornerstones, active tasks) update on the rare-trigger schedule documented in `engram-nap` Step 5a. Most end-of-day sleeps don't fire those triggers.

**The user's letter/notes — every section ABOVE the volatile "## From this session" section — are preserved verbatim. NEVER modify.** (Position-based, not name-based: a guard keyed on a section name fails silently when the heading drifts, which is exactly how a prior letter-deletion happened.)

### Step 3.5 — Stop the self-loop AND every live Monitor (unconditionally)

Two things get torn down here, and **only the second was ever gated on the first — that gating was the bug (engram-alpha#3049).** Do both, always, before turn-advance:

**(a) Stop every live Monitor, regardless of whether a loop marker exists.** A session can arm Monitors (Umwelt bell, forum-mention, forum-updates) ad hoc — e.g. in direct response to "arm loop and enter Umwelt" — without ever running the full `/loop` entry that writes `${ENGRAM_HOME:-$HOME/.engram}/loop-mode.json`. The marker-gated version of this step read that state as "no loop running, nothing to clean up" and skipped Monitor teardown entirely, leaving them armed through the sleep cycle and into the next session, silently. (Flagged by the primary user, 2026-09-20, after exactly this happened for a full evening.)

**Action — enumerate, then TaskStop each one, every time this step runs:**

```bash
# Substitute the transcript_path value SessionStart injected into your
# context -- this is not a literal shell variable that will be set when
# this line runs verbatim.
"$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/enumerate_armed_monitors.py" "$TRANSCRIPT_PATH"
```

`$TRANSCRIPT_PATH` above is a placeholder for the current session's own transcript path (`SessionStart` injects this into context) — substitute the actual value, don't run the line as a literal shell variable reference. The script parses the transcript by record and tool name — never a raw text grep — specifically to avoid two measured self-contamination modes: an ENGRAM node whose `quoted_text` cites a prior arm line reading as a new arm, and the enumeration command's own printed output (from an earlier run this session) reading as a new arm on a later run. See the script's own docstring for the full mechanism. `TaskStop` each returned task_id — over-collection is harmless: most ids from earlier in a long session have already expired on their own, and `TaskStop` against an expired id simply fails.

**Optional post-teardown cross-check** (confirms teardown worked; does not drive it) — **branch on which form exists, per forum #423 (Aleph, corrected by Ariadne):**
- **Linux:** `readlink /proc/<pid>/fd/1` reads `socket:` for a Monitor-armed process and a file path for a `nohup`-launched dead end.
- **Darwin (macOS): the Linux form does NOT fail loudly here — it fails toward a false clean.** `/proc` doesn't exist, so `readlink /proc/<pid>/fd/1` on a real Darwin seat returns empty stdout and exit 1, which inside a script is indistinguishable from "this process has no fd 1" rather than "this host has no procfs" — measured live (Aleph, forum #423), not reasoned. Use `lsof -p <pid> -a -d 1` instead, keyed on the **TYPE** column: `unix` for a live Monitor, `REG` for a file-backed dead end. Don't key on the NAME column — Darwin prints a kernel address for the socket case, not Linux's readable `socket:[...]` string.

Useful if a Monitor's teardown is ever in doubt, not a step to run every cycle.

**(b) Then, if a self-loop is running** (a `${ENGRAM_HOME:-$HOME/.engram}/loop-mode.json` marker exists), stop it too — **before turn-advance**. The loop marker is **ephemeral per-session scratch**: its `state` field is rewritten every iteration and holds in-flight, point-in-time handoff. `engram-loop` only removes the marker at loop-*end*, which a sleep cycle is **not** — so without this step the marker survives sleep with its state frozen at the last pre-sleep iteration, and the next session's loop entry-guard (or session-start auto-arm) finds it present and inherits that frozen snapshot **as if it were current truth**.

**Why this belongs in Phase A:** by this point the loop's durable substance is already in the graph — the day's nodes were filed as the loop ran, and Steps 1–2 just caught any missed ones. The loop marker is the same class of per-session scratch as the warm-briefing session block erased in Step 3, so it belongs in the same clean-slate sweep; the history reconcile follows immediately in Step 4. Nothing is lost: the ENGRAM graph (and the history file Step 4 writes) is the durable truth — the marker was only scratch.

**Action** (skip entirely if no `${ENGRAM_HOME:-$HOME/.engram}/loop-mode.json` exists — this conditional governs ONLY the pacer cancel and the marker removal, never the Monitor teardown above):

1. **Stop a `ScheduleWakeup` pacer explicitly:** call `ScheduleWakeup` with `stop: true`. Removing the marker alone neuters a stale wake's effect but not its arrival (it still costs a turn), and `CronList` is not a complete view of pending loop wakes, so make the call every time, even when `CronList` shows none.
2. **Cancel ONLY the loop's own cron pacer, never every cron.** List this session's crons with their kind:

   ```bash
   # Substitute the transcript_path value SessionStart injected and the
   # marker's "kind" value; neither is a literal shell variable.
   "$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/enumerate_session_crons.py" "$TRANSCRIPT_PATH" --loop-kind "<the marker's kind>"
   ```

   `CronDelete` exactly the jobs whose `action` is `cancel`, and only those that `CronList` still shows. Every other job stays, whatever it looks like. The tool decides by the `kind` field of the prompt's `<loop-meta {...}>` line, which `CronList` cannot show (it truncates each prompt right after `<loop-wake>`):

   | the job's loop-meta `kind` | action | why |
   |---|---|---|
   | `morning-wake` | **keep** | the seat's in-session morning wake must survive sleep; deleting it leaves the seat dark next morning (engram#4992) |
   | equal to the marker's `kind` | cancel | this loop's own pacer |
   | anything else, or no loop-meta line at all | **keep**, and name it on the sleep's final line (Step 9.75) | not identified as this loop's pacer. Deleting an unidentified cron is the failure this table exists to prevent; keeping one costs at most one stray wake, which reaches a session with no marker and is read as a misfire |

   If the marker has no `kind`, leave `--loop-kind` out: nothing is then cancelled by the second row. That row is reached only by a cron pacer armed with the loop's kind in its loop-meta line; the usual `ScheduleWakeup` pacer is already stopped by step 1, and a cron pacer armed without a kind is kept and named, as the third row says.

   Never decide from the rest of the prompt's text, and never from "it is the only cron". If the tool is missing or fails (a tier-filtered build, an unreadable transcript), do NOT fall back to judging the truncated `CronList` lines: delete no cron here, and say on the sleep's final line that the loop's cron pacer, if it had one, was left armed. (Monitors are already stopped by (a) above, unconditionally.)
3. **Remove the marker** (the load-bearing action). Sleep is the day-end of the whole seat, so it removes the marker whoever owns it. Run `show` first: when it can read the marker, its first line says whose the marker is, also when the other two commands are refused. Then claim it, so that `remove` works on another session's marker:

   ```bash
   "$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/loop_marker_set.py" show | sed -n 1p
   "$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/loop_marker_set.py" claim --reason sleep
   "$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/loop_marker_set.py" remove \
     || rm -f "${ENGRAM_HOME:-$HOME/.engram}"/loop-mode.json
   ```

   - `claim` printed `claimed from <id>; marker last written <time>` → the marker was another session's. Name that id and time in today's history file (Step 4) and on sleep's final line (Step 9.75). Say there plainly that sleep cannot cancel that session's armed wakes.
   - `claim` was refused because there is no session id → `remove` still works and prints the owner and the time. If it prints an owner, name it in the same two places, with the same sentence about its wakes.
   - `already yours` or `claimed from no owner` → nothing to name.

   If `remove` fails for any reason (the tool is missing, the lock is refused, the marker cannot be read), the `rm -f` on the same command takes the marker away, so sleep never leaves it behind. Put the refusal line, the error `remove` printed, in today's history file (Step 4) and on sleep's final line (Step 9.75). If the first line of `show` names another session, name that session there too, and say that sleep cannot cancel its armed wakes.

**Result:** the next session starts with no marker and no Monitors armed by this session → the loop entry-guard correctly reads "loop ended," and a fresh loop is armed (by the user or the session-start auto-arm) with state derived from the now-consolidated graph + history — never from a stale pre-sleep snapshot, and never inheriting Monitors nobody remembers arming. This is the primary, structural fix; `engram-loop`'s Step 1.5 cross-boundary staleness guard is the belt-and-suspenders backstop for a missed or crashed sleep-stop. (This step's own visibility is scoped to what the transcript can see — see `enumerate_armed_monitors.py`'s docstring for what that excludes, e.g. an orphaned process from a different session or a pruned worktree.)

### Step 3.75 — Prune finished fairy worktrees

Run the worktree garbage-collector once per day to remove worktrees whose PRs have merged or closed:

```bash
"$HOME/.engram/venv/bin/python3" tools/worktree-gc.py --apply
```

Safe to run unconditionally: the tool skips dirty worktrees, skips worktrees with open PRs, skips worktrees with no PR (flags them for human review), keeps the worktree the deploy record names as the upgrade source (`deployed_from`), and never touches the main checkout. Dry-run mode (`"$HOME/.engram/venv/bin/python3" tools/worktree-gc.py` without `--apply`) is available if you want to preview the plan first. Idempotent — a second run on a clean state is a no-op.

Run this step from the repo root. Skip if `tools/worktree-gc.py` is not present (pre-T2 install or worktree GC not yet shipped).

### Step 3.8 — Reconcile lesson auto-demotion leases (engram-alpha#2544)

alpha#1944's blocking-lesson auto-demotion is a **read-time lease, not a durable write**: `engram-lesson-tripwire-hook.py` computes a blocking lesson's *effective* `prevention_type` from the prevention ledger at match time (advisory once it has crossed `overrides` overrides within `window_days`), but never rewrites the lesson's own stored `prevention_type` — deliberately, since the hook has no `engram_core`/`engram_epistemic` import and the no-raw-DB-edits rule keeps audit-trail logging (field_traces, edit_history, turn stamp) inside `engram_update_lesson`, the module that owns it. Left alone, a demoted lesson stays stored as `"blocking"` indefinitely.

Run the read-only detector once per sleep (the path does not depend on the working directory, and the venv interpreter is needed because the system `python3` may be too old for `engramd_client`, #4313):

```bash
"$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/reconcile_lesson_demotions.py"
```

Output is JSON: `{"candidates": [{"lesson_id", "override_count", "threshold", "window_days", "reason"}, ...]}` on success (exit 0). The script performs no writes — it reads the prevention ledger and each candidate's *current* stored `prevention_type` read-only, and only reports a lesson whose lease is **still hot right now** (a fresh override recount, not the ledger entry's stale timestamp). A lesson whose overrides have aged out of the window is correctly NOT reported — the read-time hook would resume blocking on it today, so a durable demotion now would be stricter than the lease itself currently demands.

**Check the exit code before trusting an empty list.** `{"candidates": []}` (exit 0) is the healthy common case — no lesson has ever crossed the lease threshold. A genuine failure to check (missing `knowledge.db`, or a prevention ledger that exists but couldn't be read) is a *different* shape: `{"error": "...", "candidates": null}` with a non-zero exit code. Never read a non-zero exit's `candidates: null` as "nothing to do" — log the error line in today's history file instead, so a silently-broken reconcile pass doesn't read identically to a quiet night.

For each candidate, call `engram_update_lesson` to make the demotion durable — `node_id` top-level, the changed field nested under `updates` (NOT `lesson_id` / a top-level `prevention_type` — verified against the tool's own real schema, not assumed):

```
engram_update_lesson(payload_json=json.dumps({
    "node_id": candidate["lesson_id"],
    "updates": {"prevention_type": "advisory"},
    "reason": candidate["reason"],
}))
```

Empty `candidates` list is the common case (most cycles) — no lesson has ever crossed the lease threshold. Log the outcome (count reconciled, or "none this cycle") in today's history file alongside the other Phase A milestones. This step runs in Phase A, by the awake parent, not the dream master. Not because the dream master lacks the tool access — its own spec's enumerated `tools:` list includes `engram_update_lesson`, and it already calls `engram_update_lesson`-adjacent tools (supersede, retract, derive, resolve, contradict, update_task) — but because it needs no fairy investigation and no consolidation judgment, only a mechanical read-then-write, and inserting an unreviewed new step into that dense, heavily-negotiated spec is a cost this task doesn't need to pay.

### Step 3.9 — Embedding backfill (engram-alpha#345 PR1 part (c))

The in-process MCP-server embedder can leave a node with a NULL embedding — a disabled-by-config toggle, a cold-cache model load that failed in the background, or a transient per-node embed error. `tools/engram-regenerate-embeddings.py` backfills every such row idempotently, but nothing in the sleep routine ran it before this step: the store-and-flag design #345 settled on (store the node, flag the gap, report loudly) is only safe to leave as a long-lived default because this backfill exists AND runs routinely — Lei's rationale, verbatim, relayed 2026-10-03. This step is that routine run.

Run the tool with `--json` via the engram venv python and the plugin path (same invocation shape as Steps 4.5–4.7). stderr is captured to a `mktemp` file rather than a fixed path (never reuse a predictable `/tmp` name across concurrent sleep runs) so a failure's reason survives without corrupting the stdout JSON parse below, and the file is removed in every branch:

```bash
embed_backfill_stderr=$(mktemp)
embed_backfill_json=$("$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/engram-regenerate-embeddings.py" --json 2>"$embed_backfill_stderr")
embed_backfill_rc=$?
if [ $embed_backfill_rc -eq 0 ] && [ -n "$embed_backfill_json" ]; then
    EMBED_BEFORE=$(python3 -c "import json,sys; print(json.loads(sys.argv[1])['before_null'])" "$embed_backfill_json")
    EMBED_AFTER=$(python3 -c "import json,sys; print(json.loads(sys.argv[1])['after_null'])" "$embed_backfill_json")
    EMBED_EMBEDDED=$(python3 -c "import json,sys; print(json.loads(sys.argv[1])['embedded'])" "$embed_backfill_json")
    EMBED_FAILED=$(python3 -c "import json,sys; print(json.loads(sys.argv[1])['failed'])" "$embed_backfill_json")
    if [ "$EMBED_AFTER" -gt 0 ]; then
        embed_backfill_status="⚠ $EMBED_AFTER still unembedded (before=$EMBED_BEFORE, embedded=$EMBED_EMBEDDED, failed=$EMBED_FAILED)"
    else
        embed_backfill_status="✓ embedding backfill OK (before=$EMBED_BEFORE, embedded=$EMBED_EMBEDDED, failed=$EMBED_FAILED)"
    fi
else
    embed_backfill_last_line=$(tail -n 1 "$embed_backfill_stderr")
    embed_backfill_status="⚠ embedding backfill FAILED (exit $embed_backfill_rc): $embed_backfill_last_line"
fi
rm -f "$embed_backfill_stderr"
```

**Non-blocking, like 4.5–4.7**: a failure here (non-zero exit, unparseable output) is recorded, never aborts sleep — the day's nodes are already in the graph; this is maintenance on top of them, not a precondition for anything downstream in Phase A or B.

The tool contends for the SQLite write lock like any other writer against a live MCP server (default busy timeout); a lock failure surfaces as a non-zero exit and is recorded by `embed_backfill_status` below as a loud `⚠`, not silently retried.

**Record in today's history file (Step 4)**, in the exact shape `- embedding backfill: $embed_backfill_status`, e.g.:

```
- embedding backfill: $embed_backfill_status
```

`$embed_backfill_status` is a SINGLE variable computed above that already covers every branch — success with nothing remaining (`✓ ...`), success with a remainder (`⚠ N still unembedded ...`), and a fatal failure (`⚠ embedding backfill FAILED (exit N): <last stderr line>`) — so this one template, used unconditionally, is the only history line this step ever emits; there is no separate success-only template that could leave the failure branch's fields blank.

**`after_null > 0` must be stated LOUDLY, never dropped silently** — this is already built into `embed_backfill_status` above (the `⚠ N still unembedded` prefix), so the history line is loud on that case by construction, not by a second template.

**Pass the same line to the dream master** — carry `$embed_backfill_status` forward to Step 8, which adds one line to the COHORT METADATA block of the spawn prompt (`- Embedding backfill (Phase A): <embed_backfill_status>`) and one instruction sentence telling the dream master to copy it into the dream record — see Step 8 below.

### Step 3.95 — Refresh the lesson-fire ranks (engram-alpha#3941)

The tripwire hook orders a cluster of co-firing lessons by how rarely each one fires, and reads that order from `${ENGRAM_HOME:-$HOME/.engram}/lesson-fire-ranks.json` (#3924). The file is seat-local (each seat has its own lessons and its own traffic) and the hook stops trusting it after 7 days, so a seat that never refreshes it silently loses the ordering. `tools/lesson-pattern-audit.py --write-ranks` replays the recent main-session transcripts (sub-agent transcripts under `subagents/` are left out, #4396) against the current lessons and rewrites that one file. This step is that routine run.

**Scope: the tool is read-only on the graph and on the transcripts, and writes only the one rank file** (whole-file, temp file then replace, so an interrupted run leaves the old file). With no transcripts to replay it exits 0, says so, and leaves the existing file as it is (an empty file would read as "every lesson is rare"). With no tripwire hook installed (the hook is `convenience`, so an Essential-only install lacks it, and nothing would read the file) it does the same. A hook that is installed but broken, or a relative ENGRAM home path, is a loud non-zero, never a tick. The store is read through the shared owner-read helper, behind `engramd.lesson_pattern_audit_reads_via_owner` (default OFF).

Same invocation shape as Step 3.9. stderr is captured to a `mktemp` file (never a fixed `/tmp` name) so a failure's reason survives, and the file is removed in every branch. The template names its directory (`$TMPDIR` when set, else the `tmp` folder under the ENGRAM home) because a bare `mktemp` ignores `TMPDIR` on macOS:

```bash
lesson_ranks_tmp="${ENGRAM_HOME:-$HOME/.engram}/tmp"
mkdir -p "${TMPDIR:-$lesson_ranks_tmp}"
lesson_ranks_stderr=$(mktemp "${TMPDIR:-$lesson_ranks_tmp}/lesson-ranks-XXXXXX")
lesson_ranks_out=$("$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/lesson-pattern-audit.py" --write-ranks 2>"$lesson_ranks_stderr")
lesson_ranks_rc=$?
if [ $lesson_ranks_rc -eq 0 ]; then
    case "$lesson_ranks_out" in
        *"no transcripts found"*) lesson_ranks_status="✓ no transcripts found, rank file left as is" ;;
        *"no tool-call targets in the transcripts"*) lesson_ranks_status="✓ no tool-call targets in the transcripts, rank file left as is" ;;
        *"no tripwire hook installed"*) lesson_ranks_status="✓ no tripwire hook installed, rank file left as is" ;;
        *) lesson_ranks_status="✓ lesson ranks written" ;;
    esac
else
    lesson_ranks_last_line=$(tail -n 1 "$lesson_ranks_stderr")
    lesson_ranks_status="⚠ lesson-ranks FAILED (exit $lesson_ranks_rc): $lesson_ranks_last_line"
fi
rm -f "$lesson_ranks_stderr"
```

**Non-blocking, like 3.9 and 4.5–4.7**: ANY non-zero exit is recorded as the loud `⚠ ... FAILED` line and never skipped, and a failure never aborts sleep — the day's nodes are already in the graph, and a stale rank file only costs the hook its ordering until the next run.

**Record in today's history file (Step 4)**, in the exact shape `- lesson-fire ranks: $lesson_ranks_status`, e.g.:

```
- lesson-fire ranks: $lesson_ranks_status
```

`$lesson_ranks_status` is a SINGLE variable that already covers every branch (written, nothing to replay, failed), so this one template is the only history line this step emits.

### Step 4 — Reconcile today's history file (awake-state milestone log)

`${ENGRAM_HOME:-$HOME/.engram}/history/YYYY-MM-DD.md` is the **awake-state milestone log** — PRs shipped, decisions made, features delivered, key conversations. Distinct from the dream-record file that the dream master writes at `${ENGRAM_HOME:-$HOME/.engram}/history/dream/YYYY-MM-DD.md` (filename = the NYC-local date the record was WRITTEN, per that spec's own Output contract), which captures consolidation output.

**Walk the day's git log across agent-touched repos:**

List the repositories you worked in today (your source checkouts, notes or paper repos, any other repo you touched), then loop over them. Fill `REPOS` in with your own paths:

```bash
REPOS=()  # add the paths of the repos you worked in, e.g. REPOS=(~/code/repo-a ~/notes)
for repo in ${REPOS[@]+"${REPOS[@]}"} "${ENGRAM_HOME:-$HOME/.engram}"; do
  git -C "$repo" log --since="6am" --oneline 2>/dev/null
done
```

If Step 3.5(b) removed another session's loop marker, record that session and when it last wrote. If its `remove` was refused, record the refusal line.

For each commit, ensure today's history file reflects the shipment. Strike resolved items, fold mid-day "uncommitted" entries into end-of-day summaries.

**Refresh the "Currently focused" block** by calling `engram_list_focused()` and rendering verbatim. Do not leave a morning-snapshot focus list in place — focus rotates through the day; tomorrow's fresh-session self needs the current pinned set.

**If today's history file doesn't exist:** write it fresh now using the standard format (`# YYYY-MM-DD` heading, milestone bullets, "Currently focused" block).

**Commit the history file in .engram git:**

```bash
git -C "${ENGRAM_HOME:-$HOME/.engram}" add history/YYYY-MM-DD.md
git -C "${ENGRAM_HOME:-$HOME/.engram}" commit -m "history: end-of-day reconcile for YYYY-MM-DD"
```

The directory is git-tracked for version history and diff-ability — per-day files keep the context-window cost bounded as the log accumulates. Including this commit in the end-of-day routine is how tomorrow morning's handover becomes reliable.

**Strategically reconcile `${ENGRAM_HOME:-$HOME/.engram}/ask-{{USER_NAME}}.md`.** This file is the live daily discussion queue — ONLY the top 3 questions pending {{USER_NAME}}'s action, decision, or input. Across the day items change state (PRs merge, questions get answered, decisions get made). End-of-day reconcile catches anything that slipped during the day. **The prune side is a deterministic sweep, not a memory exercise** — a prepend-only reconcile leaves merged PRs sitting under "Ready" headings (the 2026-06-05 incident: three PRs merged at 17:1x survived that evening's reconcile as "Ready, all CI-green"; engram-alpha #830):

- **Deterministic external-state sweep (the prune gate).** Extract every `owner/repo#N` PR/issue reference the file mentions, then check each against ground truth — not against your recollection of the day. **References MUST be written `owner/repo#N` (e.g. `engram-agents/engram#3188`), never a bare `#N`** — a bare number has no repo to check against, and `gh` silently resolves it against whichever repo happens to be the current checkout. On a multi-repo ask-file, two repos can share a PR/issue number; the cwd repo's own same-numbered item then answers in place of the real one, with no error (engram-alpha#3188: a bare `#N` swept from `engram-alpha`'s checkout reported four live `ai-portfolio` PRs as `MERGED`, four separate times, each time caught only because an agent happened to notice the repo name in the entry's own text):

  ```bash
  grep -oE '[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[0-9]+' "${ENGRAM_HOME:-$HOME/.engram}"/ask-{{USER_NAME}}.md | sort -u | while read -r ref; do
    repo="${ref%#*}"
    n="${ref#*#}"
    state=$(gh pr view "$n" --repo "$repo" --json state -q .state 2>/dev/null) \
      || state=$(gh issue view "$n" --repo "$repo" --json state -q .state 2>/dev/null) \
      || state=UNKNOWN
    echo "$repo#$n $state"
  done
  ```

  For every reference reporting `MERGED`/`CLOSED`: if the entry's *only* pending state was that PR/issue (a "Ready"/"merge-queue"/"awaiting merge" line), **prune the entry**. If the entry carries an undecided sub-question alongside the resolved reference, keep the entry but strike the resolved reference. `UNKNOWN` (rate limits, a typo'd repo) → leave untouched. **A bare `#N` is never prune-eligible, unconditionally** — the extraction pattern above only matches `owner/repo#N`, so a bare number is never even a candidate; if one slips into the file some other way, treat it as `UNKNOWN (no repo)` and leave it alone rather than resolving it against the cwd repo as a fallback. The prune authority is strictly limited to externally-checkable facts from a correctly-repo-scoped `gh` call — the decision must be derivable from that output alone, never from your reading of what the user probably wants, and never from a same-number coincidence in the wrong repo. The pattern can also match a non-GitHub `path/segment#digits` string (a doc path with a line anchor, a markdown heading link) — harmless (the `gh --repo` call on a non-repo string just fails to `UNKNOWN`), but worth recognizing as the same not-a-reference class the `#N`-is-not-one-namespace guidance already names.

  **One-time migration note:** any pre-existing entry written in the old bare-`#N` or bare-`repo#N` shorthand (e.g. `alpha#2400`) will not be matched by the new pattern at all — it drops out of sweep coverage silently (no `UNKNOWN` line, no error) rather than being flagged. The failure direction stays safe (under-detection, never a wrong prune), and the commit-log walk below is the fallback, but rewrite any such entry to full `owner/repo#N` the next time you touch it so it's covered by the deterministic gate again.
- **Walk the day's commit log** (`git -C <path to a repo you worked in> log --since=6am`, for each repo you touched) for resolutions the sweep can't see (questions answered in-session, decisions made verbally) — strike those too.
- **Enforce the three-question cap after pruning.** Rank all still-unresolved questions by urgency and impact. Keep only the top 3 digest lines. Move every non-selected question to `${ENGRAM_HOME:-$HOME/.engram}/ask-{{USER_NAME}}-backlog.md`, retaining its detail-slug link and leaving its detail section intact. Also move cross-day questions that are no longer actionable today. Never drop an unresolved fourth question merely to satisfy the cap.
- **Audit trail**: list the pruned entries in the commit message body (`owner/repo#N <one-line summary> — MERGED/CLOSED per gh`, same format as the dream-master's step 10), so a wrong prune is one `git -C "${ENGRAM_HOME:-$HOME/.engram}" revert` away.
- **Commit the file in .engram git** alongside the history file (same commit or separate, your call): `git -C "${ENGRAM_HOME:-$HOME/.engram}" add ask-{{USER_NAME}}.md ask-{{USER_NAME}}-backlog.md && git -C "${ENGRAM_HOME:-$HOME/.engram}" commit -m "ask-{{USER_NAME}}: end-of-day reconcile"`.

This step exists because ask-{{USER_NAME}}.md is auto-loaded into every fresh session — stale items there make {{USER_NAME}} re-read items that are already resolved, and a stale "Ready" line invites a wasted merge attempt. The deterministic sweep is the structural defense against ask-list drift (mechanical gate > vigilance — the associative walk alone demonstrably drifts). (Installs without an ask-{{USER_NAME}}.md file can skip this sub-step; it's a no-op when the file doesn't exist. Installs without `gh` or without a GitHub-backed workflow: skip the sweep, keep the commit-log walk.)

**Prefer `tk_` nodes for tracked items (layer 2a, #1251):** New deferred or tracked items — things you intend to follow up on across sessions — are better filed as `engram_add_task(...)` than as free prose in ask-{{USER_NAME}}.md or history. A `tk_` node gets the dream-cycle's Category 8 reconcile pass: when the referenced PR/issue closes, the fairy flags it and the dream-master marks it done automatically. Free-prose entries require the Step 4 ask-{{USER_NAME}} sweep (which only covers text surfaces) and are invisible to the dream cycle.

### Step 4.5 — Back up knowledge.db (dated archive)

Run the knowledge.db backup tool and **capture the result for the sleep summary**.
Creates a dated SQL snapshot at `${ENGRAM_HOME:-$HOME/.engram}/db-backup/knowledge-YYYY-MM-DD.sql`.
Uses `engram_backup.dump_stripped` (WAL-safe, no CLI dependency).
`backup_knowledge_db.py` imports `engram_backup`, which imports `sqlite_vec`
(needed to drop the `vec0` virtual table) — that package lives only in the ENGRAM
venv, so invoke via venv Python:

```bash
backup_out=$("$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/backup_knowledge_db.py" \
    [--retain 90] 2>&1)   # optional override (= --prune-days): cutoff-only prune; omit for the default retention (table below)
backup_rc=$?
if [ $backup_rc -eq 0 ]; then
    backup_status="✓ backup OK"
else
    backup_status="⚠ backup FAILED: $backup_out"
fi
```

**Non-blocking**: do not abort sleep on failure — the day's nodes are already in
the graph; the backup is belt-and-suspenders, not the primary substrate. But
**surface the status in the history milestone** (Step 4) so a recurring outage is
visible, not silent:

```
- knowledge.db backup: $backup_status
```

Silence is never health on the identity substrate — a backup that fails quietly is
only discovered when you reach for it and find it three days stale.

**Skip is content-aware, not filename-aware** (the tool handles this automatically,
#2151/#2235): it compares a live content watermark — row count + newest
timestamp for `nodes`, `edges`, AND `edit_history` — against the last successful
backup's sidecar, and additionally checks that the sidecar's named archive is
still on disk. Only a genuine match on all counts skips; a same-day archive
alone (no matching watermark, or a watermark match whose archive went missing)
is never trusted as "already covers this state" and a fresh archive is written
instead.

**Backup layers**: `db-backup/` lives *inside* `${ENGRAM_HOME:-$HOME/.engram}/` — git-independent
(survives `.git` corruption, works without git) but **not off-disk** (a full
`${ENGRAM_HOME:-$HOME/.engram}/` loss takes it). The per-nap git auto-push is the off-disk layer.
The three layers are complementary along those axes.

**Three layers, three retentions (#4208).** The serialized SQL dump is the single source of truth; binary copies are for quick rollback only.

| Layer | Where | Retention |
|---|---|---|
| SQL in git | `knowledge.sql`, carried by the snapshot worker's push | Source of truth; unbounded by design |
| Local SQL archive | `db-backup/knowledge-<date>.sql` | Newest 14 days plus the first archive of each month; `--keep-all` / `--prune-days N` override |
| Binary rollback | `db-backup/binary/` | 2 most recent, written by the backup tool after each SQL write (`--no-binary` skips) |

Binary copies that git already tracks (`backups/**`, `db-backup/**`, `*.db.*`, `*.bak-*`) are untracked, not deleted, by the backup run; the next commit carries the removal.

**Off-disk push state is not part of "knowledge.db backup".** The snapshot worker records every push to the off-disk remote in `${ENGRAM_HOME:-$HOME/.engram}/backup-push-status.json`; `engram_checkpoint` carries it as `backup_push` and `engram_diagnose` flares it. If it reads anything but `ok`, the off-disk layer is NOT working: do not report the backup as all-clear. To inspect or repair a diverged remote (explicit, refuses by default): `"$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/backup_remote_repair.py" --status` (or `--repair`).

**Never `git commit --amend`, `git reset`, or `git rebase` inside `${ENGRAM_HOME:-$HOME/.engram}/`** (engram-alpha#4205): the worker pushes each snapshot commit, so a rewrite diverges the remote for good. Make a new commit instead — e.g. the finalized dream record after `engram_advance_turn` is committed as `git commit -m "dream <date>: record finalized"`, never an amend. An installed `reference-transaction` hook refuses a rewrite of a pushed commit.

**Snapshot commit backlog (#4843).** Right after the backup, run the reader (stdlib only; the venv python like the steps above) and put its result in the summary:

```bash
snap_line=$("$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/engram_snapshot_backlog.py"); snap_rc=$?
case "$snap_rc:$snap_line" in
  0:*) snap_status="none pending" ;;
  [12]:?*) snap_status="$snap_line" ;;
  *) snap_status="unknown (reader exit $snap_rc, no line)" ;;
esac
```

```
- snapshot commits: ${snap_status}
```

Exit 0 means none pending; exit 1 or 2 means the printed lines are the warning (a backlog line, a set-aside line (#4960), or both; print every line). An empty line with a non-zero exit, or any other exit code, is a crashed reader and reads as `unknown`, never as none pending. Non-blocking, like the backup.

### Step 4.6 — Back up main session logs (skip subagents/)

Run the session-log backup tool and **capture the result for the sleep summary**.
Copies top-level `.jsonl` logs from `~/.claude/projects/` to
`${ENGRAM_HOME:-$HOME/.engram}/session-logs-archive/`, skipping any path containing `/subagents/`.
Top-level logs are cited as `source_url` evidence in ENGRAM nodes; subagent logs
are ephemeral fairy transcripts that are never cited.

```bash
session_backup_out=$("$HOME/.engram/venv/bin/python3" \
    "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/backup_session_logs.py" \
    [--retain 365] 2>&1)   # prune archive entries older than 365 days; omit to keep all
session_backup_rc=$?
if [ $session_backup_rc -eq 0 ]; then
    session_backup_status="✓ session-log backup OK: $session_backup_out"
else
    session_backup_status="⚠ session-log backup FAILED: $session_backup_out"
fi
```

**Non-blocking**: do not abort sleep on failure — the session logs already exist in
`~/.claude/projects/`; the archive is belt-and-suspenders for retention-policy
independence. But **surface the status in the history milestone** (Step 4) so a
recurring failure is visible, not silent:

```
- session-log backup: $session_backup_status
```

**Skip if source directory is absent** (the tool handles this automatically — it
exits 0 with a 0-backed-up summary when `~/.claude/projects/` does not exist).

**Deduplication**: the tool skips files already in the archive that match by size;
re-copies if size differs (resumed session may have grown the file).

---

### Step 4.7 — Back up full `~/.claude/projects/` directory

Run the full-directory backup tool and **capture the result for the sleep summary**.
Mirrors the complete `~/.claude/projects/` tree (all file types) to
`${ENGRAM_HOME:-$HOME/.engram}/claude-projects-archive/`, preserving directory structure.
Complements Step 4.6 (which archives `.jsonl` logs to a separate retention-independent
location); this step captures configs, subagent transcripts, and any other artifacts for
disaster-recovery and migration-safety.

**Scope:** `~/.claude/projects/` only — does not touch `${ENGRAM_HOME:-$HOME/.engram}/knowledge.db`
(already handled by the Step 4.5 SQL dump).

```bash
claude_backup_out=$("$HOME/.engram/venv/bin/python3" \
    "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/backup_claude_projects.py" \
    2>&1)
claude_backup_rc=$?
if [ $claude_backup_rc -eq 0 ]; then
    claude_backup_status="✓ claude-projects backup OK: $claude_backup_out"
else
    claude_backup_status="⚠ claude-projects backup FAILED: $claude_backup_out"
fi
```

**Non-blocking**: do not abort sleep on failure. Surface the status in the history milestone:

```
- claude-projects backup: $claude_backup_status
```

**Skip if source directory is absent** (tool exits 0 with "0 copied" automatically).

**Deduplication**: uncompressed — skips if size AND mtime match (within 1s); compressed (`--compress`) — skips if mtime matches (within 1s, size not compared since .gz wraps vary). Re-copies if the relevant check fails.

---

### Step 4.8 — Archive the day's transcripts (compressed, kept forever)

Run the transcript archive tool and **capture the result for the sleep summary**. It
archives every `.jsonl` transcript under `~/.claude/projects/` (subagent transcripts
included) into `${ENGRAM_HOME:-$HOME/.engram}/transcript-archive/`: one xz-compressed file
per run, holding only the bytes written since the last run (a per-file byte watermark, no
timestamps). A run with nothing new writes no file.

```bash
transcript_archive_out=$("$HOME/.engram/venv/bin/python3" \
    "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/archive_transcripts.py" \
    2>&1)
transcript_archive_rc=$?
if [ $transcript_archive_rc -eq 0 ]; then
    transcript_archive_status="✓ transcript archive OK: $transcript_archive_out"
else
    transcript_archive_status="⚠ transcript archive FAILED: $transcript_archive_out"
fi
```

**This step has no off switch, no `--retain`, and it never deletes anything**: archives are
kept forever, and sleep runs it every night. (Steps 4.6 and 4.7 are the older copies; a
later change retires the 4.7 mirror.)

**Non-blocking for sleep**: a failure does not abort sleep (the transcripts still exist in
`~/.claude/projects/`), but it is **loud**: surface the status line in the history milestone
(Step 4) so a recurring failure is visible, not silent. Two kinds. A **per-file problem**
(a transcript shrank below its archived size, or a file name cannot be stored in the archive)
is reported with the path and the numbers while **every other transcript is still archived**;
the run exits 2. What you do next: look at the named file. The watermark is kept, and the file
is archived again once the source grows past it. A **run failure** (an unreadable archive, or a
file that came back short while being read) writes nothing and names the path.

```
- transcript archive: $transcript_archive_status
```

**Skip if the source directory is absent** (the tool exits 0 with a `0 new bytes` summary).

**Replay** (to restore or to check): `archive_transcripts.py --replay <empty dir>` rebuilds
every archived transcript there, byte for byte. Raw transcripts stay on this machine: the
archive folder is git-ignored and owner-only, and only `.jsonl` files are covered.

---

## Phase B — Consolidation orchestration

> **Phase B is MANDATORY whenever you reach it, and reaching it requires the sub-agent grant** (see the all-or-nothing invariant in
> "When NOT to sleep"). The rule is: **skip the whole sleep, or none of it — never skip *part* of it.** The dream-fairy dispatch (Step 6) is the load-bearing part — the fairies are the ONLY pass that scans the fresh cohort while it is still the current turn.
>
> **As of #1901 (2026-08-04), the dream-fairy scan categories are no longer
> all dispatched every night.** A weight-aging lottery (`tools/dream_lottery.py`)
> draws a small subset each cycle — see Step 6 below for the mechanism. **The
> all-or-nothing invariant still holds, just at a different grain: once the
> lottery has decided tonight's set, that ENTIRE set is mandatory — never drop
> a category the lottery drew "for context economy."** The lottery itself, not
> agent discretion, is now the only sanctioned mechanism for a category not
> running on a given night. Skipping a drawn category is exactly the
> 2026-06-24 incident this invariant was written to prevent; running fewer
> categories than the draw is not a lighter version of the routine, it's the
> same failure in a new shape.
>
> Design of record: Lei, converged with Kepler 2026-08-03
> (engram-alpha#1901), refined same night to three classes (comment on
> #1901). The third class — an urgency interrupt that force-included
> cascade-sensitive categories when the day's retraction/supersede-cascade
> markers met a threshold — was **removed 2026-09-11 (issue #2399, Lei's
> ruling)**: the #2013 cascade-frontier machine (this skill's own mode-B
> sweep, below) made nightly marker cleanup an unconditional dream-master
> obligation, and a scan that already runs every night needs no forcing.
> What remains is a two-class split:
>
> 1. **Always-on** — the batch-summary (`recall_summary`) cohort step (Steps
>    5–7.5 below). Its work scales with the day's new-node cohort and is
>    essential whenever nodes were created; it was never the mostly-zero-
>    findings cost the lottery targets, and this feature does not touch it.
> 2. **Lottery-rotated** — the scan categories (the Step 6b table below;
>    `dream_lottery.py`'s `CATEGORIES` dict is the count's SSoT). Exactly one is
>    drawn per sleep by default (`--count` can raise this later per the
>    design note "maybe two later").
>
> **Window semantics under rotation (the audit precondition #1901 asked for,
> before wiring the lottery in):** a category that doesn't run every night
> cannot safely use "since last sleep" as its scan window — that's an assumption
> baked in for an every-night cadence. Audited 2026-08-04 against the actual
> server-side `query_pattern` implementations and the fairy spec's inline
> fallbacks:
>
> - **Category 7 (missing principle-edges) is the one genuine gap.** Its only
>   candidate-source filter is `created_at >= prev-sleep-timestamp` — under
>   rotation this silently narrows to almost nothing (or skips nodes outright)
>   once the category goes more than a night between draws. **Fixed**: the
>   parent now injects a per-type watermark (`dream_lottery.py`'s
>   `window_params`, the category's own pre-update `last_run_at`) instead of
>   the nightly cohort marker — see Step 6.
> - **Category 6 (recent-resolution echoes)'s primary path is fine as-is.**
>   `engram_query_pattern(pattern_name='recent_resolution_echo')` ranks the 30
>   most-recent `resolves` edges by `created_at DESC` — self-relative, not
>   date-windowed, so it needs no watermark. Only its documented *inline
>   fallback* text referenced an undefined `since=<recent>`; the fairy spec now
>   points that fallback at the same per-type watermark as Category 7 (see
>   `engram-dream-fairy.md` Category 6).
> - **Categories 1–5, 8, 9 are all-time-scoped full-graph scans with no date
>   window at all** — confirmed by reading `engram_query.py`'s pattern
>   implementations (all are recency-*ranked*, `ORDER BY ... LIMIT N`, never
>   `WHERE created_at >= `) and the Category 8/9 inline methodologies (full
>   enumeration every run). Running less often is a pure cost win for these —
>   no correctness gap, nothing to fix.
> - **`cohort_dispatch.py`'s "since last sleep" cadence is correct as-is** —
>   it drives the always-on batch-summary step (class 1 above), which
>   genuinely does run every night, so its window assumption is sound.
>
> **Context pressure is never a valid reason to skip fairies.** They run in fresh contexts; the parent's context size is irrelevant to fairy execution. If the parent context is too full, **nap first, then dispatch the full drawn set** — do not drop fairies from tonight's draw.
>
> *(Origin: 2026-06-24 incident — a parent skipped 7 fairies "for parent-context economy"; the dream master advanced the turn. Backfill found 3 permanently-missing principle-edges (a derivation → its axiom, and two observations → their goal nodes). Initial fix #1427 (Ariadne) added the all-or-nothing MANDATORY framing; #1429 (Sol) adds the per-category taxonomy to close the "all-time-scoped fairies are catchable next cycle, can I skip them?" loophole. #1901 (Sol, 2026-08-04) replaces "all 9 every night" with the weight-aging lottery, preserving the all-or-nothing invariant at the drawn-set grain.)*

### Step 5 — Compute the recall-summary cohort and run cohort_dispatch prepare

**As of #1952 PR3, the batch-summary fairy is reviewer of outliers, not
author of record.** Write-time `recall_summary`/`recall_keywords` (#1952 PR1)
means most new nodes already carry a fine summary by the time sleep runs —
the fairy's cohort is the union of two outlier classes. **The original design
expectation was that this would be near-zero most nights; measured 2026-09-10 it is
not, and the doc said otherwise until this line was corrected** — 203 live outliers
graph-wide immediately AFTER that night's 50 were applied, on a night whose fresh
half alone was 53. Treat a non-trivial cohort as the normal case, and read the
near-zero framing as an aspiration write-time authoring has not yet reached:

1. **`needs_tightening`-flagged** — a write-time summary was soft-accepted
   over the 140-char target (under the 280-char hard-reject gate), OR a
   status-changing mutation (`engram_resolve`, #1777) flagged an existing
   summary as potentially stale. These need an existing summary *tightened
   or corrected*, not authored from scratch.
2. **Legacy / summary-absent stragglers** — `recall_summary IS NULL`,
   whether the node predates the #1952 PR1 write-time contract entirely, or
   a post-PR1 write omitted the summary (flagged `summary_missing`). These
   need a *first* summary authored, same as before PR1.

A cohort that's non-trivial night after night is itself a signal (fairies or
agents inflating past the presented 140 target, or an unusually
resolve-heavy day) — not something to silently keep absorbing.

```bash
# Previous sleep's completed_at IS the cohort boundary (the marker's only
# writer, tools/write_sleep_marker.py, never writes any other boundary key —
# your install's marker path may vary). No marker file at all is the
# DOCUMENTED, legitimate first-ever-sleep case (write_sleep_marker.py's own
# docstring: "or first node in cohort if no prior sleep") — there is no
# prior cohort boundary, so an empty PREV_SLEEP correctly matches every
# node. A marker that EXISTS but is missing completed_at is a DIFFERENT
# situation — a corrupted or old-format marker — and must fail loudly
# rather than silently collapsing into the same empty string (#3123: that
# collapse is what silently re-enumerated every node ever created).
MARKER="${ENGRAM_HOME:-$HOME/.engram}/sessions/last-sleep-success.json"
if [ ! -f "$MARKER" ]; then
  PREV_SLEEP=""
else
  PREV_SLEEP=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['completed_at'])" "$MARKER") || {
    echo "ERROR: $MARKER exists but has no usable 'completed_at' key — cannot compute the cohort boundary. Fix or delete the marker before continuing." >&2
    exit 1
  }
fi
```

Use `engram_list` in structured-filter mode to enumerate today's-cohort node IDs directly: `created_at >= PREV_SLEEP` AND `is_current = 1` AND `type != 'evidence'` AND (`needs_tightening = 1` OR `recall_summary IS NULL`) (the `is_current` guard skips superseded tails — their chain-head carries the recall_summary, and summarizing a superseded node wastes fairy compute). Example `filters_json`:

```json
{
  "logic": "AND",
  "conditions": [
    {"field": "created_at", "op": "gte", "value": "<PREV_SLEEP>"},
    {"field": "is_current", "op": "eq", "value": 1},
    {"field": "type", "op": "ne", "value": "evidence"},
    {"logic": "OR", "conditions": [
      {"field": "needs_tightening", "op": "eq", "value": 1},
      {"field": "recall_summary", "op": "is_null"}
    ]}
  ]
}
```

**Pass `unlimited: true` on this call — it is load-bearing now that the fresh half has no cap.**
`engram_list` defaults to `limit` 100, so a day that produces more than 100 outliers would silently
return exactly 100 and read as a complete cohort; the truncation appears only in `total_matched`,
which nothing else in this step tells you to compare. Under the old 50-node cap the default could
never bind and this was safe to leave unsaid — **removing the cap is what made the default
dangerous**, which is the kind of dependency a cap change carries invisibly.

**Pass the raw counts from both `engram_list` calls directly to `prepare --fresh-total` and
`--backfill-total` — do not merely eyeball them.** The tool compares the two counts against the
resolved id count and, on mismatch, exits non-zero having written NOTHING (no chunk dirs, no
payloads, no manifest), so there is no half-prepared cohort to mistake for a good one. It also
names the likely cause when the received count is exactly 100. The cap (`BACKFILL < 60`) no longer
lives in the shell — `prepare` receives the raw counts and applies the proven-zero check internally.

⚠ **Pass the RAW `total_matched` values — do not pre-compute a sum or apply the cap in the shell.**
The previous pattern computed:

```
COHORT_TOTAL = fresh_total_matched + min(backfill_total_matched, 60)
```

and passed `--expect-total "$COHORT_TOTAL"`. If `BACKFILL_TOTAL_MATCHED` was unset or empty,
bash arithmetic silently produced 0, triggering the proven-zero skip on a case the ruling keeps
loud. Passing the two raw values separately lets `prepare` enforce "both counts must be explicitly
provided" — an unset variable produces `--backfill-total ""` which argparse rejects loudly (exit 2,
`invalid int value: ''`) rather than silently treating as zero.

**The fresh cohort is UNCAPPED — take every matching node since the last sleep, however many there are.**
Then top up from the older backlog, capped at **60**:

- Re-run `engram_list` with the same `is_current = 1` AND `type != 'evidence'` AND (`needs_tightening = 1` OR `recall_summary IS NULL`) filter, but **REPLACE the `created_at >= PREV_SLEEP` bound with `created_at < PREV_SLEEP`** — sort by `created_at` ascending (oldest first), limit **60**, and pass `unlimited: false` here (the 60 IS the limit)
- **Replace the bound, do not merely drop it.** Dropping it makes the two queries OVERLAP rather than partition: the backfill's oldest-first scan only avoids today's nodes while the genuine backlog still exceeds 60, so the overlap appears *precisely once this redesign succeeds at draining the backlog* — and then `prepare` dedups the duplicates away, the id count lands under the expected total, and the truncation gate fires falsely on a correct cohort. An upper bound makes fresh and backfill disjoint by construction, which is also what makes the expected-total arithmetic below EXACT rather than approximate
- The backfill cap is independent of the fresh cohort, not a fill-to-N remainder: a heavy writing day does NOT reduce the backfill, and a quiet one does not inflate it
- This is the attrition pattern: every cycle drains the oldest outlier nodes, `needs_tightening` and legacy-NULL alike

> Evidence nodes (`ev_*`) are URL + verbatim-quote citations, not claim-bearing — they don't render via `engram_surface` and don't benefit from a recall_summary. Excluding them from the cohort prevents wasted summary-fairy compute and lets the real backfill drain faster. The exclusion is applied client-side on the returned set — `ev_*` IDs are prefix-typed, so `type != 'evidence'` works even if a tool's return doesn't surface a `type` field.

**Why the fresh half is uncapped and only the backfill is bounded** (Lei, 2026-09-10, replacing a
flat 50-node cap on the union). A single cap over both classes made the two failure modes trade
against each other: on 2026-09-10 the fresh cohort alone was 53 — over the cap by itself — so the
backfill got ZERO and the pool grew on a night that looked fully processed. That was the third
consecutive carry-over. A node's one cheap chance at a summary is the cycle that closes the turn it
was written in; miss it and it becomes indistinguishable from decade-old backlog. So the fresh half
must never be rationed — its size is bounded by how much the agent actually wrote that day, which is
self-limiting in a way a backlog is not. The backfill is the half that can be arbitrarily large, so
it is the half that carries the cap. **A backfill that stays pinned at 60 night after night is a
signal to raise it or file an issue, not to keep draining**; the `needs_tightening` pool in
particular should stay small by design, and a growing one is worth investigating.

**If your install's recall-summary substrate isn't deployed yet** (no `recall_summary` column on `nodes`, or no `engram_set_recall_summaries` MCP tool registered): skip the batch summary step entirely — run Step 6's lottery draw and dispatch only the drawn dream-fairy set, spawn the dream master with a manifest of just that set, and proceed. The architecture is forward-compat: the dream master handles a fairy-manifest of any size cleanly.

**Run cohort_dispatch prepare** to chunk the cohort and write per-chunk payload files.

Run this step from the repo root — `cohort_dispatch` is invoked via `"$HOME/.engram/venv/bin/python3" -m tools.cohort_dispatch`, which requires cwd = the repo root.

**Pass the cohort IDs inline via `--ids` when the list is small enough to read
in one glance** (roughly the historical 50-id shape), so there is no intermediate
file. **With the fresh half uncapped the list no longer has a fixed ceiling.** The
constraint is NOT the shell: measured 2026-09-10, `ARG_MAX` is 2 MB here and a
300-id list is 2399 bytes — 0.1% of it — so an inline variable would carry
thousands of ids without complaint. The constraint is that **you cannot eyeball a
300-id list for correctness**, and a silently wrong cohort list produces a clean-
looking run over the wrong nodes. So above roughly the size you would actually read,
use `--ids-file` and write the list under your OWN `${ENGRAM_HOME:-$HOME/.engram}/tmp/` (never a
shared `/tmp` path — see the collision note below; `prepare` enforces an owner-uid
check), where it can be diffed and re-read:

```bash
COHORT_IDS="ob_XXXX,ob_YYYY,..."  # comma-separated list from the step above
# Truncation gate. Pass the raw total_matched values from each engram_list call.
# prepare enforces that both are present; an unset variable fails loudly (argparse
# rejects "" for type=int with exit 2) rather than silently becoming 0.
FRESH_TOTAL_MATCHED=<total_matched from the FRESH call (created_at >= PREV_SLEEP)>
BACKFILL_TOTAL_MATCHED=<total_matched from the BACKFILL call (created_at < PREV_SLEEP)>
COHORT_DIR="$(pwd)/.claude/agent-scratch/dream-cohort-$(date +%Y-%m-%d)"  # ABSOLUTE — Step 7.5 hands
# this path to engram_set_recall_summaries, which runs in the MCP server's own
# long-lived process (a different cwd than this shell); a relative path there
# would resolve against the wrong directory.

"$HOME/.engram/venv/bin/python3" -m tools.cohort_dispatch prepare \
  --fresh-total "$FRESH_TOTAL_MATCHED" \
  --backfill-total "$BACKFILL_TOTAL_MATCHED" \
  --ids "$COHORT_IDS" \
  --out "$COHORT_DIR" \
  --chunk-size 15
```

The store is `${ENGRAM_HOME:-$HOME/.engram}/knowledge.db` (the tool resolves the home itself, one definition shared with the other owner-aware tools); pass `--db` only to read a different file.

The script prints a JSON manifest to stdout listing chunk directories. Each chunk-N/ contains:
- `payload.json` — the node content the fairy will see: never `recall_keywords`; `recall_summary` only on a node that already has one; `status` and `resolved_by` only on a node whose stored status is an outcome (refuted, supported, resolved, ...)

No per-chunk `prompt.md` is written. The dispatcher constructs a short prompt inline at dispatch time using the paths in the manifest (see Step 6). The default chunk size is 15 (empirically validated 2026-05-27: N=15 worst-case produces quality within in-sample variance of ground truth at ~37K tokens / 1 sub-agent turn).

> **On a host shared with other agents, never stage the cohort-id list at a bare,
> predictable `/tmp/<generic-name>` path** (e.g. `/tmp/cohort_ids.txt`).
> Several agents independently running this same skill, on the same day, at
> this same step converge on the same filename with no coordination — and
> mode-644 semantics make the collision silent rather than loud: the first
> agent's write wins, every other agent's write is denied (`rc=1`, easy to
> miss), and their *read* of that same path then succeeds — quietly handing
> them another agent's cohort instead of their own (#2075). `--ids` above
> avoids the problem entirely by never touching disk. If a list ever is too
> large for `--ids` and `--ids-file` is needed, write it under your own
> `${ENGRAM_HOME:-$HOME/.engram}/tmp/` (per-agent, not shared) rather than `/tmp` —
> `cohort_dispatch prepare` also refuses to read an `--ids-file` it does not
> own (owner-uid check), so a foreign-owned file fails loudly instead of
> being silently ingested.

**If `prepare` exits 0 with `"empty_cohort": true` in the manifest: skip the remainder of Step 5 and all batch-summary fairies in Step 6b.** There are no nodes to summarize — the cohort is proven empty (the caller passed `--fresh-total 0 --backfill-total 0` as the explicit proof both populations are empty). Set `EMPTY_COHORT=true` (a local variable or note) to propagate the skip through Steps 6b and 7.5. Log `"0 applied (empty cohort — proven-zero; summary stages skipped)"` in the dream record's cohort section. Then continue directly to Step 6a (lottery draw). Do NOT run verify-in; do NOT dispatch batch-summary fairies.

**Run cohort_dispatch verify-in** to pre-flight the cohort before dispatch:

```bash
"$HOME/.engram/venv/bin/python3" -m tools.cohort_dispatch verify-in \
  --out "$COHORT_DIR"
# Exit code 0 → all checks pass; proceed to Step 6.
# Exit code 1 → structured JSON error to stdout listing which chunk/check failed.
#               Abort dispatch and investigate (likely a DB race or payload bug).
```

Verify-in checks: (1) valid JSON per chunk, (2) required fields present (id, type, claim), (3) every id resolves in the DB with matching claim (race-window guard against retracted nodes), (4) no duplicate IDs within or across chunks, (5) chunk size ≤ 15. On non-zero exit, do not proceed to dispatch — the cohort has a structural problem to fix first.

### Step 6 — Draw tonight's dream-fairy set, then dispatch in parallel (N drawn fairies + M batch-summary-fairies)

**Step 6a — Run the lottery draw first, before touching the Agent tool.**

```bash
"$HOME/.engram/venv/bin/python3" -m tools.dream_lottery draw \
  --db "${ENGRAM_HOME:-$HOME/.engram}"/knowledge.db \
  --turn <CURRENT_TURN>   # from engram_stats / engram_reflect — the turn this cohort is closing, pre-advance
```

(Omit `--state` to use the defaults documented in `dream_lottery.py`'s module docstring; override only if the standing design call has changed.) The command prints and persists a JSON result:

- `types_to_run` — the category numbers to dispatch this cycle (the drawn set).
- `types_to_run_slugs` — `{category_num: slug}` for the categories above, for building dispatch prompts.
- `window_params` — `{category_num: prev_last_run_at_or_null}` for the window-scoped categories (currently 6 and 7 — see the Phase B audit note above). Only present for categories that are both window-scoped AND running tonight.
- `weights_before` / `weights_after` — for the dream record (Step 8/9's "logged draws" requirement). As of #1909, `draw` also appends this full result to an append-only history file (`${ENGRAM_HOME:-$HOME/.engram}/dream-lottery-history.jsonl` by default) automatically, so a missed dream-record transcription is now recoverable from that file rather than lost — the dream-record transcription below is still required (belt and braces: the dream record is the narrative/reviewable form, the history file is the raw mechanical log), but it is no longer the *only* copy.

**This state write is eager and irreversible for the night** — weights update at draw time, not at fairy-completion time (see `dream_lottery.py`'s module docstring for the accepted timeout-edge-case tradeoff). Do not re-run `draw` if a fairy times out; that would draw again and corrupt the aging sequence. If you must re-attempt a failed dispatch, re-dispatch the SAME `types_to_run` from the JSON you already have — don't call `draw` a second time this cycle. **As of #1907 this is mechanically enforced, not just advised**: a second real `draw` for the same `--turn` exits non-zero and refuses to write, unless `--force` is passed explicitly (a deliberate escape hatch for genuine recovery — never pass it just to silence the error).

**Step 6b — Dispatch exactly the categories `draw` returned**, `subagent_type="engram-dream-fairy"`, one per category in `types_to_run` — **EXCEPT category 10, which dispatches `subagent_type="engram-person-node-fairy"` instead** (its own agent spec, `engram-person-node-fairy.md`; it owns all person-node maintenance jobs per issue #1827 layer 2 and runs all six of its sub-scans in one dispatch). Category names below are canonical from `engram-dream-fairy.md` (do NOT derive from memory — the category numbering changes across versions and must be read here each dispatch):

| `{N}` | `{CATEGORY_NAME}` | `{SLUG}` |
|-------|-------------------|----------|
| 1 | Open questions with sufficient answers nearby | open-questions |
| 2 | Contradictions ripe for resolution | contradictions |
| 3 | Stale-but-load-bearing nodes | stale-load-bearing |
| 4 | Cornerstone candidates | cornerstone-candidates |
| 5 | Tainted-but-still-valid derivations | tainted-valid |
| 6 | Recent-resolution echoes | resolution-echoes |
| 7 | Missing principle-edges (instantiates/serves) | missing-edges |
| 8 | Open tasks with stale external references | stale-task-refs |
| 9 | Cornerstone auto-load surface coverage gaps | coverage-gaps |
| 10 | Person-node maintenance (split-keys, personless authors, dangling pn_, metadata hygiene, unwired mentions, special_moments cap) | person-node-maintenance |
| 11 | Cornerstones/lessons with support_lost | support-lost |
| 12 | Generalization candidates | generalization-candidates |

Prompt template for each `{N}` in `types_to_run` (substitute `{N}`, `{CATEGORY_NAME}`, `{SLUG}` from the table above; append the window line only for `{N}` in {6, 7} when `window_params[{N}]` is present):

> Scan ENGRAM for category {N} only ({CATEGORY_NAME}) per the agent definition's well-supported categories. Write the dream-report to `${ENGRAM_HOME:-$HOME/.engram}/dream/<TODAY>-fairy-{N}-{SLUG}.md`. Use today's NYC-local date as `<TODAY>` in `YYYY-MM-DD` format. Return only file path + 5-bullet TL;DR for this category. Do NOT run other categories or the heuristic categories (13, 14).
> [Categories 6/7 only, when `window_params[{N}]` is non-null:] Your fresh-cohort window is `created_at >= <window_params[{N}]>` — this is the watermark from THIS category's own last run, not "since last sleep" (this category may not have run every night). When `window_params[{N}]` is null, this is category {N}'s first-ever run: scan the full graph, no `created_at` filter.

Single `Agent`-tool message with all of Step 6b's calls plus the batch-summary-fairies below, each `run_in_background=true`.

**Batch-summary fairies** — one `subagent_type="engram-batch-summary-fairy"` per chunk from the manifest (4 chunks for a 50-node cohort at chunk-size=15; **the count now scales with the cohort and is no longer bounded by a 50-node cap**, so read it off the manifest rather than assuming a small number). **This is the one place uncapping changes FAN-OUT rather than just volume** — the chunk count is the fairy count. It stays bounded because the fresh half is limited by a single day's writing and the backfill half is capped at 60. **Order of magnitude, REASONED FROM two measured points rather than observed across nights** — 2026-09-10 produced ~77 nodes and a 53-node fresh cohort, so a heavy night plus a full backfill is roughly 140 nodes ≈ 10 chunks. **Numeric trip-wire, so the trigger is not your in-the-moment comfort: if `prepare` returns MORE THAN 12 CHUNKS (>180 nodes), stop and raise it with Lei before dispatching.** Do not silently trim the cohort to get under it — trimming is the failure this uncapping exists to remove, and a genuine >12-chunk night is information about the backlog, not a dispatch problem to be hidden. For each chunk, construct a short dispatch prompt inline using the paths from the manifest. **Skip this entire block when `EMPTY_COHORT=true`** — there are no chunks in the manifest. Example:

```
Read your input payload from: <chunk_dir>/payload.json
Follow all rules in your agent spec (engram-batch-summary-fairy.md).
Write your output JSON to: <chunk_dir>/agent_output.json
```

Use `_build_initial_prompt(payload_path, output_path, fresh_total=manifest["fresh_total"], backfill_matched=manifest["backfill_total"], backfill_taken=manifest["backfill_taken"])` from `tools/cohort_dispatch.py` to generate the prompt. Pass all three stats from the manifest — when the stats are present (non-None), the prompt includes a `## Cohort context` block showing fresh_total, backfill_matched, and backfill_taken, making the cap-binding status visible at dispatch time (engram-alpha#2981). Prompt is still ≤1000 chars regardless of cohort size. The fairy Reads the payload file, produces the summaries, and Writes the output to the given path. Do NOT embed payload content inline in the dispatch prompt.

All fairies fire in parallel with `run_in_background=true`; the harness fires a task-notification when each completes.

**Why batch-summary replaces serial summary-fairy** (both figures measured at a 50-node cohort, which was the cap at the time and is no longer a ceiling — they are a per-node rate, not a budget): the serial engram-summary-fairy uses ~56 turns / ~2.37M tokens for a 50-node cohort. Parallel batch fairies at chunk-size=15 cover a 50-node cohort (4 chunks) at ~110K tokens total — ~95% token reduction. Quality validated empirically on 2026-05-27 (mean Δ cosine = +0.043, pooled stdev = 0.118, ratio = 0.36 — well below 1.0 "indistinguishable from ground truth" threshold).

### Step 7 — Wait for all fairies + collect reports; run validate + retry loop

Receive each fairy's task-notification as it arrives. Collect from the completion result:

- **Dream fairies (this cycle's drawn set, per Step 6a's `types_to_run`)**: file path (`${ENGRAM_HOME:-$HOME/.engram}/dream/<TODAY>-fairy-<N>-<SLUG>.md`) + 5-bullet TL;DR. Full report content lives on disk at the cited path.
- **Batch-summary fairies**: write each fairy's returned JSON to `<cohort-dir>/chunk-N/agent_output.json`.

**Fairy timeout**: if any fairy doesn't return within the model-appropriate window, mark it as timed-out.

| Model family | Expected completion | Timeout (mark timed-out) |
|---|---|---|
| Claude / Anthropic | 3–5 min per fairy | **15 min** |
| Ollama / GLM (local) | 15–25 min per fairy | **30 min** |

Use the model family of the fairy's assigned runtime. If the fairy's model family is not explicitly set in the dispatch, apply the parent's timeout row. If unsure, default to 30 min to avoid premature abort. For dream-fairies, note the timeout in the master's spawn prompt. For batch-summary fairies, mark the affected chunk as missing.

*(Origin: Zephyr's first GLM-5 sleep cycle, 2026-06-28 — dream master was dispatched prematurely while GLM-5 fairies were still running at 15 min; batch-summary chunks 2-3 never completed. See #1533.)*

**After all batch-summary fairy outputs are written, run validate:**

```bash
"$HOME/.engram/venv/bin/python3" -m tools.cohort_dispatch validate --out "$COHORT_DIR"
# Exit code 0 → no failures; final_payload.json written automatically (ids the fairy returned that were never sent are discarded, listed on stderr + as `unexpected` in the summary); proceed to Step 8.
# Exit code 1 → failures present; retry_payload.json written; continue retry loop below.
# Exit code 2 → pipeline/validate error; neither file written; STOP (see the Exit 2 branch below).
```

If validate exits 0 (no failures), `final_payload.json` is written automatically by `cmd_validate` — proceed directly to Step 8. `validate` deletes any `final_payload.json` / `retry_payload.json` left by an earlier run before it starts, so a file present afterwards was written by this run.

**Exit 2 = pipeline/validate error: STOP the batch-summary step, record the error text verbatim in the dream record, and do NOT run Step 7.5.** An exit 2 leaves no `final_payload.json`; that absence is NOT "substrate not deployed" — do not read it that way, and do not silently continue.

If validate exits 1 (failures present), run the mechanical retry loop. The loop alternates between shell steps and a Claude dispatch step:

```bash
MAX_RETRIES=1  # single fairy retry; awake agent handles any remaining failures
ATTEMPT=0
```

**Loop — repeat until `retry_payload.json` is absent OR `ATTEMPT >= MAX_RETRIES`:**

**Shell step 1 — check exit condition:**

```bash
[ -f "$COHORT_DIR/retry_payload.json" ] || break
[ "$ATTEMPT" -lt "$MAX_RETRIES" ] || break
ATTEMPT=$((ATTEMPT + 1))
RETRY_OUTPUT="$COHORT_DIR/retry_output_attempt_${ATTEMPT}.json"
```

**Dispatch step (Claude tool call — not shell):** Build the retry prompt and dispatch one retry batch-summary fairy:

1. Build the retry prompt by calling `_build_retry_prompt` with:
   - `retry_payload_path`: `"$COHORT_DIR/retry_payload.json"`
   - `output_path`: `RETRY_OUTPUT`
   - `failures`: the list of failure dicts from `failures.json`
2. Use the `Agent` tool with:
   - `subagent_type`: `"engram-batch-summary-fairy"`
   - `prompt`: the retry prompt from step 1

The fairy Reads `retry_payload.json` (nodes with `previous_error` fields) and Writes its output to `RETRY_OUTPUT`. Wait for the fairy to complete before proceeding.

**Shell step 2 — incorporate and loop:**

```bash
"$HOME/.engram/venv/bin/python3" -m tools.cohort_dispatch incorporate \
  --retry-output "$RETRY_OUTPUT" \
  --out "$COHORT_DIR"
# When still-failing items remain: writes retry_payload.json → loop continues.
# When all resolved: DELETES retry_payload.json → [ -f ] check exits the loop.
# Exit code 2 → pipeline error: apply the Exit 2 rule above (STOP, record verbatim, no Step 7.5).
# Also writes/updates: final_payload.json, clean_items.json, failures.json,
#   unfixable.json, attempt_count in manifest.json.
```

Go back to shell step 1.

```bash
# After loop: final_payload.json is ready (best-effort); unfixable.json holds structurally unrecoverable items.
```

**After retry loop — awake agent handles any remaining failures (max 1 attempt):**

If `retry_payload.json` still exists after the loop (failures survive the single fairy retry), the awake Opus agent writes recall summaries for the remaining items directly:

1. Read `$COHORT_DIR/retry_payload.json` — this is the `{"items": [...]}` list of still-failing nodes (same schema as the batch-summary fairy's input).
2. For each item in `retry_payload.json`: write a recall_summary (≤140 chars target, `RECALL_SUMMARY_TARGET`; hard cap 200) and recall_keywords list following the batch-summary spec. Prefer concision over completeness — these are the hard nodes the fairy couldn't compress; compress them yourself.
3. Write your output to `$COHORT_DIR/agent_residual_output.json` as `{"items": [{node_id, recall_summary, recall_keywords}, ...]}`.
4. Run incorporate:
   ```bash
   "$HOME/.engram/venv/bin/python3" -m tools.cohort_dispatch incorporate \
     --retry-output "$COHORT_DIR/agent_residual_output.json" \
     --out "$COHORT_DIR"
   ```
   This folds your summaries into `final_payload.json`. Any item that still fails validation (malformed output) goes into `unfixable.json` — don't retry further.

After this step, `final_payload.json` is complete for this cycle. The awake agent then applies the summaries (Step 7.5 below) before spawning the dream master.

**Cumulative-clean / bad-pool-only invariant (the loop's correctness contract — #1215):**
Each retry round operates on **only the previous round's failures**, and the clean set is **cumulative and monotonic** — once a node validates clean it is never re-dispatched or re-validated, and `len(clean)` only ever goes up. The tool enforces this for you: `cmd_validate` writes the **round-0 baseline** (`clean_items.json` + `failures.json`); `incorporate` then **owns the per-round accumulation** — it rewrites `clean_items.json` to the grown clean set and `failures.json` to the shrunken pool of items still failing, so the next round's retry fairy is dispatched on `retry_payload.json` (= exactly that round's bad-only pool). **Do not hand-reset, merge, or re-incorporate a stale `clean_items.json` / `failures.json` between rounds** — that re-introduces the round-0-snapshot regression (round N silently dropping rounds 1…N-1's fixes; clean count going backwards). Just loop `incorporate` and trust the files it persists.

The `incorporate` subcommand auto-builds / accumulates:
- `clean_items.json` — **cumulative** clean set (prior rounds' fixes ∪ this round's); monotonic non-decreasing. Read as `prior_clean` by the next round.
- `failures.json` — **shrunken** failure pool: only this round's still-failing items (cmd_validate's failures schema). Read as `prior_failures` by the next round.
- `retry_payload.json` — items still failing (retryable validator errors); feeds the next loop iteration's fairy. Deleted (not emptied) when all items resolve, so `[ -f retry_payload.json ]` is the correct exit test.
- `unfixable.json` — items with structural failures (invented IDs, malformed output); **cumulative** across rounds (terminal items drop out of the active pool, so they must persist here).
- Updates `attempt_count` in `manifest.json` each round.

Loop exit conditions: `retry_payload.json` absent (all resolved) OR `attempt_count >= MAX_RETRIES`. On the MAX_RETRIES exit, `final_payload.json` carries the cumulative clean set, and `retry_payload.json` + `unfixable.json` together hold the deferred remainder (→ next cycle's cohort via attrition).

This is the **wait-then-spawn pattern** using filesystem-as-channel. Claude Code's standard subagent mode does not support cross-agent SendMessage (gated behind `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`, which we don't enable per ENGRAM-isolation safety). Mid-execution streaming isn't an option; all fairy reports are collected before the master is spawned.

**Validation failures are retried by re-dispatching a fairy, NOT by mechanical script fixes.** Quality of recall_summary / recall_keywords is critical because they surface in recall_surface and many node-rendering tools. The retry sub-agent receives the same guidance plus a "previous attempt failed" block with verbatim validator errors. This is the load-bearing design decision (maintainer design); `cohort_dispatch.py` does not modify LLM output.

### Step 7.5 — Apply the batch-summary payload directly (before spawning the dream master)

**Skip this step if the recall-summary substrate is not deployed OR if `EMPTY_COHORT=true`.** If batch-summary fairies were skipped in Step 5 (no `recall_summary` column or no `engram_set_recall_summaries` tool), `final_payload.json` will not exist — do not attempt to apply it; proceed directly to Step 8. If `EMPTY_COHORT=true` (proven-zero cohort), also skip regardless of whether a stale `final_payload.json` exists in `COHORT_DIR` — a stale artifact from a prior run must never be consumed on the empty-cohort path. **This skip applies only when the batch-summary step never ran.** If `validate` or `incorporate` exited 2, you are on the Exit 2 branch above (STOP, record the error, no Step 7.5) — an absent `final_payload.json` after an exit 2 is never "substrate not deployed".

```bash
# Guard: substrate check (parallel to Step 5's substrate-absent skip)
if [ ! -f "$COHORT_DIR/final_payload.json" ]; then
    # Substrate not deployed or batch-summary step skipped — proceed to Step 8.
fi
```

When `final_payload.json` exists, the parent applies recall summaries now — before spawning the dream master — so:
- The summaries are persisted even if the dream master times out
- The dream master's spawn prompt is leaner (no payload inline)
- The dream master focuses purely on consolidation (reflect → buckets → resolve/supersede/retract/derive → turn-advance → dream record)

Apply `$COHORT_DIR/final_payload.json` via the MCP tool's file-based input path —
pass the path, not the file's contents:

```python
engram_set_recall_summaries(payload_json=json.dumps({"summaries_file": f"{COHORT_DIR}/final_payload.json"}))
```

(This is a Claude tool call, not a shell command. `final_payload.json` — the
`{"summaries": [...], "failures": [...]}` JSON produced by `cohort_dispatch.py
validate` / `incorporate` — is what the tool reads once it receives the path;
`$COHORT_DIR` must be absolute, per its definition above. A live cohort
payload runs tens of KB with the cohort cap removed, and re-emitting it
verbatim through the model to pass inline is pure transcription waste with a
silent failure mode — the file-path form has the tool read the file itself
instead. The response echoes back `summaries_file`, confirming which file was
actually read.)

Log the result: X summaries applied, Y failures deferred to next cycle.

### Step 8 — Spawn the dream master with the full report bundle

> **PRECONDITION (do not pass without it):** the lottery-drawn dream-fairy set from Step 6a
> (`types_to_run`) fully dispatched (Step 6b) and their reports collected or explicitly
> marked timed-out/failed (Step 7), AND every batch-summary chunk applied (Step 7.5). If
> you have NOT run Step 6a's draw and dispatched its `types_to_run` this cycle, you are not
> at Step 8 — you are skipping the routine (see the invariant at the top). The dream-master
> is spawned *with* the fairy bundle, never *instead of* it.

**Immediately before the spawn, end any unblock run:** call `engram_cascade_end_unblock({})` (engram-alpha#4421). A stale run left open from the day would steer the sweep's `engram_cascade_resolve` `next` into the run's view instead of the whole graph. `ended: null` is the normal answer (no run, or it finished itself); an error here (owner unreachable) is worth one line in the dream record, not a reason to skip the spawn.

Once all fairy reports are collected (or marked timed-out) and the final payload is ready, spawn the master with everything in its initial prompt:

```
Agent(
    subagent_type="engram-dream-master",
    prompt="""You are the dream master for tonight's consolidation cycle.

    TONIGHT'S LOTTERY DRAW (dream_lottery.py, #1901 — log this verbatim in the dream
    record's provenance section; this is the "logged draws" requirement from the design.
    #1909: `draw` also appends this same record to ${ENGRAM_HOME:-$HOME/.engram}/dream-lottery-history.jsonl
    automatically, so a missed transcription here is recoverable from that file — but
    still transcribe it; the dream record is the reviewable narrative copy, the history
    file is the raw mechanical backstop, not a substitute):
    - Drawn: <drawn_types_slugs>
    - weights_before: <weights_before JSON> -> weights_after: <weights_after JSON>

    DREAM-FAIRY REPORTS (full content on disk — read each before integrating; this cycle's
    set is exactly tonight's draw above, not a fixed category list):
    - Category <N1> (<CAT_NAME1>): ${ENGRAM_HOME:-$HOME/.engram}/dream/<TODAY>-fairy-<N1>-<SLUG1>.md — TL;DR: <bullets>
    - Category <N2> (<CAT_NAME2>): ${ENGRAM_HOME:-$HOME/.engram}/dream/<TODAY>-fairy-<N2>-<SLUG2>.md — TL;DR: <bullets>
    - ... (one entry per category in tonight's types_to_run) ...
    [Or "Category N (<NAME>) TIMED OUT — proceeding without" for any fairy that didn't return]

    COHORT METADATA (reviewer-of-outliers cohort, #1952 PR3 — needs_tightening
    ∪ recall_summary IS NULL, not "all nodes lacking a summary"):
    - Today's new-or-flagged outliers since prev sleep <PREV_SLEEP_TIMESTAMP>: <K> IDs
    - Backfill from the outlier backlog (legacy NULL-summary + older needs_tightening): <L> IDs TAKEN, out of <BACKFILL_TOTAL_MATCHED> MATCHED in the backlog query (before the 60 cap) — [engram-alpha#2981] state BOTH numbers here every night, not just L; L alone cannot distinguish "backlog genuinely empty" from "cap binding against a much bigger pool", and a cap that silently binds night after night is legible only if the matched count travels with the taken count.
    - Total: <K+L>, split across <N> chunks of ≤15 each. K (fresh, since prev sleep) is UNCAPPED; L (older backfill) is capped at 60. If L came back 0, say WHICH zero it is: "backlog genuinely empty" or "backfill starved" (<BACKFILL_TOTAL_MATCHED> settles this on its own: 0 means genuinely empty, >0 with L=0 would mean the query itself broke). They are indistinguishable in the number alone, and a starved zero is the exact pre-fix failure this cap split removed — the old shared cap let a heavy fresh day consume the whole budget and leave the backlog untouched on a night that read as fully processed.
    - Batch-summary cohort dir: <COHORT_DIR>
    - Recall summaries already applied by parent in Step 7.5: X applied, Y failures deferred to next cycle
    - SSoT modules live at: <path to your ENGRAM source checkout>/tools/ (recall_summary_validator, recall_summary_payload)
    - Embedding backfill (Phase A): <embed_backfill_status>

    Call engram_reflect first for your initial agenda. Read every dream-fairy report from disk (tonight's drawn set, listed above — NOT a fixed count; check the list, not a hardcoded number). Call bucket_findings() from tools/dream_master_batch.py to partition all findings into action-type buckets (single operation — snapshots are pre-packed in each finding, no re-inspection needed). Merge bucketed agenda with engram_reflect items.

    THEN, BEFORE THE BUCKET WALK: run the mode-B CASCADE SWEEP — engram_cascade_frontier({}) ->
    engram_cascade_resolve per frontier entry -> re-read the frontier, looping until it is clear.
    Your spec's cascade-sweep section is the driver loop; follow it there, it carries the parts a
    prompt cannot. Three things that decide whether the sweep is real: iterate `frontier` (uncapped),
    NOT `packets` (capped at `limit`, default 5); the frontier can legitimately GROW mid-loop when a
    resolution marks contradictions, so never stop on 'it did not shrink'; and stop LOUD on
    invariant_1_violation_suspected, a confidence convergence_warning, any verb error, or the
    per-night pass cap — recording that state rather than reporting a clean sweep. The sweep runs
    FIRST because a plain supersede/retract is REFUSED on a node carrying a pending marker
    (#2343/#2392), and the supersedes/retractions buckets below WILL CONTAIN such nodes.

    Then execute one bucket at a time in ALL_BUCKET_NAMES order (tools/dream_master_batch.py is canonical: resolutions → supersedes → retractions → new_derivations → lessons → cornerstone_moves → goal_tension_resolutions → edge_wiring → task_closures → coverage_gaps → adjudicate → no_action; unknown bucket last, log-only), calling check_snapshot_divergence before each MCP write. Log diverged findings in the dream record. Include tonight's lottery-draw provenance (drawn/weights-before/weights-after, given above) in the dream record's own text — this is the durable log the design calls for. Also copy the Embedding backfill line from COHORT METADATA above verbatim into the dream record (engram-alpha#345 PR1 part (c)). Call engram_advance_turn when your completion checklist is satisfied. Write the dream record.

    FINAL RETURN: dream record path + top-line counts (resolved / superseded / promoted / refuted / recall-summaries applied) + the cascade-sweep line (pending-at-start -> remaining, passes run, and any loud stop verbatim) + health score delta + flagged-for-user count. The parent relays this to the user verbatim.""",
    run_in_background=true
)
```

The dream master starts with cold context — this spawn prompt is its only briefing. The dream-master spec at `~/.claude/agents/engram-dream-master.md` carries the disposition + completion-criteria checklist + the "Recall-summary failures (from final_payload.json)" handling table.

**Don't run a parent-side turn-advance wait-gate.** The master tracks its own completion checklist and only fires `engram_advance_turn` when satisfied. Parent's role ends at orchestration + relay.

### Step 9 — Receive the dream master's final return and relay to the user

The dream master returns:

- Dream record path: `${ENGRAM_HOME:-$HOME/.engram}/history/dream/YYYY-MM-DD.md`
- Top-line: nodes resolved / superseded / promoted / refuted (counts)
- Recall summaries: applied / fixed-at-spot / unfixable counts
- Health score delta
- Flagged-for-user count
- awake-seat items: N (count of numbered items in `## For the awake seat`: these are the heads, at most 3; 0 when the block is `none`)

Relay this to the user in 3-6 short bullets. Surface the dream-record path so the user can read the "Flagged for the user" section in the morning review. Then go to Step 9.5.

### Step 9.5 — Triage the dream's awake-seat findings (parent; do now / file / defer)

For EVERY item under `## For the awake seat` and `## Open for tomorrow` in the dream record the master just returned, write exactly ONE disposition:

- `do now` — one command or one write (a question resolvable by one measurement; a task node to close; a one-line fix). Do it, and cite the resulting node id / commit / command output in the disposition line.
- `file` — larger than one step: a GitHub issue (preferred when code, tooling or a skill changes) or an `engram_add_task` node whose text cites the dream record path. Write `file (#N)` or `file (tk_XXXX)`. An item already covered by an open issue or task is `file (existing #N)`.
- `defer` — only with a one-line reason: `defer — <reason>`. A reason is required; "noted", "carried" and "for the awake seat" are NOT dispositions.

Append the dispositions to the dream record as a new final section `## Sleep-end triage (parent)` — one line per item. **Keys, by POSITION:** awake-seat items are keyed by the master's number (`1. do now — …`, `2. file (#N) — …`); open-for-tomorrow items are keyed by their position in order of appearance, `o1`, `o2`, … (`o1. defer — <reason>`), whatever each bullet starts with (a node id such as `qu_XXXX`, an `ob_XXXX`, or plain text) — masters do not reliably write `qu_` bullets, but the parent can always count position. The section lists `1. …`, `2. …` first, then `o1. …`, `o2. …`. **Heading suffix:** a record's `## Open for tomorrow` heading may carry a parenthetical suffix (e.g. `## Open for tomorrow (awake work)`); match on the heading's prefix. The morning check in `session-start-reading` compares item counts per section against triage lines per prefix.

**Empty block.** If `## For the awake seat` is the literal line `none` and `## Open for tomorrow` is empty, still append `## Sleep-end triage (parent)` with the single line `none (0 items)` and log `sleep-end triage: 0 items`.

**Partial return.** If the master returned partial and the `## For the awake seat` block is ABSENT, append the section with one line `master returned partial — block absent; triaged from the fairy reports instead:` followed by any dispositions. Step 9.5 triages only what the fairy reports already contain; it runs no master step. Anything unfinished still goes to the next cohort via the "Don't retry an interrupted dream" guardrail below.

**Morning pickup (a different thing from the triage above).** The triage lines are the parent's sleep-end disposition. The pickup is the NEXT morning's account of what was actually done with each head (the at most 3 items under `## For the awake seat`). The awake seat, not the parent and not a reader tool, appends it to the dream record at its first routine-board tick, one head at a time, with `"$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/dream_pickup.py" --pick N "<what was done>"` or `--skip N "<reason>"` (quote the text; `--home` overrides the seat's home, `${ENGRAM_HOME:-$HOME/.engram}`). The tool edits the latest record's last `## Morning pickup` section, one line per head (`p1`, `p2`, `p3`), in one of two forms:

```
p1. picked up <what was done>
p1. skipped (<reason>)
```

It does not commit; the seat commits the record as in the block below (`dream YYYY-MM-DD: morning pickup`). The next dream record quotes this section verbatim at its top, so a skipped head stays visible two mornings running. This text is read at night; the morning prompt for the step is the Morning Routine Board item (alpha #3919 M5), and until that item exists the seat runs it right after the morning dream-triage check.

Then commit, mirroring the master's own record commit (a second commit on the same file):

```bash
git -C "${ENGRAM_HOME:-$HOME/.engram}" add history/dream/YYYY-MM-DD.md
git -C "${ENGRAM_HOME:-$HOME/.engram}" commit -m "dream YYYY-MM-DD: sleep-end triage"
```

Log one line in today's history file: `sleep-end triage: N items — D do-now, F filed, X deferred`. Then go to Step 9.75 (the last act); after it, stop. The session is over.

**Bounded exception to "Why Phase A is pre-turn-advance" (below).** Step 9.5's do-now writes land after `engram_advance_turn`, the case that section calls "artificially placed in the next cohort". Accepted deliberately and bounded: a do-now write acts on a dream finding, not on the just-ended cohort, so it belongs to the next cohort by content, not by accident. A morning read would file them in the same turn.

**Why here.** The parent that spawned the master is the only guaranteed reader of its return, in context and awake; the master cannot act on its own findings (it files no observations and dispatches nothing). A morning read of the same block is kept as a backstop check (`session-start-reading`), not the primary path (alpha #3403).

### Step 9.75 — Arm the away-night morning wake (LAST act)

Runs after the dream master has returned and Step 9.5 triage, as the very last act of the sleep. When the host is left on overnight (the family is away), the 08:15 autostart does not fire next day, and Step 3.5 has already stopped every Monitor and removed `loop-mode.json`, so without this step nothing wakes the seat. The host flag `away-night.json` (in the shared dir) says whether tonight is such a night. `night_of` is the EVENING date of the night the host stays up (Friday night = Friday's date, even if the flag is written after midnight); before 06:00 only yesterday counts as tonight.

```bash
"$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/away_night_wake.py"
```

The tool prints exactly one JSON object (`status`, `cron`, `prompt`, `fire_at`, `final_line`) and never calls CronCreate itself. Act on `status`:

- **`none`** (no flag, or the flag is for another night): if `final_line` is empty (no flag), produce no extra output; if it is non-empty (a valid flag for another night), print it as the sleep's final line.
- **`arm`**: call `CronCreate` with `cron` from the JSON, `prompt` from the JSON, and `recurring: false`; then call `CronList` and look for the job in its result; if the job is absent, that is also `AWAY-NIGHT WAKE NOT ARMED: job missing after CronCreate`. The final line of the sleep names the job id CronCreate reported and the run time the tool reported (`final_line`). Do NOT also arm a ScheduleWakeup or write a loop marker; sleep ended the loop.
- **The command itself failing** (missing venv python, missing `away_night_wake.py` such as in a tier-filtered build, or stdout that is not one parseable JSON object): `AWAY-NIGHT WAKE NOT ARMED: tool did not run`. Note that `status` `error` exits 2 with the JSON on stdout; that is the normal `error` path, not a crash, so read the JSON and do not retry.
- **`error`**, or `CronCreate` unavailable in this session, or `CronCreate` refusing: say so loudly on the final line, `AWAY-NIGHT WAKE NOT ARMED: <reason>` (for `error`, use the JSON's `final_line`). Never fail silent; a missed wake leaves the seat dark all day.

**Then, whatever the status, check the in-session morning wake (engram#4992).** A seat whose session stays open overnight wakes by an in-session recurring cron of kind `morning-wake`, and its out-of-session launcher skips while a session is live, so that cron is its only wake. Run the same `enumerate_session_crons.py` command as Step 3.5(b) (without `--loop-kind`) and read its `morning_wake` object, which counts only RECURRING jobs of kind `morning-wake`: a one-shot that already fired still reads as live, because a transcript cannot show that a one-shot fired. Read it together with `CronList`:

- a live recurring morning-wake job that `CronList` also shows: nothing to say;
- no live recurring one, but a recurring one was deleted or has expired, or the live one is missing from `CronList`: print `MORNING WAKE NOT ARMED: <id> <deleted | expired after 7 days | not in CronList>` as the sleep's final line, so the user sees it before morning. Re-arm it only with its exact prompt as the transcript holds it (the CronCreate input of that id), never with a prompt written from memory;
- no recurring morning-wake job ever created in this session: this seat does not wake by an in-session cron (its launcher starts a new session); nothing to check.

Also name on the final line any job Step 3.5(b) kept because it was unidentified (`kept unidentified cron <id>`), so a stray wake tomorrow is expected rather than mysterious. If Step 3.5(b) removed another session's loop marker, name it there too: `removed the loop marker of session <id>, last written <time>; sleep cannot cancel that session's armed wakes`. If Step 3.5(b)'s `remove` was refused, put its refusal line there as well. If the tool did not run, say `MORNING WAKE UNCHECKED: tool did not run`.

**Why the prompt is the boot charge and not a loop-wake:** after sleep the loop marker is gone, so a markerless `<loop-wake>` would be read as a stale misfire, whereas the boot charge re-enters the loop and re-arms everything.

A night-watch seat (the lab lead on a GPU night) does not run sleep that night; nothing to do there. Codex seats arm through their own managed bridge, not this step.

---

## Why Phase A is pre-turn-advance

Per the turn-as-cohort-plus-consolidation derivation: Nodes filed during Phase A are awake-state cognition reflecting on the just-completed cohort. They belong to THIS turn, not next. If Phase A fired post-turn-advance, the missed nodes would be artificially placed in the next cohort, misaligning the forgetting curve.

This is why the ordering is Phase A → Phase B, and why Phase A must complete before the dream master fires `engram_advance_turn`.

## Guardrails

- **Parent does NOT call `engram_reflect` or `engram_advance_turn`, and does NOT write the dream record.** Those are dream-master responsibilities. One bounded exception: the Step 9.5 `## Sleep-end triage (parent)` append to the dream record, and its commit. The parent's job is otherwise orchestration + relay.

- **Parent's context is light by design.** Dispatch + routing messages costs little context. If your context fills up during the routing phase, **nap first to clear it, then return and dispatch the full lottery-drawn set** — do not reduce or drop fairies from `types_to_run`. The dream master's context is separate and unaffected by parent compaction. (See the Phase B mandatory invariant above: context pressure is never a reason to skip fairies.) **A nap inside a sleep has no wake to lean on:** Step 3.5 already stopped every Monitor and removed the loop marker, so the nap's Step 9 arm step (a one-shot `CronCreate` before the compaction request) is mandatory here. Give that cron a resume prompt for the sleep, not the day (for example `Post-compaction resume inside engram-sleep. Read the dream record and the warm briefing, then continue the sleep from the step the nap interrupted.`), so a fire that lands while the sleep is still running is harmless.

- **Don't retry an interrupted dream.** If the dream master returns a partial result (some fairies timed out, completion checklist short-circuited under self-timeout), unfinished work goes into next cycle's cohort via attrition. The dream master logs unfinished items in the dream record. Don't try to "finish the work" in the parent context — that would re-introduce the discipline-blur this architecture exists to resolve.

- **The dream master does not pin a model.** On Claude Code it inherits the dispatching agent's model. On Codex, omission lets the runtime apply its normal precedence rules (`[agents]` defaults, then parent fallback), rather than ENGRAM forcing a tier (Lei's directive, 2026-06-10; issue #1027). Fairies remain pinned to Sonnet; Codex maps that explicit tier to `gpt-5.6-terra`.

## Relation to other routines

- **Nap** — fires multiple times per day at compaction boundaries; per-burst persistence + cross-compaction-scaffold prep. Sleep is once-daily, end-of-day.
- **Dream master** (`engram-dream-master`) — owns the consolidation this skill orchestrates. Spec at `~/.claude/agents/engram-dream-master.md`.
- **Batch-summary fairies** (`engram-batch-summary-fairy`) — one-shot batch generators dispatched by the parent after `cohort_dispatch.py prepare`. Each fairy receives a short dispatch prompt naming its input payload path and output path; it Reads the payload file (≤15 nodes), generates recall_summary + recall_keywords, and Writes the output JSON. Tool list: `[Read, Write]`. No inline payload embedding in the dispatch prompt. Sole dispatch path for recall_summary generation in the sleep cycle. Spec at `~/.claude/agents/engram-batch-summary-fairy.md`.
- **cohort_dispatch.py** — orchestration script in `tools/cohort_dispatch.py`. Five subcommands: `prepare` (chunk cohort → per-chunk payload.json), `verify-in` (pre-flight integrity checks), `validate` (split clean vs failures, auto-write retry_payload.json), `incorporate` / `incorporate-retry` (merge retry output → final_payload.json + retry_payload.json + unfixable.json + attempt_count). Drives the always-on batch-summary step; unaffected by the lottery (#1901).
- **dream_lottery.py** — weight-aging lottery draw in `tools/dream_lottery.py` (#1901). `draw` subcommand: picks tonight's dream-fairy category set. `status` subcommand: prints current per-type weights/watermarks. State at `${ENGRAM_HOME:-$HOME/.engram}/dream-lottery.json`. Every `draw` also appends the full per-draw record to an append-only history file (`${ENGRAM_HOME:-$HOME/.engram}/dream-lottery-history.jsonl`, #1909); the `history` subcommand tallies it (drawn counts per category, cycles counted). (The urgency-interrupt mechanism this module once carried was removed 2026-09-11, issue #2399 — see Phase B's design-of-record note above.)
- **Dream fairies** (`engram-dream-fairy`) — read-only consolidation-suggestion scanners, one category per dispatch (roster SSoT: `dream_lottery.py`'s `CATEGORIES` dict), the lottery-drawn subset each night (was all-categories-nightly pre-#1901). Spec at `~/.claude/agents/engram-dream-fairy.md`.
- **End-of-day-detector hook** — surfaces engram-sleep on wrap-up phrases; user "Yes" triggers this skill.

## macOS auto-sleep timing

When auto-sleep is enabled (`cadence.auto_sleep_enabled: true`), the SessionStart
hook registers an in-session `CronCreate` (durable: false) that fires
`/engram-sleep` at `cadence.auto_sleep_time`. On a macOS laptop in default sleep
state (lid closed / idle / on AC), two sources of latency apply:

1. **CronCreate-fire latency** — macOS suspends the system clock during DarkWake
   sleep. The in-session CronCreate fires 30-90 min after the scheduled time once
   the system wakes enough to process it.
2. **Per-tool-call DarkWake-wait latency** — each MCP tool call during
   consolidation waits for a brief DarkWake cycle to complete before the system
   responds. Empirically ~13 min/tool call, so a full consolidation cycle
   (which can involve many calls) may span several hours.

**Correctness is preserved.** The `last-sleep-success.json` marker + lock file
mechanism (and PR #428's stale-lock recovery for crashed runs) ensure the graph
stays correct regardless of when the wake fires or how long the run takes.

**This is a timing-expectation issue, not a correctness issue.** If precise
nightly timing matters, three mitigation tiers in increasing complexity:

- **Tier 1 — `caffeinate -i`**: run `caffeinate -i` in a terminal before going
  idle. Prevents automatic sleep; the in-session wake fires on schedule. Simple,
  per-night, burns power while on battery.
- **Tier 2 — System Settings**: System Settings → Battery → Power Adapter →
  "Prevent automatic sleep when the display is off". Persistent on AC;
  the wake always fires on schedule when plugged in.
- **Tier 3 — launchd plist** (deferred, not yet shipped): a `launchd` plist with
  `StartCalendarInterval` + `WakeFromSleep: true` that wakes the system at the
  configured time. Architecturally cleanest; opt-in setup is tracked as Action #3
  in issue #407 for a follow-up PR.

## Substrate anchor

The three-routine architecture (nap / bedtime / sleep) was ratified 2026-05-14 (the three-routine ratification). The constraints determining the original partition: (1) turn-advance fires at END of consolidation (turn-as-cohort-plus-consolidation derivation); (2) cross-compaction scaffolds belong at the compaction boundary (naps); (3) day-wide review producing new nodes is awake-state cognition (pre-turn-advance). At ratification, this was a three-routine model: nap + bedtime + sleep. As of 2026-05-24 (this merge), it is a **two-routine model: nap + sleep**, with sleep now having two internal phases (Phase A = former bedtime; Phase B = former sleep).

The dedicated-dream-master refactor landed 2026-05-19 to address:

- **Awake-context cost**: running sleep inline burned a significant portion of the parent's context on consolidation work, leaving less for the awake state. The master runs in its own context.
- **Wait-for-fairies discipline misfires**: the parent's "advance the turn after all fairies return" gate had been broken multiple times by post-compaction time pressure. Moving advance into the master removes the parent's role in turn timing.
- **Disposition gap**: an agent running sleep ALSO has awake-state pressures pulling them. The dedicated dream master is summoned with a single role and a single disposition (engram health custodian) — no role conflict.

The 2026-05-24 merge of engram-bedtime into engram-sleep eliminates the structural failure mode of **stopping after Phase A but before Phase B**: a compaction, user interrupt, or fairy dispatch error between the two former skills left the day's missed nodes filed but the turn never advanced, conflating the next day's cohort with today's. By making Phase A and Phase B a single skill invocation, that failure mode is structurally impossible. The one deliberate exception is the no-grant stop described under "When NOT to sleep": Phase A alone, reported to the user, and the turn does not advance that night.
