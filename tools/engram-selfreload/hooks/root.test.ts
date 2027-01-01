// Cells for the helper's root (#4327, the first live step on the tester seat, 2026-12-13). Contract-first.
//   The mod runs the helper from the INSTALLED plugin tree (`<home>/marketplace/plugins/engram/tools/engram-selfreload/bin`),
//   never from the folder the harness loaded the mod from (a cache copy can differ from the digested tree). It tells the
//   helper its own root with `--mod-root`; the helper refuses when that is not the installed mod folder. The row and `status`
//   carry the helper path that ran. The `update` row names the reload the harness performs by itself.
import { expect, test } from 'claude-code/testing'
import { TOOL_SPEC } from './selfreload.ts'
import { COMPLETE, EH, PASS, PASS_TAGGED, START, callStep, rig, rows, seedUpdateOk } from './kit.ts'

const ON = { options: { enabled: true } }
const HELPER_AT = (home: string) => `${home}/marketplace/plugins/engram/tools/engram-selfreload/bin/selfreload_check.py`
const REFUSE = { exitCode: 1, stderr: 'selfreload_check: refused: the mod runs from a cache copy' }

for (const step of ['update', 'reload'] as const) {
  test(`R1 ${step} runs the helper at its installed position, with the mod's own root as --mod-root, at the request and again at run time`, ON, async ($, on) => {
    const { seen } = rig(on, { gate: PASS })
    if (step === 'reload') seedUpdateOk(seen)
    await $.session.start(START)
    await callStep($, step)
    await $.turn.complete(COMPLETE)
    expect(seen.processCalls.length).toBe(2)
    for (const argv of seen.processCalls) {
      expect(argv.length).toBe(8)
      expect(argv[0]).toBe('python3')
      expect(argv[1]).toBe(HELPER_AT(EH))
      expect(argv.slice(2, 6)).toEqual(['gate', step, '--seat-home', EH])
      expect(argv[6]).toBe('--mod-root')
      expect(argv[7]!.endsWith('/tools/engram-selfreload')).toBe(true)
    }
  })
}

test('R2 the helper path follows the seat home the mod resolved (trailing slashes trimmed), not the mod root', ON, async ($, on) => {
  const { seen } = rig(on, { env: { ENGRAM_HOME: '/other/home//' }, gate: REFUSE })
  await $.session.start(START)
  await callStep($, 'update')
  expect(seen.processCalls[0]![1]).toBe(HELPER_AT('/other/home'))
  expect(seen.processCalls[0]![5]).toBe('/other/home')
})

test('R3 a refusal at the request keeps the helper path on the refused row, and the refusal text reaches the agent', ON, async ($, on) => {
  const { seen } = rig(on, { gate: REFUSE })
  await $.session.start(START)
  const r = await callStep($, 'update')
  expect(r.deny).toContain('the mod runs from a cache copy')
  const written = rows(seen)
  expect(written.length).toBe(1)
  expect(written[0]!.outcome).toBe('refused')
  expect(written[0]!.helper).toBe(HELPER_AT(EH))
})

test('R4 a run that passed writes the helper path on its row, and status shows it', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS_TAGGED })
  await $.session.start(START)
  await callStep($, 'update')
  await $.turn.complete(COMPLETE)
  const written = rows(seen)
  expect(written.length).toBe(1)
  expect(written[0]!.outcome).toBe('ok')
  expect(written[0]!.helper).toBe(HELPER_AT(EH))
  const status = JSON.parse((await callStep($, 'status')).result!)
  expect(status.last[0].helper).toBe(HELPER_AT(EH))
})

test('R5 a refusal at run time keeps the helper path on its row too', ON, async ($, on) => {
  const { seen } = rig(on, { gate: [PASS, REFUSE] })
  await $.session.start(START)
  await callStep($, 'update')
  await $.turn.complete(COMPLETE)
  const written = rows(seen)
  expect(written.length).toBe(1)
  expect(written[0]!.outcome).toBe('refused')
  expect(written[0]!.helper).toBe(HELPER_AT(EH))
  const status = JSON.parse((await callStep($, 'status')).result!)
  expect(status.last[0].outcome).toBe('refused')
  expect(status.last[0].helper).toBe(HELPER_AT(EH))
})

const HARNESS_NOTE =
  'the harness reloads plugins by itself after a marketplace update; this row records the update only, and no row of this mod covers that reload'

test('R6 the update row says the harness reloads by itself, in words fixed in the source', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  await $.session.start(START)
  await callStep($, 'update')
  await $.turn.complete(COMPLETE)
  expect(rows(seen)[0]!.note).toBe(HARNESS_NOTE)
})

test('R7 no other row carries that note: a reload row, a refused update row', ON, async ($, on) => {
  const { seen } = rig(on, { gate: [PASS, PASS, REFUSE] })
  seedUpdateOk(seen) // a reload needs an update that ran ok; the seeded row stands for it
  await $.session.start(START)
  await callStep($, 'reload')
  await $.turn.complete(COMPLETE)
  await callStep($, 'update')
  await $.turn.complete(COMPLETE)
  const written = rows(seen)
  expect(written.map(r => r.step)).toEqual(['update', 'reload', 'update'])
  expect(written.map(r => r.outcome)).toEqual(['ok', 'ok', 'refused'])
  expect(written.every(r => r.note === undefined)).toBe(true)
})

test('R8 the tool description tells the agent that an update is followed by a reload the harness performs', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  await $.session.start(START)
  expect(seen.tools.length).toBe(1)
  expect(seen.tools[0]!.description).toContain('then reloads plugins by itself')
  expect(TOOL_SPEC.description).toContain('then reloads plugins by itself')
})

test('R9 a refusal that names two long paths reaches the agent whole (the reason cap is 400 characters)', ON, async ($, on) => {
  const a = '/very/long/cache/location/' + 'x'.repeat(100) + '/engram-selfreload'
  const b = '/very/long/seat/home/' + 'y'.repeat(100) + '/marketplace/plugins/engram/tools/engram-selfreload'
  const text = `the mod runs from ${a}, not from the installed tree (${b})`
  const { seen } = rig(on, { gate: { exitCode: 1, stderr: `selfreload_check: refused: ${text}` } })
  await $.session.start(START)
  const r = await callStep($, 'update')
  expect(r.deny).toContain(a)
  expect(r.deny).toContain(b)
  expect(rows(seen)[0]!.reason).toContain(b)
})
