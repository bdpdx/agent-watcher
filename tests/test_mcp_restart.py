import asyncio
import json
import sqlite3
import time

from agent_watcher.codex_daemon import daemon_started, mcp_failures
from agent_watcher.detect import from_codex_main_line
from agent_watcher.events import E, Event
from agent_watcher.templates import T, render

from .conftest import P1
from .test_supervisor import audit, settle, world  # noqa: F401 (fixture)

# codex-f1's log on 2026-12-07 (Codex 0.174.0), shortened
BODY = ('session_loop{thread_id=01a252b7}:thread_spawn{otel.name="thread_spawn"}:session_init:mcp.request: MCP server '
        'startup failed server_name="rezilient_interactive_playwright" error=handshaking with MCP server failed: '
        'connection closed: initialize response: connection closed: initialize response')
PID = {"pid": 304990, "processStartTime": "Mon Dec  7 08:55:33 2026", "processIdentity": {"startTicks": 1}}


def make_log(home, rows):
    home.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(home / "logs_2.sqlite")
    con.execute("CREATE TABLE logs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, ts_nanos INTEGER NOT "
                "NULL, level TEXT NOT NULL, target TEXT NOT NULL, feedback_log_body TEXT)")
    for ts, level, body in rows:
        con.execute("INSERT INTO logs (ts, ts_nanos, level, target, feedback_log_body) VALUES (?, 0, ?, ?, ?)",
                    (ts, level, "codex_mcp::rmcp_client", body))
    con.commit()
    con.close()


def test_mcp_failures_reads_the_running_daemons_failures(tmp_path):
    make_log(tmp_path, [(100, "WARN", BODY), (200, "WARN", BODY.replace("rezilient_interactive", "other")),
                        (300, "INFO", BODY), (400, "WARN", "something else")])
    (tmp_path / "logs_1.sqlite").write_text("an older log database: not read")
    assert mcp_failures(tmp_path, 150) == [(200.0, "other_playwright", "handshaking with MCP server failed: "
                                            "connection closed: initialize response: connection closed: "
                                            "initialize response")]
    assert [f[1] for f in mcp_failures(tmp_path, 0)] == ["rezilient_interactive_playwright", "other_playwright"]
    assert mcp_failures(tmp_path / "nowhere", 0) == []


def test_daemon_started_reads_the_pid_file(tmp_path):
    assert daemon_started(tmp_path) is None
    (tmp_path / "app-server-daemon").mkdir()
    (tmp_path / "app-server-daemon" / "daemon.pid").write_text(json.dumps(PID))
    assert daemon_started(tmp_path) == time.mktime((2026, 12, 7, 8, 55, 33, 0, 0, -1))
    (tmp_path / "app-server-daemon" / "daemon.pid").write_text("{}")
    assert daemon_started(tmp_path) is None


def test_agent_messages_come_from_the_rollout():
    line = {"timestamp": "2026-12-07T22:43:28.371Z", "type": "response_item",
            "payload": {"type": "message", "role": "assistant", "phase": "final_answer",
                        "content": [{"type": "output_text", "text": "Stopped at a safe point. NOW PAUSED"}]}}
    [ev] = from_codex_main_line(json.dumps(line), "codex-a")
    assert ev.kind is E.AGENT_TEXT and ev.data == {"text": "Stopped at a safe point. NOW PAUSED",
                                                   "phase": "final_answer"}
    user = dict(line, payload=dict(line["payload"], role="user"))
    assert from_codex_main_line(json.dumps(user), "codex-a") == []


class FakeDaemon:
    """codex-a's daemon has an MCP server that failed to start; a restart gives a new daemon without failures."""

    def __init__(self, failing=("rezilient_interactive_playwright",), restart_ok=True):
        self.start, self.failing, self.restart_ok = 1000.0, list(failing), restart_ok
        self.calls = []

    async def started(self, home):
        return self.start

    async def mcp_failures(self, home, since):
        self.calls.append(("mcp_failures", home.name, since))
        if home.name != "home-codex-a" or since > self.start:
            return []
        return [(self.start + 5, s, "handshaking with MCP server failed: connection closed") for s in self.failing]

    async def restart(self, home, timeout=120):
        self.calls.append(("restart", home.name))
        if not self.restart_ok:
            return False, "rc 1: no daemon"
        self.start = time.time()
        return True, "restarted"

    async def version(self, home, timeout=30):
        return None


async def setup(world, mode="live", **daemon):
    w = await world()
    w.cfg.modes["mcp_restart"] = mode
    t = w.cfg.timing
    t.mcp_pause_timeout_s, t.mcp_resume_timeout_s, t.mcp_reconnect_timeout_s = 1, 0.5, 1
    t.mcp_reconnect_step_s = 0.01
    w.term.prompt_box = True
    w.sup.codex_daemon = FakeDaemon(**daemon)
    return w


async def say(w, text, agent="codex-a", end_turn=False):
    await w.sup.handle(Event(E.AGENT_TEXT, agent, {"text": text, "phase": "final_answer"}, source="rollout"))
    if end_turn:
        await w.sup.handle(Event(E.IDLE, agent, source="rollout"))


async def started_flow(w):
    await w.sup.tick()
    await settle()
    flow = w.sup.agents["codex-a"].flow
    assert flow is not None
    return flow


async def test_paused_restarted_resumed(world):
    w = await setup(world)
    flow = await started_flow(w)
    assert w.term.lines("codex-a") == [render(T.MCP_PAUSE)]
    assert any("MCP server rezilient_interactive_playwright failed to start" in t and "Asking it to pause" in t
               for t in w.chan.texts(P1))
    await say(w, "I'll stop at the next safe point and say NOW PAUSED")  # commentary: its turn goes on
    await settle()
    assert ("restart", "home-codex-a") not in w.sup.codex_daemon.calls
    await say(w, "Stopped. NOW PAUSED", end_turn=True)
    await settle(10)
    assert ("restart", "home-codex-a") in w.sup.codex_daemon.calls
    assert w.term.lines("codex-a")[-1] == render(T.MCP_RESUME)
    await say(w, "NOW RESUMED")
    await asyncio.wait_for(flow, 2)
    assert w.chan.texts(P1)[-1] == ("codex-a: restarted its background Codex server for MCP server "
                                    "rezilient_interactive_playwright; it resumed work.")
    assert [x["action"] for x in audit(w.cfg) if x["behavior"] == "mcp_restart"] == \
        ["MCP_PAUSE", "DAEMON_RESTART", "MCP_RESUME", "MCP_RESUMED"]
    assert w.notes.notes == []
    # the new daemon has no failures: nothing more happens
    w.sup.mcp_next_check.clear()
    await w.sup.tick()
    await settle()
    assert w.sup.agents["codex-a"].flow is flow


async def test_not_resumed_tells_the_gm_it_is_stuck(world):
    w = await setup(world)
    flow = await started_flow(w)
    await say(w, "NOW PAUSED", end_turn=True)
    await asyncio.wait_for(flow, 5)
    assert w.chan.texts(P1)[-1] == ("codex-a: is stuck: it didn't say NOW RESUMED after its background Codex server "
                                    "was restarted. GM (claude-a): it needs the owner to resume it by hand.")
    assert len(w.notes.notes) == 1 and "resume it" in w.notes.notes[0]


async def test_not_paused_restarts_nothing(world):
    w = await setup(world)
    flow = await started_flow(w)
    await asyncio.wait_for(flow, 5)
    assert ("restart", "home-codex-a") not in w.sup.codex_daemon.calls
    assert render(T.MCP_RESUME) not in w.term.lines("codex-a")
    assert "didn't say NOW PAUSED" in w.chan.texts(P1)[-1] and len(w.notes.notes) == 1


async def test_failed_restart_still_asks_it_to_resume(world):
    w = await setup(world, restart_ok=False)
    flow = await started_flow(w)
    await say(w, "NOW PAUSED", end_turn=True)
    await settle(10)
    assert w.term.lines("codex-a")[-1] == render(T.MCP_RESUME)
    await say(w, "NOW RESUMED")
    await asyncio.wait_for(flow, 2)
    assert any("couldn't restart its background Codex server (rc 1: no daemon)" in t for t in w.chan.texts(P1))
    assert any("restart failed" in n for n in w.notes.notes)


async def test_failing_again_after_a_restart_is_reported_once_not_restarted(world):
    w = await setup(world)
    flow = await started_flow(w)
    await say(w, "NOW PAUSED", end_turn=True)
    await settle(10)
    await say(w, "NOW RESUMED")
    await asyncio.wait_for(flow, 2)
    d = w.sup.codex_daemon
    d.start = time.time() + 1  # the new daemon fails too
    for _ in range(2):
        w.sup.mcp_next_check.clear()
        await w.sup.tick()
        await settle()
    assert [c for c in d.calls if c[0] == "restart"] == [("restart", "home-codex-a")]
    again = [t for t in w.chan.texts(P1) if "failed to start again" in t]
    assert len(again) == 1 and "it needs the owner" in again[0]


async def test_a_daemons_failures_are_handled_once(world):
    w = await setup(world)
    flow = await started_flow(w)
    await asyncio.wait_for(flow, 5)  # never paused: left to the owner
    w.sup.mcp_next_check.clear()
    await w.sup.tick()
    await settle()
    assert w.sup.agents["codex-a"].flow is flow
    assert sum("Asking it to pause" in t for t in w.chan.texts(P1)) == 1


async def test_dry_and_off(world):
    w = await setup(world, mode="dry")
    await w.sup.tick()
    await settle()
    assert w.sup.agents["codex-a"].flow is None and w.term.lines("codex-a") == []
    assert not any("MCP" in t for t in w.chan.texts(P1))
    assert [(x["mode"], x["action"]) for x in audit(w.cfg) if x["behavior"] == "mcp_restart"] == \
        [("dry", "MCP_RESTART")]
    w.cfg.modes["mcp_restart"] = "off"
    w.sup.codex_daemon.calls.clear()
    w.sup.mcp_next_check.clear()
    await w.sup.tick()
    await settle()
    assert w.sup.codex_daemon.calls == []


async def test_checks_only_codex_agents_at_its_interval(world):
    w = await setup(world, mode="dry")
    await w.sup.tick()
    await settle()
    await w.sup.tick()
    await settle()
    homes = sorted(c[1] for c in w.sup.codex_daemon.calls)
    assert homes == ["home-codex-a", "home-codex-g"]


IDLE = "• Done.\n\n› {draft}\n\n  GPT-6.2-Sol medium · ~/code/x · Context 9% used\n  ? for shortcuts"


async def test_resume_waits_for_the_reconnect_and_presses_enter_until_it_is_sent(world):
    """codex-f, 2026-12-07: the resume line was typed while Codex showed "Reconnecting to server…", and every Enter
    was lost."""
    w = await setup(world)
    w.cfg.timing.mcp_reconnect_timeout_s = 2
    flow = await started_flow(w)
    resume = render(T.MCP_RESUME)
    w.term.screens["codex-a"] = IDLE.format(draft="").replace("• Done.", "• Reconnecting to server… (3s)")
    enters_while_reconnecting = []

    async def send_raw(agent, data, orig=w.term.send_raw):
        await orig(agent, data)
        screen = w.term.screens.get(agent, "")
        if agent == "codex-a" and data == resume:
            w.term.screens[agent] = screen.replace("› ", f"› {resume}", 1)  # it stays in the prompt box
        if agent == "codex-a" and data == "\r" and "Reconnecting" in screen:
            enters_while_reconnecting.append(1)
    w.term.send_raw = send_raw
    await say(w, "NOW PAUSED", end_turn=True)
    await settle(10)
    assert resume not in w.term.sent.get("codex-a", [])  # not typed while it reconnects
    w.term.screens["codex-a"] = IDLE.format(draft="")  # reconnected; the next Enter is also lost
    for _ in range(100):
        await asyncio.sleep(0.02)
        if resume in w.term.sent["codex-a"]:
            break
    await settle(5)
    assert w.term.sent["codex-a"].count("\r") >= 3  # the actuator's own Enter and retries, then the flow's
    w.term.screens["codex-a"] = IDLE.format(draft="")  # finally sent
    await say(w, "NOW RESUMED")
    await asyncio.wait_for(flow, 3)
    assert enters_while_reconnecting == [] and "it resumed work" in w.chan.texts(P1)[-1]


async def test_reconnect_that_gave_up_is_retried_with_ctrl_r(world):
    w = await setup(world)
    w.cfg.timing.mcp_reconnect_timeout_s = 2
    flow = await started_flow(w)
    gave_up = IDLE.format(draft="").replace("• Done.", "■ Automatic reconnect timed out while loading session settings.")
    w.term.screens["codex-a"] = gave_up

    async def send_raw(agent, data, orig=w.term.send_raw):
        await orig(agent, data)
        if agent == "codex-a" and data == "\x12":
            w.term.screens[agent] = IDLE.format(draft="")  # reconnected
    w.term.send_raw = send_raw
    await say(w, "NOW PAUSED", end_turn=True)
    for _ in range(100):
        await asyncio.sleep(0.02)
        if render(T.MCP_RESUME) in w.term.sent["codex-a"]:
            break
    assert w.term.sent["codex-a"].count("\x12") == 1
    assert w.term.sent["codex-a"].index("\x12") < w.term.sent["codex-a"].index(render(T.MCP_RESUME))
    await say(w, "NOW RESUMED")
    await asyncio.wait_for(flow, 3)
