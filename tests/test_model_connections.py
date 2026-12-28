"""Model calls reuse one pooled connection per server, kept across the pause
between two requests, and a session opens it before the first call. No
network: mock transports only, and the session warm-up is recorded by
conftest's stand-in."""

import asyncio
import json

import httpx
import pytest

from freefall.config import Config
from freefall.decide.base import Question
from freefall.decide.jev import JevDecider
from freefall.providers import _http
from freefall.providers.base import Message
from freefall.providers.openai_responses import OpenAIResponses
from freefall.server.session import HEADER, Session

import conftest


def sse(*events):
    body = "".join(f"data: {json.dumps(e)}\n\n" for e in events)
    return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})


DONE = {"type": "response.completed", "response": {"usage": {"input_tokens": 3, "output_tokens": 1}}}


@pytest.fixture
def pool(monkeypatch):
    """The real _http.client pool, every client on a mock transport; returns
    the requests seen and the clients made."""
    seen, made = [], []
    real = httpx.AsyncClient

    def handler(request):
        seen.append(request)
        if request.url.path.endswith("/responses"):
            return sse({"type": "response.output_text.delta", "delta": "wait 1\n"}, DONE)
        if request.url.path.endswith("/systemone"):
            return httpx.Response(200, json={"answers": {"done": {"type": "noul", "noul": 0.9}}})
        return httpx.Response(404)

    def make(**kw):
        c = real(transport=httpx.MockTransport(handler), **kw)
        made.append((c, kw))
        return c

    monkeypatch.setattr(_http, "_clients", {})
    monkeypatch.setattr(_http.httpx, "AsyncClient", make)
    return seen, made


def test_openai_responses_reuses_one_pooled_client(pool):
    seen, made = pool
    p = OpenAIResponses(api_key="test")

    async def go():
        for _ in range(3):
            assert [t async for t in p.stream([Message("user", "hi")])] == ["wait 1\n"]

    asyncio.run(go())
    assert len(seen) == 3 and len(made) == 1  # one client (one connection pool) for three turns
    assert seen[0].headers["authorization"] == "Bearer test"
    assert made[0][1]["limits"].keepalive_expiry == _http.KEEPALIVE_S


def test_jev_reuses_one_pooled_client(pool):
    seen, made = pool
    d = JevDecider(api_key="test")
    q = [Question("done", "predicate", "Done?")]

    async def go():
        for _ in range(3):
            (a,) = await d.decide(q, text="the field reads Jev")
            assert a.probability == 0.9

    asyncio.run(go())
    assert len(seen) == 3 and len(made) == 1
    assert all(r.url.path == "/v1/systemone" for r in seen)


def _events(*events):
    return b"".join(f"data: {json.dumps(e)}\n\n".encode() for e in events)


STREAMS = {
    "/v1/chat/completions": _events({"choices": [{"delta": {"content": "wait 1\n"}}]}) + b"data: [DONE]\n\n",
    "/v1/messages": _events(
        {"type": "message_start", "message": {"usage": {"input_tokens": 3}}},
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "wait 1\n"}},
        {"type": "message_stop"},
    ),
    "/v1/responses": _events({"type": "response.output_text.delta", "delta": "wait 1\n"}, DONE),
}


async def _sse_server(accepted: list, hold: float = 0.05, closed: list | None = None):
    """HTTP/1.1 on loopback: each POST gets its stream in chunks, and the
    chunked body's end follows the last event `hold` seconds later (a moment,
    as over a network, or a server that keeps the body open). Counts the TCP
    connections it accepts, and in `closed` the ones the client closed."""

    async def handle(reader, writer):
        accepted.append(1)
        try:
            while head := await reader.readuntil(b"\r\n\r\n"):
                path = head.split(b" ", 2)[1].decode()
                size = int(
                    next(h.split(b":")[1] for h in head.split(b"\r\n") if h.lower().startswith(b"content-length"))
                )
                await reader.readexactly(size)
                writer.write(
                    b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n"
                )
                body = STREAMS[path]
                writer.write(f"{len(body):x}\r\n".encode() + body + b"\r\n")
                await writer.drain()
                if hold > 0.5:
                    # A held-open body: the client closing it ends this read with b"".
                    try:
                        if await asyncio.wait_for(reader.read(1), hold) == b"":
                            raise ConnectionError
                    except TimeoutError:
                        pass
                else:
                    await asyncio.sleep(hold)
                writer.write(b"0\r\n\r\n")
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            if closed is not None:
                closed.append(1)
        finally:
            writer.close()

    return await asyncio.start_server(handle, "127.0.0.1", 0)


def _providers(base):
    from freefall.providers.anthropic import AnthropicProvider
    from freefall.providers.openai_compatible import OpenAICompatibleProvider

    return (
        OpenAICompatibleProvider("m", "k", base),
        AnthropicProvider("m", "k", base),
        OpenAIResponses(api_key="k", base_url=base),
    )


async def _finished():
    """Wait for the background reads of finished replies (finish_later)."""
    while _http._finishing:
        await asyncio.gather(*_http._finishing, return_exceptions=True)


def test_a_streamed_reply_gives_its_connection_back_to_the_pool(monkeypatch):
    """Three planner turns on each streaming route: one TCP connection each,
    not one per turn (the body's end used to be left unread, so httpx closed
    the connection after every reply)."""
    monkeypatch.setattr(_http, "_clients", {})

    async def go():
        accepted: list = []
        server = await _sse_server(accepted)
        base = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
        out = {}
        try:
            for p in _providers(base):
                accepted.clear()
                for _ in range(3):
                    assert "".join([t async for t in p.stream([Message("user", "hi")])]) == "wait 1\n"
                    await _finished()  # in the loop, an action and a verify come between two turns
                out[type(p).__name__] = len(accepted)
                await _http.aclose_all()
        finally:
            server.close()
            await server.wait_closed()
        return out

    assert asyncio.run(go()) == {"OpenAICompatibleProvider": 1, "AnthropicProvider": 1, "OpenAIResponses": 1}


def test_a_body_held_open_after_the_last_event_delays_nothing_and_is_closed(monkeypatch):
    """A server that keeps the body open after its last event: the reply is
    complete at that event (message_stop, [DONE], response.completed), so the
    stream ends at once; the background read gives up after DRAIN_S and
    closes the connection."""
    monkeypatch.setattr(_http, "_clients", {})
    monkeypatch.setattr(_http, "DRAIN_S", 0.3)

    async def go():
        accepted, closed = [], []
        server = await _sse_server(accepted, hold=5.0, closed=closed)
        base = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
        out = {}
        try:
            for p in _providers(base):
                closed.clear()
                t0 = asyncio.get_running_loop().time()
                text = "".join([t async for t in p.stream([Message("user", "hi")])])
                took = asyncio.get_running_loop().time() - t0
                await _finished()
                await asyncio.sleep(0.1)  # the server sees the close
                out[type(p).__name__] = (text, took < 0.25, len(closed))
                await _http.aclose_all()
        finally:
            server.close()
            await server.wait_closed()
        return out

    want = ("wait 1\n", True, 1)
    assert asyncio.run(go()) == {"OpenAICompatibleProvider": want, "AnthropicProvider": want, "OpenAIResponses": want}


def test_cancelling_during_the_drain_closes_the_connection_at_once(monkeypatch):
    """The session ends (or the loop shuts down) while a finished reply's body
    is still being read: the read stops at once and the connection is closed,
    with no error and no wait for the server."""
    monkeypatch.setattr(_http, "_clients", {})

    async def go():
        accepted, closed = [], []
        server = await _sse_server(accepted, hold=5.0, closed=closed)
        base = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
        out = {}
        try:
            for p in _providers(base):
                closed.clear()
                assert "".join([t async for t in p.stream([Message("user", "hi")])]) == "wait 1\n"
                (task,) = _http._finishing
                await asyncio.sleep(0.05)  # inside the drain now
                t0 = asyncio.get_running_loop().time()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                took = asyncio.get_running_loop().time() - t0
                await asyncio.sleep(0.1)
                out[type(p).__name__] = (task.cancelled(), took < 0.2, len(closed), len(_http._finishing))
                await _http.aclose_all()
        finally:
            server.close()
            await server.wait_closed()
        return out

    want = (True, True, 1, 0)
    assert asyncio.run(go()) == {"OpenAICompatibleProvider": want, "AnthropicProvider": want, "OpenAIResponses": want}


def test_a_stopped_reply_is_closed_at_once_without_a_drain(monkeypatch):
    """Esc in the middle of a reply: the stream is closed where it stands,
    nothing is read on in the background."""
    monkeypatch.setattr(_http, "_clients", {})
    monkeypatch.setitem(
        STREAMS, "/v1/chat/completions", _events({"choices": [{"delta": {"content": "wait 1\n"}}]})
    )  # no [DONE] yet: the model is still writing

    async def go():
        accepted, closed = [], []
        server = await _sse_server(accepted, hold=5.0, closed=closed)
        base = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
        try:
            stream = _providers(base)[0].stream([Message("user", "hi")])
            assert await anext(stream) == "wait 1\n"
            await stream.aclose()  # what the loop does on a stop
            await asyncio.sleep(0.1)
            return len(closed), len(_http._finishing)
        finally:
            server.close()
            await server.wait_closed()

    assert asyncio.run(go()) == (1, 0)


def test_idle_connections_outlive_the_pause_between_requests():
    # httpx's own default (5 s) closed the pool before a user's next request.
    assert _http.KEEPALIVE_S >= 60


@pytest.mark.real_warm
def test_warm_sends_one_bare_head_to_the_origin(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(401)

    c = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(_http, "client", lambda base_url="": c)
    assert asyncio.run(_http.warm("https://openrouter.ai/api/v1")) is True
    (r,) = seen
    assert r.method == "HEAD" and str(r.url) == "https://openrouter.ai/"
    assert "authorization" not in r.headers and not r.content  # no key, nothing sent


@pytest.mark.real_warm
def test_warm_leaves_local_and_plain_http_servers_alone_and_ignores_failures(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        raise httpx.ConnectError("offline")

    c = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(_http, "client", lambda base_url="": c)
    for url in ("", "http://localhost:11434/v1", "https://127.0.0.1:8000/v1", "http://example.com/v1"):
        assert asyncio.run(_http.warm(url)) is False
    assert seen == []
    assert asyncio.run(_http.warm("https://api.openai.com/v1")) is False  # offline: no error raised
    assert len(seen) == 1


def _warmed(cfg):
    async def go():
        conftest.WARMED.clear()
        s = Session.__new__(Session)
        s.cfg, s.connecting, s.audio = cfg, None, bytearray()
        s.warm_connections()
        await s.connecting
        return list(conftest.WARMED)

    return asyncio.run(go())


def test_session_warms_the_planner_and_decider_servers_that_have_keys(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "o")
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    cfg = Config(provider="openrouter:anthropic/claude-haiku-5.5", decider="openai:gpt-6-luna")
    assert _warmed(cfg) == ["https://openrouter.ai/api/v1", "https://api.openai.com/v1"]
    # Same server for both: one warm-up.
    assert _warmed(Config(provider="openai:gpt-6-luna", decider="openai:gpt-6-luna")) == ["https://api.openai.com/v1"]


def test_session_warms_before_the_task_path_loaded(monkeypatch):
    # A warm-up that runs before Session.create loaded the task path (a test,
    # a bench) loads it itself instead of failing on an unbound _http.
    from freefall.server import session

    monkeypatch.delattr(session, "_http")
    monkeypatch.setattr(session, "_task_path_loaded", False)
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    assert _warmed(Config(provider="openai:gpt-6-luna", decider="openai:gpt-6-luna")) == ["https://api.openai.com/v1"]


def test_session_warms_nothing_for_stand_ins_local_models_or_missing_keys(monkeypatch):
    for k in ("OPENROUTER_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    assert _warmed(Config(provider="fake:demo", decider="fake")) == []
    assert _warmed(Config(provider="ollama:llava", decider="local")) == []
    assert _warmed(Config(provider="openrouter:anthropic/claude-haiku-5.5", decider="openai:gpt-6-luna")) == []


def test_first_audio_of_a_request_warms_once():
    s = Session.__new__(Session)
    calls = []
    s.cfg, s.warming = Config(provider="fake:demo", decider="fake"), None  # start_warming: no planner warm-up
    s.warm_connections = lambda: calls.append(1)
    s.audio, s.audio_overflow, s.live = bytearray(), False, None
    s.feed_early = lambda payload: None

    def pcm(n):
        return HEADER.pack(2, 0.0, 0) + b"\x00\x01" * n

    s.media(pcm(160))
    s.media(pcm(160))
    assert calls == [1]  # the first chunk only
    s.audio.clear()  # input.audio.end took the recording
    s.media(pcm(160))
    assert calls == [1, 1]


async def _over_the_wire(cfg, work):
    """A real session over a socket: session.create, wait for session.created,
    then `work(ws, session)`; the client closes when it returns."""
    import sys
    from tempfile import TemporaryDirectory

    from websockets.asyncio.client import unix_connect
    from websockets.asyncio.server import unix_serve

    from freefall.server import Hub

    hub = Hub(cfg)
    with TemporaryDirectory(dir="/tmp" if sys.platform != "win32" else None) as tmp:
        async with unix_serve(hub.websocket, tmp + "/ws"):
            async with unix_connect(tmp + "/ws", uri="ws://localhost/v1/session") as ws:
                await ws.send(json.dumps({"type": "session.create", "data": {"mode": "dry-run", "modes": ["dry-run"]}}))
                async with asyncio.timeout(5):
                    while json.loads(await ws.recv())["type"] != "session.created":
                        pass
                await work(ws, next(iter(hub.sessions)))
            await asyncio.sleep(0.3)  # the server closes the session after the socket
    return list(conftest.WARMED)


KEYED = dict(provider="openrouter:anthropic/claude-haiku-5.5", decider="openai:gpt-6-luna")


@pytest.mark.skipif(__import__("sys").platform == "win32", reason="unix sockets")
def test_a_session_closed_right_after_session_created_opened_no_connection(monkeypatch):
    """The app checks the companies session.created names and closes the
    session when one is new to the user: nothing may have reached them by then."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "o")
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setattr(_http, "_clients", {})
    conftest.WARMED.clear()

    async def close_at_once(ws, s):
        return None

    assert asyncio.run(_over_the_wire(Config(**KEYED), close_at_once)) == []
    assert _http._clients == {}  # not even a pooled client was made


@pytest.mark.skipif(__import__("sys").platform == "win32", reason="unix sockets")
def test_the_memory_sync_after_session_created_opens_the_connections(monkeypatch):
    """The app sends memory.set only after accepting session.created."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "o")
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    conftest.WARMED.clear()

    async def sync(ws, s):
        await asyncio.sleep(0.2)
        assert conftest.WARMED == []  # still nothing before the client goes on
        await ws.send(json.dumps({"type": "memory.set", "data": {"text": ""}}))
        await asyncio.sleep(0.2)
        if s.connecting:
            await s.connecting

    assert asyncio.run(_over_the_wire(Config(**KEYED), sync)) == [
        "https://openrouter.ai/api/v1",
        "https://api.openai.com/v1",
    ]
