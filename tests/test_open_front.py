"""Background tasks that only open an app end with it in front, and
Background clicks that change nothing twice ask for Drive.

- (A) A Background planner task whose only acting lines are `open` of an app
  or folder sends its last open once more with `activate` at the end, and is
  done only when a fresh frontmost report names the app (as an instant open
  is, Session.run_instant). A task with any other acting line is unchanged.
  "switch to <app>" is an instant open.
- (N) A click or Return posted to the process (observed.via pid-events) that
  changes nothing on screen, twice in one Background task, asks Drive with
  reason pointer. Once is not enough, and AX lines never count.

Real WebSocket frames against a scripted planner. No model, network or OS input."""

import asyncio

import pytest

from brain_host import as_brain_host
from test_drive_ask import ASKS, Wire, ack, consent, planner, started
from test_server import client, send

from freefall import instant
from freefall.server import dispatch
from freefall.server.session import Session


@pytest.fixture(autouse=True)
def short_waits(monkeypatch):
    monkeypatch.setattr(Session, "INSTANT_FRONT_WAIT_S", 1.2)


async def front(ws, app, c):
    """The client's report after line `c` ran: `app` in front."""
    await send(
        ws,
        "client.state",
        held=[],
        frontmost_app=app,
        ax_focus=dict(role="AXWindow", title=app, after_cmd=c["cmd_id"]),
    )


OPENED_NOTES = dict(open="app", opened_app="Notes", via="workspace")


def test_switch_to_an_app_is_an_instant_open():
    assert instant.match("switch to Safari").kind == "open"
    assert instant.match("Switch to the Notes app please").text == "Notes"
    assert instant.match("switch to the next tab").kind == "press"
    for text in (
        "switch to drive mode",
        "switch to Drive",
        "switch to dark mode",
        "switch to it",
        "switch to google.com",
        "switch to safari and open gmail",
        "switch to another window",
    ):
        assert instant.match(text) is None, text


def test_switch_to_never_reads_a_folder_of_home(tmp_path):
    (tmp_path / "Projects").mkdir()
    assert instant.match("open my Projects folder", home=tmp_path) == instant.Intent("open", text="~/Projects")
    assert instant.match("switch to my Projects folder", home=tmp_path) == instant.Intent(
        "open", text="Projects", switch=True
    )


def test_background_switch_to_brings_the_app_forward(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("background", decider="fake") as (ws, s):
            w = Wire(ws)
            await send(ws, "client.state", held=[], frontmost_app="Finder")
            await send(ws, "input.text.append", text="switch to Calendar")
            c = await w.command()
            await ack(ws, c, observed=dict(open="app", opened_app="Calendar", via="workspace"))
            await front(ws, "Calendar", c)
            return c, await w.until("task.updated", state="done")

    c, _ = asyncio.run(run())
    assert c["line"] == 'open "Calendar"' and c["activate"] is True and c["mode"] == "background"


def run_open_only(monkeypatch, turns, answer):
    """A Background planner task; `answer(ws, w, c)` answers each line and
    returns False once the task's last line was answered."""
    as_brain_host(monkeypatch, "macos")
    planner(monkeypatch, turns, seen := [])

    async def run():
        async with client("background", **ASKS) as (ws, s):
            s.cfg.app_response_timeout_s = 0.3
            w = started(s, ws)
            await consent(ws)
            await send(ws, "client.state", held=[], frontmost_app="Code")
            await send(ws, "input.text.append", text="bring up my notes")
            while True:
                c = await w.command()
                if not await answer(ws, w, c):
                    break
            end = await w.until_any("task.updated", timeout=5)
            while end["data"].get("state") not in ("done", "stopped"):
                end = await w.until_any("task.updated", timeout=5)
            return w, end["data"], s

    return asyncio.run(run()), seen


@pytest.mark.parametrize("comes_forward", [True, False])
def test_an_open_only_planner_task_brings_the_app_forward_once(monkeypatch, comes_forward):
    sent = []

    async def answer(ws, w, c):
        sent.append(c)
        if c["line"].startswith("open"):
            await ack(ws, c, observed=OPENED_NOTES)
            if c.get("activate"):
                await front(ws, "Notes" if comes_forward else "Code", c)
                return False
            await front(ws, "Code", c)  # Background opens it behind
            return True
        await ack(ws, c)
        return True

    (w, end, s), _ = run_open_only(monkeypatch, [['open "Notes"'], ['done "Notes is open"']], answer)
    opens = [c for c in sent if c["line"] == 'open "Notes"']
    assert [c.get("activate") for c in opens] == [None, True], "only the final open activates"
    assert all(c["mode"] == "background" for c in opens)
    assert s.activate_open is False
    if comes_forward:
        assert end["state"] == "done"
    else:
        assert end["state"] == "stopped"
        errors = [f["data"]["message"] for f in w.frames if f["type"] == "error"]
        assert any("switch to Drive" in m and "Code" in m for m in errors), errors


def test_a_task_with_other_actions_never_activates(monkeypatch):
    sent = []

    async def answer(ws, w, c):
        sent.append(c)
        if c["line"].startswith("open"):
            await ack(ws, c, observed=OPENED_NOTES)
            await front(ws, "Code", c)
            return True
        await ack(ws, c, observed=dict(via="pid-events"))
        return not c["line"].startswith("done")

    (w, end, s), _ = run_open_only(
        monkeypatch, [['open "Notes"'], ["click 40 40"], ['done "clicked in Notes"']], answer
    )
    assert not any(c.get("activate") for c in sent)
    assert [c["line"] for c in sent if c["line"].startswith("open")] == ['open "Notes"']


def test_a_link_opened_too_or_a_refused_line_never_activates(monkeypatch):
    sent = []

    async def answer(ws, w, c):
        sent.append(c)
        if c["line"].startswith('open "https'):
            await ack(ws, c, observed=dict(open="url", via="workspace"))
        elif c["line"].startswith("open"):
            await ack(ws, c, observed=OPENED_NOTES)
            await front(ws, "Code", c)
        else:
            await ack(ws, c)
        return not c["line"].startswith("done")

    run_open_only(monkeypatch, [['open "https://example.com"'], ['open "Notes"'], ['done "both open"']], answer)
    assert not any(c.get("activate") for c in sent)
    sent.clear()
    # The brain refuses a system shortcut in Background (with the Drive ask
    # it asks; this client has none): the task meant more than opening.
    as_brain_host(monkeypatch, "macos")
    planner(monkeypatch, [["press cmd+space"], ['open "Notes"'], ['done "Notes is open"']], [])

    async def run():
        async with client("background", platform="macos") as (ws, s):
            s.cfg.app_response_timeout_s = 0.3
            w = started(s, ws)
            await send(ws, "client.state", held=[], frontmost_app="Code")
            await send(ws, "input.text.append", text="bring up my notes")
            while True:
                c = await w.command()
                sent.append(c)
                if c["line"].startswith("open"):
                    await ack(ws, c, observed=OPENED_NOTES)
                    await front(ws, "Code", c)
                else:
                    await ack(ws, c)
                if c["line"].startswith("done"):
                    break
            await w.until("task.updated", state="done", timeout=5)

    asyncio.run(run())
    assert [c["line"] for c in sent] == ['open "Notes"', 'done "Notes is open"']
    assert not any(c.get("activate") for c in sent)


def test_switch_to_a_name_no_app_has_goes_to_the_planner(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [['done "the keyboard is set to English"']], seen)

    async def run():
        async with client("background", platform="macos") as (ws, s):
            w = started(s, ws)
            await send(ws, "client.state", held=[], frontmost_app="Finder")
            await send(ws, "input.text.append", text="switch to Klingon")
            c = await w.command()
            assert c["line"] == 'open "Klingon"'
            await ack(ws, c, ok=False, error="open_not_found")
            last = await w.command()
            await ack(ws, last)
            return last, await w.until("task.updated", state="done", timeout=5)

    last, _ = asyncio.run(run())
    assert last["line"].startswith("done") and seen, "the planner took the request"
    # The task's note says the open found nothing; no hint steers the model to an app name.
    hints = (dispatch.RECOVERY_HINTS["open_not_found"], dispatch.DRIVE_HINTS["open_not_found"])
    assert not any(h in text for h in hints for text in seen)


# ---------------------------------------------------------------- N
def no_effect_task(monkeypatch, turns, via):
    as_brain_host(monkeypatch, "macos")
    planner(monkeypatch, turns, [])

    async def run():
        async with client("background", **ASKS) as (ws, s):
            s.cfg.app_response_timeout_s = 0.3
            w = started(s, ws)
            await consent(ws)
            await send(ws, "input.text.append", text="press the play button")
            while True:
                event = await w.until_any("computer.commands", "drive.request", "task.updated", timeout=6)
                if event["type"] == "drive.request":
                    return w, event["data"]
                if event["type"] == "task.updated" and event["data"].get("state") in ("done", "stopped"):
                    return w, None
                if event["type"] == "computer.commands":
                    await ack(ws, event["data"]["cmds"][0], observed=dict(via=via))

    return asyncio.run(run())


@pytest.mark.usefixtures("unnamed_points_run")
def test_two_clicks_that_change_nothing_ask_for_drive(monkeypatch):
    w, ask = no_effect_task(
        monkeypatch, [["click 40 40"], ["click 80 80"], ["click 120 120"], ['done "x"']], "pid-events"
    )
    assert ask is not None and ask["reason"] == "pointer" and ask["summary"] == dispatch.DRIVE_ASKS["pointer"]
    lines = [c["line"] for c in w.commands()]
    assert lines == ["click 40 40", "click 80 80"], "asked after the second, before a third"


@pytest.mark.usefixtures("unnamed_points_run")
def test_one_click_that_changes_nothing_does_not_ask(monkeypatch):
    w, ask = no_effect_task(monkeypatch, [["click 40 40"], ['done "x"']], "pid-events")
    assert ask is None and "drive.request" not in w.kinds("drive.request")


@pytest.mark.usefixtures("unnamed_points_run")
def test_ax_lines_that_change_nothing_never_ask(monkeypatch):
    w, ask = no_effect_task(
        monkeypatch, [["click 40 40"], ["click 80 80"], ["click 120 120"], ['done "x"']], "ax-press"
    )
    assert ask is None
