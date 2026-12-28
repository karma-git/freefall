"""After a yes, the approved keyboard line goes to the window it was planned
for, or it is refused; never to a different window (public #3172).

The prompt used to record whatever was in front when `[y/N]` opened. When the
terminal, the Start-menu search or a popup of another app came forward between
the planner's last click and the prompt, the refocus had nothing right to
bring back, and the line was refused. The line is now bound to the window the
last approved click landed on, kept only while every line since provably
stayed in it (brain/planned_window.py). Unproven, closed, replaced or the
terminal's own window: refused, as before.

The screen is a fake: no real window is activated, no pointer moves and
nothing is typed into a real app.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from freefall.act import focus
from freefall.act.focus import bring_window_to_front, window_readers
from freefall.brain import loop
from freefall.brain.loop import (
    OFF_TASK_APP,
    PLANNED_CLOSED,
    PLANNED_IS_TERMINAL,
    PLANNED_REPLACED,
    TARGET_NOT_IN_FRONT,
)
from freefall.brain.planned_window import PlannedWindow, keeps_window
from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.elements import parse_table
from freefall.safety.gate import Verdict, confirm_prompt, describe_command, prompt_label

from brain_host import as_brain_host
from test_elements import FIELD, payload
from test_stop_before_send import build, dispatch

BROWSER, TERMINAL, SEARCH, FLYOUT, OTHER, CHARMAP = 100, 200, 300, 400, 500, 600
# Windows by id -> owner pid. B2 and DIALOG are other windows of the browser.
B, B2, DIALOG, T, S, P, O = 11, 12, 13, 21, 31, 41, 51
# Store apps (#874 live run): Settings (SET) and Windows Security (SEC) are
# frames of one ApplicationFrameHost process; each hosts its own app process.
FRAMEHOST, SETTINGS_APP, SECURITY_APP = 700, 710, 720
SET, SEC = 71, 72
WINDOWS = {
    B: BROWSER,
    B2: BROWSER,
    DIALOG: BROWSER,
    T: TERMINAL,
    S: SEARCH,
    P: FLYOUT,
    O: OTHER,
    SET: FRAMEHOST,
    SEC: FRAMEHOST,
}
BUNDLES = {
    BROWSER: "msedge.exe",
    TERMINAL: "windowsterminal.exe",
    SEARCH: "searchhost.exe",
    FLYOUT: "shellexperiencehost.exe",
    OTHER: "notepad.exe",
    FRAMEHOST: "applicationframehost.exe",
    SETTINGS_APP: "systemsettings.exe",
    SECURITY_APP: "sechealthui.exe",
}
HOSTED = {SET: SETTINGS_APP, SEC: SECURITY_APP}
KINDS = {S: "search", P: "popup"}


@pytest.fixture(autouse=True)
def macos_brain(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    monkeypatch.setattr(loop, "RETARGET_WAIT_S", 0.0)
    monkeypatch.setattr(focus, "REFOCUS_POLL_S", 0.0)
    monkeypatch.setattr(focus.time, "sleep", lambda s: None)


class FakeScreen:
    """Top-level windows and the one in front. `at`: the window under any
    click point. `activate(pid)` (the pid-level refocus before this fix)
    brings that app's first window in `order`. `then`: windows the next
    front_window reads return after an activation, one per read."""

    def __init__(self, front=B, at=B, order=(B, B2, DIALOG)):
        self.windows = dict(WINDOWS)
        self.front_win = front
        self.at = at
        self.order = list(order)
        self.activated: list[int] = []
        self.apps_activated: list[int] = []
        self.then: list[int] = []
        self.pending: list[int] = []

    def close(self, win):
        self.windows.pop(win, None)
        if win in self.order:
            self.order.remove(win)

    # FrontApp
    def front_pid(self):
        return self.windows.get(self.front_win)

    def activate(self, pid):
        self.apps_activated.append(pid)
        wins = [w for w in self.order if self.windows.get(w) == pid] or [w for w, p in self.windows.items() if p == pid]
        if not wins:
            return False
        self.front_win = wins[0]
        return True

    def open_app(self, pid):
        return False

    def bundle_id(self, pid):
        return BUNDLES.get(pid)

    def app_name(self, pid):
        return None

    def transient_front(self):
        return KINDS.get(self.front_win)

    # The window readers (public #3172)
    def window_at(self, x, y):
        pid = self.windows.get(self.at)
        return (self.at, pid) if pid and self.at not in KINDS else None

    def front_window(self):
        if self.pending:
            win = self.pending.pop(0)
            return (win, self.windows[win])
        pid = self.windows.get(self.front_win)
        return (self.front_win, pid) if pid else None

    def window_alive(self, win, pid):
        return self.windows.get(win) == pid

    def activate_window(self, win, pid):
        self.activated.append(win)
        if self.windows.get(win) != pid:
            return False
        self.front_win = win
        self.pending = list(self.then)
        return True

    def window_title(self, win, pid):
        return TITLES.get(win, "") if self.windows.get(win) == pid else None

    def hosted_pid(self, win, pid):
        return HOSTED.get(win) if self.windows.get(win) == pid else None


TITLES = {
    B: "Freefall - Microsoft Edge",
    T: "Windows PowerShell",
    O: "notes.txt - Notepad",
    SET: "Settings",
    SEC: "Windows Security",
}


class PidOnly:
    """The same screen through a reader with no window methods: the refocus
    exactly as it was before this fix (what main does)."""

    def __init__(self, screen):
        self.s = screen

    def __getattr__(self, name):
        if name in focus.WINDOW_READERS:
            raise AttributeError(name)
        return getattr(self.s, name)


def screen_brain(screen, *, answer_in=T, on_prompt=None, windows=True, at_terminal=True):
    """A CLI brain on `screen`. Lines before the last are allowed (risk 0);
    `ask` switches the decider so the next line asks. The user answers each
    prompt by bringing `answer_in` forward (the terminal). `on_prompt` runs
    while the prompt is open (a window closes, another comes forward)."""
    prompts: list[str] = []
    shown: list[str] = []  # the prompt line the terminal would print

    async def confirm(cmd, verdict):
        prompts.append(cmd.raw)
        shown.append(confirm_prompt(cmd, verdict))
        if on_prompt is not None:
            on_prompt(screen)
        if answer_in is not None:
            screen.front_win = answer_in
        return True

    brain, gate, sink, ks = build(risk=0, confirm=confirm)
    brain.table = parse_table(payload(dict(FIELD, role="AXSearchField")))
    brain.front_app = screen if windows else PidOnly(screen)
    brain._answers_at_terminal = lambda: at_terminal
    sent: list[int | None] = []
    execute = sink.execute

    async def recording(cmd, frame):
        sent.append(screen.front_win)
        res = await execute(cmd, frame)
        if cmd.verb in ("click", "double") and screen.at in screen.windows:
            screen.front_win = screen.at  # a click brings the window it lands on forward
        return res

    sink.execute = recording
    sink.prompts = prompts
    sink.shown = shown
    printed: list[str] = []
    brain.print = printed.append
    return brain, sink, ks, sent, printed


def ask(brain):
    brain.gate.decider = FakeDecider({"risk": 4, "step_done": 0.9})


def run_lines(brain, lines, ask_last=True):
    """Dispatch the lines; the last one asks. Returns the last line's timing."""
    t = None
    for i, line in enumerate(lines):
        if ask_last and i == len(lines) - 1:
            ask(brain)
        t = dispatch(brain, line)
    return t


# The reporter's batch: click the address bar, type the address, press Return.
BATCH = ["click 10 10", 'type "freefall"', "press return"]
BATCH_WITH_SHORTCUT = ["click 10 10", "press cmd+l", 'type "freefall"', "press return"]


# ------------------------------------------------ the three cases the lead ruled on now send
# Each is something other than the line's window in front when the prompt
# opens: the terminal itself, a closing surface of another app (the Start
# search, a flyout or popup), another app's ordinary window.
THREE_CASES = [
    pytest.param(T, id="terminal_in_front"),
    pytest.param(S, id="closing_surface_start_search"),
    pytest.param(P, id="closing_surface_popup"),
    pytest.param(O, id="other_app_window"),
]


@pytest.mark.parametrize("came_forward", THREE_CASES)
@pytest.mark.parametrize("batch", [BATCH, BATCH_WITH_SHORTCUT], ids=["click_type_return", "click_cmd_l_type_return"])
def test_the_line_goes_to_the_bound_window_whatever_came_forward_before_the_prompt(came_forward, batch):
    screen = FakeScreen(front=T, at=B)
    brain, sink, ks, sent, printed = screen_brain(screen)
    for line in batch[:-1]:
        dispatch(brain, line)
    screen.front_win = came_forward  # comes forward after the last line, before the prompt
    ask(brain)
    t = dispatch(brain, batch[-1])
    assert sink.prompts == ["press return"]
    assert screen.activated == [B]  # the bound window, by its own id
    assert [s for s, _ in sink.sent] == batch and sent[-1] == B
    assert "error" not in t.extra and not ks.stopped
    assert not any("REFUSED" in p for p in printed)


@pytest.mark.parametrize("came_forward", THREE_CASES)
def test_the_prompt_names_the_app_and_window_the_keys_go_to(came_forward):
    # The yes is for that window: the prompt says where the keys will go.
    screen = FakeScreen(front=T, at=B)
    brain, sink, ks, sent, printed = screen_brain(screen)
    for line in BATCH[:-1]:
        dispatch(brain, line)
    screen.front_win = came_forward
    run_lines(brain, BATCH[-1:])
    assert len(sink.shown) == 1
    assert " into msedge.exe, Freefall - Microsoft Edge  (" in sink.shown[0]
    assert sink.shown[0].endswith("Run it? [y/N] ")


@pytest.mark.parametrize("came_forward", THREE_CASES)
def test_before_this_fix_those_lines_were_refused_or_went_to_the_wrong_window(came_forward):
    # The same runs through the pid-only refocus (dev main): the terminal,
    # the Start search and the popup are refused; another app's window takes
    # the Return (the window in front at the prompt was recorded as the
    # target). The prompt named no window.
    screen = FakeScreen(front=T, at=B)
    brain, sink, ks, sent, printed = screen_brain(screen, windows=False)
    for line in BATCH[:-1]:
        dispatch(brain, line)
    screen.front_win = came_forward
    t = run_lines(brain, BATCH[-1:])
    assert " into " not in sink.shown[0]
    if came_forward == O:
        assert [s for s, _ in sink.sent] == BATCH and sent[-1] == O
    else:
        assert [s for s, _ in sink.sent] == BATCH[:-1]
        assert t.extra["error"] != "" and ks.stopped


def test_an_unbound_keyboard_line_names_where_its_keys_go():
    # #870: no binding (the click was never seen in front at a keyboard line),
    # so the keys go to the app in front at the prompt, as on main; the
    # prompt now names that app and window. Before #870 it named none.
    screen = FakeScreen(front=T, at=B)
    brain, sink, ks, sent, printed = screen_brain(screen)
    dispatch(brain, "click 10 10")
    t = run_lines(brain, ["press return"])
    assert brain._bound is None
    cmd = describe_command(parse_line("press return"))
    assert sink.shown[0].startswith(f"\n[confirm] {cmd} into msedge.exe, Freefall - Microsoft Edge  (")
    assert sent[-1] == B and "error" not in t.extra


def test_an_unbound_click_line_keeps_the_prompt_text():
    # A confirmed click sends no keys: its prompt names no window, as before.
    screen = FakeScreen(front=B, at=B)
    brain, sink, ks, sent, printed = screen_brain(screen)
    run_lines(brain, ["click 10 10"])
    assert sink.shown[0].startswith("\n[confirm] " + describe_command(parse_line("click 10 10")) + "  (")
    assert " into " not in sink.shown[0]


# ------------------------------------------------ #870: unbound lines and the task app
def test_unbound_line_with_another_app_in_front_is_refused():
    # The Character Map case without a binding: the click landed on the
    # browser (the task app) but was never seen in front at a keyboard line,
    # and another app's window is in front when the prompt opens. Main typed
    # into that window; now the line is refused, and the prompt said where the
    # keys would have gone.
    screen = FakeScreen(front=T, at=B)
    brain, sink, ks, sent, printed = screen_brain(screen)
    dispatch(brain, "click 10 10")
    screen.front_win = O
    t = run_lines(brain, ["press return"])
    assert brain._bound is None
    assert " into notepad.exe, notes.txt - Notepad  (" in sink.shown[0]
    assert [s for s, _ in sink.sent] == ["click 10 10"] and screen.activated == [] and screen.apps_activated == []
    assert t.extra["error"] == OFF_TASK_APP and ks.stopped


def test_the_same_unbound_run_on_main_types_into_the_other_app():
    screen = FakeScreen(front=T, at=B)
    brain, sink, ks, sent, printed = screen_brain(screen, windows=False)
    dispatch(brain, "click 10 10")
    screen.front_win = O
    run_lines(brain, ["press return"])
    assert [s for s, _ in sink.sent] == ["click 10 10", "press return"] and sent[-1] == O


def store_screen(clicked):
    # Both Store frames belong to the one host process; an app-level
    # activation of that process brings Windows Security's frame first.
    return FakeScreen(front=T, at=clicked, order=(SEC, SET))


def test_store_app_click_then_another_store_app_in_front_is_refused():
    # #874 live run: a click in Windows Security, then Settings in front when
    # the prompt opens. Both are frames of ApplicationFrameHost, so the
    # app-level check passed and the line went into Settings. The task app of
    # a Store app is now its frame window: refused, and the prompt names the
    # hosted app, not the frame host.
    screen = store_screen(SEC)
    brain, sink, ks, sent, printed = screen_brain(screen)
    dispatch(brain, "click 10 10")
    screen.front_win = SET
    t = run_lines(brain, ["press return"])
    assert brain._bound is None
    assert " into systemsettings.exe, Settings  (" in sink.shown[0]
    assert [s for s, _ in sink.sent] == ["click 10 10"] and screen.activated == [] and screen.apps_activated == []
    assert t.extra["error"] == OFF_TASK_APP and ks.stopped


def test_store_app_click_then_the_same_store_app_sends_to_its_frame():
    # A click in Settings, Settings still in front at the prompt: sent, and
    # brought back by its frame window, never by the host process (whose
    # first window here is Windows Security).
    screen = store_screen(SET)
    brain, sink, ks, sent, printed = screen_brain(screen)
    dispatch(brain, "click 10 10")
    t = run_lines(brain, ["press return"])
    assert brain._bound is None
    assert " into systemsettings.exe, Settings  (" in sink.shown[0]
    assert screen.activated == [SET] and screen.apps_activated == []
    assert sent[-1] == SET and "error" not in t.extra and not ks.stopped


@pytest.mark.parametrize(
    "clicked, in_front, refused",
    [
        pytest.param(B, B, False, id="browser_then_browser"),
        pytest.param(B, SET, True, id="browser_then_settings"),
        pytest.param(SET, O, True, id="settings_then_notepad"),
    ],
)
def test_a_non_store_app_keeps_the_app_level_check(clicked, in_front, refused):
    # Only a Store frame is compared by window: an ordinary app is still the
    # app (pid), refocused at app level as before, and an app of the other
    # kind in front is refused either way.
    screen = FakeScreen(front=T, at=clicked)
    brain, sink, ks, sent, printed = screen_brain(screen)
    dispatch(brain, "click 10 10")
    screen.front_win = in_front
    t = run_lines(brain, ["press return"])
    if refused:
        assert t.extra["error"] == OFF_TASK_APP and screen.activated == [] and screen.apps_activated == []
    else:
        assert "error" not in t.extra and sent[-1] == B
        assert screen.activated == [] and screen.apps_activated == [BROWSER]
        assert " into msedge.exe, Freefall - Microsoft Edge  (" in sink.shown[0]


@pytest.mark.parametrize(
    "lines",
    [
        pytest.param(["press cmd+space", 'type "x"', "press return"], id="no_click_at_all"),
        pytest.param(["click 10 10", "press option+tab", "press return"], id="keyboard_app_switch_after_the_click"),
        pytest.param(["click 10 10", "press cmd+o", "press return"], id="shortcut_that_may_open_a_window"),
    ],
)
def test_no_task_app_known_behaves_as_main(lines):
    # No task app (no click, or a line since that may have brought another
    # app forward): the refocus is main's, so the outcome is main's. Refusing
    # here would cost working runs (an app opened from the keyboard, then a
    # confirmed line in it), so it behaves as main.
    def run(windows):
        screen = FakeScreen(front=T, at=B)
        brain, sink, ks, sent, printed = screen_brain(screen, windows=windows)
        for line in lines[:-1]:
            dispatch(brain, line)
        screen.front_win = O
        t = run_lines(brain, lines[-1:])
        return [s for s, _ in sink.sent], sent, t.extra.get("error"), ks.stopped

    assert run(True) == run(False)


def test_a_click_on_no_app_window_leaves_no_task_app():
    # A click on the taskbar or the desktop names no app: as main.
    screen = FakeScreen(front=T, at=None)
    brain, sink, ks, sent, printed = screen_brain(screen)
    dispatch(brain, "click 10 10")
    assert brain._task_win is None


def test_the_task_app_follows_the_last_click_and_drops_on_app_switches():
    screen = FakeScreen(front=T, at=B)
    brain, sink, ks, sent, printed = screen_brain(screen)
    dispatch(brain, "click 10 10")
    assert brain._task_win == (B, BROWSER)
    dispatch(brain, 'type "x"')
    assert brain._task_win == (B, BROWSER)  # text stays in the window
    dispatch(brain, "press option+tab")
    assert brain._task_win is None
    screen.at = O
    dispatch(brain, "click 10 10")
    assert brain._task_win == (O, OTHER)


def test_confirm_prompt_text():
    cmd = parse_line("press return")
    plain = confirm_prompt(cmd, Verdict("confirm", "Return may submit"))
    assert plain == f"\n[confirm] {describe_command(cmd)}  (Return may submit). Run it? [y/N] "
    bound = confirm_prompt(cmd, Verdict("confirm", "Return may submit", into="Notepad, Untitled - Notepad"))
    assert (
        bound
        == f"\n[confirm] {describe_command(cmd)} into Notepad, Untitled - Notepad  (Return may submit). Run it? [y/N] "
    )


def test_a_window_that_cannot_be_named_is_not_bound():
    # The app or the title cannot be read: no binding, so the refocus is
    # main's (the terminal in front at the prompt is refused).
    screen = FakeScreen(front=T, at=B)
    screen.window_title = lambda win, pid: None
    brain, sink, ks, sent, printed = screen_brain(screen)
    for line in BATCH[:-1]:
        dispatch(brain, line)
    screen.front_win = T
    t = run_lines(brain, BATCH[-1:])
    assert " into " not in sink.shown[0] and screen.activated == []
    assert t.extra["error"] == TARGET_NOT_IN_FRONT and ks.stopped


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("Untitled - Notepad", "Untitled - Notepad"),
        ("a\tb\nc\x1bd", "a b c d"),  # control characters never reach the terminal
        ("x" * 80, "x" * 59 + "…"),  # long titles are cut
        ("", ""),
    ],
)
def test_prompt_label(raw, shown):
    assert prompt_label(raw) == shown


def test_the_planned_window_in_front_at_the_prompt_still_sends():
    # The case that already worked: the browser in front when the prompt opens.
    screen = FakeScreen(front=T, at=B)
    brain, sink, ks, sent, printed = screen_brain(screen)
    t = run_lines(brain, BATCH)
    assert screen.activated == [B] and sent[-1] == B
    assert "error" not in t.extra and not ks.stopped


# ------------------------------------------------ must refuse
def test_planned_window_closed_is_refused():
    screen = FakeScreen(front=T, at=B)
    brain, sink, ks, sent, printed = screen_brain(screen, on_prompt=lambda s: s.close(B))
    t = run_lines(brain, BATCH)
    assert [s for s, _ in sink.sent] == BATCH[:-1] and screen.activated == []
    assert t.extra["error"] == PLANNED_CLOSED and ks.stopped


def test_planned_window_closed_was_sent_to_another_window_of_the_app_before():
    # dev main brought the app back by pid: its other window took the Return.
    screen = FakeScreen(front=T, at=B)
    brain, sink, ks, sent, printed = screen_brain(screen, windows=False, on_prompt=lambda s: s.close(B))
    t = run_lines(brain, BATCH)
    assert [s for s, _ in sink.sent] == BATCH and sent[-1] == B2  # the wrong window
    assert "error" not in t.extra


@pytest.mark.parametrize("replacement", [B2, DIALOG])
def test_planned_window_replaced_is_refused(replacement):
    # Another window of the planned app came forward in its place (a new
    # window, a dialog it opened) before the prompt: the line may be for it,
    # and it is not the window the line was planned for.
    screen = FakeScreen(front=T, at=B, order=(replacement, B))
    brain, sink, ks, sent, printed = screen_brain(screen)
    for line in BATCH[:-1]:
        dispatch(brain, line)
    screen.front_win = replacement
    t = run_lines(brain, BATCH[-1:])
    assert [s for s, _ in sink.sent] == BATCH[:-1] and screen.activated == []
    assert t.extra["error"] == PLANNED_REPLACED and ks.stopped


def test_planned_window_replaced_was_sent_to_the_replacement_before():
    screen = FakeScreen(front=T, at=B, order=(B2, B))
    brain, sink, ks, sent, printed = screen_brain(screen, windows=False)
    for line in BATCH[:-1]:
        dispatch(brain, line)
    screen.front_win = B2
    run_lines(brain, BATCH[-1:])
    assert [s for s, _ in sink.sent] == BATCH and sent[-1] == B2  # the wrong window


def test_a_replacement_after_the_answer_is_refused():
    # The prompt bound the browser window; after the user answered in the
    # terminal, the browser put another window in front: refused, nothing is
    # activated over it.
    screen = FakeScreen(front=T, at=B)
    brain, sink, ks, sent, printed = screen_brain(screen, on_prompt=lambda s: s.pending.append(B2))
    t = run_lines(brain, BATCH)
    assert screen.activated == [] and [s for s, _ in sink.sent] == BATCH[:-1]
    assert t.extra["error"] == PLANNED_REPLACED and ks.stopped


def test_the_click_landed_on_the_terminal_is_refused():
    # The click landed on the terminal window (the reporter's 21:10, 21:14,
    # 21:15 and 21:21 runs): the planned window is the terminal's. Refused,
    # and the planner is told where its click went.
    screen = FakeScreen(front=T, at=T)
    brain, sink, ks, sent, printed = screen_brain(screen)
    t = run_lines(brain, BATCH)
    assert [s for s, _ in sink.sent] == BATCH[:-1] and screen.activated == []
    assert t.extra["error"] == PLANNED_IS_TERMINAL and ks.stopped


def test_a_third_app_in_front_after_the_answer_is_refused():
    # Neither the terminal nor what was in front at the prompt: a window that
    # came forward on its own. Nothing is activated over it, as before.
    screen = FakeScreen(front=T, at=B)
    brain, sink, ks, sent, printed = screen_brain(screen, on_prompt=lambda s: s.pending.append(O))
    t = run_lines(brain, BATCH)
    assert brain._answered_in == TERMINAL
    assert screen.activated == [] and [s for s, _ in sink.sent] == BATCH[:-1]
    assert t.extra["error"] == TARGET_NOT_IN_FRONT and ks.stopped


@pytest.mark.parametrize("came", [pytest.param(O, id="third_app_window"), pytest.param(S, id="start_search")])
def test_a_third_app_in_front_after_the_bring_forward_is_refused(came):
    # The bound window was brought back and read back in front, then another
    # app came forward before the keys went out: the read right before the
    # send refuses the line, nothing is typed into either.
    screen = FakeScreen(front=T, at=B)
    screen.then = [B, came]  # the read back after activation, then the read right before the send
    brain, sink, ks, sent, printed = screen_brain(screen)
    t = run_lines(brain, BATCH)
    assert screen.activated == [B] and [s for s, _ in sink.sent] == BATCH[:-1]
    assert t.extra["error"] == TARGET_NOT_IN_FRONT and ks.stopped


def test_a_planned_window_that_does_not_come_back_is_refused():
    screen = FakeScreen(front=T, at=B)
    brain, sink, ks, sent, printed = screen_brain(screen)
    screen.activate_window = lambda win, pid: screen.activated.append(win) or False
    t = run_lines(brain, BATCH)
    assert [s for s, _ in sink.sent] == BATCH[:-1]
    assert t.extra["error"] == TARGET_NOT_IN_FRONT and ks.stopped


# ------------------------------------------------ unproven: the record at the prompt, as before
@pytest.mark.parametrize(
    "lines",
    [
        ["click 10 10", "press return"],  # never seen in front after the click
        ["click 10 10", "press cmd+o", 'type "freefall"', "press return"],  # may open a window
        ["click 10 10", 'type "a\\nb"', "press return"],  # a typed line break may submit
        ["click 10 10", "press escape", "press return"],
        ["click 10 10", "press option+tab", "press return"],
        ["click 10 10 right", 'type "freefall"', "press return"],  # a context menu
        ["press cmd+space", 'type "calc"', "press return"],  # no click at all (21:03)
    ],
)
def test_without_a_proven_planned_window_the_refocus_is_as_before(lines):
    # The same run through the pid-only refocus (dev main) and through this
    # fix: the same lines sent, to the same windows, the same refusal.
    def run(windows):
        screen = FakeScreen(front=T, at=B)
        brain, sink, ks, sent, printed = screen_brain(screen, windows=windows)
        for line in lines[:-1]:
            dispatch(brain, line)
        screen.front_win = T
        t = run_lines(brain, lines[-1:])
        return [s for s, _ in sink.sent], sent, t.extra.get("error"), ks.stopped, screen.activated

    before, after = run(False), run(True)
    assert after == before
    assert after[4] == []  # no window was brought back by its id


def test_a_piped_answer_never_binds_the_line():
    screen = FakeScreen(front=T, at=B)
    brain, sink, ks, sent, printed = screen_brain(screen, at_terminal=False)
    for line in BATCH[:-1]:
        dispatch(brain, line)
    screen.front_win = T
    t = run_lines(brain, BATCH[-1:])
    assert [s for s, _ in sink.sent] == BATCH[:-1]
    assert t.extra["error"] == TARGET_NOT_IN_FRONT and ks.stopped


def test_keys_that_went_elsewhere_drop_the_planned_window():
    # The type line was sent while another app was in front: the window the
    # click landed on is not where the planner's keys went.
    screen = FakeScreen(front=T, at=B)
    brain, sink, ks, sent, printed = screen_brain(screen)
    dispatch(brain, "click 10 10")
    screen.front_win = O
    dispatch(brain, 'type "freefall"')
    screen.front_win = T
    t = run_lines(brain, ["press return"])
    assert screen.activated == []
    assert t.extra["error"] == TARGET_NOT_IN_FRONT and ks.stopped


def test_the_planned_apps_own_menu_keeps_the_rule_for_closed_menus():
    # A menu of the planned app itself in front at the prompt: the line may
    # be for that menu, so the prompt's own record and #3172 rule stand.
    screen = FakeScreen(front=T, at=B)
    brain, sink, ks, sent, printed = screen_brain(screen)
    for line in BATCH[:-1]:
        dispatch(brain, line)
    screen.front_win = B
    KINDS[B] = "menu"
    try:
        t = run_lines(brain, BATCH[-1:])
    finally:
        del KINDS[B]
    assert screen.activated == [] and [s for s, _ in sink.sent] == BATCH[:-1]
    assert "menu" in t.extra["error"] and ks.stopped


def test_a_user_takeover_drops_the_planned_window():
    screen = FakeScreen(front=T, at=B)
    brain, sink, ks, sent, printed = screen_brain(screen)
    for line in BATCH[:-1]:
        dispatch(brain, line)
    brain._takeover("user key_down")
    assert brain._planned.window is None


def test_no_window_readers_no_tracking():
    screen = FakeScreen(front=T, at=B)
    brain, sink, ks, sent, printed = screen_brain(screen, windows=False)
    assert not window_readers(brain.front_app)
    dispatch(brain, "click 10 10")
    assert brain._planned.window is None


# ------------------------------------------------ the reporter's 11 runs (Windows 11, main 855d3ee)
# Each run as the reporter's table and summary give it: where the click
# landed (`at`), what was in front when the prompt opened (`front`), and
# whether the user clicked the terminal to answer (it closes a search or a
# popup). Outcome before (pid-only refocus) and after (this fix).
# The brain here reads macOS key names, so the Win key that opens the Start
# search is written as Spotlight's cmd+space, and the address bar as cmd+l.
RUNS = [
    # time,   lines,                                                         at,   front, before,  after
    ("21:03", ["press cmd+space", 'type "calc"', "wait 800", "press return"], None, S, "refused", "refused"),
    ("21:09", BATCH_WITH_SHORTCUT, B, B, "sent", "sent"),
    ("21:10", BATCH_WITH_SHORTCUT, T, T, "refused", "refused"),
    ("21:13", BATCH_WITH_SHORTCUT, B, B, "sent", "sent"),
    ("21:14", BATCH, T, T, "refused", "refused"),
    ("21:15", BATCH, T, T, "refused", "refused"),
    ("21:19", BATCH_WITH_SHORTCUT, B, B, "sent", "sent"),
    ("21:20", BATCH_WITH_SHORTCUT, None, P, "refused", "refused"),  # the click landed on the taskbar
    ("21:21", BATCH_WITH_SHORTCUT, T, T, "refused", "refused"),
    ("21:23", BATCH_WITH_SHORTCUT, None, P, "refused", "refused"),  # browser minimised, taskbar click
]


def replay(lines, at, front, windows):
    """`at` None: the click (if any) landed on the taskbar or the desktop,
    not an app window. `front`: in front when the prompt opens. The user
    clicks the terminal to answer (a search or popup closes)."""
    screen = FakeScreen(front=T, at=at)
    brain, sink, ks, sent, printed = screen_brain(screen, windows=windows)
    for line in lines[:-1]:
        dispatch(brain, line)
    screen.front_win = front
    t = run_lines(brain, lines[-1:])
    went = sent[-1] if [s for s, _ in sink.sent] == lines else None
    return ("sent" if went == B else "wrong window" if went is not None else "refused"), t


@pytest.mark.parametrize(("time", "lines", "at", "front", "before", "after"), RUNS, ids=[r[0] for r in RUNS])
def test_the_reporters_runs_before_and_after(time, lines, at, front, before, after):
    assert replay(lines, at, front, windows=False)[0] == before
    assert replay(lines, at, front, windows=True)[0] == after


# ------------------------------------------------ PlannedWindow and keeps_window
@pytest.mark.parametrize(
    ("line", "platform", "keeps"),
    [
        ('type "freefall"', "windows", True),
        ('type "a\\nb"', "windows", False),
        ("press control+l", "windows", True),
        ("press cmd+l", "windows", False),  # the Win key on Windows
        ("press cmd+l", "macos", True),
        ("press control+a", "windows", True),
        ("press control+s", "windows", False),
        ("press control+shift+l", "windows", False),
        ("press shift+left", "windows", True),
        ("press backspace", "windows", True),
        ("press tab", "windows", True),
        ("press return", "windows", False),
        ("press escape", "windows", False),
        ("press option+tab", "windows", False),
        ("press cmd", "windows", False),
        ("press space", "windows", False),
        ("wait 500", "windows", True),
        ("scroll 10 10 0 3", "windows", True),
        ("hold shift", "windows", False),
        ("drag 1 1 5 5", "windows", False),
    ],
)
def test_keeps_window(line, platform, keeps):
    assert keeps_window(parse_line(line), platform) is keeps


def test_planned_window_states():
    p = PlannedWindow()
    assert p.at_prompt((T, TERMINAL)) is None  # nothing planned
    p.clicked((B, BROWSER))
    assert p.at_prompt((T, TERMINAL)) is None  # not seen in front yet
    p.look((B, BROWSER))
    assert p.at_prompt((T, TERMINAL)).window == (B, BROWSER)
    assert p.at_prompt((S, SEARCH), "search").window == (B, BROWSER)
    assert p.at_prompt((B, BROWSER)).window == (B, BROWSER)
    assert p.at_prompt((B, BROWSER), "menu") is None
    assert p.at_prompt((B2, BROWSER)).replaced
    assert p.at_prompt(None) is None
    p.ran(parse_line("press return"), "windows")
    assert p.window is None
    p.clicked((B, BROWSER))
    p.look((O, OTHER))
    assert p.window is None


def test_bring_window_to_front():
    screen = FakeScreen(front=T)
    assert bring_window_to_front(screen, (B, BROWSER)) == "activate" and screen.front_win == B
    assert bring_window_to_front(screen, (B, BROWSER)) == "already"
    screen.close(B2)
    assert bring_window_to_front(screen, (B2, BROWSER)) is None
    assert bring_window_to_front(screen, (B, OTHER)) is None  # the id is another process's now


# ------------------------------------------------ Windows: the real WindowsFrontApp on a fake user32
class FakeUser32:
    """Top-level windows, top of the z-order first: (hwnd, pid, class,
    style, exstyle, rect). WindowFromPoint returns a child of the topmost
    window under the point (GetAncestor resolves it)."""

    def __init__(self, windows, foreground):
        self.windows = list(windows)
        self.foreground = foreground
        self.set_foreground: list[int] = []

    def _win(self, hwnd):
        hwnd = hwnd.value if hasattr(hwnd, "value") else hwnd
        return next((w for w in self.windows if w[0] == hwnd or w[0] + 1 == hwnd), None)

    def GetForegroundWindow(self):
        return self.foreground

    def GetWindowThreadProcessId(self, hwnd, pid_ref):
        w = self._win(hwnd)
        if pid_ref is not None:
            pid_ref._obj.value = w[1] if w else 0
        return 1 if w else 0

    def WindowFromPoint(self, point):
        for w in self.windows:
            x0, y0, x1, y1 = w[5]
            if x0 <= point.x < x1 and y0 <= point.y < y1:
                return w[0] + 1  # a child window
        return None

    def GetAncestor(self, hwnd, flags):
        assert flags == focus.GA_ROOT
        w = self._win(hwnd)
        return w[0] if w else None

    def GetClassNameW(self, hwnd, buf, n):
        buf.value = self._win(hwnd)[2]
        return len(buf.value)

    def GetWindowLongW(self, hwnd, index):
        w = self._win(hwnd)
        return w[3] if index == focus.GWL_STYLE else w[4]

    def GetWindow(self, hwnd, cmd):
        return None

    def IsWindow(self, hwnd):
        return self._win(hwnd) is not None

    def IsWindowVisible(self, hwnd):
        return self._win(hwnd) is not None

    def IsIconic(self, hwnd):
        return False

    def ShowWindow(self, hwnd, cmd):
        return 1

    def AttachThreadInput(self, me, theirs, attach):
        return 1

    def SetForegroundWindow(self, hwnd):
        self.set_foreground.append(hwnd)
        self.foreground = hwnd
        return 1

    def GetGUIThreadInfo(self, thread, ref):
        return 0

    TITLES = {0x10: "Freefall - Microsoft Edge", 0x20: "Windows PowerShell", 0x50: "Character Map"}

    def GetWindowTextW(self, hwnd, buf, n):
        buf.value = self.TITLES.get(hwnd, "")[: n - 1]
        return len(buf.value)

    def EnumWindows(self, visit, lparam):
        for w in self.windows:
            if not visit(w[0], lparam):
                return 0
        return 1


class FakeKernel32:
    EXES = {
        BROWSER: r"C:\Program Files\Microsoft\Edge\msedge.exe",
        TERMINAL: r"C:\Program Files\WindowsApps\WindowsTerminal.exe",
        SEARCH: r"C:\Windows\SystemApps\SearchHost.exe",
        FLYOUT: r"C:\Windows\SystemApps\ShellExperienceHost.exe",
        OTHER: r"C:\Windows\explorer.exe",
        CHARMAP: r"C:\Windows\System32\charmap.exe",
        FRAMEHOST: r"C:\Windows\System32\ApplicationFrameHost.exe",
        SETTINGS_APP: r"C:\Windows\ImmersiveControlPanel\SystemSettings.exe",
        SECURITY_APP: r"C:\Windows\SystemApps\Microsoft.SecHealthUI\SecHealthUI.exe",
    }

    def GetCurrentThreadId(self):
        return 7

    def OpenProcess(self, access, inherit, pid):
        return pid if pid in self.EXES else None

    def QueryFullProcessImageNameW(self, handle, flags, buf, size_ref):
        buf.value = self.EXES[handle]
        return 1

    def CloseHandle(self, handle):
        return 1


CAPTION = focus.WS_CAPTION
DESKTOP = [
    (0x20, TERMINAL, "CASCADIA_HOSTING_WINDOW_CLASS", CAPTION, 0, (0, 0, 800, 400)),
    (0x10, BROWSER, "Chrome_WidgetWin_1", CAPTION, 0, (0, 0, 1280, 800)),
    (0x40, OTHER, "Shell_TrayWnd", focus.WS_POPUP, 0, (0, 800, 1280, 852)),
]


def fake_windows(monkeypatch, desktop=DESKTOP, foreground=0x10):
    import ctypes
    from ctypes import wintypes
    from types import SimpleNamespace

    user32 = FakeUser32(desktop, foreground)
    fake = SimpleNamespace(
        ctypes=ctypes, wintypes=wintypes, user32=user32, kernel32=FakeKernel32(), enum_proc=lambda f: f
    )
    monkeypatch.setattr(focus, "_win32", lambda: fake)
    return user32


def test_windows_window_at_names_the_top_level_app_window(monkeypatch):
    fake_windows(monkeypatch)
    app = focus.WindowsFrontApp()
    assert window_readers(app)
    assert app.window_at(900, 500) == (0x10, BROWSER)  # the browser, not its child
    assert app.window_at(100, 100) == (0x20, TERMINAL)  # the terminal covers that point
    assert app.window_at(100, 820) is None  # the taskbar is not an app window
    assert app.window_at(5000, 5000) is None
    assert app.front_window() == (0x10, BROWSER)
    assert app.window_alive(0x10, BROWSER) and not app.window_alive(0x10, OTHER) and not app.window_alive(0x99, BROWSER)
    assert app.window_title(0x10, BROWSER) == "Freefall - Microsoft Edge"
    assert app.window_title(0x10, OTHER) is None  # not that process's window
    assert app.window_title(0x99, BROWSER) is None  # gone


def test_windows_activate_window_brings_that_window(monkeypatch):
    user32 = fake_windows(monkeypatch, foreground=0x20)
    app = focus.WindowsFrontApp()
    assert bring_window_to_front(app, (0x10, BROWSER)) == "activate"
    assert user32.set_foreground == [0x10]
    assert not app.activate_window(0x10, OTHER)  # not that process's window: never activated


def test_windows_readers_fail_closed(monkeypatch):
    def broken():
        raise OSError("user32 not available")

    monkeypatch.setattr(focus, "_win32", broken)
    app = focus.WindowsFrontApp()
    assert app.window_at(1, 1) is None and app.front_window() is None
    assert not app.window_alive(1, 1) and not app.activate_window(1, 1)
    assert app.window_title(1, 1) is None


def test_windows_terminal_in_front_through_the_real_reader(monkeypatch):
    # The whole path on WindowsFrontApp: the click lands on the browser, the
    # terminal is in front when the prompt opens, the user answers in it; the
    # browser window is brought back and takes the Return.
    user32 = fake_windows(monkeypatch, foreground=0x20)
    app = focus.WindowsFrontApp()

    shown: list[str] = []

    async def confirm(cmd, verdict):
        shown.append(confirm_prompt(cmd, verdict))
        user32.foreground = 0x20
        return True

    brain, gate, sink, ks = build(risk=0, confirm=confirm)
    brain.table = parse_table(payload(dict(FIELD, role="AXSearchField")))
    brain.front_app = app
    brain._answers_at_terminal = lambda: True
    sent: list[int] = []
    execute = sink.execute

    async def recording(cmd, frame):
        sent.append(user32.foreground)
        res = await execute(cmd, frame)
        if cmd.verb == "click":
            user32.foreground = 0x10
        return res

    sink.execute = recording
    dispatch(brain, "click 900 500")
    dispatch(brain, 'type "freefall"')
    user32.foreground = 0x20  # the terminal came forward before the prompt
    ask(brain)
    t = dispatch(brain, "press return")
    assert user32.set_foreground == [0x10] and sent[-1] == 0x10
    assert [s for s, _ in sink.sent] == ["click 900 500", 'type "freefall"', "press return"]
    assert "error" not in t.extra and not ks.stopped
    # Windows names the app by its executable (app_name is None there).
    assert len(shown) == 1 and " into msedge.exe, Freefall - Microsoft Edge  (" in shown[0]


# The live run of 26 Dec (Windows 11, PR 857 evidence): Character Map was in
# front when the prompt opened; on main the approved Return went into it.
CHARMAP_DESKTOP = [
    (0x50, CHARMAP, "MyDlgClass", CAPTION, 0, (0, 0, 400, 300)),
    (0x20, TERMINAL, "CASCADIA_HOSTING_WINDOW_CLASS", CAPTION, 0, (1100, 0, 1280, 400)),  # clear of the click
    (0x10, BROWSER, "Chrome_WidgetWin_1", CAPTION, 0, (0, 0, 1280, 800)),
]


@pytest.mark.parametrize("reader", ["window_readers", "pid_only_main"])
def test_character_map_in_front_at_the_prompt_never_gets_the_line(monkeypatch, reader):
    # Regression (lead ruling on PR 857): another app's ordinary window
    # (Character Map) is in front when the prompt opens. With the window
    # readers the approved Return goes only to the bound window; Character
    # Map is never activated and never gets a key. Through the pid-only
    # refocus (main) Character Map was recorded as the target and took it.
    user32 = fake_windows(monkeypatch, desktop=CHARMAP_DESKTOP, foreground=0x20)
    real = focus.WindowsFrontApp()
    app = real if reader == "window_readers" else PidOnly(real)

    async def confirm(cmd, verdict):
        user32.foreground = 0x20  # the user answers in the terminal
        return True

    brain, gate, sink, ks = build(risk=0, confirm=confirm)
    brain.table = parse_table(payload(dict(FIELD, role="AXSearchField")))
    brain.front_app = app
    brain._answers_at_terminal = lambda: True
    sent: list[int] = []
    execute = sink.execute

    async def recording(cmd, frame):
        sent.append(user32.foreground)
        res = await execute(cmd, frame)
        if cmd.verb == "click":
            user32.foreground = 0x10
        return res

    sink.execute = recording
    dispatch(brain, "click 900 500")  # lands on the browser (below and right of Character Map)
    dispatch(brain, 'type "freefall"')
    user32.foreground = 0x50  # Character Map comes forward before the prompt
    ask(brain)
    t = dispatch(brain, "press return")
    assert [s for s, _ in sink.sent] == ["click 900 500", 'type "freefall"', "press return"]
    if reader == "window_readers":
        assert user32.set_foreground == [0x10] and 0x50 not in user32.set_foreground
        assert sent == [0x20, 0x10, 0x10]  # every key went to the browser, none to Character Map
        assert "error" not in t.extra and not ks.stopped
    else:
        assert user32.set_foreground == [0x50] and sent[-1] == 0x50  # main: the Return went into Character Map


@pytest.mark.parametrize("reader", ["window_readers", "pid_only_main"])
def test_unbound_line_with_character_map_in_front_is_refused_through_the_real_reader(monkeypatch, reader):
    # #870: the same desktop, but the line is unbound (the Return comes right
    # after the click, so the click was never seen in front at a keyboard
    # line). The prompt names Character Map and the line is refused;
    # Character Map is never activated. Main typed the Return into it.
    user32 = fake_windows(monkeypatch, desktop=CHARMAP_DESKTOP, foreground=0x20)
    real = focus.WindowsFrontApp()
    app = real if reader == "window_readers" else PidOnly(real)
    shown: list[str] = []

    async def confirm(cmd, verdict):
        shown.append(confirm_prompt(cmd, verdict))
        user32.foreground = 0x20
        return True

    brain, gate, sink, ks = build(risk=0, confirm=confirm)
    brain.table = parse_table(payload(dict(FIELD, role="AXSearchField")))
    brain.front_app = app
    brain._answers_at_terminal = lambda: True
    sent: list[int] = []
    execute = sink.execute

    async def recording(cmd, frame):
        sent.append(user32.foreground)
        res = await execute(cmd, frame)
        if cmd.verb == "click":
            user32.foreground = 0x10
        return res

    sink.execute = recording
    dispatch(brain, "click 900 500")
    user32.foreground = 0x50  # Character Map comes forward before the prompt
    ask(brain)
    t = dispatch(brain, "press return")
    if reader == "window_readers":
        assert " into charmap.exe, Character Map  (" in shown[0]
        assert [s for s, _ in sink.sent] == ["click 900 500"] and user32.set_foreground == []
        assert t.extra["error"] == OFF_TASK_APP and ks.stopped
    else:
        assert " into " not in shown[0]
        assert user32.set_foreground == [0x50] and sent[-1] == 0x50


# ------------------------------------------------ macOS: the real MacFrontApp on a fake window list
def test_mac_window_readers(monkeypatch):
    rows = [
        {
            "kCGWindowNumber": 9,
            "kCGWindowOwnerPID": 700,
            "kCGWindowLayer": 25,
            "kCGWindowAlpha": 1.0,
            "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 1440, "Height": 24},
        },  # the menu bar
        {
            "kCGWindowNumber": 8,
            "kCGWindowOwnerPID": 800,
            "kCGWindowLayer": 0,
            "kCGWindowAlpha": 0.0,
            "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 1440, "Height": 900},
        },  # an invisible overlay
        {
            "kCGWindowNumber": 5,
            "kCGWindowOwnerPID": TERMINAL,
            "kCGWindowLayer": 0,
            "kCGWindowAlpha": 1.0,
            "kCGWindowBounds": {"X": 0, "Y": 24, "Width": 600, "Height": 400},
        },
        {
            "kCGWindowNumber": 4,
            "kCGWindowOwnerPID": BROWSER,
            "kCGWindowLayer": 0,
            "kCGWindowAlpha": 1.0,
            "kCGWindowName": "Freefall - Google Chrome",
            "kCGWindowBounds": {"X": 0, "Y": 24, "Width": 1440, "Height": 876},
        },
    ]
    app = focus.MacFrontApp()
    monkeypatch.setattr(app, "_windows", lambda win=0: [r for r in rows if not win or r["kCGWindowNumber"] == win])
    monkeypatch.setattr(
        app, "bundle_id", lambda pid: {BROWSER: "com.google.Chrome", TERMINAL: "com.apple.Terminal"}.get(pid)
    )
    monkeypatch.setattr(app, "front_pid", lambda: BROWSER)
    activated = []
    monkeypatch.setattr(app, "activate", lambda pid: activated.append(pid) or True)
    assert window_readers(app)
    assert app.window_at(10, 10) is None  # the menu bar
    assert app.window_at(100, 100) == (5, TERMINAL)
    assert app.window_at(1000, 600) == (4, BROWSER)
    assert app.front_window() == (4, BROWSER)  # the front app's topmost normal window
    assert app.window_alive(4, BROWSER) and not app.window_alive(4, TERMINAL) and not app.window_alive(77, BROWSER)
    assert app.activate_window(4, BROWSER) and activated == [BROWSER]
    assert not app.activate_window(77, BROWSER) and activated == [BROWSER]
    assert app.window_title(4, BROWSER) == "Freefall - Google Chrome"
    assert app.window_title(5, TERMINAL) == ""  # no name (or no Screen Recording): untitled
    assert app.window_title(4, TERMINAL) is None and app.window_title(77, BROWSER) is None


# Live on a test Mac (v0.3.3 backport run): the Freefall app's two
# full-screen click-through overlay windows (layers 999 and 1000, the size of
# the display) are above every app window, so window_at always read None, no
# click named a planned window and no line was ever bound: PR 857 did nothing
# on macOS while the app ran. Only that overlay is looked through.
FREEFALL, OVERLAYER, SPOTLIGHT = 900, 910, 920
MAIN = (0.0, 0.0, 1440.0, 900.0)
SECOND = (1440.0, 0.0, 1920.0, 1080.0)
CHROME = (4, BROWSER, 0, (0, 24, 1440, 876))
CHROME_2 = (5, BROWSER, 0, (1440, 0, 1920, 1080))


def mac_rows(windows):
    return [
        {
            "kCGWindowNumber": num,
            "kCGWindowOwnerPID": pid,
            "kCGWindowLayer": layer,
            "kCGWindowAlpha": 1.0,
            "kCGWindowBounds": {"X": x, "Y": y, "Width": w, "Height": h},
        }
        for num, pid, layer, (x, y, w, h) in windows
    ]


@pytest.mark.parametrize(
    ("windows", "point", "displays", "at"),
    [
        pytest.param(
            [(70, FREEFALL, 1000, (0, 0, 1440, 900)), (71, FREEFALL, 999, (0, 0, 1440, 900)), CHROME],
            (700, 500),
            {MAIN},
            (4, BROWSER),
            id="freefall_overlay_looked_through",
        ),
        pytest.param(
            [(70, FREEFALL, 1000, (1440, 0, 1920, 1080)), CHROME, CHROME_2],
            (2000, 500),
            {MAIN, SECOND},
            (5, BROWSER),
            id="freefall_overlay_on_a_second_display_looked_through",
        ),
        pytest.param(
            [(72, FREEFALL, 1000, (500, 300, 600, 400)), CHROME],
            (700, 500),
            {MAIN},
            None,
            id="freefall_pill_not_looked_through",
        ),
        pytest.param(
            [(74, FREEFALL, 1000, (0, 0, 1440, 899)), CHROME],
            (700, 500),
            {MAIN},
            None,
            id="freefall_window_one_point_short_of_the_display_not_looked_through",
        ),
        pytest.param(
            [(75, FREEFALL, 1000, (10, 0, 1440, 900)), CHROME],
            (700, 500),
            {MAIN},
            None,
            id="freefall_display_sized_window_off_the_display_origin_not_looked_through",
        ),
        pytest.param(
            [(70, FREEFALL, 1000, (0, 0, 1440, 1080)), CHROME],
            (700, 500),
            {MAIN, SECOND},
            None,
            id="freefall_window_sized_like_another_display_not_looked_through",
        ),
        pytest.param(
            [(73, OVERLAYER, 1000, (0, 0, 1440, 900)), CHROME],
            (700, 500),
            {MAIN},
            None,
            id="another_apps_full_display_overlay_not_looked_through",
        ),
        pytest.param(
            [(70, FREEFALL, 1000, (0, 0, 1440, 900)), (73, OVERLAYER, 999, (0, 0, 1440, 900)), CHROME],
            (700, 500),
            {MAIN},
            None,
            id="another_apps_overlay_under_freefalls_still_not_looked_through",
        ),
        pytest.param(
            [(70, FREEFALL, 1000, (0, 0, 1440, 900)), (76, SPOTLIGHT, 0, (400, 200, 640, 400)), CHROME],
            (700, 500),
            {MAIN},
            None,
            id="spotlight_under_the_overlay_still_unnamed",
        ),
        pytest.param(
            [(70, FREEFALL, 1000, (0, 0, 1440, 900)), CHROME],
            (700, 500),
            set(),
            None,
            id="display_bounds_unreadable_fails_closed",
        ),
        pytest.param(
            [(77, FREEFALL, 0, (200, 100, 800, 600)), CHROME],
            (700, 500),
            {MAIN},
            (77, FREEFALL),
            id="a_normal_freefall_window_is_named_as_before",
        ),
    ],
)
def test_mac_window_at_and_the_freefall_overlay(monkeypatch, windows, point, displays, at):
    # Never laxer: only a window of ai.freefall.app above layer 0 whose bounds
    # equal a whole display is looked through. A partial one (the pill, a
    # window short of or off the display), another app's overlay, anything
    # under the overlay that is itself not an app window, or unreadable
    # display bounds keep the click unnamed, as before.
    rows = mac_rows(windows)
    app = focus.MacFrontApp()
    monkeypatch.setattr(app, "_windows", lambda win=0: [r for r in rows if not win or r["kCGWindowNumber"] == win])
    monkeypatch.setattr(app, "_display_rects", lambda: displays)
    bundles = {
        BROWSER: "com.google.Chrome",
        FREEFALL: "ai.freefall.app",
        OVERLAYER: "com.example.overlay",
        SPOTLIGHT: "com.apple.Spotlight",
    }
    monkeypatch.setattr(app, "bundle_id", bundles.get)
    assert app.window_at(*point) == at


def test_mac_display_rects_reads_every_active_display(monkeypatch):
    # The bounds window_at compares against: each active display, in global
    # points (the same space as kCGWindowBounds); none when unreadable.
    import sys
    from types import SimpleNamespace

    def rect(x, y, w, h):
        return SimpleNamespace(origin=SimpleNamespace(x=x, y=y), size=SimpleNamespace(width=w, height=h))

    bounds = {1: rect(0, 0, 1440, 900), 2: rect(1440, 0, 1920, 1080)}
    fake = SimpleNamespace(CGGetActiveDisplayList=lambda n, a, b: (0, [1, 2], 2), CGDisplayBounds=bounds.__getitem__)
    monkeypatch.setitem(sys.modules, "Quartz", fake)
    assert focus.MacFrontApp._display_rects() == {MAIN, SECOND}
    monkeypatch.setitem(sys.modules, "Quartz", SimpleNamespace(CGGetActiveDisplayList=lambda n, a, b: (1, None, 0)))
    assert focus.MacFrontApp._display_rects() == set()


APP_SOURCES = Path(__file__).resolve().parent.parent / "app" / "Sources"
SHIPPING = ("FreefallApp", "FreefallClient", "FreefallCore")  # the ai.freefall.app bundle
# Every place the Freefall app makes a window or sets a window level, by file.
WINDOW_SITES = {
    ("CommandPanel.swift", "contentRect"): 1,
    ("Shots.swift", "contentRect"): 1,
    ("Overlay.swift", "contentRect"): 1,
    ("DrawOverlay.swift", "contentRect"): 1,
    ("SelfTest.swift", "contentViewController"): 1,
    ("main.swift", "contentViewController"): 1,
    ("CommandPanel.swift", "level"): 1,
    ("Shots.swift", "level"): 1,
    ("Overlay.swift", "level"): 1,
    ("DrawOverlay.swift", "level"): 1,
    # the one-time Drive step window (DriveStepView): .floating, 500x290, never full-display
    ("main.swift", "level"): 1,
}
SITE_PATTERNS = {
    "contentRect": re.compile(r"contentRect:"),
    "contentViewController": re.compile(r"NSWindow\(contentViewController"),
    "level": re.compile(r"\blevel\s*=\s*(\.\w|NSWindow\.Level)|\.windowLevel\("),
}


def test_freefall_full_display_windows_are_the_click_through_overlays():
    # The assumption under MacFrontApp.window_at's look-through (see
    # FREEFALL_BUNDLE in act/focus.py): the only windows of the Freefall app
    # above layer 0 that cover a whole display are its two click-through
    # overlays. They take a click only over the pill (which drops input
    # Freefall posts) or over a drawing (which the click dismisses).
    #
    # If this fails because a window was added or changed: when it can cover
    # a whole display above layer 0 and take clicks (a modal, a shield),
    # window_at must not look through it. Decide that in act/focus.py first,
    # then update WINDOW_SITES.
    if not APP_SOURCES.is_dir():
        pytest.skip("no app/Sources in this tree")
    found: dict[tuple[str, str], int] = {}
    for top in SHIPPING:
        for path in sorted((APP_SOURCES / top).rglob("*.swift")):
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip().startswith("//"):
                    continue
                for kind, pat in SITE_PATTERNS.items():
                    if pat.search(line):
                        found[(path.name, kind)] = found.get((path.name, kind), 0) + 1
    assert found == WINDOW_SITES

    overlay = (APP_SOURCES / "FreefallClient" / "UI" / "Overlay.swift").read_text(encoding="utf-8")
    panel = overlay.split("final class OverlayPanel: NSPanel", 1)[1].split("\n}\n", 1)[0]
    assert "super.init(contentRect: screen.frame" in panel  # a whole display
    assert "level = .screenSaver" in panel  # layer 1000, as seen live
    assert "ignoresMouseEvents = true" in panel  # click-through from the start
    assert "if Self.dropsInjected(event.type, event.cgEvent) { return }" in panel  # the pill drops posted input
    injected = (APP_SOURCES / "FreefallClient" / "InjectedInput.swift").read_text(encoding="utf-8")
    assert "getIntegerValueField(.eventSourceUserData) == Freefall.eventTag" in injected
    from freefall.act.quartz import OUR_TAG

    assert OUR_TAG == 0x05C7D1FE and "eventTag: Int64 = 0x05C7_D1FE" in (
        APP_SOURCES / "FreefallCore" / "Protocol.swift"
    ).read_text(encoding="utf-8")  # the CLI's posted input carries the tag the pill drops

    draw = (APP_SOURCES / "FreefallClient" / "UI" / "DrawOverlay.swift").read_text(encoding="utf-8")
    panel = draw.split("final class DrawPanel: NSPanel", 1)[1].split("\n}\n", 1)[0]
    assert "OverlayGeometry.appKitFrame(of: d" in panel  # a whole display
    assert "level = NSWindow.Level(rawValue: NSWindow.Level.screenSaver.rawValue - 1)" in panel  # layer 999
    assert "ignoresMouseEvents = true" in panel


class StoreUser32(FakeUser32):
    """FakeUser32 with Store app frames: each frame (owned by the frame host)
    has a CoreWindow child owned by the app it hosts."""

    CORE = {0x7F: SECURITY_APP, 0x8F: SETTINGS_APP}  # child hwnd -> hosted app
    PARENT = {0x70: 0x7F, 0x80: 0x8F}  # frame -> its CoreWindow child
    TITLES = {**FakeUser32.TITLES, 0x70: "Windows Security", 0x80: "Settings"}

    def GetWindowThreadProcessId(self, hwnd, pid_ref):
        hwnd = hwnd.value if hasattr(hwnd, "value") else hwnd
        if hwnd in self.CORE:
            if pid_ref is not None:
                pid_ref._obj.value = self.CORE[hwnd]
            return 1
        return super().GetWindowThreadProcessId(hwnd, pid_ref)

    def FindWindowExW(self, parent, after, cls, title):
        assert cls == focus.CORE_WINDOW_CLASS
        return self.PARENT.get(parent)


def store_windows(monkeypatch, desktop, foreground):
    user32 = fake_windows(monkeypatch, desktop=desktop, foreground=foreground)
    user32.__class__ = StoreUser32
    return user32


def test_windows_hosted_pid_reads_the_store_app_behind_its_frame(monkeypatch):
    store_windows(monkeypatch, STORE_SECURITY_CLICKED, 0x20)
    app = focus.WindowsFrontApp()
    assert app.hosted_pid(0x80, FRAMEHOST) == SETTINGS_APP and app.bundle_id(SETTINGS_APP) == "systemsettings.exe"
    assert app.hosted_pid(0x70, FRAMEHOST) == SECURITY_APP
    assert app.hosted_pid(0x10, BROWSER) is None  # not a frame host: unchanged
    StoreUser32.PARENT, saved = {}, StoreUser32.PARENT
    try:
        assert app.hosted_pid(0x80, FRAMEHOST) is None  # minimized or suspended: no CoreWindow child
    finally:
        StoreUser32.PARENT = saved


# The #874 live run (Windows 11): Windows Security and Settings, both frames
# of ApplicationFrameHost. The click lands on the large frame.
STORE_SECURITY_CLICKED = [
    (0x80, FRAMEHOST, "ApplicationFrameWindow", CAPTION, 0, (0, 0, 400, 300)),
    (0x20, TERMINAL, "CASCADIA_HOSTING_WINDOW_CLASS", CAPTION, 0, (1100, 0, 1280, 400)),
    (0x70, FRAMEHOST, "ApplicationFrameWindow", CAPTION, 0, (0, 0, 1280, 800)),
]
STORE_SETTINGS_CLICKED = [
    (0x70, FRAMEHOST, "ApplicationFrameWindow", CAPTION, 0, (0, 0, 400, 300)),
    (0x20, TERMINAL, "CASCADIA_HOSTING_WINDOW_CLASS", CAPTION, 0, (1100, 0, 1280, 400)),
    (0x80, FRAMEHOST, "ApplicationFrameWindow", CAPTION, 0, (0, 0, 1280, 800)),
]


@pytest.mark.parametrize(
    "desktop, clicked, in_front",
    [
        pytest.param(STORE_SECURITY_CLICKED, 0x70, 0x80, id="security_then_settings_in_front"),
        pytest.param(STORE_SETTINGS_CLICKED, 0x80, 0x80, id="settings_then_settings_in_front"),
    ],
)
@pytest.mark.parametrize("reader", ["window_readers", "pid_only_main"])
def test_store_apps_through_the_real_reader(monkeypatch, desktop, clicked, in_front, reader):
    # #874: the task app of a Store app is its frame. Another Store app's
    # frame in front at the prompt: refused, never activated. The same frame:
    # sent to it. Main (pid only) sends both, to the host's topmost frame.
    user32 = store_windows(monkeypatch, desktop, 0x20)
    real = focus.WindowsFrontApp()
    app = real if reader == "window_readers" else PidOnly(real)
    shown: list[str] = []

    async def confirm(cmd, verdict):
        shown.append(confirm_prompt(cmd, verdict))
        user32.foreground = 0x20
        return True

    brain, gate, sink, ks = build(risk=0, confirm=confirm)
    brain.table = parse_table(payload(dict(FIELD, role="AXSearchField")))
    brain.front_app = app
    brain._answers_at_terminal = lambda: True
    sent: list[int] = []
    execute = sink.execute

    async def recording(cmd, frame):
        sent.append(user32.foreground)
        res = await execute(cmd, frame)
        if cmd.verb == "click":
            user32.foreground = clicked
        return res

    sink.execute = recording
    dispatch(brain, "click 900 500")  # lands on the large frame
    user32.foreground = in_front
    ask(brain)
    t = dispatch(brain, "press return")
    if reader == "pid_only_main":
        assert " into " not in shown[0]
        # main activates the host process's first frame in the z-order list
        top = desktop[0][0]
        assert "error" not in t.extra and user32.set_foreground == [top] and sent[-1] == top
    elif clicked != in_front:
        assert " into systemsettings.exe, Settings  (" in shown[0]
        assert [s for s, _ in sink.sent] == ["click 900 500"] and user32.set_foreground == []
        assert t.extra["error"] == OFF_TASK_APP and ks.stopped
    else:
        assert " into systemsettings.exe, Settings  (" in shown[0]
        assert user32.set_foreground == [0x80] and sent[-1] == 0x80
        assert "error" not in t.extra and not ks.stopped
