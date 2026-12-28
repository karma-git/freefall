"""Gemini replies that carry no answer, errors inside a stream, and the retry
without thinking (issue #423). All HTTP is faked; no network access is used."""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from unittest.mock import patch

import httpx
import pytest

from freefall.live.gemini import GeminiLiveBackend
from freefall.providers import _http
from freefall.providers.base import Frame, Message, ProviderError
from freefall.providers.gemini import GeminiProvider, is_thinking_rejection, stream_error_text
from freefall.providers.gemini_computer_use import GeminiComputerUseProvider

KEY = "AIzaFAKEfakeFAKEfakeFAKEfakeFAKEfake1234"
BASE = "https://generativelanguage.googleapis.com/v1beta"
FRAME = Frame(jpeg=b"\xff\xd8\xff\xd9", width=1280, height=800, t=1.0, seq=1)


@contextmanager
def fake_http(handler):
    """Every request goes to `handler`; the pooled clients are restored after."""
    orig = dict(_http._clients)
    _http._clients.clear()
    fake = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with patch.object(_http, "client", return_value=fake):
        try:
            yield
        finally:
            asyncio.run(fake.aclose())
            _http._clients.clear()
            _http._clients.update(orig)


def sse(*events: dict) -> httpx.Response:
    body = "".join(f"data: {json.dumps(e)}\r\n\r\n" for e in events).encode()
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)


def google_error(status_code: int, status: str, message: str) -> httpx.Response:
    return httpx.Response(status_code, json={"error": {"code": status_code, "message": message, "status": status}})


def recorder(*responses: httpx.Response):
    """A handler that returns `responses` in turn and keeps each request body."""
    bodies: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return responses[min(len(bodies), len(responses)) - 1]

    return handle, bodies


def planner(model: str = "gemini-3.1-flash-lite") -> GeminiProvider:
    return GeminiProvider(model, KEY, BASE)


def run_planner(p: GeminiProvider) -> str:
    async def go() -> str:
        return "".join([t async for t in p.stream([Message("user", "click OK")], images=[FRAME])])

    return asyncio.run(go())


def run_cu(p: GeminiComputerUseProvider) -> list[str]:
    async def go() -> list[str]:
        return [t async for t in p.stream([Message("user", "click OK")], images=[FRAME])]

    return asyncio.run(go())


# ---------------------------------------------------------------- planner


def test_planner_text_reply_and_request():
    handle, bodies = recorder(
        sse(
            {"candidates": [{"content": {"parts": [{"text": "plan", "thought": True}]}}]},
            {"candidates": [{"content": {"parts": [{"text": "click 1 2"}]}, "finishReason": "STOP"}]},
        )
    )
    with fake_http(handle):
        assert run_planner(planner()) == "click 1 2"
    assert bodies[0]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "minimal"}


@pytest.mark.parametrize(
    "events",
    [
        [{"promptFeedback": {"blockReason": "SAFETY"}}],
        [{"candidates": [{"content": {"parts": [{"text": "x", "thought": True}]}, "finishReason": "MAX_TOKENS"}]}],
        [{"candidates": [{"finishReason": "RECITATION"}]}],
        [{"candidates": [{"content": {"parts": []}, "finishReason": "STOP"}]}],
        [{"usageMetadata": {"promptTokenCount": 3}}],
    ],
)
def test_planner_empty_reply_yields_nothing_and_is_not_retried(events):
    # The loop ends such a turn itself ("the planner returned no text",
    # tests/test_empty_plan.py), and a stop during it stays a stop.
    handle, bodies = recorder(sse(*events))
    with fake_http(handle):
        assert run_planner(planner()) == ""
    assert len(bodies) == 1  # not retried: an empty reply is not a thinking rejection


def test_planner_error_inside_stream_shows_googles_message_redacted():
    handle, _ = recorder(
        sse(
            {
                "error": {
                    "code": 500,
                    "status": "INTERNAL",
                    "message": f"Internal error for key {KEY}; retry later",
                }
            }
        )
    )
    with fake_http(handle), pytest.raises(ProviderError) as err:
        run_planner(planner())
    text = str(err.value)
    assert text.startswith("Gemini error: INTERNAL: Internal error for key ")
    assert "retry later" in text
    assert KEY not in text and "[redacted]" in text


@pytest.mark.parametrize(
    "message",
    [
        "Thinking level MINIMAL is not supported for this model.",
        "Invalid value at 'generation_config.thinking_config.thinking_budget'",
        "Request contains an invalid argument.",
    ],
)
def test_planner_retries_without_thinking_only_on_a_thinking_400(message):
    handle, bodies = recorder(
        google_error(400, "INVALID_ARGUMENT", message),
        sse({"candidates": [{"content": {"parts": [{"text": "click 1 2"}]}}]}),
    )
    p = planner()
    with fake_http(handle):
        assert run_planner(p) == "click 1 2"
    assert [b["generationConfig"].get("thinkingConfig") for b in bodies] == [{"thinkingLevel": "minimal"}, None]
    assert p.thinking is None


@pytest.mark.parametrize(
    ("status", "message"),
    [
        ("INVALID_ARGUMENT", "API key not valid. Please pass a valid API key."),
        ("FAILED_PRECONDITION", "User location is not supported for the API use."),
        ("INVALID_ARGUMENT", "Unsupported MIME type: image/heic"),
    ],
)
def test_planner_other_400s_are_not_retried_and_keep_thinking(status, message):
    handle, bodies = recorder(google_error(400, status, message))
    p = planner()
    with fake_http(handle), pytest.raises(ProviderError) as err:
        run_planner(p)
    assert message in str(err.value)
    assert len(bodies) == 1
    assert p.thinking == {"thinkingLevel": "minimal"}


def test_planner_thinking_400_is_retried_once_only():
    handle, bodies = recorder(google_error(400, "INVALID_ARGUMENT", "thinking is not supported by this model"))
    with fake_http(handle), pytest.raises(ProviderError, match="HTTP 400"):
        run_planner(planner())
    assert len(bodies) == 2


def test_is_thinking_rejection_needs_http_400():
    assert is_thinking_rejection(ProviderError("HTTP 400 from h: 400: thinkingLevel is invalid"))
    assert not is_thinking_rejection(ProviderError("HTTP 404 from h: 404: thinking model not found"))
    assert not is_thinking_rejection(ProviderError("Gemini sent an empty reply"))


def test_stream_error_text_shapes():
    assert stream_error_text({"status": "INTERNAL", "message": "boom"}) == "INTERNAL: boom"
    assert stream_error_text({"code": 503}) == "503"
    assert stream_error_text({"status": "UNAVAILABLE", "message": "UNAVAILABLE: try later"}) == "UNAVAILABLE: try later"
    assert stream_error_text({}) == "unknown"
    assert stream_error_text("plain text") == "plain text"
    assert len(stream_error_text({"status": "X", "message": "m" * 2000})) == 400


# ---------------------------------------------------------------- computer use


def cu() -> GeminiComputerUseProvider:
    return GeminiComputerUseProvider(model="gemini-4-carbon", api_key=KEY, base_url=BASE)


def test_computer_use_blocked_reply_yields_nothing():
    handle, bodies = recorder(sse({"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}}))
    with fake_http(handle):
        assert run_cu(cu()) == []
    assert len(bodies) == 1


def test_computer_use_text_only_reply_is_not_empty():
    handle, _ = recorder(sse({"candidates": [{"content": {"parts": [{"text": "Nothing to click"}]}}]}))
    with fake_http(handle):
        assert run_cu(cu()) == ['say "Nothing to click"\n']


def test_computer_use_error_inside_stream_shows_message():
    handle, _ = recorder(sse({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded"}}))
    with fake_http(handle), pytest.raises(ProviderError) as err:
        run_cu(cu())
    assert str(err.value) == "Gemini Computer Use error: RESOURCE_EXHAUSTED: Quota exceeded"


def test_computer_use_bad_key_400_is_not_retried():
    handle, bodies = recorder(google_error(400, "INVALID_ARGUMENT", "API key not valid. Please pass a valid API key."))
    p = cu()
    with fake_http(handle), pytest.raises(ProviderError, match="API key not valid"):
        run_cu(p)
    assert len(bodies) == 1
    assert p.thinking_level == "low"


# ---------------------------------------------------------------- live


class FakeLiveSession:
    def __init__(self, messages: list[dict]) -> None:
        self.messages = list(messages)

    async def recv_message(self) -> dict:
        if not self.messages:
            raise ProviderError("closed")
        return self.messages.pop(0)


def test_live_error_event_shows_googles_message_redacted():
    backend = GeminiLiveBackend(api_key=KEY)
    backend.session = FakeLiveSession(
        [{"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": f"bad frame from {KEY}"}}]
    )

    async def go():
        return [e async for e in backend.events()]

    events = asyncio.run(go())
    assert events[0].kind == "error"
    assert events[0].text == "INVALID_ARGUMENT: bad frame from [redacted]"


# ------------------------------------------------- OpenRouter (google/gemini-*)

OR_BASE = "https://openrouter.ai/api/v1"


def openrouter(model: str = "google/gemini-3.1-flash-lite"):
    from freefall.providers.openrouter import OpenRouterProvider

    return OpenRouterProvider(model, "sk-or-v1-" + "f" * 64, OR_BASE)


def chunk(content: str | None = None, finish: str | None = None) -> dict:
    delta = {} if content is None else {"content": content}
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def test_openrouter_gemini_reply_uses_the_grid_and_asks_for_no_reasoning():
    handle, bodies = recorder(sse(chunk("click 500 500"), chunk(finish="stop")))
    p = openrouter()
    with fake_http(handle):
        assert run_planner(p) == "click 500 500"
    assert p.coordinate_space == "norm1000"
    assert bodies[0]["model"] == "google/gemini-3.1-flash-lite"
    assert bodies[0]["reasoning"] == {"enabled": False}


@pytest.mark.parametrize(
    "events",
    [
        [chunk(finish="length")],
        [chunk(finish="content_filter")],
        [chunk(""), chunk(finish="stop")],
        [{"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 0}}],
    ],
)
def test_openrouter_empty_reply_yields_nothing_and_is_not_retried(events):
    # The loop ends such a turn itself ("the planner returned no text").
    handle, bodies = recorder(sse(*events))
    with fake_http(handle):
        assert run_planner(openrouter()) == ""
    assert len(bodies) == 1


def test_openrouter_mandatory_reasoning_400_is_retried_once_with_reasoning():
    refused = httpx.Response(
        400,
        json={"error": {"code": 400, "message": "Reasoning is mandatory for this endpoint and cannot be disabled."}},
    )
    handle, bodies = recorder(refused, sse(chunk("click 10 20"), chunk(finish="stop")))
    p = openrouter("google/gemini-3.5-pro")
    with fake_http(handle):
        assert run_planner(p) == "click 10 20"
    assert len(bodies) == 2
    # Main's retry (test_openrouter_reasoning.py): low effort, excluded from the reply.
    assert bodies[0]["reasoning"] == {"enabled": False}
    assert bodies[1]["reasoning"] == {"effort": "low", "exclude": True}
    assert p.reasoning_required  # later turns skip the refused setting


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (400, "google/gemini-9 is not a valid model ID"),
        (401, "No auth credentials found"),
        (402, "Insufficient credits"),
    ],
)
def test_openrouter_other_errors_are_not_retried_and_show_the_message(status, message):
    handle, bodies = recorder(httpx.Response(status, json={"error": {"code": status, "message": message}}))
    p = openrouter()
    with fake_http(handle), pytest.raises(ProviderError) as err:
        run_planner(p)
    assert message in str(err.value) and f"HTTP {status}" in str(err.value)
    assert len(bodies) == 1 and not p.reasoning_required
