// When to keep the prompt cache warm for a timer or for running agents: no `$`,
// so the tests call it directly.
//
// A timer that fires, or an agent that reports back, after the cache has expired
// pays a cache write for the whole conversation. A keep-warm ping reads the cache
// instead, which restarts its hour. A 1h write costs twice the input price, a
// read 2.5 to 10% of it (December 2026), so one write buys 20 pings or more on
// every Claude model.
//
// Claude Code's idle compaction replaces a long conversation (200k tokens by
// default) with a summary 54 minutes after the last response. No setting moves it
// and a ping does not either, so it is refused, once a ping has worked: the ping
// has to come first, and when none works the compaction goes ahead.
//
// Above a size the user sets, the compaction is wanted: every later request would
// read the whole conversation again. The ping then comes after it, for the case
// that it did not run; when it did, there is too little left to ping for.
//
// A timer's wait is known, so one too long is never started on. An agent's is
// not, so it is pinged for until the pings run out.

import type { AgentInfo } from 'claude-code'

import type { HudJob, HudTask } from '../types'

const MINUTE = 60_000
const TTL_MS = 60 * MINUTE

/** Idle compaction starts with this much left, 54 minutes in; at 53.3 at the earliest of 257 (December 2026). */
const COMPACTION_LEAD_MS = 6 * MINUTE
/** A ping goes out with this much left, 51 minutes in: three tries before the compaction. */
const LEAD_MS = 9 * MINUTE
/** The same for a conversation left to the compaction: 57 minutes in, three tries before the expiry. */
const LARGE_LEAD_MS = 3 * MINUTE
/** A timer that fires this close to the compaction, or the expiry, may start its turn too late. */
const MARGIN_MS = MINUTE
/** About 10 hours. Well under what one write costs, whatever the model. */
export const MAX_PINGS = 12
/** How far around its time the idle compaction is looked for: the 257 began 0.7 minutes early to 3.3 late. */
const COMPACTION_EARLY_MS = 1.5 * MINUTE
const COMPACTION_LATE_MS = 5 * MINUTE
/** Below this a cold turn costs too little to bother. */
export const MIN_TOKENS = 20_000

/** What `$.session.usage()` says of the main conversation's cache. */
export type CacheReading = {
  expiresAt?: number
  ttl: '5m' | '1h'
  recacheTokens?: number
}

/** Whether the conversation is over `limit` tokens, the size up to which it is kept whole. */
export function isLarge(cache: CacheReading | undefined, limit: number): boolean {
  return (cache?.recacheTokens ?? 0) > limit
}

/** How long before the expiry a ping goes out. */
export function leadMs(cache: CacheReading | undefined, limit: number): number {
  return isLarge(cache, limit) ? LARGE_LEAD_MS : LEAD_MS
}

/** How long a wait the pings can cover. */
export function maxWaitMs(cache: CacheReading | undefined, limit: number): number {
  return MAX_PINGS * (TTL_MS - leadMs(cache, limit))
}

export type WarmPlan = { wakesAt: number; pings: number }

/**
 * When the session will next be woken by something with a known time: a timer,
 * or a background `sleep` of the main session's own (an agent's wakes the agent).
 */
export function nextWake(jobs: readonly HudJob[], tasks: readonly HudTask[], now: number): number | null {
  const times = [
    ...jobs.map(job => job.nextFireAt),
    ...tasks.filter(task => !task.isAgents).map(task => task.endsAt),
  ].filter((at): at is number => at !== null && at > now)
  return times.length === 0 ? null : Math.min(...times)
}

/**
 * How many agents are at work and will report back: subagents and teammates in
 * the agent list, and background workflows, whose agents are not in it. A
 * teammate that is idle waits for a message, so nothing is expected of it.
 */
export function countWorking(agents: readonly Pick<AgentInfo, 'status'>[], tasks: readonly HudTask[]): number {
  return (
    agents.filter(({ status }) => status === 'pending' || status === 'running' || status === 'waiting').length +
    tasks.filter(task => task.isWorkflow).length
  )
}

/** Whether to ping for agents at work, given the pings `sent` since the last turn. */
export function isAgentPingDue(cache: CacheReading | undefined, working: number, sent: number, now: number): boolean {
  return working > 0 && sent < MAX_PINGS && isWorthKeeping(cache) && (cache?.expiresAt ?? 0) > now
}

/** When the idle compaction comes, for a cache no ping has renewed since the last response. */
export function idleCompactionAt(expiresAt: number): number {
  return expiresAt - COMPACTION_LEAD_MS
}

/**
 * Whether a compaction comes when the idle one is due. The one for want of room
 * looks the same, and one at the start of a turn may come before `turn.start`
 * has cleared the pings, so at any other time a compaction is let through.
 */
export function isIdleCompaction(dueAt: number | null, now: number): boolean {
  return dueAt !== null && now >= dueAt - COMPACTION_EARLY_MS && now <= dueAt + COMPACTION_LATE_MS
}

/**
 * Whether to refuse the idle compaction: the conversation is not over the limit, a
 * ping has renewed the cache since the last turn, and something that pings go on
 * for is still to come. A timer too far off is not: the conversation would go cold
 * at its full size.
 */
export function isCompactionRefused(
  cache: CacheReading | undefined,
  wakesAt: number | null,
  working: number,
  sent: number,
  now: number,
  limit: number,
): boolean {
  const isRenewed = sent > 0 && cache?.expiresAt !== undefined && cache.expiresAt - now > LEAD_MS
  const isWakeAwaited = wakesAt !== null && !isTooFar(cache, wakesAt, now, limit)
  return !isLarge(cache, limit) && isRenewed && (isWakeAwaited || (working > 0 && sent < MAX_PINGS))
}

/**
 * Whether the idle compaction is still to come and will be let through for the
 * size alone, with something pending that a smaller conversation is kept whole for.
 */
export function isLeftToCompact(
  cache: CacheReading | undefined,
  wakesAt: number | null,
  working: number,
  sent: number,
  now: number,
  limit: number,
): boolean {
  if (cache?.expiresAt === undefined || cache.expiresAt <= now || sent > 0 || !isWorthKeeping(cache) || !isLarge(cache, limit)) {
    return false
  }
  const isWakeLater = wakesAt !== null && wakesAt + MARGIN_MS > idleCompactionAt(cache.expiresAt)
  return working > 0 || (isWakeLater && !isTooFar(cache, wakesAt, now, limit))
}

/** Whether a cold turn would cost enough, and a ping last long enough, to ping. */
export function isWorthKeeping(cache: CacheReading | undefined): boolean {
  return cache?.ttl === '1h' && (cache.recacheTokens ?? 0) >= MIN_TOKENS
}

/**
 * The wait that pings have to cover, to a turn safely begun: from the idle
 * compaction, or from the expiry when the compaction is let through.
 */
function uncoveredMs(cache: CacheReading | undefined, expiresAt: number, wakesAt: number, limit: number): number {
  return wakesAt + MARGIN_MS - (isLarge(cache, limit) ? expiresAt : idleCompactionAt(expiresAt))
}

/**
 * How many pings bridge the cache to the next wake, or null when none should be
 * sent: nothing to wait for, the wake comes before the compaction and the expiry,
 * the cache is already gone or on the 5 minute lifetime (too many pings), or the
 * wait is too long.
 */
export function warmPlan(
  cache: CacheReading | undefined,
  wakesAt: number | null,
  now: number,
  limit: number,
): WarmPlan | null {
  if (cache?.expiresAt === undefined || cache.expiresAt <= now || wakesAt === null || !isWorthKeeping(cache)) {
    return null
  }
  const uncovered = uncoveredMs(cache, cache.expiresAt, wakesAt, limit)
  if (uncovered <= 0) {
    return null
  }
  const pings = Math.ceil(uncovered / (TTL_MS - leadMs(cache, limit)))
  return pings > MAX_PINGS ? null : { wakesAt, pings }
}

/** Whether the next wake is too far off to ping for, the cache still warm or cold since. */
export function isTooFar(cache: CacheReading | undefined, wakesAt: number | null, now: number, limit: number): boolean {
  return (
    wakesAt !== null &&
    isWorthKeeping(cache) &&
    uncoveredMs(cache, cache?.expiresAt ?? now, wakesAt, limit) > maxWaitMs(cache, limit)
  )
}

/** Whether the cache is in its last minutes, the time to ping it. */
export function isExpiring(cache: CacheReading | undefined, now: number, limit: number): boolean {
  return cache?.expiresAt !== undefined && cache.expiresAt > now && cache.expiresAt - now <= leadMs(cache, limit)
}
