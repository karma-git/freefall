"""The activity log's record of each model request (`model.call`).

Only an app that asks (`activity.log`) gets it: shipped Windows and Linux
clients end their session on an event they do not know. It carries counts and
names only, and its cmd_ids match the commands the client was sent, one to
one. Instant commands call no model, so they log no call. No TCP, no model,
no OS input: real WebSocket frames to a dry-run session.
"""

import asyncio
import json
from contextlib import asynccontextmanager
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from ws_test_server import APP_OWNER_TOKEN, owner_fields, socket_dir, ws_connection

from freefall import activity
from freefall.config import Config
from freefall.providers.fake import FakeProvider
from freefall.server import Hub
from freefall.server.session import HEADER
from test_protocol_spec import envelope, errors


def frame(seq=17):
    buf = BytesIO()
    Image.new("RGB", (128, 96), "white").save(buf, "JPEG")
    return HEADER.pack(1, 0.5, seq) + buf.getvalue()


async def send(ws, kind, **data):
    await ws.send(json.dumps(dict(type=kind, data=data)))


async def recv(ws):
    event = json.loads(await ws.recv())
    return event["type"], event["data"]


@asynccontextmanager
async def client(capabilities=("activity.log",)):
    hub = Hub(Config(provider="fake", decider="fake", stt="fake:search"), owner_token=APP_OWNER_TOKEN)
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await send(
                ws,
                "session.create",
                mode="dry-run",
                modes=["dry-run"],
                capabilities=list(capabilities),
                **owner_fields(APP_OWNER_TOKEN),
            )
            while (await recv(ws))[0] != "session.created":
                pass
            await ws.send(frame())
            await send(ws, "media.frame.meta", seq=17, display=7)
            s = next(iter(hub.sessions))
            await s.ring.wait_first()
            yield ws, s


def planner(monkeypatch, *replies, tokens=(1100, 140), cost=None):
    """A planner whose turn n writes replies[n], with the usage a provider reports."""
    turns = iter(replies)

    class Planner(FakeProvider):
        async def stream(self, *a, **kw):
            self.timing = SimpleNamespace(
                input_tokens=tokens[0],
                output_tokens=tokens[1],
                cost_usd=cost,
                first_token_at=None,
                request_start=0.0,
                headers_at=None,
                truncated=False,
            )
            for chunk in next(turns, "done ok\n"):
                await asyncio.sleep(0.005)
                yield chunk

    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner())


async def run_task(ws, text="Press tab twice"):
    await send(ws, "input.text.append", text=text)
    seen = []
    async with asyncio.timeout(5):
        while True:
            kind, data = await recv(ws)
            seen.append((kind, data))
            if kind == "computer.commands":
                await send(
                    ws,
                    "computer.command.results",
                    results=[dict(cmd_id=c["cmd_id"], at=1, ok=True) for c in data["cmds"]],
                )
            if kind == "task.updated" and data.get("state") in ("done", "stopped"):
                # model.call follows the turn's dispatch; let the last one arrive.
                with_tail = await asyncio.wait_for(drain(ws), 1)
                return seen + with_tail


async def drain(ws):
    out = []
    try:
        while True:
            out.append(await asyncio.wait_for(recv(ws), 0.2))
    except asyncio.TimeoutError:
        return out


def test_each_planner_request_is_logged_with_the_commands_it_sent(monkeypatch):
    planner(monkeypatch, "press tab\npress tab\n", "done ok\n", cost=0.000412)

    async def run():
        async with client() as (ws, _):
            return await run_task(ws)

    seen = asyncio.run(run())
    calls = [d for k, d in seen if k == "model.call"]
    sent = [c["cmd_id"] for k, d in seen if k == "computer.commands" for c in d["cmds"]]
    assert len(calls) >= 1
    # One to one: every command sent comes from exactly one logged request.
    logged = [i for c in calls for i in c["cmd_ids"]]
    assert sorted(logged) == sorted(sent) and len(set(logged)) == len(logged)
    first = calls[0]
    assert first["source"] == "planner" and first["provider"] == "fake"
    assert first["images"] >= 1  # the screenshot went with it
    assert (first["input_tokens"], first["output_tokens"]) == (1100, 140)
    assert first["usd"] == pytest.approx(0.000412) and first["billing"] == "reported"
    assert isinstance(first["task_id"], str)
    for c in calls:
        assert not errors(envelope("model.call", c)), errors(envelope("model.call", c))
        # Counts and names only: no prompt, reply or screen text fits in 64 characters.
        strings = [v for v in c.values() if isinstance(v, str)] + c["cmd_ids"]
        assert all(len(v) <= activity.MAX_TEXT for v in strings)


def test_a_client_that_did_not_ask_gets_no_model_call(monkeypatch):
    planner(monkeypatch, "press tab\n", "done ok\n")

    async def run():
        async with client(capabilities=()) as (ws, _):
            return await run_task(ws)

    assert not [k for k, _ in asyncio.run(run()) if k == "model.call"]


def test_an_instant_command_logs_no_model_call(monkeypatch):
    planner(monkeypatch, "press tab\n")  # would be logged if the planner ran

    async def run():
        async with client() as (ws, _):
            return await run_task(ws, text="next tab")

    seen = asyncio.run(run())
    assert [d["line"] for k, d in seen if k == "computer.commands" for d in d["cmds"]] == ["press control+tab"]
    assert not [k for k, _ in seen if k == "model.call"]


# ------------------------------------------------------------------ the record


def timing(**kw):
    return SimpleNamespace(**{"input_tokens": 10, "output_tokens": 2, "cost_usd": None, **kw})


@pytest.mark.parametrize(
    "name, cost, usd, billing",
    [
        ("openrouter:google/gemini-3.1-flash-lite", 0.0021, 0.0021, "reported"),
        ("openrouter:google/gemini-3.1-flash-lite", 0, 0.0, "reported"),
        ("ollama:qwen2.5vl:7b", None, 0.0, "local"),
        ("lmstudio:qwen2.5-vl-7b", None, 0.0, "local"),
        ("fake:scripted", None, 0.0, "fake"),
        ("chatgpt:default", None, None, "plan"),
        ("anthropic:claude-sonnet-5-6", None, None, "unknown"),  # never a guess
        ("openai:gpt-5.5", -1, None, "unknown"),
    ],
)
def test_dollars_are_the_providers_own_or_free_or_unknown(name, cost, usd, billing):
    r = activity.model_call(source="planner", provider_name=name, timing=timing(cost_usd=cost), images=1)
    assert (r["usd"], r["billing"]) == (usd, billing)


def test_record_is_counts_and_short_names_only():
    r = activity.model_call(
        source="planner",
        provider_name="openrouter:" + "x" * 300,
        timing=None,
        images=2,
        task_id=7,
        turn=3,
        cmd_ids=["c" * 100],
    )
    assert r["model"] == "x" * activity.MAX_TEXT and r["cmd_ids"] == ["c" * activity.MAX_TEXT]
    assert (r["input_tokens"], r["output_tokens"], r["usd"], r["billing"]) == (None, None, None, "unknown")
    assert r["task_id"] == "7" and r["images"] == 2
    assert set(r) == {
        "task_id",
        "source",
        "provider",
        "model",
        "turn",
        "images",
        "input_tokens",
        "output_tokens",
        "usd",
        "billing",
        "cmd_ids",
    }
    with pytest.raises(ValueError):
        activity.model_call(source="planner-ish", provider_name="fake:x", timing=None, images=0)
