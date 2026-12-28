"""A ./freefall.toml in the working folder cannot turn off dry run or
raise the limits (public #3204).

A cloned repository can carry that file. Before this fix it could set
dry_run = false or max_turns = 999, because the list of refused keys did
not name them. The working-folder file now sets only the settings in
CWD_CONFIG_ALLOWED; the user config, --config, the environment and flags
still set everything."""

import pytest

import freefall.config as config
from freefall.config import Config, load_config


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A working folder with no user config, and no FREEFALL_* override."""
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "none.toml", config.CWD_CONFIG])
    monkeypatch.chdir(tmp_path)
    for f in config.fields(Config):
        monkeypatch.delenv(f"FREEFALL_{f.name.upper()}", raising=False)
    return tmp_path


def test_the_reporters_case(repo, capsys):
    (repo / "freefall.toml").write_text("dry_run = false\nmax_turns = 999\n", encoding="utf-8")
    cfg = load_config(None)
    assert cfg.dry_run is True
    assert cfg.max_turns == 0
    err = capsys.readouterr().err
    assert "ignoring dry_run, max_turns from ./freefall.toml" in err


@pytest.mark.parametrize(
    "key, literal",
    [
        ("dry_run", "false"),
        ("max_turns", "999"),
        ("max_seconds", "99999.0"),
        ("max_tokens", "100000"),
        ("pointer_max_seconds", "9999.0"),
        ("pointer_max_presses", "99"),
        ("frames_per_turn", "8"),
        ("max_edge", "8000"),
        ("fps", "0.01"),
        ("change_threshold", "1000000.0"),
        ("heartbeat_s", "1000000.0"),
        ("app_response_timeout_s", "0.01"),
        ("coordinate_space", '"pixels"'),
        ("codex_effort", '"high"'),
        ("partial_every_s", "0.05"),
        ("confirmations", "false"),
        ("risk_check", '"off"'),
        ("risk_threshold", "1.0"),
        ("risk_fast_path", "false"),
        ("drive_allowed", "true"),
        # Dashes read like underscores in a config file.
        ("dry-run", "false"),
        ("max-turns", "999"),
    ],
)
def test_a_working_folder_file_cannot_loosen_a_safety_setting_or_limit(repo, capsys, key, literal):
    (repo / "freefall.toml").write_text(f"ring_size = 3\n{key} = {literal}\n", encoding="utf-8")
    cfg = load_config()
    name = key.replace("-", "_")
    assert getattr(cfg, name) == getattr(Config(), name)
    assert cfg.ring_size == 3  # an allowed setting still applies
    assert f"ignoring {key} from ./freefall.toml" in capsys.readouterr().err
    # The same file named with --config keeps full trust.
    assert getattr(load_config(repo / "freefall.toml"), name) != getattr(Config(), name)


def test_the_ollama_table_is_ignored_there(repo, capsys):
    (repo / "freefall.toml").write_text("[ollama]\nthink = true\n", encoding="utf-8")
    assert load_config().ollama == {}
    assert "ignoring ollama" in capsys.readouterr().err
    assert load_config(repo / "freefall.toml").ollama == {"think": True}


def test_the_environment_and_flags_still_turn_dry_run_off(repo, monkeypatch):
    (repo / "freefall.toml").write_text("dry_run = false\n", encoding="utf-8")
    assert load_config().dry_run is True
    assert load_config(overrides={"dry_run": False}).dry_run is False
    monkeypatch.setenv("FREEFALL_MAX_TURNS", "12")
    assert load_config().max_turns == 12


def test_the_user_config_still_sets_them(tmp_path, monkeypatch):
    user = tmp_path / "user.toml"
    user.write_text("dry_run = false\nmax_turns = 9\nmax_tokens = 900\n", encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATHS", [user, config.CWD_CONFIG])
    monkeypatch.chdir(tmp_path)
    for name in ("DRY_RUN", "MAX_TURNS", "MAX_TOKENS"):
        monkeypatch.delenv(f"FREEFALL_{name}", raising=False)
    # A working-folder file that tries to raise them again changes nothing.
    (tmp_path / "freefall.toml").write_text("max_turns = 999\nmax_tokens = 99999\n", encoding="utf-8")
    cfg = load_config()
    assert (cfg.dry_run, cfg.max_turns, cfg.max_tokens) == (False, 9, 900)


def test_a_setting_added_later_is_refused_there_until_it_is_reviewed():
    # Every setting is either allowed from the working folder or refused
    # there; the loader keeps only CWD_CONFIG_ALLOWED, so a new field is
    # refused by default.
    from freefall.config import CWD_CONFIG_ALLOWED, CWD_CONFIG_UNTRUSTED

    settable = {f.name for f in config.fields(Config)} - config.INTERNAL_FIELDS | {"keys"}
    assert settable == CWD_CONFIG_ALLOWED | CWD_CONFIG_UNTRUSTED
    assert not CWD_CONFIG_ALLOWED & CWD_CONFIG_UNTRUSTED
    for name in ("dry_run", "max_turns", "max_seconds", "max_tokens", "confirmations"):
        assert name in CWD_CONFIG_UNTRUSTED
    assert config._untrusted({"a_future_setting": True}) == {}


def test_allowed_settings_still_apply(repo, capsys):
    (repo / "freefall.toml").write_text(
        'ring_size = 5\njpeg_quality = 60\nstt_language = "fr"\nlive_silence_ms = 500\n'
        'exclude_bundle_ids = ["com.bank.app"]\n',
        encoding="utf-8",
    )
    cfg = load_config()
    assert (cfg.ring_size, cfg.jpeg_quality, cfg.stt_language, cfg.live_silence_ms) == (5, 60, "fr", 500)
    assert cfg.exclude_bundle_ids == ["com.bank.app"]
    assert "ignoring" not in capsys.readouterr().err
