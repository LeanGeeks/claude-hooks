import { expect, test } from 'claude-code/testing'

import type { HudJob, HudTask } from '../types'
import { countWorking, isAgentPingDue, isCompactionRefused, isExpiring, isIdleCompaction, isTooFar, MAX_PINGS, nextWake, warmPlan } from './warm'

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

test('a timer two hours after the expiry takes pings 51 minutes apart', () => {
  expect(warmPlan(cache(9), NOW + 53 * MIN, NOW)).toEqual({ wakesAt: NOW + 53 * MIN, pings: 1 })
  expect(warmPlan(cache(9), NOW + 53.5 * MIN, NOW)?.pings).toBe(2)
  expect(warmPlan(cache(9), NOW + 104 * MIN, NOW)?.pings).toBe(2)
})

test('no ping when the timer comes before the idle compaction, but one when it only just would', () => {
  expect(warmPlan(cache(9), NOW + 2 * MIN, NOW)).toBe(null)
  expect(warmPlan(cache(9), NOW + 2.5 * MIN, NOW)?.pings).toBe(1)
  expect(warmPlan(cache(9), NOW + 8 * MIN, NOW)?.pings).toBe(1)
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
  const longest = NOW + (2 + MAX_PINGS * 51) * MIN
  expect(warmPlan(cache(9), longest, NOW)?.pings).toBe(MAX_PINGS)
  expect(warmPlan(cache(9), longest + 1, NOW)).toBe(null)
  expect(isTooFar(cache(9), longest, NOW)).toBe(false)
  expect(isTooFar(cache(9), longest + 1, NOW)).toBe(true)
})

test('too far is said of a cold cache too, not of one that is never pinged', () => {
  const far = NOW + 43 * 60 * MIN
  expect(isTooFar(cache(-200), far, NOW)).toBe(true)
  expect(isTooFar({ ttl: '1h', recacheTokens: 135_000 }, far, NOW)).toBe(true)
  expect(isTooFar({ ttl: '1h', recacheTokens: 135_000 }, NOW + 60 * MIN, NOW)).toBe(false)
  expect(isTooFar(cache(9), null, NOW)).toBe(false)
  expect(isTooFar(cache(9, '5m'), far, NOW)).toBe(false)
  expect(isTooFar(cache(9, '1h', 5_000), far, NOW)).toBe(false)
  expect(isTooFar(undefined, far, NOW)).toBe(false)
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

test('a compaction is refused only on a renewed cache with something still to come', () => {
  const wake = NOW + 30 * MIN
  expect(isCompactionRefused(cache(57), wake, 0, 1, NOW)).toBe(true)
  expect(isCompactionRefused(cache(57), wake, 0, MAX_PINGS, NOW)).toBe(true)
  expect(isCompactionRefused(cache(57), null, 1, 1, NOW)).toBe(true)
  expect(isCompactionRefused(cache(57), null, 1, MAX_PINGS, NOW)).toBe(false)
  expect(isCompactionRefused(cache(57), null, 0, 1, NOW)).toBe(false)
  expect(isCompactionRefused(cache(57), wake, 1, 0, NOW)).toBe(false)
  // The near timer was cancelled after its ping, and the next one is days off.
  expect(isCompactionRefused(cache(57), NOW + 43 * 60 * MIN, 0, 1, NOW)).toBe(false)
  expect(isCompactionRefused(cache(57), NOW + 43 * 60 * MIN, 1, 1, NOW)).toBe(true)
  // An earlier ping worked, the ones for this expiry did not.
  expect(isCompactionRefused(cache(6), wake, 1, 1, NOW)).toBe(false)
  expect(isCompactionRefused(undefined, wake, 1, 1, NOW)).toBe(false)
})

test('only a compaction near its time is taken for the idle one', () => {
  expect(isIdleCompaction(NOW, NOW)).toBe(true)
  expect(isIdleCompaction(NOW, NOW - 1.5 * MIN)).toBe(true)
  expect(isIdleCompaction(NOW, NOW - 2 * MIN)).toBe(false)
  expect(isIdleCompaction(NOW, NOW + 5 * MIN)).toBe(true)
  expect(isIdleCompaction(NOW, NOW + 6 * MIN)).toBe(false)
  expect(isIdleCompaction(null, NOW)).toBe(false)
})

test('the cache is expiring in its last nine minutes only', () => {
  expect(isExpiring(cache(10), NOW)).toBe(false)
  expect(isExpiring(cache(9), NOW)).toBe(true)
  expect(isExpiring(cache(0), NOW)).toBe(false)
  expect(isExpiring(undefined, NOW)).toBe(false)
})
