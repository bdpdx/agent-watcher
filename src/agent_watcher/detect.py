"""Pure functions that turn raw signals (hook payloads, rollout lines, text) into events.

Everything here is deterministic and unit-tested against real payload shapes.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .events import E, Event
from .usage import codex_rate_limits

# Claude: "API Error: <model>'s safeguards flagged this session" / "...can't help with this. Start a new session"
SESSION_REFUSAL = re.compile(r"flagged this session|start a new session to continue", re.I)
SAFETY = re.compile(r"safeguards flagged|flagged this message|usage polic|cyber(security)? (review|safeguard|policy)|"
                    r"blocked by (the )?(cyber|safety)", re.I)
CAPACITY = re.compile(
    r"overloaded|at capacity|\b529\b|high load|\b50[0234]\b|internal server error|server[_ ]error|"
    r"connection (lost|dropped|error|reset)|ECONNRESET|unable to connect|stream disconnected|"
    r"went to sleep mid-response|no (usable|safety) verdict|auto mode is unavailable|timed? ?out|"
    r"\bUNAVAILABLE\b|service unavailable|DEADLINE_EXCEEDED",  # Gemini (agy): gRPC status names
    re.I,
)
RATE_LIMIT = re.compile(r"hit your .*limit|rate.?limit|usage limit|\b429\b|RESOURCE_EXHAUSTED|quota exceeded",
                        re.I)
# "resets 3:45pm", "resets 4am (America/Los_Angeles)", "resets Oct 30 at 4am", "resets Oct 30, 4am"
RESET_AT = re.compile(r"(?:resets|try again at|reset at|available again at)\s+(?:([a-z]{3})[a-z]*\.? (\d{1,2}),?(?: at)?\s+)?"
                      r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m(?:\s*\(([\w/+-]+)\))?", re.I)
LIMIT_NAME = re.compile(r"hit your (\w+) limit", re.I)  # "session", "weekly", or a model's weekly limit ("Fable")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")

CLAUDE_ERROR_CAPACITY = {"overloaded", "server_error", "unknown"}
CODEX_ERROR_CAPACITY = {"server_overloaded", "internal_server_error", "response_stream_disconnected",
                        "response_stream_connection_failed", "http_connection_failed", "other"}
# A turn's fatal error is recorded in its task_complete. "other" there covers non-capacity errors too, so its text
# decides.
CODEX_TURN_ERROR_CAPACITY = CODEX_ERROR_CAPACITY - {"other"}
CODEX_SAFETY_TYPES = {"cyber_policy", "bio_policy", "misalignment_policy_violation"}


def iso_ts(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return None


def reset_time(text: str, now: dt.datetime | None = None) -> float | None:
    """Epoch seconds of the next "resets 3:45pm" (or "resets Oct 30 at 4am"), in the time zone it names, else local
    time; None if there is none."""
    m = RESET_AT.search(text)
    if not m or (m.group(1) and m.group(1).lower() not in _MONTHS):
        return None
    now = now or dt.datetime.now().astimezone()
    if m.group(6):
        try:
            now = now.astimezone(ZoneInfo(m.group(6)))
        except (ZoneInfoNotFoundError, ValueError):
            pass
    hour = int(m.group(3)) % 12 + (12 if m.group(5).lower() == "p" else 0)
    try:
        at = now.replace(hour=hour, minute=int(m.group(4) or 0), second=0, microsecond=0)
        if m.group(1):
            at = at.replace(month=_MONTHS.index(m.group(1).lower()) + 1, day=int(m.group(2)))
            if at < now - dt.timedelta(days=1):
                at = at.replace(year=at.year + 1)
            return at.timestamp()
    except ValueError:
        return None
    if at <= now:
        at += dt.timedelta(days=1)
    return at.timestamp()


def limit_name(text: str) -> str | None:
    m = LIMIT_NAME.search(text)
    return m.group(1).lower() if m else None


def classify_error_text(text: str, error_type: str | None, agent: str | None, source: str,
                        capacity_types: set[str] = CLAUDE_ERROR_CAPACITY) -> Event | None:
    """Map an error that ended a turn to an event, most specific first."""
    if SESSION_REFUSAL.search(text):
        return Event(E.SESSION_REFUSAL, agent, {"text": text}, source=source)
    if SAFETY.search(text) or error_type in ("refusal", "safety") or error_type in CODEX_SAFETY_TYPES:
        return Event(E.SAFETY_FLAG, agent, {"text": text}, source=source)
    if error_type == "rate_limit" or error_type == "usage_limit_exceeded" or RATE_LIMIT.search(text):
        return Event(E.RATE_LIMIT, agent, {"text": text, "resume_at": reset_time(text), "limit": limit_name(text)},
                     source=source)
    if (error_type in capacity_types) or CAPACITY.search(text):
        return Event(E.CAPACITY, agent, {"text": text, "error": error_type}, source=source)
    return None


def from_hook(event_name: str, payload: dict[str, Any], agent: str | None, kind: str) -> list[Event]:
    """Events from a Claude Code, Codex or agy hook payload."""
    if kind == "agy":
        return from_agy_hook(event_name, payload, agent)
    src = f"hook:{event_name}"
    match event_name:
        case "Stop":
            text = payload.get("last_assistant_message") or ""
            if isinstance(text, str) and SESSION_REFUSAL.search(text):
                return [Event(E.SESSION_REFUSAL, agent, {"text": text}, source=src)]
            return [Event(E.IDLE, agent, {"text": text if isinstance(text, str) else ""}, source=src)]
        case "StopFailure":
            text = " ".join(str(payload.get(k) or "") for k in ("error_details", "last_assistant_message"))
            ev = classify_error_text(text, payload.get("error"), agent, src)
            return [ev] if ev else [Event(E.IDLE, agent, {"text": text}, source=src)]
        case "UserPromptSubmit":
            return [Event(E.WORKING, agent, source=src)]
        case "PermissionDenied":
            return [Event(E.BLOCKED, agent, {
                "tool_name": payload.get("tool_name", ""),
                "tool_input": payload.get("tool_input") or {},
                "reason": payload.get("reason", ""),
                "cwd": payload.get("cwd", ""),
                "reviewer": "claude_auto_mode",
            }, source=src)]
        case "PermissionRequest":
            if kind != "claude":
                return []  # Codex: auto_review handles requests; denials come from rollouts
            return [Event(E.DIALOG, agent, {
                "tool_name": payload.get("tool_name", ""),
                "tool_input": payload.get("tool_input") or {},
                "cwd": payload.get("cwd", ""),
            }, source=src)]
        case "Notification":
            if payload.get("notification_type") == "idle_prompt":
                return [Event(E.IDLE, agent, source=src)]
            return []
        case "SessionStart":
            return [Event(E.SESSION_START, agent, {"source": payload.get("source", "")}, source=src)]
        case "SessionEnd":
            return [Event(E.SESSION_END, agent, {"reason": payload.get("reason", "")}, source=src)]
    return []


def agy_subagent(payload: dict[str, Any]) -> bool:
    """An agy hook from a subagent's conversation, not the agent's own."""
    root, conv = payload.get("rootConversationId"), payload.get("conversationId")
    return bool(root) and root != conv


# agy's Stop terminationReason values that end a turn normally (NO_TOOL_CALL: the model answered without a tool call)
AGY_STOP_ERRORS = {"ERROR", "MAX_TOKEN_BUDGET_EXCEEDED"}


def from_agy_hook(event_name: str, payload: dict[str, Any], agent: str | None) -> list[Event]:
    """Events from an agy hook payload (camelCase fields; ~/.gemini/config/hooks.json). agy has no prompt-submit or
    permission hooks: a turn's start comes from its transcript."""
    if agy_subagent(payload):
        return []
    src = f"hook:{event_name}"
    match event_name:
        case "SessionStart":
            return [Event(E.SESSION_START, agent, {"source": "startup"}, source=src)]
        case "Stop":
            reason = payload.get("terminationReason") or ""
            err = payload.get("error") or ""
            data = {"text": err, "reason": reason, "fully_idle": payload.get("fullyIdle")}
            if reason == "USER_CANCELED":
                return [Event(E.IDLE, agent, {**data, "aborted": "user_canceled"}, source=src)]
            if err or reason in AGY_STOP_ERRORS:
                ev = classify_error_text(f"{err} {reason}".strip(), None, agent, src)
                if ev:
                    return [ev]
            return [Event(E.IDLE, agent, data, source=src)]
    return []


def agy_step_ts(obj: dict[str, Any]) -> float | None:
    return iso_ts(obj.get("created_at"))


def agy_compaction(obj: dict[str, Any]) -> dict[str, Any] | None:
    """A CHECKPOINT step: agy summarized the conversation's earlier steps (a compaction)."""
    if obj.get("type") != "CHECKPOINT":
        return None
    return {"pre": None, "post": None, "trigger": obj.get("source")}


def agy_context_tokens(obj: dict[str, Any]) -> int | None:
    """Context size after a model call: its uncached plus cached input tokens."""
    if obj.get("type") != "PLANNER_RESPONSE":
        return None
    total = 0
    for k in ("input_tokens", "cache_read_tokens"):
        try:
            total += int(obj.get(k) or 0)
        except (TypeError, ValueError):
            pass
    return total or None


# Steps that start (or join) a turn: the owner's prompt, or a system message such as a Slack notice
_AGY_TURN_START = {"USER_INPUT", "SYSTEM_MESSAGE"}


def from_agy_step(line: str, agent: str | None, window: int) -> list[Event]:
    """Events from a line of an agy transcript.jsonl, timed by the step's created_at. A turn's end and its errors
    come from the Stop hook."""
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return []
    if not isinstance(obj, dict):
        return []
    out: list[Event] = []
    if (c := agy_compaction(obj)) is not None:
        out = [Event(E.COMPACTION, agent, c, source="transcript")]
    elif (t := agy_context_tokens(obj)) is not None:
        out = [Event(E.CONTEXT, agent, {"tokens": t, "window": window}, source="transcript")]
    elif obj.get("type") in _AGY_TURN_START:
        out = [Event(E.WORKING, agent, source="transcript")]
    if (ts := agy_step_ts(obj)) is not None:
        for ev in out:
            ev.ts = ts
    return out


def rollout_meta(first_line: str) -> dict[str, Any]:
    try:
        obj = json.loads(first_line)
    except json.JSONDecodeError:
        return {}
    return obj.get("payload", {}) if obj.get("type") == "session_meta" else {}


def codex_compaction(obj: dict[str, Any]) -> dict[str, Any] | None:
    """{count, pre} from a rollout `compacted` line; window_number counts compactions in the thread."""
    if obj.get("type") != "compacted":
        return None
    p = obj.get("payload", {})
    usage = (p.get("latest_token_usage_record") or {}).get("usage") or {}
    return {"count": p.get("window_number"), "pre": usage.get("input_tokens"), "post": None}


def codex_context(obj: dict[str, Any]) -> dict[str, Any] | None:
    p = obj.get("payload", {})
    if obj.get("type") != "event_msg" or p.get("type") != "token_count" or not p.get("info"):
        return None
    info = p["info"]
    tokens = (info.get("last_token_usage") or {}).get("input_tokens")
    if not tokens or not info.get("model_context_window"):
        return None
    return {"tokens": tokens, "window": info["model_context_window"]}


def codex_agent_text(obj: dict[str, Any]) -> dict[str, Any] | None:
    """{"text", "phase"} of a message the agent wrote: its commentary during a turn, or the turn's final answer."""
    p = obj.get("payload") or {}
    if obj.get("type") != "response_item" or p.get("type") != "message" or p.get("role") != "assistant":
        return None
    text = "\n".join(c.get("text") or "" for c in p.get("content") or []
                     if isinstance(c, dict) and c.get("type") == "output_text")
    return {"text": text, "phase": p.get("phase") or ""} if text else None


def from_codex_main_line(line: str, agent: str | None) -> list[Event]:
    """Events from a line of a Codex main-thread rollout, timed by the line's own timestamp.

    The rollout is read every couple of seconds, so read time would put a turn's start after a capacity error
    seen on screen in the meantime.
    """
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return []
    events = _codex_main_events(obj, agent)
    if (ts := iso_ts(obj.get("timestamp"))) is not None:
        for ev in events:
            ev.ts = ts
    return events


def _codex_main_events(obj: dict[str, Any], agent: str | None) -> list[Event]:
    if (c := codex_compaction(obj)) is not None:
        return [Event(E.COMPACTION, agent, c, source="rollout")]
    if (c := codex_context(obj)) is not None:
        out = [Event(E.CONTEXT, agent, c, source="rollout")]
        if (w := codex_rate_limits(obj)) is not None:
            out.append(Event(E.USAGE, agent, {"windows": w}, source="rollout"))
        return out
    if (w := codex_rate_limits(obj)) is not None:
        return [Event(E.USAGE, agent, {"windows": w}, source="rollout")]
    if (said := codex_agent_text(obj)) is not None:
        return [Event(E.AGENT_TEXT, agent, said, source="rollout")]
    if obj.get("type") != "event_msg":
        return []
    p = obj.get("payload", {})
    src = "rollout"
    match p.get("type"):
        case "task_started":
            return [Event(E.WORKING, agent, source=src)]
        case "task_complete":
            err = p.get("error")
            if isinstance(err, dict) and err:
                info = err.get("codex_error_info")
                ev = classify_error_text(err.get("message") or "", info, agent, src, CODEX_TURN_ERROR_CAPACITY)
                if ev:
                    ev.data["error"] = info
                    return [ev]
                return [Event(E.IDLE, agent, {"text": err.get("message") or "", "error": info}, source=src)]
            return [Event(E.IDLE, agent, {"text": p.get("last_agent_message") or ""}, source=src)]
        case "turn_aborted":
            return [Event(E.IDLE, agent, {"aborted": p.get("reason", "")}, source=src)]
        case "error" | "stream_error":
            info = p.get("codex_error_info")
            if isinstance(info, dict):
                info = next(iter(info), None)
            ev = classify_error_text(p.get("message", ""), info, agent, src, CODEX_ERROR_CAPACITY)
            return [ev] if ev else []
    return []


class GuardianReview:
    """Incrementally parses a Codex auto-review (guardian) rollout.

    The reviewer receives "Planned action JSON:" followed by the action, and
    answers with {"outcome": "allow"|"deny", "rationale": ...}.
    """

    def __init__(self, parent_thread_id: str | None):
        self.parent_thread_id = parent_thread_id
        self._planned: dict[str, Any] | None = None

    def feed(self, line: str, agent: str | None) -> list[Event]:
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            return []
        p = obj.get("payload", {})
        if obj.get("type") != "response_item" or p.get("type") != "message":
            return []
        content = p.get("content") or []
        if p.get("role") == "user":
            for i, c in enumerate(content):
                if c.get("text", "").strip().startswith("Planned action JSON") and i + 1 < len(content):
                    try:
                        self._planned = json.loads(content[i + 1].get("text", ""))
                    except json.JSONDecodeError:
                        self._planned = {"raw": content[i + 1].get("text", "")}
            return []
        if p.get("role") != "assistant":
            return []
        text = "".join(c.get("text", "") for c in content)
        try:
            verdict = json.loads(text)
        except json.JSONDecodeError:
            return []
        if not isinstance(verdict, dict) or verdict.get("outcome") != "deny" or self._planned is None:
            return []
        planned, self._planned = self._planned, None
        tool_name, tool_input = codex_planned_action(planned)
        return [Event(E.BLOCKED, agent, {
            "tool_name": tool_name,
            "tool_input": tool_input,
            "reason": verdict.get("rationale", ""),
            "cwd": planned.get("cwd", "") if isinstance(planned, dict) else "",
            "reviewer": "codex_auto_review",
        }, source="guardian")]


def codex_planned_action(planned: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Normalize a guardian planned action to (tool_name, tool_input) like Claude's hooks."""
    if not isinstance(planned, dict):
        return "unknown", {"raw": str(planned)}
    tool = planned.get("tool", "")
    if "command" in planned or tool in ("shell", "exec_command", "local_shell", "unified_exec"):
        return "Bash", {"command": planned.get("command") or planned.get("cmd") or planned.get("arguments", {}).get("command"),
                        "cwd": planned.get("cwd")}
    if tool == "mcp_tool_call":
        name = f"mcp__{planned.get('server', '')}__{planned.get('tool_name', '')}"
        return name, {"tool_name": name, "arguments": planned.get("arguments", {})}
    if tool in ("apply_patch", "write_file"):
        return "Edit", {k: v for k, v in planned.items() if k != "tool"}
    return tool or "unknown", {k: v for k, v in planned.items() if k != "tool"}


def claude_compaction(obj: dict[str, Any]) -> dict[str, Any] | None:
    if obj.get("type") != "system" or obj.get("subtype") != "compact_boundary" or obj.get("isSidechain"):
        return None
    meta = obj.get("compactMetadata") or {}
    return {"pre": meta.get("preTokens"), "post": meta.get("postTokens"), "trigger": meta.get("trigger")}


def claude_tool_calls(obj: dict[str, Any]) -> dict[str, tuple[str, dict]]:
    """The tool calls in a Claude transcript line: {tool_use id: (name, input)}."""
    if obj.get("type") != "assistant" or obj.get("isSidechain"):
        return {}
    content = (obj.get("message") or {}).get("content")
    return {b.get("id", ""): (b.get("name", ""), b.get("input") or {})
            for b in (content if isinstance(content, list) else []) if isinstance(b, dict) and b.get("type") == "tool_use"}


def claude_auto_denial(obj: dict[str, Any]) -> str | None:
    """The tool_use id of a call Claude Code's own safety check denied: about 2 minutes after its dialog went
    unanswered, or at once with no dialog. A denial in the dialog has toolDenialKind "user-rejected", and one by a
    hook reasonType "hook" (2.1.358)."""
    if obj.get("type") != "user" or obj.get("isSidechain") or not obj.get("toolDenialKind") \
            or (obj.get("permissionDecision") or {}).get("reasonType") != "safetyCheck":
        return None
    content = (obj.get("message") or {}).get("content")
    return next((b.get("tool_use_id", "") for b in (content if isinstance(content, list) else [])
                 if isinstance(b, dict) and b.get("type") == "tool_result"), None)


def claude_context_tokens(obj: dict[str, Any]) -> int | None:
    """Context size after a main-thread assistant message: all input tokens of that request."""
    if obj.get("type") != "assistant" or obj.get("isSidechain") or obj.get("isApiErrorMessage"):
        return None
    u = (obj.get("message") or {}).get("usage") or {}
    total = sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    return total or None


# ---- Codex TUI screen -----------------------------------------------------------------------------
# Codex (0.163, `--remote`) shows a capacity error in the TUI but doesn't write it to the rollout, so the
# screen is read. Its messages: "Selected model is at capacity. Please try a different model.",
# "Server overloaded; retry later."

# The message must start the line (after a marker such as "■" or "└"): the agent's own replies ("• ...") may
# quote it.
CODEX_SCREEN_CAPACITY = re.compile(
    r"^[^\w•]*(?:error:?\s*)?(?:selected model is at capacity|(?:the )?model (?:is )?at capacity|server overloaded"
    r"|flex capacity unavailable)"
    r"|^\s*[■⚠✗]\s*.*(?:at capacity|overloaded|try again later)", re.I)
CODEX_WORKING = re.compile(r"esc to interrupt", re.I)
# After its background server restarts, the TUI shows this until it has reconnected; Enter does nothing until then
CODEX_RECONNECTING = re.compile(r"Reconnecting to server", re.I)
# ... and this when it gave up ("■ Automatic reconnect timed out while loading session settings."); Ctrl-R retries
CODEX_RECONNECT_FAILED = re.compile(r"reconnect timed out", re.I)
# Notices Codex prints after a turn has ended, which can land below its error: a background agent finishing, a
# /model change, and the background-terminal count above the composer
_CODEX_NOTICE = re.compile(r"^(?:• Completed `|• Model changed to |\d+ background terminals? running\b)")
_MENU_ITEM = re.compile(r"^\s*(›)?\s*(\d+)\.\s*(.+?)(?:\s+\(|\s{2,}|$)")
# Codex drops the number of a selected item from 10 on ("›     GPT-5.6-Luna   Legacy fast…"). Two or more spaces after
# the marker keep the composer ("› Ask Codex…", "› /model  choose…") from matching.
_MENU_ITEM_UNNUMBERED = re.compile(r"^\s*(›)\s{2,}()(\S.*?)(?:\s+\(|\s{2,}|$)")


def screen_lines(text: str) -> list[str]:
    """iTerm2 screen lines with the NULs it uses for untouched cells turned into spaces."""
    return [ln.replace("\x00", " ").rstrip() for ln in text.splitlines()]


_RULE = re.compile(r"^\s*─{20,}\s*$")
# Claude Code writes a titled session's name into the rule above its prompt box ("──── Join project x ─")
_CLAUDE_TOP_RULE = re.compile(r"^\s*(?:─{20,}|─{3,} \S.* ─+)\s*$")
# The footer can lead with other hints ("← for agents · ? for shortcuts"), and a narrow pane cuts the status line
# before "Context N% used"
_CODEX_STATUS = re.compile(r" · Context \d+% used|(?:^|·)\s*\? for shortcuts")
CODEX_PLACEHOLDERS = {"Ask Codex to do anything", "Ask a follow-up question"}
# Claude's dim text in an empty prompt box: an example prompt, or the hint shown while messages are queued
_CLAUDE_PLACEHOLDER = re.compile(r'^(Try ".*"|Press up to (edit|select) (a )?queued messages?\b.*)$')


def composer_draft(text: str, kind: str) -> str | None:
    """The text in the agent's prompt box ("" when empty), or None when the box isn't on screen (a dialog, menu or
    other overlay has replaced it). Wrapped and multi-line drafts come back joined by newlines.

    Claude: "❯ <text>" between two rules (the upper one can carry the session's title), continuation lines indented.
    Codex: the last "› <text>" with its status line just below (from 0.174, a rule between them); its placeholder
    text counts as empty.
    """
    lines = screen_lines(text)
    if kind == "claude":
        for i in range(len(lines) - 1, 0, -1):
            if re.match(r"^❯(\s|$)", lines[i]) and _CLAUDE_TOP_RULE.match(lines[i - 1]):
                end = next((j for j in range(i + 1, len(lines)) if _RULE.match(lines[j])), None)
                if end is None:
                    return None
                body = [lines[i][1:].strip()] + [ln.strip() for ln in lines[i + 1:end]]
                draft = "\n".join(body).strip()
                return "" if _CLAUDE_PLACEHOLDER.match(draft) else draft
        return None
    if kind == "agy":
        return _agy_composer(lines)
    for i in range(len(lines) - 1, -1, -1):
        if re.match(r"^›(\s|$)", lines[i]):
            below = lines[i + 1:i + 8]
            status = next((k for k, ln in enumerate(below) if _CODEX_STATUS.search(ln)), None)
            if status is None:
                return None
            if status and _STATUS_EFFORT.match(below[status - 1]):  # a cut status line just above the footer
                status -= 1
            # every line counts but the rule Codex 0.174+ draws under the prompt box
            body = [lines[i][1:].strip()] + [ln.strip() for ln in below[:status] if not _RULE.match(ln)]
            draft = "\n".join(b for b in body if b).strip()
            return "" if draft in CODEX_PLACEHOLDERS else draft
    return None


# ---- agy TUI screen ------------------------------------------------------------------------------------
# agy 1.5.27: the prompt box is "> <text>" between two full-width rules, continuation lines indented; below it a box of
# background tasks (between rules) can show, then the footer: a hint ("? for shortcuts", "esc to cancel", "Press up to
# edit queued messages") and "<mode> · <model> · <effort>". Past prompts in the transcript also start with "> " under
# a shorter rule, so the footer must follow. Its empty box shows the mode's hint as a placeholder.
_AGY_PLACEHOLDER = re.compile(r"^[\w-]+ mode: .*\(shift\+tab to cycle\)$")
_AGY_FOOTER = re.compile(r"\? for shortcuts|esc to cancel|Press up to edit queued messages| · ")
# A turn in progress: a braille spinner line above the prompt box ("⣾  Generating...", "⣷  Running command... 5s")
AGY_WORKING = re.compile(r"^\s*[\u2801-\u28ff]\s+\S", re.M)


def _agy_composer(lines: list[str]) -> str | None:
    for i in range(len(lines) - 1, 0, -1):
        if re.match(r"^>(\s|$)", lines[i]) and _RULE.match(lines[i - 1]):
            end = next((j for j in range(i + 1, len(lines)) if _RULE.match(lines[j])), None)
            if end is None or not any(_AGY_FOOTER.search(ln) for ln in lines[end + 1:end + 12]):
                return None  # a menu under it (slash suggestions), or not the prompt box
            draft = "\n".join([lines[i][1:].strip()] + [ln.strip() for ln in lines[i + 1:end]]).strip()
            return "" if _AGY_PLACEHOLDER.match(draft) else draft
    return None


# agy's permission prompt: a title ("Command"), a rule, "Requesting permission for:", what it would do (wrapped at
# any character, so not exact), a question ("Run this command?") and numbered choices ("1. Yes, run command" …
# "4. No, cancel").
AGY_DIALOG = re.compile(r"^Requesting permission for:\s*$", re.M)


def agy_dialog(text: str) -> dict[str, str] | None:
    """{"title", "content", "question"} of the permission prompt on screen, else None."""
    lines = screen_lines(text)
    start = next((i for i in range(len(lines) - 1, -1, -1) if AGY_DIALOG.match(lines[i])), None)
    if start is None:
        return None
    q = next((j for j in range(start + 1, len(lines)) if lines[j].rstrip().endswith("?")), None)
    if q is None or not any(re.match(r"^\s*(>\s*)?1\.\s", ln) for ln in lines[q + 1:q + 4]):
        return None
    title = lines[start - 2].strip() if start >= 2 and _RULE.match(lines[start - 1]) else ""
    return {"title": title, "content": "\n".join(ln.strip() for ln in lines[start + 1:q]).strip(),
            "question": lines[q].strip()}


def agy_tool_calls(obj: dict[str, Any]) -> list[tuple[str, dict[str, Any]]] | None:
    """(name, args) of each tool call in a PLANNER_RESPONSE step (None for other steps). agy writes each argument
    as a JSON-encoded string ("\"echo hi\"")."""
    if obj.get("type") != "PLANNER_RESPONSE":
        return None
    out = []
    for c in obj.get("tool_calls") or []:
        if not isinstance(c, dict) or not c.get("name"):
            continue
        args = {}
        for k, v in (c.get("args") or {}).items():
            if isinstance(v, str):
                try:
                    v = json.loads(v)
                except json.JSONDecodeError:
                    pass
            args[k] = v
        out.append((c["name"], args))
    return out


def agy_action(name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """An agy tool call as (tool_name, tool_input) like Claude's hooks."""
    if name == "run_command":
        return "Bash", {"command": args.get("CommandLine"), "cwd": args.get("Cwd")}
    if name in ("write_file", "edit_file") and isinstance(args.get("Path"), str):
        return ("Write" if name == "write_file" else "Edit"), {"file_path": args["Path"]}
    if name == "read_file" and isinstance(args.get("Path"), str):
        return "Read", {"file_path": args["Path"]}
    if name == "call_mcp_tool":
        tool = f"mcp__{args.get('ServerName', '')}__{args.get('ToolName', '')}"
        return tool, {"tool_name": tool, "arguments": args.get("Arguments", {})}
    return name, {k: v for k, v in args.items() if k != "toolSummary"}


def _squash(s: str) -> str:
    return re.sub(r"\s+", "", s)


def agy_dialog_action(dialog: dict[str, str], calls: list[tuple[str, dict[str, Any]]]
                      ) -> tuple[str, dict[str, Any]] | None:
    """The tool call the permission prompt asks about, from the latest model response's calls: the one whose
    command or path is what the prompt shows (ignoring the screen's line breaks). None if none matches: the prompt's
    own text is wrapped at arbitrary characters, so it is never used as the action itself."""
    shown = _squash(dialog["content"])
    for name, args in reversed(calls):
        tool_name, tool_input = agy_action(name, args)
        for key in ("command", "file_path"):
            v = tool_input.get(key)
            if isinstance(v, str) and v and _squash(v) == shown:
                return tool_name, tool_input
    return None


def codex_screen_capacity(text: str) -> str | None:
    """The capacity error line when it is the last thing in the transcript of an idle Codex TUI, else None.

    The composer is the last line starting with "›" and the user's prompts above it start with "›" too; only the
    few lines after the latest prompt and just above the composer count, so an older error, or one followed by
    a new prompt ("› continue"), doesn't. Notices that arrive after the turn ended (background agents completing,
    a model change) are skipped, so they can't push the error out of view.
    """
    lines = screen_lines(text)
    if any(CODEX_WORKING.search(ln) for ln in lines):
        return None
    prompts = [i for i, ln in enumerate(lines) if ln.lstrip().startswith("›")]
    if not prompts:
        return None
    start = prompts[-2] + 1 if len(prompts) > 1 else 0
    tail = [s for ln in lines[start:prompts[-1]] if (s := ln.strip()) and not _CODEX_NOTICE.match(s)][-3:]
    return next((ln for ln in reversed(tail) if CODEX_SCREEN_CAPACITY.search(ln)), None)


def menu_items(text: str) -> list[tuple[str, bool, bool]]:
    """(label, selected, current) for each numbered item of a Codex selection menu on screen."""
    out = []
    for ln in screen_lines(text):
        m = _MENU_ITEM.match(ln) or _MENU_ITEM_UNNUMBERED.match(ln)
        if m:
            out.append((m.group(3).strip(), bool(m.group(1)), "(current)" in ln))
    return out


# The status line under the composer starts "<model> <effort> · <dir> · ...", e.g. "GPT-6.2-Sol medium · ~/code/x".
_STATUS_EFFORT = re.compile(r"^\s*(\S.*?) (minimal|low|medium|high|xhigh|max|ultra) · ")
_EFFORT_LABELS = {"xhigh": "Extra high"}


def codex_status_effort(text: str) -> str | None:
    """The session's effort from the Codex status line, as the /model effort menu labels it ("Extra high")."""
    for ln in reversed(screen_lines(text)):
        if m := _STATUS_EFFORT.match(ln):
            word = m.group(2)
            return _EFFORT_LABELS.get(word, word.capitalize())
    return None


def codex_status_model(text: str) -> str | None:
    """The session's model from the Codex status line ("GPT-6.2-Sol", "Daybreak Blue")."""
    for ln in reversed(screen_lines(text)):
        if m := _STATUS_EFFORT.match(ln):
            return m.group(1)
    return None
