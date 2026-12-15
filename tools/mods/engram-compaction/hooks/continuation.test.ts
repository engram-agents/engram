// Cells for the continuation: after a consumed request the mod submits ONE fixed sentence (part of #4426).
// Contract-first: written before the submit existed. Expected texts are literals, never built from the mod's constants.
import { expect, test } from 'claude-code/testing'
import { completeHook, newState } from './compaction.ts'
import type { Io } from './compaction.ts'
import { COMPLETE, INFLIGHT, REQUEST, ON, SESSION, START, T0, iso, readJson, rig, seedRequest } from './kit.ts'

const MIN = 60_000
const text = (outcome: string) =>
  `engram-compaction continuation: the compaction you asked for ended (outcome: ${outcome}). ` +
  'Read the warm briefing and the newest history file, then resume the work in the focus list.'

async function run(on: any, $: any, options: Parameters<typeof rig>[1] = {}, over: Record<string, unknown> = {}) {
  const r = rig(on, options)
  await seedRequest(r.seen, over)
  await $.session.start(START)
  const out = await $.turn.complete(COMPLETE)
  await r.clock.settle()
  return { ...r, out }
}

test('C1 compacted: ONE submit, the exact text, after the inflight verdict', ON, async ($, on) => {
  const { seen, out } = await run(on, $)
  expect(out.text).toBe('done')
  expect(seen.submits).toEqual([text('compacted')])
  expect(seen.events.indexOf('submit')).toBeGreaterThan(seen.events.indexOf('write:inflight:consumed'))
  expect(seen.events.indexOf('submit')).toBeGreaterThan(seen.events.indexOf('compact'))
})

test('C2 vetoed (a veto beneath the mod): ONE submit, the exact text, after the inflight verdict', ON, async ($, on) => {
  const { seen } = await run(on, $, { compact: 'skip' })
  expect(seen.submits).toEqual([text('vetoed')])
  expect(seen.submits[0]).not.toContain('vetoed by another hook')
  expect(seen.events.indexOf('submit')).toBeGreaterThan(seen.events.indexOf('write:inflight:consumed'))
})

test('C3 refused (compact throws): ONE submit, the exact text, after the inflight verdict', ON, async ($, on) => {
  const { seen } = await run(on, $, { compact: 'reject' })
  expect(seen.submits).toEqual([text('refused')])
  expect(seen.submits[0]).not.toContain('refused while a turn runs')
  expect(seen.events.indexOf('submit')).toBeGreaterThan(seen.events.indexOf('write:inflight:consumed'))
})

test('C4 not attempted (the in-flight token cannot be written): ONE submit, no compact call', ON, async ($, on) => {
  const { seen, out } = await run(on, $, { failWritesTo: ['inflight'] })
  expect(out.text).toBe('done')
  expect(seen.compactCalls.length).toBe(0)
  expect(seen.submits).toEqual([text('not attempted')])
  expect(seen.events.indexOf('submit')).toBeGreaterThan(seen.events.indexOf('write:request.json:consumed'))
  expect(readJson(seen, REQUEST).consumed).toBe(true)
})

test('C5 the request cannot be marked consumed: NO submit, nothing compacted, the request stays live', ON, async ($, on) => {
  const { seen } = await run(on, $, { failWritesTo: ['request.json'] })
  expect(seen.submits).toEqual([])
  expect(seen.compactCalls.length).toBe(0)
  expect(seen.writes.has(INFLIGHT)).toBe(false)
  expect(readJson(seen, REQUEST).consumed).toBeUndefined()
})

test('C6 a stale request: NO submit', ON, async ($, on) => {
  const { seen } = await run(on, $, {}, { requested_at: iso(T0 - 31 * MIN) })
  expect(seen.submits).toEqual([])
  expect(readJson(seen, REQUEST).verdict).toBe('dropped: stale or malformed request')
})

test('C6 a malformed request (no time, no digest): NO submit', ON, async ($, on) => {
  const a = await run(on, $, {}, { requested_at: 'not a time' })
  expect(a.seen.submits).toEqual([])
  expect(readJson(a.seen, REQUEST).verdict).toBe('dropped: stale or malformed request')
  await seedRequest(a.seen, { context_sha256: undefined })
  await $.turn.complete(COMPLETE)
  await a.clock.settle()
  expect(a.seen.submits).toEqual([])
})

test('C7 early returns submit nothing: not an answer, aborted, a sub-agent, no request, consumed, other session', ON, async ($, on) => {
  const { seen, clock } = rig(on)
  await $.session.start(START)
  await $.turn.complete(COMPLETE) // no request file at all
  await seedRequest(seen)
  await $.turn.complete({ ...COMPLETE, reason: 'error' })
  await $.turn.complete({ ...COMPLETE, reason: 'aborted', isAborted: true })
  await $.turn.complete({ ...COMPLETE, agentId: 'agent-7' } as never)
  await seedRequest(seen, { consumed: true })
  await $.turn.complete(COMPLETE)
  await seedRequest(seen, { session_id: 'someone-else' })
  await $.turn.complete(COMPLETE)
  await clock.settle()
  expect(seen.submits).toEqual([])
  expect(seen.compactCalls.length).toBe(0)
})

test('C7 no data directory: NO submit', ON, async ($, on) => {
  const { seen } = await run(on, $, { env: {} })
  expect(seen.submits).toEqual([])
})

test('C8 a second turn.complete after the continuation submits nothing more', ON, async ($, on) => {
  const { seen, clock } = await run(on, $)
  await $.turn.complete(COMPLETE)
  await $.turn.complete(COMPLETE)
  await clock.settle()
  expect(seen.submits.length).toBe(1)
})

for (const mode of ['throw', 'drop'] as const) {
  for (const compact of ['answer', 'skip', 'reject'] as const) {
    test(`C9 a submit that ${mode}s (compact ${compact}): the turn result is untouched, the verdict is written, one log line`, ON, async ($, on) => {
      const { seen, out } = await run(on, $, { submit: mode, compact })
      expect(out.text).toBe('done')
      expect(seen.submits.length).toBe(1)
      expect(readJson(seen, INFLIGHT).consumed).toBe(true)
      expect(typeof readJson(seen, INFLIGHT).verdict).toBe('string')
      const lines = seen.logs.filter(l => l.includes('the continuation could not be submitted'))
      expect(lines.length).toBe(1)
      expect(lines[0]!.startsWith('engram-compaction: ')).toBe(true)
      expect(lines[0]!.includes('\n')).toBe(false)
    })
  }
}

test('C9 a throw with a long multi-line reason is cut to one line in the log', ON, async ($, on) => {
  const { seen } = await run(on, $, { submit: 'throw' })
  const line = seen.logs.find(l => l.includes('could not be submitted'))!
  expect(line.length).toBeLessThan(300)
})

test('C10 switched off: nothing is submitted', { options: { enabled: false } }, async ($, on) => {
  const r = rig(on)
  await seedRequest(r.seen)
  await $.session.start(START)
  await $.turn.complete(COMPLETE)
  await r.clock.settle()
  expect(r.seen.submits).toEqual([])
})

const OUTCOMES = [
  ['compacted', {}],
  ['vetoed', { compact: 'skip' }],
  ['refused', { compact: 'reject' }],
  ['not attempted', { failWritesTo: ['inflight'] }],
] as const

for (const [outcome, options] of OUTCOMES) {
  test(`C11 the ${outcome} text: the prefix, under 300 characters, no loop-wake, no angle brackets`, ON, async ($, on) => {
    const { seen } = await run(on, $, options as never)
    expect(seen.submits).toEqual([text(outcome)])
    const t = seen.submits[0]!
    expect(t.startsWith('engram-compaction continuation: ')).toBe(true)
    expect(t.length).toBeLessThan(300)
    expect(/loop-wake/i.test(t)).toBe(false)
    expect(/loop&#?-?wake|&lt;|&gt;/i.test(t)).toBe(false)
    expect(/[<>]/.test(t)).toBe(false)
  })
}

// ---------------------------------------------------------------- C8 at the Io level
// The harness defers a submit's handler, so an event order seen BENEATH the mod cannot tell "submitted before the
// verdict" from "after". These cells record at the mod's own Io, where the call is synchronous.

async function ioOrder(opts: { compact?: 'answer' | 'skip' | 'reject'; failInflight?: boolean }) {
  const files = new Map<string, string>()
  const events: string[] = []
  await seedRequest({ writes: files } as never)
  const io: Io = {
    now: async () => T0,
    read: async p => {
      const t = files.get(p)
      if (t === undefined) throw new Error('ENOENT')
      return t
    },
    write: async (p, t) => {
      if (opts.failInflight && p.endsWith('inflight')) throw new Error('disk full')
      files.set(p, t)
      events.push(`write:${p.slice(p.lastIndexOf('/') + 1)}${t.includes('"verdict"') ? ':verdict' : ''}`)
    },
    exists: async p => files.has(p),
    sessionId: async () => SESSION,
    compact: async () => {
      if (opts.compact === 'reject') throw new Error('refused')
      if (opts.compact === 'skip') return { skip: 'v' } as never
      return { messages: [] } as never
    },
    submit: async () => {
      events.push('submit')
      return {}
    },
    log: () => {},
    home: async () => '/eh',
  }
  await completeHook(io, newState())(COMPLETE as never, (async () => ({ text: 'done' })) as never)
  return events
}

for (const compact of ['answer', 'skip', 'reject'] as const) {
  test(`C8 (Io level, compact ${compact}) the submit is called once, after the in-flight verdict write`, ON, async () => {
    const events = await ioOrder({ compact })
    expect(events.filter(e => e === 'submit').length).toBe(1)
    expect(events.indexOf('write:inflight:verdict')).toBeGreaterThan(-1)
    expect(events.indexOf('submit')).toBeGreaterThan(events.indexOf('write:inflight:verdict'))
  })
}

test('C8 (Io level) not attempted: the submit comes after the request verdict write', ON, async () => {
  const events = await ioOrder({ failInflight: true })
  expect(events.filter(e => e === 'submit').length).toBe(1)
  expect(events.indexOf('write:request.json:verdict')).toBeGreaterThan(-1)
  expect(events.indexOf('submit')).toBeGreaterThan(events.indexOf('write:request.json:verdict'))
})
