# 54-01 fix report 2

## Change
`plugins/agent-rows/hooks/register.test.ts`, test "two rows whose list copy and props disagree do not invalidate each other for ever":
- line 289: `freshB = { ...b, tokenCount: 50_000 }` (was 100_000), so B's props agree with the list (5%, one digit) while A's props say 60% (two digits). The two rows' widths keys now genuinely differ.
- comment above (lines ~285-287) rewritten to match the data.

Nothing else changed.

## Mutation check
Backup: `/tmp/54-01-mut3/register.ts.bak`. Mutation: `lastWidths` Map replaced by a single shared value (same get/set/delete/keys interface).
- Mutated: `claude plugin test plugins/agent-rows` gives 90 pass, 1 fail. The failure is exactly this test.
- Restored (cp from backup): 91 pass, 0 fail. `claude plugin validate plugins/agent-rows` passes.

## Tree confirmation
`cmp` of register.ts against the backup is identical. `git status --short` is identical to the pre-mutation snapshot. No git checkout was used.

## Questions for the user
None
