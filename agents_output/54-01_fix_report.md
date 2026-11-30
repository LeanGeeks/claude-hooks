# 54-01 fix report

## Item 1 (LOW): own-property lookups
- `plugins/agent-rows/hooks/rows.ts` `formatState` (STATUS_COLORS) and `knownEffort` (EFFORT_COLORS) now use `Object.hasOwn(...)`.
- Pinned by `rows.test.ts`: "a word that is an Object property is not a known effort" (`constructor`, `toString`, `__proto__`, `hasOwnProperty`, on both the agent effort and the last request's effort) and "a status that is an Object property is not settled".

## Item 2 (LOW): vacuous haiku test
- `rows.test.ts`: the old "a model without effort shows none" test is replaced by "a model that is not claude-opus shows the effort its request carried (no model-capability rule)": haiku with a request effort `low` renders `Haiku · low`. The "request without effort shows none" case is already covered by the existing max/no-effort test.

## Item 3: redraw flip-flop
- Reachable? Yes, in principle. The types say `$.ui.invalidate('ui.render')` re-runs every instance this plugin may draw, and each row computes its widths from the list with only its own entry replaced by its props. If any other row's list copy differs from that row's own props and the difference persists across redraws, row A computes key KA and row B key KB (KA != KB, each deterministic). With one shared `lastWidths`, A sees `KA != KB` and invalidates, B then sees `KB != KA` and invalidates, and so on at the engine's cap of 10 redraws a second. It is bounded but perpetual. Whether the engine's props and list ever disagree for long is not something the types settle, so I treated it as reachable.
- Mechanism: `register.ts` now keeps `lastWidths` as a `Map<rowId, widthsKey>`. A row invalidates only when its own widths changed since its own last draw. A row's key is a pure function of its inputs, so once the inputs settle no key changes and the invalidating stops, whatever the disagreement between rows. The architecture's intent holds: one invalidate when the widths really change (the other rows re-ask and compute their own), never on every call. Rows no longer in `rowIds` are dropped from the map. Cost: the first mount of N rows invalidates up to N times (folded by the engine), instead of once.
- Test: `register.test.ts` "two rows whose list copy and props disagree do not invalidate each other for ever": two rows, list copies at 5% and props at 60% and 10% so their keys differ. After mount, five alternating redraws of both rows add no invalidates (the count stays at the post-mount value, at most 2).
- I did not run a mutation check against the old shared-variable code, so I have not confirmed that the new test fails on it.

## Results
- `claude plugin validate plugins/agent-rows`: passed. `claude plugin validate .`: passed.
- `claude plugin test plugins/agent-rows`: 91 pass, 0 fail (was 88).
- Suite (`/tmp/54-01-fix-suite.log`): Ran 3296 tests, OK (skipped=2).

## Files changed
- `plugins/agent-rows/hooks/rows.ts`
- `plugins/agent-rows/hooks/register.ts`
- `plugins/agent-rows/hooks/rows.test.ts`
- `plugins/agent-rows/hooks/register.test.ts`
- `agents_output/54-01_fix_report.md`

## Questions for the user
None.
