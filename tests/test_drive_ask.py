"""Background asks once per task for Drive when a step needs it (drive.request).

A Background task used to stop or loop when a step needed the real pointer or
keyboard: the client refused a web click, a drag or a focus line, or the brain
refused a system shortcut. With the drive.ask capability the brain asks the
user once per task instead. A yes runs the rest of that task in Drive (lines
carry mode drive and the task id; the planner writes the step again on a
fresh screen), and Drive ends with the task. A no, a timeout or no Drive
consent stops the task and says what was left undone. The ask is a
permission, never a confirmation: risky lines still ask on their own.

No TCP, model or OS input: real WebSocket frames against a scripted planner.
"""

import asyncio
import json

import pytest

from brain_host import as_brain_host
from test_protocol_spec import errors
from test_server import DELETE, client, frame, send
from ws_test_server import APP_OWNER_TOKEN, owner_fields, socket_dir, ws_connection

from freefall.config import Config
from freefall.providers.fake import FakeProvider
from freefall.server import Hub, dispatch
from freefall.server.dispatch import drive_answer
from freefall.server.session import DRIVE_TURNED_OFF

SHORTCUT = "press cmd+space"  # a system shortcut Background refuses in the brain


def planner(monkeypatch, turns, seen):
    class Planner(FakeProvider):
        async def stream(self, messages, *a, **kw):
            seen.append(messages[-1].content)
            for line in turns[min(len(seen), len(turns)) - 1]:
                yield line + "\n"

    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner())
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")  # stand-in planner: a task's start checks a key is set


class Wire:
    """Every brain frame, in order, each checked against the spec."""

    def __init__(self, ws):
        self.ws, self.frames = ws, []

    async def read(self, wanted, what, timeout=3):
        try:
            async with asyncio.timeout(timeout):
                while True:
                    event = json.loads(await self.ws.recv())
                    assert not errors(event), (event, errors(event))
                    self.frames.append(event)
                    if wanted(event):
                        return event
        except TimeoutError:
            raise AssertionError(f"no {what}; got {[(f['type'], f['data']) for f in self.frames[-8:]]}") from None

    async def until(self, kind, timeout=3, **fields):
        event = await self.read(
            lambda e: e["type"] == kind and fields.items() <= e["data"].items(), f"{kind} {fields}", timeout
        )
        return event["data"]

    async def until_any(self, *kinds, timeout=3):
        return await self.read(lambda e: e["type"] in kinds, kinds, timeout)

    async def command(self):
        """The next line sent, saying yes to any confirm.request on the way
        (a Drive press with no known focused element asks, as without the ask)."""
        while True:
            event = await self.until_any("computer.commands", "confirm.request")
            if event["type"] == "computer.commands":
                return event["data"]["cmds"][0]
            await send(self.ws, "confirm.reply", confirm_id=event["data"]["confirm_id"], approved=True)

    def kinds(self, *names):
        return [f["type"] for f in self.frames if f["type"] in names]

    def commands(self):
        return [c for f in self.frames if f["type"] == "computer.commands" for c in f["data"]["cmds"]]


async def ack(ws, c, ok=True, error="", observed=None):
    result = dict(cmd_id=c["cmd_id"], at=1, ok=ok, error=error)
    if observed is not None:
        result["observed"] = observed
    await send(ws, "computer.command.results", results=[result])


async def consent(ws, on=True):
    await send(ws, "client.state", held=[], frontmost_app="Safari", pointer={"x": 10, "y": 10}, drive_consent=on)


def started(s, ws):
    s.cfg.provider = "openrouter:test/planner"
    return Wire(ws)


ASKS = dict(capabilities=["drive.ask"], platform="macos")


def test_session_created_says_the_brain_asks_only_to_clients_that_take_it(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def flags(**create):
        hub = Hub(Config(provider="fake", decider="fake", stt="fake:search"), owner_token=APP_OWNER_TOKEN)
        with socket_dir() as tmp:
            async with ws_connection(hub.websocket, tmp + "/ws") as ws:
                await send(
                    ws,
                    "session.create",
                    mode="background",
                    modes=["background", "drive"],
                    **owner_fields(APP_OWNER_TOKEN),
                    **create,
                )
                while True:
                    event = json.loads(await ws.recv())
                    if event["type"] == "session.created":
                        assert not errors(event), errors(event)
                        return event["data"]

    both = asyncio.run(flags(capabilities=["drive.ask", "target.switch"], platform="macos"))
    assert both["drive_ask"] is True and both["target_switch"] is True
    neither = asyncio.run(flags(platform="macos"))
    assert "drive_ask" not in neither and "target_switch" not in neither


def test_a_system_shortcut_asks_and_a_yes_runs_the_rest_of_the_task_in_drive(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [[SHORTCUT], [SHORTCUT], ['done "searched"']], seen)

    async def run():
        async with client("background", **ASKS) as (ws, s):
            w = started(s, ws)
            await consent(ws)
            await send(ws, "input.text.append", text="search my Mac for the tax letter")
            ask = await w.until("drive.request")
            assert ask["reason"] == "keys" and ask["countdown_s"] == dispatch.DRIVE_ASK_TIMEOUT_S
            assert ask["task_id"] == str(s.current) and ask["summary"] == dispatch.DRIVE_ASKS["keys"]
            assert not w.commands()  # the refused shortcut was never sent
            await send(ws, "drive.reply", request_id=ask["request_id"], approved=True)
            on = await w.until("drive.task", active=True)
            assert on == dict(task_id=ask["task_id"], request_id=ask["request_id"], active=True)
            again = await w.command()
            assert again["line"] == SHORTCUT and again["mode"] == "drive" and again["task_id"] == ask["task_id"]
            await ack(ws, again)
            last = await w.command()
            assert last["mode"] == "drive" and last["task_id"] == ask["task_id"]
            await ack(ws, last)
            await w.until("task.updated", state="done")
            off = [f["data"] for f in w.frames if f["type"] == "drive.task" and not f["data"]["active"]]
            assert off == [dict(task_id=ask["task_id"], request_id=ask["request_id"], active=False)]
            # drive.task false comes before the task's final task.updated.
            order = [(f["type"], f["data"].get("active", f["data"].get("state"))) for f in w.frames]
            assert order.index(("drive.task", False)) < order.index(("task.updated", "done"))
            assert w.kinds("drive.request") == ["drive.request"]
            assert not s.stopped

            # The next task is Background again, and may ask again.
            planner(monkeypatch, [["click 10 10"], ['done "ok"']], seen2 := [])
            await send(ws, "input.text.append", text="click the button")
            nxt = await w.command()
            assert nxt["mode"] == "background" and "task_id" not in nxt
            await ack(ws, nxt)
            await ack(ws, await w.command())
            await w.until("task.updated", state="done")
            assert seen2

    asyncio.run(run())
    assert any("allowed Drive for this task" in text for text in seen)


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        ("background_web_click: web content needs the real pointer", "pointer"),
        ("background_drag", "pointer"),
        ("background_focus: focusing would steal the foreground in Background mode", "keys"),
    ],
)
def test_a_client_refusal_that_needs_drive_asks(monkeypatch, error, reason):
    as_brain_host(monkeypatch, "macos")
    planner(monkeypatch, [["click 10 10"], ["click 10 10"], ['done "ok"']], [])

    async def run():
        async with client("background", **ASKS) as (ws, s):
            w = started(s, ws)
            await consent(ws)
            await send(ws, "input.text.append", text="like the post")
            first = await w.command()
            assert first["mode"] == "background"
            await ack(ws, first, ok=False, error=error)
            ask = await w.until("drive.request")
            assert ask["reason"] == reason
            await send(ws, "drive.reply", request_id=ask["request_id"], approved=True)
            again = await w.command()
            assert again["mode"] == "drive" and again["cmd_id"] != first["cmd_id"]  # planned again, not replayed
            await ack(ws, again)
            await ack(ws, await w.command())
            await w.until("task.updated", state="done")

    asyncio.run(run())


@pytest.mark.parametrize("answer", ["no", "timeout", "no consent"])
def test_a_no_a_timeout_or_no_consent_stops_the_task_and_says_what_was_left(monkeypatch, answer):
    as_brain_host(monkeypatch, "macos")
    planner(monkeypatch, [[SHORTCUT], ['done "never"']], [])
    monkeypatch.setattr(dispatch, "DRIVE_ASK_TIMEOUT_S", 0.3)

    async def run():
        async with client("background", **ASKS) as (ws, s):
            w = started(s, ws)
            await consent(ws, on=answer != "no consent")
            await send(ws, "input.text.append", text="search my Mac for the tax letter")
            ask = await w.until("drive.request")
            if answer != "timeout":
                await send(ws, "drive.reply", request_id=ask["request_id"], approved=answer != "no")
            err = await w.until("error")
            await w.until("task.updated", state="stopped")
            assert not w.commands() and "drive.task" not in w.kinds("drive.task")
            return err["message"], s

    message, s = asyncio.run(run())
    assert message.startswith("Task stopped: This task needs") and "Left undone: pressing cmd+space and" in message
    assert ("not allowed in Freefall" in message) == (answer == "no consent")


def test_a_reply_to_another_request_id_is_ignored(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    planner(monkeypatch, [[SHORTCUT], [SHORTCUT], ['done "ok"']], [])

    async def run():
        async with client("background", **ASKS) as (ws, s):
            w = started(s, ws)
            await consent(ws)
            await send(ws, "input.text.append", text="search my Mac")
            ask = await w.until("drive.request")
            await send(ws, "drive.reply", request_id="d_9999", approved=True)
            await asyncio.sleep(0.2)
            assert s.drive_open == ask["request_id"] and not w.kinds("drive.task")
            await send(ws, "drive.reply", request_id=ask["request_id"], approved=True)
            await w.until("drive.task", active=True)

    asyncio.run(run())


@pytest.mark.parametrize(("words", "kind", "by"), [("Yes.", "input.text.append", "text"), ("yeah", "voice", "voice")])
def test_a_spoken_or_typed_yes_answers_the_open_ask_and_starts_no_task(monkeypatch, words, kind, by):
    as_brain_host(monkeypatch, "macos")
    planner(monkeypatch, [[SHORTCUT], [SHORTCUT], ['done "ok"']], [])

    async def run():
        async with client("background", **ASKS) as (ws, s):
            w = started(s, ws)
            await consent(ws)
            await send(ws, "input.text.append", text="search my Mac")
            ask = await w.until("drive.request")
            if kind == "voice":
                assert await s.answers_drive(words, "voice")
            else:
                await send(ws, kind, text=words)
            answered = await w.until("drive.answered")
            assert answered == dict(request_id=ask["request_id"], approved=True, by=by)
            await w.until("drive.task", active=True)
            await ack(ws, await w.command())
            await ack(ws, await w.command())
            await w.until("task.updated", state="done")
            titles = {f["data"]["title"] for f in w.frames if f["type"] == "task.updated"}
            assert titles == {"search my Mac"}  # the yes was an answer, not a new task
            assert not await s.answers_drive("yes", "voice")  # no ask open: a yes is a request again

    asyncio.run(run())


def test_drive_answer_takes_only_a_plain_yes_or_no():
    assert drive_answer("Yes please!") is True and drive_answer("oui") is True
    assert drive_answer("No thanks.") is False and drive_answer("don’t") is False
    assert drive_answer("yes, and then open Mail") is None and drive_answer("search for yes") is None
    assert drive_answer("y" * 60) is None and drive_answer(None) is None


@pytest.mark.parametrize("case", ["no capability", "private", "dry-run", "drive"])
def test_no_ask_without_the_capability_in_private_or_outside_background(monkeypatch, case):
    as_brain_host(monkeypatch, "macos")
    planner(monkeypatch, [["click 10 10"], ['done "ok"']], [])
    create = dict(platform="macos")
    if case != "no capability":
        create["capabilities"] = ["drive.ask"]
    if case == "private":
        create.update(capture="app", target_app="Safari")
    mode = {"dry-run": "dry-run", "drive": "drive"}.get(case, "background")
    if case == "drive":
        create["drive_consent"] = True

    async def run():
        async with client(mode, **create) as (ws, s):
            w = started(s, ws)
            await consent(ws)
            await send(ws, "input.text.append", text="like the post")
            first = await w.command()
            if mode == "background":
                await ack(ws, first, ok=False, error="background_web_click")
            else:
                await ack(ws, first)
            nxt = await w.command()
            await ack(ws, nxt)
            await w.until("task.updated")
            await asyncio.sleep(0.1)
            assert not w.kinds("drive.request", "drive.task")

    asyncio.run(run())


def test_the_wait_for_an_answer_does_not_count_against_the_time_limit(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    planner(monkeypatch, [[SHORTCUT], [SHORTCUT], ['done "ok"']], [])

    async def run():
        async with client("background", **ASKS) as (ws, s):
            w = started(s, ws)
            s.cfg.max_seconds = 4.0  # room for the brain's wait for a fresh frame after each line
            await consent(ws)
            await send(ws, "input.text.append", text="search my Mac")
            ask = await w.until("drive.request")
            await asyncio.sleep(4.5)  # past the task's own limit
            await send(ws, "drive.reply", request_id=ask["request_id"], approved=True)
            c = await w.command()
            await ack(ws, c)
            await ack(ws, await w.command())
            await w.until("task.updated", state="done")
            assert not [f for f in w.frames if f["type"] == "error"]

    asyncio.run(run())


def test_a_risky_line_after_a_yes_still_asks_for_itself(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    planner(monkeypatch, [[SHORTCUT], [DELETE], ['done "ok"']], [])

    async def run():
        async with client("background", **ASKS) as (ws, s):
            w = started(s, ws)
            await consent(ws)
            await send(ws, "input.text.append", text="delete the file")
            ask = await w.until("drive.request")
            await send(ws, "drive.reply", request_id=ask["request_id"], approved=True)
            confirm = await w.until("confirm.request")
            assert "cmd+delete" in confirm["summary"]
            assert not [c for c in w.commands() if c["line"] == DELETE]  # nothing before its own yes
            await send(ws, "confirm.reply", confirm_id=confirm["confirm_id"], approved=False)
            await w.until("task.updated")
            assert not [c for c in w.commands() if c["line"] == DELETE]

    asyncio.run(run())


def test_drive_going_away_mid_task_ends_the_task(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    planner(monkeypatch, [[SHORTCUT], [SHORTCUT], ['done "never"']], [])

    async def run():
        async with client("background", **ASKS) as (ws, s):
            w = started(s, ws)
            await consent(ws)
            await send(ws, "input.text.append", text="search my Mac")
            ask = await w.until("drive.request")
            await send(ws, "drive.reply", request_id=ask["request_id"], approved=True)
            await w.until("drive.task", active=True)
            await consent(ws, on=False)  # the user took Drive away: lines can no longer go out in Drive
            while (event := await w.until_any("error", "confirm.request", "computer.commands"))["type"] != "error":
                assert event["type"] == "confirm.request", event  # nothing goes out in Drive without consent
                await send(ws, "confirm.reply", confirm_id=event["data"]["confirm_id"], approved=True)
            await w.until("task.updated", state="stopped")
            assert ("drive.task", False) in [(f["type"], f["data"].get("active")) for f in w.frames]
            return event["data"]["message"], s.stopped

    message, stopped = asyncio.run(run())
    assert stopped and message == "Task stopped: " + DRIVE_TURNED_OFF


def test_a_drive_line_racing_the_consent_change_is_not_sent_and_ends_the_task():
    # Consent can go away between the gate and the send: under a Drive grant
    # the line is refused as mode_unavailable (which ends the task), never
    # sent and never a crash. Without a grant the error stays as it was.
    from types import SimpleNamespace

    from freefall.commands import parse_line
    from freefall.server.dispatch import WireSink

    def no_drive(mode):
        raise ValueError("drive requires explicit app consent")

    sink = WireSink.__new__(WireSink)
    sink.s = SimpleNamespace(
        mode="background", local=False, validate_mode=no_drive, ring=SimpleNamespace(newest=lambda: None)
    )
    sink.scripted, sink.drive_task = False, ("3", "d_0001")
    result = asyncio.run(sink.execute(parse_line("press cmd+space"), None))
    assert dispatch.error_code(result.error) == "mode_unavailable"
    sink.drive_task = None
    sink.s.mode = "drive"
    with pytest.raises(ValueError):
        asyncio.run(sink.execute(parse_line("press cmd+space"), None))


def test_a_routine_handing_off_keeps_the_one_ask_and_its_yes():
    from types import SimpleNamespace

    from freefall.server.dispatch import SessionBrain

    def brain():
        b = SessionBrain.__new__(SessionBrain)
        b.hints, b.private_hints = [dispatch.BACKGROUND_HINT], [dispatch.BACKGROUND_HINT]
        b.cfg = SimpleNamespace(background=True)
        b.executor = SimpleNamespace(drive_task=None)
        b._drive_asked, b.drive_grant = False, None
        return b

    routine, plan = brain(), brain()
    routine._drive_asked, routine.drive_grant = True, ("3", "d_0001")
    routine.executor.drive_task = routine.drive_grant
    plan.carry_drive(routine)
    assert plan._drive_asked and plan.drive_grant == ("3", "d_0001") and plan.executor.drive_task == ("3", "d_0001")
    assert plan.cfg.background is False and dispatch.BACKGROUND_HINT not in plan.hints + plan.private_hints
    assert routine.drive_grant is None and routine.executor.drive_task is None  # Drive ends once, with the task

    asked_no = brain()
    asked_no._drive_asked = True
    fresh = brain()
    fresh.carry_drive(asked_no)
    assert fresh._drive_asked and fresh.drive_grant is None and fresh.cfg.background is True


@pytest.mark.parametrize(
    ("caps", "capture", "moves"),
    [(["target.switch"], "screen", True), ([], "screen", False), (["target.switch"], "app", False)],
)
@pytest.mark.parametrize("asked", ["open Notes", "put my shopping list in the notes app"])
def test_an_open_moves_the_target_only_with_target_switch_on_screen_capture(monkeypatch, caps, capture, moves, asked):
    # "open Notes" is an instant command (one line); the other goes to the planner.
    as_brain_host(monkeypatch, "macos")
    planner(monkeypatch, [['open "Notes"'], ['done "ok"']], [])

    async def run():
        create = dict(platform="macos", capabilities=caps, capture=capture, target_app="Safari")
        async with client("background", **create) as (ws, s):
            w = started(s, ws)
            await send(ws, "input.text.append", text=asked)
            c = await w.command()
            assert c["line"] == 'open "Notes"'
            await ack(ws, c, observed=dict(via="workspace", open="app", opened_app="Notes", retargeted=True))
            if asked != "open Notes":
                await ack(ws, await w.command())
            await w.until("task.updated", state="done")
            return s.target_app

    assert asyncio.run(run()) == ("Notes" if moves else "Safari")


def test_keys_held_for_the_refused_shortcut_go_up_before_the_ask(monkeypatch):
    # A split `hold cmd` + `press space` is a system shortcut Background
    # refuses: cmd is let go in Background first, as after any refused
    # shortcut, so it is not held down while the user answers (or into Drive).
    as_brain_host(monkeypatch, "macos")
    planner(monkeypatch, [["hold cmd", "press space"], ['done "ok"']], [])

    async def run():
        async with client("background", **ASKS) as (ws, s):
            w = started(s, ws)
            await consent(ws)
            await send(ws, "input.text.append", text="search my Mac")
            hold = await w.command()
            assert hold["line"] == "hold cmd" and hold["mode"] == "background"
            await ack(ws, hold)
            release = await w.command()
            assert release["line"] == "release cmd" and release["mode"] == "background"
            assert not w.kinds("drive.request")  # let go before the ask
            await ack(ws, release)
            ask = await w.until("drive.request")
            assert not s.planning.gate.held_keys()
            await send(ws, "drive.reply", request_id=ask["request_id"], approved=True)
            await ack(ws, await w.command())
            await w.until("task.updated", state="done")

    asyncio.run(run())


def test_no_ask_for_a_scripted_planner_a_stopped_task_or_a_dropped_shortcut():
    # A scripted (fake:) planner's lines are blind to the screen: Background
    # lets them reach only the shared app, never the real pointer in Drive. A
    # stopped task asks nothing. An interrupted brain drops the rest of its
    # turn: a shortcut it drops must not use up the task's one ask.
    from types import SimpleNamespace

    from freefall.commands import parse_line
    from freefall.server.dispatch import SessionBrain, WireSink

    def brain():
        s = SimpleNamespace(local=False, mode="background", capabilities={"drive.ask"}, private_capture=False)
        sink = WireSink.__new__(WireSink)
        sink.s, sink.scripted = s, False
        b = SessionBrain.__new__(SessionBrain)
        b.executor = sink
        b.cfg = SimpleNamespace(guide=False, dry_run=False, background=True, platform="macos")
        b.interrupted, b.killswitch = asyncio.Event(), SimpleNamespace(stopped=False)
        b._drive_asked, b.drive_grant, b._releasing, b._refused_turn = False, None, False, False
        b.gate = SimpleNamespace(held_keys=lambda: set())
        s.planning = b
        return b

    assert brain().drive_can_ask()
    scripted = brain()
    scripted.executor.scripted = True
    stopped = brain()
    stopped.killswitch.stopped = True
    assert not scripted.drive_can_ask() and not stopped.drive_can_ask()

    interrupted = brain()
    interrupted.interrupted.set()
    assert interrupted.drive_can_ask()  # a client refusal of a line it sent may still ask
    shortcut = parse_line("press cmd+space")
    assert not asyncio.run(interrupted.asks_drive_first(shortcut, None, None, None))
    assert not interrupted._drive_asked


def test_after_a_yes_key_lines_still_go_only_to_the_tasks_app(monkeypatch):
    # Drive's wrong-app key check (the focus-steal case) holds for a Background
    # task on a Drive yes too: the session's mode stays background, the
    # task's lines run in Drive. Another app took focus while the user
    # answered: the type is refused, never posted, and the planner is told.
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [[SHORTCUT], ['type "hello"'], ['done "stopped"']], seen)

    async def run():
        async with client("background", **ASKS) as (ws, s):
            w = started(s, ws)
            await consent(ws)  # Safari in front: the app this task types into
            await send(ws, "input.text.append", text="write a short greeting in this window")
            ask = await w.until("drive.request")
            await send(
                ws, "client.state", held=[], frontmost_app="TextEdit", pointer={"x": 10, "y": 10}, drive_consent=True
            )
            await asyncio.sleep(0.1)
            await send(ws, "drive.reply", request_id=ask["request_id"], approved=True)

            async def frames():  # the screen goes on: a fresh frame after the refusal
                for seq in range(18, 60):
                    await asyncio.sleep(0.3)
                    await ws.send(frame(seq=seq, color="gray"))
                    await send(ws, "media.frame.meta", seq=seq, display=7)

            pump = asyncio.create_task(frames())
            lines = []
            while True:
                event = await w.until_any("computer.commands", "confirm.request", "task.updated", timeout=10)
                if event["type"] == "confirm.request":
                    await send(ws, "confirm.reply", confirm_id=event["data"]["confirm_id"], approved=True)
                elif event["type"] == "computer.commands":
                    c = event["data"]["cmds"][0]
                    lines.append(c["line"])
                    await ack(ws, c)
                elif event["data"]["state"] in ("done", "stopped"):
                    pump.cancel()
                    return lines, event["data"]["state"]

    lines, state = asyncio.run(run())
    assert 'type "hello"' not in lines and state == "done", (lines, state)
    assert any('type "hello" did not run: TextEdit is in front, not Safari' in text for text in seen), seen[-1]
