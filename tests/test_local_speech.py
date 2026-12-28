"""On-device speech-to-text: catalog and install, offline."""

import ast
import asyncio
import dataclasses
import hashlib
import os
import re
import subprocess
import tomllib
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from freefall.audio import local_speech
from freefall.audio.stt import make_stt
from freefall.cli import main
from freefall.config import Config

SPEC = "whisper:small"


@pytest.fixture
def files(monkeypatch, tmp_path):
    data = {"a.onnx": b"a" * 5000, "vocab.txt": b"b" * 10}
    remote = {"a.onnx": "onnx/a.onnx", "vocab.txt": "vocab.txt"}
    files = {n: (remote[n], len(d), hashlib.sha256(d).hexdigest()) for n, d in data.items()}
    monkeypatch.setitem(
        local_speech.MODELS, SPEC, local_speech.LocalModel("tiny", "org/tiny", "abc123", files, "whisper", "int8")
    )
    monkeypatch.setattr(local_speech, "other_copies", lambda: [])
    monkeypatch.setenv("FREEFALL_MODELS_DIR", str(tmp_path / "models"))
    return data


def web(data, seen=None):
    def handler(request):
        name = request.url.path.rsplit("/", 1)[-1]
        if seen is not None:
            seen.append(str(request.url))
        return httpx.Response(200, content=data[name]) if name in data else httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_install_downloads_a_pinned_revision_and_reports_progress(files):
    seen, steps = [], []
    assert not local_speech.installed(SPEC)
    folder = local_speech.install(SPEC, steps.append, http=web(files, seen))
    assert local_speech.installed(SPEC) and (folder / "a.onnx").read_bytes() == files["a.onnx"]
    assert all(u.startswith("https://huggingface.co/org/tiny/resolve/abc123/") for u in seen)
    assert steps == sorted(steps) and steps[-1] == 1.0
    local_speech.remove(SPEC)
    assert not local_speech.installed(SPEC)


def test_overlapping_speech_installs_keep_each_download_intact(files):
    second_folder = None

    def progress(_):
        nonlocal second_folder
        if second_folder is None:
            # Pause the first write while the other installer completes.
            with web(files) as other_client:
                second_folder = local_speech.install(SPEC, http=other_client)

    with web(files) as client:
        folder = local_speech.install(SPEC, progress, http=client)

    assert folder == second_folder
    assert all((folder / name).read_bytes() == data for name, data in files.items())
    assert not list(folder.glob("*.part"))


def test_a_wrong_or_failed_download_never_looks_installed(files):
    with pytest.raises(local_speech.LocalSpeechError, match="not the expected"):
        local_speech.install(SPEC, http=web({**files, "a.onnx": b"x" * 5000}))
    with pytest.raises(local_speech.LocalSpeechError, match="no longer"):
        local_speech.install(SPEC, http=web({"a.onnx": files["a.onnx"]}))
    down = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(503)))
    with pytest.raises(local_speech.LocalSpeechError, match="Download failed.*Check your connection"):
        local_speech.install(SPEC, http=down)
    assert not local_speech.installed(SPEC) and not list(local_speech.model_dir(SPEC).glob("*.part"))


def by_revision(served, seen):
    """Hugging Face by revision: served maps a revision to its files."""

    def handler(request):
        rev, name = request.url.path.split("/resolve/", 1)[1].split("/", 1)
        seen.append(rev)
        data = served.get(rev, {})
        key = name.rsplit("/", 1)[-1]
        return httpx.Response(200, content=data[key]) if key in data else httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def with_older(monkeypatch, *older):
    model = local_speech.MODELS[SPEC]
    monkeypatch.setitem(local_speech.MODELS, SPEC, dataclasses.replace(model, older=older))


def test_a_revision_gone_upstream_falls_back_to_an_older_one_with_the_same_files(files, monkeypatch):
    # Upstream rewrote its history: the pinned revision answers 404, and an
    # older revision still serves the very same bytes (the hashes decide).
    with_older(monkeypatch, "old1", "old2")
    seen = []
    served = {"old1": {"vocab.txt": files["vocab.txt"], "a.onnx": b"x" * 5000}, "old2": files}
    local_speech.install(SPEC, http=by_revision(served, seen))
    assert local_speech.installed(SPEC)
    assert (local_speech.model_dir(SPEC) / "a.onnx").read_bytes() == files["a.onnx"]
    assert seen == ["abc123", "old1", "old2", "abc123", "old1"]


def test_files_gone_upstream_say_so_instead_of_blaming_the_connection(files, monkeypatch):
    with_older(monkeypatch, "old1")
    with pytest.raises(local_speech.LocalSpeechError) as err:
        local_speech.install(SPEC, http=by_revision({}, []))
    message = str(err.value)
    assert "no longer" in message and "another speech model" in message
    assert "connection" not in message
    assert not local_speech.installed(SPEC) and not list(local_speech.model_dir(SPEC).glob("*.part"))


def test_no_model_is_pinned_to_a_revision_upstream_removed():
    # 0.3.0's Parakeet and Canary pins answer 404 since upstream rewrote both
    # repos (public issues: Parakeet v3 and Canary downloads fail).
    gone = {"36f28a2de19134f6ff12d6fe9da639041b92ae7f", "a9b578f6113a23995e1e75224ead44db1582e74b"}
    for m in local_speech.MODELS.values():
        assert not gone & {m.revision, *m.older}


def test_install_reuses_a_verified_copy(files, tmp_path):
    other = tmp_path / "other"
    (other / "tiny/onnx").mkdir(parents=True)
    (other / "tiny/onnx/a.onnx").write_bytes(files["a.onnx"])
    (other / "tiny/vocab.txt").write_bytes(b"z" * 10)  # right size, wrong content
    seen = []
    local_speech.install(SPEC, copies=[other], http=web(files, seen))
    assert local_speech.installed(SPEC) and [u.rsplit("/", 1)[-1] for u in seen] == ["vocab.txt"]


def no_client(*_, **__):
    raise AssertionError("an HTTP client was built for a local install")


def test_a_local_install_builds_no_client_even_when_the_ca_file_is_missing(files, tmp_path, monkeypatch):
    # Public report: SSL_CERT_FILE named a missing file and an install from
    # local copies alone raised FileNotFoundError before reading any copy.
    other = tmp_path / "other"
    (other / "tiny/onnx").mkdir(parents=True)
    (other / "tiny/onnx/a.onnx").write_bytes(files["a.onnx"])
    (other / "tiny/vocab.txt").write_bytes(files["vocab.txt"])
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))
    monkeypatch.setattr(httpx.Client, "__init__", no_client)
    monkeypatch.setattr(httpx.Client, "send", no_client)
    local_speech.install(SPEC, copies=[other])
    assert local_speech.installed(SPEC)
    # Installed files count as local copies too: a second install reads nothing.
    local_speech.install(SPEC, copies=[])
    assert local_speech.installed(SPEC)


@pytest.mark.parametrize("var", ["SSL_CERT_FILE", "SSL_CERT_DIR"])
def test_a_download_with_a_missing_ca_path_names_the_variable_and_the_path(files, tmp_path, monkeypatch, var):
    missing = tmp_path / "missing.pem"
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setenv(var, str(missing))
    monkeypatch.setattr(httpx.Client, "send", no_client)
    with pytest.raises(local_speech.LocalSpeechError) as err:
        local_speech.install(SPEC, copies=[])
    message = str(err.value)
    assert var in message and str(missing) in message and "\n" not in message
    assert not local_speech.installed(SPEC) and not list(local_speech.model_dir(SPEC).glob("*.part"))


def test_a_ca_file_that_is_not_certificates_gives_a_plain_message(files, tmp_path, monkeypatch):
    bad = tmp_path / "bad.pem"
    bad.write_text("not a certificate")
    monkeypatch.setenv("SSL_CERT_FILE", str(bad))
    monkeypatch.setattr(httpx.Client, "send", no_client)
    with pytest.raises(local_speech.LocalSpeechError, match="CA certificates.*SSL_CERT_FILE"):
        local_speech.install(SPEC, copies=[])


def test_a_one_shot_list_of_copies_serves_every_file(files, monkeypatch, tmp_path):
    other = tmp_path / "other"
    (other / "tiny/onnx").mkdir(parents=True)
    (other / "tiny/onnx/a.onnx").write_bytes(files["a.onnx"])
    (other / "tiny/vocab.txt").write_bytes(files["vocab.txt"])
    monkeypatch.setattr(httpx, "Client", no_client)
    folder = local_speech.install(SPEC, copies=iter([other]))
    assert all((folder / name).read_bytes() == data for name, data in files.items())


@pytest.mark.parametrize("error", [FileNotFoundError("private path"), ValueError("private proxy")])
def test_download_setup_error_reaches_the_speech_model_command(files, monkeypatch, capsys, error):
    def broken_client(**kwargs):
        raise error

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setattr(local_speech, "python_supported", lambda: True)
    monkeypatch.setattr(local_speech, "runtime_available", lambda: True)
    monkeypatch.setattr(httpx, "Client", broken_client)
    monkeypatch.setattr("signal.signal", lambda *_: None)
    assert main(["speech-model", "install", SPEC]) == 1
    out = capsys.readouterr().out
    assert out.startswith("error ") and "download" in out.lower()
    assert "private" not in out and "ready" not in out
    assert not local_speech.installed(SPEC)


def test_download_client_is_shared_and_only_closed_by_its_owner(files, monkeypatch):
    seen = []
    client = web(files, seen)
    create = Mock(return_value=client)
    with web(files) as supplied:
        monkeypatch.setattr(httpx, "Client", create)
        local_speech.install(SPEC)
        assert len(seen) == len(files) and client.is_closed
        local_speech.remove(SPEC)
        local_speech.install(SPEC, http=supplied)
        assert not supplied.is_closed
    create.assert_called_once()


def test_install_closes_its_download_client_on_failure(files, monkeypatch):
    client = web({})
    monkeypatch.setattr(httpx, "Client", Mock(return_value=client))
    with pytest.raises(local_speech.LocalSpeechError):
        local_speech.install(SPEC)
    assert client.is_closed
    assert not local_speech.installed(SPEC)


def test_speech_model_command(files, monkeypatch, capsys):
    monkeypatch.setattr(local_speech, "python_supported", lambda: True)
    monkeypatch.setattr(local_speech, "runtime_available", lambda: True)
    assert main(["speech-model", "status"]) == 0
    out = capsys.readouterr().out
    assert f"{SPEC} missing\n" in out and "needs-runtime" not in out
    monkeypatch.setattr(local_speech, "installed", lambda spec: True)
    monkeypatch.setattr(local_speech, "runtime_available", lambda: False)
    assert main(["speech-model", "status"]) == 0
    out = capsys.readouterr().out  # a model without the extra cannot run, so it is offered again
    assert out.startswith("needs-runtime\n") and f"{SPEC} missing\n" in out
    monkeypatch.setattr(local_speech, "python_supported", lambda: False)
    assert main(["speech-model", "status"]) == 0 and capsys.readouterr().out == "unavailable\n"
    assert (
        main(["speech-model", "install", SPEC]) == 1
        and "error On-device speech needs Python 3.12" in capsys.readouterr().out
    )


@pytest.fixture
def no_extra(monkeypatch):
    """A brain without the local-stt extra. Any attempt to install Python
    packages at runtime fails the test: the extra ships with the brain."""
    monkeypatch.setattr(local_speech, "python_supported", lambda: True)
    monkeypatch.setattr(local_speech, "runtime_available", lambda: False)
    for module, name in (
        (subprocess, "run"),
        (subprocess, "Popen"),
        (subprocess, "call"),
        (subprocess, "check_call"),
        (subprocess, "check_output"),
        (os, "system"),
        (asyncio, "create_subprocess_exec"),
        (asyncio, "create_subprocess_shell"),
    ):
        monkeypatch.setattr(module, name, lambda *a, _n=name, **k: pytest.fail(f"{_n} ran {a[:1]!r} at runtime"))


def test_without_the_extra_install_says_so_and_installs_nothing(files, no_extra, monkeypatch, capsys):
    monkeypatch.setattr(local_speech, "install", lambda *a: pytest.fail("downloaded a model that cannot run"))
    assert main(["speech-model", "install", SPEC]) == 1
    out = capsys.readouterr().out
    assert out.startswith("error On-device speech is not part of this brain") and "make app" in out


def test_nothing_installs_python_packages_at_runtime():
    for name in ("install_runtime", "runtime_pins", "_installer"):
        assert not hasattr(local_speech, name), name


# An installer in an argv list ("pip", "-m", "ensurepip", "uv") or a shell
# command line that starts with one. Hints such as "... needs pip install ..."
# in an error message are words in a sentence and do not match.
INSTALLER_ARG = {"pip", "pip3", "uv", "ensurepip", "get-pip.py"}
INSTALLER_SHELL = re.compile(r"^\s*(\S*/)?(pip3?|uv|python3?\s+-m\s+(pip|ensurepip))(\s|$)")


def installer_uses(source: str) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import | ast.ImportFrom):
            names = [a.name for a in node.names] + [getattr(node, "module", None) or ""]
            found += [f"import {n}" for n in names if n.split(".")[0] in {"pip", "ensurepip"}]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in INSTALLER_ARG or INSTALLER_SHELL.match(node.value):
                found.append(repr(node.value))
    return found


def test_the_guard_catches_an_installer_in_code_and_skips_hints():
    assert installer_uses('subprocess.run([sys.executable, "-m", "pip", "install", "x"])') == ["'pip'"]
    assert installer_uses('os.system("uv pip install x")') == ["'uv pip install x'"]
    assert installer_uses("import ensurepip") == ["import ensurepip"]
    assert installer_uses('raise RuntimeError("needs the extra: pip install x")') == []


def test_no_brain_code_runs_an_installer():
    # The brain ships its extras; no code path may install packages at
    # runtime, whatever it would call (subprocess, os.system, asyncio).
    src = Path(__file__).parents[1] / "src"
    hits = [
        f"{p.relative_to(src)}: {u}"
        for p in sorted(src.rglob("*.py"))
        for u in installer_uses(p.read_text(encoding="utf-8"))
    ]
    assert hits == []


def test_a_missing_extra_is_explained(files, no_extra, capsys):
    with pytest.raises(local_speech.LocalSpeechError, match="not part of this brain .the local-stt extra."):
        local_speech._run(SPEC, b"")
    assert main(["run", "--voice-file", "x.wav", "--stt", SPEC, "--provider", "fake:demo"]) == 2


def test_the_extra_stays_out_of_the_default_install():
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    extra = {p.split("==")[0] for p in project["optional-dependencies"]["local-stt"]}
    assert {"onnx-asr", "onnxruntime", "numpy"} <= extra
    assert not extra & {p.split("==")[0] for p in project["dependencies"]}


def test_local_speech_needs_no_key():
    from freefall.cli import serve_notes

    cfg = Config(provider="fake:demo", decider="local", stt="parakeet:v3")
    assert serve_notes(cfg) == [] and cfg.stt == "parakeet:v3"


def test_the_catalog_is_pinned_and_each_spec_makes_a_recognizer():
    for spec, m in local_speech.MODELS.items():
        assert all(len(r) == 40 for r in (m.revision, *m.older))
        assert all(len(sha) == 64 and size > 0 for _, size, sha in m.files.values())
        assert make_stt(spec, Config()).name == spec
    assert len({m.folder for m in local_speech.MODELS.values()}) == len(local_speech.MODELS)


def test_language_follows_the_user(monkeypatch):
    monkeypatch.setenv("FREEFALL_SPEECH_LANGUAGE", "fr-FR")
    assert local_speech.language(("en", "de", "es", "fr")) == "fr"


@pytest.mark.parametrize(
    ("override", "lang", "expected"), [("it_IT.UTF-8", "en_US.UTF-8", "it"), ("", "fr.UTF-8", "fr")]
)
def test_language_follows_the_effective_linux_messages_locale(monkeypatch, override, lang, expected):
    monkeypatch.setattr(local_speech.sys, "platform", "linux")
    monkeypatch.delenv("FREEFALL_SPEECH_LANGUAGE", raising=False)
    monkeypatch.delenv("LC_MESSAGES", raising=False)
    monkeypatch.setenv("LC_ALL", override)
    monkeypatch.setenv("LANG", lang)

    assert local_speech.language(("en", "fr", "it")) == expected
