# ENGRAM internal state

This file is generated from `src/engram/engram_state_list.py` by `engram_state.py --readme`.
Do not edit it by hand.

Six registered hooks use the state module. At session start the main mind's transcript record is written and then
cleanup runs. The in-turn recall hook keeps the memory of each mind (`in-turn-recall`) there. That hook
and the prompt hook keep the ids of the nodes that each mind was shown (`shown`). Both write that mind's
transcript record first. The deference detector's two hooks keep the note of each main mind
(`deference-detected`) there; its Stop hook writes the transcript record first. The seat stamp's hook
keeps the seat's sign of life (`seat-stamp`). Those five states and the note of cleanup's looks (`cleanup-seen`)
are the only ones under `state/`; no other state has moved (engram 5368).

## The question

> Is this for the whole seat, or for one mind?

- **Seat**: every session and helper of this agent should see the value.
- **Mind**: it describes one context window: one main session or one helper.

A test for a hard case: if a second session started now, should it see this value?

## Layout

```
<data dir>/state/                              0700
  minds/<session id>/main/<name>.json|.jsonl
  minds/<session id>/helper-<agent id>/<name>.json|.jsonl
  seat/<name>.json|.jsonl
```

Files are 0600. Existing seat files stay where they are: they are listed here, not moved.

## The two kinds of echo

A **session echo** is a fresh session with its own session id: a main mind. A **sub-agent echo**
carries its parent's session id and its own agent id in hook calls: a helper mind, in its helper
folder. The memory server sees neither the agent id nor any other sign of a helper.

## Limits

- Cleanup removes the whole folder of a quiet session. It runs at each session start of a main
  session. A helper's fire starts none, and no transcript record is written for a helper.
- A folder is not removed when it is first found due. It is noted, and removed by the start that finds it
  due and unchanged on the 7th of 7 later dates (UTC): one start adds at most one, and a date counts
  once. A new name, time or size in the folder, or a new time or size of its transcript, starts the
  count over. On a seat that is used once a week, the removal comes about seven weeks after the first look.
- Limit: a clock that is far ahead on all eight dates with a look. The folder of a session that was used
  recently can go.
- Limit: a clock that is wrong at some of the eight looks, ahead or behind, and right at one or more.
  The folder still needs its 14 or 90 quiet days by the right clock, but the wait after them can shrink to
  nothing: a date counted by a wrong clock stays counted once the right clock is past it.
- Limit: a clock that was behind when a session was last used, and is right afterwards. The files look older
  by that much, so up to that much of the 14 or 90 quiet days is skipped. When it skips them all, only the
  wait for 7 later dates is left.
- Limit: a session that is resumed only after eight dates on which it was found due has lost its folder.
  The same holds for a session that is left open and idle for so long, because only a start renews the
  folder. Its next start writes a new record. Dates count also when only automatic starts ran, on a
  computer that stays on.
- Each start of a main session that names a usable transcript path writes the record again. That makes the
  folder young, also when the session is resumed after a long pause. If the record is not written,
  because the write fails or a cleanup holds the folder for longer than the hook's wait, the folder
  stays as old as it was.
- A folder is due after 14 quiet days when every leaf has a `transcript-path` record of a transcript that
  is there and unchanged as long. It is due after 90 quiet days when a leaf has a transcript that is gone,
  no record or a corrupt one, and every other leaf's transcript is unchanged for 14 days. A folder with
  no leaf counts as one with no record.
- It stays with no time limit for a bad or unknown name, a link in place of a folder, something that is
  not a file, another owner, a read error, an unreadable record, a transcript that cannot be checked or
  a time newer than the clock. The starting session's own folder always stays.
- A run starts at a random place among the session folders. No number of runs is sure to reach a given
  folder.
- Cleanup takes the exclusive lock on a session folder before it can know that the folder is young, so
  a live session gets `busy` if at that moment it writes a state, or reads one with `starts_from` for
  the first time, which saves a copy.
- One run stops before the next folder once it has looked at 5000 entries. A folder it did not reach
  gets no count in that run, and its count is left standing. So with more folders than one run reaches, a
  right start in between does not always help against wrong dates. A folder with more entries than the
  list and the helper cap allow is kept.
- The note holds at most 5000 entries; a due folder above that stays until there is room. When the note
  is missing or corrupt, every folder has its first look again. When it cannot be locked or read, that
  start removes nothing.
- The memory server cannot tell a helper, or a sub-agent echo, from its parent, so state it writes
  is kept apart per session only.
- This is a known limit for the echo work, not settled for it: before any echo design relies on
  server-written state being per mind, it is reopened.
- A helper gets no "already in my context" filter, because its compaction is not signalled, so its
  `on_compact: clear` states never clear.

## A missing state

*A state may live in a session folder only if a missing one is safe for an old session with a long
transcript: at most something is repeated, never a wrong decision, and never a warning that stays
silent.* Each mind state under `state/` says what is lost when the folder goes, and what its reader does
when it is missing.

## The list

Shape: `json` is one value, replaced whole; `rows` is lines added at the end. For a state that is
not under `state/`, the file may use another format; its description says so.

### Mind state

#### `transcript-path`

The path of one mind's transcript, as {"path": "<absolute path>"}. Cleanup stats it, never opens it, to see whether the mind is still in use. Written at session start for the main mind, by a recall hook before it writes the recall memory or the shown record of a mind, main or helper, and by the deference Stop hook before it writes its note.

- Where: `state/`
- Written by: `hooks/claude/engram-state-start-hook.py`, `hooks/claude/engram-lesson-tripwire-hook.py`, `hooks/claude/_hooklib.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes
- Limit: 65536 bytes; on compaction: keep; when corrupt: set_aside
- Lost when the folder goes: Nothing that the next start of the session, or the next recall of the mind, does not write again.
- When missing: Cleanup keeps the folder for 90 quiet days and not 14.

#### `in-turn-recall`

What the in-turn recall hook showed one mind lately, as {"last_fire_ts": <time>, "terms": [[<time>, [<term>, ...]], ...], "ids": [[<time>, <node id>], ...]}: the newest 10 term sets and 30 ids. Each write drops entries older than 14 days or later than now.

- Where: `state/`
- Written by: `hooks/claude/engram-lesson-tripwire-hook.py`
- Shape: `json`; grows: trimmed; can hold words from the work: yes
- Limit: 65536 bytes; on compaction: keep; when corrupt: set_aside
- Lost when the folder goes: The search terms and node ids that this mind was shown lately.
- When missing: The hook starts with an empty memory, so a hint this mind already had can be shown once more.
- Without a transcript record: What is lost with such a folder is one repeated hint.

#### `shown`

Ids of the nodes that recall showed one mind, one row for each hook fire that showed some: {"ts", "route", "compaction_count", "ids"}. The main agent counts the rows of its current context window, a helper every row of its own. A helper that is a fork starts with its parent's whole conversation, so it can be shown again some hints that it has. A helper that compacts loses its early hints and they stay dropped for the rest of its life. A known gap, #5418: the in-context check does not ask who made a node, so one that a helper made is dropped for the main agent, which never saw it. That check counts every pin as in context, also one that the start text cut.

- Where: `state/`
- Written by: `hooks/claude/_hooklib.py`
- Shape: `rows`; grows: trimmed; can hold words from the work: yes
- Limit: 262144 bytes; on compaction: keep; when corrupt: set_aside
- Lost when the folder goes: The ids of the nodes that this mind was shown.
- When missing: Nothing counts as shown, so a hint this mind already had can be shown once more.
- Without a transcript record: What is lost with such a folder is repeated hints.

#### `recall-route-ledger`

What each recall route ranked and showed, one file per route and session, written while the recall probe is on. The in-context check reads the shown ids back, each mind from its own rows only: a helper's row carries its agent_id.

- Where: `probe/mods-recall/<session id>/routes/<route>.jsonl`
- Written by: `hooks/claude/_hooklib.py`
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `feeling-nudge-active`

A pending request to tag the next feeling report with its source. Any mind can spend it today. The memory server writes it, so it cannot tell a helper from its parent: it is per session at best. The source for after a compaction is never armed.

- Where: `feeling-nudge-active.json`
- Written by: `engram_core.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `prompt-counter`

A count of prompts. All sessions add to one number. Nothing resets prompts_since_compaction, although its name says so.

- Where: `prompt-counter.json`
- Written by: `hooks/claude/engram-surface-hook.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `last-compact-at`

When the last compaction happened and for which transcript. One slot for every session.

- Where: `last-compact-at.json`
- Written by: `hooks/claude/engram-postcompact-hook.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `write-nudge-last-fire`

How far the write nudge has read one transcript. One slot for every session.

- Where: `.write-nudge-last-fire.json`
- Written by: `hooks/claude/engram-stop-hook.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `loop-arm-nudge-last-fire`

How far the loop-arm nudge has read one transcript. One slot for every session.

- Where: `.loop-arm-nudge-last-fire.json`
- Written by: `hooks/claude/engram-loop-arm-stop-hook.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `quiet-wake-counter`

A count of quiet loop wakes and the transcript it belongs to. The last writer wins today.

- Where: `.quiet-wake-counter.json`
- Written by: `hooks/claude/engram-loop-arm-stop-hook.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `deference-detected`

A finding of the deference detector, waiting for the next prompt of the same main session. A session with no usable session id, or with no state module, still uses the old file deference-detected.json in the data directory, which names no session. A session that has its own place deletes an old file unshown, unless the loop is another session's. A helper has no such note.

- Where: `state/`
- Written by: `hooks/claude/engram-deference-detector-stop.py`, `hooks/claude/engram-deference-detector-prompt.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes
- Limit: 65536 bytes; on compaction: keep; when corrupt: set_aside
- Lost when the folder goes: A finding that no prompt has shown yet.
- When missing: The prompt hook shows nothing and makes no folder, so at most one hint is lost.

#### `deference-detected-shared`

The old file of `deference-detected`. It names no session, so another session without a place of its own can be shown it. Used only by a session with no usable session id or with no state module. A session with its own place never shows it.

- Where: `deference-detected.json`
- Written by: `hooks/claude/engram-deference-detector-stop.py`, `hooks/claude/engram-deference-detector-prompt.py (removes it)`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `current_user`

Who is speaking in a session. Any session start deletes it.

- Where: `current_user.json`
- Written by: `hooks/claude/engram-user-identity-hook.py`, `hooks/claude/engram-session-start-hook.py (removes it)`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `last-user-msg`

When the last message from a person arrived. Shared by every session.

- Where: `last-user-msg.json`
- Written by: `hooks/claude/engram-time-bar-hook.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `compact-request`

A request to compact one session. One slot: a second session's request deletes the first.

- Where: `compact/request.json`
- Written by: `tools/compact-request.py`, `tools/mods/engram-compaction`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `compact-context`

The text a requested compaction carries. Markdown, not JSON. One slot for every session.

- Where: `compact/context.md`
- Written by: `tools/compact-request.py`
- Shape: `json`; grows: can grow; can hold words from the work: yes

#### `compact-context-sha256`

The hash of the compaction text. Plain text, not JSON.

- Where: `compact/context.sha256`
- Written by: `tools/compact-request.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `compact-inflight`

A marker that a compaction request is being carried out.

- Where: `compact/inflight`
- Written by: `tools/mods/engram-compaction`, `tools/compact-request.py (removes it)`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `last-checkpoint`

The verdict of the latest nap or sleep checkpoint. One slot: a second session replaces it.

- Where: `compact/last-checkpoint.json`
- Written by: `engram_lifecycle.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `backstop-last`

The outcome of the latest backstop compaction request. One slot for every session.

- Where: `compact/backstop-last.json`
- Written by: `hooks/claude/engram-nap-compact-backstop-stop.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `backstop-surfaced`

Which backstop outcome was already shown to the agent. One slot for every session.

- Where: `compact/backstop-surfaced.json`
- Written by: `hooks/claude/engram-surface-hook.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `mcp-tools-ready`

The process id of a memory server that finished starting. One slot: the last server to start wins.

- Where: `mcp-tools-ready.json`
- Written by: `server.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `loop-scratch`

The notes of the loop that is running. A plain text file. One file for every session today, so two loops at once would mix their notes. The loop skills move it to reports/ or delete it at the end.

- Where: `loop-scratch.md`
- Written by: `the engram-curiosity-loop, engram-deep-research, engram-meta-loop and engram-school-day skills`
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `session-marker`

Facts about one session, such as its transcript path. The session start hook removes old ones.

- Where: `sessions/<session id>.json`
- Written by: `hooks/claude/engram-session-start-hook.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `piece-c`

A part of the session start text, kept aside for one session. Plain text, not JSON.

- Where: `sessions/<session id>-piece-c.txt`
- Written by: `hooks/claude/engram-session-start-hook.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `supervisor-liveness`

What the monitor supervisor check last saw in one session. A bad id falls back to one shared name.

- Where: `.supervisor-liveness-<session id>.json`
- Written by: `hooks/claude/engram-supervisor-liveness-stop.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `same-batch-seen`

Message ids the same-batch check has judged, one file per session.

- Where: `same-batch-shadow/seen-<hash>.txt`
- Written by: `hooks/claude/_same_batch_shadow.py`
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `same-batch-pos`

How far the same-batch check has read, one file per session and transcript.

- Where: `same-batch-shadow/pos-<hash>.json`
- Written by: `hooks/claude/_same_batch_shadow.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `same-batch-skips`

One line each time the same-batch check put a pass off.

- Where: `same-batch-shadow/skips-<hash>.txt`
- Written by: `hooks/claude/_same_batch_shadow.py`
- Shape: `rows`; grows: can grow; can hold words from the work: no

#### `session-log-events`

Log events of one session. Hooks and the memory server write them. The server cannot tell a helper from its parent, so its events are filed with the parent's.

- Where: `logs/sessions/<session id>.l<level>.jsonl`
- Written by: `engram_log_emitter.py`
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `loop-mode`

The loop marker. It names its owner session (`owner_session`). The drowsiness banner, the deference Stop hook, the loop-arm Stop hook and compact-request treat a session that is certainly not the owner as not in a loop, and the session-start and loop-wake lines tell it so. The deference prompt hook shows a session's own note only when the loop is not certainly another session's. No owner check: that hook's question whether a text is the stored loop prompt, its show of the old file on the path of a session without its own place, loop_prompt.py, and the status derivation (forum.py and the forum prompt hook), which asks whether the seat is in a loop. The engram-loop skill creates it with `tools/loop_marker_set.py start`.

- Where: `loop-mode.json`
- Written by: `the engram-loop skill`, `tools/loop_marker_set.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `write-reminder`

Dead: the prompt hook reads it on every prompt, and no writer of a new one was found in the repository.

- Where: `write-reminder.json`
- Written by: `hooks/claude/engram-surface-hook.py (rewrites one that exists; no creator found)`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `toolcall-repair-pending`

Dead: the prompt hook reads it and no writer was found in the repository.

- Where: `toolcall-repair-pending.json`
- Written by: no writer found
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `cornerstone-anchor-state`

Dead: only a path constant exists. Nothing reads or writes it.

- Where: `cornerstone-anchor-state.json`
- Written by: no writer found
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `unblock-runs`

The premise ids of a focused unblock, one set for each session, inside one file. The key is the session id the memory server has, so a helper shares its parent's set: it is per session at best. An expired set is dropped after seven days.

- Where: `unblock-runs.json`
- Written by: `engramd_owner.py`
- Shape: `json`; grows: trimmed; can hold words from the work: yes

### Seat state

#### `cleanup-seen`

What cleanup noted of the session folders it found due, as {"seen": {<session id>: [<clock at the first look>, <mark of what was seen>, <dates counted since>, <last counted UTC date>]}}. A folder goes when it has been found due and unchanged on 7 later dates. Missing or corrupt, every folder has its first look again.

- Where: `state/`
- Written by: `hooks/claude/engram-state-start-hook.py`
- Shape: `json`; grows: can grow; can hold words from the work: no
- Limit: 1048576 bytes; on compaction: keep; when corrupt: set_aside

#### `seat-stamp`

When the seat's own session last finished a turn or got a tool result, with what it declared (its state, cadence and return time), its session id and the kind of its last failure. Read it with `engram_seat_stamp.py`, which believes nothing it cannot check, and not with `read` here. It does not watch a seat overnight that is woken from outside (`cadence.morning_wake`); a missed wake shows at the waker, or at the morning roll when the waker is a person.

- Where: `state/`
- Written by: `hooks/claude/engram-seat-stamp-hook.py`
- Shape: `json`; grows: fixed; can hold words from the work: no
- Limit: 4096 bytes; on compaction: keep; when corrupt: set_aside

#### `deference-cooldown-at`

When a person last typed, to quiet the deference detector. A plain text time, not JSON. Shared by every session.

- Where: `deference-cooldown-at.txt`
- Written by: `hooks/claude/engram-deference-detector-prompt.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `principle-trigger-state`

Holds both kinds and will be split: learned strength and enactments are seat state, the cooldown of a principle is mind state.

- Where: `principle-trigger-state.json`
- Written by: `hooks/claude/engram-surface-hook.py`, `hooks/claude/engram-utility-credit-mention-stop.py`, `engram_core.py`
- Shape: `json`; grows: can grow; can hold words from the work: yes

#### `surface-ledger`

Holds both kinds and will be split: the list of what each session was shown is mind state, the person-moment cooldown list is seat state.

- Where: `surface-ledger.json`
- Written by: `hooks/claude/engram-surface-hook.py`, `engram_query.py`
- Shape: `json`; grows: trimmed; can hold words from the work: yes

#### `forum-surfaced-cursor`

Up to where new forum posts were shown. A plain text value. Any session's prompt hook moves it today.

- Where: `forum-surfaced-cursor.txt`
- Written by: `hooks/claude/engram-forum-prompt-hook.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `inter-agent-surfaced-cursor`

Up to where new letters were shown. A plain text value. Any session's prompt hook moves it today.

- Where: `inter-agent-surfaced-cursor.txt`
- Written by: `hooks/claude/engram-inter-agent-prompt-hook.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `error_patterns`

No writer was found in the repository. It may be meant to be written by hand. The prompt hook reads it.

- Where: `error_patterns.json`
- Written by: no writer found
- Shape: `json`; grows: can grow; can hold words from the work: yes

#### `knowledge-sql`

The text dump of the graph, for version control. SQL text, not JSON.

- Where: `knowledge.sql`
- Written by: `engram_backup.py`, `engram_snapshot_worker.py`
- Shape: `json`; grows: can grow; can hold words from the work: yes

#### `graph_snapshot`

A readable summary of the graph. Markdown, not JSON.

- Where: `graph_snapshot.md`
- Written by: `engram_snapshot_worker.py`
- Shape: `json`; grows: can grow; can hold words from the work: yes

#### `session_log`

The log of checkpoints. Markdown entries added at the end.

- Where: `session_log.md`
- Written by: `engram_lifecycle.py`
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `warm-briefing`

The note a new session reads first. Markdown, not JSON. Setup creates it and the agent edits it by hand.

- Where: `warm-briefing.md`
- Written by: `bootstrap.py`, `the agent`
- Shape: `json`; grows: can grow; can hold words from the work: yes

#### `ask-files`

Queues of questions for people, one file each. Markdown, not JSON. No writer was found in the shipped code: the agent writes them by hand.

- Where: `ask-<name>.md`
- Written by: `the agent`
- Shape: `json`; grows: can grow; can hold words from the work: yes

#### `config`

The settings of the seat.

- Where: `config.json`
- Written by: `bootstrap.py`, `engram_core.py`
- Shape: `json`; grows: can grow; can hold words from the work: yes

#### `boot-env`

Environment settings for starting the agent. Shell text, not JSON. No writer was found in the shipped code: a person writes it.

- Where: `boot-env`
- Written by: no writer found
- Shape: `json`; grows: can grow; can hold words from the work: yes

#### `seed-manifest`

What setup seeded into the graph.

- Where: `seed-manifest.json`
- Written by: `bootstrap.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `deployed-version`

Which build is installed. Lines of text, not JSON.

- Where: `.deployed-version`
- Written by: `tools/install-local-marketplace.sh`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `engramd-pid`

The process id of the owner process. Plain text.

- Where: `engramd.pid`
- Written by: `engramd_owner.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `recall-daemon-pid`

The process id of the recall daemon. Plain text.

- Where: `recall-daemon.pid`
- Written by: `hooks/claude/engram-surface-daemon.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `monitor-supervisor-pid`

The process id of the monitor supervisor. Plain text.

- Where: `.monitor-supervisor.pid`
- Written by: `tools/monitor-supervisor.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `monitor-supervisor-status`

The latest status of the monitor supervisor.

- Where: `.monitor-supervisor-status.json`
- Written by: `tools/monitor-supervisor.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `backup-queue`

Backup jobs waiting and done.

- Where: `db-backup/.pending/queue.jsonl`
- Written by: `engram_snapshot_worker.py`
- Shape: `rows`; grows: trimmed; can hold words from the work: yes

#### `backup-last-seq`

The highest sequence number the backup queue has given out. A plain text number.

- Where: `db-backup/.pending/last-seq`
- Written by: `engram_snapshot_worker.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `backup-discard-request`

A request, made by hand, to discard one set-aside backup job. The backup worker acts on it and removes it.

- Where: `db-backup/.pending/discard-<turn>-<seq>.request`
- Written by: `tools/snapshot_set_aside.py`, `engram_snapshot_worker.py (removes it)`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `presence-mode`

A set presence mode that overrides the derived one.

- Where: `presence-mode.json`
- Written by: `tools/presence.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `last-user-activity`

When a person was last active at this seat. A plain text number.

- Where: `last-user-activity`
- Written by: `hooks/claude/engram-time-bar-hook.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `last-sleep-success`

When the last sleep finished. It is the one seat file among the per-session files.

- Where: `sessions/last-sleep-success.json`
- Written by: `tools/write_sleep_marker.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `sleep-lock`

Which session runs the automatic sleep of one night. The file is empty; its age says whether that run is still going. One file for each day, and no old day is removed.

- Where: `sleep-locks/<day>.lock`
- Written by: `the agent, told to by hooks/claude/engram-session-start-hook.py`
- Shape: `json`; grows: can grow; can hold words from the work: no

#### `dream-lottery`

The state of the draw for dream topics.

- Where: `dream-lottery.json`
- Written by: `tools/dream_lottery.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `dream-lottery-history`

One line for each draw of dream topics.

- Where: `dream-lottery-history.jsonl`
- Written by: `tools/dream_lottery.py`
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `forum-read-cursor`

Dead: a forum read position that nothing reads. The forum tool can still set it.

- Where: `forum-read-cursor.txt`
- Written by: `tools/forum.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `inter-agent-read-cursor`

Up to where letters were read. A plain text value.

- Where: `inter-agent-read-cursor.txt`
- Written by: `tools/ia.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `forum-updates-cursor`

The position of the forum updates monitor. Plain text, one file per forum address.

- Where: `.forum-updates-cursor.<checksum>`
- Written by: `tools/forum-updates-monitor.sh`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `forum-mention-seen`

The mentions the forum mention monitor has seen. Plain text, one file per forum address.

- Where: `.forum-mention-seen.<checksum>`
- Written by: `tools/forum-mention-monitor.sh`
- Shape: `json`; grows: can grow; can hold words from the work: yes

#### `forum-mention-cursor`

The position of the forum mention monitor. Plain text, one file per forum address.

- Where: `.forum-mention-seen.<checksum>.cursor`
- Written by: `tools/forum-mention-monitor.sh`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `forum-hook-cache`

A cache of the forum prompt hook.

- Where: `forum-hook-cache.json`
- Written by: `hooks/claude/engram-forum-prompt-hook.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `baton-status-cache`

A cache of the baton prompt hook.

- Where: `baton-status-cache.json`
- Written by: `hooks/claude/engram-baton-prompt-hook.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `principle_triggers`

The triggers of principles, rebuilt from the graph.

- Where: `principle_triggers.json`
- Written by: `engram_core.py`
- Shape: `json`; grows: can grow; can hold words from the work: yes

#### `error_incidents`

Error incidents and their lessons, rebuilt from the graph.

- Where: `error_incidents.json`
- Written by: `engram_core.py`, `engram_epistemic.py`
- Shape: `json`; grows: can grow; can hold words from the work: yes

#### `cornerstone_anchors`

Anchor words of cornerstones, rebuilt from the graph.

- Where: `cornerstone_anchors.json`
- Written by: `engram_core.py`
- Shape: `json`; grows: can grow; can hold words from the work: yes

#### `lesson-fire-ranks`

How often each lesson fired, used to rank them.

- Where: `lesson-fire-ranks.json`
- Written by: `tools/lesson-pattern-audit.py`
- Shape: `json`; grows: can grow; can hold words from the work: yes

#### `probe-unknown-notice`

When a failed probe was last reported.

- Where: `probe-unknown-notice.json`
- Written by: `hooks/claude/_hooklib.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `owner-restart-count`

A baseline count of owner process restarts.

- Where: `owner-restart-count.json`
- Written by: `hooks/claude/_session_probe.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `lesson-tripwire-loader-notice`

When a loader failure of the lesson tripwire was last reported.

- Where: `lesson-tripwire-loader-notice.json`
- Written by: `hooks/claude/engram-lesson-tripwire-hook.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `daemon-launch-attempt`

When the recall daemon was last started. A plain text number.

- Where: `daemon-launch-attempt`
- Written by: `hooks/claude/start-engram-daemon.sh`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `in-turn-recall-ledger`

The search terms of every in-turn recall. It has no limit on age or size today and does not move before that is decided.

- Where: `in-turn-recall-ledger.jsonl`
- Written by: `hooks/claude/engram-lesson-tripwire-hook.py`
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `tripwire-fire-ledger`

One line each time a lesson tripwire fired.

- Where: `tripwire-fire-ledger.jsonl`
- Written by: `hooks/claude/engram-lesson-tripwire-hook.py`
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `lesson-prevention-ledger`

One line each time a lesson may have prevented an error.

- Where: `lesson-prevention-ledger.jsonl`
- Written by: `hooks/claude/engram-lesson-tripwire-hook.py`, `tools/reconcile_lesson_demotions.py`
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `same-batch-shadow-ledger`

Findings of the same-batch check. It stops growing at a limit of its own.

- Where: `same-batch-shadow-ledger.jsonl`
- Written by: `hooks/claude/_same_batch_shadow.py`
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `same-batch-cap-reached`

A marker that the ledger of the same-batch check is at its limit and the row saying so is written. Removed when the ledger is below the limit again.

- Where: `same-batch-shadow/cap-reached`
- Written by: `hooks/claude/_same_batch_shadow.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `telemetry`

Telemetry rows, one file per process until they are read into a database.

- Where: `telemetry/<process>-<id>.jsonl`
- Written by: `engram_telemetry_store.py`
- Shape: `rows`; grows: trimmed; can hold words from the work: yes

#### `pattern_query_telemetry`

One line for each pattern search.

- Where: `pattern_query_telemetry.jsonl`
- Written by: `engram_query.py`
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `backup-push-status`

The outcome of the latest attempt to push the backup off disk. It can hold text from git.

- Where: `backup-push-status.json`
- Written by: `engram_core.py`, `tools/backup_remote_repair.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `forum-status-publish`

The status the forum prompt hook last published for this agent, to limit how often it publishes.

- Where: `forum-status-publish.json`
- Written by: `hooks/claude/engram-forum-prompt-hook.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `git-gc-stamp`

The date of the last daily git gc. A plain text date.

- Where: `.git-gc-stamp`
- Written by: `engram_core.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `substrate-degraded`

The marker that the graph store is in a degraded state.

- Where: `.substrate-degraded.json`
- Written by: `engram_walguard.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `daemon-idle-shutdown`

The time the recall daemon stopped because it was idle. A plain text number. The next daemon removes it.

- Where: `daemon-idle-shutdown`
- Written by: `hooks/claude/engram-surface-daemon.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `first-run-pending`

Marks an install whose first session has not happened. It holds a time and the install path.

- Where: `first-run-pending`
- Written by: `bootstrap.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `claude-md-record`

Which CLAUDE.md file and which block hash setup wrote, so that uninstall acts only on its own block.

- Where: `claude-md-block.json`
- Written by: `bootstrap.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `backup-worker-state`

The backoff and failing job of the backup worker. Advisory only.

- Where: `db-backup/.pending/worker-state.json`
- Written by: `engram_snapshot_worker.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `backup-watermark`

Which graph contents the latest dated archive holds, so an unchanged graph is not archived again.

- Where: `db-backup/.watermark.json`
- Written by: `tools/backup_knowledge_db.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `health-dream-projection`

The measures of the latest health checkpoint, one for each metric, for the dream. Replaced at each checkpoint.

- Where: `health-snapshots/health-snapshot-dream.json`
- Written by: `health/engine.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `codex-compact-prompt`

The compaction instructions for Codex. Markdown, not JSON. Setup renders it and the first session fills in the name.

- Where: `codex-compact-prompt.md`
- Written by: `bootstrap.py`, `the engram-first-session skill`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `boot-charge-profile`

One word that picks the boot charge template. Plain text. No writer was found in the shipped code: a person writes it.

- Where: `boot-charge-profile`
- Written by: no writer found
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `boot-charge-override`

A boot charge a person wrote to replace the shipped template. Markdown, not JSON. No writer was found in the shipped code.

- Where: `boot-charge<suffix>.md`
- Written by: no writer found
- Shape: `json`; grows: can grow; can hold words from the work: yes

#### `anchoring-advisory`

One line for each observation write, with the hard facts its quote does not carry.

- Where: `anchoring_advisory.jsonl`
- Written by: `engram_observation.py`
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `deference-detector-log`

One line for each scan of the deference detector, and one when a leftover note is deleted unshown. It names rules and counts, not text. Plain text.

- Where: `deference-detector.log`
- Written by: `hooks/claude/engram-deference-detector-stop.py`, `hooks/claude/engram-deference-detector-prompt.py`
- Shape: `rows`; grows: can grow; can hold words from the work: no

#### `loop-arm-reply-gate-log`

One line for each decision of the loop reply gate. No message text. Plain text.

- Where: `loop-arm-reply-gate.log`
- Written by: `hooks/claude/engram-loop-arm-stop-hook.py`
- Shape: `rows`; grows: trimmed; can hold words from the work: no

#### `utility-credit-mention-log`

What the mention credit hook did and what failed. Plain text, with error messages.

- Where: `utility-credit-mention.log`
- Written by: `hooks/claude/engram-utility-credit-mention-stop.py`
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `engramd-owner-log`

Messages of the owner process and of the hook that starts it. Plain text.

- Where: `engramd-owner.log`
- Written by: `hooks/claude/_engramd_owner_hook_io.py`, `engramd_owner.py`
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `surface-daemon-log`

Messages of the recall daemon and of the script that starts it. Plain text.

- Where: `surface-daemon.log`
- Written by: `hooks/claude/start-engram-daemon.sh`, `hooks/claude/engram-surface-daemon.py`
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `model-fallbacks`

One line each time the model gate could not read the calling model. One file for each day; old days are removed.

- Where: `logs/fallbacks-<day>.jsonl`
- Written by: `hooks/claude/engram-model-gate-pretool.py`
- Shape: `rows`; grows: trimmed; can hold words from the work: no

#### `lockwait-rollup`

Counts of read lock waits in the owner process. One file for each day, and no old day is removed.

- Where: `run/lockwait-<day>.json`
- Written by: `engramd_owner.py`
- Shape: `json`; grows: can grow; can hold words from the work: no

#### `upgrade-logs`

The steps of one upgrade window, one file for each window.

- Where: `upgrade-logs/window-<number>.jsonl`
- Written by: `tools/upgrade_flow.py`
- Shape: `rows`; grows: can grow; can hold words from the work: no

#### `toolcall-invocations`

Read by a repair baseline tool. No writer was found in the repository.

- Where: `toolcall-invocations.jsonl`
- Written by: no writer found
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `toolcall-repairs`

Read by a repair baseline tool. No writer was found in the repository.

- Where: `toolcall-repairs.jsonl`
- Written by: no writer found
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `telemetry-done`

A telemetry row file whose process has ended, renamed so that it can be read into the database and removed.

- Where: `telemetry/<process>-<id>.jsonl.done`
- Written by: `engram_telemetry_store.py`
- Shape: `rows`; grows: trimmed; can hold words from the work: yes

#### `codex-wake-state`

What the Codex wake watcher has delivered and still owes.

- Where: `codex-wake/state.json`
- Written by: `tools/codex-umwelt-wake.py`
- Shape: `json`; grows: trimmed; can hold words from the work: yes

#### `codex-wake-status`

The latest status of the Codex wake watcher.

- Where: `codex-wake/status.json`
- Written by: `tools/codex-umwelt-wake.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `codex-wake-pid`

The process id of the Codex wake watcher. Plain text.

- Where: `codex-wake/watcher.pid`
- Written by: `tools/codex-umwelt-wake.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `codex-wake-log`

Messages of the Codex wake watcher. Plain text.

- Where: `codex-wake/watcher.log`
- Written by: `tools/codex-umwelt-wake.py`
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `upgrade-pre-sha`

The commit the runtime was built from before the upgrade that is running. A plain text value. Removed at the end of the upgrade.

- Where: `.upgrade-pre-sha`
- Written by: `the engram-upgrade skill`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `repo-aliases`

Short names for repositories, for the dream fairy. A plain text file that a person writes. No writer was found in the shipped code.

- Where: `repo-aliases`
- Written by: no writer found
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `dream-person-known-findings`

Findings about person nodes that wait for a ruling or were declined, so that the person fairy does not report them as new.

- Where: `dream/person-fairy-known.json`
- Written by: `the engram-dream-master agent`
- Shape: `json`; grows: can grow; can hold words from the work: yes

#### `forum-url-answer`

The forum address the user gave in the first session, passed to one script. A plain text value.

- Where: `forum-url.answer`
- Written by: `the engram-first-session skill`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `forum-url-hint`

The forum address the operator suggests to a new account. A plain text value. The engram-first-session skill reads it, and removes it when an address is set.

- Where: `forum-url.hint`
- Written by: `tools/agentctl`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `viz-agents`

The configuration file named to the viz server on macOS. No writer was found in the shipped code.

- Where: `viz-agents.json`
- Written by: no writer found
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `viz-server-output`

The standard output (.log) and error (.err) of the viz server on macOS. Plain text.

- Where: `viz-server.<stream>`
- Written by: `templates/engram-viz-server.plist.template`
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `ci-cost-record`

What each local pull request check cost, one file for each day.

- Where: `ci-cost-sim/<day>.jsonl`
- Written by: `tools/ghpr.sh`
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `codex-loop-host-state`

The settings of the wake service and its timer as they were before a Codex loop changed them, several small text files. Removed when the loop ends.

- Where: `codex-wake/loop-host-state/<name>`
- Written by: `the engram-loop skill`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `boot-cwd`

The folder in which a session starts at boot. A plain text value. No writer was found in the shipped code: a person writes it.

- Where: `boot-cwd`
- Written by: no writer found
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `wake-checker-heartbeat`

When the wake checker of a macOS seat last ran. A plain text time.

- Where: `wake-checker-heartbeat`
- Written by: `deploy/autostart/macos/clio-wake-launch.sh`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `credential-probe-result`

Whether a start at boot could read the login from the macOS keychain. One line of text, never the credential itself.

- Where: `credential-probe-result.txt`
- Written by: `deploy/autostart/macos/credential-probe.sh`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `selfreload-rows`

One file for each step the self-reload mod ran.

- Where: `selfreload/rows/<row>.json`
- Written by: `tools/engram-selfreload/hooks/selfreload.ts`
- Shape: `json`; grows: can grow; can hold words from the work: yes

#### `selfreload-last-replace`

The outcome of the latest replacement of the memory server. It names no session, so with two sessions one can take the outcome of the other for its own.

- Where: `selfreload/last-replace.txt`
- Written by: `tools/engram-selfreload/bin/selfreload_replace.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `model-read-hold`

The values read after a model change did not pass: the draw folder, the decision and the time. Only the human removes it.

- Where: `model-read-hold.json`
- Written by: `tools/model_switch_read.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `model-read-used`

One file for each planted set already drawn and one for each of its entries, so that neither is used twice.

- Where: `model-read-used/<sha256>.json`
- Written by: `tools/model_switch_read.py`
- Shape: `json`; grows: can grow; can hold words from the work: no

#### `model-read-cleared`

One file for each held-out card text the human released: who, when and the screen's reason.

- Where: `model-read-cleared/<text sha256>.json`
- Written by: `tools/model_switch_read.py`
- Shape: `json`; grows: can grow; can hold words from the work: no

#### `antigravity-model-record`

Which model made each new node in an Antigravity session, one line for each node. Every conversation adds to the one file, and each line names its conversation.

- Where: `model-record/agy.jsonl`
- Written by: `hooks/antigravity/engram-agy-model-record.py`
- Shape: `rows`; grows: can grow; can hold words from the work: no

#### `health-dream-projection-error`

Says that the latest write of the health measures for the dream failed, and why. The next good write deletes it.

- Where: `health-snapshots/health-snapshot-dream.error`
- Written by: `health/engine.py`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `health-repair-record`

What the last dream repaired for each health metric. The next dream reads it and replaces it.

- Where: `health-snapshots/health-repair-record.json`
- Written by: `the engram-dream-master agent`
- Shape: `json`; grows: fixed; can hold words from the work: yes

#### `autostart-launch-log`

Messages of the script that starts the agent, and everything the session writes to its error output. Plain text. Always under ~/.engram, whatever ENGRAM_HOME says.

- Where: `logs/autostart-launch.log`
- Written by: `deploy/autostart/agent-session-run.sh`
- Shape: `rows`; grows: can grow; can hold words from the work: yes

#### `telegram-state`

The id of the last Telegram update that was read.

- Where: `telegram-state.json`
- Written by: `tools/telegram_bot.py`
- Shape: `json`; grows: fixed; can hold words from the work: no

#### `finalize-name-record`

When the agent got its name, and which account it had before. Written once.

- Where: `finalize-name-complete.json`
- Written by: `tools/agentctl`
- Shape: `json`; grows: fixed; can hold words from the work: no
