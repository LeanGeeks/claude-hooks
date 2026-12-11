# Task 59 — fix report 2 (telegram PostToolUse replace clobbered the timers entries)

Date: 2026-12-11. Fixer pass for the live-rollout defect found after `./install.sh --yes` on
the workstation: the timers entries landed on `SessionStart`/`SessionEnd` but not on
`PostToolUse`, while the installer still printed "timers hooks wired (PostToolUse[…], …)"
and exited 0.

## What changed

### 1. `install.sh` — `feature_telegram_install` (lines 434–464)

The jq contribution switched from the replace form to the append form the other three
features already use:

- before: `. + { PostToolUse: [{…}], Notification: […] }` — a shallow merge that rebuilt
  both arrays, discarding everything earlier features had put on those events;
- after: `. + { PostToolUse: ((.PostToolUse // []) + [{…}]), Notification: ((.Notification // []) + […]) }`.

Three comment lines added (437–439) recording why the append form is required. Nothing else
in the installer was touched. Deduplication on re-install/update is not lost: the
ownership-scoped merge in `_merge_hooks_owned` (line 2784) drops existing entries whose
hook scripts are re-wired by this run and appends the fresh ones, so telegram's entries
still appear exactly once after a replay; the uninstall path (line 3381) removes entries
per script, not per event.

Why it is safe in the four situations:

1. **telegram install** — statusline (registry position 1) appends the timers PostToolUse
   entry before telegram (position 3); the append form preserves it, and both entries reach
   the settings write. Verified: `--only statusline,telegram --yes` yields PostToolUse with
   the guarded timers entry (matcher `CronCreate|CronDelete|CronList|ScheduleWakeup`,
   command `[ -f <script> ] || exit 0; python3 <script>`) plus telegram's `*` →
   `posttool_hook.py`, and Notification with `idle_prompt`.
2. **telegram update in a manifest replay** — telegram's entries are re-wired by its own
   install function; `_merge_hooks_owned` drops the existing entries running
   `posttool_hook.py`/`notification_hook.py` and appends the new ones, so they appear
   exactly once. The timers entries are dropped-and-re-appended when statusline is also
   replayed, so no duplicates there either. Verified with the broken-live-state replay test
   (see below).
3. **telegram "keep"** (explicit `--only` selection of other features) — telegram's install
   function does not run, so its HOOKS_JSON contribution is absent and the merge never
   touches telegram's existing entries. When statusline is the selected feature, its timers
   PostToolUse append lands next to telegram's surviving `*` entry (`posttool_hook.py` is
   not re-wired by that run, so the keep rule in `_merge_hooks_owned` preserves it).
   Reverse order covered too: statusline installed first, then `--only telegram` — all
   three timers entries survive with exactly one telegram entry.
4. **telegram uninstall while statusline stays** — `UNINSTALL_HOOK_SCRIPTS +=
   posttool_hook.py notification_hook.py` (line 487) and the script-scoped removal filter
   (lines 3381–3408) keep any entry whose scripts are not a subset of the removal list;
   the timers entry runs only `timers_hook.py`, so it survives. The guarded command parses
   cleanly (`[1:]` in `our_scripts` skips the `[ -f ` prefix; verified: guarded command →
   `["timers_hook.py"]`, plain command → `["posttool_hook.py"]`).

### 2. `tests/test_unit_installer.py` — five tests added to `TestTimersHookWiring`

Helpers `_telegram_posttooluse` (1872), `_notification_matchers` (1876), `_hook_scripts`
(1881) in the existing class style.

| test (line) | what it proves |
|---|---|
| `test_posttooluse_entry_survives_telegram_install` (1887) | `--only statusline,telegram --yes` → PostToolUse has BOTH the timers entry (exact matcher, exact guarded command) and telegram's `*` → `posttool_hook.py`, each once; Notification is exactly `["idle_prompt"]`. This is the defect itself. |
| `test_statusline_telegram_amux_keep_awake_coexist` (1910) | The realistic combination `--only statusline,telegram,amux,profiles,keep-awake --yes` → PostToolUse scripts `["posttool_hook.py","timers_hook.py"]`; SessionStart `["timers_hook.py"]`; SessionEnd `["keep_awake_hook.py","spawn_producer_hook.py","timers_hook.py"]`; Notification `["idle_prompt","permission_prompt","permission_prompt"]` — every owner present, nothing duplicated. |
| `test_replay_repairs_the_broken_live_state` (1928) | The replay path that failed on the real machine: real install, then settings hand-broken into the observed live state (timers PostToolUse removed, telegram `*` entry and timers SessionStart/SessionEnd present, manifest recording the features installed) → `--yes` → timers PostToolUse restored exactly once, telegram entry exactly once, timers SessionStart/SessionEnd not duplicated. |
| `test_telegram_install_keeps_timers_when_statusline_is_kept` (1957) | Keep path: statusline installed first, `--only telegram` second → all three timers entries still exactly once, telegram entry once. |
| `test_telegram_uninstall_keeps_timers_posttooluse` (1966) | `--uninstall telegram` with statusline installed → timers PostToolUse entry survives; telegram's PostToolUse and Notification[idle_prompt] entries are gone. |

### 3. `docs/installer.md` — telegram block (lines 156–162)

There was no literal "telegram owns PostToolUse" sentence. The misleading wording was the
telegram feature block itself: it credited telegram with `Notification(permission_prompt)`
(which amux and keep-awake own and which their own blocks document) and omitted telegram's
`PostToolUse(*)` entry entirely. Corrected: the block now lists `PostToolUse(*)` "appended
to the event's array (the statusline feature's timers entry on the same event is
preserved)" plus `Notification(idle_prompt)`; the wrong permission_prompt line is removed.

### 4. `tasks/59_timers_in_statusline.md` — entry I7 (line 260)

One dated entry under "Implementation decisions" stating the finding (telegram's shallow
rebuild discarded the timers PostToolUse wiring while the installer claimed success) and
the fix (append form + the ownership-scoped merge), plus a pointer to the five regression
tests. Nothing else in the task file changed.

## Mutation proof (mandatory)

1. Backed up the fixed `install.sh` to `/tmp/install.sh.59fixed` (`cp`).
2. Put the replace form back in `feature_telegram_install` (reverse edit).
3. `python3 -m unittest test_unit_installer.TestTimersHookWiring` (from `tests/`,
   `CLAUDE_INSTALL_NO_EXTERNAL=1`): **Ran 14 tests … FAILED (failures=4)** — red:
   `test_posttooluse_entry_survives_telegram_install`,
   `test_replay_repairs_the_broken_live_state`,
   `test_statusline_telegram_amux_keep_awake_coexist`,
   `test_telegram_uninstall_keeps_timers_posttooluse` (the uninstall case fails because
   with the replace form the timers PostToolUse entry never exists in the first place).
   `test_telegram_install_keeps_timers_when_statusline_is_kept` stayed green, as expected:
   the keep path was safe under the old code too — it is a guard, not the defect detector.
4. Restored with `cp /tmp/install.sh.59fixed install.sh`; `cmp` confirmed byte-identical
   ("RESTORED: files identical"); `bash -n install.sh` OK.
5. Re-ran the class: **Ran 14 tests … OK** — green again.

## Verification runs (exact commands and results)

All with the suite's fake-HOME harness; `./install.sh` was never run against the real home
in any mode. Full suite not run (manager's final gate).

```
CLAUDE_INSTALL_NO_EXTERNAL=1 python3 tests/run_all_tests.py --module unit_installer
  → Ran 245 tests in 343.062s / OK            (log: /tmp/59_unit_installer.log)
CLAUDE_INSTALL_NO_EXTERNAL=1 python3 tests/run_all_tests.py --module installer_migration
  → Ran 14 tests in 23.686s / OK              (log: /tmp/59_migration.log)
CLAUDE_INSTALL_NO_EXTERNAL=1 python3 tests/run_all_tests.py --module installer_limits
  → Ran 14 tests in 23.921s / OK              (log: /tmp/59_limits.log)
CLAUDE_INSTALL_NO_EXTERNAL=1 python3 tests/run_all_tests.py --module installer_agent_rows
  → Ran 17 tests in 24.046s / OK              (log: /tmp/59_agent_rows.log)
bash -n install.sh → OK
```

Pre-check (before the suites): `python3 -m unittest test_unit_installer.TestTimersHookWiring`
→ Ran 14 tests in 31.8s, OK with the fix in place.

## Test-count delta

- `unit_installer`: 240 → 245 (+5, all in `TestTimersHookWiring`).
- Suite total: 3669 → **3674** expected (+5).

## Not fixed / noted, no action taken

- `docs/installer.md` has two pre-existing stale spots unrelated to this defect, left
  untouched to keep the change minimal: the `permission-hooks` block (lines 150–154) still
  claims `PostToolUse(*)`, `UserPromptSubmit(*)`, `Stop(*)`, `SubagentStop(*)` — it wires
  only `PreToolUse` and `PermissionRequest`; the `amux` block (lines 168–178) lists none of
  its hook entries (`Notification[permission_prompt]`, `UserPromptSubmit`, `Stop`,
  `SubagentStop`, `SessionEnd`). Both date from commit `9cad056` (2026-09-11, pre-epic-44
  ownership); worth a separate docs pass.
- The live workstation is still in the broken half-installed state; per the brief I did not
  run the installer there. The repair is: re-run `./install.sh --yes` on the machine after
  this fix lands — the replay path is exactly what `test_replay_repairs_the_broken_live_state`
  exercises, and it re-wires the missing timers `PostToolUse` entry without duplicating
  anything.

## Final git status --short

```
 M docs/installer.md
 M install.sh
 M tasks/59_timers_in_statusline.md
 M tests/test_unit_installer.py
?? plugins/agent-rows/tsconfig.json
```

Exactly the expected set (docs change optional-but-taken), plus the pre-existing untracked
`plugins/agent-rows/tsconfig.json`, untouched. Note for the committer: this report lives in
`agents_output/`, which is gitignored — the report file itself needs `git add -f` if it is
to be committed with the fix.

## Follow-up (Issue 13)

Review round 3 (`agents_output/59_review_report_3.md`, Issue 13) asked that the replay
fixture carry the foreign hook groups the real workstation had. Done:

**What changed** — `tests/test_unit_installer.py`, `test_replay_repairs_the_broken_live_state`
(now lines 1928–1981). The broken-state fixture gains two foreign groups with commands
outside `~/.claude/hooks/`: PostToolUse matcher `mcp__browse__browse` running
`python3 /usr/local/my-hooks/browse_log.py`, and SessionStart matcher `*` running
`python3 /usr/local/my-hooks/session_note.py` — appended at their real positions (tail of
each array) alongside the timers-stripped PostToolUse array. All existing assertions kept;
two new `assertIn` assertions require both groups to survive the `--yes` replay
byte-for-byte. `install.sh`, the docs and the task file untouched by this follow-up; test
count unchanged (245).

**Mutation proof** — `cp` backup to `/tmp/install.sh.pre_issue13`, then mutate
`_merge_hooks_owned` so foreign groups are dropped on a re-wired event: the select's
`($s | length) == 0 or` arm replaced with `($s | length) > 0 and`, i.e. only entries with
our scripts survive. First attempt (`false or` in place of the first arm) did NOT go red —
foreign entries satisfy the second arm trivially when `our_scripts` is empty — and was
replaced by the effective mutation before any tree concern (same edit site, no other
state). Result: **RED** — the test failed at the new assertion ("foreign PostToolUse group
must survive the replay"). Restored with `cp`, `cmp` confirmed byte-identical
("RESTORED: identical"), `bash -n` clean, class re-run green.

**Verification runs** —
`CLAUDE_INSTALL_NO_EXTERNAL=1 python3 tests/run_all_tests.py --module unit_installer` →
**Ran 245 tests in 240.588s — OK** (count unchanged, as required;
`/tmp/59_unit_installer_followup.log`). `bash -n install.sh` → OK.

**Final git status --short** (exactly the expected set):
```
 M docs/installer.md
 M install.sh
 M tasks/59_timers_in_statusline.md
 M tests/test_unit_installer.py
?? plugins/agent-rows/tsconfig.json
```
