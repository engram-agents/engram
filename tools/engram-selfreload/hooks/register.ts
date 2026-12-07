import type { EngineInterface, Register } from 'claude-code'
import { TOOL_NAME, completeHook, newState, promptHook, startHook, toolHook, type Io } from './selfreload.ts'

/**
 * engram-selfreload (#4327 PR-A): one model-callable tool, `selfreload_step`, that queues a fixed
 * step (update, reload, reconnect, status) and runs it when the turn ends.
 *
 * OFF by default. Anything but `options.enabled === true` registers NOTHING: no tool, no hook, no
 * step, no continuation. Every registration carries a `.catch` that replays `next`, so a failure
 * here never changes what the model or the person sees.
 *
 * These checks live in files the agent can edit. They prevent accidents and make each upgrade
 * visible in a record. The binding holds against an agent that can change data and configuration,
 * not against one that edits the plugin tree, which is the boot path no mod gates.
 */
export const register: Register = (on, options) => {
  // Anything but a real `true` is off (fail closed); the default in the manifest is false.
  if (options.enabled !== true) return

  // The mod's whole session state: one pending slot, the turn-chain count, what it ran.
  const state = newState()

  // The engine reads each hook as a function literal and follows `$` only into functions declared
  // in THIS file, so each hook builds an `Io` here and hands that (never `$`) on.
  on('session.start', async ($, e, next) => {
    await startHook(makeIo($))()
    return next(e)
  }).catch(($, e, next) => next(e))

  on('tool.call', { tool: TOOL_NAME }, ($, e, next) => toolHook(makeIo($), state, true)(e as never, x => next(x))).catch(($, e, next) => next(e))

  on('turn.complete', ($, e, next) => completeHook(makeIo($), state)(e as never, x => next(x))).catch(($, e, next) => next(e))

  on('prompt.submit', ($, e, next) => promptHook(state)(e as never, x => next(x))).catch(($, e, next) => next(e))
}

/** Every member spells `$.noun.event(...)` at its call site (the validator's rule). */
function makeIo($: EngineInterface): Io {
  return {
    now: () => $.clock.now(),
    read: path => $.fs.read(path),
    write: (path, text) => $.fs.write(path, text),
    list: async path => (await $.fs.list(path)).map(entry => entry.name),
    sessionId: () => $.session.id(),
    home: async () => {
      const own = await $.env.get('ENGRAM_HOME')
      if (own !== undefined && own !== '') return own.replace(/\/+$/, '')
      const home = await $.env.get('HOME')
      return home === undefined || home === '' ? undefined : `${home.replace(/\/+$/, '')}/.engram`
    },
    pluginRoot: () => $.plugin.root,
    runProcess: (argv, timeoutMs) => $.process.run(argv, { timeoutMs }),
    runCommand: (command, args) => $.command.run({ command, args }),
    submit: text => $.prompt.submit({ text }),
    after: (ms, fn) => $.clock.after(ms, fn),
    registerTool: spec => $.tool.register({ ...spec, inputSchema: { ...spec.inputSchema } }),
    log: text => void $.ui.log(text, { to: 'debug' }),
  }
}
