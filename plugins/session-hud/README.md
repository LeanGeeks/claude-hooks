# session-hud

A Claude Code mod: a pane beside the chat with what the status line has no room
for. **Alt+H** shows and hides it, in the middle of a turn too; `/hud` does the
same.

| Section | Shows |
|---|---|
| Timers | Every pending `CronCreate` job and `/loop` wakeup, soonest first: fire time, countdown, `↻` when it recurs, and its prompt. Select a row to read the schedule and the whole prompt. |
| Background | Shells and monitors running in the background, an agent's too: the countdown of one that begins with `sleep N` (how Claude often sets a short timer), else how long it has run. Subagents are in the agent list. |
| Context | Share of the context window used, and tokens |
| Prompt cache | `warm` with the time left, or `cold` with what the next turn caches again; the cause of the last miss; the keep-warm plan, its last ping and its switch |
| Limits | The 5h and 7d windows with their reset times, and the session's cost at API prices (an estimate) |

## Keys

| Key | Does |
|---|---|
| Alt+H | Show or hide the pane, from the prompt or from the pane |
| ctrl+x tab, or a click | Give the pane the keyboard; Tab walks the buttons, Esc returns to the prompt |
| 1 to 9 | With the keyboard in the pane: press that row's Cancel, timers first |

Cancel takes two presses: the first turns the button into `Sure?`
for five seconds.

Alt+H does nothing while one of Claude Code's own dialogs (a permission prompt,
a question, a menu) is open or an agent's view is on screen: Claude Code does
not pass keys to mods there.

## How it reads timers

Through the `CronList` tool, which runs the settings hooks as any call does. So
it is called when the pane opens, after a timer is created, cancelled or
scheduled, when a turn ends, and when a timer comes due, never on every redraw.
With the pane closed it is called only as the cache nears its expiry (below).
Cancel calls `CronDelete`. Countdowns are redrawn every 5 seconds while the pane
is open, and every second when one is under a minute.

## How it follows background tasks

Mods have no list of them to read. Each is recorded when its `Bash` or `Monitor`
call answers, dropped at the notification that it ended, and checked against the
running tasks that the end of a turn reports. Cancel calls `TaskStop`. A session
that was already running when the mod loaded shows its earlier tasks at the next
end of turn, as `running` with no time.

## Keeping the cache warm for a timer or agents

A timer that fires, or an agent that reports back, after the prompt cache has
expired pays for writing the whole conversation to the cache again. So the mod
pings the cache first, whether the pane is open or not. On Opus 5.5 a 135k conversation costs about $1.08 to write
for an hour and $0.03 to read (December 2026), and a ping is one such read.

51 minutes after the cache was last used, 9 before it expires, it calls `CronList`
and lists the agents. If something with a known time is due more than about 53
minutes after that last use, or an agent is at work, it asks the model for one word with `$.model.fork`: the
conversation's last request again, with every tool denied. The question says that it is automated, that it asks for no work, and
that the reply is the word `ok`. The read restarts the hour. Nothing is added to
the conversation and no turn runs. The question counts toward the session's usage.

It counts timers, `/loop` wakeups and the main session's background `sleep N`,
and agents at work: subagents, teammates and background workflows. A teammate
that is idle does not count. When an agent will end is not known, so it is pinged
for every 51 minutes until it ends, 12 times at most (10 hours); the session's
next turn starts the count again.

Claude Code's idle compaction would undo this: 54 minutes after the last response
it replaces a long conversation (200k tokens or more, see
`CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS`) with a summary. No setting moves that time,
and a ping does not either. So once a ping has worked, the mod refuses that
compaction while the timer or the agents are still to come. Pinging at 51 leaves
room for two retries before it. With nothing to wait for, a timer too far off, or
no ping that worked, the compaction goes ahead. `/compact` is never refused. Nor
is the compaction of a conversation that is running out of room: the mod only
refuses one that comes when the idle one is due, and not once a turn has begun.

A conversation over 450k tokens is left to the idle compaction, since every later
request would read all of it again. The ping then waits until 57 minutes: if the
compaction ran, there is too little left to ping for; if it did not, the ping
keeps the cache as usual. The pane says so beforehand. Change the size under
**Keep full context up to** in `/config`, or with `/plugin configure session-hud`.
Project settings cannot set it: Claude Code does not read a mod's options there.

0 never refuses the compaction. A number above the context window leaves no size at
which it is let through.

It does not ping:

- with nothing pending, or for a timer that would take more than 12 pings (the pane
  says so);
- a cache on the 5 minute lifetime: other providers, or a plan in overage;
- a conversation under 20k tokens, or one whose cache is already cold;
- after a ping that missed the cache, until the session's next turn;
- in a `-p` run.

A failed ping is tried three times. **Keep warm for timers and agents** in the pane
turns it off for that session; a new session starts with it on. Other background
work with no known end (a monitor, a build) is not waited for.

### A subagent's own cache

Claude Code gives a subagent the 5 minute cache, on a subscription too. One that
waits longer than that inside a tool call (a `sleep`, a build, a test run) writes its
whole conversation again when it goes on: about $3 at 600k tokens on Opus 5.6, against
$0.12 to read it (December 2026).

So each subagent at work is pinged 4.5 minutes after its last request, and every 4.5
minutes from then on, with `$.model.complete({ from: { agentId } })`: its last request
again with a question that asks for the word `ok`. Nothing is added to its
conversation. This goes on in a `-p` run too, and whatever the main conversation does.

It does not ping an agent:

- that has ended or waits for a message, or has under 20k tokens;
- on the 1 hour cache (`subagentPromptCacheTtl`), or on a model that is not Claude;
- more than 12 times in a row (54 minutes), until its next request;
- whose cache has expired: a failed ping is tried again twice, 10 seconds apart;
- after a ping that sent more than it read, until its next request. A ping sends the
  agent's last tool results uncached, so this is an agent whose last step read most of
  what it knows.

Replayed over the 912 subagents of 30 days (December 2026, API prices, cache only):
$3,422 with no pings, $2,890 with `"subagentPromptCacheTtl": "1h"`, $2,504 with them.
The 1 hour cache is the cheaper one only for an agent that waits most of the time.

The pane shows the number of these pings and the last one. The same button turns them off.

## Known limits

Limits are the ones Claude Code itself reports. The z.ai and ccr quotas and the
peak hours that `statusline.py` fetches are not shown yet.

## Installing it

`./install.sh` installs it with the statusline feature, from the marketplace in
this repository, as it does `agent-rows`. Sessions already open need
`/reload-plugins` or a restart. The mod is read live from the checkout.

For one session, without installing: `claude --plugin-dir plugins/session-hud`.

## Checking it

```
python3 tests/run_all_tests.py --module plugin_session_hud
```

The test kit cannot press a prompt key, so the tests toggle with `/hud`; check
Alt+H in a live session.
