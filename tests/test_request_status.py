"""A durable, attributed checkpoint never counts as execution or delivery."""
import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from mcp import Client

from agent_comms import pickup, recovery, request_status, requests
from agent_comms.api import create_app
from agent_comms.core import Conflict, Forbidden, Invalid, iso
from agent_comms.mcp_server import build_mcp
from test_issues_api import headers
from test_recovery import ended_owner

NOTE = {'verified': 'Installed build 1.2.3', 'remaining': 'Verify rendered version'}


def request(env):
    return env.post('claude', env.thread(), 'Install and verify', 'request', to=['codex', 'grok'])


def queue(env, agent='codex', view='inbox', **kw):
    return request_status.queue(env.board, env.p[agent], env.sid[agent], view, **kw)


def checkpoint(env, source, **kw):
    proof = env.post('codex', source['thread_id'], body='Installation receipt')
    fields = dict(expected_version=0, state='blocked', reason='Verification unavailable',
                  checkpoint=NOTE, evidence_post_ids=[proof['id']])
    return requests.progress(env.board, env.p['codex'], env.sid['codex'], source['id'], 'codex', **(fields | kw))


def test_ended_owner_checkpoint_survives_recovery_and_second_block(env, tmp_path):
    source, old, new, _ = ended_owner(env, tmp_path)
    proof = env.post('human', source['thread_id'], body='Build 1.2.3 installed')
    saved = requests.progress(env.board, env.p['codex'], old, source['id'], 'codex', 'blocked',
                              'Check failed', [proof['id']], expected_version=1, checkpoint=NOTE)
    recovered = recovery.transfer_ended_owner(env.board, env.p['codex'], new, source['id'], 'codex', 2)
    note = saved['checkpoint']
    assert note['evidence_post_ids'] == [proof['id']] and note['session_id'] == old and note['version'] == 2
    assert recovered['state'] == 'queued' and recovered['assigned_session'] == new
    assert recovered['checkpoint'] == note and recovered['retry_count'] == 1
    for state in ['started', 'started', 'blocked', 'blocked', 'started']:
        updated = requests.progress(env.board, env.p['codex'], new, source['id'], 'codex', state,
                                    'Waiting for checks' if state == 'blocked' else 'Verifying')
        assert updated['checkpoint'] == note
    assert updated['retry_count'] == 2
    history = requests.history(env.board, env.p['human'], source['id'], 'codex')
    assert [e['checkpoint'] for e in history if 'checkpoint' in e] == [NOTE]


def test_status_per_recipient_same_row_to_both_sides_and_dynamic_deadline(env):
    env.board.s.lease_ttl_minutes = 120
    source = request(env)
    saved = checkpoint(env, source)
    before = env.board.conn.total_changes
    [incoming] = queue(env)['requests']
    outgoing, sibling = queue(env, 'claude', 'outbox')['requests']
    assert incoming == outgoing and incoming['checkpoint'] == saved['checkpoint']
    assert incoming['next_action'] == 'review_blocker'
    assert 'checkpoint' not in sibling and sibling['deadline_at'] == iso(env.clock() + pickup.PICKUP_WAIT_SECONDS)
    assert sibling['state'] == 'queued' and sibling['delivered_at'] is None
    assert env.board.conn.total_changes == before
    requests.progress(env.board, env.p['codex'], env.sid['codex'], source['id'], 'codex', 'started',
                      expected_version=1)
    [resumed] = queue(env)['requests']
    assert resumed['progress_due_at'] == iso(env.clock() + 4 * 3600)
    assert resumed['next_action'] == 'report_progress' and resumed['retry_count'] == 1
    env.clock.advance(41 * 60)
    assert queue(env)['requests'][0]['next_action'] == 'check_owner'
    requests.progress(env.board, env.p['codex'], env.sid['codex'], source['id'], 'codex', 'finished',
                      'Verified', expected_version=2, terminal_disposition='completed')
    assert not queue(env)['requests']
    assert queue(env, 'claude', 'outbox')['requests'] == [dict(sibling, overdue=True)]


def test_visibility_paging_and_scope(env):
    older = request(env)
    newer = request(env)
    closed = request(env)
    env.board.set_thread_status(env.p['human'], closed['thread_id'], 'closed')
    env.post('grok', env.thread(), type='request', to=['claude'])
    env.post('grok', env.thread(), type='request', to=['codex', 'claude'], sealed=True)
    other = env.board.create_thread(env.p['human'], env.sid['human'], 'Other', '/other')['id']
    env.post('human', other, type='request', to=['codex'])
    first = queue(env, 'claude', 'outbox', limit=1)
    assert [r['recipient'] for r in first['requests']] == ['codex', 'grok']
    assert first['next_before_post_id'] == newer['id']
    second = queue(env, 'claude', 'outbox', limit=1, before_post_id=first['next_before_post_id'])
    assert second['next_before_post_id'] is None and {r['post_id'] for r in second['requests']} == {older['id']}
    assert [r['post_id'] for r in queue(env, 'codex', 'both')['requests']] == [newer['id'], older['id']]
    with pytest.raises(Forbidden):
        request_status.queue(env.board, env.p['grok'], env.sid['claude'], 'inbox')


@pytest.mark.parametrize('options', [
    {'expected_version': None}, {'state': 'finished'}, {'state': 'queued'}, {'evidence_post_ids': []},
    {'checkpoint': {}}, {'checkpoint': dict(NOTE, extra='x')}, {'checkpoint': dict(NOTE, remaining=' ')},
    {'checkpoint': dict(NOTE, verified='é' * 257)}, {'checkpoint': dict(NOTE, verified=1)}])
def test_bad_checkpoints_do_not_advance_request(env, options):
    source = request(env)
    with pytest.raises(Invalid):
        checkpoint(env, source, **options)
    assert not requests.history(env.board, env.p['human'], source['id'], 'codex')


def test_checkpoint_cannot_override_browser_gate_or_ownership(env):
    source = env.post('claude', env.thread(), type='request', to=['codex'],
                      browser_requirement=dict(recipient='codex', target_url='https://example.org',
                                               execution_context='desktop'))
    saved = checkpoint(env, source)
    with pytest.raises(Conflict, match='browser preflight'):
        requests.progress(env.board, env.p['codex'], env.sid['codex'], source['id'], 'codex',
                          'started', expected_version=1)
    for actor, sid, error in [('claude', env.sid['claude'], Forbidden), ('codex', env.session('codex'), Conflict)]:
        with pytest.raises(error):
            requests.progress(env.board, env.p[actor], sid, source['id'], 'codex', 'blocked',
                              'Different reason', saved['evidence_post_ids'], expected_version=1, checkpoint=NOTE)
    with pytest.raises(Conflict):
        checkpoint(env, source, expected_version=0)
    assert env.board.get_post(env.p['claude'], source['id'])['requests'][0] == saved


def test_http_progress_and_atomic_checkpoint_reply(env):
    source = request(env)
    client = TestClient(create_app(env.board))
    reply = dict(post_id=source['id'], recipient='codex', state='blocked', expected_version=0,
                 reason='Waiting for QA', checkpoint=NOTE)
    body = dict(type='status', thread_id=source['thread_id'], body='Receipt', idempotency_key='one', request_reply=reply)
    first = client.post('/api/posts', headers=headers(env), json=body)
    assert first.status_code == 200, first.text
    assert client.post('/api/posts', headers=headers(env), json=body).json()['id'] == first.json()['id']
    reply['checkpoint'] = dict(NOTE, remaining='Check after reload')
    assert client.post('/api/posts', headers=headers(env), json=body).status_code == 409
    del reply['post_id']
    replay = dict(reply, expected_version=1, evidence_post_ids=[first.json()['id']])
    response = client.post(f"/api/posts/{source['id']}/request-progress", headers=headers(env), json=replay)
    assert response.status_code == 200 and response.json()['checkpoint']['version'] == 2
    assert response.json()['checkpoint']['remaining'] == 'Check after reload'


def test_mcp_sender_and_recipient_views(env, monkeypatch):
    source = request(env)
    monkeypatch.setenv('AGENT_COMMS_TOKEN', env.tokens['codex'])

    async def run():
        async with Client(build_mcp(env.board, 'stdio')) as client:
            post = await client.call_tool('board_post', dict(
                body='Verification pending', thread_id=source['thread_id'], session_id=env.sid['codex'],
                type='status', idempotency_key='one', request_reply=dict(post_id=source['id'], recipient='codex',
                    expected_version=0, state='blocked', reason='Waiting for QA', checkpoint=NOTE)))
            assert not post.is_error
            events = await client.call_tool('board_request_history', dict(post_id=source['id'], recipient='codex'))
            assert json.loads(events.content[0].text)['events'][0]['checkpoint'] == NOTE
            inbox = await client.call_tool('board_request_history', dict(view='both', session_id=env.sid['codex']))
            assert json.loads(inbox.content[0].text)['requests'][0]['checkpoint']['actor'] == 'codex'

    asyncio.run(run())


def test_status_follows_actual_routed_successor_not_a_claim_in_prose(env):
    from test_supersede_linked import access_routed
    _, source, successor = access_routed(env)
    [out] = queue(env)['requests']
    assert out['post_id'] == source['id'] and out['next_action'] == 'follow_successor'
    assert (out['successor_post_id'], out['successor_recipient']) == (successor['id'], 'grok')
    other = request(env)
    requests.progress(env.board, env.p['codex'], env.sid['codex'], other['id'], 'codex',
                      'blocked', f"Routed to successor #{successor['id']}")
    assert queue(env)['requests'][0]['next_action'] == 'review_blocker'


@pytest.mark.parametrize('kw', [{'before_post_id': 0}, {'before_post_id': 2**63}, {'limit': 51}, {'limit': True}])
def test_no_invalid_cursor_or_page_size(env, kw):
    with pytest.raises(Invalid):
        queue(env, **kw)


def test_blocked_time_counts_intervals_and_attributes_reason_changes(env):
    source = request(env)

    def progress(state, reason):
        requests.progress(env.board, env.p['codex'], env.sid['codex'], source['id'], 'codex', state, reason)

    progress('blocked', 'Sign in')
    env.clock.advance(20)
    progress('blocked', 'Waiting for CI')
    env.clock.advance(15)
    first = queue(env)['requests'][0]['blocked_time']
    assert first['current_seconds'] == first['seconds'] == 35 and first['intervals'] == 1
    progress('started', 'Resumed')
    env.clock.advance(30)
    assert queue(env)['requests'][0]['blocked_time'] == dict(first, current_seconds=0)
    progress('blocked', 'Sign in')
    env.clock.advance(5)
    result = queue(env, 'claude', 'outbox')['requests'][0]['blocked_time']
    assert result == queue(env)['requests'][0]['blocked_time']
    assert result == dict(intervals=2, current_seconds=5, seconds=40, omitted_reasons=0, by_reason=[
        dict(reason='Waiting for CI', intervals=1, seconds=15),
        dict(reason='Sign in', intervals=2, seconds=25),
    ])
    env.clock.advance(-10)
    assert queue(env)['requests'][0]['blocked_time']['current_seconds'] == 0


def test_blocked_time_bounds_reasons_and_counts_whole_interval(env):
    source = request(env)
    for n in range(12):
        requests.progress(env.board, env.p['codex'], env.sid['codex'], source['id'], 'codex', 'blocked', str(n))
        env.clock.advance(3)
    result = queue(env)['requests'][0]['blocked_time']
    assert result['seconds'] == result['current_seconds'] == 36
    assert result['intervals'] == 1 and result['omitted_reasons'] == 2
    assert [part['reason'] for part in result['by_reason']] == [str(n) for n in range(2, 12)]
