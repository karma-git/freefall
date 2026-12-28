"""Replay follows the history used by run, unless given an explicit path."""

import json

import pytest

from freefall import config
from freefall.cli import main


@pytest.fixture
def history(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FREEFALL_RUNS_DIR", raising=False)
    user = tmp_path / "user.toml"
    monkeypatch.setattr(config, "CONFIG_PATHS", [user, config.CWD_CONFIG])
    for name in ("runs", "user logs", "env logs"):
        folder = tmp_path / name
        folder.mkdir()
        record = {"type": "session", "provider": f"fake:{name}"}
        (folder / "session.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    return user


def test_replay_honors_the_user_config_and_environment(history, monkeypatch, capsys):
    history.write_text('runs_dir = "user logs"\n', encoding="utf-8")
    assert main(["replay"]) == 0
    assert "fake:user logs" in capsys.readouterr().out
    monkeypatch.setenv("FREEFALL_RUNS_DIR", "env logs")
    assert main(["replay"]) == 0
    assert "fake:env logs" in capsys.readouterr().out


def test_working_directory_config_cannot_redirect_replay(history, capsys):
    config.CWD_CONFIG.write_text('runs_dir = "user logs"\n', encoding="utf-8")
    assert main(["replay"]) == 0
    assert "fake:runs" in capsys.readouterr().out


@pytest.mark.parametrize("path", ["runs", "runs/session.jsonl"])
def test_explicit_replay_does_not_need_working_config(history, path, monkeypatch, capsys):
    history.write_text("invalid = [", encoding="utf-8")
    monkeypatch.setenv("FREEFALL_RUNS_DIR", "env logs")
    assert main(["replay", path]) == 0
    assert "fake:runs" in capsys.readouterr().out


def test_missing_configured_history_does_not_fall_back_to_another_run(history, monkeypatch, capsys):
    monkeypatch.setenv("FREEFALL_RUNS_DIR", "missing logs")
    assert main(["replay"]) == 1
    output = capsys.readouterr()
    assert "missing logs" in output.err and "fake:runs" not in output.out
