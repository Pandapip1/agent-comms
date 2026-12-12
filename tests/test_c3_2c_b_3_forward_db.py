"""Ownership C3-2c-b-3, FORWARD: a database made by main's code (3d2d732), opened by this PR's hub, and both
mixed-version pairings, byte for byte with the seams unset. The fixture (tests/fixtures/c3_2c_b_3_forward/) was made by
main's code running the shared scenario (tests/c3_2c_b_3_forward.py), which recorded main's node's requests and main's
hub's answers and stored records (golden.json); DESIGN_NOTES "Ownership C3-2c-b-3", the forward database, says the
exact commit and command. Nothing here needs git at run time."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import c3_2c_b_3_forward as fw
import conftest
import test_dispatch
import test_nodes
from agent_comms import dispatch, node_runs, nodes, supervisor_state
from agent_comms.api import create_app
from agent_comms.config import Settings, create_agent
from agent_comms.core import Board
from agent_comms.dispatch import DispatchConfig, Dispatcher
from agent_comms.node import Node

FIXTURE = Path(__file__).with_name("fixtures") / "c3_2c_b_3_forward"
GOLDEN = json.loads((FIXTURE / "golden.json").read_text())


def code(seamed_node: bool = False) -> SimpleNamespace:
    node = Node if not seamed_node else (lambda *a, **kw: Node(*a, supervised_runs=node_runs.RunSupervision(), **kw))
    return SimpleNamespace(make_env=conftest.make_env, Env=conftest.Env, FakeClock=conftest.FakeClock,
                           DispatchConfig=DispatchConfig, Dispatcher=Dispatcher, FakeSpawner=test_dispatch.FakeSpawner,
                           FakeProcs=test_dispatch.FakeProcs, Recorder=test_dispatch.Recorder,
                           new_dispatcher=test_dispatch.new_dispatcher, allow=test_dispatch.allow,
                           human_post=test_dispatch.human_post, create_agent=create_agent, create_app=create_app,
                           TestClient=TestClient, Node=node, fake_os=test_nodes.fake_os, Settings=Settings, Board=Board,
                           nodes=nodes)


@pytest.fixture
def hubenv(tmp_path, monkeypatch):
    monkeypatch.setattr(dispatch.shutil, "which", lambda executable, **kw: "/fake/" + executable)
    monkeypatch.setattr(dispatch, "git_run_directory_blocker", lambda cwd, env: None)
    monkeypatch.delenv(supervisor_state.ENV, raising=False)
    for d in ("build", "ex"):
        (tmp_path / d).mkdir()
    return tmp_path


def rows(db) -> dict:
    conn = sqlite3.connect(str(db))
    try:
        return {k: fw.normal(json.loads(v)) for k, v in conn.execute(
            "SELECT key, value FROM board_state WHERE key LIKE 'node.run.%' OR key LIKE 'dispatch.run.%' "
            "OR key LIKE 'node.info.%' ORDER BY key")}
    finally:
        conn.close()


def test_c3_2c_b_3_the_fixture_is_mains():
    assert GOLDEN["made_by"] == "3d2d732da64226366cc771d0f1d7b15aa3892559"
    assert rows(FIXTURE / "main.sqlite3"), "a database main's code wrote, with an ordinary run in it"


def test_c3_2c_b_3_this_hub_opens_mains_database_and_answers_mains_node_as_main_did(hubenv):
    """FORWARD, and the pairing THIS hub with MAIN's node: this PR's hub opens a copy of the database main's hub wrote
    (an ordinary run reported running), and main's node's recorded requests are replayed to it: its orphan taken over,
    the run's end reported, settled, a second run assigned, listed and stopped before its start, settled again. Every
    answer and every stored record (runs, dispatch records, the node's record) is main's, byte for byte."""
    got = fw.exercise(code(), hubenv / "ex", FIXTURE / "main.sqlite3", GOLDEN["build"])
    assert got["answers"] == GOLDEN["exercise"]["answers"]
    assert got["rows"] == GOLDEN["exercise"]["rows"]
    assert got["requests"] == GOLDEN["exercise"]["requests"]


@pytest.mark.parametrize("seamed", [False, True], ids=["node-seam-unset", "node-seam-set"])
def test_c3_2c_b_3_this_node_speaks_to_a_hub_as_mains_node_did(hubenv, seamed):
    """The pairing MAIN's hub with THIS node: this PR's node, its seam unset (and set: an ordinary assignment is
    still main's), sends main's requests and stores main's records with one addition: the node advertises and
    the hub records its output mapping. Every other key, including for ordinary assignment reports, stays exact."""
    got = fw.build(code(seamed), hubenv / "build", hubenv / "this.db")
    paths = {"dirs": {fw.PROJECT: "<build>/laptop-checkout"}, "roots": {}}
    assert got["node_sent"] == [
        [method, path, body | {"output_paths": paths} if path == "/api/nodes/hello" else body]
        for method, path, body in GOLDEN["build"]["node_sent"]]
    assert got["meta"] == GOLDEN["build"]["meta"]
    expected = rows(FIXTURE / "main.sqlite3")
    expected["node.info.laptop"]["output_paths"] = paths
    assert rows(hubenv / "this.db") == expected
