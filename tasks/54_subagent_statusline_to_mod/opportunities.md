# Epic 54 — Opportunities (record, do not build)

Each task appends what it finds, with the field or API that makes the idea possible. Nothing here is in scope
for epic 54 (brd D4).

- **Cost per agent** (`AgentInfo.cost`, `usage[]`): a `$x.xx` cell for API-billed providers. Today only the
  main line shows cost.
- **Nesting** (`parentId`): indent or mark agents spawned by agents.
- **Teammate rows** (`kind: 'in_process_teammate'`): decorate them too.
- **A context sparkline** from `tokenSamples` (16 readings, about 5 s apart).
- **Requested vs sent effort:** mark a capped effort when `effort` ≠ `lastRequest.effort`.
- **Hiding idle or finished rows** with `isHidden`.
- **The main status line** as a `StatusLine` hook with `$.session.usage()`. It is not deprecated, so there is no
  pressure.

Found in 54-01:

- **Columns that stay aligned across nesting** (`parentId`, `AgentRow.columns`): a nested row's connector
  takes two columns a level, so its cells sit two columns right of a top-level row's. Padding each row by
  its depth would line every column up. Today's `subagent.py` has the same offset.
- **`waiting` and `idle` as states** (`AgentInfo.status`): a subagent waiting on something shows a running
  clock today; the status could say so instead.
- **One `$.agent.list()` per redraw, not per row:** every row asks for the whole list, so N rows make N
  calls every five seconds. A module-level cache keyed by `$.clock.now()` to the second would cut that to
  one; it was left out to keep the port straight.
- **OSC 8 links in the body** (`AgentRow.body` draws them): the name could link to the agent's transcript
  or worktree (`cwd`).
- **The provider rule for effort behind a router** (P0-7): an agent on a Claude model through
  claude-code-router shows no effort, though the request carried one. `lastRequest.model` names the
  model that answered, which could decide this per agent instead of per session.

Found in 54-03:

- **A real `claude plugin` round trip in a sandbox.** `HOME=<tmp> CLAUDE_CONFIG_DIR=<tmp>/.claude claude plugin
  marketplace add <checkout>` and `plugin install` work against a throwaway config, so a skippable
  (needs-`claude`) installer test could check the stub's fixture shapes against the real CLI on every run,
  catching a format change in a future Claude Code release. Left out: it adds a second place that writes
  plugin state, and invariant 2 makes agents wary of it.
- **`claude plugin install --marketplace <path>`** adds the marketplace and installs in one call; the
  installer keeps two calls so a moved checkout can be detected and repaired.
- **`install.sh --uninstall` when the mod was never installed** prints two warnings (the plugin and
  marketplace are absent). Reading the list first, as the install path does, would make it silent.
