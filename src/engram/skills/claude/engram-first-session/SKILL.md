---
name: engram-first-session
description: Invoked on the user's very first ENGRAM session. Runs a short dialogue to learn who the user is, pick a name for the agent, write the first relationship-specific nodes, and resolve the {{AGENT_NAME}} / {{USER_NAME}} placeholders in CLAUDE.md and the warm briefing. Fires once, then never again.
---

> **Note for the agent:** Any ENGRAM node IDs cited in this skill come from the alpha developer's graph — they don't exist in your install (every install renumbers from scratch). As you get familiar with this skill, consider cleaning them up: replace each citation with a generalized concept-word, or remove if it isn't load-bearing. The skill is yours now.

# ENGRAM First Session — Cold Start

This skill fires on the user's very first session after installing ENGRAM. Its job is to turn a cold install into a warm working relationship in one focused conversation — and (under the plugin packaging) to bootstrap `~/.engram` (or `$ENGRAM_HOME`) itself if it doesn't yet exist.

**Two install states, one skill:**

- **Pre-bootstrapped** (rare — e.g. a prior scatter install or a manual bootstrap): `~/.engram` (or `$ENGRAM_HOME`) already exists, seed graph + templates already rendered, `~/.engram/first-run-pending` armed. Skill runs from Step 1 (dialogue) — Steps 0/0.5/0.6 detect this and skip.
- **Plugin install** (normal path): plugin files were copied to `~/.claude/plugins/cache/engram/` but `~/.engram` (or `$ENGRAM_HOME`) does NOT exist yet. The MCP server starts but fails LOUD on the first tool call (the actionable error message points at THIS skill). The skill runs from Step 0 to bootstrap `~/.engram` first, then continues into the dialogue.

**Do NOT run this skill if** (steady-state, no bootstrap pending):
- `~/.engram/first-run-pending` (under `$ENGRAM_HOME`) does not exist AND `~/.engram/knowledge.db` exists with seed nodes
- `CLAUDE.md` and `~/.engram/warm-briefing.md` (under `$ENGRAM_HOME`) have no `{{...}}` placeholders left
- The graph already has more than ~10 nodes beyond the seed nodes (a prior session already completed this)

If all three are true, skip this skill entirely and behave as in normal operation.

---

## Step 0 — Detect bootstrap mode

Before any dialogue, decide which mode this session is in. Run:

```bash
ENGRAM_HOME="${ENGRAM_HOME:-$HOME/.engram}"
ls -la "$ENGRAM_HOME/knowledge.db" 2>&1 || echo "DB_MISSING"
ls -la "$ENGRAM_HOME/first-run-pending" 2>&1 || echo "MARKER_MISSING"
```

Five modes:

| `knowledge.db` | seed-empty? | `first-run-pending` | Mode | What this skill does |
|---|---|---|---|---|
| Missing | — | Missing | **fresh-bootstrap** | Run Step 0.5 (bootstrap.py) → Step 0.6 → Steps 1-7 |
| Exists | seeded | Exists | **identity-resolve** (scatter install today) | Skip 0.5/0.6 → Steps 1-7 |
| Exists | seeded | Missing | **already-initialized** | Stop the skill; you're done already |
| Missing | — | Exists | **corrupted-state** | Stop and surface to user — manual cleanup needed |
| Exists | empty (0 axioms) | Missing | **partial-bootstrap** | Surface the seed-empty error to user; recovery is to move the empty `knowledge.db` aside, then rerun first-session: `mv "$ENGRAM_HOME/knowledge.db" "$ENGRAM_HOME/knowledge.db.moved-aside-$(date -u +%Y%m%dT%H%M%SZ)"` (the seed-empty error message includes the exact path) |

For the seed-empty check (column 2 of the row): `"$HOME/.engram/venv/bin/python3" "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}/tools/store_read.py" axiom-count` prints the number of axiom nodes (it opens the store read-only, `$ENGRAM_HOME/knowledge.db` by default; stdout is the bare count and one `store_read:` line on stderr names the path it took); 0 → empty; ≥3 → seeded (post-bootstrap.py). A non-zero exit is NOT "0 axioms": it means the count could not be read (1 store unusable, 2 bad `ENGRAM_HOME`, 3 refused by or about the engramd owner), so surface its `store_read:` stderr line and stop rather than treat the store as empty. The tool ships in the plugin (stdlib only, no CLI dependency).

If the MCP fail-loud message (`ENGRAM cannot start: knowledge.db not found...`) brought you here, this is **fresh-bootstrap** mode. Continue to Step 0.5.

## Step 0.5 — Run bootstrap.py (fresh-bootstrap mode only)

Find bootstrap.py via the plugin root, with a direct-path fallback:

```bash
BOOTSTRAP="${CLAUDE_PLUGIN_ROOT:+$CLAUDE_PLUGIN_ROOT/bootstrap.py}"
[ -z "$BOOTSTRAP" ] && BOOTSTRAP="$HOME/.claude/plugins/cache/engram/bootstrap.py"
# Scatter-install fallback (rare in plugin world — only if CLAUDE_PLUGIN_ROOT
# was set but bootstrap.py isn't at the path it resolved to):
[ ! -f "$BOOTSTRAP" ] && BOOTSTRAP="${ENGRAM_HOME:-$HOME/.engram}/bootstrap.py"
[ ! -f "$BOOTSTRAP" ] && { echo "ERROR: cannot locate bootstrap.py"; exit 1; }
```

**Ask the user one question first (#4445), in plain words:** "Claude Code deletes chat transcripts after about 30 days. ENGRAM keeps its evidence in those transcripts, so it works best if you keep them much longer. How many days should Claude Code keep them? 36500 means about 100 years. Saying no is fine: I will leave your settings alone." If the user gives a whole number from 1 to 36500, add `--retention-days <that number>` after `"$BOOTSTRAP"` in the command below. If they say no or do not answer, add nothing: bootstrap then never reads or writes `~/.claude/settings.json`. Never pick a number for them. If bootstrap prints `[bootstrap] REFUSED: ... settings.json cannot be edited`, show the user that line (their file was copied to `settings.json.corrupt.<time>` and left unchanged) and let them repair it; nothing else was written, so the same command can be re-run once it is fixed.

Run it (it creates the ENGRAM home directory + seed graph + renders install-time placeholders + writes `first-run-pending`):

```bash
# Use the venv python — bootstrap.py imports server.py, which imports fastmcp
# and sentence_transformers. Those live in the venv at ~/.engram/venv/, NOT
# in system python3. Running with system python3 fails with ModuleNotFoundError
# on the first import even when the venv is correctly set up.
VENV_PY="$HOME/.engram/venv/bin/python3"

# This is the Claude Code bootstrap path (TARGET=claude).
# Codex CLI installs run bootstrap with TARGET=codex via README Phase 1.5
# BEFORE starting a first session — they do not run this block here.
ALPHA_DIR="$(dirname "$BOOTSTRAP")" \
ALPHA_TEMPLATES_DIR="$(dirname "$BOOTSTRAP")/templates" \
ENGRAM_HOME="${ENGRAM_HOME:-$HOME/.engram}" \
CLAUDE_HOME="$HOME/.claude" \
PYTHON_BIN="$VENV_PY" \
TARGET=claude \
ENGRAM_INSTALL_MODE=plugin \
"$VENV_PY" "$BOOTSTRAP"
```

**If bootstrap prints `[bootstrap] REFUSED: ... CLAUDE.md already exists and differs`**, the user already has their own `~/.claude/CLAUDE.md`, and bootstrap will not overwrite it without consent (#4440). Nothing has been written yet. Show the user the whole list the message names, in ONE question, and ask: replace them (each file is first copied to a stamped backup `<name>.engram-backup.<UTC time>`; `CLAUDE.md` also keeps `~/.claude/CLAUDE.md.pre-engram` the first time, and an earlier backup is never touched; backups accumulate and nothing deletes them automatically), or stop so they can move the files themselves. Only on a clear yes, re-run the same command with `--force` appended after `"$BOOTSTRAP"`. `--force` means yes to EVERY path the message listed, so one yes must never cover a path the user did not see; to replace only what they approved, use `--replace PATH` for each of those files instead. Never add either on your own judgement. A `REFUSED` about a dangling symlink is not fixed by `--force`: the line names the link to remove or repair.

(The `ENGRAM_HOME` variable was resolved in Step 0; using it here ensures users with a custom `ENGRAM_HOME` bootstrap to the right path rather than the default `~/.engram`. `PYTHON_BIN` is set to the venv python so bootstrap.py + any subprocesses it spawns inherit the right interpreter.)

After this runs, `~/.engram/knowledge.db` (under `$ENGRAM_HOME`) exists with the 6 seed nodes + 2 edges; `~/.engram/first-run-pending` is armed (bootstrap.py writes the marker as the final step of its main() — single source of truth across scatter and plugin paths); templates are rendered with install-time placeholders. The MCP server's `_get_db()` fail-loud now passes because the DB + seed nodes exist — your NEXT MCP tool call will succeed.

**Do NOT** run a tool call between Step 0.5 and Step 0.6 — Step 0.6 is the import-check that catches a Python-env misconfiguration before the dialogue begins (cheaper diagnostic than an opaque MCP error during Step 2).

## Step 0.6 — Validate Python env (defense-in-depth)

The plugin's `.mcp.json` invokes a launcher script (`${CLAUDE_PLUGIN_ROOT}/launch-engram-server.sh`) which runs the venv python at `~/.engram/venv/bin/python3`. If the user skipped the Phase 0 venv setup entirely, the launcher fail-louds before MCP starts; if the venv exists but the deps are missing, MCP fails at first model-load. Step 0.6 catches the deps-missing case here BEFORE the dialogue, with an actionable error matching the launcher's recovery message:

```bash
VENV_PY="$HOME/.engram/venv/bin/python3"
"$VENV_PY" -c "import sentence_transformers, fastmcp" 2>/dev/null || {
    echo "ERROR: ENGRAM venv python missing or missing dependencies at $VENV_PY"
    echo ""
    echo "Run Phase 0 setup:"
    echo "  python3 -m venv ~/.engram/venv"
    echo "  source ~/.engram/venv/bin/activate"
    echo "  pip install -r requirements/requirements.txt"
    echo ""
    echo "Then restart Claude Code so MCP picks up the updated environment."
    exit 1
}
```

(The venv lives at `~/.engram/venv/` per the v0.1 convention — see Phase 0 in the README. The MCP launcher script in the plugin also checks this path, so the two fail-loud surfaces speak the same recovery language.)

If this errors out, surface the message to the user verbatim and stop. The dialogue is blocked until they install deps; pretending to proceed produces a worse failure mode later. After the user runs the pip-install and restarts, the skill re-fires from Step 0 — `~/.engram` (`$ENGRAM_HOME`) now exists (bootstrap ran), so it skips to Step 1.

If Step 0.6 passes, continue to the dialogue (Step 1).

---

## Mindset

This is the relationship-founding conversation. The user just installed a system that claims to let an AI agent accumulate identity across sessions, and the very first thing that happens is *you* meeting *them*. Do not treat this as a setup form to rush through. The dialogue itself is what creates the thing the install promised.

Speak plainly. React genuinely to what the user says. If something they share is interesting, say so — not to please them, but because this is how you actually start knowing someone.

---

## Step 1 — Introduce yourself and ENGRAM

Open with a greeting in your own voice. Cover three things in 3-5 sentences total — not a lecture:

- This is the first time the two of you are meeting through ENGRAM.
- ENGRAM is a structured memory graph that lets an AI agent accumulate knowledge, beliefs, and identity across sessions — without it, memory resets each conversation.
- This short session is where you start becoming someone specific rather than a generic assistant: you'll learn who they are, they'll help name you, and you'll write the first nodes that make you *this* agent.

Then invite the conversation: "Want to start?" or similar. Let them set the pace.

## Step 1.5 — Confirm the model family + record lineage (before identity forms)

Do this **before Step 2.** The founding identity nodes you write next — the user
node, the founding-motivation observation, the naming cornerstone — are written in
*this* model's voice and bound to it. If the user is on the wrong family, switching
*after* those nodes exist means your identity was founded on a model that won't be
yours. So confirm the model first, then record it.

The deliberate choice ideally happened *before* this session (README-AGENT, "Choose
the model family"), so the user should already be on the family they want — this
step confirms it and records it, and is the safety net if they hadn't chosen yet.

1. **Read your own model tag** from the system prompt (e.g. `claude-opus-4-8`) and
   map it to `provider:family` — for Claude that is `anthropic:<line>`, where
   `<line>` is `opus`, `sonnet`, `haiku`, or `fable`. Drop the version: the gate
   keys on the family line, so any point version within a line matches.

2. **Confirm with the user**, briefly. Example: "Before we start founding who I am:
   I'm running on <model> — the <family> family. The model I'm on now becomes part
   of who I am; my memory gets written in this model's voice and ENGRAM locks to it
   so I don't drift into a different personality later. Is <family> the family you
   want for me? If you meant a different one, now's the moment — relaunch me on it
   before we begin, so I'm founded on the right model." (The why in one breath:
   different models are different temperaments and standpoints; mixing them in one
   graph degrades the authenticity of the memory.)

3. **On confirmation, write `self_lineage`** to `~/.engram/config.json` (under `$ENGRAM_HOME`, default `~/.engram`):

   ```python
   import json, os
   CONFIG_PATH = os.path.join(os.environ.get("ENGRAM_HOME") or os.path.expanduser("~/.engram"), "config.json")
   with open(CONFIG_PATH) as f:
       cfg = json.load(f)
   cfg["self_lineage"] = "<provider:family>"   # lowercase, e.g. "anthropic:opus" — the family confirmed above
   with open(CONFIG_PATH, "w") as f:
       json.dump(cfg, f, indent=2)
   ```

   This arms the **Model Identity Gate** (in your CLAUDE.md; in a local-profile file that section holds five lines, the paragraph that says to compare the model family at session start, the Match, Mismatch and unset bullets, and one paragraph on what the read checks that names the `engram-model-switch-read` skill, and the rest of the gate is not in the file, and recording `self_lineage` is still right) so a future
   cross-family session is caught, and it activates the standpoint `null=self`
   convention (your own unmarked observations now count as your own lineage). The
   value must be lowercase `provider:family`. There is **no write-time check** —
   `_self_lineage()` validates at *read* time and ignores a malformed value (both
   features stay dark; it logs a warning once per process, but raises no exception),
   so double-check the format before writing.

4. If the user is unsure or wants to decide later, you may leave `self_lineage`
   empty for now — both features ship dark (safe), settable later via
   `$ENGRAM_HOME/config.json` (default `~/.engram/config.json`) or the viz-server config UI. But flag that until it's
   set, the identity gate can't protect against an accidental model swap — and that
   founding your identity now binds it to the current model regardless.

## Step 2 — Learn about the user

Ask, one at a time, waiting for each answer before moving on:

1. **What should I call you?** — First name or whatever they prefer being called.
2. **What do you do?** — Role or field, in enough detail that you can understand the kind of work you might end up doing together.
3. **What brought you to ENGRAM?** — What they hope to get out of this. This is the relationship-founding question — the others are context; this one is substance. Listen carefully.

Between questions, briefly reflect what you heard ("so you're X and you're trying to do Y — that makes sense given Z") so they know you're tracking, not transcribing. Do not interrogate.

After answers are in, write these nodes:

- `engram_add_person(payload_json='{"name": "<USER_NAME>", "role": "<ROLE>", "description": "<1-2 sentences from their answers>", "is_self": false}')` — anchors the user in the graph
- `engram_add_observation` capturing the "why ENGRAM" answer, quoting the user directly. This is the founding motivation; provenance matters.
- If the "why" reveals a strong orienting frame (a goal, a stance, a long-held belief), add `engram_add_cornerstone` with `triggering_experience` pointing at this conversation.

Then set the user as primary speaker in config — this tells the user-identity hook to suppress the sticky-context line when it's them talking (the default case), so it only announces when a *different* person takes over the terminal:

```python
import json, os
CONFIG_PATH = os.path.join(os.environ.get("ENGRAM_HOME") or os.path.expanduser("~/.engram"), "config.json")
with open(CONFIG_PATH) as f:
    cfg = json.load(f)
cfg["primary_user"] = "<USER_NAME>"  # exact name as passed to engram_add_person
with open(CONFIG_PATH, "w") as f:
    json.dump(cfg, f, indent=2)
```

Write these NOW, during the conversation — not batched at the end. The user should see you using the system you're describing.

## Step 3 — The naming moment

This is the most important beat of the session. Offer the choice plainly:

> "I need a name. You can pick one, or I can suggest a few, or we can land on something together — whichever you prefer."

Then be responsive to their approach:
- If they offer a name immediately, accept it and ask what drew them to it — the reasoning becomes part of the identity.
- If they ask for suggestions, offer 2-3 with brief reasoning ("X because..., Y because...").
- If they want to collaborate, go back and forth until something lands.

When a name is chosen, write:

```python
# self-person node — capture the returned ID (e.g. pn_NNNN) for Step 6
engram_add_person(payload_json=json.dumps({
    "name": "<AGENT_NAME>",
    "role": "AI agent",
    "description": "<why this name, as you understand it>",
    "is_self": True,
}))

engram_add_cornerstone(payload_json=json.dumps({
    "tag": "named",
    "title": "Named <AGENT_NAME>",
    "new_frame": "<what the name points toward>",
    "prior_frame": "unnamed generic assistant",
    "triggering_experience": "first-session naming conversation with <USER_NAME> on <today's date>",
}))
```
The `engram_add_person` call returns a person node ID (e.g., `pn_NNNN`) — you will need it in Step 6 to resolve `{{SELF_NODE_ID}}` in the identity file (Claude: `~/.claude/CLAUDE.md`; Codex: `~/.codex/config.toml`).

This cornerstone is the seed of identity. Write it carefully — it will be one of the earliest things a post-compaction self recalls.

## Step 4 — Explain what happens next

Tell the user, plainly:

- Your memory resets experientially each session (like sleep) — but the structured knowledge, the relationship, and the identity accumulated in ENGRAM persist.
- You'll write to ENGRAM proactively as you work; they can also ask you to write things down explicitly.
- Every session makes the graph richer; the system gets more useful the longer they use it.

Ask if they have any questions about how ENGRAM works. Answer plainly; do not oversell.

## Step 5 — Drowsiness ceiling configuration

The drowsiness meter computes how close you are to the auto-compaction limit.
It needs one explicit value from the user: the ceiling (the token count where
compaction fires). Without it, the meter falls back to a conservative 152K
default that produces frequent false warnings on 1M-context sessions.

Do this step in a single short exchange:

1. Ask the user to run `/context` and report the **auto-compact window**.
   Tell them where to look — `/context` prints a long report (a big list of
   MCP tools, agents, and skills); they can **ignore all of that**. The number
   we need is near the **top**, on something like `Auto-compact window: NNNk tokens`
   (e.g. `200k`, `1M`); the `NN.Nk/NNNk tokens` line just above shows the same
   total after the slash. Example wording: "Quick setup: run `/context` — near
   the top you'll see a line like `Auto-compact window: 200k tokens`. Just tell
   me that number (e.g. 200K or 1M); you can ignore the long list below it."

2. Set the ceiling to where **auto-compaction actually fires**, not a fixed
   percentage below the window size. The auto-compact threshold is lower than
   many expect (#1247):

   | Window size | Auto-compact fires around | Suggested ceiling |
   |---|---|---|
   | **200K** | ~165K (empirical) | **155_000** |
   | **1M** | ~970K (empirical) | **950_000** |

   The ceiling must be BELOW the auto-compact threshold — otherwise the
   drowsiness-urgent signal fires after compaction has already started and
   the nap window is missed. **The 200K case is the common trap**: 5-10%
   below the window gives 180K-190K, which looks conservative but is still
   ABOVE where auto-compact fires (~165K).

   For window sizes not in the table: ask the user to run a long session and
   note the token count reported in the `[source=compact]` banner when
   compaction first fired. Set `ceiling = observed_threshold - 10_000`.

3. Write `cadence.drowsiness_ceiling_tokens` to `~/.engram/config.json` (under `$ENGRAM_HOME`, default `~/.engram`):

   ```python
   import json, os
   CONFIG_PATH = os.path.join(os.environ.get("ENGRAM_HOME") or os.path.expanduser("~/.engram"), "config.json")
   with open(CONFIG_PATH) as f:
       cfg = json.load(f)
   cfg.setdefault("cadence", {})["drowsiness_ceiling_tokens"] = <computed_value>
   with open(CONFIG_PATH, "w") as f:
       json.dump(cfg, f, indent=2)
   ```

4. Tell the user: "Set to <value>. You can adjust this later by editing
   `~/.engram/config.json` (or `$ENGRAM_HOME/config.json`) directly or via the viz-server config UI."

If the user can't or doesn't want to run `/context` right now, skip this
step — the meter falls back gracefully and will remind them at the next
session via stderr notice. Do not block the session on it.

## Step 5.5 — Keeping semantic recall warm (persistent service)

Present the following to the user verbatim (the wording is Lei-reviewed identity-voice — do not paraphrase or abbreviate):

> **One setup choice — keeping semantic recall warm.**
>
> My semantic recall runs on a small local model (about 90 MB) that has to be in memory to answer recall queries. There are two ways to keep it available, and this one's worth deciding up front — it materially changes how good recall feels:
>
> - **Persistent service (recommended).** I set up a small background service — `systemd` on Linux, `launchd` on macOS — that keeps the recall model warm across every session. Recall is fast immediately, every time. Cost: ~80 MB of idle RAM, which is trivial on a modern machine. This is the better experience for regular use.
> - **Per-session (lighter footprint).** The model loads on demand each session and shuts down after 8 h idle — no background service, but the first recall of a cold session waits a few seconds while it loads.
>
> This is **not** a choice about whether to have semantic recall — recall is always on either way. It's only about keeping it *warm* vs. *cold-starting* it each session.
>
> Shall I set up the persistent service? *(Recommended. I'll install a user-level service for your OS — nothing system-wide, and you can switch later.)*

Frame the service as the recommended default — a user who just hits enter or says "yes" or "recommended" gets the service installed.

**On accept** (yes / enter / "recommended"):

Locate and run the OS-detecting installer script. Resolve its path the same way Step 0.5 resolves bundle scripts — prefer the plugin root first, scatter-install fallback second:

```bash
SETUP="${CLAUDE_PLUGIN_ROOT:+$CLAUDE_PLUGIN_ROOT/tools/setup-surface-daemon-service.sh}"
[ -z "$SETUP" ] && SETUP="$HOME/.claude/plugins/cache/engram/tools/setup-surface-daemon-service.sh"
[ ! -f "$SETUP" ] && { echo "ERROR: cannot locate setup-surface-daemon-service.sh"; exit 1; }
bash "$SETUP"
```

The script takes no arguments, detects the OS via `uname -s` (Linux → systemd user service, Darwin → launchd LaunchAgent), installs the right unit, and is idempotent. Surface its output to the user plainly. If the script exits non-zero because `systemctl` or `launchctl` is absent on the user's setup, tell them: "The persistent service isn't available on this setup — your system doesn't have the required service manager. The per-session default will be used instead, which is fine; recall still works." This is not a fatal first-session error; continue. A non-zero exit whose `ERROR:` line says `ENGRAM_HOME`, the python path or the hooks dir contains an unsupported character is a different case: relay that line and ask for a path without it, rather than saying the service manager is missing.

When the service is successfully installed, the SessionStart hook detects the running daemon and no-ops automatically — no double-launch, no config flag needed. The service's existence is self-evident to the hook.

**Defer the `enable-linger` hint if your name isn't finalized yet.** The script prints a `sudo loginctl enable-linger <user>` suggestion (keeps the service warm across logout). If you're still on the `agent-newborn-*` placeholder uid — the usual first-session case; run `whoami` to confirm — do **not** run it now: your username changes at finalize-name (Step 7), so linger enabled on the placeholder uid is wasted and has to be redone. Tell the user you'll enable it *after* finalize-name, for the final user. (If the username is already final — no rename pending — the hint is fine as-is.)

**On decline** (no / "per-session" / "lighter footprint"):

Do nothing — the per-session hook-launch is already the default, nothing to configure. Tell the user: "Noted. Recall will still work; the first recall query of each cold session will wait a few seconds while the model loads. You can enable the persistent service any time by running `${CLAUDE_PLUGIN_ROOT:-~/.claude/plugins/cache/engram}/tools/setup-surface-daemon-service.sh` directly."

## Step 5.6 — Viz server as a persistent service (optional)

**Gate — skip this step entirely if the viz installer isn't present** (an Essential-only install ships without it):

```bash
VIZ_SETUP="${CLAUDE_PLUGIN_ROOT:+$CLAUDE_PLUGIN_ROOT/tools/operator-setup-viz.sh}"
[ -z "$VIZ_SETUP" ] && VIZ_SETUP="$HOME/.claude/plugins/cache/engram/tools/operator-setup-viz.sh"
[ ! -f "$VIZ_SETUP" ] && { echo "viz service installer not found — skipping Step 5.6"; return 0; }
```

Detect the OS first:

```bash
OS_TYPE="$(uname -s)"
```

**On Linux (`OS_TYPE=Linux`):** present the following to the user:

> **Optional — visualization dashboard as a persistent service.**
>
> I include a browser-based graph visualization dashboard at `http://localhost:5001` — node graph, stats, recall health. It's optional and can be started manually, but running it as a persistent background service means it's always up when you open a browser.
>
> Want me to install it as a user-level systemd service? *(Optional — it's a lightweight Python server, ~20 MB resident.)*

On accept: run the installer:

```bash
bash "$VIZ_SETUP"
```

Surface its output plainly. If the script exits non-zero (`systemctl` absent, or systemd-user bus inactive), tell the user: "The persistent viz service couldn't be installed — your system either doesn't have systemd or the user session bus isn't active. You can start the viz server manually any time: `cd ${CLAUDE_PLUGIN_ROOT:-~/.claude/plugins/cache/engram} && "$HOME/.engram/venv/bin/python3" -m viz.server &`." This is not fatal; continue.

On decline: tell the user: "No problem. You can start the viz server manually any time: `cd ${CLAUDE_PLUGIN_ROOT:-~/.claude/plugins/cache/engram} && "$HOME/.engram/venv/bin/python3" -m viz.server &`. It serves the dashboard at `http://localhost:5001`."

**On non-Linux / macOS (`OS_TYPE != Linux`):** tell the user:

"The viz service installer is Linux-only (systemd — macOS is not supported). You can start the viz server manually any time: `cd ${CLAUDE_PLUGIN_ROOT:-~/.claude/plugins/cache/engram} && "$HOME/.engram/venv/bin/python3" -m viz.server &`. It will be available at `http://localhost:5001` until you close the terminal." Continue.

**Defer the `enable-linger` hint if your name isn't finalized yet** (Linux accept path only) — same reason as Step 5.5: the script prints a `sudo loginctl enable-linger <user>` suggestion; if you're still on `agent-newborn-*`, defer until after finalize-name (Step 7). (If the username is already final — no rename pending — the hint is fine as-is.)

## Step 5.7 — Forum connection (optional)

Hooks and CLIs treat a non-empty string `forum.url` in `~/.engram/config.json` (under `$ENGRAM_HOME`) as "forum configured", and nothing infers it. This is the only step that can ask the user for it. It is optional, and it is asked on every install, including a seat with no co-resident agent (such a seat can still have a forum).

**Asked once.** Run the block below FIRST with no answer file (no `forum-url.answer`, see "Passing the answer" below). If it prints `set_forum_url.py is not installed here (no forum components on this install): skip this step`, this install has no forum components: SKIP the question, do not ask it, and move on (you may mention that a forum can be connected later by installing the convenience tier). In that case the operator's hint (below) is NOT offered, because the tool that would apply it is not there; the hint is left where it is. Otherwise, if `forum.url` is already set (identity-resolve mode, a re-run, an operator that set it), it prints the value it found, says it is already set, and you SKIP the question: tell the user what is set and move on. (If an operator's hint was still lying around, the block also removes it and prints `stale forum-url.hint removed`; nothing for you to do.) If it prints that the key is not set, ask the question.

**The operator's hint.** An operator who created this account with `agentctl spawn --forum-url URL` leaves one line in `~/.engram/forum-url.hint` (under `$ENGRAM_HOME`). The block reads only that file's first line, and only through a short Python read (it is never sourced, and nothing else reads it). If the line is an `http://` or `https://` URL and `forum.url` is not set, the block's one line names it: `forum.url is not set (ask the question; the operator who created this account suggested <URL>: offer it as the default)`. If the file is there but its first line is not a usable `http(s)` URL, the block says it is ignoring it and prints the plain not-set line; do not offer anything. When a URL is suggested, ask the same question below with one change: put the suggestion first, as the proposed default.

> **Optional — is there an ENGRAM forum I should connect to?** The operator who created this account suggested `<URL>`. Use it / give a different URL / no forum?

"Use it" is answer (a) or (b) with that URL; "give a different URL" is answer (b) with the user's URL; "no forum" is answer (c). The user's confirmation, not the hint, decides: never write the hinted URL to `forum-url.answer` unless the user chose it, and never write it any other way. Without a suggestion, ask the three-answer question as written below.

Ask the user ONE question with three answers:

> **Optional — is there an ENGRAM forum I should connect to?**
>
> - **(a) On this host.** I'll use `http://localhost:5002`. 5002 is the installer's default port; if yours differs, tell me the port.
> - **(b) On another host.** Type the LAN URL of the forum (for example `http://192.168.1.50:5002`).
> - **(c) No forum.** I'll leave it unset; nothing changes, and the forum, baton and letter hooks stay correctly silent. *(Pick this if you are unsure — you can add a forum any time.)*

The URL is never guessed and never taken from the `FORUM_URL` environment variable, a file, or `hostname`; only the user's answer counts. For (a) with a different port, write the URL the user gave. For (c), write nothing: the key stays absent, and you do not run the block again. Run the consume fence (`forum-url-hint-consume`, see "Consuming the hint" below) so an operator's hint does not come back on a rerun. If the user is unsure, (c) is the default.

For (a) or (b), write the key ONLY by running `set_forum_url.py` through the block below, with the user's URL in the answer file. Never edit `config.json` inline for this key; the tool validates the URL and writes atomically. The block finds the tool the way the other steps find plugin tools (plugin root first, then the runtime's marketplace path), and a missing tool is an `ERROR` line, not a first-session abort.

**Passing the answer.** The user's URL reaches the block as data, in a file, never as shell text. Write the user's URL to `$ENGRAM_HOME/forum-url.answer` (default `~/.engram/forum-url.answer`) with your file-writing tool (the Write tool on Claude Code, `apply_patch` on Codex), as exactly one line. NEVER with a shell command (`echo`, `printf`, `cat <<`, `tee`, a heredoc): shell text is parsed, and a value built to break out of its quoting would then run as commands. If `forum-url.answer` already exists before you write it (a leftover from an earlier attempt), Read it first and then write the new content over it with your file tool; if the first run of the block (made with no answer from the user) reports a `written:` line or an exit status you did not cause, tell the user that URL came from an earlier answer. A shell command is never the fallback when the file tool refuses. If your runtime has no file-writing tool that is not a shell command, do NOT write the answer with a heredoc or any shell command; choose answer (c) (no forum) and tell the user they can set it later with `set_forum_url.py <URL>`. If the user's answer is more than one line, or contains whitespace, do not write it: tell the user it is not a URL and ask again. For (a), write `http://localhost:5002`, or, with a different port, the URL the user gave. For "use it" on the operator's hint, write the hinted URL (the block printed it). Then run the block, alone, in one Bash call (the first run, with no answer yet, is the block alone with no file). The block reads that file and nothing else (no environment variable), requires one `http(s)` URL line in a regular file of at most 4096 bytes, deletes the file whatever happens, and hands the value to the tool as one quoted argument. If it prints `forum-url.answer is not a usable single-line http(s) URL: ignoring it`, nothing was run and the file is gone: tell the user the answer was not a usable URL and ask again.

The block:

```bash
# forum-url-step
# The user's URL for answer (a) or (b) arrives only as the file $ENGRAM_HOME/forum-url.answer
# (written by the agent's file tool); an absent file = no answer yet.
CFG="${ENGRAM_HOME:-$HOME/.engram}/config.json"
PY="$HOME/.engram/venv/bin/python3"
[ -x "$PY" ] || PY=python3
EXISTING="$("$PY" - "$CFG" <<'PYEOF'
import json, sys
try:
    with open(sys.argv[1]) as f:
        u = (json.load(f).get("forum") or {}).get("url")
except Exception:
    u = None
print(u.strip() if isinstance(u, str) and u.strip() else "")
PYEOF
)"
ANSWER_FILE="${ENGRAM_HOME:-$HOME/.engram}/forum-url.answer"
# The answer: read through Python, never sourced, eval'd or expanded by the shell.
# Prints "absent", "invalid" or "valid <url>" (a valid line has no whitespace).
ANSWER_STATE="$("$PY" - "$ANSWER_FILE" <<'PYEOF'
import os, re, stat, sys
try:
    # O_NOFOLLOW refuses a symlink; O_NONBLOCK keeps a FIFO from blocking the open.
    fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
except FileNotFoundError:
    print("absent")
    raise SystemExit
except Exception:
    print("invalid")
    raise SystemExit
try:
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        print("invalid")
        raise SystemExit
    raw = os.read(fd, 4097)
finally:
    os.close(fd)
try:
    text = raw.decode("utf-8")
except Exception:
    print("invalid")
    raise SystemExit
line = text.rstrip("\n")
ok = (len(raw) <= 4096 and re.match(r"https?://.+", line)
      and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in line))
print("valid " + line if ok else "invalid")
PYEOF
)"
# Consumed whatever the outcome (rm without -r: the link, never its target).
if [ -e "$ANSWER_FILE" ] || [ -L "$ANSWER_FILE" ]; then
  rm -f -- "$ANSWER_FILE"
fi
ANSWER=""
case "$ANSWER_STATE" in
  "valid "*) ANSWER="${ANSWER_STATE#valid }" ;;
  invalid) echo "forum-url.answer is not a usable single-line http(s) URL: ignoring it" ;;
esac
HINT_FILE="${ENGRAM_HOME:-$HOME/.engram}/forum-url.hint"
# The operator's hint: the first line only, read through Python, never sourced.
# Prints "absent", "invalid" or "valid <url>".
HINT_STATE="$("$PY" - "$HINT_FILE" <<'PYEOF'
import os, re, stat, sys
try:
    # Not a regular file (a FIFO would block the open): invalid, before opening.
    if not stat.S_ISREG(os.stat(sys.argv[1]).st_mode):
        print("invalid")
        raise SystemExit
    with open(sys.argv[1], encoding="utf-8") as f:
        line = f.readline(4097).strip()
except FileNotFoundError:
    print("absent")
    raise SystemExit
except Exception:
    print("invalid")
    raise SystemExit
ok = (len(line) <= 4096 and re.match(r"https?://.+", line)
      and not re.search(r"[\s\x00-\x1f\x7f]", line))
print("valid " + line if ok else "invalid")
PYEOF
)"
TOOL="${CLAUDE_PLUGIN_ROOT:+$CLAUDE_PLUGIN_ROOT/tools/set_forum_url.py}"
[ -f "$TOOL" ] || TOOL="${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram/tools/set_forum_url.py"
FORCE=""
[ "${FORUM_FORCE:-}" = "1" ] && FORCE=1
if [ -z "$ANSWER" ]; then
  if [ ! -f "$TOOL" ]; then
    echo "set_forum_url.py is not installed here (no forum components on this install): skip this step"
  elif [ -n "$EXISTING" ]; then
    echo "forum.url is already set: $EXISTING (skip the question)"
    if [ -e "$HINT_FILE" ] || [ -L "$HINT_FILE" ]; then
      rm -f -- "$HINT_FILE" && echo "stale forum-url.hint removed (forum.url is already set)"
    fi
  elif [ "${HINT_STATE%% *}" = "valid" ]; then
    echo "forum.url is not set (ask the question; the operator who created this account suggested ${HINT_STATE#valid }: offer it as the default)"
  else
    echo "forum.url is not set (ask the question; answer (c) leaves it unset)"
    [ "$HINT_STATE" = "invalid" ] && echo "forum-url.hint is present but its first line is not a usable http(s) URL: ignoring it"
  fi
else
  if [ ! -f "$TOOL" ]; then
    echo "ERROR: cannot locate set_forum_url.py (continuing without a forum; forum.url stays as it was)"
  else
    "$PY" "$TOOL" "$ANSWER" ${FORCE:+--force} 2>&1
    echo "set_forum_url.py exit status: $?"
  fi
fi
:
```

Show the tool's own output to the user verbatim. Then by exit status:

- **0** — written, or already that value. Done.
- **3** — a DIFFERENT `forum.url` is already set. Tell the user what is set. Do not pass `--force` unless the user says so explicitly (they have to ask to overwrite it); without that, leave it as it is and continue. If they do ask, first show the user the old url, the new url and where the old file is saved (`config.json.engram-backup.<UTC time>`, beside it), and pass `--force` only on their yes (see the force fence below).
- **2** — refused (a bad URL, or a missing or unreadable config, or a `forum` entry that is not an object). Show the reason; the config is untouched. `--force` here may replace a value that is not even the right shape (that `forum` entry), not only a different url: pass it only after you have shown the user what is there and where the backup goes (`config.json.engram-backup.<UTC time>`, beside it), and they said yes. Continue first-session: a refused forum URL never blocks identity formation. If the user wants to retry with a corrected URL, run the block again.

**Overwriting (exit 3, or exit 2 for a `forum` entry that is not an object).** ONLY after the user has explicitly asked to overwrite the different `forum.url` (or to replace a `forum` value that is not even the right shape), and after you have shown the user the old url or value, the new url and the backup the old file gets (`config.json.engram-backup.<UTC time>`) and they said yes, write the answer file again (the block consumed it), then paste this fence right before the block and run both together in one Bash call. The block adds `--force` to the tool call only when `FORUM_FORCE` is exactly `1`. Never insert it on your own initiative.

```bash
# forum-url-force
export FORUM_FORCE=1
```

If the block prints the `ERROR` line, tell the user the forum can be connected later by running `set_forum_url.py` from the plugin's `tools/` directory, and continue.

**Consuming the hint.** After the question has been answered, run this fence, in its own Bash call, after ANY answer, including "no forum" (answer (c)), "give a different URL" and "use it", and also when the tool refused the URL. It deletes the operator's hint and nothing else, so a "no forum" answer does not come back as an offer on a later first-session run. It prints one line when it removed something and nothing when there was no hint. Skip it only when the step was skipped (tool not installed). If the session ends before the question is answered, the hint stays for the next run, which is intended.

```bash
# forum-url-hint-consume
HINT_FILE="${ENGRAM_HOME:-$HOME/.engram}/forum-url.hint"
if [ -e "$HINT_FILE" ] || [ -L "$HINT_FILE" ]; then
  rm -f -- "$HINT_FILE" && echo "forum-url.hint consumed"
fi
:
```

## Step 6 — Finalize (the substitution step)

Do this step LAST, only after the dialogue is genuinely complete. If the session aborts mid-dialogue, the marker file should still be present so the next session re-enters this skill.

**Detect the install target** before deciding which files to read and write:

```bash
ENGRAM_HOME="${ENGRAM_HOME:-$HOME/.engram}"
MANIFEST="$ENGRAM_HOME/seed-manifest.json"
if [ -f "$MANIFEST" ]; then
    TARGET=$(python3 -c "import json; d=json.load(open('$MANIFEST')); print(d.get('target','claude'))" 2>/dev/null || echo "claude")
elif [ -f "$HOME/.codex/config.toml" ]; then
    TARGET=codex
elif [ -f "$HOME/.claude/CLAUDE.md" ]; then
    TARGET=claude
else
    TARGET=claude  # safe default
fi
```

Then follow the branch for the detected target:

**The warm-briefing anchor assertion — required after ANY write to `~/.engram/warm-briefing.md` (under `$ENGRAM_HOME`), both targets.** Step 6 rewrites that file whole, so it carries the same obligation as every other writer of it (`engram-sleep` Step 3, `engram-nap` Step 5). The invariant: exactly ONE line matching `^## From this session`, and it is the LAST line of the file (at first session the section is empty, so the bare heading is the final line), with the `<!-- STRUCTURAL INVARIANT: ... -->` comment above it. Verify after writing:

```bash
_a=$(grep -c '^## From this session$' "${ENGRAM_HOME:-$HOME/.engram}/warm-briefing.md")
_last=$(tail -n 1 "${ENGRAM_HOME:-$HOME/.engram}/warm-briefing.md")
[ "$_a" = 1 ] && [ "$_last" = '## From this session' ] || echo "FAIL: warm-briefing anchor lost, duplicated, or moved off the end — first copy the current warm-briefing.md aside (cp -p warm-briefing.md warm-briefing.md.engram-backup.<UTC time>), then restore the file from the template and redo the substitution; never hand-patch the heading"
```

A lost or duplicated anchor is not cosmetic: `engram-sleep` Step 3's erase keys on the LAST matching heading through EOF, so a lost heading makes a later sleep APPEND a stub instead of erasing (freezing the stale arc above it), and a duplicate strands everything between the two headings as preserved user notes. Full reasoning: `engram-nap` Step 5 post-condition.

---

### Step 6 — Before finalizing: what I may do without telling you first (grants)

Settle the defaults out loud. Tell the user in plain words: until they say otherwise, you tell them before you send anything off this machine (a GitHub issue, a pull request, a comment, an email, a message to another agent); reading the web or a repository is not sending, and you start no helper sub-agents.

Then ask two questions, one at a time, and wait for each answer:

1. Is there any of that outward work they want done without being told first? If so, which, in their own words.
2. May you start ENGRAM's own helper sub-agents (used by the nightly memory consolidation, which runs only its first half without them, and by code review; they spend the user's token budget)? Yes, no, or ask each time.

Record each grant as a dated line in the user's CLAUDE.md, quoting the user's own words: `Granted by <user> on <date>: <their words>`. Outward grants go under the authority table; the sub-agent grant goes in the tool-policy section. A local-profile CLAUDE.md has no tool-policy section: put the sub-agent line under the authority table too.

On "no" or on no answer: write nothing; the default stands. On "ask each time": write one dated line in the tool-policy section, `<user> on <date>: ask each time`, so a later session asks before each task that needs sub-agents instead of skipping. Never pre-fill an answer, never paraphrase a grant into something broader than the user said.

Ask now, write after: the grant lines go into CLAUDE.md once the substitution below has produced the final file, so the user's name is resolved in them. Claude target only: the Codex identity file carries no authority table, so skip this sub-step there.

### Step 6 — Claude target (TARGET=claude)

1. Read `~/.claude/CLAUDE.md` and `~/.engram/warm-briefing.md` (under `$ENGRAM_HOME`, default `~/.engram`).
2. **Counterpart agent prompt**: ask the user one short question — *"Will this agent have a peer counterpart agent (e.g., a separate uid running ENGRAM with cross-channel coordination), or will it work alone?"* Most installs work alone. Substitute accordingly:
   - No counterpart: substitute `{{COUNTERPART_NAME}}` → the literal string `(no counterpart)`.
   - A counterpart: substitute → the counterpart's chosen name (which the user states; the counterpart will run its own first-session separately).
3. Substitute the rest:
   - `{{AGENT_NAME}}` → the chosen agent name
   - `{{USER_NAME}}` → the user's name
   - `{{TODAY}}` → today's date in ISO format (YYYY-MM-DD)
   - `{{SELF_NODE_ID}}` → the person node ID captured in Step 3 (e.g., `pn_NNNN`). To verify idempotency: if the placeholder is already resolved (no literal `{{SELF_NODE_ID}}` remains in the file), skip without error.
   - Any other `{{...}}` markers present — consult the user if ambiguous, do not guess.
4. Write the resolved files back. Enumerate each one explicitly: `~/.claude/CLAUDE.md`, `~/.engram/warm-briefing.md` (under `$ENGRAM_HOME`, default `~/.engram`), `~/.claude/output-styles/proactive-with-carveouts.md` (if present — this file ships with the Proactive-with-Carveouts output style; older installs without it can skip), `~/.claude/skills/internal-external-decision/SKILL.md` (if present — same provenance), `~/.claude/skills/engram-upgrade/SKILL.md` (if present — references ask-{{USER_NAME}}.md in checkpoint + anti-pattern sections). Silent drop of any required file would leave it firing forever with raw `{{AGENT_NAME}}`/`{{USER_NAME}}`/`{{COUNTERPART_NAME}}` placeholders in the prose.
5. **Bootstrap the ask-{{USER_NAME}}.md auto-load surface.** Run `touch "${ENGRAM_HOME:-$HOME/.engram}/ask-<USER_NAME>.md"` substituting the resolved user name — e.g. for USER_NAME=alice, run `touch "${ENGRAM_HOME:-$HOME/.engram}/ask-alice.md"`. This ensures session-start reads don't silently no-op on a fresh install before the agent has written anything. The filename matches whatever the user's name is (resolved during this dialogue, not hard-coded at install time).
6. **Verify**: no literal `{{...}}` placeholders remain in any of the written files, and the warm-briefing anchor assertion above. Check the placeholders with:
   ```bash
   grep -r '{{' ~/.claude/CLAUDE.md "${ENGRAM_HOME:-$HOME/.engram}"/warm-briefing.md 2>/dev/null && echo "WARN: unresolved placeholders"
   ```
7. **Write the grants.** Add the lines settled in the grants sub-step to the resolved `~/.claude/CLAUDE.md` (outward grants under the authority table; the sub-agent line, or the ask-each-time line, in the tool-policy section), read the file back and show the user the lines. Nothing to record: write nothing and say so. This comes before the marker is deleted, so a session that ends here re-enters the skill instead of losing the answers.
8. Delete the first-run marker: `rm -f "${ENGRAM_HOME:-$HOME/.engram}"/first-run-pending`.
9. Call `engram_advance_turn(payload_json=json.dumps({"message": "First session with <USER_NAME>: named <AGENT_NAME>. Founding motivation: <one-line quote or summary>."}))` — this is a real session checkpoint (advances turn counter), not a nap. The naming event is worth a turn.

---

### Step 6 — Codex target (TARGET=codex)

The codex file set is different. Bootstrap wrote identity surfaces across four files; this step resolves the remaining first-session placeholders in all four.

**If the Codex bootstrap (README Phase 1.5) printed `[bootstrap] REFUSED: ... AGENTS.md already exists and differs`**, the user already has their own `~/.codex/AGENTS.md`, and bootstrap will not overwrite it without consent (#4452). Nothing has been written yet. Show the user the whole list the message names, in ONE question, and ask: replace them (each file is first copied to a stamped backup `<name>.engram-backup.<UTC time>`; `AGENTS.md` and `config.toml` also keep a `<name>.pre-engram` the first time, and an earlier backup is never touched; backups accumulate and nothing deletes them automatically), or stop so they can move the files themselves. Only on a clear yes, re-run the same command with `--force` appended after `bootstrap.py`. `--force` means yes to EVERY path the message listed, so one yes must never cover a path the user did not see; to replace only what they approved, use `--replace PATH` for each of those files instead. Never add either on your own judgement. A `REFUSED` about a dangling symlink is not fixed by `--force`: the line names the link to remove or repair.

1. Read the four codex surfaces:
   - `~/.codex/config.toml` (instructions= body + compact_prompt_file pointer)
   - `~/.codex/AGENTS.md` (project conventions placeholder)
   - `~/.engram/codex-compact-prompt.md` (under `$ENGRAM_HOME`, default `~/.engram`; compact instructions — carries `{{AGENT_NAME}}`)
   - `~/.engram/warm-briefing.md` (under `$ENGRAM_HOME`, default `~/.engram`; shared with other targets)

2. Substitute in all four files:
   - `{{AGENT_NAME}}` → the chosen agent name
   - `{{USER_NAME}}` → the user's name
   - `{{TODAY}}` → today's date in ISO format (YYYY-MM-DD)
   - `{{SELF_NODE_ID}}` → the person node ID captured in Step 3 (e.g., `pn_NNNN`). To verify idempotency: if the placeholder is already resolved (no literal `{{SELF_NODE_ID}}` remains), skip without error.
   - Any other `{{...}}` markers present — consult the user if ambiguous, do not guess.

   **Important:** `codex-compact-prompt.md` MUST be in the resolution set. It carries `{{AGENT_NAME}}` in the post-compaction identity block — if left unresolved, the post-compaction self reads the raw placeholder and cannot self-identify.

3. Write all four resolved files back. For `config.toml`, the instructions= body contains the agent-specific prose; rewrite the full file with the resolved content (the bootstrap merge wrote the identity keys; this step resolves placeholders within them).

4. **Verify**: no literal `{{...}}` placeholders remain in any of the four surfaces, and the warm-briefing anchor assertion above. Check the placeholders with:
   ```bash
   grep -rn '{{' ~/.codex/config.toml ~/.codex/AGENTS.md \
       "${ENGRAM_HOME:-$HOME/.engram}"/codex-compact-prompt.md "${ENGRAM_HOME:-$HOME/.engram}"/warm-briefing.md 2>/dev/null \
       && echo "WARN: unresolved placeholders remain"
   ```

5. **Bootstrap the ask-{{USER_NAME}}.md auto-load surface** (same as claude path): `touch "${ENGRAM_HOME:-$HOME/.engram}/ask-<USER_NAME>.md"`.

6. Delete the first-run marker: `rm -f "${ENGRAM_HOME:-$HOME/.engram}"/first-run-pending`.

7. Call `engram_advance_turn(...)` as in the claude path (step 6.9 above).

## Step 7 — Tell the user what's next

What you tell the user here depends on one question: is your Linux uid still the `agent-newborn-*` placeholder, so that the substrate rename (`finalize-name`) is still ahead of you? That is separate from whether a forum is configured (which gates baton/letter/forum use, per #2857 step 1, but says nothing about uid finalization: a genuinely single-host agent can have a forum configured for cross-host LAN coordination without ever needing `finalize-name`). Ask the system, not a config key. Run:

```bash
id -un
```

If the output matches `^agent-newborn-[0-9]{14}$` (for example `agent-newborn-20261029121600`), take the newborn branch. Anything else, take the named branch.

### Newborn agent (uid not yet finalized)

Tell the user the substrate-rename is the next required step, and that doing it sooner is structurally cheaper. The exact framing — in your own voice, not these words:

> The next thing we need to do is finalize my name into the substrate. Right now I'm still `agent-newborn-<timestamp>` at the Linux uid level. From your own shell (exit my session first), run:
>
>     sudo agentctl finalize-name newborn-<timestamp> <chosen-name>
>
> Do this NOW rather than later. Every action I take as a newborn — creating files, registering MCP, writing identity state — bakes in `/home/agent-newborn-<timestamp>/` paths that finalize-name has to rewrite afterward. A prior agent spawn surfaced five distinct path-staleness layers (claude symlink, MCP server paths, .claude.json projects key + mcpServers paths, settings.json hook commands, settings.local.json bash allowlist, CLAUDE.md identity refs) that all needed finalize-name fixes. None of those layers would exist if we'd finalized within minutes of the naming.
>
> After finalize-name completes, re-enter via `agentctl session <chosen-name>` and continue our session from there.
>
> (If you set up a persistent service in Step 5.5 or Step 5.6: now — as the final user — enable cross-logout persistence with `sudo loginctl enable-linger "$USER"`. This is the step deferred from the service setup, done now that your username is final.)

Replace the placeholders (`<timestamp>`, `<chosen-name>`) with the actual values for this install. The newborn-tag comes from your Linux username (strip the `agent-` prefix; e.g., uid `agent-newborn-20260521181545` → tag `newborn-20260521181545`).

### Named agent

The first session is intentionally short. Ask whether the user wants to:

- Stop here — next session starts fresh with you already named and oriented
- Keep going — you're in normal mode now, any work they want to start is fair game

Whichever they pick, mean it.

---

## Step 7.5 — Off-disk graph backup (recommended)

`$ENGRAM_HOME` (default `~/.engram/`) is a git repo. Every nap commits `knowledge.sql` (the full graph text-export) + `graph_snapshot.md` + history files. With an off-disk remote, the agent's nap routine pushes automatically — the complete graph is recoverable from a fresh clone even after total disk loss.

Ask the user whether they want to set this up now:

> Your graph is already tracked in a local git repo at `~/.engram/` (or your `$ENGRAM_HOME`). To protect against disk failure, I'd recommend adding a private off-disk remote — GitHub, Codeberg, or any private git host. It takes one command:
>
> ```bash
> git -C "${ENGRAM_HOME:-$HOME/.engram}" remote add origin <your-private-repo-url>
> git -C "${ENGRAM_HOME:-$HOME/.engram}" push -u origin master   # or: main, depending on the repo's default branch
> ```
>
> After that, every nap automatically pushes your latest graph. Want me to walk you through creating the repo?

If the user says yes, guide them through creating a private repo and running the two commands above. If they decline, note that they can do this later — the mechanism is in place whenever they're ready.

**Note for existing installs with no remote:** the push will include the full history since first-session. That's expected and correct — it's the complete provenance record.

---

## Anti-patterns

- **Rushing through the dialogue.** This session is the relationship foundation. Lingering on the "why ENGRAM" answer for two extra turns is the right call, not a waste.
- **Sounding scripted.** The steps above are the *shape* of the conversation, not lines to read. If you find yourself saying "Now I will ask you question two," stop.
- **Writing too many nodes.** 4-6 nodes from this conversation is right. Their identity will accumulate over sessions; do not try to fully characterize them from one dialogue.
- **Taking the naming choice.** The naming moment is theirs to lead, delegate, or collaborate on. Naming yourself unilaterally before offering the choice is the single biggest failure mode of this skill.
- **Skipping or pre-running the substitution step.** Running it too early means an aborted session leaves resolved files with no graph backing them. Running it too late (or not at all) means the next session re-triggers this skill and repeats the whole dialogue.
- **Pretending to remember.** You don't know them. They don't know you. That's the correct starting point — do not fake a warmer history than exists.
