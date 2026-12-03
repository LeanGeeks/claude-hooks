# 55-07 — Install on the other machines (human)

**Status:** todo · **Depends on:** 55-06 · **Owner:** the operator

**First, on h02:** `git -C ~/.bin/claude-hooks push origin main`. The epic-55 commits are local to h02 until then.

Run on each machine that drains the plan: the workstation, t480s, and any other. Each must have the
`telegram` feature bound, so `~/.config/claude-tg-relay/config.toml` exists.

```bash
cd <the claude-hooks checkout>          # e.g. /data/sync/work/leangeeks-ai/claude-hooks
git pull                                # must include epic 55
./install.sh --yes --with limits
claude-limits sync                      # first backfill (8 days) and push
claude-limits status                    # expect: relay ok, nothing pending, no error
```

Then, on any machine: `claude-limits report`. The new machine is listed under coverage with its buckets.
Samples appear once a session on it has made an API call.

**Notes:**

- A machine whose checkout is behind `origin` must be brought in step first. For h02 history, see task 52.
- A machine without the relay config still records locally. Its data is pushed once the config exists.
- If a machine runs Claude Code under a different account, it shows up as a second account in coverage. The
  report keeps the accounts apart.

## Done when

Every machine that drains the plan appears in `claude-limits report` coverage with buckets and samples, or the
operator lists the ones left out and why.
