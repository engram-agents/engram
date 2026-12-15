// Cells for the turn budget, the one-argument submit and the outcome table (part of #4426, amendment).
import { expect, test } from 'claude-code/testing'
import { MAX_CHAIN, continuationText, newState, wake } from './compaction.ts'
import { COMPLETE, INFLIGHT, ON, REQUEST, START, readJson, rig, seedRequest } from './kit.ts'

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

test('R1 repeated denied requests do not change the counter and are not continuations', ON, async ($, on) => {
  const { seen, clock } = rig(on)
  await $.session.start(START)
  for (let i = 0; i < 6; i++) await round($, seen, clock)
  expect(mine(seen).length).toBe(3)
  expect(seen.compactCalls.length).toBe(3)
  await prompt($, { kind: 'composer' })
  for (let i = 0; i < 4; i++) await round($, seen, clock)
  expect(mine(seen).length).toBe(6)
  expect(seen.compactCalls.length).toBe(6)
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
