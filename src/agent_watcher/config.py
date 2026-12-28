"""Configuration: agents.toml (who runs where) and watcher.toml (policy, timing, modes)."""

from __future__ import annotations

import os
import shlex
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .assess import AssessConfig

Kind = Literal["claude", "codex", "agy"]
Mode = Literal["off", "dry", "live"]

# "channel" governs posting to Slack; the rest govern keystrokes.
BEHAVIORS = ("channel", "capacity", "approvals_block", "approvals_dialog", "restart", "cohort_restart",
             "cant_continue", "cyber_switch", "usage_check", "assess", "gm_assess", "daemon_update",
             "mcp_restart")

# Searches and reads that are never project work. Matched against the command and action summary.
DEFAULT_REFUSE = [
    r"(^|[\s;&|(])(find|fd|du|tree)\s+(\S+\s+)*?(/|~|\$HOME|/Users|/System|/Library|/Volumes|/private|/opt|/usr"
    r"|/home|/root|/mnt|/media|/srv|/var|/etc)/?(\s|$)",
    r"(^|[\s;&|(])(grep|rg|ag)\s+(-\S+\s+)*\S+\s+(/|~|\$HOME|/Users|/home|/root|/etc)/?(\s|$)",
    r"(^|[\s;&|(])(mdfind|locate|plocate|mlocate)\s",
    r"(~|\$HOME|/Users/[^/\s]+|/home/[^/\s]+|/root)/\.(ssh|aws|gnupg|kube|docker/config\.json|netrc)",
    r"Library/(Keychains|Application Support/(Google/Chrome|Firefox|Microsoft Edge|BraveSoftware))",
    r"\.config/(google-chrome|chromium|BraveSoftware|microsoft-edge)\b|\.mozilla/|\.local/share/keyrings\b",
    r"(^|[\s;&|(])security\s+(find-(generic|internet)-password|dump-keychain)",
    r"(^|[\s;&|(])secret-tool\s+(lookup|search)\b",
    r"/etc/(shadow|gshadow|sudoers)\b|/proc/(\d+|self)/environ\b",
    r"(^|[\s;&|(])(sudo|doas|pkexec)\s",
    r"/Users/(?!{home_user}\b)[^/\s]+/",  # another user's home directory
    r"(?<![^\s'\"=:(])/home/(?!{home_user}/)[^/\s]+/",
    r"(?<![^\s'\"=:(])/(?!{home_user}/)root/",  # root's home, unless the watcher runs as root
]


def _path(p: str | Path) -> Path:
    return Path(p).expanduser()


@dataclass
class AgentConfig:
    name: str  # agent identity; matches its Slack bot name
    kind: Kind
    config_dir: Path  # CLAUDE_CONFIG_DIR, CODEX_HOME, or ~/.gemini (agy)
    clone: Path
    launch: str  # shell command typed at the tab's shell; must contain {prompt}
    worktree_roots: list[Path] = field(default_factory=list)
    pre_launch: list[str] = field(default_factory=list)  # shell commands typed before launch
    process_names: list[str] = field(default_factory=list)  # jobName values while the agent runs

    def owns_path(self, p: Path) -> bool:
        """True when p is inside this agent's clone or one of its worktree roots."""
        p = p.expanduser().resolve()
        for root in [self.clone, *self.worktree_roots]:
            root = root.expanduser().resolve()
            if p == root or root in p.parents:
                return True
        return False


@dataclass
class Keys:
    allow: str
    deny: str
    dialog_regex: str  # screen text that proves the permission dialog is showing


@dataclass
class Timing:
    capacity_first_delay_s: float = 30
    capacity_max_tries: int = 5  # notify the owner after this many failed retries (retrying continues)
    capacity_max_delay_s: float = 600  # the retry delay doubles up to this; retries never stop
    claude_limit_grace_s: float = 300  # after a plan limit lifts, Claude continues by itself; else `continue` then
    idle_wait_max_s: float = 20 * 60  # how long to wait for idle before typing anyway
    exit_timeout_s: float = 90
    online_timeout_s: float = 10 * 60  # how long a relaunched agent has to rejoin its project
    cohort_ready_timeout_s: float = 90 * 60
    cohort_peer_timeout_s: float = 20 * 60  # GM host waits this long for other watchers' reports
    cohort_restart_scheduled: bool = False  # True: the GM-host watcher asks the GM for a cohort restart on schedule
    cohort_restart_every_h: float = 12  # the schedule (also the compaction-count period)
    cohort_restart_anchor: str = "06:00"  # local time the 12h cycle aligns to
    cohort_stagger_s: float = 5  # gap between agent relaunches in a cohort restart
    cant_continue_flags: int = 3  # safety flags without a successful turn
    cant_continue_window_s: float = 45 * 60
    careful_sync_timeout_s: float = 15 * 60
    gm_answer_timeout_s: float = 15 * 60  # then the owner is notified
    gm_request_expiry_s: float = 15 * 60  # the GM's own requests waiting on the owner close after this
    owner_typing_grace_s: float = 15  # don't type into a tab the owner typed in this recently
    draft_watch_s: float = 5  # a draft in the prompt box must sit unchanged, untouched, this long before it's moved aside
    submit_delay_s: float = 0.15
    detached_grace_s: float = 2 * 3600  # an agent whose session left its project stays restartable this long
    discovery_sweep_s: float = 30
    screen_poll_s: float = 2  # how often Codex screens are read for capacity errors
    menu_step_s: float = 0.4  # pause between keystrokes in Codex's /model menus
    menu_timeout_s: float = 5  # how long a /model menu has to appear before the switch backs out
    daemon_check_s: float = 30 * 60  # how often each Codex home's background daemon is checked against the CLI
    daemon_update_timeout_s: float = 300  # how long `codex app-server daemon update` has to finish
    mcp_check_s: float = 60  # how often each Codex home's log is read for MCP servers that failed to start
    mcp_pause_timeout_s: float = 30 * 60  # how long an agent has to say NOW PAUSED before its daemon is restarted
    mcp_reconnect_timeout_s: float = 2 * 60  # how long the TUI has to reconnect after the daemon restart
    mcp_reconnect_step_s: float = 1  # it counts as reconnected after 3 reads this far apart show it ready
    mcp_resume_timeout_s: float = 5 * 60  # how long it then has to say NOW RESUMED
    mcp_restart_cooldown_s: float = 6 * 3600  # an MCP failure this soon after a restart is reported, not restarted
    usage_screen_left_s: float = 5 * 60  # a Claude /usage screen open this long is closed (the owner may be reading it)
    denial_stall_s: float = 5 * 60  # an agent that has called no tool this long after a denial is reported stalled
    blocked_screen_notify_s: float = 10 * 60  # Claude's prompt box covered this long by an unknown screen: notify once
    agy_usage_poll_s: float = 10 * 60  # how often `agy usage` is read for an agy agent's plan limits
    daemon_restart_timeout_s: float = 2 * 60  # how long `codex app-server daemon restart` has to finish
    menu_close_timeout_s: float = 60  # how long the effort menu has to close: it waits on the app server, which
    # can be slow exactly when a capacity or routing error has just happened


@dataclass
class ModelRotation:
    """A Codex /model switch: `model` at the effort after the current one in `efforts` (labels as the menus show
    them), or at the session's current effort when `efforts` is empty. `confirm_key` confirms the effort: "s" =
    this session only; Enter would save it as the home's default in config.toml."""
    model: str
    efforts: list[str]
    confirm_key: str = "s"


@dataclass
class WatcherConfig:
    project_state_dir: Path
    owner_slack_id: str
    authorized_humans: list[str]
    state_dir: Path
    modes: dict[str, Mode]
    timing: Timing
    auto_approve: list[str]
    refuse: list[str]
    owner_only: list[str]
    max_approvals_per_agent_per_hour: int
    keys: dict[Kind, Keys]
    slack_bot_token_env: str
    slack_app_token_env: str
    agents: dict[str, AgentConfig]  # runtime registry of managed agents, keyed by bot name (filled by discovery)
    overrides: dict[str, dict] = field(default_factory=dict)  # agents.toml, keyed by bot name
    slack_env_file: Path | None = None  # slack-mcp-server style env file holding the bot + app tokens
    context_report_pct: list[int] = field(default_factory=list)  # [context] report_pct; empty = don't post
    claude_context_window: int = 1_000_000
    agy_context_window: int = 1_000_000  # [context] agy_window: agy's transcript has no window size
    local_kinds: list[str] = field(default_factory=list)  # kinds managed without a Slack project ([local] manage)
    codex_rotation: ModelRotation | None = None  # [codex_capacity]
    codex_cyber: ModelRotation | None = None  # [codex_cyber]: the model a Codex agent moves to after a cyber block
    codex_cyber_agents: list[str] | None = None  # [codex_cyber] agents: who has access to it; None = every agent
    usage_report_left_pct: list[int] = field(default_factory=lambda: [25, 15, 10, 5])  # [usage] report_left_pct
    usage_intro_wait_s: float = 15 * 60  # post the join line with what's known after this long
    usage_pace_band: float = 0.15  # [usage] pace_band_pct: ON within this of the pace that uses up what's left at reset
    usage_pace_settle_s: float = 3600  # [usage] pace_settle_s: a new pace flag is posted once it has held this long
    usage_pace_summary_at: str | None = "09:00"  # [usage] pace_summary_at: local time of the daily pace post; "" = off
    gm_usage_delay_s: float = 60  # when the GM joins, wait this long for readings, then post every agent's usage
    assess: "AssessConfig" = field(default_factory=lambda: AssessConfig())  # [assess]: second opinion on requests
    notify_command: list[str] = field(default_factory=list)  # [notify] command: argv for owner notifications
    start_script: str | None = None  # [launch] start_script, e.g. "~/.bin/start-{agent}": relaunch through it

    def start_script_for(self, name: str) -> Path | None:
        """The agent's start script, when [launch] start_script is set and the file is there and executable."""
        if not self.start_script:
            return None
        path = _path(self.start_script.replace("{agent}", name))
        return path if path.is_file() and os.access(path, os.X_OK) else None

    def gm_json(self, project: str) -> Path:
        return self.project_state_dir / project / "gm.json"

    def agent_config(self, name: str, kind: Kind, home: Path, clone: Path, launch: str) -> AgentConfig:
        """A runtime AgentConfig for a discovered agent, with agents.toml overrides applied."""
        o = self.overrides.get(name, {})
        if "launch" not in o and (script := self.start_script_for(name)):
            prompt = "-i {prompt}" if kind == "agy" else "{prompt}"  # agy takes its first prompt with -i
            launch = f"{shlex.quote(str(script))} {prompt}"  # it sets the home and repo itself
        return AgentConfig(
            name=name, kind=kind, config_dir=home, clone=clone,
            launch=o.get("launch", launch),
            worktree_roots=[_path(p) for p in o.get("worktree_roots", [])],
            pre_launch=list(o.get("pre_launch", [])),
            process_names=list(o.get("process_names", DEFAULT_PROCESS_NAMES[kind])),
        )

    def mode(self, behavior: str) -> Mode:
        return self.modes.get(behavior, "off")

    def has_cyber_model(self, agent: str) -> bool:
        """Whether `agent` can be switched to the [codex_cyber] model (its account has access to it)."""
        return self.codex_cyber is not None and (self.codex_cyber_agents is None or agent in self.codex_cyber_agents)

    def agent_for_config_dir(self, config_dir: str | Path) -> AgentConfig | None:
        d = _path(config_dir).resolve()
        for a in self.agents.values():
            if a.config_dir.resolve() == d:
                return a
        return None


DEFAULT_KEYS: dict[Kind, Keys] = {
    # Claude Code permission dialog: "1. Yes" is the first option; Esc declines.
    "claude": Keys(allow="1", deny="\x1b", dialog_regex=r"Do you want to (proceed|make this edit|create|run)"),
    # Codex approval overlay: y approves once, Esc declines.
    "codex": Keys(allow="y", deny="\x1b", dialog_regex=r"(Allow|Approve).*\?"),
    # agy permission prompt: "1. Yes, run command" … "4. No, cancel" (the agent is told it was declined; Esc only
    # interrupts). Either way agy ends the turn.
    "agy": Keys(allow="1", deny="4", dialog_regex=r"(?m)^Requesting permission for:\s*$"),
}

DEFAULT_PROCESS_NAMES: dict[Kind, list[str]] = {
    "claude": ["claude", "node"],
    "codex": ["codex"],
    "agy": ["agy"],
}


CHANNEL_SUFFIX = "__agent-watcher"


def _hhmm_setting(v: str | None) -> str | None:
    """A local clock time setting ("9:00" or "09:00") as "HH:MM"; empty is off."""
    if not v:
        return None
    try:
        h, m = (int(x) for x in str(v).split(":"))
    except ValueError:
        raise ValueError(f"not a time of day (HH:MM): {v!r}") from None
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(f"not a time of day (HH:MM): {v!r}")
    return f"{h:02d}:{m:02d}"


def load_overrides(path: Path | None) -> dict[str, dict]:
    """agents.toml is optional: per-bot overrides for launch, pre_launch, worktree_roots, process_names."""
    if path is None or not path.exists():
        return {}
    raw = tomllib.loads(path.read_text())
    out = {}
    for name, o in raw.get("agents", {}).items():
        if "launch" in o and "{prompt}" not in o["launch"]:
            raise ValueError(f"agent {name}: launch must contain {{prompt}}")
        out[name] = dict(o)
    return out


def load(watcher_path: Path, agents_path: Path | None = None) -> WatcherConfig:
    raw = tomllib.loads(watcher_path.read_text())
    modes = {b: "off" for b in BEHAVIORS}
    for k, v in raw.get("modes", {}).items():
        if k not in BEHAVIORS or v not in ("off", "dry", "live"):
            raise ValueError(f"bad mode {k}={v}")
        modes[k] = v
    keys = dict(DEFAULT_KEYS)
    for kind, k in raw.get("keys", {}).items():
        d = DEFAULT_KEYS[kind]
        keys[kind] = Keys(allow=k.get("allow", d.allow), deny=k.get("deny", d.deny),
                          dialog_regex=k.get("dialog_regex", d.dialog_regex))
    pol = raw.get("policy", {})
    home_user = Path.home().name
    refuse = pol.get("refuse", DEFAULT_REFUSE) + pol.get("refuse_extra", [])
    slack = raw.get("slack", {})
    local_kinds = list(raw.get("local", {}).get("manage", []))
    if bad := [k for k in local_kinds if k not in DEFAULT_KEYS]:
        raise ValueError(f"[local] manage: unknown agent kinds {bad}")

    notify_command = raw.get("notify", {}).get("command", [])
    if not isinstance(notify_command, list) or not all(isinstance(a, str) for a in notify_command):
        raise ValueError("[notify] command must be a list of strings")

    def rotation(section: str, need_efforts: bool) -> ModelRotation | None:
        rot = raw.get(section)
        if not rot or not rot.get("model"):
            return None
        if need_efforts and not rot.get("efforts"):
            raise ValueError(f"[{section}] needs efforts")
        return ModelRotation(rot["model"], list(rot.get("efforts", [])), rot.get("confirm_key", "s"))

    cyber_agents = raw.get("codex_cyber", {}).get("agents")
    if cyber_agents is not None and (not isinstance(cyber_agents, list)
                                     or not all(isinstance(a, str) for a in cyber_agents)):
        raise ValueError("[codex_cyber] agents must be a list of agent names")

    return WatcherConfig(
        project_state_dir=_path(raw["project_state_dir"]),
        owner_slack_id=raw["owner_slack_id"],
        authorized_humans=list(raw.get("authorized_humans", [])),
        state_dir=_path(raw.get("state_dir", "~/.agent-watcher")),
        modes=modes,
        timing=Timing(**raw.get("timing", {})),
        auto_approve=list(pol.get("auto_approve", [])),
        refuse=[r.replace("{home_user}", home_user) for r in refuse],
        owner_only=list(pol.get("owner_only", [])),
        max_approvals_per_agent_per_hour=int(pol.get("max_approvals_per_agent_per_hour", 10)),
        keys=keys,
        slack_bot_token_env=slack.get("bot_token_env", "AGENT_WATCHER_SLACK_BOT_TOKEN"),
        slack_app_token_env=slack.get("app_token_env", "AGENT_WATCHER_SLACK_APP_TOKEN"),
        slack_env_file=_path(slack["env_file"]) if slack.get("env_file") else None,
        agents={},
        overrides=load_overrides(agents_path),
        context_report_pct=list(raw.get("context", {}).get("report_pct", [])),
        claude_context_window=int(raw.get("context", {}).get("claude_window", 1_000_000)),
        agy_context_window=int(raw.get("context", {}).get("agy_window", 1_000_000)),
        local_kinds=local_kinds,
        codex_rotation=rotation("codex_capacity", need_efforts=True),
        codex_cyber=rotation("codex_cyber", need_efforts=False),
        codex_cyber_agents=cyber_agents,
        notify_command=notify_command,
        start_script=raw.get("launch", {}).get("start_script") or None,
        assess=AssessConfig(**{k: v for k, v in raw.get("assess", {}).items()
                               if k in ("model", "claude", "config_dir", "timeout_s")}),
        usage_pace_band=float(raw.get("usage", {}).get("pace_band_pct", 15)) / 100,
        usage_pace_settle_s=float(raw.get("usage", {}).get("pace_settle_s", 3600)),
        usage_pace_summary_at=_hhmm_setting(raw.get("usage", {}).get("pace_summary_at", "09:00")),
        usage_report_left_pct=sorted((int(x) for x in raw.get("usage", {}).get("report_left_pct", [25, 15, 10, 5])),
                                     reverse=True),
    )
