"""A failed decision call logs the error type and a scrubbed message only.

The decider's provider error can echo the request: a key in a URL query or
path, a header, or a key of no known shape. None of it reaches the printed
line or the decision_error record. Every value here is synthetic and built at
runtime. Public issue #3203.
"""

import asyncio
from types import SimpleNamespace

import pytest

from freefall.brain.loop import Brain
from freefall.providers.base import ProviderError

ODD = "Qm7xT2vR9k" + "L4pW8nZ3bY6cJ1"  # key-like, no known prefix, not configured
QUERY = "secret" + "key123456"


class Failing:
    name = "fake"

    def __init__(self, exc):
        self.exc = exc

    async def decide(self, questions, *, text, images):
        raise self.exc


def run_decide(exc):
    printed, logged = [], []
    brain = SimpleNamespace(
        decider=Failing(exc),
        print=printed.append,
        _log=lambda kind, **kw: logged.append({"type": kind, **kw}),
    )
    out = asyncio.run(Brain._decide(brain, [SimpleNamespace(name="risk")], text="t"))
    assert out is None
    return printed, logged


CASES = [
    RuntimeError("GET https://api.example.com/v1/models?key=" + QUERY + " failed"),
    RuntimeError("upstream refused credential " + ODD),
    RuntimeError("GET https://api.example.com/v1/keys/" + ODD + "/check: 403"),
    ValueError("bad header {'x-api-key': '" + ODD + "'}"),
    ProviderError("gateway 401: token " + ODD + " is not valid"),
]


@pytest.mark.parametrize("exc", CASES, ids=lambda e: type(e).__name__)
def test_a_key_in_the_decider_error_is_never_logged(exc):
    printed, logged = run_decide(exc)
    rec = [e for e in logged if e["type"] == "decision_error"]
    assert len(rec) == 1
    everything = " ".join(printed) + " " + repr(logged)
    for secret in (ODD, QUERY):
        assert secret not in everything, everything
    assert rec[0]["error_type"] == type(exc).__name__
    assert rec[0]["error"].startswith(type(exc).__name__)
    assert type(exc).__name__ in printed[0]


def test_a_plain_error_stays_readable():
    printed, logged = run_decide(RuntimeError("model gemini-2.5-flash returned 503 Service Unavailable"))
    assert logged[-1]["error"] == "RuntimeError: model gemini-2.5-flash returned 503 Service Unavailable"
    assert printed == ["decide risk failed: RuntimeError: model gemini-2.5-flash returned 503 Service Unavailable"]


def test_a_timeout_names_its_type():
    _, logged = run_decide(TimeoutError())
    assert logged[-1]["error_type"] == "TimeoutError" and logged[-1]["error"] == "TimeoutError"


def test_safe_error_scrubs_before_the_cut():
    from freefall.redact import safe_error

    exc = RuntimeError("x" * 150 + " " + ODD)
    out = safe_error(exc, 160)
    assert len(out) <= 160 and ODD[:6] not in out, out
