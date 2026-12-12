"""Ownership C3-2c-c part 1's mutation rows (DESIGN_NOTES "Ownership C3-2c-c part 1"), in steering-mutation-check.py's
style: (file key, name, the exact text, what replaces it), one row per decision. The script loads them in its main().
Every row runs only its own pins (`ONLY`)."""

_RELEASE = ["tests/test_c3_2c_c_release.py", "tests/test_c3_2c_c_e2e.py"]
_DRAIN = ["tests/test_c3_2c_c_drain.py"]

FILES = {"HN11": "agent_comms/nodes.py", "RA11": "agent_comms/run_attempts.py", "CL11": "agent_comms/cli.py",
         "DR11": "agent_comms/drain.py", "DS11": "agent_comms/dispatch.py"}
ONLY = {"HN11": _RELEASE, "RA11": _RELEASE, "CL11": _RELEASE + _DRAIN, "DR11": _DRAIN, "DS11": _DRAIN}

# (C3-2c-c part 2) Part 0's hub steer refusal
FILES |= {"HS12": "agent_comms/hosted_steer.py"}
ONLY |= {"HS12": ["tests/test_c3_2c_c_2_part0.py"]}

# (C3-2c-c part 2) the key, the handshake, routing readiness, the publication gate, the typed refusal
_PART2 = ["tests/test_c3_2c_c_2.py"]
_P2_HUB = _PART2 + ["tests/test_c3_2c_b_3_hub.py", "tests/test_nodes.py"]
_P2_NODE = _PART2 + ["tests/test_c3_2c_b_2_node.py", "tests/test_c3_2c_b_3_e2e.py"]
_P2_DISPATCH = _PART2 + ["tests/test_c3_2c_b_3_hub.py", "tests/test_c3_2c_b_3_e2e.py",
                         "tests/test_c3_2c_d.py"]     # (C3-2c-d: the re-anchored rows' pins there too)
FILES |= {"HN12": "agent_comms/nodes.py", "N12": "agent_comms/node.py", "NR12": "agent_comms/node_runs.py",
          "DS12": "agent_comms/dispatch.py", "RA12": "agent_comms/run_attempts.py", "HA12": "agent_comms/api.py",
          "CL12": "agent_comms/cli.py"}
ONLY |= {"HN12": _P2_HUB, "N12": _P2_NODE, "NR12": _P2_NODE, "DS12": _P2_DISPATCH, "RA12": _PART2,
         "HA12": _PART2, "CL12": _PART2}
# (C3-2c-d) one routing decision per pending item per pass (key on); the revalidation at both writes
_D = ["tests/test_c3_2c_d.py", "tests/test_c3_2c_c_2.py"]
FILES |= {"DS13": "agent_comms/dispatch.py", "HN13": "agent_comms/nodes.py", "AC13": "agent_comms/access.py",
          "CL13": "agent_comms/cli.py"}
ONLY |= {"DS13": _D, "HN13": _D, "AC13": _D, "CL13": _D}
FILES |= {"SS12": "agent_comms/supervisor_state.py"}     # (Sol's review of 39ea92c)
ONLY |= {"SS12": _PART2 + ["tests/test_supervisor_layout.py"]}

ROWS = [
    # Part 1: a person's release of a supervised attempt whose node is gone
    ('HN11', 'C3-2c-c only the human may view an attempt for release',
     '    board._require_human(p, "release a supervised run\'s attempt")\n    r = run(board, run_id)',
     '    pass\n    r = run(board, run_id)'),
    ('HN11', 'C3-2c-c only the human may release an attempt',
     '    board._require_human(p, "release a supervised run\'s attempt")\n    if old_node_fenced',
     '    pass\n    if old_node_fenced'),
    ('HN11', 'C3-2c-c a release needs both statements',
     '    if old_node_fenced is not True or workload_safe is not True:', '    if False:'),     # (re-anchored: Sol 3)
    ('HN11', 'C3-2c-c a release needs a reason text',
     '    if not _text(reason, run_attempts.REASON_LIMIT) or not reason.strip():', '    if not reason:'),  # (re-anchored)
    ('HN11', 'Review 46d9e19 3a a reason of only whitespace is refused',
     '_text(reason, run_attempts.REASON_LIMIT) or not reason.strip():', '_text(reason, run_attempts.REASON_LIMIT):'),
    ('HN11', 'C3-2c-c a stale confirmation is refused',
     '        if seen != _seen_code(run_id, r, info, d):', '        if False:'),     # (re-anchored: Sol 630d2fc 4)
    ('HN11', "C3-2c-c the confirmation's facts include the node's hello",     # (re-anchored: Sol 630d2fc 4)
     'r.get("node_reported_at"), info.get("last_seen") if isinstance(info, dict) else None,',
     'r.get("node_reported_at"), None,'),
    ('HN11', 'C3-2c-c the confirmation is checked inside the write transaction',
     '    with db.write_tx(board.conn) as c:\n        r = _get(c, RUN_PREFIX + run_id)\n        if not isinstance(r, dict):\n'
     '            raise NotFound(f"run {run_id} is not on the hub")\n        info = _get(c, NODE_PREFIX + str(r.get("node")))',
     '    early = run(board, run_id)\n    early_info = _get(board.conn, NODE_PREFIX + str((early or {}).get("node")))\n'
     '    with db.write_tx(board.conn) as c:\n        r = early\n        if not isinstance(r, dict):\n'
     '            raise NotFound(f"run {run_id} is not on the hub")\n        info = early_info'),
    ('HN11', 'C3-2c-c recent contact is refused unless the person says so',
     '        if contact is not None and now - contact <= NODE_LOST_SECONDS and despite_recent_contact is not True:',
     '        if False:'),
    ('HN11', 'C3-2c-c the audit is merged into the active dispatch record',
     '        _stop_fields(c, (Dispatcher.RUN_PREFIX + run_id, {"released_by_person": new["person_release"]}), attempt, now)',
     '        pass'),
    ('HN11', "C3-2c-c after a person's release the run is no longer listed for its node",
     'if isinstance(r, dict) and r.get("node") == p.name and r.get("state") != "ended":\n            item = ',
     'if isinstance(r, dict) and r.get("node") == p.name and (r.get("state") != "ended" or run_attempts.by_person(r)):\n'
     '            item = '),
    ('RA11', "C3-2c-c a duplicate of a person's release is answered with the committed record",
     '        return r, (None if by_person(r) else BY_NODE)', '        return r, BY_NODE'),
    ('RA11', 'C3-2c-c an attempt its node released is refused',
     '        return r, (None if by_person(r) else BY_NODE)', '        return r, None'),
    ('RA11', "C3-2c-c a person's release names the record's own attempt",
     '    why = INVALID if not identity_ok(r) else STALE if attempt != r["attempt"] else None',
     '    why = INVALID if not identity_ok(r) else None'),
    ('RA11', "C3-2c-c a person's release refuses an ordinary run as one",
     '    if not supervised(r):\n        return r, NOT_SUPERVISED\n    # (identity before the duplicate',
     '    # (identity before the duplicate'),
    ('RA11', "C3-2c-c the node's last report is never the person's",
     '    out.pop("node_reported_at")\n    if "node_reported_at" in r:\n        out["node_reported_at"] = r["node_reported_at"]',
     '    pass'),
    ('RA11', "C3-2c-c who, when and why are kept on the attempt's record",
     '    out["person_release"] = dict(audit) | {"attempt": attempt}',
     '    out["person_release"] = {"attempt": attempt}'),
    ('RA11', "C3-2c-c a late report of the old node is answered with the person's committed release",
     '    if released(r):\n        return r, None          # (a duplicate terminal report',
     '    if released(r) and not by_person(r):\n        return r, None          # (a duplicate terminal report'),
    ('CL11', 'C3-2c-c the command releases nothing without everything given',     # (re-anchored: Sol 630d2fc 3)
     '("--i-confirm-its-workload-is-safe-to-release", a.workload_safe)) if not given]',
     '("--i-confirm-its-workload-is-safe-to-release", a.workload_safe)) if not given and False]'),
    # Sol's review of 630d2fc
    ('HN11', 'Sol 630d2fc 4 the confirmation binds the dispatch record',
     '             [d.get(k) for k in ("supervised", "attempt", "status", "request_ids", "stop_mode")],',     # (re-anchored)
     '             [],'),
    ('HN11', "Review 46d9e19 3b the code binds the node's held launches",
     '             _held_by_node(info, run_id)]', '             []]'),
    ('HN11', 'Review 46d9e19 3b a run its node holds needs the recent-contact statement',
     '        if held and despite_recent_contact is not True:', '        if False:'),
    ('HN11', 'Review 46d9e19 3b the stored release says its node held it',
     '"held_by_node": bool(held)}', '"held_by_node": False}'),
    ('HN11', "Review 46d9e19 3b the view names the node's held launches",
     '            "held_by_node": _held_by_node(info, run_id),', '            "held_by_node": [],'),
    ('CL11', 'Review 46d9e19 3b the command shows a held run on its own line',
     '"and holding it then"] if v["held_by_node"] else []),', '"and holding it then"] if False else []),'),
    ('HN11', "Review 46d9e19 4 a node is answered without the person's words",
     '            return _for_node(new)', '            return new'),
    ('DR11', 'Review 46d9e19 1 drain the root the pointer names is read too',
     '        roots.append(pointed)', '        pass'),
    ('DR11', 'Review 46d9e19 1 drain a missing pointed root is unknown',     # (re-anchored: C3-2c-c part 2, Part 0 c)
     '            unknown.append(f"the state root the pointer names, {pointed!r}, cannot be read (errno {e.errno})"\n'
     '                               + clears)',
     '            pass'),
    ('CL11', 'Review 46d9e19 7a a drain check that cannot run exits 3',
     '    except Exception as e:\n        # (The independent review of 46d9e19, nit 7a)',
     '    except ZeroDivisionError as e:\n        # (The independent review of 46d9e19, nit 7a)'),
    ('HN11', 'Sol 630d2fc 4 the dispatch record is read inside the write transaction',
     '    now = board.now()\n    with db.write_tx(board.conn) as c:\n        r = _get(c, RUN_PREFIX + run_id)\n'
     '        if not isinstance(r, dict):\n            raise NotFound(f"run {run_id} is not on the hub")\n'
     '        info = _get(c, NODE_PREFIX + str(r.get("node")))\n        from .dispatch import Dispatcher\n'
     '        d = _get(c, Dispatcher.RUN_PREFIX + run_id)',
     '    now = board.now()\n    from .dispatch import Dispatcher\n    early_d = _get(board.conn, Dispatcher.RUN_PREFIX + run_id)\n'
     '    with db.write_tx(board.conn) as c:\n        r = _get(c, RUN_PREFIX + run_id)\n'
     '        if not isinstance(r, dict):\n            raise NotFound(f"run {run_id} is not on the hub")\n'
     '        info = _get(c, NODE_PREFIX + str(r.get("node")))\n        d = early_d'),
    # Sol's review of f347dfc
    ('HN11', 'Sol f347dfc 2 a new release needs the active dispatch record of this attempt',
     '        if not _dispatch_owns(d, attempt):\n            raise Conflict(_NO_DISPATCH)',
     '        if False:\n            raise Conflict(_NO_DISPATCH)'),
    ('HN11', 'Sol f347dfc 2 the view says when no dispatcher would settle the release',
     '        if why is None and new is not r and not _dispatch_owns(d, attempt):', '        if False:'),
    ('HN11', "Sol f347dfc 2 the dispatch record is this attempt's",
     '    return run_attempts.identity_ok(d) and d["attempt"] == attempt and d.get("status") in ACTIVE',
     '    return run_attempts.identity_ok(d) and d.get("status") in ACTIVE'),
    ('HN11', 'Sol f347dfc 2 the dispatch record is still active',
     '    return run_attempts.identity_ok(d) and d["attempt"] == attempt and d.get("status") in ACTIVE',
     '    return run_attempts.identity_ok(d) and d["attempt"] == attempt'),
    ('HN11', 'Sol f347dfc 2 the dispatch record carries the mark',
     '    return run_attempts.identity_ok(d) and d["attempt"] == attempt and d.get("status") in ACTIVE',
     '    return isinstance(d, dict) and d.get("attempt") == attempt and d.get("status") in ACTIVE'),
    ('DR11', 'Sol f347dfc 1 drain an unmarked record is taken as ordinary only in its shape',
     '        if not run_attempts.supervised(rec) and not _ordinary(rec, rid, key.startswith(NODE_RUN)):',
     '        if False:'),
    ('DR11', "Sol f347dfc 1 drain an unmarked record carrying a supervised run's field is not ordinary",
     '    if rec.get("run_id") != rid or any(k in rec for k in _OWNED):', '    if rec.get("run_id") != rid:'),
    ('DR11', 'Sol f347dfc 1 drain an ordinary record has its own run id',
     '    if rec.get("run_id") != rid or any(k in rec for k in _OWNED):', '    if any(k in rec for k in _OWNED):'),
    ('DR11', 'Sol f347dfc 1 drain an ordinary hub record has its node and a state',
     '        return isinstance(rec.get("node"), str) and rec.get("state") in ("assigned", "running", "ended")',
     '        return True'),
    ('DR11', 'Sol f347dfc 1 drain an ordinary dispatch record has a status',     # (re-anchored: Sol 07e569d)
     '    return rec.get("status") in ORDINARY_STATUSES', '    return True'),
    ('DR11', "Sol 07e569d drain an ordinary dispatch record's status is one the dispatcher writes",
     '    return rec.get("status") in ORDINARY_STATUSES', '    return isinstance(rec.get("status"), str)'),
    ('DS11', "Sol 630d2fc 1 _finish marks a supervised run's requests settled",
     '        if run_attempts.supervised(rec):\n            self._requests_settled(run.run_id)',
     '        if False:\n            self._requests_settled(run.run_id)'),
    ('DS11', "Sol 630d2fc 1 the reconciliation marks a supervised run's requests settled",
     '                self._requests_settled(record["run_id"])    # (C3-2c-c part 1: the recovery marks it too)',
     '                pass'),
    ('CL11', "C3-2c-c the dispatch list shows a person's release",
     '    err += (f"\\n    released by a person ({pr.get(\'by\')}, {_iso(pr.get(\'at\'))}): {pr.get(\'reason\')}" if pr else "")',
     '    err += ""'),
    # Part 2: the drain checks
    ('DR11', 'C3-2c-c drain an unreleased attempt answers no, as unreleased',
     '        if not run_attempts.may_settle(r):', '        if False:'),
    ('DR11', 'C3-2c-c drain a released attempt answers no until settled',      # (re-anchored: Sol 630d2fc 2)
     '    if status in active:\n        why = "not settled"', '    if False:\n        why = "not settled"'),
    ('DR11', 'C3-2c-c drain settled means its release taken',      # (re-anchored: Sol 630d2fc 2)
     '    elif d.get("released_attempt") != attempt:\n        why = "settled without its release taken"',
     '    elif False:\n        why = "settled without its release taken"'),
    ('DR11', 'C3-2c-c drain an unsettled supervised dispatch record answers no',      # (re-anchored: Sol 630d2fc 2)
     '        _settled(rid, d["attempt"], d, pending, unknown, ACTIVE, "")', '        pass'),
    ('DR11', 'Sol 630d2fc 1 drain settled needs every request settled',
     '    elif d.get("requests_settled") != attempt:', '    elif False:'),
    ('DR11', 'Sol 630d2fc 2 drain a status neither active nor settled is unknown',
     '    elif status not in SETTLED:', '    elif False:'),
    ('DR11', "Sol 630d2fc 2 drain the dispatch record is this very attempt's supervised one",
     '    if not run_attempts.identity_ok(d) or d["attempt"] != attempt:', '    if False:'),
    ('DR11', 'Sol 630d2fc 2 drain a released attempt with no dispatch record is unknown',
     '        unknown.append(f"run {rid}: no dispatch record for its released attempt")', '        pass'),
    ('DR11', 'Sol 630d2fc 2 drain a marked dispatch record beside an unmarked hub record is unknown',
     '        if not run_attempts.identity_ok(d) or rid in node_runs:', '        if not run_attempts.identity_ok(d):'),
    ('DR11', 'C3-2c-c drain a record that cannot be parsed answers unknown',
     '            unknown.append(f"record {key} cannot be parsed")', '            pass'),
    ('DR11', 'C3-2c-c drain a supervised record whose attempt cannot be told answers unknown',
     '            unknown.append(f"run {rid}: a supervised record whose attempt cannot be told")', '            pass'),
    ('DR11', 'C3-2c-c drain an unreadable database answers unknown',
     '        return _answer([], [f"the hub\'s database cannot be read ({type(e).__name__})"])',
     '        return _answer([], [])'),
    ('DR11', 'C3-2c-c drain unknown is never yes',
     '    drained = UNKNOWN if unknown else NO if pending else YES', '    drained = NO if pending else YES'),
    ('DR11', 'C3-2c-c drain the database is opened read-only',
     '.as_uri() + "?mode=ro"', '.as_uri() + "?mode=rwc"'),
    ('DR11', "C3-2c-c drain a run's launch record answers no",
     '            if r.version > shimjournal.RECORD_VERSION or r.run is not None or r.hub_attempt is not None:',
     '            if False:'),
    ('DR11', 'C3-2c-c drain a version-3 record answers no too',
     '            if r.version > shimjournal.RECORD_VERSION or r.run is not None or r.hub_attempt is not None:',
     '            if r.hub_attempt is not None:'),
    ('DR11', 'C3-2c-c drain an outbox entry in any phase answers no',
     '        for d in entries:\n            pending.append(', '        for d in []:\n            pending.append('),
    ('DR11', 'C3-2c-c drain a temporary outbox file answers no',
     '        for name in sorted(n for n in names if _TMP.fullmatch(n)):', '        for name in []:'),
    ('DR11', 'C3-2c-c drain an unreadable journal answers unknown',
     '            unknown.append(e.reason)', '            pass'),
    ('DR11', 'C3-2c-c drain an unreadable outbox answers unknown',
     '            unknown.append(f"the run outbox {outbox.directory!r} cannot be read (errno {e.errno})")',
     '            pass'),
    ('DR11', 'C3-2c-c drain an unreadable outbox entry answers unknown',
     '        unknown += [str(p) for p in problems]', '        pass'),
    ('DR11', 'C3-2c-c drain a state with no single location answers unknown',
     '    if state.refusal is not None:', '    if False:'),
    ('DR11', 'C3-2c-c drain the node is read where it reads its state',
     '    roots = [state.root, state.data_dir]', '    roots = [state.data_dir]'),     # (re-anchored: review 46d9e19)
    ('DR11', 'C3-2c-c drain a check never sweeps or promotes the outbox',
     '            entries, problems = outbox.load()', '            entries, problems = outbox.reconcile(journal)'),
    ('CL11', 'C3-2c-c drain exit 0 only for yes',
     '    if code:\n        raise SystemExit(code)', '    if False:\n        raise SystemExit(code)'),  # (re-anchored: Sol 388f31c)
    ('CL11', 'Sol 388f31c a drain check that cannot import, format or print its answer exits 3',
     '    except Exception as e:\n        why = f"the check could not run ({type(e).__name__})"',
     '    except ZeroDivisionError as e:\n        why = f"the check could not run ({type(e).__name__})"'),
    ('DR11', 'Sol 388f31c drain every stored pointer is validated, also for the resolved root',
     '    if pointed is not None:',
     '    if pointed is not None and not any(os.path.realpath(pointed) == os.path.realpath(r) for r in roots):'),
    ('DR11', 'Sol 403c370 drain a pointer name that is there but unread is no absence',
     '    if pointed is None and named:', '    if False:'),
    ('DR11', 'Sol 388f31c drain a pointer whose root is relative is malformed',
     '        if not os.path.isabs(pointed):', '        if not pointed:'),
    ('DR11', 'C3-2c-c drain unknown exits apart from no',
     'EXIT = {YES: 0, NO: 1, UNKNOWN: 3}', 'EXIT = {YES: 0, NO: 1, UNKNOWN: 1}'),
    # C3-2c-c part 2, Part 0 a: a steer refused before the process said what it can is no "cannot"
    ('HS12', 'C3-2c-c-2 P0a a steer refused before the process said is said as not yet said',
     '        return None, REFUSED["cli"] if r.get("modes") else REFUSED["cli_unsaid"]',
     '        return None, REFUSED["cli"]'),
    # C3-2c-c part 2, Part 2: the handshake and readiness (the hub)
    ('HN12', 'C3-2c-c-2 a hello keeps the capability with its own time',
     '        info["run_attempts"] = capability | {"at": now}', '        info["run_attempts"] = capability | {"at": 0}'),
    ('HN12', 'C3-2c-c-2 a ready capability carries no reason',
     '    if reason is not None and (ready or not isinstance(reason, str)',
     '    if reason is not None and (not isinstance(reason, str)'),
    ('HN12', "C3-2c-c-2 readiness needs this hub's protocol version",
     '    if cap.get("version") != RUN_ATTEMPTS_VERSION:', '    if False:'),
    ('HN12', 'C3-2c-c-2 readiness is not counted on past the liveness rule',
     ' or now - float(at) > NODE_STALE_SECONDS:', ':'),
    ('HN12', 'C3-2c-c-2 a node that says it is not ready is not ready',
     '    if cap.get("ready") is not True:', '    if False:'),
    ('HN12', 'C3-2c-c-2 with the key on only a ready node is a candidate',
     '        if ready and readiness(info, now) is not None:', '        if False:'),
    ('HN12', 'C3-2c-c-2 a marked assignment is published only while its node is ready, read in its transaction',
     # (re-anchored: Sol's review of fb13118, finding 5)
     '        if run_attempts.supervised(run) and (why := readiness(_get(c, NODE_PREFIX + node), board.now())) is not None:',
     '        if False and (why := None):'),
    ('HN12', 'C3-2c-c-2 a marked run is listed only to a fetch stating the protocol',
     '            if run_attempts.supervised(r) and not speaks:', '            if False:'),
    ('HN12', "C3-2c-c-2 the fetch must state exactly this hub's protocol",
     '    speaks = type(protocol) is int and protocol == RUN_ATTEMPTS_VERSION', '    speaks = protocol is not None'),
    ('HA12', 'C3-2c-c-2 the route passes the fetch protocol',
     'protocol=run_attempts, output_paths=output_paths)', 'output_paths=output_paths)'),
    ('HA12', 'C3-2c-c-2 the route passes the capability',
     'held_runs=body.held_runs, run_attempts=body.run_attempts,', 'held_runs=body.held_runs,'),
    # Part 1 and 2: the node
    ('N12', 'C3-2c-c-2 the node admits new attempts only with its key',
     '        self.run_admit = config.runs.supervisor is True', '        self.run_admit = True'),
    ('N12', 'C3-2c-c-2 a node owning run state builds its run supervision whatever its key',
     '        owns_runs = (any(getattr(r, "run", None) is not None for r in restored)\n'
     '                     or os.path.lexists(os.path.join(self.state.root, _run_outbox.OUTBOX_DIR)))',
     '        owns_runs = False'),
    ('N12', 'C3-2c-c-2 a node with run supervision states the protocol on its fetches',
     # (re-anchored: Sol's review of fb13118, finding 3)
     '        if self.run_sup is None and not self.hub_marked:\n            self.hub_speaks = False\n'
     '            return self._call("GET", "/api/nodes/assignments", params={"output_paths": 1})',
     '        if True:\n            self.hub_speaks = False\n            return self._call("GET", "/api/nodes/assignments", params={"output_paths": 1})'),
    ('N12', 'C3-2c-c-2 the capability is said only with the key on',
     '        if self.run_admit and self.run_sup is not None and not self._run_attempts_refused:',
     '        if self.run_sup is not None and not self._run_attempts_refused:'),
    ('N12', "C3-2c-c-2 an older hub's 422 drops the capability first",
     '            optional.insert(0, "run_attempts")', '            optional.append("run_attempts")'),
    ('N12', 'C3-2c-c-2 a capability the hub refused is not sent again',
     '                self._run_attempts_refused = True', '                pass'),
    ('N12', 'C3-2c-c-2 a marked assignment the node does not admit is refused before any launch',
     '        if refusal is not None:\n            # (C3-2c-c part 2) `_start` stays mark-driven',
     '        if False:\n            # (C3-2c-c part 2) `_start` stays mark-driven'),
    ('NR12', 'C3-2c-c-2 not ready while supervision does not work',
     '    if node.run_sup.refusal is not None:\n        why = NOT_READY_SUPERVISION',
     '    if False:\n        why = NOT_READY_SUPERVISION'),
    ('NR12', 'C3-2c-c-2 not ready while the journal was not restored whole',
     '    elif not node.journal_whole:\n        why = NOT_READY_JOURNAL', '    elif False:\n        why = NOT_READY_JOURNAL'),
    ('NR12', 'C3-2c-c-2 not ready while the outbox cannot be read',
     # (re-anchored: Sol's review of fb13118, finding 6)
     '        why = None if node.outbox_read and not node.outbox_problems else NOT_READY_OUTBOX', '        why = None'),
    ('NR12', 'C3-2c-c-2 the key off admits nothing new',
     '    if not node.run_admit:\n        return REFUSED_KEY_OFF', '    if False:\n        return REFUSED_KEY_OFF'),
    ('NR12', 'C3-2c-c-2 supervision not working admits nothing new',
     '    if node.run_sup.refusal is not None:\n        return REFUSED_SUPERVISION',
     '    if False:\n        return REFUSED_SUPERVISION'),
    ('NR12', 'C3-2c-c-2 a refusal carries its typed reason',
     '                 | ({"reason": reason} if reason is not None else {}))', '                 )'),
    ('NR12', 'C3-2c-c-2 the GO read states the protocol',
     '            got = node.fetch_assignments()', '            got = node._call("GET", "/api/nodes/assignments")'),
    # Part 3 and 4: the dispatcher, the hub's record of a refusal
    ('DS12', 'C3-2c-c-2 the dispatcher reads the key',
     '        self.supervised_runs = config.runs.supervisor is True', '        self.supervised_runs = False'),
    ('DS12', "C3-2c-c-2 the dispatcher's node choice asks readiness",
     '                              headless_browser=headless_browser, ready=self.supervised_runs)',
     '                              headless_browser=headless_browser)'),
    ('DS12', "C3-2c-c-2 the headless check's node choice asks readiness",
     '                                           room=False, ready=self.supervised_runs, **kw)',
     '                                           room=False, **kw)'),
    ('DS12', "C3-2c-c-2 the signed-in route's node choice asks readiness",
     '                              browser_origins=origins, room=room, ready=self.supervised_runs)',
     '                              browser_origins=origins, room=room)'),
    ('DS12', 'C3-2c-c-2 with no ready node the run waits',     # (re-anchored: C3-2c-d, the wait is the decision's)
     '            d.waits = self._ready_wait(agent, project, thread_id, item, snap)', '            d.waits = None'),
    ('DS12', 'C3-2c-c-2 a run for a node waits when no node it could go to is ready',
     '        if nodes.node_for(self.board, project, agent, rt, allowed, room=False, ready=True) is None:\n'
     '            return nodes.unready(self.board, project, agent, rt, allowed) or None',
     '        if False:\n            return nodes.unready(self.board, project, agent, rt, allowed) or None'),
    ('DS12', 'C3-2c-c-2 a node no longer ready at publication: nothing failed, the trigger waits',
     '            if isinstance(e, nodes.NotReady):', '            if False:'),
    ('DS12', 'C3-2c-c-2 an unpublished record settles nothing',
     # (re-anchored: the independent review of 312e9dc, blocker 1: no `request_ids` on it, for this build and older ones)
     '                record["unpublished_request_ids"] = record.pop("request_ids", [])',
     '                record["unpublished_request_ids"] = record.get("request_ids", [])'),
    ('DS12', "C3-2c-c-2 a typed refusal is kept on the dispatch record",
     '            rec |= refusal_fields(nodes.run(self.board, run.run_id))', '            pass'),
    ('DS12', "C3-2c-c-2 an orphan's typed refusal is kept on its record",
     '    ended |= refusal_fields(nodes._get(c, nodes.RUN_PREFIX + rid))', '    pass'),
    ('DS12', 'C3-2c-c-2 a typed refusal is a failed start: never requeued',
     '    return requeue.requeue_stop(rec) and not rec.get("refused_before_go")',
     '    return requeue.requeue_stop(rec)'),
    ('DS12', "C3-2c-c-2 the status says the node's readiness for a supervised run",
     '                    "node_readiness": nodes.readiness(', '                    "node_readiness": None and ('),
    ('RA12', 'C3-2c-c-2 a release keeps its typed refusal',
     '"reason": reason if go is False and reason in REFUSALS else None,', '"reason": None,'),
    ('RA12', 'C3-2c-c-2 a release keeps only a typed refusal',
     '"reason": reason if go is False and reason in REFUSALS else None,', '"reason": reason,'),
    ('CL12', "C3-2c-c-2 board dispatch list says each stating node's readiness",
     '                      + [f"node {n}: supervised runs {why}" for n, why in sorted(stated.items())]',
     '                      + []'),
    ('DS12', 'C3-2c-c-2 only a node stating the capability is listed with its readiness',
     '            if (why := nodes.readiness(i, now)) != nodes.NOT_ADVERTISED}',
     '            if (why := nodes.readiness(i, now)) or True}'),
    ('CL12', 'C3-2c-c-2 board dispatch list says what waits for a ready node',
     '                         if waiting else [])', '                         if False else [])'),
    ('DR11', 'C3-2c-c-2 drain an unpublished ordinary record is ordinary',
     '"routed",\n                                                                     "unpublished")', '"routed")'),
    # Sol's review of fb13118
    ('HN12', 'Sol fb13118 2 the hub affirms the protocol to a stating fetch',
     '    return {"node": p.name, "runs": out} | ({"run_attempts": RUN_ATTEMPTS_VERSION} if speaks else {})',
     '    return {"node": p.name, "runs": out}'),
    ('N12', 'Sol fb13118 2 no marked run starts on a listing without the hub\'s word',
     '        if r.get("supervised") is not None and not self.hub_speaks:', '        if False:'),
    ('N12', "Sol fb13118 2 the hub's word is its affirmation, not any answer",     # (re-anchored: Sol dcfe0d0 4)
     '        v = got.get("run_attempts") if isinstance(got, dict) else None',
     '        v = node_runs.RUN_ATTEMPTS_VERSION'),
    ('NR12', "Sol fb13118 2 GO needs the hub's affirmation of the protocol",
     '        if not node.affirms(got):', '        if False:'),
    ('HN12', 'Sol fb13118 3 the hello answer says marked runs wait for the node',
     '            | ({"marked_runs": True} if marked else {}))', '            )'),
    ('N12', "Sol fb13118 3 the node takes its hub's word that marked runs wait for it",
     'self.hub_marked = isinstance(out, dict) and out.get("marked_runs") is True', 'self.hub_marked = False'),
    ('N12', 'Sol fb13118 3 a node told of marked runs states the protocol',
     '        if self.run_sup is None and not self.hub_marked:', '        if self.run_sup is None:'),
    # (the structure ruling, N: the three fb13118 3 rows on `owns_no_run_state` removed with it; these replace them)
    ('N12', 'N a marked assignment on a node with no run supervision is held, not refused',
     '                # (the structure ruling, N) no run supervision here: no refusal, no start\n'
     '                self._say_no_run_supervision(rid)',
     '                # (the structure ruling, N) no run supervision here: no refusal, no start\n'
     '                node_runs.refuse_before_go(self, rid, hub_attempt, node_runs.REFUSED_KEY_OFF)'),
    ('N12', 'N a stop of it on a node with no run supervision is held, not released',
     '                                # (the structure ruling, N) no run supervision here: no "stopped before start"\n'
     '                                self._say_no_run_supervision(rid)',
     '                                # (the structure ruling, N) no run supervision here: no "stopped before start"\n'
     '                                node_runs.no_go(self, rid, node_runs.hub_attempt_of(r), "stopped before start")'),
    # Sol's review of 39ea92c
    ('SS12', 'Sol 39ea92c a release left in the data directory refuses a move',
     '        elif external and _left_releases(data):', '        elif False:'),
    ('SS12', "Sol 39ea92c a release left at the pointer's root refuses a move",
     '            elif _left_releases(last):', '            elif False:'),
    ('SS12', 'Sol 39ea92c the run outbox is looked for under its own name',
     'OUTBOX_DIR = "run-outbox"', 'OUTBOX_DIR = "run-outbox-elsewhere"'),
    ('SS12', 'Sol e245485 a move away from a last-used root that cannot be read is refused',
     # (re-anchored: Sol 9861f0a, the check moved before the move's own, so the same path is judged too)
     '        if refusal is None and last and not _listable(last):', '        if False:'),
    ('SS12', 'Sol 9861f0a a refused start makes no directory',     # (re-anchored: Sol 874c511 3; Sol c6eea71 1)
     'create=state.refusal is None and not state.recorded, expect', 'create=not state.recorded, expect'),
    # Sol's review of 874c511
    ('SS12', 'Sol 874c511 1 a pointer is never opened through a link',
     'os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC', 'os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC'),
    ('SS12', 'Sol 874c511 1 a pointer is never waited on',
     'os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC', 'os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC'),
    ('SS12', 'Sol 874c511 1 a relative root is an unreadable pointer',
     # (re-anchored: Sol c4a2f05 5)
     '    return root if isinstance(root, str) and os.path.isabs(root) and "\\x00" not in root else ""',
     '    return root if isinstance(root, str) and "\\x00" not in root else ""'),
    ('SS12', 'Sol 874c511 2 the run outbox entry itself is looked at first',
     '        if not stat.S_ISDIR(os.lstat(path).st_mode):\n            return True', '        if False:\n            return True'),
    ('SS12', 'Sol 874c511 3 a recorded root is locked without being made',     # (re-anchored: Sol c6eea71 1)
     'create=state.refusal is None and not state.recorded, expect', 'create=state.refusal is None, expect'),
    ('SS12', "Sol 874c511 3 the pointer's own root is recorded",
     '    recorded = refusal is None and bool(last) and (last == root or _same_dir(last, root))',
     '    recorded = False'),
    ('N12', 'Sol 874c511 4 no run supervision on a root the node does not own',
     '            or not self.state.root_owned else node_runs.resolve(', '            or False else node_runs.resolve('),
    # Sol's review of c4a2f05
    ('NR12', 'Sol c4a2f05 4 an unreadable entry naming no attempt closes absence decisions',
     ' and node.journal_whole and not node.outbox_unattributed', ' and node.journal_whole'),
    ('NR12', 'Sol c4a2f05 4 the read notes an unreadable entry naming no attempt',
     '    node.outbox_unattributed = any(getattr(p, "attempt", None) is None for p in problems)',
     '    node.outbox_unattributed = False'),
    ('SS12', 'Sol c4a2f05 5 a pointer root with a NUL is malformed',
     'and os.path.isabs(root) and "\\x00" not in root else ""', 'and os.path.isabs(root) else ""'),
    ('SS12', 'Sol c4a2f05 a write-and-search-only directory is locked as before',
     '        except PermissionError:\n            dfd = None', '        except PermissionError:\n            raise'),
    # Sol's review of c6eea71
    ('SS12', 'Sol c6eea71 1 the directory locked is the one resolve looked at',
     '            if expect is not None and (st.st_dev, st.st_ino) != expect:', '            if False:'),
    ('SS12', 'Sol c6eea71 1 take expects the identity resolve saw',     # (re-anchored: the structure ruling, N)
     'not state.recorded, expect=state.root_identity)', 'not state.recorded, expect=None)'),
    # ("Sol c6eea71 1 the locked directory is the node's baseline": removed with the node's baseline, ruling N)
    ('SS12', 'Sol c6eea71 3 the opened pointer must be a regular file',
     '            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):\n                return ""',
     '            if False:\n                return ""'),
    # Sol's review of dcfe0d0
    ('N12', 'Sol dcfe0d0 2 no release of a marked run on a listing whose hub did not affirm the protocol',
     "                            elif not self.hub_speaks:\n                                # (Sol's review of dcfe0d0",
     "                            elif False:\n                                # (Sol's review of dcfe0d0"),
    ('N12', 'Sol dcfe0d0 4 the version is an exact integer',
     '        return type(v) is int and v == node_runs.RUN_ATTEMPTS_VERSION',
     '        return v == node_runs.RUN_ATTEMPTS_VERSION'),
    ('HN12', "Sol fb13118 4 the wait's diagnostic keeps a node gone silent",
     'browser_origins=browser_origins, now=now, live_only=False)', 'browser_origins=browser_origins, now=now)'),
    ('HN12', 'Sol fb13118 5 readiness is judged at a time read inside the publication transaction',
     'readiness(_get(c, NODE_PREFIX + node), board.now())', 'readiness(_get(c, NODE_PREFIX + node), now)'),
    ('NR12', 'Sol fb13118 6 an unreadable outbox entry makes the node not ready',
     'why = None if node.outbox_read and not node.outbox_problems else NOT_READY_OUTBOX',
     'why = None if node.outbox_read else NOT_READY_OUTBOX'),
    ('NR12', "Sol fb13118 6 the read counts its unreadable entries",
     '    node.outbox_problems = len(problems)', '    node.outbox_problems = 0'),
    # C3-2c-c part 2, Part 0 c: a stale pointer says what clears it
    ('DR11', 'C3-2c-c-2 P0c drain a pointed root that cannot be read says what clears it',
     'cannot be read (errno {e.errno})"\n                               + clears)',
     'cannot be read (errno {e.errno})")'),
    ('DR11', 'C3-2c-c-2 P0c drain a pointer that cannot be read says what clears it',
     'is unreadable, malformed or not absolute"\n                           + clears)',
     'is unreadable, malformed or not absolute")'),
    # The Codex review bot's finding on 312e9dc: "no ready node" never read as "no node"
    # (re-anchored in C3-2c-d: `_node_wait`'s three rechecks are gone; each decision is now the pass's one decision,
    # and these rows sit at the boundary that now makes it)
    ('DS12', 'Bot 312e9dc the reservation never takes no ready node for a local run',
     '            if decision is not None and (why := self._route_check(decision)) is not None:',
     '            if False:'),
    ('DS12', 'Bot 312e9dc a failed preflight is no failure while the node is not ready',
     '            if decision.base is not None:\n                return None   # the node checks',
     '            if self._remote_node(agent, project, cwd) is not None:\n                return None   # the node checks'),
    ('DS12', 'Bot 312e9dc routing by access never reroutes while the node is not ready',
     '            if self._signed_in_route(agent, project, origins, room=False) is not None or nodes.unready(',
     '            if self._signed_in_route(agent, project, origins, room=False) is not None or False and nodes.unready('),
    ('DS12', 'Bot 312e9dc the recheck is the key on only',
     "            if self.supervised_runs and not inbox and not item.get('managed'):\n"
     "                # (C3-2c-c part 2) the key on: a run for a node waits",
     "            if not inbox and not item.get('managed'):\n"
     "                # (C3-2c-c part 2) the key on: a run for a node waits"),
    # C3-2c-d: one routing decision per pass, and the revalidation at the handoff's and the publication's writes
    ('DS13', 'C3-2c-d the reservation and the launch take the decision\'s route',
     '        if decision is not None:\n            item["route"] = route = decision.route()',
     '        if False:\n            item["route"] = route = decision.route()'),
    ('DS13', 'C3-2c-d the route check asks what the route needs',
     'self.config.nodes, **d.needs())', 'self.config.nodes)'),
    ('DS13', 'C3-2c-d a route gone or full defers, not a readiness wait',     # (re-anchored: Sol fc91a63 2 and 5)
     '                if why in (nodes.ROUTE_GONE, nodes.NODE_FULL, REQUIREMENTS_CHANGED, BROWSER_DENIED):',
     '                if False:'),
    ('DS13', 'C3-2c-d a refused reservation is said from that pass',
     '                if res["reason"] in (NODE_NOT_READY, ROUTE_CHANGED):', '                if False:'),
    ('DS13', 'C3-2c-d a handoff only for an agent genuinely without a route',
     '            if d.signed_in and d.post_id and d.where_any is None:', '            if d.signed_in and d.post_id:'),
    ('DS13', 'C3-2c-d the browser blocker takes the decision\'s browser node',
     "        on_node = (decision.on_node if decision is not None\n"
     "                   else self._node_headless(agent, self.board._thread_row(post['thread_id'])['project']))",
     "        on_node = (decision.on_node if False\n"
     "                   else self._node_headless(agent, self.board._thread_row(post['thread_id'])['project']))"),
    ('DS13', 'C3-2c-d the browser blocker takes the decision\'s signed-in routes',     # (re-anchored: dedented)
     "                    if (decision.origin_routes.get(req['origin']) if decision is not None else\n"
     "                            self._signed_in_route(agent, project, [req['origin']], room=False)) is not None:",
     "                    if (decision.origin_routes.get(req['origin']) if False else\n"
     "                            self._signed_in_route(agent, project, [req['origin']], room=False)) is not None:"),
    ('DS13', 'C3-2c-d the publication checks the decision\'s route',
     '**({} if decision is None else {"check": lambda: self._route_check(decision)})', '**({})'),
    ('DS13', 'C3-2c-d the key-on handoff is revalidated in its transaction',     # (re-anchored: structure P)
     'revalidate=self._handoff_check(item, agent, project, origins, row, to_agent, route, now, decision),',
     'revalidate=None,'),
    ('DS13', 'C3-2c-d a handoff deferral is caught as one',     # (re-anchored: Sol e21d9c4 1)
     '\n        except access.HandoffDeferred as e:', '\n        except ZeroDivisionError as e:'),
    ('DS13', 'C3-2c-d a deferred handoff ends the item\'s pass',     # (re-anchored: Sol fc91a63 5)
     '            if routed == DEFERRED:\n                changed = True', '            if False:\n                changed = True'),
    ('DS13', "C3-2c-d the handoff's original request must be unchanged",
     "            if now_row is None or any(now_row[k] != row[k] for k in ('state', 'version', 'assigned_agent')):",
     '            if now_row is None:'),
    ('DS13', "C3-2c-d the handoff's original must still lack its route",
     '            if self._signed_in_route(agent, project, origins, room=False) is not None or nodes.unready(',
     '            if False or nodes.unready('),
    ('DS13', "C3-2c-d the handoff's successor route must still hold",     # (re-anchored: Sol e21d9c4 2)
     '            if self._signed_in_route(to_agent, project, origins) != route:', '            if False:'),
    ('DS13', 'C3-2c-d the preflight retry decides with the key on',
     'decision = self._decide(agent, rule["project"], post["thread_id"], item) if self.supervised_runs else None',
     'decision = None'),
    ('AC13', 'C3-2c-d the handoff revalidates first inside its transaction',
     '        if revalidate is not None and (why := revalidate()) is not None:', '        if False:'),
    ('HN13', 'C3-2c-d the publication asks the route check inside its transaction',
     '        if check is not None and run_attempts.supervised(run) and (why := check()) is not None:',
     '        if False:'),
    ('HN13', 'C3-2c-d a node no longer offering the route does not fit it',
     '    if info is None:\n        return ROUTE_GONE', '    if False:\n        return ROUTE_GONE'),
    ('HN13', 'C3-2c-d a node no longer ready does not fit the route',
     '    if ready and (why := readiness(info, now)) is not None:\n        return why',
     '    if False:\n        return why'),
    # Sol's review of fc91a63
    ('DS13', 'Sol fc91a63 1 the run directory of signed-in work is the decision\'s',
     '        if decision is not None:\n            if decision.signed_in and decision.where_any not in (None, "local"):\n'
     '                return project',
     '        if False:\n            if decision.signed_in and decision.where_any not in (None, "local"):\n'
     '                return project'),
    ('DS13', 'Sol fc91a63 2 the route check compares the request\'s current requirements',     # (re-anchored: P)
     '        if not d.matches(snap):\n            return REQUIREMENTS_CHANGED',
     '        if False:\n            return REQUIREMENTS_CHANGED'),
    ('DS13', 'Sol fc91a63 3 a refusal inside the handoff picks no other holder that pass',     # (re-anchored: e21d9c4 1)
     '            item["deferred"] = {"reason": HANDOFF_REFUSED, "node": None}\n            return DEFERRED',
     '            item["deferred"] = {"reason": HANDOFF_REFUSED, "node": None}\n            return False'),
    ('DS13', 'Sol fc91a63 3 a successor refused at selection is passed over',     # (re-anchored: Sol e21d9c4 1)
     '            if refused is not None:\n                continue', '            if False:\n                continue'),
    ('DS13', 'Sol fc91a63 4 one evaluation time for the decision',
     '        self.board.clock = lambda: at', '        self.board.clock = clock'),
    ('DS13', 'Sol fc91a63 5 a refused reservation keeps its typed deferral',
     '                    item["deferred"] = {"reason": why, "node": decision.node}', '                    pass'),
    ('DS13', 'Sol fc91a63 5 a publication deferral keeps its typed reason',
     '                        item["deferred"] = {"reason": e.why, "node": node}', '                        pass'),
    ('DS13', 'Sol fc91a63 5 a publication refused for readiness says its node\'s reason',
     '                    elif e.why is not None:', '                    elif False:'),
    ('DS13', 'Sol fc91a63 5 a deferred handoff keeps its typed reason',     # (re-anchored: Sol e21d9c4 1)
     '\n            item["deferred"] = {"reason": e.why, "node": None}', '\n            pass'),
    ('DS13', 'Sol fc91a63 5 a deferred handoff is saved in its pass',
     '                changed = True  # (its typed reason, `deferred`, kept from this pass on)', '                pass'),
    ('DS13', "Sol fc91a63 the handoff's origins must be unchanged",     # (re-anchored: structure P, the whole set)
     '            if not decision.matches(snap):\n                return REQUIREMENTS_CHANGED',
     '            if False:\n                return REQUIREMENTS_CHANGED'),
    ('DS13', "Sol fc91a63 the handoff's successor must still be approved",     # (re-anchored: Sol 3f319ae)
     '            if not self._dispatchable(self.board.active_dispatch_rules(self.human), to_agent, thread_id,\n'
     '                                      self.board.now()):    # (follow-up to #157: at the commit\'s own time)',
     '            if False:'),
    ('DS13', "Sol 3f319ae the handoff's approval is judged at the commit's own time",
     '                                      self.board.now()):    # (follow-up to #157: at the commit\'s own time)',
     '                                      now):    # (follow-up to #157: at the commit\'s own time)'),
    ('DS13', "Sol fc91a63 the headless blocker takes the decision's signed-in routes",
     "                if (decision.origin_routes.get(req['origin']) if decision is not None else\n"
     "                        self._signed_in_route(agent, project, [req['origin']], room=False)) is None:",
     "                if (decision.origin_routes.get(req['origin']) if False else\n"
     "                        self._signed_in_route(agent, project, [req['origin']], room=False)) is None:"),
    # Sol's review of e21d9c4
    ('DS13', 'Sol e21d9c4 1 the first eligible holder is the one selected',
     '            d.successor = (to_agent, route)\n            return d',
     '            d.successor = (to_agent, route)\n            continue'),
    ('DS13', 'Sol e21d9c4 2 a holder without room is not selected',
     '            if self._signed_in_route(to_agent, d.project, d.signed_in) != route:', '            if False:'),
    ('DS13', 'Sol e21d9c4 2 every eligible holder full is a wait',
     '        if full:\n            d.kind, d.wait = WAIT, SUCCESSOR_FULL', '        if False:\n            d.kind, d.wait = WAIT, SUCCESSOR_FULL'),
    ('DS13', "Sol e21d9c4 2 the handoff's transaction checks the successor's room",
     '            if self._signed_in_route(to_agent, project, origins) != route:',
     '            if self._signed_in_route(to_agent, project, origins, room=False) != route:'),
    ('DS13', "Sol e21d9c4 2 a handoff's wait is said",
     '                    if decision.wait in SAID_WAITS:', '                    if False:'),
    ('DS13', "Sol e21d9c4 3 the route check asks the request's browser policy",     # (re-anchored: structure P)
     '        if self._denied_in(snap):\n            return BROWSER_DENIED',
     '        if False:\n            return BROWSER_DENIED'),
    # The Codex review bot on #157: a blocker meeting a requirement the decision never saw defers
    # (re-anchored: the orchestrator's ruling on Sol's review of 8627491, the whole set validated once per blocker)
    ('DS13', 'Bot 157 the browser blocker defers an origin the decision never saw',
     "            if validated is None:\n                return REQUIREMENTS_CHANGED",
     "            if validated is None:\n"
     "                validated = self._execution_browser_requirements(agent, post['thread_id'], [post_id],\n"
     "                                                                 include_thread_fallback=False)"),
    ('DS13', 'Bot 157 the headless blocker defers an origin the decision never saw',
     "            if required is None:\n                return REQUIREMENTS_CHANGED",
     "            if required is None:\n"
     "                required = self._execution_browser_requirements(agent, thread_id, request_ids,\n"
     "                                                                include_thread_fallback=False)"),
    ('DS13', 'Sol 8627491 the whole requirement set is compared',     # (re-anchored: structure P, `Decision.matches`)
     '        if requirement_keys(snap.own) != self.requirements:\n            return False',
     '        if signed_in_of(snap) != list(self.signed_in):\n            return False'),
    # Sol's review of 09db6b6: the thread fallback and the headless origins it gives, in the one validated read
    ('DS13', 'Sol 09db6b6 the thread fallback is compared',     # (re-anchored: structure P, `Decision.matches`)
     '        if requirement_keys(snap.fallback) != self.fallback:\n            return False',
     '        if False:\n            return False'),
    ('DS13', "Sol 09db6b6 the headless origins under today's policy are compared",     # (re-anchored: structure P)
     '        if list(snap.headless) != list(self.headless):\n            return False',
     '        if False:\n            return False'),
    ('DS13', 'Sol 09db6b6 the one read takes the thread fallback',
     '            fallback = [] if own else self._execution_browser_requirements(agent, thread_id, request_ids)',
     '            fallback = []'),
    ('DS13', 'Sol 09db6b6 the decision carries the thread fallback',     # (re-anchored: structure P)
     '            d.requirements, d.fallback = requirement_keys(snap.own), requirement_keys(snap.fallback)',
     '            d.requirements, d.fallback = requirement_keys(snap.own), ()'),
    ('DS13', 'Sol 8627491 the decision carries the requirement set it was built for',     # (re-anchored: P)
     '            d.requirements, d.fallback = requirement_keys(snap.own), requirement_keys(snap.fallback)',
     '            d.requirements, d.fallback = list(snap.own), requirement_keys(snap.fallback)'),
    ('DS13', "Sol 8627491 the browser blocker's policy read is the validated origin's",
     "                        yield browser_readiness.origin_blocker(self.board, project_, r['origin']), r",
     "                        yield browser_readiness.request_blocker(self.board, r['post_id'], r['recipient']), r"),
    ('DS13', "Sol 8627491 the headless blocker's policy read is the validated origin's",
     "                       else browser_readiness.origin_blocker(self.board, self.board._thread_row(thread_id)['project'],\n"
     "                                                             req['origin']))",
     "                       else browser_readiness.request_blocker(self.board, req['post_id'], req['recipient']))"),
    ('DS13', "Sol 8627491 the headless command check uses the decision's headless origins",
     '        if on_node or not (decision.headless if decision is not None',
     '        if on_node or not (self._headless_origins(agent, thread_id, request_ids) if decision is not None'),
    ('DS13', "Bot 157 a blocker's drift defers the item in the pass",
     '            if decision is not None and error == REQUIREMENTS_CHANGED:', '            if False:'),
    ('DS13', "Bot 157 the launch's browser blocker drift is given back, never a failed start",
     '                if decision is not None and browser_blocker == REQUIREMENTS_CHANGED:\n'
     '                    # (The Codex review bot on #157)',
     '                if False:\n                    # (The Codex review bot on #157)'),
    ('DS13', "Bot 157 the launch's headless blocker drift is given back, never a failed start",
     '                if decision is not None and browser_blocker == REQUIREMENTS_CHANGED:\n'
     '                    raise nodes.RouteChanged(decision.node, REQUIREMENTS_CHANGED)   # (the same',
     '                if False:\n                    raise nodes.RouteChanged(decision.node, REQUIREMENTS_CHANGED)   # (the same'),
    ('DS13', "Bot 157 a launch-time deferral names the decision's node",
     '        node = decision.node if decision is not None else None   # (the bot on #157',
     '        node = None   # (the bot on #157'),
    ('DS13', 'Sol 3f319ae a local launch deferral says it waits on this machine',     # (item B of the follow-ups)
     '                if node is None:    # (follow-up to #157) a run for this machine',
     '                if False:    # (follow-up to #157) a run for this machine'),
    # Sol's review of 20980fe
    ('DS13', 'Sol 20980fe 1 a denied request has no successor',     # (re-anchored: structure P, the captured read)
     '        if self._denied_in(d.snapshot):\n            # (Sol\'s review of 20980fe, finding 1)',
     '        if False:\n            # (Sol\'s review of 20980fe, finding 1)'),
    ('DS13', "Sol 20980fe 1 the handoff's transaction asks the browser policy",     # (re-anchored: structure P)
     '            if self._denied_in(snap):\n                return BROWSER_DENIED',
     '            if False:\n                return BROWSER_DENIED'),
    ('DS13', 'Sol 20980fe 2 a successor whose signed-in browser is in use is not selected',
     '            if self._signed_in_busy(route):\n                full = True',
     '            if False:\n                full = True'),
    ('DS13', "Sol 20980fe 2 the handoff's transaction asks whether its signed-in browser is in use",
     '            if self._signed_in_busy(route):\n                return "successor_busy"',
     '            if False:\n                return "successor_busy"'),
    ('DS13', 'Sol e21d9c4 4 an unexpected error in the eligibility check is a wait',
     '                d.kind, d.wait = WAIT, HANDOFF_CHECK_FAILED\n                return d',
     '                continue'),
    ('AC13', 'Sol e21d9c4 4 the eligibility probe writes nothing',     # (re-anchored: structure P, the captured req)
     '        _eligible(board, human, None, post_id, recipient, to_agent, probe=True, requirement=requirement)',
     '        _eligible(board, human, board.human_session(human), post_id, recipient, to_agent,\n'
     '                  requirement=requirement)'),
    # Structure P (the orchestrator's ruling on Sol's review of 3554727): one snapshot, one comparison, guarded writes
    ('DS13', 'P the decision consumes its one snapshot for the wait',
     "        signed_in = signed_in_of(snap)",
     "        signed_in = self._signed_in_origins(agent, thread_id, [item['post_id']] if item.get('post_id') else [])"),
    ('DS13', "P the decision's origins come from its one snapshot",
     '                         signed_in=signed_in_of(snap), headless=list(snap.headless), snapshot=snap)',
     '                         signed_in=list(self._signed_in_origins(agent, thread_id, ids)),\n'
     '                         headless=list(snap.headless), snapshot=snap)'),
    ('DS13', "P _launch's own check is the one comparison",
     '        if (not decision.matches(launch_snap) if decision is not None else',
     '        if (False if decision is not None else'),
    ('DS13', "P _launch's remote branch uses its validated requirements",
     '                elif not signed_in and (launch_snap.own if launch_snap is not None else',
     '                elif not signed_in and (self._execution_browser_requirements(agent, thread_id, record["request_ids"],\n'
     '                                                                             include_thread_fallback=False)\n'
     '                                        if launch_snap is not None else'),
    ('DS13', 'P the terminal preflight failure is guarded',     # (re-anchored: Sol's review of 31b598b)
     '                if self._request_failure(item.get("post_id"), agent, "Preflight failed: " + error, guard=lambda: (\n'
     '                        decision.matches(self._requirement_snapshot(agent, thread_id, ids))), run={',
     '                if self._request_failure(item.get("post_id"), agent, "Preflight failed: " + error, guard=lambda: (\n'
     '                        True), run={'),
    ('DS13', 'P a guard is asked first inside the failure write',     # (re-anchored: Sol's review of 31b598b)
     '            if guard is not None and not guard():\n                return False\n'
     '            if run is not None:\n                self._put(c, self.RUN_PREFIX + run["run_id"], run)',
     '            if run is not None:\n                self._put(c, self.RUN_PREFIX + run["run_id"], run)'),
    ('DS13', 'P the retry requeue is guarded',     # (re-anchored: Sol's review of 31b598b)
     '                        "guard": lambda: (lambda snap: decision.matches(snap) and not self._denied_in(snap))(',
     '                        "guard": lambda: (lambda snap: True)('),
    ('DS13', 'P a guard is asked inside the requeue',
     '            if guard is not None and not guard():\n                return False\n            seen = c.execute(',
     '            seen = c.execute('),
    ('DS13', 'P the selection hands the captured requirement to the probe',
     '                                                 requirement=captured)',
     '                                                 )'),
    ('DS13', 'P the handoff carries the captured requirement',
     '                revalidate=self._handoff_check(item, agent, project, origins, row, to_agent, route, now, decision),\n'
     '                requirement=captured)',
     '                revalidate=self._handoff_check(item, agent, project, origins, row, to_agent, route, now, decision))'),
    ('DS13', 'P the busy-directory gate takes the decision\'s run directory',
     '            if self._dir_key(self._run_dir_for(agent, rule["project"], thread_id, item, inbox,\n'
     '                                               **_given(decision))) in self._busy_dirs(foreign):',
     '            if self._dir_key(self._run_dir_for(agent, rule["project"], thread_id, item, inbox,\n'
     '                                               )) in self._busy_dirs(foreign):'),
    ('DS13', "P the key-off headless origins read the project first",
     "        project = self.board._thread_row(thread_id)['project']     # (main's order: the project, then the requirements)\n"
     "        return self._headless_from(self._execution_browser_requirements(agent, thread_id, request_ids), project)",
     "        return self._headless_from(self._execution_browser_requirements(agent, thread_id, request_ids),\n"
     "                                   self.board._thread_row(thread_id)['project'])"),
    # Sol's review of 31b598b: the failure record and the block in one guarded transaction; denial at the requeue
    ('DS13', 'Sol 31b598b 1 the failure record follows the guard',
     '            if guard is not None and not guard():\n                return False\n'
     '            if run is not None:\n                self._put(c, self.RUN_PREFIX + run["run_id"], run)\n',
     '            if run is not None:\n                self._put(c, self.RUN_PREFIX + run["run_id"], run)\n'
     '            if guard is not None and not guard():\n                return False\n'
     '            if run is not None:\n'),
    ('DS13', "Sol 31b598b 1 the failure record is in the block's transaction",
     '            if run is not None:\n                self._put(c, self.RUN_PREFIX + run["run_id"], run)\n'
     '                if post_id is None:',
     '            if False:\n                self._put(c, self.RUN_PREFIX + run["run_id"], run)\n'
     '                if post_id is None:'),
    ('DS13', "Sol 31b598b 1 key off the failure keeps main's two writes",
     '                self._request_failure(item.get("post_id"), agent, "Preflight failed: " + error)\n',
     '                self._request_failure(item.get("post_id"), agent, "Preflight failed: " + error, guard=lambda: True)\n'),
    ('DS13', 'Sol 31b598b 2 the requeue checks denial against the same snapshot',
     'decision.matches(snap) and not self._denied_in(snap))(', 'decision.matches(snap))('),
    ('DS13', 'Sol 31b598b C the failed start is one guarded transaction',
     '            if decision is None:\n                self._record(record)\n                remove_browser_output(record)',
     '            if True:\n                self._record(record)\n                remove_browser_output(record)'),
    ('DS13', 'Sol 31b598b C a stale failed start is given back for a fresh decision',
     '                remove_browser_output(record)\n                item["requeue"] = True\n',
     '                remove_browser_output(record)\n'),
    ('DS13', 'Sol 31b598b C the given-back record names no request',
     '"unpublished_request_ids": record.pop("request_ids", []),',
     '"unpublished_request_ids": record.get("request_ids", []),'),
    # Sol's review of 18e5b89: a failed start's live cause (a browser denial) is rechecked at its settlement
    ('DS13', 'Sol 18e5b89 the settlement rechecks the denial it failed for',
     '                elif denied is not None and not browser_readiness.origin_blocker(self.board, snap.project, denied):',
     '                elif False:'),
    ('DS13', "Sol 18e5b89 the browser blocker's denial is typed",
     "                return reason if validated is None else Denied(reason, req['origin'])",
     '                return reason'),
    ('DS13', "Sol 18e5b89 the headless blocker's denial is typed",
     "                return blocker if decision is None else Denied(blocker, req['origin'])",
     '                return blocker'),
    ('DS13', 'Sol 18e5b89 the failed start carries its cause',
     '            denied = next((a.origin for a in e.args[:1] if isinstance(a, Denied)), None)',
     '            denied = None'),
    ('DS13', 'Sol 18e5b89 a cleared denial is said as one',
     '                item["deferred"] = {"reason": why[0], "node": node}',
     '                item["deferred"] = {"reason": REQUIREMENTS_CHANGED, "node": node}'),
    ('AC13', 'Sol e21d9c4 4 only a board refusal passes a holder over',
     '    except BoardError as e:', '    except Exception as e:'),
    ('DS13', 'Sol e21d9c4 5 the early requirements check keeps its typed deferral',
     '                item["deferred"] = {"reason": REQUIREMENTS_CHANGED, "node": reserved.get("node")}',
     '                pass'),
    ('CL13', 'Sol e21d9c4 5 board dispatch list shows deferrals only with the key on',
     'deferred = dispatch.deferred_runs(board, p) if config.runs.supervisor is True else []',
     'deferred = dispatch.deferred_runs(board, p)'),
    ('CL13', 'Sol fc91a63 5 board dispatch list says what was deferred',
     '                         if deferred else [])', '                         if False else [])'),
    ('HN13', 'C3-2c-d a full node does not fit the route',
     '    if room and _active_runs(board.conn, node) >= int(info.get("max_concurrent") or 1):\n        return NODE_FULL',
     '    if False:\n        return NODE_FULL'),
    # Follow-up to #157: a handoff successor whose node is not ready is a typed wait, `successor_unready`
    ('DS13', 'Follow-up 157 an eligible holder on an unready node is a wait',
     '        for to_agent, route in d.successors + [(name, None) for name in unready]:',
     '        for to_agent, route in d.successors:'),
    ('DS13', 'Follow-up 157 a ready holder is judged before an unready one',
     '        for to_agent, route in d.successors + [(name, None) for name in unready]:',
     '        for to_agent, route in [(name, None) for name in unready] + d.successors:'),
    ('DS13', 'Follow-up 157 a full ready holder waits for room before an unready one',
     '            if route is None and full:\n                break', '            if False:\n                break'),
    ('DS13', 'Follow-up 157 an unready successor wait is said',
     'SAID_WAITS = (SUCCESSOR_FULL, HANDOFF_CHECK_FAILED, SUCCESSOR_UNREADY, SUCCESSOR_SIGN_IN)',
     'SAID_WAITS = (SUCCESSOR_FULL, HANDOFF_CHECK_FAILED, SUCCESSOR_SIGN_IN)'),
    ('DS13', 'Follow-up 157 the unready successor wait names its node',
     '                        item["deferred"] = {"reason": decision.wait, "node": decision.node}',
     '                        item["deferred"] = {"reason": decision.wait, "node": None}'),
]
