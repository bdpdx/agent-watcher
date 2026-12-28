"""Recognize explicit project startup requests without treating ordinary local sessions as cohort launches."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from .detect import from_codex_main_line, iso_ts
from .events import E
from .templates import CODEX_START_PROMPT, RECOVERY_PROMPT

_PROJECT = r"([a-z0-9][a-z0-9_-]{0,31})"
_PROMPTS = [re.compile(r"(?:join|start) project " + _PROJECT + r"[.]?", re.I)]
for template in (CODEX_START_PROMPT, RECOVERY_PROMPT):
    _PROMPTS.append(re.compile(re.escape(template).replace(r"\{project\}", _PROJECT)))

BLOCKERS = {E.BLOCKED, E.DIALOG, E.CAPACITY, E.RATE_LIMIT, E.SAFETY_FLAG, E.SESSION_REFUSAL}


def requested_project(prompt: object) -> str | None:
    if not isinstance(prompt, str):
        return None
    prompt = prompt.strip()
    if prompt.startswith("<USER_REQUEST>") and prompt.endswith("</USER_REQUEST>"):
        prompt = prompt[len("<USER_REQUEST>"):-len("</USER_REQUEST>")].strip()
    for pattern in _PROMPTS:
        if match := pattern.fullmatch(prompt):
            return match[1].lower()
    return None


def launch_project(argv: list[str]) -> str | None:
    # Match whole arguments only, including agy's --prompt-interactive= form.
    for value in reversed(argv[1:]):
        if value.startswith("--prompt-interactive="):
            value = value.split("=", 1)[1]
        if project := requested_project(value):
            return project
    return None


def user_prompt(obj: dict, kind: str) -> object:
    if kind == "agy" and obj.get("type") == "USER_INPUT" and obj.get("source") == "USER_EXPLICIT":
        return obj.get("content")
    if kind == "claude" and obj.get("type") == "user" and not obj.get("isMeta"):
        message = obj.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if (isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict)
                and content[0].get("type") == "text"):
            return content[0].get("text")
        return content
    if kind == "codex" and obj.get("type") == "event_msg":
        payload = obj.get("payload")
        if isinstance(payload, dict) and payload.get("type") == "user_message":
            return payload.get("message")
    return None


@dataclass
class StartupLog:
    offset: int = 0
    project: str | None = None
    blocker: str | None = None
    requested_at: float | None = None
    started_at: float | None = None

    def read(self, path: Path, kind: str) -> None:
        """Read newly appended complete lines from the current session's own transcript."""
        try:
            with path.open("rb") as stream:
                if path.stat().st_size < self.offset:
                    self.offset, self.project, self.blocker = 0, None, None
                    self.started_at = self.requested_at = None
                stream.seek(self.offset)
                for raw in stream:
                    if not raw.endswith(b"\n"):
                        break
                    self.offset += len(raw)
                    try:
                        line = raw.decode()
                        obj = json.loads(line)
                    except (UnicodeError, ValueError):
                        continue
                    if not isinstance(obj, dict):
                        continue
                    stamp = iso_ts(obj.get("created_at") or obj.get("timestamp"))
                    if stamp is None and obj.get("type") == "session_meta" and isinstance(obj.get("payload"), dict):
                        stamp = iso_ts(obj["payload"].get("timestamp"))
                    if self.started_at is None and stamp is not None:
                        self.started_at = stamp
                    if project := requested_project(user_prompt(obj, kind)):
                        self.project, self.blocker = project, None
                        self.requested_at = stamp
                    if kind == "codex" and self.project:
                        for event in from_codex_main_line(line, None):
                            if event.kind in BLOCKERS:
                                self.blocker = event.kind.value
        except OSError:
            pass
