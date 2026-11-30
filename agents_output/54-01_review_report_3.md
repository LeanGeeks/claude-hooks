# Review report 3 — task 54-01 (agent-rows mod)

## Verdict: APPROVED. 0 issues.

## Scope
Pass 2 Issue 1 (MEDIUM): the two-row test passed against the old single shared last-widths value.

## Checks
1. Test data (`plugins/agent-rows/hooks/register.test.ts:282-325`): list holds A and B at 50_000 tokens (5%, one digit). A's props say 600_000 (60%, two digits). B's props stay at 50_000. A's widths are built from A=60% and B=5%, so the ctx column is 2 wide. B's are built from A=5% and B=5%, so it is 1 wide. The keys genuinely differ. The comment (lines 283-285) matches the data.
2. Mutation (backup `/tmp/54-01-mut4/register.ts.bak`): I replaced the per-row Map with one shared `let` and removed the pruning. `claude plugin test plugins/agent-rows` gave 90 pass, 1 fail. The failing test is "two rows whose list copy and props disagree do not invalidate each other for ever". After restoring with `cp`, `cmp` showed the file identical to the backup, and the run gave 91 pass, 0 fail. `git status --short` is identical to its state before the mutation. I did not use `git checkout`.
3. Nothing else changed: `register.ts` is identical to the pass-2 description (per-row Map, pruning by `rowIds`, invalidate only when the row's own key changed). The `rows.ts`, `names.ts` and other files have mtimes of 15:45 or earlier, before the pass-2 review. The only file newer than that is `register.test.ts`, edited at 16:08.
4. `claude plugin validate plugins/agent-rows` and `claude plugin validate .` both give "Validation passed". Both also print an advisory about the README install line (marketplace owner/repo placeholder), not an error. The README is unchanged since pass 2.

## Invariants
No install, marketplace, enable or settings edit, and nothing written to `~/.claude/dev-mods/`. No Python changed since pass 2, which recorded 3296 OK, so I did not re-run the Python suite.

## Issues
None.
