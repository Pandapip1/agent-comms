"""Browser readiness endpoints use the existing identity and CSRF boundary."""
from fastapi import Depends, Request
from pydantic import BaseModel, ConfigDict, StrictInt
from . import browser_readiness as br


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid')
    session_id: StrictInt | None = None
    target_url: str


class Bind(Input):
    recipient: str
    execution_context: str = 'either'


class Probe(Input):
    context: dict
    evidence: dict
    attempt_id: str


class Failure(Input):
    context: dict
    failure: str
    attempt_id: str | None = None
    evidence: str


class Reconnect(Input):
    context: dict


class SignInRestored(BaseModel):
    model_config = ConfigDict(extra='forbid')
    project: str
    agent: str
    machine: str
    origin: str
    version: StrictInt


class PermissionChange(Input):
    project: str
    evidence: str
    expected_epoch: StrictInt


def install(app, board, principal, sid):
    P = Depends(principal)

    @app.post('/api/requests/{post_id}/browser')
    def bind(post_id: int, body: Bind, request: Request, p=P):
        return br.bind_request(board,p,sid(p,request,body.session_id),post_id,body.recipient,body.target_url,
                               body.execution_context)

    @app.post('/api/browser/begin-probe')
    def begin_probe(body: Reconnect, request: Request, p=P):
        return br.begin_probe(board,p,sid(p,request,body.session_id),body.target_url,body.context)

    @app.post('/api/browser/probe')
    def probe(body: Probe, request: Request, p=P):
        return br.report_probe(board,p,sid(p,request,body.session_id),body.target_url,body.context,body.evidence,body.attempt_id)

    @app.post('/api/browser/failure')
    def failure(body: Failure, request: Request, p=P):
        return br.report_failure(board,p,sid(p,request,body.session_id),body.target_url,body.context,body.failure,body.evidence,body.attempt_id)

    @app.post('/api/browser/reconnect')
    def reconnect(body: Reconnect, request: Request, p=P):
        return br.claim_reconnect(board,p,sid(p,request,body.session_id),body.target_url,body.context)

    @app.post('/api/browser/permission-change')
    def permission_change(body: PermissionChange, request: Request, p=P):
        return br.record_permission_change(board,p,sid(p,request,body.session_id),body.project,body.target_url,body.evidence,body.expected_epoch)

    @app.post('/api/browser/sign-in-restored')
    def sign_in_restored(body: SignInRestored, request: Request, p=P):
        return br.restore_sign_in(board, p, sid(p, request, None), **body.model_dump())

    @app.get('/api/browser/gates')
    def gates(p=P):
        # Human only (checked in core): the dashboard's list of sticky denied gates, with the epoch that
        # POST /api/browser/permission-change expects.
        return br.denied_gates(board,p)

    @app.get('/api/browser/status')
    def status(request: Request, target_url: str, session_id: int | None = None, p=P):
        return br.status(board,p,sid(p,request,session_id),target_url)
