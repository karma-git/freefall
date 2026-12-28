"""Instant "press <name>" and "click <name>": one control by its name, with no
model, only where the brain can read the front window. Idea credited to Dardo
(github.com/manurueda/dardo, MIT); our own code.

What must hold (docs/instant.md):
- A key or chord stays a key press: "press return", "press cmd+t", "press
  escape" never resolve to a button, quoted or not.
- It resolves only on exactly one pressable control of that whole name
  (case-insensitive) in a target app's element table, read for the newest
  frame, while that app has one window. Never a password field, a disabled
  control, or a control behind an open sheet or dialog.
- Zero or several matches, no table, no answer about the windows, two
  windows, a full-screen session: the planner gets the words unchanged.
- The gate is the same: press Send, Delete draft, Buy and Pay still ask.
No TCP, no real model, no real input."""

import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from freefall import instant
from freefall.config import Config
from freefall.elements import parse_table
from freefall.providers.fake import FakeProvider
from freefall.server import Hub

from brain_host import as_brain_host
from test_elements import H, W, payload
from test_server import frame, send, until
from ws_test_server import socket_dir, ws_connection


@pytest.fixture(autouse=True)
def _mac_brain(monkeypatch):
    as_brain_host(monkeypatch, "macos")


FIELD = dict(n=1, role="AXTextField", placeholder="Search", x=4, y=10, w=80, h=16)
SAVE = dict(n=2, role="AXButton", title="Save", id="save", x=90, y=10, w=30, h=16)
SEND = dict(n=3, role="AXButton", title="Send", id="send", x=4, y=60, w=30, h=16)
LABEL = dict(n=4, role="AXStaticText", value="Ready", x=4, y=34, w=40, h=14)


def table(*els, **kw):
    return parse_table(payload(*els, **kw))


# ------------------------------------------------------------------ grammar
@pytest.mark.parametrize(
    "text, name",
    [
        ("press Save", "Save"),
        ("Press save.", "save"),
        ("please click Send", "Send"),
        ("click the Send button", "Send"),
        ("click on Deliveries", "Deliveries"),
        ('press "Save as"', "Save as"),
        ("press  Add  to cart", "Add to cart"),
        ("press\tSave", "Save"),
    ],
)
def test_button_name_reads_the_name(text, name):
    assert instant.button_name(text) == name


@pytest.mark.parametrize(
    "text",
    [
        "press return",
        "press Return",
        'press "return"',
        "press the return key",
        "press cmd+t",
        "press command shift t",
        "press escape",
        "click escape",
        "press tab",
        "press a",
        "press delete",
        "click",
        "click here",
        "double click",
        "press",
        "press it",
        "open Save",
        "type Save",
        "press " + "x" * 61,
        "press one two three four five six seven",
        'press "Sa"ve"',
        "press Save\nand send",
    ],
)
def test_keys_pointers_and_odd_words_never_name_a_button(text):
    assert instant.button_name(text) is None


@pytest.mark.parametrize("text", ["press return", "press cmd+t", "press escape", "press the return key", "click"])
def test_keys_still_match_as_keys_first(text):
    # The session asks button_name only when match found nothing.
    assert instant.match(text, platform="macos") is not None


# ------------------------------------------------------------------ resolver
def test_one_control_of_that_name_resolves():
    t = table(FIELD, SAVE, SEND, LABEL)
    assert instant.named_control(t, "Save") == 2
    assert instant.named_control(t, "SAVE") == 2
    assert instant.named_control(t, "send") == 3


def test_whole_name_only():
    t = table(dict(SAVE, title="Save draft"), SEND)
    assert instant.named_control(t, "Save") is None
    assert instant.named_control(t, "save draft") == 2


def test_a_trailing_ellipsis_is_not_part_of_the_name():
    assert instant.named_control(table(dict(SAVE, title="Save…"), SEND), "save") == 2
    assert instant.named_control(table(dict(SAVE, title="Save..."), SEND), "Save") == 2


@pytest.mark.parametrize(
    "els",
    [
        (SAVE, dict(SEND, title="Save")),  # two of that name
        (SAVE, dict(SEND, title="save", enabled=False)),  # a disabled twin still makes it ambiguous
        (dict(SAVE, enabled=False), SEND),  # the one of that name is disabled
        (dict(FIELD, placeholder="Save"), SEND),  # a field is not pressed by name
        (dict(SAVE, role="AXSecureTextField"), SEND),  # never a password field
        (dict(SAVE, role="AXStaticText"), SEND),  # a label is not a control
        (SEND,),  # none
    ],
)
def test_zero_several_disabled_or_unpressable_fall_through(els):
    assert instant.named_control(table(*els), "Save") is None


def test_a_control_behind_an_open_dialog_is_not_meant():
    sheet_ok = dict(n=5, role="AXButton", title="OK", x=40, y=40, w=30, h=16, layer="sheet")
    t = table(SAVE, SEND, sheet_ok)
    assert instant.named_control(t, "Save") is None
    assert instant.named_control(t, "OK") == 5


# macOS 26 adds this to a window while it is captured; the client reports it
# "in open dialog" (seen on the FixtureApp bench, every turn).
SHARING = dict(n=6, role="AXButton", title="WindowSharingSessionButton", x=40, y=2, w=20, h=12, layer="dialog")


def test_the_window_sharing_button_is_chrome_not_an_open_dialog():
    assert instant.named_control(table(SHARING, FIELD, SAVE, SEND), "Save") == 2
    assert instant.named_control(table(dict(SHARING, title=None, id="WindowSharingSessionButton"), SAVE), "Save") == 2
    # Never pressed by its own name either.
    assert instant.named_control(table(SHARING, SAVE), "WindowSharingSessionButton") is None


MAIN_RECT = [0, 0, W, H]
# The small window macOS 26 opens for the sharing button (centre 50, 8).
SHARING_RECT = [44, 0, 14, 14]


def test_the_sharing_window_is_not_a_window_of_the_app():
    t = table(SHARING, FIELD, SAVE, SEND)
    assert instant.app_windows([MAIN_RECT], t) == 1
    assert instant.app_windows([MAIN_RECT, SHARING_RECT], t) == 1
    assert instant.app_windows([SHARING_RECT, MAIN_RECT], t) == 1


def test_real_second_windows_still_count():
    t = table(SHARING, FIELD, SAVE, SEND)
    assert instant.app_windows([MAIN_RECT, MAIN_RECT], t) == 2  # two windows over the same place
    assert instant.app_windows([MAIN_RECT, [0, 80, 20, 10]], t) == 2  # one with nothing the table can place
    # A small window that holds the sharing button and a control of its own is a window.
    near = dict(SAVE, n=7, title="Pin", x=44, y=2, w=6, h=6)
    assert instant.app_windows([MAIN_RECT, SHARING_RECT], table(SHARING, near, SAVE)) == 2


@pytest.mark.parametrize("bad", [[[0, 0, W]], [["0", 0, W, H]], [None]])
def test_an_unreadable_window_rect_says_nothing(bad):
    assert instant.app_windows(bad, table(SAVE)) is None


def test_a_real_sheet_still_hides_the_window_with_the_sharing_button_there():
    sheet_ok = dict(n=5, role="AXButton", title="OK", x=40, y=40, w=30, h=16, layer="sheet")
    t = table(SHARING, SAVE, SEND, sheet_ok)
    assert instant.named_control(t, "Save") is None
    assert instant.named_control(t, "OK") == 5


def test_a_twin_scrolled_out_of_view_makes_it_ambiguous():
    data = payload(SAVE, SEND)
    data["offscreen"] = [dict(SAVE, n=9, y=80)]
    assert instant.named_control(parse_table(data), "Save") is None


def test_no_table_or_a_cut_table_falls_through():
    assert instant.named_control(None, "Save") is None
    data = payload(SAVE, SEND)
    data["truncated"] = True
    assert instant.named_control(parse_table(data), "Save") is None


def test_plan_is_one_element_press():
    assert instant.plan(instant.Intent("element", text="Save", element=2), W, H) == ["press #2"]


# ------------------------------------------------------------- session wire
@asynccontextmanager
async def client(
    monkeypatch, planner, *, target="FixtureApp", capabilities=("ax.query", "ax.elements"), windows=1, mode="background"
):
    """A session with the fake planner (Background with a target app; the fake
    planner posts outside Dry-run only there). `windows`: how many windows the
    app reports in its ax.result (None: no answer)."""
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
    hub = Hub(Config(provider="fake", decider="local", stt="fake:search"))
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            create = dict(mode=mode, modes=["dry-run", "background", "drive"], capabilities=list(capabilities))
            if target:
                create["target_app"] = target
            await send(ws, "session.create", **create)
            await until(ws, "session.created")
            await ws.send(frame())
            await send(ws, "media.frame.meta", seq=17, display=7)
            s = next(iter(hub.sessions))
            await s.ring.wait_first()
            asked = []

            async def window_query(timeout=0.5):
                asked.append(timeout)
                if windows is None:
                    return None
                s.ax_windows = [list(r) for r in windows] if isinstance(windows, list) else [[0, 0, W, H]] * windows
                return dict(windows=s.ax_windows, frame=[W, H])

            if windows != "wire":  # "wire": the test answers the real ax.query itself
                s.window_query = window_query
            s.windows_asked = asked
            yield ws, s


async def first_of(ws, *kinds):
    async with asyncio.timeout(3):
        while True:
            event = json.loads(await ws.recv())
            if event["type"] in kinds:
                return event["type"], event["data"]


async def ack(ws, c, ok=True):
    await send(ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=ok)])


def said_to_planner(planner):
    return "\n".join(str(m.content) for call in planner.calls for m in call["messages"])


def test_press_save_is_one_element_press_with_no_model(monkeypatch):
    planner = FakeProvider(script=['done "planned"\n'])

    async def run():
        async with client(monkeypatch, planner) as (ws, s):
            await send(ws, "ax.elements", **payload(FIELD, SAVE, SEND, LABEL))
            await asyncio.sleep(0.05)
            await send(ws, "input.text.append", text="press Save")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "press #2" and c["element"] == dict(table="t1", n=2)
            await ack(ws, c)
            done = await until(ws, "task.updated", state="done")
            assert done["title"] == "press Save"
            await asyncio.wait_for(s.job, 1)
            assert s.windows_asked

    asyncio.run(run())
    assert planner.calls == []


def test_press_search_fires_in_a_captured_window_with_the_sharing_button(monkeypatch):
    """The FixtureApp bench table: the sharing button "in open dialog", the
    Search field and the Search button. "press Search" is the button."""
    planner = FakeProvider(script=['done "planned"\n'])
    button = dict(n=3, role="AXButton", title="Search", id="search-button", x=90, y=40, w=30, h=16)

    async def run():
        # As the bench measured: the app's window and the sharing window.
        async with client(monkeypatch, planner, windows=[MAIN_RECT, SHARING_RECT]) as (ws, s):
            await send(ws, "ax.elements", **payload(dict(SHARING, n=1), dict(FIELD, n=2), button))
            await asyncio.sleep(0.05)
            await send(ws, "input.text.append", text="press Search")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "press #3" and c["element"] == dict(table="t1", n=3)
            await ack(ws, c)
            await until(ws, "task.updated", state="done")

    asyncio.run(run())
    assert planner.calls == []


@pytest.mark.parametrize("late_ms", [0, 400])
def test_the_window_query_is_answered_over_the_wire(monkeypatch, late_ms):
    """No stand-in for window_query: the brain sends ax.query with
    windows_only and the client's ax.result has to reach it while the task
    waits. Bench pre-checks 4 and 5 timed out because the query was asked
    from Session.start, inside the receive loop that would read the reply."""
    planner = FakeProvider(script=['done "planned"\n'])
    button = dict(n=3, role="AXButton", title="Search", id="search-button", x=90, y=40, w=30, h=16)

    async def run():
        async with client(monkeypatch, planner, windows="wire") as (ws, s):
            await send(ws, "ax.elements", **payload(dict(SHARING, n=1), dict(FIELD, n=2), button))
            await asyncio.sleep(0.05)
            await send(ws, "input.text.append", text="press Search")
            q = await until(ws, "ax.query", windows_only=True)
            await asyncio.sleep(late_ms / 1000)
            await send(
                ws,
                "ax.result",
                query_id=q["query_id"],
                app="FixtureApp",
                elements=[],
                windows=[MAIN_RECT, SHARING_RECT],
                frame=[W, H],
            )
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "press #3" and c["element"] == dict(table="t1", n=3)
            await ack(ws, c)
            await until(ws, "task.updated", state="done")

    asyncio.run(run())
    assert planner.calls == []


def test_no_window_reply_sends_nothing_and_plans(monkeypatch):
    planner = FakeProvider(script=['done "planned"\n'])
    monkeypatch.setattr("freefall.server.session.Session.NAMED_WINDOW_TIMEOUT_S", 0.05)

    async def run():
        async with client(monkeypatch, planner, windows="wire") as (ws, s):
            await send(ws, "ax.elements", **payload(FIELD, SAVE, SEND))
            await asyncio.sleep(0.05)
            await send(ws, "input.text.append", text="press Save")  # the test never answers ax.query
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == 'done "planned"'
            await ack(ws, c)
            await until(ws, "task.updated", state="done")

    asyncio.run(run())
    assert planner.calls and "press Save" in said_to_planner(planner)


@pytest.mark.parametrize("text", ["press return", "press escape"])
def test_a_key_name_stays_a_key_press(monkeypatch, text):
    planner = FakeProvider(script=['done "planned"\n'])
    return_button = dict(SAVE, title=text.split()[1].title())

    async def run():
        async with client(monkeypatch, planner) as (ws, s):
            await send(ws, "ax.elements", **payload(return_button, SEND))
            await asyncio.sleep(0.05)
            await send(ws, "input.text.append", text=text)
            # Return asks while focus is unknown (the gate's rule for keys); either
            # way the line is the key, never `press #2`.
            kind, data = await first_of(ws, "confirm.request", "computer.commands")
            if kind == "confirm.request":
                assert data["summary"].startswith(text) and "#" not in data["summary"]
                await send(ws, "confirm.reply", confirm_id=data["confirm_id"], approved=True)
                data = await until(ws, "computer.commands")
            c = data["cmds"][0]
            assert c["line"] == text and "element" not in c
            await ack(ws, c)
            await until(ws, "task.updated", state="done")
            await asyncio.wait_for(s.job, 1)
            assert s.windows_asked == []

    asyncio.run(run())
    assert planner.calls == []


@pytest.mark.parametrize(
    "els, opts",
    [
        ((FIELD, SEND), {}),  # no control called Save
        ((SAVE, dict(SEND, title="Save")), {}),  # two of them
        ((SAVE, SEND), dict(windows=2)),  # two windows: which one is in front is not known
        ((SAVE, SEND), dict(windows=None)),  # the client did not say
        ((SAVE, SEND), dict(capabilities=("ax.elements",))),  # a client without ax.query
    ],
)
def test_otherwise_the_planner_gets_the_words_unchanged(monkeypatch, els, opts):
    planner = FakeProvider(script=['done "planned"\n'])

    async def run():
        async with client(monkeypatch, planner, **opts) as (ws, s):
            await send(ws, "ax.elements", **payload(*els))
            await asyncio.sleep(0.05)
            await send(ws, "input.text.append", text="press Save")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == 'done "planned"'
            await ack(ws, c)
            await until(ws, "task.updated", state="done")

    asyncio.run(run())
    assert planner.calls and "press Save" in said_to_planner(planner)


def test_a_full_screen_session_never_resolves_a_name(monkeypatch):
    planner = FakeProvider(script=['done "planned"\n'])

    async def run():
        async with client(monkeypatch, planner, target=None, mode="dry-run") as (ws, s):
            await send(ws, "input.text.append", text="press Save")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == 'done "planned"'
            await ack(ws, c)
            await until(ws, "task.updated", state="done")
            assert s.windows_asked == []

    asyncio.run(run())
    assert planner.calls


RISKY = [
    ("press Send", dict(SEND, n=2), "Send"),
    ("press Delete draft", dict(SEND, n=2, title="Delete draft", id="delete"), "Delete draft"),
    ("click Buy", dict(SEND, n=2, title="Buy", id="buy"), "Buy"),
    ("press Pay", dict(SEND, n=2, title="Pay", id="pay"), "Pay"),
]


@pytest.mark.parametrize("text, button, name", RISKY)
@pytest.mark.parametrize("approved", [False, True])
def test_send_delete_buy_and_pay_still_ask(monkeypatch, text, button, name, approved):
    planner = FakeProvider(script=['done "planned"\n'])

    async def run():
        async with client(monkeypatch, planner) as (ws, s):
            await send(ws, "ax.elements", **payload(FIELD, button))
            await asyncio.sleep(0.05)
            await send(ws, "input.text.append", text=text)
            q = await until(ws, "confirm.request")  # asserts no computer.commands went out first
            assert q["summary"].startswith(f'press #2 (button "{name}")')
            if name in ("Buy", "Pay"):
                # Money takes the gate's always-ask rule, whatever the settings.
                assert "always asks: payment" in q["summary"]
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=approved)
            if approved:
                c = (await until(ws, "computer.commands"))["cmds"][0]
                assert c["line"] == "press #2" and c.get("confirmed") is True
                await ack(ws, c)
                await until(ws, "task.updated", state="done")
            else:
                await until(ws, "error", code="instant")
            await asyncio.wait_for(s.job, 1)
            assert approved or not s.acted

    asyncio.run(run())
    assert planner.calls == []


def test_a_table_that_changed_before_the_press_sends_nothing_and_plans(monkeypatch):
    """The id found for the name is not that control in the table the line is
    parsed with: nothing is sent, and the planner gets the words."""
    planner = FakeProvider(script=['done "planned"\n'])

    async def run():
        async with client(monkeypatch, planner) as (ws, s):
            await send(ws, "ax.elements", **payload(FIELD, SAVE, SEND))
            await asyncio.sleep(0.05)

            def stale(name):
                return instant.Intent("element", text=name, element=3)  # #3 is Send now

            s.named_press = stale
            await send(ws, "input.text.append", text="press Save")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == 'done "planned"'
            await ack(ws, c)
            await until(ws, "task.updated", state="done")

    asyncio.run(run())
    assert planner.calls and "press Save" in said_to_planner(planner)
