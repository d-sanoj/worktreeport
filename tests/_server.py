"""Tiny test server: serves the current directory, optionally misbehaving.

    python _server.py PORT [--bind ADDR|dual] [--ignore-sigterm] [--supervise] [--child-of-child]

Deliberately avoids ``http.server``'s default ``server_bind``: it calls
``socket.getfqdn()``, which can block for minutes on CI runners with slow DNS
(macOS), and its SO_REUSEADDR lets two servers share a port on Windows.
"""

from __future__ import annotations

import argparse
import os
import signal
import socket
import socketserver
import subprocess
import sys
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer


class Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *args: object) -> None:
        pass


class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"
    daemon_threads = True
    dual_stack = False

    def server_bind(self) -> None:
        if self.dual_stack:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        socketserver.TCPServer.server_bind(self)  # no socket.getfqdn()
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


class Server6(Server):
    address_family = socket.AF_INET6


def serve(port: int, bind: str) -> None:
    if bind == "dual":
        cls = type("Dual", (Server6,), {"dual_stack": True})
        httpd = cls(("::", port), Quiet)
    elif ":" in bind:
        httpd = Server6((bind, port), Quiet)
    else:
        httpd = Server((bind, port), Quiet)
    httpd.serve_forever()


def supervise(args: argparse.Namespace) -> None:
    """Like nodemon / a reloader: a parent that does not listen and respawns its child."""
    stopping = False

    def on_term(signum: int, frame: object) -> None:
        nonlocal stopping
        stopping = True
        sys.exit(0)  # does NOT forward the signal: the child must be handled by the caller

    signal.signal(signal.SIGTERM, on_term)
    cmd = [sys.executable, __file__, str(args.port), "--bind", args.bind]
    if args.ignore_sigterm:
        cmd.append("--ignore-sigterm")
    while not stopping:
        child = subprocess.Popen(cmd)
        while child.poll() is None and not stopping:
            time.sleep(0.05)
        if not stopping:
            time.sleep(0.1)  # child died on its own or was killed: respawn it


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("port", type=int)
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--ignore-sigterm", action="store_true")
    ap.add_argument("--supervise", action="store_true")
    args = ap.parse_args()
    if args.supervise:
        supervise(args)
        return
    if args.ignore_sigterm:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    serve(args.port, args.bind)


if __name__ == "__main__":
    main()
