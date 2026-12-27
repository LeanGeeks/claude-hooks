// When to keep the prompt cache warm for a timer or for running agents: no `$`,
// so the tests call it directly.
//
// A timer that fires, or an agent that reports back, after the cache has expired
// pays a cache write for the whole conversation. A keep-warm ping reads the cache
// instead, which restarts its hour. A 1h write costs twice the input price, a
// read 2.5 to 10% of it (December 2026), so one write buys 20 pings or more on
// every Claude model.
//
// A timer's wait is known, so one too long is never started on. An agent's is
// not, so it is pinged for until the pings run out.

import type { AgentInfo } from 'claude-code'

import type { HudJob, HudTask } from '../types'

const MINUTE = 60_000
const TTL_MS = 60 * MINUTE

/** A ping goes out with this much left, 55 minutes in, which leaves room to retry. */
export const LEAD_MS = 5 * MINUTE
/** A timer that fires this close to the expiry may start its turn too late. */
const MARGIN_MS = MINUTE
/** About 11 hours. Well under what one write costs, whatever the model. */
export const MAX_PINGS = 12
/** Below this a cold turn costs too little to bother. */
export const MIN_TOKENS = 20_000

/** What `$.session.usage()` says of the main conversation's cache. */
export type CacheReading = {
  expiresAt?: number
  ttl: '5m' | '1h'
  recacheTokens?: number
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

/** Whether a cold turn would cost enough, and a ping last long enough, to ping. */
export function isWorthKeeping(cache: CacheReading | undefined): boolean {
  return cache?.ttl === '1h' && (cache.recacheTokens ?? 0) >= MIN_TOKENS
}

/**
 * How many pings bridge the cache to the next wake, or null when none should be
 * sent: nothing to wait for, the cache outlives the wait or is already gone, it
 * is on the 5 minute lifetime (too many pings), or the wait is too long.
 */
export function warmPlan(cache: CacheReading | undefined, wakesAt: number | null, now: number): WarmPlan | null {
  if (cache?.expiresAt === undefined || cache.expiresAt <= now || wakesAt === null || !isWorthKeeping(cache)) {
    return null
  }
  const uncovered = wakesAt + MARGIN_MS - cache.expiresAt
  if (uncovered <= 0) {
    return null
  }
  const pings = Math.ceil(uncovered / (TTL_MS - LEAD_MS))
  return pings > MAX_PINGS ? null : { wakesAt, pings }
}

/** Whether the cache is in its last minutes, the time to ping it. */
export function isExpiring(cache: CacheReading | undefined, now: number): boolean {
  return cache?.expiresAt !== undefined && cache.expiresAt > now && cache.expiresAt - now <= LEAD_MS
}
