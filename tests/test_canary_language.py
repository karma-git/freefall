"""Use the configured language for each utterance, including on a warm model."""

import asyncio
import json
import sys
from unittest.mock import MagicMock

import pytest

from freefall.audio import local_speech
from freefall.audio.stt import make_stt
from freefall.config import Config

CANARY = "canary:180m-flash"
PCM = bytes(6400)


@pytest.fixture
def runtime(monkeypatch):
    # A long enough wave for the recognizer, without the optional ONNX dependencies.
    numpy = MagicMock()
    wave = numpy.frombuffer.return_value.astype.return_value.__truediv__.return_value
    wave.__len__.return_value = len(PCM) // 2
    asr = MagicMock()
    asr.load_model.return_value.recognize.return_value = "test"
    monkeypatch.setitem(sys.modules, "numpy", numpy)
    monkeypatch.setitem(sys.modules, "onnx_asr", asr)
    monkeypatch.setitem(sys.modules, "onnxruntime", MagicMock())
    monkeypatch.setattr(local_speech, "_model", None)
    monkeypatch.setattr(local_speech, "problem", lambda _: None)
    monkeypatch.setenv("FREEFALL_SPEECH_LANGUAGE", "en")
    return asr


def recognize(spec, code):
    stt = make_stt(spec, Config(stt_language=code))
    return asyncio.run(stt.transcribe(PCM, local_speech.RATE))


@pytest.mark.parametrize(
    "code,expected", [("fr-FR", "fr"), ("ES", "es"), ("de_DE", "de"), ("auto", "en"), ("ja", "en")]
)
def test_canary_uses_supported_language_or_system_default(runtime, code, expected):
    assert recognize(CANARY, code) == "test"
    assert runtime.load_model.return_value.recognize.call_args.kwargs["language"] == expected


def test_preloaded_model_does_not_keep_another_requests_language(runtime):
    local_speech._run(CANARY, None)
    for code in ("fr", "es", "", "fr"):
        recognize(CANARY, code)
    assert runtime.load_model.call_count == 1
    calls = runtime.load_model.return_value.recognize.call_args_list
    assert [call.kwargs["language"] for call in calls] == ["fr", "es", "en", "fr"]


def test_parakeet_keeps_its_own_language_detection(runtime):
    recognize("parakeet:v3", "fr")
    assert "language" not in runtime.load_model.return_value.recognize.call_args.kwargs


# Settings > Voice > Language (BrainLaunch.Voice.languages); "" is Detect automatically.
SETTINGS = ["", "en", "es", "fr", "de", "pt", "ar", "hi", "zh", "ja", "ko", "ru"]


def whisper_tokens(tmp_path, monkeypatch, *extra):
    # The shape of added_tokens.json in the pinned exports: one token per
    # language, then task, timestamp and other special tokens.
    names = [c for c in SETTINGS if c] + ["mr", "haw", *extra]
    tokens = {f"<|{c}|>": 50259 + i for i, c in enumerate(names)}
    tokens |= {"<|startoftranscript|>": 50258, "<|transcribe|>": 50360, "<|notimestamps|>": 50364, "<|0.00|>": 50365}
    (tmp_path / "added_tokens.json").write_text(json.dumps(tokens), encoding="utf-8")
    monkeypatch.setattr(local_speech, "model_dir", lambda _: tmp_path)


@pytest.mark.parametrize("spec", ["whisper:small", "whisper:turbo"])
@pytest.mark.parametrize("code", [*SETTINGS, "auto", "pt-BR"])
def test_whisper_gets_each_settings_language_and_auto_detects(runtime, tmp_path, monkeypatch, spec, code):
    whisper_tokens(tmp_path, monkeypatch)
    assert recognize(spec, code) == "test"
    sent = runtime.load_model.return_value.recognize.call_args.kwargs.get("language")
    assert sent == ({"": None, "auto": None, "pt-BR": "pt"}.get(code, code))


@pytest.mark.parametrize("spec,cantonese", [("whisper:small", None), ("whisper:turbo", "yue")])
def test_whisper_uses_its_own_language_tokens_per_utterance(runtime, monkeypatch, tmp_path, spec, cantonese):
    whisper_tokens(tmp_path, monkeypatch, *([cantonese] if cantonese else []))
    local_speech._run(spec, None)
    for code in ("fr-FR", "auto", "mr-IN", "zz", "haw", "yue-HK", ""):
        recognize(spec, code)
    assert runtime.load_model.call_count == 1
    calls = runtime.load_model.return_value.recognize.call_args_list
    # A code the model has no token for ("zz", "yue" on Small) detects, as auto does.
    assert [call.kwargs.get("language") for call in calls] == ["fr", None, "mr", None, "haw", cantonese, None]
