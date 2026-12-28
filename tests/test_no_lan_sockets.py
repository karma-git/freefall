"""The brain itself never reaches for the local network.

macOS asks "Allow Python to find devices on local networks?" the first time a
process connects to, binds on or sends to an address on the local network,
or sends multicast or broadcast. A task must never cause that by itself: the
brain listens on loopback and talks to loopback and to the provider's
internet host. This test records every IPv4 and IPv6 socket the brain opens,
binds or sends on during a real session and task (dry run, scripted planner)
and wants each one on loopback. Unix sockets (the app's own) are not counted.
"""

import asyncio
import ipaddress
import json
import socket
from contextlib import asynccontextmanager
from io import BytesIO

import pytest
from PIL import Image

from ws_test_server import APP_OWNER_TOKEN, owner_fields, socket_dir, ws_connection

from freefall.config import Config
from freefall.providers.fake import FakeProvider
from freefall.server import Hub
from freefall.server.session import HEADER

INET = (socket.AF_INET, socket.AF_INET6)
REVERSE = ("gethostbyaddr", "getnameinfo", "getfqdn")


def non_loopback(address) -> bool:
    """True for an address that is not this computer (a LAN host, multicast,
    broadcast, or the any-address a server would listen on)."""
    host = address[0] if isinstance(address, tuple) else address
    if host in ("", "<broadcast>"):
        return True
    try:
        ip = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return host != "localhost"  # a name: resolved later, so not provably loopback
    return not ip.is_loopback


@pytest.fixture
def sockets(monkeypatch):
    """(call, address) for every IPv4/IPv6 connect, bind and sendto."""
    seen: list[tuple[str, object]] = []
    real = {n: getattr(socket.socket, n) for n in ("connect", "connect_ex", "bind", "sendto")}

    def wrap(name):
        def call(self, *args):
            if self.family in INET:
                seen.append((name, args[-1] if name == "sendto" else args[0]))
            return real[name](self, *args)

        return call

    for name in real:
        monkeypatch.setattr(socket.socket, name, wrap(name))
    # Reverse lookups go through mDNSResponder on macOS, not a socket of
    # ours, and a PTR query alone opens the Local Network prompt.
    for name in REVERSE:
        real_fn = getattr(socket, name)

        def lookup(*args, _name=name, _real=real_fn, **kw):
            seen.append((_name, args[0] if args else ""))
            return _real(*args, **kw)

        monkeypatch.setattr(socket, name, lookup)
    return seen


def frame(seq=17):
    buf = BytesIO()
    Image.new("RGB", (128, 96), "white").save(buf, "JPEG")
    return HEADER.pack(1, 0.5, seq) + buf.getvalue()


async def send(ws, kind, **data):
    await ws.send(json.dumps(dict(type=kind, data=data)))


async def recv(ws):
    event = json.loads(await ws.recv())
    return event["type"], event["data"]


@asynccontextmanager
async def client():
    hub = Hub(Config(provider="fake", decider="local", stt="fake:search"), owner_token=APP_OWNER_TOKEN)
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await send(
                ws,
                "session.create",
                mode="dry-run",
                modes=["dry-run"],
                capabilities=[],
                **owner_fields(APP_OWNER_TOKEN),
            )
            while (await recv(ws))[0] != "session.created":
                pass
            await ws.send(frame())
            await send(ws, "media.frame.meta", seq=17, display=7)
            s = next(iter(hub.sessions))
            await s.ring.wait_first()
            yield ws


def test_a_task_opens_no_socket_off_this_computer(monkeypatch, sockets):
    replies = iter(["press tab\nwait 50\n", 'done "ok"\n'])

    class Planner(FakeProvider):
        async def stream(self, *a, **kw):
            for chunk in next(replies, 'done "ok"\n'):
                await asyncio.sleep(0.005)
                yield chunk

    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner())

    async def run():
        async with client() as ws:
            await send(ws, "input.text.append", text="Press tab")
            async with asyncio.timeout(5):
                while True:
                    kind, data = await recv(ws)
                    if kind == "computer.commands":
                        await send(
                            ws,
                            "computer.command.results",
                            results=[dict(cmd_id=c["cmd_id"], at=1, ok=True) for c in data["cmds"]],
                        )
                    if kind == "task.updated" and data.get("state") in ("done", "stopped"):
                        return data["state"]

    assert asyncio.run(run()) == "done"
    off = [(call, addr) for call, addr in sockets if call not in REVERSE and non_loopback(addr)]
    assert off == [], off
    assert [c for c in sockets if c[0] in REVERSE] == []  # no reverse lookup at all


def test_the_recorder_sees_what_a_socket_does(sockets):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        s.sendto(b"x", ("127.0.0.1", s.getsockname()[1]))
        try:  # recorded before it is sent; a host without a multicast route refuses it
            s.sendto(b"x", ("224.0.0.251", 5353))
        except OSError:
            pass
    assert [c for c, _ in sockets] == ["bind", "sendto", "sendto"]
    socket.getfqdn("127.0.0.1")
    assert sockets[-2:] == [("getfqdn", "127.0.0.1"), ("gethostbyaddr", "127.0.0.1")]
    assert [a for c, a in sockets if c not in REVERSE and non_loopback(a)] == [("224.0.0.251", 5353)]


def test_the_brain_server_listens_on_loopback_by_default():
    from freefall import cli

    args = cli.build_parser().parse_args(["serve"])
    assert ipaddress.ip_address(args.host).is_loopback


@pytest.mark.parametrize(
    "address, off",
    [
        (("127.0.0.1", 80), False),
        (("::1", 80, 0, 0), False),
        (("localhost", 80), False),
        (("192.168.64.1", 53), True),
        (("10.0.0.5", 11434), True),
        (("224.0.0.251", 5353), True),  # mDNS
        (("<broadcast>", 9), True),
        (("0.0.0.0", 0), True),
        (("", 8765), True),
    ],
)
def test_what_counts_as_off_this_computer(address, off):
    assert non_loopback(address) is off
