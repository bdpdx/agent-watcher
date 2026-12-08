"""Codex's background app-server daemon, one per Codex home, kept at the CLI's version.

The daemon runs its own copy of a Codex package (`<home>/packages/app-server-daemon/current`) and outlives the TUIs
that connect to it. `codex update` replaces only the CLI, and with the daemon's own updater off
(`app-server-daemon/settings.json`: `autoUpdateEnabled: false`) the daemon stays a version behind: Codex then
warns "A background Codex service is running vX, older than your Codex CLI vY". `codex app-server daemon version`
reports both versions as JSON; `codex app-server daemon update --from-cli -y` copies the CLI's package into the
home, selects it and restarts the daemon, which interrupts any turn using it. So the watcher updates a daemon only
while its agent is stopped for a relaunch.

The daemon also runs the home's MCP servers. When one fails to start ("MCP client for `x` failed to start: ...
handshaking with MCP server failed" in the TUI's warnings, F2), restarting the daemon fixes it; the TUI reconnects
to the same session. The failure is in the home's log database (`logs_<n>.sqlite`) as a WARN "MCP server startup
failed server_name=...", and the running daemon's start time is in `app-server-daemon/daemon.pid`, so only failures
of the running daemon count.

The daemon is restarted through its systemd user service (`com.openai.<home>.app-server.service`, e.g.
com.openai.codex-f1.app-server.service for ~/.codex-f1) when the home has one: the daemon then gets the unit's working
directory and environment and stays under systemd. Run any other way, it inherits the caller's, and its MCP servers
get that environment: one started from an SSH shell without nvm couldn't start a server that needs node. Without a
unit (macOS), the Codex CLI restarts it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

log = logging.getLogger(__name__)


_MCP_FAILED = "MCP server startup failed"
_SERVER = re.compile(r'server_name="?([^"\s]+)"?')
_ERROR = re.compile(r"\berror=(.*)$", re.S)


def daemon_started(home: Path) -> float | None:
    """When the home's running daemon started (epoch), from `app-server-daemon/daemon.pid`
    ({"pid": ..., "processStartTime": "Mon Dec  7 08:55:33 2026", ...}, local time); None if unknown."""
    try:
        info = json.loads((home / "app-server-daemon" / "daemon.pid").read_text())
        return time.mktime(time.strptime(info["processStartTime"], "%a %b %d %H:%M:%S %Y"))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def mcp_failures(home: Path, since: float) -> list[tuple[float, str, str]]:
    """(when, server, error) for each MCP server that failed to start after `since`, oldest first, from the home's
    log database. Read-only; [] when there is none or it can't be read."""
    dbs = sorted(home.glob("logs_*.sqlite"), key=lambda f: int(m.group(1)) if (m := re.search(r"_(\d+)\.", f.name))
                 else 0)
    if not dbs:
        return []
    try:
        con = sqlite3.connect(f"file:{dbs[-1]}?mode=ro", uri=True, timeout=5)
        try:
            rows = con.execute("SELECT ts, feedback_log_body FROM logs WHERE level = 'WARN' AND ts > ? AND "
                               "feedback_log_body LIKE ? ORDER BY id", (int(since), f"%{_MCP_FAILED}%")).fetchall()
        finally:
            con.close()
    except sqlite3.Error as e:
        log.warning("MCP failures (%s): %s", dbs[-1], e)
        return []
    out = []
    for ts, body in rows:
        tail = (body or "").split(_MCP_FAILED, 1)[-1]
        server = m.group(1) if (m := _SERVER.search(tail)) else "?"
        error = m.group(1).strip() if (m := _ERROR.search(tail)) else ""
        out.append((float(ts), server, error))
    return out


def parse_version(v: object) -> tuple[int, ...] | None:
    """(0, 174, 0) from "0.174.0" (a "-suffix" is ignored); None when it isn't a version."""
    m = re.match(r"^(\d+(?:\.\d+)*)", v) if isinstance(v, str) else None
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def behind(info: dict) -> str | None:
    """Why the home's daemon is older than the CLI, e.g. "running 0.173.0, installed 0.173.0, CLI 0.174.0", or
    None when it isn't (or the versions can't be read). Only older counts: a newer daemon is left alone."""
    cli = parse_version(info.get("cliVersion"))
    if cli is None:
        return None
    running = info.get("appServerVersion") if info.get("status") == "running" else None
    installed = info.get("managedCodexVersion")
    stale = [v for v in (running, installed) if (p := parse_version(v)) is not None and p < cli]
    if not stale:
        return None
    parts = ([f"running {running}"] if running else ["not running"]) + \
        ([f"installed {installed}"] if installed else []) + [f"CLI {info.get('cliVersion')}"]
    return ", ".join(parts)


class CodexDaemon:
    """Runs the Codex CLI's daemon commands for one home. Tests replace it."""

    def __init__(self, command: str = "codex"):
        self.command = command

    def _binary(self) -> str | None:
        return shutil.which(self.command, path=os.pathsep.join([os.environ.get("PATH", ""), str(Path.home() /
                                                               ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin"]))

    async def _run(self, home: Path, args: list[str], timeout: float) -> tuple[int | None, str]:
        """(exit code or None on timeout/no binary, output). Output goes to a file, not a pipe: a daemon the
        command starts may inherit its stdout, and a pipe would then stay open until the daemon exits."""
        binary = self._binary()
        if not binary:
            return None, f"`{self.command}` not found"
        env = dict(os.environ, CODEX_HOME=str(home))
        with tempfile.TemporaryFile() as out:
            try:
                proc = await asyncio.create_subprocess_exec(binary, "app-server", "daemon", *args, env=env,
                                                            stdin=asyncio.subprocess.DEVNULL, stdout=out,
                                                            stderr=out, start_new_session=True)
            except OSError as e:
                return None, str(e)
            try:
                rc = await asyncio.wait_for(proc.wait(), timeout)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                rc = None
            out.seek(0)
            return rc, out.read().decode(errors="replace").strip()

    async def version(self, home: Path, timeout: float = 30) -> dict | None:
        rc, out = await self._run(home, ["version"], timeout)
        if rc != 0:
            log.warning("codex daemon version (%s): rc %s: %s", home, rc, out[-300:])
            return None
        try:
            info = json.loads(out.splitlines()[-1]) if out else None
        except json.JSONDecodeError:
            info = None
        if not isinstance(info, dict):
            log.warning("codex daemon version (%s): unreadable output: %s", home, out[-300:])
            return None
        return info

    @staticmethod
    def unit(home: Path) -> str:
        return f"com.openai.{home.name.lstrip('.')}.app-server.service"

    async def _systemctl(self, args: list[str], timeout: float) -> tuple[int | None, str]:
        binary = shutil.which("systemctl")
        if not binary:
            return None, "`systemctl` not found"
        with tempfile.TemporaryFile() as out:
            try:
                proc = await asyncio.create_subprocess_exec(binary, "--user", *args, stdin=asyncio.subprocess.DEVNULL,
                                                            stdout=out, stderr=out)
            except OSError as e:
                return None, str(e)
            try:
                rc = await asyncio.wait_for(proc.wait(), timeout)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                rc = None
            out.seek(0)
            return rc, out.read().decode(errors="replace").strip()

    async def has_unit(self, home: Path) -> bool:
        rc, out = await self._systemctl(["show", "-p", "LoadState", "--value", self.unit(home)], 30)
        return rc == 0 and out.strip() == "loaded"

    async def restart(self, home: Path, timeout: float = 120) -> tuple[bool, str]:
        """Restart the daemon (a TUI using it reconnects to its session): through its systemd unit when there is one,
        then wait for it to run; else `codex app-server daemon restart`."""
        if not await self.has_unit(home):
            rc, out = await self._run(home, ["restart"], timeout)
            last = out.splitlines()[-1] if out else ""
            return (True, last) if rc == 0 else (False, f"rc {rc if rc is not None else 'timeout'}: {last[:200]}")
        unit = self.unit(home)
        rc, out = await self._systemctl(["restart", unit], timeout)
        if rc != 0:
            return False, f"systemctl restart {unit}: rc {rc if rc is not None else 'timeout'}: {out[-200:]}"
        deadline = time.monotonic() + timeout
        while True:  # the unit's supervisor starts the daemon; it is up once `daemon version` says it runs
            info = await self.version(home)
            if info and info.get("status") == "running":
                return True, f"restarted {unit}"
            if time.monotonic() >= deadline:
                return False, f"restarted {unit}, but the daemon isn't running"
            await asyncio.sleep(1)

    async def started(self, home: Path) -> float | None:
        return daemon_started(home)

    async def mcp_failures(self, home: Path, since: float) -> list[tuple[float, str, str]]:
        return await asyncio.to_thread(mcp_failures, home, since)

    async def update(self, home: Path, timeout: float = 300) -> tuple[bool, str]:
        """`codex app-server daemon update --from-cli -y`. It restarts the daemon itself, with the watcher's directory
        and environment; with a systemd unit, the daemon is then restarted through it."""
        rc, out = await self._run(home, ["update", "--from-cli", "-y"], timeout)
        last = out.splitlines()[-1] if out else ""
        if rc != 0:
            return False, f"rc {rc if rc is not None else 'timeout'}: {last[:200]}"
        if await self.has_unit(home):
            ok, detail = await self.restart(home, timeout)
            if not ok:
                return False, f"updated ({last}), then {detail}"
        return True, last
