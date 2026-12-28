"""Table-first done check (brain/table_proof.py): the element table
proves a finished task and the step_done decision is dropped; whenever the
table cannot prove it, the decision answers as before.

Synthetic element tables, a fake planner and a fake decider. No model, no OS
input."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from freefall.brain import table_proof as tp
from freefall.brain.table_proof import Ran, Record, prove, race
from freefall.decide.base import Answer
from freefall.elements import parse_table
from freefall.providers.fake import FakeProvider
from freefall.types import Frame

from brain_host import as_brain_host
from test_elements import FIELD, RESULT, SEARCH, SEND, W, H, client, payload
from test_server import frame, send

TASK = "Type Jev into the search field, then press the Search button."
ACTIONS = dict(n=5, role="AXButton", title="Actions", id="actions-button", x=4, y=76, w=40, h=14)
ARCHIVE = dict(n=7, role="AXMenuItem", title="Archive", id="menu-archive", x=50, y=60, w=40, h=12, layer="menu")
OPENED = dict(n=8, role="AXStaticText", value="Nothing opened", id="opened-label", x=50, y=80, w=60, h=12)


def tbl(*els, seq=1, table=None, **kw):
    return parse_table(payload(*els, table=table or f"t{seq}", seq=seq, **kw))


def fr(seq):
    return SimpleNamespace(seq=seq, width=W, height=H)


def field(value):
    return {**FIELD, "value": value}


def result(value):
    return {**RESULT, "value": value}


BEFORE = tbl(FIELD, SEARCH, RESULT, seq=1)
TYPED = tbl(field("Jev"), SEARCH, RESULT, seq=2)
SEARCHED = tbl(field("Jev"), SEARCH, result("Results for Jev"), seq=3)


def typed(turn=1, table=BEFORE, **kw):
    return Ran(turn, "el_type", True, False, element=table.get(1), text="Jev", table=table, **kw)


def pressed(turn=1, table=BEFORE, n=2, **kw):
    return Ran(turn, "el_press", True, False, element=table.get(n), table=table, **kw)


# ---------------------------------------------------------------- proofs
def test_a_press_after_typing_is_left_to_the_decision():
    # Review finding: the press may submit the text and load a page the table
    # shows before it is done; no client lists a progress row to tell.
    assert prove(TASK, [typed(), pressed()], 2, SEARCHED, fr(3)) == "a press after typing may load a page"


def test_only_a_press_that_follows_unpressed_typing_waits():
    sub = tp.submits_typing
    assert sub([typed(), pressed()], 1)
    assert sub([typed(), pressed(turn=2, table=TYPED)], 2)  # loop-split: typed, then pressed next turn
    assert not sub([typed(), pressed(), pressed(turn=2, n=4)], 2)  # the search ran in turn 1; this press follows it
    ret = Ran(1, "press", True, False, keys=("return",), table=BEFORE)
    assert not sub([typed(), ret, pressed(turn=2, n=4)], 2)  # Return submitted it before
    assert not sub([pressed()], 1)
    assert sub([pressed(), typed(), pressed()], 1)


def test_a_key_that_submits_nothing_keeps_the_typing_pending():
    # Review finding: type, then Escape, Tab or an arrow, then press Search
    # next turn: that press may still submit the text and load a page.
    sub = tp.submits_typing
    for key in ("escape", "tab", "down"):
        k = Ran(1, "press", True, False, keys=(key,), table=BEFORE)
        assert sub([typed(), k, pressed(turn=2, table=TYPED)], 2), key
        why = prove(TASK, [typed(), k, pressed(turn=2, table=TYPED)], 3, SEARCHED, fr(3))
        assert why == "a press after typing may load a page", (key, why)


def test_a_menu_task_proves_with_no_typing():
    task = "Open the Actions menu and choose Archive."
    closed = tbl(FIELD, SEARCH, RESULT, ACTIONS, OPENED, seq=1)
    menu = tbl(FIELD, SEARCH, RESULT, ACTIONS, OPENED, ARCHIVE, seq=2)
    done = tbl(FIELD, SEARCH, RESULT, ACTIONS, {**OPENED, "value": "Archive from the menu"}, seq=3)
    lines = [
        Ran(1, "el_press", True, False, element=closed.get(5), table=closed),
        Ran(2, "el_press", True, False, element=menu.get(7), table=menu),
    ]
    assert prove(task, lines, 3, done, fr(3)) is None


def test_typing_alone_never_proves_it_even_when_the_words_show():
    # loop-split's first turn: the query is typed, Search is not pressed yet.
    why = prove(TASK, [typed()], 2, TYPED, fr(2))
    assert why == "the last turn ended on typing"


def test_the_press_in_a_later_turn_is_left_to_the_decision_too():
    why = prove(TASK, [typed(), pressed(turn=2, table=TYPED)], 3, SEARCHED, fr(3))
    assert why == "a press after typing may load a page"


def test_a_named_control_the_run_never_pressed_blocks_the_proof():
    # Pressed something else, typed the query: Search, which the task names, never ran.
    other = {**SEND, "title": "Go", "id": "go-button"}
    before = tbl(FIELD, SEARCH, RESULT, other, seq=1)
    after = tbl(field("Jev"), SEARCH, result("Results for Jev"), other, seq=3)
    lines = [typed(table=before), pressed(table=before, n=3)]
    assert "names a control" in prove(TASK, lines, 2, after, fr(3))


def test_the_menu_task_is_proved_only_after_its_item_is_chosen():
    task = "Open the Actions menu and choose Archive."
    closed = tbl(FIELD, SEARCH, RESULT, ACTIONS, OPENED, seq=1)
    menu = tbl(FIELD, SEARCH, RESULT, ACTIONS, OPENED, ARCHIVE, seq=2)
    first = Ran(1, "el_press", True, False, element=closed.get(5), table=closed)
    # After the first press the menu is open, and Archive (named) was not chosen.
    assert prove(task, [first], 2, menu, fr(2)) == "a menu, sheet or dialog is open"
    without_layer = tbl(FIELD, SEARCH, RESULT, ACTIONS, OPENED, {**ARCHIVE, "layer": None}, seq=2)
    assert "names a control" in prove(task, [first], 2, without_layer, fr(2))
    chose = Ran(2, "el_press", True, False, element=menu.get(7), table=menu)
    done = tbl(FIELD, SEARCH, RESULT, ACTIONS, {**OPENED, "value": "Archive from the menu"}, seq=3)
    assert prove(task, [first, chose], 3, done, fr(3)) is None


@pytest.mark.parametrize(
    "task",
    [
        "Search for Jev, then open the second result.",  # "second" is never on screen
        "Find the cheapest flight to Jev.",
    ],
)
def test_a_task_word_the_table_does_not_show_falls_back(task):
    assert prove(task, [typed(), pressed()], 2, SEARCHED, fr(3)) is not None


def bar(value=None):
    el = dict(n=1, role="AXTextField", label="Address and search bar", x=10, y=4, w=100, h=12)
    return {**el, "value": value} if value else el


SAFARI_TOOLS = [
    dict(n=2, role="AXButton", title="Back", x=0, y=4, w=8, h=8),
    dict(n=3, role="AXButton", title="Forward", x=0, y=20, w=8, h=8),
    dict(n=4, role="AXButton", title="Reload", x=0, y=36, w=8, h=8),
]


def test_a_later_step_that_never_ran_blocks_the_proof():
    # Review finding: "and open the GitHub page" left no word behind. The run
    # typed into Safari's address bar and pressed Return; a GitHub link shows
    # in the results, but it was never opened.
    go = dict(n=6, role="AXButton", title="Go", x=112, y=4, w=8, h=8)
    before = tbl(bar(), *SAFARI_TOOLS, go, seq=1)
    link = dict(n=5, role="AXLink", title="Jev (jev) · GitHub", x=10, y=40, w=100, h=12)
    after = tbl(bar("jev"), *SAFARI_TOOLS, go, link, seq=3)
    typed_jev = Ran(1, "el_type", True, False, element=before.get(1), text="jev", table=before)
    for last in (Ran(1, "el_press", True, False, element=before.get(6), table=before),):
        for task in ("Look up Jev and open the GitHub page.", "Search for Jev and click the GitHub link."):
            why = prove(task, [typed_jev, last], 2, after, fr(3))
            assert why is not None and "names something this task did not act on" in why, (task, why)
    # With Return as the last line (how the review found it), the decision answers anyway.
    ret = Ran(1, "press", True, False, keys=("return",), table=before)
    assert prove("Look up Jev and open the GitHub page.", [typed_jev, ret], 2, after, fr(3)) == (
        "the last line was Return: the page may still load"
    )


def test_a_folder_opened_is_not_a_file_selected():
    # Review finding: Finder, "Open Downloads and select the PDF".
    side = [
        dict(n=1, role="AXRow", title="Downloads", x=0, y=10, w=30, h=8),
        dict(n=2, role="AXRow", title="Documents", x=0, y=20, w=30, h=8),
        dict(n=3, role="AXRow", title="Desktop", x=0, y=30, w=30, h=8),
    ]
    before = tbl(*side, seq=1)
    after = tbl(*side, dict(n=4, role="AXCell", title="report.pdf", x=40, y=10, w=40, h=8), seq=3)
    lines = [Ran(1, "el_press", True, False, element=before.get(1), table=before)]
    why = prove("Open Downloads and select the PDF.", lines, 2, after, fr(3))
    assert why == 'the step "select" names something this task did not act on', why


def test_numbers_must_be_what_the_run_typed():
    # Review finding: "Set the timer to 5 minutes" after pressing the Timer tab.
    tab = dict(n=1, role="AXTab", title="Timer", x=0, y=4, w=30, h=8)
    alarm = dict(n=2, role="AXTab", title="Alarm", x=40, y=4, w=30, h=8)
    before = tbl(tab, alarm, seq=1)
    after = tbl(tab, alarm, dict(n=3, role="AXStaticText", value="0 minutes", x=0, y=20, w=60, h=8), seq=3)
    lines = [Ran(1, "el_press", True, False, element=before.get(1), table=before)]
    assert prove("Set the timer to 5 minutes.", lines, 2, after, fr(3)) is not None


def test_steps_read_names_as_names():
    head, got = tp.steps(tp.words(TASK))
    assert head == [] and got == [("type", ["jev", "search"]), ("press", ["search"])]
    assert tp.steps(tp.words("Open the Actions menu and choose Archive."))[1] == [
        ("open", ["actions"]),
        ("choose", ["archive"]),
    ]
    assert tp.steps(tp.words("In Safari, search for Jev"))[0] == ["safari"]


@pytest.mark.parametrize(
    "task",
    [
        "Send Jev a message saying hi.",
        "Delete the Jev search.",
        "Pay Jev's invoice.",
        "Sign in as Jev.",
        "Buy the Jev book.",
        # Other forms (review finding 5) and the gate's other languages.
        "Keep sending Jev the report.",
        "Jev deletes the old search.",
        "Envoyer le message à Jev.",
        "Supprime la recherche Jev.",
        "Sende Jev die Nachricht.",
        "Elimina la búsqueda de Jev.",
        "Paga la factura de Jev.",
        "Apagar a pesquisa Jev.",
        "Inviare il messaggio a Jev.",
        "Share the Jev search.",
        "Quit Jev.",
        "Order the Jev book.",
    ],
)
def test_tasks_that_send_delete_pay_or_sign_in_always_get_the_decision(task):
    assert prove(task, [typed(), pressed()], 2, SEARCHED, fr(3)) == "the task sends, deletes, pays or signs in"


def test_a_line_the_gate_asked_about_blocks_the_proof():
    lines = [typed(), Ran(1, "el_press", True, True, element=BEFORE.get(2), table=BEFORE)]
    assert prove(TASK, lines, 2, SEARCHED, fr(3)) == "a line of this task was asked about"


def test_a_failed_line_blocks_the_proof():
    lines = [typed(), Ran(1, "el_press", False, False, element=BEFORE.get(2), table=BEFORE)]
    assert prove(TASK, lines, 2, SEARCHED, fr(3)) == "a line of the last turn failed"


@pytest.mark.parametrize(
    "line",
    [
        Ran(1, "click", True, False, table=BEFORE),
        Ran(1, "press", True, False, keys=("cmd", "s"), table=BEFORE),
        Ran(1, "open", True, False, table=BEFORE),
        Ran(1, "scroll", True, False, table=BEFORE),
        Ran(1, "drag", True, False, table=BEFORE),
    ],
)
def test_lines_whose_effect_the_table_cannot_tie_to_them_block_the_proof(line):
    assert "the last turn ran a" in prove(TASK, [typed(), line], 2, SEARCHED, fr(3))


def test_return_or_a_link_as_the_last_line_leaves_it_to_the_decision():
    # Review finding 2: Return or a link loads a page; a suggestion list
    # can show the task's words while a spinner drawn as an image still
    # turns. The decision, which also asks whether the page is loading, answers.
    ret = Ran(1, "press", True, False, keys=("return",), table=BEFORE)
    why = prove("Type Jev into the field and press Return.", [typed(), ret], 2, SEARCHED, fr(3))
    assert why == "the last line was Return: the page may still load"
    link = dict(n=5, role="AXLink", title="Jev result 1", x=4, y=76, w=60, h=10)
    before = tbl(field("Jev"), SEARCH, result("Results for Jev"), link, seq=2)
    after = tbl(field("Jev"), SEARCH, result("Opened Jev result 1"), {**link, "title": "Back"}, seq=3)
    press = Ran(1, "el_press", True, False, element=before.get(5), table=before)
    why = prove("Open the Jev result 1 link.", [press], 2, after, fr(3))
    assert why == "the last line pressed a link: the page may still load"


def test_a_step_that_names_nothing_is_never_proved():
    press = Ran(1, "el_press", True, False, element=BEFORE.get(2), table=BEFORE)
    why = prove("Type Jev into the field and look it up.", [typed(), press], 2, SEARCHED, fr(3))
    assert why == 'the step "look" names nothing to check'


@pytest.mark.parametrize("words_", ["Loading…", "Thinking", "Searching", "Please wait", "Chargement", "Cargando"])
def test_a_row_that_says_it_is_loading_blocks_the_proof(words_):
    after = tbl(field("Jev"), SEARCH, result("Results for Jev"), {**SEND, "title": None, "value": words_}, seq=3)
    assert prove(TASK, [typed(), pressed()], 2, after, fr(3)) == "a row says the app is still loading or working"


def test_a_changed_task_text_or_a_failed_decider_blocks_the_proof():
    lines = [typed(), pressed()]
    assert prove(TASK, lines, 2, SEARCHED, fr(3), same_task=False) == "the task text changed during the run"
    assert prove(TASK, lines, 2, SEARCHED, fr(3), decider_ok=False) == "the decision model failed in this run"


def test_a_refused_denied_or_skipped_line_blocks_the_proof():
    lines = [typed(), pressed()]
    assert prove(TASK, lines, 2, SEARCHED, fr(3), clean=False) == "a line of this task was refused, denied or skipped"
    assert tp.all_ran(['type #1 "Jev" (ok)', "press #2 (ok)", "click 1 2 (ok, simulated)"])
    for bad in ("denied: risky", "skipped: interrupted", "refused: private mode", "error: stale_target"):
        assert not tp.all_ran(['type #1 "Jev" (ok)', f"press #2 ({bad})"]), bad


def test_a_proof_that_raises_leaves_the_decision_to_answer():
    async def decide():
        await asyncio.sleep(0.05)
        return answers(0.2)

    async def table():
        return SEARCHED

    def broken(_):
        raise KeyError("x")

    logs = []
    proved, got = asyncio.run(race(decide, table, broken, lambda **kw: logs.append(kw)))
    assert not proved and got[0].probability == 0.2
    assert logs[0]["reason"] == "the proof failed: KeyError"


def test_only_the_last_turn_counts_as_the_acting_turn():
    # The lines ran two turns ago; the turn before this one ran nothing.
    assert prove(TASK, [typed(), pressed()], 3, SEARCHED, fr(3)) == "no line ran in the last turn"


@pytest.mark.parametrize(
    "extra, why",
    [
        ({**SEND, "dialog": "Discard changes?"}, "a menu, sheet or dialog is open"),
        ({**SEND, "layer": "sheet"}, "a menu, sheet or dialog is open"),
    ],
)
def test_a_dialog_or_a_sheet_blocks_the_proof(extra, why):
    after = tbl(field("Jev"), SEARCH, result("Results for Jev"), extra, seq=3)
    assert prove(TASK, [typed(), pressed()], 2, after, fr(3)) == why


def test_a_field_that_lost_the_typed_text_blocks_the_proof():
    after = tbl(field("Je"), SEARCH, result("Results for Jev"), seq=3)
    assert prove(TASK, [typed(), pressed()], 2, after, fr(3)) == "a typed field does not hold the typed text"


def test_the_agents_own_text_and_pressed_labels_are_not_the_apps_answer():
    # Only the field (typed) and the button changed: nothing the app wrote.
    after = tbl(field("Jev"), {**SEARCH, "value": "pressed"}, RESULT, seq=3)
    assert prove(TASK, [typed(), pressed()], 2, after, fr(3)) == "no new or changed row shows the task's words"


def test_tables_that_cannot_be_trusted_block_the_proof():
    lines = [typed(), pressed()]
    assert prove(TASK, lines, 2, None, fr(3)) == "no full table for the judged frame"
    assert prove(TASK, lines, 2, SEARCHED, fr(4)) == "the table is older than the frame"
    small = tbl(field("Jev"), SEARCH, result("Results for Jev"), seq=3, size=(W // 2, H))
    assert prove(TASK, lines, 2, small, fr(3)) == "no full table for the judged frame"
    cut = parse_table({**payload(field("Jev"), SEARCH, result("Results for Jev"), seq=3), "truncated": True})
    assert prove(TASK, lines, 2, cut, fr(3)) == "no full table for the judged frame"
    assert prove(TASK, lines, 2, BEFORE, fr(1)) == "the table was not read again after the last turn"


def test_a_turn_with_no_table_cannot_be_proved():
    # Full screen sends no element table (v0.4.0: the proof is Private mode only).
    click = Ran(1, "el_press", True, False, element=SEARCH, table=None)
    assert prove(TASK, [Ran(1, "el_type", True, False, element=FIELD, text="Jev"), click], 2, None, fr(3)) == (
        "no full table for the judged frame"
    )
    lines = [Ran(1, "el_type", True, False, element=FIELD, text="Jev"), click]
    assert prove(TASK, lines, 2, SEARCHED, fr(3)) == ("no full table for the last turn")


def test_another_window_blocks_the_proof():
    other = [dict(n=10 + i, role="AXButton", title=f"B{i}", x=4 + 10 * i, y=4, w=8, h=8) for i in range(4)]
    after = tbl(result("Results for Jev"), *other, seq=3)
    assert prove(TASK, [typed(), pressed()], 2, after, fr(3)) == "the window's controls changed"


def test_a_task_with_no_content_words_is_never_proved():
    assert prove("Press the Search button.", [pressed()], 2, SEARCHED, fr(3)) == (
        "the task has no word a table can show"
    )


def test_the_record_starts_again_on_a_new_run():
    rec = Record()
    cmd = SimpleNamespace(verb="el_press", args={"element": SEARCH})
    no = SimpleNamespace(confirmed=False, force=False)
    rec.note(1, cmd, no, None, BEFORE, "a")
    rec.note(2, cmd, SimpleNamespace(confirmed=True, force=False), None, BEFORE, "a")
    assert [(r.turn, r.asked) for r in rec.lines] == [(1, False), (2, True)]
    rec.note(1, cmd, no, "boom", BEFORE, "a")
    assert [(r.turn, r.ok) for r in rec.lines] == [(1, False)]
    assert rec.same_task("a") and not rec.same_task("b")


def test_a_changed_task_text_keeps_the_asked_lines_and_cannot_decide():
    # Review finding 1: a voice task's final transcript replaces the
    # partial one mid-run (Brain.add_utterance). An asked and approved line
    # must stay recorded, and the proof cannot decide for the rest of the run.
    rec = Record()
    cmd = SimpleNamespace(verb="el_press", args={"element": SEARCH})
    rec.note(1, cmd, SimpleNamespace(confirmed=True, force=False), None, BEFORE, "search jev")
    rec.note(2, cmd, SimpleNamespace(confirmed=False, force=False), None, BEFORE, "search jev please")
    assert [r.asked for r in rec.lines] == [True, False]
    assert not rec.same_task("search jev please") and not rec.same_task("search jev")
    # Another task on the same brain whose turns did not start again: also mixed.
    rec2 = Record()
    rec2.note(1, cmd, SimpleNamespace(confirmed=False, force=False), None, BEFORE, "a")
    rec2.note(3, cmd, SimpleNamespace(confirmed=False, force=False), None, BEFORE, "b")
    assert not rec2.same_task("b")
    # A new run (turns start again) clears it.
    rec2.note(1, cmd, SimpleNamespace(confirmed=False, force=False), None, BEFORE, "b")
    assert rec2.same_task("b") and len(rec2.lines) == 1


# ---------------------------------------------------------------- the race
def answers(p):
    a = Answer("step_done", "predicate", backend="fake")
    a.probability = p
    return [a]


def run_race(decide_s, table_s, holds, shadow=False, monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setattr(tp, "SHADOW", shadow)
    logs, state = [], {"cancelled": False}

    async def decide():
        try:
            await asyncio.sleep(decide_s)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise
        return answers(0.1)

    async def table():
        await asyncio.sleep(table_s)
        return SEARCHED

    out = asyncio.run(race(decide, table, lambda t: None if holds else "no", lambda **kw: logs.append(kw)))
    return out, logs, state["cancelled"]


def test_a_proof_that_comes_first_cancels_the_decision(monkeypatch):
    (proved, got), logs, cancelled = run_race(1.0, 0.0, True, monkeypatch=monkeypatch)
    assert proved and got is None and cancelled
    assert logs == [{"proved": True, "shadow": False}]


def test_the_decision_answers_when_it_comes_first(monkeypatch):
    (proved, got), logs, cancelled = run_race(0.0, 0.5, True, monkeypatch=monkeypatch)
    assert not proved and got[0].probability == 0.1 and not cancelled
    assert logs[0]["reason"] == "the decision answered first"


def test_a_proof_that_does_not_hold_waits_for_the_decision(monkeypatch):
    (proved, got), logs, _ = run_race(0.05, 0.0, False, monkeypatch=monkeypatch)
    assert not proved and got[0].probability == 0.1
    assert logs == [{"proved": False, "shadow": False, "reason": "no", "decision_p": 0.1}]


def test_shadow_mode_keeps_the_decision_and_logs_the_proof(monkeypatch):
    (proved, got), logs, cancelled = run_race(0.05, 0.0, True, shadow=True, monkeypatch=monkeypatch)
    assert not proved and got[0].probability == 0.1 and not cancelled
    assert logs == [{"proved": True, "shadow": True, "reason": None, "decision_p": 0.1}]


def test_no_table_source_asks_only_the_decision():
    async def decide():
        return answers(0.7)

    proved, got = asyncio.run(race(decide, None, lambda t: None, lambda **kw: None))
    assert not proved and got[0].probability == 0.7


# ---------------------------------------------------------------- the loop
MENU_TASK = "Open the Actions menu and choose Archive."


def search_world():
    """The search field, the Search button and the result label: what the
    app shows after each line that changes it (None: nothing changed)."""
    state = {"value": "", "label": RESULT["value"]}

    def step(line):
        if line.startswith("type #1"):
            state["value"] = "Jev"
        elif line.startswith("press #2"):
            state["label"] = f"Results for {state['value']}"
        else:
            return None
        return (field(state["value"]) if state["value"] else FIELD, SEARCH, result(state["label"]))

    return (FIELD, SEARCH, RESULT), step


def menu_world():
    """The Actions menu: press #5 opens it, press #7 chooses Archive."""
    state = {"open": False, "opened": OPENED["value"]}

    def step(line):
        if line.startswith("press #5"):
            state["open"] = True
        elif line.startswith("press #7"):
            state["open"], state["opened"] = False, "Archive from the menu"
        else:
            return None
        rows = (FIELD, SEARCH, RESULT, ACTIONS, {**OPENED, "value": state["opened"]})
        return rows + ((ARCHIVE,) if state["open"] else ())

    return (FIELD, SEARCH, RESULT, ACTIONS, OPENED), step


def run_task(
    monkeypatch,
    task,
    replies,
    *,
    risk=0,
    approve=True,
    decide_ms=400,
    after_press=None,
    logs=None,
    world=search_world,
    on_brain=None,
):
    """A typed task in Background mode with a fake planner and a slow fake
    decider that says "not done"; the client answers every line and, after
    each line that changes `world`, sends a new frame with its element
    table. A confirmation is answered with `approve`. `after_press(brain)`
    runs once a press changed the app. `on_brain(brain)` runs for each brain
    made. `logs` collects the brains' telemetry events.
    Returns the lines that ran, the task's end state and the planner."""
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", json.dumps({"risk": risk, "step_done": 0.1}))
    monkeypatch.setenv("FREEFALL_FAKE_DECIDE_MS", str(decide_ms))
    planner = FakeProvider(script=replies)
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
    ran, end, brains = [], {}, []
    first, step = world()

    class Tele:
        def event(self, type_, **fields):
            if logs is not None:
                logs.append({"type": type_, **fields})

    async def run():
        as_brain_host(monkeypatch, "macos")
        async with client(decider="fake", platform="macos") as (ws, s):
            make = s.brain

            def keep(*a, **kw):
                b = make(*a, **kw)
                b.telemetry = Tele()
                if on_brain is not None:
                    on_brain(b)
                brains.append(b)
                return b

            monkeypatch.setattr(s, "brain", keep)
            await send(ws, "ax.elements", **payload(*first, seq=17))
            await asyncio.sleep(0.05)
            await send(ws, "input.text.append", text=task)
            seq = 17
            async with asyncio.timeout(20):
                while True:
                    event = json.loads(await ws.recv())
                    kind, data = event["type"], event["data"]
                    if kind == "confirm.request":
                        await send(ws, "confirm.reply", confirm_id=data["confirm_id"], approved=approve)
                    elif kind == "computer.commands":
                        for c in data["cmds"]:
                            ran.append(c["line"])
                            await send(
                                ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)]
                            )
                            els = step(c["line"])
                            if els is not None:
                                if c["line"].startswith("press") and after_press is not None and brains:
                                    after_press(brains[-1])
                                seq += 1
                                await ws.send(frame(seq, "green" if seq % 2 else "blue"))
                                await send(ws, "ax.elements", **payload(*els, table=f"t{seq}", seq=seq))
                    elif kind == "task.updated" and data.get("state") in ("done", "failed", "stopped", "cancelled"):
                        end.update(data)
                        return

    asyncio.run(run())
    return ran, end, planner


MENU_REPLIES = ["press #5\n", "press #7\n", 'done "archived from the menu"\n']


def test_the_table_ends_a_finished_task_without_the_decision(monkeypatch):
    ran, end, _ = run_task(monkeypatch, MENU_TASK, MENU_REPLIES, world=menu_world)
    # The decider says "not done" (0.1): only the table's proof can end it
    # here, before the planner's done line runs.
    assert end["state"] == "done", end
    assert ran == ["press #5", "press #7"]


def test_typing_then_pressing_search_waits_for_step_done(monkeypatch):
    # Review finding: "type a query, press the Search button" used to end
    # done on the first table after the press, often mid-load. Now the
    # decision answers (not done), so the planner's done line runs and is
    # not verified.
    logs = []
    ran, end, _ = run_task(monkeypatch, TASK, ['type #1 "Jev"\npress #2\n', 'done "searched for Jev"\n'], logs=logs)
    assert ran[:2] == ['type #1 "Jev"', "press #2"] and 'done "searched for Jev"' in ran, ran
    events = _proof_events(logs)
    assert events and all(not e["proved"] for e in events), events
    assert events[0]["reason"] == "a press after typing may load a page"
    assert not any(e["type"] == "early_done" for e in logs)
    assert end["state"] != "done", end


def test_a_split_task_is_not_done_after_typing(monkeypatch):
    # loop-split: typed in one turn, pressed in the next. Neither table proves it.
    logs = []
    ran, _end, planner = run_task(
        monkeypatch, TASK, ['type #1 "Jev"\n', "press #2\n", 'done "searched for Jev"\n'], logs=logs
    )
    assert ran[:2] == ['type #1 "Jev"', "press #2"]
    assert len(planner.calls) >= 3, "the done turn was planned: neither the typing nor the press ended the task"
    reasons = [e["reason"] for e in _proof_events(logs)]
    assert reasons[:2] == ["the last turn ended on typing", "a press after typing may load a page"], reasons


def test_a_decision_that_failed_once_keeps_the_proof_off_for_the_run(monkeypatch):
    # Review finding: the off switch read only the last call. The first
    # decision fails, later ones answer: the proof stays off all run.
    def fail_once(brain):
        real, calls = brain.decider.decide, []

        async def decide(questions, **kw):
            if any(q.name == "step_done" for q in questions):
                calls.append(1)
                if len(calls) == 1:
                    raise RuntimeError("decider down")
            return await real(questions, **kw)

        brain.decider.decide = decide

    logs = []
    ran, _end, _ = run_task(monkeypatch, MENU_TASK, MENU_REPLIES, world=menu_world, logs=logs, on_brain=fail_once)
    assert ran[:2] == ["press #5", "press #7"]
    assert any(e["type"] == "decision_error" for e in logs)
    assert any(e["type"] == "decision" for e in logs), "a later decision call succeeded"
    assert not any(e.get("by") == "table_proof" for e in logs if e["type"] == "early_done")
    events = _proof_events(logs)
    assert events and events[-1]["reason"] == "the decision model failed in this run", events
    assert 'done "archived from the menu"' in ran


def test_a_new_run_clears_the_failure(monkeypatch):
    b = SimpleNamespace()
    tp.decision_failed(b)
    assert tp.record_for(b).decider_failed
    tp.new_run(b)
    assert not tp.record_for(b).decider_failed and tp.record_for(b).lines == []


@pytest.mark.usefixtures("unnamed_points_run")
def test_a_full_screen_turn_is_left_to_the_decision(monkeypatch):
    # Full screen: the client sends no element table, so the proof cannot
    # decide; the decision answers (not done) and the planner's done runs.
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", json.dumps({"risk": 0, "step_done": 0.1}))
    monkeypatch.setenv("FREEFALL_FAKE_DECIDE_MS", "50")
    planner = FakeProvider(script=["click 100 18\n", 'done "searched for Jev"\n'])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
    ran, logged = [], []
    original = tp.prove

    def spy(*a, **kw):
        why = original(*a, **kw)
        logged.append(why)
        return why

    monkeypatch.setattr(tp, "prove", spy)
    # A scripted planner only runs in dry-run; name a real model (stand-in key) and route it to the fake one.
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    async def run():
        as_brain_host(monkeypatch, "macos")
        async with client(target=None, decider="fake", platform="macos") as (ws, s):
            assert s.elements.latest is None
            s.cfg.provider = "openai:gpt-test"
            s.cfg.max_turns = 2
            await send(ws, "input.text.append", text=TASK)
            async with asyncio.timeout(20):
                while True:
                    event = json.loads(await ws.recv())
                    kind, data = event["type"], event["data"]
                    if kind == "computer.commands":
                        for c in data["cmds"]:
                            ran.append(c["line"])
                            await send(
                                ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)]
                            )
                            s.ring.push(Frame(b"\xff\xd8fs" + len(ran).to_bytes(2, "big"), W, H, s.clock.now()))
                    elif kind == "task.updated" and data.get("state") in ("done", "failed", "stopped", "cancelled"):
                        return

    asyncio.run(run())
    assert 'done "searched for Jev"' in ran, ran
    # No element store in full screen: the proof is never even tried (or, given a store, never holds).
    assert all(why is not None for why in logged), logged


def test_a_task_the_table_cannot_prove_is_left_to_the_decision(monkeypatch):
    # A send word: the proof never applies, the decision says not done, and
    # the planner's own done line runs (then its check says not done).
    task = "Type Jev into the search field, then press the Search button and send it."
    ran, _end, _ = run_task(monkeypatch, task, ['type #1 "Jev"\npress #2\n', 'done "searched for Jev"\n'])
    assert ran[:2] == ['type #1 "Jev"', "press #2"]
    assert 'done "searched for Jev"' in ran


def _proof_events(logs):
    return [e for e in logs if e["type"] == "table_proof"]


def test_a_line_the_user_confirmed_leaves_it_to_the_decision(monkeypatch):
    # Review finding: a real gate confirmation through the loop. The risk score
    # (4 of 0 to 4) makes the gate ask before the press; the user says yes. The
    # proof then never decides, and the planner's done line runs.
    logs = []
    ran, _end, _ = run_task(
        monkeypatch, TASK, ['type #1 "Jev"\npress #2\n', 'done "searched for Jev"\n'], risk=4, logs=logs
    )
    assert ran[:2] == ['type #1 "Jev"', "press #2"] and 'done "searched for Jev"' in ran
    events = _proof_events(logs)
    assert events and all(not e["proved"] for e in events), events
    assert events[0]["reason"] == "a line of this task was asked about"


def test_a_line_the_user_declined_never_gets_a_proof(monkeypatch):
    logs = []
    ran, _end, _ = run_task(
        monkeypatch,
        TASK,
        ['type #1 "Jev"\npress #2\n', 'done "searched for Jev"\n'],
        risk=4,
        approve=False,
        logs=logs,
    )
    assert "press #2" not in ran
    assert all(not e["proved"] for e in _proof_events(logs))
    assert not any(e["type"] == "early_done" for e in logs)


def test_a_task_text_change_mid_run_leaves_it_to_the_decision(monkeypatch):
    # Review finding 1: the final transcript replaces the partial one
    # while the run goes on (Brain.add_utterance).
    def finish_speaking(brain):
        brain.task_from_partial = True
        brain.add_utterance(TASK + " Thanks.")

    logs = []
    ran, _end, _ = run_task(
        monkeypatch,
        TASK,
        ['type #1 "Jev"\npress #2\n', 'done "searched for Jev"\n'],
        after_press=finish_speaking,
        logs=logs,
    )
    assert 'done "searched for Jev"' in ran
    events = _proof_events(logs)
    assert events and events[0]["reason"] == "the task text changed during the run", events


def test_a_proof_beats_a_decision_that_would_time_out(monkeypatch):
    # Review finding 3, documented behaviour: a proof that holds before
    # the decision answers ends the task, even when that decision would have
    # timed out (before, one more planner turn). The run names the table.
    from freefall.brain import loop

    monkeypatch.setattr(loop, "DECIDE_TIMEOUT_S", 1.0)

    def slow_after_the_first(brain):
        # The first step_done (menu open, no proof) answers; the next would time out.
        real, calls = brain.decider.decide, []

        async def decide(questions, **kw):
            if any(q.name == "step_done" for q in questions):
                calls.append(1)
                if len(calls) > 1:
                    await asyncio.sleep(5)
            return await real(questions, **kw)

        brain.decider.decide = decide

    logs = []
    ran, end, _ = run_task(
        monkeypatch, MENU_TASK, MENU_REPLIES, world=menu_world, logs=logs, on_brain=slow_after_the_first
    )
    assert end["state"] == "done" and ran == ["press #5", "press #7"]
    done = [e for e in logs if e["type"] == "early_done"]
    assert done and done[0]["by"] == "table_proof"
    assert not any(e["type"] == "decision_error" for e in logs)  # cancelled, never timed out


def test_the_run_says_the_table_decided(monkeypatch):
    # Review finding 4: the summary and the run record name the table.
    logs = []
    ran, end, _ = run_task(monkeypatch, MENU_TASK, MENU_REPLIES, world=menu_world, logs=logs)
    assert end["state"] == "done"
    done = [e for e in logs if e["type"] == "early_done"]
    assert done == [{"type": "early_done", "turn": 3, "p": tp.PROOF_P, "by": "table_proof"}], done
    notes = " ".join(end.get("notes") or [])
    assert "step_done" not in notes, notes


# ---------------------------------------------------------------- the test-Mac check
def test_the_check_script_counts_disagreements(tmp_path, capsys):
    import importlib.util
    from pathlib import Path

    # A dev check script: the public tree does not export it.
    path = Path(__file__).resolve().parents[1] / "scripts" / "table_proof_check.py"
    if not path.is_file():
        pytest.skip("no scripts/table_proof_check.py in this tree")
    spec = importlib.util.spec_from_file_location("table_proof_check", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    run = tmp_path / "runs" / "a.jsonl"
    run.parent.mkdir()
    rows = [
        {"type": "turn", "t": 0},
        {"type": "table_proof", "turn": 2, "proved": True, "shadow": True, "reason": None, "decision_p": 0.95},
        {
            "type": "table_proof",
            "turn": 3,
            "proved": False,
            "shadow": True,
            "reason": "the task has",
            "decision_p": 0.1,
        },
    ]
    run.write_text("\n".join(json.dumps(r) for r in rows) + "\n{cut off", encoding="utf-8")
    assert mod.main([str(tmp_path / "runs"), "--check"]) == 0
    assert "PASS: 1/1" in capsys.readouterr().out
    bad = {"type": "table_proof", "turn": 4, "proved": True, "shadow": True, "reason": None, "decision_p": 0.3}
    (tmp_path / "runs" / "b.jsonl").write_text(json.dumps(bad) + "\n", encoding="utf-8")
    assert mod.main([str(tmp_path / "runs"), "--check"]) == 1
    assert "DISAGREED" in capsys.readouterr().out
    empty = tmp_path / "none.jsonl"
    empty.write_text("", encoding="utf-8")
    assert mod.main([str(empty), "--check"]) == 1
