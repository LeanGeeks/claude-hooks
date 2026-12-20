# session-hud

A Claude Code mod: a pane beside the chat with what the status line has no room
for. **Alt+H** shows and hides it, in the middle of a turn too; `/hud` does the
same.

| Section | Shows |
|---|---|
| Timers | Every pending `CronCreate` job and `/loop` wakeup, soonest first: fire time, countdown, `↻` when it recurs, and its prompt. Select a row to read the schedule and the whole prompt. |
| Background | Shells and monitors running in the background, an agent's too: the countdown of one that begins with `sleep N` (how Claude often sets a short timer), else how long it has run. Subagents are in the agent list. |
| Context | Share of the context window used, and tokens |
| Prompt cache | `warm` with the time left, or `cold` with what the next turn caches again; the cause of the last miss |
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
Cancel calls `CronDelete`. Countdowns are redrawn every 5 seconds while the pane
is open, and every second when one is under a minute.

## How it follows background tasks

Mods have no list of them to read. Each is recorded when its `Bash` or `Monitor`
call answers, dropped at the notification that it ended, and checked against the
running tasks that the end of a turn reports. Cancel calls `TaskStop`. A session
that was already running when the mod loaded shows its earlier tasks at the next
end of turn, as `running` with no time.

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
