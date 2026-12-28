"""risk_threshold outside 0 to 1 is refused at load (public #3415, reported by xyvara).

The decider's risk score is a fraction from 0 to 1 and the gate asks at or
above the threshold. `risk_threshold = 60`, meant as 60%, loaded without a
word from the config file, FREEFALL_RISK_THRESHOLD and overrides, and
then no risk score ever asked. A value outside 0 to 1 is now refused with the
fraction to use instead; it is never rescaled. 0 (ask at every score), 0.6
(the default) and 1 still load.
"""

from __future__ import annotations

import math

import pytest

from freefall import config as config_mod
from freefall.config import Config, ConfigError, load_config, risk_threshold_error

REFUSED = [
    (60, "not 60.0; it is a fraction, so use 0.6 for 60.0%"),
    (-1, "not -1.0"),
    (1.5, "not 1.5; it is a fraction, so use 0.015 for 1.5%"),
]
LOADS = [0, 0.0, 0.6, 1, 1.0]


@pytest.fixture(autouse=True)
def _no_user_config(tmp_path, monkeypatch):
    """Only the files a test writes are read, never the real user config."""
    monkeypatch.setattr(config_mod, "CONFIG_PATHS", [tmp_path / "user.toml", tmp_path / "cwd.toml"])
    monkeypatch.delenv("FREEFALL_RISK_THRESHOLD", raising=False)


@pytest.mark.parametrize(("value", "words"), REFUSED)
def test_the_config_file_refuses_a_threshold_outside_zero_to_one(tmp_path, value, words):
    path = tmp_path / "freefall.toml"
    path.write_text(f"risk_threshold = {value}\n")
    with pytest.raises(ConfigError) as exc:
        load_config(path)
    # The key, the value found, the range and the file to fix (a user who
    # wrote 60 sees this when Freefall refuses to start after the upgrade).
    assert str(exc.value) == f"risk_threshold must be between 0 and 1, {words} (set by the config file {path})"


@pytest.mark.parametrize(("value", "words"), REFUSED)
def test_the_user_config_refuses_it_too(tmp_path, value, words):
    user = tmp_path / "user.toml"
    user.write_text(f"risk_threshold = {value}\n")
    with pytest.raises(ConfigError, match=f"must be between 0 and 1, {words}") as exc:
        load_config()
    assert str(exc.value).endswith(f"(set by the config file {user})")


@pytest.mark.parametrize(("value", "words"), REFUSED)
def test_the_environment_refuses_it(monkeypatch, value, words):
    monkeypatch.setenv("FREEFALL_RISK_THRESHOLD", str(value))
    with pytest.raises(ConfigError, match=f"must be between 0 and 1, {words}") as exc:
        load_config()
    assert str(exc.value).endswith("(set by FREEFALL_RISK_THRESHOLD)")


@pytest.mark.parametrize(("value", "words"), REFUSED)
def test_overrides_refuse_it(value, words):
    with pytest.raises(ConfigError, match=f"must be between 0 and 1, {words}") as exc:
        load_config(overrides={"risk_threshold": value})
    assert str(exc.value).endswith("(set by an override)")


def test_the_message_names_the_source_that_set_the_value_in_effect(tmp_path, monkeypatch):
    """A file says 0.6 and the environment says 60: the environment is named."""
    path = tmp_path / "freefall.toml"
    path.write_text("risk_threshold = 0.6\n")
    monkeypatch.setenv("FREEFALL_RISK_THRESHOLD", "60")
    with pytest.raises(ConfigError) as exc:
        load_config(path)
    assert str(exc.value).endswith("use 0.6 for 60.0% (set by FREEFALL_RISK_THRESHOLD)")


def test_a_valid_override_does_not_hide_a_bad_file_value_it_replaces(tmp_path):
    """The effective value is checked: a usable override wins over 60 in the
    file, and 60 as the override is refused over a usable file value."""
    path = tmp_path / "freefall.toml"
    path.write_text("risk_threshold = 60\n")
    assert load_config(path, overrides={"risk_threshold": 0.6}).risk_threshold == 0.6
    path.write_text("risk_threshold = 0.6\n")
    with pytest.raises(ConfigError, match="use 0.6 for 60.0%"):
        load_config(path, overrides={"risk_threshold": 60})


@pytest.mark.parametrize("value", LOADS)
def test_zero_the_default_and_one_still_load_everywhere(tmp_path, monkeypatch, value):
    path = tmp_path / "freefall.toml"
    path.write_text(f"risk_threshold = {value}\n")
    assert load_config(path).risk_threshold == float(value)
    assert load_config(overrides={"risk_threshold": value}).risk_threshold == float(value)
    monkeypatch.setenv("FREEFALL_RISK_THRESHOLD", str(value))
    assert load_config().risk_threshold == float(value)


def test_the_default_still_loads():
    assert load_config().risk_threshold == Config().risk_threshold == 0.6


def test_nan_is_refused_from_every_source(tmp_path, monkeypatch):
    path = tmp_path / "freefall.toml"
    path.write_text("risk_threshold = nan\n")
    with pytest.raises(ConfigError, match="risk_threshold must be between 0 and 1, not nan"):
        load_config(path)
    with pytest.raises(ConfigError, match="risk_threshold must be between 0 and 1, not nan"):
        load_config(overrides={"risk_threshold": math.nan})
    monkeypatch.setenv("FREEFALL_RISK_THRESHOLD", "nan")
    with pytest.raises(ConfigError, match="FREEFALL_RISK_THRESHOLD must be a finite number"):
        load_config()


def test_infinity_is_refused(tmp_path):
    path = tmp_path / "freefall.toml"
    path.write_text("risk_threshold = inf\n")
    with pytest.raises(ConfigError, match="risk_threshold must be between 0 and 1, not inf"):
        load_config(path)


def test_a_string_is_refused_from_every_source(tmp_path, monkeypatch):
    path = tmp_path / "freefall.toml"
    path.write_text('risk_threshold = "0.6"\n')
    with pytest.raises(ConfigError, match="config 'risk_threshold' must be a number, got '0.6'"):
        load_config(path)
    with pytest.raises(ValueError, match="config 'risk_threshold' must be a number, got '60%'"):
        load_config(overrides={"risk_threshold": "60%"})
    monkeypatch.setenv("FREEFALL_RISK_THRESHOLD", "sixty")
    with pytest.raises(ConfigError, match="FREEFALL_RISK_THRESHOLD must be a number, got 'sixty'"):
        load_config()


def test_a_boolean_is_refused(tmp_path):
    path = tmp_path / "freefall.toml"
    path.write_text("risk_threshold = true\n")
    with pytest.raises(ConfigError, match="config 'risk_threshold' must be a number, got True"):
        load_config(path)


def test_the_working_folder_config_still_cannot_set_it(tmp_path, monkeypatch, capsys):
    """./freefall.toml may not touch safety settings: 60 there is dropped
    with a warning, as any value was before, so the run keeps 0.6."""
    cwd = tmp_path / "cwd.toml"
    cwd.write_text("risk_threshold = 60\n")
    monkeypatch.setattr(config_mod, "CWD_CONFIG", cwd)
    assert load_config().risk_threshold == 0.6
    assert "ignoring risk_threshold" in capsys.readouterr().err


ABOVE_ONE = math.nextafter(1.0, 2.0)
PREFIX = "risk_threshold must be between 0 and 1, not "


@pytest.mark.parametrize(
    ("value", "why"),
    [
        (0.0, None),
        (-0.0, None),
        (0.6, None),
        (1.0, None),
        (
            ABOVE_ONE,
            PREFIX + "1.0000000000000002; it is a fraction, so use 0.010000000000000002 for 1.0000000000000002%",
        ),
        (math.nextafter(0.0, -1.0), PREFIX + "-5e-324"),
        (100.0, PREFIX + "100.0; it is a fraction, so use 1.0 for 100.0%"),
        (100.5, PREFIX + "100.5"),
        (-math.inf, PREFIX + "-inf"),
    ],
)
def test_the_rule_at_its_edges(value, why):
    assert risk_threshold_error(value) == why
