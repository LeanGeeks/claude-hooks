# Review 2 - 51-07 (docs and installation)

Verdict: PASS with 1 LOW (non-blocking). The first review's MEDIUM is resolved.

## Verified
- MEDIUM fixed. `test_async_questions_md_values_match_code` builds its expected strings from `qll.DEFAULT_RECONCILE_INTERVAL_S`, `MIN_RECONCILE_INTERVAL_S` and `ON_APPLIED_TIMEOUT_S`, which it imports and does not duplicate. It scopes its checks to the reconcile, on_applied and --apply-relay sections.
- Mutation 1 (documented default 3600 -> 999): test_async_questions_md_values_match_code FAILS.
- Mutation 2 (after_seq text inverted to "`after` wins"): test_architecture_md_documents_the_feed_wire_fields FAILS.
- Harmless rewording elsewhere in the same file ("Besides" -> "Apart from", "lost" -> "dropped") leaves the suite OK (69 tests).
- After each mutation I restored the file with cp. diff against the backup was empty, and `git status --short` is unchanged.
- LOW reconcile wording: matches load_listen_config (questions_listen_lib.py:934-948). A positive value is raised to 60, 0 disables, and a negative or non-numeric value (including bool) is refused with a warning and 3600 is used.
- LOW diagram line: `?after=&after_seq=&wait=25` is correct, since app.py:1202 takes `after_seq`.
- LOW escalation note: correct. app.py:665-679 stores no escalation when the target is in the same chat. reaper.py:1150-1172 clears escalate_at without sending a copy.
- LOW --apply-relay result list and exit-2 list: match `_APPLY_RELAY_SAYS` and `_APPLY_RELAY_OK` in shell/claude-questions:948-1008. Exit 0 for applied, already, acked, cancelled, expired, open, unchanged. Exit 2 for everything else (not_found, unreachable, missing, pending, skipped, unknown). Exit 1 when no relay is configured.
- Nothing else is wrong in the whole diff. The tests are 69 OK on the module.

## Issues
1. LOW - tests/test_unit_questions_diagnostics.py (values_match_code, around the `(default\n`3600`` and `is\nused` asserts) and the after_seq regex. The asserts depend on the doc's current line wrapping. Re-wrapping the reconcile paragraph would fail the test even though the content is unchanged. Optional fix: normalise whitespace with `" ".join(recon.split())` before asserting.
