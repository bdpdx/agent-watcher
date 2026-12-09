"""agy (Google's Antigravity CLI): discovery, hooks, transcript steps, usage. Shapes are from agy 1.5.27."""

import asyncio
import io
import json
from pathlib import Path

from agent_watcher import cli
from agent_watcher.detect import from_agy_step, from_hook
from agent_watcher.discovery import AgentRecord, Discovery, agy_transcript, one_shot
from agent_watcher.events import E
from agent_watcher.supervisor import local_name
from agent_watcher.tails import ClaudeTranscriptTailer
from agent_watcher.usage import parse_agy_usage

from .conftest import make_cfg

CONV = "566e666a-ff47-476d-b1b5-e840d96d0501"
STEPS = [
    {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
     "created_at": "2026-12-09T06:35:37Z", "content": "<USER_REQUEST>\njoin project p\n</USER_REQUEST>"},
    {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
     "created_at": "2026-12-09T06:35:37Z", "model": "gemini-4-neon-high", "input_tokens": 2247,
     "cache_read_tokens": 6998, "output_tokens": 268, "tool_calls": [{"name": "run_command", "args": {}}]},
    {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE", "created_at": "2026-12-09T06:35:43Z",
     "content": "Command exited with code 0."},
    {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
     "created_at": "2026-12-09T06:35:44Z", "input_tokens": 2542, "cache_read_tokens": 7005, "content": "DONE"},
]


def write_steps(path: Path, steps) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        for s in steps:
            f.write(json.dumps(s) + "\n")


# ---- discovery ----------------------------------------------------------------------------------------


def test_one_shot_agy_runs():
    assert one_shot("agy", ["agy", "-p", "hi"]) and one_shot("agy", ["agy", "--print=hi"])
    assert one_shot("agy", ["agy", "agentapi", "send-message", "c", "text"])  # Slack delivery, inside the pane
    assert one_shot("agy", ["agy", "--model", "x", "usage"])
    assert not one_shot("agy", ["agy"])
    assert not one_shot("agy", ["agy", "--model", "gemini-4-neon-high", "-i", "join project p"])
    assert not one_shot("agy", ["agy", "--dangerously-skip-permissions", "--effort", "high"])


def test_agy_session_from_last_conversations_then_hooks(tmp_path):
    home, clone = tmp_path / ".gemini", tmp_path / "code" / "rezilient-agy"
    cache = home / "antigravity-cli" / "cache"
    cache.mkdir(parents=True)
    (cache / "last_conversations.json").write_text(json.dumps({str(clone): CONV, "/other": "x"}))
    d = Discovery(lambda cmd: "")
    assert d.agy_session(home, clone) == CONV
    assert d.agy_session(home, tmp_path / "elsewhere") is None
    d.hook_sessions[home] = "from-hook"
    assert d.agy_session(home, clone) == "from-hook"


def test_agy_launch_command_keeps_settings_and_starts_a_new_conversation(tmp_path):
    rec = AgentRecord("agy", Path("~/.gemini").expanduser(), 1, "tmux:%1:/s", tmp_path / "clone",
                      ["agy", "--model", "gemini-4-neon-high", "--continue", "--conversation", "abc",
                       "--dangerously-skip-permissions", "--effort=high"])
    assert rec.launch_command() == (f"cd {tmp_path / 'clone'} && agy --model gemini-4-neon-high "
                                    "--dangerously-skip-permissions --effort=high -i {prompt}")


def test_agy_start_script_gets_the_prompt_with_dash_i(tmp_path):
    cfg = make_cfg(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cfg.start_script = str(bin_dir / "start-{agent}")
    script = bin_dir / "start-gemini-b"  # named after the bot, like every agent's
    script.write_text("#!/bin/bash\n")
    script.chmod(0o755)
    (bin_dir / "start-agy").write_text("#!/bin/bash\n")  # an older setup's: not used
    (bin_dir / "start-agy").chmod(0o755)
    a = cfg.agent_config("gemini-b", "agy", tmp_path / ".gemini", tmp_path, "unused {prompt}")
    from agent_watcher.templates import launch_command
    assert launch_command(a.launch, "demo") == f"{script} -i 'join project demo'"
    assert a.process_names == ["agy"]


def test_local_name_of_agys_home():
    assert local_name(Path("/home/x/.gemini")) == "agy"
    assert local_name(Path("/home/x/.codex-g")) == "codex-g"


# ---- hooks --------------------------------------------------------------------------------------------


def stop(**kw):
    return {"hookEventName": "Stop", "conversationId": CONV, "executionNum": 0, "terminationReason": "NO_TOOL_CALL",
            "error": "", "fullyIdle": True, "cwd": "/w", **kw}


def test_agy_stop_hook_is_idle():
    [ev] = from_hook("Stop", stop(), "agy", "agy")
    assert ev.kind is E.IDLE and ev.data["reason"] == "NO_TOOL_CALL"


def test_agy_stop_hook_errors_are_classified():
    [ev] = from_hook("Stop", stop(terminationReason="ERROR", error="503 UNAVAILABLE: model overloaded"), "agy", "agy")
    assert ev.kind is E.CAPACITY
    [ev] = from_hook("Stop", stop(terminationReason="ERROR", error="429 RESOURCE_EXHAUSTED"), "agy", "agy")
    assert ev.kind is E.RATE_LIMIT
    [ev] = from_hook("Stop", stop(terminationReason="ERROR", error="something odd"), "agy", "agy")
    assert ev.kind is E.IDLE and ev.data["text"] == "something odd"
    [ev] = from_hook("Stop", stop(terminationReason="USER_CANCELED"), "agy", "agy")
    assert ev.kind is E.IDLE and ev.data["aborted"]


def test_agy_hooks_from_subagents_are_ignored():
    assert from_hook("Stop", stop(rootConversationId="root", conversationId="sub"), "agy", "agy") == []
    assert from_hook("Stop", stop(rootConversationId=CONV), "agy", "agy")  # its own root: the agent itself


def test_agy_session_start_hook():
    [ev] = from_hook("SessionStart", {"hookEventName": "SessionStart", "conversationId": CONV}, "agy", "agy")
    assert ev.kind is E.SESSION_START


def test_agy_hook_prints_an_empty_object_and_never_fails(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(stop())))
    monkeypatch.setenv("AGENT_WATCHER_SOCK", "/nonexistent/watcher.sock")  # no daemon: still exits 0
    assert cli.hook("agy") == 0
    assert json.loads(capsys.readouterr().out) == {}


def test_install_agy_hooks_keeps_other_groups(tmp_path, capsys):
    path = tmp_path / "config" / "hooks.json"
    path.parent.mkdir(parents=True)
    other = {"slack-agent-chat": {"Stop": [{"command": "x agy-stop-hook", "timeout": 15, "type": "command"}]}}
    path.write_text(json.dumps(other))
    assert cli.install_agy_hooks(dry_run=True, home=tmp_path) == 0
    assert json.loads(path.read_text()) == other
    assert cli.install_agy_hooks(dry_run=False, home=tmp_path) == 0
    doc = json.loads(path.read_text())
    assert doc["slack-agent-chat"] == other["slack-agent-chat"]
    assert set(doc["agent-watcher"]) == {"SessionStart", "Stop"}
    assert doc["agent-watcher"]["Stop"][0]["command"].endswith("hook --kind agy")
    assert list(tmp_path.glob("config/hooks.json.bak-agent-watcher-*"))
    assert cli.install_agy_hooks(dry_run=False, home=tmp_path) == 0
    assert "already installed" in capsys.readouterr().out


# ---- transcript ---------------------------------------------------------------------------------------


def test_agy_steps():
    [w] = from_agy_step(json.dumps(STEPS[0]), "agy", 1000)
    assert w.kind is E.WORKING and w.ts == 1796798137.0
    [c] = from_agy_step(json.dumps(STEPS[1]), "agy", 1000)
    assert c.kind is E.CONTEXT and c.data == {"tokens": 2247 + 6998, "window": 1000}
    assert from_agy_step(json.dumps(STEPS[2]), "agy", 1000) == []
    [k] = from_agy_step(json.dumps({"type": "CHECKPOINT", "created_at": "2026-12-09T07:00:00Z"}), "agy", 1000)
    assert k.kind is E.COMPACTION
    [s] = from_agy_step(json.dumps({"type": "SYSTEM_MESSAGE", "content": "Slack notice"}), "agy", 1000)
    assert s.kind is E.WORKING
    assert from_agy_step("not json", "agy", 1000) == []


def test_agy_transcript_baseline_then_follow(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.agy_context_window = 1_000_000
    path = agy_transcript(tmp_path / ".gemini", CONV)
    write_steps(path, STEPS + [{"type": "CHECKPOINT"}])
    events = []

    async def emit(ev):
        events.append(ev)

    async def go():
        t = ClaudeTranscriptTailer(cfg, emit)
        await t.follow("agy", str(path), "agy")
        base = list(events)
        events.clear()
        write_steps(path, [{"type": "SYSTEM_MESSAGE", "content": "x"}, {"type": "CHECKPOINT"},
                           {"type": "PLANNER_RESPONSE", "input_tokens": "100", "cache_read_tokens": "50"}])
        await t.scan_once()
        return base

    base = asyncio.run(go())
    assert [(e.kind, e.data.get("count"), e.data.get("tokens")) for e in base] == [
        (E.COMPACTION, 1, None), (E.CONTEXT, None, 2542 + 7005)]
    assert [(e.kind, e.data.get("count"), e.data.get("tokens")) for e in events] == [
        (E.WORKING, None, None), (E.COMPACTION, 2, None), (E.CONTEXT, None, 150)]


# ---- usage --------------------------------------------------------------------------------------------

USAGE = ("Gemini Models\tWeekly Limit Remaining\t100%\t2026-12-16T06:17:58Z\n"
         "Gemini Models\tFive Hour Limit Remaining\t99%\t2026-12-09T11:17:58Z\n"
         "Claude and GPT models\tWeekly Limit Remaining\t100%\t\n"
         "Claude and GPT models\tFive Hour Limit Remaining\t72%\t2026-12-09T09:00:00Z\n")


def test_parse_agy_usage():
    w = parse_agy_usage(USAGE, now=5.0)
    assert set(w) == {"week", "session", "other_week", "other_session"}
    assert w["week"].left_pct == 100 and w["week"].resets_at == 1797401878.0
    assert w["session"].left_pct == 99 and w["session"].observed_at == 5.0
    assert w["other_week"].resets_at is None
    assert w["other_session"].left_pct == 72
    assert parse_agy_usage("Fetching usage...\nerror: not signed in\n") == {}


# ---- supervisor ---------------------------------------------------------------------------------------


async def test_agy_agent_joins_and_posts_its_usage_line(tmp_path):
    from agent_watcher.usage import fmt_reset

    from .conftest import FakeTerminal, record
    from .test_supervisor import settle
    from .test_usage import make_sup

    cfg, sup, chan = make_sup(tmp_path, FakeTerminal(), kind_names=())
    rec = record(tmp_path, "agy", "2026-10-06-ui-fixes", session=CONV, kind="agy")
    sup.apply_discovery([rec])
    assert cfg.agents["agy"].kind == "agy" and cfg.agents["agy"].launch.endswith("-i {prompt}")
    await settle(3)
    chan.posts.clear()
    windows = parse_agy_usage(USAGE, now=sup.now())
    from agent_watcher.events import Event
    await sup.handle(Event(E.USAGE, "agy", {"windows": windows}, source="agy usage"))
    await sup.tick()
    await settle(5)
    week, session = fmt_reset(1797401878, sup.now()), fmt_reset(1796815078, sup.now())
    line = next(t for t in chan.texts() if t.startswith("agy usage:"))
    assert line.startswith(f"agy usage: session 99% left ({session}); week 100% left ({week}); ")
    assert "Claude/GPT session 72% left" in line


# ---- screen (agy 1.5.27 captures) ---------------------------------------------------------------------

from agent_watcher.actuator import ESC, Actuator  # noqa: E402
from agent_watcher.detect import (AGY_WORKING, agy_dialog, agy_dialog_action, agy_tool_calls,  # noqa: E402
                                  composer_draft)

FULL, SHORT = "─" * 115, "─" * 60
FOOTER = "? for shortcuts" + " " * 65 + "accept-edits · Gemini 4 Neon · high"


def box(draft: str, above: str = "  OK", below: str = "", footer: str = FOOTER) -> str:
    return f"{SHORT}\n> Run the shell command: sleep 20\n{above}\n{FULL}\n> {draft}\n{FULL}\n{below}{footer}"


def test_agy_prompt_box():
    assert composer_draft(box(""), "agy") == ""
    assert composer_draft(box("Accept-edits mode: file edits auto-approved (shift+tab to cycle)"), "agy") == ""
    assert composer_draft(box("Auto mode: edits & safe commands auto-approved (shift+tab to cycle)"), "agy") == ""
    assert composer_draft(box("hello draft text"), "agy") == "hello draft text"
    wrapped = box("hello draft textmore words that should wrap around the edge\n  exceed the width")
    assert composer_draft(wrapped, "agy") == "hello draft textmore words that should wrap around the edge\nexceed the width"
    tasks = f"  ● [23:36:11] sleep 300 running\n{FULL}\n"
    assert composer_draft(box("", below=tasks, footer=FOOTER + " · 1 task(s) · /tasks"), "agy") == ""
    queued = "  Press up to edit queued messages" + " " * 20 + "accept-edits · Gemini 4 Neon · high"
    assert composer_draft(box("", footer=queued), "agy") == ""


def test_agy_prompt_box_not_showing():
    menu = (f"{FULL}\n> /qu\n{FULL}\n> /exit (quit)    Exit the CLI\n  /usage (quota)  View model quota usage\n"
            "  ↑/↓ Navigate · enter Select · tab Complete\nesc to cancel")
    assert composer_draft(menu, "agy") is None
    trust = ("Do you trust the contents of this project?\n> Yes, I trust this folder\n  No, exit\n"
             "  ↑/↓ Navigate · enter Confirm\n" + " " * 80 + "accept-edits · Gemini 4 Neon · high")
    assert composer_draft(trust, "agy") is None
    assert composer_draft(DIALOG, "agy") is None
    assert composer_draft(f"{SHORT}\n> an old prompt\n  OK\n{SHORT}\n> another\npikachu:~$ ", "agy") is None


def test_agy_working_spinner():
    working = box("", above="⣾  Running command... 5s\n└ Tip: Use /cs to search in your codebase.",
                  footer="esc to cancel" + " " * 60 + "accept-edits · Gemini 4 Neon · high")
    assert AGY_WORKING.search(working) and not AGY_WORKING.search(box(""))


DIALOG = f"""> Run exactly this shell command
● Ran (echo aaaa) (ctrl+o to expand)
Command
{FULL}
Requesting permission for:
   echo
aaaaaaaaaa-bbbbbbbbbb-cccccccccc-dddddddddd
-kkkkkkkkkk-llllllllll
word2 word3
Run this command?
> 1. Yes, run command
  2. Yes, and always allow in this conversation for commands that start with 'echo'
  3. Yes, and always allow for commands that start with 'echo' (Persist to settings.json)
  4. No, cancel
  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command
esc to cancel                                                                   accept-edits · Gemini 4 Neon · high"""
STEP = {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {
    "CommandLine": json.dumps("echo aaaaaaaaaa-bbbbbbbbbb-cccccccccc-dddddddddd-kkkkkkkkkk-llllllllll word2 word3"),
    "WaitMsBeforeAsync": "5000", "toolSummary": "\"Echo long string\""}}]}


def test_agy_permission_prompt_takes_the_exact_command_from_the_transcript():
    d = agy_dialog(DIALOG)
    assert d["title"] == "Command" and d["question"] == "Run this command?"
    calls = agy_tool_calls(STEP)
    assert calls[0][1]["WaitMsBeforeAsync"] == 5000
    assert agy_dialog_action(d, calls) == ("Bash", {
        "command": "echo aaaaaaaaaa-bbbbbbbbbb-cccccccccc-dddddddddd-kkkkkkkkkk-llllllllll word2 word3", "cwd": None})
    other = agy_tool_calls({"type": "PLANNER_RESPONSE", "tool_calls": [
        {"name": "run_command", "args": {"CommandLine": json.dumps("echo something else")}}]})
    assert agy_dialog_action(d, other) is None  # never the screen's own (wrapped) text
    assert agy_dialog(box("")) is None


def test_agy_dialog_keys_match_the_prompt(tmp_path):
    import re
    cfg = make_cfg(tmp_path)
    k = cfg.keys["agy"]
    assert (k.allow, k.deny) == ("1", "4") and re.search(k.dialog_regex, DIALOG)
    assert not re.search(k.dialog_regex, box(""))


class AgyTUI:
    def __init__(self, working=False, draft=""):
        self.sent, self.working, self.draft, self.gone = [], working, draft, False

    def bound(self, agent):
        return True

    async def screen_text(self, agent):
        if self.gone:
            return "pikachu:~/code/x$ "
        above = "⣾  Generating..." if self.working else "  OK"
        return box(self.draft, above=above)

    async def send_raw(self, agent, data):
        self.sent.append(data)
        if data == ESC:
            self.working = False
        if data == "\r" and self.sent[-2:-1] == ["/quit"]:
            self.gone = True

    async def job_name(self, agent):
        return "bash" if self.gone else "agy"


def agy_actuator(tmp_path, term):
    cfg = make_cfg(tmp_path)
    cfg.agents["agy"] = cfg.agent_config("agy", "agy", tmp_path / ".gemini", tmp_path, "agy -i {prompt}")
    return Actuator(cfg, term, tmp_path / "audit.log")


async def test_agy_quit(tmp_path):
    term = AgyTUI()
    assert await agy_actuator(tmp_path, term).quit("agy", "restart") == (True, "/quit")
    assert term.sent == ["/quit", "\r"]


async def test_agy_running_turn_is_interrupted_first(tmp_path):
    term = AgyTUI(working=True)
    ok, how = await agy_actuator(tmp_path, term).quit("agy", "restart")
    assert ok and how == "Esc, /quit" and term.sent == [ESC, "/quit", "\r"]


async def test_agy_draft_stops_the_quit_and_idle_reads_the_screen(tmp_path):
    term = AgyTUI(draft="half a thought")
    act = agy_actuator(tmp_path, term)
    assert await act.quit("agy", "restart") == (False, "a draft is in the prompt box: 'half a thought'")
    assert term.sent == []
    term.draft = ""
    assert await act.screen_idle("agy")
    term.working = True
    assert not await act.screen_idle("agy")
