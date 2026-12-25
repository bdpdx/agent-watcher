"""Plan usage limits: what each agent has left, when it resets, and when that is worth posting.

Sources (no keystrokes except the last):
  Codex   rollout token_count events carry rate_limits.primary (the weekly window).
  Claude  the status line command's JSON carries rate_limits.five_hour and .seven_day; `agent-watcher statusline`
          forwards it. The per-model weekly window (Fable) is only on the /usage screen, read on a schedule.
  agy     `agy usage` prints each model family's five-hour and weekly windows; read on a schedule (no keystrokes).

Posting: one line per agent when it joins (or the watcher comes online), then quiet until a window has 25% or
less left; one post at each crossing of the `report_left_pct` marks, and one when a reported window resets.

Pace (weekly pools only): each pool's readings over the last hours give its burn rate (%/h over 1h and 6h), when it
would reach 0 at the 6h rate, and a flag against the pace that would use exactly what's left by the reset:
AHEAD (reaches 0 before the reset), ON (within `band` of it), BEHIND (would leave part of the plan unused).
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from typing import Any

LABELS = {"session": "session", "week": "week", "weekly": "weekly", "fable": "Fable week",
          "other_session": "Claude/GPT session", "other_week": "Claude/GPT week"}
CLAUDE_WINDOWS = {"five_hour": "session", "seven_day": "week"}


@dataclass
class Window:
    used_pct: float
    resets_at: float | None  # epoch seconds
    observed_at: float = 0  # when this reading was taken; older readings never replace newer ones

    @property
    def left_pct(self) -> int:
        return max(0, round(100 - self.used_pct))


@dataclass
class AgentUsage:
    windows: dict[str, Window] = field(default_factory=dict)
    reported_level: dict[str, int] = field(default_factory=dict)  # window -> lowest mark posted (101 = none)
    introduced: bool = False  # the join line was posted
    next_scrape: float = 0  # when /usage is next read (Claude, per-model window)


def codex_rate_limits(obj: dict[str, Any]) -> dict[str, Window] | None:
    """{"weekly": Window} from a rollout token_count event's rate_limits, or None."""
    p = obj.get("payload", {})
    if obj.get("type") != "event_msg" or p.get("type") != "token_count":
        return None
    prim = (p.get("rate_limits") or {}).get("primary")
    if not isinstance(prim, dict) or prim.get("used_percent") is None:
        return None
    key = "weekly" if (prim.get("window_minutes") or 0) >= 7 * 24 * 60 else "session"
    observed = dt.datetime.fromisoformat(obj["timestamp"].replace("Z", "+00:00")).timestamp() \
        if obj.get("timestamp") else 0
    return {key: Window(float(prim["used_percent"]), prim.get("resets_at"), observed)}


def claude_rate_limits(payload: dict[str, Any], now: float | None = None) -> dict[str, Window]:
    """{"session": …, "week": …} from a Claude status line payload (each window may be absent)."""
    now = dt.datetime.now().timestamp() if now is None else now
    out = {}
    for src, key in CLAUDE_WINDOWS.items():
        w = (payload.get("rate_limits") or {}).get(src)
        if isinstance(w, dict) and w.get("used_percentage") is not None:
            out[key] = Window(float(w["used_percentage"]), w.get("resets_at"), now)
    return out


# ---- `agy usage` --------------------------------------------------------------------------------------

# "Gemini Models\tWeekly Limit Remaining\t100%\t2026-12-16T06:17:58Z"; the reset is empty while nothing is used.
# Gemini's windows are "session" and "week"; the Claude and GPT models agy also offers share "other_*" ones.
_AGY_WINDOWS = {"five hour": "session", "weekly": "week"}


def parse_agy_usage(text: str, now: float | None = None) -> dict[str, Window]:
    now = dt.datetime.now().timestamp() if now is None else now
    out: dict[str, Window] = {}
    for line in text.splitlines():
        cols = [c.strip() for c in line.split("\t")]
        if len(cols) < 3 or not (m := re.fullmatch(r"(\d{1,3})%", cols[2])):
            continue
        window = _AGY_WINDOWS.get(cols[1].lower().removesuffix(" limit remaining").strip())
        if window is None:
            continue
        key = window if cols[0].lower().startswith("gemini") else f"other_{window}"
        resets = None
        if len(cols) > 3 and cols[3]:
            try:
                resets = dt.datetime.fromisoformat(cols[3].replace("Z", "+00:00")).timestamp()
            except ValueError:
                pass
        out.setdefault(key, Window(100 - float(m.group(1)), resets, now))
    return out


# ---- the /usage screen (Claude) ---------------------------------------------------------------------

_SECTION = re.compile(r"^\s*Current (session|week) ?(?:\((.+?)\))?\s*(?:·.*)?$")  # "… · Up to 2x" in a promotion
_USED = re.compile(r"(\d{1,3})% used")
_RESETS = re.compile(r"^\s*Resets (?:(\w{3}) (\d{1,2})(?: at|,) )?(\d{1,2})(?::(\d{2}))?\s*([ap]m)", re.I)
_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                       "dec"), 1)}


def _reset_epoch(m: re.Match, now: dt.datetime) -> float:
    hour = int(m.group(3)) % 12 + (12 if m.group(5).lower() == "pm" else 0)
    at = now.replace(hour=hour, minute=int(m.group(4) or 0), second=0, microsecond=0)
    if m.group(1):
        at = at.replace(month=_MONTHS[m.group(1).lower()], day=int(m.group(2)))
        if at < now - dt.timedelta(days=1):
            at = at.replace(year=at.year + 1)
    elif at <= now:
        at += dt.timedelta(days=1)
    return at.timestamp()


def parse_usage_screen(text: str, now: dt.datetime | None = None) -> dict[str, Window]:
    """Windows from Claude's /usage screen: "Current session", "Current week (all models)", "Current week (Fable)".

    Keys: "session", "week", and the lowercased model name for per-model weeks ("fable"). The first block of each
    name wins (the screen repeats some further down).
    """
    from .detect import screen_lines  # detect imports this module
    now = now or dt.datetime.now().astimezone()
    out: dict[str, Window] = {}
    lines = screen_lines(text)
    for i, ln in enumerate(lines):
        m = _SECTION.match(ln)
        if not m:
            continue
        model = (m.group(2) or "").strip()
        key = m.group(1) if not model or model == "all models" else model.lower()
        if key in out:
            continue
        used = resets = None
        for nxt in lines[i + 1:i + 4]:
            if used is None and (u := _USED.search(nxt)):
                used = float(u.group(1))
            elif (r := _RESETS.match(nxt)):
                resets = _reset_epoch(r, now)
        if used is not None:
            out[key] = Window(used, resets, now.timestamp())
    return out


# ---- when to look, when to post -------------------------------------------------------------------

# (used % at or above, seconds between /usage reads): daily below 50% used, then 6h, 2h, 1h, 30m.
SCRAPE_EVERY = [(95, 1800), (90, 3600), (80, 7200), (50, 6 * 3600), (0, 24 * 3600)]


def scrape_interval(used_pct: float | None) -> float:
    if used_pct is None:
        return 3600  # unknown yet (e.g. last read failed): retry within the hour
    return next(every for at, every in SCRAPE_EVERY if used_pct >= at)


def fmt_when(ts: float, now: float) -> str:
    at = dt.datetime.fromtimestamp(ts)
    today = dt.datetime.fromtimestamp(now).date()
    clock = at.strftime("%-I:%M %p")
    return clock if at.date() == today else f"{at.strftime('%a %b %-d')} {clock}"


def fmt_reset(ts: float | None, now: float) -> str:
    return f"resets {fmt_when(ts, now)}" if ts else "reset time unknown"


def fmt_window(key: str, w: Window, now: float) -> str:
    return f"{LABELS.get(key, key)} {w.left_pct}% left ({fmt_reset(w.resets_at, now)})"


def summary(name: str, u: AgentUsage, order: list[str], now: float) -> str:
    parts = [fmt_window(k, u.windows[k], now) for k in order if k in u.windows]
    return f"{name} usage: " + ("; ".join(parts) if parts else "not known yet")


def update(u: AgentUsage, fresh: dict[str, Window], marks: list[int]) -> list[tuple[str, str]]:
    """Merge fresh readings; return (window, "low" | "reset") changes worth posting.

    "low": the window crossed one of `marks` (% left, descending) below the last one posted. "reset": a window
    that had been posted as low came back above the highest mark.
    """
    changes = []
    top = max(marks)
    for key, w in fresh.items():
        prev = u.windows.get(key)
        if prev is not None and w.observed_at < prev.observed_at:
            continue  # e.g. an older session's rollout read after the current one
        u.windows[key] = w
        level = u.reported_level.get(key, 101)
        crossed = [m for m in marks if w.left_pct <= m < level]
        if crossed:
            u.reported_level[key] = min(crossed)
            if u.introduced:  # before that, the join line shows it
                changes.append((key, "low"))
        elif level <= top and w.left_pct > top:
            u.reported_level[key] = 101
            changes.append((key, "reset"))
    return changes


# ---- pace: burn rate, projected zero, AHEAD / ON / BEHIND ------------------------------------------------

PACE_WINDOWS = {"claude": ("week",), "codex": ("weekly",), "agy": ("week", "other_week")}
AGY_POOL_LABELS = {"week": "Gemini week", "other_week": "Claude/GPT week"}
BURN_HOURS = (1, 6)
KEEP_S = 7 * 3600  # history kept per pool (the 6h burn needs the reading from just before 6h ago)
THIN_S = 120  # at most one reading per this long is kept


@dataclass
class Pool:
    """One plan window that drains as its agents work: a Claude agent's week, a Codex account's weekly (shared by
    every home logged into it), agy's Gemini week or its Claude/GPT week."""
    samples: list[list[float | None]] = field(default_factory=list)  # [observed_at, used %, resets_at], oldest first
    flag: str | None = None  # the pace flag last settled (posted on change)
    candidate: str | None = None  # a different flag seen since `candidate_since`, not settled yet
    candidate_since: float = 0

    def record(self, w: Window) -> None:
        if self.samples:
            t, used, resets = self.samples[-1]
            if w.observed_at <= t:
                return  # older than what's known (e.g. another home of the account read its rollout late)
            moved = bool(w.resets_at and resets and abs(w.resets_at - resets) > 3600)
            if moved or w.used_pct < used - 1:  # a new window: what came before says nothing about it
                self.samples = []
                if moved and resets < w.observed_at:  # it started at the old reset, empty
                    self.samples.append([resets, 0.0, w.resets_at])
        new = [w.observed_at, w.used_pct, w.resets_at]
        if len(self.samples) >= 2 and w.observed_at - self.samples[-2][0] < THIN_S:
            self.samples[-1] = new
        else:
            self.samples.append(new)
        cut = w.observed_at - KEEP_S
        while len(self.samples) > 1 and self.samples[1][0] <= cut:
            self.samples.pop(0)  # keeps the last reading at or before the cut: the value 6h ago

    def used_at(self, t: float) -> float:
        """Used % at `t`: straight between readings (readings can be hours apart, e.g. an older rollout's last one
        and the current one), flat after the last."""
        prev = self.samples[0]
        for s in self.samples:
            if s[0] >= t:
                if s[0] == prev[0]:
                    return s[1]
                return prev[1] + (s[1] - prev[1]) * (t - prev[0]) / (s[0] - prev[0])
            prev = s
        return prev[1]

    def burn(self, hours: float, now: float) -> float | None:
        """%/h over the last `hours`, or None with less than half of that span of readings."""
        if not self.samples:
            return None
        start = max(now - hours * 3600, self.samples[0][0])
        span = now - start
        if span < hours * 3600 / 2:
            return None
        return max(0.0, (self.samples[-1][1] - self.used_at(start)) / (span / 3600))


@dataclass
class Pace:
    left: float
    resets_at: float | None
    burn: dict[int, float | None]  # hours -> %/h
    zero_at: float | None  # when it reaches 0 at the 6h rate; None: not at this rate (or unknown)
    flag: str | None  # AHEAD | ON | BEHIND; None: not enough history or no reset time


def pace(pool: Pool, now: float, band: float = 0.15) -> Pace | None:
    if not pool.samples:
        return None
    _, used, resets = pool.samples[-1]
    left = max(0.0, 100 - used)
    burn = {h: pool.burn(h, now) for h in BURN_HOURS}
    rate = burn[6]
    zero_at = now if left <= 0 else (now + left / rate * 3600 if rate else None)
    flag = None
    if left <= 0:
        flag = "AHEAD"
    elif rate is not None and resets and resets > now:
        ratio = rate * (resets - now) / 3600 / left  # 1.0: exactly what's left, used by the reset
        flag = "AHEAD" if ratio > 1 + band else "BEHIND" if ratio < 1 - band else "ON"
    return Pace(left, resets, burn, zero_at, flag)


def settle(pool: Pool, flag: str | None, now: float, after_s: float) -> tuple[str, str] | None:
    """Track the flag; return (old, new) once a change has held for `after_s`. The first flag settles silently."""
    if flag is None or flag == pool.flag:
        pool.candidate = None
        return None
    if pool.flag is None:
        pool.flag = flag
        return None
    if pool.candidate != flag:
        pool.candidate, pool.candidate_since = flag, now
    if now - pool.candidate_since < after_s:
        return None
    old, pool.flag, pool.candidate = pool.flag, flag, None
    return old, flag


def _rate(r: float | None) -> str:
    return "?" if r is None else f"{r:.1f}"


def fmt_pace(label: str, p: Pace, now: float) -> str:
    burn = "burn " + " · ".join(f"{_rate(p.burn[h])}%/h ({h}h)" for h in BURN_HOURS)
    if p.left <= 0:
        zero = "zero now"
    elif p.zero_at:
        zero = f"zero ~{fmt_when(p.zero_at, now)}"
    else:
        zero = "zero: never at this rate" if p.burn[6] == 0 else "zero: not known yet"
    reset = f"reset {fmt_when(p.resets_at, now)}" if p.resets_at else "reset time unknown"
    return f"{label} {round(p.left)}% left, {burn}; {zero} vs {reset}: {p.flag or 'pace not known yet'}"
