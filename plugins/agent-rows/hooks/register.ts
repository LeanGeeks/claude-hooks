// agent-rows: the per-subagent row in the terminal's agent list, drawn as
// .claude/statusline/subagent.py drew it for `subagentStatusLine`.
//
// One `ui.render` hook on `AgentRow`. It decorates terminal `local_agent` rows
// and passes every other row, and every other surface, to the engine unchanged.
// The cells are built by rows.ts, which is pure; this file only gathers what
// rows.ts needs through `$`.

import { atom, read } from 'claude-code'
import type { Register, Shaped } from 'claude-code'
import { buildRows, type RowAgent, type RowEnv, type RowPings } from './rows'

// The part of session-hud's state this mod reads (its types/index.d.ts has the
// whole). Reading it while a row draws also redraws the row at each ping. With
// session-hud not loaded, or its shape tag changed, it reads as no pings.
declare module 'claude-code' {
  interface PluginState {
    'session-hud': { agentWarmth: Shaped<{ agents: RowPings }> }
  }
}
const NO_PINGS: { agents: RowPings } = { agents: {} }
const agentWarmth = atom({ plugin: 'session-hud', key: 'agentWarmth' } as const, NO_PINGS, { shape: 'agent-warmth-1' })

// The column widths each row last computed, by row id. Each row is asked on
// its own and builds its widths from the list with its own entry replaced by
// its props, so two rows can disagree about the widths when their copies of
// the data differ. A single shared "last widths" would then flip between their
// answers and invalidate on every call, for ever. Remembering per row makes
// the rule loop-proof: a row invalidates only when ITS OWN widths changed since
// its last draw, and a row's widths are a function of its inputs, so once the
// inputs settle no row's key changes and the invalidating stops. A reload
// starts this over, which costs one extra redraw per row.
const lastWidths = new Map<string, string>()

export const register: Register = on => {
  on('ui.render', { component: 'AgentRow' }, async ($, e, next) => {
    // subagent.py decorated only local_agent rows, and the setting drove only
    // the terminal's list: teammates and other surfaces keep the engine's row.
    if (e.surface !== 'terminal' || e.props.kind !== 'local_agent') {
      return next(e)
    }

    let body: string | undefined
    try {
      const rowIds = new Set(e.props.rowIds)
      const listed = await $.agent.list()
      // This row's own props are its freshest copy: they replace its list entry.
      const agents: RowAgent[] = listed
        .filter(agent => agent.id !== e.props.id && agent.kind === 'local_agent' && rowIds.has(agent.id))
        .concat([e.props])

      const env: RowEnv = {
        NO_COLOR: await $.env.get('NO_COLOR'),
        CC_STATUS_NO_COLOR: await $.env.get('CC_STATUS_NO_COLOR'),
        ANTHROPIC_BASE_URL: await $.env.get('ANTHROPIC_BASE_URL'),
        ANTHROPIC_AUTH_TOKEN: await $.env.get('ANTHROPIC_AUTH_TOKEN'),
      }
      const { agents: pings } = await read($, agentWarmth)
      const layout = buildRows(agents, env, await $.clock.now(), e.props.columns, pings)

      // Forget rows that have gone, so the map does not grow.
      for (const id of lastWidths.keys()) {
        if (!rowIds.has(id)) {
          lastWidths.delete(id)
        }
      }
      if (lastWidths.get(e.props.id) !== layout.widths) {
        lastWidths.set(e.props.id, layout.widths)
        $.ui.invalidate('ui.render')
      }
      body = layout.bodies[e.props.id]
    } catch {
      // A thrown hook would be skipped; falling back here says so plainly:
      // a bug shows the engine's own row, never a blank one.
      return next(e)
    }

    if (body === undefined) {
      return next(e)
    }
    return next({ ...e, props: { ...e.props, body } })
  })
}
