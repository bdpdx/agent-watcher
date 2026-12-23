# agent-watcher

agent-watcher is a process helper for CLI coding agents (Claude Code, Codex and agy) running in tmux panes or, on
macOS, iTerm2 tabs. It runs on macOS and Linux. It learns what each agent is doing from its **hooks and session logs**, reports to one Slack channel
per project, `#<project>__agent-watcher`, and carries out decisions from that project's **GM** (and the owner) by
typing a small fixed set of strings into the agents' terminals. It is not a project worker. No Slack text and no
model output is ever typed into a terminal.

Each developer machine runs its own watcher and bot (e.g. `agent-watcher-a`); all of them share each project's
channel. The GM's side is documented in [docs/GM.md](docs/GM.md).

## Discovery (no agent list, no project setting)

The watcher follows a **1:1:1 rule: one agent home ↔ one bot ↔ one project** at a time.

- **Projects** are the `*__agent-watcher` channels this watcher's bot belongs to. Invite the bot to a
  project's channel and the watcher serves it; remove it and it stops.
- **Agents** are found by scanning running `claude` / `codex` / `agy` processes that run in a tmux pane or an iTerm2
  tab. Each process's environment gives its home (`CLAUDE_CONFIG_DIR` / `CODEX_HOME`, default `~/.claude` /
  `~/.codex`; agy's is always `~/.gemini`, so a machine runs at most one agy agent) and terminal (`TMUX` +
  `TMUX_PANE`, else `ITERM_SESSION_ID`); its working directory is its clone. agy's session is its conversation:
  the one its hooks name, else the one agy last used in that directory (`antigravity-cli/cache/last_conversations.json`).
  tmux wins when both are set, since a tmux server started from iTerm2 passes that tab's id to every pane.
- An agent is **managed exactly while its current session is registered in a watched project**, per its
  Slack listener's state (`<home>/slack-agent-chat/state.json`), i.e. after `chat project join`. Before
  that, ordinary session activity is not reported. Explicit project startup requests are checked separately.
  If the registration disappears but the same session keeps running (agents stop
  their Slack watcher before a cohort restart), the agent is **detached**: reports stop, but it can still be
  restarted or moved, for up to `detached_grace_s`.
- Scans run on tmux pane and iTerm2 tab changes, on hook events from unknown sessions, on listener state
  changes, and every `discovery_sweep_s`.
- 1:1:1 violations (two sessions on one home, one session in two projects) are reported and left alone.
- Relaunch commands are rebuilt from the running process. `agents.toml` is optional per-agent overrides
  (`launch`, `pre_launch`, `worktree_roots`).

Normal Codex restarts, moves and cohort restarts pass an explicit project startup assignment: follow the
workspace's startup procedure now, identify yourself with `slack-mcp-server chat whoami`, join and register the
new session before asking for further work, then continue from the assigned handoff or report an actual startup
blocker. The configured agent kind selects this prompt for rebuilt commands, start scripts and custom `launch`
overrides. Claude and agy still receive `join project <project>`; recovery relaunches keep their recovery prompt.
A restart completes only when a new session registers in the destination project.

For fresh/manual starts, an exact `join project <project>` or `start project <project>` launch argument or
explicit user request in the current session transcript establishes a startup expectation. This works with
Claude, Codex and agy. The watcher verifies the home's Slack bot with `chat whoami`, then checks the current
session's registration for that bot and destination. If startup is incomplete after `online_timeout_s`, the
watcher reports the missing or inconsistent registration once, mentioning a recognized blocker signal when
available. Ordinary sessions without explicit startup intent are unaffected. Successful startup outcomes are
retained across watcher restarts so deliberate disconnects are not mistaken for failed startup. The watcher
reports startup failures without typing into the session or changing approvals. Old transcript requests first
seen after the startup timeout are treated as historical unless the watcher already recorded an expectation.
This prevents old deliberately disconnected sessions from producing a new warning at watcher installation; a
watcher that was offline throughout the startup interval may therefore miss that historical request.

## Local mode (no Slack)

`[local] manage = ["codex"]` manages every running agent of those kinds even when it hasn't joined a watched
project. Each one is named after its home (`~/.codex-g` → `codex-g`), and its reports go to `audit.log`.

Codex records a turn's fatal error in the rollout's `task_complete` (`error.codex_error_info`:
`server_overloaded`, `cyber_policy`, …). The watcher reads it there, and also reads each Codex screen every
`screen_poll_s` as a fallback, counting an error only when it is the last thing on screen and Codex is idle. With `[codex_capacity]` set, the retry first moves the session to the
next effort of `model` (round-robin) through `/model`, then types `continue`. Each menu step is checked on
screen; if anything is unexpected it backs out, types nothing, and notifies the owner.

On a cybersecurity block (`cyber_policy`), with `[codex_cyber]` set and `cyber_switch` live, it switches the
session to that model (e.g. Daybreak Blue) at the session's current effort and asks it to continue in plain
development terms, whether or not the agent is in a project. After the next successful turn it switches back to the
model the session had (from the status line; else `[codex_capacity]` model). A second block before a successful
turn gets no second switch: in a project the GM sees the refusals in the channel (and `cant_continue` applies),
otherwise the owner is notified. Choosing Daybreak Blue in `/model` is what turns Daybreak on, so the watcher never
types `/daybreak`: that toggle works only on GPT-6-Sol, and on GPT-6.2-Sol (with `daybreak = true` saved in the
home's config.toml) Codex refuses every turn with "Daybreak support … could not be confirmed". If Codex then asks
"Turn on Daybreak for your next request?" (Daybreak Blue with Daybreak off), the watcher answers "Enable Daybreak"
and asks it to continue. Blocked again on Daybreak Blue with Daybreak on ("Some cybersecurity requests are still
limited, even when Daybreak is on") is unrecoverable: the agent gets the same sync-for-restart hand-off as an agent
without access (below). Every Codex relaunch starts on the regular model with Daybreak off: the watcher sets
`daybreak = false`, and a default model left on the cyber model back, in the home's config.toml.

Only the agents listed in `[codex_cyber] agents` have access to that model; with no list, every Codex agent does.
An agent in a project without access (or with no `[codex_cyber]` at all) can't get past the block, so instead of
switching the watcher tells it that its context needs a reset: tell the GM it was blocked and can't recover, sync,
prepare for restart, and tell the GM when it's ready. The GM then sends `restart <agent>`. Outside a project the
owner is notified.

Each Codex home runs its own background daemon (the app server the TUI connects to), from its own copy of a Codex
package. It outlives the TUI, and `codex update` replaces only the CLI, so with the daemon's own updater off
(`app-server-daemon/settings.json`) it stays a version behind and Codex warns "A background Codex service is
running vX, older than your Codex CLI vY". With `daemon_update` live, every Codex restart checks the home with
`codex app-server daemon version` after the agent has quit, and if the daemon (running or installed) is older than
the CLI runs `codex app-server daemon update --from-cli -y` (copy this CLI's package, select it, restart the
daemon), checks again, posts the result, and relaunches. Nothing is using the daemon then, so no turn is
interrupted. A failed update is posted and the owner notified once; the relaunch goes ahead and the update is
retried at each restart. Between restarts each Codex home is checked every `daemon_check_s` (30 min), and a daemon
behind the CLI is posted once; it is not updated then, because that would restart it under a running turn.

The daemon also runs the home's MCP servers. When one fails to start (Codex shows "⚠ 1 warning · f2 to view", and
F2 shows "MCP client for `x` failed to start ... MCP startup incomplete"), restarting the daemon fixes it. With
`mcp_restart` live, each Codex home's log database (`logs_<n>.sqlite`) is read every `mcp_check_s` (1 min) for
MCP servers that failed to start since the running daemon started (`app-server-daemon/daemon.pid`). On one, the
watcher asks the agent to pause as soon as it can and to end its turn with NOW PAUSED; then it restarts the daemon
(the TUI reconnects to the same session: when it shows "Reconnecting to server…" the watcher waits, and when it gives
up the watcher presses Ctrl-R) and asks the agent to reply NOW RESUMED and resume work, checking that its Slack watch
is still up.

Daemons are restarted, here and after `daemon_update`, through the home's systemd user service
(`com.openai.codex-f1.app-server.service` for `~/.codex-f1`) when it has one, so the daemon gets the unit's working
directory and environment and stays under systemd; without one (macOS), with `codex app-server daemon restart`. A
daemon started any other way inherits its caller's directory and environment. The daemon starts the clone's MCP
servers (in the session's directory) with its own environment, so a server that needs node needs it on the unit's
`PATH`: a daemon started from an SSH shell without nvm had none, and Codex reported "handshaking with MCP server
failed: connection closed: initialize response". E.g. a drop-in
`~/.config/systemd/user/com.openai.codex-f1.app-server.service.d/rezilient.conf` setting a `PATH` that starts with
`~/.local/libexec/nvm-default` (its `node` runs nvm's default node, so it survives nvm upgrades), plus `REPO_ROOT`. No NOW PAUSED within `mcp_pause_timeout_s` (30 min): the
daemon isn't restarted and the owner is notified. No NOW RESUMED within `mcp_resume_timeout_s` (5 min): the GM is
told the agent is stuck and needs the owner to resume it by hand, and the owner is notified. A failure within
`mcp_restart_cooldown_s` (6 h) of such a restart is posted once and left to the owner.

## Usage limits

The watcher tracks each agent's plan limits without asking the agent:

- **Codex:** the weekly window comes from the rollout's `token_count` events (`rate_limits.primary`).
- **Claude:** the session (5-hour) and weekly windows come from the status line JSON (`rate_limits`). Run
  `agent-watcher install-statusline <home>` once per Claude home. It backs up `settings.json` and wraps any
  existing status line command, which still prints as before.
- **agy:** `agy usage` (a plain command, nothing typed) every `agy_usage_poll_s` (10 min): Gemini's five-hour
  (`session`) and weekly (`week`) windows, and the ones the Claude and GPT models in agy share.
- **Claude per-model weeks (Fable):** these are only on the `/usage` screen. With `usage_check` live, the
  watcher types `/usage` into an idle Claude, reads it, and closes it with Esc. It does this daily below 50%
  used, then every 6h, 2h (80%), 1h (90%) and 30m (95%). While that screen is open nothing can be typed to the
  agent, so one left open (by a failed close, a watcher stopped mid-read, or the owner) is closed after
  `usage_screen_left_s` (5 min), and at once when the watcher has something to type or is quitting the agent.
  Any other screen that covers a Claude agent's prompt box for `blocked_screen_notify_s` (10 min), with no turn
  running and no permission dialog, is saved and reported once: in the project's channel, with the end of the
  screen, and to the owner. The watcher presses nothing until the GM or owner posts `dismiss <agent>` (one Esc) or
  `restart <agent>` (Esc, then `/quit`, or Ctrl-C twice if the prompt box doesn't come back).

It posts one usage line per agent when the agent joins (and in its `online` line), and every agent's line again
about a minute after the GM joins (its `gm <itself>` post, its session joining here, another watcher's
`<gm> restarted.` / `Now watching <gm>.`, or a new GM), since a fresh GM doesn't read the backlog. The latest
readings are kept in `state.json`, so a restarted watcher posts every agent's line within a minute instead of
waiting for a status line refresh or an idle `/usage` read (windows that reset meanwhile are dropped). Then it stays quiet until a window has 25% or less left. After that it posts once at each of 25/15/10/5% left, and once when a reported
window resets.

**Pace.** Each weekly pool also gets a burn rate and a projection: a Claude agent's week, a Codex account's weekly
(homes logged into the same account, per `auth.json`, share one pool and are reported once, e.g. `codex-r/codex-r1
weekly`), and agy's Gemini week and Claude/GPT week. From the pool's readings (kept in `state.json`, 7 hours of
them) the watcher works out its burn in %/h over the last 1 h and 6 h, when it would reach zero at the 6 h rate, and
a flag against the pace that would use exactly what's left by the reset (at the start of a week, an even 1/7 a day):

- **AHEAD**: reaches zero before the reset (more than `pace_band_pct`, 15%, faster than that pace);
- **ON**: within ±15% of it;
- **BEHIND**: would leave part of the plan unused.

A pool's flag is posted only when it changes and the new flag has held for `pace_settle_s` (1 h), so a busy or
idle hour doesn't flip it back and forth; the first flag after a start is not posted. Every pool's line is posted
once a day at `pace_summary_at` (09:00 local; `""` turns it off), and `usage [agent]` in the channel (or
`agent-watcher usage` locally) replies with each agent's windows and its pools' lines, e.g.

```
codex-r/codex-r1 weekly 53% left, burn 1.2%/h (1h) · 1.2%/h (6h); zero ~Fri Dec 11 11:00 AM vs reset Sat Dec 12 9:00 PM: AHEAD
```

A burn needs at least half its span of readings (`?` until then), and the flag needs the 6 h burn.

## What it does

| Behavior (`[modes]`) | Trigger | Action |
|---|---|---|
| `approvals_block` | Claude `PermissionDenied` hook; Codex auto-review denial (guardian rollout) | Policy lists first: own-clone git (except `git push`; git in project-state always goes to the GM) and `auto_approve` → authorize now; `refuse` / `owner_only` → owner decides; everything else → posted for the GM. On approve, it submits right away (mid-turn if needed; a draft in the prompt box is set aside and restored) "You are authorized to perform … If the action still needs to be performed retry it." |
| `approvals_dialog` | Claude `PermissionRequest` (a real dialog); agy's permission prompt on screen | Same decision; presses Allow or Deny, only when the dialog is visibly on screen. After a denial (by the GM or owner, by a rule, or by Claude Code itself when an `rm` safety dialog goes unanswered for 2 minutes) it types who denied it, the reason (`deny <reason>`) and to carry on with other work, since Claude Code tells the agent to stop and wait for the user; only into an empty prompt box. An agent that is idle and has called no tool `denial_stall_s` (5 min) later is reported in the thread as stalled, not restarted. A command too long for the request is posted whole in its thread |
| `capacity` | `StopFailure` (overload, 5xx, disconnect, plan limit); Codex rollout errors; Codex capacity errors on screen | Posts it, waits (30s, backing off, or until the limit resets), switches the Codex model if `[codex_capacity]` is set, types `continue`. A Claude plan limit (session, weekly, per-model) is posted once with its reset time (from the error, else the status line); Claude continues by itself then, so `continue` is typed only if it is still idle `claude_limit_grace_s` later |
| `restart` | `restart <agent>` or `move <agent> <project>` from the GM/owner | `/stop` (Codex, background terminals) and `/quit` (Claude: "Exit and stop tasks"; a session in the background is then ended with `claude stop`, since `/quit` only detaches its terminal) → pre-launch commands → relaunch with the client's project startup prompt (above); done when the new session registers there. Skipped (and reported) while the agent's binary is quarantined after an update, since macOS would hold the relaunch on a desktop dialog: clear the flag after updates, once the signature checks out (e.g. in the job that runs `brew upgrade`) |
| `cohort_restart` | every 12h (GM-host watcher only), `restart cohort`, `cohort ready` | GM-host types the cohort sync request into the GM's terminal; on `cohort ready` every watcher restarts its agents; the GM restarts last |
| `gm_assess` | The GM's own `PermissionDenied` / `PermissionRequest` (not refused or owner-only by policy) | The second opinion rules: "Looks project-related" approves it (authorization typed, or Allow pressed) and posts the decision; anything else, or no answer, posts it as owner-only for the owner to `approve` or `deny`. It closes when the same action is asked again, or after `gm_request_expiry_s` (15 min) without a decision |
| `daemon_update` | Each Codex restart, after the quit; every `daemon_check_s` | Updates a Codex home's background daemon that is behind the CLI (`codex app-server daemon update --from-cli -y`) before the relaunch; between restarts only posts that it is behind |
| `mcp_restart` | A Codex MCP server failed to start (the home's log, every `mcp_check_s`) | Asks the agent to pause and say NOW PAUSED; restarts its daemon (systemd unit, else `codex app-server daemon restart`); asks it to say NOW RESUMED and resume work; tells the GM it is stuck if it doesn't |
| `cant_continue` | Claude session-level refusal, or repeated safety refusals with no good turn | Careful-sync request (repeated case), then exit + relaunch with a recovery prompt |
| `channel` | everything above | Posts reports and restart progress (compactions are only tracked, in `compactions.jsonl`) |

Every keystroke behavior starts in `dry` mode ("would do X" in `audit.log` in `state_dir`). Switch them to
`live` one at a time. `channel = "live"` with keystrokes `dry` lets the GM see reports without anything being
typed; acknowledgements say "dry mode: nothing typed".

## Authority

A watcher accepts commands and decisions from its owner (`owner_slack_id`), the humans that owner listed in
`authorized_humans`, and each project's current GM (the latest `gm <agent>` post in its channel, else project-state `<project>/gm.json`). A GM can only
command agents in its own project; the owner and authorized humans can command any of this watcher's agents.
Thread replies count only under the watcher's own posts. Refused and owner-only items need the owner.

## Setup

1. **Install.** `python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'` (Python 3.11 or later).
   - **macOS:** agents can run in tmux or iTerm2.
   - **Linux:** agents must run in tmux, which is the only terminal backend there. Debian and Ubuntu need
     `sudo apt install tmux python3-venv`. Tested on Debian 12. Processes are read from `/proc`.
2. **Configure.** Copy `watcher.toml.example` to `watcher.toml` and fill in the owner's Slack id and authorized
   humans. `agents.toml` (overrides) is optional.
3. **Slack.** One Slack app per machine with Socket Mode on. Bot scopes: `channels:history`,
   `groups:history`, `channels:read`, `groups:read`, `users:read`, `chat:write`, `groups:write`. Events:
   `message.channels`, `message.groups`, `member_joined_channel`. Tokens come from `[slack] env_file`
   (`SLACK_MCP_XOXB_TOKEN`, `SLACK_MCP_XAPP_TOKEN`) or the `AGENT_WATCHER_SLACK_*` variables; a user token
   in the env file is never used. Don't run a slack-mcp-server listener on the same app. Each project's GM
   creates `#<project>__agent-watcher` and invites the watcher bot. Also subscribe to `member_left_channel`
   and `group_left` so the watcher notices when it's removed.
4. **Terminal.** Run the daemon in its own tmux window or (on macOS) iTerm2 tab: `.venv/bin/agent-watcher run`.
   - **tmux:** nothing to set up. The watcher reads panes with `capture-pane` and types through a paste buffer.
     It holds off while you're typing in an agent's pane (a client showing the pane reports new key activity)
     or scrolling it (copy mode), and never types into a pane in copy mode.
   - **iTerm2:** enable the Python API (Settings → General → Magic) and choose "Always allow" when iTerm2 asks.
     The watcher connects only while iTerm2 is running, and never launches it.
5. **Claude hooks.** Add the bridge next to the existing slack-mcp-server hooks in each agent's
   `settings.json`, under `PermissionDenied`, `PermissionRequest`, `StopFailure`, `Stop`, `UserPromptSubmit`,
   `Notification`, `SessionStart`, `SessionEnd`:
   ```json
   {"hooks": [{"type": "command", "command": "<repo>/.venv/bin/agent-watcher hook --kind claude", "timeout": 5}]}
   ```
   It exits 0 at once, prints nothing and decides nothing. Codex needs no hooks: its errors, denials,
   context size and compactions come from its rollout files.

   **agy hooks.** `agent-watcher install-agy-hooks` adds an `agent-watcher` group to `~/.gemini/config/hooks.json`
   (backed up first; slack-agent-chat's group is kept): `SessionStart` (its conversation id) and `Stop` (the turn
   ended: idle, or an error to retry). agy has no prompt-submit or permission hooks; a turn's start, context size and
   compactions (`CHECKPOINT` steps) come from the conversation's
   `antigravity-cli/brain/<id>/.system_generated/logs/transcript.jsonl`. A relaunch passes the join prompt with
   `-i` (`start-gemini-b -i 'join project …'`, the start script slack-mcp-server writes for the bot). `SessionStart` fires with a conversation's first prompt, not at launch.

   **agy's terminal.** Its prompt box is `> <text>` between two rules with the footer (`? for shortcuts …
   accept-edits · Gemini 4 Neon · high`) below; a turn in progress shows a braille spinner line above it. A restart
   presses Esc if a turn is running, then types `/quit` (agy stops its background tasks itself). agy has no permission
   hook, so its permission prompt ("Requesting permission for: … Run this command?") is read from the screen every
   `screen_poll_s`; the action is the matching tool call in the transcript (the prompt wraps the command at any
   character, so its own text is never used), and Allow / Deny press `1` / `4` ("No, cancel": the agent is told it
   was declined). With `toolPermission = "always-proceed"` agy asks only for ask rules and edits outside its
   workspace. Not done: capacity errors on screen (the `Stop` hook's error covers turns that end on one).
6. **Notifications.** Owner notifications use macOS notifications, or `notify-send` on a Linux desktop
   (`libnotify-bin`), and always go to `watcher.log`. On a machine with no desktop, set `[notify] command` in
   `watcher.toml` or anything sent only there is seen only in the log.
7. **Local control.** `agent-watcher status`, `restart <agent>|cohort:<project>`, `usage <agent>` (read `/usage` once idle),
   `usage` (every pool's pace), `pause [agent]`,
   `resume [agent]`. Each finds the daemon through `--config` (default: `$AGENT_WATCHER_CONFIG`, else
   `./watcher.toml`, else the checkout's `watcher.toml`): its `state_dir` holds the socket. Hooks and the status
   line find it the same way. `AGENT_WATCHER_SOCK` overrides it.

## Before going live

- [ ] `agent-watcher status` lists each project with its agents, every agent `bound: true`, and the hello line
      appears in each channel.
- [ ] A watcher-typed `continue` submits in both Claude and Codex.
- [ ] A watcher-typed AUTH line clears a Claude classifier block and a Codex auto-review denial.
- [ ] `[keys.*]` Allow/Deny keys and `dialog_regex` match the real dialogs.
- [ ] `CLAUDE_CODE_RETRY_WATCHDOG=1` is in the Claude launch commands.
- [ ] A day in dry mode, reviewing `audit.log` and the channel.

## Layout

```
src/agent_watcher/
  cli.py         run / hook / local control
  daemon.py      wires hooks socket, session logs, channel, terminals to the supervisor
  discovery.py   running agents → home, tab, clone, session, registration; relaunch commands
  supervisor.py  managed agents; approvals; restarts and moves; per-project cohorts; reports
  channel.py     the per-project Slack channels: discovery by name, posting, inviting, incoming messages
  commands.py    the fixed command grammar
  policy.py      auto_approve / refuse / owner_only lists and git containment
  actuator.py    the only path to keystrokes; template ids only; audit log; dry/live
  claude_sessions.py  finds and ends Claude Code's background sessions
  templates.py   the closed set of typed strings
  detect.py      hook payload / rollout / transcript / error-text classification
  tails.py       Codex rollouts (main + auto-review threads) and Claude transcripts
  terminals.py   routes each agent to its terminal backend
  tmux.py        tmux adapter (binding, screen, job name, typing, owner activity)
  iterm.py       iTerm2 adapter, macOS only (binding, screen, job name, keystroke monitor)
docs/GM.md       the GM's guide to the channel and commands
```

Tests: `.venv/bin/pytest`.
