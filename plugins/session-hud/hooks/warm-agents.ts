// When to keep a subagent's own prompt cache warm: no `$`, so the tests call it
// directly.
//
// Claude Code gives a subagent the 5 minute cache, so one that waits longer than
// that inside a tool call (a `sleep`, a build) writes its whole conversation again
// when it goes on. A ping reads the cache instead, which starts its 5 minutes over.
//
// A ping goes out before the agent's last tool results are in the cache for it, so
// it sends those uncached, and they are written again afterwards. That is little,
// unless the last step read most of what the agent knows: then the ping counts as
// a miss, and there are no more until the agent's next request.
//
// Replayed over 912 agents of 30 days (December 2026): $3,422 of cache use with no
// pings, $2,890 with the 1 hour cache, $2,504 with these.

import type { AgentInfo, ModelUsage } from 'claude-code'

import type { HudAgentWarmth, HudWarmAgent } from '../types'
import { MIN_TOKENS } from './warm'

const MINUTE = 60_000
/** The lifetime as documented. In practice an entry was found up to 311 s after the request, never past 312. */
const TTL_MS = 5 * MINUTE
/** A ping goes out this long after the cache was last used: later saves next to nothing, and leaves no time to retry. */
export const AGENT_PING_AFTER_MS = 4.5 * MINUTE
/** 54 minutes. Of 2, 6, 12 and 24 this came out cheapest in the replay. */
export const MAX_AGENT_PINGS = 12

export type WarmableAgent = Pick<AgentInfo, 'id' | 'status' | 'tokenCount' | 'lastRequest'>

/** What is known of the agent's cache: its last request, and the pings since. */
export function warmthOf(agent: WarmableAgent, known: HudAgentWarmth['agents']): HudWarmAgent | null {
  const requestAt = agent.lastRequest?.at
  if (requestAt === undefined) {
    return null
  }
  const entry = known[agent.id]
  return entry?.requestAt === requestAt ? entry : { requestAt, warmAt: requestAt, sent: 0, isStopped: false }
}

/**
 * How long until the agent's cache is to be pinged, 0 when it is due; null when it
 * is not to be, as things stand. One with a failed ping stays due until its cache
 * has expired.
 */
export function agentPingIn(agent: WarmableAgent, known: HudAgentWarmth['agents'], now: number): number | null {
  const warmth = warmthOf(agent, known)
  const isAtWork = agent.status === 'running' || agent.status === 'waiting'
  if (
    warmth === null ||
    warmth.isStopped ||
    warmth.sent >= MAX_AGENT_PINGS ||
    !isAtWork ||
    agent.lastRequest?.cacheTtl !== '5m' ||
    // z.ai says 5 minutes too, and keeps its cache for longer whatever it is asked.
    !agent.lastRequest.model.includes('claude') ||
    agent.tokenCount < MIN_TOKENS ||
    now - warmth.warmAt >= TTL_MS
  ) {
    return null
  }
  return Math.max(0, warmth.warmAt + AGENT_PING_AFTER_MS - now)
}

/** Whether a ping sent more than it read: no use, and dear if repeated. */
export function isAgentMiss(usage: ModelUsage): boolean {
  return usage.input_tokens + usage.cache_creation_input_tokens > usage.cache_read_input_tokens
}

/** The record with one agent's entry replaced, and without the agents no longer listed. */
export function withAgent(
  known: HudAgentWarmth['agents'],
  id: string,
  entry: HudWarmAgent,
  listed: readonly { id: string }[],
): HudAgentWarmth['agents'] {
  const ids = new Set(listed.map(agent => agent.id))
  return { ...Object.fromEntries(Object.entries(known).filter(([key]) => ids.has(key))), [id]: entry }
}
