"""Machine nodes: the dispatcher on the hub launches agents on other machines (DESIGN_NOTES "Nodes").

The hub is the board's one dispatcher. It still decides everything about a launch: which rule covers it, the budget,
one run per agent and per run directory, max_concurrent, timeouts, requeue after a stop. What it cannot do is start a
process on another machine. A *node* (`board node`, node.py) runs on each other machine, signs in with its own token
(an agent identity whose runtime is `node`), and connects out to the hub (directly on the same machine, or through
`board gateway` over Tailscale). It never accepts a connection.

- `hello`: every few seconds the node reports what it can run: the projects it has checked out (the keys of its own
  `[dispatch] worktrees`) and its runner keys (agent names or runtimes, as in `[dispatch] runners`), plus its
  max_concurrent, and the runner keys it can give a scoped headless browser (its own `[dispatch.headless_browser]`,
  with the browser command on PATH and a Codex config that leaves the server name alone). Stored under NODE_PREFIX
  with `last_seen`. A node unseen for NODE_STALE_SECONDS offers nothing.
- The hub decides what each node may take: `[dispatch.nodes.<name>] projects = [...]` and `agents = [...]` in the
  hub's board.local.toml. A node with no entry gets nothing, and a node offering a project or agent outside its
  entry is not given it, whatever it claims.
- A node identity is only a node: core refuses it on every agent route and MCP tool (api.principal,
  mcp_server.principal); it can call nothing but `/api/nodes/*` and `/api/whoami` (which the gateway needs).
- When the hub would launch an agent for a project it has no run directory for, and a live node offers that project
  and a runner for the agent (by name, else by its runtime), the dispatcher records an *assignment* (RUN_PREFIX)
  instead of spawning: run id, agent, thread, project, the prompt the hub built, and the timeouts. The dispatcher
  tracks it through RemoteChild, which has the shape of a local child (poll / terminate / kill).
- The node picks up its assignments (`assignments`), starts the runner from ITS OWN config (template, env, run
  directory: nothing executable comes from the hub, only the prompt text the hub's dispatcher wrote), and reports
  `running` (pid) and `ended` (exit code). A browser-bound run goes only to a node that offers a headless browser
  for the runner it would use; the assignment then carries the bound origins (the hub's binding and deny gate decide
  them) and the node attaches its own browser server with exactly those origins. It enforces the timeout and kill grace itself and honours a stop the hub
  requested (terminate / kill).
- A node that goes silent while its run is unfinished: after NODE_LOST_SECONDS the run counts as ended (exit -1,
  error `node_lost`), so the dispatcher settles or requeues its requests as for any ended run. The node stops its own
  runs well before that (node.SELF_STOP_SECONDS without hub contact), and kills any local run the hub no longer
  lists, so a lost run never keeps going beside its replacement.
- A stop the hub requests for a run the node has not started yet ends it on the hub at once ("stopped before
  start"), and the node refuses to start an assignment that carries a stop.

Any agent CLI works: the node only needs a runner template for it, exactly as the local dispatcher does. The launched
agent reaches the board through its own MCP or HTTP client configuration on that machine (README "Reaching the board
from other machines").
"""
from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Callable

from . import access as _access, db, run_attempts
from .core import Board, Conflict, Forbidden, Invalid, NotFound, Principal

NODE_RUNTIME = "node"
NODE_PREFIX = "node.info."     # <node name>: {projects, runners, headless_browser, max_concurrent, last_seen, sessions}
RUN_PREFIX = "node.run."       # <run id>: the assignment and its state
NODE_STALE_SECONDS = 60        # a node unseen this long is offered no new work
NODE_LOST_SECONDS = 180        # ... and its unfinished runs count as ended
RELEASED_RETAIN_SECONDS = 30 * 86400    # (C3-2c-b-3) a settled supervised run's release kept this long, for replays
# (C3-2c-c part 2) The run-attempt protocol this hub speaks: a node states it in its hello's capability and on its
# assignment fetches; a marked assignment is served only to a fetch stating exactly this version
RUN_ATTEMPTS_VERSION = 1
# Why the hub does not count on a node for supervised runs now (typed; `readiness`). A node with its key off says
# exactly what main's says, so it cannot be told from an older build: one reason for both
NOT_ADVERTISED = "not_advertised"     # its latest hello states no run-attempt support: its key off, or an older build
OLDER_PROTOCOL = "other_protocol"     # it states another version of the protocol
STALE = "readiness_stale"             # its stated readiness is older than NODE_STALE_SECONDS (the liveness rule)
NOT_READY = "not_ready"               # it says it is not ready, without a reason the hub knows
NODE_REASONS = ("supervision_not_working", "journal_not_whole", "outbox_unreadable")   # node_runs NOT_READY_*


class NotReady(Conflict):
    """(C3-2c-c part 2) A supervised assignment's node is not ready inside the publication transaction: nothing is
    published (the dispatcher's launch waits for a ready node). (C3-2c-d) `why`: the typed reason, for the status."""

    def __init__(self, message: str = "", why: str | None = None):
        super().__init__(message)
        self.why = why


# (C3-2c-d) Why a node chosen for a route no longer fits it (`fits`), beside the readiness reasons above
ROUTE_GONE = "route_gone"     # it no longer offers this route: unseen past NODE_STALE_SECONDS, its runner, project,
#                               headless browser or signed-in access gone, or the hub's grant no longer covers it
NODE_FULL = "node_full"       # it has no room for one more run (its max_concurrent)


class RouteChanged(NotReady):
    """(C3-2c-d) What a supervised assignment's route was chosen for no longer holds inside the publication
    transaction (`fits`: its runner, browser access or headless browser, or its room): nothing is published, and the
    dispatcher's launch is given back for a fresh decision on a later pass."""

    def __init__(self, node: str, why: str):
        super().__init__(f"node {node} no longer fits this run's route ({why}): nothing is published", why)


MAX_ITEMS = 200
STATES = ("assigned", "running", "ended")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def _get(conn, key: str) -> Any:
    row = conn.execute("SELECT value FROM board_state WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row["value"])
    except (TypeError, ValueError):
        return None


def _put(conn, key: str, value: Any, by: str, now: float) -> None:
    conn.execute("""INSERT INTO board_state(key, value, updated_by, updated_at) VALUES (?, ?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at""", (key, json.dumps(value), by, now))


def _require_node(board: Board, p: Principal) -> None:
    if p.is_human or p.runtime != NODE_RUNTIME:
        raise Forbidden("only a node identity (runtime 'node') may do this")
    board._check_agent_write(p)


def _strings(value: Any, what: str, check=None) -> list[str]:
    if (not isinstance(value, list) or len(value) > MAX_ITEMS
            or any(not isinstance(v, str) or not v or len(v) > 1024 for v in value)):
        raise Invalid(f"{what} must be a list of at most {MAX_ITEMS} non-empty strings")
    if check is not None and any(not check(v) for v in value):
        raise Invalid(f"{what} contains an invalid entry")
    return sorted(set(value))


def _access_levels() -> tuple[str, ...]:
    from .session_access import LEVELS
    return LEVELS


def validate_output_paths(value: Any, projects: list[str], runners: list[str]) -> dict:
    """Validate the node's path declarations lexically. The node alone checks its own disk."""
    def plain(path):
        return (isinstance(path, str) and path.startswith("/") and path != "/" and path.isprintable()
                and len(path) <= 1024 and all(p not in ("", ".", "..") for p in path.split("/")[1:]))

    if not isinstance(value, dict) or set(value) - {"deferred"} != {"dirs", "roots"}:
        raise Invalid("output_paths must contain dirs and roots")
    deferred = value.get("deferred", [])
    if not isinstance(deferred, list) or len(deferred) > len(runners) or any(k not in runners for k in deferred):
        raise Invalid("output_paths.deferred needs offered runners")
    dirs, roots = value["dirs"], value["roots"]
    if (not isinstance(dirs, dict) or len(dirs) > MAX_ITEMS
            or any(p not in projects or not plain(p) or not plain(d) for p, d in dirs.items())):
        raise Invalid("output_paths.dirs needs offered projects and absolute directories")
    if not isinstance(roots, dict) or not set(roots).issubset(runners):
        raise Invalid("output_paths.roots needs offered runners")
    for table in roots.values():
        if (not isinstance(table, dict) or len(table) > MAX_ITEMS
                or any(not plain(p) or not isinstance(paths, list) or not 1 <= len(paths) <= 10
                       or not all(map(plain, paths)) for p, paths in table.items())):
            raise Invalid("invalid output_paths.roots entry")
    return value


def output_roots(info: dict, project: str, agent: str, runtime: str | None) -> tuple[str, ...] | None:
    """Runner-specific paths. None means no support. An empty tuple defers to the node's rendered workspace."""
    project = project.rstrip("/") or "/"
    key = runner_key(info, agent, runtime)
    paths = info.get("output_paths")
    if not paths or not key:
        return None
    if key in paths.get("deferred", []):
        return ()
    return (paths.get("dirs", {}).get(project, project),
            *paths.get("roots", {}).get(key, {}).get(project, []))


def hello(board: Board, p: Principal, projects: Any, runners: Any, max_concurrent: Any,
          headless_browser: Any = None, checkout_roots: Any = None, access: Any = None,
          sessions: Any = None, session_host: Any = None, homes: Any = None, usage: Any = None,
          held_launches: Any = None, held_checkouts: Any = None, admission_closed: Any = None,
          held_checkouts_cut: Any = None, supervisor: Any = None, held_runs: Any = None,
          run_attempts: Any = None, output_paths: Any = None) -> dict:
    """A node's heartbeat: what it can run now. Returns the hub's time and the node's view of itself.
    `headless_browser`: the runner keys (a subset of `runners`) the node can give a scoped headless browser.
    `checkout_roots`: the node's own `[dispatch] checkout_roots`; it runs any Git checkout it finds inside them.
    `access`: the node's `[dispatch.runner_access]`, runner key -> access entries (access.py), for runners it offers.
    `sessions`: {"max_live": n} when the node hosts sessions (its `[dispatch.sessions] enabled`, hosted.py).
    `session_host`: {"tree": 1, "runners": {key: [words]}} from a node that speaks the child-session protocol
    (hosted_tree.py): for each runner it can start a child session from, the access words it can start one at
    (session_access.LEVELS). Optionally `dirs`: {key: directory} for a runner that can be a session in that one
    directory only. A node that does not say so gets no child sessions.
    `homes`: runner key (one the node offers) -> the account folder that runner's processes use there
    ([dispatch.runner_homes], agent_accounts.py): a path, for the human's view only. The hub never acts on it.
    `usage`: runner key -> each window's latest plan usage its hosted sessions saw (account_pools.clean_report), sent
    only after this hub's answer asked for it (`report_usage`, while it has account pools). Advisory: it orders a
    pool's eligible members and decides nothing else; what cannot be used is dropped, never a refusal.
    `held_launches` (Ownership C3-3): the supervised launches the node restored at its start and still holds (their
    checkouts admit no work there), each {launch, checkout, session, reason, final}; sent only while there are any. For
    the human's view only (`board node-held` and `board node-release` act on that machine): the hub never acts on it.
    `held_checkouts` (Supervisor review fixes, R2): the checkouts the LIVE node holds or is stopping now, each
    {checkout, reason, session, waiting_sessions, waiting_runs}; `admission_closed` (R5 S1): why the node admits no work
    at all. Each sent only while there is one; for the human's view only; what is not one is dropped.
    `held_checkouts_cut` (C3-2b-6, Part 0, P4): for a held checkout whose waiter lists the node cut to MAX_ITEMS, how
    many it left out, each {checkout, waiting_cut}; kept on the held checkout of that path as `waiting_cut`. Optional
    both ways: an older node never sends it, an older hub refuses it once (422) and the node sends it no more.
    `run_attempts` (C3-2c-c part 2): the node's run-attempt capability, {"version": n, "ready": bool[, "reason":
    a typed reason]}, sent only by a node whose `[dispatch.runs] supervisor` is on. Kept with this hello's time
    (`at`) and judged by `readiness`; a hello that omits it (an older build, or a node whose key is off now) or
    carries a malformed one CLEARS what was stored: the node is not ready."""
    _require_node(board, p)
    capability = _run_attempts(run_attempts)
    held_launches = _held_launches(held_launches)
    held_runs = _held_runs(held_runs)
    held_checkouts = _with_cut(_held_checkouts(held_checkouts), held_checkouts_cut)
    admission_closed = admission_closed if _text(admission_closed, 600) else None
    supervisor = _supervisor(supervisor)
    projects = _strings(projects, "projects", lambda v: v.startswith("/"))
    runners = _strings(runners, "runners", lambda v: _NAME.fullmatch(v) is not None)
    headless = _strings([] if headless_browser is None else headless_browser, "headless_browser",
                        lambda v: v in runners)
    roots = _strings([] if checkout_roots is None else checkout_roots, "checkout_roots",
                     lambda v: v.startswith("/") and v != "/")
    held = {}
    if access is not None:
        if not isinstance(access, dict) or len(access) > MAX_ITEMS or any(k not in runners for k in access):
            raise Invalid("access maps runner keys the node offers to lists of access entries")
        try:
            held = {k: _access.parse(v, f"access {k}") for k, v in access.items()}
        except ValueError as e:
            raise Invalid(str(e)) from None
    if isinstance(max_concurrent, bool) or not isinstance(max_concurrent, int) or not 1 <= max_concurrent <= 50:
        raise Invalid("max_concurrent must be an integer from 1 to 50")
    if sessions is not None:
        live = sessions.get("max_live") if isinstance(sessions, dict) else None
        if set(sessions if isinstance(sessions, dict) else ()) != {"max_live"} or isinstance(live, bool) \
                or not isinstance(live, int) or not 1 <= live <= 50:
            raise Invalid('sessions must be {"max_live": an integer from 1 to 50}')
    hosting = None
    if session_host is not None:
        tree = session_host.get("tree") if isinstance(session_host, dict) else None
        keys = set(session_host) if isinstance(session_host, dict) else set()
        if (sessions is None or not {"tree", "runners"} <= keys <= {"tree", "runners", "dirs"}
                or isinstance(tree, bool) or not isinstance(tree, int) or not 1 <= tree <= 1000):
            raise Invalid('session_host must be {"tree": a version number, "runners": {...}} beside sessions')
        offered = session_host["runners"]
        # Each item is checked to be a word BEFORE anything is done with the list: an object or an array in it is a
        # malformed hello (400), not something to hash.
        if (not isinstance(offered, dict) or len(offered) > MAX_ITEMS or any(
                k not in runners or not isinstance(w, list) or not w or len(w) > len(_access_levels())
                or any(not isinstance(x, str) or x not in _access_levels() for x in w) or len(set(w)) != len(w)
                for k, w in offered.items())):
            raise Invalid("session_host runners maps runner keys the node offers to the access words (read-only, "
                          "workspace, full) a child session can be started at")
        dirs = session_host.get("dirs", {})
        if (not isinstance(dirs, dict) or any(
                k not in offered or not isinstance(d, str) or not d.startswith("/") or len(d) > 1024
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in d) for k, d in dirs.items())):
            raise Invalid("session_host dirs maps runner keys in session_host runners to the one directory (an "
                          "absolute path) such a runner can be a session in")
        hosting = {"tree": tree, "runners": {k: [x for x in _access_levels() if x in w] for k, w in offered.items()}}
        if dirs:
            hosting["dirs"] = dict(dirs)
    if homes is not None and (not isinstance(homes, dict) or len(homes) > MAX_ITEMS or any(
            k not in runners or not isinstance(v, str) or not v.startswith("/") or len(v) > 1024
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in v) for k, v in homes.items())):
        raise Invalid("homes maps runner keys the node offers to the account folder (an absolute path) each uses")
    from . import account_pools
    # Usage is advisory (account_pools.py, rule (b)): what cannot be used is dropped, never a refusal of the hello, and
    # nothing is kept while the hub has no pools.
    spawn = account_pools._spawn(board)     # one reading of the hub's pools and pool_headroom for this hello
    pooled = account_pools.configured(board, spawn)
    usage = account_pools.clean_report(usage, runners) if pooled else {}
    now = board.now()
    info = {"projects": [x.rstrip("/") or "/" for x in projects], "runners": runners,
            "headless_browser": headless, "checkout_roots": [x.rstrip("/") for x in roots], "access": held,
            "max_concurrent": max_concurrent, "last_seen": now}
    if output_paths is not None:
        info["output_paths"] = validate_output_paths(output_paths, info["projects"], runners)
    if sessions is not None:
        info["sessions"] = {"max_live": sessions["max_live"]}
    if hosting is not None:
        info["session_host"] = hosting
    if homes:
        info["homes"] = dict(homes)
    if held_launches:
        info["held_launches"] = held_launches
    if held_runs:
        info["held_runs"] = held_runs   # (C3-2c-b-3) only while there is one: an older node's record is main's
    if held_checkouts:
        info["held_checkouts"] = held_checkouts
    if admission_closed is not None:
        info["admission_closed"] = admission_closed
    if supervisor is not None:
        info["supervisor"] = supervisor
    if capability is not None:
        # (C3-2c-c part 2) only when sent: a node with its key off (and every older one) has main's record
        info["run_attempts"] = capability | {"at": now}
    with db.write_tx(board.conn) as c:
        _put(c, NODE_PREFIX + p.name, info, p.name, now)
        if pooled:      # every hello while pools are configured: what it carries kept, the record pruned
            try:
                account_pools.store_usage(c, p.name, usage, runners, now, spawn.pool_headroom)
            except Exception:
                account_pools._once("the hub could not keep a node's usage report; it is advisory and was dropped")
        # A node that does not (or no longer) host child sessions is listed none, so it can never report on one
        # or end it; one that no longer speaks the level a child there needs must not run it: the hub ends those it
        # had there, in this transaction (hosted_tree.end_orphans, which ends nothing for a node that is as it was).
        from . import hosted_tree
        hosted_tree.end_orphans(c, p.name, "hub", now, results=hosted_tree.hosted._results_on(board))
        # Ended runs are kept a day for the record, then dropped so polls never scan the whole history. (C3-2c-b-3) A
        # supervised run's released record is its release evidence and the acknowledgment its node may replay after a
        # lost answer: kept until its dispatch record has DURABLY taken this exact attempt's release (its
        # `released_attempt`, written with its settled status, from which the settlement of its requests completes
        # even if this record is gone) and for RELEASED_RETAIN_SECONDS (DESIGN_NOTES, the retention boundary); an
        # ordinary run's (no marker) is main's, as before
        from .dispatch import Dispatcher
        c.execute("""DELETE FROM board_state WHERE key >= ? AND key < ? AND updated_at < ?
                     AND json_valid(value) AND json_extract(value, '$.state') = 'ended'
                     AND (COALESCE(json_type(value, '$.supervised'), 'null') IN ('null', 'false')
                          OR (updated_at < ? AND EXISTS (
                              SELECT 1 FROM board_state d WHERE d.key = ? || json_extract(board_state.value, '$.run_id')
                              AND json_valid(d.value)
                              AND json_extract(d.value, '$.released_attempt')
                                  = json_extract(board_state.value, '$.attempt'))))""",
                  (RUN_PREFIX, RUN_PREFIX[:-1] + chr(ord(RUN_PREFIX[-1]) + 1), now - 86400,
                   now - RELEASED_RETAIN_SECONDS, Dispatcher.RUN_PREFIX))
    # Only a hub with account pools asks for usage (`report_usage`): without them the answer is what it always was.
    # (Sol's review of fb13118, finding 3) `marked_runs`: a supervised run is assigned to this node and not ended, so a
    # node whose key is off now and that owns no run state still fetches them (stating the protocol) and refuses them
    # before GO, typed, instead of never seeing them. Only then: with no marked run (every hub with its key off) the
    # answer is as it was
    marked = has_marked(board.conn, p.name)
    return ({"node": p.name, "hub_time": now, **info} | ({"report_usage": True} if pooled else {})
            | ({"marked_runs": True} if marked else {}))


def _run_attempts(value: Any) -> dict | None:
    """(C3-2c-c part 2) A node's run-attempt capability as the hub keeps it: exactly {"version": an int, "ready": a
    bool} plus, only when not ready, a "reason" (a short word). Anything else is no capability (None): the node is not
    ready, never refused (a node of another version must not be cut off)."""
    if not isinstance(value, dict) or not {"version", "ready"} <= set(value) <= {"version", "ready", "reason"}:
        return None
    version, ready, reason = value["version"], value["ready"], value.get("reason")
    if type(version) is not int or not 1 <= version <= 1000 or not isinstance(ready, bool):
        return None
    if reason is not None and (ready or not isinstance(reason, str) or re.fullmatch(r"[a-z_]{1,64}", reason) is None):
        return None
    return {"version": version, "ready": ready} | ({"reason": reason} if reason is not None else {})


def readiness(info: Any, now: float) -> str | None:
    """(C3-2c-c part 2) Why the hub does not count on this node for a supervised run now (a typed reason), or None:
    ready. Its latest hello must state this hub's protocol version and say ready, and that statement must be no older
    than NODE_STALE_SECONDS: the same rule that stops a node being offered any new work (`node_for`), so stored
    readiness is never counted on past the node's own liveness."""
    cap = info.get("run_attempts") if isinstance(info, dict) else None
    if not isinstance(cap, dict):
        return NOT_ADVERTISED
    if cap.get("version") != RUN_ATTEMPTS_VERSION:
        return OLDER_PROTOCOL
    at = cap.get("at")
    if not isinstance(at, (int, float)) or isinstance(at, bool) or now - float(at) > NODE_STALE_SECONDS:
        return STALE
    if cap.get("ready") is not True:
        return cap.get("reason") if cap.get("reason") in NODE_REASONS else NOT_READY
    return None


def readiness_at(info: Any) -> float | None:
    """(C3-2c-d) The time of a node's latest readiness statement (its hello's), or None: a decision's freshness."""
    cap = info.get("run_attempts") if isinstance(info, dict) else None
    at = cap.get("at") if isinstance(cap, dict) else None
    return float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else None


_HELD_KEYS = {"launch", "checkout", "session", "reason", "final"}


def _held_launches(value: Any) -> list[dict]:
    """(C3-3) A node's held launches, each exactly {launch: 32 hex, checkout: an absolute path, session: a session id
    or null, reason: text, final: true/false}. For the human's view only, so what is not one is DROPPED, never a
    refusal of the hello (a checkout whose name the hub cannot show must not cut the node off)."""
    def text(v: Any, n: int) -> bool:
        return isinstance(v, str) and 0 < len(v) <= n and not any(ord(ch) < 32 or ord(ch) == 127 for ch in v)

    def good(h: Any) -> bool:
        return (isinstance(h, dict) and set(h) == _HELD_KEYS
                and isinstance(h["launch"], str) and re.fullmatch(r"[0-9a-f]{32}", h["launch"]) is not None
                and text(h["checkout"], 1024) and h["checkout"].startswith("/")
                and (h["session"] is None or text(h["session"], 64)) and text(h["reason"], 300)
                and isinstance(h["final"], bool))
    if not isinstance(value, list):
        return []
    return [dict(h) for h in value[:MAX_ITEMS] if good(h)]


def _text(v: Any, n: int) -> bool:
    return isinstance(v, str) and 0 < len(v) <= n and not any(ord(ch) < 32 or ord(ch) == 127 for ch in v)


def _held_runs(value: Any) -> list[dict]:
    """(C3-2c-b-3) A node's restored runs, each exactly {launch: 32 hex, run: a run id, attempt: a hub attempt}. A
    DIAGNOSTIC for the human's view: what is not one is dropped (never a refusal of the hello), and nothing here, kept,
    absent, malformed or refused, ever clears or changes a run's ownership (only its node's release does)."""
    def fits(h: Any) -> bool:
        return (isinstance(h, dict) and set(h) == {"launch", "run", "attempt"}
                and isinstance(h["launch"], str) and re.fullmatch(r"[0-9a-f]{32}", h["launch"]) is not None
                and _text(h["run"], 200) and run_attempts.is_attempt(h["attempt"]))
    if not isinstance(value, list):
        return []
    return [dict(h) for h in value[:MAX_ITEMS] if fits(h)]


_CHECKOUT_KEYS = {"checkout", "reason", "session", "waiting_sessions", "waiting_runs"}


def _held_checkouts(value: Any) -> list[dict]:
    """(Supervisor review fixes, R2) A live node's held checkouts, each exactly {checkout: an absolute path, reason:
    text, session: a session id or null, waiting_sessions: [session ids], waiting_runs: [run ids]}. For the human's
    view only: what is not one is DROPPED, never a refusal of the hello."""
    def ids(v: Any) -> bool:
        return isinstance(v, list) and all(_text(x, 64) for x in v)

    def good(h: Any) -> bool:
        return (isinstance(h, dict) and set(h) == _CHECKOUT_KEYS and _text(h["checkout"], 1024)
                and h["checkout"].startswith("/") and _text(h["reason"], 300)
                and (h["session"] is None or _text(h["session"], 64))
                and ids(h["waiting_sessions"]) and ids(h["waiting_runs"]))

    def cut(c: dict) -> dict:
        # (The Codex review bot's finding) an oversized waiter list is CUT to the limit, never a reason to drop the
        # held checkout (a node of another version cannot make one disappear); a malformed entry still drops it
        return dict(c) | {"waiting_sessions": c["waiting_sessions"][:MAX_ITEMS],
                          "waiting_runs": c["waiting_runs"][:MAX_ITEMS]}
    if not isinstance(value, list):
        return []
    return [cut(c) for c in value[:MAX_ITEMS] if good(c)]


def _with_cut(checkouts: list[dict], value: Any) -> list[dict]:
    """(C3-2b-6, Part 0, P4) The node's count of waiters cut from each held checkout's lists, put on the held checkout
    of that path (`waiting_cut`, a positive int); what is not one, or names no held checkout, is dropped."""
    if not isinstance(value, list):
        return checkouts
    cut = {}
    for c in value[:MAX_ITEMS]:
        if (isinstance(c, dict) and set(c) == {"checkout", "waiting_cut"} and _text(c["checkout"], 1024)
                and type(c["waiting_cut"]) is int and 0 < c["waiting_cut"] <= 1_000_000):
            cut[c["checkout"]] = c["waiting_cut"]
    return [dict(h) | ({"waiting_cut": cut[h["checkout"]]} if h["checkout"] in cut else {}) for h in checkouts]


def waiting_on_node(info: Any, session_id: Any = None, run_id: Any = None, waiting: bool = False) -> dict | None:
    """(Supervisor review fixes, R2 and R5 S1) Why this session or run waits on its node, from that node's latest
    hello: the held checkout whose waiting work the node named it in (the node's own registry decision, aliases
    included): {checkout, reason}; else, for work the caller knows is waiting (`waiting`: no process yet, not ended),
    a closed admission: {checkout: None, reason}. None: the node does not say it waits."""
    if not isinstance(info, dict):
        return None
    for h in info.get("held_checkouts") or ():
        if not isinstance(h, dict):
            continue
        if (session_id is not None and session_id in (h.get("waiting_sessions") or ())) or (
                run_id is not None and run_id in (h.get("waiting_runs") or ())):
            return {"checkout": h.get("checkout"), "reason": h.get("reason")}
    closed = info.get("admission_closed")
    if waiting and isinstance(closed, str):
        return {"checkout": None, "reason": f"its node admits no work: {closed}"}
    return None


REFUSAL_LIMIT = 300
# (C3-2c-a, P0-3) At most this many characters of a refusal are ever looked at: a hostile `refused` of any length costs
# the hub a fixed amount of work. A text of mostly C* characters can have permitted ones beyond it: those are omitted.
REFUSAL_SCAN = 8 * REFUSAL_LIMIT


def clean_refusal(text: str) -> str:
    """(Review of #147, R4; switch follow-ups, F2) A supervision refusal's text as a person is shown it: every character
    of Unicode category C* dropped (C0 and C1 controls, newlines, format characters such as bidi overrides,
    surrogates, private use, unassigned), then cut to 300. The ONE cleaner: the hub's `_supervisor`, the node's hello
    (Node.hello) and the node's start-up log line (SessionRunner) all call it, so they cannot drift. (C3-2c-a, P0-3) The
    scan stops once 300 permitted characters are kept, and never looks past REFUSAL_SCAN characters: the result is the
    same as before for any text whose first REFUSAL_SCAN characters hold 300 permitted ones (or that is no longer than
    that); permitted characters beyond the budget, in a heavily filtered text, are omitted."""
    kept: list[str] = []
    for c in text[:REFUSAL_SCAN]:
        if not unicodedata.category(c).startswith("C"):
            kept.append(c)
            if len(kept) == REFUSAL_LIMIT:
                break
    return "".join(kept)


def _supervisor(value: Any) -> dict | None:
    """(C3-2b-5, K4) A node's supervision capability: {"on": true}, or {"on": true, "refused": why (text)}. For the
    human's view only, so anything else (not on, or another key) is DROPPED (None), never a refusal of the hello. (Review of #147, R4) The
    refusal's text is cleaned HERE, whatever the node did (`clean_refusal`). (Sol's review of e7420b5, finding 3) One
    left empty is no reason: the capability is kept as {"on": true}, as the node says it when its own cleaning leaves
    nothing (Node.hello), so both sides agree. (Switch follow-ups, F3) A reason that is not text is no reason either:
    the valid {"on": true} is kept and the bad reason omitted, never the whole capability dropped."""
    if not isinstance(value, dict) or value.get("on") is not True or not set(value) <= {"on", "refused"}:
        return None
    why = value.get("refused")
    why = clean_refusal(why) if isinstance(why, str) else None
    return {"on": True} | ({"refused": why} if why else {})


def supervision_view(info: Any, r: dict) -> dict:
    """(C3-2b-5, K4) What a hosted session's view says of supervision, capability and state APART:
    `node_supervisor`, the node's capability from its latest hello, as it said it; and `supervised: true` from the
    SESSION'S OWN process status, as its node reported it with that status (hosted.report's `supervised`, set or
    cleared with every status taken). (Sol's review, finding 2) Never inferred from the capability: a node switched on
    and restarted says so in its hello before the old, unsupervised process's status is cleared, and that process must
    not be labelled supervised. A queued session (no process yet) and an ended one have no `supervised`; one held after
    a restart says so in `held_by_node`."""
    out: dict = {}
    sup = info.get("supervisor") if isinstance(info, dict) else None
    if isinstance(sup, dict) and sup.get("on") is True:
        out["node_supervisor"] = dict(sup)
    if r.get("supervised") is True and r.get("pid") is not None and r.get("state") not in (None, "ended"):
        out["supervised"] = True
    return out


def held_for_session(conn, node: Any, session_id: Any, info: Any = None) -> dict | None:
    """(C3-3) The held launch the session's node says belongs to this session, from that node's latest hello: its
    checkout and why it is held. None: nothing of it is held (or the node does not say). `info`: that hello, when the
    caller has read it already (a session's view reads it once)."""
    if info is None:
        info = _get(conn, NODE_PREFIX + str(node))
    held = info.get("held_launches") if isinstance(info, dict) else None
    for h in held if isinstance(held, list) else ():
        if isinstance(h, dict) and session_id is not None and h.get("session") == session_id:
            return {"checkout": h.get("checkout"), "reason": h.get("reason"), "final": h.get("final") is True}
    return None


def nodes(board: Board) -> list[dict]:
    out = []
    for r in board.conn.execute("SELECT key, value FROM board_state WHERE key >= ? AND key < ?",
                                (NODE_PREFIX, NODE_PREFIX[:-1] + chr(ord(NODE_PREFIX[-1]) + 1))):
        try:
            info = json.loads(r["value"])
        except (TypeError, ValueError):
            continue
        if isinstance(info, dict):
            out.append({"node": r["key"][len(NODE_PREFIX):], **info})
    return out


def _active_runs(conn, node: str) -> int:
    n = 0
    for (value,) in conn.execute("SELECT value FROM board_state WHERE key >= ? AND key < ?",
                                 (RUN_PREFIX, RUN_PREFIX[:-1] + chr(ord(RUN_PREFIX[-1]) + 1))):
        try:
            run = json.loads(value)
        except (TypeError, ValueError):
            continue
        if isinstance(run, dict) and run.get("node") == node and run.get("state") != "ended":
            n += 1
    return n


def under_roots(project: str, roots: list[str]) -> bool:
    """`project` lies strictly inside one of `roots`, by path (the hub cannot see a node's disk; the node checks the
    checkout itself before it starts, DispatchConfig.discovered_checkout)."""
    if ".." in project.split("/") or "//" in project:
        return False
    return any(project.startswith(r.rstrip("/") + "/") for r in roots)


def grant_covers(grant: dict, project: str) -> bool:
    """A hub `[dispatch.nodes.<name>]` entry allows this project: listed, or inside one of its checkout_roots."""
    project = project.rstrip("/") or "/"
    return project in grant.get("projects", []) or under_roots(project, grant.get("checkout_roots", []))


def runner_key(info: dict, agent: str, runtime: str | None) -> str | None:
    """The runner key a node would use for this agent: its name, else its runtime (DispatchConfig.runner_key)."""
    offered = info.get("runners", [])
    return agent if agent in offered else runtime if runtime and runtime in offered else None


def node_for(board: Board, project: str, agent: str, runtime: str | None,
             allowed: dict[str, dict] | None = None, *, headless_browser: bool = False,
             room: bool = True, browser_origins: list[str] | None = None, sessions: bool = False,
             at: float | None = None, ready: bool = False) -> str | None:
    """The live node that offers this project and a runner for this agent (its name, else its runtime), that the hub
    allows to take both (`allowed`: [dispatch.nodes]), and that has room; the most recently seen first. With
    `headless_browser`, only a node that offers a scoped headless browser for that runner. With `room=False`, a full
    node counts too. With `browser_origins`, only a node whose runner for this agent declares a signed-in browser for
    each of them (access.py) and whose hub grant lists that access too. With `sessions`, only a node that hosts
    sessions (hosted.py). `at`: the moment liveness is judged at (default: now), so that a choice and the start it
    makes judge one node by one moment (account_pools.py). (C3-2c-c part 2) With `ready` (the dispatcher's
    `[dispatch.runs] supervisor` on), only a node ready for supervised runs now (`readiness`); without it, main's."""
    now = board.now() if at is None else at
    for info in _candidates(board, project, agent, runtime, allowed, headless_browser=headless_browser,
                            browser_origins=browser_origins, sessions=sessions, now=now):
        if ready and readiness(info, now) is not None:
            continue
        if room and _active_runs(board.conn, info["node"]) >= int(info.get("max_concurrent") or 1):
            continue
        return info["node"]
    return None


def unready(board: Board, project: str, agent: str, runtime: str | None, allowed: dict[str, dict] | None = None, *,
            headless_browser: bool = False, browser_origins: list[str] | None = None) -> dict[str, str]:
    """(C3-2c-c part 2) The nodes that would take this run but for their readiness (room aside), each with why it is
    not ready (`readiness`): what the dispatch status says of a supervised run that waits for a ready node."""
    now = board.now()
    # (Sol's review of fb13118, finding 4) a node unseen past NODE_STALE_SECONDS is kept HERE (never for publication:
    # `node_for` drops it): a run whose one node went silent waits for it, said `readiness_stale`, instead of taking
    # main's path (its preflight would block the request for want of a local directory)
    return {info["node"]: why for info in _candidates(board, project, agent, runtime, allowed,
                                                      headless_browser=headless_browser,
                                                      browser_origins=browser_origins, now=now, live_only=False)
            if (why := readiness(info, now)) is not None}


def fits(board: Board, node: str, project: str, agent: str, runtime: str | None,
         allowed: dict[str, dict] | None = None, *, headless_browser: bool = False,
         browser_origins: list[str] | None = None, room: bool = True, ready: bool = True) -> str | None:
    """(C3-2c-d) Whether `node`, chosen for this route earlier, still takes it NOW, by `node_for`'s own filters (the
    hub's grant, the node's projects and runner, its headless browser, its signed-in access, its liveness), its
    readiness (with `ready`) and its room (with `room`): None, or why not (a typed word: ROUTE_GONE, a readiness reason,
    NODE_FULL). Read on the caller's connection, so inside its transaction when it has one."""
    now = board.now()
    info = next((i for i in _candidates(board, project, agent, runtime, allowed, headless_browser=headless_browser,
                                        browser_origins=browser_origins, now=now) if i["node"] == node), None)
    if info is None:
        return ROUTE_GONE
    if ready and (why := readiness(info, now)) is not None:
        return why
    if room and _active_runs(board.conn, node) >= int(info.get("max_concurrent") or 1):
        return NODE_FULL
    return None


def _candidates(board: Board, project: str, agent: str, runtime: str | None, allowed: dict[str, dict] | None, *,
                headless_browser: bool, browser_origins: list[str] | None, now: float, sessions: bool = False,
                live_only: bool = True):
    """`node_for`'s nodes before readiness and room, the most recently seen first (main's filters, in main's order).
    `live_only=False` (`unready`'s diagnostic alone) keeps the nodes unseen past NODE_STALE_SECONDS."""
    project = project.rstrip("/") or "/"
    keys = {agent} | ({runtime} if runtime else set())
    for info in sorted(nodes(board), key=lambda i: -float(i.get("last_seen") or 0)):
        if live_only and now - float(info.get("last_seen") or 0) > NODE_STALE_SECONDS:
            continue
        grant = (allowed or {}).get(info["node"])
        if (not grant or not grant_covers(grant, project)
                or agent not in grant.get("agents", []) and not (runtime and runtime in grant.get("agents", []))):
            continue
        if ((project not in info.get("projects", []) and not under_roots(project, info.get("checkout_roots", [])))
                or not keys & set(info.get("runners", []))):
            continue
        if headless_browser and runner_key(info, agent, runtime) not in info.get("headless_browser", []):
            continue
        if sessions and not info.get("sessions"):
            continue
        if browser_origins:
            need = {_access.browser(o) for o in browser_origins}
            held = set((info.get("access") or {}).get(runner_key(info, agent, runtime) or "", []))
            if not need <= held or not need <= set(grant.get("access", [])):
                continue
        yield info


def assign(board: Board, node: str, run: dict, also: tuple[str, Any] | None = None,
           check: Callable[[], str | None] | None = None) -> None:
    """Record an assignment for `node` (called by the hub's dispatcher, in its own process). (C3-2c-b-3) `also`: one
    more (key, value) written in the SAME transaction (the dispatcher's own record of a supervised run, so both
    ownership records commit together, or neither does). (C3-2c-c part 2) A supervised (marked) assignment is published
    only while its node is ready, read again INSIDE this transaction (`readiness`: its hello may have changed since the
    dispatcher chose it); else `NotReady` and nothing is written. (C3-2c-d) `check`, for a marked one only: what else
    its route was chosen for, asked after readiness and before any write, in this transaction (the dispatcher's
    `fits`); a reason makes it `RouteChanged` and nothing is written. An ordinary one is main's."""
    now = board.now()
    record = {"node": node, "state": "assigned", "pid": None, "exit_code": None, "stop": None, "error": None,
              "created_at": now, "updated_at": now, **run}
    with db.write_tx(board.conn) as c:
        if _get(c, RUN_PREFIX + run["run_id"]) is not None:
            raise Conflict(f"run {run['run_id']} is already assigned")
        # (Sol's review of fb13118, finding 5) judged at a time read INSIDE the transaction: a wait for the write lock
        # that crosses the freshness deadline must not publish on the earlier time
        if run_attempts.supervised(run) and (why := readiness(_get(c, NODE_PREFIX + node), board.now())) is not None:
            raise NotReady(f"node {node} is not ready for supervised runs now ({why}): nothing is published", why)
        if check is not None and run_attempts.supervised(run) and (why := check()) is not None:
            raise RouteChanged(node, why)
        if run.get("outputs") and not (_get(c, NODE_PREFIX + node) or {}).get("output_paths"):
            raise RouteChanged(node, ROUTE_GONE)
        _put(c, RUN_PREFIX + run["run_id"], record, "dispatcher", now)
        _put_also(c, also, now)


def run(board: Board, run_id: str) -> dict | None:
    value = _get(board.conn, RUN_PREFIX + run_id)
    return value if isinstance(value, dict) else None


def assignments(board: Board, p: Principal, protocol: Any = None, output_paths: int | None = None) -> dict:
    """This node's unfinished runs: new ones to start, and stop requests for running ones.

    (C3-2c-c part 2) A supervised (marked) run is listed only to a fetch that states this hub's run-attempt protocol
    (`protocol`: its `?run_attempts=`, exactly RUN_ATTEMPTS_VERSION), whatever the node's stored readiness says: an older process
    polling under the same node identity (same token, the new process's fresh hello beside it) is never handed marked
    work, and never handed it unmarked either. Such a fetch gets main's listing without the run, which stays assigned
    on the hub, shown in the dispatch status with its node's readiness, for the node that states the protocol."""
    _require_node(board, p)
    speaks = type(protocol) is int and protocol == RUN_ATTEMPTS_VERSION
    out = []
    for (value,) in board.conn.execute("SELECT value FROM board_state WHERE key >= ? AND key < ?",
                                       (RUN_PREFIX, RUN_PREFIX[:-1] + chr(ord(RUN_PREFIX[-1]) + 1))):
        try:
            r = json.loads(value)
        except (TypeError, ValueError):
            continue
        if isinstance(r, dict) and r.get("node") == p.name and r.get("state") != "ended":
            item = {k: r.get(k) for k in ("run_id", "agent", "runtime", "thread_id", "project", "prompt",
                                          "timeout_seconds", "kill_grace_seconds", "headless_browser", "state",
                                          "stop")}
            if "outputs" in r:
                if output_paths != 1:
                    continue    # a pre-upgrade process sharing the node's identity cannot check these paths
                item["outputs"] = r["outputs"]
            if r.get("browser_access"):   # only then, so a node older than this field sees nothing new
                item["browser_access"] = r["browser_access"]
            if run_attempts.supervised(r) and not speaks:
                continue        # (C3-2c-c part 2) never to a fetch that does not state the protocol
            if run_attempts.supervised(r):
                # (C3-2c-b-3) only a marked run, its attempt as kept (a malformed one too: the node then fails closed,
                # never runs it as an ordinary run); an ordinary run's entry is main's, byte for byte
                item["supervised"] = {"attempt": r.get("attempt")}
            out.append(item)
    # (Sol's review of fb13118, finding 2) the hub's AFFIRMATIVE word that it speaks the protocol, only to a fetch that
    # stated it (every other answer is main's): a node lets a marked run go only on a listing that carries it, never on
    # one from a hub that lists marks without enforcing the protocol (the base build, 666d960)
    return {"node": p.name, "runs": out} | ({"run_attempts": RUN_ATTEMPTS_VERSION} if speaks else {})


def has_marked(conn, node: str) -> bool:
    """(Sol's review of fb13118, finding 3) The node has an unended supervised (marked) run assigned to it."""
    for (value,) in conn.execute("SELECT value FROM board_state WHERE key >= ? AND key < ?",
                                 (RUN_PREFIX, RUN_PREFIX[:-1] + chr(ord(RUN_PREFIX[-1]) + 1))):
        try:
            r = json.loads(value)
        except (TypeError, ValueError):
            continue
        if isinstance(r, dict) and r.get("node") == node and r.get("state") != "ended" and run_attempts.supervised(r):
            return True
    return False


def report(board: Board, p: Principal, run_id: str, state: str, pid: Any = None, exit_code: Any = None,
           error: Any = None, checkout: Any = None, *, attempt: Any = None, disposition: Any = None,
           reason: Any = None, go: Any = None, released_by: Any = None) -> dict:
    """The node reports a run `running` (with its pid) or `ended` (with its exit code, or an error, and what it found
    in the run's checkout: {"clean": bool, "detail": str, "path": the checkout it inspected},
    workstreams.checkout_blocker).

    (C3-2c-b-3) A supervised run's reports are ATTEMPT-scoped (`attempt`, and `disposition`, `reason`, `go`,
    `released_by`): malformed ones are refused (400) before anything is read; then, INSIDE the write transaction, the
    node (404) and the exact attempt (409: another attempt, none for a marked run, one for an unmarked run, or a record
    whose own identity is unusable) BEFORE terminal idempotency, so a duplicate release is answered with the committed
    record, unchanged, and a stale one is never swallowed as a duplicate (`run_attempts.apply`). Every 409 is
    definitive: the node keeps such a release, refused, and never sends it again. The answer is the record as `apply`
    leaves it (its flat `attempt`, its `disposition`, its `stop`). A report with none of these fields about an
    unmarked run is main's, byte for byte."""
    _require_node(board, p)
    scoped = (attempt, disposition, reason, go, released_by) != (None,) * 5
    if scoped:
        why = run_attempts.check_report(state, attempt, disposition, reason, go, released_by, exit_code)
        if why is not None:
            raise Invalid(why)
    if state not in ("running", "ended"):
        raise Invalid("state must be running or ended")
    for name, v in (("pid", pid), ("exit_code", exit_code)):
        if v is not None and (isinstance(v, bool) or not isinstance(v, int)):
            raise Invalid(f"{name} must be an integer")
    if error is not None and (not isinstance(error, str) or len(error) > 300):
        raise Invalid("error must be a string of at most 300 characters")
    if checkout is not None and (state != "ended" or not isinstance(checkout, dict)
                                 or set(checkout) - {"clean", "detail", "path"}
                                 or not isinstance(checkout.get("clean"), bool)
                                 or not isinstance(checkout.get("detail", ""), str)
                                 or len(checkout.get("detail", "")) > 300
                                 or not isinstance(checkout.get("path", ""), str)
                                 or len(checkout.get("path", "")) > 4096):
        raise Invalid('checkout must be {"clean": bool, "detail": str, "path": str} on an ended report')
    now = board.now()
    with db.write_tx(board.conn) as c:
        r = _get(c, RUN_PREFIX + run_id)
        if not isinstance(r, dict) or r.get("node") != p.name:
            raise NotFound(f"run {run_id} is not assigned to this node")
        if scoped or run_attempts.supervised(r):
            new, refused = run_attempts.apply(r, state, now, attempt=attempt, disposition=disposition, reason=reason,
                                              exit_code=exit_code, error=error, checkout=checkout, go=go,
                                              released_by=released_by)
            if refused == run_attempts.MALFORMED:
                raise Invalid("the report's attempt-scoped fields are malformed")
            if refused is not None:
                raise Conflict(_REFUSED.get(refused, "the report does not fit this run's attempt"))
            if new is not r:
                _put(c, RUN_PREFIX + run_id, new, p.name, now)
            return _for_node(new)
        if r["state"] == "ended":
            return r                      # idempotent: a retried report changes nothing
        if state == "running" and r["state"] != "assigned":
            return r
        r |= {"state": state, "updated_at": now, "node_reported_at": now}
        if state == "running":
            r["pid"] = pid
        else:
            r |= {"exit_code": exit_code, "error": error}
            if checkout is not None:
                r["checkout"] = checkout
        _put(c, RUN_PREFIX + run_id, r, p.name, now)
    return r


def _for_node(r: dict) -> dict:
    """(The independent review of 46d9e19, nit 4) A run's record as its NODE is answered it: the committed disposition
    (`by: person` included), never who released it or why (`person_release` stays on the hub's record and in the
    human's views). A record without it (every record a production hub has) is returned as it is."""
    return {k: v for k, v in r.items() if k != "person_release"} if "person_release" in r else r


_REFUSED = {     # (C3-2c-b-3) why an attempt-scoped report is refused (409), fixed texts
    run_attempts.STALE: "the report names another attempt of this run",
    run_attempts.MISSING: "a supervised run's report must name its attempt",
    run_attempts.NOT_SUPERVISED: "this run has no attempt",
    run_attempts.INVALID: "this run's attempt record is unusable"}


def _put_also(c, also: tuple[str, Any] | None, now: float) -> None:
    """(C3-2c-b-3) The dispatcher's own record, written in the caller's transaction (both ownership records
    together)."""
    if also is not None:
        _put(c, also[0], also[1], "dispatcher", now)


def _stop_fields(c, also: tuple[str, dict] | None, attempt: Any, now: float) -> None:
    """(Sol's review of 1bfbb6d, finding 1) The dispatcher's stop fields (`also`: its record's key, the fields),
    merged into its record AS IT IS NOW, read in this transaction: only while that record still captures this very
    attempt and is still active. A record settled meanwhile (its release taken, its requests decided) is never
    overwritten by a snapshot read before."""
    if also is None:
        return
    from .dispatch import ACTIVE
    cur = _get(c, also[0])
    if (isinstance(cur, dict) and run_attempts.supervised(cur) and cur.get("attempt") == attempt
            and cur.get("status") in ACTIVE):
        _put(c, also[0], cur | also[1], "dispatcher", now)


def request_stop(board: Board, run_id: str, how: str, attempt: Any = None,
                 also: tuple[str, dict] | None = None) -> None:
    """Ask the node to stop a run. One it has not started yet ends here and now: the node will refuse it.

    (C3-2c-b-3) A supervised run's stop is an INTENT kept on its record (`run_attempts.stop`), never an end, even
    while it is `assigned` (it may have passed GO with its `running` report lost): the node sees it in the listing
    and in the answer to its `running` report, and the run ends on its release alone. The stop is BOUND to the
    attempt the dispatcher captured (`attempt`), checked both ways in this transaction: a stop naming an attempt
    changes no unmarked run, and a marked run takes no stop that names none or another. `also`: the dispatcher's
    record's key and its stop fields (its stop mode), merged in the SAME transaction into that record as it is then
    (`_stop_fields`), so the node never sees a stop whose mode is not durable."""
    now = board.now()
    with db.write_tx(board.conn) as c:
        r = _get(c, RUN_PREFIX + run_id)
        if not isinstance(r, dict):
            return
        if run_attempts.supervised(r) or attempt is not None:
            if not run_attempts.supervised(r) or attempt is None or attempt != r.get("attempt"):
                return      # (a mismatch either way: nothing changes)
            new, _ = run_attempts.stop(r, how, now)     # (its attempt is this row's: checked just above)
            if new is not None:
                _put(c, RUN_PREFIX + run_id, new, "dispatcher", now)
            _stop_fields(c, also, attempt, now)
            return
        if r.get("state") == "ended":
            return
        if r.get("state") == "assigned":
            r |= {"state": "ended", "stop": how, "error": "stopped before start", "updated_at": now}
        elif r.get("stop") == "kill" or r.get("stop") == how:
            return      # already asked: a repeated request changes nothing (and never looks like node activity)
        else:
            r |= {"stop": how, "updated_at": now}
        _put(c, RUN_PREFIX + run_id, r, "dispatcher", now)


def lost(board: Board, r: dict) -> bool:
    """The run's node has been silent long enough that the run counts as ended. Only times the node itself caused
    count (its last hello, its last report on this run) and the assignment's creation, never a hub-side update such as
    a stop request."""
    info = _get(board.conn, NODE_PREFIX + r["node"])
    seen = float(info.get("last_seen") or 0) if isinstance(info, dict) else 0.0
    mark = max(seen, float(r.get("node_reported_at") or 0), float(r.get("created_at") or 0))
    return board.now() - mark > NODE_LOST_SECONDS


def end_lost(board: Board, run_id: str) -> None:
    now = board.now()
    with db.write_tx(board.conn) as c:
        r = _get(c, RUN_PREFIX + run_id)
        # (C3-2c-b-3) never a supervised run's: silence proves neither its exit nor its release
        if isinstance(r, dict) and r.get("state") != "ended" and run_attempts.lost_ends(r):
            _put(c, RUN_PREFIX + run_id, r | {"state": "ended", "error": "node_lost", "updated_at": now},
                 "dispatcher", now)


def released_code(r: Any, attempt: Any) -> int | None:
    """(C3-2c-b-3) A supervised run's settlement evidence, for the dispatcher that captured `attempt`: its exit code
    (-1 when its node observed none) once THAT attempt is released, else None. A missing record, another attempt, an
    unusable record, a stop, a hold or the node's silence are no release, and none is evidence."""
    if (not run_attempts.identity_ok(r) or r.get("attempt") != attempt  # (Sol 1bfbb6d 3: never an unmarked row's)
            or not run_attempts.may_settle(r)):
        return None
    code = r["disposition"].get("exit_code")
    return code if type(code) is int else -1


# ---------------------------------------------------------------- (C3-2c-c part 1) a person's release on the hub

_PERSON_REFUSED = {
    run_attempts.NOT_SUPERVISED: "this is an ordinary run: it has no attempt to release (its node, or its node's "
                                 "silence, ends it as on main)",
    run_attempts.INVALID: "this run's attempt record is unusable (its identity, or ended without its release): "
                          "nothing is released",
    run_attempts.STALE: "this run's attempt is not the one named: nothing is released",
    run_attempts.BY_NODE: "its node has already released this attempt: the run settles from that, nothing more to do"}


def _contact(r: dict, info: Any) -> float | None:
    """The hub's last word from the run's node: its last hello, or its last report on this run, whichever is later."""
    seen = info.get("last_seen") if isinstance(info, dict) else None
    times = [float(v) for v in (seen, r.get("node_reported_at"))
             if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return max(times) if times else None


def _seen_code(run_id: str, r: Any, info: Any, d: Any) -> str:
    """What the person's view showed, as a short code: a later commit is refused unless the same facts still hold (the
    attempt, its state, stop and disposition, the record's last change, the node's last report and hello; and (Sol's
    review of 630d2fc, finding 4) the dispatch record's attempt, status, requests and stop mode, which decide how the
    run is settled and whether its requests are retried)."""
    import hashlib
    r = r if isinstance(r, dict) else {}
    d = d if isinstance(d, dict) else {}
    facts = [run_id, r.get("attempt"), r.get("node"), r.get("state"), r.get("stop"), r.get("disposition"),
             r.get("updated_at"), r.get("node_reported_at"), info.get("last_seen") if isinstance(info, dict) else None,
             [d.get(k) for k in ("supervised", "attempt", "status", "request_ids", "stop_mode")],
             _held_by_node(info, run_id)]
    return hashlib.sha256(json.dumps(facts, sort_keys=True, default=repr).encode()).hexdigest()[:16]


def _held_by_node(info: Any, run_id: str) -> list[str]:
    """(The independent review of 46d9e19, nit 3b) The launches the node's latest hello lists as held for THIS run
    (`held_runs`, kept by `hello` only when well-formed): its node said it is alive and holds the run. Bound in the code
    by itself (and by the hello's `last_seen`, which every hello renews)."""
    held = info.get("held_runs") if isinstance(info, dict) else None
    return sorted({h["launch"] for h in held if isinstance(h, dict) and h.get("run") == run_id
                   and isinstance(h.get("launch"), str)}) if isinstance(held, list) else []


_NO_DISPATCH = ("its dispatch record is missing, not this attempt's, or no longer active: no dispatcher would settle "
                "this release; nothing is released")


def _dispatch_owns(d: Any, attempt: Any) -> bool:
    """(Sol's review of f347dfc, finding 2) The dispatch record a NEW release needs: a supervised one of this very
    attempt, still active, so the dispatcher settles the run from the release and the audit is merged into it."""
    from .dispatch import ACTIVE
    return run_attempts.identity_ok(d) and d["attempt"] == attempt and d.get("status") in ACTIVE


def release_view(board: Board, p: Principal, run_id: str, attempt: Any) -> dict:
    """(C3-2c-c part 1) What `board dispatch release-attempt` shows a person before a release, and why it would be
    refused (`refused`, else None); `seen` is the code a release must give back. Only the human (`_require_human`:
    the token's identity is the human's; an agent's, a hosted session's (an agent's) or a node's is refused)."""
    board._require_human(p, "release a supervised run's attempt")
    r = run(board, run_id)
    info = _get(board.conn, NODE_PREFIX + str(r.get("node"))) if r is not None else None
    from .dispatch import Dispatcher
    d = _get(board.conn, Dispatcher.RUN_PREFIX + run_id)
    now = board.now()
    if r is None:
        why = "no such run on the hub"
    else:
        new, refusal = run_attempts.person_release(r, attempt, now, {})
        why = _PERSON_REFUSED.get(refusal, "nothing is released") if refusal is not None else None
        if why is None and new is not r and not _dispatch_owns(d, attempt):
            why = _NO_DISPATCH
    disp = (r or {}).get("disposition") if isinstance((r or {}).get("disposition"), dict) else None
    contact = _contact(r, info) if r is not None else None
    return {"run_id": run_id, "attempt": attempt, "node": (r or {}).get("node"), "state": (r or {}).get("state"),
            "stop": (r or {}).get("stop"), "disposition": disp,
            "hold_reason": disp.get("reason") if disp and disp.get("state") == run_attempts.HELD else None,
            "node_last_contact": contact, "node_silent_seconds": None if contact is None else now - contact,
            "contact_recent": contact is not None and now - contact <= NODE_LOST_SECONDS,
            "held_by_node": _held_by_node(info, run_id),
            "dispatch_status": d.get("status") if isinstance(d, dict) else None,
            "request_ids": d.get("request_ids") if isinstance(d, dict) else None,
            "released_by_person": r.get("person_release") if why is None and run_attempts.by_person(r) else None,
            "stop_mode": d.get("stop_mode") if isinstance(d, dict) else None,
            "refused": why, "seen": _seen_code(run_id, r, info, d)}


def release_attempt(board: Board, p: Principal, run_id: str, attempt: Any, *, seen: Any, reason: Any,
                    old_node_fenced: bool = False, workload_safe: bool = False,
                    despite_recent_contact: bool = False) -> dict:
    """(C3-2c-c part 1) A PERSON's release of a supervised run's attempt whose node is gone for good: the hub's record
    of that exact attempt ended RELEASED `by: person` (`run_attempts.person_release`, `apply`'s own release), with who,
    when and why kept on it (`person_release`) and merged into the dispatch record while it is active for this attempt.
    The dispatcher then settles the run ONCE, from that, as after its node's release: no second settlement path.

    Only the human (`_require_human`). The person's two statements are required (`old_node_fenced`: the node can never
    fetch or resume this attempt; `workload_safe` (Sol's review of 630d2fc, finding 3): its workload and checkout are
    SAFE to release, no process of it still runs or writes there, and its requests may be settled and retried
    elsewhere), and a reason text. All checked INSIDE the write transaction: identity first (no such run 404; an
    ordinary run, an unusable record, another attempt, an attempt its node released: 409); a duplicate of a person's
    release of it is answered with the committed record (`outcome` already_released), nothing written; `seen` must be
    the code of what the person was shown, as it still is (else 409: the attempt changed, was released, its node
    reported or said hello, or its dispatch record changed since, all read in this transaction); and while the hub
    heard from its node within NODE_LOST_SECONDS it is refused unless `despite_recent_contact`. The fence is the
    person's word: the hub cannot check it. Nothing here is logged (the reason text is stored, never written to a log)."""
    board._require_human(p, "release a supervised run's attempt")
    if old_node_fenced is not True or workload_safe is not True:
        raise Invalid("a release needs both statements: the old node is fenced, and its workload and checkout are safe "
                      "to release")
    if not _text(reason, run_attempts.REASON_LIMIT) or not reason.strip():     # (nit 3a: not only whitespace)
        raise Invalid(f"give the reason as text of at most {run_attempts.REASON_LIMIT} characters")
    if not isinstance(seen, str) or not seen:
        raise Invalid("give the code the view showed (--seen)")
    now = board.now()
    with db.write_tx(board.conn) as c:
        r = _get(c, RUN_PREFIX + run_id)
        if not isinstance(r, dict):
            raise NotFound(f"run {run_id} is not on the hub")
        info = _get(c, NODE_PREFIX + str(r.get("node")))
        from .dispatch import Dispatcher
        d = _get(c, Dispatcher.RUN_PREFIX + run_id)     # (finding 4: in this transaction too)
        contact = _contact(r, info)
        held = _held_by_node(info, run_id)
        audit = {"by": p.name, "at": now, "reason": reason, "node_last_contact": contact,
                 "despite_recent_contact": despite_recent_contact is True, "held_by_node": bool(held)}
        new, refused = run_attempts.person_release(r, attempt, now, audit)
        if refused is not None:
            raise Conflict(_PERSON_REFUSED.get(refused, "nothing is released"))
        if new is r:
            return {"outcome": "already_released", "record": r}
        if not _dispatch_owns(d, attempt):
            raise Conflict(_NO_DISPATCH)
        if seen != _seen_code(run_id, r, info, d):
            raise Conflict("what you were shown has changed since (the attempt, its state, its node's word, or its "
                           "dispatch record): nothing is released; look again")
        if contact is not None and now - contact <= NODE_LOST_SECONDS and despite_recent_contact is not True:
            raise Conflict(f"the hub heard from its node {int(now - contact)} s ago: nothing is released (pass the "
                           "recent-contact statement only if you have fenced it all the same)")
        if held and despite_recent_contact is not True:
            # (The independent review of 46d9e19, nit 3b) its node said it is alive and holds this run, however long ago
            raise Conflict("its node's latest hello says it holds this run: nothing is released (pass the "
                           "recent-contact statement only if you have fenced it all the same)")
        _put(c, RUN_PREFIX + run_id, new, p.name, now)
        _stop_fields(c, (Dispatcher.RUN_PREFIX + run_id, {"released_by_person": new["person_release"]}), attempt, now)
    return {"outcome": "released", "record": new}


class RemoteChild:
    """A run on a node, with the shape of dispatch.Child: poll() is None while it runs, else its exit code (-1 when
    the node reported none, or went silent); terminate() and kill() ask the node to stop it.

    (C3-2c-b-3) A supervised run's child is bound to the attempt the dispatcher captured at publication (`attempt`):
    it ends only on that attempt's release (`released_code`), and its stops name that attempt."""

    def __init__(self, board: Board, run_id: str, attempt: str | None = None):
        self.board, self.run_id, self.pid, self.attempt = board, run_id, None, attempt

    def poll(self) -> int | None:
        r = run(self.board, self.run_id)
        if self.attempt is not None or run_attempts.supervised(r):
            return released_code(r, self.attempt)
        if r is None:
            return -1
        if r.get("state") != "ended" and lost(self.board, r):
            end_lost(self.board, self.run_id)
            r = run(self.board, self.run_id) or {}   # the node may have reported its real exit just before
        if r.get("state") != "ended":
            return None
        code = r.get("exit_code")
        return code if isinstance(code, int) and not isinstance(code, bool) else -1

    def terminate(self) -> None:
        request_stop(self.board, self.run_id, "terminate", attempt=self.attempt)

    def kill(self) -> None:
        request_stop(self.board, self.run_id, "kill", attempt=self.attempt)


def probe(board: Board, run_id: str, attempt: Any = None) -> str:
    """check_orphans' probe for a node run: 'dead' once ended (or its node is lost), else 'unknown' (counted, never
    signalled by a later dispatcher; the node enforces its own timeout). (C3-2c-b-3) For a supervised run (its
    dispatch record's captured `attempt`): 'dead' only once that attempt is released."""
    r = run(board, run_id)
    if attempt is not None or run_attempts.supervised(r):
        return "dead" if released_code(r, attempt) is not None else "unknown"
    if r is None or r.get("state") == "ended":
        return "dead"
    if lost(board, r):
        end_lost(board, run_id)
        return "dead"
    return "unknown"
