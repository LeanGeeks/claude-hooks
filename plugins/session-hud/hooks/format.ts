// Pure text helpers of the HUD: no `$`, so the tests call them directly.

import type { HudJob, HudTask } from '../types'

const SECOND = 1_000
const MINUTE = 60 * SECOND
const HOUR = 60 * MINUTE
const DAY = 24 * HOUR

/** `43s`, `43m`, `1h05m`, `2d3h`. Floored, so a figure is never overstated. */
export function duration(ms: number): string {
  if (ms < MINUTE) {
    return `${Math.floor(Math.max(0, ms) / SECOND)}s`
  }
  if (ms < HOUR) {
    return `${Math.floor(ms / MINUTE)}m`
  }
  if (ms < DAY) {
    const minutes = Math.floor((ms % HOUR) / MINUTE)
    return `${Math.floor(ms / HOUR)}h${String(minutes).padStart(2, '0')}m`
  }
  return `${Math.floor(ms / DAY)}d${Math.floor((ms % DAY) / HOUR)}h`
}

/** Local `17:02` today, `Dec 21 17:02` on any other day. */
export function clock(at: number, now: number): string {
  const date = new Date(at)
  const time = `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`
  if (date.toDateString() === new Date(now).toDateString()) {
    return time
  }
  const month = date.toDateString().slice(4, 7)
  return `${month} ${date.getDate()} ${time}`
}

export function when(nextFireAt: number | null, now: number): string {
  if (nextFireAt === null) {
    return 'time unknown'
  }
  const left = nextFireAt - now
  return left <= 0 ? `${clock(nextFireAt, now)} · due` : `${clock(nextFireAt, now)} · in ${duration(left)}`
}

export function tokens(count: number): string {
  return count < 1000 ? String(count) : `${Math.round(count / 1000)}k`
}

/** Line breaks, control characters and runs of spaces become one space. */
export function oneLine(text: string): string {
  return text.replace(/[\s\u0000-\u001f\u007f-\u009f]+/g, ' ').trim()
}

export function limitName(kind: string): string {
  const names: Record<string, string> = { five_hour: '5h', seven_day: '7d', spend_limit: 'spend' }
  return names[kind] ?? kind.replace(/_/g, ' ')
}

/** CronList's jobs, soonest first; jobs with no known time last. */
export function toJobs(raw: unknown): HudJob[] {
  const list = (raw as { jobs?: unknown } | null | undefined)?.jobs
  if (!Array.isArray(list)) {
    throw new Error('CronList answered without a job list')
  }
  return list
    .map(
      (job): HudJob => ({
        id: String(job.id),
        schedule: String(job.humanSchedule ?? job.cron ?? ''),
        prompt: String(job.prompt ?? ''),
        isRecurring: job.recurring === true,
        nextFireAt: typeof job.nextFireAt === 'number' ? job.nextFireAt : null,
      }),
    )
    .sort((a, b) => (a.nextFireAt ?? Number.MAX_VALUE) - (b.nextFireAt ?? Number.MAX_VALUE))
}

const UNITS: Record<string, number> = { '': SECOND, s: SECOND, m: MINUTE, h: HOUR, d: DAY }

/** How long a command that begins with `sleep N` sleeps, in ms; else null. */
export function sleepMs(command: string): number | null {
  const match = /^\s*sleep\s+(\d+(?:\.\d+)?)([smhd]?)\s*(?:$|&&|;|\n)/.exec(command)
  return match === null ? null : Number(match[1]) * (UNITS[match[2] ?? ''] ?? SECOND)
}

/** `16:18 · in 43s` for a sleep, `running 2m` for anything else. */
export function taskWhen(task: HudTask, now: number): string {
  if (task.endsAt !== null) {
    return when(task.endsAt, now)
  }
  return task.startedAt === null ? 'running' : `running ${duration(now - task.startedAt)}`
}

/** The ids of the tasks a `<task-notification>` text says have ended. */
export function endedTaskIds(text: string): string[] {
  return [...text.matchAll(/<task-notification>([\s\S]*?)<\/task-notification>/g)].flatMap(([, body = '']) => {
    const id = /<task-id>([^<]+)<\/task-id>/.exec(body)?.[1]
    const isEnded = /<status>(completed|failed|killed|stopped)<\/status>/.test(body)
    return id !== undefined && isEnded ? [id] : []
  })
}

type ListedTask = { id: string; type: string; description: string; command?: string }

/**
 * Squares what was recorded with the engine's own list of live tasks, which
 * is the truth but for a task started as the list was being made (`keepSince`).
 * Agents are left out: the agent list shows them.
 */
export function reconcile(known: HudTask[], listed: readonly ListedTask[], keepSince: number): HudTask[] {
  const running = listed.filter(task => task.type !== 'subagent')
  const ids = new Set(running.map(task => task.id))
  const kept = known.filter(task => ids.has(task.id) || (task.startedAt !== null && task.startedAt >= keepSince))
  const keptIds = new Set(kept.map(task => task.id))
  const found = running
    .filter(task => !keptIds.has(task.id))
    .map(
      (task): HudTask => ({
        id: task.id,
        label: task.description || task.command || task.type,
        startedAt: null,
        endsAt: null,
        isAgents: false,
        isWorkflow: task.type === 'workflow',
      }),
    )
  return [...kept, ...found]
}

// Two unknown ends give NaN, which `||` passes to the second comparison.
/** Known ends first, soonest on top; then the rest, longest running on top. */
export function sortTasks(tasks: readonly HudTask[]): HudTask[] {
  return [...tasks].sort(
    (a, b) => (a.endsAt ?? Infinity) - (b.endsAt ?? Infinity) || (a.startedAt ?? 0) - (b.startedAt ?? 0),
  )
}
