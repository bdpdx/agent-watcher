"""The owner is told, once, when an unknown screen covers a Claude agent's prompt box."""

import asyncio

from agent_watcher.supervisor import Pending

from .conftest import FakeTerminal
from .test_supervisor import msg, settle
from .test_usage import STUCK_SCREEN, make_sup

MENU = "● Done.\n\n  Select model\n  ❯ 1. Default\n    2. Opus\n\n  Enter to confirm · Esc to exit"
DIALOG = "  Bash command\n  rm x\n  Do you want to proceed?\n  ❯ 1. Yes\n    2. No\n  Esc to cancel"


def setup(tmp_path, screen):
    term = FakeTerminal()
    term.prompt_box = True
    term.screens["claude-a"] = screen
    cfg, sup, _ = make_sup(tmp_path, term, ("claude-a",))
    st = sup.agents["claude-a"]
    st.usage.next_scrape = sup.now() + 24 * 3600
    return cfg, sup, st, term


async def check(sup, st, later=0.0):
    if st.blocked_since:
        st.blocked_since -= later
    await sup._check_blocked_screen(st)
    await settle(5)
    return [n for n in sup.notifier.notes if n.startswith("Stuck")]


async def test_unknown_screen_is_reported_once_and_nothing_is_pressed(tmp_path):
    cfg, sup, st, term = setup(tmp_path, MENU)
    await sup.tick()  # the scheduler runs the check
    assert st.blocked_since
    assert await check(sup, st, 60) == []
    [note] = await check(sup, st, cfg.timing.blocked_screen_notify_s)
    assert "covered its prompt box for 11 min" in note
    [shot] = (cfg.state_dir / "screens").glob("claude-a-*.txt")
    assert "Select model" in shot.read_text()
    assert len(await check(sup, st, 3600)) == 1  # still the same one
    assert "claude-a" not in term.sent
    del term.screens["claude-a"]  # closed: the prompt box is back
    await check(sup, st)
    assert st.blocked_since == 0
    term.screens["claude-a"] = MENU
    await check(sup, st)
    assert len(await check(sup, st, cfg.timing.blocked_screen_notify_s)) == 2  # a new one is reported again


async def test_a_usage_screen_that_would_not_close_is_reported(tmp_path):
    cfg, sup, st, term = setup(tmp_path, STUCK_SCREEN)
    await check(sup, st)
    assert len(await check(sup, st, cfg.timing.blocked_screen_notify_s)) == 1


async def test_turns_dialogs_shells_and_paused_agents_are_not_reported(tmp_path):
    cfg, sup, st, term = setup(tmp_path, "✢ Roosting… (20m 52s · ↓ 32.1k tokens)")
    await check(sup, st)
    assert st.blocked_since == 0
    for screen in (DIALOG, ""):
        term.screens["claude-a"] = screen
        await check(sup, st)
        assert st.blocked_since == 0
    term.screens["claude-a"], term.jobs["claude-a"] = "$ ", "zsh"
    await check(sup, st)
    assert st.blocked_since == 0
    term.screens["claude-a"], term.jobs["claude-a"] = MENU, "claude"
    st.paused = True
    await check(sup, st)
    assert st.blocked_since == 0


async def test_an_approval_request_holds_the_report_only_while_it_is_recent(tmp_path):
    cfg, sup, st, term = setup(tmp_path, MENU)
    sup.pending["X-1"] = p = Pending("X-1", "claude-a", st.project, "dialog", "x", "gm", False, sup.now())
    await check(sup, st)
    assert st.blocked_since == 0
    p.created -= cfg.timing.blocked_screen_notify_s
    await check(sup, st)
    assert st.blocked_since


# ---- the GM's side: the report, `dismiss` and `restart` ----------------------------------------------

class MenuTerminal(FakeTerminal):
    """A menu covers the prompt box; Esc closes it unless `stubborn`."""
    def __init__(self, stubborn=False):
        super().__init__()
        self.prompt_box, self.stubborn = True, stubborn
        self.screens["claude-a"] = MENU

    async def send_raw(self, agent, data):
        await super().send_raw(agent, data)
        if data == "\x1b" and not self.stubborn:
            self.screens.pop(agent, None)


def gm_setup(tmp_path, stubborn=False):
    term = MenuTerminal(stubborn)
    cfg, sup, chan = make_sup(tmp_path, term, ("claude-a",))
    sup.gm = lambda p: "codex-gm"
    st = sup.agents["claude-a"]
    st.usage.next_scrape = sup.now() + 24 * 3600
    return cfg, sup, chan, st, term


async def gm_says(sup, st, text):
    await sup.handle(msg(text, project=st.project, sender="codex-gm"))
    await settle(5)


async def report(cfg, sup, st):
    await check(sup, st)
    await check(sup, st, cfg.timing.blocked_screen_notify_s)


async def test_the_gm_is_told_and_can_dismiss(tmp_path):
    cfg, sup, chan, st, term = gm_setup(tmp_path)
    await report(cfg, sup, st)
    [post] = [t for t in chan.texts() if "is stuck" in t]
    assert "`dismiss claude-a`" in post and "`restart claude-a`" in post and "Select model" in post
    await gm_says(sup, st, "continue claude-a")
    assert "claude-a" not in term.sent and "Nothing sent" in chan.texts()[-1]
    await gm_says(sup, st, "dismiss claude-a")
    assert term.sent["claude-a"] == ["\x1b"] and "prompt box is back" in chan.texts()[-1]
    await check(sup, st)
    assert chan.texts()[-1] == "claude-a is no longer stuck."
    await gm_says(sup, st, "dismiss claude-a")  # nothing in the way now: no Esc
    assert term.sent["claude-a"] == ["\x1b"] and "nothing pressed" in chan.texts()[-1]


async def test_dismiss_leaves_turns_and_permission_dialogs_alone(tmp_path):
    cfg, sup, chan, st, term = gm_setup(tmp_path)
    for screen in (DIALOG, "✢ Roosting… (20m 52s · ↓ 32.1k tokens)"):
        term.screens["claude-a"] = screen
        await gm_says(sup, st, "dismiss claude-a")
        assert "claude-a" not in term.sent


async def test_a_dismiss_that_does_not_help_says_so(tmp_path):
    cfg, sup, chan, st, term = gm_setup(tmp_path, stubborn=True)
    await gm_says(sup, st, "dismiss claude-a")
    await asyncio.sleep(0.15)
    assert term.sent["claude-a"] == ["\x1b"] and "still covered" in chan.texts()[-1]


async def test_a_stuck_gm_is_the_owners_to_clear(tmp_path):
    cfg, sup, chan, st, term = gm_setup(tmp_path)
    sup.gm = lambda p: "claude-a"
    await report(cfg, sup, st)
    [post] = [t for t in chan.texts() if "is stuck" in t]
    assert post.startswith(f"<@{cfg.owner_slack_id}>")


async def test_screen_text_in_the_report_cannot_mention_anyone(tmp_path):
    cfg, sup, chan, st, term = gm_setup(tmp_path)
    term.screens["claude-a"] = MENU + "\n <!channel> `x`"
    await report(cfg, sup, st)
    [post] = [t for t in chan.texts() if "is stuck" in t]
    assert "&lt;!channel&gt; 'x'" in post and "<!channel>" not in post


async def test_quitting_a_stuck_agent(tmp_path):
    cfg, sup, chan, st, term = gm_setup(tmp_path)
    ok, how = await sup.act.quit("claude-a", "restart")
    assert not ok and "claude-a" not in term.sent  # not reported stuck: left alone, as before
    ok, how = await sup.act.quit("claude-a", "restart", stuck=True)
    assert ok and how == "Esc, /quit" and term.sent["claude-a"][:2] == ["\x1b", "/quit"]


async def test_quitting_a_stuck_agent_that_ignores_esc(tmp_path):
    cfg, sup, chan, st, term = gm_setup(tmp_path, stubborn=True)
    assert await sup.act.quit("claude-a", "restart", stuck=True) == (True, "Esc, Ctrl-C twice")
    assert term.sent["claude-a"] == ["\x1b", "\x03", "\x03"]


async def test_restart_of_a_stuck_agent_does_not_wait_for_idle(tmp_path):
    cfg, sup, chan, st, term = gm_setup(tmp_path)
    cfg.timing.idle_wait_max_s = 3600
    st.idle = False
    await report(cfg, sup, st)
    await gm_says(sup, st, "restart claude-a")
    for _ in range(100):
        if "/quit" in term.sent.get("claude-a", []):
            break
        await asyncio.sleep(0.02)
    assert term.sent["claude-a"][:2] == ["\x1b", "/quit"]
    st.flow.cancel()
