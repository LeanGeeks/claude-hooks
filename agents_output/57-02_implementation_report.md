# Implementation Report - 57-02 Client: escalated-answer provenance

## Summary
Implemented task 56's client half: when the listener's answer feed carries the
`escalated: true` marker that 57-01 added, the queue's answer block now records
`**Answered by:** @hpl (answered by Product lead) · …` — the asked-of role (the index
entry's, unchanged) plus the default role's title as the decider, 15-05 §3's
attribution. Unmarked shapes (explicit False, the key absent on an old relay) render
byte-identically to today, the chat's finalize text is untouched, and the marker is
carried through pending retries and the sidecar so a delayed write attributes exactly
as the first attempt would have. Module suite 185 → 195 (+10 tests), full suite green.

## Files Created / Files Modified
- `.claude/hooks/questions_listen_lib.py` — all listener changes:
  - `process_answer` decodes `escalated = bool(row.get("escalated"))` (top-level feed
    key, exactly where 57-01 puts it) and threads it into `_apply` and `_terminal`.
  - `_answered_by` gains keyword-only `escalated`/`store`; the unmarked return is the
    same expression as before (`@{role}` / `telegram`). Marked answers append
    ` (answered by <title>)`. New `_default_role_title` static helper resolves the
    title from `roles_config.load_catalog` — the one catalog parser every hook
    already shares; falls back to the literal `Operator` on no config / unparseable /
    no default role / no store.
  - `PendingApply` gains `escalated: bool = False`, serialized only when True (the
    same absent-key rule as the relay's feed field, so old index files parse
    byte-identically); `_terminal` sets it on both the new-record and refresh paths;
    `retry_pending` and `_sidecar` pass `pending.escalated` back through.
  - `answer_row` (the reconcile / `--apply-relay` path) carries the marker from the
    raw `answer_json` up to a top-level row key, matching the feed's shape, so a
    settle applies the same provenance as the feed would.
- `tests/test_unit_questions_listen.py` — fixtures extended (`_answer_row` keyword
  `escalated`; the fake's per-id endpoint surfaces the marker inside `answer`, as the
  new relay's `answer_json` does) and a new `TestEscalatedAnswerProvenance` class with
  10 tests: marked → suffixed line (+ chat finalize asserted unchanged); explicit
  False → today's line; no key at all → today's line; `answer_row` carry/absence;
  full `settle_from_relay` suffixed apply; pending record round-trips through an
  actual retry; serialization absent-key rule; escalated sidecar; Operator fallback
  via a roles.toml with `[questions]` but no default role; `_default_role_title(None)`
  → `Operator`.

Not touched, per constraints: `relay-server/`, `questions-mcp/`, `_finalize_text` (the
chat render), late-answer recording semantics beyond the suffix, `install.sh`.

## Verification
- Compile/import: PASS — `python3 -m py_compile` on both changed files; module imports
  clean; `PendingApply` round-trip and the decode matrix (absent/False/None/0 →
  today's string; True → suffixed) exercised directly.
- Module suite: **195 passed**, `python3 tests/run_all_tests.py --module
  unit_questions_listen` (was 185 before: +10 new tests; no pre-existing failures).
- Full hooks suite: **3636 passed, 0 failed, 4 skipped** — `python3
  tests/run_all_tests.py` (exit 0). The 4 skips are pre-existing and environmental:
  three in `test_unit_python_compat` (no pre-3.11 interpreter with tomli on this
  machine) and one opt-in live-spawn test needing tmux + model auth.
- Installed (install.sh --yes re-run): no (57-06's job). Note the repo hook must be
  installed before any of this takes effect outside tests.

## Decisions
- **Title source**: the 15-05 authority is `resolve_destination(catalog, bindings,
  None).title`; the title alone is read off the same catalog via
  `roles_config.load_catalog` keyed on `store.config.roles_path` (the workspace's own
  roles.toml, found by the listener's `_find_roles_toml` inside `resolve_target`).
  Passing `path=` explicitly is load-bearing: `load_catalog` with no path would honour
  `CLAUDE_PROJECT_DIR`, which the listener deliberately never does.
- **The suffix lives in `_answered_by`, not the store**: the store's
  `render_answer_block` renders whatever `answered_by` it is given through
  `_sanitise_inline`, so a multi-line title cannot forge queue structure (the store's
  own injection test covers that escaper) and no store code changed.
- **Decode is truthiness-based** (`bool(row.get("escalated"))`), mirroring the relay's
  own `if answer.get("escalated")`: the key is only ever present as True, so every
  absent/falsy shape degrades to today.
- **Marker persists on `PendingApply`** (not recomputed on retry): a retry has no feed
  row, and the sidecar runs after `max_attempts` without one either — carrying the
  flag on the record is the only way the delayed write attributes correctly. Key
  omitted unless True, so old pending records and old index files are byte-identical
  (P0-5).
- **`answer_row` carries the marker too**: the reconcile pass reads the per-id
  endpoint, whose `answer` dict is the raw `answer_json` (which 57-01 marks); without
  this a feed-missed escalated answer would reconcile unsuffixed.
- **The `for:` line consistency 56 asks for** ("not a plain `@operator`") holds: the
  queue's `Routed to: @hpl` and the answer line's `@hpl (answered by …)` keep the same
  asked-of alias; only the decider is added.

## Blockers
None.

## Questions for User
None.
