import { describe, expect, test } from 'claude-code/testing'
import { MODEL_NAME_CASES } from './model-names.cases'
import { inferProviderBilling, isCcrToken, normalizeModelName } from './names'

// The parity cases statusline.py is held to as well
// (.claude/statusline/fixtures/model_names.json, tests/test_plugin_agent_rows.py).

describe('model_names.json parity', () => {
  test('there are cases to compare', () => {
    expect(MODEL_NAME_CASES.length).toBeGreaterThan(20)
  })

  for (const c of MODEL_NAME_CASES) {
    test(`${c.base_url ?? '(no base url)'} ${c.token ?? '(no token)'} ${c.model}`, () => {
      const [provider] = inferProviderBilling(c.base_url ?? undefined, c.token ?? undefined)
      expect(provider).toBe(c.provider)
      expect(normalizeModelName(c.model, c.provider)).toBe(c.label)
    })
  }
})

describe('billing', () => {
  // statusline.py's billing half, from test_ccr_quota.py's DetectionTest.
  test('router and token are subscription, localhost is local', () => {
    expect(inferProviderBilling('https://claude-router.example.com')).toEqual(['ccr', 'subscription'])
    expect(inferProviderBilling('http://127.0.0.1:3456', 'ccr-test')).toEqual(['ccr', 'subscription'])
    expect(inferProviderBilling('http://127.0.0.1:18083')).toEqual(['local', 'local'])
    expect(inferProviderBilling('https://api.z.ai/api/anthropic', 'not-ccr')).toEqual(['zai', 'subscription'])
    expect(inferProviderBilling(undefined)).toEqual(['claude', 'subscription'])
    expect(inferProviderBilling('https://api.deepseek.com/anthropic')).toEqual(['deepseek', 'api'])
    expect(inferProviderBilling('https://gateway.example.com')).toEqual(['unknown', 'api'])
  })

  test('only a ccr- prefix marks a router token', () => {
    expect(isCcrToken('ccr-test')).toBe(true)
    expect(isCcrToken('  CCR-test ')).toBe(true)
    expect(isCcrToken('not-ccr')).toBe(false)
    expect(isCcrToken('')).toBe(false)
    expect(isCcrToken(undefined)).toBe(false)
  })
})
