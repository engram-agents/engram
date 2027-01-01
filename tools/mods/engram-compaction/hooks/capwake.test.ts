// Cells for the cap that respects a recorded wake (part of #4426, follow-up).
// At the cap a request that records a wake still ahead (and not absurdly far) is COMPACTED with nothing submitted;
// every other request is denied exactly as before. Below the cap nothing changes.
import { expect, test } from 'claude-code/testing'
import { MAX_CHAIN, MAX_WAKE_AHEAD_MS, completeHook, newState } from './compaction.ts'
import type { Io } from './compaction.ts'
import { COMPLETE, EH, INFLIGHT, ON, REQUEST, SESSION, START, T0, iso, readJson, rig, seedRequest } from './kit.ts'

const DENIED = 'not attempted: continuation budget reached'
const MIN = 60_000

/** The mod's handlers over an in-memory file map; the compaction answers, vetoes or throws as asked. */
function bareIo(opts: { compact?: 'answer' | 'skip' | 'reject'; failWriteTo?: string } = {}) {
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
      if (opts.compact === 'reject') throw new Error('refused while a turn runs')
      if (opts.compact === 'skip') return { skip: 'vetoed by another hook' }
      return { messages: [] }
    },
    submit: async (t: string) => {
      submits.push(t)
      return {}
    },
    log: (l: string) => logs.push(l),
    home: async () => EH,
  } as unknown as Io
  return { io, seen, logs, submits, compacts }
}

const answer = async () => ({ text: 'the turn result' }) as never

/** One request at (or below) the cap, with the given wake field (`undefined` leaves the field out). */
async function oneRound(over: Record<string, unknown>, opts: Parameters<typeof bareIo>[0] = {}, chain = MAX_CHAIN) {
  const r = bareIo(opts)
  const state = newState()
  state.chain = chain
  await seedRequest(r.seen, over)
  const result = await completeHook(r.io, state)(COMPLETE as never, answer)
  expect(result).toEqual({ text: 'the turn result' })
  return { ...r, state }
}

test('M1 the bound is exactly two hours', ON, async () => {
  expect(MAX_WAKE_AHEAD_MS).toBe(2 * 60 * 60 * 1000)
})

test('M2 at the cap with a wake 5 minutes ahead: ONE compact, ZERO submits, count unchanged, verdict compacted', ON, async () => {
  const { seen, logs, submits, compacts, state } = await oneRound({ wake_for: iso(T0 + 5 * MIN) })
  expect(compacts.length).toBe(1)
  expect(submits).toEqual([])
  expect(state.chain).toBe(MAX_CHAIN)
  expect(readJson(seen, INFLIGHT).verdict).toBe('compacted')
  expect(readJson(seen, INFLIGHT).consumed).toBe(true)
  expect(readJson(seen, REQUEST).consumed).toBe(true)
  // M5: one line, the budget was reached and the recorded wake lets the compaction run with no continuation
  const line = logs.filter(l => l.includes('budget reached') && l.includes('wake'))
  expect(line.length).toBe(1)
  expect(line[0]).toContain('engram-compaction: ')
  expect(line[0]).toContain('no continuation')
  expect(logs.filter(l => l.includes('not run')).length).toBe(0)
})

test('M2 at the cap with a future wake and a VETOED compaction: verdict as today, zero submits, count unchanged', ON, async () => {
  const { seen, submits, compacts, state } = await oneRound({ wake_for: iso(T0 + 5 * MIN) }, { compact: 'skip' })
  expect(compacts.length).toBe(1)
  expect(submits).toEqual([])
  expect(state.chain).toBe(MAX_CHAIN)
  expect(readJson(seen, INFLIGHT).verdict).toBe('vetoed: vetoed by another hook')
  expect(readJson(seen, INFLIGHT).consumed).toBe(true)
})

test('M2 at the cap with a future wake and a REFUSED compaction: verdict as today, zero submits, count unchanged', ON, async () => {
  const { seen, submits, compacts, state } = await oneRound({ wake_for: iso(T0 + 5 * MIN) }, { compact: 'reject' })
  expect(compacts.length).toBe(1)
  expect(submits).toEqual([])
  expect(state.chain).toBe(MAX_CHAIN)
  expect(readJson(seen, INFLIGHT).verdict).toContain('refused: ')
  expect(readJson(seen, INFLIGHT).consumed).toBe(true)
})

test('M1 a wake exactly at the two-hour bound counts', ON, async () => {
  const { seen, submits, compacts, state } = await oneRound({ wake_for: iso(T0 + MAX_WAKE_AHEAD_MS) })
  expect(compacts.length).toBe(1)
  expect(submits).toEqual([])
  expect(state.chain).toBe(MAX_CHAIN)
  expect(readJson(seen, INFLIGHT).verdict).toBe('compacted')
})

const NOT_ARMED: [string, Record<string, unknown>][] = [
  ['a past wake', { wake_for: iso(T0 - 5 * MIN) }],
  ['a wake EQUAL to now', { wake_for: iso(T0) }],
  ['no wake at all', {}],
  ['a malformed string', { wake_for: 'tomorrow at noon' }],
  ['an empty string', { wake_for: '' }],
  ['a number', { wake_for: T0 + 5 * MIN }],
  ['null', { wake_for: null }],
  ['a wake 2h01m ahead', { wake_for: iso(T0 + MAX_WAKE_AHEAD_MS + MIN) }],
  ['a loop marker alone (loop: true, no wake)', { loop: true }],
  ['a loop marker with a past wake', { loop: true, wake_for: iso(T0 - MIN) }],
]

for (const [name, over] of NOT_ARMED) {
  test(`M2 at the cap with ${name}: refused exactly as now (no compact, deny verdict, no submit, count unchanged)`, ON, async () => {
    const { seen, logs, submits, compacts, state } = await oneRound(over)
    expect(compacts).toEqual([])
    expect(submits).toEqual([])
    expect(state.chain).toBe(MAX_CHAIN)
    expect(readJson(seen, INFLIGHT).verdict).toBe(DENIED)
    expect(readJson(seen, INFLIGHT).consumed).toBe(true)
    expect(logs.filter(l => l.includes('budget reached') && l.includes('not run')).length).toBe(1)
  })
}

for (const [name, wake] of [
  ['a past wake', iso(T0 - 5 * MIN)],
  ['a future wake', iso(T0 + 5 * MIN)],
] as const) {
  test(`M3 below the cap with ${name}: one continuation, count +1, as today`, ON, async () => {
    const { seen, submits, compacts, state } = await oneRound({ wake_for: wake }, {}, 1)
    expect(compacts.length).toBe(1)
    expect(submits.length).toBe(1)
    expect(state.chain).toBe(2)
    expect(readJson(seen, INFLIGHT).verdict).toBe('compacted')
  })
}

test('M3 below the cap with no wake key: one continuation, count +1', ON, async () => {
  const { submits, state } = await oneRound({}, {}, 0)
  expect(submits.length).toBe(1)
  expect(state.chain).toBe(1)
})

test('M4 the stale-request path is untouched: a stale request with a future wake at the cap compacts nothing', ON, async () => {
  const { seen, compacts, submits } = await oneRound({ requested_at: iso(T0 - 31 * MIN), wake_for: iso(T0 + 5 * MIN) })
  expect(compacts).toEqual([])
  expect(submits).toEqual([])
  expect(readJson(seen, REQUEST).verdict).toBe('dropped: stale or malformed request')
})

test('the failed in-flight write at the cap with a future wake is untouched: nothing compacted, nothing submitted, `turn budget reached`', ON, async () => {
  const { logs, submits, compacts, state } = await oneRound({ wake_for: iso(T0 + 5 * MIN) }, { failWriteTo: 'inflight' })
  expect(compacts).toEqual([])
  expect(submits).toEqual([])
  expect(logs.filter(l => l.includes('turn budget reached')).length).toBe(1)
  expect(state.chain).toBe(MAX_CHAIN)
})

test('M2 through the engine rig: three continuations, then a fourth request with a future wake compacts and submits nothing', ON, async ($, on) => {
  const { seen, clock } = rig(on)
  await $.session.start(START)
  const mine = () => seen.submits.filter(t => t.startsWith('engram-compaction continuation: '))
  for (let i = 1; i <= 3; i++) {
    await seedRequest(seen)
    await $.turn.complete(COMPLETE)
    await clock.settle()
    expect(mine().length).toBe(i)
  }
  await seedRequest(seen, { wake_for: iso(T0 + 5 * MIN) })
  await $.turn.complete(COMPLETE)
  await clock.settle()
  expect(seen.compactCalls.length).toBe(4)
  expect(mine().length).toBe(3)
  expect(readJson(seen, INFLIGHT).verdict).toBe('compacted')
  // the count did not move: the next request with no wake is still denied
  await seedRequest(seen)
  await $.turn.complete(COMPLETE)
  await clock.settle()
  expect(seen.compactCalls.length).toBe(4)
  expect(readJson(seen, INFLIGHT).verdict).toBe(DENIED)
})
