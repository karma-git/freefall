"""Unit tests for OpenAIResponses malformed SSE and HTTP error handling."""

import asyncio
import httpx
import pytest

from freefall.providers.base import Message, ProviderError
from freefall.providers.openai_responses import OpenAIResponses


@pytest.mark.parametrize(
    "lines",
    [
        ["data: {not-json"],
        ["data: []"],
        ["data: {}"],
        ['data: {"type": "response.output_text.delta"}'],
        ['data: {"type": "response.completed", "response": []}'],
    ],
)
def test_openai_responses_raises_provider_error_on_malformed_sse(monkeypatch, lines):
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            content=("\n".join(lines) + "\n").encode("utf-8"),
            headers={"content-type": "text/event-stream"},
        )
    )
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        "freefall.providers.openai_responses.httpx.AsyncClient",
        lambda *args, **kwargs: orig_client(*args, transport=transport, **kwargs),
    )

    provider = OpenAIResponses(api_key="test-key")

    async def run():
        return [chunk async for chunk in provider.stream([Message("user", "hi")])]

    with pytest.raises(ProviderError):
        asyncio.run(run())


def test_openai_responses_wraps_transport_errors(monkeypatch):
    def boom(request):
        raise httpx.ConnectError(f"connection refused: {request.url}", request=request)

    transport = httpx.MockTransport(boom)
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        "freefall.providers.openai_responses.httpx.AsyncClient",
        lambda *args, **kwargs: orig_client(*args, transport=transport, **kwargs),
    )

    provider = OpenAIResponses(api_key="test-key")

    async def run():
        return [chunk async for chunk in provider.stream([Message("user", "hi")])]

    with pytest.raises(ProviderError, match="ConnectError") as caught:
        asyncio.run(run())
    # The wrapped error names the failure only: no endpoint URL, no key.
    assert "api.openai.com" not in str(caught.value)
    assert "test-key" not in str(caught.value)
