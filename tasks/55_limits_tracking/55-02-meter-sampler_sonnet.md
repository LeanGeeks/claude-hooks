# 55-02 — The meter sampler in the status line

**Status:** todo · **Depends on:** — (the outbox format is fixed by architecture §4.1, and the CLI it spawns
comes with 55-03) · **Touches:** `.claude/statusline/` only

**Read first:**

- [brd.md](./brd.md): F1–F3, F8, D2, D7, R1.
- [architecture.md](./architecture.md): §2 (paths, overrides, *the repo copy is inert*), §2.1 (all of it),
  §4.1 and §9.
- [state.md](./state.md): the invariants, especially 2 and 3.
- `.claude/statusline/statusline.py`: `main()` (`:1500-1525`), `detect_environment`,
  `write_session_effort_state` and `_atomic_write_json` (the never-raise style to copy), and
  `_safe_session_key`.
  - The session key must be the 12-hex form of brd D7, which is `_build_diagnostic_record`'s, not
    `_safe_session_key`'s 16.
- The statusline test files, for style. They run on system `python3` with plain `unittest`.

## Scope

1. **`.claude/statusline/limits_sampler.py`**, implementing §2.1 steps 1–6 exactly:
   - `observe(status_input, provider, billing, now=None)` and the private helpers.
   - Stdlib only, never raises, prints nothing.
   - Inert when `provider != "claude"` or `billing != "subscription"` (defence in depth: the call site checks
     too).
   - It resolves paths per §2 with the same environment overrides, and the *inert repo copy* rule.
   - Appends take `fcntl.flock` on `samples.lock`. On platforms without `fcntl`, skip the lock.
   - The account is read only when a line is written.
2. **The call site in `statusline.py`'s `main()`,** as in §2.1:
   - after `write_session_effort_state`, before printing;
   - guarded by `env.provider == "claude" and env.billing == "subscription"`;
   - the import wrapped so that any failure leaves the status line untouched.
   - No other change to `statusline.py`.
3. **Tests in `.claude/statusline/test_limits_sampler.py`** (plain `unittest`; temp dirs through
   `CLAUDE_LIMITS_STATE_DIR` and the other overrides; `now` injected). At minimum:
   - **Baseline.** The first refresh of a session writes no sample but stores its baseline. An idle session
     (same mark, same values) writes neither a sample nor its session file.
   - **Freshness.** A grown `total_api_duration_ms` with the same values gives a `fresh=true, changed=false`
     sample. The machine gate then suppresses an identical one within 300 s, and allows it at 300 s.
   - **Change.** A changed value without a grown mark gives a `fresh=false, changed=true` sample.
   - **Distinct values** pass the machine gate at once.
   - **Fields.** Missing `five_hour` (the Ultra case) records nulls. A missing `rate_limits`, a missing
     `session_id` and non-numeric pcts are all inert.
   - **Line format.** The line's keys are exactly §4.1's. `sample_id` is deterministic for the same inputs
     and differs when any input differs.
   - **Spawn.** With a stale or missing `sync.stamp` and `CLAUDE_LIMITS_CLI` pointing at a stub script, one
     detached spawn happens and the stamp is touched. A second call within 300 s does not spawn. A missing
     CLI file does not spawn.
     - Patch `subprocess.Popen` where asserting the arguments, and use a real stub where checking it is
       detached.
   - **Inert repo copy.** With `CLAUDE_LIMITS_STATE_DIR` unset and the module loaded from the repo, nothing
     is written anywhere under a temp `HOME`. Check this by running `statusline.py` as a subprocess with
     `HOME` pointed at a temp dir.
   - **Output unchanged.** `statusline.py`'s stdout is byte-identical with the sampler active (env set) and
     with it absent, for a claude-subscription payload with `rate_limits`.
   - **Errors swallowed.** An unwritable state dir, a corrupt session file and a corrupt `sampler.json`
     raise nothing, and the status line still prints.
   - **Budget (§9).** Time 1000 calls of the common case (no write, no spawn) and of the write case in a
     temp dir. Assert under 2 ms and 5 ms per call respectively, and print the measured numbers.
     - If the machine is loaded and the assertion is flaky, assert a generous bound (10 ms) and report the
       measured value. Do not drop the measurement.

## Constraints

- The eight existing statusline test files must pass unchanged: 205 tests at baseline. Run
  `for t in .claude/statusline/test_*.py; do python3 "$t"; done`.
- No writes to the real `~/.local/state/claude-limits/`, and no real spawn, in any test.
- Do not touch `install.sh`, `.claude/hooks/` or the relay.

## Done when

- All statusline test files pass; record the counts (205 + new).
- The measured budget numbers are in the report.
- A `git diff` of `statusline.py` shows only the call site.
