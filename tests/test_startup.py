import json

import pytest

from agent_watcher.discovery import Registration
from agent_watcher.startup import StartupLog, launch_project, requested_project
from agent_watcher.templates import CODEX_START_PROMPT, RECOVERY_PROMPT
from agent_watcher.events import E, Event
from .conftest import P1, P2, record
from .test_supervisor import World, settle


@pytest.mark.parametrize('kind,argv,entry', [
    ('claude', ['claude', 'join project '+P1], {'type': 'user', 'message': {'content': 'join project '+P1}}),
    ('codex', ['codex', CODEX_START_PROMPT.format(project=P1)], {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'join project '+P1}}),
    ('agy', ['agy', '-i', 'join project '+P1], {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': '<USER_REQUEST>\njoin project '+P1+'\n</USER_REQUEST>'}),
])
def test_startup_prompt_sources(tmp_path, kind, argv, entry):
    assert launch_project(argv) == P1
    path = tmp_path / 'transcript.jsonl'
    path.write_text(json.dumps(entry) + '\n')
    state = StartupLog()
    state.read(path, kind)
    assert state.project == P1
    assert state.offset == path.stat().st_size
    assert requested_project('please describe how to join project '+P1) is None
    assert requested_project(RECOVERY_PROMPT.format(project=P1)) == P1


@pytest.mark.parametrize('kind', ['claude', 'codex', 'agy'])
@pytest.mark.parametrize('outcome', ['missing', 'stale', 'wrong', 'wrong_identity', 'success', 'blocked'])
async def test_expected_startup(tmp_path, kind, outcome):
    world = World(tmp_path, agents={'claude-a': None}, projects=(P1, P2))
    now = 1000
    world.sup.now = lambda: now
    rec = record(tmp_path, kind+'-b', None, session='new', kind=kind)
    rec.expected_project = P1
    rec.startup_agent = kind+'-b'
    world.records = {'candidate': rec}
    if outcome == 'stale':
        rec.regs = [Registration(P1, kind+'-b', 'old')]
    if outcome == 'wrong':
        rec.regs = [Registration(P2, kind+'-b', 'new')]
    if outcome == 'wrong_identity':
        rec.regs = [Registration(P1, 'another-bot', 'new')]
    if outcome == 'blocked':
        world.sup.note_startup_hook(rec.home, 'new', 'join project '+P1, [Event(E.DIALOG, None)])
    world.scan()
    if outcome == 'success':
        rec.regs = [Registration(P1, kind+'-b', 'new')]
        world.scan()
        rec.regs = []  # intentional detach after success does not alert
    now += 1
    world.scan()
    world.scan()
    await settle(3)
    alerts = [t for t in world.chan.texts(P1) if 'Startup incomplete' in t]
    if outcome == 'success':
        assert not alerts
    else:
        assert len(alerts) == 1
        if outcome == 'wrong':
            assert 'different project' in alerts[0]
            assert kind+'-b' not in world.sup.agents
        elif outcome == 'wrong_identity':
            assert 'different Slack bot identity' in alerts[0]
            assert 'another-bot' not in world.sup.agents
        elif outcome == 'blocked':
            assert 'observed startup signal: dialog' in alerts[0]
        else:
            assert 'cause unknown' in alerts[0]
    assert not world.term.sent


async def test_no_startup_alert_for_local_or_paused(tmp_path):
    world = World(tmp_path, agents={'claude-a': None})
    now = 1000
    world.sup.now = lambda: now
    rec = record(tmp_path, 'codex-b', None)
    world.records = {'local': rec}
    world.scan()
    now += 10
    world.scan()
    rec.expected_project = P1
    world.sup.paused = True
    world.scan()
    now += 10
    world.scan()
    await settle(3)
    assert not world.chan.texts(P1)


async def test_completed_startup_survives_watcher_restart(tmp_path):
    first = World(tmp_path, agents={'claude-a': None})
    rec = record(tmp_path, 'codex-b', P1, session='new')
    rec.expected_project, rec.startup_agent = P1, 'codex-b'
    first.records = {'candidate': rec}
    first.scan()
    await settle(2)
    second = World(tmp_path, agents={'claude-a': None})
    second.records = {'candidate': rec}
    rec.regs = []
    now = 10000
    second.sup.now = lambda: now
    second.scan()
    now += 10
    second.scan()
    await settle(2)
    assert not any('Startup incomplete' in t for t in second.chan.texts(P1))


async def test_unverified_identity_still_attaches_and_is_reported(tmp_path):
    world = World(tmp_path, agents={'claude-a': None})
    now = 1000
    world.sup.now = lambda: now
    rec = record(tmp_path, 'codex-b', P1)
    rec.expected_project = P1
    world.records = {'candidate': rec}
    world.scan()
    assert 'codex-b' in world.sup.agents
    now += 1
    world.scan()
    await settle(2)
    assert 'codex-b' in world.sup.agents
    assert any('identity has not been verified' in t for t in world.chan.texts(P1))


@pytest.mark.parametrize('kind', ['claude', 'codex', 'agy'])
def test_discovery_startup_process_generation(tmp_path, monkeypatch, kind):
    import datetime as dt
    from agent_watcher.discovery import Discovery, agy_transcript, transcript_dir
    from .test_discovery import write_state

    rec = record(tmp_path, kind+'-b', None, session='old', kind=kind)
    rec.argv = [kind, 'join project '+P1] if kind != 'agy' else [kind, '-i', 'join project '+P1]
    rec.home.mkdir()
    (rec.home / 'slack-mcp-server.env').touch()
    def runner(cmd):
        assert cmd[0] == 'slack-mcp-server'
        return json.dumps({'home': str(rec.home), 'agent': kind+'-b', 'workspace_id': 'TTEST'})
    d = Discovery(runner)
    monkeypatch.setattr(d, '_pids', lambda name: [rec.pid] if name == kind else [])
    monkeypatch.setattr(d, '_proc', lambda pid, name: record_for_process(pid))
    def record_for_process(pid):
        from dataclasses import replace
        return replace(rec, pid=pid)

    def session(sid):
        if kind == 'claude':
            path = transcript_dir(rec.home, rec.cwd) / (sid+'.jsonl')
            lines = [{'type': 'user', 'message': {'content': 'join project '+P1}}]
            d.hook_sessions[rec.home] = sid
        elif kind == 'agy':
            path = agy_transcript(rec.home, sid)
            lines = [{'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': '<USER_REQUEST>\njoin project '+P1+'\n</USER_REQUEST>'}]
            d.hook_sessions[rec.home] = sid
        else:
            now = dt.datetime.now(dt.timezone.utc)
            path = rec.home / 'sessions' / now.strftime('%Y/%m/%d') / ('rollout-'+sid+'.jsonl')
            lines = [{'type': 'session_meta', 'payload': {'id': sid, 'thread_source': 'user', 'cwd': str(rec.cwd), 'timestamp': now.isoformat()}},
                     {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'join project '+P1}}]
        path.parent.mkdir(parents=True, exist_ok=True)
        for line in lines:
            line['timestamp'] = dt.datetime.now(dt.timezone.utc).isoformat()
        path.write_text(''.join(json.dumps(line)+'\n' for line in lines))

    session('old')
    write_state(rec.home, [{'project': P1, 'agent': kind+'-b', 'session_id': 'old'}])
    assert d.scan()[0].regs[0].session_id == 'old'
    # A cold watcher can disqualify an old transcript from process start time.
    rec.process_started_at = dt.datetime.now(dt.timezone.utc).timestamp() + 5
    assert d.scan()[0].session_id is None
    rec.process_started_at = None
    assert d.scan()[0].session_id == 'old'
    rec.pid += 1
    stale = d.scan()[0]
    assert stale.expected_project == P1 and stale.session_id is None and not stale.regs
    session('new')
    fresh = d.scan()[0]
    assert fresh.session_id == 'new' and fresh.expected_project == P1 and not fresh.regs
    assert d.startup_identity(rec.home, 'new', 'TTEST') == kind+'-b'
    write_state(rec.home, [{'project': P1, 'agent': kind+'-b', 'session_id': 'new'}])
    assert d.scan()[0].regs[0].session_id == 'new'


async def test_startup_without_session_alerts_once_even_when_session_appears(tmp_path):
    world = World(tmp_path, agents={'claude-a': None})
    now = 1000
    world.sup.now = lambda: now
    rec = record(tmp_path, 'codex-b', None)
    rec.session_id, rec.expected_project, rec.startup_agent = None, P1, 'codex-b'
    world.records = {'candidate': rec}
    world.scan()
    now += 1
    world.scan()
    rec.session_id = 'new'
    world.scan()
    now += 1
    world.scan()
    await settle(2)
    alerts = [t for t in world.chan.texts(P1) if 'Startup incomplete' in t]
    assert len(alerts) == 1 and 'no current session identified yet' in alerts[0]


async def test_paused_actual_agy_bot(tmp_path):
    world = World(tmp_path, agents={'claude-a': None})
    now = 1000
    world.sup.now = lambda: now
    rec = record(tmp_path, 'agy', None, kind='agy', home=tmp_path / '.gemini')
    rec.expected_project, rec.startup_agent = P1, 'gemini-b'
    world.sup.paused_names.add('gemini-b')
    world.records = {'candidate': rec}
    world.scan()
    now += 2
    world.scan()
    await settle(2)
    assert not world.chan.texts(P1)


async def test_old_disconnected_session_at_first_watcher_start(tmp_path):
    world = World(tmp_path, agents={'claude-a': None})
    now = 1000
    world.sup.now = lambda: now
    rec = record(tmp_path, 'codex-b', None)
    rec.expected_project, rec.startup_agent, rec.startup_requested_at = P1, 'codex-b', 10
    world.records = {'candidate': rec}
    world.scan()
    now += 2
    world.scan()
    await settle(2)
    assert not world.chan.texts(P1)
