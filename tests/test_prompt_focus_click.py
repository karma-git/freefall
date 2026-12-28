"""Issue #2997: the click that brings the terminal forward to answer a
confirmation is not a takeover; any other mouse input is.

On main every mouse event while the prompt is open goes through
Brain.interrupt and sets the stop, so the line the user just approved is
skipped at `_stopping()` before `_refocus` runs. The frontmost app is a fake:
no real app is activated and nothing is typed into a real app.
"""

import time
import types

import pytest

from freefall.act import focus
from freefall.brain import loop
from freefall.brain.loop import (
    ANSWER_GRACE_S,
    CLICK_TARGET_CLOSED,
    CLICK_TARGET_GONE,
    TARGET_CLOSED,
    TARGET_CLOSED_NAMES,
)

from test_cli_refocus import TARGET, TERMINAL, FakeFront, cli_brain, macos_brain, no_wait  # noqa: F401
from test_stop_before_send import dispatch


def answering_brain(front, *events, then_front=TERMINAL):
    """A CLI brain whose prompt is answered yes after the user raises
    `events` (each "user ..." reason, in order). The terminal comes to the
    front right after the first mouse_down (the click on its window)."""
    brain, sink, ks, sent_front = cli_brain(front, switch_to=None)

    async def confirm(cmd, verdict):
        for reason in events:
            brain.interrupt(reason)
            if reason == "user mouse_down" and then_front is not None:
                front.front = then_front
        brain.interrupt("user key_down", 16)  # y
        brain.interrupt("user key_down", 36)  # Return
        return True

    brain.gate.confirm = confirm
    return brain, sink, ks, sent_front


# ---------------------------------------------- fails on main (the bug)
def test_the_click_that_brings_the_terminal_forward_does_not_skip_the_approved_line():
    front = FakeFront()  # the target app is in front when the prompt opens
    brain, sink, ks, sent_front = answering_brain(front, "user mouse_down")
    t = dispatch(brain, "press return")
    assert t.extra.get("skipped") != "interrupted"
    assert sink.sent == [("press return", False)] and sent_front == [TARGET]
    assert front.activated == [TARGET] and not brain.interrupted.is_set()


def test_the_pointer_moving_to_the_terminal_before_that_click_does_not_skip_it():
    # The Windows hook and the macOS tap both report mouse_move.
    front = FakeFront()
    brain, sink, ks, sent_front = answering_brain(front, "user mouse_move", "user mouse_move", "user mouse_down")
    dispatch(brain, "press return")
    assert sink.sent == [("press return", False)] and sent_front == [TARGET]


# ---------------------------------------------- must keep passing (stop stays reliable)
def test_input_after_the_answer_still_stops_the_run():
    front = FakeFront()
    brain, sink, ks, sent_front = answering_brain(front, "user mouse_down")
    dispatch(brain, "press return")
    sent = len(sink.sent)
    # The user clicks (or types) after the prompt closed: a takeover.
    brain.interrupt("user mouse_down", None, brain._answered_t + 2 * ANSWER_GRACE_S)
    assert brain.interrupted.is_set() and brain.takeovers >= 1
    dispatch(brain, "press return")
    assert len(sink.sent) == sent  # the line after the takeover is not sent
    assert brain.confirmed[-1] == "press return (skipped: interrupted)"


def test_a_key_after_the_answer_still_stops_the_run():
    front = FakeFront()
    brain, sink, ks, sent_front = answering_brain(front, "user mouse_down")
    dispatch(brain, "press return")
    brain.interrupt("user key_down", 16, time.monotonic() + 2 * ANSWER_GRACE_S)
    assert brain.interrupted.is_set()


def test_a_second_click_during_the_prompt_still_skips():
    front = FakeFront()
    brain, sink, ks, sent_front = answering_brain(front, "user mouse_down", "user mouse_down")
    t = dispatch(brain, "press return")
    assert sink.sent == [] and t.extra["skipped"] == "interrupted" and front.activated == []


def test_a_click_that_leaves_the_target_in_front_still_skips():
    # The user clicked in the target app, not the terminal (e.g. answered
    # without focus, or Alt-Tabbed afterwards): the click acted on the target.
    front = FakeFront()
    brain, sink, ks, sent_front = answering_brain(front, "user mouse_down", then_front=None)
    t = dispatch(brain, "press return")
    assert sink.sent == [] and t.extra["skipped"] == "interrupted"


def test_a_click_when_the_terminal_was_already_in_front_still_skips():
    front = FakeFront(front=TERMINAL)
    brain, sink, ks, sent_front = answering_brain(front, "user mouse_down")
    brain._refocus_target = TARGET
    t = dispatch(brain, "press return")
    assert sink.sent == [] and t.extra["skipped"] == "interrupted"


def test_a_scroll_or_drag_during_the_prompt_still_skips():
    for reason in ("user scroll", "user mouse_drag"):
        front = FakeFront()
        brain, sink, ks, sent_front = answering_brain(front, reason, "user mouse_down")
        t = dispatch(brain, "press return")
        assert sink.sent == [] and t.extra["skipped"] == "interrupted", reason


def test_a_click_then_ctrl_c_at_the_prompt_is_still_a_takeover():
    # No answer (Ctrl+C or EOF surfacing as an exception): the held click is
    # raised, not dropped.
    front = FakeFront()
    brain, sink, ks, sent_front = cli_brain(front, switch_to=None)

    async def confirm(cmd, verdict):
        brain.interrupt("user mouse_down")
        front.front = TERMINAL
        raise KeyboardInterrupt

    brain.gate.confirm = confirm
    try:
        dispatch(brain, "press return")
    except KeyboardInterrupt:
        pass
    assert sink.sent == [] and brain.interrupted.is_set() and brain.takeovers == 1
    assert brain._prompt_mouse == [] and brain._prompt_click is None


@pytest.fixture
def fine_clock(monkeypatch):
    """The loop's time.monotonic, strictly increasing. Windows' monotonic
    clock ticks every 15.6 ms, so a prompt answered at once in a test opens
    and closes on the same tick and has no moment inside it. A real prompt
    stays open far longer than one tick."""
    last = [float("-inf")]

    def monotonic():
        last[0] = max(time.monotonic(), last[0] + 1e-6)
        return last[0]

    monkeypatch.setattr(loop, "time", types.SimpleNamespace(**{**vars(time), "monotonic": monotonic}))


def test_a_late_handled_move_from_the_prompt_is_excused_with_the_click(fine_clock):
    # The loop handles a move stamped inside the prompt window after the
    # prompt closed (it was busy): it goes with the excused click.
    front = FakeFront()
    brain, sink, ks, sent_front = answering_brain(front, "user mouse_down")
    dispatch(brain, "press return")
    assert brain._asked_t < brain._answered_t
    brain.interrupt("user mouse_move", None, (brain._asked_t + brain._answered_t) / 2)
    assert not brain.interrupted.is_set() and brain.takeovers == 0


def test_a_late_handled_click_from_the_prompt_still_stops_the_run(fine_clock):
    front = FakeFront()
    brain, sink, ks, sent_front = answering_brain(front, "user mouse_down")
    dispatch(brain, "press return")
    assert brain._asked_t < brain._answered_t
    brain.interrupt("user mouse_down", None, (brain._asked_t + brain._answered_t) / 2)
    assert brain.interrupted.is_set() and brain.takeovers == 1


def test_moves_without_a_click_during_the_prompt_still_skip():
    # The user bumps the mouse and answers with Cmd-Tab / Alt-Tab: no click
    # brought the terminal forward, so the moves are a takeover (as before).
    front = FakeFront()
    brain, sink, ks, sent_front = answering_brain(front, "user mouse_move", then_front=None)
    front.front = TARGET
    t = dispatch(brain, "press return")
    assert sink.sent == [] and t.extra["skipped"] == "interrupted"


# ---------------------------------------------- public #3172: a transient target
class ClosingFront(FakeFront):
    """The target is a short-lived surface (`kind`: the Start-menu search, a
    menu, a popup) shown by the TARGET process. Any other window coming to the
    front closes it for good. Activating TARGET again still reads back TARGET
    in front (Windows reports the process, not the surface): the worst case,
    where typing would land in whatever that process shows now."""

    def __init__(self, kind, **kw):
        self.kind = kind
        self.open = True
        super().__init__(**kw)

    @property
    def front(self):
        return self._front

    @front.setter
    def front(self, pid):
        if pid != TARGET:
            self.open = False
        self._front = pid

    def transient_front(self):
        return self.kind if self.open and self._front == TARGET else None


@pytest.mark.parametrize("line", ['type "notepad"', "press return"])
@pytest.mark.parametrize("kind", ["search", "menu", "popup"])
def test_a_transient_target_that_closes_on_the_click_drops_the_line_and_types_nothing(kind, line):
    # The waiting line follows the Start-menu search (or a menu or popup).
    # The click that brings the terminal forward closes it, so after the
    # answer there is nothing to return to: the line is dropped with a reason
    # the planner reads, and nothing is activated or typed.
    front = ClosingFront(kind)
    brain, sink, ks, sent_front = answering_brain(front, "user mouse_down")
    t = dispatch(brain, line)
    assert sink.sent == [] and sent_front == [] and front.activated == []
    why = TARGET_CLOSED.format(what=TARGET_CLOSED_NAMES[kind])
    assert t.extra["error"] == why and "nothing was typed" in why
    assert any(why in f for f in brain.feedback)
    # Dropped for that reason, not skipped as a takeover: the click was the answer.
    assert t.extra.get("skipped") != "interrupted" and not brain.interrupted.is_set()


def test_a_transient_target_answered_without_a_click_is_dropped_too():
    # Alt-Tab to the terminal closes the Start-menu search the same way.
    front = ClosingFront("search")
    brain, sink, ks, sent_front = cli_brain(front)  # the answer brings the terminal forward
    t = dispatch(brain, 'type "notepad"')
    assert sink.sent == [] and front.activated == []
    assert t.extra["error"] == TARGET_CLOSED.format(what=TARGET_CLOSED_NAMES["search"])


def test_the_same_app_without_a_transient_surface_is_still_refocused():
    # The control: the same flow with a normal window as the target types
    # into it once it is back in front.
    front = ClosingFront(None)
    brain, sink, ks, sent_front = answering_brain(front, "user mouse_down")
    t = dispatch(brain, 'type "notepad"')
    assert sink.sent == [('type "notepad"', False)] and sent_front == [TARGET]
    assert front.activated == [TARGET] and "error" not in t.extra


def test_the_mac_reader_names_spotlight_and_the_menu_bar_extras(monkeypatch):
    app = focus.MacFrontApp()
    monkeypatch.setattr(app, "front_pid", lambda: 7)
    for bundle, kind in [
        ("com.apple.Spotlight", "search"),
        ("com.apple.controlcenter", "menu"),
        ("com.apple.notificationcenterui", "popup"),
        ("com.apple.TextEdit", None),
        (None, None),
    ]:
        monkeypatch.setattr(app, "bundle_id", lambda pid, b=bundle: b)
        assert app.transient_front() == kind, bundle


class FakeUser32:
    """The few user32 calls `WindowsFrontApp.transient_front` makes, for one
    foreground window."""

    def __init__(self, *, hwnd=1, flags=0, cls="Notepad", style=0, ex=0, owner=0):
        self.hwnd, self.flags, self.cls, self.style, self.ex, self.owner = hwnd, flags, cls, style, ex, owner

    def GetForegroundWindow(self):
        return self.hwnd

    def GetWindowThreadProcessId(self, hwnd, pid):
        if pid is not None:
            pid.value = 4242
        return 77

    def GetGUIThreadInfo(self, thread, info):
        info.flags = self.flags
        return True

    def GetClassNameW(self, hwnd, buf, size):
        buf.value = self.cls
        return len(self.cls)

    def GetWindowLongW(self, hwnd, index):
        return self.style if index == focus.GWL_STYLE else self.ex

    def GetWindow(self, hwnd, cmd):
        return self.owner


def fake_win32(user32):
    return types.SimpleNamespace(
        user32=user32,
        ctypes=types.SimpleNamespace(
            sizeof=lambda c: 0,
            byref=lambda o: o,
            create_unicode_buffer=lambda n: types.SimpleNamespace(value=""),
        ),
        wintypes=types.SimpleNamespace(DWORD=lambda *a: types.SimpleNamespace(value=0)),
        GUITHREADINFO=lambda cbSize: types.SimpleNamespace(flags=0),
    )


@pytest.mark.parametrize(
    ("window", "exe", "kind"),
    [
        (dict(flags=focus.GUI_POPUPMENUMODE), "notepad.exe", "menu"),  # a context menu is open
        (dict(flags=focus.GUI_INMENUMODE), "notepad.exe", "menu"),  # the menu bar is open
        (dict(cls=focus.MENU_CLASS), "notepad.exe", "menu"),
        (dict(), "searchhost.exe", "search"),  # Windows 11 Start-menu search
        (dict(), "startmenuexperiencehost.exe", "search"),
        (dict(style=focus.WS_POPUP, owner=5), "notepad.exe", "popup"),  # an owned drop-down
        (dict(style=focus.WS_POPUP, ex=focus.WS_EX_TOOLWINDOW), "app.exe", "popup"),
        (dict(style=focus.WS_POPUP | focus.WS_CAPTION, owner=5), "notepad.exe", None),  # a dialog
        (dict(style=focus.WS_POPUP), "code.exe", None),  # a frameless main window
        (dict(), "notepad.exe", None),
        (dict(hwnd=0), "notepad.exe", None),  # nothing in front
    ],
)
def test_the_windows_reader_names_menus_popups_and_the_start_search(monkeypatch, window, exe, kind):
    app = focus.WindowsFrontApp()
    monkeypatch.setattr(focus, "_win32", lambda: fake_win32(FakeUser32(**window)))
    monkeypatch.setattr(app, "bundle_id", lambda pid: exe)
    assert app.transient_front() == kind


def test_the_windows_reader_reports_none_when_user32_fails(monkeypatch):
    def broken():
        raise OSError("user32")

    monkeypatch.setattr(focus, "_win32", broken)
    assert focus.WindowsFrontApp().transient_front() is None


# ------------------------------- public #3172: a line that does not type, after the focus click
@pytest.mark.parametrize("kind", ["search", "menu", "popup"])
def test_a_click_line_whose_transient_target_closed_on_the_focus_click_is_dropped(kind):
    # A click (not typing) on a Start-menu search result: the click on the
    # terminal closed the search, so the line would land on whatever is
    # under the pointer now. Dropped, and nothing is activated or clicked.
    front = ClosingFront(kind)
    brain, sink, ks, sent_front = answering_brain(front, "user mouse_move", "user mouse_down")
    t = dispatch(brain, "click 10 10")
    assert sink.sent == [] and sent_front == [] and front.activated == []
    why = CLICK_TARGET_CLOSED.format(what=TARGET_CLOSED_NAMES[kind])
    assert t.extra["error"] == why and any(why in f for f in brain.feedback)
    assert t.extra.get("skipped") != "interrupted" and brain.takeovers == 0
    assert brain._refocus_target is None  # the next keyboard line is refused too


def test_a_click_line_whose_target_cannot_be_brought_back_after_the_focus_click_is_dropped(monkeypatch):
    # A normal window that went away on the click: activating it fails.
    no_wait(monkeypatch)
    front = FakeFront(obeys=False, accepts=False)
    brain, sink, ks, sent_front = answering_brain(front, "user mouse_down")
    t = dispatch(brain, "click 10 10")
    assert sink.sent == [] and t.extra["error"] == CLICK_TARGET_GONE
    assert front.activated == [TARGET] and brain.takeovers == 0


def test_a_click_line_after_the_focus_click_runs_with_its_target_in_front(monkeypatch):
    # The target survived the click: it is brought back first, so the click
    # line never lands on the terminal.
    no_wait(monkeypatch)
    front = ClosingFront(None)
    brain, sink, ks, sent_front = answering_brain(front, "user mouse_down")
    t = dispatch(brain, "click 10 10")
    assert "error" not in t.extra and len(sink.sent) == 1 and sent_front == [TARGET]
    assert front.activated == [TARGET]


def test_a_click_line_answered_without_a_click_is_not_refocused():
    # Answered with Alt-Tab or the keyboard only: no click was excused, so a
    # line that does not type runs as before (no activation).
    front = FakeFront()
    brain, sink, ks, sent_front = cli_brain(front)
    t = dispatch(brain, "click 10 10")
    assert "error" not in t.extra and len(sink.sent) == 1 and front.activated == []
