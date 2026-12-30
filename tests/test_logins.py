"""The GM is told before a login expires, and until it is renewed: the second opinion's and each agent's."""

import json
import stat
from pathlib import Path

import pytest

from agent_watcher.assess import AssessConfig, Assessor
from agent_watcher.logins import Login, agent_login, login_command

from .conftest import P1, P2
from .test_supervisor import settle, world  # noqa: F401 (world is a fixture)

H = 3600


class Clock:
    """Runs the watcher's tick over hours of fake time and records when each login post was made."""

    def __init__(self, w, hours_left):
        w.cfg.modes["gm_assess"] = "live"
        self.w, self.t = w, w.sup.now()
        self.t0, self.expires, self.ok = self.t, self.t + hours_left * H, True
        w.sup.now = lambda: self.t
        self.use(w.sup)

    def use(self, sup):
        async def login():
            return Login(True, self.expires) if self.ok and self.t < self.expires else Login(False)
        sup.opinion_login.login = login

    async def check(self, project=None):
        n = len(self.w.chan.posts)
        await self.w.sup._check_logins()
        return [t for _, t, _ in self.w.chan.posts[n:]]

    async def run(self, hours, step_s=300):
        out = []
        for _ in range(int(hours * H / step_s)):
            for text in await self.check():
                out.append((round((self.expires - self.t) / H, 1), text))
            self.t += step_s
        return out


async def test_warnings_at_each_step_then_every_two_hours(world):  # noqa: F811
    w = await world()
    c = Clock(w, 30)
    posts = await c.run(37)
    assert [h for h, _ in posts] == [24, 12, 6, 3, 2, 1, 0, -2, -4, -6]
    assert all(t.startswith("For claude-a: ") and "auth login`" in t and "agent-watcher-a runs" in t for _, t in posts)
    assert "expires in about 24 hours (" in posts[0][1] and "about 1 hour (" in posts[5][1]
    assert all("has expired" in t for _, t in posts[6:])


async def test_only_the_latest_warning_after_a_gap(world):  # noqa: F811
    w = await world()
    c = Clock(w, 4.5)
    [text] = await c.check()
    assert "about 4 hours" in text and await c.check() == []


async def test_renewal_is_reported_once_and_starts_over(world):  # noqa: F811
    w = await world()
    c = Clock(w, 0.5)
    await c.run(1)
    c.expires = c.t + 30 * H
    [text] = await c.check()
    assert "has been renewed" in text and await c.check() == []
    assert [h for h, _ in await c.run(20)] == [24, 12]


async def test_renewal_that_expires_soon_too(world):  # noqa: F811
    w = await world()
    c = Clock(w, 0.5)
    await c.check()
    c.expires = c.t + 5 * H
    assert "has been renewed" in (await c.check())[0]
    assert [h for h, _ in await c.run(4.5)] == [3, 2, 1]


async def test_a_small_change_of_the_expiry_is_not_a_renewal(world):  # noqa: F811
    w = await world()
    c = Clock(w, 3)
    assert len(await c.check()) == 1
    c.expires += 5
    assert await c.check() == []


async def test_logged_out_with_no_warning_first(world):  # noqa: F811
    w = await world()
    c = Clock(w, 200)
    assert await c.check() == []
    c.ok = False
    assert "logged out" in (await c.check())[0]


async def test_an_unreadable_login_and_one_that_never_expires_say_nothing(world):  # noqa: F811
    w = await world()
    c = Clock(w, 1)
    for state in (None, Login(True)):
        async def login(state=state):
            return state
        w.sup.opinion_login.login = login
        assert await c.check() == []


async def test_a_failed_post_is_tried_again(world, monkeypatch):  # noqa: F811
    w = await world()
    c = Clock(w, 3)
    post = w.chan.post

    async def fails(*a, **kw):
        return None
    w.chan.post = fails
    assert await c.check() == []
    w.chan.post = post
    assert len(await c.check()) == 1


async def test_a_restarted_watcher_does_not_repeat_a_warning(world):  # noqa: F811
    from agent_watcher.supervisor import Supervisor
    w = await world()
    c = Clock(w, 3)
    assert len(await c.check()) == 1
    again = Supervisor(w.cfg, w.term, w.sup.act, w.chan, w.notes)
    assert again.login_told == w.sup.login_told and again.login_told["second opinion"]["step"] == 3


async def test_the_tick_checks_only_with_second_opinions_on_and_in_projects_with_agents(world):  # noqa: F811
    w = await world(projects=(P1, P2))  # every agent is in P1
    c = Clock(w, 3)
    w.cfg.modes["gm_assess"] = w.cfg.modes["assess"] = "off"
    await w.sup.tick()
    await settle(3)
    assert not any("login" in t for t in w.chan.texts())
    w.cfg.modes["assess"] = "live"
    c.t += 300
    await w.sup.tick()
    c.t += 60
    await w.sup.tick()
    await settle(3)
    assert [p for p, t, _ in w.chan.posts if "Claude login" in t] == [P1]


@pytest.mark.parametrize("out,code,want", [
    ({"loggedIn": True, "loginExpiresAt": "2027-01-04T20:55:26.377Z"}, 0, Login(True, 1799096126.377)),
    ({"loggedIn": True, "loginExpiresAt": None}, 0, Login(True)),
    ({"loggedIn": False, "loginExpiresAt": None}, 1, Login(False)),
    ({}, 0, None), ([], 0, None), ("junk", 2, None),
])
async def test_login_read_from_the_cli(tmp_path, out, code, want):
    fake = tmp_path / "claude"
    fake.write_text(f"""#!/usr/bin/env python3
import os, sys
assert sys.argv[1:] == ["auth", "status", "--json"] and os.environ["CLAUDE_CONFIG_DIR"] == "/p"
print({json.dumps(out) if out != "junk" else "junk"!r})
sys.exit({code})
""")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    assert await Assessor(AssessConfig(claude=f"CLAUDE_CONFIG_DIR=/p {fake}")).login() == want
    assert await Assessor(AssessConfig(claude=str(tmp_path / "missing"))).login() is None


def test_login_command_shows_no_secrets():
    def cmd(**kw):
        return Assessor(AssessConfig(**kw)).login_command()
    assert cmd() == "env -u CLAUDE_CONFIG_DIR claude auth login"
    assert cmd(config_dir="/p") == cmd(claude="CLAUDE_CONFIG_DIR=/p claude") == "CLAUDE_CONFIG_DIR=/p claude auth login"
    assert cmd(claude="TOKEN=hunter2 claude") == "env -u CLAUDE_CONFIG_DIR TOKEN=… claude auth login"


def logins(w, **by_agent):
    async def read(kind, home):
        return by_agent.get(next(n for n, st in w.sup.agents.items() if st.home == home).replace("-", "_"))
    w.sup.agent_login = read


async def test_each_agents_login_is_followed_on_its_own(world):  # noqa: F811
    w = await world(agents={"claude-a": P1, "claude-e": P1, "codex-a": P1, "codex-g": P1})
    now = w.sup.now()
    logins(w, claude_a=Login(True, now + 90 * H), claude_e=Login(True, now + 5.2 * H), codex_a=Login(False),
           codex_g=Login(True))
    await w.sup._check_logins()
    await w.sup._check_logins()
    e, c = w.chan.texts()
    assert e.startswith("For claude-a: claude-e's Claude login expires in about 5 hours")
    assert "ask the owner" in e and "claude auth login`" in e
    assert c.startswith("For claude-a: codex-a's Codex login has expired or is logged out.")
    assert "codex login --device-auth`" in c and not w.notes.notes
    logins(w, claude_e=Login(True, now + 90 * H), codex_a=Login(True))
    await w.sup._check_logins()
    assert w.chan.texts()[2].startswith("For claude-a: claude-e's Claude login has been renewed: it is good until ")
    assert w.chan.texts()[3] == "For claude-a: codex-a's Codex login has been renewed: it is good."
    assert w.sup.login_told == {}


async def test_the_gms_own_login_goes_to_the_owner(world):  # noqa: F811
    w = await world()
    logins(w, claude_a=Login(False))
    await w.sup._check_logins()
    await settle(3)
    [text] = w.chan.texts()
    assert text.startswith("<@UOWNER>, about the GM: claude-a's Claude login") and "Please run this" in text
    assert len(w.notes.notes) == 1


async def test_paused_and_detached_agents_are_left_alone(world):  # noqa: F811
    from agent_watcher.supervisor import Status
    w = await world()
    logins(w, codex_a=Login(False), codex_g=Login(False))
    w.sup.agents["codex-a"].paused = True
    w.sup.agents["codex-g"].status = Status.DETACHED
    await w.sup._check_logins()
    assert w.chan.texts() == []


async def test_saved_state_from_the_first_version_is_ignored(world):  # noqa: F811
    from agent_watcher.supervisor import Supervisor
    w = await world()
    w.sup._save_state()
    raw = json.loads(w.sup.state_path.read_text())
    raw["login_told"] = {"expires_at": 1.0, "step": 3, "when": 2.0}
    w.sup.state_path.write_text(json.dumps(raw))
    assert Supervisor(w.cfg, w.term, w.sup.act, w.chan, w.notes).login_told == {}


@pytest.mark.parametrize("kind,var,args,out,want", [
    ("claude", "CLAUDE_CONFIG_DIR", "auth status --json", '{"loggedIn": false}', Login(False)),
    ("codex", "CODEX_HOME", "login status", "WARNING: something\nNot logged in", Login(False)),
    ("codex", "CODEX_HOME", "login status", "Logged in using ChatGPT", Login(True)),
    ("codex", "CODEX_HOME", "login status", "Error loading configuration", None),
    ("agy", None, "login --status", "Error: not signed in; run 'agy login' to sign in", Login(False)),
    ("agy", None, "login --status", "Signed in as x@example.com (Google OAuth).", Login(True)),
    ("agy", None, "login --status", "Error: keyring is locked", None),
])
async def test_agent_login_read_from_each_cli(tmp_path, monkeypatch, kind, var, args, out, want):
    fake = tmp_path / kind
    env_ok = f"os.environ[{var!r}] == '/the/home'" if var else "True"
    fake.write_text(f"""#!/usr/bin/env python3
import os, sys
assert " ".join(sys.argv[1:]) == {args!r} and {env_ok}
sys.stderr.write({out!r})
sys.exit(1)
""")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    assert await agent_login(kind, Path("/the/home")) == want


def test_login_commands():
    assert login_command("claude", Path("/h/a b")) == "CLAUDE_CONFIG_DIR='/h/a b' claude auth login"
    assert login_command("codex", Path("/h")) == "CODEX_HOME=/h codex login --device-auth"
    assert login_command("agy", Path("/h")) == "agy login --no-browser"
