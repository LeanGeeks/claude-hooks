# Fix Report - 57-04

## Fix Applied
Docstring-only change to `_eager_terminal_edit` in `relay-server/relay_server/app.py`
(failure paragraph, ~:1600-1609). No code touched; the other two review LOWs
(force_reply double-doomed call, interleaving test gap) left as accepted, per
instruction.

Before (gist): "``render_dirty`` stays set for the reaper's cleanup sweep to retry"
— unconditional, implying every rejected eager edit leaves a retry net.

After (gist): the flag-survives clause is qualified — "``render_dirty`` stays set
for the reaper's cleanup sweep to retry, *when the row carried the flag*;
keyboard-only rows (ack-notifications) have none, so a rejected eager edit leaves
them no retry net — the keyboard simply persists, accepted (pre-57-04 that class
got no terminal edit at all)." Both cases now stated accurately, matching the
self-aware code at ~:1649-1651 ("had no flag to clear").

## Verification
- Compile: PASS (`python3 -m py_compile relay-server/relay_server/app.py`)
- Relay suite: 492 passed (was 492; `cd relay-server && ./.venv/bin/python -m pytest tests -q`, 7.93s, 0 failures)

## Blockers
None.
