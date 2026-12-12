"""Setup diagnostics against local fixtures only. No actual network service, CLI runner or board database."""
import json
import shutil
import subprocess

import httpx
import pytest

from agent_comms import cli, config, doctor
from test_dispatch_headless_browser import BROWSER, CODEX


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_COMMS_HOME", str(tmp_path / "board"))
    for var in ["AGENT_COMMS_HUB", "AGENT_COMMS_TOKEN_DIR", "AGENT_COMMS_TOKEN_FILE", "CLAUDE_CONFIG_DIR"]:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(cli, "Board", lambda *a: pytest.fail("opened the board"))
    monkeypatch.setattr(cli, "_human_token", lambda: pytest.fail("attempted human authentication"))
    monkeypatch.setattr(config, "load_agent_token", lambda name: "private-fake" if name == "codex"
                        else pytest.fail("read another token"))
    monkeypatch.setattr(doctor.node_release, "node_running", lambda path: False)
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/bin/" + name)
    calls = []
    live = {"name": "codex", "is_human": False, "paused": False, "configuration": {
        "state": "current", "loaded_source_fingerprint": doctor._LOADED_SOURCE_FINGERPRINT,
        "prevention_inbox": {"configured": False}}}

    def get(url, *, headers, trust_env, follow_redirects, timeout):
        assert not trust_env and not follow_redirects and timeout <= 5
        calls.append(url)
        if headers:
            assert headers == {"Authorization": "Bearer private-fake"}
            return httpx.Response(200, json=live)
        return httpx.Response(401)

    monkeypatch.setattr(httpx, "get", get)
    return live, calls


def statuses(report):
    return {row["check"]: row["status"] for row in report["checks"]}


def test_cli_is_read_only_and_local_anonymous_probe_does_not_use_credentials(setup, capsys, monkeypatch):
    for var in ("AGENT_COMMS_TOKEN", "BOARD_TOKEN"):
        monkeypatch.setenv(var, "must-never-use")
    with pytest.raises(SystemExit) as exc:
        cli.main(["doctor"])
    assert exc.value.code == 3
    output = capsys.readouterr().out
    assert "Local service" in output and "--agent NAME" in output and "must-never-use" not in output
    assert setup[1] == ["http://127.0.0.1:8787/api/whoami"]
    assert not config.home().exists()


@pytest.mark.parametrize("args", [["--json", "doctor"], ["doctor", "--json"]])
def test_remote_current_settings_can_have_a_closed_inbox(setup, monkeypatch, capsys, args):
    monkeypatch.setenv("AGENT_COMMS_HUB", "https://hub.example")
    setup[0]["configuration"].update(error="do-not-print", prevention_inbox={
        "configured": True, "active": False, "thread_id": 14, "problem": "prevention_thread 14 is closed"})
    with pytest.raises(SystemExit) as exc:
        cli.main([*args, "--agent", "codex"])
    assert exc.value.code == 1
    raw = capsys.readouterr().out
    result = json.loads(raw)
    assert statuses(result)["configuration"] == "pass" and statuses(result)["prevention"] == "fail"
    assert "Remote hub" in raw and "#14 is closed" in raw and "do-not-print" not in raw and "private-fake" not in raw
    assert setup[1] == ["https://hub.example/api/whoami"]


def test_active_inbox_and_failed_forwarding(setup):
    setup[0]["configuration"]["prevention_inbox"] = {"configured": True, "active": True}
    result = doctor.check("codex")
    assert result["exit_code"] == 0 and statuses(result)["prevention"] == "pass"
    setup[0]["configuration"]["prevention_inbox"]["forward_problem"] = "private"
    result = doctor.check("codex")
    assert statuses(result)["prevention"] == "fail" and "private" not in str(result)


def test_never_trust_a_human_or_mismatched_response(setup):
    assert statuses(doctor.check("human"))["identity"] == "fail"
    for mismatch in ({"name": "claude"}, {"name": "codex", "is_human": True}):
        setup[0].update(mismatch)
        result = statuses(doctor.check("codex"))
        assert result["identity"] == "fail" and "prevention" not in result


def test_bad_url_and_service_failures_keep_errors_private(setup, monkeypatch):
    monkeypatch.setenv("AGENT_COMMS_HUB", "http://denied.example")
    assert statuses(doctor.check("codex"))["settings"] == "fail"
    assert not setup[1]
    monkeypatch.delenv("AGENT_COMMS_HUB")

    def timeout(*a, **kw):
        raise httpx.ReadTimeout("private-fake")

    monkeypatch.setattr(httpx, "get", timeout)
    result = doctor.check("codex")
    assert statuses(result)["service"] == "fail" and "private-fake" not in str(result)


def test_explicit_project_checks_local_mapping_without_running_a_runner(setup, tmp_path, monkeypatch):
    project = tmp_path / "repo"
    project.mkdir()
    other = tmp_path / "another"
    other.mkdir()
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    s = config.Settings(hub="https://hub.example", dispatch={
        "runners": {"codex": CODEX}, "worktrees": {"/one": str(project), "/two": str(other)},
        "runner_access": {"codex": ["browser:https://tenant.example"]}, "headless_browser": BROWSER,
        "browser_profiles": {"https://tenant.example": {"user_data_dir": "/private-fake"}},
        "sessions": {"enabled": True, "codex": True}})
    monkeypatch.setattr(config.Settings, "load", lambda: s)
    monkeypatch.setattr(doctor.node_release, "node_running", lambda path: True)
    result = doctor.check("codex")
    checks = statuses(result)
    assert checks["project '/one'"] == "pass" and checks["project '/two'"] == "fail"
    assert checks["node"] == checks["tools codex"] == "pass"
    assert checks["children codex"] == checks["browser codex"] == "warn"
    assert "private-fake" not in str(result)
    assert "project '/two'" not in statuses(doctor.check("codex", "/one"))
    assert statuses(doctor.check("codex", "/three"))["project '/three'"] == "warn"


def test_invalid_runner_and_unapproved_tools_without_argument_disclosure(setup, monkeypatch):
    s = config.Settings(dispatch={"runners": {"codex": ["codex", "private-fake", "{prompt}"]}})
    monkeypatch.setattr(config.Settings, "load", lambda: s)
    for expected in ["tools codex", "dispatch"]:
        result = doctor.check("codex")
        assert statuses(result)[expected] == "fail" and "private-fake" not in str(result)
        s.dispatch["runners"]["codex"].pop()


def test_skill_checks_include_other_claude_accounts_and_preserve_edits(setup, monkeypatch, tmp_path):
    work = tmp_path.resolve() / "work"
    work.mkdir()
    s = config.Settings(dispatch={"runners": {"work": ["claude", "{prompt}"]},
                                  "runner_homes": {"work": str(work)}})
    monkeypatch.setattr(config.Settings, "load", lambda: s)
    for client, base in [("codex", tmp_path / ".agents"), ("claude-code", work)]:
        shutil.copytree(config.REPO_ROOT / "integrations" / client / "skill", base / "skills/agent-comms")
    checks = statuses(doctor.check("codex"))
    assert checks["skill runner work"] == checks["skill codex"] == "pass"
    assert checks["skill claude-code"] == "warn"
    custom = work / "skills/agent-comms/SKILL.md"
    custom.write_text("keep these edits")
    result = doctor.check("codex")
    assert statuses(result)["skill runner work"] == "warn" and "--skill-only" in str(result)
    assert custom.read_text() == "keep these edits"


def test_unknown_prevention_and_unconfirmed_node_do_not_report_success(setup, monkeypatch):
    s = config.Settings(dispatch={"sessions": {"enabled": True}})
    monkeypatch.setattr(config.Settings, "load", lambda: s)
    setup[0]["configuration"]["prevention_inbox"] = {"configured": True}
    result = doctor.check("codex")
    assert statuses(result)["node"] == statuses(result)["prevention"] == "unknown"
    assert result["exit_code"] == 3


def test_hub_project_policy_is_not_a_local_node_grant(setup, tmp_path, monkeypatch):
    s = config.Settings(dispatch={"agent_projects": {"codex": []}})
    monkeypatch.setattr(config.Settings, "load", lambda: s)
    assert statuses(doctor.check("codex", str(tmp_path)))["routing"] == "fail"
    s.hub = "https://hub.example"
    assert "routing" not in statuses(doctor.check("codex", str(tmp_path)))


def test_plain_and_json_report_bad_settings_without_exception_or_arguments(setup, capsys):
    config.home().mkdir()
    (config.home() / "board.toml").write_text("[dispatch.runners]\nprivate-fake = 'not an argv'\n")
    with pytest.raises(SystemExit) as exc:
        cli.main(["doctor", "--agent", "codex", "--json"])
    assert exc.value.code == 1
    result = json.loads(capsys.readouterr().out)
    assert statuses(result)["dispatch"] == "fail" and "private-fake" not in str(result)
    (config.home() / "board.toml").write_text("[server]\nprivate-fake = 1\n")
    with pytest.raises(SystemExit) as exc:
        cli.main(["doctor"])
    output = capsys.readouterr().out
    assert exc.value.code == 1 and "FAIL" in output and "private-fake" not in output


def test_each_codex_runner_checks_its_effective_workspace_without_echoing_argv(setup, tmp_path, monkeypatch):
    good = tmp_path / "checked-out"
    subprocess.run(["git", "init", "-q", str(good)], check=True)
    runners = {"relative": [*CODEX[:-1], "-Cchecked-out", "{prompt}"],
               "absolute": [*CODEX[:-1], f"--cd={good}", "{prompt}"]}
    s = config.Settings(dispatch={"runners": runners, "worktrees": {"/repo": str(tmp_path)}})
    monkeypatch.setattr(config.Settings, "load", lambda: s)
    assert statuses(doctor.check("codex"))["project '/repo'"] == "pass"
    runners["other"] = [*CODEX[:-1], "--cd", "private-workspace", "{prompt}"]
    result = doctor.check("codex")
    assert statuses(result)["project '/repo'"] == "fail"
    assert "workspace for other" in str(result) and "private-workspace" not in str(result)
    # Even a good mapped directory cannot prove an override that depends on the request.
    s.dispatch["worktrees"]["/repo"] = str(good)
    runners.clear()
    runners["one"] = [*CODEX[:-1], "-C", "{thread}", "{prompt}"]
    result = doctor.check("codex")
    assert statuses(result)["project '/repo'"] == "unknown" and result["exit_code"] == 3
