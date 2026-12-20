# engram-selfreload (#4327)

A Claude Code mod that lets the agent run its own plugin-upgrade steps, one fixed step at a time. **Off by default.**

Developer tier. Nothing in this folder is loaded into a session by the repo; installing it and setting `enabled` to `true` are two separate deliberate acts.

## What it does

One model-callable tool, `selfreload_step`, with one parameter `step`, a closed enum:

| step | what it runs (literal, built from no input) |
|---|---|
| `update` | `/plugin marketplace update engram-local` (the harness then reloads plugins by itself; see The record) |
| `reload` | `/reload-plugins --force` |
| `replace` | stops this session's own memory server, then `/mcp reconnect all`, then confirms a new server (Linux only; see Replace) |
| `status` | nothing: reports `enabled`, the live step list `steps`, and what this mod ran this session |

A call only fills ONE pending slot. When the turn ends (`turn.complete`) the mod consumes the slot first, runs the command with a timeout, writes a record row, and only then submits a fixed continuation so the agent wakes and sees the outcome:

```
engram-selfreload: the step '<name>' has run (outcome: ok|error|timeout|refused|no_server). <one fixed instruction sentence>
```

Nothing is interpolated into that text: not the command's output, not an error message, not any input.

## Gates

- **Off unless `options.enabled === true` exactly.** Anything else (absent, `false`, the string `"true"`, `1`) registers nothing at all.
- **One step pending at a time.** A second call is denied and names the pending one.
- **Not for sub-agents.** A call that carries a sub-agent identity is denied.
- **Turn budget.** At most 3 mod-started turns in a row. A prompt from a person (`composer` or `bridge` origin) resets the count. At 3 the next step is refused loudly and nothing is submitted.
- **`update`, `reload` and `replace`** (`replace` is gated as `gate update`) run the helper `gate <step> --seat-home <home> --mod-root <the mod's own root>` (by argument vector, never a shell string) when the tool is called, and AGAIN right before the command runs at the end of the turn (the model keeps working in between). The helper that runs is the one in the **installed plugin tree**, `<home>/marketplace/plugins/engram/tools/engram-selfreload/bin/selfreload_check.py`, found from the seat home and never from the folder the harness loaded the mod from (a plugin cache copy sits outside the digest, so an edit to it would change nothing the gate sees). The helper refuses when `--mod-root` is not that installed mod folder, or when it is itself not the installed copy; both refusals name both paths (the reason the agent sees is cut at 400 characters with no marker, so two very long paths can lose the end of the second; the row holds the same cut text). They are refused unless the helper exits 0 and prints, each exactly once: `ref` (40 hex, or 64 in a SHA-256 repository), `digest` (64 hex, what the mod's helper computed for the loaded tree), `annotation_digest` (64 hex, from the signed tag annotation), `state` (`tagged` or `green`), for `tagged` only `tester`, and `signer` (the pinned holder whose key verified the tag, in the shape of a seat name; it comes from the helper's pin, never from the annotation). A refusal at run time writes a `refused` row and wakes the agent with the outcome `refused`; the command does not run. The row holds the run-time values. `<home>` is the ENGRAM home the mod resolves for its record rows (`ENGRAM_HOME`, else `$HOME/.engram`); a mod with no home refuses. The pinned release-key map in the helper (`PINNED_KEYS`) carries **the two holder keys**, installed by hand; an empty map (a tree edited back to one) is refused in every case. The gate's inputs are wired: the deploy record `<home>/.deployed-version`, the clone named by `selfreload_source_clone` in `<home>/config.json`, and the installed root `<home>/marketplace/plugins/engram` (see `gate` below).
- **One slot, claimed at once.** The pending slot is claimed before the first check starts, so two parallel calls in one turn cannot both be queued: the second is denied with the pending step named. A call whose check refuses gives the slot back.
- **`reload`** is refused unless the record shows an `update` row with outcome `ok` in this session, with no `reload` that ran since (ok, error or timeout; a refused one does not count) and no later `update` that failed. The harness already reloads plugins by itself after a marketplace update, so a `reload` is only ever the second half of an update; at most one reload runs between two updates (two updates in a row still allow one reload). A reload that ran also spends the grant in memory, so a reload row that could not be written does not leave it open for the rest of the process. The content check runs first, so a refusing helper's reason is the one the agent reads, and a record refusal still names the helper path that ran. The record is a file the agent can edit, so an update row put there by hand allows one reload, bounded by the turn budget. **Not measured:** whether a `reload` after the harness's own reload is harmless; the mod treats it as unknown and allows it once, on the record.
- **`reconnect` is not a step any more.** A call is refused with a pointer to `replace`, and nothing runs. A `server-stop` row, written by hand or by the mod, is read by nothing. The `update` row and the checkpoint record are preconditions of `replace`, and both are files the agent can edit. The `reload` gate reads the `update` row too.

## Replace

`replace` (#5326) queues like the others and runs at turn end: content check, preconditions, stop, confirm the exit, `/mcp reconnect all`, confirm a new server, rows, one wake line. The preconditions are also checked when the tool is called, so a refusal reaches the agent in words. The process work is `bin/selfreload_replace.py`, run by argument vector from the installed tree only (a plugin cache copy refuses, as for the content helper). It refuses, and nothing is signalled, unless all hold:

- the platform is Linux;
- this session has an `update` row with outcome `ok`, and `<home>/compact/last-checkpoint.json` is newer than the latest one, says `backup_ok: true`, and its snapshot queue status is `ok` or `set_aside`. "Saved" here means the store was checkpointed after this session's update, not necessarily by this session (on a shared home);
- the snapshot queue itself, read with the installed tree's `engram_snapshot_backlog.read_backlog`, is readable and has no pending job (the record holds no count, so a young job shows only there). That reader skips a queue line that is not valid JSON, so such a line is not seen. A pending-job refusal says to wait a few seconds, then call `replace` again, and not to checkpoint again (a checkpoint normally queues a new job); a job that keeps failing can stay pending, so the refusal also says to stop retrying if it repeats after a few minutes and to use the typed reconnect command. The other refusals here say to checkpoint;
- exactly one process has a two-element argv that passes `identity_ok` (of `tools/check_stale_processes.py`), names this home's `marketplace/plugins/engram/server.py` by real path, has the helper's uid, and is a child of the helper's own parent.

The identity is read again immediately before the signal. TERM only, never KILL. Exit means the (pid, `/proc` start tick) pair is gone (a zombie counts); not seen within 10 s, no reconnect is issued and the row says `error`. After the reconnect the helper waits 30 s for a new server of the same identity with a later start tick; if none, one more reconnect and wait; still none, the outcome is `no_server`. The command's own result is not evidence.

Rows: `server-stop` only after a confirmed exit, then `replace` with the outcome. `<home>/selfreload/last-replace.txt` holds one JSON object (`outcome`, `stopped_pid`, `new_pid`, `time`; no secrets; written by temp file and rename) on every run that signalled or tried to, so it can be read when no memory server exists.

The stop and reconnect sequence was measured by hand and with a dummy server on a Linux terminal seat; the `replace` step itself has not been run on a live seat.

**A TERM can lose an in-flight call; whether a multi-commit call could be left half-applied is not measured.** Not measured either: macOS, the desktop app.

## The record

One JSON file per row under `$ENGRAM_HOME/selfreload/rows/` (fallback `$HOME/.engram`). A row holds the exact literal command, the trigger, the ref, the `digest` the helper computed for the tree this seat loaded, the `annotation_digest` from the signed tag, the `state` (`tagged (tester-only)` or `green`), the `tester` (tagged state only), the `signer` (the holder whose key signed the release), the `helper` (the path of the helper file that ran the check, so a tester can see which file judged the tree), the session id and the outcome (`ok`, `error`, `timeout`, `refused`, `dropped`). A tester compares `digest` with `annotation_digest` side by side; two seats claiming the tester name for one tag is then a fact on the record. A refusal at the gate writes a row too (`command` is `null`). Its `helper` is the path of the helper that ran the check; a refusal made before any helper ran, and a `dropped` row, carry `helper: null`. An `update` row that ran carries a fixed `note`: the harness reloads plugins by itself after a marketplace update (measured on the tester seat, harness 2.1.346), this row records the update only, and no row of this mod covers that reload. Whether a refused gate stops that reload has not been measured. A row that cannot be written is counted; the count rides on the next written row as `lost_before` and is reported by `status`.

`status` reports only what the mod minted this session: the last steps with their ref, both digests, state, tester, signer and helper path, the switch value, and the lost-row count. It reads no configuration and writes no row.

## The helper: `bin/selfreload_check.py`

- `digest <root>`: sha256 over `<sha256> <octal mode> <path>` lines (paths as bytes, bytewise sorted, LF between lines and one trailing LF). Excludes the directories `.git/`, `__pycache__/` and `.pytest_cache/` (and everything under them), and any directory `types` directly inside a `.claude-plugin/` directory: engine-written on mod load, it follows the Claude Code version, and a mod's loadable surface stays in the digest through its `hooks/hooks.json` and `.claude-plugin/plugin.json`. Refuses any symlink, any path with LF or CR, an unreadable file, a missing root.
- `verify-tag <repo> <tag> <fingerprint>=<holder>[,<fingerprint>=<holder>...]`: the pin is the argument, a comma-separated list of `<fingerprint>=<holder>` entries (example: `AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=holder-a,BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB=holder-b`), the same shape as `PINNED_KEYS`. A fingerprint is 40 or 64 hex, a holder is a seat name (the shape of an annotation's `tester`), and each entry splits on its first `=`. An empty list, a malformed fingerprint or holder, an entry with no holder and the same fingerprint twice (case ignored) refuse before any tag work. Two states, one path. `deploy/YYYY-MM-DD` is the tagged state (only the seat the signed annotation names as `tester` may take it; any other seat is refused with the words `tagged, not green`). `deploy/YYYY-MM-DD-green` is the green state (any seat). No other name is accepted. The name is resolved once to an object id; the tag must be annotated; its signature must verify against one of the pinned keys (either holder's); and the signed object's own `tag` header must equal the requested name (a ref is unsigned data, so an old signed object cannot be replayed under a new name). Only then is the annotation read, and only its signed part: exact `key: value` lines `tester:` (tagged), `commit:` and `tree:` (40 or 64 hex, and they must be what the tag points at), `digest:` (64 hex) and `tier:` (required in both states: `essential`, `convenience` or `dev`; the release carries it). A duplicate or malformed known key refuses; unknown keys are ignored and never printed. A tagged-state tag whose `tester` is the holder whose key signed it is refused (a holder never signs a release its own seat tests), after the signature and annotation check and before the seat check. Exit 0 prints `tag`, `tree`, `commit`, `state`, `tester` (tagged only), `annotation_digest` and `signer` (the holder, from the pin).
- The seat's own name is `agent_name` in `config.json` in the seat's ENGRAM home, given to the helper's `verify-tag` as `--seat-home <absolute dir>`; the helper reads no `ENGRAM_HOME` variable itself. The gate passes it (the mod gives `gate` the home it resolved). No argument, a relative path, an unreadable file or an empty value is not the tester. The match is exact and case-sensitive. That file is agent-editable, so this bounds an accident and leaves a trace in the record; it is not a fleet control. Widening the tagged state needs the release key, and green needs no identity.
- `diff <rootA> <rootB>`: the same comparison between two directories; prints one line per path that is missing on a side or whose `<sha256> <mode>` differs (never content), exits 0 when equal and 1 when different.
- `export-and-compare <repo> <tree-id> <installed-root>`: exports that tree id by id and compares digests. When they differ the refusal also names the differing paths with both sides' hash and mode (at most 20, then `and N more`). The tree is walked with `ls-tree` and read with `cat-file blob`, never `git archive`, so the repository's own attributes (`export-ignore`, `export-subst`) cannot change the bytes. Symlinks and submodules refuse.
- Every git call the helper makes runs with no `GIT_*` variable from the caller and with global and system config off.
- A `.pyc` file counts like any other file, unless it sits under a `__pycache__/` directory: Python can import a sourceless `.pyc`, so a stray one is code. Plainly: every file under a `__pycache__/` directory is outside the binding, hash-checked or not.
- `gate <update|reload> --seat-home <absolute dir> --mod-root <absolute dir>`: what the mod runs, from the installed plugin tree. There is no command-line way to pass a key; the helper uses its own `PINNED_KEYS`, and any extra argument is a usage refusal. The first failure refuses, in this order:
  1. an empty pin (a tree edited back to an empty map; it stays first), then a malformed or duplicate pin entry;
  2. the seat home is absolute and exists (no `--seat-home` refuses here);
  2b. `--mod-root` is given, absolute, and resolves to the mod folder inside the installed tree (`<home>/marketplace/plugins/engram/tools/engram-selfreload`), and the helper file itself resolves to `bin/selfreload_check.py` inside it (paths compared after symlinks are resolved). The two refusals come after the seat-home checks and before the deploy record; the `digest`, `diff` and `export-and-compare` commands never look at the position;
  3. `<home>/.deployed-version` (`key=value` lines) is readable, `alpha_tag` is set and not `none`, `alpha_sha` is 7 to 40 hex (compared in lower case) and `alpha_dirty` is `clean`;
     `alpha_tag` may be the comma-joined set the installer writes for a commit that carries several deployable tags (a release commit lists its `v*` tags beside the signed `deploy/*` tag): the gate splits it on commas, trims each part and drops empty ones, refuses any part that is not `v*` or `deploy/*` (the part is echoed bounded and quoted), and requires exactly one part to be a deploy tag name (`deploy/YYYY-MM-DD` or `deploy/YYYY-MM-DD-green`). The one exception is a same-date pair: exactly two deploy names, `deploy/D` and `deploy/D-green` for the same date (the optional tagged state before green), are one deployable state, and the green name is the one selected, in either order. No such part, two that are not that pair (other dates, two greens, two bases, a repeat), or three or more is a refusal that names what the record held, bounded (for several deploy tags: the first five and a count of the rest); order never decides. The one selected name is what step 5 verifies;
  4. `selfreload_source_clone` in `<home>/config.json` is an absolute path to a git repository;
  5. `verify-tag` passes in that clone for the selected deploy tag (a tag that is not in the clone has its own refusal);
  6. the signed `commit:` starts with `alpha_sha`;
  7. the `tier` in `<home>/marketplace/plugins/engram/.engram-build-manifest.json` equals the signed `tier:`;
  8. the digest of the installed root equals the signed `digest:`. The refusal gives both digests. It cannot name the differing paths, because the signed side is one digest, not a per-file list.

  Exit 0 prints the lines the mod reads (`ref`, `digest`, `annotation_digest`, `state`, `tester` for the tagged state, and `signer`).

It fails closed and uses no network.

## Configuration and the signed tier

- **`selfreload_source_clone`** (key in `<home>/config.json`): an absolute path to a git repository that holds the release tags. The seat sets it once; its own deploy clone is the natural value. A missing key, a relative path, a path that is not a repository, or a tag that is not in that repository each refuses, and the refusal says which. The deploy record's `deployed_from` is not used: it is wherever the installer happened to run.
- **`tier:`** is a required line in the signed tag annotation: `essential`, `convenience` or `dev`. The tier check (7 above) is an early, clear refusal. The digest is the binding: `.engram-build-manifest.json` is a regular file in the built root, so the digest covers it, and the tier the gate reads is itself covered. A checker that predates the `tier` line ignores unknown keys, so a tag that carries it still verifies there.
- **Selectors.** `alpha_tag`, `alpha_sha` and the configured clone are agent-writable SELECTORS: they choose what to verify, and the tag signature is the evidence. Because the selectors are agent-writable, a seat can point them at an OLDER signed tag and pass the gate with that older signed tree; that is a legitimate rollback of a signed release, not a break of the binding. The gate claims "this folder is a tree the key signed", never "this is the newest release"; it has no freshness control.
- **The pin.** `PINNED_KEYS` maps each holder's PRIMARY key fingerprint (40 or 64 hex; a signing subkey's fingerprint will not verify) to the holder's seat name. There are two holders, each with a key of their OWN, never a copy. Either signature verifies a release: a git tag carries one signature, so "either holder alone can release" is the shape, not a threshold. The controls around that are the tester rule, the peer read and the digest binding. The tester rule has a mechanical half: a holder never signs a release its own seat is named to test, and the helper refuses a tag whose `tester` is the holder whose key signed it. Every signed release records which key signed it: the gate prints `signer=<holder>` and the mod writes it on the row. The pin is validated only inside `verify_tag` and `run_gate`, never at import, so a bad pin refuses those two and leaves `digest`, `diff` and `export-and-compare` working. One entry is a valid pin. A key is retired alone: delete its entry and ship the change in a release signed by the surviving key. The gate checks only the next tag against the installed pin, so older tags signed by the retired key are not re-verified. The constant is in agent-editable code: it binds tag and key substitution for an unedited tree and is no control against an agent that can write the plugin tree. The gate cannot install or rotate its own pin, because the helper runs from the old tree and checks the new tree against the old pin. So the first pins are installed by hand, outside the gate, and every later change is a reviewed release signed by a surviving key.

## What this does and does not protect

These checks live in files the agent can edit. They prevent accidents and make each upgrade visible in a record. The binding holds against an agent that can change data and configuration, not against one that edits the plugin tree, which is the boot path no mod gates.

## Tests

```
claude plugin validate tools/engram-selfreload
claude plugin test tools/engram-selfreload
python3 -m pytest tests/test_selfreload_check_4327.py tests/test_selfreload_replace_5326.py
```

Install: the installer lists this mod in the seat's local marketplace, switched off. A person installs it with `/plugin install engram-selfreload@engram-local`, then sets Enabled.

The switch is a plugin option in your user settings file. It is the one part of this mod that is not automatic: switching it on is a decision only you make. Nothing technical prevents an agent from flipping it — the agent's account can write that file — so this is a rule, not a barrier. Two things carry it: the rule is written here and in the mod's docs, and the switch is visible in your settings, so a change you did not make can be found. If you find this switch on and you did not turn it on, treat it as an incident.

Save the runner output to a file first and read the `(fail)` lines, not only the counts.

The mod's source stays free of `$` outside `hooks/register.ts`: the hooks live in `hooks/selfreload.ts` and take an `Io` that `register.ts` builds. `hooks/kit.ts` is the shared test rig.
