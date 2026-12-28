"""The server keeps answering while on-device speech loads (public #3435).

No model and no ONNX Runtime: a stub load holds the interpreter lock for a
fixed time, as building the ONNX Runtime sessions does, and a fake decoder
answers. The transport tests use in-memory audio."""

import asyncio
import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from freefall import server
from freefall.audio import local_speech as speech
from freefall.config import Config
from ws_test_server import socket_dir

try:
    from freefall.audio import speech_worker as worker
except ImportError:  # before the fix the model loads in the server process
    worker = None

LOAD_S = 2.0
CHECK_S = 1.0  # the Mac app's connection check gives the brain one second

# The helper gets its socket through pass_fds, which Windows does not have;
# wants_worker() keeps Windows on the in-process model, so these tests that
# start a helper (or its stand-in) run on macOS and Linux only.
helper_process = pytest.mark.skipif(
    sys.platform == "win32", reason="the speech helper needs pass_fds; Windows loads the model in process"
)


def hold_the_interpreter(seconds):
    """Busy for `seconds` without letting another thread run, like a C
    extension that never releases the lock."""
    old = sys.getswitchinterval()
    sys.setswitchinterval(seconds * 10)
    try:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            pass
    finally:
        sys.setswitchinterval(old)


class SlowLoad:
    def __init__(self, spec):
        hold_the_interpreter(LOAD_S)
        self.spec = spec

    def transcribe(self, pcm, rate, language_hint=""):
        return "in process"


# The helper, run for real as its own process: the same slow load, then the
# real serve() loop with a fake decoder.
CHILD = f"""
import socket, sys, time
from freefall.audio import speech_worker
end = time.monotonic() + {LOAD_S}
while time.monotonic() < end:
    pass
class Decoder:
    def transcribe(self, pcm, rate, language):
        return language + ":" + str(len(pcm))
with socket.socket(fileno=int(sys.argv[2])) as channel:
    speech_worker.serve(channel, Decoder())
"""


# Opens the probe path every 80 ms, as the Mac app's connection check does,
# and times each answer: the brain's close with 1008 "expected /v1/session".
PROBE = """
import asyncio, json, sys, time
from websockets.asyncio.client import connect

async def check(port):
    t0 = time.perf_counter()
    async with asyncio.timeout(10):
        async with connect(f"ws://127.0.0.1:{port}/v1/freefall-probe") as ws:
            await ws.wait_closed()
    assert ws.close_code == 1008, ws.close_code
    return time.perf_counter() - t0

async def main(port, seconds):
    await check(port)
    print("ready", flush=True)
    waits, end = [], time.monotonic() + seconds
    while time.monotonic() < end:
        waits.append(await check(port))
        await asyncio.sleep(0.08)
    print(json.dumps(waits))

asyncio.run(main(int(sys.argv[1]), float(sys.argv[2])))
"""


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def fresh(monkeypatch):
    monkeypatch.setattr(speech, "_model", None)
    monkeypatch.setattr(speech, "_isolate", False, raising=False)  # main before the fix has none
    monkeypatch.setattr(speech, "problem", lambda spec: None)
    yield
    if speech._model is not None and hasattr(speech, "_unload"):
        speech._unload()


@helper_process
def test_server_answers_connection_checks_while_speech_loads(fresh, monkeypatch):
    monkeypatch.setattr(speech, "Model", SlowLoad)
    monkeypatch.setattr(speech, "wants_worker", lambda: True, raising=False)
    if worker is not None:
        monkeypatch.setattr(worker, "command", lambda spec, fd: [sys.executable, "-c", CHILD, spec, str(fd)])
    sockets = socket_dir()  # short: the control socket path has a length limit
    monkeypatch.setattr(server, "socket_path", lambda port: Path(sockets.name) / "control.sock")
    monkeypatch.setattr(server, "take_owner_token", lambda: None)  # a brain started by hand
    port = free_port()

    async def main():
        listening = asyncio.Event()
        task = asyncio.create_task(server.serve("127.0.0.1", port, Config(), on_listening=listening.set))
        await listening.wait()
        # The app's side, in its own process as the app is: the stall shows
        # there, while a client on the server's own loop would only see gaps.
        probe = await asyncio.create_subprocess_exec(
            sys.executable, "-c", PROBE, str(port), str(LOAD_S + 0.5), stdout=asyncio.subprocess.PIPE
        )
        try:
            assert (await probe.stdout.readline()).strip() == b"ready"
            speech.preload(speech.DEFAULT)  # as `serve` does for an on-device model
            out, _ = await asyncio.wait_for(probe.communicate(), 30)
            assert probe.returncode == 0
            return json.loads(out)
        finally:
            if probe.returncode is None:
                probe.kill()
                await probe.wait()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    with sockets:
        waits = asyncio.run(main())
    assert max(waits) < CHECK_S, f"slowest connection check {max(waits) * 1000:.0f} ms"
    assert len(waits) >= 10  # checked all through the load
    # The load finished in the helper and the model answers through it.
    deadline = time.monotonic() + 10
    while speech._model is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert speech._run(speech.DEFAULT, b"\0" * 64, 24000, "de") == "de:64"


@pytest.fixture
def launched(fresh, monkeypatch):
    """A helper on a thread instead of a process, with a fake decoder."""
    instances = []

    class Decoder:
        def transcribe(self, pcm, rate, language):
            assert rate == 24000
            return language + ":" + pcm.decode()

    class Process:
        def __init__(self, args, **kw):
            self.args, self.kw = args, kw
            self.pipe = socket.socket(fileno=socket.dup(kw["pass_fds"][0]))
            self.thread = threading.Thread(target=self.run, daemon=True)
            self.thread.start()
            instances.append(self)

        def run(self):
            with self.pipe:
                worker.serve(self.pipe, Decoder())

        def wait(self, timeout=None):
            self.thread.join(timeout=timeout)
            assert not self.thread.is_alive()
            return 0

    monkeypatch.setattr(worker.subprocess, "Popen", Process)
    monkeypatch.setattr(speech, "_isolate", True)
    return instances


@helper_process
def test_one_private_helper_keeps_each_requests_language(launched, monkeypatch):
    monkeypatch.setenv("FREEFALL_OWNER_TOKEN", "fixture")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    monkeypatch.setenv("LC_MESSAGES", "fr_FR.UTF-8")
    spec = speech.DEFAULT
    assert speech._run(spec, None) == ""
    assert speech._run(spec, "line\nč".encode(), 24000, "de") == "de:line\nč"
    assert speech._run(spec, b"next utterance", 24000, "en") == "en:next utterance"
    assert len(launched) == 1
    p = launched[0]
    env = p.kw["env"]
    assert "FREEFALL_OWNER_TOKEN" not in env and "OPENAI_API_KEY" not in env
    assert env["LC_MESSAGES"] == "fr_FR.UTF-8"  # Canary's language() reads it
    assert env["FREEFALL_MODELS_DIR"] == str(speech.models_root().resolve())
    assert len(p.kw["pass_fds"]) == 1
    assert "next utterance" not in str(p.args)
    speech._unload()
    assert not p.thread.is_alive()


@helper_process
def test_a_dropped_helper_cannot_answer_a_later_request(launched):
    spec = speech.DEFAULT
    speech._run(spec, None)
    launched[0].pipe.shutdown(socket.SHUT_RDWR)
    with pytest.raises(speech.LocalSpeechError, match="repeat"):
        speech._run(spec, b"old", 24000)
    assert speech._model is None
    assert speech._run(spec, b"new", 24000, "en") == "en:new"
    assert len(launched) == 2 and not launched[0].thread.is_alive()


@helper_process
def test_switching_model_releases_the_first_helper(launched):
    speech._run(speech.DEFAULT, None)
    speech._run("whisper:small", None)
    assert len(launched) == 2
    assert not launched[0].thread.is_alive()
    assert launched[1].thread.is_alive()


def test_in_process_model_when_no_helper_can_start(launched, monkeypatch, capsys):
    def unavailable(*a, **kw):
        raise OSError("unavailable")

    class Local:
        spec = speech.DEFAULT

        def __init__(self, spec):
            pass

        def transcribe(self, pcm, rate, language):
            return language + ":" + pcm.decode()

    monkeypatch.setattr(worker.subprocess, "Popen", unavailable)
    monkeypatch.setattr(speech, "Model", Local)
    assert speech._run(speech.DEFAULT, b"local", 24000, "fr") == "fr:local"
    assert not launched
    assert "speech helper did not start (OSError)" in capsys.readouterr().err


def test_only_the_server_uses_a_helper(fresh, monkeypatch):
    monkeypatch.setattr(speech, "wants_worker", lambda: False)
    monkeypatch.setattr(speech.threading, "Thread", lambda **kw: type("T", (), {"start": lambda self: None})())
    speech.preload(speech.DEFAULT)
    assert speech._isolate is False


@pytest.mark.parametrize("isolated,no_bytecode,expected", [(1, True, ["-I", "-B"]), (0, False, ["-E", "-s"])])
def test_helper_runs_with_the_servers_isolation(monkeypatch, isolated, no_bytecode, expected):
    # Freefall.dmg's brain runs with -I -B: no bytecode written into the signed app.
    monkeypatch.setattr(worker.sys, "flags", type("F", (), {"isolated": isolated})())
    monkeypatch.setattr(worker.sys, "dont_write_bytecode", no_bytecode)
    argv = worker.command("parakeet:v3", 7)
    assert argv[1:-4] == expected
    assert argv[-4:] == ["-m", "freefall.audio.speech_worker", "parakeet:v3", "7"]


def test_rejects_an_oversized_or_incomplete_packet():
    a, b = socket.socketpair()
    with a, b:
        worker._send(a, b"1234")
        with pytest.raises(ValueError, match="packet"):
            worker._receive(b, 3)
    a, b = socket.socketpair()
    with a, b:
        a.sendall(b"\x00\x00\x00\x08abc")
        a.shutdown(socket.SHUT_WR)
        with pytest.raises(EOFError):
            worker._receive(b, 8)
