"""A label's own text names the point it sits at, when no floor would ask.

Finder's sidebar and file rows and System Settings' sidebar list their words
as a static text's or a name field's value, with no title. With the whole
screen shared, a click on one used to ask as an unnamed point
(test_unnamed_click_asks.py). Now the value names the point (Brain._value_name)
only after it clears the name floors, a stricter list of words that grant,
commit or confirm, and money; so must the dialog around it and every element
in view around the point. Never in a system prompt or a privacy pane. Text
areas, an app with no listed element (an editor without accessibility) and
the Dock keep asking.

No model calls and no OS input: a scripted planner, the offline LocalDecider,
the dry-run backend, and a test client.
"""

import asyncio

import brain_host
import pytest

import freefall.server.session as session_mod
from freefall.brain.loop import UNNAMED_POINT
from freefall.commands import parse_line
from freefall.decide.local import LocalDecider
from freefall.elements import ElementStore

from test_elements import payload
from test_unnamed_click_asks import TASK, _brain, _downs
from test_unnamed_click_tables import _act, _mode
from test_server import client as app_client
from test_server import send

# Finder: a sidebar label and a file row's name field, both value only.
DOCUMENTS = dict(n=1, role="AXStaticText", value="Documents", x=300, y=340, w=60, h=20)
BUDGET = dict(n=2, role="AXTextField", value="budget.csv", x=440, y=200, w=80, h=18)


@pytest.fixture(autouse=True)
def _mac_brain(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")


def _store(*els, app=None):
    store = ElementStore()
    data = dict(table="t1", frame_seq=1, frame=[1280, 831], elements=[dict(e) for e in els])
    if app:
        data["app"] = app
    store.receive(data)
    return store


def _asked(asked):
    """The lines that asked. With confirmations off an ask is forced: the
    reason shown may be the decider's score, not the unnamed point."""
    return [line for line, _ in asked]


def _run(line, *els, app=None, confirmations=False, task=TASK):
    brain, backend, asked = _brain(f'{line}\ndone "ok"\n', confirmations=confirmations, elements=_store(*els, app=app))
    asyncio.run(brain.run(task))
    return backend, asked


@pytest.mark.parametrize(
    "line, els",
    [
        ("click 320 350", [DOCUMENTS]),
        ("double 470 209", [BUDGET]),
        ("drag 470 209 320 350", [DOCUMENTS, BUDGET]),
    ],
    ids=["sidebar-label", "file-name-field", "drag-onto-sidebar-label"],
)
def test_a_value_that_clears_every_floor_names_the_point(line, els):
    backend, asked = _run(line, *els, app="Finder")
    assert asked == []
    assert _downs(backend) >= 1


def test_with_confirmations_on_the_value_ends_only_the_unnamed_point_ask():
    # The gate still scores the click as it did before; only the forced
    # unnamed-point ask is gone.
    backend, asked = _run("click 320 350", DOCUMENTS, app="Finder", confirmations=True)
    assert not [r for _, r in asked if UNNAMED_POINT in r]


RISKY = [
    "Delete",
    "Send",
    "Forward",
    "Allow",
    "Always Allow",
    "Pay",
    "Buy now",
    "Move to Trash",
    "Sign in",
    "Install",
    "OK",
    "Confirm",
    "Submit",
    "Password",
    "$4.99",
    "Empty Trash",
    "Supprimer",
    "Privacy & Security",
]


@pytest.mark.parametrize("role", ["AXStaticText", "AXTextField"])
@pytest.mark.parametrize("value", RISKY)
@pytest.mark.parametrize("confirmations", [True, False], ids=["confirmations-on", "confirmations-off"])
def test_a_value_that_names_a_risky_action_still_asks(role, value, confirmations):
    label = dict(n=1, role=role, value=value, x=300, y=340, w=60, h=20)
    backend, asked = _run("click 320 350", label, app="Finder", confirmations=confirmations)
    assert _asked(asked) == ["click 320 350"]
    assert _downs(backend) == 0


def test_a_label_inside_a_risky_button_still_asks():
    button = dict(n=3, role="AXButton", title="Delete", x=280, y=330, w=120, h=40)
    backend, asked = _run("click 320 350", button, DOCUMENTS, app="Finder")
    assert _asked(asked) == ["click 320 350"]
    assert _downs(backend) == 0


def test_a_label_in_a_risky_dialog_still_asks():
    label = dict(DOCUMENTS, value="Report 12", dialog='Delete "Report 12"? This cannot be undone.')
    backend, asked = _run("click 320 350", label, app="Finder")
    assert _asked(asked) == ["click 320 350"]


@pytest.mark.parametrize(
    "value",
    ["x" * 81, "   "],
    ids=["too-long", "blank"],
)
def test_only_a_short_single_line_value_names(value):
    backend, asked = _run("click 320 350", dict(DOCUMENTS, value=value), app="Finder")
    assert _asked(asked) == ["click 320 350"]


def test_a_password_field_never_names_by_value():
    field = dict(BUDGET, role="AXSecureTextField")
    backend, asked = _run("click 470 209", field, app="Finder")
    assert _asked(asked) == ["click 470 209"]


@pytest.mark.parametrize(
    "role",
    ["AXTextArea", "AXButton", "AXImage", "AXRow", "AXCell", "AXGroup"],
)
def test_other_roles_with_only_a_value_keep_asking(role):
    el = dict(DOCUMENTS, role=role, value="Documents")
    backend, asked = _run("click 320 350", el, app="Finder")
    assert _asked(asked) == ["click 320 350"]


def test_an_editor_with_no_listed_element_keeps_asking():
    # VS Code without renderer accessibility: only the window's zoom button.
    zoom = dict(
        n=1, role="AXButton", title="this button also has an action to zoom the window", x=150, y=30, w=26, h=22
    )
    backend, asked = _run("double 252 128", zoom, app="Code")
    assert _asked(asked) == ["double 252 128"]


def test_a_text_area_with_a_value_keeps_asking():
    area = dict(n=1, role="AXTextArea", value="def main():\n    pass", x=100, y=100, w=800, h=600)
    backend, asked = _run("double 290 144", area, app="TextEdit")
    assert _asked(asked) == ["double 290 144"]


def test_the_dock_keeps_asking():
    # The Dock is not in Finder's table: a click on it is at no listed element.
    backend, asked = _run("click 26 354", DOCUMENTS, app="Finder")
    assert _asked(asked) == ["click 26 354"]


def test_a_system_prompt_never_names_by_value():
    backend, asked = _run("click 320 350", DOCUMENTS, app="UserNotificationCenter")
    assert _asked(asked) == ["click 320 350"]


def test_a_privacy_pane_never_names_by_value():
    pane = dict(n=2, role="AXStaticText", value="Privacy & Security", x=600, y=100, w=200, h=20)
    app_label = dict(DOCUMENTS, value="Freefall")
    backend, asked = _run("click 320 350", app_label, pane, app="System Settings")
    assert _asked(asked) == ["click 320 350"]


def test_a_settings_sidebar_label_outside_privacy_names_by_value():
    label = dict(DOCUMENTS, value="Desktop & Dock")
    backend, asked = _run("click 320 350", label, app="System Settings")
    assert asked == []


# The whole-screen modes, as the client sends the table (128x96 frame).
SIDEBAR = dict(n=1, role="AXStaticText", value="Documents", x=4, y=10, w=40, h=12)
NAMEFIELD = dict(n=2, role="AXTextField", value="budget.csv", x=50, y=10, w=40, h=12)
TRASH = dict(n=3, role="AXStaticText", value="Delete", x=4, y=40, w=40, h=12)
ALLOWLBL = dict(n=4, role="AXStaticText", value="Allow", x=50, y=40, w=40, h=12)
FINDER = dict(payload(SIDEBAR, NAMEFIELD, TRASH, ALLOWLBL), app="Finder")


@pytest.fixture
def _local(monkeypatch):
    monkeypatch.setattr(session_mod, "get_decider", lambda spec, cfg=None: LocalDecider())


@pytest.mark.usefixtures("_local")
@pytest.mark.parametrize("mode", ["drive", "background", "dry-run"])
def test_every_whole_screen_mode_names_points_by_a_value_that_clears_the_floors(mode):
    asks = "would ask" if mode == "dry-run" else "asked"

    async def run():
        async with app_client(capabilities=["ax.elements"]) as (ws, s):
            await _mode(ws, s, mode)
            await send(ws, "ax.elements", **FINDER)
            await asyncio.sleep(0.05)
            s.confirmations = False
            assert await _act(ws, s, "click 24 16", mode) == "ran"  # Documents
            assert await _act(ws, s, "click 70 16", mode) == "ran"  # budget.csv
            assert await _act(ws, s, "click 24 46", mode) == asks  # a label that reads Delete
            assert await _act(ws, s, "click 70 46", mode) == asks  # a label that reads Allow
            assert await _act(ws, s, "click 120 90", mode) == asks  # no element there

    asyncio.run(run())


@pytest.mark.usefixtures("_local")
def test_the_gate_still_judges_the_element_as_listed():
    async def run():
        async with app_client(capabilities=["ax.elements"]) as (ws, s):
            await _mode(ws, s, "drive")
            await send(ws, "ax.elements", **FINDER)
            await asyncio.sleep(0.05)
            b = s.brain()
            b.table = s.elements.latest
            plan = b._plan(parse_line("click 24 16", width=128, height=96))
            assert plan["blind"] == ""
            # The target is the table's own element, with no title added.
            assert plan["targets"][0]["value"] == "Documents" and "title" not in plan["targets"][0]

    asyncio.run(run())
