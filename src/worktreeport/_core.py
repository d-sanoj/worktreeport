"""Public API implementation."""

from __future__ import annotations

import os
import warnings
from collections.abc import Sequence
from typing import NamedTuple, Optional, Union

from . import _git
from ._git import LINKED, MAIN, PLAIN, SUBMODULE, RepoInfo
from ._listeners import find_listeners
from ._ports import (
    choose_port,
    digest,
    first_port,
    port_to_slot,
    slot_to_port,
    validate_range,
)
from ._probe import is_port_free
from .errors import NoFreePortError

PathLike = Union[str, "os.PathLike[str]"]

#: Bump only together with a CHANGELOG entry: it changes every assigned port.
HASH_SCHEME = "worktreeport/1"

_KEYS = ("path", "branch")
_MAINS = ("base", "hash")


class WorktreeCollisionWarning(UserWarning):
    """Two worktrees of one repository were assigned the same port."""


class PortInfo(NamedTuple):
    """Everything :func:`worktree_port_info` knows about one worktree."""

    port: int
    root: str  #: normalized real path of the worktree (what ``key="path"`` hashes)
    kind: str  #: ``"main"``, ``"linked"``, ``"submodule"``, ``"bare"`` or ``"plain"``
    branch: Optional[str]  #: current branch, ``None`` if detached/unknown
    key: str  #: what was actually hashed: ``"path"``, ``"branch"`` or ``"main"``
    named: dict[str, int]  #: ports for the requested ``names`` (empty if none were requested)


class WorktreeEntry(NamedTuple):
    """One worktree of a repository together with its assigned port."""

    path: str  #: path exactly as ``git worktree list`` prints it
    port: int
    kind: str  #: ``"main"``, ``"linked"``, ``"submodule"`` or ``"plain"``
    branch: Optional[str]  #: ``None`` when HEAD is detached
    head: Optional[str]  #: commit id of HEAD (``None`` if unborn/unknown)
    locked: bool
    prunable: bool  #: directory is gone; ``git worktree prune`` would remove it
    current: bool  #: this is the worktree that ``path``/cwd belongs to
    collides_with: tuple[str, ...] = ()  #: paths of other worktrees with the same port


# ---------------------------------------------------------------- resolution

_CACHE: dict[tuple[str, bool], RepoInfo] = {}
_CACHE_MAX = 256


def clear_cache() -> None:
    """Forget cached git lookups (only needed if a directory is moved or re-initialised)."""
    _CACHE.clear()


def _start_dir(path: Optional[PathLike]) -> str:
    start = os.path.abspath(os.fspath(path) if path is not None else os.getcwd())
    if os.path.isfile(start):
        start = os.path.dirname(start)
    if not os.path.isdir(start):
        raise FileNotFoundError(f"no such directory: {start!r}")
    return start


def _resolve(start: str, use_git: bool, require_git: bool, cache: bool) -> RepoInfo:
    ck = (start, use_git)
    if cache:
        hit = _CACHE.get(ck)
        # Cheap staleness guard: the git dir we remembered must still exist.
        if hit is not None and hit.git_dir is not None and os.path.exists(hit.git_dir):
            return hit
    info = _git.resolve(start, use_git=use_git, require_git=require_git)
    if cache and info.kind != PLAIN:  # never pin "not a repo": `git init` may follow
        if len(_CACHE) >= _CACHE_MAX:
            _CACHE.clear()
        _CACHE[ck] = info
    return info


def _check_options(key: str, main: str) -> None:
    if key not in _KEYS:
        raise ValueError(f"key must be one of {_KEYS}, got {key!r}")
    if main not in _MAINS:
        raise ValueError(f"main must be one of {_MAINS}, got {main!r}")


def _assign(
    kind: str,
    identity_path: str,
    branch: Optional[str],
    base_port: int,
    span: int,
    key: str,
    salt: str,
    skip_unsafe: bool,
    main: str,
    name: Optional[str] = None,
    attempt: int = 0,
) -> tuple[int, str]:
    """Core rule.  Returns ``(port, what_was_hashed)``.

    ``name``/``attempt`` derive additional ports for the same worktree: they
    extend the hash input only, so unnamed ports are unaffected by them.
    """
    if name is None and kind == MAIN and main == "base":
        return first_port(base_port, span, skip_unsafe), "main"
    use_branch = key == "branch" and branch is not None and kind in (MAIN, LINKED, SUBMODULE)
    what = "branch" if use_branch else "path"
    parts = [HASH_SCHEME, salt, what, branch if use_branch and branch else identity_path]
    if name is not None:
        parts += ["name", name]
        if attempt:
            parts.append(str(attempt))
    h = digest(*parts)
    port = choose_port(base_port, span, skip_unsafe, h=h, reserve_first=(main == "base"))
    return port, what


_MAX_ATTEMPTS = 256


def _check_names(names: Sequence[str]) -> list[str]:
    seen: list[str] = []
    for n in names:
        if not isinstance(n, str) or not n or "\0" in n:
            raise ValueError(f"port names must be non-empty strings without NUL, got {n!r}")
        if n not in seen:
            seen.append(n)
    return seen


def _named_ports(
    names: Sequence[str],
    default_port: int,
    kind: str,
    identity_path: str,
    branch: Optional[str],
    base_port: int,
    span: int,
    key: str,
    salt: str,
    skip_unsafe: bool,
    main: str,
) -> dict[str, int]:
    """Distinct ports for ``names``, all different from ``default_port`` and each other.

    Names are processed in sorted order; each hashes to a port and is re-hashed
    (``attempt`` 1, 2, ...) while it clashes with an already-taken port, so the
    result is deterministic and mutually unique for a given *set* of names.
    A single name's port does not depend on names you did not pass.
    """
    taken = {default_port}
    out: dict[str, int] = {}
    for name in sorted(_check_names(names)):
        for attempt in range(_MAX_ATTEMPTS):
            port, _ = _assign(
                kind, identity_path, branch, base_port, span, key, salt, skip_unsafe, main,
                name, attempt,
            )  # fmt: skip
            if port not in taken:
                break
        else:
            raise ValueError(
                f"span={span} is too small to give worktree ports to {len(names)} name(s) "
                "plus the default port; raise span"
            )
        taken.add(port)
        out[name] = port
    return out


# ----------------------------------------------------------------- public API


def _port_info(
    base_port: int,
    span: int,
    path: Optional[PathLike],
    key: str,
    salt: str,
    skip_unsafe: bool,
    main: str,
    require_git: bool,
    use_git: bool,
    cache: bool,
    read_branch: bool,
    names: Sequence[str] = (),
) -> PortInfo:
    _check_options(key, main)
    validate_range(base_port, span, skip_unsafe)
    info = _resolve(_start_dir(path), use_git, require_git, cache)
    branch = None
    if read_branch or key == "branch":
        branch = _git.read_head(info.git_dir)[0]
    port, what = _assign(
        info.kind, info.root, branch, base_port, span, key, salt, skip_unsafe, main
    )
    named = (
        _named_ports(
            names, port, info.kind, info.root, branch, base_port, span, key, salt, skip_unsafe, main
        )
        if names
        else {}
    )
    return PortInfo(port, info.root, info.kind, branch, what, named)


def worktree_port_info(
    base_port: int = 8000,
    *,
    span: int = 1000,
    path: Optional[PathLike] = None,
    key: str = "path",
    salt: str = "",
    skip_unsafe: bool = True,
    main: str = "base",
    require_git: bool = False,
    use_git: bool = True,
    cache: bool = True,
    names: Sequence[str] = (),
) -> PortInfo:
    """Like :func:`get_worktree_port` but also report how the port was derived.

    ``names`` additionally fills :attr:`PortInfo.named` (see :func:`get_worktree_ports`).
    """
    return _port_info(
        base_port,
        span,
        path,
        key,
        salt,
        skip_unsafe,
        main,
        require_git,
        use_git,
        cache,
        True,
        names,
    )


def get_worktree_port(
    base_port: int = 8000,
    *,
    span: int = 1000,
    path: Optional[PathLike] = None,
    name: Optional[str] = None,
    key: str = "path",
    salt: str = "",
    skip_unsafe: bool = True,
    main: str = "base",
    require_git: bool = False,
    use_git: bool = True,
    cache: bool = True,
) -> int:
    """Return the stable port for the git worktree containing ``path`` (default: cwd).

    The same worktree always gets the same port, on every run and every machine
    that has it at the same path.  The result lies in
    ``base_port .. base_port + span - 1``.

    :param base_port: lowest port of the range (1..65535).
    :param span: number of ports in the range.  ``base_port + span - 1`` must
        not exceed 65535.
    :param path: any file or directory inside the worktree; default: the
        current directory.
    :param name: ask for an additional, *named* port of the same worktree (e.g.
        ``"api"`` next to the default web port).  It is deterministic and never
        equals the worktree's default port; for several names that must not
        clash with each other use :func:`get_worktree_ports`.  Named ports are
        always hashed - the main checkout's ``name="api"`` is not ``base_port``.
    :param key: ``"path"`` hashes the worktree's real path (stable for the
        life of the directory).  ``"branch"`` hashes the checked-out branch
        name instead (the port follows the branch, but changes when you
        switch branches; detached HEAD falls back to the path).
    :param salt: extra string mixed into the hash; change it to re-roll all
        non-main ports (e.g. to resolve a collision, or to separate projects
        that share a base port).
    :param skip_unsafe: never return a port that browsers block
        (``ERR_UNSAFE_PORT``, e.g. 5060, 6000, 6665-6669).
    :param main: ``"base"`` (default): the main checkout always gets the first
        usable port of the range, and linked worktrees are hashed into the
        rest, so they can never collide with it.  ``"hash"``: treat the main
        checkout like any other worktree (use this when you work with several
        *clones* of one repo, which are all "main" checkouts).
    :param require_git: raise :class:`NotAGitRepoError` instead of falling
        back to hashing the directory path when ``path`` is not in a repo.
    :param use_git: ``False`` never runs ``git``; the ``.git`` files are parsed instead.
    :param cache: reuse the git lookup for the same ``path`` (see
        :func:`clear_cache`).
    :raises ValueError: invalid ``base_port``/``span``/``key``/``main`` or
        a range that exceeds 65535 / consists only of blocked ports.
    :raises FileNotFoundError: ``path`` does not exist.
    """
    if name is not None:
        return _port_info(
            base_port, span, path, key, salt, skip_unsafe, main, require_git, use_git, cache,
            False, [name],
        ).named[name]  # fmt: skip
    return _port_info(
        base_port, span, path, key, salt, skip_unsafe, main, require_git, use_git, cache, False
    ).port


def get_worktree_ports(
    names: Sequence[str],
    base_port: int = 8000,
    *,
    span: int = 1000,
    path: Optional[PathLike] = None,
    key: str = "path",
    salt: str = "",
    skip_unsafe: bool = True,
    main: str = "base",
    require_git: bool = False,
    use_git: bool = True,
    cache: bool = True,
) -> dict[str, int]:
    """Ports for several named services of one worktree, guaranteed distinct.

    Returns ``{name: port}``.  Every port is deterministic, lies in the range,
    and differs from the worktree's default port (:func:`get_worktree_port`) and
    from every other name in ``names``.  If two names hash to the same port,
    the alphabetically later one is deterministically re-hashed, so the
    mapping depends on the *set* of names - always pass the same set.

    Uniqueness is guaranteed *within* a worktree only.  Across worktrees the
    usual birthday-problem math applies, with ``len(names) + 1`` ports per
    worktree: raise ``span`` for many services.
    """
    return _port_info(
        base_port, span, path, key, salt, skip_unsafe, main, require_git, use_git, cache,
        False, names,
    ).named  # fmt: skip


class WorktreeStatus(NamedTuple):
    """One worktree, its port, and whether something is listening on it."""

    path: str
    branch: str  #: branch name, or ``"detached"`` (``"(none)"`` for an unborn HEAD)
    port: int
    is_main: bool
    listening: bool
    pid: Optional[int]  #: listener's pid; ``None`` if idle or not visible to you
    process: Optional[str]  #: listener's process name
    cmdline: Optional[str]  #: listener's full command line (where the OS exposes it)
    collision: bool  #: another worktree of this repo shares this port
    current: bool  #: the worktree ``path``/cwd belongs to
    kind: str  #: ``"main"``, ``"linked"``, ``"submodule"`` or ``"plain"``
    collides_with: tuple[str, ...]


def worktree_status(
    base_port: int = 8000,
    *,
    span: int = 1000,
    path: Optional[PathLike] = None,
    key: str = "path",
    salt: str = "",
    skip_unsafe: bool = True,
    main: str = "base",
    require_git: bool = False,
    use_git: bool = True,
) -> list[WorktreeStatus]:
    """Every worktree of the repository with its port and live listener (read-only).

    Combines :func:`list_worktree_ports` with a look at which process listens
    on each port.  Nothing is signalled or killed.  ``pid``/``process`` are
    ``None`` when the port is idle, or busy but owned by a process you are not
    allowed to inspect (``listening`` is still ``True`` then).  The answer is a
    point-in-time snapshot.
    """
    entries = list_worktree_ports(
        base_port,
        span=span,
        path=path,
        key=key,
        salt=salt,
        skip_unsafe=skip_unsafe,
        main=main,
        require_git=require_git,
        use_git=use_git,
        warn=False,
    )
    live = find_listeners({e.port for e in entries})
    out: list[WorktreeStatus] = []
    for e in entries:
        lst = live.get(e.port)
        out.append(
            WorktreeStatus(
                path=e.path,
                branch=e.branch or ("detached" if e.head else "(none)"),
                port=e.port,
                is_main=e.kind == MAIN,
                listening=lst is not None,
                pid=lst.pid if lst else None,
                process=lst.name if lst else None,
                cmdline=lst.cmdline if lst else None,
                collision=bool(e.collides_with),
                current=e.current,
                kind=e.kind,
                collides_with=e.collides_with,
            )
        )
    return out


def list_worktree_ports(
    base_port: int = 8000,
    *,
    span: int = 1000,
    path: Optional[PathLike] = None,
    key: str = "path",
    salt: str = "",
    skip_unsafe: bool = True,
    main: str = "base",
    require_git: bool = False,
    use_git: bool = True,
    warn: bool = True,
) -> list[WorktreeEntry]:
    """Every worktree of the repository containing ``path`` with its port.

    Uses ``git worktree list --porcelain`` (or the ``.git/worktrees`` files when
    git is unavailable).  Each entry's port equals what
    ``get_worktree_port(path=entry.path, ...)`` returns.  Entries whose ports
    collide list each other in :attr:`WorktreeEntry.collides_with`, and a
    :class:`WorktreeCollisionWarning` is emitted unless ``warn=False``.
    Re-roll with a different ``salt``.  The bare repository itself, if any,
    is not listed (it has no working directory).
    """
    _check_options(key, main)
    validate_range(base_port, span, skip_unsafe)
    start = _start_dir(path)
    info = _resolve(start, use_git, require_git, cache=False)
    if info.kind == PLAIN:
        port, _ = _assign(PLAIN, info.root, None, base_port, span, key, salt, skip_unsafe, main)
        return [WorktreeEntry(start, port, PLAIN, None, None, False, False, True)]

    records = _git.list_records(info, use_git=use_git)
    submodule = info.common_dir is not None and _git.in_modules_dir(info.common_dir)
    entries: list[WorktreeEntry] = []
    ports: dict[int, list[str]] = {}
    drafts: list[tuple[_git.WorktreeRecord, str, int]] = []
    for index, rec in enumerate(records):
        if rec.bare:
            continue
        kind = (SUBMODULE if submodule else MAIN) if index == 0 else LINKED
        port, _ = _assign(
            kind,
            _git.normalize_path(rec.path),
            rec.branch,
            base_port,
            span,
            key,
            salt,
            skip_unsafe,
            main,
        )
        drafts.append((rec, kind, port))
        ports.setdefault(port, []).append(rec.path)
    for rec, kind, port in drafts:
        entries.append(
            WorktreeEntry(
                path=rec.path,
                port=port,
                kind=kind,
                branch=rec.branch,
                head=rec.head,
                locked=rec.locked,
                prunable=rec.prunable,
                current=_git.normalize_path(rec.path) == info.root,
                collides_with=tuple(p for p in ports[port] if p != rec.path),
            )
        )
    if warn:
        for port, paths in sorted(ports.items()):
            if len(paths) > 1:
                warnings.warn(
                    f"port {port} is assigned to {len(paths)} worktrees ({', '.join(paths)}); "
                    "pass a different salt= to re-roll",
                    WorktreeCollisionWarning,
                    stacklevel=2,
                )
    return entries


def find_free_port(
    base_port: int = 8000,
    *,
    span: int = 1000,
    path: Optional[PathLike] = None,
    key: str = "path",
    salt: str = "",
    skip_unsafe: bool = True,
    main: str = "base",
    require_git: bool = False,
    use_git: bool = True,
    cache: bool = True,
    host: Optional[str] = None,
) -> int:
    """Like :func:`get_worktree_port`, but skip ports that are in use right now.

    Starts at the deterministic port; if something is already listening there,
    probes the following ports of the range (wrapping around) and returns the
    first free one.

    .. warning::
       **This breaks determinism**: the answer depends on what else is running.
       Use it for "just start my server" convenience, not for anything that
       must agree between processes (proxy configs, OAuth redirect URIs).  It
       is also racy: another process may grab the port before you bind it.

    Linked worktrees never probe onto the main checkout's reserved port.

    :param host: address to test; default checks ``127.0.0.1`` and ``::1``.
    :raises NoFreePortError: every candidate port is busy.
    """
    _check_options(key, main)
    slots = validate_range(base_port, span, skip_unsafe)
    pinfo = _port_info(
        base_port, span, path, key, salt, skip_unsafe, main, require_git, use_git, cache, False
    )
    start_slot = port_to_slot(base_port, pinfo.port, skip_unsafe)
    lo = 1 if (main == "base" and pinfo.kind != MAIN and slots > 1) else 0
    ring = slots - lo
    for step in range(ring):
        slot = lo + (start_slot - lo + step) % ring
        candidate = slot_to_port(base_port, span, slot, skip_unsafe)
        if is_port_free(candidate, host):
            return candidate
    raise NoFreePortError(
        f"no free port in {base_port}..{base_port + span - 1} "
        f"(tried {ring} ports, host={host or 'loopback'})"
    )


__all__ = [
    "PortInfo",
    "WorktreeCollisionWarning",
    "WorktreeEntry",
    "WorktreeStatus",
    "clear_cache",
    "find_free_port",
    "get_worktree_port",
    "get_worktree_ports",
    "is_port_free",
    "list_worktree_ports",
    "worktree_port_info",
    "worktree_status",
]
