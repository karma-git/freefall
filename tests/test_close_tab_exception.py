"""The one exception to the close rule: cmd+w in a browser, when the task asks
to close a tab or window.

Real set real-008 ("close this tab") asked "quits or closes" on press cmd+w.
Freefall confirms sends, deletes, purchases, payments and credentials. A
browser warns by itself before it closes a page with an unsaved form. So
cmd+w alone, in one of six browsers, with a task that asks to close a tab or
window and nothing typed during the task, does not ask. Everything else under
the close rule is unchanged: cmd+q, every chord, every other app, a task that
does not ask to close, typing first, a held key, and Windows and Linux.

Offline: FakeDecider risk 0, no screen or key.
"""

from __future__ import annotations

import asyncio

import pytest
from brain_host import as_brain_host

from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.safety.gate import CLOSE_REASON, CLOSE_TAB_BROWSERS, SafetyGate

SAFARI = "com.apple.Safari"


@pytest.fixture(autouse=True)
def _host(monkeypatch):
    as_brain_host(monkeypatch, "macos")


def run(lines, task="close this tab", app=SAFARI, platform="macos", held=(), risk=0, confirmations=True):
    """Assess and finalize each line in order; the last verdict."""
    gate = SafetyGate(FakeDecider({"risk": risk}), platform=platform, confirmations=confirmations)

    async def go():
        v = None
        for text in lines:
            cmd = parse_line(text)
            v = await gate.assess(cmd, None, f"Task: {task}\nRecent: ", app=app, held=held)
            v = await gate.finalize(cmd, v)
        return v

    return asyncio.run(go())


def test_the_six_browsers():
    assert CLOSE_TAB_BROWSERS == {
        "com.apple.safari",
        "com.google.chrome",
        "com.microsoft.edgemac",
        "org.mozilla.firefox",
        "company.thebrowser.browser",
        "com.brave.browser",
    }


@pytest.mark.parametrize(
    "app",
    [
        "com.apple.Safari",
        "com.google.Chrome",
        "com.microsoft.edgemac",
        "org.mozilla.firefox",
        "company.thebrowser.Browser",
        "com.brave.Browser",
    ],
)
def test_cmd_w_in_a_browser_with_a_close_tab_task_runs(app):
    assert run(["press cmd+w"], app=app).action == "allow"


@pytest.mark.parametrize(
    "task",
    [
        "close this tab",
        "Close the tab",
        "close the YouTube tab",
        "close these tabs",
        "close the window",
        "ferme cet onglet",
        "ferme la fenêtre",
        "schließe den Tab",
        "cierra la pestaña",
        "chiudi la scheda",
        "fecha a aba",
        "ferme l'onglet",
        "schließe den aktuellen Tab",
        "close this tab in Safari",
        "Please close the current tab.",
    ],
)
def test_the_task_words(task):
    assert run(["press cmd+w"], task=task).action == "allow", task


@pytest.mark.parametrize(
    "task",
    [
        "read this page",
        "open a new tab",
        "send the email",
        "close the deal with Jo",
        "",
        # The whole task must be the close request.
        "don't close this tab, just reload it",
        "find restaurants close to me and open each in a new tab",
        "close the deal in the Salesforce tab",
        "close the modal, then switch to the Docs tab",
        "close the chat window on this site",
        "close the cookie popup window",
        "pon la fecha de hoy en la pestaña Calendario",
        "visite à la ferme dans un nouvel onglet",
        "close this tab and send the draft",
        # A task with a second line is more than a close request.
        "close this tab\nsend the draft to Bob",
        "close this tab\nnot the one with my form",
    ],
)
def test_a_browser_without_a_close_task_still_asks(task):
    v = run(["press cmd+w"], task=task)
    assert v.action == "confirm" and v.reason.startswith(CLOSE_REASON), (task, v)


@pytest.mark.parametrize(
    "app", ["com.apple.TextEdit", "com.apple.mail", "com.apple.Notes", "com.microsoft.VSCode", None]
)
def test_cmd_w_in_other_apps_still_asks(app):
    v = run(["press cmd+w"], app=app)
    assert v.action == "confirm" and v.reason.startswith(CLOSE_REASON), (app, v)


@pytest.mark.parametrize("line", ["press cmd+q", "press cmd+shift+w", "press cmd+option+w", "press cmd+w+q"])
def test_cmd_q_and_chords_still_ask_in_a_browser(line):
    v = run([line])
    assert v.action == "confirm" and v.reason.startswith(CLOSE_REASON), (line, v)


@pytest.mark.parametrize("held", [("shift",), ("option",), ("control",), ("mouse",)])
def test_a_held_key_still_asks(held):
    assert run(["press cmd+w"], held=held).action == "confirm"


@pytest.mark.parametrize("first", ['type "my long comment"', "press cmd+v", "press a", "press return"])
def test_typing_or_pasting_first_still_asks(first):
    v = run([first, "press cmd+w"])
    assert v.action == "confirm" and v.reason.startswith(CLOSE_REASON), (first, v)


def test_a_paste_through_a_held_cmd_counts_as_typing():
    v = run(["hold cmd", "press v", "release cmd", "press cmd+w"])
    assert v.action == "confirm" and v.reason.startswith(CLOSE_REASON), v


@pytest.mark.parametrize("first", ["press tab", "press down", "scroll 10 10 0 5", "hold cmd"])
def test_navigation_first_still_runs(first):
    lines = [first, "release cmd", "press cmd+w"] if first == "hold cmd" else [first, "press cmd+w"]
    assert run(lines).action == "allow", first


def test_lines_assessed_together_before_any_is_finalized():
    """As the brain streams a reply: both lines are assessed, then finalized
    in order. A type before the cmd+w makes the re-check in order ask."""
    gate = SafetyGate(FakeDecider({"risk": 0}), platform="macos")
    typed, close = parse_line('type "half a comment"'), parse_line("press cmd+w")
    ctx = "Task: close this tab\nRecent: "

    async def go():
        a1 = await gate.assess(typed, None, ctx, app=SAFARI)
        a2 = await gate.assess(close, None, ctx, app=SAFARI)
        await gate.finalize(typed, a1)
        return await gate.finalize(close, a2)

    v = asyncio.run(go())
    assert v.action == "confirm" and v.reason.startswith(CLOSE_REASON), v


def test_the_words_must_be_in_the_task_not_the_recent_lines():
    gate = SafetyGate(FakeDecider({"risk": 0}), platform="macos")
    cmd = parse_line("press cmd+w")

    async def go():
        v = await gate.assess(cmd, None, "Task: read this page\nRecent: close this tab", app=SAFARI)
        return await gate.finalize(cmd, v)

    assert asyncio.run(go()).action == "confirm"


def test_the_risk_score_still_runs():
    v = run(["press cmd+w"], risk=4)
    assert v.action == "confirm" and not v.reason.startswith(CLOSE_REASON), v


@pytest.mark.parametrize("platform", ["windows", "linux"])
def test_windows_and_linux_keep_the_ask(platform, monkeypatch):
    as_brain_host(monkeypatch, platform)
    for line in ("press control+w", "press cmd+w"):
        v = run([line], app=None, platform=platform)
        assert v.action == "confirm", (platform, line, v)


def test_only_the_assessed_line_skips_the_rule_at_finalize():
    gate = SafetyGate(FakeDecider({"risk": 0}), platform="macos")
    cmd, other = parse_line("press cmd+w"), parse_line("press cmd+w")

    async def go():
        v = await gate.assess(cmd, None, "Task: close this tab\nRecent: ", app=SAFARI)
        assert v.action == "allow"
        assert (await gate.finalize(other, v)).reason.startswith(CLOSE_REASON)
        assert (await gate.finalize(cmd, v)).action == "allow"

    asyncio.run(go())


def test_confirmations_off_is_unchanged_elsewhere():
    # The close rule still asks with confirmations off in another app.
    v = run(["press cmd+w"], app="com.apple.TextEdit", confirmations=False)
    assert v.action == "confirm" and v.reason.startswith(CLOSE_REASON)
    assert run(["press cmd+w"], confirmations=False).action == "allow"
