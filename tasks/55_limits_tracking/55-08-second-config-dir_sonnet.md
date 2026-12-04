# 55-08 — A second subscription in its own config dir

**Status:** done · **Depends on:** 55-06 · **Touches:** `.claude/statusline/limits_sampler.py`,
`.claude/hooks/limits_lib.py`, their tests, `docs/limits-tracking.md`

**Why.** The operator sometimes uses a second Claude subscription. From now on they will run it through a
profile that sets `CLAUDE_CONFIG_DIR`. Three things break that case today:

- **The sampler stays inert.** The second dir's `statusLine` points at the shared install in
  `~/.claude/statusline`, which the rev-2 rule does not accept when `CLAUDE_CONFIG_DIR` is set.
- **The scanner sees one root and forgets the rest.** It reads only one transcript root. A scan run with the
  other root's environment forgets every tracked file of the default root.
- **The machine gate is shared.** It is one entry for the whole machine, so two subscriptions in use at once
  defeat it or suppress each other.

**Read first:**

- [architecture.md](./architecture.md): §2 (the table, the files list, the inert rule rev 3), §2.1 steps 5
  and 7, §2.2 steps 1 and 4, §2.6, **§2.7 (all of it; this task implements it)**, §9.
- [brd.md](./brd.md): D7 (identity; amended for rev 3).
- [state.md](./state.md): the invariants. Invariant 2 still holds for agents: no `install.sh`, no writes to the
  real `~/.claude/`, `~/.local/state/claude-limits/` or `~/.config/claude-tg-relay/`, and no real relay. The
  orchestrator installs after the commit.
- The code:
  - `.claude/statusline/limits_sampler.py` (`_is_installed_copy`, `observe`, `_record`, `_Lock`,
    `_write_json_atomic`);
  - `.claude/hooks/limits_lib.py` (`paths`, `account`, `_discover`, `scan`, `_housekeep`, `status`,
    `format_status`);
  - their tests: `.claude/statusline/test_limits_sampler.py`, `tests/test_unit_limits_lib.py`.

## Scope

1. **The sampler** (`limits_sampler.py`):
   - **Inert rule rev 3.** Active when `CLAUDE_LIMITS_STATE_DIR` is set, or when the module's realpath dir
     equals the realpath of `~/.claude/statusline` or, with `CLAUDE_CONFIG_DIR` set,
     `$CLAUDE_CONFIG_DIR/statusline`. The repo copy stays inert in every case.
   - **The gate per account file** (§2.1 step 5). `sampler.json` becomes
     `{"by_account_file": {path: {values, written_at}}}`. An entry is rewritten without dropping the others.
     An old-format file reads as empty.
     - The account-file path is resolved by the sampler's existing rules: `CLAUDE_LIMITS_CLAUDE_JSON`, else
       `$CLAUDE_CONFIG_DIR/.claude.json`, else `~/.claude.json`.
     - The gate must not read `.claude.json`. The account is still read only when a line is written.
   - **Root registration** (§2.1 step 7, §2.7).
     - The sampler's own pair is `projects_dir` and `account_file`. `projects_dir` is
       `CLAUDE_LIMITS_PROJECTS_DIR`, else `$CLAUDE_CONFIG_DIR/projects`, else `~/.claude/projects`, as in
       `limits_lib.paths()`. Use absolute paths.
     - Write under `samples.lock`, with a fresh re-read inside the lock, and only when the pair is missing or
       more than 1 day stale.
     - It runs before the `rate_limits` check and never raises.
2. **The library** (`limits_lib.py`):
   - **The registry helpers.** Read (missing or corrupt reads as empty), register your own pair (same lock and
     rule as the sampler), and expire entries after 45 days (`RETENTION_DAYS`) in `_housekeep`. One format
     for both writers: the sampler cannot import the lib, so keep the two small copies consistent and test
     them against each other.
   - **`scan()` over every root** (§2.2 steps 1 and 4, §2.7).
     - The roots are your own pair plus the registered pairs, deduplicated by realpath of `projects_dir`
       (keep the smallest `projects_dir` string).
     - The account is read once per root.
     - Forgetting follows rev 3.
     - Register your own pair on every scan.
     - Keep the scan's summary keys. Add `roots` (count) and per-root detail only if it is cheap. `format_scan`
       may mention the root count.
   - **`status()`.** Add `roots`: a list of `{projects_dir, account, files_tracked}`, plus a `roots_warning`
     when realpath duplicates resolve to different accounts.
     - `sampler_installed` is true when either `~/.claude/statusline` or this config dir's `statusline` holds
       both files.
     - `format_status` prints one transcripts line per root, and the warning when present.
     - Keep the existing JSON keys. The report and the docs read them.
3. **The guide** (`docs/limits-tracking.md`): a section "A second subscription". It covers:
   - **The profile:** a `CLAUDE_CONFIG_DIR` profile in `~/.claude/profiles.toml`. Check
     `shell/claude-profiles.bash` for whether `~` or `$HOME` is expanded in values, and show an absolute path
     if not.
   - **First run:** start it once and `/login` with the second account.
   - **The status line:** the `statusLine` entry to copy into that dir's `settings.json`. Copy its shape from
     `install.sh`'s statusline feature.
   - **Checking it:** `claude-limits status` should list both roots with their account ids.
   - **Reporting:** `claude-limits report --account <id>`.
   - **Limits:**
     - do not share or symlink `projects/` between config dirs;
     - `/login` switching inside one config dir is attributed at scan time (§2.7);
     - a rarely used subscription seldom reaches the fit thresholds, so expect coverage and window-to-date.
   - **Where else it is described:** update the identity and paths lines elsewhere in the guide if they say
     "the account from `~/.claude.json`".

## Tests

Statusline tests use plain `unittest`; hooks tests follow `tests/test_unit_limits_lib.py`. Everything runs in
temp dirs through the environment overrides and a temp `HOME`. Minimum:

- **Activation.**
  - Under a temp `HOME` with `CLAUDE_CONFIG_DIR=<temp B>`, a copy of the sampler placed in
    `<HOME>/.claude/statusline` is active.
  - A copy placed in `<B>/statusline` is active.
  - The repo copy is inert with and without `CLAUDE_CONFIG_DIR`, as a subprocess run of `statusline.py`
    writing nothing under the temp `HOME`. Extend the existing inert test; do not weaken it.
- **Gate.**
  - Two account files with the same values within 300 s: both get a sample.
  - Alternating refreshes from two account files with different values: a third identical refresh from
    either one within 300 s is suppressed.
  - An old-format `sampler.json` reads as empty.
  - A corrupt one is swallowed.
- **Registration.**
  - A session's first refresh, with no `rate_limits` yet, registers its pair.
  - A second refresh within a day does not rewrite (check the mtime or content).
  - After a day, `last_seen` is refreshed.
  - Two different pairs registered back to back both survive.
  - A corrupt `roots.json` is rewritten and raises nothing.
  - A sampler-written registry is read correctly by `limits_lib` (the cross-check).
- **Scan.**
  - Two roots with different account files give buckets tagged with each root's account.
  - **Regression:** a scan with `paths()` pointing at root B does not forget the default root's tracked
    files. The next default scan reads nothing new and counts no file as new.
  - A root that cannot be listed forgets none of its files and none of the others'.
  - A file under no current root is forgotten.
  - Realpath duplicates (a symlinked `projects/`) are scanned once, and messages are counted once. With
    different accounts, `status` warns.
  - Registry entries older than 45 days are dropped, and their root is not scanned.
  - The scan registers its own pair.
- **Status.** It lists the roots with their accounts and file counts. `sampler_installed` is true for the
  shared install under `CLAUDE_CONFIG_DIR`. The existing keys are unchanged.
- **Privacy.** The existing push tests still pass. Add one that asserts no pushed sample or bucket contains
  either root's path.
- **Budget (§9).** Re-measure the sampler's common case and write case over 1000 calls with the registry
  present, and record both. The bounds stay 2 ms and 5 ms. Use the same flaky-machine fallback as 55-02:
  assert 10 ms, report the measurement.

## Constraints

- No change to `statusline.py`, `limits_report.py`, `install.sh` or the relay. If one seems needed, stop and
  say why in the report.
- Stdlib only. The sampler never raises and prints nothing. The status line's output is unchanged.
- Suites, in the foreground (do not poll them with `pgrep`):
  - Statusline: `for t in .claude/statusline/test_*.py; do python3 "$t"; done`. 247 at baseline; the existing
    tests pass, and a test edited to the new gate format is named in the report.
  - Hooks: `python3 tests/run_all_tests.py`. 3471 OK (skipped=4) at baseline.
- No repo-wide git operations. Do not commit; the committer does. `tasks/28_agent_runtime_telemetry/` is not
  ours.

## Done when

- Both suites are green, and the counts and budget numbers are in the report.
- architecture §2.7 is implemented as written, or the report names each deviation and why.
- The guide section exists and matches the behaviour.
- An appendix in `opportunities.md` (under "Found in 55-08") lists anything found and not built.
