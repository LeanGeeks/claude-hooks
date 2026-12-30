import type { AgentInfo, On, RenderPropsOf } from 'claude-code'
import { expect, mock, test } from 'claude-code/testing'

// The hook in register.ts, mounted through the engine's own test kit: the
// pass-through cases (P0-5), one decorated row, the fallback on a throw, and
// the invalidate-on-width-change rule (architecture §2).
//
// `$.agent.list` is answered by the test's own `agent.list` hook, `$.env.get`
// by `mock.env` and `$.clock.now` by `mock.clock`; each sits beneath the
// plugin as the engine does. The body the plugin hands the engine is read by
// a `ui.render` hook of the test's, which sits beneath the plugin too.

const PLUGIN = 'agent-rows'
const NOW = 1_800_000_000_000
const PLAIN = { CC_STATUS_NO_COLOR: '1' }

type RowProps = RenderPropsOf['AgentRow']

function agent(overrides: Partial<AgentInfo> = {}): AgentInfo {
  return {
    id: 'a1',
    description: 'do the thing',
    type: 'Explore',
    status: 'running',
    kind: 'local_agent',
    taskStatus: 'running',
    label: 'do the thing',
    startTime: NOW - 72_000,
    cwd: '/tmp',
    model: 'claude-opus-5',
    contextWindowSize: 1_000_000,
    tokenCount: 100_000,
    tokenSamples: [],
    hasRow: true,
    ...overrides,
  }
}

function row(info: AgentInfo, rowIds: string[], extra: Partial<RowProps> = {}): RowProps {
  return { ...info, rowIds, columns: 120, isHidden: false, ...extra }
}

/** Records every body the plugin hands down for an AgentRow. */
function captureBodies(on: On): (string | undefined)[] {
  const bodies: (string | undefined)[] = []
  on('ui.render', { component: 'AgentRow' }, (_$, e, next) => {
    bodies.push(e.props.body)
    return next(e)
  })
  return bodies
}

test('a terminal local_agent row gets the ported body', async ($, on) => {
  const first = agent({ id: 'a1', name: 'Explore-2', effort: 'high' })
  const second = agent({ id: 'a2', label: 'second agent', model: 'claude-sonnet-5' })
  on('agent.list', () => ({ value: [first, second] }))
  mock.env(on, PLAIN)
  mock.clock(on, { now: NOW })
  const bodies = captureBodies(on)

  const ui = await $.ui.mount({
    plugin: PLUGIN,
    surface: 'terminal',
    component: 'AgentRow',
    requestId: 'a1',
    props: row(first, ['a1', 'a2']),
  })

  // Name column padded to "Explore-2"; model column padded to the wider
  // "Opus · high" of the two rows; no cache column: neither has a request.
  expect(bodies.at(-1)).toBe(
    'Explore-2   Opus · high   ctx 10%   1m12s   do the thing',
  )
  await ui.unmount()
})

test('the other row of the same list lines up with the first', async ($, on) => {
  const first = agent({ id: 'a1', name: 'Explore-2', effort: 'high' })
  const second = agent({ id: 'a2', label: 'second agent', model: 'claude-sonnet-5' })
  on('agent.list', () => ({ value: [first, second] }))
  mock.env(on, PLAIN)
  mock.clock(on, { now: NOW })
  const bodies = captureBodies(on)

  const ui = await $.ui.mount({
    plugin: PLUGIN,
    surface: 'terminal',
    component: 'AgentRow',
    requestId: 'a2',
    props: row(second, ['a1', 'a2']),
  })
  expect(bodies.at(-1)).toBe(
    '            Sonnet        ctx 10%   1m12s   second agent',
  )
  await ui.unmount()
})

test('colour follows the environment', async ($, on) => {
  const only = agent({ name: 'Explore-2', effort: 'high' })
  on('agent.list', () => ({ value: [only] }))
  mock.env(on, {})
  mock.clock(on, { now: NOW })
  const bodies = captureBodies(on)

  const ui = await $.ui.mount({
    plugin: PLUGIN,
    surface: 'terminal',
    component: 'AgentRow',
    requestId: only.id,
    props: row(only, [only.id]),
  })
  const body = bodies.at(-1) ?? ''
  expect(body).toContain('\x1b[36mExplore-2\x1b[39m')
  expect(body).toContain('\x1b[33mOpus · high\x1b[39m')
  expect(body).not.toContain('\x1b[0m')
  await ui.unmount()
})

test('the provider comes from the environment', async ($, on) => {
  const only = agent({ model: 'glm-4.7', effort: 'high' })
  on('agent.list', () => ({ value: [only] }))
  mock.env(on, { ...PLAIN, ANTHROPIC_BASE_URL: 'https://api.z.ai/api/anthropic', ANTHROPIC_AUTH_TOKEN: 'not-ccr' })
  mock.clock(on, { now: NOW })
  const bodies = captureBodies(on)

  const ui = await $.ui.mount({
    plugin: PLUGIN,
    surface: 'terminal',
    component: 'AgentRow',
    requestId: only.id,
    props: row(only, [only.id]),
  })
  // GLM by name, and no effort: the provider is not claude.
  expect(bodies.at(-1)).toBe('GLM-4.7   ctx 10%   1m12s   do the thing')
  await ui.unmount()
})

test('the row props are fresher than the list', async ($, on) => {
  const stale = agent({ tokenCount: 100_000 })
  on('agent.list', () => ({ value: [stale] }))
  mock.env(on, PLAIN)
  mock.clock(on, { now: NOW })
  const bodies = captureBodies(on)

  const ui = await $.ui.mount({
    plugin: PLUGIN,
    surface: 'terminal',
    component: 'AgentRow',
    requestId: stale.id,
    props: row({ ...stale, tokenCount: 600_000 }, [stale.id]),
  })
  expect(bodies.at(-1)).toContain('ctx 60%')
  await ui.unmount()
})

test('agents without a row and teammates do not widen the columns', async ($, on) => {
  const only = agent({ id: 'a1' })
  const gone = agent({ id: 'gone', name: 'a-very-long-agent-name' })
  const mate = agent({ id: 'mate', kind: 'in_process_teammate', name: 'another-long-teammate' })
  on('agent.list', () => ({ value: [only, gone, mate] }))
  mock.env(on, PLAIN)
  mock.clock(on, { now: NOW })
  const bodies = captureBodies(on)

  const ui = await $.ui.mount({
    plugin: PLUGIN,
    surface: 'terminal',
    component: 'AgentRow',
    requestId: only.id,
    props: row(only, ['a1', 'mate']),
  })
  expect(bodies.at(-1)).toBe('Opus   ctx 10%   1m12s   do the thing')
  await ui.unmount()
})

for (const surface of ['desktop', 'vscode', 'mobile'] as const) {
  test(`a ${surface} row passes through unchanged`, async ($, on) => {
    const only = agent()
    on('agent.list', () => ({ value: [only] }))
    mock.env(on, PLAIN)
    mock.clock(on, { now: NOW })
    const bodies = captureBodies(on)

    const ui = await $.ui.mount({
      plugin: PLUGIN,
      surface,
      component: 'AgentRow',
      requestId: only.id,
      props: row(only, [only.id]),
    })
    expect(bodies.length).toBeGreaterThan(0)
    expect(bodies.every(body => body === undefined)).toBe(true)
    expect(await ui.keepsBeneath()).toBe(true)
    await ui.unmount()
  })
}

test('a teammate row on the terminal passes through unchanged', async ($, on) => {
  const mate = agent({ id: 'mate', kind: 'in_process_teammate', teammateId: 'mate@team', name: 'mate' })
  on('agent.list', () => ({ value: [mate] }))
  mock.env(on, PLAIN)
  mock.clock(on, { now: NOW })
  const bodies = captureBodies(on)

  const ui = await $.ui.mount({
    plugin: PLUGIN,
    surface: 'terminal',
    component: 'AgentRow',
    requestId: mate.id,
    props: row(mate, [mate.id], { body: 'from the settings' }),
  })
  expect(bodies.length).toBeGreaterThan(0)
  expect(bodies.every(body => body === 'from the settings')).toBe(true)
  await ui.unmount()
})

test('a throw falls back to the engine row', async ($, on) => {
  const only = agent()
  on('agent.list', () => {
    throw new Error('list failed')
  })
  mock.env(on, PLAIN)
  mock.clock(on, { now: NOW })
  const bodies = captureBodies(on)

  const ui = await $.ui.mount({
    plugin: PLUGIN,
    surface: 'terminal',
    component: 'AgentRow',
    requestId: only.id,
    props: row(only, [only.id], { body: 'from the settings' }),
  })
  expect(bodies.length).toBeGreaterThan(0)
  expect(bodies.every(body => body === 'from the settings')).toBe(true)
  expect(await ui.keepsBeneath()).toBe(true)
  await ui.unmount()
})

test('rows are asked again only when the column widths change', async ($, on) => {
  const only = agent({ startTime: NOW - 58_000 })
  on('agent.list', () => ({ value: [only] }))
  mock.env(on, PLAIN)
  const clock = mock.clock(on, { now: NOW })
  const bodies = captureBodies(on)
  let invalidated = 0
  on('ui.invalidate', (_$, e, next) => {
    if (e.event === 'ui.render') {
      invalidated += 1
    }
    return next(e)
  })

  const ui = await $.ui.mount({
    plugin: PLUGIN,
    surface: 'terminal',
    component: 'AgentRow',
    requestId: only.id,
    props: row(only, [only.id]),
  })
  const afterMount = invalidated
  expect(afterMount).toBeLessThanOrEqual(1)
  expect(bodies.at(-1)).toContain('58s')

  // Same widths: 59s is as wide as 58s. No invalidate.
  await clock.advance(1_000)
  await ui.redraw()
  expect(bodies.at(-1)).toContain('59s')
  expect(invalidated).toBe(afterMount)

  // 1m00s is wider than 59s: one invalidate, and the redraw it asks for
  // computes the same widths, so no second one.
  await clock.advance(1_000)
  await ui.redraw()
  expect(bodies.at(-1)).toContain('1m00s')
  expect(invalidated).toBe(afterMount + 1)

  await ui.redraw()
  expect(invalidated).toBe(afterMount + 1)
  await ui.unmount()
})

test('two rows whose list copy and props disagree do not invalidate each other for ever', async ($, on) => {
  // Row A's own props say its context is 60% (two digits); the list holds A at
  // 5% (one digit). Row B's props and the list agree at 5%. So A's props-derived
  // widths key differs from its list-derived one, and B's two keys are equal.
  const a = agent({ id: 'a1', name: 'Explore-2', tokenCount: 50_000 })
  const b = agent({ id: 'a2', name: 'Explore-3', tokenCount: 50_000 })
  const freshA = { ...a, tokenCount: 600_000 }
  const freshB = { ...b, tokenCount: 50_000 }
  on('agent.list', () => ({ value: [a, b] }))
  mock.env(on, PLAIN)
  mock.clock(on, { now: NOW })
  let invalidated = 0
  on('ui.invalidate', (_$, e, next) => {
    if (e.event === 'ui.render') {
      invalidated += 1
    }
    return next(e)
  })

  const uiA = await $.ui.mount({
    plugin: PLUGIN,
    surface: 'terminal',
    component: 'AgentRow',
    requestId: 'a1',
    props: row(freshA, ['a1', 'a2']),
  })
  const uiB = await $.ui.mount({
    plugin: PLUGIN,
    surface: 'terminal',
    component: 'AgentRow',
    requestId: 'a2',
    props: row(freshB, ['a1', 'a2']),
  })
  const settled = invalidated
  expect(settled).toBeLessThanOrEqual(2)

  for (let i = 0; i < 5; i += 1) {
    await uiA.redraw()
    await uiB.redraw()
  }
  expect(invalidated).toBe(settled)
  await uiA.unmount()
  await uiB.unmount()
})

test("a row counts session-hud's ping of the agent's cache", async ($, on) => {
  const at = NOW - 6 * 60_000
  const info = agent({ lastRequest: { at, model: 'claude-opus-5', cacheTtl: '5m' } })
  on('agent.list', () => ({ value: [info] }))
  on('state.get', { plugin: 'session-hud', key: 'agentWarmth' }, () => ({
    value: { value: { shape: 'agent-warmth-1', value: { agents: { a1: { requestAt: at, warmAt: at + 270_000 } } } }, version: 1 } as never,
  }))
  mock.env(on, PLAIN)
  mock.clock(on, { now: NOW })
  const bodies = captureBodies(on)
  const ui = await $.ui.mount({ plugin: PLUGIN, surface: 'terminal', component: 'AgentRow', requestId: 'a1', props: row(info, ['a1']) })
  expect(bodies.at(-1)).toContain('warm 3m')
  await ui.unmount()
})
