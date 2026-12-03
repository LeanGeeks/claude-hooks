# Review Report - 55-02 Meter sampler in the status line

## Verdict: PASS (0 BLOCKER, 0 HIGH, 2 MEDIUM, 4 LOW)

py_compile and import OK. All statusline test files pass: 17+50+26+10+12+40+15+35 = 205 existing (unchanged) + 28 new = 233.
git diff of statusline.py is the 7-line call site only, after write_session_effort_state, before maybe_write_diagnostic/print.

## Section 2.1 fidelity (read against limits_sampler.py)
- Step 1: numeric check, bool and NaN rejected, no session_id returns, key = sha256(session_id)[:12] (matches D7 / _build_diagnostic_record, not the 16-hex form). OK.
- Step 2/3: session file written only when mark or values differ, via tmp + os.replace; no prev returns. Idle session writes nothing (test checks mtime and absence of sampler.json). OK.
- Step 4: `_grew` uses strict `>`, so a decreasing mark (e.g. /clear in the same process) is not fresh. OK in code, but see M1.
- Step 5: gate uses `now - written < 300`; suppressed at 299, allowed at 300 (tested). Different values always pass. Account read only inside the write branch. Line keys and order exactly match 4.1 (test asserts list equality). sample_id = sha256(machine|key|observed_at|values)[:24], deterministic and input-sensitive (tested).
- Step 6: separate try block after `_record`, so it runs on every call that gets past step 1, including baseline and idle calls. Stamp is touched (create + utime) before Popen. Popen uses start_new_session, DEVNULL x3, close_fds. No spawn when CLI file is missing (and no stamp touched). At most one per 300 s (tested with mocked Popen, plus a real stub that confirms it is a session leader).

## Inert repo copy (point 3)
- Ran statusline.py from the repo with HOME=temp and CLAUDE_LIMITS_STATE_DIR unset: prints the normal line, nothing created under HOME, no spawn (state dir resolves to None before step 6).
- Installed layout (~/.claude/statusline, no .git ancestor; install.sh copies with `cp`, not symlink, so realpath stays outside the repo): `_REPO_COPY` is False. OK.
- MEDIUM M2: the rule is "any .git ancestor up to /". I confirmed in a simulated install that a `.git` at the HOME-equivalent (dotfiles repo at ~) makes the installed copy inert (`_REPO_COPY` True), and it fails silently: no sampling, no error. Not the case on this machine (~/.git does not exist), so it does not block, but it is a plausible silent failure for other users. Robust rule: stop the upward walk before reaching `os.path.expanduser("~")` (and before CLAUDE_CONFIG_DIR's parent if set), i.e. only count a `.git` found strictly below HOME. A repo under ~ (like ~/.bin/claude-hooks) is still detected, the installed copy is not. Alternative: require both a `.git` ancestor and a sibling `install.sh` at that root.
- LOW L1: with CLAUDE_LIMITS_STATE_DIR set in the repo copy but CLAUDE_LIMITS_CLI unset, step 6 falls back to the real ~/.claude/bin/claude-limits and would really spawn. All tests set CLAUDE_LIMITS_CLI, so no problem today; just be aware for future tests that set only the state dir.

## Never raises / byte-identical output (point 4)
- observe is wrapped in an outer try; `_record` and `_maybe_spawn` each in their own try. Garbage inputs, unwritable state dir, corrupt session file and corrupt sampler.json are tested and swallowed. Nothing prints.
- Output tests really compare: (a) sampler off (repo copy, inert) vs on (state dir set, session file verified written, so the sampler actually ran) stdout equality; (b) statusline.py copied alone (import fails) vs present. Both assert non-empty stdout and returncode 0; the broken-state test also asserts empty stderr. OK.

## Budget (point 5)
Test-reported: 0.015 ms common, 0.20 ms write. I re-measured independently with my own script (scratchpad bench.py): existing session file, unchanged mark and values, fresh sync.stamp, CLI absent. I verified by wrapping `_read_json` that exactly one JSON read happens per call and that no sample/second file is produced, so it is the true path, not an early return. Results: 17.0, 15.9, 13.7 us per call (0.014-0.017 ms) over 1000 calls each; write case 0.203-0.208 ms/call in the suite. The figure is plausible: one stat + one 150-byte read from page cache, tmpfs-like, plus a sha256 of a short string. Far under 2 ms / 5 ms. The test asserts a 10 ms bound and prints both numbers, as the task allowed.

## Call site (point 6)
Guarded by provider and billing, import in try/except leaving `limits_sampler = None`, placed after write_session_effort_state. No other change. `import limits_sampler` resolves via the script directory in sys.path. OK.

## Concurrency (point 7)
- Appends: flock(LOCK_EX) on samples.lock, one write() of a single short line in append mode; lock released by close. Atomic tmp+os.replace for session file and sampler.json (tmp name includes pid, so two processes do not collide; cleaned up on failure).
- LOW L2: the machine-gate read happens outside the flock, so two sessions refreshing simultaneously with identical values can both pass the gate and append two lines (a duplicate within ~ms). The sample_ids differ (session_key differs), so the relay will not dedupe them. Harmless to the estimator (lower/upper-bound facts are idempotent) and the spec puts the lock only on appends; noting it only. No file corruption is possible. There is no concurrency test.
- Spec'd "on platforms without fcntl, skip lock": implemented.

## Mutation tests (restored from backup via cp, cmp confirmed identical, git status unchanged)
1. Remove machine gate (`if False:`): 2 tests fail (gate test, other-session test). Killed.
2. Treat a decreasing mark as fresh (`cur > prev` -> `cur != prev`): ALL 28 TESTS STILL PASS. Survived. -> M1.
3. Make first sight not return: still passes, but this is an equivalent mutant (pmark access on None raises and is swallowed by the outer try), so not informative; baseline behaviour is still covered by the explicit assertions.

## Issues
- MEDIUM M1: No test for "a decreasing mark must not count as fresh" (a point the review brief and BRD care about); mutation 2 survives. Add: baseline api_ms=5000, then api_ms=100 with unchanged values gives no sample line.
- MEDIUM M2: HOME-in-git makes the installed copy silently inert (above). Propose bounding the walk at HOME.
- LOW L1: real CLI fallback when only the state dir is overridden.
- LOW L2: gate check outside the lock allows rare duplicate lines.
- LOW L3: `_grew` treats "previous component None, current numeric" as fresh. A payload briefly lacking `cost` followed by one with it yields fresh=true without growth. Spec says "grew"; harmless in practice but deviates.
- LOW L4: stamp mtime in the future (clock step) suppresses sync until it passes; negligible.

## Rules observed
No install.sh, no writes to real ~/.local/state/claude-limits, ~/.claude or ~/.config, no network, no commit, no repo-wide git ops, tasks/28_agent_runtime_telemetry/ untouched. Scratch files in the session scratchpad only.
