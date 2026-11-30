# Review Report - 54-01 The `agent-rows` mod and its marketplace entry

## Verdict: PASS

No BLOCKER or HIGH issue. Two LOW findings and one MEDIUM-risk observation (below), none blocking.

## Checks run (all in the foreground)

- `python3 -m py_compile tests/test_plugin_agent_rows.py tests/run_all_tests.py`: ok.
- `claude plugin validate plugins/agent-rows`: "Validation passed". It lists only directory-publishing items (LICENSE_MISSING, no icon, README install line), which the command says do not change the result. Publishing is a brd non-goal.
- `claude plugin validate .`: "Validation passed".
- `claude plugin test plugins/agent-rows`: 88 pass, 0 fail, 3 files.
- `python3 tests/run_all_tests.py` (`/tmp/54-01-review-suite.log`): Ran 3296, OK (skipped=2).
- `.claude/statusline/test_*.py`: 17+50+26+10+12+40+15+35 = 205, all OK.
- R5: `cd tests; PATH=/usr/bin:/bin python3 -m unittest test_plugin_agent_rows -v` ran 10, OK (skipped=4). The four CLI tests were skipped with the visible reason `claude CLI not on PATH: agent-rows mod validate/test NOT run`. The manifest and parity tests still ran.
- `tsc` not re-run by me. The implementer's out-of-repo `tsc` run was not re-checked; `claude plugin validate` and `claude plugin test` pass.
- Invariants: `git status --short` shows only the expected paths. I ran no install, marketplace or enable command, and wrote nothing to `~/.claude`.

### Mutation testing (rows.ts, cp-backup, restored, `cmp` identical, git status unchanged)

| Mutation | Caught by |
|---|---|
| Provider rule disabled | 2 tests (rows "provider other than claude", register "provider comes from the environment") |
| Request effort ignored in favour of the agent's | 5+ tests |
| `remaining <= 0` changed to `< 0` | "past the TTL: cold" |
| `CC_STATUS_NO_COLOR` literal changed | many |
| Warn floor `max(60, …)` removed | "warm turns yellow inside the last minute of a 5m TTL" |
| Description threshold 4 changed to 1 | "left out when fewer than 4 columns remain" |
| Line-break replacement changed | 2 sanitize tests |

I also read the earlier register.ts mutations in the implementer's report (rethrow in the catch; invalidate on every call). The tests that catch them (`a throw falls back…`, `rows are asked again only when…`) read as meaningful: they assert the engine's own `body` is kept and an exact invalidate count.

## Completeness Check

- **Marketplace and layout (§1): met.**
  - `.claude-plugin/marketplace.json` has name `claude-hooks` and one entry, `./plugins/agent-rows`.
  - `plugin.json`, `hooks/hooks.json` (`./register.ts`) and the hook, rows and names files are present.
  - The extra `description` and `author` keys are harmless and clear the strict-validate warnings.
- **Hook (§2): met.**
  - `register.ts:22` passes through non-terminal surfaces and non-`local_agent` rows.
  - It builds from `$.agent.list()` filtered to `rowIds` and `local_agent`, with this row replaced by `e.props` (`register.ts:31-33`).
  - The width budget is `e.props.columns`, or 80 when absent or not positive (`rows.ts:374-380`).
  - Env goes through `$.env.get`, and a try/catch falls back to `next(e)` (`register.ts:26-52`).
  - Invalidate fires only when the widths key changes (`:43-46`). This was checked by test and mutation.
- **Cells, order, colours, `_GAP`, alignment, truncation (§3): met.**
  - Line-by-line against `subagent.py:365-450`: `rows.ts:456-475` is identical in structure.
  - Effort colours colour the whole model cell, as Python does.
  - Truncation is by code point, with `…`, and the description is dropped under 4 columns.
  - `truncateVisible` is a faithful port, including the trailing `\x1b[39m\x1b[22m`.
  - Elapsed, ctx colour thresholds and the `?` case match.
- **Control-character stripping (§2): met, and it deliberately differs.**
  - `subagent.py` strips nothing; the report says so honestly. `sanitizeText` (`rows.ts:107`) strips non-SGR escapes and controls from name and label, and turns line breaks and tabs into a space.
- **Effort (§4), row by row: met.** `knownEffort` (`rows.ts:236-249`):
  - provider not `claude` → none;
  - `lastRequest` present → its `effort` or none, never the agent's;
  - no `lastRequest` → the agent's `effort`, or none;
  - a number is shown uncoloured;
  - no `~`, no session effort, no catalogue, no `high` fallback.
  - Each row has a test, and mutation confirms the tests bite.
- **Cache (§5): met.** `formatCache` (`rows.ts:272-291`) matches the table: no `lastRequest` gives empty and the column disappears; warm, cold and idle are as specified; warn is the last tenth, floored at 60s; ages go through `formatCacheAge`, identical to `format_cache_age`. The README documents the summary-renewal limit.
- **names.ts (§3): met.** Faithful to `_is_ccr_token`, `_infer_provider_billing`, `_strip_vendor_prefix` and `_normalize_model_name`, each with a "Mirrors statusline.py" comment. The regexes are identical, as are the capitalize and `[…]` handling.
  - It differs from Python only on the `IndexError` edge, where an empty `clean` under the `local` provider gives `Local local`. The report notes it.
- **Parity fixture: met.**
  - 24 cases with fake tokens only (`ccr-test`, `not-ccr`, null). `test_fixture_tokens_are_fake` pins this.
  - Python tests feed `statusline.py`. `names.test.ts` feeds `names.ts` through `model-names.cases.ts`, and `test_mod_cases_equal_the_fixture` pins the `.cases.ts` literal to the JSON. Both sides are driven by the same data.
- **R5: met.** Four CLI tests `skipTest` with a visible reason when `claude` is absent, verified by running them.
- **Tests (§7): met.**
  - `register.test.ts` mounts through `$.ui.mount` with `mock.env` and `mock.clock`, and counts invalidates through a `ui.invalidate` hook. It covers pass-through on three surfaces and a teammate, a decorated row, the throw fallback, and invalidate-on-change.
  - `test_module_reaches_only_what_it_needs` pins validate's call and env lists.
- **README: met.** Cells, effort table, cache table, known limit, live-from-checkout (D2), and `--plugin-dir`.
- **`test_subagent.py` port list:** it matches the real file.
  - Ported: the effort cases that still apply, all of `LayoutTest`, and the `RobustnessTest` ones.
  - Dropped, with reasons: `SessionEffortCacheTest` (3 cases), the three session, catalogue and fallback effort cases, `test_makes_no_network_calls` (replaced by the validate-based test), and the `MainStatusLineTest` cases (they test `statusline.py`; 54-04 must relocate them).
  - Every dropped case is correctly attributed.
- **Opportunities:** `opportunities.md` is modified (I read it only as a map).
- **Run counts:** 3286 to 3296 (+10), OK, skipped=2. I confirmed 3296.

## Issues Found

### Issue 1: [severity: LOW]

- **File:** `plugins/agent-rows/hooks/rows.ts:245` (also `:202` for `STATUS_COLORS[status]`)
- **Problem:** The code looks effort and status words up in plain object literals with `EFFORT_COLORS[value]`. A string such as `'constructor'` or `'toString'` is truthy there, so it would be accepted as a known effort and `effort[1]` would be a function. The API types restrict the value to five levels, so this is unreachable on current engines, but invariant 1 ("no cell claims what is not known") is held by that typing alone, not the code. No test covers it (the `'turbo'` test cannot trigger it).
- **Fix:** Use `Object.hasOwn(EFFORT_COLORS, value)` (or a `Map`) and add a `'constructor'` case beside the `'turbo'` one.

### Issue 2: [severity: LOW]

- **File:** `plugins/agent-rows/hooks/rows.test.ts:83-86`
- **Problem:** The "a model without effort shows none (test_models_without_effort_capability_get_none)" test passes `claude-haiku-4-5` with a request that has no effort, so it would pass for any model. It is a vacuous port: under the new rule, the model no longer matters. The name suggests a model-capability rule that no longer exists.
- **Fix:** Rename it, or fold it into the "request without effort shows none" test. Optionally add the opposite: haiku with a request that carries an effort shows it, which pins the change from `supports_effort`.

### Observation (not graded): module-level `lastWidths` and a possible redraw flip-flop

- **File:** `register.ts:16, 43-46`
- Each row computes widths from the list with its own entry replaced by `e.props`. If the list copy of another row is staler than that row's own props (for example at a 9% to 10% token boundary), two rows could in principle compute different keys and invalidate alternately. The engine caps redraws at 10 a second, so this would be a bounded flicker, not a hang.
- No test exercises two rows with differing list and props data across calls. 54-02's live side-by-side check should watch for it.

## Code Quality Notes

- `rows.ts` is clean, pure, and takes `now` as an argument. Names and docs mirror the Python helpers.
- `names.ts` parity is well protected by data-driven tests on both sides.
- The README says `CC_STATUS_NO_COLOR` only disables colour at `1`, which matches the Python behaviour.
- The report's "Where the TypeScript knowingly differs" list is complete and accurate: effort rule, cache clock, model source (`lastRequest.model` first), sanitizing, per-row widths and budget, and the `IndexError` edge. All differences are within the spirit of the architecture.
- 54-04 note: the `MainStatusLineTest` cases (and the 2 session-effort assertions) must move out of `test_subagent.py` before it is deleted.

## Questions for User

None.
