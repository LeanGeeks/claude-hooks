# Review Report 3 - Task 59: telegram PostToolUse clobber — fix verification

Narrow third round: verify the live-rollout defect fix (`feature_telegram_install`
replace → append) described in `agents_output/59_fix_report_2.md`, look for regressions,
and answer whether re-running `./install.sh --yes` is safe. All findings re-derived from
the code, the diff, three fresh mutations and the suites — not taken from the fix report.

## Verdict: PASS

No BLOCKER, no HIGH. Two new LOWs (both pre-existing or fidelity-only, neither blocks
the fix nor the repair).

**Gate note (read before anything else):** the sha256 gate on the four files PASSED and
`git status --short` is exactly the expected shape, but the `ls` check deviates:
`~/.claude/timers` **exists** (created 2026-12-11 03:23, contains only an empty `.lock`)
while the debug log is missing. Attribution: this is the **manager's live `--yes` run**
(the install mkdir -p's the dir; `~/.claude/hooks/timers_hook.py` is on disk), not this
review — every test and mutation here ran against `CLAUDE_TIMERS_STATE_DIR`/fake-HOME
isolation, and my round-2 check (both missing) predates that install. It is the known
half-installed live state this fix is meant to repair. No tree mismatch.

## What I verified

**1. The fix itself** — `install.sh:440-463` (`feature_telegram_install`): both
`PostToolUse` and `Notification` now use `((.X // []) + [...])`; the three comment lines
(437-439) record why. Nothing else in the installer changed (diff is exactly this block).

**2. No other writer can lose or duplicate the timers entry.** All `HOOKS_JSON` writers
(grep `HOOKS_JSON=`): statusline (231, append), permission-hooks (322, **replace**),
telegram (440, append — fixed), amux (724, append), keep-awake (923, append), init
(3539). Permission-hooks' replace form is safe: grep proves `PreToolUse`/`PermissionRequest`
are written only there (install.sh:326/333) — single-owner events, and it runs at
registry position 2 on events the timers never touch. Registry order (install.sh:108-122):
statusline(1), permission-hooks(2), telegram(3), profiles, amux(5), keep-awake(6) — so
every feature that shares an event with the timers now appends. The final write is
`_merge_hooks_owned` (install.sh:2789+) — ownership-scoped drop-then-append per
(event, script), foreign entries preserved; `build_and_write_settings` (2905) writes the
merged result wholesale; the plugin step (`_claude_plugin_step`, 3144) touches only
marketplace/plugin JSON, never hooks. The uninstall path (3379-3408) removes per script:
`our_scripts` parses the guarded command correctly (`split($hdir + "/")[1:][]` +
`split(" ")[0]` → `["timers_hook.py"]` — verified by the uninstall-survival test).

**3. The Notification append — what the old replace was hiding.** In registry order
telegram(3) runs *before* amux(5)/keep-awake(6), whose Notification entries are
append-form — so the old replace never actually lost a `permission_prompt` entry in a
standard run; it was latent-dangerous (any future feature before telegram wiring
Notification would be clobbered) and the docs were wrong. Now both events append; having
`idle_prompt` + two `permission_prompt` entries is **correct** (two distinct owners) and
idempotent across repeated `--yes`: each entry's script is re-wired by its own feature,
so `_merge_hooks_owned` drops the old and appends the new exactly once — mutation R_b
below proves the tests detect the duplicate case, and the pre-existing
`test_reinstall_does_not_duplicate_entries` still guards the timers side.

**4. The five tests assert real values** (tests/test_unit_installer.py:1887-1975):
exact matcher `CronCreate|CronDelete|CronList|ScheduleWakeup`, exact guarded command
string, exact per-event script lists, exact counts (== 1 everywhere), exact
Notification matcher lists. None can pass against a clobbering installer: R_a turned
four of them red. The keep-path test (`test_telegram_install_keeps_timers_when_
statusline_is_kept`, 1957) staying green under the reverted form is **by design and the
fixer's explanation is right**: under `--only telegram` the replace operated on an empty
`HOOKS_JSON`, so that path was never lossy — it is a guard, not the defect detector.

**Fidelity gap (LOW):** the replay fixture `test_replay_repairs_the_broken_live_state`
(1928) reproduces the broken state faithfully for *our* entries (timers PostToolUse
removed; telegram `*` and timers SessionStart/SessionEnd present; manifest from a real
first install) but does **not** add the airlock-style foreign groups the real
settings.json carries. Foreign-entry survival through the merge is covered separately
(`_settings_with_foreign_hook` + `test_foreign_pretooluse_survives_permission_hooks_
install`, tests/test_unit_installer.py:1375-1409), so nothing is untested — but the
fixture would be stronger with one foreign group in PostToolUse.

**5. Docs and task file** — `docs/installer.md:157-162`: telegram block now lists
`PostToolUse(*)` (with the append note) and `Notification(idle_prompt)`; the wrong
`Notification(permission_prompt)` line is gone (that matcher belongs to amux and
keep-awake). `tasks/59_timers_in_statusline.md:260` I7 states the defect and fix and
points at the five tests. Both match the code. The fixer's two untouched pre-existing
docs staleness notes (permission-hooks block, amux block) check out as pre-existing.

## Issues Found

### Issue 12: [severity: LOW] (new finding, pre-existing, out of this fix's scope) — a targeted single-feature update drops co-owners' entries on shared-script events

- **File:** `install.sh:2789-2820` (`_merge_hooks_owned` keep rule)
- **Problem:** Ownership is keyed (event, script). `notification_hook.py` is wired by
  telegram, amux AND keep-awake. A targeted `--only telegram` (or `--only keep-awake`)
  update on a full install re-wires `notification_hook.py`, so the merge drops **all**
  existing Notification entries running that script — including amux's and keep-awake's
  `permission_prompt` entries, which are not re-appended because their features don't
  run. Identical behaviour under the old replace form (pre-existing; the fix neither
  causes nor worsens it). Same class applies to any shared script.
- **Fix (future task, not this one):** key the drop on (event, script, matcher) or
  re-wire co-owners, or document `--only` as "update exactly these features' wiring" —
  worth deciding before someone does a targeted telegram update on the workstation.

### Issue 13: [severity: LOW] — replay fixture lacks the live state's foreign groups

- **File:** `tests/test_unit_installer.py:1928-1955`
- **Problem/fix:** as described above; add one foreign hook group to the broken-state
  fixture (PostToolUse and/or SessionStart) and assert it survives the replay.

## Mutation proofs

Protocol: `cp` backup → mutate → run `python3 -m unittest
test_unit_installer.TestTimersHookWiring` (from `tests/`, `CLAUDE_INSTALL_NO_EXTERNAL=1`)
→ `cp` back → sha256 restore check. All three restored byte-identical (final gate green).

| # | Mutation | Result |
|---|---|---|
| R_a | telegram jq reverted to the replace form | **RED — exactly the 4 tests the fixer reported** (`test_posttooluse_entry_survives_telegram_install`, `test_replay_repairs_the_broken_live_state`, `test_statusline_telegram_amux_keep_awake_coexist`, `test_telegram_uninstall_keeps_timers_posttooluse`); `test_telegram_install_keeps_timers_when_statusline_is_kept` green by design ✓. First attempt misfired (my reconstructed anchor missed four comment lines in the Notification block — PATCH-NOT-UNIQUE, no tree change); redone with file-exact anchors. `bash -n` clean under the mutation. |
| R_b | ownership-scoped drop disabled (`(($s - $rewired) == $s) and …` → `…` only), so existing entries survive re-wiring → duplicates on replay | **RED** — `test_reinstall_does_not_duplicate_entries`, `test_replay_repairs_the_broken_live_state`. The duplicate case IS caught. |
| R_c | uninstall removal made event-clobbering (`($s - $rm) == $s` → `($s \| length) == 0` — keep only foreign entries) | **RED** — `test_telegram_uninstall_keeps_timers_posttooluse`, `test_timers_entries_coexist_with_keep_awake_and_amux`. The per-script ownership test is not vacuous. |

## Suite results (after the last tree write)

| Command | Result |
|---|---|
| `CLAUDE_INSTALL_NO_EXTERNAL=1 python3 tests/run_all_tests.py --module unit_installer` | **Ran 245 tests — OK** (238.8 s; 240 → 245, +5 as claimed) |
| `… --module installer_migration` | Ran 14 tests — OK (19.6 s) |
| `… --module installer_agent_rows` | Ran 17 tests — OK (20.2 s) |
| `bash -n install.sh` | PASS (before and after every mutation) |

Expected full-suite gate: 3669 + 5 = **3674**, same skips. `./install.sh` never run
against the real home in any mode; no writing git command used; only the four in-scope
files touched.

### Final gate

`sha256sum -c /tmp/task59_sha_before_review3.txt` → **all four files: OK** (exit 0).
`git status --short`:
```
 M docs/installer.md
 M install.sh
 M tasks/59_timers_in_statusline.md
 M tests/test_unit_installer.py
?? plugins/agent-rows/tsconfig.json
```
Exactly the expected shape; `plugins/agent-rows/tsconfig.json` untouched.
`~/.claude/timers_hook_debug.log` missing ✓; `~/.claude/timers` exists — manager's live
install artifact (03:23, only `.lock`), attributed above, not a review leak.

## Is it safe to re-run `./install.sh --yes` on the workstation now?

**Yes.** Reasoning: the repair path is exactly `test_replay_repairs_the_broken_live_state`
— a replay re-runs statusline and telegram (both recorded installed), each re-wires its
own entries, `_merge_hooks_owned` drops the existing entries running the re-wired scripts
(`timers_hook.py`, `posttool_hook.py`, `notification_hook.py`, …) and appends the fresh
ones, so the missing timers `PostToolUse` entry is restored, telegram's stays at one, and
the timers `SessionStart`/`SessionEnd` entries are not duplicated. The four-feature
coexistence test covers the realistic full set. No feature after statusline can clobber
the entry any more (all append-form now; permission-hooks' replace owns only single-owner
events). The mutation R_b confirms the tests would catch a regression to duplication.

**Check afterwards in the live `~/.claude/settings.json`:**
1. `PostToolUse` contains the timers entry exactly once — matcher
   `CronCreate|CronDelete|CronList|ScheduleWakeup`, command
   `[ -f /home/anton/.claude/hooks/timers_hook.py ] || exit 0; python3 …timers_hook.py` —
   plus telegram's `*` → `posttool_hook.py` and the foreign groups, unchanged;
2. `SessionStart`: exactly one timers `*` entry (plus foreign); `SessionEnd`:
   `keep_awake_hook.py`, `spawn_producer_hook.py`, `timers_hook.py`, each once;
3. `Notification`: `idle_prompt` + two `permission_prompt` entries, no duplicates;
4. foreign/airlock groups byte-identical to before the re-run (diff the file);
5. the statusline feature probe passes (no "needs update" left), and functionally:
   `CronCreate` a one-shot two minutes out in a scratch session → `⏰` appears within
   30 s, disappears after it fires.

## Questions for User

1. Issue 12 (shared-script `--only` updates drop co-owners' Notification entries) —
   pre-existing design tradeoff; fix now, or document `--only` semantics in
   `docs/installer.md`?
