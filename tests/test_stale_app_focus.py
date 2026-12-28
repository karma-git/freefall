"""A focus report read in the app that was in front before must not clear a
type or a Return in the app in front now.

ax_focus names an element, not the app it was read in. After a switch the
brain did not cause (the user switched apps, or an app came forward on its
own), nothing marks focus as moved, and the Mac client's first client.state
naming the new app still carries the focus read on the tick before: a
Finder list while Mail or TextEdit is in front. A list is no text input, so
neither the unknown-focus floor nor the Return floor fired, and a Return in
Mail ran on a zero risk score (main and v0.3.1). A report now counts only
once its client.state arrived FRONT_STALE_S after the front app changed.

The real session and SessionBrain, a FakeDecider at risk 0, no element table.
"""

import asyncio
import json
import time

import pytest
from brain_host import as_brain_host
from test_elements import client, payload
from test_server import frame, send

from freefall.providers.fake import FakeProvider
from freefall.server.dispatch import FOCUS_REPORT_LAG_S, FRONT_STALE_S

UNKNOWN = "the focused element is unknown"
FINDER_LIST = ("Finder", "com.apple.finder", {"role": "AXList", "title": "icon view"})
TEXTEDIT_AREA = ("TextEdit", "com.apple.TextEdit", {"role": "AXTextArea", "title": ""})
NOTES_AREA = ("Notes", "com.apple.Notes", {"role": "AXTextArea", "title": ""})
ROWS = [
    ("TextEdit", "com.apple.TextEdit", FINDER_LIST),
    ("Mail", "com.apple.mail", FINDER_LIST),
    ("Preview", "com.apple.Preview", TEXTEDIT_AREA),
    ("Messages", "com.apple.MobileSMS", NOTES_AREA),
]
IDS = ["textedit-finder-list", "mail-finder-list", "preview-textedit-area", "messages-notes-area"]


def state(app, bundle, focus, keys=None):
    """A client.state. `keys`: keys_bundle, the app keys go to (only a
    client with focus.bundle sends it)."""
    st = {
        "held": [],
        "pointer": {"x": 0, "y": 0},
        "frontmost_app": app,
        "frontmost_bundle": bundle,
        "ax_focus": focus,
    }
    if keys is not None:
        st["keys_bundle"] = keys
    return st


async def run_line(monkeypatch, reports, line, *, settle=0.05, tagged=False):
    """Send `reports` as client.state in order ((delay before, state)), then
    the task; the planner sends `line`. `tagged`: the client has the
    focus.bundle capability (the Mac app's focus reports name their app).
    Returns "ran" or the ask's summary."""
    for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", json.dumps({"risk": 0, "step_done": 1.0}))
    planner = FakeProvider(script=[f'{line}\ndone "ok"\n'])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
    async with client(decider="fake", platform="macos") as (ws, s):
        if tagged:
            s.capabilities.add("focus.bundle")
        for delay, st in reports:
            await asyncio.sleep(delay)
            await send(ws, "client.state", **st)
        await asyncio.sleep(settle)
        await send(ws, "input.text.append", text="Write hello")
        out = None
        async with asyncio.timeout(10):
            while True:
                event = json.loads(await ws.recv())
                kind, data = event["type"], event["data"]
                if kind == "computer.commands":
                    for c in data["cmds"]:
                        if c["line"] == line:
                            out = out or "ran"
                        await send(ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)])
                        await ws.send(frame(seq=18))
                        await send(ws, "media.frame.meta", seq=18, display=7)
                elif kind == "confirm.request":
                    out = out or data["summary"]
                    await send(ws, "confirm.reply", confirm_id=data["confirm_id"], approved=False)
                elif kind == "error" or (kind == "task.updated" and data.get("state") in ("done", "failed")):
                    return out


def stale_switch(app, bundle, prev, *, tagged=False):
    """The previous app's report, then the switch: the first report naming
    `app` still carries the previous app's focus (tagged: with the previous
    app's bundle id, as the Mac client names the app it read)."""
    prev_app, prev_bundle, el = prev
    focus = dict(el, **({"bundle": prev_bundle} if tagged else {}))
    keys = (prev_bundle, bundle) if tagged else (None, None)
    return [(0, state(prev_app, prev_bundle, dict(focus), keys[0])), (0.6, state(app, bundle, dict(focus), keys[1]))]


@pytest.mark.parametrize("line", ['type "hello world"', "press return"])
@pytest.mark.parametrize("app, bundle, prev", ROWS, ids=IDS)
def test_a_stale_report_from_the_app_before_asks_as_unknown_focus(monkeypatch, app, bundle, prev, line):
    """On main and v0.3.1 the type ran unasked in every row, and the Return in
    the TextEdit and Mail rows (a Finder list is no text input)."""
    as_brain_host(monkeypatch, "macos")
    out = asyncio.run(run_line(monkeypatch, stale_switch(app, bundle, prev), line))
    assert out != "ran", f"{line!r} ran on {prev[0]}'s {prev[2]['role']} with {app} in front"
    assert UNKNOWN in out


def test_a_fresh_report_from_the_new_app_counts_after_the_window(monkeypatch):
    """The next tick reads the app now in front: it counts, as on main."""
    as_brain_host(monkeypatch, "macos")
    to = {"role": "AXTextField", "title": "To:"}
    reports = [*stale_switch("Mail", "com.apple.mail", FINDER_LIST), (0.5, state("Mail", "com.apple.mail", to))]
    assert reports[-1][0] >= FRONT_STALE_S
    out = asyncio.run(run_line(monkeypatch, reports, 'type "hello world"', settle=FRONT_STALE_S + 0.1))
    assert out == "ran"


def test_a_report_with_no_app_change_behaves_as_main(monkeypatch):
    """Mail in front all along, its own field reported: the type runs unasked."""
    as_brain_host(monkeypatch, "macos")
    to = {"role": "AXTextField", "title": "To:"}
    reports = [(0, state("Mail", "com.apple.mail", to)), (0.5, state("Mail", "com.apple.mail", to))]
    out = asyncio.run(run_line(monkeypatch, reports, 'type "hello world"', settle=FRONT_STALE_S + 0.1))
    assert out == "ran"


# ---------------------------------------------------------------- clients with focus.bundle


@pytest.mark.parametrize("line", ['type "hello world"', "press return"])
@pytest.mark.parametrize("app, bundle, prev", ROWS, ids=IDS)
def test_with_the_bundle_tag_a_read_from_the_app_before_asks(monkeypatch, app, bundle, prev, line):
    as_brain_host(monkeypatch, "macos")
    reports = stale_switch(app, bundle, prev, tagged=True)
    out = asyncio.run(run_line(monkeypatch, reports, line, settle=FRONT_STALE_S + 0.1, tagged=True))
    assert out != "ran" and UNKNOWN in out  # even after the wait: the tag names the other app


def test_with_the_bundle_tag_a_read_of_the_new_app_counts_at_once(monkeypatch):
    """The tag says the read is of the app in front: no wait needed."""
    as_brain_host(monkeypatch, "macos")
    to = {"role": "AXTextField", "title": "To:", "bundle": "com.apple.mail"}
    reports = [
        (0, state(*FINDER_LIST[:2], dict(FINDER_LIST[2], bundle="com.apple.finder"), "com.apple.finder")),
        (0.6, state("Mail", "com.apple.mail", to, "com.apple.mail")),
    ]
    out = asyncio.run(run_line(monkeypatch, reports, 'type "hello world"', tagged=True))
    assert out == "ran"


def test_with_the_capability_a_report_with_no_bundle_is_unknown(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    to = {"role": "AXTextField", "title": "To:"}
    reports = [
        (0, state("Mail", "com.apple.mail", to, "com.apple.mail")),
        (0.5, state("Mail", "com.apple.mail", to, "com.apple.mail")),
    ]
    out = asyncio.run(run_line(monkeypatch, reports, 'type "hello world"', settle=FRONT_STALE_S + 0.1, tagged=True))
    assert out != "ran" and UNKNOWN in out


def test_with_the_bundle_tag_and_no_app_change_it_behaves_as_main(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    to = {"role": "AXTextField", "title": "To:", "bundle": "com.apple.mail"}
    reports = [
        (0, state("Mail", "com.apple.mail", to, "com.apple.mail")),
        (0.5, state("Mail", "com.apple.mail", to, "com.apple.mail")),
    ]
    out = asyncio.run(run_line(monkeypatch, reports, 'type "hello world"', settle=FRONT_STALE_S + 0.1, tagged=True))
    assert out == "ran"


def test_background_with_the_target_behind_another_app_counts_the_targets_read(monkeypatch):
    """Background: keys go to the target (Notes) behind another app (Safari),
    so no frontmost_bundle is sent; the read is of the target and keys_bundle
    names it: the report counts, as on main."""
    as_brain_host(monkeypatch, "macos")
    body = {"role": "AXTextArea", "title": "Body", "bundle": "com.apple.Notes"}
    behind = state("Safari", None, body, "com.apple.Notes")
    reports = [(0, behind), (0.5, dict(behind))]
    out = asyncio.run(run_line(monkeypatch, reports, 'type "hello world"', settle=FRONT_STALE_S + 0.1, tagged=True))
    assert out == "ran"


def test_with_the_bundle_tag_a_read_not_of_the_app_keys_go_to_is_unknown(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    body = {"role": "AXTextArea", "title": "Body", "bundle": "com.apple.Safari"}
    reports = [
        (0, state("Safari", None, body, "com.apple.Notes")),
        (0.5, state("Safari", None, body, "com.apple.Notes")),
    ]
    out = asyncio.run(run_line(monkeypatch, reports, 'type "hello world"', settle=FRONT_STALE_S + 0.1, tagged=True))
    assert out != "ran" and UNKNOWN in out


# ---------------------------------------------------------------- the planned focus after a switch

NOTES_FIELD = {"n": 3, "role": "AXTextField", "title": "Title", "x": 4, "y": 10, "w": 80, "h": 16}


async def planned_then_switch(monkeypatch, *, tagged, early=False, element=None, line='type "see you soon"'):
    """Turn 1 clicks a text field in Notes (planned focus: that field). Well
    after it ran, the user switches to Mail, and the report naming Mail names
    a button (held back: inside the window untagged, or read in Notes when
    tagged). Turn 2 sends `line`.
    `early`: the client.state naming Mail comes 1.0 s after the click (within
    FOCUS_REPORT_LAG_S, so not counted as a switch), and the button report
    0.3 s later (1.3 s after the click, so main counts it).
    `element`: the reported element instead of the Send button.
    Returns the ask's summary, or "ran", and whether turn 2 was judged after
    the switch."""
    for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", json.dumps({"risk": 0, "step_done": 0.0}))
    planner = FakeProvider(script=["click 20 18\n", f'{line}\ndone "ok"\n'])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
    el = element or {"role": "AXButton", "title": "Send"}
    button = {**el, **({"bundle": "com.apple.Notes"} if tagged else {})}
    notes_keys, mail_keys = ("com.apple.Notes", "com.apple.mail") if tagged else (None, None)
    async with client(decider="fake", platform="macos") as (ws, s):
        if tagged:
            s.capabilities.add("focus.bundle")
        await send(ws, "ax.elements", **payload(NOTES_FIELD))
        await send(ws, "client.state", **state("Notes", "com.apple.Notes", None, notes_keys))
        await asyncio.sleep(0.05)
        await send(ws, "input.text.append", text="Write see you soon")
        out, switched_t, seq = None, None, 18
        async with asyncio.timeout(15):
            while True:
                event = json.loads(await ws.recv())
                kind, data = event["type"], event["data"]
                if kind == "computer.commands":
                    for c in data["cmds"]:
                        if c["line"] == line:
                            out = out or "ran"
                        await send(ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)])
                        if c["line"].startswith("click") and early:
                            # The switch comes within FOCUS_REPORT_LAG_S of the click, then a
                            # report main counts, read in Notes before the switch.
                            await asyncio.sleep(1.0)
                            await send(ws, "client.state", **state("Mail", "com.apple.mail", None, mail_keys))
                            switched_t = time.monotonic()
                            await asyncio.sleep(0.3)
                            after = {"after_cmd": c["cmd_id"]}
                            await send(
                                ws, "client.state", **state("Mail", "com.apple.mail", {**button, **after}, mail_keys)
                            )
                        elif c["line"].startswith("click"):
                            # The user switches to Mail well after the click ran (no line of
                            # the brain's), before the next turn: its report names a button.
                            await asyncio.sleep(FOCUS_REPORT_LAG_S + 0.2)
                            after = {"after_cmd": c["cmd_id"]}  # read after the click, as the client tags it
                            mail = state("Mail", "com.apple.mail", {**button, **after}, mail_keys)
                            await send(ws, "client.state", **mail)
                            switched_t = time.monotonic()
                        seq += 1
                        await ws.send(frame(seq=seq))
                        await send(ws, "media.frame.meta", seq=seq, display=7)
                        await send(ws, "ax.elements", **payload(NOTES_FIELD, seq=seq))
                elif kind == "confirm.request":
                    out = out or data["summary"]
                    await send(ws, "confirm.reply", confirm_id=data["confirm_id"], approved=False)
                elif kind == "error" or (kind == "task.updated" and data.get("state") in ("done", "failed")):
                    return out, switched_t


@pytest.mark.parametrize("tagged", [False, True], ids=["no-tag", "tag"])
def test_after_a_switch_the_focus_planned_in_the_app_before_is_unknown(monkeypatch, tagged):
    """Main asks here because the button report counts (a typed space presses
    it). Dropping that report must not leave the Notes field the brain planned
    as the only focus: the line asks as unknown focus."""
    as_brain_host(monkeypatch, "macos")
    out, switched_t = asyncio.run(planned_then_switch(monkeypatch, tagged=tagged))
    assert switched_t is not None
    # Main asks on the button; this change asks as unknown focus. Either way
    # it asks: dropping the report never leaves the plan from the app before.
    assert out not in (None, "ran"), "typed into the app now in front on the focus planned in the app before"


@pytest.mark.parametrize("tagged", [False, True], ids=["no-tag", "tag"])
def test_a_held_back_report_main_counts_makes_focus_unknown_after_an_early_switch(monkeypatch, tagged):
    """The switch comes within FOCUS_REPORT_LAG_S of the click (so it is not
    counted as a switch) and a report main counts names the Send button, read
    before the switch. Main asks on the button. Holding that report back must
    not leave the Notes field the brain planned as the only focus."""
    as_brain_host(monkeypatch, "macos")
    out, switched_t = asyncio.run(planned_then_switch(monkeypatch, tagged=tagged, early=True))
    assert switched_t is not None
    assert out not in (None, "ran"), "typed on the planned Notes field with a report main counts held back"


@pytest.mark.parametrize("tagged", [False, True], ids=["no-tag", "tag"])
def test_a_held_back_password_report_still_asks_for_a_one_word_type(monkeypatch, tagged):
    """As above, with the report naming a password field and a one-word type:
    main asks (the one-word secret check reads the report). The held-back
    report must still reach that check."""
    as_brain_host(monkeypatch, "macos")
    pw = {"role": "AXSecureTextField", "title": "Password"}
    out, switched_t = asyncio.run(
        planned_then_switch(monkeypatch, tagged=tagged, early=True, element=pw, line='type "hello"')
    )
    assert switched_t is not None
    assert out not in (None, "ran"), "typed one word into a reported password field held back"


@pytest.mark.parametrize("tagged", [False, True], ids=["no-tag", "tag"])
def test_a_held_back_button_report_still_asks_for_a_spaced_type_into_a_named_field(monkeypatch, tagged):
    """As above, with a spaced type into the Notes field by its table number
    (el_type): main asks on the reported button (an older client types
    through keys into whatever has focus). The held-back report must still
    reach that check."""
    as_brain_host(monkeypatch, "macos")
    out, switched_t = asyncio.run(
        planned_then_switch(monkeypatch, tagged=tagged, early=True, line='type #3 "see you soon"')
    )
    assert switched_t is not None
    assert out not in (None, "ran"), "typed into a named field with a held-back button report"
