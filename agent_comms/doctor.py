"""Read-only setup checks. Never open a Board or register a session, even on the hub.

Keep diagnostics on an allowlist. In particular do not render exceptions, server
messages, runner arguments, authorization headers or browser profile paths.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import httpx

from . import agent_accounts, config, dispatch, node_release, remote
from .core import _LOADED_SOURCE_FINGERPRINT


def _live_checks(me, add):
    if me.get("paused") is True:
        add("activity", "warn", "The board is paused. No dispatch is expected.")
    c = me.get("configuration")
    if not isinstance(c, dict):
        add("configuration", "unknown", "The server did not return live settings.")
        return
    if c.get("state") == "current":
        add("configuration", "pass", "Server settings are current.")
    elif c.get("state") in ("stale", "restart_required"):
        add("configuration", "fail", "Server settings need attention. Check the dashboard configuration notice.")
    else:
        add("configuration", "unknown", "The server did not confirm that settings are current.")
    fingerprint = c.get("loaded_source_fingerprint")
    if fingerprint == _LOADED_SOURCE_FINGERPRINT:
        add("runtime", "pass", "Board and CLI Python source fingerprints match.")
    elif fingerprint:
        add("runtime", "warn", "Board and CLI source differ. Check the installed revisions before rollout.")
    inbox = c.get("prevention_inbox")
    if (not isinstance(inbox, dict) or type(inbox.get("configured")) is not bool
            or (inbox["configured"] and type(inbox.get("active")) is not bool)):
        add("prevention", "unknown", "The server did not report prevention routing.")
    elif not inbox["configured"]:
        add("prevention", "pass", "Agent prevention inbox disabled. Proposals go to the human.")
    elif inbox.get("active") is not True:
        tid = inbox.get("thread_id")
        label = f"Thread #{tid}" if type(tid) is int else "Configured thread"
        reason = "closed" if inbox.get("problem") == f"prevention_thread {tid} is closed" else "unavailable"
        add("prevention", "fail", f"{label} is {reason}. Proposals fall back to the human. "
            "Check the owner and set an open board-project thread under [unstick] on the hub.")
    elif inbox.get("forward_problem"):
        add("prevention", "fail", "Inbox active but forwarding failed. Check prevention_forward_to on the hub.")
    else:
        add("prevention", "pass", "Prevention inbox active.")


def _service(s, hub, agent, add):
    if not hub:
        if s.host not in ("127.0.0.1", "::1", "localhost") or type(s.port) is not int or not 0 < s.port <= 65535:
            raise ValueError("invalid local endpoint")
        endpoint = f"http://{'[::1]' if s.host == '::1' else s.host}:{s.port}"
    else:
        endpoint = hub
    label = "Remote hub" if hub else "Local service"
    headers = {}
    if agent is not None:
        try:
            # Never fall back to the human CLI identity or another caller's environment.
            if agent == "human" or not config.NAME_RE.fullmatch(agent):
                raise ValueError("invalid agent")
            path = config.agent_token_file(agent)
            human = config.human_token_file()
            if human.exists() and path.samefile(human):
                raise ValueError("human identity")
            headers["Authorization"] = "Bearer " + config.load_agent_token(agent)
        except (ValueError, OSError, RuntimeError):
            add("identity", "fail", "Choose a non-human agent with a valid, private agent token file.")
    try:
        response = httpx.get(endpoint + "/api/whoami", headers=headers, timeout=4,
                             follow_redirects=False, trust_env=False)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        hint = "Check the gateway and network." if hub else "Check board serve and its port."
        add("service", "fail", f"{label} unreachable. {hint}")
        return
    if not headers and response.status_code in (401, 403):
        add("service", "pass", f"{label} endpoint responded and requires authentication.")
        add("configuration", "unknown", "Use --agent NAME to check live settings and prevention routing.")
        return
    if response.status_code != 200 or not headers:
        add("service", "fail", f"{label} returned HTTP {response.status_code}. Check the endpoint and agent identity.")
        return
    try:
        me = response.json()
    except ValueError:
        me = None
    if not isinstance(me, dict) or me.get("name") != agent or me.get("is_human") is not False:
        add("identity", "fail", f"{label} did not confirm the requested non-human identity.")
        return
    add("service", "pass", f"{label} reached with the requested agent identity.")
    _live_checks(me, add)


def _skills(c, add):
    homes = {"codex": ("codex", Path.home() / ".agents"),
             "claude-code": ("claude-code", Path.home() / ".claude")}
    if custom := os.getenv("CLAUDE_CONFIG_DIR"):
        homes["CLAUDE_CONFIG_DIR"] = ("claude-code", Path(custom))
    for key in c.runner_homes:
        account = c.runner_home(key, None)
        if account and account[0] == "CLAUDE_CONFIG_DIR":
            homes["runner " + key] = ("claude-code", Path(account[1]))
    seen = set()
    for name, (client, base) in homes.items():
        if (client, base) in seen:
            continue
        seen.add((client, base))
        local = base / "skills/agent-comms"
        shipped = config.REPO_ROOT / "integrations" / client / "skill"
        files = ["SKILL.md"] + (["agents/openai.yaml"] if client == "codex" else [])
        label = f"skill {name}"
        try:
            if not all((shipped / f).is_file() for f in files):
                add(label, "unknown", "This CLI installation lacks the reference skill. Check from the source tree.")
            elif all((local / f).is_file() and (local / f).stat().st_size == (shipped / f).stat().st_size
                     and (local / f).read_bytes() == (shipped / f).read_bytes()
                     for f in files):
                add(label, "pass", "Matches this CLI revision.")
            else:
                add(label, "warn", "Missing or different. Review custom edits and run "
                    f"bash integrations/{client}/install.sh --skill-only for this account if needed.")
        except OSError:
            add(label, "unknown", "Cannot compare installed and shipped skills. Check file access.")


def _runners(c, add):
    for key, argv in c.runners.items():
        if shutil.which(argv[0]) is None:
            add(f"runner {key}", "fail", "Executable missing from this PATH. Check [dispatch.runners].")
        else:
            add(f"runner {key}", "pass", "Executable found on this PATH.")
        if dispatch.risky_flags(argv):
            add(f"permissions {key}", "warn", "Review runner options that bypass permission checks.")
        if dispatch.uses_codex(argv):
            missing = dispatch.codex_unapproved_tools(argv)
            if missing:
                add(f"tools {key}", "fail", "Check runner approvals for " + ", ".join(missing) + ".")
            else:
                add(f"tools {key}", "pass", "Standard board approvals present in runner arguments.")
            if c.sessions.enabled and c.sessions.codex:
                child_tools = tuple(t for t in dispatch.CODEX_OPT_IN_TOOLS
                                    if t.startswith("board_session_") and t != "board_session_check_result")
                missing = dispatch.codex_unapproved_tools(argv, child_tools)
                if missing:
                    add(f"children {key}", "warn", "Optional hosted-session approvals absent from runner "
                        "arguments. For child sessions check " + ", ".join(missing) + ".")
        if set(c.runner_access.get(key, ())) - set(c.access_for(key, None)):
            add(f"browser {key}", "warn", "Desktop profile not enabled. Verify sign-in in that profile before "
                "opting in with signed_in_desktop.")
    if any(not os.path.isdir(c.browser_profiles[origin]) for origin in c.desktop_profiles):
        add("browser", "fail", "A desktop profile directory is missing. Check [dispatch.browser_profiles].")
    if c.headless_browser.command and not shutil.which(c.headless_browser.command):
        add("browser", "fail", "Browser command missing from this PATH. Check [dispatch.headless_browser].")


def _projects(c, project, remote_hub, agent, add):
    projects = [os.path.abspath(os.path.expanduser(project))] if project else c.worktrees
    codex = {name: argv for name, argv in c.runners.items() if dispatch.uses_codex(argv)}
    for key in projects:
        label = f"project {ascii(key)}"
        if project and not remote_hub and agent and agent_accounts.refusal(c.agent_projects, agent, key):
            add("routing", "fail", "Agent outside [dispatch.agent_projects] for the selected project.")
        cwd = c.checkout_for(key) if remote_hub else c.run_dir(key)
        if not cwd:
            add(label, "warn", "No local node mapping. Check [dispatch.worktrees] or checkout_roots.")
        elif not os.path.isdir(cwd):
            add(label, "fail", "Missing checkout directory. Fix [dispatch.worktrees].")
        else:
            failed, unknown = [], []
            for name, argv in codex.items():
                dirs = agent_accounts.codex_workspaces(argv)
                if dirs and dirs[-1] in ("{thread}", "{prompt}"):
                    unknown.append(name)
                    continue
                # The effective --cd is independent of thread_id here. Never print its value.
                workspace = dispatch.planned_workspace(cwd, argv, thread_id=0)
                if dispatch.git_run_directory_blocker(workspace, {"PATH": os.defpath}):
                    failed.append(name)
            if unknown:
                add(label, "unknown", "Workspace depends on the request for " + ", ".join(unknown) + ".")
            if failed:
                add(label, "fail", "Cannot verify Git workspace for " + ", ".join(failed)
                    + ". Check Git, [dispatch.worktrees] and the runner's --cd or -C.")
            elif not unknown:
                add(label, "pass", "Local checkout directory available.")
        roots = c.writable_roots.get(key, [])
        if roots and not all(os.access(r, os.W_OK | os.X_OK) for r in roots):
            add(label, "fail", "Check write access for [dispatch.writable_roots] on this machine.")


def check(agent: str | None = None, project: str | None = None) -> dict:
    checks = []

    def add(name, status, detail):
        checks.append({"check": name, "status": status, "detail": detail})

    try:
        s = config.Settings.load()
        hub = remote.hub_url(s)
        _service(s, hub, agent, add)
    except (ValueError, TypeError, AttributeError, OSError, RuntimeError):
        add("settings", "fail", "Check board.toml, board.local.toml and the configured hub URL.")
    else:
        try:
            c = dispatch.DispatchConfig.from_dict(s.dispatch, settings=s)
        except (ValueError, TypeError, AttributeError, OSError, RuntimeError):
            add("dispatch", "fail", "Invalid [dispatch] settings. Check runner, account and path mappings.")
        else:
            if not c.runners and not c.nodes:
                add("dispatch", "warn", "No runners or nodes configured here. Check [dispatch] if needed.")
            if node_release.node_running(node_release.log_dir()):
                add("node", "pass", "Local node holds its process lock. Hub assignment is separate.")
            elif c.sessions.enabled or (hub and c.worktrees):
                add("node", "unknown", "No local node lock detected. Check board node and AGENT_COMMS_HOME.")
            _skills(c, add)
            _runners(c, add)
            _projects(c, project, bool(hub), agent, add)

    states = {r["status"] for r in checks}
    code = 1 if "fail" in states else 3 if "unknown" in states else 0
    return {"exit_code": code, "checks": checks}


def format_report(report: dict) -> str:
    return "\n".join(f"{r['status'].upper():7} {r['check']}  {r['detail']}" for r in report["checks"])
