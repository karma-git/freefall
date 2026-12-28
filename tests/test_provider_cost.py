"""The dollars a provider bills for one request, as it reports them.

OpenRouter answers `usage: {include: true}` with `usage.cost` in dollars; the
stream keeps it on `timing.cost_usd` for the activity log. A provider that
does not say leaves it None: the log shows "price unknown", never a guess.
No real provider call: a MockTransport answers.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import httpx
import pytest

from freefall.providers.base import Message
from freefall.providers.openrouter import OpenRouterProvider


def sse(usage: dict) -> httpx.Response:
    events = [{"choices": [{"delta": {"content": "done ok"}}]}, {"choices": [], "usage": usage}]
    body = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def timing_for(usage: dict):
    p = OpenRouterProvider("google/gemini-3.1-flash-lite", "sk-or-test", "https://openrouter.ai/api/v1")
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: sse(usage)))

    async def go():
        async for _ in p.stream([Message("user", "go")], max_tokens=100):
            pass

    with patch("freefall.providers._http.client", return_value=client):
        asyncio.run(go())
    return p.timing


def test_reported_cost_is_kept_with_the_tokens():
    t = timing_for({"prompt_tokens": 1100, "completion_tokens": 140, "cost": 0.000412})
    assert (t.input_tokens, t.output_tokens) == (1100, 140)
    assert t.cost_usd == pytest.approx(0.000412)


def test_zero_cost_is_a_real_answer():
    assert timing_for({"prompt_tokens": 10, "completion_tokens": 1, "cost": 0}).cost_usd == 0.0


@pytest.mark.parametrize("cost", [None, "0.01", -1, True])
def test_missing_or_bad_cost_stays_unknown(cost):
    usage = {"prompt_tokens": 10, "completion_tokens": 1}
    if cost is not None:
        usage["cost"] = cost
    assert timing_for(usage).cost_usd is None
