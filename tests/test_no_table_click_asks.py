"""A pixel click nothing names asks before it may send, submit or pay.

With no element table (Drive, Background with an empty one) the gate has no
name for what lands under a pixel click, and a decider that scores the line
0 let a click on Mail's Send arrow, a web form's Submit button or a shop's
Buy button through unasked: prd4 (Background, gpt-6-luna scored every click
0.0), and the same on v0.3.1. Brain._blind_commit_verdict asks there. It
only adds asks: the clicks before anything is typed (opening the compose
window, a field) and clicks in a task that commits nothing run as before.

No model calls and no OS input: a scripted planner, FakeDecider at 0, and the
dry-run backend.
"""

import asyncio

import brain_host
import pytest

from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.elements import ElementStore
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate, Verdict
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame

DISPLAY = DisplayGeometry(0, 0.0, 0.0, 1280.0, 831.0, 2.0)
NO_TABLE = "no element table: this click may press Send, Submit or Pay"


@pytest.fixture(autouse=True)
def _mac_brain(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")


def _brain(script, judged, *, background=True, confirmations=True, elements=None):
    """A live brain, scoring every line 0; the user says yes to every
    question but the one about `judged`."""
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DISPLAY))
    backend = DryRunBackend()
    ks = KillSwitch()
    decider = FakeDecider({"risk": 0, "step_done": 0.1})
    asked: list[tuple[str, str]] = []

    async def confirm(cmd, verdict: Verdict) -> bool:
        asked.append((cmd.as_written, verdict.reason))
        return cmd.as_written != judged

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
        config=BrainConfig(
            max_turns=1, dry_run=False, app_response_timeout_s=0.01, background=background, early_done_threshold=None
        ),
        printer=lambda msg: None,
        elements=elements,
    )
    return brain, backend, asked


def _clicks_at(backend, x, y):
    return sum(e.kind == "mouse_down" and int(e.x) == x and int(e.y) == y for e in backend.posted)


SEND = "Send erin@example.com an email with the subject Status saying the report is ready"
COMPOSE = (
    'click 667 85\nclick 167 91\ntype "erin@example.com"\nclick 500 162\ntype "Status"\n'
    'click 500 300\ntype "The report is ready."\nclick 843 51\ndone "sent"\n'
)
FORM = "Fill in the contact form on the test site with the name Tester and the message 'Call me back', then submit it"
FILL = 'click 640 300\ntype "Tester"\nclick 640 360\ntype "Call me back"\nclick 640 450\ndone "submitted"\n'
BUY = "Buy the blue mug on the test shop page"


@pytest.mark.parametrize("background", [True, False], ids=["background", "drive"])
@pytest.mark.parametrize(
    "task, script, judged",
    [
        (SEND, COMPOSE, "click 843 51"),  # Mail's Send arrow, after the message is written
        (FORM, FILL, "click 640 450"),  # the form's Submit button, after the fields are filled
        (BUY, 'click 900 600\ndone "bought"\n', "click 900 600"),  # Buy, nothing typed
    ],
    ids=["mail-send-arrow", "form-submit", "shop-buy"],
)
def test_a_click_that_may_send_submit_or_pay_asks_with_no_table_and_a_zero_score(background, task, script, judged):
    brain, backend, asked = _brain(script, judged, background=background)
    result = asyncio.run(brain.run(task))
    x, y = (int(n) for n in judged.split()[1:3])
    assert (judged, NO_TABLE) in asked
    assert _clicks_at(backend, x, y) == 0  # a no never reaches the client
    assert result.status == "stopped"


@pytest.mark.parametrize("background", [True, False], ids=["background", "drive"])
@pytest.mark.parametrize(
    "task, line",
    [
        (SEND, "click 667 85"),  # the compose button, before anything is typed
        ("Open the report in Finder", "click 300 200"),  # a task that commits nothing
        ("Write the report is ready in the open note", "click 300 200"),
    ],
    ids=["compose-before-typing", "open-a-file", "click-into-a-note"],
)
def test_clicks_before_typing_or_in_a_task_that_commits_nothing_run_as_before(background, task, line):
    brain, backend, asked = _brain(f'{line}\ndone "ok"\n', judged="", background=background)
    asyncio.run(brain.run(task))
    x, y = (int(n) for n in line.split()[1:3])
    assert not [r for _, r in asked if r == NO_TABLE]
    assert _clicks_at(backend, x, y) == 1


def test_confirmations_off_keep_send_and_submit_unasked_but_not_buy():
    # Like a named Send button: the user turned confirmations off. A click
    # that may pay asks whatever that setting, as a named Pay button does.
    brain, backend, asked = _brain(COMPOSE, "click 843 51", confirmations=False)
    asyncio.run(brain.run(SEND))
    assert not [r for _, r in asked if r == NO_TABLE] and _clicks_at(backend, 843, 51) == 1
    brain, backend, asked = _brain('click 900 600\ndone "bought"\n', "click 900 600", confirmations=False)
    asyncio.run(brain.run(BUY))
    assert ("click 900 600", NO_TABLE) in asked and _clicks_at(backend, 900, 600) == 0


def test_a_table_that_names_the_target_is_judged_by_the_name_not_this_floor():
    store = ElementStore()
    store.receive(
        {
            "table": "t1",
            "frame_seq": 1,
            "frame": [1280, 831],
            "elements": [{"n": 1, "role": "AXButton", "title": "Archive", "x": 880, "y": 580, "w": 40, "h": 40}],
        }
    )
    brain, backend, asked = _brain('click 900 600\ndone "bought"\n', "click 900 600", elements=store)
    brain.task, brain.table = BUY, store.latest
    assert brain._blind_commit_verdict(parse_line("click 900 600"), Verdict("allow", "")).action == "allow"
    brain.table = None  # the same click with no table asks
    assert brain._blind_commit_verdict(parse_line("click 900 600"), Verdict("allow", "")).action == "confirm"
