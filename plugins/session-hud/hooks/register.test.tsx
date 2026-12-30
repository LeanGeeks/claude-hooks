import { expect, mock, test } from 'claude-code/testing'
import type { TestBody } from 'claude-code/testing'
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
  const seen = { isOpen: false, deleted: [] as string[], stopped: [] as string[], lists: 0, denyLists: 0, denyDelete: false, agents: [] as (string | object)[], failAgentListsUntil: 0 }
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
  on('agent.list', async () => {
    if ((await clock.now()) < seen.failAgentListsUntil) {
      throw new Error('no agents today')
    }
    return { value: seen.agents.map(agent => (typeof agent === 'string' ? { status: agent } : agent)) as never }
  })
  on('tool.call', (_, e) => {
    if (e.tool === 'CronList') {
      seen.lists += 1
      if (seen.lists <= seen.denyLists) {
        return { deny: 'not now' }
      }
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

const MIN = 60_000
const READ = { input_tokens: 26, output_tokens: 4, cache_read_input_tokens: 135_000, cache_creation_input_tokens: 3 }
const NONE = { input_tokens: 0, output_tokens: 0, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 }
const MISS = { input_tokens: 26, output_tokens: 4, cache_read_input_tokens: 0, cache_creation_input_tokens: 135_000 }

/** An idle session whose cache has an hour left; `answer` is what a ping gets, and it renews the cache for `renewsMin`. */
async function idle($: Parameters<TestBody>[0], on: On, answer: () => object, leftMin = 60, ttl = '1h', renewsMin = 60) {
  const promptCache = { isWarm: true, ttl, expiresAt: NOW + leftMin * MIN, recacheTokens: 135_000 }
  const { seen, clock } = engine(on, { context: { window: 200_000 }, rateLimits: [], promptCache })
  const pings: number[] = []
  on('model.fork', async () => {
    const at = await clock.now()
    pings.push((at - NOW) / MIN)
    const value = answer() as { usage: typeof READ; isAnswered: boolean }
    if (value.isAnswered) {
      promptCache.expiresAt = at + renewsMin * MIN
    }
    return { value: value as never }
  })
  // As in the desktop app: a surface draws it, with nobody at a terminal prompt.
  on('session.surfaces', () => ({ value: ['desktop'] }))
  await $.session.start({ cwd: '/x', surface: null, isInteractive: false })
  return { seen, clock, pings, promptCache }
}
const hit = () => ({ isAnswered: true, text: 'ok', usage: READ })

// The pending timer is due at 62 minutes, two after the cache expires.
test('with the pane closed, a timer due after the expiry gets one ping, then none', async ($, on) => {
  const { seen, clock, pings } = await idle($, on, hit)
  await clock.advance(50 * MIN)
  expect(pings).toEqual([])
  expect(seen.lists).toBe(0)
  await clock.advance(11 * MIN)
  expect(pings).toEqual([51])
  expect(seen.lists).toBe(1)
})

test('the ping goes out nine minutes before the expiry to the second, not at the next check', async ($, on) => {
  const { clock, pings } = await idle($, on, hit, 60.4)
  await clock.advance(61 * MIN)
  expect(pings.map(at => at.toFixed(2))).toEqual(['51.40'])
})

test("an agent's own sleep is no reason to ping", async ($, on) => {
  const { clock, pings } = await idle($, on, hit)
  await $.tool.call({ tool: 'CronDelete', id: 'abc' })
  await $.tool.call({ ...SLEEP, command: 'sleep 4h', agentId: 'a1' })
  await clock.advance(180 * MIN)
  expect(pings).toEqual([])
})

test('no ping without a timer, and the list is read once', async ($, on) => {
  const { seen, clock, pings } = await idle($, on, hit)
  await $.tool.call({ tool: 'CronDelete', id: 'abc' })
  await clock.advance(180 * MIN)
  expect(pings).toEqual([])
  expect(seen.lists).toBe(1)
})

test('a running agent is kept warm for with no timer, until it ends', async ($, on) => {
  const { seen, clock, pings } = await idle($, on, hit)
  await $.tool.call({ tool: 'CronDelete', id: 'abc' })
  seen.agents = ['running', 'completed']
  await clock.advance(112 * MIN)
  expect(pings).toEqual([51, 102])
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: /kept warm while 1 agent works · pings left: 10/ })).toBeDefined()
  await ui.unmount()
  seen.agents = ['completed', 'completed']
  await clock.advance(180 * MIN)
  expect(pings).toEqual([51, 102])
})

test('an agent is pinged for when the timers cannot be read', async ($, on) => {
  const { seen, clock, pings } = await idle($, on, hit)
  seen.denyLists = 99
  seen.agents = ['running']
  await clock.advance(56 * MIN)
  expect(pings).toEqual([51])
})

test('agents that cannot be read cost neither the timer its ping nor the pane its drawing', async ($, on) => {
  const { seen, clock, pings } = await idle($, on, hit)
  seen.failAgentListsUntil = Infinity
  await clock.advance(58 * MIN)
  expect(pings).toEqual([51])
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: /last ping 16:51 · read 135k/ })).toBeDefined()
  await ui.unmount()
})

test('agents that could not be read are read again before the cache expires', async ($, on) => {
  const { seen, clock, pings } = await idle($, on, hit)
  await $.tool.call({ tool: 'CronDelete', id: 'abc' })
  seen.agents = ['running']
  seen.failAgentListsUntil = NOW + 52.5 * MIN
  await clock.advance(60 * MIN)
  expect(pings).toEqual([53])
})

test('an agent that never ends gets 12 pings, and more after the next turn', async ($, on) => {
  on('turn.complete', () => ({ text: '' }))
  // A cache renewed for 6 minutes is pinged again after one, which keeps the test short.
  const { seen, clock, pings, promptCache } = await idle($, on, hit, 10, '1h', 6)
  await $.tool.call({ tool: 'CronDelete', id: 'abc' })
  seen.agents = ['running']
  await clock.advance(40 * MIN)
  expect(pings.length).toBe(12)
  await $.turn.complete({ answer: '' } as never)
  promptCache.expiresAt = (await clock.now()) + 6 * MIN
  await clock.advance(1.5 * MIN)
  expect(pings.length).toBe(13)
})

test('a workflow that outlives the turn is kept warm for', async ($, on) => {
  on('classic.Stop', () => ({}))
  const { clock, pings } = await idle($, on, hit)
  await $.tool.call({ tool: 'CronDelete', id: 'abc' })
  await $.classic.Stop({
    stop_hook_active: false,
    background_tasks: [{ id: 'w1', type: 'workflow', status: 'running', description: 'review' }],
  })
  await clock.advance(56 * MIN)
  expect(pings).toEqual([51])
})

test('a failed ping is tried three times at most', async ($, on) => {
  const { clock, pings } = await idle($, on, () => ({ isAnswered: false, reason: 'api-error', status: 529, usage: NONE }))
  await clock.advance(58 * MIN)
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: /last ping 16:53 · api error/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /will keep it warm/ })).toBe(undefined)
  await ui.unmount()
  await clock.advance(12 * MIN)
  expect(pings).toEqual([51, 52, 53])
})

test('a ping that missed the cache pauses pings and says so', async ($, on) => {
  const { clock, pings } = await idle($, on, () => ({ isAnswered: true, text: 'ok', usage: MISS }))
  await $.tool.call({ ...SLEEP, command: 'sleep 4h' })
  await clock.advance(180 * MIN)
  expect(pings).toEqual([51])
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: /missed, wrote 135k/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /will keep it warm/ })).toBe(undefined)
  await ui.unmount()
})

test('a miss with no reply text pauses pings too', async ($, on) => {
  const { clock, pings } = await idle($, on, () => ({ isAnswered: false, reason: 'empty-reply', usage: MISS }))
  await clock.advance(70 * MIN)
  expect(pings).toEqual([51])
})

test('a timer list that could not be read is read again before the cache expires', async ($, on) => {
  const { seen, clock, pings } = await idle($, on, hit)
  seen.denyLists = 2
  await clock.advance(60 * MIN)
  expect(pings).toEqual([53])
})

test('a nearer wake that starts no turn does not cost the later timer its ping', async ($, on) => {
  const { clock, pings } = await idle($, on, hit)
  await $.tool.call({ ...SLEEP, command: 'sleep 3100 && make' })
  await clock.advance(60 * MIN)
  expect(pings).toEqual([52])
})

test('a timer due before the expiry but after the idle compaction gets a ping', async ($, on) => {
  const { clock, pings } = await idle($, on, hit)
  await $.tool.call({ tool: 'CronDelete', id: 'abc' })
  await $.tool.call({ ...SLEEP, command: 'sleep 57m' })
  await clock.advance(60 * MIN)
  expect(pings).toEqual([51])
})

test('a timer too far off is not pinged for, and the pane says so, warm and cold', async ($, on) => {
  const { clock, pings } = await idle($, on, hit)
  await $.tool.call({ tool: 'CronDelete', id: 'abc' })
  await $.tool.call({ ...SLEEP, command: 'sleep 12h' })
  const warm = await $.ui.mount(PANE)
  expect(await warm.find({ type: 'Text', text: /will go cold: next timer is over 10h12m away/ })).toBeDefined()
  await warm.unmount()
  // Nine hours before the timer it is no longer too far, but that is still why.
  await clock.advance(3 * 60 * MIN)
  expect(pings).toEqual([])
  const cold = await $.ui.mount(PANE)
  expect(await cold.find({ type: 'Text', text: /left to go cold: next timer was over 10h12m away/ })).toBeDefined()
  await cold.press({ key: 'keep-warm' })
  expect(await cold.find({ type: 'Text', text: /go cold/ })).toBe(undefined)
  await cold.unmount()
})

const TALK = [{ role: 'user', text: 'hello', toolUses: [], toolResults: [] }] as never

/** Raises a compaction over an engine that would do it; whether it was refused. */
async function compact($: Parameters<TestBody>[0], trigger: 'auto' | 'manual' = 'auto', agentId?: string) {
  const input = { trigger, messages: TALK, ...(agentId === undefined ? {} : { agentId }) }
  return (await $.session.compact(input as never)).skip !== undefined
}

test('the idle compaction is refused once a ping has kept the cache for a timer', async ($, on) => {
  on('session.compact', () => ({ messages: TALK }))
  const { clock, pings } = await idle($, on, hit)
  await clock.advance(50 * MIN)
  expect(await compact($)).toBe(false)
  await clock.advance(4 * MIN)
  expect(pings).toEqual([51])
  expect(await compact($)).toBe(true)
  expect(await compact($, 'manual')).toBe(false)
  expect(await compact($, 'auto', 'a1')).toBe(false)
  // The timer has gone: nothing is waited for any more.
  await clock.advance(9 * MIN)
  expect(await compact($)).toBe(false)
})

test('a compaction for want of room, before turn.start is heard, is let through hours into a wait', async ($, on) => {
  on('session.compact', () => ({ messages: TALK }))
  const { clock, pings } = await idle($, on, hit)
  await $.tool.call({ ...SLEEP, command: 'sleep 4h' })
  await clock.advance(54 * MIN)
  expect(await compact($)).toBe(true)
  await clock.advance(51 * MIN)
  expect(pings).toEqual([51, 102])
  expect(await compact($)).toBe(false)
})

test('the idle compaction goes ahead when only a timer too far off is left', async ($, on) => {
  on('session.compact', () => ({ messages: TALK }))
  const { clock, pings } = await idle($, on, hit)
  await $.tool.call({ ...SLEEP, command: 'sleep 43h' })
  await clock.advance(53 * MIN)
  expect(pings).toEqual([51])
  expect(await compact($)).toBe(true)
  await $.command.run(HUD)
  await clock.advance(10)
  const ui = await $.ui.mount(PANE)
  await ui.press({ key: 'cancel-abc' })
  await ui.press({ key: 'cancel-abc' })
  await ui.unmount()
  expect(await compact($)).toBe(false)
})

test('a compaction inside a turn is never refused, though pings came before it', async ($, on) => {
  on('session.compact', () => ({ messages: TALK }))
  on('turn.start', (_, e) => ({ turnId: e.turnId }))
  const { clock } = await idle($, on, hit)
  await clock.advance(54 * MIN)
  await $.turn.start({ text: '', turnId: 's1', agentId: 'a1' } as never)
  expect(await compact($)).toBe(true)
  await $.turn.start({ text: '', turnId: 't1' } as never)
  expect(await compact($)).toBe(false)
})

test('the idle compaction goes ahead when the pings failed, or keeping warm is off', async ($, on) => {
  on('session.compact', () => ({ messages: TALK }))
  let answer: () => object = () => ({ isAnswered: false, reason: 'api-error', status: 529, usage: NONE })
  const { clock, pings } = await idle($, on, () => answer())
  await clock.advance(52.5 * MIN)
  expect(await compact($)).toBe(false)
  answer = hit
  await clock.advance(1.5 * MIN)
  expect(pings).toEqual([51, 52, 53])
  expect(await compact($)).toBe(true)
  const ui = await $.ui.mount(PANE)
  await ui.press({ key: 'keep-warm' })
  await ui.unmount()
  expect(await compact($)).toBe(false)
})

test('over the limit the compaction stands, and the ping comes only if it did not run', async ($, on) => {
  on('session.compact', () => ({ messages: TALK }))
  const { clock, pings, promptCache } = await idle($, on, hit)
  promptCache.recacheTokens = 500_000
  await $.tool.call({ tool: 'CronDelete', id: 'abc' })
  await $.tool.call({ ...SLEEP, command: 'sleep 4h' })
  const before = await $.ui.mount(PANE)
  expect(await before.find({ type: 'Text', text: /over 450k: idle compaction may replace it/ })).toBeDefined()
  expect(await before.find({ type: 'Text', text: /will keep it warm/ })).toBe(undefined)
  await before.unmount()
  await clock.advance(54 * MIN)
  expect(pings).toEqual([])
  expect(await compact($)).toBe(false)
  await clock.advance(3.5 * MIN)
  expect(pings).toEqual([57])
  expect(await compact($)).toBe(false)
  const after = await $.ui.mount(PANE)
  expect(await after.find({ type: 'Text', text: /idle compaction may/ })).toBe(undefined)
  expect(await after.find({ type: 'Text', text: /will keep it warm/ })).toBeDefined()
  await after.unmount()
})

test('over the limit, nothing is pinged once the compaction has run', async ($, on) => {
  const { clock, pings, promptCache } = await idle($, on, hit)
  Object.assign(promptCache, { recacheTokens: 500_000 })
  await clock.advance(54.5 * MIN)
  // The engine gives no size from a compaction to the next response.
  Object.assign(promptCache, { recacheTokens: undefined })
  await clock.advance(30 * MIN)
  expect(pings).toEqual([])
})

test('the limit is the option: 0 never refuses the compaction', { options: { keepContextUpTo: 0 } }, async ($, on) => {
  on('session.compact', () => ({ messages: TALK }))
  const { clock, pings } = await idle($, on, hit)
  await clock.advance(54 * MIN)
  expect(await compact($)).toBe(false)
  await clock.advance(4 * MIN)
  expect(pings).toEqual([57])
})

test('a higher limit keeps a larger conversation', { options: { keepContextUpTo: 600_000 } }, async ($, on) => {
  on('session.compact', () => ({ messages: TALK }))
  const { clock, pings, promptCache } = await idle($, on, hit)
  promptCache.recacheTokens = 500_000
  await clock.advance(54 * MIN)
  expect(pings).toEqual([51])
  expect(await compact($)).toBe(true)
})

test('a 5 minute cache never costs a list', async ($, on) => {
  const { seen, clock, pings, promptCache } = await idle($, on, hit, 5, '5m')
  for (let minute = 0; minute < 20; minute += 1) {
    await clock.advance(MIN)
    promptCache.expiresAt += MIN
  }
  expect(pings).toEqual([])
  expect(seen.lists).toBe(0)
})

test('a long wait takes a ping every 51 minutes; the button stops them', async ($, on) => {
  const { clock, pings } = await idle($, on, hit)
  await $.tool.call({ ...SLEEP, command: 'sleep 4h' })
  await clock.advance(112 * MIN)
  expect(pings).toEqual([51, 102])
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: /last ping 17:42 · read 135k/ })).toBeDefined()
  await ui.press({ key: 'keep-warm' })
  await clock.advance(120 * MIN)
  expect(pings).toEqual([51, 102])
  await ui.unmount()
})

test('a headless run never pings', async ($, on) => {
  const promptCache = { isWarm: true, ttl: '1h', expiresAt: NOW + 60 * MIN, recacheTokens: 135_000 }
  const { clock } = engine(on, { context: { window: 200_000 }, rateLimits: [], promptCache })
  on('session.surfaces', () => ({ value: [] }))
  let forks = 0
  on('model.fork', () => {
    forks += 1
    return { value: hit() as never }
  })
  await $.session.start({ cwd: '/x', surface: null, isInteractive: false })
  await clock.advance(70 * MIN)
  expect(forks).toBe(0)
})

const AGENT_READ = { input_tokens: 1_200, output_tokens: 4, cache_read_input_tokens: 616_000, cache_creation_input_tokens: 0 }
const agentHit = () => ({ isAnswered: true, text: 'ok', usage: AGENT_READ })

/** A session with one agent inside a tool call, its 5 minute cache written at NOW; `answer` is what a ping gets. */
async function agentAtWork($: Parameters<TestBody>[0], on: On, answer: () => object | Promise<object> = agentHit, surfaces: string[] = []) {
  const { seen, clock } = engine(on)
  const agent = {
    id: 'a1',
    status: 'running',
    tokenCount: 617_000,
    lastRequest: { at: NOW, model: 'claude-opus-5-6', cacheTtl: '5m' },
  }
  seen.agents = [agent]
  const pings: number[] = []
  const asked: object[] = []
  on('model.complete', async (_, e) => {
    pings.push(((await clock.now()) - NOW) / 1000)
    asked.push(e.from ?? {})
    return { value: (await answer()) as never }
  })
  on('session.surfaces', () => ({ value: surfaces as never }))
  await $.session.start({ cwd: '/x', surface: null, isInteractive: false })
  /** The agent goes on: another request, as the engine lists it. */
  const goesOn = async () => {
    agent.lastRequest = { ...agent.lastRequest, at: await clock.now() }
  }
  return { seen, clock, agent, pings, asked, goesOn }
}

test("an agent's own cache is pinged every 4.5 minutes inside a tool call, in a headless run too", async ($, on) => {
  const { clock, agent, pings, asked } = await agentAtWork($, on)
  await clock.advance(10 * MIN)
  expect(pings).toEqual([270, 540])
  expect(asked[0]).toEqual({ agentId: 'a1' })
  agent.status = 'completed'
  await clock.advance(20 * MIN)
  expect(pings).toEqual([270, 540])
})

test("the agent's next request starts its time over", async ($, on) => {
  const { clock, pings, goesOn } = await agentAtWork($, on)
  await clock.advance(4 * MIN)
  await goesOn()
  await clock.advance(5 * MIN)
  expect(pings).toEqual([510])
})

test('an agent stuck for good gets 12 pings, and more after its next request', async ($, on) => {
  const { clock, pings, goesOn } = await agentAtWork($, on)
  await clock.advance(90 * MIN)
  expect(pings.length).toBe(12)
  await goesOn()
  await clock.advance(5 * MIN)
  expect(pings.length).toBe(13)
})

test("an agent's failed ping is tried again until its cache has expired, not after", async ($, on) => {
  const { clock, pings } = await agentAtWork($, on, () => ({ isAnswered: false, reason: 'api-error', status: 529, usage: NONE }))
  await clock.advance(30 * MIN)
  expect(pings).toEqual([270, 280, 290])
})

test('a retry that works keeps the agent warm', async ($, on) => {
  let calls = 0
  const { clock, pings } = await agentAtWork($, on, () => {
    calls += 1
    return calls === 1 ? { isAnswered: false, reason: 'aborted', usage: NONE } : agentHit()
  })
  await clock.advance(10 * MIN)
  expect(pings).toEqual([270, 280, 550])
})

test("a ping that missed the agent's cache stops them until its next request, and the pane says so", async ($, on) => {
  const { clock, pings, goesOn } = await agentAtWork($, on, () => ({ isAnswered: true, text: 'ok', usage: { ...AGENT_READ, input_tokens: 38_000, cache_read_input_tokens: 12_000 } }))
  await clock.advance(20 * MIN)
  expect(pings).toEqual([270])
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: /agents' own caches: 0 pings · last 16:04 · read 12k, sent 38k; paused/ })).toBeDefined()
  await ui.unmount()
  await goesOn()
  await clock.advance(5 * MIN)
  expect(pings).toEqual([270, 20 * 60 + 270])
})

test('agents are pinged each at its own time, and one slow ping is not doubled', async ($, on) => {
  const waiting: (() => void)[] = []
  const { seen, clock, agent, asked } = await agentAtWork($, on, () => new Promise(done => waiting.push(() => done(agentHit()))))
  seen.agents = [agent, { ...agent, id: 'a2', lastRequest: { ...agent.lastRequest, at: NOW - 10_000 } }]
  await clock.advance(290_000)
  expect(asked).toEqual([{ agentId: 'a2' }, { agentId: 'a1' }])
  waiting.forEach(answer => answer())
  await clock.advance(1_000)
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: /agents' own caches: 2 pings/ })).toBeDefined()
  await ui.unmount()
})

test('the button stops the pings of agents too, and the pane counts them', async ($, on) => {
  const { clock, pings } = await agentAtWork($, on)
  await clock.advance(5 * MIN)
  const ui = await $.ui.mount(PANE)
  expect(await ui.find({ type: 'Text', text: /agents' own caches: 1 ping · last 16:04 · read 616k/ })).toBeDefined()
  await ui.press({ key: 'keep-warm' })
  await clock.advance(30 * MIN)
  expect(pings).toEqual([270])
  await ui.unmount()
})
