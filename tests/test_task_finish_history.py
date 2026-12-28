"""Finishing or dismissing the running task records its completion once."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from freefall.config import Config
from freefall.server.session import Session


@pytest.mark.parametrize("event", ["task.finish", "task.dismiss"])
def test_finishing_the_running_task_logs_completion_once(event):
    async def run():
        sent = []

        async def send(raw):
            sent.append(raw)

        s = Session(Config(provider="fake", decider="fake"), ws=SimpleNamespace(send=send))
        task = s.tasks.add("one", activate=True)
        s.current = task.id

        async def pending():
            await asyncio.Event().wait()

        s.job = asyncio.create_task(pending())
        try:
            await s.receive(json.dumps({"type": event, "data": {"task_id": task.id}}))
            rows = s.tasks.db.execute("SELECT task_id FROM history WHERE kind = ?", ("task_done",)).fetchall()
            assert rows == [(task.id,)]
            assert s.tasks.get(task.id).status == "done"
            assert s.current is None
        finally:
            await s.close()

    asyncio.run(run())
