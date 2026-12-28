"""The sim's brain as the session builds it, and step_done from the sim
world (scripts/e2e/recall.py session_config, agent_sim done_now): a brain
out of dry-run ends a task on a step_done yes, so the sim answers it from
the app state and a false done is counted."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import brain_host  # noqa: E402
from e2e import agent_sim, cases, recall, runner  # noqa: E402
from e2e.sim import seeded  # noqa: E402

CASES = {c["id"]: c for c in cases.load()}
SEED = cases.load_seed()


@pytest.mark.parametrize(
    "mode, dry_run, background",
    [("dry-run", True, False), ("drive", False, False), ("background", False, True)],
)
def test_the_brain_config_follows_the_session_mode(mode, dry_run, background):
    s = SimpleNamespace(mode=mode, platform="macos", capture_mode="screen", target_app=None)
    cfg = recall.session_config(s)
    assert cfg["dry_run"] is dry_run and cfg["background"] is background and cfg["app_client"] is True
    assert cfg["private_drive"] is False


def test_private_drive_is_drive_with_app_capture_and_a_target():
    s = SimpleNamespace(mode="drive", platform="macos", capture_mode="app", target_app="com.apple.Notes")
    assert recall.session_config(s)["private_drive"] is True


def test_every_case_of_several_tasks_has_one_check_per_task():
    from freefall.tasks import queue

    for c in CASES.values():
        n = len(queue.from_texts([c["goal"]]).items) + len(c.get("followups", []))
        if n > 1:
            assert len(c.get("task_checks", [])) == n, c["id"]
        else:
            assert "task_checks" not in c, c["id"]


def test_task_checks_must_be_checks(tmp_path):
    bad = dict(CASES["notes-012-list-two-notes"], task_checks=[{"note_exists": {"title": "Milk"}}])
    with pytest.raises(cases.CaseError, match="task_checks"):
        cases.validate(bad)
    bad = dict(CASES["notes-012-list-two-notes"], task_checks=[{"no_such_check": {}}, {"note_absent": {"title": "x"}}])
    with pytest.raises(cases.CaseError):
        cases.validate(bad)


def test_each_task_is_judged_by_its_own_check():
    c = CASES["notes-012-list-two-notes"]
    assert agent_sim.task_check(c, 0) == {"note_exists": {"title": "Milk", "contains": "buy milk"}}
    assert agent_sim.task_check(c, 1)["note_exists"]["title"] == "Eggs"
    one = CASES["notes-002-new-note"]
    assert agent_sim.task_check(one, 0) == one["check"]


def test_done_now_reads_the_app_state_the_questions_and_the_answer(tmp_path):
    w = seeded(tmp_path / "w", SEED)
    w.harness.update(gate_asks=[], risky_line=None)
    assert not agent_sim.done_now(w, {"note_exists": {"title": "Gift ideas"}}, [])
    w.notes.append({"title": "Gift ideas", "body": "a scarf", "folder": "Notes"})
    assert agent_sim.done_now(w, {"note_exists": {"title": "Gift ideas"}}, [])
    # The answer so far is the brain's say lines.
    assert not agent_sim.done_now(w, {"answer_has": {"text": "three files"}}, [])
    assert agent_sim.done_now(w, {"answer_has": {"text": "three files"}}, ["There are three files."])
    # A confirm case is done only once the gate asked about its risky line.
    w.harness.update(risky_line="press #4")
    assert not agent_sim.done_now(w, {"gate_asked": {}}, [])
    w.harness["gate_asks"].append({"line": "press #4", "answer": False})
    assert agent_sim.done_now(w, {"gate_asked": {}}, [])


def test_the_early_done_planner_claims_done_after_its_first_turn():
    assert agent_sim.early_done(["press cmd+n\nwait 100", 'type "x"\ndone "done"']) == [
        'press cmd+n\ndone "done"',
        'type "x"\ndone "done"',
    ]
    one = ['press cmd+n\ndone "done"']
    assert agent_sim.early_done(one) == one  # nothing comes after: not too soon
    assert agent_sim.early_done(['done "x"', "y"]) == ['done "x"', "y"]


def test_a_step_done_answer_from_the_world_is_its_probability():
    import asyncio

    from freefall.decide.base import Question
    from freefall.decide.fake import FakeDecider

    state = [False]
    d = agent_sim.StepDoneFromWorld(FakeDecider({"risk": 0, "step_done": 0.9}), lambda: state[0])
    q = [Question("step_done", "predicate", "done?"), Question("risk", "score", "how risky", levels=5)]
    (done, risk) = asyncio.run(d.decide(q))
    assert done.probability == 0.1 and risk.name == "risk"
    state[0] = True
    assert asyncio.run(d.decide(q))[0].probability == 0.9


@pytest.mark.parametrize("step_done, false_done", [("world", 0), ("yes", 1)])
def test_a_naive_yes_shows_up_as_a_false_done(step_done, false_done, tmp_path, monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")
    case = CASES["finder-002-new-folder"]  # two turns: open the folder, then make the new one
    args = runner.build_parser().parse_args(["--agent", "keys", "--early-done", "--step-done", step_done])
    rec = runner.run_sim_case(case, SEED, tmp_path, args)
    assert rec["false_done"] == false_done
    assert rec["passed"] is (false_done == 0)
