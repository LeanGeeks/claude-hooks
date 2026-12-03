# 55-04 — `claude-limits report`: intervals, fits, uncertainty

**Status:** todo · **Depends on:** 55-03 · **Touches:** `.claude/hooks/limits_report.py`, the `report`
subcommand of `.claude/bin/claude-limits`, `tests/`

**Read first:**

- [brd.md](./brd.md): §1 (Q1–Q3), F1–F3, F6, F7, D4, D5, R4.
- [architecture.md](./architecture.md): §6 (all of it; this is your spec), §7, and §2.4 (the mirror schema).
- [state.md](./state.md): the invariants, especially 1.
- `.claude/hooks/limits_lib.py`: the mirror tables, `PRICING` and `price()`, `pull()`.

## Scope

1. **`.claude/hooks/limits_report.py`** (stdlib only; `zoneinfo` for time zones):
   - **Load and filter** the mirror: account, window, since/until (§6.1).
   - **Price buckets** per §6.1. Excluded models are collected.
   - **The meter series:** windows, `lo` / `hi` / anchoring / `m(t)`, inversions, and the *assumed* 0 at the
     window start (§6.2).
   - **The interval grid** and its rules, plus window-to-date (§6.3).
   - **NNLS** with the hours column, the day-block bootstrap from per-day `XᵀX` / `XᵀΔ`, and the "insufficient
     data" thresholds (§6.4).
   - **Every fit in §6.4's table**, plus the derived per-class weights and the WR-15 ratio, with intervals
     from the same replicates.
   - **The collinearity matrix and warning.**
   - **The ratio tables** of §6.5: hour of day, weekday, drain per day and per window, attribution.
   - **Coverage** (§6.6).
   - **Rendering.** Text first, in this order:
     1. coverage;
     2. window to date;
     3. pooled rate;
     4. drain;
     5. attribution;
     6. class weights + WR-15;
     7. model and machine fits;
     8. hour and weekday + peak;
     9. the footer: the measured vs estimated list (§7).
   - `--json` gives the same content as one object, with stable keys documented in the module docstring.
   - `--csv-intervals PATH`.
   - **The rule that matters most:** no estimate is printed without its interval and `n`, and below the
     threshold it prints "insufficient data" (state.md invariant 1).
2. **The `report` subcommand** in `claude-limits`, with every §6.1 option. It pulls first unless `--offline`.
3. **`tests/test_unit_limits_report.py`**, registered as `unit_limits_report`. Build synthetic mirrors with a
   **known ground truth**:
   - **The generator.** Weights per class (e.g. list × [1, 1, 1, 1.0 for 5 m, 1.5 for 1 h]), a pooled rate, an
     optional peak multiplier, and an optional unattributed drain α. It produces 5-minute buckets over 21 days
     on 2–3 machines with varying class mixes. The class mixes must not be collinear: vary the 1 h / 5 m
     ratio by day.
     - It derives the true meter, quantizes it to 0.1, and emits samples the way §2.1 would: fresh samples
       at changes plus 5-minute heartbeats while active.
   - **Recovery:**
     - the pooled rate is recovered within its interval, and the interval contains the truth;
     - the class weights' intervals contain the truth, and the WR-15 ratio's interval contains the true
       ratio;
     - the peak multiplier is recovered;
     - α is recovered when a "hidden machine" drains without buckets.
   - **Degenerate data:**
     - a perfectly collinear mix (1 h only in main, 5 m only in sub-agents, fixed ratio) triggers the
       collinearity warning, and the 1 h and 5 m weights are reported with wide intervals or as not
       separable, never as a confident number;
     - fewer than 3 days → "insufficient data";
     - an empty mirror → a coverage block that says so, exit 0.
   - **Boundaries:**
     - a stale, non-fresh sample does not anchor `hi`;
     - an inversion drops the interval and is counted;
     - a window reset (resets_at changes, value drops) splits windows correctly;
     - window-to-date uses the assumed 0.
   - **Pricing:** fast, Haiku long, `-us`, `cache_write_other` flagged, excluded models listed.
   - **Determinism:** the same `--seed` gives byte-identical `--json`.
   - **Performance:** 28 days × 3 machines with 500 bootstrap replicates in under 15 s; record it.
4. **A dry run on real data.** Build a mirror from the 55-03-style dry run, with a temp state dir and no relay:
   scan → copy the local buckets into a mirror through the lib's own code path, or document how.
   - No meter samples exist yet, so the report must say so plainly in coverage and print no fits. Record its
     output. This checks the empty-meter path on real token data.

## Constraints

- Stdlib only.
- No real network, no writes to real state, no installs (as 55-03).
- Do not change `limits_lib.py`'s public behaviour.
  - If the report needs a helper there, add it with a test and say so in the report.
  - Do not touch `.claude/statusline/` or `relay-server/`.
- The hooks suite stays green; record the count.

## Done when

- `python3 tests/run_all_tests.py` is green.
- The ground-truth recovery tests pass with the generator's parameters listed in the report.
- The real-data dry-run output is in the report.
