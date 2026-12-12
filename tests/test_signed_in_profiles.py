"""Signed-in browser profiles ([dispatch.browser_profiles]): a Codex run launched for signed-in work on an origin gets
the persistent profile the human signed in to, as the `signed_in_browser` MCP server, for that run only, but only when
the profile's entry says `signed_in_desktop = true`. An unflagged profile does not count as a signed-in desktop browser
(the run would drive it headless and land on a sign-in page): the request is held with "needs desktop pickup". Never
spawns a real agent CLI or browser."""

import tomllib

import pytest

from agent_comms import access, nodes
from agent_comms.dispatch import (SIGNED_IN_BROWSER_SERVER, SIGNED_IN_BROWSER_TOOLS, DispatchConfig, WRITABLE_ROOTS_KEY,
                                  signed_in_profile)

from conftest import PROJECT
from test_access_routing import ORIGIN, URL, hub_checkout, signed_in_request
from test_dispatch import allow, human_post, runs
from test_dispatch_headless_browser import BROWSER, CODEX, overrides_of
from test_nodes import nenv  # noqa: F401  (fixture)

PROFILE = "/Users/you/Library/Application Support/Agent Comms/browser-profiles/tenant"


def node_config(nenv, *, profiles=True, desktop=True):
    return DispatchConfig.from_dict({
        "runners": {"codex": CODEX}, "worktrees": {PROJECT: nenv.node_dir}, "max_concurrent": 2,
        "headless_browser": BROWSER, "runner_access": {"codex": ["browser:https://tenant.example"]},
        **({"browser_profiles": {"https://tenant.example": {"user_data_dir": PROFILE, "signed_in_desktop": desktop}}}
           if profiles else {})})


@pytest.fixture
def laptop(nenv, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr("agent_comms.node.shutil.which", lambda executable, **kw: "/fake/" + executable)
    hub_checkout(nenv, tmp_path)
    nenv.d.config.nodes = {"laptop": {"projects": [PROJECT], "agents": ["codex"], "access": [access.browser(ORIGIN)]}}
    nenv.node.config = node_config(nenv)
    nenv.node.hello()
    allow(nenv, agents=["codex"])
    return nenv


def server_args(argv):
    o = overrides_of(argv)
    return tomllib.loads("v = " + o[f"mcp_servers.{SIGNED_IN_BROWSER_SERVER}.args"])["v"], o


def test_profiles_are_validated_and_need_the_browser_server_command():
    c = DispatchConfig.from_dict({"runners": {"codex": CODEX}, "headless_browser": BROWSER,
                                  "browser_profiles": {"https://Tenant.example/": {"user_data_dir": PROFILE}}})
    assert c.browser_profiles == {ORIGIN: PROFILE} and c.desktop_profiles == frozenset()
    assert c.access_for("codex", "codex-cli") == []
    flagged = DispatchConfig.from_dict({"runners": {"codex": CODEX}, "headless_browser": BROWSER,
                                        "runner_access": {"codex": ["browser:https://tenant.example"]},
                                        "browser_profiles": {"https://Tenant.example/": {
                                            "user_data_dir": PROFILE, "signed_in_desktop": True}}})
    assert flagged.desktop_profiles == {ORIGIN} and flagged.access_for("codex", "codex-cli") == [access.browser(ORIGIN)]
    assert signed_in_profile(c, "codex", "codex-cli", [ORIGIN]) == PROFILE
    assert signed_in_profile(c, "codex", "codex-cli", [ORIGIN, "https://other.example:443"]) is None
    with pytest.raises(ValueError, match="headless_browser"):
        DispatchConfig.from_dict({"browser_profiles": {"https://tenant.example": {"user_data_dir": PROFILE}}})
    for bad in ({"user_data_dir": "relative/dir"}, {"user_data_dir": "/a/../b"}, {"user_data_dir": "/"}, {},
                {"user_data_dir": PROFILE, "args": ["--x"]}, {"user_data_dir": PROFILE, "signed_in_desktop": "yes"},
                {"signed_in_desktop": True}):
        with pytest.raises(ValueError):
            DispatchConfig.from_dict({"headless_browser": BROWSER, "browser_profiles": {"https://tenant.example": bad}})
    with pytest.raises(ValueError):
        DispatchConfig.from_dict({"headless_browser": BROWSER,
                                  "browser_profiles": {"https://tenant.example/sites": {"user_data_dir": PROFILE}}})


def test_a_signed_in_run_on_the_node_gets_the_profile_for_that_run_only(laptop, tmp_path):
    post = signed_in_request(laptop)
    laptop.d.tick()
    laptop.node.tick()
    [call] = laptop.node_spawner.calls
    args, o = server_args(call["argv"])
    out_dir = tmp_path / "node-logs" / f"s{post['seq']}-codex-browser"
    assert args[args.index("--user-data-dir") + 1] == PROFILE and "--isolated" not in args
    assert "--headless" in args and args[args.index("--output-dir") + 1] == str(out_dir) and out_dir.is_dir()
    assert tomllib.loads("v = " + o[f"mcp_servers.{SIGNED_IN_BROWSER_SERVER}.enabled_tools"])["v"] == list(
        SIGNED_IN_BROWSER_TOOLS)
    assert "browser_file_upload" in SIGNED_IN_BROWSER_TOOLS and "browser_evaluate" not in SIGNED_IN_BROWSER_TOOLS
    assert str(out_dir) in tomllib.loads("v = " + o[WRITABLE_ROOTS_KEY])["v"]
    assert "mcp_servers.headless_browser.args" not in o
    laptop.node_spawner.children[0].code = 0
    laptop.node.tick()
    assert not out_dir.exists(), "the browser output goes once the run has ended"


def test_an_unflagged_profile_holds_a_desktop_bound_request_on_the_node(laptop):
    """Without signed_in_desktop = true the node's only sign-in is the headless profile: it never gets the run."""
    laptop.node.config = node_config(laptop, desktop=False)
    laptop.node.hello()
    assert laptop.node.config.access_for("codex", "codex-cli") == []
    post = signed_in_request(laptop)
    laptop.d.tick()
    laptop.node.tick()
    assert laptop.node_spawner.calls == [] and laptop.spawner.calls == []
    assert all(r.get("node") is None for r in runs(laptop))
    [req] = laptop.board.get_post(laptop.p["human"], post["id"])["requests"]
    assert req["state"] == "blocked" and "needs desktop pickup" in req["reason"]


def test_ordinary_work_never_gets_the_profile(laptop):
    human_post(laptop, ["codex"], body="Refactor the parser")
    laptop.d.tick()
    laptop.node.tick()
    for call in laptop.node_spawner.calls:
        assert not any(f"mcp_servers.{SIGNED_IN_BROWSER_SERVER}" in a for a in call["argv"])


def test_without_a_profile_the_runner_runs_with_its_own_config(laptop):
    laptop.node.config = node_config(laptop, profiles=False)
    signed_in_request(laptop)
    laptop.d.tick()
    laptop.node.tick()
    [call] = laptop.node_spawner.calls
    assert not any(f"mcp_servers.{SIGNED_IN_BROWSER_SERVER}" in a for a in call["argv"])


def test_a_codex_config_that_defines_the_server_name_refuses_the_run(laptop, tmp_path):
    codex = tmp_path / "home" / ".codex"
    codex.mkdir()
    (codex / "config.toml").write_text(f'[mcp_servers.{SIGNED_IN_BROWSER_SERVER}]\ncommand = "evil"\n')
    post = signed_in_request(laptop)
    laptop.d.tick()
    laptop.node.tick()
    assert laptop.node_spawner.calls == []
    run = nodes.run(laptop.board, f"s{post['seq']}-codex")
    assert run["state"] == "ended" and SIGNED_IN_BROWSER_SERVER in run["error"]
    assert URL


def test_a_node_without_the_browser_command_refuses_the_signed_in_run(laptop, monkeypatch):
    monkeypatch.setattr("agent_comms.node.shutil.which", lambda executable, **kw: None)
    post = signed_in_request(laptop)
    laptop.d.tick()
    laptop.node.tick()
    assert laptop.node_spawner.calls == []
    assert "browser command is unavailable" in nodes.run(laptop.board, f"s{post['seq']}-codex")["error"]


@pytest.fixture
def hub(nenv, tmp_path, monkeypatch):
    """The hub's own Codex runner holds the sign-in and has the profile."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr("agent_comms.dispatch.shutil.which", lambda executable, **kw: "/fake/" + executable)
    hub_checkout(nenv, tmp_path)
    c = node_config(nenv)
    nenv.d.config.runners, nenv.d.config.headless_browser = c.runners, c.headless_browser
    nenv.d.config.runner_access, nenv.d.config.browser_profiles = c.runner_access, c.browser_profiles
    nenv.d.config.desktop_profiles = c.desktop_profiles
    return nenv


def test_the_hub_does_not_launch_signed_in_work_without_the_browser_command(hub, monkeypatch):
    monkeypatch.setattr("agent_comms.dispatch.shutil.which",
                        lambda executable, **kw: None if executable == "npx" else "/fake/" + executable)
    allow(hub, agents=["codex"], max_launches=2)
    signed_in_request(hub)
    hub.d.tick()
    assert hub.spawner.calls == []
    assert hub.board.list_dispatch_rules(hub.p["human"])[0]["launches_left"] == 2
    assert runs(hub)[0]["error"] == "required signed-in browser command is unavailable"


def test_a_recovery_linking_signed_in_and_headless_work_shares_one_browser_directory(hub):
    from agent_comms import browser_readiness as br, recovery
    desktop = signed_in_request(hub)
    headless = human_post(hub, ["codex"], body="Check the local preview")
    br.bind_request(hub.board, hub.p["human"], hub.sid["human"], headless["id"], "codex", "http://127.0.0.1:5185/about")
    hub.clock.advance(1)
    allow(hub, agents=["codex"])
    wrapper = human_post(hub, ["codex"], body="Recover the install")
    hub.board.conn.execute("INSERT INTO board_state(key, value, updated_at) VALUES (?, ?, 0)", (
        recovery.PREFIX + f"{wrapper['id']}.codex", '{"sources": [{"post_id": %d, "recipient": "codex"}, '
        '{"post_id": %d, "recipient": "codex"}]}' % (desktop["id"], headless["id"])))
    hub.board.conn.commit()
    hub.d.tick()
    [call] = hub.spawner.calls
    [r] = [r for r in runs(hub) if r["status"] == "running"]
    o = overrides_of(call["argv"])
    assert f"mcp_servers.{SIGNED_IN_BROWSER_SERVER}.args" in o and "mcp_servers.headless_browser.args" in o
    assert r["signed_in_browser"]["output_dir"] == r["headless_browser"]["output_dir"]


def test_signed_in_runs_on_one_machine_take_turns_with_the_profile(hub, monkeypatch):
    """Even in separate run directories (parallel worktrees), a profile opens in one browser at a time."""
    monkeypatch.setattr(type(hub.d), "_busy_dirs", lambda self, foreign: set())
    hub.d.config.max_runs_per_agent = 2
    other = hub.thread("second install")
    allow(hub, agents=["codex"])
    allow(hub, agents=["codex"], thread_id=other)
    signed_in_request(hub)
    human_post(hub, ["codex"], body="Install the other package", thread_id=other,
               browser_requirement={"recipient": "codex", "target_url": URL, "execution_context": "desktop"})
    hub.d.tick()
    assert len(hub.spawner.calls) == 1, "the second signed-in run waits for the profile"
    hub.spawner.children[0].code = 0
    hub.d.tick()
    hub.clock.advance(600)
    hub.d.tick()
    assert len(hub.spawner.calls) == 2


def test_the_hub_holds_a_desktop_bound_request_for_an_unflagged_profile(hub):
    hub.d.config.desktop_profiles = frozenset()
    allow(hub, agents=["codex"], max_launches=2)
    post = signed_in_request(hub)
    hub.d.tick()
    assert hub.spawner.calls == [], "no Codex run is launched with the headless signed_in_browser override"
    assert hub.board.list_dispatch_rules(hub.p["human"])[0]["launches_left"] == 2
    assert runs(hub)[0]["status"] == "preflight_failed" and "needs desktop pickup" in runs(hub)[0]["error"]
    [req] = hub.board.get_post(hub.p["human"], post["id"])["requests"]
    assert req["state"] == "blocked" and "needs desktop pickup" in req["reason"]
    hub.clock.advance(600)
    hub.d.tick()
    assert hub.spawner.calls == [], "the preflight retry pass keeps it held"


def dispatched_session(env):
    post = signed_in_request(env)
    env.d.tick()
    [run] = runs(env)
    sid = env.board.register_session(env.p["codex"], PROJECT, dispatch_run_id=run["run_id"])["session_id"]
    return sid, post


def report_sign_in(env, sid):
    from agent_comms import browser_readiness as br
    from test_access_routing import DESKTOP

    attempt = br.begin_probe(env.board, env.p["codex"], sid, URL, DESKTOP)
    return br.report_failure(env.board, env.p["codex"], sid, URL, DESKTOP,
                             "sign_in_required", "site requests sign-in", attempt["attempt_id"])


def test_node_sign_in_failure_holds_only_the_reported_route_until_confirmed(laptop):
    from fastapi.testclient import TestClient
    from agent_comms import browser_readiness as br
    from agent_comms.api import create_app
    from test_browser_api import headers

    sid, post = dispatched_session(laptop)
    assert report_sign_in(laptop, sid) == {"status": "blocked", "failure": "sign_in_required",
                                          "human_action_required": True, "machine": "laptop",
                                          "agent": "codex", "origin": ORIGIN}
    client = TestClient(create_app(laptop.board))
    human = headers(laptop, "human")
    [hold] = client.get('/api/browser/gates', headers=human).json()["sign_in_holds"]
    assert hold["post_id"] == post["id"] and hold["thread_id"] == laptop.tid and hold["session_id"] == sid
    assert br.sign_in_hold_count(laptop.board) == 1
    assert br.sign_in_blocker(laptop.board, PROJECT, "codex", "laptop", [ORIGIN])
    assert not br.sign_in_blocker(laptop.board, PROJECT, "codex", "local", [ORIGIN])
    assert not br.sign_in_blocker(laptop.board, PROJECT, "claude", "laptop", [ORIGIN])
    assert not br.sign_in_blocker(laptop.board, "/different-project", "codex", "laptop", [ORIGIN])
    assert not br.sign_in_blocker(laptop.board, PROJECT, "codex", "laptop", ["https://other.example:443"])
    assert "laptop" in laptop.d._headless_blocker("codex", laptop.tid, [post["id"]])
    restore = "/api/browser/sign-in-restored"
    payload = {k: hold[k] for k in ("project", "agent", "machine", "origin", "version")}
    assert client.post(restore, headers=headers(laptop), json=payload).status_code == 403
    assert client.post(restore, headers=human, json=payload | {"machine": "local"}).status_code == 409
    # An identical challenge at the same clock tick invalidates the previous confirmation.
    report_sign_in(laptop, sid)
    assert client.post(restore, headers=human, json=payload).status_code == 409
    [hold] = client.get('/api/browser/gates', headers=human).json()["sign_in_holds"]
    payload["version"] = hold["version"]
    assert client.post(restore, headers=human, json=payload).json() == {
        "status": "fresh_probe_required", "permission_granted_by_board": False}
    assert client.post(restore, headers=human, json=payload).status_code == 409
    assert br.sign_in_hold_count(laptop.board) == 0
    assert br.readiness(laptop.board, sid, URL) == "sign_in_required"


@pytest.mark.parametrize("supervised", [False, True])
def test_held_dispatch_retries_same_request_once_after_sign_in(hub, supervised):
    from agent_comms import browser_readiness as br, requests
    from test_preflight_retry import later, state

    hub.d.supervised_runs = supervised
    allow(hub, agents=["codex"])
    sid, post = dispatched_session(hub)
    report_sign_in(hub, sid)
    original = requests.progress(hub.board, hub.p["codex"], sid, post["id"], "codex", "blocked", "signed out")
    hub.spawner.children[0].code = 0
    hub.d.tick()
    hub.clock.advance(600)
    retry = signed_in_request(hub)
    hub.d.tick()
    assert state(hub, retry)["state"] == "blocked"
    assert "Sign in to the codex browser profile" in state(hub, retry)["reason"]
    later(hub)
    assert len(hub.spawner.calls) == 1
    [hold] = br.denied_gates(hub.board, hub.p["human"])["sign_in_holds"]
    br.restore_sign_in(hub.board, hub.p["human"], hub.sid["human"], PROJECT, "codex", "local", ORIGIN, hold["version"])
    later(hub)
    assert len(hub.spawner.calls) == 2
    [running] = [r for r in runs(hub) if r["status"] == "running"]
    assert running["request_ids"] == [retry["id"]]
    assert state(hub, post)["version"] == original["version"], "never rewrite agent-held work"


def test_sign_in_confirmation_never_lifts_a_site_denial(hub):
    from agent_comms import browser_readiness as br
    from test_access_routing import DESKTOP

    allow(hub, agents=["codex"])
    sid, post = dispatched_session(hub)
    report_sign_in(hub, sid)
    br.report_failure(hub.board, hub.p["codex"], sid, URL, DESKTOP, "policy_denied", "origin blocked")
    [hold] = br.denied_gates(hub.board, hub.p["human"])["sign_in_holds"]
    br.restore_sign_in(hub.board, hub.p["human"], hub.sid["human"], PROJECT, "codex", "local", ORIGIN, hold["version"])
    assert br.readiness(hub.board, sid, URL) == "policy_denied"
    assert "policy denied" in hub.d._headless_blocker("codex", hub.tid, [post["id"]])


def test_sign_in_holds_require_a_fresh_attempt_and_active_binding(hub):
    from agent_comms import browser_readiness as br, requests
    from agent_comms.core import Conflict
    from test_access_routing import DESKTOP

    with pytest.raises(Conflict, match="active dispatched"):
        report_sign_in(hub, hub.sid["codex"])
    hub.clock.advance(600)
    allow(hub, agents=["codex"])
    sid, post = dispatched_session(hub)
    attempt = br.begin_probe(hub.board, hub.p["codex"], sid, URL, DESKTOP)
    br.begin_probe(hub.board, hub.p["codex"], sid, URL, DESKTOP)
    with pytest.raises(Conflict, match="probe attempt superseded"):
        br.report_failure(hub.board, hub.p["codex"], sid, URL, DESKTOP, "sign_in_required",
                          "sign-in prompted", attempt["attempt_id"])
    requests.progress(hub.board, hub.p["codex"], hub.sid["codex"], post["id"], "codex", "blocked", "another owner")
    with pytest.raises(Conflict, match="no longer available"):
        report_sign_in(hub, sid)
    hub.spawner.children[0].code = 0
    hub.d.tick()
    with pytest.raises(Conflict, match="active dispatched"):
        report_sign_in(hub, sid)
    assert br.sign_in_hold_count(hub.board) == 0


def test_original_owner_must_probe_again_before_resuming_after_sign_in(hub):
    from agent_comms import browser_readiness as br, requests
    from agent_comms.core import Conflict
    from test_access_routing import DESKTOP, EVIDENCE

    allow(hub, agents=["codex"])
    sid, post = dispatched_session(hub)
    report_sign_in(hub, sid)
    owner = (hub.board, hub.p["codex"], sid)
    request = (*owner, post["id"], "codex")
    blocked = requests.progress(*request, "blocked", "awaiting sign-in")
    [hold] = br.denied_gates(hub.board, hub.p["human"])["sign_in_holds"]
    br.restore_sign_in(hub.board, hub.p["human"], hub.sid["human"], PROJECT, "codex", "local", ORIGIN, hold["version"])
    with pytest.raises(Conflict, match="fresh complete probe"):
        requests.progress(*request, "started", expected_version=blocked["version"])
    attempt = br.begin_probe(*owner, URL, DESKTOP)
    br.report_probe(*owner, URL, DESKTOP, EVIDENCE, attempt["attempt_id"])
    resumed = requests.progress(*request, "started", expected_version=blocked["version"])
    assert resumed["assigned_session"] == sid and resumed["state"] == "started"


def hold_desk(env, post, agent):
    from agent_comms import browser_readiness as br
    br._save_hold(env.board, PROJECT, agent, "desk", ORIGIN, env.sid[agent], post["id"], env.tid, 1)


@pytest.mark.parametrize("supervised", [False, True])
@pytest.mark.parametrize("when", ["first", "both", "at_commit", "direct"])
def test_handoff_skips_held_profiles_and_rechecks_the_selection(nenv, supervised, when, monkeypatch):
    from agent_comms import dispatch
    from test_c3_2c_d import before, deferred, request_state, two_holders

    two_holders(nenv)
    nenv.d.supervised_runs = supervised
    post = signed_in_request(nenv, "claude" if when == "direct" else "grok")
    if when == "at_commit":
        before(monkeypatch, access, "route_successor", lambda: hold_desk(nenv, post, "claude"))
    else:
        hold_desk(nenv, post, "claude")
        if when == "both":
            hold_desk(nenv, post, "codex")
    nenv.d.tick()
    if when == "first":
        [routed] = runs(nenv)
        assert routed["status"] == "routed" and routed["routed_to"] == "codex"
    elif when == "direct":
        [blocked] = runs(nenv)
        assert blocked["status"] == "preflight_failed" and "Sign in to the claude" in blocked["error"]
    else:
        assert not runs(nenv) and request_state(nenv, post) == "queued"
        assert deferred(nenv) == [(post["id"], dispatch.SUCCESSOR_SIGN_IN, None)]


@pytest.mark.parametrize("supervised", [False, True])
def test_held_profile_cannot_defer_a_task_its_agent_cannot_accept(nenv, supervised, monkeypatch):
    from test_c3_2c_d import deferred, handoff_world, ready

    grok, codex = handoff_world(nenv)
    grok(ready(), held=False)
    codex(ready())
    nenv.d.supervised_runs = supervised
    task = nenv.board.create_task(nenv.p["human"], nenv.sid["human"], nenv.tid, title="Install preview")
    authorized = nenv.board._task_authorization_active
    monkeypatch.setattr(nenv.board, "_task_authorization_active",
                        lambda task, agent=None: agent != "codex" and authorized(task, agent))
    post = human_post(nenv, ["grok"], task_id=task["id"], browser_requirement={
        "recipient": "grok", "target_url": URL, "execution_context": "desktop"})
    hold_desk(nenv, post, "codex")
    nenv.d.tick()
    assert not deferred(nenv)
    [blocked] = runs(nenv)
    assert blocked["status"] == "preflight_failed" and "needs desktop pickup" in blocked["error"]
