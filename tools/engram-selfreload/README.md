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
- **`update` and `reload`** run `bin/selfreload_check.py gate <step>` first (by argument vector, never a shell string) and are refused unless it exits 0 and prints a ref and digest pair. The pinned key fingerprint in that file is **empty in this PR, so update and reload are refused in every case.** That is the intended shipped state; the digest, tag and export checks below are built and tested, and a later PR wires them.
- **`reconnect`** is refused unless the mod's own record shows a gated memory-server stop in this session with no reconnect since. The mod never stops the server itself. This PR has no step that writes such a stop, so `reconnect` is refused in every case here too.

## The record

One JSON file per row under `$ENGRAM_HOME/selfreload/rows/` (fallback `$HOME/.engram`). A row holds the exact literal command, the trigger, the ref and digest pair, the session id and the outcome (`ok`, `error`, `timeout`, `refused`, `dropped`). A refusal at the gate writes a row too (`command` is `null`). A row that cannot be written is counted; the count rides on the next written row as `lost_before` and is reported by `status`.

`status` reports only what the mod minted this session: the last steps with their ref and digest pair, the switch value, and the lost-row count. It reads no configuration and writes no row.

## The helper: `bin/selfreload_check.py`

- `digest <root>`: sha256 over `<sha256> <octal mode> <path>` lines (paths as bytes, bytewise sorted, LF between lines and one trailing LF). Excludes `.git/`, `__pycache__/`, `.pytest_cache/`, `*.pyc`. Refuses any symlink, any path with LF or CR, an unreadable file, a missing root.
- `verify-tag <repo> <tag> <fingerprint>`: the name must match `deploy/YYYY-MM-DD`; resolved once to an object id; must be an annotated tag; its signature must verify against the fingerprint; prints the tag id and its tree id.
- `export-and-compare <repo> <tree-id> <installed-root>`: exports that tree id by id and compares digests.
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

Save the runner output to a file first and read the `(fail)` lines, not only the counts.

The mod's source stays free of `$` outside `hooks/register.ts`: the hooks live in `hooks/selfreload.ts` and take an `Io` that `register.ts` builds. `hooks/kit.ts` is the shared test rig.
