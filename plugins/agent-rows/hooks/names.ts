// Provider inference and model-name normalization, ported from
// .claude/statusline/statusline.py unchanged in behaviour.
//
// statusline.py keeps its own copies for the main status line. Both sides are
// held to the same cases by .claude/statusline/fixtures/model_names.json (the
// Python side in tests/test_plugin_agent_rows.py, this side in
// names.test.ts through model-names.cases.ts).
//
// The auth token is read only for its `ccr-` prefix. It is never logged,
// stored or put in a row.

export type Provider =
  | 'claude'
  | 'zai'
  | 'ccr'
  | 'local'
  | 'deepseek'
  | 'fireworks'
  | 'minimax'
  | 'kimi'
  | 'unknown'

export type Billing = 'subscription' | 'api' | 'local'

// Mirrors statusline.py `_is_ccr_token`.
export function isCcrToken(authToken: string | undefined): boolean {
  return Boolean(authToken) && authToken!.trim().toLowerCase().startsWith('ccr-')
}

const PRIVATE_LAN = /192\.168\.|^https?:\/\/10\.\d|172\.(1[6-9]|2\d|3[01])\./

// Mirrors statusline.py `_infer_provider_billing`.
export function inferProviderBilling(
  baseUrl: string | undefined,
  authToken?: string,
): [Provider, Billing] {
  // A ccr- router token identifies the gateway even when the URL alone is ambiguous.
  if (isCcrToken(authToken)) {
    return ['ccr', 'subscription']
  }
  if (!baseUrl) {
    return ['claude', 'subscription']
  }
  const url = baseUrl.toLowerCase()

  // claude-code-router gateway: checked before the localhost/LAN heuristics,
  // since claude-router.localhost and LAN-hosted routers proxy subscription
  // providers, they do not serve local models.
  if (url.includes('claude-router')) {
    return ['ccr', 'subscription']
  }
  if (url.includes('127.0.0.1') || url.includes('localhost')) {
    return ['local', 'local']
  }
  // Private RFC-1918 ranges (LAN)
  if (PRIVATE_LAN.test(url)) {
    return ['local', 'local']
  }
  if (url.includes('api.z.ai') || url.includes('open.bigmodel.cn') || url.includes('dev.bigmodel.cn')) {
    return ['zai', 'subscription']
  }
  if (url.includes('api.deepseek.com')) {
    return ['deepseek', 'api']
  }
  if (url.includes('fireworks.ai')) {
    return ['fireworks', 'api']
  }
  if (url.includes('minimax.io')) {
    return ['minimax', 'api']
  }
  if (url.includes('moonshot.ai')) {
    return ['kimi', 'api']
  }
  return ['unknown', 'api']
}

// Router alias prefixes (claude-code-router zai-/ocg- model aliases).
const VENDOR_PREFIX = /^(?:zai|ocg)-/i

// Mirrors statusline.py `_strip_vendor_prefix`.
export function stripVendorPrefix(name: string): string {
  return name.replace(VENDOR_PREFIX, '')
}

// Python's str.capitalize(): first character upper, the rest lower.
function capitalize(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1).toLowerCase()
}

// Mirrors statusline.py `_normalize_model_name`.
export function normalizeModelName(raw: string, provider: string): string {
  const clean = stripVendorPrefix(raw.replace(/\[.*?\]/g, '').trim())
  const lower = clean.toLowerCase()

  // Concrete families first: a name like "deepseek-v4-flash-haiku" carries a
  // tier keyword but is not a Claude model.
  if (lower.startsWith('glm')) {
    const suffix = clean.slice(3)
    if (provider === 'fireworks') {
      return `Fireworks GLM${suffix}`
    }
    return `GLM${suffix}`
  }
  if (lower.startsWith('deepseek')) {
    return 'DeepSeek'
  }
  if (lower.startsWith('minimax')) {
    return 'MiniMax'
  }
  if (lower.startsWith('kimi')) {
    return 'Kimi'
  }

  // Claude family: match by tier keyword present in the name
  if (lower.includes('opus')) {
    return 'Opus'
  }
  if (lower.includes('sonnet')) {
    return 'Sonnet'
  }
  if (lower.includes('haiku')) {
    return 'Haiku'
  }

  // Local models: append " local" if not already present
  if (provider === 'local') {
    const first = clean.split(/\s+/)[0] ?? ''
    const base = capitalize(first.replace(/[^a-zA-Z0-9]/g, '')) || 'Local'
    if (lower.includes('local')) {
      return clean
    }
    return `${base} local`
  }

  return clean || 'Claude'
}
