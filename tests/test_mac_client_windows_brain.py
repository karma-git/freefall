"""A Mac client talking to a brain that runs on Windows (#511).

The Mac app accepts any ws:// or wss:// brain address, so its brain can run
on a Windows PC. A brain on Windows parses the key name `delete` as forward
delete (act/keys.py), whatever platform the client named, and a client that
names no platform gets the brain's own OS. The Mac app names "macos" in
session.create, and the macOS delete combos (Cmd+Delete moves to Trash) must
still ask there. No model calls, no network, no OS input.
"""

import asyncio

import pytest
from brain_host import as_brain_host

from freefall.commands import parse_line
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.safety.gate import SafetyGate
from freefall.server.session import Session

# What the Mac app sends in Background mode (SessionCreate in
# app/Sources/FreefallCore/Protocol.swift, ClientSession.opened).
MAC_APP_CREATE = {
    "client": "Freefall.app/0.3",
    "displays": [{"id": 1, "width_pt": 1512, "height_pt": 982, "scale": 2, "origin": [0, 0]}],
    "modes": ["dry-run", "background"],
    "mode": "background",
    "input_backend": "ax+pid",
    "capture": "screen",
    "capabilities": ["ax.query", "ax.elements", "live", "voice.out"],
    "platform": "macos",
    "drive_consent": False,
}


@pytest.fixture
def mac_gate_on_windows_brain(monkeypatch):
    """A macOS client's gate in a brain that runs on Windows."""
    as_brain_host(monkeypatch, "windows")
    return SafetyGate(FakeDecider({"risk": 0}), platform="macos")


def verdict(gate, line, held=()):
    return asyncio.run(gate.assess(parse_line(line), None, "Task: x", held=held))


def test_the_mac_apps_session_on_a_windows_brain_asks_before_cmd_delete(monkeypatch):
    as_brain_host(monkeypatch, "windows")

    async def run():
        s = Session(Config(provider="fake", decider="fake"))
        try:
            await s.create(dict(MAC_APP_CREATE))
            brain = s.brain()
            line = parse_line("press cmd+delete")
            assert line.args["keys"][-1] == "forwarddelete"  # what a Windows brain reads
            return s.platform, brain.cfg.platform, brain.gate.platform, await brain.gate.assess(line, None, "Task: x")
        finally:
            s.tasks.close()

    platform, planner, gate_platform, v = asyncio.run(run())
    assert (platform, planner, gate_platform) == ("macos", "macos", "macos")
    assert v.action == "confirm" and "delete" in v.reason, v


# Typed into Terminal: on a Windows brain these were denied by windows_deny for
# every client; with the Mac rules they must still deny, on either brain.
RECURSIVE_OR_ALL_RM = [
    "rm -r ~/x",
    "rm -R ~/x",
    "rm --recursive ~/x",
    "rm *",
    "rm -f -r ~/x",
    "/bin/rm ./*",
    "git status; rm -r ~/x",
    "git status && rm -r ~/x",
    # git, then rm -r on the next line: two commands (the type line's \n and \r).
    "git\\nrm -r ~/x",
    "git\\r\\nrm -r dir",
    "git;rm -r dir",
]


@pytest.mark.parametrize("host", ["windows", "macos"])
@pytest.mark.parametrize("text", RECURSIVE_OR_ALL_RM)
def test_the_mac_apps_session_denies_recursive_and_all_files_rm(monkeypatch, host, text):
    as_brain_host(monkeypatch, host)

    async def run():
        s = Session(Config(provider="fake", decider="fake"))
        try:
            await s.create(dict(MAC_APP_CREATE))
            gate = s.brain().gate
            return gate.platform, await gate.assess(parse_line(f'type "{text}\\n"'), None, "Task: x")
        finally:
            s.tasks.close()

    platform, v = asyncio.run(run())
    assert platform == "macos"
    assert v.action == "deny" and v.reason == "dangerous shell text", (text, v)


@pytest.mark.parametrize("text", ["git\nrm -r ~/x", "git\r\nrm -r dir", "git\rrm -r dir", "git;rm -r dir"])
def test_rm_after_git_on_its_own_line_still_denies(text):
    from freefall.safety.gate import DENY_TEXT, normalize_for_deny

    assert DENY_TEXT.search(normalize_for_deny(text)), text


@pytest.mark.parametrize(
    "text",
    [
        "rm x.txt",
        "rm *.log",
        "ls -r",
        "echo rm",
        "trim -r x",
        "git rm -r --cached x",
        "git rm -r dir",
        "git  rm -r dir",
    ],
)
def test_other_rm_lines_are_not_this_deny(text):
    # git rm keeps what it removes in git: it stays under the Return ask.
    from freefall.safety.gate import DENY_TEXT, normalize_for_deny

    assert not DENY_TEXT.search(normalize_for_deny(text)), text


@pytest.mark.parametrize("line", ["press cmd+delete", "press cmd+shift+delete", "press cmd+option+delete"])
def test_mac_delete_shortcuts_ask_on_a_windows_brain(mac_gate_on_windows_brain, line):
    assert parse_line(line).args["keys"][-1] == "forwarddelete"  # what a Windows brain reads
    v = verdict(mac_gate_on_windows_brain, line)
    assert v.action == "confirm" and "delete" in v.reason


def test_held_cmd_then_delete_asks_on_a_windows_brain(mac_gate_on_windows_brain):
    gate = mac_gate_on_windows_brain
    assert parse_line("press delete").args["keys"] == ["forwarddelete"]
    assert verdict(gate, "press delete", held={"cmd"}).action == "confirm"
    assert verdict(gate, "press delete", held={"rightcmd"}).action == "confirm"


def test_windows_client_keeps_its_own_delete_rules(monkeypatch):
    as_brain_host(monkeypatch, "windows")
    gate = SafetyGate(FakeDecider({"risk": 0}), platform="windows")
    v = verdict(gate, "press shift+delete")
    assert v.action == "confirm" and v.reason.startswith("deletes: "), v  # permanent delete
    # One Delete key is not a delete combo; with unknown focus it asks for
    # what it may delete (#705), not as a combo.
    v = verdict(gate, "press delete")
    assert not v.reason.startswith("deletes: ") and v.action == "confirm", v
