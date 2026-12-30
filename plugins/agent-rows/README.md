# agent-rows

A Claude Code mod that draws each subagent's row in the terminal's agent list
with its model, the effort it is known to run at, its context use, its state,
how much prompt-cache life it has left, and what it is doing:

```
Explore-2   Opus · high   ctx 38%   1m12s   warm 4m   searching for callers
            Sonnet        ctx  5%      5s             reading
```

It replaces the `subagentStatusLine` setting and `.claude/statusline/subagent.py`,
which Claude Code 2.1.332 deprecates in favour of mods. It is a TypeScript port of
that script: one `ui.render` hook on `AgentRow` (`hooks/register.ts`), the cells in
`hooks/rows.ts`, and the provider and model-name rules of `statusline.py` in
`hooks/names.ts`.

## The cells

In this order, separated by three spaces. Every column is padded to the widest
cell in the list, so the rows line up. Only the description is cut to fit,
with `…`, and it is left out when fewer than 4 columns remain.

| Cell | Shows | Colour |
|---|---|---|
| name | What SendMessage addresses the agent by (`Explore-2`). The column is dropped when no agent has a name. | cyan |
| model · effort | The model of the agent's last request, else its own model, as `statusline.py` names it (`Opus`, `GLM-5.1`); `?` when there is none. The effort follows as ` · <level>` when it is known (below). | the effort level's colour: low blue, medium green, high yellow, xhigh magenta, max red; none for a numeric effort |
| ctx | Tokens used as a share of the context window, `ctx NN%`, right-aligned; `ctx ?%` when the window is unknown. | green under 50 %, yellow under 80 %, red above; dim when unknown |
| state | Time since the agent started (`45s`, `1m12s`, `2h05m`) while it runs; `done`, `failed` or `killed` once it settles. | dim while running; green for done, red for failed and killed |
| cache | The prompt cache behind the agent's last request (below). The column is dropped when no agent has made a request. | below |
| description | The agent's latest progress summary, else the description of its task. Line breaks and control characters are removed. | dim |

Set `NO_COLOR` (any value) or `CC_STATUS_NO_COLOR=1` for plain text.

Only terminal rows of subagents (`local_agent`) are drawn by the mod. Teammate
rows, and the desktop app, VS Code and mobile, keep Claude Code's own rows.

### Effort: only what is known

| The agent | Effort shown |
|---|---|
| The provider is not Claude (inferred from `ANTHROPIC_BASE_URL` and `ANTHROPIC_AUTH_TOKEN` as the main status line does) | none |
| Has made a request, and the request carried an effort | the effort that request carried |
| Has made a request, and the request carried none | none |
| Has made no request yet, and an effort is set for it (its definition's or the call's) | the effort set for it |
| Has made no request yet, and no effort is set for it | none |

There is no guessing: no `~` for an inherited level, no session effort, no model
default, no `high` fallback. An empty cell means the effort is not known.

### Cache

From the agent's last request: when it was sent, and the cache lifetime it
reported (`5m` or `1h`).

| The last request | Cell | Colour |
|---|---|---|
| None yet | empty | |
| Reported a lifetime that has not run out | `warm <time left>` | green; yellow in the last tenth of the lifetime, and never for less than its last minute |
| Reported a lifetime that has run out | `cold <time since the request>` | dim |
| Reported no lifetime | `idle <time since the request>` | dim |

The lifetime counts from when the request was sent, as Claude Code counts it. With
the `session-hud` mod loaded, a ping it sends to keep the agent's cache warm counts
as a use too, so the cell stays `warm`; the row reads that from `session-hud`'s state.

**Known limit.** A progress-summary request that reads the agent's prompt
renews its cache without becoming its last request. So a row can read `cold`
while the cache is in fact still warm.

## How it is installed

`./install.sh` installs it with the statusline feature, from the marketplace in
this repository (`.claude-plugin/marketplace.json`, marketplace `claude-hooks`,
plugin `agent-rows@claude-hooks`).

That marketplace is this folder, and its entry is a relative path, so Claude
Code reads the mod straight from the checkout rather than from a copy. An edit
here reaches a session on `/reload-plugins` or a restart, with no reinstall. It
also means the installed mod is whatever the checkout has checked out: work on
the mod belongs on a branch or in a worktree.

## Trying it

For one session only, without installing anything:

```
claude --plugin-dir plugins/agent-rows
```

Spawn a subagent and open the agent list. Where `subagentStatusLine` is still
set, the mod's row replaces that command's row in this session.

## Checking it

```
claude plugin validate plugins/agent-rows
claude plugin validate .
claude plugin test plugins/agent-rows
```

`python3 tests/run_all_tests.py` runs the three (`tests/test_plugin_agent_rows.py`),
skipping them with a note when `claude` is not on `PATH`. It also holds
`statusline.py` to the model-name cases in
`.claude/statusline/fixtures/model_names.json`. `hooks/model-names.cases.ts`
carries the same cases for `names.test.ts`; change both together.
