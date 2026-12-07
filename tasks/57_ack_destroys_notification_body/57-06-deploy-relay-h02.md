# 57-06 — Deploy the relay, install on h02

**Status:** todo · **Depends on:** 57-01..57-05 · **Touches:** the live relay on h02, h02's installed hooks

**Orchestrator-run.** The relay serves three users — obtain the operator's explicit
consent in the conversation before touching it, and say what you redeployed and when.

**Read first:**

- [state.md](./state.md) invariant 4 (the mixed-version window this deploy opens and
  closes).
- `tasks/55_limits_tracking/55-06-deploy-and-install-h02.md` — the worked procedure;
  its playbook is this task's.
- `relay-server/deploy/` and `relay-server/README.md`.

## Procedure

1. **Consent gate** (above). Then, over `ssh anton@h02.activecdn.net`:
2. `cd ~/.bin/claude-hooks && git pull` — the epic's commits must be what runs.
3. Relay: build and restart `relay-server-relay-1` per the 55-06 procedure
   (docker compose); healthcheck; watch the logs through one `reaper_tick` — the
   sweep must find nothing new to do on healthy rows.
4. h02 client: `./install.sh --yes` and restart `claude-questions-listen.service`.
   Note: the pulled installer also installs task 58's `claude-amux-gc` timer, **on by
   default** — record in the report that it landed, and the `disable amux-gc` opt-out,
   so 57-07 can carry it in the release notes.
5. **Live verification** (the epic's done-when, on real messages):
   - send a test `ask` from an h02 session (with a qid), answer it by button from
     Telegram: body + `✅ …` + provenance in one message, keyboard gone, **within a
     couple of seconds of the tap** — this is D3's acceptance number;
   - send a `notify(ack=True)` and ack it: body preserved, marker present;
   - answer by typed reply on one of them: `✍️` line;
   - an un-acked stale alarm of the #10092 class, if still open, may be acked as the
     final proof — leave the operator the choice.
6. Record message ids and screenshots/quotes in the report.

## Done when

- 55-06's checklist passes on the new build; D1/D2/D3 are demonstrated live on h02;
  the report states the mixed-version window is now "old listeners only" and hands
  57-07 the release-note material.
