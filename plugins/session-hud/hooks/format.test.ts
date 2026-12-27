import { expect, test } from 'claude-code/testing'

import { clock, duration, endedTaskIds, oneLine, reconcile, sleepMs, sortTasks, taskWhen, toJobs, tokens, when } from './format'

const MIN = 60_000
const NOW = new Date(2026, 11, 20, 16, 0).getTime()

test('durations are floored', () => {
  expect(duration(59_999)).toBe('59s')
  expect(duration(43 * MIN + 59_000)).toBe('43m')
  expect(duration(65 * MIN)).toBe('1h05m')
  expect(duration(51 * 60 * MIN)).toBe('2d3h')
})

test('a fire time names the day only when it is not today', () => {
  expect(clock(NOW + 62 * MIN, NOW)).toBe('17:02')
  expect(clock(NOW + 24 * 60 * MIN, NOW)).toBe('Dec 21 16:00')
  expect(when(NOW + 62 * MIN, NOW)).toBe('17:02 · in 1h02m')
  expect(when(NOW - 1, NOW)).toBe('15:59 · due')
  expect(when(null, NOW)).toBe('time unknown')
})

test('text helpers', () => {
  expect(tokens(950)).toBe('950')
  expect(tokens(121_400)).toBe('121k')
  expect(oneLine('a\n\n  b\tc\u0007')).toBe('a b c')
})

test('jobs come soonest first, unknown times last', () => {
  const jobs = toJobs({
    jobs: [
      { id: 'x', cron: '* * * * *', humanSchedule: 'Every minute', prompt: 'x' },
      { id: 'late', cron: '', humanSchedule: '', prompt: '', recurring: true, nextFireAt: 20.5 },
      { id: 'soon', cron: '', humanSchedule: '', prompt: '', nextFireAt: 10 },
    ],
  })
  expect(jobs.map(job => job.id)).toEqual(['soon', 'late', 'x'])
  expect(jobs.map(job => job.isRecurring)).toEqual([false, true, false])
})

test('an answer with no job list is an error, not an empty list', () => {
  expect(() => toJobs(undefined)).toThrow()
  expect(() => toJobs({})).toThrow()
})

const TASK = { id: 'a', label: 'a', startedAt: NOW - 2 * MIN, endsAt: null, isAgents: false, isWorkflow: false }

test('only a command that begins with sleep has a known end', () => {
  expect(sleepMs('sleep 60 && echo done')).toBe(60_000)
  expect(sleepMs('sleep 1.5m')).toBe(90_000)
  expect(sleepMs('sleep 2h; date')).toBe(7_200_000)
  expect(sleepMs('make && sleep 60')).toBe(null)
  expect(sleepMs('sleep $N')).toBe(null)
})

test('a task shows its countdown, or how long it has run', () => {
  expect(taskWhen({ ...TASK, endsAt: NOW + 43_000 }, NOW)).toBe('16:00 · in 43s')
  expect(taskWhen(TASK, NOW)).toBe('running 2m')
  expect(taskWhen({ ...TASK, startedAt: null }, NOW)).toBe('running')
})

test('a notification names an ended task only with an end status', () => {
  const note = (id: string, body: string) => `<task-notification>\n<task-id>${id}</task-id>\n${body}</task-notification>`
  expect(endedTaskIds(note('a', '<status>completed</status>') + note('b', '<event>line</event>'))).toEqual(['a'])
  expect(endedTaskIds('<task-id>a</task-id><status>completed</status>')).toEqual([])
})

test('reconcile drops the ended, keeps the just started, adds the unknown', () => {
  const listed = [
    { id: 'kept', type: 'shell', description: 'k' },
    { id: 'new', type: 'monitor', description: 'n' },
    { id: 'agent', type: 'subagent', description: 'x' },
  ]
  const known = [{ ...TASK, id: 'kept' }, { ...TASK, id: 'gone' }, { ...TASK, id: 'fresh', startedAt: NOW }]
  expect(reconcile(known, listed, NOW - 3_000).map(task => task.id)).toEqual(['kept', 'fresh', 'new'])
})

test('tasks with a known end come first', () => {
  const list = [{ ...TASK, id: 'young', startedAt: NOW }, { ...TASK, id: 'old' }, { ...TASK, id: 'ends', endsAt: NOW }]
  expect(sortTasks(list).map(task => task.id)).toEqual(['ends', 'old', 'young'])
})
