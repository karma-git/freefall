"""Windows SendInput backend: pure translations tested with a fake dispatcher.

Nothing here calls SendInput: tests stay offline and inject no real input.
"""

from __future__ import annotations

import asyncio
import ctypes
import sys
from types import SimpleNamespace

import pytest

from freefall.act import executor
from freefall.act.quartz import DryRunBackend
from freefall.clock import SessionClock
from freefall.commands import parse_line

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only")


def signed32(value: int) -> int:
    return value - (1 << 32) if value >= (1 << 31) else value


@pytest.fixture
def backend(monkeypatch):
    from freefall.act.windows import WindowsBackend

    monkeypatch.setattr("freefall.act.windows.time", SimpleNamespace(sleep=lambda _s: None))
    instance = WindowsBackend.__new__(WindowsBackend)
    instance._user32 = SimpleNamespace(MapVirtualKeyW=lambda vk, mode: 30)
    instance._virtual_screen = lambda: (0, 0, 1920, 1080)
    sent: list = []
    instance._dispatch = sent.append
    return instance, sent


@windows_only
def test_input_struct_layout_matches_win32():
    from freefall.act import windows as W

    expected = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
    assert ctypes.sizeof(W.INPUT) == expected


def test_key_map_covers_shared_key_names():
    from freefall.act import windows as W
    from freefall.act.keys import KEY_CODES

    assert set(KEY_CODES) - set(W.VK_NAMES) == {"fn"}
    assert W.VK_NAMES["a"] == 0x41 and W.VK_NAMES["7"] == 0x37
    assert W.VK_NAMES["cmd"] == 0x5B  # Windows key
    assert W.VK_NAMES["option"] == 0xA4  # Alt
    assert W.VK_NAMES["escape"] == 0x1B and W.VK_NAMES["return"] == 0x0D


# public #290 (Theskr142), #1260: on Windows the CLI showed Quartz codes
# (`cmd=0x37`, `return=0x24`) for keys the backend sends as 0x5B and 0x0D.
@pytest.mark.parametrize(
    "key, label",
    [
        ("return", "return=0x0d"),
        ("a", "a=0x41"),
        ("backspace", "delete=0x08"),
        ("win", "cmd=0x5b"),
        ("rightalt", "rightoption=0xa5"),
        ("fn", "fn=none"),
    ],
)
def test_windows_key_descriptions(monkeypatch, key, label):
    from freefall.act import events
    from freefall.act.keys import KEY_CODES
    from freefall.commands import parse_line

    monkeypatch.setattr(events, "sys", SimpleNamespace(platform="win32"), raising=False)
    down, up = events.plan_events(parse_line(f"press {key}"), None, events.HeldState())
    assert down.describe() == f"key_down({label})"
    assert up.describe() == f"key_up({label})"
    assert down.keycode == up.keycode == KEY_CODES[down.key]


def test_macos_key_descriptions_keep_quartz_codes_and_flags(monkeypatch):
    from freefall.act import events
    from freefall.commands import parse_line

    monkeypatch.setattr(events, "sys", SimpleNamespace(platform="darwin"), raising=False)
    chord = events.plan_events(parse_line("press cmd+return"), None, events.HeldState())
    assert [e.describe() for e in chord] == [
        "key_down(cmd=0x37) flags=0x100000",
        "key_down(return=0x24) flags=0x100000",
        "key_up(return=0x24) flags=0x100000",
        "key_up(cmd=0x37)",
    ]


def test_normalize_absolute_handles_multi_monitor_and_clamps():
    from freefall.act.windows import normalize_absolute

    assert normalize_absolute(0, 0, 0, 0, 1920, 1080) == (0, 0)
    assert normalize_absolute(1919, 1079, 0, 0, 1920, 1080) == (65535, 65535)
    assert normalize_absolute(0, 0, -1920, -200, 3200, 1280) == (
        round(1920 * 65535 / 3199),
        round(200 * 65535 / 1279),
    )
    assert normalize_absolute(-9999, 9999, 0, 0, 1920, 1080) == (0, 65535)


def test_mouse_move_is_absolute_virtual_desk_and_tagged(backend):
    from freefall.act import windows as W
    from freefall._win32 import OUR_TAG
    from freefall.act.events import OSEvent

    b, sent = backend
    b.post(OSEvent("mouse_move", 959.5, 539.5))
    assert len(sent) == 1 and len(sent[0]) == 1
    inp = sent[0][0]
    assert inp.type == W.INPUT_MOUSE
    assert inp.mi.dwFlags == (W.MOUSEEVENTF_MOVE | W.MOUSEEVENTF_ABSOLUTE | W.MOUSEEVENTF_VIRTUALDESK)
    assert inp.mi.dx == round(959.5 * 65535 / 1919)
    assert inp.mi.dy == round(539.5 * 65535 / 1079)
    assert inp.mi.dwExtraInfo == OUR_TAG


def test_mouse_buttons_and_double_click(backend):
    from freefall.act import windows as W
    from freefall.act.events import OSEvent

    b, sent = backend
    b.post(OSEvent("mouse_down", 10, 20, button="right"))
    flags = [i.mi.dwFlags for i in sent[-1]]
    assert flags[0] == (W.MOUSEEVENTF_MOVE | W.MOUSEEVENTF_ABSOLUTE | W.MOUSEEVENTF_VIRTUALDESK)
    assert flags[-1] == W.MOUSEEVENTF_RIGHTDOWN
    b.post(OSEvent("mouse_up", button="right"))  # hold/release has no coordinates
    assert [i.mi.dwFlags for i in sent[-1]] == [W.MOUSEEVENTF_RIGHTUP]
    b.post(OSEvent("mouse_move", 30, 40))  # move with a held button is a drag on Windows too
    assert [i.mi.dwFlags for i in sent[-1]] == [W.MOUSEEVENTF_MOVE | W.MOUSEEVENTF_ABSOLUTE | W.MOUSEEVENTF_VIRTUALDESK]


def test_scroll_directions_and_wheel_units(backend):
    from freefall.act import windows as W
    from freefall.act.events import OSEvent

    b, sent = backend
    b.post(OSEvent("scroll", 10, 20, dx=-2, dy=-3))  # CG: dy -3 = down, dx -2 = right
    inputs = sent[-1]
    assert inputs[0].mi.dwFlags & W.MOUSEEVENTF_MOVE
    wheels = [i for i in inputs if i.mi.dwFlags in {W.MOUSEEVENTF_WHEEL, W.MOUSEEVENTF_HWHEEL}]
    assert [i.mi.dwFlags for i in wheels] == [W.MOUSEEVENTF_WHEEL, W.MOUSEEVENTF_HWHEEL]
    assert signed32(wheels[0].mi.mouseData) == -360  # 3 lines down
    assert signed32(wheels[1].mi.mouseData) == 240  # 2 lines right


def test_key_events_use_virtual_keys_scan_codes_and_tags(backend):
    from freefall.act import windows as W
    from freefall._win32 import OUR_TAG
    from freefall.act.events import OSEvent

    b, sent = backend
    b.post(OSEvent("key_down", keycode=55, key="cmd"))
    inp = sent[-1][0]
    assert inp.type == W.INPUT_KEYBOARD
    assert inp.ki.wVk == 0x5B
    assert inp.ki.dwFlags & W.KEYEVENTF_EXTENDEDKEY and not inp.ki.dwFlags & W.KEYEVENTF_KEYUP
    assert inp.ki.dwExtraInfo == OUR_TAG
    b.post(OSEvent("key_up", keycode=0, key="a"))
    inp = sent[-1][0]
    assert inp.ki.wVk == 0x41 and inp.ki.wScan > 0
    assert inp.ki.dwFlags & W.KEYEVENTF_KEYUP and not inp.ki.dwFlags & W.KEYEVENTF_EXTENDEDKEY
    with pytest.raises(ValueError, match="unavailable key"):
        b.post(OSEvent("key_down", keycode=63, key="fn"))


@pytest.mark.parametrize("line", ["press win+fn+f2", "press ctrl+shift+fn+a"])
def test_unmapped_key_rejects_the_whole_windows_shortcut(monkeypatch, backend, line):
    monkeypatch.setattr(executor, "sys", SimpleNamespace(platform="win32"), raising=False)
    fake, sent = backend
    run = executor.Executor(fake, SessionClock(), live=True)
    result = asyncio.run(run.execute(parse_line(line), None))
    assert result.error == "unavailable key on Windows: 'fn'" and not result.injected
    assert not sent and not run.held.keys

    asyncio.run(run.execute(parse_line("press ctrl+f2"), None))
    assert [i.ki.wVk for batch in sent for i in batch] == [0xA2, 0x71, 0x71, 0xA2]


@pytest.mark.parametrize("line", ["press win+fn+f2", "hold fn"])
def test_windows_dry_run_rejects_unmapped_keys_and_releases_prior_holds(monkeypatch, line):
    monkeypatch.setattr(executor, "sys", SimpleNamespace(platform="win32"), raising=False)
    backend = DryRunBackend()
    run = executor.Executor(backend, SessionClock())
    asyncio.run(run.execute(parse_line("hold shift"), None))
    result = asyncio.run(run.execute(parse_line(line), None))
    assert result.error == "unavailable key on Windows: 'fn'"
    assert [(e.kind, e.key) for e in backend.posted] == [("key_down", "shift"), ("key_up", "shift")]
    assert not run.held.keys


def test_windows_stop_takes_priority_over_unmapped_keys(monkeypatch):
    monkeypatch.setattr(executor, "sys", SimpleNamespace(platform="win32"), raising=False)
    backend = DryRunBackend()
    run = executor.Executor(backend, SessionClock())
    run.killswitch.trigger("stop")
    result = asyncio.run(run.execute(parse_line("press win+fn+f2"), None))
    assert result.error == "stopped by kill switch" and not backend.posted


def test_macos_dry_run_still_accepts_fn(monkeypatch):
    monkeypatch.setattr(executor, "sys", SimpleNamespace(platform="darwin"), raising=False)
    backend = DryRunBackend()
    run = executor.Executor(backend, SessionClock())
    asyncio.run(run.execute(parse_line("press fn+f2"), None))
    assert [e.key for e in backend.posted] == ["fn", "f2", "f2", "fn"]


def test_windows_cli_run_ends_before_an_unmapped_shortcut_under_a_held_key(monkeypatch):
    # Through the planner and the gate (which counts `hold shift` as held):
    # nothing of the shortcut goes down, the held Shift is let go, and the
    # queued Tab never runs. Before, the dry run simulated it all as done.
    from test_brain import make

    monkeypatch.setattr(executor, "sys", SimpleNamespace(platform="win32"), raising=False)
    script = 'hold shift\npress win+fn+f2\npress tab\ndone "x"\n'
    brain, provider, backend, _ = make(script, dry_run=False, max_turns=2, app_response_timeout_s=0.01)
    provider.chunk = len(script)  # every line is queued before the shortcut runs
    result = asyncio.run(brain.run("rename the file"))
    assert [(e.kind, e.key) for e in backend.posted] == [("key_down", "shift"), ("key_up", "shift")]
    assert result.status == "stopped" and [t.command for t in result.timings] == ["hold shift", "press win+fn+f2"]
    assert "shift" in brain.gate.held and not brain.executor.held.keys


def _windows_brain(script, gate=None, confirm=True):
    """A CLI brain on Windows whose gate asks the user about every shortcut.
    Returns the brain, its backend and the list of lines the user was asked about."""
    from test_brain import make

    from freefall.decide.fake import FakeDecider
    from freefall.safety.gate import SafetyGate

    asked: list[str] = []

    async def answer(cmd, verdict):
        asked.append(cmd.raw)
        return confirm

    brain, provider, backend, _ = make(script, decider=FakeDecider({"risk": 5, "step_done": 0.9}), max_turns=1)
    provider.chunk = len(script)
    brain.gate = gate or SafetyGate(brain.decider, live=True, confirm=answer, platform="windows")
    if gate is not None:
        gate.confirm = answer
    return brain, backend, asked


@pytest.mark.parametrize(
    ("confirm", "reason"),
    [(True, "press failed: unavailable key on Windows: 'fn'"), (False, "press denied")],
)
def test_windows_cli_run_stops_with_the_reason_when_a_shortcut_is_refused(monkeypatch, confirm, reason):
    # Refused by the user, or approved and then refused because Windows has
    # no Fn key: either way the run ends `stopped` with why, not `error`.
    from brain_host import as_brain_host

    as_brain_host(monkeypatch, "windows")
    monkeypatch.setattr(executor, "sys", SimpleNamespace(platform="win32"), raising=False)
    brain, backend, asked = _windows_brain('press win+fn+f2\npress tab\ndone "x"\n', confirm=confirm)
    result = asyncio.run(brain.run("open the menu"))
    assert asked == ["press win+fn+f2"]
    assert (result.status, result.summary, result.error) == ("stopped", reason, None)
    assert not backend.posted and [t.command for t in result.timings] == ["press win+fn+f2"]


def test_windows_refused_hold_leaves_the_gate_and_the_shortcut_asks_again(monkeypatch):
    # `hold fn` passes the gate (a modifier alone does nothing), then Windows
    # refuses it. Fn never went down, so the gate forgets it at once, and the
    # same shortcut later is asked about again and refused again.
    from brain_host import as_brain_host

    as_brain_host(monkeypatch, "windows")
    monkeypatch.setattr(executor, "sys", SimpleNamespace(platform="win32"), raising=False)
    brain, backend, asked = _windows_brain('hold fn\npress f2\ndone "x"\n')
    result = asyncio.run(brain.run("open the menu"))
    assert (result.status, result.summary) == ("stopped", "hold failed: unavailable key on Windows: 'fn'")
    assert not asked and not backend.posted
    assert brain.gate.held == set() and brain._planned_held == set()

    for _ in range(2):
        again, backend, asked = _windows_brain('press win+fn+f2\ndone "x"\n', gate=brain.gate)
        result = asyncio.run(again.run("open the menu"))
        assert asked == ["press win+fn+f2"] and not backend.posted
        assert (result.status, result.summary) == ("stopped", "press failed: unavailable key on Windows: 'fn'")
        assert brain.gate.held == set()


def _failing_hold_brain(monkeypatch, script, fail_call, error):
    """A brain whose executor answers its `fail_call`-th hold line (1-based) with `error`."""
    from brain_host import as_brain_host
    from test_brain import make

    from freefall.act.executor import ExecResult

    as_brain_host(monkeypatch, "macos")
    brain, _, backend, _ = make(script, platform="macos", max_turns=1)
    brain.cfg.dry_run = False
    execute = brain.executor.execute
    holds = 0

    async def failing(cmd, frame):
        nonlocal holds
        if cmd.verb == "hold":
            holds += 1
            if holds == fail_call:
                return ExecResult(cmd, error=error)
        return await execute(cmd, frame)

    monkeypatch.setattr(brain.executor, "execute", failing)
    return brain, backend


def test_an_unacknowledged_hold_stays_held(monkeypatch):
    # The hold went to the app and no answer came back: it may be down, so
    # the gate keeps it and a later press is still checked as a chord.
    from freefall.brain import loop

    brain, _ = _failing_hold_brain(monkeypatch, 'hold cmd\npress delete\ndone "x"\n', 1, loop.NO_ACKNOWLEDGEMENT)
    asyncio.run(brain.run("delete the file"))
    assert "cmd" in brain.gate.held and "cmd" in brain._planned_held


def test_a_failed_second_hold_keeps_the_first_one_held(monkeypatch):
    # `hold cmd` went down; a second `hold cmd` failed. The first is still
    # down, so the gate keeps it.
    brain, backend = _failing_hold_brain(monkeypatch, 'hold cmd\nhold cmd\ndone "x"\n', 2, "refused: app said no")
    asyncio.run(brain.run("hold command"))
    assert ("key_down", "cmd") in [(e.kind, e.key) for e in backend.posted]
    assert "cmd" in brain.gate.held and "cmd" in brain._planned_held


def test_unicode_types_utf16_code_units_without_layout(backend):
    from freefall.act import windows as W
    from freefall._win32 import OUR_TAG
    from freefall.act.events import OSEvent

    b, sent = backend
    b.post(OSEvent("unicode", text="a\U0001f600"))
    assert [len(call) for call in sent] == [2, 4]  # one call per character; the pair stays whole
    inputs = [i for call in sent for i in call]
    assert [i.ki.wScan for i in inputs] == [0x61, 0x61, 0xD83D, 0xD83D, 0xDE00, 0xDE00]
    assert [i.ki.dwFlags for i in inputs] == [
        W.KEYEVENTF_UNICODE,
        W.KEYEVENTF_UNICODE | W.KEYEVENTF_KEYUP,
    ] * 3
    assert all(i.ki.wVk == 0 and i.ki.dwExtraInfo == OUR_TAG for i in inputs)


def test_typing_sends_one_character_per_call_with_the_measured_pause(monkeypatch):
    # public #1260: one burst of KEYEVENTF_UNICODE records came out as "hello "
    # then "l" x13 in Windows 11 Notepad; the Windows client types one
    # character per SendInput call, 15 ms apart (public #939).
    from freefall.act import windows as W
    from freefall.act.events import OSEvent

    log: list = []
    b = W.WindowsBackend.__new__(W.WindowsBackend)
    b._user32 = SimpleNamespace(MapVirtualKeyW=lambda vk, mode: 0x1C)
    b._dispatch = lambda inputs: log.append(("send", "".join(chr(i.ki.wScan) for i in inputs[::2] if i.ki.wScan)))
    monkeypatch.setattr(W.time, "sleep", lambda s: log.append(("sleep", s)))

    b.post(OSEvent("unicode", text="hi there"))

    sends = [x for kind, x in log if kind == "send"]
    assert sends == list("hi there")
    pauses = [x for kind, x in log if kind == "sleep"]
    assert pauses == [W.TYPE_GAP_S] * 7 + [0.004]  # between characters, then the settle
    assert W.TYPE_GAP_S == 0.015
    # A pause sits between every two calls, never two calls in a row.
    kinds = [kind for kind, _ in log]
    assert all(a != b or a == "sleep" for a, b in zip(kinds, kinds[1:]))
    log.clear()
    b.post(OSEvent("unicode", text=""))
    assert log == []


def test_a_type_line_over_the_windows_limit_types_nothing():
    # 15 ms a character: 1,000 characters take about 15 s, the Windows
    # client's limit (public #1260, #1270). Longer lines are refused whole.
    import asyncio

    from freefall.act import windows as W
    from freefall.act.executor import Executor
    from freefall.clock import SessionClock
    from freefall.commands import parse_line

    class Backend:
        max_type_chars = W.WindowsBackend.max_type_chars

        def __init__(self):
            self.posted = []

        def post(self, ev):
            self.posted.append(ev)

    assert Backend.max_type_chars == 1_000
    b = Backend()
    ex = Executor(b, SessionClock(), live=True)
    res = asyncio.run(ex.execute(parse_line('type "' + "a" * 1_001 + '"'), None))
    assert b.posted == [] and res.error.startswith("type of 1001 characters refused")
    assert "Split the text into type lines of at most 1000 characters" in res.error
    res = asyncio.run(ex.execute(parse_line('type "' + "a" * 1_000 + '"'), None))
    assert res.error is None and "".join(e.text for e in b.posted if e.kind == "unicode") == "a" * 1_000


def test_a_long_type_line_is_refused_by_the_brain_and_the_run_goes_on(monkeypatch):
    # The executor's refusal stopped a live CLI run (stops_on_refused_line), so
    # the model could not split the text. The brain refuses it first, skips the
    # rest of that turn (a Return must not submit an empty field), tells the
    # model to split it, and the next turn types the parts.
    import asyncio

    from brain_host import as_brain_host
    from test_brain import make

    as_brain_host(monkeypatch, "windows")
    scripts = [
        'type "abcdefghijkl"\npress enter\ndone "typed"\n',
        'type "abcdef"\ntype "ghijkl"\npress enter\ndone "typed"\n',
    ]
    brain, provider, backend, _ = make(scripts, platform="windows", early_done_threshold=None, verify_done=False)
    brain.cfg.dry_run = False
    backend.max_type_chars = 10
    result = asyncio.run(brain.run("type the code and submit it"))

    assert not brain.killswitch.stopped
    # The fake screen never changes, so the done check reports "unverified";
    # what matters is that the second turn ran.
    assert result.status != "stopped" and result.turns >= 2
    typed = [e.text for e in backend.posted if e.kind == "unicode"]
    assert typed[:2] == ["abcdef", "ghijkl"]  # the long line never went out; the split ones did
    assert "abcdefghijkl" not in typed
    ctx2 = provider.calls[1]["messages"][1].content
    assert "type of 12 characters refused" in ctx2 and "Split the text" in ctx2
    assert "(skipped: an earlier line was refused)" in ctx2


def _held_after_turn_one(monkeypatch, script: str, **cfg):
    import asyncio

    from brain_host import as_brain_host
    from test_brain import make

    as_brain_host(monkeypatch, cfg.get("platform", "windows"))
    brain, provider, backend, _ = make(
        [script, 'done "ok"\n'], early_done_threshold=None, verify_done=False, max_turns=2, **cfg
    )
    brain.cfg.dry_run = False
    backend.max_type_chars = 10
    asyncio.run(brain.run("type it with shift held"))
    downs = [e.key for e in backend.posted if e.kind == "key_down"]
    ups = [e.key for e in backend.posted if e.kind == "key_up"]
    ctx2 = provider.calls[1]["messages"][1].content
    return downs, ups, ctx2, brain


def test_a_release_still_runs_after_a_refusal_skips_the_turn(monkeypatch):
    # hold shift; a refused long type line; release shift: the skip used to
    # take the release too, and shift stayed down into the next turn.
    downs, ups, ctx2, brain = _held_after_turn_one(
        monkeypatch, 'hold shift\ntype "abcdefghijkl"\npress enter\nrelease shift\ndone "typed"\n', platform="windows"
    )
    assert downs == ["shift"] and ups == ["shift"]  # Return skipped, shift let go
    # Let go in turn one, not only by the end-of-run release.
    assert "release shift (ok)" in ctx2 and "release shift (skipped" not in ctx2
    assert "type of 12 characters refused" in ctx2
    assert "press enter (skipped: an earlier line was refused)" in ctx2
    assert not brain.executor.held.keys


def test_a_release_still_runs_after_a_background_refusal(monkeypatch):
    # Same on main for Background mode: a global shortcut skips the rest of the turn.
    downs, ups, ctx2, brain = _held_after_turn_one(
        monkeypatch,
        'hold shift\npress alt+tab\nrelease shift\ndone "switched"\n',
        platform="windows",
        background=True,
        app_client=True,
        app_response_timeout_s=0.05,
    )
    assert downs == ["shift"] and ups == ["shift"]
    assert "release shift (ok)" in ctx2 and "release shift (skipped" not in ctx2
    assert "refused: in Background mode" in ctx2
    assert not brain.executor.held.keys


def test_send_input_failure_surfaces_uipi(monkeypatch):
    from freefall.act.windows import WindowsBackend
    from freefall.act.events import OSEvent

    monkeypatch.setattr(ctypes, "get_last_error", lambda: 0, raising=False)
    b = WindowsBackend.__new__(WindowsBackend)
    b._virtual_screen = lambda: (0, 0, 1920, 1080)
    b._user32 = SimpleNamespace(SendInput=lambda *a: 0)
    with pytest.raises(OSError, match="elevated"):
        b.post(OSEvent("mouse_move", 1, 2))
    with pytest.raises(ValueError, match="unknown event kind"):
        b._dispatch = lambda inputs: None
        b.post(OSEvent("bogus"))


@windows_only
def test_backend_factory_selects_by_platform():
    from freefall.act.backend import make_input_backend
    from freefall.act.quartz import DryRunBackend
    from freefall.act.windows import WindowsBackend

    assert isinstance(make_input_backend(False), DryRunBackend)
    assert isinstance(make_input_backend(True), WindowsBackend)


def test_unicode_newlines_and_tabs_use_virtual_keys(monkeypatch):
    from freefall.act import windows as W
    from freefall.act.events import OSEvent

    dispatched = []
    b = W.WindowsBackend.__new__(W.WindowsBackend)
    b._user32 = SimpleNamespace(MapVirtualKeyW=lambda vk, mode: 0x1C if vk == W.VK_NAMES["return"] else 0x0F)
    b._dispatch = dispatched.extend
    monkeypatch.setattr(W.time, "sleep", lambda _: None)

    b.post(OSEvent("unicode", text="a\r\nb\tc😀"))

    # a, Return, b, Tab, c (down/up each), then the emoji's surrogate pair (down/up each).
    assert len(dispatched) == 14
    assert dispatched[0].ki.wScan == ord("a") and dispatched[0].ki.dwFlags == W.KEYEVENTF_UNICODE
    assert dispatched[2].ki.wVk == W.VK_NAMES["return"] and dispatched[2].ki.dwFlags == 0
    assert dispatched[3].ki.wVk == W.VK_NAMES["return"] and dispatched[3].ki.dwFlags == W.KEYEVENTF_KEYUP
    assert dispatched[4].ki.wScan == ord("b") and dispatched[4].ki.dwFlags == W.KEYEVENTF_UNICODE
    assert dispatched[6].ki.wVk == W.VK_NAMES["tab"] and dispatched[6].ki.dwFlags == 0
    assert dispatched[7].ki.wVk == W.VK_NAMES["tab"] and dispatched[7].ki.dwFlags == W.KEYEVENTF_KEYUP
    assert dispatched[8].ki.wScan == ord("c") and dispatched[8].ki.dwFlags == W.KEYEVENTF_UNICODE
    assert [d.ki.wScan for d in dispatched[10:]] == [0xD83D, 0xD83D, 0xDE00, 0xDE00]
