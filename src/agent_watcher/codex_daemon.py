"""Codex's background app-server daemon, one per Codex home, kept at the CLI's version.

The daemon runs its own copy of a Codex package (`<home>/packages/app-server-daemon/current`) and outlives the TUIs
that connect to it. `codex update` replaces only the CLI, and with the daemon's own updater off
(`app-server-daemon/settings.json`: `autoUpdateEnabled: false`) the daemon stays a version behind: Codex then
warns "A background Codex service is running vX, older than your Codex CLI vY". `codex app-server daemon version`
reports both versions as JSON; `codex app-server daemon update --from-cli -y` copies the CLI's package into the
home, selects it and restarts the daemon, which interrupts any turn using it. So the watcher updates a daemon only
while its agent is stopped for a relaunch.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)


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

    async def update(self, home: Path, timeout: float = 300) -> tuple[bool, str]:
        rc, out = await self._run(home, ["update", "--from-cli", "-y"], timeout)
        last = out.splitlines()[-1] if out else ""
        if rc == 0:
            return True, last
        return False, f"rc {rc if rc is not None else 'timeout'}: {last[:200]}"
