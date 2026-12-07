# Epic 55 — Opportunities (record, do not build)

Each task appends what it finds, with the field or API that makes the idea possible. Nothing here is in scope
for epic 55.

Found while scoping (2026-12-03):

- **Haiku side calls from `cost-state`.** The `cost-state` record holds per-session, per-model totals that
  include the Haiku side calls the transcript does not show (brd F4). A per-session residual could be pushed as
  a `side` kind, timed at the session's last activity.
- **The SDK `get_usage` control reply.** The 2.1.335 bundle mentions it, alongside a "weighted local usage,
  0-100, from turns that a /loop or a scheduled task started". It may be a closer view of how the CLI weighs
  usage than our list-price prior. Unverified.
- **`rate_limits.spend_limit`** (`used_usd`, `limit_usd`) appears for gateway setups. It could be sampled the
  same way where present.
- **Unifying with epic 28** (the untracked OTLP telemetry draft). Its collector would see every API call,
  including side calls, with exact times. If it ever lands, the scanner could read its corpus instead of
  transcripts.
- **A status-line drain cell:** for example `7d 41% (+3.2/d)`, from the local mirror. It is not wanted now: it
  would make the status line depend on the report.

Found while fixing 55-02:

- **Sessions in this checkout on h02 have no status line.** This repo's `.claude/settings.json` `statusLine`
  points at `/data/sync/work/leangeeks-ai/ai-playground/.claude/statusline/statusline.py`, a workstation path
  that does not exist on h02. Project settings outrank the user's, so sessions started in
  `~/.bin/claude-hooks` show no status line and produce no meter samples. Other projects' sessions are not
  affected. A fix would point it at `$CLAUDE_PROJECT_DIR`, or drop the key; that is outside this epic.

Found in 55-04:

- **A better reference class for per-token weights.** On h02, input tokens are about $0.12 of about $1 230 of
  list cost, because nearly all input is cached. So β_input is weakly identified, and §6.4's "weight relative
  to an input token" has wide or unbounded intervals. Output or cache read would be a better reference. WR-15
  does not depend on this.
- **A heartbeat-aware tail estimate** could remove the sub-1 % bias at the end of an activity burst (55-04
  implementation report).

Found while cutting 55-08 (2026-12-04):

- **Per-session account records, for `/login` switching inside one config dir.** The status line could
  record each session's account as it runs, with a time history so a switch within a session is caught. The
  scanner would then look up each line's `sessionId`. Every transcript line carries one, checked on h02. That
  removes §2.7's remaining scan-time mis-tagging. It is not built because the operator now uses a
  `CLAUDE_CONFIG_DIR` profile instead.
- **`CLAUDE_CODE_OAUTH_TOKEN` profiles** (`claude setup-token`). `.claude.json` still names whichever account
  last ran `/login`, so a token profile would file its samples and tokens under that account.
  - A guard could record `unknown` when the variable is set.
  - A `CLAUDE_LIMITS_ACCOUNT` override in the profile could name the account instead.
  - Nobody uses a token profile today.

Found in 55-08:

- **Two config dirs on the same account sample twice.** The gate key is the account file path (§2.1 step 5),
  so a second dir that is logged in to the same subscription writes its own sample for an equal meter value.
  The extra samples are valid (same meter), only redundant. Keying by account would need a `.claude.json`
  read on every fresh refresh, which the §9 budget rules out.
- **`sampler.json` entries are never pruned.** An entry older than 300 s no longer gates anything. A dead
  account file path stays in the file. It is a few dozen bytes per path, so it was left.
- **Registry entries of deleted config dirs live until the 45-day expiry.** They cost one failed
  `scandir` per scan.
- **The statusline tests `test_ccr_quota` (1) and `test_glm_quota` (2) depend on the hour of day.** They fail
  during "PEAK HOURS" because the line gets a prefix. Seen at about 08:00 local on 2026-12-04, unrelated to
  55-08.
- **Unpinned clock in three statusline tests (not this epic's).** `test_ccr_quota.test_render_claude_lg_line`
  and `test_glm_quota`'s `test_expired_cache_offline_serves_stale` and `test_fresh_cache_renders_credit_quota`
  fail Mon–Fri 06:00–10:00 UTC. In that window `zai_peak_state` prefixes `🔥 PEAK HOURS`. HEAD fails the
  same way (55-08 review).
  - A fix would pin the clock. The glm tests run `statusline.py` in a subprocess, so the clock would have to
    be pinned there too, for example with an env override.
