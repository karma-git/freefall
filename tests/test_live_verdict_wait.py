"""A Live tool call waits for the echo verdict of the speech it may come from.

OpenAI Realtime sends the final user transcript on its own schedule, often
after the reply's function call. A short act (one click) then ran before the
transcript showed that the words were Freefall's own reply coming back, and
cancelling it was too late. While that transcript is due and the speech may be
an echo, a call other than find and check waits for it, and is refused when it
does not come in time.
"""

import asyncio
import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.live import agent as live_agent
from freefall.live.agent import HEARD_ECHO, UNCLEAR, UNHEARD, LiveAgent
from freefall.live.base import LiveEvent
from freefall.live.openai import OpenAIRealtimeBackend

REPLY = "I opened the Downloads folder and sorted it by date for you."
CLICK = ['click @"Delete"']


class Backend:
    """Sends the final user transcript late, as OpenAI Realtime does."""

    name = "fake:late-transcripts"
    late_user_transcripts = True

    def __init__(self):
        self.results: dict[str, dict] = {}

    async def send_tool_result(self, call_id, name, result):
        self.results[call_id] = result


class PromptBackend(Backend):
    late_user_transcripts = False


def _agent(backend=None, speak=True):
    ran: list[list[str]] = []

    async def live_act(lines):
        ran.append(lines)
        return [f"{lines[-1]} (ok)"]

    @contextmanager
    def live_turn():
        yield True

    s = SimpleNamespace(
        ring=FrameRing(),
        clock=SessionClock(),
        live=None,
        emit=AsyncMock(),
        emit_media=AsyncMock(),
        live_act=live_act,
        live_turn=live_turn,
    )
    b = backend or Backend()
    agent = LiveAgent(s, b, None, None, speak=speak)
    agent._resolve_line = AsyncMock(side_effect=lambda line: (line, None))
    s.stop = AsyncMock(side_effect=lambda *a, **k: agent.cancel_tools())
    return agent, b, ran


async def _settle(n=20):
    for _ in range(n):
        await asyncio.sleep(0.005)


async def _played_reply(agent, text=REPLY, voice=True):
    await agent._on_event(LiveEvent("transcript_out", text=text))
    if voice:
        await agent._on_event(LiveEvent("audio_out", audio=b"\x00\x01" * 2400))  # 0.1 s of voice
    await agent._on_event(LiveEvent("turn_complete"))


async def _act(agent, cid):
    await agent._on_event(LiveEvent("tool_call", call_id=cid, name="act", args={"lines": CLICK}))


def test_a_quick_act_before_the_echo_transcript_never_runs():
    """The reply played, the mic heard it, and the model clicked before the
    final transcript came. Before: the click ran (ok True) and only then the
    transcript was judged an echo."""

    async def run():
        agent, b, ran = _agent()
        await _played_reply(agent)
        await agent._on_event(LiveEvent("activity", active=True))
        await _act(agent, "c1")
        await _settle()
        assert ran == []  # held, not run
        await agent._on_event(LiveEvent("transcript_in", text=REPLY, final=True))
        await _settle()
        assert b.results["c1"] == {"ok": False, "error": HEARD_ECHO}
        assert ran == []
        assert agent.calls_held == 1

    asyncio.run(run())


def test_a_held_act_runs_once_the_user_is_heard():
    async def run():
        agent, b, ran = _agent()
        await _played_reply(agent)
        await agent._on_event(LiveEvent("activity", active=True))
        await _act(agent, "c1")
        await _settle()
        assert ran == []
        await agent._on_event(LiveEvent("transcript_in", text="delete the old invoices now", final=True))
        await _settle()
        assert ran == [CLICK]
        assert b.results["c1"]["ok"] is True
        assert agent.calls_held == 1 and agent.calls_unheard == 0

    asyncio.run(run())


def test_a_held_act_is_refused_when_no_transcript_comes(monkeypatch):
    monkeypatch.setattr(live_agent, "VERDICT_WAIT_S", 0.05)

    async def run():
        agent, b, ran = _agent()
        await _played_reply(agent)
        await agent._on_event(LiveEvent("activity", active=True))
        await _act(agent, "c1")
        await _settle()
        assert b.results["c1"] == {"ok": False, "error": UNHEARD}
        assert ran == []
        assert agent.calls_unheard == 1

    asyncio.run(run())


def test_a_call_waits_for_every_speech_still_due(monkeypatch):
    """Speech a, then speech b, then the call: b's transcript alone does not
    release it, and a's never comes."""
    monkeypatch.setattr(live_agent, "VERDICT_WAIT_S", 0.05)

    async def run():
        agent, b, ran = _agent()
        await _played_reply(agent)
        await agent._on_event(LiveEvent("activity", active=True, args={"item_id": "a"}))
        await agent._on_event(LiveEvent("activity", active=True, args={"item_id": "b"}))
        await _act(agent, "c1")
        await agent._on_event(
            LiveEvent("transcript_in", text="open the Pictures folder", final=True, args={"item_id": "b"})
        )
        await _settle()
        assert b.results["c1"] == {"ok": False, "error": UNHEARD}
        assert ran == []

    asyncio.run(run())


def test_a_short_first_piece_does_not_release_the_echo_after_it():
    """Speech splits at a short pause: "Sure." is judged the user, but the
    call still waits for the second piece, which is the reply coming back."""

    async def run():
        agent, b, ran = _agent()
        await _played_reply(agent)
        await agent._on_event(LiveEvent("activity", active=True, args={"item_id": "a"}))
        await agent._on_event(LiveEvent("activity", active=True, args={"item_id": "b"}))
        await _act(agent, "c1")
        await agent._on_event(LiveEvent("transcript_in", text="Sure.", final=True, args={"item_id": "a"}))
        await _settle()
        assert ran == [] and "c1" not in b.results
        await agent._on_event(LiveEvent("transcript_in", text=REPLY, final=True, args={"item_id": "b"}))
        await _settle()
        assert b.results["c1"] == {"ok": False, "error": HEARD_ECHO}
        assert ran == []

    asyncio.run(run())


@pytest.mark.parametrize(
    "heard, error", [("", UNHEARD), ("(music)", UNHEARD), ("Thank you.", UNCLEAR), ("you", UNCLEAR)]
)
def test_after_an_echo_noise_or_a_cut_piece_does_not_release_a_held_call(heard, error):
    async def run():
        agent, b, ran = _agent(speak=False)
        await _played_reply(agent, voice=False)
        await agent._on_event(LiveEvent("activity", active=True))
        await agent._on_event(LiveEvent("transcript_in", text=REPLY, final=True))
        await agent._on_event(LiveEvent("activity", active=True))
        await _act(agent, "c1")
        await agent._on_event(LiveEvent("transcript_in", text=heard, final=True))
        await _settle()
        assert b.results["c1"] == {"ok": False, "error": error}
        assert ran == []

    asyncio.run(run())


def test_a_short_command_long_after_an_echo_runs():
    async def run():
        agent, b, ran = _agent(speak=False)
        await _played_reply(agent, voice=False)
        await agent._on_event(LiveEvent("activity", active=True))
        await agent._on_event(LiveEvent("transcript_in", text=REPLY, final=True))
        agent._echo_t -= agent.echo.window + 1
        await agent._on_event(LiveEvent("activity", active=True))
        await _act(agent, "c1")
        await agent._on_event(LiveEvent("transcript_in", text="scroll down", final=True))
        await _settle()
        assert b.results["c1"]["ok"] is True and ran == [CLICK]

    asyncio.run(run())


def test_a_call_held_for_an_echo_is_refused_after_a_later_speech_start():
    """The call arrives during speech a; speech b (the next piece of the
    echo) starts before a's transcript: the echo's cancel reaches only calls
    since b started, so the verdict itself refuses this one."""

    async def run():
        agent, b, ran = _agent()
        await _played_reply(agent)
        await agent._on_event(LiveEvent("activity", active=True, args={"item_id": "a"}))
        await _act(agent, "c1")
        await _settle()
        await agent._on_event(LiveEvent("activity", active=True, args={"item_id": "b"}))
        await agent._on_event(LiveEvent("transcript_in", text=REPLY, final=True, args={"item_id": "a"}))
        await _settle()
        assert b.results["c1"] == {"ok": False, "error": HEARD_ECHO}
        assert ran == []

    asyncio.run(run())


def test_a_failed_transcription_refuses_the_held_call():
    async def run():
        agent, b, ran = _agent()
        await _played_reply(agent)
        await agent._on_event(LiveEvent("activity", active=True, args={"item_id": "a"}))
        await _act(agent, "c1")
        await agent._on_event(LiveEvent("transcript_failed", args={"item_id": "a"}))
        await _settle()
        assert b.results["c1"] == {"ok": False, "error": UNHEARD}
        assert ran == []

    asyncio.run(run())


def test_a_long_reply_still_playing_holds_calls_after_its_audio_arrived():
    """A 15 s reply arrives in about 3 s: its echo near the end is past the
    window counted from the last audio, not from when it stops playing."""

    async def run():
        agent, b, ran = _agent()
        await _played_reply(agent)
        now = agent.s.clock.now()
        agent.voice_out_t = now - agent.echo.window - 2
        agent.playing_until = now - 1  # still playing 1 s ago
        await agent._on_event(LiveEvent("activity", active=True))
        await _act(agent, "c1")
        await _settle()
        assert agent.calls_held == 1 and ran == []
        await agent._on_event(LiveEvent("transcript_in", text=REPLY, final=True))
        await _settle()
        assert b.results["c1"] == {"ok": False, "error": HEARD_ECHO}

    asyncio.run(run())


def test_a_speech_with_no_transcript_for_long_holds_nothing():
    async def run():
        agent, b, ran = _agent()
        await _played_reply(agent)
        await agent._on_event(LiveEvent("activity", active=True))
        item, _, future = agent._due[0]
        agent._due[0] = (item, agent.s.clock.now() - live_agent.VERDICT_STALE_S - 1, future)
        await _act(agent, "c1")
        await _settle()
        assert ran == [CLICK] and agent.calls_held == 0
        assert future.result() == "lost"

    asyncio.run(run())


def test_a_late_call_after_an_echo_and_a_new_speech_start_waits_for_its_verdict(monkeypatch):
    """After an echo turn, the next speech start (another piece of the echo,
    room noise) used to end the hold, and a late call from the echo turn ran.
    Speak off: the echo came from another app reading the reply out."""
    monkeypatch.setattr(live_agent, "VERDICT_WAIT_S", 0.05)

    async def run():
        agent, b, ran = _agent(speak=False)
        await _played_reply(agent, voice=False)
        await agent._on_event(LiveEvent("activity", active=True))
        await agent._on_event(LiveEvent("transcript_in", text=REPLY, final=True))
        assert agent.echo_turn
        await agent._on_event(LiveEvent("activity", active=True))  # noise: no transcript follows
        await _act(agent, "c1")
        await _settle()
        assert b.results["c1"] == {"ok": False, "error": UNHEARD}
        assert ran == []

    asyncio.run(run())


def test_after_an_echo_the_users_own_words_end_the_hold():
    async def run():
        agent, b, ran = _agent(speak=False)
        await _played_reply(agent, voice=False)
        await agent._on_event(LiveEvent("activity", active=True))
        await agent._on_event(LiveEvent("transcript_in", text=REPLY, final=True))
        await agent._on_event(LiveEvent("activity", active=True))
        await _act(agent, "c1")
        await _settle()
        await agent._on_event(LiveEvent("transcript_in", text="now open the Pictures folder", final=True))
        await _settle()
        assert b.results["c1"]["ok"] is True
        # Judged the user: the next speech holds nothing (speak off, no echo before it).
        await agent._on_event(LiveEvent("activity", active=True))
        await _act(agent, "c2")
        await _settle()
        assert b.results["c2"]["ok"] is True
        assert ran == [CLICK, CLICK]

    asyncio.run(run())


@pytest.mark.parametrize(
    "case",
    ["speak off", "voice long ago", "prompt transcripts", "no speech", "transcript came first"],
)
def test_nothing_waits_when_the_speech_cannot_be_an_unjudged_echo(case):
    async def run():
        agent, b, ran = _agent(
            backend=PromptBackend() if case == "prompt transcripts" else None, speak=case != "speak off"
        )
        await _played_reply(agent, voice=case != "speak off")
        if case == "voice long ago":
            agent.voice_out_t -= agent.echo.window + 1
            agent.playing_until = agent.voice_out_t
        if case != "no speech":
            await agent._on_event(LiveEvent("activity", active=True))
        if case == "transcript came first":
            await agent._on_event(LiveEvent("transcript_in", text="delete the old invoices now", final=True))
        await _act(agent, "c1")
        await _settle()
        assert ran == [CLICK]
        assert agent.calls_held == 0

    asyncio.run(run())


@pytest.mark.parametrize(
    "name, args",
    [("check", {"question": "Is it open?"}), ("task", {"op": "status"}), ("task", {"op": "stop"})],
)
def test_check_and_task_status_or_stop_are_never_held(name, args):
    async def run():
        agent, b, ran = _agent()
        agent.tool_check = AsyncMock(return_value={"ok": True, "answer": "yes"})
        agent.tool_task = AsyncMock(return_value={"ok": True})
        await _played_reply(agent)
        await agent._on_event(LiveEvent("activity", active=True))
        await agent._on_event(LiveEvent("tool_call", call_id="c1", name=name, args=args))
        await _settle()
        assert b.results["c1"]["ok"] is True
        assert agent.calls_held == 0

    asyncio.run(run())


def test_openai_realtime_sends_late_transcripts_only_with_transcription_on():
    assert OpenAIRealtimeBackend(api_key="k").late_user_transcripts is True
    assert OpenAIRealtimeBackend(api_key="k", transcribe=None).late_user_transcripts is False


def test_openai_realtime_ties_speech_and_transcript_by_item():
    async def run():
        backend = OpenAIRealtimeBackend(api_key="k")
        incoming: asyncio.Queue[str] = asyncio.Queue()
        backend._ws = Mock(recv=incoming.get)
        events = backend.events()
        for ev in (
            {"type": "input_audio_buffer.speech_started", "item_id": "u1"},
            {"type": "conversation.item.input_audio_transcription.completed", "item_id": "u1", "transcript": "hi"},
            {"type": "conversation.item.input_audio_transcription.failed", "item_id": "u2", "error": {}},
        ):
            incoming.put_nowait(json.dumps(ev))
        started, heard, failed = [await anext(events) for _ in range(3)]
        await events.aclose()
        assert (started.kind, started.active, started.args) == ("activity", True, {"item_id": "u1"})
        assert (heard.kind, heard.final, heard.text, heard.args) == ("transcript_in", True, "hi", {"item_id": "u1"})
        assert (failed.kind, failed.args) == ("transcript_failed", {"item_id": "u2"})

    asyncio.run(run())
