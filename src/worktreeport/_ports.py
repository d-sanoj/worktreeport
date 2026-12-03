"""Pure port arithmetic: validation, the unsafe-port table and hash -> port mapping.

Nothing in this module touches the filesystem, git or the network.
"""

from __future__ import annotations

import hashlib
from bisect import bisect_left, bisect_right

MAX_PORT = 65535

#: Ports that browsers refuse to talk to ("bad ports" in the WHATWG Fetch
#: standard, https://fetch.spec.whatwg.org/#port-blocking).  Chrome and Firefox
#: show ``ERR_UNSAFE_PORT`` / "address restricted" for these, so a dev server on
#: one of them looks "broken" even though it is running.  ``0`` is included
#: because it is not a usable listening port.
# fmt: off
UNSAFE_PORTS: tuple[int, ...] = (
    0, 1, 7, 9, 11, 13, 15, 17, 19, 20, 21, 22, 23, 25, 37, 42, 43, 53, 69, 77,
    79, 87, 95, 101, 102, 103, 104, 109, 110, 111, 113, 115, 117, 119, 123, 135,
    137, 139, 143, 161, 179, 389, 427, 465, 512, 513, 514, 515, 526, 530, 531,
    532, 540, 548, 554, 556, 563, 587, 601, 636, 989, 990, 993, 995, 1719, 1720,
    1723, 2049, 3659, 4045, 4190, 5060, 5061, 6000, 6566, 6665, 6666, 6667, 6668,
    6669, 6679, 6697, 10080,
)
# fmt: on

_UNSAFE_SORTED = tuple(sorted(UNSAFE_PORTS))
_UNSAFE_SET = frozenset(UNSAFE_PORTS)


def is_unsafe_port(port: int) -> bool:
    """Return ``True`` if browsers block ``port`` (WHATWG Fetch "bad ports")."""
    return port in _UNSAFE_SET


def validate_range(base_port: int, span: int, skip_unsafe: bool) -> int:
    """Validate ``(base_port, span)`` and return the number of usable slots.

    Raises :class:`ValueError` with an actionable message when the range is
    malformed, leaves the valid port space, or contains only unsafe ports.
    """
    if isinstance(base_port, bool) or not isinstance(base_port, int):
        raise ValueError(f"base_port must be an int, got {type(base_port).__name__}")
    if isinstance(span, bool) or not isinstance(span, int):
        raise ValueError(f"span must be an int, got {type(span).__name__}")
    if not 1 <= base_port <= MAX_PORT:
        raise ValueError(f"base_port must be between 1 and {MAX_PORT}, got {base_port}")
    if span < 1:
        raise ValueError(f"span must be at least 1, got {span}")
    last = base_port + span - 1
    if last > MAX_PORT:
        raise ValueError(
            f"base_port + span - 1 = {last} exceeds {MAX_PORT}; "
            f"lower base_port (max {MAX_PORT - span + 1} for span={span}) "
            f"or span (max {MAX_PORT - base_port + 1} for base_port={base_port})"
        )
    if not skip_unsafe:
        return span
    slots = span - (bisect_right(_UNSAFE_SORTED, last) - bisect_left(_UNSAFE_SORTED, base_port))
    if slots < 1:
        raise ValueError(
            f"every port in {base_port}..{last} is blocked by browsers "
            "(skip_unsafe=True); choose another range or pass skip_unsafe=False"
        )
    return slots


def slot_to_port(base_port: int, span: int, slot: int, skip_unsafe: bool) -> int:
    """Map ``slot`` (``0 <= slot < usable slots``) to the port it denotes.

    Slots are the ports of ``base_port .. base_port + span - 1`` with unsafe
    ports removed (when ``skip_unsafe``), counted from zero.  The mapping is
    O(number of unsafe ports in range), at most 83 steps.
    """
    port = base_port + slot
    if not skip_unsafe:
        return port
    for bad in _UNSAFE_SORTED:
        if bad < base_port:
            continue
        if bad > port:
            break
        port += 1
    return port


def port_to_slot(base_port: int, port: int, skip_unsafe: bool) -> int:
    """Inverse of :func:`slot_to_port` for a port that is usable."""
    slot = port - base_port
    if skip_unsafe:
        slot -= bisect_right(_UNSAFE_SORTED, port) - bisect_left(_UNSAFE_SORTED, base_port)
    return slot


def digest(*parts: str) -> int:
    """Stable 64-bit integer from ``parts`` using SHA-256 (never ``hash()``).

    Parts are joined with NUL bytes, which cannot appear in paths or ref names,
    so ``("a", "bc")`` and ``("ab", "c")`` never collide by construction.
    Encoding uses ``surrogateescape`` so undecodable file names still hash.
    """
    payload = "\0".join(parts).encode("utf-8", "surrogateescape")
    return int.from_bytes(hashlib.sha256(payload).digest()[:8], "big")


def choose_port(
    base_port: int,
    span: int,
    skip_unsafe: bool,
    *,
    h: int,
    reserve_first: bool,
) -> int:
    """Pick a port for hash value ``h``.

    With ``reserve_first`` the first usable slot (``base_port``, or the first
    safe port above it) is never returned unless it is the only slot - it is
    kept for the main checkout, so linked worktrees can never collide with it.
    """
    slots = validate_range(base_port, span, skip_unsafe)
    slot = 1 + h % (slots - 1) if reserve_first and slots > 1 else h % slots
    return slot_to_port(base_port, span, slot, skip_unsafe)


def first_port(base_port: int, span: int, skip_unsafe: bool) -> int:
    """The port given to the main checkout under the default ``main="base"`` rule."""
    validate_range(base_port, span, skip_unsafe)
    return slot_to_port(base_port, span, 0, skip_unsafe)


def collision_probability(n: int, slots: int) -> float:
    """Probability that at least two of ``n`` independent uniform picks share a slot."""
    if n <= 1:
        return 0.0
    if n > slots:
        return 1.0
    p_unique = 1.0
    for i in range(n):
        p_unique *= (slots - i) / slots
    return 1.0 - p_unique
