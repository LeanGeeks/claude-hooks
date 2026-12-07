# Task 55 — Track the Claude plan's usage limits across all machines

This is an epic folder: [`55_limits_tracking/`](./55_limits_tracking/). Start with its
[state.md](./55_limits_tracking/state.md). The operator guide is
[`docs/limits-tracking.md`](../docs/limits-tracking.md).

## Report back (for the hyppie-flow seed, 2026-12-03)

**Status:** engineering 55-01..55-05 is committed. The relay is deployed (schema 7), and `limits` is
installed and live on h02. Other machines are 55-07, which the operator runs.

### Where the data lands

1. **On each machine:** `~/.local/state/claude-limits/`.
   - The status line's sampler appends meter samples to `samples.jsonl`, the outbox.
   - `claude-limits sync` scans `~/.claude/projects` (main and `subagents/` transcripts) into 5-minute buckets
     in `local.sqlite`.
   - The status line starts that sync, detached, at most every 5 minutes.
2. **The one store:** the relay on h02, `relay-server-relay-1`, in its SQLite volume.
   - Tables `usage_samples` and `usage_buckets` (schema v7).
   - Written by `POST /v1/usage/batch`, read by `GET /v1/usage/export`.
   - Reads are scoped to the caller's own bound Telegram user, since the relay also serves two other people.
   - Pushes are idempotent and use absolute values. A machine that is offline keeps everything queued
     locally and loses nothing.
3. **For reporting:** `claude-limits pull` mirrors the store into `~/.local/state/claude-limits/mirror.sqlite`
   on whichever machine runs the report.

### The report command

```bash
claude-limits report                      # pulls first, then prints coverage → fits → tables → footer
claude-limits report --json               # stable keys (documented in limits_report.py) — for the loop
claude-limits report --since 14d --tz Europe/Berlin
claude-limits report --from 2026-12-10T00:00Z --to 2026-12-11T00:00Z   # a controlled-experiment window
claude-limits report --meter five_hour    # same analysis on the 5 h meter, where a plan has one
claude-limits report --csv-intervals /tmp/intervals.csv               # raw interval table
claude-limits status                      # this machine: backlog, last push/error, coverage
```

What it answers:

- **Q1 (drain).** Drain per UTC day and per weekly window. Attribution of the drain by machine, model,
  main/sub-agent, entrypoint, project and variant, as list-price shares. Rate by machine.
- **Q2 (WR-15).** NNLS class weights against the meter for input, output, cache read, 5 m write and 1 h write.
  The WR-15 number is the meter cost of one 1 h write token ÷ one 5 m write token (the list value is 1.6).
- **Q3 (WR-17).** Rate by hour of day and weekday, and a peak ratio for weekday 05:00–11:00 America/Los_Angeles
  vs the rest.

### Install on the other machines (the operator runs this; 55-07)

The 6 epic-55 commits (`d6d081c`..`f4730aa`) are on h02's local `main` and are **not pushed**. Push them from h02
first (`git -C ~/.bin/claude-hooks push origin main`), or the other machines' `git pull` will not bring epic 55.


```bash
cd <claude-hooks checkout> && git pull           # must include epic 55
./install.sh --yes --with limits                 # adds the feature; every other feature replays unchanged
claude-limits sync                               # first 8-day backfill + push
claude-limits status                             # expect: relay ok, nothing pending, no error
```

The machine needs the relay config that the `telegram` feature's binding writes
(`~/.config/claude-tg-relay/config.toml`). Without it, data stays queued until the config exists.

The first sample appears once a Claude session on that machine has made an API call after its first status-line
refresh. **Sessions started inside this checkout on h02 have no status line**: the project's `statusLine`
points at a workstation path (see opportunities.md). Sessions in any other directory sample normally.

### Measured vs estimated

**Measured:**

- the account-wide meter at 0.1 % resolution, with observation times accurate to within one refresh for
  `fresh` samples (the session had just completed an API call);
- exact per-call token counts by class, from the API's own `usage` in transcripts, deduplicated by message id.
  The CLI's own per-session totals were checked against them and matched exactly for Opus and Sonnet;
- coverage gaps: meter-blind days, uninstrumented days, accounts and machines.

**Not captured:**

- small Haiku side calls (titles, summaries), well under 1 % of list cost;
- claude.ai web, desktop and mobile chat;
- machines without the feature.

The fits absorb these into α, the unattributed drain in %/h.

**Estimated:** everything that comes from the co-movement of the two:

- the rate (% of the weekly limit per list-$) and the implied weekly limit;
- the class and model weights, and the WR-15 ratio;
- attribution;
- the hour, weekday and peak rates.

How the estimates are made and reported:

- NNLS with an α column.
- **Intervals.** Every number carries a 90 % day-block bootstrap interval and its n, widened to cover where
  inside a 0.1 step the meter moved. Fewer than 3 days, or fewer than 24 intervals with movement, gives
  "insufficient data"; unbounded ratios give "not determined".
- **Assumptions:** that every draining machine is instrumented; list prices (dated 2026-12-03) as the base
  scale; and a meter that is linear in tokens within a window.

**On WR-15 specifically:** on h02 the TTL is fully confounded with session type (main = 1 h, sub-agents =
5 m; brd F6). The report warns when the class columns are collinear and will not print a confident 1 h vs 5 m
number until the data separates them. `docs/limits-tracking.md` describes the controlled `--from/--to` window
that would.

### First live numbers (h02, 2026-12-03 22:41Z)

- Backfill: 1223 buckets, 20 886 messages, 2026-11-25 → now, $1 268 list-equivalent.
- First fresh sample: 7 d meter 60.0 %, window resets 2026-12-08 05:00 UTC. `five_hour` is absent, which
  confirms the Ultra plan has no 5 h limit.
- The report correctly says nothing can be estimated until boundaries are anchored. Expect window-to-date
  within hours, and fits after ≥ 3 days of samples. The fits are biased upward until the other machines
  report.
