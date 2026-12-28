"""No TCP, external services or real OS input. Exercise actual WebSocket frames."""

import asyncio
import json
import tomllib
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from mcp.shared.memory import create_connected_server_and_client_session

from brain_host import as_brain_host
from ws_test_server import APP_OWNER_TOKEN, owner_fields, socket_dir, ws_connection

from freefall import __version__
from freefall.config import Config
from freefall.mcp import build
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.server import Hub
from freefall.server.session import HEADER, Session
from freefall.server.dispatch import WireGate, WireSink, stale
from freefall.commands import parse_line

# Use a shortcut that triggers the real platform's confirmation rule.
# A Mac delete shortcut the gate always asks about; the tests using it run as a
# Mac brain (brain_host.as_brain_host), on every runner.
DELETE = "press cmd+delete"


def frame(seq=17, color="white", size=(128, 96)):
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return HEADER.pack(1, 0.5, seq) + buf.getvalue()


async def send(ws, kind, **data):
    await ws.send(json.dumps(dict(type=kind, data=data)))


async def until(ws, kind, **fields):
    async with asyncio.timeout(3):
        while True:
            event = json.loads(await ws.recv())
            assert event["session"] and event["id"] and event["ts"] >= 0
            data = event["data"]
            if event["type"] == kind and fields.items() <= data.items():
                return data
            assert event["type"] != "computer.commands", event


@asynccontextmanager
async def client(mode="dry-run", **create):
    """A session from the app that started the brain (it proves the owner
    token); owner_token=None: any client of a brain started by hand (no
    owner token), which serves every local client."""
    token = create.pop("owner_token", APP_OWNER_TOKEN)
    hub = Hub(
        Config(provider="fake", decider="fake", stt="fake:search"),
        owner_token=None if token is None else APP_OWNER_TOKEN,
    )
    if token is not None:
        create.update(owner_fields(token))
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await send(
                ws,
                "session.create",
                mode=mode,
                modes=["dry-run", "background", "drive"],
                **create,
            )
            created = await until(ws, "session.created")
            assert created["brain"] == f"freefall/{__version__}", created
            await until(ws, "computer.label.updated", label="Listening")
            await ws.send(frame())
            await send(ws, "media.frame.meta", seq=17, display=7)
            s = next(iter(hub.sessions))
            await s.ring.wait_first()
            yield ws, s


async def ack(ws, c, ok=True):
    await send(
        ws,
        "computer.command.results",
        results=[dict(cmd_id=c["cmd_id"], at=1, ok=ok, error="" if ok else "stale_target")],
    )


def test_session_created_names_the_installed_brain_version():
    """Public #3440: the greeting said freefall/0.2 whatever brain ran, so a
    stale brain after an update looked like the new one. It names the
    version in pyproject.toml, the one freefall --version prints."""
    project = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))

    async def run():
        hub = Hub(Config(provider="fake", decider="fake", stt="fake:search"))
        with socket_dir() as tmp:
            async with ws_connection(hub.websocket, tmp + "/ws") as ws:
                await send(ws, "session.create", mode="dry-run", modes=["dry-run"])
                return await until(ws, "session.created")

    created = asyncio.run(run())
    assert created["brain"] == "freefall/" + project["project"]["version"], created


@pytest.mark.usefixtures("unnamed_points_run")
def test_streaming_and_audio(monkeypatch):
    ready = asyncio.Event()

    class Planner(FakeProvider):
        async def stream(self, *a, **kw):
            yield "click 4"
            yield " 6\n"
            await ready.wait()
            yield 'done "ok"'

    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner())

    async def run():
        async with client() as (ws, s):
            # Not silence: the brain skips transcribing a silent recording.
            await ws.send(HEADER.pack(2, 0, 1) + b"\x00\x10\x00\xf0" * 40)
            await send(ws, "input.audio.end")
            await until(ws, "task.updated", title="search")
            await until(ws, "computer.safety.started")
            await until(ws, "computer.safety.finished", outcome="allow")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["seq"] == 17 and c["target"] == dict(x=4, y=6, display=7)
            await ack(ws, c)
            assert (await until(ws, "clock.report"))["disp"] >= 0
            ready.set()
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            await until(ws, "task.updated", state="done")

    asyncio.run(run())


def test_nack_stops_pending_and_requires_fresh_frame():
    async def run():
        async with client() as (ws, s):
            await send(ws, "input.text.append", text="test")
            await until(ws, "computer.commands")
            await send(ws, "computer.input.nack", scope="user-input", cmd_ids=[])
            await until(ws, "computer.label.updated", label="Paused")
            await until(ws, "task.updated", state="stopped")
            assert not s.pending and s.job.done()
            await send(ws, "input.text.append", text="retry")
            await until(ws, "computer.label.updated", label="Thinking")
            # The ring stamps frames with SessionClock.now(), which on Windows
            # only ticks every ~15.6 ms: wait one tick so this frame is newer.
            await asyncio.sleep(0.02)
            await ws.send(frame(18))
            assert (await until(ws, "computer.commands"))["cmds"][0]["seq"] == 18

    asyncio.run(run())


def test_held_modifier_runs_without_confirmation_but_delete_asks(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("background") as (ws, s):
            # Holding keys is not irreversible: no prompt (a prompt would
            # stall here until the 3 s timeout).
            lines = ["hold cmd", "press t", "release cmd"]  # cmd+t: cmd+q would ask (it quits)
            work = asyncio.create_task(s.call("act", lines=lines))
            for line in lines:
                command = (await until(ws, "computer.commands"))["cmds"][0]
                assert command["line"] == line
                await ack(ws, command)
            assert all("denied" not in r for r in await work)
            assert not s.held
            # Deleting still asks, and a no is a no.
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            q = await until(ws, "confirm.request")
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            assert "denied" in (await work)[-1]

    asyncio.run(run())


def test_confirmations_off_never_asks():
    async def run():
        async with client("background", confirmations=False) as (ws, s):
            assert s.confirmations is False and s.capture_mode == "screen"
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            command = (await until(ws, "computer.commands"))["cmds"][0]
            assert command["line"] == DELETE
            await ack(ws, command)
            assert (await work) == [f"{DELETE} (ok)"]

    asyncio.run(run())


def test_consent_confirmation_and_revocation(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client() as (ws, s):
            with pytest.raises(ValueError):
                await s.call("set_mode", mode="drive")
            await send(ws, "client.state", drive_consent=True)
            await send(ws, "bad")
            await until(ws, "error")
            await s.call("set_mode", mode="drive")
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            q = await until(ws, "confirm.request")
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            assert "denied" in (await work)[0]
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            await until(ws, "confirm.request")
            await send(ws, "client.state", drive_consent=False)
            with pytest.raises(ValueError):
                await work
            await until(ws, "computer.label.updated", label="Paused")
            assert not s.pending

    asyncio.run(run())


def test_drive_consent_omitted_from_planner_hints():
    async def run():
        async with client() as (ws, s):
            await send(ws, "client.state", drive_consent=False, frontmost_app="Notes")
            await asyncio.sleep(0.05)
            hints = "\n".join(s.brain(planning=False).hints)
            assert "drive_consent" not in hints
            assert "Notes" in hints

    asyncio.run(run())


def test_stale_replans(monkeypatch):
    planner = FakeProvider(script=["click 2 3\npress space\n", 'done "new"'])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def run():
        async with client() as (ws, s):
            await send(ws, "input.text.append", text="test")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await ws.send(frame(18, "red"))
            await ack(ws, c, False)
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["seq"] == 18 and c["line"] == 'done "new"'
            await ack(ws, c)
            await until(ws, "task.updated", state="done")

    asyncio.run(run())


def test_wire_gate_honors_risk_check_off_in_dry_run_only():
    decider = FakeDecider({"risk": 4})
    s = Session(Config(decider="fake", risk_check="off"))
    try:
        s.cmd_id = "c_test"
        assert s.mode == "dry-run"
        gate = WireGate(s, decider)
        assert gate.mode == "off"
        verdict = asyncio.run(gate.check(parse_line('type "hello"')))
        assert verdict.action == "allow" and decider.calls == []
    finally:
        s.tasks.close()


@pytest.mark.parametrize("mode", ["background", "drive"])
def test_wire_gate_still_asks_in_live_modes_with_risk_check_off(mode):
    # A config file must not turn off the send/delete/pay confirmation when input is real.
    decider = FakeDecider({"risk": 4})
    s = Session(Config(decider="fake", risk_check="off"))
    try:
        s.cmd_id = "c_test"
        s.mode = mode
        gate = WireGate(s, decider)
        assert gate.mode == "mutating" and gate.live
        asked = []

        async def confirm(cmd, verdict):
            asked.append(cmd.raw)
            return False

        gate.confirm = confirm
        verdict = asyncio.run(gate.check(parse_line("click 10 10")))
        assert decider.calls and asked == ["click 10 10"]
        assert verdict.action == "deny" and "not confirmed" in verdict.reason
    finally:
        s.tasks.close()


@pytest.mark.parametrize(
    "size, meta",
    [
        ((160, 96), {}),
        ((128, 80), {}),
        ((128, 96), {"display": 2}),
        ((128, 96), {"scale": 2}),
        ((128, 96), {"region": [300, 40, 128, 96]}),
        ((128, 96), {"region": [0, 0, 256, 192]}),
        ((128, 96), {"region": None}),
    ],
)
def test_pointer_geometry_has_no_grace_period(size, meta):
    s = Session(Config())
    try:
        s.media(frame())
        old = s.ring.newest()
        old.meta.update(scale=1, region=[0, 0, 128, 96])
        s.media(frame(18, size=size))
        latest = s.ring.newest()
        latest.meta.update({**old.meta, **meta})
        for age in (0.1, 2):
            assert stale(parse_line("drag 5 5 10 10"), old, latest, old.t + age)
            assert not stale(parse_line("press enter"), old, latest, old.t + age)
    finally:
        s.tasks.close()


@pytest.mark.parametrize("pending", [17, 18])
@pytest.mark.parametrize("outcome", ["same", "moved", "missing", "superseded"])
def test_pointer_waits_for_matching_frame_metadata(pending, outcome):
    async def run():
        s = Session(Config(decider="fake"), ws=AsyncMock())
        s.cmd_id = "test"
        s.request = AsyncMock(return_value={"ok": True})

        async def meta(seq, left=20):
            data = dict(seq=seq, display=7, scale=1, region=[left, 0, 128, 96])
            await s.receive(json.dumps(dict(type="media.frame.meta", data=data)))

        try:
            s.media(frame(17))
            old = s.ring.newest()
            s.media(frame(18))
            await meta(18 if pending == 17 else 17)
            job = asyncio.create_task(WireSink(s).execute(parse_line("click 5 5"), old))
            await asyncio.sleep(0)  # dispatch between the JPEG and its metadata
            s.request.assert_not_awaited()
            if outcome == "superseded":
                s.media(frame(19))
                await meta(19, 400)
            if outcome != "missing":
                await meta(pending, 400 if outcome == "moved" else 20)
            result = await job
            if outcome == "same":
                assert result.error is None
                s.request.assert_awaited_once()
                cmd = s.request.await_args.kwargs["cmds"][0]
                assert cmd["frame_seq"] == 17 and cmd["target"]["display"] == 7
            else:
                assert result.error == "stale_target"
                s.request.assert_not_awaited()
        finally:
            await s.close()

    asyncio.run(run())


def test_pointer_from_a_client_without_frame_metadata_does_not_wait():
    """Older clients send only JPEGs: nothing to wait for, the pixel check stands."""

    async def run():
        s = Session(Config(decider="fake"), ws=AsyncMock())
        s.cmd_id = "test"
        s.request = AsyncMock(return_value={"ok": True})
        s.wait_for_frame_meta = AsyncMock(return_value=False)
        try:
            s.media(frame(17))
            old = s.ring.newest()
            s.media(frame(18))
            result = await WireSink(s).execute(parse_line("click 5 5"), old)
            assert result.error is None
            s.wait_for_frame_meta.assert_not_awaited()
            assert s.request.await_args.kwargs["cmds"][0]["frame_seq"] == 17
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["match", "stop", "missing"])
def test_instant_click_waits_for_the_crop_before_mapping_the_pointer(outcome):
    async def run():
        s = Session(Config(decider="fake"), ws=AsyncMock())
        s.request = AsyncMock(return_value={"ok": True})
        try:
            display = dict(id=7, origin=[0, 0], width_pt=1280, height_pt=960)
            await s.create(dict(mode="dry-run", modes=["dry-run"], target_app="Fixture", displays=[display]))
            s.media(frame(17))
            click = dict(text="click", pointer=dict(x=405, y=5))
            await s.receive(json.dumps(dict(type="input.text.append", data=click)))
            await asyncio.sleep(0)
            s.request.assert_not_awaited()
            if outcome == "stop":
                await s.stop()
                assert s.job.cancelled()
            elif outcome == "missing":
                await asyncio.wait_for(s.job, 1)
            else:
                # A rejected follow-up must not change which point is mapped.
                other = dict(text="click", pointer=dict(x=415, y=8))
                with pytest.raises(ValueError, match="busy"):
                    await s.receive(json.dumps(dict(type="input.text.append", data=other)))
            data = dict(seq=17, display=7, scale=1, region=[400, 0, 128, 96])
            await s.receive(json.dumps(dict(type="media.frame.meta", data=data)))
            if outcome != "match":
                s.request.assert_not_awaited()
                return
            await s.job
            s.request.assert_awaited_once()
            assert s.request.await_args.kwargs["cmds"][0]["line"] == "click 5 5"
        finally:
            await s.close()

    asyncio.run(run())


def test_instant_click_rejects_a_crop_that_moves_during_task_update():
    async def run():
        s = Session(Config(decider="fake"), ws=AsyncMock())
        s.request = AsyncMock(return_value={"ok": True})

        async def capture(seq, x):
            s.media(frame(seq))
            data = dict(seq=seq, display=7, scale=1, region=[x, 0, 128, 96])
            await s.receive(json.dumps(dict(type="media.frame.meta", data=data)))

        async def click(x):
            data = dict(text="click", pointer=dict(x=x, y=5))
            await s.receive(json.dumps(dict(type="input.text.append", data=data)))
            await s.job

        async def publish():
            if s.current:
                # Same JPEG, first after moving, then at the same position.
                await capture(s.ring.seq + 1, 400)

        s.publish_tasks = publish
        try:
            await capture(17, 20)
            await click(25)
            s.request.assert_not_awaited()
            assert (await s.call("tasks"))[0]["state"] == "stopped"
            events = [json.loads(call.args[0]) for call in s.ws.send.await_args_list]
            error = next(e["data"] for e in events if e["type"] == "error")
            assert error["code"] == "instant" and "screen changed" in error["message"]
            await click(405)
            s.request.assert_awaited_once()
            cmd = s.request.await_args.kwargs["cmds"][0]
            assert cmd["frame_seq"] == 18 and cmd["line"] == "click 5 5"
        finally:
            s.tasks.close()

    asyncio.run(run())


def test_region_freshness():
    s = Session(Config())
    s.media(frame())
    old = s.ring.newest()
    cmd = parse_line("click 5 5")
    s.media(frame(18))
    assert not stale(cmd, old, s.ring.newest(), old.t + 2)
    s.media(frame(19, "red"))
    assert not stale(cmd, old, s.ring.newest(), old.t + 1)
    assert stale(cmd, old, s.ring.newest(), old.t + 2)
    s.tasks.close()


def test_brain_rejects_browser_origins_and_bad_handshakes(monkeypatch):
    from pathlib import Path
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve as listen
    from websockets.exceptions import InvalidStatus, ConnectionClosedError
    from freefall import server

    async def run():
        ready = asyncio.get_running_loop().create_future()

        @asynccontextmanager
        async def capture_port(*args, **kwargs):
            async with listen(*args, **kwargs) as listener:
                ready.set_result(listener.sockets[0].getsockname()[1])
                yield listener

        monkeypatch.setattr(server, "listen", capture_port)
        monkeypatch.setattr(server, "socket_path", lambda port: Path(directory) / "test.sock")
        task = asyncio.create_task(server.serve("127.0.0.1", 0, Config()))
        try:
            uri = f"ws://127.0.0.1:{await asyncio.wait_for(ready, 5)}/v1/session"
            with pytest.raises(InvalidStatus) as error:
                await connect(uri, origin="https://example.invalid", proxy=None)
            assert error.value.response.status_code == 403
            for bad in (b"{}", '{"type":"session.create","data":null}', "[" * 2000):
                async with connect(uri, proxy=None) as ws:
                    await ws.send(bad)
                    with pytest.raises(ConnectionClosedError):
                        await ws.recv()
                    assert ws.close_code == 1008
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    with socket_dir() as directory:
        asyncio.run(run())


def test_http_auth(monkeypatch):
    import httpx
    import secrets

    monkeypatch.delenv("FREEFALL_MCP_TOKEN", raising=False)
    with pytest.raises(ValueError, match="FREEFALL_MCP_TOKEN"):
        build(http=True).streamable_http_app()
    token = secrets.token_hex(32)
    monkeypatch.setenv("FREEFALL_MCP_TOKEN", token)

    async def run():
        app = build(http=True).streamable_http_app()
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8766") as c,
        ):
            auth = ("Authorization", "Bearer " + token)
            for headers in ([], [("Authorization", "Bearer wrong")], [auth, auth]):
                assert (await c.post("/mcp", headers=headers)).status_code == 401
            response = await c.post(
                "/mcp",
                headers=[auth, ("Accept", "application/json, text/event-stream")],
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert response.status_code == 200 and "freefall_observe" in response.text

    asyncio.run(run())


def test_sdk_tools():
    async def run():
        async with (
            client() as (ws, s),
            create_connected_server_and_client_session(build(s)) as c,
        ):
            tools = (await c.list_tools()).tools
            assert len(tools) == 9 and all(t.description and t.inputSchema for t in tools)
            assert (await c.call_tool("freefall_observe", {})).content[1].mimeType == "image/jpeg"
            assert (await c.call_tool("freefall_set_mode", {"mode": "drive"})).isError
            q = dict(name="ok", kind="predicate", instructions="Ready?")
            assert "probability" in (await c.call_tool("freefall_decide", {"questions": [q]})).content[0].text
            assert "denied" in (await c.call_tool("freefall_act", {"lines": ['type "sudo test"']})).content[0].text
            assert (await c.call_tool("freefall_act", {"lines": ["click 500 500"]})).isError
            result = await c.call_tool("freefall_run_task", {"text": "hello"})
            key = json.loads(result.content[0].text)["task_id"]
            await until(ws, "computer.commands")
            assert not (await c.call_tool("freefall_stop", {})).isError
            assert "stopped" in (await c.call_tool("freefall_task_status", {"id": key})).content[0].text
            assert "hello" in (await c.call_tool("freefall_tasks", {})).content[0].text

    asyncio.run(run())


def test_local_observe_uses_capture_settings(monkeypatch):
    from base64 import b64decode

    from freefall.capture.capturer import Capturer
    from freefall.capture.gate import downscale
    from freefall.types import DisplayGeometry

    screen = Image.new("RGB", (128, 96), "white")
    display = DisplayGeometry(1, 0, 0, 128, 96, 1)

    class Backend:
        name = "synthetic"

        def grab(self, display, max_edge):
            return downscale(screen, max_edge)

    def capture_one(self):
        self.capture_once()
        return self

    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda _: display)
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda *_: Backend())
    monkeypatch.setattr(Capturer, "start", capture_one)

    async def run():
        cfg = Config(
            fps=1.0,
            max_edge=64,
            jpeg_quality=50,
            change_threshold=4.0,
            heartbeat_s=5.0,
        )
        session = Session(cfg)
        async with create_connected_server_and_client_session(build(session)) as client:
            result = await client.call_tool("freefall_observe", {})
        assert not result.isError
        with Image.open(BytesIO(b64decode(result.content[1].data))) as image:
            assert image.size == (64, 48)
        assert session.capture.fps == cfg.fps
        assert session.capture.jpeg_quality == cfg.jpeg_quality
        assert session.capture.gate.threshold == cfg.change_threshold
        assert session.capture.gate.heartbeat_s == cfg.heartbeat_s

    asyncio.run(run())


def test_fallback_starts_capture_and_simulates(monkeypatch, tmp_path):
    from freefall.mcp import Bridge
    from freefall.capture.capturer import Capturer
    from freefall.types import DisplayGeometry, Frame

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("freefall.mcp.socket_path", lambda _: "unused")
    monkeypatch.setattr("freefall.mcp.load_config", lambda: Config(provider="fake", decider="fake"))
    display = DisplayGeometry(1, 0, 0, 128, 96, 1)
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda _: display)
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda *_: None)

    def fake_start(self):
        self.ring.push(Frame(frame()[13:], 128, 96, 0, display=display))
        return self

    monkeypatch.setattr(Capturer, "start", fake_start)

    async def run():
        bridge = Bridge()
        try:
            assert (await bridge.call("observe"))["mode"] == "dry-run"
            assert "simulated" in (await bridge.call("act", lines=["click 2 3"]))[0]
            for mode in ("background", "drive"):
                with pytest.raises(ValueError):
                    await bridge.call("set_mode", mode=mode)
        finally:
            await bridge.close()

    asyncio.run(run())


def test_confirmation_approval_and_task_events(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    # A background task needs a non-scripted planner (fake: runs in dry-run only),
    # so stand one in under a real-looking spec.
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: FakeProvider())
    monkeypatch.setenv(
        "OPENROUTER_API_KEY", "test-key"
    )  # stand-in planner: no real key, but a task's start checks that one is set (missing_key)

    async def run():
        async with client("background") as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            work = asyncio.create_task(s.call("act", lines=[DELETE]))
            q = await until(ws, "confirm.request")
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=True)
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["mode"] == "background" and c["frame_seq"] == 17
            await ack(ws, c)
            assert (await work) == [f"{DELETE} (ok)"]
            task = s.tasks.add("one")
            await send(ws, "task.dismiss", task_id=task.id)
            await until(ws, "task.updated", state="stopped")
            await send(ws, "task.activate", task_id=task.id)
            await until(ws, "task.updated", state="active")
            await until(ws, "computer.commands")
            await send(ws, "task.finish", task_id=task.id)
            await until(ws, "task.updated", state="done")

    asyncio.run(run())


def test_malformed_media_does_not_end_session():
    async def run():
        async with client() as (ws, s):
            for bad in (
                b"bad",
                HEADER.pack(1, float("nan"), 18) + frame(18)[HEADER.size :],
                '{"type":"client.state","data":{"held":null}}',
                '{"type":"client.state","data":[]}',
                "[" * 2000 + "]" * 2000,
                frame(16),
                HEADER.pack(2, 1, 2) + b"x",
                HEADER.pack(1, 1, 18) + b"bad",
            ):
                await ws.send(bad)
                await until(ws, "error", code="bad_event")
            await ws.send(frame(18))
            await send(ws, "input.text.append", text="continue")
            assert (await until(ws, "computer.commands"))["cmds"][0]["seq"] == 18

    asyncio.run(run())


def test_inspect_overlay_and_say():
    async def run():
        async with client() as (ws, s):
            result = asyncio.create_task(s.call("act", lines=["inspect 1 2 30 40", 'say "look"']))
            ink = await until(ws, "ink.draw", shape="rect")
            assert ink["params"]["w"] == 30
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            await until(ws, "say", text="look")
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            assert len(await result) == 2

    asyncio.run(run())


def test_port_probes_do_not_log_handshake_tracebacks(monkeypatch):
    """The app checks the port with a bare connect-and-close; plain HTTP
    clients send Connection: close. Neither is worth a traceback in
    brain.log. A malformed request still is."""
    import logging
    from pathlib import Path
    from websockets.asyncio.server import serve as listen
    from freefall import server

    records: list[logging.LogRecord] = []

    class Keep(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = Keep()
    log = server.ws_logger()
    log.addHandler(handler)

    async def run():
        ready = asyncio.get_running_loop().create_future()

        @asynccontextmanager
        async def capture_port(*args, **kwargs):
            async with listen(*args, **kwargs) as listener:
                ready.set_result(listener.sockets[0].getsockname()[1])
                yield listener

        monkeypatch.setattr(server, "listen", capture_port)
        monkeypatch.setattr(server, "socket_path", lambda port: Path(directory) / "test.sock")
        task = asyncio.create_task(server.serve("127.0.0.1", 0, Config()))
        try:
            port = await asyncio.wait_for(ready, 5)

            async def send(data: bytes) -> None:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                if data:
                    writer.write(data)
                    await writer.drain()
                    await reader.read(100)
                writer.close()
                await writer.wait_closed()

            await send(b"")  # BrainProcess.listening: connect, close
            await send(b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            await asyncio.sleep(0.2)
            assert [r.getMessage() for r in records] == []
            await send(b"NOT HTTP\r\n\r\n")  # a broken client, not a probe
            for _ in range(50):
                if records:
                    break
                await asyncio.sleep(0.02)
            assert [r.getMessage() for r in records] == ["opening handshake failed"]
            assert records[0].exc_info is not None
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    try:
        with socket_dir() as directory:
            asyncio.run(run())
    finally:
        log.removeHandler(handler)


@pytest.mark.parametrize(
    "stt, label",
    [
        ("openai:gpt-4o-mini-transcribe", "OpenAI"),
        ("groq:whisper-large-v3-turbo", "Groq"),
        ("gemini:gemini-3.5-flash-lite", "Gemini"),
        ("deepseek:asr", "DeepSeek"),
    ],
)
def test_missing_speech_key_names_the_configured_vendor(monkeypatch, stt, label):
    async def run():
        async with client() as (ws, s):
            s.cfg.stt = stt
            monkeypatch.setattr(Config, "api_key", lambda self, vendor: None)
            # Not silence: the brain never transcribes a silent recording.
            await ws.send(HEADER.pack(2, 0, 1) + b"\x00\x10\x00\xf0" * 40)
            await send(ws, "input.audio.end")
            message = (await until(ws, "error", code="audio"))["message"]
            assert label in message and message.endswith("See Settings.") and len(message) <= 40

    asyncio.run(run())


def test_failed_transcription_is_logged_with_keys_scrubbed(monkeypatch, capsys):
    """The app shows a short line (it fits the overlay); the full reason must
    reach brain.log (the brain's stderr), without the key."""
    from freefall.audio import stt as stt_mod

    secret = "sk-test-" + "9" * 24

    class Failing:
        name = "openai:gpt-4o-mini-transcribe"

        async def transcribe(self, pcm, rate):
            raise RuntimeError(f"STT HTTP 500: upstream echoed {secret}")

    monkeypatch.setattr(stt_mod, "make_stt", lambda *_a, **_k: Failing())
    monkeypatch.setattr("freefall.server.session.make_stt", lambda *_a, **_k: Failing())
    monkeypatch.setenv("OPENAI_API_KEY", secret)

    async def run():
        async with client() as (ws, s):
            await ws.send(HEADER.pack(2, 0, 1) + b"\x00\x10\x00\xf0" * 40)
            await send(ws, "input.audio.end")
            message = (await until(ws, "error", code="audio"))["message"]
            assert message == "Transcription failed (HTTP 500)." and secret not in message

    asyncio.run(run())
    err = capsys.readouterr().err
    assert "push to talk: Transcription failed (HTTP 500). RuntimeError: STT HTTP 500" in err
    assert secret not in err


def test_push_to_talk_over_the_cap_says_so_and_sends_nothing(monkeypatch):
    """Past 120 s (DeepSeek's cap, and the most the brain keeps) push to talk
    used to answer every extra chunk with "Invalid event or busy session".
    Now the rest is dropped quietly, the end says so plainly, and no audio
    leaves the Mac."""
    from freefall.audio import stt as stt_mod

    sent = []
    monkeypatch.setattr(stt_mod, "client", lambda *_a, **_k: sent.append(1))  # any request would land here

    async def run():
        async with client() as (ws, s):
            s.cfg.stt = "deepseek:asr"
            monkeypatch.setattr(Config, "api_key", lambda self, vendor: "test-key" if vendor == "deepseek" else None)
            # 121 s at 24 kHz, 16-bit mono: audible, sent in chunks like the app does.
            chunk = b"\x00\x10\x00\xf0" * 12000  # 1 s
            for i in range(121):
                await ws.send(HEADER.pack(2, i * 1000, i + 1) + chunk)
            await send(ws, "input.audio.end")
            message = (await until(ws, "error", code="audio"))["message"]
            assert message == "Over 120 s. Say it in parts."  # the detail is in brain.log
            # The next push to talk works again.
            assert not s.audio_overflow and not s.audio

    asyncio.run(run())
    assert sent == []


@pytest.mark.parametrize("display", [{}, 1, {"id": True}, {"id": -1}, {"id": 2**32}])
def test_session_create_rejects_malformed_displays(display):
    async def run():
        session = Session(Config())
        try:
            with pytest.raises(ValueError):
                await session.create({"modes": ["dry-run"], "displays": [display]})
        finally:
            await session.close()

    asyncio.run(run())


def test_serve_says_listening_only_after_the_bind(monkeypatch):
    """#1048: the listening word comes after the port and the control channel are up."""
    from pathlib import Path

    from freefall import server

    async def run(directory):
        monkeypatch.setattr(server, "socket_path", lambda port: Path(directory) / "t.sock")
        said = []
        task = asyncio.create_task(server.serve("127.0.0.1", 0, Config(), on_listening=lambda: said.append(True)))
        try:
            for _ in range(100):
                if said:
                    break
                await asyncio.sleep(0.05)
            assert said == [True]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    with socket_dir() as directory:
        asyncio.run(run(directory))


def test_live_without_a_key_keeps_the_socket_and_says_which_key(monkeypatch):
    # Public #119: live.start without a Gemini key closed the WebSocket and
    # the app saw only a disconnect. The app now gets live.state with a reason
    # it can show, no error event, and the same socket starts Live on retry.
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    async def run():
        async with client() as (ws, s):
            await send(ws, "live.start", provider="gemini-live:gemini-4-live")
            async with asyncio.timeout(3):
                while True:
                    event = json.loads(await ws.recv())
                    assert event["type"] != "error", event
                    if event["type"] == "live.state":
                        off = event["data"]
                        break
            await send(ws, "live.start", provider="fake:demo")
            on = await until(ws, "live.state")
            await send(ws, "live.stop")
            return off, on

    off, on = asyncio.run(run())
    assert off["on"] is False
    assert off["error"] == (
        "Live needs a Gemini API key: add one in Settings > Models (GEMINI_API_KEY), then turn Live on again"
    )
    assert on["on"] is True


def test_serve_disables_keepalive_pings_on_loopback(monkeypatch):
    """Loopback sessions must survive a paused client (e.g. macOS App Nap) without ping timeouts (public #3291)."""
    from pathlib import Path

    from websockets.asyncio.client import connect

    from freefall import server

    monkeypatch.delenv("FREEFALL_OWNER_TOKEN", raising=False)
    real_listen = server.listen
    bound_port: list[int] = []
    seen_kwargs: list[dict] = []

    @asynccontextmanager
    async def fast_ping_listen(*args, **kwargs):
        seen_kwargs.append(dict(kwargs))
        # websockets' default keepalive, with short timers so the test runs fast.
        kwargs.setdefault("ping_interval", 0.05)
        kwargs.setdefault("ping_timeout", 0.05)
        async with real_listen(*args, **kwargs) as srv:
            bound_port.append(srv.sockets[0].getsockname()[1])
            yield srv

    async def run(directory):
        monkeypatch.setattr(server, "socket_path", lambda port: Path(directory) / "t.sock")
        monkeypatch.setattr(server, "listen", fast_ping_listen)
        ready = asyncio.Event()
        task = asyncio.create_task(
            server.serve(
                "127.0.0.1",
                0,
                Config(provider="fake", decider="fake", stt="fake:search"),
                on_listening=ready.set,
            )
        )
        try:
            await asyncio.wait_for(ready.wait(), timeout=5)
            async with connect(
                f"ws://127.0.0.1:{bound_port[0]}/v1/session",
                ping_interval=None,
                ping_timeout=None,
                proxy=None,
            ) as ws:
                await send(ws, "session.create", mode="dry-run", modes=["dry-run"])
                await until(ws, "session.created", brain=f"freefall/{__version__}")
                await until(ws, "computer.label.updated", label="Listening")
                await ws.send(frame())
                await send(ws, "media.frame.meta", seq=17, display=7)
                # The client stops reading, as App Nap stalls its pongs.
                ws.transport.pause_reading()
                try:
                    await asyncio.sleep(0.25)
                finally:
                    ws.transport.resume_reading()
                await ws.send(frame(18))
                await send(ws, "media.frame.meta", seq=18, display=7)
                await send(ws, "input.text.append", text="after pause")
                cmds = await until(ws, "computer.commands")
                assert ws.close_code is None
                return cmds
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    with socket_dir() as directory:
        cmds = asyncio.run(run(directory))
    assert seen_kwargs[0]["ping_interval"] is None
    assert seen_kwargs[0]["ping_timeout"] is None
    assert len(cmds["cmds"]) >= 1


@pytest.mark.parametrize(
    "host,loopback",
    [
        ("127.0.0.1", True),
        ("::1", True),
        ("localhost", True),
        ("0.0.0.0", False),
        ("192.168.1.5", False),
    ],
)
def test_serve_keeps_keepalive_pings_off_loopback(monkeypatch, host, loopback):
    """Only loopback turns keepalive pings off; --allow-remote hosts keep websockets' default ones
    to notice a dead network peer (public #3291)."""
    from pathlib import Path

    from freefall import server

    monkeypatch.delenv("FREEFALL_OWNER_TOKEN", raising=False)
    # Off loopback, serve may also require the MCP token; a valid one keeps this test about pings.
    monkeypatch.setenv("FREEFALL_MCP_TOKEN", "k" * 40)
    seen_kwargs: list[dict] = []

    @asynccontextmanager
    async def stub_listen(*args, **kwargs):
        seen_kwargs.append(dict(kwargs))
        yield object()

    @asynccontextmanager
    async def noop_control():
        yield

    async def noop_start(*args, **kwargs):
        return noop_control()

    async def run(directory):
        monkeypatch.setattr(server, "socket_path", lambda port: Path(directory) / "t.sock")
        monkeypatch.setattr(server, "listen", stub_listen)
        monkeypatch.setattr(server, "_start_unix_control", noop_start)
        monkeypatch.setattr(server, "_start_windows_control", noop_start)
        ready = asyncio.Event()
        task = asyncio.create_task(server.serve(host, 0, Config(), on_listening=ready.set, allow_remote=True))
        try:
            await asyncio.wait_for(ready.wait(), timeout=5)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    with socket_dir() as directory:
        asyncio.run(run(directory))
    if loopback:
        assert seen_kwargs[0]["ping_interval"] is None
        assert seen_kwargs[0]["ping_timeout"] is None
    else:
        assert "ping_interval" not in seen_kwargs[0]
        assert "ping_timeout" not in seen_kwargs[0]


def test_in_session_timeout_emits_timeout_error_and_keeps_session_connected(monkeypatch):
    """In-session TimeoutError emits code='timeout' (redacted), not bad_event, and keeps the socket open
    (public #3292)."""
    fake_secret = "sk-" + "ant-" + "A1b2C3d4" * 5

    async def run():
        async with client() as (ws, s):
            real_receive = s.receive
            raised = False

            async def flaky_receive(msg):
                nonlocal raised
                if not raised:
                    raised = True
                    raise TimeoutError(f"backend timed out ({fake_secret})")
                await real_receive(msg)

            monkeypatch.setattr(s, "receive", flaky_receive)
            await send(ws, "input.text.append", text="slow")
            err = await until(ws, "error")
            assert err["code"] == "timeout", err
            assert ws.close_code is None
            await send(ws, "input.text.append", text="after timeout")
            cmds = await until(ws, "computer.commands")
            return err, cmds

    err, cmds = asyncio.run(run())
    assert "timed out" in err["message"]
    assert fake_secret not in err["message"]
    assert "sk-ant-" not in err["message"]
    assert len(cmds["cmds"]) >= 1


def test_in_session_index_error_emits_bad_event_without_closing_session(monkeypatch):
    """An IndexError after session.create is a bad event, not the handshake's 1008 close (public #3292)."""

    async def run():
        async with client() as (ws, s):
            real_receive = s.receive
            raised = False

            async def flaky_receive(msg):
                nonlocal raised
                if not raised:
                    raised = True
                    raise IndexError("empty payload")
                await real_receive(msg)

            monkeypatch.setattr(s, "receive", flaky_receive)
            await send(ws, "input.text.append", text="bad index")
            err = await until(ws, "error", code="bad_event")
            assert ws.close_code is None
            await send(ws, "input.text.append", text="after index error")
            cmds = await until(ws, "computer.commands")
            return err, cmds

    err, cmds = asyncio.run(run())
    assert err["message"] == "Invalid event or busy session"
    assert len(cmds["cmds"]) >= 1


@pytest.mark.parametrize("error", [TimeoutError, IndexError])
def test_handshake_timeout_and_index_error_still_close_1008(monkeypatch, error):
    """Inside session.create the same errors still refuse the session with 1008 (public #3292)."""
    from websockets.exceptions import ConnectionClosedError

    async def failing_create(self, data):
        raise error("during session.create")

    monkeypatch.setattr(Session, "create", failing_create)

    async def run():
        hub = Hub(Config(provider="fake", decider="fake", stt="fake:search"))
        with socket_dir() as tmp:
            async with ws_connection(hub.websocket, tmp + "/ws") as ws:
                await send(ws, "session.create", mode="dry-run", modes=["dry-run"])
                with pytest.raises(ConnectionClosedError):
                    await ws.recv()
                assert ws.close_code == 1008
                assert ws.close_reason == "invalid session.create or missing consent"
        assert not hub.sessions

    asyncio.run(run())
