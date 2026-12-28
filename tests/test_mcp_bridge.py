"""Unit tests for MCP Bridge response handling."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from freefall.mcp import Bridge


class _FakeReader:
    def __init__(self, line: bytes):
        self._line = line

    async def readline(self) -> bytes:
        return self._line


class _FakeWriter:
    def __init__(self):
        self.closed = False

    def write(self, data: bytes) -> None:
        pass

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"not-json\n",
        b"\xff\xfe\n",
        b'["unexpected", "list"]\n',
    ],
)
def test_bridge_call_rejects_empty_or_malformed_response(monkeypatch, payload):
    writer = _FakeWriter()

    async def fake_open(_path):
        return _FakeReader(payload), writer, "tok"

    monkeypatch.setattr(Bridge, "_open_windows", staticmethod(fake_open))
    # Take the Windows path in this module only, not for the whole process.
    monkeypatch.setattr("freefall.mcp.sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr("freefall.mcp.socket_path", Mock(return_value="unused"))

    bridge = Bridge()
    with pytest.raises(ValueError, match="brain"):
        asyncio.run(bridge.call("tasks"))
    assert writer.closed
