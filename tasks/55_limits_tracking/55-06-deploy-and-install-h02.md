# 55-06 — Deploy the relay and install on h02 (orchestrator, with operator consent)

**Status:** todo · **Depends on:** 55-01..55-05 committed · **Agent:** none. The orchestrating session runs
these steps itself.

The relay serves three people (brd F9). **Ask the operator before step 1**; a redeploy restarts it for about
ten seconds.

## Steps

1. **Relay.**
   - Before: record `docker inspect relay-server-relay-1 --format '{{.Image}}'` and the schema version
     (read-only `sqlite3` through `docker exec`, `mode=ro`).
   - Deploy: `cd ~/.bin/claude-hooks/relay-server && docker compose up -d --build`.
   - After:
     - the container is healthy;
     - `/health` is ok;
     - schema 7, read-only;
     - the existing tables' row counts are unchanged;
     - `GET /v1/installations/me` answers with h02's token. Use the relay client with the token read from
       the config, never printed.
2. **Install.** In `~/.bin/claude-hooks`: `./install.sh --yes --with limits`.
   - `diff` the four installed paths against the repo.
   - `~/.local/bin/claude-limits` resolves.
   - The manifest records `limits: installed`.
3. **First sync.** `claude-limits sync -v`.
   - Record: the wall time, the backfill counts, and the batches pushed.
   - `claude-limits status` shows nothing pending and no error.
4. **Samples arrive.**
   - After this session's status line has refreshed past an API call, `samples.jsonl` has a line, or the
     outbox was already pushed.
   - `claude-limits pull && claude-limits report --offline` shows h02 in coverage, with samples and buckets.
5. **Relay side, read-only.** `usage_samples` and `usage_buckets` hold h02's rows. Spot-check that no column
   holds anything outside §4.
6. **The repo's suites,** run once more after the install: hooks, statusline, relay.

## Done when

- Steps 1–6 are recorded in state.md's log, with numbers.
- A failure at any step is a HALT, recorded with its output, and the step is not papered over.
