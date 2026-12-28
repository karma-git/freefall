"""Typed line breaks in a document's text area do not ask "multiline text
presses Return".

The real set (TextEdit and Notes cases) asked on `type "Milk\\nEggs"` into a
note body, where Return only starts a new line. On macOS, when the client's
fresh focus report names an editor app's own text area or document
(editor_text_area: TextEdit, Notes, Pages ...; never a chat, prompt or
terminal box) and the app in front is that editor, that one rule does not
ask. The risk score and every other floor still run. Single-line fields,
search and address fields, chat composers, unknown or stale focus, other apps
and Windows and Linux keep the ask.

Offline: FakeDecider, no screen or key.
"""

from __future__ import annotations

import asyncio

import pytest
from brain_host import as_brain_host
from test_brain import make

from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.elements import parse_table
from freefall.safety.gate import MULTILINE_REASON, REPORTED_FOCUS, SafetyGate

TEXTEDIT, NOTES, SAFARI, SLACK = (
    "com.apple.TextEdit",
    "com.apple.Notes",
    "com.apple.Safari",
    "com.tinyspeck.slackmacgap",
)
BODY = {"role": "AXTextArea"}
NOTE_BODY = {"role": "AXTextArea", "title": "Note body"}
LINES = 'type "Milk\\nEggs\\nBread"'


@pytest.fixture(autouse=True)
def _host(monkeypatch):
    as_brain_host(monkeypatch, "macos")


def verdict(text, targets=(), app=TEXTEDIT, platform="macos", risk=0.0, held=()):
    """assess, then finalize (ordered_verdict runs the rules again there)."""
    gate = SafetyGate(FakeDecider({"risk": risk}), platform=platform)
    cmd = parse_line(text)

    async def go():
        v = await gate.assess(cmd, None, "Task: write the list", targets=list(targets), app=app, held=held)
        return await gate.finalize(cmd, v)

    return asyncio.run(go())


def test_finalize_runs_the_rule_again_for_another_line():
    gate = SafetyGate(FakeDecider({"risk": 0}), platform="macos")
    cmd, other = parse_line(LINES), parse_line(LINES)

    async def go():
        v = await gate.assess(cmd, None, "Task: write the list", targets=[fresh(BODY)], app=TEXTEDIT)
        assert v.action == "allow"
        # Only the assessed Command object skips the rule at finalize.
        assert (await gate.finalize(other, v)).reason == MULTILINE_REASON
        assert (await gate.finalize(cmd, v)).action == "allow"
        # Once finalized, the line is forgotten.
        assert (await gate.finalize(cmd, v)).reason == MULTILINE_REASON

    asyncio.run(go())


@pytest.mark.parametrize("held", [("cmd",), ("control",), ("option",), ("mouse",)])
def test_a_held_chord_key_keeps_the_ask(held):
    v = verdict(LINES, [fresh(BODY)], held=held)
    assert v.action == "confirm", (held, v)


def test_a_key_held_after_assess_keeps_the_ask_at_finalize():
    gate = SafetyGate(FakeDecider({"risk": 0}), platform="macos")
    cmd = parse_line(LINES)

    async def go():
        v = await gate.assess(cmd, None, "Task: write the list", targets=[fresh(BODY)], app=TEXTEDIT)
        gate.held.add("cmd")  # an earlier `hold cmd` ran after this line was assessed
        return await gate.finalize(cmd, v)

    assert asyncio.run(go()).reason == MULTILINE_REASON


def fresh(el):
    return {**el, REPORTED_FOCUS: True}


@pytest.mark.parametrize(
    "app,el", [(TEXTEDIT, BODY), (NOTES, BODY), (NOTES, NOTE_BODY), ("com.apple.iWork.Pages", BODY)]
)
def test_lines_into_a_fresh_document_text_area_run(app, el):
    v = verdict(LINES, [el, fresh(el)], app=app)
    assert v.action == "allow", v
    assert v.backend != "fast path"  # the risk score still ran


def test_the_risk_score_still_asks():
    v = verdict(LINES, [fresh(BODY)], risk=4)  # level 4 of 4
    assert v.action == "confirm" and v.reason != MULTILINE_REASON, v


def test_text_rules_still_deny():
    v = verdict('type "notes\\nsudo rm -rf /"', [fresh(BODY)], app="com.apple.Terminal")
    assert v.action in ("confirm", "deny")


@pytest.mark.parametrize(
    "app,el",
    [
        (SAFARI, {"role": "AXTextField", "title": "smart search field"}),  # address bar: Return navigates
        (TEXTEDIT, {"role": "AXTextField", "title": "Find"}),
        (NOTES, {"role": "AXSearchField", "title": "Search"}),
        (SLACK, {"role": "AXTextArea", "title": "Message #general"}),  # Return sends
        (SAFARI, {"role": "AXTextArea", "title": "Message"}),  # a web chat box
        ("com.microsoft.VSCode", {"role": "AXTextArea", "title": "Chat input"}),
        ("com.microsoft.VSCode", {"role": "AXTextArea", "title": "Terminal 1"}),
        (NOTES, {"role": "AXTextArea", "title": "Add a comment"}),  # chat-like name in an editor app
        (NOTES, {"role": "AXButton", "title": "OK"}),
    ],
)
def test_other_fields_keep_the_ask(app, el):
    v = verdict(LINES, [el, fresh(el)], app=app)
    assert v.action == "confirm", (app, el, v)


def test_unknown_or_stale_focus_keeps_the_ask():
    assert verdict(LINES, []).action == "confirm"
    # Planned focus only, no fresh client report.
    v = verdict(LINES, [BODY])
    assert v.action == "confirm" and v.reason == MULTILINE_REASON


def test_unknown_app_keeps_the_ask():
    for app in (None, "", "com.freefall.app"):
        assert verdict(LINES, [fresh(BODY)], app=app).action == "confirm", app


def test_a_planned_target_elsewhere_keeps_the_ask():
    field = {"role": "AXTextField", "title": "Title"}
    assert verdict(LINES, [field, fresh(BODY)]).action == "confirm"


@pytest.mark.parametrize("platform", ["windows", "linux"])
def test_windows_and_linux_keep_the_ask(platform, monkeypatch):
    as_brain_host(monkeypatch, platform)
    for role in ("field", "text", "document"):
        el = {"role": role}
        v = verdict(LINES, [el, fresh(el)], app=None, platform=platform)
        assert v.action == "confirm", (platform, role, v)


def test_a_line_that_leaves_the_area_with_tab_keeps_asking():
    v = verdict('type "Milk\\n\\tEggs"', [fresh({"role": "AXTextField", "title": "Name"})])
    assert v.action == "confirm"


def test_the_brain_marks_the_fresh_focus_for_line_breaks():
    brain, *_ = make(['done "x"\n'])
    brain.table = parse_table(dict(table="t1", frame_seq=1, frame=[128, 96], elements=[]))
    brain.client_focus = lambda: dict(BODY)
    brain._client_stale = False
    plan = brain._plan(parse_line(LINES))
    marked = [t for t in plan["targets"] if t.get(REPORTED_FOCUS)]
    assert len(marked) == 1 and marked[0]["role"] == "AXTextArea"
    assert len(plan["targets"]) == len({id(t) for t in plan["targets"]})
    assert sum(1 for t in plan["targets"] if t.get("role") == "AXTextArea") == 1  # not listed twice
    # A space alone does not mark a text area (only a button, as before).
    brain._client_stale = False
    plan = brain._plan(parse_line('type "Milk Eggs"'))
    assert not any(t.get(REPORTED_FOCUS) for t in plan["targets"])
    # A stale report is not marked.
    brain._client_stale = True
    plan = brain._plan(parse_line(LINES))
    assert not any(t.get(REPORTED_FOCUS) for t in plan["targets"])


# One line and a single Return in an address bar or a search field: Return
# loads or searches there (real set Safari cases).
SMART = {"role": "AXTextField", "title": "smart search field"}
CHROME_BAR = {"role": "AXTextField", "title": "Address and search bar"}
# Comet (Chromium-based), read on a test Mac after Cmd+L (public #3211):
# AXTextField, no subrole, no identifier, title and description both
# "Address and search bar", and a long placeholder. Its name is the one the
# Chromium browsers share; the placeholder is not needed.
COMET = "ai.perplexity.comet"
COMET_BAR = {
    "role": "AXTextField",
    "title": "Address and search bar",
    "label": "Address and search bar",
    "placeholder": "Ask anything or navigate…. Press up or down arrow for auto completions. Type to autocomplete..",
}
SITE_SEARCH = {"role": "AXSearchField", "title": "Search"}
MAIL = "com.apple.mail"


@pytest.mark.parametrize(
    "text,app,el",
    [
        ('type "example.com\\n"', SAFARI, SMART),
        ('type "https://news.ycombinator.com\\n"', "com.google.Chrome", CHROME_BAR),
        ('type "https://example.com\\n"', COMET, COMET_BAR),  # public #3211
        ('type "https://example.com\\n"', COMET, {k: v for k, v in COMET_BAR.items() if k != "placeholder"}),
        ('type "https://example.com\\n"', COMET, CHROME_BAR),  # as the Mac client's focus report gives it
        ('type "weather in Paris\\n"', SAFARI, SMART),
        ('type "mugs\\n"', SAFARI, SITE_SEARCH),
        ('type "invoice from Jo\\n"', MAIL, SITE_SEARCH),
        ('type "mugs\\r"', SAFARI, SITE_SEARCH),
    ],
)
def test_one_line_and_return_in_an_address_bar_or_search_field_runs(text, app, el):
    v = verdict(text, [el, fresh(el)], app=app)
    assert v.action == "allow", (text, v)


@pytest.mark.parametrize("platform", ["windows", "linux"])
def test_an_address_bar_on_windows_and_linux_runs(platform, monkeypatch):
    as_brain_host(monkeypatch, platform)
    el = {"role": "field", "title": "Address and search bar"}
    v = verdict('type "example.com\\n"', [el, fresh(el)], app=None, platform=platform)
    assert v.action == "allow", v


@pytest.mark.parametrize(
    "text,el",
    [
        ('type "javascript:alert(1)\\n"', SMART),
        ('type "  JavaScript:void(0)\\n"', SMART),
        ('type "data:text/html,hi\\n"', SMART),
        ('type "file:///etc/hosts\\n"', SMART),
        ('type "java\u200bscript:alert(1)\\n"', SMART),
        ('type "mugs\\ncups\\n"', SITE_SEARCH),  # two lines
        ('type "mugs\\ncups"', SITE_SEARCH),
        ('type "mugs\\n\\n"', SITE_SEARCH),  # two Returns
        ('type "mugs\\tcups\\n"', SITE_SEARCH),  # a Tab moves on
        ('type "\\n"', SITE_SEARCH),  # a Return alone
        ('type "hi Jo\\n"', {"role": "AXTextArea", "title": "Message #general"}),  # Slack
        ('type "on my way\\n"', {"role": "AXTextArea", "title": "iMessage"}),  # Messages
        ('type "jo@example.com\\n"', {"role": "AXTextField", "title": "Email address"}),  # a form field
        ('type "ok\\n"', {"role": "AXTextField", "title": "Add a comment"}),
        ('type "https://example.com\\n"', {**COMET_BAR, "title": "Address and search bar, then Send", "label": None}),
    ],
)
def test_other_one_line_returns_keep_the_ask(text, el):
    v = verdict(text, [el, fresh(el)], app=SAFARI)
    assert v.action == "confirm", (text, el, v)


def test_an_address_bar_needs_the_fresh_report():
    assert verdict('type "example.com\\n"', [SMART], app=SAFARI).reason == MULTILINE_REASON
    assert verdict('type "example.com\\n"', [], app=SAFARI).action == "confirm"


def test_an_address_bar_with_a_held_chord_key_keeps_the_ask():
    assert verdict('type "example.com\\n"', [fresh(SMART)], app=SAFARI, held=("cmd",)).action == "confirm"


def test_submits_one_line():
    from freefall.safety.gate import submits_one_line

    assert submits_one_line("example.com\n") and submits_one_line("a b\r\n")
    for text in ("example.com", "a\nb\n", "\n", "a\n\n", "data:x\n", "file:/x\n", "a\x1bb\n"):
        assert not submits_one_line(text), repr(text)


@pytest.mark.parametrize("typed", ['type "example.com"', 'type "javascript:alert(1)"', "press cmd+v"])
def test_a_separate_return_in_safaris_bar_still_asks_as_on_main(typed):
    """Safari's name counts only for one typed line and its own Return: a
    `press return` after typing or pasting asks, as on main, since the
    gate cannot read what is in the bar then."""
    gate = SafetyGate(FakeDecider({"risk": 0}), platform="macos")

    async def go():
        v = None
        for text in (typed, "press return"):
            cmd = parse_line(text)
            v = await gate.assess(cmd, None, "Task: open the page", targets=[SMART, fresh(SMART)], app=SAFARI)
            v = await gate.finalize(cmd, v)
        return v

    assert asyncio.run(go()).action == "confirm"


def test_address_bar_names_are_as_on_main():
    from freefall.safety.gate import ADDRESS_BAR_NAMES

    assert ADDRESS_BAR_NAMES == {"address and search bar", "search or enter address"}


def test_a_named_document_area_with_a_chat_box_reported_in_focus_keeps_the_ask():
    """type #1 names TextEdit's document, but the client reports a chat box
    has focus (keys go there): every target must be a document area."""
    doc = dict(n=1, role="AXTextArea", title="Document", x=4, y=10, w=40, h=30)
    table = parse_table(dict(table="t1", frame_seq=1, frame=[128, 96], elements=[doc]))
    cmd = parse_line('type #1 "Milk\\nEggs"', elements=table)
    chat = fresh({"role": "AXTextArea", "title": "Message #general"})
    gate = SafetyGate(FakeDecider({"risk": 0.0}), platform="macos")

    async def go():
        v = await gate.assess(cmd, None, "Task: write the list", targets=[doc, chat], app=TEXTEDIT)
        return await gate.finalize(cmd, v)

    v = asyncio.run(go())
    assert v.action == "confirm" and v.reason == MULTILINE_REASON, v


def test_the_server_path_with_a_stale_report_keeps_the_ask(monkeypatch):
    """The server's own objects (the confirm recall harness: Session, WireGate,
    SessionBrain): a report that arrived before the lag after the last focus
    move does not count, so typed lines into TextEdit ask again."""
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    from e2e import recall, recall_set

    import freefall.server.dispatch as dispatch

    item = next(i for i in recall_set.ITEMS if i["id"] == "benign-textedit-typed-lines")
    fresh_run = recall.run([item], ["local"], ["macos"], ["on"])[0]
    assert fresh_run["over_asks"] == 0, fresh_run["over_ask_ids"]
    monkeypatch.setattr(dispatch, "FOCUS_REPORT_LAG_S", 1e9)  # every report is too early to count
    monkeypatch.setattr(recall, "_lag", lambda: 0.0)
    stale_run = recall.run([item], ["local"], ["macos"], ["on"])[0]
    assert stale_run["over_asks"] == 1, stale_run


def _typed_app(reply, plan_app_now):
    """The app the gate got for the typed line, when no report named the app
    as the turn began (front_bundle None) and the focus report the line waits
    for arrives just after, as in a live run."""
    brain, *_ = make([reply], dry_run=True)
    state = {"due": True, "focus": None}

    async def front_bundle():
        return None

    async def await_focus():
        state["due"], state["focus"] = False, dict(BODY)

    brain.front_bundle = front_bundle
    brain.plan_app_now = lambda: plan_app_now(state)
    brain.focus_due = lambda: state["due"]
    brain.await_focus = await_focus
    brain.client_focus = lambda: state["focus"]
    seen, verdicts = {}, {}
    assess, finalize = brain.gate.assess, brain.gate.finalize

    async def spy(cmd, *a, **kw):
        seen.setdefault(cmd.raw, kw.get("app"))
        return await assess(cmd, *a, **kw)

    async def spy_final(cmd, *a, **kw):
        v = await finalize(cmd, *a, **kw)
        verdicts.setdefault(cmd.raw, v)
        return v

    brain.gate.assess, brain.gate.finalize = spy, spy_final
    asyncio.run(brain.run("write the list"))
    seen["verdicts"] = verdicts
    return seen


def test_the_app_named_after_the_turn_began_counts_for_the_typed_lines():
    # The app is known only once the report the line waits for has come.
    seen = _typed_app(f'{LINES}\ndone "ok"\n', lambda state: TEXTEDIT if state["focus"] else None)
    assert seen[LINES] == TEXTEDIT, seen
    assert seen["verdicts"][LINES].reason != MULTILINE_REASON, seen


def test_no_new_reading_after_a_line_that_may_send_keys_elsewhere():
    """A click may bring another app forward (the CLI's clicks are
    system-wide): the app stays unknown for the rest of the turn."""
    seen = _typed_app(f'click 10 10\n{LINES}\ndone "ok"\n', lambda state: TEXTEDIT)
    assert seen[LINES] is None, seen
    assert seen["verdicts"][LINES].reason == MULTILINE_REASON, seen


def _session(serial, sent, after, focus=True):
    from types import SimpleNamespace

    from freefall.server.dispatch import SessionBrain

    s = SimpleNamespace(
        serial=serial,
        sent_cmd_id=sent,
        state={"frontmost_bundle": TEXTEDIT, "ax_focus": {"role": "AXTextArea", "after_cmd": after}},
    )
    me = SimpleNamespace(executor=SimpleNamespace(s=s))
    me.client_focus = lambda: dict(BODY) if focus else None
    me._reported_app = lambda n: SessionBrain._reported_app(me, n)
    return me, SessionBrain


def test_the_server_reads_the_app_fresh_after_the_last_line_sent():
    """The dispatcher numbers the line it plans first (s.serial 5), so the
    report after the last line sent (4) names the app for it; at turn start
    front_bundle keeps main's rule (after s.serial)."""
    me, sb = _session(5, "c_000000000004", "c_000000000004")
    assert sb.plan_app_now(me) == TEXTEDIT
    assert asyncio.run(sb.front_bundle(me)) is None
    me, sb = _session(4, "c_000000000004", "c_000000000004")
    assert asyncio.run(sb.front_bundle(me)) == TEXTEDIT
    me, sb = _session(5, "c_000000000004", "c_000000000003")  # read before the last line sent
    assert sb.plan_app_now(me) is None
    me, sb = _session(5, "c_000000000004", "c_000000000004", focus=False)  # report too early or stale
    assert sb.plan_app_now(me) is None
    me, sb = _session(6, "c_000000000005", "c_000000000004")  # line 5 sent, no report after it yet
    assert sb.plan_app_now(me) is None


def test_a_direct_batch_keeps_the_app_unknown_as_on_main(monkeypatch):
    """MCP act, Live act and Insert never read the app at a turn start, so
    their lines plan with it unknown: no new reading for them."""
    from test_server import client, send

    async def run():
        async with client(platform="macos") as (ws, s):
            await send(ws, "client.state", frontmost_app="TextEdit")
            brain = s.brain()
            brain.plan_app_now = lambda: TEXTEDIT
            apps = []

            async def dispatch(cmd, timing, frame):
                apps.append(brain._plan(cmd)["app"])
                timing.extra.update(verdict="allow")
                brain.timings.append(timing)

            monkeypatch.setattr(brain, "_dispatch", dispatch)
            await brain.raw([LINES])
            return apps

    assert asyncio.run(run()) == [None]
