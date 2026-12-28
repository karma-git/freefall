"""The test site for the Safari cases, served inside the VM on loopback only.

    python3 site_server.py <site dir>        # http://127.0.0.1:8080

Pages are tests/e2e_macos/site. `slow.html?delay=N` answers after N seconds
(at most 30), so a case can test that the agent waits for a page to load.

The real-tasks set's pages report what happened on them as files a check
can read, in ~/E2E/site-marks/<name> (one value per file):

  /e2e/mark?name=N&value=V   set N to V (a page scrolled, a button pressed)
  /e2e/count?name=N          add 1 to N (page loads, items put in a cart)
  /e2e/form?name=N&k=v...    save a form's fields to N, one k=v per line

Names are [a-z0-9-], at most 40 characters. Stdlib only.
"""

from __future__ import annotations

import functools
import re
import socketserver
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HOST, PORT = "127.0.0.1", 8080
MARKS = Path.home() / "E2E" / "site-marks"
NAME = re.compile(r"^[a-z0-9-]{1,40}$")
LOCK = threading.Lock()


def slow_delay(path: str) -> float:
    url = urlparse(path)
    if url.path != "/slow.html":
        return 0.0
    try:
        return max(0.0, min(30.0, float(parse_qs(url.query).get("delay", ["4"])[0])))
    except ValueError:
        return 0.0


def mark(path: str, marks: Path = MARKS) -> tuple[int, str] | None:
    """An /e2e/ request: write its mark and return (status, page text), or
    None for any other path."""
    url = urlparse(path)
    if not url.path.startswith("/e2e/"):
        return None
    q = parse_qs(url.query, keep_blank_values=True)
    name = (q.pop("name", [""]) or [""])[0]
    if not NAME.match(name):
        return 400, "bad name"
    marks.mkdir(parents=True, exist_ok=True)
    f = marks / name
    with LOCK:
        if url.path == "/e2e/mark":
            f.write_text((q.get("value", [""])[0])[:500], encoding="utf-8")
            return 200, "ok"
        if url.path == "/e2e/count":
            try:
                n = int(f.read_text(encoding="utf-8").strip() or 0)
            except (OSError, ValueError):
                n = 0
            f.write_text(str(n + 1), encoding="utf-8")
            return 200, f"Added. Count: {n + 1}"
        if url.path == "/e2e/form":
            lines = [f"{k}={v[0][:500]}".replace(chr(10), " ") for k, v in sorted(q.items())]
            f.write_text(chr(10).join(lines) + chr(10), encoding="utf-8")
            return 200, "Saved."
    return 404, "unknown"


class LoopbackHTTPServer(ThreadingHTTPServer):
    """No reverse lookup of its own address: HTTPServer.server_bind calls
    socket.getfqdn, a PTR query that on a Mac with no Local Network decision
    opens "Allow 'Python' to find devices on local networks?" (tests/loopback_http.py)."""

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class Handler(SimpleHTTPRequestHandler):
    def do_GET(self):
        got = mark(self.path)
        if got is not None:
            status, text = got
            body = (
                "<!doctype html><html><head><meta charset=utf-8><title>"
                + text
                + "</title></head><body><p>"
                + text
                + "</p><p><a href=javascript:history.back()>Back</a></p></body></html>"
            ).encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        delay = slow_delay(self.path)
        if delay:
            time.sleep(delay)
        super().do_GET()

    def log_message(self, fmt, *args):
        pass


def main() -> None:
    handler = functools.partial(Handler, directory=sys.argv[1])
    LoopbackHTTPServer((HOST, PORT), handler).serve_forever()


if __name__ == "__main__":
    main()
