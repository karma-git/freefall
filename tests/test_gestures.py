"""Measure moves from the last commanded point, including clicks and drags."""

import pytest

from freefall.point.gestures import Gesture, Lane
from freefall.point.wire import Rect


def test_small_moves_accumulate_instead_of_being_lost():
    lane = Lane(Rect(0, 0, 300, 200))
    sent = []
    for i in range(11):  # eleven 2-px steps: 20 px of real motion
        sent += lane.lines(Gesture("move", i * 2 / 300, 0.5))
    assert sent == ["move 0 100", "move 4 100", "move 8 100", "move 12 100", "move 16 100", "move 20 100"]
    assert lane.cursor == (20, 100)


def test_jitter_around_the_last_sent_point_is_still_dropped():
    lane = Lane(Rect(0, 0, 300, 200))
    assert lane.lines(Gesture("move", 0.5, 0.5)) == ["move 150 100"]
    assert lane.lines(Gesture("move", 0.5033, 0.5)) == []  # 1 px
    assert lane.lines(Gesture("move", 0.5, 0.5)) == []  # back to the sent point
    assert lane.cursor == (150, 100)


@pytest.mark.parametrize("kind", ["click", "double", "right", "scroll"])
def test_move_back_after_a_press_or_scroll(kind):
    lane = Lane(Rect(0, 0, 300, 200))
    assert lane.lines(Gesture("move", 0, 0.5)) == ["move 0 100"]
    assert lane.lines(Gesture(kind, 0.5, 0.5, ticks=1))
    assert lane.cursor == (150, 100)
    assert lane.lines(Gesture("move", 0, 0.5)) == ["move 0 100"]


def test_a_pending_hold_does_not_hide_a_move_to_the_same_point():
    lane = Lane(Rect(0, 0, 300, 200), cursor=(0, 100))
    assert lane.lines(Gesture("hold", 0.5, 0.5)) == []
    assert lane.lines(Gesture("move", 0.5, 0.5)) == ["move 150 100"]
    assert not lane.held


def test_short_release_clicks_at_the_start_but_a_drag_ends_at_the_release():
    lane = Lane(Rect(0, 0, 300, 200))
    assert lane.lines(Gesture("hold", 0.5, 0.5)) == []
    # Three pixels count as a move but are too short for a drag.
    assert lane.lines(Gesture("release", 0.51, 0.5)) == ["click 150 100"]
    assert lane.lines(Gesture("move", 0.51, 0.5)) == ["move 153 100"]
    assert lane.lines(Gesture("hold", 0.5, 0.5)) == []
    assert lane.lines(Gesture("release", 0.6, 0.5)) == ["drag 150 100 180 100"]
    assert lane.lines(Gesture("move", 0.6, 0.5)) == []
