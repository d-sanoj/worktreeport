"""Cross-platform process inspection and termination primitives.

Everything returns ``None`` (unknown) rather than raising when the OS refuses to
answer; callers must treat "unknown" as "not safe to act on".

* Linux: ``/proc``.
* macOS / BSD: ``ps`` and ``lsof``.
* Windows: ``ctypes`` (Toolhelp snapshot, ``NtQueryInformationProcess``, token SID)
  and ``taskkill``.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from typing import Optional

IS_LINUX = sys.platform.startswith("linux")


class ProcRow:
    """One row of a process snapshot."""

    __slots__ = ("pgid", "pid", "ppid")

    def __init__(self, pid: int, ppid: int, pgid: Optional[int]) -> None:
        self.pid = pid
        self.ppid = ppid
        self.pgid = pgid  #: ``None`` on Windows (no process groups)


def _run(args: list[str]) -> Optional[str]:
    try:
        proc = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.decode("utf-8", "replace") if proc.returncode == 0 else None


# ---------------------------------------------------------------- POSIX


def _read(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def parse_proc_stat(text: str) -> Optional[tuple[str, int, int]]:
    """Parse ``/proc/<pid>/stat`` into ``(state, ppid, pgid)``.

    The command name is parenthesised and may itself contain spaces and
    parentheses, so split after the *last* ``)``.
    """
    end = text.rfind(")")
    if end < 0:
        return None
    rest = text[end + 1 :].split()
    try:
        return rest[0], int(rest[1]), int(rest[2])
    except (IndexError, ValueError):
        return None


def parse_ps_table(text: str) -> dict[int, ProcRow]:
    """Parse ``ps -axo pid=,ppid=,pgid=`` output."""
    table: dict[int, ProcRow] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3 and all(p.lstrip("-").isdigit() for p in parts[:3]):
            pid, ppid, pgid = (int(p) for p in parts[:3])
            table[pid] = ProcRow(pid, ppid, pgid)
    return table


def snapshot() -> dict[int, ProcRow]:
    """``{pid: ProcRow}`` for every visible process (empty if the OS refuses)."""
    if sys.platform == "win32":
        return _win_snapshot()
    if IS_LINUX and os.path.isdir("/proc"):
        table: dict[int, ProcRow] = {}
        for entry in os.listdir("/proc"):
            if entry.isdigit():
                text = _read(f"/proc/{entry}/stat")
                parsed = parse_proc_stat(text) if text else None
                if parsed:
                    table[int(entry)] = ProcRow(int(entry), parsed[1], parsed[2])
        return table
    out = _run(["ps", "-axo", "pid=,ppid=,pgid="])
    return parse_ps_table(out) if out else {}


def parse_lsof_cwd(text: str) -> Optional[str]:
    """Parse ``lsof -a -p PID -d cwd -Fn`` output into the directory."""
    for line in text.splitlines():
        if line.startswith("n") and len(line) > 1:
            return line[1:]
    return None


def cwd_of(pid: int) -> Optional[str]:
    """Current working directory of ``pid``, or ``None`` if unknown."""
    if sys.platform == "win32":
        return _win_peb_string(pid, "cwd")
    if IS_LINUX:
        try:
            target = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            return None
        return target.removesuffix(" (deleted)")
    out = _run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"])
    return parse_lsof_cwd(out) if out else None


def describe(pid: int) -> tuple[Optional[str], Optional[str]]:
    """``(short name, full command line)`` of ``pid`` where the OS exposes them."""
    if sys.platform == "win32":
        cmd = win_command_line(pid)
        exe = ""
        if cmd:
            text = cmd.strip()
            quoted = text.startswith('"') and '"' in text[1:]
            exe = text[1 : text.index('"', 1)] if quoted else text.split(" ")[0]
        return (os.path.basename(exe.replace("\\", "/")) or None), cmd
    if IS_LINUX:
        raw = _read(f"/proc/{pid}/cmdline")
        comm = _read(f"/proc/{pid}/comm")
        cmd = " ".join(raw.split("\0")).strip() if raw else None
        # comm is the *thread* name (node reports "MainThread"; long names are cut at
        # 15 chars): argv[0] is what a person would call the program.
        argv0 = os.path.basename(raw.split("\0", 1)[0]).rstrip(":") if raw else ""
        return (argv0 or (comm.strip() if comm else None) or None), (cmd or None)
    out = _run(["ps", "-p", str(pid), "-o", "args="])
    cmd = out.strip() if out and out.strip() else None
    name = os.path.basename(cmd.split(" ", 1)[0]) if cmd else None
    return name, cmd


def owned_by_me(pid: int) -> Optional[bool]:
    """Is ``pid`` owned by the current user?  ``None`` if that cannot be determined."""
    if sys.platform == "win32":
        return _win_owned_by_me(pid)
    me = os.getuid()  # pylint: disable=no-member
    if IS_LINUX:
        text = _read(f"/proc/{pid}/status")
        if text is None:
            return None
        for line in text.splitlines():
            if line.startswith("Uid:"):
                try:
                    return int(line.split()[1]) == me
                except (IndexError, ValueError):
                    return None
        return None
    out = _run(["ps", "-p", str(pid), "-o", "uid="])
    if out and out.strip().isdigit():
        return int(out.strip()) == me
    return None


def is_alive(pid: int) -> bool:
    """``True`` while ``pid`` exists and is not a zombie."""
    if sys.platform == "win32":
        return _win_is_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if IS_LINUX:
        text = _read(f"/proc/{pid}/stat")
        parsed = parse_proc_stat(text) if text else None
        return not (parsed and parsed[0] in ("Z", "X"))
    out = _run(["ps", "-p", str(pid), "-o", "stat="])
    return not (out and out.strip().startswith("Z"))


def send_terminate(pid: int) -> Optional[str]:
    """Ask ``pid`` to exit (SIGTERM / ``taskkill`` without ``/F``).

    Returns ``None`` on success (request delivered) or a short error string.
    """
    if sys.platform == "win32":
        return _win_taskkill(pid, force=False)
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return None
    except PermissionError:
        return "permission denied"
    except OSError as exc:
        return str(exc)
    return None


def send_kill(pid: int) -> Optional[str]:
    """Forcefully end ``pid`` (SIGKILL / ``taskkill /F``)."""
    if sys.platform == "win32":
        return _win_taskkill(pid, force=True)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return None
    except PermissionError:
        return "permission denied"
    except OSError as exc:
        return str(exc)
    return None


def wait_gone(pids: list[int], timeout: float) -> list[int]:
    """Wait until none of ``pids`` is alive or ``timeout`` passes; return the survivors."""
    deadline = time.monotonic() + max(timeout, 0.0)
    alive = [p for p in pids if is_alive(p)]
    while alive and time.monotonic() < deadline:
        time.sleep(0.05)
        alive = [p for p in alive if is_alive(p)]
    return alive


# -------------------------------------------------------------- Windows

if sys.platform == "win32":  # pragma: no cover - exercised on Windows CI only
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    _PROCESS_QUERY_LIMITED = 0x1000
    _PROCESS_QUERY = 0x0400
    _PROCESS_VM_READ = 0x0010
    _TH32CS_SNAPPROCESS = 0x2
    _STILL_ACTIVE = 259
    _TOKEN_QUERY = 0x0008

    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.ReadProcessMemory.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]  # fmt: skip
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    class _PBI(ctypes.Structure):
        _fields_ = [
            ("ExitStatus", ctypes.c_void_p),
            ("PebBaseAddress", ctypes.c_void_p),
            ("AffinityMask", ctypes.c_void_p),
            ("BasePriority", ctypes.c_void_p),
            ("UniqueProcessId", ctypes.c_void_p),
            ("InheritedFromUniqueProcessId", ctypes.c_void_p),
        ]

    class _UNICODE_STRING(ctypes.Structure):
        _fields_ = [
            ("Length", ctypes.c_ushort),
            ("MaximumLength", ctypes.c_ushort),
            ("Buffer", ctypes.c_void_p),
        ]

    def _win_snapshot() -> dict[int, ProcRow]:
        table: dict[int, ProcRow] = {}
        snap = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if snap in (None, wintypes.HANDLE(-1).value):
            return table
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(entry)
            ok = _kernel32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                table[entry.th32ProcessID] = ProcRow(
                    entry.th32ProcessID, entry.th32ParentProcessID, None
                )
                ok = _kernel32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            _kernel32.CloseHandle(snap)
        return table

    def _win_is_alive(pid: int) -> bool:
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED, False, pid)
        if not handle:
            # access denied means it exists; invalid parameter means it is gone
            return ctypes.get_last_error() == 5
        try:
            code = wintypes.DWORD()
            if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == _STILL_ACTIVE
        finally:
            _kernel32.CloseHandle(handle)

    def _win_peb_string(pid: int, which: str) -> Optional[str]:
        """Read ``CurrentDirectory`` or ``CommandLine`` from the target's PEB (64-bit only)."""
        if ctypes.sizeof(ctypes.c_void_p) != 8:
            return None
        handle = _kernel32.OpenProcess(_PROCESS_QUERY | _PROCESS_VM_READ, False, pid)
        if not handle:
            return None
        try:
            pbi = _PBI()
            status = _ntdll.NtQueryInformationProcess(
                handle, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), None
            )
            if status != 0 or not pbi.PebBaseAddress:
                return None

            def read(addr: int, size: int) -> Optional[bytes]:
                buf = ctypes.create_string_buffer(size)
                got = ctypes.c_size_t()
                if not _kernel32.ReadProcessMemory(handle, addr, buf, size, ctypes.byref(got)):
                    return None
                return buf.raw[: got.value]

            peb = read(pbi.PebBaseAddress + 0x20, 8)  # PEB.ProcessParameters (x64)
            if not peb:
                return None
            params = int.from_bytes(peb, "little")
            offset = 0x38 if which == "cwd" else 0x70  # CurrentDirectory.DosPath / CommandLine
            raw = read(params + offset, ctypes.sizeof(_UNICODE_STRING))
            if not raw or len(raw) < ctypes.sizeof(_UNICODE_STRING):
                return None
            ustr = _UNICODE_STRING.from_buffer_copy(raw)
            if not ustr.Buffer or ustr.Length == 0:
                return None
            data = read(ustr.Buffer, ustr.Length)
            if not data:
                return None
            text = data.decode("utf-16-le", "replace")
            return text.rstrip("\\") if which == "cwd" and len(text) > 3 else text
        finally:
            _kernel32.CloseHandle(handle)

    def _win_sid(pid: int) -> Optional[str]:
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED, False, pid)
        if not handle:
            return None
        token = wintypes.HANDLE()
        try:
            if not _advapi32.OpenProcessToken(handle, _TOKEN_QUERY, ctypes.byref(token)):
                return None
            try:
                size = wintypes.DWORD()
                _advapi32.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))  # TokenUser
                buf = ctypes.create_string_buffer(size.value)
                if not _advapi32.GetTokenInformation(token, 1, buf, size, ctypes.byref(size)):
                    return None
                sid_ptr = ctypes.c_void_p.from_buffer_copy(buf, 0)  # TOKEN_USER.User.Sid
                string = wintypes.LPWSTR()
                if not _advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(string)):
                    return None
                try:
                    return str(string.value)
                finally:
                    _kernel32.LocalFree(string)
            finally:
                _kernel32.CloseHandle(token)
        finally:
            _kernel32.CloseHandle(handle)

    def _win_owned_by_me(pid: int) -> Optional[bool]:
        mine = _win_sid(os.getpid())
        theirs = _win_sid(pid)
        if mine is None or theirs is None:
            return None
        return mine == theirs

    def _win_taskkill(pid: int, *, force: bool) -> Optional[str]:
        args = ["taskkill", "/PID", str(pid)] + (["/F", "/T"] if force else [])
        try:
            proc = subprocess.run(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return str(exc)
        if proc.returncode == 0 or not _win_is_alive(pid):
            return None
        return proc.stdout.decode("utf-8", "replace").strip() or f"taskkill exit {proc.returncode}"

    def win_command_line(pid: int) -> Optional[str]:
        return _win_peb_string(pid, "cmdline")

else:

    def _win_snapshot() -> dict[int, ProcRow]:
        return {}

    def _win_is_alive(pid: int) -> bool:
        return False

    def _win_peb_string(pid: int, which: str) -> Optional[str]:
        return None

    def _win_owned_by_me(pid: int) -> Optional[bool]:
        return None

    def _win_taskkill(pid: int, *, force: bool) -> Optional[str]:
        return "unsupported"

    def win_command_line(pid: int) -> Optional[str]:
        return None
