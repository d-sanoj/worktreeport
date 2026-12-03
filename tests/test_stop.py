"""Stopping servers: real processes in real linked worktrees, plus safety checks."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from conftest import GitRunner
from helpers import SERVER, cli_env, serve, server_argv
from worktreeport import (
    StoppedProcess,
    _procs,
    _stop,
    get_worktree_port,
    is_port_free,
)
from worktreeport import stop_all_worktree_ports as _stop_all
from worktreeport import stop_worktree_port as _stop_one
from worktreeport._cli import render_stop
from worktreeport._listeners import Listener

BASE, SPAN = 22000, 3000


def stop(path: Path, **kw: Any) -> list[StoppedProcess]:
    return _stop_one(path, **kw)


def stop_all(path: Path, **kw: Any) -> list[StoppedProcess]:
    return _stop_all(path, **kw)


POSIX = os.name == "posix"
# Windows console servers get no graceful request (documented): the CLI needs --force there.
FORCE = [] if POSIX else ["--force"]
OPTS: dict[str, Any] = {"base_port": BASE, "span": SPAN}
needs_posix = pytest.mark.skipif(not POSIX, reason="needs POSIX signals / process groups")


def add_wt(git: GitRunner, repo: Path, tmp_path: Path, name: str) -> Path:
    wt = tmp_path / name
    git(repo, "worktree", "add", "-q", str(wt), "-b", name)
    return wt


def port_of(wt: Path, name: str | None = None) -> int:
    return get_worktree_port(BASE, span=SPAN, path=wt, name=name)


def wait_free(port: int, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if is_port_free(port):
            return True
        time.sleep(0.05)
    return False


def alive(proc: subprocess.Popen[bytes]) -> bool:
    return proc.poll() is None


# ----------------------------------------------------------------- happy path


def test_stops_server_in_a_linked_worktree(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    wt = add_wt(git, repo, tmp_path, "stopme")
    port = port_of(wt)
    with serve(server_argv(port), port, wt) as proc:
        res = stop(wt, **OPTS)
        assert [r.outcome for r in res if r.role == "listener"] in (["terminated"], ["killed"])
        listener = next(r for r in res if r.role == "listener")
        assert listener.pid == proc.pid
        assert listener.port == port
        assert listener.name
        assert listener.cmdline
        assert "_server.py" in listener.cmdline
        assert proc.wait(timeout=10) is not None
    assert wait_free(port)


@needs_posix
def test_graceful_stop_uses_sigterm_not_sigkill(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    wt = add_wt(git, repo, tmp_path, "graceful")
    port = port_of(wt)
    with serve(server_argv(port), port, wt) as proc:
        res = stop(wt, **OPTS)
        assert res[0].outcome == "terminated"
        assert proc.wait(timeout=10) in (0, -15)  # exited on SIGTERM (not -9)


def test_nothing_listening_is_not_an_error(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    wt = add_wt(git, repo, tmp_path, "idle")
    assert stop(wt, **OPTS) == []
    assert stop(wt, name="api", **OPTS) == []
    assert stop_all(repo, **OPTS) == []
    assert stop(repo, dry_run=True, **OPTS) == []


def test_dry_run_changes_nothing(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    wt = add_wt(git, repo, tmp_path, "dry")
    port = port_of(wt)
    with serve(server_argv(port), port, wt) as proc:
        res = stop(wt, dry_run=True, **OPTS)
        assert [(r.pid, r.outcome) for r in res] == [(proc.pid, "would_stop")]
        time.sleep(0.3)
        assert alive(proc)
        assert not is_port_free(port)


def test_named_port(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    wt = add_wt(git, repo, tmp_path, "named")
    api = port_of(wt, "api")
    default = port_of(wt)
    with (
        serve(server_argv(api), api, wt) as api_proc,
        serve(server_argv(default), default, wt) as web,
    ):
        res = stop(wt, name="api", **OPTS)
        assert [r.pid for r in res] == [api_proc.pid]
        api_proc.wait(timeout=10)
        assert alive(web)  # the default port's server is untouched


def test_stop_all_stops_every_worktree_but_only_theirs(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    a = add_wt(git, repo, tmp_path, "all-a")
    b = add_wt(git, repo, tmp_path, "all-b")
    pa, pb = port_of(a), port_of(b)
    outside = tmp_path / "outside"
    outside.mkdir()
    bystander_port = next(
        p for p in range(BASE + SPAN - 7, BASE, -1) if p not in (pa, pb) and is_port_free(p)
    )
    with (
        serve(server_argv(pa), pa, a) as sa,
        serve(server_argv(pb), pb, b) as sb,
        serve(server_argv(bystander_port), bystander_port, outside) as other,
    ):
        res = stop_all(repo, **OPTS)
        stopped = {r.pid for r in res if r.outcome in ("terminated", "killed")}
        assert stopped == {sa.pid, sb.pid}
        by_pid = {r.pid: r for r in res}
        assert Path(by_pid[sa.pid].worktree).name == "all-a"
        assert Path(by_pid[sb.pid].worktree).name == "all-b"
        sa.wait(timeout=10)
        sb.wait(timeout=10)
        assert alive(other)


# --------------------------------------------------------------------- safety


def test_foreign_process_outside_the_tree_is_never_killed(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    wt = add_wt(git, repo, tmp_path, "victim")
    port = port_of(wt)
    outside = tmp_path / "somewhere-else"
    outside.mkdir()
    with serve(server_argv(port), port, outside) as squatter:
        res = stop(wt, **OPTS)
        assert [r.outcome for r in res] == ["skipped_foreign"]
        assert res[0].pid == squatter.pid
        assert "outside" in (res[0].detail or "")
        time.sleep(0.3)
        assert alive(squatter)
        # stop_all and a forced run behave the same
        assert all(r.outcome == "skipped_foreign" for r in stop_all(repo, **OPTS))
        assert alive(squatter)


def test_process_from_another_worktree_on_my_port_is_not_killed(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    a = add_wt(git, repo, tmp_path, "mine")
    b = add_wt(git, repo, tmp_path, "theirs")
    port = port_of(a)
    with serve(server_argv(port), port, b) as squatter:  # b's process on a's port
        res = stop(a, **OPTS)
        assert [r.outcome for r in res] == ["skipped_foreign"]
        assert alive(squatter)


def test_only_owned_false_stops_the_foreign_process(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    wt = add_wt(git, repo, tmp_path, "override")
    port = port_of(wt)
    outside = tmp_path / "elsewhere2"
    outside.mkdir()
    with serve(server_argv(port), port, outside) as squatter:
        res = stop(wt, only_owned=False, **OPTS)
        assert res[0].outcome in ("terminated", "killed")
        squatter.wait(timeout=10)


def test_other_users_process_is_skipped(
    repo: Path, git: GitRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wt = add_wt(git, repo, tmp_path, "otheruser")
    port = port_of(wt)
    with serve(server_argv(port), port, wt) as proc:
        monkeypatch.setattr(_procs, "owned_by_me", lambda pid: False)
        res = stop(wt, **OPTS)
        assert res[0].outcome == "skipped_foreign"
        assert res[0].detail == "owned by another user"
        monkeypatch.setattr(_procs, "owned_by_me", lambda pid: None)
        assert stop(wt, **OPTS)[0].outcome == "skipped_foreign"
        assert alive(proc)


def test_this_process_is_protected(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    wt = add_wt(git, repo, tmp_path, "self")
    port = port_of(wt)
    s = socket.socket()
    s.bind(("127.0.0.1", port))
    s.listen()
    try:
        res = stop(wt, only_owned=False, **OPTS)
        assert [(r.pid, r.outcome) for r in res] == [(os.getpid(), "skipped_protected")]
    finally:
        s.close()


@pytest.mark.parametrize("which", ["init", "parent", "self"])
def test_pid1_parent_and_self_are_protected_even_when_forced(
    which: str,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid = {"init": 1, "parent": os.getppid(), "self": os.getpid()}[which]
    port = port_of(repo)
    monkeypatch.setattr(_stop, "find_listeners", lambda ports: {port: Listener(pid, "x", "x")})
    sent: list[int] = []
    monkeypatch.setattr(_procs, "send_terminate", sent.append)
    monkeypatch.setattr(_procs, "send_kill", sent.append)
    res = stop(repo, only_owned=False, force=True, **OPTS)
    assert [r.outcome for r in res] == ["skipped_protected"]
    assert sent == []


def test_protected_set_contains_ancestors() -> None:
    table = _procs.snapshot()
    pids, _pgids = _stop._protected_pids(table)
    assert {0, 1, os.getpid(), os.getppid()} <= pids
    cur = os.getpid()
    for _ in range(10):  # every ancestor we can see is protected
        row = table.get(cur)
        if row is None or row.ppid <= 1:
            break
        assert row.ppid in pids
        cur = row.ppid


def test_unknown_owner_of_port_is_reported_not_killed(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    port = port_of(repo)
    monkeypatch.setattr(_stop, "find_listeners", lambda ports: {port: Listener(None, None, None)})
    res = stop(repo, only_owned=False, **OPTS)
    assert [(r.pid, r.outcome) for r in res] == [(None, "skipped_foreign")]


@needs_posix
def test_stopper_sharing_a_process_group_with_the_server_survives(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    """`server & worktreeport stop` from one script: never kill our own process group."""
    wt = add_wt(git, repo, tmp_path, "samegroup")
    port = port_of(wt)
    exe = Path(sys.executable).as_posix()
    script = (
        f'"{exe}" "{SERVER.as_posix()}" {port} & echo $! > pid.txt; '
        f"sleep 1; "
        f'"{exe}" -m worktreeport stop --yes --base {BASE} --span {SPAN} --json > out.json; '
        "echo survived > done.txt"
    )
    proc = subprocess.run(
        ["sh", "-c", script], cwd=wt, env=cli_env(), start_new_session=True, check=False, timeout=60
    )
    assert proc.returncode == 0
    assert (wt / "done.txt").read_text().strip() == "survived"
    result = json.loads((wt / "out.json").read_text())
    pid = int((wt / "pid.txt").read_text())
    assert any(r["pid"] == pid and r["outcome"] in ("terminated", "killed") for r in result)
    assert wait_free(port)


# ------------------------------------------------------------ force / timeout


@needs_posix
def test_server_ignoring_sigterm_survives_without_force_and_dies_with_it(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    wt = add_wt(git, repo, tmp_path, "stubborn")
    port = port_of(wt)
    with serve(server_argv(port, "--ignore-sigterm"), port, wt) as proc:
        res = stop(wt, timeout=0.5, force=False, **OPTS)
        assert [r.outcome for r in res] == ["survived"]
        assert alive(proc)
        res = stop(wt, timeout=0.5, force=True, **OPTS)
        assert [r.outcome for r in res] == ["killed"]
        assert proc.wait(timeout=10) == -9
    assert wait_free(port)


def test_permission_denied_is_reported_as_failed(
    repo: Path, git: GitRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wt = add_wt(git, repo, tmp_path, "denied")
    port = port_of(wt)
    with serve(server_argv(port), port, wt) as proc:
        monkeypatch.setattr(_procs, "send_terminate", lambda pid: "permission denied")
        monkeypatch.setattr(_procs, "send_kill", lambda pid: "permission denied")
        res = stop(wt, timeout=0.3, **OPTS)
        assert [r.outcome for r in res] == ["failed"]
        assert res[0].detail == "permission denied"
        assert alive(proc)


@needs_posix
def test_send_terminate_maps_permission_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def deny(pid: int, sig: int) -> None:
        raise PermissionError

    monkeypatch.setattr(os, "kill", deny)
    assert _procs.send_terminate(12345) == "permission denied"
    assert _procs.send_kill(12345) == "permission denied"

    def gone(pid: int, sig: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(os, "kill", gone)
    assert _procs.send_terminate(12345) is None


# ------------------------------------------------------ reload-style servers


@needs_posix
def test_reload_style_parent_and_child_are_both_stopped(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    wt = add_wt(git, repo, tmp_path, "reloader")
    port = port_of(wt)
    with serve(server_argv(port, "--supervise"), port, wt) as parent:
        res = stop(wt, **OPTS)
        by_role = {r.role: r for r in res}
        assert by_role["listener"].pid != parent.pid  # the child holds the socket
        assert any(r.role == "related" and r.pid == parent.pid for r in res)
        assert all(r.outcome in ("terminated", "killed") for r in res)
        parent.wait(timeout=10)
        time.sleep(1.0)  # a surviving supervisor would have respawned the server by now
        assert wait_free(port, 1.0)
        assert not _procs.is_alive(by_role["listener"].pid or 0)


@needs_posix
def test_dry_run_lists_supervisor_too(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    wt = add_wt(git, repo, tmp_path, "reloader-dry")
    port = port_of(wt)
    with serve(server_argv(port, "--supervise"), port, wt) as parent:
        res = stop(wt, dry_run=True, **OPTS)
        assert len(res) == 2
        assert {r.outcome for r in res} == {"would_stop"}
        assert parent.pid in {r.pid for r in res}
        assert alive(parent)


@needs_posix
def test_supervisor_outside_the_tree_is_not_stopped(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    """Same group, but the parent's cwd is elsewhere and so is the child's: nothing qualifies."""
    wt = add_wt(git, repo, tmp_path, "mixed")
    outside = tmp_path / "away"
    outside.mkdir()
    port = port_of(wt)
    with serve(server_argv(port, "--supervise"), port, outside) as parent:
        res = stop(wt, **OPTS)
        assert [r.outcome for r in res] == ["skipped_foreign"]
        assert alive(parent)


# ---------------------------------------------------------------- IPv4 / IPv6


def wait_connect(host: str, port: int, proc: subprocess.Popen[bytes]) -> None:
    end = time.monotonic() + 30
    while time.monotonic() < end:
        assert proc.poll() is None, f"server exited early: {proc.returncode}"
        try:
            socket.create_connection((host, port), timeout=0.5).close()
            return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f"nothing accepted connections on {host}:{port}")


def has_ipv6() -> bool:
    try:
        with socket.socket(socket.AF_INET6) as s:
            s.bind(("::1", 0))
    except OSError:
        return False
    return True


@pytest.mark.skipif(not has_ipv6(), reason="no IPv6 loopback on this machine")
@pytest.mark.parametrize("bind", ["::1", "dual", "127.0.0.1"])
def test_stops_servers_bound_to_ipv4_ipv6_or_both(
    bind: str, repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    wt = add_wt(git, repo, tmp_path, f"ip-{bind.replace(':', 'v6')}")
    port = port_of(wt)
    proc = subprocess.Popen(
        server_argv(port, "--bind", bind),
        cwd=wt,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_connect("::1" if bind == "::1" else "127.0.0.1", port, proc)
        assert not is_port_free(port)
        res = stop(wt, **OPTS)
        assert [r.pid for r in res if r.role == "listener"] == [proc.pid]
        assert proc.wait(timeout=10) is not None
        assert wait_free(port)
    finally:
        if proc.poll() is None:
            proc.kill()


# ------------------------------------------------------------------------ CLI


def run_cli(*args: str, cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "worktreeport", *args, "--base", str(BASE), "--span", str(SPAN)],
        cwd=cwd,
        env=cli_env(),
        capture_output=True,
        text=True,
        check=check,
        stdin=subprocess.DEVNULL,
    )


def test_cli_nothing_running(repo: Path) -> None:
    r = run_cli("stop", cwd=repo)
    assert r.returncode == 0
    assert "nothing is listening" in r.stdout


def test_cli_dry_run_then_stop(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    wt = add_wt(git, repo, tmp_path, "cli-stop")
    port = port_of(wt)
    with serve(server_argv(port), port, wt) as proc:
        dry = run_cli("stop", "--dry-run", "--json", cwd=wt)
        assert dry.returncode == 0
        rows = json.loads(dry.stdout)
        assert [(r["pid"], r["outcome"], r["port"]) for r in rows] == [
            (proc.pid, "would_stop", port)
        ]
        assert alive(proc)
        refused = run_cli("stop", cwd=wt)  # no terminal and no --yes
        assert refused.returncode == 2
        assert "without --yes" in refused.stderr
        assert alive(proc)
        done = run_cli("stop", "--yes", *FORCE, cwd=wt)
        assert done.returncode == 0, done.stderr
        assert "OUTCOME" in done.stdout
        assert str(proc.pid) in done.stdout
        proc.wait(timeout=10)
    assert wait_free(port)


def test_cli_all_and_json(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    a = add_wt(git, repo, tmp_path, "cli-all-a")
    b = add_wt(git, repo, tmp_path, "cli-all-b")
    with (
        serve(server_argv(port_of(a)), port_of(a), a) as sa,
        serve(server_argv(port_of(b)), port_of(b), b) as sb,
    ):
        r = run_cli("stop", "--all", "--yes", "--json", *FORCE, cwd=repo)
        assert r.returncode == 0, r.stderr
        rows = json.loads(r.stdout)
        listeners = {row["pid"] for row in rows if row["role"] == "listener"}
        assert listeners == {sa.pid, sb.pid}, rows
        assert all(row["outcome"] in ("terminated", "killed") for row in rows)
        sa.wait(timeout=10)
        sb.wait(timeout=10)


@needs_posix
def test_cli_exit_code_when_process_survives(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    wt = add_wt(git, repo, tmp_path, "cli-stubborn")
    port = port_of(wt)
    with serve(server_argv(port, "--ignore-sigterm"), port, wt) as proc:
        r = run_cli("stop", "--yes", "--timeout", "0.5", cwd=wt)
        assert r.returncode == 1
        assert "survived" in r.stdout
        assert "--force" in r.stderr
        assert alive(proc)
        r = run_cli("stop", "--yes", "--force", "--timeout", "0.5", cwd=wt)
        assert r.returncode == 0
        assert "killed" in r.stdout
        proc.wait(timeout=10)


def test_cli_named_port_and_foreign_skip(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    wt = add_wt(git, repo, tmp_path, "cli-named")
    outside = tmp_path / "cli-outside"
    outside.mkdir()
    api = port_of(wt, "api")
    with serve(server_argv(api), api, outside) as squatter:
        r = run_cli("stop", "-n", "api", "--yes", cwd=wt)
        assert r.returncode == 0
        assert "skipped_foreign" in r.stdout
        assert alive(squatter)
        r = run_cli("stop", "-n", "api", "--yes", "--allow-foreign", *FORCE, cwd=wt)
        assert "skipped_foreign" not in r.stdout
        squatter.wait(timeout=10)


# ----------------------------------------------- rendering and parsing (mocked)


def test_render_stop() -> None:
    rows = [
        StoppedProcess(10, 8001, "node", "node x", "terminated", "/w/a", "listener"),
        StoppedProcess(9, 8001, "nodemon", None, "killed", "/w/a", "related", "did not exit"),
        StoppedProcess(None, 8002, None, None, "skipped_foreign", "/w/b", "listener", "hidden"),
    ]
    out = render_stop(rows)
    lines = out.splitlines()
    assert lines[0].split()[:4] == ["PORT", "PID", "PROCESS", "OUTCOME"]
    assert "killed (related)" in out
    assert "?" in lines[3]
    assert "(did not exit)" in out


def test_parse_proc_stat_with_hostile_command_names() -> None:
    line = "1234 (my (weird) name) S 1 4321 4321 0 -1 4194560"
    assert _procs.parse_proc_stat(line) == ("S", 1, 4321)
    assert _procs.parse_proc_stat("garbage") is None
    assert _procs.parse_proc_stat("1 (x) S") is None


def test_parse_ps_table_macos_style() -> None:
    text = "    1     0     1\n  501     1   501\n  777   501   777\nnot a row\n"
    table = _procs.parse_ps_table(text)
    assert set(table) == {1, 501, 777}
    assert (table[777].ppid, table[777].pgid) == (501, 777)


def test_parse_lsof_cwd() -> None:
    assert _procs.parse_lsof_cwd("p123\nfcwd\nn/Users/me/work tree\n") == "/Users/me/work tree"
    assert _procs.parse_lsof_cwd("p123\n") is None


def test_macos_style_flow_with_mocked_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """The decision logic only depends on the _procs primitives, so mock them macOS-style."""
    root = "/Users/me/app"
    table = {
        1: _procs.ProcRow(1, 0, 1),
        50: _procs.ProcRow(50, 1, 50),  # shell
        60: _procs.ProcRow(60, 50, 60),  # npm (group leader)
        61: _procs.ProcRow(61, 60, 60),  # node (listener)
        62: _procs.ProcRow(62, 61, 60),  # worker
    }
    cwds = {50: root, 60: root, 61: root + "/web", 62: root + "/web"}
    monkeypatch.setattr(_procs, "owned_by_me", lambda pid: True)
    monkeypatch.setattr(_procs, "cwd_of", cwds.get)
    monkeypatch.setattr(_stop, "normalize_path", lambda p: p)
    targets, notes = _stop._expand_targets(61, [root], table, {0, 1, 999}, {50}, True)
    assert targets == [
        60,
        61,
        62,
    ]  # supervisor first, then listener, then worker; shell 50 untouched
    assert notes == {}
    # If the listener's group is the shell's group, nothing is expanded and a note says why.
    table[61] = _procs.ProcRow(61, 60, 50)
    targets, notes = _stop._expand_targets(61, [root], table, {0, 1, 999}, {50}, True)
    assert targets == [61, 62]
    assert 50 in notes


def test_wildcard_listener_makes_loopback_probe_report_busy(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    """``vite --host`` style (0.0.0.0): is_port_free must not call the port free (macOS/Windows bug)."""
    wt = add_wt(git, repo, tmp_path, "wildcard")
    port = port_of(wt)
    with serve(server_argv(port, "--bind", "0.0.0.0"), port, wt):  # noqa: S104
        assert not is_port_free(port)
        assert not is_port_free(port, "127.0.0.1")
        res = stop(wt, **OPTS)
        assert next(r.outcome for r in res if r.role == "listener") in ("terminated", "killed")
