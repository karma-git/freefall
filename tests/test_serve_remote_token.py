"""`serve --allow-remote` needs the token the MCP HTTP server uses.

Off loopback the brain listens only when FREEFALL_MCP_TOKEN holds a token
the MCP HTTP server would accept (32+ printable ASCII characters, no
spaces), and every WebSocket upgrade must send it as `Authorization: Bearer
<token>`; anything else gets 401 before a session starts. Loopback is
unchanged: no flag, no token. The real serve() runs here, on 0.0.0.0 with
an ephemeral port, and the client connects through 127.0.0.1.
"""

import asyncio
import socket
from pathlib import Path

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

import freefall.server as server
from freefall.config import Config

from test_server import send, until
from ws_test_server import socket_dir

TOKEN_ENV = "FREEFALL_MCP_TOKEN"
TOKEN = "t0k3n-" + "Qx9Lm4Tz7Wq2Zr8Vb5Nc1Kd6" + "Ae3Hf"  # 35 characters


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def brain(monkeypatch):
    """serve() with its control socket in a short temp dir, started by hand."""
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    monkeypatch.delenv(server.REMOTE_WS_ENV, raising=False)
    with socket_dir() as tmp:
        path = Path(tmp) / "control.sock"
        monkeypatch.setattr(server, "socket_path", lambda port: path)
        monkeypatch.setattr(server, "take_owner_token", lambda: None)
        yield


def cfg():
    return Config(provider="fake", decider="fake", stt="fake:search")


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.20"])
def test_allow_remote_without_a_token_does_not_listen(brain, monkeypatch, host):
    opened = []
    monkeypatch.setattr(server, "listen", lambda *a, **k: opened.append(a))
    with pytest.raises(ValueError, match=TOKEN_ENV):
        asyncio.run(server.serve(host, 0, cfg(), allow_remote=True))
    monkeypatch.setenv(server.REMOTE_WS_ENV, "1")
    with pytest.raises(ValueError, match=TOKEN_ENV):
        asyncio.run(server.serve(host, 0, cfg()))
    assert opened == []


@pytest.mark.parametrize(
    "bad",
    ["", "short", "x" * 31, "x" * 20 + " " + "y" * 20, "x" * 31 + "é", "x" * 31 + "\n"],
)
def test_a_token_mcp_http_would_refuse_is_refused_too(brain, monkeypatch, bad):
    monkeypatch.setenv(TOKEN_ENV, bad)
    with pytest.raises(ValueError, match=TOKEN_ENV):
        server.check_serve_host("0.0.0.0", 8765, allow_remote=True)


def remote_brain(port):
    """serve() on 0.0.0.0 with --allow-remote, and an event set once it listens."""
    ready = asyncio.Event()
    task = asyncio.ensure_future(server.serve("0.0.0.0", port, cfg(), on_listening=ready.set, allow_remote=True))
    return task, ready


async def stop(task):
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def test_a_remote_brain_answers_401_without_the_bearer_token(brain, monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    port = free_port()
    url = f"ws://127.0.0.1:{port}/v1/session"

    async def run():
        task, ready = remote_brain(port)
        try:
            await asyncio.wait_for(ready.wait(), 5)
            statuses = []
            for headers in (None, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}):
                with pytest.raises(InvalidStatus) as info:
                    async with connect(url, additional_headers=headers):
                        pass
                statuses.append(info.value.response.status_code)
            return statuses
        finally:
            await stop(task)

    assert asyncio.run(run()) == [401, 401, 401]


def test_a_remote_brain_lets_the_bearer_token_in(brain, monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    port = free_port()

    async def run():
        task, ready = remote_brain(port)
        try:
            await asyncio.wait_for(ready.wait(), 5)
            headers = {"Authorization": f"Bearer {TOKEN}"}
            async with connect(f"ws://127.0.0.1:{port}/v1/session", additional_headers=headers) as ws:
                await send(ws, "session.create", mode="dry-run", modes=["dry-run"])
                return await until(ws, "session.created")
        finally:
            await stop(task)

    assert asyncio.run(run()) is not None


def test_loopback_still_needs_no_token(brain):
    port = free_port()

    async def run():
        ready = asyncio.Event()
        task = asyncio.ensure_future(server.serve("127.0.0.1", port, cfg(), on_listening=ready.set))
        try:
            await asyncio.wait_for(ready.wait(), 5)
            async with connect(f"ws://127.0.0.1:{port}/v1/session") as ws:
                await send(ws, "session.create", mode="dry-run", modes=["dry-run"])
                return await until(ws, "session.created")
        finally:
            await stop(task)

    assert asyncio.run(run()) is not None
