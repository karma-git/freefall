"""No test or script HTTP server looks up its own name.

http.server.HTTPServer.server_bind calls socket.getfqdn, a PTR query through
mDNSResponder on macOS. On a Mac with no Local Network decision that query
opened "Allow 'Python' to find devices on local networks?" during a test run,
and the dialog then stayed on screen over the timed end-to-end runs. Every
server here uses a LoopbackHTTPServer that skips the lookup.
"""

import importlib.util
import re
import socket
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest
from loopback_http import LoopbackHTTPServer

ROOT = Path(__file__).resolve().parent.parent


def load(rel: str):
    spec = importlib.util.spec_from_file_location(Path(rel).stem + "_under_test", ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses look their module up by name
    spec.loader.exec_module(mod)
    return mod


def standalone(rel: str):
    return lambda: load(rel).LoopbackHTTPServer


# Only the copies this tree has: the exported public tree leaves some
# scripts out (scripts/arena_bench.py), so a missing one is not tested.
SERVERS = {
    rel: make
    for rel, make in {
        "tests/loopback_http.py": lambda: LoopbackHTTPServer,
        "tests/e2e_macos/helpers/site_server.py": standalone("tests/e2e_macos/helpers/site_server.py"),
        "scripts/arena_bench.py": standalone("scripts/arena_bench.py"),
    }.items()
    if (ROOT / rel).is_file()
}


class Hello(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"hi")

    def log_message(self, *a):
        pass


@pytest.mark.parametrize("where", sorted(SERVERS))
def test_server_binds_and_serves_without_a_reverse_lookup(monkeypatch, where):
    cls = SERVERS[where]()

    def refuse(*a, **kw):
        raise AssertionError("reverse lookup of the server's own address")

    for name in ("getfqdn", "gethostbyaddr", "getnameinfo"):
        monkeypatch.setattr(socket, name, refuse)
    with cls(("127.0.0.1", 0), Hello) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        assert server.server_name == "127.0.0.1"
        assert server.server_port == server.server_address[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/", timeout=5) as r:
            assert r.read() == b"hi"
        server.shutdown()


def test_no_plain_http_server_is_started_anywhere():
    """A new test or script that starts http.server's own HTTPServer or
    ThreadingHTTPServer brings the lookup back."""
    made = re.compile(r"\b(?:Threading)?HTTPServer\(\s*\(")
    found = []
    for base in ("src", "tests", "scripts"):
        for path in (ROOT / base).rglob("*.py"):
            for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if made.search(line) and "LoopbackHTTPServer(" not in line:
                    found.append(f"{path.relative_to(ROOT)}:{n}: {line.strip()}")
    assert found == [], found
