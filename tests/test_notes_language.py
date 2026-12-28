"""A settings client needs one JSON response even if the voice language is invalid."""

import json

import pytest

from freefall.cli import main


@pytest.mark.parametrize("source", ["config", "environment"])
@pytest.mark.parametrize("command", [["list"], ["add", "Mail", "new note"], ["remove", "Mail"], ["clear"]])
def test_invalid_language_returns_a_notes_error_before_accessing_storage(
    source, command, tmp_path, monkeypatch, capsys
):
    path = tmp_path / "settings.toml"
    path.write_text('stt_language = "invalid"\n' if source == "config" else "", encoding="utf-8")
    monkeypatch.delenv("FREEFALL_STT_LANGUAGE", raising=False)
    if source == "environment":
        monkeypatch.setenv("FREEFALL_STT_LANGUAGE", "invalid")
    monkeypatch.setattr("freefall.app_notes.AppNotes.in_data_dir", lambda *_: pytest.fail("opened notes"))
    assert main(["notes", "--config", str(path), "--json", *command]) == 2
    output = capsys.readouterr()
    assert not output.err and len(output.out.splitlines()) == 1
    result = json.loads(output.out)
    assert not result["ok"] and result["app"] is None and result["apps"] == {}
    assert result["enabled"] is True and "unknown language" in result["error"]
    assert "FREEFALL_STT_LANGUAGE" in result["error"]


def test_valid_language_override_still_allows_notes(tmp_path, monkeypatch, capsys):
    path = tmp_path / "settings.toml"
    path.write_text('stt_language = "invalid"\n', encoding="utf-8")
    monkeypatch.setenv("FREEFALL_STT_LANGUAGE", "pt-BR")
    monkeypatch.setenv("FREEFALL_DATA_DIR", str(tmp_path / "data"))
    assert main(["notes", "--config", str(path), "--json", "list"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"]


def test_explicit_language_flag_keeps_its_cli_error(tmp_path, monkeypatch):
    path = tmp_path / "settings.toml"
    path.write_text("", encoding="utf-8")
    monkeypatch.setattr("freefall.cli._perm_checks", lambda: pytest.fail("started doctor"))
    with pytest.raises(SystemExit, match="unknown language"):
        main(["doctor", "--config", str(path), "--stt-language", "invalid"])
