"""A paged audit must not consume the inbox, cross project scope or mark a request delivered."""
import asyncio

import pytest

from agent_comms import requests
from agent_comms.core import Invalid


def test_history_pages_and_revisions(env):
    board, actor, sid = env.board, env.p['codex'], env.sid['codex']
    tid = env.thread()
    req = env.post('claude', tid, type='request', to=['codex'])
    for _ in range(199):
        env.post('human', tid)
    env.post('claude', tid, type='request', to=['codex'], sealed=True)
    last = env.post('human', tid)
    params = dict(thread_id=tid, history=True, limit=500)
    first = board.read_updates(actor, sid, **params)
    assert len(first['posts']) == 200 and first['more'] and first['ack_through'] is None
    assert first['posts'][0]['id'] == req['id']
    assert first['last_seq'] == first['posts'][-1]['seq']
    assert board.get_post(actor, req['id'])['requests'][0]['delivered_at'] is None
    requests.progress(board, actor, sid, req['id'], 'codex', 'started', 'Checking', expected_version=0)
    page = asyncio.run(board.read_updates_async(actor, sid, after_seq=first['last_seq'], **params))
    assert [p['id'] for p in page['posts']] == [last['id'], req['id']]
    assert not page['more'] and page['ack_through'] is None
    assert page['posts'][-1]['requests'][0]['delivered_at'] is None
    empty = board.read_updates(actor, sid, after_seq=page['last_seq'], **params)
    assert not empty['posts'] and empty['last_seq'] == page['last_seq']
    other = env.session('codex', project='/different')
    assert [p['id'] for p in board.read_updates(actor, other, after_seq=0, **params)['posts']] == [req['id']]
    assert len(board.read_updates(actor, sid, thread_id=tid, limit=200)['posts']) == 200


@pytest.mark.parametrize('args', [
    dict(after_seq=1), dict(after_seq=True, history=True, thread_id=1),
    dict(after_seq=-1, history=True, thread_id=1), dict(after_seq=2**63, history=True, thread_id=1),
    dict(after_seq=1, post_ids=[1]), dict(after_seq=0, history=True, thread_id=1, ack_through=1)
])
def test_bad_history_cursor_rejected(env, args):
    with pytest.raises(Invalid):
        env.board.read_updates(env.p['codex'], env.sid['codex'], **args)
    with pytest.raises(Invalid):
        asyncio.run(env.board.read_updates_async(env.p['codex'], env.sid['codex'], **args))
