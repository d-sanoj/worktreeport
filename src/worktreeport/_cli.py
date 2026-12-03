"""Command line interface: ``worktreeport`` / ``python -m worktreeport``."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import warnings
from collections.abc import Sequence
from typing import Any, Optional

from . import __version__
from ._core import (
    WorktreeCollisionWarning,
    WorktreeStatus,
    find_free_port,
    list_worktree_ports,
    worktree_port_info,
    worktree_status,
)
from ._stop import (
    FAILED,
    SURVIVED,
    WOULD_STOP,
    StoppedProcess,
    stop_all_worktree_ports,
    stop_worktree_port,
)
from .errors import WorktreeportError

_COMMANDS = ("port", "list", "status", "env", "run", "stop")
_VALUE_OPTIONS = {
    "--base",
    "-b",
    "--span",
    "-s",
    "--key",
    "--salt",
    "--path",
    "-C",
    "--main",
    "--env-name",
    "--host",
    "--name",
    "-n",
    "--color",
}

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_COLLISION = 3
EXIT_NOT_FOUND = 127

# group 1: "{{port...}}" escape (emitted literally as "{port...}"); group 2: ":name" of a real token
_PLACEHOLDER = re.compile(r"\{\{(port(?::[^{}]*)?)\}\}|\{port(?::([^{}]*))?\}")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(f"worktreeport: error: {name} must be an integer, got {raw!r}") from None


def _common(p: argparse.ArgumentParser, *, names: bool = False) -> None:
    p.add_argument(
        "-b",
        "--base",
        type=int,
        default=None,
        metavar="PORT",
        help="lowest port of the range (default 8000, env WORKTREEPORT_BASE)",
    )
    p.add_argument(
        "-s",
        "--span",
        type=int,
        default=None,
        metavar="N",
        help="number of ports in the range (default 1000, env WORKTREEPORT_SPAN)",
    )
    p.add_argument(
        "--key",
        choices=("path", "branch"),
        default="path",
        help="hash the worktree path (default) or the branch name",
    )
    p.add_argument(
        "--salt", default=None, help="extra hash input to re-roll ports (env WORKTREEPORT_SALT)"
    )
    p.add_argument(
        "-C",
        "--path",
        default=None,
        metavar="DIR",
        help="directory inside the worktree (default: current directory)",
    )
    p.add_argument(
        "--main",
        choices=("base", "hash"),
        default="base",
        help="main checkout gets the base port (default) or is hashed like others",
    )
    p.add_argument(
        "--no-skip-unsafe",
        dest="skip_unsafe",
        action="store_false",
        help="allow ports that browsers block (e.g. 6000, 6665-6669)",
    )
    p.add_argument(
        "--require-git",
        action="store_true",
        help="fail instead of hashing the directory when not in a git repo",
    )
    p.add_argument(
        "--no-git",
        dest="use_git",
        action="store_false",
        help="never run git; read the .git files directly",
    )
    if names:
        p.add_argument(
            "-n",
            "--name",
            dest="names",
            action="append",
            default=[],
            metavar="NAME",
            help="also derive a named port for NAME (repeatable); distinct per worktree",
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="worktreeport",
        description="Stable dev-server port for the current git worktree.",
        epilog="With no command, 'port' is assumed.  Example: PORT=$(worktreeport) npm run dev",
    )
    parser.add_argument("--version", action="version", version=f"worktreeport {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="{port,list,status,env,run,stop}")

    port = sub.add_parser("port", help="print this worktree's port (default)")
    _common(port, names=True)
    port.add_argument("--json", action="store_true", help="machine-readable output")
    port.add_argument("--env", action="store_true", help="print NAME=PORT instead of just the port")
    port.add_argument(
        "--env-name", default="PORT", metavar="NAME", help="variable name for --env (default PORT)"
    )
    port.add_argument(
        "--free",
        action="store_true",
        help="if the port is busy, probe forward (breaks determinism)",
    )
    port.add_argument(
        "--host", default=None, help="address to probe with --free (default: 127.0.0.1 and ::1)"
    )

    lst = sub.add_parser("list", help="list every worktree of this repository with its port")
    _common(lst)
    lst.add_argument("--json", action="store_true", help="machine-readable output")
    lst.add_argument(
        "--fail-on-collision",
        action="store_true",
        help=f"exit with status {EXIT_COLLISION} if two worktrees share a port",
    )

    st = sub.add_parser(
        "status", help="show which worktree is on which port and whether it is running"
    )
    _common(st)
    st.add_argument("--json", action="store_true", help="machine-readable output")
    st.add_argument(
        "--watch",
        nargs="?",
        type=float,
        const=2.0,
        default=None,
        metavar="SECONDS",
        help="refresh every SECONDS (default 2) until Ctrl-C",
    )
    st.add_argument("--count", type=int, default=None, help=argparse.SUPPRESS)
    st.add_argument(
        "--color",
        choices=("auto", "always", "never"),
        default="auto",
        help="highlight the current worktree (default: auto = only on a terminal)",
    )

    env = sub.add_parser("env", help="print PORT=... lines for this worktree")
    _common(env, names=True)
    fmt = env.add_mutually_exclusive_group()
    fmt.add_argument(
        "--dotenv",
        action="store_true",
        help="output for a .env / docker compose env_file (adds a comment header)",
    )
    fmt.add_argument(
        "--export", action="store_true", help="output 'export NAME=VALUE' for eval in sh/bash/zsh"
    )
    fmt.add_argument("--json", action="store_true", help="output a JSON object")
    env.add_argument(
        "--env-name",
        default="PORT",
        metavar="NAME",
        help="variable for the default port (default PORT); named ports use NAME_<NAME>",
    )

    run = sub.add_parser(
        "run",
        help="run a command with PORT set and {port} / {port:name} substituted",
        usage="worktreeport run [options] -- COMMAND [ARGS...]",
        epilog="Example: worktreeport run -- uvicorn app:app --port {port}",
    )
    _common(run, names=True)
    run.add_argument(
        "--env-name",
        default="PORT",
        metavar="NAME",
        help="variable for the default port (default PORT); named ports use NAME_<NAME>",
    )
    stop = sub.add_parser(
        "stop",
        help="stop the server(s) listening on this worktree's port",
        epilog="Only processes you own whose working directory is inside the worktree are "
        "stopped (see README, 'Stopping servers').",
    )
    _common(stop, names=True)
    stop.add_argument("--all", action="store_true", help="every worktree of this repository")
    stop.add_argument(
        "--dry-run", action="store_true", help="show what would be stopped; do nothing"
    )
    stop.add_argument(
        "--force",
        action="store_true",
        help="SIGKILL / taskkill /F whatever is still running after --timeout",
    )
    stop.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    stop.add_argument(
        "--timeout",
        type=float,
        default=5.0,
        metavar="SECONDS",
        help="how long to wait for a graceful exit (default 5)",
    )
    stop.add_argument(
        "--allow-foreign",
        action="store_true",
        help="DANGEROUS: also stop processes you do not own or that run outside the "
        "worktree (PID 1, this shell and its parents stay protected)",
    )
    stop.add_argument("--json", action="store_true", help="machine-readable output")
    return parser


def _normalize_argv(argv: Sequence[str]) -> list[str]:
    """Allow options before the command, and default to ``port``."""
    args = list(argv)
    skip = False
    for i, tok in enumerate(args):
        if skip:
            skip = False
            continue
        if tok == "--":
            break
        if tok in _VALUE_OPTIONS:
            skip = True
        elif tok in _COMMANDS:
            return [tok, *args[:i], *args[i + 1 :]]
    if any(t in ("-h", "--help", "--version") for t in args):
        return args
    return ["port", *args]


def _fail(message: str, code: int = EXIT_ERROR) -> int:
    print(f"worktreeport: error: {message}", file=sys.stderr)
    return code


def _configure_stdio() -> None:
    """Make output byte-identical everywhere: LF newlines, never crash on odd characters.

    On Windows ``print`` would emit CRLF, which breaks ``PORT=$(worktreeport)`` and
    ``eval "$(worktreeport env --export)"`` in POSIX shells (Git Bash, MSYS, WSL),
    and a legacy console code page would raise on non-ASCII worktree paths.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(OSError, ValueError):  # detached / odd streams
                reconfigure(
                    newline="\n" if stream is sys.stdout else None, errors="backslashreplace"
                )


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_stdio()
    parser = build_parser()
    raw = sys.argv[1:] if argv is None else list(argv)
    command_args: list[str] = []
    if "--" in raw:
        cut = raw.index("--")
        raw, command_args = raw[:cut], raw[cut + 1 :]
    ns = parser.parse_args(_normalize_argv(raw))
    if ns.command != "run" and command_args:
        parser.error("'--' is only valid with the 'run' command")
    base = ns.base if ns.base is not None else _env_int("WORKTREEPORT_BASE", 8000)
    span = ns.span if ns.span is not None else _env_int("WORKTREEPORT_SPAN", 1000)
    salt = ns.salt if ns.salt is not None else os.environ.get("WORKTREEPORT_SALT", "")
    opts: dict[str, Any] = {
        "span": span,
        "path": ns.path,
        "key": ns.key,
        "salt": salt,
        "skip_unsafe": ns.skip_unsafe,
        "main": ns.main,
        "require_git": ns.require_git,
        "use_git": ns.use_git,
    }
    try:
        if ns.command == "list":
            return _cmd_list(ns, base, opts)
        if ns.command == "status":
            return _cmd_status(ns, base, opts)
        if ns.command == "env":
            return _cmd_env(ns, base, opts)
        if ns.command == "stop":
            return _cmd_stop(ns, base, opts)
        if ns.command == "run":
            if not command_args:
                parser.error("run needs a command: worktreeport run [options] -- COMMAND [ARGS...]")
            return _cmd_run(ns, base, opts, command_args)
        return _cmd_port(ns, base, opts)
    except ValueError as exc:
        return _fail(str(exc), EXIT_USAGE)
    except (WorktreeportError, OSError) as exc:
        return _fail(str(exc))
    except BrokenPipeError:  # pragma: no cover - `worktreeport list | head`
        return EXIT_OK


# ------------------------------------------------------------------ helpers


def _var_name(prefix: str, name: str) -> str:
    return f"{prefix}_{re.sub(r'[^0-9A-Za-z]+', '_', name).strip('_').upper()}"


def _env_pairs(prefix: str, info_port: int, named: dict[str, int]) -> list[tuple[str, int]]:
    pairs = [(prefix, info_port)]
    pairs += [(_var_name(prefix, n), p) for n, p in named.items()]
    clash = [v for v, _ in pairs]
    if len(set(clash)) != len(clash):
        raise ValueError(f"port names collide as environment variables: {sorted(set(clash))}")
    return pairs


# ------------------------------------------------------------------- commands


def _cmd_port(ns: argparse.Namespace, base: int, opts: dict[str, Any]) -> int:
    names: list[str] = ns.names
    info = worktree_port_info(base, names=names, **opts)
    port = info.port
    if ns.free:
        port = find_free_port(base, host=ns.host, **opts)
    if len(names) == 1 and not ns.json and not ns.env:
        print(info.named[names[0]])  # `worktreeport port --name api` -> just that port
        return EXIT_OK
    if ns.json:
        data: dict[str, Any] = {
            "port": port,
            "deterministic_port": info.port,
            "root": info.root,
            "kind": info.kind,
            "branch": info.branch,
            "hashed": info.key,
            "base": base,
            "span": opts["span"],
        }
        if names:
            data["named"] = info.named
        print(json.dumps(data))
    elif ns.env:
        for var, value in _env_pairs(ns.env_name, port, info.named):
            print(f"{var}={value}")
    else:
        print(port)
    return EXIT_OK


def _cmd_env(ns: argparse.Namespace, base: int, opts: dict[str, Any]) -> int:
    info = worktree_port_info(base, names=ns.names, **opts)
    pairs = _env_pairs(ns.env_name, info.port, info.named)
    if ns.json:
        print(json.dumps(dict(pairs)))
    elif ns.export:
        for var, value in pairs:
            print(f"export {var}={value}")
    elif ns.dotenv:
        print(f"# generated by worktreeport {__version__} for {info.root}")
        for var, value in pairs:
            print(f"{var}={value}")
    else:
        for var, value in pairs:
            print(f"{var}={value}")
    return EXIT_OK


def _cmd_run(ns: argparse.Namespace, base: int, opts: dict[str, Any], command: list[str]) -> int:
    names: list[str] = list(ns.names)
    for arg in command:
        for match in _PLACEHOLDER.finditer(arg):
            name = match.group(2)
            if match.group(1) is None and name is not None:
                if name == "":
                    raise ValueError("empty port name in '{port:}'")
                if name not in names:
                    names.append(name)
    info = worktree_port_info(base, names=names, **opts)

    def substitute(match: re.Match[str]) -> str:
        if match.group(1) is not None:
            return "{" + match.group(1) + "}"
        name = match.group(2)
        return str(info.port if name is None else info.named[name])

    argv = [_PLACEHOLDER.sub(substitute, a) for a in command]
    env = dict(os.environ)
    env.update({var: str(value) for var, value in _env_pairs(ns.env_name, info.port, info.named)})
    sys.stdout.flush()
    sys.stderr.flush()
    if os.name != "posix":
        # CreateProcess does not apply PATHEXT: resolve "npm" to "npm.cmd" ourselves.
        resolved = shutil.which(argv[0], path=env.get("PATH"))
        if resolved:
            argv[0] = resolved
    try:
        if os.name == "posix":
            os.execvpe(argv[0], argv, env)  # noqa: S606 - replaces this process; never returns
        return subprocess.run(argv, env=env, check=False).returncode
    except FileNotFoundError:
        return _fail(f"command not found: {argv[0]}", EXIT_NOT_FOUND)
    except PermissionError:
        return _fail(f"permission denied: {argv[0]}", 126)
    except KeyboardInterrupt:  # pragma: no cover - Windows only path
        return 130


def _cmd_list(ns: argparse.Namespace, base: int, opts: dict[str, Any]) -> int:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        entries = list_worktree_ports(base, **opts)
    collisions = [w for w in caught if issubclass(w.category, WorktreeCollisionWarning)]
    if ns.json:
        print(
            json.dumps(
                [
                    {
                        "path": e.path,
                        "port": e.port,
                        "kind": e.kind,
                        "branch": e.branch,
                        "head": e.head,
                        "locked": e.locked,
                        "prunable": e.prunable,
                        "current": e.current,
                        "collides_with": list(e.collides_with),
                    }
                    for e in entries
                ],
                indent=2,
            )
        )
    else:
        rows = [("PORT", "KIND", "BRANCH", "PATH")]
        for e in entries:
            branch = e.branch if e.branch else ("(detached)" if e.head else "(none)")
            flags = (" [locked]" if e.locked else "") + (" [prunable]" if e.prunable else "")
            mark = "!" if e.collides_with else ("*" if e.current else " ")
            rows.append((f"{mark}{e.port}", e.kind, branch, e.path + flags))
        widths = [max(len(r[i]) for r in rows) for i in range(3)]
        if len(rows) == 1:
            print("(no working trees)")
        else:
            for r in rows:
                print("  ".join(r[i].ljust(widths[i]) for i in range(3)) + "  " + r[3])
            if any(e.current for e in entries):
                print("\n* = current worktree")
    for w in collisions:
        print(f"worktreeport: warning: {w.message}", file=sys.stderr)
    if collisions and ns.fail_on_collision:
        return EXIT_COLLISION
    return EXIT_OK


# --------------------------------------------------------------------- stop


def _stop_call(
    ns: argparse.Namespace, base: int, opts: dict[str, Any], dry_run: bool
) -> list[StoppedProcess]:
    common = {
        "base_port": base,
        "span": opts["span"],
        "key": opts["key"],
        "salt": opts["salt"],
        "skip_unsafe": opts["skip_unsafe"],
        "main": opts["main"],
        "require_git": opts["require_git"],
        "use_git": opts["use_git"],
        "timeout": ns.timeout,
        "force": ns.force,
        "dry_run": dry_run,
        "only_owned": not ns.allow_foreign,
    }
    if ns.all:
        return stop_all_worktree_ports(opts["path"], names=ns.names, **common)
    if not ns.names:
        return stop_worktree_port(opts["path"], **common)
    results: list[StoppedProcess] = []
    for name in ns.names:
        results.extend(stop_worktree_port(opts["path"], name=name, **common))
    return results


def render_stop(rows: list[StoppedProcess]) -> str:
    """Aligned table of :class:`StoppedProcess` results."""
    header = ("PORT", "PID", "PROCESS", "OUTCOME", "WORKTREE / NOTE")
    table = []
    for r in rows:
        note = _short(r.worktree) + (f"  ({r.detail})" if r.detail else "")
        label = r.outcome + ("" if r.role == "listener" else " (related)")
        table.append(
            (str(r.port), str(r.pid) if r.pid is not None else "?", r.name or "-", label, note)
        )
    widths = [max(len(header[i]), *(len(t[i]) for t in table)) for i in range(4)]
    lines = ["  ".join(header[i].ljust(widths[i]) for i in range(4)) + "  " + header[4]]
    lines += ["  ".join(t[i].ljust(widths[i]) for i in range(4)) + "  " + t[4] for t in table]
    return "\n".join(lines)


def _cmd_stop(ns: argparse.Namespace, base: int, opts: dict[str, Any]) -> int:
    plan = _stop_call(ns, base, opts, dry_run=True)
    to_stop = [r for r in plan if r.outcome == WOULD_STOP]

    def show(rows: list[StoppedProcess]) -> None:
        if ns.json:
            print(json.dumps([r._asdict() for r in rows], indent=2))
        elif rows:
            print(render_stop(rows))
        else:
            print("nothing is listening on the worktree's port(s)")

    if ns.dry_run or not to_stop:
        show(plan)
        return EXIT_OK
    if not ns.yes:
        if not (sys.stdin and sys.stdin.isatty()):
            show(plan)
            return _fail(
                f"refusing to stop {len(to_stop)} process(es) without --yes "
                "(no terminal to ask); use --dry-run to preview",
                EXIT_USAGE,
            )
        print(render_stop(plan), file=sys.stderr)
        print(f"Stop {len(to_stop)} process(es)? [y/N] ", end="", file=sys.stderr, flush=True)
        answer = sys.stdin.readline()
        if answer == "":  # EOF: e.g. NUL on Windows reports isatty() == True
            print(file=sys.stderr)
            return _fail(
                f"refusing to stop {len(to_stop)} process(es) without --yes (no input)", EXIT_USAGE
            )
        if answer.strip().lower() not in ("y", "yes"):
            print("aborted", file=sys.stderr)
            return EXIT_ERROR
    results = _stop_call(ns, base, opts, dry_run=False)
    show(results)
    bad = [r for r in results if r.outcome in (SURVIVED, FAILED)]
    if bad and not ns.json:
        print(
            "worktreeport: some processes are still running"
            + ("" if ns.force else " (try --force)"),
            file=sys.stderr,
        )
    return EXIT_ERROR if bad else EXIT_OK


# ------------------------------------------------------------------- status


def _use_color(mode: str) -> bool:
    if mode == "always":
        return True
    if mode == "never" or os.environ.get("NO_COLOR"):
        return False
    return sys.stdout.isatty()


def _short(path: str) -> str:
    home = os.path.expanduser("~")
    if home and home != "~" and (path == home or path.startswith(home + os.sep)):
        return "~" + path[len(home) :]
    return path


def _paint(text: str, code: str, on: bool) -> str:
    return f"\033[{code}m{text}\033[0m" if on else text


def render_status(rows: list[WorktreeStatus], color: bool = False) -> str:
    """Aligned table for :func:`worktree_status` results (no trailing newline)."""
    header = ("WORKTREE", "BRANCH", "PORT", "STATE", "PID/PROCESS")
    table: list[tuple[str, str, str, str, str]] = []
    for r in rows:
        if r.listening:
            who = f"{r.pid} {r.process or ''}".strip() if r.pid is not None else "? (not visible)"
        else:
            who = "-"
        table.append(
            (
                ("* " if r.current else "  ") + _short(r.path),
                r.branch,
                ("!" if r.collision else "") + str(r.port),
                "running" if r.listening else "idle",
                who,
            )
        )
    widths = [max(len(header[i]), *(len(t[i]) for t in table)) for i in range(5)]

    def fmt(cells: Sequence[str], style: Optional[Sequence[Optional[str]]] = None) -> str:
        out = []
        for i, cell in enumerate(cells):
            padded = cell.ljust(widths[i]) if i < 4 else cell
            code = style[i] if style else None
            out.append(_paint(padded, code, color) if code else padded)
        return "  ".join(out).rstrip()

    lines = [fmt(header, ["1"] * 5)]
    for r, t in zip(rows, table):
        state_code = "32" if r.listening else "2"
        style: list[Optional[str]] = [
            "1;36" if r.current else None,
            None,
            "31" if r.collision else None,
            state_code,
            None,
        ]
        lines.append(fmt(t, style))
    if any(r.current for r in rows):
        lines.append("")
        lines.append("* = current worktree")
    if any(r.collision for r in rows):
        lines.append("! = port shared with another worktree; re-roll with --salt")
    return "\n".join(lines)


def _status_json(rows: list[WorktreeStatus]) -> str:
    return json.dumps(
        [{**r._asdict(), "collides_with": list(r.collides_with)} for r in rows],
        indent=2,
    )


def _cmd_status(ns: argparse.Namespace, base: int, opts: dict[str, Any]) -> int:
    color = _use_color(ns.color)
    tty = sys.stdout.isatty()
    shown = 0
    try:
        while True:
            rows = worktree_status(base, **opts)
            if ns.watch is not None and tty and not ns.json:
                sys.stdout.write("\033[H\033[2J")
            elif shown:
                print()
            if ns.json:
                print(_status_json(rows))
            else:
                print(render_status(rows, color))
                if ns.watch is not None:
                    print(f"\nevery {ns.watch:g}s - Ctrl-C to quit  ({time.strftime('%H:%M:%S')})")
            sys.stdout.flush()
            shown += 1
            if ns.watch is None or (ns.count is not None and shown >= ns.count):
                break
            time.sleep(max(ns.watch, 0.1))
    except KeyboardInterrupt:
        print()
    return EXIT_OK
