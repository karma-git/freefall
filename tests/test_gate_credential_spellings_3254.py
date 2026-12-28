"""The credential-name floor reads password names spelled apart and the
Unix way (public #3254, reported by dhrish-s).

A field the app did not mark secure (a web form with a plain text role, a
custom widget) asks by its name. `Password`, `Passcode` and `pwd` asked;
`passwd`, `Pass code`, `pass-phrase`, `pass_word` and `pass.word` did not,
so typing into them ran with confirmations off. They ask now. Words that
only start or end with pass (passport, compass, bypass) still do not, a
settings link named "Pass Codes" still opens its list unasked, and a
"Forgot pass code?" link reads like "Forgot password?".

Never laxer: every name main asks for still asks, checked with main's three
patterns against this tree over every fixture text that names pass, pwd or
the exception words."""

import asyncio
import json
import re
from pathlib import Path

import pytest
from brain_host import as_brain_host

from freefall.safety import gate as g

from test_gate_always_ask import gate, line

ROOT = Path(__file__).resolve().parents[1]

NEW_SPELLINGS = [
    "passwd",
    "PASSWD",
    "Passwd",
    "passwd2",
    "user_passwd",
    "txtPasswd",
    "passwdField",
    "pass_word",
    "pass-word",
    "pass.word",
    "pass word",
    "Pass Word",
    "Pass code",
    "pass-code",
    "pass_code",
    "pass.code",
    "pass-phrase",
    "Pass phrase",
    "Pass-wort",
    "Enter your pass word",
    "Pass codes",
]

NOT_CREDENTIALS = [
    "passport",
    "Passport",
    "passenger",
    "Passenger name",
    "compass",
    "bypass",
    "passive",
    "pass the salt",
    "Pass",
    "Boarding pass",
    "compass codes",
    "bypass codes",
]


@pytest.fixture(autouse=True)
def _host(monkeypatch):
    as_brain_host(monkeypatch, "macos")


@pytest.mark.parametrize("name", NEW_SPELLINGS)
@pytest.mark.parametrize("key", ["title", "label", "placeholder"])
def test_a_password_name_spelled_apart_or_the_unix_way_asks(name, key):
    field = {"id": 1, "role": "AXTextField", key: name}
    assert g.always_ask_target(field).startswith("credentials"), (key, name)


@pytest.mark.parametrize("name", NEW_SPELLINGS)
def test_typing_into_such_a_field_asks_with_confirmations_off(name):
    asked = []
    gt = gate("macos", confirmations=False, asked=asked)
    field = dict(n=1, role="AXTextField", title=name, x=4, y=10, w=40, h=6)
    asyncio.run(gt.check(line('type #1 "hunter2"', field)))
    assert asked and "credentials" in asked[0][1], (name, asked)


@pytest.mark.parametrize("name", NOT_CREDENTIALS)
@pytest.mark.parametrize("role", ["AXTextField", "AXButton"])
def test_words_that_only_contain_pass_do_not_ask(name, role):
    assert g.always_ask_target({"id": 1, "role": role, "title": name}) == "", (role, name)


@pytest.mark.parametrize("name", ["Pass Codes", "Pass words", "pass-codes", "Pass_words", "Passwords", "Passcodes"])
def test_a_settings_link_named_for_the_list_still_opens_unasked(name):
    for role in ("AXLink", "AXMenuItem", "AXRow"):
        assert g.always_ask_target({"id": 1, "role": role, "title": name}) == "", (role, name)


@pytest.mark.parametrize(
    "name", ["Forgot pass code?", "Forgot your pass-word?", "Show pass word", "Hide pass_word", "Forgot password?"]
)
def test_forgot_and_show_links_read_like_main_reads_the_joined_word(name):
    assert g.always_ask_target({"id": 1, "role": "AXButton", "title": name}) == "", name


# ----------------------------------------------------------- never laxer

# main's patterns before public #3254, as they were.
MAIN_CREDENTIAL_FIRST = (
    r"\bpass(?:word|code|phrase|wort)s?\b|\bpwd\b|\b(?:enter (?:your |the )?)?pin (?:code|number)\b|"
    r"\benter (?:your |the )?pin\b|"
)
MAIN_NOT_ALWAYS = re.compile(
    r"\bforgot(?:ten)? (?:your |my |the )?(?:password|passcode|user ?name|login|pin)\b\??"
    r"|\b(?:show|hide|reveal|view) (?:the )?password\b"
    r"|\bcheck ?-?out (?:a |the |this )?(?:new )?(?:branch|tag|commit|revision|files?|remote|pr|pull request)\b"
    r"|\bgit checkout\b",
    re.I,
)
MAIN_NAV_NOUNS = re.compile(
    r"\b(?:payments|payment (?:methods?|settings|history|options|details|info(?:rmation)?|successful|received|"
    r"failed|pending|due)|passwords|passcodes|passkeys?|login items?|apple id|credentials|user ?names|"
    r"signatures|subscriptions|purchases|purchased|billing)\b",
    re.I,
)
ROLES = ["AXTextField", "AXButton", "AXLink", "AXStaticText", "AXCheckBox"]
WORDS = re.compile(r"pass|pwd|forgot|show|hide|reveal|view|payment|login|user", re.I)


def _main_credentials() -> re.Pattern:
    ours = g._CREDENTIAL_NAMES
    first = ours.split("|kennw|", 1)
    assert len(first) == 2
    rest = "kennw|" + first[1]
    return re.compile(MAIN_CREDENTIAL_FIRST + rest, re.I)


def _corpus() -> list[str]:
    fixture = json.loads((ROOT / "clients/brain/gate/tests/fixtures/gate_cases.json").read_text(encoding="utf-8"))
    texts = {row[0] for row in fixture["texts"] if len(row[0]) <= 200 and WORDS.search(row[0])}
    texts |= set(NEW_SPELLINGS) | set(NOT_CREDENTIALS)
    texts |= {
        "Forgot pass code? Sign in",
        "Show pass word and log in",
        "Forgot password? Sign in",
        "Payment methods",
        "Passwords",
        "Pass codes and sign in",
        "Reset pass word for your Apple ID",
        "Forgot your passcode",
        "Show the password",
        "View password",
        "Login",
        "User name",
        "Card number",
        "Sign the form",
        "Pay $40",
    }
    return sorted(texts)


def test_every_name_main_asks_for_still_asks(monkeypatch):
    texts = _corpus()
    assert len(texts) > 300
    main_names = (("credentials", _main_credentials()),) + g.ALWAYS_ASK_NAMES[1:]
    elements = [{"id": 1, "role": r, "title": t} for t in texts for r in ROLES]

    def targets() -> list[str]:
        return [g.always_ask_target(e) for e in elements]

    ours = targets()
    with monkeypatch.context() as m:
        m.setattr(g, "ALWAYS_ASK_NAMES", main_names)
        m.setattr(g, "_NOT_ALWAYS", MAIN_NOT_ALWAYS)
        m.setattr(g, "_NAV_NOUNS", MAIN_NAV_NOUNS)
        mains = targets()
    laxer = [(e["role"], e["title"]) for e, a, b in zip(elements, mains, ours, strict=True) if a and not b]
    assert not laxer, laxer[:20]
    # The change asks for the new spellings and for nothing main did not
    # name a credential: every new ask is a credentials ask.
    new = [(e["role"], e["title"], b) for e, a, b in zip(elements, mains, ours, strict=True) if b and not a]
    assert new and all(b.startswith("credentials") for _, _, b in new), new[:20]
    assert any(t == "passwd" for _, t, _ in new)
