"""A failed task selection must not leave later lines pointed at the old task."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from freefall.config import Config
from freefall.server.session import Session
from freefall.types import Frame

from test_brain import make


@pytest.mark.parametrize("op", ["activate", "done"])
def test_missing_task_stops_a_queued_plan(op):
    line = f"task {op} 2"
    script = f'{line}\nnote "blue"\ntype "sample"\ndone "finished"\n'
    brain, provider, backend, _ = make(script)
    provider.chunk = len(script)  # all lines are already queued
    result = asyncio.run(brain.run("first"))
    assert brain.tasks.notes() == []
    assert backend.posted == []
    assert result.status == "stopped" and "unknown task" in result.summary
    assert [t.command for t in result.timings] == [line]
    assert "unknown task" in result.timings[0].extra["error"]


@pytest.mark.parametrize("op", ["activate", "done"])
def test_direct_commands_stop_before_sending_a_missing_task(op):
    async def run():
        s = Session(Config(provider="fake", decider="fake"), ws=object())
        s.emit = AsyncMock()
        s.request = AsyncMock(return_value={"ok": True})
        s.ring.push(Frame(b"\xff\xd8jpeg", 64, 40, s.clock.now()))
        try:
            first = s.tasks.add("first")
            line = f"task {op} 2"
            result = await s.call("act", lines=[line, 'note "blue"'])
            assert len(result) == 1 and "unknown task" in result[0]
            s.request.assert_not_awaited()
            started = [c.kwargs["cmd_id"] for c in s.emit.await_args_list if c.args == ("computer.safety.started",)]
            finished = [c.kwargs for c in s.emit.await_args_list if c.args == ("computer.safety.finished",)]
            assert len(started) == len(finished) == 1
            assert finished[0]["cmd_id"] == started[0] and finished[0]["outcome"] == "block"
            assert s.tasks.active() == first
            assert s.tasks.notes() == []
            assert not any(c.args == ("task.updated",) for c in s.emit.await_args_list)

            # Check at dispatch time. A previous line can create the task.
            lines = ['task add "second"', "task activate 2", 'note "blue"', "task done 2"]
            assert await s.call("act", lines=lines) == [f"{cmd} (ok)" for cmd in lines]
            assert s.tasks.notes(first.id) == []
            assert s.tasks.notes(2) == ["blue"]
            assert s.tasks.get(2).status == "done"
        finally:
            await s.close()

    asyncio.run(run())
