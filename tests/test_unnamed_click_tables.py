"""Whole-screen tables name clicks for the gate in Drive, Background and dry-run.

A client sharing the whole screen sends the table of the app its commands go
to (test_screen_tables.py). The gate judges a pixel click by the element
under it, so a click on a named control is judged by that name, and the
unnamed point floor (test_unnamed_click_asks.py) asks only where no element
in view with a name of its own is under the point: beside every element, on
an unnamed one, or on a row behind another window (a system prompt over the
app included: the client marks or drops those rows).

No TCP, no model calls, no OS input: the test plays the client.
"""

import asyncio
import json

import pytest

import freefall.server.session as session_mod
from freefall.brain.loop import UNNAMED_POINT
from freefall.decide.local import LocalDecider

from test_elements import payload
from test_server import client as app_client
from test_server import send

BOLD = dict(n=1, role="AXButton", title="Bold", x=4, y=10, w=30, h=16)
ICON = dict(n=2, role="AXButton", x=40, y=10, w=16, h=16, ancestor="Toolbar")
DELETE = dict(n=3, role="AXButton", title="Delete", x=4, y=60, w=30, h=16)
ALLOW = dict(n=4, role="AXButton", title="Open", x=70, y=60, w=40, h=16)  # under a prompt: the client marks it
# A wide row whose right half is under a permission prompt: the client marks
# the whole row covered (ScreenTableFilter.uncovered checks the frame, not
# only the centre), so a click on the prompt part is never named by the row.
ROW = dict(n=5, role="AXRow", title="Inbox item", x=0, y=30, w=128, h=12)
TABLE = dict(payload(BOLD, ICON, DELETE, ALLOW, ROW), app="TextEdit", covered=[4, 5])


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.setattr(session_mod, "get_decider", lambda spec, cfg=None: LocalDecider())


async def _mode(ws, s, mode):
    await send(ws, "client.state", drive_consent=True)
    await send(ws, "bad")
    await _next(ws, "error")  # the state above has landed
    if mode != "dry-run":
        await s.call("set_mode", mode=mode)


async def _next(ws, *kinds):
    async with asyncio.timeout(3):
        while True:
            event = json.loads(await ws.recv())
            if event["type"] in kinds:
                return event["type"], event["data"]


async def _act(ws, s, line, mode):
    """'ran', 'asked' (refused when asked) or 'would ask' (dry-run)."""
    work = asyncio.create_task(s.call("act", lines=[line]))
    kind, data = await _next(ws, "confirm.request", "computer.commands")
    if mode == "dry-run":
        # Nothing is asked in dry-run: the line goes to the client as a
        # preview and the result says whether it would ask.
        assert kind == "computer.commands"
        c = data["cmds"][0]
        await send(ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)])
        return "would ask" if "would ask" in (await work)[-1] else "ran"
    if kind == "confirm.request":
        await send(ws, "confirm.reply", confirm_id=data["confirm_id"], approved=False)
        assert "denied" in (await work)[-1]
        return "asked"
    c = data["cmds"][0]
    await send(ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)])
    assert "ok" in (await work)[-1]
    return "ran"


@pytest.mark.parametrize("mode", ["drive", "background", "dry-run"])
def test_every_whole_screen_mode_takes_the_table_and_judges_clicks_by_it(mode):
    asks = "would ask" if mode == "dry-run" else "asked"

    async def run():
        async with app_client(capabilities=["ax.elements"]) as (ws, s):
            await _mode(ws, s, mode)
            await send(ws, "ax.elements", **TABLE)
            await asyncio.sleep(0.05)
            assert s.takes_tables and s.brain().cfg.whole_screen and s.brain().elements is s.elements
            s.confirmations = False  # the unnamed point floor holds with confirmations off
            assert await _act(ws, s, "click 19 18", mode) == "ran"  # Bold, by its name
            assert await _act(ws, s, "click 120 90", mode) == asks  # no element there
            assert await _act(ws, s, "click 48 18", mode) == asks  # an icon with no name of its own
            assert await _act(ws, s, "click 90 68", mode) == asks  # a row behind another window
            assert await _act(ws, s, "click 110 36", mode) == asks  # the prompt over half of a wide row
            assert await _act(ws, s, "click 20 36", mode) == asks  # that row's own half: press it by number
            s.confirmations = True
            assert await _act(ws, s, "click 19 68", mode) == asks  # Delete, by its name

    asyncio.run(run())


def test_the_gate_reads_the_name_under_the_click():
    async def run():
        async with app_client(capabilities=["ax.elements"]) as (ws, s):
            await _mode(ws, s, "drive")
            await send(ws, "ax.elements", **TABLE)
            await asyncio.sleep(0.05)
            b = s.brain()
            b.table = s.elements.latest
            from freefall.commands import parse_line

            plan = b._plan(parse_line("click 19 18", width=128, height=96))
            assert plan["blind"] == "" and plan["targets"][0]["title"] == "Bold"
            for line in ("click 120 90", "click 48 18", "click 90 68"):
                assert b._plan(parse_line(line, width=128, height=96))["blind"] == UNNAMED_POINT, line

    asyncio.run(run())
