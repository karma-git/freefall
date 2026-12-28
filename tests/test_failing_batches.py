"""A batch whose last line the app refuses, turn after turn.

A turn of `click`, then `open "Missing"` (no app or folder by that name) used
to start the refusal count over at every click that ran, so the cap of
MAX_RECOVERIES refusals in a row was never reached and the run went on until
its turn limit whenever the planner changed the batch a little. A turn whose
last line was refused now counts as refused; a turn that ran a line and was
not refused starts the count over. And the settle wait after such a turn no
longer waits the whole reaction window for a change after the refused line,
which posted nothing: it waits for the line before it, as for a turn that
ended with that line.

No TCP, model or OS input: the session's command requests are stubbed.
"""

import asyncio

import pytest

from freefall.brain.loop import Brain
from freefall.clock import SessionClock
from freefall.commands import Command
from freefall.server.dispatch import MAX_RECOVERIES, NO_ACKNOWLEDGEMENT, SessionBrain
from brain_host import as_brain_host
from test_background_recovery import planner
from test_server import client


def run_turns(monkeypatch, turns, *, max_turns=8, on_settle=None):
    """Run `turns` (the last one repeats) in Background mode; every `open`
    is refused as open_not_found, every other line runs. Returns the result,
    the lines sent and the planner calls."""
    as_brain_host(monkeypatch, "macos")
    seen, lines = [], []
    planner(monkeypatch, turns, seen)

    async def request(key, kind, timeout, *, cmds):
        line = cmds[0]["line"]
        lines.append(line)
        return {"ok": False, "error": "open_not_found"} if line.startswith("open ") else {"ok": True}

    async def run():
        async with client("background", platform="macos") as (_, s):
            s.cfg.provider = "openrouter:test/planner"
            s.cfg.max_turns = max_turns
            s.cfg.app_response_timeout_s = 0.01
            monkeypatch.setattr(s, "request", request)
            brain = s.brain(planning=True)
            if on_settle is not None:
                settle = brain._settle

                async def watched():
                    on_settle(brain)
                    return await settle()

                brain._settle = watched
            return await brain.run("open the Reports folder and search it")

    return asyncio.run(run()), lines, seen


@pytest.mark.usefixtures("unnamed_points_run")
def test_a_batch_that_ends_refused_counts_every_turn(monkeypatch):
    # Other words each turn: no two batches in a row are the same, so only the
    # refusal count can end it. Before, the click reset it and all 8 turns ran.
    turns = [[f"click {10 + i} 10", f'open "Missing {i}"'] for i in range(8)]
    result, lines, seen = run_turns(monkeypatch, turns)
    assert len(seen) == MAX_RECOVERIES + 1
    assert lines == [line for t in turns[: MAX_RECOVERIES + 1] for line in t]
    assert result.status == "stopped" and result.summary == "command failed or denied"


@pytest.mark.usefixtures("unnamed_points_run")
def test_a_turn_that_ran_and_was_not_refused_starts_the_count_over(monkeypatch):
    refused = [[f"click {10 + i} 10", f'open "Missing {i}"'] for i in range(8)]
    turns = [refused[0], ["click 50 50"], *refused[1:]]
    result, _, seen = run_turns(monkeypatch, turns)
    # One refused turn, one clean turn, then the cap's worth of refused turns.
    assert len(seen) == 2 + MAX_RECOVERIES + 1
    assert result.status == "stopped"


@pytest.mark.usefixtures("unnamed_points_run")
def test_the_same_batch_again_still_ends_as_stuck_with_the_repeat_reason(monkeypatch):
    # The identical-batch guard owns this one: the third copy is skipped and
    # the run ends as stuck with its reason, not as a refusal stop.
    result, lines, seen = run_turns(monkeypatch, [["click 10 10", 'open "Missing"']])
    assert len(seen) == 3
    assert lines == ["click 10 10", 'open "Missing"'] * 2 + ['open "Missing"']
    assert result.status == "stuck" and "skipped a third attempt at the same actions" in result.error


def stepping_clock(monkeypatch):
    """Every SessionClock.now() is later than the one before it. The real
    clock can return the same value twice inside one tick (about 15.6 ms on
    Windows), so two lines sent back to back could tie."""
    real = SessionClock.now
    last = [float("-inf")]

    def now(self):
        last[0] = max(real(self), last[0] + 1e-6)
        return last[0]

    monkeypatch.setattr(SessionClock, "now", now)


@pytest.mark.usefixtures("unnamed_points_run")
def test_the_settle_wait_after_a_refused_last_line_is_for_the_line_before_it(monkeypatch):
    stepping_clock(monkeypatch)
    waits = []
    turns = [["click 10 10", 'open "Missing"'], ['done "searched"']]
    result, lines, _ = run_turns(monkeypatch, turns, on_settle=lambda b: waits.append(b._last_dispatch_t))
    assert lines[:2] == ["click 10 10", 'open "Missing"']
    sent = {t.command: t.dispatched_t for t in result.timings}
    # The open went out after the click, but the wait is for the click.
    assert sent['open "Missing"'] > sent["click 10 10"]
    assert waits and waits[0] == sent["click 10 10"]


def test_only_a_refusal_that_posted_nothing_moves_the_wait(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    cmd = Command("open", {"text": "Missing"}, 'open "Missing"', 0)

    async def check():
        async with client("background", platform="macos") as (_, s):
            b = s.brain(planning=True)
            assert isinstance(b, SessionBrain)
            assert b._posted_nothing(cmd, "open_not_found")
            # Sent and never answered: it may have run, so the wait stays on it.
            assert not b._posted_nothing(cmd, NO_ACKNOWLEDGEMENT)
            assert not b._posted_nothing(cmd, "stale_target")
            assert not b._posted_nothing(cmd, "something new")

    asyncio.run(check())
    # A brain without a client that says so never assumes nothing was posted.
    assert Brain._posted_nothing(object(), cmd, "open_not_found") is False
