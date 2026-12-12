"""A node owns its disk and runner configuration. The hub only tests its declared paths."""
from pathlib import Path

import pytest

from agent_comms import dispatch, nodes
from agent_comms.core import Invalid
from conftest import PROJECT
from test_c3_2c_d import after_reservation, assigned, left, ready
from test_dispatch import FULL_CODEX, allow, denv, human_post, runs  # noqa: F401
from test_nodes import nenv  # noqa: F401

real_git_check = dispatch.git_run_directory_blocker


def setup_node(env, tmp_path):
    extra = tmp_path.resolve() / "node-output"
    extra.mkdir()
    env.node.config.runners["grok"] = ["codex", "exec", "{prompt}"]
    env.node.config.writable_roots = {PROJECT: [str(extra)]}
    env.node.hello()
    allow(env, agents=["grok"])
    return extra


def output(env, path):
    return human_post(env, ["grok"], refs=[{"kind": "output", "path": str(path)}])


def test_node_output_root_and_mapped_checkout(nenv, tmp_path):
    extra = setup_node(nenv, tmp_path)
    paths = [str(extra / "results"), nenv.node_dir + "/out.txt"]
    human_post(nenv, ["grok"], refs=[{"kind": "output", "path": p} for p in paths])
    nenv.d.tick()
    [run] = assigned(nenv)
    assert run["outputs"] == paths
    assert nodes.assignments(nenv.board, nenv.p["laptop"])["runs"] == []  # old process, same identity
    assert nodes.assignments(nenv.board, nenv.p["laptop"], output_paths=1)["runs"][0]["outputs"] == paths
    nenv.node.tick()
    [call] = nenv.node_spawner.calls
    assert call["cwd"] == nenv.node_dir and any(str(extra) in arg for arg in call["argv"])


def test_wrong_node_cannot_vouch_for_an_output(nenv, tmp_path):
    from test_c3_2c_d import node
    extra = setup_node(nenv, tmp_path)
    nenv.d.config.nodes["desk"] = {"projects": [PROJECT], "agents": ["grok"]}
    node(nenv, "desk")
    nenv.clock.advance(1)
    nodes.hello(nenv.board, nenv.p["desk"], [PROJECT], ["grok"], 1, output_paths={"dirs": {}, "roots": {}})
    charged = left(nenv)
    output(nenv, extra / "result")
    nenv.d.tick()
    [run] = runs(nenv)
    assert run["status"] == "preflight_failed" and "node desk" in run["error"]
    assert left(nenv) == charged and assigned(nenv) == []


@pytest.mark.parametrize("failure", ["removed", "escape", "no_git", "no_dir", "revoked"])
def test_node_rechecks_on_its_own_disk_and_blocks_once(nenv, tmp_path, monkeypatch, failure):
    extra = setup_node(nenv, tmp_path)
    post = output(nenv, extra / "nested" / "file")
    nenv.d.tick()
    if failure == "removed":
        extra.rmdir()
    elif failure == "no_dir":
        nenv.node.config.worktrees.clear()
    elif failure == "escape":
        (extra / "nested").symlink_to(tmp_path)
    elif failure == "revoked":
        nenv.node.config.writable_roots.clear()
    else:
        monkeypatch.setattr(dispatch, "git_run_directory_blocker", real_git_check)
    nenv.node.tick()
    assert nenv.node_spawner.calls == []
    nenv.d.tick()
    [r] = runs(nenv)
    code = "checkout_unavailable" if failure in ("no_git", "no_dir") else "output_unavailable"
    assert r["node_preflight"] == code
    [req] = nenv.board.get_post(nenv.p["human"], post["id"])["requests"]
    assert req["state"] == "blocked" and f"{code} on node laptop" in req["reason"]


def test_supervised_node_output_mapping_changes_before_publication(nenv, tmp_path, monkeypatch):
    extra = setup_node(nenv, tmp_path)
    paths = nenv.node._output_paths()
    def hello(value):
        nodes.hello(nenv.board, nenv.p["laptop"], [PROJECT], ["grok"], 1, run_attempts=ready(), output_paths=value)
    hello(paths)
    nenv.d.supervised_runs = True
    charged = left(nenv)
    post = output(nenv, extra / "result")
    after_reservation(monkeypatch, nenv, lambda: hello({"dirs": {}, "roots": {}}))
    nenv.d.tick()
    assert left(nenv) == charged and assigned(nenv) == []
    hello(paths)
    nenv.d.tick()
    [r] = assigned(nenv)
    assert r["outputs"] == [str(extra / "result")] and r["supervised"]
    nodes.report(nenv.board, nenv.p["laptop"], r["run_id"], "ended", attempt=r["attempt"],
                 disposition="released", go=False, error="output_unavailable")
    nenv.d.tick()
    [req] = nenv.board.get_post(nenv.p["human"], post["id"])["requests"]
    assert req["state"] == "blocked" and "output_unavailable on node laptop" in req["reason"]


@pytest.mark.parametrize("path", ["/", "../a", "/a/../b", "/a/.", "/x//y", "/x\n"])
def test_invalid_node_root_is_not_accepted(nenv, path):
    with pytest.raises(Invalid):
        nodes.hello(nenv.board, nenv.p["laptop"], [PROJECT], ["grok"], 1,
                    output_paths={"dirs": {}, "roots": {"grok": {PROJECT: [path]}}})


def test_scoped_runner_does_not_advertise_roots(nenv, tmp_path):
    setup_node(nenv, tmp_path)
    nenv.node.config.runners["grok"] = ["claude", "-p", "{prompt}"]
    nenv.node.config.claude_tool_projects = [PROJECT]
    assert nenv.node._output_paths()["roots"] == {}


def test_an_old_hub_that_rejects_output_paths_still_gets_other_hello_fields(nenv):
    import httpx
    sent, real = [], nenv.node.client.request
    def old(method, path, **kw):
        body = kw["json"]
        sent.append(dict(body))
        if "output_paths" in body:
            return httpx.Response(422, request=httpx.Request(method, "http://hub" + path),
                                  json={"detail": [{"loc": ["body", "output_paths"], "type": "extra_forbidden"}]})
        return real(method, path, **kw)
    nenv.node.client.request = old
    nenv.node.hello()
    nenv.node.hello()
    assert [("output_paths" in b) for b in sent] == [True, False, False]


@pytest.mark.parametrize("supervised", [True, False])
def test_old_node_cannot_receive_declared_outputs(nenv, supervised):
    assert nenv.node.config.worktrees[PROJECT] != PROJECT
    nodes.hello(nenv.board, nenv.p["laptop"], [PROJECT], ["grok"], 1,
                run_attempts=ready() if supervised else None)
    nenv.d.supervised_runs = supervised
    allow(nenv, agents=["grok"])
    charged = left(nenv)
    output(nenv, PROJECT + "/result")
    nenv.d.tick()
    [run] = runs(nenv)
    assert run["status"] == "preflight_failed" and "upgrade and restart node laptop" in run["error"]
    assert left(nenv) == charged and assigned(nenv) == []


@pytest.mark.parametrize("valid", [True, False])
def test_node_checks_rendered_codex_workspace(nenv, tmp_path, monkeypatch, valid):
    workspace = tmp_path / "other"
    workspace.mkdir()
    checked = []
    monkeypatch.setattr(dispatch, "git_run_directory_blocker", lambda cwd, env: checked.append(cwd))
    nenv.node.config.runners["grok"] = ["codex", "exec", "--cd", str(workspace), "{prompt}"]
    nenv.node.hello()
    allow(nenv, agents=["grok"])
    output(nenv, (workspace if valid else Path(nenv.node_dir)) / "file")
    nenv.d.tick()
    nenv.node.tick()
    assert checked == [str(workspace)] and bool(nenv.node_spawner.calls) is valid
    if not valid:
        nenv.d.tick()
        assert runs(nenv)[0]["node_preflight"] == "output_unavailable"


@pytest.mark.parametrize("case", ["valid", "wrong_output", "changed"])
def test_local_checks_rendered_codex_workspace(denv, tmp_path, monkeypatch, case):
    monkeypatch.setenv("HOME", str(tmp_path / "fakehome"))
    workspace = Path(denv.workdir) / "sub"
    workspace.mkdir()
    checked = []

    def check(cwd, env):
        checked.append(cwd)
        if case == "changed" and len(checked) == 2:
            return "Git checkout changed"
    monkeypatch.setattr(dispatch, "git_run_directory_blocker", check)
    denv.config.runners["codex"] = FULL_CODEX[:2] + ["--cd=sub"] + FULL_CODEX[4:]
    allow(denv, agents=["codex"])
    target = (workspace.parent if case == "wrong_output" else workspace) / "file"
    human_post(denv, ["codex"], refs=[{"kind": "output", "path": str(target)}])
    denv.d.tick()
    assert checked == [str(workspace)] * (1 if case == "wrong_output" else 2)
    assert bool(denv.spawner.calls) is (case == "valid")
    if case == "changed":
        assert "Git checkout changed" in runs(denv)[0]["error"]

def test_node_downgrade_at_ordinary_publication_refunds_the_reservation(nenv, tmp_path, monkeypatch):
    extra = setup_node(nenv, tmp_path)
    charged = left(nenv)
    output(nenv, extra / "result")
    after_reservation(monkeypatch, nenv, lambda: nodes.hello(nenv.board, nenv.p["laptop"], [PROJECT], ["grok"], 1))
    nenv.d.tick()
    assert left(nenv) == charged and assigned(nenv) == []
    nenv.d.tick()
    assert any("upgrade and restart node laptop" in r.get("error", "") for r in runs(nenv))


@pytest.mark.parametrize("separator", ["/./", "//"])
@pytest.mark.parametrize("outcome", ["ordinary", "inside", "outside"])
def test_legacy_mapping_defers_to_the_node_without_breaking_hello(nenv, tmp_path, separator, outcome):
    folder = Path(nenv.node_dir)
    nenv.node.config.worktrees[PROJECT] = str(folder.parent) + separator + folder.name
    nenv.node.hello()
    allow(nenv, agents=["grok"])
    if outcome == "ordinary":
        human_post(nenv, ["grok"])
    else:
        output(nenv, (tmp_path if outcome == "outside" else folder) / "result")
    nenv.d.tick()
    assert len(assigned(nenv)) == 1
    nenv.node.tick()
    if outcome == "outside":
        assert not nenv.node_spawner.calls
        nenv.d.tick()
        assert runs(nenv)[0]["node_preflight"] == "output_unavailable"
    else:
        assert len(nenv.node_spawner.calls) == 1
