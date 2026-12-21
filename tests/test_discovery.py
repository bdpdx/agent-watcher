import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from agent_watcher.discovery import Discovery, linux_proc_info, one_shot, transcript_dir

HOME = str(Path.home())


def runner(procs):
    """procs: pid -> dict(name, tty, args, env, cwd)."""
    def run(cmd):
        if cmd[0] == "pgrep":
            return "\n".join(str(p) for p, d in procs.items() if d["name"] == cmd[-1])
        pid = int(cmd[cmd.index("-p") + 1])
        d = procs[pid]
        if cmd[0] == "lsof":
            return f"p{pid}\nfcwd\nn{d['cwd']}\n"
        if cmd[-1] == "tty=":
            return d.get("tty", "ttys001") + "\n"
        if cmd[1] == "-wwE":
            return d["args"] + " " + " ".join(f"{k}={v}" for k, v in d["env"].items()) + "\n"
        return d["args"] + "\n"
    return run


def write_state(home: Path, regs):
    d = home / "slack-agent-chat"
    d.mkdir(parents=True, exist_ok=True)
    (d / "state.json").write_text(json.dumps({"cohort": {
        f"{r['session_id']}|{r['project']}": r for r in regs}}))


def test_claude_default_home_session_and_registration(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    home = tmp_path / ".claude"
    cwd = tmp_path / "code" / "proj-claude"
    tdir = transcript_dir(home, cwd)
    tdir.mkdir(parents=True)
    (tdir / "old.jsonl").write_text("{}\n")
    (tdir / "9c54.jsonl").write_text("{}\n")
    os.utime(tdir / "old.jsonl", (1, 1))
    write_state(home, [{"project": "p1", "agent": "claude-a", "session_id": "9c54"},
                       {"project": "p0", "agent": "claude-a", "session_id": "old-session"}])
    procs = {10: {"name": "claude", "args": "claude", "cwd": cwd,
                  "env": {"ITERM_SESSION_ID": "w0t0p0:GUID-A", "TERM": "xterm"}}}
    recs = Discovery(runner(procs), platform="darwin").scan()
    assert len(recs) == 1
    r = recs[0]
    assert r.home == home and r.term_id == "iterm:GUID-A" and r.cwd == cwd
    assert [(g.agent, g.project) for g in r.regs] == [("claude-a", "p1")]  # stale registration ignored
    assert "CLAUDE_CONFIG_DIR" not in r.launch_command()


def test_hook_session_wins_over_newest_transcript(tmp_path):
    home = tmp_path / ".claude-g"
    cwd = tmp_path / "c"
    procs = {10: {"name": "claude", "args": "claude", "cwd": cwd,
                  "env": {"CLAUDE_CONFIG_DIR": str(home), "ITERM_SESSION_ID": "w0t1p0:G"}}}
    write_state(home, [{"project": "p1", "agent": "claude-g", "session_id": "from-hook"}])
    d = Discovery(runner(procs), platform="darwin")
    d.hook_sessions[home] = "from-hook"
    assert d.scan()[0].regs[0].agent == "claude-g"


def test_codex_session_from_main_rollout_and_launch(tmp_path):
    import datetime as dt
    home = tmp_path / ".codex-a1"
    cwd = tmp_path / "code" / "proj-codex-a1"
    day = dt.date.today()
    rd = home / "sessions" / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}"
    rd.mkdir(parents=True)
    (rd / "rollout-a.jsonl").write_text(json.dumps({"type": "session_meta", "payload": {
        "id": "T-MAIN", "thread_source": "user", "cwd": str(cwd)}}) + "\n")
    (rd / "rollout-b.jsonl").write_text(json.dumps({"type": "session_meta", "payload": {
        "id": "T-GUARD", "thread_source": "guardian_review", "cwd": str(cwd)}}) + "\n")
    write_state(home, [{"project": "p1", "agent": "codex-a1", "session_id": "T-MAIN"}])
    procs = {
        20: {"name": "codex", "args": f"codex --remote unix:// -C {cwd} resume T-MAIN", "cwd": cwd,
             "env": {"CODEX_HOME": str(home), "ITERM_SESSION_ID": "w1t0p0:G2"}},
        21: {"name": "codex", "tty": "??", "args": "codex app-server daemon", "cwd": "/",
             "env": {"CODEX_HOME": str(home), "ITERM_SESSION_ID": "w1t0p0:G2"}},
        22: {"name": "codex", "args": "codex app-server", "cwd": "/", "env": {"CODEX_HOME": str(home)}},
    }
    recs = Discovery(runner(procs), platform="darwin").scan()
    assert len(recs) == 1 and recs[0].session_id == "T-MAIN" and recs[0].regs[0].agent == "codex-a1"
    launch = recs[0].launch_command()
    assert f"CODEX_HOME={home}" in launch and "--remote unix:// -C" in launch and "resume" not in launch
    assert launch.endswith("{prompt}")


def test_codex_ignores_earlier_sessions_still_written_after_the_registered_one(tmp_path):
    import datetime as dt
    import os
    home = tmp_path / ".codex-b"
    cwd = tmp_path / "c"
    day = dt.date.today()
    rd = home / "sessions" / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}"
    rd.mkdir(parents=True)
    now = dt.datetime.now(dt.timezone.utc)

    def session(name, sid, started_h_ago, written_s_ago):
        f = rd / f"rollout-{name}.jsonl"
        stamp = (now - dt.timedelta(hours=started_h_ago)).isoformat().replace("+00:00", "Z")
        f.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": sid, "thread_source": "user", "cwd": str(cwd), "timestamp": stamp}}) + "\n")
        t = now.timestamp() - written_s_ago
        os.utime(f, (t, t))
    session("morning", "T-MORNING", 12, 0)  # the app-server still writes to it
    session("evening", "T-EVENING", 1, 1800)  # quiet for half an hour
    d = Discovery(lambda cmd: "")
    assert d.codex_session(home, cwd) == "T-MORNING"  # nothing registered: the newest written
    write_state(home, [{"project": "p1", "agent": "codex-b", "session_id": "T-EVENING"}])
    assert d.codex_session(home, cwd) == "T-EVENING"  # the earlier session no longer takes over
    session("restart", "T-RESTART", 0.01, 5)  # a restart: started after the registered one
    assert d.codex_session(home, cwd) == "T-RESTART"


def test_codex_session_started_days_ago_is_still_found(tmp_path):
    # codex-r, 2026-11-05: its session began on 11/02, and at midnight that folder left the days searched
    import datetime as dt
    import os
    home = tmp_path / ".codex-r"
    cwd = tmp_path / "r"
    day = dt.date.today() - dt.timedelta(days=3)
    old = home / "sessions" / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}"
    old.mkdir(parents=True)
    f = old / "rollout-long.jsonl"
    f.write_text(json.dumps({"type": "session_meta", "payload": {
        "id": "T-LONG", "thread_source": "user", "cwd": str(cwd), "timestamp": "2026-11-02T21:35:21Z"}}) + "\n")
    d = Discovery(lambda cmd: "")
    assert d.codex_session(home, cwd) == "T-LONG"  # the first look searches every day folder
    assert d.codex_session(home, cwd) == "T-LONG"  # later looks remember it
    stale = dt.datetime.now().timestamp() - 4 * 86400
    os.utime(f, (stale, stale))
    assert d.codex_session(home, cwd) is None  # no longer written: an old session, not this one


def test_unregistered_session_has_no_regs(tmp_path):
    home = tmp_path / ".codex-x"
    procs = {30: {"name": "codex", "args": "codex", "cwd": tmp_path,
                  "env": {"CODEX_HOME": str(home), "ITERM_SESSION_ID": "w0t3p0:G3"}}}
    recs = Discovery(runner(procs), platform="darwin").scan()
    assert recs[0].regs == [] and recs[0].session_id is None


def fake_proc(root: Path, pid: int, argv: list[str], env: dict[str, str], cwd: Path) -> None:
    d = root / str(pid)
    d.mkdir(parents=True)
    (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    (d / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in env.items()) + b"\0")
    (d / "cwd").symlink_to(cwd)


def test_linux_proc_info_keeps_spaces_in_arguments_and_values(tmp_path):
    cwd = tmp_path / "my clone"
    cwd.mkdir()
    fake_proc(tmp_path / "proc", 7, ["codex", "-C", "/a b"], {"CODEX_HOME": "/h o m e", "X": "a=b"}, cwd)
    info = linux_proc_info(7, tmp_path / "proc")
    assert info.argv == ["codex", "-C", "/a b"] and info.cwd == cwd
    assert info.env == {"CODEX_HOME": "/h o m e", "X": "a=b"}


def test_linux_proc_info_of_a_process_that_is_gone(tmp_path):
    assert linux_proc_info(7, tmp_path) is None


@pytest.mark.skipif(sys.platform != "linux", reason="reads the real /proc")
def test_linux_proc_info_of_a_real_process(tmp_path):
    env = {"TMUX": "/tmp/sock,1,0", "TMUX_PANE": "%9"}
    p = subprocess.Popen(["sleep", "30"], env=env, cwd=tmp_path)
    try:
        info = linux_proc_info(p.pid)
    finally:
        p.kill()
        p.wait()
    assert info.argv == ["sleep", "30"] and info.env["TMUX_PANE"] == "%9" and info.cwd == tmp_path.resolve()


def linux_discovery(monkeypatch, tmp_path, env, argv=("claude",)):
    """A Linux scan of one `claude` process with a fake ps and pgrep."""
    monkeypatch.setattr("agent_watcher.discovery.linux_proc_info",
                        lambda pid: linux_proc_info(pid, tmp_path / "proc"))
    fake_proc(tmp_path / "proc", 10, list(argv), env, tmp_path)
    return Discovery(lambda cmd: {"pgrep": "10\n" if cmd[-1] == "claude" else "", "ps": "pts/1\n"}[cmd[0]],
                     platform="linux")


def test_linux_scan_binds_a_tmux_agent_with_no_lsof(tmp_path, monkeypatch):
    recs = linux_discovery(monkeypatch, tmp_path, {"TMUX": "/tmp/s,1,0", "TMUX_PANE": "%4"}).scan()
    assert [(r.term_id, r.cwd) for r in recs] == [("tmux:%4:/tmp/s", tmp_path)]


def test_linux_ignores_iterm_session_outside_tmux(tmp_path, monkeypatch):
    """ITERM_SESSION_ID can arrive over ssh; there is no iTerm2 on this machine to drive."""
    assert linux_discovery(monkeypatch, tmp_path, {"ITERM_SESSION_ID": "w0t0p0:G"}).scan() == []


def test_start_script_is_used_to_relaunch_when_present(tmp_path):
    from .conftest import make_cfg, record
    cfg = make_cfg(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cfg.start_script = str(bin_dir / "start-{agent}")
    r = record(tmp_path, "codex-g", None)
    script = bin_dir / "start-codex-g"
    script.write_text("#!/bin/bash\n")
    script.chmod(0o755)
    a = cfg.agent_config("codex-g", "codex", r.home, r.cwd, r.launch_command())
    assert a.launch == f"{script} {{prompt}}"
    from agent_watcher.templates import CODEX_START_PROMPT, launch_command
    assert shlex.split(launch_command(a.launch, "demo-project", kind=a.kind)) == \
        [str(script), CODEX_START_PROMPT.format(project="demo-project")]
    b = cfg.agent_config("codex-k", "codex", r.home, r.cwd, r.launch_command())  # no script: rebuilt command
    assert b.launch == r.launch_command()


def test_linux_scan_skips_a_claude_print_run(tmp_path, monkeypatch):
    """The watcher's `claude -p` second opinion inherits its tmux pane; it isn't a second session on that home
    (2026-11-24: a 1:1:1 warning for ~/.claude)."""
    argv = ("claude", "-p", "--model", "claude-haiku-5-5", "--tools", "", "--strict-mcp-config")
    assert linux_discovery(monkeypatch, tmp_path, {"TMUX": "/tmp/s,1,0", "TMUX_PANE": "%10"}, argv).scan() == []


def test_one_shot_runs():
    assert one_shot("claude", ["claude", "-p", "hi"]) and one_shot("claude", ["claude", "--print"])
    assert not one_shot("claude", ["claude", "--dangerously-skip-permissions", "join project p"])
    assert one_shot("codex", ["codex", "exec", "fix it"]) and one_shot("codex", ["codex", "-C", "/x", "e", "go"])
    assert not one_shot("codex", ["codex", "-p", "exec", "--remote", "unix://"])  # -p is --profile; "exec" its value
    assert not one_shot("codex", ["codex", "--remote", "unix://", "-C", "/r", "--dangerously-bypass-approvals"])
    assert not one_shot("codex", ["codex", "join project p"])
