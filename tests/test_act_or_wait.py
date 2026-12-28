"""Act or wait (brain/settle.py): one decision per step in place
of fixed waits, with a hard cap, never acting while the answer is wait.

Fake provider, stub deciders and a virtual clock (scripts/bench_wait.py) or
the real FrameRing. No model, no OS input."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import time
from pathlib import Path

import pytest

from freefall.brain import settle
from freefall.brain.settle import ActOrWait, DecisionJudge, LocalJudge, Signals, StepPlan, View
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock

from freefall.decide.fake import FakeDecider
from freefall.types import Frame
from test_brain import make

W, H = 1280, 800
# A wait line the executor runs in full ends on an asyncio sleep, which runs
# its timer once the loop's clock is within one clock step of the deadline:
# up to 15.6 ms early on Windows (public CI read 1.985 for a 2 s wait), 1 ns
# elsewhere. Lower bounds on such waits allow that one step.
STEP_S = time.get_clock_info("monotonic").resolution


@pytest.fixture(scope="module")
def bench():
    path = Path(__file__).resolve().parents[1] / "scripts" / "bench_wait.py"
    spec = importlib.util.spec_from_file_location("bench_wait", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["bench_wait"] = mod  # its dataclasses look their module up
    spec.loader.exec_module(mod)
    yield mod
    sys.modules.pop("bench_wait", None)


def fr(t, rect=None, windows=1, changed=True):
    meta = {"windows": windows}
    if rect is not None:
        meta["changed_rect"] = rect
    return Frame(b"", W, H, t, changed=changed, meta=meta)


class Always:
    """A judge with fixed answers."""

    name = "always"
    recheck_s = 0.3

    def __init__(self, **p):
        self.p = p
        self.looks = 0

    async def look(self, view):
        self.looks += 1
        return Signals(**self.p)


# ------------------------------------------------------------ the decision table
def test_wait_at_or_above_the_threshold_act_below_it():
    view = View(0.0, 1.0, [fr(0.5, [0, 0, 100, 100])])
    plan = StepPlan()
    assert not plan.decide(view, Signals(loading=0.7), 0.3).act
    assert not StepPlan().decide(view, Signals(opening=0.95), 0.3).act
    assert not StepPlan().decide(view, Signals(other_acting=1.0), 0.3).act
    assert StepPlan().decide(view, Signals(0.1, 0.2, 0.0), 0.3).act
    assert StepPlan().decide(view, Signals(), 0.3).act  # nothing known: nothing in progress


def test_an_unsettled_answer_gets_one_more_look_then_acts():
    view = View(0.0, 1.0, [])
    plan = StepPlan()
    first = plan.decide(view, Signals(loading=0.5), 0.3)
    assert not first.act and first.reason == "unsure:loading" and first.wake_at == pytest.approx(1.3)
    assert plan.decide(view, Signals(loading=0.5), 0.3).act
    # A sure "wait" never turns into an act, however often it is asked.
    assert not any(plan.decide(view, Signals(loading=0.9), 0.3).act for _ in range(5))


def test_a_caret_and_a_video_area_are_not_the_screen_moving():
    video = [100, 100, 640, 360]
    frames = [fr(-1.0, video), fr(-0.5, video), fr(0.2, video), fr(0.4, [310, 306, 2, 18])]
    assert settle.real_changes(View(0.0, 0.5, frames)) == []
    moved = frames + [fr(0.45, [900, 500, 200, 60])]
    assert [f.t for f in settle.real_changes(View(0.0, 0.5, moved))] == [0.45]
    # One earlier change is the previous action's reaction, not churn.
    once = [fr(-0.5, [100, 100, 300, 300]), fr(0.2, [120, 120, 100, 100])]
    assert len(settle.real_changes(View(0.0, 0.3, once))) == 1


def test_a_heartbeat_with_new_pixels_counts_as_a_change():
    # The client reports no changed area (a heartbeat), but its pixels differ
    # from the frame before, so the session marks it changed: it shows the
    # action's result and counts (perf_sim's --frame-before-ack order).
    frames = [fr(-0.25, [], changed=False), fr(0.25, [])]
    assert [f.t for f in settle.real_changes(View(0.0, 0.3, frames))] == [0.25]
    assert settle.real_changes(View(0.0, 0.3, [fr(0.25, [], changed=False)])) == []


def test_local_judge_sees_busy_roles_spinners_new_windows_and_other_agents():
    async def look(view):
        return await LocalJudge().look(view)

    spin = [620, 380, 40, 40]
    quiet = View(0.0, 1.0, [fr(-0.25), fr(0.25, [400, 300, 120, 40])])
    assert asyncio.run(look(quiet)).items() == [("loading", 0.0), ("opening", 0.0), ("other_acting", 0.0)]
    spinning = View(0.0, 0.8, [fr(-0.25), fr(0.25, spin), fr(0.5, spin), fr(0.75, spin)])
    assert asyncio.run(look(spinning)).loading == 1.0
    # Two changes at one small square place after the click (press, release): no spinner.
    pressed = View(0.0, 0.4, [fr(-0.2, [600, 20, 32, 32]), fr(0.1, [600, 20, 32, 32]), fr(0.25, [600, 20, 32, 32])])
    assert asyncio.run(look(pressed)).loading == 0.0

    def table(x, y, w, h):
        return type("T", (), {"elements": {1: {"role": "AXProgressIndicator", "x": x, "y": y, "w": w, "h": h}}})()

    # A progress indicator counts while the screen changes where it is; a still one does not.
    filling = View(0.0, 1.0, [fr(-0.25), fr(0.5, [300, 400, 90, 3]), fr(0.75, [300, 400, 120, 3])])
    assert asyncio.run(look(View(0.0, 1.0, filling.frames, table=table(300, 396, 600, 10)))).loading == 1.0
    assert asyncio.run(look(View(0.0, 1.0, quiet.frames, table=table(40, 700, 300, 10)))).loading == 0.0
    sheet = View(0.0, 0.4, [fr(-0.25, windows=1), fr(0.25, [340, 0, 600, 400], windows=2)])
    assert asyncio.run(look(sheet)).opening == 1.0
    assert asyncio.run(look(View(0.0, 1.0, sheet.frames))).opening == 0.0  # long since drawn
    assert asyncio.run(look(View(0.0, 1.0, [], other_acting=True))).other_acting == 1.0


def test_decision_judge_asks_once_per_frame_with_three_questions():
    decider = FakeDecider({"page_loading": 0.9, "sheet_opening": 0.1, "agent_acting": 0.05})
    judge = DecisionJudge(decider)
    frames = [fr(0.25, [0, 0, 100, 100])]
    frames[0].seq = 7

    async def go():
        a = await judge.look(View(0.0, 0.5, frames))
        b = await judge.look(View(0.0, 0.8, frames, other_acting=True))
        c = await judge.look(View(0.0, 0.9, frames))
        return a, b, c

    a, b, c = asyncio.run(go())
    assert len(decider.calls) == 1
    assert decider.calls[0]["questions"] == ["page_loading", "sheet_opening", "agent_acting"]
    assert decider.calls[0]["images"] == 1
    assert (a.loading, a.opening, a.other_acting, a.asks) == (0.9, 0.1, 0.05, 1)
    assert b.other_acting == 1.0 and b.asks == 0  # the caller's flag, on the cached answers
    assert c.other_acting == 0.05  # the flag is not cached as the model's answer


def test_an_old_frame_said_opening_never_spins_the_event_loop():
    # The decider says a sheet is opening on a frame drawn long ago: the next
    # look waits (recheck_s), it is never due at once with nothing to wait on.
    async def go():
        ring = FrameRing(8)
        clock = SessionClock()
        ring.push(Frame(b"", W, H, clock.now() - 2.0, meta={"changed_rect": []}, changed=False))
        ring.push(Frame(b"", W, H, clock.now() - 1.0, meta={"changed_rect": [0, 0, 300, 300]}))
        decider = FakeDecider({"page_loading": 0.0, "sheet_opening": 0.9, "agent_acting": 0.0})
        ticks = 0

        async def count():
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.01)

        counter = asyncio.create_task(count())
        out = await ActOrWait(ring, DecisionJudge(decider), clock).wait(
            clock.now() - 1.5, react_s=0.5, cap_s=0.6, need_reaction=False
        )
        counter.cancel()
        return out, ticks, decider

    out, ticks, decider = asyncio.run(go())
    assert out.reason == "cap" and out.looks < 10 and ticks >= 20
    assert len(decider.calls) == 1  # one request for the one frame


def test_a_slow_decider_never_outlasts_the_cap():
    async def go():
        ring = FrameRing(8)
        clock = SessionClock()
        ring.push(Frame(b"", W, H, clock.now(), meta={"changed_rect": [0, 0, 300, 300]}))
        slow = FakeDecider({"page_loading": 0.0}, delay_s=5.0)
        t0 = time.monotonic()
        out = await ActOrWait(ring, DecisionJudge(slow), clock).wait(
            clock.now() - 0.5, react_s=0.3, cap_s=0.4, need_reaction=False
        )
        return out, time.monotonic() - t0

    out, took = asyncio.run(go())
    assert took < 1.0 and out.reason == "cap"


def test_a_failed_decision_request_is_not_asked_again_on_the_same_frame():
    class Broken:
        name = "broken"
        calls = 0

        async def decide(self, *a, **kw):
            Broken.calls += 1
            raise TimeoutError("decider down")

    judge = DecisionJudge(Broken())
    frames = [fr(0.25)]
    frames[0].seq = 3
    asyncio.run(judge.look(View(0.0, 1.0, frames)))
    again = asyncio.run(judge.look(View(0.0, 1.3, frames)))
    assert Broken.calls == 1 and again.loading == 1.0


def test_a_failed_decision_request_waits_never_acts():
    class Broken:
        name = "broken"

        async def decide(self, *a, **kw):
            raise TimeoutError("decider down")

    s = asyncio.run(DecisionJudge(Broken()).look(View(0.0, 1.0, [fr(0.25)])))
    assert s.loading == 1.0 and s.asks == 1


# ------------------------------------------------------------- the step driver
def run_virtual(bench, frames, judge, **kw):
    clock = bench.VirtualClock()
    ring = bench.VirtualRing(frames, clock)
    out = asyncio.run(ActOrWait(ring, judge, clock).wait(0.0, **kw))
    return clock.t, out


def test_a_wrong_wait_ends_at_the_hard_cap(bench):
    t, out = run_virtual(
        bench, [fr(-0.5), fr(0.25, [0, 0, 300, 300])], Always(loading=0.99), react_s=1.5, cap_s=4.0, need_reaction=True
    )
    assert out.reason == "cap" and t == pytest.approx(4.0)
    assert "loading" in out.waits and set(out.waits) <= {"changing", "loading"}


def test_a_screen_that_never_settles_ends_at_the_cap(bench):
    frames = [fr(-0.5)] + [fr(0.25 * i, [0, 0, 900, 700]) for i in range(1, 40)]
    t, out = run_virtual(bench, frames, Always(), react_s=1.5, cap_s=2.0, need_reaction=True)
    assert out.reason == "cap" and t == pytest.approx(2.0)


def test_no_reaction_is_reported_as_before(bench):
    judge = Always()
    t, out = run_virtual(bench, [fr(-0.5)], judge, react_s=1.5, cap_s=4.0, need_reaction=True)
    assert out.reason == "no_change" and out.changed is None and t == pytest.approx(1.5)
    assert judge.looks == 0


def test_trust_first_acts_on_the_reaction_when_nothing_is_in_progress(bench):
    frames = [fr(-0.5), fr(0.25, [400, 300, 120, 40])]
    t, out = run_virtual(bench, frames, LocalJudge(), react_s=1.5, cap_s=4.0, need_reaction=True, trust_first=True)
    assert out.reason == "settled" and t == pytest.approx(0.25)
    # Without it (a `wait MS` line), the screen must also stay still for quiet_s.
    t, out = run_virtual(bench, frames, LocalJudge(), react_s=1.5, cap_s=4.0, need_reaction=False)
    assert t == pytest.approx(0.25 + settle.QUIET_S)


def test_a_wait_line_never_lasts_longer_than_its_ms(bench):
    frames = [fr(-0.5)] + [fr(0.25 * i, [0, 0, 900, 700]) for i in range(1, 40)]
    t, out = run_virtual(bench, frames, Always(loading=1.0), react_s=1.0, cap_s=1.0, need_reaction=False)
    assert t == pytest.approx(1.0) and out.reason == "cap"


def test_bench_every_approach_beats_fixed_waits_on_false_acts(bench):
    run = bench.run()
    s = run["summary"]
    assert s["fixed"]["false_act"] > s["local"]["false_act"] > s["hybrid"]["false_act"]
    assert s["decision"]["false_act"] < s["local"]["false_act"]
    assert s["local"]["decider_requests"] == 0 and s["decision"]["decider_requests"] > 0
    # Every step after an action stays within its bound: react + SETTLE_EXTRA_S,
    # and for hybrid at most MAX_EARLY_WAITS early waits more.
    cap = bench.REACT_S + settle.SETTLE_EXTRA_S
    early = settle.MAX_EARLY_WAITS * (settle.early_wait_rule()["cap_s"] + 0.2)  # + the stub's 200 ms
    for r in run["rows"]:
        if r["scenario"].startswith("wait_line"):
            continue
        bound = cap + (early if r["approach"] == "hybrid" else 0.0)
        assert r["act_t"] <= bound + 1e-6, r


def test_bench_wait_lines_end_early_only_before_element_lines(bench):
    rows = {(r["scenario"], r["approach"]): r for r in bench.run()["rows"]}
    for name in ("wait_line_page_load_el", "wait_line_quick_sheet_el"):
        for a in ("local", "hybrid"):
            assert rows[(name, a)]["act_t"] < rows[(name, "fixed")]["act_t"]
            assert rows[(name, a)]["verdict"] == "ok"
    # A click or a key after the wait: the wait lasts its MS (probe P1).
    for name in ("wait_line_page_load", "wait_line_quick_sheet", "wait_line_long_load", "wait_line_blank_page"):
        for a in ("local", "decision", "hybrid"):
            assert rows[(name, a)]["act_t"] == pytest.approx(rows[(name, "fixed")]["act_t"])


# ------------------------------------------------------- on the real frame ring
def test_real_ring_waits_while_frames_keep_changing_and_stops_on_a_stop():
    async def go():
        clock = SessionClock()
        ring = FrameRing(64)
        ring.push(Frame(b"", W, H, clock.now(), meta={"changed_rect": []}, changed=False))
        since = clock.now()
        stopped = []

        async def animate():
            for _ in range(4):
                await asyncio.sleep(0.05)
                ring.push(Frame(b"", W, H, clock.now(), meta={"changed_rect": [0, 0, 600, 400]}))

        task = asyncio.create_task(animate())
        aow = ActOrWait(ring, LocalJudge(), clock, quiet_s=0.12)
        t0 = time.monotonic()
        out = await aow.wait(since, react_s=1.0, cap_s=2.0, need_reaction=True)
        settled = time.monotonic() - t0
        await task
        # A stop ends the next wait at once, even while the judge says wait.
        stopper = ActOrWait(ring, Always(loading=1.0), clock, stopped=lambda: bool(stopped))
        asyncio.get_running_loop().call_later(0.1, stopped.append, 1)
        asyncio.get_running_loop().call_later(0.12, ring.notify)
        t1 = time.monotonic()
        out2 = await stopper.wait(since, react_s=1.0, cap_s=5.0, need_reaction=True)
        return out, settled, out2, time.monotonic() - t1

    out, settled, out2, stop_s = asyncio.run(go())
    assert out.reason == "settled" and 0.2 + 0.12 - 0.05 <= settled < 1.0
    assert out2.reason == "stopped" and stop_s < 1.0


def run_with_changes(brain, changes, gap=0.1):
    """brain.run while the screen changes `changes` times, `gap` apart."""

    async def go():
        async def animate():
            for _ in range(changes):
                await asyncio.sleep(gap)
                brain.ring.push(Frame(b"", W, H, brain.clock.now(), meta={"changed_rect": [0, 0, 600, 400]}))

        task = asyncio.create_task(animate())
        t0 = time.monotonic()
        result = await brain.run("wait for it")
        await task
        return result, time.monotonic() - t0

    return asyncio.run(go())


def test_a_wait_line_ends_once_the_screen_has_changed_and_settled():
    brain, _, _, _ = make('wait 3000\ndone "waited"\n', app_response_timeout_s=0.1)
    result, took = run_with_changes(brain, 2)
    assert result.status == "done"
    assert took < 1.6  # two changes by 0.2 s, then 0.6 s still: not the 3 s the line asked for
    assert brain.last_wait is not None and brain.last_wait.reason == "settled"


def test_a_wait_line_on_a_still_screen_lasts_its_ms_as_before():
    # A still screen alone never ends it: a page that went blank looks still too.
    for changes in (0, 1):
        brain, _, _, _ = make('wait 500\ndone "waited"\n', app_response_timeout_s=0.1)
        result, took = run_with_changes(brain, changes)
        assert result.status == "done" and took >= 0.5 - STEP_S
        assert brain.last_wait.reason == "cap"


def test_a_wait_line_holds_while_the_judge_says_loading():
    brain, _, _, _ = make('wait 900\ndone "waited"\n', app_response_timeout_s=0.1)
    brain.wait_judge = Always(loading=0.9)
    result, took = run_with_changes(brain, 2)
    assert result.status == "done" and took >= 0.9 - STEP_S
    assert brain.last_wait.reason == "cap" and "loading" in brain.last_wait.waits


def test_esc_twice_ends_a_wait_line_at_once():
    brain, _, _, _ = make('wait 5000\ndone "waited"\n', app_response_timeout_s=0.1)

    async def go():
        asyncio.get_running_loop().call_later(0.2, brain.killswitch.trigger, "Esc pressed twice")
        t0 = time.monotonic()
        result = await brain.run("wait for it")
        return result, time.monotonic() - t0

    result, took = asyncio.run(go())
    assert result.status == "stopped" and took < 1.0
    assert brain.last_wait.reason == "stopped"


def test_the_decision_judge_plugs_into_a_run():
    decider = FakeDecider(
        {"risk": 0, "step_done": 0.9, "page_loading": 0.05, "sheet_opening": 0.05, "agent_acting": 0.0}
    )
    brain, _, _, _ = make('wait 2000\ndone "waited"\n', decider=decider, app_response_timeout_s=0.1)
    brain.wait_judge = DecisionJudge(decider)
    result, _ = run_with_changes(brain, 2)
    assert result.status == "done"
    assert any(c["questions"] == ["page_loading", "sheet_opening", "agent_acting"] for c in decider.calls)
    assert brain.last_wait.asks >= 1


def test_the_three_questions_are_predicates():
    # One probability each (a Noul), so code holds the decision table.
    from freefall.decide import base as dq

    qs = [dq.page_loading(), dq.sheet_opening(), dq.agent_acting()]
    assert [q.kind for q in qs] == ["predicate"] * 3
    assert [q.name for q in qs] == ["page_loading", "sheet_opening", "agent_acting"]


# ----------------------------------------------- when a wait line may end early
def lines(*verbs):
    from types import SimpleNamespace

    return [SimpleNamespace(verb=v) for v in verbs]


def test_a_wait_line_may_end_early_only_before_element_lines_and_lines_that_post_nothing():
    assert settle.may_end_early(lines("el_press", "done"))
    assert settle.may_end_early(lines("el_type", "say", "wait"))
    assert not settle.may_end_early(None)  # the reply is still coming: what follows is unknown
    assert not settle.may_end_early([])  # the last line: the next turn plans on what it shows
    for verb in ("click", "double", "drag", "scroll", "move", "press", "type", "hold"):
        assert not settle.may_end_early(lines("el_press", verb)), verb


def test_wait_reason_maps_the_three_questions_at_the_threshold():
    from freefall.decide.base import Answer

    def ans(**p):
        return [
            Answer(n, "predicate", probability=p.get(n, 0.1)) for n in ("page_loading", "sheet_opening", "agent_acting")
        ]

    assert settle.wait_reason(ans()) is None
    assert settle.wait_reason(ans(page_loading=0.69)) is None
    assert settle.wait_reason(ans(page_loading=0.7)) == "loading"
    assert settle.wait_reason(ans(sheet_opening=0.9)) == "opening"
    assert settle.wait_reason(ans(agent_acting=0.8)) == "other_acting"
    assert settle.wait_reason([]) is None


def test_p1_a_wait_before_a_key_lasts_its_ms_even_when_the_screen_settles():
    # Probe P1: "type ...; wait 1500; press return": the planner asked for
    # 1.5 s before the Return; a screen that changed and went still must not
    # cut it to 0.5 s.
    brain, _, backend, _ = make('type "hello"\nwait 1500\npress return\ndone "sent"\n', app_response_timeout_s=0.1)
    result, took = run_with_changes(brain, 2)
    assert result.status == "done", result
    assert took >= 1.5 - STEP_S
    assert [t.command for t in result.timings][:3] == ['type "hello"', "wait 1500", "press return"]


def test_a_wait_before_a_pixel_click_goes_to_the_executor_in_full():
    brain, _, _, _ = make('click 10 10\nwait 2000\nclick 40 30\ndone "ok"\n', app_response_timeout_s=0.1)
    sent = []
    execute = brain.executor.execute

    async def spy(cmd, frame):
        sent.append(cmd.raw)
        return await execute(cmd, frame)

    brain.executor.execute = spy
    result, took = run_with_changes(brain, 2)
    assert result.status == "done" and took >= 2.0 - STEP_S
    assert "wait 2000" in sent and "wait 0" not in sent


def test_a_pending_interrupt_does_not_cut_the_settle():
    brain, _, _, _ = make('done "ok"\n')
    aow = brain._act_or_wait()
    brain.interrupted.set()
    assert not aow.stopped()  # handled at the next loop pass, after the settle
    brain.killswitch.trigger("Esc pressed twice")
    assert aow.stopped()


class NotReadyTwice(FakeDecider):
    """step_done says not done; the first two checks say the page is loading."""

    def __init__(self):
        super().__init__({"risk": 0, "step_done": 0.1, "page_loading": 0.9, "sheet_opening": 0.05, "agent_acting": 0.0})
        self.checks = 0

    async def decide(self, questions, **kw):
        if [q.name for q in questions][:2] == ["step_done", "page_loading"]:
            self.checks += 1
            self.answers["page_loading"] = 0.9 if self.checks <= 2 else 0.05
        return await super().decide(questions, **kw)


def test_a_not_ready_screen_drops_the_held_turn_and_plans_it_again(monkeypatch):
    monkeypatch.setattr(settle, "SETTLE_EXTRA_S", 0.2)  # a short early wait for the test
    decider = NotReadyTwice()
    script = ["click 10 10\n", "click 20 20\n", "click 30 30\n", "click 40 40\n", 'done "ok"\n']
    brain, provider, backend, _ = make(script, decider=decider, app_response_timeout_s=0.1, max_turns=5, dry_run=False)
    brain.cfg.early_done_threshold = 0.85
    brain.cfg.verify_done = False
    result = asyncio.run(brain.run("open the page"))
    ran = [t.command for t in result.timings]
    # The two turns planned on a loading page never ran; the third did.
    assert "click 20 20" not in ran and "click 30 30" not in ran
    assert ran[:2] == ["click 10 10", "click 40 40"], ran
    assert decider.checks >= 3
    assert result.turns <= 3  # the dropped turns are not counted against max_turns
