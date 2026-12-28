"""doctor never prints a speech URL secret, and a stalled ping fails in seconds."""

import asyncio
import time

from freefall import cli, providers
from freefall.config import Config

SECRET = "s3cr3t-speech-token-value"


def test_remote_voice_line_redacts_the_token_in_the_speech_url(monkeypatch):
    monkeypatch.setenv("FREEFALL_OPENAI_BASE_URL", f"https://speech.example/v1?token={SECRET}")
    line, _ = cli.voice_check(Config(stt="openai:gpt-4o-mini-transcribe"))
    # safe_url: scheme, host and path only.
    assert "sent to https://speech.example/v1," in line
    assert SECRET not in line and "token" not in line


def test_credentials_in_the_speech_url_are_a_voice_problem_not_a_crash(monkeypatch):
    monkeypatch.setenv("FREEFALL_OPENAI_BASE_URL", f"https://user:{SECRET}@speech.example/v1")
    line, fix = cli.voice_check(Config(stt="openai:gpt-4o-mini-transcribe"))
    assert "MISCONFIGURED" in line and "credentials" in line
    assert "FREEFALL_OPENAI_BASE_URL" in fix
    assert SECRET not in line + fix and "user:" not in line + fix


def test_doctor_with_credentials_in_the_speech_url_reports_and_finishes(monkeypatch, capsys):
    monkeypatch.setenv("FREEFALL_OPENAI_BASE_URL", f"https://user:{SECRET}@speech.example/v1")
    _quiet_doctor(monkeypatch)
    cli.main(["doctor"])
    out = capsys.readouterr()
    assert "Voice (speech-to-text): openai:gpt-4o-mini-transcribe, MISCONFIGURED" in out.out
    assert "FREEFALL_OPENAI_BASE_URL" in out.out  # the fix reaches the summary
    assert SECRET not in out.out + out.err


def test_local_voice_line_and_fix_redact_the_token(monkeypatch):
    monkeypatch.setenv("FREEFALL_WHISPER_LOCAL_BASE_URL", f"http://127.0.0.1:8178/v1?token={SECRET}")
    seen = []

    async def down(url):
        seen.append(url)
        return f"not running ({url})"

    line, fix = cli.voice_check(Config(stt="whisper-local"), probe=down)
    assert seen == [f"http://127.0.0.1:8178/v1?token={SECRET}"]  # the probe still gets the real URL
    # A probe that echoes the URL as given is scrubbed too; the fix names it with safe_url.
    assert "not running" in line and "?token=[redacted]" in line and "http://127.0.0.1:8178/v1." in fix
    assert SECRET not in line and SECRET not in fix


class _Stalled:
    def __init__(self):
        self.closed = False

    async def stream(self, messages, max_tokens):
        try:
            await asyncio.sleep(30)
            yield "ok"
        finally:
            self.closed = True


def test_a_stalled_ping_fails_after_the_short_timeout(monkeypatch):
    stalled = _Stalled()
    monkeypatch.setattr(providers, "get_provider", lambda spec, cfg: stalled)
    monkeypatch.setattr(cli, "PING_TIMEOUT_S", 0.05, raising=False)
    t0 = time.perf_counter()
    ok, message = asyncio.run(cli._ping("gemini:slow", Config()))
    assert time.perf_counter() - t0 < 5
    assert not ok and message == "FAIL no answer within 0.05 s"
    assert stalled.closed


class _HangsOnClose:
    """A stream that stalls, then hangs in its own cleanup."""

    def stream(self, messages, max_tokens):
        return self

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.sleep(30)
        return "ok"

    async def aclose(self):
        await asyncio.sleep(30)


def test_a_stream_whose_cleanup_hangs_still_ends_the_ping(monkeypatch):
    monkeypatch.setattr(providers, "get_provider", lambda spec, cfg: _HangsOnClose())
    monkeypatch.setattr(cli, "PING_TIMEOUT_S", 0.05, raising=False)
    t0 = time.perf_counter()
    ok, message = asyncio.run(cli._ping("gemini:stuck", Config()))
    assert time.perf_counter() - t0 < 5
    assert not ok and message == "FAIL no answer within 0.05 s"


def test_the_ping_timeout_is_short():
    assert 1 <= cli.PING_TIMEOUT_S <= 10


class _Slow:
    async def stream(self, messages, max_tokens):
        # Each piece arrives inside the per-piece limit, even if the whole reply takes longer.
        # Wide margins (0.2 s against 0.5 s): Windows timers tick at about 15.6 ms.
        for word in ("o", "k", "\n"):
            await asyncio.sleep(0.2)
            yield word


def test_a_slow_but_steady_reply_still_passes(monkeypatch):
    monkeypatch.setattr(providers, "get_provider", lambda spec, cfg: _Slow())
    monkeypatch.setattr(cli, "PING_TIMEOUT_S", 0.5, raising=False)
    t0 = time.perf_counter()
    ok, message = asyncio.run(cli._ping("gemini:steady", Config()))
    assert ok and "reply 'ok'" in message
    assert time.perf_counter() - t0 > 0.5  # the whole reply took longer than the per-piece limit


def _quiet_doctor(monkeypatch):
    from unittest.mock import AsyncMock

    from freefall.capture import displays

    cfg = Config(provider="fake:demo", decider="local", stt="openai:gpt-4o-mini-transcribe")
    monkeypatch.setattr(cli, "_config_from_args", lambda args: cfg)
    monkeypatch.setattr(cli, "_perm_checks", lambda: [])
    monkeypatch.setattr(cli, "_local_servers", AsyncMock(return_value=[]))
    monkeypatch.setattr(cli, "_port_open", lambda *args: True)
    monkeypatch.setattr(cli, "app_selection", lambda: (None, None))
    monkeypatch.setattr(cli, "chatgpt_plan_check", lambda cfg: ("not used", None))
    monkeypatch.setattr(cli, "agent_accounts_check", lambda: [])
    monkeypatch.setattr(displays, "list_displays", lambda: [])
    monkeypatch.setattr(displays, "cursor_position", lambda: (0, 0))


def test_doctor_output_never_holds_the_speech_token(monkeypatch, capsys):
    monkeypatch.setenv("FREEFALL_OPENAI_BASE_URL", f"https://speech.example/v1?token={SECRET}")
    _quiet_doctor(monkeypatch)
    cli.main(["doctor"])
    out = capsys.readouterr()
    assert "Voice (speech-to-text):" in out.out
    assert SECRET not in out.out and SECRET not in out.err
