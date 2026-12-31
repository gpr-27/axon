"""The web server that every part of Axon opens on this computer: the page, the bridge of Axon in Chrome, the API, a sign-in."""
from __future__ import annotations

import socketserver
from http.server import ThreadingHTTPServer


class LocalServer(ThreadingHTTPServer):
    def server_bind(self) -> None:
        """Python's own also looks up the name of this computer. Nothing here needs it, and where names are slow to look up it takes half a minute."""
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = str(self.server_address[0]), int(self.server_address[1])
