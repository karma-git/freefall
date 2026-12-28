"""Windows doctor checks the capture dependency without opening a capture session."""

import ctypes
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from freefall import cli
from freefall.capture import displays
from freefall.config import Config
from freefall.types import DisplayGeometry


@pytest.mark.parametrize("backend", ["missing", "no_api", "broken_api", "available"])
def test_windows_doctor_checks_mss_without_capturing(backend, monkeypatch, capsys):
    mss = Mock(side_effect=AssertionError("doctor opened a capture session"))
    modules = {
        "missing": None,
        "no_api": SimpleNamespace(),
        "broken_api": SimpleNamespace(MSS=None),
        "available": SimpleNamespace(MSS=mss),
    }
    monkeypatch.setitem(sys.modules, "mss", modules[backend])
    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace())
    shell = SimpleNamespace(IsUserAnAdmin=lambda: False)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(shell32=shell), raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    cfg = Config(provider="fake:demo", decider="local", stt="fake:demo")
    monkeypatch.setattr(cli, "_config_from_args", lambda args: cfg)
    monkeypatch.setattr(cli, "_local_servers", AsyncMock(return_value=[("ollama", "reachable (1 models)")]))
    monkeypatch.setattr(cli, "_port_open", lambda *_: False)
    monkeypatch.setattr(displays, "list_displays", lambda: [DisplayGeometry(1, 0, 0, 1280, 720)])
    monkeypatch.setattr(displays, "cursor_position", lambda: (0, 0))
    for name in ("pointer_check", "voice_check", "chatgpt_plan_check"):
        monkeypatch.setattr(cli, name, lambda cfg: ("ok", None))

    assert cli.main(["doctor"]) == 0
    output = capsys.readouterr().out
    row = next(line for line in output.splitlines() if "Screen capture" in line)
    if backend == "available":
        assert "ok" in row and "All good" in output
    else:
        assert "MISSING" in row and "mss" in row
        assert "All good" not in output
        assert "mss" in output.split("To fix")[1]
        assert "System Settings" not in output
    mss.assert_not_called()
