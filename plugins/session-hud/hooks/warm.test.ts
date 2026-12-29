import { expect, test } from 'claude-code/testing'

import type { HudJob, HudTask } from '../types'
import { countWorking, isAgentPingDue, isCompactionRefused, isExpiring, isIdleCompaction, isLeftToCompact, isTooFar, MAX_PINGS, nextWake, warmPlan } from './warm'

const MIN = 60_000
const LIMIT = 450_000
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
  expect(warmPlan(cache(9), NOW + 53 * MIN, NOW, LIMIT)).toEqual({ wakesAt: NOW + 53 * MIN, pings: 1 })
  expect(warmPlan(cache(9), NOW + 53.5 * MIN, NOW, LIMIT)?.pings).toBe(2)
  expect(warmPlan(cache(9), NOW + 104 * MIN, NOW, LIMIT)?.pings).toBe(2)
})

test('no ping when the timer comes before the idle compaction, but one when it only just would', () => {
  expect(warmPlan(cache(9), NOW + 2 * MIN, NOW, LIMIT)).toBe(null)
  expect(warmPlan(cache(9), NOW + 2.5 * MIN, NOW, LIMIT)?.pings).toBe(1)
  expect(warmPlan(cache(9), NOW + 8 * MIN, NOW, LIMIT)?.pings).toBe(1)
})

test('no ping without a wake, on a cold, small or 5 minute cache, or before the first response', () => {
  expect(warmPlan(cache(5), null, NOW, LIMIT)).toBe(null)
  expect(warmPlan(cache(0), NOW + 60 * MIN, NOW, LIMIT)).toBe(null)
  expect(warmPlan(cache(5, '1h', 5_000), NOW + 60 * MIN, NOW, LIMIT)).toBe(null)
  expect(warmPlan({ expiresAt: NOW + MIN, ttl: '1h' }, NOW + 60 * MIN, NOW, LIMIT)).toBe(null)
  expect(warmPlan(cache(5, '5m'), NOW + 60 * MIN, NOW, LIMIT)).toBe(null)
  expect(warmPlan(undefined, NOW + 60 * MIN, NOW, LIMIT)).toBe(null)
})

test('a wait beyond the ping limit is left to go cold', () => {
  const longest = NOW + (2 + MAX_PINGS * 51) * MIN
  expect(warmPlan(cache(9), longest, NOW, LIMIT)?.pings).toBe(MAX_PINGS)
  expect(warmPlan(cache(9), longest + 1, NOW, LIMIT)).toBe(null)
  expect(isTooFar(cache(9), longest, NOW, LIMIT)).toBe(false)
  expect(isTooFar(cache(9), longest + 1, NOW, LIMIT)).toBe(true)
})

test('too far is said of a cold cache too, not of one that is never pinged', () => {
  const far = NOW + 43 * 60 * MIN
  expect(isTooFar(cache(-200), far, NOW, LIMIT)).toBe(true)
  expect(isTooFar({ ttl: '1h', recacheTokens: 135_000 }, far, NOW, LIMIT)).toBe(true)
  expect(isTooFar({ ttl: '1h', recacheTokens: 135_000 }, NOW + 60 * MIN, NOW, LIMIT)).toBe(false)
  expect(isTooFar(cache(9), null, NOW, LIMIT)).toBe(false)
  expect(isTooFar(cache(9, '5m'), far, NOW, LIMIT)).toBe(false)
  expect(isTooFar(cache(9, '1h', 5_000), far, NOW, LIMIT)).toBe(false)
  expect(isTooFar(undefined, far, NOW, LIMIT)).toBe(false)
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
  expect(isCompactionRefused(cache(57), wake, 0, 1, NOW, LIMIT)).toBe(true)
  expect(isCompactionRefused(cache(57), wake, 0, MAX_PINGS, NOW, LIMIT)).toBe(true)
  expect(isCompactionRefused(cache(57), null, 1, 1, NOW, LIMIT)).toBe(true)
  expect(isCompactionRefused(cache(57), null, 1, MAX_PINGS, NOW, LIMIT)).toBe(false)
  expect(isCompactionRefused(cache(57), null, 0, 1, NOW, LIMIT)).toBe(false)
  expect(isCompactionRefused(cache(57), wake, 1, 0, NOW, LIMIT)).toBe(false)
  // The near timer was cancelled after its ping, and the next one is days off.
  expect(isCompactionRefused(cache(57), NOW + 43 * 60 * MIN, 0, 1, NOW, LIMIT)).toBe(false)
  expect(isCompactionRefused(cache(57), NOW + 43 * 60 * MIN, 1, 1, NOW, LIMIT)).toBe(true)
  // An earlier ping worked, the ones for this expiry did not.
  expect(isCompactionRefused(cache(6), wake, 1, 1, NOW, LIMIT)).toBe(false)
  expect(isCompactionRefused(undefined, wake, 1, 1, NOW, LIMIT)).toBe(false)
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
  expect(isExpiring(cache(10), NOW, LIMIT)).toBe(false)
  expect(isExpiring(cache(9), NOW, LIMIT)).toBe(true)
  expect(isExpiring(cache(0), NOW, LIMIT)).toBe(false)
  expect(isExpiring(undefined, NOW, LIMIT)).toBe(false)
})

test('over the limit the ping waits for the idle compaction, and covers to the expiry', () => {
  const large = (leftMin: number) => cache(leftMin, '1h', 450_001)
  expect(isExpiring(large(4), NOW, LIMIT)).toBe(false)
  expect(isExpiring(large(3), NOW, LIMIT)).toBe(true)
  expect(isExpiring(cache(9, '1h', 450_000), NOW, LIMIT)).toBe(true)
  expect(warmPlan(large(3), NOW + 2 * MIN, NOW, LIMIT)).toBe(null)
  expect(warmPlan(large(3), NOW + 2.5 * MIN, NOW, LIMIT)?.pings).toBe(1)
  expect(warmPlan(large(3), NOW + 59.5 * MIN, NOW, LIMIT)?.pings).toBe(2)
  const longest = NOW + (2 + MAX_PINGS * 57) * MIN
  expect(isTooFar(large(3), longest, NOW, LIMIT)).toBe(false)
  expect(isTooFar(large(3), longest + 1, NOW, LIMIT)).toBe(true)
})

test('over the limit no compaction is refused, however late it comes', () => {
  const wake = NOW + 30 * MIN
  expect(isCompactionRefused(cache(57, '1h', 450_000), wake, 1, 1, NOW, LIMIT)).toBe(true)
  expect(isCompactionRefused(cache(57, '1h', 450_001), wake, 1, 1, NOW, LIMIT)).toBe(false)
  expect(isCompactionRefused(cache(57), wake, 1, 1, NOW, 0)).toBe(false)
})

test('a compaction is announced over the limit only, for a wait that outlasts it', () => {
  const large = cache(30, '1h', 500_000)
  expect(isLeftToCompact(large, NOW + 90 * MIN, 0, 0, NOW, LIMIT)).toBe(true)
  expect(isLeftToCompact(large, null, 1, 0, NOW, LIMIT)).toBe(true)
  expect(isLeftToCompact(large, NOW + 24 * MIN, 0, 0, NOW, LIMIT)).toBe(true)
  expect(isLeftToCompact(large, NOW + 23 * MIN, 0, 0, NOW, LIMIT)).toBe(false)
  expect(isLeftToCompact(large, NOW + 43 * 60 * MIN, 0, 0, NOW, LIMIT)).toBe(false)
  expect(isLeftToCompact(large, null, 0, 0, NOW, LIMIT)).toBe(false)
  // It did not come, and a ping has kept the cache since.
  expect(isLeftToCompact(large, NOW + 90 * MIN, 0, 1, NOW, LIMIT)).toBe(false)
  expect(isLeftToCompact(cache(30), NOW + 90 * MIN, 1, 0, NOW, LIMIT)).toBe(false)
  expect(isLeftToCompact(cache(0, '1h', 500_000), NOW + 90 * MIN, 1, 0, NOW, LIMIT)).toBe(false)
})
