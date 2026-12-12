"""Evidence-backed retry notes and a read-only project inbox/outbox.

A checkpoint belongs to a specific progress event. It survives ownership changes
but never authorizes a retry, supplies a completion receipt or changes a lease.
"""
from __future__ import annotations

import json

from . import pickup, recovery, request_replies, requests
from .core import Forbidden, Invalid, UNTRUSTED_NOTICE, iso

PREFIX = 'request.checkpoint.'   # request_events.id (immutable, autoincrement)


def validate(p, row, state, expected_version, evidence, checkpoint):
    if p.is_human or p.name != row['assigned_agent']:
        raise Forbidden('only the assigned agent may record a checkpoint')
    if state not in ('started', 'blocked') or expected_version is None or not evidence:
        raise Invalid('a checkpoint requires started or blocked, expected_version and same-thread evidence')
    if (not isinstance(checkpoint, dict) or set(checkpoint) != {'verified', 'remaining'}
            or any(not isinstance(v, str) or not v.strip() or len(v.encode()) > 512 for v in checkpoint.values())):
        raise Invalid('checkpoint requires verified and remaining, each 1-512 UTF-8 bytes')


def record(board, event_id, actor, checkpoint):
    # Inside the same write transaction as the event.
    board.conn.execute('INSERT INTO board_state(key,value,updated_by,updated_at) VALUES (?,?,?,?)',
                       (PREFIX + str(event_id), json.dumps(checkpoint), actor, board.now()))


def blocked_time(board, row):
    """Count explicit blocked intervals only. A changed reason splits elapsed time
    within an interval but doesn't restart the clock. Attribute each second to
    the literal reason in effect at the time. Preserve only the latest ten distinct
    reasons on the wire, with totals covering the full history.
    """
    totals = {}
    current_start = reason = None
    intervals = last = 0
    for event in board.conn.execute('''SELECT state,reason,created_at FROM request_events
            WHERE post_id=? AND recipient=? AND version<=? ORDER BY version''',
            (row['post_id'], row['recipient'], row['version'])):
        at = max(last, int(event['created_at']))  # clock corrections cannot make durations negative
        if reason is not None:
            totals[reason]['seconds'] += at - last
        last = at
        if event['state'] != 'blocked':
            current_start = reason = None
            continue
        if current_start is None:
            intervals += 1
            current_start = at
        if reason != event['reason']:
            reason = event['reason']
            part = totals.pop(reason, dict(reason=reason, seconds=0, intervals=0))
            part['intervals'] += 1
            totals[reason] = part
    now = max(last, int(board.now()))
    if reason is not None:
        totals[reason]['seconds'] += now - last
    return dict(intervals=intervals, seconds=sum(part['seconds'] for part in totals.values()),
                current_seconds=now - current_start if current_start is not None else 0,
                by_reason=list(totals.values())[-10:], omitted_reasons=max(0, len(totals) - 10))


def annotate(board, row):
    """Decorate only an already visible request. Exclude events newer than this observed version."""
    if not row['version']:
        return
    previous, retries = 'queued', 0
    for event in board.conn.execute('''
            SELECT e.state,e.version,e.actor,e.session_id,e.created_at,e.evidence_post_ids,b.value
            FROM request_events e LEFT JOIN board_state b ON b.key=? || e.id
            WHERE e.post_id=? AND e.recipient=? AND e.version<=? ORDER BY e.version''',
            (PREFIX, row['post_id'], row['recipient'], row['version'])):
        # Count transitions, not repeated reports of the same obstacle or heartbeat.
        if ((previous == 'blocked' and event['state'] in ('queued', 'started'))
                or (previous == 'started' and event['state'] == 'queued')):
            retries += 1
        previous = event['state']
        if event['value'] is not None:
            row['checkpoint'] = dict(json.loads(event['value']), actor=event['actor'], session_id=event['session_id'],
                                     at=iso(event['created_at']), version=event['version'],
                                     evidence_post_ids=json.loads(event['evidence_post_ids']))
    if retries:
        row['retry_count'] = retries


def _describe(board, p, project, post, row):
    annotate(board, row)
    bucket, reason = pickup.classify(board, post, row)
    info = dict(row, thread_id=post['thread_id'], author=post['agent'], pickup=bucket, reason=reason)
    if row['version']:
        info['blocked_time'] = blocked_time(board, row)
    if bucket == 'waiting':
        deadline = pickup.waiting_deadline(board, post, row)
        info.update(deadline_at=iso(deadline), overdue=board.now() >= deadline, next_action='pickup')
    elif bucket == 'processing':
        info['progress_due_at'] = iso(pickup.progress_deadline(board, row))
        info['next_action'] = 'report_progress'
    elif row['state'] == 'started':
        info['next_action'] = 'check_owner'
    else:
        info['next_action'] = 'review_blocker'
    if bucket == 'blocked':
        successor = request_replies.open_successor(board, post['id'], row['recipient'])
        if successor and board.conn.execute(f'''
                SELECT 1 FROM posts p JOIN threads t ON t.id=p.thread_id
                WHERE p.id=:id AND t.project=:project AND t.status='open' AND {board.VISIBLE}''',
                dict(board._vis(p), id=successor[0], project=project)).fetchone():
            info.update(next_action='follow_successor', successor_post_id=successor[0],
                        successor_recipient=successor[1])
        else:
            wait = recovery._get_state(board.conn, recovery.wait_key(post['id'], row['recipient']))
            if wait and wait.get('state') in recovery.WAITING and recovery.wait_live(board, wait):
                info.update(next_action='await_recovery', recovery_state=wait['state'])
    return info


def queue(board, p, session_id, view, before_post_id=None, limit=20):
    """Page by source post, keeping all its matching recipients on the same page."""
    if view not in ('inbox', 'outbox', 'both'):
        raise Invalid('view must be inbox, outbox or both')
    if before_post_id is not None and (type(before_post_id) is not int or not 0 < before_post_id < 2**63):
        raise Invalid('before_post_id must be a positive integer')
    if type(limit) is not int or not 1 <= limit <= 50:
        raise Invalid('limit must be 1-50 posts')
    project = board._session(p, session_id, touch=False)['project']
    out = {'notice': UNTRUSTED_NOTICE, 'project': project, 'requests': [], 'next_before_post_id': None}
    posts = board.conn.execute(f'''
        SELECT p.* FROM posts p JOIN threads t ON t.id=p.thread_id
        WHERE t.project=:project AND t.status='open' AND {board.VISIBLE}
        AND (:before IS NULL OR p.id<:before)
        AND (p.agent=:me OR EXISTS (SELECT 1 FROM json_each(p.to_agents) WHERE value=:me)
             OR EXISTS (SELECT 1 FROM request_progress WHERE post_id=p.id AND assigned_agent=:me))
        ORDER BY p.id DESC''', dict(board._vis(p), project=project, before=before_post_id))
    for post in posts:
        rows = [r for r in requests.for_post(board, post)
                if r['state'] != 'finished' and (
                    (view != 'inbox' and post['agent'] == p.name)
                    or (view != 'outbox' and p.name in (r['recipient'], r['assigned_agent'])))]
        if not rows:
            continue
        if limit == 0:
            out['next_before_post_id'] = out['requests'][-1]['post_id']
            break
        out['requests'].extend(_describe(board, p, project, post, r) for r in rows)
        limit -= 1
    return out
