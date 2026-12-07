# Epic 55 — Track the Claude plan's usage limits across all machines — BRD

Seeded 2026-12-03 by the hyppie-flow WR-13 sitting, on the operator's ruling: *"it's definitely worth to start
tracking limits usage. It should definitely be done in claude-hooks, as I drain the limits from 2-4 different
machines, and all of them have claude-hooks installed."* The seed is
`~/hyppie-flow/hyppie-flow/iterations/pm-seeds/seed-claude-hooks-limits-tracking.txt` (read-only to this repo).

Facts below were checked on h02 against Claude Code 2.1.335 on 2026-12-03 unless marked otherwise.

## 1. Goal

A durable, account-wide record of plan-limit consumption over time, joined with each machine's token usage,
so that the operator and the hyppie-flow loop can answer:

- **Q1.** How fast does the weekly limit drain, and from which machine, model and session type?
- **Q2.** How does each token class weigh against the meter: input, output, cache reads, 5-minute cache writes,
  1-hour cache writes? (hyppie-flow **WR-15**: whether a 1-hour TTL costs more weekly allowance than a 5-minute
  one is undocumented.)
- **Q3.** Does the meter's rate per weighted token vary by hour of day or weekday, i.e. is there a peak window?
  (hyppie-flow **WR-17**.)

## 2. Facts

### 2.1 Given by the seed (verified there)

- The CLI passes the plan meter to the status-line command on every refresh: `rate_limits.five_hour` and
  `rate_limits.seven_day`, each `{used_percentage, resets_at}`. `statusline.py` (`format_claude_rate_limits`)
  shows them and keeps no history. The operator's status line refreshes every 30 s
  (`~/.claude/settings.json` `statusLine.refreshInterval`).
- The meter is account-wide: every machine sees the same percentages, but only its own tokens.
- Transcripts (`~/.claude/projects/<slug>/<uuid>.jsonl`, sub-agents under `<uuid>/subagents/`) record per API
  call `timestamp`, `message.model` and `message.usage`, with `cache_creation.ephemeral_5m_input_tokens` /
  `ephemeral_1h_input_tokens`. One call spans several records; deduplicate by `message.id`.

### 2.2 Found while scoping this epic

- **F1 — The meter has 0.1 % resolution.** The CLI computes `used_percentage` as
  `Math.min(Math.round(utilization*1000)/10, 100)`. About 1000 steps per weekly window.
- **F2 — A session's meter value can be stale.**
  - The value lives in per-process state, updated from the response headers of that process's own API calls
    (`extractQuotaStatusFromHeaders`) and from occasional quota probes.
  - An idle session keeps passing its last value on every refresh for hours, while other machines move the
    account meter. The payload carries no observation time.
- **F3 — But freshness is detectable.** The same payload carries `cost.total_api_duration_ms` and
  `cost.total_cost_usd`. Both grow only when that process completes an API call, sub-agents included (the cost
  tracker is process-wide). If either grew since the session's previous refresh, the meter value is from a
  response at most one refresh old. The payload also carries `version` and `fast_mode`.
- **F4 — Transcripts cover almost all metered tokens.** For six recent sessions, the CLI's own per-model
  totals (the `cost-state` record) matched the deduplicated assistant usage of the main transcript plus its
  `subagents/` exactly, for every Opus and Sonnet class.
  - The gap is small Haiku side calls (titles, summaries, classifiers): 1.6 k–250 k Haiku input tokens a
    session, which is well under 1 % of list-price cost.
  - The `cost-state` record is written once, near session end, without per-call times, so it is not a
    usable time series.
- **F5 — Volume.** On h02 over 7 days: 13 921 distinct API calls (6 865 main, 7 056 sub-agent). Models:
  Sonnet 5.5, Opus 5.5, Haiku 5.5. The transcript root is 1.7 GB. Reading only the lines that contain
  `"assistant"` took 1.0 s for the week.
- **F6 — TTL is confounded with session type on h02.** In those 7 days main sessions wrote cache only at 1 h
  (26.4 M tokens) and sub-agents only at 5 min (32.5 M). Every call had `speed: standard`,
  `inference_geo: global` and a single `iterations` entry. No call used web search or fetch.
- **F7 — List prices** (platform docs, Pricing page, retrieved 2026-12-03), USD per MTok as input / 5m write /
  1h write / cache read / output:
  - Opus 5.5: 4 / 5 / 8 / 0.20 / 20. Fast mode: 8 input and 40 output, cache multipliers on top.
  - Sonnet 5.5: 2 / 2.50 / 4 / 0.10 / 10.
  - Haiku 5.5, prompts ≤ 100 k tokens: 0.10 / 0.125 / 0.20 / 0.01 / 0.50.
  - Haiku 5.5, prompts > 100 k: 0.50 / 0.625 / 1 / 0.05 / 2.50. The tier is per request, by prompt length
    (input + cache read + cache write).
  - Fable 5.2: 8 / 10 / 16 / 0.20 / 40. Fast mode: 16 input and 80 output.
  - `inference_geo: "us"` multiplies every token class by 1.1: input, output, cache writes and cache reads.
    Web search costs $10 per 1000; the docs do not apply the multiplier to it.
- **F8 — Account identity.** `~/.claude.json` `oauthAccount.accountUuid` identifies the account (plan
  "Ultra", tier `default_claude_max_20x` on h02). The file is 220 KB; reading and hashing it costs about 1 ms.
- **F9 — The relay is the shared channel.**
  - Every installed machine already holds `server_url` and `installation_token` in
    `~/.config/claude-tg-relay/config.toml`.
  - The relay (`relay-server/`, FastAPI + SQLite, schema v6) runs on h02 as `relay-server-relay-1`, deployed
    from this checkout with `docker compose up -d --build`. Its image (2026-11-30) is newer than the last
    `relay-server/` commit (2026-11-25), so a deploy ships only this epic's relay change.
  - **The relay serves three people**: 7 installations across 3 distinct bound Telegram users. Reads must be
    scoped to the caller's own user, and a redeploy briefly interrupts everyone's relay.

### 2.3 Reported, not verified

- The operator is on the Ultra plan, which has no 5-hour limit, only the weekly one (operator's statement).
  The 5-hour fields are recorded anyway when present.
- March 2026 press: Anthropic drains 5-hour limits faster on weekdays 05:00–11:00 America/Los_Angeles. Whether
  anything similar applies to the weekly meter is Q3.

## 3. Requirements (from the seed)

- **R1 — Meter samples.** Every machine samples the meter: UTC time, machine id, 5 h % and `resets_at`, 7 d % and
  `resets_at`. Sampling is cheap and does not slow the status line. Unchanged samples are deduplicated.
- **R2 — Token buckets.** Every machine records its token usage in time buckets: by model, by main vs
  sub-agent, and by token class (input, output, cache read, 5 m write, 1 h write).
- **R3 — One store.** All machines' records reach one store the operator can query. Machines can be offline,
  and nothing is lost.
- **R4 — Report.** A report command shows:
  - meter % per weighted token, over time, by machine, by hour of day and by weekday;
  - an estimate of each token class's weight against the meter, with its uncertainty stated.
- **R5 — Privacy.** The store holds counts, ids and times only: no prompt, message or tool content, and no file
  path beyond the project directory's name.
- **R6 — Install.** Install on h02 through the repo's installer. Document the install for the other machines;
  the operator runs it there.

## 4. Decisions

Taken by the orchestrating session under the seed's grant ("design and transport are yours"). Each is locked
as Phase 0 in [state.md](./state.md).

- **D1 — Transport and store: the relay.** It already authenticates every machine and is reachable from all of
  them. Schema v7 adds two tables and two endpoints (architecture §3).
  - Each machine keeps an outbox; pushes are idempotent and retried, so an offline machine loses nothing.
  - A git branch was rejected: it needs push access on every machine and creates commit churn.
- **D2 — Sample in the status line, by session-local change and freshness (F2, F3).**
  - A session writes a sample only when its own meter value changed since its last refresh, or when it made
    an API call since then.
  - A machine-level gate drops repeats of the same value within 5 minutes.
  - A session's first refresh only sets its baseline.
- **D3 — Tokens from transcripts, not hooks (F4).** A background `claude-limits sync` scans transcripts
  incrementally and deduplicates by `message.id`.
  - Hooks were rejected: none sees sub-agent usage and every message.
  - The status line starts `sync` detached at most once every 5 minutes. It can also be run by hand.
- **D4 — Raw counts on the wire, weights in the report.** Buckets carry raw token counts per class plus a
  `variant` (`standard`, `fast`, Haiku `long`, with `-us` for US-only inference).
  - The report applies a dated price table (F7) and fits weights.
  - So a price change, or a better weight estimate, re-weights history without re-collecting it.
- **D5 — Estimates are labelled as estimates.** Every fitted number is printed with a 90 % bootstrap interval
  and the number of intervals behind it. Below a minimum it is printed as "insufficient data", never as a
  bare number. Measured and estimated quantities are listed separately (architecture §7).
- **D6 — A new installer feature, `limits`,** requiring `statusline`. Machines that already have a manifest
  add it with `./install.sh --yes --with limits`. Its default for a fresh interactive install is **install**.
- **D7 — Identity.**
  - `machine` is the hostname, overridable.
  - `account` is the first 12 hex digits of `sha256(accountUuid)`.
    - For tokens, `accountUuid` is read from the account file of the transcript's config dir.
    - For samples, it is read from the account file of the session's config dir.
    - This was the default config dir only until rev 3 (55-08, architecture §2.7).
  - `session_key` is the first 12 hex digits of `sha256(session_id)`, as the statusline's diagnostics already
    do.
  - `project` is the basename of the session's `cwd`. For a worktree under `<repo>/.claude/worktrees/<name>`
    it is the basename of `<repo>`.

## 5. Out of scope (record in opportunities.md)

- Capturing the Haiku side calls (F4) from `cost-state` deltas.
- Usage from claude.ai web, desktop or mobile chat on the same account. It drains the meter and no machine
  sees it; the report estimates it as unattributed drain (architecture §6.4).
- Alerts, budgets and status-line display of drain rates.
- Changing which TTL main sessions or sub-agents request. That is WR-15's experiment, which this epic's data
  informs.
