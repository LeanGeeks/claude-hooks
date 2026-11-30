# 51-07 — Docs and installation

**Status:** todo · **Depends on:** 51-01…51-05 (and 51-06 if it ran)
**Read first:** [architecture.md](./architecture.md) whole · `docs/async-questions.md` · the top-level
`architecture.md` (its `/v1/answers` section) · `tasks/23_async_questions/architecture.md` (the feed contract) ·
`relay-server/README.md` · `install.sh` (what it installs for the listener and `claude-questions`)

## Scope

- **The feed contract:** `after_seq`, `answer_seq` on rows, why the cursor is the answer order, and the
  rollout matrix. Document it where the feed is documented today (top-level `architecture.md`), with a short
  pointer from epic 23's architecture. Do not rewrite epic 23's history; add a dated note.
- **`docs/async-questions.md`:**
  - reconcile and `reconcile_interval`;
  - `claude-questions --apply-relay`, as the way to recover a stuck answer;
  - the full option text;
  - that `escalate_after` counts active time, and that an escalation into the same chat is dropped;
  - `on_applied`, only if 51-06 ran.
- **`claude-questions --status`:** the doc's example output shows the seq watermark and the reconcile line.
- **`install.sh`:** confirm that nothing new needs installing (the listener and `shell/claude-questions` are
  already installed; the `relay_server` client is linked via `.pth`). If something does, add it. Run
  `./install.sh --yes` only if the task cannot be verified otherwise; never `--all`.
- **Docs-consistency tests:** if the suite has tests that check docs against code (CLI usage text, config keys),
  extend them for the new flag and key.

## Done when

- Every new flag, config key, wire field and outcome value is documented once, in its canonical place.
- The hooks and relay suites are green.
