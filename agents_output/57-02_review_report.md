# Review Report - 57-02 Client: escalated-answer provenance

## Verdict: PASS

(No BLOCKER or HIGH findings. Two LOW notes, neither blocking.)

## The label question

**Adjudication: keeping the existing `**Answered by:**` label with the added
`(answered by <title>)` suffix is CORRECT. The task's `**Answer:**` phrasing is
problem-record shorthand, not a render spec.**

Evidence:

1. **What the queue answer line actually looks like today** — the label is
   `**Answered by:**`, not `**Answer:**`. `questions_store.py:120-122`
   (`DEFAULT_ANSWER_TEMPLATE`) renders:
   `**Answered by:** {answered_by} · {answered_at} · relay #{message_id}`.
   The listener feeds the second field: `_apply` passes
   `self._answered_by(entry, ...)` into `apply_answer` → `render_answer_block`
   (`questions_store.py:894-933`, substitution at `:912` via
   `answered_by=_sanitise_inline(answered_by)`). There is no `**Answer:**`
   string anywhere in the store or the listener (`grep` confirms; the only
   `**Answer:**` occurrences are in the task/brd documents themselves).
2. **Byte-identical unmarked render requires not renaming the label.** Task
   scope item 2 and D5's degradation clause ("Old relays omit the field and
   everything degrades to today") mean every *unmarked* answer — i.e. every
   answer ever seen against an old relay, and every non-escalated answer
   forever — must render byte-identically. Renaming the label to `**Answer:**`
   would change every one of those renders (and break workspaces that pin
   `answer_template` parsing on the existing shape). Renaming was therefore not
   a live option; the implementer's reading is the only one that satisfies the
   task's own constraints.
3. **The suffix matches 15-05 §3 exactly.** 15-05 §3 (line 60-61): append
   ` (answered by Operator)` — *the default role's title* — and the timeline
   (line 90) shows `"Sidebar (answered by Operator)"`. The implementation
   (`questions_listen_lib.py:1722-1723`) renders
   `f"{base} (answered by {Listener._default_role_title(store)})"` — identical
   format: leading space, lowercase "answered by", the title inside
   parentheses, the title being the default role's `title` field (resolved off
   the same catalog `resolve_destination(catalog, bindings, None).title` reads —
   `roles_config.py:624-627`: for alias=None, `role_id = catalog.default_role`,
   `title=role_obj.title`). Blocking and async paths are consistent. 15-05 §3
   also explicitly rules the suffix out of the *chat* render ("the suffix is
   for the agent, not for the chat"); the implementation honors that: the
   finalize text uses `written` (the unannotated answer), and the marked test
   asserts the chat edit carries no "answered by" while the queue line does.
4. **Both facts D5 requires stay on the record**: `@hpl` (the asked-of role,
   from the index entry — unchanged) plus `(answered by Product lead)` (the
   decider). 56's "recorded as the original role's decision" defect is fixed
   from the queue side as "Done when" demands.

## Completeness Check

| Requirement | Status | Evidence |
|---|---|---|
| Marked event → `…@ux (answered by <default role title>)…` | **Met** | `questions_listen_lib.py:1706-1723`; test `test_marked_event_writes_the_suffixed_line` pins `**Answered by:** @hpl (answered by Product lead) · 2026-08-27T09:00:00Z · relay #4187` |
| Title resolution mirrors 15-05 | **Met** | `_default_role_title` (`:1726-1751`) reads `catalog.roles[catalog.default_role].title` off `roles_config.load_catalog(root, path=store.config.roles_path)` — the same catalog/role `resolve_destination(..., None).title` resolves; `roles_path` passed explicitly so `CLAUDE_PROJECT_DIR` is never honoured, matching the listener's own `_find_roles_toml` doctrine (`:1007-1017`) |
| No resolvable title → literal `Operator` | **Met** | `:1750` `return "Operator"`; degrade paths (no store, no `roles_path`, `load_catalog` → None, missing role/empty title) all covered; `load_catalog` itself returns None for absent/unparseable/`default`-less configs (`roles_config.py:193-296`) so the helper cannot raise; tests: `test_title_falls_back_to_operator_without_a_resolvable_default`, `test_default_role_title_helper_degrades_to_operator` |
| Unmarked → byte-identical today's render | **Met** | `_answered_by` unmarked branch is the identical expression as HEAD (`base = f"@{entry.role}" if entry.role else "telegram"`); verified mechanically by a decode harness (absent/False/None/0 → `@hpl`, True → suffixed) and by code diff; store code untouched; tests pin the exact unmarked line and `assertNotIn("(answered by", ...)` |
| No marker field at all (old relay) behaves as unmarked | **Met** | decode is `bool(row.get("escalated"))` (`:1399`) — absent → False; test `test_row_without_marker_field_is_byte_identical_to_unmarked` |
| `escalated` carried through pending retry | **Met** | `PendingApply.escalated: bool = False` (`:293`); set on both refresh (`:1943`) and new-record (`:1957`) paths of `_terminal`; `retry_pending` passes `pending.escalated` into `_apply` (`:2032`); test does a real `run_cycle` → not_found pend → queue branch merged → `retry_pending() == 1` → suffixed line |
| Marker through the sidecar | **Met** | `_sidecar` renders `answered_by=self._answered_by(entry, escalated=pending.escalated, store=store)` (`:2186-2188`); test writes the real sidecar file and pins the suffix |
| Old serialized pending index files still parse | **Met** | `from_dict` `bool(d.get("escalated"))` → False; `to_dict` omits the key unless True (`:309-312`), same absent-key rule as epic 51's `option_idx`; verified by harness round-trip and `test_pending_record_serialization_of_the_marker` (`assertNotIn("escalated", plain)`) |
| Reconcile / `--apply-relay` path carries the marker | **Met** | `answer_row` lifts `answer.get("escalated")` to a top-level row key (`:2460-2464`), mirroring the relay's `_format_answer_rows` shape (app.py:1380-1384); flows through `settle_from_relay` → `process_answer` (`:2419-2423`); tests: `test_reconcile_row_carries_the_marker_from_the_per_id_endpoint`, `test_per_id_settle_applies_the_suffixed_line` |
| Decode: only truthy True marks; absent/False/None/0 unmarked | **Met** | `bool(row.get("escalated"))` at `:1399` and `:327`; harness output confirms all four falsy shapes → today's string; mirrors the relay's own `if answer.get("escalated")` contract (the wire carries only `True`) |
| Constraint: effective against an old relay | **Met** | absent key → False → today's behavior; decode is generation-agnostic (feed and per-id shapes both covered by tests) |
| Constraint: no relay edits | **Met** | `git diff HEAD -- relay-server/` empty |
| Constraint: no `questions-mcp/` diff | **Met** | `git diff HEAD -- questions-mcp/` empty |
| Constraint: install.sh not run (57-06's job) | **Met** | installed copy `~/.claude/hooks/questions_listen_lib.py` is byte-identical to HEAD (diff clean, mtime Dec 4) |
| `_finalize_text` chat render untouched | **Met** | no diff hunk in `_finalize`/`_finalize_text`; marked test additionally asserts the chat edit starts `✅ Ship it` and contains no "answered by" |
| Late-answer recording untouched beyond the suffix | **Met** | the LATE path shares `_write`/`_answered_by`; no other change to that path in the diff |
| Suite green, counts recorded | **Met** | see Test Run |
| Only expected files changed | **Met** | diff touches exactly `questions_listen_lib.py`, `tests/test_unit_questions_listen.py`, and `tasks/57_ack_destroys_notification_body/state.md` (status `todo`→`in_progress` + one journal line — epic tracking, justified). Untracked `tasks/28_agent_runtime_telemetry/` predates this task and is unrelated. |

## Issues Found

### Issue 1: [LOW]
- **File:** `.claude/hooks/questions_listen_lib.py:1722` (and `_terminal` refresh at `:1943`)
- **Problem:** On a pending-refresh triggered by a replayed feed row, `existing.escalated = escalated` overwrites unconditionally, so a marked pended record refreshed from a marker-less row (relay downgrade mid-flight, or mixed-generation replay) would silently lose the marker. Same last-write-wins shape as the adjacent `existing.option_idx = option_idx`, and the relay marks deterministically from `answer_json`, so the scenario is pathological; noting for the record only.
- **Fix:** None required; alternatively `existing.escalated = escalated or existing.escalated` if sticky attribution is ever wanted.

### Issue 2: [LOW]
- **File:** `tests/test_unit_questions_listen.py:495-498, 545-547, 569-571, 605-608`
- **Problem:** The marked-line pins are `assertIn` with the full expected line rather than extracting the rendered line and comparing with `assertEqual`. Content *inside* the pinned span is byte-pinned, but a duplicate or extra text immediately after `relay #4187` on that line would not be caught. Mitigated: `test_unmarked_*` runs `assertNotIn("(answered by", queue_text())` over the whole file, marker-count/idempotency tests cover block structure, and the store template is unchanged.
- **Fix:** Optional — assert on the exact line via a line-extraction helper for fully closed pins.

## Code Quality Notes

- The change is well-factored: the marker travels as data (`escalated` kwarg through `process_answer` → `_apply` → `_answered_by`, `PendingApply.escalated` through `_terminal`/`retry_pending`/`_sidecar`, top-level row key in `answer_row`), and the single render decision lives in one function (`_answered_by`). No store code changed, so the escaper (`_sanitise_inline`) still guards the substituted title against structure forgery — the implementer's "suffix lives in `_answered_by`, not the store" decision is right and is defended by the store's own injection test.
- Already-detection is marker-based (`ANSWER_MARKER_RE`, `questions_store.py:2704, 2757`), so the suffix cannot affect idempotency.
- `_default_role_title` cannot raise (`load_catalog` returns None on every degrade path, `roles_config.py:198-246`); even a hypothetical raise inside `_apply` would route to pending, not kill the loop.
- Passing `path=` to `load_catalog` is load-bearing and correctly reasoned: without it, `find_roles_file` would honour `CLAUDE_PROJECT_DIR` — exactly what the resident listener refuses to do (`_find_roles_toml` docstring).
- Docstrings updated in the module's house style, referencing the right tasks; no dead code, no removed imports, no indentation drift; keyword-only params on `_answered_by`/`_apply` default safely and all call sites (lib lines 1639, 2032, 2186) were updated.
- Tests follow the module's fixture style (temp workspace, fake relay, controllable clock); they drive the real `run_cycle` / `settle_from_relay` / `retry_pending` / `_sidecar` paths, and the `ROLES_TOML_NO_DEFAULT` fixture is well-constructed — it keeps `[questions]` intact so `resolve_target` still succeeds, isolating exactly the title-fallback branch. A broken implementation fails at least one new test in every dimension (marked/unmarked/absent, retry, sidecar, serialization, fallback).

## Test Run

- `python3 -m py_compile` on both changed files — PASS.
- Direct harness (module import + `_answered_by` decode matrix + `PendingApply` old-record parse) — PASS, outputs as quoted in the Completeness Check.
- `python3 tests/run_all_tests.py --module unit_questions_listen` — **Ran 195 tests ... OK**, exit 0 (HEAD had 167 `def test_` methods → 185 tests; working tree has 177 → 195: exactly +10, matching the report).
- `python3 tests/run_all_tests.py` — **Ran 3636 tests ... OK (skipped=4)**, exit 0, 0 FAILED blocks. The 4 skips are the pre-existing environmental ones: `test_unit_python_compat.TestImportUnderOldInterpreter.test_all_hook_modules_import`, two `TestTomlGateScope` tests (all three "no pre-3.11 interpreter …" on this machine), and `test_unit_amux_spawn.TestLiveSpawn.test_headless_spawn` (opt-in, needs tmux + model auth). Matches the implementer's recorded counts exactly.

## Questions for User

None.
