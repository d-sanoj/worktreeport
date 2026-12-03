"""Read-only detection of which process is listening on which TCP port.

Nothing here ever signals or kills a process.  Strategy per platform:

* Linux: ``/proc/net/tcp{,6}`` for LISTEN sockets, then ``/proc/<pid>/fd`` to map
  socket inodes to processes (only processes you may inspect are visible).
* macOS / BSD: ``lsof -nP -iTCP -sTCP:LISTEN -F pcn``.
* Windows: ``netstat -ano -p TCP`` and ``tasklist``.
* Anything else, or when the tool is missing: a bind probe.  A busy port is
  reported as listening with an unknown pid.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterable
from typing import NamedTuple, Optional

from ._probe import is_port_free


class Listener(NamedTuple):
    """A process (or at least a fact) listening on a TCP port."""

    pid: Optional[int]  #: ``None`` if the owner cannot be determined (permissions, no tool)
    name: Optional[str]  #: short process name, e.g. ``"uvicorn"`` or ``"node"``
    cmdline: Optional[str]  #: full command line when available


_UNKNOWN = Listener(None, None, None)


def _run(args: list[str]) -> Optional[str]:
    try:
        proc = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 and not proc.stdout:
        return None
    return proc.stdout.decode("utf-8", "replace")


# --------------------------------------------------------------------- Linux


def parse_proc_net_tcp(text: str, wanted: set[int]) -> dict[int, set[int]]:
    """Parse ``/proc/net/tcp`` content: ``{port: {socket inodes in LISTEN state}}``."""
    found: dict[int, set[int]] = {}
    for line in text.splitlines()[1:]:
        fields = line.split()
        if len(fields) < 10 or fields[3] != "0A":  # 0A == TCP_LISTEN
            continue
        try:
            port = int(fields[1].rsplit(":", 1)[1], 16)
            inode = int(fields[9])
        except (IndexError, ValueError):
            continue
        if port in wanted:
            found.setdefault(port, set()).add(inode)
    return found


def _read(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def _inode_owners(inodes: set[int]) -> dict[int, int]:
    """Map socket inode -> pid by walking ``/proc/*/fd`` (stops when all are found)."""
    wanted = {f"socket:[{i}]": i for i in inodes}
    owners: dict[int, int] = {}
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return owners
    for pid in pids:
        fd_dir = f"/proc/{pid}/fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:  # gone, or not ours
            continue
        for fd in fds:
            try:
                target = os.readlink(f"{fd_dir}/{fd}")
            except OSError:
                continue
            inode = wanted.get(target)
            if inode is not None and inode not in owners:
                owners[inode] = int(pid)
        if len(owners) == len(wanted):
            break
    return owners


def _proc_info(pid: int) -> tuple[Optional[str], Optional[str]]:
    comm = _read(f"/proc/{pid}/comm")
    raw = _read(f"/proc/{pid}/cmdline")
    cmd = " ".join(raw.split("\0")).strip() if raw else None
    name = comm.strip() if comm else None
    # comm is the *thread* name (node reports "MainThread", long names are cut at
    # 15 chars); argv[0] is what a person would call the program.
    argv0 = os.path.basename(raw.split("\0", 1)[0]).rstrip(":") if raw else ""
    if argv0:
        name = argv0
    return name, (cmd or None)


def _linux(ports: set[int]) -> Optional[dict[int, Listener]]:
    tables = [_read("/proc/net/tcp"), _read("/proc/net/tcp6")]
    if tables[0] is None and tables[1] is None:
        return None
    inodes_by_port: dict[int, set[int]] = {}
    for table in tables:
        if table:
            for port, inodes in parse_proc_net_tcp(table, ports).items():
                inodes_by_port.setdefault(port, set()).update(inodes)
    all_inodes = {i for s in inodes_by_port.values() for i in s}
    owners = _inode_owners(all_inodes) if all_inodes else {}
    result: dict[int, Listener] = {}
    for port, inodes in inodes_by_port.items():
        pid = next((owners[i] for i in sorted(inodes) if i in owners), None)
        if pid is None:
            result[port] = _UNKNOWN
        else:
            name, cmd = _proc_info(pid)
            result[port] = Listener(pid, name, cmd)
    return result


# ----------------------------------------------------------- macOS / lsof


def parse_lsof(text: str, wanted: set[int]) -> dict[int, Listener]:
    """Parse ``lsof -F pcn`` output into ``{port: Listener}`` (name only; cmdline later)."""
    result: dict[int, Listener] = {}
    pid: Optional[int] = None
    name: Optional[str] = None
    for line in text.splitlines():
        if not line:
            continue
        tag, value = line[0], line[1:]
        if tag == "p":
            pid = int(value) if value.isdigit() else None
            name = None
        elif tag == "c":
            name = value
        elif tag == "n":
            try:
                port = int(value.rsplit(":", 1)[1])
            except (IndexError, ValueError):
                continue
            if port in wanted and port not in result:
                result[port] = Listener(pid, name, None)
    return result


def _lsof(ports: set[int]) -> Optional[dict[int, Listener]]:
    out = _run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-F", "pcn"])
    if out is None:
        return None
    found = parse_lsof(out, ports)
    for port, lst in list(found.items()):
        if lst.pid is not None:
            cmd = _run(["ps", "-p", str(lst.pid), "-o", "args="])
            found[port] = lst._replace(cmdline=cmd.strip() if cmd and cmd.strip() else None)
    return found


# ------------------------------------------------------------------ Windows


def parse_netstat(text: str, wanted: set[int]) -> dict[int, int]:
    """Parse ``netstat -ano -p TCP``: ``{port: pid}`` for LISTENING rows."""
    found: dict[int, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper() == "TCP" and parts[3].upper() == "LISTENING":
            try:
                port = int(parts[1].rsplit(":", 1)[1])
                pid = int(parts[4])
            except (IndexError, ValueError):
                continue
            if port in wanted:
                found.setdefault(port, pid)
    return found


def _windows(ports: set[int]) -> Optional[dict[int, Listener]]:
    out = _run(["netstat", "-ano", "-p", "TCP"])
    if out is None:
        return None
    result: dict[int, Listener] = {}
    for port, pid in parse_netstat(out, ports).items():
        name = None
        task = _run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"])
        if task and task.startswith('"'):
            name = task.split('","')[0].strip('"')
        result[port] = Listener(pid, name, None)
    return result


# ---------------------------------------------------------------- public


def find_listeners(ports: Iterable[int]) -> dict[int, Listener]:
    """Return ``{port: Listener}`` for every given port that has a TCP listener.

    Ports without a listener are absent from the result.  Read-only: this
    inspects ``/proc``, ``lsof`` or ``netstat`` and never touches the processes.
    The answer is a snapshot and may be stale a moment later.
    """
    wanted = set(ports)
    if not wanted:
        return {}
    found: Optional[dict[int, Listener]] = None
    if sys.platform.startswith("linux"):
        found = _linux(wanted)
    elif sys.platform == "win32":
        found = _windows(wanted)
    else:
        found = _lsof(wanted)
    if found is not None and sys.platform.startswith("linux"):
        return found  # /proc is authoritative
    result = dict(found or {})
    for port in wanted - result.keys():  # tool missing, or listener we may not see
        if not is_port_free(port):
            result[port] = _UNKNOWN
    return result
