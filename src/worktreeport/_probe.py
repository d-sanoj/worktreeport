"""Check whether a TCP port can currently be bound."""

from __future__ import annotations

import errno
import sys
from typing import Optional

_NOT_AVAILABLE = {
    errno.EADDRNOTAVAIL,
    errno.EAFNOSUPPORT,
    getattr(errno, "EPROTONOSUPPORT", -1),
}


FREE = "free"
BUSY = "busy"  # definitely in use (EADDRINUSE; on Windows also exclusive-use denial)
DENIED = "denied"  # not allowed to bind (privileged port): says nothing about use
UNAVAILABLE = "unavailable"  # this address family / address does not exist here

_BUSY_CODES = {errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", -1)}
_WIN_DENIED_AS_BUSY = {getattr(errno, "WSAEACCES", -1)}


def _bind_once(family: int, addr: tuple[object, ...]) -> str:
    """Try to bind; classify the outcome as FREE, BUSY, DENIED or UNAVAILABLE."""
    import socket  # noqa: PLC0415  (lazy: keeps ``import worktreeport`` fast)

    try:
        sock = socket.socket(family, socket.SOCK_STREAM)
    except OSError:
        return UNAVAILABLE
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
        return FREE
    except OSError as exc:
        if exc.errno in _NOT_AVAILABLE:
            return UNAVAILABLE
        if exc.errno in _BUSY_CODES:
            return BUSY
        if sys.platform == "win32" and exc.errno in _WIN_DENIED_AS_BUSY:
            return BUSY  # Windows reports an exclusively held port as "access denied"
        if exc.errno in (errno.EACCES, errno.EPERM):
            return DENIED
        return BUSY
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


def _accepts_connections(family: int, addr: tuple[object, ...]) -> bool:
    """``True`` if something accepts a TCP connection at ``addr`` (a live listener)."""
    import socket  # noqa: PLC0415

    host = str(addr[0])
    if host in ("0.0.0.0", "::"):  # noqa: S104 - "connect to myself", not a bind
        host = "127.0.0.1" if family == socket.AF_INET else "::1"
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.3)
            return sock.connect_ex((host, int(str(addr[1])))) == 0
    except OSError:
        return False


def _bind_dual_wildcard(port: object) -> str:
    import socket  # noqa: PLC0415

    try:
        sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    except OSError:
        return UNAVAILABLE
    try:
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("::", int(str(port)), 0, 0))
        return FREE
    except OSError as exc:
        if exc.errno in _BUSY_CODES or exc.errno in _WIN_DENIED_AS_BUSY:
            return BUSY
        return UNAVAILABLE
    finally:
        sock.close()


def _classify(family: int, addr: tuple[object, ...]) -> str:
    result = _bind_once(family, addr)
    if result != FREE or sys.platform.startswith("linux"):
        return result
    # BSD/macOS and Windows let a specific loopback bind succeed next to a live wildcard
    # listener (``0.0.0.0`` / ``[::]``, e.g. ``vite --host``), so the bind alone would call
    # that port free.  Linux refuses, so it needs no extra check.

    if sys.platform == "win32":
        # Verified on Windows runners: an *exclusive dual-stack wildcard* bind (``[::]``
        # with IPV6_V6ONLY=0) fails while anything listens on the port - IPv4 or IPv6,
        # loopback or wildcard, dual-stack or not - whereas specific/wildcard binds of a
        # single family miss dual-stack servers.  Unlike a connect to a closed port (which
        # Windows retries for ~1s) it is instant.
        return BUSY if _bind_dual_wildcard(addr[1]) == BUSY else result
    return BUSY if _accepts_connections(family, addr) else result


def is_port_free(port: int, host: Optional[str] = None) -> bool:
    """Return ``True`` if ``port`` can be bound right now.

    ``host=None`` checks both loopback addresses (``127.0.0.1`` and, where the
    machine has IPv6, ``::1``) because dev servers bind either.  Pass an
    explicit host (``"0.0.0.0"``, ``"localhost"``...) to check that address.

    This is inherently racy: the answer can change before you bind.
    """
    results = [_classify(f, a) for f, a in _targets(host, port)]
    usable = [r for r in results if r != UNAVAILABLE]
    return bool(usable) and all(r == FREE for r in usable)


def is_port_busy(port: int, host: Optional[str] = None) -> bool:
    """Return ``True`` only if binding ``port`` fails because something is using it.

    Unlike ``not is_port_free(port)``, a *denied* bind (privileged port, no
    permission) is not reported as busy.
    """
    return any(_classify(f, a) == BUSY for f, a in _targets(host, port))
