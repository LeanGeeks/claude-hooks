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

/** A shell, monitor or workflow running in the background, the main session's or an agent's. */
export type HudTask = {
  id: string
  label: string
  /** Null when the task was first seen in an end-of-turn list. */
  startedAt: number | null
  /** When a command that begins with `sleep N` wakes; null for any other. */
  endsAt: number | null
  isAgents: boolean
  /** A background workflow: agents at work that the agent list leaves out. */
  isWorkflow: boolean
}

/** Keeping the prompt cache alive for a timer or agents that outlast it. */
export type HudWarmth = {
  isOn: boolean
  /** A ping missed the cache and paid for a write: none until the next turn. */
  isPaused: boolean
  /** The expiry whose pings all failed, or null. */
  gaveUpOn: number | null
  /** Pings that worked since the last turn; the limit on waiting for agents. */
  sent: number
  /** When the idle compaction is due, as the first ping since the last turn found it, or null. */
  compactsAt: number | null
  /** The latest ping: what it read from the cache, or why it did not. */
  last: { at: number; readTokens: number; failure: string | null } | null
}

/** The pings of one subagent's cache since its last request. */
export type HudWarmAgent = {
  /** When the agent's last request was sent (`lastRequest.at`): with a newer one the entry is void. */
  requestAt: number
  /** When the cache was last used, by that request or by a ping. */
  warmAt: number
  /** Pings that worked since that request. */
  sent: number
  /** A ping missed the cache: none until the agent's next request. */
  isStopped: boolean
}

/** Keeping the subagents' own caches alive through long tool calls. agent-rows reads this too. */
export type HudAgentWarmth = {
  agents: Record<string, HudWarmAgent>
  /** Pings that worked in this session. */
  pings: number
  /** The latest ping: what it read from the cache, or why it did not. */
  last: { at: number; readTokens: number; failure: string | null } | null
}

declare module 'claude-code' {
  interface PluginState {
    'session-hud': {
      timers: Shaped<HudTimers>
      tasks: Shaped<HudTask[]>
      now: number
      expanded: string | null
      confirming: string | null
      warmth: Shaped<HudWarmth>
      agentWarmth: Shaped<HudAgentWarmth>
    }
  }
}
