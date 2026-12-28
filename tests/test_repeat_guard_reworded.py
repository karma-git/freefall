"""The repeat guard and a reworded third attempt (public #95, men211163's Run B).

Two turns type the same text; the third starts a copy, the guard skips its
first line, and the model has changed one key further down (`press home` to
`press ctrl+home`), so the rest of that turn runs and types once more. Main
then reset the repeat streak, and a fourth turn identical to the third ran in
full: four copies in the field with max_turns 4, against three in a run that
stayed byte for byte the same. A turn the guard cut short that still typed the
same text keeps the streak, so the next copy of it is skipped as stuck. A
reworded turn that makes progress (no retype, a changed screen) still resets it.
"""

import asyncio

from freefall.decide.fake import FakeDecider
from freefall.types import Frame
from test_brain import DISPLAY, _clicks, _live, _screen_moves_after_each_action

NO_OPINION = FakeDecider({"risk": 0})
HOME = 'click 128 50\npress home\ntype "ff03ok"\n'
CTRL_HOME = 'click 128 50\npress ctrl+home\ntype "ff03ok"\n'


def _typed(backend):
    return [e.text for e in backend.posted if e.kind == "unicode"]


def test_a_reworded_third_attempt_does_not_reset_the_guard():
    brain, provider, backend, _ = _live([HOME, HOME, CTRL_HOME, CTRL_HOME], decider=NO_OPINION, max_turns=4)
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("put the cursor at the very start of the first line and type ff03ok"))
    assert _typed(backend) == ["ff03ok"] * 3  # main typed a fourth copy in turn 4
    assert result.status == "stuck" and result.turns == 4, result
    assert "skipped a third attempt" in result.error
    # Three copies ran, so the plain "typed in 2 turns ... hold it twice" would be wrong.
    assert "may now hold it more than once" in result.stuck_reason and "twice" not in result.stuck_reason
    assert "ff03ok" not in result.stuck_reason  # the typed text is never echoed


def test_a_plain_retype_keeps_its_two_copy_message():
    brain, _, backend, _ = _live('type "hello"\n', decider=NO_OPINION, max_turns=6)
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("write hello in the note"))
    assert _typed(backend) == ["hello", "hello"]
    assert result.stuck_reason.startswith("the same text was typed in 2 turns in a row")


def test_the_reworded_turn_gets_no_same_actions_warning():
    """Its actions differ from the turn before: the 'exactly the same actions'
    feedback would be wrong there."""
    brain, provider, backend, _ = _live([HOME, HOME, CTRL_HOME, CTRL_HOME], decider=NO_OPINION, max_turns=4)
    _screen_moves_after_each_action(brain)
    asyncio.run(brain.run("put the cursor at the very start of the first line and type ff03ok"))
    after_turn_2 = provider.calls[2]["messages"][1].content
    after_turn_3 = provider.calls[3]["messages"][1].content
    assert "exactly the same actions" in after_turn_2
    assert "exactly the same actions" not in after_turn_3


def test_a_reworded_turn_that_makes_progress_still_resets_the_guard():
    """The skipped click is followed by a different click that moves the
    screen (a wizard's Next): no retype, so the streak resets as on main and
    the same two clicks again run."""
    first, other = "click 400 300\n", "click 400 300\nclick 900 700\n"
    brain, provider, backend, _ = _live([first, first, other, other], decider=NO_OPINION, max_turns=4)
    run = brain.executor.execute

    async def execute(cmd, frame):
        res = await run(cmd, frame)
        if cmd.raw == "click 900 700":  # Next works: the screen changes
            brain.ring.push(
                Frame(b"\xff\xd8next" + bytes([brain.ring.seq]), 1280, 831, brain.ring.newest().t, display=DISPLAY)
            )
        return res

    brain.executor.execute = execute
    result = asyncio.run(brain.run("finish the setup wizard"))
    # Turns 1 and 2 click once each, turn 3 skips its first click and runs
    # Next, turn 4 runs both clicks: the same as main.
    assert result.status == "max_turns" and result.turns == 4, result
    assert _clicks(backend) == 5


def test_a_different_text_in_the_reworded_turn_resets_the_guard():
    """The third turn types new text after the skipped line: that is a new
    attempt, not a copy, and the turn after it runs."""
    new_text = 'click 128 50\npress ctrl+home\ntype "other"\n'
    brain, provider, backend, _ = _live([HOME, HOME, new_text, new_text], decider=NO_OPINION, max_turns=4)
    _screen_moves_after_each_action(brain)
    asyncio.run(brain.run("type into the note"))
    assert _typed(backend) == ["ff03ok", "ff03ok", "other", "other"]
    assert _clicks(backend) == 3  # the third turn's click was skipped
