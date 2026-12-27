"""An HTTP server for the fake engines that are processes of their own."""

import socketserver
from http.server import ThreadingHTTPServer


class QuickServer(ThreadingHTTPServer):
    """Without Python's search for the computer's name when it starts, which nothing here needs. On
    a Mac whose name nobody knows, as on GitHub, it takes longer than Berth waits for an engine."""

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", self.server_address[1]
