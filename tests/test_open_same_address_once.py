"""The same address opened again right after it opened is skipped, not a new tab.

A public review: "Safari, open YouTube" opened the same tab four times back
to back. Each `open "https://..."` opens a new tab, and each new tab changes the
screen, so the turn repeat guard counted every copy as progress.

Now an `open` of the address the last acting line opened, less than
OPEN_AGAIN_S ago, is skipped like a repeated action, and the model is told
the page is open and to write done if that was the task. Any other acting
line in between (a click, another open) makes the address open normally. An
app name is not an address: opening an app twice only brings it forward.
Fake planner and a fake client: no browser opens.
"""

import asyncio

import pytest
import json

from freefall.brain.loop import OPEN_AGAIN_S, open_address
from freefall.commands import parse_line
from freefall.providers.fake import FakeProvider

from brain_host import as_brain_host
from test_brain import make
from test_elements import client
from test_server import frame, send

YOUTUBE = 'open "https://www.youtube.com"\n'
OPENED = 'open "https://www.youtube.com"'
TAB_COLORS = ("red", "green", "blue", "yellow", "black", "gray")


async def run_task(monkeypatch, script, task="Safari, open YouTube", max_turns=4, step_done=0.0, fail_first=False):
    """Run `task` with the fake planner writing `script` (one reply per turn).
    Every line is acknowledged (the first as failed with `fail_first`) and
    followed by a changed frame (a new tab changes the screen). Returns (lines
    that reached the client, the planner prompts, the task's final state)."""
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", f'{{"risk": 0, "step_done": {step_done}}}')
    planner = FakeProvider(script=script)
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
    as_brain_host(monkeypatch, "macos")
    # A scripted planner only runs in dry-run; name a real model (stand-in key) and route it to the fake one.
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    ran, state = [], None
    async with client(mode="background", target=None, decider="fake", platform="macos") as (ws, s):
        s.cfg.provider = "openai:gpt-test"
        s.cfg.max_turns = max_turns
        await send(ws, "input.text.append", text=task)
        async with asyncio.timeout(10):
            while state is None:
                event = json.loads(await ws.recv())
                kind, data = event["type"], event["data"]
                if kind == "computer.commands":
                    for c in data["cmds"]:
                        ran.append(c["line"])
                        if fail_first and len(ran) == 1:
                            result = dict(cmd_id=c["cmd_id"], at=1, ok=False, error="open_not_found")
                        else:
                            result = dict(cmd_id=c["cmd_id"], at=1, ok=True)
                            if c["line"].startswith("open "):
                                result["observed"] = {"open": "url"}
                        await send(ws, "computer.command.results", results=[result])
                        # The new tab's frame, sent as the Mac, Windows and Linux
                        # clients send every frame: the JPEG, then its
                        # media.frame.meta (display 7, like the first frame
                        # client() sends). A frame pushed into the ring with no
                        # metadata after one that had it is refused as stale
                        # (WireSink, public #324): no real client sends that.
                        seq = 17 + len(ran)
                        await ws.send(frame(seq, color=TAB_COLORS[len(ran) % len(TAB_COLORS)]))
                        await send(ws, "media.frame.meta", seq=seq, display=7)
                elif kind == "task.updated" and data.get("state") in ("done", "failed", "stopped", "cancelled"):
                    state = (data["state"], " ".join(data.get("notes") or []))
    prompts = [str(c["messages"][1].content) for c in planner.calls]
    return ran, prompts, state


def test_the_same_address_four_turns_running_opens_once_and_says_why(monkeypatch):
    ran, prompts, (state, notes) = asyncio.run(run_task(monkeypatch, [YOUTUBE] * 4))
    assert ran.count(OPENED) == 1, ran
    assert any("If opening it was the task, write done" in p for p in prompts)
    # No repeat warning that contradicts it ("They did not finish the task").
    assert not any("exactly the same actions" in p for p in prompts)
    assert state == "stopped" and "the page was already open" in notes, notes


def test_done_after_the_skip_finishes_the_task(monkeypatch):
    script = [YOUTUBE, YOUTUBE + 'done "YouTube is open"\n']
    ran, _, (state, _) = asyncio.run(run_task(monkeypatch, script, step_done=1.0))
    assert ran.count(OPENED) == 1 and state == "done", (ran, state)


@pytest.mark.usefixtures("unnamed_points_run")
def test_two_copies_in_one_reply_open_once_and_the_rest_runs(monkeypatch):
    ran, _, _ = asyncio.run(run_task(monkeypatch, [YOUTUBE * 2 + "click 10 10\n"], max_turns=1))
    assert ran.count(OPENED) == 1 and "click 10 10" in ran, ran


@pytest.mark.usefixtures("unnamed_points_run")
def test_going_back_to_the_page_after_a_click_opens_it_again(monkeypatch):
    ran, _, _ = asyncio.run(run_task(monkeypatch, [YOUTUBE, "click 10 10\n" + YOUTUBE], max_turns=2))
    assert ran.count(OPENED) == 2, ran


def test_a_failed_open_is_not_remembered(monkeypatch):
    ran, _, _ = asyncio.run(run_task(monkeypatch, [YOUTUBE] * 2, max_turns=2, fail_first=True))
    assert ran.count(OPENED) == 2, ran


def test_different_addresses_each_open(monkeypatch):
    script = ['open "https://www.youtube.com"\nopen "https://github.com"\nopen "https://www.youtube.com"\n']
    ran, _, _ = asyncio.run(run_task(monkeypatch, script, max_turns=1))
    assert ran == [OPENED, 'open "https://github.com"', OPENED], ran


def test_an_app_opened_twice_is_not_an_address(monkeypatch):
    ran, _, _ = asyncio.run(run_task(monkeypatch, ['open "Safari"\n'] * 2, task="open Safari and wait", max_turns=2))
    assert ran.count('open "Safari"') == 2, ran


def test_the_same_address_after_the_window_opens_again():
    """A tab the user closed can be opened again once the page had time to load."""
    brain, _, _, _ = make('done "x"\n', dry_run=False)
    cmd = parse_line(OPENED)
    now = brain.clock.now()
    brain._last_open_url = (open_address("https://www.youtube.com"), now - 5)
    assert 4 < brain._opened_again(cmd) < 6
    brain._last_open_url = (open_address("https://www.youtube.com"), now - OPEN_AGAIN_S - 1)
    assert brain._opened_again(cmd) is None
    assert brain._opened_again(parse_line('open "Safari"')) is None
    dry, _, _, _ = make('done "x"\n')
    dry._last_open_url = (open_address("https://www.youtube.com"), now)
    assert dry._opened_again(cmd) is None  # dry run opens nothing


def test_one_address_however_it_is_written():
    assert open_address("https://WWW.YouTube.com/") == open_address(" https://www.youtube.com ")
    assert open_address("https://example.com/Path") != open_address("https://example.com/path")
    assert open_address("https://example.com/a") != open_address("https://example.com/b")
    assert open_address("mailto:anna@example.com") != open_address("mailto:bob@example.com")
