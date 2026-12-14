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
import { expect, test } from 'claude-code/testing'
import { COMPLETE, PASS, SESSION, START, callStep, rig, rows, seedRow } from './kit.ts'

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
  seedRow(seen, '99999999999999-00001-update', UPDATE_OK)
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
