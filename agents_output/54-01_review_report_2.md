# Review Report 2 - 54-01 The `agent-rows` mod and its marketplace entry

## Verdict: PASS

No BLOCKER or HIGH. One MEDIUM (the new register test is vacuous) and one LOW observation. The `register.ts` mechanism itself is correct; its test does not prove it.

## Checks run (foreground)

- `claude plugin validate plugins/agent-rows`, `claude plugin validate .`: passed.
- `claude plugin test plugins/agent-rows`: 91 pass, 0 fail.
- Full suite (`/tmp/54-01-review2-suite.log`): see the line at the bottom.
- No install, marketplace or enable command; nothing written under `~/.claude`.

## First review's issues

- **Issue 1 (own-property lookups): fixed.** `rows.ts:202` (`Object.hasOwn(STATUS_COLORS, status)`) and `rows.ts:245` (`Object.hasOwn(EFFORT_COLORS, value)`). `rows.test.ts:70` pins `constructor`, `toString`, `__proto__`, `hasOwnProperty` for both the agent's and the request's effort; `:77-78` pins status.
- **Issue 2 (vacuous haiku test): fixed.** `rows.test.ts:96` now asserts haiku with a request effort `low` renders `Haiku · low`, pinning that no model-capability rule remains.
- **Flip-flop observation:** the mechanism is fixed (see below), but the test added for it does not detect the bug (Issue 1 below).

## Scrutiny of per-row `lastWidths` (`register.ts:21, 48-57`)

- **Alignment (architecture §2): holds.** The widths key covers the whole list. When widths really change, whichever row is asked next sees a key different from its own last one and calls `$.ui.invalidate('ui.render')`, which re-asks every row. A row that is asked always compares its freshly computed key to its own last key. The only unaligned case is a row that is never re-asked, and a shared variable would have the same gap.
- **Cost:** a row that is re-asked after a change sees its own key change too, so it may invalidate once more. That is one extra pass; the second pass finds every key equal. It is bounded, not a loop. Mount invalidates up to N times (folded by the engine).
- **Loop-proof:** a row's key is a pure function of its inputs, so once the inputs settle no key changes. A disagreement between rows can no longer alternate, which is what a shared value did.
- **Pruning:** entries for ids not in the current row's `rowIds` are deleted on each call. `rowIds` is documented as "the id of every agent with hasRow", own id included, so a row never prunes itself. The map is bounded by the live row count. When the last row goes there is no call to prune, leaving stale entries bounded by the previous agent count; negligible.
- **LOW observation:** pruning keys off the calling row's `rowIds`. If one row's `rowIds` copy persistently omitted another live row, the two would prune and re-add that entry alternately, and the second row would invalidate each time. This needs the same kind of persistent disagreement the fix assumes, but of `rowIds`, which is a list the engine hands out uniformly. Unlikely; noted only.

### Mutation test (register.ts, backup `/tmp/54-01-mut2/register.ts.bak`)

1. Replaced the Map by a single shared `let` last-widths value (prune removed), ran `claude plugin test plugins/agent-rows`: **91 pass, 0 fail. The new two-row test does NOT fail against the old behaviour.**
2. Cause: the test's two rows compute the same key. Row A (list 5%, props 60%) and row B (list 5%, props 10%) both have a two-digit ctx width (`60`/`5` and `5`/`10` both give 2), and equal name widths. The keys match, so the shared variable never alternates.
3. To confirm the diagnosis, I temporarily changed `freshB.tokenCount` to 50_000 (5%, so B's width is 1 and differs from A's 2) in a backed-up copy. With the Map: pass. With the shared mutation: **fail** (`Expected <= 2, Received: 4`). So the mechanism is right and a differing-key test bites.
4. Restored both `register.ts` and `register.test.ts` from the backups. `cmp` identical for both; `git status --short` identical to the state before.

## Issues Found

### Issue 1: [severity: MEDIUM]

- **File:** `plugins/agent-rows/hooks/register.test.ts:285-288`
- **Problem:** "two rows whose list copy and props disagree do not invalidate each other for ever" passes against the old single shared `lastWidths` (mutation above). Both rows compute the same widths key, so it exercises no disagreement. The fix report said it had not run this check; it would have caught it. The comment `(ctx 60% vs ctx 5%... 2 digits vs 1)` also does not match the data.
- **Fix:** Make the keys differ. `freshB = { ...b, tokenCount: 50_000 }` (B stays 5%, one digit) works: verified to fail under the shared mutation and pass with the Map. Fix the comment.

## Code Quality Notes

- Fresh read of `register.ts` and `rows.ts`: nothing further. Pass-through for non-terminal surfaces and non-`local_agent` rows is first and unconditional; the catch falls back to `next(e)`; `body === undefined` falls back too. `rows.ts` is pure, effort/cache follow architecture §4-§5, and no cell is guessed (invariant 1).
- The `invalidate` signature matches the types (`invalidate: (event, loop?)`), called with `'ui.render'` only.

## Questions for User

None.

## Full suite

`python3 tests/run_all_tests.py`: Ran 3296 tests, OK (skipped=2).
