"""A say line's words reach a client that shows them while they stream
(`say.stream`, `say.partial`): the same answer, only earlier. No TCP, no
model, no OS input: real WebSocket frames to a dry-run session."""

import asyncio
import json
from contextlib import asynccontextmanager
from io import BytesIO

import pytest
from PIL import Image

from ws_test_server import APP_OWNER_TOKEN, owner_fields, socket_dir, ws_connection

from freefall.brain.loop import say_so_far
from freefall.commands import LineParser
from freefall.config import Config
from freefall.providers.fake import FakeProvider
from freefall.server import Hub
from freefall.server.session import HEADER


def frame(seq=17):
    buf = BytesIO()
    Image.new("RGB", (128, 96), "white").save(buf, "JPEG")
    return HEADER.pack(1, 0.5, seq) + buf.getvalue()


async def send(ws, kind, **data):
    await ws.send(json.dumps(dict(type=kind, data=data)))


async def recv(ws):
    event = json.loads(await ws.recv())
    return event["type"], event["data"]


@asynccontextmanager
async def client(capabilities=("say.stream",)):
    hub = Hub(Config(provider="fake", decider="fake", stt="fake:search"), owner_token=APP_OWNER_TOKEN)
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await send(
                ws,
                "session.create",
                mode="dry-run",
                modes=["dry-run"],
                capabilities=list(capabilities),
                **owner_fields(APP_OWNER_TOKEN),
            )
            while (await recv(ws))[0] != "session.created":
                pass
            await ws.send(frame())
            await send(ws, "media.frame.meta", seq=17, display=7)
            s = next(iter(hub.sessions))
            await s.ring.wait_first()
            yield ws, s


def planner(monkeypatch, *chunks, gate: asyncio.Event | None = None, at: int = -1):
    """A planner that writes `chunks` one by one; with `gate`, it waits for
    it before chunk `at`."""

    class Planner(FakeProvider):
        async def stream(self, *a, **kw):
            for i, c in enumerate(chunks):
                if gate is not None and i == at:
                    await gate.wait()
                await asyncio.sleep(0.005)
                yield c

    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner())


async def run_task(ws, until_state=("done", "stopped"), on_commands=None):
    """Every (type, data) until the task ends; acks each command (dry run)."""
    await send(ws, "input.text.append", text="What does the label say?")
    seen = []
    async with asyncio.timeout(5):
        while True:
            kind, data = await recv(ws)
            seen.append((kind, data))
            if kind == "computer.commands":
                for c in data["cmds"]:
                    if on_commands is not None:
                        await on_commands(c, seen)
                    await send(ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)])
            if kind == "task.updated" and data.get("state") in until_state:
                return seen


def card(seen):
    return [(k, d) for k, d in seen if k in ("say", "say.partial")]


# ------------------------------------------------------------------ the text so far


@pytest.mark.parametrize(
    "buffer, words",
    [
        ('say "It', "It"),
        ('say "It says No', "It says No"),
        ('say "It says No search yet."', "It says No search yet."),
        ('  say: "He said \\"hi', 'He said "hi'),
        ('say "a\\', None),  # an escape cut in half: wait for the next chunk
        ('say "', None),  # no words yet
        ("say", None),
        ('type "secret', None),  # only say lines
        ('sayings "x', None),
        ("say 'single", "single"),
    ],
)
def test_the_words_so_far_are_what_the_complete_line_will_say(buffer, words):
    assert say_so_far(buffer, LineParser(width=128, height=96)) == words


def test_inside_a_thinking_block_nothing_is_shown():
    p = LineParser(width=128, height=96)
    p.feed("<think>\n")
    assert p.thinking
    assert say_so_far('say "not yet', p) is None


# ------------------------------------------------------------------ over the wire

ANSWER = ['say "It sa', "ys No sea", 'rch yet."\n', 'done "answered"\n']


def test_the_card_fills_in_as_the_say_line_streams(monkeypatch):
    monkeypatch.setattr("freefall.brain.loop.SAY_STREAM_GAP_S", 0.0)  # every chunk's words
    planner(monkeypatch, *ANSWER)

    async def run():
        async with client() as (ws, _):
            shown = card(await run_task(ws))
        partial = [d["text"] for k, d in shown if k == "say.partial"]
        assert partial == ["It sa", "It says No sea"]
        # Then the complete line, once, with the whole text: the one spoken and kept.
        assert shown[-1] == ("say", {"text": "It says No search yet."})
        assert [k for k, _ in shown].count("say") == 1
        assert not any(d.get("withdrawn") for _, d in shown)

    asyncio.run(run())


def test_words_that_stream_fast_are_sent_at_most_once_per_gap(monkeypatch):
    words = " ".join(f"w{i}" for i in range(40))
    chunks = ['say "'] + [words[i : i + 7] for i in range(0, len(words), 7)] + ['"\n', 'done "ok"\n']
    planner(monkeypatch, *chunks)  # a chunk every 5 ms, the gap is 30 ms

    async def run():
        async with client() as (ws, _):
            shown = card(await run_task(ws))
        partial = [d["text"] for k, d in shown if k == "say.partial"]
        assert partial and partial[0] == words[:7]  # the first chunk's words at once
        assert len(partial) < len(chunks) // 2
        assert all(words.startswith(p) for p in partial)
        assert shown[-1] == ("say", {"text": words})

    asyncio.run(run())


def test_a_client_without_the_capability_gets_the_line_only_when_complete(monkeypatch):
    planner(monkeypatch, *ANSWER)

    async def run():
        async with client(capabilities=()) as (ws, _):
            shown = card(await run_task(ws))
        assert shown == [("say", {"text": "It says No search yet."})]

    asyncio.run(run())


def test_a_say_after_an_action_shows_nothing_before_the_action_ran(monkeypatch):
    # The say line streams while the click still waits for the client: its
    # words must not reach the card before the click, as before.
    planner(monkeypatch, "click 4 6\n", 'say "Cli', 'cked it."\n', 'done "ok"\n')

    async def check(c, seen):
        if c["line"].startswith("click"):
            await asyncio.sleep(0.05)  # the rest of the reply streams meanwhile
            while True:  # what the brain sent while the click waited for the client
                try:
                    async with asyncio.timeout(0.05):
                        seen.append(await recv(ws_box[0]))
                except TimeoutError:
                    break
            assert not card(seen), "the answer showed before the line above it ran"

    ws_box = []

    async def run():
        async with client() as (ws, _):
            ws_box.append(ws)
            shown = card(await run_task(ws, on_commands=check))
        assert shown[-1] == ("say", {"text": "Clicked it."})
        assert all(d["text"] and "Clicked it.".startswith(d["text"]) for k, d in shown if k == "say.partial")

    asyncio.run(run())


def test_words_of_a_line_that_never_runs_are_taken_back(monkeypatch):
    # An unterminated quote: the complete line is rejected and never runs.
    planner(monkeypatch, 'say "It sa', "ys No\n", 'done "answered"\n')

    async def run():
        async with client() as (ws, _):
            shown = card(await run_task(ws))
        assert ("say.partial", {"text": "It sa"}) in shown
        assert shown[-1] == ("say.partial", {"text": "", "withdrawn": True})
        assert not any(k == "say" for k, _ in shown)

    asyncio.run(run())


def test_a_stop_while_the_line_streams_takes_its_words_back(monkeypatch):
    gate = asyncio.Event()
    planner(monkeypatch, 'say "Two old files', ' are left."\n', 'done "ok"\n', gate=gate, at=1)

    async def run():
        async with client() as (ws, s):
            # A question: its answer streams (a task's narration is held, test_quiet_say).
            await send(ws, "input.text.append", text="What is left to clean up?")
            got = []
            async with asyncio.timeout(5):
                while not any(k == "say.partial" for k, _ in got):
                    got.append(await recv(ws))
                await send(ws, "computer.input.nack", scope="escape", cmd_ids=[], released=[])
                while ("say.partial", {"text": "", "withdrawn": True}) not in got:
                    got.append(await recv(ws))
            gate.set()
            assert not any(k == "say" for k, _ in got)

    asyncio.run(run())
