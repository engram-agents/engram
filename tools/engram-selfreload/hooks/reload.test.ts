// Cells for the reload step's own record gate (#4327, the reload-step PR; Aleph's ruling b). Contract-first.
//   R-a reload with no update row in the record is refused, and a row says so
//   R-b reload after a FAILED update is refused
//   R-c a second reload after one ok update is refused (the update is spent after one use)
//   R-d an ok update recorded for a DIFFERENT session does not count
//   R-e the happy path: one ok update in this session lets exactly one reload through, literally
//   R-f a refused reload row does not spend the update; a reload that ran and failed does
//   R-g a later failed update takes the grant away (fail closed)
//   R-h the content check still runs for a granted reload (the record is one more door, not a replacement)
//   R-i the helper's refusal comes first: its reason, not the record's, reaches the agent
//   R-j the session must equal the running one: a prefix of it, or an extension of it, is another session
//   R-k a reload that timed out spends the update; an update that timed out takes the grant away
//   R-l an update row with no outcome, or a refused or dropped one, opens nothing; after an ok update it takes nothing away
//   R-m rows are read in file-name order, not in the order they were written
//   R-n a row that cannot be parsed refuses (fail closed), whatever session it names
//   R-o two updates in a row allow one reload, not two
//   R-p an ok update after a failed one grants the reload (only a LATER failure revokes)
//   R-q a reconnect row does not spend the reload grant
//   R-r a reload whose row could not be written still spends the grant, and a new ok update opens it again
//   R-s a reload that ERRORED with its row lost still spends the grant (the spend is for a reload that ran, not only an ok one)
//   R-t a reload that TIMED OUT with its row lost still spends the grant
import { expect, test } from 'claude-code/testing'
import { STEP_TIMEOUT_MS } from './selfreload.ts'
import { COMPLETE, PASS, ROWS, SESSION, START, callStep, rig, rows, seedRow } from './kit.ts'

const ON = { options: { enabled: true } }
const UPDATE_OK = { session_id: SESSION, step: 'update', outcome: 'ok' }

test('R-a reload with no update row is refused, nothing runs, and a row says so', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  await $.session.start(START)
  const r = await callStep($, 'reload')
  expect(r.deny).toBeDefined()
  expect(r.deny!).toContain('reload')
  expect(r.deny!).toContain('update')
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(0)
  const written = rows(seen)
  expect(written.length).toBe(1)
  expect(written[0]!.step).toBe('reload')
  expect(written[0]!.outcome).toBe('refused')
  expect(written[0]!.helper).toContain('/tools/engram-selfreload/bin/selfreload_check.py') // the helper ran first; the row names it
})

test('R-b reload after a failed update is refused', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  seedRow(seen, '00000000000001-00001-update', { ...UPDATE_OK, outcome: 'error' })
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeDefined()
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(0)
})

test('R-c a second reload after one ok update is refused', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  seedRow(seen, '00000000000001-00001-update', UPDATE_OK)
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeUndefined()
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(1)
  expect((await callStep($, 'reload')).deny).toBeDefined()
  // an update that really runs (and writes its own ok row) allows one more; a row put on disk by hand does not reopen it
  seedRow(seen, '99999999999999-00001-update', UPDATE_OK)
  expect((await callStep($, 'reload')).deny).toBeDefined()
  expect((await callStep($, 'update')).deny).toBeUndefined()
  await $.turn.complete(COMPLETE)
  expect((await callStep($, 'reload')).deny).toBeUndefined()
})

test('R-d an ok update recorded for another session does not count', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  seedRow(seen, '00000000000001-00001-update', { ...UPDATE_OK, session_id: 'someone-else' })
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeDefined()
})

test('R-e one ok update in this session lets exactly one reload through, literally', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  seedRow(seen, '00000000000001-00001-update', UPDATE_OK)
  await $.session.start(START)
  const r = await callStep($, 'reload')
  expect(r.deny).toBeUndefined()
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls).toEqual([{ command: 'reload-plugins', args: '--force' }])
  const reload = rows(seen).filter(x => x.step === 'reload')
  expect(reload.length).toBe(1)
  expect(reload[0]!.outcome).toBe('ok')
})

test('R-f a refused reload row does not spend the update; a reload that ran and failed does', ON, async ($, on) => {
  const a = rig(on, { gate: PASS })
  seedRow(a.seen, '00000000000001-00001-update', UPDATE_OK)
  seedRow(a.seen, '00000000000002-00001-reload', { session_id: SESSION, step: 'reload', outcome: 'refused' })
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeUndefined()
})

test('R-f2 a reload that ran and failed still spends the update', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  seedRow(seen, '00000000000001-00001-update', UPDATE_OK)
  seedRow(seen, '00000000000002-00001-reload', { session_id: SESSION, step: 'reload', outcome: 'error' })
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeDefined()
})

test('R-g an ok update followed by a failed update takes the grant away', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  seedRow(seen, '00000000000001-00001-update', UPDATE_OK)
  seedRow(seen, '00000000000002-00001-update', { ...UPDATE_OK, outcome: 'error' })
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeDefined()
})

test('R-h a granted reload still stops at a refused content check', ON, async ($, on) => {
  const { seen } = rig(on, { gate: { exitCode: 1, stderr: 'selfreload_check: refused: no pinned key fingerprint is set' } })
  seedRow(seen, '00000000000001-00001-update', UPDATE_OK)
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeDefined()
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(0)
})

test('R-i the helper refusing wins over the missing record: its reason is the one the agent reads', ON, async ($, on) => {
  const { seen } = rig(on, { gate: { exitCode: 1, stderr: 'selfreload_check: refused: no pinned key fingerprint is set' } })
  await $.session.start(START)
  const r = await callStep($, 'reload')
  expect(r.deny).toContain('no pinned key fingerprint')
  expect(seen.processCalls.length).toBe(1)
})

for (const [label, other] of [['a prefix of', SESSION.slice(0, -1)], ['an extension of', `${SESSION}-2`]] as const) {
  test(`R-j a session id that is ${label} the running one is another session`, ON, async ($, on) => {
    const { seen } = rig(on, { gate: PASS })
    seedRow(seen, '00000000000001-00001-update', { ...UPDATE_OK, session_id: other })
    await $.session.start(START)
    expect((await callStep($, 'reload')).deny).toBeDefined()
  })
}

test('R-k a reload that timed out spends the update; an update that timed out takes the grant away', ON, async ($, on) => {
  const a = rig(on, { gate: PASS })
  seedRow(a.seen, '00000000000001-00001-update', UPDATE_OK)
  seedRow(a.seen, '00000000000002-00001-reload', { session_id: SESSION, step: 'reload', outcome: 'timeout' })
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeDefined()
})

test('R-k2 an ok update followed by an update that timed out grants nothing', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  seedRow(seen, '00000000000001-00001-update', UPDATE_OK)
  seedRow(seen, '00000000000002-00001-update', { ...UPDATE_OK, outcome: 'timeout' })
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeDefined()
})

for (const odd of [{ step: 'update', session_id: SESSION }, { ...UPDATE_OK, outcome: 'refused' }, { ...UPDATE_OK, outcome: 'dropped' }]) {
  test(`R-l an update row of outcome ${String((odd as { outcome?: string }).outcome)} opens nothing, and after an ok update takes nothing away`, ON, async ($, on) => {
    const a = rig(on, { gate: PASS })
    seedRow(a.seen, '00000000000001-00001-update', odd)
    await $.session.start(START)
    expect((await callStep($, 'reload')).deny).toBeDefined()
  })
  test(`R-l2 after an ok update, a later update row of outcome ${String((odd as { outcome?: string }).outcome)} takes nothing away`, ON, async ($, on) => {
    const { seen } = rig(on, { gate: PASS })
    seedRow(seen, '00000000000001-00001-update', UPDATE_OK)
    seedRow(seen, '00000000000002-00001-update', odd)
    await $.session.start(START)
    expect((await callStep($, 'reload')).deny).toBeUndefined()
  })
}

test('R-m rows are read in file-name order, not in the order they were written', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  // written update first, reload second; by name the reload comes FIRST, so the update is the later row and grants
  seedRow(seen, '00000000000002-00001-update', UPDATE_OK)
  seedRow(seen, '00000000000001-00001-reload', { session_id: SESSION, step: 'reload', outcome: 'ok' })
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeUndefined()
})

test('R-n a row that cannot be parsed refuses, even though an ok update is on record', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  seedRow(seen, '00000000000001-00001-update', UPDATE_OK)
  seen.writes.set(`${ROWS}/00000000000002-00001-junk.json`, 'this is not json\n')
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeDefined()
})

test('R-n2 a row that parses to something that is not an object refuses', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  seedRow(seen, '00000000000001-00001-update', UPDATE_OK)
  seen.writes.set(`${ROWS}/00000000000002-00001-junk.json`, 'null\n')
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeDefined()
})

test('R-o two updates in a row allow one reload, not two', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  seedRow(seen, '00000000000001-00001-update', UPDATE_OK)
  seedRow(seen, '00000000000002-00001-update', UPDATE_OK)
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeUndefined()
  await $.turn.complete(COMPLETE)
  expect((await callStep($, 'reload')).deny).toBeDefined()
})

test('R-o2 on the record alone (a fresh process): two updates then one reload that ran leave nothing to spend', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  seedRow(seen, '00000000000001-00001-update', UPDATE_OK)
  seedRow(seen, '00000000000002-00001-update', UPDATE_OK)
  seedRow(seen, '00000000000003-00001-reload', { session_id: SESSION, step: 'reload', outcome: 'ok' })
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeDefined()
})

test('R-p an ok update after a failed one grants the reload', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  seedRow(seen, '00000000000001-00001-update', { ...UPDATE_OK, outcome: 'error' })
  seedRow(seen, '00000000000002-00001-update', UPDATE_OK)
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeUndefined()
})

test('R-q a reconnect row does not spend the reload grant', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  seedRow(seen, '00000000000001-00001-update', UPDATE_OK)
  seedRow(seen, '00000000000002-00001-reconnect', { session_id: SESSION, step: 'reconnect', outcome: 'ok' })
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeUndefined()
})

test('R-r a reload whose row could not be written still spends the grant; a new ok update opens it again', ON, async ($, on) => {
  const { seen, ctl } = rig(on, { gate: PASS })
  seedRow(seen, '00000000000001-00001-update', UPDATE_OK)
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeUndefined()
  ctl.failWrites = 'all'
  await $.turn.complete(COMPLETE)
  ctl.failWrites = undefined
  expect(seen.commandCalls.length).toBe(1)
  expect(rows(seen).filter(r => r.step === 'reload').length).toBe(0) // the row really was lost
  expect((await callStep($, 'reload')).deny).toBeDefined()
  // an update that runs ok in this process writes its own row and opens the grant again
  expect((await callStep($, 'update')).deny).toBeUndefined()
  await $.turn.complete(COMPLETE)
  expect((await callStep($, 'reload')).deny).toBeUndefined()
})

test('R-s a reload that errored with its row lost still spends the grant; a new ok update opens it again', ON, async ($, on) => {
  const { seen, ctl } = rig(on, { gate: PASS, command: 'throw' })
  seedRow(seen, '00000000000001-00001-update', UPDATE_OK)
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeUndefined()
  ctl.failWrites = 'all'
  await $.turn.complete(COMPLETE)
  ctl.failWrites = undefined
  expect(seen.commandCalls.length).toBe(1) // the command really ran (and threw)
  expect(rows(seen).filter(r => r.step === 'reload').length).toBe(0) // the row really was lost
  expect((await callStep($, 'reload')).deny).toBeDefined()
})

test('R-t a reload that timed out with its row lost still spends the grant', ON, async ($, on) => {
  const { seen, ctl, clock } = rig(on, { gate: PASS, command: 'hang' })
  seedRow(seen, '00000000000001-00001-update', UPDATE_OK)
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeUndefined()
  ctl.failWrites = 'all'
  const done = $.turn.complete(COMPLETE)
  await clock.advance(STEP_TIMEOUT_MS)
  await done
  ctl.failWrites = undefined
  expect(seen.commandCalls.length).toBe(1) // the command started and never returned
  expect(rows(seen).filter(r => r.step === 'reload').length).toBe(0) // the timeout row was lost
  expect((await callStep($, 'reload')).deny).toBeDefined()
})
