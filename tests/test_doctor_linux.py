"""`freefall doctor` on Linux reports Wayland/X11, PipeWire, and mic without Quartz errors."""

from __future__ import annotations

import ctypes
import sys

import httpx

from freefall import cli


def test_perm_checks_linux_wayland_and_x11(monkeypatch):
    monkeypatch.setattr(cli, "_mic_check", lambda: ("Microphone", "not checked", "--voice"))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setattr(ctypes, "CDLL", lambda name: object())
    rows = dict((k, v) for k, v, _ in cli._perm_checks_linux())
    assert rows["Display server"] == "wayland"
    assert rows["PipeWire"] == "ok"

    def missing_pw(name):
        raise OSError("missing")

    monkeypatch.setattr(ctypes, "CDLL", missing_pw)
    rows = dict((k, v) for k, v, _ in cli._perm_checks_linux())
    assert rows["PipeWire"] == "MISSING"

    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("DISPLAY", ":0")
    rows = dict((k, v) for k, v, _ in cli._perm_checks_linux())
    assert rows["Display server"] == "x11"
    assert "PipeWire" not in rows


def test_doctor_on_linux_skips_macos_checks(monkeypatch, capsys, tmp_path):
    # Simulating Linux on Windows does not provide POSIX uid checks.
    # This test only exercises the desktop diagnostics.
    monkeypatch.setattr("freefall.datadir.report", lambda folder: [])
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(cli, "THIS_COMPUTER", "this computer")  # computed at import time
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    monkeypatch.chdir(tmp_path)
    toml = tmp_path / "freefall.toml"
    toml.write_text('provider = "openrouter:anthropic/claude-haiku-5.5"\ndecider = "local"\n')
    real = cli._local_servers
    monkeypatch.setattr(
        cli,
        "_local_servers",
        lambda cfg: real(cfg, transport=httpx.MockTransport(lambda req: httpx.Response(503))),
    )
    monkeypatch.setattr(cli, "_perm_checks_linux", lambda: [("Display server", "wayland", "ScreenCast")])
    monkeypatch.setattr(cli, "_port_open", lambda host, port: False)
    monkeypatch.setattr(cli, "pointer_check", lambda cfg: ("off", None))
    monkeypatch.setattr(cli, "voice_check", lambda cfg: ("off", None))
    monkeypatch.setattr(cli, "chatgpt_plan_check", lambda cfg: ("not found", None))
    monkeypatch.setattr(cli, "agent_accounts_check", lambda: [])

    assert cli.main(["doctor", "--config", str(toml)]) == 0
    out = capsys.readouterr().out
    assert "Linux environment checks" in out
    assert "Quartz" not in out
    assert "x-apple.systempreferences" not in out
    assert "on this Mac" not in out
    assert "freefall-linux" in out
