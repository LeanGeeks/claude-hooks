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
//
// It also keeps the prompt cache warm for a pending timer or running agents,
// pane or no pane: in the cache's last minutes, before the idle compaction, it
// lists both and, when a timer is due too late or an agent is at work, forks a
// one-word question off the conversation (warm.ts decides). The idle compaction
// that follows is then refused, or the conversation kept warm would be gone; not
// so for one over the size in the `keepContextUpTo` option.
//
// A subagent has a cache of its own, of 5 minutes, which it outlives in one long
// tool call. Those are pinged one by one (warm-agents.ts decides).

import { atom, read, update } from 'claude-code'
import type { AgentInfo, EngineInterface, Register, Timer } from 'claude-code'

import type { HudAgentWarmth, HudTask, HudTimers, HudWarmth } from '../types'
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
import {
  countWorking,
  idleCompactionAt,
  isAgentPingDue,
  isCompactionRefused,
  isExpiring,
  isIdleCompaction,
  isLeftToCompact,
  isTooFar,
  isWorthKeeping,
  leadMs,
  MAX_PINGS,
  maxWaitMs,
  nextWake,
  warmPlan,
} from './warm'
import { agentPingIn, isAgentMiss, warmthOf, withAgent } from './warm-agents'

const PANE = 'session-hud'
const TICK_MS = 1_000
const SLOW_REDRAW_MS = 5_000
// Countdowns under this are in seconds, so they are redrawn every second.
const SECONDS_SHOWN_MS = 61_000
const JUST_STARTED_MS = 3_000
const DUE_RECHECK_MS = 30_000
const ARMED_MS = 5_000
const WARM_CHECK_MS = 60_000
const WARM_TRIES = 3
// Kept a little under the check's period, so a check a moment early still counts.
const WARM_RETRY_MS = 50_000
// The model reads this after a conversation that may be halfway through a job.
const WARM_PROMPT = `[Automated keep-alive from the session-hud mod. The user did not write this.]

This session is waiting for a timer or for agents that are still running. This message only keeps its prompt cache from expiring before then; it asks for no work. Do not continue the task, act on anything above, or use tools. You are answering in a side copy: neither this message nor your reply is added to the conversation, and the work there goes on when the timer fires or the agents report back.

Reply with exactly: ok`
const AGENT_CHECK_MS = 60_000
// Leaves time for two retries between the ping's time and the expiry.
const AGENT_RETRY_MS = 10_000
const AGENT_PING_TIMEOUT_MS = 20_000
// The agent's last tool results are in front of this, its current tool call is not.
const AGENT_WARM_PROMPT = `[Automated keep-alive from the session-hud mod. Neither the user nor the main session wrote this.]

You are waiting for a tool call to finish. This message only keeps your prompt cache from expiring before then; it asks for no work. Do not continue the task, act on anything above, or use tools. You are answering in a side copy: neither this message nor your reply is added to your conversation, and your work goes on when the tool call returns.

Reply with exactly: ok`

const EMPTY: HudTimers = { jobs: [], error: null, isLoaded: false }
const timers = atom({ plugin: 'session-hud', key: 'timers' } as const, EMPTY, { shape: 'timers-1' })
const NO_TASKS: HudTask[] = []
const tasks = atom({ plugin: 'session-hud', key: 'tasks' } as const, NO_TASKS, { shape: 'tasks-2' })
const now = atom({ plugin: 'session-hud', key: 'now' } as const, 0)
const expanded = atom({ plugin: 'session-hud', key: 'expanded' } as const, null)
const confirming = atom({ plugin: 'session-hud', key: 'confirming' } as const, null)
const WARMTH: HudWarmth = { isOn: true, isPaused: false, gaveUpOn: null, sent: 0, compactsAt: null, last: null }
const warmth = atom({ plugin: 'session-hud', key: 'warmth' } as const, WARMTH, { shape: 'warmth-4' })
const AGENT_WARMTH: HudAgentWarmth = { agents: {}, pings: 0, last: null }
const agentWarmth = atom({ plugin: 'session-hud', key: 'agentWarmth' } as const, AGENT_WARMTH, { shape: 'agent-warmth-1' })

// The `keepContextUpTo` option, as plugin.json declares it and `register` receives it.
let limit = 450_000

let ticker: Timer | undefined
let lastRefresh = 0

let keeper: Timer | undefined
let isPinging = false
// The expiry that needs no more looking at, and the pings spent on the current one.
let settledExpiry = 0
let tries = { expiresAt: 0, count: 0, at: 0 }

let agentKeeper: Timer | undefined
/** The check on the dot, before the next one a minute apart, and its time. */
let agentCheck: { timer: Timer; at: number } | undefined
/** The agents with a ping under way. */
const beingPinged = new Set<string>()

async function isOpen($: EngineInterface): Promise<boolean> {
  return (await $.ui.panes()).some(pane => pane.id === PANE)
}

/** Lists the timers; false when they could not be read and the old list stands. */
async function refresh($: EngineInterface): Promise<boolean> {
  lastRefresh = await $.clock.now()
  try {
    const ran = await $.tool.call({ tool: 'CronList' })
    if (ran.deny !== undefined) {
      throw new Error(`CronList refused: ${String(ran.deny)}`)
    }
    const jobs = toJobs(ran.result)
    await update($, timers, () => ({ jobs, error: null, isLoaded: true }))
    return true
  } catch (error) {
    // Keep the last known jobs on show, with the reason they may be stale.
    const reason = error instanceof Error ? error.message : String(error)
    await update($, timers, old => ({ ...old, error: reason }))
    return false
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

/** The session's agents, or null when they could not be read: timers go on without them. */
async function listAgents($: EngineInterface): Promise<AgentInfo[] | null> {
  try {
    return await $.agent.list()
  } catch {
    return null
  }
}

/**
 * Pings the cache if it is about to expire with a timer still to come or an agent
 * at work: the main conversation's, the only one `$.session.usage()` and
 * `$.model.fork` know.
 */
async function keepWarm($: EngineInterface): Promise<void> {
  const { isOn, isPaused, sent } = await read($, warmth)
  // Nothing draws a `-p` run, which ends before its cache does.
  if (isPinging || !isOn || isPaused || (await $.session.surfaces()).length === 0) {
    return
  }
  const cache = (await $.session.usage()).promptCache
  const expiresAt = cache?.expiresAt
  if (expiresAt === undefined || expiresAt === settledExpiry || !isWorthKeeping(cache)) {
    return
  }
  const checkedAt = await $.clock.now()
  if (!isExpiring(cache, checkedAt, limit)) {
    // Due before the next check: come back on the dot.
    const dueIn = expiresAt - leadMs(cache, limit) - checkedAt
    if (dueIn > 0 && dueIn < WARM_CHECK_MS) {
      $.clock.after(dueIn, () => void keepWarm($))
    }
    return
  }
  if (tries.expiresAt === expiresAt && checkedAt - tries.at < WARM_RETRY_MS) {
    return
  }
  isPinging = true
  try {
    const isListed = await refresh($)
    const at = await $.clock.now()
    const running = await read($, tasks)
    const wakesAt = nextWake((await read($, timers)).jobs, running, at)
    const agents = await listAgents($)
    const working = countWorking(agents ?? [], running)
    if (warmPlan(cache, wakesAt, at, limit) === null && !isAgentPingDue(cache, working, sent, at)) {
      // A wake before the expiry may yet be cancelled, or start no turn, and a
      // list that could not be read may hold one: look again at the next check.
      if (isListed && agents !== null && (wakesAt === null || wakesAt > expiresAt)) {
        settledExpiry = expiresAt
      }
      return
    }
    tries = { expiresAt, count: tries.expiresAt === expiresAt ? tries.count + 1 : 1, at }
    await ping($, at, expiresAt)
    if (tries.count >= WARM_TRIES) {
      settledExpiry = expiresAt
      await update($, warmth, old => ({ ...old, gaveUpOn: expiresAt }))
    }
  } finally {
    isPinging = false
  }
}

async function ping($: EngineInterface, at: number, expiresAt: number): Promise<void> {
  let readTokens = 0
  let failure: string | null = null
  let isMiss = false
  try {
    // No `effort`: naming one costs some models a write of the whole conversation.
    const reply = await $.model.fork({ prompt: WARM_PROMPT })
    if (!reply.isAnswered) {
      failure = reply.reason.replace(/-/g, ' ')
    }
    // A reply with no text was billed all the same.
    if ('usage' in reply) {
      const { cache_read_input_tokens: hit, cache_creation_input_tokens: written, input_tokens: fresh } = reply.usage
      readTokens = hit
      isMiss = written + fresh > hit
      if (isMiss) {
        failure = `missed, wrote ${tokens(written)}; paused until the next turn`
      }
    }
  } catch (error) {
    failure = error instanceof Error ? error.message : String(error)
  }
  await update($, warmth, old => ({
    ...old,
    isPaused: isMiss,
    sent: failure === null ? old.sent + 1 : old.sent,
    // Later pings find an expiry that a ping has moved; the compaction's time stands.
    compactsAt: old.compactsAt ?? idleCompactionAt(expiresAt),
    last: { at, readTokens, failure },
  }))
}

/** Pings the subagents whose own cache is about to expire inside a tool call, in a `-p` run too. */
async function keepAgentsWarm($: EngineInterface): Promise<void> {
  if (!(await read($, warmth)).isOn) {
    return
  }
  const agents = await listAgents($)
  if (agents === null || agents.length === 0) {
    return
  }
  const { agents: known } = await read($, agentWarmth)
  const at = await $.clock.now()
  for (const agent of agents) {
    const dueIn = beingPinged.has(agent.id) ? null : agentPingIn(agent, known, at)
    if (dueIn === 0) {
      void pingAgent($, agent, agents)
    } else if (dueIn !== null && dueIn < AGENT_CHECK_MS) {
      checkAgentsAt($, at + dueIn, at)
    }
  }
}

/** Looks at the agents again at `dueAt`, unless that is to happen sooner anyway. */
function checkAgentsAt($: EngineInterface, dueAt: number, at: number): void {
  if (agentCheck !== undefined && agentCheck.at > at && agentCheck.at <= dueAt) {
    return
  }
  agentCheck?.timer.cancel()
  const timer = $.clock.after(dueAt - at, () => {
    agentCheck = undefined
    void keepAgentsWarm($)
  })
  agentCheck = { timer, at: dueAt }
}

async function pingAgent($: EngineInterface, agent: AgentInfo, listed: readonly AgentInfo[]): Promise<void> {
  beingPinged.add(agent.id)
  try {
    const at = await $.clock.now()
    let readTokens = 0
    let failure: string | null = null
    let isMiss = false
    try {
      // No `effort` and no `model`: either could cost a write of the whole conversation.
      const reply = await $.model.complete({
        from: { agentId: agent.id },
        prompt: AGENT_WARM_PROMPT,
        timeoutMs: AGENT_PING_TIMEOUT_MS,
      })
      // One with no text read the cache all the same.
      if (!reply.isAnswered && reply.reason !== 'empty-reply') {
        failure = reply.reason.replace(/-/g, ' ')
      }
      readTokens = reply.usage.cache_read_input_tokens
      // One that was cut or refused counts no tokens at all, which is no miss.
      isMiss = isAgentMiss(reply.usage)
      if (isMiss) {
        failure = `read ${tokens(readTokens)}, sent ${tokens(reply.usage.input_tokens + reply.usage.cache_creation_input_tokens)}; paused until its next request`
      }
    } catch (error) {
      failure = error instanceof Error ? error.message : String(error)
    }
    await update($, agentWarmth, old => {
      const entry = warmthOf(agent, old.agents)
      const isWarm = failure === null
      return {
        agents:
          entry === null || (!isWarm && !isMiss)
            ? old.agents
            : withAgent(
                old.agents,
                agent.id,
                isWarm ? { ...entry, warmAt: at, sent: entry.sent + 1 } : { ...entry, isStopped: true },
                listed,
              ),
        pings: isWarm ? old.pings + 1 : old.pings,
        last: { at, readTokens, failure },
      }
    })
    if (failure !== null && !isMiss) {
      const failedAt = await $.clock.now()
      checkAgentsAt($, failedAt + AGENT_RETRY_MS, failedAt)
    }
  } finally {
    beingPinged.delete(agent.id)
  }
}

/** Whether the conversation is being kept warm, so that compacting it would waste that. */
async function isKeptWarm($: EngineInterface): Promise<boolean> {
  const { isOn, isPaused, sent, compactsAt } = await read($, warmth)
  const at = await $.clock.now()
  if (!isOn || isPaused || sent === 0 || !isIdleCompaction(compactsAt, at)) {
    return false
  }
  const cache = (await $.session.usage()).promptCache
  const running = await read($, tasks)
  const wakesAt = nextWake((await read($, timers)).jobs, running, at)
  return isCompactionRefused(cache, wakesAt, countWorking((await listAgents($)) ?? [], running), sent, at, limit)
}

/** A turn of the main conversation has begun or ended: the pings start over. */
async function resetPings($: EngineInterface): Promise<void> {
  const { isPaused, sent, compactsAt } = await read($, warmth)
  if (isPaused || sent > 0 || compactsAt !== null) {
    await update($, warmth, old => ({ ...old, isPaused: false, sent: 0, compactsAt: null }))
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

export const register: Register = (on, options) => {
  if (typeof options.keepContextUpTo === 'number') {
    limit = options.keepContextUpTo
  }

  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'hud',
      description: 'Show or hide the session pane: timers, context, cache, limits (Alt+H)',
      immediate: true,
    })
    keeper?.cancel()
    keeper = $.clock.every(WARM_CHECK_MS, () => void keepWarm($))
    agentKeeper?.cancel()
    agentKeeper = $.clock.every(AGENT_CHECK_MS, () => void keepAgentsWarm($))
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
          isWorkflow: false,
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

  // At the start too: with no pings counted, a compaction inside the turn stands.
  on('turn.start', async ($, e, next) => {
    if (e.agentId === undefined) {
      await resetPings($)
    }
    return next(e)
  })

  // The idle compaction comes as `auto`, as does the one for want of room: its time tells it.
  on('session.compact', { trigger: 'auto' }, async ($, e, next) =>
    e.agentId === undefined && (await isKeptWarm($))
      ? { skip: 'session-hud is keeping the conversation warm for a timer or agents' }
      : next(e),
  )

  on('turn.complete', async ($, e, next) => {
    const result = await next(e)
    if (e.agentId === undefined) {
      await resetPings($)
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
    const warm = await read($, warmth)
    const warmAgents = await read($, agentWarmth)
    const usage = await $.session.usage()
    const { context, promptCache: cache, cost } = usage

    const isPinged = warm.isOn && !warm.isPaused && warm.gaveUpOn !== cache?.expiresAt
    const wakesAt = nextWake(list.jobs, running, at)
    const plan = isPinged ? warmPlan(cache, wakesAt, at, limit) : null
    const working = countWorking((await listAgents($)) ?? [], running)
    const isPingedForAgents = isPinged && isAgentPingDue(cache, working, warm.sent, at)
    const isLeftCold = warm.isOn && !isPingedForAgents && isTooFar(cache, wakesAt, at, limit)
    const isCompacting = warm.isOn && isLeftToCompact(cache, wakesAt, working, warm.sent, at, limit)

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

        {isCompacting && (
          <Text dimColor>over {tokens(limit)}: idle compaction may replace it with a summary</Text>
        )}
        {plan !== null && !isCompacting && (
          <Text dimColor>
            {plan.pings} {plan.pings === 1 ? 'ping' : 'pings'} will keep it warm until {clock(plan.wakesAt, at)}
          </Text>
        )}
        {isLeftCold && (
          <Text dimColor>
            {(cache?.expiresAt ?? 0) > at ? 'will go cold: next timer is' : 'left to go cold: next timer was'} over{' '}
            {duration(maxWaitMs(cache, limit))} away
          </Text>
        )}
        {isPingedForAgents && !isCompacting && (
          <Text dimColor>
            kept warm while {working} {working === 1 ? 'agent works' : 'agents work'} · pings left: {MAX_PINGS - warm.sent}
          </Text>
        )}
        {warm.last !== null && (
          <Text {...(warm.last.failure === null ? { dimColor: true } : { color: 'warning' })}>
            last ping {clock(warm.last.at, at)} · {oneLine(warm.last.failure ?? `read ${tokens(warm.last.readTokens)}`)}
          </Text>
        )}
        {warmAgents.last !== null && (
          <Text {...(warmAgents.last.failure === null ? { dimColor: true } : { color: 'warning' })}>
            agents' own caches: {warmAgents.pings} {warmAgents.pings === 1 ? 'ping' : 'pings'} · last{' '}
            {clock(warmAgents.last.at, at)} · {oneLine(warmAgents.last.failure ?? `read ${tokens(warmAgents.last.readTokens)}`)}
          </Text>
        )}
        <Button key="keep-warm" plain onPress={() => update($, warmth, old => ({ ...old, isOn: !old.isOn }))}>
          Keep warm for timers and agents: {warm.isOn ? 'on' : 'off'}
        </Button>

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
