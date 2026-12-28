"""Direct commands (MCP act, Live act) ask before a send like a task does
(public #1573): with every decider, a pixel click on Send, or on Confirm in
a "Send this message?" dialog, asks first and never reaches the client
when refused.

No TCP, no model calls, no OS input: the test plays the client
(test_elements.client).
"""

import asyncio
import importlib
import inspect
from contextlib import asynccontextmanager

import pytest

import freefall.server.session as session_mod
from freefall.commands import parse_line
from freefall.decide import DECIDERS
from freefall.decide.base import Answer
from freefall.decide.fake import FakeDecider
from freefall.decide.local import LocalDecider
from freefall.safety.gate import SafetyGate

from brain_host import as_brain_host
from test_elements import FIELD, SEARCH, SEND, client, payload
from test_server import client as app_client
from test_server import frame, send, until


@pytest.fixture(autouse=True)
def _mac_brain(monkeypatch):
    as_brain_host(monkeypatch, "macos")


CONFIRM = dict(
    n=5,
    role="AXButton",
    title="Confirm",
    id="confirm-send",
    x=44,
    y=60,
    w=40,
    h=16,
    dialog="Send this message?",
    layer="dialog",
)


def _decider_class(module_name):
    module = importlib.import_module(f"freefall.decide.{module_name}")
    classes = [
        c
        for _, c in inspect.getmembers(module, inspect.isclass)
        if c.__module__ == module.__name__ and callable(getattr(c, "decide", None))
    ]
    assert len(classes) == 1, (module_name, classes)
    return classes[0]


def low_scoring(module_name):
    """The decider of `module_name` as the gate sees it (its class, so its
    `name` and `text_only`), scoring every action 0: the worst case, a
    decider that misjudges the send. The local and fake deciders run as
    they are."""
    cls = _decider_class(module_name)
    if cls is LocalDecider:
        return LocalDecider()
    if cls is FakeDecider:
        return FakeDecider({"risk": 0.0})
    d = cls.__new__(cls)  # no key, no network: decide is replaced below

    async def decide(questions, *, text="", images=(), state=None):
        return [Answer(q.name, q.kind, score=0.0, backend="stub") for q in questions]

    d.decide = decide
    if not hasattr(d, "name"):
        d.name = module_name
    return d


class Failing:
    """A decider that is down (no key, offline, timed out)."""

    name = "openai"

    async def decide(self, questions, *, text="", images=(), state=None):
        raise TimeoutError


EVERY_DECIDER = sorted(set(DECIDERS.values()))


def test_every_decider_kind_is_covered():
    # A decider added later must be added here too (and checked below).
    assert EVERY_DECIDER == ["fake", "gemini_decisions", "jev", "local", "nemotron", "openai_decisions", "structured"]


@asynccontextmanager
async def drive():
    """A Drive session: the whole screen, no target app, no element table."""
    async with app_client() as (ws, s):
        await ws.send(frame())
        await s.ring.wait_first()
        await send(ws, "client.state", drive_consent=True)
        await send(ws, "bad")
        await until(ws, "error")  # the state above has landed
        await s.call("set_mode", mode="drive")
        assert s.brain().elements is None
        yield ws, s


def _use(monkeypatch, decider):
    monkeypatch.setattr(session_mod, "get_decider", lambda spec, cfg=None: decider)


async def _asks(ws, s, line):
    work = asyncio.create_task(s.call("act", lines=[line]))
    q = await until(ws, "confirm.request")  # fails if computer.commands went out first
    assert line in q["summary"]
    await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
    assert "denied" in (await work)[-1]


async def _runs(ws, s, line):
    work = asyncio.create_task(s.call("act", lines=[line]))
    c = (await until(ws, "computer.commands"))["cmds"][0]
    assert c["line"] == line
    await send(ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)])
    assert "ok" in (await work)[-1]


@pytest.mark.parametrize("kind", EVERY_DECIDER + ["failing"])
def test_direct_pixel_clicks_on_send_and_confirm_ask_with_every_decider(kind, monkeypatch):
    _use(monkeypatch, Failing() if kind == "failing" else low_scoring(kind))

    async def run():
        async with client() as (ws, s):
            await send(ws, "ax.elements", **payload(FIELD, SEARCH, SEND))
            await asyncio.sleep(0.05)
            await _asks(ws, s, "click 19 68")  # Send
            # The dialog opens: the client pushes a new table. The next direct
            # line is judged against it, not the one the session started with.
            await send(ws, "ax.elements", **payload(FIELD, SEARCH, SEND, CONFIRM, table="t2", seq=18))
            await asyncio.sleep(0.05)
            await _asks(ws, s, "click 64 68")  # Confirm, in "Send this message?"
            await _asks(ws, s, "double 64 68")
            await _runs(ws, s, "click 105 18")  # Search: an ordinary click still runs

    asyncio.run(run())


@pytest.mark.parametrize("kind", EVERY_DECIDER + ["failing"])
def test_direct_element_press_on_send_asks_with_every_decider(kind, monkeypatch):
    _use(monkeypatch, Failing() if kind == "failing" else low_scoring(kind))

    async def run():
        async with client() as (ws, s):
            await send(ws, "ax.elements", **payload(FIELD, SEARCH, SEND, CONFIRM))
            await asyncio.sleep(0.05)
            await _asks(ws, s, "press #3")
            await _asks(ws, s, "press #5")  # Confirm, in "Send this message?"

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["local", "nemotron", "failing", "none"])
def test_direct_pixel_click_without_a_table_asks_when_scored_offline(kind, monkeypatch):
    # Drive mode sends no element table: nothing names the target, and a
    # direct command has no task words for the offline check. It asks.
    _use(monkeypatch, {"failing": Failing(), "none": None}[kind] if kind in ("failing", "none") else low_scoring(kind))

    async def run():
        async with drive() as (ws, s):
            await _asks(ws, s, "click 19 68")
            await _asks(ws, s, "drag 10 10 19 68")

    asyncio.run(run())


def test_direct_pixel_click_without_a_table_asks_with_a_vision_decider_too(monkeypatch):
    # The whole screen is shared and nothing names the point: it asks even
    # when a decider that sees the frame scored it 0 (loop.UNNAMED_POINT).
    _use(monkeypatch, FakeDecider({"risk": 0.0}))

    async def run():
        async with drive() as (ws, s):
            await _asks(ws, s, "click 19 68")
            await _runs(ws, s, "scroll 19 68 0 100")  # lines that fire nowhere run as before

    asyncio.run(run())


def test_untasked_floor_needs_an_unknown_target_and_an_offline_score():
    async def run():
        local = SafetyGate(LocalDecider(), live=True)
        vision = SafetyGate(FakeDecider({"risk": 0.0}), live=True)
        tasked = SafetyGate(LocalDecider(), live=True)
        local.untasked = vision.untasked = True
        click = parse_line("click 19 68", width=128, height=96)
        search = dict(role="AXButton", title="Search")
        assert (await local.assess(click)).action == "confirm"
        assert "no task" in (await local.assess(click)).reason
        # A named, harmless target, a task behind the line, or a decider that
        # sees the screen: the score decides, as before.
        assert (await local.assess(click, targets=[search])).action == "allow"
        assert (await tasked.assess(click)).action == "allow"
        assert (await vision.assess(click)).action == "allow"
        # Lines that do not act at a point are unchanged.
        for line in ("scroll 10 10 0 100", "move 19 68", "press tab"):
            cmd = parse_line(line, width=128, height=96)
            assert (await local.assess(cmd)).action == "allow", line
        # A mouse release fires where it is let go.
        assert (await local.assess(parse_line("release mouse"))).action == "confirm"
        assert (await local.assess(parse_line("release all"), held={"mouse"})).action == "confirm"
        assert (await local.assess(parse_line("release all"))).action == "allow"

    asyncio.run(run())
