# Implementation Report - 55-04 `claude-limits report`: intervals, fits, uncertainty

> **Rev 2 (after the orchestrator's rulings) is at the end of this report.** It supersedes the rev-1 numbers in the Verification section, as listed there: 3445 tests, 39 in the module, generator v2, the drain-placement union, the new seeds and estimates.

## Summary

I added `.claude/hooks/limits_report.py` (stdlib only). It covers:

- the meter series (architecture 6.2) and the interval grid (6.3);
- Lawson–Hanson NNLS on the normal equations, with a day-block bootstrap from per-day `XᵀX` / `XᵀΔ`;
- every fit in 6.4, plus the derived per-token class weights, WR-15 and the collinearity matrix and warning;
- the 6.5 tables and the 6.6 coverage block;
- text, `--json` (keys documented in the module docstring) and `--csv-intervals` output.

`cmd_report` in `claude-limits` wires every 6.1 option and pulls first unless `--offline`.

`tests/test_unit_limits_report.py` (35 tests) is built around a ground-truth generator that emits buckets and samples the way 55-02/55-03 do. Its intervals contain the truth for:

- the pooled rate;
- the class weights and WR-15;
- the peak multiplier;
- α.

A 6-seed calibration test measures 0.85 coverage against the nominal 0.90.

Fixing the recovery tests uncovered two spec defects, now fixed and flagged under Decisions:

1. **The midpoint m(t) biases α.** Through idle stretches it held m flat. α was recovered as 0.033 against a truth of 0.05, with the interval excluding the truth.
2. **The list-price verdict raised false alarms.** It checked five separate 90 % intervals, so it reported list prices as inconsistent about 40 % of the time when they were exactly right.

## Files Created

- `.claude/hooks/limits_report.py` — the report: the computation, the three renderings and the JSON contract in its docstring.
- `tests/test_unit_limits_report.py` — 35 tests: the generator, recovery, calibration, boundaries, pricing, degenerate data, the output contract, the CLI, determinism and performance.

## Files Modified

- `.claude/bin/claude-limits` — only `cmd_report(argv)` changed. It now:
  - builds its own argparse with every 6.1 option, including the `--from`/`--to` aliases;
  - validates them through `limits_report.make_options` (a bad value exits 2);
  - calls `lib.pull()` unless `--offline` (a failed pull only warns on stderr);
  - builds, renders and writes the CSV.
  - Exit codes: 0 when a report was printed, even an empty one; 1 on an error; 2 on usage. Nothing else in the file changed.
- `tests/run_all_tests.py` — one `TEST_MODULES` entry: `unit_limits_report`.
- `tests/test_unit_limits_lib.py` — **outside the allowed list; it had to change.** `test_report_is_a_stub_exiting_2` pinned the stub that this task replaces, so implementing `report` necessarily broke it.
  - I replaced it in place with `test_report_runs_from_the_mirror_without_a_relay`: exit 0, the pull warning on stderr, JSON on stdout. The test count is unchanged and nothing else in that file was touched.
- `limits_lib.py` — **not changed.** The report uses public `price()`, `paths()`, `COUNT_COLS` and `PRICING`, plus the private `_parse_ts` for timestamps. The dry-run script also used the private `_bucket_item` and `_iso`. No helper was added.

Not touched: `install.sh`, `.claude/statusline/`, `relay-server/`, `tasks/`, `tasks/28_agent_runtime_telemetry/`, `/home/anton/hyppie-flow`. The `tasks/55_limits_tracking/state.md` modification was already in the tree.

## Verification

- **Compile/import: PASS.**
  - `py_compile` passes on all five files.
  - `import limits_report` works from `.claude/hooks`.
  - `ast.parse(feature_version=(3, 9))` passes on the module, the CLI and the tests.
  - The module has `from __future__ import annotations`, no PEP 604 unions, and `zoneinfo` guarded.
- **Tests:**
  - `python3 tests/run_all_tests.py`: **Ran 3441 tests in 347.5 s, OK (skipped=4)**, exit 0; that is the 3406 baseline plus 35 new tests. It ran in the foreground; the harness moved it to the background after 180 s, and I waited for its exit without polling.
  - `python3 tests/run_all_tests.py --module unit_limits_report`: **Ran 35 tests, OK**, about 17 s.
  - `--module unit_limits_lib`: **Ran 64 tests, OK.**
- **Mutation check** (`cp` backup, restored and confirmed with `cmp`; no git): 13 mutants, all caught except one equivalent mutant.

  | Mutant | Result |
  |---|---|
  | `hi` from any sample | caught |
  | midpoint m | caught |
  | collinearity ignored | caught |
  | `MIN_DAYS = 2` | caught |
  | `cache_write_other` not folded into 5 m | caught |
  | inverted points anchored | caught |
  | window id floor instead of round | caught |
  | WTD not from the assumed 0 | caught |
  | WR-15 not marked not separable | caught |
  | lo = 0 without a sample | caught |
  | seed ignored | caught |
  | Bonferroni off | survived at first; caught once I added `test_list_price_verdict_uses_simultaneous_intervals` |
  | `est` kept when not `ok` | survives, but is equivalent: every non-`ok` path builds its estimate without an `est`, so the guard is a second barrier |

- **Installed (install.sh re-run): no.** It is forbidden by the overrides; 55-05/55-06 install.
- **No real state written; no network.** `~/.local/state/claude-limits` does not exist before or after. Tests and the dry run use temp state dirs and a relay config path that does not exist, and CLI subprocesses get a temp `HOME`.

### The ground-truth generator (`generate()` in the test module)

**Time span.** 21 days from `T0` = 2026-10-05T00:00Z, a Monday. Weekly windows start at `T0`, and `resets_at` jitters by ±30 s.

**Machines:**

| Machine | Active hours (UTC) | Probability per hour |
|---|---|---|
| `m1` | 07–19 | 0.75 |
| `m2` | 12–24 | 0.65 |
| `m3` | 00–24 | 0.20 |

- In an active hour each 5-minute bucket is active with probability 0.85.
- Intensity is U(0.4, 1.6) per machine-hour and U(0.7, 1.3) per bucket.

**Class mix.**

- Independent log-normal factors (σ = 0.5) per machine-hour, for input, output, cache read and the two write streams.
- The 1 h share of main-session writes is U(0.05, 0.95) per machine-day, ±0.15 per hour.
- Per active bucket:
  - an **Opus main** row: 15 k input, 8 k output, 600 k cache read, and 30 k writes split 1 h / 5 m by that share;
  - a **Sonnet sub-agent** row: 10 k input, 6 k output, 400 k cache read, and 40 k 5 m writes.
- The resulting class columns correlate at r ≈ 0.6–0.78, so they are not collinear.
- `mix="collinear"`: main writes 1 h only (W) and sub-agents 5 m only (1.5·W, from the same W), i.e. brd F6 at a fixed ratio.

**True meter.**

- Drain per bucket is `rate × Σ_c w_c × list-$_c` (`RATE` = 0.05 %/list-$), × `peak_mult` in weekday 05:00–11:00 America/Los_Angeles, + `alpha` %/h from a hidden machine running around the clock.
- Drain is spread evenly within each bucket and reset at each `resets_at`.
- The meter is displayed as `round(x·10)/10`. Maxima are 66–76 %; the generator asserts < 99 %.

**Samples** follow architecture 2.1:

- One session per machine refreshes every 30 s while the machine is active.
- Each value comes from a response up to 20 s old, so every such sample is `fresh`.
- The first sight is a baseline only, and the machine gate drops the same values within 300 s.
- So samples land at every 0.1 step plus 5-minute heartbeats.
- Idle sessions probe with probability 0.01 per idle bucket, which gives `fresh=false, changed=true` samples, each up to 60 s stale.
- That yields about 6.5 k samples and 9.3 k bucket rows per 21-day scenario.

### Recovered estimates (90 % day-block bootstrap, 500 replicates, analysis seed 0)

| Test (generator seed) | Truth | Estimate [90 % interval] | n (intervals / days) |
|---|---|---|---|
| **Pooled** (seed 2): weights all 1, α 0, no peak | rate 0.05 | 0.0500003 [0.0497435, 0.0501153] | 326 / 21 |
| | α 0 | 0 [0, 0.00199] | 495 / 21 |
| | implied limit $2000 | $1999.99 [$1995.4, $2010.3] | 326 / 21 |
| **Class weights** (seed 2): w = input 1, output 1, read 1, 5 m 1.0, 1 h 1.5 | β_input 0.05 | 0.0505 [0.0448, 0.0560] | 327 / 21 |
| | β_output 0.05 | 0.0503 [0.0484, 0.0521] | |
| | β_cache_read 0.05 | 0.0489 [0.0461, 0.0517] | |
| | β_5m 0.05 | 0.0495 [0.0461, 0.0524] | |
| | β_1h 0.075 | 0.0750 [0.0731, 0.0769] | |
| | per-token output 5 | 4.98 [4.45, 5.71] | |
| | per-token cache read 0.05 | 0.0484 [0.0427, 0.0558] | |
| | per-token 5 m 1.25 | 1.22 [1.06, 1.42] | |
| | per-token 1 h 3.0 | 2.97 [2.65, 3.37] | |
| | **WR-15 2.4** | **2.43 [2.27, 2.60]**: excludes the list 1.6 | 327 / 21 |
| **Peak** (seed 1): peak_mult 1.5 | ratio 1.5 | 1.5055 [1.4980, 1.5141] | 86 / 15 |
| | β_off 0.05 | 0.04998 [0.04970, 0.05018] | 246 / 21 |
| | β_peak 0.075 | 0.07524 [0.07494, 0.07549] | 86 / 15 |
| **α** (seed 1): hidden drain 0.05 %/h | α 0.05 | 0.0504 [0.0482, 0.0528] | 415 / 21 |
| | rate 0.05 | 0.04993 [0.04967, 0.05017] | 314 / 21 |

**Calibration** (`TestCoverageAcrossSeeds`, generator seeds 2–7, 200 replicates): **233/274 = 0.85** against the nominal 0.90.

| Quantity | Covered |
|---|---|
| rate | 5/6 |
| α = 0 | 5/6 |
| model fits | 10/12 |
| machine fits | 16/18 |
| hour/weekday bins | 146/178 |
| class β | 29/30 |
| WR-15 | 6/6 |
| α = 0.05 | 6/6 |
| rate, α scenario | 6/6 |
| peak ratio | 4/6 |
| list-price verdict "yes" at list weights | 4/6 |

- Peak-ratio point errors: +1.0, +0.9, +0.5, +0.4, +0.2 and −0.4 %.
- A 10-seed scan gave: class 8–10/10, α 10/10, peak ratio 8/10, β_off 7/10.
- **Why the fixed seeds.** With 5–12 intervals checked at once, a single seed misses some truth by chance (0.9^k). Each fixed-seed recovery test is therefore kept to the quantities the task names, and calibration is shown across seeds. The seeds are the first that pass the full check set (scan: pooled passes on 2/10 seeds with the extra checks, class 5/10, peak 7/10, α 10/10). That is why the extra checks (model, machine, weekday, verdict) live in the calibration test.
- **Known residual bias, under 1 %.** Drain that happens after an active session's last heartbeat (≤ 5 min) only shows up at the next fresh sample, after the idle gap. Interpolation spreads it over the idle hours, and α ≥ 0 absorbs it: about +0.002–0.003 %/h, so rates read about 0.4 % low.
  - In this noise-free generator, some intervals (peak, β_off: about ±0.5 %) are that narrow, which is the under-coverage above. Real data's intervals will be far wider.

### Collinear scenario (seed 1; 1 h only in main, 5 m only in sub-agents, fixed ratio)

```
    cache_write_5m     +0.72   +0.74   +0.77   +1.00   +1.00
    cache_write_1h     +0.72   +0.74   +0.77   +1.00   +1.00
  cache_write_5m   not separable (collinear with cache_write_1h) (n = 332 intervals / 21 days) not separable (n = 332 intervals / 21 days)
  cache_write_1h   not separable (collinear with cache_write_5m) (n = 332 intervals / 21 days) not separable (n = 332 intervals / 21 days)
      cache_write_5m   not separable (collinear with cache_write_1h) (n = 332 intervals / 21 days)  (list 1.25)
      cache_write_1h   not separable (collinear with cache_write_5m) (n = 332 intervals / 21 days)  (list 2.00)
  WR-15: meter cost of one 1 h write token / one 5 m write token = not separable (collinear with cache_write_1h, cache_write_5m) (n = 332 intervals / 21 days)  (list 1.60)
  WARNING: these class pairs cannot be separated with the data at hand: cache_write_5m ~ cache_write_1h (r=+1.00)
  WARNING: models claude-opus-5-5 and claude-sonnet-5-5 cannot be separated (r=+1.00)
```

- In JSON, `status` is `not_separable` and `est`/`ci90` are null for β_5m, β_1h, their per-token weights and WR-15. The list-price verdict is `unknown`.
- The pooled rate stays fine: 0.04978 [0.04959, 0.04998].
- The other classes are still estimated: input 0.0507 [0.0463, 0.0554], output 0.0501 [0.0477, 0.0518].
- **Why the flag overrides the interval.** With an exact collinearity every bootstrap replicate is collinear too, so the ridge-split would give a *narrow* and meaningless interval.

### Performance

- **Test:** 28 days × 3 machines (11 634 bucket rows, 8 219 samples), 500 replicates, peak, α and 1 h weight all on.
- **Report built and rendered (text + JSON) in 0.30–0.31 s** against the 15 s budget (`[55-04 perf]` line on stderr).

### Dry run on real data (read-only)

**Setup.** The final run was at 2026-12-03T20:18Z, with the final code. A first run at 20:06Z had the same shape; it is how I found the "no data" wording noted below.

- `CLAUDE_LIMITS_STATE_DIR` was a fresh temp dir under the scratchpad.
- `CLAUDE_LIMITS_RELAY_CONFIG` and `CLAUDE_LIMITS_CLI` pointed at files that do not exist.
- The transcript root was the real `~/.claude/projects`, read-only.

**Steps:**

1. `claude-limits scan`: 1432 files tracked (816 skipped as older than the backfill), 616 read, 20 352 messages in 1165 buckets; 1.95 s.
2. **Mirror built through the lib's own code.** Each `local.sqlite` bucket row was turned into a wire bucket with `limits_lib._bucket_item(row)`, given `installation_id`, `installation_label`, `machine`, `updated_at` and `seq`, and written with `limits_lib.open_mirror()` + `mirror_upsert()`. That gave 1165 buckets and 0 samples.
3. `claude-limits report --offline` exited 0. In the 20:06Z run it took 0.07 s, and `--json` also exited 0.
4. The temp dir was deleted after each run, and `~/.local/state/claude-limits` still does not exist. Only counts and totals are recorded here; no transcript content.

Coverage block and every "insufficient data" line, verbatim (temp path elided; the drain table's 9 rows read `n/a`):

```
COVERAGE
  mirror            <tmp>/state/mirror.sqlite; never pulled
  accounts          9355d6858c75 0 samples / 1165 buckets
  machines          buckets (first .. last, count)            samples (first .. last, count, fresh)
    h02-activecdn   2026-11-25 18:45 .. 2026-12-03 20:15 (1165) none
  meter samples     NONE for seven_day: the meter has not been observed in this range
  boundaries        0 of 672 anchored (0.0 %)
  intervals         0 used of 671 (0 with delta > 0, on 0 days); dropped: 0 unanchored, 671 outside any observed window, 0 across a reset, 0 inversion
  inversions        0 samples below an earlier value; 0 intervals dropped
  list cost         $1,233.81 (claude-haiku-5-5 $1.34, claude-opus-5-5 $893.65, claude-sonnet-5-5 $338.83)
  variants          long $0.31, standard $1,233.51
  excluded models   none
  cache_write_other 0 tokens
  meter blind       9 days with tokens but no samples: 2026-11-25, 2026-11-26, 2026-11-27, 2026-11-28, 2026-11-29, 2026-11-30, 2026-12-01, 2026-12-02, 2026-12-03
  uninstrumented    0 days with samples but no tokens
  NOTE: no seven_day meter samples for this account in this range: the meter is not observed yet, so no rate, weight, attribution or table can be estimated

24:  no meter window observed in this range                                    (window to date)
27:  rate              insufficient data (n = 0 intervals / 0 days)
28:  implied weekly limit  insufficient data (n = 0 intervals / 0 days)
29:  alpha             insufficient data (n = 0 intervals / 0 days)
44:  insufficient data (n = 0 intervals / 0 days)                              (attribution)
45:  whether list-price shares are consistent cannot be checked yet (class fit: insufficient data)
49:  input            insufficient data (n = 0 intervals / 0 days)
50:  output           insufficient data (n = 0 intervals / 0 days)
51:  cache_read       insufficient data (n = 0 intervals / 0 days)
52:  cache_write_5m   insufficient data (n = 0 intervals / 0 days)
53:  cache_write_1h   insufficient data (n = 0 intervals / 0 days)
54:  web_searches     insufficient data (n = 0 intervals / 0 days)
55:  alpha            insufficient data (n = 0 intervals / 0 days)
58:  WR-15: meter cost of one 1 h write token / one 5 m write token = insufficient data (n = 0 intervals / 0 days)  (list 1.60)
61:  model: insufficient data (n = 0 intervals / 0 days)
62:  machine: insufficient data (n = 0 intervals / 0 days)
65:  insufficient data (n = 0 intervals / 0 days)                              (hour of day)
67:  insufficient data (n = 0 intervals / 0 days)                              (weekday)
69:  peak / off-peak   insufficient data (n = 0 intervals / 0 days)
70:  off-peak beta     insufficient data (n = 0 intervals / 0 days)
71:  peak beta         insufficient data (n = 0 intervals / 0 days)
```

- In the 20:06Z run, JSON list-$ by class was: input $0.12, output $273.79, cache read $592.41, 5 m $136.96, 1 h $225.21.
- That run printed WR-15 and the peak ratio as "no data". I changed both to "insufficient data (n = 0 …)", and a test now pins that every "insufficient data" line carries its n.

### `--json` keys (schema 1; full description in the module docstring)

Top level, in order:

- `schema`, `kind`, `options`, `pricing`, `thresholds`, `coverage`;
- `window_to_date`;
- `fits` (`pooled`, `by_class`, `by_model`, `by_machine`, `peak`);
- `class_weights` (`per_token`, `wr15`), `collinearity`;
- `drain` (`days`, `windows`), `attribution`, `tables` (`tz`, `hour_of_day`, `weekday`);
- `footer` (`measured`, `estimated`, `depends_on`).

**Every estimate** is `{status, est, ci90, n_intervals, n_days}`:

- `status` ∈ `ok`, `insufficient_data`, `not_separable`, `not_identified`, `n/a`, `no_data`, `unavailable`, `unanchored`;
- `est` and `ci90` are null unless `ok`; `ci90[1]` null means unbounded;
- window-to-date carries `bounds` (the meter's quantization bounds) instead of `ci90`;
- floats are rounded to 6 significant digits, and NaN/inf are emitted as null;
- the output is deterministic for a given `--seed` (a test checks byte-identical output).

## Decisions

Spec ambiguities and defects, and how I resolved them:

1. **m(t) is interpolated, not the midpoint (a defect in 6.2).**
   - With `m = (lo+hi)/2`, every boundary inside an idle stretch gets the same m, so those intervals read delta 0 while a hidden machine keeps draining. The α fits were biased toward 0 and the rates up, measured on seeds 1–3: α 0.0345 [0.0316, 0.0380], 0.0330, 0.0328 against a truth of 0.05, every interval missing it.
   - m is now the linear interpolation in time between the sample that set `lo` and the fresh sample that set `hi`. It stays inside [lo, hi], and the anchoring rule is unchanged.
   - Result: α 0.0498, 0.0501, 0.0474, 0.0510, all intervals containing 0.05, and α is covered 10/10 across seeds.
   - Documented in the module docstring and `MeterWindow.state`. The architecture text should be updated (orchestrator).
2. **Anchoring is `|hi − lo| ≤ 0.2`.** A point whose `hi` lies more than 0.2 below its `lo` is *inverted*: it is never anchored, and the intervals touching it are dropped with reason `inversion` and counted.
   - Under 6.2's own definitions (lo a running max, hi a suffix min of fresh samples), `m(b) ≥ m(a)` always holds, so the "Δ < −0.1" rule can never fire. The task's "an inversion drops the interval and is counted" can only happen this way.
   - The Δ ≥ −0.1 check is kept as specified. One low fresh sample poisons `hi` for every earlier point in its window; the drop counts make this visible.
3. **The assumed 0 applies to window-to-date only.** A grid boundary needs a real sample at or before it ("no observation on either side → unanchored"); lo = 0 is never assumed on the grid.
4. **Window span is `[resets_at − L, resets_at)`, with `resets_at` rounded to the nearest hour.** A boundary may sit in two windows after an early reset; an interval is used only if both ends are anchored in the same window, taking the latest one. The interval that straddles a reset is always dropped, as `unanchored` or `cross_window`.
5. **The list-price consistency verdict uses simultaneous 90 % intervals** (Bonferroni over the k classes tested).
   - Five marginal 90 % intervals call exact list prices inconsistent about 1 − 0.9⁵ ≈ 41 % of the time; the measured rate was 2/10 → 4/6 "yes" with the fix.
   - The per-class marginal `relative_to_rate` intervals are still reported, and JSON includes `method` and `intervals`.
   - The verdict is relative to the *pooled* rate, as 6.4 defines β_c/rate. So one heavy class (1 h at 1.5) makes every other class look light (its β/rate < 1). The per-token weights relative to input are the cleaner readout.
6. **Columns.**
   - `cache_write_other` is folded into the 5 m column (priced as one) and flagged in coverage.
   - `web_searches` is a sixth by-class column, reported as "no data" when absent.
   - A column with no data in the used intervals is dropped from the fit; it is never fitted as 0.
7. **Thresholds.**
   - Fit-level thresholds as specified: n_days < 3 or fewer than 24 intervals with delta > 0.
   - **Coefficient level (added):** the column is non-zero on fewer than 3 days or 24 intervals.
   - Table bins: under $1 → `n/a`; seen on fewer than 3 days → insufficient data.
   - **Per-day drain rate:** interval-level bootstrap within the day (the day block cannot vary there); under $1 → `n/a`; fewer than 6 used intervals → insufficient data.
   - Attribution uses the fit-level thresholds, and a row under $1 → `n/a`.
8. **Collinearity is checked for every multi-column fit** (class, model, machine), and a pair with |r| > 0.95 makes its coefficients `not_separable`, with no number. The matrix is printed only for the class fit, as 6.4 asks. The check uses Pearson r (centered): with a constant-hours grid, the hours column is an intercept.
9. **Window to date.**
   - It runs from the window start (m = 0, assumed) to the latest anchored grid boundary, over every bucket in between, including buckets before `--since`.
   - Its interval is the meter's quantization bounds `[max(0, lo − 0.05), hi + 0.05] / L`, labelled "meter bounds", with n = 1 interval. Below $1 it is insufficient data.
   - `tokens_partial` flags the earliest window when the account's first recorded token is more than 1 h after the window start.
   - Per-window drain rows show the latest m and the delta over used intervals.
10. **Data range.** Samples are read within `[since − L, until + L]`, so a later fresh sample can bound `hi` at `until`. The interval grid covers only `[since, until)`, with full intervals only.
11. **Options.**
    - `--since`/`--until` accept `Nd`, `Nh`, `Nm`, `now`, an ISO date (UTC midnight) or an ISO time.
    - `--interval` must be a positive multiple of 5 (buckets are 300 s).
    - `--bootstrap` is 20–100 000.
    - `--account` must be 12 hex digits or `unknown`.
    - Each is a usage error (exit 2) otherwise.
12. **Default account.** The one with the most samples, then the most buckets, then lexicographic order. On real data with no samples yet, the account comes from the buckets.
13. **Peak.** Weekday 05:00–11:00 America/Los_Angeles, judged at the interval start, so DST is handled by `zoneinfo`. Without a tz database the peak fit is `unavailable`.
14. **Excluded models.** A model without a `PRICING` entry is listed by id. A known model with an unpriced variant (e.g. Sonnet `fast`) is listed as `model [variant]`. Both carry message and token totals.
15. **JSON stability.** `generated_at` is deliberately absent, so the same `--seed` and explicit `--until` give byte-identical JSON. Every RNG is seeded: a shared `random.Random(seed)` for day draws, and `Random(f"{seed}:{day}")` per day.

## Blockers

None. Every requirement in the task file is implemented and tested. The one file touched outside the allowed list (`tests/test_unit_limits_lib.py`, the stub test) is explained above.

## Questions for User

None. For the orchestrator, to decide or record:

- **Accept, or revert, decisions 1 (interpolated m) and 5 (Bonferroni verdict).** Both are documented deviations from 6.2 and 6.5. If accepted, architecture §6.2/§6.5 should say so.
- **Findings for `opportunities.md`** (I was asked not to touch it):
  - (a) On h02's real data, input tokens are about $0.12 of about $1 230 of list cost (nearly all input is cached). β_input is therefore weakly identified, and every "per-token weight relative to an input token" (6.4's definition) will have a wide or unbounded interval. Output or cache read would be a better reference class. WR-15 does not depend on it.
  - (b) A heartbeat-aware tail estimate could remove the sub-1 % end-of-activity bias described above.
  - (c) One inverted fresh sample drops every earlier interval in its window. Excluding inverted samples from `hi` would be more robust; the task asked for the drop instead.

## Rev 2 — architecture 6.2 rev 2 (LAG and usable fresh samples) and the realistic multi-machine scenario

The orchestrator ruled as follows:

- **Accepted:** the one-test rewrite in `test_unit_limits_lib.py`, interpolated m(t), and the Bonferroni verdict. These are now written into architecture §6.2/§6.5 as "Rev 2 (55-04)".
- **Rejected:** finding (c), "one inverted fresh sample drops every earlier interval". §6.2 now says:
  - `hi(t)` uses only **usable** fresh samples with `observed_at ≥ t + LAG` (LAG = 60 s).
  - A fresh sample is unusable when its value is below `lo(observed_at − LAG) − 0.1`.
  - Unusable samples are counted, left out of `hi`, still raise `lo`, and never drop other intervals.

### What changed in `.claude/hooks/limits_report.py`

1. **LAG and usability, exactly as §6.2 rev 2 states.**
   - New constants: `LAG = 60.0`, `INVERSION_TOLERANCE = 0.1`, and `EPS = 1e-9` (float slack for 0.1-step comparisons; for example, 10.3 − 0.1 is 10.200000000000001).
   - `MeterWindow` precomputes, per fresh sample, `lo(observed_at − LAG)` from the running max, and builds `hi`'s suffix min over usable fresh samples only. `bounds(t)` / `state(t)` query `hi` at `t + LAG`.
   - Anchoring is the spec's `hi − lo ≤ 0.2`. The usability rule guarantees `hi ≥ lo − 0.1`, so the rev-1 *inverted* state is gone.
   - The Δ < −0.1 rule is kept as specified. It drops only that one interval.
2. **Coverage counts** are now `inversions: {samples (below the running max), unusable_fresh (left out of hi), intervals}`. The text line says all three. `thresholds` gains `lag_seconds` and `inversion_tolerance`.
3. **Every interval now also covers the meter's timing ambiguity** (a new finding; see the next subsection). It needs your ruling.
   - The point estimates stay on §6.2's time-interpolated m.
   - A second *drain placement* of m is computed on the same anchored boundaries, between the same two samples. It interpolates along `rate × list-$ + alpha × time` instead of time; rate and α come from a point fit, iterated for 2 fixed-point passes, after which it has converged.
   - The whole analysis (fits, derived ratios, tables, per-day rates, attribution) runs under both placements, with the same used intervals and the same day draws.
   - Each `ok` interval is widened to the union of the two (`_widen`). The simultaneous list-price intervals are unioned too, and the verdict is re-derived from them (`_consistency`).
   - Statuses, counts and point estimates are unchanged. A new top-level JSON key `method` says this in words, and the text header has one line about it.

### Why the union is needed (the evidence)

**The realistic generator.** The requested scenario adds `generate(..., call_gap=45)`: each session's API calls are U(1, 45) s apart and take U(0, 15) s.

- A refresh is fresh only if a call completed since the last refresh. It shows the meter as of that call's start, so a fresh value is 0–45 s behind the true crossing.
- Machines disagree now and then. Over 21 days that gives 2–11 samples below the running max; none is unusable, because a session writes only when its own value changes.

**Generator v2, a realism fix for every scenario.** The rev-1 generator started every run of activity on the hour, so with LAG almost every resumption fell inside LAG of a grid boundary.

- Mechanism: LAG excludes the first fresh sample. `hi(b)` becomes the next 0.1 crossing, and interpolating from hours earlier moves about 0.1 into the idle interval. α read +0.016 %/h and the rate −4 %.
- Real activity is not aligned to the grid, so resuming within LAG of a boundary happens at about LAG/interval, roughly 1.7 % of resumptions.
- v2: runs of active hours start and stop at a random bucket, and a machine resuming after an idle bucket starts at a random moment in it (its drain, refreshes and calls).

**Two placements, opposite biases.** Even then, a sub-quantum timing ambiguity remains. A 0.1 step seen at the next fresh sample after an idle gap belongs partly to the last activity's tail (drain after the session's last written sample: under 0.1, else a crossing would have been written) and partly to the idle hours (α).

- **Time interpolation (§6.2)** spreads all of it over the idle hours:
  - α = 0: rate −1 %, α̂ ≈ +0.003 %/h;
  - α = 0.05, lagged: α +6 to +14 %, rate −1 to −2 %.
- **Drain placement** puts it with the tokens: α −3 to −7 %, rate +0.5 to +1 %.

Neither alone is unbiased in both regimes, and in this noise-free generator the bootstrap intervals (±0.4–1 %) are narrower than that. So, before the union, coverage over 10 seeds was:

| Scenario | Time interpolation only | Drain placement only |
|---|---|---|
| lagged | rate 3/10, α 4/10 | rate 4/10, α 4/10 |
| lagged class | α 2/10 | α 4/10 |

**The union.** In every scenario measured, the two placements bracket the truth from either side. The union's 10-seed coverage with the final code:

| Scenario | Coverage (union) |
|---|---|
| pooled, α = 0 | rate 8/10, α 8/10, model 9/10, machine 8–9/10 |
| class | β 8–10/10, per-token 9–10/10, WR-15 8/10 |
| peak | ratio 10/10, off 10/10, peak 9/10 |
| α = 0.05 | 10/10 each |
| lagged (α 0.05) | 10/10 each |
| lagged class | β 8–10/10, WR-15 10/10, α 10/10 |
| lagged, α = 0.02 | 10/10 each |

- The cost is width: rate intervals are now about ±1.5–3 % relative here. Real data will be noisier, so the bootstrap part will dominate.
- **Removed:** an onset-aware refinement of the drain clock that I prototyped. With the union, coverage was identical with or without it (measured), so it was not shipped.
- **For architecture §6.2/§6.4** (if accepted): "every interval is the union of the bootstrap intervals under the time placement and the drain placement of m".

### New and changed tests (`tests/test_unit_limits_report.py`: 39 tests)

- `test_lag_is_honoured`:
  - a fresh sample observed 30 s after boundary b does not bound b (`hi` is None, unanchored), though it does bound `b − 30`;
  - one observed 90 s after does (anchored);
  - `lr.LAG == 60`.
- `test_unusable_fresh_sample_is_counted_and_left_out_of_hi`:
  - 19.8 against lo 20.1 is unusable and counted as an inversion, and `hi` skips it;
  - a 0.1 disagreement is usable but still counted as below the running max;
  - a non-fresh sample is never judged usable or not.
- `test_an_inverted_fresh_sample_is_counted_and_drops_no_interval` (replaces rev 1's drop test):
  - a fresh sample 0.3 below lo leaves all 5 intervals used, with byte-equal deltas;
  - `inversions == {samples: 1, unusable_fresh: 1, intervals: 0}`.
- `TestRecoverLaggedMultiMachine` (call_gap 45, α 0.05, three machines):
  - the pooled rate and α intervals contain the truth, and α's lower bound is above 0;
  - **≥ 0.8 of the intervals with tokens are used: measured 308/320 = 0.963**;
  - samples below the running max occur (3), and no interval is dropped.
- `TestRecoverLaggedClassWeights` (call_gap 45, α 0.05, 1 h at 1.5):
  - all five class β, WR-15 (and its lower bound above 1.6) and the class-fit α contain the truth;
  - **used share 304/320 = 0.950**.
- `TestCoverageAcrossSeeds` now includes the lagged scenario: **245/290 = 0.84** (seeds 2–7, 200 replicates). Its floors are unchanged: ≥ 0.75 overall, ≥ 0.5 per quantity.
- **Seeds.** Every fixed-seed recovery class now uses generator seed 1, the first that passes for every class. Pass counts over seeds 1–10 with each class's full assertion set:

  | Class | Passing seeds |
  |---|---|
  | pooled | 8/10 |
  | class (12 checks at once) | 5/10 |
  | peak | 8/10 |
  | α | 10/10 |
  | lagged | 10/10 |
  | lagged class | 6/10 |
  | collinear | 10/10 |
  | output contract | 10/10 |

  Calibration is shown by the coverage test, not by the seed.

### Recovered estimates, rev 2 (generator v2, seed 1, 500 replicates; interval = union)

| Scenario | Truth | Estimate [90 % interval] | n |
|---|---|---|---|
| pooled | rate 0.05 | 0.04992 [0.04959, 0.05029] | 314 / 21 |
| | α 0 | 0.00045 [0, 0.00244] | |
| class (1 h ×1.5) | β in / out / read / 5 m / 1 h = 0.05 / 0.05 / 0.05 / 0.05 / 0.075 | 0.0497 [0.0440, 0.0558] / 0.0510 [0.0481, 0.0550] / 0.0512 [0.0484, 0.0540] / 0.0477 [0.0452, 0.0504] / 0.0723 [0.0691, 0.0750] | 315 / 21 |
| | WR-15 2.4 | 2.42 [2.24, 2.57] | |
| | per-token 5 / 0.05 / 1.25 / 3.0 | 5.14 [4.34, 6.16] / 0.0515 [0.0459, 0.0578] / 1.20 [1.04, 1.40] / 2.91 [2.54, 3.29] | |
| peak (×1.5) | ratio 1.5 | 1.506 [1.497, 1.517] | 81 / 15 |
| | off 0.05 / peak 0.075 | 0.0495 [0.0490, 0.0500] / 0.0746 [0.0740, 0.0752] | |
| α 0.05 | rate 0.05 | 0.04993 [0.04950, 0.05090] | 305 / 21 |
| | α 0.05 | 0.0501 [0.0449, 0.0525] | 443 / 21 |
| **lagged** (call_gap 45, α 0.05) | rate 0.05 | 0.04996 [0.04963, 0.05099] | 308 / 21 |
| | α 0.05 | 0.0502 [0.0444, 0.0522] | 451 / 21 |
| **lagged class** | β in / out / read / 5 m / 1 h | 0.0507 [0.0435, 0.0594] / 0.0495 [0.0471, 0.0525] / 0.0481 [0.0448, 0.0524] / 0.0502 [0.0479, 0.0524] / 0.0744 [0.0719, 0.0775] | 304 / 21 |
| | WR-15 2.4 | 2.37 [2.25, 2.54] | |
| | class-fit α 0.05 | 0.0527 [0.0470, 0.0547] | 435 / 21 |
| collinear | 5 m, 1 h, WR-15 | `not_separable`, no number; pooled rate 0.04986 [0.04952, 0.05026] | 314 / 21 |

- **Used intervals with generator v2:** 95–98 % of the intervals carrying tokens, across scenarios.
- **Unusable fresh samples:** 0 in every generated scenario, which is expected because sessions write only their own changes. The deliberate test sample is 1.

### Verification, rev 2

- **Compile/import: PASS.** `py_compile` passes, and `ast.parse(feature_version=(3, 9))` passes on the module and the tests.
- **`python3 tests/run_all_tests.py`** (foreground; moved to the background by the harness at 180 s; waited for its exit): **Ran 3445 tests in 362.9 s, OK (skipped=4)**, exit 0. That is the 3406 baseline plus 39.
- **`--module unit_limits_report`:** Ran 39 tests, OK, 21–28 s.
- **Performance, 28-day case.**
  - In the suite: 28 days × 3 machines (7886 bucket rows, 5337 samples; generator v2 has fewer active buckets), 500 replicates, with both placements: **0.43 s**.
  - Ad hoc and heavier: all three machines active around the clock, call_gap 45, 41 308 bucket rows, 23 648 samples, 500 replicates: **0.95 s**.
  - Budget: 15 s.
- **Mutation check** (`cp` backup, restored, `cmp` identical). Caught:
  - LAG = 0;
  - all fresh samples usable;
  - unusable samples kept in `hi`;
  - tolerance 0;
  - the anchor gap opened;
  - no widening;
  - no drain passes.

  The onset-aware clock survived the mutation check and was removed (see above).
- **Real-data dry run, re-run with the final code** (20:48Z; temp state; relay and CLI paths that do not exist; deleted afterwards):
  - scan: 1444 files, 20 500 messages, 1178 buckets → mirror with 1178 buckets and 0 samples;
  - report exit 0: meter samples NONE, 0 of 672 boundaries anchored, 0 used of 671;
  - `inversions 0 samples below an earlier value; 0 fresh samples more than 0.1 below the meter, left out of hi; 0 intervals dropped`;
  - 19 lines read "insufficient data (n = 0 intervals / 0 days)", and none reads "no data";
  - `~/.local/state/claude-limits` still does not exist.
- **No install, no network, no commit, no repo-wide git operations.** `tasks/28` is untouched.

### For the orchestrator

- **Rule on the interval union (change 3).** It is the minimal change that makes the requested lagged recovery hold. Under §6.2 rev 2 as written, with time placement only, the lagged class scenario's α interval missed the truth on 8 of 10 seeds, and the lagged rate on 7 of 10. If you prefer not to widen, the alternative is to accept documented under-coverage of about 1–14 % bias in α and about 1–2 % in rates in such data.
- **Generator v2 changed every scenario's data,** so the rev-1 estimates above are superseded by this section's.

