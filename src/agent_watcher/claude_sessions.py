"""Claude Code's background sessions.

A session can run in the background with a terminal only attached to it (`claude attach`, or a session moved to the
background). There `/quit` just detaches: the session keeps running, and a relaunch would put a second session of the
same agent next to it. `claude stop <id>` ends it; its conversation is kept.
"""

import asyncio
import json
import logging
import os
import shutil
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)


class ClaudeSessions:
    """Runs `claude agents` and `claude stop` for one home. Tests replace it."""

    def __init__(self, command: str = "claude"):
        self.command = command

    async def _run(self, home: Path, args: list[str], timeout: float) -> tuple[int | None, str, str]:
        """(exit code or None on timeout/no binary, stdout, stderr)"""
        binary = shutil.which(self.command, path=os.pathsep.join([os.environ.get("PATH", ""), str(Path.home() /
                                                                 ".local/bin"), "/opt/homebrew/bin",
                                                                 "/usr/local/bin"]))
        if not binary:
            return None, "", f"`{self.command}` not found"
        env = dict(os.environ, CLAUDE_CONFIG_DIR=str(home))
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            try:
                proc = await asyncio.create_subprocess_exec(binary, *args, env=env, stdin=asyncio.subprocess.DEVNULL,
                                                            stdout=out, stderr=err, start_new_session=True)
            except OSError as e:
                return None, "", str(e)
            try:
                rc = await asyncio.wait_for(proc.wait(), timeout)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                rc = None
            out.seek(0)
            err.seek(0)
            return rc, out.read().decode(errors="replace").strip(), err.read().decode(errors="replace").strip()

    async def background_id(self, home: Path, session_id: str | None, timeout: float = 30) -> str | None:
        """The id `claude stop` takes when `session_id` runs in the background, else None (also when the list can't
        be read: most sessions aren't in the background, so a restart goes ahead)."""
        if not session_id:
            return None
        rc, out, err = await self._run(home, ["agents", "--json"], timeout)
        try:
            rows = json.loads(out) if rc == 0 else None
        except json.JSONDecodeError:
            rows = None
        if not isinstance(rows, list):
            log.warning("claude agents --json (%s): rc %s: %s", home, rc, (err or out)[-300:])
            return None
        return next((str(r["id"]) for r in rows if isinstance(r, dict) and r.get("sessionId") == session_id
                     and r.get("kind") == "background" and r.get("id")), None)

    async def stop(self, home: Path, background_id: str, timeout: float = 60) -> tuple[bool, str]:
        """End a background session. (False, why) when that can't be confirmed."""
        rc, out, err = await self._run(home, ["stop", background_id], timeout)
        if rc == 0:
            return True, out
        return False, f"rc {rc}: {(err or out)[-300:]}"
