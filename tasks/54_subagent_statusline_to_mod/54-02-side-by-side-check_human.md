# 54-02 — Side-by-side check against `subagent.py` (human)

**Status:** todo · **Depends on:** 54-01 · **Owner:** human · **Blocks:** 54-04 (it deletes `subagent.py`)

What the mod tests cannot show: that the real `AgentInfo` values give the same rows as the old payload. Record
the results in a sibling `54-02-signoff-evidence.md`.

## Steps

The old rows come from the project's `subagentStatusLine` setting, which is still in place.

1. **Old rows.** In this checkout, start `claude` with no plugin flag.
   - Start two or three background agents (e.g. two `Explore` and one `general-purpose`), and include one with
     a pinned effort if an agent definition has one.
   - Open the agent panel (ctrl-t) and take a screenshot or copy the rows.
2. **New rows.** Start `claude --plugin-dir plugins/agent-rows` and do the same.
3. **Compare:**
   - Name column: is it the same names (`Explore`, `Explore-2`)? Architecture §3 asks this.
   - Model, ctx and state match.
   - Effort: an agent with no pinned effort shows nothing before its first request, then the level it sent.
     There is no `~` anywhere.
   - Cache: `warm` counts down from the agent's last request.
     - Record whether it ever reads `cold` while the agent is still actively working (the progress-summary
       limit, §5).
   - Alignment: columns stay aligned as elapsed times roll over (`59s` → `1m00s`) and as an agent is added.
   - Narrow terminal: only the description truncates.
4. **Teammates and other surfaces**, if available: a teammate row, or the same session in the desktop app,
   shows the engine's own row.

## Done when

The evidence file holds both sets of rows and an answer for each point of step 3. Every difference is either
accepted by the operator or filed as a fix to 54-01.
