"""A click the turn's table cannot name, named by a table read for a later frame.

In bench b4s2 (Drive, the whole screen shared), the client read a turn's
table 180 ms after a click on System Settings' sidebar, while Settings was
still switching panes: the row just clicked was missing (settings-003:
Desktop & Dock; settings-002: Wi-Fi), and so was a sheet's Cancel button
read 400 ms after the click that opened the sheet. The planner's next click
on that row or button came seconds later and asked as an unnamed point,
although every later table named it. Now the brain also reads the client's
newest table when it was read for a later frame of the same size
(Brain._late_name): its element names the point when its own name, or its
value, clears the same floors a value does (test_value_named_point.py), and
the gate judges the line by that element too. A late Delete, Sign in or
Allow keeps asking, and so does any point the newest table cannot name.

Fixtures: tests/fixtures/settings_late_tables.json, rebuilt from the prompt
lines of those runs (centres as logged, sizes estimated). No model calls and
no OS input.
"""

import asyncio
import json
from pathlib import Path

import brain_host
import pytest

from freefall.brain.loop import UNNAMED_POINT
from freefall.commands import parse_line
from freefall.elements import ElementStore

from test_unnamed_click_asks import _brain

# UTF-8 on every OS: the rows hold "Wi‑Fi" (a non-breaking hyphen), which a
# Windows locale (cp1252) reads as "Wiâ€‘Fi", and its "€" makes the value
# read like a price.
FIXTURES = json.loads((Path(__file__).parent / "fixtures" / "settings_late_tables.json").read_text(encoding="utf-8"))
W, H = FIXTURES["frame"]
CASES = ["settings-003", "settings-002-sidebar", "settings-002-sheet"]


@pytest.fixture(autouse=True)
def _mac_brain(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")


def _tables(turn, newer, *, newer_seq=2, newer_frame=None, newer_app="System Settings"):
    store = ElementStore()
    store.receive(dict(table="t1", frame_seq=1, frame=[W, H], elements=turn, app="System Settings"))
    first = store.latest
    if newer is not None:
        store.receive(dict(table="t2", frame_seq=newer_seq, frame=newer_frame or [W, H], elements=newer, app=newer_app))
    return store, first


def _plan(line, turn, newer, *, confirmations=False, **kw):
    store, first = _tables(turn, newer, **kw)
    brain, _, _ = _brain('done "ok"\n', confirmations=confirmations, elements=store)
    brain.table = first
    brain._table_for = 1
    brain.task = "Turn on automatically hide and show the Dock"
    cmd = parse_line(line, width=W, height=H)
    return brain, cmd, brain._plan(cmd)


def _click(case):
    x, y = FIXTURES[case]["click"]
    return f"click {x} {y}"


@pytest.mark.parametrize("case", CASES)
def test_the_turns_table_alone_leaves_the_point_unnamed(case):
    c = FIXTURES[case]
    _, _, plan = _plan(_click(case), c["turn"], None)
    assert plan["blind"] == UNNAMED_POINT


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("confirmations", [True, False], ids=["confirmations-on", "confirmations-off"])
def test_a_later_table_names_the_row_or_button_the_turns_table_missed(case, confirmations):
    c = FIXTURES[case]
    brain, cmd, plan = _plan(_click(case), c["turn"], c["newer"], confirmations=confirmations)
    assert plan["blind"] == ""
    names = [t.get("title") or t.get("id") or t.get("value") for t in plan["targets"]]
    assert any(
        n in ("Cancel", "com.apple.Desktop-Settings.extension", "com.apple.wifi-settings-extension") for n in names
    )
    if not confirmations:
        frame = brain.ring.newest()
        verdict = asyncio.run(brain.gate.assess(cmd, frame, brain.task, **plan))
        # No forced ask: with confirmations off the gate lets an unforced
        # confirm through (a decider score alone follows the switch).
        assert verdict.action != "deny" and not verdict.force, verdict


RISKY_LATE = [
    dict(role="AXButton", title="Delete"),
    dict(role="AXButton", title="Sign in…", layer="sheet"),
    dict(role="AXButton", title="Allow"),
    dict(role="AXButton", title="Pay now"),
    dict(role="AXStaticText", value="Move to Trash"),
    dict(role="AXButton", ancestor="Sidebar"),  # no name of its own
]


@pytest.mark.parametrize("late", RISKY_LATE, ids=lambda e: e.get("title") or e.get("value") or "unnamed")
def test_a_risky_or_unnamed_element_in_the_later_table_keeps_the_ask(late):
    c = FIXTURES["settings-002-sheet"]
    x, y = c["click"]
    newer = [dict(e, n=e["n"] + 1) for e in c["turn"]]
    newer.insert(0, dict(late, n=1, x=x - 30, y=y - 12, w=60, h=24))
    _, _, plan = _plan(_click("settings-002-sheet"), c["turn"], newer)
    assert plan["blind"] == UNNAMED_POINT
    # The gate also judges the line by what the later table has there.
    assert any(t.get("x") == x - 30 and t.get("y") == y - 12 for t in plan["targets"])


def test_a_later_table_of_another_frame_size_is_not_read():
    c = FIXTURES["settings-003"]
    _, _, plan = _plan(_click("settings-003"), c["turn"], c["newer"], newer_frame=[W // 2, H // 2])
    assert plan["blind"] == UNNAMED_POINT


def test_a_table_for_the_same_or_an_older_frame_is_not_later():
    c = FIXTURES["settings-003"]
    _, _, plan = _plan(_click("settings-003"), c["turn"], c["newer"], newer_seq=1)
    assert plan["blind"] == UNNAMED_POINT


def test_a_later_table_of_a_system_prompt_never_names():
    c = FIXTURES["settings-002-sheet"]
    _, _, plan = _plan(_click("settings-002-sheet"), c["turn"], c["newer"], newer_app="UserNotificationCenter")
    assert plan["blind"] == UNNAMED_POINT


def test_a_point_the_later_table_has_nothing_at_keeps_asking():
    c = FIXTURES["settings-003"]
    _, _, plan = _plan("click 1200 780", c["turn"], c["newer"])
    assert plan["blind"] == UNNAMED_POINT


def test_without_the_whole_screen_nothing_changes():
    c = FIXTURES["settings-003"]
    store, first = _tables(c["turn"], c["newer"])
    brain, _, _ = _brain('done "ok"\n', whole_screen=False, elements=store)
    brain.table = first
    brain._table_for = 1
    plan = brain._plan(parse_line(_click("settings-003"), width=W, height=H))
    assert plan["blind"] == ""
    assert plan["targets"] == []  # the turn's table has nothing there; no later element is added
