# 57-07 — Listener rollout, other machines

**Status:** todo · **Depends on:** 57-06 · **Touches:** every machine running the listener

**human** (operator). Do not spawn agents for this.

On each machine that runs `questions-listen`:

1. `cd ~/.bin/claude-hooks && git pull`
2. `./install.sh --yes` (manifest replay — never `--all`)
3. `systemctl --user restart claude-questions-listen.service`

Until a machine does this it keeps the old listener: against the new relay its stub
PATCH still wins (accepted degradation, state.md invariant 4) — the body dies on that
machine's messages until it is updated.

**Release notes to send with the rollout** (material from 57-05/57-06 reports):

- Terminal edits are now relay-side and immediate: ✅/✍️ + button strip land at tap
  time; the sweep is only a failure net.
- The install also brings task 58's `claude-amux-gc` timer, on by default;
  `./install.sh disable amux-gc` opts out.
- Escalated copies now carry a banner; answers on them record as operator decisions.

**Done when** every listener machine reports the new version live (a answered test
message per machine shows body + marker within seconds).
