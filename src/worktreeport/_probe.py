"""Check whether a TCP port can currently be bound."""

from __future__ import annotations

import errno
import sys
from typing import Optional, Sequence

_NOT_AVAILABLE = {
    errno.EADDRNOTAVAIL,
    errno.EAFNOSUPPORT,
    getattr(errno, "EPROTONOSUPPORT", -1),
}


def _bind_once(family: int, addr: tuple[object, ...]) -> Optional[bool]:
    """``True`` free, ``False`` busy, ``None`` this address family is unusable here."""
    import socket  # noqa: PLC0415  (lazy: keeps ``import worktreeport`` fast)

    try:
        sock = socket.socket(family, socket.SOCK_STREAM)
    except OSError:
        return None
    try:
        if sys.platform == "win32":
            # SO_REUSEADDR on Windows lets us bind over a live listener, which
            # would report busy ports as free; use exclusive mode instead.
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            # Same as asyncio/uvicorn/Flask: TIME_WAIT leftovers do not count as busy.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(addr)
        return True
    except OSError as exc:
        if exc.errno in _NOT_AVAILABLE:
            return None
        return False
    finally:
        sock.close()


def _targets(host: Optional[str], port: int) -> list[tuple[int, tuple[object, ...]]]:
    import socket  # noqa: PLC0415

    if host is None:
        return [
            (socket.AF_INET, ("127.0.0.1", port)),
            (socket.AF_INET6, ("::1", port, 0, 0)),
        ]
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE)
    except socket.gaierror as exc:
        raise ValueError(f"cannot resolve host {host!r}: {exc}") from exc
    seen: list[tuple[int, tuple[object, ...]]] = []
    for family, _type, _proto, _canon, sockaddr in infos:
        item = (family, tuple(sockaddr))
        if item not in seen:
            seen.append(item)
    return seen


def is_port_free(port: int, host: Optional[str] = None) -> bool:
    """Return ``True`` if ``port`` can be bound right now.

    ``host=None`` checks both loopback addresses (``127.0.0.1`` and, where the
    machine has IPv6, ``::1``) because dev servers bind either.  Pass an
    explicit host (``"0.0.0.0"``, ``"localhost"``...) to check that address.

    This is inherently racy: the answer can change before you bind.
    """
    results: Sequence[Optional[bool]] = [_bind_once(f, a) for f, a in _targets(host, port)]
    if not any(r is not None for r in results):
        return False  # no usable address family at all: be conservative
    return all(r is not False for r in results)
