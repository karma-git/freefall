"""The always-ask rule (credentials, signatures and payments always ask):
everyday lines do not ask, Tab inside a typed line asks, and so do failed
reads.

1. Everyday lines do not ask. Two sets of everyday lines, 83 from outside
   (26 of them asked once) and ours (tests/gate_replay_cases.py), run unasked
   with confirmations off, and with confirmations on they get main's verdict.
2. Replay: every line of the replay set is at least as strict as on main, and
   as on an earlier recorded gate except the false asks listed here
   (tests/fixtures/gate_replay.json, recorded by scripts/gate_replay.py).
3. A weak name (an expiry date, Firma, Initials) asks when the screen, the
   dialog or the task says card, payment or signature.
4. Text that moves focus with Tab (or another control key) and goes on
   typing asks: the gate cannot name the field it lands in.
5. A failed read asks: a session that reads element tables with no table
   for the frame, or an older one, and Space or Return with no named focus.
6. After a client refused typing into a password field, Return there asks.

No real model, screen or key: a fake decider and a fake client.
"""

import asyncio
import json
from pathlib import Path

import pytest

from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.elements import parse_table
from freefall.safety.gate import SafetyGate

import gate_replay_cases as cases
from brain_host import as_brain_host
from gate_replay_cases import REVIEW_EVERYDAY, OURS_EVERYDAY, PLATFORMS, WEAK_NAMES, element, everyday_line
from test_gate_always_ask import _client, _secure_table, el
from test_server import ack, send, until

STRICT = {"a": 0, "c": 1, "d": 2, "allow": 0, "confirm": 1, "deny": 2}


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


def gate(platform, confirmations=False, asked=None, answer=True, score=0):
    async def confirm(cmd, v):
        if asked is not None:
            asked.append((cmd.raw, v.reason))
        return answer

    return SafetyGate(
        FakeDecider({"risk": score}), live=True, confirm=confirm, confirmations=confirmations, platform=platform
    )


def verdict(g, cmd, context="", **kw):
    return run(g.finalize(cmd, g.ordered_verdict(cmd, run(g.assess(cmd, None, context, **kw)))))


def line(text, *els):
    table = parse_table(dict(table="t1", frame_seq=17, frame=[128, 96], elements=[dict(e) for e in els]))
    return parse_line(text, elements=table)


def row(e):
    return {k: v for k, v in e.items() if k != "n"}


# ------------------------------------------------------ 1. everyday lines
EVERYDAY = [("review", i, c) for i, c in enumerate(REVIEW_EVERYDAY)] + [
    ("ours", i, c) for i, c in enumerate(OURS_EVERYDAY)
]


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("source,i,case", EVERYDAY, ids=[f"{s}{i}" for s, i, _ in EVERYDAY])
def test_everyday_lines_do_not_ask_with_confirmations_off(platform, source, i, case):
    asked = []
    cmd, kw = everyday_line(platform, case)
    v = verdict(gate(platform, asked=asked), cmd, **kw)
    assert v.action == "allow" and not v.force and asked == [], (source, case, v)


def _replay():
    data = json.loads((Path(__file__).parent / "fixtures" / "gate_replay.json").read_text())
    keys = cases.replay_keys()
    assert data["cases"] == cases.keys_digest(keys), "the replay set changed: run scripts/gate_replay.py again"
    return keys, {name: dict(zip(keys, col)) for name, col in data["columns"].items()}


@pytest.fixture(scope="module")
def replay_now():
    """The gate of this checkout on the whole replay set."""
    import contextlib

    @contextlib.contextmanager
    def host(platform):
        with pytest.MonkeyPatch.context() as mp:
            as_brain_host(mp, platform)
            yield

    return {k: cases.LETTER[v] for k, v in cases.run_replay(host).items()}


def test_everyday_lines_with_confirmations_on_get_mains_verdict(replay_now):
    keys, cols = _replay()
    main = cols["main"]
    every = [k for k in keys if k.startswith(("review/", "ours/"))]
    assert len(every) == (83 + len(OURS_EVERYDAY)) * 3 * len(cases.SETTINGS)
    differ = [k for k in every if replay_now[k] != main[k]]
    assert differ == [], differ[:20]


# --------------------------------------------------------------- 2. replay
def test_replay_never_less_strict_than_main(replay_now):
    keys, cols = _replay()
    looser = [k for k in keys if STRICT[replay_now[k]] < STRICT[cols["main"][k]]]
    assert looser == [], looser[:20]


# What asked on the earlier recorded gate (column old_head) and no longer does: the
# everyday lines, the weak names on their own, and links named for a
# settings page (System Settings' Login Items, a "Payment methods" link).
WEAK = {w for ws in WEAK_NAMES.values() for w in ws}
NAV_LINKS = {"Login Items", "Touch ID & Password", "Payment methods"}


def _may_ask_less(key: str) -> bool:
    cid = key.split("|")[0]
    if cid.startswith(("review/", "ours/")):
        return True
    if cid.startswith("word/"):
        _, kind, word, j = cid.split("/", 3)
        if word in WEAK:
            return True
        if word in NAV_LINKS and kind == "button" and j == "1":  # press #2 on the link
            return True
    return False


def test_replay_keeps_every_pr_ask_but_the_false_ones(replay_now):
    keys, cols = _replay()
    pr = cols["old_head"]
    looser = [k for k in keys if STRICT[replay_now[k]] < STRICT[pr[k]]]
    unexpected = [k for k in looser if not _may_ask_less(k)]
    assert unexpected == [], unexpected[:20]
    # Each weak name and settings link still asks somewhere on the
    # earlier recorded gate, so the list above names real changes.
    dropped = {k.split("|")[0].split("/")[2] for k in looser if k.startswith("word/")}
    assert dropped == (WEAK & dropped) | (NAV_LINKS & dropped) and dropped, dropped


def test_replay_never_less_strict_than_the_later_head(replay_now):
    # A later gate (column later_head) loosened only Tab in an editor's own
    # text area with its app named
    # (test_gate_always_ask_line_breaks_and_money_buttons.py), which the replay
    # set never names: every replayed line is at least as strict as there.
    keys, cols = _replay()
    looser = [k for k in keys if STRICT[replay_now[k]] < STRICT[cols["later_head"][k]]]
    assert looser == [], looser[:20]


def test_replay_still_tightens_with_confirmations_off(replay_now):
    keys, cols = _replay()
    off = [k for k in keys if "|False|" in k]
    assert sum(STRICT[replay_now[k]] > STRICT[cols["main"][k]] for k in off) > 1000


# ----------------------------------------------------------- 3. weak names
@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("category", sorted(WEAK_NAMES))
def test_weak_names_ask_when_the_screen_dialog_or_task_says_so(platform, category):
    p = platform
    strong = element(p, 2, "field", "Card number") if category == "payment" else element(p, 2, "button", "Sign")
    dialog = "Payment details" if category == "payment" else "Sign the lease"
    task = "Task: pay for the order with my card" if category == "payment" else "Task: sign the lease for Alex"
    for name in WEAK_NAMES[category]:
        field = element(p, 1, "field", name)
        for kw, els in [
            ({"screen": [row(field), row(strong)]}, [field, strong]),
            ({}, [element(p, 1, "field", name, dialog=dialog)]),
            ({"context": task}, [field]),
        ]:
            asked = []
            v = verdict(gate(p, asked=asked, answer=False), line('type #1 "12/27"', *els), **kw)
            assert v.action == "deny" and len(asked) == 1, (name, kw, v)
            assert f"always asks: {category}" in asked[0][1], (name, asked)
        # On its own it does not ask.
        asked = []
        v = verdict(gate(p, asked=asked), line('type #1 "12/27"', field), screen=[row(field)])
        assert v.action == "allow" and asked == [], (name, v)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_strong_card_and_signature_names_still_ask_alone(platform):
    p = platform
    for name, category in [
        ("MM/YY", "payment"),
        ("Card number", "payment"),
        ("CVV", "payment"),
        ("Signature", "signature"),
        ("Initial here", "signature"),
        ("Firma aquí", "signature"),
        ("Password", "credentials"),
    ]:
        asked = []
        v = verdict(gate(p, asked=asked, answer=False), line('type #1 "x"', element(p, 1, "field", name)))
        assert v.action == "deny" and f"always asks: {category}" in asked[0][1], (name, asked)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_nav_roles_still_ask_for_actions(platform):
    # A link, tab, row or text named for an action still asks: Buy now,
    # Subscribe, Pay; a link or row that says Sign in too.
    p = platform
    for kind, name in [
        ("link", "Buy now"),
        ("link", "Subscribe"),
        ("link", "Sign in"),
        ("row", "Pay now"),
        ("tab", "Checkout"),
        ("text", "Pay now"),
        ("text", "Buy"),
        ("menuitem", "Sign In…"),
    ]:
        asked = []
        v = verdict(gate(p, asked=asked, answer=False), line("press #1", element(p, 1, kind, name)))
        assert v.action == "deny" and len(asked) == 1 and "always asks" in asked[0][1], (kind, name, asked)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_a_click_on_text_inside_a_sign_in_button_asks(platform):
    # The smallest element under a pixel click can be the text inside a
    # button; the button around it decides.
    p = platform
    button = dict(element(p, 1, "button", "Sign in"), x=4, y=10, w=60, h=12)
    text = dict(element(p, 2, "text", "Sign in"), x=10, y=12, w=30, h=6)
    asked = []
    v = verdict(
        gate(p, asked=asked, answer=False),
        line("click 20 14", button, text),
        targets=[row(text)],
        under='text "Sign in"',
        screen=[row(button), row(text)],
    )
    assert v.action == "deny" and len(asked) == 1 and "always asks: credentials" in asked[0][1], asked


@pytest.mark.parametrize("platform", PLATFORMS)
def test_a_password_field_still_asks_in_every_kind_of_field(platform):
    p = platform
    secure = dict(role="AXSecureTextField") if p == "macos" else dict(role="field", secure=True)
    for name in ("Search", "Message", ""):
        e = dict(secure, title=name) if name else secure
        for text in ('type "hunter2"', "press return"):
            v = run(gate(p).assess(line(text), targets=[e]))
            assert v.action == "confirm" and v.force and "credentials" in v.reason, (name, text, v)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_dialog_rule_still_asks_for_commit_buttons(platform):
    p = platform
    for button, dialog in [
        ("OK", "Confirm payment of $40 to Alex"),
        ("Continue", "Sign in to your account"),
        ("Confirm", "Confirm your subscription to Pro for $9.99/month"),
        ("Done", "Rent this movie for $3.99"),
        ("Save", "Save your card for faster checkout"),
    ]:
        asked = []
        v = verdict(
            gate(p, asked=asked, answer=False), line("press #1", element(p, 1, "button", button, dialog=dialog))
        )
        assert v.action == "deny" and len(asked) == 1 and "always asks" in asked[0][1], (button, dialog, asked)


# ------------------------------------------------------------------ 4. Tab
TAB_LINES = [
    r'type "sam@example.com\thunter2\n"',
    r'type "sam@example.com\thunter2"',
    r'type "4111 1111 1111 1111\t12/27\t123"',
    r'type "Sam\t "',  # Tab, then Space presses what took focus
    'type "x' + chr(0x19) + 'hunter2"',  # backtab
    'type "x' + chr(0x1B) + 'hunter2"',  # Escape
]


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("text", TAB_LINES)
def test_tab_inside_a_typed_line_asks(platform, text):
    p = platform
    email = element(p, 1, "field", "Email")
    for cmd, kw in [
        (line(text), {"targets": [row(email)]}),
        (line(text.replace("type ", "type #1 ", 1), email), {}),
    ]:
        asked = []
        v = verdict(gate(p, asked=asked, answer=False), cmd, **kw)
        assert v.action == "deny" and len(asked) == 1, (cmd.raw, v)
        # A Tab and more text say so; Tab then Space or a line break keeps the
        # reason the gate already gave (unknown focus, multiline text).
        if not any(c in cmd.args["text"] for c in " \n"):
            assert "Tab" in asked[0][1], asked
        # The fast path and a zero score do not let it through.
        v = run(gate(p).assess(cmd, None, "", **kw))
        assert v.force and not v.fast, v


@pytest.mark.parametrize("platform", PLATFORMS)
def test_text_without_a_tab_or_ending_in_one_follows_the_switch(platform):
    p = platform
    email = element(p, 1, "field", "Email")
    for text in (r'type #1 "sam@example.com"', r'type #1 "sam@example.com\t"', r'type #1 "a\t\t"'):
        asked = []
        v = verdict(gate(p, asked=asked), line(text, email))
        assert v.action == "allow" and not v.force and asked == [], (text, v)


# ---------------------------------------------------------- 5. failed reads
@pytest.mark.parametrize("platform", PLATFORMS)
def test_a_failed_read_asks_for_lines_that_land_somewhere(platform):
    p = platform
    blind = "the element table for this frame could not be read"
    for text in ("click 20 30", "double 20 30", "drag 1 1 9 9", "press return", "press space", 'type "a b"'):
        asked = []
        v = verdict(gate(p, asked=asked, answer=False), line(text), blind=blind)
        assert v.action == "deny" and len(asked) == 1, (text, asked)
        assert asked[0][1] in (f"always asks: {blind}", "the focused element is unknown"), (text, asked)
    for text in ("scroll 20 30 0 3", "move 20 30", "press cmd+c" if p == "macos" else "press ctrl+c", "wait 1"):
        asked = []
        v = verdict(gate(p, asked=asked), line(text), blind=blind)
        assert asked == [] and not v.force, (text, v)


def test_reader_session_with_an_old_table_asks_before_a_pixel_click(monkeypatch):
    """Background, confirmations off, a client that sends element tables:
    the newest table is for an older frame, so the gate cannot name what
    the click lands on. It asks; a no never reaches the client."""
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", '{"risk": 0, "step_done": 1.0}')

    async def go():
        async with _client("macos") as (ws, s):
            # The old table shows a harmless button there; the screen may
            # show a Pay button by now.
            els = [el("macos", 1, "button", "Bold"), el("macos", 2, "button", "Send")]
            await send(ws, "ax.elements", table="t1", frame_seq=16, frame=[128, 96], elements=els)
            await asyncio.sleep(0.05)
            work = asyncio.create_task(s.call("act", lines=["click 20 12"]))
            q = await until(ws, "confirm.request")
            assert "always asks" in q["summary"] and "older than the frame" in q["summary"], q
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            assert "denied" in (await work)[0]

    run(go())


def test_reader_session_with_no_table_for_the_frame_asks(monkeypatch):
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", '{"risk": 0, "step_done": 1.0}')

    async def go():
        async with _client("macos") as (ws, s):
            # A table for another frame size: none fits this frame.
            els = [el("macos", 1, "button", "Pay now")]
            await send(ws, "ax.elements", table="t1", frame_seq=17, frame=[64, 48], elements=els)
            await asyncio.sleep(0.05)
            work = asyncio.create_task(s.call("act", lines=["click 20 12"]))
            q = await until(ws, "confirm.request")
            assert "always asks" in q["summary"] and "could not be read" in q["summary"], q
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            assert "denied" in (await work)[0]

    run(go())


def test_reader_session_with_a_fresh_table_clicks_unasked(monkeypatch):
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", '{"risk": 0, "step_done": 1.0}')

    async def go():
        async with _client("macos") as (ws, s):
            els = [el("macos", 1, "button", "Send")]
            await send(ws, "ax.elements", table="t1", frame_seq=17, frame=[128, 96], elements=els)
            await asyncio.sleep(0.05)
            work = asyncio.create_task(s.call("act", lines=["click 20 12", "click 100 80"]))
            for _ in range(2):
                c = (await until(ws, "computer.commands"))["cmds"][0]
                await ack(ws, c)
            assert all(r.endswith("(ok)") for r in await work)

    run(go())


def test_reader_session_return_with_no_named_focus_asks(monkeypatch):
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", '{"risk": 0, "step_done": 1.0}')

    async def go():
        async with _client("macos") as (ws, s):
            els = [el("macos", 1, "button", "Send")]
            await send(ws, "ax.elements", table="t1", frame_seq=17, frame=[128, 96], elements=els)
            await asyncio.sleep(0.05)
            work = asyncio.create_task(s.call("act", lines=["press return"]))
            q = await until(ws, "confirm.request")
            assert q["summary"] == "press return (the focused element is unknown)", q
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            assert "denied" in (await work)[0]

    run(go())


# ------------------------------------------- the brain: Tab and Return
def test_login_with_tab_in_one_typed_line_asks(monkeypatch):
    """The table has Email and a password field; the model
    clicks Email, then types the email, a Tab, the password and Return in
    one line. The brain names only Email, and the client checks focus once
    before it types. The line asks, and goes out with `confirmed` after a yes."""
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", '{"risk": 0, "step_done": 1.0}')

    async def go():
        async with _client("macos") as (ws, s):
            await send(ws, "ax.elements", table="t1", frame_seq=17, frame=[128, 96], elements=_secure_table())
            await asyncio.sleep(0.05)
            typed = r'type "sam@example.com\thunter2\n"'
            work = asyncio.create_task(s.call("act", lines=["click 20 21", typed]))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == "click 20 21"
            await ack(ws, c)
            q = await until(ws, "confirm.request")
            assert q["summary"].startswith(typed), q  # asks with confirmations off
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=True)
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == typed and c.get("confirmed") is True, c
            await ack(ws, c)
            assert all(r.endswith("(ok)") for r in await work)

    run(go())


@pytest.mark.parametrize("key", ["return", "space"])
def test_return_after_a_refused_password_field_asks(monkeypatch, key):
    """The client refused `type "hunter2"` into a
    password field the brain could not name, the user said yes, and the
    Return after it went out unasked. Now it asks too."""
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", '{"risk": 0, "step_done": 1.0}')

    async def go():
        async with _client("macos") as (ws, s):
            work = asyncio.create_task(s.call("act", lines=['type "hunter2"', f"press {key}"]))
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await send(
                ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=False, error="secure_field")]
            )
            q = await until(ws, "confirm.request")
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=True)
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == 'type "hunter2"' and c.get("confirmed") is True
            await ack(ws, c)
            q = await until(ws, "confirm.request")
            assert "always asks: credentials" in q["summary"] and "password field" in q["summary"], q
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            out = await work
            assert out[0].endswith("(ok)") and "denied" in out[1], out

    run(go())


# ------------------------------------- what is scrolled out of view (#1591)
# The Windows client lists no row for an element scrolled or collapsed out of
# view, but sends the names it read before that rule in `offscreen`, for the
# gate only. A weak name asks when an element scrolled away names the same
# category, as it did when that element was a row (dev main before #1591).
OFFSCREEN_CASES = [
    ("Expiry date", "12/27", "Card number", "payment"),
    ("Initials", "SR", "Signature", "signature"),
]


@pytest.mark.parametrize("platform", ["windows"])
@pytest.mark.parametrize("weak,typed,strong,category", OFFSCREEN_CASES)
def test_a_weak_field_asks_when_its_strong_name_is_scrolled_out_of_view(
    monkeypatch, platform, weak, typed, strong, category
):
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", '{"risk": 0, "step_done": 1.0}')
    field = el(platform, 1, "field", weak)
    # Scrolled up the page: inside the frame, but out of view.
    away = {k: v for k, v in el(platform, 2, "field", strong).items() if k != "n"}

    async def go():
        async with _client(platform) as (ws, s):
            await send(ws, "ax.elements", table="t1", frame_seq=17, frame=[128, 96], elements=[field], offscreen=[away])
            await asyncio.sleep(0.05)
            work = asyncio.create_task(s.call("act", lines=[f'type #1 "{typed}"']))
            q = await until(ws, "confirm.request")
            assert f'type #1 "{typed}"' in q["summary"], q  # asks with confirmations off
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            assert "denied" in (await work)[0]

    run(go())


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("weak,typed,strong,category", OFFSCREEN_CASES)
def test_the_gate_reads_offscreen_names_and_a_weak_field_alone_still_runs(platform, weak, typed, strong, category):
    p = platform
    field = element(p, 1, "field", weak)
    away = dict(row(element(p, 2, "field", strong)), offscreen=True)
    asked = []
    v = verdict(gate(p, asked=asked, answer=False), line(f'type #1 "{typed}"', field), screen=[row(field), away])
    assert v.action == "deny" and len(asked) == 1 and f"always asks: {category}" in asked[0][1], (weak, asked)
    asked = []
    v = verdict(gate(p, asked=asked), line(f'type #1 "{typed}"', field), screen=[row(field)])
    assert v.action == "allow" and asked == [], (weak, v)


def test_offscreen_elements_are_for_the_gate_only():
    rows = [dict(n=1, role="field", title="Expiry date", x=4, y=40, w=40, h=10)]
    away = [
        dict(role="field", title="Card number", x=4, y=10, w=40, h=10),
        dict(role="password", title="secret", x=4, y=60, w=40, h=10),
        dict(role="button", title="Off the frame", x=4, y=500, w=40, h=10),
    ]
    t = parse_table(dict(table="t1", frame_seq=17, frame=[128, 96], elements=rows, offscreen=away))
    # Never a numbered row, so never in the prompt or an element line.
    assert list(t.elements) == [1] and len(t.lines()) == 1 and "Card number" not in t.state_text()
    # Marked, a password field by role and frame only, nothing off the frame.
    assert t.offscreen == [
        dict(role="field", title="Card number", x=4, y=10, w=40, h=10, offscreen=True),
        dict(role="password", x=4, y=60, w=40, h=10, offscreen=True),
    ]
    with pytest.raises(ValueError):
        parse_table(dict(table="t1", frame_seq=17, frame=[128, 96], elements=rows, offscreen="no"))
    # An old client sends none.
    assert parse_table(dict(table="t1", frame_seq=17, frame=[128, 96], elements=rows)).offscreen == []


def test_text_inside_an_offscreen_button_is_judged_by_that_button():
    from freefall.safety.gate import _container

    text = dict(role="text", title="Open", x=10, y=10, w=20, h=10)
    away = dict(role="button", title="Pay now", x=0, y=0, w=100, h=50, offscreen=True)
    # The offscreen list is the rows main listed: main found this button too.
    assert _container(text, [text, away]) is away
    assert _container(text, [text, dict(away, offscreen=False)]) is not None


@pytest.mark.parametrize("platform", ["windows"])
def test_a_click_over_a_hidden_always_ask_element_asks(monkeypatch, platform):
    """A pixel click lands on the visible "Save", but main's smallest element
    there was a collapsed "Pay now" item: the click asks, as it did on main."""
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", '{"risk": 0, "step_done": 1.0}')
    save = dict(n=1, role="button", title="Save", x=0, y=0, w=60, h=30)
    pay = dict(role="menuitem", title="Pay now", x=10, y=10, w=30, h=10)

    async def go():
        async with _client(platform) as (ws, s):
            await send(ws, "ax.elements", table="t1", frame_seq=17, frame=[128, 96], elements=[save], offscreen=[pay])
            await asyncio.sleep(0.05)
            work = asyncio.create_task(s.call("act", lines=["click 20 15"]))
            q = await until(ws, "confirm.request")
            assert "click 20 15" in q["summary"] and "payment" in q["summary"], q  # confirmations are off
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            assert "denied" in (await work)[0]

    run(go())


@pytest.mark.parametrize("platform", ["windows"])
def test_pressing_text_inside_a_hidden_pay_button_asks(monkeypatch, platform):
    """`press #1` on visible text whose centre is inside a "Pay now" button
    scrolled out of view asks, as it did when that button was a row."""
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", '{"risk": 0, "step_done": 1.0}')
    text = dict(n=1, role="text", title="Open", x=10, y=10, w=20, h=10)
    pay = dict(role="button", title="Pay now", x=0, y=0, w=100, h=50)

    async def go():
        async with _client(platform) as (ws, s):
            await send(ws, "ax.elements", table="t1", frame_seq=17, frame=[128, 96], elements=[text], offscreen=[pay])
            await asyncio.sleep(0.05)
            work = asyncio.create_task(s.call("act", lines=["press #1"]))
            q = await until(ws, "confirm.request")
            assert "press #1" in q["summary"] and "payment" in q["summary"], q  # confirmations are off
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            assert "denied" in (await work)[0]

    run(go())
