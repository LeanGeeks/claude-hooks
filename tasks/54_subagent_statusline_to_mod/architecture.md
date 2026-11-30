# Epic 54 — Architecture

**Sources for the mod API.** The types and reference bundled with Claude Code 2.1.332's plugin-authoring
skill.

- The skill prints the path of its `types/claude-code.d.ts` when loaded.
- Once a session has loaded the mod, the same files sit under `plugins/agent-rows/.claude-plugin/types/`.
  That folder is git-ignored by the engine's own `.gitignore`.
- `grep` the types file for `AgentRow: AgentInfo`, `export type AgentInfo`, `export type AgentRequest`,
  `invalidate: (`, `env: {`.

Line numbers in the repo are as of `8c1c4c0`.

## 1. Layout in the repo

```
.claude-plugin/marketplace.json        # marketplace "claude-hooks", one entry
plugins/agent-rows/
  .claude-plugin/plugin.json           # { "name": "agent-rows", "version": "0.1.0", "description": … }
  hooks/hooks.json                     # { "modules": ["./register.ts"] }
  hooks/register.ts                    # the ui.render hook; thin
  hooks/rows.ts                        # pure: AgentInfo[] + env + now → { id → body }; no `$`
  hooks/names.ts                       # ports of provider inference and model-name normalization
  hooks/*.test.ts                      # claude plugin test
  README.md
```

`marketplace.json`:

```json
{
  "name": "claude-hooks",
  "owner": { "name": "leangeeks" },
  "plugins": [{ "name": "agent-rows", "source": "./plugins/agent-rows" }]
}
```

The install id is `agent-rows@claude-hooks`. No marketplace with that name is configured on the workstation
(checked 2026-11-30).

## 2. The hook (D1, R6)

```ts
on('ui.render', { component: 'AgentRow' }, async ($, e, next) => { … })
```

- **Pass through unchanged (`return next(e)`)** in two cases:
  - `e.surface !== 'terminal'`;
  - `e.props.kind !== 'local_agent'`.

  `subagent.py` decorated only `local_agent` rows, and the setting drove only the terminal list.
- **Otherwise:** build every decorated row's body together, then answer
  `next({ ...e, props: { ...e.props, body } })` for this row.
- **Inputs:**
  - the rows are `await $.agent.list()`, filtered to `e.props.rowIds` and `kind === 'local_agent'`, with this
    row's entry replaced by `e.props`, its freshest copy;
  - the width budget is `e.props.columns`, or 80 when it is absent, as today;
  - the environment comes from `await $.env.get(name)`.
- **Errors.** A thrown hook is skipped by the engine. Wrap the body in a try/catch that falls back to
  `next(e)`, so a bug shows the engine's row, not a blank one.
- **The row's `label` is model text.** Strip control characters other than SGR before putting it in `body`,
  as `subagent.py`'s truncation does today. Check what it actually does and match it.

### Column alignment across rows

`subagent.py` got all rows in one payload and padded every column to the widest cell. Here each row is asked
separately, at its own moment.

- `rows.ts` computes the widths from the full list on every call, so any two rows drawn from the same list
  agree.
- **Keep the last widths in module state.** When a call computes different ones (an elapsed time goes from
  `59s` to `1m00s`, a new agent appears), call `$.ui.invalidate('ui.render')` once. Every row is then asked
  again and redrawn with the new widths.
  - Check the exact signature in the types.
  - Invalidate only on a change, never on every call, or the rows loop.
- A reload resets module state. That costs at most one extra invalidate.

## 3. Cells

All of them are ported from `subagent.py` `build_rows` and its `format_*` helpers. These stay the same:

- **Order:** name, model · effort, ctx, state, cache, description.
- **Separator:** `_GAP`.
- **Colours:**
  - name cyan;
  - effort by level, `_EFFORT_COLORS`;
  - ctx green < 50 %, yellow < 80 %, red above;
  - state colours `_STATUS_COLORS`;
  - description dim.
- **Plain text** when `NO_COLOR` or `CC_STATUS_NO_COLOR` is set.
- **Truncation:** only the description truncates, with `…`, and is left out when fewer than 4 columns
  remain. The whole row is cut to the budget, measured in visible width.

| Cell | Source | Rule |
|---|---|---|
| name | `name` | Empty when absent; the column disappears when no row has one. **Verify in 54-02** that `AgentInfo.name` matches what the old payload's `tasks[].name` showed (`Explore`, `Explore-2`). |
| model | `lastRequest.model`, else `model` | `normalizeModelName(id, provider)`; `?` when there is neither. |
| effort | §4 | Appended as ` · <level>`. |
| ctx | `tokenCount` / `contextWindowSize` | `ctx NN%`, right-aligned across rows; `ctx ?%` when the window is absent or 0. |
| state | `status`, `startTime` | `completed` → `done`; `failed` and `killed` as themselves; anything else → elapsed since `startTime` (`format_elapsed`). As today, there is no end time, so a settled agent shows its outcome, not a frozen clock. |
| cache | §5 | The column disappears when no row has a value. |
| description | `label` | `label` already falls back to `description`. |

### Provider and model names

`names.ts` ports these from `statusline.py`, unchanged in behaviour:

- `_infer_provider_billing` (with `_is_ccr_token`);
- `_normalize_model_name`;
- whatever these two call.

They read `ANTHROPIC_BASE_URL` and `ANTHROPIC_AUTH_TOKEN` through `$.env.get`. The token is used only for its
`ccr-` prefix test. It is never logged, stored or put in a row.

**Parity.** `statusline.py` keeps its own copies for the main line. To stop the two drifting, the cases live
once, in `.claude/statusline/fixtures/model_names.json`:

```json
[ { "base_url": "…", "token": "…", "model": "…", "provider": "…", "label": "…" } ]
```

- A Python test feeds the cases to `statusline.py`. A mod test feeds them to `names.ts`.
- **If a mod test cannot read a repo file:**
  - put the cases in `hooks/model-names.cases.ts`;
  - add a Python test that parses that file's JSON literal and asserts it equals the fixture.
- Seed the fixture with every case `test_ccr_quota.py`, `test_glm_quota.py` and `test_subagent.py` already
  assert for these functions.
- Tokens in the fixture are fake: `ccr-test`, `not-ccr`.

## 4. Effort (D3)

| Agent state | Shown |
|---|---|
| Provider is not `claude` (as `names.ts` infers it) | nothing: today's rule; a provider that ignores the parameter must not appear to honour it |
| Has `lastRequest`, which has `effort` | `lastRequest.effort`: what the request carried |
| Has `lastRequest`, without `effort` | nothing: none was sent |
| No `lastRequest` yet, `effort` set | `effort`: what is set for it (its definition or the call) |
| No `lastRequest` yet, no `effort` | nothing |

- A numeric effort is shown as the number, uncoloured. A level is coloured as today.
- There is no `~` and no inference. The session effort, the catalogue defaults (`_EFFORT_CAPABLE`,
  `_EFFORT_INCAPABLE`) and the `high` fallback are not ported.
- Because of that, `statusline.py`'s `write_session_effort_state` loses its only reader and is removed in
  54-04.

## 5. Cache (D3)

From `lastRequest` (`at` in ms, `cacheTtl` `'5m' | '1h'`) and `now = await $.clock.now()`:

| Case | Cell | Colour |
|---|---|---|
| No `lastRequest` | empty | — |
| `cacheTtl` set, `left = at + ttl − now > 0` | `warm <left>` | green; yellow within the last tenth of the TTL, never less than 1 min |
| `cacheTtl` set, `left ≤ 0` | `cold <now − at>` | dim |
| No `cacheTtl` | `idle <now − at>` | dim |

- Ages and the age's right-alignment are formatted as `subagent.py` formats them.
- **The transcript reading is not ported:** the agent transcript path, `cohort_ttl`, `read_cache_ttl`,
  `last_activity_epoch` and `detect_cache_ttl`.
- **Known difference.** `at` is when the request was sent; the old clock was the transcript's last write.
  - The docs count the TTL from `at`, so the new countdown is the correct one.
  - Idle ages read a little longer than before.
- **Known limit, from the types.** A progress-summary request that reads the same prompt renews the cache
  without showing in `lastRequest`. So `cold` can be shown while the cache is in fact warm. Document it in
  the README; 54-02 notes whether it is seen.

## 6. Installer (R1, R3, R4)

### Where the mod sits

- **It belongs to the existing statusline feature.** `--yes` replays the recorded manifest, and a new feature
  id would not be in any existing manifest.

### Writing `settings.json`

- **`build_and_write_settings` reads `~/.claude/settings.json` once** (`install.sh:2697`) and writes it back
  at the end (`:2796`).
- `claude plugin install` and `claude plugin marketplace add` write the same file (`enabledPlugins`, the known
  marketplaces). Run between the read and the write, their changes would be overwritten.
- **So every `claude plugin` call runs after `build_and_write_settings` returns**, in a step of its own.
- In the merge, delete `.subagentStatusLine` on every install, whether or not the statusline feature is
  selected. Only that feature ever wrote it.

### The install step

Runs when the statusline feature is selected.

1. `CLAUDE="${CLAUDE_BIN:-claude}"`. If it is not executable, warn that agent rows stay at the engine default.
   The summary says "not installed".
2. **Marketplace:**
   - absent → `"$CLAUDE" plugin marketplace add "$SCRIPT_DIR" --scope user`;
   - present with a different source path (the checkout moved) → remove it, then add it;
   - present with this path → nothing.
   - Read the current state from `claude plugin marketplace list` (use `--json` if it exists; check
     `--help`).
3. **Plugin:**
   - not installed → `"$CLAUDE" plugin install agent-rows@claude-hooks --scope user`;
   - installed → nothing.
   - Check `claude plugin list`.
4. `rm -f "$GLOBAL_STATUSLINE_DIR/subagent.py"`.
5. Stop copying `subagent.py` (`install.sh:196-205`). Drop `SUBAGENT_STATUSLINE_INSTALLED` and its summary
   lines (`:4628-4631`). The summary reports the plugin instead.
6. **Failure handling:** a failed `claude plugin` call warns and continues. It never fails the install and
   never restores the settings backup (that would undo the key removal).

### Uninstall

When the statusline feature is uninstalled:

- after the settings write: `"$CLAUDE" plugin uninstall agent-rows@claude-hooks`, then
  `"$CLAUDE" plugin marketplace remove claude-hooks`;
- `subagentStatusLine` stays in `UNINSTALL_SETTINGS_KEYS` (`:258`), so old installs are cleaned too.

### Other places

- **The installer's "Other settings preserved" listing** (`:4744`) still names `.subagentStatusLine` in its
  `del(...)`. Leave it: the line lists, it does not write.
- **Other copies of the feature description:** grep `install.sh` and `tests/test_installer_*.py` for
  `statusline` and `subagent`. Update any feature-description text that names `subagent.py`.

## 7. Tests

- **`rows.ts` is pure, so most cases are plain unit tests in `hooks/rows.test.ts`:** layout, widths, every
  effort and cache row of §4 and §5, colours on and off, truncation.
  - Port every `test_subagent.py` case that still applies.
  - List the ones dropped, and why, in the 54-01 report.
- **`hooks/register.test.ts` mounts `AgentRow` with props** through `claude-code/testing`'s `$.ui.mount`; see
  the skill's `examples/menu.test.tsx`. It covers:
  - the pass-through cases;
  - one decorated row;
  - the fallback on a thrown error;
  - the invalidate-on-width-change rule.

  If `$.agent.list`, `$.env.get` or `$.clock.now` cannot be stubbed in the harness, inject them into a
  factory and say so in the report.
- **`tests/test_plugin_agent_rows.py`** (a `unittest`, so `run_all_tests.py` picks it up):
  - runs `claude plugin validate plugins/agent-rows`, `claude plugin validate .` (the marketplace) and
    `claude plugin test plugins/agent-rows`;
  - is `skipTest` with a reason when `claude` is not on `PATH`;
  - also runs the Python side of the parity fixture (§3).
- **`tsc` is not installed on the workstation.**
  - If `npx --no-install tsc` works, run `tsc -p plugins/agent-rows` once the types are laid.
  - Otherwise `claude plugin validate` is the type gate; say so.
  - Do not add a Node dependency to the repo.
- **Installer tests:** use the `CLAUDE_BIN` seam with a stub script that appends its argv to a file and answers
  `list` from a fixture. Cover:
  - fresh install;
  - re-install (no duplicate add or install);
  - a moved checkout (remove, then add);
  - `claude` missing (warns, install succeeds);
  - migration (an old `subagentStatusLine` key and `subagent.py` are removed);
  - uninstall;
  - ordering: the stub records that the settings file already lacks `subagentStatusLine` when it is first
    called.
