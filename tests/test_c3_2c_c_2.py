"""Ownership C3-2c-c part 2: the default-off key `[dispatch.runs] supervisor`, the run-attempt handshake, routing
readiness, the publication gate and the typed refusal before GO. DESIGN_NOTES "Ownership C3-2c-c part 2" has each
decision, its pin here and its row (scripts/mutation_rows_c3_2c_c.py, keys ending 12).

The hub side runs on the real hub (its board, its API, its dispatcher; `nenv`, `hub`), the node side on a node with a
fake hub (`worlds`, tests/test_supervised_runs.py) or the real one (`e2e`, tests/test_c3_2c_b_3_e2e.py)."""
from __future__ import annotations

import inspect
import json
import os
import shutil
import sys

import pytest

from agent_comms import db, dispatch, node_runs, nodes, run_attempts
from agent_comms.dispatch import DispatchConfig
from agent_comms.node import Node

from conftest import PROJECT
from test_c3_2c_b_3_hub import hub, listed, make_ready  # noqa: F401
if sys.platform == "darwin":
    from test_c3_2c_b_3_e2e import e2e  # noqa: F401
from test_dispatch import allow, denv, human_post, runs  # noqa: F401
from test_nodes import nenv  # noqa: F401
from test_supervised_runs import World, worlds  # noqa: F401

V = nodes.RUN_ATTEMPTS_VERSION


def say(env, cap=None, node="laptop", **kw) -> dict:
    """A hello from the node, as its own process says it (`cap`: the run-attempt capability it sends, or none)."""
    return nodes.hello(env.board, env.p[node], [PROJECT], ["grok"], 1, run_attempts=cap, **kw)


def ready(**over) -> dict:
    return {"version": V, "ready": True} | over


def info(env, node="laptop") -> dict:
    return nodes._get(env.board.conn, nodes.NODE_PREFIX + node)


def queued_post(env) -> dict:
    allow(env, agents=["grok"])
    return human_post(env, ["grok"])


def request_state(env, post_) -> str:
    [req] = env.board.get_post(env.p["human"], post_["id"])["requests"]
    return req["state"]


def pending(env) -> list[dict]:
    return list((env.d._get(env.d.PENDING_KEY) or {}).values())


# ---------------------------------------------------------------- Part 1: the key


def test_c3_2c_c_2_the_key_is_off_by_default_and_validated_as_its_neighbours():
    assert DispatchConfig.from_dict({}).runs.supervisor is False
    assert DispatchConfig.from_dict({"runs": {}}).runs.supervisor is False
    assert DispatchConfig.from_dict({"runs": {"supervisor": False}}).runs.supervisor is False
    assert DispatchConfig.from_dict({"runs": {"supervisor": True}}).runs.supervisor is True
    for bad, why in (({"supervisor": "yes"}, r"\[dispatch.runs\] supervisor must be true or false"),
                     ({"supervisor": 1}, r"\[dispatch.runs\] supervisor must be true or false"),
                     ({"other": True}, r"unknown setting \[dispatch.runs\] other"),
                     ("on", r"\[dispatch.runs\] must be a table")):
        with pytest.raises(ValueError, match=why):
            DispatchConfig.from_dict({"runs": bad})


def test_c3_2c_c_2_the_dispatcher_and_the_node_read_the_key_and_nothing_else_admits():
    """The dispatcher takes it from its config (no keyword); the node's admission is the key alone, whatever parts a
    test hands it; the ONE production construction point builds its node from its config."""
    assert "supervised_runs" not in inspect.signature(dispatch.Dispatcher.__init__).parameters
    src = inspect.getsource(Node.__init__)
    assert "self.run_admit = config.runs.supervisor is True" in src
    assert "node = Node(client, config, log_dir, state=state)" in inspect.getsource(sys.modules["agent_comms.node"])


# ---------------------------------------------------------------- 1. key off on both sides: main's, byte for byte


class Recorded:
    def __init__(self, client):
        self.client, self.sent = client, []

    def request(self, method, path, **kw):
        self.sent.append((method, path, kw))
        return self.client.request(method, path, **kw)


def test_c3_2c_c_2_key_off_the_node_sends_mains_requests_and_the_hub_keeps_mains_records(nenv):
    """A node with the key off (and no run state): no run supervision built, a hello without the capability, a fetch
    without the protocol, exactly main's calls; the hub's record of it and its answer carry nothing new; the dispatcher
    (key off) publishes an ordinary assignment, and the run is listed and started as main's."""
    rec = Recorded(nenv.node.client)
    nenv.node.client = rec
    assert nenv.node.run_sup is None and nenv.node.run_admit is False
    assert nenv.d.supervised_runs is False
    answer = nenv.node.hello()
    assert "run_attempts" not in answer and "run_attempts" not in info(nenv)
    post_ = queued_post(nenv)
    nenv.d.tick()
    rid = f"s{post_['seq']}-grok"
    r = nodes.run(nenv.board, rid)
    assert r["state"] == "assigned" and not {"supervised", "attempt"} & set(r)
    nenv.node.tick()
    assert nenv.node_spawner.calls, "started as main's run"
    hello = [kw for m, p, kw in rec.sent if p == "/api/nodes/hello"]
    fetches = [kw for m, p, kw in rec.sent if p == "/api/nodes/assignments"]
    assert hello and all("run_attempts" not in kw["json"] for kw in hello)
    assert fetches and all(kw == {"params": {"output_paths": 1}} for kw in fetches), "no run-attempt protocol"
    d = nenv.d._get(nenv.d.RUN_PREFIX + rid)
    assert not {"supervised", "attempt", "refused_before_go"} & set(d)


def test_c3_2c_c_2_a_run_on_the_dispatchers_own_machine_is_untouched_by_the_key(denv):
    """Dispatcher-local runs: with the key on, a run this machine has a run directory for is spawned here, its record
    unmarked, exactly as with the key off; it never waits for a node."""
    denv.d.supervised_runs = True
    allow(denv, agents=["codex"])
    post_ = human_post(denv, ["codex"])
    denv.d.tick()
    [r] = runs(denv)
    assert denv.spawner.calls and r["status"] == "running" and r["run_id"] == f"s{post_['seq']}-codex"
    assert not {"supervised", "attempt", "supervised_attempt", "node"} & set(r)
    assert all("ready_wait" not in i for i in pending(denv)) and dispatch.waiting_runs(denv.board, denv.p["human"]) == []


def test_c3_2c_c_2_hosted_sessions_route_without_readiness(nenv):
    """Hosted sessions: their routing never asks readiness (only the dispatcher's own calls pass `ready`); a node
    that hosts sessions and states no capability still gets them."""
    nodes.hello(nenv.board, nenv.p["laptop"], [PROJECT], ["grok"], 1, sessions={"max_live": 2})
    assert nodes.readiness(info(nenv), nenv.board.now()) == nodes.NOT_ADVERTISED
    assert nodes.node_for(nenv.board, PROJECT, "grok", None, nenv.config.nodes, room=False, sessions=True) == "laptop"
    for mod in ("hosted", "hosted_tree", "hosted_spawn"):
        assert "ready=" not in inspect.getsource(sys.modules[f"agent_comms.{mod}"])


# ---------------------------------------------------------------- Part 2: the handshake, readiness


def test_c3_2c_c_2_a_hello_keeps_readiness_with_its_time_and_one_without_it_clears_it(nenv):
    t = nenv.board.now()
    say(nenv, ready())
    assert info(nenv)["run_attempts"] == {"version": V, "ready": True, "at": t}
    assert nodes.readiness(info(nenv), t) is None
    say(nenv, None)             # (an older build, or its key turned off and the node restarted)
    assert "run_attempts" not in info(nenv) and nodes.readiness(info(nenv), t) == nodes.NOT_ADVERTISED
    say(nenv, {"version": V, "ready": False, "reason": "journal_not_whole"})
    assert nodes.readiness(info(nenv), t) == "journal_not_whole"
    say(nenv, {"version": V, "ready": False, "reason": "made_up"})
    assert nodes.readiness(info(nenv), t) == nodes.NOT_READY
    say(nenv, {"version": V + 1, "ready": True})
    assert nodes.readiness(info(nenv), t) == nodes.OLDER_PROTOCOL
    for bad in ({"version": "1", "ready": True}, {"version": V, "ready": 1}, {"version": V, "ready": True, "x": 1},
                {"version": V, "ready": True, "reason": "supervision_not_working"}, ["ready"], True):
        say(nenv, ready())
        say(nenv, bad)
        assert "run_attempts" not in info(nenv), bad      # (malformed: no capability, never a refusal)


def test_c3_2c_c_2_readiness_is_stale_past_the_nodes_liveness_rule(nenv):
    say(nenv, ready())
    nenv.clock.advance(nodes.NODE_STALE_SECONDS)
    assert nodes.readiness(info(nenv), nenv.board.now()) is None
    assert nodes.node_for(nenv.board, PROJECT, "grok", None, nenv.config.nodes, ready=True) == "laptop"
    nenv.clock.advance(1)
    assert nodes.readiness(info(nenv), nenv.board.now()) == nodes.STALE
    assert nodes.node_for(nenv.board, PROJECT, "grok", None, nenv.config.nodes, ready=True) is None
    # (the stored time is the hello's, not the record's: another field rewritten later does not freshen it)
    with db.write_tx(nenv.board.conn) as c:
        nodes._put(c, nodes.NODE_PREFIX + "laptop", info(nenv) | {"last_seen": nenv.board.now()}, "x",
                   nenv.board.now())
    assert nodes.readiness(info(nenv), nenv.board.now()) == nodes.STALE


def test_c3_2c_c_2_the_api_takes_the_capability_and_the_fetchs_protocol(hub):
    got = hub.http.post("/api/nodes/hello", json={"projects": [PROJECT], "runners": ["grok"],
                                                  "run_attempts": ready()})
    assert got.status_code == 200 and got.json()["run_attempts"]["ready"] is True
    from test_c3_2c_b_3_hub import assign
    assign(hub, "r1")
    assign(hub, "r0", attempt=None)
    plain = hub.http.get("/api/nodes/assignments").json()["runs"]
    stated = hub.http.get("/api/nodes/assignments", params={"run_attempts": V}).json()["runs"]
    other = hub.http.get("/api/nodes/assignments", params={"run_attempts": V + 1}).json()["runs"]
    assert [r["run_id"] for r in plain] == ["r0"] and [r["run_id"] for r in other] == ["r0"]
    assert sorted(r["run_id"] for r in stated) == ["r0", "r1"]
    assert [r["supervised"] for r in stated if r["run_id"] == "r1"] == [{"attempt": "a" * 32}]
    assert hub.http.get("/api/nodes/assignments", params={"run_attempts": "x"}).status_code == 422


# ---------------------------------------------------------------- 3. stale, revoked, an old client polling


def published(nenv) -> tuple[str, str, dict]:
    nenv.node.log_dir.mkdir(parents=True, exist_ok=True)    # (its state root exists, as `take` makes it in production)
    say(nenv, ready())
    nenv.d.supervised_runs = True
    post_ = queued_post(nenv)
    nenv.d.tick()
    rid = f"s{post_['seq']}-grok"
    r = nodes.run(nenv.board, rid)
    assert r is not None and r["supervised"] is True
    return rid, r["attempt"], post_


def test_c3_2c_c_2_an_old_process_polling_under_a_formerly_ready_identity_never_gets_marked_work(nenv):
    """The new process says ready (fresh); the OLD process (main's node: key off here, no protocol on its fetch) polls
    under the same token: the run is not listed to it, never handed to it unmarked, nothing starts; the run stays
    assigned, visible, and the new process's fetch lists it marked."""
    rid, a, _ = published(nenv)
    old = nenv.node
    old.last_hello = float("inf")       # (only the fetch: its hello would revoke, as below)
    old.tick()
    old.tick()
    assert nenv.node_spawner.calls == [] and rid not in old.running
    assert rid not in [r["run_id"] for r in old._call("GET", "/api/nodes/assignments")["runs"]], "not even listed"
    assert nodes.run(nenv.board, rid)["state"] == "assigned"
    assert [r["supervised"] for r in listed(nenv) if r["run_id"] == rid] == [{"attempt": a}]
    [view] = [r for r in runs(nenv) if r["run_id"] == rid]
    assert view["supervised_attempt"]["attempt"] == a and view["supervised_attempt"]["node_readiness"] is None


def test_c3_2c_c_2_revoked_readiness_a_key_turned_off_stops_new_routing_and_the_run_waits(nenv):
    """Ready, then the node's key turned off and the node restarted (its hello omits the capability): no new run is
    routed to it; the next one waits, pending, with the reason shown; once ready again it is published marked."""
    rid, a, _ = published(nenv)
    nodes.report(nenv.board, nenv.p["laptop"], rid, "ended", exit_code=0, attempt=a, disposition="released", go=True,
                 released_by="proof")
    nenv.d.tick()       # (settled: one run per agent, so the next can be launched)
    say(nenv, None)
    post2 = human_post(nenv, ["grok"])
    for _ in range(3):
        nenv.clock.advance(5 * 60)
        say(nenv, None)
        nenv.d.tick()
    rid2 = f"s{post2['seq']}-grok"
    assert nodes.run(nenv.board, rid2) is None and request_state(nenv, post2) == "queued"
    # (the first run's request was requeued at its end and waits too: each said)
    [w] = [x for x in dispatch.waiting_runs(nenv.board, nenv.p["human"]) if x["post_id"] == post2["id"]]
    assert w["nodes"] == {"laptop": nodes.NOT_ADVERTISED}
    assert not [r for r in runs(nenv) if r["run_id"] != rid], "nothing published while it is not ready"
    say(nenv, ready())
    nenv.d.tick()
    [new] = [r for r in runs(nenv) if r["run_id"] != rid]      # (the oldest waiting trigger first, one per agent)
    assert new["supervised"] is True and nodes.run(nenv.board, new["run_id"])["supervised"] is True


@pytest.mark.parametrize("why", ["not-advertised", "stale", "supervision_not_working", "outbox_unreadable"])
def test_c3_2c_c_2_with_no_ready_node_the_run_gets_no_assignment_and_the_status_says_why(nenv, why, capsys,
                                                                                          monkeypatch):
    """The key on, the one node it could go to not ready: NO assignment (no unmarked remote run, no failure, no other
    route); the trigger waits, and `board dispatch list` says, for that node, the typed reason."""
    nenv.d.supervised_runs = True
    say(nenv, None if why == "not-advertised" else ready() if why == "stale"
        else {"version": V, "ready": False, "reason": why})
    if why == "stale":
        nenv.clock.advance(nodes.NODE_STALE_SECONDS + 1)
        nenv.board.conn.execute("UPDATE board_state SET value = json_set(value, '$.last_seen', ?) WHERE key = ?",
                                (nenv.board.now(), nodes.NODE_PREFIX + "laptop"))
    post_ = queued_post(nenv)
    # (the wait comes FIRST: before routing by access and the preflight, neither is asked for a run that waits; the
    # later rechecks of the bot's finding on 312e9dc reach the same wait only after them)
    asked = []
    for name in ("_route_by_access", "_preflight"):
        real = getattr(nenv.d, name)
        monkeypatch.setattr(nenv.d, name, lambda *a, _n=name, _r=real, **k: (asked.append(_n), _r(*a, **k))[1])
    for _ in range(3):
        nenv.d.tick()
    assert asked == [], asked
    want = {"not-advertised": nodes.NOT_ADVERTISED, "stale": nodes.STALE}.get(why, why)
    assert nodes.run(nenv.board, f"s{post_['seq']}-grok") is None and runs(nenv) == []
    assert request_state(nenv, post_) == "queued" and nenv.spawner.calls == []
    assert dispatch.waiting_runs(nenv.board, nenv.p["human"])[0]["nodes"] == {"laptop": want}
    from agent_comms import cli
    from test_c3_2c_c_release import _cli
    _cli(nenv, monkeypatch, nenv.tokens["human"])
    cli.main(["dispatch", "list"])
    assert f"node laptop {want}" in capsys.readouterr().out


def test_c3_2c_c_2_browser_aware_routing_counts_only_a_ready_node(nenv):
    """A headless-browser-capable node that is not ready is no candidate; another ready one without a browser is not
    taken in its place for browser work (`_ready_wait` waits for the capable one)."""
    nodes.hello(nenv.board, nenv.p["laptop"], [PROJECT], ["grok"], 1, headless_browser=["grok"])
    args = (nenv.board, PROJECT, "grok", None, nenv.config.nodes)
    assert nodes.node_for(*args, headless_browser=True) == "laptop"
    assert nodes.node_for(*args, headless_browser=True, ready=True) is None
    assert nodes.unready(*args, headless_browser=True) == {"laptop": nodes.NOT_ADVERTISED}
    nodes.hello(nenv.board, nenv.p["laptop"], [PROJECT], ["grok"], 1, headless_browser=["grok"],
                run_attempts=ready())
    assert nodes.node_for(*args, headless_browser=True, ready=True) == "laptop"
    assert nodes.unready(*args, headless_browser=True) == {}


def test_c3_2c_c_2_board_dispatch_list_shows_a_canary_nodes_readiness_before_the_dispatchers_key(nenv, monkeypatch,
                                                                                               capsys):
    """The rollout's check: with the dispatcher's key still off, `board dispatch list` says each node whose key is on,
    ready or why not; a node with its key off adds nothing (the output as before)."""
    import json as _json
    from agent_comms import cli
    from test_c3_2c_c_release import _cli
    _cli(nenv, monkeypatch, nenv.tokens["human"])
    say(nenv, None)
    cli.main(["--json", "dispatch", "list"])
    assert "supervised_run_readiness" not in _json.loads(capsys.readouterr().out)
    cli.main(["dispatch", "list"])
    assert "supervised runs" not in capsys.readouterr().out
    say(nenv, ready())
    cli.main(["dispatch", "list"])
    assert "node laptop: supervised runs ready" in capsys.readouterr().out
    say(nenv, {"version": V, "ready": False, "reason": "outbox_unreadable"})
    cli.main(["--json", "dispatch", "list"])
    assert _json.loads(capsys.readouterr().out)["supervised_run_readiness"] == {"laptop": "outbox_unreadable"}


# ---------------------------------------------------------------- Part 3: the publication gate, the race both ways


def test_c3_2c_c_2_assign_rechecks_readiness_inside_its_transaction(hub):
    from test_c3_2c_b_3_hub import assign
    run = {"run_id": "r1", "agent": "grok", "runtime": None, "thread_id": 1, "project": PROJECT, "prompt": "p",
           "timeout_seconds": 60, "kill_grace_seconds": 1, "headless_browser": None}
    say(hub, None)
    with pytest.raises(nodes.NotReady):
        nodes.assign(hub.board, "laptop", run | {"supervised": True, "attempt": "a" * 32})
    assert nodes.run(hub.board, "r1") is None
    nodes.assign(hub.board, "laptop", run)          # (an ordinary assignment: main's, readiness never asked)
    assert nodes.run(hub.board, "r1")["state"] == "assigned"
    assign(hub, "r2")                               # (ready: published)
    assert nodes.run(hub.board, "r2")["supervised"] is True


@pytest.mark.parametrize("lost", ["key-off-hello", "not-ready-hello"])
def test_c3_2c_c_2_bot_312e9dc_readiness_lost_before_the_reservation_keeps_the_trigger(nenv, monkeypatch, lost):
    """(The Codex review bot's finding on 312e9dc) `_ready_wait` and the preflight passed; the only node's hello then
    states no readiness (its key off, or not ready) just before the launch reservation. The run is never taken for a
    local one (this machine has no run directory for it): nothing is reserved or charged, no run record, the request
    stays queued, the trigger stays pending with the typed reason; ready again, it is published once, marked."""
    say(nenv, ready())
    nenv.d.supervised_runs = True
    real = nenv.board.reserve_dispatch_launch
    lose = {"key-off-hello": None, "not-ready-hello": ready(ready=False, reason="journal_not_whole")}[lost]

    def racing(*a, **k):
        racing.calls += 1
        if racing.calls == 1:
            say(nenv, lose)
        return real(*a, **k)
    racing.calls = 0
    monkeypatch.setattr(nenv.board, "reserve_dispatch_launch", racing)
    post_ = queued_post(nenv)
    left = nenv.board.active_dispatch_rules(nenv.p["human"])[0]["launches_left"]
    nenv.d.tick()
    assert runs(nenv) == [] and nenv.node_spawner.calls == []
    assert request_state(nenv, post_) == "queued" and [i["post_id"] for i in pending(nenv)] == [post_["id"]]
    assert nenv.board.active_dispatch_rules(nenv.p["human"])[0]["launches_left"] == left, "nothing charged"
    nenv.d.tick()
    [w] = dispatch.waiting_runs(nenv.board, nenv.p["human"])
    assert w["post_id"] == post_["id"] and w["nodes"]["laptop"] == (nodes.NOT_ADVERTISED if lost == "key-off-hello"
                                                                    else "journal_not_whole")
    say(nenv, ready())
    nenv.clock.advance(1)
    for _ in range(2):
        nenv.d.tick()
    [r] = runs(nenv)
    assert r.get("supervised") is True and nodes.run(nenv.board, r["run_id"])["supervised"] is True
    assert request_state(nenv, post_) == "queued" and pending(nenv) == []


def test_c3_2c_c_2_bot_312e9dc_readiness_lost_before_the_preflight_never_fails_the_run(nenv, monkeypatch):
    """(The bot's finding on 312e9dc, the same hole one step earlier) The node loses readiness between `_ready_wait`
    and the preflight, whose node lookup then finds no ready node and this machine no run directory: not a preflight
    failure. No record, the request queued, the trigger pending with its reason; ready again, published once."""
    say(nenv, ready())
    nenv.d.supervised_runs = True
    real = nenv.d._preflight

    def racing(*a, **k):
        if not racing.done:
            racing.done = True
            say(nenv, None)
        return real(*a, **k)
    racing.done = False
    monkeypatch.setattr(nenv.d, "_preflight", racing)
    post_ = queued_post(nenv)
    nenv.d.tick()
    assert runs(nenv) == [] and request_state(nenv, post_) == "queued"
    assert [i["post_id"] for i in pending(nenv)] == [post_["id"]]
    assert pending(nenv)[0]["ready_wait"] == {"laptop": nodes.NOT_ADVERTISED}
    say(nenv, ready())
    nenv.clock.advance(1)
    nenv.d.tick()
    [r] = runs(nenv)
    assert r.get("supervised") is True and request_state(nenv, post_) == "queued" and pending(nenv) == []


def test_c3_2c_c_2_bot_312e9dc_readiness_lost_before_routing_by_access_never_reroutes(nenv, tmp_path, monkeypatch):
    """(The bot's finding on 312e9dc, routing by access) grok's sign-in is held on the laptop, codex holds it on the
    hub. The laptop loses readiness after `_ready_wait`: the request is not handed to codex (no successor, no `routed`
    record); it waits for the laptop, and is published there once, marked, when it is ready again."""
    from test_access_routing import SIGNED_IN, hub_checkout, laptop, signed_in_request
    from agent_comms import access
    hub_checkout(nenv, tmp_path)
    laptop(nenv, runner="grok")
    nenv.d.config.runner_access = {"codex": [access.browser("https://tenant.example:443")]}

    def hello(cap):
        return nodes.hello(nenv.board, nenv.p["laptop"], [PROJECT], ["grok"], 2, access={"grok": SIGNED_IN},
                           run_attempts=cap)
    hello(ready())
    nenv.d.supervised_runs = True
    allow(nenv, agents=["codex", "grok"])
    # (C3-2c-d: the step just before routing by access is now the pass's decision; it was `_browser_node_busy`, which
    # a key-on pass no longer asks: its answer is the decision's)
    real = nenv.d._decide

    def racing(*a, **k):
        out = real(*a, **k)
        if not racing.done:
            racing.done = True
            hello(None)
        return out
    racing.done = False
    monkeypatch.setattr(nenv.d, "_decide", racing)
    post_ = signed_in_request(nenv, "grok")
    nenv.d.tick()
    assert [r for r in runs(nenv) if r["status"] == "routed"] == [] and runs(nenv) == []
    assert request_state(nenv, post_) == "queued" and [i["post_id"] for i in pending(nenv)] == [post_["id"]]
    hello(ready())
    nenv.clock.advance(1)
    nenv.d.tick()
    [r] = runs(nenv)
    assert r["agent"] == "grok" and r["node"] == "laptop" and r.get("supervised") is True and pending(nenv) == []


def _reconcile_6d51950(self):
    """`Dispatcher._reconcile_ended_requests` as at 6d51950 (the deployed build: `git show 6d51950:agent_comms/
    dispatch.py`), verbatim but for the module names, run against this build's dispatcher."""
    from agent_comms import requeue
    for (value,) in self.board.conn.execute("SELECT value FROM board_state WHERE key LIKE 'dispatch.run.%'").fetchall():
        record = json.loads(value)
        if record.get("status") in dispatch.ACTIVE:
            continue
        stopped = requeue.requeue_stop(record)
        for post_id in record.get("request_ids", []):
            if stopped and requeue.decided(record, post_id):
                continue    # settled when the run ended; never rewrite an old run record on every tick
            self._request_failure(post_id, record["agent"],
                "Runner ended without explicit request completion: " + record.get("status", "unknown"),
                record["run_id"], stopped=stopped)


def _reconcile_1ec7bff(self):
    """The same as at 1ec7bff (part 1's head, the floor's side of this PR): 6d51950's plus the supervised skips."""
    from agent_comms import requeue
    for (value,) in self.board.conn.execute("SELECT value FROM board_state WHERE key LIKE 'dispatch.run.%'").fetchall():
        record = json.loads(value)
        if record.get("status") in dispatch.ACTIVE or self._unreleased(record):
            continue
        stopped = requeue.requeue_stop(record)
        for post_id in record.get("request_ids", []):
            if stopped and requeue.decided(record, post_id):
                continue    # settled when the run ended; never rewrite an old run record on every tick
            self._request_failure(post_id, record["agent"],
                "Runner ended without explicit request completion: " + record.get("status", "unknown"),
                record["run_id"], stopped=stopped)
        if run_attempts.supervised(record) and record.get("requests_settled") != record.get("attempt"):
            self._requests_settled(record["run_id"])    # (C3-2c-c part 1: the recovery marks it too)


@pytest.mark.parametrize("older", [_reconcile_6d51950, _reconcile_1ec7bff], ids=["6d51950", "1ec7bff"])
def test_c3_2c_c_2_an_unpublished_record_gives_an_older_dispatcher_nothing_to_settle(nenv, monkeypatch, older):
    """(The independent review of 312e9dc, blocker 1) The race leaves an `unpublished` record and the request queued;
    rollback step 5 turns the dispatcher's key off; the request is published as an ordinary run, which runs; both drain
    checks may say "yes" and the dispatcher is downgraded. The OLDER reconciliation then finds nothing to settle on the
    `unpublished` record: the request stays queued for the run working on it, never blocked under it."""
    from agent_comms import drain
    say(nenv, ready())
    nenv.d.supervised_runs = True
    real = nodes.assign

    def racing(board, node, run, also=None, **kw):     # (C3-2c-d: `check` passed through)
        say(nenv, None)
        return real(board, node, run, also=also, **kw)
    monkeypatch.setattr(nodes, "assign", racing)
    post_ = queued_post(nenv)
    nenv.d.tick()
    monkeypatch.setattr(nodes, "assign", real)
    first = f"s{post_['seq']}-grok"
    d = nenv.d._get(nenv.d.RUN_PREFIX + first)
    assert d["status"] == "unpublished" and d["unpublished_request_ids"] == [post_["id"]], d
    nenv.d.supervised_runs = False      # (rollback step 5: the dispatcher's key off)
    nenv.clock.advance(1)
    nenv.d.tick()
    [later] = [r for r in runs(nenv) if r["run_id"] != first]
    nenv.node.tick()
    assert nodes.run(nenv.board, later["run_id"])["state"] == "running" and request_state(nenv, post_) == "queued"
    assert drain.hub(nenv.settings.db_path)["drained"] == "yes"
    older(nenv.d)
    nenv.d._reconcile_ended_requests()
    assert request_state(nenv, post_) == "queued", "never blocked under the run working on it"


@pytest.mark.parametrize("way", ["unready-at-commit", "ready-at-commit"])
def test_c3_2c_c_2_readiness_changing_between_the_choice_and_the_commit(nenv, monkeypatch, way):
    """The dispatcher chose a ready node; between that and the publication transaction the node's hello changes. Lost:
    nothing is published, the launch is given back, the record says `unpublished`, the request stays queued and the
    trigger waits; ready again, it is published marked on a later pass. Kept: published marked at once."""
    say(nenv, ready())
    nenv.d.supervised_runs = True
    real = nodes.assign

    def racing(board, node, run, also=None, **kw):     # (C3-2c-d: `check` passed through)
        if way == "unready-at-commit":
            say(nenv, None)
        return real(board, node, run, also=also, **kw)
    monkeypatch.setattr(nodes, "assign", racing)
    post_ = queued_post(nenv)
    nenv.d.tick()
    rid = f"s{post_['seq']}-grok"
    if way == "ready-at-commit":
        assert nodes.run(nenv.board, rid)["supervised"] is True
        return
    assert nodes.run(nenv.board, rid) is None
    d = nenv.d._get(nenv.d.RUN_PREFIX + rid)
    assert d["status"] == "unpublished" and not {"supervised", "attempt"} & set(d)
    assert request_state(nenv, post_) == "queued" and [i["post_id"] for i in pending(nenv)] == [post_["id"]]
    monkeypatch.setattr(nodes, "assign", real)
    nenv.d.tick()
    assert nodes.run(nenv.board, rid) is None, "(it waits: no ready node)"
    say(nenv, ready())
    nenv.clock.advance(1)
    nenv.d.tick()
    [r] = [r for r in runs(nenv) if r.get("supervised") is True]
    assert nodes.run(nenv.board, r["run_id"])["supervised"] is True and request_state(nenv, post_) == "queued"


# ---------------------------------------------------------------- 4. the typed refusal before GO; the unreadable hold


def refuse(env, rid, attempt, why=node_runs.REFUSED_KEY_OFF):
    return nodes.report(env.board, env.p["laptop"], rid, "ended", attempt=attempt, disposition="released",
                        go=False, released_by=None, error="refused before start", reason=why)


def test_c3_2c_c_2_a_typed_refusal_fails_once_settles_once_and_cannot_spin(nenv):
    """Its node refused the marked run before GO (typed): the hub keeps the reason on the release; the dispatcher
    settles it ONCE as a failed start (the request blocked with the reason, never requeued, as requeue.py's rule for a
    start that failed); its node's hello not ready, nothing is routed there again: no relaunch, no loop."""
    rid, a, post_ = published(nenv)
    say(nenv, None)     # (its key is off: that is why it refused)
    r = refuse(nenv, rid, a)
    assert r["disposition"] == {"state": "released", "reason": node_runs.REFUSED_KEY_OFF, "exit_code": None,
                                "go": False, "by": None}
    for _ in range(4):
        nenv.d.tick()
        nenv.clock.advance(60)
    d = nenv.d._get(nenv.d.RUN_PREFIX + rid)
    assert d["status"] == "exited" and d["refused_before_go"] == node_runs.REFUSED_KEY_OFF
    assert d["requests_settled"] == a and d["released_attempt"] == a
    assert request_state(nenv, post_) == "blocked"
    [req] = nenv.board.get_post(nenv.p["human"], post_["id"])["requests"]
    assert "its node refused it before start" in (req.get("reason") or "")
    assert [x["run_id"] for x in runs(nenv)] == [rid] and pending(nenv) == [], "one run, nothing relaunched"
    refuse(nenv, rid, a)        # (its node says it again: answered with the committed record, nothing settled again)
    nenv.d.tick()
    assert [x["run_id"] for x in runs(nenv)] == [rid]


def test_c3_2c_c_2_a_typed_refusal_found_by_the_next_dispatcher_is_a_failed_start_too(nenv):
    """Refused while no dispatcher watched: the next one settles the orphan from the release, keeps the typed reason
    on its record, and its reconciliation blocks the request (never requeues it)."""
    from test_dispatch import new_dispatcher
    rid, a, post_ = published(nenv)
    nenv.d.running.pop(rid)
    nenv.d.release_loop()
    say(nenv, None)
    refuse(nenv, rid, a, node_runs.REFUSED_SUPERVISION)
    d2 = new_dispatcher(nenv)
    rec = d2._get(d2.RUN_PREFIX + rid)
    assert rec["status"] == "gone" and rec["refused_before_go"] == node_runs.REFUSED_SUPERVISION
    d2.tick()
    assert request_state(nenv, post_) == "blocked"


def test_c3_2c_c_2_every_node_choice_the_dispatcher_makes_asks_readiness():
    """Every `nodes.node_for` call in the dispatcher passes `ready` (the key, or True where it asks for a ready node
    on purpose): ordinary, headless-browser and signed-in routing alike."""
    import ast
    tree = ast.parse(inspect.getsource(dispatch))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and ast.unparse(n.func) == "nodes.node_for"]
    assert len(calls) >= 6 and all(any(k.arg == "ready" for k in n.keywords) for n in calls), \
        [n.lineno for n in calls if not any(k.arg == "ready" for k in n.keywords)]


def test_c3_2c_c_2_among_several_nodes_only_a_ready_one_is_chosen(nenv):
    """Two nodes that could take the run: the one seen last is not ready, the other is. With the key on the ready one
    gets it, marked; with the key off (main's choice) the one seen last would have."""
    from agent_comms.config import create_agent
    token = create_agent(nenv.settings.agents_path, "other", "node")
    nenv.p["other"] = nenv.board.authenticate(token)
    nenv.config.nodes["other"] = dict(nenv.config.nodes["laptop"])
    say(nenv, ready())
    nenv.clock.advance(1)
    say(nenv, None, node="other")
    args = (nenv.board, PROJECT, "grok", None, nenv.config.nodes)
    assert nodes.node_for(*args) == "other" and nodes.node_for(*args, ready=True) == "laptop"
    nenv.d.supervised_runs = True
    post_ = queued_post(nenv)
    nenv.d.tick()
    r = nodes.run(nenv.board, f"s{post_['seq']}-grok")
    assert r["node"] == "laptop" and r["supervised"] is True


def test_c3_2c_c_2_a_no_go_without_a_typed_reason_is_settled_as_before(nenv):
    """The control: a no-GO release with no typed reason (stopped before start) is requeued as an ended run, as
    before this PR; only a typed refusal is a failed start."""
    rid, a, post_ = published(nenv)
    nodes.report(nenv.board, nenv.p["laptop"], rid, "ended", attempt=a, disposition="released", go=False,
                 released_by=None)
    nenv.d.tick()
    d = nenv.d._get(nenv.d.RUN_PREFIX + rid)
    assert d["status"] == "exited" and "refused_before_go" not in d
    assert request_state(nenv, post_) == "queued", "requeued (requeue.py's rule for an ended run)"


def test_c3_2c_c_2_an_untyped_reason_on_a_release_is_not_kept(hub):
    from test_c3_2c_b_3_hub import assign
    assign(hub, "r1")
    r = nodes.report(hub.board, hub.p["laptop"], "r1", "ended", attempt="a" * 32, disposition="released", go=False,
                     reason="anything else")
    assert r["disposition"]["reason"] is None and run_attempts.refused_before_go(r) is None


def outbox_dir(w_or_dir) -> str:
    return os.path.join(str(w_or_dir), "run-outbox")


def key_off_owning(worlds, tmp_path, name="node") -> World:
    """A node whose key is OFF and that owns run state (a run outbox left by an earlier process): its run
    supervision is built (recovery), it admits nothing new."""
    os.makedirs(outbox_dir(tmp_path / name / "node-logs"), mode=0o700)
    w = worlds(sup=False, name=name)
    assert w.node.run_sup is not None and w.node.run_admit is False
    return w


def test_c3_2c_c_2_a_node_with_its_key_off_refuses_a_marked_assignment_before_go_typed(worlds, tmp_path):
    w = key_off_owning(worlds, tmp_path)
    a = w.hub.assign("r1", "exit 0", supervised=True)
    w.tick_until(lambda: any(r == "r1" for r, _ in w.hub.reports))
    [(_, body)] = [(r, b) for r, b in w.hub.reports if r == "r1"]
    assert body == {"state": "ended", "attempt": a, "disposition": "released", "exit_code": None, "go": False,
                    "released_by": None, "reason": node_runs.REFUSED_KEY_OFF,
                    "error": "refused before start: this node does not admit supervised runs ([dispatch.runs] "
                             "supervisor is off)"}
    assert w.seen == [] and w.node.running == {} and not os.path.exists(w.log_dir / "r1.log"), "nothing launched"


def test_c3_2c_c_2_a_node_whose_supervision_does_not_work_refuses_typed(worlds, tmp_path):
    w = worlds(seam_kw={"refusal": "no supervisor on this machine"})
    a = w.hub.assign("r1", "exit 0")
    w.tick_until(lambda: any(r == "r1" for r, _ in w.hub.reports))
    [body] = [b for r, b in w.hub.reports if r == "r1"]
    assert body["reason"] == node_runs.REFUSED_SUPERVISION and body["go"] is False and body["attempt"] == a
    assert body["error"] == "refused before start: supervision does not work on this node", "(before any launch step)"
    assert w.seen == []
    assert node_runs.readiness(w.node) == {"version": V, "ready": False, "reason": node_runs.NOT_READY_SUPERVISION}


@pytest.mark.parametrize("state", ["outbox-unreadable", "journal-not-whole"])
def test_c3_2c_c_2_an_unreadable_journal_or_outbox_holds_the_attempt_never_refused(worlds, tmp_path, state):
    """A node that cannot prove "no GO" (its outbox unreadable, or its journal not restored whole) never refuses and
    never reports the marked assignment: it stays assigned on the hub, and the node's hello says it is not ready."""
    w = key_off_owning(worlds, tmp_path)
    if state == "outbox-unreadable":
        os.chmod(outbox_dir(w.log_dir), 0o000)
    else:
        w.node.journal_whole = False
    try:
        w.hub.assign("r1", "exit 0", supervised=True)
        for _ in range(5):
            w.node.tick()
        assert w.hub.tried == [] and w.seen == [] and w.node.running == {}
        w.node.run_admit = True
        why = node_runs.readiness(w.node)
        assert why["ready"] is False and why["reason"] == (node_runs.NOT_READY_OUTBOX if state == "outbox-unreadable"
                                                           else node_runs.NOT_READY_JOURNAL)
    finally:
        os.chmod(outbox_dir(w.log_dir), 0o700)


def test_c3_2c_c_2_the_hub_and_the_node_name_the_same_typed_refusals():
    assert run_attempts.REFUSALS == node_runs.REFUSALS
    assert set(nodes.NODE_REASONS) == {node_runs.NOT_READY_SUPERVISION, node_runs.NOT_READY_JOURNAL,
                                       node_runs.NOT_READY_OUTBOX}
    assert nodes.RUN_ATTEMPTS_VERSION == node_runs.RUN_ATTEMPTS_VERSION
    assert set(dispatch.REFUSED_TEXT) == set(run_attempts.REFUSALS)


# ---------------------------------------------------------------- 6. restart and replay, the key turned off after admission


@pytest.mark.skipif(sys.platform != "darwin", reason="the shim is macOS-only")
def test_c3_2c_c_2_e2e_a_node_restarted_with_its_key_off_finishes_what_it_admitted_and_admits_nothing(e2e):
    """Through the key (real hub, supervisor, stand-in): an attempt admitted with the node's key on; the node dies and
    is restarted with its key OFF. It still restores the attempt (never starts it again), reports it, proves it,
    releases it through its outbox, and the dispatcher settles it once; its hello now states no readiness, so the
    hub routes nothing new to it (the next run waits), and its fetch still states the protocol (it owns run state)."""
    w = e2e("placeholder")
    hold = w.tmp / "go-on"
    w.words = f"out up hold {hold}"
    w.node = w.make_node()
    rid, a, post_ = w.publish()
    assert w.tick_until(lambda: w.hub_run(rid)["state"] == "running")
    sr = w.node.running[rid].sup
    w.node.run_owner.end(5)                     # (the node dies; its supervisor and CLI go on)
    w.supervised = False                        # (its key turned off)
    w.node = w.make_node()
    assert w.node.run_admit is False and w.node.run_sup is not None and w.node.outbox is not None
    w.node.last_hello = float("-inf")
    for _ in range(3):
        w.node.tick()
    assert "run_attempts" not in nodes._get(w.env.board.conn, nodes.NODE_PREFIX + "laptop")
    assert w.hub_run(rid)["disposition"]["state"] == "stopping" and len(w.seen) == 1
    hold.write_text("")
    sr.launch.handle.close_commands()
    assert w.tick_until(lambda: w.released(rid))
    w.env.d.tick()
    assert w.drec(rid)["status"] == "exited" and rid not in w.env.d.running
    assert w.tick_until(lambda: w.node.outbox.load() == ([], []))
    post2 = human_post(w.env, ["grok"])
    w.env.clock.advance(5 * 60)
    w.node.last_hello = float("-inf")
    w.node.tick()
    w.env.d.tick()
    assert nodes.run(w.env.board, f"s{post2['seq']}-grok") is None
    assert [x["nodes"] for x in dispatch.waiting_runs(w.env.board, w.env.p["human"])
            if x["post_id"] == post2["id"]] == [{"laptop": nodes.NOT_ADVERTISED}]


# ---------------------------------------------------------------- 2. mixed versions


class MainHub:
    """A hub as main answers: its hello model forbids fields it does not know (422), it ignores a query parameter
    it does not declare."""

    def __init__(self, client):
        self.client, self.hellos = client, []

    def request(self, method, path, json=None, params=None, **kw):
        if path == "/api/nodes/hello":
            self.hellos.append(dict(json))
            if "run_attempts" in json:
                import httpx
                return httpx.Response(422, json={"detail": "extra"}, request=httpx.Request(method, "http://h" + path))
        return self.client.request(method, path, json=json, **kw)


def test_c3_2c_c_2_this_node_with_its_key_on_and_a_hub_that_answers_as_mains(nenv, tmp_path):
    """The node (key on) and a hub as main's: the capability is refused once (422), the hello goes again without it and
    it is not sent again; the hub never marks, so an ordinary assignment runs main's path; the node is never ready
    there (nothing routes supervised work to it)."""
    config = DispatchConfig.from_dict({"runners": {"grok": ["grok-fake", "--prompt", "{prompt}"]},
                                       "worktrees": {PROJECT: nenv.node_dir}, "max_concurrent": 1,
                                       "runs": {"supervisor": True}})
    from test_nodes import Clock, fake_os
    main = MainHub(nenv.node.client)
    node = Node(main, config, tmp_path / "keyed-logs", spawner=nenv.node_spawner, clock=Clock(nenv),
                **fake_os(nenv.node_procs))
    assert node.run_admit is True and node.run_sup is not None
    node.hello()
    node.last_hello = float("-inf")
    node.hello()
    assert "run_attempts" in main.hellos[0] and "run_attempts" not in main.hellos[1]
    assert "run_attempts" not in main.hellos[2] and len(main.hellos) == 3 and node._run_attempts_refused
    assert "run_attempts" not in info(nenv)
    post_ = queued_post(nenv)
    nenv.d.tick()
    node.tick()
    assert nenv.node_spawner.calls and nodes.run(nenv.board, f"s{post_['seq']}-grok")["state"] == "running"


def test_c3_2c_c_2_this_hub_with_a_node_that_speaks_as_mains(nenv):
    """This hub (key on) and a node that speaks as main's (no capability, no protocol): it is never ready, nothing is
    published to it, and its fetch lists nothing marked; the run waits, said."""
    nenv.d.supervised_runs = True
    nenv.node.hello()
    post_ = queued_post(nenv)
    for _ in range(2):
        nenv.d.tick()
        nenv.node.tick()
    assert nodes.run(nenv.board, f"s{post_['seq']}-grok") is None and nenv.node_spawner.calls == []
    assert dispatch.waiting_runs(nenv.board, nenv.p["human"])[0]["nodes"] == {"laptop": nodes.NOT_ADVERTISED}


# ---------------------------------------------------------------- Sol's review of fb13118


def no_echo(w, after: int = 0) -> list:
    """The fake hub as the BASE build (666d960) answers: it lists a mark whatever the fetch stated, and never affirms
    the protocol; `after`: only from that many listings on (the earlier ones affirm it)."""
    real, seen = w.hub.request, []

    def request(method, path, json=None, **kw):
        out = real(method, path, json=json, **kw)
        if path == "/api/nodes/assignments":
            seen.append(1)
            if len(seen) > after:
                out.body.pop("run_attempts", None)
        return out
    w.hub.request = request
    w.hub.word_back = lambda: setattr(w.hub, "request", real)
    return seen


def test_c3_2c_c_2_sol_fb13118_2_a_hub_that_lists_a_mark_without_affirming_the_protocol_starts_nothing(worlds, caplog):
    """(Finding 2) A hub rolled back to the base build lists the exact marked row and ignores `?run_attempts=`: the
    node (key on) starts nothing, launches nothing, sends nothing, said once; with the hub's word back, it runs."""
    import logging
    caplog.set_level(logging.WARNING, logger="agent_comms")
    w = worlds()
    no_echo(w)
    w.hub.assign("r1", "out x exit 0")
    for _ in range(4):
        w.node.tick()
    assert w.seen == [] and w.hub.tried == [] and w.node.running == {}
    assert sum("did not affirm the run-attempt protocol" in r.getMessage() for r in caplog.records) == 1


def test_c3_2c_c_2_sol_fb13118_2_the_go_read_needs_the_hubs_affirmative_word(worlds):
    """(Finding 2) The pass's listing affirms the protocol, the GO read's does not (the hub rolled back in between):
    no GO, no CLI; uncertain (released unreported, started again), and with the word back it completes once."""
    w = worlds()
    no_echo(w, after=1)
    w.hub.assign("r1", "out ran exit 0")
    w.node.tick()
    assert len(w.seen) == 1 and w.seen[0].outcome == "withdrawn"
    assert not any(b["state"] == "running" for _r, b in w.hub.tried), "no GO"
    w.hub.word_back()
    assert w.tick_until(lambda: w.hub.ended("r1"))
    assert [b["state"] for r, b in w.hub.reports if r == "r1"] == ["running", "ended"]


@pytest.mark.parametrize("stopped", [False, True], ids=["assigned", "stop-requested"])
def test_c3_2c_c_2_n_a_node_with_no_run_supervision_holds_a_marked_attempt_visibly(nenv, caplog, stopped):
    """(The structure ruling, N) A node with NO run supervision (its key off, no run state) claims nothing about a marked
    attempt from the absence of state, even with its hub's word: the assignment, or a stop of it, is HELD. No spawn, no
    report of any kind (no typed refusal, no "stopped before start"), nothing requeued, the run still assigned; `board
    dispatch list` shows the typed reason (`not_advertised`), the hub's drain check answers "no"; said once."""
    import logging
    from agent_comms import cli, drain
    caplog.set_level(logging.WARNING, logger="agent_comms")
    rid, a, post_ = published(nenv)
    if stopped:
        nodes.request_stop(nenv.board, rid, "terminate", attempt=a)
    before = request_state(nenv, post_)
    node = nenv.node
    assert node.run_sup is None and node.run_admit is False
    for _ in range(3):
        node.last_hello = float("-inf")
        node.tick()
        nenv.d.tick()
    assert node.hub_marked is True and node.hub_speaks is True, "(with its hub's word)"
    r = nodes.run(nenv.board, rid)
    assert r["state"] == "assigned" and r.get("disposition") is None and r["attempt"] == a
    assert nenv.node_spawner.calls == [] and request_state(nenv, post_) == before
    assert nenv.d._get(nenv.d.RUN_PREFIX + rid)["status"] in dispatch.ACTIVE
    [d] = [x for x in dispatch.list_runs(nenv.board, nenv.p["human"]) if x["run_id"] == rid]
    assert d["supervised_attempt"]["node_readiness"] == nodes.NOT_ADVERTISED
    assert "its node is not ready for supervised runs now: not_advertised" in cli._fmt_run(d)
    assert drain.hub(nenv.settings.db_path)["drained"] == "no"
    assert sum("no run supervision: held" in x.getMessage() for x in caplog.records) == 1


@pytest.mark.parametrize("stopped", [False, True], ids=["assigned", "stop-requested"])
def test_c3_2c_c_2_n_the_key_back_on_the_same_node_takes_the_held_attempt(worlds, stopped):
    """(N, the way out) Held on the node with no run supervision; its key turned on again (the same node, restarted):
    it takes that very attempt the ordinary way, from its journal and outbox: started and ended under supervision, or,
    a stop asked first, released with no GO ("stopped before start")."""
    from test_supervised_runs import WAIT
    w = worlds(sup=False)
    assert w.node.run_sup is None
    a = w.hub.assign("r1", "out ran exit 0", supervised=True, **({"stop": "terminate"} if stopped else {}))
    w.node.hub_marked = True                    # (as its hub's hello answer says: a marked run waits for it)
    for _ in range(3):
        w.node.tick()
    assert w.node.hub_speaks and w.hub.tried == [] and w.seen == [], "held"
    w.config.runs.supervisor = True
    w.node = Node(w.hub, w.config, w.log_dir, signal_group=lambda pid, sig: w.signals.append((pid, sig)),
                  supervised_runs=node_runs.RunSupervision(go_timeout=WAIT, pause=w._pause))
    w.node.last_hello = float("inf")
    assert w.tick_until(lambda: w.hub.ended("r1"))
    bodies = [b for r, b in w.hub.tried if r == "r1"]
    assert all(b.get("attempt") == a for b in bodies), bodies
    if stopped:
        assert w.seen == [] and bodies[-1]["go"] is False and bodies[-1]["error"] == "stopped before start"
        assert "reason" not in bodies[-1]
    else:
        assert len(w.seen) == 1 and [b["state"] for b in bodies] == ["running", "ended"]


def test_c3_2c_c_2_n_a_persons_release_settles_the_held_attempt_once(nenv, monkeypatch):
    """(N, the way out) Held on the node with no run supervision; a person runs `board dispatch release-attempt` (both
    statements, the recent-contact one too: the node is alive): the dispatcher settles the run ONCE; the node starts
    nothing and reports nothing, before or after."""
    rid, a, post_ = published(nenv)
    node = nenv.node
    for _ in range(2):
        node.last_hello = float("-inf")
        node.tick()
    calls, real = [], nenv.d._request_failure
    monkeypatch.setattr(nenv.d, "_request_failure", lambda *x, **k: (calls.append(x), real(*x, **k))[1])
    seen = nodes.release_view(nenv.board, nenv.p["human"], rid, a)["seen"]
    out = nodes.release_attempt(nenv.board, nenv.p["human"], rid, a, seen=seen, reason="the key stays off there",
                                old_node_fenced=True, workload_safe=True, despite_recent_contact=True)
    assert out["outcome"] == "released"
    for _ in range(3):
        nenv.d.tick()
        node.last_hello = float("-inf")
        node.tick()
    d = nenv.d._get(nenv.d.RUN_PREFIX + rid)
    assert d["released_attempt"] == a and d["status"] not in dispatch.ACTIVE and len(calls) == 1
    assert nenv.node_spawner.calls == [] and nodes.run(nenv.board, rid)["disposition"]["by"] == "person"


def test_c3_2c_c_2_sol_fb13118_4_a_run_whose_node_went_silent_waits_and_launches_when_it_is_ready(nenv):
    """(Finding 4) The one node it could go to was ready, then silent past NODE_STALE_SECONDS: the run WAITS (said
    `readiness_stale`), never preflight-failed and dropped; the same pending request is published once it is ready."""
    say(nenv, ready())
    nenv.d.supervised_runs = True
    nenv.clock.advance(nodes.NODE_STALE_SECONDS + 5)
    post_ = queued_post(nenv)
    for _ in range(3):
        nenv.d.tick()
    assert runs(nenv) == [] and request_state(nenv, post_) == "queued"
    [w] = dispatch.waiting_runs(nenv.board, nenv.p["human"])
    assert w["post_id"] == post_["id"] and w["nodes"] == {"laptop": nodes.STALE}
    say(nenv, ready())
    nenv.d.tick()
    r = nodes.run(nenv.board, f"s{post_['seq']}-grok")
    assert r is not None and r["supervised"] is True


def test_c3_2c_c_2_sol_fb13118_5_readiness_expiring_while_the_publication_waits_for_its_lock(hub, monkeypatch):
    """(Finding 5) Ready when `assign` is called; the wait for the write lock crosses the freshness deadline: judged
    at the time inside the transaction, nothing is published."""
    import contextlib
    run = {"run_id": "r1", "agent": "grok", "runtime": None, "thread_id": 1, "project": PROJECT, "prompt": "p",
           "timeout_seconds": 60, "kill_grace_seconds": 1, "headless_browser": None, "supervised": True,
           "attempt": "a" * 32}
    say(hub, ready())
    real = nodes.db.write_tx

    @contextlib.contextmanager
    def slow(conn):
        hub.clock.advance(nodes.NODE_STALE_SECONDS + 1)     # (the lock was held by another writer meanwhile)
        with real(conn) as c:
            yield c
    monkeypatch.setattr(nodes.db, "write_tx", slow)
    with pytest.raises(nodes.NotReady, match="readiness_stale"):
        nodes.assign(hub.board, "laptop", run)
    monkeypatch.setattr(nodes.db, "write_tx", real)
    assert nodes.run(hub.board, "r1") is None


def test_c3_2c_c_2_sol_fb13118_6_an_unreadable_outbox_entry_makes_the_node_not_ready(worlds):
    """(Finding 6) One unreadable entry in the run outbox: the read succeeds (its attempt fenced, the file kept, as
    before), but the node says it is not ready (`outbox_unreadable`) until the file is gone."""
    w = worlds()
    entry = os.path.join(w.node.outbox.directory, "c" * 32 + ".json")
    os.makedirs(w.node.outbox.directory, mode=0o700, exist_ok=True)
    with open(entry, "w") as f:
        f.write("not json")
    try:
        got = node_runs.readiness(w.node)
        assert w.node.outbox_read is True and "c" * 32 in w.node.sup_unreadable_attempts
        assert got == {"version": V, "ready": False, "reason": node_runs.NOT_READY_OUTBOX}
    finally:
        os.unlink(entry)
    assert node_runs.readiness(w.node) == {"version": V, "ready": True}


# ---------------------------------------------------------------- Sol's review of 39ea92c


def _release_at(root, rid: str, attempt: str):
    """A run's release left in a root's run outbox (its launch record already removed): the attempt RAN (go true)."""
    from agent_comms import run_outbox
    from test_c3_2c_b_foundations import ready
    return ready(run_outbox.outbox_for(root), run_id=rid, hub_attempt=attempt)


@pytest.mark.parametrize("where", ["data-directory-then-the-variable", "pointed-root-then-unset"])
def test_c3_2c_c_2_sol_39ea92c_a_move_never_leaves_a_release_behind(tmp_path, where):
    """A change of the state root with ONLY a run's release left at the old one (no journal record): the move is
    refused (admission closed, naming the outbox) and the pointer is not replaced; an empty run outbox is no state."""
    from agent_comms import run_outbox, supervisor_state as ss
    assert ss.OUTBOX_DIR == run_outbox.OUTBOX_DIR
    data, ext = tmp_path / "node-logs", tmp_path / "ext"
    data.mkdir()
    ext.mkdir()
    if where == "data-directory-then-the-variable":
        _release_at(data, "r1", "a" * 32)
        env = {ss.ENV: str(ext)}
    else:
        (data / ss.POINTER_FILE).write_text(json.dumps({"root": str(ext)}))
        _release_at(ext, "r1", "a" * 32)
        env = {}
    before = (data / ss.POINTER_FILE).read_text() if (data / ss.POINTER_FILE).exists() else None
    state, own = ss.take(data, env)
    try:
        assert state.refusal is not None and "run releases are kept at" in state.refusal, state.refusal
        after = (data / ss.POINTER_FILE).read_text() if (data / ss.POINTER_FILE).exists() else None
        assert after == before, "the pointer is not replaced"
    finally:
        for fd in own.fds:
            os.close(fd)
    # (an empty run outbox, left by any node that once ran supervised, holds nothing: no refusal for it)
    shutil.rmtree(tmp_path)
    data.mkdir(parents=True)
    ext.mkdir()
    os.makedirs(run_outbox.outbox_for(data).directory, mode=0o700)
    assert ss.resolve(data, {ss.ENV: str(ext)}).refusal is None


def test_c3_2c_c_2_sol_39ea92c_a_key_off_node_moved_away_from_a_release_never_says_no_go(nenv, tmp_path):
    """The run RAN on this node and its release waits in the data directory's run outbox (its record removed). The node
    is restarted, key off, with its state root moved: the move is refused, so it cannot prove nothing of the run is
    here; it sends no `refused_key_off` and no "stopped before start", and the release is kept, untouched."""
    from agent_comms import run_outbox, supervisor_state as ss
    rid, a, _ = published(nenv)
    log_dir = nenv.node.log_dir
    entry = _release_at(log_dir, rid, a)
    state = ss.resolve(log_dir, {ss.ENV: str(tmp_path / "new-root")})
    assert state.refusal is not None
    from test_nodes import Clock, fake_os
    node = Node(nenv.node.client, nenv.node.config, log_dir, state=state, spawner=nenv.node_spawner,
                clock=Clock(nenv), **fake_os(nenv.node_procs))
    assert node.run_sup is None and node.journal_whole is False
    for _ in range(2):
        node.last_hello = float("-inf")
        node.tick()
    r = nodes.run(nenv.board, rid)
    assert r["state"] == "assigned" and r.get("disposition") is None and nenv.node_spawner.calls == []
    nodes.request_stop(nenv.board, rid, "terminate", attempt=a)
    node.tick()
    assert nodes.run(nenv.board, rid).get("disposition") is None, "no stopped-before-start either"
    [kept], _ = run_outbox.outbox_for(log_dir).load()
    assert (kept.hub_attempt, kept.phase, kept.go) == (a, entry.phase, True)


@pytest.mark.parametrize("old", ["missing", "unreadable"])
@pytest.mark.parametrize("now_at", ["the-variable-set-elsewhere", "the-variable-unset"])
def test_c3_2c_c_2_sol_e245485_a_move_away_from_a_root_that_cannot_be_read_is_refused(tmp_path, old, now_at):
    """(Sol's review of e245485) The pointer names the root this node last used, and that root is gone (an unmounted
    volume) or cannot be read: what it holds (a run's release, say) cannot be shown empty, so the move is refused,
    the pointer is kept, and a key-off node there proves nothing (no no-GO); once the root is back, the move is judged
    on what it holds."""
    from agent_comms import supervisor_state as ss
    data, x, y = tmp_path / "node-logs", tmp_path / "old-volume", tmp_path / "new-root"
    data.mkdir()
    (data / ss.POINTER_FILE).write_text(json.dumps({"root": str(x)}))
    before = (data / ss.POINTER_FILE).read_text()
    if old == "unreadable":
        x.mkdir()
        os.chmod(x, 0o000)
    env = {ss.ENV: str(y)} if now_at == "the-variable-set-elsewhere" else {}
    try:
        state, own = ss.take(data, env)
        try:
            assert state.refusal is not None, "the move is refused"
            if old == "missing":
                # (the gap: a missing root read as an empty one; an unreadable one was already refused, by the journal
                # check's conservative answer)
                assert "cannot be read" in state.refusal and str(data / ss.POINTER_FILE) in state.refusal
            assert (data / ss.POINTER_FILE).read_text() == before, "the pointer is kept"
        finally:
            for fd in own.fds:
                os.close(fd)
    finally:
        if x.exists():
            os.chmod(x, 0o700)
    if old == "missing":
        x.mkdir()
    assert ss.resolve(data, env).refusal is None, "(back, and empty: the move is taken)"


def _take(data, env):
    from agent_comms import supervisor_state as ss
    state, own = ss.take(data, env)
    for fd in own.fds:
        os.close(fd)
    return state


@pytest.mark.parametrize("gone", ["missing", "unreadable"])
def test_c3_2c_c_2_sol_9861f0a_a_restart_over_the_same_root_that_is_gone_is_refused_and_makes_nothing(nenv, tmp_path,
                                                                                                      gone):
    """(Sol's review of 9861f0a) The variable still names the root this node last used, and that root is gone (an
    unmounted volume) or cannot be read: refused, the pointer kept, no directory made in its place, nothing there owned;
    the node's admission is closed for every start (a hosted session's too: the one registry), its hello says why, and
    a key-off node there proves nothing (no no-GO)."""
    from agent_comms import supervisor_state as ss
    data, x = nenv.node.log_dir, tmp_path / "volume" / "state"
    env = {ss.ENV: str(x)}
    assert _take(data, env).refusal is None and x.is_dir()       # (it used X: the pointer names it)
    before = (data / ss.POINTER_FILE).read_text()
    if gone == "missing":
        shutil.rmtree(tmp_path / "volume")
    else:
        os.chmod(x, 0o000)
    try:
        state = _take(data, env)
        assert state.refusal is not None and "cannot be read" in state.refusal and not state.root_owned
        assert (data / ss.POINTER_FILE).read_text() == before
        assert x.exists() == (gone == "unreadable"), "never recreated empty"
        from test_shim_restore import fresh_node
        node = fresh_node(nenv, state=state)
        assert node.groups.closed == state.refusal and node.journal_whole is False
        assert node.groups.start(nenv.node_dir, ("session", "s1"), lambda: object()) == (False, None)
        node.hello()
        assert nodes._get(nenv.board.conn, nodes.NODE_PREFIX + "laptop")["admission_closed"] == state.refusal
    finally:
        if x.exists():
            os.chmod(x, 0o700)


def test_c3_2c_c_2_sol_9861f0a_an_unreadable_pointer_file_refuses_and_is_kept(tmp_path):
    from agent_comms import supervisor_state as ss
    data, y = tmp_path / "data", tmp_path / "y"
    data.mkdir()
    (data / ss.POINTER_FILE).write_text("{not json")
    for env in ({}, {ss.ENV: str(y)}):
        state = _take(data, env)
        assert state.refusal is not None and (data / ss.POINTER_FILE).read_text() == "{not json"
        assert not y.exists(), "a refused start makes no external root"


def test_c3_2c_c_2_sol_9861f0a_a_refused_first_move_makes_no_root_and_an_accepted_one_makes_it_before_the_pointer(
        tmp_path, monkeypatch):
    """A first move (no pointer) to an external root that is not there yet: refused (records left at the data
    directory), it makes no directory; accepted, the root is made BEFORE the pointer naming it is written, so a crash
    between the steps never leaves a pointer naming a root that was not made."""
    from agent_comms import supervisor_state as ss
    from test_review_fixes_storage import journal_of, record_for
    data, x = tmp_path / "data", tmp_path / "x"
    journal_of(data).commit(record_for(tmp_path))
    assert _take(data, {ss.ENV: str(x)}).refusal is not None and not x.exists()
    data2 = tmp_path / "data2"
    seen = []
    real = ss.os.replace

    def replace(src, dst, *a, **kw):
        if str(dst).endswith(ss.POINTER_FILE):
            seen.append(os.path.isdir(x))
        return real(src, dst, *a, **kw)
    monkeypatch.setattr(ss.os, "replace", replace)
    assert _take(data2, {ss.ENV: str(x)}).refusal is None
    assert seen == [True], "the root existed when its pointer was written"


# ---------------------------------------------------------------- Sol's review of 874c511


@pytest.mark.parametrize("kind", ["dangling-link", "relative-root", "fifo"])
def test_c3_2c_c_2_sol_874c511_1_a_pointer_that_is_no_regular_file_with_an_absolute_root_refuses(nenv, tmp_path, kind,
                                                                                                 monkeypatch):
    """(Finding 1) The pointer's name holds a dangling link, a relative root, or a FIFO: never "no pointer", never a
    root resolved against the working directory, never a start waiting on a FIFO: refused (through `take`, within a
    bound), the name left as it was, no root made; a key-off node over that state proves nothing (no no-GO)."""
    import threading
    from agent_comms import supervisor_state as ss
    data, y = nenv.node.log_dir, tmp_path / "y"
    data.mkdir(parents=True, exist_ok=True)
    p = data / ss.POINTER_FILE
    if kind == "dangling-link":
        p.symlink_to(tmp_path / "gone.json")
    elif kind == "relative-root":
        # (where a directory of that relative name exists, empty: only the absolute-path rule refuses it)
        monkeypatch.chdir(tmp_path)
        (tmp_path / "relative" / "state").mkdir(parents=True)
        p.write_text(json.dumps({"root": "relative/state"}))
    else:
        os.mkfifo(p)
    for env in ({}, {ss.ENV: str(y)}):
        got: list = []
        t = threading.Thread(target=lambda: got.append(_take(data, env)), daemon=True)
        t.start()
        t.join(10)
        assert got, "the start never waits on the pointer"
        state = got[0]
        assert state.refusal is not None and not y.exists() and os.path.lexists(p), (kind, env)
    from test_shim_restore import fresh_node
    node = fresh_node(nenv, state=state)
    assert node.journal_whole is False


@pytest.mark.parametrize("kind", ["dangling-link", "link-to-an-empty-directory", "a-file"])
def test_c3_2c_c_2_sol_874c511_2_a_run_outbox_that_is_no_plain_directory_refuses_a_move(tmp_path, kind):
    """(Finding 2) The last-used root's run outbox name holds a link (dangling, or to an empty directory) or a file:
    what it holds cannot be shown empty, so the move is refused and the pointer kept."""
    from agent_comms import supervisor_state as ss
    data, x = tmp_path / "data", tmp_path / "x"
    assert _take(data, {ss.ENV: str(x)}).refusal is None
    before = (data / ss.POINTER_FILE).read_text()
    box = x / ss.OUTBOX_DIR
    if kind == "dangling-link":
        box.symlink_to(tmp_path / "gone")
    elif kind == "link-to-an-empty-directory":
        (tmp_path / "empty").mkdir()
        box.symlink_to(tmp_path / "empty")
    else:
        box.write_text("x")
    state = _take(data, {})
    assert state.refusal is not None and "run releases" in state.refusal, state.refusal
    assert (data / ss.POINTER_FILE).read_text() == before


@pytest.mark.parametrize("case", ["a-recorded-root", "a-refused-start"])
def test_c3_2c_c_2_sol_874c511_3_a_root_gone_between_the_look_and_the_lock_is_never_recreated(tmp_path, monkeypatch,
                                                                                               case):
    """(Finding 3) The root is there when `resolve` looks and gone when `take` locks it: the root the pointer already
    names, and the root of a refused start, are locked WITHOUT being made: never recreated empty; refused, not owned."""
    from agent_comms import supervisor_state as ss
    from test_review_fixes_storage import journal_of, record_for
    data, x = tmp_path / "data", tmp_path / "x"
    if case == "a-recorded-root":
        assert _take(data, {ss.ENV: str(x)}).refusal is None
    else:
        journal_of(data).commit(record_for(tmp_path))     # (records at the data directory: the move is refused)
        x.mkdir()
    real = ss.resolve

    def resolve_then_gone(*a, **kw):
        state = real(*a, **kw)
        shutil.rmtree(x)
        return state
    monkeypatch.setattr(ss, "resolve", resolve_then_gone)
    state = _take(data, {ss.ENV: str(x)})
    assert not x.exists(), "never recreated"
    assert state.refusal is not None and not state.root_owned


def test_c3_2c_c_2_sol_874c511_4_no_run_outbox_work_on_a_root_the_node_does_not_own(nenv, tmp_path):
    """(Finding 4) A readable external root whose lock cannot be taken (read-only): the node (its key ON) builds no
    run supervision there: the outbox is not reconciled (its temporary file not swept), nothing is sent or taken."""
    from agent_comms import run_outbox, supervisor_state as ss
    from test_c3_2c_b_foundations import ready as made_sendable
    rid, a, _ = published(nenv)
    x = tmp_path / "x"
    entry = made_sendable(run_outbox.outbox_for(x), run_id=rid, hub_attempt=a)
    tmp = os.path.join(run_outbox.outbox_for(x).directory, a + ".json." + "0" * 16 + ".tmp")
    open(tmp, "w").close()
    files = sorted(os.listdir(run_outbox.outbox_for(x).directory))
    os.chmod(x, 0o500)
    try:
        state = _take(nenv.node.log_dir, {ss.ENV: str(x)})
        assert not state.root_owned
        import copy
        config = copy.deepcopy(nenv.node.config)
        config.runs.supervisor = True
        from test_nodes import Clock, fake_os
        node = Node(nenv.node.client, config, nenv.node.log_dir, state=state, spawner=nenv.node_spawner,
                    clock=Clock(nenv), **fake_os(nenv.node_procs))
        assert node.run_sup is None and node.outbox is None
        for _ in range(3):
            node.last_hello = float("-inf")
            node.tick()
        assert sorted(os.listdir(run_outbox.outbox_for(x).directory)) == files, "nothing swept, taken or written"
        assert nodes.run(nenv.board, rid)["state"] == "assigned" and entry.hub_attempt == a
    finally:
        os.chmod(x, 0o700)


# ---------------------------------------------------------------- Sol's review of c6eea71


def test_c3_2c_c_2_sol_c6eea71_1_a_root_replaced_between_the_look_and_the_lock_is_never_taken(tmp_path, monkeypatch):
    """(Finding 1) The recorded root is replaced by ANOTHER (empty) directory after `resolve` looked at it and before
    `take` locks it: the replacement is not locked or accepted: refused, not owned, no lock file made in it."""
    from agent_comms import supervisor_state as ss
    data, x = tmp_path / "data", tmp_path / "x"
    assert _take(data, {ss.ENV: str(x)}).refusal is None
    real = ss.resolve

    def resolve_then_replaced(*a, **kw):
        state = real(*a, **kw)
        x.rename(tmp_path / "x-saved")
        x.mkdir()
        return state
    monkeypatch.setattr(ss, "resolve", resolve_then_replaced)
    state = _take(data, {ss.ENV: str(x)})
    assert state.refusal is not None and "ESTALE" in state.refusal and not state.root_owned, state.refusal
    assert not (x / ss.LOCK_FILE).exists(), "the replacement is never locked"


def test_c3_2c_c_2_sol_c6eea71_3_a_fifo_pointer_with_data_is_not_read(tmp_path, monkeypatch):
    """(Finding 3) A FIFO at the pointer's name, with valid JSON naming an absolute, empty root written into it (by a
    writer that closes once the reader has opened it): what was opened is no regular file: unreadable, refused."""
    from agent_comms import supervisor_state as ss
    data, x, y = tmp_path / "data", tmp_path / "x", tmp_path / "y"
    data.mkdir()
    x.mkdir()
    fifo = data / ss.POINTER_FILE
    os.mkfifo(fifo)
    real_open = ss.os.open

    def opened(path, flags, *a, **kw):
        fd = real_open(path, flags, *a, **kw)
        if str(path) == str(fifo):
            w = real_open(str(fifo), os.O_WRONLY | os.O_NONBLOCK)
            os.write(w, json.dumps({"root": str(x)}).encode())
            os.close(w)
        return fd
    monkeypatch.setattr(ss.os, "open", opened)
    assert ss._pointer(str(data)) == ""
    state = _take(data, {ss.ENV: str(y)})
    assert state.refusal is not None and not y.exists()


# ---------------------------------------------------------------- Sol's review of c4a2f05


def test_c3_2c_c_2_sol_c4a2f05_4_an_unreadable_entry_naming_no_attempt_closes_absence_decisions(worlds, tmp_path):
    """(Finding 4) An unreadable outbox entry whose file name gives no attempt fences none, so while it is there no
    decision is made from absence (`knows_all`): a marked run listed stopped gets no no-GO and a marked run is not
    started; one with a recognizable name still fences only its own attempt (absence decisions stay open)."""
    w = worlds()
    box = w.node.outbox.directory
    os.makedirs(box, mode=0o700, exist_ok=True)
    named, odd = os.path.join(box, "c" * 32 + ".json"), os.path.join(box, "not-an-attempt.json")
    for p in (named, odd):
        with open(p, "w") as f:
            f.write("garbage")
    w.hub.assign("r1", "out x exit 0", stop="terminate")
    w.hub.assign("r2", "out y exit 0")
    for _ in range(3):
        w.node.tick()
    assert w.node.outbox_read and not node_runs.knows_all(w.node)
    assert w.hub.tried == [] and w.seen == [], "no no-GO, no start"
    os.unlink(odd)
    w.node.tick()
    assert node_runs.knows_all(w.node) and "c" * 32 in w.node.sup_unreadable_attempts
    os.unlink(named)


def test_c3_2c_c_2_sol_c4a2f05_5_a_pointer_with_a_nul_is_malformed_and_kept(tmp_path):
    from agent_comms import supervisor_state as ss
    data, y = tmp_path / "data", tmp_path / "y"
    data.mkdir()
    (data / ss.POINTER_FILE).write_text(json.dumps({"root": "/abs/with\x00nul"}))
    before = (data / ss.POINTER_FILE).read_text()
    assert ss._pointer(str(data)) == ""
    for env in ({}, {ss.ENV: str(y)}):
        state = _take(data, env)
        assert state.refusal is not None and (data / ss.POINTER_FILE).read_text() == before


def test_c3_2c_c_2_sol_c4a2f05_a_data_directory_writable_and_searchable_but_not_readable_still_starts(tmp_path):
    """(Sol's note on `_lock`) A data directory this user may write and search but not read (mode 0300): its lock is
    taken as before this PR (the default layout, both keys off)."""
    from agent_comms import supervisor_state as ss
    data = tmp_path / "data"
    data.mkdir()
    os.chmod(data, 0o300)
    try:
        state, own = ss.take(data, {})
        try:
            assert len(own.fds) == 1 and state.external is False
        finally:
            for fd in own.fds:
                os.close(fd)
    finally:
        os.chmod(data, 0o700)


# ---------------------------------------------------------------- Sol's review of dcfe0d0


def test_c3_2c_c_2_sol_dcfe0d0_2_a_stop_listed_by_a_hub_that_did_not_affirm_is_never_released(worlds):
    """(Finding 2) A base-build hub lists a marked run with a stop already set and does not affirm the protocol: the
    node sends no release of it (no "stopped before start"); with the hub's word, it does. (The structure ruling, N:
    the key-off case is gone; a node with no run supervision never sends it, word or not: the N pins.)"""
    w = worlds()
    w.log_dir.mkdir(parents=True, exist_ok=True)        # (its state root exists, as `take` makes it)
    no_echo(w)
    a = w.hub.assign("r1", "out x", supervised=True, stop="terminate")
    for _ in range(3):
        w.node.tick()
    assert w.hub.tried == [] and w.seen == []
    w.hub.word_back()
    w.node.tick()
    assert [(b["state"], b["go"], b["attempt"], b["error"]) for _r, b in w.hub.tried] == [
        ("ended", False, a, "stopped before start")]


@pytest.mark.parametrize("word", [True, 1.0, "1", None])
def test_c3_2c_c_2_sol_dcfe0d0_4_only_the_exact_integer_version_is_the_hubs_word(worlds, word):
    """(Finding 4) `true` and `1.0` equal 1 in Python: no version 1. A hub answering them is no hub that affirmed the
    protocol: nothing starts."""
    from agent_comms.node import Node as _Node
    assert _Node.affirms({"run_attempts": 1}) is True and _Node.affirms({"run_attempts": word}) is False
    w = worlds()
    real = w.hub.request

    def request(method, path, json=None, **kw):
        out = real(method, path, json=json, **kw)
        if path == "/api/nodes/assignments" and "run_attempts" in out.body:
            out.body["run_attempts"] = word
        return out
    w.hub.request = request
    w.hub.assign("r1", "out x exit 0")
    for _ in range(3):
        w.node.tick()
    assert w.seen == [] and w.hub.tried == []
