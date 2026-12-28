"""Sends, repeated batches and drawings in the planner loop (public #95).

Live, in Drive mode: a WhatsApp task typed and sent the same message in three
turns after the model said done; a drawing task drew the same circle three
times; a skip-ad task only drew a box and said "Skipped the ad."."""

import asyncio

import brain_host
import pytest

from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig
from freefall.brain.loop import is_search_field
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate, Verdict
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame

DISPLAY = DisplayGeometry(0, 0.0, 0.0, 1280.0, 831.0, 2.0)


@pytest.fixture(autouse=True)
def _mac_brain(monkeypatch):
    """Cmd+Return sends on a Mac and not on Windows: these run as a Mac brain
    with a macOS gate on every runner (#283)."""
    brain_host.as_brain_host(monkeypatch, "macos")


WHATSAPP = "Open WhatsApp, look for Sam, and send him a message that this has been sent from Freefall."
UNNAMED_FIELD = {"role": "AXTextField", "title": ""}


def _brain(script, answers=(), confirmations=False, step_done=0.1, **cfg):
    """A live brain whose gate asks through a recorded callback. Confirmations
    off by default, as many users run: the gate's usual asks become allows, so
    only the resend check asks."""
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DISPLAY))
    backend = DryRunBackend()
    ks = KillSwitch()
    decider = FakeDecider({"risk": 0, "step_done": step_done})
    asked: list[tuple[str, str]] = []
    replies = iter(answers)

    async def confirm(cmd, verdict: Verdict) -> bool:
        asked.append((cmd.as_written, verdict.reason))
        return next(replies, False)

    brain = Brain(
        provider=FakeProvider(script=script, chunk=5),
        decider=decider,
        ring=ring,
        executor=Executor(backend, clock, ks),
        gate=SafetyGate(
            decider,
            live=True,
            confirm=confirm,
            confirmations=confirmations,
            mode="mutating",
            platform=cfg.get("platform", "macos"),
        ),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(**{"max_turns": 3, "dry_run": False, "app_response_timeout_s": 0.01, **cfg}),
        printer=lambda msg: None,
    )
    # Keyboard focus as the client reports it in a live session: the field
    # the brain planned, else an unnamed text field. With focus unknown,
    # Return asks whatever the confirmations setting (a terminal may have
    # focus); tests that mean unknown focus set _focused to [] themselves.
    planned = brain._focused
    brain._focused = lambda: planned() or [UNNAMED_FIELD]
    return brain, backend, asked, ks


def _returns(backend):
    return sum(e.kind == "key_down" and e.key == "return" for e in backend.posted)


def _whatsapp_turn(n: int) -> str:
    # As in the live run: each turn clicks a slightly different row, so the
    # batches differ and the repeat guard alone does not catch them.
    text = ["This has been sent from Freefall.", "this has been sent from Freefall", "this has been sent"][n]
    return f'click 281 {182 + 60 * n}\ntype "{text}"\npress return\ndone "Message sent to Sam"\n'


def test_whatsapp_replay_only_the_first_send_goes_out_without_a_yes():
    """Three turns each ask to send. The first goes out; the second asks and
    the user says yes; the third asks again and the user says no."""
    brain, backend, asked, _ = _brain([_whatsapp_turn(n) for n in range(3)], answers=[True, False])
    result = asyncio.run(brain.run(WHATSAPP))
    assert _returns(backend) == 2  # the first send, and the second after a yes
    assert [line for line, _ in asked] == ["press return", "press return"]
    assert all("sends again" in why and "turn 1" in why for _, why in asked)
    assert result.status == "stopped"


def test_whatsapp_replay_a_no_stops_the_run_with_a_clear_reason():
    brain, backend, asked, ks = _brain([_whatsapp_turn(n) for n in range(3)])
    result = asyncio.run(brain.run(WHATSAPP))
    assert _returns(backend) == 1 and len(asked) == 1
    assert result.status == "stopped" and "not sent again" in (ks.reason or "")


@pytest.mark.parametrize("confirmations", [False, True])
def test_the_same_send_in_one_turn_asks_again(confirmations):
    """Within one task an identical send to the same place asks again, even
    in the same turn and even after the first was approved."""
    script = 'type "hello"\npress return\ntype "hello"\npress return\ndone "sent"\n'
    brain, backend, asked, _ = _brain([script], answers=[True, True, True], confirmations=confirmations, max_turns=1)
    asyncio.run(brain.run("send hello to Sam"))
    resend = [why for _, why in asked if "sends again" in why]
    assert len(resend) == 1 and "same message" in resend[0]
    assert _returns(backend) == 2


def test_a_contact_search_and_the_message_are_two_sends_in_one_turn():
    script = 'type "Sam"\npress return\ntype "hello"\npress return\ndone "sent"\n'
    brain, backend, asked, _ = _brain([script], step_done=0.9, max_turns=1, early_done_threshold=None)
    asyncio.run(brain.run("send hello to Sam on WhatsApp"))
    assert asked == [] and _returns(backend) == 2


@pytest.mark.parametrize(
    "first, second",
    [
        ('type "hi"\npress cmd+return\n', 'type "hey"\npress cmd+return\n'),
        ('type "hi\\n"\n', 'type "hey\\n"\n'),
    ],
)
def test_cmd_return_and_typed_line_breaks_are_sends(first, second):
    brain, _, asked, _ = _brain([first, second], max_turns=2)
    asyncio.run(brain.run("reply to the email from Alex"))
    assert len(asked) == 1 and "sends again" in asked[0][1]


def test_return_with_nothing_typed_outside_a_chat_task_never_asks_again():
    """Return after typing is a send in any app (a browser chat has the
    browser's name); a bare Return outside a chat task (open the selected
    file) is not."""
    brain, backend, asked, _ = _brain(["click 10 10\npress return\n", "click 10 30\npress return\n"], max_turns=2)
    asyncio.run(brain.run("open the report file, then the notes file"))
    assert asked == [] and _returns(backend) == 2


def test_a_send_button_click_is_a_send():
    """A click on an element named Send counts, through the element table."""
    brain, _, asked, _ = _brain(['type "a"\nclick 100 100\n', 'type "b"\nclick 100 100\n'], max_turns=2)
    send = {"role": "AXButton", "title": "Send", "x": 90, "y": 90, "w": 20, "h": 20}
    brain._hit = lambda x, y: send if (x, y) == (100, 100) else None
    brain.notes_app = lambda: "WhatsApp"  # the chat app, not the task, says this is a chat
    asyncio.run(brain.run("tell Sam it works"))
    assert len(asked) == 1 and "sends again" in asked[0][1]


def test_a_click_whose_smallest_element_is_a_hidden_send_is_a_send():
    """The click lands on a visible row, but the smallest element at the point
    is a "Send" button out of view (`offscreen`), which main listed as a row:
    the second such click asks before it sends again."""
    from freefall.elements import parse_table

    row = dict(n=1, role="AXRow", title="Sam", x=0, y=0, w=400, h=200)
    send = dict(role="AXButton", title="Send", x=90, y=90, w=20, h=20)

    class Store:
        def for_frame(self, w, h):
            return parse_table(dict(table="t1", frame_seq=1, frame=[w, h], elements=[row], offscreen=[send]))

        async def wait_for(self, seq, w, h, timeout=None):
            return self.for_frame(w, h)

    brain, _, asked, _ = _brain(['type "a"\nclick 100 100\n', 'type "b"\nclick 100 100\n'], max_turns=2)
    brain.elements = Store()
    brain.notes_app = lambda: "WhatsApp"
    asyncio.run(brain.run("tell Sam it works"))
    assert len(asked) == 1 and "sends again" in asked[0][1], asked


def test_return_in_a_search_field_is_not_a_send():
    brain, _, asked, _ = _brain(['type "a"\npress return\n', 'type "b"\npress return\n'], max_turns=2)
    brain._focused = lambda: [{"role": "AXSearchField", "title": "Search"}]
    asyncio.run(brain.run("send Sam a message"))
    assert asked == []


def test_a_box_alone_does_not_do_an_action_task():
    """Live: `box ... "Skip ad"` then done "Skipped the ad.", accepted."""
    brain, _, _, _ = _brain(['box 853 530 77 21 "Skip ad"\ndone "Skipped the ad."\n'], step_done=0.9)
    result = asyncio.run(brain.run("Hey, can you skip the ad, please?"))
    # Refused each turn, then the third copy of the box is skipped: stuck.
    assert result.status == "stuck" and result.turns == 3
    feedback = brain.provider.calls[1]["messages"][1].content
    assert "you only drew on the screen" in feedback


def test_a_drawing_is_the_answer_to_a_show_task():
    brain, _, _, _ = _brain(['circle 636 515 37\ndone "The Gmail icon is circled."\n'], step_done=0.9)
    result = asyncio.run(brain.run("Can you show me where the Gmail icon is? Circle it."))
    assert result.status == "done"


def test_the_same_drawing_three_turns_running_is_stuck():
    """Live: circle, say and done, three turns in a row. A drawing changes the
    screen by itself, so that change does not excuse the repeat."""
    script = 'circle 640 332 106 "Engine"\nsay "Here is the engine."\ndone "Drew the engine."\n'
    brain, _, _, _ = _brain(script, max_turns=6)
    ring, push = brain.ring, brain.ring.push
    run = brain.executor.execute

    async def execute(cmd, frame):
        res = await run(cmd, frame)
        push(Frame(b"\xff\xd8ink" + bytes([ring.seq]), 1280, 831, ring.newest().t, display=DISPLAY))
        return res

    brain.executor.execute = execute
    result = asyncio.run(brain.run("draw a simple engine with circles"))
    assert result.status == "stuck" and result.turns == 3
    assert "circle 640 332 106" in result.error


# Variants found in review: each sent again without
# asking.

SEARCH = {"role": "AXTextField", "title": "Search or start new chat", "x": 0, "y": 0, "w": 300, "h": 40}


def test_return_after_a_search_field_return_is_a_send():
    """Click search, type the name, Return, type the message, Return: the
    first Return finds the chat and moves focus to it, so the second one
    sends. A second turn doing the same asks."""
    turn = 'click 100 20\ntype "Sam"\npress return\ntype "{msg}"\npress return\ndone "sent"\n'
    script = [turn.format(msg="hello"), turn.format(msg="hello again")]
    brain, backend, asked, _ = _brain(script, max_turns=2)
    brain._hit = lambda x, y: SEARCH if y < 40 else None
    asyncio.run(brain.run("send Sam a message saying hello"))
    assert [line for line, _ in asked] == ["press return"]
    assert "sends again" in asked[0][1]
    assert _returns(backend) == 3  # the search Returns and the first send, not the second send


def test_a_pixel_click_on_send_without_an_element_table_is_a_send():
    """Drive without a target app has no element table: a click right after
    typing in a chat may be the Send button."""
    turn = 'click 600 780\ntype "{msg}"\nclick 1240 780\ndone "sent"\n'
    script = [turn.format(msg="it works"), turn.format(msg="it works!")]
    brain, backend, asked, _ = _brain(script, max_turns=2)
    brain.notes_app = lambda: "WhatsApp"
    assert brain.table is None
    asyncio.run(brain.run("tell Sam it works"))
    assert [line for line, _ in asked] == ["click 1240 780"]
    assert "sends again" in asked[0][1]


@pytest.mark.parametrize(
    "task",
    [
        "text Sam that it works",
        "let Sam know it works",
        "ask Sam if it works",
        "ping Sam about it",
        "envoyer à Sam que ça marche",
        "dis à Sam que ça marche",
        "enviar a Sam que funciona",
    ],
)
def test_return_after_typing_is_a_send_in_a_chat_task_in_any_app(task):
    """WhatsApp Web, Gmail or Slack in a browser: the app name says nothing,
    but the task is about a message. Return after typing sends."""
    brain, _, asked, _ = _brain(['type "it works"\npress return\n', 'type "it works!"\npress return\n'], max_turns=2)
    brain.frontmost_app = lambda: "Google Chrome"
    asyncio.run(brain.run(task))
    assert len(asked) == 1 and "sends again" in asked[0][1]


def test_a_send_button_is_a_send_in_any_app():
    brain, _, asked, _ = _brain(['type "a"\nclick 100 100\n', 'type "b"\nclick 100 100\n'], max_turns=2)
    send = {"role": "AXButton", "title": "Send", "x": 90, "y": 90, "w": 20, "h": 20}
    brain._hit = lambda x, y: send if (x, y) == (100, 100) else None
    brain.frontmost_app = lambda: "Google Chrome"
    asyncio.run(brain.run("let Sam know it works"))
    assert len(asked) == 1 and "sends again" in asked[0][1]


def test_hold_return_is_a_send():
    script = ['type "hi"\nhold return\nrelease return\n', 'type "hey"\nhold return\nrelease return\n']
    brain, _, asked, _ = _brain(script, max_turns=2)
    asyncio.run(brain.run("reply to Sam"))
    assert [line for line, _ in asked] == ["hold return"]


def test_the_same_send_with_other_case_and_spacing_asks_in_one_turn():
    script = 'type "Hello  Sam"\npress return\ntype "hello sam"\npress return\ndone "sent"\n'
    brain, backend, asked, _ = _brain([script], max_turns=1)
    asyncio.run(brain.run("send hello to Sam"))
    assert len(asked) == 1 and "same message" in asked[0][1]
    assert _returns(backend) == 1


def test_a_routine_handoff_keeps_the_sends():
    """A routine that hands off to the planner: the new brain still knows
    the routine sent, so the planner's send asks."""
    first, backend, _, _ = _brain(['type "hi"\npress return\n'], max_turns=1)
    asyncio.run(first.run("send hi to Sam"))
    brain, _, asked, _ = _brain(['type "hi there"\npress return\n'], max_turns=1)
    brain.carry_sends(first)
    asyncio.run(brain.run("send hi to Sam"))
    assert len(asked) == 1 and "sends again" in asked[0][1]


@pytest.mark.parametrize("task", ["how do I skip the ad", "find the skip button and press it", "tell it to skip"])
def test_how_find_and_tell_do_not_excuse_a_drawing_alone(task):
    brain, _, _, _ = _brain(['box 853 530 77 21 "Skip ad"\ndone "Skipped the ad."\n'], step_done=0.9)
    result = asyncio.run(brain.run(task))
    assert result.status != "done"


def test_a_drawing_with_an_answer_answers_a_question():
    script = 'box 853 530 77 21 "Settings"\nanswer "Settings is the gear at the top right."\ndone "Answered."\n'
    brain, _, _, _ = _brain([script], step_done=0.9)
    result = asyncio.run(brain.run("what does the gear icon open?"))
    assert result.status == "done"


# Found in review.


@pytest.mark.parametrize(
    "app, task, field",
    [
        ("Numbers", "put 42 in B2 and 43 in B3", {"role": "AXTextField", "title": "B2"}),
        ("Visual Studio Code", "add two lines to main.py", {"role": "AXTextArea", "title": "Editor"}),
        ("Google Chrome", "fill in the form: name Sam, city Paris", {"role": "AXTextField", "title": "City"}),
    ],
)
def test_return_after_typing_outside_a_chat_never_asks(app, task, field):
    """Return in Numbers, an editor or a form moves on and sends nothing:
    with confirmations off it never asks, and nothing stops."""
    script = ['type "42"\npress return\n', 'type "43"\npress return\n', 'type "44"\npress return\n']
    brain, backend, asked, ks = _brain(script, max_turns=3)
    brain.frontmost_app = lambda: app
    brain._focused = lambda: [field]
    result = asyncio.run(brain.run(task))
    assert asked == [] and _returns(backend) == 3
    assert result.status != "stopped" and ks.reason is None


@pytest.mark.parametrize("field", [None, {"role": "AXTextArea", "title": "Terminal"}])
def test_return_in_a_terminal_asks_with_confirmations_off(field):
    """Return in a terminal, or with nothing naming the focus, runs a line
    the gate never saw whole: it asks whatever the confirmations setting.
    Not a send, so a yes each time runs all three and nothing stops."""
    script = ['type "ls"\npress return\n', 'type "pwd"\npress return\n', 'type "id"\npress return\n']
    brain, backend, asked, ks = _brain(script, answers=[True, True, True], max_turns=3)
    brain.frontmost_app = lambda: "Terminal"
    brain._focused = lambda: [field] if field else []
    asyncio.run(brain.run("run ls and then pwd"))
    assert [line for line, _ in asked] == ["press return"] * 3, asked
    assert not any("sends again" in why for _, why in asked), asked
    assert _returns(backend) == 3 and ks.reason is None


@pytest.mark.parametrize("name", ["Add a comment...", "Reply", "Write a message...", "Compose"])
def test_return_in_a_message_field_is_a_send_in_any_app(name):
    """Outside a chat task, a field named for a message still sends on Return."""
    brain, _, asked, _ = _brain(['type "great"\npress return\n', 'type "great!"\npress return\n'], max_turns=2)
    brain.frontmost_app = lambda: "Google Chrome"
    brain._focused = lambda: [{"role": "AXTextArea", "placeholder": name}]
    asyncio.run(brain.run("add great work under the video"))
    assert [line for line, _ in asked] == ["press return"] and "sends again" in asked[0][1]


@pytest.mark.parametrize(
    "task, script",
    [
        ("Hey, can you skip the ad, please?", 'say "Skipping the ad."\nbox 853 530 77 21 "Skip ad"\ndone "Skipped."\n'),
        ("mark all as read", 'box 10 10 80 20 "Mark all as read"\ndone "Marked all as read."\n'),
        ("show hidden files", 'box 10 10 80 20 "Hidden files"\ndone "Hidden files are shown."\n'),
    ],
)
def test_a_drawing_with_words_does_not_do_an_action(task, script):
    brain, _, _, _ = _brain([script], step_done=0.9)
    result = asyncio.run(brain.run(task))
    assert result.status != "done"


def test_show_me_is_done_by_a_drawing():
    brain, _, _, _ = _brain(['box 10 10 80 20 "Settings"\ndone "Boxed Settings."\n'], step_done=0.9)
    assert asyncio.run(brain.run("show me the settings button")).status == "done"


@pytest.mark.parametrize(
    "task",
    ["Answer Sara on LinkedIn", "respond to Sara", "write back to Sara", "message Sara that it works"],
)
def test_answer_and_its_kin_are_send_tasks(task):
    """Live: "Answer Sara on LinkedIn" in Chrome clicked Send three times
    with no ask (no element table: each click is unknown)."""
    turn = 'click 600 780\ntype "{msg}"\nclick 1240 780\ndone "sent"\n'
    script = [turn.format(msg=m) for m in ("Thanks Sara", "Thanks Sara!", "Thanks, Sara")]
    brain, _, asked, _ = _brain(script, answers=[True, True], max_turns=3)
    brain.frontmost_app = lambda: "Google Chrome"
    asyncio.run(brain.run(task))
    assert [line for line, _ in asked] == ["click 1240 780", "click 1240 780"]


def test_an_unnamed_icon_after_typing_in_a_chat_is_a_send():
    turn = 'type "{msg}"\nclick 100 100\n'
    brain, _, asked, _ = _brain([turn.format(msg="a"), turn.format(msg="b")], max_turns=2)
    brain._hit = lambda x, y: {"role": "AXButton", "x": 90, "y": 90, "w": 20, "h": 20}
    brain.frontmost_app = lambda: "Google Chrome"
    asyncio.run(brain.run("answer Sara on LinkedIn"))
    assert [line for line, _ in asked] == ["click 100 100"]


def test_a_composer_named_for_its_channel_is_not_a_search_field():
    """Live: Slack's "Message #job-search" sent three times with no ask."""
    composer = {"role": "AXTextArea", "title": "Message #job-search"}
    assert not is_search_field(composer)
    assert not is_search_field({"role": "AXTextArea", "placeholder": "Reply to the filter thread"})
    assert is_search_field({"role": "AXTextField", "placeholder": "Search messages"})
    script = [f'type "{m}"\npress return\n' for m in ("hi", "hi!", "hi there")]
    brain, backend, asked, _ = _brain(script, answers=[True, True], max_turns=3)
    brain.frontmost_app = lambda: "Slack"
    brain._focused = lambda: [composer]
    asyncio.run(brain.run("say hi in job-search"))
    assert [line for line, _ in asked] == ["press return", "press return"]
    assert _returns(backend) == 3


def test_return_enter_a_typed_line_break_and_cmd_return_are_one_send():
    """In one turn, the same text sent with press return, press enter, a
    typed line break and cmd+return is the same send each time."""
    script = 'type "hello"\npress return\ntype "hello\\n"\ntype "hello"\npress enter\ntype "hello"\npress cmd+return\n'
    brain, _, asked, _ = _brain([script], answers=[True, True, True], max_turns=1)
    brain.frontmost_app = lambda: "WhatsApp"
    asyncio.run(brain.run("send hello to Sam"))
    assert [line for line, _ in asked] == ['type "hello\\n"', "press enter", "press cmd+return"]
    assert all("same message" in why for _, why in asked)


# Lead review of b6cba4271: a correct drawing then done was refused for show
# tasks worded in French, Spanish or German, or with find, which, box, mark,
# point at or outline.

BOX_DONE = 'box 10 10 80 20 "Gmail"\ndone "Boxed it."\n'


@pytest.mark.parametrize(
    "task",
    [
        "où est l'icône Gmail ?",
        "¿dónde está el botón de exportar?",
        "wo ist das Gmail-Symbol?",
        "help me find the export button",
        "which icon is Gmail?",
        "box the settings button",
        "please box it",
        "point at the export button",
        "outline the chart",
        "mark the Save button",
        "montre-moi le bouton Exporter",
        "muéstrame el botón de exportar",
        "zeig mir den Export-Knopf",
        "trouve le bouton Exporter",
        "encuentra el botón de exportar",
        "finde den Export-Knopf",
        "quelle icône est Gmail ?",
        "¿cuál es el icono de Gmail?",
        "welches Symbol ist Gmail?",
    ],
)
def test_a_drawing_then_done_does_a_show_task(task):
    brain, _, _, _ = _brain([BOX_DONE], step_done=0.9)
    result = asyncio.run(brain.run(task))
    assert result.status == "done" and result.turns == 1


@pytest.mark.parametrize(
    "task",
    [
        "trouve le bouton Passer et clique dessus",
        "encuentra el botón y pulsa en él",
        "finde den Knopf und klicke ihn",
        "which button skips the ad? press it",
        "marca todo como leído",
        "mark it as done",
        "check the box next to Remember me",
    ],
)
def test_find_or_mark_with_an_action_is_not_done_by_a_drawing(task):
    brain, _, _, _ = _brain([BOX_DONE], step_done=0.9)
    result = asyncio.run(brain.run(task))
    assert result.status != "done"


def test_the_refusal_says_to_answer_when_the_task_only_asked_to_show():
    brain, _, _, _ = _brain([BOX_DONE, 'answer "The export button is boxed."\ndone "Showed it."\n'], step_done=0.9)
    result = asyncio.run(brain.run("the export button, please"))
    feedback = brain.provider.calls[1]["messages"][1].content
    assert "If the task only asked to show it, say so with answer and done" in feedback
    assert "do it with click, type or press" in feedback
    # The model said so with answer and done: the drawing is the reply.
    assert result.status == "done" and result.turns == 2


def test_say_after_the_refusal_does_not_turn_a_drawing_into_an_action():
    """Only answer, after a refusal, says the task asked to be shown: saying
    "Skipping the ad." still skips nothing."""
    script = [BOX_DONE, 'say "Skipping the ad."\ndone "Skipped."\n']
    brain, _, _, _ = _brain(script, step_done=0.9, max_turns=2)
    result = asyncio.run(brain.run("Hey, can you skip the ad, please?"))
    assert result.status != "done"


# Space or Return on a focused Send button presses it like a click does. With
# a click it was a send in any app; pressed from the keyboard it went out a
# second time unasked with confirmations off.
@pytest.mark.parametrize("line", ["press space", "press return", "hold space", 'type " "', "press shift+space"])
@pytest.mark.parametrize("name", ["Send", "Submit", "Post", "Reply"])
def test_space_or_return_on_a_focused_send_button_is_a_send(line, name):
    extra = "\nrelease space" if line == "hold space" else ""
    brain, _, asked, _ = _brain([f"{line}{extra}\n", f"{line}{extra}\n"], max_turns=2)
    brain.frontmost_app = lambda: "Google Chrome"
    brain._focused = lambda: [{"role": "AXButton", "title": name}]
    asyncio.run(brain.run("finish the feedback form"))
    assert [a for a, _ in asked] == [line] and "sends again" in asked[0][1], asked


def test_space_in_a_field_named_for_sending_is_not_a_send():
    # Typing a space into a field whose name says Send ("Send a message") types
    # a space: the field is not a button.
    script = ['type "hi there"\n', 'type "and more"\n']
    brain, _, asked, _ = _brain(script, max_turns=2)
    brain.frontmost_app = lambda: "Google Chrome"
    brain._focused = lambda: [{"role": "AXTextField", "placeholder": "Send a message"}]
    asyncio.run(brain.run("finish the feedback form"))
    assert asked == []


def test_an_unacknowledged_send_counts_as_sent():
    """A send the app never acknowledged may have gone out: the next send
    in a later turn asks as a second send."""
    from freefall.act.executor import ExecResult
    from freefall.brain.loop import NO_ACKNOWLEDGEMENT

    brain, backend, asked, _ = _brain([_whatsapp_turn(0), _whatsapp_turn(1)], max_turns=2)
    brain.stops_on_refused_line = False  # go on to the next turn after the unknown line
    execute = brain.executor.execute
    unacknowledged = []

    async def run(cmd, frame):
        if cmd.verb == "press" and not unacknowledged:
            unacknowledged.append(cmd.as_written)
            return ExecResult(cmd, error=NO_ACKNOWLEDGEMENT)
        return await execute(cmd, frame)

    brain.executor.execute = run
    asyncio.run(brain.run(WHATSAPP))
    assert unacknowledged == ["press return"]
    # The text typed before it is still pending, so the next turn's click on
    # a chat row is a send too: each asks as a second send after turn 1.
    assert [line for line, _ in asked][-1] == "press return", asked
    assert asked and all("sends again" in why and "turn 1" in why for _, why in asked), asked
    assert _returns(backend) == 0  # the unacknowledged one was not posted here; the next was refused


# Verdict.force also marks credentials, signatures and payments,
# which ask with confirmations off. Only a resend says "not sent again".
def test_a_refused_payment_is_not_called_a_second_send():
    brain, _, asked, ks = _brain(["click 100 100\n"], max_turns=1)
    pay = {"role": "AXButton", "title": "Pay now", "x": 90, "y": 90, "w": 20, "h": 20}
    brain._hit = lambda x, y: pay if (x, y) == (100, 100) else None
    asyncio.run(brain.run("pay the invoice"))
    assert len(asked) == 1 and asked[0][1].startswith("always asks: payment"), asked
    assert "not sent again" not in (ks.reason or "") and "denied" in (ks.reason or ""), ks.reason
    assert not any("would send again" in f for f in brain.feedback)


def test_a_payment_that_sends_again_keeps_the_payment_reason_first():
    """Send $20 is a send and a payment. The second one asks with both
    reasons, the payment first; a no stops it as a second send."""
    brain, _, asked, ks = _brain(["click 100 100\n", "click 100 100\n"], answers=[True, False], max_turns=2)
    send = {"role": "AXButton", "title": "Send $20", "x": 90, "y": 90, "w": 20, "h": 20}
    brain._hit = lambda x, y: send if (x, y) == (100, 100) else None
    asyncio.run(brain.run("send Sam twenty dollars"))
    assert len(asked) == 2 and asked[0][1].startswith("always asks: payment"), asked
    assert asked[1][1].startswith("always asks: payment") and "sends again" in asked[1][1], asked
    assert "not sent again" in (ks.reason or ""), ks.reason


# The prompt tells the model to open apps with the app search (Start,
# Spotlight) and pages with the address bar. Return there counted as a send in
# a chat task: the first message asked as a second one, and a no stopped the
# task with nothing sent.
OPENERS = [
    ("windows", "press win"),
    ("windows", "press ctrl+l"),
    ("linux", "press win"),
    ("linux", "press alt+d"),
    ("macos", "press cmd+space"),
    ("macos", "press cmd+l"),
    ("macos", "press cmd+t"),
]
APP_SEARCH = {"press win", "press cmd+space"}
MESSAGE = 'click 640 700\ntype "Running late"\npress return\n'
LATE = "message Sam on WhatsApp that I am running late"


# What the client reports has focus while the app search or an address bar
# is open: Spotlight's, Start's and a browser's fields are all named Search.
SEARCH_BOX = {"role": "AXTextField", "label": "Search"}
UNNAMED_BOX = {"role": "AXTextArea"}


def _opener_brain(monkeypatch, platform, script, front="Google Chrome", desktop="GNOME", seen=True):
    """An address bar is only taken for one when the app in front is known
    and is no chat app (WhatsApp Web in a browser); the app search needs no
    app (`front=None`). Either counts only once the brain sees it: with
    `seen`, focus is reported in a search field while a shortcut has it
    open, else in an unnamed chat box. `desktop` is XDG_CURRENT_DESKTOP."""
    brain_host.as_brain_host(monkeypatch, platform)
    if desktop is None:
        monkeypatch.delenv("XDG_CURRENT_DESKTOP", raising=False)
    else:
        monkeypatch.setenv("XDG_CURRENT_DESKTOP", desktop)
    out = _brain(script, max_turns=len(script), platform=platform)
    brain = out[0]
    brain.frontmost_app = lambda: front
    brain._focused = lambda: [SEARCH_BOX] if seen and brain._in_opener else [UNNAMED_BOX]
    return out


@pytest.mark.parametrize("platform, opener", OPENERS)
@pytest.mark.parametrize(
    "rest",
    [
        ['type "whatsapp"\npress return\n'],
        ['type "whatsapp\\n"\n'],
        ['press ctrl+a\ntype "whatsapp"\npress return\n'],
        ['type "whatsapp"\npress down\n', "press return\n"],  # picked a result, looked, then opened it
    ],
)
def test_the_first_message_after_opening_the_app_is_not_a_second_send(monkeypatch, platform, opener, rest):
    script = [f"{opener}\n{rest[0]}", *rest[1:], MESSAGE]
    brain, backend, asked, ks = _opener_brain(monkeypatch, platform, script)
    asyncio.run(brain.run(LATE))
    assert asked == [] and not ks.stopped
    assert "Running late" in [e.text for e in backend.posted if e.kind == "unicode"]


@pytest.mark.parametrize("platform, opener", OPENERS)
def test_the_second_message_after_opening_the_app_still_asks(monkeypatch, platform, opener):
    script = [f'{opener}\ntype "whatsapp"\npress return\n', MESSAGE, 'type "Running late!"\npress return\n']
    brain, _, asked, _ = _opener_brain(monkeypatch, platform, script)
    asyncio.run(brain.run(LATE))
    assert len(asked) == 1 and "already sent in turn 2" in asked[0][1]


def test_a_click_on_a_chat_after_opening_the_app_is_not_a_send(monkeypatch):
    """The app's name typed in Start is no message for the next click to send."""
    script = ['press win\ntype "whatsapp"\npress return\n', "click 200 200\n", MESSAGE]
    brain, _, asked, _ = _opener_brain(monkeypatch, "windows", script)
    asyncio.run(brain.run(LATE))
    assert asked == []


@pytest.mark.parametrize(
    "before",
    [
        "press win\nclick 640 700",  # left Start for the message field
        "press win\npress escape",
        "press win\npress win",  # closed it again
        "press win\npress tab",
        'press ctrl+l\ntype "x\\t"',
    ],
)
def test_return_after_leaving_the_app_search_is_a_send(monkeypatch, before):
    turn = f'{before}\ntype "Running late"\npress return\n'
    brain, _, asked, _ = _opener_brain(monkeypatch, "windows", [turn, turn.replace("late", "later")])
    asyncio.run(brain.run(LATE))
    assert len(asked) == 1 and "sends again" in asked[0][1]


@pytest.mark.parametrize(
    "app, field, keys",
    [
        ("Slack", [], "press cmd+l"),  # no address bar in a chat app
        ("Google Chrome", [{"role": "AXTextArea", "label": "Message Sam"}], "press cmd+l"),
        ("Google Chrome", [], "press cmd+l\npress cmd+n"),
    ],
)
def test_return_that_may_be_in_a_chat_is_still_a_send(app, field, keys):
    script = [f'{keys}\ntype "{t}"\npress return\n' for t in ("hi", "hey")]
    brain, _, asked, _ = _brain(script, answers=[True, True], max_turns=2)
    brain.frontmost_app = lambda: app
    brain._focused = lambda: field
    asyncio.run(brain.run("message Sam"))
    resend = [why for _, why in asked if "sends again" in why]
    assert len(resend) == 1, asked
    # With nothing naming the focus every Return asks first (a terminal may
    # have focus); the second one also names the earlier send.
    assert len(asked) == (1 if field else 2) and "sends again" in asked[-1][1], asked


def test_a_takeover_forgets_the_app_search():
    """The user may have clicked into a chat before the next turn."""
    brain, _, asked, _ = _brain(["press cmd+space\n", 'type "hi"\npress return\n', 'type "hey"\npress return\n'])
    run_turn = brain._turn

    async def turn(n):
        out = await run_turn(n)
        if n == 1:
            brain.interrupt("user input")
        return out

    brain._turn = turn
    asyncio.run(brain.run("message Sam"))
    assert len(asked) == 1 and "already sent in turn 2" in asked[0][1]


@pytest.mark.parametrize("platform, opener", [o for o in OPENERS if o[1] in APP_SEARCH])
def test_the_app_search_needs_no_known_app(monkeypatch, platform, opener):
    script = [f'{opener}\ntype "whatsapp"\npress return\n', MESSAGE]
    brain, _, asked, ks = _opener_brain(monkeypatch, platform, script, front=None)
    asyncio.run(brain.run(LATE))
    assert asked == [] and not ks.stopped


@pytest.mark.parametrize("platform, opener", OPENERS)
def test_return_in_the_chat_box_after_the_app_search_is_a_send(monkeypatch, platform, opener):
    """The app search opened WhatsApp in an earlier turn; focus is now in the
    chat's own box (no click needed). Its Return is a send, and the next
    message asks, naming that turn."""
    script = [
        f'{opener}\ntype "whatsapp"\npress return\n',
        'type "Running late"\npress return\n',
        'type "Really late"\npress return\n',
    ]
    brain, _, asked, _ = _opener_brain(monkeypatch, platform, script)
    asyncio.run(brain.run(LATE))
    assert len(asked) == 1 and "already sent in turn 2" in asked[0][1], asked


@pytest.mark.parametrize("platform, opener", OPENERS)
def test_return_in_a_message_box_counts_even_while_the_app_search_seems_open(monkeypatch, platform, opener):
    """The shortcut did not open the app search (or focus came back to the
    chat): the focused field is named for a message, so its Return counts."""
    turn = f'{opener}\ntype "Running late"\npress return\n'
    brain, _, asked, _ = _opener_brain(monkeypatch, platform, [turn, turn.replace("late", "later")])
    brain._focused = lambda: [{"role": "AXTextArea", "label": "Type a message"}]
    asyncio.run(brain.run(LATE))
    assert len(asked) == 1 and "sends again" in asked[0][1], asked


# Fails closed: when the brain cannot tell an address bar or the app search
# is open, Return counts as a send, as before the fix.


@pytest.mark.parametrize("platform, opener", [o for o in OPENERS if o[1] not in APP_SEARCH])
@pytest.mark.parametrize("front", [None, "", "WhatsApp"])
def test_an_address_bar_in_an_unknown_or_chat_app_is_a_send(monkeypatch, platform, opener, front):
    turn = f'{opener}\ntype "Running late"\npress return\n'
    brain, _, asked, _ = _opener_brain(monkeypatch, platform, [turn, turn.replace("late", "later")], front=front)
    asyncio.run(brain.run(LATE))
    assert len(asked) == 1 and "sends again" in asked[0][1], asked


@pytest.mark.parametrize("platform, opener", OPENERS)
def test_a_check_that_fails_counts_the_send(monkeypatch, platform, opener):
    turn = f'{opener}\ntype "Running late"\npress return\n'
    brain, _, asked, _ = _opener_brain(monkeypatch, platform, [turn, turn.replace("late", "later")])

    def broken(cmd):
        raise RuntimeError("cannot read the app")

    brain._opener_check = broken
    asyncio.run(brain.run(LATE))
    assert len(asked) == 1 and "sends again" in asked[0][1], asked


@pytest.mark.parametrize("platform, opener", OPENERS)
def test_an_unknown_platform_counts_the_send(monkeypatch, platform, opener):
    import freefall.brain.loop as loop

    turn = f'{opener}\ntype "Running late"\npress return\n'
    brain, _, asked, _ = _opener_brain(monkeypatch, platform, [turn, turn.replace("late", "later")])
    monkeypatch.setattr(loop, "resolve_platform", lambda p: "plan9")
    asyncio.run(brain.run(LATE))
    assert len(asked) == 1 and "sends again" in asked[0][1], asked


def test_a_line_that_fails_in_the_app_search_ends_it(monkeypatch):
    """A failed line may have moved focus: the next Return counts."""
    from freefall.act.executor import ExecResult

    script = [
        'press win\ntype "x"\nmove 640 400\n',  # the move fails, the turn ends
        'type "Running late"\npress return\n',
        'type "Running later"\npress return\n',
    ]
    brain, _, asked, _ = _opener_brain(monkeypatch, "windows", script)
    execute = brain.executor.execute

    async def failing(cmd, frame):
        if cmd.verb == "move":
            res = ExecResult(cmd)
            res.error = "posting failed"
            return res
        return await execute(cmd, frame)

    brain.executor.execute = failing
    asyncio.run(brain.run(LATE))
    assert len(asked) == 1 and "already sent in turn 2" in asked[0][1], asked


# The key alone does not open anything: Super on i3, sway or niri, or
# cmd+space bound to something other than Spotlight, leaves focus in the chat
# box (or in Drive, where nothing is named). Return there is a send, as before
# the fix, so a message already sent asks again.

SENT_FIRST = 'click 640 700\ntype "Running late"\npress return\n'


@pytest.mark.parametrize("platform, opener", OPENERS)
@pytest.mark.parametrize("front", [None, "Google Chrome", "WhatsApp"])
def test_a_shortcut_that_opened_nothing_still_asks_before_sending_again(monkeypatch, platform, opener, front):
    script = [SENT_FIRST, f'{opener}\ntype "Running late"\npress return\n']
    brain, _, asked, ks = _opener_brain(monkeypatch, platform, script, front=front, seen=False)
    asyncio.run(brain.run(LATE))
    assert len(asked) == 1 and "already sent in turn 1" in asked[0][1], asked


@pytest.mark.parametrize("desktop", ["i3", "sway", "niri", "Hyprland", "XFCE", "", None, "GNOME", "KDE"])
def test_super_on_linux_with_focus_in_an_unnamed_field_still_asks(monkeypatch, desktop):
    script = [SENT_FIRST, 'press win\ntype "Running late"\npress return\n']
    brain, _, asked, ks = _opener_brain(monkeypatch, "linux", script, front=None, desktop=desktop, seen=False)
    asyncio.run(brain.run(LATE))
    assert len(asked) == 1 and "already sent in turn 1" in asked[0][1], asked


@pytest.mark.parametrize("opener", ["press win", "press cmd+space", "press alt+f2"])
@pytest.mark.parametrize("desktop", ["i3", "sway", "niri", "", None])
def test_super_opens_no_launcher_outside_gnome_and_kde(monkeypatch, opener, desktop):
    """Fails closed: even a search field in focus is not taken for the app
    search on another desktop, so a click typed after it can still send."""
    script = [SENT_FIRST, f'{opener}\ntype "Running late"\npress return\n']
    brain, _, asked, _ = _opener_brain(monkeypatch, "linux", script, front=None, desktop=desktop)
    brain._focused = lambda: [UNNAMED_BOX]  # the key opened nothing there
    asyncio.run(brain.run(LATE))
    assert len(asked) == 1 and "already sent in turn 1" in asked[0][1], asked
    assert brain._in_opener == ""


@pytest.mark.parametrize("desktop", ["GNOME", "KDE", "ubuntu:GNOME", "GNOME-Classic:GNOME", "kde"])
def test_super_opens_the_launcher_on_gnome_and_kde(monkeypatch, desktop):
    script = [f'press win\ntype "whatsapp"\npress return\n{MESSAGE}']
    brain, _, asked, ks = _opener_brain(monkeypatch, "linux", script, front=None, desktop=desktop)
    asyncio.run(brain.run(LATE))
    assert asked == [] and not ks.stopped


@pytest.mark.parametrize(
    "platform, opener, launcher",
    [
        ("macos", "press cmd+space", "Spotlight"),
        ("windows", "press win", "SearchHost"),
        ("windows", "press win", "StartMenuExperienceHost.exe"),
        ("linux", "press win", "gnome-shell"),
    ],
)
def test_the_launcher_in_front_is_the_app_search(monkeypatch, platform, opener, launcher):
    """No focus report, but the app in front is the launcher itself."""
    script = [f'{opener}\ntype "whatsapp"\npress return\n', MESSAGE]
    brain, _, asked, ks = _opener_brain(monkeypatch, platform, script, seen=False)
    brain.frontmost_app = lambda: launcher if brain._in_opener else None
    asyncio.run(brain.run(LATE))
    assert asked == [] and not ks.stopped


@pytest.mark.parametrize("platform, opener", [o for o in OPENERS if o[1] not in APP_SEARCH])
def test_a_browser_in_front_does_not_show_its_address_bar(monkeypatch, platform, opener):
    """Only the app search is seen by the app in front: for an address bar
    the focused field has to be seen."""
    script = [SENT_FIRST, f'{opener}\ntype "Running late"\npress return\n']
    brain, _, asked, _ = _opener_brain(monkeypatch, platform, script, seen=False)
    asyncio.run(brain.run(LATE))
    assert len(asked) == 1 and "already sent in turn 1" in asked[0][1], asked


def test_text_typed_after_a_shortcut_that_opened_nothing_is_kept_for_a_click():
    """cmd+space bound to something else: the message typed next is still
    the one a click on an unnamed Send icon may send."""
    brain, _, asked, _ = _brain([SENT_FIRST, 'press cmd+space\ntype "Running late"\nclick 900 700\n'], max_turns=2)
    brain._focused = lambda: [UNNAMED_BOX]
    asyncio.run(brain.run(LATE))
    assert len(asked) == 1 and "already sent in turn 1" in asked[0][1], asked


def test_a_check_for_the_launcher_that_fails_counts_the_send(monkeypatch):
    script = [SENT_FIRST, 'press cmd+space\ntype "Running late"\npress return\n']
    import freefall.brain.loop as loop

    brain, _, asked, _ = _opener_brain(monkeypatch, "macos", script, front="Spotlight", seen=False)

    class Broken:
        def get(self, platform):
            raise RuntimeError("cannot read the launcher's name")

    monkeypatch.setattr(loop, "APP_SEARCH_APPS", Broken())
    asyncio.run(brain.run(LATE))
    assert len(asked) == 1 and "already sent in turn 1" in asked[0][1], asked


# An email body (public #2989): a typed line break or a plain Return there is a
# new line, not a send; the first click on Send never asks about a repeat.
MAIL_BODY = {"role": "AXTextArea", "title": "Message body"}
SEND_BUTTON = {"role": "AXButton", "title": "Send"}
EMAIL = "email Sam that it works"


def _mail(turns, front="Mail", body=MAIL_BODY, **cfg):
    brain, backend, asked, ks = _brain(list(turns), max_turns=len(turns), **cfg)
    brain.frontmost_app = lambda: front
    brain._focused = lambda: [body]
    brain._hit = lambda x, y: SEND_BUTTON if (x, y) == (100, 100) else None
    asyncio.run(brain.run(EMAIL))
    return brain, asked


@pytest.mark.parametrize("confirmations", [False, True])
def test_line_breaks_in_an_email_body_are_not_a_send(confirmations):
    brain, asked = _mail(
        ['type "Hi Sam,\\n\\nIt works."\n', "click 100 100\n"], answers=(True, True), confirmations=confirmations
    )
    assert not [a for a in asked if "sends again" in a[1]], asked
    assert len(brain._sent) == 1, brain._sent  # the click on Send, once


def test_a_gmail_body_in_a_browser_is_an_email_body():
    gmail = {"role": "AXTextArea", "title": "Message Body"}
    brain, asked = _mail(['type "Hi Sam,\\nIt works."\n', "click 100 100\n"], front="Google Chrome", body=gmail)
    assert not [a for a in asked if "sends again" in a[1]], asked


def test_a_plain_return_in_an_email_body_is_not_a_send():
    _, asked = _mail(['type "Hi Sam,"\npress return\ntype "It works."\n', "click 100 100\n"])
    assert not [a for a in asked if "sends again" in a[1]], asked


def test_a_second_send_of_the_email_still_asks():
    _, asked = _mail(['type "Hi Sam,\\nIt works."\nclick 100 100\n', "click 100 100\n"])
    assert len(asked) == 1 and "sends again" in asked[0][1], asked


def test_cmd_return_in_an_email_body_still_sends():
    """Gmail, Outlook and Spark send with Cmd+Return from the body."""
    _, asked = _mail(['type "Hi Sam"\npress cmd+return\n', 'type "again"\npress cmd+return\n'])
    assert len(asked) == 1 and "sends again" in asked[0][1], asked


def test_mails_send_shortcut_counts_as_a_send():
    """Mail's Cmd+Shift+D twice: the second email asks first (public #2989)."""
    _, asked = _mail(["press cmd+shift+d\n", 'type "again"\npress cmd+shift+d\n'])
    assert len(asked) == 1 and "sends again" in asked[0][1], asked


def test_cmd_shift_d_outside_a_mail_app_is_no_send():
    _, asked = _mail(["press cmd+shift+d\n", "press cmd+shift+d\n"], front="Google Chrome", body=UNNAMED_BOX)
    assert not [a for a in asked if "sends again" in a[1]], asked


@pytest.mark.parametrize(
    "front, box",
    [
        ("Slack", {"role": "AXTextArea", "title": "Message #general"}),
        ("Messages", {"role": "AXTextArea", "title": "iMessage"}),
        ("Slack", {"role": "AXTextArea", "title": "Message body"}),  # a chat app, whatever the field's name
        ("Google Chrome", {"role": "AXTextArea", "title": "Chat", "id": "chat-body"}),  # id and help do not count
        ("Google Chrome", {"role": "AXTextField", "title": "Subject"}),  # a web form's subject may submit it
        ("Spark", {"role": "AXTextArea", "title": "Comment"}),  # Spark team comments: Return sends
        ("Thunderbird", {"role": "AXTextArea"}),  # its chat tab: an unnamed area is no body there
    ],
)
def test_return_elsewhere_still_counts_as_a_send(front, box):
    """A chat composer and a one-line field keep the earlier rule: a typed
    line break there is a send."""
    brain, _, asked, _ = _brain(['type "Hi\\n"\n', 'type "again\\n"\n'], max_turns=2)
    brain.frontmost_app = lambda: front
    brain._focused = lambda: [box]
    asyncio.run(brain.run(EMAIL))
    assert len(asked) == 1 and "already sent in turn 1" in asked[0][1], asked


def test_a_line_break_with_unknown_focus_asks_and_still_counts_as_a_send():
    """With nothing naming the focus a typed line break asks first (a
    terminal may have focus), and it is still a send: the second names the
    first."""
    brain, _, asked, _ = _brain(['type "Hi\\n"\n', 'type "again\\n"\n'], answers=[True, True], max_turns=2)
    brain.frontmost_app = lambda: "Mail"
    brain._focused = lambda: []
    asyncio.run(brain.run(EMAIL))
    assert len(asked) == 2, asked
    assert "already sent in turn 1" not in asked[0][1] and "already sent in turn 1" in asked[1][1], asked


def test_a_mail_body_check_that_fails_counts_the_send(monkeypatch):
    import freefall.brain.loop as loop

    class Broken:
        def search(self, text):
            raise RuntimeError("cannot read the app name")

        def sub(self, repl, text):
            raise RuntimeError("cannot read the app name")

    monkeypatch.setattr(loop, "MAIL_APPS", Broken())
    brain, _, asked, _ = _brain(['type "Hi\\n"\n', 'type "again\\n"\n'], max_turns=2)
    brain.frontmost_app = lambda: "Mail"
    brain._focused = lambda: [{"role": "AXTextArea"}]
    asyncio.run(brain.run(EMAIL))
    assert len(asked) == 1 and "already sent in turn 1" in asked[0][1], asked


@pytest.mark.parametrize(
    "front, box",
    [
        ("Mail", {"role": "AXTextField", "title": "To:"}),
        ("Mail", {"role": "AXTextField", "title": "Subject"}),
        ("Mail", {"role": "AXWebArea"}),  # the body, unnamed
        ("Microsoft Outlook", {"role": "AXTextArea"}),
        ("Google Chrome", {"role": "AXTextField", "title": "To recipients"}),
        ("Google Chrome", {"role": "AXTextArea", "label": "Message Body"}),
    ],
)
def test_return_in_an_emails_fields_is_not_a_send(front, box):
    """Return accepts a recipient, leaves the subject or starts a line; the
    click on Send after it is the first send (public #2989)."""
    _, asked = _mail(['type "sam@example.com\\n"\n', "click 100 100\n"], front=front, body=box)
    assert not [a for a in asked if "sends again" in a[1]], asked


def test_shift_return_in_an_email_body_is_not_a_send():
    _, asked = _mail(['type "Hi Sam,"\npress shift+return\ntype "It works."\n', "click 100 100\n"])
    assert not [a for a in asked if "sends again" in a[1]], asked


def test_held_cmd_shift_then_d_is_mails_send_shortcut():
    _, asked = _mail(["hold cmd\nhold shift\npress d\nrelease all\n", "press cmd+shift+d\n"])
    assert len(asked) == 1 and "sends again" in asked[0][1], asked


def test_outlooks_alt_s_on_windows_counts_as_a_send(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "windows")
    _, asked = _mail(["press alt+s\n", "press alt+s\n"], front="OUTLOOK.EXE", platform="windows")
    assert len(asked) == 1 and "sends again" in asked[0][1], asked


def test_a_chat_app_the_model_opened_keeps_a_field_named_to_counting():
    """Private mode may not report the app in front: the app the model opened
    still rules the mail fields out."""
    brain, _, asked, _ = _brain(['open "Slack"\ntype "Hi\\n"\n', 'type "again\\n"\n'], max_turns=2)
    brain.frontmost_app = lambda: None
    brain._focused = lambda: [{"role": "AXTextField", "title": "To"}]
    asyncio.run(brain.run(EMAIL))
    assert len(asked) == 1 and "already sent in turn 1" in asked[0][1], asked
