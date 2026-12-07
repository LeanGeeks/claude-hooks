# Plan-limits tracking (`claude-limits`)

This records how fast the Claude plan's usage meter drains, from which machine, model and kind of session,
and how each token class weighs against the meter. It answers three questions:

- **Q1.** How fast does the weekly limit drain, and where does the drain come from?
- **Q2.** How does the meter weigh each token class: input, output, cache reads, 5-minute cache writes,
  1-hour cache writes? (hyppie-flow WR-15 asks whether a 1-hour TTL costs more allowance than a 5-minute one.)
- **Q3.** Does the meter's rate per weighted token depend on hour of day or weekday? (WR-17, the "peak window".)

It is the installer feature `limits` (see [installer.md](installer.md)). The design is in
`tasks/55_limits_tracking/` (`brd.md`, `architecture.md`). This page is the operator's view.

## Sections

1. [What is measured and how](#what-is-measured-and-how)
2. [Where the data goes](#where-the-data-goes)
3. [Commands](#commands)
4. [Install on another machine](#install-on-another-machine)
5. [What is sent, and what never is](#what-is-sent-and-what-never-is)
6. [Measured vs estimated](#measured-vs-estimated)
7. [Reading the report](#reading-the-report)
8. [Recipe WR-15: does a 1-hour cache write cost more?](#recipe-wr-15-does-a-1-hour-cache-write-cost-more)
9. [Recipe WR-17: is there a peak window?](#recipe-wr-17-is-there-a-peak-window)
10. [A second subscription](#a-second-subscription)
11. [Troubleshooting](#troubleshooting)

## What is measured and how

Two things are collected on every machine and joined later in the report.

**The meter (the sampler).** Claude Code passes the plan meter to the status-line command on every refresh:
`rate_limits.five_hour` and `rate_limits.seven_day`, each `{used_percentage, resets_at}`. The installed
`statusline.py` imports `limits_sampler.py` (in the same directory) and calls it on each refresh, for Claude
subscription sessions only. The sampler appends a sample to a local outbox when something real happened:

- The meter is account-wide, but a session only learns the value from its own API responses. An idle session
  keeps passing a stale value for hours while other machines move the meter. So a sample is written only when
  the session's own value changed since its last refresh, or when the session made an API call since then
  (`cost.total_api_duration_ms` or `cost.total_cost_usd` grew). The second kind is marked `fresh`: its value
  is at most one refresh old.
- A session's first refresh sets a baseline and writes nothing.
- A gate drops a repeat of the same value within 5 minutes. It keeps one entry per account file, so two
  subscriptions in use at once do not suppress each other (see
  [A second subscription](#a-second-subscription)).
- The meter has 0.1 % resolution, about 1000 steps per weekly window.

The sampler never raises, prints nothing, and does not change the status line's output. It costs a few tenths
of a millisecond per refresh.

At most once every 5 minutes, a refresh also starts `claude-limits sync` detached in the background.

**Token usage (the scanner).** `claude-limits sync` reads Claude Code's transcripts
(`~/.claude/projects/<project>/<session>.jsonl`, and `<session>/subagents/*.jsonl`) incrementally. For every
API call it takes the model and the `usage` block, de-duplicates by `message.id`, and adds the counts to a
5-minute bucket keyed by model, main versus sub-agent, price variant (`standard`, `fast`, Haiku `long`, with
`-us` for US-only inference), project name and entrypoint. Counts per class: input, output, cache read,
5-minute cache write, 1-hour cache write, other cache write, web searches.

- On first sight, a transcript older than 8 days is skipped (`--backfill-days` changes this). That covers the
  current weekly window.
- Transcripts cover almost all metered tokens. What they miss is small Haiku side calls (titles, summaries),
  well under 1 % of list cost.
- Anything that drains the meter and is not in a transcript is not seen: claude.ai chat, and machines without
  this feature. The report estimates that as the unattributed drain, `alpha`.

## Where the data goes

```
status line ──► samples.jsonl (outbox) ─┐
transcripts ──► local.sqlite (buckets) ─┴─ push ─► relay tables ─ pull ─► mirror.sqlite ─► report
```

- **Local state** lives in `~/.local/state/claude-limits/`: `samples.jsonl` (the outbox), `local.sqlite`
  (scanner state and buckets), `mirror.sqlite` (the copy the report reads), `sync.log`, `roots.json` (the
  transcript directories this machine knows, one per config dir), and small gate and lock files. The installer never creates or deletes this directory.
- **Relay tables.** `push` sends samples and changed buckets to the relay with the installation token that the
  `telegram` feature wrote to `~/.config/claude-tg-relay/config.toml` (`server_url`, `installation_token`).
  Pushes are idempotent, so retries and replays are harmless. A machine that is offline loses nothing: the
  data stays queued.
- **Mirror.** `pull` copies back every row of the caller's own Telegram-bound user (all of that user's
  installations, so all of the operator's machines) into `mirror.sqlite`. `report` pulls first unless given
  `--offline`. An installation that is not bound to a user sees only its own rows. Another user's rows never
  appear.
- With no relay config, `push` and `pull` do nothing and the data stays queued; `status` says so. If
  `server_url` is plain `http` to a host other than `localhost`, `127.0.0.1` or `::1`, nothing is sent and
  `status` shows the error `insecure_relay_url`.

## Commands

All commands are subcommands of `claude-limits`. Environment overrides (mainly for tests):
`CLAUDE_LIMITS_STATE_DIR`, `CLAUDE_LIMITS_PROJECTS_DIR`, `CLAUDE_LIMITS_CLAUDE_JSON`,
`CLAUDE_LIMITS_RELAY_CONFIG`, `CLAUDE_LIMITS_MACHINE`, `CLAUDE_LIMITS_CLI`.

### `sync`

```
claude-limits sync [--quiet] [--backfill-days N] [-v]
```

Scan the transcripts, then push. This is what the status line starts. Run it by hand after an install, or to
catch up. `--quiet` prints nothing and always exits 0. `-v` logs summaries, not only errors. Only one sync runs
at a time; a second one exits 0 at once. `scan`, `push` and `pull` run the steps on their own
(`scan` and `sync` take `--backfill-days N`; default 8).

```
$ claude-limits sync -v
scan: 1456 files tracked (829 skipped as older than the backfill), 627 read, 20622 new messages in 1196 buckets, 1.97 s
push: ...
```

### `status`

```
claude-limits status [--json]
```

Shows the machine id, the account hash, the relay host (never the token), the state directory, how many
transcript files are tracked and skipped (one line per transcript directory, with its account hash and file
count), the last scan, messages and buckets seen, the outbox backlog, the
last push result and last error, the mirror cursor and last pull, the age of the newest local sample, and
whether `limits_sampler.py` is installed next to the installed `statusline.py` (in `~/.claude/statusline` or
in the current config dir's own `statusline`). `--json` is the same in machine-readable form; it adds `roots`
(and `roots_warning` when it applies) and keeps every earlier key.

```
machine        h02
account        9355d6858c75
relay          not configured (no relay config at ...); data stays queued
...
newest sample  none
sampler        not installed
```

### `report`

```
claude-limits report [--since WHEN] [--until WHEN] [--account ACCOUNT]
                     [--meter {seven_day,five_hour}] [--interval MIN] [--tz TZ]
                     [--bootstrap N] [--seed SEED] [--json] [--csv-intervals PATH] [--offline]
```

| Option | Default | Meaning |
|---|---|---|
| `--since WHEN`, `--from WHEN` | `28d` | Start. `Nd`, `Nh`, an ISO date or an ISO time. |
| `--until WHEN`, `--to WHEN` | now | End. Same forms. |
| `--account ACCOUNT` | the account with the most samples | The 12-hex account hash. The report lists other accounts it saw. |
| `--meter` | `seven_day` | Or `five_hour`. |
| `--interval MIN` | `60` | Interval grid in minutes, a multiple of 5. |
| `--tz TZ` | `UTC` | Time zone for the hour-of-day and weekday tables. |
| `--bootstrap N` | `500` | Bootstrap replicates. |
| `--seed SEED` | `0` | Bootstrap seed, so the output is reproducible. |
| `--json` | off | One JSON object (`schema` 1, `kind` `claude-limits-report`). hyppie-flow reads this. |
| `--csv-intervals PATH` | none | Also write the interval table (every grid interval, used or not) for outside analysis. |
| `--offline` | off | Do not pull from the relay first. |

Examples:

```
claude-limits report                          # last 28 days, pulls first
claude-limits report --offline --since 7d     # from the local mirror only
claude-limits report --json > report.json     # for hyppie-flow
claude-limits report --from 2026-12-10 --to 2026-12-17 --json   # a controlled window
claude-limits report --tz America/Los_Angeles --since 60d       # hour/weekday tables in Pacific time
```

If the pull fails, the report warns and uses the mirror as it is. A bad option exits 2.

The `--json` keys are documented in the docstring of `.claude/hooks/limits_report.py`. Every estimate is an
object `{status, est, ci90, n_intervals, n_days}`; `est` and `ci90` are null unless `status` is `ok`. The
top-level key `method` states how the meter series and the intervals were built.

## Install on another machine

The relay config must already be there: the `telegram` feature's binding writes
`~/.config/claude-tg-relay/config.toml`. Without it the data stays queued and nothing reaches the relay.

1. `git pull` in the claude-hooks checkout.
2. `./install.sh --yes --with limits`
3. `claude-limits sync`
4. `claude-limits status`

Notes:

- `--yes` replays the machine's recorded manifest; `--with limits` adds this feature to it. A bare
  `./install.sh --yes` only lists `limits` as newly offered and installs nothing new.
- `limits` requires `statusline`. If `statusline` is not installed, the installer installs it too and says
  "Promoted prerequisite".
- Install makes no network call and starts no sync. The first status-line refresh after install starts one;
  step 3 does it now.
- `claude-limits` is symlinked into `~/.local/bin` only if that directory exists and is on `PATH`. If not,
  run `~/.claude/bin/claude-limits` directly.
- After step 4, `status` should show a relay host, a recent scan, and `sampler        installed next to statusline.py`. A newest sample
  appears only after a Claude Code session on a subscription plan has made API calls since the install.
- **Sessions started in this repository's own checkout on h02 have no status line**, because the checkout's
  `.claude/settings.json` points `statusLine` at a workstation-only path that does not exist there. Project
  settings outrank the user's, so those sessions produce no meter samples. Sessions in other projects are not
  affected. The tokens of those sessions are still scanned.

Uninstall: `./install.sh --uninstall limits`. It removes the sampler, the CLI, the symlink and the two modules,
leaves `~/.local/state/claude-limits/`, and says so.

## What is sent, and what never is

Only these fields leave a machine.

- **A sample:** `sample_id`, `observed_at`, `session_key`, `account`, `fresh`, `changed`, the 5-hour and 7-day
  percentage and `resets_at`, and `cc_version`.
- **A bucket:** `bucket_start`, `account`, `model`, `kind`, `variant`, `project`, `entrypoint`, the machine id,
  and the counts (`messages`, `input`, `output`, `cache_read`, `cache_write_5m`, `cache_write_1h`,
  `cache_write_other`, `web_searches`).
- `session_key` and `account` are the first 12 hex digits of a SHA-256 of the session id and the account UUID.
  The account UUID is read from the `.claude.json` of the config dir the transcript or session belongs to.
  `project` is a directory's basename; for a worktree it is the basename of the repository.

The client builds each row field by field and never copies a record. The relay rejects any extra field.

Never stored locally or sent: prompts, message or tool content, tool input or output, any absolute path
(other than the scanner's own file bookkeeping, which stays in `local.sqlite` on the machine), and the
installation token (never printed or logged either).

## Measured vs estimated

**Measured:**

- Meter values at 0.1 % resolution, and the times they were observed (to within one refresh for a `fresh`
  sample).
- Token counts per call, exact, from the API's own `usage` block.
- Coverage gaps: days with tokens but no meter samples, and the reverse.

**Estimated:** everything in the fits and tables: rates, class and model weights, attribution, the peak ratio,
the implied limit. Each is estimated from how the meter and the tokens move together, and depends on three
assumptions:

1. All machines that drain the meter are instrumented. The unattributed drain `alpha` absorbs the rest, but
   it costs precision.
2. The list-price table (dated, with its source URL printed in the report header) is the base scale for
   weighting tokens.
3. The meter is linear in tokens within a window.

The report repeats this in its footer. Every estimate is printed as `value [90 % interval] (n = used intervals
/ UTC days)`. Below 3 days, or fewer than 24 used intervals with a positive meter change, it reads
"insufficient data" and no number is printed. Raw sums (meter change, list dollars) are measurements and may
still print.

How the meter series is built, because it explains the report's caveats:

- **Bounds, not readings.** At time t inside a window, the lower bound is the running maximum of every sample
  observed at or before t. The upper bound is the minimum of the usable `fresh` samples observed at least
  60 s after t (the `LAG`: a fresh value can be one refresh plus one API call old, so it bounds the meter only
  before its observation time minus LAG). A boundary is anchored when the two bounds are within 0.2. An
  anchored boundary's value is interpolated in time between the two samples that set the bounds.
- **Inversions.** The meter is treated as monotone inside a window. A sample below the running maximum is
  counted as an inversion. A fresh sample more than 0.1 below the lower bound is unusable: it is counted,
  left out of the upper bound, and drops nothing else. Machines lag one another, so a 0.1 disagreement is
  normal.
- **Intervals.** A fixed grid (`--interval` minutes, aligned to the UTC epoch). An interval is used only when
  both ends are anchored in the same window and its meter change is at least -0.1. Its tokens are the buckets
  that start inside it, priced at list.
- **Union intervals.** A 0.1 step first seen after an idle gap belongs partly to the last burst of activity
  and partly to the idle hours, and no sample says which. So every analysis runs twice, under two placements
  of the meter between the same two samples: interpolation in time, and interpolation along the fitted
  drain. Point estimates use the time placement. Every reported interval is the union of the two placements'
  bootstrap intervals, and so is the list-price verdict's. In the ground-truth tests either placement alone
  covered the true value on only 2 to 4 of 10 seeds when the machines lag; the union covered it on 8 to 10 of
  10. The cost is intervals about 1.5 to 3 % wider on noise-free synthetic data. `--json` states this under
  `method`.
- **Gates.** The "insufficient data" gate above also governs the hour-of-day and weekday tables and the
  per-day rates. A bin or day row prints `n/a` (with its counts) when its list cost is under $1, when it has
  fewer than 3 used intervals with a positive change, or, for hour and weekday bins, when it covers fewer than
  2 distinct days. A ratio whose interval is unbounded reads "not determined", with no point estimate.
- **Fits.** Non-negative least squares: meter change ≈ sum over groups of beta x list-dollars + alpha x hours,
  with a block bootstrap that resamples UTC days. `alpha` is the unattributed drain in % per hour. List-price
  agreement is tested with simultaneous 90 % intervals across the five token classes (Bonferroni), because
  five separate intervals would call correct list prices "inconsistent" about 41 % of the time.

## Reading the report

The text report prints, in order: the header (range, list-price date, how to read estimates), **coverage**,
**window to date**, **pooled rate**, **drain**, **attribution**, **class weights** with the WR-15 number and
the correlation matrix, **model and machine fits**, **hour of day**, **weekday**, **peak**, and **measured vs
estimated**.

- **Coverage** comes first. Read it before any number: machines and the first and last bucket and sample of
  each, accounts seen (flagged when more than one), the share of boundaries that are anchored, the inversion
  count, excluded models, and meter-blind and uninstrumented days.
- **Window to date** is the day-1 answer: one long interval per meter window from its start (the meter
  assumed to be 0 there) to the latest anchored boundary. It is biased upward while a draining machine is not
  reporting. Its interval comes from the 0.1 quantization of the meter, not from a bootstrap.
- **Pooled rate** is the percent of the limit per list-price dollar, and the implied limit in list dollars
  (100 divided by the rate).
- **Attribution** splits the meter change by machine, model, kind, entrypoint, project and variant. It is
  labelled "estimated by list-price share", with the verdict on whether list prices are consistent with the
  data.
- A model with no entry in the price table is excluded from the fits and listed with its token totals.
  `cache_write_other` (a write without a TTL breakdown) is priced as a 5-minute write and flagged.
- If any pair of token-class columns correlates beyond |0.95|, those classes cannot be separated with the
  data at hand: their weights and the WR-15 ratio carry no number at all, however narrow the bootstrap would
  make them.

## Recipe WR-15: does a 1-hour cache write cost more?

The report's WR-15 number is the meter cost of one 1-hour cache-write token divided by one 5-minute
cache-write token, for the same model. At list prices it is 1.6 (2 x input divided by 1.25 x input). The
report prints the estimate with its interval and the list value beside it.

**The confound (brd F6).** On h02, over the week measured when this was scoped, main sessions wrote cache only
at the 1-hour TTL (26.4 M tokens) and sub-agents wrote only at 5 minutes (32.5 M). So TTL is perfectly tied to
session type. If main sessions and sub-agents drain the meter at different rates for any reason other than
TTL, the data cannot say whether the difference is the TTL or the session type. The class columns
`cache_write_5m` and `cache_write_1h` are then close to proportional, and the report says so:
the correlation matrix shows it, and the WR-15 line reads "not separable" with no number. That is expected on
ordinary data from h02.

**What separates them.** The two write classes have to stop moving together. If main sessions are made to
write at 5 minutes for a controlled stretch, then main-session tokens appear in both classes (1-hour before,
5-minute during) and sub-agent tokens stay in the 5-minute class. The class columns then differ from the
session-type split, and the fit can attribute the meter change to the TTL separately from the session type.
How the stretch is arranged belongs to the experiment, which hyppie-flow runs; this page does not prescribe
it. What the report needs:

1. A controlled window with known start and end (UTC), in which main sessions use 5-minute writes. Several
   UTC days, since the bootstrap resamples whole days and the gate needs at least 3 days and 24 used
   intervals with a positive change. Alternating regimes by day gives the bootstrap more independent draws
   than one long block.
2. Every draining machine instrumented for the whole range, so `alpha` stays small.
3. A report whose range covers both regimes, so that both main-session TTLs are present in one fit:

   ```
   claude-limits report --from <baseline-start> --to <window-end> --json > wr15.json
   ```

   A report over the controlled window alone has no 1-hour main-session writes in it, so it cannot separate
   anything. `--from` and `--to` are aliases of `--since` and `--until`; use whichever reads better.
4. Read `class_weights.wr15` (`est`, `ci90`, `list_value` 1.6) and `collinearity`. If the correlation between
   `cache_write_5m` and `cache_write_1h` is below 0.95 and the interval is bounded, the number is
   interpretable. If the interval contains 1.6, the data does not distinguish this meter from list price. If
   it excludes 1.6, the meter weighs the TTLs differently from list price, by the amount shown.

The result is only as good as the three assumptions above, and a window that is short or has few anchored
boundaries gives "insufficient data" or a wide interval. That is the report being honest, not a fault.

## Recipe WR-17: is there a peak window?

Reported in the press, not verified: drain rates are higher on weekdays 05:00 to 11:00 America/Los_Angeles.
Whether anything like that applies to the weekly meter is what the `peak` fit tests.

- The fit has two columns: list dollars at peak and list dollars off peak. Peak means a weekday, 05:00 to
  11:00 America/Los_Angeles at the interval's start. The report prints `peak / off-peak`, the ratio of the
  two betas, with its interval; 1.0 means no peak effect.
- The hour-of-day and weekday tables show the same thing as raw rates per bin. Use `--tz America/Los_Angeles`
  to read them in Pacific time. Bins under $1 of list cost, or on fewer than 2 days, read `n/a`.
- How long it needs: the gate (3 UTC days and 24 used intervals with a positive change) is a floor below which
  the report refuses to print a number, not the point at which the interval is useful. The peak window is 6
  hours of 5 weekdays, a small slice of each week, and the bootstrap resamples whole days, so the interval
  stays wide until there are many peak days, drawn from several weekly windows. Plan for several weeks, not
  days, and judge it by the interval: when `ci90` excludes 1.0, there is a peak effect; when it is bounded and
  tight around 1.0, there is none to speak of; otherwise it is not yet determined.
- Weekly windows reset at fixed times, and the report only builds intervals inside one window, so a reset
  mid-day removes that day's boundary-crossing intervals; this costs data, not accuracy.

## A second subscription

Use this when you run a second Claude subscription next to the default one. Each subscription keeps its own
`.claude.json`, credentials and `projects/` inside its config dir, so the config dir tells the two accounts
apart. Samples and token buckets are then tagged with each dir's own account hash.

1. **The profile.** Add a profile to `~/.claude/profiles.toml` that sets `CLAUDE_CONFIG_DIR`:

   ```toml
   [profile.claude-b]
   CLAUDE_CONFIG_DIR = "/home/you/.claude-b"
   ```

   Use an absolute path. Profile values are not shell-expanded: `~` and `$HOME` stay literal, and only
   `${name}` references to `[vars]` are resolved. Open a new shell; the profile name becomes a command.

2. **First run.** Start `claude-b` once and `/login` with the second account. This creates
   `/home/you/.claude-b/.claude.json`, which holds the account.

3. **The status line.** Give that dir a `settings.json` with the same `statusLine` entry the installer writes
   for `~/.claude/settings.json`. It can point at the shared install:

   ```json
   {
     "statusLine": {
       "type": "command",
       "command": "python3 /home/you/.claude/statusline/statusline.py",
       "refreshInterval": 30
     }
   }
   ```

   The sampler runs from `~/.claude/statusline` for any config dir, or from a `statusline/` inside the config
   dir itself. The repository copy stays inert.

4. **Check it.** `claude-limits status` should list a `transcripts` line for each dir, with its account hash:

   ```
   transcripts    /home/you/.claude/projects (account 9355d6858c75, 1456 files tracked)
   transcripts    /home/you/.claude-b/projects (account 41c0e7aa2d90, 12 files tracked)
   ```

   The second line appears after the second dir's session has refreshed its status line once, and its file
   count after the next `claude-limits sync`. `sampler  installed next to statusline.py` holds for either
   location.

5. **Reporting.** `claude-limits report --account <id>` reports one subscription at a time. Accounts are never
   pooled, because each has its own meter. The coverage block lists both.

How it works: each session registers its transcript dir and account file in `roots.json` in the state dir
(at most once a day). Every scan covers this process's own dir plus the registered ones, tags each with its
own account, and forgets a file only when its dir was listed and no longer has it, or when no known dir
contains it. An entry not seen for 45 days is dropped.

Limits:

- **Do not share or symlink `projects/` between config dirs.** The same transcripts would then belong to two
  accounts. The scan counts them once, under one of the accounts, and `claude-limits status` prints a warning.
- **`/login` switching inside one config dir** is attributed at scan time: a switch mis-tags only the
  transcript lines not yet scanned when it happened, and sessions left running across the switch. Syncs run
  at most every 5 minutes while a session is active. Use a separate config dir per subscription to avoid it.
- **A profile that uses `CLAUDE_CODE_OAUTH_TOKEN`** is not supported: its `.claude.json` does not describe the
  token's account.
- **A rarely used subscription** seldom reaches the fit thresholds (3 UTC days and 24 used intervals with a
  positive meter change). Expect the coverage block and the window-to-date numbers, and "insufficient data"
  for the fits, until it has been used more.

## Troubleshooting

**The report is empty, or every number says "insufficient data".** Read the coverage block first.

- `mirror <state dir>/mirror.sqlite does not exist (no data)` (with the note "no mirror yet: run
  `claude-limits pull` (or the report without --offline)"): nothing has been pulled. Run `claude-limits pull`, or `report` without
  `--offline`, with a relay config in place.
- "meter samples NONE for seven_day": no sample has been recorded. Check `claude-limits status`: the
  `sampler` line should say installed, and "newest sample" should have an age. A session has to make API calls
  on a Claude subscription plan for a sample to be written. On a plan with no 5-hour limit, the `five_hour`
  fields may be absent; the default meter is `seven_day`.
- Samples exist but "0 used of N" intervals: look at the "dropped" counts. Unanchored means no fresh sample
  bounded the boundary from above (machines idle, or too few sessions making calls). "Outside any observed
  window" means the range has no samples.
- The gate is 3 UTC days and 24 used intervals with a positive meter change. A fresh install needs a few days
  of use before anything prints.

**A "meter blind" day** is a day with tokens but no meter samples: Claude was used but no status line
sampled the meter that day. The tokens of that day are priced, but there is no meter change to match against,
so it contributes nothing to the fits. Common causes: the sampler is not installed on that machine; the
sessions ran in the repository checkout described above, which has no status line; or the sessions were not on
a subscription plan. The mirror image, "uninstrumented", is a day with samples but no tokens: another machine
or claude.ai is draining the meter. `alpha` absorbs it.

**A second account.** Samples and buckets carry an account hash, and the report uses one account only: by
default, the one with the most samples. The coverage block lists every account it saw and flags more than one.
Choose with `--account <hash>`; `claude-limits status` prints this machine's own hash. Mixing accounts would
mix two different meters, which is why they are never pooled. To track a second subscription on purpose, see
[A second subscription](#a-second-subscription).

**A stale outbox.** `claude-limits status` shows "outbox N lines, N bytes pending", the last push result and
the last error. Pending lines that do not shrink mean push is failing.

- "no relay config": the machine has no `~/.config/claude-tg-relay/config.toml`. Bind it through the
  `telegram` feature.
- `insecure_relay_url`: `server_url` is plain `http` to a non-local host. Nothing is sent, on purpose, because
  the bearer token would go in clear. Use `https`.
- An HTTP or network error: the relay is unreachable or rejected the token. Run `claude-limits sync -v` and
  read the message. Queued data is kept, and a later push sends it. The sample outbox is truncated only after
  everything in it has been sent.
- Nothing is lost by waiting. Data is idempotent on the relay, so repeated or replayed pushes cannot double
  count.

**`sampler        not installed` in `status`.** `limits_sampler.py` is not next to the installed `statusline.py`.
Re-run `./install.sh --yes --with limits`. The copy in the repository is deliberately inert; it is active only
in `~/.claude/statusline/` or, with `CLAUDE_CONFIG_DIR` set, `$CLAUDE_CONFIG_DIR/statusline/`, or when
`CLAUDE_LIMITS_STATE_DIR` is set.

**`claude-limits: command not found`.** `~/.local/bin` was missing or not on `PATH` at install time. Run
`~/.claude/bin/claude-limits`, or fix `PATH` and re-run the install.

**The status line looks different.** It should not: the sampler adds no output and its errors are swallowed.
If it does, uninstall `limits` (`./install.sh --uninstall limits`) and report it.
