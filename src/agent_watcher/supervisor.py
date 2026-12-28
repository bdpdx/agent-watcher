"""Per-agent state and the behaviors.

Agents are discovered (see discovery.py). An agent is managed exactly while its current session is registered in
a project this watcher serves (a `<project>__agent-watcher` channel its bot belongs to). Everything about an agent
is scoped to its project: its channel, its GM, its commands, its cohort.

The watcher reports events and acts on commands and decisions from the GM, the owner, and humans the owner
authorized. It decides nothing on its own beyond the code-level policy lists and automatic capacity retries.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import time
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Awaitable, Callable

from .actuator import MODEL_MENU, Actuator, Notifier, Terminal
from .assess import Assessor
from .channel import Poster
from .claude_sessions import ClaudeSessions
from .codex_daemon import CodexDaemon, behind as daemon_behind
from .commands import HELP, Command, parse
from .config import CHANNEL_SUFFIX, ModelRotation, WatcherConfig
from .detect import CODEX_RECONNECT_FAILED, CODEX_RECONNECTING, codex_screen_capacity, codex_status_model, composer_draft, screen_lines
from .discovery import AgentRecord
from .events import E, Event, Tier
from .logins import NAMES as LOGIN_NAMES
from .logins import Login, agent_login, login_command
from .policy import Policy, Verdict
from .startup import BLOCKERS, requested_project
from .templates import T, clean, denial_text, describe_action, full_command, in_parts, render, slack_code, \
    whole_action
from .usage import (AGY_POOL_LABELS, LABELS, PACE_WINDOWS, AgentUsage, Pool, Window, fmt_pace, fmt_reset, fmt_when,
                    fmt_window, pace, scrape_interval, settle, summary, update)


def _model_slug(name: str) -> str:
    """A Codex model's config.toml name from its menu label: "GPT-6.2-Sol" -> "gpt-6.2-sol"."""
    return name.strip().lower().replace(" ", "-")

log = logging.getLogger(__name__)

CTRL_R = "\x12"  # Codex: reconnect, after it gave up reconnecting to its background server
LOGIN_WARN_H = (24, 12, 6, 3, 2, 1)  # hours before a login expires at which the GM is told
LOGIN_EXPIRED_EVERY_H = 2  # and how often once it has
LOGIN_CHECK_S = 300
LOCAL_PROJECT = "local"  # agents of the [local] manage kinds that haven't joined a watched project


def local_name(home: Path) -> str:
    """An unregistered agent's name, from its home: ~/.codex-g -> codex-g; agy's ~/.gemini -> agy."""
    if home.name == ".gemini":
        return "agy"
    return home.name.lstrip(".") or str(home)


def kind_from_name(name: str) -> str:
    """A guess at a no-longer-managed agent's kind from its bot name."""
    return next((k for k in ("claude", "agy") if name.startswith(k)), "codex")


class Phase(str, Enum):
    WORKING = "working"
    EXITING = "exiting"
    LAUNCHING = "launching"
    COHORT = "cohort_restart"


class Status(str, Enum):
    MANAGED = "managed"  # current session registered in a watched project
    DETACHED = "detached"  # same session, but its registration is gone (e.g. stopped its Slack watcher)


@dataclass
class AgentState:
    name: str
    project: str
    home: Path
    session_id: str | None = None
    term_id: str = ""
    status: Status = Status.MANAGED
    detached_since: float = 0
    phase: Phase = Phase.WORKING
    idle: bool = False
    last_idle: float = 0
    last_working: float = 0
    last_good_turn: float = 0
    last_error: float = 0
    capacity_tries: int = 0
    limit_posted: tuple | None = None  # (limit, resets at) last posted, so each limit is posted once
    safety_flags: deque = field(default_factory=lambda: deque(maxlen=20))
    pending_auth: list[tuple[str | None, str]] = field(default_factory=list)  # (session, action) approved, not typed
    recent_blocks: dict[str, float] = field(default_factory=dict)
    approved_blocks: dict[str, tuple[float, str, str | None]] = field(default_factory=dict)  # desc -> (when, id, thread)
    launched_at: float = 0
    compactions: int = 0
    compaction_floor: int | None = None  # % of the window in use right after the last compaction
    awaiting_floor: bool = False  # a Codex compaction gives no post size; the next context reading does
    context_tokens: int = 0
    context_window: int = 0
    context_reported: set = field(default_factory=set)
    last_restart: float = 0
    paused: bool = False
    flow: asyncio.Task | None = None
    retry_task: asyncio.Task | None = None
    usage: AgentUsage = field(default_factory=AgentUsage)
    usage_since: float = 0  # when its usage join line became due (attach or new session)
    usage_posted: float = 0  # when its usage was last posted in full (join line, online line, or for the GM)
    usage_task: asyncio.Task | None = None  # a /usage read in progress, or its screen being closed
    last_tool: float = 0  # when it last called a tool (Claude)
    blocked_since: float = 0  # when an unknown screen was first seen covering its prompt box (0: none is)
    blocked_notified: bool = False  # the owner was told about it
    usage_open_since: float = 0  # when its /usage screen was first seen left open (0: it isn't)
    said: deque = field(default_factory=lambda: deque(maxlen=50))  # (when, text) of its latest messages (Codex)

    def busy(self) -> bool:
        return self.flow is not None and not self.flow.done()

    def context_pct(self) -> int | None:
        return round(100 * self.context_tokens / self.context_window) if self.context_window else None


@dataclass
class Pending:
    id: str
    agent: str
    project: str
    kind: str  # "block" | "dialog"
    desc: str
    rule: str
    owner_only: bool
    created: float
    session: str | None = None  # the agent session that was blocked; a decision never reaches a later session
    thread_ts: str | None = None
    resolved: str = ""  # "", "approved", "denied", "closed"
    reminder: asyncio.Task | None = None
    pressed: bool = False  # the watcher pressed Allow or Deny in the dialog
    full: str = ""  # the whole command, when desc cuts it short; posted in the request's thread


_PENDING_SAVED = ("id", "agent", "project", "kind", "desc", "rule", "owner_only", "created", "session", "thread_ts")

# Posts that only a watcher makes, giving its name: "<name> online: watching …", "cohort done: <name> restarted …",
# "[<name>/B-0142] …".
_PEER_POST = re.compile(r"^(?:(\S+) online: watching |cohort done: (\S+) restarted |\[([a-z0-9][a-z0-9_-]*)/[A-Z]-\d+\])",
                        re.I)


# Another watcher's posts that mean an agent just joined the project: "<agent> restarted.", "<agent> moved to <p>.",
# "Now watching <agent>."
_PEER_ARRIVAL = re.compile(r"^(?:Now watching (\S+)\.|(\S+) (?:restarted|moved to \S+)\.)$")


@dataclass
class Changes:
    """What the daemon must do after applying a discovery scan."""
    attached: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)


def _k(n: int | None) -> str:
    if not n:
        return "?"
    return f"{n / 1_000_000:.1f}M" if n >= 1_000_000 else f"{round(n / 1000)}k"


async def quarantined_binary(command: str) -> str | None:
    """The real path of `command` (e.g. "codex") when macOS has it quarantined, else None.

    Homebrew quarantines each new cask version, and the first run then waits on a Gatekeeper dialog on the desktop:
    an unattended relaunch would hang there.
    """
    found = shutil.which(command, path=os.pathsep.join([os.environ.get("PATH", ""), "/opt/homebrew/bin",
                                                          "/usr/local/bin"]))
    if not found:
        return None
    real = os.path.realpath(found)
    try:
        proc = await asyncio.create_subprocess_exec("/usr/bin/xattr", "-p", "com.apple.quarantine", real,
                                                    stdout=asyncio.subprocess.DEVNULL,
                                                    stderr=asyncio.subprocess.DEVNULL)
        return real if await proc.wait() == 0 else None
    except OSError:
        return None


def _hhmm(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%H:%M") if ts else "?"


class Supervisor:
    def __init__(self, cfg: WatcherConfig, terminal: Terminal, actuator: Actuator, channel: Poster,
                 notifier: Notifier, policy: Policy | None = None, now: Callable[[], float] = time.time):
        self.cfg = cfg
        self.term = terminal
        self.act = actuator
        self.channel = channel
        self.notifier = notifier
        self.policy = policy or Policy(cfg, now)
        self.now = now
        self.refresh: Callable[[], Awaitable[None]] | None = None  # discovery scan, run before typing a decision
        self.assessor = Assessor(cfg.assess)  # tests replace it
        self.opinion_login = Assessor(cfg.assess)  # whose login is watched
        self.agent_login = agent_login  # tests replace it
        self.login_next = 0.0  # when to look at the logins again
        self.login_told: dict[str, dict] = {}  # agent or "second opinion" -> its last login warning's expires_at, step
        #                                        (hours; 0: expired) and when
        self.quarantined: Callable[[str], Awaitable[str | None]] = quarantined_binary  # tests replace it
        self.codex_daemon = CodexDaemon()  # tests replace it
        self.claude_sessions = ClaudeSessions()  # tests replace it
        self.daemon_next_check: dict[str, float] = {}  # Codex agent -> when its home's daemon is next checked
        self.daemon_posted: dict[str, str] = {}  # Codex agent -> the daemon problem last reported (each once)
        self.daemon_tasks: dict[str, asyncio.Task] = {}
        self.mcp_next_check: dict[str, float] = {}  # Codex agent -> when its home's log is next read for MCP failures
        self.mcp_restarted: dict[str, float] = {}  # Codex agent -> when its daemon was last restarted for one
        self.mcp_posted: dict[str, float] = {}  # Codex agent -> the daemon start whose failures were handled
        self.mcp_tasks: dict[str, asyncio.Task] = {}
        self.agents: dict[str, AgentState] = {}
        self.pending: dict[str, Pending] = {}
        self.seq = 0
        self.paused = False
        self.paused_names: set[str] = set()  # pause survives restarts and rediscovery
        self.next_cohort_at: dict[str, float] = {}
        self.cohort_ready_at: dict[str, float] = {}
        self.cohort_flow: dict[str, asyncio.Task] = {}
        self.peers: dict[str, dict[str, set[str]]] = {}  # project -> other watcher bot -> its agents
        self.peer_done: dict[str, dict[str, float]] = {}  # project -> other watcher bot -> "cohort done" time
        self.peer_watchers: dict[str, list[str]] = {}  # project -> other watcher bots ever seen posting (saved)
        self.last_gm: dict[str, str] = {}
        self.gm_announced: dict[str, str] = {}  # project -> GM named by a `gm <agent>` post; wins over gm.json
        self.gm_file_seen: dict[str, str | None] = {}  # project -> gm.json's GM when last read; a change there wins
        self.gm_usage_task: dict[str, asyncio.Task] = {}  # project -> usage post due for a GM that just arrived
        self.saved_usage: dict[str, dict] = {}  # agent -> its last usage readings, restored when it's seen again
        self.pools: dict[str, Pool] = {}  # pace: weekly windows by pool (a Codex account's is shared by its homes)
        self.pace_summary_day = ""  # the local date the daily pace summary was last posted
        self.codex_accounts: dict[str, str] = {}  # Codex home -> a digest of the account it's logged into
        # compaction baseline: per-agent counts in the current cohort cycle (the 12h schedule), logged at its end
        self.cycle_start, self.cycle_end = 0.0, 0.0
        self.cycle_compactions: dict[str, int] = {}
        self.cyber_return: dict[str, str] = {}  # agent -> the model it goes back to after a good turn on [codex_cyber]
        self.compaction_log = cfg.state_dir / "compactions.jsonl"
        self.startup_hooks: dict[tuple[Path, str], tuple[str | None, str | None]] = {}
        self.startups: dict[str, dict] = {}  # explicit startup request, scoped to home/session/project
        self.warned: set[str] = set()  # 1:1:1 warnings already sent
        self._cond = asyncio.Condition()
        self._gm_cache: dict[str, tuple[float, str | None]] = {}
        self.state_path = cfg.state_dir / "state.json"
        self._load_state()

    # ---- persistence -------------------------------------------------------------------------

    def _load_state(self) -> None:
        try:
            raw = json.loads(self.state_path.read_text())
        except (OSError, json.JSONDecodeError):
            return
        nxt = raw.get("next_cohort_at")
        self.next_cohort_at = nxt if isinstance(nxt, dict) else {}
        self.paused = raw.get("paused", False)
        self.paused_names = set(raw.get("paused_agents", []))
        self.seq = raw.get("seq", 0)
        startups = raw.get("startups")
        self.startups = startups if isinstance(startups, dict) else {}
        gm = raw.get("last_gm")
        self.last_gm = gm if isinstance(gm, dict) else {}
        ann = raw.get("gm_announced")
        self.gm_announced = ann if isinstance(ann, dict) else {}
        seen = raw.get("gm_file_seen")
        self.gm_file_seen = seen if isinstance(seen, dict) else {}
        peers = raw.get("peer_watchers")
        self.peer_watchers = peers if isinstance(peers, dict) else {}
        for d in raw.get("pending") or []:  # open requests survive a restart; a later session still never gets one
            try:
                self.pending[d["id"]] = Pending(**{k: d[k] for k in _PENDING_SAVED if k in d})
            except (KeyError, TypeError):
                log.warning("dropping an unreadable saved request: %r", d)
        cyc = raw.get("compaction_cycle") or {}
        self.cycle_start, self.cycle_end = cyc.get("start", 0.0), cyc.get("end", 0.0)
        self.cycle_compactions = dict(cyc.get("counts", {}))
        back = raw.get("cyber_return")
        self.cyber_return = back if isinstance(back, dict) else {}
        told = raw.get("login_told")
        self.login_told = {k: v for k, v in told.items() if isinstance(v, dict)} if isinstance(told, dict) else {}
        usage = raw.get("usage")
        self.saved_usage = usage if isinstance(usage, dict) else {}
        pace_raw = raw.get("pace") if isinstance(raw.get("pace"), dict) else {}
        self.pace_summary_day = str(pace_raw.get("summary_day") or "")
        for key, d in (pace_raw.get("pools") or {}).items():
            try:
                self.pools[key] = Pool([list(map(lambda x: x if x is None else float(x), s)) for s in d["samples"]
                                        if len(s) == 3], d.get("flag"))
            except (KeyError, TypeError, ValueError):
                log.warning("dropping unreadable saved pace for %s", key)

    def _save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        raw = {"next_cohort_at": self.next_cohort_at, "paused": self.paused, "paused_agents": sorted(self.paused_names),
               "seq": self.seq, "startups": self.startups, "last_gm": self.last_gm, "gm_announced": self.gm_announced,
               "gm_file_seen": self.gm_file_seen, "peer_watchers": self.peer_watchers,
               "compaction_cycle": {"start": self.cycle_start, "end": self.cycle_end, "counts": self.cycle_compactions},
               "login_told": self.login_told, "cyber_return": self.cyber_return, "usage": self._usage_to_save(),
               "pace": {"summary_day": self.pace_summary_day,
                        "pools": {k: {"samples": p.samples, "flag": p.flag} for k, p in self.pools.items()}},
               "pending": [{k: getattr(p, k) for k in _PENDING_SAVED} for p in self.pending.values() if not p.resolved]}
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(raw, indent=2))
        tmp.replace(self.state_path)

    def _usage_to_save(self) -> dict[str, dict]:
        """Each agent's latest readings (kept for agents not running now), so a restarted watcher can post usage
        at once instead of waiting for a status line refresh or an idle /usage read."""
        out = dict(self.saved_usage)
        for name, st in self.agents.items():
            if st.usage.windows:
                out[name] = {"home": str(st.home), "next_scrape": st.usage.next_scrape,
                             "windows": {k: [w.used_pct, w.resets_at, w.observed_at]
                                         for k, w in st.usage.windows.items()}}
        self.saved_usage = out
        return out

    def _restore_usage(self, st: AgentState) -> None:
        saved = self.saved_usage.get(st.name)
        if not isinstance(saved, dict) or saved.get("home") != str(st.home):
            return
        try:
            windows = {key: Window(float(used), resets, observed)
                       for key, (used, resets, observed) in (saved.get("windows") or {}).items()
                       if resets and resets > self.now()}  # a window that has reset since says nothing about now
            next_scrape = float(saved.get("next_scrape") or 0)
        except (TypeError, ValueError):
            log.warning("dropping unreadable saved usage for %s", st.name)
            return
        update(st.usage, windows, self.cfg.usage_report_left_pct)  # not introduced yet: records marks, posts nothing
        st.usage.next_scrape = next_scrape

    # ---- helpers -------------------------------------------------------------------------------

    def gm(self, project: str) -> str | None:
        """A project's GM: the latest of a `gm <agent>` post in its channel and a change to gm.json."""
        name = self._gm_file(project)
        if self.gm_file_seen.get(project, name) != name:  # gm.json changed after the announcement: it wins
            self.gm_announced.pop(project, None)
        if self.gm_file_seen.get(project, object()) != name:
            self.gm_file_seen[project] = name
            self._save_state()
        return self.gm_announced.get(project) or name

    def _gm_file(self, project: str) -> str | None:
        """The GM in project-state's gm.json (origin/main, else the local file)."""
        ts, name = self._gm_cache.get(project, (0, None))
        if self.now() - ts < 60:
            return name
        text = None
        try:
            text = subprocess.run(
                ["git", "-C", str(self.cfg.project_state_dir), "show", f"origin/main:{project}/gm.json"],
                capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            pass
        if not text and self.cfg.gm_json(project).exists():
            text = self.cfg.gm_json(project).read_text()
        try:
            name = json.loads(text).get("gm") if text else None
        except json.JSONDecodeError:
            name = None
        self._gm_cache[project] = (self.now(), name)
        return name

    def in_project(self, project: str) -> list[str]:
        return [n for n, s in self.agents.items() if s.project == project]

    def hosts_gm(self, project: str) -> bool:
        gm = self.gm(project)
        return gm is not None and gm in self.agents and self.agents[gm].project == project

    def active(self, agent: str) -> bool:
        return not self.paused and not self.agents[agent].paused

    async def _notify_waiters(self) -> None:
        async with self._cond:
            self._cond.notify_all()

    async def wait_until(self, pred: Callable[[], bool], timeout: float) -> bool:
        deadline = self.now() + timeout
        async with self._cond:
            while not pred():
                remaining = deadline - self.now()
                if remaining <= 0:
                    return False
                try:
                    await asyncio.wait_for(self._cond.wait(), timeout=min(remaining, 2.0))
                except TimeoutError:
                    pass
        return True

    async def _wait_idle(self, agent: str, timeout: float) -> bool:
        """Until the agent is idle: from its hooks and rollout, or (e.g. right after a watcher restart, before any
        turn has ended) from its screen."""
        st = self.agents[agent]
        deadline = self.now() + timeout
        while not st.idle:
            if await self.act.screen_idle(agent):
                st.idle = True
                break
            if self.now() >= deadline:
                return False
            await self.wait_until(lambda: st.idle, min(2.0, max(0.0, deadline - self.now())))
        return True

    def _spawn(self, coro, name: str) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)
        task.add_done_callback(self._task_done)
        return task

    @staticmethod
    def _task_done(task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception():
            log.error("task %s failed", task.get_name(), exc_info=task.exception())

    async def say(self, project: str, text: str, thread_ts: str | None = None) -> str | None:
        return await self.channel.post(project, text, thread_ts)

    def _post(self, project: str, text: str) -> None:
        self._spawn(self.say(project, text), "post")

    def _new_id(self) -> str:
        self.seq += 1
        self._save_state()
        return f"B-{self.seq:04d}"

    def _qualified(self, pid: str) -> str:
        return f"{self.channel.name}/{pid}"

    # ---- discovery -------------------------------------------------------------------------------

    def attach(self, rec: AgentRecord, name: str, project: str) -> AgentState:
        """Register or refresh a managed agent from a discovery record."""
        self.cfg.agents[name] = self.cfg.agent_config(name, rec.kind, rec.home, rec.cwd, rec.launch_command())
        st = self.agents.get(name)
        if st is None:
            st = AgentState(name, project, rec.home)
            self._restore_usage(st)
            self.agents[name] = st
        if st.usage_since == 0 or st.session_id != rec.session_id or st.project != project:
            st.usage.introduced, st.usage_since = False, self.now()  # joined: one usage line is due
        if (st.session_id and st.session_id != rec.session_id) or any(  # or since a saved request was posted
                p.agent == name and not p.resolved and p.session and p.session != rec.session_id
                for p in self.pending.values()):
            self._retire_session(st, "it restarted", keep=rec.session_id)
        st.project, st.home, st.term_id = project, rec.home, rec.term_id
        st.session_id, st.status, st.detached_since = rec.session_id, Status.MANAGED, 0
        st.paused = name in self.paused_names
        return st

    def drop(self, name: str, why: str) -> None:
        st = self.agents.pop(name, None)
        self.cfg.agents.pop(name, None)
        if st is None:
            return
        for task in (st.flow, st.retry_task):
            if task and not task.done():
                task.cancel()
        self._retire_session(st, "it is no longer watched")
        self._post(st.project, f"No longer watching {name} ({why}).")

    def apply_discovery(self, records: list[AgentRecord]) -> Changes:
        """Reconcile managed agents with a fresh scan. Managed = current session registered in a watched project."""
        ch = Changes()
        watched = self.channel.projects()
        by_home: dict[Path, list[AgentRecord]] = {}
        for r in records:
            by_home.setdefault(r.home, []).append(r)
        seen: set[str] = set()

        for home, recs in by_home.items():
            mine = [n for n, st in self.agents.items() if st.home == home]
            if len(recs) > 1 and not mine and not any(g.project in watched for r in recs for g in r.regs) \
                    and not any(r.kind in self.cfg.local_kinds for r in recs):
                continue  # not the cohort's: sessions on a home that's in no watched project aren't watched at all
            if len(recs) > 1:
                names = sorted({g.agent for r in recs for g in r.regs})
                self._warn(f"home:{home}", next((r.regs[0].project for r in recs if r.regs), None),
                           f"1:1:1 violation: {len(recs)} agent sessions are running from {home}"
                           + (f" ({', '.join(names)})" if names else "") + "; not acting on them until one exits.")
                seen.update(mine)  # leave existing state alone
                continue
            rec = recs[0]
            self._check_startup(rec, watched, mine)
            hook_project, _ = self.startup_hooks.get((rec.home, rec.session_id), (None, None))
            expected = rec.expected_project or hook_project
            if len({g.project for g in rec.regs}) > 1:
                self._warn(f"multi:{rec.session_id}", rec.regs[0].project,
                           f"1:1:1 violation: {rec.regs[0].agent}'s session is registered in "
                           f"{', '.join(sorted(g.project for g in rec.regs))}; not acting on it.")
                seen.update(mine)
                continue
            # An identity that couldn't be read (Slack down, say) must not stop the watching; _check_startup reports it.
            reg = next((g for g in rec.regs if g.project in watched and g.session_id == rec.session_id
                        and (expected not in watched
                             or (g.project == expected and rec.startup_agent in (None, g.agent)))), None)
            existing = mine[0] if mine else None
            if reg is not None:
                if existing and existing != reg.agent:
                    self.drop(existing, f"its home now runs {reg.agent}")
                    ch.dropped.append(existing)
                prev = self.agents.get(reg.agent)
                same_session = prev is not None and prev.session_id == rec.session_id
                new = prev is None or prev.status is not Status.MANAGED or not same_session \
                    or prev.project != reg.project
                st = self.attach(rec, reg.agent, reg.project)
                seen.add(reg.agent)
                if new:
                    ch.attached.append(reg.agent)
                    if reg.agent == self.gm(reg.project):
                        self._usage_for_gm(reg.project)
                    if not st.busy():
                        if not same_session:
                            st.launched_at = 0
                        if prev is None or prev.status is Status.MANAGED or prev.project != reg.project:
                            self._post(reg.project, f"Now watching {reg.agent}.")
                continue
            if rec.kind in self.cfg.local_kinds and (existing is None
                                                     or self.agents[existing].project == LOCAL_PROJECT):
                name = local_name(home)
                prev = self.agents.get(name)
                if prev is not None and prev.busy():
                    prev.session_id, prev.term_id = rec.session_id, rec.term_id
                else:
                    self.attach(rec, name, LOCAL_PROJECT)
                    if prev is None or prev.project != LOCAL_PROJECT:
                        ch.attached.append(name)
                        self._post(LOCAL_PROJECT, f"Now watching {name}.")
                seen.add(name)
                continue
            if existing is None:
                continue  # not in a watched project: not ours to watch
            st = self.agents[existing]
            seen.add(existing)
            if st.busy() or st.phase is not Phase.WORKING:  # mid-restart: a new session is starting; wait for it to register
                if rec.session_id != st.session_id:
                    st.status, st.detached_since = Status.DETACHED, self.now()  # not joined until it registers
                st.session_id, st.term_id = rec.session_id, rec.term_id
                continue
            if rec.session_id == st.session_id:
                if st.status is not Status.DETACHED:
                    st.status, st.detached_since = Status.DETACHED, self.now()
            else:
                self.drop(existing, "a new session started and hasn't joined a project")
                seen.discard(existing)
                ch.dropped.append(existing)

        for name in [n for n in self.agents if n not in seen]:
            if self.agents[name].busy() or self.agents[name].phase is not Phase.WORKING:
                continue  # exiting for a restart
            self.drop(name, "the agent exited")
            ch.dropped.append(name)
        return ch

    def note_startup_hook(self, home: Path, session: str, prompt: object, events: list[Event]) -> None:
        key = (home, session)
        project, blocker = self.startup_hooks.get(key, (None, None))
        if requested := requested_project(prompt):
            project, blocker = requested, None
        for event in events:
            if project and event.kind in BLOCKERS:
                blocker = event.kind.value
        if project or blocker:
            self.startup_hooks[key] = project, blocker

    def _check_startup(self, rec: AgentRecord, watched: set[str], mine: list[str]) -> None:
        hook_project, hook_blocker = self.startup_hooks.get((rec.home, rec.session_id), (None, None))
        project = rec.expected_project or hook_project
        if rec.session_id and project and project != hook_project:
            self.startup_hooks[(rec.home, rec.session_id)] = project, None
            hook_blocker = None
        if not project or project not in watched:
            return
        process_key = json.dumps([str(rec.home), f"process:{rec.term_id}:{rec.pid}", project])
        key = json.dumps([str(rec.home), rec.session_id, project]) if rec.session_id else process_key
        if rec.session_id and process_key in self.startups:
            self.startups.setdefault(key, self.startups.pop(process_key))
        if key not in self.startups:
            historical = (rec.startup_requested_at is not None and not rec.regs and
                          self.now() - rec.startup_requested_at > self.cfg.timing.online_timeout_s)
            self.startups[key] = {"since": self.now(), "status": "historical" if historical else "pending",
                                  "requested_at": rec.startup_requested_at}
            self._save_state()
        state = self.startups[key]
        if (state["status"] == "historical" and rec.startup_requested_at is not None
                and rec.startup_requested_at > (state.get("requested_at") or 0)):
            state.update(since=self.now(), status="pending", requested_at=rec.startup_requested_at)
            self._save_state()
        current = [r for r in rec.regs if r.session_id == rec.session_id]
        identity = rec.startup_agent
        if identity and len(current) == 1 and current[0].project == project and current[0].agent == identity:
            if state["status"] != "joined":
                state["status"] = "joined"
                self._save_state()
            return
        if state["status"] != "pending":
            return  # successful sessions may deliberately disconnect; failed ones alert once
        if any(self.agents[name].busy() or self.agents[name].phase is not Phase.WORKING for name in mine):
            # The restart/move flow owns its timeout and notification.
            state["status"] = "managed_launch"
            self._save_state()
            return
        if self.paused or identity in self.paused_names or any(self.agents[name].paused for name in mine):
            return
        if self.now() - state["since"] < self.cfg.timing.online_timeout_s:
            return
        if not identity:
            reason = "Slack bot identity has not been verified"
        elif not rec.session_id:
            reason = "no current session identified yet"
        elif current and any(r.agent != identity for r in current):
            reason = "the current session registered under a different Slack bot identity"
        elif current:
            reason = "the current session registered in a different project or in multiple projects"
        elif blocker := hook_blocker or rec.startup_blocker:
            reason = f"observed startup signal: {blocker}"
        else:
            reason = "no current-session cohort registration observed; cause unknown"
        state["status"] = "reported"
        self._save_state()
        self._warn(f"startup:{key}", project,
                   f"Startup incomplete for {identity or local_name(rec.home)} ({rec.kind}) in {project}: {reason}.")

    def _warn(self, key: str, project: str | None, text: str) -> None:
        if key in self.warned:
            return
        self.warned.add(key)
        log.warning(text)
        if project:
            self._post(project, text)
        self._spawn(self.notifier.notify("agent-watcher", text[:200]), "notify")

    # ---- event dispatch --------------------------------------------------------------------------

    async def handle(self, ev: Event) -> None:
        log.debug("event %r", ev)
        if ev.kind is E.MESSAGE:
            await self._on_message(ev)
        elif ev.kind is E.CHANNEL_READY:
            if not ev.data.get("gone"):
                self._spawn(self._on_channel_ready(ev.data["project"]), "channel-ready")
        elif ev.agent in self.agents:
            st = self.agents[ev.agent]
            if ev.kind is E.OWNER_KEYSTROKE:
                self.act.last_owner_key[st.name] = ev.ts
            elif ev.kind is E.AGENT_TEXT:
                st.said.append((ev.ts, ev.data.get("text") or ""))
            elif ev.kind in (E.IDLE, E.WORKING, E.SESSION_START, E.SESSION_END):
                await self._on_activity(st, ev)
            elif ev.kind is E.TOOL_USE:
                st.last_tool = max(st.last_tool, ev.ts)
            elif ev.kind is E.COMPACTION:
                self._on_compaction(st, ev)
            elif ev.kind is E.CONTEXT and ev.data.get("baseline"):
                self._on_context(st, ev)
            elif ev.kind in (E.CAPACITY, E.RATE_LIMIT) and self._just_relaunched(st):
                self._on_capacity(st, ev)  # its first turn (the join) can hit capacity before it has registered
            elif st.status is Status.DETACHED or st.phase is not Phase.WORKING:
                pass  # not in its project right now, or restarting: no reports, no actions
            else:
                match ev.kind:
                    case E.CAPACITY | E.RATE_LIMIT:
                        self._on_capacity(st, ev)
                    case E.SAFETY_FLAG:
                        self._on_safety(st, ev)
                    case E.SESSION_REFUSAL:
                        st.idle, st.last_error = True, ev.ts
                        self._post(st.project, f"{st.name}: session refused by a safety review "
                                               f"(\"{clean(ev.data.get('text', ''), 160)}\"); it cannot continue.")
                        self._start_cant_continue(st, hard=True, why="session-level refusal")
                    case E.BLOCKED:
                        self._spawn(self._on_permission(st, ev, "block"), f"blocked:{st.name}")
                    case E.DIALOG:
                        self._spawn(self._on_permission(st, ev, "dialog"), f"dialog:{st.name}")
                    case E.AUTO_DENIED:
                        self._spawn(self._on_auto_denied(st, ev), f"auto-denied:{st.name}")
                    case E.CONTEXT:
                        self._on_context(st, ev)
                    case E.USAGE:
                        self._on_usage(st, ev.data.get("windows") or {})
        await self._notify_waiters()

    async def _on_activity(self, st: AgentState, ev: Event) -> None:
        match ev.kind:
            case E.WORKING:
                st.idle, st.last_working = False, ev.ts
            case E.SESSION_START:
                st.idle = True
            case E.SESSION_END:
                st.idle = True
                self._retire_session(st, "its session ended")
            case E.IDLE:
                st.idle, st.last_idle = True, ev.ts
                if ev.source in ("hook:Stop", "rollout") and not ev.data.get("aborted") and not ev.data.get("error") \
                        and ev.ts > st.last_error:
                    st.last_good_turn = ev.ts
                    st.capacity_tries = 0
                    st.safety_flags.clear()
                    if st.name in self.cyber_return and not (st.retry_task and not st.retry_task.done()):
                        st.retry_task = self._spawn(self._cyber_switch_back(st), f"cyber-back:{st.name}")
                if st.pending_auth:
                    await self._flush_auth(st)

    async def _on_channel_ready(self, project: str) -> None:
        names = ", ".join(self.in_project(project)) or "none"
        lines = [f"{self.channel.name} online: watching {names}"]
        for n in self.in_project(project):
            u = self.agents[n].usage
            if u.windows:
                lines.append(summary(n, u, self._usage_order(n), self.now()))
                u.introduced, self.agents[n].usage_posted = True, self.now()
        await self.say(project, "\n".join(lines))
        for p in self.pending.values():
            if p.project == project and not p.resolved:
                await self._post_pending(p)
        gm = self.gm(project)
        if gm:
            await self.channel.invite(project, gm)
            self.last_gm[project] = gm
            self._save_state()

    # ---- plan usage limits ---------------------------------------------------------------------------

    def _usage_order(self, name: str) -> list[str]:
        known = list(self.agents[name].usage.windows)
        return [k for k in ("session", "week", "weekly") if k in known] + sorted(
            k for k in known if k not in ("session", "week", "weekly"))

    def _usage_expected(self, name: str) -> set[str]:
        if self.cfg.agents[name].kind == "codex":
            return {"weekly"}
        if self.cfg.agents[name].kind == "agy":
            return {"session", "week"}  # `agy usage` always lists both
        # not "session": the 5-hour window is often missing (a new session; /usage can open without it)
        return {"week"} | ({"fable"} if self.cfg.mode("usage_check") == "live" else set())

    def _on_usage(self, st: AgentState, windows: dict) -> None:
        for pool_key, window in self._pool_keys(st):
            if (w := windows.get(window)) is not None:
                self.pools.setdefault(pool_key, Pool()).record(w)
        for key, kind in update(st.usage, windows, self.cfg.usage_report_left_pct):
            w = st.usage.windows[key]
            if kind == "low":
                self._post(st.project, f"{st.name}: {fmt_window(key, w, self.now())}.")
            else:
                self._post(st.project, f"{st.name}: {LABELS.get(key, key)} limit reset; {w.left_pct}% left.")

    def _usage_intro(self, st: AgentState, force: bool = False) -> None:
        """The one usage line when an agent joins: once everything expected is known (or, forced, whatever is)."""
        u = st.usage
        if u.introduced or not u.windows or st.status is not Status.MANAGED:
            return
        if not force and not self._usage_expected(st.name) <= set(u.windows):
            return
        u.introduced, st.usage_posted = True, self.now()
        self._post(st.project, summary(st.name, u, self._usage_order(st.name), self.now()))

    def _usage_for_gm(self, project: str) -> None:
        """The GM just joined (here, through another watcher, or as a new GM). It doesn't read the channel's backlog,
        so post every agent's usage again, once readings have had a moment to arrive."""
        task = self.gm_usage_task.get(project)
        if task and not task.done():
            return
        self.gm_usage_task[project] = self._spawn(self._post_usage_for_gm(project, self.now()),
                                                  f"gm-usage:{project}")

    async def _post_usage_for_gm(self, project: str, arrived: float) -> None:
        await asyncio.sleep(self.cfg.gm_usage_delay_s)
        due = [st for st in map(self.agents.get, self.in_project(project))
               if st and st.usage.windows and st.status is Status.MANAGED and st.usage_posted < arrived]
        if not due:
            return  # posted since the GM arrived, or no readings yet (its own join line follows)
        lines = [f"Usage, for {self.gm(project)}:"]
        for st in due:
            lines.append(summary(st.name, st.usage, self._usage_order(st.name), self.now()))
            st.usage.introduced, st.usage_posted = True, self.now()  # this is its join line
        await self.say(project, "\n".join(lines))

    def _usage_due(self, st: AgentState) -> bool:
        return (self.cfg.agents[st.name].kind == "claude" and self.cfg.mode("usage_check") != "off"
                and st.status is Status.MANAGED and st.phase is Phase.WORKING and self.active(st.name)
                and st.idle and not st.busy() and not (st.usage_task and not st.usage_task.done())
                and self.now() >= st.usage.next_scrape)

    async def _read_usage(self, st: AgentState) -> None:
        windows = await self.act.claude_usage(st.name, "usage_check")
        per_model = [w.used_pct for k, w in (windows or {}).items() if k not in ("session", "week")]
        st.usage.next_scrape = self.now() + scrape_interval(max(per_model) if per_model else None)
        if windows:
            self._on_usage(st, windows)
        elif self.cfg.mode("usage_check") != "live":
            st.usage.next_scrape = self.now() + 24 * 3600  # dry: one audit line a day

    async def _check_usage_screen(self, st: AgentState) -> None:
        """Close a /usage screen left open on an agent, whoever opened it: a close that failed, a watcher that stopped
        mid-read, or the owner. Whether the agent is idle doesn't matter, since Esc then only closes the screen."""
        if self.cfg.agents[st.name].kind != "claude" or self.cfg.mode("usage_check") != "live" or st.busy() \
                or not self.active(st.name) or (st.usage_task and not st.usage_task.done()):
            return
        try:
            left_open = await self.act.usage_screen_left_open(st.name)
        except RuntimeError:  # the pane closed or went into copy mode
            return
        if not left_open:
            st.usage_open_since = 0
        elif not st.usage_open_since:
            st.usage_open_since = self.now()
        elif self.now() - st.usage_open_since >= self.cfg.timing.usage_screen_left_s:
            st.usage_task = self._spawn(self.act.close_left_usage_screen(st.name, "usage_check"),
                                        f"usage-close:{st.name}")

    async def _check_blocked_screen(self, st: AgentState) -> None:
        """Tell the GM and the owner, once each time, when something the watcher doesn't know how to close covers a Claude
        agent's prompt box. No key is pressed until someone asks (`dismiss` or `restart`): on an unknown screen Esc
        could interrupt a turn or deny a request."""
        if st.busy() or not self.active(st.name):
            return
        limit = self.cfg.timing.blocked_screen_notify_s
        asking = any(p.agent == st.name and p.kind == "dialog" and not p.resolved and self.now() - p.created < limit
                     for p in self.pending.values())  # recent only: Claude denies an unanswered dialog by itself
        try:
            blocked = not asking and await self.act.screen_blocked(st.name)
            tail = await self.act.screen_tail(st.name) if blocked else ""
        except RuntimeError:  # the pane closed or went into copy mode
            return
        if not blocked:
            if st.blocked_notified and not asking:
                self._post(st.project, f"{st.name} is no longer stuck.")
            st.blocked_since, st.blocked_notified = 0, False
        elif not st.blocked_since:
            st.blocked_since = self.now()
        elif not st.blocked_notified and self.now() - st.blocked_since >= limit:
            st.blocked_notified = True
            shot = await self.act.save_screen(st.name, "a screen is covering the prompt box")
            log.warning("%s: a screen is covering its prompt box (screen: %s)", st.name, shot or "not saved")
            mins = round((self.now() - st.blocked_since) / 60)
            is_gm = st.name == self.gm(st.project)  # it can't read this, so it's the owner's to clear
            shown = tail.replace("`", "'").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")  # no mentions
            self._post(st.project, (f"<@{self.cfg.owner_slack_id}>: the GM, {st.name}," if is_gm else st.name)
                       + f" is stuck: a screen has covered its prompt box for {mins} min, so nothing can be typed to "
                         f"it. Post `dismiss {st.name}` to press Esc on it once, or `restart {st.name}` to relaunch it "
                         f"(it can't sync first). The end of its screen:\n```\n{shown}\n```")
            self._spawn(self.notifier.notify(
                f"agent-watcher: {st.name}", f"Stuck: a screen has covered its prompt box for {mins} min "
                f"(saved: {shot or 'no'})"), "notify")

    # ---- pace: burn rate and projection per pool --------------------------------------------------

    def _codex_account(self, home: Path) -> str:
        """A digest of the account a Codex home is logged into, so homes sharing one share its weekly pool."""
        key = str(home)
        if key not in self.codex_accounts:
            try:
                acct = json.loads((home / "auth.json").read_text())["tokens"]["account_id"]
                self.codex_accounts[key] = hashlib.sha256(str(acct).encode()).hexdigest()[:12]
            except (OSError, ValueError, KeyError, TypeError):
                return f"home:{key}"  # not cached: read again once it has logged in
        return self.codex_accounts[key]

    def _pool_keys(self, st: AgentState) -> list[tuple[str, str]]:
        """(pool, window) for each weekly window of the agent that is paced."""
        kind = self.cfg.agents[st.name].kind if st.name in self.cfg.agents else kind_from_name(st.name)
        owner = f"codex:{self._codex_account(st.home)}" if kind == "codex" else st.name
        return [(f"{owner}:{w}", w) for w in PACE_WINDOWS.get(kind, ())]

    def _pool_members(self) -> dict[str, list[AgentState]]:
        """Pool -> the managed agents drawing on it."""
        out: dict[str, list[AgentState]] = {}
        for st in self.agents.values():
            if st.status is Status.MANAGED:
                for key, _ in self._pool_keys(st):
                    out.setdefault(key, []).append(st)
        return out

    def _pool_label(self, key: str, members: list[AgentState]) -> str:
        window = key.rsplit(":", 1)[1]
        names = "/".join(sorted(st.name for st in members))
        kind = self.cfg.agents[members[0].name].kind if members[0].name in self.cfg.agents else ""
        return f"{names} {AGY_POOL_LABELS.get(window, window) if kind == 'agy' else LABELS.get(window, window)}"

    def pace_lines(self, names: list[str] | None = None) -> list[str]:
        """One line per pool of these agents (default: all): burn, projected zero vs reset, flag."""
        lines = []
        for key, members in sorted(self._pool_members().items()):
            if names is not None and not any(st.name in names for st in members):
                continue
            if (pool := self.pools.get(key)) and (p := pace(pool, self.now(), self.cfg.usage_pace_band)):
                lines.append(fmt_pace(self._pool_label(key, members), p, self.now()))
        return lines

    def _check_pace(self) -> None:
        """Each tick: post a pool's flag when it changes (and has held for usage_pace_settle_s), and once a day
        every pool's line."""
        now = self.now()
        members = self._pool_members()
        for key, sts in members.items():
            pool = self.pools.get(key)
            if pool is None or (p := pace(pool, now, self.cfg.usage_pace_band)) is None:
                continue
            if changed := settle(pool, p.flag, now, self.cfg.usage_pace_settle_s):
                text = f"Pace {changed[0]} → {changed[1]}: {fmt_pace(self._pool_label(key, sts), p, now)}."
                for project in sorted({st.project for st in sts}):
                    self._post(project, text)
        for key in [k for k, pool in self.pools.items()
                    if k not in members and (not pool.samples or pool.samples[-1][0] < now - 8 * 86400)]:
            del self.pools[key]  # nobody has drawn on it for over a week
        at = self.cfg.usage_pace_summary_at
        local = dt.datetime.fromtimestamp(now)
        if not at or local.strftime("%H:%M") < at or self.pace_summary_day == local.date().isoformat():
            return
        self.pace_summary_day = local.date().isoformat()
        for project in sorted({st.project for sts in members.values() for st in sts}):
            lines = self.pace_lines(self.in_project(project))
            if lines:
                self._post(project, "\n".join(["Usage pace today:"] + [f"• {ln}" for ln in lines]))

    def usage_text(self, project: str, agent: str | None = None) -> str:
        """The reply to `usage [agent]`: each agent's windows, then its pools' burn, projection and pace."""
        names = [agent] if agent else self.in_project(project)
        lines = [summary(n, self.agents[n].usage, self._usage_order(n), self.now()) for n in names]
        pace_lines = self.pace_lines(names)
        if pace_lines:
            lines += ["Pace:"] + [f"• {ln}" for ln in pace_lines]
        return "\n".join(lines) or "No agents of mine in this project."

    # ---- capacity / disconnects --------------------------------------------------------------------

    def _just_relaunched(self, st: AgentState) -> bool:
        """Relaunched by the watcher in the last 2 hours and not back in its project yet."""
        return bool(st.launched_at) and self.now() - st.launched_at < 7200 and \
            (st.phase is Phase.LAUNCHING or st.status is Status.DETACHED)

    def _on_capacity(self, st: AgentState, ev: Event) -> None:
        st.idle, st.last_error = True, ev.ts
        if st.retry_task and not st.retry_task.done():
            return
        t = self.cfg.timing
        text = clean(ev.data.get("text", ""), 160)
        claude = self.cfg.agents[st.name].kind == "claude"
        # back off exponentially up to the cap; never give up (an outage can last an hour)
        delay = min(t.capacity_first_delay_s * (2 ** min(st.capacity_tries, 20)), t.capacity_max_delay_s)
        resume_at = self._limit_lifts(st, ev) if ev.kind is E.RATE_LIMIT else None
        if resume_at:  # Claude continues by itself when a plan limit lifts; `continue` is only the fallback
            delay = max(30.0, resume_at - self.now() + (t.claude_limit_grace_s if claude else 60))
        elif ev.kind is E.RATE_LIMIT:
            delay = max(delay, 1800)
        st.capacity_tries += 1
        if st.capacity_tries == t.capacity_max_tries:
            self._spawn(self.notifier.notify(f"agent-watcher: {st.name}", f"Still failing after "
                                             f"{st.capacity_tries} retries, still retrying: {text[:100]}"), "notify")
        codex = self.cfg.agents[st.name].kind == "codex"
        then = "Switching model and sending" if self.cfg.codex_rotation and codex else "Sending"
        per_hour = max(1, round(3600 / max(delay, 1)))
        if ev.kind is E.RATE_LIMIT:
            limit = f"its {ev.data['limit']} limit" if ev.data.get("limit") else "a plan limit"
            fallback = fmt_reset(self.now() + delay, self.now()).removeprefix("resets ")
            if not resume_at:
                plan = f"Reset time unknown; {then.lower()} `continue` in {round(delay / 60)} min."
            elif claude:
                plan = (f"Claude continues by itself then; if it hasn't by {fallback}, the watcher "
                        "sends `continue`.")
            else:
                plan = f"{then} `continue` at {fallback}."
            posted = (ev.data.get("limit"), resume_at)
            if posted != st.limit_posted or not resume_at and st.capacity_tries % per_hour == 0:
                st.limit_posted = posted
                self._post(st.project, f"{st.name} hit {limit} ({fmt_reset(resume_at, self.now())}). {plan}")
        elif st.capacity_tries <= 3 or st.capacity_tries % per_hour == 0:  # don't flood the channel in an outage
            self._post(st.project, f"{st.name}: turn stopped (\"{text}\"). {then} `continue` in {round(delay)}s "
                                   f"(try {st.capacity_tries}; retrying until it works).")
        st.retry_task = self._spawn(self._continue_after(st, ev.ts, delay, text, ev.source == "screen"),
                                    f"retry:{st.name}")

    def _limit_lifts(self, st: AgentState, ev: Event) -> float | None:
        """When a plan limit lifts: from the error text, else from the window the status line or rollout reported
        (the one named, or else any that is used up)."""
        now = self.now()
        if (at := ev.data.get("resume_at")) and at > now:
            return at
        name = ev.data.get("limit") or ""
        keys = {"weekly": ("week", "weekly"), "session": ("session",)}.get(name, (name,))
        windows = [w for k, w in st.usage.windows.items() if k in keys] or \
            [w for w in st.usage.windows.values() if w.left_pct == 0]
        resets = [w.resets_at for w in windows if w.resets_at and w.resets_at > now]
        return max(resets) if resets else None

    async def _continue_after(self, st: AgentState, err_ts: float, delay: float, text: str,
                              from_screen: bool = False) -> None:
        await asyncio.sleep(delay)
        if st.last_working > err_ts or not st.idle or st.name not in self.agents or not self.active(st.name):
            return  # the turn restarted already (by someone, or by Claude itself when a plan limit lifts)
        why = f"after error: {text[:100]}"
        rot = self.cfg.codex_rotation
        if rot and self.cfg.agents[st.name].kind == "codex":
            if from_screen and self.cfg.mode("capacity") == "live" and \
                    codex_screen_capacity(await self.term.screen_text(st.name)) is None:
                log.info("%s: capacity error no longer on screen; not retrying", st.name)
                return
            if not await self.act.codex_switch_model(st.name, "capacity", rot, why=why) \
                    and self.cfg.mode("capacity") == "live":
                # the switch is optional; `continue` is what restarts the turn. Type it only into a clean prompt box
                screen = await self.term.screen_text(st.name)
                if composer_draft(screen, "codex") != "" or MODEL_MENU.search("\n".join(screen_lines(screen))):
                    self._post(st.project, f"{st.name}: couldn't switch models after \"{text}\", and its prompt box "
                                           "isn't clear; nothing typed. Owner notified.")
                    self._spawn(self.notifier.notify(f"agent-watcher: {st.name}",
                                                     "Model switch failed; see audit.log"), "notify")
                    return
                why += " (model switch failed; sending continue anyway)"
        await self.act.type(st.name, "capacity", T.CONTINUE, why=why)

    # ---- permissions -----------------------------------------------------------------------------

    async def _on_permission(self, st: AgentState, ev: Event, kind: str) -> None:
        if not self.active(st.name):
            return
        if st.project == LOCAL_PROJECT:  # no channel, so no GM to decide; the agent's own reviewer stands
            log.info("%s: %s not tracked (no project): %s", st.name, kind,
                     describe_action(ev.data.get("tool_name", ""), ev.data.get("tool_input") or {})[:200])
            return
        a = self.cfg.agents[st.name]
        tool_name, tool_input = ev.data.get("tool_name", ""), ev.data.get("tool_input") or {}
        desc = describe_action(tool_name, tool_input)
        if kind == "block":
            when, pid, thread = st.approved_blocks.pop(desc, (0, "", None))
            if self.now() - when < 600:  # the approved retry was refused: say so where the decision was made
                self._spawn(self.say(st.project, f"{st.name} was blocked again after the authorization: its reviewer "
                                     f"refused the retry ({clean(ev.data.get('reason', ''), 120) or 'no reason given'})."
                                     " Approving again won't change that; it needs another approach or "
                                     f"<@{self.cfg.owner_slack_id}>.", thread), "post")
                self.act.audit(st.name, "approvals_block", self.cfg.mode("approvals_block"), "REFUSED_AFTER_AUTH",
                               desc, pid)
                return
            if self.now() - st.recent_blocks.get(desc, 0) < 600:
                return
            st.recent_blocks[desc] = self.now()
        pr = self.policy.evaluate(a, tool_name, tool_input, ev.data.get("cwd", ""))
        reviewer = {"claude_auto_mode": "Claude auto mode", "codex_auto_review": "Codex auto-review"}.get(
            ev.data.get("reviewer", ""), "a permission dialog" if kind == "dialog" else "the reviewer")
        if st.name == self.gm(st.project):  # the GM doesn't approve itself
            if self.cfg.mode("gm_assess") == "off" or pr.verdict in (Verdict.OWNER, Verdict.REFUSE):
                self.act.audit(st.name, f"approvals_{kind}", self.cfg.mode(f"approvals_{kind}"), "GM_OWN", desc,
                               f"{pr.verdict.value}: {pr.rule}; left to the owner")
                return
            await self._gm_request(st, ev, kind, desc, reviewer)
            return
        p = Pending(self._new_id(), st.name, st.project, kind, desc, pr.rule,
                    owner_only=pr.verdict in (Verdict.OWNER, Verdict.REFUSE), created=self.now(),
                    session=st.session_id, full=full_command(tool_name, tool_input) or "")
        self.act.audit(st.name, f"approvals_{kind}", self.cfg.mode(f"approvals_{kind}"), f"POLICY_{pr.verdict.value}",
                       desc, pr.rule)
        if pr.verdict is Verdict.APPROVE:  # not posted: the audit line above is the record
            p.resolved = "approved"
            self.policy.record_approval(st.name)
            await self._execute(p, approve=True)
            return
        self.pending[p.id] = p
        self._save_state()
        reason = clean(ev.data.get("reason", ""), 300)
        head = f"[{self._qualified(p.id)}] {st.name} blocked by {reviewer}: {desc}."
        if reason:
            head += f" Reason: {reason.rstrip('.')}."
        for note in pr.notes:
            head += f" Note: {clean(note, 200)}."
        opinion = None
        if self.cfg.mode("assess") != "off":  # one post: the request with its second opinion, if that's quick
            opinion = self._spawn(self._assess(p, a, reviewer, reason, whole_action(tool_name, tool_input)),
                                  f"assess:{p.id}")
            done, _ = await asyncio.wait({opinion}, timeout=self.cfg.assess.wait_s)
            if done:
                text, opinion = opinion.result(), None
                if text and self.cfg.mode("assess") == "live":
                    head += f" {self._opinion_line(text)}"
        p.thread_ts = await self._post_pending(p, head)
        self._save_state()  # with its thread, so a reply there still decides it after a restart
        if opinion is not None:
            self._spawn(self._late_opinion(p, opinion), f"assess-late:{p.id}")
        if pr.verdict is Verdict.REFUSE and kind == "dialog":
            done = await self._execute(p, approve=False)
            told = await self._after_denial(p, "rule", pr.rule, "only the owner can override this rule")
            await self.say(p.project, f"Refused by rule; {done}{told}.", p.thread_ts)
        if pr.verdict is Verdict.GM:
            p.reminder = self._spawn(self._remind(p), f"remind:{p.id}")
        elif pr.verdict is Verdict.OWNER:
            await self.notifier.notify(f"agent-watcher: {st.name}", f"Needs your decision: {desc[:120]}")

    async def _gm_request(self, st: AgentState, ev: Event, kind: str, desc: str, reviewer: str) -> None:
        """The GM's own request: the second opinion rules. "Looks project-related" approves it; anything else (or
        no answer) leaves it to the owner, in the channel."""
        p = Pending(self._new_id(), st.name, st.project, kind, desc, "gm_own", owner_only=True, created=self.now(),
                    session=st.session_id,
                    full=full_command(ev.data.get("tool_name", ""), ev.data.get("tool_input") or {}) or "")
        for old in [q for q in self.pending.values() if q.rule == "gm_own" and q.agent == st.name
                    and q.desc == desc and not q.resolved]:  # asked again: this request is the live one
            await self._close_gm_request(old, f"superseded by {self._qualified(p.id)}, the same action asked again")
        reason = clean(ev.data.get("reason", ""), 300)
        mode = self.cfg.mode("gm_assess")
        text = await self._assess(p, self.cfg.agents[st.name], reviewer, reason,
                                  whole_action(ev.data.get("tool_name", ""), ev.data.get("tool_input") or {}))
        head = f"[{self._qualified(p.id)}] {st.name} (GM) blocked by {reviewer}: {desc}."
        if reason:
            head += f" Reason: {reason.rstrip('.')}."
        head += f" Second opinion ({self.cfg.assess.model}): " + \
            (text.rstrip(".") + "." if text else "no answer.")
        if text and text.lower().startswith("looks project-related"):
            if mode == "live":
                p.resolved = "approved"
                self.act.audit(st.name, f"approvals_{kind}", self.cfg.mode(f"approvals_{kind}"), "APPROVED", desc,
                               f"by the second opinion: {text}")
                done = await self._execute(p, approve=True)
                if self.cfg.mode(f"approvals_{kind}") != "live":
                    done += f" ({self.cfg.mode(f'approvals_{kind}')} mode: nothing typed)"
                p.thread_ts = await self.say(st.project, f"{head} Approved by the second opinion; {done}.")
                if kind == "block":  # a refused retry is reported in this thread
                    st.approved_blocks[desc] = (self.now(), p.id, p.thread_ts)
                return
            self.act.audit(st.name, "gm_assess", mode, "WOULD_APPROVE", desc, text)
        self.pending[p.id] = p
        await self._post_pending(p, head)
        self._save_state()
        await self.notifier.notify(f"agent-watcher: {st.name}", f"GM needs your decision: {desc[:120]}")

    async def _close_gm_request(self, p: Pending, why: str) -> None:
        """Close one of the GM's own requests that is waiting on the owner. The GM didn't wait: by now it has gone on
        (or will be blocked again if it still needs this), so a late approval would only type a stale grant."""
        p.resolved = "closed"
        self._save_state()
        self.act.audit(p.agent, f"approvals_{p.kind}", self.cfg.mode(f"approvals_{p.kind}"), "CLOSED", p.desc, why)
        await self.say(p.project, f"Closed: {why}. Nothing will be typed for this request.", p.thread_ts)

    async def _expire_gm_requests(self) -> None:
        limit = self.cfg.timing.gm_request_expiry_s
        for p in [q for q in self.pending.values() if q.rule == "gm_own" and not q.resolved
                  and self.now() - q.created >= limit]:
            await self._close_gm_request(p, f"expired: no decision within {round(limit / 60)} min")

    async def _assess(self, p: Pending, a, reviewer: str, reason: str, action: str) -> str | None:
        """A one-line second opinion from a small model: advisory, except on the GM's own requests. It gets the
        whole action: p.desc may be cut short."""
        text = await self.assessor(agent=p.agent, clone=str(a.clone), state=str(self.cfg.project_state_dir),
                                   reviewer=reviewer, reason=reason, action=action)
        if text:
            self.act.audit(p.agent, "assess", self.cfg.mode("assess"), "ASSESS", text, p.id)
        return text

    async def _check_logins(self) -> None:
        """Tell the GM about logins that are about to expire (LOGIN_WARN_H), have expired or are logged out (at once,
        then every LOGIN_EXPIRED_EVERY_H), and when that is over: the second opinion's, and each agent's."""
        if "live" in (self.cfg.mode("assess"), self.cfg.mode("gm_assess")):
            projects = self.channel.projects()
            await self._check_login(
                "second opinion", "the second opinion's Claude login", await self.opinion_login.login(),
                self.opinion_login.login_command(), [p for p in projects if self.in_project(p)] or list(projects),
                "Until it is renewed, your own blocked requests go to the owner and other agents' requests get no "
                "second opinion.")
        for name, st in list(self.agents.items()):
            if st.status is not Status.MANAGED or st.busy() or not self.active(name):
                continue
            kind = self.cfg.agents[name].kind
            login = await self.agent_login(kind, st.home)
            if self.agents.get(name) is st:  # still here after the read
                await self._check_login(name, f"{name}'s {LOGIN_NAMES[kind]} login", login,
                                        login_command(kind, st.home), [st.project],
                                        "It can't work until it is logged in again.", agent=name)

    async def _check_login(self, key: str, what: str, login: Login | None, command: str, projects: list[str],
                           effect: str, agent: str = "") -> None:
        """Post what is new about one login. After a gap, such as the watcher being down, only the latest warning is
        posted. The GM may not be able to read about its own login, so that also goes to the owner."""
        if login is None:
            return  # logged; not known to be a login problem
        now, told = self.now(), self.login_told.get(key) or {}
        left = login.expires_at - now if login.expires_at else None
        expired = not login.ok or (left is not None and left <= 0)
        step = 0 if expired else min((h for h in LOGIN_WARN_H if left is not None and left <= h * 3600), default=None)
        until = f" until {fmt_when(login.expires_at, now)}" if login.expires_at else ""
        renewed = bool(told) and not expired and (
            told["step"] == 0 or left is None or login.expires_at > (told["expires_at"] or 0) + 600)
        if renewed:
            text = f"{what} has been renewed: it is good{until}."
        elif step is None:
            return
        elif told and (step > told["step"] or (step == told["step"] and (
                step or now - told["when"] < LOGIN_EXPIRED_EVERY_H * 3600 - 30))):
            return  # said already
        else:
            if expired:
                text = f"{what} has expired or is logged out. {effect}"
            else:
                hours = round(left / 3600)
                span = f"{hours} hour{'s' if hours != 1 else ''}" if left >= 3000 else f"{max(1, round(left / 60))} min"
                text = f"{what} expires in about {span} ({fmt_when(login.expires_at, now)})."
        posted = []
        for p in projects:
            own = bool(agent) and agent == self.gm(p)
            ask = "" if renewed else f" {'Please' if own else 'Please ask the owner to'} run this on " \
                                     f"{socket.gethostname()}, where {self.channel.name} runs: `{command}`"
            to = f"<@{self.cfg.owner_slack_id}>, about the GM" if own else f"For {self.gm(p) or 'the GM'}"
            posted.append(await self.say(p, f"{to}: {text}{ask}"))
            if own and posted[-1]:
                self._spawn(self.notifier.notify(f"agent-watcher: {agent}", f"The GM: {text}{ask}"), "notify")
        if any(posted):  # else try again at the next check
            if step is None:
                self.login_told.pop(key, None)
            else:
                self.login_told[key] = {"expires_at": login.expires_at, "step": step, "when": now}
            self._save_state()

    def _opinion_line(self, text: str) -> str:
        return f"Second opinion ({self.cfg.assess.model}, advisory): {text.rstrip('.')}."

    async def _late_opinion(self, p: Pending, task: asyncio.Task) -> None:
        """An opinion that missed the request's post goes in its thread."""
        text = await task
        if text and self.cfg.mode("assess") == "live" and not p.resolved:
            await self.say(p.project, self._opinion_line(text), p.thread_ts)

    async def _post_pending(self, p: Pending, head: str | None = None) -> str | None:
        head = head or f"[{self._qualified(p.id)}] still pending for {p.agent}: {p.desc}."
        if p.owner_only and p.rule.startswith("refuse"):
            tail = f" Refused by rule ({p.rule}). Only <@{self.cfg.owner_slack_id}> can override: reply `approve`."
        elif p.owner_only:
            tail = f" Owner-only ({p.rule}): <@{self.cfg.owner_slack_id}>, reply `approve` or `deny` in this thread."
        else:
            tail = " Reply `approve` or `deny` in this thread."
            if p.kind == "dialog" and p.agent in self.cfg.agents and self.cfg.agents[p.agent].kind == "claude":
                tail += " Urgent: Claude Code denies an unanswered `rm` safety dialog by itself after 2 minutes."
        parts = in_parts(p.full) if p.full else []
        if parts:
            tail += f" The command is cut short above: all of it is in this thread, in {len(parts)} " \
                    f"part{'s' if len(parts) > 1 else ''}. Read it to the end before deciding."
        ts = await self.say(p.project, head + tail)
        if ts:
            p.thread_ts = ts
            for i, part in enumerate(parts, 1):
                if not await self.say(p.project, f"Command, part {i} of {len(parts)}:\n{slack_code(part)}", ts):
                    await self.say(p.project, f"Part {i} of {len(parts)} couldn't be posted, so the command shown here "
                                              "is incomplete.", ts)
        return ts

    async def _remind(self, p: Pending) -> None:
        await asyncio.sleep(self.cfg.timing.gm_answer_timeout_s)
        if p.resolved:
            return
        await self.say(p.project, f"No answer after {round(self.cfg.timing.gm_answer_timeout_s / 60)} min; "
                                  f"<@{self.cfg.owner_slack_id}> notified.", p.thread_ts)
        await self.notifier.notify(f"agent-watcher: {p.agent}", f"Unanswered: {p.desc[:120]}")

    async def _decide(self, p: Pending, approve: bool, sender: str, tier: Tier, note: str) -> None:
        if p.resolved:
            await self.say(p.project, f"Already {p.resolved}.", p.thread_ts)
            return
        if p.owner_only and tier is not Tier.OWNER:
            await self.say(p.project, f"Only <@{self.cfg.owner_slack_id}> can decide this one.", p.thread_ts)
            return
        p.resolved = "approved" if approve else "denied"
        self._save_state()
        if approve and p.kind == "block" and p.agent in self.agents:
            self.agents[p.agent].approved_blocks[p.desc] = (self.now(), p.id, p.thread_ts)
        if p.reminder:
            p.reminder.cancel()
        if approve:
            self.policy.record_approval(p.agent)
        self.act.audit(p.agent, f"approvals_{p.kind}", self.cfg.mode(f"approvals_{p.kind}"),
                       "APPROVED" if approve else "DENIED", p.desc, f"by {sender}: {note}")
        if not await self._same_session(p.agent, p.session):
            p.resolved = "closed"
            await self.say(p.project, f"Closed: {p.agent} has restarted since this was posted, so nothing will be "
                                      f"typed. If it still needs this, it will be blocked again.", p.thread_ts)
            return
        done = await self._execute(p, approve)
        what = done if approve or p.kind == "dialog" else "the block stands"
        if not approve and p.kind == "dialog":
            what += await self._after_denial(p, "owner" if tier is Tier.OWNER else "other", sender, note)
        if self.cfg.mode(f"approvals_{p.kind}") != "live":
            what += f" ({self.cfg.mode(f'approvals_{p.kind}')} mode: nothing typed)"
        await self.say(p.project, f"{'Approved' if approve else 'Denied'} by {sender}; {what}.", p.thread_ts)

    async def _execute(self, p: Pending, approve: bool) -> str:
        st = self.agents[p.agent]
        if p.kind == "block":
            if approve:
                st.pending_auth.append((p.session, p.desc))
                if await self._flush_auth(st, now=True):
                    return "authorization submitted; the agent reads it at its next tool call or when its turn ends"
                self._spawn(self._flush_auth_later(st), f"auth:{st.name}")
                return "authorization will be typed when the agent is idle"
            return ""
        # dialog: only press a key when the dialog is really on screen
        rx = re.compile(self.cfg.keys[self.cfg.agents[p.agent].kind].dialog_regex)
        for _ in range(10):
            if rx.search("\n".join(screen_lines(await self.term.screen_text(p.agent)))):  # NULs as spaces
                break
            await asyncio.sleep(0.5)
        else:
            self.act.audit(p.agent, "approvals_dialog", self.cfg.mode("approvals_dialog"), "SKIP", p.desc,
                           "dialog not visible on screen")
            return "the dialog was no longer on screen (already answered?)"
        p.pressed = await self.act.press(p.agent, "approvals_dialog", "allow" if approve else "deny", p.id)
        return "pressed " + ("Allow" if approve else "Deny") + " in the terminal"

    async def _after_denial(self, p: Pending, how: str, who: str = "", reason: str = "") -> str:
        """After a Claude agent's dialog ended without approval: tell it what happened and to carry on (denied in the
        dialog, Claude Code tells it to stop and wait for the user), and watch that it does. For the thread."""
        st = self.agents.get(p.agent)
        if st is None or self.cfg.agents[p.agent].kind != "claude" or not (p.pressed or how == "timeout"):
            return ""
        t0 = self.now()
        problem = await self.act.tell_denied(p.agent, "approvals_dialog", denial_text(p.id, how, who, reason), p.id)
        if self.cfg.mode("approvals_dialog") != "live":
            return ""
        self._spawn(self._watch_denied(st, p, t0), f"denied:{p.id}")
        return f"; {problem}, so it was not told to carry on" if problem else "; told it to carry on with other work"

    async def _watch_denied(self, st: AgentState, p: Pending, since: float) -> None:
        """Report the agent, once, if it hasn't called a tool `denial_stall_s` after a denial and is idle. Talk alone
        ("I'm still waiting for you") isn't activity. It is never restarted from here."""
        limit = self.cfg.timing.denial_stall_s
        while await self._same_session(p.agent, p.session) and self.agents.get(p.agent) is st and not st.busy():
            if st.last_tool > since:
                return
            if self.now() - since >= limit:
                try:
                    idle = await self.act.screen_idle(p.agent)
                except RuntimeError:
                    idle = False
                if idle:
                    self.act.audit(p.agent, "approvals_dialog", self.cfg.mode("approvals_dialog"), "STALLED", p.desc, p.id)
                    await self.say(p.project, f"{p.agent} stalled after denial: it is idle and has called no tool for "
                                              f"{round((self.now() - since) / 60)} min since {p.id} was denied. If it "
                                              f"has work to do, post `restart {p.agent}`.", p.thread_ts)
                    return
            await asyncio.sleep(min(5.0, limit / 4))

    async def _on_auto_denied(self, st: AgentState, ev: Event) -> None:
        """Claude Code denied a request by itself, its dialog unanswered: close it, and tell the agent."""
        asked = describe_action(ev.data["tool_name"], ev.data["tool_input"]) if ev.data.get("tool_name") else None
        p = next((q for q in self.pending.values() if q.agent == st.name and q.kind == "dialog" and not q.resolved
                  and q.session == st.session_id and asked in (None, q.desc)), None)
        if p is None or not self.active(st.name):
            return
        p.resolved = "denied by Claude Code, unanswered"
        if p.reminder:
            p.reminder.cancel()
        self._save_state()
        self.act.audit(p.agent, "approvals_dialog", self.cfg.mode("approvals_dialog"), "AUTO_DENIED", p.desc, p.id)
        told = await self._after_denial(p, "timeout")
        await self.say(p.project, f"Closed: nobody answered in time, so Claude Code denied it by itself{told}.",
                       p.thread_ts)

    async def _grant(self, st: AgentState, actions: list[str], sender: str) -> str:
        """Type a GM or owner grant into the agent: now if its prompt box allows, else once it is idle."""
        why = f"grant by {sender}"
        if await self.act.type_now(st.name, "approvals_block", T.GRANT, actions=actions, why=why):
            return "submitted; the agent reads it at its next tool call or when its turn ends"
        session = st.session_id

        async def later() -> None:
            await self._wait_idle(st.name, self.cfg.timing.idle_wait_max_s)
            if await self._same_session(st.name, session):
                await self.act.type(st.name, "approvals_block", T.GRANT, actions=actions, why=why)
        self._spawn(later(), f"grant:{st.name}")
        return "it will be typed when the agent is idle"

    async def _flush_auth_later(self, st: AgentState) -> None:
        await self._wait_idle(st.name, self.cfg.timing.idle_wait_max_s)
        await self._flush_auth(st)

    async def _flush_auth(self, st: AgentState, now: bool = False) -> bool:
        """Type the approved authorizations. now: submit mid-turn if the prompt box allows it, else leave them
        queued (False) for the next idle."""
        if not st.pending_auth or st.name not in self.agents:
            return False
        queued, st.pending_auth = st.pending_auth, []
        current = [(sid, desc) for sid, desc in queued if await self._same_session(st.name, sid)]
        if not current:
            return True
        actions = [desc for _, desc in current]
        if now:
            if await self.act.type_now(st.name, "approvals_block", T.AUTH, actions=actions, why="block approved"):
                return True
            st.pending_auth = current + st.pending_auth
            return False
        await self.act.type(st.name, "approvals_block", T.AUTH, actions=actions, why="block approved")
        return True

    async def _same_session(self, agent: str, session: str | None) -> bool:
        """Is the agent still in `session`? Rescans first, since a restart outside the watcher shows up only there."""
        if self.refresh:
            try:
                await self.refresh()
            except Exception:  # noqa: BLE001 - a failed scan must not let a decision through
                log.exception("discovery scan before typing a decision")
                return False
        st = self.agents.get(agent)
        return st is not None and session is not None and st.session_id == session

    def _retire_session(self, st: AgentState, why: str, keep: str | None = None) -> None:
        """An agent's session is over: close its open requests (except session `keep`'s) and drop approvals not
        yet typed."""
        st.pending_auth.clear()
        for p in self.pending.values():
            if p.agent == st.name and not p.resolved and not (keep and p.session == keep):
                p.resolved = "closed"
                if p.reminder:
                    p.reminder.cancel()
                self._spawn(self.say(p.project, f"Closed: {why}, so nothing will be typed for this request.",
                                     p.thread_ts), f"close:{p.id}")
        self._save_state()

    # ---- context and compactions (tracked, not posted) --------------------------------------------

    def _on_compaction(self, st: AgentState, ev: Event) -> None:
        d = ev.data
        if d.get("baseline"):
            st.compactions = d.get("count") or 0
            st.compaction_floor, st.awaiting_floor = None, False
            if d.get("started_at"):
                st.launched_at = st.launched_at or d["started_at"]
            return
        st.compactions = d.get("count") or st.compactions + 1
        st.context_reported.clear()
        kind = self._kind(st)
        window = st.context_window or {"claude": self.cfg.claude_context_window,
                                       "agy": self.cfg.agy_context_window}.get(kind, 0)
        if d.get("post") and window:
            st.compaction_floor = round(100 * d["post"] / window)
        else:
            st.awaiting_floor = True
        self.cycle_compactions[st.name] = self.cycle_compactions.get(st.name, 0) + 1
        self._save_state()
        self._log_compaction({"ts": ev.ts, "agent": st.name, "kind": kind, "project": st.project,
                              "count": st.compactions, "pre": d.get("pre"), "post": d.get("post"),
                              "trigger": d.get("trigger")})

    def _kind(self, st: AgentState) -> str:
        a = self.cfg.agents.get(st.name)
        return a.kind if a else kind_from_name(st.name)

    def _log_compaction(self, rec: dict) -> None:
        try:
            self.compaction_log.parent.mkdir(parents=True, exist_ok=True)
            with self.compaction_log.open("a") as f:
                f.write(json.dumps(rec) + "\n")
        except OSError as e:
            log.warning("compaction log: %s", e)

    def _check_compaction_cycle(self) -> None:
        """At each cohort-schedule boundary, log the cycle's compactions by kind and agent, then start a new one."""
        now = self.now()
        if not self.cycle_end:
            self.cycle_start, self.cycle_end = now, self._next_cohort_time(now)
            self._save_state()
            return
        if now < self.cycle_end:
            return
        by_kind: dict[str, int] = {}
        for name, n in self.cycle_compactions.items():
            k = self.cfg.agents[name].kind if name in self.cfg.agents else kind_from_name(name)
            by_kind[k] = by_kind.get(k, 0) + n
        summary = {"cycle_start": self.cycle_start, "cycle_end": self.cycle_end, "by_kind": by_kind,
                   "by_agent": dict(sorted(self.cycle_compactions.items()))}
        self._log_compaction(summary)
        log.info("compaction cycle %s-%s: %s", _hhmm(self.cycle_start), _hhmm(self.cycle_end), by_kind or "none")
        self.cycle_start, self.cycle_end = self.cycle_end, self._next_cohort_time(now)
        self.cycle_compactions = {}
        self._save_state()

    def _on_context(self, st: AgentState, ev: Event) -> None:
        st.context_tokens, st.context_window = ev.data.get("tokens") or 0, ev.data.get("window") or 0
        pct = st.context_pct()
        if pct is None:
            return
        if st.awaiting_floor and not ev.data.get("baseline"):
            st.compaction_floor, st.awaiting_floor = pct, False
        if ev.data.get("baseline"):
            st.context_reported = {m for m in self.cfg.context_report_pct if pct >= m}
            return
        crossed = [m for m in self.cfg.context_report_pct if pct >= m and m not in st.context_reported]
        if pct < min(self.cfg.context_report_pct, default=100):
            st.context_reported.clear()
        if crossed:
            st.context_reported.update(crossed)
            self._post(st.project, f"{st.name} context at {pct}% ({_k(st.context_tokens)}/{_k(st.context_window)}); "
                                   f"{st.compactions} compactions since {_hhmm(st.launched_at)}.")

    # ---- safety ----------------------------------------------------------------------------------

    def _on_safety(self, st: AgentState, ev: Event) -> None:
        st.idle, st.last_error = True, ev.ts
        st.safety_flags.append(ev.ts)
        t = self.cfg.timing
        recent = [f for f in st.safety_flags if f > max(ev.ts - t.cant_continue_window_s, st.last_good_turn)]
        rot = self.cfg.codex_cyber
        codex_block = ev.data.get("error") == "cyber_policy" and self.cfg.agents[st.name].kind == "codex" \
            and self.active(st.name) and not (st.retry_task and not st.retry_task.done())
        first_codex_block = codex_block and len(recent) == 1
        access = self.cfg.has_cyber_model(st.name)
        on_cyber = st.name in self.cyber_return  # already switched: a block now is Codex asking to turn Daybreak on
        switch = access and (first_codex_block or (codex_block and on_cyber))
        # No access to the [codex_cyber] model: the session can't get past the block, so it hands off and the GM
        # restarts it. Outside a project there is no GM; that is left to the owner below.
        reset = first_codex_block and not access and st.project != LOCAL_PROJECT
        live = self.cfg.mode("cyber_switch") == "live"
        then = ""
        if switch and live and on_cyber:
            then = (f" It's on {rot.model} already: if Codex asks, Daybreak is turned on and the turn retried; if not, "
                    f"it can't get past this and is asked to sync for a restart.")
        elif switch and live:
            then = (f" Switching it to {rot.model} and retrying the turn in the next "
                    f"{max(1, round(t.capacity_first_delay_s))} seconds, so don't reassign its work.")
        elif reset and live:
            then = (f" It has no access to {rot.model if rot else 'a cybersecurity model'}, so it is being asked to "
                    f"tell the GM, sync, prepare for restart, and say when it is ready. GM: then "
                    f"`restart {st.name}`.")
        self._post(st.project, f"{st.name}: turn refused by a safety review "
                               f"(\"{clean(ev.data.get('text', ''), 160)}\"), {len(recent)} without a successful turn."
                               + then)
        if switch:
            st.retry_task = self._spawn(self._cyber_switch(st, ev.ts, rot), f"cyber:{st.name}")
            return
        if reset:
            st.retry_task = self._spawn(self._cyber_reset(st, ev.ts), f"cyber-reset:{st.name}")
            return
        if st.project == LOCAL_PROJECT:  # no project to restart into: leave it to the owner
            why = ("again after switching models" if len(recent) > 1 else
                   f"no access to {rot.model}" if rot else "no [codex_cyber] model to switch to")
            self._tell(st, f"Stopped by a cybersecurity block ({why}). It needs you.")
            return
        if len(recent) >= t.cant_continue_flags:
            self._start_cant_continue(st, hard=False, why=f"{len(recent)} safety refusals without a successful turn")

    def _tell(self, st: AgentState, text: str) -> None:
        """The project's channel, or the owner for an agent that isn't in a project."""
        if st.project == LOCAL_PROJECT:
            self._spawn(self.notifier.notify(f"agent-watcher: {st.name}", text), "notify")
        else:
            self._post(st.project, f"{st.name}: {text}")

    async def _cyber_switch(self, st: AgentState, err_ts: float, rot: ModelRotation) -> None:
        """Retry a Codex turn stopped by a cyber block on [codex_cyber]; the next good turn switches it back."""
        await asyncio.sleep(self.cfg.timing.capacity_first_delay_s)
        if st.last_working > err_ts or st.name not in self.agents or not self.active(st.name):
            return  # someone already restarted the turn
        behavior, live = "cyber_switch", self.cfg.mode("cyber_switch") == "live"
        # Blocked while Daybreak is off (even on Daybreak Blue), Codex asks to turn it on; that replaces the prompt box.
        if await self.act.daybreak_dialog_showing(st.name):
            if await self.act.codex_enable_daybreak(st.name, behavior, why="cybersecurity block"):
                await self.act.type(st.name, behavior, T.CONTINUE_CYBER, why="cybersecurity block, Daybreak on")
                if live:
                    self._tell(st, "Cybersecurity block: turned Daybreak on and asked it to continue.")
            elif live:
                self._tell(st, "Cybersecurity block: Codex asked to turn Daybreak on, and answering it failed; "
                               "nothing more typed. It needs you.")
            return
        if st.name in self.cyber_return:  # on the cyber model with Daybreak on, and blocked anyway: unrecoverable
            # ("Some cybersecurity requests are still limited, even when Daybreak is on"). Same hand-off as an agent
            # without access: tell the GM, sync, prepare for restart; the relaunch starts on the regular model.
            if st.project == LOCAL_PROJECT:  # no GM to restart it: the owner decides
                if live:
                    self._tell(st, f"Cybersecurity block again on {rot.model}; nothing typed. It needs you.")
                return
            if await self.act.type(st.name, behavior, T.CYBER_RESET, why=f"cybersecurity block on {rot.model}"):
                self._tell(st, f"blocked again on {rot.model} with Daybreak on, which it can't get past; asked to tell "
                               f"the GM, sync and prepare for restart. GM: then `restart {st.name}` (it restarts on "
                               f"{self.cyber_return[st.name]}).")
            return
        before = codex_status_model(await self.term.screen_text(st.name)) if self.term.bound(st.name) else None
        switched = await self.act.codex_switch_model(st.name, behavior, rot, why="cybersecurity block")
        if not switched and live:
            self._tell(st, f"Cybersecurity block, and the switch to {rot.model} failed; nothing typed. It needs you.")
            return
        if switched and before != rot.model:
            regular = self.cfg.codex_rotation.model if self.cfg.codex_rotation else None
            if back := before or regular:
                self.cyber_return[st.name] = back
                self._save_state()
        await self.act.type(st.name, behavior, T.CONTINUE_CYBER, why="cybersecurity block")
        if live:
            back = self.cyber_return.get(st.name)
            self._tell(st, f"Cybersecurity block: switched to {rot.model} and asked it to continue"
                           + (f"; it goes back to {back} after a successful turn." if back else "."))

    async def _cyber_reset(self, st: AgentState, err_ts: float) -> None:
        """A Codex cyber block on an agent without access to [codex_cyber]: ask it to tell the GM, sync and prepare
        for restart. The GM restarts it once it says it's ready."""
        await asyncio.sleep(self.cfg.timing.capacity_first_delay_s)
        if st.last_working > err_ts or st.name not in self.agents or not self.active(st.name):
            return  # someone already restarted the turn
        if await self.act.type(st.name, "cyber_switch", T.CYBER_RESET, why="cybersecurity block, no cyber model"):
            self._tell(st, "asked to tell the GM it can't recover from the cybersecurity block, sync and prepare "
                           "for restart.")

    def _codex_launch_defaults(self, st: AgentState, behavior: str) -> None:
        """Before a Codex relaunch: the new session starts on its regular model with Daybreak off, as a cyber switch
        is for one session only. In the home's config.toml, `daybreak = true` goes to false (on GPT-6.2-Sol it makes
        Codex refuse the first turn: "Daybreak support ... could not be confirmed"), and a default model left on the
        cyber model goes back to the one the session came from (else [codex_capacity] model)."""
        back = self.cyber_return.pop(st.name, None)
        self._save_state()
        path = self.cfg.agents[st.name].config_dir / "config.toml"
        try:
            text = path.read_text()
        except OSError:
            return
        new, changed = text, []
        if re.search(r"(?m)^daybreak\s*=\s*true\s*$", new):
            new = re.sub(r"(?m)^daybreak\s*=\s*true\s*$", "daybreak = false", new)
            changed.append("daybreak = false")
        regular = back or (self.cfg.codex_rotation.model if self.cfg.codex_rotation else None)
        cyber = self.cfg.codex_cyber.model if self.cfg.codex_cyber else None
        m = re.search(r'(?m)^model\s*=\s*"([^"]*)"\s*$', new)
        # Daybreak Blue is "gpt-daybreak-blue-latest" in config.toml, so match on "daybreak" as well as the label
        on_cyber_model = m and ("daybreak" in m.group(1).lower() or (cyber and m.group(1) == _model_slug(cyber)))
        if on_cyber_model and regular:
            slug = _model_slug(regular)
            new = new[:m.start()] + f'model = "{slug}"' + new[m.end():]
            changed.append(f'model = "{slug}"')
        if not changed:
            return
        if self.cfg.mode(behavior) != "live":
            self.act.audit(st.name, behavior, self.cfg.mode(behavior), "LAUNCH_CONFIG", ", ".join(changed), str(path))
            return
        tmp = path.with_suffix(".toml.agent-watcher")
        tmp.write_text(new)
        os.replace(tmp, path)
        self.act.audit(st.name, behavior, "live", "LAUNCH_CONFIG", ", ".join(changed), str(path))

    # ---- the Codex background daemon (see codex_daemon) ---------------------------------------------

    def _daemon_check_due(self, st: AgentState) -> bool:
        task = self.daemon_tasks.get(st.name)
        return (self.cfg.agents[st.name].kind == "codex" and self.cfg.mode("daemon_update") != "off"
                and st.status is Status.MANAGED and st.phase is Phase.WORKING and not st.busy()
                and not (task and not task.done()) and self.now() >= self.daemon_next_check.get(st.name, 0))

    async def _check_daemon(self, st: AgentState) -> None:
        """Between restarts: report once when the home's daemon falls behind the CLI. Updating it would restart
        the daemon under a running turn, so that waits for the agent's next restart."""
        self.daemon_next_check[st.name] = self.now() + self.cfg.timing.daemon_check_s
        info = await self.codex_daemon.version(self.cfg.agents[st.name].config_dir)
        if info is None:
            return
        why = daemon_behind(info)
        if not why:
            self.daemon_posted.pop(st.name, None)
            return
        posted = self.daemon_posted.get(st.name, "")
        if posted == why or posted.startswith("failed:"):
            return  # reported already, or an update at a restart failed and was reported
        self.daemon_posted[st.name] = why
        mode = self.cfg.mode("daemon_update")
        self.act.audit(st.name, "daemon_update", mode, "DAEMON_BEHIND", why, "periodic check")
        if mode == "live":
            self._tell(st, f"its background Codex daemon is behind the CLI ({why}). The watcher updates it at the "
                           f"agent's next restart.")

    async def _codex_daemon_sync(self, st: AgentState, project: str) -> None:
        """With the agent quit for a relaunch, nothing is using its home's daemon: bring it to the CLI's version
        (`codex app-server daemon update --from-cli -y`) so the new session doesn't start on an old one. A failure
        is reported once, and the relaunch goes ahead either way."""
        behavior, mode = "daemon_update", self.cfg.mode("daemon_update")
        if mode == "off":
            return
        home = self.cfg.agents[st.name].config_dir
        info = await self.codex_daemon.version(home)
        if info is None:
            self.act.audit(st.name, behavior, mode, "DAEMON_CHECK_FAILED", "`codex app-server daemon version` "
                           "failed or was unreadable", str(home))
            return
        why = daemon_behind(info)
        if not why:
            return
        if mode != "live":
            self.act.audit(st.name, behavior, mode, "DAEMON_UPDATE", why, str(home))
            return
        ok, detail = await self.codex_daemon.update(home, self.cfg.timing.daemon_update_timeout_s)
        after = await self.codex_daemon.version(home) if ok else None
        still = (daemon_behind(after) if after else "its versions couldn't be read afterwards") if ok else None
        if ok and not still:
            now_at = after.get("appServerVersion") or after.get("managedCodexVersion") or after.get("cliVersion")
            self.act.audit(st.name, behavior, mode, "DAEMON_UPDATE", f"{why} -> {now_at}", str(home))
            self.daemon_posted.pop(st.name, None)
            await self.say(project, f"{st.name}: updated its background Codex daemon to {now_at} ({why}).")
            return
        problem = detail if not ok else f"still behind after the update: {still}"
        self.act.audit(st.name, behavior, mode, "DAEMON_UPDATE_FAILED", problem, str(home))
        if self.daemon_posted.get(st.name) == f"failed:{why}":
            return  # reported already; it is tried again at each restart, quietly
        self.daemon_posted[st.name] = f"failed:{why}"
        await self.say(project, f"{st.name}: couldn't update its background Codex daemon ({why}): {problem}. "
                                f"Relaunching anyway; owner notified.")
        await self.notifier.notify(f"agent-watcher: {st.name}", f"Codex daemon update failed: {problem}"[:200])

    # ---- MCP servers that failed to start: pause, restart the daemon, resume ---------------------------

    def _mcp_check_due(self, st: AgentState) -> bool:
        task = self.mcp_tasks.get(st.name)
        return (self.cfg.agents[st.name].kind == "codex" and self.cfg.mode("mcp_restart") != "off"
                and st.status is Status.MANAGED and st.phase is Phase.WORKING and not st.busy()
                and self.active(st.name) and not self._cohort_running(st.project)
                and not (task and not task.done()) and self.now() >= self.mcp_next_check.get(st.name, 0))

    async def _check_mcp(self, st: AgentState) -> None:
        """An MCP server of the running daemon failed to start (Codex warns "MCP startup incomplete"): restart the
        daemon, with the agent paused. A failure soon after such a restart is reported once and left to the owner."""
        self.mcp_next_check[st.name] = self.now() + self.cfg.timing.mcp_check_s
        home = self.cfg.agents[st.name].config_dir
        started = await self.codex_daemon.started(home)
        if started is None or self.mcp_posted.get(st.name) == started:
            return  # no daemon to read about, or this daemon's failures were handled already
        failures = await self.codex_daemon.mcp_failures(home, max(started, self.mcp_restarted.get(st.name, 0)))
        if not failures or st.name not in self.agents or st.busy() or not self.active(st.name):
            return
        self.mcp_posted[st.name] = started
        servers = ", ".join(dict.fromkeys(f[1] for f in failures))
        error = clean(failures[-1][2], 200)
        behavior, mode = "mcp_restart", self.cfg.mode("mcp_restart")
        last = self.mcp_restarted.get(st.name, 0)
        if last and self.now() - last < self.cfg.timing.mcp_restart_cooldown_s:
            self.act.audit(st.name, behavior, mode, "MCP_STILL_FAILING", f"{servers}: {error}",
                           f"daemon restarted {_hhmm(last)}")
            if mode == "live":
                self._tell(st, f"MCP server {servers} failed to start again ({error}) after its background Codex "
                               f"server was restarted at {_hhmm(last)}. Not restarting it again; it needs the owner.")
                if st.project != LOCAL_PROJECT:  # _tell notified the owner already for a local agent
                    await self.notifier.notify(f"agent-watcher: {st.name}", f"MCP server {servers} still failing")
            return
        if mode != "live":
            self.act.audit(st.name, behavior, mode, "MCP_RESTART", f"{servers}: {error}", "MCP server failed to start")
            return
        st.flow = self._spawn(self._mcp_restart(st, servers, error), f"mcp-restart:{st.name}")

    def _said_since(self, st: AgentState, phrase: str, since: float) -> float | None:
        """When the agent last wrote `phrase`, at or after `since`; None if it hasn't."""
        return next((ts for ts, text in reversed(st.said) if ts >= since and phrase in text), None)

    async def _reconnected(self, name: str, timeout: float, steady: int = 3) -> bool:
        """After a daemon restart: the TUI shows its idle prompt box, not "Reconnecting to server…", on `steady`
        reads in a row `mcp_reconnect_step_s` apart. Right after the restart the old screen still looks idle, and a
        line submitted while it reconnects stays in the prompt box (codex-f, 2026-12-07). When it gives up ("Automatic
        reconnect timed out", codex-f1 the same day), Ctrl-R makes it try again."""
        retried = 0.0

        async def ready() -> bool:
            nonlocal retried
            text = "\n".join(screen_lines(await self.term.screen_text(name)))
            if CODEX_RECONNECT_FAILED.search(text) and not CODEX_RECONNECTING.search(text) \
                    and self.now() - retried > 10:  # it gave up reconnecting: ask it to try again
                log.info("%s: Codex gave up reconnecting; pressing Ctrl-R", name)
                retried = self.now()
                await self.term.send_raw(name, CTRL_R)
                return False
            return await self.act.screen_idle(name) and not CODEX_RECONNECTING.search(text) \
                and not CODEX_RECONNECT_FAILED.search(text)
        deadline, run = self.now() + timeout, 0
        while self.now() < deadline:
            run = run + 1 if await ready() else 0
            if run >= steady:
                return True
            await asyncio.sleep(self.cfg.timing.mcp_reconnect_step_s)
        return False

    async def _enter_until_sent(self, name: str, text: str, timeout: float) -> None:
        """Press Enter again while `text` is still in the prompt box, as Enter is lost while the TUI reconnects."""
        head = " ".join(text.split())[:40]
        deadline = self.now() + timeout
        while self.now() < deadline:
            draft = composer_draft(await self.term.screen_text(name), "codex")
            if not draft or not " ".join(draft.split()).startswith(head):
                return
            if not CODEX_RECONNECTING.search("\n".join(screen_lines(await self.term.screen_text(name)))):
                log.info("%s: the resume line is still in the prompt box; pressing Enter again", name)
                await self.term.send_raw(name, "\r")
            await asyncio.sleep(2 * self.cfg.timing.mcp_reconnect_step_s)
        log.warning("%s: the resume line is still in the prompt box", name)

    async def _mcp_restart(self, st: AgentState, servers: str, error: str) -> None:
        """Ask the agent to pause and end its turn saying NOW PAUSED; restart its daemon (`codex app-server daemon
        restart`), which the TUI reconnects to in the same session; ask it to resume and say NOW RESUMED. If it
        doesn't, the GM is told it is stuck and the owner is notified."""
        name, behavior, t = st.name, "mcp_restart", self.cfg.timing
        home = self.cfg.agents[name].config_dir
        why = f"MCP server {servers} failed to start"
        self.mcp_restarted[name] = self.now()
        self._tell(st, f"MCP server {servers} failed to start ({error}). Asking it to pause, then restarting its "
                       f"background Codex server.")
        asked = self.now()
        typed = await self.act.type_now(name, behavior, T.MCP_PAUSE, why=why)
        if not typed and await self._wait_idle(name, t.mcp_pause_timeout_s):
            typed = await self.act.type(name, behavior, T.MCP_PAUSE, why=why)
        if not typed:
            self._tell(st, "couldn't ask it to pause (its prompt box wasn't free), so its background server was not "
                           "restarted. It needs the owner.")
            await self.notifier.notify(f"agent-watcher: {name}", "MCP restart: couldn't ask it to pause")
            return

        def paused() -> bool:  # NOW PAUSED, and the turn it said it in has ended
            said = self._said_since(st, "NOW PAUSED", asked)
            return said is not None and st.idle and st.last_idle >= said

        mins = round(t.mcp_pause_timeout_s / 60)
        if not await self.wait_until(paused, t.mcp_pause_timeout_s):
            self.act.audit(name, behavior, "live", "MCP_NOT_PAUSED", servers, f"no NOW PAUSED in {mins} min")
            self._tell(st, f"it didn't say NOW PAUSED within {mins} minutes, so its background server was not "
                           f"restarted. It needs the owner.")
            await self.notifier.notify(f"agent-watcher: {name}", "MCP restart: it didn't pause")
            return
        ok, detail = await self.codex_daemon.restart(home, t.daemon_restart_timeout_s)
        self.act.audit(name, behavior, "live", "DAEMON_RESTART" if ok else "DAEMON_RESTART_FAILED", detail, why)
        if not ok:
            self._tell(st, f"couldn't restart its background Codex server ({detail}); asking it to resume anyway.")
            await self.notifier.notify(f"agent-watcher: {name}", f"Codex daemon restart failed: {detail}"[:200])
        if not await self._reconnected(name, t.mcp_reconnect_timeout_s):
            shot = await self.act.save_screen(name, "not reconnected after the daemon restart")
            log.warning("%s: not reconnected after the daemon restart (screen: %s)", name, shot or "not saved")
        resumed_at = self.now()
        typed = await self.act.type(name, behavior, T.MCP_RESUME, why="background Codex server restarted")
        if typed:
            await self._enter_until_sent(name, render(T.MCP_RESUME), t.mcp_reconnect_timeout_s)
        mins = round(t.mcp_resume_timeout_s / 60)
        if not typed or not await self.wait_until(
                lambda: self._said_since(st, "NOW RESUMED", resumed_at) is not None, t.mcp_resume_timeout_s):
            self.act.audit(name, behavior, "live", "MCP_NOT_RESUMED", servers,
                           f"no NOW RESUMED in {mins} min" if typed else "resume prompt not typed")
            gm = self.gm(st.project) if st.project != LOCAL_PROJECT else None
            self._tell(st, f"is stuck: it didn't say NOW RESUMED after its background Codex server was restarted. "
                           f"{f'GM ({gm}): ' if gm else ''}it needs the owner to resume it by hand.")
            if st.project != LOCAL_PROJECT:
                await self.notifier.notify(f"agent-watcher: {name}", "Stuck after the MCP daemon restart; resume it")
            return
        self.act.audit(name, behavior, "live", "MCP_RESUMED", servers, why)
        self._tell(st, f"restarted its background Codex server for MCP server {servers}; it resumed work.")

    async def _cyber_switch_back(self, st: AgentState) -> None:
        """A good turn on [codex_cyber]: back to the model it had before the block, at the session's effort."""
        back = self.cyber_return.pop(st.name, None)
        self._save_state()
        if not back or st.name not in self.agents or not self.active(st.name):
            return
        rot = ModelRotation(back, [], self.cfg.codex_cyber.confirm_key if self.cfg.codex_cyber else "s")
        if await self.act.codex_switch_model(st.name, "cyber_switch", rot, why="successful turn after a cyber block"):
            self._tell(st, f"Switched back to {back} after a successful turn.")
        elif self.cfg.mode("cyber_switch") == "live":
            self._tell(st, f"Could not switch back to {back}; it is still on the cybersecurity model.")

    def _cohort_running(self, project: str) -> bool:
        f = self.cohort_flow.get(project)
        return f is not None and not f.done()

    def _start_cant_continue(self, st: AgentState, hard: bool, why: str) -> None:
        if st.busy() or not self.active(st.name) or self._cohort_running(st.project):
            return
        st.flow = self._spawn(self._cant_continue(st, hard, why), f"recover:{st.name}")

    async def _cant_continue(self, st: AgentState, hard: bool, why: str) -> None:
        behavior = "cant_continue"
        if self.cfg.mode(behavior) != "live":
            self.act.audit(st.name, behavior, self.cfg.mode(behavior), "RECOVER", why)
            return
        project = st.project
        try:
            if not hard:
                await self.say(project, f"{st.name} can't continue ({why}); asking it to sync carefully, then "
                                        f"restarting.")
                t0 = self.now()
                await self.act.type(st.name, behavior, T.SYNC_CAREFUL, why=why)
                await self.wait_until(lambda: st.last_idle > t0, self.cfg.timing.careful_sync_timeout_s)
            else:
                await self.say(project, f"{st.name}: relaunching in a fresh session with the recovery prompt ({why}).")
            await self._exit_and_launch(st.name, behavior, project, recovery=True)
        finally:
            st.phase = Phase.WORKING

    # ---- restarts and moves ------------------------------------------------------------------------

    def request_restart(self, agent: str, why: str, project: str | None = None) -> str | None:
        """Restart `agent` into `project` (default: its current project; another project means a move)."""
        st = self.agents[agent]
        if st.busy():
            return f"{agent} is already restarting."
        if self._cohort_running(st.project):
            return "a cohort restart is in progress."
        if not self.active(agent):
            return f"{agent} is paused."
        st.flow = self._spawn(self._restart(agent, why, project or st.project), f"restart:{agent}")
        return None

    async def _restart(self, agent: str, why: str, project: str) -> None:
        st = self.agents[agent]
        src = st.project
        moving = project != src
        mode = self.cfg.mode("restart")
        verb = f"move {agent} to {project}" if moving else f"restart {agent}"
        if mode != "live":
            self.act.audit(agent, "restart", mode, "MOVE" if moving else "RESTART", f"{project}: {why}")
            await self.say(src, f"({mode}) would {verb}.")
            return
        try:
            if not (st.blocked_notified and await self.act.screen_blocked(agent)):  # stuck: it won't become idle
                await self._wait_idle(agent, self.cfg.timing.idle_wait_max_s)
            await self.say(src, f"{'Moving' if moving else 'Restarting'} {agent}"
                                f"{f' to {project}' if moving else ''} ({why}).")
            if moving:
                await self.say(project, f"{agent} is moving here from {src} ({why}).")
            ok = await self._exit_and_launch(agent, "restart", project, recovery=False)
            if ok is None:
                return  # not relaunched; it said why
            done = f"{agent} {'moved to ' + project if moving else 'restarted'}." if ok else \
                f"{agent} relaunched but hasn't joined {project} yet; owner notified."
            for p in dict.fromkeys([src, project]):
                await self.say(p, done)
        finally:
            st.phase = Phase.WORKING

    async def _exit_and_launch(self, agent: str, behavior: str, project: str, recovery: bool) -> bool | None:
        """Quit (see Actuator.quit), pre-launch, relaunch with the client's project startup prompt. Done when the
        new session registers there. False: relaunched but not back yet; None: not relaunched (already reported)."""
        st, t, a = self.agents[agent], self.cfg.timing, self.cfg.agents[agent]
        if (binary := await self.quarantined(a.kind)) is not None:  # before quitting: the running agent stays up
            self.act.audit(agent, behavior, self.cfg.mode(behavior), "QUARANTINED", binary, "relaunch skipped")
            await self.say(project, f"{agent}: not restarting. `{a.kind}` was updated and macOS still has it "
                                    f"quarantined ({binary}), so a relaunch would wait on a desktop dialog asking to "
                                    "allow it. Clear it (brew-maintenance does, after checking its signature) or run "
                                    f"`{a.kind}` once by hand, then restart again.")
            await self.notifier.notify(f"agent-watcher: {agent}", f"Restart skipped: {a.kind} is quarantined")
            return None
        st.phase = Phase.EXITING
        self._retire_session(st, "it is being restarted")
        if st.retry_task:
            st.retry_task.cancel()
        old_session = st.session_id

        async def agent_running() -> bool:
            job = (await self.term.job_name(agent) or "").lstrip("-")
            return job in a.process_names

        # looked up before quitting: a background session keeps running after /quit, which only detaches its terminal
        background = await self.claude_sessions.background_id(a.config_dir, old_session) if a.kind == "claude" else None
        quit_ok, how = await self.act.quit(agent, behavior, why="restart", stuck=st.blocked_notified)
        if not quit_ok:
            await self.say(project, f"{agent}: not restarting; couldn't quit it ({how}).")
            await self.notifier.notify(f"agent-watcher: {agent}", f"Restart stopped: couldn't quit ({how})")
            st.phase = Phase.WORKING
            return None
        if not await self._poll(agent_running, want=False, timeout=t.exit_timeout_s):
            shot = await self.act.save_screen(agent, "did not exit after the quit")
            await self.act.interrupt(agent, behavior, why=f"agent did not exit (screen: {shot or 'not saved'})")
            if not await self._poll(agent_running, want=False, timeout=t.exit_timeout_s):
                await self.notifier.notify(f"agent-watcher: {agent}", "Agent did not exit; restart stopped")
                return False
        if background:
            stopped, how = await self.claude_sessions.stop(a.config_dir, background)
            self.act.audit(agent, behavior, self.cfg.mode(behavior),
                           "BACKGROUND_STOP" if stopped else "BACKGROUND_STOP_FAILED", background, how)
            if not stopped:  # a relaunch would run two sessions of this agent
                await self.say(project, f"{agent}: not relaunched. Its background session {background} may still be "
                                        f"running; `claude stop {background}` failed ({how}).")
                await self.notifier.notify(f"agent-watcher: {agent}",
                                           f"Not relaunched: background session {background} didn't stop")
                st.phase = Phase.WORKING
                return None
        st.phase = Phase.LAUNCHING
        if a.kind == "codex":
            await self._codex_daemon_sync(st, project)
            self._codex_launch_defaults(st, behavior)
        await self.act.shell_pre_launch(agent, behavior)
        t1 = self.now()
        await self.act.shell_launch(agent, behavior, project, recovery=recovery)
        st.idle, st.capacity_tries, st.compactions = False, 0, 0
        st.safety_flags.clear()
        st.compaction_floor, st.awaiting_floor = None, False
        st.context_reported.clear()
        st.launched_at = t1
        joined = await self.wait_until(
            lambda: st.status is Status.MANAGED and st.project == project and st.session_id != old_session,
            t.online_timeout_s)
        if joined:  # its usage line is due now; attach() can't tell, since the new session is often seen (and its id
            st.usage.introduced, st.usage_since = False, self.now()  # taken) before it registers
        if not joined:
            await self.notifier.notify(f"agent-watcher: {agent}", f"Relaunched, but it hasn't joined {project}")
        st.last_restart = self.now()
        st.phase = Phase.WORKING
        return joined

    async def _poll(self, check, want: bool, timeout: float, every: float = 1.0) -> bool:
        deadline = self.now() + timeout
        while self.now() < deadline:
            if (await check()) == want:
                return True
            await asyncio.sleep(every)
        return (await check()) == want

    # ---- cohort restart (per project) ----------------------------------------------------------

    async def start_cohort(self, project: str, why: str, ask_gm: bool) -> str | None:
        """GM-host role: ask the project's GM to have the cohort sync (unless the GM itself asked)."""
        if not self.hosts_gm(project):
            return None  # another watcher hosts this project's GM
        gm = self.gm(project)
        mode = self.cfg.mode("cohort_restart")
        if mode != "live" or self.paused:
            self.act.audit(gm, "cohort_restart", mode, "COHORT_START", f"{project}: {why}")
            return f"({mode}) would start a cohort restart."
        if ask_gm:
            await self._wait_idle(gm, self.cfg.timing.idle_wait_max_s)
            await self.act.type(gm, "cohort_restart", T.SYNC_COHORT, why=why)
        await self.say(project, f"Cohort restart started ({why}). Waiting for the GM's `cohort ready`.")
        return None

    def on_cohort_ready(self, project: str, ts: float) -> None:
        self.cohort_ready_at[project] = ts
        if self._cohort_running(project):
            return
        self.cohort_flow[project] = self._spawn(self._cohort_restart(project, ts), f"cohort:{project}")

    async def _cohort_restart(self, project: str, ready_ts: float) -> None:
        mode = self.cfg.mode("cohort_restart")
        gm = self.gm(project)
        local = [n for n in self.in_project(project) if n != gm and self.term.bound(n) and self.active(n)]
        if mode != "live" or self.paused:
            self.act.audit(gm or "-", "cohort_restart", mode, "COHORT_RESTART", f"{project}: {', '.join(local)}")
            await self.say(project, f"({mode}) would restart {', '.join(local) or 'no agents'} for the cohort.")
            return
        t = self.cfg.timing
        for n in local:
            self.agents[n].phase = Phase.COHORT
        try:
            tasks = []
            for i, n in enumerate(local):
                tasks.append(self._spawn(self._exit_and_launch(n, "cohort_restart", project, recovery=False),
                                         f"cohort:{n}"))
                if i < len(local) - 1:
                    await asyncio.sleep(t.cohort_stagger_s)
            results = await asyncio.gather(*tasks, return_exceptions=True)
            ok = [n for n, r in zip(local, results) if r is True]
            failed = [n for n, r in zip(local, results) if r is not True]
            msg = f"cohort done: {self.channel.name} restarted {', '.join(ok) or 'none'}"
            if failed:
                msg += f"; failed: {', '.join(failed)}"
            await self.say(project, msg)
            if self.hosts_gm(project) and self.active(gm):
                peers = set(self.peers.get(project, {}))
                done = self.peer_done.setdefault(project, {})
                await self.wait_until(lambda: all(done.get(p, 0) >= ready_ts for p in peers), t.cohort_peer_timeout_s)
                self.agents[gm].phase = Phase.COHORT
                await self.say(project, f"Restarting the GM, {gm}, last.")
                gm_ok = await self._exit_and_launch(gm, "cohort_restart", project, recovery=False)
                await self.say(project, f"{gm} restarted." if gm_ok else f"{gm} restart failed; owner notified.")
        finally:
            for n in self.in_project(project):
                self.agents[n].phase = Phase.WORKING

    def _next_cohort_time(self, after: float) -> float:
        t = self.cfg.timing
        hh, mm = (int(x) for x in t.cohort_restart_anchor.split(":"))
        now = dt.datetime.fromtimestamp(after).astimezone()
        anchor = now.replace(hour=hh, minute=mm, second=0, microsecond=0) - dt.timedelta(days=1)
        step = dt.timedelta(hours=t.cohort_restart_every_h)
        while anchor.timestamp() <= after:
            anchor += step
        return anchor.timestamp()

    async def tick(self) -> None:
        """Once a minute: per-project schedules, GM changes, detached grace, the compaction cycle."""
        self._check_compaction_cycle()
        await self._expire_gm_requests()
        if self.now() >= self.login_next:
            self.login_next = self.now() + LOGIN_CHECK_S
            self._spawn(self._check_logins(), "logins")
        self._check_pace()
        self._save_state()  # with the latest usage readings
        for project in self.channel.projects():
            await self._check_gm_change(project)
            nxt = self.next_cohort_at.get(project, 0)
            if not nxt or nxt < self.now() - 3600:
                self.next_cohort_at[project] = self._next_cohort_time(self.now())
                self._save_state()
            elif self.now() >= nxt:
                self.next_cohort_at[project] = self._next_cohort_time(self.now())
                self._save_state()
                if self.cfg.timing.cohort_restart_scheduled and self.cfg.mode("cohort_restart") != "off" \
                        and self.hosts_gm(project):
                    await self.start_cohort(project, "scheduled", ask_gm=True)
        for st in list(self.agents.values()):
            if not st.usage.introduced:  # from the tick, so readings from every source have arrived
                self._usage_intro(st, force=self.now() - st.usage_since > self.cfg.usage_intro_wait_s)
            await self._check_usage_screen(st)
            await self._check_blocked_screen(st)
            if self._usage_due(st):
                st.usage_task = self._spawn(self._read_usage(st), f"usage:{st.name}")
            if self._daemon_check_due(st):
                self.daemon_tasks[st.name] = self._spawn(self._check_daemon(st), f"daemon:{st.name}")
            if self._mcp_check_due(st):
                self.mcp_tasks[st.name] = self._spawn(self._check_mcp(st), f"mcp:{st.name}")
        for name, st in list(self.agents.items()):
            if st.status is Status.DETACHED and not st.busy() and \
                    self.now() - st.detached_since > self.cfg.timing.detached_grace_s:
                self.drop(name, "its session left the project")

    async def scheduler(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001
                log.exception("scheduler tick failed")
            await asyncio.sleep(60)

    async def _check_gm_change(self, project: str) -> None:
        gm = self.gm(project)
        if gm and gm != self.last_gm.get(project) and self.channel.ready(project):
            await self.channel.invite(project, gm)
            open_items = [p for p in self.pending.values() if p.project == project and not p.resolved]
            await self.say(project, f"The GM is now {gm}." + (
                f" Pending: {', '.join(self._qualified(p.id) for p in open_items)}." if open_items else ""))
            self.last_gm[project] = gm
            self._save_state()
            self._usage_for_gm(project)

    # ---- channel messages ---------------------------------------------------------------------------

    async def _on_message(self, ev: Event) -> None:
        d = ev.data
        project, text, sender, tier = d["project"], d.get("text", ""), d.get("sender", "?"), d["tier"]
        cmd = parse(text, self.channel.user_id, in_thread=bool(d.get("thread_ts")))
        if cmd and cmd.verb == "gm" and not d.get("thread_ts"):
            await self._on_gm_post(project, cmd.agent, sender, tier, bool(d.get("is_bot")))
            return
        if d.get("is_bot") and tier is not Tier.GM:
            self._on_peer(project, sender, text, ev.ts)
            return
        if cmd is None:
            return
        if tier not in (Tier.OWNER, Tier.AUTHORIZED_HUMAN, Tier.GM):
            log.info("ignoring %s from %s (not the owner, an authorized human, or the GM)", cmd.verb, sender)
            return
        reply_to = d.get("thread_ts") or d.get("ts")
        await self._dispatch(cmd, project, sender, tier, d.get("thread_ts"), reply_to, ev.ts)

    async def _on_gm_post(self, project: str, agent: str | None, sender: str, tier: Tier, is_bot: bool) -> None:
        """`gm <agent>`: from the owner or an authorized human, the current GM handing over, or a cohort agent
        announcing itself. It names the GM until the next such post or a change to gm.json."""
        known = set(self.in_project(project)) | set().union(*self.peers.get(project, {}).values())
        if agent and agent == self.gm(project):
            if sender == agent or tier in (Tier.OWNER, Tier.AUTHORIZED_HUMAN, Tier.GM):
                self._usage_for_gm(project)  # the GM announces itself when it joins
            return
        if not agent:
            return
        if tier in (Tier.OWNER, Tier.AUTHORIZED_HUMAN, Tier.GM):
            pass
        elif not (is_bot and sender == agent and agent in known):
            log.info("ignoring `gm %s` from %s (not the owner, the GM, or %s itself in %s)", agent, sender, agent,
                     project)
            return
        self.gm_announced[project] = agent
        self._save_state()
        await self._check_gm_change(project)

    def _on_peer(self, project: str, sender: str, text: str, ts: float) -> None:
        body = text.strip()
        if (m := _PEER_ARRIVAL.match(body)) and (m.group(1) or m.group(2)) == self.gm(project):
            self._usage_for_gm(project)  # the GM joined through another watcher
        if m := _PEER_POST.match(body):
            name = (m.group(1) or m.group(2) or m.group(3)).lower()
            if name != self.channel.name.lower() and name not in self.peer_watchers.get(project, []):
                self.peer_watchers.setdefault(project, []).append(name)
                self._save_state()
        if " online: watching " in body:
            agents = body.split(" online: watching ", 1)[1]
            self.peers.setdefault(project, {})[sender] = \
                set() if agents.strip() == "none" else {a.strip() for a in agents.split(",")}
        elif body.startswith("cohort done:"):
            self.peers.setdefault(project, {}).setdefault(sender, set())
            self.peer_done.setdefault(project, {})[sender] = ts

    def _target(self, agent: str | None, project: str, tier: Tier) -> AgentState | None:
        """The agent a command in `project`'s channel may act on: in that project, or any of ours for humans."""
        st = self.agents.get(agent or "")
        if st is None:
            return None
        if st.project == project or tier in (Tier.OWNER, Tier.AUTHORIZED_HUMAN):
            return st
        return None

    async def _dispatch(self, cmd: Command, project: str, sender: str, tier: Tier, thread_ts: str | None,
                        reply_to: str | None, ts: float) -> None:
        match cmd.verb:
            case "approve" | "deny":
                if cmd.event_bot not in (None, self.channel.name.lower()):
                    return  # another watcher's event
                in_thread = next((x for x in self.pending.values() if thread_ts and x.thread_ts == thread_ts), None)
                p = self.pending.get(cmd.event_id) if cmd.event_id else in_thread
                if p is not None and cmd.event_id and cmd.event_bot is None and p is not in_thread \
                        and self.peer_watchers.get(project):
                    # Every watcher numbers its own requests, so with another watcher here a bare id outside
                    # the request's own thread could name either watcher's request.
                    if not thread_ts and p.project == project:
                        await self.say(project, f"More than one watcher is in this channel, so `{cmd.event_id}` "
                                                f"alone is ambiguous: post `{cmd.verb} {self._qualified(p.id)}` or "
                                                "reply in the request's thread.", reply_to)
                    return
                if p is None or p.project != project:
                    return  # another watcher's event, another project's, or not an event thread
                await self._decide(p, cmd.verb == "approve", sender, tier, cmd.note)
            case "restart" | "move":
                st = self._target(cmd.agent, project, tier)
                if st is None:
                    return
                dest = st.project
                if cmd.verb == "move":
                    dest = (cmd.target or "").removesuffix(CHANNEL_SUFFIX)
                    if dest not in self.channel.projects():
                        await self.say(project, f"Can't move {st.name}: no #{dest}{CHANNEL_SUFFIX} here.", reply_to)
                        return
                err = self.request_restart(st.name, f"requested by {sender}", dest)
                if err:
                    await self.say(project, f"Can't {cmd.verb} {st.name}: {err}", reply_to)
            case "restart_cohort":
                msg = await self.start_cohort(project, f"requested by {sender}", ask_gm=tier is not Tier.GM)
                if msg:
                    await self.say(project, msg, reply_to)
            case "cohort_ready":
                if tier in (Tier.GM, Tier.OWNER):
                    self.on_cohort_ready(project, ts)
            case "grant":
                st = self._target(cmd.agent, project, tier)
                if st is None:
                    return  # another watcher's agent, or not in this project
                if tier is Tier.GM and st.name == self.gm(project):
                    await self.say(project, f"You can't grant yourself authorization; ask <@{self.cfg.owner_slack_id}>.",
                                   reply_to)
                    return
                who = f"{sender}, the project's GM," if tier is Tier.GM else f"{sender}, the project's owner,"
                task = clean(cmd.note, 600).rstrip(".")
                msg = await self._grant(st, [f"{who} has authorized this task for you: {task}."], sender)
                await self.say(project, f"Granted to {st.name}: {msg}.", reply_to)
            case "continue":
                st = self._target(cmd.agent, project, tier)
                if st and await self.act.screen_blocked(st.name):  # the text and Enter could pick something on it
                    await self.say(project, f"Nothing sent: a screen is covering {st.name}'s prompt box. Post "
                                            f"`dismiss {st.name}` or `restart {st.name}`.", reply_to)
                elif st:
                    await self.act.type(st.name, "capacity", T.CONTINUE, why=f"requested by {sender}")
                    await self.say(project, f"Sent `continue` to {st.name}.", reply_to)
            case "dismiss":
                st = self._target(cmd.agent, project, tier)
                if st is None:
                    return
                if st.busy() or not self.active(st.name):
                    how = "it is being restarted" if st.busy() else "it is paused"
                else:
                    how = await self.act.dismiss(st.name, "restart", why=f"requested by {sender}")
                await self.say(project, f"{st.name}: {how}.", reply_to)
            case "pause" | "resume":
                val = cmd.verb == "pause"
                if cmd.agent == "all":
                    if tier is Tier.GM:
                        for n in self.in_project(project):
                            self._set_paused(n, val)
                    else:
                        self.paused = val
                else:
                    st = self._target(cmd.agent, project, tier)
                    if st is None:
                        return
                    self._set_paused(st.name, val)
                self._save_state()
                await self.say(project, f"{'Paused' if val else 'Resumed'} {cmd.agent} on {self.channel.name}.",
                               reply_to)
            case "status":
                if cmd.agent and self._target(cmd.agent, project, tier) is None:
                    return
                await self.say(project, self.status_text(project, cmd.agent), reply_to)
            case "usage":
                if cmd.agent and self._target(cmd.agent, project, tier) is None:
                    return
                await self.say(project, self.usage_text(project, cmd.agent), reply_to)
            case "unknown":
                await self.say(project, f"Not a command I know. {HELP}", reply_to)

    def _set_paused(self, name: str, val: bool) -> None:
        self.agents[name].paused = val
        (self.paused_names.add if val else self.paused_names.discard)(name)

    # ---- status / local control --------------------------------------------------------------------

    def status_text(self, project: str, agent: str | None = None) -> str:
        lines = [f"{self.channel.name}{' (paused)' if self.paused else ''} in {project}, GM {self.gm(project) or '?'}:"]
        names = [agent] if agent else self.in_project(project)
        for n in names:
            s = self.agents[n]
            pct = s.context_pct()
            open_n = sum(1 for p in self.pending.values() if p.agent == n and not p.resolved)
            bits = [
                "unbound" if not self.term.bound(n) else ("idle" if s.idle else "working"),
                s.status.value if s.status is not Status.MANAGED else "",
                s.phase.value if s.phase is not Phase.WORKING else "",
                "paused" if s.paused else "",
                f"context {pct}%" if pct is not None else "",
                f"{s.compactions} compactions since {_hhmm(s.launched_at)}"
                + (f" (floor {s.compaction_floor}%)" if s.compaction_floor is not None else ""),
                f"{open_n} pending" if open_n else "",
                "; ".join(fmt_window(k, s.usage.windows[k], self.now()) for k in self._usage_order(n)),
            ]
            lines.append(f"• {n}: " + ", ".join(b for b in bits if b))
        if not names:
            lines.append("• no agents of mine in this project")
        return "\n".join(lines)

    def status(self) -> dict:
        return {
            "paused": self.paused,
            "projects": {p: {"gm": self.gm(p), "agents": self.in_project(p),
                             "next_cohort_restart": dt.datetime.fromtimestamp(self.next_cohort_at[p]).isoformat()
                             if self.next_cohort_at.get(p) and self.cfg.timing.cohort_restart_scheduled else None}
                         for p in sorted(self.channel.projects())},
            "modes": self.cfg.modes,
            "pace": self.pace_lines(),
            "agents": {
                n: {"project": s.project, "status": s.status.value, "home": str(s.home), "session": s.session_id,
                    "bound": self.term.bound(n), "phase": s.phase.value, "idle": s.idle, "paused": s.paused,
                    "context_pct": s.context_pct(), "compactions": s.compactions,
                    "compactions_this_cycle": self.cycle_compactions.get(n, 0),
                    "usage": {k: {"left_pct": w.left_pct, "resets_at": w.resets_at} for k, w in s.usage.windows.items()},
                    "pending": [p.id for p in self.pending.values() if p.agent == n and not p.resolved]}
                for n, s in self.agents.items()
            },
        }

    def control(self, cmd: str, arg: str | None) -> dict:
        """Local CLI control (the owner at the console)."""
        if cmd == "status":
            return self.status()
        if cmd == "restart":
            if arg and arg.startswith("cohort:"):
                project = arg.split(":", 1)[1]
                self._spawn(self.start_cohort(project, "requested locally", ask_gm=True), "cohort-start")
                return {"ok": True}
            if arg not in self.agents:
                return {"ok": False, "error": f"unknown agent {arg}"}
            err = self.request_restart(arg, "requested locally")
            return {"ok": err is None, "error": err}
        if cmd in ("pause", "resume"):
            val = cmd == "pause"
            if arg:
                if arg not in self.agents:
                    return {"ok": False, "error": f"unknown agent {arg}"}
                self._set_paused(arg, val)
            else:
                self.paused = val
            self._save_state()
            return {"ok": True}
        if cmd == "usage" and not arg:
            return {"ok": True, "pace": self.pace_lines()}
        if cmd == "usage":
            if arg not in self.agents:
                return {"ok": False, "error": f"unknown agent {arg}"}
            if self.cfg.agents[arg].kind != "claude" or self.cfg.mode("usage_check") == "off":
                return {"ok": False, "error": f"no /usage reads for {arg} (Claude agents, usage_check not off)"}
            self.agents[arg].usage.next_scrape = 0  # due now; the tick reads it once the agent is idle
            return {"ok": True, "note": f"{arg}: /usage is read on the next tick it's idle"}
        return {"ok": False, "error": f"unknown command {cmd}"}
