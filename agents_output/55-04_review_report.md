# Review Report - Task 55-04 (limits report)

## Verdict: PASS

No BLOCKER or HIGH issues. 0 BLOCKER, 0 HIGH, 1 MEDIUM, 3 LOW.

Verification:
- `py_compile` of limits_report.py, test_unit_limits_report.py and claude-limits is clean.
- `--module unit_limits_report`: 39 tests OK (about 21 s).
- Full suite, second run: 3445 tests, OK, skipped=4.
- The first full run had 9 failures in `test_integration_pretool.TestTrapHandlerAgainstRealBash`. That run overlapped my other commands. The module passes alone (460 OK) and the full rerun was clean. Unrelated to 55-04 and flaky under load.
- Performance, 28 days x 3 machines x 500 replicates (7886 buckets, 5337 samples): 0.42 s to build, 0.002 s to render (target < 15 s). I re-measured it outside the test.
- Syntax: no `match`, no runtime `X | Y`, and `from __future__ import annotations` is present. An AST scan found no f-string with a nested same-quote or backslash expression (3.12-only). Imports are stdlib only, and `zoneinfo` is guarded. I had no python3.9 interpreter, so this is a read-check.
- No writes to the real state dirs. The worktree matches the stated scope. `limits_report.py` is byte-identical to its pre-mutation backup.

## Completeness Check

- **Invariant 1** (est, interval and n together): met.
  - `estimate()` (limits_report.py ~L295) nulls `est` and `ci90` unless the status is ok and an interval exists. Otherwise the status becomes `not_identified`.
  - `_fmt()` prints the n suffix for every ok value. The same test file checks every ok estimate in the JSON.
  - Table bins under $1 print n/a. Collinear classes get status `not_separable` with `est` null.
  - The renderer shows these values without an interval (see "Bare numbers" below): window-to-date `m`, attribution total delta, drain and table delta and list-$ sums, and attribution share percent. Two are noted as Issues 1 and 4.
- **Statistical correctness**: met.
  - NNLS (`nnls`, L216-300): columns are scaled to unit diagonal and zero-diagonal columns stay 0. A ridge of 1e-10 keeps rank-deficient passive sets solvable, and a singular Cholesky solve stops the loop and keeps the last feasible x. Tests cover the zero column and the collinear case.
  - Bootstrap (`rng.choices(range(n_days), k=n_days)`, counts per day): true resampling of days with replacement. Per-day XᵀX and Xᵀy are built once and replicates are weighted sums plus one solve. Every fit, table and attribution uses the same `reps`.
  - Percentiles use linear-interpolated `_quantile`, with inf handled.
  - WR-15 is `fc.ratio(1h, 5m, 1.6)`, which equals (β_1h·2)/(β_5m·1.25). It uses the same replicates. `_ratio` returns inf for β_5m = 0 with a positive numerator and nan for 0/0. A nan fraction above 10 % gives `not_identified`. A point of inf gives `not_identified`. An inf upper percentile prints as "inf" (unbounded).
    - Probe: true 5m weight = 0 gave `48.8 [17.9, inf]`. This is acceptable, but the point shows false precision (see Issue 3).
  - Bonferroni uses q = 0.05 / len(tested), over 5 classes (web searches are added only when present). A mutation test confirmed it.
  - The union runs through `_widen` over the whole result tree: fits, ratios, tables, attribution, per-day rates, and the Bonferroni intervals. The list-price verdict is re-derived from the widened intervals (`_consistency`). Point estimates stay on the time placement.
- **§6.2/§6.3 fidelity**: met, with one disclosed deviation (Issue 2).
  - `lo` is the running max. `hi` is the suffix min over usable fresh samples at or after t + 60 s.
  - A fresh sample is unusable when it is more than 0.1 below `lo(t_obs − LAG)`. Unusable samples are counted, left out of `hi`, and still raise `lo`.
  - Inversions are counted without dropping intervals. The anchor gap is 0.2. m is interpolated in time, with the drain clock for the placement. The Δ ≥ −0.1 rule is applied. Windows are keyed by `resets_at` rounded to the hour. Window-to-date starts from an assumed 0.
- **--json, determinism, CSV, offline/pull**: met.
  - Keys are documented in the module docstring and checked by a test. `method` is included.
  - `--seed` gives byte-identical output (tested). The per-day bootstrap uses a string-seeded `Random`, which is deterministic.
  - `--csv-intervals`, `--offline` and the pull-first path are tested. A failed pull warns on stderr, reports from the mirror, and keeps stdout as a single JSON object.
- **Tests** (see "Test honesty" below): met.

## Test honesty
- Recovery tests assert interval containment of the truth, plus non-vacuous width checks (rate interval < 5 % of RATE; WR-15 lower bound > 1.6 against a true 2.4).
- The generator matches architecture §2.1:
  - fresh at 0.1-step crossings plus 5-minute heartbeats, through the machine gate;
  - non-fresh changed "probe" samples from idle sessions;
  - 0.1 quantization;
  - `resets_at` jitter;
  - `call_gap` models lagged fresh values and machine disagreement;
  - class factors are independent per machine-hour, plus a collinear mode.
- Mutation tests ran against a `cp` backup, with `unittest test_unit_limits_report` after each. All 6 were caught, and the file was restored from the backup (diff-verified):

| Mutation | Result |
|---|---|
| drop the hours column | 4 failures |
| swap the 5m/1h class columns | 3 failures |
| m = (lo+hi)/2 | 7 failures |
| remove the union | 3 failures (coverage, lagged class weights, peak) |
| Bonferroni removed | 1 failure |
| LAG = 0 | 2 failures |

## Issues Found

### Issue 1: severity MEDIUM
- **File:** limits_report.py: `ratio_table` (~L1235-1275), the per-day drain rows (~L1277-1300), `window_to_date`
- **Problem:** The "insufficient data" gate (n_days < 3 or < 24 intervals with Δ > 0) is applied to every fit, class weights, WR-15, peak and attribution. It is not applied to the hour-of-day and weekday tables or the per-day drain rates. Those only need ΣL ≥ $1 and at least 3 days for the bin (at least 6 intervals for a day).
  - Probe: 4 days on 1 machine gave pooled `insufficient_data` (23 positives, 4 days) and attribution `insufficient_data`. The hour-of-day table still printed `ok` rates with intervals from 3-4 intervals / 3-4 days.
  - A 3-day bootstrap has only 10 distinct resamples, so those intervals cannot claim 90 % coverage. The task statement asks for the threshold on every derived ratio.
- **Fix:** Gate the tables and per-day rates on the global condition too: `n_days >= MIN_DAYS and n_positive >= MIN_POSITIVE`. Otherwise print `insufficient_data` with n. Alternatively, state in §6.5 that bins have their own, lower threshold.

### Issue 2: severity LOW
- **File:** limits_report.py: `MeterWindow.state` (`if lo is None or hi is None: unanchored`)
- **Problem:** §6.2 says that with no sample at or before t, `lo` is 0 at the window start, "assumed". The code leaves such boundaries unanchored, and the assumed 0 is used only for window-to-date. This is conservative (a few intervals are lost per window) and is disclosed in the implementation report (item 3, tested). It is still a deviation from the literal spec.
- **Fix:** Either implement the assumed-0 `lo`, flagged as assumed, or amend §6.2.

### Issue 3: severity LOW
- **File:** limits_report.py: `_from_reps` / `_ci90`
- **Problem:** When the upper bound is infinite (an unbounded ratio), the point estimate is still printed with false precision (the probe printed 48.8 for a true "no 5m cost"). `[17.9, inf]` does convey the uncertainty, but a reader may quote the 48.8.
- **Fix:** When `hi` is None, set `est` to null, or add a flag such as `unbounded: true`.

### Issue 4: severity LOW
- **File:** limits_report.py: `_widen`
- **Problem:** An interval is widened only if both placements are `ok`. If the drain placement alone becomes non-ok (for example `n_positive` differs because `delta_drain` differs), the time-placement interval stays un-widened. It is rare and the point is not unsound, but it is a silent narrow interval.
- **Fix:** Treat a non-ok twin as "widen to unbounded", or mark the result `not_identified`.

## Bare numbers (grep of the renderer)
- Window-to-date `m 4.55 at … (lo, hi)`: m is paired with its lo/hi bounds but has no n. This is a measured bound, not a bootstrap estimate. Rate and implied limit are printed through `_fmt` with their meter bounds and n.
- `total delta`, drain ΣΔ and list-$, hour/weekday `delta` and list-$, and the attribution share percent are descriptive sums of measured quantities.
- Every attribution delta estimate, rate, weight and ratio goes through `_fmt`.
- No path prints an estimate without its interval and n.

## Code Quality Notes
- `claude-limits report --help` says "one JSON object (keys: limits_report)". This is a cosmetic wording error.
- The pooled `n_intervals` is the count of intervals with non-zero list-$, not the count of used intervals. That is a sensible definition. The text header gives both.
- Collinearity is checked pairwise only (as the spec says). Near-collinearity of a column with a combination of two others is not detected. The bootstrap intervals would still show it as wide.
- `test_interval_coverage_is_near_nominal` passes at a 0.75 floor and discloses the sub-nominal coverage (noise-free generator). That is honest, but the floor is loose. Mutations still fail it.
- No real-data smoke was run (the implementer's dry run is in its report, and I had no doubt about it).

## Questions for User
None.
