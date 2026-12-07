# Epic 55 — Architecture

Read [brd.md](./brd.md) first. Section numbers here are what the task files cite.

## 1. Components

```
  each machine                                              h02 (relay, docker)
  ─────────────────────────────────────────────            ─────────────────────────────
  status line (every refresh, every session)
    statusline.py ──► limits_sampler.observe()
                        │ append                          POST /v1/usage/batch
                        ▼                                 ┌────────────────────────────┐
               ~/.local/state/claude-limits/              │ usage_samples              │
                 samples.jsonl  (outbox)  ──┐             │ usage_buckets              │
                 local.sqlite   (scanner,   ├─ sync ────► │ usage_counter (seq)        │
                                 buckets,   │  (push)     └────────────────────────────┘
                                 cursors)   │                          │
    spawns, at most every 5 min ─► claude-limits sync                  │ GET /v1/usage/export
                                     (scan transcripts, push)          ▼    (caller's own user)
  operator / hyppie-flow:          claude-limits report ◄── pull ── mirror.sqlite
```

| File (repo) | Installed as | Task |
|---|---|---|
| `relay-server/relay_server/usage.py` (models, SQL) + routes in `app.py`, schema v7 in `db.py` | relay image | 55-01 |
| `.claude/statusline/limits_sampler.py`; a 6-line call site in `statusline.py` | `~/.claude/statusline/limits_sampler.py` | 55-02 |
| `.claude/hooks/limits_lib.py`: paths, identity, local store, scanner, push, pull, status | `~/.claude/hooks/limits_lib.py` | 55-03 |
| `.claude/bin/claude-limits`: the CLI (argparse; puts `~/.claude/hooks` on `sys.path`) | `~/.claude/bin/claude-limits`, `~/.local/bin/claude-limits` → it | 55-03 |
| `.claude/hooks/limits_report.py`: intervals, fits, bootstrap, rendering | `~/.claude/hooks/limits_report.py` | 55-04 |
| `install.sh` feature `limits`; `docs/limits-tracking.md` | — | 55-05 |

**Stdlib only on the client.** That means no `httpx`, no `numpy`, no `relay_server` import. The client talks
HTTP with `urllib.request`, reads TOML with `tomllib`, falling back to `tomli` (the repo's pattern), and does
the linear algebra itself. A machine without the `telegram` feature's `.pth` must still work.

## 2. Client paths, identity, configuration

All of these are resolved once by `limits_lib.paths()`, and by the sampler's own small copy of the same rules.
Every path has an environment override, so tests never touch the real `HOME`.

| What | Default | Override |
|---|---|---|
| State dir | `~/.local/state/claude-limits/` | `CLAUDE_LIMITS_STATE_DIR` |
| Transcript root (this process's) | `$CLAUDE_CONFIG_DIR/projects`, else `~/.claude/projects` | `CLAUDE_LIMITS_PROJECTS_DIR` |
| Account file (this process's) | `$CLAUDE_CONFIG_DIR/.claude.json`, else `~/.claude.json` | `CLAUDE_LIMITS_CLAUDE_JSON` |
| Other roots (rev 3) | `roots.json` in the state dir (§2.7) | — |
| Relay config | `~/.config/claude-tg-relay/config.toml`: top-level `server_url`, `installation_token` | `CLAUDE_LIMITS_RELAY_CONFIG` |
| Machine id | `socket.gethostname()`, cut to the first label, `[A-Za-z0-9._-]`, ≤ 64 chars | `CLAUDE_LIMITS_MACHINE` |
| CLI the sampler spawns | `~/.claude/bin/claude-limits` | `CLAUDE_LIMITS_CLI` |

Files in the state dir:

- `samples.jsonl`: the sample outbox.
- `samples.lock`: `fcntl.flock` for appends and truncation.
- `sampler.json`: the machine-level gate (§2.1), one entry per account file (rev 3).
- `roots.json`: the registry of transcript roots (§2.7, rev 3).
- `sessions/<session_key>.json`: per-session sampler state.
- `sync.stamp`: its mtime is the last time a sync was spawned.
- `sync.lock`: one sync at a time.
- `local.sqlite`: the scanner and outbox state (§2.2).
- `mirror.sqlite`: the pulled copy the report reads (§2.4).
- `sync.log`: the last 200 lines; errors only unless `-v`.

**The repo copy is inert.** `limits_sampler.py` is active only in one of two cases:

- `CLAUDE_LIMITS_STATE_DIR` is set;
- `realpath(dirname(__file__))` equals `realpath` of an installed statusline dir: `~/.claude/statusline`, or
  `$CLAUDE_CONFIG_DIR/statusline` when that variable is set.

*Rev 3 (55-08).* Rev 2 accepted only `$CLAUDE_CONFIG_DIR/statusline` when the variable was set. A second
config dir whose `settings.json` points its `statusLine` at the shared install in `~/.claude/statusline` was
therefore inert, so a second subscription run that way was never sampled.

Any other location writes nothing and spawns nothing. This keeps the statusline test files, which run
`statusline.py` from the repo, from writing samples into a real state dir or spawning a real sync.

*Rev 2, after the 55-02 review.* The first rule was "inert under any `.git` ancestor". It silently disabled the
installed copy on a machine whose `~` is a dotfiles repo.

Also, with `CLAUDE_LIMITS_STATE_DIR` set but `CLAUDE_LIMITS_CLI` unset, the sampler never spawns. A test must
never start the real CLI against real transcripts and the real relay.

`account(path)` returns the first 12 hex digits of `sha256(oauthAccount.accountUuid)`. If the file or the key
is missing, it returns `"unknown"`.

### 2.1 Sampler (`limits_sampler.observe(status_input, provider, billing, now=None)`)

`statusline.py`'s `main()` calls the sampler after `write_session_effort_state`, and only when
`env.provider == "claude"` and `env.billing == "subscription"`:

```python
try:
    import limits_sampler            # absent unless the `limits` feature installed it
except Exception:
    limits_sampler = None
if limits_sampler is not None:
    limits_sampler.observe(status_input, env.provider, env.billing)
```

`observe` never raises, prints nothing, and keeps to the budget in §9. The algorithm:

1. **Read the payload.** `rl = status_input["rate_limits"]`. Return if neither `seven_day` nor `five_hour` has
   a numeric `used_percentage`.
   - `values = (5h_pct, 5h_resets_at, 7d_pct, 7d_resets_at)`. Missing parts are `None`; `resets_at` is an
     int (epoch seconds).
   - `mark = (cost.total_api_duration_ms, cost.total_cost_usd)`.
   - `key` is `session_key` (brd D7). With no `session_id`, return.
2. **Update the session state.** Read `sessions/<key>.json` as `prev`. Write `{mark, values, seen_at: now}`
   atomically (temp file + `os.replace`), but only when `mark` or `values` differ from `prev`. An idle session
   therefore writes nothing.
3. **First sight sets a baseline only.** If there is no `prev`, return.
4. **Classify the refresh.**
   - `fresh` = `mark` grew in either component.
   - `changed` = `values != prev.values`.
   - If neither, return.
5. **Apply the machine gate.** Read `sampler.json`. If this account file's entry has equal `values` and
   `now - written_at < 300`, return. Otherwise append one line to `samples.jsonl` under `flock`, then rewrite
   this entry of `sampler.json`, keeping the others.
   - The account is read here (≈ 1 ms), only when a line is written.
   - *Rev 3 (55-08).* `sampler.json` is `{"by_account_file": {<abs account-file path>: {values, written_at}}}`.
     It used to be one `{values, written_at}` for the whole machine. Two subscriptions in use at once would
     then defeat the gate (each refresh replaces the other's values), or, if their values happen to be equal,
     suppress the second one's samples. The key is the account file path, not the account. Reading
     `.claude.json` (≈ 225 KB on h02) on every fresh refresh would break the §9 budget, and within one config dir
     the file names one account at a time. A file in the old format is read as empty, which costs one extra
     sample after the upgrade.
6. **Spawn a sync when due.** If `sync.stamp` is missing or older than 300 s, touch it first, then
   `subprocess.Popen([sys.executable, CLI, "sync", "--quiet"], start_new_session=True,
   stdin/stdout/stderr=DEVNULL, close_fds=True)`.
   - Skip the spawn if the CLI file does not exist.
   - This step runs on every call that reaches step 1, whether or not a sample was written. Busy machines
     sync even when the meter does not move.
7. **Register the root** (rev 3, §2.7). On every call that passes the provider guard and has a state dir,
   before the `rate_limits` check, so a new config dir is known from its session's first refresh:
   - make sure `roots.json` holds this process's pair (§2.7);
   - write only when the pair is missing or its `last_seen` is more than 1 day old;
   - never raise.

A sample line has these fields (§4.1): `sample_id`, `observed_at`, `session_key`, `account`, `fresh`,
`changed`, the four values, and `cc_version` (payload `version`). `sample_id` is the first 24 hex digits of
`sha256(f"{machine}|{session_key}|{observed_at}|{values}")`.

**What a sample means.** It is a fact used in §6.2.

- Any sample `(t, v)` is a lower bound on the account meter from `t` on: true(s) ≥ v − 0.05 for s ≥ t, within
  the same window.
- A `fresh` sample is also an upper bound before `t`: true(s) ≤ v + 0.05 for s ≤ t − lag, where lag is at most
  the refresh gap.

### 2.2 Scanner (`limits_lib.scan(now=None)`)

`local.sqlite` tables:

- `files(path PRIMARY KEY, dev, ino, size, offset, mtime, kind, skipped)`: `skipped` = 1 for a file first seen
  past the backfill horizon (counted by `status`).
- `seen(message_id PRIMARY KEY, bucket_start, sig)`: `sig` is the usage signature `input,output,cache_read,cache_write_5m,cache_write_1h,cache_write_other,web_searches` of the counted record.
- `buckets(<key columns §4.2>, <count columns §4.2>, version INTEGER, dirty INTEGER, PRIMARY KEY(<key columns>))`
- `meta(k PRIMARY KEY, v)` holds the spool offset, the last scan, the last push result and the last error.

How a scan runs:

1. **Discovery.** Every root of §2.7 is discovered, one after another. Main transcripts are `<root>/*/*.jsonl`
   (kind `main`); sub-agent transcripts are `<root>/*/*/subagents/*.jsonl` (kind `subagent`).
   - **Forgetting (rev 3).** A tracked file is forgotten only when it lies under a root that was listed
     successfully in this scan and was not found there, or when it lies under no current root.
     - A root that cannot be listed forgets none of its files.
     - Before rev 3, one scan forgot every tracked file outside its single root. A sync started by a
       `CLAUDE_CONFIG_DIR` session would therefore forget the whole default root.
   - **Backfill horizon.** On the first sight of a file whose mtime is older than `now - backfill`, record it
     with `size` as the size and `offset` just after the last newline at or before `size` (0 for an empty or newline-free file), and do not read it. A later append then resumes on a line boundary. `backfill` defaults to 8 days, so the whole current weekly
     window is covered; `--backfill-days` overrides.
2. **Incremental read.**
   - If `(dev, ino)` is unchanged and the size equals the recorded `size`, the file is not opened. This also
     holds for a file whose `offset < size` because its last line is still partial: it waits until it grows.
   - If `(dev, ino)` changed or `size < offset`, start again from 0. The `seen` table prevents
     double counting.
   - Known limitation: a file truncated in place and regrown past its old offset before the next scan is not
     detected. Only a shrink or a new inode restarts.
   - Read from `offset` and consume only complete lines. A trailing partial line waits for the next scan.
   - Skip any line that does not contain `"assistant"` before calling `json.loads`.
3. **Per record.** Keep only records with `type == "assistant"`, a `message.id`, a `message.usage`, a
   `message.model` other than `"<synthetic>"`, and a parseable `timestamp`.
   - Skip the record if its id is in `seen` (first record wins), or if its timestamp is older than `now - 45 days`. CC deletes
     transcripts after 30 days by default, so a fork of a very old session must not rewrite old buckets.
   - If a skipped duplicate's signature differs from the stored one, add 1 to `meta.usage_conflicts` and leave the bucket unchanged. Identical duplicates do not count. The counter is diagnostic: a file re-read from 0 (new inode, shrink) counts its differing duplicates again, so it counts conflicting reads, not distinct records. The counter is shown in `status` (text only when non-zero). Measured on real data: 0 of 10 445 repeated ids differed, so first-wins loses nothing today; the counter detects future drift.
   - Otherwise insert into `seen` (with `sig`) and add the record to its bucket: `version += 1`, `dirty = 1`.
4. **Bucket key.**
   - `bucket_start` = floor(epoch / 300) × 300.
   - `kind`: from the path. A main-file record with `isSidechain: true` also counts as `subagent`.
   - `project` (brd D7) comes from the record's `cwd`; `"unknown"` if absent.
   - `entrypoint`: the record's `entrypoint`, lower-cased, cut to `[a-z0-9_-]{1,32}`; else `"unknown"`.
   - `variant`:
     - base `fast` if `usage.speed == "fast"`;
     - else `long` if the model starts with `claude-haiku-5-5` and input + cache read + cache write
       > 100 000;
     - else `standard`;
     - plus the suffix `-us` if `usage.inference_geo == "us"`.
   - `account`: `account(<the root's account file>)`, read once per root per scan (rev 3; it used to be one
     account for the whole scan).
5. **Counts.**
   - `input`, `output`, `cache_read`: from `input_tokens`, `output_tokens`, `cache_read_input_tokens`.
   - `cache_write_5m`, `cache_write_1h`: from `cache_creation.ephemeral_*`.
   - `cache_write_other` = max(0, `cache_creation_input_tokens` − 5m − 1h). This catches a write with no TTL
     breakdown.
   - `web_searches`: from `server_tool_use.web_search_requests`.
   - `messages` += 1.
6. **Housekeeping.**
   - Delete `seen` rows older than 45 days.
   - Delete `sessions/*.json` not modified in 3 days.
   - Each scan commits once per file, so a crash loses at most one file's progress. That file is re-read,
     and `seen` makes the re-read harmless.

### 2.3 Push (`limits_lib.push()`)

1. **Load config.** Read the relay config. If it is missing, record `no_relay` and return: the data stays
   queued.
2. **Samples.** Read `samples.jsonl` from the stored offset. Parse up to 2000 complete lines, skipping and
   counting malformed ones. `POST /v1/usage/batch` with `{schema: 1, machine, samples, buckets: []}`.
   - On HTTP 200, advance the offset past the last line sent.
   - When the offset equals the file size and the file exceeds 1 MiB, truncate it to 0 and reset the offset,
     both under `samples.lock`.
3. **Buckets.** Select up to 5000 rows with `dirty = 1` and send them, with absolute values.
   - On 200, run `UPDATE … SET dirty = 0 WHERE <key> AND version = <version sent>`. A bucket changed during
     the request stays dirty.
4. **Batches.** Repeat steps 2–3 until nothing is pending, at most 20 batches per run.
5. **Errors.** On any HTTP or network error, stop, record the error in `meta`, and return non-zero, but
   `sync --quiet` exits 0.
   - Requests use a 10 s timeout and `Authorization: Bearer <token>`.
   - **Insecure URL.** If `server_url` is `http` and the host is not `127.0.0.1`, `::1` or `localhost`, push and pull send nothing and record the error `insecure_relay_url` (shown by `status`). `https` is unaffected. Proxies are not disabled.
   - The token is never logged or printed.

`sync` = take `sync.lock` with a non-blocking `flock` (if held, exit 0), then `scan()`, then `push()`.

### 2.4 Pull and mirror (`limits_lib.pull()`)

- `GET /v1/usage/export?after_seq=<cursor>&limit=5000`, repeated until `more` is false.
- Upsert into `mirror.sqlite`:
  - samples keyed by `(installation_id, sample_id)`;
  - buckets keyed by `(installation_id, machine, <bucket key>)`, replacing values.
- Store `next_seq` as the cursor.
- `report` pulls first unless `--offline` is given. A failed pull warns and reports from the mirror as it is.

### 2.5 CLI

```
claude-limits sync [--quiet] [--backfill-days N] [-v]   # scan + push (what the status line spawns)
claude-limits scan | push | pull                          # the steps on their own
claude-limits status [--json]                             # §2.6
claude-limits report [options]                            # §6 (55-04)
```

### 2.6 `status`

Prints:

- the machine, the account hash, and the relay host (never the token);
- the state dir;
- transcript files tracked, and files skipped as older than the backfill;
- the last scan time; messages seen; dirty buckets; the outbox backlog (lines, bytes);
- the last push result and last error;
- the mirror cursor and the time of the last pull;
- the newest local sample's age, and whether `limits_sampler.py` is installed next to the installed
  `statusline.py`. Rev 3: either the shared install in `~/.claude/statusline` or this config dir's own
  counts as installed.
- Rev 3: one line per root (§2.7) with its transcript dir, its account hash and its tracked file count, plus
  the root warning of §2.7 when it applies. The JSON keeps `account` and `projects_dir` (this process's own
  pair) and adds `roots`.

### 2.7 More than one config dir (rev 3, 55-08)

**The case.** A second Claude subscription run through a profile that sets `CLAUDE_CONFIG_DIR`. Claude Code then
keeps that subscription's `.claude.json`, credentials and `projects/` inside that dir. This was checked in the
2.1.336 bundle: `.claude.json` is `$CLAUDE_CONFIG_DIR/.claude.json` when the variable is set. So a transcript's
config dir names its account. Neither the status-line payload nor a transcript line names the account itself.

**A root** is a pair `(projects_dir, account_file)`. This process's own pair comes from `paths()` (§2, with
its overrides).

**The registry.** `roots.json` in the state dir:
`{"roots": [{"projects_dir": <abs>, "account_file": <abs>, "last_seen": <epoch>}]}`.

- **Writers.** The sampler (§2.1 step 7) and every scan register their own pair. A write is a fresh read of
  the registry, the change, and an atomic replace, all under `samples.lock`, so two writers never lose an
  entry. A writer touches only its own pair.
- **Readers.** Only the scanner and `status`.
- **Missing or corrupt registry.** It reads as empty. The scanner then rewrites it with its own pair, and
  nothing raises.
- **Expiry.** Housekeeping drops an entry whose `last_seen` is more than 45 days old.
- **Paths never leave the machine.** The registry lives only in the local state dir, like the `files` table.

**The scan's roots** are this process's pair plus every registered pair.

- **Deduplication** is by `realpath(projects_dir)`. Among duplicates the scan keeps the entry with the
  smallest `projects_dir` string, so the choice does not depend on which environment started the sync.
- **Shared transcripts.** If duplicates name account files that resolve to different accounts, the
  transcripts are shared between config dirs, for example a symlinked `projects/`, and the account cannot be
  told apart by root. `status` warns, and the scan uses the kept entry's account. The guide says not to share
  `projects/` between config dirs.
- **A missing root dir** is skipped, and its files are kept (step 1).

**Measured vs not.** The attribution is exact for config-dir subscriptions.

**`/login` switching inside one config dir** is still attributed at scan time. A switch mis-tags only the
lines that were not yet scanned when it happened. Syncs run at most every 5 minutes while a session is
active. Sessions left running across the switch may also be mis-tagged.

**Out of scope.** Per-session account records for `/login` switching, and `CLAUDE_CODE_OAUTH_TOKEN` profiles,
for which `.claude.json` does not describe the token's account. Both are in opportunities.md.

## 3. Relay (schema v7)

### 3.1 Tables

The DDL is added to `SCHEMA_SQL` and as `MIGRATIONS[7]`:

```sql
CREATE TABLE IF NOT EXISTS usage_counter (id INTEGER PRIMARY KEY CHECK (id = 1), seq INTEGER NOT NULL);
INSERT OR IGNORE INTO usage_counter(id, seq) VALUES (1, 0);

CREATE TABLE IF NOT EXISTS usage_samples (
  installation_id INTEGER NOT NULL REFERENCES installations(id),
  sample_id TEXT NOT NULL, machine TEXT NOT NULL, account TEXT NOT NULL,
  observed_at TEXT NOT NULL, session_key TEXT NOT NULL,
  fresh INTEGER NOT NULL, changed INTEGER NOT NULL,
  five_hour_pct REAL, five_hour_resets_at INTEGER, seven_day_pct REAL, seven_day_resets_at INTEGER,
  cc_version TEXT, received_at TEXT NOT NULL, seq INTEGER NOT NULL,
  PRIMARY KEY (installation_id, sample_id));
CREATE INDEX IF NOT EXISTS usage_samples_seq ON usage_samples(seq);

CREATE TABLE IF NOT EXISTS usage_buckets (
  installation_id INTEGER NOT NULL REFERENCES installations(id),
  machine TEXT NOT NULL, account TEXT NOT NULL, bucket_start TEXT NOT NULL,
  model TEXT NOT NULL, kind TEXT NOT NULL, variant TEXT NOT NULL,
  project TEXT NOT NULL, entrypoint TEXT NOT NULL,
  messages INTEGER NOT NULL, input INTEGER NOT NULL, output INTEGER NOT NULL,
  cache_read INTEGER NOT NULL, cache_write_5m INTEGER NOT NULL, cache_write_1h INTEGER NOT NULL,
  cache_write_other INTEGER NOT NULL, web_searches INTEGER NOT NULL,
  updated_at TEXT NOT NULL, seq INTEGER NOT NULL,
  PRIMARY KEY (installation_id, machine, account, bucket_start, model, kind, variant, project, entrypoint));
CREATE INDEX IF NOT EXISTS usage_buckets_seq ON usage_buckets(seq);
```

### 3.2 `POST /v1/usage/batch` (bearer auth: `require_installation`)

**Body:** pydantic models with `extra="forbid"`. An unknown field is a 422: the server enforces the privacy
allowlist (§8).

- **Top level:** `schema: Literal[1]`, `machine: str` matching `[A-Za-z0-9._-]{1,64}`, `samples` (≤ 2000),
  `buckets` (≤ 5000).
- **Sample:** `sample_id` 24 hex chars.
  - `observed_at`: RFC 3339 UTC ending in `Z`, at most 24 h in the future.
  - `account`, `session_key`: 12 hex chars, or the literal `unknown`.
  - `fresh`, `changed`: bool.
  - Each pct: null or 0 ≤ x ≤ 100. Each `resets_at`: null or an int.
  - `cc_version`: ≤ 32 chars `[0-9A-Za-z.+-]`, or null.
- **Bucket:** `bucket_start` RFC 3339 `Z` on a 300 s boundary.
  - `model` ≤ 64 chars `[A-Za-z0-9._:\-\[\]]`.
  - `kind` ∈ {`main`, `subagent`}.
  - `variant` matches `(standard|fast|long)(-us)?`.
  - `project` ≤ 128 chars with no `/`, `\` or NUL; `entrypoint` ≤ 32 chars `[a-z0-9_-]`.
  - Counts are non-negative ints.

**Write:** one transaction, in a thread (`run_in_thread`, as the rest of `app.py` does).

- Samples: `INSERT OR IGNORE`. A new row takes `seq = ++counter`; a duplicate is counted, not changed.
- Buckets: an upsert keyed by the PK.
  - Values equal to the stored row: no write, no new seq.
  - Values that differ: replace them, set `updated_at`, `seq = ++counter`.
  - Absolute values make a replayed batch a no-op.

**Response:** `{"accepted_samples", "duplicate_samples", "upserted_buckets", "unchanged_buckets", "seq"}`.

No `Idempotency-Key` is needed: the writes are idempotent by construction.

### 3.3 `GET /v1/usage/export?after_seq=N&limit=M` (bearer auth)

- **Scope.** The caller's installation and every installation with the same non-null `bound_user_id`. An
  unbound caller sees only its own rows. A test proves another user's rows never appear.
- **Rows.** Rows with `seq > N`, merged across both tables and ordered by `seq`. `limit` defaults to 5000;
  the maximum is 20000.
- **Each row** carries `installation_id` and `installation_label` along with its columns.
- **Response:** `{"samples": [...], "buckets": [...], "next_seq": <max seq returned, or N>, "more": bool}`.

### 3.4 Not changed

Every existing route, table and behaviour stays as it is. The migration only adds tables and indexes.

## 4. Wire formats

### 4.1 Sample (outbox line and POST item)

```json
{"sample_id":"3f2a…(24)","observed_at":"2026-12-03T18:40:12Z","session_key":"a1b2c3d4e5f6",
 "account":"0123456789ab","fresh":true,"changed":false,
 "five_hour_pct":null,"five_hour_resets_at":null,"seven_day_pct":41.3,"seven_day_resets_at":1796688000,
 "cc_version":"2.1.335"}
```

### 4.2 Bucket (POST item)

Key: `bucket_start, account, model, kind, variant, project, entrypoint`. The top-level `machine` completes it
on the relay.

Counts: `messages, input, output, cache_read, cache_write_5m, cache_write_1h, cache_write_other,
web_searches`.

## 5. Installer feature `limits` (55-05)

| Hook | Value |
|---|---|
| title | `Plan-limits tracking (meter + token usage → relay)` |
| default | `install` (brd D6) |
| requires | `statusline` |
| writes | `~/.local/bin/claude-limits`; runtime data in `~/.local/state/claude-limits/` |
| modules | `limits_lib.py limits_report.py` (both in `REQUIRED_HOOKS`, owned by `limits`) |
| probe | `~/.claude/bin/claude-limits` exists |

**Install:**

- copy `.claude/statusline/limits_sampler.py` to `~/.claude/statusline/`;
- copy `.claude/bin/claude-limits` to `~/.claude/bin/` (+x);
- symlink it into `~/.local/bin` through `ext_symlink_add`, under the same PATH checks as `claude-history`;
- print a summary line: `claude-limits status`.

It does not run a sync: that would be network access during install. The first status-line refresh after the
install starts one.

**Uninstall** removes those three paths and leaves `~/.local/state/claude-limits/` alone, saying so.

## 6. Report (55-04)

### 6.1 Inputs and options

Inputs: `mirror.sqlite` and `limits_lib.PRICING`. `PRICING` is a dict keyed by model id prefix: the per-class
USD/MTok for `standard`, the `fast` input/output overrides, the Haiku `long` tier, and the `-us` multiplier of
1.1. It carries `source` (the pricing page URL) and `retrieved_at: "2026-12-03"`.

Options:

| Option | Default | Meaning |
|---|---|---|
| `--since` | `28d` | Accepts `Nd`, `Nh` or an ISO date. |
| `--until` | now | |
| `--account` | the account with the most samples | The report also lists the other accounts seen. |
| `--meter` | `seven_day` | Or `five_hour`. |
| `--interval` | `60` | Minutes. |
| `--tz` | `UTC` | For the hour-of-day and weekday tables. |
| `--bootstrap` | `500` | |
| `--seed` | `0` | So the output is reproducible. |
| `--json` | off | Machine-readable output; hyppie-flow reads this. |
| `--csv-intervals PATH` | — | Dumps the interval table for outside analysis. |
| `--offline` | off | Do not pull first. |

`--from` and `--to` are aliases for `--since` and `--until`, for a controlled-experiment window.

**List cost.** L(tokens) = Σ_class tokens × price(model, variant, class) / 10⁶.

- `cache_write_other` is priced as a 5 m write and flagged.
- `web_searches` cost $0.01 each.
- A model with no `PRICING` entry is excluded, and listed with its token totals under "excluded models".
- Only buckets of the chosen account count.

### 6.2 The meter series and its boundaries

- **Window.** A window is identified by `resets_at` rounded to the hour. Its start is `resets_at − 7 d` for
  `seven_day`, or `− 5 h` for `five_hour`.
- **Bounds at a time t inside a window** (brd F2, F3, §2.1):
  - `lo(t)` = the max value over all samples with `observed_at ≤ t`. If there is none, the boundary has no
    `lo`. The *assumed* 0 at the window start is used only by window-to-date (§6.3), never on the grid. This
    is conservative: an early boundary stays unanchored.
  - `hi(t)` = the min value over the **usable fresh** samples with `observed_at ≥ t + LAG`, where `LAG` = 60 s.
    A fresh value can be up to one refresh (30 s) plus one API call old, so it bounds the meter only before
    `observed_at − LAG`.
  - A fresh sample is **usable** unless its value is below `lo(observed_at − LAG) − 0.1`. Values are rounded
    to 0.1 and machines lag one another, so a 0.1 disagreement is normal.
  - An unusable fresh sample is counted under `inversions` and left out of `hi`. It never drops other
    intervals, and it still counts toward `lo`, which only ever takes the running max.
- **Anchoring.** t is anchored when both exist and `hi − lo ≤ 0.2`.
  - Then `m(t)` is the linear interpolation in time between the sample that set `lo(t)` and the sample that
    set `hi(t)`, clamped to `[min(lo, hi), max(lo, hi)]`.
  - *Rev 2 (55-04):* the midpoint `(lo + hi) / 2` biased α low in the ground-truth tests (0.033 against a
    true 0.05, every interval missing it). Interpolation recovers it on 10 of 10 seeds.
  - A boundary with no observation on either side within the window is unanchored.
- **Monotone.** Within a window the meter is treated as monotone. A sample below the running max is counted
  under `inversions`; only `lo`'s running max is used.

### 6.3 Intervals

- Intervals form a fixed grid of `--interval` minutes, aligned to the UTC epoch, inside `[since, until)`.
- An interval is **used** only when:
  - both ends lie inside the same window;
  - both ends are anchored;
  - and `Δ = m(b) − m(a) ≥ −0.1`. A larger negative Δ counts as an inversion and drops the interval.
- **Tokens.** An interval's tokens are the buckets with `bucket_start ∈ [a, b)`.
- **Per interval it keeps:**
  - `Δ`; L total, and L split by class, model, machine, kind, variant and project;
  - `hours`;
  - the hour of day and weekday of `a` in `--tz`;
  - `peak`: weekday 05:00–11:00 America/Los_Angeles at `a`;
  - `day`: the UTC date of `a`, used for the bootstrap blocks.
- **Window to date.** A single long interval per window: from the window start (`m` = 0, *assumed*) to the
  latest anchored boundary, with every bucket in between. It is reported on its own. It is the day-1 answer,
  and it is biased upward while some machines are not reporting (§6.6 coverage).

### 6.4 Fits

One routine does every fit. Given intervals i with Δ_i, a column set {X_{g,i}} and the extra column
`hours_i`, it solves **non-negative least squares** Δ ≈ Σ_g β_g X_g + α·hours.

- The algorithm is Lawson–Hanson on the normal equations; the problem is small (≤ 12 columns).
- α is the **unattributed drain** in %/hour: usage no machine reported, such as claude.ai chat or uninstalled
  machines.
- **Uncertainty.** Block bootstrap over UTC days: resample days with replacement and refit.
  - Precompute per-day `XᵀX` and `XᵀΔ`, so a replicate is a weighted sum and one small solve.
  - Report the point estimate, the 5th–95th percentile interval, `n_intervals`, and `n_days`.
- **Insufficient data.** If `n_days < 3`, or fewer than 24 used intervals have Δ > 0, print "insufficient
  data" for the fit, plus the counts.
- **Boundary-placement uncertainty (rev 2, 55-04, accepted by the orchestrator).** A 0.1 step first seen after
  an idle gap belongs partly to the tail of the last activity and partly to the idle hours. No sample resolves
  this.
  - So the whole analysis runs under two placements of `m` between the same two anchoring samples:
    - **time**: §6.2's interpolation in time;
    - **drain**: interpolation along `rate × list-$ + α × time`, with rate and α from a point fit, two
      fixed-point passes.
  - Both use the same used intervals and the same bootstrap day draws.
  - **Point estimates use the time placement. Every reported interval is the union of the two placements'
    bootstrap intervals,** and so is the list-price verdict's.
  - In the ground-truth tests the two placements bias in opposite directions. Each alone covered the truth
    on 2–4 of 10 seeds in the lagged scenarios; the union covers it on 8–10 of 10 in every scenario. The cost
    is about ±1.5–3 % relative width on noise-free synthetic data.
  - `--json` states this under the top-level key `method`.

| Fit | Columns X_g | What it answers |
|---|---|---|
| **pooled** | L (list USD) | `rate` = % of the weekly limit per list-$; implied weekly limit ≈ 100 / rate list-$ |
| **by class** (Q2) | L split by class: input, output, cache_read, cache_write_5m, cache_write_1h | β_c / rate: does the meter weigh class c as list price does (1.0)? |
| **by model** | L by model | the same question for models |
| **by machine** (R4) | L by machine | rate by machine; differences point to missing or extra data |
| **peak** (Q3) | L·(1−peak), L·peak | ratio β_peak / β_off |

**Derived from the by-class fit, with intervals from the same bootstrap replicates:**

- the meter weight per token of each class, relative to an input token of the same model: (β_c / β_input) × the
  list multiplier;
- **the WR-15 number:** the meter cost of one 1 h write token ÷ one 5 m write token, for the same model, which
  is (β_1h × 2) / (β_5m × 1.25). The list value is 1.6.

**Collinearity.** The report prints the correlation matrix of the class columns. When any pair exceeds |0.95|
it warns that those classes cannot be separated with the data at hand. F6: on h02, 1 h writes are all main
sessions and 5 m writes all sub-agents, so this is expected at first.

### 6.5 Tables (ratio estimators with bootstrap intervals)

- **Rate by hour of day and by weekday** in `--tz`: ΣΔ / ΣL over the used intervals in each bin. A bin with
  ΣL below $1 prints `n/a`.
- **Drain over time:** per UTC day, ΣΔ, ΣL, and the rate, plus per window the start, the latest m, and Δ.
- **Attribution (Q1):** the estimated share of Δ by machine, model, kind (main / sub-agent), entrypoint,
  project and variant, as the L share × ΣΔ.
  - It is labelled "estimated by list-price share".
  - Below it, it says whether list-price shares are consistent with the data. The test is whether every
    class's **simultaneous** 90 % interval (Bonferroni across the five classes) contains 1.0.
  - *Rev 2 (55-04):* with five separate 90 % intervals, the verdict said "inconsistent" about 41 % of the
    time when list prices were exactly right.
- **Gate (Rev 2, 55-04):** the "insufficient data" gate (§6.4) governs these tables and the per-day rates too.
  Below it every rate prints "insufficient data" with no number (the raw ΣΔ and ΣL are measurements and may still
  print). Above it, a bin or day row is `n/a` (with its counts) when ΣL < $1, or it has fewer than 3 used
  intervals with Δ > 0, or (hour/weekday bins, bootstrapped by day) fewer than 2 distinct days.

### 6.6 Coverage block (printed first)

- machines: first and last bucket, first and last sample;
- accounts seen, flagged when more than one;
- the share of interval boundaries that are anchored;
- the inversion count;
- excluded models;
- days with tokens but no samples (meter blind), and days with samples but no tokens (an uninstrumented
  machine is draining).

## 7. Measured vs estimated

What is **measured**:

- meter values at 0.1 % resolution and their observation times (±1 refresh for `fresh` samples);
- token counts per call (exact, from the API's own `usage`);
- coverage gaps.

What is **estimated**: everything in §6.4 and §6.5, namely rates, class and model weights, attribution and the
peak ratio. Each is estimated from the co-movement of the two and depends on:

1. all draining machines being instrumented (α absorbs the rest, but it costs precision);
2. the price table as the base scale;
3. the meter being linear in tokens within a window.

The report repeats this list in its footer.

## 8. Privacy (R5)

**The only fields that leave a machine** are those in §4. The allowlist is enforced twice:

- by the client, which builds rows field by field and never copies a record;
- by the relay, which rejects extra fields (`extra="forbid"`).

**No content, paths or tokens.**

- No content field (`message.content`, prompts, tool input or output, `api-request*` records) is ever stored
  locally or sent.
- `project` is a basename.
- No absolute path is stored in `local.sqlite` other than the `files.path` scanner bookkeeping, which never
  leaves the machine.
- The installation token is never printed, logged or stored outside the relay config.

**Tests** (55-03) scan a fixture transcript that contains a marker string in prompts, tool inputs, tool results
and `cwd` paths. They assert that the marker appears in neither `local.sqlite`'s bucket rows nor the
serialized POST body. Only the basename of `cwd` may appear.

## 9. Budgets

- **Sampler.** The common case is no write and no spawn: one `stat` and two small JSON reads (the session file,
  and `roots.json` since rev 3). It takes at most 2 ms on h02, measured over 1000 calls. With a write: at most
  5 ms.
  - The `statusline.py` test files pass unchanged in count and result.
  - The status line's output is byte-identical with and without the sampler installed.
- **Sync.**
  - The first backfill covers 8 days of h02's transcripts. Its wall time is recorded in the log.
  - An incremental sync with nothing new costs less than 1 s.
  - A sync never runs twice at once (`sync.lock`).
- **Relay.**
  - A 5000-bucket batch commits in less than 2 s in the test suite.
  - Export pages are bounded by `limit`.
