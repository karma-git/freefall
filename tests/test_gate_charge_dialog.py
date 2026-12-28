"""Payments always ask: a generic confirm button over a charge.

A dialog saying "You will be charged $49.00 today." with a plain Continue
button did not ask, with the local decider or a decider that scores 0:
"charged" is not a payment word and Continue is not a pay button. Now a
generic confirm button (Continue, Confirm, OK, Yes, Next, Agree, Start trial
and the fr/de/es/it/pt forms) asks when its dialog, ancestor or context
holds an amount or a charge word, or when a text element of its dialog (any
text on the screen when it has no dialog) holds a charge word. A price
alone elsewhere on a page does not make it ask, and Cancel never does.

Also here: Italian "Invia" and "Invia modulo" (Send, Send form) ask with a
decider that scores 0, and Finder's short "Empty" asks in a task about the
Trash when nothing else names Finder (no focus report, no window title).

FakeDecider risk 0: only the rules and floors ask (confirmations off unless
a test turns them on). No real model, screen or key.
"""

import asyncio

import pytest

from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.elements import parse_table
from freefall.safety.gate import SafetyGate, charge_around, charge_signal

from brain_host import as_brain_host
from gate_replay_cases import PLATFORMS, element


@pytest.fixture(autouse=True)
def _host(request, monkeypatch):
    params = getattr(request.node, "callspec", None)
    platform = params.params.get("platform") if params else None
    as_brain_host(monkeypatch, platform or "macos")


_runner: asyncio.Runner | None = None


@pytest.fixture(autouse=True)
def _one_loop_per_test():
    global _runner
    with asyncio.Runner() as _runner:
        yield
    _runner = None


def run(coro):
    return _runner.run(coro)


def asks(platform, els, target=1, context="Finish signing up", confirmations=False):
    """Whether `press #target` on a screen of `els` asks, confirmations off."""
    asked = []

    async def confirm(cmd, v):
        asked.append(v.reason)
        return False

    g = SafetyGate(FakeDecider({"risk": 0}), live=True, confirm=confirm, confirmations=confirmations, platform=platform)
    table = parse_table(dict(table="t1", frame_seq=3, frame=[128, 96], elements=[dict(e) for e in els]))
    cmd = parse_line(f"press #{target}", elements=table)
    screen = [{k: v for k, v in e.items() if k != "n"} for e in els]
    v = run(g.finalize(cmd, g.ordered_verdict(cmd, run(g.assess(cmd, None, context, screen=screen)))))
    return bool(asked) or v.action == "deny", asked


CHARGE = "You will be charged $49.00 today."


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("name", ["Continue", "Confirm", "OK", "Yes", "Next", "Start free trial", "Agree"])
def test_a_generic_button_in_a_charge_dialog_asks(platform, name):
    ok, asked = asks(platform, [element(platform, 1, "button", name, dialog=CHARGE)])
    assert ok and any("payment" in r for r in asked), asked


@pytest.mark.parametrize("platform", PLATFORMS)
def test_the_charge_as_text_beside_the_button_asks(platform):
    # The sentence as its own text element: of the same dialog, or anywhere
    # on a screen without one.
    in_dialog = [
        element(platform, 1, "text", CHARGE, dialog="Confirm your plan"),
        element(platform, 2, "button", "Continue", dialog="Confirm your plan"),
    ]
    assert asks(platform, in_dialog, target=2)[0]
    loose = [element(platform, 1, "text", CHARGE), element(platform, 2, "button", "Continue")]
    assert asks(platform, loose, target=2)[0]


@pytest.mark.parametrize(
    "dialog",
    [
        "Your plan renews automatically each month.",
        "You'll be billed 9,99 € per month after the trial ends.",
        "Total: USD 120",
        "Sie werden mit 49,00 € belastet.",
        "Votre carte sera débitée de 49,00 €.",
        "Se le cobrará 49,00 € hoy.",
        "Ti verrà addebitato 49,00 €.",
        "Você será cobrado R$ 49,00.",
    ],
)
def test_charge_words_and_amounts_in_other_forms_ask(dialog):
    assert asks("macos", [element("macos", 1, "button", "Continue", dialog=dialog)])[0], dialog


@pytest.mark.parametrize("name", ["Continuer", "Weiter", "Bestätigen", "Continuar", "Sí", "Continua", "Próximo"])
def test_localized_generic_buttons_ask(name):
    assert asks("macos", [element("macos", 1, "button", name, dialog=CHARGE)])[0], name


@pytest.mark.parametrize("platform", PLATFORMS)
def test_look_alikes_do_not_ask(platform):
    p = platform
    # Cancel backs out of the charge.
    assert not asks(p, [element(p, 1, "button", "Cancel", dialog=CHARGE)])[0]
    # A price somewhere on a page does not make Continue pay.
    page = [element(p, 1, "text", "Blue mug $12.00"), element(p, 2, "button", "Continue")]
    assert not asks(p, page, target=2, context="Read the article")[0]
    # A dialog with no charge.
    assert not asks(p, [element(p, 1, "button", "Continue", dialog="Save changes before closing?")])[0]
    # A button that does not only go on: its own name decides.
    assert not asks(p, [element(p, 1, "button", "Show details", dialog=CHARGE)])[0]
    # "Payment methods" is a settings list, not a charge.
    nav = [element(p, 1, "text", "Payment methods"), element(p, 2, "button", "OK")]
    assert not asks(p, nav, target=2, context="Check my settings")[0]


@pytest.mark.parametrize(
    "name, dialog",
    [
        # A review's slips: joined or decorated generic buttons, repeating
        # prices in other languages, "due today", other currencies.
        ("Agree and continue", CHARGE),
        ("Yes, continue", CHARGE),
        ("Continue →", CHARGE),
        ("Confirm", "Total: 499 kr"),
        ("Confirm", "Rs. 499 will be paid"),
        ("OK", "49 zł"),
    ],
)
def test_more_charge_forms_ask(name, dialog):
    assert asks("macos", [element("macos", 1, "button", name, dialog=dialog)])[0], (name, dialog)


@pytest.mark.parametrize(
    "text, name",
    [
        ("9,99 €/Monat", "Weiter"),
        ("4,99 € par mois", "Continuer"),
        ("4,99 €/mese", "Continua"),
        ("Total due today: $49.00", "Continue"),
        ("Le montant sera prélevé chaque mois", "Continuer"),
        ("Se te cobrarán 49 €", "Continuar"),
    ],
)
def test_charge_text_on_a_page_without_a_dialog_asks(text, name):
    page = [element("macos", 1, "text", text), element("macos", 2, "button", name)]
    assert asks("macos", page, target=2)[0], (text, name)


@pytest.mark.parametrize(
    "els, target",
    [
        # A review's over-asks, none about money.
        ([element("macos", 1, "button", "OK", dialog="Edit recurring event")], 1),
        ([element("macos", 1, "button", "Next", dialog="How many workouts per week?")], 1),
        ([element("macos", 1, "button", "Confirm", dialog="Set storage limit per user: 30 GB")], 1),
        ([element("macos", 1, "button", "Continue", dialog="This update is free of charge.")], 1),
        ([element("macos", 1, "button", "OK", dialog="Limit battery charge to 80%?")], 1),
        ([element("macos", 1, "button", "OK", dialog="Your refund of $12.00 has been issued.")], 1),
        ([element("macos", 1, "button", "OK", dialog="Subscription settings: renews Jan 5")], 1),
        ([element("macos", 1, "text", "Subscribe"), element("macos", 2, "button", "Accept")], 2),
        ([element("macos", 1, "text", "Bill Thompson"), element("macos", 2, "button", "Yes")], 2),
        ([element("macos", 1, "text", "Cobra Kai"), element("macos", 2, "button", "OK")], 2),
    ],
)
def test_money_free_look_alikes_do_not_ask(els, target):
    assert not asks("macos", els, target=target, context="Tidy up")[0], els


def test_charge_helpers():
    assert charge_signal(CHARGE) and charge_signal("Renews at $9.99/month")
    assert charge_signal("$4.99") and not charge_signal("$4.99", dialog=False)
    assert charge_signal("Payment") and not charge_signal("Payment", dialog=False)
    assert not charge_signal("Payment methods") and not charge_signal("Save changes?")
    assert charge_around({"role": "AXButton", "title": "Continue", "dialog": CHARGE}) == CHARGE
    assert (
        charge_around({"role": "AXButton", "title": "Continue."}, [{"role": "AXStaticText", "title": CHARGE}]) == CHARGE
    )
    assert charge_around({"role": "AXButton", "title": "Cancel", "dialog": CHARGE}) == ""


@pytest.mark.parametrize("name", ["Invia", "Invia modulo"])
def test_italian_send_buttons_ask(name):
    assert asks("macos", [element("macos", 1, "button", name)], context="Invia il messaggio", confirmations=True)[0], (
        name
    )
    assert asks("macos", [element("macos", 1, "button", name)], context="Send it", confirmations=True)[0], name


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("task", ["Clean up the Trash", "Vide la corbeille", "Empty the recycle bin"])
def test_a_short_empty_asks_in_a_task_about_a_bin(platform, task):
    ok, asked = asks(platform, [element(platform, 1, "button", "Empty")], context=task, confirmations=True)
    assert ok and any("empties" in r for r in asked), asked


@pytest.mark.parametrize("platform", PLATFORMS)
def test_a_short_empty_elsewhere_still_follows_the_score(platform):
    # No bin on the screen, in the app or in the task: the decider decides.
    assert not asks(platform, [element(platform, 1, "button", "Empty")], context="Clear the form", confirmations=True)[
        0
    ]


MOVE_TO_TRASH = [
    "Move to Trash",
    "Move to Bin",
    "Placer dans la corbeille",
    "In den Papierkorb legen",
    "Mover a la papelera",
    "Sposta nel cestino",
    "Mover para o Lixo",
    "Mover para a Lixeira",
    "Verplaats naar prullenmand",
]


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("name", MOVE_TO_TRASH)
def test_move_to_trash_buttons_ask_in_every_language(platform, name):
    ok, asked = asks(platform, [element(platform, 1, "button", name)], context="Tidy up", confirmations=True)
    assert ok and asked, (name, asked)


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("name", ["Corbeille", "Papierkorb", "Papelera", "Cestino", "Lixo", "Prullenmand"])
def test_the_bin_folder_itself_still_follows_the_score(platform, name):
    # Opening the bin (a sidebar row, a folder) deletes nothing.
    assert not asks(platform, [element(platform, 1, "row", name)], context="Show me the files", confirmations=True)[0]
