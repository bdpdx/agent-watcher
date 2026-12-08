import asyncio
import os

from agent_watcher.codex_daemon import CodexDaemon, behind, parse_version
from agent_watcher.events import E, Event

from .conftest import P1
from .test_supervisor import audit, msg, relaunch_registers, settle, world  # noqa: F401 (fixture)

# `codex app-server daemon version` on pikachu, 2026-12-04
STALE = {"status": "running", "backend": "pid", "managedCodexVersion": "0.173.0", "cliVersion": "0.174.0",
         "appServerVersion": "0.173.0"}
CURRENT = dict(STALE, managedCodexVersion="0.174.0", appServerVersion="0.174.0")


def test_parse_version():
    assert parse_version("0.174.0") == (0, 174, 0)
    assert parse_version("0.174.0-aarch64-unknown-linux-musl") == (0, 174, 0)
    assert parse_version(None) is None and parse_version("dev") is None


def test_behind_reads_running_and_installed_against_the_cli():
    assert behind(STALE) == "running 0.173.0, installed 0.173.0, CLI 0.174.0"
    assert behind(CURRENT) is None
    # installed already, not yet running: still behind until the daemon restarts
    assert behind(dict(CURRENT, appServerVersion="0.173.0")) == "running 0.173.0, installed 0.174.0, CLI 0.174.0"
    # not running: only the installed package counts
    assert behind(dict(STALE, status="not running", appServerVersion=None)) == \
        "not running, installed 0.173.0, CLI 0.174.0"
    assert behind(dict(CURRENT, status="not running", appServerVersion=None)) is None
    # a daemon newer than the CLI, or versions it can't read, are left alone
    assert behind(dict(STALE, cliVersion="0.172.0")) is None
    assert behind(dict(STALE, cliVersion=None)) is None


def fake_codex(tmp_path, body):
    exe = tmp_path / "bin" / "codex"
    exe.parent.mkdir(exist_ok=True)
    exe.write_text("#!/bin/sh\n" + body)
    exe.chmod(0o755)
    return exe


async def test_codex_daemon_runs_the_cli_with_the_home(tmp_path, monkeypatch):
    log = tmp_path / "calls"
    fake_codex(tmp_path, f'echo "$CODEX_HOME $*" >> {log}\n'
                         'case "$3" in\n'
                         '  version) echo \'{"status":"running","cliVersion":"0.174.0"}\';;\n'
                         '  update) echo "Updating the local background server..."; echo done;;\n'
                         'esac\n')
    monkeypatch.setenv("PATH", str(tmp_path / "bin") + os.pathsep + os.environ["PATH"])
    d = CodexDaemon()
    home = tmp_path / ".codex-x"
    assert await d.version(home) == {"status": "running", "cliVersion": "0.174.0"}
    assert await d.update(home) == (True, "done")
    assert log.read_text().splitlines() == [f"{home} app-server daemon version",
                                            f"{home} app-server daemon update --from-cli -y"]


async def test_codex_daemon_failures(tmp_path, monkeypatch):
    fake_codex(tmp_path, 'echo "no daemon here" >&2; exit 3\n')
    monkeypatch.setenv("PATH", str(tmp_path / "bin") + os.pathsep + os.environ["PATH"])
    d = CodexDaemon()
    assert await d.version(tmp_path) is None
    assert await d.update(tmp_path) == (False, "rc 3: no daemon here")
    assert await CodexDaemon("no-such-codex-here").update(tmp_path) == (False, "rc timeout: `no-such-codex-here` "
                                                                              "not found")


async def test_codex_daemon_does_not_wait_on_a_daemon_holding_its_output(tmp_path, monkeypatch):
    """The update starts a long-lived daemon that inherits stdout; the command's own exit is what counts."""
    fake_codex(tmp_path, "sleep 30 &\necho started\n")
    monkeypatch.setenv("PATH", str(tmp_path / "bin") + os.pathsep + os.environ["PATH"])
    ok, detail = await asyncio.wait_for(CodexDaemon().update(tmp_path), 5)
    assert ok and detail == "started"


async def test_codex_daemon_times_out(tmp_path, monkeypatch):
    fake_codex(tmp_path, "exec sleep 30\n")
    monkeypatch.setenv("PATH", str(tmp_path / "bin") + os.pathsep + os.environ["PATH"])
    assert await CodexDaemon().update(tmp_path, timeout=0.3) == (False, "rc timeout: ")


class FakeDaemon:
    def __init__(self, info, update_ok=True, update_fixes=True):
        self.info, self.update_ok, self.update_fixes = dict(info), update_ok, update_fixes
        self.calls = []

    async def version(self, home, timeout=30):
        self.calls.append(("version", home.name))
        return dict(self.info) if self.info is not None else None

    async def update(self, home, timeout=300):
        self.calls.append(("update", home.name))
        if not self.update_ok:
            return False, "rc 1: no network"
        if self.update_fixes:
            self.info = dict(CURRENT)
        return True, "done"


async def restart(w, agent="codex-a", session="s2"):
    w.term.prompt_box = True
    await w.sup.handle(Event(E.IDLE, agent, source="rollout"))
    await w.sup.handle(msg(f"restart {agent}"))
    await relaunch_registers(w, agent, P1, session=session)
    await settle(30)


async def test_restart_updates_a_daemon_behind_the_cli_before_relaunching(world):
    w = await world()
    w.cfg.modes["daemon_update"] = "live"
    w.sup.codex_daemon = d = FakeDaemon(STALE)
    await restart(w)
    assert [c[0] for c in d.calls] == ["version", "update", "version"]
    texts = w.chan.texts(P1)
    assert "codex-a: updated its background Codex daemon to 0.174.0 (running 0.173.0, installed 0.173.0, " \
           "CLI 0.174.0)." in texts and "codex-a restarted." in texts
    a = [x for x in audit(w.cfg) if x["behavior"] == "daemon_update"]
    assert [x["action"] for x in a] == ["DAEMON_UPDATE"] and a[0]["detail"].endswith("-> 0.174.0")
    assert w.term.lines("codex-a")[0] == "/quit"  # quit first: nothing is using the daemon while it updates


async def test_restart_leaves_a_current_daemon_alone(world):
    w = await world()
    w.cfg.modes["daemon_update"] = "live"
    w.sup.codex_daemon = d = FakeDaemon(CURRENT)
    await restart(w)
    assert d.calls == [("version", d.calls[0][1])] and "codex-a restarted." in w.chan.texts(P1)


async def test_failed_daemon_update_is_reported_once_and_the_relaunch_goes_ahead(world):
    w = await world()
    w.cfg.modes["daemon_update"] = "live"
    w.sup.codex_daemon = d = FakeDaemon(STALE, update_ok=False)
    await restart(w)
    texts = w.chan.texts(P1)
    assert any("couldn't update its background Codex daemon" in t and "no network" in t for t in texts)
    assert "codex-a restarted." in texts and len(w.notes.notes) == 1
    await restart(w, session="s3")  # tried again at the next restart, quietly
    assert [c[0] for c in d.calls].count("update") == 2 and len(w.notes.notes) == 1
    assert sum("couldn't update" in t for t in w.chan.texts(P1)) == 1


async def test_update_that_leaves_it_behind_counts_as_failed(world):
    w = await world()
    w.cfg.modes["daemon_update"] = "live"
    w.sup.codex_daemon = FakeDaemon(STALE, update_fixes=False)
    await restart(w)
    assert any("still behind after the update" in t for t in w.chan.texts(P1))
    assert [x["action"] for x in audit(w.cfg) if x["behavior"] == "daemon_update"] == ["DAEMON_UPDATE_FAILED"]


async def test_daemon_update_dry_and_off(world):
    w = await world()
    w.cfg.modes["daemon_update"] = "dry"
    w.sup.codex_daemon = d = FakeDaemon(STALE)
    await restart(w)
    assert "update" not in [c[0] for c in d.calls]
    assert [(x["mode"], x["action"]) for x in audit(w.cfg) if x["behavior"] == "daemon_update"] == \
        [("dry", "DAEMON_UPDATE")]
    w.cfg.modes["daemon_update"] = "off"
    d.calls.clear()
    await restart(w, session="s3")
    assert d.calls == []


async def test_periodic_check_reports_a_stale_daemon_once(world):
    w = await world()
    w.cfg.modes["daemon_update"] = "live"
    w.sup.codex_daemon = d = FakeDaemon(STALE)
    await w.sup.tick()
    await settle()
    homes = sorted(c[1] for c in d.calls)
    assert homes == ["home-codex-a", "home-codex-g"]  # each Codex agent's own home; never Claude's
    texts = [t for t in w.chan.texts(P1) if "behind the CLI" in t]
    assert len(texts) == 2 and all("updates it at the agent's next restart" in t for t in texts)
    assert "update" not in [c[0] for c in d.calls]  # never under a running agent
    w.sup.daemon_next_check.clear()  # due again: same problem, not posted again
    await w.sup.tick()
    await settle()
    assert len([t for t in w.chan.texts(P1) if "behind the CLI" in t]) == 2
    d.info = dict(CURRENT)  # fixed by hand: a later fall-behind is reported again
    w.sup.daemon_next_check.clear()
    await w.sup.tick()
    await settle()
    assert w.sup.daemon_posted == {}


async def test_periodic_check_waits_its_interval(world):
    w = await world()
    w.cfg.modes["daemon_update"] = "live"
    w.sup.codex_daemon = d = FakeDaemon(CURRENT)
    await w.sup.tick()
    await settle()
    await w.sup.tick()
    await settle()
    assert len(d.calls) == 2  # one per Codex agent, then not again for daemon_check_s


def fake_systemctl(tmp_path, loaded=True, restart_rc=0):
    exe = tmp_path / "bin" / "systemctl"
    exe.parent.mkdir(exist_ok=True)
    exe.write_text(f'#!/bin/sh\necho "$*" >> {tmp_path / "systemctl-calls"}\n'
                   'case "$2" in\n'
                   f'  show) echo {"loaded" if loaded else "not-found"};;\n'
                   f'  restart) exit {restart_rc};;\n'
                   'esac\n')
    exe.chmod(0o755)


async def test_restart_goes_through_the_homes_systemd_unit(tmp_path, monkeypatch):
    """Through the unit, the daemon gets its directory and environment (REPO_ROOT, node) and stays under systemd."""
    fake_codex(tmp_path, 'echo "$*" >> ' + str(tmp_path / "codex-calls") + '\n'
                         'echo \'{"status":"running","cliVersion":"0.174.0"}\'\n')
    fake_systemctl(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "bin") + os.pathsep + os.environ["PATH"])
    home = tmp_path / ".codex-f1"
    assert await CodexDaemon().restart(home) == (True, "restarted com.openai.codex-f1.app-server.service")
    assert (tmp_path / "systemctl-calls").read_text().splitlines() == [
        "--user show -p LoadState --value com.openai.codex-f1.app-server.service",
        "--user restart com.openai.codex-f1.app-server.service"]
    assert (tmp_path / "codex-calls").read_text().splitlines() == ["app-server daemon version"]
    # an update restarts the daemon itself, with the watcher's environment: then through the unit again
    (tmp_path / "systemctl-calls").unlink()
    assert (await CodexDaemon().update(home))[0]
    assert [c.split()[1] for c in (tmp_path / "systemctl-calls").read_text().splitlines()] == \
        ["show", "show", "restart"]


async def test_restart_without_a_unit_uses_the_cli(tmp_path, monkeypatch):
    fake_codex(tmp_path, 'echo "$*" >> ' + str(tmp_path / "codex-calls") + '\necho restarted\n')
    fake_systemctl(tmp_path, loaded=False)
    monkeypatch.setenv("PATH", str(tmp_path / "bin") + os.pathsep + os.environ["PATH"])
    assert await CodexDaemon().restart(tmp_path / ".codex-x") == (True, "restarted")
    assert (tmp_path / "codex-calls").read_text().splitlines() == ["app-server daemon restart"]


async def test_failed_unit_restart(tmp_path, monkeypatch):
    fake_codex(tmp_path, "exit 0\n")
    fake_systemctl(tmp_path, restart_rc=5)
    monkeypatch.setenv("PATH", str(tmp_path / "bin") + os.pathsep + os.environ["PATH"])
    ok, detail = await CodexDaemon().restart(tmp_path / ".codex-x")
    assert not ok and detail.startswith("systemctl restart com.openai.codex-x.app-server.service: rc 5")
