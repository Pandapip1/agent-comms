"""Delivery end to end, the switch on, for a SUPERVISED session (DESIGN_NOTES_DELIVERY.md "Delivery end to end: the
switch on", the supervised gap). A real hub app on its real database; a real SessionRunner with
`[dispatch.sessions] report_journal = true` and the session host's test-only supervision seam
(`SessionRunner(supervision=...)`, tests/test_supervised_launch.py's `Sup`): the session's CLI, the stand-in installed
as `claude`, runs under a REAL shim (`shimlaunch.launch`), the test's own child. The report workers are driven here
(`send_once`), pass by pass. Nothing is signalled but through its own handle; every shim is reaped by `Sup.cleanup`."""
from __future__ import annotations

import hashlib
import json
import sys

import pytest

if sys.platform != "darwin":
    pytest.skip("the shim is macOS-only (kqueue, libproc)", allow_module_level=True)

from agent_comms import report_delivery, shimlaunch     # noqa: E402
from agent_comms.node_sessions import SessionRunner     # noqa: E402

from test_dispatch import FakeSpawner       # noqa: E402
from test_hosted_sessions import msg, node_config, session_env, show, start     # noqa: E402
from test_session_host import FakeSessionChild      # noqa: E402
from test_supervised_launch import Sup, install_stand_in, wait_for      # noqa: E402

pytestmark = pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")


@pytest.fixture
def jsup(tmp_path, monkeypatch):
    """`rsup` (tests/test_supervised_launch.py) with the report journal on: sessions named in `chosen` are
    supervised; the runner's own log directory holds the journal."""
    senv = session_env(tmp_path)
    chosen: set = set()
    (tmp_path / "sup").mkdir(exist_ok=True)
    sup = Sup(tmp_path / "sup", select=lambda s: s.session_id in chosen)
    sup.record_hosts(monkeypatch)
    sup.chosen, sup.senv = chosen, senv
    config = node_config(senv, runners={"claude-code": install_stand_in(tmp_path / "bin")}, kill_grace_seconds=1,
                         sessions={"enabled": True, "report_journal": True})
    sup.log_dir_real = tmp_path / "real-logs"
    sup.runner = SessionRunner(senv.laptop, config, sup.log_dir_real, long_poll=0, sync_seconds=0,
                               spawner=FakeSpawner(child=FakeSessionChild), supervision=sup.supervision,
                               group_alive=lambda pid: False, signal_group=lambda pid, sig: None,
                               probe=lambda pid, start: "gone", start_of=lambda pid: None)
    try:
        yield sup
    finally:
        sup.cleanup()


def _file(jsup, sid) -> dict:
    """The session's journal file as on disk (`<log_dir>/report-journal/<sha256(sid)[:32]>.json`)."""
    path = jsup.log_dir_real / "report-journal" / (hashlib.sha256(sid.encode()).hexdigest()[:32] + ".json")
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _ends(jsup, sid) -> list:
    return [e["event"].get("message") for e in _file(jsup, sid).get("events", [])
            if e["event"].get("kind") == "turn_ended"]


def _settled(jsup, sid) -> bool:
    """Nothing pending, in flight or quarantined (a file left with nothing in it is removed: then there is none)."""
    f = _file(jsup, sid)
    return not f or (not f["events"] and f["attempt"] is None)


def _sent_bodies(jsup, sid) -> list:
    """The report bodies the hub took for the session, as their receipts were digested from (the journal's sent
    attempts are gone once cleared, so they are read off the wire): recorded by wrapping the runner's client."""
    return jsup.bodies.get(sid, [])


def _record_bodies(jsup):
    real = jsup.runner.client.request
    jsup.bodies = {}

    def request(method, path, **kw):
        if method == "POST" and path.startswith("/api/nodes/sessions/") and kw.get("content") is not None:
            try:
                jsup.bodies.setdefault(path.rsplit("/", 1)[-1], []).append(json.loads(kw["content"]))
            except ValueError:
                pass
        return real(method, path, **kw)
    jsup.runner.client = type("C", (), {"request": staticmethod(request)})()


@pytest.mark.parametrize("hub_took_hello", [True, False], ids=["hub-took-supervisor", "hub-did-not"])
def test_c3_2b5_a_journalled_report_carries_supervised_with_the_status_as_the_ordinary_path(jsup, tmp_path,
                                                                                         hub_took_hello):
    """(C3-2b-5; the PR's automated review, P2) With the report journal on, the session's reports go through
    `report_delivery.Delivery`, whose body is built apart from main's `_post_pending`. The SAME rule: a supervised
    process's status carries `supervised: true` only to a hub that took the hello's `supervisor`
    (`hub_took_hello`), and the hub's view then says the session is supervised; once that process is gone the next
    status, without it, clears it. To a hub that did not take it, no journalled report carries the field."""
    runner, senv = jsup.runner, jsup.senv
    delivery = runner.delivery
    runner.hub_takes_supervised = hub_took_hello      # (what the node's hello leaves: Node.hello)
    _record_bodies(jsup)
    hold = tmp_path / "hold"
    sid = start(senv, f"hold {hold}")["session_id"]
    jsup.chosen.add(sid)

    def step():
        runner.pass_once()
        delivery.send_once()

    assert wait_for(lambda: (step(), runner.host.sessions.get(sid) is not None and runner.host.sessions[sid].supervised
                             and show(senv, sid).get("pid") is not None)[1], 30), "its turn runs, supervised"
    if hub_took_hello:
        assert wait_for(lambda: (step(), show(senv, sid).get("supervised") is True)[1], 20), \
            ("the hub's view says supervised, from a journalled report", show(senv, sid))
        carried = [b for b in _sent_bodies(jsup, sid) if b.get("supervised") is True]
        assert carried and all("report_id" in b and "state" in b for b in carried) and any(
            b.get("pid") is not None for b in carried), "the flag went with a status, in keyed (journalled) reports"
    else:
        for _ in range(5):
            step()
        assert "supervised" not in show(senv, sid)
        assert _sent_bodies(jsup, sid) and not any("supervised" in b for b in _sent_bodies(jsup, sid)), \
            "a hub that did not take the hello's supervisor gets no supervised field"
    hold.write_text("")
    assert senv.human.post(f"/api/hosted-sessions/{sid}/close").status_code == 200
    assert wait_for(lambda: (step(), show(senv, sid)["state"] == "ended")[1], 30)
    assert "supervised" not in show(senv, sid), "the process gone, the flag is gone with its status"


def test_c3_2b5_a_hub_refusing_supervised_in_a_journalled_report_gets_it_without_never_quarantined(jsup, tmp_path):
    """(C3-2b-5, b) The hub took the hello's `supervisor`, then was rolled back: it answers 422 to any report carrying
    `supervised`. The journal path first asks the hub again (its existing rule: no try spent, the session held back
    until a newer listing); refused again, its mode rungs (each keeping the field), then, refused as its last one too,
    the report goes again WITHOUT the field as its next rung (a new id): within its limits and with no doubtful send,
    not quarantined (Sol's review of e7420b5, finding 2: the journal's own safeguards still apply), and
    `hub_takes_supervised` is cleared (no newer hello since) so no later report carries it. The turn is delivered."""
    import httpx
    runner, senv = jsup.runner, jsup.senv
    delivery = runner.delivery
    runner.hello_took_supervisor(True)
    real = runner.client.request
    refused, sent = [], []

    def older_hub(method, path, **kw):
        if method == "POST" and path.startswith("/api/nodes/sessions/") and kw.get("content") is not None:
            body = json.loads(kw["content"])
            sent.append(body)
            if "supervised" in body:
                refused.append(body["report_id"])
                return httpx.Response(422, request=httpx.Request(method, "http://hub" + path), json={"detail": []})
        return real(method, path, **kw)
    runner.client = type("C", (), {"request": staticmethod(older_hub)})()
    sid = start(senv, "hello")["session_id"]
    jsup.chosen.add(sid)
    assert wait_for(lambda: (runner.pass_once(), delivery.send_once(), msg(senv, sid, 1)["state"] == "done")[2], 40), \
        (msg(senv, sid, 1), delivery.journal.view())
    assert refused and runner.hub_takes_supervised is False, "refused, and no longer sent to this hub"
    last = max(i for i, b in enumerate(sent) if b["report_id"] == refused[-1])
    later = sent[last + 1:]
    assert later and not any("supervised" in b for b in later), "every report after the refusal goes without it"
    assert len(refused) >= 2 and refused[0] == refused[1], \
        "the first refusal asked the hub again (the same report, the same id, sent again) before its fallback"
    assert not _quarantined(delivery), "nothing quarantined for the field"
    assert wait_for(lambda: (runner.pass_once(), delivery.send_once(), _settled(jsup, sid))[2], 20), \
        ("the journal holds nothing pending for it", delivery.journal.view())


def _quarantined(delivery) -> bool:
    return any((row.get("report") or {}).get("quarantined") for row in delivery.journal.view()["sessions"])


def test_c3_2b5_review_a_hub_refusing_only_the_modes_keeps_supervised_and_its_label(jsup, tmp_path, monkeypatch):
    """(Sol's review of e7420b5, finding 1) The hub takes `supervised` but refuses the report's ORIGINAL modes (here a
    422 for any body whose modes name `held`, the Claude pair; the live process's modes are said to include the pair,
    as a Claude CLI whose `init` says it holds). The journal path's existing mode rungs go first, each with
    `supervised` intact: the rung without the pair is taken WITH the flag, the hub's view says supervised, and
    `hub_takes_supervised` stays; nothing quarantined."""
    import httpx
    runner, senv = jsup.runner, jsup.senv
    delivery = runner.delivery
    runner.hello_took_supervisor(True)
    own = runner.host.modes
    monkeypatch.setattr(runner.host, "modes", lambda s: tuple(dict.fromkeys(own(s) + ("restart", "steer", "held")))
                        if own(s) else ())
    real = runner.client.request
    refused, taken = [], []

    def modes_refused(method, path, **kw):
        if method == "POST" and path.startswith("/api/nodes/sessions/") and kw.get("content") is not None:
            body = json.loads(kw["content"])
            if "held" in (body.get("modes") or []):
                refused.append(body)
                return httpx.Response(422, request=httpx.Request(method, "http://hub" + path), json={"detail": []})
            out = real(method, path, **kw)
            if out.status_code == 200:
                taken.append(body)
            return out
        return real(method, path, **kw)
    runner.client = type("C", (), {"request": staticmethod(modes_refused)})()
    hold = tmp_path / "hold"
    sid = start(senv, f"hold {hold}")["session_id"]
    jsup.chosen.add(sid)

    def step():
        runner.pass_once()
        delivery.send_once()
    def rung_taken():
        return any(b.get("modes") and "held" not in b["modes"] for b in taken)
    assert wait_for(lambda: (step(), bool(refused) and rung_taken())[1], 30), \
        (show(senv, sid), refused, taken, delivery.journal.view())
    assert all(b.get("supervised") is True for b in refused), "the original modes refused, with the flag"
    assert all(b.get("supervised") is True for b in taken if b.get("modes")), "every mode rung taken with the flag"
    assert wait_for(lambda: (step(), show(senv, sid).get("supervised") is True)[1], 20), \
        ("the hub's view says supervised (a status with its pid, taken as a mode rung)", show(senv, sid))
    assert all(b.get("supervised") is True for b in taken if b.get("modes")), "every mode rung taken with the flag"
    assert runner.hub_takes_supervised is True, "the hub's capability kept"
    assert not _quarantined(delivery)
    hold.write_text("")
    assert senv.human.post(f"/api/hosted-sessions/{sid}/close").status_code == 200
    assert wait_for(lambda: (step(), show(senv, sid)["state"] == "ended")[1], 30)


def _said_supervised(caplog) -> list:
    return [r.getMessage() for r in caplog.records if "with its supervised status" in r.getMessage()]


def test_c3_2b5_review_a_late_refusal_never_clears_a_newer_hellos_answer(jsup, caplog):
    """(Sol's review of e7420b5, finding 1) A journalled report carrying `supervised`, refused as every rung, each
    refusal arriving after a NEWER hello took `supervisor` (one answered while the report was in flight): the
    rejection says nothing of the hub that hello reached, so `hub_takes_supervised` is never cleared by it. The report
    itself still goes without the field as its last rung; the turn is delivered, nothing quarantined."""
    import httpx
    runner, senv = jsup.runner, jsup.senv
    delivery = runner.delivery
    runner.hello_took_supervisor(True)
    real = runner.client.request
    refused = []

    def older_hub(method, path, **kw):
        if method == "POST" and path.startswith("/api/nodes/sessions/") and kw.get("content") is not None:
            body = json.loads(kw["content"])
            if "supervised" in body:
                refused.append(body["report_id"])
                runner.hello_took_supervisor(True)      # a newer hello, answered during this send
                return httpx.Response(422, request=httpx.Request(method, "http://hub" + path), json={"detail": []})
        return real(method, path, **kw)
    runner.client = type("C", (), {"request": staticmethod(older_hub)})()
    sid = start(senv, "hello")["session_id"]
    jsup.chosen.add(sid)
    assert wait_for(lambda: (runner.pass_once(), delivery.send_once(), msg(senv, sid, 1)["state"] == "done")[2], 40), \
        (msg(senv, sid, 1), delivery.journal.view())
    assert refused and runner.hub_takes_supervised is True, "the newer hello's answer stands"
    said = _said_supervised(caplog)
    assert said and all(m.endswith("a newer hello was answered since it was sent; the report goes again without it")
                        for m in said), ("(Sol's review of 32236f0, finding 2) said as established", said)
    assert not _quarantined(delivery)


class _Kept(dict):
    """`Delivery.origin`, recording every session a first-built body is kept for."""
    def __init__(self):
        super().__init__()
        self.kept = []

    def __setitem__(self, k, v):
        self.kept.append(k)
        super().__setitem__(k, v)


@pytest.mark.parametrize("case", ["ordinary", "hub-did-not", "supervised"])
def test_c3_2b5_review_only_a_report_carrying_supervised_keeps_its_first_form(jsup, case):
    """(Sol's approval of e638b42, its should) The first-built body is kept (`origin`) only for a report that carries
    `supervised`, the one kind `_unreduced` serves: an ordinary session's journalled report, and a supervised session's
    to a hub that did not take the hello's `supervisor`, keep nothing; a supervised one's is kept, and dropped once
    its report is cleared."""
    runner, senv = jsup.runner, jsup.senv
    delivery = runner.delivery
    runner.hello_took_supervisor(case != "hub-did-not")
    delivery.origin = _Kept()
    _record_bodies(jsup)
    sid = start(senv, "hello")["session_id"]
    if case != "ordinary":
        jsup.chosen.add(sid)
    # (the ordinary session runs this file's fake child: its turn is delivered, its reports journalled, never done)
    reached = ("delivered", "done") if case == "ordinary" else ("done",)
    assert wait_for(lambda: (runner.pass_once(), delivery.send_once(), msg(senv, sid, 1)["state"] in reached
                             and bool(_sent_bodies(jsup, sid)) and _settled(jsup, sid))[2], 30), \
        (msg(senv, sid, 1), delivery.journal.view())
    bodies = _sent_bodies(jsup, sid)
    assert bodies and all("report_id" in b for b in bodies), "journalled reports went"
    if case == "supervised":
        assert any(b.get("supervised") is True for b in bodies) and sid in delivery.origin.kept, "kept"
        assert sid not in delivery.origin, "dropped once its report was cleared"
    else:
        assert not any("supervised" in b for b in bodies)
        assert delivery.origin.kept == [], ("nothing kept for a report without supervised", case)


def _next_turn_to_a_hub_refusing_only_supervised(jsup, tmp_path, monkeypatch, forget_first, untaken=None):
    """A supervised session whose live process says the Claude pair (`steer`, `held`), its status reported; then the
    hub refuses (422) ONLY a body carrying `supervised` (an older hub that steers), and a turn's end with S's
    `next_turn` outcome is made durable. Every body without `supervised` is recorded and answered 503 (it is what the
    pin reads). `forget_first`: the first form of the report is not known here (as after a node restart).
    `untaken` (F1): an optional event field the hub, once armed, does not take: its listing no longer names it, the
    stored end carries it, and any report whose events carry it is refused 422 (recorded in the third list)."""
    import httpx
    runner, senv = jsup.runner, jsup.senv
    delivery = runner.delivery
    runner.hello_took_supervisor(True)
    own = runner.host.modes
    monkeypatch.setattr(runner.host, "modes", lambda s: tuple(dict.fromkeys(own(s) + ("restart", "steer", "held")))
                        if own(s) else ())
    real = runner.client.request
    armed, refused, unsupervised, untaken_refused = [], [], [], []
    feature = runner.OPTIONAL_FIELDS.get(untaken)

    def older_hub(method, path, **kw):
        if armed and untaken and method == "GET" and path == "/api/nodes/sessions":
            out = real(method, path, **kw)
            data = out.json()
            data["features"] = [f for f in data.get("features", []) if f != feature]
            return httpx.Response(out.status_code, request=out.request, json=data)
        if armed and method == "POST" and path.startswith("/api/nodes/sessions/") and kw.get("content") is not None:
            body = json.loads(kw["content"])
            if untaken and any(untaken in e for e in body.get("events", [])):
                untaken_refused.append(body)
                return httpx.Response(422, request=httpx.Request(method, "http://hub" + path), json={"detail": []})
            if "supervised" in body:
                refused.append(body)
                if forget_first:
                    delivery.origin.clear()
                return httpx.Response(422, request=httpx.Request(method, "http://hub" + path), json={"detail": []})
            unsupervised.append(body)
            return httpx.Response(503, request=httpx.Request(method, "http://hub" + path))
        out = real(method, path, **kw)
        if (method == "POST" and path.startswith("/api/nodes/sessions/") and kw.get("content") is not None
                and out.status_code == 200
                and any(e.get("kind") == "turn_started" for e in json.loads(kw["content"]).get("events", []))):
            started.append(True)
        return out
    started: list = []
    runner.client = type("C", (), {"request": staticmethod(older_hub)})()
    hold = tmp_path / "hold"
    sid = start(senv, f"hold {hold}")["session_id"]
    jsup.chosen.add(sid)

    def step():
        runner.pass_once()
        delivery.send_once()
    assert wait_for(lambda: (step(), len(runner.status.get(sid) or ()) > 5 and runner.status[sid][5]
                             and show(senv, sid).get("supervised") is True and _settled(jsup, sid)
                             # A supervised child can still be starting with no modes. Arm only after the
                             # provider's init and the turn start, or an earlier report can consume the refusal.
                             and "held" in runner.status[sid][4] and bool(started))[1], 30)
    armed.append(True)
    end = {"kind": "turn_ended", "message": 99, "steer": {"outcome": "next_turn"}}
    if untaken:
        assert wait_for(lambda: (step(), runner.features_known and feature not in runner.hub_features)[1], 20), \
            "the hub's listing no longer names the field"
        end[untaken] = True
    delivery.journal.commit(sid, [(report_delivery.SYNTH_GEN, 10 ** 6, end)])
    def arrived():
        if not untaken:
            return bool(unsupervised)
        # (F1: the end's report, not a status report the changed listing asked for meanwhile; or the field refused)
        return bool(untaken_refused) or any(e.get("message") == 99 for b in unsupervised for e in b["events"])
    assert wait_for(lambda: (step(), arrived())[1], 40), (refused, untaken_refused, delivery.journal.view())
    hold.write_text("")
    if untaken:
        return refused, [b for b in unsupervised if any(e.get("message") == 99 for e in b["events"])], \
            untaken_refused
    return refused, unsupervised


def _next_turn(body) -> bool:
    return any((e.get("steer") or {}).get("outcome") == "next_turn" for e in body["events"])


def test_c3_2b5_review_a_hub_refusing_only_supervised_gets_the_report_as_first_built(jsup, tmp_path, monkeypatch,
                                                                                    caplog):
    """(Sol's review of 32236f0, finding 1) The mode rungs go first, each under a new id with less in it (the Claude
    pair and S's `next_turn` outcome dropped); refused as its last one, the report's rung without `supervised` is the
    report as FIRST built: an older hub that steers gets N's end WITH S's outcome, and the original modes. (Finding 2)
    What happened is said once the journal decided."""
    import logging
    caplog.set_level(logging.WARNING, logger="agent_comms.report_delivery")
    refused, unsupervised = _next_turn_to_a_hub_refusing_only_supervised(jsup, tmp_path, monkeypatch, False)
    assert _next_turn(refused[0]) and "held" in refused[0]["modes"], "the report as first built, refused"
    assert any(not _next_turn(b) and "held" not in b["modes"] for b in refused), "its mode rung, refused too"
    first = unsupervised[0]
    assert _next_turn(first) and "held" in first["modes"], ("the rung without supervised is the first form", first)
    said = [r.getMessage() for r in caplog.records if "with its supervised status" in r.getMessage()]
    assert said and "not sent to this hub again until a hello's supervisor is taken; the report goes again without " \
                    "it" in said[0], said


def test_c3_2b5_review_after_a_restart_the_rung_without_supervised_keeps_every_steer_outcome(jsup, tmp_path,
                                                                                           monkeypatch):
    """(Sol's review of 32236f0, finding 1) The report's first form not known here (as after a node restart): its rung
    without `supervised` takes its events from the journal's own durable copy, as the hub takes them now, so N's end
    still carries S's `next_turn` outcome (its status as last sent; the next status says the modes again)."""
    refused, unsupervised = _next_turn_to_a_hub_refusing_only_supervised(jsup, tmp_path, monkeypatch, True)
    assert any(not _next_turn(b) for b in refused), "its mode rung (without the outcome), refused"
    assert _next_turn(unsupervised[0]), ("the outcome kept, from the journal", unsupervised[0])


def test_sw_f1_after_a_restart_the_rebuilt_report_goes_without_a_field_the_hub_does_not_take(jsup, tmp_path,
                                                                                            monkeypatch):
    """(Switch follow-ups, F1) The report's first form not known here (as after a node restart), and its stored end
    carrying an optional field (`answered`) the hub does not take now (its listing no longer names it): the rung
    without `supervised`, rebuilt from the journal's stored events, goes WITHOUT that field (`_unreduced`'s filter,
    the same rule as `_body`'s), so the hub takes its shape at once: no report carrying the field is ever sent, so no
    extra 422 round for it."""
    refused, unsupervised, untaken_refused = _next_turn_to_a_hub_refusing_only_supervised(
        jsup, tmp_path, monkeypatch, True, untaken="answered")
    assert refused, "the report carrying supervised was refused"
    assert untaken_refused == [], ("no report carried the field the hub does not take: no extra 422 round",
                                   untaken_refused)
    first = unsupervised[0]
    assert _next_turn(first), ("the rebuilt rung keeps S's outcome", first)
    assert not any("answered" in e for e in first["events"]), ("the untaken field dropped", first)


def test_c3_2b5_review_a_doubtful_supervised_report_is_quarantined_never_sent_under_a_new_id(jsup, caplog):
    """(Sol's review of e7420b5, finding 2) The journal's safeguards hold for the rung without `supervised`: a report
    whose first send got no answer (it may have committed at the hub) and that is then refused (422) for the field is
    QUARANTINED, as for any rung, never sent again under a new id, with or without the field."""
    import httpx
    runner, senv = jsup.runner, jsup.senv
    delivery = runner.delivery
    runner.hello_took_supervisor(True)
    delivery.origin = _Kept()
    real = runner.client.request
    sent, unanswered = [], [True]

    def older_hub(method, path, **kw):
        if method == "POST" and path.startswith("/api/nodes/sessions/") and kw.get("content") is not None:
            body = json.loads(kw["content"])
            if "supervised" in body or sent:
                sent.append(body)
            if "supervised" in body:
                if unanswered and unanswered.pop():
                    raise httpx.ReadTimeout("no answer", request=httpx.Request(method, "http://hub" + path))
                return httpx.Response(422, request=httpx.Request(method, "http://hub" + path), json={"detail": []})
        return real(method, path, **kw)
    runner.client = type("C", (), {"request": staticmethod(older_hub)})()
    sid = start(senv, "hello")["session_id"]
    jsup.chosen.add(sid)
    assert wait_for(lambda: (runner.pass_once(), delivery.send_once(), _quarantined(delivery))[2], 40), \
        (sent, delivery.journal.view())
    first = sent[0]["report_id"]
    assert len(sent) >= 2 and all(b["report_id"] == first for b in sent), \
        ("the doubtful report was only ever sent as itself: no new id", [b["report_id"] for b in sent])
    assert all("supervised" in b for b in sent)
    assert sid in delivery.origin.kept and sid not in delivery.origin, "its first form kept, dropped at its quarantine"
    said = _said_supervised(caplog)
    assert said and said[-1].endswith("until a hello's supervisor is taken; the report is not sent again") and not any(
        "goes again" in m for m in said), ("(Sol's review of 32236f0, finding 2) never said to go again", said)


def test_c3_2b5_a_replayed_report_never_relabels_a_newer_status(jsup):
    """(C3-2b-5, c) A journalled report is resent byte for byte, so a replay after a node restart carries the status
    it was built with: its pid and its flag TOGETHER, the same process's. The hub takes a status only when its `seq` is
    newer than the last it applied (and a report id it already holds only as a replay): a replay, or any report built
    before a newer status was taken, never labels the session again. Through the hub's report route."""
    senv = jsup.senv
    sid = start(senv, "first")["session_id"]
    import uuid

    def report(seq, rid=None, **status):
        body = {"events": [], "seq": seq, "report_id": rid or str(uuid.uuid4())} | status
        r = senv.laptop.post(f"/api/nodes/sessions/{sid}", json=body)
        assert r.status_code == 200, r.text
        return body["report_id"]
    first = report(10, state="running", pid=4242, supervised=True)
    assert show(senv, sid).get("supervised") is True and show(senv, sid)["pid"] == 4242
    report(11, state="idle", pid=None)
    assert "supervised" not in show(senv, sid), "the newer status, without a process, clears it"
    report(10, rid=first, state="running", pid=4242, supervised=True)      # (the same report, replayed)
    assert "supervised" not in show(senv, sid) and show(senv, sid)["pid"] is None, "a replay re-labels nothing"
    report(9, state="running", pid=4242, supervised=True)                   # (an older report, never taken before)
    assert "supervised" not in show(senv, sid) and show(senv, sid)["pid"] is None, "an older status is not taken"


def test_a_supervised_sessions_turn_end_is_journaled_delivered_once_and_its_checkout_released(jsup):
    """A supervised session (a real shim, the stand-in CLI) with the journal on: its turn's end is committed to the
    journal before any send of it; the workers deliver it once (one receipt per report id, the result done, its
    reply stored); the journal is then empty. Closed by the human, it ends at the hub through the journal too, its
    launch is released on the shim's proof and its checkout is no longer held."""
    runner, host, senv = jsup.runner, jsup.runner.host, jsup.senv
    delivery = runner.delivery
    assert isinstance(delivery, report_delivery.Delivery), "the switch is on: the runner's reports go through it"
    sid = start(senv, "hello")["session_id"]
    jsup.chosen.add(sid)
    staged_before_sent = []

    def step():
        runner.pass_once()
        if 1 in _ends(jsup, sid) and msg(senv, sid, 1)["state"] != "done":
            staged_before_sent.append(True)     # committed on disk, not yet at the hub
        delivery.send_once()
        return msg(senv, sid, 1)["state"] == "done"

    assert wait_for(step, 30, 0.05), msg(senv, sid, 1)
    s = host.sessions[sid]
    assert s.supervised and s.launch is not None, "the session ran supervised, through its shim"
    assert staged_before_sent, "its turn's end was in the journal before the hub had it"
    shown = show(senv, sid)
    assert shown["reply_for"] == 1 and shown["reply"] == "turn 1: HELLO"
    receipts = [json.loads(v) for (v,) in senv.board.conn.execute(
        "SELECT value FROM board_state WHERE key LIKE ?", (f"host.report.{sid}.%",))]
    assert receipts and len({r["report_id"] for r in receipts}) == len(receipts), \
        "the hub stored one receipt per report id: the reports were keyed"
    assert not [i for r in receipts for i in (r.get("answer") or {}).get("ignored", []) if i.get("why") == "settled"], \
        "the hub ignored nothing as already settled: the end was taken once"
    assert wait_for(lambda: (runner.pass_once(), delivery.send_once(), _settled(jsup, sid))[2], 20), \
        ("the journal holds nothing pending for it", {k: v for k, v in _file(jsup, sid).items() if k != "diag"},
         delivery.journal.view())

    la = s.launch
    assert senv.human.post(f"/api/hosted-sessions/{sid}/close").status_code == 200
    assert wait_for(lambda: (runner.pass_once(), delivery.send_once(), show(senv, sid)["state"] == "ended")[2], 30), \
        "its close reached the hub through the journal"
    assert wait_for(lambda: (runner.pass_once(), la.lifecycle == shimlaunch.Launch.RELEASED)[1], 30), \
        "its launch was released on the shim's proof"
    assert la.handle.shim_poll() is not None and la.launch_id not in jsup.ids()
    assert not host.groups.blocked(s.cwd) and s.cwd not in host.groups.stopping_dirs(), "its checkout is free"
    assert wait_for(lambda: (runner.pass_once(), delivery.send_once(), _settled(jsup, sid))[2], 20), \
        "nothing left in the journal"
