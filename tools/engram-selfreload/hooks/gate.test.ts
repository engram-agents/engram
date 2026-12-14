// Cells for the two gates in front of a step (#4327 PR-A). Contract-first.
//   C6  update and reload run the content check first and refuse unless it exits 0
//   C17 reconnect needs the mod's own record of a gated memory-server stop, fail closed
import { expect, test } from 'claude-code/testing'
import { continuationText } from './selfreload.ts'
import { GATE_GREEN, GATE_TAGGED, REFUSAL_TAGGED_NOT_GREEN } from './fixture.ts'
import { ANNOTATION_DIGEST, COMPLETE, DIGEST, EH, PASS, PASS_GREEN, PASS_TAGGED, REF, ROWS, SESSION, START, callStep, resultText, rig, rows, seedRow, seedUpdateOk } from './kit.ts'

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
    // (#4327) the helper is the installed tree's own and the mod names its own root: root.test.ts pins both
    expect(argv.length).toBe(8)
    expect(argv[0]).toBe('python3')
    expect(argv[1]).toBe(`${EH}/marketplace/plugins/engram/tools/engram-selfreload/bin/selfreload_check.py`)
    expect(argv[2]).toBe('gate')
    expect(argv[3]).toBe(step)
    expect(argv[4]).toBe('--seat-home')
    expect(argv[5]).toBe(EH)
    expect(argv[6]).toBe('--mod-root')
    // the helper ran before any command, any submit
    expect(seen.events.findIndex(e => e.startsWith('process:'))).toBe(0)
  })
}

test('C6 the helper gets the same home the rows go under: ENGRAM_HOME with trailing slashes cut', ON, async ($, on) => {
  const { seen } = rig(on, { gate: REFUSE, env: { ENGRAM_HOME: '/eh-x//' } })
  await $.session.start(START)
  await callStep($, 'update')
  expect(seen.processCalls[0]!.slice(4, 6)).toEqual(['--seat-home', '/eh-x'])
})

test('C6 the helper gets $HOME/.engram when ENGRAM_HOME is not set', ON, async ($, on) => {
  const { seen } = rig(on, { gate: REFUSE, env: { HOME: '/hm/' } })
  await $.session.start(START)
  await callStep($, 'reload')
  expect(seen.processCalls[0]!.slice(4, 6)).toEqual(['--seat-home', '/hm/.engram'])
})

test('C6 no home at all: the gate refuses with its own reason, the helper is not run, a refusal row is attempted', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS, env: {} })
  await $.session.start(START)
  const r = await callStep($, 'update')
  expect(r.deny).toContain('refused')
  expect(r.deny).toContain('seat home')
  expect(seen.processCalls.length).toBe(0)
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(0)
  expect(JSON.parse(resultText(await callStep($, 'status'))).lost_rows).toBe(1)
})

test('C6 the default refusal answer: update and reload are refused every time, every call', ON, async ($, on) => {
  const { seen } = rig(on) // the default helper answer is the empty-pin refusal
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
  expect(row.ref).toBe(REF)
  expect(row.digest).toBe(DIGEST)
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
  const { seen } = rig(on, { env: { HOME: '/hm' } })
  seen.writes.set('/hm/.engram/selfreload/rows/00000000000001-00001-server-stop.json', JSON.stringify(STOP))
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

// ---------------------------------------------------------------- G: tagged vs green, and the record that shows it
// The helper decides (signature, annotation, tester match). The mod only refuses on its exit code, then
// takes state, tester and the two digests from the helper's stdout, validated, and from nowhere else.

const TAGGED_LABEL = 'tagged (tester-only)'
const stdoutOf = (lines: string[]) => ({ exitCode: 0, stdout: lines.join('\n') + '\n' })
const SIGNER_LINE = 'signer=holder-a'
const BASE_LINES = [`ref=${REF}`, `digest=${DIGEST}`, `annotation_digest=${ANNOTATION_DIGEST}`, SIGNER_LINE]

test('G6 a green step: the row says green and shows BOTH digests side by side', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS_GREEN })
  await $.session.start(START)
  expect((await callStep($, 'update')).deny).toBeUndefined()
  await $.turn.complete(COMPLETE)
  const row = rows(seen).at(-1)!
  expect(row.state).toBe('green')
  expect(row.tester).toBeNull()
  expect(row.signer).toBe('holder-a') // the holder the helper named, carried on the row
  expect(row.digest).toBe(DIGEST) // the digest the mod computed for the tree this seat loaded
  expect(row.annotation_digest).toBe(ANNOTATION_DIGEST) // the digest the signed tag annotation carries
  expect(row.ref).toBe(REF)
})

test('G6 a tagged step: the row says tagged (tester-only) and names the tester', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS_TAGGED })
  seedUpdateOk(seen)
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeUndefined()
  await $.turn.complete(COMPLETE)
  const row = rows(seen).at(-1)!
  expect(row.state).toBe(TAGGED_LABEL)
  expect(row.tester).toBe('sol')
  expect(row.signer).toBe('holder-a')
  expect(row.digest).toBe(DIGEST)
  expect(row.annotation_digest).toBe(ANNOTATION_DIGEST)
})

test('G6 status exposes both digests, the state and the tester for each step it ran', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS_TAGGED })
  await $.session.start(START)
  await callStep($, 'update')
  await $.turn.complete(COMPLETE)
  const s = JSON.parse(resultText(await callStep($, 'status')))
  expect(s.last[0]).toEqual({
    step: 'update',
    outcome: 'ok',
    ref: REF,
    digest: DIGEST,
    annotation_digest: ANNOTATION_DIGEST,
    state: TAGGED_LABEL,
    tester: 'sol',
    signer: 'holder-a',
    helper: `${EH}/marketplace/plugins/engram/tools/engram-selfreload/bin/selfreload_check.py`,
  })
  expect(seen.touched.process).toBe(2) // the request-time and the run-time check; status itself ran no helper
})

test('G3 the refusal on a seat that is not the tester reaches the model and the row with the exact words', ON, async ($, on) => {
  const { seen } = rig(on, {
    gate: { exitCode: 1, stderr: 'selfreload_check: refused: tagged, not green: this release is only taken by the seat its tag annotation names as tester' },
  })
  await $.session.start(START)
  const r = await callStep($, 'update')
  expect(r.deny).toContain('tagged, not green')
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(0)
  const row = rows(seen)[0]!
  expect(row.outcome).toBe('refused')
  expect(row.reason).toContain('tagged, not green')
  expect(row.state).toBeNull()
  expect(row.tester).toBeNull()
})

const BAD_ANSWERS: [string, ReturnType<typeof stdoutOf>][] = [
  ['no state line', stdoutOf(BASE_LINES)],
  ['an unknown state', stdoutOf([...BASE_LINES, 'state=Green'])],
  ['a state with trailing text', stdoutOf([...BASE_LINES, 'state=green now'])],
  ['an empty state', stdoutOf([...BASE_LINES, 'state='])],
  ['two state lines', stdoutOf([...BASE_LINES, 'state=green', 'state=tagged', 'tester=sol'])],
  ['tagged with no tester', stdoutOf([...BASE_LINES, 'state=tagged'])],
  ['tagged with an empty tester', stdoutOf([...BASE_LINES, 'state=tagged', 'tester='])],
  ['tagged with a tester that is not a name', stdoutOf([...BASE_LINES, 'state=tagged', 'tester=sol; rm -rf'])],
  ['tagged with a tester that is too long', stdoutOf([...BASE_LINES, 'state=tagged', `tester=${'s'.repeat(65)}`])],
  ['green with a tester line', stdoutOf([...BASE_LINES, 'state=green', 'tester=sol'])],
  ['no annotation digest', stdoutOf([`ref=${REF}`, `digest=${DIGEST}`, SIGNER_LINE, 'state=green'])],
  ['a short annotation digest', stdoutOf([`ref=${REF}`, `digest=${DIGEST}`, `annotation_digest=${'c'.repeat(63)}`, SIGNER_LINE, 'state=green'])],
  ['an upper-case annotation digest', stdoutOf([`ref=${REF}`, `digest=${DIGEST}`, `annotation_digest=${'C'.repeat(64)}`, SIGNER_LINE, 'state=green'])],
  ['an annotation digest that is not hex', stdoutOf([`ref=${REF}`, `digest=${DIGEST}`, `annotation_digest=${'g'.repeat(64)}`, SIGNER_LINE, 'state=green'])],
  ['two annotation digest lines', stdoutOf([...BASE_LINES, `annotation_digest=${'d'.repeat(64)}`, 'state=green'])],
  ['no signer line (green)', stdoutOf(BASE_LINES.filter(l => l !== SIGNER_LINE).concat('state=green'))],
  ['no signer line (tagged)', stdoutOf(BASE_LINES.filter(l => l !== SIGNER_LINE).concat('state=tagged', 'tester=sol'))],
  ['an empty signer', stdoutOf([...BASE_LINES.filter(l => l !== SIGNER_LINE), 'signer=', 'state=green'])],
  ['a signer that is not a name', stdoutOf([...BASE_LINES.filter(l => l !== SIGNER_LINE), 'signer=a b; rm', 'state=green'])],
  ['a signer that is a fingerprint', stdoutOf([...BASE_LINES.filter(l => l !== SIGNER_LINE), `signer=${'A'.repeat(65)}`, 'state=green'])],
  ['two signer lines', stdoutOf([...BASE_LINES, 'signer=holder-b', 'state=green'])],
]

for (const [label, answer] of BAD_ANSWERS) {
  test(`G6 exit 0 with ${label} is refused: nothing is queued, nothing runs`, ON, async ($, on) => {
    const { seen } = rig(on, { gate: answer })
    await $.session.start(START)
    expect((await callStep($, 'update')).deny).toBeDefined()
    await $.turn.complete(COMPLETE)
    expect(seen.commandCalls.length).toBe(0)
    expect(seen.submits.length).toBe(0)
    expect(rows(seen)[0]!.outcome).toBe('refused')
  })
}

test('G6 the state is read from the helper stdout only: the same words on stderr do not count', ON, async ($, on) => {
  const { seen } = rig(on, { gate: { exitCode: 0, stdout: BASE_LINES.join('\n') + '\n', stderr: 'state=green\n' } })
  await $.session.start(START)
  expect((await callStep($, 'update')).deny).toBeDefined()
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(0)
})

test('G6 a refused attempt leaves no state on the record and never defaults to green', ON, async ($, on) => {
  const { seen } = rig(on, { gate: stdoutOf(BASE_LINES) })
  await $.session.start(START)
  await callStep($, 'update')
  await $.turn.complete(COMPLETE)
  const row = rows(seen)[0]!
  expect(row.state).toBeNull()
  expect(JSON.stringify(row)).not.toContain('"green"')
})

test('G6 reconnect carries no state (it ran no content check)', ON, async ($, on) => {
  const { seen } = rig(on)
  seedRow(seen, '00000000000001-00001-server-stop', STOP)
  await $.session.start(START)
  await callStep($, 'reconnect')
  await $.turn.complete(COMPLETE)
  const row = rows(seen).at(-1)!
  expect(row.step).toBe('reconnect')
  expect(row.state).toBeNull()
  expect(row.annotation_digest).toBeNull()
})

// ---------------------------------------------------------------- R3: the gate runs again right before the command

const TREE_CHANGED = { exitCode: 1, stderr: 'selfreload_check: refused: the installed tree differs from the tagged tree' }
const passWith = (digest: string, extra: string[] = ['state=green', SIGNER_LINE]) =>
  stdoutOf([`ref=${REF}`, `digest=${digest}`, `annotation_digest=${ANNOTATION_DIGEST}`, ...extra])

test('R3 a tree that changed after the tool call is refused at run time: nothing runs, a row says so', ON, async ($, on) => {
  const { seen } = rig(on, { gate: [PASS_GREEN, TREE_CHANGED] })
  await $.session.start(START)
  expect((await callStep($, 'update')).deny).toBeUndefined() // the request-time check passed
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(0)
  expect(seen.processCalls.length).toBe(2)
  const row = rows(seen).at(-1)!
  expect(row.step).toBe('update')
  expect(row.outcome).toBe('refused')
  expect(row.command).toBeNull()
  expect(row.reason).toContain('differs')
  expect(row.state).toBeNull()
  expect(row.digest).toBeNull()
})

test('R3 a run-time refusal still wakes the agent, with the fixed sentence and the outcome literal refused', ON, async ($, on) => {
  const { seen } = rig(on, { gate: [PASS_GREEN, TREE_CHANGED] })
  await $.session.start(START)
  await callStep($, 'update')
  await $.turn.complete(COMPLETE)
  expect(seen.submits).toEqual([continuationText('update', 'refused')])
  expect(seen.submits[0]).not.toContain('differs')
  const s = JSON.parse(resultText(await callStep($, 'status')))
  expect(s.last.at(-1).outcome).toBe('refused')
})

test('R3 a run-time helper that cannot run refuses; it never runs the command by default', ON, async ($, on) => {
  const { seen } = rig(on, { gate: [PASS_GREEN, 'throw'] })
  await $.session.start(START)
  await callStep($, 'reload')
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(0)
  expect(rows(seen).at(-1)!.outcome).toBe('refused')
})

test('R3 the run-time check runs the helper by the same argument vector, before the command', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS_GREEN })
  seedUpdateOk(seen)
  await $.session.start(START)
  await callStep($, 'reload')
  await $.turn.complete(COMPLETE)
  expect(seen.processCalls.length).toBe(2)
  expect(seen.processCalls[1]).toEqual(seen.processCalls[0])
  const order = seen.events.filter(e => e.startsWith('process:') || e.startsWith('command:'))
  expect(order.map(e => e.split(':')[0])).toEqual(['process', 'process', 'command'])
})

test('R3 the row and status hold the RUN-TIME pair, not the request-time pair', ON, async ($, on) => {
  const later = 'd'.repeat(64)
  const { seen } = rig(on, { gate: [PASS_GREEN, passWith(later)] })
  await $.session.start(START)
  await callStep($, 'update')
  await $.turn.complete(COMPLETE)
  expect(rows(seen).at(-1)!.digest).toBe(later)
  const s = JSON.parse(resultText(await callStep($, 'status')))
  expect(s.last[0].digest).toBe(later)
})

test('R3 a run-time answer that is not a valid pass refuses even though exit was 0', ON, async ($, on) => {
  const { seen } = rig(on, { gate: [PASS_GREEN, { exitCode: 0, stdout: 'ok\n' }] })
  await $.session.start(START)
  await callStep($, 'update')
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(0)
})

test('R3 reconnect is not re-gated by the content helper', ON, async ($, on) => {
  const { seen } = rig(on, { gate: [PASS_GREEN, TREE_CHANGED] })
  seedRow(seen, '00000000000001-00001-server-stop', STOP)
  await $.session.start(START)
  await callStep($, 'reconnect')
  await $.turn.complete(COMPLETE)
  expect(seen.processCalls.length).toBe(0)
  expect(seen.commandCalls.length).toBe(1)
})

// ---------------------------------------------------------------- R4: exact shapes

const STRICT: [string, string[]][] = [
  ['a 7-character digest', [`ref=${REF}`, 'digest=bbbbbbb']],
  ['a 63-character digest', [`ref=${REF}`, `digest=${'b'.repeat(63)}`]],
  ['a 65-character digest', [`ref=${REF}`, `digest=${'b'.repeat(65)}`]],
  ['an upper-case digest', [`ref=${REF}`, `digest=${'B'.repeat(64)}`]],
  ['a 7-character ref', ['ref=aaaaaaa', `digest=${DIGEST}`]],
  ['a 39-character ref', [`ref=${'a'.repeat(39)}`, `digest=${DIGEST}`]],
  ['a 41-character ref', [`ref=${'a'.repeat(41)}`, `digest=${DIGEST}`]],
  ['a 63-character ref', [`ref=${'a'.repeat(63)}`, `digest=${DIGEST}`]],
  ['a 65-character ref', [`ref=${'a'.repeat(65)}`, `digest=${DIGEST}`]],
]
for (const [label, head] of STRICT) {
  test(`R4 ${label} is refused`, ON, async ($, on) => {
    const { seen } = rig(on, { gate: stdoutOf([...head, `annotation_digest=${ANNOTATION_DIGEST}`, SIGNER_LINE, 'state=green']) })
    await $.session.start(START)
    expect((await callStep($, 'update')).deny).toBeDefined()
    await $.turn.complete(COMPLETE)
    expect(seen.commandCalls.length).toBe(0)
  })
}

// ---------------------------------------------------------------- R5: one slot, claimed before any await

test('R5 two parallel calls in one turn: one is queued, the other is denied cleanly', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS_GREEN })
  await $.session.start(START)
  const answers = await Promise.all([callStep($, 'update'), callStep($, 'update')])
  expect(answers.filter(a => a.deny === undefined).length).toBe(1)
  const denied = answers.find(a => a.deny !== undefined)!
  expect(denied.deny).toContain('one step per turn')
  expect(seen.processCalls.length).toBe(1) // the denied call never reached the helper
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(1)
})

test('R5 two parallel calls for different steps: still one slot', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS_GREEN })
  await $.session.start(START)
  const answers = await Promise.all([callStep($, 'update'), callStep($, 'reload')])
  expect(answers.filter(a => a.deny === undefined).length).toBe(1)
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(1)
})

test('R5 a call whose gate refuses gives the slot back', ON, async ($, on) => {
  const { seen } = rig(on, { gate: [TREE_CHANGED, PASS_GREEN] })
  await $.session.start(START)
  const [first, second] = await Promise.all([callStep($, 'update'), callStep($, 'update')])
  expect(first.deny).toContain('differs')
  expect(second.deny).toContain('one step per turn')
  expect((await callStep($, 'update')).deny).toBeUndefined() // the slot was released by the refusal
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(1)
})

for (const length of [40, 64]) {
  test(`R4 a ${length}-character ref (a SHA-1 or a SHA-256 object id) is accepted`, ON, async ($, on) => {
    const ref = 'a'.repeat(length)
    const { seen } = rig(on, { gate: stdoutOf([`ref=${ref}`, `digest=${DIGEST}`, `annotation_digest=${ANNOTATION_DIGEST}`, SIGNER_LINE, 'state=green']) })
    await $.session.start(START)
    expect((await callStep($, 'update')).deny).toBeUndefined()
    await $.turn.complete(COMPLETE)
    expect(rows(seen).at(-1)!.ref).toBe(ref)
  })
}

// ---------------------------------------------------------------- V: the helper's vocabulary, from the shared fixtures
// hooks/fixture.ts holds the bytes of ../fixtures/*.txt; tests/test_selfreload_check_4327.py pins the helper's
// own output to the same files. Change the helper's format or this parser alone and one side turns red.

const SAMPLE_REF = 'ab'.repeat(20)
const SAMPLE_DIGEST = '0f'.repeat(32)

test('V the mod parses the helper fixture for the TAGGED state into exactly these row fields', ON, async ($, on) => {
  const { seen } = rig(on, { gate: { exitCode: 0, stdout: GATE_TAGGED } })
  await $.session.start(START)
  expect((await callStep($, 'update')).deny).toBeUndefined()
  await $.turn.complete(COMPLETE)
  const row = rows(seen).at(-1)!
  expect([row.ref, row.digest, row.annotation_digest, row.state, row.tester, row.signer]).toEqual([SAMPLE_REF, SAMPLE_DIGEST, SAMPLE_DIGEST, TAGGED_LABEL, 'sol', 'holder-a'])
})

test('V the mod parses the helper fixture for the GREEN state into exactly these row fields', ON, async ($, on) => {
  const { seen } = rig(on, { gate: { exitCode: 0, stdout: GATE_GREEN } })
  seedUpdateOk(seen)
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeUndefined()
  await $.turn.complete(COMPLETE)
  const row = rows(seen).at(-1)!
  expect([row.ref, row.digest, row.annotation_digest, row.state, row.tester, row.signer]).toEqual([SAMPLE_REF, SAMPLE_DIGEST, SAMPLE_DIGEST, 'green', null, 'holder-a'])
})

// ---------------------------------------------------------------- L: the refusal literal, whole

const FULL_REASON = 'refused: selfreload_check: refused: tagged, not green: this release is only taken by the seat its tag annotation names as tester'

test('L the record row for a base tag on a seat that is not the tester carries this exact reason, and the model is denied with this exact text', ON, async ($, on) => {
  const { seen } = rig(on, { gate: { exitCode: 1, stderr: REFUSAL_TAGGED_NOT_GREEN } })
  await $.session.start(START)
  const r = await callStep($, 'update')
  expect(r.deny).toBe(`selfreload_step: ${FULL_REASON}`)
  await $.turn.complete(COMPLETE)
  expect(rows(seen)[0]!.reason).toBe(FULL_REASON)
})

// ---------------------------------------------------------------- K: the record's exact keys

test('K a refused base-tag row has exactly these keys', ON, async ($, on) => {
  const { seen } = rig(on, { gate: { exitCode: 1, stderr: REFUSAL_TAGGED_NOT_GREEN } })
  await $.session.start(START)
  await callStep($, 'update')
  const row = rows(seen)[0]!
  expect(Object.keys(row)).toEqual(['t', 'session_id', 'trigger', 'step', 'command', 'args', 'literal', 'ref', 'digest', 'annotation_digest', 'state', 'tester', 'signer', 'helper', 'outcome', 'reason'])
  expect(row.step).toBe('update')
  expect(row.outcome).toBe('refused')
})

test('K a green row has exactly these keys, and the file is <home>/selfreload/rows/<t>-<seq>-<step>.json', ON, async ($, on) => {
  const { seen } = rig(on, { gate: { exitCode: 0, stdout: GATE_GREEN } })
  await $.session.start(START)
  await callStep($, 'update')
  await $.turn.complete(COMPLETE)
  const row = rows(seen).at(-1)!
  expect(Object.keys(row)).toEqual(['t', 'session_id', 'trigger', 'step', 'command', 'args', 'literal', 'ref', 'digest', 'annotation_digest', 'state', 'tester', 'signer', 'helper', 'note', 'outcome'])
  const path = [...seen.writes.keys()].find(p => p.startsWith(`${ROWS}/`))!
  expect(path).toMatch(new RegExp(`^${EH}/selfreload/rows/\\d{14}-\\d{5}-update\\.json$`))
})

test('K status shows the digest pair, the state and the tester for a tagged step (the whole answer)', ON, async ($, on) => {
  const { seen } = rig(on, { gate: { exitCode: 0, stdout: GATE_TAGGED } })
  await $.session.start(START)
  await callStep($, 'update')
  await $.turn.complete(COMPLETE)
  void seen
  expect(resultText(await callStep($, 'status'))).toBe(
    `{"enabled":true,"lost_rows":0,"last":[{"step":"update","outcome":"ok","ref":"${SAMPLE_REF}","digest":"${SAMPLE_DIGEST}","annotation_digest":"${SAMPLE_DIGEST}","state":"tagged (tester-only)","tester":"sol","signer":"holder-a","helper":"${EH}/marketplace/plugins/engram/tools/engram-selfreload/bin/selfreload_check.py"}]}`,
  )
})

test('R5 a turn that completes while the slot is reserved but not ready neither runs it nor consumes it', ON, async ($, on) => {
  const { seen, release } = rig(on, { gate: PASS_GREEN, holdFirstGate: true })
  await $.session.start(START)
  const inFlight = callStep($, 'update') // the request-time check is now waiting on the helper
  for (let i = 0; i < 100 && seen.processCalls.length < 1; i++) await Promise.resolve()
  expect(seen.processCalls.length).toBe(1)
  await $.turn.complete(COMPLETE) // the turn ends while the slot is reserved and not ready
  expect(seen.commandCalls.length).toBe(0)
  expect(seen.submits.length).toBe(0)
  release()
  expect((await inFlight).deny).toBeUndefined() // the slot survived: the call still queued
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(1)
})

test('R5 parallel reconnect calls: one slot too', ON, async ($, on) => {
  const { seen } = rig(on)
  seedRow(seen, '00000000000001-00001-server-stop', STOP)
  await $.session.start(START)
  const answers = await Promise.all([callStep($, 'reconnect'), callStep($, 'reconnect')])
  expect(answers.filter(a => a.deny === undefined).length).toBe(1)
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(1)
})
