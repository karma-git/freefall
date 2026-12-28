"""Public #3425: notes saved for "ΦΩΣ" were missing for "ΦΩΣ.app" and
"ΦΩΣ.EXE". app_key lowered the name before cutting the suffix, and Python
lowers a capital sigma at the end of a word to the final form (ς) but to σ
when ".app" follows it, so the two spellings got different keys."""

import pytest

from freefall.app_notes import AppNotes, AppNotesError, app_key


@pytest.fixture
def store(tmp_path):
    return AppNotes.in_data_dir(tmp_path / "data")


@pytest.mark.parametrize(
    "name",
    [
        "ΦΩΣ",
        "ΦΩΣ.app",
        "ΦΩΣ.EXE",
        "ΦΩΣ.APP",
        "ΦΩΣ.Exe",
        "ΦΩΣ.aPp",
        " ΦΩΣ.app ",
        "ΦΩΣ .app",
        "φως",
        "Φως.app",
    ],
)
def test_final_sigma_names_share_one_key(name):
    assert app_key(name) == "φως"


@pytest.mark.parametrize(
    "names,expected",
    [
        (["ΚΟΣΜΟΣ", "ΚΟΣΜΟΣ.app", "κοσμος.EXE", "ΚοσμοΣ.Exe"], "κοσμος"),
        (["ΟΔΥΣΣΕΥΣ", "ΟΔΥΣΣΕΥΣ.APP", "Οδυσσευς.app"], "οδυσσευς"),
        (["ΚΌΣΜΟΣ", "ΚΌΣΜΟΣ.app", "κόσμος"], "κόσμος"),
        (["ΣΑΣ", "ΣΑΣ.exe"], "σας"),
    ],
)
def test_other_final_sigma_names(names, expected):
    assert {app_key(name) for name in names} == {expected}


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Mail", "mail"),
        ("mail.app", "mail"),
        ("Mail.exe", "mail"),
        (" Mail.APP ", "mail"),
        ("Mail.Exe", "mail"),
        ("Mail .app", "mail"),
        ("Mail.app.exe", "mail.app"),
        ("Mailspring", "mailspring"),
        ("app", "app"),
        (".app", ""),
        ("Straße", "straße"),
        ("Strasse", "strasse"),
    ],
)
def test_other_names_keep_their_keys(name, expected):
    assert app_key(name) == expected


def test_issue_reproduction(store):
    store.add("ΦΩΣ", "one")
    assert store.for_app("ΦΩΣ.app") == ("ΦΩΣ", ["one"])
    assert store.for_app("ΦΩΣ.EXE") == ("ΦΩΣ", ["one"])
    assert store.add("ΦΩΣ.app", "two") == ("ΦΩΣ", ["one", "two"])
    assert sorted(store.all()) == ["ΦΩΣ"]


def test_suffixed_name_first_then_bare_name(store):
    store.add("ΟΔΥΣΣΕΥΣ.APP", "one")
    assert store.for_app("ΟΔΥΣΣΕΥΣ") == ("ΟΔΥΣΣΕΥΣ.APP", ["one"])
    assert store.add("Οδυσσευς.Exe", "two") == ("ΟΔΥΣΣΕΥΣ.APP", ["one", "two"])
    assert store.remove("ΟΔΥΣΣΕΥΣ") == "ΟΔΥΣΣΕΥΣ.APP"
    assert store.all() == {}


def test_suffix_only_is_still_refused(store):
    with pytest.raises(AppNotesError):
        store.add(".APP", "one")
