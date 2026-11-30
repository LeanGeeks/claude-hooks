# Epic 54 — Move the per-subagent status line from `subagentStatusLine` to a mod — BRD

Facts below were checked against the code and Claude Code 2.1.332 on 2026-11-30.

## 1. Problem

Claude Code 2.1.332 prints this warning at every launch:

```
subagentStatusLine is deprecated in favor of mods and will stop working in a future release
```

What sets the key today:

- `install.sh` (the statusline feature) copies `.claude/statusline/subagent.py` to `~/.claude/statusline/`
  (`install.sh:197`). It then merges `subagentStatusLine` into `~/.claude/settings.json`
  (`install.sh:2773`).
- The project's own `.claude/settings.json:311` sets the key as well, pointing at the checkout's `subagent.py`.

When support is removed, agent-panel rows go back to the engine's default rendering, with no error.

**Out of scope:** the main `statusLine` command (`statusline.py`). It is not deprecated, and its output must
not change (except that it stops writing a file only `subagent.py` read; see D3).

## 2. Decisions

The operator made these on 2026-11-30. Each is locked as Phase 0 in [state.md](./state.md).

- **D1 — Port `subagent.py` to TypeScript as a native mod.** It hooks `ui.render` on `AgentRow`. No shelling
  out to Python from the hook.
- **D2 — Ship it through a marketplace in this repo**, installed from the checkout's folder, not copied.
  - Claude Code reads a folder marketplace with a relative `source` straight from that folder. An edit to the
    checkout reaches a session on `/reload-plugins` or a restart, with no reinstall.
  - This is unlike the rest of `install.sh`, which copies files into `~/.claude`. The installed mod follows
    whatever the checkout has checked out.
- **D3 — Never show information we do not have.**
  - An effort level is shown only when it is known: the level the agent's last request carried, or, before
    its first request, the level set for the agent.
  - No "inherited" mark (`~`) and no guessed level: no session effort, no model catalogue default, no `high`
    fallback.
  - When the effort is unknown, the cell is empty.
  - This deliberately changes today's behaviour (`Opus · ~high`). It applies to every cell: the cache cell is
    blank when nothing is known, and ctx shows `?` when the window is unknown, as today.
- **D4 — A straight port otherwise.**
  - Same cells, order, colours, column alignment and truncation.
  - New ideas go in [opportunities.md](./opportunities.md) and are not built in this epic.

## 3. Requirements

- **R1.** No `subagentStatusLine` warning at launch on a machine where `./install.sh --yes` has run.
- **R2.** Terminal agent-panel rows show name, model · effort, ctx, state, cache and description, laid out as
  today (except D3).
- **R3.** `./install.sh --yes` on an existing machine installs the mod and removes the old key and script
  with no other step.
  - `--yes` replays the recorded feature manifest, so the mod must belong to the statusline feature, not a new
    feature.
- **R4.** Uninstalling the statusline feature removes the plugin and the marketplace.
- **R5.** The mod's tests run in `tests/run_all_tests.py`. When the `claude` CLI is absent they are skipped
  with a visible note; they are not passed silently.
- **R6.** Teammate rows, and every surface other than the terminal (desktop, VS Code, mobile), keep the
  engine's own rendering, as with `subagentStatusLine` today.

## 4. Non-goals

- Cost per agent, nesting, teammate rows, sparklines: see [opportunities.md](./opportunities.md).
- Moving the main status line to a `StatusLine` hook.
- Publishing the marketplace on GitHub for other people.
