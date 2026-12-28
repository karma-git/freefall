"""The local control channel needs the brain's per-launch token, on every platform.

Offline: the real serve() on loopback with a temporary control path, and a
stand-in app session that records the calls it gets. No app, model, capture
or input.
"""

import asyncio
import json
import os
import stat
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

import freefall.server as server
from freefall import mcp
from freefall.config import Config

from ws_test_server import socket_dir

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="unix control socket")


class RecordingSession:
    """An app session: answers every control call and keeps a list of them."""

    def __init__(self):
        self.calls = []

    async def call(self, **req):
        self.calls.append(req)
        return {"ok": req.get("op")}

    async def close(self):
        pass


@asynccontextmanager
async def brain(monkeypatch, directory):
    """serve() on loopback with its control channel in `directory`; yields
    (hub, control path, the recording app session)."""
    name = "control.json" if sys.platform == "win32" else "control.sock"
    path = Path(directory) / name
    monkeypatch.setattr(server, "socket_path", lambda port: path)
    monkeypatch.setattr(server, "take_owner_token", lambda: None)
    hubs = []

    class RecordingHub(server.Hub):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            hubs.append(self)

    monkeypatch.setattr(server, "Hub", RecordingHub)
    ready = asyncio.Event()
    task = asyncio.create_task(
        server.serve("127.0.0.1", 0, Config(provider="fake", decider="fake"), on_listening=ready.set)
    )
    try:
        async with asyncio.timeout(5):
            await ready.wait()
        session = RecordingSession()
        hubs[0].sessions.add(session)
        yield hubs[0], path, session
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def ask(path: Path, request: dict) -> dict:
    """One raw control request, as any local process could send it."""
    if sys.platform == "win32":
        port = json.loads(path.read_text(encoding="utf-8"))["port"]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
    else:
        reader, writer = await asyncio.open_unix_connection(str(path))
    try:
        writer.write(json.dumps(request).encode() + b"\n")
        await writer.drain()
        async with asyncio.timeout(5):
            return json.loads(await reader.readline())
    finally:
        writer.close()


def file_token(path: Path) -> str:
    if sys.platform == "win32":
        return json.loads(path.read_text(encoding="utf-8"))["token"]
    return server.read_control_token(path)


@pytest.mark.parametrize("op", ["observe", "act", "run_task", "set_mode", "tasks"])
def test_a_request_without_the_token_is_refused_and_never_reaches_the_app(monkeypatch, op):
    async def run():
        with socket_dir() as tmp:
            async with brain(monkeypatch, tmp) as (_hub, path, session):
                assert await ask(path, {"op": op}) == {"error": "unauthorized"}
                assert session.calls == []

    asyncio.run(run())


@pytest.mark.parametrize("wrong", ["", "x", "0" * 64, None, 7, ["t"], {"t": 1}, "é" * 64])
def test_a_wrong_token_is_refused(monkeypatch, wrong):
    async def run():
        with socket_dir() as tmp:
            async with brain(monkeypatch, tmp) as (hub, path, session):
                assert hub.control_token != wrong
                assert await ask(path, {"op": "observe", "token": wrong}) == {"error": "unauthorized"}
                assert session.calls == []

    asyncio.run(run())


def test_the_token_from_the_file_is_let_in_and_not_passed_to_the_app(monkeypatch):
    async def run():
        with socket_dir() as tmp:
            async with brain(monkeypatch, tmp) as (hub, path, session):
                token = file_token(path)
                assert token == hub.control_token and len(token) == 64
                assert await ask(path, {"op": "tasks", "token": token}) == {"value": {"ok": "tasks"}}
                assert session.calls == [{"op": "tasks"}]

    asyncio.run(run())


def test_each_launch_has_its_own_token(monkeypatch):
    async def run():
        tokens = []
        with socket_dir() as tmp:
            for _ in range(2):
                async with brain(monkeypatch, tmp) as (_hub, path, _session):
                    tokens.append(file_token(path))
            # The previous launch's token no longer opens anything.
            async with brain(monkeypatch, tmp) as (_hub, path, session):
                assert await ask(path, {"op": "tasks", "token": tokens[0]}) == {"error": "unauthorized"}
                assert session.calls == []
        assert len(set(tokens)) == 2

    asyncio.run(run())


@posix_only
def test_the_socket_and_the_token_file_are_user_only(monkeypatch):
    async def run():
        with socket_dir() as tmp:
            os.chmod(tmp, 0o755)  # the files themselves must be 0600, whatever the folder
            old = os.umask(0o022)
            try:
                async with brain(monkeypatch, tmp) as (_hub, path, _session):
                    sock_mode = os.stat(path).st_mode
                    token_mode = os.stat(server.control_token_path(path)).st_mode
            finally:
                os.umask(old)
        assert stat.S_ISSOCK(sock_mode) and stat.S_IMODE(sock_mode) == 0o600
        assert stat.S_IMODE(token_mode) == 0o600

    asyncio.run(run())


@posix_only
def test_the_token_file_is_removed_when_the_brain_stops(monkeypatch):
    async def run():
        with socket_dir() as tmp:
            async with brain(monkeypatch, tmp) as (_hub, path, _session):
                token_path = server.control_token_path(path)
                assert token_path.exists()
            assert not token_path.exists()

    asyncio.run(run())


@posix_only
def test_a_stale_token_file_is_replaced_at_launch(monkeypatch):
    async def run():
        with socket_dir() as tmp:
            stale = Path(tmp) / "control.token"
            stale.write_text("s" * 64 + "\n", encoding="utf-8")
            os.chmod(stale, 0o644)
            async with brain(monkeypatch, tmp) as (hub, path, _session):
                assert server.control_token_path(path) == stale
                assert server.read_control_token(path) == hub.control_token
                assert stat.S_IMODE(os.stat(stale).st_mode) == 0o600

    asyncio.run(run())


def test_the_mcp_bridge_connects_with_the_token(monkeypatch):
    async def run():
        with socket_dir() as tmp:
            async with brain(monkeypatch, tmp) as (_hub, path, session):
                monkeypatch.setattr(mcp, "socket_path", lambda port: path)
                bridge = mcp.Bridge()
                assert await bridge.call("tasks") == {"ok": "tasks"}
                assert await bridge.call("act", lines=["wait 1"]) == {"ok": "act"}
                assert session.calls == [{"op": "tasks"}, {"op": "act", "lines": ["wait 1"]}]
                assert bridge.local is None

    asyncio.run(run())


@posix_only
def test_the_mcp_bridge_without_a_token_file_never_talks_to_the_brain(monkeypatch):
    async def run():
        with socket_dir() as tmp:
            async with brain(monkeypatch, tmp) as (_hub, path, session):
                server.control_token_path(path).unlink()
                monkeypatch.setattr(mcp, "socket_path", lambda port: path)

                class LocalOnly:
                    def __init__(self, cfg):
                        pass

                    async def call(self, op, **args):
                        return "local"

                monkeypatch.setattr(mcp, "Session", LocalOnly)
                monkeypatch.setattr(mcp, "load_config", lambda: None)
                assert await mcp.Bridge().call("tasks") == "local"
                assert session.calls == []

    asyncio.run(run())


@pytest.mark.parametrize("text", ["", "short", "a" * 31, "a b" * 20, "é" * 40, "a" * 63 + "!"])
def test_a_malformed_token_file_reads_as_none(tmp_path, text):
    sock = tmp_path / "control.sock"
    server.control_token_path(sock).write_text(text, encoding="utf-8")
    assert server.read_control_token(sock) is None


def test_windows_port_refuses_no_token_and_a_wrong_one(tmp_path):
    """The loopback TCP channel (Windows) keeps refusing as before; it runs as
    plain asyncio TCP, so it is tested on every platform."""

    async def run():
        hub = server.Hub(Config(provider="fake", decider="fake"))
        session = RecordingSession()
        hub.sessions.add(session)
        path = tmp_path / "control-1.json"
        control = await server._start_windows_control(hub, path)
        async with control:
            endpoint = json.loads(path.read_text(encoding="utf-8"))
            assert set(endpoint) == {"port", "token"} and endpoint["token"] == hub.control_token
            if sys.platform != "win32":
                assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
            for request in ({"op": "observe"}, {"op": "observe", "token": "wrong"}):
                assert await ask_port(endpoint["port"], request) == {"error": "unauthorized"}
            good = {"op": "tasks", "token": endpoint["token"]}
            assert await ask_port(endpoint["port"], good) == {"value": {"ok": "tasks"}}
        assert session.calls == [{"op": "tasks"}]
        assert not path.exists()

    asyncio.run(run())


async def ask_port(port: int, request: dict) -> dict:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(json.dumps(request).encode() + b"\n")
        await writer.drain()
        async with asyncio.timeout(5):
            return json.loads(await reader.readline())
    finally:
        writer.close()


def test_hub_control_refuses_a_request_that_is_not_an_object():
    async def run():
        hub = server.Hub(Config(provider="fake", decider="fake"))
        hub.sessions.add(RecordingSession())
        reader = asyncio.StreamReader()
        reader.feed_data(json.dumps(["op", hub.control_token]).encode() + b"\n")
        reader.feed_eof()
        out = SimpleNamespace(data=b"")
        writer = SimpleNamespace(write=lambda b: setattr(out, "data", out.data + b), drain=_noop, close=lambda: None)
        await hub.control(reader, writer)
        return json.loads(out.data)

    assert asyncio.run(run()) == {"error": "unauthorized"}


async def _noop():
    pass
