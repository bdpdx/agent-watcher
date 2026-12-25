"""The closed set of strings agent-watcher may type into a terminal.

Nothing typed into an agent's terminal comes from the judge LLM. Every keystroke is one of
these templates; the only interpolated values are the project name (from config), action
descriptions built by `describe_action` from the hook payload of the blocked action itself,
and two short texts from the owner's or GM's own channel commands, cleaned and capped: the
task of a `grant` and the reason of a `deny`.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from enum import Enum


class T(str, Enum):
    AUTH = "AUTH"
    GRANT = "GRANT"
    CONTINUE = "CONTINUE"
    DENIED = "DENIED"
    SYNC_COHORT = "SYNC_COHORT"
    SYNC_CAREFUL = "SYNC_CAREFUL"
    EXIT = "EXIT"
    QUIT = "QUIT"
    STOP_BACKGROUND = "STOP_BACKGROUND"
    MODEL_MENU = "MODEL_MENU"
    CONTINUE_CYBER = "CONTINUE_CYBER"
    CYBER_RESET = "CYBER_RESET"
    USAGE_SCREEN = "USAGE_SCREEN"
    MCP_PAUSE = "MCP_PAUSE"
    MCP_RESUME = "MCP_RESUME"


TEXT: dict[T, str] = {
    T.AUTH: "You are authorized to perform {actions}. If the action still needs to be performed retry it.",
    T.GRANT: ("{actions} This covers only that task. Check it still applies before acting, and ask the GM if "
              "anything about it is unclear."),
    T.CONTINUE: "continue",
    T.DENIED: (  # Claude: a denial in the dialog tells it to stop and wait for the user; see denial_text
        "[agent-watcher] {what} Reason: {reason}. Don't run that command or a variant of it again. Carry on with your "
        "other work. If you need that step, ask {ask} in Slack."
    ),
    T.SYNC_COHORT: "Tell the cohort to finish work in progress, then sync, cleanup, and prepare for restart.",
    T.SYNC_CAREFUL: (
        "Your session hit a safety block and needs a restart. Sync and cleanup, prepare for restart, "
        "and be careful with the wording in your handoff."
    ),
    T.EXIT: "/exit",
    T.QUIT: "/quit",
    T.STOP_BACKGROUND: "/stop",  # Codex: stop its background terminals before quitting
    T.MODEL_MENU: "/model",  # Codex; the menus are then navigated with arrows, Enter and Esc
    T.CONTINUE_CYBER: (
        "Your last turn was stopped by the cybersecurity filter. Continue your work, and describe it in plain "
        "development terms."
    ),
    T.CYBER_RESET: (  # a Codex agent without access to the [codex_cyber] model
        "Your last turn was blocked by a cybersecurity warning, and this session can't recover from it: its "
        "context needs to be reset. Tell the GM now that you were blocked, with the task in one plain sentence "
        "in product terms and the request or command that was stopped. Then immediately sync, cleanup, and "
        "prepare for restart, and tell the GM when you are ready to be restarted. The GM will then have "
        "agent-watcher restart you. Don't retry the blocked request in this session."
    ),
    T.USAGE_SCREEN: "/usage",  # Claude; read, then closed with Esc
    T.MCP_PAUSE: (  # Codex: an MCP server failed to start; its background server is restarted once it has paused
        "agent-watcher needs to restart your background Codex server: an MCP server failed to start. Pause as soon "
        "as possible: stop at the next safe point, let running subagents and commands finish or stop them, and "
        "start nothing new. Then end your turn with a message that says NOW PAUSED."
    ),
    T.MCP_RESUME: (
        "Your background Codex server was restarted. Reply NOW RESUMED first, then resume work. Check that your "
        "Slack watch and anything else you had running are still up, and restart them if they aren't."
    ),
}

# Prompts passed on the agent's command line at launch.
START_PROMPT = "join project {project}"
CODEX_START_PROMPT = (
    "Your startup assignment is to join project {project} now. Follow the workspace's project startup "
    "procedure. Identify yourself with `slack-mcp-server chat whoami`, join the project and register this "
    "session before asking for further work. Continue from your assigned handoff, and report any actual "
    "startup blocker."
)
RECOVERY_PROMPT = (
    "Your previous session was closed after a safety block. Read your HANDOFF.md and check your clone's "
    "git state; the handoff may be stale. Follow \"Describing Work Plainly\" in the workspace AGENTS.md: "
    "describe the work in plain product terms, without internal jargon. Tell the GM "
    "you were restarted after a cyber block and may be out of sync, and follow its direction. Then "
    "join project {project}."
)

MAX_ACTION_CHARS = 600
MAX_ACTIONS_CHARS = 900
_CTRL = re.compile(r"[\x00-\x1f\x7f]+")
_PROJECT_OK = re.compile(r"^[A-Za-z0-9._-]+$")


def clean(s: str, limit: int = MAX_ACTION_CHARS) -> str:
    """Collapse control chars/newlines, neutralize backticks, cap length."""
    s = _CTRL.sub(" ", s).replace("`", "'")
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


# `slack-mcp-server chat ack CHANNEL TS` marks a Slack message read. Agents prefix most commands with it; it is
# harmless, and showing it pushes the part that needs a decision past the length cap.
_ACK_STEP = re.compile(r"(?:^|(?<=;)|(?<=&&))\s*\S*slack-mcp-server chat ack \S+ \S+(?:\s*[12]?>\s*/dev/null|\s*2>&1)*"
                       r"\s*(?:;|&&)")


_CONTINUES = re.compile(r"(\\|&&|\|\||\||\{|\(|\bdo|\bthen|\belse)$")


def one_line(cmd: str) -> str:
    """A multi-line script on one line, its line breaks shown as `; ` (a space where a line continues), so two
    commands on separate lines don't read as one command with extra arguments."""
    out, prev = "", ""
    for ln in (x.strip() for x in cmd.splitlines()):
        if not ln:
            continue
        if out:
            out += " " if _CONTINUES.search(prev) else "; "
        out += ln[:-1].rstrip() if ln.endswith("\\") else ln
        prev = ln
    return out


def without_acks(cmd: str) -> str:
    """The command minus its `chat ack` steps, unless that is all it does."""
    rest = _ACK_STEP.sub("", cmd).strip()
    return rest or cmd


def command_of(tool_input: dict) -> str | None:
    cmd = tool_input.get("command") or tool_input.get("cmd")
    if isinstance(cmd, list):
        # Codex wraps scripts as ["/bin/bash", "-lc", "<script>"]; the script is the action.
        if len(cmd) == 3 and str(cmd[1]) in ("-c", "-lc") and str(cmd[0]).rsplit("/", 1)[-1] in ("bash", "zsh", "sh"):
            return str(cmd[2])
        return shlex.join(str(c) for c in cmd)
    if isinstance(cmd, str):
        return cmd
    return None


def describe_action(tool_name: str, tool_input: dict, limit: int = MAX_ACTION_CHARS) -> str:
    """A short, specific description of the action, naming its risky details.

    Auto reviewers only honor an authorization that names the action and its
    specifics, so commands are quoted verbatim (cleaned, capped).
    """
    cmd = command_of(tool_input)
    if cmd:
        return f"the command `{clean(without_acks(one_line(cmd)), limit)}`"
    for key in ("file_path", "path", "notebook_path"):
        if isinstance(tool_input.get(key), str):
            return f"the {clean(tool_name, 60)} on `{clean(tool_input[key], limit)}`"
    if tool_name == "write_stdin" and isinstance(tool_input.get("chars"), str):  # Codex: input to a running command
        where = f" (session {tool_input['session_id']})" if tool_input.get("session_id") is not None else ""
        return f"typing `{clean(tool_input['chars'], limit)}` into its running terminal command{where}"
    if isinstance(tool_input.get("url"), str):
        return f"the {clean(tool_name, 60)} of `{clean(tool_input['url'], limit)}`"
    args = tool_input.get("arguments", tool_input)
    name = tool_input.get("tool_name") or tool_name
    return f"the {clean(str(name), 80)} call with `{clean(json.dumps(args, sort_keys=True), limit)}`"


def whole_action(tool_name: str, tool_input: dict) -> str:
    """The action for the second opinion, which can approve it: never cut, and a command exactly as it would run
    (its line breaks, backticks and `chat ack` steps included)."""
    cmd = command_of(tool_input)
    return f"the command:\n{cmd}" if cmd else describe_action(tool_name, tool_input, sys.maxsize)


MAX_REASON_CHARS = 300


def denial_text(request: str, how: str, who: str = "", reason: str = "") -> str:
    """What a Claude agent is told after its request ended without approval. how: "owner" or "other" (`who` denied
    it), "rule" (`who` is the watcher's rule) or "timeout" (Claude Code denied it, unanswered). Only an owner's denial
    may be put to the owner; the quoted reason can't be mistaken for the watcher's own words."""
    not_owner = "This was not the owner, and the owner has not told you to stop."
    who = clean(who, 80)
    what, ask = {
        "owner": (f"The owner denied request {request}. That covers only this request; it isn't a stop to your other "
                  "work.", "the owner"),
        "other": (f"{who} denied request {request}. {not_owner}", who),
        "rule": (f"A watcher rule ({who}) refused request {request}. {not_owner}", "the owner"),
        "timeout": (f"Nobody answered request {request} in time, so Claude Code denied it by itself. {not_owner}",
                    "the GM"),
    }[how]
    reason = clean(reason, MAX_REASON_CHARS).lstrip("-–—:,. ").rstrip(". ").replace('"', "'")
    return TEXT[T.DENIED].format(what=what, reason=f'"{reason}"' if reason else "none given", ask=ask)


def full_command(tool_name: str, tool_input: dict) -> str | None:
    """The whole command, line breaks and all, when describe_action has to cut it short; else None."""
    cmd = command_of(tool_input)
    if cmd is None or len(clean(without_acks(one_line(cmd)), len(cmd) * 3 + 10)) <= MAX_ACTION_CHARS:
        return None
    return cmd


def in_parts(text: str, size: int = 3000) -> list[str]:
    """`text` split into parts of at most `size`, at line breaks where there is one in a part's second half."""
    parts = []
    while len(text) > size:
        cut = text.rfind("\n", size // 2, size) + 1 or size
        parts.append(text[:cut])
        text = text[cut:]
    return parts + [text]


def slack_code(text: str) -> str:
    """`text` as a Slack code block that shows it as is: nothing in it can end the block or mention anyone."""
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("```", "`\u200b`\u200b`")
    return f"```\n{text}\n```"


def render(t: T, actions: list[str] | None = None) -> str:
    if t in (T.AUTH, T.GRANT):
        if not actions:
            raise ValueError(f"{t.value} needs at least one action")
        joined = "; ".join(actions)
        if len(joined) > MAX_ACTIONS_CHARS:
            joined = joined[: MAX_ACTIONS_CHARS - 1] + "…"
        return TEXT[t].format(actions=joined)
    if t is T.DENIED:
        raise ValueError("DENIED is built by denial_text")
    if actions:
        raise ValueError(f"{t.value} takes no parameters")
    return TEXT[t]


def launch_command(launch: str, project: str, recovery: bool = False, *, kind: str | None = None) -> str:
    if not _PROJECT_OK.match(project):
        raise ValueError(f"unsafe project name {project!r}")
    template = RECOVERY_PROMPT if recovery else CODEX_START_PROMPT if kind == "codex" else START_PROMPT
    prompt = template.format(project=project)
    return launch.format(prompt=shlex.quote(prompt))
