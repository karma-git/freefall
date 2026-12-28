"""A space or Return never reaches a focused button unasked.

`type #3 "Call me back"` was allowed while the client's fresh focus report
named a dialog's default button: an older client types through keys into
whatever has focus, so the space pressed the button (safari-009 under the
fault runs, mail-005 and multi-006 under the dialog race). Now, when the
client reports a button has focus, a typed space or line break, and a Space
or Return press, ask whatever the score, the fast path included.

Offline: FakeDecider risk 0, dry-run backend, no screen or key.
"""

from __future__ import annotations

import asyncio

import pytest

from brain_host import as_brain_host
from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.elements import parse_table
from freefall.safety.gate import REPORTED_FOCUS, SafetyGate, focused_button
from test_brain import make


@pytest.fixture(autouse=True)
def _host(monkeypatch):
    as_brain_host(monkeypatch, "macos")


FIELD = dict(n=3, role="AXTextField", title="Message", x=4, y=10, w=40, h=6)
DEFAULT = {"role": "AXButton", "title": "OK", "context": "Keep this display arrangement?"}


def line(text):
    table = parse_table(dict(table="t1", frame_seq=1, frame=[128, 96], elements=[dict(FIELD)]))
    return parse_line(text, elements=table)


def verdict(text, targets=()):
    gate = SafetyGate(FakeDecider({"risk": 0}), platform="macos")
    return asyncio.run(gate.assess(line(text), None, "Task: reply to Jo", targets=list(targets), screen=[FIELD]))


def test_typing_a_space_with_a_button_reported_focused_asks():
    reported = {**DEFAULT, REPORTED_FOCUS: True}
    for text in ('type #3 "Call me back"', 'type "Call me back"'):
        v = verdict(text, [reported])
        assert v.action == "confirm" and "where a space or Return presses it" in v.reason, (text, v)
        assert not v.fast


def test_one_word_or_a_field_reported_focused_still_runs():
    reported = {**DEFAULT, REPORTED_FOCUS: True}
    # No space: nothing pressed.
    assert verdict('type #3 "Jo"', [reported]).action == "allow"
    # The client reports the field itself.
    assert verdict('type #3 "Call me back"', [{**FIELD, REPORTED_FOCUS: True}]).action == "allow"
    # A Space or Return press: the reported button is its target, and its name
    # decides ("OK" here; Delete or Send ask by their words).
    assert verdict("press return", [reported]).action == "allow"
    # A planned button (not a report) is left to the score and the other floors.
    assert verdict('type #3 "Call me back"', [DEFAULT]).action == "allow"


def test_focused_button_reads_every_client():
    for role in ("AXButton", "button", "push button"):
        assert focused_button([{"role": role, "title": "OK"}])
    assert focused_button([{"role": "AXTextField"}]) == "" and focused_button([]) == ""


def test_the_brain_passes_a_fresh_report_of_a_focused_button():
    brain, *_ = make(['done "x"\n'])
    brain.table = parse_table(dict(table="t1", frame_seq=1, frame=[128, 96], elements=[dict(FIELD)]))
    brain.client_focus = lambda: dict(DEFAULT)
    plan = brain._plan(line('type #3 "Call me back"'))
    assert any(t.get(REPORTED_FOCUS) and t["title"] == "OK" for t in plan["targets"])
    # One word: no space reaches anything, nothing added.
    brain._client_stale = False
    plan = brain._plan(line('type #3 "Jo"'))
    assert not any(t.get(REPORTED_FOCUS) for t in plan["targets"])
