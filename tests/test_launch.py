"""Launch prompts follow the configured client kind across every command source."""

import shlex

import pytest

from agent_watcher.actuator import Actuator
from agent_watcher.discovery import AgentRecord
from agent_watcher.templates import CODEX_START_PROMPT, RECOVERY_PROMPT

from .conftest import FakeTerminal, make_cfg


@pytest.mark.parametrize("kind", ["codex", "claude", "agy"])
@pytest.mark.parametrize("source", ["rebuilt", "start_script", "custom"])
@pytest.mark.parametrize("recovery", [False, True])
async def test_shell_launch_uses_configured_kind_for_every_command_source(tmp_path, kind, source, recovery):
    cfg = make_cfg(tmp_path)
    name = "worker"  # identity and command names do not select the prompt
    clone = tmp_path / "clone with spaces"
    rec = AgentRecord(kind, tmp_path / "home's directory", 100, "TAB", clone, [kind])
    script = tmp_path / "bin with spaces" / "start-worker"
    if source == "start_script":
        script.parent.mkdir()
        script.write_text("#!/bin/sh\n")
        script.chmod(0o755)
        cfg.start_script = str(script.parent / "start-{agent}")
    elif source == "custom":
        cfg.overrides[name] = {"launch": "custom-client --initial {prompt}"}
    a = cfg.agent_config(name, kind, rec.home, rec.cwd, rec.launch_command())
    cfg.agents[name] = a
    term = FakeTerminal()
    act = Actuator(cfg, term, cfg.state_dir / "audit.log")

    assert await act.shell_launch(name, "restart", "test-project", recovery=recovery)

    [command] = term.lines(name)
    argv = shlex.split(command)
    template = RECOVERY_PROMPT if recovery else CODEX_START_PROMPT if kind == "codex" else "join project {project}"
    assert argv[-1] == template.format(project="test-project")
    if source == "start_script":
        assert argv[:-1] == [str(script)] + (["-i"] if kind == "agy" else [])
    elif source == "custom":
        assert argv[:-1] == ["custom-client", "--initial"]
    else:
        assert argv[:3] == ["cd", str(clone), "&&"]
