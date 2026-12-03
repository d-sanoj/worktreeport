"""Stop the servers listening on a worktree's ports - carefully.

Safety model (``only_owned=True``, the default)
-----------------------------------------------
A listener is only stopped if **all** of these hold:

1. it is owned by the current user,
2. its working directory - or the working directory of one of its ancestor
   processes that you also own - is inside that worktree's root, and
3. it is not protected: PID 0/1 (and 4 on Windows), this process, and every
   ancestor of this process (your shell, your terminal) are never touched.

Anything else listening on the port is reported as ``skipped_foreign`` and left
alone.  The same rules apply to every extra process that is stopped with it.

What gets stopped
-----------------
The listener, its descendants (workers), and the other members of the
listener's process group that pass the same checks (the supervisor of a
reload-style server such as ``nodemon``, ``flask --debug`` or ``uvicorn
--reload``; ``npm run dev`` and its shell).  Process groups do not exist on
Windows, so there only the listener and its descendants are stopped.  A
process group is never expanded if it is also the group of this process or of
one of its ancestors.

How
---
``SIGTERM`` (Windows: ``taskkill`` without ``/F``) to all targets, wait up to
``timeout`` seconds, then - if ``force`` - ``SIGKILL`` (``taskkill /F /T``) the
survivors.  Processes that ignore the request and are not forced are reported
as ``survived``.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import NamedTuple, Optional

from . import _procs
from ._core import (
    PathLike,
    _named_ports,
    _port_info,
    list_worktree_ports,
)
from ._git import normalize_path
from ._listeners import Listener, find_listeners

TERMINATED = "terminated"  #: exited after the polite request
KILLED = "killed"  #: had to be force-killed
WOULD_STOP = "would_stop"  #: dry run: this process would be stopped
SKIPPED_FOREIGN = "skipped_foreign"  #: not yours / not in this worktree: left alone
SKIPPED_PROTECTED = "skipped_protected"  #: PID 1, this process or one of its ancestors
SURVIVED = "survived"  #: still running (``force=False``)
FAILED = "failed"  #: could not be signalled, or ignored even a force kill


class StoppedProcess(NamedTuple):
    """What happened to one process found on a worktree's port."""

    pid: Optional[int]  #: ``None`` when the owner of the port is not visible to you
    port: int
    name: Optional[str]
    cmdline: Optional[str]
    outcome: str  #: one of the ``TERMINATED``... constants above
    worktree: str  #: root of the worktree whose port this was
    role: str  #: ``"listener"`` or ``"related"`` (supervisor / worker stopped along with it)
    detail: Optional[str] = None  #: human readable reason or error


def _protected_pids(table: dict[int, _procs.ProcRow]) -> tuple[set[int], set[int]]:
    """``(pids, pgids)`` that must never be signalled: us and all our ancestors."""
    pids = {0, 1, os.getpid(), os.getppid()}
    if os.name != "posix":
        pids.add(4)  # Windows "System"
    pgids: set[int] = set()
    cur = os.getpid()
    for _ in range(64):
        row = table.get(cur)
        if row is None:
            break
        pids.add(cur)
        if row.pgid is not None:
            pgids.add(row.pgid)
        if row.ppid <= 1 or row.ppid == cur:
            break
        cur = row.ppid
        pids.add(cur)
    pgids.discard(0)
    pgids.discard(1)
    return pids, pgids


def _inside(directory: Optional[str], roots: Sequence[str]) -> Optional[str]:
    """The root that contains ``directory`` (or ``None``)."""
    if not directory:
        return None
    here = normalize_path(directory)
    for root in roots:
        if here == root or here.startswith(root.rstrip("/") + "/"):
            return root
    return None


def _ancestors(pid: int, table: dict[int, _procs.ProcRow]) -> list[int]:
    chain: list[int] = []
    cur = pid
    for _ in range(64):
        row = table.get(cur)
        if row is None or row.ppid <= 1 or row.ppid == cur or row.ppid in chain:
            break
        chain.append(row.ppid)
        cur = row.ppid
    return chain


def _verified_root(
    pid: int, roots: Sequence[str], table: dict[int, _procs.ProcRow]
) -> tuple[Optional[str], Optional[str]]:
    """``(root, reason_if_rejected)`` for the ``only_owned`` rules 1 and 2."""
    owned = _procs.owned_by_me(pid)
    if owned is None:
        return None, "cannot determine who owns this process"
    if not owned:
        return None, "owned by another user"
    root = _inside(_procs.cwd_of(pid), roots)
    if root is not None:
        return root, None
    for anc in _ancestors(pid, table):
        if _procs.owned_by_me(anc) is True:
            root = _inside(_procs.cwd_of(anc), roots)
            if root is not None:
                return root, None
    cwd = _procs.cwd_of(pid)
    if cwd is None:
        return None, "cannot determine its working directory"
    return None, f"working directory {cwd} is outside the worktree"


def _children_of(pid: int, table: dict[int, _procs.ProcRow]) -> list[int]:
    kids: dict[int, list[int]] = {}
    for row in table.values():
        kids.setdefault(row.ppid, []).append(row.pid)
    out: list[int] = []
    stack = list(kids.get(pid, []))
    while stack:
        cur = stack.pop()
        if cur in out or cur == pid:
            continue
        out.append(cur)
        stack.extend(kids.get(cur, []))
    return sorted(out)


def _row(
    pid: Optional[int],
    port: int,
    outcome: str,
    root: str,
    role: str,
    detail: Optional[str] = None,
    info: Optional[tuple[Optional[str], Optional[str]]] = None,
) -> StoppedProcess:
    name, cmd = info if info else (_procs.describe(pid) if pid else (None, None))
    return StoppedProcess(pid, port, name, cmd, outcome, root, role, detail)


def _stop_ports(
    wanted: dict[int, list[str]],
    *,
    timeout: float,
    force: bool,
    dry_run: bool,
    only_owned: bool,
) -> list[StoppedProcess]:
    live = find_listeners(wanted)
    if not live:
        return []
    table = _procs.snapshot()
    protected, protected_pgids = _protected_pids(table)
    results: list[StoppedProcess] = []
    plan: list[
        tuple[int, str, int, list[int], dict[int, str]]
    ] = []  # port, root, listener, targets
    seen_pids: set[int] = set()
    for port in sorted(live):
        lst: Listener = live[port]
        roots = wanted[port]
        if lst.pid is None:
            results.append(
                StoppedProcess(
                    None,
                    port,
                    None,
                    None,
                    SKIPPED_FOREIGN,
                    roots[0],
                    "listener",
                    "the process using this port is not visible to you",
                )
            )
            continue
        info = (lst.name, lst.cmdline)
        if lst.pid in protected:
            results.append(
                _row(
                    lst.pid,
                    port,
                    SKIPPED_PROTECTED,
                    roots[0],
                    "listener",
                    "this process or one of its ancestors",
                    info,
                )
            )
            continue
        root = roots[0]
        if only_owned:
            found, reason = _verified_root(lst.pid, roots, table)
            if found is None:
                results.append(_row(lst.pid, port, SKIPPED_FOREIGN, root, "listener", reason, info))
                continue
            root = found
        if lst.pid in seen_pids:
            continue
        targets, notes = _expand_targets(
            lst.pid, roots, table, protected, protected_pgids, only_owned
        )
        seen_pids.update(targets)
        plan.append((port, root, lst.pid, targets, notes))

    for port, root, listener, targets, notes in plan:
        for pid in targets:
            role = "listener" if pid == listener else "related"
            if dry_run:
                results.append(_row(pid, port, WOULD_STOP, root, role, notes.get(pid)))
        for pid, why in notes.items():
            if pid not in targets and pid not in protected:
                results.append(_row(pid, port, SKIPPED_FOREIGN, root, "related", why))
    if dry_run:
        return results

    for port, root, listener, targets, _notes in plan:
        results.extend(_execute(port, root, listener, targets, timeout, force))
    # A supervisor may have respawned something: tell the caller the port is still taken.
    stopped_ports = {r.port for r in results if r.outcome in (TERMINATED, KILLED)}
    if stopped_ports:
        again = find_listeners(stopped_ports)
        for i, r in enumerate(results):
            if r.role == "listener" and r.outcome in (TERMINATED, KILLED) and r.port in again:
                other = again[r.port].pid
                results[i] = r._replace(detail=f"port {r.port} is in use again (pid {other})")
    return results


def _expand_targets(
    listener: int,
    roots: Sequence[str],
    table: dict[int, _procs.ProcRow],
    protected: set[int],
    protected_pgids: set[int],
    only_owned: bool,
) -> tuple[list[int], dict[int, str]]:
    """Listener + descendants + same-group supervisors, filtered by the safety rules.

    Returns ``(targets in signalling order, {pid: reason it was excluded or noted})``.
    """
    notes: dict[int, str] = {}
    descendants = _children_of(listener, table)
    group: list[int] = []
    row = table.get(listener)
    if row is not None and row.pgid is not None and row.pgid > 1:
        if row.pgid in protected_pgids:
            notes[row.pgid] = "process group shared with this process: not expanded"
        else:
            group = [r.pid for r in table.values() if r.pgid == row.pgid]

    supervisors: list[int] = []
    for pid in group:
        if pid in (listener, *descendants):
            continue
        if pid in protected:
            notes[pid] = "protected (this process or one of its ancestors)"
            continue
        if only_owned:
            root, reason = _verified_root(pid, roots, table)
            if root is None:
                notes[pid] = reason or "not verified"
                continue
        supervisors.append(pid)
    kids: list[int] = []
    for pid in descendants:
        if pid in protected:
            notes[pid] = "protected (this process or one of its ancestors)"
        elif only_owned and _procs.owned_by_me(pid) is not True:
            notes[pid] = "owned by another user"
        else:
            kids.append(pid)
    # Supervisors that are ancestors of the listener first (outermost first), so a
    # restarter cannot respawn the server between our signals; workers last.
    chain = _ancestors(listener, table)
    supervisors.sort(key=lambda p: -chain.index(p) if p in chain else 1)
    return [*supervisors, listener, *kids], notes


def _execute(
    port: int, root: str, listener: int, targets: list[int], timeout: float, force: bool
) -> list[StoppedProcess]:
    infos = {pid: _procs.describe(pid) for pid in targets}
    errors: dict[int, str] = {}
    for pid in targets:
        err = _procs.send_terminate(pid)
        if err:
            errors[pid] = err
    # Do not sit out the timeout for processes that refused the request outright
    # (permission denied, or Windows console processes that only accept /F).
    waiting = [p for p in targets if p not in errors]
    survivors = _procs.wait_gone(waiting, timeout)
    survivors += [p for p in targets if p in errors and _procs.is_alive(p)]
    forced: set[int] = set()
    if survivors and force:
        for pid in survivors:
            err = _procs.send_kill(pid)
            if err:
                errors[pid] = err
            else:
                errors.pop(pid, None)  # the polite request failed but the force succeeded
            forced.add(pid)
        survivors = _procs.wait_gone([p for p in survivors if p not in errors], 5.0) + [
            p for p in survivors if p in errors and _procs.is_alive(p)
        ]
    out: list[StoppedProcess] = []
    for pid in targets:
        role = "listener" if pid == listener else "related"
        if pid in survivors:
            if pid in errors:
                outcome, detail = FAILED, errors[pid]
            elif force:
                outcome, detail = FAILED, "still running after a force kill"
            else:
                outcome, detail = SURVIVED, f"still running after {timeout:g}s (use force)"
        elif pid in forced:
            outcome, detail = KILLED, "did not exit after the polite request"
        else:
            outcome, detail = TERMINATED, None
        out.append(_row(pid, port, outcome, root, role, detail, infos[pid]))
    return out


# ------------------------------------------------------------------ public API


def stop_worktree_port(
    path: Optional[PathLike] = None,
    *,
    base_port: int = 8000,
    span: int = 1000,
    name: Optional[str] = None,
    key: str = "path",
    salt: str = "",
    skip_unsafe: bool = True,
    main: str = "base",
    require_git: bool = False,
    use_git: bool = True,
    timeout: float = 5.0,
    force: bool = True,
    dry_run: bool = False,
    only_owned: bool = True,
) -> list[StoppedProcess]:
    """Stop whatever is listening on this worktree's port (or its named port).

    Returns one :class:`StoppedProcess` per process examined; an empty list if
    nothing is listening (never an error).  See the module docstring for the
    safety rules and for how reload-style parent/child servers are handled.

    :param path: any directory in the worktree (default: cwd).
    :param name: stop the named port ``name`` instead of the default port.
    :param timeout: seconds to wait for a graceful exit.
    :param force: ``SIGKILL`` / ``taskkill /F`` whatever is still alive after ``timeout``.
    :param dry_run: report what *would* be stopped (outcome ``would_stop``) and signal nothing.
    :param only_owned: only touch processes owned by you whose working directory (or an
        ancestor's) is inside the worktree. ``False`` also tries processes elsewhere;
        PID 1, this process and its ancestors stay protected regardless.
    """
    info = _port_info(
        base_port,
        span,
        path,
        key,
        salt,
        skip_unsafe,
        main,
        require_git,
        use_git,
        True,
        False,
        [name] if name is not None else (),
    )
    port = info.named[name] if name is not None else info.port
    return _stop_ports(
        {port: [info.root]}, timeout=timeout, force=force, dry_run=dry_run, only_owned=only_owned
    )


def stop_all_worktree_ports(
    path: Optional[PathLike] = None,
    *,
    base_port: int = 8000,
    span: int = 1000,
    names: Sequence[str] = (),
    key: str = "path",
    salt: str = "",
    skip_unsafe: bool = True,
    main: str = "base",
    require_git: bool = False,
    use_git: bool = True,
    timeout: float = 5.0,
    force: bool = True,
    dry_run: bool = False,
    only_owned: bool = True,
) -> list[StoppedProcess]:
    """:func:`stop_worktree_port` for every worktree of the repository.

    ``names`` additionally stops each worktree's named ports.  With
    ``only_owned`` a listener must belong to the worktree whose port it holds;
    if two worktrees share a port, a process from either one qualifies.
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
    wanted: dict[int, list[str]] = {}
    for e in entries:
        root = normalize_path(e.path)
        wanted.setdefault(e.port, []).append(root)
        if names:
            named = _named_ports(
                names, e.port, e.kind, root, e.branch, base_port, span, key, salt, skip_unsafe, main
            )
            for port in named.values():
                wanted.setdefault(port, []).append(root)
    return _stop_ports(wanted, timeout=timeout, force=force, dry_run=dry_run, only_owned=only_owned)
