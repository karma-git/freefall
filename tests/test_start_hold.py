"""Typing right after the Start key waits for Start to open (public #3045).

On Windows a planner wrote `press win`, `type "Notepad"`, `press return` in
one reply. Each line runs the moment it streams in, so the typed name reached
the client about 0.12 ms after the Windows key: Start had not opened yet, the
letters went to the window in front (or nowhere) and Notepad never opened.
Now the next key line after a Start-key line is held until a changed frame
shows the screen moved or the client reports the Start search in front, for
at most START_HOLD_S.
"""

import asyncio
import time
import types

import pytest

from brain_host import as_brain_host
from freefall.brain import loop
from freefall.capture.ring import Frame
from coarse_clock import TICK_S
from test_brain import DISPLAY, _live

LAUNCH = 'press win\ntype "Notepad"\npress return\n'


def _timed(brain, backend):
    """Record when each event reaches the client (here: the dry-run backend)."""
    post, times = backend.post, []

    def timed(e):
        times.append((e, time.monotonic()))
        post(e)

    backend.post = timed
    return times


def _gap_after_win(times) -> float:
    """Seconds between the Windows key going down and the first typed text."""
    win = next(t for e, t in times if e.kind == "key_down")  # the first key line is the Windows key
    typed = next(t for e, t in times if e.kind == "unicode")
    return typed - win


def _launch(monkeypatch, *, start_opens_after: float | None, front: str | None = None, platform="windows"):
    as_brain_host(monkeypatch, platform)
    brain, provider, backend, _ = _live([LAUNCH, 'done "opened"\n'], platform=platform, max_turns=2)
    times = _timed(brain, backend)
    run = brain.executor.execute

    async def execute(cmd, frame):
        res = await run(cmd, frame)
        if cmd.verb == "press" and cmd.args.get("keys") == ["cmd"] and start_opens_after is not None:

            async def opens():
                await asyncio.sleep(start_opens_after)
                if front is not None:
                    brain.frontmost_app = lambda: front
                else:
                    brain.ring.push(Frame(b"\xff\xd8start", 1280, 831, brain.clock.now(), display=DISPLAY))

            asyncio.ensure_future(opens())
        return res

    brain.executor.execute = execute
    asyncio.run(brain.run("open Notepad"))
    return times


def test_typing_after_the_start_key_waits_for_a_changed_frame(monkeypatch):
    times = _launch(monkeypatch, start_opens_after=0.3)
    assert [e.text for e, _ in times if e.kind == "unicode"] == ["Notepad"]
    gap = _gap_after_win(times)
    assert gap >= 0.29 - TICK_S, f"typed {gap * 1000:.2f} ms after the Windows key"  # was 0.12 ms


def test_typing_after_the_start_key_waits_for_searchhost_in_front(monkeypatch):
    times = _launch(monkeypatch, start_opens_after=0.3, front="SearchHost")
    assert 0.29 <= _gap_after_win(times) < loop.START_HOLD_S


def test_the_hold_is_capped_when_start_never_shows(monkeypatch):
    times = _launch(monkeypatch, start_opens_after=None)
    gap = _gap_after_win(times)
    assert loop.START_HOLD_S - 0.05 <= gap < loop.START_HOLD_S + 0.5


@pytest.mark.parametrize("platform", ["macos", "linux"])
def test_other_platforms_type_at_once(monkeypatch, platform):
    """Only Windows' Start is held: nothing else changes timing."""
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "GNOME")
    launch = LAUNCH.replace("win", "cmd+space") if platform == "macos" else LAUNCH
    as_brain_host(monkeypatch, platform)
    brain, provider, backend, _ = _live([launch, 'done "opened"\n'], platform=platform, max_turns=2)
    times = _timed(brain, backend)
    asyncio.run(brain.run("open Notepad"))
    first_key = next(t for e, t in times if e.kind == "key_down")
    typed = next(t for e, t in times if e.kind == "unicode")
    assert typed - first_key < 0.2


def test_a_click_after_the_start_key_is_not_held(monkeypatch):
    """Only a key line is held: a click picks its own target."""
    as_brain_host(monkeypatch, "windows")
    brain, provider, backend, _ = _live(["press win\nclick 10 10\n", 'done "ok"\n'], platform="windows", max_turns=2)
    times = _timed(brain, backend)
    asyncio.run(brain.run("open Start and click"))
    win = next(t for e, t in times if e.kind == "key_down")
    click = next(t for e, t in times if e.kind == "mouse_down")
    assert click - win < 0.2


def test_no_prompt_asks_for_a_wait_after_the_start_key():
    """The brain holds the key line after press win; a planned wait would only add time."""
    from freefall.brain.prompt import system_prompt

    for platform in ("windows", "macos", "linux"):
        assert "wait 600" not in system_prompt(platform=platform)


def _start_twice(monkeypatch, *, reports):
    """Public #2912: `press win` one turn, `press win` again the next, then
    the search text. The first press opens Start; `reports` says how the
    brain can see it is open: "client" (the app client names SearchHost in
    front) or "cli" (the CLI reads a Start search window in front)."""
    as_brain_host(monkeypatch, "windows")
    script = ["press win\n", "press win\n", 'type "Paint"\n', 'done "opened"\n']
    brain, provider, backend, _ = _live(script, platform="windows", max_turns=4)
    start_open = False
    if reports == "client":
        brain.frontmost_app = lambda: "SearchHost" if start_open else "WindowsTerminal"
    else:
        brain.front_app = types.SimpleNamespace(
            front_pid=lambda: 7 if start_open else 3,
            transient_front=lambda: "search" if start_open else None,
            bundle_id=lambda pid: "searchhost.exe" if pid == 7 else "windowsterminal.exe",
        )
    run = brain.executor.execute

    async def execute(cmd, frame):
        nonlocal start_open
        res = await run(cmd, frame)
        if cmd.verb == "press" and cmd.args.get("keys") == ["cmd"]:
            start_open = not start_open  # the Windows key toggles Start
            brain.ring.push(
                Frame(b"\xff\xd8start" + bytes([start_open]), 1280, 831, brain.clock.now(), display=DISPLAY)
            )
        return res

    brain.executor.execute = execute
    asyncio.run(brain.run("open Paint from Start"))
    return brain, provider, backend, start_open


@pytest.mark.parametrize("reports", ["client", "cli"])
def test_a_second_start_key_while_start_is_open_is_not_pressed(monkeypatch, reports):
    """The second `press win` closed Start, so "Paint" went into PowerShell.
    With Start in front, the Start key is not pressed again: the text goes
    to the Start search, and the planner is told why."""
    brain, provider, backend, start_open = _start_twice(monkeypatch, reports=reports)
    wins = [e for e in backend.posted if e.kind == "key_down"]
    assert len(wins) == 1  # was 2: the second press closed Start
    assert start_open
    assert [e.text for e in backend.posted if e.kind == "unicode"] == ["Paint"]
    assert any("press win (not pressed: Start is already open" in c for c in brain.confirmed)
    assert "Start was already open" in provider.calls[2]["messages"][1].content


def test_the_start_key_is_pressed_when_start_is_closed(monkeypatch):
    """Start not in front (the terminal is): the Start key goes out as before."""
    as_brain_host(monkeypatch, "windows")
    brain, provider, backend, _ = _live(["press win\n", 'done "ok"\n'], platform="windows", max_turns=2)
    brain.frontmost_app = lambda: "WindowsTerminal"
    asyncio.run(brain.run("open Start"))
    assert sum(e.kind == "key_down" for e in backend.posted) == 1


def test_a_stale_client_report_of_start_does_not_skip_the_key():
    """The wire client's last report may predate a Return that closed Start:
    the Start key is skipped only on a report read after the last line that
    moved focus (SessionBrain.fresh_front)."""
    from freefall.server.dispatch import SessionBrain

    def brain(after_cmd):
        s = types.SimpleNamespace(
            serial=6,
            focus_moved_serial=5,  # the Return after the typed name moved focus
            state={"frontmost_app": "SearchHost", "ax_focus": {"role": "AXTextField", "after_cmd": after_cmd}},
        )
        me = types.SimpleNamespace(executor=types.SimpleNamespace(s=s))
        me.frontmost_app = lambda: SessionBrain.frontmost_app(me)
        me.fresh_front = lambda: SessionBrain.fresh_front(me)
        return me

    stale, fresh = brain("c_000000000004"), brain("c_000000000005")
    assert not SessionBrain._start_in_front(stale, fresh=True)
    assert SessionBrain._start_in_front(fresh, fresh=True)
    assert SessionBrain._start_in_front(stale)  # the Start hold still reads the last report
