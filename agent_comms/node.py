"""`board node`: run agents on this machine for the hub's dispatcher (nodes.py has the protocol).

The node connects out to the hub (`--hub`, e.g. https://server.tailnet.ts.net through `board gateway`, or
http://127.0.0.1:8787 on the hub's own machine) with its own token, a node identity created on the hub with
`board create-agent <name> --runtime node`. Everything it runs comes from THIS machine's own `[dispatch]` settings
(board.toml + board.local.toml here): `runners` (any agent CLI: an argv template with {prompt}, {project},
{thread}), `env`, `worktrees` (hub project path -> directory here), `writable_roots`, `claude_tool_projects`,
`max_concurrent`, `headless_browser`. From the hub it takes only the assignment: which agent, which project, the thread
id, the prompt text the hub's dispatcher wrote and, for browser-bound work, the origins the hub bound. A project or
runner this machine does not have is reported as a failed start, never improvised. A browser-bound run gets this
machine's own scoped headless browser (dispatch.headless_browser_overrides), allowed exactly the plain origins in the
assignment, writing only into a fresh `<run id>-browser` directory that is removed once the run has ended.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import httpx

import threading

from . import access, agent_accounts, dispatch, hostlog, node_release, node_runs, shimjournal, supervisor_state
from .dispatch import (DispatchConfig, _signal_group, child_env, codex_config_conflict, headless_browser_overrides,
                       plain_origins, probe_process, process_start, remove_browser_output, render_argv,
                       browser_output_path, make_browser_output,
                       signed_in_browser_overrides, signed_in_profile, spawn_piped, spawn_process, stop_verified,
                       with_headless_browser, with_managed_env, with_writable_roots)
from .node_groups import POST_KILL_SECONDS, POST_KILL_STEP, key
from .node_sessions import SessionRunner
from .core import Invalid
from .nodes import clean_refusal, under_roots, validate_output_paths
from .session_host import STATE_FILE as SESSION_STATE_FILE, SessionHost

log = hostlog.get("agent_comms.node")     # (host-side logging: every line a deferred record, hostlog)
# (Review round 3, R19, A5) the logger the node hands to the two dispatch helpers it calls (`remove_browser_output`,
# `with_managed_env`): dispatch's own logger name, through hostlog; called without it (`board dispatch`), they keep
# dispatch's plain logger
DISPATCH_LOG = hostlog.get("agent_comms.dispatch")

HELLO_SECONDS = 10.0
MAX_HELD_CHECKOUTS = 50     # (R2) at most this many held checkouts are sent (the hub keeps up to nodes.MAX_ITEMS)
MAX_WAITERS = 200           # (the bot's finding) per waiter list: the hub's own limit, nodes.MAX_ITEMS (a test pins it)
STATUS_JOIN_SECONDS = 2.0   # (R5 S4) the bound on joining each status thread at the node's shutdown


def _fence_reason(state: str, supervised: bool) -> str:
    """(Supervisor review fixes, R2) Why a LIVE node's checkout admits no work now, in a person's words."""
    if state == "held" and supervised:
        return ("a supervised session's process group there was not proved gone (its supervisor was lost, or its turn "
                "expired): restart the node, then see board node-held there")
    if state == "held":
        return "a process group there was not proved gone: it stays held for the life of this node process"
    if state == "fenced":
        return "a process group there is being released (its proof is being checked)"
    if state == "provisional":
        return "a supervised launch is starting there"
    return "a process group of this node is being stopped there"
# Without hub contact this long, the node stops its own runs: the hub counts them lost after
# nodes.NODE_LOST_SECONDS (180 s) and may start a replacement, which must never run beside the original.
SELF_STOP_SECONDS = 90.0     # leaves room for a hung hub call (CALL_TIMEOUT) and the kill grace before 180 s
CALL_TIMEOUT = httpx.Timeout(20, connect=5)
STATE_FILE = "node-runs.json"   # run id -> {pid, proc_start}: what a restarted node must clean up


@dataclass
class _Local:
    run_id: str
    child: Any
    started: float
    timeout: float
    grace: float
    terminated_at: float | None = None
    killed: bool = False
    cwd: str | None = None   # the run's checkout, inspected when the run ends (checkout_state)
    browser_out: str | None = None  # the browser output directory this start made (removed when the run ends)
    exit_code: int | None = None    # its leader's, once it went while members of its group were left
    terminating: bool = False       # SIGTERM sent
    key: Any = None                 # (C1, A3) its checkout's registry key, the one its entry was made under
    # (C3-2c-a) a supervised attempt's owner (node_runs.SupRun; `child` None): stopped by command only, judged gone by
    # its supervisor's proof only. None (every production node): an ordinary child, as on main
    sup: Any = None


def checkout_state(cwd: str | None) -> dict | None:
    """What the hub needs to let a later run take over this run's work (workstreams._inactive): whether the
    checkout is clean, inspected here because the hub cannot see this machine's disk."""
    if not cwd or not os.path.isdir(cwd):
        return None
    from . import workstreams
    try:
        blocker = workstreams.checkout_blocker(cwd)
    except Exception as e:
        blocker = f"checkout could not be inspected: {type(e).__name__}"
    return {"clean": blocker is None, "detail": (blocker or "")[:300], "path": os.path.realpath(cwd)[:4096]}


class NodePreflightError(Exception):
    """A fixed code, safe to send to the hub without local paths or subprocess output."""


class Node:
    def __init__(self, client: httpx.Client, config: DispatchConfig, log_dir: Path,
                 spawner: Callable[..., Any] = spawn_process, clock: Callable[[], float] = time.monotonic,
                 probe: Callable[[Any, Any], str] = probe_process, start_of: Callable[[int], Any] = process_start,
                 signal_group: Callable[[int, int], None] = _signal_group, sleep: Callable[[float], None] = time.sleep,
                 session_spawner: Callable[..., Any] = spawn_piped,
                 session_group_alive: Callable[[int], bool] | None = None,
                 state: "supervisor_state.State | None" = None,
                 supervised_runs: "node_runs.RunSupervision | None" = None):
        self.client, self.config, self.log_dir, self.spawner, self.clock = client, config, log_dir, spawner, clock
        # (Supervisor review fixes, R3) WHERE this node's supervision state is, decided once, before the restore
        # (`_run` resolves it before taking the node's locks and passes it in; a caller that does not is resolved here)
        self.state = state if state is not None else supervisor_state.resolve(log_dir)
        self.probe, self.start_of, self.signal_group, self.sleep = probe, start_of, signal_group, sleep
        self.session_group_alive = session_group_alive
        from .session_host import group_alive
        self.group_alive = session_group_alive or group_alive       # a run's process group, too
        # (Ownership until verified exit, C1) the membership half of the release rule's proof (node_groups
        # `group_absent`); with a group probe of its own (a test's fake processes), absence by that probe
        from .node_groups import group_absent
        self.group_absent = (lambda pgid: not session_group_alive(pgid)) if session_group_alive else group_absent
        # Hosted sessions (node_sessions.py), only with [dispatch.sessions] enabled = true. They share this node's log
        # directory, and have their own loop and thread: tick() below never touches them.
        self.sessions: SessionRunner | None = SessionRunner(
            client, config, log_dir, clock=clock, self_stop_seconds=SELF_STOP_SECONDS, spawner=session_spawner,
            probe=probe, start_of=start_of, signal_group=signal_group, sleep=sleep,
            # (C3-2b-5) supervision's location is the one resolved above, which the restore below reads
            supervision_state=self.state,
            **({} if session_group_alive is None else {"group_alive": session_group_alive}),
        ) if config.sessions.enabled else None
        # The node's one registry of the process groups it started and has not seen gone (node_groups): its hosted
        # sessions' and its dispatched runs'. Nothing is started in a directory that holds one being stopped.
        from .node_groups import Groups
        restored: list = []     # (C3-3) the records the restore below installs HELD, for the restore watch
        self.groups = self.sessions.host.groups if self.sessions is not None else Groups()
        closed = shimjournal.restore(self.groups, self.state.root, restored)
        if self.state.refusal is not None:
            # (Supervisor review fixes, R3; ruling S2) an unusable location, or records left at another one: what is at
            # this one is restored and held all the same, and admission is closed for the whole node with THIS reason
            # (preferred: a journal that could not be read at an unusable root does not replace it)
            self.groups.close_admission(self.state.refusal, prefer=True)
            log.warning("this node admits no work (no session and no run starts): %s", self.state.refusal)
        # (Ownership C3-2b-1) RESTORE AND RESERVE, the first thing once the shared registry exists: before any thread
        # starts, any hub contact and any admission of work (`recover`, the session runner's start, `hello`, `tick`
        # all come after `Node(...)` returns: `_run`), whether or not hosting is on. Every supervised launch in the
        # journal is a HELD reservation in that registry: neither a session nor a run is admitted in its checkout,
        # and nothing releases it in this process. Its pid is never probed or signalled (`recover` reads only the
        # legacy state files). An unreadable journal closes admission for the whole node: said once, and the node
        # stays up and reports as usual. With no journal (nothing writes one yet) nothing changes.
        if closed is not None:
            log.warning("the supervised-launch journal cannot be read (%s): this node admits no work (no session "
                        "and no run starts) until it is repaired and the node restarted", closed)
        # (Sol's check of 72ec6de) Every launch record this node could hold was restored: the journal was read whole, at
        # the one location the state names (no records left at another). Else an attempt started earlier may have a
        # record this process never saw, so the ABSENCE of an owner proves nothing: no marked assignment is started or
        # no-GO reported for the life of this process (`node_runs.knows_all`)
        self.journal_whole = closed is None and self.state.refusal is None
        self._journal_wait_said = False
        # (Ownership C3-3) the restored launches, PROVED gone (or handed to a person) after the start: a watch the node's
        # loop steps (`tick`), whose reads and removals run on its own workers. None with an empty journal: nothing
        # differs from before then (not even the boot identity is read)
        from . import shimrestore
        self.restored = shimrestore.watch_from_start(self.groups, log_dir, restored, clock, config.kill_grace_seconds,
                                                     journal_dir=self.state.root, owned=self.state.root_owned)
        self._restore_said: set[str] = set()
        self._held_refused = False      # (C3-3) this hub refused the held launches in a hello: not sent again
        self._held_runs_refused = False     # (C3-2c-b-2) ... and the held runs
        self._paths_refused = False
        self._run_attempts_refused = False  # (C3-2c-c part 2) ... and the run-attempt capability
        self.hub_marked = False     # (Sol's review of fb13118, 3) the last hello's answer said marked runs wait here
        self.hub_speaks = False     # (... 2) the last fetch's answer affirmed the run-attempt protocol
        # (Supervisor review fixes, R2 and R5 S1) this hub refused the live held checkouts / the closed admission in a
        # hello: not sent again
        self._checkouts_refused = self._closed_refused = False
        self._cut_refused = False       # (Part 0, P4) this hub refused the count of cut waiters: not sent again
        # (R2, R5 S1, R5 S4; Sol's plan check, point 4) THE status owner: one step (`status_step`) applies the restore
        # watch and computes what is held now; hello and status readers take its memory-only snapshot (no release
        # tokens). Production runs it on its own thread (`start_status`), never behind hub calls; without that thread
        # (tests) `tick` steps it, as before
        self.status_snapshot: dict = {"held_launches": [], "held_checkouts": [], "admission_closed": None}
        self._status_thread: threading.Thread | None = None
        # (A threading.Event: its own lock is held only inside set/is_set/wait; nothing is logged, no I/O and no other
        # lock is taken under it. DESIGN_NOTES "Supervisor review fixes", the status owner's threads and event)
        self._status_stop = threading.Event()
        self._status_writer: threading.Thread | None = None     # (the one `node-status-publish` write in flight)
        self._status_publishing = False
        self._status_published: dict | None = None
        self._supervisor_refused = False    # (C3-2b-5) this hub refused the supervisor status: not sent again
        self.running: dict[str, _Local] = {}
        self.waits_said: set[str] = set()   # runs whose wait for a stopping process group the log has said (once each)
        self.waiting_runs: dict[str, str] = {}  # (R2) assigned runs waiting on a fenced checkout -> that checkout
        self.report_usage = False       # the hub's last hello answer asked for usage (account_pools.py)
        self.last_hello = float("-inf")
        self.last_contact = clock()
        self.unreported: list[str] = []   # runs recover() ended locally, to report once the hub answers
        self.unreported_cwd: dict[str, str] = {}   # their checkouts, from the state file, inspected for that report
        # (C3-2c-c part 2) `[dispatch.runs] supervisor`, read here at the node's start, is the ONE way in: it decides
        # ADMISSION of new supervised attempts (`run_admit`). The machinery (`run_sup`) is built with the key on, OR when
        # this node already owns run state (a run's launch record restored at this start, or a run outbox left by an
        # earlier process), so an attempt admitted under the key is recovered, stopped, released and replayed whatever
        # the key says now. With the key off and no such state (every node that never ran one) nothing of it is built:
        # every run path, hello and fetch is main's. `supervised_runs` is a TEST-ONLY hook for its parts (journal,
        # marker directory, timings); it never admits by itself (C3-2c-a's seam, now the key's helper)
        self.run_admit = config.runs.supervisor is True
        from . import run_outbox as _run_outbox
        owns_runs = (any(getattr(r, "run", None) is not None for r in restored)
                     or os.path.lexists(os.path.join(self.state.root, _run_outbox.OUTBOX_DIR)))
        # (Sol's review of 874c511, finding 4) never on a root this node does not own (`take` could not lock it): no run
        # outbox is reconciled, swept, sent or taken there; its run records are restored and held, as every record there
        self.run_sup = None if not (self.run_admit or owns_runs or supervised_runs is not None) \
            or not self.state.root_owned else node_runs.resolve(
            supervised_runs or node_runs.RunSupervision(), self.state,
            self.sessions.host.supervision if self.sessions is not None else None)
        self.run_owner = None if self.run_sup is None else node_runs.RunOwner(self)
        self.sup_parked: dict[str, Any] = {}        # run id -> a supervised attempt that never reached its receiver
        self.sup_unreported: dict[str, dict] = {}   # run id -> a released attempt's ended report, not yet taken
        self.sup_snapshot: tuple = ()               # (node_runs.publish) the supervised attempts, one entry each
        # (C3-2c-b-2) the released attempts' durable dispositions (run_outbox.py), beside the journal: only with the
        # seam. Reconciled HERE, once, before any worker can write (the run owner and the restore watch start later)
        self.outbox: Any = None
        self.sup_outbox_runs: set[str] = set()      # runs with a disposition in the outbox (not yet taken)
        # (Sol's check of 17814fa) the hub attempts already released here (any outbox entry, a refused or voided one
        # included): an ATTEMPT fence, apart from run-wide ownership. Never started again, never no-GO reported
        self.sup_done_attempts: set[str] = set()
        # (The independent review of 6ba07fa, ruling 1) FAIL CLOSED: True only once THIS pass's read of the outbox
        # succeeded (`node_runs._read`, at the start of each pass, before any assignment is looked at); until then no
        # marked assignment is started or no-GO reported. And the attempts unreadable entries name by their file names
        self.outbox_read = False
        self.outbox_unread_said = False
        self.sup_unreadable_attempts: set[str] = set()
        self.outbox_problems = 0                    # (Sol's review of fb13118, 6) unreadable entries at the last read
        self.outbox_unattributed = False            # (Sol's review of c4a2f05, 4) one of them names no attempt
        self.outbox_said: set[str] = set()          # unreadable entries already said
        self.evidence_said: set[tuple] = set()      # (attempt, phase) of REFUSED and VOIDED entries already said
        self._held_said: dict[str, str] = {}        # run -> the hold last reported for its restored attempt
        if self.run_sup is not None:
            from . import run_outbox
            self.outbox = run_outbox.outbox_for(os.path.dirname(self.run_sup.journal.directory))
            try:
                start_restored = [] if self.restored is None else [
                    (r.hub_attempt, r.run) for r in list(self.restored.pending.values())]
                # (Sol's check of 72ec6de) the restored attempts are left PREPARED here as on every later pass (they are
                # live: their own launch's removal is the restore watch's), so another launch's prepared entry for the
                # same attempt is never promoted by its own record's absence
                # (Sol's check of 0aa3bdf) and with the journal not restored whole, NO prepared entry is promoted: its
                # record's absence from the journal this node selected proves nothing (it may be at the old location)
                entries, problems = self.outbox.reconcile(
                    self.run_sup.journal, skip={a for a, _ in start_restored if a is not None},
                    only=None if self.journal_whole else frozenset())
                # (The independent review of 06af4bf, finding 5) a REFUSED entry owns no run; it is kept as evidence and
                # said once per node start (its run, attempt and the hub's status; nothing of the hub's answer); a
                # VOIDED one too (the independent review of 6ba07fa, ruling 2). The fence is filled here as at each read
                node_runs._view(self, entries, problems, start_restored)
            except Exception as e:
                log.warning("the run outbox could not be reconciled at the start (%s); retried on every pass",
                            hostlog.facts(e))
            if self.restored is not None:
                self.restored.outbox = self.outbox

    # ------------------------------------------------------------ local state (survives a node restart)

    def _state_path(self) -> Path:
        return self.log_dir / STATE_FILE

    def _load_state(self) -> dict:
        try:
            data = json.loads(self._state_path().read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_state(self) -> None:
        self.log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        # (C3-2c-a, A4) a supervised attempt never enters the legacy recovery inputs (no pid, no start identity, no
        # checkout, no browser output): its journal record is its restart's (C3-3). With the seam unset every `sup` is
        # None, so the file is main's
        data = {rid: {"pid": getattr(l.child, "pid", None),
                      "proc_start": getattr(l, "proc_start", None), "cwd": l.cwd,
                      **({"browser_out": l.browser_out} if l.browser_out else {})}
                for rid, l in self.running.items() if l.sup is None}
        tmp = self._state_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self._state_path())

    def recover(self) -> list[str]:
        """At startup, before any hub contact: runs an earlier node process on this machine left. Each still-live
        leader it can verify is terminated, then its group killed after the grace period. Their ends are reported once
        the hub answers (tick). Returns their run ids. (Known limit, C1: a group whose leader is already gone, with
        members left, is not verified here and so not signalled, and its entry is dropped below; restoring such a
        reservation before admitting work is C3's.)"""
        left = self._load_state()
        stop_verified([(d.get("pid"), d.get("proc_start")) for d in left.values() if isinstance(d, dict)],
                      probe=self.probe, signal_group=self.signal_group, sleep=self.sleep,
                      grace=self.config.kill_grace_seconds)
        for rid, d in left.items():
            # The output of each run this node verified from its own state (its process group stopped above): the
            # exact directory the run recorded, else main's name for it. Nothing else in the log folder is touched:
            # a leftover no state names stays (each attempt's fresh name keeps a retry clear of it).
            out = d.get("browser_out") if isinstance(d, dict) else None
            self._remove_browser_output(rid, out if isinstance(out, str) else self.log_dir / f"{rid}-browser")
        self.unreported = list(left)
        self.unreported_cwd = {rid: d["cwd"] for rid, d in left.items()
                               if isinstance(d, dict) and isinstance(d.get("cwd"), str)}
        self._save_state()
        if self.sessions is None:
            self._stop_left_sessions()      # with hosting on, the session runner's own recover() does this (run)
        return list(left)

    def _stop_left_sessions(self) -> None:
        """Hosting is off on this machine now, but an earlier node process may have hosted sessions and died with
        their processes up (node-sessions.json). They are stopped as a hosting node stops them at its start
        (`SessionHost.recover`: only a pid verified by its start time, its group killed, a bounded wait), which leaves
        that file with no entries. Nothing is hosted, advertised or started for this, and with no such file nothing
        is done and nothing is created. A failure here never keeps the node from starting."""
        if not (self.log_dir / SESSION_STATE_FILE).exists():
            return
        try:
            SessionHost(self.config, self.log_dir, clock=self.clock, probe=self.probe, start_of=self.start_of,
                        signal_group=self.signal_group, sleep=self.sleep,
                        **({} if self.session_group_alive is None else {"group_alive": self.session_group_alive}),
                        ).recover()
        except Exception:
            log.exception("could not stop the session processes an earlier node process left")

    def _flush_unreported(self) -> None:
        """Report the runs recover() stopped. A report the hub refuses (4xx: it no longer knows the run, e.g. pruned
        after a long outage) is dropped; network errors and 5xx are retried next pass. Never blocks the rest of tick."""
        for rid in list(self.unreported):
            try:
                c = checkout_state(self.unreported_cwd.get(rid))
                self._call("POST", f"/api/nodes/runs/{rid}", json={
                    "state": "ended", "error": "node restarted while the run was going; its process was stopped",
                    **({"checkout": c} if c is not None else {})})
            except Exception as e:
                status = getattr(getattr(e, "response", None), "status_code", None)
                if isinstance(status, int) and 400 <= status < 500:
                    log.warning("hub refused the report for run %s (%s); dropping it", rid, status)
                    self.unreported.remove(rid)
                    continue
                return      # hub unreachable or failing: retry next pass (hello below raises and is logged)
            self.unreported.remove(rid)

    # ------------------------------------------------------------ hub calls

    def _call(self, method: str, path: str, **kw) -> Any:
        r = self.client.request(method, path, **kw)
        r.raise_for_status()
        self.last_contact = self.clock()
        return r.json()

    def _headless_blocker(self, agent: str, runtime: str | None) -> str | None:
        """Why this machine cannot attach the scoped headless browser to this agent's runner, else None."""
        if not self.config.headless_browser_for(agent, runtime):
            return "this machine gives that runner no headless browser ([dispatch.headless_browser])"
        env = child_env(agent, self.config, runtime=runtime)
        if shutil.which(self.config.headless_browser.command, path=env.get("PATH")) is None:
            return "required headless browser command is unavailable"
        return codex_config_conflict(env)

    def headless_runners(self) -> list[str]:
        """The runner keys this machine can give a scoped headless browser now (reported in hello)."""
        return sorted(k for k in self.config.headless_browser.runners
                      if k in self.config.runners and self._headless_blocker(k, k) is None)

    def _output_paths(self) -> dict:
        """Advertise effective output roots, never raw config or roots withheld from a scoped runner."""
        roots = {}
        for key, template in self.config.runners.items():
            for project in self.config.writable_roots:
                if project not in self.config.worktrees and not under_roots(project, self.config.checkout_roots):
                    continue
                extra = self.config.extra_roots(template, project)
                if extra:
                    roots.setdefault(key, {})[project] = extra
        dirs = {p: d.rstrip("/") for p, d in self.config.worktrees.items() if p != d.rstrip("/")}
        # A custom workspace can be relative to the selected checkout or use a thread placeholder.
        # Only the node can resolve it reliably, after rendering the assignment's actual argv.
        deferred = [key for key, template in self.config.runners.items() if dispatch.uses_codex(template)
                    and (dirs_arg := agent_accounts.codex_workspaces(template)) and dirs_arg[-1] != "{project}"]
        paths = {"dirs": dirs, "roots": roots} | ({"deferred": deferred} if deferred else {})
        try:
            return validate_output_paths(paths, [p.rstrip("/") or "/" for p in self.config.worktrees],
                                         list(self.config.runners))
        except Invalid:
            # Existing mappings may contain dots, repeated separators or symlink-sensitive
            # parents. Never rewrite them or break the heartbeat. Use the actual disk checks.
            return {"dirs": {}, "roots": {}, "deferred": sorted(self.config.runners)}

    def hello(self) -> dict:
        body = {"projects": sorted(self.config.worktrees), "runners": sorted(self.config.runners),
                "max_concurrent": self.config.max_concurrent}
        if not self._paths_refused:
            body["output_paths"] = self._output_paths()
        if self.config.checkout_roots:   # only then: a hub older than this field refuses any hello that carries it
            body["checkout_roots"] = list(self.config.checkout_roots)
        headless = self.headless_runners()
        if headless:    # only then: a hub older than this field refuses any hello that carries it
            body["headless_browser"] = headless
        held = {k: v for k in self.config.runner_access if k in self.config.runners
                and (v := self.config.access_for(k, k))}   # never a headless-profile-only sign-in (access_for)
        if held:        # only then: a hub older than this field refuses any hello that carries it
            body["access"] = held
        if self.config.runner_homes:    # only then (and see below): the account folder each runner uses, path only
            body["homes"] = dict(sorted(self.config.runner_homes.items()))
        if self.sessions is not None:   # only then: a hub older than this field refuses any hello that carries it
            body["sessions"] = {"max_live": self.config.sessions.max_live}
            # This node speaks the child-session protocol (hosted_tree.py). `runners`: for each runner a child
            # session can really be started from here, the access words it can be started at, as session
            # preparation itself decides (session_host.child_words: an adapter for its CLI, a template the adapter
            # accepts, `full` only where this machine allows it). A hub from before the field refuses the hello;
            # hubs are upgraded before nodes.
            # `dirs`: a runner that names its own directory (a Codex runner's `--cd` with a path) can be a session
            # only there. Its words are those it has in that directory, and the hub holds a child of it against
            # the directory the parent runs in.
            from .session_host import child_words, runner_dir
            words = {k: child_words(self.config, template) for k, template in sorted(self.config.runners.items())}
            # 2: spawn too; 3: it also keeps a full-access session's parent up while the hub says results wait for
            # that session (node_sessions `results_waiting`), so a session may be started under a full-access child;
            # 4: it restarts a turn in flight; 5: it steers into one (node_sessions SESSION_PROTOCOL)
            from .node_sessions import SESSION_PROTOCOL
            body["session_host"] = {"tree": SESSION_PROTOCOL, "runners": {k: w for k, w in words.items() if w}}
            dirs = {k: runner_dir(self.config.runners[k]) for k in body["session_host"]["runners"]}
            if any(dirs.values()):      # only then: the key is newer than the rest
                body["session_host"]["dirs"] = {k: d for k, d in dirs.items() if d}
        usage = self.sessions.usage_report() if self.sessions is not None and self.report_usage else {}
        if usage:       # only for a hub whose last answer asked (`report_usage`: it has account pools)
            body["usage"] = usage
        # (Ownership C3-3) the supervised launches restored at the start and still held, with why: only while there
        # are any (a node with an empty journal sends exactly what it sent before), for the human's view on the hub
        # (Sol's plan check, point 4) from the status owner's snapshot (memory only, no release token); without the
        # owner's thread (tests), taken now, without stepping the watch, on this same loop thread (the owner then)
        if self._status_thread is None:
            self.status_snapshot = self._snapshot()
        snap = self.status_snapshot
        held = snap["held_launches"] if not self._held_refused else []
        if held:
            body["held_launches"] = [dict(h) for h in held]
            # (C3-2c-b-2, B12) the runs among them, apart (the held entries' keys stay exact for every hub); only when
            # there is one, so a node with no run's record sends exactly what it sent before
            runs = snap.get("held_runs") or []
            if runs and not self._held_runs_refused:
                body["held_runs"] = [dict(h) for h in runs]
        # (Supervisor review fixes, R2) the checkouts held or being stopped in this LIVE node, with why, the session
        # that held each and the work waiting on it; (R5 S1) a closed admission, with its reason. Only while there is
        # something to say: a node with nothing held sends exactly what it sent before
        if snap["held_checkouts"] and not self._checkouts_refused:
            checkouts = [dict(h) for h in snap["held_checkouts"]]
            # (Part 0, P4) the count of waiters cut from a list, apart from the entries (their keys are exact for every
            # hub); sent only when some were cut, so a node with short lists sends exactly what it sent before
            cut = [{"checkout": h["checkout"], "waiting_cut": h.pop("waiting_cut")} for h in checkouts
                   if "waiting_cut" in h]
            body["held_checkouts"] = checkouts
            if cut and not self._cut_refused:
                body["held_checkouts_cut"] = cut
        if snap["admission_closed"] is not None and not self._closed_refused:
            body["admission_closed"] = snap["admission_closed"]
        # (Ownership C3-2b-5, K4) the node's supervision CAPABILITY (`[dispatch.sessions] supervisor = true`): on, or
        # refused machine-wide and why; only with the key on (a node with it off sends exactly main's body). Each
        # session's ACTUAL state is the hub's to label from it (hosted `_human_view`): exact, as there is no
        # per-session choice and no fallback to an unsupervised start
        sup = self.sessions.host.supervision if self.sessions is not None else None
        if sup is not None and not self._supervisor_refused:
            # (the takeover's merge review) the refusal as the hub takes it: at most 300 characters, no control
            # character (a resolver's reason names paths), so a long one is cut, never the whole capability dropped.
            # (Review of #147, R4) every character of Unicode category C* dropped: C0 and C1 controls, format characters
            # (bidi overrides included), surrogates, private use, unassigned. (Switch follow-ups, F2) by the hub's own
            # cleaner, the one the start-up log line uses too
            said = None if sup.refusal is None else clean_refusal(sup.refusal)
            body["supervisor"] = {"on": True} | ({"refused": said} if said else {})
        # (C3-2c-c part 2) the run-attempt capability, ONLY with `[dispatch.runs] supervisor` on: ready, or not and why
        # (`node_runs.readiness`: supervision working here, the journal restored whole, the outbox read now). A node
        # with the key off sends exactly main's body (the hub then counts on it for no supervised run)
        if self.run_admit and self.run_sup is not None and not self._run_attempts_refused:
            body["run_attempts"] = node_runs.readiness(self)
        optional = [k for k in ("held_runs", "supervisor", "held_checkouts_cut", "admission_closed", "held_checkouts",
                                "held_launches", "usage", "homes") if k in body]   # newest first: an older hub's 422
        if "run_attempts" in body:
            optional.insert(0, "run_attempts")      # (C3-2c-c part 2: the newest of all)
        while True:
            # Its SEND time: an acknowledged hello renews the sessions' write authority from it. Taken for each
            # attempt, so a hello sent again (an older hub refused a field) is dated from the one that got through
            # (R3-03).
            sent = self.clock()
            try:
                out = self._call("POST", "/api/nodes/hello", json=body)
                break
            except httpx.HTTPStatusError as e:
                # A hub predating node-local output checks may reject just this new field. Drop it
                # first when named, preserving the supervised-run handshake and its fallback order.
                if e.response.status_code != 422:
                    raise
                if "output_paths" in body and ("output_paths" in getattr(e.response, "text", "") or not optional):
                    body.pop("output_paths")
                    self._paths_refused = True
                    continue
                if not optional:
                    raise
                field = optional.pop(0)
                body.pop(field)
            if field == "run_attempts":
                # (C3-2c-c part 2) a hub from before it routes no supervised run here: nothing else changes
                log.warning("the hub refused this node's run-attempt capability: it runs an older version of "
                            "agent-comms and sends this node no supervised run")
                self._run_attempts_refused = True
            elif field == "held_runs":
                # (C3-2c-b-2) a hub that does not take it: the held launches are still sent; diagnostic only
                log.warning("the hub refused this node's held runs: it runs an older version of agent-comms. board "
                            "node-held on this machine shows them")
                self._held_runs_refused = True
            elif field == "supervisor":
                # A hub from before C3-2b-5: this node still supervises every session it starts; only the hub's view
                # lacks the label. Not sent to this process's hub again
                log.warning("the hub refused this node's supervisor status: it runs an older version of agent-comms. "
                            "Sessions here are still supervised; only the hub's view lacks it")
                self._supervisor_refused = True
            elif field == "held_checkouts_cut":
                # (Part 0, P4) a hub from before it: the held checkouts are sent as before; the count is said by
                # `board node-held` here and not sent to this process's hub again
                log.warning("the hub refused this node's count of waiters cut from a held checkout's list: it runs an "
                            "older version of agent-comms. board node-held on this machine shows it")
                self._cut_refused = True
            elif field in ("admission_closed", "held_checkouts"):
                # (R2, R5 S1) a hub from before the review fixes: what is held here is still held, said in this
                # node's log and by `board node-held`; only the hub's view lacks it, and it is not sent again. (Nothing is
                # formatted at a log call: one fixed line per field)
                if field == "admission_closed":
                    log.warning("the hub refused this node's closed admission: it runs an older version of "
                                "agent-comms. board node-held on this machine shows it")
                    self._closed_refused = True
                else:
                    log.warning("the hub refused this node's held checkouts: it runs an older version of agent-comms. "
                                "board node-held on this machine shows it")
                    self._checkouts_refused = True
            elif field == "held_launches":
                # A hub from before C3-3: the held launches stay held here, said in this node's log and by
                # `board node-held`; only the hub's view lacks them, and they are not sent to this process's hub again
                log.warning("the hub refused this node's held supervised launches: it runs an older version of "
                            "agent-comms. They stay held here (board node-held lists them)")
                self._held_refused = True
            elif field == "usage":
                # A hub that asked for usage and refuses it now was rolled back: the hello goes again without it, and
                # none is sent until a hub asks again. Usage only orders a pool's members there.
                log.info("the hub refused this node's usage report: it no longer takes one; not sending it")
            elif not getattr(self, "_homes_refused", False):
                # A hub from before account folders refuses the field. The folders are for the human's view only (the
                # node sets them itself), so the hello goes again without them, and the hub is said to be older.
                log.warning("the hub refused this node's account folders ([dispatch.runner_homes]): it runs an "
                            "older version of agent-comms. The runs still use them; only the hub's view lacks them")
                self._homes_refused = True
        # Account pools (account_pools.py): the hub asks for the usage this node's sessions see, only while it has
        # pools; an older hub never does. Read from each answer, so a hub that stops asking gets none.
        self.report_usage = isinstance(out, dict) and out.get("report_usage") is True
        # (Sol's review of fb13118, finding 3) marked runs are assigned to this node: fetch them (stating the protocol)
        self.hub_marked = isinstance(out, dict) and out.get("marked_runs") is True
        self.last_hello = self.clock()
        if self.sessions is not None:
            self.sessions.note_hello(sent)      # (node_sessions: a steer's write authority, from the send time)
            # (C3-2b-5, Sol's review finding 2) a hub that took this hello's `supervisor` field takes `supervised` with
            # a session's status in its reports (the report listing's features stay main's)
            self.sessions.hello_took_supervisor("supervisor" in body)
        return out

    def fetch_assignments(self) -> Any:
        """This node's assignments. (C3-2c-c part 2) A node with run supervision (`run_sup`) states the run-attempt
        protocol it speaks (`?run_attempts=N`): only such a fetch is served a supervised (marked) run, so an older
        process polling under the same identity never receives one. State output support on every fetch for the
        same reason: an older process would ignore the declared outputs."""
        if self.run_sup is None and not self.hub_marked:
            self.hub_speaks = False
            return self._call("GET", "/api/nodes/assignments", params={"output_paths": 1})
        # (Sol's review of fb13118, finding 3) also a node with no run supervision whose hub said marked runs wait for
        # it (`marked_runs` in its hello's answer): it fetches them stating the protocol, and HOLDS them (the structure
        # ruling, N: no claim from the absence of state); only a node whose run supervision is still active can refuse
        # one before GO, typed, once its journal and outbox establish that the attempt never started and is not owned
        got = self._call("GET", "/api/nodes/assignments",
                         params={"run_attempts": node_runs.RUN_ATTEMPTS_VERSION, "output_paths": 1})
        # (finding 2) the hub's affirmative word that it speaks the protocol: without it no marked run is started
        self.hub_speaks = self.affirms(got)
        return got

    @staticmethod
    def affirms(got: Any) -> bool:
        """(Sol's review of fb13118, finding 2) The hub's answer to a stating fetch affirms the run-attempt protocol."""
        # (Sol's review of dcfe0d0, finding 4) an exact integer: JSON true and 1.0 are no version 1
        v = got.get("run_attempts") if isinstance(got, dict) else None
        return type(v) is int and v == node_runs.RUN_ATTEMPTS_VERSION

    def _say_unaffirmed(self, rid: str) -> None:
        """(Sol's reviews of fb13118 and dcfe0d0, finding 2) A marked run held because its listing's hub did not affirm
        the run-attempt protocol: said once (a fixed text, the run id only)."""
        if rid not in self.waits_said:
            self.waits_said.add(rid)
            log.warning("run %s: a supervised assignment from a hub that did not affirm the run-attempt protocol: "
                        "held, nothing started", rid)

    def _say_no_run_supervision(self, rid: str) -> None:
        """(The structure ruling, N) A marked assignment, or a stop of one, on a node with NO run supervision: it claims
        nothing about the attempt from the absence of state here (no start, no refusal, no release). Held, assigned, until
        this node's key is on again (it then takes it in the ordinary way) or a person runs `board dispatch
        release-attempt`; its typed reason is on the hub (`not_advertised`: this node states no run-attempt support).
        Said once (a fixed text, the run id only)."""
        if rid not in self.waits_said:
            self.waits_said.add(rid)
            log.warning("run %s: a supervised assignment on a node with no run supervision: held, nothing started or "
                        "reported (it waits for this node's [dispatch.runs] supervisor or a person's release)", rid)

    def _report(self, run_id: str, state: str, **fields) -> dict | None:
        try:
            return self._call("POST", f"/api/nodes/runs/{run_id}", json={"state": state, **fields})
        except Exception:
            log.exception("could not report run %s as %s", run_id, state)
            return None

    # ------------------------------------------------------------ one pass

    def tick(self) -> None:
        """One pass. Local runs are reaped and held to their timeouts whatever the hub does; hub errors propagate
        after that (the caller logs them and retries)."""
        try:
            self._flush_unreported()
            if self.clock() - self.last_hello >= HELLO_SECONDS:
                self.hello()
            runs = self.fetch_assignments().get("runs", [])
            listed = set()
            self.waits_said &= {r.get("run_id") for r in runs if r.get("state") == "assigned"}
            assigned = {r.get("run_id") for r in runs if r.get("state") == "assigned"}
            self.waiting_runs = {rid: cwd for rid, cwd in self.waiting_runs.items() if rid in assigned}
            if self.run_sup is not None:
                # (The independent review of 6ba07fa, ruling 1c) this pass's view of the outbox, BEFORE anything below
                # consults the fence or the owned runs
                node_runs.read_outbox(self)
            for r in runs:
                rid = r.get("run_id")
                if not isinstance(rid, str):
                    continue
                listed.add(rid)
                local = self.running.get(rid)
                # (C3-2c-b-2) a supervised assignment names its hub attempt; every word about it names that attempt
                marked = r.get("supervised") is not None
                if r.get("state") == "assigned" and local is None:
                    if r.get("stop"):
                        if not self._sup_owns(rid):     # (C3-2c-a: an attempt still owned is reported at its release)
                            if not marked:
                                self._report(rid, "ended", error="stopped before start")
                            elif not self.hub_speaks:
                                # (Sol's review of dcfe0d0, finding 2) no release of a marked run on a listing
                                # whose hub did not affirm the protocol: held, said once, as `_start` holds it
                                self._say_unaffirmed(rid)
                            elif (self.run_sup is not None and node_runs.hub_attempt_of(r) is not None
                                  and node_runs.knows_all(self)
                                  and not node_runs.fenced(self, node_runs.hub_attempt_of(r))):
                                node_runs.no_go(self, rid, node_runs.hub_attempt_of(r), "stopped before start")
                            elif self.run_sup is not None and node_runs.hub_attempt_of(r) is not None:
                                # (C3-2c-b-3, P0-2) not reported: said once, as `_start` says it
                                self._say_journal_wait()
                            elif node_runs.hub_attempt_of(r) is not None:
                                # (the structure ruling, N) no run supervision here: no "stopped before start"
                                self._say_no_run_supervision(rid)
                    else:
                        self._start(r)
                elif local is not None and r.get("stop") in ("terminate", "kill"):
                    # (C3-2c-b-2, B6) a supervised attempt takes a stop only for ITS attempt
                    if local.sup is None or node_runs.hub_attempt_of(r) == local.sup.hub_attempt:
                        self._stop(local, r["stop"])
                elif r.get("state") == "running" and local is None and not self._sup_owns(rid) and not marked:
                    # Started by an earlier node process here and not in our state file: nothing left to stop.
                    # (C3-2c-a, A4) Not a supervised attempt still owned here: restored and not yet released, never
                    # accepted and not yet released, or released with its own ended report still owed. (C3-2c-b-2) Nor a
                    # supervised one: the node never vouches for a release it cannot prove
                    self._report(rid, "ended", error="node restarted while the run was going")
                if marked and self.run_sup is not None and self.restored is not None:
                    node_runs.report_held(self, rid, node_runs.hub_attempt_of(r))
            for rid, local in list(self.running.items()):
                if rid not in listed:
                    # The hub has ended this run (stopped it, or counted this node lost): it must not go on.
                    self._stop(local, "terminate")
        finally:
            if self.clock() - self.last_contact >= SELF_STOP_SECONDS:
                for local in self.running.values():
                    self._stop(local, "terminate")
            # (Supervisor review fixes, R5 S4) ONE decision of who steps the watch, in `status_step` itself: here a
            # no-op once the `node-status` thread runs (production); the step itself while no such thread exists (tests)
            self.status_step()
            self._reap()

    # ------------------------------------------------------------ (C3-2c-a) supervised runs: the node's side

    def lost_contact(self, now: float) -> bool:
        """No hub contact for SELF_STOP_SECONDS: the node stops its own runs (tick's `finally`; a supervised run's
        owner asks it on its own clock, whatever a hub call is doing)."""
        return now - self.last_contact >= SELF_STOP_SECONDS

    def sup_attempts(self) -> list:
        """(The run owner's thread, the status reader) every supervised attempt this node owns, from the ONE snapshot
        the loop publishes at each hand-off (node_runs.publish: one attribute read, each launch once). Memory only."""
        return list(self.sup_snapshot)

    def _sup_owns(self, rid: str) -> bool:
        """(C3-2c-a, A4) Whether a supervised attempt of this run is still owned here without a `_Local`: never
        accepted (parked), released with its ended report owed, or restored at this node's start and not released.
        On a node without supervised runs and without a run's record in its journal: False, as main."""
        return (rid in self.sup_parked or rid in self.sup_unreported or rid in self.sup_outbox_runs
                or (self.restored is not None and rid in self.restored.held_runs()))

    def run_ownership(self) -> list[dict]:
        """(C3-2c-a, item 7) The node's word on each supervised attempt it owns: stopping, held (with why) or released,
        and its exit code apart (node state only: nothing new goes to the hub)."""
        return [sr.view() for sr in self.sup_attempts()]

    # ------------------------------------------------------------ the status owner (R2, R5 S1 and S4)

    def start_status(self) -> None:
        """(Supervisor review fixes, R5 S4; Sol's plan check, point 4) The status owner on its own thread, every
        shimrestore.POLL_SECONDS of wall time: the restore watch's steps (its deadline, proofs and the person's
        requests) never wait behind a hub call, and `tick` steps it no more."""
        if self._status_thread is not None or self._status_stop.is_set():
            return      # (started once; never again once stopped)
        self._status_thread = threading.Thread(target=self._status_loop, name="node-status", daemon=True)
        self._status_thread.start()

    def _status_loop(self) -> None:
        """(The `node-status` thread) A lifecycle thread: it never waits for the log writer, makes no hub call, and
        ends at `stop_status` (its one wait is the stop event's, bounded by the poll interval)."""
        from . import shimrestore
        with hostlog.enqueue_only():
            while not self._status_stop.is_set():
                self.status_step()
                self._status_stop.wait(shimrestore.POLL_SECONDS)

    def request_status_stop(self) -> None:
        """(Node shutdown, first) The status owner asked to stop, and no new writer started: NEVER a wait, so nothing
        of the shutdown proper (its first TERM) is delayed by it (Sol's review of 16d6c16, finding 1)."""
        self._status_stop.set()

    def join_status(self, timeout: float) -> None:
        """(Node shutdown, once its processes are being stopped) The status owner and its writer joined, both within
        ONE `timeout` (0: not waited for at all). Neither makes a hub call, so a hung hub call cannot hold this up; a
        write stalled on disk is waited for no longer than the bound (both are daemons: neither can keep the process
        alive)."""
        end = time.monotonic() + max(0.0, timeout)
        for t in (self._status_thread, self._status_writer):
            if t is not None and t is not threading.current_thread():
                t.join(max(0.0, end - time.monotonic()))

    def stop_status(self, timeout: float = STATUS_JOIN_SECONDS) -> None:
        """Both steps at once, for a path with no processes to stop first (a failed start, `_run`'s error path)."""
        self.request_status_stop()
        self.join_status(timeout)

    def status_step(self) -> None:
        """ONE step of the status owner: the restore watch stepped and its transitions said, then the snapshot of what
        this node holds (memory only), then the person's view written by a worker when it changed. Never raises. ONE
        owner by construction, so no lock: once the `node-status` thread runs, only it steps (a call from any other
        thread does nothing); before that, the node's loop thread (`_run`'s first step, and `tick` while no thread
        exists)."""
        if self._status_thread is not None and threading.current_thread() is not self._status_thread:
            return
        try:
            if self.restored is not None:
                self._restore_step()
            snap = self._snapshot()
            self.status_snapshot = snap
            self._publish_status(snap)
        except Exception:
            log.exception("the node's status could not take a step; the next one tries again")

    def _snapshot(self) -> dict:
        """What this node holds now, memory only: no file read, no release token."""
        return {"held_launches": [] if self.restored is None else [
                    {k: h[k] for k in ("launch", "checkout", "session", "reason", "final")}
                    for h in self.restored.held()],
                "held_checkouts": self._held_checkouts(),
                "admission_closed": self.groups.closed,
                # (C3-2c-b-2, item 5; B12) which held launch is which run's attempt: diagnostic only, never ownership
                "held_runs": [] if self.restored is None else [
                    {"launch": r.launch_id, "run": r.run, "attempt": r.hub_attempt}
                    for r in sorted(list(self.restored.pending.values()), key=lambda r: r.launch_id)
                    if r.run is not None]}

    def _held_checkouts(self) -> list[dict]:
        """(R2) The checkouts a LIVE node's registry fences now (beside the launches restored at its start, which
        `held_launches` carries), each with why, the session whose process group holds it (when known) and the work
        waiting on it: sessions without a process whose next start the registry refuses there, and assigned runs
        waiting there. The registry's own decision (its directory identity) matches them, aliases included."""
        from .node_groups import SUPERVISED
        from .node_sessions import WORKTREE_TOKEN
        # (Sol's review of 3ef583c, finding 3) a launch restored at the start fences its checkout as much as any group:
        # the work waiting on it is matched here too, with the launch's own reason and session (its own view,
        # `held_launches`, is kept as it is)
        restored: dict = {}
        if self.restored is not None:
            why = {h["launch"]: h["reason"] for h in self.restored.held()}
            restored = {r.token: (r.session, why.get(lid)) for lid, r in self.restored.pending.items()}
        host = self.sessions.host if self.sessions is not None else None
        owner: dict = {}
        sessions = list(host.sessions.items()) if host is not None else []
        for sid, s in sessions:
            if getattr(s, "group_token", None) is not None:
                owner[s.group_token] = sid
        by_key: dict = {}
        by_token: dict = {}     # (one entry per group, under every key it fences: a restored launch has two)
        runs = {sr.launch.token: sr for sr in self.sup_attempts()}     # (C3-2c-a; none without the seam)
        for k, state, token, cwd in self.groups.fenced():
            if isinstance(token, tuple) and token[:1] == (WORKTREE_TOKEN,):
                continue        # (a worktree's maintenance lasts one git call)
            if token in runs:
                sid, reason = None, node_runs.fence_reason(runs[token])
            elif token in restored:
                sid, why_held = restored[token]
                reason = f"a supervised launch restored at this node's start is held there: {why_held}"[:300]
            else:
                supervised = isinstance(token, tuple) and token[:1] == (SUPERVISED,)
                sid = owner.get(token) or (token[1] if isinstance(token, tuple) and token[:1] == ("session",)
                                           and len(token) > 1 and isinstance(token[1], str) else None)
                reason = _fence_reason(state, supervised)
            entry = by_key.get(k) or by_token.get(token)
            if entry is None:
                entry = {"checkout": str(cwd), "reason": reason, "session": sid, "waiting_sessions": [],
                         "waiting_runs": []}
            by_key.setdefault(k, entry)
            by_token.setdefault(token, entry)
            if entry["session"] is None:
                entry["session"] = sid
        if not by_key:
            return []
        for sid, s in sessions:
            if s.child is None and not s.ended and s.inbox:
                k = key(s.cwd)
                if k in by_key and sid != by_key[k]["session"] and sid not in by_key[k]["waiting_sessions"]:
                    by_key[k]["waiting_sessions"].append(sid)
        for rid, cwd in list(self.waiting_runs.items()):
            k = key(cwd)
            if k in by_key and rid not in by_key[k]["waiting_runs"]:
                by_key[k]["waiting_runs"].append(rid)
        unique = list({id(e): e for e in by_key.values()}.values())
        for e in unique:
            # (The Codex review bot's finding) each waiter list cut to the protocol's limit, in this node's own order
            # (sessions as it opened them, runs as they were assigned): the hub keeps the held checkout and the first
            # MAX_WAITERS waiters' reason; the rest show none there. (Supervised steering, Part 0, P4) How many were
            # cut is kept with the entry (`waiting_cut`, only when some were): `board node-held` says it, and the hello
            # sends it apart from the entry (`held_checkouts_cut`), whose keys an older hub requires exactly
            cut = max(0, len(e["waiting_sessions"]) - MAX_WAITERS) + max(0, len(e["waiting_runs"]) - MAX_WAITERS)
            e["waiting_sessions"] = e["waiting_sessions"][:MAX_WAITERS]
            e["waiting_runs"] = e["waiting_runs"][:MAX_WAITERS]
            if cut:
                e["waiting_cut"] = cut
        return sorted(unique, key=lambda e: e["checkout"])[:MAX_HELD_CHECKOUTS]

    def _publish_status(self, snap: dict) -> None:
        """The person's view (`board node-held`): written by a worker, one at a time, when it changed. With a restore
        watch, the watch writes it (its view with this snapshot's checkouts and closed admission: `extra`); without one,
        here, and only once there was something to say."""
        extra = {"checkouts": snap["held_checkouts"], "closed": snap["admission_closed"]}
        if self.restored is not None:
            self.restored.extra = extra
            return
        if self._status_publishing or extra == self._status_published:
            return
        if self._status_published is None and not extra["checkouts"] and extra["closed"] is None:
            return      # (nothing ever said: nothing is written, as before)
        if self._status_stop.is_set():
            return      # (the node is stopping: no new writer)
        self._status_publishing = True
        try:
            self._status_writer = threading.Thread(target=self._status_publish, args=(extra,),
                                                   name="node-status-publish", daemon=True)
            self._status_writer.start()
        except Exception:
            self._status_publishing = False

    def _status_publish(self, extra: dict) -> None:
        """(The `node-status-publish` thread) One write of the person's view: a lifecycle thread (it never waits for the
        log writer, makes no hub call, logs nothing), at most one at a time, joined (bounded) by `stop_status`."""
        with hostlog.enqueue_only():
            ok = False
            try:
                node_release.publish(self.log_dir, [], **extra)
                ok = True
            except Exception:
                pass
            finally:
                if ok:
                    self._status_published = extra
                self._status_publishing = False

    def _restore_step(self) -> None:
        """(Ownership C3-3) One step of the restore watch (never waits; its reads are its workers'), and each release
        and each launch handed to a person said once."""
        try:
            self.restored.step()
        except Exception:
            log.exception("the restore of the supervised launches could not take a step; the next pass tries again")
            return
        for lid in self.restored.released:
            if lid not in self._restore_said:
                self._restore_said.add(lid)
                if lid in self.restored.by_person:
                    # (Independent review, S4) an override: said as one, for the audit, with its identity only
                    log.warning("a supervised launch restored from the journal was released by a person's request: "
                                "launch %s, checkout %s", lid, self.restored.by_person[lid])
                else:
                    log.info("a supervised launch restored from the journal (%s) is released on its supervisor's "
                             "proof", lid)
        while self.restored.refusals:
            # (Supervisor review fixes, R8; area C N1) a person's request not acted on is said, with why
            asked, why = self.restored.refusals.pop(0)
            log.warning("a release request for supervised launch %s was not acted on: %s", asked, why)
        for held in self.restored.held():
            # (R8; area C N7) said again when its reason changes (another checkout, a replaced record, ...)
            key = "held:" + held["launch"] + ":" + str(held["reason"])
            if held["final"] and key not in self._restore_said:
                self._restore_said.add(key)
                log.warning("a supervised launch restored from the journal (%s) stays held for a person: its "
                            "checkout %s admits nothing (%s)", held["launch"], held["checkout"], held["reason"])

    def _say_journal_wait(self) -> None:
        """(Sol's check of 72ec6de; C3-2c-b-3, P0-2) A marked assignment neither started nor no-GO reported because the
        launch journal was not restored whole at this start: said ONCE per node process, from either path (a fixed
        text: no message, no exception text). Nothing is said for the other reasons (`knows_all`'s outbox read, said
        where it fails; the attempt fence, said by `_start`)."""
        if not self.journal_whole and not self._journal_wait_said:
            self._journal_wait_said = True
            log.warning("supervised assignments are neither started nor reported on this node: its supervised-launch "
                        "journal was not restored whole at its start (see the start's warning); repair it and restart "
                        "the node")

    def _start(self, r: dict) -> None:
        rid, agent, project = r["run_id"], r.get("agent"), r.get("project")
        if self.run_sup is not None and self._sup_owns(rid):
            return      # (C3-2c-a) an attempt of this run is still owned here: none other starts until it is released
        # (C3-2c-b-2, ruling 1) ONLY an assignment the hub marked supervised, with one valid attempt, runs supervised
        # (and only with the seam); an unmarked one is main's, seam or not. A marked one this node cannot run so (its
        # attempt missing or malformed, or no seam) NEVER falls through to the ordinary spawn: refused, said once,
        # nothing started (no report: none could name a valid attempt, or no supervision here to stand behind it)
        hub_attempt = node_runs.hub_attempt_of(r)
        if r.get("supervised") is not None and not self.hub_speaks:
            # (Sol's review of fb13118, finding 2) a marked run on a listing whose hub did not affirm the run-attempt
            # protocol (a hub that lists marks without enforcing it: the base build): nothing starts and nothing is
            # refused; held, said once
            self._say_unaffirmed(rid)
            return
        if hub_attempt is not None and self.run_sup is not None and not node_runs.knows_all(self):
            # (the independent review of 6ba07fa, ruling 1a: no read of the outbox on this pass, said there; Sol's check
            # of 72ec6de: the journal not restored whole at this start, said once)
            self._say_journal_wait()
            return
        if hub_attempt is not None and self.run_sup is not None and node_runs.fenced(self, hub_attempt):
            # (Sol's check of 17814fa) this very attempt was already released here (its release refused, or still owed;
            # or, the independent review of 6ba07fa, named by an unreadable entry's file name): never launched again,
            # whatever the hub still lists; said once
            if rid not in self.waits_said:
                self.waits_said.add(rid)
                log.warning("run %s: its attempt %s was already released on this node: not started again", rid,
                            hub_attempt)
            return
        if r.get("supervised") is not None and (hub_attempt is None or self.run_sup is None):
            if hub_attempt is not None:
                # (the structure ruling, N) no run supervision here: no refusal, no start
                self._say_no_run_supervision(rid)
            elif rid not in self.waits_said:
                self.waits_said.add(rid)
                log.warning("run %s: a supervised assignment this node cannot run supervised (%s): refused, nothing "
                            "started", rid, "its attempt is missing or malformed")
            return
        refusal = node_runs.admits(self) if hub_attempt is not None else None
        if refusal is not None:
            # (C3-2c-c part 2) `_start` stays mark-driven; the key decides only ADMISSION. A marked assignment this node
            # cannot admit (its key off now, or supervision not working here) is refused BEFORE any launch, typed, for
            # its exact attempt, and only now that the checks above proved no CLI of it started here and nothing of it
            # is owned here (this pass's outbox read and the whole journal, not fenced, not owned). Said once
            if rid not in self.waits_said:
                self.waits_said.add(rid)
                log.warning("run %s: a supervised assignment this node does not admit (%s): refused before start",
                            rid, refusal)
            node_runs.refuse_before_go(self, rid, hub_attempt, refusal)
            return
        made = False        # this start made the run's browser output directory: only then may it remove it
        try:
            template = self.config.runner_for(agent, r.get("runtime"))
            if template is None:
                raise LookupError(f"no runner configured on this machine for {agent}")
            cwd = self.config.checkout_for(project)
            if not cwd or not os.path.isabs(cwd) or not os.path.isdir(cwd):
                raise NodePreflightError("checkout_unavailable")
            if self.groups.blocked(cwd):
                # A process group of this node is being stopped in that checkout (a session's or a run's, inside its
                # kill grace or outliving it): the run waits, assigned, and starts on a later pass. (Asked again,
                # atomically, at the spawn below; this first look only spares the side effects in between.)
                self._say_wait(rid, "run %s waits: a process group in %s is still being stopped", cwd)
                self.waiting_runs[rid] = cwd        # (R2: the hub is told why it waits)
                return
            self.waiting_runs.pop(rid, None)
            prompt = r.get("prompt")
            if not isinstance(prompt, str) or not prompt:
                raise ValueError("assignment has no prompt")
            from . import runner_preflight
            if runner_preflight.scoped(template, project, self.config.claude_tool_projects):
                template = runner_preflight.scoped_template(template)
                prompt += " " + runner_preflight.dispatched_instruction(template)
            signed_in = r.get("browser_access")
            if signed_in is not None:
                # Signed-in browser work: this machine's own [dispatch.runner_access] must still say this runner holds
                # each origin (the hub may have read an older hello). The runner's own config provides the browser.
                held = set(self.config.access_for(agent, r.get("runtime")))
                if (not isinstance(signed_in, list) or not signed_in
                        or any(access.browser(o) not in held for o in signed_in)):
                    raise LookupError("needs desktop pickup: this machine's runner holds no signed-in desktop browser "
                                      "for the bound origin ([dispatch.runner_access]; a headless "
                                      "[dispatch.browser_profiles] profile counts only with signed_in_desktop = true)")
            profile = signed_in_profile(self.config, agent, r.get("runtime"), signed_in) if signed_in else None
            out_dir = browser_output_path(self.log_dir, rid)    # this attempt's own: never a leftover's name
            fresh = False       # the run's browser output directory is made once the command line is checked
            # The signed-in browser's output directory is writable too, so a file to upload can be copied in.
            template = with_writable_roots(template, self.config.extra_roots(template, project)
                                           + ([str(out_dir)] if profile is not None else []))
            if profile is not None:
                env = child_env(agent, self.config, runtime=r.get("runtime"))
                if shutil.which(self.config.headless_browser.command, path=env.get("PATH")) is None:
                    raise LookupError("required signed-in browser command is unavailable")
                conflict = codex_config_conflict(env)
                if conflict:
                    raise LookupError(conflict)
                fresh = True        # fresh per run; removed when it ends
                template = with_headless_browser(template, signed_in_browser_overrides(
                    self.config.headless_browser, profile, str(out_dir)))
            browser = r.get("headless_browser")
            if browser is not None:
                origins = plain_origins((browser or {}).get("origins") or []) if isinstance(browser, dict) else []
                if not origins:
                    raise ValueError("assignment asks for a headless browser with no plain origin")
                blocker = self._headless_blocker(agent, r.get("runtime"))
                if blocker:
                    raise LookupError(blocker)
                if profile is None:   # else the signed-in browser's fresh directory, shared by both servers
                    fresh = True        # fresh per run; never reused
                template = with_headless_browser(template, headless_browser_overrides(
                    self.config.headless_browser, origins, str(out_dir)))
            template = with_managed_env(template, child_env(agent, self.config, runtime=r.get("runtime")),
                                        logger=DISPATCH_LOG)
            argv = render_argv(template, prompt=prompt, project=cwd, thread_id=int(r.get("thread_id") or 0))
            # Account folders, at the spawn, on the command line as it will run: its cwd, the workspace a Codex
            # runner names itself and every writable root it is given, generated ones included (agent_accounts.py);
            # before the run's browser output directory is made.
            conflict = self.config.launch_blocker(agent, r.get("runtime"), cwd, argv=argv)
            if conflict:
                raise LookupError(conflict)
            # A path declared at the hub can constrain a launch but never grants additional access.
            # Re-check on this disk after mapping and account checks and before either kind of spawn.
            workspace = dispatch.execution_workspace(cwd, argv)
            if dispatch.uses_codex(argv):
                failure = dispatch.git_run_directory_blocker(
                    workspace, child_env(agent, self.config, runtime=r.get("runtime")))
                if failure:
                    raise NodePreflightError("checkout_unavailable")
            failure = dispatch.local_output_blocker(workspace, self.config.extra_roots(template, project),
                                                    r.get("outputs", []))
            if failure:
                raise NodePreflightError("output_unavailable")
            self.log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            if fresh:
                make_browser_output(self.config, out_dir)   # validated, then made exclusively
                made = True
            if hub_attempt is not None:
                # (C3-2c-a) THE seam, unset on every production node: main's spawn below runs there unchanged.
                # (C3-2c-b-2) and only for an assignment marked supervised with a valid attempt (with the seam set)
                # (C3-2c-b, P0-2) Only a failure BEFORE the supervised launch is made reaches the handler below (no
                # ownership yet: main's handling is right for it); the launch's own failures and every step after its
                # return are `node_runs.start`'s, which leaves what was committed owned and unreported until its proof
                node_runs.start(self, r, argv, child_env(agent, self.config, runtime=r.get("runtime")), cwd,
                                str(out_dir) if made else None)
                return
            k = key(cwd)
            started, child = self.groups.start(cwd, ("run", rid), lambda: self.spawner(
                argv, cwd=cwd, env=child_env(agent, self.config, runtime=r.get("runtime")),
                log_path=self.log_dir / f"{rid}.log"), k=k)
            if not started:
                self._say_wait(rid, "run %s waits: a process group in %s is now being stopped", cwd)
                if made:
                    self._remove_browser_output(rid, out_dir)
                return
        except Exception as e:
            log.warning("could not start run %s: %s", rid, hostlog.facts(e))
            if made:
                self._remove_browser_output(rid, out_dir)
            error = str(e) if isinstance(e, NodePreflightError) else f"{type(e).__name__}: {e}"[:300]
            if hub_attempt is not None:
                # (C3-2c-b-2, Sol's review of 7dc7ffd, finding 1) a supervised assignment that failed before its launch
                # committed nothing: released with no GO, naming its attempt, never main's unscoped report
                node_runs.no_go(self, rid, hub_attempt, error)
            else:
                self._report(rid, "ended", error=error)
            return
        self.waits_said.discard(rid)
        local = _Local(rid, child, self.clock(), float(r.get("timeout_seconds") or 1800),
                       float(r.get("kill_grace_seconds") or 10), cwd=cwd, browser_out=str(out_dir) if made else None,
                       key=k)
        try:
            local.proc_start = self.start_of(child.pid)
        except Exception:
            local.proc_start = None
        self.running[rid] = local
        self._save_state()
        ack = self._report(rid, "running", pid=getattr(child, "pid", None))
        if isinstance(ack, dict) and ack.get("state") == "ended":
            self._stop(local, "terminate")    # the hub stopped it while we were starting it
        log.info("started %s for thread %s (run %s)", agent, r.get("thread_id"), rid)

    def _say_wait(self, rid: str, text: str, cwd: str) -> None:
        """A run that waits for a stopping process group is asked again on every pass (`poll_seconds`): the log says
        so once for that run (INFO), and on the later passes only at DEBUG."""
        level = logging.DEBUG if rid in self.waits_said else logging.INFO
        self.waits_said.add(rid)
        log.log(level, text, rid, cwd)

    def _remove_browser_output(self, run_id: str, out: Any) -> None:
        """Remove one browser output directory this node made for `run_id` (dispatch.remove_browser_output's
        rules: one of the run's own names, in this log folder, never through a symlink). Nothing for None."""
        if out is None:
            return
        remove_browser_output({"run_id": run_id, "log": str(self.log_dir / f"{run_id}.log"),
                               "headless_browser": {"output_dir": str(out)}}, logger=DISPATCH_LOG)

    def _stop(self, local: _Local, how: str) -> None:
        if local.sup is not None:
            # (C3-2c-a) a supervised attempt: only ASKED here; its owner fences it and sends the command to its
            # supervisor (never a number), on its own thread
            local.sup.ask(how, "the node stopped it")
            return
        if not self.groups.may_signal(("run", local.run_id)):
            # (C1, R2) HELD (or vetoed): proof-only; no signal and no signal clock. Returning before `stopping` is
            # harmless (review round 4, nit): a HELD entry already fences its checkout, and a vetoed one was marked
            # STOPPING by the stop that sent its KILL (just below).
            return
        # Before EITHER signal (a hub's kill can come without its terminate): nothing starts in its checkout until its
        # whole group is gone (node_groups).
        self.groups.stopping(("run", local.run_id))
        if local.terminated_at is None:
            local.terminated_at = self.clock()
        if how == "kill" and not local.killed:
            local.killed = True
            self.groups.veto(("run", local.run_id))     # (C1, R5: from this attempt on, sent or raised, proof-only)
            local.child.kill()
        elif how != "kill" and not local.terminating:
            local.terminating = True
            local.child.terminate()

    def _reap(self) -> None:
        """A run is let go of only once its whole process group is gone, as a session's is (session_host `_reap`): a
        leader that exits (on its own, or on SIGTERM) while members of its group are left keeps the run tracked, its
        group stopped (SIGTERM, then SIGKILL after the grace) and its checkout held in the registry (node_groups)."""
        now = self.clock()
        if self.run_owner is not None:
            node_runs.reap(self)    # (C3-2c-a) what the run owner released (its proof first), then reported
        for rid, local in list(self.running.items()):
            if local.sup is not None:
                continue        # (C3-2c-a: its owner observes it and keeps its clocks; reported above once released)
            code = local.child.poll()
            if code is not None and self.group_alive(local.child.pid) and self.groups.may_signal(("run", rid)):
                if local.exit_code is None:
                    local.exit_code = code
                if local.terminated_at is None:
                    log.warning("run %s: its process exited (code %s) and left members of its group: stopping them",
                                rid, code)
                    self._stop(local, "terminate")
                elif not local.killed and now - local.terminated_at >= local.grace:
                    self._stop(local, "kill")
                continue
            if code is not None:
                if not self._release(rid, local):
                    continue    # (C1) its group is not proved gone: kept, tracked and on record; the next pass asks again
                self._save_state()
                self._remove_browser_output(rid, local.browser_out)
                self._report(rid, "ended", exit_code=local.exit_code if local.exit_code is not None else code,
                             **({"checkout": c} if (c := checkout_state(local.cwd)) is not None else {}))
            elif local.terminated_at is None and now - local.started >= local.timeout:
                self._stop(local, "terminate")
            elif (local.terminated_at is not None and not local.killed
                  and now - local.terminated_at >= local.grace):
                self._stop(local, "kill")

    def stop_all(self) -> None:
        """Shutdown: terminate every run, wait the grace period, kill what remains, watch every run not yet proved gone
        (bounded, `await_kills`), report each ended."""
        self.signal_runs()
        deadline = self.clock() + self.config.kill_grace_seconds
        while self.runs_alive() and self.clock() < deadline:
            self.sleep(0.2)
        self.kill_runs()
        self.await_kills()
        self.report_stopped()

    # stop_all's steps, so that shut_down can stop hosted sessions within the same grace period and before any report.

    def signal_runs(self) -> None:
        for local in self.running.values():
            self._stop(local, "terminate")

    def runs_alive(self) -> bool:
        # (C3-2c-a) a supervised attempt counts until released on its proof (a parked one too): never a number's probe
        return (any((l.sup.state != node_runs.RELEASED) if l.sup is not None else l.child.poll() is None
                    for l in self.running.values())
                or any(sr.state != node_runs.RELEASED for sr in self.sup_parked.values()))

    def kill_runs(self) -> None:
        for local in self.running.values():
            if local.sup is not None:
                if local.sup.state != node_runs.RELEASED:
                    self._stop(local, "kill")       # (C3-2c-a: a KILL command; its supervisor keeps the grace)
            elif local.child.poll() is None:
                self._stop(local, "kill")

    def _proved_gone(self, local: _Local) -> bool:
        """The proof the release rule asks for (`_release`), as an observation only: the leader's exit seen by its
        own handle AND a complete listing of its group with no member (`group_absent`). Nothing is signalled.
        (C3-2c-a) A supervised attempt: only its owner's release on its supervisor's proof."""
        if local.sup is not None:
            return local.sup.state == node_runs.RELEASED
        try:
            return local.child.poll() is not None and self.group_absent(local.child.pid) is True
        except Exception:
            return False

    def await_kills(self, others: Callable[[float], bool] | None = None,
                    supervised: Callable[[float], bool] | None = None) -> float:
        """(C1, review rounds 4 and 5, R9, A2, R13 and R14) After the shutdown's initial KILL passes, before the runs'
        releases: watch, with no signal, every group still tracked that is not yet proved gone, and stop as soon as
        none is left, or at ONE shared deadline, POST_KILL_SECONDS from now. What is watched is decided by that one
        question alone (R13), asked of every run in `running` (`_proved_gone`) and, through `others(budget)`, of every
        hosted session with a process handle (`SessionRunner.unproved`): never by who sent a KILL, when, or whether a
        leader is still there, which decide signals only. A shutdown where everything is already proved gone waits for
        nothing; one with a group that cannot be proved gone (a survivor, a group HELD long before) spends the whole
        window, once. It sends no signal and changes no signal's order, but a later signal of this shutdown can come
        up to the window later: the sessions' fallback when their first KILL raised (see `shut_down`). `others` is
        given the window's remaining budget (R14). Bounded by the clock and by a count of looks, so a clock that does
        not move with the sleep cannot hold it. Returns the deadline, which the hosts' own watch then shares.
        (Ownership C3-2b-4b-2, PR review) `supervised`: given only when the sessions have supervised launches to watch
        (`SessionRunner.watches_supervised`), else None, and then nothing here differs from main. A look that skips
        `others` because a run is still unproved still advances the supervised watch's step (the same
        `SessionRunner.unproved`, its answer unused): with a lock budget of at most one step, so the runs keep their
        cadence and the window its one deadline."""
        deadline = self.clock() + POST_KILL_SECONDS
        for _ in range(int(POST_KILL_SECONDS / POST_KILL_STEP) + 1):
            waiting = [rid for rid, local in self.running.items() if not self._proved_gone(local)] + [
                rid for rid, sr in self.sup_parked.items() if sr.state != node_runs.RELEASED]    # (C3-2c-a)
            left = deadline - self.clock()
            if not waiting and not (others is not None and others(max(left, 0.0))):
                break
            if waiting and supervised is not None:
                supervised(max(min(left, POST_KILL_STEP), 0.0))
            left = deadline - self.clock()
            if left <= 0:
                break
            self.sleep(min(POST_KILL_STEP, left))
        return deadline

    def _release(self, rid: str, local: _Local, final: bool = False) -> bool:
        """(Ownership until verified exit, C1) The dispatched run's side of THE release rule (`Groups.release`), for
        its reap and the shutdown's `report_stopped`: the leader's exit observed by its own handle AND a complete,
        successful membership observation of its group with no member. Proved: the run leaves `running` (and so
        its state entry, at the next save) with its registry entry. Not proved: everything is kept, HELD at once;
        (review round 4, R11 and A4) its retention line waits until it has stayed unproved for the run's kill grace,
        or the shutdown keeps it (`final`), and is written once (`Groups.unproved_line`)."""
        token = ("run", rid)
        fence = (getattr(local, "key", None) or key(local.cwd), local.cwd)
        released = self.groups.release(token, lambda: self._proved_gone(local), lambda: self.running.pop(rid, None),
                                       fence)
        if not released and self.groups.unproved_line(token, self.clock(), local.grace, final):
            log.warning("run %s: its process group could not be proved gone: its checkout stays held (no signal is "
                        "sent to it again)", rid)
        return released

    def report_stopped(self) -> None:
        if self.run_owner is not None:
            # (C3-2c-a) every attempt released on its proof is reported ended; one not proved is NOT reported and stays
            # held: its record is the next start's (C3-3), never the legacy state's. (C3-2c-b-2, P0-6) The owner is
            # ended FIRST and its last steps taken (bounded), so no attempt can be queued after this one final read
            self.run_owner.finish(node_runs.OWNER_JOIN_SECONDS)
            node_runs.reap(self, final=True)
        for rid, local in list(self.running.items()):
            if local.sup is not None:
                continue
            if not self._release(rid, local, final=True):
                # (C1) its group is not proved gone at shutdown (a member survived its SIGKILL): the run keeps its
                # registry entry (HELD), its handle and its state entry (saved below), and is not reported ended
                # here: the next node process finds it on record (`recover`). That recovery signals only a leader it
                # verifies and then drops the entry: a leaderless survivor is C3's to stop.
                continue
            self._remove_browser_output(rid, local.browser_out)
            c = checkout_state(local.cwd)
            self._report(rid, "ended", exit_code=local.child.poll(), error="node shut down",
                         **({"checkout": c} if c is not None else {}))
        self._save_state()


def shut_down(node: Node) -> None:
    """SIGTERM or Ctrl-C: signal every child, wait one grace period for all of them, kill what remains, and only then
    report. The ordinary runs get what `stop_all` gives them (the same signals, the same grace from their SIGTERM, the
    same reports): this is `stop_all` with the hosted sessions' processes signalled, waited for and killed alongside,
    so a session process that ignores SIGTERM is killed when its grace is over, not after the runs' reports (a report
    can stall for the length of a hub call). Nothing the sessions do can keep the runs from being stopped and
    reported: their steps are guarded, and if stopping the runs itself fails, `stop_all` is still attempted."""
    sessions = node.sessions

    def quietly(step, default=None):
        try:
            return step()
        except Exception:
            log.exception("hosted sessions: a shutdown step failed")
            return default

    stopped = False
    watched: list = []
    # (Supervisor review fixes, R5 S4; Sol's review of 16d6c16, finding 1) the status owner is only ASKED to stop here
    # (never a wait: the first TERM is not delayed by it); its threads are joined at the end, within what is left of the
    # shutdown's own grace (never extending it)
    quietly(node.request_status_stop)
    status_until = node.clock() + node.config.kill_grace_seconds
    try:
        node.signal_runs()
        deadline = node.clock() + node.config.kill_grace_seconds
        if sessions is not None:
            quietly(sessions.signal)
        while (node.runs_alive() or (sessions is not None and quietly(sessions.alive, False))) \
                and node.clock() < deadline:
            if sessions is not None:
                # (Ownership C3-2b-4b-2, review finding 3) a supervised stop still owed (a PENDING TERM, a busy
                # registry) is asked again on EVERY grace step, also while an ordinary run keeps `runs_alive` True and
                # `alive` is not asked; never a wait (the runner lock is only tried), and the probes' order is main's
                quietly(lambda: sessions.retry_stops())     # (even its lookup guarded: the runs come first)
            node.sleep(0.2)
        node.kill_runs()
        if sessions is not None:
            quietly(sessions.kill)
        stopped = True
    finally:
        try:
            if stopped:
                # (C1, review rounds 4 and 5, R9, A2 and R13) both initial KILL passes are made: one shared, bounded
                # watch of every group not yet proved gone, the runs' and the sessions', before the runs' releases and
                # reports (in their order). The order of everything after it is main's: when the sessions' KILL pass
                # raised, their fallback KILL (in `sessions.shutdown()`, after the runs' reports, as on main) comes up
                # to POST_KILL_SECONDS later than it would have (R14).
                others = supervised = None
                if sessions is not None:
                    def others(budget: float) -> bool:
                        return quietly(lambda: sessions.unproved(budget), True)     # (cannot tell: still unproved)
                    if quietly(lambda: sessions.watches_supervised(), False):     # (even its lookup guarded)
                        # (C3-2b-4b-2, PR review) the supervised watch also advances while a run is unproved
                        supervised = others
                watched.append(quietly(lambda: node.await_kills(others, supervised)))
                node.report_stopped()
            else:
                node.stop_all()
        finally:
            try:
                if sessions is not None:
                    # its processes are gone: the bookkeeping, then its reports; the host's own watch shares the one
                    # deadline of the node's (R13.3: a group that cannot be proved gone spends the window once)
                    sessions.shutdown(watched_until=watched[0] if watched else None)
            finally:
                # (R5 S4; Sol's review of 16d6c16, finding 1) the status threads, asked to stop at the start, joined
                # within what is left of the shutdown's grace and of their own bound: by now usually long gone
                quietly(lambda: node.join_status(min(STATUS_JOIN_SECONDS, max(0.0, status_until - node.clock()))))
                if node.run_owner is not None:
                    # (C3-2c-a) the run owner last (bounded): what it could not prove stays held in the journal
                    quietly(lambda: node.run_owner.end(node_runs.OWNER_JOIN_SECONDS))


LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def log_to_stderr() -> None:
    """`board node`'s log: this package's records at INFO and above to stderr (which launchd writes to node.log),
    with the time and the level. Only the `agent_comms` loggers: the root logger and third-party ones keep their
    levels (httpx and httpcore log each request at INFO, with its URL: those stay out). The package's records do not
    also reach the root's handlers (no line twice, nor bare through Python's last-resort handler). Idempotent, and
    a logging setup already made (a test, a process that embeds the node: a handler on the root or on the package)
    is left alone."""
    pkg = logging.getLogger("agent_comms")
    if pkg.handlers or logging.getLogger().handlers:
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    pkg.addHandler(handler)
    pkg.setLevel(logging.INFO)
    pkg.propagate = False


EXIT_FLUSH_SECONDS = 2.0     # the node's ONE final wait for its log writer, `atexit`'s included (hostlog.final_flush)


class ShutdownLatch:
    """(DESIGN_NOTES "Shutdown: a repeated signal is recorded, not raised") The node's ONE handler for SIGTERM, and
    for SIGINT when the node inherits Python's own interrupt handler for it (any other inherited SIGINT disposition,
    ignored included, is left as it was, as on main: `_run`). `on_signal` is installed by `_run`; only the main thread
    runs it. The FIRST signal latches "shutting down" and then raises KeyboardInterrupt, which starts the shutdown.
    Every LATER signal only counts and returns: it never raises, so no signal interrupts the cleanup (an interrupt
    between a lock's successful `acquire()` and its `try` would leave the lock held by its own thread:
    `SessionRunner.unproved`'s, and then `shutdown()` blocked on it). Every other route into cleanup sets the same
    latch first (`latch()`: `_run`'s two exits from its loop, `run`'s exits), and nothing clears it: it holds through
    `shut_down`, the `finally` paths, the final wait and the CLI's exit. The further signals are said once, outside the
    handler (`say()`). This deliberately removes the old way to cut cleanup short with a second Ctrl-C or SIGTERM
    (`kill -9` is that way now; launchd's SIGKILL stays the backstop). It promises no bound on the shutdown.

    The limit before `latch()` (review round 1, R2): on the exits that do not come through the handler (a
    KeyboardInterrupt raised directly, or an ordinary exception, out of the loop; an exception out of `_run`), a FIRST
    signal in the few bytecodes before `latch()` takes effect raises (the handler latches first) and replaces the
    exception in flight. That KeyboardInterrupt leaves the `except` clause it landed in. In `_run`'s clauses, the
    cleanup that clause would have started (`shut_down`, or the sessions' shutdown) is not run; `run`'s exit takes the
    interrupt (the further signals said, then the final wait: if the log writer is stalled the process ends there with
    status 130; otherwise `run` re-raises the KeyboardInterrupt and the interpreter's own exit decides the status),
    and what was not stopped is left to the next node process's recovery. In `run`'s own clause, it leaves `run` before the final wait, into the interpreter's exit, as
    on main. It cannot recreate the acquire-window deadlock: the main thread's two explicit acquisitions
    (`unproved`'s, the report lock's) run only inside cleanup, which such a signal either skips or finds already
    latched, so no later signal raises there (`try_stopping` runs on threads that take no signals)."""

    __slots__ = ("latched", "further", "said")

    def __init__(self) -> None:
        self.latched = False        # shutting down: set once, never cleared
        self.further = 0            # signals that arrived once latched: counted, not acted on
        self.said = False

    def on_signal(self, signum, frame) -> None:
        # THE handler. Nothing but the flag and the count: no log line, no lock, no I/O, no call (pinned:
        # tests/test_shutdown_latch.py `_handler_problems`). The latch is set BEFORE the raise.
        if self.latched:
            self.further += 1
            return
        self.latched = True
        raise KeyboardInterrupt

    def latch(self) -> None:
        """A route into cleanup that did not come through the handler: from here on no signal raises."""
        self.latched = True

    def say(self) -> None:
        """Once, outside the handler, best effort: how many further signals arrived and were not acted on (numbers
        only; nothing when there were none)."""
        if self.said:
            return
        self.said = True
        try:
            if self.further:
                log.warning("%d further signal(s) arrived during shutdown and were not acted on", self.further)
        except Exception:       # (never into the node's exit)
            pass


def run(hub: str, token: str, *, poll_seconds: float | None = None) -> None:
    """`board node`. (Host-side logging: one writer) This thread is a lifecycle thread for the whole run, registered
    before anything is built or recovered: it never waits for the log writer, so no handler can hold up a signal, a
    report or a save of the node's. After the last signal and report: ONE bounded wait for the writer
    (`_exit_if_stalled`). (Shutdown latch) Whichever way `_run` ends, the latch is set before the final wait, so from
    here to the process's end no signal raises (`ShutdownLatch`)."""
    with hostlog.enqueue_only():
        hostlog.start_writer()      # (eagerly, here, once: nothing restarts it in this process)
        latch = ShutdownLatch()     # (installed by `_run`, before it builds anything)
        try:
            _run(hub, token, poll_seconds=poll_seconds, latch=latch)
        except BaseException as e:
            latch.latch()           # (an exception from before the loop reaches cleanup here first)
            latch.say()
            _exit_if_stalled(_status(e))
            raise
        latch.latch()
        latch.say()
        _exit_if_stalled(0)


def _status(e: BaseException) -> int:
    """The exit status the interpreter would give for `e` escaping `run` (SystemExit's own code, 130 for an
    interrupt, 1 for anything else)."""
    if isinstance(e, SystemExit):
        return e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
    return 130 if isinstance(e, KeyboardInterrupt) else 1


def _exit_if_stalled(status: int) -> None:
    """The node's exit, after its last signal and report: ONE bounded wait for the log writer (EXIT_FLUSH_SECONDS,
    `atexit`'s included). Idle (or no writer could be started: no handler of ours runs, the queued lines are lost):
    the process goes on to exit as ever (`logging.shutdown()` included). Still stuck in a
    handler: the process ends now with `status`, without waiting for that handler (a handler stuck holding its own
    lock would hold `logging.shutdown()` for good). That skips the interpreter's exit work (atexit hooks,
    `logging.shutdown()`, a traceback for an escaping exception, buffered output): every child was signalled and
    every report and save made by then, and the lines still queued behind the stuck handler are lost.
    (Review round 3, R21) An interrupt during the final wait counts as stalled: the process ends now with the status
    already selected, rather than escaping into the interpreter's `logging.shutdown()`, which could block on a stuck
    handler. On the main thread the wait is a poll outside the queue's lock (hostlog `_wait_for`), so the interrupt
    leaves the queue's lock free. Since the shutdown latch (`ShutdownLatch`, set by `run` before this is called) a
    signal no longer raises here; this is kept as defence, for a KeyboardInterrupt raised some other way."""
    try:
        idle = hostlog.final_flush(EXIT_FLUSH_SECONDS)
    except KeyboardInterrupt:
        idle = False
    if not idle:
        os._exit(status)


def _run(hub: str, token: str, *, poll_seconds: float | None = None, latch: ShutdownLatch) -> None:
    from .config import Settings, home
    log_to_stderr()
    settings = Settings.load()
    config = DispatchConfig.from_dict(settings.dispatch, settings=settings)
    log_dir = home() / "data" / "node-logs"
    # (Supervisor review fixes, R5 S3 and R3) THIS process owns the data directory (and an external supervisor state
    # root) before the restore, the release status reset and any worker: a second node process on either is refused
    # here, with one line, and starts nothing (not even its signal handlers). Held for the process's life
    # (`ownership`, never closed: the kernel lets go at the process's end, a crash included). (Sol's review of 3ef583c,
    # finding 2) The data directory's lock comes before the supervision state is resolved: `take` does both, in order.
    try:
        state, ownership = supervisor_state.take(log_dir)     # noqa: F841 (held, not used)
    except supervisor_state.NodeLocked as e:
        print(f"board node: {e}", file=sys.stderr, flush=True)
        raise SystemExit(2) from None

    # ONE handler for both (ShutdownLatch): the first signal starts the shutdown, every later one is only counted
    signal.signal(signal.SIGTERM, latch.on_signal)      # launchd and `kill` stop the node cleanly, runs included
    # Ctrl-C, the same way, but only where main would have shut down on it: Python's own interrupt handler, whose
    # KeyboardInterrupt the latch's first signal is. Any other inherited disposition is left exactly as it was, as
    # main leaves it (review round 1, R1): IGNORED (a background job, a nohup-style launcher, a supervisor: SIGINT
    # stays ignored), the default ACTION (the process ends by the signal), another handler (an embedding's own, which
    # keeps its own behaviour), or None (one not installed from Python, which could not be put back).
    if signal.getsignal(signal.SIGINT) is signal.default_int_handler:
        signal.signal(signal.SIGINT, latch.on_signal)
    with httpx.Client(base_url=hub.rstrip("/"), headers={"Authorization": "Bearer " + token},
                      timeout=CALL_TIMEOUT, trust_env=False) as client:
        node = Node(client, config, log_dir, state=state)
        node.recover()      # local cleanup first: it must not depend on reaching the hub
        if node.sessions is not None:
            node.sessions.recover()
        # (Supervisor review fixes, R5 S4) the status owner: one step now (the first hello carries its snapshot), then
        # its own thread, so the restore watch never waits behind a hub call
        node.status_step()
        node.start_status()
        try:
            # (Sol's review of 16d6c16, finding 2) from the status thread's start, every step of the start is under a
            # cleanup boundary: a first hello that fails (or anything after it) stops and joins the status threads
            # (bounded) before the exception goes on, exactly as it went before
            me = node.hello()
            print(f"node {me['node']} connected to {hub}: {len(me['projects'])} project(s), runners "
                  f"{', '.join(me['runners']) or 'none'}"
                  + (f", hosting up to {config.sessions.max_live} session(s)" if node.sessions is not None else ""),
                  flush=True)
            if node.sessions is not None:
                node.sessions.start()   # their own loop: a message starts a turn without waiting for poll_seconds
        except BaseException:
            latch.latch()       # (no signal raises in this cleanup either)
            try:
                node.stop_status()
            except Exception:
                pass
            raise
        try:
            while True:
                try:
                    node.tick()
                except httpx.HTTPError as e:
                    log.warning("hub unreachable: %s", hostlog.facts(e))
                time.sleep(poll_seconds or config.poll_seconds)
        except KeyboardInterrupt:
            latch.latch()       # (already set when it came through the handler; one raised directly sets it here)
            shut_down(node)
        except BaseException:
            latch.latch()       # (an ordinary exception out of the loop: no signal raises in its cleanup either)
            try:
                node.stop_status()      # (R5 S4: its threads joined, bounded, whatever ends the loop)
            except Exception:
                pass
            if node.sessions is not None:
                node.sessions.shutdown()    # whatever ends this loop, no session process is left running behind it
            raise
