"""An unknown-focus Return asks whatever the confirmations setting only where
the front app may run a shell line.

A Return (Control+M, J or O, a typed line break) with nothing naming the
focus asks even with confirmations off when the front app is unknown, or is
one of SHELL_LINE_APPS: a terminal, an editor or IDE with a built-in
terminal, a remote desktop, screen sharing or virtual machine app. With a
known front app outside that list (Safari, Mail, Slack) it follows the
confirmations switch, as on main. A terminal element always asks.

The second half replays whole-screen sessions in the in-process brain: no
element table, so focus is known only from the client's report, and a line
that moves focus makes that report stale for the rest of the turn.

No real model, screen or key: a decider scoring 0 and a fake client."""

import asyncio

import pytest
from brain_host import as_brain_host

from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.safety import gate as g
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame

DISPLAY = DisplayGeometry(0, 0.0, 0.0, 1280.0, 831.0, 2.0)
KNOWN_NOT_SHELL = [
    "com.apple.Safari",
    "com.apple.mail",
    "com.tinyspeck.slackmacgap",
    "com.google.Chrome",
    "com.apple.Notes",
    "com.apple.dt.Xcode",
]
SUBMITS = ["press return", "press control+m", "press control+j", "press control+o", 'type "echo hi\\n"']
TERMINAL = {"role": "AXTextArea", "title": "Terminal"}


@pytest.fixture(autouse=True)
def _mac(monkeypatch):
    as_brain_host(monkeypatch, "macos")


def gate(confirmations):
    return SafetyGate(FakeDecider({"risk": 0}), live=False, confirmations=confirmations, platform="macos")


def verdict(gt, line, **kw):
    cmd = parse_line(line)
    return asyncio.run(gt.finalize(cmd, asyncio.run(gt.assess(cmd, **kw))))


# ------------------------------------------------------------ the gate


@pytest.mark.parametrize("app", sorted(g.SHELL_LINE_APPS))
def test_every_shell_line_app_asks_with_confirmations_off(app):
    v = verdict(gate(False), "press return", app=app)
    assert v.action == "confirm" and v.force, (app, v)


@pytest.mark.parametrize("app", sorted(g.SHELL_LINE_APPS))
def test_a_bundle_id_matches_whatever_its_case(app):
    assert g.may_run_shell_line(app.upper())


@pytest.mark.parametrize("app", [None, ""])
@pytest.mark.parametrize("line", SUBMITS)
def test_with_no_front_app_known_it_asks_with_confirmations_off(app, line):
    v = verdict(gate(False), line, app=app)
    assert v.action == "confirm" and v.force, (app, line, v)


@pytest.mark.parametrize("app", KNOWN_NOT_SHELL)
@pytest.mark.parametrize("line", SUBMITS)
def test_a_known_non_terminal_front_app_follows_the_confirmations_switch(app, line):
    off = verdict(gate(False), line, app=app)
    assert off.action == "allow" and not off.force, (app, line, off)
    on = verdict(gate(True), line, app=app)
    assert on.action == "confirm" and not on.force, (app, line, on)


@pytest.mark.parametrize(
    "app",
    [
        "com.apple.terminal.helper",
        "xcom.apple.terminal",
        "com.microsoft.vscode.helper",
        "com.jetbrains",
        "com.apple.screensharingagent",
        "terminal",
    ],
)
def test_bundle_ids_match_whole_never_as_a_substring(app):
    assert not g.may_run_shell_line(app)
    assert verdict(gate(False), "press return", app=app).action == "allow"


@pytest.mark.parametrize("app", KNOWN_NOT_SHELL)
def test_a_terminal_element_asks_in_any_front_app(app):
    v = verdict(gate(False), "press return", app=app, targets=[TERMINAL])
    assert v.action == "confirm" and v.force, (app, v)


def test_the_list_holds_terminals_editors_and_remote_apps():
    assert g.TERMINAL_APPS <= g.SHELL_LINE_APPS
    for app in ("com.microsoft.vscode", "com.jetbrains.pycharm", "com.apple.screensharing", "com.microsoft.rdc.macos"):
        assert app in g.SHELL_LINE_APPS
    assert all(app == app.casefold() for app in g.SHELL_LINE_APPS)


# ----------------------------------------------- whole-screen sessions


def brain_run(script, confirmations, bundle=None, report=None, switched_at=None):
    """One turn of the in-process brain with no element table. `bundle`: the
    front app the client reports; `report`: a focus report that counts at
    the start of the turn; `switched_at`: from the line with this index on,
    another app came to the front by no line of the brain's (as
    SessionBrain._focus_unknown_after_switch reads front_changed_t with no
    fresh report). Every ask is answered yes."""
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DISPLAY))
    backend = DryRunBackend()
    ks = KillSwitch()
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    asked: list[str] = []

    async def confirm(cmd, v):
        asked.append(cmd.as_written)
        return True

    brain = Brain(
        provider=FakeProvider(script=[script], chunk=5),
        decider=decider,
        ring=ring,
        executor=Executor(backend, clock, ks),
        gate=SafetyGate(
            decider, live=True, confirm=confirm, confirmations=confirmations, mode="mutating", platform="macos"
        ),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(max_turns=1, dry_run=False, app_response_timeout_s=0.01, early_done_threshold=None),
        printer=lambda m: None,
    )

    async def front_bundle():
        return bundle

    brain.front_bundle = front_bundle
    brain.plan_app_now = lambda: bundle
    if report is not None:
        brain.client_focus = lambda: report
    if switched_at is not None:
        planned = brain._plan
        lines = []

        def plan(cmd):
            lines.append(cmd)
            return planned(cmd)

        brain._plan = plan
        brain._focus_unknown_after_switch = lambda: len(lines) > switched_at
    asyncio.run(brain.run("look up the weather in Paris"))
    return asked


SEARCH = {"role": "AXTextField", "title": "Search"}
CLICK_TYPE_RETURN = 'click 300 400\ntype "weather paris"\npress return\ndone "x"\n'
TYPE_RETURN = 'type "weather paris"\npress return\ndone "x"\n'
TYPE_BREAK = 'type "weather paris\\n"\ndone "x"\n'

# (script, report at turn start, front bundle, what asks with confirmations off)
NO_TABLE = [
    (TYPE_RETURN, None, "com.apple.Safari", []),
    (TYPE_RETURN, SEARCH, "com.apple.Safari", []),
    (TYPE_BREAK, SEARCH, "com.apple.Safari", []),
    # A click on nothing the brain can name may send keys to another app:
    # the front app is unknown for the rest of the turn, so Return asks.
    (CLICK_TYPE_RETURN, None, "com.apple.Safari", ["press return"]),
    (TYPE_RETURN, None, None, ["press return"]),
    (TYPE_RETURN, SEARCH, None, ["press return"]),
    (TYPE_RETURN, None, "com.apple.Terminal", ["press return"]),
    (TYPE_RETURN, SEARCH, "com.microsoft.VSCode", ["press return"]),
    (TYPE_BREAK, SEARCH, "com.apple.Terminal", ['type "weather paris\\n"']),
]


@pytest.mark.parametrize(("script", "report", "bundle", "asks"), NO_TABLE)
def test_a_whole_screen_turn_with_confirmations_off(script, report, bundle, asks):
    assert brain_run(script, False, bundle, report) == asks


@pytest.mark.parametrize(("script", "report", "bundle", "asks"), NO_TABLE)
def test_a_whole_screen_turn_with_confirmations_on_asks_at_return(script, report, bundle, asks):
    # As on main: a Return or typed line break with focus unknown asks.
    asked = brain_run(script, True, bundle, report)
    assert asked and asked[-1] in ("press return", 'type "weather paris\\n"'), asked


def test_an_app_brought_forward_during_the_turn_makes_the_front_app_unknown():
    """The turn began in Safari; before the Return the user brought another
    app (a terminal, say) forward. The Return's front app is unknown, so it
    asks even with confirmations off."""
    assert brain_run(TYPE_RETURN, False, "com.apple.Safari", SEARCH) == []
    assert brain_run(TYPE_RETURN, False, "com.apple.Safari", SEARCH, switched_at=1) == ["press return"]
