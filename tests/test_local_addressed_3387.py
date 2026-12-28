"""The offline addressed_to_agent decision reads a request by its form (public #3387).

tests/fixtures/voice/addressed_set.json: the issue's lines and 100 requests
plus 100 background lines over ten desktop scenarios, written before the
rules. Main accepted 27 of the requests and 11 of the background lines.
"""

import asyncio
import json
from pathlib import Path

import pytest

from freefall.decide.base import addressed_to_agent
from freefall.decide.local import LocalDecider

SET = json.loads((Path(__file__).parent / "fixtures" / "voice" / "addressed_set.json").read_text())
FINAL = 0.5  # VoicePipeline._final: a final transcript at or above it starts a task


def p(text: str) -> float:
    (a,) = asyncio.run(LocalDecider().decide([addressed_to_agent()], text=text))
    return a.probability


def halves(half: str) -> list[str]:
    return [t for s in SET["scenarios"].values() for t in s[half]]


def test_the_set_is_balanced_over_ten_scenarios():
    assert len(SET["scenarios"]) == 10
    assert all(len(s["request"]) == len(s["background"]) == 10 for s in SET["scenarios"].values())


# Requests that name nothing on the computer with a verb people also say to
# each other: missed on purpose, since "Find your shoes" or "Put on a coat"
# must not start a task. Say them as "Search for ..." or use a model decider.
MISSED = [
    "Go to the weather forecast for Lisbon.",
    "Put on something relaxing.",
    "Add lunch with Ben to Thursday.",
    "Block out tomorrow morning for focused work.",
    "Track my latest order.",
    "Find running shoes in size ten.",
]


def test_requests_in_the_set_reach_the_planner():
    missed = [t for t in halves("request") + SET["issue"]["request"] if p(t) < FINAL]
    assert missed == MISSED


def test_background_in_the_set_never_reaches_the_planner():
    accepted = [t for t in halves("background") + SET["issue"]["background"] if p(t) >= FINAL]
    assert accepted == []


def test_the_held_out_set_stays_where_it_was():
    # Written blind by a second reviewer, not used to tune the rules: main
    # accepted 17 of its 60 requests and 22 of its 100 background lines.
    held = json.loads((Path(__file__).parent / "fixtures" / "voice" / "addressed_heldout.json").read_text())
    assert sum(p(t) >= FINAL for t in held["request"]) >= 51
    assert sum(p(t) >= FINAL for t in held["background"]) <= 2


@pytest.mark.parametrize(
    "text, accepted",
    [
        ("Open the shop page.", True),
        ("The shop is open today.", False),
        ("The shop is busy today.", False),
        ("Bring up the shop page.", True),
        ("James, can you proofread the first paragraph?", False),
    ],
)
def test_the_issue_table(text, accepted):
    assert (p(text) >= FINAL) is accepted


@pytest.mark.parametrize(
    "text",
    [
        "Mark said the invoice was already paid.",  # a name, not "mark as read"
        "Email is down again.",  # a noun, not "email Tom"
        "Can you pause it, Maya?",  # a name after the request
        "Text me when you get there.",  # to a person: the computer does not text the speaker
        "Tell your sister dinner is ready.",
        "Go to bed, it's late.",
        "Check this out.",
        "Turn left at the next light.",
        "Make sure you lock the door.",
        "What did you think of the movie?",
        "I'll open the window in a minute.",
        "Hey Sam, could you open the door?",
        # Lines from the second-opinion review:
        "Can you open this jar for me?",  # a shared verb with nothing on the computer
        "turn the oven down to 180",
        "Start the car, I'll be down in a minute",
        "Drop the gun! Drop it now!",
        "Stop running in the hallway.",
        "Where are my keys?",  # a question about nothing on the computer
        "Track three is my favorite on the album",  # a noun, then "is"
        "Like I said we need to leave by six",
        "can you pause it, maya",  # a name in lowercase
        "Ольга, close the window",  # a name in another script
        "Freefall is my favorite ride at the fair",  # the name, not said to it
        "Kannst du mir bitte das Salz geben?",  # "please" alone asks nothing
        "Abra, use teleport!",  # a name, though "abra" is Portuguese for open
    ],
)
def test_speech_to_a_person_is_ignored(text):
    assert p(text) < FINAL


@pytest.mark.parametrize(
    "text",
    [
        "freefall, what is this",
        "Okay, so open the downloads folder.",
        "Please open the browser",
        "Could you please archive this?",
        "I'm running late. Message Alex that I'm running late.",
        "Look up the train times to Porto.",
        "Pause it, please.",
        "Reply with thank you.",
        "Open the report, freefall.",
        "Hola freefall, pon música",
        "open gmail",
        "Stop.",  # a stop word only ends what runs
        "Open the find bar.",  # the speed benchmark's spoken requests
        "Click the Search button.",
        "Scroll down.",
    ],
)
def test_requests_are_heard(text):
    assert p(text) >= FINAL


def test_other_languages_keep_their_request_verbs():
    assert p("abre una pestaña nueva") >= FINAL
    assert p("打开一个新标签页") >= FINAL
    assert p("we had such a nice day") < FINAL


def test_long_input_stays_fast():
    import time

    t0 = time.perf_counter()
    for text in ("," * 160_000, "um " * 50_000, "open the page and " * 9_000):
        p(text)
    assert time.perf_counter() - t0 < 2.0
