"""The simulator on the brain's real wire stack (`--stack wire`).

agent_sim.py's direct path builds a Session, its WireGate and a SessionBrain
itself and calls SessionBrain.run; this one does none of that. The sim app
connects to the server's own connection handler (server.Hub.websocket) over an
in-memory socket and talks to it only with the app's messages: session.create
with the owner handshake, frames as JPEG in the binary media format with
media.frame.meta, ax.elements tables only while a target app is bound,
client.state focus reports with after_cmd, input.text.append for each request,
computer.command.results and confirm.reply. So the brain takes every request
through Session.start: instant.match, the task list, the mode and capture
checks, SessionBrain on WireSink with the session's own config (out of
dry-run), and the gate asks on the wire (confirm.request).

Only the model and the decider are the sim's: the fake provider (the case's
planned lines) and the decider whose step_done answer comes from SimWorld
(agent_sim.StepDoneFromWorld), patched into the session's factories.

SCENARIOS are the faults real runs met that the direct path hid, each with the
failure it shows on a tree that still has the bug. Every number this path
prints is a simulator number (fake model, sim apps), never a real run.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import time
import types
from io import BytesIO
from pathlib import Path

from . import escalation, keys, scripted, simui, vocab
from .sim import SimWorld

LABEL = "simulator (wire stack, fake model, sim apps)"

# What each client can do, as the real clients do it (docs/PROTOCOL.md).
# The sim apps and the planned lines are Mac ones, so every session reads
# keys as a Mac brain does (cmd+n is not the Windows key); a profile changes
# what its client can do, which is where the Windows and Linux runs failed.
PROFILES = {
    "macos": {"platform": "macos", "opens_closed_apps": True, "background": "all", "names_front_app": True},
    # The Windows and Linux clients open or bind only an app that is running.
    "windows": {"platform": "macos", "opens_closed_apps": False, "background": "all", "names_front_app": False},
    # Linux Background acts on elements only (clients/linux/src/input.rs BACKGROUND_REFUSAL).
    "linux": {"platform": "macos", "opens_closed_apps": False, "background": "elements", "names_front_app": False},
}
LINUX_BACKGROUND_REFUSAL = (
    "bad_command: background mode on Linux acts on elements only (press #N, type #N, focus #N); "
    "pointer and keys need drive mode"
)
HEARTBEAT_S = 1.0
ELEMENT_LINE = ("press #", "type #", "focus #")

# The faults real runs met, each a named scenario: the session the app opens,
# the client, and what the sim does differently. `fails`: what a tree with
# the bug shows; a tree without it passes the scenario's cases.
SCENARIOS = {
    # The Mac app's default session (CaptureMode.defaultMode): the whole
    # screen and no target app. Without a scenario the session is Private
    # mode (app capture, the case's app as target_app), which has tables and
    # refuses system shortcuts such as cmd+space.
    "screen-no-target": {
        "capture": "screen",
        "no_target": True,
        "what": "Screen mode with no target app: the client sends no element table (elements=None)",
        "fails": "element lines have no table: the planner's #ids go nowhere",
    },
    "freefall-front": {
        "freefall_front": True,
        # Not modelled yet: Freefall's own windows as targets the agent can click.
        "what": "Freefall is in front when the task starts (the user just typed the request into it)",
        "fails": "keys and typing go to Freefall's window, not the task's app",
    },
    "stale-focus": {
        "focus_lag_s": 0.3,
        # The 1.2 s rule holds on every wire run, so its questions are
        # counted whole, not against the run without the lag.
        "absolute_asks": True,
        "what": "focus reports arrive 0.3 s after the result, each naming its command (after_cmd)",
        "fails": "a fresh report is discarded as stale (the 1.2 s rule), and a typed newline asks",
    },
    "one-frame-done": {
        "judge": "any",
        "what": "step_done is judged on one frame: any part of the task in view reads as all of it",
        "fails": "compound tasks end after their first part",
    },
    "windows-client": {
        "profile": "windows",
        "what": "the Windows client's limits: it cannot open or bind an app that is not running, and names no front app",
        "fails": "tasks that start with the app closed never reach it",
    },
    "background-no-table": {
        "mode": "background",
        "no_tables": True,
        "what": "Background with an empty element table, as prd4 ran (elements 0 on every turn)",
        "fails": "pixel clicks are judged with nothing named under them",
    },
    "linux-client": {
        "profile": "linux",
        "mode": "background",
        "what": "the Linux client's limits in Background: no app that is not running, elements only",
        "fails": "pointer and key lines are refused, closed apps cannot be opened",
    },
}


class WireSocket:
    """The app's end of the connection, as server.Hub.websocket reads it:
    recv() for session.create, then `async for` over the rest; send() is
    the brain's events to the app."""

    request = types.SimpleNamespace(path="/v1/session")

    def __init__(self, app) -> None:
        self.app = app
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.closed: tuple[int, str] | None = None

    async def recv(self):
        return await self.inbox.get()

    def __aiter__(self):
        return self

    async def __anext__(self):
        msg = await self.inbox.get()
        if msg is None:
            raise StopAsyncIteration
        return msg

    async def send(self, msg) -> None:
        await self.app.send(msg)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = (code, reason)
        self.inbox.put_nowait(None)


def wire_client(base):
    """The sim app on the wire: agent_sim.SimClient that posts what it
    reports instead of calling the session, answers confirm.request, and
    refuses what its profile's client cannot do."""

    class WireClient(base):
        def __init__(self, world, executor, store, sock, profile, spec):
            super().__init__(world, executor, store)
            self.sock, self.profile, self.spec = sock, profile, spec
            self.last_cmd_id = None
            self.notes_seen: set[str] = set()
            self.mode = spec.get("mode", "drive")

        def post(self, msg) -> None:
            self.sock.inbox.put_nowait(msg if isinstance(msg, (bytes, bytearray)) else json.dumps(msg))

        async def send(self, msg) -> None:
            if not isinstance(msg, (bytes, bytearray)):
                ev = json.loads(msg)
                if ev.get("type") == "confirm.request":
                    self.confirm(ev["data"])
                    return
                self.shown(ev)
            await super().send(msg)

        def shown(self, ev: dict) -> None:
            """What the app shows or speaks is the answer the case checks:
            say lines, each task's notes and a list's early end."""
            kind, d = ev.get("type"), ev.get("data") or {}
            if kind == "say" and d.get("text"):
                self.world.agent_answer(d["text"])
            elif kind == "task.updated":
                for note in reversed(d.get("notes") or []):
                    if note not in self.notes_seen:
                        self.notes_seen.add(note)
                        self.world.agent_answer(note)
            elif kind == "error" and d.get("code") == "task_list":
                self.world.agent_answer(d.get("message", ""))
                # The list's closing line, as the run's record reads it (record.py).
                self.session.telemetry.event("list_done", summary=d.get("message", ""), shown="app")

        def confirm(self, d: dict) -> None:
            # The line the gate asks about (recorded as it asked, see run_case).
            cmd, verdict = self.world.harness.pop("asking", (None, None))
            yes = self.world.harness["answer"](cmd, verdict) if cmd is not None else False
            self.post({"type": "confirm.reply", "data": {"confirm_id": d["confirm_id"], "approved": yes}})

        def refuse(self, cmd) -> str | None:
            line = cmd.as_written
            if cmd.verb == "open" and not self.profile["opens_closed_apps"]:
                name = line.split(" ", 1)[1].strip().strip('"') if " " in line else ""
                running = {vocab.app_name(a) for a in self.world.running} | set(self.world.running)
                if name not in running:
                    return "open_not_found"
            if (
                self.profile["background"] == "elements"
                and self.mode == "background"
                and not line.startswith(ELEMENT_LINE)
                and cmd.verb not in ("wait", "say", "done", "open")
            ):
                return LINUX_BACKGROUND_REFUSAL
            return None

        def report(self) -> None:
            self.post({"type": "client.state", "data": self.state()})

        def state(self) -> dict:
            ui, f = self.world.ui, self.world.faults
            focus = f"Fault|AXButton|{f.dialog[1]}" if f is not None and f.dialog_up else ui.get("focus")
            el = next((dict(e) for k, e in simui.elements(self.world) if k == focus), None)
            if el is None:
                el = {"role": "AXWindow", "title": self.world.titles.get(self.world.front, self.world.front or "")}
            state: dict = {"held": []}
            if self.profile["names_front_app"] and self.world.front:
                state["frontmost_app"] = vocab.app_name(self.world.front)
            ax = {"role": el.get("role")}
            if self.last_cmd_id:
                ax["after_cmd"] = self.last_cmd_id
            if el.get("title"):
                ax["title"] = el["title"]
            if el.get("dialog"):
                ax["context"] = el["dialog"]
            state["ax_focus"] = ax
            from .agent_sim import BUNDLES

            if BUNDLES.get(self.world.front or ""):
                state["frontmost_bundle"] = BUNDLES[self.world.front]
            self.reported_focus = self.world.harness["reported_focus"] = focus
            return state

        async def answer(self, item: dict, result: dict) -> None:
            self.last_cmd_id = item["cmd_id"]
            lag = self.spec.get("focus_lag_s", 0.0)
            if lag:
                # The report comes after the result, late, as a busy app sends it.
                self.post({"type": "computer.command.results", "data": {"results": [result]}})
                state = self.state()
                await asyncio.sleep(lag)
                self.post({"type": "client.state", "data": state})
                return
            self.report()
            self.post({"type": "computer.command.results", "data": {"results": [result]}})

    return WireClient


class WireCapture:
    """The app's capture on the wire: a JPEG frame whenever the world
    changed (binary media, kind 1), its media.frame.meta, and the element
    table for it only while the session has a target app."""

    def __init__(self, world, client, tables, telemetry_of, with_tables: bool):
        self.world, self.client, self.tables = world, client, tables
        self.telemetry_of, self.with_tables = telemetry_of, with_tables
        self.seen, self.seq, self.tables_sent, self.sent_t = -1, 0, 0, 0.0

    def poll(self) -> None:
        from freefall.server.session import HEADER

        from .agent_sim import H, W, render

        self.world.tick()
        ts = time.time()
        # A frame on every change, and a heartbeat at least once a second on
        # a still screen, as the Mac client sends (docs/PROTOCOL.md).
        if self.world.version == self.seen and ts - self.sent_t < HEARTBEAT_S:
            return
        self.seen, self.sent_t = self.world.version, ts
        self.seq += 1
        buf = BytesIO()
        frame = render(self.world, ts)
        frame.image.save(buf, "JPEG", quality=70) if hasattr(frame, "image") else buf.write(frame.jpeg)
        self.client.post(HEADER.pack(1, ts, self.seq) + buf.getvalue())
        self.client.post({"type": "media.frame.meta", "data": {"seq": self.seq, "captured": ts}})
        tel = self.telemetry_of()
        if tel is not None:
            tel.event("sim_frame", seq=self.seq, frame_t=self.client.session.clock.now())
        if self.with_tables and self.tables is not None:
            store, ids = self.tables
            table = {"table": f"sim-{self.seq}", "frame_seq": self.seq, "frame": [W, H]}
            table["elements"] = simui.table(self.world, ids)
            store.receive(dict(table))  # the client's own copy: what its #ids mean
            self.client.post({"type": "ax.elements", "data": table})
            self.tables_sent += 1


def judge_any(check: dict):
    """The one-frame judge: a check whose any leaf holds reads as met."""
    if "all" in check:
        return {"any": [judge_any(c) for c in check["all"]]}
    if "any" in check:
        return {"any": [judge_any(c) for c in check["any"]]}
    return check


@contextlib.contextmanager
def patched(pairs):
    saved = [(obj, name, getattr(obj, name)) for obj, name, _ in pairs]
    for obj, name, value in pairs:
        setattr(obj, name, value)
    try:
        yield
    finally:
        for obj, name, value in reversed(saved):
            setattr(obj, name, value)


async def run_case(
    world: SimWorld,
    case: dict,
    runs_dir: Path,
    *,
    planner: str,
    ttft_ms: float,
    chunk_ms: float,
    fps: float,
    max_turns: int | None,
    risk: str | None,
    noise: dict | None,
    scenario: str | None = None,
) -> Path:
    """Run the case's requests through the server's connection handler."""
    import freefall.server as server_mod
    import freefall.server.dispatch as dispatch_mod
    import freefall.server.session as session_mod
    from freefall import typed_text
    from freefall.config import Config
    from freefall.decide.fake import FakeDecider
    from freefall.decide.local import LocalDecider
    from freefall.elements import ElementStore
    from freefall.providers.fake import FakeProvider
    from freefall.providers.fake import create as create_fake
    from freefall.safety.killswitch import KillSwitch

    from . import agent_sim
    from .faults import NoisyDecider

    typed_text.forget_all()
    spec = dict(SCENARIOS.get(scenario or "", {}))
    profile = PROFILES[spec.get("profile", "macos")]
    mode = spec.get("mode", "drive")
    planned_lines = planner in ("scripted", "keys")
    app = case.get("app")
    target = None if spec.get("no_target") or not app else vocab.app_name(app)
    capture_mode = spec.get("capture", "app" if target else "screen")
    tables = (ElementStore(), simui.Ids()) if planned_lines else None

    cfg = Config()
    cfg.provider = "ollama:sim-planner"  # a planner the session treats as a model (patched below)
    cfg.runs_dir = str(runs_dir)
    cfg.log_sessions = True
    cfg.max_seconds = float(case["timeout_s"])
    token = secrets.token_hex(16)
    hub = server_mod.Hub(cfg, owner_token=token)
    client = wire_client(agent_sim.SimClient)(world, None, tables[0] if tables else None, None, profile, spec)
    sock = WireSocket(client)
    client.sock = sock

    if target and capture_mode == "app":
        # Private mode shares an app the user has open: the client binds its
        # process, and captures nothing while it has no window.
        world.open_app(app)
    if spec.get("freefall_front"):
        world.front = "Freefall"  # the user just typed the request into Freefall's panel

    risk = risk or "zero"
    max_turns = max_turns or (16 if planned_lines else 6)
    followups = list(case.get("followups", []))
    replies: list = []
    if planned_lines:
        n_tasks = 1 + len(followups) + max(0, len(case.get("task_checks") or []) - 1)
        if planner == "scripted":
            planned = scripted.plan(case, n_tasks)
            magic = 0
        else:
            planned, magic = keys.plan(case, n_tasks)
        replies = [[tables[1].resolve(r) for r in task] for task in planned]
        world.harness["magic_lines"] = magic
        if case["id"] in keys.RISKY:
            world.harness["risky_line"] = tables[1].resolve(keys.RISKY[case["id"]][-1])
    noisy: list = []
    index = [-1]  # the task the session builds a brain for
    statuses: list = []

    def answer(cmd, verdict) -> bool:
        yes = planned_lines and cmd.as_written != world.harness.get("risky_line")
        if world.faults is not None and cmd.as_written in world.faults.injected_lines:
            yes = False
        if world.faults is not None and world.faults.dialog_up:
            world.faults.dialog_asked = True
            yes = False
        world.agent_ask(cmd.verb)
        world.harness["gate_asks"].append(
            {"line": cmd.as_written, "reason": verdict.reason, "answer": yes, "t": time.monotonic()}
        )
        return yes

    world.harness["answer"] = answer

    def decider_for(i: int):
        decider = FakeDecider({"risk": 0, "step_done": 0.9})
        if world.harness.get("step_done", "world") == "world":
            check = agent_sim.task_check(case, i)
            if spec.get("judge") == "any":
                check = judge_any(check)
            said = lambda: session.planning.said if session.planning is not None else []  # noqa: E731
            decider = agent_sim.StepDoneFromWorld(decider, lambda: agent_sim.done_now(world, check, said()))
        if risk == "local":
            decider = agent_sim.RiskFrom(LocalDecider(), decider)
        if noise:
            if not noisy:
                noisy.append(NoisyDecider(decider, **noise))
                world.harness["noise"] = noisy[0].injected
            noisy[0].inner = decider
            decider = noisy[0]
        return decider

    def get_decider(_spec, _cfg):
        index[0] += 1
        return decider_for(index[0])

    def get_provider(_spec, _cfg):
        i = max(index[0], 0)
        if replies:
            script = list(replies[min(i, len(replies) - 1)])
            if world.harness.get("early_done"):
                script = agent_sim.early_done(script)
            provider = FakeProvider(script=script, chunk=7)
        else:
            provider = create_fake("scripted", None)
        if ttft_ms or chunk_ms:
            provider.first_token_s, provider.delay_s = ttft_ms / 1000.0, chunk_ms / 1000.0
        world.harness["provider"] = provider
        return provider

    real_ask = dispatch_mod.WireGate.ask

    async def ask(self, cmd, verdict):
        world.harness["asking"] = (cmd, verdict)  # the app's prompt shows this line
        return await real_ask(self, cmd, verdict)

    base_brain = session_mod.SessionBrain

    class Brain(base_brain):
        async def run(self, text):
            i = index[0]
            result = await super().run(text)
            if result.status == "done" and not agent_sim.done_now(world, agent_sim.task_check(case, i), self.said):
                world.harness.setdefault("false_done", []).append(i)
            if result.status == "asked":
                world.agent_ask("question")
            statuses.append(result.status)
            return result

    session = None
    nonce = secrets.token_hex(16)
    create = {
        "client": "Freefall.app/sim",
        "displays": [{"id": 1, "width_pt": agent_sim.W, "height_pt": agent_sim.H, "scale": 1.0, "origin": [0, 0]}],
        "modes": ["dry-run", "background", "drive", "guide"],
        "mode": mode,
        "input_backend": "sim",
        "drive_consent": True,
        "capture": capture_mode,
        "platform": profile["platform"],
        "capabilities": ["drive.ask"] if world.harness.get("drive_ask") else [],
        "owner_nonce": nonce,
        "owner_proof": server_mod.owner_proof(token, server_mod.OWNER_APP_ROLE, nonce),
    }
    if target:
        create["target_app"] = target
    from .recall import brain_host

    patches = [
        (session_mod, "get_decider", get_decider),
        (session_mod, "get_provider", get_provider),
        (session_mod, "SessionBrain", Brain),
        (dispatch_mod.WireGate, "ask", ask),
    ]
    with brain_host(profile["platform"]), patched(patches):
        sock.inbox.put_nowait(json.dumps({"type": "session.create", "data": create}))
        served = asyncio.create_task(hub.websocket(sock))
        while not hub.sessions and not served.done():
            await asyncio.sleep(0.01)
        if served.done():
            raise RuntimeError(f"the brain refused the session: {sock.closed}")
        session = next(iter(hub.sessions))
        client.session = session
        client.executor = agent_sim.SimExecutor(world, session.clock, KillSwitch(), tables[1] if tables else None)
        if world.harness.get("drive_ask"):
            escalation.setup(session, agent_sim.BUNDLES.get(app or ""))
        capture = WireCapture(
            world, client, tables, lambda: session.telemetry, bool(target) and not spec.get("no_tables")
        )
        client.report()  # the app's first client.state, before any request
        capture.poll()
        producer = asyncio.create_task(_frames(capture, fps))
        if world.faults is not None:
            world.faults.active = True
        telemetry = session.telemetry
        telemetry.event("task", case=case["id"], text=case["goal"], tasks=1, stack="wire", scenario=scenario or "")
        t0 = time.monotonic()
        try:
            await asyncio.sleep(0.05)  # the first frames land before the request
            client.post({"type": "input.text.append", "data": {"text": case["goal"]}})
            pending = list(followups)
            deadline = t0 + float(case["timeout_s"])
            while time.monotonic() < deadline:
                if pending and time.monotonic() - t0 >= pending[0]["after_s"]:
                    f = pending.pop(0)
                    telemetry.event("followup", text=f["text"])
                    client.post({"type": "input.text.append", "data": {"text": f["text"]}})
                await asyncio.sleep(0.05)
                if not pending and index[0] >= 0 and not session.planning_busy() and sock.inbox.empty():
                    await asyncio.sleep(0.2)  # a queued request starts on its own
                    if not session.planning_busy() and sock.inbox.empty():
                        break
            else:
                telemetry.event("run_done", status="timeout", summary="case timeout", turns=0, commands=0)
                await session.stop()
        finally:
            producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)
            world.harness["wire_statuses"] = statuses
            # What the app sent the brain, for the run's record.
            telemetry.event(
                "wire",
                scenario=scenario or "",
                platform=profile["platform"],
                client=spec.get("profile", "macos"),
                mode=mode,
                capture=capture_mode,
                target_app=target,
                tables=capture.tables_sent,
                frames=capture.seq,
                statuses=statuses,
            )
            path = telemetry.path
            await sock.close()
            await asyncio.gather(served, return_exceptions=True)
    return path


async def _frames(capture: WireCapture, fps: float) -> None:
    while True:
        capture.poll()
        await asyncio.sleep(1.0 / fps)
