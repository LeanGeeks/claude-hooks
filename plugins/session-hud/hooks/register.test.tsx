import { expect, mock, test } from 'claude-code/testing'
import type { On } from 'claude-code'

const NOW = new Date(2026, 11, 20, 16, 0).getTime()
const PANE = {
  plugin: 'session-hud',
  component: 'Pane',
  requestId: 'session-hud',
  surface: 'terminal',
  props: {
    title: 'Session',
    isFocused: true,
    bodyColumns: 48,
    placement: 'dock',
    scroll: { offset: 0, bodyRows: 30 },
    view: {},
  },
} as const

/** The engine beneath the mod: panes, one pending timer, and a usage reading. */
function engine(on: On, usage: object = { context: { window: 200_000 }, rateLimits: [] }) {
  const seen = { isOpen: false, deleted: [] as string[], stopped: [] as string[], lists: 0, denyDelete: false }
  let jobs = [
    { id: 'abc', cron: '2 17 * * *', humanSchedule: 'Daily at 17:02', prompt: 'check the release', nextFireAt: NOW + 62 * 60_000 },
  ]
  const clock = mock.clock(on, { now: NOW })
  on('command.register', () => ({ value: { command: 'hud' } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('ui.panes', () => ({
    value: seen.isOpen ? [{ id: 'session-hud', title: 'Session', isShown: true, isFocused: false, isPlaced: true }] : [],
  }))
  on('ui.open', () => {
    seen.isOpen = true
    return { value: { isPlaced: true } }
  })
  on('ui.close', () => {
    seen.isOpen = false
    return { value: undefined }
  })
  on('session.usage', () => ({ value: usage as never }))
  on('tool.call', (_, e) => {
    if (e.tool === 'CronList') {
      seen.lists += 1
      return { result: { jobs } }
    }
    if (e.tool === 'CronDelete') {
      if (seen.denyDelete) {
        return { deny: 'not today' }
      }
      seen.deleted.push(e.id)
      jobs = jobs.filter(job => job.id !== e.id)
      return { result: { id: e.id } }
    }
    if (e.tool === 'TaskStop') {
      seen.stopped.push(String(e.task_id))
    }
    return { result: e.tool === 'Bash' && e.run_in_background === true ? { backgroundTaskId: 'bg1' } : {} }
  })
  return { seen, clock }
}

// The kit raises no `ui.key`, so the tests toggle with the command: Alt+H calls
// the same function, and was checked in a live session.
const HUD = {
  command: 'hud',
  args: '',
  origin: { kind: 'composer' },
  presentation: { isFullscreen: true, columns: 180 },
} as const

test('/hud opens the pane, and closes it again', async ($, on) => {
  const { seen } = engine(on)
  await $.command.run(HUD)
  expect(seen.isOpen).toBe(true)
  await $.command.run(HUD)
  expect(seen.isOpen).toBe(false)
})

test('Cancel asks once, then deletes that timer and lists again', async ($, on) => {
  const { seen, clock } = engine(on)
  await $.command.run(HUD)
  await clock.advance(10)
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: /check the release/ })).toBeDefined()

  await ui.press({ key: 'cancel-abc' })
  expect(seen.deleted).toEqual([])
  await ui.press({ key: 'cancel-abc' })
  expect(seen.deleted).toEqual(['abc'])
  expect(await ui.find({ type: 'Text', text: /None pending/ })).toBeDefined()
  await ui.unmount()
})

test('a refused cancel says so and keeps the timer', async ($, on) => {
  const { seen, clock } = engine(on)
  seen.denyDelete = true
  await $.command.run(HUD)
  await clock.advance(10)
  const ui = await $.ui.mount(PANE)
  await ui.press({ key: 'cancel-abc' })
  await ui.press({ key: 'cancel-abc' })
  expect(await ui.find({ type: 'Text', text: /Cancel refused: not today/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /check the release/ })).toBeDefined()
  await ui.unmount()
})

test('ticking does not call CronList, and stops once the pane is closed', async ($, on) => {
  const { seen, clock } = engine(on)
  await $.command.run(HUD)
  await clock.advance(60_000)
  expect(seen.lists).toBe(1)
  await $.command.run(HUD)
  await clock.advance(120 * 60_000)
  expect(seen.lists).toBe(1)
})

test('context, cache and limits are drawn from the session usage', async ($, on) => {
  engine(on, {
    context: { window: 200_000, tokens: 122_000, percent: 61 },
    rateLimits: [{ kind: 'five_hour', percentUsed: 43, resetsAt: new Date(NOW + 72 * 60_000).toISOString() }],
    promptCache: { isWarm: true, ttl: '1h', expiresAt: NOW + 43 * 60_000 },
  })
  await $.command.run(HUD)
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: /61% · 122k of 200k/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /warm · 43m left of 1h/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /43% · 17:12/ })).toBeDefined()
  await ui.unmount()
})

const SLEEP = { tool: 'Bash', command: 'sleep 60 && echo hi', description: '1 min timer', run_in_background: true } as const

test('a background sleep is followed while the pane is closed, and Cancel stops it', async ($, on) => {
  const { seen, clock } = engine(on)
  await $.tool.call({ tool: 'Bash', command: 'ls' })
  await $.tool.call(SLEEP)
  await $.command.run(HUD)
  await clock.advance(10_000)
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: /Background \(1\)/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /16:01 · in 50s/ })).toBeDefined()

  await ui.press({ key: 'cancel-bg1' })
  expect(seen.stopped).toEqual([])
  await ui.press({ key: 'cancel-bg1' })
  expect(seen.stopped).toEqual(['bg1'])
  expect(await ui.find({ type: 'Text', text: /Background/ })).toBe(undefined)
  await ui.unmount()
})

test('the end of a turn drops a task that is no longer running', async ($, on) => {
  const { clock } = engine(on)
  on('classic.Stop', () => ({}))
  await $.tool.call(SLEEP)
  await clock.advance(70_000)
  await $.classic.Stop({ stop_hook_active: false, background_tasks: [] })
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: /Background/ })).toBe(undefined)
  await ui.unmount()
})

test('an armed Cancel disarms by itself', async ($, on) => {
  const { seen, clock } = engine(on)
  await $.command.run(HUD)
  await clock.advance(10)
  const ui = await $.ui.mount(PANE)
  await ui.press({ key: 'cancel-abc' })
  await clock.advance(6_000)
  await ui.press({ key: 'cancel-abc' })
  expect(seen.deleted).toEqual([])
  await ui.unmount()
})

test('a timer made while the pane is open is listed; one made while it is closed costs no call', async ($, on) => {
  const { seen, clock } = engine(on)
  const create = { tool: 'CronCreate', cron: '0 18 * * *', prompt: 'x' } as const
  await $.tool.call(create)
  await clock.advance(10)
  expect(seen.lists).toBe(0)
  await $.command.run(HUD)
  await clock.advance(10)
  expect(seen.lists).toBe(1)
  await $.tool.call(create)
  await clock.advance(10)
  expect(seen.lists).toBe(2)
})
