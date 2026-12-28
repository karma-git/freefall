"""Turns that change nothing on screen end the run as stuck.

The same-batch guard stops a model that writes the same actions three turns
in a row. A model that takes turns between two actions that change nothing
(A, B, A, B), or that writes the same say and wait again and again, slipped
past it: each turn waited out the full settle and the run ended at
max_turns as "unfinished". Now STILL_TURNS_LIMIT turns in a row after which
the screen showed no change end it as stuck.

No TCP, model or OS input: the session's command requests are stubbed and
no frame arrives after the first, so the screen is still.
"""

import asyncio

import pytest

from freefall.brain.loop import STILL_SAY_WAIT_MS, STILL_STUCK, STILL_TURNS_LIMIT
from freefall.elements import ElementStore, ElementTable
from brain_host import as_brain_host
from test_background_recovery import planner
from test_server import client


def table(name="t1", label="Reports"):
    """An element table for the test client's 128x96 frame: buttons #3 and #7."""
    els = {n: {"role": "button", "title": f"{label} {n}", "x": 10 * n, "y": 10, "w": 8, "h": 8} for n in (3, 7)}
    return ElementTable(name, 17, 128, 96, els)


def run_turns(monkeypatch, turns, *, max_turns=8, on_turn=None, dry_run=False):
    """Run `turns` (the last one repeats) in Background mode; every line
    runs. Returns the result, the lines sent and the planner calls."""
    as_brain_host(monkeypatch, "macos")
    seen, lines = [], []
    planner(monkeypatch, turns, seen)

    async def request(key, kind, timeout, *, cmds):
        lines.append(cmds[0]["line"])
        if on_turn is not None:
            on_turn(brain, len(seen))
        return {"ok": True}

    async def run():
        nonlocal brain
        async with client("background", platform="macos") as (_, s):
            s.cfg.provider = "openrouter:test/planner"
            s.cfg.max_turns = max_turns
            s.cfg.app_response_timeout_s = 0.01
            monkeypatch.setattr(s, "request", request)
            brain = s.brain(planning=True)
            brain.cfg.dry_run = dry_run
            brain.elements = ElementStore()
            brain.elements.put(table())
            return await brain.run("open the Reports folder and search it")

    brain = None
    return asyncio.run(run()), lines, seen


@pytest.mark.usefixtures("unnamed_points_run")
def test_two_clicks_in_turn_on_a_still_screen_end_as_stuck(monkeypatch):
    turns = [["click 10 10"], ["click 20 20"]] * 4
    result, lines, seen = run_turns(monkeypatch, turns)
    assert result.status == "stuck"
    assert f"{STILL_TURNS_LIMIT} {STILL_STUCK}" in result.error
    assert len(seen) == STILL_TURNS_LIMIT
    assert lines == ["click 10 10", "click 20 20", "click 10 10"]
    assert "changed nothing on screen" in result.stuck_reason
    # The turn before the last is told what happens next.
    assert "One more turn that changes nothing ends the task as stuck" in seen[-1][1]


def test_element_presses_in_turn_end_as_stuck(monkeypatch):
    # The bench's loop-cycle: `press #3`, `press #7`, ... with no change.
    result, _, seen = run_turns(monkeypatch, [["press #3"], ["press #7"]] * 4)
    assert result.status == "stuck" and len(seen) == STILL_TURNS_LIMIT


def test_the_same_say_and_wait_again_and_again_end_as_stuck(monkeypatch):
    # notes-013: the planner says it could not find the note, then waits,
    # every turn, on one frame. The first copy is a new say; each copy after
    # it is the turn before again.
    say = ['say "I could not find the note Does Not Exist."', "wait 10"]
    result, _, seen = run_turns(monkeypatch, [say])
    assert result.status == "stuck"
    assert len(seen) == STILL_TURNS_LIMIT + 1 < 8


def test_a_narrated_long_wait_never_counts(monkeypatch):
    # "Wait for the code mail, then type it": the same say and a long wait,
    # turn after turn, while the inbox stays still.
    say = ['say "Waiting for the code email."', f"wait {STILL_SAY_WAIT_MS}"]
    result, _, seen = run_turns(monkeypatch, [say], max_turns=6)
    assert result.status == "max_turns" and len(seen) == 6


def test_a_wait_alone_never_counts(monkeypatch):
    # A model may wait through a still screen (a download, a mail to come).
    result, _, seen = run_turns(monkeypatch, [["wait 10"]], max_turns=6)
    assert result.status == "max_turns" and len(seen) == 6


def test_different_says_never_count(monkeypatch):
    turns = [[f'say "step {i}"', "wait 10"] for i in range(6)]
    result, _, seen = run_turns(monkeypatch, turns, max_turns=6)
    assert result.status == "max_turns" and len(seen) == 6


@pytest.mark.usefixtures("unnamed_points_run")
def test_keys_and_typing_reset_the_count(monkeypatch):
    # Keys and typing can land in an app behind the window in front, which
    # the screen does not show: never counted as no progress.
    turns = [["click 10 10"], ["click 20 20"], ['type "abc"'], ["click 10 10"], ["click 20 20"], ["press tab"]]
    result, _, seen = run_turns(monkeypatch, turns, max_turns=6)
    assert result.status == "max_turns" and len(seen) == 6


@pytest.mark.usefixtures("unnamed_points_run")
def test_a_changed_frame_resets_the_count(monkeypatch):
    def changed(brain, turn):
        if turn == 2:  # the second turn's click changed the screen
            brain.ring.changes += 1

    turns = [["click 10 10"], ["click 20 20"]] * 4
    result, _, seen = run_turns(monkeypatch, turns, on_turn=changed)
    assert result.status == "stuck" and len(seen) == 2 + STILL_TURNS_LIMIT


@pytest.mark.usefixtures("unnamed_points_run")
def test_a_changed_element_table_resets_the_count(monkeypatch):
    # An app behind the window in front can change in its table, not on screen.
    def changed(brain, turn):
        if turn == 2:
            brain.elements.put(table("t2", "Archive"))

    turns = [["click 10 10"], ["click 20 20"]] * 4
    result, _, seen = run_turns(monkeypatch, turns, on_turn=changed)
    assert result.status == "stuck" and len(seen) == 2 + STILL_TURNS_LIMIT


@pytest.mark.usefixtures("unnamed_points_run")
def test_a_spoken_correction_starts_the_count_over(monkeypatch):
    # Two still turns, then "no, the other one" while the third runs: the
    # turns before it no longer count, so three more still turns are needed.
    def correct(brain, turn):
        if turn == 3:
            brain.add_utterance("no, the other one")

    result, _, seen = run_turns(monkeypatch, [["click 10 10"], ["click 20 20"]] * 5, max_turns=10, on_turn=correct)
    assert result.status == "stuck" and len(seen) == 2 + STILL_TURNS_LIMIT


@pytest.mark.usefixtures("unnamed_points_run")
def test_a_takeover_starts_the_count_over(monkeypatch):
    def take_over(brain, turn):
        if turn == 3:
            brain.interrupt("user input")

    result, _, seen = run_turns(monkeypatch, [["click 10 10"], ["click 20 20"]] * 5, max_turns=10, on_turn=take_over)
    assert result.status == "stuck" and len(seen) == 3 + STILL_TURNS_LIMIT


def test_a_refused_done_keeps_its_claim_marked_unverified(monkeypatch):
    # The same say and done every turn, and step_done says not done: stuck,
    # with the claim kept as unverified (as an unverified run's note is).
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", '{"risk": 0, "step_done": 0.1}')
    turn = ['say "Clearing it."', 'done "Cleared the inbox"']
    result, _, seen = run_turns(monkeypatch, [turn])
    assert result.status == "stuck" and len(seen) == STILL_TURNS_LIMIT + 1
    assert result.summary == "Cleared the inbox"
    assert result.stuck_reason.endswith("Not verified: Cleared the inbox")


@pytest.mark.usefixtures("unnamed_points_run")
def test_dry_run_actions_never_count(monkeypatch):
    # Dry run posts nothing, so its actions never change the screen.
    result, _, seen = run_turns(monkeypatch, [["click 10 10"], ["click 20 20"]] * 4, max_turns=6, dry_run=True)
    assert result.status != "stuck" and len(seen) == 6


def test_dry_run_the_same_say_again_still_counts(monkeypatch):
    # The e2e suite's sim runs the brain in dry run (notes-013).
    say = ['say "I could not find the note Does Not Exist."', "wait 10"]
    result, _, seen = run_turns(monkeypatch, [say], dry_run=True)
    assert result.status == "stuck" and len(seen) == STILL_TURNS_LIMIT + 1
