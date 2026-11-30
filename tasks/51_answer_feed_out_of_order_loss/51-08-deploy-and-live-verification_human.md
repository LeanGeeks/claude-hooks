# 51-08 — Deploy and live verification (human)

**Status:** todo · **Depends on:** 51-07 · **Owner:** human

What a fake cannot show. Record everything in a sibling `51-08-signoff-evidence.md`.

## Before deploying

- **Do task 52 first** ([`../52_h02_checkout_out_of_step.md`](../52_h02_checkout_out_of_step.md)). h02's
  installed checkout carries an unpushed, live fix (`08fc5de`, Q-626) that conflicts with this epic in two
  files, and it lacks 50-02. Step 2's "update each checkout" must not reset it.
- **The deploy ships the whole `relay-server/` tree**, so check what else in it is undeployed. Epic 46's state.md
  still says 46-01 is "done (not deployed)", and 49 touched the relay since. Write down what is going live.
- **Back up the database first:** `docker exec relay-server-relay-1 sqlite3 /var/lib/relay/relay.db ".backup
  /var/lib/relay/relay.db.pre-v6"`, or a Python equivalent if the image has no `sqlite3` binary.

## Steps

1. **Relay.** On h02, `cd /home/anton/.bin/claude-hooks/relay-server && docker compose up -d --build` (see
   `relay-server/README.md` "Deploy the relay"). Then check, read-only:
   - `schema_version` is 6;
   - every `answered` row has an `answer_seq`, the values are unique, and `max(answer_seq)` equals the number of
     answered rows;
   - #9279's `answer_seq` is above #9391's.
2. **Hooks, on both machines:** update each checkout and run `./install.sh --yes`. On h02, also update the checkout
   the `relay_server` `.pth` points at, because the listener imports the client from there. Restart
   `claude-questions-listen`.
   - The journal shows one replay (`after_seq=0`, then the pages), then polls with `after_seq=N`.
   - `--status` shows both watermarks.
   - No queue file changed, and no Telegram message was re-edited, except ack-notifications (D6).
3. **The incident, live.** In a throwaway workspace, never hyppie-flow's queue, ask A then B through the
   questions MCP. Answer B, wait for it to apply, then answer A. Both are applied.
4. **Reconcile.** In the throwaway workspace, stop the listener, answer a question, then set the feed's seq
   watermark past it by hand in the index (back the index up first), and start the listener. The answer is
   applied by reconcile within one pass, or at once with `claude-questions --apply-relay <id>`. Restore the
   index afterwards if it was edited.
5. **Full option text.** Answer a question with an option over 64 characters by button. The queue file holds the
   whole option.
6. **No self-escalation.** Ask a role whose escalation resolves to the operator's own chat with a short
   `escalate_after`. No copy arrives, and the nudges still do.
7. **The other machine.** On the workstation, confirm the listener upgraded its index and polls with
   `after_seq`.

## Done when

- The evidence file has the outputs of steps 1–7. Mark 51-08 `done` in state.md only when the operator
  confirms them.
