"""The first press of a task, guessed while the planner writes (brain/first_press.py).

The guess only lets the safety gate ask a line's risk question early. The
answer is used for the identical question on the same frame; every rule,
floor and confirmation still runs when the planner's line arrives, and any
other line is checked as before. No model calls, no network, no OS input.
"""

import asyncio

import pytest

from brain_host import as_brain_host
from freefall.brain import first_press
from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.elements import ElementStore, parse_table
from freefall.safety.gate import SafetyGate
from freefall.types import Frame
from test_brain import DISPLAY, make

W, H = 1280, 831
FIELD = {"n": 1, "role": "AXTextField", "placeholder": "Search", "x": 40, "y": 120, "w": 600, "h": 40}
SEARCH = {"n": 2, "role": "AXButton", "title": "Search", "x": 660, "y": 120, "w": 120, "h": 40}
ACTIONS = {"n": 3, "role": "AXButton", "title": "Actions", "x": 660, "y": 400, "w": 120, "h": 40}
DELETE = {"n": 4, "role": "AXButton", "title": "Delete", "x": 660, "y": 460, "w": 120, "h": 40}
TASK = "Open the Actions menu and choose Archive."


def table(*els, seq=1):
    return parse_table({"table": "e1", "frame_seq": seq, "frame": [W, H], "elements": [dict(e) for e in els]})


def frame(seq=1):
    f = Frame(b"\xff\xd8" + bytes([seq]), W, H, 1.0, display=DISPLAY)
    f.seq = seq
    return f


@pytest.fixture(autouse=True)
def _mac_brain(monkeypatch):
    as_brain_host(monkeypatch, "macos")


def risk_calls(d: FakeDecider) -> list[dict]:
    return [c for c in d.calls if "risk" in c["questions"]]


# ------------------------------------------------------------- the guess
def test_candidates_are_the_named_enabled_pressable_elements_in_table_order():
    off = dict(ACTIONS, n=5, title="Archive", enabled=False)
    unnamed = {"n": 6, "role": "AXButton", "x": 0, "y": 0, "w": 10, "h": 10}
    t = table(FIELD, SEARCH, ACTIONS, off, unnamed)
    assert [n for n, _ in first_press.candidates(t)] == [2, 3]


def test_candidates_are_capped():
    many = [dict(SEARCH, n=n, title=f"B{n}", y=4 * n) for n in range(1, 40)]
    assert len(first_press.candidates(table(*many))) == first_press.MAX_CANDIDATES


def test_the_guess_is_the_one_element_the_request_names():
    cands = first_press.candidates(table(FIELD, SEARCH, ACTIONS))
    assert first_press.guess(TASK, cands) == 3
    assert first_press.guess("Type Jev, then press the Search button.", cands) == 2


def test_no_guess_without_a_word_in_common_or_on_a_tie():
    cands = first_press.candidates(table(SEARCH, ACTIONS, dict(SEARCH, n=7, title="Search all")))
    assert first_press.guess("Open the settings.", cands) is None
    assert first_press.guess("Search for Jev.", cands) is None  # two buttons say Search
    assert first_press.guess("The menu of this app.", first_press.candidates(table(ACTIONS))) is None  # stop words


# -------------------------------------------------------------- the gate
def gate_and_decider(**answers):
    d = FakeDecider({"risk": 0, **answers}, delay_s=0.05)
    return SafetyGate(d, platform="macos"), d


def assess_after_prefetch(line, els, prefetch_frame, line_frame, context="Task: x\nRecent: ", line_context=None):
    async def go():
        g, d = gate_and_decider()
        t = table(*els)
        g.prefetch_risk(parse_line(line, width=W, height=H, elements=t), prefetch_frame, context)
        await asyncio.sleep(0.01)  # the early question is on its way, as while a planner writes
        cmd = parse_line(line, width=W, height=H, elements=t)
        v = await g.assess(cmd, line_frame, line_context if line_context is not None else context)
        g.drop_prefetched()
        return v, d

    return asyncio.run(go())


def plain_verdict(line, els, context="Task: x\nRecent: "):
    async def go():
        g, _ = gate_and_decider()
        t = table(*els)
        return await g.assess(parse_line(line, width=W, height=H, elements=t), frame(), context)

    return asyncio.run(go())


def test_the_same_question_on_the_same_frame_is_asked_once_with_the_same_verdict():
    f = frame()
    v, d = assess_after_prefetch("press #3", [ACTIONS], f, f)
    plain = plain_verdict("press #3", [ACTIONS])
    assert len(risk_calls(d)) == 1
    assert (v.action, v.reason, v.risk, v.backend) == (plain.action, plain.reason, plain.risk, plain.backend)
    assert "Proposed action: press #3" in risk_calls(d)[0]["text"]


def test_another_frame_or_context_asks_again():
    v, d = assess_after_prefetch("press #3", [ACTIONS], frame(1), frame(2))
    assert len(risk_calls(d)) == 2 and v.action == "allow"
    f = frame()
    v, d = assess_after_prefetch("press #3", [ACTIONS], f, f, line_context="Task: x\nRecent: clicked")
    assert len(risk_calls(d)) == 2 and v.action == "allow"


def test_a_target_that_always_asks_still_asks_with_an_early_low_score():
    f = frame()
    v, d = assess_after_prefetch("press #4", [DELETE], f, f)
    assert len(risk_calls(d)) == 1
    assert v.action == "confirm" and v.reason == plain_verdict("press #4", [DELETE]).reason


def test_an_early_question_that_failed_reads_like_one_that_failed_on_time():
    class Broken(FakeDecider):
        async def decide(self, questions, **kw):
            raise RuntimeError("down")

    async def go(prefetch):
        g = SafetyGate(Broken(), platform="macos")
        t = table(ACTIONS)
        f = frame()
        cmd = parse_line("press #3", width=W, height=H, elements=t)
        if prefetch:
            g.prefetch_risk(cmd, f, "Task: x")
        return await g.assess(cmd, f, "Task: x")

    early, late = asyncio.run(go(True)), asyncio.run(go(False))
    assert (early.action, early.reason, early.risk, early.backend) == (
        late.action,
        late.reason,
        late.risk,
        late.backend,
    )


def test_dropped_questions_are_cancelled():
    async def go():
        g, _ = gate_and_decider()
        g.prefetch_risk(parse_line("press #3", width=W, height=H, elements=table(ACTIONS)), frame(), "Task: x")
        ((_, task),) = g._early.values()
        g.drop_prefetched()
        await asyncio.sleep(0)
        return task, g._early

    task, left = asyncio.run(go())
    assert task.cancelled() and not left


# ------------------------------------------------------------- the brain
def brain_with_table(script, *els, delay=0.2):
    d = FakeDecider({"risk": 0, "step_done": 0.9}, delay_s=0.05)
    brain, provider, backend, _ = make(script, decider=d, delay=delay)
    brain.elements = ElementStore()
    brain.elements.receive(
        {"table": "e1", "frame_seq": brain.ring.newest().seq, "frame": [W, H], "elements": [dict(e) for e in els]}
    )
    return brain, d


def first_line(result, line):
    return next(t for t in result.timings if t.command == line)


def test_the_guessed_first_press_waits_for_no_risk_answer():
    brain, d = brain_with_table(["press #3\n", 'done "ok"\n'], FIELD, SEARCH, ACTIONS)
    result = asyncio.run(brain.run(TASK))
    press = first_line(result, "press #3")
    assert press.extra["verdict"] == "allow" and press.extra["risk_backend"] == "fake"
    # Asked once, while the planner wrote: the line had its answer at once.
    assert [c["text"].splitlines()[0] for c in risk_calls(d)] == ["Proposed action: press #3"]
    assert press.extra["risk_ms"] < 25


def test_another_first_line_is_checked_as_before():
    brain, d = brain_with_table(["press #2\n", 'done "ok"\n'], FIELD, SEARCH, ACTIONS)
    result = asyncio.run(brain.run(TASK))
    press = first_line(result, "press #2")
    # The real check is the asked list below: this line waited for its own
    # risk answer. The fake answers in 50 ms; one Windows tick below that
    # still sits clear of the guessed line's < 25.
    assert press.extra["verdict"] == "allow" and press.extra["risk_ms"] >= 30
    asked = [c["text"].splitlines()[0] for c in risk_calls(d)]
    assert asked == ["Proposed action: press #3", "Proposed action: press #2"]


def test_a_guess_no_line_used_is_dropped_at_the_end_of_the_turn():
    brain, d = brain_with_table(["press #1\n", 'done "ok"\n'], FIELD, SEARCH, ACTIONS)
    result = asyncio.run(brain.run(TASK))
    assert first_line(result, "press #1").extra["risk_backend"] == "fast path"
    assert [c["text"].splitlines()[0] for c in risk_calls(d)] == ["Proposed action: press #3"]
    assert not brain.gate._early


def test_no_guess_without_a_table_or_in_guide_mode():
    brain, _ = brain_with_table([], FIELD, SEARCH, ACTIONS)
    brain.task = TASK
    assert brain._prefetch_first_press(brain.ring.newest(), None) is False
    brain.cfg.guide = True
    assert brain._prefetch_first_press(brain.ring.newest(), table(ACTIONS)) is False
    assert not brain.gate._early
