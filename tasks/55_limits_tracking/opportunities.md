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
