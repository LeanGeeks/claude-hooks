# Task 52 — h02's installed checkout is out of step with origin and task 51

**Status:** todo · **Type:** ops · **Created:** 2026-11-26 · **Rev:** 1 · **Blocks:** 51-08 step 2 on h02

Found during a hyppie-flow attended sitting on 2026-11-26, while checking what WR-10 (the loop-side half
of task 51) depends on. All state below was measured at about 15:40 CET that day.

## Problem

Three copies of this repo have moved apart, and 51-08's "update each checkout and run `./install.sh --yes`"
assumes they haven't.

| Checkout | Relative to `origin/main` (`6d9d2e5`) |
|---|---|
| Workstation (anton-p16), `/data/sync/work/leangeeks-ai/claude-hooks` | 8 commits ahead, none pushed: task 51, `8271da2`..`f2bc45c` |
| h02, `~/.bin/claude-hooks`: the **installed** copy (listener, `amux-spawn`, questions MCP) | 1 ahead, 16 behind |

h02's one local commit is `08fc5de`, "fix(50): a hand edit made while a tool write is in flight is never
written over". It is the tool half of hyppie-flow Q-626, dispatched by that loop's PM tick 740, and it is
**installed and live** on h02. h02 has also an untracked `tasks/28_agent_runtime_telemetry/`, which was
not looked at.

### What goes wrong

1. **h02 lacks 50-02 (`0e2c8b8`), so a live PM tick reads `terminated`.**
   - The installed reducer keeps `terminated` latched after a `session_end`.
   - hyppie-flow reuses one handle, `hyppie-flow-pm-tick`, for every tick. Its lifecycle log
     (`~/.amux/spawn/hyppie-flow-pm-tick.lifecycle.jsonl`) has a `session_end` at seq 22 (2026-11-19T01:23Z),
     so every tick since derives `terminated` while it runs.
   - Observed on tick 741, 2026-11-26 14:30–14:32Z: the stored state was `running`, the tmux session
     existed, `amux_spawn_lib.tmux_has_session()` returned True, and yet `status --json` gave
     `state: terminated, active: false`. The iter-103 and HF-039 handles read correctly at the same moment.
   - hyppie-flow's `scripts/pm-tick-watchdog.sh` counts a PM tick as live only when it is `running` or
     `stuck`, and reaps one that is `idle` or `terminated` with `amux-spawn rm`. A tick still running at a
     `*/15` pass can therefore be removed mid-work, and a second one spawned. The PM's own sentinel check
     maps a session to its handle in the same way.
   - It has not been seen yet only because ticks have taken 1–3 minutes.
2. **The task numbers collide.** `08fc5de` adds `tasks/50_hand_edit_during_a_tool_write.md`, but `origin`'s
   task 50 is the epic driver.
3. **h02 can be neither reset nor merged without work.**
   - Updating h02 by reset or a fresh clone drops `08fc5de`, which is the live Q-626 fix.
   - A merge conflicts. `git merge-tree --write-tree` of (origin + task 51) against `08fc5de` gives conflicts
     in `.claude/hooks/questions_listen_lib.py` and `tests/test_unit_questions_store.py`. The rest
     (`questions_store.py`, `questions_git.py`, `docs/async-questions.md`, `shell/claude-questions`, the
     listen and git tests) merges by itself.
   - Both sides changed the listener: 51-03/51-04 added the cursor and reconcile, and the hand-edit fix
     re-reads before writing.

## Fix, in order

1. **Push task 51.** The operator pushes the workstation's 8 commits. Nothing deploys by itself; 51 takes
   effect at 51-08.
2. **Bring `08fc5de` onto `origin`.**
   - On a branch from `origin/main` (with 51), merge `08fc5de` and resolve the two conflicts so that both
     behaviours hold: the answer cursor and reconcile, and the re-read before a write.
   - Renumber its task file to the next free number (53; this task is 52).
   - Run the full suite, then push.
   - Merge rather than cherry-pick, so h02's `main` can fast-forward.
3. **Update h02**, as part of 51-08 step 2.
   - Fast-forward `~/.bin/claude-hooks` to `origin/main`. Before moving h02's `main` any other way, check
     that `08fc5de`'s change is on `origin`.
   - Then run `./install.sh --yes` and restart `claude-questions-listen`.
   - This also installs 50-02 on h02.
4. **Check the latch is gone.** During a live hyppie-flow PM tick, `amux-spawn status hyppie-flow-pm-tick
   --json` reads `running`.

## Done when

- `origin` has task 51 and the hand-edit fix, each under a task number of its own.
- h02 runs `origin`'s tip.
- A live PM tick on h02 reads `running`.
