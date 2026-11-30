# Review Report 2 - 54-03 installer (second pass)

## Verdict: PASS

## Completeness Check
- Issue 1 (path normalisation): fixed. `_norm_path` strips trailing slashes, then `readlink -f --`, and falls back to the slash-stripped raw string. Both the stored path and `SCRIPT_DIR` go through it. The `::absent::` and `::other::` sentinels skip it. A stored path that no longer exists falls back sensibly (GNU `readlink -f` resolves a missing last component, and otherwise the raw string is used). A moved checkout still differs, so `test_moved_checkout_removes_then_adds` still removes then adds.
- Issue 2 (unreadable lists): fixed in the tests. Both the `marketplace list` and `plugin list` tests assert the warning text, no state-changing calls, and exit 0 (via `self.ok`). The marketplace test also asserts the status line. The stub's `garbage` mode matches exactly one list command, so each test hits the intended branch.
- Full `git diff install.sh` re-read. No new findings. The old subagent.py install and the settings key are retired, with cleanup on every install and uninstall. The plugin step runs after the settings write and never aborts the install. `bash -n` is clean. Shellcheck (warning level) shows nothing in the changed ranges.

## Mutation results (install.sh backed up to /tmp/54-03-mut2/install.sh.bak, restored with cp, `cmp` identical)
1. The comparison reverted to a plain `"$mkt_path" == "$SCRIPT_DIR"`. Result: 3 FAIL (symlinked checkout, stored symlink, trailing slash). The 14 other tests passed.
2. `readlink -f` neutralised, with only the slash-stripping kept. Result: 2 FAIL (both symlink tests). The trailing-slash test still passes, as expected. So each normalisation step is covered by its own test.

## Test runs
- Installer module: 17 tests, OK (unmutated, from the fix report). Under the mutations it ran 17 with 3 and then 2 failures.
- Full suite: Ran 3313, OK (skipped=2). Log: /tmp/54-03-review2-suite.log.
- After restoration, `git status --short` shows the same set as at the start (install.sh and the other files modified, the test file untracked). No files other than this report were changed.

## Issues
### LOW 1 - `readlink -f` portability (informational, no change required)
`readlink -f` is absent on macOS before 12.3. install.sh uses no other `readlink` or `realpath`, and `SCRIPT_DIR` is built with `cd && pwd`. On such a Mac, `readlink` fails and the code falls back to the raw string. That is the pre-fix behaviour: at worst a harmless remove and re-add when the stored path differs only by a symlink. It never aborts. Optional hardening: use `cd -P "$p" && pwd -P` for directories. This is not a blocker.

## Invariants
Nothing touched the real HOME or `~/.claude`, and no real `claude plugin` command was run. Only the stub was used, via the test seam. Nothing was written into dev-mods.

## Questions for the user
None
