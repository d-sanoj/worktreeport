"""Helpers for tests that start real servers."""

from __future__ import annotations

import contextlib
import os
import socket
import subprocess
import sys
import sysconfig
import time
import urllib.request
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

BIN = Path(sys.executable).parent
SERVER = Path(__file__).with_name("_server.py")


def server_argv(port: int, *extra: str) -> list[str]:
    """Command line of the test server (see ``_server.py``)."""
    return [sys.executable, str(SERVER), str(port), *extra]


def cli_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Environment where ``worktreeport`` resolves to this interpreter's console script."""
    env = dict(os.environ)
    scripts = sysconfig.get_path("scripts")
    env["PATH"] = os.pathsep.join([str(BIN), scripts, env.get("PATH", "")])
    env.update(extra or {})
    return env


def wait_listening(
    port: int, proc: subprocess.Popen[bytes] | None = None, timeout: float = 15
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"server exited early with {proc.returncode}")
        with socket.socket() as s:
            s.settimeout(0.2)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.05)
    raise TimeoutError(f"nothing listening on {port}")


def http_get(port: int, path: str = "/") -> str:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
        return str(resp.read().decode())


@contextmanager
def serve(
    argv: Sequence[str],
    port: int,
    cwd: Path,
    env: dict[str, str] | None = None,
    shell: bool = False,
) -> Iterator[subprocess.Popen[bytes]]:
    """Run a server process, wait until it listens on ``port``, always terminate it."""
    proc = subprocess.Popen(
        list(argv) if not shell else argv,
        cwd=cwd,
        env=env or cli_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        shell=shell,
    )
    try:
        wait_listening(port, proc)
        yield proc
    finally:
        with contextlib.suppress(OSError):
            if os.name == "posix":
                os.killpg(proc.pid, 15)
            else:
                proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
