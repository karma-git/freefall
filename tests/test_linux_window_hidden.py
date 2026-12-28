"""Public #3401: on Linux the shared window is minimized right after a press that worked.

Xvfb with openbox and the GTK fixture: the press counted, the window went away, and the next turn got the
picture from before the press with "No visible screen change after press #3". The Linux client now reports
the hold (client.state frames_held) on the first capture that finds no window, a quarter second after the
press, so the next turn waits for a picture from after the window is back and never plans on the old one.
"""

import asyncio

import pytest

import brain_host
from test_frame_hold_recovery import acting_lock, clear  # noqa: F401
from test_frames_held import state
from test_server import until
from test_window_out_of_sight import AWAY, answer, picture, planner


@pytest.fixture(autouse=True)
def linux_brain(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "linux")


def test_a_window_minimized_after_a_press_holds_the_next_turn_until_it_is_back():
    async def run():
        async with client_linux() as (ws, s):
            asked = []
            work = asyncio.create_task(planner(s, asked=asked).run("press the button"))
            command = (await until(ws, "computer.commands"))["cmds"][0]
            assert command["line"] == "click 10 10" and command["frame_seq"] == 17
            await answer(ws, command)  # the press worked
            await state(ws, frames_held=AWAY, frames_held_since=1.0)  # minimized: no frame from here on
            await asyncio.sleep(2.5)  # past the settle wait after the press
            assert len(asked) == 1, asked  # no turn on the picture from before the press
            assert not work.done(), work.result()
            await clear(ws, s)  # back: the client clears the hold before its next frame
            await picture(ws, 18, "black")  # the press shows
            command = (await until(ws, "computer.commands"))["cmds"][0]
            assert command["frame_seq"] == 18  # planned on the picture from after the window is back
            assert len(asked) == 2
            assert "No visible screen change" not in asked[1]
            assert "stopped sending the screen after click 10 10" in asked[1]
            await answer(ws, command)
            await picture(ws, 19)
            await answer(ws, (await until(ws, "computer.commands"))["cmds"][0])
            assert (await asyncio.wait_for(work, 5)).status == "done"

    asyncio.run(run())


def test_a_window_that_stays_minimized_ends_the_task_with_the_reason():
    async def run():
        async with client_linux() as (ws, s):
            work = asyncio.create_task(planner(s, limit=0.5).run("press the button"))
            command = (await until(ws, "computer.commands"))["cmds"][0]
            await answer(ws, command)
            await state(ws, frames_held=AWAY)
            result = await asyncio.wait_for(work, 8)
            assert result.status == "error" and AWAY in result.error

    asyncio.run(run())


def client_linux():
    from test_server import client

    return client("background", target_app="FixtureApp", platform="linux")
