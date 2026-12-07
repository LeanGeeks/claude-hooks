# 55-05 Fix report

Files touched: tests/test_installer_limits.py, docs/limits-tracking.md, this report. install.sh unchanged (no bug found; sha256 8ca8d290... identical to the pre-mutation backup).

## MEDIUM - manifest replay pins other features
`TestLimitsManifest` now seeds a sandbox manifest (installed: statusline, claude-history, profiles; skipped: questions; no `limits` entry). Both tests snapshot every other feature's recorded `state` + sub-options and the sha256 of every file under the sandbox HOME (excluding the manifest, timestamped backups and `__pycache__`, which legitimately change) before the run.
- bare `--yes`: `limits` reported as newly offered and not installed (files absent, probe fails); other features' states and files unchanged; questions still skipped, not installed.
- `--yes --with limits`: limits installed; others unchanged; only new files are limits ones; questions still not installed.
Mutation (cp backup, restored from the backup, sha256 verified, git status shows only the expected files): `--with` also sets `FEATURE_ACTIONS[questions]=install` -> `test_with_limits_installs_it` fails; bare-`--yes` test (no --with) correctly unaffected. An intermediate run showed a pycache-flake in my file-hash snapshot; fixed by excluding `__pycache__` and then 4 clean reruns.

## LOW - guide wording
Quoted output now matches real runs (temp CLAUDE_LIMITS_STATE_DIR, nonexistent relay config): `mirror <state dir>/mirror.sqlite does not exist (no data)` plus the "no mirror yet" note; `sampler        installed next to statusline.py` / `sampler        not installed`.

## LOW - negative control
Renamed `test_without_the_sampler_next_to_it_the_statusline_writes_no_state`: same installed statusline.py and payloads; sampler moved away -> no state dir, no sync marker; moved back -> sample written; status-line stdout identical in both cases.

## LOW - chmod +x: accepted, no change.

## Runs
`--module installer_limits`: 14 OK. Full suite: Ran 3471, OK (skipped=4), no TestTrapHandlerAgainstRealBash flake. No commit; tasks/28_agent_runtime_telemetry/ untouched.
