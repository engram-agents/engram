import type { SessionCompactInput, SessionCompactResult, SessionMessage, TurnCompleteInput, TurnCompleteResult } from 'claude-code'

/**
 * How the context message joins the compaction (ONE named constant; flip it here).
 *   'beside'  : [our context message] + the engine's own messages (its summary and the kept ones)
 *   'replace' : [our context message] alone; the engine's summarizer is not asked
 */
export type Shape = 'beside' | 'replace'
export const COMPACT_SHAPE: Shape = 'beside'

/** A request older than this is stale: tombstoned, never acted on. */
export const REQUEST_MAX_AGE_MS = 30 * 60_000
/** The in-flight token answers only a compaction this fresh. */
export const TOKEN_MAX_AGE_MS = 60_000
/** Larger than the Python half's cap, so a context it wrote always fits; anything bigger is not ours. */
export const MAX_CONTEXT_CHARS = 200_000

/** Under 'beside' the engine summarizes; this narrows it to what the context cannot carry. */
export const COMPACT_INSTRUCTIONS =
  'Summarize only the in-flight technical state: open pull requests and their heads, files mid-edit, ' +
  'replies still owed, background tasks and monitors. Everything else was persisted before this compaction.'

const LOG_PREFIX = 'engram-compaction: '

/**
 * How a consumed request ended. Exactly four literals, so the continuation text is built from a constant and one
 * of these and nothing else (no skip text, no error text, no id, no path).
 */
export type Outcome = 'compacted' | 'vetoed' | 'refused' | 'not attempted'

/**
 * The continuation's first words. The ENGRAM prompt-time hooks (time-bar and deference detector) list this prefix as
 * non-human, because a plugin-origin prompt reaches them with no `promptSource`: without it the continuation would
 * stamp as a person's activity. Change it only together with both hooks' `_NON_HUMAN_PREFIXES`.
 */
export const CONTINUATION_PREFIX = 'engram-compaction continuation: '

/** The rest of the sentence; `{outcome}` is replaced by one of the four literals and by nothing else. */
export const CONTINUATION_BODY =
  'the compaction you asked for ended (outcome: {outcome}). Read the warm briefing and the newest history file, then resume the work in the focus list.'

/** The ONE fixed sentence per outcome. Total over `Outcome` (a missing key does not compile); nothing in a text comes from a file. */
const CONTINUATION_TEXTS: Record<Outcome, string> = {
  compacted: CONTINUATION_PREFIX + CONTINUATION_BODY.replace('{outcome}', 'compacted'),
  vetoed: CONTINUATION_PREFIX + CONTINUATION_BODY.replace('{outcome}', 'vetoed'),
  refused: CONTINUATION_PREFIX + CONTINUATION_BODY.replace('{outcome}', 'refused'),
  'not attempted': CONTINUATION_PREFIX + CONTINUATION_BODY.replace('{outcome}', 'not attempted'),
}

/** The text for an outcome; a value outside the union (only reachable by a forced cast) throws, so nothing is submitted. */
export function continuationText(outcome: Outcome): string {
  if (!Object.prototype.hasOwnProperty.call(CONTINUATION_TEXTS, outcome)) throw new Error('unknown outcome')
  return CONTINUATION_TEXTS[outcome]
}

/** At most this many mod-started continuations in a row; a person's own prompt resets the count. */
export const MAX_CHAIN = 3
/** The in-flight verdict of a request denied at the cap (the compaction was not run). */
export const DENIED_VERDICT = 'not attempted: continuation budget reached'

/**
 * A request's recorded wake counts as armed only when it is at most this far ahead: a nap's one-shot wake is minutes
 * ahead and a heartbeat at most about an hour, so a forged far-future time cannot switch the cap off for good.
 */
export const MAX_WAKE_AHEAD_MS = 2 * 60 * 60 * 1000

/** In-memory state of the mod (held in the closure of `register`, never in a file). */
export type State = { chain: number }
export const newState = (): State => ({ chain: 0 })

/** Everything the handlers touch, so a test can stand in for the engine. Built from `$` in register.ts. */
export type Io = {
  now: () => Promise<number>
  read: (path: string) => Promise<string>
  write: (path: string, text: string) => Promise<void>
  exists: (path: string) => Promise<boolean>
  sessionId: () => Promise<string>
  compact: (args: { instructions?: string }) => Promise<SessionCompactResult>
  /** submit a prompt as this plugin (origin `plugin`); a hook above may DROP it, which resolves with a `drop` field */
  submit: (text: string) => Promise<unknown>
  log: (text: string) => void
  /** the ENGRAM data directory, or undefined when it cannot be placed */
  home: () => Promise<string | undefined>
}

type Dir = { request: string; inflight: string; context: string; digest: string }

async function paths(io: Io): Promise<Dir | undefined> {
  const home = await io.home()
  if (home === undefined || home === '') return undefined
  const dir = `${home.replace(/\/+$/, '')}/compact`
  return { request: `${dir}/request.json`, inflight: `${dir}/inflight`, context: `${dir}/context.md`, digest: `${dir}/context.sha256` }
}

async function sha256(text: string): Promise<string> {
  const buf = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text))
  return [...new Uint8Array(buf)].map(b => b.toString(16).padStart(2, '0')).join('')
}

/** A file's JSON object, or undefined when missing, unreadable or not an object. */
async function readObject(io: Io, path: string): Promise<Record<string, unknown> | undefined> {
  try {
    const parsed: unknown = JSON.parse(await io.read(path))
    return typeof parsed === 'object' && parsed !== null && !Array.isArray(parsed) ? (parsed as Record<string, unknown>) : undefined
  } catch {
    return undefined
  }
}

/** A verdict is ONE short line a seat can read from the file: capped in `tombstone`, whatever the caller built it from. */
export const VERDICT_MAX_CHARS = 200

/** Any value as text without ever throwing (a skip need not be a string; an error's toString can throw). */
function render(v: unknown): string {
  if (typeof v === 'string') return v
  try {
    const j = JSON.stringify(v)
    if (typeof j === 'string') return j
  } catch {
    // fall through to String()
  }
  try {
    return String(v)
  } catch {
    return '[unrenderable]'
  }
}

/** An error as `String(err)` (an Error stringifies to `Error: msg`, where JSON would give `{}`), never throwing. */
function errorText(err: unknown): string {
  try {
    return String(err)
  } catch {
    return render(err)
  }
}

/**
 * One line: C0 and C1 control characters (newline, NEL and CSI included) and DEL become spaces, runs of whitespace
 * collapse, capped. The input is cut to a few times the cap BEFORE the regexes run, so a huge skip text costs
 * nothing (the cap is still applied after the collapse, which can only shorten it).
 */
function oneLine(text: string): string {
  return text
    .slice(0, VERDICT_MAX_CHARS * 4)
    .replace(/[\u0000-\u001f\u007f-\u009f]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, VERDICT_MAX_CHARS)
    .trimEnd()
}

/**
 * The mods API has no file delete: a consumed file is overwritten with a tombstone, and a tombstone reads as absent.
 * A tombstone written WITH a verdict also says why the request ended; `consumed: true` is still the only field a guard reads.
 * With no verdict the text is exactly what it always was.
 */
async function tombstone(io: Io, path: string, id: unknown, verdict?: string): Promise<boolean> {
  try {
    const body: Record<string, unknown> = { consumed: true, request_id: typeof id === 'string' ? id : null }
    if (verdict !== undefined) body.verdict = oneLine(verdict)
    await io.write(path, JSON.stringify(body))
    return true
  } catch {
    return false
  }
}

/**
 * turn.complete: after an ANSWERED turn, consume a live request for this session ONCE
 * (tombstone first, so a failure can never retry), leave an in-flight token, ask for the
 * compaction. Never throws; the turn's own result is returned untouched.
 */
export function completeHook(io: Io, state: State) {
  return async (e: TurnCompleteInput, next: (e: TurnCompleteInput) => Promise<TurnCompleteResult>): Promise<TurnCompleteResult> => {
    const base = await next(e)
    try {
      await consume(io, state, e)
    } catch (err) {
      io.log(`${LOG_PREFIX}consume failed; nothing compacted: ${String(err).slice(0, 160)}`)
    }
    return base
  }
}

async function consume(io: Io, state: State, e: TurnCompleteInput): Promise<void> {
  if (e.reason !== 'answer' || e.isAborted) return
  if (e.agentId !== undefined) return // a subagent's turn is not the main loop's
  const p = await paths(io)
  if (p === undefined) return
  if (!(await io.exists(p.request))) return
  const req = await readObject(io, p.request)
  if (req === undefined || req.consumed === true) return
  const sid = await io.sessionId()
  if (req.session_id !== sid) return

  const id = req.context_sha256
  const at = typeof req.requested_at === 'string' ? Date.parse(req.requested_at) : NaN
  const now = await io.now()
  if (typeof id !== 'string' || id === '' || Number.isNaN(at) || now - at > REQUEST_MAX_AGE_MS) {
    await tombstone(io, p.request, id, 'dropped: stale or malformed request')
    io.log(`${LOG_PREFIX}request is stale or malformed; dropped, nothing compacted`)
    return
  }

  // Consume first: if the tombstone cannot be written, do not compact (a retry loop is worse).
  if (!(await tombstone(io, p.request, id))) {
    io.log(`${LOG_PREFIX}could not mark the request consumed; nothing compacted`)
    return
  }
  try {
    await io.write(p.inflight, JSON.stringify({ request_id: id, at: now }))
  } catch {
    io.log(`${LOG_PREFIX}could not write the in-flight token; nothing compacted`)
    await tombstone(io, p.request, id, 'not attempted: could not write the in-flight token') // best effort: already consumed
    wake(io, state, 'not attempted')
    return
  }
  // At the cap the request is DENIED, not run: a compaction with no continuation, on a seat with no other wake path,
  // leaves an emptied context and nothing to start a turn. The harness compacts by itself at its own ceiling.
  // The one exception: a request that records a wake still ahead. That seat has its own timer, so the compaction
  // runs, nothing is submitted (the count does not move) and the seat's own wake starts the next turn.
  const atCap = state.chain >= MAX_CHAIN
  if (atCap) {
    if (!wakeArmed(req, now)) {
      io.log(`${LOG_PREFIX}continuation budget reached (${MAX_CHAIN} in a row); the compaction was not run, nothing submitted`)
      await tombstone(io, p.inflight, id, DENIED_VERDICT)
      return
    }
    io.log(`${LOG_PREFIX}continuation budget reached (${MAX_CHAIN} in a row); the recorded wake lets the compaction run with no continuation`)
  }
  let verdict: string | undefined
  let outcome: Outcome = 'compacted'
  try {
    const r = await io.compact({ instructions: COMPACT_INSTRUCTIONS })
    if (r.skip !== undefined) {
      verdict = `vetoed: ${render(r.skip)}`
      outcome = 'vetoed'
      io.log(`${LOG_PREFIX}compaction ${verdict}`)
    } else {
      verdict = 'compacted'
    }
  } catch (err) {
    verdict = `refused: ${errorText(err).slice(0, 160)}`
    outcome = 'refused'
    io.log(`${LOG_PREFIX}compaction ${verdict}`)
  } finally {
    await tombstone(io, p.inflight, id, verdict)
  }
  if (atCap) return // the seat's own recorded wake starts the next turn: nothing submitted, the count unchanged
  wake(io, state, outcome) // only after the verdict is on disk, once per consumed request
}

/**
 * True when the request records a wake that is strictly after `now` and at most MAX_WAKE_AHEAD_MS ahead. Only a string
 * counts: a number, null or a missing field is no wake, and a loop marker alone (`loop: true`) is not one either.
 * The field is a claim in a file the seat can write, so this is an accident backstop, not a control.
 */
function wakeArmed(req: Record<string, unknown>, now: number): boolean {
  const wakeFor = req.wake_for
  if (typeof wakeFor !== 'string') return false
  const at = Date.parse(wakeFor)
  return Number.isFinite(at) && now < at && at <= now + MAX_WAKE_AHEAD_MS
}

/**
 * Submit the fixed continuation so the seat takes a turn after its compaction (nothing else would start one).
 * The call passes ONE argument with the key `text` only (never `asUser`: the text is not a person's words).
 * Turn budget: `consume` denies a request at the cap before compacting (or compacts it with no submit when the
 * request records a wake still ahead), so this check only covers the `not attempted` path of a failed in-flight
 * write (nothing is submitted, one log line).
 * Fire and handle: a submit that throws, rejects or is DROPPED by a hook above (it resolves with a `drop` field)
 * is logged in one line and never reaches the caller.
 */
export function wake(io: Io, state: State, outcome: Outcome): void {
  const fail = (err: unknown) => io.log(`${LOG_PREFIX}the continuation could not be submitted: ${oneLine(render(err))}`)
  let text: string
  try {
    text = continuationText(outcome)
  } catch {
    io.log(`${LOG_PREFIX}unknown outcome; no continuation submitted`)
    return
  }
  if (state.chain >= MAX_CHAIN) {
    io.log(`${LOG_PREFIX}turn budget reached (${MAX_CHAIN} continuations in a row); no continuation submitted`)
    return
  }
  state.chain += 1
  try {
    void io.submit(text).then(
      r => {
        const dropped = (r as { drop?: unknown } | undefined)?.drop
        if (dropped !== undefined) fail(dropped)
      },
      fail,
    )
  } catch (err) {
    fail(err)
  }
}

/** Only a person's own gesture resets the budget; the mod's own continuation and every other origin do not. */
export const promptHook =
  (state: State) =>
  async <R>(e: Record<string, any>, next: (e: any) => Promise<R>): Promise<R> => {
    const kind = e.origin?.kind
    if (kind === 'composer' || kind === 'bridge') state.chain = 0
    return next(e)
  }

/**
 * session.compact: answer ONLY a plugin-triggered compaction that carries a fresh,
 * matching in-flight token and a context whose digest agrees with the token and the
 * digest file. Every other case is `next(e)`: the engine's own summary applies and
 * nothing is lost. Never throws.
 */
export function compactHook(io: Io, shape: Shape) {
  return async (e: SessionCompactInput, next: (e: SessionCompactInput) => Promise<SessionCompactResult>): Promise<SessionCompactResult> => {
    if (e.trigger !== 'plugin') return next(e)
    let context: string | undefined
    try {
      context = await guarded(io)
    } catch {
      context = undefined
    }
    if (context === undefined) return next(e)
    const ours: SessionMessage = { role: 'user', text: context, toolUses: [] }
    if (shape === 'replace') return { messages: [ours] }
    const engine = await next(e)
    if (engine.skip !== undefined) return engine
    return { ...engine, messages: [ours, ...engine.messages] }
  }
}

/** The context text when every guard passes; the token is spent on every path that reads it. */
async function guarded(io: Io): Promise<string | undefined> {
  const p = await paths(io)
  if (p === undefined) return undefined
  const token = await readObject(io, p.inflight)
  if (token === undefined || token.consumed === true) return undefined
  const spend = () => tombstone(io, p.inflight, token.request_id)
  const at = typeof token.at === 'number' ? token.at : NaN
  const id = token.request_id
  if (typeof id !== 'string' || Number.isNaN(at) || (await io.now()) - at > TOKEN_MAX_AGE_MS) {
    await spend()
    return undefined
  }
  await spend()
  const [text, digest] = await Promise.all([io.read(p.context), io.read(p.digest)])
  if (text === '' || text.length > MAX_CONTEXT_CHARS) return undefined
  if (digest.trim() !== id || (await sha256(text)) !== id) return undefined
  return text
}
