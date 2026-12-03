# 55-04 Fix Report

Scope touched: `.claude/hooks/limits_report.py`, `tests/test_unit_limits_report.py`, architecture.md §6.5 (one bullet added). `claude-limits` was not changed.

## MEDIUM: gate not applied to tables
- Change: `gate_ok = n_days >= MIN_DAYS and n_positive >= MIN_POSITIVE` (in `analyse`, just above `ratio_table`).
  - Gate fails: every hour/weekday bin and per-day rate is `insufficient_data` (est/ci90 null).
  - Gate passes: a bin or day row is `n/a`, with its counts, when ΣL < $1, or it has fewer than `MIN_BIN_POSITIVE` (3) used intervals with Δ > 0, or (hour/weekday only) fewer than `MIN_BIN_DAYS` (2) distinct days.
  - Raw ΣΔ and ΣL are still printed. The existing "fewer than 3 days → insufficient_data" and "fewer than 6 intervals per day row" rules are kept.
  - `_fmt` now prints `n/a (n = ...)` when the row has counts.
  - The module docstring has a new "Table gate" bullet and the `n/a` JSON-status text is updated. architecture §6.5 has the "Gate (Rev 2, 55-04)" bullet.
- Tests: `TestTablesObeyTheGate` (2 days: no table or day rate carries a number, text day lines say "insufficient data"); `TestTableBinThresholds` (baseline ok; thresholds raised for positives and for days, so every row flips to n/a; text shows the counts).
- Mutations (backup, mutate, run, restore, `cmp` identical):
  - gate off (`gate_ok = True`): 1 failure.
  - bin thresholds off: 2 failures.
  - days threshold off alone: 1 failure.
- Caveat: the generated data has no naturally thin bin (an interval counts as used even with zero tokens, so n_days is the number of days with any used interval). The threshold tests therefore raise the constants rather than craft a thin bin.

## LOW: unbounded ratio printed a point estimate
- Change: `_from_reps(..., ratio=True)` returns status `unbounded` (est, ci90 null) when the point denominator is 0 or the interval's upper end is open. `estimate()` already nulls the numbers for a non-ok status.
  - `ratio=True` is applied to: `_Fit.ratio` (WR-15, class weights relative to input, peak ratio), `relative_to_rate`, pooled `implied_limit_usd`, and the table and per-day rates.
  - Window-to-date `implied_limit_usd` is `unbounded` when the lower meter bound is 0.
  - Text: `not determined (interval unbounded; n = ...)`. The status list in the docstring has `unbounded`.
- Tests: `TestUnboundedRatios` (true 5m weight 0: WR-15 status unbounded, est and ci90 null, text line has the phrase and no number; no `ok` ratio anywhere has an open interval).
- Mutation (unbounded branches disabled): `test_wr15_is_unbounded_with_no_number` fails.

## LOW: `_widen` left a narrow interval
- Change: for estimate objects, if `a` is ok and `b` is not, `a` takes `b`'s status with est and ci90 null; the union still applies when both are ok (`_widen`).
- Tests: `TestWidenCombinesStatuses` (ok with insufficient_data, unbounded or not_identified is never ok; two ok twins still union).
- Mutation (branch disabled): `test_ok_with_a_non_ok_twin_is_never_a_narrow_ok` fails.

## LOW: assumed-0 `lo` only in window-to-date
- No behaviour change. A comment in `MeterWindow.state` now says the grid never assumes 0 (a few boundaries per window are dropped) and the assumed 0 is used only by window-to-date. The spec already says so.

## Suites
- `--module unit_limits_report`: 47 tests OK (39 before, 8 added). The recovery and coverage tests pass.
- Full suite: 3453 tests, OK (skipped=4); no flake.
- Restores verified with `cmp` against the backup after every mutation. `git status` shows only the intended files and tasks/28 untouched.
