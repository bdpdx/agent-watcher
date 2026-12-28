"""Whether a CLI is logged in, read with its own status command. No tokens are used and no credentials are read.

Only Claude Code says when its login expires. Codex and agy renew theirs in use, so for them only "logged out" shows; a
login the server has revoked can still read as logged in until the CLI finds out.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import re
import shlex
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

NAMES = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity (agy)"}
_STATUS = {"codex": ["codex", "login", "status"], "agy": ["agy", "login", "--status"]}
_LOGGED_IN = re.compile(r"^(?:logged|signed) in\b", re.I | re.M)
_LOGGED_OUT = re.compile(r"\bnot (?:logged|signed) in\b", re.I)


@dataclass
class Login:
    ok: bool
    expires_at: float | None = None  # None: not known, or it doesn't expire


async def _run(argv: list[str], env: dict[str, str]) -> str | None:
    """stdout and stderr together; the exit code can't tell "logged out" from "failed"."""
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=env, cwd=tempfile.gettempdir())
        out, err = await asyncio.wait_for(proc.communicate(), 20)
        return out.decode(errors="replace") or err.decode(errors="replace")
    except (OSError, asyncio.TimeoutError) as e:
        log.warning("can't read a login: `%s`: %s: %s", shlex.join(argv), type(e).__name__, e)
        if proc is not None and proc.returncode is None:
            proc.kill()
        return None


async def claude_login(start: list[str], env: dict[str, str]) -> Login | None:
    """The login of the CLI started by `start`, or None if it can't be read."""
    if (out := await _run([*start, "auth", "status", "--json"], env)) is None:
        return None
    try:
        data = json.loads(out)
        at = data.get("loginExpiresAt")
        return Login(data["loggedIn"] is True, dt.datetime.fromisoformat(at).timestamp() if at else None)
    except (ValueError, KeyError, TypeError, AttributeError):
        log.warning("can't read a login: unexpected output from `%s auth status`", shlex.join(start))
        return None


async def agent_login(kind: str, home: Path) -> Login | None:
    """The login of the agent home `home`, or None if it can't be read."""
    env = dict(os.environ)
    path = env["PATH"] = os.pathsep.join([env.get("PATH", ""), str(Path.home() / ".local/bin")])
    if kind == "claude":
        env["CLAUDE_CONFIG_DIR"] = str(home)
        return await claude_login([shutil.which("claude", path=path) or "claude"], env)
    if kind == "codex":
        env["CODEX_HOME"] = str(home)
    name, *args = _STATUS[kind]
    if (out := await _run([shutil.which(name, path=path) or name, *args], env)) is None:
        return None
    if _LOGGED_OUT.search(out):
        return Login(False)
    if _LOGGED_IN.search(out):
        return Login(True)
    log.warning("can't read a login: unexpected output from `%s`", shlex.join(_STATUS[kind]))
    return None


def login_command(kind: str, home: Path) -> str:
    """What to run in a terminal, with or without a browser, to log the agent home in."""
    if kind == "claude":
        return f"CLAUDE_CONFIG_DIR={shlex.quote(str(home))} claude auth login"
    if kind == "codex":
        return f"CODEX_HOME={shlex.quote(str(home))} codex login --device-auth"
    return "agy login --no-browser"
