# 55-03 — `limits_lib` and the `claude-limits` CLI: scan, push, pull, status

**Status:** todo · **Depends on:** 55-01 (wire contract, for the tests' fake relay) and 55-02 (outbox
format) · **Touches:** `.claude/hooks/limits_lib.py`, `.claude/bin/claude-limits`, `tests/`

**Read first:**

- [brd.md](./brd.md): F4–F9, D1, D3, D4, D7, R2, R3, R5.
- [architecture.md](./architecture.md): §1, §2 (all of it, but §2.1 only as the producer of the outbox), §3.2,
  §3.3, §4, §8 and §9.
- [state.md](./state.md): the invariants.
- `relay-server/relay_server/usage.py` and `relay-server/tests/test_usage.py` (from 55-01), for the exact
  request and response shapes your client must match.
- `.claude/statusline/limits_sampler.py` (from 55-02), for the outbox line format and the path rules. Reuse
  the same override names; do not fork the rules.
- **Existing CLI patterns:**
  - `.claude/bin/questions-listen` and `.claude/bin/epic-driver`: how a CLI puts `~/.claude/hooks`
    (installed) or the repo's `.claude/hooks` (dev) on `sys.path`;
  - `tomllib`/`tomli` fallback in `.claude/hooks/roles_config.py`.
- `tests/run_all_tests.py`: `TEST_MODULES` and the `os.environ.setdefault` isolation block.

## Scope

1. **`.claude/hooks/limits_lib.py`** (stdlib only):
   - `paths()`, `machine()`, `account()` (§2);
   - `PRICING` with `source` and `retrieved_at` (brd F7; §6.1 says what the report needs from it), plus a
     `price(model, variant, cls)` helper that returns USD/MTok or None. The report task uses these; this task
     defines and tests them.
   - **The local store and scanner** (§2.2): every rule, including the backfill horizon, the restart on
     inode change or shrink, partial lines, the `"assistant"` pre-filter, `seen`, the 45-day guard,
     `isSidechain`, project, entrypoint, variant, the counts (with `cache_write_other` and `web_searches`),
     per-file commits and housekeeping.
   - **Push** (§2.3): the outbox offset, truncation under the lock, dirty buckets with the version check,
     the batch limits and the 20-batch cap, error recording, the 10 s timeout, and the token never logged.
   - **Pull and mirror** (§2.4).
   - **`status()`** (§2.6), as a dict.
2. **`.claude/bin/claude-limits`**, with `sync`, `scan`, `push`, `pull` and `status [--json]` (§2.5).
   - `report` is wired by 55-04. Leave a subcommand that exits 2 with "report: not yet implemented (55-04)" so
     55-04 replaces exactly one function.
   - `sync --quiet` always exits 0 and prints nothing.
   - The other subcommands print a short summary and exit non-zero on failure.
3. **`tests/test_unit_limits_lib.py`**, registered in `run_all_tests.py` `TEST_MODULES` as `unit_limits_lib`.
   Add `os.environ.setdefault("CLAUDE_LIMITS_STATE_DIR", …)` in the isolation block. All fixtures are
   synthetic transcripts built in temp dirs.
   - **The fake relay** is a `http.server` on `127.0.0.1:0` in a thread. It implements batch and export with
     the 55-01 semantics, records request bodies, and can be told to fail. No test touches the network beyond
     localhost or the real relay.
   - **Scanner cases:**
     - Three records sharing a `message.id` count once.
     - A main file plus a `subagents/` file gives the right `kind`s; `isSidechain` in a main file counts as
       `subagent`.
     - 5 m, 1 h and other writes; `speed: fast` → `fast`; a Haiku 5.5 prompt over 100 k → `long`;
       `inference_geo: us` → the `-us` suffix.
     - `<synthetic>` is skipped. A record older than 45 days is skipped.
     - A worktree `cwd` gives the repo basename.
     - Bucket boundaries at 300 s.
     - An append-only file scanned twice adds only the new messages. A partial last line is consumed on the
       next scan once it is completed.
     - A file truncated or replaced (new inode) is rescanned without double counting.
     - **Backfill:** an old file is skipped at first sight; a later append to it is scanned.
     - Account `unknown` without the account file.
   - **Privacy (§8):** put a marker string in prompts, tool inputs, tool results, text blocks and the `cwd`
     path prefix. Assert the marker appears neither in any `buckets` row nor in any captured POST body. Only
     the basename may appear.
   - **Push cases:**
     - Samples and buckets arrive. On a 200 the offset advances and dirty flags clear.
     - On a failure (500, connection refused) nothing is lost and the next push resends.
     - A bucket modified between read and acknowledgement stays dirty.
     - Truncation of the outbox past 1 MiB.
     - No relay config means the data stays queued and `status` says `no_relay`.
     - The token appears in no log line and in no `status` output.
   - **Concurrency:** a second `sync` while `sync.lock` is held exits 0 immediately.
   - **Pull:** paging until `more` is false; the cursor persists; a re-pull is a no-op; mirror upserts replace
     bucket values.
   - **A replay end to end:** sampler lines (written with the 55-02 module) + transcripts → sync → the fake
     relay holds exactly the expected rows → pull → the mirror equals them.
   - **Performance:** a synthetic 50 MB transcript set scans in under 10 s and an incremental no-op sync in
     under 1 s; record both.
4. **A dry run on the real data, read-only.**
   - Run `claude-limits scan` against the real `~/.claude/projects`, with `CLAUDE_LIMITS_STATE_DIR` set to a
     temp dir and **no relay config** (`CLAUDE_LIMITS_RELAY_CONFIG` pointing at a missing file).
   - Record: the wall time, files tracked and skipped, messages, the bucket count, the per-model totals for
     the last 7 days, and a spot check of the per-model totals against brd F5 and F6. Delete the temp dir
     afterwards.
   - This reads transcripts only and sends nothing. It is the one place an agent reads the real transcript
     root.

## Constraints

- **Stdlib only** (architecture §1).
- **No real network.** No test or dry run contacts the real relay. The dry run has no relay config.
- **No writes to real state.** No writes to `~/.local/state/claude-limits/`, `~/.claude/` or
  `~/.config/claude-tg-relay/`.
- **No installs.** Do not run `install.sh` in any form against the real `HOME`.
- Do not touch `install.sh`, `.claude/statusline/` (except to import `limits_sampler` in a test), or
  `relay-server/` (read only).
- Baseline for the hooks suite: 3342 tests OK (skipped=4). It stays green.

## Done when

- `python3 tests/run_all_tests.py` is green; record the count.
- `python3 tests/run_all_tests.py --module unit_limits_lib` is green on its own.
- The dry-run numbers are in the report.
