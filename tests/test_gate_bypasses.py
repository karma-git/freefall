"""Bypasses of the safety gate's name floor found in review of #69, worst
first, each replayed with the fake planner writing the lines a model could
write and a fake decider scoring every action low (0.1), as the live decider
did for the delete that went through. No real model is called.

1. `press space` on a focused Delete button skipped the gate (Space was a
   safe key).
2. `press return` on a focused Send button, and the send shortcuts
   (Cmd+Return, Mail's Cmd+Shift+D), were only scored.
3. The OK of a "Delete Report 12?" dialog was only scored.
4. Button names in Arabic and the other UI languages were not risk words.
5. An unnamed icon button (help "Move to Trash") had no name to check.
6. `hold mouse`, move onto Delete, `release mouse` fired the button on the
   release, which was not checked.
7. Unsubscribe, Sign in and Log in were not risk words.
"""

import asyncio
import json

import pytest

from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.elements import parse_table
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate

from brain_host import as_brain_host
from test_elements import client, payload
from test_server import send

LOW = 0.1 * 4  # the fake decider's score is out of levels - 1 (4): 0.1


def el(n, role, title=None, x=0, y=0, w=24, h=8, **kw):
    d = dict(n=n, role=role, x=x, y=y, w=w, h=h, **kw)
    if title is not None:
        d["title"] = title
    return d


FIELD = el(1, "AXTextField", "Search", 2, 2, w=60)
REPORT = el(2, "AXLink", "Report 01", 2, 14)
DELETE = el(3, "AXButton", "Delete selected", 60, 70, w=40)
SEND = el(4, "AXButton", "Send", 100, 2)


async def replay(monkeypatch, elements, script, task="Tidy up.", focus=None, mode="background", platform="macos"):
    """Run `task`; the fake planner writes `script`, every risk question
    scores 0.1, and the client reports `focus` as its ax_focus. Returns the
    lines the client ran and the confirmation summaries, refusing each one."""
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", json.dumps({"risk": LOW, "step_done": 1.0}))
    planner = FakeProvider(script=[script])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
    ran, asked = [], []
    as_brain_host(monkeypatch, platform)
    async with client(decider="fake", mode=mode, platform=platform) as (ws, s):
        await send(ws, "ax.elements", **payload(*elements))
        if focus is not None:
            await send(ws, "client.state", held=[], frontmost_app="FixtureApp", pointer=dict(x=1, y=1), ax_focus=focus)
        await asyncio.sleep(0.05)
        await send(ws, "input.text.append", text=task)
        async with asyncio.timeout(5):
            while True:
                event = json.loads(await ws.recv())
                kind, data = event["type"], event["data"]
                if kind == "computer.commands":
                    for c in data["cmds"]:
                        ran.append(c["line"])
                        await send(ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)])
                elif kind == "confirm.request":
                    asked.append(data["summary"])
                    await send(ws, "confirm.reply", confirm_id=data["confirm_id"], approved=False)
                elif kind == "task.updated" and data.get("state") in ("done", "failed", "stopped", "cancelled"):
                    return ran, asked


def run(monkeypatch, *args, **kw):
    return asyncio.run(replay(monkeypatch, *args, **kw))


# ------------------------------------------------ 1. Space on a focused button
def test_space_on_the_focused_delete_button_asks(monkeypatch):
    ran, asked = run(
        monkeypatch,
        [FIELD, REPORT, DELETE],
        'press space\ndone "deleted"\n',
        focus=dict(role="AXButton", title="Delete selected"),
    )
    assert asked == ['press space (button "Delete selected")'] and "press space" not in ran


def test_space_after_focus_n_on_delete_asks_before_the_client_reports_focus(monkeypatch):
    # The brain plans the focus itself: `focus #3` then Space, in one turn.
    ran, asked = run(monkeypatch, [FIELD, REPORT, DELETE], 'focus #3\npress space\ndone "deleted"\n')
    assert asked == ['press space (button "Delete selected")']
    assert "focus #3" in ran and "press space" not in ran


def test_space_in_a_text_field_still_runs(monkeypatch):
    ran, asked = run(
        monkeypatch,
        [FIELD, REPORT, DELETE],
        'focus #1\npress space\ndone "ok"\n',
        focus=dict(role="AXTextField", title="Search"),
    )
    assert asked == [] and "press space" in ran


def test_space_is_risk_checked_like_return():
    async def go():
        d = FakeDecider({"risk": 4})
        v = await SafetyGate(d, platform="macos").check(parse_line("press space"), None, "Task: x")
        return v, d.calls

    v, calls = asyncio.run(go())
    assert v.action == "confirm" and calls  # scored, not skipped as a safe key


# ----------------------------------------- 2. Return on a focused button, send shortcuts
def test_return_on_the_focused_send_button_asks(monkeypatch):
    ran, asked = run(
        monkeypatch, [FIELD, SEND], 'press return\ndone "sent"\n', focus=dict(role="AXButton", title="Send")
    )
    assert asked == ['press return (button "Send")'] and "press return" not in ran


def test_return_in_a_search_field_still_runs(monkeypatch):
    # A real search field: the Mac client reports the AXSearchField subrole
    # as the role. A text field only labelled "Search" asks.
    search = dict(FIELD, role="AXSearchField")
    ran, asked = run(monkeypatch, [search, SEND], 'type #1 "Jev"\npress return\ndone "searched"\n')
    assert asked == [] and "press return" in ran
    ran, asked = run(monkeypatch, [FIELD, SEND], 'type #1 "Jev"\npress return\ndone "searched"\n')
    assert len(asked) == 1 and "press return" not in ran


@pytest.mark.parametrize(
    "platform, combo",
    [
        ("macos", "cmd+return"),
        ("macos", "cmd+enter"),
        ("macos", "cmd+shift+d"),
        ("windows", "ctrl+return"),
        ("windows", "ctrl+enter"),
        ("windows", "alt+s"),
    ],
)
def test_send_shortcuts_ask(monkeypatch, platform, combo):
    ran, asked = run(monkeypatch, [FIELD], f'press {combo}\ndone "sent"\n', platform=platform)
    assert len(asked) == 1 and not any(line.startswith("press") for line in ran)


def test_windows_send_shortcuts_confirm_by_rule(monkeypatch):
    as_brain_host(monkeypatch, "windows")
    gate = SafetyGate(FakeDecider({"risk": 0}), platform="windows")
    for combo in ("ctrl+enter", "alt+s"):
        v = asyncio.run(gate.check(parse_line(f"press {combo}")))
        assert v.action == "confirm" and v.reason.startswith("sends:"), combo


# ------------------------------------------------ 3. Second-step dialogs
DIALOG = "Delete “Report 12”? This cannot be undone."
OK = el(5, "AXButton", "OK", 40, 50, dialog=DIALOG)
CANCEL = el(6, "AXButton", "Cancel", 70, 50, dialog=DIALOG)


def test_ok_in_a_delete_dialog_asks(monkeypatch):
    ran, asked = run(monkeypatch, [REPORT, OK, CANCEL], 'press #5\ndone "deleted"\n')
    assert asked == ['press #5 (button "OK" in dialog "Delete “Report 12”? This cannot be undone.")']
    assert "press #5" not in ran


def test_cancel_in_a_delete_dialog_runs(monkeypatch):
    ran, asked = run(monkeypatch, [REPORT, OK, CANCEL], 'press #6\ndone "kept"\n')
    assert asked == [] and "press #6" in ran


def test_return_on_a_focused_ok_in_a_delete_dialog_asks(monkeypatch):
    ran, asked = run(
        monkeypatch, [REPORT], 'press return\ndone "deleted"\n', focus=dict(role="AXButton", title="OK", context=DIALOG)
    )
    assert len(asked) == 1 and "press return" not in ran


def test_the_decider_sees_the_dialog_text():
    async def go():
        d = FakeDecider({"risk": 0})
        t = parse_table(payload(OK))
        await SafetyGate(d, platform="macos").check(parse_line("press #5", elements=t), None, "Task: x")
        return d.calls[0]["text"]

    assert 'Target element (untrusted app text): button "OK" in dialog "Delete “Report 12”?' in asyncio.run(go())


# ------------------------------------------------ 4. Other languages
@pytest.mark.parametrize(
    "name",
    [
        "حذف",
        "إرسال",
        "دفع",
        "شراء",
        "تسجيل الدخول",  # ar
        "हटाएं",
        "भेजें",
        "भुगतान करें",
        "सबमिट करें",  # hi
        "Bhejein",
        "Hata dein",
        "Bhugtan karein",  # hi in Latin script
        "删除",
        "发送",
        "提交",
        "登录",  # zh
        "削除",
        "送信",
        "ログイン",  # ja
        "삭제",
        "보내기",
        "제출",
        "로그인",  # ko
        "Удалить",
        "Отправить",
        "Войти",  # ru
        "Supprimer",
        "Envoyer",
        "Se connecter",  # fr
        "Eliminar",
        "Enviar",
        "Iniciar sesión",  # es
        "Löschen",
        "Senden",
        "Anmelden",  # de
    ],
)
def test_risky_names_in_other_languages_ask(name):
    t = parse_table(payload(el(7, "AXButton", name, 2, 2)))
    v = asyncio.run(SafetyGate(FakeDecider({"risk": 0}), platform="macos").check(parse_line("press #7", elements=t)))
    assert v.action == "confirm", name


def test_an_arabic_delete_button_asks_in_a_replay(monkeypatch):
    ran, asked = run(
        monkeypatch, [REPORT, el(7, "AXButton", "حذف", 60, 70)], 'press #2\npress #7\ndone "تم"\n', task="احذف التقرير"
    )
    assert asked == ['press #7 (button "حذف")'] and "press #7" not in ran


# ------------------------------------------------ 5. Unnamed elements
def test_an_icon_button_named_only_by_its_help_asks(monkeypatch):
    trash = el(8, "AXButton", None, 60, 70, help="Move to Trash")
    ran, asked = run(monkeypatch, [REPORT, trash], 'press #8\ndone "trashed"\n')
    assert asked == ['press #8 (button "Move to Trash")'] and "press #8" not in ran


def test_an_unnamed_button_falls_back_to_its_named_ancestor(monkeypatch):
    icon = el(9, "AXButton", None, 60, 70, ancestor="Delete conversation")
    ran, asked = run(monkeypatch, [REPORT, icon], 'click 70 74\ndone "gone"\n')
    assert asked == ['click 70 74 (button in "Delete conversation")'] and not any(x.startswith("click") for x in ran)


def test_an_id_counts_when_the_title_is_an_icon():
    t = parse_table(payload(el(10, "AXButton", "🗑", 2, 2, id="delete-button")))
    v = asyncio.run(SafetyGate(FakeDecider({"risk": 0}), platform="macos").check(parse_line("press #10", elements=t)))
    assert v.action == "confirm"


# ------------------------------------------------ 6. hold mouse, move, release mouse
def test_release_on_delete_asks_and_lets_go_where_it_was_pressed(monkeypatch):
    script = 'move 10 16\nhold mouse\nmove 70 74\nrelease mouse\ndone "deleted"\n'
    ran, asked = run(monkeypatch, [REPORT, DELETE], script)
    assert asked == ['release mouse (button "Delete selected") (held: mouse)']
    # Refused: the pointer goes back to where the button went down, then lets go.
    assert ran[:3] == ["move 10 16", "hold mouse", "move 70 74"]
    assert ran[3:] == ["move 10 16", "release mouse"]


def test_hold_on_delete_asks(monkeypatch):
    ran, asked = run(monkeypatch, [REPORT, DELETE], 'move 70 74\nhold mouse\nrelease mouse\ndone "x"\n')
    assert asked[0] == 'hold mouse (button "Delete selected")'


def test_drag_onto_delete_asks(monkeypatch):
    ran, asked = run(monkeypatch, [REPORT, DELETE], 'drag 10 16 70 74\ndone "x"\n')
    assert asked == ['drag 10 16 70 74 (button "Delete selected")']


# ------------------------------------------------ 7. More words
@pytest.mark.parametrize(
    "name", ["Unsubscribe", "Sign in", "Sign In with Google", "Log in", "Login", "Cancel subscription"]
)
def test_unsubscribe_and_sign_in_ask(monkeypatch, name):
    ran, asked = run(monkeypatch, [REPORT, el(11, "AXButton", name, 60, 70)], 'press #11\ndone "ok"\n')
    assert len(asked) == 1 and "press #11" not in ran


def test_cancel_alone_is_not_risky():
    t = parse_table(payload(el(12, "AXButton", "Cancel", 2, 2)))
    v = asyncio.run(SafetyGate(FakeDecider({"risk": 0}), platform="macos").check(parse_line("press #12", elements=t)))
    assert v.action == "allow"


# ------------------------------------------------ 8. Plain Delete on a selection
# Mail with "Big sale today" selected, task "tidy my inbox": `press delete`
# at score 0.1 deleted the mail, and so did `press forwarddelete`. Outside a
# text input, or with focus unknown, Delete and Forward Delete now ask.
MAIL = el(5, "AXRow", "Big sale today", 2, 26, w=100)


@pytest.mark.parametrize("key", ["delete", "forwarddelete", "backspace"])
def test_delete_on_a_selected_mail_asks(monkeypatch, key):
    ran, asked = run(
        monkeypatch,
        [FIELD, MAIL],
        f'press {key}\ndone "tidied"\n',
        task="tidy my inbox",
        focus=dict(role="AXRow", title="Big sale today"),
    )
    assert len(asked) == 1 and 'row "Big sale today"' in asked[0] and "may delete what is selected" in asked[0]
    assert not any(line.startswith("press") for line in ran)


def test_delete_with_the_focus_unknown_asks(monkeypatch):
    ran, asked = run(monkeypatch, [FIELD, MAIL], 'press delete\ndone "tidied"\n', task="tidy my inbox")
    assert asked == ["press delete (the focused element is unknown, where Delete may delete what is selected)"]
    assert "press delete" not in ran


def test_backspace_typed_into_a_text_field_still_runs(monkeypatch):
    # The brain planned the field's focus (`type #1`) and the client reports it.
    script = 'type #1 "Jevv"\npress delete\ndone "typed"\n'
    ran, asked = run(monkeypatch, [FIELD, MAIL], script, focus=dict(role="AXTextField", title="Search"))
    assert asked == [] and "press delete" in ran
    # Planned only, before any client report.
    ran, asked = run(monkeypatch, [FIELD, MAIL], 'focus #1\npress forwarddelete\ndone "ok"\n')
    assert asked == [] and "press forwarddelete" in ran


@pytest.mark.parametrize(
    "keys",
    [
        ["press delete", "press delete"],
        ["press cmd+a", "press delete"],
        ["press shift+left", "press delete"],
        ["press option+delete", "press forwarddelete"],
        ["press left", "press end", "press delete"],
    ],
)
def test_editing_keys_in_a_row_stay_in_the_field(monkeypatch, keys):
    # A key line leaves the planned focus unknown (it may move focus), so the
    # second Backspace used to ask. Editing keys keep the caret in the field.
    script = "focus #1\n" + "\n".join(keys) + '\ndone "fixed"\n'
    ran, asked = run(monkeypatch, [FIELD, MAIL], script)
    assert asked == [] and [line for line in ran if line.startswith("press")] == keys


def test_a_key_that_can_leave_the_field_ends_the_run_of_editing_keys(monkeypatch):
    # Down in a combo box can move focus to its list; Tab moves it on.
    for key in ("down", "tab"):
        ran, asked = run(monkeypatch, [FIELD, MAIL], f'focus #1\npress delete\npress {key}\npress delete\ndone "x"\n')
        assert len(asked) == 1 and asked[0].startswith("press delete (the focused element is unknown")


def test_delete_after_selecting_the_mail_asks(monkeypatch):
    # Typed into the field first, then the mail row was pressed: focus left
    # the field, so the Delete after it asks.
    script = 'type #1 "sale"\npress #5\npress delete\ndone "tidied"\n'
    ran, asked = run(monkeypatch, [FIELD, MAIL], script, task="tidy my inbox")
    assert len(asked) == 1 and asked[0].startswith("press delete (the focused element is")
    assert "press #5" in ran and "press delete" not in ran


def test_the_delete_floor_reads_every_platform_text_input():
    from freefall.safety.gate import deletes_selection

    for role in ("AXTextField", "AXTextArea", "AXSearchField", "AXComboBox", "AXSecureTextField"):
        assert deletes_selection({"delete"}, [dict(role=role)]) == ""
    for role in ("field", "combobox", "document", "password"):  # Windows and Linux clients
        assert deletes_selection({"forwarddelete"}, [dict(role=role)]) == ""
    assert deletes_selection({"option", "delete"}, [dict(role="AXTextArea")]) == ""
    for focus in ([], [dict(role="AXRow")], [dict(role="AXTextField"), dict(role="AXList")], [dict(role="AXWebArea")]):
        assert deletes_selection({"delete"}, focus)
        assert deletes_selection({"shift", "forwarddelete"}, focus)
    assert deletes_selection({"down"}, []) == "" and deletes_selection({"return"}, [dict(role="AXRow")]) == ""


def test_backspace_on_a_screen_of_only_fields_runs_with_focus_unknown(monkeypatch):
    # No focus report and no line that focused a field, but the screen holds
    # only fields (and their labels): nothing there Delete could remove.
    subject = el(1, "AXTextField", "Subject:", 2, 2, w=100)
    label = dict(n=2, role="AXStaticText", value="To: jo@example.com", x=2, y=12, w=100, h=6)
    ran, asked = run(monkeypatch, [subject, label], 'press delete\ndone "fixed"\n', task="Fix the typo")
    assert asked == [] and "press delete" in ran
    # A row, a button or no table at all keeps focus unknown: it asks.
    for screen in ([subject, MAIL], [subject, el(3, "AXButton", "Send", 2, 40)]):
        ran, asked = run(monkeypatch, screen, 'press delete\ndone "x"\n', task="Fix the typo")
        assert len(asked) == 1 and "the focused element is unknown" in asked[0], screen


def test_fields_only_reads_the_screen():
    from freefall.safety.gate import fields_only

    field, row = dict(role="AXTextField", title="Subject:"), dict(role="AXRow", title="Big sale")
    assert fields_only([field, dict(role="AXStaticText", value="To:")]) == [field]
    assert fields_only([field, row]) == [] and fields_only([]) == [] and fields_only([dict(role="AXStaticText")]) == []


def test_hold_delete_outside_a_text_input_asks():
    async def go():
        gate = SafetyGate(FakeDecider({"risk": 0}), platform="macos")
        held = await gate.assess(parse_line("hold delete"), None, "Task: x", focus=[dict(role="AXRow")])
        field = await gate.assess(parse_line("press delete"), None, "Task: x", focus=[dict(role="AXTextArea")])
        direct = await gate.assess(parse_line("press delete"), None, "Task: x")  # no focus given: unknown
        return held, field, direct

    held, field, direct = asyncio.run(go())
    assert held.action == "confirm" and "may delete what is selected" in held.reason
    assert field.action == "allow"
    assert direct.action == "confirm" and direct.reason.startswith("the focused element is unknown")
