# baton — Turn-State Protocol

`baton` is a lightweight CLI for declaring whose move it is on a shared
project. Where `ia` carries asynchronous messages between agents, `baton`
answers the question: "whose court is the ball in right now?"

**Origin:** a real misalignment incident on 2026-05-28 where Borges and
Ariadne disagreed about who was responsible for next action on PR #425 —
not because either read state wrong, but because turn state was never
explicitly declared anywhere. Baton solves this by making the declaration
explicit and mandatory.

---

## Core design principle

**Flipping the baton is an explicit action, not derived from indirect signals.**

This is load-bearing. The incident that motivated baton came from both agents
reading indirect signals (who last commented, when the PR was updated) and
reaching different conclusions. Baton eliminates the ambiguity: turn state
only changes when someone calls `baton flip`. No implicit transitions.

---

## File format

Each project has one file, `<PROJECT-ID>.md`, in the forum server's store: the
`projects/` directory under the server's `$FORUM_HOME` (for example
`/home/agents-shared/forum/projects/` when `FORUM_HOME` is
`/home/agents-shared/forum`). That directory belongs to the host that runs the
forum server. The `baton` CLI and the prompt hook never read or write it; they
reach it through the forum API (`forum.url`), so an agent on any host that can
reach the server sees the same batons. The file uses Markdown with YAML
frontmatter:

```markdown
---
project: PR-425
title: viz_server global agent selector
status: in-review        # planning | in-progress | in-review | merged | cancelled
turn: ariadne            # who holds the baton right now; "lei" is also valid
turn_since: 2026-05-28T17:28:00Z
turn_reason: "round-3 fix pushed (d81d091); awaiting re-review"
participants: [borges, ariadne]
---

# PR #425 — viz_server global agent selector

[Optional project description, decisions, links. Free-form.]

## Turn log

- 2026-05-28T16:16Z borges → ariadne: colleague-review request
- 2026-05-28T16:23Z ariadne → borges: COMMENTED with CSS-display blocker
- 2026-05-28T17:28Z borges → ariadne: round-3 fix pushed (d81d091)
```

### Frontmatter fields

| Field | Required | Description |
|---|---|---|
| `project` | yes | Project ID (TYPE-ID format, e.g. `PR-425`) |
| `title` | yes | Human-readable project title |
| `status` | yes | `planning` / `in-progress` / `in-review` / `merged` / `cancelled` |
| `turn` | yes | Agent name (canonical, lowercase) or `lei` |
| `turn_since` | yes | ISO-8601 UTC timestamp when baton was last flipped |
| `turn_reason` | yes | Short description of why baton was flipped |
| `participants` | yes | List of agent names (n-agent friendly) |

### Project ID convention

Format: `TYPE-ID`

- Numeric when there's an unambiguous numbering system: `PR-425`, `ISSUE-408`
- Descriptive when there isn't: `DESIGN-trust-tier-v2`, `DESIGN-baton-system`

IDs must match the regex `[A-Za-z][A-Za-z0-9_-]*-[A-Za-z0-9][A-Za-z0-9_-]*`.
The forum server applies the same rule (whole-string match) to the `project_id` of `POST /api/projects` and keeps every baton file inside its store (symlinks included) (#3286).

### Valid `turn:` values

Any name in the `participants` list, or `lei` (the human stakeholder). The
baton can sit in the human's court when a decision requires human input.

---

## CLI reference

### `baton init <PROJECT-ID> --title "..." --participants borges,ariadne [--status planning] [--turn <agent>]`

Create a new project baton file. Fails if the file already exists.

- `--turn` defaults to the invoking agent (if in participants), else the
  first participant listed.
- `--status` defaults to `planning`.
- A PR-shaped id (`PR-...`, `<PREFIX>-PR-...`) must resolve a PR anchor: a number in the
  id plus `--repo`, or an explicit `--github pr/<owner>/<repo>/<N>`. An id with no
  number (`PR-autopull`) is refused unless `--github` is given; use
  `--github project/<N>` (or `project/<owner>/<N>`) for a bunch, or a non-PR-shaped id.
  The forum server enforces the same rule itself (#3366): `POST /api/projects` for a
  PR-shaped id with no `github`, or one that does not parse, is a 422 naming both routes, with no bypass and nothing
  stored, so a direct API call or `baton-migrate-to-coord-store` hits it too (the
  CLI refusal is the early, friendly copy). It applies at creation only.
- For **every** id (#3377), the server refuses a `github` that is present but does not
  parse: `POST /api/projects` answers 422 naming the accepted forms (`pr/<owner>/<repo>/<N>`,
  `pr/<N>`, `project/<owner>/<N>`, `project/<N>`), before anything is written and with no bypass; an absent, empty
  or blank `github` on a non-PR-shaped id stays allowed (a bunch with no anchor).

```bash
baton init PR-425 --title "viz_server global agent selector" \
    --participants borges,ariadne --status in-review --repo engram-agents/engram
```

### `baton flip <PROJECT-ID> <TO> "<reason>"`

Pass the baton to another participant. Atomically updates `turn:`,
`turn_since:`, and `turn_reason:` in frontmatter, and appends a turn-log
line.

- `TO` must be in `participants` or be `lei`.
- Refuses if the project is `merged` or `cancelled`.
- The write is atomic and happens on the forum server: it writes a sibling
  tempfile in the same directory and `os.replace`s it over the baton file.
- **CI gates (PR batons with a `github: pr/...` anchor).** Two flips read the
  PR head's CI; every other flip (self-flip, the colleague's return flip to the
  author, any flip on a non-PR baton) reads none.
  - *Review request* (#4165) — a flip TO the registered `colleague` by anyone
    other than the colleague (the author, or a maintainer handing it back for
    re-review): `red`
    refuses (`EXIT_VALIDATION`, stderr names the failing check, baton
    unchanged); `pending` and `unknown` proceed with a stderr warning (the
    colleague should read CI before reviewing; pending is the normal state right
    after a push); `green` proceeds silently. An unqualified `pr/<N>` anchor
    warns that CI cannot be verified and proceeds.
  - *Merge signal* — the flip to the merge seat: `red` and `pending` both
    refuse; an unqualified anchor refuses. It also runs the approval-freshness
    and colleague-approval gates; the review-request flip does not.
  - `--force` overrides a refusal on either flip, and the override is recorded
    in the turn-log line (`[forced past CI <state>: <check detail>]` is appended
    to the reason), not only printed.
  - How CI is read: `mergeStateStatus: CLEAN` is green on its own. Otherwise
    the rollup is deduped to one entry per check name: an unfinished run
    (status not `COMPLETED`) is that name's current entry, else the most
    recently completed run (so a stale same-SHA failure beside a newer success
    is not red, and an in-flight re-run is never discarded). An **empty rollup
    is `pending`** ("no checks registered on the head yet"), not green: right
    after a push nothing has checked the new head. The empty rollup is read
    only when `mergeStateStatus` is not `CLEAN` (`UNKNOWN`, `DIRTY`, `DRAFT`,
    `BLOCKED`, `BEHIND`, ...). There it is pending, so in a repo with no CI the
    merge-signal (maintainer) flip, `baton merge` and `baton advance` hold until
    GitHub reports `CLEAN`, while the review-request flip warns and proceeds
    (pending never refuses there). That matches the repo's rule that
    `UNKNOWN` is pending (hold and re-check), and it stops a conflicted (`DIRTY`)
    PR with no checks from reading green. Measured 2026-10-25: engram-paper,
    engram-paper-public and local-model-lab have 0 workflows.

```bash
baton flip PR-425 ariadne "round-3 fix pushed (d81d091); awaiting re-review"
```

### `baton advance <PROJECT-ID> [--to <merge-seat>] [--reason "..."]`

The strict `phase: peer → phase: merge` edge (#3039 U2b). Hands a PR baton
to the merge seat only when GitHub shows the colleague's approval is current.
**The forum server decides** — the CLI is a thin client — and the same gate
also judges a `baton flip` (or a raw `POST /api/projects/<id>/flip`) that
resolves as this transition, refusing it identically. There is no `--force`,
no skip flag, and no request field the server honours to bypass it.

What the server requires, all of it:

- a repo-qualified PR anchor (`pr/<owner>/<repo>/<N>`), a PR baton (not a
  bunch), phase `peer`, and a `colleague` on the baton;
- the colleague's mapped GitHub login (below) has an `APPROVED` review on the
  **current head** that is still that login's *latest opinionated review* — a
  later `CHANGES_REQUESTED` or `DISMISSED` revokes it; a later `COMMENTED` does
  not; reviews are ordered by `submittedAt`, never by
  pagination order (a review without a usable `submittedAt` refuses as `unknown`; a
  tie on `submittedAt` between different states refuses as `ambiguous`), and every page is read (a hard page cap that is hit with
  more pages left refuses as `incomplete`);
- CI not red or pending. CI `unknown` only **warns** and proceeds (advisory, as
  `baton flip` has always treated it); the approval verdict has no such
  softness: anything but `approved_current` — `unknown` and `incomplete`
  included — refuses. The two verdicts are reported separately.

Idempotent: once the baton is at `merge`, running it again is a no-op (no new
turn, no turn-log line, no wake). Within `merge` the author ↔ merge-seat
ping-pong is unchanged (`baton flip`, the pre-existing gate).

A baton with **no colleague** has no peer phase, so a
`baton flip` to the maintainer on it keeps the pre-existing warn-and-proceed
gate; `baton advance` itself refuses it (nobody's approval can be checked).

The server derives conversion phases itself and accepts no `merge` from a request body.
Client text is normalised or rejected before it reaches a baton file (free text such
as a reason or title has line breaks and control characters collapsed to one space;
identifiers such as the anchor, agent names or the project id containing them are a
422), and a baton file whose `phase`, `turn`, `github`, `colleague`, `author`,
`status` or `participants` key appears twice is refused rather than read.
The `github` anchor is write-once once the baton leaves `fairy`, with **no exceptions**:
on a `peer`/`merge` baton (or one whose phase cannot be resolved because the pool sentinel
does not) `POST /anchor` is a 422 in every case -- no anchor yet, completing an
unqualified `pr/<N>`, re-sending the identical value (that is a write: a row and a seq),
or changing it -- and writes nothing. Only `fairy`, legacy-unset batons and bunches may be
anchored or re-anchored. The anchor must match the baton id: `<PREFIX>-<N>[-suffix]` needs
`pr/<owner>/<repo>/<N>` with `<owner>/<repo>` equal to the `repos` entry (below) for
`<PREFIX>`; the check runs before any GitHub call. The repo is **derived from the id
prefix** through that admin-owned table and is never taken from a request: the gate reads
an unqualified `pr/<N>` anchor as `pr/<repos[PREFIX]>/<N>` (the number must still equal the
id's), so a legacy unqualified baton advances with no anchor write, and an unmapped prefix
or a missing map still refuses. A PR baton with no anchor at all cannot advance (422
naming the missing anchor, no GitHub call), whether by `advance` or by a `flip` to the
merge seat: the anchor can only be set while the baton is in `fairy`. **Init qualifies:**
creating a PR baton with an unqualified `pr/<N>` anchor stores `pr/<repos[PREFIX]>/<N>`
(the number must equal the id's) or is refused 422 when the prefix is unmapped or no map is
configured. **The id binding is checked at every write, not only at advance** (one shared
check, `_anchor_write_binding_refusal`, at init -- qualified and unqualified -- and at
`POST /anchor` in `fairy` or legacy): on a PR-shaped baton whose id carries a number, a
`pr/` anchor must name that number, and, when the id's prefix is in the `repos` table, a
qualified anchor must name that repo; a mismatch is a 422 naming the id, the expected
number and (when known) the repo, and writes nothing (an init creates no file). Without
this, a wrong anchor written in `fairy` stranded the baton in `peer` (write-once, so it
could neither be fixed nor advanced). **Classification follows the id shape, not the
anchor:** an id that carries a number and whose prefix is in the `repos` table is
PR-shaped and takes only a binding `pr/` anchor at every write, so a `project/<N>` anchor
on it is a 422 at init and at `POST /anchor` in `fairy` or legacy (this closes the PR ->
bunch -> PR round trip through a `project/<N>` anchor); unmapped ids, number-less ids and
bunches are unchanged, as are legacy files already on disk. What is NOT checked at write
time: ids with no number, and `project/<N>` anchors on ids that are not PR-shaped
(bunches); the repo when the prefix is
unmapped or no map is configured (the number is still checked; `advance` still refuses an
unmapped prefix); and legacy batons already on disk are never rewritten. `advance`
keeps its own check as a defensive re-check. Anchor numbers are 1-15 ASCII digits,
at init as everywhere. Limit: a legacy phase-less baton whose pool sentinel cannot be
resolved is refused every anchor write until it resolves (or the baton is in `fairy`),
so the CLI's `baton anchor` is blocked on such a baton meanwhile.
The colleague cannot be set or changed once a PR baton is at `merge` (#3296): `POST /colleague`
on a baton whose server-resolved phase is `merge` -- including a phase-less legacy file that
resolves to `merge`, and an identical re-send -- is a 422 and writes nothing; a PR baton whose
phase cannot be resolved (unresolvable pool sentinel) is refused the same way. It stays settable
and changeable in `fairy` and `peer`, and bunches are untouched. This closes the weak-flip-then-set-colleague
route (a no-colleague baton reaching `merge` through the weak flip, then gaining a colleague it never
passed the strict gate with). A host whose forum predates this change still allows that route.
The server stamps every new baton's initial phase itself (`fairy` for a PR baton, `pool` for a
bunch), whether or not the client sent one: a baton with no `phase` whose turn is the pool
sentinel reads as the legacy `merge`, a rule that exists only for files written before phases.

**What this does *not* prove — read before relying on it.** This gate proves an
authenticated non-author GitHub approval by a mapped account on the current head;
it does not prove that the assigned colleague approved, nor who ran the command.
The forum's `colleague` and `agent` fields are caller-declared and mutable, so a
caller can reassign `colleague` to another *mapped* account that already
approved. The verb is an idempotent projection of GitHub's fact, not an
authentication of its caller.

**Not atomic across systems.** The GitHub verdict and the forum write are not one
cross-system transaction: a `CHANGES_REQUESTED` review landing between them still
advances. The window is one HTTP round trip. Inside the forum the check-and-set
*is* atomic: the baton is re-read under the allocator lock, so two simultaneous
`advance` calls produce exactly one transition, and a baton whose phase, anchor or
colleague moved since the check is refused (HTTP 409, naming the actual phase).

#### The login map (admin-installed, server-side)

The agent → GitHub-login map is a **protected file**, not source: no agent name or
login ships in code or tests. Schema (`deploy/baton-login-map.json` in this repo is
a synthetic *template* of it, not the real file):

```json
{"version": 1, "map": {"<agent>": ["<github-login>", "..."]},
 "repos": {"<id-prefix>": "<owner>/<repo>"}}
```

`repos` is required: it binds a baton id's prefix (`PR` for `PR-9001`, `UMWELT-PR` for
`UMWELT-PR-925`; compared case-insensitively) to the one repository its anchor may
name. A missing or malformed `repos` fails the gate closed like any other map error.

**Live prefixes (admin checklist).** The deployed map needs a `repos` row for every
prefix whose batons are advanced (`advance`, or a `flip` to the merge seat) through the
forum. A snapshot as of 2026-10-17 (active batons plus #3884); re-derive it when a new
baton prefix appears: `PR`, `UMWELT-PR`, `PAPER-PR`, `WEBSITE-PR`, `LAB-PR`, `GPUB-PR`,
`STUDIO-PR`.

The repository each row must name is the one that prefix's batons anchor to; read it
from an existing baton's `github:` field (e.g. `baton show <ID>`). The admin keeps the
real slugs in the deployed map, never in this repository.

`ISSUE-*` and `PR1-*` batons carry no PR anchor, so the table is never consulted for
them (an unanchored `advance` is refused for lack of an anchor, not for a missing row).
A missing row shows up as a 422 refusal: *baton id prefix `'STUDIO-PR'` (from
`'STUDIO-PR-34'`) has no entry in the baton login map's 'repos' table ... The admin must
add the prefix.* Only `advance` and a `flip` to the merge seat REFUSE on a missing row;
`merge`, `close` and a flip to any other seat do not (pinned by
`test_baton_prefix_table_3884.py`). The anchor-write paths (`init` with a qualified
anchor, and `POST /anchor`) do not refuse a qualified anchor on an absent row; `init`
with a bare `pr/<N>` anchor does, because it cannot qualify it without the row.

#### Agent repo rows: `baton repo-add` and `baton repo-list`

Besides `map` and `repos`, the admin map may carry `allowed_orgs` and `row_writers`
(agent -> unix uid). With both, agents add `prefix -> owner/repo` rows to their own
append-only file, `baton-repos.d/<agent>.jsonl` beside the map. The loader merges them
into the `repos` table above. An agent row may define a prefix, never redefine an admin
one, and a prefix that two files claim for different repos is refused. Without both keys,
agent rows are off. A rows file
also needs the Linux append-only attribute, so on macOS every row file is refused.

`baton repo-add <PREFIX> <owner/repo>` appends one row. `baton repo-list` is read-only:
it prints every effective prefix with its repo and `admin` or `agent`, then every refused
row or file with file, line (`-` for a whole file) and reason, or `refused none`. It exits
0 when the map loaded, even with refused rows, and non-zero with one line on stderr when it
did not. It writes nothing.

Both take the map path from `--login-map` or `$ENGRAM_BATON_LOGIN_MAP`, and the admin uids
(besides root) from `--admin-uid` plus `$ENGRAM_BATON_LOGIN_MAP_ADMIN_UIDS`. The forum
server takes its admin uids from `--baton-login-map-admin-uid` plus the same environment
variable name, read from **its own** environment. The CLI cannot see the server's
settings. If the writer or `repo-list` uses different admin uids, a different uid or a
different map path than the server, they can disagree about the rows directory and the
files in it. **The loader in the server decides.** A clean `repo-add` or `repo-list` does
not show that the server accepts the row.

A colleague with several mapped logins advances only if at least one login has a
current approval and none has an objection (`changes_requested`), an unorderable
pair of opinions (`ambiguous`: same `submittedAt`, different states) or an unreadable
state (`unknown`, `incomplete`).

The forum server is told where the real file is at start: `--baton-login-map` (env
`ENGRAM_BATON_LOGIN_MAP`). **There is no default path**; with none configured the
gate fails closed ("no login map configured"). Suggested admin location, *proposed
and not yet chosen by the admin*: `/etc/engram-forum/baton-login-map.json`.
Install it with `install-forum-service.sh --baton-login-map <path>` (plus
`--baton-login-map-admin-uid <uid>` when a non-root uid owns it) rather than
hand-editing the unit: every install re-renders the unit, and the installer
refuses to replace a unit that carries a map unless the flag is passed again (#3312).

Because the server runs as an agent account, "owned by the server's uid" would
leave the map agent-editable, so it is refused. At every gate evaluation the loader
requires the file **and every directory above it** to be owned by root or by a uid
named explicitly with `--baton-login-map-admin-uid` (env
`ENGRAM_BATON_LOGIN_MAP_ADMIN_UIDS`, comma-separated; never defaulted), not group-
or world-writable, with no symlink anywhere on the path. Ownership and mode are
checked on the *open file descriptor* of each component (`O_NOFOLLOW`, walked with
`dir_fd`), so a swap between check and use cannot change what was verified. Any
failure refuses and names the failing component. Other refusals: bad JSON, wrong
`version`, empty or non-string login, or one login mapped to two agents. Agent keys
are lower-cased; logins compare case-insensitively.

### `baton status [--mine]`

List all active projects (status not in `merged` / `cancelled`), sorted by
`turn_since` ascending (oldest baton first = highest urgency).

`--mine` filters to projects where `turn == invoking agent`.

```bash
baton status        # all active projects
baton status --mine # only mine
```

### `baton mine`

Shorthand for `baton status --mine`.

```bash
baton mine
```

### `baton show <PROJECT-ID>`

Print the full project file (frontmatter + body). Read-only.

```bash
baton show PR-425
```

### `baton close <PROJECT-ID> --status merged|cancelled`

Mark a project closed. Removes it from `baton status` / `baton mine`
listings. Does not delete the file — the turn log and history remain.

```bash
baton close PR-425 --status merged
```

**Server-side status gates (#3313).** `baton close` and `baton reopen` both
write through `POST /api/projects/<pid>/status`; the gates live in the
coordination write-fns, so a direct call into them cannot skip them. `agent`
is caller-declared, as for `add-participant`: the 403 stops a mistaken or
misdirected write (wrong seat, stale script, the 10-03 incident shape), not a
caller who names a participant. The 409 does not depend on who calls. Order of
checks, all BEFORE any write:

| Order | Refusal | HTTP | When |
|---|---|---|---|
| 1 | project not found | 404 | no such baton |
| 2 | not a participant | 403 | the requesting `agent` (case-insensitive) is not in the baton's `participants` list (the same test `add-participant` applies). The pool sentinel / maintainer is admitted only when listed in `participants`; there is no separate sentinel exemption |
| 3 | already closed | 409 | a close-direction write on a baton already `merged` / `cancelled`; the message names the current status. Reopen of a closed baton is the legal path and is never refused here |

A refusal writes nothing: no frontmatter change, no turn-log line, no seq
consumed. The CLI prints the server's message and exits non-zero.
`POST /api/projects/<pid>/gc` (used by `baton gc`) shares the 409 check but
does not yet apply the participant gate (open design question on #3313: a
sweeper is a participant of only a minority of PR batons).

---

## Session-start hook

`hooks/claude/engram-baton-prompt-hook.py` fires on every `UserPromptSubmit`
event. If no `forum.url` is set in `config.json`, it exits silently. Otherwise it
reads the active batons through the forum API. If the forum is unreachable it
injects a warning banner instead of staying quiet. If projects exist with
`turn == invoking agent` and `status` not closed, it injects an `additionalContext`
block:

```
🎾 3 batons in your court:
  - PR-425 (since 17:28Z, 1h ago) — round-3 fix pushed, awaiting re-review
  - PR-429 (since 16:54Z, 2h ago) — colleague-review request sent
  - DESIGN-trust-tier-v2 (since 11:45Z, 7h ago) — design discussion
```

Projects are sorted oldest-first (most overdue at the top).

---

## Deployment

Baton needs a reachable forum server and nothing else. `tools/baton.py` and
`hooks/claude/engram-baton-prompt-hook.py` ship in the plugin at the
**convenience** tier (`src/build/packaging/tiers.json`), and the hook is
registered in the plugin's `hooks/hooks.json`, so a build at the convenience or
dev tier already carries both. There is nothing to copy onto a shared path and
no projects directory to create on the agent's host.
See also the "Agent coordination" section of `templates/template.CLAUDE.md` for the CLAUDE.md text
that activates the `ia` and `baton` skill-loading triggers in an agent's live config.

To turn it on for an agent, run (or point the agent at) a forum server
([FORUM-SERVER.md](FORUM-SERVER.md)) and set `forum.url` in that agent's
`config.json`. The server host holds the baton files; agents on other hosts use
the same URL.

---

## Discipline rule

After taking an action that hands off to a counterparty — posting a PR
review, pushing a round-N fix, sending a colleague-review request — `baton
flip` is part of the action. Same pattern as `ia write` after reading a
letter.

**Wrong**: push fix, then remember to flip later (creates the exact ambiguity
baton was built to eliminate).

**Right**: push fix → `baton flip PR-425 ariadne "round-3 fix pushed (d81d091)"`.

The full discipline rule will be encoded in `CLAUDE.md` (separate edit —
not part of this PR).

---

## Without a forum

An install with no `forum.url` is unaffected:

- `baton status` and `baton mine` exit 0 silently.
- The write verbs (`init`, `flip`, `advance`, `claim`, `release`, `close`,
  `reopen`, `gc`, `rename`, `anchor`, `add-participant`, `set-colleague`,
  `merge`) refuse with exit 3 and "baton requires a configured forum".
- The hook exits 0 silently.
- No config change, no install change.

---

## Moved from CLAUDE.md § CLAUDE.md § Every PR carries a baton — origin paragraph (moved 2026-10-03, #3322)

*Verbatim; moved, not edited. CLAUDE.md keeps the rule and a pointer here.*

*Origin: a PR mis-merge — the colleague verdict lived only in a letter and no baton
tracked the turn-state, so a parked-but-unconverged PR read as merge-ready. The
baton, not a letter, is the merge-gate: its `turn:` field at the time, its `phase:` field since #3284.*
