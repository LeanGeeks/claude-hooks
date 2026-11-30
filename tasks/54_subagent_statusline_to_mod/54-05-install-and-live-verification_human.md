# 54-05 — Install and live verification (human)

**Status:** todo · **Depends on:** 54-04 · **Owner:** human

Record the results in a sibling `54-05-signoff-evidence.md`.

## Workstation

1. `./install.sh --yes`.
2. Check:
   - `jq 'has("subagentStatusLine")' ~/.claude/settings.json` is `false`;
   - `~/.claude/statusline/subagent.py` is gone;
   - `claude plugin marketplace list` shows `claude-hooks` read from this checkout;
   - `claude plugin list` shows `agent-rows@claude-hooks` enabled.
3. **Start a new `claude`:**
   - no `subagentStatusLine` warning;
   - agent rows as signed off in 54-02;
   - the main status line unchanged.
4. **Re-run `./install.sh --yes`.** Nothing changes, and there are no duplicate entries.

## h02

- **Only after task 52** has brought `~/.bin/claude-hooks` into step with `origin`. Steps 1–4 there.
- **Check `claude --version` on h02 first.** The mod needs a Claude Code that raises `AgentRow`. Version
  2.1.332 is the one known to; record the version found.
  - If h02's is older, upgrade it first.
  - Or accept the default rows there: the old setting is removed either way.

## Done when

Both machines launch without the warning and show the new rows, or the operator accepts the h02 exception in
writing.
