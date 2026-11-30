
# Implementation Report - 54-01 The `agent-rows` mod and its marketplace entry

## Summary

Ported `.claude/statusline/subagent.py` to a TypeScript mod at `plugins/agent-rows/`: one `ui.render` hook on
`AgentRow` (`register.ts`), the pure cell builder (`rows.ts`) and the ports of `statusline.py`'s provider
inference and model-name normalization (`names.ts`). The effort rule (D3 / §4) and the cache cell (§5) follow
the architecture. A repo-root `.claude-plugin/marketplace.json` lists the mod. The provider/model-name cases
live once in `.claude/statusline/fixtures/model_names.json`, and both implementations are held to them.
`tests/test_plugin_agent_rows.py` runs validate, the mod tests and the Python half of the parity check from
`run_all_tests.py`.

## Files Created

- `.claude-plugin/marketplace.json`: marketplace `claude-hooks`, one entry `agent-rows` → `./plugins/agent-rows`.
  It has a `description` beyond architecture §1's JSON (see Decisions).
- `plugins/agent-rows/.claude-plugin/plugin.json`: `agent-rows` 0.1.0. It has an `author` (see Decisions).
- `plugins/agent-rows/hooks/hooks.json`: `{ "modules": ["./register.ts"] }`.
- `plugins/agent-rows/hooks/register.ts`: the hook (§2).
- `plugins/agent-rows/hooks/rows.ts`: the cells (§3–§5). It is pure and takes `now`; it uses no `$`.
- `plugins/agent-rows/hooks/names.ts`: ports of `_is_ccr_token`, `_infer_provider_billing`,
  `_strip_vendor_prefix` and `_normalize_model_name`. Each has a `// Mirrors statusline.py …` comment.
- `plugins/agent-rows/hooks/model-names.cases.ts`: the fixture's cases as a JSON literal, for `names.test.ts`.
  The fallback of §3 was needed: a mod test runs with no filesystem.
- `plugins/agent-rows/hooks/names.test.ts`: 27 tests (the 24 parity cases, billing, the `ccr-` prefix).
- `plugins/agent-rows/hooks/rows.test.ts`: 49 tests (the `test_subagent.py` ports, plus §4, §5, layout,
  sanitizing and robustness).
- `plugins/agent-rows/hooks/register.test.ts`: 12 tests through `$.ui.mount`.
- `plugins/agent-rows/README.md`: the cells, the effort table, the cache table and its known limit, live
  reading from the checkout (D2), `claude --plugin-dir plugins/agent-rows`, and how to check it.
- `.claude/statusline/fixtures/model_names.json`: 24 parity cases (see "Parity fixture").
- `tests/test_plugin_agent_rows.py`: 10 tests in 3 classes (see Verification).
- `agents_output/54-01_implementation_report.md`: this report.

## Files Modified

- `tests/run_all_tests.py`: registered `"plugin_agent_rows": "test_plugin_agent_rows"` in `TEST_MODULES`, so
  the full run includes the new test.
- `tasks/54_subagent_statusline_to_mod/opportunities.md`: appended five opportunities under "Found in 54-01".

**Pathspec for the commit:**

```
.claude-plugin/marketplace.json
plugins/agent-rows/
.claude/statusline/fixtures/model_names.json
tests/test_plugin_agent_rows.py
tests/run_all_tests.py
tasks/54_subagent_statusline_to_mod/opportunities.md
agents_output/54-01_implementation_report.md   (git add -f: agents_output/ is git-ignored)
```

Plus the epic folder and stub, as state.md's log says (`tasks/54_subagent_statusline_to_mod.md`,
`tasks/54_subagent_statusline_to_mod/`). `tasks/50_epic_driver/50-12-evidence-reconstructed.md` was already
modified when I started. It belongs to another epic, and I did not touch it.

`plugins/agent-rows/.claude-plugin/types/` does not exist. No session has loaded the mod from a folder it
watches, and neither `claude plugin validate` nor `claude plugin test` writes it. If one appears later, the
engine's own `.gitignore` ignores it.

## Verification

- **Compile/import:** PASS. `python3 -m py_compile tests/test_plugin_agent_rows.py`; the module imports under
  `run_all_tests.py`.
- **TypeScript (`tsc`, §7):**
  - `npx --no-install tsc` is not available.
  - I ran `tsc` 5.9.3 that already sits in another project's `node_modules`
    (`/data/sync/work/activecdn/acdn-backoffice/node_modules/typescript/bin/tsc`), with
    `node <that tsc> -p /tmp/54-01/tsconfig.json`. That tsconfig is outside the repo: the header's options,
    the skill's `types/claude-code.d.ts` and `plugins/agent-rows/hooks/*.ts`. Result: exit 0, no errors.
  - A probe file with two deliberate type errors failed as expected (exit 2), so the check is real. It was
    deleted afterwards.
  - Nothing was added to the repo: no Node dependency and no tsconfig. In the standing tests,
    `claude plugin validate` is the type gate, as §7 provides.
- **`claude plugin validate plugins/agent-rows`:** exit 0, "Validation passed". Also passes with `--strict`.
  - The plugin-directory section still lists LICENSE_MISSING and a README "install line" note. Those are
    publishing checks; publishing is a brd §4 non-goal, and they do not change the result.
  - It reports hooks `ui.render{component=AgentRow}`; calls `$.agent.list, $.clock.now, $.env.get,
    $.ui.invalidate`; env reads `ANTHROPIC_AUTH_TOKEN, ANTHROPIC_BASE_URL, CC_STATUS_NO_COLOR, NO_COLOR`; env
    writes nothing.
- **`claude plugin validate .`:** exit 0, "Validation passed" (marketplace plus the plugin's hooks). Also passes
  with `--strict`.
- **`claude plugin test plugins/agent-rows`:** 88 pass, 0 fail, across 3 files (names 27, rows 49, register 12).
- **Mutation checks on `register.ts`** (cp backup, restored, `cmp` confirmed):
  - Rethrowing from the catch fails "a throw falls back to the engine row".
  - Invalidating on every call fails "rows are asked again only when the column widths change".
- **Hooks suite** (`python3 tests/run_all_tests.py`, foreground):
  - before: Ran 3286 tests, OK (skipped=2), at the start of this task;
  - after: Ran 3296 tests, OK (skipped=2), exit 0. That is +10, all `test_plugin_agent_rows`, all ok.
  - The new module adds 10 tests. With `claude` on PATH, all 10 run.
  - With `claude` absent (`PATH=/usr/bin:/bin`), 4 are skipped with the visible reason
    `claude CLI not on PATH: agent-rows mod validate/test NOT run`. The manifest check and the parity tests
    still run (R5).
- **Statusline suites:** 205, all OK, unchanged: `test_additional_vendor_pricing` 17, `test_cache_freshness` 50,
  `test_ccr_quota` 26, `test_cost_engine` 10, `test_deepseek_pricing` 12, `test_glm_quota` 40,
  `test_hardening` 15, `test_subagent` 35. `statusline.py` is not modified (invariant 3).
- **Installed (install.sh --yes re-run):** no, by invariant 2.
- **Live check:** none. No `claude --plugin-dir` session was driven. The rows on a real agent panel are 54-02's
  side-by-side check.

### Nothing touched the live installation (invariants 2 and 5)

- Nothing ran `./install.sh` in any form, `claude plugin install`, `claude plugin marketplace add` or
  `claude plugin enable`. The only `claude` subcommands run were `--version`, `plugin --help`,
  `plugin test --help`, `plugin validate --help`, `plugin validate` and `plugin test`.
- Nothing was written to `~/.claude/settings.json`. Its mtime is still 2026-11-27 20:40.
- Nothing was written to `~/.claude/dev-mods/`. This session's folder there,
  `~/.claude/dev-mods/a53f7df8-87ce-4b08-81b0-3b69d39dc5a6/`, is empty. The engine created it when the skill
  loaded.
- The project `.claude/settings.json` is untouched and still sets `subagentStatusLine`.

## `test_subagent.py`: every case, ported or dropped

Ported tests are in `plugins/agent-rows/hooks/rows.test.ts` unless noted. Each port carries the Python name in
its title.

**EffortChainTest**

| Case | Outcome |
|---|---|
| `test_agent_pinned_effort_is_not_marked_inherited` | Ported: "agent-pinned effort is shown unmarked". `effort: 'max'` → `Opus · max`, no `~`. |
| `test_session_effort_wins_when_agent_pins_nothing` | Dropped: the session effort is not read (D3, §4). Replaced by "no effort known shows none", which asserts a blank effort. |
| `test_catalogue_default_used_without_session_effort` | Dropped: the catalogue defaults are not ported (§4). The same replacement covers `claude-opus-4-7`. |
| `test_falls_back_to_high_when_catalogue_has_no_default` | Dropped: there is no `high` fallback (§4). The same replacement covers `claude-opus-4-6`. |
| `test_invalid_agent_effort_is_ignored` | Ported: `'turbo'` → no effort. It was `~high` before, which would now be a guess. |
| `test_models_without_effort_capability_get_none` | Reshaped. The capability table is gone, so the case becomes "a model without effort shows none": a Haiku request that carried no effort shows none. The GLM half becomes "a provider other than claude shows no effort (P0-7)", run under a z.ai URL and under a `ccr-` token. |
| `test_unknown_claude_model_assumed_effort_capable` | Reshaped: an unknown Claude model (`claude-opus-9`) shows the effort its request carried. There is no capability guess left to test. |
| `test_context_suffix_does_not_defeat_lookup` | Ported: `claude-opus-4-7[1m]` → `Opus · xhigh`. The suffix stripping is also in the parity fixture. |

**SessionEffortCacheTest** (dropped as a class: the mod reads no session-effort file, D3 / §4)

| Case | Outcome |
|---|---|
| `test_effort_is_inherited_from_the_main_status_line` | Dropped: there is no inheritance. |
| `test_cache_is_scoped_per_session` | Dropped: there is no session file. |
| `test_agent_pinned_effort_beats_the_cache` | Dropped. Its remaining assertion (a pinned effort shows unmarked) is the ported `test_agent_pinned_effort_is_not_marked_inherited`. |

**LayoutTest** (all ported)

| Case | Outcome |
|---|---|
| `test_named_and_unnamed_agents_stay_column_aligned` | Ported. Cross-row alignment through the hook is also covered in `register.test.ts` ("the other row of the same list lines up with the first"). |
| `test_name_column_disappears_when_no_agent_has_a_name` | Ported. |
| `test_settled_agents_show_outcome_not_a_running_clock` | Ported. |
| `test_running_agent_shows_elapsed` | Ported. |
| `test_row_never_exceeds_the_column_budget` | Ported, with the same widths 10–200. |
| `test_hard_cap_never_slices_an_escape_sequence` | Ported, with the same widths 4–45, colour on. |
| `test_only_the_description_truncates` | Ported. `Opus · ~high` becomes `Opus · high`, with the effort set on the agent, since `~high` was a guess. |
| `test_label_preferred_over_description` | Ported. |
| `test_missing_context_window_renders_a_question_mark` | Ported, plus a window of 0. |
| `test_colour_is_emitted_unless_disabled` | Ported. The agent has `effort: 'high'` so that the `33` code is known, not inferred. |
| `test_colour_never_emits_a_blanket_reset` | Ported. |
| `test_state_column_collapses_when_no_task_has_a_start_time` | Ported. |
| `test_no_color_env_var_is_honoured` | Ported. |

**RobustnessTest**

| Case | Outcome |
|---|---|
| `test_every_row_matches_the_required_schema` | Ported as "every row is keyed by its agent id". The JSON line schema no longer exists; bodies are keyed by id. |
| `test_malformed_input_emits_nothing_and_exits_zero` | Partly ported: no agents → no bodies, and non-object entries are skipped. The stdin/JSON/exit-code half is dropped: there is no process or stdin. Its intent, that a failure never breaks the row, is `register.test.ts` "a throw falls back to the engine row". |
| `test_tasks_without_an_id_are_skipped` | Ported. |
| `test_missing_fields_do_not_crash` | Ported, asserting the exact body `?   ctx ?%`. |
| `test_absent_columns_falls_back_to_a_sane_width` | Ported, for undefined, 0, -5 and NaN → 80. |
| `test_makes_no_network_calls` | Dropped as a runtime test. A mod has no network except through `$`, and `rows.ts` uses no `$`. Replaced by `tests/test_plugin_agent_rows.py::test_module_reaches_only_what_it_needs`, which pins validate's list of calls (`agent.list, clock.now, env.get, ui.invalidate`), env reads, no env writes and no state writes. |

**MainStatusLineTest**: not `subagent.py` cases, so not ported to the mod. They test `statusline.py` and stay
in `test_subagent.py` for now.
- `test_effort_appended_to_the_model_segment`, `test_agent_segment_shown_when_the_main_thread_runs_an_agent`
  and `test_unchanged_when_neither_effort_nor_agent_present` cover the main line. 54-04 should move them to
  another statusline test file before it deletes `test_subagent.py`.
- `test_session_effort_state_is_written` and `test_no_state_written_without_an_effort_level` are the
  session-effort-file assertions that 54-04 changes with `write_session_effort_state` (invariant 3).

## Where the TypeScript knowingly differs from `subagent.py`

1. **The effort rule** (D3, §4, P0-7):
   - There is no `~`, no session effort, no catalogue (`_EFFORT_CAPABLE` / `_EFFORT_INCAPABLE`) and no
     `high` fallback.
   - The provider rule replaces the model capability table. `subagent.py` decided by model id
     (`supports_effort`) and ignored the provider. Two consequences:
     - a Claude model behind claude-code-router or a gateway now shows no effort;
     - a request's effort is shown for any model under the `claude` provider.
   - A numeric effort is shown, uncoloured.
   - Before the first request, a set effort shows even when the agent has no model. `subagent.py` showed no
     effort without a model.
2. **The cache clock** (§5): `lastRequest.at` and `lastRequest.cacheTtl` are used. The transcript lookup,
   `cohort_ttl`, `read_cache_ttl`, `last_activity_epoch` and `detect_cache_ttl` are not ported. The README
   documents the summary-renewal limit.
3. **The model name source:** `lastRequest.model`, else `model`. `subagent.py` used the task's `model`.
4. **Model-written text is sanitized.** Architecture §2 asks for this. `subagent.py` itself strips nothing:
   - `truncate_visible` only steps over SGR sequences when it measures and cuts, and the port keeps exactly
     that;
   - `truncate` (the description fit) counts raw characters, escapes included, and so does the port.
   - The mod now removes every escape other than SGR, and every control character, from `label` and also from
     `name`. Line breaks and tabs become one space.
   - Under `subagent.py`, the engine dropped non-SGR/OSC 8 escapes, and a line break in a progress summary
     made the row taller. In the mod, a multi-line summary stays one row.
5. **Per-row widths and budget, imposed by the API:**
   - Each row is asked separately. Widths are recomputed from `$.agent.list()` (filtered to `rowIds` and
     `local_agent`, with this row's entry replaced by `e.props`), and module state plus a single
     `$.ui.invalidate('ui.render')` on change keeps the rows aligned.
   - The budget is the row's own `e.props.columns`, which is 2 smaller per nesting level. It used to be one
     payload-level `columns`.
6. **An edge where Python raised:** `_normalize_model_name` under the `local` provider with a name that cleans
   to empty (for example `"[1m]"`).
   - Python raises `IndexError` on `"".split()[0]`, and `subagent.py` then printed no rows at all.
   - `normalizeModelName` returns `Local local`.
   - This is not in the fixture, because Python has no value to compare against.

Code-point lengths are used throughout, so padding and truncation count characters as Python's `len` does.
`String.trim` / `toLowerCase` differ from Python's `strip` / `lower` only on exotic Unicode whitespace and case
rules.

## Parity fixture

`.claude/statusline/fixtures/model_names.json` has 24 cases with fake tokens only (`ccr-test`, `not-ccr`, or
null).

- **Seeded from existing assertions:**
  - from `test_ccr_quota.py`: the router host, router localhost, `ccr-` token over localhost, `ccr-` token
    with no URL, plain localhost, z.ai with a non-ccr token, and the `zai-`/`ocg-` alias names
    `GLM-5.3`, `GLM-5.3-flash`, `DeepSeek` and `Opus`;
  - from `test_glm_quota.py`: `glm-4.7` → `GLM-4.7` under z.ai, including the unreachable host;
  - from `test_subagent.py` and `test_deepseek_pricing.py`: no base URL → `claude`, and `claude-opus-5` →
    `Opus`.
- **Added to reach every remaining branch:**
  - providers: the LAN ranges 192.168 / 10.x / 172.16–31, both bigmodel hosts, deepseek, fireworks, minimax,
    moonshot, unknown, and an upper-case router URL;
  - names: the local-model naming rules, `Fireworks GLM`, and a context suffix on an unknown name.
- **How the labels were checked:** they were generated by running `statusline.py` itself. Every seeded case
  matches the value its original test asserts.

## Decisions

- **`model-names.cases.ts` beside the fixture.**
  - A test runs with no filesystem, so §3's fallback applies. The cases file is a JSON literal.
  - `test_mod_cases_equal_the_fixture` parses it and asserts it equals the fixture.
  - `test_statusline_*` feed the fixture to `statusline.py`, and `names.test.ts` feeds the same cases to
    `names.ts`.
- **Stubbing in `register.test.ts`.** `$.agent.list`, `$.env.get`, `$.clock.now` and `$.ui.invalidate` could all
  be stubbed in the kit, so no factory injection was needed:
  - `agent.list` through the test's own `on('agent.list', () => ({ value: [...] }))`;
  - `mock.env` and `mock.clock`;
  - the body the plugin hands down, read by a test-level `ui.render` hook beneath the plugin;
  - invalidations counted by a test-level `ui.invalidate` hook.
- **The invalidate rule fires on the first call too** (`undefined` → widths), which is the "at most one extra
  invalidate" of §2. The test allows at most one at mount, then exactly one at the `59s` → `1m00s` widening,
  and none on a redraw with the same widths.
- **The widths key** covers name, model, pct, state, age and cache. It does not include the budget, which does
  not affect padding.
- **Effort values.** A string outside the five levels is treated as unknown and shows blank, matching
  `subagent.py`'s handling of `'turbo'`. A finite number is shown.
- **`CC_STATUS_NO_COLOR`** turns colour off only when it is `1`, as `subagent.py` reads it. `NO_COLOR` does so at
  any non-blank value. The README says this.
- **Manifest metadata beyond architecture §1:** `"author": { "name": "leangeeks" }` in `plugin.json` and a
  `"description"` in `marketplace.json`. They clear validate's only warnings, so `--strict` passes, and
  `tests/test_plugin_agent_rows.py` validates with `--strict`. The install id is unchanged:
  `agent-rows@claude-hooks`.
- **Validate's call list is pinned** in the Python test, in place of the old no-socket test. A future
  `$.net`, `$.process` or env write in the mod fails the test until someone reviews it.

## Blockers

None.

## Questions for User

None. Two points for 54-02's side-by-side check:
- In a `--plugin-dir` session, the mod's `body` replaces the `subagentStatusLine` row, because the setting's
  output arrives as `e.props.body` and is overwritten. Comparing the two needs one session with the flag and
  one without.
- §3 asks 54-02 to verify that `AgentInfo.name` matches the old `tasks[].name`.
