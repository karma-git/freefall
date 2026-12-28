"""doctor --ping never prints a secret an exception carries.

A provider or HTTP error can quote the request URL with its query (a
`?token=` or `?key=` the gateway takes) or the key itself; the FAIL line
goes through redact() before it is cut, so neither reaches the terminal."""

import asyncio

import pytest

from freefall import cli, providers
from freefall.config import Config

TOKEN = "zq81" + "x7" * 10  # synthetic, built at runtime (as tests/test_redact.py)


class _Raises:
    def __init__(self, exc):
        self.exc = exc

    async def stream(self, messages, max_tokens):
        raise self.exc
        yield ""  # an async generator, like every provider


@pytest.mark.parametrize(
    "exc",
    [
        ConnectionError(f"cannot reach https://gw.example/v1/chat?token={TOKEN}"),
        RuntimeError(f"401 from https://gw.example/v1?key={TOKEN}&model=x"),
    ],
    ids=["token-query", "key-query"],
)
def test_a_failed_ping_never_prints_a_url_token(monkeypatch, exc):
    monkeypatch.setattr(providers, "get_provider", lambda spec, cfg: _Raises(exc))
    ok, line = asyncio.run(cli._ping("gemini:any", Config()))
    assert not ok and line.startswith("FAIL ") and type(exc).__name__ in line
    assert TOKEN not in line and TOKEN[:12] not in line, line
    assert "gw.example" in line  # the rest of the reason stays useful


def test_a_configured_key_in_the_error_is_scrubbed(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", TOKEN)
    exc = ValueError(f"Illegal header value b'Bearer {TOKEN}'")
    monkeypatch.setattr(providers, "get_provider", lambda spec, cfg: _Raises(exc))
    ok, line = asyncio.run(cli._ping("gemini:any", Config()))
    assert not ok and TOKEN not in line, line
