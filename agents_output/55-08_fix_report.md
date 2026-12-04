# 55-08 fix report

Verdict: PASS. Test-only change. No production code changed (limits_lib.py and limits_sampler.py md5 identical to before the mutations).

## Tests added
- `tests/test_unit_limits_lib.py`, `TestSeveralRoots`:
  - `test_register_root_blocks_while_samples_lock_is_held` (finding 1a): holds `samples.lock` via a second `_FileLock` fd, runs `register_root` in a thread, asserts it has not finished after 0.4 s (Event wait) and wrote nothing, then after release it finishes (True) and the pair is present.
  - `test_register_root_rereads_the_registry_inside_the_lock` (finding 1b): `read_roots` is patched so the first (pre-lock) call returns a stale snapshot and then a concurrent writer adds pair B to roots.json; asserts both pairs survive and at least 2 reads happened.
- `.claude/statusline/test_limits_sampler.py`, new `TestLockedRegistry`:
  - `test_registry_read_and_write_are_under_the_lock` (finding 2): mirrors the gate-lock test; asserts the event order lock, roots-read, roots-write, unlock for `_register_root`.
- No sleeps over 0.4 s; Event-based.

## Mutation results (cp backup, restored, md5sum -c OK for both files)
| Mutant | Result |
|---|---|
| lib `register_root` without the lock | KILLED by `test_register_root_blocks_while_samples_lock_is_held` (only failure, of 82) |
| lib `register_root` without the fresh re-read | KILLED by `test_register_root_rereads_the_registry_inside_the_lock` (only failure, of 82) |
| sampler registry write without the lock | KILLED by `test_registry_read_and_write_are_under_the_lock` (only failure, of 61) |

## Suites
- Lib alone: 82 OK (was 80). Sampler alone: 61 OK (was 60).
- Statusline (Fri 07:06 UTC, in the PEAK HOURS window): all files OK except the 3 known time-of-day failures, not ours: `test_ccr_quota` 1 (`test_render_claude_lg_line`), `test_glm_quota` 2 (`test_expired_cache_offline_serves_stale`, `test_fresh_cache_renders_credit_quota`).
- Hooks `python3 tests/run_all_tests.py`: totals line `Ran 3489 tests in 357.450s` / `FAILED (failures=1, skipped=4)`. The one failure is `test_installer_limits.TestInstalledSamplerIsActive.test_without_the_sampler_next_to_it_the_statusline_writes_no_state`: two subprocess runs straddled a wall-clock second/minute boundary ("reset 64:25" vs "64:24"). A clock flake, unrelated to this change. The file re-run alone 3 times: 14 OK each time. Excluding that flake: 3488 OK, skipped=4.

## Final state
`git status`: same file set as at start (9 modified, the two untracked 55 / 28 paths; plus this report). `git diff --stat`: 9 files, 1070 insertions, 61 deletions (was 977/61: the +93 is the new tests). Nothing committed.
