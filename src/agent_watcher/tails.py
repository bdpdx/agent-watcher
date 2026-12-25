"""Session-log tailing.

Codex: rollouts in $CODEX_HOME/sessions/YYYY/MM/DD/rollout-*.jsonl. The first line is session_meta;
`thread_source` says what the thread is ("user" for the agent's main thread, "guardian_review" for an
auto-review, "subagent" for spawned helpers). Main threads give errors, idle, context size and
compactions; guardian threads give reviewer denials.

Claude: the transcript named by `transcript_path` in hook payloads gives context size and compactions.

agy: each conversation's transcript.jsonl (one step per line) gives context size, compactions (CHECKPOINT steps)
and the start of each turn.

When a log is first seen mid-session, it is scanned once so the compaction count and context size
since the session started are known (a "baseline" event), then followed from the end.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from .config import AgentConfig, WatcherConfig
from .detect import (GuardianReview, agy_compaction, agy_context_tokens, agy_step_ts, agy_tool_calls,
                     claude_compaction,
                     claude_auto_denial, claude_context_tokens, claude_tool_calls, codex_compaction, codex_context, from_agy_step, from_codex_main_line,
                     iso_ts, rollout_meta)
from .discovery import rollout_files
from .events import E, Event
from .usage import codex_rate_limits

log = logging.getLogger(__name__)
Emit = Callable[[Event], Awaitable[None]]


@dataclass
class _Tail:
    path: Path
    offset: int
    buf: str = ""
    kind: str = "main"  # "main" | "guardian" | "ignore"
    guardian: GuardianReview | None = None

    def read_lines(self) -> list[str]:
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if size < self.offset:  # truncated or replaced
            self.offset, self.buf = 0, ""
        if size == self.offset:
            return []
        with self.path.open("rb") as f:
            f.seek(self.offset)
            chunk = f.read(size - self.offset)
        self.offset = size
        lines = (self.buf + chunk.decode("utf-8", errors="replace")).split("\n")
        self.buf = lines.pop()
        return [ln for ln in lines if ln]


@dataclass
class Baseline:
    count: int = 0
    pre: int | None = None
    tokens: int | None = None
    window: int | None = None
    started_at: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def events(self, agent: str, source: str) -> list[Event]:
        out = [Event(E.COMPACTION, agent, {"count": self.count, "baseline": True, "started_at": self.started_at},
                     source=source)]
        if self.tokens and self.window:
            out.append(Event(E.CONTEXT, agent, {"tokens": self.tokens, "window": self.window, "baseline": True},
                             source=source))
        if self.extra.get("usage"):
            out.append(Event(E.USAGE, agent, {"windows": self.extra["usage"]}, source=source))
        return out


def codex_baseline(path: Path) -> Baseline:
    b = Baseline()
    with path.open() as f:
        for i, line in enumerate(f):
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if i == 0:
                b.started_at = iso_ts(obj.get("payload", {}).get("timestamp") or obj.get("timestamp"))
            if (c := codex_compaction(obj)) is not None:
                b.count = c["count"] or b.count + 1
            elif (c := codex_context(obj)) is not None:
                b.tokens, b.window = c["tokens"], c["window"]
            if (w := codex_rate_limits(obj)) is not None:
                b.extra["usage"] = w
    return b


def claude_baseline(path: Path, window: int) -> Baseline:
    b = Baseline(window=window)
    with path.open() as f:
        for line in f:
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if b.started_at is None:
                b.started_at = iso_ts(obj.get("timestamp"))
            if claude_compaction(obj) is not None:
                b.count += 1
            elif (t := claude_context_tokens(obj)) is not None:
                b.tokens = t
    return b


def agy_baseline(path: Path, window: int) -> Baseline:
    b = Baseline(window=window)
    with path.open() as f:
        for line in f:
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if b.started_at is None:
                b.started_at = agy_step_ts(obj)
            if agy_compaction(obj) is not None:
                b.count += 1
            elif (t := agy_context_tokens(obj)) is not None:
                b.tokens = t
            if (calls := agy_tool_calls(obj)) is not None:
                b.extra["calls"] = calls
    return b


class RolloutTailer:
    def __init__(self, agent: AgentConfig, emit: Emit, poll_s: float = 2.0):
        self.agent = agent
        self.emit = emit
        self.poll_s = poll_s
        self.root = agent.config_dir / "sessions"
        self.files: dict[Path, _Tail] = {}
        self.main_ids: set[str] = set()
        self.sub_ids: set[str] = set()  # the main threads' subagents (and theirs): their actions are reviewed too
        self.compactions: dict[Path, int] = {}
        self._first_scan = True
        self._preexisting: set[Path] = set()  # files there at the first scan: what they hold already happened

    async def _track(self, path: Path) -> _Tail | None:
        try:
            with path.open() as f:
                first = f.readline()
        except OSError:
            return None
        if not first.endswith("\n"):
            return None  # meta not fully written yet
        meta = rollout_meta(first)
        src = meta.get("thread_source")
        if src == "user" and self.agent.owns_path(Path(meta.get("cwd", "/nonexistent"))):
            self.main_ids.add(meta.get("id") or meta.get("session_id", ""))
            if self._first_scan:
                base = codex_baseline(path)
                start = path.stat().st_size
            else:
                base = Baseline(started_at=iso_ts(meta.get("timestamp")))
                start = len(first.encode())
            self.compactions[path] = base.count
            for ev in base.events(self.agent.name, "rollout"):
                await self.emit(ev)
            return _Tail(path, start)
        if src == "subagent":
            if meta.get("parent_thread_id") in self.main_ids | self.sub_ids:
                self.sub_ids.add(meta.get("id") or "")
                return _Tail(path, 0, kind="ignore")
            return _Tail(path, 0, kind="ignore") if self._stale(path) else None
        if src == "guardian_review":
            if meta.get("parent_thread_id") in self.main_ids | self.sub_ids:
                old = self._first_scan or path in self._preexisting  # its parent may be tracked after it
                start = path.stat().st_size if old else len(first.encode())
                return _Tail(path, start, kind="guardian", guardian=GuardianReview(meta.get("parent_thread_id")))
            # parent may not be known yet; keep checking while the file is fresh
            return _Tail(path, 0, kind="ignore") if self._stale(path) else None
        return _Tail(path, 0, kind="ignore")

    @staticmethod
    def _stale(path: Path) -> bool:
        try:
            return path.stat().st_mtime < dt.datetime.now().timestamp() - 3600
        except OSError:
            return True

    async def scan_once(self) -> None:
        # New rollouts appear in the folders around today; the first scan also finds sessions started days ago
        candidates = rollout_files(self.root, (-1, 0, 1), every_day=self._first_scan)
        if self._first_scan:
            self._preexisting = set(candidates)
        for path in candidates:
            if path not in self.files:
                tail = await self._track(path)
                if tail is not None:
                    self.files[path] = tail
        self._first_scan = False
        for path, tail in list(self.files.items()):
            if tail.kind == "ignore":
                continue
            for line in tail.read_lines():
                if tail.kind == "main":
                    events = from_codex_main_line(line, self.agent.name)
                    for ev in events:
                        if ev.kind is E.COMPACTION:
                            n = ev.data.get("count") or self.compactions.get(path, 0) + 1
                            self.compactions[path] = n
                            ev.data["count"] = n
                else:
                    events = tail.guardian.feed(line, self.agent.name)
                for ev in events:
                    await self.emit(ev)

    async def run(self) -> None:
        while True:
            try:
                await self.scan_once()
            except Exception:  # noqa: BLE001 - one bad file must not stop tailing
                log.exception("rollout scan failed for %s", self.agent.name)
            await asyncio.sleep(self.poll_s)


class ClaudeTranscriptTailer:
    """Follows the current transcript of each managed Claude or agy agent (path from discovery or hook payloads)."""

    def __init__(self, cfg: WatcherConfig, emit: Emit, poll_s: float = 2.0):
        self.cfg = cfg
        self.emit = emit
        self.poll_s = poll_s
        self.tails: dict[str, _Tail] = {}
        self.counts: dict[str, int] = {}
        self.kinds: dict[str, str] = {}
        self.claude_calls: dict[str, dict] = {}  # Claude agent -> its recent tool calls by id
        self.calls: dict[str, list] = {}  # agy agent -> the tool calls of its latest model response

    def last_calls(self, agent: str) -> list:
        return self.calls.get(agent, [])

    async def follow(self, agent: str, transcript_path: str | None, kind: str = "claude") -> None:
        if not transcript_path:
            return
        path = Path(transcript_path).expanduser()
        cur = self.tails.get(agent)
        if (cur and cur.path == path) or not path.exists():
            return
        base = (agy_baseline(path, self.cfg.agy_context_window) if kind == "agy"
                else claude_baseline(path, self.cfg.claude_context_window))
        self.counts[agent] = base.count
        self.kinds[agent] = kind
        self.calls[agent] = base.extra.get("calls", [])
        self.tails[agent] = _Tail(path, path.stat().st_size)
        for ev in base.events(agent, "transcript"):
            await self.emit(ev)

    def unfollow(self, agent: str) -> None:
        self.tails.pop(agent, None)
        self.counts.pop(agent, None)
        self.kinds.pop(agent, None)
        self.calls.pop(agent, None)
        self.claude_calls.pop(agent, None)

    async def scan_once(self) -> None:
        for agent, tail in list(self.tails.items()):
            agy = self.kinds.get(agent) == "agy"
            for line in tail.read_lines():
                if agy:
                    try:
                        if (calls := agy_tool_calls(json.loads(line))) is not None:
                            self.calls[agent] = calls
                    except (json.JSONDecodeError, AttributeError):
                        pass
                    for ev in from_agy_step(line, agent, self.cfg.agy_context_window):
                        if ev.kind is E.COMPACTION:
                            self.counts[agent] = self.counts.get(agent, 0) + 1
                            ev.data["count"] = self.counts[agent]
                        await self.emit(ev)
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if new := claude_tool_calls(obj):
                    calls = {**self.claude_calls.get(agent, {}), **new}
                    self.claude_calls[agent] = dict(list(calls.items())[-50:])
                    await self.emit(Event(E.TOOL_USE, agent, ts=iso_ts(obj.get("timestamp")) or time.time(),
                                          source="transcript"))
                if (tid := claude_auto_denial(obj)) is not None:
                    name, args = self.claude_calls.get(agent, {}).get(tid, ("", {}))
                    await self.emit(Event(E.AUTO_DENIED, agent, {"tool_name": name, "tool_input": args},
                                          source="transcript"))
                if (c := claude_compaction(obj)) is not None:
                    self.counts[agent] = self.counts.get(agent, 0) + 1
                    await self.emit(Event(E.COMPACTION, agent, {**c, "count": self.counts[agent]}, source="transcript"))
                elif (t := claude_context_tokens(obj)) is not None:
                    await self.emit(Event(E.CONTEXT, agent, {"tokens": t, "window": self.cfg.claude_context_window},
                                          source="transcript"))

    async def run(self) -> None:
        while True:
            try:
                await self.scan_once()
            except Exception:  # noqa: BLE001
                log.exception("transcript scan failed")
            await asyncio.sleep(self.poll_s)
