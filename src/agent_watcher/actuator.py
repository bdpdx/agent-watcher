"""The only path from agent-watcher to a terminal. Accepts template ids, never free text."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
import shutil
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Literal, Protocol

from .config import Mode, ModelRotation, WatcherConfig
from .detect import AGY_WORKING as _AGY_WORKING, CODEX_WORKING as _CODEX_WORKING, codex_status_effort, composer_draft, \
    menu_items, screen_lines
from .usage import Window, parse_usage_screen
from .templates import T, launch_command, render

log = logging.getLogger(__name__)

UP, DOWN, ESC, ENTER, BACKSPACE = "\x1b[A", "\x1b[B", "\x1b", "\r", "\x7f"
CTRL_E, CLAUDE_STASH = "\x05", "\x13"  # end of line; Claude's prompt stash (ctrl+s), restored after the next submit
# Claude's /usage screen is open while its tab header shows, or its "Esc to cancel" footer just below its own last
# lines (permission dialogs say "Esc to cancel" too). It can be taller than the terminal, so the header may have
# scrolled away; the prompt box stays visible below it. From about 2.1.356 the screen replaces the prompt box and ends
# with "←/→ to switch · … · esc to close" (which a narrow pane wraps).
_USAGE_FOOTER = re.compile(r"^\s*←/→\s+to\s+switch\b(?:(?!\n\s*\n)[\s\S]){0,200}\besc\s+to\s+close\s*\Z", re.M)
_USAGE_OPEN = re.compile(_USAGE_FOOTER.pattern + r"|^\s*Settings\s+Status\s+Config\s+Usage|"
                         r"(Usage credits|d to day · w to week|% used)[^\n]*\n([^\n]*\n){0,4}\s*Esc to cancel\s*$", re.M)
# A Claude turn in progress: "esc to interrupt", or the spinner line, e.g. "✢ Roosting… (20m 52s · ↓ 32.1k tokens)"
_CLAUDE_WORKING = re.compile(r"esc to interrupt|^\s*\S\s+\S+…\s+\((\d+h\s*)?(\d+m\s*)?\d+s\b", re.I | re.M)


# Codex's status line while it has background terminals ("1 background terminal running · /ps to view · /stop …")
_CODEX_BACKGROUND = re.compile(r"\d+ background terminals? running")
# Claude's exit menu when scheduled or background work would stop: option 1 must be the highlighted one
_CLAUDE_BG_MENU = re.compile(r"Background work is running")
_CLAUDE_BG_EXIT = re.compile(r"^\s*❯\s*1\.\s*Exit and stop tasks", re.M)


def _working(kind: str) -> re.Pattern:
    """What shows on the agent's screen while a turn is in progress."""
    return {"claude": _CLAUDE_WORKING, "agy": _AGY_WORKING}.get(kind, _CODEX_WORKING)


class Terminal(Protocol):
    """What the actuator and supervisor need from the agent's terminal (faked in tests)."""

    def bound(self, agent: str) -> bool: ...

    async def send_raw(self, agent: str, data: str) -> None: ...

    async def job_name(self, agent: str) -> str | None: ...

    async def screen_text(self, agent: str) -> str: ...


class Notifier(Protocol):
    async def notify(self, title: str, message: str) -> None: ...


class MacNotifier:
    async def notify(self, title: str, message: str) -> None:
        def q(s: str) -> str:
            return s.replace("\\", "\\\\").replace('"', '\\"')[:200]
        proc = await asyncio.create_subprocess_exec(
            "osascript", "-e", f'display notification "{q(message)}" with title "{q(title)}"',
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await proc.wait()


class CommandNotifier:
    """Logs each notification and, with an argv, runs it with the title and message as its last two arguments.
    No shell: the message can quote an agent's output."""

    def __init__(self, argv: list[str], timeout_s: float = 10):
        self.argv = argv
        self.timeout_s = timeout_s

    async def notify(self, title: str, message: str) -> None:
        log.warning("notify: %s: %s", title, message)
        if not self.argv:
            return
        try:
            proc = await asyncio.create_subprocess_exec(*self.argv, title, message[:200],
                                                        stdout=asyncio.subprocess.DEVNULL,
                                                        stderr=asyncio.subprocess.DEVNULL)
        except OSError as e:
            log.warning("notify command %s failed: %s", self.argv[0], e)
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=self.timeout_s)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            log.warning("notify command %s timed out", self.argv[0])


def make_notifier(command: list[str]) -> Notifier:
    """[notify] command if set, else this desktop's notifications; with no desktop tool, watcher.log only."""
    if command:
        return CommandNotifier(command)
    if sys.platform == "darwin":
        return MacNotifier()
    return CommandNotifier(["notify-send", "--"] if shutil.which("notify-send") else [])


MODEL_MENU = re.compile(r"Select Model and Effort|Select Reasoning Level")
# Codex, on a cyber block while Daybreak is off (even on Daybreak Blue): "Turn on Daybreak for your next request?"
# over "1. Enable Daybreak" / "2. Not now". It replaces the prompt box until it's answered.
DAYBREAK_DIALOG = re.compile(r"Turn on Daybreak for your next request\?")
_DAYBREAK_ENABLE = "Enable Daybreak"


class Actuator:
    def __init__(self, cfg: WatcherConfig, terminal: Terminal, audit_path: Path, now=time.time):
        self.cfg = cfg
        self.term = terminal
        self.audit_path = audit_path
        self.now = now
        self.locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.last_owner_key: dict[str, float] = {}
        audit_path.parent.mkdir(parents=True, exist_ok=True)

    async def save_screen(self, agent: str, why: str) -> str:
        """Keep the agent's screen when a keystroke step fails, so the cause can be seen later. The file's path, or ""
        if the screen couldn't be read. The newest 200 are kept."""
        try:
            text = await self.term.screen_text(agent)
            folder = self.audit_path.parent / "screens"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{agent}-{dt.datetime.fromtimestamp(self.now()).strftime('%Y%m%d-%H%M%S')}.txt"
            path.write_text(f"{why}\n\n" + "\n".join(screen_lines(text)) + "\n")
            for old in sorted(folder.glob("*.txt"), key=lambda f: f.stat().st_mtime)[:-200]:
                old.unlink(missing_ok=True)
        except (OSError, RuntimeError) as e:
            log.warning("%s: couldn't save the screen: %s", agent, e)
            return ""
        return str(path)

    def audit(self, agent: str, behavior: str, mode: Mode, action: str, detail: str, why: str = "") -> None:
        rec = {"ts": round(self.now(), 3), "agent": agent, "behavior": behavior, "mode": mode,
               "action": action, "detail": detail, "why": why}
        with self.audit_path.open("a") as f:
            f.write(json.dumps(rec) + "\n")
        log.info("%s %s %s %s: %s %s", "DID" if mode == "live" else "WOULD", agent, behavior, action, detail[:200], why)

    async def _wait_owner_quiet(self, agent: str) -> None:
        grace = self.cfg.timing.owner_typing_grace_s
        for _ in range(240):  # at most ~ grace*240; owner typing continuously is unusual
            last = self.last_owner_key.get(agent, 0)
            remaining = last + grace - self.now()
            if remaining <= 0:
                return
            await asyncio.sleep(min(remaining, grace))

    async def _send_line(self, agent: str, text: str) -> None:
        await self.term.send_raw(agent, text)
        await asyncio.sleep(self.cfg.timing.submit_delay_s)
        await self.term.send_raw(agent, "\r")
        # Enter can be lost while a long paste is still settling: on 2026-11-24 CYBER_RESET sat unsent in both Codex
        # prompt boxes. While the line is still in the prompt box, press Enter again.
        a = self.cfg.agents.get(agent)
        if a is None:
            return
        head = " ".join(text.split())[:40]
        for _ in range(3):
            await asyncio.sleep(2 * self.cfg.timing.submit_delay_s)
            draft = composer_draft(await self.term.screen_text(agent), a.kind)
            if not draft or not " ".join(draft.split()).startswith(head):
                return
            log.info("%s: the line is still in the prompt box; pressing Enter again", agent)
            await self.term.send_raw(agent, "\r")

    async def type(self, agent: str, behavior: str, t: T, actions: list[str] | None = None, why: str = "") -> bool:
        """Type a template and submit it. Returns True if actually sent."""
        text = render(t, actions)

        async def go():
            await self._clear_usage_screen(agent)  # it would take the text as its own keys ("f" starts a fix)
            await self._send_line(agent, text)
        return await self._do(agent, behavior, t.value, text, why, go)

    async def type_now(self, agent: str, behavior: str, t: T, actions: list[str] | None = None,
                       why: str = "") -> bool:
        """Submit a template now, even mid-turn: the agent reads it at its next tool call or turn end (Enter queues
        it; nothing interrupts the turn). A quiet draft in the prompt box is moved aside and put back. False, with
        nothing typed, when the prompt box isn't on screen or a draft can't be moved safely; type() later instead."""
        mode = self.cfg.mode(behavior)
        if mode != "live" or not self.term.bound(agent):
            await self.type(agent, behavior, t, actions, why)  # audits what it would type; done either way
            return True
        text = render(t, actions)
        kind = self.cfg.agents[agent].kind
        async with self.locks[agent]:
            await self._wait_owner_quiet(agent)
            draft = await self._quiet_draft(agent, kind)
            if draft is None:
                return False
            ok, how = await self._submit_around(agent, kind, text, draft)
        if ok:
            self.audit(agent, behavior, mode, t.value, text, why + (f" [{how}]" if how else ""))
        else:
            log.info("%s: not typing now (%s); waiting for idle", agent, how)
        return ok

    async def _quiet_draft(self, agent: str, kind: str) -> str | None:
        """The prompt box's draft once nobody is changing it; None if the box isn't showing (or a dialog is)."""
        dialog = re.compile(self.cfg.keys[kind].dialog_regex)
        for _ in range(12):
            text = await self.term.screen_text(agent)
            draft = composer_draft(text, kind)
            plain = "\n".join(screen_lines(text))
            if draft is None or dialog.search(plain) or (kind == "claude" and _USAGE_OPEN.search(plain)):
                return None
            if not draft:
                return ""
            start = self.now()
            while self.now() - start < self.cfg.timing.draft_watch_s:
                await asyncio.sleep(min(0.5, self.cfg.timing.draft_watch_s))
                if self.last_owner_key.get(agent, 0) >= start or \
                        composer_draft(await self.term.screen_text(agent), kind) != draft:
                    break
            else:
                return draft
            await self._wait_owner_quiet(agent)  # someone is typing: let them finish, then look again
        return None

    async def _submit_around(self, agent: str, kind: str, text: str, draft: str) -> tuple[bool, str]:
        if not draft:
            await self._send_line(agent, text)
            return True, ""
        if kind == "claude":  # the stash keeps the draft exactly (newlines, pastes) and restores it after Enter
            await self.term.send_raw(agent, CLAUDE_STASH)
            if await self._screen_shows_draft(agent, kind, "") is None:
                return False, f"the draft did not stash: {draft[:80]!r}"
            await self._send_line(agent, text)
            if await self._screen_shows_draft(agent, kind, draft) is None:
                log.warning("%s: the stashed draft did not come back: %r", agent, draft[:200])
                return True, "draft stashed; it did not come back"
            return True, "draft stashed and restored"
        if "\n" in draft:  # Codex has no stash; a wrapped or multi-line draft can't be retyped exactly
            return False, "a multi-line draft is in the prompt box"
        await self.term.send_raw(agent, CTRL_E)
        await self.term.send_raw(agent, BACKSPACE * len(draft))
        if await self._screen_shows_draft(agent, kind, "") is None:
            log.warning("%s: the draft did not clear; nothing typed", agent)
            return False, "the draft did not clear"
        await self._send_line(agent, text)
        await self.term.send_raw(agent, draft)
        if await self._screen_shows_draft(agent, kind, draft) is None:
            log.warning("%s: the retyped draft doesn't match: %r", agent, draft[:200])
            return True, "draft moved aside; retyping it may not match"
        return True, "draft moved aside and retyped"

    async def _screen_shows_draft(self, agent: str, kind: str, draft: str) -> str | None:
        deadline = self.now() + self.cfg.timing.menu_timeout_s
        while True:
            text = await self.term.screen_text(agent)
            if composer_draft(text, kind) == draft:
                return text
            if self.now() >= deadline:
                return None
            await asyncio.sleep(self.cfg.timing.menu_step_s)

    async def screen_idle(self, agent: str) -> bool:
        """The agent looks idle on screen: its prompt box is showing and no turn is in progress."""
        if not self.term.bound(agent):
            return False
        kind = self.cfg.agents[agent].kind
        text = await self.term.screen_text(agent)
        if composer_draft(text, kind) is None:
            return False
        plain = "\n".join(screen_lines(text))
        return not _working(kind).search(plain)

    async def quit(self, agent: str, behavior: str, why: str = "", stuck: bool = False) -> tuple[bool, str]:
        """Quit the agent from an empty prompt box: Codex Esc (if a turn is running), `/stop` (if background
        terminals run), then `/quit`; agy Esc (if a turn is running), then `/quit` (it stops its background tasks);
        Claude `/quit`, then Enter on "Exit and stop tasks" if its background-work menu appears. (False, why)
        with nothing typed when the prompt box isn't showing or holds a draft. `stuck`: this agent was reported stuck
        behind a screen, so press Esc on it first, and Ctrl-C twice if that doesn't bring the prompt box back."""
        mode = self.cfg.mode(behavior)
        if mode != "live" or not self.term.bound(agent):
            self.audit(agent, behavior, mode if self.term.bound(agent) else "dry", "QUIT", "/quit", why)
            return False, f"{mode} mode" if mode != "live" else "no terminal bound"
        kind = self.cfg.agents[agent].kind
        async with self.locks[agent]:
            await self._wait_owner_quiet(agent)
            esc = ""
            if stuck and await self.screen_blocked(agent):
                esc = "Esc, "
                if not await self._esc_to_prompt(agent):
                    await self._ctrl_c_twice(agent)
                    self.audit(agent, behavior, mode, "QUIT", "Esc, Ctrl-C twice", why)
                    return True, "Esc, Ctrl-C twice"
            ok, how = await self._quit(agent, kind)
            how = esc + how if ok else how
        self.audit(agent, behavior, mode, "QUIT" if ok else "QUIT_FAILED", how, why)
        return ok, how

    async def _quit(self, agent: str, kind: str) -> tuple[bool, str]:
        await self._clear_usage_screen(agent)
        text = await self.term.screen_text(agent)
        draft = composer_draft(text, kind)
        if draft is None:
            return False, "the prompt box isn't on screen"
        if draft:
            return False, f"a draft is in the prompt box: {draft[:80]!r}"
        steps = []
        if kind in ("codex", "agy") and _working(kind).search("\n".join(screen_lines(text))):
            await self.term.send_raw(agent, ESC)  # a turn still running (the idle wait timed out): interrupt it
            stopped = await self._screen_shows(agent, _working(kind).pattern, want=False,
                                               timeout=3 * self.cfg.timing.menu_timeout_s)
            steps.append("Esc" + ("" if stopped else " (still working)"))
            text = await self.term.screen_text(agent)
        if kind == "codex" and _CODEX_BACKGROUND.search("\n".join(screen_lines(text))):
            await self._send_line(agent, render(T.STOP_BACKGROUND))
            gone = await self._screen_shows(agent, _CODEX_BACKGROUND.pattern, want=False,
                                            timeout=3 * self.cfg.timing.menu_timeout_s)
            steps.append("/stop" + ("" if gone else " (background terminals still listed)"))
        await self._send_line(agent, render(T.QUIT))
        steps.append("/quit")
        if kind == "claude":
            menu = await self._screen_shows(agent, _CLAUDE_BG_MENU.pattern, timeout=self.cfg.timing.menu_timeout_s)
            if menu is not None:
                if not _CLAUDE_BG_EXIT.search(menu):
                    return False, "the background-work menu isn't on \"Exit and stop tasks\"; nothing pressed"
                await self.term.send_raw(agent, ENTER)
                steps.append("Exit and stop tasks")
        return True, ", ".join(steps)

    async def press(self, agent: str, behavior: str, key: Literal["allow", "deny"], why: str = "") -> bool:
        kind = self.cfg.agents[agent].kind
        seq = getattr(self.cfg.keys[kind], key)
        return await self._do(agent, behavior, f"KEY_{key.upper()}", repr(seq), why,
                              lambda: self.term.send_raw(agent, seq))

    async def tell_denied(self, agent: str, behavior: str, text: str, why: str = "") -> str:
        """Type `text` (templates.denial_text) after a denial. "" once submitted; else why nothing was typed. Only
        into an empty prompt box with the dialog gone; a turn may be running (a queued Slack message starts one)."""
        mode = self.cfg.mode(behavior)
        if mode != "live" or not self.term.bound(agent):
            await self._do(agent, behavior, T.DENIED.value, text, why, lambda: self._send_line(agent, text))
            return "" if mode != "live" else "no terminal bound"
        kind = self.cfg.agents[agent].kind
        dialog = re.compile(self.cfg.keys[kind].dialog_regex)
        async with self.locks[agent]:
            await self._wait_owner_quiet(agent)
            deadline = self.now() + self.cfg.timing.menu_timeout_s
            try:
                while True:
                    screen = await self.term.screen_text(agent)
                    draft = composer_draft(screen, kind)
                    problem = "a permission dialog is still open" if dialog.search("\n".join(screen_lines(screen))) \
                        else "its prompt box is covered" if draft is None \
                        else "its prompt box isn't empty" if draft else ""
                    if not problem or self.now() >= deadline:
                        break
                    await asyncio.sleep(self.cfg.timing.menu_step_s)
                if not problem:
                    await self._send_line(agent, text)
            except RuntimeError as e:  # the pane closed or went into copy mode
                problem = str(e)
        self.audit(agent, behavior, mode, T.DENIED.value + ("_SKIPPED" if problem else ""), problem or text, why)
        return problem

    async def interrupt(self, agent: str, behavior: str, why: str = "") -> bool:
        return await self._do(agent, behavior, "KEY_INTERRUPT", "ctrl-c x2", why, lambda: self._ctrl_c_twice(agent))

    async def _ctrl_c_twice(self, agent: str) -> None:
        await self.term.send_raw(agent, "\x03")
        await asyncio.sleep(0.5)
        await self.term.send_raw(agent, "\x03")

    async def shell_pre_launch(self, agent: str, behavior: str) -> None:
        for cmd in self.cfg.agents[agent].pre_launch:
            await self._do(agent, behavior, "PRE_LAUNCH", cmd, "", lambda c=cmd: self._send_line(agent, c))
            await asyncio.sleep(0.5)

    async def shell_launch(self, agent: str, behavior: str, project: str, recovery: bool = False) -> bool:
        a = self.cfg.agents[agent]
        cmd = launch_command(a.launch, project, recovery, kind=a.kind)
        return await self._do(agent, behavior, "LAUNCH_RECOVERY" if recovery else "LAUNCH", cmd, "",
                              lambda: self._send_line(agent, cmd))

    async def codex_switch_model(self, agent: str, behavior: str, rot: ModelRotation, why: str = "") -> bool:
        """Pick `rot.model` at the effort after the current one in `rot.efforts`, through Codex's /model menus.

        Every step is checked on screen; on anything unexpected it backs out and returns False.
        """
        mode = self.cfg.mode(behavior)
        plan = f"/model -> {rot.model}, next effort of {rot.efforts}"
        if mode == "off":
            return False
        if mode == "dry":
            self.audit(agent, behavior, mode, "MODEL_SWITCH", plan, why)
            return False
        if not self.term.bound(agent):
            self.audit(agent, behavior, "dry", "MODEL_SWITCH", plan, why + " [no terminal bound]")
            return False
        async with self.locks[agent]:
            await self._wait_owner_quiet(agent)
            ok, detail = await self._model_menus(agent, rot)
        self.audit(agent, behavior, mode, "MODEL_SWITCH" if ok else "MODEL_SWITCH_FAILED", detail, why)
        return ok

    async def daybreak_dialog_showing(self, agent: str) -> bool:
        return self.term.bound(agent) and bool(DAYBREAK_DIALOG.search(await self.term.screen_text(agent)))

    async def codex_enable_daybreak(self, agent: str, behavior: str, why: str = "") -> bool:
        """Answer Codex's "Turn on Daybreak for your next request?" with "Enable Daybreak". True once the dialog has
        closed; False, with the screen saved and nothing more pressed, if it isn't showing or doesn't close."""
        mode = self.cfg.mode(behavior)
        if mode == "off":
            return False
        if mode == "dry" or not self.term.bound(agent):
            self.audit(agent, behavior, mode if self.term.bound(agent) else "dry", "DAYBREAK_ENABLE", _DAYBREAK_ENABLE,
                       why + ("" if self.term.bound(agent) else " [no terminal bound]"))
            return False
        async with self.locks[agent]:
            await self._wait_owner_quiet(agent)
            ok, detail = await self._enable_daybreak(agent)
            if not ok:
                shot = await self.save_screen(agent, detail)
                detail += f" (screen: {shot or 'not saved'})"
        self.audit(agent, behavior, mode, "DAYBREAK_ENABLE" if ok else "DAYBREAK_ENABLE_FAILED", detail, why)
        return ok

    async def _enable_daybreak(self, agent: str) -> tuple[bool, str]:
        if not DAYBREAK_DIALOG.search(await self.term.screen_text(agent)):
            return False, "the Daybreak dialog isn't on screen"
        if not await self._select(agent, _DAYBREAK_ENABLE):
            return False, f"{_DAYBREAK_ENABLE!r} not found in the Daybreak dialog"
        await self.term.send_raw(agent, ENTER)
        if await self._screen_shows(agent, DAYBREAK_DIALOG.pattern, want=False,
                                    timeout=self.cfg.timing.menu_close_timeout_s) is None:
            return False, "the Daybreak dialog did not close"
        return True, _DAYBREAK_ENABLE

    async def claude_usage(self, agent: str, behavior: str) -> dict[str, Window] | None:
        """Read Claude's /usage screen (plan usage limits), then close it. None if not read.

        Only from an idle, empty prompt box (never a shell or another program left in the pane): "/usage" must show as the highlighted slash command (so the prompt was empty)
        before Enter, and Esc is sent only while the usage screen is showing (Esc interrupts a working session).
        """
        mode = self.cfg.mode(behavior)
        if mode == "off":
            return None
        if mode == "dry":
            self.audit(agent, behavior, mode, "USAGE_READ", "/usage, read the limits, Esc")
            return None
        if not self.term.bound(agent):
            return None
        async with self.locks[agent]:
            await self._wait_owner_quiet(agent)
            if not self.term.bound(agent):  # it exited while we waited
                return None
            try:
                ok, detail, windows = await self._usage_screen(agent)
            except RuntimeError as e:  # the pane closed, unbound, or went into copy mode mid-read
                ok, detail, windows = False, str(e), {}
        self.audit(agent, behavior, mode, "USAGE_READ" if ok else "USAGE_READ_FAILED", detail)
        return windows if ok else None

    async def _usage_screen(self, agent: str) -> tuple[bool, str, dict[str, Window]]:
        await self._clear_usage_screen(agent)
        text = await self.term.screen_text(agent)
        draft = composer_draft(text, "claude")
        if draft is None:
            return False, "the prompt box isn't on screen", {}
        if draft:
            return False, "a draft is in the prompt box", {}
        if _CLAUDE_WORKING.search("\n".join(screen_lines(text))):
            return False, "agent is working", {}
        cmd = render(T.USAGE_SCREEN)
        await self.term.send_raw(agent, cmd)
        if await self._screen_shows(agent, r"^\s*❯\s*/usage\s{2,}\S") is None:
            shot = await self.save_screen(agent, "the /usage suggestion did not show")
            await self.term.send_raw(agent, BACKSPACE * len(cmd))  # the prompt wasn't empty, or no popup
            return False, f"the /usage suggestion did not show (screen: {shot or 'not saved'})", {}
        await self.term.send_raw(agent, ENTER)
        # the limits load; "Current session" isn't always there (the screen can open on a cost summary instead)
        text = await self._screen_shows(agent, r"^\s*Current (?:session|week)\b.*\n.*% used",
                                         timeout=3 * self.cfg.timing.menu_timeout_s)
        if text:  # it opens on saved numbers, without every section, while it fetches the current ones
            text = await self._screen_shows(agent, r"^\s*Refreshing usage…", want=False,
                                            timeout=2 * self.cfg.timing.menu_timeout_s) or text
        windows = parse_usage_screen(text) if text else {}
        shot = "" if windows else await self.save_screen(agent, "no plan usage on the usage screen")
        if not await self._close_usage_screen(agent):
            log.warning("%s: the /usage screen did not close", agent)
            return False, "the usage screen did not close", windows
        if not windows:
            return False, f"no plan usage on the usage screen (screen: {shot or 'not saved'})", {}
        return True, ", ".join(f"{k} {w.left_pct}% left" for k, w in windows.items()), windows

    async def usage_screen_left_open(self, agent: str) -> bool:
        """Claude's /usage screen has replaced the prompt box. Only its footer, last on the screen, counts here: the
        tab header can also be text in the transcript, and Esc would then interrupt a turn or answer a dialog."""
        if self.cfg.agents[agent].kind != "claude" or not self.term.bound(agent):
            return False
        text = "\n".join(screen_lines(await self.term.screen_text(agent)))
        return bool(_USAGE_FOOTER.search(text) and re.search("usage", text, re.I))

    async def screen_blocked(self, agent: str) -> bool:
        """Claude is running, but its prompt box is off the screen with no turn in progress and no permission dialog
        showing: some menu, pop-up or other screen is in the way, and nothing can be typed to the agent."""
        a = self.cfg.agents[agent]
        if a.kind != "claude" or not self.term.bound(agent):
            return False
        text = await self.term.screen_text(agent)
        plain = "\n".join(screen_lines(text))
        if not plain.strip() or composer_draft(text, a.kind) is not None or _working(a.kind).search(plain) \
                or re.search(self.cfg.keys[a.kind].dialog_regex, plain):
            return False
        return (await self.term.job_name(agent) or "").lstrip("-") in a.process_names  # not back at a shell

    async def screen_tail(self, agent: str, lines: int = 8) -> str:
        """The last lines with text on the agent's screen, for a report."""
        text = [ln for ln in screen_lines(await self.term.screen_text(agent)) if ln.strip()]
        return "\n".join(ln[:160] for ln in text[-lines:])

    async def _esc_to_prompt(self, agent: str) -> bool:
        """One Esc; True once the prompt box is back."""
        await self.term.send_raw(agent, ESC)
        deadline = self.now() + self.cfg.timing.menu_timeout_s
        while composer_draft(await self.term.screen_text(agent), self.cfg.agents[agent].kind) is None:
            if self.now() >= deadline:
                return False
            await asyncio.sleep(self.cfg.timing.menu_step_s)
        return True

    async def dismiss(self, agent: str, behavior: str, why: str = "") -> str:
        """Press Esc once on whatever covers the agent's prompt box, because someone asked. What happened."""
        mode = self.cfg.mode(behavior)
        if mode != "live":
            self.audit(agent, behavior, mode, "DISMISS", "Esc", why)
            return f"{mode} mode: nothing pressed"
        async with self.locks[agent]:
            await self._wait_owner_quiet(agent)
            try:
                if not await self.screen_blocked(agent):  # looked at again: at the prompt or mid-turn Esc does harm
                    return "nothing is covering its prompt box (or a turn or permission dialog is showing); " \
                           "nothing pressed"
                back = await self._esc_to_prompt(agent)
            except RuntimeError as e:
                return f"couldn't reach its terminal ({e})"
        self.audit(agent, behavior, mode, "DISMISS" if back else "DISMISS_FAILED", "Esc", why)
        return "pressed Esc; its prompt box is back" if back else \
            f"pressed Esc, but its prompt box is still covered; `restart {agent}` relaunches it"

    async def _clear_usage_screen(self, agent: str) -> bool:
        """Close a /usage screen left open, if there is one. True if one was closed."""
        return await self.usage_screen_left_open(agent) and await self._close_usage_screen(agent)

    async def close_left_usage_screen(self, agent: str, behavior: str) -> bool:
        """Close a /usage screen that has been left open: nothing can be typed to the agent while it shows."""
        if self.cfg.mode(behavior) != "live":
            return False
        async with self.locks[agent]:
            await self._wait_owner_quiet(agent)
            if not await self.usage_screen_left_open(agent):
                return False
            closed = await self._close_usage_screen(agent)
        self.audit(agent, behavior, "live", "USAGE_CLOSED" if closed else "USAGE_CLOSE_FAILED",
                   "the /usage screen was left open")
        return closed

    async def _close_usage_screen(self, agent: str) -> bool:
        """Esc until the /usage screen is gone; each Esc only while it shows (at the prompt, Esc Esc rewinds)."""
        for _ in range(3):
            if await self._screen_shows(agent, _USAGE_OPEN.pattern, want=False, timeout=0) is not None:
                return True
            await self.term.send_raw(agent, ESC)
            if await self._screen_shows(agent, _USAGE_OPEN.pattern, want=False,
                                        timeout=2 * self.cfg.timing.menu_timeout_s) is not None:
                return True
        return False

    async def _screen_shows(self, agent: str, pattern: str, want: bool = True,
                            timeout: float | None = None) -> str | None:
        """The screen once `pattern` is (or, want=False, is no longer) on it; None on timeout."""
        rx = re.compile(pattern, re.M)
        deadline = self.now() + (self.cfg.timing.menu_timeout_s if timeout is None else timeout)
        while True:
            text = "\n".join(screen_lines(await self.term.screen_text(agent)))
            if bool(rx.search(text)) == want:
                return text
            if self.now() >= deadline:
                return None
            await asyncio.sleep(self.cfg.timing.menu_step_s)

    async def _select(self, agent: str, label: str) -> bool:
        """Move a Codex menu's selection onto `label` with the arrow keys. A long menu shows only some of its items;
        one that isn't showing is found by scrolling: down until it shows, the list wraps or the bottom is reached,
        then up to the top."""
        start = prev = None
        key = DOWN
        for _ in range(80):
            items = menu_items(await self.term.screen_text(agent))
            target = next((i for i, (lbl, _, _) in enumerate(items) if lbl == label), None)
            sel = next((i for i, (_, s, _) in enumerate(items) if s), None)
            if sel is None:
                return False
            if target is None:
                now = items[sel][0]
                if now == prev:  # stopped moving: the bottom (then try upward), or the top (then give up)
                    if key == UP:
                        return False
                    key = UP
                elif key == DOWN and now == start:
                    return False  # wrapped around without finding it: it isn't in the list
                start, prev = start or now, now
                await self.term.send_raw(agent, key)
                await asyncio.sleep(self.cfg.timing.menu_step_s)
                continue
            if target == sel:
                return True
            await self.term.send_raw(agent, DOWN if target > sel else UP)
            await asyncio.sleep(self.cfg.timing.menu_step_s)
        return False

    async def _model_menus(self, agent: str, rot: ModelRotation) -> tuple[bool, str]:
        async def back_out(times: int, why: str) -> tuple[bool, str]:
            shot = await self.save_screen(agent, why)
            why += f" (screen: {shot or 'not saved'})"
            # Esc only while a menu shows: in Codex's prompt box a second Esc opens "edit previous message"
            for _ in range(times):
                await asyncio.sleep(self.cfg.timing.menu_step_s)
                if not MODEL_MENU.search("\n".join(screen_lines(await self.term.screen_text(agent)))):
                    break
                await self.term.send_raw(agent, ESC)
            return False, why

        text = await self.term.screen_text(agent)
        if composer_draft(text, "codex") != "":  # a dialog covers it, or a draft is in it: type nothing
            return False, "the prompt box isn't empty and showing"
        session_effort = codex_status_effort(text)
        cmd = render(T.MODEL_MENU)
        await self.term.send_raw(agent, cmd)
        if await self._screen_shows(agent, r"^\s*›\s*/model\s+choose what model") is None:
            await self.term.send_raw(agent, BACKSPACE * len(cmd))  # the composer wasn't empty, or no popup
            return False, "the /model popup did not open"
        await self.term.send_raw(agent, ENTER)
        if await self._screen_shows(agent, r"Select Model and Effort") is None:
            return await back_out(1, "the model menu did not open")
        if not await self._select(agent, rot.model):
            return await back_out(1, f"{rot.model} not found in the model menu")
        await self.term.send_raw(agent, ENTER)
        if await self._screen_shows(agent, rf"Select Reasoning Level for {re.escape(rot.model)}") is None:
            return await back_out(2, "the effort menu did not open")
        items = menu_items(await self.term.screen_text(agent))
        current = next((lbl for lbl, _, cur in items if cur), None) or session_effort
        if not rot.efforts:  # keep the session's effort
            if session_effort is None:
                return await back_out(2, "the session's effort isn't on its status line")
            nxt = session_effort
        elif current in rot.efforts:
            nxt = rot.efforts[(rot.efforts.index(current) + 1) % len(rot.efforts)]
        else:
            nxt = rot.efforts[0]
        if not await self._select(agent, nxt):
            return await back_out(2, f"effort {nxt!r} not found in the effort menu")
        await self.term.send_raw(agent, rot.confirm_key)
        if await self._screen_shows(agent, r"Select Reasoning Level", want=False,
                                    timeout=self.cfg.timing.menu_close_timeout_s) is None:
            return await back_out(2, "the effort menu did not close")
        return True, f"{rot.model}, effort {current or '?'} -> {nxt}"

    async def _do(self, agent: str, behavior: str, action: str, detail: str, why: str, fn) -> bool:
        mode = self.cfg.mode(behavior)
        if mode == "off":
            return False
        if mode == "dry":
            self.audit(agent, behavior, mode, action, detail, why)
            return False
        if not self.term.bound(agent):
            self.audit(agent, behavior, "dry", action, detail, why + " [no terminal bound]")
            return False
        async with self.locks[agent]:
            await self._wait_owner_quiet(agent)
            await fn()
        self.audit(agent, behavior, mode, action, detail, why)
        return True
