"""Exercise a stalled control connection without a brain or desktop session."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from freefall import mcp


@pytest.mark.parametrize("op", ["observe", "tasks", "task_status"])
@pytest.mark.parametrize("stall", ["drain", "read"])
def test_stalled_query_closes_without_retry_or_local_fallback(monkeypatch, op, stall):
    async def run():
        reader = asyncio.StreamReader()
        writer = Mock()
        writer.drain = AsyncMock(side_effect=asyncio.Event().wait if stall == "drain" else None)
        connect = AsyncMock(return_value=(reader, writer))
        monkeypatch.setattr(mcp, "sys", Mock(platform="linux"))
        monkeypatch.setattr(asyncio, "open_unix_connection", connect, raising=False)
        monkeypatch.setattr(mcp, "read_control_token", lambda _path: "t" * 64)
        monkeypatch.setattr(mcp, "QUERY_TIMEOUT", 0.01, raising=False)
        bridge = mcp.Bridge()
        with pytest.raises(TimeoutError, match="Brain control query timed out"):
            await asyncio.wait_for(bridge.call(op), timeout=1)
        writer.close.assert_called_once()
        writer.write.assert_called_once()
        connect.assert_awaited_once()
        assert bridge.local is None

    asyncio.run(run())


@pytest.mark.parametrize("op", ["tasks", "run_task"])
def test_windows_reply_and_unbounded_task_submission(monkeypatch, op):
    async def run():
        reader = asyncio.StreamReader()
        writer = Mock()
        writer.drain = AsyncMock()
        bridge = mcp.Bridge()
        monkeypatch.setattr(mcp, "sys", Mock(platform="win32"))
        monkeypatch.setattr(bridge, "_open_windows", AsyncMock(return_value=(reader, writer, "fixture")))
        if op == "run_task":
            monkeypatch.setattr(mcp, "QUERY_TIMEOUT", 0)
        asyncio.get_running_loop().call_soon(reader.feed_data, b'{"value": "ready"}\n')
        assert await asyncio.wait_for(bridge.call(op), timeout=1) == "ready"
        writer.close.assert_called_once()

    asyncio.run(run())
