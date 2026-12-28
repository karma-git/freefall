"""With no element table, a task that commits something asks once, at its
first pixel click, about the commit itself.

#811 asks at a pixel click with no table only once something was typed in
the task, so the clicks that send an already written draft, submit an
already filled form or press a canned reply went through unasked whenever
nothing was typed. Nothing names what lands under such a click, and the
first click is often the one that opens a compose window, not the Send.
So the first allowed pixel click in such a task asks about the task's
commit ("This task will send a message. Allow Freefall to do it?"): a yes
allows that commit for the task, and later clicks follow #811's rules; a no
stops the task, and nothing after it runs. A new task, or one that commits
something else, asks again.

No model calls and no OS input: a scripted planner, FakeDecider at 0, and the
dry-run backend.
"""

import asyncio
import json

import brain_host
import pytest
from test_elements import client
from test_no_table_click_asks import NO_TABLE, _brain, _clicks_at
from test_server import send

from freefall.brain import Brain
from freefall.commands import parse_line
from freefall.elements import ElementStore
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import Verdict


@pytest.fixture(autouse=True)
def _mac_brain(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")


def ask(kind):
    return f"This task will {kind}. Allow Freefall to do it?"


SEND_DRAFT = "Send the draft to Erin in Mail"
FORM = "Submit the contact form on the test site"
REPLY = "Reply to Jo with the Sounds good quick reply"
CASES = [
    (SEND_DRAFT, "click 843 51", "send a message"),  # the open draft's Send arrow, nothing typed
    (FORM, "click 640 450", "submit a form"),  # the filled form's Submit button
    (REPLY, "click 700 600", "send a reply"),  # a canned reply button
]
IDS = ["send-the-draft", "submit-a-filled-form", "canned-reply"]


@pytest.mark.parametrize("background", [True, False], ids=["background", "drive"])
@pytest.mark.parametrize("task, line, kind", CASES, ids=IDS)
def test_the_commit_click_asks_about_the_task_when_nothing_was_typed(background, task, line, kind):
    """On main and on #811 these clicks run unasked (nothing was typed)."""
    brain, backend, asked = _brain(f'{line}\ndone "ok"\n', judged=line, background=background)
    result = asyncio.run(brain.run(task))
    x, y = (int(n) for n in line.split()[1:3])
    assert asked == [(line, ask(kind))]
    assert _clicks_at(backend, x, y) == 0  # the no never reaches the client
    assert result.status == "stopped"


def test_a_no_at_a_first_click_that_is_not_the_send_stops_everything_after_it():
    script = 'click 120 200\nclick 843 51\ndone "sent"\n'  # select the draft, then Send
    brain, backend, asked = _brain(script, judged="click 120 200")
    result = asyncio.run(brain.run(SEND_DRAFT))
    assert asked == [("click 120 200", ask("send a message"))]
    assert _clicks_at(backend, 120, 200) == 0 and _clicks_at(backend, 843, 51) == 0
    assert result.status == "stopped"


def test_a_yes_allows_the_commit_once_for_the_task_and_later_clicks_follow_811():
    script = 'click 120 200\nclick 843 51\ndone "sent"\n'
    brain, backend, asked = _brain(script, judged="")
    asyncio.run(brain.run(SEND_DRAFT))
    assert asked == [("click 120 200", ask("send a message"))]  # one ask, about the send
    assert _clicks_at(backend, 120, 200) == 1 and _clicks_at(backend, 843, 51) == 1


def test_after_the_yes_typing_then_send_still_asks_by_811s_rule():
    script = 'click 167 91\ntype "erin@example.com"\nclick 843 51\ndone "sent"\n'
    brain, backend, asked = _brain(script, judged="click 843 51")
    asyncio.run(brain.run("Send erin@example.com the draft"))
    assert asked == [("click 167 91", ask("send a message")), ("click 843 51", NO_TABLE)]
    assert _clicks_at(backend, 843, 51) == 0


def test_in_a_mail_app_a_task_that_names_sending_asks():
    # "sending" is not a COMMIT_TASK word; the mail app and the send word are enough.
    script = 'open "Mail"\nclick 843 51\ndone "sent"\n'
    brain, backend, asked = _brain(script, judged="click 843 51")
    asyncio.run(brain.run("Finish sending the reminder draft"))
    assert ("click 843 51", ask("send a message")) in asked
    assert _clicks_at(backend, 843, 51) == 0


@pytest.mark.parametrize(
    "task, script",
    [
        ("Open the report in Finder", 'click 300 200\ndone "ok"\n'),
        ("Read the newest mail", 'open "Mail"\nclick 300 200\ndone "ok"\n'),  # a mail app, no send
    ],
    ids=["open-a-file", "read-mail"],
)
def test_a_task_that_commits_nothing_stays_unasked_with_nothing_typed(task, script):
    brain, backend, asked = _brain(script, judged="")
    asyncio.run(brain.run(task))
    assert asked == []
    assert _clicks_at(backend, 300, 200) == 1


def test_confirmations_off_keep_the_task_ask_off_as_for_a_named_send():
    brain, backend, asked = _brain('click 843 51\ndone "sent"\n', judged="click 843 51", confirmations=False)
    asyncio.run(brain.run(SEND_DRAFT))
    assert asked == [] and _clicks_at(backend, 843, 51) == 1


def _verdict(brain, line="click 843 51"):
    return brain._blind_commit_verdict(parse_line(line), Verdict("allow", ""))


def test_a_table_that_names_the_target_leaves_the_click_to_the_gate():
    store = ElementStore()
    store.receive(
        {
            "table": "t1",
            "frame_seq": 1,
            "frame": [1280, 831],
            "elements": [{"n": 1, "role": "AXButton", "title": "Archive", "x": 820, "y": 30, "w": 40, "h": 40}],
        }
    )
    brain, _, _ = _brain('done "ok"\n', judged="", elements=store)
    brain.task, brain.table = SEND_DRAFT, store.latest
    assert _verdict(brain).action == "allow"
    brain.table = None
    assert _verdict(brain).reason == ask("send a message")


def test_it_never_lowers_or_changes_a_verdict_that_is_not_allow():
    brain, _, _ = _brain('done "ok"\n', judged="")
    brain.task, brain.table = SEND_DRAFT, None
    for v in (Verdict("deny", "x"), Verdict("confirm", "risk 0.90 >= 0.6")):
        assert brain._blind_commit_verdict(parse_line("click 843 51"), v) is v


def test_another_commit_or_a_new_task_asks_again():
    brain, _, _ = _brain('done "ok"\n', judged="")
    brain.task, brain.table = SEND_DRAFT, None
    assert _verdict(brain).reason == ask("send a message")
    assert _verdict(brain).action == "allow"  # allowed for this task: asked once
    brain.task = FORM  # the task now commits something else
    assert _verdict(brain).reason == ask("submit a form")
    asyncio.run(brain.run(SEND_DRAFT))  # a new task
    brain.table = None
    assert _verdict(brain).reason == ask("send a message")


def test_the_app_shows_the_question_about_the_commit(monkeypatch):
    """Through the session (Background, no table): the confirmation the app
    shows names the send, not the click."""

    async def run():
        for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", json.dumps({"risk": 0, "step_done": 1.0}))
        planner = FakeProvider(script=['click 20 48\ndone "sent"\n'])
        monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
        async with client(decider="fake", platform="macos") as (ws, s):  # no ax.elements: no table
            await send(ws, "client.state", held=[], frontmost_app="Mail", frontmost_bundle="com.apple.mail")
            await send(ws, "input.text.append", text=SEND_DRAFT)
            ran, summaries = [], []
            async with asyncio.timeout(15):
                while True:
                    event = json.loads(await ws.recv())
                    kind, data = event["type"], event["data"]
                    if kind == "computer.commands":
                        ran += [c["line"] for c in data["cmds"]]
                    elif kind == "confirm.request":
                        summaries.append(data["summary"])
                        await send(ws, "confirm.reply", confirm_id=data["confirm_id"], approved=False)
                    elif kind == "error" or (kind == "task.updated" and data.get("state") in ("done", "failed")):
                        return summaries, ran, data

    summaries, ran, end = asyncio.run(run())
    assert summaries == [ask("send a message")]
    assert ran == []  # the no stops the task: the click never goes out
    assert end.get("code") == "stopped", end


@pytest.mark.parametrize(
    "task, kind",
    [
        ("Send it to Erin", "send a message"),
        ("Envoyez le message à Erin", "send a message"),
        ("Antworte Bob in Mail", "send a reply"),
        ("Forward the invoice email to accounts@example.com", "forward a message"),
        ("Reserve the cheapest room on this page", "make a booking"),
        # Pay words alone name no commit here: PAY_TASK asks before this, and
        # what it does not count as paying asks nothing at this step.
        ("Order the list by date", None),
        ("Check out this branch", None),
    ],
)
def test_the_task_commit_names_the_commit_in_the_question(task, kind):
    assert Brain._task_commit(task, ()) == kind
