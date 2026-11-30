# 54-01 — The `agent-rows` mod and its marketplace entry

**Status:** todo · **Depends on:** —
**Read first:**
- [brd.md](./brd.md) whole;
- [architecture.md](./architecture.md) §1–§5 and §7 (the mod part);
- state.md Phase 0 and invariants;
- `.claude/statusline/subagent.py` whole;
- `.claude/statusline/test_subagent.py`;
- in `.claude/statusline/statusline.py`: `_infer_provider_billing`, `_is_ccr_token`, `_normalize_model_name`;
- the plugin-authoring skill:
  - load it with the Skill tool for its paths;
  - read its `reference.md` sections "The types are the reference", "Developing one" and
    "Drawing: ui.render";
  - read `examples/menu.test.tsx`;
  - read the types for `AgentRow`, `AgentInfo`, `AgentRequest`, `$.agent.list`, `$.env.get`,
    `$.clock.now` and `$.ui.invalidate`.

**Do not write into `~/.claude/dev-mods/`.** The mod lives in the repo, at `plugins/agent-rows/`. Loading the
skill starts a watch on the dev-mods folder, and a write there asks the operator to turn mods on.

## Scope

- **The mod files:** `.claude-plugin/marketplace.json` at the repo root, and `plugins/agent-rows/` as laid out
  in architecture §1.
- **`hooks/register.ts`:** the hook of architecture §2, with its pass-through cases, the fallback on a throw,
  and the invalidate-on-width-change rule.
- **`hooks/rows.ts`:** the cells of §3, with effort by §4 and cache by §5. It is pure and takes `now` as an
  argument.
- **`hooks/names.ts`:** the ports of §3 "Provider and model names". Each function names the Python function
  it mirrors in a comment.
- **The parity fixture** `.claude/statusline/fixtures/model_names.json`, and its Python test.
- **Mod tests** (§7), and `tests/test_plugin_agent_rows.py`.
- **`plugins/agent-rows/README.md`:**
  - what each cell shows, and the effort rule as a table;
  - that the mod is read live from the checkout (brd D2);
  - the cache cell's known limit (§5);
  - `claude --plugin-dir plugins/agent-rows` for trying it.
- **Opportunities.** Append any you find to [opportunities.md](./opportunities.md).

**Out of scope:** `install.sh` (54-03); deleting `subagent.py`, `test_subagent.py` and
`write_session_effort_state`, and the statusline README (54-04).

**Leave the project `.claude/settings.json` alone.** It still sets `subagentStatusLine`; 54-02 needs it for the
side-by-side check.

## Done when

- `claude plugin validate plugins/agent-rows`, `claude plugin validate .` and
  `claude plugin test plugins/agent-rows` pass.
- `python3 tests/run_all_tests.py` is green and includes the new test.
  - Record the test count before and after.
  - Record whether `tsc` ran (§7).
- **The report lists:**
  - each `test_subagent.py` case, as ported or dropped (with the reason);
  - every point where the TypeScript knowingly differs from `subagent.py`. That should be only the effort
    rule, the cache clock, and the name source if it differs.
- Nothing ran `install.sh`, `claude plugin install` or `claude plugin marketplace add` (state.md
  invariant 2).
