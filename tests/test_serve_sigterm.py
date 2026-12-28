"""A SIGTERM to `serve` runs the normal shutdown (public #1931).

The Mac app quits or restarts its brain with SIGTERM. `serve` had no handler,
so the default action killed it at once: no finally block, no Session.close,
held input never let go, the task store and logs never closed. Now the first
SIGTERM shuts down like Ctrl+C, every session is stopped while its app is
still connected (so the brain's releases reach it), a session stuck in stop
holds the exit for 2 s at most, a second SIGTERM kills at once, and a shutdown
that hangs is stopped hard.

Offline: the real serve() on a loopback port with a websocket client standing
in for the app, the fake planner and decider, and real signals to this
process (POSIX only). No app, model, capture or input.
"""

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

import freefall.server as server
from freefall.cli import run_until_terminated
from freefall.config import Config
from freefall.providers.fake import FakeProvider

from test_elements import payload
from test_gate_round3 import DELETE, LOW, REPORT
from test_server import frame, send, until
from ws_test_server import socket_dir

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")

DRAG = ["move 10 72", "hold mouse", "move 70 74"]


def term_soon(delay=0.05):
    threading.Timer(delay, os.kill, (os.getpid(), signal.SIGTERM)).start()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ------------------------------------------------ the runner itself
def test_a_sigterm_cancels_the_run_like_ctrl_c_and_its_finally_runs():
    seen = []
    stops = []

    async def main():
        term_soon()
        try:
            await asyncio.Future()
        finally:
            seen.append("finally")
            # During the shutdown a second SIGTERM would kill at once.
            seen.append(signal.getsignal(signal.SIGTERM) == signal.SIG_DFL)

    assert run_until_terminated(main, grace=30, hard_stop=lambda: stops.append(1)) is True
    assert seen == ["finally", True]
    assert not stops


def test_a_run_that_ends_by_itself_is_not_a_sigterm():
    async def main():
        return 7

    assert run_until_terminated(main) is False
    assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL


def test_a_shutdown_that_hangs_is_stopped_hard():
    stopped = threading.Event()

    async def main():
        term_soon()
        try:
            await asyncio.Future()
        finally:
            # A shutdown step that never ends: the hard stop fires meanwhile.
            for _ in range(100):
                if stopped.is_set():
                    break
                await asyncio.sleep(0.02)

    t0 = time.monotonic()
    run_until_terminated(main, grace=0.2, hard_stop=stopped.set)
    assert stopped.is_set()
    assert time.monotonic() - t0 < 1.5


# ------------------------------------------------ the real serve()
@pytest.fixture
def brain_env(monkeypatch):
    with socket_dir() as tmp:
        path = Path(tmp) / "control.sock"
        monkeypatch.setattr(server, "socket_path", lambda port: path)
        monkeypatch.setattr(server, "take_owner_token", lambda: None)  # a brain started by hand
        hubs = []

        class RecordingHub(server.Hub):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                hubs.append(self)

        monkeypatch.setattr(server, "Hub", RecordingHub)
        yield hubs


def test_a_sigterm_lets_go_of_held_input_before_the_app_socket_closes(monkeypatch, brain_env):
    """A task holds the mouse (and a key) when the app quits its brain: the
    move back and the release reach the app before its connection closes,
    the task is settled and the task store is closed."""
    monkeypatch.setattr("freefall.brain.loop.LET_GO_TIMEOUT_S", 0.5)
    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", json.dumps({"risk": LOW, "step_done": 0.0}))
    planner = FakeProvider(script=["\n".join(["hold shift", *DRAG]) + "\nwait 5000\n"])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
    port = free_port()
    ran, after_term, closed_store = [], [], []

    events, errors = [], []
    termed = False

    async def app():
        nonlocal termed
        try:
            await play()
        except BaseException as exc:  # recorded, and the run still ends
            errors.append(repr(exc))
        finally:
            if not termed:
                termed = True
                os.kill(os.getpid(), signal.SIGTERM)

    async def play():
        nonlocal termed
        for _ in range(200):  # the brain is listening
            try:
                ws = await connect(f"ws://127.0.0.1:{port}/v1/session")
                break
            except OSError:
                await asyncio.sleep(0.02)
        async with asyncio.timeout(15), ws:
            await send(
                ws, "session.create", mode="background", modes=["dry-run", "background"], target_app="FixtureApp"
            )
            await until(ws, "session.created")
            await ws.send(frame())
            await send(ws, "media.frame.meta", seq=17, display=7)
            session = next(iter(brain_env[0].sessions))
            await session.ring.wait_first()
            await send(ws, "ax.elements", **payload(REPORT, DELETE))
            await asyncio.sleep(0.05)
            close = session.tasks.close
            session.tasks.close = lambda: (closed_store.append(1), close())
            await send(ws, "input.text.append", text="Tidy up.")
            async for raw in ws:
                event = json.loads(raw)
                events.append(event["type"])
                if event["type"] != "computer.commands":
                    continue
                for c in event["data"]["cmds"]:
                    (after_term if termed else ran).append(c["line"])
                    await send(ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)])
                    if c["line"] == "move 70 74" and not termed:
                        termed = True
                        os.kill(os.getpid(), signal.SIGTERM)  # the app quits while the button is down

    async def main():
        client = asyncio.ensure_future(app())
        try:
            await server.serve("127.0.0.1", port, Config(provider="fake", decider="fake", stt="fake:search"))
        finally:
            # The app's connection ends once the brain closed it.
            await asyncio.wait_for(asyncio.shield(client), 5)

    assert run_until_terminated(main, grace=30, hard_stop=lambda: None) is True
    assert ran == ["hold shift", *DRAG], (ran, events, errors)
    # The mouse goes back and up where it went down, then the key comes up.
    assert after_term[-3:] == ["move 10 72", "release mouse", "release shift"], after_term
    assert closed_store, "Session.close ran: the task store was closed"


def test_a_session_stuck_in_stop_does_not_hold_the_shutdown_past_the_cap(brain_env):
    class StuckSession:
        stopped = asyncio.Event

        async def stop(self, notify=True):
            await asyncio.Event().wait()

        async def close(self):
            pass

    port = free_port()

    async def main():
        async def add():
            while not brain_env:
                await asyncio.sleep(0.01)
            brain_env[0].sessions.add(StuckSession())
            await asyncio.sleep(0.1)
            os.kill(os.getpid(), signal.SIGTERM)

        adder = asyncio.ensure_future(add())
        try:
            await server.serve("127.0.0.1", port, Config(provider="fake", decider="fake"))
        finally:
            adder.cancel()

    t0 = time.monotonic()
    assert run_until_terminated(main, grace=30, hard_stop=lambda: None) is True
    took = time.monotonic() - t0
    assert 1.9 <= took < 4, f"shutdown took {took:.2f} s"


# ------------------------------------------------ the real command
def test_freefall_serve_exits_cleanly_on_sigterm():
    """`freefall serve` as the app starts it: SIGTERM ends it with exit 0
    through the shutdown, not killed by the signal (exit -15 before)."""
    port = free_port()
    env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
    home = socket_dir()  # short: the control socket path has a length limit
    env["HOME"] = home.name
    os.chmod(home.name, 0o700)
    p = subprocess.Popen(
        [sys.executable, "-m", "freefall", "serve", "--port", str(port), "--provider", "fake", "--decider", "fake"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        text=True,
    )
    try:
        out = []
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            line = p.stdout.readline()
            out.append(line)
            if "brain listening" in line or not line:
                break
        assert any("brain listening" in line for line in out), "".join(out)
        p.send_signal(signal.SIGTERM)
        rest, _ = p.communicate(timeout=10)
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
        home.cleanup()
    assert p.returncode == 0, "".join(out) + rest
    assert "SIGTERM, shutting down" in rest


def test_a_user_stop_with_a_key_held_pauses_at_once_and_sends_no_key_release(monkeypatch):
    """Esc twice while the agent holds shift: the app already let go of
    everything, and the stop runs in the receive loop, which cannot read
    replies. Only a shutdown sends `release shift` (a 3 s wait otherwise)."""
    from test_elements import client

    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", json.dumps({"risk": LOW, "step_done": 0.0}))
    planner = FakeProvider(script=["hold shift\nmove 10 72\nwait 5000\n"])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def run():
        lines = []
        async with client(decider="fake") as (ws, s):
            await send(ws, "ax.elements", **payload(REPORT, DELETE))
            await asyncio.sleep(0.05)
            await send(ws, "input.text.append", text="Tidy up.")
            async with asyncio.timeout(10):
                while True:
                    event = json.loads(await ws.recv())
                    if event["type"] == "computer.commands":
                        for c in event["data"]["cmds"]:
                            lines.append(c["line"])
                            await send(
                                ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)]
                            )
                        if "move 10 72" in lines:
                            break
            t0 = time.monotonic()
            await send(ws, "computer.input.nack", scope="escape", cmd_ids=[], released=["shift"])
            async with asyncio.timeout(10):
                while True:
                    event = json.loads(await ws.recv())
                    if event["type"] == "computer.commands":
                        lines.extend(c["line"] for c in event["data"]["cmds"])
                    if event["type"] == "computer.label.updated" and event["data"]["label"] == "Paused":
                        return lines, time.monotonic() - t0

    lines, took = asyncio.run(run())
    assert "release shift" not in lines, lines
    assert took < 1.5, f"the stop took {took:.2f} s"


@pytest.mark.parametrize("how", ["sigterm", "stdin closed"])
def test_serve_as_the_app_starts_it_exits_cleanly(how):
    """FREEFALL_EXIT_WITH_APP=1 with stdin a pipe, as the app starts it: a
    SIGTERM or the app going away (stdin closes) ends with exit 0, and the
    stdin reader does not abort the interpreter at exit."""
    port = free_port()
    home = socket_dir()
    env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
    env.update(HOME=home.name, FREEFALL_EXIT_WITH_APP="1")
    os.chmod(home.name, 0o700)
    p = subprocess.Popen(
        [sys.executable, "-m", "freefall", "serve", "--port", str(port), "--provider", "fake", "--decider", "fake"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        text=True,
    )
    try:
        out = []
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            line = p.stdout.readline()
            out.append(line)
            if "brain listening" in line or not line:
                break
        assert any("brain listening" in line for line in out), "".join(out)
        if how == "sigterm":
            p.send_signal(signal.SIGTERM)
        else:
            p.stdin.close()
        rest = p.stdout.read()
        p.wait(timeout=10)
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
        home.cleanup()
    assert p.returncode == 0, "".join(out) + rest
    assert "Fatal Python error" not in rest
    assert "SIGTERM, shutting down" in rest


def stalled_app_shutdown(monkeypatch, brain_env, then=None):
    """The app holds the mouse down through the agent, then stops reading
    its socket (hung, or busy) and answers nothing, and the brain gets
    SIGTERM. `then(session)` runs just before the signal. Returns the
    seconds from the signal to the task store closing, to the end of the
    run, and whether the hard stop fired (it only records here). A watchdog
    cuts the sockets 9 s in, so a hang fails the test instead of the suite."""
    from freefall.cli import SHUTDOWN_GRACE_S

    monkeypatch.setenv("FREEFALL_FAKE_ANSWERS", json.dumps({"risk": LOW, "step_done": 0.0}))
    planner = FakeProvider(script=["\n".join(["hold shift", *DRAG]) + "\nwait 5000\n"])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
    port = free_port()
    marks, hard_stops, sockets = {}, [], []

    async def app():
        for _ in range(200):  # the brain is listening
            try:
                ws = await connect(f"ws://127.0.0.1:{port}/v1/session")
                break
            except OSError:
                await asyncio.sleep(0.02)
        async with asyncio.timeout(15):
            await send(
                ws, "session.create", mode="background", modes=["dry-run", "background"], target_app="FixtureApp"
            )
            await until(ws, "session.created")
            await ws.send(frame())
            await send(ws, "media.frame.meta", seq=17, display=7)
            session = next(iter(brain_env[0].sessions))
            sockets.append(session.ws)
            await session.ring.wait_first()
            await send(ws, "ax.elements", **payload(REPORT, DELETE))
            await asyncio.sleep(0.05)
            close = session.tasks.close
            session.tasks.close = lambda: (marks.setdefault("store", time.monotonic()), close())
            await send(ws, "input.text.append", text="Tidy up.")
            async for raw in ws:
                event = json.loads(raw)
                if event["type"] != "computer.commands":
                    continue
                c = event["data"]["cmds"][0]
                if c["line"] == "move 70 74":
                    break  # the button is down
                await send(ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)])
        # The app stops reading and answers nothing (the client library would
        # resume reading on its own to drain its queue: not this app).
        ws.transport.resume_reading = lambda: None
        ws.transport.pause_reading()
        if then is not None:
            then(session)
        marks["term"] = time.monotonic()
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.Future()

    async def watchdog():
        await asyncio.sleep(9)
        for w in sockets:
            w.transport.abort()

    async def main():
        client, guard = asyncio.ensure_future(app()), asyncio.ensure_future(watchdog())
        try:
            await server.serve("127.0.0.1", port, Config(provider="fake", decider="fake", stt="fake:search"))
        finally:
            for t in (client, guard):
                t.cancel()
            await asyncio.gather(client, guard, return_exceptions=True)

    assert run_until_terminated(main, grace=SHUTDOWN_GRACE_S, hard_stop=lambda: hard_stops.append(1)) is True
    ended = time.monotonic()
    assert "term" in marks, "the app never held the mouse"
    store = marks.get("store", float("inf")) - marks["term"]
    return store, ended - marks["term"], bool(hard_stops)


def test_an_app_that_stops_reading_does_not_run_the_shutdown_into_its_hard_stop(monkeypatch, brain_env):
    """It never answers the close frame: the close handshake waits
    CLOSE_HANDSHAKE_S (1 s), not the library's 10 s."""
    store, took, hard = stalled_app_shutdown(monkeypatch, brain_env)
    assert not hard, f"the shutdown ran into its hard stop ({took:.2f} s)"
    assert store < took, "Session.close ran: the task store was closed"


def test_a_run_that_will_not_end_does_not_hold_the_task_store_open(monkeypatch, brain_env):
    """Its best-effort release catches every cancel for 6 s. Session.close
    waits SHUTDOWN_CLOSE_WAIT_S for it, then closes the store and logs, well
    inside the 5 s grace (before: it waited for the run)."""
    from freefall.server.dispatch import SessionBrain

    async def stubborn(self, why):
        end = time.monotonic() + 6
        while time.monotonic() < end:
            try:
                await asyncio.sleep(end - time.monotonic())
            except BaseException:
                pass

    monkeypatch.setattr(SessionBrain, "_let_go_bounded", stubborn)
    store, took, _ = stalled_app_shutdown(monkeypatch, brain_env)
    assert store < 4.5, f"the task store closed {store:.2f} s after SIGTERM"


def test_a_send_the_app_never_takes_does_not_hold_the_shutdown(monkeypatch, brain_env):
    """The brain still has megabytes to send (a Live voice reply) to an app
    that stopped reading, so its socket is paused for writing when the
    shutdown closes it. The shutdown still ends under the grace."""

    def flood(session):
        # Random bytes: zeros would compress to almost nothing (permessage-deflate).
        asyncio.ensure_future(session.ws.send(os.urandom(16 << 20)))

    store, took, hard = stalled_app_shutdown(monkeypatch, brain_env, then=flood)
    assert not hard, f"the shutdown ran into its hard stop ({took:.2f} s)"
    assert store < took
