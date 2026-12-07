# engram-selfreload (#4327)

A Claude Code mod that lets the agent run its own plugin-upgrade steps, one fixed step at a time. **Off by default.**

Developer tier. Nothing in this folder is loaded into a session by the repo; installing it and setting `enabled` to `true` are two separate deliberate acts.

## What it does

One model-callable tool, `selfreload_step`, with one parameter `step`, a closed enum:

| step | what it runs (literal, built from no input) |
|---|---|
| `update` | `/plugin marketplace update engram-local` |
| `reload` | `/reload-plugins --force` |
| `reconnect` | `/mcp reconnect all` |
| `status` | nothing: reports what this mod ran this session |

A call only fills ONE pending slot. When the turn ends (`turn.complete`) the mod consumes the slot first, runs the command with a timeout, writes a record row, and only then submits a fixed continuation so the agent wakes and sees the outcome:

```
engram-selfreload: the step '<name>' has run (outcome: ok|error|timeout). <one fixed instruction sentence>
```

Nothing is interpolated into that text: not the command's output, not an error message, not any input.

## Gates

- **Off unless `options.enabled === true` exactly.** Anything else (absent, `false`, the string `"true"`, `1`) registers nothing at all.
- **One step pending at a time.** A second call is denied and names the pending one.
- **Not for sub-agents.** A call that carries a sub-agent identity is denied.
- **Turn budget.** At most 3 mod-started turns in a row. A prompt from a person (`composer` or `bridge` origin) resets the count. At 3 the next step is refused loudly and nothing is submitted.
- **`update` and `reload`** run `bin/selfreload_check.py gate <step>` (by argument vector, never a shell string) when the tool is called, and AGAIN right before the command runs at the end of the turn (the model keeps working in between). They are refused unless the helper exits 0 and prints, each exactly once: `ref` (40 hex, or 64 in a SHA-256 repository), `digest` (64 hex, what the mod's helper computed for the loaded tree), `annotation_digest` (64 hex, from the signed tag annotation), `state` (`tagged` or `green`) and, for `tagged` only, `tester`. A refusal at run time writes a `refused` row and wakes the agent with the outcome `refused`; the command does not run. The row holds the run-time values. The pinned key fingerprint in the helper is **empty in this PR, so update and reload are refused in every case.** That is the intended shipped state; the checks below are built and tested, and a later PR wires them (which clone, which installed root).
- **One slot, claimed at once.** The pending slot is claimed before the first check starts, so two parallel calls in one turn cannot both be queued: the second is denied with the pending step named. A call whose check refuses gives the slot back.
- **`reconnect`** is refused unless a stop row for this session exists; nothing in this PR writes one. (A stop row is a `server-stop` row with outcome `ok`, with no reconnect since.) The mod never stops the server itself. The record is a file the agent can edit, so a stop row put there by hand allows one reconnect, bounded by the turn budget. `reconnect` has no content check.

## The record

One JSON file per row under `$ENGRAM_HOME/selfreload/rows/` (fallback `$HOME/.engram`). A row holds the exact literal command, the trigger, the ref, the `digest` the helper computed for the tree this seat loaded, the `annotation_digest` from the signed tag, the `state` (`tagged (tester-only)` or `green`), the `tester` (tagged state only), the session id and the outcome (`ok`, `error`, `timeout`, `refused`, `dropped`). A tester compares `digest` with `annotation_digest` side by side; two seats claiming the tester name for one tag is then a fact on the record. A refusal at the gate writes a row too (`command` is `null`). A row that cannot be written is counted; the count rides on the next written row as `lost_before` and is reported by `status`.

`status` reports only what the mod minted this session: the last steps with their ref, both digests, state and tester, the switch value, and the lost-row count. It reads no configuration and writes no row.

## The helper: `bin/selfreload_check.py`

- `digest <root>`: sha256 over `<sha256> <octal mode> <path>` lines (paths as bytes, bytewise sorted, LF between lines and one trailing LF). Excludes the directories `.git/`, `__pycache__/` and `.pytest_cache/` (and everything under them), and any directory `types` directly inside a `.claude-plugin/` directory: engine-written on mod load, it follows the Claude Code version, and a mod's loadable surface stays in the digest through its `hooks/hooks.json` and `.claude-plugin/plugin.json`. Refuses any symlink, any path with LF or CR, an unreadable file, a missing root.
- `verify-tag <repo> <tag> <fingerprint>`: two states, one path. `deploy/YYYY-MM-DD` is the tagged state (only the seat the signed annotation names as `tester` may take it; any other seat is refused with the words `tagged, not green`). `deploy/YYYY-MM-DD-green` is the green state (any seat). No other name is accepted. The name is resolved once to an object id; the tag must be annotated; its signature must verify against the pinned fingerprint; and the signed object's own `tag` header must equal the requested name (a ref is unsigned data, so an old signed object cannot be replayed under a new name). Only then is the annotation read, and only its signed part: exact `key: value` lines `tester:` (tagged), `commit:` and `tree:` (40 or 64 hex, and they must be what the tag points at), `digest:` (64 hex). A duplicate or malformed known key refuses; unknown keys are ignored and never printed. Exit 0 prints `tag`, `tree`, `commit`, `state`, `tester` (tagged only) and `annotation_digest`.
- The seat's own name is `agent_name` in `config.json` in the seat's ENGRAM home, given to the helper's `verify-tag` as `--seat-home <absolute dir>`; the helper reads no `ENGRAM_HOME` variable itself. The wiring round passes it. In this PR nothing passes it (the mod runs `gate <step>` only, and `gate` takes no more arguments), so the gate refuses anyway. No argument, a relative path, an unreadable file or an empty value is not the tester. The match is exact and case-sensitive. That file is agent-editable, so this bounds an accident and leaves a trace in the record; it is not a fleet control. Widening the tagged state needs the release key, and green needs no identity.
- `diff <rootA> <rootB>`: the same comparison between two directories; prints one line per path that is missing on a side or whose `<sha256> <mode>` differs (never content), exits 0 when equal and 1 when different.
- `export-and-compare <repo> <tree-id> <installed-root>`: exports that tree id by id and compares digests. When they differ the refusal also names the differing paths with both sides' hash and mode (at most 20, then `and N more`). The tree is walked with `ls-tree` and read with `cat-file blob`, never `git archive`, so the repository's own attributes (`export-ignore`, `export-subst`) cannot change the bytes. Symlinks and submodules refuse.
- Every git call the helper makes runs with no `GIT_*` variable from the caller and with global and system config off.
- A `.pyc` file counts like any other file, unless it sits under a `__pycache__/` directory: Python can import a sourceless `.pyc`, so a stray one is code. Plainly: every file under a `__pycache__/` directory is outside the binding, hash-checked or not.
- `gate <step>`: what the mod runs.

It fails closed and uses no network.

## What this does and does not protect

These checks live in files the agent can edit. They prevent accidents and make each upgrade visible in a record. The binding holds against an agent that can change data and configuration, not against one that edits the plugin tree, which is the boot path no mod gates.

## Tests

```
claude plugin validate tools/engram-selfreload
claude plugin test tools/engram-selfreload
python3 -m pytest tests/test_selfreload_check_4327.py
```

Install, once the plugin is published from a marketplace: `/plugin install engram-selfreload --marketplace <owner>/<repo>`.

Save the runner output to a file first and read the `(fail)` lines, not only the counts.

The mod's source stays free of `$` outside `hooks/register.ts`: the hooks live in `hooks/selfreload.ts` and take an `Io` that `register.ts` builds. `hooks/kit.ts` is the shared test rig.
