export type HudJob = {
  id: string
  schedule: string
  prompt: string
  isRecurring: boolean
  nextFireAt: number | null
}

export type HudTimers = {
  jobs: HudJob[]
  /** Why the last read or cancel failed, or null. */
  error: string | null
  /** False until the first CronList has answered. */
  isLoaded: boolean
}

/** A shell or monitor running in the background, the main session's or an agent's. */
export type HudTask = {
  id: string
  label: string
  /** Null when the task was first seen in an end-of-turn list. */
  startedAt: number | null
  /** When a command that begins with `sleep N` wakes; null for any other. */
  endsAt: number | null
  isAgents: boolean
}

declare module 'claude-code' {
  interface PluginState {
    'session-hud': {
      timers: Shaped<HudTimers>
      tasks: Shaped<HudTask[]>
      now: number
      expanded: string | null
      confirming: string | null
    }
  }
}
