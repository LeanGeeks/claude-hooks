# Claude Code Status Line

Provider-aware one-line status showing model, context usage, prompt-cache freshness,
rate limits, and cost.

## Quick setup

`./install.sh` copies the script to `~/.claude/statusline/` and adds this to `~/.claude/settings.json`:

```json
{
  "statusLine": {
    "type": "command",
    "command": "python3 ~/.claude/statusline/statusline.py",
    "refreshInterval": 30
  }
}
```

To decorate the subagent rows in the agent panel (ctrl-t) as well, add the companion setting:

```json
{
  "subagentStatusLine": {
    "type": "command",
    "command": "python3 \"$CLAUDE_PROJECT_DIR/.claude/statusline/subagent.py\""
  }
}
```

The command runs through a shell with `CLAUDE_PROJECT_DIR` set, so the path above resolves wherever the repo is checked out.

Both scripts require Python 3 and use only the standard library. `subagent.py` imports `statusline.py` from its own directory, so keep them side by side.

## Sample output

| Scenario | Output |
|---|---|
| Claude Max (with rate limits) | `Opus \| ctx 61% \| 5h 43% reset 1:12 \| 7d 18%` |
| Claude (before first API call) | `Sonnet \| ctx ?` |
| GLM Coding Plan (live quota, credit era) | `GLM-4.7 plan \| ctx 58% \| 5h 1% reset at 20:13 (in 3:29) \| 7d 36% resets in 4d` |
| GLM Coding Plan (weekly inside 24h) | `GLM-4.7 plan \| ctx 58% \| 5h 1% reset at 20:13 (in 3:29) \| 7d 36% reset at 19:40 (in 23:26)` |
| GLM Coding Plan (during peak hours) | `🔥 PEAK HOURS \| GLM-5.3 plan \| ctx 18% \| 5h 14% reset at 13:13 (in 3:50) \| 7d 39% resets in 4d \| Peak hours end at 14:00 (in 3:25)` |
| GLM Coding Plan (peak < 1h away) | `GLM-5.3 plan \| ctx 18% \| 5h 14% reset at 13:13 (in 3:50) \| 7d 39% resets in 4d \| ⚠️ Peak hours start at 10:00 (in 13:25)` |
| GLM Coding Plan (stale cache) | `GLM-5.1 plan \| ctx 72% \| 5h 81% reset at 21:40 (in 0:12) stale` |
| GLM Coding Plan (no quota) | `GLM plan \| ctx 58% \| quota ?` |
| DeepSeek API | `DeepSeek \| ctx 44% \| $0.10` |
| Fireworks GLM-5.1 | `Fireworks GLM-5.1 \| ctx 51% \| $0.15` |
| MiniMax API | `MiniMax \| ctx 38% \| $0.04` |
| Kimi API | `Kimi \| ctx 49% \| $0.07` |
| Unknown API model | `Kimi \| ctx 49% \| cost ?` |
| Gemma local | `Gemma local \| ctx 32%` |
| Effort-capable model | `Opus · xhigh \| ctx 61% \| 5h 43% reset 1:12` |
| Main thread running an agent | `Opus · high \| agent reviewer \| ctx 22%` |
| Prompt cache still warm | `Opus · high \| ctx 61% \| warm 58m \| 5h 43% reset 1:12` |
| Session open, nothing sent yet | `Opus · high \| ctx ?` |
| Session idle past its cache | `Opus · high \| ctx 61% \| cold 2h30m \| 5h 43% reset 1:12` |
| Provider that reports no cache TTL | `GLM-5.3 plan \| ctx 58% \| idle 12m \| 5h 1% resets in 4d` |
| One pending one-shot cron (task 59) | `Opus \| ctx 61% \| warm 58m \| ⏰ 17:02 "Dec 7 release, she…" \| 5h 43%` |
| Several pending timers, soonest shown | `Opus \| ctx 61% \| warm 58m \| ⏰ 3 · next 17:02 "Dec 7 release, she…" \| 5h 43%` |
| A timer past its time, not seen firing | `Opus \| ctx 61% \| ⏰ due "Fallback heartbeat whil…"` |

## Provider inference

Provider and billing mode are inferred automatically from `ANTHROPIC_BASE_URL`:

| Base URL | Provider | Billing |
|---|---|---|
| (none / default) | `claude` | `subscription` |
| `127.0.0.1`, `localhost` | `local` | `local` |
| `api.z.ai`, `open.bigmodel.cn` | `zai` | `subscription` |
| `api.deepseek.com` | `deepseek` | `api` |
| `fireworks.ai` | `fireworks` | `api` |
| `minimax.io` | `minimax` | `api` |
| `moonshot.ai` | `kimi` | `api` |

## Override env vars

Set these in your launcher function to override inference:

| Variable | Values | Purpose |
|---|---|---|
| `CC_STATUS_PROVIDER` | `claude`, `zai`, `local`, `deepseek`, `fireworks`, `minimax`, `kimi`, `unknown` | Force provider |
| `CC_STATUS_BILLING` | `subscription`, `api`, `local` | Force billing mode |
| `CC_STATUS_PROFILE` | free-form | Custom profile label |
| `CC_STATUS_MODEL` | free-form | Override model display name |

## Behavior by billing type

- **subscription/claude** — shows `rate_limits` from Claude Code (5-hour and 7-day windows)
- **subscription/zai** — fetches GLM Coding Plan quota from Z.ai monitor API; falls back to stale cache or `quota ?`
- **api** — shows accumulated cost (e.g. `$0.18`) when pricing is configured for the model, otherwise `cost ?`. No segment is shown until the first non-null `current_usage`.
- **local** — no rate limits or cost shown

## GLM Coding Plan quota

When launched with `ANTHROPIC_BASE_URL` pointing to `api.z.ai`, `open.bigmodel.cn`, or `dev.bigmodel.cn`, the status line fetches live quota from:

```
GET {baseDomain}/api/monitor/usage/quota/limit
Authorization: {ANTHROPIC_AUTH_TOKEN}
```

The API has had two payload eras; both are supported:

**Credit era** (since the 2026-08 credit-system migration) — windows arrive as `CREDIT_LIMIT` entries with a `unit`/`number`-encoded window and credit amounts (`usage` = window allowance, `currentValue` = spent, `percentage` = used share):

```json
{ "data": { "limits": [
    { "type": "CREDIT_LIMIT", "unit": 3, "number": 5, "usage": 12000,
      "currentValue": 208, "remaining": 11791, "percentage": 1,
      "nextResetTime": 1787242384006 },
    { "type": "CREDIT_LIMIT", "unit": 6, "number": 1, "usage": 60000,
      "currentValue": 22027, "remaining": 37972, "percentage": 36,
      "nextResetTime": 1787581390997 } ], "level": "pro" } }
```

**Token era** (legacy) — `TOKENS_LIMIT` entries (5h + weekly token quota) plus a `TIME_LIMIT` entry (monthly MCP/tool usage).

The `unit` enum on window entries is undocumented officially; it is decoded as `5=minute, 3=hour, 1=day, 6=week` (cross-checked against multiple community quota monitors), so `unit=3, number=5` → 5-hour window and `unit=6, number=1` → weekly window.

Fields displayed:

| Field | Source |
|---|---|
| `5h N% reset at HH:MM (in H:MM)` | Window limit with duration ≤ 6h (5-hour quota/credits) |
| `7d N% resets in Nd` / `7d N% reset at HH:MM (in H:MM)` | Longest window (weekly quota/credits); floored whole days beyond 24h, wall clock + countdown inside the final 24h |
| `MCP N%` | `TIME_LIMIT` percentage (monthly MCP/tool usage), when present |

Reset times render in the local timezone: `reset at 20:13 (in 4:29)` means the window refreshes at 20:13 local, 4h29m from now. The Z.ai back office shows the same moment in Beijing time (UTC+8) — a back-office `00:13` is the statusline's `20:13` at UTC+4, and the `(in …)` part is the countdown back offices omit.

Window classification prefers the decoded duration: the shortest window ≤ 6h is the 5-hour bucket, the longest is weekly, and a single window lands in whichever bucket its duration matches. When no duration decodes (unknown `unit`), entries fall back to `nextResetTime` ordering — soonest reset = 5-hour window. That fallback mislabels only while the weekly window is in its final hours, which is why duration decoding takes priority.

The raw auth token is never printed or persisted. The cache key is a short SHA-256 hash of the token.

### Peak hours

Credit plans charge off-peak model usage at **50% of the standard credit rate** (legacy plans charged 3× during peak), so it pays to know the window:

- **Peak = Mon–Fri 14:00–18:00 UTC+8** (06:00–10:00 UTC); weekends are off-peak all day
- Source: Z.ai's Plan Update Announcement (docs.z.ai/devpack/notice/usage-revision.md) and devpack overview; the window is purely clock-derived — no Z.ai endpoint exposes it

Rendering (zai subscription only):

| State | Display |
|---|---|
| during peak | `🔥 PEAK HOURS` as the leading segment, plus trailing `Peak hours end at HH:MM (in H:MM)` |
| < 1h before peak | trailing `⚠️ Peak hours start at HH:MM (in M:SS)` |
| otherwise | nothing |

Countdowns inside the final hour switch to M:SS (e.g. `13:25` = 13 min 25 s). Wall-clock times are local, like the quota resets.

### Cache

Quota responses are cached at:

```
~/.cache/claude-statusline/glm-quota-{token-hash}.json
```

- TTL: 60 seconds. Fresh cache is used as-is without a network call.
- On TTL expiry: attempts a live fetch. On success, cache is updated atomically.
- Only payloads that actually carry limit entries are cached. Z.ai signals failures (e.g. expired tokens) inside HTTP 200 bodies (`{"code": 1000, "msg": "Authentication Failed", "success": false}`); those are never written over previously good cache.
- On network failure (URLError / timeout / 5xx): serves stale cache with `stale` marker.
- On auth failure (HTTP 401/403, or in-body `code 1000`/auth message): shows `quota ?`; stale data is not used.
- No cache and no network: shows `quota ?`.

### Validation without network

Write a fake cache fixture and run:

```bash
SCRIPT=.claude/statusline/statusline.py
FAKE_TOKEN=test-token
HASH=$(python3 -c "import hashlib; print(hashlib.sha256(b'$FAKE_TOKEN').hexdigest()[:16])")
CACHE=~/.cache/claude-statusline/glm-quota-$HASH.json
mkdir -p ~/.cache/claude-statusline
python3 -c "
import json, time
print(json.dumps({'_cached_at': time.time(), 'data': {'limits': [
  {'type': 'CREDIT_LIMIT', 'unit': 3, 'number': 5, 'usage': 12000,
   'currentValue': 4440, 'percentage': 37, 'nextResetTime': (time.time()+11130)*1000},
  {'type': 'CREDIT_LIMIT', 'unit': 6, 'number': 1, 'usage': 60000,
   'currentValue': 15000, 'percentage': 25, 'nextResetTime': (time.time()+300000)*1000}
]}}))" > "$CACHE"

echo '{"model":{"display_name":"GLM-4.7"},"context_window":{"used_percentage":58}}' | \
  ANTHROPIC_BASE_URL=https://api.z.ai/api/anthropic \
  ANTHROPIC_MODEL=glm-4.7 \
  ANTHROPIC_AUTH_TOKEN="$FAKE_TOKEN" \
  python3 $SCRIPT
# Expected: GLM-4.7 plan | ctx 58% | 5h 37% reset at <local HH:MM> (in 3:05) | 7d 25% resets in 3d
```

## Debug mode

```bash
CC_STATUS_DEBUG=1 echo '{"context_window":{"used_percentage":42}}' | python3 statusline.py
```

`CC_STATUS_DIAGNOSTIC=1` appends a sanitized record per render under
`~/.cache/claude-statusline/diagnostics/`. Its `prompt_cache` entry answers which source
fed the cache cell in a real session — `{"present": true, "ttl": "1h"}` means the harness
published its own ledger and the transcript was never read:

```bash
jq -c .prompt_cache ~/.cache/claude-statusline/diagnostics/*.jsonl | tail -3
```

## Manual testing

```bash
SCRIPT=.claude/statusline/statusline.py

# Claude Max with rate limits
cat .claude/statusline/fixtures/claude-max.json | python3 $SCRIPT

# GLM Coding Plan
cat .claude/statusline/fixtures/glm-plan.json | \
  ANTHROPIC_BASE_URL=https://api.z.ai/api/anthropic \
  ANTHROPIC_MODEL=glm-4.7 python3 $SCRIPT

# Local Gemma
cat .claude/statusline/fixtures/gemma-local.json | \
  ANTHROPIC_BASE_URL=http://127.0.0.1:18080 \
  ANTHROPIC_MODEL='gemma[128k]' python3 $SCRIPT

# DeepSeek API
cat .claude/statusline/fixtures/deepseek-api.json | \
  ANTHROPIC_BASE_URL=https://api.deepseek.com/anthropic \
  ANTHROPIC_MODEL='deepseek-v4-pro[500k]' python3 $SCRIPT
```

## Usage field structure (diagnostic findings)

Task 06-03a ran diagnostics on the `context_window` payload. Full findings are in
`.claude/statusline/fixtures/cost-diagnostics/diagnostic-summary.md`.

Key results for the cost engine (task 06-03b):

| Field | Observed type | Notes |
|---|---|---|
| `context_window.current_usage` | integer \| null | **Plain integer** — total cumulative context tokens. Null before first API call. No per-bucket breakdown observed. |
| `context_window.used_percentage` | number \| null | Context occupancy 0–100 |
| `context_window.context_window_size` | integer | Model's max context window |
| `cost.total_cost_usd` | null | Always null for custom API providers — not usable for cost calculation |

**No per-bucket token fields** (`input_tokens`, `output_tokens`, `cache_creation_input_tokens`,
`cache_read_input_tokens`) were found inside `current_usage`. The nested-object form described in
the task spec was not observed.

**Consequence for cost engine:** use a `blended_per_million` rate applied to the integer delta
`current_usage_new − current_usage_prev`. Per-bucket pricing can be added later if a live
diagnostic run confirms the bucket fields exist. See the diagnostic summary for the full dedupe
strategy.

## Cost engine

When billing is `api`, the status line accumulates per-session cost from `context_window.current_usage` and pricing config.

### Pricing config

Repo default lives at `.claude/statusline/pricing.default.json`. User overrides at `~/.config/claude-statusline/pricing.json` are deep-merged on top (per-model entries fully replace the default).

Schema:

```json
{
  "version": 1,
  "currency": "USD",
  "providers": {
    "<provider>": {
      "models": {
        "<pricing_key>": {
          "input_per_million": 1.0,
          "output_per_million": 2.0,
          "cache_write_per_million": 1.25,
          "cache_read_per_million": 0.1,
          "blended_per_million": 1.0,
          "source": "...",
          "retrieved_at": "..."
        }
      }
    }
  }
}
```

- All four bucket fields are required to price a per-bucket usage object.
- `blended_per_million` is required to price an integer `current_usage` (the form observed in the diagnostic). It is also used as a fallback for partially-bucketed payloads.
- Unknown or incomplete pricing → `cost ?`.
- `cost.total_cost_usd` from Claude Code is **never** used as a fallback for custom API providers (always null in observed payloads).

### Usage bucket mapping

When `context_window.current_usage` is a dict, the engine maps:

| Source field | Bucket |
|---|---|
| `input_tokens` | `input` |
| `output_tokens` | `output` |
| `cache_creation_input_tokens` | `cache_write` |
| `cache_read_input_tokens` | `cache_read` |

When `current_usage` is a plain integer (the form observed in diagnostics), the engine treats deltas of that integer as `input` tokens priced at `blended_per_million`.

### Pricing key lookup

The pricing key is derived from the raw model identifier (preferring `CC_STATUS_MODEL`, then `ANTHROPIC_MODEL`, then `model.display_name`):

1. Strip any bracketed context suffix (e.g. `[500k]`).
2. Lowercase.

So `deepseek-v4-pro[500k]` looks up `providers.deepseek.models.deepseek-v4-pro`. The same model under a different provider (e.g. `glm-5.1` on Fireworks vs Z.ai) is intentionally looked up under the matching provider — there is no cross-provider aliasing.

### Session state

State is persisted at `~/.cache/claude-statusline/cost-{session_key}.json`, where `session_key` is a 16-char SHA-256 prefix of `session_id` (or `no-session` when absent). Writes are atomic (`tmp + os.replace`). Stored fields: provider, normalized model, pricing key, total cost, per-bucket totals, last-seen counters, and a capped (last 100) list of usage fingerprints. Prompts, completions, transcripts, paths, and raw tokens are never written.

### Dedupe strategy

Per the diagnostic conclusion (`fixtures/cost-diagnostics/diagnostic-summary.md`): `current_usage` is cumulative and identical between renders within the same API call. The engine:

1. Reads the previous total/buckets from session state.
2. Computes a positive delta (`new - prev`); zero or negative deltas are skipped.
3. Hashes a fingerprint (provider + pricing_key + session_id + canonical usage) to guard against accidental replay; fingerprints already seen are skipped.
4. Multiplies the delta by the appropriate rate(s) and adds to the running total.
5. Writes new state atomically.

### Cost format

- `>= $0.01` → two decimals, e.g. `$0.18`.
- `>= $0.001 and < $0.01` → three decimals, e.g. `$0.004`.
- `< $0.001` → four decimals.
- Unpriced API provider → `cost ?`.
- Subscription/local → no cost segment at all.

### Tests

All test suites are dependency-free and run without provider credentials. Each test uses a temporary `HOME` so cache/state files do not leak between cases.

```bash
python3 .claude/statusline/test_cost_engine.py -v          # generic engine
python3 .claude/statusline/test_deepseek_pricing.py -v     # DeepSeek integration
python3 .claude/statusline/test_additional_vendor_pricing.py -v  # Fireworks, MiniMax, Kimi
python3 .claude/statusline/test_hardening.py -v            # review checks (06-03e)
python3 .claude/statusline/test_glm_quota.py -v            # GLM quota parse/cache (credit + token eras)
python3 .claude/statusline/test_subagent.py -v             # per-subagent line + effort/agent segments
python3 .claude/statusline/test_cache_freshness.py -v      # prompt-cache cell (both lines)
python3 .claude/statusline/test_timers.py -v               # pending-timers segment (task 59)
```

`test_hardening.py` covers: dedupe across renders, distinct `session_id` isolation, unknown-provider behavior, state-file content safety (no tokens / prompts / transcripts / commands), suppression for subscription and local billing, no-network guarantee for the cost path, runtime budget, and absence of git information in the rendered line.

### Cost display contract

Summary of guarantees verified by `test_hardening.py`:

- `cost ?` means the provider/model is API-billed but pricing is **unknown or incomplete**. It is never shown for subscriptions or local models, and never shown when cumulative usage is unavailable (no segment is rendered in that case).
- `$0.00` is only displayed for **known** pricing where the priced delta evaluates to zero. Unknown pricing always renders `cost ?`, never `$0.00`.
- `cost.total_cost_usd` from Claude Code is **never** consulted for custom API providers. The diagnostic record may capture it for analysis, but the rendered status line and the cost engine ignore it.
- Subscription billing (`claude`, `zai`) and local billing suppress all cost segments unconditionally.
- Cost calculation is purely local: pricing config is loaded from disk, and accumulated state is read/written under `~/.cache/claude-statusline/`. No network calls are made on the cost path.
- State files (`cost-{session_key}.json`) contain only: schema version, session_id, provider, normalized model name, pricing key, total cost, per-bucket totals, last-seen counters, capped fingerprint list, and an ISO timestamp. No prompts, completions, transcript content, command text, or auth tokens are ever persisted.

### Per-provider pricing notes

#### Fireworks (`provider=fireworks`)

Source: https://fireworks.ai/pricing — retrieved 2026-05-03

| Model key | Input | Output | Cache read | Cache write |
|---|---|---|---|---|
| `glm-5.1` | $1.40/M | $4.40/M | $0.26/M | not published |
| `minimax-m2p5` | $0.30/M | $1.20/M | $0.03/M | not published |

Fireworks publishes cached-input (read) pricing but not cache-write pricing. The engine uses `blended_per_million` (= input rate) as the fallback for both integer `current_usage` payloads and bucket payloads missing `cache_write_per_million`. The general platform policy states "cached input tokens are priced at 50% for all text and vision language models, unless otherwise specified"; per-model exceptions (like GLM-5.1) are listed on the pricing page.

#### MiniMax (`provider=minimax`)

Source: https://platform.minimax.io/docs/guides/pricing-paygo — retrieved 2026-05-03

| Model key | Input | Output | Cache write | Cache read |
|---|---|---|---|---|
| `minimax-m2.7` | $0.30/M | $1.20/M | $0.375/M | $0.06/M |

MiniMax publishes all four bucket rates. The pricing key for `ANTHROPIC_MODEL=MiniMax-M2.7` is `minimax-m2.7` (lowercased).

Note: `minimax-m2p5` on Fireworks is a separately hosted model billed by Fireworks at their rates, not by MiniMax directly.

#### Kimi / Moonshot (`provider=kimi`)

Source: https://platform.kimi.ai/docs/pricing/chat-k25 and /chat-k2 — retrieved 2026-05-03

| Model key | Input / cache miss | Output | Cache write | Cache hit |
|---|---|---|---|---|
| `kimi-k2.5` | $0.60/M | $3.00/M | $0.60/M | $0.10/M |
| `kimi-k2-0905-preview` | $0.60/M | $2.50/M | $0.60/M | $0.15/M |

Kimi's pricing page defines two input tiers: cache-miss (token not in cache, billed at standard input rate) and cache-hit (token served from cache at discounted rate). There is no separate cache-write fee — writing tokens to the cache is billed at the cache-miss (input) rate. `cache_write_per_million` is set to the input rate per this official two-tier structure.

## Per-subagent status line

`subagent.py` decorates each subagent row in the agent panel. Claude Code pipes the row
context as JSON on stdin and expects one `{"id": ..., "content": ...}` JSON object per
line on stdout; ids not in the current task set are ignored. It ticks ~300 ms after
agents appear and every 5 s after that, with a 5 s timeout per run.

```
❯ ● Explore-2      Opus · high     ctx 38%    1m12s   warm    4m   searching for statusline callers
  ● code-review    Sonnet · ~max   ctx  7%      14s   warm    2m   reviewing the diff for correctness
    ● Opus · ~high   ctx 62%     done   cold 2h15m   mapping hook registration
```

The decoration **replaces the whole row** apart from the leading status glyph, so the
agent name and description are rendered here too. Metadata comes first at fixed column
widths and the description takes whatever is left, so only the description ever
truncates. The row is capped at the `columns` value in the payload.

Cells, left to right:

| Cell | Source | Notes |
|---|---|---|
| name | `tasks[].name` | Allocated per agent type (`Explore`, `Explore-2`). Omitted when absent; the column disappears entirely if no agent has one. |
| model · effort | `tasks[].model`, `tasks[].effort` | Model normalized by `_normalize_model_name()`. `~` marks an inherited effort. Omitted for models without the effort capability. |
| ctx | `tokenCount` / `contextWindowSize` | Green < 50%, yellow < 80%, red above. `ctx ?%` when the window is unknown. |
| state | `status`, `startTime` | Elapsed while running; `done` / `failed` / `killed` once settled — the payload carries no `endTime`, so a clock would keep ticking after the agent stopped. |
| cache | the agent's own transcript | `warm <left>` while the agent's prompt cache is still live, `cold <idle>` once it has expired, `idle <age>` where the TTL is unknowable. Green, yellow inside the last tenth of the window (never less than a minute of warning), dim otherwise. Blank when the transcript cannot be found; the column disappears when no agent has one. |
| description | `label` (live progress summary), else `description` | Dimmed, truncated with `…`. |

Colour is ANSI, rendered through Claude Code's `Ansi` component. Rows are dimmed unless
selected or being viewed, so colour mostly reads on the active row. Set
`CC_STATUS_NO_COLOR=1` or `NO_COLOR` for plain text.

### Effort resolution

A subagent only carries its own `effort` when its agent definition pins one; otherwise
Claude Code falls back to the session effort, then the model's catalogue default, then
`high`. `subagent.py` mirrors that chain and marks everything not pinned by the agent
with `~`:

1. `tasks[].effort` — pinned by the agent definition, rendered plain.
2. Session effort — read from `~/.cache/claude-statusline/session-{session_key}.json`,
   which `statusline.py` writes whenever the main payload carries `effort.level`
   (that value is already fully resolved by the harness).
3. The model's catalogue `default_effort` (e.g. `claude-opus-4-7` → `xhigh`).
4. `high`.

Models with no effort capability (Haiku, pre-4.6 Sonnet/Opus, and every non-Claude
provider) show no effort cell. Unknown `claude-*` ids are assumed capable, so new
releases keep showing a level instead of silently dropping the cell.

Only `local_agent` rows are decorated — teammates, remote agents, workflows and
background bash rows keep their default rendering, because Claude Code does not pass
them to this command.

### Fields not available

The payload has no cost, `agentType` (only the derived `name`), tool-use count, last
tool name, queued-message count, backgrounded/idle flags, `endTime` or spawn depth. The
default row's `N queued` counter cannot be reproduced. Claude Code 2.1.274 does send
`type`, `cwd` and `tokenSamples` (a 16-deep ring buffer of `tokenCount`, one sample per
tick — about 80 s of history), none of which this script uses. `prompt_cache` is not
among them either: that block covers the main conversation only, which is why agent rows
derive cache freshness from transcripts instead.

## Prompt cache freshness

The main line asks Claude Code, which publishes its own ledger; the subagent rows have
no such field and read the transcripts on disk.

**Main line — `prompt_cache` in the payload.** Present once the first response lands
(`pqo()` in the 2.1.274 bundle, documented in the statusLine stdin schema):

| Field | Used for |
|---|---|
| `expires_at` | Unix seconds when the prefix goes cold — counted down directly. |
| `ttl` | `"5m"` / `"1h"`, the TTL the last request wrote. With `expires_at` it also gives the last call's time, which is what a cold cell reports. |
| `warm` | Whether the prefix is live *now*. It knows one thing the transcript cannot show — that the last response reported no cache tokens — so when it says cold, it wins over the arithmetic. |
| `caching_observed` | False means caching is off or unreported; `expires_at` is null and the transcript fallback takes over. |

`misses`, `hit_ratio`, `expected_rebuilds` and `last_miss_cause` (`system_prompt_changed`,
`tools_changed`, `ttl_expired_5m`, …) ride along in the same block, unused so far — the
obvious next segment if "what broke the cache" is ever worth a cell.

A session just resumed has no such block either: it is `null` until the first response
(checked on 2.1.358). The cache itself survives the restart, so the cell still counts down.

**Subagent rows, and any payload without that block, fall back to the transcripts:**

- The main line counts from the timestamp of the last response, not from the file's
  mtime: resuming writes to the transcript without calling the API, which used to restart
  the countdown. Entries with the model `<synthetic>` (API errors) are passed over. The
  mtime is used only when no response carries a timestamp.
- Each subagent appends to `<project>/<session>/subagents/agent-<id>.jsonl` as it works
  (`tasks[].id` *is* the agent id), and the main session to `<project>/<session>.jsonl`,
  which arrives in both payloads as `transcript_path`. Claude Code writes both live —
  file mtime tracks the last entry to within ~100 ms — so one `stat()` per subagent row
  is the whole clock.
- The TTL is then read back from the last recorded `usage`, never assumed: a non-zero
  `cache_creation.ephemeral_1h_input_tokens` means the 1h window, `ephemeral_5m` the 5m
  one. It is not a constant — 1h applies to allowlisted *query sources* on a
  subscription, drops back to 5m in overage, and an agent can be handed its own
  override — so reading each agent's own usage is what keeps the countdown honest. A turn that only *read* the cache
  records neither counter, so the lookup walks back until one is decisive.
- **A subagent does not run on the session's TTL.** The 1h window is granted per query
  source against an allowlist the main thread is on and the subagent sources are not, so
  a session caches for 1h while every agent it spawns caches for 5m (`yRn`/`GAn` in the
  2.1.274 bundle; `CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL` and the `subagentPromptCacheTtl`
  setting move it). Reading the session's value into an agent row put an hour of life on
  a cache with five minutes of it, until the agent answered and the row dropped from
  `warm 59m` to `warm 4m` in one tick.
- So an agent that has not answered yet takes the TTL its **siblings** in the same
  session are recording — evidence rather than inheritance, sampled from the three most
  recently written `agent-*.jsonl` beside it. The first agent of a session has no cohort
  to read, so its cell stays blank until its own first answer lands.
- A transcript that records no API call at all gets no cell rather than `idle 0s`: that
  is a session or agent with no cache yet, not a provider declining to report one.
- Where no TTL can be read at all, the cell falls back to `idle <age>`: it reports the
  clock without claiming a cache state. Non-Anthropic providers land here — a GLM
  session records large `cache_read_input_tokens` with `ephemeral_1h`/`ephemeral_5m`
  both zero on every turn, so its cache lifetime is genuinely unknowable from the
  transcript, and guessing 5m would be worse than saying nothing.

Caveats: agents spawned as forks run with `skipTranscript` and have no file at all, so
their cell stays blank. The mtime is the last *write*, so a subagent row can read
slightly fresher than its last API call, never staler. The countdown is only as current
as the tick: subagent rows refresh every 5 s while any agent row exists, and the main line
follows `statusLine.refreshInterval` (seconds) plus event-driven updates.

Cost per row per tick is one `stat()` plus a bounded tail read — 64 KB, and 512 KB only
when that was not decisive: measured at ~0.3 ms against a 20 MB transcript, ~3 ms where
no TTL is recorded at all.

## Pending timers (task 59)

One `⏰` segment after the cache cell shows what the session has scheduled:
`CronCreate` jobs and the `/loop` `ScheduleWakeup`. Those live in Claude Code's
memory only, so `timers_hook.py` (installed with this feature, wired to
`PostToolUse[CronCreate|CronDelete|CronList|ScheduleWakeup]`, `SessionStart`,
`SessionEnd`) mirrors them into `~/.claude/timers/<key>.json`, one file per
session, where `<key>` is the same 16-char SHA-256 prefix used for the cost
state. The status line only reads the mirror; the hook is its only writer.

- **Fired timers** are recognised from the transcript tail (512 KB): a firing
  is a `type: "user"` entry with `turnOrigin: "scheduled"` — cron jobs carry
  the job id in `scheduledTaskId`, the wakeup is matched by
  `wakeupSource: "loop_wakeup"` plus a timestamp at/after its fire time.
- **Pruning is in memory only**: fired one-shots and wakeups, expired recurring
  jobs (past `expires_at`, from `maxAgeMs`), and timers more than 6 h overdue
  without a firing record are dropped. A timer past its time that has not
  fired yet (the agent is busy — timers fire only when the REPL is idle) shows
  `due`.
- **Recurring next fire**: `next_fire_at` while it is in the future, otherwise
  recomputed from the 5-field cron in local time (`*`, lists, ranges, `*/n`
  steps; Vixie day-of-month OR day-of-week when both are restricted). The
  search steps candidate days, so a cron matching nothing within 31 days costs
  ~31 day checks, not 45k minute steps. Unparseable or never-matching crons
  fall back to the human schedule with no time.
- **`/clear`** keeps jobs and the pending wakeup alive under a new session id:
  the hook parks the mirror as `pending-clear-<cwd hash>.json` on
  `SessionEnd clear` and adopts it on the `SessionStart clear` that follows
  ~250 ms later (same cwd, within 30 s).
- Rendering: `⏰ 17:02 "label"` for one timer, `⏰ 3 · next 17:02 "label"` for
  several (soonest first, due first), `HH:MM` inside 24 h, else `Dec 31 23:07`;
  labels truncate to 24 chars with `…`; a wakeup counts as a timer with its
  `reason` as the label. The whole segment is wrapped in a `try/except` — a
  failure costs the segment, never the line.

The store location honours `CLAUDE_TIMERS_STATE_DIR` on both sides (hook and
status line); the test runner sets it so tests never touch `~/.claude/timers/`.

## Extension points

Later tasks should extend `statusline.py` without replacing it:

- **Task 06-02** ✓ — GLM quota polling implemented via `format_glm_subscription_quota()`
- **Task 06-03a** ✓ — diagnostic mode added (`CC_STATUS_DIAGNOSTIC=1`), findings in `fixtures/cost-diagnostics/`
- **Task 06-03b** ✓ — cost engine implemented in `compute_api_cost()` with mock pricing (`pricing.default.json`)
- **Task 06-03c** ✓ — DeepSeek pricing added (`deepseek-v4-pro`, `deepseek-v4-flash`) with `blended_per_million`; tests in `test_deepseek_pricing.py`
- **Task 06-03d** ✓ — Fireworks (`glm-5.1`, `minimax-m2p5`), MiniMax (`minimax-m2.7`), Kimi (`kimi-k2.5`, `kimi-k2-0905-preview`) pricing added; tests in `test_additional_vendor_pricing.py`
- **Task 06-03e** ✓ — review and hardening pass: dedupe / suppression / unknown-pricing / state-file-safety / no-network / no-git-output verified in `test_hardening.py`; cost display contract documented above

- **Per-subagent status line** ✓ — `subagent.py` decorates agent-panel rows with model, effort, context and elapsed time; `statusline.py` gained `effort` / `agent` segments and publishes the session effort for it to inherit. Tests in `test_subagent.py`.
- **Prompt cache freshness** ✓ — both lines report how much prompt-cache life is left (`warm 58m` / `cold 2h15m`, or `idle 12m` where the provider reports no TTL). The main line counts down the harness's own `prompt_cache.expires_at`; agent rows, which get no such field, derive it from transcript mtime plus the TTL recorded in the last `usage`. Shared helpers (`detect_cache_ttl()`, `last_activity_epoch()`, `cache_state()`) live in `statusline.py`; tests in `test_cache_freshness.py`.

The `detect_environment()` / `render_status_line()` split keeps provider detection stable while allowing segment formatters to evolve independently. `subagent.py` reuses `_normalize_model_name()` and `_infer_provider_billing()` rather than duplicating provider logic.
