---
name: engram-fairy-orchestration
description: Use when dispatching one or more fairies (sub-agents via the Agent tool) for PR coding work, paper research, ENGRAM consolidation, or any task delegated to a focused sub-agent. Holds the operational protocol — briefing pattern, cohort orchestration for 3+ stacked/parallel PRs, fairy worktree lifecycle (cleanup, branch-ref verification, recovery procedures), and the gotchas surfaced from real cohorts. Load before a single-fairy dispatch OR a multi-PR cohort. CLAUDE.md holds the WHEN-to-delegate decision rules + tripwires; this skill holds the HOW.
---

> **Note for the agent:** The ENGRAM node IDs referenced in this skill (e.g., `ob_1755`, `ls_0047`, `ob_1970`, `ob_1978`, `ls_0030`) are leftover references to the alpha developer's graph — they don't exist in your install. The skill is yours now; the disciplines stand on their own. File your own observations to replace these anchors as you accumulate cohort experience.

# Fairy orchestration — operational protocol

Use this skill when about to dispatch sub-agents (fairies) for focused work. CLAUDE.md tells you when to delegate; this skill tells you how to do it well, and how to scale to cohorts of 3+ stacked/parallel PRs without losing track.

The empirical record this skill rests on is catalogued in §7 (References).

---

## §1 — Briefing pattern (every dispatch)

Fairies are contractors, not colleagues. The spec is the contract. A fairy has no access to your mind, conversation history, ENGRAM, or accumulated context. Anything load-bearing must be in the spec.

- **Pre-spec coordination check** (BEFORE drafting the spec). If the spec names an issue number, run:
    ```
    tools/pre-dispatch-check.sh <NN>
    ```
    Exit 0 (CLEAR) → safe to proceed. Exit 1 (DUPLICATE RISK) → review the listed hits before dispatching. Exit 3 (UNKNOWN) → gh unavailable; fall back to manual check. The script handles both checks — open PRs via `gh` and in-flight baton files — and uses an exact-token match so `#100` does not falsely hit when you search for `#1006`. When the work belongs to an epic, run it with the epic number too: a `[part of #EPIC]` PR cites only the epic, and PR bodies are not searched. A CLEAR answer is about citations, not about work: it does not say nobody is already doing it.
  - Skipping this is the failure mode that produced PR-517 (issue #486) on 2026-05-30 — a duplicate of the counterpart's PR-502, which had already converged. Same lines, guaranteed merge conflict. The pre-check would have caught it in 5 seconds.
  - On a seat with no co-resident agent: the script notes "baton check skipped" when `/home/agents-shared/forum/projects/` is absent; the PR check still runs.
- **Self-contained prompt.** Include repo path, branch baseline, template commit/PR to read, scope, validation step. Inline (don't link to) any node IDs or context-laden references the fairy needs.
- **No ENGRAM node ids in shipped artifacts, and the ban covers what you point AT.** A private spec may carry node ids for your own reasoning, but the brief must state that no `xx_NNNN` token may appear in any committed file. This is not sufficient on its own: whenever the brief tells the fairy to read an issue, a PR body, a design doc, or a prior spec, that corpus may itself contain ids, and a faithful fairy will carry them through. So when you point a fairy at a source, say explicitly that ids found there are context for it and must not be transcribed; carry the claim in words instead. The `no-new-shipped-node-ids` CI step catches a concrete id added to a shipped file, after the push; it does not reach the issue bodies and PR comments where the id was published in the first place. *(#2409.)*
- **Hard scope bounds.** Explicit "DO NOT modify X" for adjacent surfaces. Anti-patterns enumerated. Stop conditions named.
- **State the CONTRACT when the spec covers a function that has one** — a named invariant, a failure contract, what it must report when an input is missing or malformed. The coder-fairy's contract-first step gates on the spec TEXT, so **an unstated contract is an unimplemented one**, and the handoff reports the skip as clean. *(engram-alpha convention, adopted 2026-09-30 after one trial case; see the project `CLAUDE.md`, "Contract-first tests".)*
- **A class fixed one member at a time is invisible from inside any single round.** Each round can return APPROVE, each fix be correct, and each find *the next member*. The tell is cross-round, so only whoever holds all the rounds sees it — the orchestrator's job by construction, unreachable by fairy quality.
- **So brief at the CLASS, not the instance you were handed.** Scope the spec to the class the finding belongs to, plus the sweep that enumerates it (`grep -rn <token>`, repo-wide — not scoped to the files the finding named). Same dispatch, different question.
  - *Measured, engram-alpha #2342, 2026-08-29.* Round 5 fixed the stale-flag reference it was pointed at; **rounds 6 and 7 were the same class**, one `grep -rn dag_check` finding four instances — one of them **live MCP response text an agent reads at runtime**, not a docstring. Drafting round 7's brief I caught myself scoping the sweep to the three files the finding had named, and wrote "repo-wide" into the brief in those words: the instance-level error one level up, self-caught rather than caught by a round.
  - *Relayed, not first-hand:* a counterpart agent reports independently measuring the same shape days earlier and names the detection tell above, which is hers. I cannot check her measurement; the first-hand half here is #2342. **Each half is weak alone** — the tell without a remedy sat unused; the remedy without the tell has no reason attached.
- **Escape valve.** Always include some form of: *"if you hit anything that doesn't match the template, STOP and report back."* Silent improvisation is the failure mode.
- **The spec's numbers bind the fairy only where the spec's scope equals the tool's scope.** "Trust my count over your own output" is a legitimate instruction — it stops a fairy improvising around a decision you made deliberately — and it is *catastrophic* when your count was taken over a narrower surface than the fairy is measuring. A correct implementation then reports a different number, is told its collector is wrong, and gets debugged into a wrong one: **the instruction disarms the escape valve for exactly the case the escape valve exists to catch**, because a fairy that obeys it cannot report the mismatch that would prove the spec wrong. Nor does a later round recover it — reviewer rounds audit whether the CODE matches the spec, not whether the spec's own reference numbers match the world. So: state the **scope the number was taken over in the same sentence as the number**, and say explicitly that a mismatch is a STOP-and-report, never a defer-to-spec.
- **When the spec says "behave like tool X," RUN tool X and diff against your prose BEFORE dispatching.** A spec describing a target behaviour in words is a *hypothesis* about that tool; running it is the test, and it is usually one command. Same incident: the spec encoded pytest's naming *convention* (`def test_*`, `class Test*`) as though it were pytest's collection *rule*, which also collects `unittest.TestCase` subclasses — so a collector built faithfully to spec was blind to 29 real tests. No amount of review **of the spec** would have surfaced it, because the spec was internally consistent; only `pytest --collect-only` disagreed. Review catches specs that contradict themselves, not specs that confidently describe the wrong world.
- **Always run in background** (`run_in_background: true`). Never wait synchronously. Completion notifications arrive automatically and re-invoke you.
- **A helper can stall without any notice.** It stops on a tool call that never runs: its status still reads "running" and nothing arrives. Seen four times on one seat, noticed after 17 to 84 minutes; the cause is not known. No notice also means no wake, so arm a timed wake (a scheduled wakeup or a monitor) when you dispatch, and again after each check while the helper is still out. In a self-paced loop the heartbeat already is that wake: do not arm a `ScheduleWakeup` for the helper alone, because a new one replaces the pending heartbeat. At every wake while a helper is out, compare two times with the clock: its transcript (the output file named at dispatch can be a link, so follow it with `ls -lL <output file>`, and never read its content into your context) and the newest file in its worktree. Treat it as stalled only when NEITHER has moved for longer than its longest expected command; a helper that only reads changes no file. Then stop it, commit what is in its worktree, so no work is lost, check that the commit is on the named branch, and either dispatch a fresh one from the branch (§3, "Round-N on the same branch") or resume it (see "Fresh dispatch is the default" below). An interim notice ("waiting on its own background work") is not the final report. In briefs, forbid forced recursive deletes and give fresh folder names instead: two of those four calls held one.
- **Typed Codex fairies get no conversation fork.** When dispatching with an
  explicit fairy `agent_type`, set `fork_turns: "none"`. Codex full-history
  forks inherit the parent's agent type and reject an explicit `agent_type`;
  fairies are contractors whose complete context belongs in the spec anyway.
  Do not rely on the tool's full-history default for typed fairy dispatches.
- **Fresh dispatch is the default; resumption exists and costs isolation.** The Agent-tool description nudges toward `SendMessage` to "continue a previously spawned agent with its context intact" — and **as of 2026-09-06 that path works here.** Measured that day: a coder-fairy that had stopped and returned a final report was resumed by `SendMessage` to its agentId, the call returned `{"success": true, "resumedAgentId": …}`, and the agent continued — done twice in one session on the same agent. (This corrects a May-scoped finding that this skill carried for months as a standing fact; see §7.) Hold the **trade**, not the availability: **resumption preserves context and loses isolation; fresh dispatch preserves isolation and loses context.** The isolation half is measured, not reasoned — in that same session the resumed fairy's provisioned worktree had already been reclaimed at its completion, so it woke with its conversation intact and its sandbox absent, and a cwd whose path no longer exists falls back to **the parent's primary clone** with no error. **So fresh dispatch stays the default:** for a round-2 fix, dispatch a NEW fairy and hand off via the **branch**: free it first (§3, "Round-N on the same branch"), then the new fairy checks it out in its own sandbox and commits on top. When you do resume, two obligations follow — the resumed fairy re-establishes a private worktree as its **first act** (both `isolation: worktree` specs now require this of themselves), and **you check your own clone's branch and status afterwards, regardless of what the fairy reports.**
- **Every reviewer dispatch brief carries the helper's absolute path.** Resolve it in your own shell from `${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/fairy_post_review.py` and put the result in the brief verbatim. The parent can expand that variable; the fairy cannot (#3853), and on a custom ENGRAM_HOME the spec's default path would not exist. A reviewer-fairy posts its review on the PR, and that post is your outward action: where GitHub comments are not granted, tell the user first that the review will be posted, as you would for a comment of your own.
- **Suggest branch name.** Spec should name the branch. Anticipate collisions — if your suggested name might exist remote, note that the fairy can use a `-v2` fallback.
- **Output contract.** Reference the fairy's `# Output contract` section. Demand verification (test results, syntax check, `git diff --stat` scope check) + ambiguous-decision log. Without verification claims, the report can't be trusted.
- **Post-creation handoff** (AFTER `gh pr create` returns the PR number — the **dispatching agent** runs this, not the fairy; fairies don't have shared-projects access). Open a baton for the PR — this is the channel by which the counterpart and the user see your PR is in flight; skipping it means the auto-pull hook can't surface the work.
    - `baton init PR-N --title "<short>" --participants <list> --turn <next-actor> --status in-progress --repo <owner>/<repo>`
    - See the `engram-baton` skill (§"PR layer — `flip`") for the full PR-cursor lifecycle.
    - On a seat with no co-resident agent: the baton is still useful as a per-PR cursor through fairy → maintainer, but there is no counterpart to hand off to.

---

## §2 — Cohort orchestration (3+ stacked / parallel PRs)

When work spans 3+ PRs with dependencies, treat as a cohort. The empirical pattern from 2026-05-21 (8 PRs in ~3.5 hours):

### Three-layer task tracking

- **TaskCreate** (in-session dispatch graph) — one task per PR, wire dependencies via `addBlockedBy`/`addBlocks`. The graph IS the dispatch decision surface — at any moment, the unblocked-in-progress-pending split tells you what to dispatch next.
- **ENGRAM `engram_add_task` node** (cross-session backbone) — file a parent task for the cohort with `scope=milestone` serving the relevant goal. Cohort survives compaction here.
- **`ask-<user-name>`.md (the user-facing live queue, where `<user-name>` is the agent's primary collaborator)** — concise per-PR status, prune as items resolve, surface ready-for-merge state.

Don't conflate roles. TaskCreate is the manager's view; ENGRAM is the historian's view; ask-<user-name>.md is the collaborator's view.

### Bottleneck-first

Identify the single critical-path piece. Spec it carefully — its quality cascades to every downstream PR. Other work fans out around it. Most cohorts have ONE foundation PR; the rest stack on or run independent.

### Spec-vs-implementation separability

Spec-writing is text. It has no conflict surface. Draft ALL specs upfront (even ones whose dependencies aren't ready yet) so they're queued for dispatch the moment deps clear. Save specs to `~/.engram/cohort-specs-<date>/` (under `$ENGRAM_HOME`, default `~/.engram`) for durability across compaction.

The failure mode this prevents: holding specs because their *implementation* would conflict with a running fairy. That conflates two different surfaces. Specs are text; only implementation has conflict.

### Stacked PRs over waiting

When PR-B consumes PR-A's API, branch PR-B off PR-A's tip (not `dev`). Rebase after PR-A merges; GitHub auto-retargets stacked PRs when the base merges. Don't gate throughput on the user's merge cadence.

**The deeper insight**: this is how git is meant to be used. The branch graph mirrors the dependency map. Clean dependency thinking produces clean branch graph naturally; mess in the branch graph is evidence of unclear dependency thinking.

### A stack that renames and un-renames has no single correct prose

In a stack where PR *n* defers/renames something and PR *n+1* un-defers/renames it
back, **the same docstring, comment or response-field name is true in opposite
directions on the two layers.** There is no text that is correct on both, so
"fix the docstring" is not a fix that can be made once — and nothing tests prose,
so it survives fairy rounds, colleague passes and CI on both PRs.

Consequences for orchestration:

- **A fix on one layer becomes a defect on the other.** Measured on the #2013
  cascade stack, 2026-08-29: correcting a response-field name on the lower PR
  made the upper PR's copy wrong, in the opposite direction, and the upper PR
  had never touched that line — so the defect was invisible until the layer
  below was fixed.
- **Re-stack conflicts in this shape are not mechanical.** Resolving them
  "toward the base" or "toward the branch" is wrong by construction: in two of
  three conflicts on that re-stack, neither side alone was right and the correct
  result was a merge. A blanket resolution rule is what produces a silently
  false surface here.
- **So brief the re-stack round at the merges, not at the diff.** Name each
  hand-merge and ask whether the resulting text is true *of that tip's code* —
  read the response dict / the constant / the `def`, not the diff. A merged
  docstring is where a false claim hides best, because it reads as if someone
  already reconciled it.

### Spec quality is the lever

The always-delegate rule + bottleneck-first + spec-vs-impl-separability compose into the structural finding: **concurrent throughput unlocks by spec quality, not by code-writing speed.** The bottleneck shifts from coding to specifying. Optimize there.

---

## §3 — Fairy worktree lifecycle

Every fairy that touches a repo gets dispatched with `isolation: "worktree"`. Cleanup is the parent's responsibility — Claude Code's worktree-cleanup contract preserves any-commits worktrees so the parent can extract artifacts before discarding.

### Cleanup discipline

After fairy returns + commits/artifacts extracted:
```
git worktree remove -f -f <path>
```

Prefer **double-force** (`-f -f`) over single `--force`. Single-force errors on stale-pid locks ("cannot remove a locked working tree, lock reason: claude agent agent-XXX (pid Y)") even when the fairy has completed. Double-force overrides the lock.

### Reflex checks

**Before dispatching:** `git worktree list | grep <branch>`. If the target branch is currently checked out in another worktree, git refuses a second checkout. Either clean the existing worktree first, or branch the new fairy off a different name.

**After fairy returns:** verify branch ref. Fairies sometimes commit to `worktree-agent-XXXXX` (the harness-assigned worktree branch name) instead of the named branch the spec requested. Run:
```
git rev-parse <expected-branch>
```
If mismatched, recover with:
```
git branch -f <expected-branch> <fairy-commit-sha>
```

### Hygiene gotchas

- **Round-N on the same branch: free the branch and hand over a SHA, never the worktree.** A branch can be checked out in only one worktree, so a round-N fairy cannot check out a branch that the previous round's worktree still holds. Separately, on one seat the harness refused a fairy dispatched with worktree isolation any git command in another worktree of the same repo that held the PR branch, three times (most recently 2026-12-12), and each time the fairy reported that it wrote nothing. That refusal is measured only for that case: fairies have committed in a worktree their parent created (on another seat, and on one cross-repo dispatch). Earlier harness versions nested the new worktree inside the old one instead. Before dispatching round N+1:
  1. Save round N's work: read `git -C <path> status --short` AND `git -C <path> diff HEAD`. The status shows untracked files, and `diff HEAD` shows staged and unstaged changes alike (plain `diff` misses staged ones); `worktree remove -f -f` deletes all of it, so commit anything you want to keep.
  2. Remove the worktree: `git worktree remove -f -f <path>`.
  3. Put the tip in the brief: `git rev-parse <branch>` gives the SHA the fairy must start from.
  4. The fairy checks out the EXISTING branch in its own sandbox with `git checkout <branch>` (no `-b`; if its sandbox is gone, the no-`-b` `git worktree add <path> <branch>` its own spec gives), and asserts `HEAD == <sha>` before committing. Never `-B`: it exits 0 and resets the branch to the start point, discarding unpushed round-N commits.

  Your own test runs on round N belong in a detached worktree (`git worktree add --detach <path> <sha>`), which does not hold the branch. This applies to same-repo dispatch, where the harness provisions the fairy's sandbox. A cross-repo round N follows "Cross-repo dispatch" below instead: remove the previous round's provisioned path, then provision a fresh one on the existing branch (no `-b`), and hand over that path and the SHA.
- **Branch-name suggestion collisions**: spec's suggested name collides with existing remote branch from unrelated prior work. Fairy creates `-v2`. Anticipate in spec template.
- **Weekly bulk-prune**: worktrees on merged or origin-absent branches. Without periodic pruning, hanging worktrees accumulate (39+ in one incident — see §7).
- **The stash stack is shared across every worktree, and a fairy can reach it without escaping.** Worktree isolation is a *path* boundary; refs, branches and `refs/stash` live in the common `.git` dir, so `git stash` inside a worktree touches state every other worktree and agent shares. On a clean tree the stash is a no-op and the paired `pop` takes — and **drops** — the top of the pre-existing stack. Measured 2026-08-15: a coder-fairy that obeyed every isolation rule and never left its worktree applied a stranger's five-week-old WIP into its tree. **The rule now lives in the two `isolation: worktree` agent specs (`engram-coder-fairy`, `engram-pr-reviewer`), which is where it reaches the fairy — do NOT restate it in individual briefs.** A hand-copied rule in N briefs is the drift hazard, not the fix. Safe alternatives, in the specs: `git show <ref>:<path>`, a real second worktree, commit-then-reset.

### Cross-repo dispatch — the PARENT provisions the worktree (#536)

`isolation: worktree` cuts the fairy's sandbox from the **dispatching session's cwd
repo**, not from whatever repo the spec names — so a same-repo dispatch is fine
unchanged, but a **cross-repo** dispatch (target repo != cwd repo) hands the fairy a
worktree of the wrong repo, holding none of the target's files. Root cause measured
2026-08-06, corroborated 2026-09-28 (#536); Lei's read: intended behaviour for the
one-session-one-project model, with a capability request filed upstream. Until that
lands, the convention is: **the parent provisions the worktree before dispatch and
hands the path in the prompt as explicit authorization.**

1. **Same-repo dispatch**: nothing changes — `isolation: worktree` as normal.
2. **Cross-repo dispatch**: before dispatching, the parent runs (from a local clone
   of the TARGET repo):
   ```
   cd <local clone of the target repo> && git fetch -q origin <base>
   git worktree add -b <branch> <path under the session scratchpad> origin/<base>
   (cd <path> && git rev-parse --abbrev-ref HEAD && git remote get-url origin && git rev-parse --short HEAD)   # verify before dispatch
   ```
   The dispatch prompt then carries a `## Worktree (authoritative)` block naming the
   path, branch, remote, and: *"the parent has already provisioned your worktree; if
   the harness handed you a different sandbox, ignore it; this path is your
   authorization; never write into any other checkout."*
3. **Fairy's first action**: `cd` to the given path and assert `git rev-parse
   --abbrev-ref HEAD` and `git remote get-url origin` match the block. On mismatch,
   STOP and report — zero writes.
4. **Why the parent, not the fairy**: the fairy's harness sandbox is a worktree of
   the wrong repo, so it cannot cut a target-repo worktree from *there*. Both fairy
   specs already carry a self-recovery for that case (`git -C <spec's repo path>
   worktree add <fresh path> --detach origin/<base>`), which does yield a proper
   worktree with the shared object store — but only when a local clone of the
   target exists on the seat (a seat without one falls back to a scratch `git
   clone`, as a Mac seat did on 2026-09-28), and it leaves branch, base and remote
   chosen inside the fairy. Parent provisioning moves that choice and its
   verification to the dispatcher, before any tokens are spent, and gives the parent
   a known branch to publish from; the self-recovery stays the fallback for a
   dispatch nobody foresaw was cross-repo.
5. **Cleanup**: the parent removes only that worktree path after the fairy's
   completion notification (`git worktree remove --force <path>`; `git worktree
   prune`) — never a pattern sweep (see the hanging-worktrees incident above).
6. **Reviewer fairies on a cross-repo PR**: hand a read-only worktree of the PR
   HEAD, not of the base — a branch cut from `origin/<base>` "the same way" as
   step 2 would give the reviewer the base tree. Provision it as:
   ```
   cd <local clone of the target repo> && git fetch -q origin '+refs/pull/<N>/head:refs/pr/<N>'
   git worktree add --detach <path under the session scratchpad> refs/pr/<N>
   (cd <path> && git rev-parse HEAD)   # must equal `gh pr view <N> --json headRefOid -q .headRefOid`; STOP if not
   ```
   The `## Worktree (authoritative)` block then names path, remote, the PR number and
   the expected head SHA, plus "make no commits or edits there"; the fairy's first
   action asserts remote and `HEAD == <sha>`. Any mutation the fairy needs goes to a
   copy under its own scratch, not the handed path.

### Recovery procedures (when things go wrong)

| Symptom | Diagnosis | Fix |
|---|---|---|
| `cannot remove a locked working tree` | Stale-pid lock from dead fairy | `git worktree remove -f -f <path>` |
| `fatal: '<path>' is not a working tree` | Already removed but dir lingers | `rm -rf <path>` |
| Fairy commit on wrong branch | Fairy committed to `worktree-agent-XXX` | `git branch -f <expected> <sha>` |
| GitHub 502 on `gh pr create` | Transient API failure | Wait 3s, retry once |
| `branch is already checked out` | Another worktree holds it | Remove the other worktree first, OR branch from a new name |
| Fairy report claims branch X at commit Y but `git rev-parse X` differs | Branch-ref divergence | Force-update: `git branch -f X Y` (verify Y is reachable from the worktree first) |

---

## §4 — Tool transient failures

- `gh pr create` can return HTTP 502. Retry once after 3s.
- `gh pr list` and similar can timeout. Retry once.
- Worktree commands can race with the harness's worktree-tracking metadata. If a remove fails for non-obvious reasons, check `git worktree list` to see if git's view matches your expectation.

---

## §5 — Convergence cycle

Before the PR goes to the peer, at most **three** reviewer rounds. Round 1 is your own check. Rounds 2 and 3 are for blockers you agree are defects of the PR. After round 3, stop: list every open finding in the PR body, with one line on why it is or is not a defect, and hand the PR to the peer. A fourth round needs a written reason: a blocker whose fix changed more than the blocker. A finding that exists only because the last round's fix created it is a reason to stop, not to go on.

Each re-dispatch is a **fresh fairy** by default. `SendMessage` continuation does work (§1, measured 2026-09-06), but it hands back the context without the worktree, so it is the deliberate exception rather than the round-to-round mechanism. Point the new fairy at the existing branch, freed first (§3, "Round-N on the same branch"), so it builds on the prior round in its own sandbox.

The discipline empirically: most coder-fairy work converges in round 1 (no changes needed) or round 2 (1-2 small fixes). Round 3+ is rare and usually means the spec was incomplete on a load-bearing dimension — investigate spec quality before assuming the fairy is the problem.

---

## §6 — When to load this skill

You're orchestrating fairy work AND any of these apply:
- About to dispatch a coder-fairy, reviewer-fairy, or other Agent-tool sub-agent
- Cleaning up worktrees from a prior session
- Running a cohort (3+ PRs)
- Recovering from a worktree / branch / dispatch failure

You do NOT need to load this skill for:
- Deciding *whether* to delegate (that's the CLAUDE.md tripwires — they fire without this skill)
- General code-writing you're keeping (the always-delegate rule fires first; if it doesn't trigger, you're not in fairy territory)

---

## §7 — References (durable empirical anchors)

- **ob_1755** — Fairy contractor principle (spec IS the contract, judgment retained, start loose / tighten on real drift)
- **ob_1970** — Worktree lifecycle pain (39 hanging worktrees, cleanup discipline, branch collisions)
- **ls_0047** — PR-coding-always-fairy rule (no size exception)
- **ob_1978** — Manager-of-fairies validation cohort (8 PRs in 3.5h, three-layer task tracking, failure modes catalog)
- **ls_0030** — Sub-agent .md disciplines (NOT-parent disclaimer + tools whitelist + frontmatter strictness)
- **Agent-continuation — scoped 2026-05-21, re-measured 2026-09-06** — the May scoping found `SendMessage` continuation unsuitable for fairy dispatch, and this skill carried that as a standing fact until it was actually re-run: on 2026-09-06 a completed coder-fairy was resumed by `SendMessage` twice in one session and continued each time. What the May note got right survives as the **default** — fresh dispatch via the branch (freed of the old worktree, §3) is the validated hand-off path, because resumption returns the context and not the worktree (§1). (Anchored in the developer graph; your own dispatch experience replaces these anchors over time.)
- **engram-coder-fairy.md** § Character — what we value in a fairy (make the call locally, surface transparently, stay in scope, validate not gesture, escape valve over silent improvisation)
