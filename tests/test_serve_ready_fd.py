from __future__ import annotations

import asyncio
import builtins
import json
import os
import subprocess
import sys
from types import SimpleNamespace
from urllib.request import Request, urlopen

import pytest

from agent_comms import api


def test_serve_signals_a_ready_record_after_uvicorn_startup(monkeypatch):
    settings = SimpleNamespace(host="127.0.0.1", port=8787)
    calls = []

    class Server:
        def __init__(self, config):
            self.config = config
            self.started = False
            self.servers = []

        async def startup(self, sockets=None):
            calls.append("startup")
            self.started = True

        def run(self):
            asyncio.run(self.startup())
            calls.append("run")

    class Config:
        def __init__(self, app, host, port, log_level):
            self.app = app
            self.host = host
            self.port = port
            self.log_level = log_level

    monkeypatch.setattr(api.Settings, "load", lambda: settings)
    monkeypatch.setattr(api, "create_app", lambda settings: SimpleNamespace(state=SimpleNamespace()))
    monkeypatch.setitem(sys.modules, "uvicorn", SimpleNamespace(Server=Server, Config=Config))
    read_fd, write_fd = os.pipe()
    api.serve(ready_fd=write_fd)
    with os.fdopen(read_fd, "rb") as ready:
        assert ready.readline() == b'{"event":"ready","host":"127.0.0.1","port":8787}\n'
        assert ready.read() == b""
    assert calls == ["startup", "run"]


def test_serve_lifecycle_observes_bound_startup_then_closure(monkeypatch):
    settings = SimpleNamespace(host="127.0.0.1", port=8787)
    events = []

    class Lifecycle(api.ServeLifecycle):
        def ready(self, host, port):
            events.append(("ready", host, port))

        def closed(self):
            events.append(("closed",))

    class Server:
        def __init__(self, config):
            self.started, self.servers = False, []

        async def startup(self, sockets=None):
            events.append(("uvicorn-started",))
            self.started = True

        def run(self):
            asyncio.run(self.startup())

    monkeypatch.setattr(api.Settings, "load", lambda: settings)
    monkeypatch.setattr(api, "create_app", lambda settings: SimpleNamespace(state=SimpleNamespace()))
    monkeypatch.setitem(sys.modules, "uvicorn", SimpleNamespace(Server=Server, Config=lambda *args, **kw: None))
    api.serve(lifecycle=Lifecycle())
    assert events == [
        ("uvicorn-started",),
        ("ready", settings.host, settings.port),
        ("closed",),
    ]


def test_serve_closes_ready_fd_when_startup_fails(monkeypatch):
    settings = SimpleNamespace(host="127.0.0.1", port=8787)

    class Server:
        def __init__(self, config):
            self.started = False
            self.servers = []

        def run(self):
            raise RuntimeError("bind failed")

    monkeypatch.setattr(api.Settings, "load", lambda: settings)
    monkeypatch.setattr(api, "create_app", lambda settings: SimpleNamespace(state=SimpleNamespace()))
    monkeypatch.setitem(sys.modules, "uvicorn", SimpleNamespace(Server=Server, Config=lambda *args, **kw: None))
    read_fd, write_fd = os.pipe()
    try:
        with pytest.raises(RuntimeError, match="bind failed"):
            api.serve(ready_fd=write_fd)
        assert os.read(read_fd, 1) == b""
    finally:
        os.close(read_fd)


def test_serve_closes_ready_fd_when_settings_fail(monkeypatch):
    monkeypatch.setattr(api.Settings, "load", lambda: (_ for _ in ()).throw(RuntimeError("settings failed")))
    read_fd, write_fd = os.pipe()
    try:
        with pytest.raises(RuntimeError, match="settings failed"):
            api.serve(ready_fd=write_fd)
        assert os.read(read_fd, 1) == b""
    finally:
        os.close(read_fd)


def test_serve_closes_ready_fd_when_uvicorn_import_fails(monkeypatch):
    real_import = builtins.__import__
    monkeypatch.setattr(builtins, "__import__", lambda name, *args, **kw:
                        (_ for _ in ()).throw(ImportError("uvicorn unavailable")) if name == "uvicorn"
                        else real_import(name, *args, **kw))
    read_fd, write_fd = os.pipe()
    try:
        with pytest.raises(ImportError, match="uvicorn unavailable"):
            api.serve(ready_fd=write_fd)
        assert os.read(read_fd, 1) == b""
    finally:
        os.close(read_fd)


def test_serve_closes_ready_fd_when_arguments_conflict():
    read_fd, write_fd = os.pipe()
    try:
        with pytest.raises(ValueError, match="mutually exclusive"):
            api.serve(ready_fd=write_fd, lifecycle=api.ServeLifecycle())
        assert os.read(read_fd, 1) == b""
    finally:
        os.close(read_fd)


def test_serve_closes_ready_fd_when_host_is_invalid(monkeypatch):
    monkeypatch.setattr(api.Settings, "load", lambda: SimpleNamespace(host="127.0.0.1", port=8787))
    read_fd, write_fd = os.pipe()
    try:
        with pytest.raises(SystemExit, match="localhost"):
            api.serve(host="not-local", ready_fd=write_fd)
        assert os.read(read_fd, 1) == b""
    finally:
        os.close(read_fd)


def test_ready_fd_rejects_invalid_descriptor():
    with pytest.raises(ValueError, match="nonnegative"):
        api.ReadyFd(-1)


def test_ready_fd_rejects_and_closes_a_read_only_pipe():
    read_fd, write_fd = os.pipe()
    try:
        with pytest.raises(ValueError, match="writable"):
            api.ReadyFd(read_fd)
    finally:
        os.close(write_fd)


def test_ready_fd_closes_once(monkeypatch):
    closed = []

    class Stream:
        def writable(self):
            return True

        def write(self, data):
            return len(data)

        def flush(self):
            pass

        def close(self):
            closed.append(True)

    monkeypatch.setattr(api.os, "write", lambda fd, data: len(data))
    monkeypatch.setattr(api.os, "fdopen", lambda fd, mode, closefd: Stream())
    ready = api.ReadyFd(0)
    ready.ready("127.0.0.1", 8787)
    ready.close()
    assert closed == [True]


def test_serve_ready_fd_means_the_authenticated_api_is_live(tmp_path):
    home = tmp_path / "state"
    token_file = home / "human.token"
    env = dict(os.environ, AGENT_COMMS_HOME=str(home), AGENT_COMMS_TOKEN_FILE=str(token_file))
    command = [sys.executable, "-c", "from agent_comms.cli import main; main()"]
    subprocess.run([*command, "init"], env=env, check=True, capture_output=True, text=True)
    read_fd, write_fd = os.pipe()
    process = subprocess.Popen([*command, "serve", "--port", "0", "--ready-fd", str(write_fd)], env=env,
                               pass_fds=(write_fd,), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, close_fds=True)
    os.close(write_fd)
    try:
        with os.fdopen(read_fd, "rb") as ready:
            line = ready.readline()
            assert line, "board serve exited before its readiness record"
            event = json.loads(line)
            assert ready.read() == b""
        assert event["event"] == "ready"
        token = token_file.read_text().strip()
        request = Request(f"http://{event['host']}:{event['port']}/api/whoami",
                          headers={"Authorization": f"Bearer {token}"})
        with urlopen(request) as response:
            assert response.status == 200
            assert json.load(response)["is_human"] is True
    finally:
        process.terminate()
        process.wait()
