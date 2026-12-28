"""A planner `task done ID` on the task its own run is still working on is not
the run's done: no done check has judged it. Clients end on a "done" task
state (the Windows and Mac clients return on it), so the session keeps that
task "active" until the run ends, and then sends what the run decided."""

import asyncio

from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider

from test_routines import app


def states(client, task_id):
    return [d["state"] for d in client.data("task.updated") if d["task_id"] == task_id]


def run_with(tmp_path, monkeypatch, script, step_done):
    async def run():
        async with app(tmp_path, monkeypatch) as client:
            planner = FakeProvider(script=script)
            decider = FakeDecider({"step_done": step_done})
            monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
            monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: decider)
            await client.receive("input.text.append", text="send the weekly note")
            await asyncio.wait_for(client.session.job, timeout=4)
            return client, planner

    return asyncio.run(run())


def test_task_done_on_the_running_task_is_not_sent_as_done_before_the_run_ends(tmp_path, monkeypatch):
    client, planner = run_with(tmp_path, monkeypatch, ["task done 1\n", 'done "sent"\n'], 1.0)
    # The run went on to its own done line, and only then did the task end.
    assert len(planner.calls) == 2
    seen = states(client, 1)
    assert seen[-1] == "done" and seen.count("done") == 1, seen


def test_a_refused_done_after_task_done_never_shows_the_task_done(tmp_path, monkeypatch):
    # The real-121 shape: the planner closes its own task, then its done is
    # refused. Before, the client saw "done" at the task line and exited 0.
    client, _ = run_with(tmp_path, monkeypatch, ['task done 1\ndone "sent"\n'], 0.0)
    seen = states(client, 1)
    assert "done" not in seen and seen[-1] == "stopped", seen
