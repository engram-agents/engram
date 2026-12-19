// Cells for the registration and the tool.call half (#4327 PR-A). Contract-first: written
// before selfreload.ts / register.ts existed.
//   C1 off unless enabled === true   C2 enum   C3 one pending   C4 extra keys
//   C11 status   C12 the command map   C21 sub-agent identity
import { expect, test } from 'claude-code/testing'
import { register } from './register.ts'
import { COMMANDS, STEP_NAMES } from './selfreload.ts'
import { COMPLETE, DIGEST, EH, ON, PASS, REF, START, callStep, resultText, rig, rows, seedUpdateOk, typed } from './kit.ts'

const ENUM_TEXT = 'update | reload | replace | status'

// ---------------------------------------------------------------- C1: off registers nothing

for (const [label, value] of [
  ['false', false],
  ['absent', undefined],
] as const) {
  test(`C1 enabled = ${label} registers nothing at all`, { options: { enabled: value as never } }, async ($, on) => {
    const { seen } = rig(on, { gate: PASS })
    await $.session.start(START)
    expect(seen.tools.length).toBe(0)
    // a call to the tool's name goes straight to the engine: no hook of ours stands in front of it
    const r = await callStep($, 'update')
    expect(r.result).toBe('engine-answer')
    expect(seen.engineToolCalls).toBe(1)
    await $.turn.complete(COMPLETE)
    await typed($)
    expect(seen.processCalls.length).toBe(0)
    expect(seen.commandCalls.length).toBe(0)
    expect(seen.submits.length).toBe(0)
    expect(seen.writes.size).toBe(0)
  })
}

// The harness refuses a non-boolean `enabled` before the module loads (the manifest types it), so the
// register function itself is called here with a counting `on`: anything but a real `true` adds no hook.
for (const [label, value] of [
  ['the string "true"', 'true'],
  ['the number 1', 1],
  ['null', null],
  ['the string "false"', 'false'],
  ['an empty object', {}],
  ['an array', [true]],
  ['absent', undefined],
  ['false', false],
] as const) {
  test(`C1 register() with enabled = ${label} registers nothing at all`, async () => {
    let registered = 0
    const counting = (() => {
      registered += 1
      return { catch: () => undefined }
    }) as never
    register(counting, { enabled: value } as never)
    expect(registered).toBe(0)
  })
}

test('C1 control: register() with enabled = true does register hooks', async () => {
  let registered = 0
  const counting = (() => {
    registered += 1
    return { catch: () => undefined }
  }) as never
  register(counting, { enabled: true } as never)
  expect(registered).toBe(4)
})

test('C1 enabled = true registers the tool at session start', ON, async ($, on) => {
  const { seen } = rig(on)
  expect(seen.tools.length).toBe(0)
  await $.session.start(START)
  expect(seen.tools.length).toBe(1)
})

// ---------------------------------------------------------------- the tool's shape

test('the one tool is selfreload_step with a closed enum, no extra keys, not deferred', ON, async ($, on) => {
  const { seen } = rig(on)
  await $.session.start(START)
  expect(seen.tools.length).toBe(1)
  const t = seen.tools[0]!
  expect(t.name).toBe('selfreload_step')
  expect(t.isDeferred).toBe(false)
  expect(t.inputSchema).toEqual({
    type: 'object',
    properties: { step: { type: 'string', enum: ['update', 'reload', 'replace', 'status'] } },
    required: ['step'],
    additionalProperties: false,
  })
  expect(t.description.length).toBeGreaterThan(40)
})

test('a failed tool registration does not break the session (the hook is still safe)', { options: { enabled: true } }, async ($, on) => {
  const { seen } = rig(on, { registerThrows: true })
  await $.session.start(START)
  const out = await $.turn.complete(COMPLETE)
  expect(out.text).toBe('done')
  expect(seen.logs.some(l => l.includes('engram-selfreload'))).toBe(true)
})

// ---------------------------------------------------------------- C12: the command map

test('C12 the command map is exactly the three literal entries', async () => {
  expect(Object.keys(COMMANDS).sort()).toEqual(['reload', 'replace', 'update'])
  expect(COMMANDS.update).toEqual({ command: 'plugin', args: 'marketplace update engram-local' })
  expect(COMMANDS.reload).toEqual({ command: 'reload-plugins', args: '--force' })
  expect(COMMANDS.replace).toEqual({ command: 'mcp', args: 'reconnect all' })
  expect(Object.keys(COMMANDS).length).toBe(3)
  expect([...STEP_NAMES]).toEqual(['update', 'reload', 'replace', 'status'])
})

// ---------------------------------------------------------------- C2: not in the enum

for (const bad of ['bogus', '', 'UPDATE', 'update ', ' update', 'constructor', '__proto__', 'toString', 5, null, true, ['update'], { a: 1 }]) {
  test(`C2 step ${JSON.stringify(bad)} is denied, naming the enum, and queues nothing`, { options: { enabled: true } }, async ($, on) => {
    const { seen } = rig(on, { gate: PASS })
    await $.session.start(START)
    const r = await callStep($, bad)
    expect(r.deny).toBeDefined()
    expect(r.deny!).toContain(ENUM_TEXT)
    await $.turn.complete(COMPLETE)
    expect(seen.commandCalls.length).toBe(0)
    expect(seen.processCalls.length).toBe(0)
    expect(seen.submits.length).toBe(0)
  })
}

test('C2 a call with no step at all is denied', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  await $.session.start(START)
  const r = (await $.tool.call({ tool: 'mcp__engram-selfreload__selfreload_step' } as never)) as { deny?: string }
  expect(r.deny).toContain(ENUM_TEXT)
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(0)
})

// ---------------------------------------------------------------- C4: extra keys

for (const extra of [{ command: 'rm -rf /' }, { args: '--x' }, { step2: 'reload' }, { __proto__x: 1 }, { requestMeta: 'x', foo: 1 }]) {
  test(`C4 an extra key ${JSON.stringify(Object.keys(extra))} beside a valid step is denied and queues nothing`, { options: { enabled: true } }, async ($, on) => {
    const { seen } = rig(on, { gate: PASS })
    await $.session.start(START)
    for (const step of ['update', 'reload', 'replace', 'reconnect', 'status']) {
      const r = await callStep($, step, extra)
      expect(r.deny).toBeDefined()
    }
    await $.turn.complete(COMPLETE)
    expect(seen.commandCalls.length).toBe(0)
    expect(seen.processCalls.length).toBe(0)
  })
}

// ---------------------------------------------------------------- C3: one pending step

test('C3 a second step while one is pending is denied, naming the pending one', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  await $.session.start(START)
  const first = await callStep($, 'update')
  expect(first.deny).toBeUndefined()
  const second = await callStep($, 'reload')
  expect(second.deny).toBeDefined()
  expect(second.deny!).toContain('update')
  // the pending one is still the one that runs, once
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls).toEqual([{ command: 'plugin', args: 'marketplace update engram-local' }])
})

test('C3 the same step twice is also denied', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  await $.session.start(START)
  await callStep($, 'update')
  const again = await callStep($, 'update')
  expect(again.deny!).toContain('update')
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(1)
})

test('C3 after the pending step ran the slot is free again', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  await $.session.start(START)
  await callStep($, 'update')
  await $.turn.complete(COMPLETE)
  const next = await callStep($, 'reload')
  expect(next.deny).toBeUndefined()
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.map(c => c.command)).toEqual(['plugin', 'reload-plugins'])
})

test('a queued step runs nothing inside the tool call itself', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  seedUpdateOk(seen)
  await $.session.start(START)
  const r = await callStep($, 'reload')
  expect(r.deny).toBeUndefined()
  expect(typeof r.result).toBe('string')
  expect(seen.commandCalls.length).toBe(0)
  expect(seen.submits.length).toBe(0)
})

// ---------------------------------------------------------------- C21: sub-agent identity

for (const step of ['update', 'reload', 'replace', 'reconnect', 'status']) {
  test(`C21 a call carrying a sub-agent identity is denied (${step}), with the reason`, ON, async ($, on) => {
    const { seen } = rig(on, { gate: PASS })
    await $.session.start(START)
    const r = await callStep($, step, { agentId: 'agent-7' })
    expect(r.deny).toBeDefined()
    expect(r.deny!.toLowerCase()).toContain('sub-agent')
    expect(seen.processCalls.length).toBe(0)
    await $.turn.complete(COMPLETE)
    expect(seen.commandCalls.length).toBe(0)
  })
}

test('C21 a refused sub-agent call does not block the main loop afterwards', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  await $.session.start(START)
  await callStep($, 'update', { agentId: 'agent-7' })
  const r = await callStep($, 'update')
  expect(r.deny).toBeUndefined()
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(1)
})

// ---------------------------------------------------------------- C11: status

test('C11 status reports only what the mod minted, and reads no configuration', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  await $.session.start(START)
  // a baseline of what the mod has touched so far
  const before = { read: seen.touched.read.length, env: seen.touched.env.length, list: seen.touched.list.length, process: seen.touched.process, writes: seen.writes.size }
  const r = await callStep($, 'status')
  expect(r.deny).toBeUndefined()
  const s = JSON.parse(resultText(r))
  expect(Object.keys(s).sort()).toEqual(['enabled', 'last', 'lost_rows', 'steps'])
  expect(s.enabled).toBe(true)
  expect(s.last).toEqual([])
  expect(s.lost_rows).toBe(0)
  expect(seen.touched.read.length).toBe(before.read)
  expect(seen.touched.list.length).toBe(before.list)
  expect(seen.touched.process).toBe(before.process)
  expect(seen.writes.size).toBe(before.writes)
  expect(seen.commandCalls.length).toBe(0)
})

test('C11 status after a run names the step, outcome, and the ref and digest pair', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  await $.session.start(START)
  await callStep($, 'update')
  await $.turn.complete(COMPLETE)
  const readsBefore = seen.touched.read.length
  const processBefore = seen.touched.process
  const s = JSON.parse(resultText(await callStep($, 'status')))
  expect(s.last.length).toBe(1)
  expect(s.last[0]).toEqual({
    step: 'update',
    outcome: 'ok',
    ref: REF,
    digest: DIGEST,
    annotation_digest: 'c'.repeat(64),
    state: 'green',
    tester: null,
    signer: 'holder-a',
    helper: `${EH}/marketplace/plugins/engram/tools/engram-selfreload/bin/selfreload_check.py`,
  })
  expect(seen.touched.read.length).toBe(readsBefore)
  expect(seen.touched.process).toBe(processBefore)
})

test('C11 status does not take the pending slot and is allowed while one is pending', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  await $.session.start(START)
  await callStep($, 'update')
  const r = await callStep($, 'status')
  expect(r.deny).toBeUndefined()
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(1)
})

test('C11 status writes no row (only commands the mod ran leave rows)', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  await $.session.start(START)
  await callStep($, 'status')
  expect(rows(seen).length).toBe(0)
})
