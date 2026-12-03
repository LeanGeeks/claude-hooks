# 55-01 — Relay: the usage store (schema v7, batch and export)

**Status:** todo · **Depends on:** — · **Touches:** `relay-server/` only

**Read first:**

- [brd.md](./brd.md): F9, D1, R3, R5.
- [architecture.md](./architecture.md): §3 (all of it), §4 and §8.
- [state.md](./state.md): the invariants.
- `relay-server/relay_server/db.py`: `SCHEMA_SQL`, `MIGRATIONS`, `init_schema`.
- `relay-server/relay_server/app.py`:
  - `require_installation` (`:190-225`), for auth and `request.state.installation_id`;
  - `run_in_thread`;
  - a recent pair of routes for style: `GET /v1/answers` (`:1197`).
- `relay-server/relay_server/models.py`: the pydantic style already in use.
- `relay-server/tests/conftest.py` and `test_answer_feed.py`: how tests build the app, issue tokens and bind
  installations to a user.
- `relay-server/README.md`: "Running the tests" (the `.venv`).

## Scope

1. **Schema v7** in `db.py`:
   - `SCHEMA_VERSION = 7`;
   - the §3.1 DDL in `SCHEMA_SQL`, for fresh databases;
   - `MIGRATIONS[7]` with the same statements, for v6 → v7.
   - Existing tables stay unchanged.
2. **`relay_server/usage.py`:**
   - the pydantic request models with `extra="forbid"` and the validation in §3.2;
   - the SQL helpers: insert samples, upsert buckets with change detection and seq allocation, and the
     scoped export query.
   - Keep `app.py` thin.
3. **Routes in `app.py`:** `POST /v1/usage/batch` and `GET /v1/usage/export`, exactly as §3.2 and §3.3
   describe, behind `require_installation`. All DB work goes through `run_in_thread` in one transaction.
4. **Tests:** `relay-server/tests/test_usage.py`. At minimum:
   - **Migration.** A v6 database migrates to v7 with existing rows intact. A fresh database is v7. Running
     `init_schema` twice is a no-op.
   - **Samples.** Posting is accepted. A replayed batch reports duplicates and does not bump `seq`.
   - **Buckets.** An insert takes a new seq. An identical re-post is `unchanged`, with no new seq. Changed
     values replace the row and take a new seq. A bucket that differs in only one key column is a separate
     row.
   - **Validation (422).**
     - An unknown top-level field, an unknown sample field and an unknown bucket field (e.g. `"content"`).
     - A bad `machine`, a `/` in `project`, a negative count, a pct > 100, a `bucket_start` off the 300 s
       grid, and `observed_at` more than 24 h ahead.
     - More than 2000 samples or 5000 buckets.
   - **Auth.** Both routes return 401 without a token or with a revoked one.
   - **Export.**
     - Ordered by `seq` across both tables; `after_seq` paging with `more` and `next_seq`.
     - `limit` capped at 20000.
     - **Scope:** two installations bound to user A see each other's rows. An installation bound to user B
       sees none of A's rows, and A sees none of B's. An unbound installation sees only its own.
   - **Performance.** A 5000-bucket batch commits in under 2 s; record the time.
5. **`relay-server/README.md`:** a short section on the two endpoints and the scope rule.

## Constraints

- No change to existing routes, tables or behaviour.
- The existing relay suite stays green: `cd relay-server && ./.venv/bin/python -m pytest tests -q`. Baseline:
  370 passed.
- **No deploy.**
  - Do not run `docker`, `docker compose` or anything that touches the running relay or its volume.
  - The deploy is 55-06.
- Do not touch the client side (`.claude/`), `install.sh` or the hooks suite.

## Done when

- The relay suite is green; record the new count.
- The repo's hooks suite is unaffected. Skip it unless you touched something outside `relay-server/`, which
  you should not.
- The report lists each §3.2 validation rule and the test that pins it.
