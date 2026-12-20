// session-hud: a pane with what the status line has no room for. Alt+H or /hud
// toggles it, in the middle of a turn too.
//
// Timers come from CronList, which also lists a pending /loop wakeup. That call
// runs the settings hooks (timers_hook.py among them), so it is made when
// something can have changed, never on every tick.
//
// Background shells and monitors have no list to ask for. They are recorded as
// their calls answer, dropped at the notification that says they ended, and
// squared with the running tasks each end of turn reports. That goes on while
// the pane is closed, so it is right when it opens.

import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register, Timer } from 'claude-code'

import type { HudTask, HudTimers } from '../types'
import {
  clock,
  duration,
  endedTaskIds,
  limitName,
  oneLine,
  reconcile,
  sleepMs,
  sortTasks,
  taskWhen,
  toJobs,
  tokens,
  when,
} from './format'

const PANE = 'session-hud'
const TICK_MS = 1_000
const SLOW_REDRAW_MS = 5_000
// Countdowns under this are in seconds, so they are redrawn every second.
const SECONDS_SHOWN_MS = 61_000
const JUST_STARTED_MS = 3_000
const DUE_RECHECK_MS = 30_000
const ARMED_MS = 5_000

const EMPTY: HudTimers = { jobs: [], error: null, isLoaded: false }
const timers = atom({ plugin: 'session-hud', key: 'timers' } as const, EMPTY, { shape: 'timers-1' })
const NO_TASKS: HudTask[] = []
const tasks = atom({ plugin: 'session-hud', key: 'tasks' } as const, NO_TASKS, { shape: 'tasks-1' })
const now = atom({ plugin: 'session-hud', key: 'now' } as const, 0)
const expanded = atom({ plugin: 'session-hud', key: 'expanded' } as const, null)
const confirming = atom({ plugin: 'session-hud', key: 'confirming' } as const, null)

let ticker: Timer | undefined
let lastRefresh = 0

async function isOpen($: EngineInterface): Promise<boolean> {
  return (await $.ui.panes()).some(pane => pane.id === PANE)
}

async function refresh($: EngineInterface): Promise<void> {
  lastRefresh = await $.clock.now()
  try {
    const ran = await $.tool.call({ tool: 'CronList' })
    if (ran.deny !== undefined) {
      throw new Error(`CronList refused: ${String(ran.deny)}`)
    }
    const jobs = toJobs(ran.result)
    await update($, timers, () => ({ jobs, error: null, isLoaded: true }))
  } catch (error) {
    // Keep the last known jobs on show, with the reason they may be stale.
    const reason = error instanceof Error ? error.message : String(error)
    await update($, timers, old => ({ ...old, error: reason }))
  }
}

/** Lists the timers again if the pane is up, with nothing waiting for it. */
function refreshSoon($: EngineInterface): void {
  $.clock.after(1, () => void refreshIfOpen($))
}

async function refreshIfOpen($: EngineInterface): Promise<void> {
  if (await isOpen($)) {
    await refresh($)
  }
}

async function tick($: EngineInterface): Promise<void> {
  if (!(await isOpen($))) {
    ticker?.cancel()
    ticker = undefined
    return
  }
  const at = await $.clock.now()
  const { jobs } = await read($, timers)
  const running = await read($, tasks)
  const isCounting =
    jobs.some(job => job.nextFireAt !== null && Math.abs(job.nextFireAt - at) < SECONDS_SHOWN_MS) ||
    running.some(task => Math.abs((task.endsAt ?? task.startedAt ?? 0) - at) < SECONDS_SHOWN_MS)
  if (isCounting || at - (await read($, now)) >= SLOW_REDRAW_MS) {
    await update($, now, () => at)
  }
  const isDue = jobs.some(job => job.nextFireAt !== null && job.nextFireAt <= at)
  if (isDue && at - lastRefresh >= DUE_RECHECK_MS) {
    await refresh($)
  }
}

async function start($: EngineInterface): Promise<void> {
  ticker?.cancel()
  ticker = $.clock.every(TICK_MS, () => void tick($))
  const at = await $.clock.now()
  await update($, now, () => at)
  await update($, confirming, () => null)
  await refresh($)
}

/** Opens or closes the pane; the timers fill in after, so a key never waits. */
async function toggle($: EngineInterface): Promise<boolean> {
  if (await isOpen($)) {
    await $.ui.close({ id: PANE })
    return false
  }
  await $.ui.open({ id: PANE, title: 'Session', columns: 48, rows: 20 })
  $.clock.after(1, () => void start($))
  return true
}

/** Forgets tasks that have ended; writes, and so redraws, only for a known one. */
async function dropTasks($: EngineInterface, ids: readonly string[]): Promise<void> {
  if ((await read($, tasks)).some(task => ids.includes(task.id))) {
    await update($, tasks, list => list.filter(task => !ids.includes(task.id)))
  }
}

async function squareTasks($: EngineInterface, listed: Parameters<typeof reconcile>[1] | undefined): Promise<void> {
  if (listed !== undefined) {
    const at = await $.clock.now()
    await update($, tasks, list => reconcile(list, listed, at - JUST_STARTED_MS))
  }
}

async function disarm($: EngineInterface, id: string): Promise<void> {
  if ((await read($, confirming)) === id) {
    await update($, confirming, () => null)
  }
}

/** The first press arms the button for a few seconds, the second cancels. */
async function cancel($: EngineInterface, kind: 'timer' | 'task', id: string): Promise<void> {
  if ((await read($, confirming)) !== id) {
    await update($, confirming, () => id)
    $.clock.after(ARMED_MS, () => void disarm($, id))
    return
  }
  await update($, confirming, () => null)
  let failure: string | null = null
  try {
    const ran =
      kind === 'timer'
        ? await $.tool.call({ tool: 'CronDelete', id })
        : await $.tool.call({ tool: 'TaskStop', task_id: id })
    if (ran.deny !== undefined) {
      failure = `Cancel refused: ${String(ran.deny)}`
    } else if (ran.isError === true) {
      failure = `Cancel failed: ${ran.text ?? 'no reason given'}`
    }
  } catch (error) {
    failure = `Cancel failed: ${error instanceof Error ? error.message : String(error)}`
  }
  if (kind === 'task' && failure === null) {
    await dropTasks($, [id])
  }
  await refresh($)
  if (failure !== null) {
    await update($, timers, old => ({ ...old, error: failure }))
  }
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'hud',
      description: 'Show or hide the session pane: timers, context, cache, limits (Alt+H)',
      immediate: true,
    })
    // A reload stops the ticker while the pane stays up.
    if (await isOpen($)) {
      $.clock.after(1, () => void start($))
    }
    return next(e)
  })

  on('command.run', { command: 'hud' }, async $ => ({
    text: (await toggle($)) ? 'Session pane shown.' : 'Session pane hidden.',
  }))

  on('ui.key', { component: ['Prompt', 'Pane'], key: 'h', meta: true }, async $ => {
    await toggle($)
    return {}
  })

  on('tool.call', { tool: ['CronCreate', 'CronDelete', 'ScheduleWakeup'] }, async ($, e, next) => {
    const ran = await next(e)
    refreshSoon($)
    return ran
  })

  on('tool.call', { tool: ['Bash', 'Monitor'] }, async ($, e, next) => {
    const before = await $.clock.now()
    const ran = await next(e)
    try {
      const result = ran.result as { backgroundTaskId?: string; taskId?: string } | undefined
      const id = result?.backgroundTaskId ?? result?.taskId
      if (id !== undefined) {
        // A call moved to the background midway has been running since `before`.
        const isFromStart = e.tool === 'Monitor' || e.run_in_background === true
        const startedAt = isFromStart ? await $.clock.now() : before
        const sleeps = sleepMs(e.command ?? '')
        const task: HudTask = {
          id,
          label: e.description || e.command || e.tool,
          startedAt,
          endsAt: sleeps === null ? null : startedAt + sleeps,
          isAgents: e.agentId !== undefined,
        }
        await update($, tasks, list => [...list.filter(one => one.id !== id), task])
      }
    } catch {
      // The call has run: its answer goes back whatever became of the record.
    }
    return ran
  })

  on('session.append', async ($, e, next) => {
    const result = await next(e)
    if (e.origin.kind === 'engine' || e.origin.kind === 'task-notification') {
      const text = JSON.stringify(e.message)
      if (text.includes('<task-notification>')) {
        await dropTasks($, endedTaskIds(text))
      }
    }
    return result
  })

  on('classic.Stop', async ($, e, next) => {
    await squareTasks($, e.background_tasks)
    return next(e)
  })

  on('classic.SubagentStop', async ($, e, next) => {
    await squareTasks($, e.background_tasks)
    return next(e)
  })

  on('turn.complete', async ($, e, next) => {
    const result = await next(e)
    if (e.agentId === undefined) {
      refreshSoon($)
    }
    return result
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Button, Text } = $.ui.resolve(e)
    const list = await read($, timers)
    const running = sortTasks(await read($, tasks))
    const at = Math.max(await read($, now), await $.clock.now())
    const openRow = await read($, expanded)
    const asking = await read($, confirming)
    const usage = await $.session.usage()
    const { context, promptCache: cache, cost } = usage

    const bar = (percent: number) => (
      <Box width={16} height={1} backgroundColor="userMessageBackground">
        <Box
          width={`${Math.min(100, Math.max(0, Math.round(percent)))}%`}
          height={1}
          backgroundColor={percent >= 80 ? 'error' : percent >= 50 ? 'warning' : 'success'}
        />
      </Box>
    )

    return (
      <Box flexDirection="column">
        <Text bold>Timers{list.jobs.length > 0 ? ` (${list.jobs.length})` : ''}</Text>
        {!list.isLoaded && list.error === null && <Text dimColor>Reading…</Text>}
        {list.isLoaded && list.jobs.length === 0 && <Text dimColor>None pending.</Text>}
        {list.error !== null && <Text color="error">{oneLine(list.error)}</Text>}
        {list.jobs.map((job, index) => (
          <Box key={`job-${job.id}`} flexDirection="column">
            <Box flexDirection="row" justifyContent="space-between">
              <Button
                key={`open-${job.id}`}
                plain
                onPress={() => update($, expanded, id => (id === job.id ? null : job.id))}
              >
                {openRow === job.id ? '▾ ' : '▸ '}
                {when(job.nextFireAt, at)}
                {job.isRecurring ? ' ↻' : ''}
              </Button>
              <Button
                key={`cancel-${job.id}`}
                label={asking === job.id ? 'Sure?' : 'Cancel'}
                {...(index < 9 ? { hotkey: String(index + 1) } : {})}
                onPress={() => cancel($, 'timer', job.id)}
              />
            </Box>
            {openRow === job.id && <Text dimColor>{job.schedule}</Text>}
            <Text dimColor wrap={openRow === job.id ? 'wrap' : 'truncate-end'}>
              {oneLine(job.prompt)}
            </Text>
          </Box>
        ))}

        {running.length > 0 && <Text> </Text>}
        {running.length > 0 && <Text bold>Background ({running.length})</Text>}
        {running.map((task, index) => {
          const digit = list.jobs.length + index + 1
          return (
            <Box key={`task-${task.id}`} flexDirection="column">
              <Box flexDirection="row" justifyContent="space-between">
                <Text>
                  {taskWhen(task, at)}
                  {task.isAgents ? ' · agent' : ''}
                </Text>
                <Button
                  key={`cancel-${task.id}`}
                  label={asking === task.id ? 'Sure?' : 'Cancel'}
                  {...(digit <= 9 ? { hotkey: String(digit) } : {})}
                  onPress={() => cancel($, 'task', task.id)}
                />
              </Box>
              <Text dimColor wrap="truncate-end">
                {oneLine(task.label)}
              </Text>
            </Box>
          )
        })}

        <Text> </Text>
        <Text bold>Context</Text>
        {context.percent === undefined ? (
          <Text dimColor>No response yet.</Text>
        ) : (
          <Box flexDirection="row" gap={1}>
            {bar(context.percent)}
            <Text>
              {context.percent}% · {tokens(context.tokens ?? 0)} of {tokens(context.window)}
            </Text>
          </Box>
        )}

        <Text> </Text>
        <Text bold>Prompt cache</Text>
        {cache === undefined && <Text dimColor>No response yet.</Text>}
        {cache !== undefined && cache.expiresAt !== undefined && cache.expiresAt > at && (
          <Text color="success">
            warm · {duration(cache.expiresAt - at)} left of {cache.ttl}
          </Text>
        )}
        {cache !== undefined && (cache.expiresAt === undefined || cache.expiresAt <= at) && (
          <Text color="warning">
            cold{cache.recacheTokens === undefined ? '' : ` · next turn re-caches ${tokens(cache.recacheTokens)}`}
          </Text>
        )}
        {cache?.lastMissCauses !== undefined && cache.lastMissCauses.length > 0 && (
          <Text dimColor>last miss: {cache.lastMissCauses.join(', ').replace(/_/g, ' ')}</Text>
        )}

        <Text> </Text>
        <Text bold>Limits</Text>
        {usage.rateLimits.length === 0 && <Text dimColor>Not reported by this provider.</Text>}
        {usage.rateLimits.map(limit => {
          const resets = limit.resetsAt === undefined ? NaN : Date.parse(limit.resetsAt)
          return (
            <Box flexDirection="row" gap={1}>
              <Text>{limitName(limit.kind)}</Text>
              {bar(limit.percentUsed)}
              <Text>
                {Math.round(limit.percentUsed)}%{Number.isNaN(resets) ? '' : ` · ${clock(resets, at)}`}
              </Text>
            </Box>
          )
        })}
        {cost !== undefined && <Text dimColor>≈ ${cost.usd.toFixed(2)} at API prices (estimate)</Text>}
      </Box>
    )
  })
}
