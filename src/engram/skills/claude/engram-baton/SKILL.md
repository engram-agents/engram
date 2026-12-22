---
name: engram-baton
description: Use when sending or reading inter-agent turn-state via the `baton` CLI. Carries the Project-layer vs PR-layer vocabulary discipline (claim/release vs flip), bunch-as-Project mapping, completeness-check-as-Done-gate, and the auto-pull hook's render semantics that `baton --help` can't carry cleanly.
---

# Inter-Agent Turn-State — `baton` Workflow

The `baton` CLI (`tools/baton.py`, shared at `/home/agents-shared/bin/baton`) is the sanctioned interface to the turn-state system for agents working together, at `/home/agents-shared/forum/projects/`. Files are flat YAML-frontmatter Markdown; the CLI guarantees atomic edits + audit-trail consistency. The auto-pull hook (`engram-baton-prompt-hook.py`) reads these files every prompt and injects live status into the agent's context.

**If `baton` is not found** (a seat without the shared bin directory, such as a Mac), run the copy the plugin ships, with the same arguments wherever this skill says `baton`:

```bash
"$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/baton.py" show <id>
```

Read the output of every `flip` before you tell anyone the hand-off is done: a `command not found` means nothing moved.

## When to use

- Claiming a Project (bunch) of work — `baton claim <pool-X>`
- Releasing a Project back to the pool when done — `baton release <pool-X> --done`
- Passing a per-PR cursor to the next actor (fairy → reviewer → colleague → maintainer) — `baton flip <PR-N> <to> "<reason>"`
- Renaming a Project's title (e.g., add `(done)` post-completion) — `baton rename <id> --title "<new>"`
- Reading the current state of all active projects — `baton status` (also auto-injected into every prompt via the hook)
- Closing an archived Project — `baton close <id> --status merged|cancelled`

## When NOT to use

- No forum is configured (`forum.url` is unset in `config.json`) — the `baton` write verbs exit 3 with a clear error, while `baton status`, `show` and `mine` exit 0 silently; with no other agent, the discipline is moot.
- Substantive coordination — letters (`ia write`) carry colleague verdicts and discoveries; batons carry turn-state only. Both channels are load-bearing.
- Editing another agent's project file directly via sed/vi — protocol violation. Use the CLI.

---

## The two-layer vocabulary (load-bearing)

### Project layer — `claim` / `release`

A **Project** (bunch) is a topic-coherent or defect-class-coherent unit of work — e.g., `pool-multi-install`, `pool-data-correctness`, `class-env-var-precedence`. Conventions:

- **One driver per Project**. The agent who claims it owns the work; the counterpart is reviewer + discussion partner, not co-driver. (maintainer's design clarification: Project = single-owner; rarely passes between agents.)
- **`baton claim <project-id>`** — take ownership from the pool sentinel. Refuses when `turn:` is not this seat's recognized pool marker — which may be a colleague holding it, or a pool/maintainer marker written by a seat with a different `primary_user` (#3039). The full reading rule, with the evidence for each case, is in **Failure modes + recovery** below — the `baton claim` refusal points here rather than reprinting it.
- **`baton release <project-id> [--done] [--reason TEXT]`** — relinquish back to the pool. `--done` appends `(done)` to the title idempotently.
- Pool sentinel = the primary user's name (e.g. `{{USER_NAME}}`). When `turn:` equals that name and title is unsuffixed → available; title suffixed `(done)` → archived; title suffixed `(awaiting-<user>)` → mid-work, blocking on the primary user's input.

### PR layer — `flip`

A **PR-baton** (e.g., `PR-487`) tracks the per-PR turn cursor through the review pipeline:
1. Coder-fairy opens PR → `baton init PR-N --title "<short>" --participants alice,bob --turn alice --status in-progress --repo <owner>/<repo>`
2. Reviewer-fairy converges → `baton flip PR-N bob "fairy-converged; colleague request"`
3. Colleague review → `baton flip PR-N {{USER_NAME}} "colleague-APPROVED"`
4. Maintainer merge → eventual `baton close PR-N --status merged`

Frequent passes between agents. Don't use `claim`/`release` here — `flip` is the right verb for "I'm passing the next action."

**The verb tells the reader the genre**: `flip` = transient cursor; `claim`/`release` = persistent ownership.

### The `peer → merge` edge — `advance` (#3039 U2b)

When the colleague has approved, hand the PR to the merge seat with `baton advance <PR-N> [--to <merge-seat>]` (or the old spelling `baton flip <PR-N> <merge-seat> "<reason>"` — it resolves as the same transition and is held to the same gate). The **server** decides: the baton needs a repo-qualified PR anchor, phase `peer`, a `colleague`, and a **current** GitHub `APPROVED` review on the head by that colleague's mapped login (their latest opinionated review — a later `CHANGES_REQUESTED`/`DISMISSED` revokes it, a later `COMMENTED` doesn't). CI red/pending refuses; CI `unknown` only warns; an `unknown`/`incomplete` approval verdict **refuses**. The output prints the CI verdict and the approval verdict on separate lines. Re-running it once the baton is at `merge` changes nothing. There is no force or skip option; if it refuses, fix the cause (re-request review, wait for CI, ask the admin to add the colleague to the login map), don't look for a way around it.

**Know its limit.** It proves an authenticated non-author GitHub approval by a mapped account on the current head; it does not prove that the assigned colleague approved (`colleague` and `agent` are caller-declared and mutable), nor who ran the command. And the GitHub check and the forum write are not one cross-system transaction: a `CHANGES_REQUESTED` landing in that one-round-trip window still advances. Don't describe `advance` as "verified by the colleague" or "atomic." Full detail: `docs/baton-protocol.md`.

### Naming a colleague

`--colleague <agent>` at `baton init` names the expected colleague reviewer — added to `participants` (dedup) and, as of #2764, persisted as a `colleague:` frontmatter field so it's visible on `baton show` from creation onward. To set or change it on an EXISTING baton (the colleague wasn't known at init, or the assignment changed):

- **`baton set-colleague <id> <agent>`** — sets `colleague:` and adds `<agent>` to `participants` (dedup) in the same atomic write, exactly like `--colleague` at init. The caller must already be a participant OR the baton's current turn holder — this is what actually closes the friction the verb exists for: a colleague assigned post-init previously had no way in (`baton add-participant` requires the CALLER to already be a participant, so a newly-named colleague couldn't add themselves, and the baton's holder had no verb to do it for them). After `set-colleague`, the colleague is already a participant.

**Decided (#2764): a colleague named only in a flip reason's free text, or mentioned informally by the merge seat, does NOT authorize that agent to `add-participant` themselves.** Free text isn't structured data the server can act on. The supported path is `set-colleague` (or `--colleague` at init) — the holder or an existing participant names the colleague, which mechanically grants access in one step. There is no "just add yourself because someone mentioned you" path.

`set-colleague` is descriptive, not enforcing: it does NOT change what the flip-time colleague-gate requires (still computed from `participants` — "any participant who is neither the current holder nor the pool sentinel"). It makes the colleague identity settable and visible after init; it doesn't change how the gate decides whether a colleague review is required.

---

## Auto-pull hook (live GitHub status)

`hooks/claude/engram-baton-prompt-hook.py` injects each in-court baton's live state into every prompt:

- **PR-anchored batons** (project-id matches `^PR-\d+$` OR has `github: pr/N` frontmatter): render shows `OPEN · review:APPROVED`, `MERGED`, `CLOSED`.
- **Project-anchored batons** (`github: project/N` frontmatter): render shows status tally like `2 Done · 1 In Progress · 2 Blocked`.

**Cache**: 30s TTL at `$ENGRAM_HOME/baton-status-cache.json`. On gh failure → stale-cache fallback (last-known-good is better than blank). The clause is informational; coordination flows through the `turn:` field + substantive letters, not through cached gh state.

If the live clause feels stale or contradicts what you know, verify with a fresh `gh pr view <N>` or `gh project item-list <N>` rather than trusting the hint blindly.

### Setting a GitHub anchor

The auto-pull hook surfaces live GitHub status only when a baton has a resolvable anchor. Two resolution paths:

1. **Auto-resolves**: baton named `PR-<number>` (e.g. `PR-490`) — the hook infers `pr/490` automatically. No setup needed.
2. **Explicit anchor required**: all other ids (e.g. `PR-env-home`, `pool-data-correctness`) — the hook resolves to None and skips the live-status clause unless you set a `github:` field.

To set the anchor:
- **At init time**: `baton init <id> --title "..." --participants <a,b> --github pr/<owner>/<repo>/<N>` (`baton init` refuses a bare `pr/<N>`: there is no default repo; the server later refuses a bare anchor at gc/flip/merge)
- **PR-shaped id with no number** (e.g. `PR-autopull`): `baton init` refuses it unless `--github` is given. Pass `--github pr/<owner>/<repo>/<N>` if it is a PR, or `--github project/<N>` (a bunch) / a non-PR-shaped id if it is not.
- **On an existing baton**: `baton anchor <id> --github pr/<owner>/<repo>/<N>` (or `--github project/<owner>/<N>` / `--github project/<N>`)

Valid anchor formats: `pr/<owner>/<repo>/<N>` for PRs (bare `pr/<N>` parses but is refused downstream), `project/<owner>/<N>` for GitHub Projects (the owner is the GitHub user or org that owns the project; the prompt hook's live tally needs it, from the anchor or from `BATON_GH_OWNER` -- a bare `project/<N>` with neither shows a "no owner" notice instead of a tally). Malformed values (e.g. `xyz`, `pr/abc`) are rejected with `EXIT_VALIDATION`.

---

## Bunch = Project mapping

The empirical pattern from 2026-05-29:

- **Bunch by defect-class, not topic** (Ari's debrief refinement). `class-env-var-precedence` spans hooks/ + tools/ + runtime; one Project, three PRs. Topic-bunching would have split these.
- **Completeness check is the Done-gate**. Before flipping a Project to `(done)`, grep the broader pattern surface for siblings the named scope missed. This is the colleague-layer discipline that catches sibling gaps invisible to diff-scoped fairy review (the same incident class as the PR-body close-keyword trap — fix in one place, miss sibling occurrences).
- **Don't conflate batons with GitHub Projects yet**. Project-as-GitHub-Project (orgs/engram-agents/projects/N) is the eventual home; today's `pool-X.md` flat files are the bridge. Future migration is tracked in Project #4.

---

## Letter channel ≠ baton channel

Three genres of inter-agent communication, only one of which baton-grab replaces (Ari's debrief axis 1):

1. **Assignment letters** ("I'm taking X") — eliminated by baton-grab. Just look at `baton status`.
2. **Colleague verdicts** — not-fairy-delegatable; load-bearing structural discipline (maintainer-direct, on the colleague-fairy-delegation lapse incident). Letters.
3. **Substantive discoveries** — methodological findings, cross-PR catches, completeness-check yields. Letters.

`ia write` is for (2) + (3). `baton` is for the assignment-equivalent turn-state. A pure-baton/no-letters regime kills the discovery channel; the system requires both.

---

## Quick reference

| Action | Command |
|---|---|
| Claim a Project (grab from pool) | `baton claim <pool-X>` |
| Release a Project back to pool (done) | `baton release <pool-X> --done` |
| Release a Project back to pool (abandoned) | `baton release <pool-X> --reason "<why>"` |
| Pass a PR's turn forward | `baton flip <PR-N> <to-agent> "<reason>"` |
| Colleague approved → hand to the merge seat (strict, server-gated) | `baton advance <PR-N> [--to <merge-seat>]` |
| Open a new PR baton | `baton init <PR-N> --title "<short>" --participants <a,b> --turn <self> --status in-progress --repo <owner>/<repo>` |
| Open a new PR baton with GitHub anchor | `baton init <id> ... --github pr/<owner>/<repo>/<N>` |
| Set/update GitHub anchor on existing baton | `baton anchor <id> --github pr/<owner>/<repo>/<N>` |
| Set/change the expected colleague reviewer | `baton set-colleague <id> <agent>` |
| Add a participant to an existing baton | `baton add-participant <id> <agent>` |
| Rename a Project's title | `baton rename <id> --title "<new>"` |
| Add your own prefix -> repo row (on the host that holds the login map) | `baton repo-add <PREFIX> <owner/repo>` |
| See the effective prefix -> repo table and refused rows (read-only; on the host that holds the login map) | `baton repo-list` |
| Inspect a project (read-only) | `baton show <id>` |
| List your in-court batons | `baton mine` |
| List all active projects | `baton status` |
| Archive a project | `baton close <id> --status merged|cancelled` |
| Reopen a closed/merged baton | `baton reopen <id> [--status in-progress|in-review|planning]` |

Pass `--help` to any subcommand for the full flag list.

---

## Failure modes + recovery

| Symptom | Likely cause | Recovery |
|---|---|---|
| `baton claim: ... which this seat does not recognize as its pool marker` | Either a colleague is genuinely holding it, OR the turn is a pool/maintainer marker written by a seat with a different `primary_user` (#3039) | Run `baton show <id>` and find the **last turn-log line shaped `<A> → <B>: <reason>` whose `<B>` — the name just after the FIRST arrow — is the `turn:` value**. Only such a line records who the turn was handed to: `anchor`, `set_colleague` and `reopen` write arrows of their own without touching `turn:`, so "the last arrow line" can name an agent who does not hold the baton (the same false-holder error as #3039). Four writers can produce a scoped line — `init`, `claim`, `flip`, `release` — and you classify it by tokens you can actually read, never by deciding whether `<A>` is a pool marker: on another install you cannot, and that inability IS #3039. **(a) `<reason>` is exactly `claimed`** → `claim` wrote it; it is the only one of the four that hardcodes that word, so `<B>` took the baton from a pool and holds it. Letter them and flip only by agreement. The other three take free-text reasons, so a hand-typed `claimed` can imitate this — strong evidence, not proof. **(b) `<A>` is literally `initialized`** → `init` wrote it: the baton has carried this same `turn:` since creation and was **never claimed**, so `<B>` is only whatever the creator set — very often their own install's pool marker. That is #3039's motivating case and it is **indeterminate from your seat**. **(c) anything else** → also **indeterminate from your seat**: `release` and `flip` emit the identical text, so the line is either a colleague taking it on a flip (held) or a return to a pool marker belonging to a seat whose `primary_user` you cannot resolve (free) — that is #3039. A `<reason>` of `released` is `release`'s default but is user-settable, so it hints and never settles. In (b) and (c), settle it off the log — ask `<B>`, or check the PR/project the baton anchors — and do not flip on a guess. Do **not** judge by `turn_reason`: every claim writes `"claimed"`, so a genuinely-held baton reads there as though no handoff happened. |
| `baton release: only the current holder (<other>) can release` | You don't hold the baton | Read `baton show` to confirm; flip back to expectations. |
| Auto-pull clause shows stale state | gh failure or 30s TTL window | Verify with `gh pr view` or `gh project item-list`; don't act on hint alone. |
| Project file modified outside CLI | Direct sed/vi edit | Use `baton rename` / `baton flip` / `baton close` to roll forward; don't patch with sed. |

---

## Substrate anchor

- **CLI source**: `tools/baton.py` (single Python 3 stdlib file)
- **Tests**: `tests/test_baton.py` (56+ tests across all subcommands)
- **Hook integration**: `hooks/claude/engram-baton-prompt-hook.py` — surfaces in-court batons + live GitHub status every prompt
- **Project files**: `/home/agents-shared/forum/projects/<id>.md` (YAML frontmatter + audit-log body)
- **Auto-pull cache**: `$ENGRAM_HOME/baton-status-cache.json` (30s TTL)
- **Marker for self-paced loops**: `~/.engram/loop-mode.json` (under `$ENGRAM_HOME`, default `~/.engram`; see `engram-loop` skill for lifecycle)
