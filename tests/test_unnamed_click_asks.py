"""With the whole screen shared, a click no element names asks.

The frame shows every app, so a pixel line can land on any app's Delete,
Forward, Send or Allow button. When no element of the table names the point
(no table at all, no element there, or one without a name), the line asks
whatever the decider scored and whatever the confirmations setting
(BrainConfig.whole_screen, loop.UNNAMED_POINT). A click on a named control
is judged by that name, as before. Private mode (one app's windows) and the
user's own Instant command at their pointer are unchanged.

No model calls and no OS input: a scripted planner, the offline LocalDecider,
the dry-run backend, and a test client.
"""

import asyncio

import brain_host
import pytest

import freefall.server.session as session_mod
from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig
from freefall.brain.loop import UNNAMED_POINT
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.decide.local import LocalDecider
from freefall.elements import ElementStore
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate, Verdict
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame

from test_server import client as app_client
from test_server import send, until

DISPLAY = DisplayGeometry(0, 0.0, 0.0, 1280.0, 831.0, 2.0)


@pytest.fixture(autouse=True)
def _mac_brain(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")


def _table(*els):
    store = ElementStore()
    store.receive(dict(table="t1", frame_seq=1, frame=[1280, 831], elements=[dict(e) for e in els]))
    return store


def _brain(script, *, whole_screen=True, confirmations=True, dry_run=False, elements=None):
    """A live brain with the offline decider; the user says no to every question."""
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DISPLAY, seq=1))
    backend = DryRunBackend()
    ks = KillSwitch()
    decider = LocalDecider()
    asked: list[tuple[str, str]] = []

    async def confirm(cmd, verdict: Verdict) -> bool:
        asked.append((cmd.as_written, verdict.reason))
        return False

    brain = Brain(
        provider=FakeProvider(script=[script], chunk=5),
        decider=decider,
        ring=ring,
        executor=Executor(backend, clock, ks),
        gate=SafetyGate(
            decider, live=not dry_run, confirm=confirm, confirmations=confirmations, mode="mutating", platform="macos"
        ),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(
            max_turns=1,
            dry_run=dry_run,
            app_response_timeout_s=0.01,
            early_done_threshold=None,
            whole_screen=whole_screen,
        ),
        printer=lambda msg: None,
        elements=elements,
    )
    return brain, backend, asked


def _downs(backend):
    return sum(e.kind == "mouse_down" for e in backend.posted)


def _unnamed(asked):
    return [line for line, reason in asked if UNNAMED_POINT in reason]


TASK = "Tidy up the inbox"


@pytest.mark.parametrize("confirmations", [True, False], ids=["confirmations-on", "confirmations-off"])
def test_the_repro_click_with_no_target_asks(confirmations):
    brain, backend, asked = _brain('click 120 110\ndone "ok"\n', confirmations=confirmations)
    asyncio.run(brain.run(TASK))
    assert _unnamed(asked) == ["click 120 110"]
    assert _downs(backend) == 0  # a no never reaches the screen


@pytest.mark.parametrize("line", ["click 120 110", "double 120 110", "rightclick 120 110", "drag 10 10 120 110"])
@pytest.mark.parametrize("confirmations", [True, False], ids=["confirmations-on", "confirmations-off"])
def test_every_pixel_line_that_fires_at_an_unnamed_point_asks(line, confirmations):
    brain, backend, asked = _brain(f'{line}\ndone "ok"\n', confirmations=confirmations)
    asyncio.run(brain.run(TASK))
    assert _unnamed(asked) == [line]
    assert _downs(backend) == 0


def test_a_mouse_release_at_an_unnamed_point_asks():
    brain, backend, asked = _brain('move 120 110\nhold mouse\nmove 300 300\nrelease mouse\ndone "ok"\n')
    asyncio.run(brain.run(TASK))
    assert _unnamed(asked) == ["release mouse"]


@pytest.mark.parametrize("name", ["Delete", "Forward", "Send", "Allow"])
@pytest.mark.parametrize("confirmations", [True, False], ids=["confirmations-on", "confirmations-off"])
def test_delete_forward_send_and_allow_by_pixel_ask(name, confirmations):
    # By pixel with nothing naming them (the reporter's Mail clicks, and
    # Allow on a system prompt, which is no app's table): never unasked.
    brain, backend, asked = _brain('click 120 110\ndone "ok"\n', confirmations=confirmations)
    asyncio.run(brain.run(f"Look at the message about {name.lower()}ing it later"))
    # It asks; a task whose words score high names that reason first.
    assert [line for line, _ in asked] == ["click 120 110"]
    assert _downs(backend) == 0
    brain, backend, asked = _brain('click 120 110\ndone "ok"\n', confirmations=confirmations)
    asyncio.run(brain.run("Clean up"))
    assert _unnamed(asked) == ["click 120 110"] and _downs(backend) == 0


@pytest.mark.parametrize("name", ["Delete", "Forward", "Send"])
def test_delete_forward_and_send_named_in_a_table_ask_by_their_name(name):
    button = dict(n=1, role="AXButton", title=name, x=100, y=100, w=40, h=20)
    brain, backend, asked = _brain('click 120 110\ndone "ok"\n', elements=_table(button))
    asyncio.run(brain.run(f"Look at the message about {name.lower()}ing it later"))
    assert [line for line, _ in asked] == ["click 120 110"] and not _unnamed(asked)
    assert _downs(backend) == 0


@pytest.mark.parametrize("confirmations", [True, False], ids=["confirmations-on", "confirmations-off"])
def test_a_click_on_a_named_benign_control_still_runs(confirmations):
    bold = dict(n=1, role="AXButton", title="Bold", x=100, y=100, w=40, h=20)
    brain, backend, asked = _brain('click 120 110\ndone "ok"\n', confirmations=confirmations, elements=_table(bold))
    asyncio.run(brain.run("Make the selected word bold"))
    assert asked == []
    assert _downs(backend) == 1


def test_a_point_beside_every_element_or_on_an_unnamed_one_asks():
    bold = dict(n=1, role="AXButton", title="Bold", x=100, y=100, w=40, h=20)
    icon = dict(n=2, role="AXButton", x=200, y=100, w=20, h=20, ancestor="Toolbar")
    brain, backend, asked = _brain('click 600 600\nclick 210 110\ndone "ok"\n', elements=_table(bold, icon))
    asyncio.run(brain.run("Make the selected word bold"))
    assert _unnamed(asked) == ["click 600 600"]  # the user said no: the turn stopped there
    brain, backend, asked = _brain('click 210 110\ndone "ok"\n', elements=_table(bold, icon))
    asyncio.run(brain.run("Make the selected word bold"))
    assert _unnamed(asked) == ["click 210 110"]  # an ancestor's name is not the button's


def test_dry_run_reports_it_would_ask():
    brain, backend, asked = _brain('click 120 110\ndone "ok"\n', dry_run=True)
    asyncio.run(brain.run(TASK))
    assert any(UNNAMED_POINT in t.extra.get("reason", "") or t.extra.get("verdict") == "confirm" for t in brain.timings)
    assert any("would ask" in c for c in brain.confirmed)


def test_lines_that_fire_nowhere_and_brains_off_the_whole_screen_are_unchanged():
    brain, backend, asked = _brain('move 120 110\nscroll 120 110 0 100\npress tab\ndone "ok"\n')
    asyncio.run(brain.run(TASK))
    assert _unnamed(asked) == []
    # Not whole screen (Private mode, a local session): as before.
    brain, backend, asked = _brain('click 120 110\ndone "ok"\n', whole_screen=False)
    asyncio.run(brain.run(TASK))
    assert asked == [] and _downs(backend) == 1


# The session sets the floor for every app client sharing the whole screen.


def _use_local(monkeypatch):
    monkeypatch.setattr(session_mod, "get_decider", lambda spec, cfg=None: LocalDecider())


@pytest.mark.parametrize("mode", ["drive", "background", "dry-run"])
def test_whole_screen_sessions_ask_for_a_direct_unnamed_click(mode, monkeypatch):
    _use_local(monkeypatch)

    async def run():
        async with app_client() as (ws, s):
            await send(ws, "client.state", drive_consent=True)
            await send(ws, "bad")
            await until(ws, "error")  # the state above has landed
            await s.call("set_mode", mode=mode)
            assert s.brain().cfg.whole_screen
            s.confirmations = False  # the floor holds with confirmations off too
            work = asyncio.create_task(s.call("act", lines=["click 120 90"]))
            if mode == "dry-run":
                assert "would ask" in (await work)[-1]
                return
            q = await until(ws, "confirm.request")  # fails if computer.commands went out first
            assert "click 120 90" in q["summary"]
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            assert "denied" in (await work)[-1]

    asyncio.run(run())


def test_private_mode_and_instant_do_not_set_the_floor(monkeypatch):
    _use_local(monkeypatch)

    async def run():
        async with app_client(mode="background", target_app="FixtureApp", capture="app") as (ws, s):
            assert s.private_capture and not s.brain().cfg.whole_screen
        async with app_client() as (ws, s):
            b = s.brain()
            b._user_pointed = True  # Instant: the user's own command at their pointer
            assert b._plan(b_line("click 120 90"))["blind"] == ""
            b._user_pointed = False
            assert b._plan(b_line("click 120 90"))["blind"] == UNNAMED_POINT

    asyncio.run(run())


def b_line(line):
    from freefall.commands import parse_line

    return parse_line(line, width=128, height=96)
