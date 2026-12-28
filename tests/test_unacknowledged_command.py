"""A command the app never acknowledges is unknown, not failed.

The line went out and no `computer.command.results` came back: the click may
have happened. Reporting "failed" invites the planner to repeat an action that
already ran, so the status says it may have run and the run stops for the user.
"""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from freefall.config import Config
from freefall.server.session import Session
from freefall.types import Frame


@asynccontextmanager
async def session():
    s = Session(Config(provider="fake", decider="fake"), ws=object())
    s.emit = AsyncMock()
    s.modes = {"dry-run", "background", "drive"}
    s.mode = "drive"
    s.consent = True
    s.ring.push(Frame(b"\xff\xd8jpeg", 64, 40, s.clock.now()))
    try:
        yield s
    finally:
        await s.close()


@pytest.mark.parametrize(
    ("reply", "status"),
    [
        (None, "sent, no acknowledgement: it may have run"),
        ({"ok": False, "error": "refused by the app"}, "error: refused by the app"),
        ("junk", "error: refused by the app"),
    ],
)
@pytest.mark.usefixtures("unnamed_points_run")
def test_a_click_reports_what_the_app_said(reply, status):
    async def run():
        async with session() as s:

            async def request(*args, **kwargs):
                return reply

            s.request = request
            return await s.call("act", lines=["click 10 10"])

    out = asyncio.run(run())
    assert out == [f"click 10 10 ({status})"]


@pytest.mark.usefixtures("unnamed_points_run")
def test_an_unacknowledged_click_stops_the_run_and_says_it_may_have_run():
    async def run():
        async with session() as s:

            async def request(*args, **kwargs):
                return None

            s.request = request
            out = await s.call("act", lines=["click 10 10", "click 20 20"])
            return out, s

    out, s = asyncio.run(run())
    assert out[0] == "click 10 10 (sent, no acknowledgement: it may have run)"
    # The second line never goes out: an action that may have happened ends
    # the run instead of stacking another one on top of it.
    assert len(out) == 1
