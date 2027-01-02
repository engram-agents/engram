// Shared scaffolding for the *.test.ts files (not loaded by the mod itself).
//
// A test body gets the engine's `$` and an `on` whose hooks sit BENEATH every plugin and
// stand for the engine. `rig` registers one for every event the mod touches and records
// what it saw, in order: the order of process, command and submit calls is what the
// consume-first and emitted-after-the-run cells assert.
import { mock } from 'claude-code/testing'
import type { On } from 'claude-code'

export const SESSION = 'sess-1'
export const EH = '/eh'
export const ROWS = `${EH}/selfreload/rows`
export const TOOL = 'mcp__engram-selfreload__selfreload_step'
export const T0 = Date.parse('2026-12-07T12:00:00Z')
/** How long a "never returns" command holds, in mock-clock milliseconds (a day). */
export const HANG_MS = 24 * 60 * 60 * 1000

export const TYPED_TEXT = 'typed by a person'
export const ON = { options: { enabled: true } }
export const START = { cwd: '/w', surface: null, isInteractive: false } as const
export const COMPLETE = { answer: 'done', durationMs: 5, isAborted: false, turnId: 'turn-1', reason: 'answer' } as const

export type Gate = { exitCode: number; stdout?: string; stderr?: string } | 'throw'
export type CommandBehaviour = 'ok' | 'throw' | 'hang' | { text: string } | { delayMs: number } | { throwText: string }

export const STOPPED_PID = 111
export const STOPPED_TICKS = 222
export const NEW_PID = 333

export type RigOptions = {
  /** env the mod sees; default ENGRAM_HOME=/eh */
  env?: Record<string, string>
  /**
   * what the helper answers; default: exit 1, refused as an empty pin — what a tree edited back to `{}` gets. A seat
   * on the shipped pin with a valid signed deploy tag answers PASS instead, so model that with an explicit `gate`.
   * An array is one answer per
   * helper call, in order, the last repeating: the first call is the request-time check, the second the run-time one.
   */
  gate?: Gate | Gate[]
  /**
   * what bin/selfreload_replace.py answers, by subcommand (default: every one passes). An array is one answer per call
   * of that subcommand, in order, the last repeating.
   */
  helper?: Partial<Record<'check' | 'stop' | 'confirm', Gate | Gate[]>>
  /** the FIRST helper call does not answer until the returned `release()` is called (a request-time check still in flight) */
  holdFirstGate?: boolean
  /** what `command.run` does beneath the mod */
  command?: CommandBehaviour
  /** `fs.write` throws for any path whose basename includes one of these (or every write when 'all'); the returned `ctl` can change it mid-test */
  failWrites?: 'all' | string[]
  /** runs inside the engine's `command.run`, while the mod's own call is in flight */
  duringCommand?: () => Promise<void>
  /** `session.id` throws */
  idThrows?: boolean
  /** `fs.list` throws */
  listThrows?: boolean
  /** `prompt.submit` beneath throws */
  submitThrows?: boolean
  /** `tool.register` beneath throws */
  registerThrows?: boolean
}

export type Seen = {
  writes: Map<string, string>
  /** ordered: `process:<argv>`, `command:<name> <args>`, `submit`, `write:<basename>` */
  events: string[]
  processCalls: string[][]
  commandCalls: { command: string; args: string }[]
  submits: string[]
  tools: { name: string; description: string; inputSchema?: Record<string, unknown>; isDeferred?: boolean }[]
  logs: string[]
  /** every `fs.read`, `env.get`, `fs.list` and `process.run` the mod made, by kind */
  touched: { read: string[]; env: string[]; list: string[]; process: number }
  /** tool calls that reached the engine (the mod passed them on) */
  engineToolCalls: number
}

export function rig(on: On, options: RigOptions = {}) {
  const clock = mock.clock(on, { now: T0 })
  const envMap = options.env ?? { ENGRAM_HOME: EH }
  mock.env(on, envMap)
  const seen: Seen = {
    writes: new Map(),
    events: [],
    processCalls: [],
    commandCalls: [],
    submits: [],
    tools: [],
    logs: [],
    touched: { read: [], env: [], list: [], process: 0 },
    engineToolCalls: 0,
  }
  const ctl: { failWrites: 'all' | string[] | undefined } = { failWrites: options.failWrites }
  const gateAnswers: Gate[] = [options.gate ?? { exitCode: 1, stderr: 'selfreload_check: refused: no pinned key fingerprint is set' }].flat()
  let gateCalls = 0
  let release: () => void = () => {}
  const held = options.holdFirstGate ? new Promise<void>(resolve => (release = resolve)) : undefined

  const helperAnswers: Record<string, Gate | Gate[]> = {
    check: { exitCode: 0 },
    stop: { exitCode: 0, stdout: `stopped_pid=${STOPPED_PID}\nstopped_ticks=${STOPPED_TICKS}\n` },
    confirm: { exitCode: 0, stdout: `new_pid=${NEW_PID}\n` },
    ...options.helper,
  }
  const helperCalls: Record<string, number> = {}

  on('session.start', async (_$, e) => ({ cwd: e.cwd }))
  on('turn.complete', async (_$, e) => ({ text: e.answer }))
  on('session.id', async () => {
    if (options.idThrows) throw new Error('no id')
    return { value: SESSION }
  })
  on('ui.log', async (_$, e) => {
    seen.logs.push(e.text)
    return { value: undefined }
  })
  on('tool.register', async (_$, e) => {
    if (options.registerThrows) throw new Error('refused')
    seen.tools.push({ name: e.name, description: e.description, inputSchema: e.inputSchema, isDeferred: e.isDeferred })
    return { value: { tool: e.name } }
  })
  on('tool.call', async () => {
    seen.engineToolCalls += 1
    return { result: 'engine-answer' } as never
  })
  on('prompt.submit', async (_$, e) => {
    if (e.text === TYPED_TEXT) return { text: e.text } // the test's own "person" prompt: not a continuation
    if (options.submitThrows) return { drop: 'refused by a hook above' } as never
    seen.events.push('submit')
    seen.submits.push(e.text)
    return { text: e.text }
  })
  on('process.run', async (_$, e) => {
    seen.touched.process += 1
    seen.processCalls.push([...e.argv])
    seen.events.push(`process:${e.argv.join(' ')}`)
    let gate: Gate
    if (e.argv[1]?.endsWith('/selfreload_replace.py')) {
      const sub = e.argv[2]!
      const answers = [helperAnswers[sub]!].flat()
      const n = helperCalls[sub] ?? 0
      helperCalls[sub] = n + 1
      gate = answers[Math.min(n, answers.length - 1)]!
    } else {
      gate = gateAnswers[Math.min(gateCalls, gateAnswers.length - 1)]!
      gateCalls += 1
      if (held !== undefined && gateCalls === 1) await held
    }
    if (gate === 'throw') throw new Error('python3 not found')
    return {
      value: {
        exitCode: gate.exitCode,
        stdout: gate.stdout ?? '',
        stderr: gate.stderr ?? '',
        isStdoutTruncated: false,
        isStderrTruncated: false,
      },
    }
  })
  on('command.run', async (_$, e) => {
    seen.events.push(`command:${e.command} ${e.args}`)
    seen.commandCalls.push({ command: e.command, args: e.args })
    const how = options.command ?? 'ok'
    if (options.duringCommand) await options.duringCommand()
    if (how === 'throw') throw new Error('plugin reload blew up')
    if (typeof how === 'object' && 'throwText' in how) throw new Error(how.throwText)
    if (typeof how === 'object' && 'delayMs' in how) {
      await clock.sleep(how.delayMs)
      return { text: 'slow but done' }
    }
    if (how === 'hang') {
      await clock.sleep(HANG_MS)
      return { text: 'late' }
    }
    return { text: how === 'ok' ? 'done' : (how as { text: string }).text }
  })
  on('fs.write', async (_$, e) => {
    const base = e.path.slice(e.path.lastIndexOf('/') + 1)
    if (ctl.failWrites === 'all' || (ctl.failWrites ?? []).some(s => base.includes(s))) throw new Error('disk full')
    seen.writes.set(e.path, e.text)
    seen.events.push(`write:${base}`)
    return { value: undefined }
  })
  on('fs.exists', async (_$, e) => ({ value: seen.writes.has(e.path) }))
  on('fs.read', async (_$, e) => {
    seen.touched.read.push(e.path)
    const text = seen.writes.get(e.path)
    if (text === undefined) throw new Error(`ENOENT: ${e.path}`)
    return { value: text as never }
  })
  on('fs.list', async (_$, e) => {
    seen.touched.list.push(String(e.path))
    if (options.listThrows) throw new Error('unreadable')
    const dir = `${e.path}/`
    const names = [...seen.writes.keys()].filter(p => p.startsWith(dir) && !p.slice(dir.length).includes('/')).map(p => p.slice(dir.length))
    return { value: names.map(name => ({ name, kind: 'file' as const, size: 1, mtimeMs: 0, isLink: false })) as never }
  })
  return { clock, seen, ctl, release: () => release() }
}

/** Rows the mod wrote, parsed, oldest first (file names sort by time then sequence). */
export function rows(seen: Seen): Record<string, any>[] {
  return [...seen.writes.entries()]
    .filter(([p]) => p.startsWith(`${ROWS}/`))
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
    .map(([, text]) => JSON.parse(text))
}

/** Seed a row as an earlier run (or a later PR's gated server stop) would have left it. */
export function seedRow(seen: Seen, name: string, row: Record<string, unknown>) {
  seen.writes.set(`${ROWS}/${name}.json`, JSON.stringify(row) + '\n')
}

/** An `update` that ran ok in this session, as the mod's own record would hold it: what a `reload` now needs. */
export function seedUpdateOk(seen: Seen) {
  seedRow(seen, '00000000000000-00000-update', { session_id: SESSION, step: 'update', outcome: 'ok' })
}

/** A tag object id (40 hex) and a tree digest (64 hex): the only shapes the mod accepts for `ref` and `digest`. */
export const REF = 'a'.repeat(40)
export const DIGEST = 'b'.repeat(64)
/** The digest the helper reads out of the verified tag annotation (the mod's own `digest` is a different field). */
export const ANNOTATION_DIGEST = 'c'.repeat(64)
/** A helper answer that passes the content check in the GREEN state: ref, digest, annotation digest, state. */
export const PASS_GREEN: Gate = { exitCode: 0, stdout: `ref=${REF}\ndigest=${DIGEST}\nannotation_digest=${ANNOTATION_DIGEST}\nstate=green\nsigner=holder-a\n` }
/** The same in the TAGGED state: the helper also names the tester. */
export const PASS_TAGGED: Gate = {
  exitCode: 0,
  stdout: `ref=${REF}\ndigest=${DIGEST}\nannotation_digest=${ANNOTATION_DIGEST}\nstate=tagged\ntester=sol\nsigner=holder-a\n`,
}
/** The same in the SOAK state (a signed release candidate): no tester line. */
export const PASS_SOAK: Gate = { exitCode: 0, stdout: `ref=${REF}\ndigest=${DIGEST}\nannotation_digest=${ANNOTATION_DIGEST}\nstate=soak\nsigner=holder-a\n` }
/** The default passing answer. */
export const PASS: Gate = PASS_GREEN

export const callStep = ($: any, step: unknown, extra: Record<string, unknown> = {}) =>
  $.tool.call({ tool: TOOL, step, ...extra } as never) as Promise<{ result?: string; deny?: string }>

export const resultText = (r: { result?: unknown; deny?: string }): string =>
  typeof r.result === 'string' ? r.result : r.deny !== undefined ? `DENY:${r.deny}` : JSON.stringify(r.result)

/** The user's own prompt (the budget resets on it). */
export const typed = ($: any, origin: Record<string, unknown> = { kind: 'composer' }) =>
  $.prompt.submit({ text: TYPED_TEXT, origin } as never)
