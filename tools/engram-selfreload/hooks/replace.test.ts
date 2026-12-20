// Cells for the `replace` step (engram-alpha#5326). Contract-first: written before the step existed.
// The process work (identity, TERM, exit, the new server) is the python helper's and has its own cells in
// tests/test_selfreload_replace_5326.py; here the helper is a stand-in that answers by subcommand.
import { expect, test } from 'claude-code/testing'
import { COMMANDS, continuationText, wakeText } from './selfreload.ts'
import { COMPLETE, EH, NEW_PID, PASS, ROWS, SESSION, START, STOPPED_PID, STOPPED_TICKS, callStep, resultText, rig, rows, seedRow, typed } from './kit.ts'

const ON = { options: { enabled: true } }
const HELPER = `${EH}/marketplace/plugins/engram/tools/engram-selfreload/bin/selfreload_replace.py`
const RECONNECT = 'command:mcp reconnect all'
const TREE_CHANGED = { exitCode: 1, stderr: 'selfreload_check: refused: the installed tree differs from the signed digest' }
const NONE = { exitCode: 1, stderr: 'selfreload_replace: no new server within the bound' }
const STOP_ROW = { session_id: SESSION, step: 'server-stop', outcome: 'ok', hand_written: true }

/** The helper subcommands the mod ran and the commands it issued, in order. */
const chain = (events: string[]) =>
  events.flatMap(e => {
    if (e.startsWith(`process:python3 ${HELPER} `)) return [e.slice(`process:python3 ${HELPER} `.length).split(' ')[0]!]
    if (e.startsWith('command:')) return [e]
    return []
  })

async function round($: any) {
  const r = await callStep($, 'replace')
  await $.turn.complete(COMPLETE)
  return r
}

// ---------------------------------------------------------------- the whole chain

test('replace runs the whole chain at turn end, in order, and nothing before it', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  await $.session.start(START)
  const r = await callStep($, 'replace')
  expect(r.deny).toBeUndefined()
  expect(chain(seen.events)).toEqual(['check'])
  await $.turn.complete(COMPLETE)
  expect(chain(seen.events)).toEqual(['check', 'stop', RECONNECT, 'confirm'])
  expect(seen.commandCalls).toEqual([{ command: 'mcp', args: 'reconnect all' }])
  expect(seen.submits).toEqual([continuationText('replace', 'ok')])
  const written = rows(seen)
  expect(written.map(x => [x.step, x.outcome])).toEqual([['server-stop', 'ok'], ['replace', 'ok']])
  expect(written[1]!.command).toBe(COMMANDS.replace.command)
  expect(written[1]!.stopped_pid).toBe(STOPPED_PID)
  expect(written[1]!.new_pid).toBe(NEW_PID)
})

test('replace calls the installed helper by argument vector, with the seat home, the mod root and the session', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  await $.session.start(START)
  await round($)
  const calls = seen.processCalls.filter(a => a[1] === HELPER)
  expect(calls.map(a => a[2])).toEqual(['check', 'stop', 'confirm'])
  for (const a of calls) {
    expect(a[0]).toBe('python3')
    expect(a.slice(3, 5)).toEqual(['--seat-home', EH])
    expect(a[5]).toBe('--mod-root')
  }
  expect(calls[1]!.join(' ')).toContain(`--session ${SESSION} --wait-s `)
  expect(calls[2]!.join(' ')).toContain(`--stopped-pid ${STOPPED_PID} --after-tick ${STOPPED_TICKS}`)
  // the content check ran as `gate update`, when the tool was called and again before the stop
  expect(seen.processCalls.filter(a => a[2] === 'gate').map(a => a[3])).toEqual(['update', 'update'])
})

// ---------------------------------------------------------------- refusals: nothing is stopped

test('the content check refusing at the request: denied, the replace helper never runs', ON, async ($, on) => {
  const { seen } = rig(on, { gate: TREE_CHANGED })
  await $.session.start(START)
  const r = await round($)
  expect(r.deny).toContain('differs from the signed digest')
  expect(chain(seen.events)).toEqual([])
})

test('the content check refusing at run time stops nothing', ON, async ($, on) => {
  const { seen } = rig(on, { gate: [PASS, TREE_CHANGED] })
  await $.session.start(START)
  await round($)
  expect(chain(seen.events)).toEqual(['check'])
  expect(seen.submits).toEqual([continuationText('replace', 'refused')])
  expect(rows(seen).map(x => [x.step, x.outcome])).toEqual([['replace', 'refused']])
})

test('a precondition refusing at the request: denied with its reason, and the slot is free', ON, async ($, on) => {
  const why = 'selfreload_replace: refused: no checkpoint since the update; checkpoint, then call replace again'
  const { seen } = rig(on, { gate: PASS, helper: { check: [{ exitCode: 1, stderr: why }, { exitCode: 0 }] } })
  await $.session.start(START)
  const r = await callStep($, 'replace')
  expect(r.deny).toContain('checkpoint, then call replace again')
  await $.turn.complete(COMPLETE)
  expect(chain(seen.events)).toEqual(['check'])
  expect((await callStep($, 'replace')).deny).toBeUndefined()
})

test('the stop refusing at run time: no reconnect, no stop row, and status says why', ON, async ($, on) => {
  const why = 'selfreload_replace: refused: 2 processes match this seat server'
  const { seen } = rig(on, { gate: PASS, helper: { stop: { exitCode: 1, stderr: why } } })
  await $.session.start(START)
  await round($)
  expect(chain(seen.events)).toEqual(['check', 'stop'])
  expect(rows(seen).map(x => [x.step, x.outcome])).toEqual([['replace', 'refused']])
  const s = JSON.parse(resultText(await callStep($, 'status')))
  expect(s.last.at(-1).reason).toContain('2 processes match')
})

// ---------------------------------------------------------------- exit not confirmed

for (const [label, answer] of [
  ['the helper says error (exit 2)', { exitCode: 2, stderr: 'selfreload_replace: error: exit not confirmed' }],
  ['exit 0 without a stopped pid', { exitCode: 0, stdout: '' }],
  ['exit 0 with a pid that is not a number', { exitCode: 0, stdout: 'stopped_pid=1 2\nstopped_ticks=3\n' }],
  ['the helper did not run to an answer', 'throw'],
] as const) {
  test(`exit unconfirmed, ${label}: no reconnect is issued, row error, no stop row`, ON, async ($, on) => {
    const { seen } = rig(on, { gate: PASS, helper: { stop: answer } })
    await $.session.start(START)
    await round($)
    expect(chain(seen.events)).toEqual(['check', 'stop'])
    expect(seen.commandCalls.length).toBe(0)
    expect(rows(seen).map(x => [x.step, x.outcome])).toEqual([['replace', 'error']])
    expect(seen.submits).toEqual([continuationText('replace', 'error')])
  })
}

const STOPPED_LINES = `stopped_pid=${STOPPED_PID}\nstopped_ticks=${STOPPED_TICKS}\n`
for (const [code, outcome] of [[1, 'refused'], [2, 'error'], [127, 'error']] as const) {
  test(`the stop helper's exit code ${code} decides, even with well-formed stopped lines`, ON, async ($, on) => {
    const { seen } = rig(on, { gate: PASS, helper: { stop: { exitCode: code, stdout: STOPPED_LINES, stderr: 'x' } } })
    await $.session.start(START)
    await round($)
    expect(seen.commandCalls.length).toBe(0)
    expect(rows(seen).map(x => [x.step, x.outcome])).toEqual([['replace', outcome]])
  })
}

// ---------------------------------------------------------------- the new server

test('no new server: one retry, then no_server, never ok, and the wake line says so', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS, helper: { confirm: NONE } })
  await $.session.start(START)
  await round($)
  expect(chain(seen.events)).toEqual(['check', 'stop', RECONNECT, 'confirm', RECONNECT, 'confirm'])
  expect(rows(seen).map(x => [x.step, x.outcome])).toEqual([['server-stop', 'ok'], ['replace', 'no_server']])
  expect(seen.submits).toEqual([wakeText('replace', 'no_server')])
  expect(seen.submits[0]).toContain('no new memory server')
  expect(seen.submits[0]).toContain('/mcp')
})

test("confirm's exit code decides, even with a well-formed new_pid line", ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS, helper: { confirm: { exitCode: 1, stdout: `new_pid=${NEW_PID}\n` } } })
  await $.session.start(START)
  await round($)
  expect(rows(seen).at(-1)!.outcome).toBe('no_server')
  expect(seen.commandCalls.length).toBe(2)
})

test('the retry brings the server: ok, after exactly two reconnects', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS, helper: { confirm: [NONE, { exitCode: 0, stdout: `new_pid=${NEW_PID}\n` }] } })
  await $.session.start(START)
  await round($)
  expect(seen.commandCalls.length).toBe(2)
  expect(rows(seen).at(-1)!.outcome).toBe('ok')
})

test('the command having run proves nothing: exit 0 from confirm without a new pid is no_server', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS, helper: { confirm: { exitCode: 0, stdout: '' } } })
  await $.session.start(START)
  await round($)
  expect(rows(seen).at(-1)!.outcome).toBe('no_server')
})

test('a command that throws does not decide: the new server does', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS, command: 'throw' })
  await $.session.start(START)
  await round($)
  expect(rows(seen).at(-1)!.outcome).toBe('ok')
})

// ---------------------------------------------------------------- a server-stop row is read by nothing

test('a hand-written stop row does not let reconnect run, and reconnect is refused with the pointer', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  seedRow(seen, '00000000000001-00001-server-stop', STOP_ROW)
  await $.session.start(START)
  const r = await callStep($, 'reconnect')
  expect(r.deny).toContain('not a step any more')
  expect(r.deny).toContain('use replace')
  await $.turn.complete(COMPLETE)
  expect(seen.commandCalls.length).toBe(0)
  expect(seen.processCalls.length).toBe(0)
  expect(seen.submits.length).toBe(0)
})

test('the same hand-written stop row opens nothing for replace: the preconditions and the stop still run', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS, helper: { stop: { exitCode: 1, stderr: 'selfreload_replace: refused: zero matches' } } })
  seedRow(seen, '00000000000001-00001-server-stop', STOP_ROW)
  await $.session.start(START)
  await round($)
  expect(chain(seen.events)).toEqual(['check', 'stop'])
  expect(seen.commandCalls.length).toBe(0)
  expect(seen.touched.read.some(p => p.startsWith(ROWS))).toBe(false)
})

// ---------------------------------------------------------------- the inherited gates

test('a fourth consecutive replace with no user prompt is refused, and stops nothing', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  await $.session.start(START)
  for (let i = 0; i < 3; i++) expect((await round($)).deny).toBeUndefined()
  const fourth = await round($)
  expect(fourth.deny!.toLowerCase()).toContain('budget')
  expect(chain(seen.events).filter(c => c === 'stop').length).toBe(3)
  await typed($)
  expect((await callStep($, 'replace')).deny).toBeUndefined()
})

test('a sub-agent call to replace is refused and runs nothing', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  await $.session.start(START)
  const r = await callStep($, 'replace', { agentId: 'agent-7' })
  expect(r.deny!.toLowerCase()).toContain('sub-agent')
  await $.turn.complete(COMPLETE)
  expect(seen.processCalls.length).toBe(0)
  expect(seen.commandCalls.length).toBe(0)
})

test('two parallel replace calls: one is queued, the other refused, one stop', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  await $.session.start(START)
  const answers = await Promise.all([callStep($, 'replace'), callStep($, 'replace')])
  expect(answers.filter(a => a.deny === undefined).length).toBe(1)
  await $.turn.complete(COMPLETE)
  expect(chain(seen.events).filter(c => c === 'stop').length).toBe(1)
})

test('a turn that did not end in an answer drops replace: nothing is stopped', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS })
  await $.session.start(START)
  await callStep($, 'replace')
  await $.turn.complete({ ...COMPLETE, reason: 'aborted', isAborted: true })
  expect(chain(seen.events)).toEqual(['check'])
})

// ---------------------------------------------------------------- status

test('status carries enabled and the live step list', ON, async ($, on) => {
  rig(on)
  await $.session.start(START)
  const s = JSON.parse(resultText(await callStep($, 'status')))
  expect(s.enabled).toBe(true)
  expect(s.steps).toEqual(['update', 'reload', 'replace', 'status'])
})

// ---------------------------------------------------------------- the reload gate still reads its record, fail closed

const UPDATE_ROW = { session_id: SESSION, step: 'update', outcome: 'ok' }
for (const [label, options] of [
  ['a session id that cannot be read', { idThrows: true }],
  ['a record directory that cannot be listed', { listThrows: true }],
  ['no ENGRAM_HOME and no HOME', { env: {} }],
] as const) {
  test(`reload fail closed: ${label} refuses`, ON, async ($, on) => {
    const { seen } = rig(on, { gate: PASS, ...options })
    seedRow(seen, '00000000000001-00001-update', UPDATE_ROW)
    await $.session.start(START)
    expect((await callStep($, 'reload')).deny).toBeDefined()
  })
}

test('reload: HOME alone falls back to $HOME/.engram for the record', ON, async ($, on) => {
  const { seen } = rig(on, { gate: PASS, env: { HOME: '/hm' } })
  seen.writes.set('/hm/.engram/selfreload/rows/00000000000001-00001-update.json', JSON.stringify(UPDATE_ROW))
  await $.session.start(START)
  expect((await callStep($, 'reload')).deny).toBeUndefined()
})
