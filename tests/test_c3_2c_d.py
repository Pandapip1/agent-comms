"""Ownership C3-2c-d: one routing decision per pending item per pass for a key-on dispatcher, and the revalidation at
both writes (the handoff's, the publication's). DESIGN_NOTES "Ownership C3-2c-d: one routing decision per pass" has
each decision, its pin here and its row (scripts/mutation_rows_c3_2c_c.py, keys ending 13, and the re-anchored DS12
rows). On the real hub's board and dispatcher (`nenv`), hellos said through `nodes.hello` as each node's process would."""
from __future__ import annotations

import pytest

from agent_comms import access, browser_readiness as br, dispatch, nodes
from agent_comms.config import create_agent

from conftest import PROJECT
from test_access_routing import ORIGIN, SIGNED_IN, signed_in_request
from test_c3_2c_c_2 import pending, ready, request_state
from test_dispatch import allow, human_post, runs
from test_nodes import nenv  # noqa: F401  (fixture)

GRANT = {"projects": [PROJECT], "agents": ["grok"]}


def node(env, name: str) -> None:
    env.p[name] = env.board.authenticate(create_agent(env.settings.agents_path, name, "node"))


def hi(env, name: str, runners=("grok",), cap=None, **kw) -> dict:
    return nodes.hello(env.board, env.p[name], [PROJECT], list(runners), 2, run_attempts=cap, **kw)


def left(env) -> int:
    return env.board.active_dispatch_rules(env.p["human"])[0]["launches_left"]


def assigned(env) -> list[dict]:
    """Every assignment on the hub (nodes.RUN_PREFIX): what any node could be handed."""
    return [nodes.run(env.board, k[len(nodes.RUN_PREFIX):]) for (k,) in env.board.conn.execute(
        "SELECT key FROM board_state WHERE key LIKE ?", (nodes.RUN_PREFIX + "%",))]


def routed(env) -> list:
    return env.board.conn.execute("SELECT key FROM board_state WHERE key LIKE ?",
                                  (access.ROUTED_PREFIX + "%",)).fetchall()


def bound(env, agent="grok") -> dict:
    """A request bound to a headless browser target (browser-bound work, not signed-in)."""
    from test_dispatch_headless_browser import URL
    post = human_post(env, [agent], body="Browser audit of the About dialog")
    br.bind_request(env.board, env.p["human"], env.sid["human"], post["id"], agent, URL)
    return post


def once(fn):
    """`fn` runs on the first call only: the change lands at one moment of one pass."""
    def go(*a, **k):
        if not go.done:
            go.done = True
            fn()
    go.done = False
    return go


def before(monkeypatch, obj, name, fn):
    real = getattr(obj, name)
    hook = once(fn)

    def racing(*a, **k):
        hook()
        return real(*a, **k)
    monkeypatch.setattr(obj, name, racing)


def after_reservation(monkeypatch, env, fn):
    real, hook = env.board.reserve_dispatch_launch, once(fn)

    def racing(*a, **k):
        res = real(*a, **k)
        if res.get("ok"):
            hook()
        return res
    monkeypatch.setattr(env.board, "reserve_dispatch_launch", racing)


def held(env, post, charged_before) -> None:
    """For each window: the original stays queued, its trigger pending; no successor, no assignment; nothing charged
    net."""
    assert request_state(env, post) == "queued" and [i["post_id"] for i in pending(env)] == [post["id"]]
    assert routed(env) == [] and assigned(env) == []
    assert left(env) == charged_before, "nothing charged net"


def deferred(env) -> list[tuple]:
    """(Sol's review of fc91a63, finding 5) What the status says was deferred at the last pass: (request, reason, node)."""
    return [(d["post_id"], d["reason"], d["node"]) for d in dispatch.deferred_runs(env.board, env.p["human"])]


def dispatch_list(env, monkeypatch, capsys, key: bool) -> str:
    """`board dispatch list`'s text, on this machine's configuration with the dispatcher's key as given."""
    from agent_comms import cli
    from test_c3_2c_c_release import _cli
    config = dispatch.DispatchConfig.from_dict({"runs": {"supervisor": key}})
    monkeypatch.setattr(dispatch.DispatchConfig, "load", classmethod(lambda cls, *a, **k: config))
    _cli(env, monkeypatch, env.tokens["human"])
    capsys.readouterr()
    cli.main(["dispatch", "list"])
    return capsys.readouterr().out


def link(env, wrapper_id: int, source_id: int, recipient="grok") -> None:
    """A server-made recovery lineage: `wrapper_id` inherits `source_id`'s execution requirements (recovery.py)."""
    import json
    from agent_comms import recovery
    env.board.conn.execute("INSERT INTO board_state(key,value,updated_by,updated_at) VALUES (?,?,?,?)",
                           (recovery.PREFIX + f"{wrapper_id}.1",
                            json.dumps({"sources": [{"post_id": source_id, "recipient": recipient}]}), "human",
                            env.board.now()))


def block(env, post, recipient="grok") -> None:
    from agent_comms import requests
    [row] = [r for r in env.board.get_post(env.p["human"], post["id"])["requests"] if r["recipient"] == recipient]
    requests.progress(env.board, env.p["human"], env.sid["human"], post["id"], recipient, "blocked",
                      reason="held by the human", expected_version=row["version"])


def one_launch(env, agent="grok", where="laptop") -> dict:
    [r] = [r for r in runs(env) if r["status"] not in ("unpublished",)]
    assert r["agent"] == agent and r["node"] == where and r.get("supervised") is True, r
    assert [a["node"] for a in assigned(env)] == [where] and pending(env) == []
    return r


# ---------------------------------------------------------------- window 1: the generic-node fallback


def test_c3_2c_d_w1_the_only_capable_node_lost_at_the_reservation_never_falls_back_to_a_generic_one(nenv, monkeypatch):
    """Headless work; the laptop alone can attach the browser, the desk is a ready generic node. The laptop loses
    readiness just before the reservation: the pass's decision (the laptop) no longer holds, so the item defers; it is
    never taken to the desk (which cannot attach the browser) and never fails. Ready again: launched on the laptop."""
    node(nenv, "desk")
    nenv.d.config.nodes = {"laptop": GRANT, "desk": GRANT}
    capable = lambda cap: hi(nenv, "laptop", cap=cap, headless_browser=["grok"])   # noqa: E731
    capable(ready())
    hi(nenv, "desk", cap=ready())          # (the most recently seen: ordinary routing's own pick)
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = bound(nenv)
    charged = left(nenv)
    before(monkeypatch, nenv.board, "reserve_dispatch_launch", lambda: capable(ready(ready=False,
                                                                                     reason="journal_not_whole")))
    nenv.d.tick()
    held(nenv, post, charged)
    assert runs(nenv) == [], "no record: refused inside the reservation, before anything"
    nenv.d.tick()
    held(nenv, post, charged)
    capable(ready())
    nenv.clock.advance(1)
    nenv.d.tick()
    r = one_launch(nenv)
    assert r["headless_browser"] and nodes.run(nenv.board, r["run_id"])["headless_browser"], "with its browser"


def test_c3_2c_d_the_reservation_launches_on_the_decisions_node_never_a_newer_answer(nenv, monkeypatch):
    """Later steps take the decision's route: a second ready node that becomes the most recently seen between the
    decision and the reservation is not chosen in its place (no replacement route in the same pass)."""
    node(nenv, "desk")
    nenv.d.config.nodes = {"laptop": GRANT, "desk": GRANT}
    hi(nenv, "laptop", cap=ready())
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    human_post(nenv, ["grok"])
    before(monkeypatch, nenv.board, "reserve_dispatch_launch", lambda: hi(nenv, "desk", cap=ready()))
    nenv.d.tick()
    one_launch(nenv, where="laptop")


def test_c3_2c_d_a_node_full_by_the_reservation_defers_the_item(nenv, monkeypatch):
    """Projected capacity: the decision counted room for one more on the laptop; it is full by the reservation (an
    ordinary run assigned meanwhile). Deferred, nothing charged, no record; launched once the room is back."""
    nenv.d.config.nodes = {"laptop": GRANT}
    nodes.hello(nenv.board, nenv.p["laptop"], [PROJECT], ["grok"], 1, run_attempts=ready())
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = human_post(nenv, ["grok"])
    charged = left(nenv)
    before(monkeypatch, nenv.board, "reserve_dispatch_launch", lambda: nodes.assign(
        nenv.board, "laptop", {"run_id": "busy", "agent": "grok", "thread_id": nenv.tid, "project": PROJECT,
                               "prompt": "x"}))
    nenv.d.tick()
    assert runs(nenv) == [] and request_state(nenv, post) == "queued" and left(nenv) == charged
    assert [i["post_id"] for i in pending(nenv)] == [post["id"]] and "ready_wait" not in pending(nenv)[0]
    assert deferred(nenv) == [(post["id"], nodes.NODE_FULL, "laptop")], "said from the first deferred pass"
    nodes.report(nenv.board, nenv.p["laptop"], "busy", "ended", exit_code=0)
    nenv.clock.advance(1)
    nenv.d.tick()
    [r] = runs(nenv)
    assert r["node"] == "laptop" and r.get("supervised") is True


def test_c3_2c_d_a_route_gone_by_the_reservation_defers_and_is_no_readiness_wait(nenv, monkeypatch, capsys):
    """The laptop, still ready, stops offering the signed-in access the decision chose it for, just before the
    reservation: the item defers (nothing charged, no record, no assignment), and it is NOT said to wait for a ready
    node (the laptop is ready; its route is what changed). Restored: launched there once."""
    nenv.d.config.nodes = {"laptop": GRANT | {"access": [access.browser(ORIGIN)]}}
    hi(nenv, "laptop", cap=ready(), access={"grok": SIGNED_IN})
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = signed_in_request(nenv, "grok")
    charged = left(nenv)
    before(monkeypatch, nenv.board, "reserve_dispatch_launch", lambda: hi(nenv, "laptop", cap=ready()))
    nenv.d.tick()
    held(nenv, post, charged)
    assert runs(nenv) == [] and "ready_wait" not in pending(nenv)[0]
    assert dispatch.waiting_runs(nenv.board, nenv.p["human"]) == []
    assert deferred(nenv) == [(post["id"], nodes.ROUTE_GONE, "laptop")], "said from the first deferred pass"
    listed = dispatch_list(nenv, monkeypatch, capsys, key=True)
    assert f"request {post['id']}: route_gone (node laptop)" in listed
    # (Sol's review of e21d9c4, finding 5) a dispatcher whose key is off now shows no deferral a key-on pass left
    assert "deferred at the dispatcher's last pass" not in dispatch_list(nenv, monkeypatch, capsys, key=False)
    hi(nenv, "laptop", cap=ready(), access={"grok": SIGNED_IN})
    nenv.clock.advance(1)
    nenv.d.tick()
    one_launch(nenv)


# ---------------------------------------------------------------- window 2: a browser blocker after the reservation


@pytest.mark.parametrize("change", ["signed-in-access-dropped", "headless-browser-dropped", "readiness-lost"])
def test_c3_2c_d_w2_eligibility_changing_after_the_reservation_defers_never_fails(nenv, monkeypatch, change):
    """After the reservation the laptop's hello drops what the route needs (its signed-in access, its headless
    browser) or its readiness. `_launch`'s blockers take their routing from the decision (they do not fail the run on
    a later read); the publication transaction checks the route again: nothing published, the launch refunded, the
    claim released, the trigger kept, the request queued. Restored: launched once on the laptop."""
    signed = change != "headless-browser-dropped"
    nenv.d.config.nodes = {"laptop": GRANT | ({"access": [access.browser(ORIGIN)]} if signed else {})}
    route = {"access": {"grok": SIGNED_IN}} if signed else {"headless_browser": ["grok"]}
    hi(nenv, "laptop", cap=ready(), **route)
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = signed_in_request(nenv, "grok") if signed else bound(nenv)
    charged = left(nenv)
    after_reservation(monkeypatch, nenv, {
        "signed-in-access-dropped": lambda: hi(nenv, "laptop", cap=ready()),
        "headless-browser-dropped": lambda: hi(nenv, "laptop", cap=ready()),
        "readiness-lost": lambda: hi(nenv, "laptop", cap=None, **route)}[change])
    nenv.d.tick()
    held(nenv, post, charged)
    [d] = runs(nenv)
    assert d["status"] == "unpublished" and not d.get("error"), d
    assert ("what its route needs no longer held" in d["note"]) is (change != "readiness-lost"), d["note"]
    # (Sol's review of fc91a63, finding 5) the publication's deferral is said from this pass on, typed
    if change == "readiness-lost":
        assert dispatch.waiting_runs(nenv.board, nenv.p["human"])[0]["nodes"] == {"laptop": nodes.NOT_ADVERTISED}
    else:
        assert deferred(nenv) == [(post["id"], nodes.ROUTE_GONE, "laptop")]
    assert nenv.board.conn.execute("SELECT COUNT(*) FROM board_state WHERE key LIKE ?",
                                   (dispatch.CLAIM_PREFIX + "%",)).fetchone()[0] == 0, "the claim released"
    hi(nenv, "laptop", cap=ready(), **route)
    nenv.clock.advance(1)
    nenv.d.tick()
    one_launch(nenv)


# ---------------------------------------------------------------- window 3: a stale preflight error


@pytest.mark.parametrize("regained", ["before-the-reservation", "after-the-pass"])
def test_c3_2c_d_w3_readiness_lost_and_regained_around_the_preflight_never_fails_the_run(nenv, monkeypatch, regained):
    """The laptop's readiness is lost while the preflight runs. The preflight takes where the run goes from the pass's
    decision, so no error is made from that read: never `preflight_failed`, never blocked. Regained before the
    reservation: launched in this pass, once. Regained only after the pass: the reservation finds the decision no
    longer holds and the item defers (queued, nothing charged, no assignment); launched once on the next pass."""
    hi(nenv, "laptop", cap=ready())
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = human_post(nenv, ["grok"])
    charged = left(nenv)
    real = nenv.d._preflight

    def racing(*a, **k):
        hi(nenv, "laptop", cap=None)
        out = real(*a, **k)
        if regained == "before-the-reservation":
            hi(nenv, "laptop", cap=ready())
        return out
    monkeypatch.setattr(nenv.d, "_preflight", racing)
    nenv.d.tick()
    assert not [r for r in runs(nenv) if r["status"] == "preflight_failed"]
    if regained == "before-the-reservation":
        one_launch(nenv)
        return
    held(nenv, post, charged)
    monkeypatch.setattr(nenv.d, "_preflight", real)
    hi(nenv, "laptop", cap=ready())
    nenv.clock.advance(1)
    nenv.d.tick()
    one_launch(nenv)


# ---------------------------------------------------------------- window 4: the access handoff after its guard


def handoff_world(nenv):
    """grok's runner is on the laptop, codex's on the desk; the desk's codex holds the tenant's sign-in."""
    node(nenv, "desk")
    nenv.d.config.nodes = {"laptop": GRANT | {"access": [access.browser(ORIGIN)]},
                           "desk": {"projects": [PROJECT], "agents": ["codex"], "access": [access.browser(ORIGIN)]}}
    nenv.d.supervised_runs = True
    allow(nenv, agents=["codex", "grok"])
    grok = lambda cap, held=True: hi(nenv, "laptop", cap=cap, **({"access": {"grok": SIGNED_IN}} if held else {}))  # noqa
    codex = lambda cap: hi(nenv, "desk", ["codex"], cap=cap, access={"codex": SIGNED_IN})   # noqa: E731
    return grok, codex


@pytest.mark.parametrize("restored", ["ready", "unready"])
def test_c3_2c_d_w4_the_originals_route_restored_just_before_the_handoff_commits_nothing(nenv, monkeypatch, restored):
    """grok holds no sign-in at the decision (a HANDOFF to codex); just before the handoff's transaction the laptop
    says it holds it again (ready, or not ready: a WAIT, never a handoff). Inside its own transaction the handoff finds
    the original no longer qualifies: no successor, the original not blocked, its trigger kept, this item's pass ended.
    Then grok's run on the laptop, once."""
    grok, codex = handoff_world(nenv)
    grok(ready(), held=False)
    codex(ready())
    post = signed_in_request(nenv, "grok")
    charged = left(nenv)
    before(monkeypatch, access, "route_successor", lambda: grok(ready() if restored == "ready" else None))
    nenv.d.tick()
    held(nenv, post, charged)
    assert runs(nenv) == [], "no record: deferred before the preflight"
    assert deferred(nenv) == [(post["id"], "original_has_a_route", None)]
    if restored == "unready":
        nenv.d.tick()
        held(nenv, post, charged)
        assert dispatch.waiting_runs(nenv.board, nenv.p["human"])[0]["nodes"] == {"laptop": nodes.NOT_ADVERTISED}
        grok(ready())
    nenv.clock.advance(1)
    nenv.d.tick()
    one_launch(nenv)
    assert routed(nenv) == []


def test_c3_2c_d_w4_the_successor_invalidated_just_before_the_handoff_commits_nothing(nenv, monkeypatch):
    """The decision hands grok's request to codex on the desk; just before the handoff's transaction the desk stops
    being ready. Inside the transaction the successor's route no longer holds: nothing written, the original queued and
    pending. (Follow-up to #157) A pass while the desk is still not ready: the item waits for it (`successor_unready`,
    the desk named), never blocked at preflight, nothing written. The desk ready again: the handoff commits once and
    codex's run is launched there, once."""
    grok, codex = handoff_world(nenv)
    grok(ready(), held=False)
    codex(ready())
    post = signed_in_request(nenv, "grok")
    charged = left(nenv)
    before(monkeypatch, access, "route_successor", lambda: codex(None))
    nenv.d.tick()
    held(nenv, post, charged)
    assert deferred(nenv) == [(post["id"], "successor_route_changed", None)]
    nenv.clock.advance(1)
    grok(ready(), held=False)
    codex(None)
    nenv.d.tick()
    held(nenv, post, charged)
    assert runs(nenv) == [] and deferred(nenv) == [(post["id"], dispatch.SUCCESSOR_UNREADY, "desk")]
    codex(ready())
    nenv.clock.advance(1)
    nenv.d.tick()
    assert len(routed(nenv)) == 1 and request_state(nenv, post) == "blocked"
    for _ in range(2):
        nenv.clock.advance(1)
        nenv.d.tick()
    [r] = [r for r in runs(nenv) if r["status"] != "routed"]
    assert r["agent"] == "codex" and r["node"] == "desk" and r.get("supervised") is True
    assert [a["node"] for a in assigned(nenv)] == ["desk"]


def test_c3_2c_d_w4_the_original_request_changed_just_before_the_handoff_commits_nothing(nenv, monkeypatch):
    """The original request changes between the decision and the handoff's transaction (the human blocks it: a new
    version). The handoff, deciding on the request as the decision read it, writes nothing: no successor; the block is
    the human's (its reason kept), and the trigger is then dropped as for any request no longer due."""
    from agent_comms import requests
    grok, codex = handoff_world(nenv)
    grok(ready(), held=False)
    codex(ready())
    post = signed_in_request(nenv, "grok")

    def human_blocks():
        [row] = nenv.board.get_post(nenv.p["human"], post["id"])["requests"]
        requests.progress(nenv.board, nenv.p["human"], nenv.sid["human"], post["id"], "grok", "blocked",
                          reason="held by the human", expected_version=row["version"])
    before(monkeypatch, access, "route_successor", human_blocks)
    nenv.d.tick()
    assert routed(nenv) == [] and assigned(nenv) == [] and runs(nenv) == []
    [row] = nenv.board.get_post(nenv.p["human"], post["id"])["requests"]
    assert row["state"] == "blocked" and row["reason"] == "held by the human"
    assert deferred(nenv) == [(post["id"], "request_changed", None)]
    nenv.d.tick()
    assert routed(nenv) == [] and pending(nenv) == []


def test_c3_2c_d_the_preflight_retry_with_the_key_on_never_hands_off_a_request_whose_node_waits(nenv):
    """A request the dispatcher blocked at preflight (grok held no sign-in anywhere, nor did anyone else). Then the
    laptop says grok holds it but is not ready, and codex on the desk holds it, ready. The preflight retry decides
    with the key on: it waits for the laptop (stays blocked, no handoff); the laptop ready, it is queued again and
    launched there once."""
    grok, codex = handoff_world(nenv)
    post = signed_in_request(nenv, "grok")
    nenv.d.tick()
    assert request_state(nenv, post) == "blocked"
    grok(None)
    codex(ready())
    nenv.clock.advance(dispatch.Dispatcher.PREFLIGHT_RETRY_SECONDS + 1)
    grok(None)
    codex(ready())
    nenv.d.tick()
    assert routed(nenv) == [] and request_state(nenv, post) == "blocked"
    nenv.clock.advance(dispatch.Dispatcher.PREFLIGHT_RETRY_SECONDS + 1)
    grok(ready())
    codex(ready())
    nenv.d.tick()
    nenv.d.tick()
    assert routed(nenv) == []
    [r] = [r for r in runs(nenv) if r["status"] != "preflight_failed"]
    assert r["agent"] == "grok" and r["node"] == "laptop" and r.get("supervised") is True


def test_c3_2c_d_w4_the_originals_origins_changed_just_before_the_handoff_commits_nothing(nenv, monkeypatch):
    """The original's bound origins change before the handoff's transaction (a recovery lineage now carries a second
    signed-in origin): the handoff, decided for the old origins, writes nothing, said `requirements_changed`."""
    grok, codex = handoff_world(nenv)
    grok(ready(), held=False)
    codex(ready())
    post = signed_in_request(nenv, "grok")

    def another_origin():
        other = human_post(nenv, ["grok"], body="Another", browser_requirement={
            "recipient": "grok", "target_url": "https://other.example/x", "execution_context": "desktop"})
        block(nenv, other)
        link(nenv, post["id"], other["id"])
    before(monkeypatch, access, "route_successor", another_origin)
    nenv.d.tick()
    assert routed(nenv) == [] and assigned(nenv) == [] and request_state(nenv, post) == "queued"
    # (structure P: the handoff's transaction asks the one comparison, whose word is `requirements_changed`)
    assert deferred(nenv) == [(post["id"], dispatch.REQUIREMENTS_CHANGED, None)]


def test_c3_2c_d_w4_the_successors_approval_withdrawn_just_before_the_handoff_commits_nothing(nenv, monkeypatch):
    """codex's approval for the thread is revoked between the selection and the handoff's transaction: no successor is
    written, said `successor_not_approved`; the original stays queued."""
    grok, codex = handoff_world(nenv)        # (its approval covers both; a second, codex's own, is revoked)
    nenv.board.revoke_dispatch_rule(nenv.p["human"], nenv.board.active_dispatch_rules(nenv.p["human"])[0]["id"])
    allow(nenv, agents=["grok"])
    rule_c = allow(nenv, agents=["codex"])
    grok(ready(), held=False)
    codex(ready())
    post = signed_in_request(nenv, "grok")
    before(monkeypatch, access, "route_successor",
           lambda: nenv.board.revoke_dispatch_rule(nenv.p["human"], rule_c["id"]))
    nenv.d.tick()
    assert routed(nenv) == [] and request_state(nenv, post) == "queued"
    assert deferred(nenv) == [(post["id"], "successor_not_approved", None)]


def test_c3_2c_followup_an_approval_arriving_after_the_pass_began_is_honoured_at_the_commit(nenv, monkeypatch):
    """(Follow-up to #157; Sol's review of 3f319ae) Only grok is approved when the pass begins; codex's approval is
    made after the pass's time and before the selection's snapshot, so the selection finds codex approved. The
    handoff's transaction judges that approval at its OWN time (`board.now()`), never the pass's earlier one: the
    handoff commits in that pass, once, to codex."""
    grok, codex = handoff_world(nenv)        # (its approval covers both: revoked, then grok's own alone)
    nenv.board.revoke_dispatch_rule(nenv.p["human"], nenv.board.active_dispatch_rules(nenv.p["human"])[0]["id"])
    allow(nenv, agents=["grok"])
    grok(ready(), held=False)
    codex(ready())
    post = signed_in_request(nenv, "grok")
    real, made = nenv.d._decide, []

    def deciding(*a, **k):
        if not made:
            made.append(True)
            nenv.clock.advance(1)       # (later than the pass's `now`)
            allow(nenv, agents=["codex"])
        return real(*a, **k)
    monkeypatch.setattr(nenv.d, "_decide", deciding)
    nenv.d.tick()
    assert made and deferred(nenv) == [], deferred(nenv)
    assert [r["routed_to"] for r in runs(nenv) if r["status"] == "routed"] == ["codex"]
    assert len(routed(nenv)) == 1 and request_state(nenv, post) == "blocked"


def test_c3_2c_d_sol_3_a_refusal_inside_the_handoff_picks_no_other_holder_that_pass(nenv, monkeypatch):
    """Two holders, claude then codex (name order). claude passes every check at selection, then is refused inside the
    handoff's transaction (its authorization withdrawn meanwhile): nothing is written and codex is NOT taken in its
    place that pass (deferred, `handoff_refused`). On the next pass claude, still refused, is passed over at selection
    and codex takes it: one handoff."""
    from agent_comms.core import Conflict
    grok, codex = handoff_world(nenv)
    nenv.d.config.nodes["desk"]["agents"] = ["codex", "claude"]
    allow(nenv, agents=["claude"])
    grok(ready(), held=False)
    hi(nenv, "desk", ["codex", "claude"], cap=ready(), access={"codex": SIGNED_IN, "claude": SIGNED_IN})
    post = signed_in_request(nenv, "grok")
    real, withdrawn = access._eligible, []

    def eligible(board, human, sid, post_id, recipient, to_agent, **kw):
        if to_agent == "claude" and withdrawn:      # (withdrawn just before the handoff's transaction, and since)
            raise Conflict("withdrawn")
        return real(board, human, sid, post_id, recipient, to_agent, **kw)
    monkeypatch.setattr(access, "_eligible", eligible)
    before(monkeypatch, access, "route_successor", lambda: withdrawn.append(True))
    nenv.d.tick()
    assert routed(nenv) == [] and request_state(nenv, post) == "queued"
    assert deferred(nenv) == [(post["id"], dispatch.HANDOFF_REFUSED, None)]
    hi(nenv, "desk", ["codex", "claude"], cap=ready(), access={"codex": SIGNED_IN, "claude": SIGNED_IN})
    grok(ready(), held=False)
    nenv.clock.advance(1)
    nenv.d.tick()
    assert [r["routed_to"] for r in runs(nenv) if r["status"] == "routed"] == ["codex"]


def test_c3_2c_d_sol_1_the_output_check_takes_the_decisions_checkout(nenv, tmp_path, monkeypatch):
    """Signed-in work the decision sends to the laptop; the hub has its own checkout of the project. The laptop loses
    readiness after the decision and before the output check: the output check still judges the node's checkout (the
    project path), as decided, so an output the hub's checkout could not hold fails nothing; the reservation then
    defers it, and it is launched on the laptop once it is ready."""
    proj, hub_dir = tmp_path / "proj", tmp_path / "hub-checkout"
    proj.mkdir()
    hub_dir.mkdir()
    tid = nenv.board.create_thread(nenv.p["human"], nenv.sid["human"], "t2", str(proj))["id"]
    nenv.d.config.worktrees = {str(proj): str(hub_dir)}
    nenv.d.config.nodes = {"laptop": {"projects": [str(proj)], "agents": ["grok"], "access": [access.browser(ORIGIN)]}}
    hello = lambda cap: nodes.hello(nenv.board, nenv.p["laptop"], [str(proj)], ["grok"], 2,   # noqa: E731
                                    access={"grok": SIGNED_IN}, run_attempts=cap, output_paths={"dirs": {}, "roots": {}})
    hello(ready())
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"], thread_id=tid)
    from test_access_routing import URL
    post = nenv.post("human", tid, "Install the preview package", "request", to=["grok"],
                     refs=[{"kind": "output", "path": str(proj / "out.txt")}],
                     browser_requirement={"recipient": "grok", "target_url": URL, "execution_context": "desktop"})
    real = nenv.d._preflight

    def racing(*a, **k):
        out = real(*a, **k)
        hello(None)
        return out
    monkeypatch.setattr(nenv.d, "_preflight", racing)
    nenv.d.tick()
    assert not [r for r in runs(nenv) if r["status"] == "preflight_failed"], runs(nenv)
    assert request_state(nenv, post) == "queued" and [i["post_id"] for i in pending(nenv)] == [post["id"]]
    monkeypatch.setattr(nenv.d, "_preflight", real)
    hello(ready())
    nenv.clock.advance(1)
    nenv.d.tick()
    [r] = runs(nenv)
    assert r["node"] == "laptop" and r.get("supervised") is True


def test_c3_2c_d_sol_2_a_requirement_bound_before_the_publication_lock_publishes_nothing(nenv, monkeypatch):
    """A browser requirement is bound to the request after `_launch` compared its requirements and before the
    publication transaction: inside it the route is checked against the request's CURRENT requirements, so the old
    route (no browser) is not published (`requirements_changed`); the next pass decides afresh and the run is published
    with its headless browser."""
    hi(nenv, "laptop", cap=ready(), headless_browser=["grok"])
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = human_post(nenv, ["grok"], body="Browser audit of the About dialog")
    charged = left(nenv)
    from test_dispatch_headless_browser import URL as HEADLESS
    before(monkeypatch, nodes, "assign", lambda: br.bind_request(nenv.board, nenv.p["human"], nenv.sid["human"],
                                                                post["id"], "grok", HEADLESS))
    nenv.d.tick()
    held(nenv, post, charged)
    assert deferred(nenv) == [(post["id"], dispatch.REQUIREMENTS_CHANGED, "laptop")]
    nenv.clock.advance(1)
    hi(nenv, "laptop", cap=ready(), headless_browser=["grok"])
    nenv.d.tick()
    r = one_launch(nenv)
    assert r["headless_browser"] and nodes.run(nenv.board, r["run_id"])["headless_browser"]


def test_c3_2c_d_sol_4_a_node_crossing_its_freshness_deadline_within_the_decision_is_judged_once(nenv, monkeypatch):
    """One evaluation time: the only headless-capable node is fresh when the decision starts and would cross its
    freshness deadline between two lookups of that decision. It is judged once (fresh): the decision is the laptop,
    never the generic desk; the reservation, later, finds it gone and defers; it is launched on the laptop when it
    says it is ready again."""
    node(nenv, "desk")
    nenv.d.config.nodes = {"laptop": GRANT, "desk": GRANT}
    hi(nenv, "laptop", cap=ready(), headless_browser=["grok"])
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = bound(nenv)
    nenv.clock.advance(nodes.NODE_STALE_SECONDS - 1)
    hi(nenv, "desk", cap=ready())
    real = nenv.d._ready_wait

    def racing(*a, **k):
        out = real(*a, **k)
        nenv.clock.advance(2)       # (the laptop's hello is past NODE_STALE_SECONDS from here on)
        return out
    monkeypatch.setattr(nenv.d, "_ready_wait", racing)
    nenv.d.tick()
    assert not [r for r in runs(nenv) if r.get("node") == "desk" or r["status"] in ("spawn_failed", "preflight_failed")]
    assert request_state(nenv, post) == "queued" and assigned(nenv) == []
    assert deferred(nenv) == [(post["id"], nodes.ROUTE_GONE, "laptop")]
    monkeypatch.setattr(nenv.d, "_ready_wait", real)
    nenv.d.tick()           # (the next pass decides afresh: it waits for the laptop, and says that instead)
    assert deferred(nenv) == [] and dispatch.waiting_runs(nenv.board, nenv.p["human"])[0]["nodes"] == {
        "laptop": nodes.STALE}
    hi(nenv, "laptop", cap=ready(), headless_browser=["grok"])
    hi(nenv, "desk", cap=ready())
    nenv.d.tick()
    r = one_launch(nenv)
    assert r["headless_browser"]


def test_c3_2c_d_sol_the_headless_blocker_takes_the_decisions_routes_where_the_browser_blocker_sees_nothing(
        nenv, monkeypatch):
    """A recovery wrapper (no browser requirement of its own) inherits a signed-in requirement from its source, so
    `_browser_blocker` (which reads the wrapper's own rows) has nothing to say and only `_headless_blocker` judges it.
    The laptop drops that sign-in after the reservation: the headless blocker takes the decision's route (it does not
    fail the run on a later read); the publication finds the route gone and defers; restored, it is launched there."""
    nenv.d.config.nodes = {"laptop": GRANT | {"access": [access.browser(ORIGIN)]}}
    hi(nenv, "laptop", cap=ready(), access={"grok": SIGNED_IN})
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    source = signed_in_request(nenv, "grok")
    block(nenv, source)
    wrapper = human_post(nenv, ["grok"], body="Recover the earlier request")
    link(nenv, wrapper["id"], source["id"])
    charged = left(nenv)
    after_reservation(monkeypatch, nenv, lambda: hi(nenv, "laptop", cap=ready()))
    nenv.d.tick()
    held(nenv, wrapper, charged)
    [d] = runs(nenv)
    assert d["status"] == "unpublished" and not d.get("error"), d
    hi(nenv, "laptop", cap=ready(), access={"grok": SIGNED_IN})
    nenv.clock.advance(1)
    nenv.d.tick()
    one_launch(nenv)


def two_holders(nenv, desk_room=2):
    """grok holds no sign-in; claude and codex both hold it on the desk (name order: claude first)."""
    grok, codex = handoff_world(nenv)
    nenv.d.config.nodes["desk"]["agents"] = ["codex", "claude"]
    allow(nenv, agents=["claude"])
    grok(ready(), held=False)
    desk = lambda: nodes.hello(nenv.board, nenv.p["desk"], [PROJECT], ["codex", "claude"], desk_room,  # noqa: E731
                               access={"codex": SIGNED_IN, "claude": SIGNED_IN}, run_attempts=ready())
    desk()
    return grok, desk


def test_c3_2c_e21_1_the_successor_is_selected_in_the_snapshot_and_none_other_that_pass(nenv, monkeypatch):
    """(Sol's review of e21d9c4, finding 1) The snapshot selects claude. claude's eligibility is withdrawn after the
    decision and before the handoff: the handoff to claude is refused in its transaction and NO other holder (codex) is
    tried that pass; the next pass selects afresh, passes claude over and hands to codex."""
    from agent_comms.core import Conflict
    two_holders(nenv)
    post = signed_in_request(nenv, "grok")
    real, withdrawn = access._eligible, []

    def eligible(board, human, sid, post_id, recipient, to_agent, **kw):
        if to_agent == "claude" and withdrawn:
            raise Conflict("withdrawn")
        return real(board, human, sid, post_id, recipient, to_agent, **kw)
    monkeypatch.setattr(access, "_eligible", eligible)
    real_decide = nenv.d._decide

    def deciding(*a, **k):
        out = real_decide(*a, **k)
        withdrawn.append(True)      # (just after the snapshot, before anything else of this pass)
        return out
    monkeypatch.setattr(nenv.d, "_decide", deciding)
    nenv.d.tick()
    assert routed(nenv) == [] and request_state(nenv, post) == "queued"
    assert deferred(nenv) == [(post["id"], dispatch.HANDOFF_REFUSED, None)]
    nenv.clock.advance(1)
    nodes.hello(nenv.board, nenv.p["desk"], [PROJECT], ["codex", "claude"], 2,
                access={"codex": SIGNED_IN, "claude": SIGNED_IN}, run_attempts=ready())
    hi(nenv, "laptop", cap=ready())
    nenv.d.tick()
    assert [r["routed_to"] for r in runs(nenv) if r["status"] == "routed"] == ["codex"]


@pytest.mark.parametrize("when", ["at-the-selection", "before-the-commit"])
def test_c3_2c_e21_2_a_full_successor_is_never_handed_the_request(nenv, monkeypatch, when):
    """(Sol's review of e21d9c4, finding 2) The desk (claude's and codex's sign-in) has room for one run. Full at the
    selection: no handoff, the item WAITS (`successor_full`, said), never fails; full by the commit: the handoff's own
    transaction finds it full, nothing is written (`successor_full`). Room again: handed off once."""
    grok, desk = two_holders(nenv, desk_room=1)
    busy = lambda: nodes.assign(nenv.board, "desk", {"run_id": "busy", "agent": "codex", "thread_id": nenv.tid,  # noqa
                                                     "project": PROJECT, "prompt": "x"})
    tried = []
    if when == "at-the-selection":
        busy()
        real_route = access.route_successor
        monkeypatch.setattr(access, "route_successor", lambda *a, **k: (tried.append(a[4]), real_route(*a, **k))[1])
    else:
        before(monkeypatch, access, "route_successor", busy)
    post = signed_in_request(nenv, "grok")
    nenv.d.tick()
    assert routed(nenv) == [] and request_state(nenv, post) == "queued" and runs(nenv) == []
    assert tried == [], "a holder full at the selection is never tried"
    assert deferred(nenv) == [(post["id"], dispatch.SUCCESSOR_FULL, None)]
    nodes.report(nenv.board, nenv.p["desk"], "busy", "ended", exit_code=0)
    nenv.clock.advance(1)
    desk()
    hi(nenv, "laptop", cap=ready())
    nenv.d.tick()
    assert len(routed(nenv)) == 1 and request_state(nenv, post) == "blocked"


def test_c3_2c_e21_3_a_denial_recorded_before_the_publication_lock_publishes_nothing(nenv, monkeypatch):
    """(Sol's review of e21d9c4, finding 3) A browser policy denial for the request's signed-in origin lands after
    `_launch`'s browser checks and before the publication transaction (the origin lists unchanged): nothing published
    (`browser_denied`); the next pass's preflight fails it as any denied request, never published."""
    nenv.d.config.nodes = {"laptop": GRANT | {"access": [access.browser(ORIGIN)]}}
    hi(nenv, "laptop", cap=ready(), access={"grok": SIGNED_IN})
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = signed_in_request(nenv, "grok")
    charged = left(nenv)
    before(monkeypatch, nodes, "assign", lambda: nenv.board.conn.execute(
        "INSERT INTO browser_permission_gates(project,origin,denied,epoch,reason,created_by) VALUES (?,?,1,1,?,?)",
        (PROJECT, ORIGIN, "denied by policy", "human")))
    nenv.d.tick()
    held(nenv, post, charged)
    assert deferred(nenv) == [(post["id"], dispatch.BROWSER_DENIED, "laptop")]
    hi(nenv, "laptop", cap=ready(), access={"grok": SIGNED_IN})
    nenv.clock.advance(1)
    nenv.d.tick()
    assert assigned(nenv) == [] and request_state(nenv, post) == "blocked"
    assert sorted(r["status"] for r in runs(nenv)) == ["preflight_failed", "unpublished"]


def test_c3_2c_e21_4_selecting_a_successor_writes_nothing(nenv, monkeypatch):
    """(Sol's review of e21d9c4, finding 4) The decision, its successor's eligibility included, writes nothing (no
    session touched or made): the connection's change count is the same before and after it."""
    two_holders(nenv)
    signed_in_request(nenv, "grok")
    real, seen = nenv.d._decide, []

    def deciding(*a, **k):
        before_ = nenv.board.conn.total_changes
        out = real(*a, **k)
        seen.append((out.kind, out.successor, nenv.board.conn.total_changes - before_))
        return out
    monkeypatch.setattr(nenv.d, "_decide", deciding)
    nenv.d.tick()
    assert seen == [(dispatch.HANDOFF, ("claude", "desk"), 0)], seen


def test_c3_2c_e21_4_an_unexpected_error_in_the_eligibility_check_is_no_denial(nenv, monkeypatch):
    """(Sol's review of e21d9c4, finding 4) An error that is not one of the board's refusals while claude's eligibility
    is read: not taken for a denial (codex is NOT selected in its place); the item waits, said `handoff_check_failed`."""
    two_holders(nenv)
    post = signed_in_request(nenv, "grok")
    real = access._eligible

    def eligible(board, human, sid, post_id, recipient, to_agent, **kw):
        if to_agent == "claude" and kw.get("probe"):
            raise RuntimeError("the read failed")
        return real(board, human, sid, post_id, recipient, to_agent, **kw)
    monkeypatch.setattr(access, "_eligible", eligible)
    nenv.d.tick()
    assert routed(nenv) == [] and request_state(nenv, post) == "queued" and runs(nenv) == []
    assert deferred(nenv) == [(post["id"], dispatch.HANDOFF_CHECK_FAILED, None)]


# ---------------------------------------------------------------- follow-up to #157: a successor on an unready node


def attic(nenv, cap=None, approved=True) -> None:
    """claude's runner on the attic holds the tenant's sign-in; the attic is not ready unless `cap` says so."""
    if "attic" not in nenv.p:
        node(nenv, "attic")
    nenv.d.config.nodes["attic"] = {"projects": [PROJECT], "agents": ["claude"], "access": [access.browser(ORIGIN)]}
    if approved:
        allow(nenv, agents=["claude"])
    hi(nenv, "attic", ["claude"], cap=cap, access={"claude": SIGNED_IN})


def test_c3_2c_followup_an_eligible_holder_on_an_unready_node_waits_then_is_handed_the_request_once(
        nenv, monkeypatch, capsys):
    """grok holds no sign-in; codex holds it only on the desk, which is not ready. The decision waits for the desk
    (`successor_unready`, the desk named) on the FIRST pass and the next: no preflight block, no successor, no
    reservation, no assignment, nothing charged; `board dispatch list` says it after that first pass. The desk ready:
    handed to codex once, and codex's run launched there once."""
    grok, codex = handoff_world(nenv)
    grok(ready(), held=False)
    codex(None)
    post = signed_in_request(nenv, "grok")
    charged = left(nenv)
    nenv.d.tick()
    held(nenv, post, charged)
    assert runs(nenv) == [] and deferred(nenv) == [(post["id"], dispatch.SUCCESSOR_UNREADY, "desk")]
    assert (f"grok thread {nenv.tid} request {post['id']}: {dispatch.SUCCESSOR_UNREADY} (node desk)"
            in dispatch_list(nenv, monkeypatch, capsys, key=True))
    nenv.clock.advance(1)
    grok(ready(), held=False)
    codex(None)
    nenv.d.tick()
    held(nenv, post, charged)
    assert runs(nenv) == [] and deferred(nenv) == [(post["id"], dispatch.SUCCESSOR_UNREADY, "desk")]
    nenv.clock.advance(1)
    grok(ready(), held=False)
    codex(ready())
    nenv.d.tick()
    assert len(routed(nenv)) == 1 and request_state(nenv, post) == "blocked" and deferred(nenv) == []
    for _ in range(2):
        nenv.clock.advance(1)
        codex(ready())
        nenv.d.tick()
    assert len(routed(nenv)) == 1
    [r] = [r for r in runs(nenv) if r["status"] != "routed"]
    assert r["agent"] == "codex" and r["node"] == "desk" and r.get("supervised") is True
    assert [a["node"] for a in assigned(nenv)] == ["desk"]


def test_c3_2c_followup_a_ready_holder_with_room_takes_precedence_over_an_unready_one(nenv):
    """claude (first in name order) holds the sign-in only on the attic, not ready; codex holds it on the desk, ready
    with room: handed to codex on the first pass, no wait."""
    grok, codex = handoff_world(nenv)
    grok(ready(), held=False)
    codex(ready())
    attic(nenv)
    post = signed_in_request(nenv, "grok")
    nenv.d.tick()
    assert [r["routed_to"] for r in runs(nenv) if r["status"] == "routed"] == ["codex"]
    assert request_state(nenv, post) == "blocked" and deferred(nenv) == []


def test_c3_2c_followup_a_full_ready_holder_beside_an_unready_one_is_successor_full(nenv):
    """codex's desk (room for one) is full; claude holds the sign-in only on the attic, not ready: the wait is for the
    full holder's room (`successor_full`), as before this follow-up; nothing written."""
    grok, codex = handoff_world(nenv)
    grok(ready(), held=False)
    nodes.hello(nenv.board, nenv.p["desk"], [PROJECT], ["codex"], 1, access={"codex": SIGNED_IN},
                run_attempts=ready())
    nodes.assign(nenv.board, "desk", {"run_id": "busy", "agent": "codex", "thread_id": nenv.tid, "project": PROJECT,
                                      "prompt": "x"})
    attic(nenv)
    post = signed_in_request(nenv, "grok")
    charged = left(nenv)
    nenv.d.tick()
    # (`held` would count the desk's own busy assignment: the same facts, checked here)
    assert routed(nenv) == [] and request_state(nenv, post) == "queued" and runs(nenv) == []
    assert deferred(nenv) == [(post["id"], dispatch.SUCCESSOR_FULL, None)] and left(nenv) == charged


@pytest.mark.parametrize("why", ["not-approved", "not-listed", "refused"])
def test_c3_2c_followup_an_ineligible_holder_on_an_unready_node_reaches_the_genuine_preflight_outcome(
        nenv, monkeypatch, why):
    """claude holds the sign-in only on the attic, not ready, but would not be handed it: no approval covers it, the
    hub's opt-in list bars it, or `route_successor`'s own checks refuse it (`handoff_refusal`). No wait: the request
    fails its preflight exactly as with no holder at all (blocked with the blocker's sentence; nothing deferred)."""
    from agent_comms.core import Conflict
    grok, codex = handoff_world(nenv)
    grok(ready(), held=False)
    attic(nenv, approved=why != "not-approved")
    if why == "not-listed":
        real_blocker = nenv.d._account_blocker
        monkeypatch.setattr(nenv.d, "_account_blocker",
                            lambda agent, item: "not listed" if agent == "claude" else real_blocker(agent, item))
    elif why == "refused":
        real = access._eligible

        def eligible(board, human, sid, post_id, recipient, to_agent, **kw):
            if to_agent == "claude":
                raise Conflict("refused")
            return real(board, human, sid, post_id, recipient, to_agent, **kw)
        monkeypatch.setattr(access, "_eligible", eligible)
    post = signed_in_request(nenv, "grok")
    nenv.d.tick()
    [r] = runs(nenv)
    assert r["status"] == "preflight_failed" and "signed-in desktop browser" in r["error"], r
    assert request_state(nenv, post) == "blocked" and deferred(nenv) == [] and routed(nenv) == []


def deny(env, origin=ORIGIN) -> None:
    """A browser policy denial for `origin` in the project (`browser_permission_gates`), as a recorded failure makes."""
    env.board.conn.execute(
        "INSERT INTO browser_permission_gates(project,origin,denied,epoch,reason,created_by) VALUES (?,?,1,1,?,?)",
        (PROJECT, origin, "denied by policy", "human"))


@pytest.mark.parametrize("when", ["at-the-selection", "before-the-commit"])
def test_c3_2c_209_1_a_denied_request_is_never_handed_off(nenv, monkeypatch, when):
    """(Sol's review of 20980fe, finding 1) grok's signed-in request would go to codex on the desk; a policy denial of
    its origin (the origins unchanged) is recorded before the selection, or after it and just before the handoff's
    transaction. No successor either way (before the commit: deferred, `browser_denied`, the original not blocked by a
    handoff); then the preflight fails it as any denied request: blocked, never routed around."""
    grok, codex = handoff_world(nenv)
    grok(ready(), held=False)
    codex(ready())
    post = signed_in_request(nenv, "grok")
    tried = []
    if when == "at-the-selection":
        deny(nenv)
        real_route = access.route_successor
        monkeypatch.setattr(access, "route_successor", lambda *a, **k: (tried.append(a[4]), real_route(*a, **k))[1])
    else:
        before(monkeypatch, access, "route_successor", lambda: deny(nenv))
        nenv.d.tick()
        assert routed(nenv) == [] and request_state(nenv, post) == "queued" and runs(nenv) == []
        assert deferred(nenv) == [(post["id"], dispatch.BROWSER_DENIED, None)]
        nenv.clock.advance(1)
        grok(ready(), held=False)
        codex(ready())
    nenv.d.tick()
    assert routed(nenv) == [] and tried == [] and assigned(nenv) == []
    [r] = runs(nenv)
    assert r["status"] == "preflight_failed" and "browser policy denied" in r["error"], r
    assert request_state(nenv, post) == "blocked"


@pytest.mark.parametrize("when", ["at-the-selection", "before-the-commit"])
def test_c3_2c_209_2_a_successor_whose_signed_in_browser_is_in_use_is_not_handed_the_request(nenv, monkeypatch,
                                                                                              when):
    """(Sol's review of 20980fe, finding 2) The desk has a run slot free but its signed-in browser is in use (one
    signed-in run per machine). In use at the selection: no handoff, the item waits (`successor_full`, said),
    `route_successor` never called; in use by the commit: nothing written (`successor_busy`). Free again: handed off."""
    grok, desk = two_holders(nenv)
    busy = {"desk": False}
    monkeypatch.setattr(nenv.d, "_signed_in_busy", lambda where: busy.get(where, False))
    tried = []
    if when == "at-the-selection":
        busy["desk"] = True
        real_route = access.route_successor
        monkeypatch.setattr(access, "route_successor", lambda *a, **k: (tried.append(a[4]), real_route(*a, **k))[1])
        word = dispatch.SUCCESSOR_FULL
    else:
        before(monkeypatch, access, "route_successor", lambda: busy.update(desk=True))
        word = "successor_busy"
    post = signed_in_request(nenv, "grok")
    nenv.d.tick()
    assert routed(nenv) == [] and request_state(nenv, post) == "queued" and runs(nenv) == [] and tried == []
    assert deferred(nenv) == [(post["id"], word, None)]
    busy["desk"] = False
    nenv.clock.advance(1)
    desk()
    hi(nenv, "laptop", cap=ready())
    nenv.d.tick()
    assert len(routed(nenv)) == 1 and request_state(nenv, post) == "blocked"


def laptop_signed_in(nenv):
    """The laptop: grok's runner there holds the tenant's sign-in, ready; the hub grant lists that access."""
    nenv.d.config.nodes = {"laptop": GRANT | {"access": [access.browser(ORIGIN)]}}
    hi(nenv, "laptop", cap=ready(), access={"grok": SIGNED_IN})
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])


def bind_desktop(env, post) -> None:
    """A signed-in (desktop) browser requirement FIRST bound to an existing request (none was bound before)."""
    from test_access_routing import URL
    br.bind_request(env.board, env.p["human"], env.sid["human"], post["id"], "grok", URL, execution_context="desktop")


def drifted(nenv, post, charged, node="laptop") -> None:
    """The item deferred for changed requirements: no failure, no block, no record but an `unpublished` one at most,
    nothing charged net, said `requirements_changed` from this pass."""
    held(nenv, post, charged)
    assert not [r for r in runs(nenv) if r["status"] in ("preflight_failed", "spawn_failed")], runs(nenv)
    assert deferred(nenv) == [(post["id"], dispatch.REQUIREMENTS_CHANGED, node)]


@pytest.mark.parametrize("step", ["preflight", "launch"])
def test_c3_2c_bot157_a_requirement_first_bound_before_the_browser_blocker_defers(nenv, monkeypatch, step):
    """(The Codex review bot on #157) A desktop requirement is FIRST bound to grok's request after the pass's decision
    (which saw none, so its signed-in routes name no origin) and before `_browser_blocker` reads it: in the preflight,
    or in `_launch` (after its own requirements check). The blocker must not read the missing cached route as "no
    machine holds it": the item defers (`requirements_changed`), and the next pass launches it on the laptop, which
    holds that sign-in."""
    laptop_signed_in(nenv)
    post = human_post(nenv, ["grok"], body="Install the preview package")
    charged = left(nenv)
    real, calls = nenv.d._browser_blocker, []

    def racing(*a, **k):
        calls.append(1)
        if len(calls) == (1 if step == "preflight" else 2):
            bind_desktop(nenv, post)
        return real(*a, **k)
    monkeypatch.setattr(nenv.d, "_browser_blocker", racing)
    nenv.d.tick()
    drifted(nenv, post, charged)
    monkeypatch.setattr(nenv.d, "_browser_blocker", real)
    nenv.clock.advance(1)
    hi(nenv, "laptop", cap=ready(), access={"grok": SIGNED_IN})
    nenv.d.tick()
    r = one_launch(nenv)
    assert r["browser_access"] == [ORIGIN]


@pytest.mark.parametrize("step", ["preflight", "launch"])
def test_c3_2c_bot157_an_origin_added_before_the_headless_blocker_defers(nenv, monkeypatch, step):
    """(The Codex review bot on #157) A recovery wrapper's signed-in origins CHANGE after the decision (a second
    source, another origin, linked) and before `_headless_blocker` reads them (`_browser_blocker` reads only the
    wrapper's own rows, which carry none): in the preflight, or in `_launch`. The new origin is not in the decision's
    cached routes: the item defers (`requirements_changed`), never a failure."""
    laptop_signed_in(nenv)
    source = signed_in_request(nenv, "grok")
    block(nenv, source)
    wrapper = human_post(nenv, ["grok"], body="Recover the earlier request")
    link(nenv, wrapper["id"], source["id"])
    charged = left(nenv)

    def another_origin():
        other = human_post(nenv, ["grok"], body="Another", browser_requirement={
            "recipient": "grok", "target_url": "https://other.example/x", "execution_context": "desktop"})
        block(nenv, other)
        nenv.board.conn.execute("INSERT INTO board_state(key,value,updated_by,updated_at) VALUES (?,?,?,?)", (
            __import__("agent_comms.recovery", fromlist=["PREFIX"]).PREFIX + f"{wrapper['id']}.2",
            __import__("json").dumps({"sources": [{"post_id": other["id"], "recipient": "grok"}]}), "human",
            nenv.board.now()))
    real, calls = nenv.d._headless_blocker, []

    def racing(*a, **k):
        calls.append(1)
        if len(calls) == (1 if step == "preflight" else 2):
            another_origin()
        return real(*a, **k)
    monkeypatch.setattr(nenv.d, "_headless_blocker", racing)
    nenv.d.tick()
    drifted(nenv, wrapper, charged)
    # (the next pass decides for both origins: no machine holds the second one, so ONE genuine failure, as now)
    monkeypatch.setattr(nenv.d, "_headless_blocker", real)
    nenv.clock.advance(1)
    hi(nenv, "laptop", cap=ready(), access={"grok": SIGNED_IN})
    nenv.d.tick()
    failed = [r for r in runs(nenv) if r["status"] == "preflight_failed"]
    assert len(failed) == 1 and "signed-in desktop browser" in failed[0]["error"], runs(nenv)
    assert request_state(nenv, wrapper) == "blocked" and assigned(nenv) == []


@pytest.mark.parametrize("step", ["preflight", "launch"])
def test_c3_2c_bot157_a_headless_blocker_drift_is_never_a_failure_even_when_it_reverts(nenv, monkeypatch, step):
    """(The STALE ROWS rule on Sol's review of 18e5b89) As above, but the second source is unlinked again before any
    failure write could compare: the headless blocker's own `requirements_changed` defers the item; it is never a
    failure (the settlement's guard alone would find the snapshot equal again and settle a stale failure)."""
    from agent_comms import recovery
    laptop_signed_in(nenv)
    source = signed_in_request(nenv, "grok")
    block(nenv, source)
    wrapper = human_post(nenv, ["grok"], body="Recover the earlier request")
    link(nenv, wrapper["id"], source["id"])
    other = human_post(nenv, ["grok"], body="Another", browser_requirement={
        "recipient": "grok", "target_url": "https://other.example/x", "execution_context": "desktop"})
    block(nenv, other)
    key = recovery.PREFIX + f"{wrapper['id']}.2"
    real, calls = nenv.d._headless_blocker, []

    def racing(*a, **k):
        calls.append(1)
        if len(calls) == (1 if step == "preflight" else 2):
            nenv.board.conn.execute("INSERT INTO board_state(key,value,updated_by,updated_at) VALUES (?,?,?,?)", (
                key, __import__("json").dumps({"sources": [{"post_id": other["id"], "recipient": "grok"}]}),
                "human", nenv.board.now()))
        return real(*a, **k)
    monkeypatch.setattr(nenv.d, "_headless_blocker", racing)
    before(monkeypatch, nenv.d, "_request_failure",
           lambda: nenv.board.conn.execute("DELETE FROM board_state WHERE key = ?", (key,)))
    nenv.d.tick()
    assert [r for r in runs(nenv) if r["status"] in ("preflight_failed", "spawn_failed")] == [], runs(nenv)
    assert request_state(nenv, wrapper) == "queued" and assigned(nenv) == []
    assert deferred(nenv) == [(wrapper["id"], dispatch.REQUIREMENTS_CHANGED, "laptop")], deferred(nenv)


def test_c3_2c_862_1_a_non_desktop_requirement_bound_after_a_generic_choice_defers_then_launches_on_a_capable_node(
        nenv, monkeypatch):
    """(Sol's review of 8627491, finding 1) A plain request; the decision chooses the generic desk (no node could
    attach a browser then: `on_node` False). Just after the decision a headless requirement is bound and the laptop
    says it can attach one. Neither blocker reaches the decision's capability answer with that unseen requirement: the
    item defers (`requirements_changed`); the next pass launches it once on the laptop, with its browser."""
    node(nenv, "desk")
    nenv.d.config.nodes = {"laptop": GRANT, "desk": GRANT}
    hi(nenv, "laptop", cap=ready())
    hi(nenv, "desk", cap=ready())
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = human_post(nenv, ["grok"], body="Browser audit of the About dialog")
    charged = left(nenv)
    from test_dispatch_headless_browser import URL as HEADLESS
    real = nenv.d._decide

    def deciding(*a, **k):
        out = real(*a, **k)
        if not deciding.done:
            deciding.done = True
            assert out.node == "desk" and out.on_node is False, (out.node, out.on_node)
            br.bind_request(nenv.board, nenv.p["human"], nenv.sid["human"], post["id"], "grok", HEADLESS)
            hi(nenv, "laptop", cap=ready(), headless_browser=["grok"])
        return out
    deciding.done = False
    monkeypatch.setattr(nenv.d, "_decide", deciding)
    nenv.d.tick()
    drifted(nenv, post, charged, node="desk")
    nenv.clock.advance(1)
    hi(nenv, "desk", cap=ready())
    hi(nenv, "laptop", cap=ready(), headless_browser=["grok"])
    nenv.d.tick()
    r = one_launch(nenv)
    assert r["headless_browser"] and nodes.run(nenv.board, r["run_id"])["headless_browser"]


def test_c3_2c_862_2_a_requirement_set_that_changes_while_every_origin_is_known_defers(nenv, monkeypatch):
    """(The orchestrator's ruling on the review of 8627491) A recovery wrapper inherits a signed-in requirement on the
    tenant's origin; after the decision a SECOND source on the same origin is linked: every origin is still one the
    decision knew, but the set is not the one it was built for: the item defers (`requirements_changed`); next pass,
    launched once on the laptop."""
    laptop_signed_in(nenv)
    source = signed_in_request(nenv, "grok")
    block(nenv, source)
    wrapper = human_post(nenv, ["grok"], body="Recover the earlier request")
    link(nenv, wrapper["id"], source["id"])
    charged = left(nenv)
    real = nenv.d._decide

    def deciding(*a, **k):
        out = real(*a, **k)
        if not deciding.done:
            deciding.done = True
            second = signed_in_request(nenv, "grok")
            block(nenv, second)
            nenv.board.conn.execute("INSERT INTO board_state(key,value,updated_by,updated_at) VALUES (?,?,?,?)", (
                __import__("agent_comms.recovery", fromlist=["PREFIX"]).PREFIX + f"{wrapper['id']}.2",
                __import__("json").dumps({"sources": [{"post_id": second["id"], "recipient": "grok"}]}), "human",
                nenv.board.now()))
        return out
    deciding.done = False
    monkeypatch.setattr(nenv.d, "_decide", deciding)
    nenv.d.tick()
    drifted(nenv, wrapper, charged)
    nenv.clock.advance(1)
    hi(nenv, "laptop", cap=ready(), access={"grok": SIGNED_IN})
    nenv.d.tick()
    r = one_launch(nenv)
    assert r["browser_access"] == [ORIGIN]


def test_c3_2c_862_3_each_blocker_reads_the_requirements_once_and_uses_only_that_read(nenv, tmp_path, monkeypatch):
    """(Sol's review of 8627491, finding 2) With a decision, each blocker reads the request's execution requirements
    exactly once (`_validated`) and never again: no `requirement`, `request_blocker` or `_headless_origins` read inside
    it, the headless command check included (a local run that would attach the browser server here)."""
    from agent_comms import browser_readiness
    from test_access_routing import hub_checkout
    from test_dispatch_headless_browser import URL as HEADLESS
    hub_checkout(nenv, tmp_path)
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = human_post(nenv, ["grok"], body="Browser audit of the About dialog")
    br.bind_request(nenv.board, nenv.p["human"], nenv.sid["human"], post["id"], "grok", HEADLESS)
    d = nenv.d._decide("grok", PROJECT, nenv.tid, {"post_id": post["id"], "thread_id": nenv.tid})
    assert d.kind == dispatch.LOCAL and d.on_node is None and d.headless, d
    monkeypatch.setattr(nenv.d.config, "headless_browser_for", lambda agent, runtime: True)
    monkeypatch.setattr(dispatch, "codex_config_conflict", lambda env: None)
    seen: list[str] = []
    inside: list[int] = []      # (the reads that make up the one read are not counted again)

    def spy(owner, name):
        real = getattr(owner, name)

        def call(*a, **k):
            if not inside:
                seen.append(name)
            inside.append(1)
            try:
                return real(*a, **k)
            finally:
                inside.pop()
        monkeypatch.setattr(owner, name, call)
    for owner, name in ((nenv.d, "_requirement_snapshot"), (nenv.d, "_execution_browser_requirements"),
                        (nenv.d, "_headless_origins"), (browser_readiness, "requirement"),
                        (browser_readiness, "request_blocker")):
        spy(owner, name)
    assert nenv.d._browser_blocker(post["id"], "grok", decision=d) is None
    assert seen == ["_requirement_snapshot"], seen
    seen.clear()
    assert nenv.d._headless_blocker("grok", nenv.tid, [post["id"]], decision=d) is None
    assert seen == ["_requirement_snapshot"], seen


@pytest.mark.parametrize("change", ["removed", "added-same-origin", "appeared", "denied"])
def test_c3_2c_09d_the_thread_fallback_changing_after_the_decision_defers_at_the_blocker(nenv, tmp_path, monkeypatch,
                                                                                        change):
    """(Sol's review of 09db6b6) codex runs here (a local checkout, a headless browser for its runner, the browser
    command MISSING on this machine). codex's request R binds no browser target; an unrelated, blocked request U of
    codex in the thread supplies the thread fallback the decision's headless origins come from. Between the decision
    and the blockers that fallback changes: U finishes (Sol's case), a second request on the same origin appears, a
    fallback appears where there was none, or U's origin is denied. The blocker's one read differs from the decision's
    and R defers (`requirements_changed`, at the blocker, before the reservation); next pass R runs or fails for its
    OWN reasons: with no fallback left (finished, denied) it runs, never failing for the missing command; with one
    still there (both added cases) it fails, once, for that command."""
    from test_access_routing import hub_checkout
    from test_dispatch_headless_browser import URL as HEADLESS, ORIGIN as HEADLESS_ORIGIN
    hub_checkout(nenv, tmp_path)
    nenv.d.supervised_runs = True
    allow(nenv, agents=["codex"])
    monkeypatch.setattr(nenv.d.config, "headless_browser_for", lambda agent, runtime: agent == "codex")
    monkeypatch.setattr(dispatch, "codex_config_conflict", lambda env: None)
    command = nenv.d.config.headless_browser.command
    monkeypatch.setattr(dispatch.shutil, "which", lambda exe, **kw: None if exe == command else "/fake/" + exe)

    def unrelated(body):
        u = human_post(nenv, ["codex"], body=body)
        br.bind_request(nenv.board, nenv.p["human"], nenv.sid["human"], u["id"], "codex", HEADLESS)
        block(nenv, u, recipient="codex")
        return u
    u = unrelated("An earlier browser audit") if change != "appeared" else None
    post = human_post(nenv, ["codex"], body="Plain code task")
    charged = left(nenv)
    said: list = []
    real_blocker = nenv.d._browser_blocker
    monkeypatch.setattr(nenv.d, "_browser_blocker", lambda *a, **k: (said.append(real_blocker(*a, **k)), said[-1])[1])
    real = nenv.d._decide

    def deciding(*a, **k):
        out = real(*a, **k)
        if not deciding.done:
            deciding.done = True
            assert out.headless == ([] if change == "appeared" else [HEADLESS_ORIGIN]), out.headless
            if change == "removed":     # (U finishes: its row as a finished request leaves it, under the write fence)
                from agent_comms import db
                with db.write_tx(nenv.board.conn) as c:
                    c.execute("UPDATE request_progress SET state='finished' WHERE post_id=?", (u["id"],))
            elif change in ("added-same-origin", "appeared"):
                unrelated("Another browser audit")
            else:
                nenv.board.conn.execute(
                    "INSERT INTO browser_permission_gates(project,origin,denied,epoch,reason,created_by) "
                    "VALUES (?,?,1,1,?,?)", (PROJECT, HEADLESS_ORIGIN, "denied by policy", "human"))
        return out
    deciding.done = False
    monkeypatch.setattr(nenv.d, "_decide", deciding)
    nenv.d.tick()
    assert dispatch.REQUIREMENTS_CHANGED in said, said
    assert request_state(nenv, post) == "queued" and left(nenv) == charged and assigned(nenv) == []
    assert not [r for r in runs(nenv) if r["status"] in ("preflight_failed", "spawn_failed")], runs(nenv)
    assert deferred(nenv) == [(post["id"], dispatch.REQUIREMENTS_CHANGED, None)]
    nenv.clock.advance(1)
    nenv.d.tick()
    mine = [r for r in runs(nenv) if post["id"] in (r.get("request_ids") or [])]
    if change in ("removed", "denied"):
        [r] = mine
        assert r["status"] == "running" and not r.get("headless_browser"), r
        assert len(nenv.spawner.calls) == 1
    else:
        [r] = mine
        assert r["status"] == "preflight_failed" and "headless browser command" in r["error"], r
        assert request_state(nenv, post) == "blocked"


def same_origin_drift(nenv, target_id: int, n: int = 2) -> None:
    """A recovery lineage that adds a SECOND requirement on the tenant's origin to `target_id` (blocked, so not due
    itself): the origin lists stay what they were; the requirement set does not."""
    import json
    from agent_comms import recovery
    other = signed_in_request(nenv, "grok")
    block(nenv, other)
    nenv.board.conn.execute("INSERT INTO board_state(key,value,updated_by,updated_at) VALUES (?,?,?,?)",
                            (recovery.PREFIX + f"{target_id}.{n}",
                             json.dumps({"sources": [{"post_id": other["id"], "recipient": "grok"}]}), "human",
                             nenv.board.now()))


@pytest.mark.parametrize("write", ["launch", "reservation", "publication", "handoff"])
def test_c3_2c_P_same_origin_lineage_drift_just_before_each_write_defers(nenv, monkeypatch, write):
    """(Structure P, Sol's condition 3) A second requirement on an origin the decision already knew is linked just
    before `_launch`'s own check, the reservation, the marked publication, or the handoff's transaction. Each compares
    the whole requirement set through the one comparison (an origin-list comparison would pass): nothing is written
    (no assignment, no successor, nothing charged net), the item defers (`requirements_changed`), and the next pass
    launches it once (or hands it off once)."""
    if write == "handoff":
        grok, codex = handoff_world(nenv)
        grok(ready(), held=False)
        codex(ready())
        target = signed_in_request(nenv, "grok")
        post = target
        before(monkeypatch, access, "route_successor", lambda: same_origin_drift(nenv, target["id"]))
    else:
        laptop_signed_in(nenv)
        source = signed_in_request(nenv, "grok")
        block(nenv, source)
        post = human_post(nenv, ["grok"], body="Recover the earlier request")
        link(nenv, post["id"], source["id"])
        drift = lambda: same_origin_drift(nenv, post["id"])  # noqa: E731
        if write == "launch":
            after_reservation(monkeypatch, nenv, drift)
        elif write == "reservation":
            before(monkeypatch, nenv.board, "reserve_dispatch_launch", drift)
        else:
            before(monkeypatch, nodes, "assign", drift)
    charged = left(nenv)
    nenv.d.tick()
    held(nenv, post, charged)
    assert deferred(nenv) == [(post["id"], dispatch.REQUIREMENTS_CHANGED,
                               None if write == "handoff" else "laptop")], deferred(nenv)
    nenv.clock.advance(1)
    if write == "handoff":
        grok(ready(), held=False)
        codex(ready())
        nenv.d.tick()
        assert len(routed(nenv)) == 1 and request_state(nenv, post) == "blocked"
        return
    hi(nenv, "laptop", cap=ready(), access={"grok": SIGNED_IN})
    nenv.d.tick()
    r = one_launch(nenv)
    assert r["browser_access"] == [ORIGIN]


def test_c3_2c_P_drift_just_before_the_terminal_preflight_failure_writes_no_stale_failure(nenv, monkeypatch):
    """(Structure P, point 5) grok's signed-in request has no route anywhere: a genuine preflight failure. Just before
    the write that blocks it, its requirements change (a same-origin lineage source). The guarded write finds the
    snapshot changed: no `preflight_failed` record, no block; the item defers. Next pass, decided afresh and still
    without a route: ONE genuine failure."""
    nenv.d.config.nodes = {"laptop": GRANT}
    hi(nenv, "laptop", cap=ready())
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = signed_in_request(nenv, "grok")
    before(monkeypatch, nenv.d, "_request_failure", lambda: same_origin_drift(nenv, post["id"]))
    nenv.d.tick()
    assert runs(nenv) == [] and request_state(nenv, post) == "queued"
    assert deferred(nenv) == [(post["id"], dispatch.REQUIREMENTS_CHANGED, None)]
    nenv.clock.advance(1)
    hi(nenv, "laptop", cap=ready())
    nenv.d.tick()
    [r] = runs(nenv)
    assert r["status"] == "preflight_failed" and "signed-in desktop browser" in r["error"], r
    assert request_state(nenv, post) == "blocked"


def test_c3_2c_P_drift_just_before_the_retry_requeue_requeues_nothing(nenv, monkeypatch):
    """(Structure P, point 5) A request the dispatcher blocked at preflight now passes (the laptop holds grok's sign-in,
    ready); just before the requeue commits, its requirements change (a same-origin lineage source). The guarded requeue
    finds the snapshot changed and requeues nothing (it stays blocked); the next retry, decided afresh, requeues it,
    and it is launched once on the laptop."""
    nenv.d.config.nodes = {"laptop": GRANT | {"access": [access.browser(ORIGIN)]}}
    hi(nenv, "laptop", cap=ready())
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = signed_in_request(nenv, "grok")
    nenv.d.tick()
    assert request_state(nenv, post) == "blocked"
    before(monkeypatch, nenv.d, "_requeue_preflight_block", lambda: same_origin_drift(nenv, post["id"]))
    nenv.clock.advance(dispatch.Dispatcher.PREFLIGHT_RETRY_SECONDS + 1)
    hi(nenv, "laptop", cap=ready(), access={"grok": SIGNED_IN})
    nenv.d.tick()
    assert request_state(nenv, post) == "blocked", "nothing requeued on a stale clean result"
    nenv.clock.advance(dispatch.Dispatcher.PREFLIGHT_RETRY_SECONDS + 1)
    hi(nenv, "laptop", cap=ready(), access={"grok": SIGNED_IN})
    nenv.d.tick()
    nenv.d.tick()
    [r] = [r for r in runs(nenv) if r["status"] != "preflight_failed"]
    assert r["node"] == "laptop" and r["browser_access"] == [ORIGIN] and r.get("supervised") is True


def no_route_world(nenv):
    """Key on; grok's signed-in request has no route anywhere: a genuine preflight failure."""
    nenv.d.config.nodes = {"laptop": GRANT}
    hi(nenv, "laptop", cap=ready())
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    return signed_in_request(nenv, "grok")


def failure_record(nenv, post) -> list[dict]:
    return [r for r in runs(nenv) if r["status"] == "preflight_failed" and post["id"] in r["request_ids"]]


def test_c3_2c_31b_drift_after_the_block_commit_finds_the_failure_record_already_written(nenv, monkeypatch):
    """(Sol's review of 31b598b, finding 1) The key-on terminal preflight failure: the comparison, the
    `preflight_failed` record and the block are ONE write transaction. Drift landing where the block's transaction
    used to end and the record's begin (right after `_request_failure` returns) finds both already committed, and no
    later write follows it (the record is the one written under the comparison)."""
    post = no_route_world(nenv)
    real, seen = nenv.d._request_failure, {}

    def racing(*a, **k):
        out = real(*a, **k)
        seen["record"] = failure_record(nenv, post)
        seen["state"] = request_state(nenv, post)
        same_origin_drift(nenv, post["id"])
        monkeypatch.setattr(nenv.d, "_record", lambda *a, **k: seen.setdefault("later", True))
        return out
    monkeypatch.setattr(nenv.d, "_request_failure", racing)
    nenv.d.tick()
    assert len(seen["record"]) == 1 and seen["state"] == "blocked", seen
    assert "later" not in seen, "no record written after the block's transaction"


def test_c3_2c_31b_a_crash_inside_the_terminal_failure_leaves_neither_record_nor_block(nenv, monkeypatch):
    """(Sol's review of 31b598b, finding 1) A crash while the failure record is written: the block is rolled back
    with it (on 31b598b the block had already committed: a blocked request with no `preflight_failed` record)."""
    post = no_route_world(nenv)
    real = nenv.d._put

    def crashing(c, key, value):
        if isinstance(value, dict) and value.get("status") == "preflight_failed":
            raise RuntimeError("crash")
        return real(c, key, value)
    monkeypatch.setattr(nenv.d, "_put", crashing)
    with pytest.raises(RuntimeError):
        nenv.d.tick()
    assert failure_record(nenv, post) == [] and request_state(nenv, post) == "queued"


def test_c3_2c_31b_key_off_the_terminal_failure_records_then_blocks_in_two_transactions(nenv, monkeypatch):
    """(Sol's review of 31b598b, rule A) Key off: c648b33's two writes, in its order and its transactions: `_record`
    (the `preflight_failed` record), then `_request_failure` (the block) with no guard and no record."""
    nenv.d.config.nodes = {"laptop": GRANT}
    hi(nenv, "laptop", cap=ready())
    allow(nenv, agents=["grok"])
    post = signed_in_request(nenv, "grok")
    calls = []
    for name in ("_record", "_request_failure"):
        real = getattr(nenv.d, name)

        def call(*a, _name=name, _real=real, **k):
            calls.append((_name, sorted(k)))
            return _real(*a, **k)
        monkeypatch.setattr(nenv.d, name, call)
    nenv.d.tick()
    assert calls == [("_record", []), ("_request_failure", [])], calls
    assert len(failure_record(nenv, post)) == 1 and request_state(nenv, post) == "blocked"


def test_c3_2c_31b_a_denial_just_before_the_retry_requeue_requeues_nothing(nenv, monkeypatch):
    """(Sol's review of 31b598b, finding 2) A request blocked at preflight now passes (the laptop holds grok's
    sign-in); just before the requeue commits, its origin is denied by policy. The requirement set and the headless
    origins are unchanged (the comparison is equal), but the denial is checked against the same snapshot: nothing
    requeued, no retry spent, the block stays, nothing launched."""
    nenv.d.config.nodes = {"laptop": GRANT | {"access": [access.browser(ORIGIN)]}}
    hi(nenv, "laptop", cap=ready())
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = signed_in_request(nenv, "grok")
    nenv.d.tick()
    assert request_state(nenv, post) == "blocked"
    compared = []
    real_matches = dispatch.Decision.matches
    monkeypatch.setattr(dispatch.Decision, "matches", lambda self, snap: compared.append(
        real_matches(self, snap)) or compared[-1])
    before(monkeypatch, nenv.d, "_requeue_preflight_block", lambda: deny(nenv))
    nenv.clock.advance(dispatch.Dispatcher.PREFLIGHT_RETRY_SECONDS + 1)
    hi(nenv, "laptop", cap=ready(), access={"grok": SIGNED_IN})
    nenv.d.tick()
    assert compared and compared[-1] is True, "the comparison is equal"
    assert request_state(nenv, post) == "blocked"
    assert nenv.board.conn.execute("SELECT 1 FROM board_state WHERE key = ?", (
        f"{dispatch.Dispatcher.PREFLIGHT_RETRY_PREFIX}{post['id']}.grok",)).fetchone() is None, "no retry spent"
    assert [r["status"] for r in runs(nenv)] == ["preflight_failed"]


def test_c3_2c_31b_drift_just_before_a_failed_start_settles_nothing(nenv, monkeypatch):
    """(Sol's review of 31b598b, point C) The key-on failed start (`spawn_failed`, before any publication) is one
    guarded transaction as the failed preflight is: its requirements change (a same-origin lineage source), then the
    start fails. No block, no `spawn_failed` record; given back and deferred (`requirements_changed`); the next pass
    launches it once."""
    laptop_signed_in(nenv)
    source = signed_in_request(nenv, "grok")
    block(nenv, source)
    post = human_post(nenv, ["grok"], body="Recover the earlier request")
    link(nenv, post["id"], source["id"])
    real, state = nodes.assign, {"done": False}

    def failing(*a, **k):
        if not state["done"]:
            state["done"] = True
            same_origin_drift(nenv, post["id"])
            raise RuntimeError("the start failed")
        return real(*a, **k)
    monkeypatch.setattr(nodes, "assign", failing)
    charged = left(nenv)
    nenv.d.tick()
    held(nenv, post, charged)
    assert [r["status"] for r in runs(nenv)] == ["unpublished"]
    assert deferred(nenv) == [(post["id"], dispatch.REQUIREMENTS_CHANGED, "laptop")], deferred(nenv)
    nenv.clock.advance(1)
    hi(nenv, "laptop", cap=ready(), access={"grok": SIGNED_IN})
    nenv.d.tick()
    r = one_launch(nenv)
    assert r["browser_access"] == [ORIGIN]


def test_c3_2c_31b_a_blockers_drift_is_never_a_failure_even_when_it_reverts(nenv, monkeypatch):
    """(The STALE ROWS rule on Sol's review of 31b598b) A blocker meets a requirement the decision never saw (a
    same-origin lineage source linked just before it); the link is gone again before any failure write could compare.
    The blocker's `requirements_changed` defers the item in the pass: it is never a preflight failure (the terminal
    guard alone would find the snapshot equal again and write `preflight_failed: requirements_changed`)."""
    from agent_comms import recovery
    laptop_signed_in(nenv)
    source = signed_in_request(nenv, "grok")
    block(nenv, source)
    post = human_post(nenv, ["grok"], body="Recover the earlier request")
    link(nenv, post["id"], source["id"])
    before(monkeypatch, nenv.d, "_browser_blocker", lambda: same_origin_drift(nenv, post["id"]))
    before(monkeypatch, nenv.d, "_request_failure", lambda: nenv.board.conn.execute(
        "DELETE FROM board_state WHERE key = ?", (recovery.PREFIX + f"{post['id']}.2",)))
    charged = left(nenv)
    nenv.d.tick()
    assert [r for r in runs(nenv) if r["status"] == "preflight_failed"] == []
    held(nenv, post, charged)
    assert deferred(nenv) == [(post["id"], dispatch.REQUIREMENTS_CHANGED, "laptop")], deferred(nenv)


def undeny(env, origin=ORIGIN) -> None:
    """The policy denial of `origin` lifted again (its gate row gone)."""
    env.board.conn.execute("DELETE FROM browser_permission_gates WHERE project = ? AND origin = ?", (PROJECT, origin))


def request_reason(env, post, recipient="grok") -> str:
    return env.board.conn.execute("SELECT reason FROM request_progress WHERE post_id = ? AND recipient = ?",
                                  (post["id"], recipient)).fetchone()["reason"] or ""


@pytest.mark.parametrize("case", ["cleared", "cleared-at-the-headless-blocker", "holds"])
def test_c3_2c_18e_a_failed_start_for_a_denial_settles_only_while_the_denial_holds(nenv, monkeypatch, case):
    """(Sol's review of 18e5b89) grok's signed-in request is reserved for the laptop; its origin is denied by policy
    right after the reservation (or between `_launch`'s two blockers), so a blocker fails the start (a `Denied`
    cause). Cleared before the settlement's write lock (the requirement snapshot unchanged): no `spawn_failed`, not
    blocked, given back and deferred (`denial_cleared`), and one fresh decision launches it on a later pass. Still
    denied: it settles once, as now (`spawn_failed`, blocked as `Runner failed to start`)."""
    laptop_signed_in(nenv)
    post = signed_in_request(nenv, "grok")
    if case == "cleared-at-the-headless-blocker":
        after_reservation(monkeypatch, nenv, lambda: before(monkeypatch, nenv.d, "_headless_blocker",
                                                            lambda: deny(nenv)))
    else:
        after_reservation(monkeypatch, nenv, lambda: deny(nenv))
    if case != "holds":
        before(monkeypatch, nenv.d, "_request_failure", lambda: undeny(nenv))
    charged = left(nenv)
    nenv.d.tick()
    if case == "holds":
        assert [r["status"] for r in runs(nenv)] == ["spawn_failed"]
        assert request_state(nenv, post) == "blocked" and request_reason(nenv, post).startswith(
            "Runner failed to start")
        assert pending(nenv) == [] and assigned(nenv) == []
        return
    held(nenv, post, charged)
    assert [r["status"] for r in runs(nenv)] == ["unpublished"]
    assert deferred(nenv) == [(post["id"], dispatch.DENIAL_CLEARED, "laptop")], deferred(nenv)
    nenv.clock.advance(1)
    hi(nenv, "laptop", cap=ready(), access={"grok": SIGNED_IN})
    nenv.d.tick()
    assert one_launch(nenv)["browser_access"] == [ORIGIN]


def test_c3_2c_18e_a_genuine_spawn_error_settles_as_now(nenv, monkeypatch):
    """(Sol's review of 18e5b89) A start that fails for no live cause (the publication step raises): `spawn_failed`
    and the block, once, as now."""
    laptop_signed_in(nenv)
    post = signed_in_request(nenv, "grok")

    def failing(*a, **k):
        raise RuntimeError("the start failed")
    monkeypatch.setattr(nodes, "assign", failing)
    nenv.d.tick()
    assert [r["status"] for r in runs(nenv)] == ["spawn_failed"]
    assert request_state(nenv, post) == "blocked" and request_reason(nenv, post).startswith("Runner failed to start")
    assert pending(nenv) == []


def test_c3_2c_18e_a_preflight_denial_cleared_before_its_write_is_recovered_by_the_retry(nenv, monkeypatch):
    """(Sol's review of 18e5b89, the mirror) grok's signed-in request fails preflight for a denial of its origin;
    the denial is lifted just before the failure's write. The write still blocks it (`Preflight failed: ...`, as for
    a denial lifted just after it), and that block is the preflight retry's to recover by itself: on its next pass
    (decided afresh) it is requeued and launched once on the laptop."""
    laptop_signed_in(nenv)
    post = signed_in_request(nenv, "grok")
    deny(nenv)
    before(monkeypatch, nenv.d, "_request_failure", lambda: undeny(nenv))
    nenv.d.tick()
    assert request_state(nenv, post) == "blocked" and request_reason(nenv, post).startswith("Preflight failed: ")
    nenv.clock.advance(dispatch.Dispatcher.PREFLIGHT_RETRY_SECONDS + 1)
    hi(nenv, "laptop", cap=ready(), access={"grok": SIGNED_IN})
    nenv.d.tick()
    [r] = [r for r in runs(nenv) if r["status"] != "preflight_failed"]
    assert r["node"] == "laptop" and r["browser_access"] == [ORIGIN] and r.get("supervised") is True


def test_c3_2c_bot157_a_launch_browser_blocker_drift_is_never_a_failed_start_even_when_it_reverts(nenv, monkeypatch):
    """(The browser twin of the headless pin; the STALE ROWS rule on 1df5604) A same-origin lineage source is linked
    just before `_launch`'s browser blocker (after `_launch`'s own check) and unlinked again before the failed start's
    settlement could compare. The blocker's `requirements_changed` is given back (`RouteChanged`): never a failed
    start (the settlement's guard alone would find the snapshot equal again and write `spawn_failed`)."""
    from agent_comms import recovery
    laptop_signed_in(nenv)
    source = signed_in_request(nenv, "grok")
    block(nenv, source)
    post = human_post(nenv, ["grok"], body="Recover the earlier request")
    link(nenv, post["id"], source["id"])
    real, calls = nenv.d._browser_blocker, []

    def racing(*a, **k):
        calls.append(1)
        if len(calls) == 2:     # (the first is the preflight's, before the reservation; the second is `_launch`'s)
            same_origin_drift(nenv, post["id"])
        return real(*a, **k)
    monkeypatch.setattr(nenv.d, "_browser_blocker", racing)
    before(monkeypatch, nenv.d, "_request_failure", lambda: nenv.board.conn.execute(
        "DELETE FROM board_state WHERE key = ?", (recovery.PREFIX + f"{post['id']}.2",)))
    charged = left(nenv)
    nenv.d.tick()
    assert len(calls) == 2, "the drift landed at the launch's browser blocker"
    assert [r for r in runs(nenv) if r["status"] == "spawn_failed"] == [], runs(nenv)
    held(nenv, post, charged)
    assert deferred(nenv) == [(post["id"], dispatch.REQUIREMENTS_CHANGED, "laptop")], deferred(nenv)


def test_c3_2c_followup_a_local_run_deferred_at_launch_says_it_waits_here_with_its_typed_reason(
        nenv, tmp_path, monkeypatch, caplog):
    """(Follow-up to #157, item B) codex runs on this machine (the hub's checkout); a headless requirement is bound
    just before `_launch`'s browser blocker, so the launch is given back (`requirements_changed`). Its log line says the
    run waits on this machine, with the typed reason, and names no node ("node None" was said before); no request
    text, no exception message."""
    import logging
    from test_access_routing import hub_checkout
    from test_dispatch_headless_browser import URL as HEADLESS
    hub_checkout(nenv, tmp_path)
    nenv.d.supervised_runs = True
    allow(nenv, agents=["codex"])
    post = human_post(nenv, ["codex"], body="Plain code task")
    charged = left(nenv)
    real, calls = nenv.d._browser_blocker, []

    def racing(*a, **k):
        calls.append(1)
        if len(calls) == 2:     # (the first is the preflight's; the second is `_launch`'s)
            br.bind_request(nenv.board, nenv.p["human"], nenv.sid["human"], post["id"], "codex", HEADLESS)
        return real(*a, **k)
    monkeypatch.setattr(nenv.d, "_browser_blocker", racing)
    caplog.set_level(logging.INFO, logger="agent_comms")
    nenv.d.tick()
    assert len(calls) == 2 and nenv.spawner.calls == [] and left(nenv) == charged
    assert deferred(nenv) == [(post["id"], dispatch.REQUIREMENTS_CHANGED, None)]
    said = [r.getMessage() for r in caplog.records if "it waits" in r.getMessage() and "run " in r.getMessage()]
    [run_id] = [r["run_id"] for r in runs(nenv) if r["status"] == "unpublished"]
    assert said == [f"not starting run {run_id} on this machine this pass ({dispatch.REQUIREMENTS_CHANGED}); it "
                    "waits"], said
    assert not [m for m in (r.getMessage() for r in caplog.records) if "node None" in m or "Plain code" in m]


def test_c3_2c_P_every_key_on_comparison_site_calls_the_one_comparison():
    """(Structure P, Sol's condition 4) The validation points ask `Decision.matches` and nothing else: the blockers'
    `_validated`, the reservation's and publication's `_route_check`, the handoff's `_handoff_check`, `_launch`'s own
    check, the terminal preflight failure (`_launch_due`) and the retry requeue; the origin-only comparisons are gone.
    (Follow-up to #157) An INVENTORY, not a containment check: every `.matches(` call in dispatch.py by its qualified
    scope (a nested function counts apart from the one it is in: `_launch`'s own check and its settlement guard
    `_launch.still` separately), with its count. Dropping one call (`_launch`'s first comparison, say) fails here even
    while another call of it remains in the same method; the scenario tests stay the behavioural proof."""
    import ast
    import inspect
    from pathlib import Path

    def inventory(node, scope=()):
        for child in ast.iter_child_nodes(node):
            inner = scope + (child.name,) if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef,
                                                                 ast.ClassDef)) else scope
            if (isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                    and child.func.attr == "matches"):
                yield ".".join(scope)
            yield from inventory(child, inner)
    calls: dict[str, int] = {}
    for where in inventory(ast.parse(Path(dispatch.__file__).read_text())):
        calls[where] = calls.get(where, 0) + 1
    assert calls == {
        "Dispatcher._retry_preflight_blocks": 1,    # the retry requeue's guard
        "Dispatcher._launch_due": 1,                # the terminal preflight failure's guard
        "Dispatcher._route_check": 1,               # the reservation's and the publication's check
        "Dispatcher._handoff_check.check": 1,       # the handoff's revalidation, in its transaction
        "Dispatcher._validated": 1,                 # the blockers' one read
        "Dispatcher._launch": 1,                    # `_launch`'s own check, first
        "Dispatcher._launch.still": 1,              # the failed start's settlement guard
    }, calls
    src = {n: inspect.getsource(getattr(dispatch.Dispatcher, n)) for n in (
        "_validated", "_route_check", "_handoff_check", "_launch", "_launch_due", "_retry_preflight_blocks")}
    for name in ("_route_check", "_handoff_check"):
        assert "_route_inputs(" not in src[name] and "_signed_in_origins(" not in src[name], name
        assert "_denied(" not in src[name] and "_denied_in(" in src[name], name
    assert "_denied_in(snap)" in src["_retry_preflight_blocks"]     # (Sol's review of 31b598b, finding 2)
    assert not hasattr(dispatch.Dispatcher, "_denied")
    matches = inspect.getsource(dispatch.Decision.matches)
    assert "requirement_keys(snap.own)" in matches and "requirement_keys(snap.fallback)" in matches


@pytest.mark.parametrize("scenario", ["launch", "plain", "handoff", "terminal-failure", "retry"])
def test_c3_2c_P_a_key_on_pass_reads_requirements_only_through_the_snapshot(nenv, monkeypatch, scenario):
    """(Structure P, Sol's condition 4) During a key-on pass (`_launch_due`, `_retry_preflight_blocks`) no requirement
    is read except inside `_requirement_snapshot`: no `_execution_browser_requirements`, `browser_readiness.requirement`,
    `_signed_in_origins`, `_headless_origins` or `_route_inputs` call outside it. Over a signed-in launch on the laptop,
    a handoff, a terminal preflight failure and a retry requeue."""
    from agent_comms import browser_readiness
    if scenario == "handoff":
        grok, codex = handoff_world(nenv)
        grok(ready(), held=False)
        codex(ready())
        signed_in_request(nenv, "grok")
    elif scenario == "launch":
        laptop_signed_in(nenv)
        signed_in_request(nenv, "grok")
    elif scenario == "plain":       # (a node run with no browser target: `_launch`'s remote branch asks requirements)
        laptop_signed_in(nenv)
        human_post(nenv, ["grok"])
    else:
        nenv.d.config.nodes = {"laptop": GRANT | {"access": [access.browser(ORIGIN)]}}
        hi(nenv, "laptop", cap=ready())
        nenv.d.supervised_runs = True
        allow(nenv, agents=["grok"])
        signed_in_request(nenv, "grok")
        if scenario == "retry":
            nenv.d.tick()   # (blocked at preflight first: no sign-in anywhere)
            nenv.clock.advance(dispatch.Dispatcher.PREFLIGHT_RETRY_SECONDS + 1)
            hi(nenv, "laptop", cap=ready(), access={"grok": SIGNED_IN})
    outside: list[str] = []
    state = {"pass": 0, "snapshot": 0}

    def wrap(owner, name, kind):
        real = getattr(owner, name)

        def call(*a, **k):
            if kind == "pass":
                state["pass"] += 1
            elif kind == "snapshot":
                state["snapshot"] += 1
            elif state["pass"] and not state["snapshot"]:
                outside.append(name)
            try:
                return real(*a, **k)
            finally:
                if kind == "pass":
                    state["pass"] -= 1
                elif kind == "snapshot":
                    state["snapshot"] -= 1
        monkeypatch.setattr(owner, name, call)
    wrap(nenv.d, "_launch_due", "pass")
    wrap(nenv.d, "_retry_preflight_blocks", "pass")
    wrap(nenv.d, "_requirement_snapshot", "snapshot")
    for owner, name in ((nenv.d, "_execution_browser_requirements"), (nenv.d, "_signed_in_origins"),
                        (nenv.d, "_headless_origins"), (nenv.d, "_route_inputs"),
                        (browser_readiness, "requirement")):
        wrap(owner, name, "read")
    nenv.d.tick()
    assert outside == [], outside
    if scenario in ("launch", "plain"):
        assert [r["node"] for r in runs(nenv)] == ["laptop"]
    elif scenario == "handoff":
        assert [r["status"] for r in runs(nenv)] == ["routed"]
    elif scenario == "terminal-failure":
        assert [r["status"] for r in runs(nenv)] == ["preflight_failed"]
    else:   # (requeued by the retry, then launched in the same tick: the retry runs before the launch pass)
        assert sorted(r["status"] for r in runs(nenv)) == ["preflight_failed", "running"]
        assert [r["node"] for r in runs(nenv) if r["status"] == "running"] == ["laptop"]


def test_c3_2c_P_key_off_headless_origins_reads_the_project_then_the_requirements(nenv, monkeypatch):
    """(Structure P, point 6) `_headless_origins` keeps c648b33's read order: the thread's project first, then the
    request's requirements (main's code read the project before the requirements' comprehension)."""
    allow(nenv, agents=["grok"])
    post = human_post(nenv, ["grok"])
    order: list[str] = []
    real_row, real_reqs = nenv.board._thread_row, nenv.d._execution_browser_requirements
    monkeypatch.setattr(nenv.board, "_thread_row", lambda *a, **k: (order.append("project"), real_row(*a, **k))[1])
    monkeypatch.setattr(nenv.d, "_execution_browser_requirements",
                        lambda *a, **k: (order.append("requirements"), real_reqs(*a, **k))[1])
    nenv.d._headless_origins("grok", nenv.tid, [post["id"]])
    assert order[:2] == ["project", "requirements"], order


def test_c3_2c_bot157_an_unchanged_requirement_with_no_route_still_fails_as_now(nenv):
    """The control: a signed-in requirement bound from the start, unchanged, that no machine holds (and no other agent
    either) fails its preflight exactly as before, blocked with the blocker's sentence; nothing is deferred."""
    nenv.d.config.nodes = {"laptop": GRANT}
    hi(nenv, "laptop", cap=ready())
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = signed_in_request(nenv, "grok")
    nenv.d.tick()
    [r] = runs(nenv)
    assert r["status"] == "preflight_failed" and "signed-in desktop browser" in r["error"], r
    assert request_state(nenv, post) == "blocked" and deferred(nenv) == []


def test_c3_2c_e21_5_requirements_changed_after_the_reservation_are_said_that_pass(nenv, monkeypatch):
    """(Sol's review of e21d9c4, finding 5) A browser requirement bound after the reservation and before `_launch`'s
    first check: the launch refunded, the trigger kept, and `requirements_changed` said from that pass."""
    hi(nenv, "laptop", cap=ready(), headless_browser=["grok"])
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = human_post(nenv, ["grok"], body="Browser audit of the About dialog")
    charged = left(nenv)
    from test_dispatch_headless_browser import URL as HEADLESS
    after_reservation(monkeypatch, nenv, lambda: br.bind_request(nenv.board, nenv.p["human"], nenv.sid["human"],
                                                                post["id"], "grok", HEADLESS))
    nenv.d.tick()
    held(nenv, post, charged)
    assert runs(nenv) == [] and deferred(nenv) == [(post["id"], dispatch.REQUIREMENTS_CHANGED, "laptop")]


# ---------------------------------------------------------------- the waiting reason on the first refused pass


def test_c3_2c_d_the_waiting_reason_shows_on_the_first_refused_pass(nenv, monkeypatch, capsys):
    """(Carried item c) The reservation refuses because the decision's node is no longer ready: `waiting_runs` and
    `board dispatch list` say so after THAT pass, not one pass late."""
    hi(nenv, "laptop", cap=ready())
    nenv.d.supervised_runs = True
    allow(nenv, agents=["grok"])
    post = human_post(nenv, ["grok"])
    before(monkeypatch, nenv.board, "reserve_dispatch_launch", lambda: hi(nenv, "laptop", cap=None))
    nenv.d.tick()
    [w] = dispatch.waiting_runs(nenv.board, nenv.p["human"])
    assert w["post_id"] == post["id"] and w["nodes"] == {"laptop": nodes.NOT_ADVERTISED}
    from agent_comms import cli
    from test_c3_2c_c_release import _cli
    _cli(nenv, monkeypatch, nenv.tokens["human"])
    cli.main(["dispatch", "list"])
    assert f"node laptop {nodes.NOT_ADVERTISED}" in capsys.readouterr().out


# ---------------------------------------------------------------- key-off parity


def test_c3_2c_d_key_off_every_touched_path_is_called_and_writes_as_on_main(nenv, monkeypatch):
    """With the dispatcher's key off: no decision is made; every routing step is called exactly as on c648b33 (no
    `decision` keyword reaches any of them), the handoff without a revalidation, the publication without a check; a
    node run and a signed-in request handed to codex go as before (an ordinary, unmarked run; one successor)."""
    called: dict[str, int] = {}
    for name in ("_preflight", "_browser_blocker", "_headless_blocker", "_route_by_access", "_launch_check",
                 "_destination", "_launch"):
        real = getattr(nenv.d, name)

        def strict(*a, _r=real, _n=name, **k):
            assert "decision" not in k, _n
            called[_n] = called.get(_n, 0) + 1
            return _r(*a, **k)
        monkeypatch.setattr(nenv.d, name, strict)
    monkeypatch.setattr(nenv.d, "_decide", lambda *a, **k: pytest.fail("a decision with the key off"))
    real_assign, real_route = nodes.assign, access.route_successor

    def assign(*a, **k):
        assert "check" not in k
        return real_assign(*a, **k)

    def route(*a, **k):
        assert "revalidate" not in k
        return real_route(*a, **k)
    monkeypatch.setattr(nodes, "assign", assign)
    monkeypatch.setattr(access, "route_successor", route)
    grok, codex = handoff_world(nenv)
    nenv.d.supervised_runs = False
    grok(ready(), held=False)       # (a node that states readiness: ignored with the key off)
    codex(None)
    post = signed_in_request(nenv, "grok")
    nenv.d.tick()
    assert len(routed(nenv)) == 1 and request_state(nenv, post) == "blocked", (runs(nenv), pending(nenv))
    assert [r["routed_to"] for r in runs(nenv) if r["status"] == "routed"] == ["codex"]
    # (the successor's run, on the desk, as main's: an ordinary, unmarked node run)
    nenv.d.tick()
    [r] = [r for r in runs(nenv) if r["status"] != "routed"]
    assert r["agent"] == "codex" and r["node"] == "desk" and "supervised" not in r
    assert nodes.run(nenv.board, r["run_id"]).get("supervised") is None
    assert {"_preflight", "_browser_blocker", "_headless_blocker", "_route_by_access", "_launch_check",
            "_destination", "_launch"} <= set(called), called
