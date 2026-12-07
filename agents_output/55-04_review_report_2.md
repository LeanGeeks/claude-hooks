# 55-04 Review, pass 2

Verdict: PASS (no HIGH, no MEDIUM; 1 LOW, closed in this review by adding a test).

Compile/import: limits_report.py imports; the module suite runs (see below).

## 1. The four rulings (text and --json)

(a) Gate. `gate_ok` is computed once in `analyse`. Hour/weekday bins and per-day rates become `insufficient_data` (est/ci90 null) when it fails. Above it a bin is `n/a` (with counts) when ΣL < $1, used Δ>0 intervals < 3, or distinct days < 2 (the day-row check has no days term, as specified). Raw ΣΔ/ΣL still print. A 2-day bin with 2 days still reads `insufficient_data` through the older `nd < MIN_DAYS` rule; that is consistent with the spec. `_fmt` prints `n/a (n = ...)`. Verified OK.

(b) Unbounded. `_from_reps(ratio=True)` returns `unbounded` for a zero or inf point or an open interval. I checked every division site: `_Fit.ratio`, `relative_to_rate`, pooled `implied_limit_usd`, hour/weekday table, per-day rate, window-to-date limit (`lo_b > 0` else unbounded) all go through `ratio=True` or an explicit guard. Not flagged and correct: attribution deltas (`lt > 0` guard, absolute %, not a ratio of unknown denominator), the joint list-price check (only reached for classes whose point ratio is `ok`; it reports an interval, not a point estimate), and window-to-date rate (`lsum >= $1`). Text prints "not determined (interval unbounded; n = ...)", JSON has null est/ci90. OK.

(c) `_widen`: an ok `a` takes a non-ok `b`'s status with est/ci90 null; two ok twins still union. OK.

(d) The assumed-0 `lo` comment is present, and architecture §6.2 matches.

## 2. Bin-threshold test quality

Raising the constants (the fixer's tests) proves the branches exist but not that real thin data reaches them, so I judged it insufficient and added a crafted-data test. The notable finding is that the hour-of-day days rule cannot fire alone at the default hourly interval, because a bin with 1 day has at most 1 interval, so the positive-interval rule catches it first. The days rule is only isolable on weekday bins.

Added `TestCraftedThinBins` to `tests/test_unit_limits_report.py` (the only file I edited; backup at the scratchpad). It uses a 21-day mirror with:
- hour 09 UTC's samples removed on every day but the first;
- all hour-15 buckets removed (ΣL = 0);
- samples removed on the 2nd and 3rd Wednesday, so the Wed bin has 1 day and at least 6 intervals.

Assertions (4 tests): the gate passes and other hours are ok; hour 09 is `n/a` with n_days = 1, n_intervals > 0, null est/ci90, and the text line `n/a (n = ...1 day)`; Wed is `n/a` with 1 day and many intervals (the days rule alone); hour 15 has list_usd < 1, is `n/a` with counts and no rate. All pass. Unrelated bug: none found.

Module count is now 51 (47 + 4).

## 3. Invariant 1 sweep

Every estimate in the text goes through `_fmt` (value, interval, n). The remaining direct prints are measurements (m, lo/hi, ΣΔ, ΣL, shares of list-$, list prices). The JSON builder only creates est through `estimate()` (which nulls est/ci90 unless ok). The existing `test_no_estimate_without_its_interval_and_n` passes. No leak found.

## 4. Recovery and determinism

All recovery tests, coverage and lagged-scenario tests pass unchanged. `test_same_seed_gives_byte_identical_json` passes.

## 5. Mutation tests (backup, mutate, run, restore; `cmp` against the backup after each, `git status` unchanged)

- Days check dropped: the new crafted Wed test and the old threshold test fail (before I added the Wed case, the crafted tests alone did not catch it; the added case fixes this).
- ΣL check dropped from the table: errors in 3 classes (setUpClass of the crafted class, which divides by zero list-$).
- Gate off: `TestTablesObeyTheGate` fails.
- `_widen` branch off: `test_ok_with_a_non_ok_twin_is_never_a_narrow_ok` fails.
- Unbounded branches off: `test_wr15_is_unbounded_with_no_number` fails.

## Issues

- LOW (resolved): threshold tests used patched constants only; hour-day rule shadowed by the positive-interval rule. Crafted tests added.
- Note, not an issue: the MIN_BIN_DAYS check is redundant for hour bins at hourly intervals, so only weekday bins exercise it.

## Suites

- `--module unit_limits_report`: 51 tests OK.
- Full suite: 3457 tests OK (skipped=4) = 3453 + 4 added; no flake.
