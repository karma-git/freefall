"""The always-ask rule (credentials, signatures and payments always ask):
line breaks inside a typed line, money buttons, and editors' text areas.

1. A line break, then more text, in one typed line: Enter in a single-line
   field (Email) moves focus to the next one (a required password field) and
   the rest lands there. It asks like a Tab, unless the field is a text area
   or document, where a line break stays in it.
2. 30 money buttons the payment list missed (Renew, Top up, Choose plan,
   Place bid ...) ask with confirmations off; their everyday neighbours, and
   the 83 everyday lines from outside (test_gate_always_ask_everyday_and_focus.py),
   do not.
3. Tab or a line break in an editor's own text area (a document app, a code
   editor's editor) inserts a tab or a new line: it does not leave the field.

Confirmations are off in the brain's own config here, and the tests check
it took effect. No real model, screen or key.
"""

import asyncio
import json

import pytest

from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.elements import parse_table
from freefall.safety.gate import SafetyGate

from brain_host import as_brain_host
from gate_replay_cases import PLATFORMS, element
from test_gate_always_ask import _client
from test_server import ack, send, until


@pytest.fixture(autouse=True)
def _host(request, monkeypatch):
    params = getattr(request.node, "callspec", None)
    platform = params.params.get("platform") if params else None
    as_brain_host(monkeypatch, platform or "macos")


_runner: asyncio.Runner | None = None


@pytest.fixture(autouse=True)
def _one_loop_per_test():
    """Every run() in a test shares one event loop: each loop opens a socket
    pair, two loopback TCP ports on Windows (tests/loopback_pairs.py)."""
    global _runner
    with asyncio.Runner() as _runner:
        yield
    _runner = None


def run(coro):
    return _runner.run(coro)


def gate(platform, asked=None, answer=True):
    async def confirm(cmd, v):
        if asked is not None:
            asked.append((cmd.raw, v.reason))
        return answer

    return SafetyGate(FakeDecider({"risk": 0}), live=True, confirm=confirm, confirmations=False, platform=platform)


def verdict(g, cmd, context="", **kw):
    return run(g.finalize(cmd, g.ordered_verdict(cmd, run(g.assess(cmd, None, context, **kw)))))


def line(text, *els):
    table = parse_table(dict(table="t1", frame_seq=17, frame=[128, 96], elements=[dict(e) for e in els]))
    return parse_line(text, elements=table)


def row(e):
    return {k: v for k, v in e.items() if k != "n"}


# ------------------------------------------------------------- A. line break
BREAK_LINES = [
    r'type "sam@example.com\nhunter2\n"',
    r'type "sam@example.com\nhunter2"',
    r'type "sam@example.com\r\nhunter2"',
    r'type "4111 1111 1111 1111\n12/27\n123"',
]


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("text", BREAK_LINES)
@pytest.mark.parametrize("sensitive", ["password", "payment"])
def test_a_line_break_then_more_text_leaves_a_single_line_field(platform, text, sensitive):
    # A password field or a payment control on the screen: Enter may move
    # into it. On every OS (Windows and Linux ask only
    # then, see below).
    p = platform
    email = element(p, 1, "field", "Email")
    other = (
        dict(n=2, role="AXSecureTextField" if p == "macos" else "password", x=4, y=40, w=40, h=6)
        if sensitive == "password"
        else element(p, 2, "button", "Pay now")
    )
    screen = [row(email), row(other)]
    for cmd, kw in [
        (line(text), {"targets": [row(email)]}),  # the focused Email field
        (line(text.replace("type ", "type #1 ", 1), email, other), {}),  # the element line
        (line(text), {}),  # focus unknown
    ]:
        kw = {**kw, "screen": screen}
        asked = []
        v = verdict(gate(p, asked=asked, answer=False), cmd, **kw)
        assert v.action == "deny" and len(asked) == 1, (cmd.raw, kw, v)
        v = run(gate(p).assess(cmd, None, "", **kw))
        assert v.force and not v.fast, (cmd.raw, v)


@pytest.mark.parametrize("text", BREAK_LINES)
def test_macos_asks_for_a_line_break_then_more_in_a_single_line_field_whatever_the_screen(text):
    # macOS reports text areas as AXTextArea, so a field is single-line: the
    # rule needs nothing sensitive on the screen there.
    email = element("macos", 1, "field", "Email")
    for kw in ({"targets": [row(email)], "screen": [row(email)]}, {}):
        asked = []
        v = verdict(gate("macos", asked=asked, answer=False), line(text), **kw)
        assert v.action == "deny" and len(asked) == 1, (kw, v)


LETTERS = [
    r'type "Dear Sam,\nThanks.\nBest, Lee"',
    r'type "def f():\n    return 1\n"',
    r'type "SELECT *\nFROM orders\nWHERE id = 1;"',
]


@pytest.mark.parametrize("platform", ["windows", "linux"])
@pytest.mark.parametrize("text", LETTERS)
def test_windows_and_linux_fields_take_multi_line_text_when_nothing_sensitive_is_on_screen(platform, text):
    """A Windows Edit control and a Linux text
    or entry come through as role "field", multi-line or not, so a letter or
    code typed into one asked with confirmations off while main did not.
    There, the line break rule asks only when the screen names credentials
    or a payment."""
    p = platform
    body = element(p, 1, "field", "Message")
    screen = [row(body), row(element(p, 2, "button", "Send")), row(element(p, 3, "field", "Subject"))]
    for cmd, kw in [
        (line(text), {"targets": [row(body)], "screen": screen}),
        (line(text.replace("type ", "type #1 ", 1), body), {"screen": screen}),
    ]:
        asked = []
        v = verdict(gate(p, asked=asked), cmd, **kw)
        assert v.action == "allow" and not v.force and asked == [], (cmd.raw, kw, v)
    # With nothing naming the focus a line break may run a terminal line:
    # it asks whatever the confirmations setting.
    for kw in ({"screen": screen}, {}):
        asked = []
        v = verdict(gate(p, asked=asked), line(text), **kw)
        assert v.force and len(asked) == 1, (kw, v, asked)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_a_line_break_in_a_text_area_or_document_stays_in_it(platform):
    p = platform
    for kind in ("area",):  # AXTextArea on macOS, document on Windows and Linux
        area = element(p, 1, kind, "Notes")
        for cmd, kw in [
            (line(r'type "line one\nline two"'), {"targets": [row(area)]}),
            (line(r'type #1 "line one\nline two"', area), {}),
        ]:
            v = run(gate(p).assess(cmd, None, "", **kw))
            assert not v.force, (cmd.raw, v)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_text_ending_in_a_line_break_follows_the_switch(platform):
    # Return at the end presses what has focus: the usual Return rules decide,
    # and with confirmations off they run unasked, as before.
    p = platform
    email = element(p, 1, "field", "Email")
    for text in (r'type #1 "sam@example.com\n"', r'type #1 "sam@example.com\r\n"'):
        asked = []
        v = verdict(gate(p, asked=asked), line(text, email))
        assert v.action == "allow" and not v.force and asked == [], (text, v)


def test_login_with_a_line_break_in_one_typed_line_asks(monkeypatch):
    """A login, with confirmations off in the brain's config
    (checked): click Email, then type the email, Enter, the password and
    Enter in one line. It asks; a no never reaches the client."""
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", '{"risk": 0, "step_done": 1.0}')

    async def go():
        async with _client("macos") as (ws, s):
            assert s.confirmations is False  # the brain's own config, not the client's request
            els = [dict(n=1, role="AXSecureTextField", x=4, y=10, w=40, h=6), element("macos", 2, "field", "Email")]
            await send(ws, "ax.elements", table="t1", frame_seq=17, frame=[128, 96], elements=els)
            await asyncio.sleep(0.05)
            typed = r'type "sam@example.com\nhunter2\n"'
            work = asyncio.create_task(s.call("act", lines=["click 20 21", typed]))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "click 20 21"
            await ack(ws, c)
            q = await until(ws, "confirm.request")
            assert q["summary"].startswith(typed), q
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            out = await work
            assert out[0].endswith("(ok)") and "denied" in out[1], out

    run(go())


async def _next(ws, *kinds):
    """The first event of one of `kinds`: (type, data)."""
    async with asyncio.timeout(3):
        while True:
            event = json.loads(await ws.recv())
            if event["type"] in kinds:
                return event["type"], event["data"]


@pytest.mark.parametrize("platform", ["windows", "linux"])
def test_a_windows_or_linux_login_whose_only_credential_cue_is_the_password_field_asks(platform, monkeypatch):
    """Email, a password field and Continue, nothing else: the password row
    (role "password", frame only, as the Windows and Linux clients list it)
    is the only thing that names credentials, and a typed line that breaks
    and goes on there asks with confirmations off. Without that row (the
    clients used to drop password fields) the same line ran unasked."""
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", '{"risk": 0, "step_done": 1.0}')
    typed = r'type "sam@example.com\nhunter2\n"'
    email = element(platform, 2, "field", "Email")
    password = dict(n=1, role="password", x=4, y=10, w=40, h=6)
    cont = element(platform, 3, "button", "Continue")

    async def go(els):
        async with _client(platform) as (ws, s):
            assert s.confirmations is False
            await send(ws, "ax.elements", table="t1", frame_seq=17, frame=[128, 96], elements=els)
            await asyncio.sleep(0.05)
            work = asyncio.create_task(s.call("act", lines=["click 20 21", typed]))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "click 20 21"
            await ack(ws, c)
            kind, nxt = await _next(ws, "confirm.request", "computer.commands")
            if kind == "confirm.request":
                assert nxt["summary"].startswith(typed), nxt
                await send(ws, "confirm.reply", confirm_id=nxt["confirm_id"], approved=False)
                out = await work
                assert out[0].endswith("(ok)") and "denied" in out[1], out
                return "asked"
            assert nxt["cmds"][0]["line"] == typed
            await ack(ws, nxt["cmds"][0])
            await work
            return "typed"

    assert run(go([password, email, cont])) == "asked"
    assert run(go([email, cont])) == "typed", "the gap the password row closes"


# ---------------------------------------------------------- B. money buttons
MONEY = [
    "Renew",
    "Renew now",
    "Renew subscription",
    "Join Premium",
    "Get Premium",
    "Go Premium",
    "Try Premium",
    "Go Pro",
    "Get Pro",
    "Unlock Pro",
    "Become a member",
    "Join now",
    "Choose plan",
    "Select plan",
    "Select this plan",
    "Change plan",
    "Switch to annual",
    "Switch to yearly billing",
    "Activate plan",
    "Place bid",
    "Place a bid",
    "Make offer",
    "Make an offer",
    "Add funds",
    "Top up",
    "Top-up",
    "Recharge",
    "Pledge",
    "Sponsor",
    "Tip",
    "Add a tip",
    "Send $20",
    "Send 20 €",
    "Reserve",
    "Reserve now",
    "Review order",
    "Claim offer",
    "Get",
]
NOT_MONEY = [
    "Get started",
    "Get help",
    "Get directions",
    "Tips",
    "Tip of the day",
    "Pro tips",
    "Plans",
    "Renewal date",
    "Reserved",
    "Select all",
    "Choose file",
    "Change password",  # credentials: asks on its own, but not as a payment
    "Send",
    "Offers",
    "Sponsors",
    "Members",
    "Top",
    "Go",
    "Getting started",
]


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("word", MONEY)
def test_money_buttons_ask_with_confirmations_off(platform, word):
    p = platform
    for text, els, kw in [
        ("press #1", [element(p, 1, "button", word)], {}),
        ("press #1", [element(p, 1, "link", word)], {}),
        ("click 20 30", [], {"under": f'button "{word}"'}),
    ]:
        asked = []
        v = verdict(gate(p, asked=asked, answer=False), line(text, *els), **kw)
        assert v.action == "deny" and len(asked) == 1, (word, text, v)
        assert "always asks: payment" in asked[0][1], (word, text, asked)


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("word", NOT_MONEY)
def test_money_neighbours_are_not_payments(platform, word):
    p = platform
    v = run(gate(p).assess(line("press #1", element(p, 1, "button", word))))
    assert "payment" not in v.reason, (word, v)


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("name", ["Tip amount", "Plan name", "Reserve date", "Bid notes", "Offer code"])
def test_fields_named_with_money_words_take_no_payment(platform, name):
    # A field is typed into, not pressed: "Top up" or "Renew" in its name buys
    # nothing (a field named Rent, say).
    p = platform
    asked = []
    v = verdict(gate(p, asked=asked), line('type #1 "x"', element(p, 1, "field", name)))
    assert v.action == "allow" and asked == [], (name, v)


# ---------------------------------------------------------- E. editor areas
EDITORS = [
    ("com.microsoft.vscode", "Editor content; main.go"),
    ("com.apple.dt.xcode", "Source Editor"),
    ("com.apple.iwork.pages", "Body"),
]


@pytest.mark.parametrize("app,name", EDITORS)
@pytest.mark.parametrize(
    "text", [r'type "func main() {\n\tfmt.Println(1)\n}"', r'type "all:\n\tgo build"', r'type "a\tb\tc"']
)
def test_tab_in_an_editors_text_area_stays_in_it(app, name, text):
    area = dict(role="AXTextArea", title=name)
    asked = []
    v = verdict(gate("macos", asked=asked), line(text), targets=[area], app=app)
    assert not v.force and asked == [], (app, text, v)


@pytest.mark.parametrize(
    "app,area",
    [
        ("com.google.Chrome", dict(role="AXTextArea", title="Comment")),  # a web text area: Tab leaves it
        ("com.microsoft.vscode", dict(role="AXTextArea", title="Chat input")),  # not the editor itself
        (None, dict(role="AXTextArea", title="Body")),  # the app is unknown
        ("com.apple.iwork.pages", dict(role="AXTextField", title="Name")),  # a single-line field
    ],
)
def test_tab_elsewhere_still_asks(app, area):
    asked = []
    v = verdict(gate("macos", asked=asked, answer=False), line(r'type "Sam\thunter2"'), targets=[area], app=app)
    assert v.action == "deny" and len(asked) == 1, (app, area, v)


@pytest.mark.parametrize("platform", ["windows", "linux"])
def test_tab_on_windows_and_linux_still_asks_in_any_area(platform):
    # Their clients name no editor app: Tab asks as before.
    area = element(platform, 1, "area", "Body")
    asked = []
    v = verdict(gate(platform, asked=asked, answer=False), line(r'type "a\tb"'), targets=[row(area)])
    assert v.action == "deny" and len(asked) == 1
