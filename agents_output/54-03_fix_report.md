# 54-03 Fix report

## Issue 1 (LOW) - marketplace same-path check
- Change: `install.sh` new `_norm_path` helper (strips trailing slashes, `readlink -f`, falls back to the raw string if the path is gone) and `_claude_plugin_install` now compares `_norm_path "$mkt_path"` with `_norm_path "$SCRIPT_DIR"` (skipping the `::absent::`/`::other::` sentinels). A genuinely moved checkout still differs and is removed/re-added.
- Tests (`tests/test_installer_agent_rows.py`): `test_symlinked_checkout_matching_resolved_stored_path_is_not_churned` (installer run through a symlink, stored realpath), `test_stored_symlink_path_matching_resolved_checkout_is_not_churned` (reverse), `test_trailing_slash_in_stored_path_is_not_churned`; existing `test_moved_checkout_removes_then_adds` still passes. `install()` gained a `script=` parameter.

## Issue 2 (LOW) - non-JSON list output
- Stub gained a `garbage` mode (prints non-JSON for one named list command). Tests `test_unreadable_marketplace_list_warns_and_changes_nothing` and `test_unreadable_plugin_list_warns_and_changes_nothing` assert the warning, no state-changing call, exit 0 (and the status line for the marketplace case).
- No product change needed; existing code already behaved so.

## Results
- Module `installer_agent_rows`: 17 tests OK.
- Full suite: Ran 3313, OK (skipped=2). `bash -n install.sh` clean. Log: /tmp/54-03-fix-suite.log.
- No mutation testing done.

## Files changed
install.sh, tests/test_installer_agent_rows.py (docs/installer.md untouched; behaviour description unchanged).

## Questions for the user
None
