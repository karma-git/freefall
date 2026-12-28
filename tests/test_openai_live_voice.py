"""Check the OpenAI session created by a real live.start message, offline."""

import asyncio
import base64
import json
import math
import struct
from unittest.mock import AsyncMock, Mock

import pytest

from freefall.config import Config
from freefall.live.openai import OpenAIRealtimeBackend
from freefall.server.session import Session


@pytest.mark.parametrize(("data", "mode"), [({}, "text"), ({"speak": True}, "audio"), ({"speak": "yes"}, "text")])
def test_openai_live_reply_mode(monkeypatch, data, mode):
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    socket = AsyncMock()
    socket.recv.side_effect = asyncio.Event().wait
    connection = AsyncMock()
    connection.__aenter__.return_value = socket
    monkeypatch.setattr("freefall.live.openai.connect", Mock(return_value=connection))

    async def run():
        cfg = Config(
            provider="fake:scripted", decider="local", grounder="", live_provider="openai-realtime:gpt-realtime-2.1"
        )
        session = Session(cfg, ws=AsyncMock())
        try:
            await session.receive(json.dumps({"type": "live.start", "data": data}))
            update = json.loads(socket.send.await_args_list[0].args[0])
            assert update["type"] == "session.update"
            assert update["session"]["output_modalities"] == [mode]
        finally:
            await session.close()

    asyncio.run(run())


@pytest.mark.parametrize("speak", [False, True])
def test_qwen_uses_the_same_voice_opt_in(monkeypatch, speak):
    from freefall.live import make_backend

    monkeypatch.setenv("DASHSCOPE_API_KEY", "offline")
    backend = make_backend("qwen:fixture", Config(), speak=speak)
    assert ("audio" in backend.session_update("fixture", [])["session"]["modalities"]) == speak


def test_spoken_reply_does_not_interrupt_itself(monkeypatch):
    """Loop a delayed, quieter copy of the first word into the microphone."""

    def pcm(samples):
        return struct.pack(f"<{len(samples)}h", *samples)

    async def run():
        now = Mock(return_value=10.0)
        monkeypatch.setattr("freefall.live.openai.time", Mock(monotonic=now))
        backend = OpenAIRealtimeBackend(api_key="offline", speak=True)
        sent = []
        incoming = asyncio.Queue()

        async def send(data):
            message = json.loads(data)
            if message["type"] == "input_audio_buffer.append":
                sent.append(base64.b64decode(message["audio"]))

        backend._ws = Mock(send=send, recv=incoming.get)
        events = backend.events()
        wave = [int(12000 * math.sin(i * 0.06 + i * i * 0.000018) + 3600 * math.sin(i * 0.19)) for i in range(4800)]
        for chunk in (wave[:2400], wave[2400:]):
            incoming.put_nowait(
                json.dumps({"type": "response.output_audio.delta", "delta": base64.b64encode(pcm(chunk)).decode()})
            )
            event = await anext(events)
            assert event.kind == "audio_out" and event.audio == pcm(chunk)
        now.return_value = 10.21
        # The echo straddles the boundary between two output packets.
        echo = pcm([x // 5 + i % 23 for i, x in enumerate(wave[1967:2927])])
        await backend.send_audio(echo, 24000)
        assert sent[-1] == bytes(len(echo))
        # Continue streaming the sentence after the echo. No interruption
        # should be emitted by the adapter until the real cancellation below.
        tail = pcm(wave[:960])
        incoming.put_nowait(
            json.dumps({"type": "response.output_audio.delta", "delta": base64.b64encode(tail).decode()})
        )
        assert (await anext(events)).audio == tail
        # A distinct voice while playback is queued still reaches server VAD.
        user = pcm([int(9500 * math.sin(i * 0.087)) + x // 5 for i, x in enumerate(wave[1967:2927])])
        await backend.send_audio(user, 24000)
        assert sent[-1] == user
        incoming.put_nowait(json.dumps({"type": "response.done", "response": {"status": "cancelled"}}))
        assert (await anext(events)).kind == "interrupted"
        await backend.send_audio(echo, 24000)
        assert sent[-1] == echo
        await events.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("below_db", [6, 8, 10])
def test_a_soft_stop_under_the_echo_still_reaches_the_server(below_db):
    """A user's voice 6 to 10 dB quieter than the echo of the reply correlates
    with the playback above the match threshold. It must still go through:
    only a packet that is nearly all echo is zeroed."""
    from freefall.live.echo import PlaybackMatch

    def pcm(samples):
        return struct.pack(f"<{len(samples)}h", *samples)

    wave = [int(12000 * math.sin(i * 0.06 + i * i * 0.000018) + 3600 * math.sin(i * 0.19)) for i in range(4800)]
    match = PlaybackMatch()
    match.append(pcm(wave[:2400]), 10.0)
    match.append(pcm(wave[2400:]), 10.0)
    echo = [x // 5 + i % 23 for i, x in enumerate(wave[1967:2927])]
    assert match.filter(pcm(echo), 10.21) == bytes(2 * len(echo))  # the echo alone is still dropped

    voice = [math.sin(i * 0.087) for i in range(len(echo))]
    echo_power = sum(x * x for x in echo) / len(echo)
    gain = math.sqrt(echo_power * 10 ** (-below_db / 10) / (sum(v * v for v in voice) / len(voice)))
    stop = pcm([e + int(gain * v) for e, v in zip(echo, voice, strict=True)])
    assert match.filter(stop, 10.21) == stop


def test_spoken_replies_keep_the_servers_speech_threshold():
    session = OpenAIRealtimeBackend(api_key="offline", speak=True).session_update("", [])
    assert "threshold" not in session["session"]["audio"]["input"]["turn_detection"]


def test_echo_window_expires_and_cannot_suppress_future_audio():
    from freefall.live.echo import PlaybackMatch

    match = PlaybackMatch()
    chunk = b"\x00\x40\x00\x20" * 480
    echo = b"\x00\x10\x00\x08" * 480
    match.append(chunk, 2.0)
    assert match.filter(echo, 2.1) == bytes(len(echo))
    assert match.filter(echo, 3.0) == echo
    assert match.filter(echo[:8], 3.0) == echo[:8]


def test_escape_cancels_pending_tool_without_prompting_another_reply(monkeypatch):
    from freefall.live.base import LiveEvent

    async def run():
        cfg = Config(
            provider="fake:scripted", decider="local", grounder="", live_provider="openai-realtime:gpt-realtime-2.1"
        )
        session = Session(cfg, ws=AsyncMock())
        socket = AsyncMock()
        socket.recv.side_effect = asyncio.Event().wait
        connection = AsyncMock()
        connection.__aenter__.return_value = socket
        monkeypatch.setattr("freefall.live.openai.connect", Mock(return_value=connection))
        monkeypatch.setenv("OPENAI_API_KEY", "offline")
        started = asyncio.Event()

        async def pending(**kwargs):
            started.set()
            await asyncio.Event().wait()

        try:
            await session.live_start(speak=True)
            agent = session.live
            assert isinstance(agent.backend, OpenAIRealtimeBackend)
            agent.tool_act = pending
            await agent._on_event(LiveEvent("tool_call", call_id="a1", name="act"))
            await asyncio.wait_for(started.wait(), 2)
            await session.receive(json.dumps({"type": "computer.input.nack", "data": {"scope": "escape"}}))
            messages = [json.loads(c.args[0]) for c in socket.send.await_args_list]
            assert session.live is None
            assert [m["type"] for m in messages] == ["session.update", "conversation.item.create"]
            assert json.loads(messages[-1]["item"]["output"])["ok"] is False
        finally:
            await session.close()

    asyncio.run(run())


def _fake_socket(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    socket = AsyncMock()
    socket.recv.side_effect = asyncio.Event().wait
    connection = AsyncMock()
    connection.__aenter__.return_value = socket
    monkeypatch.setattr("freefall.live.openai.connect", Mock(return_value=connection))
    return socket


def _openai_session():
    cfg = Config(
        provider="fake:scripted", decider="local", grounder="", live_provider="openai-realtime:gpt-realtime-2.1"
    )
    return Session(cfg, ws=AsyncMock())


def test_spoken_replies_keep_barge_in():
    """Echo is filtered on our side: the server still cuts a reply when the user speaks."""
    update = OpenAIRealtimeBackend(api_key="offline", speak=True).session_update("prompt", [])
    detection = update["session"]["audio"]["input"]["turn_detection"]
    assert detection["type"] == "server_vad"
    assert detection["interrupt_response"] is True
    assert detection["create_response"] is True


def test_user_voice_louder_than_playback_reaches_the_server(monkeypatch):
    """A spoken "stop" over the reply is never zeroed, so barge-in cuts the reply at once."""

    def pcm(samples):
        return struct.pack(f"<{len(samples)}h", *samples)

    async def run():
        now = Mock(return_value=5.0)
        monkeypatch.setattr("freefall.live.openai.time", Mock(monotonic=now))
        backend = OpenAIRealtimeBackend(api_key="offline", speak=True)
        sent = []
        incoming = asyncio.Queue()

        async def send(data):
            message = json.loads(data)
            if message["type"] == "input_audio_buffer.append":
                sent.append(base64.b64decode(message["audio"]))

        backend._ws = Mock(send=send, recv=incoming.get)
        events = backend.events()
        reply = [int(6000 * math.sin(i * 0.05)) for i in range(4800)]
        incoming.put_nowait(
            json.dumps({"type": "response.output_audio.delta", "delta": base64.b64encode(pcm(reply)).decode()})
        )
        assert (await anext(events)).kind == "audio_out"
        now.return_value = 5.1
        stop = pcm([int(20000 * math.sin(i * 0.11)) for i in range(960)])
        await backend.send_audio(stop, 24000)
        assert sent[-1] == stop
        # The server cancels the reply on that speech; the agent hears it as an interruption.
        incoming.put_nowait(json.dumps({"type": "input_audio_buffer.speech_started", "item_id": "u1"}))
        assert (await anext(events)).kind == "activity"
        incoming.put_nowait(json.dumps({"type": "response.done", "response": {"status": "cancelled"}}))
        assert (await anext(events)).kind == "interrupted"
        await events.aclose()

    asyncio.run(run())


def test_interrupted_spoken_reply_tells_the_client_to_flush(monkeypatch):
    from freefall.live.base import LiveEvent

    _fake_socket(monkeypatch)

    async def run():
        session = _openai_session()
        try:
            await session.live_start(speak=True)
            session.emit = AsyncMock()
            await session.live._on_event(LiveEvent("interrupted"))
            session.emit.assert_awaited_with("live.activity", who="agent", active=False, interrupted=True)
        finally:
            await session.close()

    asyncio.run(run())


def test_stop_cancels_pending_tool_without_another_reply_and_live_stays_on(monkeypatch):
    """The stop key ends running tools but not Live: the model must not start talking again."""
    from freefall.live.base import LiveEvent

    socket = _fake_socket(monkeypatch)

    async def run():
        session = _openai_session()
        started = asyncio.Event()

        async def pending(**kwargs):
            started.set()
            await asyncio.Event().wait()

        try:
            await session.live_start(speak=True)
            agent = session.live
            agent.tool_act = pending
            await agent._on_event(LiveEvent("tool_call", call_id="a1", name="act"))
            await asyncio.wait_for(started.wait(), 2)
            await session.receive(json.dumps({"type": "computer.input.nack", "data": {}}))
            await asyncio.sleep(0)
            assert session.live is agent
            messages = [json.loads(c.args[0]) for c in socket.send.await_args_list]
            assert [m["type"] for m in messages] == ["session.update", "conversation.item.create"]
            output = json.loads(messages[-1]["item"]["output"])
            assert output["ok"] is False and output["cancelled"] is True
        finally:
            await session.close()

    asyncio.run(run())


def test_a_finished_tool_still_asks_for_the_next_reply():
    async def run():
        backend = OpenAIRealtimeBackend(api_key="offline", speak=True)
        sent = []

        async def send(data):
            sent.append(json.loads(data)["type"])

        backend._ws = Mock(send=send)
        await backend.send_tool_result("c1", "act", {"ok": True})
        await backend.send_tool_result("c2", "act", {"ok": False, "error": "denied"})
        assert sent == ["conversation.item.create", "response.create"] * 2
        sent.clear()
        await backend.send_tool_result("c3", "act", {"ok": False, "cancelled": True, "error": "stopped by the user"})
        assert sent == ["conversation.item.create"]

    asyncio.run(run())
