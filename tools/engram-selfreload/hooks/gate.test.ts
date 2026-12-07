// Cells for the two gates in front of a step (#4327 PR-A). Contract-first.
//   C6  update and reload run the content check first and refuse unless it exits 0
//   C17 reconnect needs the mod's own record of a gated memory-server stop, fail closed
import { expect, test } from 'claude-code/testing'
import { COMPLETE, EH, PASS, ROWS, SESSION, START, callStep, resultText, rig, rows, seedRow } from './kit.ts'

const ON = { options: { enabled: true } }
const REFUSE = { exitCode: 1, stderr: 'selfreload_check: refused: no pinned key fingerprint is set: update and reload are refused' }

// ---------------------------------------------------------------- C6

for (const step of ['update', 'reload']) {
  test(`C6 ${step} is refused with the helper's reason while the helper refuses, and a record row is written`, ON, async ($, on) => {
    const { seen } = rig(on, { gate: REFUSE })
    await $.session.start(START)
    const r = await callStep($, step)
    expect(r.deny).toBeDefined()
    expect(r.deny!).toContain('refused')
    expect(r.deny!).toContain('no pinned key fingerprint')
    // nothing was queued: the turn ends with no command and no continuation
    await $.turn.complete(COMPLETE)
    expect(seen.commandCalls.length).toBe(0)
    expect(seen.submits.length).toBe(0)
    const written = rows(seen)
    expect(written.length).toBe(1)
    expect(written[0]!.step).toBe(step)
    expect(written[0]!.outcome).toBe('refused')
    expect(written[0]!.reason).toContain('no pinned key fingerprint')
    expect(written[0]!.command).toBeNull()
  })

  test(`C6 ${step} runs the helper by argument vector, once, before anything else`, ON, async ($, on) => {
    const { seen } = rig(on, { gate: REFUSE })
    await $.session.start(START)
    await callStep($, step)
    expect(seen.processCalls.length).toBe(1)
    const argv = seen.processCalls[0]!
    expect(argv.length).toBe(4)
    expect(argv[0]).toBe('python3')
    expect(argv[1]!.endsWith('/bin/selfreload_check.py')).toBe(true)
    expect(argv[2]).toBe('gate')
    expect(argv[3]).toBe(step)
    // the helper ran before any command, any submit
    expect(seen.events.findIndex(e => e.startsWith('process:'))).toBe(0)
  })
}

test('C6 the shipped state: update and reload are refused every time, every call', ON, async ($, on) => {
  const { seen } = rig(on) // the default helper answer is the shipped refusal
  await $.session.start(START)
  for (let i = 0; i < 4; i++) {
    expect((await callStep($, i % 2 ? 'update' : 'reload')).deny).toContain('refused')
  }
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(0)
  expect(rows(seen).length).toBe(4)
})

test('C6 a helper that cannot run (python missing) refuses; it never passes by default', ON, async ($, on) => {
  const { seen } = rig(on, { gate: 'throw' })
  await $.session.start(START)
  const r = await callStep($, 'update')
  expect(r.deny).toBeDefined()
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(0)
  expect(rows(seen)[0]!.outcome).toBe('refused')
})

for (const code of [1, 2, 3, 127, 255]) {
  test(`C6 a helper exit of ${code} refuses`, ON, async ($, on) => {
    const { seen } = rig(on, { gate: { exitCode: code, stdout: 'ref=aa\ndigest=bb\n' } })
    await $.session.start(START)
    expect((await callStep($, 'reload')).deny).toBeDefined()
    await $.turn.complete(COMPLETE)
    expect(seen.commandCalls.length).toBe(0)
  })
}

test('C6 exit 0 without a ref and digest pair is refused (the record needs both)', ON, async ($, on) => {
  const { seen } = rig(on, { gate: { exitCode: 0, stdout: 'ok\n' } })
  await $.session.start(START)
  expect((await callStep($, 'update')).deny).toBeDefined()
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(0)
})

test('C6 only exit 0 with the pair queues the step; the pair rides on the row', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  await $.session.start(START)
  const r = await callStep($, 'update')
  expect(r.deny).toBeUndefined()
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls).toEqual([{ command: 'plugin', args: 'marketplace update engram-local' }])
  const row = rows(seen).at(-1)!
  expect(row.ref).toBe('aaaa1111')
  expect(row.digest).toBe('bbbb2222')
})

test('C6 a very long helper reason is cut before it reaches the model', ON, async ($, on) => {
  const { seen } = rig(on, { gate: { exitCode: 1, stderr: 'x'.repeat(5000) } })
  await $.session.start(START)
  const r = await callStep($, 'update')
  expect(r.deny!.length).toBeLessThan(500)
  expect(JSON.stringify(rows(seen)[0]).length).toBeLessThan(1500)
})

test('C6 status and reconnect do not run the content helper', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  await $.session.start(START)
  await callStep($, 'status')
  await callStep($, 'reconnect')
  expect(seen.processCalls.length).toBe(0)
})

// ---------------------------------------------------------------- C17: reconnect

const STOP = { session_id: SESSION, step: 'server-stop', outcome: 'ok' }

test('C17 reconnect with no record at all is refused, and a row says so', ON, async ($, on) => {
  const { seen } = rig(on)
  await $.session.start(START)
  const r = await callStep($, 'reconnect')
  expect(r.deny).toBeDefined()
  expect(r.deny!).toContain('reconnect')
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(0)
  const written = rows(seen)
  expect(written.length).toBe(1)
  expect(written[0]!.step).toBe('reconnect')
  expect(written[0]!.outcome).toBe('refused')
})

test('C17 a gated server stop in this session lets one reconnect through, literally', ON, async ($, on) => {
  const { seen } = rig(on)
  seedRow(seen, '00000000000001-00001-server-stop', STOP)
  await $.session.start(START)
  const r = await callStep($, 'reconnect')
  expect(r.deny).toBeUndefined()
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls).toEqual([{ command: 'mcp', args: 'reconnect all' }])
})

test('C17 after a reconnect ran, a second one needs a new stop', ON, async ($, on) => {
  const { seen } = rig(on)
  seedRow(seen, '00000000000001-00001-server-stop', STOP)
  await $.session.start(START)
  expect((await callStep($, 'reconnect')).deny).toBeUndefined()
  await $.turn.complete(COMPLETE)
  expect((await callStep($, 'reconnect')).deny).toBeDefined()
  seedRow(seen, '99999999999999-00001-server-stop', STOP)
  expect((await callStep($, 'reconnect')).deny).toBeUndefined()
})

test('C17 a stop recorded for another session does not count', ON, async ($, on) => {
  const { seen } = rig(on)
  seedRow(seen, '00000000000001-00001-server-stop', { ...STOP, session_id: 'someone-else' })
  await $.session.start(START)
  expect((await callStep($, 'reconnect')).deny).toBeDefined()
})

test('C17 a stop row that did not succeed does not count', ON, async ($, on) => {
  const { seen } = rig(on)
  seedRow(seen, '00000000000001-00001-server-stop', { ...STOP, outcome: 'error' })
  await $.session.start(START)
  expect((await callStep($, 'reconnect')).deny).toBeDefined()
})

test('C17 a refused reconnect row does not use up the stop', ON, async ($, on) => {
  const { seen } = rig(on)
  seedRow(seen, '00000000000001-00001-reconnect', { session_id: SESSION, step: 'reconnect', outcome: 'refused' })
  seedRow(seen, '00000000000002-00001-server-stop', STOP)
  await $.session.start(START)
  expect((await callStep($, 'reconnect')).deny).toBeUndefined()
})

test('C17 a failed reconnect attempt still uses up the stop', ON, async ($, on) => {
  const { seen } = rig(on)
  seedRow(seen, '00000000000001-00001-server-stop', STOP)
  seedRow(seen, '00000000000002-00001-reconnect', { session_id: SESSION, step: 'reconnect', outcome: 'error' })
  await $.session.start(START)
  expect((await callStep($, 'reconnect')).deny).toBeDefined()
})

test('C17 fail closed: an unparsable row anywhere refuses', ON, async ($, on) => {
  const { seen } = rig(on)
  seedRow(seen, '00000000000001-00001-server-stop', STOP)
  seen.writes.set(`${ROWS}/00000000000002-00001-garbage.json`, '{ not json')
  await $.session.start(START)
  expect((await callStep($, 'reconnect')).deny).toBeDefined()
})

test('C17 fail closed: no ENGRAM_HOME and no HOME refuses', { options: { enabled: true } }, async ($, on) => {
  const { seen } = rig(on, { env: {} })
  seen.writes.set(`${ROWS}/00000000000001-00001-server-stop.json`, JSON.stringify(STOP))
  await $.session.start(START)
  expect((await callStep($, 'reconnect')).deny).toBeDefined()
})

test('C17 HOME alone falls back to $HOME/.engram', ON, async ($, on) => {
  const { seen } = rig(on, { env: { HOME: '/home/u' } })
  seen.writes.set('/home/u/.engram/selfreload/rows/00000000000001-00001-server-stop.json', JSON.stringify(STOP))
  await $.session.start(START)
  expect((await callStep($, 'reconnect')).deny).toBeUndefined()
})

test('C17 fail closed: a session id that cannot be read refuses', ON, async ($, on) => {
  const { seen } = rig(on, { idThrows: true })
  seedRow(seen, '00000000000001-00001-server-stop', STOP)
  await $.session.start(START)
  expect((await callStep($, 'reconnect')).deny).toBeDefined()
})

test('C17 fail closed: a record directory that cannot be listed refuses', ON, async ($, on) => {
  const { seen } = rig(on, { listThrows: true })
  seedRow(seen, '00000000000001-00001-server-stop', STOP)
  await $.session.start(START)
  expect((await callStep($, 'reconnect')).deny).toBeDefined()
})

test('C17 the mod never stops the server itself: no step but the three literal commands ever runs', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  seedRow(seen, '00000000000001-00001-server-stop', STOP)
  await $.session.start(START)
  for (const step of ['update', 'reload', 'reconnect']) {
    await callStep($, step)
    await $.turn.complete(COMPLETE)
  }
  for (const c of seen.commandCalls) expect(['plugin', 'reload-plugins', 'mcp']).toContain(c.command)
  expect(seen.commandCalls.map(c => `${c.command} ${c.args}`)).toEqual([
    'plugin marketplace update engram-local',
    'reload-plugins --force',
    'mcp reconnect all',
  ])
  void EH
  void resultText
})
