"""Public #3426: each provider in [key_envs] needs a list of environment
variable names. load_config accepted false, a single string (walked one letter
at a time, so "XYZ" read the variable X) and lists with numbers in them, which
broke at the first key lookup. Now a bad value refuses to load with a
ConfigError that names the provider, the value and the file it came from."""

import pytest

from freefall.config import DEFAULT_KEY_ENVS, ConfigError, load_config
from freefall.redact import redact


@pytest.fixture(autouse=True)
def _no_keys(monkeypatch):
    for envs in DEFAULT_KEY_ENVS.values():
        for env in envs:
            monkeypatch.delenv(env, raising=False)


def _write(tmp_path, text):
    path = tmp_path / "freefall.toml"
    path.write_text(text + "\n", encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "setting,why",
    [
        (
            "[key_envs]\nopenai = false",
            "key_envs.openai must be a list of environment variable names, not False",
        ),
        (
            '[key_envs]\nopenai = "XYZ"',
            "key_envs.openai must be a list of environment variable names, not 'XYZ'",
        ),
        (
            "[key_envs]\nopenai = [42]",
            "key_envs.openai must be a list of environment variable names, not [42]",
        ),
        (
            '[key_envs]\nopenai = ["XYZ", 42]',
            "key_envs.openai must be a list of environment variable names, not ['XYZ', 42]",
        ),
        (
            '[key_envs]\nanthropic = [""]',
            "key_envs.anthropic must be a list of environment variable names, not ['']",
        ),
        (
            '[key-envs]\ngemini = "GEMINI_API_KEY"',
            "key_envs.gemini must be a list of environment variable names, not 'GEMINI_API_KEY'",
        ),
        (
            'key_envs = "X"',
            "key_envs must be a table of provider = [variable names], not 'X'",
        ),
    ],
)
def test_bad_key_envs_refuse_to_load(tmp_path, setting, why):
    path = _write(tmp_path, setting)
    with pytest.raises(ConfigError) as caught:
        load_config(path)
    assert str(caught.value) == f"{why} (set by the config file {path})"


def test_issue_reproduction(tmp_path):
    with pytest.raises(ConfigError, match=r"key_envs\.openai .* not False"):
        load_config(_write(tmp_path, "[key_envs]\nopenai = false"))


def test_a_key_pasted_in_place_of_a_name_is_not_printed(tmp_path):
    key = "sk-proj-" + "abcdefghijklmnopqrstuvwxyz0123456789"
    with pytest.raises(ConfigError) as caught:
        load_config(_write(tmp_path, f'[key_envs]\nopenai = "{key}"'))
    assert key not in str(caught.value)
    assert "key_envs.openai" in str(caught.value) and "[redacted]" in str(caught.value)


KEY_WITHOUT_PREFIX = "q7Rw2Lx9" * 4  # letters and digits only: no sk- or AIza for redact to know


@pytest.mark.parametrize("value", ['"{key}"', '["OPENAI_API_KEY", "{key}", 42]'])
def test_a_key_without_a_known_prefix_is_not_printed(tmp_path, value):
    key = KEY_WITHOUT_PREFIX
    with pytest.raises(ConfigError) as caught:
        load_config(_write(tmp_path, "[key_envs]\nmistral = " + value.replace("{key}", key)))
    message = str(caught.value)
    assert key not in message and key[:12] not in message
    assert message.startswith("key_envs.mistral must be a list of environment variable names, not ")
    assert "[redacted]" in message


def test_names_and_numbers_still_show(tmp_path):
    # A name of 16 characters or more with a digit is key-shaped and hidden
    # too (OPENAI_API_KEY_2): an error that hides a name is fine, one that
    # prints a key is not.
    with pytest.raises(ConfigError) as caught:
        load_config(_write(tmp_path, '[key_envs]\nopenai = ["OPENAI_API_KEY", "MY_OPENAI_VAR", 42, ""]'))
    assert "not ['OPENAI_API_KEY', 'MY_OPENAI_VAR', 42, '']" in str(caught.value)


def test_a_long_value_is_cut(tmp_path):
    path = _write(tmp_path, "[key_envs]\nopenai = [" + ", ".join(["1"] * 200) + "]")
    with pytest.raises(ConfigError) as caught:
        load_config(path)
    shown = repr([1] * 200)[:77] + "..."
    assert str(caught.value).endswith(f"not {shown} (set by the config file {path})")


def test_empty_list_loads_and_reads_no_key(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-openai-value")
    cfg = load_config(_write(tmp_path, "[key_envs]\nopenai = []"))
    assert cfg.key_envs == {"openai": []}
    assert cfg.api_key("openai") is None and cfg.api_key_source("openai") is None


def test_valid_list_still_loads(tmp_path, monkeypatch):
    monkeypatch.delenv("XYZ", raising=False)
    monkeypatch.setenv("X", "dummy-short")
    monkeypatch.setenv("FREEFALL_TEST_KEY_B", "dummy-second")
    cfg = load_config(_write(tmp_path, '[key_envs]\nopenai = ["XYZ", "FREEFALL_TEST_KEY_B"]'))
    assert cfg.key_envs == {"openai": ["XYZ", "FREEFALL_TEST_KEY_B"]}
    assert cfg.api_key_source("openai") == "FREEFALL_TEST_KEY_B"
    assert cfg.api_key("openai") == "dummy-second"


def test_the_hyphen_spelling_loads_too(tmp_path):
    cfg = load_config(_write(tmp_path, '[key-envs]\ngemini = ["FREEFALL_TEST_GEMINI"]'))
    assert cfg.key_envs == {"gemini": ["FREEFALL_TEST_GEMINI"]}


def test_listed_variables_are_scrubbed_from_errors(tmp_path, monkeypatch):
    # A name without a _KEY or _TOKEN ending is scrubbed only once remembered,
    # as a [keys] name is.
    value = "dummy-cred-" + "0123456789"
    monkeypatch.setenv("FREEFALL_TEST_OPENAI_CRED", value)
    load_config(_write(tmp_path, '[key_envs]\nopenai = ["FREEFALL_TEST_OPENAI_CRED"]'))
    assert value not in redact(f"provider said: bad key {value}")
