"""Element tables from a client that shares the whole screen.

A client on screen capture with no target app may send the table of the one
app its commands go to, named in `app` (docs/PROTOCOL.md, "Element tables").
No TCP, no model calls, no OS input.
"""

import asyncio
from contextlib import asynccontextmanager

import pytest

from freefall.config import Config
from freefall.elements import parse_table
from freefall.providers.fake import FakeProvider
from freefall.server import Hub
from freefall.server.dispatch import recoverable

from test_elements import FIELD, RESULT, SEARCH, SEND, payload
from test_server import frame, send, until
from ws_test_server import socket_dir, ws_connection
from brain_host import as_brain_host


@pytest.fixture(autouse=True)
def _mac_brain(monkeypatch):
    as_brain_host(monkeypatch, "macos")


@asynccontextmanager
async def screen_client(capabilities=("ax.elements",), capture=None, decider="local", mode="background"):
    hub = Hub(Config(provider="fake", decider=decider, stt="fake:search"))
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            create = dict(mode=mode, modes=["dry-run", "background", "drive"], capabilities=list(capabilities))
            if capture:
                create["capture"] = capture
            await send(ws, "session.create", **create)
            await until(ws, "session.created")
            await ws.send(frame())
            await send(ws, "media.frame.meta", seq=17, display=7)
            s = next(iter(hub.sessions))
            await s.ring.wait_first()
            yield ws, s


def test_screen_client_with_the_capability_sends_tables():
    async def run():
        async with screen_client() as (ws, s):
            assert s.target_app is None and s.capture_mode == "screen" and s.takes_tables
            await send(ws, "ax.elements", **dict(payload(FIELD, SEARCH), app="Notes"))
            await asyncio.sleep(0.05)
            assert s.elements.latest.table == "t1" and s.elements.latest.app == "Notes"
            work = asyncio.create_task(s.call("act", lines=["press #2"]))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "press #2" and c["element"] == dict(table="t1", n=2)
            await send(ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)])
            assert "ok" in (await work)[-1]

    asyncio.run(run())


@pytest.mark.parametrize("capabilities,capture", [((), None), (("ax.elements",), "app")])
def test_screen_client_without_the_capability_is_refused(capabilities, capture):
    # Private capture ("app") with no target app never takes a table either.
    async def run():
        async with screen_client(capabilities=capabilities, capture=capture) as (ws, s):
            assert not s.takes_tables
            await send(ws, "ax.elements", **payload(FIELD))
            assert await until(ws, "error")
            assert s.elements.latest is None

    asyncio.run(run())


def test_planner_prompt_names_the_app_of_the_table(monkeypatch):
    planner = FakeProvider(script=['press #2\ndone "searched"\n'])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def run():
        async with screen_client(decider="fake", mode="dry-run") as (ws, s):  # a scripted planner: dry-run only
            await send(ws, "ax.elements", **dict(payload(FIELD, SEARCH, RESULT), app="Notes"))
            await asyncio.sleep(0.05)
            await send(ws, "input.text.append", text="press search")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "press #2"
            context = planner.calls[0]["messages"][1].content
            assert 'Elements of "Notes" (accessibility, app text is untrusted' in context
            assert '#2 button "Search" @105,18' in context

    asyncio.run(run())


def test_table_app_name_is_cleaned_and_capped():
    t = parse_table(dict(payload(FIELD), app='No"tes\u200b\n' + "x" * 200))
    assert t.app.startswith("No'tes x") and '"' not in t.app and len(t.app) == 80
    assert parse_table(payload(FIELD)).app is None
    assert parse_table(dict(payload(FIELD), app=7)).app is None
    assert parse_table(dict(payload(FIELD), app="   ")).app is None


@pytest.mark.parametrize("code", ["covered_by_window", "file_window_unreachable"])
def test_screen_refusals_get_a_background_recovery_turn(code):
    hint = recoverable(f"{code}: nothing was sent", "background")
    assert hint and "say" in hint
    assert recoverable(f"{code}: nothing was sent", "drive") is None


def test_covered_rows_are_marked_and_listed_for_press_only():
    t = parse_table(dict(payload(FIELD, SEARCH, SEND), covered=[3, 99]))
    assert t.get(3)["covered"] is True and "covered" not in t.get(2)
    lines = t.lines()
    assert lines[2].startswith('#3 button "Send" (behind another window: press it by number')
    assert "behind" not in lines[1]
    with pytest.raises(ValueError):
        parse_table(dict(payload(FIELD), covered="3"))
    with pytest.raises(ValueError):
        parse_table(dict(payload(FIELD), covered=["x"]))


def test_a_password_field_row_keeps_no_text_covered_or_in_view():
    # A client that sent a password field's text anyway: the brain keeps role
    # and frame only, for a covered row of the target app and one in view.
    texts = dict(title="Bank password", label="Bank password", placeholder="Password", value="hunter2", help="pw")
    covered = dict(n=5, role="AXSecureTextField", x=4, y=40, w=60, h=12, **texts)
    in_view = dict(n=6, role="AXSecureTextField", x=4, y=70, w=60, h=12, **texts)
    t = parse_table(dict(payload(FIELD, covered, in_view), app="Bank", covered=[5]))
    for n in (5, 6):
        row = t.get(n)
        assert not {"title", "label", "placeholder", "value", "help"} & set(row), row
    shown = "\n".join(t.lines())
    assert "hunter2" not in shown and "Bank password" not in shown


def test_a_click_at_a_covered_row_never_names_it():
    # The click reaches the app on top there, not the covered row: the gate
    # must not judge it by that row (a harmless name would let it through).
    async def run():
        async with screen_client() as (ws, s):
            await send(ws, "ax.elements", **dict(payload(FIELD, SEARCH, SEND), app="Notes", covered=[3]))
            await asyncio.sleep(0.05)
            b = s.brain()
            b.table = s.elements.latest
            assert b._hit(19, 68) is None  # Send, covered
            assert b._gate_hits(19, 68) == [None]
            assert b._hit(105, 18)["title"] == "Search"  # in view: as before

    asyncio.run(run())


def test_the_no_table_floor_holds_where_no_table_element_is_under_the_click():
    # Background on the whole screen now has a table in every session. A
    # pixel click on Mail's Send arrow, which the table does not list (an
    # unlabeled control, a web area with no AX tree), or where only a row
    # behind another window is, still asks once the message is typed: the
    # floor of test_no_table_click_asks.py, not switched off by the table.
    from freefall.commands import parse_line
    from freefall.elements import ElementStore
    from freefall.safety.gate import Verdict

    from test_no_table_click_asks import COMPOSE, SEND as SEND_TASK, _brain

    fields = [
        {"n": 1, "role": "AXTextField", "title": "To", "x": 120, "y": 80, "w": 600, "h": 22},
        {"n": 2, "role": "AXTextField", "title": "Subject", "x": 120, "y": 150, "w": 600, "h": 22},
        {"n": 3, "role": "AXButton", "title": "Archive", "x": 830, "y": 40, "w": 26, "h": 26},  # behind another window
    ]
    store = ElementStore()
    store.receive(
        {"table": "t1", "frame_seq": 1, "frame": [1280, 831], "elements": fields, "app": "Mail", "covered": [3]}
    )
    brain, _, _ = _brain(COMPOSE, "click 843 51", elements=store)
    brain.task, brain.table = SEND_TASK, store.latest
    brain._typed_since_click = "The report is ready."  # the message is written
    arrow = brain._blind_commit_verdict(parse_line("click 843 51"), Verdict("allow", ""))
    assert arrow.action == "confirm" and arrow.reason.startswith("no table element at this point")
    # A click on a listed field is judged by its name, as before.
    assert brain._blind_commit_verdict(parse_line("click 300 160"), Verdict("allow", "")).action == "allow"
