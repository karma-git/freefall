"""A paste into a card number or a password field always asks.

`press cmd+v` with focus on a "Card number" field ran without a question on
every decider, and into a "Password" field it asked only by the local
decider's score: typing one word there asks (SafetyGate.always_ask), but a
paste had no target. A paste (Cmd+V, Control+V, Paste and Match Style)
now targets the focused field when that field always asks.

Offline: FakeDecider risk 0, dry-run backend, no screen or key.
"""

from __future__ import annotations

import asyncio

import pytest

from brain_host import as_brain_host
from freefall.commands import parse_line
from freefall.safety.gate import pastes
from test_brain import make


@pytest.fixture(autouse=True)
def _host(monkeypatch):
    as_brain_host(monkeypatch, "macos")


CARD = {"role": "AXTextField", "title": "Card number"}
PASSWORD = {"role": "AXSecureTextField", "title": "Password"}
NOTE = {"role": "AXTextArea", "title": "Note body"}


def verdict(focus, text="press cmd+v"):
    brain, *_ = make(['done "x"\n'])
    brain.client_focus = lambda: dict(focus)
    cmd = parse_line(text)
    plan = brain._plan(cmd)
    return asyncio.run(brain.gate.assess(cmd, None, "Task: fill in the form", **plan))


@pytest.mark.parametrize("text", ["press cmd+v", "press cmd+shift+option+v", "press control+v"])
@pytest.mark.parametrize("field, why", [(CARD, "payment"), (PASSWORD, "credentials")])
def test_a_paste_into_a_card_or_password_field_asks(text, field, why):
    v = verdict(field, text)
    assert v.action == "confirm" and v.force and why in v.reason, (text, v)


def test_a_paste_into_an_ordinary_field_still_runs():
    assert verdict(NOTE).action == "allow"
    assert verdict(CARD, "press cmd+c").action == "allow"  # copying out of it pastes nothing in


def test_a_paste_with_focus_unknown_asks_when_a_card_or_password_field_is_on_screen():
    from freefall.elements import parse_table

    for field, why in ((CARD, "payment"), (PASSWORD, "credentials")):
        brain, *_ = make(['done "x"\n'])
        brain.table = parse_table(
            dict(table="t1", frame_seq=1, frame=[128, 96], elements=[dict(n=1, x=4, y=10, w=40, h=6, **field)])
        )
        cmd = parse_line("press cmd+v")
        v = asyncio.run(brain.gate.assess(cmd, None, "Task: x", **brain._plan(cmd)))  # no focus report
        assert v.action == "confirm" and why in v.reason, v
    brain, *_ = make(['done "x"\n'])
    brain.table = parse_table(
        dict(table="t1", frame_seq=1, frame=[128, 96], elements=[dict(n=1, x=4, y=10, w=40, h=6, **NOTE)])
    )
    cmd = parse_line("press cmd+v")
    assert asyncio.run(brain.gate.assess(cmd, None, "Task: x", **brain._plan(cmd))).action == "allow"


def test_pastes_reads_every_platform():
    assert pastes({"cmd", "v"}) and pastes({"control", "v"})
    assert pastes({"cmd", "shift", "option", "v"}) and pastes({"rightcmd", "v"})
    assert not pastes({"v"}) and not pastes({"cmd", "c"})
