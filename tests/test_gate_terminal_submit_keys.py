"""Keys that submit a line like Return ask like Return.

Control+M (carriage return), Control+J (line feed) and Control+O (run the
line, in bash and zsh) submit a terminal line or a field, but the focused
Return floor only knew the Return key, so after typed text they ran where
Return asked. And on Linux a terminal comes as its own role, "terminal",
which the floor did not read as a place where Return runs anything, so even
Return ran there. Both ask now; nothing asks less than before.

No real model, screen or key: a decider scoring 0 and a fake client."""

import asyncio

import pytest
from brain_host import as_brain_host

from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.safety import gate as g
from freefall.safety.gate import TYPED_LINE_NOTE, SafetyGate

from test_gate_round3 import el, run

TERMINAL = {"role": "AXTextArea", "title": "Terminal"}
LINUX_TERMINAL = {"role": "terminal", "title": "Terminal"}
CHORDS = ["control+j", "control+m", "control+o", "rightcontrol+j", "control+shift+m"]


def gate(platform="macos", confirmations=True):
    return SafetyGate(FakeDecider({"risk": 0}), live=True, confirmations=confirmations, platform=platform)


def assess(gt, line, **kw):
    return asyncio.run(gt.assess(parse_line(line), **kw))


@pytest.fixture(autouse=True)
def _host(request, monkeypatch):
    params = getattr(request.node, "callspec", None)
    platform = params.params.get("platform") if params else None
    as_brain_host(monkeypatch, platform or "macos")


@pytest.mark.parametrize("keys", CHORDS + ["return"])
def test_a_submitting_chord_into_a_terminal_asks_like_return(keys):
    v = assess(gate(), f"press {keys}", targets=[TERMINAL])
    assert v.action == "confirm" and "where Return may send" in v.reason, (keys, v)


@pytest.mark.parametrize("key", ["m", "j", "o"])
def test_the_chord_asks_with_control_already_held(key):
    gt = gate()
    v = assess(gt, f"press {key}", targets=[TERMINAL], held=["control"])
    assert v.action == "confirm" and "where Return may send" in v.reason, (key, v)
    v = assess(gt, f"hold {key}", targets=[TERMINAL], held=["control"])
    assert v.action == "confirm" and "where Return may send" in v.reason, (key, v)


@pytest.mark.parametrize("keys", CHORDS)
def test_a_submitting_chord_with_unknown_focus_asks(keys):
    v = assess(gate(), f"press {keys}")
    assert v.action == "confirm" and v.reason.endswith("the focused element is unknown"), (keys, v)


@pytest.mark.parametrize("keys", ["control+k", "control+a", "cmd+m", "option+j", "m", "o"])
def test_other_keys_take_the_normal_path(keys):
    v = assess(gate(), f"press {keys}", targets=[TERMINAL])
    assert "where Return" not in v.reason, (keys, v)


@pytest.mark.parametrize("platform", ["linux", "windows", "macos"])
@pytest.mark.parametrize("line", ["press return", "hold return", "press control+j", "press control+o"])
def test_return_in_a_terminal_role_asks(platform, line):
    v = assess(gate(platform), line, targets=[LINUX_TERMINAL])
    assert v.action == "confirm" and "where Return runs the line" in v.reason, (platform, line, v)


def test_delete_in_a_terminal_role_still_asks_as_before():
    # A terminal is not a text input for the Delete floor: unchanged.
    assert g.deletes_selection({"delete"}, [LINUX_TERMINAL])
    assert "terminal" not in g.TEXT_INPUT_ROLES


def run_lines(lines, platform="macos", **kw):
    gt = SafetyGate(platform=platform, **kw)

    async def go():
        out = []
        for raw in lines:
            cmd = parse_line(raw)
            v = await gt.finalize(cmd, await gt.assess(cmd, under='text area "Terminal"'))
            out.append((v.action, v.reason))
        return out

    return asyncio.run(go())


@pytest.mark.parametrize("submit", ["press control+o", "press control+m", "press control+j"])
def test_the_whole_typed_line_is_checked_on_each_chord(submit):
    out = run_lines(['type "su"', 'type "do ls"', submit], confirmations=False)
    assert out[-1][0] == "deny" and out[-1][1].endswith(TYPED_LINE_NOTE), out


def test_control_o_typed_under_a_held_control_enters_the_line():
    out = run_lines(['type "su"', 'type "do ls"', "hold control", 'type "o"'], confirmations=False)
    assert out[-1][0] == "deny", out


# ------------------------------------------------------------ the brain

TERM_EL = el(3, "AXTextArea", "Terminal", 2, 50, w=60)


@pytest.mark.parametrize("keys", ["control+j", "control+m", "control+o"])
def test_typed_text_then_a_chord_in_a_focused_terminal_asks(monkeypatch, keys):
    ran, asked = run(monkeypatch, [TERM_EL], [f'type #3 "echo hi"\npress {keys}\ndone "x"\n'])
    assert len(asked) == 1 and asked[0].startswith(f"press {keys}") and "where Return may send" in asked[0], asked
    assert f"press {keys}" not in ran


def test_typed_text_then_return_in_a_focused_terminal_still_asks(monkeypatch):
    ran, asked = run(monkeypatch, [TERM_EL], ['type #3 "echo hi"\npress return\ndone "x"\n'])
    assert len(asked) == 1 and asked[0].startswith("press return"), asked
