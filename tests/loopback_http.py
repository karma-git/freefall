"""A test HTTP server on loopback that never looks up its own name.

http.server.HTTPServer.server_bind calls socket.getfqdn(host), a reverse
(PTR) lookup through mDNSResponder on macOS. On a Mac with no Local Network
decision that lookup opens "Allow 'Python' to find devices on local
networks?", which then stays on screen over every later run on that box.
The name is only used for SERVER_NAME in CGI, which no test needs.
"""

from __future__ import annotations

import socketserver
from http.server import ThreadingHTTPServer


class LoopbackHTTPServer(ThreadingHTTPServer):
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host  # no getfqdn: no reverse lookup
        self.server_port = port
