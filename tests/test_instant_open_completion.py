"""An instant `open <name>` finishes what the user asked, or says plainly
what is left (Session.run_instant).

- A name no app has: in Drive the same task goes on as a planner task with
  the one bounded recovery turn of public #669; a well-known site's name
  (open_sites) opens that site; a client's did_you_mean guess is quoted.
- An open the client acknowledged is done only once a fresh frontmost
  report names the app. Drive opens once more if it is not in front;
  Background asks the client to bring the app forward (`activate`), only for
  this one line.

Real WebSocket frames against a fake planner. No model, network or OS input."""

import asyncio
import json

import pytest

from freefall.open_sites import SITES, site_for
from freefall.server.dispatch import DRIVE_HINTS, RECOVERY_HINTS, did_you_mean, not_installed, recoverable
from freefall.server.session import Session
from brain_host import as_brain_host
from test_background_recovery import planner, refuse
from test_instant import NoNetwork
from test_server import ack, client, send, until


@pytest.fixture(autouse=True)
def short_front_wait(monkeypatch):
    # The real wait covers a cold launch (4 s); these fake clients answer at once.
    monkeypatch.setattr(Session, "INSTANT_FRONT_WAIT_S", 1.6)


async def front(ws, app, c):
    """The client's report after line `c` ran: `app` in front."""
    await send(
        ws,
        "client.state",
        held=[],
        frontmost_app=app,
        ax_focus=dict(role="AXWindow", title=app, after_cmd=c["cmd_id"]),
    )


async def opened(ws, c, **observed):
    """The client's result for an open that ran, with its `observed`."""
    await send(
        ws,
        "computer.command.results",
        results=[dict(cmd_id=c["cmd_id"], at=1, ok=True, error="", observed=observed)],
    )


async def end_of(ws):
    async with asyncio.timeout(8):
        while True:
            event = json.loads(await ws.recv())
            if event["type"] == "task.updated" and event["data"].get("state") in ("done", "stopped"):
                return event["data"]


# ---------------------------------------------------------------- pieces
def test_the_site_table_names_only_listed_sites_and_never_builds_a_host():
    assert site_for("YouTube") == "https://youtube.com"
    assert site_for("the GitHub website") == "https://github.com"
    assert site_for("Gmail") == "https://mail.google.com"
    for name in ("Slack", "Frobnicator", "youtube.com/feed", "my code editor", ""):
        assert site_for(name) is None, name
    assert all(v.startswith("https://") and v.count("/") == 2 for v in SITES.values()), "roots only"


def test_did_you_mean_is_one_clean_line_or_nothing():
    assert did_you_mean("open_not_found: did_you_mean=Visual Studio Code") == "Visual Studio Code"
    assert did_you_mean('open_not_found: did_you_mean="Cursor"') == "Cursor"
    assert did_you_mean("open_not_found") is None
    assert did_you_mean("stale_target: did_you_mean=X") is None
    assert did_you_mean("open_not_found: did_you_mean=" + "x" * 300) == "x" * 80
    assert "\n" not in (did_you_mean("open_not_found: did_you_mean=A\nB") or "")
    assert "did you mean “Zed”" in not_installed("code thing", "Zed")


def test_a_suffixed_not_found_still_gets_its_recovery_hint():
    # The error code is the text before the first colon.
    error = "open_not_found: did_you_mean=Visual Studio Code"
    assert recoverable(error, "background") == RECOVERY_HINTS["open_not_found"]
    assert recoverable(error, "drive") == DRIVE_HINTS["open_not_found"]


# ---------------------------------------------------------------- not found
def test_a_well_known_site_name_opens_its_site_without_a_model(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    net = NoNetwork(monkeypatch)

    async def run():
        async with client("background", decider="fake") as (ws, s):
            await send(ws, "input.text.append", text="open YouTube")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == 'open "YouTube"'
            await refuse(ws, c, "open_not_found")
            site = (await until(ws, "computer.commands"))["cmds"][0]
            assert site["line"] == 'open "https://youtube.com"'
            await ack(ws, site)
            assert (await end_of(ws))["state"] == "done"

    asyncio.run(run())
    assert net.calls == []


@pytest.mark.parametrize("comes_forward", [True, False])
def test_a_drive_site_open_is_done_only_once_the_browser_shows_it(monkeypatch, comes_forward):
    # real-011 / real-030: the open was acknowledged and the task ended at once,
    # before the browser showed the page.
    from test_instant import page_moved

    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.app_response_timeout_s = 0.3
            await send(ws, "client.state", held=[], frontmost_app="Freefall")
            await send(ws, "input.text.append", text="open YouTube")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await refuse(ws, c, "open_not_found")
            site = (await until(ws, "computer.commands"))["cmds"][0]
            await opened(ws, site, open="url")
            if comes_forward:
                await front(ws, "Safari", site)
                await page_moved(ws, s, "gray")
                return None, await end_of(ws)
            await front(ws, "Freefall", site)
            return (await until(ws, "error", code="instant"))["message"], await end_of(ws)

    message, end = asyncio.run(run())
    if comes_forward:
        assert end["state"] == "done", end
    else:
        assert end["state"] == "stopped" and "youtube.com" in message, (message, end)


def test_a_handoff_to_the_planner_writes_no_run_done(monkeypatch):
    # The e2e runner took the instant part's run_done ("planner") as the end of
    # the task and checked before the planner had acted (editor-001-open).
    events = []

    class Telemetry:
        def event(self, kind, **fields):
            events.append((kind, fields))

    s = Session.__new__(Session)
    s.telemetry = Telemetry()
    s._log_instant("open", "planner", ())
    s._log_instant("open", "done", ())
    assert [k for k, _ in events] == ["instant_handoff", "run_done"]
    assert events[1][1]["status"] == "done"


def test_drive_plans_my_code_editor_after_the_instant_open_found_none(monkeypatch):
    # editor-001-open: no app is called "code editor"; the planner names the real one.
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [['open "Visual Studio Code"', 'done "opened it"']], seen)

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await send(ws, "input.text.append", text="Open my code editor")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == 'open "code editor"'
            await refuse(ws, c, "open_not_found: did_you_mean=Visual Studio Code")
            planned = (await until(ws, "computer.commands"))["cmds"][0]
            assert planned["line"] == 'open "Visual Studio Code"'
            await ack(ws, planned)
            done = (await until(ws, "computer.commands"))["cmds"][0]
            await ack(ws, done)
            return await end_of(ws)

    end = asyncio.run(run())
    assert end["state"] == "done", end
    assert len(seen) == 1, "one planner turn"
    prompt = seen[0][1]
    assert 'open "code editor" found no app' in prompt and DRIVE_HINTS["open_not_found"] in prompt
    assert 'did you mean "Visual Studio Code"' in prompt


def test_drive_stops_cleanly_when_the_app_is_truly_missing(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [['open "Frobnicator App"'], ['open "Frobnicator Pro"']], seen)

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            s.cfg.max_turns = 10
            await send(ws, "input.text.append", text="open Frobnicator")
            for _ in range(2):
                c = (await until(ws, "computer.commands"))["cmds"][0]
                await refuse(ws, c, "open_not_found")
            return await end_of(ws)

    end = asyncio.run(run())
    assert end["state"] == "stopped", end
    assert len(seen) == 1, "one recovery turn, never a loop"
    assert not_installed("Frobnicator") in json.dumps(end, ensure_ascii=False)


@pytest.mark.parametrize("instead", ['open "https://slack.com/downloads"', 'open "slack.com"'])
def test_the_planned_recovery_never_turns_into_a_link(monkeypatch, instead):
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [[instead]], seen)

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await send(ws, "input.text.append", text="open Slack")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await refuse(ws, c, "open_not_found")
            return await end_of(ws)

    end = asyncio.run(run())
    assert end["state"] == "stopped", end


def test_background_quotes_the_clients_guess(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("background", decider="fake") as (ws, s):
            await send(ws, "input.text.append", text="open Visul Studio")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await refuse(ws, c, "open_not_found: did_you_mean=Visual Studio Code")
            return (await until(ws, "error", code="instant"))["message"]

    message = asyncio.run(run())
    assert "I could not find an app called “Visul Studio”; did you mean “Visual Studio Code”?" in message


# ---------------------------------------------------------------- done check
def test_drive_open_is_done_when_the_app_comes_to_the_front(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            await send(ws, "client.state", held=[], frontmost_app="Finder")
            await send(ws, "input.text.append", text="open Calendar")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await ack(ws, c)
            await front(ws, "Calendar", c)
            return await end_of(ws)

    assert asyncio.run(run())["state"] == "done"


def test_drive_open_acknowledged_but_another_app_in_front_is_not_done(monkeypatch):
    # The open was acknowledged, but Finder is in front for an app: not done.
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            await send(ws, "client.state", held=[], frontmost_app="Finder")
            await send(ws, "input.text.append", text="open Calendar")
            opens = []
            for _ in range(2):  # the open, then the one retry
                c = (await until(ws, "computer.commands"))["cmds"][0]
                opens.append(c["line"])
                await ack(ws, c)
                await front(ws, "Finder", c)
            message = (await until(ws, "error", code="instant"))["message"]
            return opens, message, await end_of(ws)

    opens, message, end = asyncio.run(run())
    assert opens == ['open "Calendar"', 'open "Calendar"']
    assert end["state"] == "stopped", end
    assert "“Calendar” opened, but “Finder” is in front" in message


def test_a_folder_open_is_done_when_finder_comes_forward(monkeypatch):
    # Finder in front counts only when the client says it opened a folder.
    # The real client's focus there is the file list, never the folder's name.
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            await send(ws, "client.state", held=[], frontmost_app="Calendar")
            await send(ws, "input.text.append", text="open Downloads")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await opened(ws, c, open="folder")
            await send(
                ws,
                "client.state",
                held=[],
                frontmost_app="Finder",
                ax_focus=dict(role="AXOutline", title="list view", after_cmd=c["cmd_id"]),
            )
            return await end_of(ws)

    assert asyncio.run(run())["state"] == "done"


def test_finder_in_front_after_an_app_open_is_not_done(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("background", decider="fake") as (ws, s):
            await send(ws, "client.state", held=[], frontmost_app="Finder")
            await send(ws, "input.text.append", text="open Calendar")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await opened(ws, c, open="app")
            await front(ws, "Finder", c)
            return (await until(ws, "error", code="instant"))["message"], await end_of(ws)

    message, end = asyncio.run(run())
    assert end["state"] == "stopped" and "“Finder” is in front" in message


def test_a_background_open_under_another_name_checks_the_app_the_client_named(monkeypatch):
    # "open Taschenrechner" opens Calculator: the client names it (activate).
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("background", decider="fake") as (ws, s):
            await send(ws, "client.state", held=[], frontmost_app="Finder")
            await send(ws, "input.text.append", text="open Taschenrechner")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["activate"] is True
            await opened(ws, c, open="app", opened_app="Calculator")
            await front(ws, "Calculator", c)
            return await end_of(ws)

    assert asyncio.run(run())["state"] == "done"


@pytest.mark.parametrize("platform", ["windows", "linux"])
def test_clients_that_send_a_null_front_app_are_not_checked(monkeypatch, platform):
    # The Rust clients always send "frontmost_app": null outside Private mode.
    as_brain_host(monkeypatch, platform)

    async def run():
        async with client("drive", platform=platform, drive_consent=True) as (ws, s):
            await send(ws, "client.state", held=[], frontmost_app=None)
            await send(ws, "input.text.append", text="open Notepad")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await ack(ws, c)
            await send(ws, "client.state", held=[], frontmost_app=None)
            return await end_of(ws)

    assert asyncio.run(run())["state"] == "done"


def test_private_mode_is_not_checked(monkeypatch):
    # The Mac app leaves frontmost_app out while another app is in front
    # there, so the last name can be stale: no check, as before.
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.target_app = "Calendar"
            await send(ws, "client.state", held=[], frontmost_app="Calendar")
            await send(ws, "input.text.append", text="open Calendar")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await ack(ws, c)
            return await end_of(ws)

    assert asyncio.run(run())["state"] == "done"


def test_background_open_asks_to_bring_the_app_forward_once(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("background", decider="fake") as (ws, s):
            await send(ws, "client.state", held=[], frontmost_app="Finder")
            await send(ws, "input.text.append", text="open Calendar")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await ack(ws, c)
            await front(ws, "Calendar", c)
            end = await end_of(ws)
            return c, end, s.activate_open

    c, end, after = asyncio.run(run())
    assert c["activate"] is True and c["mode"] == "background"
    assert end["state"] == "done" and after is False


def test_background_open_left_behind_says_so(monkeypatch):
    # An older client ignores `activate`: the app stays behind, and the task says it.
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("background", decider="fake") as (ws, s):
            await send(ws, "client.state", held=[], frontmost_app="Finder")
            await send(ws, "input.text.append", text="open Calendar")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await ack(ws, c)
            await front(ws, "Finder", c)
            return (await until(ws, "error", code="instant"))["message"], await end_of(ws)

    message, end = asyncio.run(run())
    assert end["state"] == "stopped" and "switch to Drive" in message


def test_a_client_that_never_reports_the_front_app_is_not_checked(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            assert "frontmost_app" not in s.state
            await send(ws, "input.text.append", text="open Calendar")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await ack(ws, c)
            return await end_of(ws)

    assert asyncio.run(run())["state"] == "done"


def test_other_lines_never_carry_activate(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("background", decider="fake") as (ws, s):
            await send(ws, "input.text.append", text="scroll down")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            return c

    assert "activate" not in asyncio.run(run())
