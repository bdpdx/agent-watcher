"""Restarting a Claude agent whose session runs in the background: /quit only detaches, so `claude stop` ends it."""

import asyncio
import json
import stat

from agent_watcher.claude_sessions import ClaudeSessions
from agent_watcher.events import E, Event

from .conftest import P1
from .test_supervisor import audit, msg, relaunch_registers, settle, world  # noqa: F401 (fixture)

# kept before conftest's autouse fixture replaces it in the supervisor's tests
real_background_id = ClaudeSessions.background_id

ROWS = [{"id": "aaaa1111", "sessionId": "s-other", "kind": "background"},
        {"id": "7853aaaa", "sessionId": "s-mine", "kind": "background", "name": "Join project x", "status": "busy"},
        {"id": "bbbb2222", "sessionId": "s-plain", "kind": "interactive"}]


class FakeSessions:
    def __init__(self, w, background="7853aaaa", stops=True):
        self.w, self.background, self.stops, self.calls = w, background, stops, []

    async def background_id(self, home, session_id, timeout=30):
        self.calls.append(("background_id", session_id, list(self.w.term.lines("claude-a"))))
        return self.background

    async def stop(self, home, background_id, timeout=60):
        self.calls.append(("stop", background_id, list(self.w.term.lines("claude-a"))))
        return (True, "") if self.stops else (False, "rc 1: no such session")


async def restart_claude(w, session="s2"):
    w.term.prompt_box = True
    await w.sup.handle(Event(E.IDLE, "claude-a", source="hook"))
    await w.sup.handle(msg("restart claude-a"))
    await relaunch_registers(w, "claude-a", P1, session=session)
    await settle(30)


async def test_background_session_is_stopped_between_quit_and_relaunch(world):  # noqa: F811
    w = await world()
    w.sup.claude_sessions = s = FakeSessions(w)
    await restart_claude(w)
    assert s.calls == [("background_id", "s1", []), ("stop", "7853aaaa", ["/quit"])]
    assert any("join project" in ln for ln in w.term.lines("claude-a"))
    assert "claude-a restarted." in w.chan.texts(P1)
    assert [x["detail"] for x in audit(w.cfg) if x["action"] == "BACKGROUND_STOP"] == ["7853aaaa"]


async def test_no_relaunch_next_to_a_background_session_that_did_not_stop(world):  # noqa: F811
    w = await world()
    w.sup.claude_sessions = FakeSessions(w, stops=False)
    await restart_claude(w, session="s1")
    assert w.term.lines("claude-a") == ["/quit"]  # nothing launched
    assert any("not relaunched" in t and "7853aaaa" in t for t in w.chan.texts(P1))
    assert "claude-a restarted." not in w.chan.texts(P1) and w.notes.notes


async def test_ordinary_session_is_not_stopped(world):  # noqa: F811
    w = await world()
    w.sup.claude_sessions = s = FakeSessions(w, background=None)
    await restart_claude(w)
    assert [c[0] for c in s.calls] == ["background_id"] and "claude-a restarted." in w.chan.texts(P1)


async def test_codex_restart_does_not_ask_claude(world):  # noqa: F811
    w = await world()
    w.sup.claude_sessions = s = FakeSessions(w)
    w.term.prompt_box = True
    await w.sup.handle(Event(E.IDLE, "codex-a", source="rollout"))
    await w.sup.handle(msg("restart codex-a"))
    await relaunch_registers(w, "codex-a", P1)
    await settle(30)
    assert s.calls == [] and "codex-a restarted." in w.chan.texts(P1)


def script(tmp_path, body):
    f = tmp_path / "fake-claude"
    f.write_text("#!/bin/bash\n" + body)
    f.chmod(f.stat().st_mode | stat.S_IXUSR)
    return ClaudeSessions(str(f))


def test_background_id_and_stop_run_the_cli_in_the_agents_home(tmp_path):
    log = tmp_path / "log"
    s = script(tmp_path, f'echo "$CLAUDE_CONFIG_DIR $*" >> {log}\n[ "$1" = agents ] && cat <<"X"\n{json.dumps(ROWS)}\nX\nexit 0\n')
    home = tmp_path / "home"

    async def go():
        return [await real_background_id(s, home, x) for x in ("s-mine", "s-plain", "s-gone", None)], \
            await s.stop(home, "7853aaaa")
    ids, (ok, _) = asyncio.run(go())
    assert ids == ["7853aaaa", None, None, None] and ok
    assert log.read_text().splitlines() == [f"{home} agents --json"] * 3 + [f"{home} stop 7853aaaa"]


def test_unreadable_list_is_no_background_session_and_a_failed_stop_says_why(tmp_path):
    bad = script(tmp_path, 'echo "boom" >&2; echo "not json"; [ "$1" = agents ]\n')

    async def go():
        return await real_background_id(bad, tmp_path, "s-mine"), await bad.stop(tmp_path, "7853aaaa"), \
            await real_background_id(ClaudeSessions("no-such-claude"), tmp_path, "s-mine")
    unread, (ok, why), missing = asyncio.run(go())
    assert unread is None and missing is None and not ok and why == "rc 1: boom"
