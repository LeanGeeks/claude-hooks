# 54-02 — Side-by-side check: evidence

**Status: evidence gathered; awaiting the operator's acceptance of the differences below.**

The orchestrator gathered this on 2026-11-30, from 17:03 to 17:20 (+04), on the operator's request ("drive the checks
using `amux-spawn`"). It is the operator's to accept: 54-02's "Done when" asks for every difference to be
accepted or filed as a fix to 54-01.

## Setup

- Claude Code 2.1.332, Opus 5.5 at high effort (the harness default; neither session pinned a model).
- This checkout at `73efb83`. The project `.claude/settings.json` still sets `subagentStatusLine`.
- Two sessions, spawned detached with `amux-spawn spawn … --dir <checkout>`, window 200×50:
  - **old:** `claude-hooks-e54old`, no plugin flag, so rows come from `subagent.py`;
  - **new:** `claude-hooks-e54new`, with `--plugin-dir=<checkout>/plugins/agent-rows`, so rows come from the
    mod.
- **The same prompts in both:**
  - round 1: two `Explore` and one `general-purpose` with `effort: "low"`;
  - round 2: the same mix, with longer read-only work;
  - round 3: a `general-purpose` "Sleeper" running `bash -c 'sleep 420'`, plus an `Explore` reader;
  - then one more `Explore` added mid-run.
- **Capture:** `tmux capture-pane -p -e`, every 5 s for 150 s in round 2 (raw logs:
  `/tmp/e54-02/panel-e54{old,new}.log`), plus spot captures.
- No agent definition in the project or in `~/.claude/agents` pins an effort. The `effort: "low"` set on
  the Agent call stands in for that case.

## Rows, side by side

Round 2, 3 agents, colours stripped:

```
old 17:10:39  ◯ Opus · ~high   ctx 35%   1m59s   warm 4m   Reading epic_driver_lib.py   (round-1 agent, still running)
              ◯ Opus · ~high   ctx 13%     57s   warm 4m   Reading bash_command_parser.py
              ◯ Opus · ~high   ctx  8%     56s   warm 4m   Reading install.sh lines 401-800
              ◯ Opus · low     ctx  6%     55s   warm 4m   Reading statusline.py in chunks
new 17:10:44  ◯ Opus · high   ctx 13%   1m02s   warm 4m   Reading epic_driver_lib.py
              ◯ Opus · high   ctx 10%   1m01s   warm 4m   Reading install.sh lines 401-800
              ◯ Opus · low    ctx  6%     59s   warm 4m   Reading subagent.py
```

Colours, from the raw escapes, are byte-identical in the two sessions:

- model · effort: yellow (`33`) for `high`, blue (`34`) for `low`;
- ctx: green (`32`) under 50 %;
- state: dim (`2`);
- `warm`: green;
- description: dim;
- separators: `38;5;246`.

## Step 3, point by point

| Point | Result |
|---|---|
| **Name column** | **Same.** Neither session shows a name column. For these agents `AgentInfo.name` is absent, and so was the old `tasks[].name`. The `Explore` / `Explore-2` names did not appear in either. |
| **Model** | **Same:** `Opus` in every row of both. |
| **ctx** | **Same source and format.** Both read the engine's `contextWindowSize`, and the values track each other (e.g. 17:11:04 old `20%`/`14%`, new `19%`/`13%` for the same tasks at slightly different progress). Right-alignment is the same. |
| **State (running)** | **Same:** elapsed `NNs` / `NmNNs`, right-aligned. |
| **Effort** | **As D3 intends.** Old shows `~high` (inherited) and new shows `high` (the level sent). An agent added mid-run shows **nothing** in new before its first request (`◯ Opus          ctx  0%      0s             Read docs`), where old shows `~high`. The `effort: "low"` agent shows `low` in both. **No `~` anywhere in new.** |
| **Cache: warm** | **Same:** `warm 4m` → `3m` → `2m`, counting down from the last request. |
| **Cache: `cold` while still working** (the §5 progress-summary limit) | **Not seen.** Working readers stayed `warm` in both throughout. No cache passed 5 min without a request during the run. |
| **Alignment across rows** | **Holds.** At the `59s` → `1m00s` rollover, new at 17:10:44 drew `1m02s` / `1m01s` above a right-aligned `  59s`, then widened. An added agent's row lines up at once. One small lag: after a short agent left, new kept the wider ctx padding (`ctx  2%`) about 12 s longer than old did (difference **D-4**). No flicker or repeated redraw was seen. |
| **Narrow terminal** | **Same.** At 70 and 55 columns only the description truncates, with `…`. At 45 it is dropped and the other cells stay whole, in both. |
| **Teammates, other surfaces** | **Not checked.** No teammate or desktop/VS Code session was available to the orchestrator. Covered only by the mod's pass-through tests. |

## Differences for the operator

### D-1 — An agent waiting on background work: old `done`, new a frozen clock (**decision needed**)

- **What happened.** The Sleeper's `sleep 420` was moved to the background by Claude Code after about 3 min.
  The agent ended its turn at 13:16:57Z with "waiting on its own background work".
- **Old** showed `done`. Its payload's status is the engine's `taskStatus`, which is `completed` for "a
  subagent that ended its turn, whatever still holds it".
- **New** shows an elapsed clock, because it reads `AgentInfo.status`, which is `waiting` here. Architecture
  §3 names `status`, and `rows.ts` maps anything but completed/failed/killed to elapsed. The clock is
  **stale**:
  - frozen at `4m26s` from 17:18:36 to 17:18:56;
  - `5m07s` at 17:19:20, when the true elapsed was about 5m30s.

  The engine stops asking for a resting agent's row, so the mod's time does not advance. `$.ui.invalidate` has
  no periodic form; its `loop` argument only scopes `tool.offer`.
- **Options:**
  - **(a) Show the word for `waiting` (and `idle`)**, as `failed`/`killed` are shown. It is truthful (the agent
    is not done) and needs no ticking. A small 54-01 fix. **Recommended.**
  - (b) Read `taskStatus` instead: a straight port that shows `done`, as old did. The clock problem goes away,
    but the cell says `done` for an agent that still holds work.
  - (c) Accept the frozen clock as is.

### D-2 — Cache before the agent's first write: old `warm`, new `idle` (accept, or file a fix)

- **The case.** The Sleeper's first request only read the cache (23,231 tokens read, 0 written), and the agent
  had never written.
- The types say `cacheTtl` is "absent where it neither read nor wrote, or no lifetime was reported; when it only
  read, what the agent's last write was given". So the engine gave no lifetime.
- **New** showed `idle 19s` … `idle 2m`. **Old** showed `warm 4m`, inferring a TTL from the session's
  transcripts.
- The cache really was warm, so new under-reports here. It does not claim anything false: `idle` is the age
  with no claim about the cache, which is what architecture §5 prescribes. Once the agent's next request
  wrote, new showed `warm 3m`, matching old.
- **Recommended:** accept it (D3, "never show information we do not have"). Note it in the mod's README beside
  the progress-summary limit.

### D-3 — The engine writes `plugins/agent-rows/tsconfig.json` (**decision needed**)

- Loading the mod with `--plugin-dir` wrote two things:
  - `plugins/agent-rows/.claude-plugin/types/` (git-ignored by its own `.gitignore`, as architecture §1
    expected);
  - `plugins/agent-rows/tsconfig.json`, which is **untracked and not ignored**. Its content is
    `{ "extends": "./.claude-plugin/types/tsconfig.json" }`.
- After 54-05 the mod is read live from this checkout, so every session that loads it leaves this file in
  `git status`.
- **Options:**
  - **(a) Commit it** (editor and `tsc` support once the types are laid). **Recommended.**
  - (b) Add it to a `.gitignore` under `plugins/agent-rows/`.

### D-4 — Width lag when a row leaves (accept)

The padding shrinks a few seconds to about 12 s after a row disappears, later than in old. It is cosmetic,
and it settles without a loop. **Recommended:** accept it.

## Side effects of the check

- Nothing was installed. No `install.sh`, `claude plugin install`, `marketplace add` or `enable` was run;
  `--plugin-dir` is per session (invariant 2).
- All agents were read-only, apart from the Sleeper's `sleep`. No repo file changed, except the
  engine-written `tsconfig.json` and `types/` above.
- The `←` hint opened a "Background this session?" dialog, not an agent list. It was cancelled with one Esc,
  and nothing was backgrounded.
- Both sessions were reaped with `amux-spawn rm` after the Sleeper finished.

## Operator sign-off

- [ ] D-1: (a) / (b) / (c)
- [ ] D-2: accept / fix
- [ ] D-3: (a) commit / (b) ignore
- [ ] D-4: accept / fix
- [ ] Teammate and other-surface rows: accept them as unchecked, or check them yourself.
