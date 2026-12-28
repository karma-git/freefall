"""Owner Drive with a real wire gate, synthetic frames and no desktop."""

import asyncio

import pytest

from brain_host import as_brain_host
from test_server import ack, client, send, until
from freefall.brain.loop import SECURE_FOCUS_REASON
from freefall.safety.gate import Verdict
from freefall.server.dispatch import confirmation_reason


@pytest.mark.parametrize("ready", [True, False])
def test_fullscreen_search_probe(monkeypatch, ready):
    as_brain_host(monkeypatch, "linux")
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", '{"risk": 0}')

    async def go():
        async with client("drive", drive_consent=True, platform="linux", capabilities=["linux.search.v1"]) as (ws, s):
            line = 'type "weather today"'
            work = asyncio.create_task(s.call("act", lines=[line]))
            query = await until(ws, "ax.query")
            key = query["query_id"]
            assert key.startswith("search_") and len(query) == 1
            await send(ws, "ax.result", query_id=key, elements=[], search_ready=ready)
            if not ready:
                question = await until(ws, "confirm.request")
                assert question["reason_code"] == "unknown_focus"
                await send(ws, "confirm.reply", confirm_id=question["confirm_id"], approved=True)
            cmd = (await until(ws, "computer.commands"))["cmds"][0]
            assert cmd["line"] == line
            if ready:
                assert cmd["search_query"] == key and "confirmed" not in cmd
            else:
                assert "search_query" not in cmd and cmd["confirmed"] is True
            await ack(ws, cmd)
            assert await work == [line + " (ok)"]

    asyncio.run(go())


@pytest.mark.parametrize(
    "risk,line,reason",
    [
        (4, 'type "weather today"', "risk_threshold"),
        (0, "press return", "unknown_focus"),
        (0, 'type "access code 123456"', "unknown_focus"),
    ],
)
def test_no_search_override(monkeypatch, risk, line, reason):
    as_brain_host(monkeypatch, "linux")
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", '{"risk": %d}' % risk)

    async def go():
        async with client("drive", drive_consent=True, platform="linux", capabilities=["linux.search.v1"]) as (ws, s):
            work = asyncio.create_task(s.call("act", lines=[line]))
            question = await until(ws, "confirm.request")
            assert question["reason_code"] == reason
            await send(ws, "confirm.reply", confirm_id=question["confirm_id"], approved=False)
            await work

    asyncio.run(go())


def test_confirmation_codes_do_not_quote_untrusted_data():
    assert confirmation_reason(Verdict("confirm", SECURE_FOCUS_REASON)) == "secure_or_unknown"
    assert confirmation_reason(Verdict("confirm", "always asks: credentials: private")) == "credentials"
    assert confirmation_reason(Verdict("confirm", "private", force=True)) == "mandatory"


def test_unverified_text_retry_still_needs_explicit_consent(monkeypatch):
    as_brain_host(monkeypatch, "linux")
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", '{"risk": 0}')

    async def go():
        async with client("drive", drive_consent=True, platform="linux", capabilities=["linux.search.v1"]) as (ws, s):
            work = asyncio.create_task(s.call("act", lines=['type "weather report"']))
            query = await until(ws, "ax.query")
            await send(ws, "ax.result", **query, elements=[], search_ready=True)
            cmd = (await until(ws, "computer.commands"))["cmds"][0]
            assert cmd["search_query"] == query["query_id"]
            await send(
                ws,
                "computer.command.results",
                results=[dict(cmd_id=cmd["cmd_id"], at=1, ok=False, error="secure_field: unverified_text")],
            )
            question = await until(ws, "confirm.request")
            assert question["reason_code"] == "unverified_text"
            await send(ws, "confirm.reply", confirm_id=question["confirm_id"], approved=True)
            retry = (await until(ws, "computer.commands"))["cmds"][0]
            assert retry["confirmed"] and "search_query" not in retry and retry["cmd_id"] != cmd["cmd_id"]
            await ack(ws, retry)
            await work

    asyncio.run(go())


def test_sensitive_context_cannot_use_public_words(monkeypatch):
    from freefall.commands import parse_line
    from freefall.decide.fake import FakeDecider
    from freefall.server.dispatch import WireGate

    as_brain_host(monkeypatch, "linux")

    async def go():
        async with client("drive", drive_consent=True, platform="linux", capabilities=["linux.search.v1"]) as (_, s):
            gate = WireGate(s, FakeDecider({"risk": 0}))
            cmd = parse_line('type "weather today"')
            verdict = await gate.assess(cmd, context="Task: set a password")
            assert verdict.force and verdict.action == "confirm"
            assert confirmation_reason(verdict) == "credentials"
            assert await gate.search_binding(cmd, verdict) is None

    asyncio.run(go())


@pytest.mark.parametrize(
    "query,title",
    [
        ("Portal2", "Evening Mix"),
        ("Hades II", "Звуки лета"),
        ("Гонки с Антоном", "Игры для двоих"),
        ("Minecraft с Куплиновым", "Музыка для долгих поездок"),
    ],
)
def test_two_verified_edits(monkeypatch, query, title):
    as_brain_host(monkeypatch, "linux")
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", '{"risk": 0}')

    async def go():
        async with client("drive", drive_consent=True, platform="linux", capabilities=["linux.edit.v2"]) as (ws, s):
            for draft, value in [(False, query), (True, title)]:
                line = f'type "{value}"'
                work = asyncio.create_task(s.call("act", lines=[line]))
                probe = await until(ws, "ax.query")
                await send(ws, "ax.result", **probe, elements=[], search_ready=True, draft=draft)
                cmd = (await until(ws, "computer.commands"))["cmds"][0]
                assert cmd["search_query"] == probe["query_id"] and "confirmed" not in cmd
                await ack(ws, cmd)
                assert await work == [line + " (ok)"]

    asyncio.run(go())


@pytest.mark.parametrize("text", ["729841", "Access code", "Пароль", "Portal\n", "Pоrtal", "Game 123", "sudo -i"])
def test_edit_content_restrictions(text):
    from freefall.server.dispatch import ordinary_edit

    assert not ordinary_edit(text)


@pytest.mark.parametrize("guarded", [True, False])
def test_task_confirmation_preserves_task_scope_and_guarded_click(monkeypatch, guarded):
    from freefall.commands import parse_line
    from freefall.decide.fake import FakeDecider
    from freefall.server.dispatch import WireGate

    as_brain_host(monkeypatch, "linux")

    async def go():
        caps = ["linux.task-confirm.v1"] if guarded else []
        async with client("drive", drive_consent=True, platform="linux", capabilities=caps) as (ws, s):
            gate = WireGate(s, FakeDecider({"risk": 0}))
            line = "click 100 200"
            reason = "This task will submit a form. Allow Freefall to do it?"
            s.cmd_id = "fixture"
            work = asyncio.create_task(gate.ask(parse_line(line), Verdict("confirm", reason)))
            q = await until(ws, "confirm.request")
            assert q["summary"] == (f"{line} ({reason})" if guarded else reason)
            assert q["reason_code"] == "task_commit" and q["cmd_id"] == "fixture"
            await send(ws, "confirm.reply", confirm_id=q["confirm_id"], approved=False)
            assert not await work

    asyncio.run(go())


def test_private_window_only_asks_for_sensitive_actions(monkeypatch):
    from freefall.commands import parse_line
    from freefall.decide.fake import FakeDecider
    from freefall.server.dispatch import WireGate

    as_brain_host(monkeypatch, "linux")

    async def go():
        async with client(
            "background",
            platform="linux",
            target_app="pid:10",
            capture="app",
            confirmations=False,
            capabilities=["linux.window.v1"],
        ) as (_, session):
            gate = WireGate(session, FakeDecider({"risk": 0}))
            session.cmd_id = "fixture"
            asked = []

            async def decline(cmd, verdict):
                asked.append(cmd.raw)
                return False

            gate.confirm = decline
            table = {
                1: {"role": "button", "title": "Search"},
                2: {"role": "field", "title": "Search"},
                3: {"role": "button", "title": "Publish"},
                4: {"role": "password"},
            }
            for line in ["click 10 20", "press return", 'type "hello"', 'type #4 "secret"', "scroll 1 1 2 3"]:
                cmd = parse_line(line, elements=table)
                assert (await gate.finalize(cmd, Verdict("confirm", "task", force=True))).action == "deny"
            for line in ["press #1", "focus #2", 'type #2 "hello"', "scroll 1 1 0 30"]:
                result = await gate.check(parse_line(line, elements=table))
                assert result.action == "allow", (line, result)
            assert not asked
            assert (await gate.check(parse_line("press #3", elements=table))).action == "deny"
            assert asked == ["press #3"]

    asyncio.run(go())


def test_original_atspi_backend_refuses_coordinates_before_confirmation(monkeypatch):
    from freefall.commands import parse_line
    from freefall.decide.fake import FakeDecider
    from freefall.server.dispatch import WireGate

    as_brain_host(monkeypatch, "linux")

    async def go():
        async with client("background", platform="linux", target_app="pid:10", input_backend="at-spi") as (_, session):
            session.cmd_id = "fixture"
            gate = WireGate(session, FakeDecider({"risk": 0}))

            async def unexpected(*args):
                pytest.fail("unavailable command prompted")

            gate.confirm = unexpected
            for line in ["click 5 5", "scroll 1 1 0 30", "focus #1"]:
                cmd = parse_line(line, elements={1: {"role": "field", "title": "Search"}})
                result = await gate.finalize(cmd, Verdict("confirm", "task", force=True))
                assert result.action == "deny"

    asyncio.run(go())
