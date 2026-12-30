import { describe, expect, test } from 'claude-code/testing'
import {
  buildRows,
  formatCache,
  formatCacheAge,
  formatElapsed,
  sanitizeText,
  truncate,
  type RowAgent,
  type RowEnv,
} from './rows'

// rows.ts is pure, so these are plain unit tests. The ones named after a
// .claude/statusline/test_subagent.py case are its ports; the rest cover the
// effort rule (architecture §4) and the cache cell (§5) the port changed.

const NOW = 1_800_000_000_000
const PLAIN: RowEnv = { CC_STATUS_NO_COLOR: '1' }
const COLOR: RowEnv = {}
const ANSI = /\x1b\[[0-9;]*m/g
const SEC = 1000
const MIN = 60 * SEC

function agent(overrides: Partial<RowAgent> = {}): RowAgent {
  return {
    id: 't1',
    status: 'running',
    description: 'do the thing',
    startTime: NOW,
    model: 'claude-opus-5',
    contextWindowSize: 1_000_000,
    tokenCount: 100_000,
    ...overrides,
  }
}

function bodies(agents: RowAgent[], env: RowEnv = PLAIN, columns: number | undefined = 120): Record<string, string> {
  return buildRows(agents, env, NOW, columns).bodies
}

function one(overrides: Partial<RowAgent> = {}, env: RowEnv = PLAIN, columns: number | undefined = 120): string {
  const a = agent(overrides)
  return bodies([a], env, columns)[a.id] ?? ''
}

function length(text: string): number {
  return Array.from(text).length
}

describe('effort: only what is known (architecture §4)', () => {
  test('agent-pinned effort is shown unmarked (test_agent_pinned_effort_is_not_marked_inherited)', () => {
    const body = one({ effort: 'max' })
    expect(body).toStartWith('Opus · max   ctx')
    expect(body).not.toContain('~')
  })

  test('no effort known shows none: no session effort, catalogue default or high fallback', () => {
    // Replaces test_session_effort_wins_when_agent_pins_nothing,
    // test_catalogue_default_used_without_session_effort and
    // test_falls_back_to_high_when_catalogue_has_no_default.
    for (const model of ['claude-opus-5', 'claude-opus-4-7', 'claude-opus-4-6']) {
      expect(one({ model })).toStartWith('Opus   ctx')
    }
  })

  test('an unknown effort word is ignored (test_invalid_agent_effort_is_ignored)', () => {
    expect(one({ effort: 'turbo' as never })).toStartWith('Opus   ctx')
  })

  test('a word that is an Object property is not a known effort', () => {
    for (const word of ['constructor', 'toString', '__proto__', 'hasOwnProperty']) {
      expect(one({ effort: word as never })).toStartWith('Opus   ctx')
      expect(one({ lastRequest: { at: NOW, model: 'claude-opus-5', effort: word as never } })).toStartWith('Opus   ctx')
    }
  })

  test('a status that is an Object property is not settled', () => {
    expect(one({ status: 'constructor' as never })).toContain('0s')
    expect(one({ status: 'toString' as never })).not.toContain('toString')
  })

  test('a last request with effort shows what it carried, not what was set', () => {
    const body = one({ effort: 'max', lastRequest: { at: NOW, model: 'claude-opus-5', effort: 'high' } })
    expect(body).toStartWith('Opus · high   ctx')
  })

  test('a last request without effort shows none, whatever was set', () => {
    const body = one({ effort: 'max', lastRequest: { at: NOW, model: 'claude-opus-5' } })
    expect(body).toStartWith('Opus   ctx')
  })

  test('before the first request, the effort set for the agent', () => {
    expect(one({ effort: 'low' })).toStartWith('Opus · low   ctx')
  })

  test('a model that is not claude-opus shows the effort its request carried (no model-capability rule)', () => {
    const body = one({ model: 'claude-haiku-4-5', lastRequest: { at: NOW, model: 'claude-haiku-4-5', effort: 'low' } })
    expect(body).toStartWith('Haiku · low   ctx')
  })

  test('an unknown Claude model shows the effort its request carried (test_unknown_claude_model_assumed_effort_capable)', () => {
    const body = one({ model: 'claude-opus-9', lastRequest: { at: NOW, model: 'claude-opus-9', effort: 'xhigh' } })
    expect(body).toStartWith('Opus · xhigh   ctx')
  })

  test('a provider other than claude shows no effort (P0-7)', () => {
    const request = { at: NOW, model: 'glm-4.7', effort: 'high' as const }
    const zai = { ...PLAIN, ANTHROPIC_BASE_URL: 'https://api.z.ai/api/anthropic', ANTHROPIC_AUTH_TOKEN: 'not-ccr' }
    expect(one({ model: 'glm-4.7', effort: 'high', lastRequest: request }, zai)).toStartWith('GLM-4.7   ctx')

    const router = { ...PLAIN, ANTHROPIC_AUTH_TOKEN: 'ccr-test' }
    expect(one({ effort: 'high' }, router)).toStartWith('Opus   ctx')
  })

  test('a numeric effort is shown as the number, uncoloured', () => {
    const body = one({ lastRequest: { at: NOW, model: 'claude-opus-5', effort: 42 } }, COLOR)
    expect(body).toStartWith('Opus · 42   ')
  })

  test('each level has its colour, over the whole model cell', () => {
    const codes = { low: '34', medium: '32', high: '33', xhigh: '35', max: '31' } as const
    for (const [level, code] of Object.entries(codes)) {
      const body = one({ effort: level as keyof typeof codes }, COLOR)
      expect(body).toStartWith(`\x1b[${code}mOpus · ${level}\x1b[39m`)
    }
  })

  test('the context suffix does not reach the label (test_context_suffix_does_not_defeat_lookup)', () => {
    expect(one({ model: 'claude-opus-4-7[1m]', effort: 'xhigh' })).toStartWith('Opus · xhigh   ctx')
  })
})

describe('model', () => {
  test("the last request's model wins over the agent's", () => {
    const body = one({ model: 'claude-opus-5', lastRequest: { at: NOW, model: 'claude-sonnet-5' } })
    expect(body).toStartWith('Sonnet   ctx')
  })

  test('no model at all is ?', () => {
    expect(one({ model: undefined })).toStartWith('?   ctx')
  })
})

describe('cache: from the last request (architecture §5)', () => {
  test('no last request: no cell, and no column', () => {
    expect(one()).toBe('Opus   ctx 10%   0s   do the thing')
  })

  test('warm counts down what is left, green', () => {
    const body = one({ lastRequest: { at: NOW - 1 * MIN, model: 'claude-opus-5', cacheTtl: '5m' } }, COLOR)
    expect(body).toContain('\x1b[32mwarm 4m\x1b[39m')
  })

  test('warm turns yellow inside the last minute of a 5m TTL', () => {
    const last = one({ lastRequest: { at: NOW - 250 * SEC, model: 'claude-opus-5', cacheTtl: '5m' } }, COLOR)
    expect(last).toContain('\x1b[33mwarm 50s\x1b[39m')
    const edge = one({ lastRequest: { at: NOW - 4 * MIN, model: 'claude-opus-5', cacheTtl: '5m' } }, COLOR)
    expect(edge).toContain('\x1b[32mwarm 1m\x1b[39m')
  })

  test('warm turns yellow inside the last tenth of a 1h TTL', () => {
    const early = one({ lastRequest: { at: NOW - 10 * MIN, model: 'claude-opus-5', cacheTtl: '1h' } }, COLOR)
    expect(early).toContain('\x1b[32mwarm 50m\x1b[39m')
    const late = one({ lastRequest: { at: NOW - 55 * MIN, model: 'claude-opus-5', cacheTtl: '1h' } }, COLOR)
    expect(late).toContain('\x1b[33mwarm 5m\x1b[39m')
  })

  test('past the TTL: cold, with the age since the request, dim', () => {
    const body = one({ lastRequest: { at: NOW - 5 * MIN, model: 'claude-opus-5', cacheTtl: '5m' } }, COLOR)
    expect(body).toContain('\x1b[2mcold 5m\x1b[22m')
  })

  test('no TTL reported: idle, with the age since the request, dim', () => {
    const body = one({ lastRequest: { at: NOW - 125 * SEC, model: 'claude-opus-5' } }, COLOR)
    expect(body).toContain('\x1b[2midle 2m\x1b[22m')
    const long = one({ lastRequest: { at: NOW - (2 * 60 + 15) * MIN, model: 'claude-opus-5' } })
    expect(long).toContain('idle 2h15m')
  })

  test('ages are right-aligned across rows', () => {
    const out = bodies([
      agent({ id: 'a', lastRequest: { at: NOW - 1 * MIN, model: 'claude-opus-5', cacheTtl: '5m' } }),
      agent({ id: 'b', lastRequest: { at: NOW - 12 * MIN, model: 'claude-opus-5' } }),
    ])
    expect(out.a).toContain('   warm  4m   ')
    expect(out.b).toContain('   idle 12m   ')
  })

  test('a ping of session-hud counts as later use of the cache, for the request it followed only', () => {
    const at = NOW - 6 * MIN
    const pinged = agent({ id: 'a', lastRequest: { at, model: 'claude-opus-5', cacheTtl: '5m' } })
    expect(formatCache(pinged, NOW)).toEqual(['cold', '6m', '2'])
    expect(formatCache(pinged, NOW, { a: { requestAt: at, warmAt: at + 4.5 * MIN } })).toEqual(['warm', '3m', '32'])
    expect(formatCache(pinged, NOW, { a: { requestAt: at - 1, warmAt: at + 4.5 * MIN } })).toEqual(['cold', '6m', '2'])
    expect(formatCache(pinged, NOW, { b: { requestAt: at, warmAt: at + 4.5 * MIN } })).toEqual(['cold', '6m', '2'])
    expect(formatCache(pinged, NOW, { a: { requestAt: at, warmAt: at } })).toEqual(['cold', '6m', '2'])
  })

  test('formatCacheAge matches statusline.py format_cache_age', () => {
    expect(formatCacheAge(45.9)).toBe('45s')
    expect(formatCacheAge(58 * 60 + 59)).toBe('58m')
    expect(formatCacheAge(2 * 3600 + 15 * 60)).toBe('2h15m')
    expect(formatCacheAge(-5)).toBe('0s')
  })
})

describe('layout', () => {
  test('a full two-row layout', () => {
    const out = bodies([
      agent({
        id: 'a',
        name: 'Explore-2',
        startTime: NOW - 72 * SEC,
        tokenCount: 380_000,
        label: 'searching for callers',
        lastRequest: { at: NOW - 1 * MIN, model: 'claude-opus-5', effort: 'high', cacheTtl: '5m' },
      }),
      agent({ id: 'b', model: 'claude-sonnet-5', startTime: NOW - 5 * SEC, tokenCount: 50_000, label: 'reading' }),
    ])
    expect(out.a).toBe('Explore-2   Opus · high   ctx 38%   1m12s   warm 4m   searching for callers')
    expect(out.b).toBe('            Sonnet        ctx  5%      5s             reading')
  })

  test('named and unnamed agents stay column-aligned (test_named_and_unnamed_agents_stay_column_aligned)', () => {
    const out = bodies([agent({ id: 'a', name: 'Explore-2' }), agent({ id: 'b' })])
    expect(out.a!.indexOf('Opus')).toBe(out.b!.indexOf('Opus'))
    expect(out.b).toStartWith(' ')
  })

  test('the name column disappears when no agent has a name (test_name_column_disappears_when_no_agent_has_a_name)', () => {
    const out = bodies([agent({ id: 'a' }), agent({ id: 'b' })])
    expect(out.a).toStartWith('Opus')
    expect(out.b).toStartWith('Opus')
  })

  test('settled agents show their outcome, not a running clock (test_settled_agents_show_outcome_not_a_running_clock)', () => {
    const started = NOW - 10 * MIN
    const out = bodies([
      agent({ id: 'a', status: 'completed', startTime: started }),
      agent({ id: 'b', status: 'failed', startTime: started }),
      agent({ id: 'c', status: 'killed', startTime: started }),
    ])
    expect(out.a).toContain('done')
    expect(out.b).toContain('failed')
    expect(out.c).toContain('killed')
    for (const body of Object.values(out)) {
      expect(body).not.toContain('10m')
    }
  })

  test('a running agent shows elapsed time (test_running_agent_shows_elapsed)', () => {
    expect(one({ startTime: NOW - 72 * SEC })).toContain('1m12s')
  })

  test('elapsed is formatted as subagent.py format_elapsed', () => {
    expect(formatElapsed(59.9)).toBe('59s')
    expect(formatElapsed(60)).toBe('1m00s')
    expect(formatElapsed(3599)).toBe('59m59s')
    expect(formatElapsed(3660)).toBe('1h01m')
    expect(formatElapsed(-3)).toBe('0s')
  })

  test('a row never exceeds the column budget (test_row_never_exceeds_the_column_budget)', () => {
    for (const columns of [10, 20, 30, 40, 60, 100, 200]) {
      const body = one({ name: 'Explore-2', description: 'x'.repeat(400) }, PLAIN, columns)
      expect(length(body)).toBeLessThanOrEqual(columns)
    }
  })

  test('the hard cap never slices an escape sequence (test_hard_cap_never_slices_an_escape_sequence)', () => {
    for (let columns = 4; columns < 46; columns += 1) {
      const body = one({ name: 'Explore-2', status: 'failed', description: 'y'.repeat(100) }, COLOR, columns)
      const stripped = body.replace(ANSI, '')
      expect(stripped).not.toContain('\x1b')
      expect(length(stripped)).toBeLessThanOrEqual(columns)
    }
  })

  test('only the description truncates (test_only_the_description_truncates)', () => {
    const body = one({ name: 'Explore-2', effort: 'high', description: 'y'.repeat(200) }, PLAIN, 60)
    expect(body).toContain('Explore-2')
    expect(body).toContain('Opus · high')
    expect(body).toContain('ctx 10%')
    expect(body).toEndWith('…')
    expect(length(body)).toBe(60)
  })

  test('the description is left out when fewer than 4 columns remain', () => {
    // "Opus   ctx 10%   0s" is 19 columns; with the gap, 3 remain at 25.
    expect(one({}, PLAIN, 25)).toBe('Opus   ctx 10%   0s')
    expect(one({}, PLAIN, 26)).toBe('Opus   ctx 10%   0s   do …')
  })

  test('label is preferred over description (test_label_preferred_over_description)', () => {
    const body = one({ description: 'stale description', label: 'live progress summary' })
    expect(body).toContain('live progress summary')
    expect(body).not.toContain('stale description')
  })

  test('a missing context window renders a question mark (test_missing_context_window_renders_a_question_mark)', () => {
    expect(one({ contextWindowSize: undefined })).toContain('ctx ?%')
    expect(one({ contextWindowSize: 0 })).toContain('ctx ?%')
  })

  test('context colours and alignment', () => {
    expect(one({ tokenCount: 100_000 }, COLOR)).toContain('\x1b[32mctx 10%\x1b[39m')
    expect(one({ tokenCount: 600_000 }, COLOR)).toContain('\x1b[33mctx 60%\x1b[39m')
    expect(one({ tokenCount: 900_000 }, COLOR)).toContain('\x1b[31mctx 90%\x1b[39m')
    expect(one({ tokenCount: 2_000_000 })).toContain('ctx 100%')
    expect(one({ contextWindowSize: undefined }, COLOR)).toContain('\x1b[2mctx ?%\x1b[22m')
    const out = bodies([agent({ id: 'a', tokenCount: 50_000 }), agent({ id: 'b', tokenCount: 500_000 })])
    expect(out.a).toContain('ctx  5%')
    expect(out.b).toContain('ctx 50%')
  })

  test('colour is emitted unless disabled (test_colour_is_emitted_unless_disabled)', () => {
    expect(one({ name: 'Explore-2', effort: 'high' })).not.toContain('\x1b[')
    const colored = one({ name: 'Explore-2', effort: 'high' }, COLOR)
    expect(colored).toContain('\x1b[36m')
    expect(colored).toContain('\x1b[33m')
  })

  test('colour never emits a blanket reset (test_colour_never_emits_a_blanket_reset)', () => {
    const body = one({ name: 'Explore-2', status: 'failed' }, COLOR)
    expect(body).not.toContain('\x1b[0m')
    expect(body).toContain('\x1b[39m')
    expect(body).toContain('\x1b[22m')
  })

  test('the state column collapses when no agent has a start time (test_state_column_collapses_when_no_task_has_a_start_time)', () => {
    const out = bodies([agent({ id: 'a', startTime: undefined }), agent({ id: 'b', startTime: undefined })])
    for (const body of Object.values(out)) {
      expect(body).not.toContain('      ')
    }
  })

  test('NO_COLOR is honoured (test_no_color_env_var_is_honoured)', () => {
    expect(one({}, { NO_COLOR: '1' })).not.toContain('\x1b[')
  })

  test('CC_STATUS_NO_COLOR turns colour off only at 1, as subagent.py reads it', () => {
    expect(one({}, { CC_STATUS_NO_COLOR: ' 1 ' })).not.toContain('\x1b[')
    expect(one({}, { CC_STATUS_NO_COLOR: 'yes' })).toContain('\x1b[')
  })

  test('the widths key changes exactly when a column widens', () => {
    const at = (elapsed: number) => buildRows([agent({ startTime: NOW - elapsed })], PLAIN, NOW, 120).widths
    expect(at(58 * SEC)).toBe(at(59 * SEC))
    expect(at(59 * SEC)).not.toBe(at(60 * SEC))
  })
})

describe('model-written text', () => {
  test('control characters other than SGR are stripped', () => {
    expect(sanitizeText('line one\nline two\x1b[2J\x07 \x1b]8;;https://x\x07link\x1b]8;;\x07 \x1b[1mbold\x1b[22m')).toBe(
      'line one line two link \x1b[1mbold\x1b[22m',
    )
    expect(sanitizeText('tab\there\r\n\x00end')).toBe('tab here end')
  })

  test('a multi-line label stays one row', () => {
    const body = one({ name: 'Ex\nplore', label: 'first line\nsecond line' })
    expect(body).not.toContain('\n')
    expect(body).toContain('Ex plore')
    expect(body).toContain('first line second line')
  })

  test('truncate counts characters, and ends with an ellipsis', () => {
    expect(truncate('abcdef', 4)).toBe('abc…')
    expect(truncate('abc', 1)).toBe('…')
    expect(truncate('abc', 0)).toBe('')
    expect(truncate('ab', 4)).toBe('ab')
  })
})

describe('robustness', () => {
  test('every row is keyed by its agent id (test_every_row_matches_the_required_schema)', () => {
    const out = bodies([agent({ id: 'a' }), agent({ id: 'b' })])
    expect(Object.keys(out)).toEqual(['a', 'b'])
    for (const body of Object.values(out)) {
      expect(typeof body).toBe('string')
    }
  })

  test('nothing in, nothing out (test_malformed_input_emits_nothing_and_exits_zero)', () => {
    expect(buildRows([], PLAIN, NOW, 120)).toEqual({ bodies: {}, widths: '' })
    expect(bodies([null as never, 'nope' as never])).toEqual({})
  })

  test('agents without an id are skipped (test_tasks_without_an_id_are_skipped)', () => {
    const out = bodies([{ status: 'running' } as RowAgent, agent({ id: 'keeper' })])
    expect(Object.keys(out)).toEqual(['keeper'])
  })

  test('missing fields do not crash (test_missing_fields_do_not_crash)', () => {
    const out = bodies([{ id: 'bare' }])
    expect(Object.keys(out)).toEqual(['bare'])
    expect(out.bare).toBe('?   ctx ?%')
  })

  test('an absent or bad width falls back to 80 (test_absent_columns_falls_back_to_a_sane_width)', () => {
    for (const columns of [undefined, 0, -5, Number.NaN]) {
      const body = buildRows([agent({ description: 'z'.repeat(300) })], PLAIN, NOW, columns).bodies.t1 ?? ''
      expect(length(body)).toBe(80)
    }
  })
})
