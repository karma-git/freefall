"""The Rust brain's config parity fixture still says what this Python config does.

clients/brain/gate/tests/fixtures/config_cases.json holds Python's result for
each risk_threshold value as TOML gives it: the float it loads as, or the
words it is refused with (public #3415). The Rust brain
(clients/brain/gate/tests/config_parity.rs) must give the same. This test runs
each case through Python again and through load_config, so a change to the
rule fails here until the fixture is regenerated (dev repo: `make
parity-fixtures`) and the Rust side follows.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

import pytest

from freefall import config
from freefall.config import ConfigError, load_config

FIXTURE = Path(__file__).resolve().parents[1] / "clients/brain/gate/tests/fixtures/config_cases.json"
FROM_OVERRIDE = " (set by an override)"


@lru_cache(maxsize=1)
def cases() -> list[dict]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"]


def value(case: dict):
    (kind, raw), *_ = case["in"].items()
    return float(raw) if kind == "float" else raw


def python(v) -> dict:
    try:
        x = config._checked("risk_threshold", 0.6, v)
    except ValueError as exc:
        return {"err": str(exc)}
    why = config.risk_threshold_error(x)
    return {"err": why} if why else {"ok": repr(x)}


def test_every_case_is_what_python_does():
    bad = [case["in"] for case in cases() if {"in": case["in"], **python(value(case))} != case]
    assert not bad, f"{len(bad)} cases changed; regenerate the fixture: {bad[:5]}"
    assert len(cases()) > 3000


def test_the_fixture_holds_the_values_of_the_report():
    got = {json.dumps(case["in"]): case for case in cases()}

    def of(kind, raw):
        return got[json.dumps({kind: raw})]

    for raw in ("0.0", "0.6", "1.0"):
        assert of("float", raw) == {"in": {"float": raw}, "ok": raw}
    for raw in ("60.0", "-1.0", "1.5", "nan", "inf"):
        assert "err" in of("float", raw)
    assert "use 0.6 for 60.0%" in of("float", "60.0")["err"]
    assert of("int", 60)["err"] == of("float", "60.0")["err"]
    assert of("int", 0) == {"in": {"int": 0}, "ok": "0.0"}
    assert of("str", "0.6")["err"] == "config 'risk_threshold' must be a number, got '0.6'"
    assert of("bool", True)["err"] == "config 'risk_threshold' must be a number, got True"


@pytest.mark.parametrize("kind", ["float", "int", "bool", "str"])
def test_load_config_gives_the_fixture_words(tmp_path, monkeypatch, kind):
    """The fixture is what load_config does, not only what its helpers do:
    as an override (and the range rule from a file) the same words come out."""
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "none.toml"])
    monkeypatch.delenv("FREEFALL_RISK_THRESHOLD", raising=False)
    some = [case for case in cases() if kind in case["in"]][:200]
    for case in some:
        v = value(case)
        if "ok" in case:
            assert repr(load_config(overrides={"risk_threshold": v}).risk_threshold) == case["ok"]
            continue
        with pytest.raises(ValueError) as exc:
            load_config(overrides={"risk_threshold": v})
        want = case["err"] + (FROM_OVERRIDE if case["err"].startswith("risk_threshold") else "")
        assert str(exc.value) == want
        if kind == "float" and case["err"].startswith("risk_threshold"):
            path = tmp_path / "freefall.toml"
            path.write_text(f"risk_threshold = {case['in']['float']}\n")
            with pytest.raises(ConfigError) as exc:
                load_config(path)
            assert str(exc.value) == case["err"] + f" (set by the config file {path})"
