# cache-probe: how long a provider really serves a prompt prefix from cache

The status line's prompt-cache cell counts down the TTL Claude Code **asked for** — five
minutes by default, an hour for a Claude subscription or behind a knob. Whether the
**provider** keeps that promise is a separate question, and for GLM it has a different
answer: z.ai caches on its own, reports cache reads but never a cache write or a TTL
bucket, and keeps a prefix far longer than five minutes. `cache-probe` measures the fact.

It runs from the checkout; nothing is installed:

```bash
.claude/bin/cache-probe transcripts --days 30 --model glm     # what existing sessions show; costs nothing
.claude/bin/cache-probe run --profile claude-lg --model 'zai-glm-5.4[1m]' \
    --arm default --arm 1h                                    # a controlled measurement; spends plan quota
```

Exit codes: 0 ok, 1 error or stopped, 2 usage, 3 refused (a worker already has the run).
Logic lives in `.claude/hooks/cache_probe_lib.py`; tests in
`tests/test_unit_cache_probe.py` (`python3 tests/run_all_tests.py --module unit_cache_probe`).

## What a measurement is

Every Claude Code transcript records each API request as an `api-request` entry — when it
was sent, the `cache_control` markers it carried (`ttl` included) and its betas — and the
provider's `usage` on the assistant entry that answers it. Two consecutive requests of one
conversation make a **pair**:

| | |
|---|---|
| idle | seconds between the two request starts — a cache entry's clock starts at request start, and every read restarts it |
| coverage | of the tokens the earlier request sent, the share the later one read back |
| fresh ratio | of the later request's prompt, the share the provider treated as new — a token it wrote to its cache counts as new, whether the write is reported in `cache_creation_input_tokens` (Anthropic's way) or as plain input (z.ai's) |

A verdict follows: **warm** (coverage ≥ 0.95, or fresh ≤ 10 %), **cold** (coverage ≤ 0.35,
or fresh ≥ 50 %), else **partial**. Conversations are judged on coverage, because the new
content between two of their requests can be large; a probe ping, which adds a few tokens,
on the fresh ratio.

Each assistant entry also names the request it answers (`requestRef`) and carries the
harness's own TTL claim (`promptCacheRequested`) — the number the status line shows. The
reader puts both on the request and compares the claim with the markers that left:

- **claim** — what the status line says (`promptCacheRequested`);
- **wire** — what the request carried (`cache_control`, `ttl`);
- **fact** — how long the provider actually served it (the pairs).

Three rules keep a verdict honest:

- *Consecutive means in one conversation.* A parent transcript logs a subagent's requests
  between the main thread's own, and the agent's answers go to the agent's own file: those
  requests are neither a pair nor a break. The pair is made in the agent's file, where the
  requests carry no `isSidechain` and the answers naming them do — so a request is found by
  `requestRef` over the whole file, never by the flag of the entry that answers it.
- *A miss needs no other explanation.* A pair with a compaction boundary between its two
  requests (Claude Code 2.1.316–2.1.322 log the note just after the first post-compaction
  request; that counts as before it), a changed request shape (`shapeHash`), a changed
  model, or a later prompt smaller than the earlier one (`prompt_shrank`: something was
  taken out — a rewind, an edit, a cleared tool result — and coverage of the earlier prompt
  could not reach warm anyway) is flagged and the passive report drops it. A TTL that changed between the two
  requests, or a ledger that disagrees with the wire, is flagged and kept: it reports, it
  does not explain.
- *Small prompts prove nothing.* In a short conversation a cold cache and a warm shared
  system prompt read the same, so `transcripts` drops pairs whose earlier prompt is under
  20K tokens (`--min-prefix`).

## `transcripts`: what already happened

```bash
.claude/bin/cache-probe transcripts [--days N] [--model SUB] [--min-prefix N]
                                    [--list] [--min-idle S] [--include-flagged] [--include-probe] [--json]
```

Reads every transcript modified within `--days` (default 30), including subagent
transcripts, and calls nothing. `--model` keeps the pairs whose model contains the text;
`--list` prints every pair with at least `--min-idle` (default 300 s) of idle, each with
the transcript and line it came from. The tool's own probe sessions are skipped.

Measured on 2026-12-07 with `--days 7 --model glm`:

```
files 460 · probe sessions skipped 0 · without request records 31 (an older Claude Code)
pairs 2256 · dropped: flagged 18, small 23, other model 23971, request without usage 48
harness ledger vs wire (the TTL the status line shows vs the one in cache_control): 0 disagreement(s) over 26735 requests

model family               requests  ttl asked 5m/1h/none   buckets reported 1h beta
zai-glm-5.3                     871  871/0/0                              0       0
zai-glm-5.3-flash               239  239/0/0                              0       0
zai-glm-5.4                    1277  1277/0/0                             0       0

zai-glm-5.3 — idle before the request → share of the earlier prompt read back
  idle before      n   warm   part   cold  median cov
  <5m            787    787      0      0        1.00
  5-10m            9      9      0      0        1.00
  10-20m           9      9      0      0        1.00
  20-30m           3      3      0      0        1.00
  30-45m           2      2      0      0        1.00
  45-60m           2      2      0      0        1.00
  1-1.5h           2      0      0      2        0.06
  3-6h             1      0      0      1        0.20

zai-glm-5.3-flash — idle before the request → share of the earlier prompt read back
  idle before      n   warm   part   cold  median cov
  <5m            223    222      0      1        1.00
  5-10m            1      1      0      0        1.00
  10-20m           2      2      0      0        1.00

zai-glm-5.4 — idle before the request → share of the earlier prompt read back
  idle before      n   warm   part   cold  median cov
  <5m           1187   1187      0      0        1.00
  5-10m           15     15      0      0        1.00
  10-20m           4      4      0      0        1.00
  30-45m           5      5      0      0        1.00
  1-1.5h           2      0      0      2        0.00
  3-6h             2      0      0      2        0.00
```

The table counts verdicts per idle bucket rather than rounding them to shares: one cold
pair in 223 must stay visible.

Read it in three layers:

- **Claim equals wire.** The `harness ledger vs wire` line covers every model, not only
  the ones filtered for, and every request whose answer is on record, subagents' included:
  in 26,735 requests the TTL the status line showed never differed from the one on the
  request. The status line reports faithfully what Claude Code asked for.
- **The provider's signature.** Claude Code asked for the five-minute TTL on every GLM
  request, and z.ai attributed no cache write to any bucket.
- **The fact.** `zai-glm-5.3` was still served from cache after 11.1, 11.4, 12.1, 18.6,
  26.2, 37.5 and 52 minutes of idle, and cold after 77, 90 and 189; `zai-glm-5.4`, in
  sessions of 280–580K tokens, after 40 and 44 minutes, and cold after 64 and 78. The five
  minutes were asked for, sent, and not kept to. One `zai-glm-5.3-flash` request 5 seconds
  after the last one read nothing back, with no other explanation on record.

## `run`: make it happen under control

```bash
.claude/bin/cache-probe run --profile NAME [--model M] [--arm ARM]... [--gaps MINUTES] [--gaps-for ARM=MINUTES]
                           [--replicates N] [--stagger S] [--blob-words N] [--turn-timeout S]
                           [--claude-bin PATH] [--dry-run] [--foreground]
```

Passive data only shows the gaps that happened to occur. A run makes them: for every
(arm, gap, replicate) it opens one session, warms it, and pings it after exactly that
idle. One session is two headless turns of `claude -p`:

| turn | what it does |
|---|---|
| warm | `--session-id <uuid>`: sends a prompt holding a blob of `--blob-words` unique pseudo-random words |
| ping | `--resume <uuid>`, `gap` minutes after the warm request was *sent*: "Reply with the single word PONG." |

Every turn runs with the same flags, because a flag that differed would change the request
shape between the two: `--tools ""` (the static prefix stays small next to the blob),
`--setting-sources project,local` (no user settings: none of the host's hooks, plugins or
status line runs, so nothing reaches Telegram or the relay), `--strict-mcp-config`,
`--effort low --max-turns 1 --output-format json`. The environment is the profile's own
variables (`--profile`, read from `~/.claude/profiles.toml`) or, without one, the caller's
`ANTHROPIC_*` — never `CLAUDECODE`, a session id or a parent's TTL knobs.

**Arms.** An arm is a set of environment knobs added to the profile. Presets: `default`
(nothing), `1h` (`CLAUDE_CODE_PROMPT_CACHE_TTL=1h` and its subagent twin), `1h-force`
(`ENABLE_PROMPT_CACHING_1H=1`). Any other arm is written out: `--arm 'mine;KEY=VALUE'`. A
bare name that is not a preset is an error — an arm meant to carry a knob and carrying
nothing would quietly measure the default a second time.

**Gaps.** `--gaps` in minutes (default `1.5,6,20,45,70`), `--gaps-for ARM=...` for one arm,
`--replicates` sessions per arm and gap (default 2, because eviction is not always a
timer). The wall time is the longest gap. **Keep a gap of 3 minutes or less in every
arm**: it is the control (below), and an arm without one gets no conclusion.

**Cost.** Each turn is one short request: about 11K tokens with the default 6000-word
blob. The defaults — five gaps, two replicates — make ten sessions, twenty turns, per arm:
roughly 220K tokens of plan quota per arm, the pings' half mostly as cache reads.
`--dry-run` prints the session count before anything is spent.

**Blob size.** About 1.5 tokens per word, on top of a static prefix near 2K tokens. z.ai
caches nothing under about 4.1K tokens (a 3858-token prompt was never read back; a
4363-token one was), so the default is well clear. The blob is also deliberately larger
than the static prefix: sessions that share a system prompt can keep that part warm for
each other, so a cold conversation may still read the static part back — with a blob of
several thousand unique tokens that share is small, and the fresh ratio sees only the
conversation.

### Following a run

`run` detaches a worker that holds no terminal and writes `state.json` after every turn.

| command | |
|---|---|
| `status [RUN]` | progress, the worker, what is due next and when everything ends |
| `report [RUN] [--json]` | the report; recomputed from the recorded requests every time |
| `wait [RUN]` | blocks until the run ends, then prints the report |
| `stop [RUN]` | ends the run: a waiting worker within seconds, one with a turn in flight once that turn is done (up to `--turn-timeout`) |
| `resume [RUN]` | continues a stopped or interrupted run: every turn still pending runs, each at the idle it actually gets. Refused when this shell would send to another host than the run measured. An arm knob the run directory keeps masked — its name looks like a secret's — is read back from the environment, which must carry it |
| `list` | every run |
| `clean [RUN]` | deletes a run's probe transcripts and work directory; the run directory stays as evidence. Without `RUN` only finished runs are swept: a stopped or interrupted run can still be resumed, and its warmed sessions are those transcripts |

`RUN` is a run id or its unique prefix; left out, the latest run. Runs live under
`~/.cache/claude-cache-probe/runs/<run-id>/` (`CLAUDE_CACHE_PROBE_DIR` moves the root):
`state.json`, `events.jsonl`, `worker.log`, `report.txt`, `work/`. Only env *names* and
public values are written there — the profile's token reaches the worker and its turns
through the environment and is written nowhere: a variable that is a secret by its name,
that holds a known secret inside it, or that is a URL with a user and a password keeps its
name only, and an error the gateway hands back is redacted before it is recorded.

A worker writes its record within a second of being spawned. Until it does — after `run` or
`resume` — `status` says `starting` and `wait` keeps waiting, for 90 s if the worker never comes.

## Reading a run's report

A real one — the first validation run, whose blob turned out to be too small:

```
arm        asked gap actual idle warm prompt read back  fresh coverage verdict ttl
default         1.5m        1.5m        3858         0   3872    0.000 cold    5m
1h              1.5m        1.5m        3906         0   3920    0.000 cold    1h

default — 1 session(s) measured · TTL on the wire: 5m x1
  inconclusive: the control session was not warm (see checks)
1h — 1 session(s) measured · TTL on the wire: 1h x1
  inconclusive: the control session was not warm (see checks)
default and 1h are not compared: default has no warm control session of its own

checks
  ! control failed: default/1.5m/1 — a ping sent 1.5m after the warm turn did not read the prefix back. It is not reproduced on resume, and no cold verdict in arm default means anything
  ! control failed: 1h/1.5m/1 — a ping sent 1.5m after the warm turn did not read the prefix back. It is not reproduced on resume, and no cold verdict in arm 1h means anything
  ! not one request in this run read a token back from cache. With a control this short that points at the prompt, not the clock: at 3858 tokens it may be below the provider's minimum cacheable size (z.ai caches nothing under about 4.1K tokens) — raise --blob-words and run again
```

- **The rows are facts.** `asked gap` is the plan; `actual idle` is what the transcript
  shows between the two request starts. `TTL on the wire` comes from the `cache_control`
  markers of the requests themselves, never from what the knobs were meant to do.
- **The arm lines are conclusions**, and only as strong as that arm's own control — a ping
  asked for within 3 minutes and sent on schedule. A control that is not warm makes its arm
  inconclusive: the prefix was not reproduced on resume, and no cold verdict in it means
  anything. An arm with no control of its own keeps its verdicts, caveated: a cold one may
  be a prefix that was not reproduced.
- **A late ping is a reading, not a control.** After an interruption a pending ping lands
  at whatever idle it got. It is judged at that idle and named in the report, and it is no
  sample of the gap it was asked for: arms are compared only at the idle that happened.
- **Checks** list everything that did not hold: a control that failed, an arm without one,
  a knob that did not reach the request, more requests on record than the turn sent (a
  request that failed and was retried, or something else calling the API in between), a
  shape, model or TTL that changed between the two requests, and requests that carried no
  `cache_control` marker at all.
- With two arms, a line says where one was still warm and the other cold, at the gaps both
  were measured — and only for two arms with a warm control of their own.

## What runs measured for z.ai

91 probe sessions with Claude Code 2.1.337 on 2026-12-05, 16:27Z to 20:52Z: 63 through the
router on `claude-lg` and 28 straight to `api.z.ai` on `claude-glm`. Every session
completed; every control above the provider's minimum was warm; the TTL on the wire
matched the knob in every arm.

| route | model · warm prompt | TTL asked | idle before the ping | warm | cold |
|---|---|---|---|---|---|
| router | `glm-5.3` · 11K | 5m | 1.5, 11, 17, 25 min | 8 | 0 |
| router | `glm-5.4` · 11K | 5m | 1.5, 6, 8 min | 9 | 0 |
| router | `glm-5.4` · 11K | 5m | 11, 14, 17, 20 min | 5 | 5 |
| router | `glm-5.4` · 11K | 5m | 40, 55, 65, 80, 95 min | 1 | 13 |
| router | `glm-5.4` · 50K | 5m | 1.5, 11, 17 min | 3 | 0 |
| router | `glm-5.4` · 50K | 5m | 25 min | 0 | 1 |
| router | `glm-5.4` · 4.4–5.6K | 5m | 1.5 min | 3 | 0 |
| router | `glm-5.4` · 3.9K (under the minimum) | 5m | 1.5 min | 0 | 2 |
| router | `glm-5.4` · 11K | **1h** | 1.5 min | 1 | 0 |
| router | `glm-5.4` · 11K | **1h** | 55 min | 2 | 4 |
| router | `glm-5.4` · 11K | **1h** | 65, 80, 95 min | 0 | 6 |
| direct | `glm-5.4` · 11K | 5m | 1.5, 30 min | 7 | 0 |
| direct | `glm-5.4` · 11K | 5m | 55 min | 1 | 5 |
| direct | `glm-5.4` · 11K | 5m | 65 min | 0 | 2 |
| direct | `glm-5.4` · 11K | **1h** | 1.5, 30 min | 5 | 0 |
| direct | `glm-5.4` · 11K | **1h** | 55 min | 1 | 5 |
| direct | `glm-5.4` · 11K | **1h** | 65 min | 0 | 2 |

The comparison that settles route against TTL was made inside one time window, so that
neither the clock nor the load could tell the cells apart: four replicates per cell, each
pinged after 55 minutes. The earlier runs add two such samples to every cell. Those two
runs, and the long gaps of the first run, were planned without a control of their own —
`report` says so under checks — so their cold verdicts lean on the controls of the other
runs that evening, warm in every arm and on both routes for prompts above the provider's
minimum.

| 55 minutes of idle | 5m asked | 1h asked |
|---|---|---|
| direct to z.ai | 1 of 4 warm (1 of 6 pooled) | 0 of 4 (1 of 6 pooled) |
| through the router | 1 of 4 (1 of 6 pooled) | 2 of 4 (2 of 6 pooled) |

Real `zai-glm-5.4` sessions measured the same way by `transcripts` agree: with prompts of
280–580K tokens they read the prefix back after 15.8, 18.6, 36.7, 40 and 44 minutes of
idle, and not once after 64.

- **z.ai ignores the 1-hour TTL, and the router is not to blame.** `ttl: "1h"` and the
  `extended-cache-ttl` beta were on every request of the 1h arms — straight to `api.z.ai`
  as much as through the router — and z.ai accepted them all. After 55 minutes a prefix
  was still there in 1 of 6 direct sessions and 2 of 6 through the router, against 1 of 6
  for the plain five-minute request on either route; after 65 minutes, 0 of 8 with the
  hour asked. The router's source says the same: for an Anthropic-protocol provider it
  takes the dependency's passthrough path, rewrites only `model`, `thinking` and `effort`,
  and forwards the `anthropic-beta` header.
- **Retention depends on the hour, not on a timer.** On 11K prompts `glm-5.4` was warm
  after every idle up to 8 minutes (18 of 18) and after 30 minutes in 4 of 4 sessions
  pinged at 19:17Z, but only half the time after 11 to 20 minutes in runs earlier that
  evening; after 55 minutes it survived in 5 of 24, after 65 in 0 of 16. `glm-5.3` was
  still warm at 25 minutes in every sample, and the passive data has it warm to 52 minutes
  and cold at 77.
  That is why the report speaks in counts, why `--replicates` defaults to 2, and why arms
  are compared inside one run: a single ping at a long gap, warm or cold, proves nothing.
- **Five minutes is a floor.** No `glm-5.4` prompt above the provider's minimum was ever
  cold before 11 minutes: the countdown in the status line runs out long before the cache
  does.
- **The prompt size may matter, on thin evidence.** At 50K tokens the 11- and 17-minute
  pings were warm where the 11K ones at 11 minutes were not; one session each.
- **The router drops a connection now and then.** In the first run a request in 2 of the 48
  turns failed with `ECONNRESET`; the harness retried within a second and the report names each one.

## What a report cannot see

- **The hour.** z.ai kept the same kind of prefix for 30 minutes in one window and lost
  it in 11 in another. Nothing here says why — load, the model's pool, the time of day —
  only that it changes: compare arms inside one run, and read a lone number as one
  sample, never as a lifetime.

- **Between the client and the provider.** The report shows what left Claude Code. A proxy
  or router in between may rewrite a request, and nothing here notices: when an arm's knob
  is on the wire and changes nothing, look at the proxy's own route trace before blaming
  the provider.
- **Other prompt sizes.** A probe prompt is about 11K tokens; a working session runs at
  20K to 250K. If a provider evicts by size, lifetimes differ.
- **A lifetime that is not a timer.** Two replicates that disagree at the same gap mean
  eviction depends on load, or that the gap is the edge; the report says `samples disagree`
  rather than picking one.
- **Refusals.** A provider that rejects a request answers with an error and no usage; the
  turn is listed as failed with that error and the session contributes nothing.

## Where the judgment lives

All in `cache_probe_lib.py`: `WARM_COVERAGE` / `COLD_COVERAGE` / `WARM_FRESH` /
`COLD_FRESH` (verdicts), `CONTROL_GAP_S` and `ON_TIME_S` (what counts as a control, and as
a ping at the gap it was asked for), `DEFAULT_MIN_PREFIX` (the passive floor),
`expected_ttl` (which knob puts which TTL on the wire — read out of Claude Code 2.1.337
and worth re-checking after an upgrade), and the transcript reader `read_requests`, whose
`api-request` entry, and the placing of `isSidechain` around it, are the harness's own and
may move between versions.
