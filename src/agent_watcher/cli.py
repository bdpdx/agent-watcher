"""agent-watcher command line.

  agent-watcher run [--config watcher.toml] [--agents agents.toml]
  agent-watcher hook --kind claude|codex|agy  (called by agent hooks; reads the payload on stdin)
  agent-watcher statusline [--then CMD]       (Claude statusLine command: forwards usage limits, prints CMD's line)
  agent-watcher install-statusline HOME [--dry-run]
  agent-watcher install-agy-hooks [--dry-run] (adds the agent-watcher group to ~/.gemini/config/hooks.json)
  agent-watcher status | restart <agent>|cohort:<project> | pause [agent] | resume [agent] | usage [agent]
                [--config watcher.toml]      (finds the daemon's socket in the config's state_dir)

Without --config, the config is $AGENT_WATCHER_CONFIG, else ./watcher.toml, else the checkout's watcher.toml. Hooks
and the status line find the daemon's socket the same way, so everything the watcher writes stays in state_dir.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shlex
import shutil
import socket
import subprocess
import sys
import time
import tomllib
from pathlib import Path

from .daemon import socket_path


def _send(msg: dict, want_reply: bool, timeout: float) -> dict | None:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(socket_path()))
        s.sendall(json.dumps(msg).encode() + b"\n")
        if not want_reply:
            return None
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
        return json.loads(data or b"{}")
    finally:
        s.close()


REPO_CONFIG = Path(__file__).resolve().parents[2] / "watcher.toml"  # the checkout's own watcher.toml


def default_config() -> Path:
    if env := os.environ.get("AGENT_WATCHER_CONFIG"):
        return Path(env).expanduser()
    local = Path("watcher.toml")
    return local if local.is_file() else REPO_CONFIG


def _use_config_socket(config_path: Path | None = None) -> None:
    """Point at the daemon that `run --config` started: its socket is in state_dir. AGENT_WATCHER_SOCK, when set,
    still wins."""
    config_path = config_path or default_config()
    if os.environ.get("AGENT_WATCHER_SOCK") or not config_path.is_file():
        return
    state_dir = tomllib.loads(config_path.read_text()).get("state_dir", "~/.agent-watcher")
    os.environ["AGENT_WATCHER_SOCK"] = str(socket_path(Path(state_dir).expanduser()))


AGY_HOME = Path("~/.gemini")  # agy's only home
AGY_HOOK_GROUP = "agent-watcher"
AGY_HOOK_EVENTS = ("SessionStart", "Stop")


def hook(kind: str) -> int:
    """Forward a hook payload to the daemon. Always exits 0 and never decides: it prints nothing, except to agy,
    which wants a JSON object back from every hook, and gets an empty one."""
    if kind == "agy":
        print("{}", flush=True)
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        _use_config_socket()
        if kind == "claude":
            config_dir = os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"
        elif kind == "agy":
            config_dir = str(AGY_HOME)
        else:
            config_dir = os.environ.get("CODEX_HOME") or "~/.codex"
        _send({"type": "hook", "kind": kind, "config_dir": str(Path(config_dir).expanduser()),
               "iterm_session": os.environ.get("ITERM_SESSION_ID"), "payload": payload},
              want_reply=False, timeout=1.0)
    except Exception:  # noqa: BLE001 - a hook must never break the agent
        pass
    return 0


def statusline(then: str | None) -> int:
    """Claude's statusLine command: forward the payload to the daemon, then print `then`'s status line (if any)."""
    data = sys.stdin.read()
    try:
        payload = json.loads(data or "{}")
        if payload.get("rate_limits"):
            _use_config_socket()
            config_dir = os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"
            _send({"type": "statusline", "kind": "claude", "config_dir": str(Path(config_dir).expanduser()),
                   "payload": {"session_id": payload.get("session_id"), "rate_limits": payload["rate_limits"]}},
                  want_reply=False, timeout=0.5)
    except Exception:  # noqa: BLE001 - the status line must never break
        pass
    if then:
        try:
            out = subprocess.run(then, shell=True, input=data, capture_output=True, text=True, timeout=5).stdout
            sys.stdout.write(out)
        except (OSError, subprocess.SubprocessError):
            pass
    return 0


def install_statusline(home: Path, dry_run: bool) -> int:
    """Wrap HOME/settings.json's statusLine command with `agent-watcher statusline --then <old command>`."""
    path = home.expanduser() / "settings.json"
    settings = json.loads(path.read_text()) if path.exists() else {}
    sl = settings.get("statusLine") or {}
    old = sl.get("command") if sl.get("type") == "command" else None
    if old and " statusline" in old and "agent-watcher" in old:
        print(f"{path}: already wrapped")
        return 0
    exe = shutil.which("agent-watcher") or str(Path(sys.argv[0]).resolve())
    cmd = f"{shlex.quote(exe)} statusline" + (f" --then {shlex.quote(old)}" if old else "")
    settings["statusLine"] = {**sl, "type": "command", "command": cmd}
    print(f"{path}:\n  before: {old!r}\n  after:  {cmd!r}")
    if dry_run:
        return 0
    if path.exists():
        backup = path.with_name(f"settings.json.bak-agent-watcher-{time.strftime('%Y%m%d%H%M%S')}")
        shutil.copy2(path, backup)
        print(f"  backup: {backup}")
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(settings, indent=2) + "\n")
    tmp.replace(path)
    return 0


def install_agy_hooks(dry_run: bool, home: Path = AGY_HOME) -> int:
    """Add (or refresh) the agent-watcher group in agy's hooks.json: SessionStart and Stop forward to the daemon.
    Other groups (slack-agent-chat's) are kept as they are."""
    path = home.expanduser() / "config" / "hooks.json"
    doc = json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(doc, dict):
        print(f"{path}: not a JSON object; not changed", file=sys.stderr)
        return 1
    exe = shutil.which("agent-watcher") or str(Path(sys.argv[0]).resolve())
    cmd = f"{shlex.quote(exe)} hook --kind agy"
    group = {ev: [{"type": "command", "command": cmd, "timeout": 5}] for ev in AGY_HOOK_EVENTS}
    if doc.get(AGY_HOOK_GROUP) == group:
        print(f"{path}: already installed")
        return 0
    print(f"{path}:\n  before: {json.dumps(doc.get(AGY_HOOK_GROUP))}\n  after:  {json.dumps(group)}")
    if dry_run:
        return 0
    doc[AGY_HOOK_GROUP] = group
    if path.exists():
        backup = path.with_name(f"hooks.json.bak-agent-watcher-{time.strftime('%Y%m%d%H%M%S')}")
        shutil.copy2(path, backup)
        print(f"  backup: {backup}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, indent=2) + "\n")
    tmp.replace(path)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="agent-watcher")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--config", type=Path, help="default: $AGENT_WATCHER_CONFIG, ./watcher.toml, the checkout's")
    r.add_argument("--agents", default="agents.toml")
    r.add_argument("-v", "--verbose", action="store_true")
    h = sub.add_parser("hook")
    h.add_argument("--kind", choices=["claude", "codex", "agy"], required=True)
    sl = sub.add_parser("statusline")
    sl.add_argument("--then", help="the status line command to run and print after forwarding")
    ins = sub.add_parser("install-statusline")
    ins.add_argument("home", help="a Claude config dir, e.g. ~/.claude-a")
    ins.add_argument("--dry-run", action="store_true")
    sub.add_parser("install-agy-hooks").add_argument("--dry-run", action="store_true")
    ctl = argparse.ArgumentParser(add_help=False)
    ctl.add_argument("--config", type=Path, help="the daemon's watcher.toml (for its state_dir)")
    sub.add_parser("status", parents=[ctl])
    rs = sub.add_parser("restart", parents=[ctl])
    rs.add_argument("agent")
    sub.add_parser("usage", parents=[ctl],
                   help="with an agent: read a Claude agent's /usage now (once it's idle); without: every pool's "
                        "burn rate, projected zero and pace").add_argument("agent", nargs="?")
    for c in ("pause", "resume"):
        sub.add_parser(c, parents=[ctl]).add_argument("agent", nargs="?")
    args = p.parse_args(argv)

    if args.cmd == "hook":
        return hook(args.kind)
    if args.cmd == "statusline":
        return statusline(args.then)
    if args.cmd == "install-statusline":
        return install_statusline(Path(args.home), args.dry_run)
    if args.cmd == "install-agy-hooks":
        return install_agy_hooks(args.dry_run)
    if args.cmd == "run":
        from . import config
        from .daemon import Daemon
        cfg = config.load((args.config or default_config()).expanduser(), Path(args.agents).expanduser())
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(
            level=logging.DEBUG if args.verbose else logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
            handlers=[logging.StreamHandler(), logging.FileHandler(cfg.state_dir / "watcher.log")],
        )
        for noisy in ("websockets", "iterm2"):  # -v is for the watcher, not every iTerm2 API frame
            logging.getLogger(noisy).setLevel(logging.INFO)
        os.environ.setdefault("AGENT_WATCHER_SOCK", str(cfg.state_dir / "watcher.sock"))
        asyncio.run(Daemon(cfg).run())
        return 0
    _use_config_socket(args.config.expanduser() if args.config else None)
    try:
        reply = _send({"type": "cmd", "cmd": args.cmd, "arg": getattr(args, "agent", None)}, True, 10.0)
    except OSError as e:
        print(f"agent-watcher daemon not reachable at {socket_path()}: {e}", file=sys.stderr)
        return 1
    print(json.dumps(reply, indent=2))
    return 0 if reply and reply.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
