// The logic of engram-selfreload (#4327 PR-A), free of `$`: every hook is built from an `Io`
// that register.ts makes (the engine follows `$` only into functions declared in register.ts).
//
// What the mod is: ONE model-callable tool, `selfreload_step`, whose single parameter is a
// closed enum. A call only fills one pending slot; the step runs when the turn ends, and then
// the mod submits ONE fixed continuation sentence so the agent wakes up and sees the outcome.
// Nothing here is built from the tool's input, a config value, or a command's output.
//
// These checks live in files the agent can edit. They prevent accidents and make each upgrade
// visible in a record. The binding holds against an agent that can change data and
// configuration, not against one that edits the plugin tree, which is the boot path no mod gates.

export const STEP_NAMES = ['update', 'reload', 'replace', 'status'] as const
export type StepName = (typeof STEP_NAMES)[number]
export type CommandStep = Exclude<StepName, 'status'>

/**
 * THE CLOSED COMMAND MAP (C12): a mod-internal step name to a LITERAL (command, args) pair.
 * Nothing is built from the tool's input. `status` issues no command and is not in the map.
 */
export const COMMANDS = {
  update: { command: 'plugin', args: 'marketplace update engram-local' },
  reload: { command: 'reload-plugins', args: '--force' },
  // `replace` (#5326) is a chain (stop, reconnect, confirm); this is the one command it issues.
  replace: { command: 'mcp', args: 'reconnect all' },
} as const

export const TOOL_SHORT_NAME = 'selfreload_step'
/** `mcp__<plugin>__<name>`: how the model (and a `tool.call` matcher) names the tool. */
export const TOOL_NAME = `mcp__engram-selfreload__${TOOL_SHORT_NAME}`

/** At most this many mod-started turns in a row; a user-origin prompt resets the count. */
export const MAX_CHAIN = 3
/** A step that has not returned by now is a `timeout`. */
export const STEP_TIMEOUT_MS = 120_000
/** The content check is a local, bounded python run. */
const GATE_TIMEOUT_MS = 20_000
/** How long `replace` waits for the stopped server to exit, and for a new one after a reconnect. */
const STOP_WAIT_S = 10
const NEW_SERVER_WAIT_S = 30
/** What a helper run gets on top of its own wait. */
const HELPER_MARGIN_S = 15
const LAST_KEPT = 5
const REASON_MAX = 400

/** The one fixed instruction sentence of every continuation. */
export const CONTINUATION_INSTRUCTION =
  'Read the record with selfreload_step status, tell the person what happened, and continue the plan; call selfreload_step again only if the plan needs another step.'

/**
 * `refused`: a check said no at run time, so nothing was run (for `replace`: nothing was signalled).
 * `no_server`: `replace` stopped the memory server and saw no new one.
 */
export type Outcome = 'ok' | 'error' | 'timeout' | 'refused' | 'no_server'

/** The continuation text. `name` is a key of COMMANDS and `outcome` one of the Outcome literals. */
export const continuationText = (name: CommandStep, outcome: Outcome): string =>
  `engram-selfreload: the step '${name}' has run (outcome: ${outcome}). ${CONTINUATION_INSTRUCTION}`

/** The whole line after `no_server`, fixed: the agent has no memory tools, so the line itself says what to do. */
export const NO_SERVER_TEXT =
  "engram-selfreload: the step 'replace' has run (outcome: no_server). The memory server was stopped and no new memory server was seen: stop work that needs memory, keep notes in a local file, and tell the person to type /mcp, pick engram and choose Reconnect. Do not call replace again."

/** What the agent is woken with. */
export const wakeText = (name: CommandStep, outcome: Outcome): string =>
  outcome === 'no_server' ? NO_SERVER_TEXT : continuationText(name, outcome)

export const TOOL_SPEC = {
  name: TOOL_SHORT_NAME,
  description:
    'Queue ONE fixed plugin-upgrade step for this session; it runs when your turn ends, and you are then ' +
    'woken with a one-line outcome. step is a closed enum: update (refresh the plugin marketplace; the harness then reloads plugins by itself), ' +
    'reload (reload plugins; only after an update that ran ok in this session, and once per update; whether a reload right after the harness reloads by itself is harmless is not measured), ' +
    'replace (stop this session\'s own memory server, reconnect MCP servers and confirm a new one; Linux, and macOS is built but its first live run is pending, so on a Mac the person types the reconnect; needs an update that ran ok in this session and a checkpoint made after it; a stop can lose an in-flight call), ' +
    'status (what this mod ran this session, and the step list; runs nothing). One step pending at a time, at most three ' +
    'mod-started turns in a row. update, reload and replace are refused unless the content check passes. ' +
    'Use it only when the person has asked for an upgrade.',
  inputSchema: {
    type: 'object',
    properties: { step: { type: 'string', enum: [...STEP_NAMES] } },
    required: ['step'],
    additionalProperties: false,
  },
  isDeferred: false,
} as const

/**
 * What a passed content check leaves on a step. `digest` is the digest the MOD'S helper computed for the
 * tree this seat loaded; `annotation_digest` is the one in the signed tag annotation. Both ride on the row
 * and on `status` side by side, so a tester can compare them. `state` is the label of the release state the
 * step was taken in (STATE_LABEL); `tester` is the name the tag annotation gave (tagged state only); `signer` is the
 * pinned holder whose key verified the tag, as the helper took it from its pin (never from the annotation).
 */
type Claim = {
  ref: string | null
  digest: string | null
  annotation_digest: string | null
  state: string | null
  tester: string | null
  signer: string | null
  /** the helper file the content check ran (null when no check ran: no seat home) */
  helper: string | null
}
const NO_CLAIM: Claim = { ref: null, digest: null, annotation_digest: null, state: null, tester: null, signer: null, helper: null }
/** `ready` is false while the call that reserved the slot is still awaiting its check; such a slot is never run. */
type Pending = Claim & { step: CommandStep; ready: boolean }
/** `reason` is set for a `replace` that did not stop: the fixed wake line carries no reason. */
type Last = Claim & { step: CommandStep; outcome: Outcome; reason?: string }

/** The three release states and how the record names them. Anything else is never a state; `soak` is never `green`. */
export const STATE_LABEL = { tagged: 'tagged (tester-only)', green: 'green', soak: 'soak (candidate)' } as const

export type State = {
  pending: Pending | undefined
  /** mod-started turns in a row since the last user-origin prompt */
  chain: number
  last: Last[]
  seq: number
  lost: number
  /** a reload ran in this process and no update has run ok since: the grant is spent even if its row was lost */
  reloadSpent: boolean
}
export const newState = (): State => ({ pending: undefined, chain: 0, last: [], seq: 0, lost: 0, reloadSpent: false })

export type Proc = { exitCode: number; stdout: string; stderr: string }
export type Timer = { cancel: () => void }

/** Everything the hooks need from the engine, built in register.ts from `$`. */
export type Io = {
  now: () => Promise<number>
  read: (path: string) => Promise<string>
  write: (path: string, text: string) => Promise<void>
  list: (path: string) => Promise<string[]>
  sessionId: () => Promise<string>
  home: () => Promise<string | undefined>
  pluginRoot: () => string
  runProcess: (argv: string[], timeoutMs: number) => Promise<Proc>
  runCommand: (command: string, args: string) => Promise<unknown>
  submit: (text: string) => Promise<unknown>
  after: (ms: number, fn: () => void) => Timer
  registerTool: (spec: typeof TOOL_SPEC) => Promise<unknown>
  log: (text: string) => void
}

type Next<R> = (e: any) => Promise<R>
type Deny = { deny: string }

const RESERVED = new Set(['tool', 'tool_use_id', 'agentId', 'requestMeta'])
const isStep = (x: unknown): x is StepName => typeof x === 'string' && (STEP_NAMES as readonly string[]).includes(x)
const isCommandStep = (x: StepName): x is CommandStep => x !== 'status'
/** A tag object id: exactly 40 hex (SHA-1 repository) or exactly 64 (SHA-256). */
const REF_HEX = /^(?:[0-9a-f]{40}|[0-9a-f]{64})$/

/** One short printable line: the helper's words reach the model only after this. */
const oneLine = (text: string): string => text.replace(/[^\x20-\x7e]+/g, ' ').trim().slice(0, REASON_MAX)

// ------------------------------------------------------------------ the record

/**
 * One file per row under `<home>/selfreload/rows/`. `$.fs` has no append, so a shared file would
 * be read-modify-write and two close events could lose a row (and a lost row is indistinguishable
 * from an event that never fired). A failed write NEVER stops the step: it is counted, and the
 * count rides on the next row that does get written (`lost_before`), so a gap reads as a gap.
 */
async function note(io: Io, state: State, row: Record<string, unknown>): Promise<void> {
  try {
    const home = await io.home()
    if (home === undefined) {
      state.lost += 1
      return
    }
    const t = await io.now()
    let session: string | null = null
    try {
      session = await io.sessionId()
    } catch {
      session = null
    }
    state.seq += 1
    const name = `${String(t).padStart(14, '0')}-${String(state.seq).padStart(5, '0')}-${String(row.step)}.json`
    const text = JSON.stringify({ t, ...(state.lost > 0 ? { lost_before: state.lost } : {}), session_id: session, trigger: 'tool', ...row }) + '\n'
    await io.write(`${home}/selfreload/rows/${name}`, text)
    state.lost = 0
  } catch {
    state.lost += 1
  }
}

const refusedRow = (step: CommandStep, reason: string, helper: string | null = null) => ({
  step,
  command: null,
  args: null,
  literal: null,
  ...NO_CLAIM,
  helper,
  outcome: 'refused',
  reason,
})

/**
 * What an `update` row says the step does not record: the harness reloads plugins by itself after a marketplace update
 * (measured by the tester on 2026-12-13, harness 2.1.346), and nothing in this mod runs or gates that reload.
 */
export const HARNESS_RELOAD_NOTE =
  'the harness reloads plugins by itself after a marketplace update; this row records the update only, and no row of this mod covers that reload'

// ------------------------------------------------------------------ start

export const startHook = (io: Io) => async (): Promise<void> => {
  try {
    await io.registerTool(TOOL_SPEC)
  } catch (err) {
    io.log(`engram-selfreload: tool registration failed: ${oneLine(String(err))}`)
  }
}

// ------------------------------------------------------------------ tool.call

type Gated =
  | { ok: true; ref: string; digest: string; annotation_digest: string; state: string; tester: string | null; signer: string; helper: string }
  | { ok: false; reason: string; helper: string | null }

/** Where the helper sits under the seat home: inside the installed (digested) plugin tree. */
const INSTALLED_HELPER = 'marketplace/plugins/engram/tools/engram-selfreload/bin/selfreload_check.py'
const INSTALLED_REPLACE_HELPER = 'marketplace/plugins/engram/tools/engram-selfreload/bin/selfreload_replace.py'
const PID = /^[1-9][0-9]{0,9}$/
const TICKS = /^(?:0|[1-9][0-9]{0,18})$/
/** A seat name as the helper prints it (the same shape its annotation parser accepts). */
const SEAT_NAME = /^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$/
const DIGEST64 = /^[0-9a-f]{64}$/

/** The one value of `key` in a helper's stdout, if it appears exactly once and fits `shape`; else undefined. */
const field = (stdout: string, key: string, shape: RegExp): string | undefined => {
  const found = stdout.split('\n').filter(l => l.startsWith(`${key}=`))
  if (found.length !== 1) return undefined
  const value = found[0]!.slice(key.length + 1).trim()
  return shape.test(value) ? value : undefined
}

/** A helper's first line of stderr, made safe to show; else the exit code. */
const whyOf = (proc: Proc): string => oneLine(proc.stderr.split('\n').find(l => l.trim() !== '') ?? '') || `exit ${proc.exitCode}`

/**
 * update, reload and replace: the content helper, by argument vector. Exit 0 must come with a ref, the digest the
 * helper computed, the digest from the signed annotation, a state (and a tester in the tagged state) and the signer.
 * Every value is read from the helper's stdout and validated; a key that is missing, repeated or malformed
 * refuses. Nothing here defaults: a state that is not exactly `tagged`, `green` or `soak` is no state.
 */
async function contentGate(io: Io, asked: CommandStep): Promise<Gated> {
  // `replace` is gated as the update it finishes; the content helper knows the two content steps only.
  const step = asked === 'replace' ? 'update' : asked
  // The helper is told the seat's home as an argument (it reads no ENGRAM_HOME itself): the SAME home the
  // record rows go under. No home, no gate.
  let home: string | undefined
  try {
    home = await io.home()
  } catch {
    home = undefined
  }
  if (home === undefined) return { ok: false, reason: 'the content check needs the seat home and none could be resolved', helper: null }
  // The helper that judges the tree is the INSTALLED tree's own copy, never the file next to the mod the harness loaded
  // (a plugin cache copy is outside the digest). The mod tells the helper where the mod itself runs from; the helper
  // refuses unless that is the installed mod folder, and refuses a helper that is not at the installed position.
  const helper = `${home}/${INSTALLED_HELPER}`
  let proc: Proc
  try {
    proc = await io.runProcess(['python3', helper, 'gate', step, '--seat-home', home, '--mod-root', io.pluginRoot()], GATE_TIMEOUT_MS)
  } catch (err) {
    return { ok: false, reason: `the content check did not run (${oneLine(String(err))})`, helper }
  }
  if (proc.exitCode !== 0) return { ok: false, reason: whyOf(proc), helper }
  const lines = (key: string): string[] => proc.stdout.split('\n').filter(l => l.startsWith(`${key}=`))
  const ref = field(proc.stdout, 'ref', REF_HEX)
  const digest = field(proc.stdout, 'digest', DIGEST64)
  if (ref === undefined || digest === undefined) return { ok: false, reason: 'the content check passed without a ref and digest pair', helper }
  const annotation = field(proc.stdout, 'annotation_digest', DIGEST64)
  if (annotation === undefined) return { ok: false, reason: 'the content check passed without a valid annotation digest', helper }
  const named = field(proc.stdout, 'state', /^(tagged|green|soak)$/)
  if (named !== 'tagged' && named !== 'green' && named !== 'soak') return { ok: false, reason: 'the content check passed without a valid release state', helper }
  // The holder whose key verified the tag: exactly one line, in the shape of a seat name, in every state.
  const signer = field(proc.stdout, 'signer', SEAT_NAME)
  if (signer === undefined) return { ok: false, reason: 'the content check passed without a valid signer', helper }
  let tester: string | null = null
  if (named === 'tagged') {
    const who = field(proc.stdout, 'tester', SEAT_NAME)
    if (who === undefined) return { ok: false, reason: 'the content check passed a tagged release without a valid tester', helper }
    tester = who
  } else if (lines('tester').length > 0) {
    return { ok: false, reason: `the content check passed a ${named} release with a tester line`, helper }
  }
  return { ok: true, ref, digest, annotation_digest: annotation, state: STATE_LABEL[named], tester, signer, helper }
}

/**
 * The record gate, for `reload` alone. A `server-stop` row is read by nothing; `replace` has its own preconditions
 * in its helper (the `update` row and the checkpoint record, both files the agent can edit). The mod's own record must show an `update` that ran ok in THIS session, with no reload since and no later
 * update that failed (the harness reloads by itself after an update, so a reload is only ever the second half of one).
 * A reload that ran (ok, error or timeout) spends the grant; a refused one does not. A reload also spends
 * it in memory (`state.reloadSpent`), so a reload row that could not be written does not leave it open. Checked when the
 * tool is called; the one-pending-slot rule means the record cannot change between that call and the run.
 */
async function recordGranted(io: Io, state: State): Promise<boolean> {
  if (state.reloadSpent) return false
  try {
    const home = await io.home()
    if (home === undefined) return false
    const sid = await io.sessionId()
    if (typeof sid !== 'string' || sid === '') return false
    const dir = `${home}/selfreload/rows`
    const names = (await io.list(dir)).filter(n => n.endsWith('.json')).sort()
    let granted = false
    for (const name of names) {
      const row = JSON.parse(await io.read(`${dir}/${name}`))
      if (row === null || typeof row !== 'object') return false
      if (row.session_id !== sid) continue
      if (row.step === 'update' && row.outcome === 'ok') granted = true
      else if (row.step === 'reload' && ['ok', 'error', 'timeout'].includes(row.outcome)) granted = false
      else if (row.step === 'update' && ['error', 'timeout'].includes(row.outcome)) granted = false
    }
    return granted
  } catch {
    return false
  }
}

// ------------------------------------------------------------------ the replace helper

/** `exitCode` null: the helper did not run to an answer, so what it did is not known. */
type Answer = { exitCode: number | null; stdout: string; why: string }

/** bin/selfreload_replace.py of the INSTALLED tree, by argument vector (the same position rule as the content helper). */
async function replaceHelper(io: Io, sub: 'check' | 'stop' | 'confirm', rest: string[], waitS: number): Promise<Answer> {
  try {
    const home = await io.home()
    if (home === undefined) return { exitCode: null, stdout: '', why: 'no seat home could be resolved' }
    const argv = ['python3', `${home}/${INSTALLED_REPLACE_HELPER}`, sub, '--seat-home', home, '--mod-root', io.pluginRoot(), ...rest]
    const proc = await io.runProcess(argv, (waitS + HELPER_MARGIN_S) * 1000)
    return { exitCode: proc.exitCode, stdout: proc.stdout, why: whyOf(proc) }
  } catch (err) {
    return { exitCode: null, stdout: '', why: `the replace helper did not run (${oneLine(String(err))})` }
  }
}

const sessionOrEmpty = async (io: Io): Promise<string> => {
  try {
    return await io.sessionId()
  } catch {
    return ''
  }
}

export const toolHook =
  (io: Io, state: State, enabled: boolean) =>
  async (e: Record<string, unknown>, _next: Next<unknown>): Promise<Deny | { result: string }> => {
    const refuse = async (step: StepName | undefined, reason: string, helper: string | null = null): Promise<Deny> => {
      if (step !== undefined && isCommandStep(step)) await note(io, state, refusedRow(step, reason, helper))
      return { deny: `selfreload_step: ${reason}` }
    }
    const asked = isStep(e.step) ? e.step : undefined

    // C21: a call carrying a sub-agent identity is refused, whatever it asks.
    if (e.agentId !== undefined) return refuse(asked, 'refused: sub-agents may not call this tool (the call carries a sub-agent identity)')

    // C4 / C2: exactly one key, `step`, and it is in the closed enum.
    const extra = Object.keys(e).filter(k => !RESERVED.has(k) && k !== 'step')
    if (extra.length > 0) return refuse(asked, `refused: unexpected keys (${oneLine(extra.join(', '))}); the only parameter is step`)
    // The old step. A `server-stop` row is read by nothing.
    if (e.step === 'reconnect') return refuse(undefined, 'refused: reconnect is not a step any more; use replace, which stops the memory server, reconnects and confirms the new one')
    if (!isStep(e.step)) return refuse(undefined, `refused: step must be one of ${STEP_NAMES.join(' | ')}`)
    const step = e.step

    if (step === 'status') {
      return { result: JSON.stringify({ enabled, steps: STEP_NAMES, lost_rows: state.lost, last: state.last }) }
    }

    // C3: one pending step at a time.
    if (state.pending !== undefined) return refuse(step, `refused: one step per turn; ${state.pending.step} is already pending`)

    // C5: the turn budget. Refuse loudly, submit nothing.
    if (state.chain >= MAX_CHAIN) {
      return refuse(step, `refused: turn budget spent (${MAX_CHAIN} mod-started turns in a row); wait for the person to write`)
    }

    // R5: claim the slot NOW, before the first await. Two calls issued in parallel both run this check
    // before either finishes its own, so a claim made after the await would let both through.
    const slot: Pending = { step, ...NO_CLAIM, ready: false }
    state.pending = slot
    const refuseFree = (why: CommandStep, reason: string, helper: string | null = null): Promise<Deny> => {
      if (state.pending === slot) state.pending = undefined
      return refuse(why, reason, helper)
    }
    try {
      const gate = await contentGate(io, step)
      if (!gate.ok) return await refuseFree(step, `refused: ${gate.reason}`, gate.helper)
      if (step === 'reload' && !(await recordGranted(io, state))) {
        return await refuseFree(step, 'refused: reload needs an update that ran ok in this session with no reload since (the harness reloads by itself after an update; run update first and read the record)', gate.helper)
      }
      if (step === 'replace') {
        // The preconditions once now, so a refusal reaches the agent in words. `stop` checks them all again.
        const pre = await replaceHelper(io, 'check', ['--session', await sessionOrEmpty(io)], 0)
        if (pre.exitCode !== 0) return await refuseFree(step, `refused: ${pre.why}`, gate.helper)
      }
      // The request-time pair is not kept: the row and `status` record what the run-time check saw.
      slot.ready = true
      return { result: `selfreload_step: ${step} queued; it runs when your turn ends, and you are woken with the outcome.` }
    } finally {
      // whatever happened above, a slot that never became ready is given back
      if (!slot.ready && state.pending === slot) state.pending = undefined
    }
  }

// ------------------------------------------------------------------ turn.complete

async function runWithTimeout(io: Io, step: CommandStep): Promise<Outcome> {
  const { command, args } = COMMANDS[step]
  return new Promise<Outcome>(resolve => {
    let settled = false
    const finish = (outcome: Outcome, timer?: Timer) => {
      if (settled) return
      settled = true
      timer?.cancel()
      resolve(outcome)
    }
    const timer = io.after(STEP_TIMEOUT_MS, () => finish('timeout'))
    Promise.resolve()
      .then(() => io.runCommand(command, args))
      .then(
        () => finish('ok', timer),
        () => finish('error', timer),
      )
  })
}

/**
 * The `replace` chain (#5326), after the run-time content check: stop (the helper checks everything again and
 * confirms the exit), reconnect, confirm a NEW server; one more reconnect if none; then the rows and the wake.
 * The command's own result proves nothing: only the helper's sight of a new process makes `ok`.
 */
async function runReplace(io: Io, state: State, claim: Claim): Promise<void> {
  const step = 'replace'
  const notRun = { command: null, args: null, literal: null }
  const done = async (outcome: Outcome, row: Record<string, unknown>, reason?: string): Promise<void> => {
    await note(io, state, { step, ...row, ...claim, outcome, ...(reason === undefined ? {} : { reason }) })
    state.last = [...state.last, { step, outcome, ...claim, ...(reason === undefined ? {} : { reason }) } as Last].slice(-LAST_KEPT)
    wake(io, state, step, outcome)
  }
  const stop = await replaceHelper(io, 'stop', ['--session', await sessionOrEmpty(io), '--wait-s', String(STOP_WAIT_S)], STOP_WAIT_S)
  if (stop.exitCode === 1) return done('refused', notRun, `refused at run time: ${stop.why}`)
  const pid = field(stop.stdout, 'stopped_pid', PID)
  const ticks = field(stop.stdout, 'stopped_ticks', TICKS)
  if (stop.exitCode !== 0 || pid === undefined || ticks === undefined) {
    return done('error', notRun, stop.exitCode === 0 ? 'the replace helper passed without a stopped pid and tick' : stop.why)
  }
  const stopped = { stopped_pid: Number(pid), stopped_ticks: Number(ticks) }
  await note(io, state, { step: 'server-stop', ...notRun, ...stopped, outcome: 'ok' })
  const { command, args } = COMMANDS[step]
  const confirm = ['--stopped-pid', pid, '--after-tick', ticks, '--wait-s', String(NEW_SERVER_WAIT_S)]
  let newPid: string | undefined
  let reconnects = 0
  while (newPid === undefined && reconnects < 2) {
    reconnects += 1
    await runWithTimeout(io, step)
    const seen = await replaceHelper(io, 'confirm', confirm, NEW_SERVER_WAIT_S)
    newPid = seen.exitCode === 0 ? field(seen.stdout, 'new_pid', PID) : undefined
  }
  const ran = { command, args, literal: `/${command} ${args}`, ...stopped, reconnects }
  if (newPid === undefined) return done('no_server', ran)
  return done('ok', { ...ran, new_pid: Number(newPid) })
}

export const completeHook =
  (io: Io, state: State) =>
  async <R>(e: Record<string, any>, next: Next<R>): Promise<R> => {
    // A sub-agent's turn is not the main loop's: it neither consumes nor runs the pending step.
    if (e.agentId !== undefined) return next(e)
    // Consume FIRST: the slot is free before anything is run, so a step can never run twice.
    const p = state.pending
    // a slot whose own call is still checking is not this turn's to run or to drop
    if (p !== undefined && !p.ready) return next(e)
    state.pending = undefined
    if (p === undefined) return next(e)
    // A turn that did not end in an answer (aborted, error, refusal) runs nothing and does not carry the step over.
    if (e.reason !== 'answer') {
      await note(io, state, { ...refusedRow(p.step, 'dropped: the turn did not end in an answer'), outcome: 'dropped' })
      return next(e)
    }
    // (No second budget check here: the slot is only ever filled by a tool call that passed it, and
    // the chain count only moves in this function, so a guard here could never fire. A later PR that
    // adds another way to fill the slot must check the budget at that door.)
    // R3: the check ran when the tool was called, and the model kept working after that. Run it AGAIN
    // right before the command, and record what THIS run saw, never the request-time pair.
    const claim = await contentGate(io, p.step)
    if (!claim.ok) {
      const reason = `refused at run time: ${claim.reason}`
      await note(io, state, refusedRow(p.step, reason, claim.helper))
      const why = p.step === 'replace' ? { reason } : {}
      state.last = [...state.last, { step: p.step, outcome: 'refused' as const, ...NO_CLAIM, helper: claim.helper, ...why }].slice(-LAST_KEPT)
      wake(io, state, p.step, 'refused')
      return next(e)
    }
    const seen: Claim = {
      ref: claim.ref,
      digest: claim.digest,
      annotation_digest: claim.annotation_digest,
      state: claim.state,
      tester: claim.tester,
      signer: claim.signer,
      helper: claim.helper,
    }
    if (p.step === 'replace') {
      await runReplace(io, state, seen)
      return next(e)
    }
    const outcome = await runWithTimeout(io, p.step)
    // Spend in memory too: a reload row that could not be written must not leave the grant open.
    if (p.step === 'reload') state.reloadSpent = true
    else if (p.step === 'update' && outcome === 'ok') state.reloadSpent = false
    const { command, args } = COMMANDS[p.step]
    // An update row says what it does not record: the harness reloads by itself after a marketplace update.
    const harness = p.step === 'update' ? { note: HARNESS_RELOAD_NOTE } : {}
    await note(io, state, { step: p.step, command, args, literal: `/${command} ${args}`, ...seen, ...harness, outcome })
    state.last = [...state.last, { step: p.step, outcome, ...seen }].slice(-LAST_KEPT)
    wake(io, state, p.step, outcome)
    return next(e)
  }

/**
 * Wake the agent with the FIXED sentence, only after the step has run or been refused. No command output,
 * no input, no error text is interpolated: `step` is a key of COMMANDS and `outcome` one of the Outcome literals.
 */
function wake(io: Io, state: State, step: CommandStep, outcome: Outcome): void {
  state.chain += 1
  const fail = (err: unknown) => io.log(`engram-selfreload: the continuation could not be submitted: ${oneLine(String(err))}`)
  try {
    void io.submit(wakeText(step, outcome)).then(
      // a hook above may DROP the prompt: that resolves, with the reason, instead of rejecting
      r => {
        const dropped = (r as { drop?: unknown } | undefined)?.drop
        if (dropped !== undefined) fail(dropped)
      },
      fail,
    )
  } catch (err) {
    fail(err)
  }
}

// ------------------------------------------------------------------ prompt.submit

/** Only a person's own gesture resets the turn budget; the mod's own continuation and every other origin do not. */
export const promptHook =
  (state: State) =>
  async <R>(e: Record<string, any>, next: Next<R>): Promise<R> => {
    const kind = e.origin?.kind
    if (kind === 'composer' || kind === 'bridge') state.chain = 0
    return next(e)
  }
