# Review Report 2 — Task 58 fix round (Issues 1-7 + Note 10)

> Renumbered from task 55 to task 58 on 2026-12-07: the number collided with epic 55 (limits
> tracking, `tasks/55_limits_tracking.md`). Its commits (`06e3f23`, `45f16d6`, `ec7bad9`) still say task 55.

Focused re-review of the fixer's changes on top of my round-1 review
(`agents_output/58_review_report.md`). Fix report treated as a map; every fix verified against the
code. Scope: the fix deltas on `.claude/hooks/epic_driver_lib.py`, `.claude/bin/amux-spawn`,
`docs/amux-spawn-agent-reference.md` (new in-scope file, deliberate), and the three test modules.

## Verdict: PASS

All seven issues are resolved as specified, Note 10's doc touch-up is done and accurate, the fix
diff introduces no regressions beyond the listed hunks (diff-stat deltas fully accounted for;
`install.sh` byte-identical to my round-1 snapshot), and the new tests are meaningful — two of them
were mutation-verified red against the corresponding breakage. No new BLOCKER/HIGH/MEDIUM issues.

## Per-issue resolution status

### Issue 1 (MEDIUM) — `at None` in the no-handle seed: RESOLVED

- `.claude/hooks/epic_driver_lib.py:6099-6116` (`_item_lines`, `ITEM_PRIOR`): the pointer line, the
  session-id line and the "read back … that transcript" clause now render only when
  `transcript_path` is truthy; otherwise "- No transcript pointer was recorded for the previous
  generation (…); act on the items below." The `from` header is guarded (`or '?'`).
- **Both variants the re-review required were verified by direct execution** of the renderer:
  - no transcript **with** a session id → "- No transcript pointer was recorded for the previous
    generation (its Claude session id is sid-123); act on the items below." — no `None`.
  - **neither** recorded → "… (neither a transcript path nor a session id was recorded); act on the
    items below." (header "from ?") — no `None`.
  - transcript present → unchanged original three lines (no regression on the healthy path).
- Test: `test_a_record_with_no_recorded_identity_names_no_none_transcript`
  (tests/test_unit_epic_driver.py:5129-5141) pops both identity fields and asserts no `"None"` in
  the seed, the no-pointer wording, and "act on the items below". Fails on the pre-fix renderer,
  which printed "at None" unconditionally (`assertNotIn("None", worker.text)` would trip
  immediately).

### Issue 2 (LOW) — Codex stop wrote a lifecycle marker: RESOLVED

- `.claude/bin/amux-spawn:3462`: the append is gated on
  `lifecycle_events is not None and not lib.is_codex_handle(handle)`, with a comment naming the
  reason; the docstring (amux-spawn:3406-3409) now says "Claude handles only". Short-circuit order
  is safe; `is_codex_handle` takes the handle dict.
- Test: `test_stop_writes_no_lifecycle_marker_for_a_codex_handle`
  (tests/test_unit_amux_rm.py:661-686) seeds a Codex handle whose `turn.failed` artifact derives
  `terminated` (so the refusal gate is passed and the stop drives all the way through the marker's
  write path with the tmux session alive), then asserts rc 0, handle kept, and no
  `cx-1.lifecycle.jsonl`. Fails on the pre-fix code, which wrote the marker unconditionally.

### Issue 3 (LOW) — `oldest` naming: RESOLVED

- `.claude/bin/amux-spawn:3751-3762`: renamed to `last_activity`, both formatting lines updated.
  Read in context: pure rename, no behavior change.

### Issue 4 (LOW) — weak `.get(step_id, {})`: RESOLVED

- `.claude/hooks/epic_driver_lib.py:6262`: `((state.get("steps") or {}).get(step_id) or {})
  .get("status")` — the codebase's defensive shape (cf. :5842, :5950, :8611).
- `.claude/hooks/epic_driver_lib.py:6274-6275`: the inflight `any()` skips non-dict step values via
  `isinstance(s, dict) and …`. Identical behavior for well-formed state.

### Issue 5 (LOW) — untested replay-loop absent→default branch: RESOLVED

- Test: `test_a_manifest_without_the_key_replays_the_timer_on`
  (tests/test_unit_installer.py:5601-5614): installs amux, **deletes** `options["amux-gc"]` from the
  manifest, runs `run_installer(home, ["--yes"])` with no selection — the true
  `_compute_plan_manifest_replay` path (the captured failure output literally shows
  "Plan (manifest replay):") — and asserts the `ext_systemd_enable` seam was asked for
  `claude-amux-gc.timer` and the option is recorded back `True`. This is exactly the branch my
  round-1 mutation exposed as unpinned, and it is load-bearing: in replay mode the loop's seeded
  `FEATURE_SUBOPTION_STATES` **overrides** `_install_amux_gc_units`'s own manifest re-read, so a
  pre-58 manifest replayed with `--yes` depends on it. (This also corrects a nuance of my round-1
  analysis, which credited only the install function's reader.)
- **Mutation-verified**: with the replay-loop jq reverted to `'… // false'` (my round-1 mutation),
  `unit_installer` went from 231 OK to 231 FAILED(1), and a targeted single-test run under the
  mutation failed on exactly `assertIn("ext_systemd_enable: would enable and restart
  claude-amux-gc.timer", …)` with "amux-gc not enabled" visible in the captured run output.
  Restores sha256-verified after each run.

### Issue 6 (LOW) — no `pane_in_mode` blocker case: RESOLVED

- `tests/test_unit_epic_driver.py:5019-5022` (`_blocked`) gains "pane in a mode"
  (`dict(IDLE_DISPLAY, pane_in_mode="1")` → facts True) and "pane mode unknown"
  (`pane_in_mode=""` → the reading maps it to `None`, exercising the `is not False` unknown-blocks
  arm), both added to the condition tuple (:5048-5049).
- **Mutation-verified**: weakening the blocker to `facts.pane_in_mode is True` turned exactly the
  new `(why='pane mode unknown')` subTest red (module 597 → FAILED(1)); "pane in a mode" still
  passes under that mutation, as expected. Restore sha256-verified.

### Issue 7 (LOW) — enumerate-instead-of-whitelist assertion: RESOLVED

- `tests/test_unit_installer.py:5401-5404`: replaced the two per-unit checks with
  `self.assertEqual([ln for ln in enables if "claude-amux-gc.timer" not in ln], [], enables)` —
  every `ext_systemd_enable` line in the run must name `claude-amux-gc.timer`; an enable of any
  other unit (questions-listen, a future default-on toggle) now fails the test. Semantics are
  exactly the requested whitelist.

### Note 10 — agent-reference doc drift: RESOLVED

- `docs/amux-spawn-agent-reference.md:168-172`: `amux-spawn stop <name>` and `amux-spawn gc
  --dry-run` added to the teardown surface in the doc's `command  # comment` style, with correct
  semantics (handle kept / resume restarts; the never-touch rules). `:205`: the `--force` row now
  lists `rm`, `stop`. Both checked against `cmd_stop`/`cmd_gc` behavior — accurate.

## Regression check on the fix diff

- Diff-stat deltas vs my round-1 snapshot are fully accounted for: amux-spawn 538→542 (+marker
  gate/comment/docstring), epic_driver_lib 214→225 (+renderer guard, defensive reads), amux_rm
  tests 354→381 (+1 test), epic_driver tests 227→246 (+2 blocker cases, +1 test), installer tests
  133→148 (+whitelist, +1 test), agent-reference +7. `install.sh` **byte-identical** to my
  round-1 sha256 (`c9150271…`), `lifecycle_events.py`/`fake_amux_env.py`/`docs/installer.md`/
  `test_unit_amux_resume.py` untouched by the fix round.
- Changed hunks read in context: no indentation/block changes, no behavior drift beyond the listed
  issues; `py_compile` clean on all 5 changed Python files.
- No new issues found. Residual (for the record, not blocking): the `from '?'` fallback and the
  Issue-1 test covering only the neither-recorded variant (the with-session-id variant is verified
  by direct execution here, not pinned by a test — a one-line subTest would close it, LOW/nit).

## Suite results (run by this reviewer, `CLAUDE_INSTALL_NO_EXTERNAL=1`, foreground)

| Suite | Result |
|---|---|
| `--module unit_epic_driver` | Ran 597 tests — OK (22.1 s; matches the fixer's count) |
| `--module unit_amux_rm` | Ran 40 tests — OK (0.2 s) |
| `--module unit_amux_resume` | Ran 68 tests — OK (37.1 s; the stop path it exercises changed, still green) |
| `--module unit_installer` | Ran 231 tests — OK, exit 0 (183.5 s) |
| Full suite | **not re-run** — the fixer's `3447, OK, skipped=2, exit 0` accepted per the coordinator; module counts above match its report exactly |
| Compile | `py_compile` clean on all 5 changed Python files |
| Mutations this round (cp-backup protocol, sha256-verified restores) | replay jq back to `// false` → unit_installer FAILED(1) = the new replay test; pane-mode blocker weakened → unit_epic_driver FAILED(1) = the new "pane mode unknown" subTest |

## Final git-status gate

```
 M .claude/bin/amux-spawn
 M .claude/hooks/epic_driver_lib.py
 M .claude/hooks/lifecycle_events.py
 M docs/amux-spawn-agent-reference.md      ← new in-scope file (Note 10), deliberate
 M architecture.md                         ┐
 M docs/improvement-opportunities.md       │
 M docs/installer.md                       │ in-scope (task 58)
 M install.sh                              │
 M tasks/50_epic_driver/50-12-evidence-reconstructed.md ─┤ (this one is known out-of-scope)
 M tests/fake_amux_env.py                  │
 M tests/run_all_tests.py                  ┘ (out-of-scope)
 M tests/test_unit_amux_resume.py          ┐
 M tests/test_unit_amux_rm.py              │
 M tests/test_unit_epic_driver.py          ├ in-scope (task 58)
 M tests/test_unit_installer.py            ┘
?? .claude/bin/cache-probe                 ┐
?? .claude/hooks/cache_probe_lib.py        │
?? docs/cache-probe.md                     │
?? plugins/agent-rows/tsconfig.json        ├ known out-of-scope
?? tests/fixtures/cache-probe/             │
?? tests/test_unit_cache_probe.py          ┘
```

Exactly the 11 in-scope files (the original 10 plus `docs/amux-spawn-agent-reference.md`) plus the
10 known out-of-scope files. Nothing missing, nothing unexpectedly clean, no destroyed work. (This
report is under the gitignored `agents_output/` and does not appear.)

## Questions for User

None beyond the two already open from round 1 (C.3 `--registrations` in the timer's ExecStart —
untouched this round, still pending the operator's confirmation; the `at None` question is moot —
fixed). The task is ready to proceed to commit from this review's side; rollout (`./install.sh`
between ticks, first `amux-spawn gc --dry-run`) remains the operator's.
