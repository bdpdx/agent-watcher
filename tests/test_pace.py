"""Pace: burn rate per pool, projected zero vs reset, AHEAD/ON/BEHIND, and when it is posted."""

import datetime as dt
import json

import pytest

from agent_watcher.actuator import Actuator
from agent_watcher.commands import parse
from agent_watcher.config import _hhmm_setting
from agent_watcher.events import E, Event, Tier
from agent_watcher.supervisor import Supervisor
from agent_watcher.usage import Pool, Window, fmt_pace, pace, settle

from .conftest import P1, FakeChannel, FakeNotifier, FakeTerminal, make_cfg, record
from .test_supervisor import msg, settle as wait

H = 3600
T0 = dt.datetime(2026, 12, 7, 9, 0).timestamp()  # a Monday morning
RESET = T0 + 5 * 24 * H  # Saturday


def steady(pool: Pool, used_at_t0: float, per_hour: float, hours: int, resets=RESET) -> float:
    """Readings every 10 min for `hours` from T0; returns the time of the last one."""
    t = T0
    for i in range(hours * 6 + 1):
        t = T0 + i * 600
        pool.record(Window(used_at_t0 + per_hour * i / 6, resets, t))
    return t


# ---- the model ----------------------------------------------------------------------------------------

def test_burn_over_one_and_six_hours():
    pool = Pool()
    now = steady(pool, 10, 0.5, 7)
    assert pool.burn(1, now) == pytest.approx(0.5)
    assert pool.burn(6, now) == pytest.approx(0.5)
    # an hour with no readings (idle): nothing was used in it
    assert pool.burn(1, now + H) == pytest.approx(0)


def test_sparse_readings_spread_their_use_over_the_gap():
    pool = Pool()
    pool.record(Window(24, RESET, T0))
    pool.record(Window(38, RESET, T0 + 5 * H))  # e.g. an older rollout's last reading, then the current one
    assert pool.burn(1, T0 + 5 * H) == pytest.approx(14 / 5)
    assert pool.burn(6, T0 + 6 * H) == pytest.approx(14 / 6)


def test_burn_needs_half_its_span_of_history():
    pool = Pool()
    now = steady(pool, 10, 1, 2)
    assert pool.burn(1, now) == pytest.approx(1)
    assert pool.burn(6, now) is None
    now = steady(pool, 10, 1, 3)
    assert pool.burn(6, now) == pytest.approx(1)


def test_flags_against_the_pace_that_uses_up_whats_left():
    # 5 days (120h) to reset with 60% left: 0.5%/h is exactly on pace
    for rate, flag in ((0.5, "ON"), (0.56, "ON"), (0.44, "ON"), (0.6, "AHEAD"), (0.4, "BEHIND"), (0, "BEHIND")):
        pool = Pool()
        now = steady(pool, 40 - rate * 6, rate, 6, resets=T0 + 6 * H + 120 * H)
        p = pace(pool, now)
        assert p.flag == flag, rate
        assert (p.zero_at is not None) == (rate > 0)
        if rate:
            assert p.zero_at == pytest.approx(now + 60 / rate * H)


def test_empty_pool_is_ahead_and_unknown_history_has_no_flag():
    pool = Pool()
    pool.record(Window(100, RESET, T0))
    assert pace(pool, T0).flag == "AHEAD"
    pool = Pool()
    pool.record(Window(30, RESET, T0))
    p = pace(pool, T0 + 60)
    assert p.flag is None and p.burn == {1: None, 6: None}
    assert "pace not known yet" in fmt_pace("x week", p, T0)


def test_a_new_window_starts_empty_at_the_old_reset():
    pool = Pool()
    steady(pool, 80, 1, 2, resets=T0 + 3 * H)
    pool.record(Window(3, T0 + 3 * H + 7 * 24 * H, T0 + 4 * H))
    assert pool.samples[0] == [T0 + 3 * H, 0.0, T0 + 3 * H + 7 * 24 * H]
    assert pool.burn(1, T0 + 4 * H) == pytest.approx(3)


def test_older_readings_are_ignored_and_history_is_thinned():
    pool = Pool()
    for i in range(60):  # every 10s for 10 min
        pool.record(Window(10 + i / 60, RESET, T0 + i * 10))
    assert len(pool.samples) <= 7
    pool.record(Window(5, RESET, T0))  # an older reading from another home of the account
    assert pool.samples[-1][1] == pytest.approx(10 + 59 / 60)
    steady(pool, 11, 0.1, 9)
    assert pool.samples[0][0] <= T0 + 9 * H - 6 * H and pool.samples[1][0] > T0 + 9 * H - 7 * H


def test_settle_posts_a_change_only_after_it_holds():
    pool = Pool()
    assert settle(pool, "ON", T0, H) is None and pool.flag == "ON"  # the first flag is silent
    assert settle(pool, "AHEAD", T0, H) is None
    assert settle(pool, "ON", T0 + 0.5 * H, H) is None  # flapped back: forgotten
    assert settle(pool, "AHEAD", T0 + H, H) is None
    assert settle(pool, "AHEAD", T0 + 2 * H, H) == ("ON", "AHEAD")
    assert settle(pool, "AHEAD", T0 + 3 * H, H) is None


def test_pace_summary_time_setting():
    assert _hhmm_setting("9:00") == "09:00" and _hhmm_setting("") is None
    with pytest.raises(ValueError):
        _hhmm_setting("25:00")


def test_usage_command_parses():
    assert parse("usage").verb == "usage" and parse("usage codex-r").agent == "codex-r"


# ---- in the supervisor -----------------------------------------------------------------------------------

class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def codex_home(tmp_path, name, account):
    home = tmp_path / f"home-{name}"
    home.mkdir(parents=True, exist_ok=True)
    (home / "auth.json").write_text(json.dumps({"tokens": {"account_id": account}}))
    return home


def make_sup(tmp_path, clock, names=("codex-r", "codex-r1", "claude-a"), summary_at=None):
    cfg = make_cfg(tmp_path)
    cfg.usage_pace_summary_at = summary_at
    term = FakeTerminal()
    chan = FakeChannel()
    sup = Supervisor(cfg, term, Actuator(cfg, term, cfg.state_dir / "audit.log"), chan, FakeNotifier(), now=clock)
    sup.gm = lambda p: None
    recs = [record(tmp_path, n, P1, home=codex_home(tmp_path, n, "acct-r") if n.startswith("codex") else None)
            for n in names]
    sup.apply_discovery(recs)
    return cfg, sup, chan


async def feed(sup, clock, agent, key, used, resets=RESET):
    await sup.handle(Event(E.USAGE, agent, {"windows": {key: Window(used, resets, clock.t)}}))


async def test_codex_homes_sharing_an_account_are_one_pool(tmp_path):
    clock = Clock(T0)
    cfg, sup, chan = make_sup(tmp_path, clock)
    for i in range(37):  # 6h of readings at 0.5%/h, alternating homes
        clock.t = T0 + i * 600
        await feed(sup, clock, "codex-r" if i % 2 else "codex-r1", "weekly", 40 + i / 12)
        await feed(sup, clock, "claude-a", "week", 20 + i / 12)
    lines = sup.pace_lines()
    assert len(lines) == 2
    assert lines[1].startswith("codex-r/codex-r1 weekly 57% left, burn 0.5%/h (1h) · 0.5%/h (6h); zero ~")
    assert lines[0].startswith("claude-a week 77% left") and lines[0].endswith("BEHIND")
    await sup.handle(msg("usage", tier=Tier.OWNER, sender="owner"))
    await wait(5)
    reply = next(t for t in chan.texts() if t.startswith("codex-r usage:"))
    assert "codex-r usage: weekly 57% left" in reply and "Pace:\n• claude-a week" in reply
    assert sup.status()["pace"] == lines


async def test_flag_change_is_posted_once_per_pool_after_it_holds(tmp_path):
    clock = Clock(T0)
    cfg, sup, chan = make_sup(tmp_path, clock, ("codex-r", "codex-r1"))
    used = 40.0
    for i in range(37):  # slow: BEHIND, settled silently
        clock.t = T0 + i * 600
        used += 0.05
        await feed(sup, clock, "codex-r", "weekly", used)
        await sup.tick()
    assert sup.pools[next(iter(sup.pools))].flag == "BEHIND"
    for i in range(37, 37 + 6 * 12):  # then fast: 6%/h
        clock.t = T0 + i * 600
        used += 1
        await feed(sup, clock, "codex-r", "weekly", used)
        await sup.tick()
    await wait(5)
    posts = [t for t in chan.texts() if t.startswith("Pace ")]
    assert len(posts) == 1 and posts[0].startswith("Pace BEHIND → AHEAD: codex-r/codex-r1 weekly")


async def test_daily_summary_once_a_day(tmp_path):
    clock = Clock(T0 - 2 * H)  # 7:00
    cfg, sup, chan = make_sup(tmp_path, clock, ("claude-a",), summary_at="08:00")
    await feed(sup, clock, "claude-a", "week", 20)
    await sup.tick()
    clock.t = T0 - H + 60  # 8:01
    await feed(sup, clock, "claude-a", "week", 21)
    await sup.tick()
    clock.t += 600
    await sup.tick()
    await wait(5)
    daily = [t for t in chan.texts() if t.startswith("Usage pace today:")]
    assert len(daily) == 1 and "• claude-a week 79% left" in daily[0]
    # saved: a restarted watcher doesn't post it again today, and keeps the history
    sup._save_state()
    sup2 = Supervisor(cfg, sup.term, sup.act, chan, FakeNotifier(), now=clock)
    assert sup2.pace_summary_day == sup.pace_summary_day
    assert sup2.pools["claude-a:week"].samples == sup.pools["claude-a:week"].samples


async def test_agy_has_a_gemini_and_a_claude_gpt_pool(tmp_path):
    clock = Clock(T0)
    cfg, sup, chan = make_sup(tmp_path, clock, ())
    sup.apply_discovery([record(tmp_path, "agy-b", P1, kind="agy")])
    await sup.handle(Event(E.USAGE, "agy-b", {"windows": {
        "session": Window(5, T0 + H, T0), "week": Window(10, RESET, T0), "other_week": Window(30, RESET, T0)}}))
    labels = [ln.split(" left")[0] for ln in sup.pace_lines()]
    assert labels == ["agy-b Claude/GPT week 70%", "agy-b Gemini week 90%"]
