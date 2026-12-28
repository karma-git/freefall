"""Client refusals that posted nothing are feedback, not the end of the task.

Drive: an `open` that found no app or folder. Background: a click in a
Chrome or Electron page that found nothing to press (background_web_click).

In Drive, `open "VS Code"` came back from the Mac app as
open_not_found and the task ended "command failed or denied". The app looked
the name up and opened nothing, before any pointer or key event, so the
planner gets one recovery turn and the task goes on.

Limits on that turn:
1. one recovery turn per name not found, never a loop;
2. the recovery turn never becomes a web search, a link or a download: the
   hint says so, and an `open` of a link is refused and the task stops;
3. every line still goes through the gate;
4. a misspelled name is recovered on that turn, and an app that is not
   installed stops cleanly with a plain message.
Every other Drive refusal still stops the task (tests/test_background_recovery.py).

No TCP, model or OS input: real WebSocket frames against a fake planner.
"""

import asyncio

import pytest

from freefall.safety.gate import SafetyGate
from freefall.server.dispatch import (
    DRIVE_HINTS,
    DRIVE_RECOVERABLE,
    RECOVERY_HINTS,
    not_installed,
    recoverable,
)
from brain_host import as_brain_host
from test_background_recovery import planner, refuse
from test_server import ack, client, send, until


@pytest.fixture
def gated(monkeypatch):
    """The lines the gate decided, in order."""
    lines = []
    finalize = SafetyGate.finalize

    async def recording(self, cmd, *a, **kw):
        lines.append(cmd.raw)
        return await finalize(self, cmd, *a, **kw)

    monkeypatch.setattr(SafetyGate, "finalize", recording)
    return lines


async def stopped_with(ws):
    return await until(ws, "task.updated", state="stopped")


def test_a_misspelled_app_is_recovered_on_the_one_turn(monkeypatch, gated):
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [['open "Visual Studo Code"'], ['open "Visual Studio Code"', 'done "opened it"']], seen)

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await send(ws, "input.text.append", text="open VS Code and start a new file")
            first = (await until(ws, "computer.commands"))["cmds"][0]
            assert first["line"] == 'open "Visual Studo Code"' and first["mode"] == "drive"
            await refuse(ws, first, "open_not_found")
            second = (await until(ws, "computer.commands"))["cmds"][0]
            assert second["line"] == 'open "Visual Studio Code"'
            await ack(ws, second)
            last = (await until(ws, "computer.commands"))["cmds"][0]
            assert last["line"] == 'done "opened it"'
            await ack(ws, last)
            await until(ws, "task.updated", state="done")
            assert not s.stopped

    asyncio.run(run())
    assert len(seen) == 2
    feedback = seen[1][1]
    assert feedback.count('open "Visual Studo Code" did not run (open_not_found)') == 1
    assert DRIVE_HINTS["open_not_found"] in feedback
    # The hint offers the app's right name only, never the web.
    assert "Do not search the web, open a link or download" in feedback
    assert "example.com" not in feedback and "https" not in DRIVE_HINTS["open_not_found"]
    # Both opens went through the gate.
    assert 'open "Visual Studo Code"' in gated and 'open "Visual Studio Code"' in gated


def test_an_app_that_is_not_installed_stops_cleanly_after_one_turn(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [['open "Nonexistent"'], ['open "Nonexistent App"'], ['open "Nonexistent Pro"']], seen)

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            s.cfg.max_turns = 10
            await send(ws, "input.text.append", text="open Nonexistent and make a new note")
            for _ in range(2):
                c = (await until(ws, "computer.commands"))["cmds"][0]
                await refuse(ws, c, "open_not_found")
            return await stopped_with(ws)

    stopped = asyncio.run(run())
    assert len(seen) == 2, "one recovery turn, never a loop"
    assert not_installed("Nonexistent") in str(stopped)


@pytest.mark.parametrize(
    "instead",
    [
        'open "https://slack.com/downloads"',
        'open "slack.com"',
        'open "https://www.google.com/search?q=slack+app"',
        'open "http://example.org/Slack.dmg"',
    ],
)
def test_the_recovery_turn_never_opens_a_link_instead(monkeypatch, gated, instead):
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [['open "Slack"'], [instead, 'done "downloaded it"']], seen)
    sent = []

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await send(ws, "input.text.append", text="open Slack and message the team")
            first = (await until(ws, "computer.commands"))["cmds"][0]
            await refuse(ws, first, "open_not_found")
            stopped = await stopped_with(ws)
            sent.extend(l for l in s.acted)
            return stopped

    stopped = asyncio.run(run())
    assert len(seen) == 2
    assert not_installed("Slack") in str(stopped)
    assert instead not in gated, "refused before the gate: no command id, nothing sent"
    assert not any(instead in str(a) for a in sent)


def test_a_link_still_opens_once_a_line_ran(monkeypatch):
    # The guard holds only until a line runs: after the right app opened,
    # an ordinary link in the same task is fine.
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(
        monkeypatch,
        [['open "Safar"'], ['open "Safari"'], ['open "https://example.org"', 'done "opened"']],
        seen,
    )

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await send(ws, "input.text.append", text="open Safari and then example.org")
            first = (await until(ws, "computer.commands"))["cmds"][0]
            await refuse(ws, first, "open_not_found")
            second = (await until(ws, "computer.commands"))["cmds"][0]
            assert second["line"] == 'open "Safari"'
            await ack(ws, second)
            link = (await until(ws, "computer.commands"))["cmds"][0]
            assert link["line"] == 'open "https://example.org"'
            await ack(ws, link)
            last = (await until(ws, "computer.commands"))["cmds"][0]
            await ack(ws, last)
            await until(ws, "task.updated", state="done")

    asyncio.run(run())


def test_drive_recovers_only_from_open_not_found():
    assert DRIVE_RECOVERABLE == {"open_not_found"}
    assert recoverable("open_not_found", "drive") == DRIVE_HINTS["open_not_found"]
    assert recoverable("open_not_found: no such app", "drive") == DRIVE_HINTS["open_not_found"]
    for code in set(RECOVERY_HINTS) - DRIVE_RECOVERABLE:
        assert recoverable(code, "drive") is None, code
    for error in ("open_failed", "stale_target", "deny", "", None):
        assert recoverable(error, "drive") is None
    assert recoverable("open_not_found", "guide") is None
    # Background and dry-run keep their hint, which offers no link either.
    assert recoverable("open_not_found", "background") == RECOVERY_HINTS["open_not_found"]
    assert recoverable("open_not_found", "background") == recoverable("open_not_found", "dry-run")
    assert "example.com" not in RECOVERY_HINTS["open_not_found"]


@pytest.mark.usefixtures("unnamed_points_run")
def test_background_web_click_gets_a_recovery_turn(monkeypatch):
    # The Mac app: a Background click in a Chrome or Electron page that found
    # nothing to press comes back as background_web_click, not "Clicked".
    # Nothing was posted, so the planner is told why and the task goes on.
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [["click 10 10"], ['done "clicked the link"']], seen)

    async def run():
        async with client("background", platform="macos") as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await send(ws, "input.text.append", text="open the first result in Chrome")
            first = (await until(ws, "computer.commands"))["cmds"][0]
            assert first["line"] == "click 10 10"
            await refuse(ws, first, "background_web_click")
            last = (await until(ws, "computer.commands"))["cmds"][0]
            assert last["line"] == 'done "clicked the link"'
            await ack(ws, last)
            await until(ws, "task.updated", state="done")

    asyncio.run(run())
    assert len(seen) == 2
    assert "click 10 10 did not run (background_web_click)" in seen[1][1]
    assert RECOVERY_HINTS["background_web_click"] in seen[1][1]
    assert recoverable("background_web_click", "drive") is None  # Drive never gets it: fail closed


def test_drive_open_of_a_bare_domain_then_done_finishes(monkeypatch):
    # The client opened https://youtube.com in Chrome. The loop must know a
    # site opened, not an app called "youtube.com": its done check compared
    # that name with the front app and refused every done until max_turns.
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [['open "youtube.com"', 'done "opened YouTube"']], seen)

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            s.cfg.max_turns = 4
            await send(ws, "client.state", held=[], frontmost_app="Google Chrome")
            await send(ws, "input.text.append", text="open youtube.com and play the first video")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"] == 'open "https://youtube.com"'
            await ack(ws, c)
            last = (await until(ws, "computer.commands"))["cmds"][0]
            assert last["line"] == 'done "opened YouTube"'
            await ack(ws, last)
            await until(ws, "task.updated", state="done")

    asyncio.run(run())
    assert len(seen) == 1


def test_drive_opens_a_bare_domain_once_not_a_tab_per_turn(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [['open "youtube.com"'], ['open "youtube.com"', 'done "opened"']], seen)
    opens = []

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            s.cfg.max_turns = 4
            await send(ws, "client.state", held=[], frontmost_app="Google Chrome")
            await send(ws, "input.text.append", text="open youtube.com and play the first video")
            while True:
                c = (await until(ws, "computer.commands"))["cmds"][0]
                if c["line"].startswith("open"):
                    opens.append(c["line"])
                await ack(ws, c)
                if c["line"].startswith("done"):
                    break
            await until(ws, "task.updated", state="done")

    asyncio.run(run())
    assert opens == ['open "https://youtube.com"'], "the repeat was skipped: one tab"


def test_the_name_not_found_carries_only_through_the_routine_hand_off(monkeypatch):
    # carry_not_found is called at the routine hand-off only (Session.plan);
    # carry_sends, which also starts the next task of a list, never carries it.
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            replayed = s.brain(planning=True)
            replayed._not_found = (0, "Slack")
            handed = s.brain(planning=True)
            handed.carry_sends(replayed)
            handed.carry_not_found(replayed)
            listed = s.brain(planning=True)
            listed.carry_sends(handed)
            return handed._not_found, listed._not_found

    assert asyncio.run(run()) == ((0, "Slack"), None)


async def drive_lines(ws, until_line, refuse_first=None, limit=12):
    """Answer the client's side: refuse the first line equal to
    `refuse_first` with open_not_found, acknowledge the rest, and return the
    lines in order once `until_line` was acknowledged."""
    lines = []
    for _ in range(limit):
        c = (await until(ws, "computer.commands"))["cmds"][0]
        lines.append(c["line"])
        if c["line"] == refuse_first and lines.count(c["line"]) == 1:
            await refuse(ws, c, "open_not_found")
        else:
            await ack(ws, c)
        if c["line"] == until_line:
            return lines
    raise AssertionError(lines)


@pytest.mark.parametrize(
    "front, written, sent",
    [
        ("Google Chrome", 'open "claude.ai"', 'open "https://claude.ai"'),
        ("Finder", 'open "logo.ai"', 'open "logo.ai"'),  # a file next to Finder
        ("Google Chrome", 'open "main.tf"', 'open "main.tf"'),
        ("Google Chrome", 'open "build.mk"', 'open "build.mk"'),
        ("Google Chrome", 'open "view.mm"', 'open "view.mm"'),
    ],
)
def test_drive_opens_a_site_or_a_file_by_its_name(monkeypatch, front, written, sent):
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [[written, 'done "opened"']], seen)

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            s.cfg.max_turns = 3
            await send(ws, "client.state", held=[], frontmost_app=front)
            await send(ws, "input.text.append", text="open it and read the first lines")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            await ack(ws, c)
            return c["line"]

    # A site goes as its link; a file name goes as written, for the app to
    # open (what it then shows is the app's done check, not this one).
    assert asyncio.run(run()) == sent


def test_a_name_not_found_in_one_task_of_a_list_does_not_follow_into_the_next(monkeypatch):
    # Task 1 opens a misspelled app, its recovery turn says it is not there
    # and ends; task 2 opens a site, which must not be refused with task 1's
    # message (carry_sends also starts the next task of a list).
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(
        monkeypatch,
        [
            ['open "Visual Studo Code"'],
            ['say "That app is not installed."', 'done "not installed"'],
            ['open "youtube.com"', 'done "opened YouTube"'],
        ],
        seen,
    )

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            s.cfg.max_turns = 4
            await send(ws, "client.state", held=[], frontmost_app="Google Chrome")
            await send(
                ws,
                "input.text.append",
                text="1. open Visual Studo Code and start a file\n2. open youtube.com and play a video\n"
                "keep going if one fails",
            )
            return await drive_lines(ws, 'done "opened YouTube"', refuse_first='open "Visual Studo Code"')

    lines = asyncio.run(run())
    assert lines[0] == 'open "Visual Studo Code"'
    assert 'open "https://youtube.com"' in lines, lines
    assert lines[-1] == 'done "opened YouTube"'


def test_only_a_routine_step_s_miss_carries_over(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    class Earlier:
        _sent = []

        def __init__(self, missed):
            self._not_found = missed

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            out = []
            for missed in [(0, "Slack"), (2, "Slack"), None]:
                b = s.brain(planning=True)
                b.carry_sends(Earlier(missed))
                out.append(b._not_found)
            return out

    # carry_sends never carries the name, whatever turn set it.
    assert asyncio.run(run()) == [None, None, None]


@pytest.mark.parametrize(
    "instead, opens",
    [
        ('open "https://claude.ai"', True),  # the missed name's own site
        ('open "https://www.claude.ai/new"', True),
        ('open "slack.com"', False),  # any other site is still refused
        ('open "https://claude.ai.example.org"', False),
    ],
)
def test_a_bare_domain_read_as_a_file_may_open_its_own_site(monkeypatch, gated, instead, opens):
    # Finder in front: "claude.ai" went as a file name and the client found
    # no such file. The recovery turn may open https://claude.ai, nothing else.
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [['open "claude.ai"'], [instead, 'done "opened"']], seen)

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            s.cfg.max_turns = 3
            await send(ws, "client.state", held=[], frontmost_app="Finder")
            await send(ws, "input.text.append", text="open claude.ai and start a new chat")
            first = (await until(ws, "computer.commands"))["cmds"][0]
            assert first["line"] == 'open "claude.ai"'
            await refuse(ws, first, "open_not_found")
            if not opens:
                return None, await stopped_with(ws)
            lines = [first["line"]]
            for _ in range(2):
                c = (await until(ws, "computer.commands"))["cmds"][0]
                lines.append(c["line"])
                await ack(ws, c)
            await until(ws, "task.updated", state="done")
            return lines, None

    lines, stopped = asyncio.run(run())
    if opens:
        assert lines[1] == instead and lines[2] == 'done "opened"'
        assert instead in gated
    else:
        assert not_installed("claude.ai") in str(stopped)
        assert instead not in gated


def test_a_stale_front_app_report_is_ignored(monkeypatch):
    # Finder was in front, then `open "Safari"` moved focus and no newer
    # report came: "logo.ai" is judged with the front app unknown (a site),
    # not as a file next to the Finder of the old report.
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [['open "Safari"'], ['open "logo.ai"', 'done "opened"']], seen)

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            s.cfg.max_turns = 3
            await send(ws, "client.state", held=[], frontmost_app="Finder")
            await send(ws, "input.text.append", text="open Safari and then logo.ai")
            return await drive_lines(ws, 'done "opened"')

    lines = asyncio.run(run())
    assert lines == ['open "Safari"', 'open "https://logo.ai"', 'done "opened"'], lines


def test_link_front_reads_only_a_fresh_report_or_the_background_app(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            await send(ws, "client.state", held=[], frontmost_app="Finder")
            await until_state(s, "Finder")
            b = s.brain(planning=True)
            fresh = b.link_front()
            s.focus_moved_t = s.state_t  # a line moved focus just after the report
            stale = b.link_front()
            s.mode, s.target_app = "background", "Google Chrome"
            shared = b.link_front()
            return fresh, stale, shared

    assert asyncio.run(run()) == ("Finder", None, "Google Chrome")


async def until_state(s, front, tries=100):
    for _ in range(tries):
        if s.state.get("frontmost_app") == front:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(s.state)


@pytest.mark.parametrize("name", ["invoice.zip", "main.py", "main.tf", "invoice.mov"])
def test_a_file_name_not_found_has_no_site_of_its_own(monkeypatch, gated, name):
    # A file-like name is not a bare domain: after "invoice.zip" was not
    # found, https://invoice.zip is a link like any other and is refused.
    as_brain_host(monkeypatch, "macos")
    seen = []
    instead = f'open "https://{name}"'
    planner(monkeypatch, [[f'open "{name}"'], [instead, 'done "opened"']], seen)

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            s.cfg.max_turns = 3
            await send(ws, "client.state", held=[], frontmost_app="Finder")
            await send(ws, "input.text.append", text=f"open {name} and read it")
            first = (await until(ws, "computer.commands"))["cmds"][0]
            assert first["line"] == f'open "{name}"'
            await refuse(ws, first, "open_not_found")
            return await stopped_with(ws)

    stopped = asyncio.run(run())
    assert len(seen) == 2
    assert not_installed(name) in str(stopped)
    assert instead not in gated, "refused before the gate"


def test_a_routine_step_refused_as_not_found_keeps_the_link_block_after_the_hand_off(tmp_path, monkeypatch):
    # Through Session.plan: a routine step comes back open_not_found (a
    # routine only presses, focuses and types, so this is a client reply the
    # server must still fail closed on). The planner that takes over may not
    # turn the miss into a link: carry_not_found at the hand-off keeps the block.
    from freefall.server.session import Session
    from test_routines import app

    as_brain_host(monkeypatch, "macos")
    seen = []
    create = Session.create

    async def with_consent(self, data):
        self.cfg.drive_allowed = True  # the brain's own config allows Drive for this client
        self.cfg.provider = "openrouter:test/planner"  # get_provider is the fake planner below
        return await create(self, dict(data, drive_consent=True))

    monkeypatch.setattr(Session, "create", with_consent)

    async def run():
        async with app(tmp_path, monkeypatch, mode="drive", platform="macos") as c:
            planner(monkeypatch, [['open "https://example.org"', 'done "opened"']], seen)
            await c.register()
            c.reply = {"ok": False, "error": "open_not_found"}
            done = await c.ask()
            return done, c.lines, len(seen)

    done, lines, calls = asyncio.run(run())
    assert calls == 1, "the hand-off ran the planner"
    assert done["state"] == "stopped", done
    assert lines == ['type #1 "Jev"'], "the link never went out"
