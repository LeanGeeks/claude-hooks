import { expect, test } from 'claude-code/testing'

import type { HudJob, HudTask } from '../types'
import { countWorking, isAgentPingDue, isExpiring, MAX_PINGS, nextWake, warmPlan } from './warm'

const MIN = 60_000
const NOW = new Date(2026, 11, 20, 16, 0).getTime()

const job = (nextFireAt: number | null): HudJob => ({ id: 'a', schedule: '', prompt: '', isRecurring: false, nextFireAt })
const task = (endsAt: number | null, isAgents = false, isWorkflow = false): HudTask => ({
  id: 'b',
  label: '',
  startedAt: NOW,
  endsAt,
  isAgents,
  isWorkflow,
})
const cache = (leftMin: number, ttl: '5m' | '1h' = '1h', recacheTokens = 135_000) => ({
  expiresAt: NOW + leftMin * MIN,
  ttl,
  recacheTokens,
})

test('the next wake is the soonest known time still ahead', () => {
  expect(nextWake([job(NOW + 90 * MIN), job(NOW - 1), job(null)], [task(NOW + 80 * MIN), task(null)], NOW)).toBe(
    NOW + 80 * MIN,
  )
  expect(nextWake([], [task(NOW + 80 * MIN, true)], NOW)).toBe(null)
  expect(nextWake([], [], NOW)).toBe(null)
})

test('a timer two hours after the expiry takes pings 55 minutes apart', () => {
  expect(warmPlan(cache(5), NOW + 59 * MIN, NOW)).toEqual({ wakesAt: NOW + 59 * MIN, pings: 1 })
  expect(warmPlan(cache(5), NOW + 59.5 * MIN, NOW)?.pings).toBe(2)
  expect(warmPlan(cache(5), NOW + 112 * MIN, NOW)?.pings).toBe(2)
})

test('no ping when the timer itself comes in time, but one when it only just would', () => {
  expect(warmPlan(cache(5), NOW + 4 * MIN, NOW)).toBe(null)
  expect(warmPlan(cache(5), NOW + 4.5 * MIN, NOW)?.pings).toBe(1)
})

test('no ping without a wake, on a cold, small or 5 minute cache, or before the first response', () => {
  expect(warmPlan(cache(5), null, NOW)).toBe(null)
  expect(warmPlan(cache(0), NOW + 60 * MIN, NOW)).toBe(null)
  expect(warmPlan(cache(5, '1h', 5_000), NOW + 60 * MIN, NOW)).toBe(null)
  expect(warmPlan({ expiresAt: NOW + MIN, ttl: '1h' }, NOW + 60 * MIN, NOW)).toBe(null)
  expect(warmPlan(cache(5, '5m'), NOW + 60 * MIN, NOW)).toBe(null)
  expect(warmPlan(undefined, NOW + 60 * MIN, NOW)).toBe(null)
})

test('a wait beyond the ping limit is left to go cold', () => {
  const longest = NOW + (4 + MAX_PINGS * 55) * MIN
  expect(warmPlan(cache(5), longest, NOW)?.pings).toBe(MAX_PINGS)
  expect(warmPlan(cache(5), longest + 1, NOW)).toBe(null)
})

test('agents at work are counted, with workflows; idle and ended ones are not', () => {
  const agents = (['pending', 'running', 'waiting', 'idle', 'completed', 'failed', 'killed'] as const).map(status => ({ status }))
  expect(countWorking(agents, [])).toBe(3)
  expect(countWorking([], [task(null), task(null, false, true)])).toBe(1)
})

test('agents are pinged for until the pings run out, on a warm cache worth keeping', () => {
  expect(isAgentPingDue(cache(5), 1, 0, NOW)).toBe(true)
  expect(isAgentPingDue(cache(5), 1, MAX_PINGS - 1, NOW)).toBe(true)
  expect(isAgentPingDue(cache(5), 1, MAX_PINGS, NOW)).toBe(false)
  expect(isAgentPingDue(cache(5), 0, 0, NOW)).toBe(false)
  expect(isAgentPingDue(cache(0), 1, 0, NOW)).toBe(false)
  expect(isAgentPingDue(cache(5, '5m'), 1, 0, NOW)).toBe(false)
  expect(isAgentPingDue(cache(5, '1h', 5_000), 1, 0, NOW)).toBe(false)
  expect(isAgentPingDue(undefined, 1, 0, NOW)).toBe(false)
})

test('the cache is expiring in its last five minutes only', () => {
  expect(isExpiring(cache(6), NOW)).toBe(false)
  expect(isExpiring(cache(5), NOW)).toBe(true)
  expect(isExpiring(cache(0), NOW)).toBe(false)
  expect(isExpiring(undefined, NOW)).toBe(false)
})
