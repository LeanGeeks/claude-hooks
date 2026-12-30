// The agent-panel row bodies: a port of .claude/statusline/subagent.py
// `build_rows` and its `format_*` helpers.
//
// Pure: the agents, the environment, the time and the width budget in, every
// row's body and the column widths out. It reads nothing through `$`, so
// register.ts owns every call on the engine.
//
// Layout (metadata first, description last so only the description truncates):
//
//     Explore-2      Opus · high     ctx 38%    1m12s   warm 4m    searching for callers
//
// What differs from subagent.py, on purpose (brd D3, architecture §4, §5):
// - Effort is only what is known: the level the agent's last request carried,
//   or, before its first request, the level set for it. No `~`, no session
//   effort, no catalogue default, no `high` fallback.
// - The cache clock is the last request's `at` and `cacheTtl`, not the agent
//   transcript's mtime and recorded TTL.
// - The model is the last request's model, else the agent's.
// - Control characters in the model-written name and label are stripped
//   (SGR escapes kept; line breaks and tabs become a space).

import type { AgentInfo, AgentRequest } from 'claude-code'
import { inferProviderBilling, normalizeModelName } from './names'

/** The fields of an agent a row is built from; `AgentInfo` fits it. */
export type RowAgent = Pick<AgentInfo, 'id'> &
  Partial<
    Pick<
      AgentInfo,
      | 'status'
      | 'startTime'
      | 'label'
      | 'description'
      | 'name'
      | 'model'
      | 'effort'
      | 'contextWindowSize'
      | 'tokenCount'
      | 'lastRequest'
    >
  >

/** The environment variables a row reads, as `$.env.get` answers them. */
export type RowEnv = {
  NO_COLOR?: string
  CC_STATUS_NO_COLOR?: string
  ANTHROPIC_BASE_URL?: string
  ANTHROPIC_AUTH_TOKEN?: string
}

/**
 * When session-hud last pinged each agent's cache, by agent id, and the request it
 * pinged for: the engine's own `lastRequest` does not know of a ping.
 */
export type RowPings = Readonly<Record<string, { requestAt: number; warmAt: number }>>

/** Every row's body by agent id, and the column widths that laid them out. */
export type Layout = {
  bodies: Record<string, string>
  /** The column widths as one comparable key; equal keys mean aligned rows. */
  widths: string
}

// ---------------------------------------------------------------------------
// Text measured as Python measures it: by code point, SGR escapes zero-width.
// ---------------------------------------------------------------------------

const SGR_ANY = /\x1b\[[0-9;]*m/g
const SGR_SPLIT = /(\x1b\[[0-9;]*m)/

function chars(text: string): string[] {
  return Array.from(text)
}

function length(text: string): number {
  return chars(text).length
}

function ljust(text: string, width: number): string {
  return text + ' '.repeat(Math.max(0, width - length(text)))
}

function rjust(text: string, width: number): string {
  return ' '.repeat(Math.max(0, width - length(text))) + text
}

// Python's str.strip() whitespace, enough for "is there any visible text".
function isBlank(text: string): boolean {
  return text.trim() === ''
}

export function visibleWidth(text: string): number {
  return length(text.replace(SGR_ANY, ''))
}

// ---------------------------------------------------------------------------
// Model-written text
// ---------------------------------------------------------------------------

const CSI = /\x1b\[[0-?]*[ -/]*[@-~]/g
const OSC = /\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?/g
const OTHER_ESCAPE = /\x1b[@-_]?/g
const LINE_BREAKS = /[\t\n\v\f\r]+/g
const CONTROLS = /[\x00-\x1f\x7f-\x9f]/g

/**
 * Strip control characters other than SGR escapes from model-written text.
 *
 * The body may hold SGR styles; any other escape the engine drops, and a line
 * break would make the row taller. Line breaks and tabs become one space so
 * words stay apart; every other control character and escape is removed.
 */
export function sanitizeText(text: string): string {
  return text
    .split(SGR_SPLIT)
    .map((part, i) =>
      i % 2 === 1
        ? part
        : part
            .replace(OSC, '')
            .replace(CSI, '')
            .replace(OTHER_ESCAPE, '')
            .replace(LINE_BREAKS, ' ')
            .replace(CONTROLS, ''),
    )
    .join('')
}

// ---------------------------------------------------------------------------
// Colour
// ---------------------------------------------------------------------------

const DIM = '2'
const CYAN = '36'
export const EFFORT_COLORS: Readonly<Record<string, string>> = {
  low: '34',
  medium: '32',
  high: '33',
  xhigh: '35',
  max: '31',
}
const STATUS_COLORS: Readonly<Record<string, string>> = {
  completed: '32',
  failed: '31',
  killed: '31',
}

// Close each attribute specifically rather than with a blanket reset. Claude
// Code dims the row unless selected and bolds it while viewed; a \x1b[0m in the
// middle of the body would drop that styling for everything after it. 39
// restores the default foreground, 22 the default intensity.
const SGR_CLOSERS: Readonly<Record<string, string>> = { [DIM]: '22' }

export function colorEnabled(env: RowEnv): boolean {
  if ((env.CC_STATUS_NO_COLOR ?? '').trim() === '1') {
    return false
  }
  return (env.NO_COLOR ?? '').trim() === ''
}

export function paint(text: string, code: string | undefined, enabled: boolean): string {
  if (!enabled || !code || isBlank(text)) {
    return text
  }
  return `\x1b[${code}m${text}\x1b[${SGR_CLOSERS[code] ?? '39'}m`
}

// ---------------------------------------------------------------------------
// Cell formatters
// ---------------------------------------------------------------------------

function isNumber(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value)
}

/** Elapsed time for the state cell: 45s, 1m12s, 2h05m. */
export function formatElapsed(seconds: number): string {
  const s = Math.max(0, Math.trunc(seconds))
  if (s < 60) {
    return `${s}s`
  }
  if (s < 3600) {
    return `${Math.trunc(s / 60)}m${String(s % 60).padStart(2, '0')}s`
  }
  return `${Math.trunc(s / 3600)}h${String(Math.trunc((s % 3600) / 60)).padStart(2, '0')}m`
}

/** Coarse duration for the cache cell: 45s, 58m, 2h15m (statusline.py `format_cache_age`). */
export function formatCacheAge(seconds: number): string {
  const s = Math.max(0, Math.trunc(seconds))
  if (s < 60) {
    return `${s}s`
  }
  if (s < 3600) {
    return `${Math.trunc(s / 60)}m`
  }
  return `${Math.trunc(s / 3600)}h${String(Math.trunc((s % 3600) / 60)).padStart(2, '0')}m`
}

/**
 * Right-hand state cell: elapsed while running, the outcome once settled.
 *
 * The agent carries no end time, so a running clock would keep ticking after
 * the agent stopped: show the outcome instead.
 */
export function formatState(agent: RowAgent, nowMs: number): [string, string | undefined] {
  const status = agent.status ?? ''
  const settled = Object.hasOwn(STATUS_COLORS, status) ? STATUS_COLORS[status] : undefined
  if (settled) {
    return [status === 'completed' ? 'done' : status, settled]
  }
  if (!isNumber(agent.startTime)) {
    return ['', undefined]
  }
  return [formatElapsed(nowMs / 1000 - agent.startTime / 1000), DIM]
}

/** The context share, or undefined when the window is unknown; the colour. */
export function formatContext(agent: RowAgent): [number | undefined, string] {
  const window = agent.contextWindowSize
  const tokens = agent.tokenCount
  if (!isNumber(window) || window <= 0 || !isNumber(tokens)) {
    return [undefined, DIM]
  }
  const pct = Math.trunc(Math.max(0, Math.min(100, (tokens * 100) / window)))
  return [pct, pct < 50 ? '32' : pct < 80 ? '33' : '31']
}

function lastRequestOf(agent: RowAgent): AgentRequest | undefined {
  const request = agent.lastRequest
  return request !== null && typeof request === 'object' ? request : undefined
}

/**
 * The effort that is known for an agent (architecture §4), or undefined.
 *
 * - Provider not `claude`: none; a provider that ignores the parameter must not
 *   appear to honour it.
 * - With a last request: what that request carried, and none when it carried none.
 * - Before the first request: the effort set for the agent, if any.
 */
export function knownEffort(agent: RowAgent, provider: string): [string, string | undefined] | undefined {
  if (provider !== 'claude') {
    return undefined
  }
  const request = lastRequestOf(agent)
  const value: unknown = request ? request.effort : agent.effort
  if (isNumber(value)) {
    return [String(value), undefined]
  }
  if (typeof value === 'string' && Object.hasOwn(EFFORT_COLORS, value)) {
    return [value, EFFORT_COLORS[value]]
  }
  return undefined
}

/** Model label plus the known effort, e.g. 'Opus · high'; the effort's colour. */
export function formatModel(agent: RowAgent, provider: string): [string, string | undefined] {
  const request = lastRequestOf(agent)
  const raw = (request && typeof request.model === 'string' && request.model) || agent.model || ''
  const label = raw ? normalizeModelName(raw, provider) : '?'
  const effort = knownEffort(agent, provider)
  if (!effort) {
    return [label, undefined]
  }
  return [`${label} · ${effort[0]}`, effort[1]]
}

const TTL_SECONDS: Readonly<Record<string, number>> = { '5m': 300, '1h': 3600 }

/**
 * Prompt cache cell from the last request (architecture §5): ['warm', '4m',
 * colour], or undefined when there is no request to speak of.
 *
 * statusline.py `cache_state`, with the request's `at` as the last activity
 * and its `cacheTtl` as the TTL. A ping of session-hud's since that
 * request is later activity.
 */
export function formatCache(agent: RowAgent, nowMs: number, pings: RowPings = {}): [string, string, string] | undefined {
  const request = lastRequestOf(agent)
  if (!request || !isNumber(request.at)) {
    return undefined
  }
  const ping = Object.hasOwn(pings, agent.id) ? pings[agent.id] : undefined
  const last = (ping?.requestAt === request.at ? Math.max(ping.warmAt, request.at) : request.at) / 1000
  const now = nowMs / 1000
  const ttl = request.cacheTtl ? TTL_SECONDS[request.cacheTtl] : undefined
  if (!ttl) {
    return ['idle', formatCacheAge(now - last), DIM]
  }
  const remaining = last + ttl - now
  if (remaining <= 0) {
    return ['cold', formatCacheAge(now - last), DIM]
  }
  // Warn inside the last tenth of the window, but never on less than a minute
  // of warning: a 5m TTL would otherwise flip to yellow at 30s.
  const warnAt = Math.max(60, ttl * 0.1)
  return ['warm', formatCacheAge(remaining), remaining < warnAt ? '33' : '32']
}

// ---------------------------------------------------------------------------
// Truncation
// ---------------------------------------------------------------------------

export function truncate(text: string, width: number): string {
  if (width <= 0) {
    return ''
  }
  const all = chars(text)
  if (all.length <= width) {
    return text
  }
  if (width === 1) {
    return '…'
  }
  return all.slice(0, width - 1).join('') + '…'
}

const SGR_AT = /\x1b\[[0-9;]*m/y

/**
 * Hard-cap a rendered row at `width` visible columns, keeping escapes intact.
 *
 * Only bites when the fixed cells alone overrun a very narrow row: the
 * description is already fitted before this. Cutting on raw length would slice
 * an escape sequence in half, so step over them instead.
 */
export function truncateVisible(text: string, width: number): string {
  if (width <= 0) {
    return ''
  }
  if (visibleWidth(text) <= width) {
    return text
  }
  const out: string[] = []
  let seen = 0
  let i = 0
  while (i < text.length && seen < width) {
    SGR_AT.lastIndex = i
    const match = SGR_AT.exec(text)
    if (match) {
      out.push(match[0])
      i += match[0].length
      continue
    }
    const ch = String.fromCodePoint(text.codePointAt(i)!)
    out.push(ch)
    seen += 1
    i += ch.length
  }
  // The cut may have dropped a cell's closing code; end styling explicitly.
  if (out.some(chunk => chunk.startsWith('\x1b['))) {
    out.push('\x1b[39m\x1b[22m')
  }
  return out.join('')
}

// ---------------------------------------------------------------------------
// Rendering
// ---------------------------------------------------------------------------

export const GAP = '   '
const DEFAULT_COLUMNS = 80

type Cells = {
  id: string
  name: string
  model: string
  effortCode: string | undefined
  contextPct: number | undefined
  contextCode: string
  context: string
  state: string
  stateCode: string | undefined
  cacheWord: string | undefined
  cacheAge: string | undefined
  cacheCode: string | undefined
  cache: string
  description: string
}

function budgetOf(columns: unknown): number {
  if (!isNumber(columns)) {
    return DEFAULT_COLUMNS
  }
  const budget = Math.trunc(columns)
  return budget > 0 ? budget : DEFAULT_COLUMNS
}

/**
 * Every agent's row body, padded to the widest cell of each column.
 *
 * @param agents the decorated rows: `local_agent`s with a row
 * @param env the variables of RowEnv
 * @param nowMs the time, as `$.clock.now()` answers it
 * @param columns the row's width budget; 80 when absent or not positive
 * @param pings what session-hud says of its pings; none when it is not loaded
 */
export function buildRows(
  agents: readonly RowAgent[],
  env: RowEnv,
  nowMs: number,
  columns?: number,
  pings: RowPings = {},
): Layout {
  const colored = colorEnabled(env)
  const [provider] = inferProviderBilling(
    (env.ANTHROPIC_BASE_URL ?? '').trim() || undefined,
    (env.ANTHROPIC_AUTH_TOKEN ?? '').trim() || undefined,
  )

  // Pass 1: plain cells, so column widths ignore the escape codes.
  const cells: Cells[] = []
  for (const agent of agents) {
    if (agent === null || typeof agent !== 'object' || !agent.id) {
      continue
    }
    const [model, effortCode] = formatModel(agent, provider)
    const [contextPct, contextCode] = formatContext(agent)
    const [state, stateCode] = formatState(agent, nowMs)
    const cache = formatCache(agent, nowMs, pings)
    cells.push({
      id: agent.id,
      name: sanitizeText(String(agent.name || '')),
      model,
      effortCode,
      contextPct,
      contextCode,
      context: '',
      state,
      stateCode,
      cacheWord: cache?.[0],
      cacheAge: cache?.[1],
      cacheCode: cache?.[2],
      cache: '',
      description: sanitizeText(String(agent.label || agent.description || '')),
    })
  }
  if (cells.length === 0) {
    return { bodies: {}, widths: '' }
  }

  const max = (values: number[]): number => values.reduce((a, b) => Math.max(a, b), 0)
  const nameWidth = max(cells.map(c => length(c.name)))
  const modelWidth = max(cells.map(c => length(c.model)))
  const stateWidth = max(cells.map(c => length(c.state)))
  const pctWidth = max(cells.map(c => (c.contextPct === undefined ? 1 : String(c.contextPct).length)))
  for (const c of cells) {
    const value = c.contextPct === undefined ? '?' : String(c.contextPct)
    c.context = `ctx ${rjust(value, pctWidth)}%`
  }

  // The whole cache column is dropped when nothing is known: an agent panel
  // full of agents that have not answered yet should not carry an empty column.
  const ageWidth = max(cells.filter(c => c.cacheAge).map(c => length(c.cacheAge!)))
  for (const c of cells) {
    c.cache = c.cacheAge ? `${c.cacheWord} ${rjust(c.cacheAge, ageWidth)}` : ''
  }
  const cacheWidth = max(cells.map(c => length(c.cache)))

  const budget = budgetOf(columns)

  // Pass 2: pad, colour, fit the description into what is left.
  const bodies: Record<string, string> = {}
  for (const c of cells) {
    const fixed: string[] = []
    if (nameWidth) {
      fixed.push(paint(ljust(c.name, nameWidth), CYAN, colored))
    }
    const modelCell = ljust(c.model, modelWidth)
    fixed.push(c.effortCode ? paint(modelCell, c.effortCode, colored) : modelCell)
    fixed.push(paint(c.context, c.contextCode, colored))
    if (stateWidth) {
      fixed.push(paint(rjust(c.state, stateWidth), c.stateCode, colored))
    }
    if (cacheWidth) {
      fixed.push(paint(ljust(c.cache, cacheWidth), c.cacheCode, colored))
    }
    const prefix = fixed.join(GAP)

    const remaining = budget - visibleWidth(prefix) - GAP.length
    const description = remaining >= 4 ? truncate(c.description, remaining) : ''
    const content = prefix + (description ? GAP + paint(description, DIM, colored) : '')
    bodies[c.id] = truncateVisible(content, budget)
  }

  const widths = [nameWidth, modelWidth, pctWidth, stateWidth, ageWidth, cacheWidth].join(',')
  return { bodies, widths }
}
