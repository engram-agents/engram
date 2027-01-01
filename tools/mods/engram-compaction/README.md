# engram-compaction (part of #3640)

Agent-decided compaction at the nap boundary. Default ON once the mod is installed (Lei, 2026-10-18, after the one-day trial on #3640); `enabled: false` turns it off.

The last step of the nap skill runs `tools/compact-request.py`, which leaves three files under
`$ENGRAM_HOME/compact/` (`context.md`, `context.sha256`, and `request.json` last). With this mod
switched on, the end of the next answered turn consumes the request once and compacts, and the
compaction carries the assembled context (focus list, history arc, warm-briefing arc, loop marker fields).
Nothing starts a turn after a compaction ends, so the tool refuses a request when no wake is declared (a loop marker, or both `--wake-armed-at` and `--wake-for`); the nap skill arms a one-shot wake first. This interim stays until the mod submits its own continuation (part of #4426).

- `userConfig.enabled` (default true): false registers nothing.
- The mods API has no file delete, so a consumed request (and the in-flight token) is overwritten with
  `{"consumed": true, "request_id": ...}`; a tombstone reads as absent.
- A tombstone also says why it was written, in a `verdict` field (one line, at most 200 characters). The
  `inflight` file holds the compact call's outcome: `compacted` (the call returned without a skip; it does NOT say the
  nap context landed, since the engine's own summary stands when a guard fails), `vetoed: <skip text>` or
  `refused: <first 160 characters of the error>` (the engine's error text, which can wrap the real reason). `request.json` holds the reason when nothing was attempted:
  `dropped: stale or malformed request` or `not attempted: could not write the in-flight token`. A request
  that was consumed normally keeps the plain two-field tombstone; read its outcome from `inflight`. If the
  request cannot even be marked consumed there is no tombstone to write, and that exit is only logged.
  Guards ignore the field: a tombstone is still absent.
- The context message goes BESIDE the engine's own messages by default; `COMPACT_SHAPE` in
  `hooks/compaction.ts` is the one constant that flips it to REPLACE.
- Only a `plugin`-triggered compaction with a fresh (60 s) matching token is answered; `manual` and `auto`
  pass through untouched. Any failed guard is `next(e)`: the engine's own summary applies.

## The continuation (part of #4426)

After a seat's own compaction ends nothing starts a turn, so the seat would idle until something external arrives.
The mod therefore carries the continuation itself: once the in-flight verdict is written, it makes ONE
`$.prompt.submit` (origin `plugin`) with a fixed sentence:

    engram-compaction continuation: the compaction you asked for ended (outcome: <OUTCOME>). Read the warm briefing and the newest history file, then resume the work in the focus list.

`<OUTCOME>` is one of four literals and nothing else is interpolated (no skip text, no error text, no id, no path):
`compacted` (the call answered without a skip), `vetoed` (it answered with a skip), `refused` (it threw), `not attempted`
(the request was consumed but the in-flight token could not be written). Each text has no `loop-wake` marker, no `<` or `>`,
and is under 300 characters.

- **When.** Once per consumed request, only AFTER the in-flight tombstone (the verdict) is written, never before.
- **When NOT.** No submit when the request could not be marked consumed (the request stays live for the next answered
  turn, exactly as before). No submit for a stale or malformed request: a request older than 30 minutes means the seat has
  long moved on and kept taking turns, so nothing is waiting for a wake and a prompt injected at an unrelated later turn
  end would interrupt work; a malformed request cannot be trusted to mean anything. No submit on any other early return
  (turn not an answer, aborted, a sub-agent's turn, no data directory, no request, already consumed, another session's
  request), and none when the mod is switched off.
- **Failure containment.** The submit is fire and handle, as in the self-reload mod. A submit that throws, rejects, or is
  dropped by a hook above (it resolves with a `drop` field) never changes the turn's result and never throws; it is logged
  as one line (`engram-compaction: the continuation could not be submitted: ...`, cut to one line by the same cap as a verdict).
- **The prefix.** The text begins with `engram-compaction continuation:`. The ENGRAM prompt-time hooks decide whether a
  prompt is a person's by `promptSource` when present, else by a prefix list; a plugin-origin prompt carries neither, so
  both hooks (`engram-time-bar-hook.py`, `engram-deference-detector-prompt.py`) list this prefix as non-human. The need for
  the prefix was measured once (one run, harness 2.1.328, the real time-bar hook, a loop marker): the stamp moved 7 seconds
  after the typed prompt with the older hook list, and stayed with the new list.

Decisions, with their reasons:

- The continuation is submitted whatever the loop state. The request records `loop`, but a loop marker can sit with a dead
  heartbeat (the hang class this exists for); one short extra turn per compaction costs little, and compactions are rare.
- A turn budget of 3, as in the self-reload mod: at most 3 mod-started continuations in a row. The nap skill's last
  step (`src/engram/skills/claude/engram-nap/SKILL.md`, Step 9) runs the request tool, and a Stop-hook backstop
  (`src/engram/hooks/claude/engram-nap-compact-backstop-stop.py`) runs it when that step was skipped, so a compaction,
  continuation, nap, request cycle could otherwise close with no person in it. A prompt whose origin kind is `composer` or `bridge` resets the count to 0 (a `prompt.submit`
  hook); the mod's own continuation and every other origin do not. A vetoed or refused verdict, and a submit a hook
  above dropped, each count as a continuation.
  - **At the cap the request is DENIED and not run.** The request is consumed, the in-flight token is written, and then
    the mod does NOT call compact: the in-flight verdict reads `not attempted: continuation budget reached`, one log line
    says the budget was reached and the compaction was not run, nothing is submitted, and the counter does not change (a
    denied request is not a continuation). Why: a compaction with no continuation, on a seat with no other wake path,
    leaves an emptied context and nothing to start a turn, which is worse than not compacting. The harness's documented
    behaviour is to compact by itself at its own ceiling (not exercised here), so a denied request is not expected to strand anybody. The next request after a person's prompt compacts and
    submits again.
  - **Exception: a recorded wake still ahead lets the compaction run at the cap, with no continuation.** `compact-request.py`
    writes one more key into `request.json`, `wake_for`, a full UTC timestamp (`YYYY-MM-DDTHH:MM:00Z`) derived from the
    two wake flags (its date comes from the clock, not from the caller). At the cap, a request whose `wake_for` is a
    string, parses, is strictly after now and at most `MAX_WAKE_AHEAD_MS` (2 hours) ahead is COMPACTED as usual with ONE
    difference: nothing is submitted, so the counter does not move; the seat's own wake starts the next turn. One log line
    says the budget was reached and the recorded wake lets the compaction run with no continuation. Any other request at the
    cap (no wake, a wake already past or equal to now, a malformed string, a number, `null`, or one more than 2 hours
    ahead) is denied exactly as above. Below the cap the field changes nothing: one continuation, whatever it says.
    Why: a looping seat has its own timer, and refusing there throws away the context the nap assembled (the project
    lead's own record showed a looping seat compacting itself eight times in under five hours, three of them inside one
    stretch with no person's prompt; a measurement the project lead posted in the ruling comment on issue 4426, read
    from one session's record, not re-measured here). Why the bound: a nap's one-shot wake is minutes ahead and a heartbeat is at most
    about an hour, so a stale or far-future value cannot keep the cap off. A loop marker alone is NOT a wake
    (the request's `loop` field is not read for this); the wake must be recorded in `wake_for`.
  - **`wake_for` is a claim in a file the seat can write**, so this exception is an accident backstop, not a control: a
    seat (or anything that can write `request.json`) can state a wake that nothing has armed, and the mod does not check
    that one exists. Under a loop marker the nap skill writes it as a FORECAST (Step 9 runs before the loop's last-action
    re-arm), so a seat that then skips the arm still leaves a request that claims a wake. The two-hour bound defeats a
    stale value, not a writer: a writer can state a wake one minute ahead every time. If the turn overruns `wake_for`,
    the wake is already past when the mod reads it and the cap refuses: the safe direction needs no discipline.
  - **At the cap, `MAX_CHAIN` bounds continuations, not compactions.** A request with a wake still ahead compacts and
    leaves the count where it is, so a seat that arms a wake every nap can compact every nap indefinitely with the count
    pinned at the cap. Each one is individually safe (a wake is armed), but the 3 no longer bounds the whole cycle for
    those seats.
  - **The counter is a backstop, said plainly.** It is held in memory in the closure of `register`, so a mod restart or a
    plugin reload resets it to 0. It is incremented where the submit is made, never at request time. It bounds
    continuations per external input (a person's prompt resets it), NOT continuations in total, and must not be read as a
    global bound. It is an accident backstop for this mod's own request cycle, NOT a control against a hostile plugin,
    because `$.prompt.submit` is open to any plugin.
  - **The seat shape this protects** is a seat with NO other wake path. A looping seat keeps its own timer and marker
    across a compaction and does not depend on this continuation.
- The submit passes one object with the key `text` only, never `asUser`: the harness has no permission field on it, so the
  turn cannot carry wider authority than the session's current mode, and the text is never presented as a person's words.
  The outcome comes from the mod's own code (a four-literal union, looked up in a total table), after the request was
  validated; nothing in the text comes from any file's content.
- The origin is `plugin`, and the engine sets it. Under `claude plugin test` (harness 2.1.347; two seats, one run each,
  the mutation printed before the run) a caller-supplied `origin` was overwritten, so a mod cannot claim a composer
  origin to reset its own budget; and a submit with `asUser: true` reached the hook beneath with `asUser` inside the
  `origin` the engine built. The A1 cell reads that origin and goes red on that mutation. This pins that the flag would
  be VISIBLE to a hook; whether `asUser: true` is honoured (the turn then runs as a person's turn) was not measured.
  Nothing here stamps the continuation as a person: the prefix keeps the prompt-time hooks from reading it as one.
  `tests/test_compaction_continuation_prefix_4426.py` reads the prefix out of `hooks/compaction.ts` and checks it against both hooks' lists.

Future step: the nap and sleep skills, `compact-request.py` and the backstop hook still carry the interim wake gate; a
follow-up change removes it once a seat has run this mod.

## Bounds

- The prefix protects THIS mod's message only. A second plugin's submit reaches the prompt-time hooks with no
  `promptSource` and would stamp as a person's activity; this is a harness property, which is why the prefix is a
  per-mod discipline.
- The no-`loop-wake` guarantee covers OUR message only (the tool scrubs the context it writes). Under BESIDE the
  engine's own messages are passed through exactly as the engine made them; this mod never edits the engine's summary.
- A request that was written but not consumed (its turn was aborted, or the mod was off) stays live for up to 30 minutes in the
  same session. A declined ask-first step runs `compact-request.py --clear`, which removes it when it exits 0 (exit 4 names the file it could not remove); only a nap that never reaches Step 9 leaves it live.
- There is one request per `ENGRAM_HOME`. Every run of `compact-request.py` removes any older `request.json` first, whatever `--session` says, and `--clear` ignores `--session`. With a shared `ENGRAM_HOME`, one seat's run can remove another seat's pending request. Harmless: the next nap writes it again.
- The continuation was measured on harness 2.1.328, n=1 per verdict (a compaction that really ran, interactive; a refused
  compaction, headless). The `vetoed` verdict is covered by a unit cell only. The cells do not exercise the loop gate.
- The permission mode of the turn the submit starts is not measured. The harness type file shows the submit args carry no
  permission field, so the turn should run in the session's current mode; one run from a seat in a restrictive mode
  would settle it.
- A one-shot session cron that came due while the compaction was running was held, not lost: its prompt reached the model 17 ms after the compact_boundary, before the mod's own continuation (one run; interactive harness 2.1.347; a probe copy of the mod that held the compaction about 45 seconds on purpose, so the window was far longer than a real compaction; a one-shot cron, not a ScheduleWakeup heartbeat, which was not measured).
- Consume-once rests on parse-failure-as-absent plus the write-before-compact ordering, NOT on write atomicity
  (`$.fs.write` gives none): the tombstone is a full overwrite, and no prefix of it is valid JSON.

## Tests

```
claude plugin validate tools/mods/engram-compaction
claude plugin test tools/mods/engram-compaction
python3 -m pytest tests/test_compaction_mod_3640.py tests/test_compact_request_3640.py
```

Save the runner output to a file first and read the `(fail)` lines, not only the counts.

Plugin-test limits: the harness does not stamp `trigger` on a compaction a plugin starts itself, so the
cells pass `trigger` through the test's own call (the live value is covered only by the probe nap); a
`next(e)` needs a non-empty transcript, so cells supply one; test files take static imports only and
share no module state with the loaded plugin.
