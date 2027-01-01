// Cells for the turn budget, the one-argument submit and the outcome table (part of #4426, amendment).
import { expect, test } from 'claude-code/testing'
import { MAX_CHAIN, completeHook, continuationText, newState, wake } from './compaction.ts'
import type { Io } from './compaction.ts'
import { COMPLETE, EH, INFLIGHT, ON, REQUEST, SESSION, START, T0, readJson, rig, seedRequest } from './kit.ts'

const PREFIX = 'engram-compaction continuation: '
const mine = (seen: { submits: string[] }) => seen.submits.filter(t => t.startsWith(PREFIX))

/** One nap-then-compaction round: a fresh request, then an answered turn that consumes it. */
async function round($: any, seen: any, clock: any) {
  await seedRequest(seen)
  await $.turn.complete(COMPLETE)
  await clock.settle()
}

/** A prompt as the engine would hand it to a hook above the mod, with the given origin. */
const prompt = ($: any, origin: unknown) => $.prompt.submit({ text: 'something else', origin } as never)

const DENIED = 'not attempted: continuation budget reached'

test('R1 continuations 1, 2 and 3 submit and compact; the 4th request is DENIED: no compaction, no submit', ON, async ($, on) => {
  const { seen, clock } = rig(on)
  await $.session.start(START)
  for (let i = 1; i <= 3; i++) {
    await round($, seen, clock)
    expect(mine(seen).length).toBe(i)
    expect(seen.compactCalls.length).toBe(i)
  }
  await round($, seen, clock)
  expect(seen.compactCalls.length).toBe(3)
  expect(mine(seen).length).toBe(3)
  expect(readJson(seen, INFLIGHT).verdict).toBe(DENIED)
  expect(readJson(seen, INFLIGHT).consumed).toBe(true)
  expect(readJson(seen, REQUEST).consumed).toBe(true)
  expect(seen.logs.filter(l => l.includes('budget reached') && l.includes('not run')).length).toBe(1)
  expect(MAX_CHAIN).toBe(3)
})

test('R1 a denied request: request tombstone, in-flight token, then its verdict, and nothing after (no compact, no submit)', ON, async ($, on) => {
  const { seen, clock } = rig(on)
  await $.session.start(START)
  for (let i = 0; i < 4; i++) await round($, seen, clock)
  const at = seen.events.lastIndexOf('write:request.json:consumed')
  expect(at).toBeGreaterThan(-1)
  expect(seen.events.slice(at)).toEqual(['write:request.json:consumed', 'write:inflight', 'write:inflight:consumed'])
})

test('R1 a denial neither spends nor resets the count: after a person prompt exactly three continuations submit, then the next requests are denied again', ON, async ($, on) => {
  const { seen, clock } = rig(on)
  await $.session.start(START)
  for (let i = 0; i < 6; i++) await round($, seen, clock)
  expect(mine(seen).length).toBe(3)
  expect(seen.compactCalls.length).toBe(3)
  await prompt($, { kind: 'composer' })
  for (let i = 4; i <= 6; i++) {
    await round($, seen, clock)
    expect(mine(seen).length).toBe(i)
    expect(seen.compactCalls.length).toBe(i)
  }
  // the next two are denied: a denial that reset the count would let the second of them through
  await round($, seen, clock)
  await round($, seen, clock)
  expect(mine(seen).length).toBe(6)
  expect(seen.compactCalls.length).toBe(6)
  expect(readJson(seen, INFLIGHT).verdict).toBe(DENIED)
})

/** The mod's handlers over an in-memory file map, so a cell can control `submit` and read the counter itself. */
function bareIo(opts: { failWriteTo?: string; submit?: (t: string) => Promise<unknown> } = {}) {
  const seen = { writes: new Map<string, string>() } as any
  const logs: string[] = []
  const submits: string[] = []
  const compacts: unknown[] = []
  const io = {
    now: async () => T0,
    read: async (p: string) => {
      const t = seen.writes.get(p)
      if (t === undefined) throw new Error(`ENOENT: ${p}`)
      return t
    },
    write: async (p: string, t: string) => {
      if (opts.failWriteTo !== undefined && p.endsWith(opts.failWriteTo)) throw new Error('disk full')
      seen.writes.set(p, t)
    },
    exists: async (p: string) => seen.writes.has(p),
    sessionId: async () => SESSION,
    compact: async (a: unknown) => {
      compacts.push(a)
      return { messages: [] }
    },
    submit: opts.submit ?? (async (t: string) => { submits.push(t); return {} }),
    log: (l: string) => logs.push(l),
    home: async () => EH,
  } as unknown as Io
  return { io, seen, logs, submits, compacts }
}

const answer = async () => ({ text: 'the turn result' }) as never

test('R1 a denial leaves the counter exactly at the cap (not above it, not reset)', ON, async () => {
  const { io, seen, logs, compacts, submits } = bareIo()
  const state = newState()
  state.chain = MAX_CHAIN
  for (let i = 0; i < 3; i++) {
    await seedRequest(seen)
    await completeHook(io, state)(COMPLETE as never, answer)
    expect(state.chain).toBe(MAX_CHAIN)
  }
  expect(compacts).toEqual([])
  expect(submits).toEqual([])
  expect(logs.filter(l => l.includes('budget reached')).length).toBe(3)
})

test('A5 io.submit THROWING SYNCHRONOUSLY: the turn result is untouched, the verdict is written, one log line, and the attempt still counts', ON, async () => {
  const { io, seen, logs, compacts } = bareIo({
    submit: ((_t: string) => {
      throw new Error('sync boom\nsecond line')
    }) as never,
  })
  const state = newState()
  await seedRequest(seen)
  const result = await completeHook(io, state)(COMPLETE as never, answer)
  expect(result).toEqual({ text: 'the turn result' })
  expect(compacts.length).toBe(1)
  expect(readJson(seen, INFLIGHT).verdict).toBe('compacted')
  expect(readJson(seen, INFLIGHT).consumed).toBe(true)
  expect(logs.length).toBe(1)
  expect(logs[0]).toContain('the continuation could not be submitted')
  expect(logs[0]).not.toContain('\n')
  expect(state.chain).toBe(1)
})

test('A5 at the cap, a request whose in-flight token write FAILS: nothing compacted, nothing submitted, one `turn budget reached` line', ON, async () => {
  const { io, seen, logs, compacts, submits } = bareIo({ failWriteTo: 'inflight' })
  const state = newState()
  state.chain = MAX_CHAIN
  await seedRequest(seen)
  const result = await completeHook(io, state)(COMPLETE as never, answer)
  expect(result).toEqual({ text: 'the turn result' })
  expect(compacts).toEqual([])
  expect(submits).toEqual([])
  expect(logs.filter(l => l.includes('turn budget reached')).length).toBe(1)
  expect(logs.length).toBe(2) // the failed token write, then the budget line
  expect(state.chain).toBe(MAX_CHAIN)
})

for (const kind of ['composer', 'bridge']) {
  test(`A3 a ${kind} prompt resets the count: the next round submits`, ON, async ($, on) => {
    const { seen, clock } = rig(on)
    await $.session.start(START)
    for (let i = 0; i < 4; i++) await round($, seen, clock)
    expect(mine(seen).length).toBe(3)
    expect(seen.compactCalls.length).toBe(3)
    await prompt($, { kind })
    await round($, seen, clock)
    expect(mine(seen).length).toBe(4)
    expect(seen.compactCalls.length).toBe(4)
  })
}

for (const origin of [
  { kind: 'plugin', name: 'engram-compaction' },
  { kind: 'plugin', name: 'someone-else' },
  { kind: 'scheduled-trigger' },
  { kind: 'task-notification' },
  { kind: 'peer' },
  { kind: 'sdk' },
  undefined,
]) {
  test(`A3 a prompt from ${JSON.stringify(origin)} does NOT reset the count`, ON, async ($, on) => {
    const { seen, clock } = rig(on)
    await $.session.start(START)
    for (let i = 0; i < 3; i++) await round($, seen, clock)
    await prompt($, origin)
    await round($, seen, clock)
    expect(mine(seen).length).toBe(3)
    expect(seen.compactCalls.length).toBe(3)
  })
}

for (const compact of ['skip', 'reject'] as const) {
  test(`A3 a ${compact} verdict counts as a continuation`, ON, async ($, on) => {
    const { seen, clock } = rig(on, { compact })
    await $.session.start(START)
    for (let i = 0; i < 4; i++) await round($, seen, clock)
    expect(mine(seen).length).toBe(3)
  })
}

test('A3 a dropped submit still counts toward the budget', ON, async ($, on) => {
  const { seen, clock } = rig(on, { submit: 'drop' })
  await $.session.start(START)
  for (let i = 0; i < 4; i++) await round($, seen, clock)
  expect(mine(seen).length).toBe(3)
})

test('A1 the submit carries exactly the key text: never asUser', ON, async ($, on) => {
  const { seen, clock } = rig(on)
  await $.session.start(START)
  await round($, seen, clock)
  expect(seen.submitKeys.length).toBe(1)
  expect(seen.submitKeys[0]).not.toContain('asUser')
  // `origin` and `wait` are filled in by the engine (measured here), never by the mod's one-key call
  expect(seen.submitKeys[0]!.filter(k => !['text', 'origin', 'wait'].includes(k))).toEqual([])
  expect(seen.submitKeys[0]).toContain('text')
  // the engine fills `origin`; an `asUser` submit would show as `asUser: true` INSIDE it, not as a top-level key
  expect(seen.submitOrigins[0]).toEqual({ kind: 'plugin', name: 'engram-compaction' })
})

test('A5b the table is total over the four outcomes and nothing else is reachable', ON, async () => {
  for (const o of ['compacted', 'vetoed', 'refused', 'not attempted'] as const) {
    expect(continuationText(o)).toContain(`(outcome: ${o}).`)
  }
  for (const bad of ['bogus', 'constructor', '__proto__', 'toString', '', undefined, 3]) {
    expect(() => continuationText(bad as never)).toThrow()
  }
})

test('A5b a forced unknown outcome at runtime aborts without a submit, spends no budget, logs once', ON, async ($, on) => {
  const { seen, clock } = rig(on)
  await $.session.start(START)
  const logs: string[] = []
  const state = newState()
  const io = { submit: async (t: string) => { seen.submits.push(t); return {} }, log: (l: string) => logs.push(l) } as never
  wake(io, state, 'bogus' as never)
  await clock.settle()
  expect(seen.submits).toEqual([])
  expect(state.chain).toBe(0)
  expect(logs.length).toBe(1)
})

test('A5a a stale or malformed request submits nothing (and spends no budget)', ON, async ($, on) => {
  const { seen, clock } = rig(on)
  await $.session.start(START)
  await seedRequest(seen, { requested_at: 'not a time' })
  await $.turn.complete(COMPLETE)
  await seedRequest(seen, { context_sha256: undefined })
  await $.turn.complete(COMPLETE)
  await clock.settle()
  expect(mine(seen)).toEqual([])
  for (let i = 0; i < 3; i++) await round($, seen, clock)
  expect(mine(seen).length).toBe(3)
})
