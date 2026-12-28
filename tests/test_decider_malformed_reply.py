"""A decider that answers 200 with a body it cannot read fails closed.

The gate treats a backend that could not be reached as a failed decider and
falls back to the offline keyword check. A backend that answered, with
nothing usable, must instead raise MalformedDecision so the gate asks.
Every network peer here is a fake server on 127.0.0.1.
"""

from __future__ import annotations

import asyncio
import threading
from http.server import BaseHTTPRequestHandler

from contextlib import contextmanager
from unittest.mock import patch

import httpx
import pytest
from loopback_http import LoopbackHTTPServer

from freefall.commands import Command, parse_line
from freefall.decide.base import MalformedDecision, Question
from freefall.decide.jev import JevDecider
from freefall.decide.openai_decisions import OpenAIDecisions
from freefall.decide.structured import StructuredDecider, answers
from freefall.providers.base import ProviderError, blip_delay
from freefall.safety.gate import SafetyGate

from brain_host import as_brain_host

RISK = [Question("risk", "predicate", "how risky is this action")]
SECRET = "sk-" + "decider" * 5


class _Reply(BaseHTTPRequestHandler):
    """Answers every POST with `server.body` and 200."""

    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length") or 0))
        body = self.server.body
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    srv = LoopbackHTTPServer(("127.0.0.1", 0), _Reply)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


def url(srv) -> str:
    return f"http://127.0.0.1:{srv.server_address[1]}/v1"


def decide(decider):
    return asyncio.run(decider.decide(RISK))


@pytest.mark.parametrize(
    "body",
    [
        b"<html>502 Bad Gateway</html>",
        b'{"answers": 5}',
        b'["answers"]',
        b'{"ok": true}',
        b"",
    ],
    ids=["not-json", "answers-not-a-list", "body-is-a-list", "no-answers-key", "empty-body"],
)
def test_decisions_api_reply_that_is_not_an_answers_object_is_malformed(server, body):
    server.body = body
    decider = OpenAIDecisions(api_key="k", base_url=url(server))
    with pytest.raises(MalformedDecision) as caught:
        decide(decider)
    # The message never carries the reply body or the URL.
    assert "502" not in str(caught.value)
    assert "127.0.0.1" not in str(caught.value)


@pytest.mark.parametrize("body", [b"<html>502 Bad Gateway</html>", b'{"answers": 5}'])
def test_system_one_reply_that_is_not_an_answers_object_is_malformed(server, body):
    server.body = body
    decider = JevDecider("jev-latest", api_key="k", base_url=url(server))
    with pytest.raises(MalformedDecision):
        decide(decider)


class _Stub:
    """Streams `text` back the way a provider hands a reply over."""

    name = "stub:test"

    def __init__(self, text):
        self.text = text

    async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
        for i in range(0, len(self.text), 8):
            yield self.text[i : i + 8]


@pytest.mark.parametrize(
    "text",
    [
        "I cannot answer that.",
        '{"answers": [{"name": "risk", "type": "predicate", "probability": "high"}]}',
        '{"answers": [{"name": "risk", "type": "predicate", "probability": 4}]}',
        '{"answers": [{"type": "predicate", "probability": 0.1}]}',
        '{"answers": {}}',
    ],
    ids=["not-json", "probability-is-text", "probability-out-of-range", "no-name", "answers-not-a-list"],
)
def test_structured_reply_that_is_not_a_complete_answer_set_is_malformed(text):
    with pytest.raises(MalformedDecision):
        decide(StructuredDecider(_Stub(text)))


def test_a_well_formed_answer_still_parses():
    rows = [{"name": "risk", "type": "predicate", "probability": 0.25}]
    [answer] = answers(RISK, rows, "test", 0.0)
    assert answer.probability == 0.25


def test_the_gate_asks_on_a_malformed_reply_instead_of_using_the_offline_check(server, monkeypatch):
    as_brain_host(monkeypatch, "macos")
    # `key q` is a quit: the offline check scores it 0.0, so a malformed reply
    # read as a failed decider would approve it silently.
    server.body = b"<html>502 Bad Gateway</html>"
    decider = OpenAIDecisions(api_key="k", base_url=url(server))
    gate = SafetyGate(decider=decider, platform="macos")
    score, _ms, backend = asyncio.run(
        gate.risk(Command("key", {"key": "q"}, "key q", 0), None, "task: tidy the desktop")
    )
    assert "malformed reply" in backend, backend
    assert "decider failed" not in backend, backend
    assert score != 0.0


MALFORMED = [
    b"<html>502 Bad Gateway</html>",
    b'{"answers": 5}',
    b'["answers"]',
    b'{"ok": true}',
    b"",
    b'{"answers": [{"name": "risk", "type": "predicate", "probability": "low"}]}',
    b'{"answers": [{"name": "risk", "type": "predicate", "probability": -1}]}',
]


@pytest.mark.parametrize("kind", ["decisions", "system-one"])
@pytest.mark.parametrize("body", MALFORMED)
def test_an_unreadable_reply_makes_the_gate_ask_never_allow(server, monkeypatch, kind, body):
    # A pixel click in a harmless task: the offline check allows it, so the
    # only thing that can make the gate ask here is the malformed reply.
    as_brain_host(monkeypatch, "macos")
    server.body = body
    if kind == "decisions":
        decider = OpenAIDecisions(api_key="k", base_url=url(server))
    else:
        decider = JevDecider("jev-latest", api_key="k", base_url=url(server))
    gate = SafetyGate(decider=decider, platform="macos")
    v = asyncio.run(gate.check(parse_line("click 500 300"), None, "Task: open the weather app"))
    assert v.action == "confirm", (v.action, v.backend)
    assert "malformed reply" in v.backend, v.backend


def test_the_offline_check_alone_allows_that_click(monkeypatch):
    # The control for the test above: with no decider the click is allowed.
    as_brain_host(monkeypatch, "macos")
    gate = SafetyGate(decider=None, platform="macos")
    v = asyncio.run(gate.check(parse_line("click 500 300"), None, "Task: open the weather app"))
    assert v.action == "allow"


def test_an_unreadable_reply_is_denied_when_the_user_does_not_confirm(server, monkeypatch):
    as_brain_host(monkeypatch, "macos")
    server.body = b"not json"

    async def no(cmd, verdict):
        return False

    gate = SafetyGate(OpenAIDecisions(api_key="k", base_url=url(server)), live=True, confirm=no, platform="macos")
    v = asyncio.run(gate.check(parse_line("click 500 300"), None, "Task: open the weather app"))
    assert v.action == "deny"


def _make_hosted_decider(kind: str, base_url: str = "https://decisions-gateway.example/v1"):
    if kind == "decisions":
        return OpenAIDecisions(api_key="k", base_url=base_url)
    if kind == "openrouter-decisions":
        return JevDecider("typesafe/jev-1.14", api_key="k", base_url=base_url, openrouter=True)
    return JevDecider("jev-latest", api_key="k", base_url=base_url)


@contextmanager
def _mock_decider_reply(reply_fn):
    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(reply_fn))
    with (
        patch("freefall.decide.openai_decisions.client", return_value=mock_client),
        patch("freefall.decide.jev.client", return_value=mock_client),
    ):
        try:
            yield
        finally:
            asyncio.run(mock_client.aclose())


@pytest.mark.parametrize("kind", ["decisions", "system-one", "openrouter-decisions"])
def test_http_4xx_rejection_makes_the_gate_ask_never_allow(monkeypatch, kind):
    as_brain_host(monkeypatch, "macos")
    decider = _make_hosted_decider(kind)
    gate = SafetyGate(decider=decider, platform="macos")
    cmd = parse_line("click 500 300")
    state = {"status": 400}

    def reply(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(state["status"], json={"error": {"message": f"rejected input {SECRET}"}})

    with _mock_decider_reply(reply), asyncio.Runner() as runner:
        for status in (400, 401, 403, 404, 413, 422):
            state["status"] = status
            v = runner.run(gate.check(cmd, None, "Task: open the weather app"))
            assert v.action == "confirm", (kind, status, v.action, v.backend)
            assert "malformed reply" in v.backend, (kind, status, v.backend)
            assert "decider failed" not in v.backend


@pytest.mark.parametrize("kind", ["decisions", "system-one", "openrouter-decisions"])
def test_http_4xx_rejection_raises_malformed_decision_without_leaking_url_or_body(kind):
    decider = _make_hosted_decider(kind)
    state = {"status": 400}

    def reply(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(state["status"], json={"error": {"message": f"rejected input {SECRET}"}})

    with _mock_decider_reply(reply), asyncio.Runner() as runner:
        for status in (400, 401, 403, 404, 413, 422):
            state["status"] = status
            with pytest.raises(MalformedDecision) as caught:
                runner.run(decider.decide(RISK))
            text = str(caught.value)
            assert f"HTTP {status}" in text
            # The status stays on the error, so the cause can still be named
            # (a refused key, 401 or 403, is a refused sign-in).
            assert caught.value.status == status
            assert SECRET not in text and "rejected input" not in text
            assert "decisions-gateway.example" not in text


@pytest.mark.parametrize("kind", ["decisions", "system-one", "openrouter-decisions"])
def test_busy_or_down_http_status_remains_a_failed_decider_without_leaking_url(kind):
    decider = _make_hosted_decider(kind)
    state: dict = {"status": 503, "headers": {}}

    def reply(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            state["status"], headers=state["headers"], json={"error": {"message": f"overloaded {SECRET}"}}
        )

    with _mock_decider_reply(reply), asyncio.Runner() as runner:
        for status, extra, expected_delay in ((408, {}, None), (429, {"Retry-After": "3"}, 3.0), (503, {}, 1.0)):
            state["status"] = status
            state["headers"] = extra
            with pytest.raises(ProviderError) as caught:
                runner.run(decider.decide(RISK))
            assert not isinstance(caught.value, MalformedDecision)
            assert caught.value.status == status
            assert blip_delay(caught.value) == expected_delay
            text = str(caught.value)
            assert SECRET not in text and "overloaded" not in text
            assert "decisions-gateway.example" not in text


@pytest.mark.parametrize("kind", ["decisions", "system-one", "openrouter-decisions"])
def test_a_reply_with_no_credit_left_says_so_and_nothing_else(kind):
    # OpenAI answers an account with no credit left with 429 (or 403) and
    # code insufficient_quota; OpenRouter with 402. The error adds a fixed
    # "(no credit left)" so the cause can be named, never the body or URL.
    # A no-credit 429 is a refusal (waiting brings no credit back); a plain
    # 429 stays a busy backend.
    decider = _make_hosted_decider(kind)
    state: dict = {"status": 429, "error": {}}

    def reply(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(state["status"], json={"error": {**state["error"], "message": f"quota {SECRET}"}})

    quota = {"code": "insufficient_quota", "type": "insufficient_quota"}
    cases = (
        (429, quota, MalformedDecision, True),
        (429, {"code": "billing_hard_limit_reached"}, MalformedDecision, True),
        (429, {"type": "insufficient_quota"}, MalformedDecision, True),
        (403, quota, MalformedDecision, True),
        (402, {}, MalformedDecision, True),
        (429, {"code": "rate_limit_exceeded"}, ProviderError, False),
        (429, {"code": ["insufficient_quota"], "type": {"x": 1}}, ProviderError, False),
        (403, {"code": "forbidden"}, MalformedDecision, False),
        (400, {"code": {"nested": True}}, MalformedDecision, False),
        (503, quota, ProviderError, True),
    )
    with _mock_decider_reply(reply), asyncio.Runner() as runner:
        for status, error, kind_of, no_credit in cases:
            state["status"], state["error"] = status, error
            with pytest.raises(kind_of) as caught:
                runner.run(decider.decide(RISK))
            text = str(caught.value)
            assert caught.value.status == status
            assert ("(no credit left)" in text) is no_credit, (status, error, text)
            assert SECRET not in text and "quota" not in text and "decisions-gateway.example" not in text


@pytest.mark.parametrize("kind", ["decisions", "system-one", "openrouter-decisions"])
def test_a_429_with_no_credit_left_makes_the_gate_ask_a_plain_429_falls_back(monkeypatch, kind):
    as_brain_host(monkeypatch, "macos")
    decider = _make_hosted_decider(kind)
    cmd = parse_line("click 500 300")
    state: dict = {"error": {}}

    def reply(_request: httpx.Request) -> httpx.Response:
        body = {"error": {**state["error"], "message": f"quota {SECRET}"}}
        return httpx.Response(429, headers={"Retry-After": "2"}, json=body)

    with _mock_decider_reply(reply), asyncio.Runner() as runner:
        state["error"] = {"code": "insufficient_quota", "type": "insufficient_quota"}
        v = runner.run(SafetyGate(decider=decider, platform="macos").check(cmd, None, "Task: open the weather app"))
        assert v.action == "confirm", (kind, v.action, v.backend)
        assert "malformed reply" in v.backend and "decider failed" not in v.backend
        # A plain rate limit is a busy backend: the offline check, as before.
        state["error"] = {"code": "rate_limit_exceeded"}
        v = runner.run(SafetyGate(decider=decider, platform="macos").check(cmd, None, "Task: open the weather app"))
        assert v.action == "allow" and v.backend == "local (decider failed: ProviderError)", (kind, v.backend)
        for text in (v.reason, v.backend):
            assert SECRET not in text and "decisions-gateway.example" not in text


def test_a_reply_that_is_not_json_is_not_no_credit():
    decider = _make_hosted_decider("decisions")
    with _mock_decider_reply(lambda _r: httpx.Response(429, text="[" * 100_000)):
        with pytest.raises(ProviderError) as caught:
            asyncio.run(decider.decide(RISK))
    assert str(caught.value) == "OpenAI Decisions answered HTTP 429"
