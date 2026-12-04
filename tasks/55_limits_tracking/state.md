# Epic 55 — State & orchestration

Read [brd.md](./brd.md) and [architecture.md](./architecture.md) first. Each task appends findings to
[opportunities.md](./opportunities.md).

**Numbering.** 53 is reserved by task 52 for renumbering the hand-edit fix. 54 is the agent-rows epic. This
epic is 55.

## Tasks

| # | Task | Status | Depends on | Notes |
|---|------|--------|------------|-------|
| 55-01 | [Relay: usage store, schema v7](./55-01-relay-usage-store_sonnet.md) | done | — | `relay-server/` only. Live only after 55-06. |
| 55-02 | [Meter sampler in the status line](./55-02-meter-sampler_sonnet.md) | done | — | `.claude/statusline/` only. The hot path. |
| 55-03 | [`limits_lib` + CLI: scan, push, pull, status](./55-03-scanner-push-cli_opus.md) | done | 55-01, 55-02 | Stateful and incremental; privacy tests. |
| 55-04 | [`claude-limits report`](./55-04-report_opus.md) | done | 55-03 | NNLS, bootstrap, ground-truth tests. |
| 55-05 | [Installer feature `limits` + operator guide](./55-05-installer-and-docs_sonnet.md) | done | 55-02, 55-03, 55-04 | |
| 55-06 | [Deploy the relay, install on h02](./55-06-deploy-and-install-h02.md) | done | 55-01..55-05 | **Orchestrator.** The relay redeploy needs operator consent (3 users). |
| 55-07 | [Install on the other machines](./55-07-other-machines_human.md) | todo | 55-06 | **human** (operator). Does not block the verdict. |
| 55-08 | [A second subscription in its own config dir](./55-08-second-config-dir_sonnet.md) | done | 55-06 | Architecture rev 3 (§2.7). Orchestrator installs on h02 after the commit. |

## Phase 0 — decisions locked before any task agent

brd D1–D7. They were locked by the orchestrating session on 2026-12-03 under the seed's grant ("design and
transport are yours"):

- **P0-1 — The relay is the store** (D1).
- **P0-2 — Status-line sampling by per-session change and freshness,** with a 5-minute machine gate (D2).
- **P0-3 — Transcripts, not hooks,** for tokens (D3).
- **P0-4 — Raw counts on the wire; weights only in the report** (D4).
- **P0-5 — Every estimate carries a 90 % day-block bootstrap interval and its n** (D5).
- **P0-6 — A new feature `limits`,** requiring `statusline`, default install, added on existing machines with
  `--yes --with limits` (D6).
- **P0-7 — The identity rules** (D7).

## Cross-task invariants

1. **No number claims more than the data supports.**
   - An estimate is never printed without its interval and n. Below the thresholds it reads "insufficient
     data".
   - A test that pins a fitted value without checking that its interval contains the truth is a defect.
2. **Nothing touches the live system before 55-06.**
   - No agent runs `./install.sh` in any form against the real `HOME`. This overrides
     `docs/prompts/implementer.md` Step 5.
   - No agent runs `docker` or `docker compose`, or touches the running relay or its volume.
   - No agent contacts the real relay URL.
   - No agent writes to `~/.claude/`, `~/.local/state/claude-limits/` or `~/.config/claude-tg-relay/`.
   - Reading `~/.claude/projects` is allowed only for the dry runs that 55-03 and 55-04 specify: temp state
     dir, no relay config.
3. **The status line's output does not change,** and the eight existing statusline test files pass unchanged
   (205 tests).
4. **Privacy (R5, architecture §8).** Only §4's fields leave a machine. The client builds rows field by field
   and the relay rejects extra fields. The installation token is never printed or logged.
5. **Stdlib only on the client** (architecture §1).
6. **Shared checkout.**
   - Other epics may be in flight. Agents never run repo-wide git operations (`stash`, `checkout .`,
     `reset`, `clean`).
   - Commits go by pathspec, for this epic's files only.
   - The untracked `tasks/28_agent_runtime_telemetry/` is not ours. Never add, move or delete it.
7. **Nothing in `/home/anton/hyppie-flow` is edited** (the seed's rule).

## Notes for the orchestrator

- **`agents_output/` is git-ignored but tracked.** Reports are committed with `git add -f`; tell the committer.
- **The committer only runs `git commit -F <file>`.** The manager writes the message file with the
  `Co-Authored-By` trailer given in the session.
- **Suites run in the foreground.** Tell agents not to poll a running suite with `pgrep -f run_all_tests`.
  - Hooks: `python3 tests/run_all_tests.py` (about 5 min).
  - Statusline: `for t in .claude/statusline/test_*.py; do python3 "$t"; done`.
  - Relay: `cd relay-server && ./.venv/bin/python -m pytest tests -q`.
- **Reviewer mutation testing** uses a `cp` backup and restores from it, never `git checkout`. It then confirms
  with `git status` that the tree is as it was.

## Log

- **2026-12-03 — epic cut** from the hyppie-flow seed by the orchestrating session. Scoping measured brd F1–F9
  on h02.
- **2026-12-03 — baselines** at `ba87274`, each run in the foreground. `claude --version`: 2.1.335.
  - Hooks: `python3 tests/run_all_tests.py` — 3342 tests, OK (skipped=4), exit 0, 305 s.
  - Statusline: 205 tests, all OK. Per file: `test_additional_vendor_pricing` 17, `test_cache_freshness` 50,
    `test_ccr_quota` 26, `test_cost_engine` 10, `test_deepseek_pricing` 12, `test_glm_quota` 40,
    `test_hardening` 15, `test_subagent` 35.
  - Relay: 370 passed.
- **2026-12-03 — 55-01 in progress.** Implementer (sonnet) spawned.
- **2026-12-03 — operator consent for the 55-06 relay redeploy** (AskUserQuestion): "Yes, deploy when ready".
  The orchestrator redeploys once 55-01..55-05 are committed and green.
- **2026-12-03 — 55-01 done.** Relay suite 370 → 441.
  - Review 1 PASS with 3 LOW: the seq counter was read before the transaction; an oversized `after_seq` gave a
    500; a bool was accepted as a pct.
  - The fix adds `BEGIN IMMEDIATE` around seq allocation, clamps `after_seq` to 0..2**62 (as `limit` is
    clamped), and rejects bool pcts. 6 tests.
  - Review 2 PASS. Each fix's test fails without it. Every `write_batch` exit path leaves no open transaction.
  - **Accepted LOW (review 2):** if a future route ever left an implicit transaction open on the shared
    connection, a batch would 500 on `BEGIN IMMEDIATE`. None does today; a suite-wide `in_transaction` check
    found 0 leaks. Not fixed.
  - **Accepted (review 1):** empty `model`/`project`/`entrypoint` are allowed. The spec gives only maxima,
    the client sends `unknown`, and an empty string carries no content.
  - 5000-bucket batch: 0.07–0.10 s. Four existing tests had their schema-version assert moved from 6 to 7,
    and nothing else.
  - Reports: `agents_output/55-01_{implementation,review,review_2,fix}_report*.md`.
- **2026-12-03 — 55-01 committed** as `d6d081c` (25 files, with the epic folder and stub).
- **2026-12-03 — 55-02 in progress.** Implementer (sonnet) spawned.
- **2026-12-03 — 55-02 done.** Statusline tests 205 → 247 (+42 in `test_limits_sampler.py`). The existing
  205 are unchanged, and the `statusline.py` diff is the 7-line call site only.
  - Review 1 PASS with 2 MEDIUM and 4 LOW.
    - M1: no test pinned that a decreasing mark is not fresh.
    - M2: the `.git`-ancestor inert rule would silently disable the installed copy under a dotfiles repo at
      `~`. architecture §2 is now rev 2, the realpath-of-installed-dir rule.
    - L1: a real-CLI spawn when only the state dir is overridden.
    - L2: the gate read was outside the flock.
    - L3: a missing previous mark counted as fresh.
    - L4: a future-dated stamp suppressed syncs.
  - One fix closed all six. Review 2 PASS with 0 issues; a mutation of each fix is caught.
  - Budget: common case 0.014–0.015 ms/call, write case 0.20–0.23 ms/call (targets 2 ms and 5 ms).
  - Reports: `agents_output/55-02_{implementation,review,review_2,fix}_report*.md`.
  - **Found:** this repo's `.claude/settings.json` `statusLine` points at a workstation-only path. Sessions
    started in this checkout on h02 therefore have no status line and produce no samples
    (opportunities.md). For 55-06, live samples come from sessions in other projects.
- **2026-12-03 — 55-02 committed** as `18c9c16` (10 files).
- **2026-12-03 — 55-03 in progress.** Implementer (opus) spawned.
- **2026-12-03 — 55-03 done.** Hooks suite 3342 → 3406 OK (skipped=4). `unit_limits_lib` has 64 tests; the
  implementer's 20 mutations are all caught.
  - **Dry run on real data** (temp state, no relay): first scan 1.98 s; 1402 files (797 skipped as older than
    the backfill); 19 694 messages in 1122 buckets; a no-op rescan takes 0.08 s. The 7-day totals reproduce
    brd F5 and F6: 13 626 calls; main sessions wrote only 1 h cache, sub-agents only 5 m.
  - Review 1 PASS with 4 LOW. It also ran the **real relay app on localhost with a temp DB**: rows land, a
    re-sync and a replay are no-ops, pull equals the relay, and the token never leaks.
  - **Orchestrator rulings on the 4 LOW:**
    - First-wins dedupe was measured: 0 of 10 445 repeated ids had differing usage. It stays, plus a
      `usage_conflicts` drift counter.
    - A skip at first sight now leaves the offset on a line boundary.
    - The bearer is refused over plain http to non-loopback hosts (`insecure_relay_url`); proxies stay
      enabled.
    - Truncate-then-regrow is an accepted limitation.
  - Review 2 PASS with 3 LOW. Two were spec wording, fixed by the orchestrator in architecture §2.2. The third
    was look-alike-host test cases, added by fix 2 (test-only, so no third review); they kill the surviving
    mutant.
  - The fixer also made the "nothing new" check compare against the recorded size. Review 2 verified it.
  - brd F7 corrected: `-us` applies to token classes only, per the docs.
  - Reports: `agents_output/55-03_{implementation,review,review_2,fix,fix_2}_report*.md`.
- **2026-12-03 — 55-03 committed** as `7f04e2e` (12 files).
- **2026-12-03 — 55-04 in progress.** Implementer (opus) spawned.
- **2026-12-03 — 55-04 done.** Hooks suite 3406 → 3457 OK (skipped=4); `unit_limits_report` has 51 tests.
  The 28-day × 3-machine × 500-replicate case runs in about 0.4 s.
  - The implementation asked for three rulings; all were accepted and recorded in architecture §6:
    - interpolated m(t), because the midpoint biased α low;
    - Bonferroni for the list-price verdict, because separate intervals false-alarmed 41 % of the time;
    - one rewritten stub test in `test_unit_limits_lib.py`.
  - **Orchestrator change, §6.2 rev 2.** The implementer found that one inverted fresh sample dropped every
    earlier interval in its window, which multi-machine lag makes routine. Now `hi` uses only usable fresh
    samples ≥ LAG = 60 s after t. An unusable one is counted and excluded, and drops nothing.
  - **Accepted, §6.4.** Every interval is the union of the time and drain placements of m. Under realistic
    0–45 s lag either placement alone covered the truth on 2–4 of 10 seeds; the union covers 8–10 of 10. The
    cost is about ±1.5–3 % width. Ground-truth WR-15: 2.37 [2.25, 2.54], truth 2.4.
  - Review 1 PASS with 1 MEDIUM and 3 LOW:
    - the gate was not applied to the hour, weekday and per-day tables;
    - an unbounded ratio still printed a point estimate;
    - `_widen` kept a narrow `ok`;
    - the assumed 0 was off the grid.
  - **Rulings:** gate the tables; print "not determined" for unbounded ratios; take the worse status; accept
    the assumed-0 behaviour and align §6.2. Fixed.
  - Review 2 PASS. It added 4 crafted thin-bin tests; every fix's mutation is caught.
  - **Real-data dry run:** no meter samples yet, so coverage says so and every fit reads
    "insufficient data (n = 0 …)".
  - Reports: `agents_output/55-04_{implementation,review,review_2,fix}_report*.md`.
- **2026-12-03 — 55-04 committed** as `55f8571` (12 files).
- **2026-12-03 — 55-05 in progress.** Implementer (sonnet) spawned.
- **2026-12-03 — 55-05 done.** Hooks suite 3457 → 3471 OK (skipped=4); `installer_limits` has 14 tests;
  `bash -n install.sh` is clean.
  - `limits` sits between `claude-history` and `questions`. An unmet `requires` promotes `statusline`, as the
    installer does already; a test pins it.
  - Two hunks in `test_unit_installer.py` followed from the new registry entry. The sub-option label moved
    from `10a` to `11a`; the manifest stores ids, not numbers, so this is harmless. A patched-order test
    drops limits' `requires`.
  - Review 1 PASS with 1 MEDIUM and 3 LOW:
    - the replay tests did not pin other features as unchanged;
    - `chmod +x` is untested;
    - two quoted outputs in the guide;
    - a near-trivial negative control.
  - **Rulings:** fix the MEDIUM, the guide and the negative control; accept the chmod LOW.
  - Fix: the replay tests now seed four features in mixed states and hash every sandbox file. A mutation that
    makes `--with` install a skipped feature fails them.
  - **No second review:** the fix is test-only plus guide wording, mutation-proven, with the suite green (as
    with 55-03's fix 2).
  - Upgrade path checked in a sandbox: a bare `--yes` offers `limits` without installing it; `--yes --with
    limits` installs only it.
  - Reports: `agents_output/55-05_{implementation,review,fix}_report.md`.
- **2026-12-03 — 55-05 committed** as `9898205` (10 files).
- **2026-12-03 — 55-06 done** (orchestrator, with operator consent).
  1. **Relay.**
     - Before: image `sha256:99defa71…`, schema 6; row counts binding_codes 9, idempotency_keys 126,
       installations 7, messages 9941, recipients 1.
     - `docker compose up -d --build` → image `sha256:29b66bfe…`, healthy, schema 7.
     - Every existing table's row count is unchanged. `usage_samples`, `usage_buckets` and `usage_counter`
       are new and were empty.
     - `/health` returns 200. `GET /v1/installations/me` with h02's token answers `1 anton-h02`. The export
       returned an empty page.
  2. **Install.** `./install.sh --yes --with limits` exited 0.
     - The four installed paths, plus `statusline.py`, are byte-identical to the repo.
     - `~/.local/bin/claude-limits` resolves, and the manifest says `limits: installed`.
  3. **First sync.** The status line spawned it by itself at 22:40:27Z: a scan of 1478 files (840 skipped as
     older than the backfill) in 2.21 s, and 1221 buckets pushed with 0 dirty.
     - A manual incremental `sync -v` took 0.16 s (3 files read, 2 buckets pushed).
  4. **Samples.**
     - The first fresh sample was at 22:40:57Z: 7 d = 60.0 %, `resets_at` 2026-12-08 05:00 UTC, `five_hour`
       null (the Ultra plan, as the operator said), from CLI 2.1.336.
     - A fresh heartbeat followed 300 s later, which is the machine gate as designed.
     - `pull` gave 1 sample and 1223 buckets. `report --offline` exited 0 and reports coverage correctly.
     - The report says nothing can be estimated yet ("insufficient data (n = 0 …)") and lists 8 meter-blind
       backfill days.
  5. **Relay side, read-only.** The `usage_samples` and `usage_buckets` columns are exactly architecture §4
     plus server bookkeeping (`installation_id`, `received_at`, `updated_at`, `seq`).
     - Projects are basenames: 7 distinct, at most 31 characters, none with `/`.
     - Models: opus-5-5, sonnet-5-5, haiku-5-5. Variants: standard and long.
  6. **Suites after the install:** hooks 3471 OK (skipped=4), statusline 247 OK, relay 441 passed.
     - The real state dir was fingerprinted before and after. The only changes came from the one live
       session; no test wrote there.
- **55-07 (other machines) is with the operator.** It does not block the verdict. The report-back is in
  `tasks/55_limits_tracking.md`.
- **2026-12-04 — 55-08 cut** at the operator's request. They sometimes use a second Claude subscription:
  until now by `/logout` + `/login`, from now on through a `CLAUDE_CONFIG_DIR` profile.
  - Architecture rev 3: §2 inert rule, §2.1 steps 5 and 7, §2.2 steps 1 and 4, §2.6, a new §2.7, §9. brd D7
    amended.
  - **Checked in the 2.1.336 bundle.** `.claude.json` and `.credentials.json` live in `$CLAUDE_CONFIG_DIR`
    when it is set. The status-line payload has no account field, so the config dir is the account signal.
  - **Found while scoping.**
    - `scan()` forgets every tracked file outside its single root.
    - The rev-2 inert rule disables the shared install under `CLAUDE_CONFIG_DIR`.
    - The machine gate is one entry for the whole machine.
  - **Not built:** per-session account records for in-dir `/login` switching, and `CLAUDE_CODE_OAUTH_TOKEN`
    profiles (opportunities.md).
  - 55-08 in progress. Implementer (sonnet) spawned.
- **2026-12-04 — 55-08 implemented.**
  - Hooks 3471 → 3487 OK (skipped=4).
  - Statusline 247 → 265. 3 failures are reported in `test_ccr_quota` (1) and `test_glm_quota` (2), all
    "PEAK HOURS". The implementer believes they are time-of-day dependent and unrelated, but did not show it.
    The reviewer is told to settle this against HEAD in a temp extract.
  - Sampler budget: common 0.029 ms/call, write 0.24 ms/call.
  - The implementer reports no deviations from §2.7. Reviewer (sonnet) spawned.
- **2026-12-04 — 55-08 review 1: PASS, 2 MEDIUM and 2 LOW.**
  - **M1 and M2:** the registry write's lock, and the lib's re-read inside it, were not pinned by tests. Three
    mutants survived. Ruling: fix (test-only).
  - **L1 (accepted, spec rule).** A lost `roots.json` plus a scan from another root forgets the default root's
    files. The `seen` table makes the re-read harmless.
  - **L2 (accepted).** The diffstat gap is the orchestrator's own state.md log entry, written after the
    implementer's report.
  - **The 3 statusline failures are pre-existing and not ours.** HEAD's extract fails identically in the z.ai
    peak window, Mon–Fri 06:00–10:00 UTC (`zai_peak_state` in `statusline.py`, unpinned clock). Recorded in
    opportunities.md.
  - Every other mutant was killed: forgetting, dedupe, expiry, gate key, old-format gate, inert rule, and
    registration order.
  - Fixer (sonnet) spawned.
- **2026-12-04 — 55-08 done.**
  - **Fix.** 3 tests were added:
    - `test_register_root_blocks_while_samples_lock_is_held`;
    - `test_register_root_rereads_the_registry_inside_the_lock`;
    - `TestLockedRegistry.test_registry_read_and_write_are_under_the_lock`.

    The three surviving mutants are now killed by name. No production change.
  - **No second review.** The fix is test-only and mutation-proven (as with 55-03 fix 2 and 55-05).
  - **Suites.**
    - Lib 82 OK; sampler 61 OK.
    - Statusline: 265 tests, with only the 3 known peak-window failures.
    - Hooks: 3489, with 1 failure, `test_installer_limits.test_without_the_sampler_next_to_it_the_statusline_writes_no_state`.
  - **That failure is a 55-05 test flake.** The test compares status-line output from runs about 1 s apart.
    The output holds reset countdowns from the real clock against fixed `resets_at`, so the runs can straddle
    a minute tick ("64:25" vs "64:24").
    - The orchestrator masks only the clock readings (`h:mm`, `Nd`) in that comparison.
    - The mutation check still holds: a sampler that prints `x` still fails it.
    - The file passes, 14 OK.
  - Reports: `agents_output/55-08_{implementation,review,fix}_report.md`.
- **2026-12-04 — 55-08 committed** as `78c6e06` (14 files) **and installed on h02** (orchestrator).
  - `./install.sh --yes` exited 0. The installed sampler, lib, report, CLI and `statusline.py` are
    byte-identical to the repo.
  - **Live.**
    - A manual `sync -v` read 6 files (174 new messages) in 0.04 s, forgot nothing, and pushed 19 buckets.
    - `status` shows one transcripts line, for the default root.
    - `roots.json` holds `(~/.claude/projects, ~/.claude.json)`.
  - **Second-root check through the installed code,** with a temp state dir, no relay and a fake second
    account file:
    - The installed `statusline.py`, run under `CLAUDE_CONFIG_DIR=<tmp B>` with no `rate_limits`,
      registered B.
    - A default-environment `scan` then read both roots (2.10 s, "2 transcript roots"). B's line was tagged
      with B's account, and the real root's buckets with the main account.
    - `status` listed both roots.
    - Nothing was written to the real state dir or the relay. The temp dir was removed.
