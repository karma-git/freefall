"""An open run log can still fill up when a task starts."""

import asyncio
from unittest.mock import patch

import pytest

from freefall.providers.fake import FakeProvider
from freefall.telemetry import Telemetry, read_run
from test_server import ack, client, send, until


@pytest.mark.parametrize(("text", "instant"), [("describe this picture", None), ("scroll down", "scroll")])
@pytest.mark.parametrize("operation", ["write", "flush"])
def test_task_stops_if_its_first_log_event_fails(tmp_path, monkeypatch, text, instant, operation):
    provider = FakeProvider(script='done "ok"')
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *a, **kw: provider)

    async def run():
        async with client() as (ws, session):
            log = session.telemetry = Telemetry(tmp_path, session.clock)
            with patch.object(log, "_fh", wraps=log._fh) as stream:
                getattr(stream, operation).side_effect = OSError(28, "No space left", "private-path")
                await send(ws, "input.text.append", text=text)
                error = await until(ws, "error")
                assert error["code"] == "task" and "log" in error["message"].lower()
                assert "private-path" not in error["message"]
                failed = await until(ws, "task.updated", state="stopped")
                await asyncio.wait_for(session.job, 2)
                assert failed["origin"] == "user" and failed["notes"] == [error["message"]]
                assert session.current is None and session.tasks.active() is None
                assert not provider.calls and not session.pending

            # Once storage recovers, the same connection can run another task.
            await send(ws, "input.text.append", text=text)
            command = (await until(ws, "computer.commands"))["cmds"][0]
            assert command["mode"] == "dry-run"
            assert command["line"].startswith("scroll " if instant else "done ")
            await ack(ws, command)
            done = await until(ws, "task.updated", state="done")
            assert done["task_id"] != failed["task_id"]
            starts = [e for e in read_run(log.path) if e["type"] == "task_start" and e["task_id"] == done["task_id"]]
            assert len(starts) == 1 and starts[0]["mode"] == "dry-run"
            assert starts[0].get("instant") == instant

    asyncio.run(run())
