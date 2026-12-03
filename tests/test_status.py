"""worktree_status / listener detection with real worktrees and real listening servers."""

from __future__ import annotations

import json
import socket
import sys
from pathlib import Path

import pytest

from conftest import GitRunner
from helpers import cli_env, serve
from worktreeport import find_listeners, get_worktree_port, worktree_status
from worktreeport._cli import render_status
from worktreeport._listeners import parse_lsof, parse_netstat, parse_proc_net_tcp

BASE, SPAN = 26000, 3000


def add_wt(git: GitRunner, repo: Path, tmp_path: Path, name: str, *extra: str) -> Path:
    wt = tmp_path / name
    git(repo, "worktree", "add", "-q", *extra, str(wt), *([] if extra else ["-b", name]))
    return wt


def server_argv(port: int) -> list[str]:
    return [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"]


def test_all_idle(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    add_wt(git, repo, tmp_path, "a")
    rows = worktree_status(BASE, span=SPAN, path=repo)
    assert len(rows) == 2
    assert [r.listening for r in rows] == [False, False]
    assert all(r.pid is None and r.process is None and r.cmdline is None for r in rows)
    assert rows[0].is_main
    assert not rows[1].is_main
    assert rows[0].current
    assert not rows[1].current
    assert rows[0].branch == "main"
    assert rows[1].branch == "a"
    assert not any(r.collision for r in rows)


def test_detects_real_servers_in_two_worktrees(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    a = add_wt(git, repo, tmp_path, "alpha")
    b = add_wt(git, repo, tmp_path, "beta")
    pa = get_worktree_port(BASE, span=SPAN, path=a)
    pb = get_worktree_port(BASE, span=SPAN, path=b)
    assert pa != pb
    with serve(server_argv(pa), pa, a) as proc_a, serve(server_argv(pb), pb, b):
        rows = {Path(r.path).name: r for r in worktree_status(BASE, span=SPAN, path=b)}
        assert rows["alpha"].listening
        assert rows["alpha"].pid == proc_a.pid
        assert rows["alpha"].process is not None
        assert rows["alpha"].process.startswith("python")
        assert rows["alpha"].cmdline is not None
        assert str(pa) in rows["alpha"].cmdline
        assert "http.server" in rows["alpha"].cmdline
        assert rows["beta"].listening
        assert rows["beta"].current
        assert not rows["proj"].listening  # the main checkout runs nothing
    # servers stopped: idle again
    again = {Path(r.path).name: r for r in worktree_status(BASE, span=SPAN, path=b)}
    assert not again["alpha"].listening
    assert not again["beta"].listening


def test_status_is_read_only(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    a = add_wt(git, repo, tmp_path, "ro")
    port = get_worktree_port(BASE, span=SPAN, path=a)
    with serve(server_argv(port), port, a) as proc:
        for _ in range(3):
            worktree_status(BASE, span=SPAN, path=repo)
        assert proc.poll() is None  # still alive: status never signals anything


def test_foreign_process_on_port_counts_as_listening(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    a = add_wt(git, repo, tmp_path, "squat")
    port = get_worktree_port(BASE, span=SPAN, path=a)
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", port))
    s.listen()
    try:
        row = next(
            r for r in worktree_status(BASE, span=SPAN, path=repo) if r.path.endswith("squat")
        )
        assert row.listening
        assert row.pid is not None  # this very test process
        assert row.pid == __import__("os").getpid()
    finally:
        s.close()


def test_detached_branch_label_and_collision_flag(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    add_wt(git, repo, tmp_path, "det", "--detach")
    for n in range(4):
        add_wt(git, repo, tmp_path, f"col{n}")
    rows = worktree_status(BASE, span=3, path=repo)  # 2 slots for 5 linked worktrees
    det = next(r for r in rows if r.path.endswith("det"))
    assert det.branch == "detached"
    assert sum(r.collision for r in rows) >= 4  # 5 into 2 slots: at most one is alone
    assert not rows[0].collision
    assert all(r.collides_with for r in rows if r.collision)


def test_status_in_plain_dir(tmp_path: Path) -> None:
    rows = worktree_status(BASE, span=SPAN, path=tmp_path)
    assert len(rows) == 1
    assert rows[0].kind == "plain"
    assert not rows[0].is_main


def test_status_without_git(
    repo: Path, git: GitRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = add_wt(git, repo, tmp_path, "nogit")
    port = get_worktree_port(BASE, span=SPAN, path=a)
    with serve(server_argv(port), port, a):
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
        rows = worktree_status(BASE, span=SPAN, path=repo)
        assert next(r for r in rows if r.path.endswith("nogit")).listening


def test_find_listeners_api() -> None:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen()
    port = s.getsockname()[1]
    try:
        found = find_listeners([port, 1])
        assert set(found) == {port}
        assert found[port].pid == __import__("os").getpid()
    finally:
        s.close()
    assert find_listeners([port]) == {}
    assert find_listeners([]) == {}


# ---------------------------------------------------------------- parsers

PROC_NET_TCP = """\
  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 0100007F:1F40 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 11111 1 0 100 0
   1: 00000000:1F41 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 22222 1 0 100 0
   2: 0100007F:1F42 0100007F:C350 01 00000000:00000000 00:00000000 00000000  1000        0 33333 1 0 100 0
   3: 0100007F:2328 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 44444 1 0 100 0
"""


def test_parse_proc_net_tcp() -> None:
    found = parse_proc_net_tcp(PROC_NET_TCP, {0x1F40, 0x1F41, 0x1F42})
    assert found == {0x1F40: {11111}, 0x1F41: {22222}}  # 0x1F42 is ESTABLISHED, 0x2328 not wanted


def test_parse_lsof() -> None:
    text = "p123\ncnode\nn*:5173\nn[::1]:5173\np456\ncpython3.12\nn127.0.0.1:8000\n"
    found = parse_lsof(text, {5173, 8000, 9})
    assert found[5173].pid == 123
    assert found[5173].name == "node"
    assert found[8000].pid == 456
    assert 9 not in found


def test_parse_netstat() -> None:
    text = (
        "  Proto  Local Address          Foreign Address        State           PID\n"
        "  TCP    0.0.0.0:8000           0.0.0.0:0              LISTENING       4242\n"
        "  TCP    [::]:8001              [::]:0                 LISTENING       99\n"
        "  TCP    127.0.0.1:8002         127.0.0.1:50000        ESTABLISHED     7\n"
    )
    assert parse_netstat(text, {8000, 8001, 8002}) == {8000: 4242, 8001: 99}


# ------------------------------------------------------------------ render


def test_render_status_table(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    a = add_wt(git, repo, tmp_path, "render")
    port = get_worktree_port(BASE, span=SPAN, path=a)
    with serve(server_argv(port), port, a):
        out = render_status(worktree_status(BASE, span=SPAN, path=repo))
    lines = out.splitlines()
    assert lines[0].split() == ["WORKTREE", "BRANCH", "PORT", "STATE", "PID/PROCESS"]
    assert lines[1].lstrip().startswith("*")  # current worktree marked
    assert "idle" in lines[1]
    assert "running" in lines[2]
    assert "python" in lines[2]
    assert "* = current worktree" in out
    colored = render_status(worktree_status(BASE, span=SPAN, path=repo), color=True)
    assert "\033[" in colored
    assert "\033[" not in out


def test_cli_status_json_and_table(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    import subprocess

    a = add_wt(git, repo, tmp_path, "cliw")
    port = get_worktree_port(BASE, span=SPAN, path=a)
    args = [
        sys.executable,
        "-m",
        "worktreeport",
        "status",
        "--base",
        str(BASE),
        "--span",
        str(SPAN),
    ]
    with serve(server_argv(port), port, a) as proc:
        data = json.loads(
            subprocess.run(
                [*args, "--json"], cwd=a, env=cli_env(), capture_output=True, text=True, check=True
            ).stdout
        )
        row = next(r for r in data if r["path"].endswith("cliw"))
        assert row["listening"] is True
        assert row["pid"] == proc.pid
        assert row["current"] is True
        assert row["branch"] == "cliw"
        assert row["is_main"] is False
        assert set(row) >= {
            "path",
            "branch",
            "port",
            "is_main",
            "listening",
            "pid",
            "process",
            "cmdline",
            "collision",
        }
        table = subprocess.run(
            args, cwd=a, env=cli_env(), capture_output=True, text=True, check=True
        ).stdout
        assert "running" in table
        assert str(proc.pid) in table
        assert "\033[" not in table  # not a tty -> no color
        forced = subprocess.run(
            [*args, "--color", "always"],
            cwd=a,
            env=cli_env(),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "\033[" in forced


def test_cli_status_watch_refreshes(repo: Path) -> None:
    import subprocess

    out = subprocess.run(
        [
            sys.executable,
            "-m",
            "worktreeport",
            "status",
            "--watch",
            "0.1",
            "--count",
            "3",
            "--base",
            str(BASE),
        ],
        cwd=repo,
        env=cli_env(),
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    ).stdout
    assert out.count("WORKTREE") == 3
