import { expect, test } from 'claude-code/testing'

import { AGENT_PING_AFTER_MS, agentPingIn, isAgentMiss, MAX_AGENT_PINGS, warmthOf, withAgent } from './warm-agents'
import type { WarmableAgent } from './warm-agents'

const MIN = 60_000
const NOW = new Date(2026, 11, 30, 12, 0).getTime()
const DUE = NOW + AGENT_PING_AFTER_MS

const agent = (over: Partial<WarmableAgent> = {}): WarmableAgent => ({
  id: 'a1',
  status: 'running',
  tokenCount: 100_000,
  lastRequest: { at: NOW, model: 'claude-opus-5-6', cacheTtl: '5m' },
  ...over,
})
const isDue = (one: WarmableAgent, at = DUE, known = {}) => agentPingIn(one, known, at) === 0

test('an agent is due from 4.5 minutes after its request until the cache has expired', () => {
  expect(agentPingIn(agent(), {}, DUE - 1)).toBe(1)
  expect(isDue(agent())).toBe(true)
  expect(isDue(agent(), NOW + 5 * MIN - 1)).toBe(true)
  expect(agentPingIn(agent(), {}, NOW + 5 * MIN)).toBe(null)
})

test('only an agent that will go on is pinged for, on a 5 minute cache worth keeping', () => {
  expect(isDue(agent({ status: 'waiting' }))).toBe(true)
  for (const status of ['pending', 'idle', 'completed', 'failed', 'killed'] as const) {
    expect(isDue(agent({ status }))).toBe(false)
  }
  expect(isDue(agent({ tokenCount: 19_999 }))).toBe(false)
  expect(isDue(agent({ lastRequest: undefined }))).toBe(false)
  expect(isDue(agent({ lastRequest: { at: NOW, model: 'claude-opus-5-6', cacheTtl: '1h' } }))).toBe(false)
  expect(isDue(agent({ lastRequest: { at: NOW, model: 'glm-5.4', cacheTtl: '5m' } }))).toBe(false)
  expect(isDue(agent({ lastRequest: { at: NOW, model: 'us.anthropic.claude-opus-5-6', cacheTtl: '5m' } }))).toBe(true)
  expect(isDue(agent({ lastRequest: { at: NOW, model: 'claude-opus-5-6' } }))).toBe(false)
})

test('a ping counts for the request it was sent after, and no other', () => {
  const pinged = { requestAt: NOW, warmAt: NOW + 4 * MIN, sent: 1, isStopped: false }
  expect(isDue(agent(), DUE, { a1: pinged })).toBe(false)
  expect(isDue(agent(), DUE + 4 * MIN, { a1: pinged })).toBe(true)
  expect(isDue(agent(), DUE, { a1: { ...pinged, requestAt: NOW - MIN } })).toBe(true)
  expect(warmthOf(agent(), { a1: { ...pinged, requestAt: NOW - MIN } })?.sent).toBe(0)
})

test('no ping once stopped, or past the most there may be', () => {
  const entry = { requestAt: NOW, warmAt: NOW, sent: 0, isStopped: false }
  expect(isDue(agent(), DUE, { a1: { ...entry, isStopped: true } })).toBe(false)
  expect(isDue(agent(), DUE, { a1: { ...entry, sent: MAX_AGENT_PINGS - 1 } })).toBe(true)
  expect(isDue(agent(), DUE, { a1: { ...entry, sent: MAX_AGENT_PINGS } })).toBe(false)
})

// Both measured on 2.1.358: the last step small, and the last step most of the context.
test('a ping is a miss when it sent more than it read', () => {
  const usage = { input_tokens: 47, output_tokens: 4, cache_read_input_tokens: 50_465, cache_creation_input_tokens: 0 }
  expect(isAgentMiss(usage)).toBe(false)
  expect(isAgentMiss({ ...usage, input_tokens: 37_819, cache_read_input_tokens: 12_367 })).toBe(true)
  expect(isAgentMiss({ ...usage, input_tokens: 0, cache_read_input_tokens: 0 })).toBe(false)
})

test('agents no longer listed are forgotten', () => {
  const entry = { requestAt: NOW, warmAt: NOW, sent: 1, isStopped: false }
  expect(withAgent({ gone: entry, a2: entry }, 'a1', { ...entry, sent: 2 }, [{ id: 'a1' }, { id: 'a2' }])).toEqual({
    a2: entry,
    a1: { ...entry, sent: 2 },
  })
})
