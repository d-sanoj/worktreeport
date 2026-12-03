from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import GitRunner
from worktreeport import get_worktree_port
from worktreeport._cli import _normalize_argv, main


def run_cli(
    *args: str, cwd: Path, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    full_env = {**os.environ, **(env or {})}
    return subprocess.run(
        [sys.executable, "-m", "worktreeport", *args],
        cwd=cwd,
        env=full_env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_plain_port_output_and_equals_library(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    r = run_cli(cwd=repo)
    assert (r.returncode, r.stdout) == (0, "8000\n")
    wt = tmp_path / "cliwt"
    git(repo, "worktree", "add", "-q", str(wt), "-b", "cliwt")
    r = run_cli("port", cwd=wt)
    assert r.stdout.strip() == str(get_worktree_port(path=wt))


def test_env_output(repo: Path) -> None:
    assert run_cli("--env", cwd=repo).stdout == "PORT=8000\n"
    assert run_cli(
        "port", "--env", "--env-name", "VITE_PORT", "--base", "5173", cwd=repo
    ).stdout == ("VITE_PORT=5173\n")


def test_json_output(repo: Path) -> None:
    data = json.loads(run_cli("--json", "--base", "9000", "--span", "50", cwd=repo).stdout)
    assert data["port"] == 9000
    assert data["kind"] == "main"
    assert data["branch"] == "main"
    assert (data["base"], data["span"]) == (9000, 50)


def test_options_before_command_and_path_flag(repo: Path, tmp_path: Path) -> None:
    r = run_cli("--base", "9100", "port", "-C", str(repo), cwd=tmp_path)
    assert r.stdout.strip() == "9100"


def test_salt_value_named_like_a_command_is_not_the_command(repo: Path) -> None:
    assert _normalize_argv(["--salt", "list"]) == ["port", "--salt", "list"]
    assert _normalize_argv(["--salt", "x", "list"]) == ["list", "--salt", "x"]
    assert _normalize_argv([]) == ["port"]
    assert _normalize_argv(["--help"]) == ["--help"]
    assert run_cli("--salt", "list", cwd=repo).stdout.strip() == "8000"


def test_env_var_defaults(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    r = run_cli(cwd=repo, env={"WORKTREEPORT_BASE": "7100"})
    assert r.stdout.strip() == "7100"
    wt = tmp_path / "envwt"
    git(repo, "worktree", "add", "-q", str(wt), "-b", "envwt")
    a = run_cli(cwd=wt, env={"WORKTREEPORT_SALT": "one"}).stdout
    b = run_cli("--salt", "one", cwd=wt).stdout
    assert a == b
    bad = run_cli(cwd=repo, env={"WORKTREEPORT_BASE": "abc"})
    assert bad.returncode != 0
    assert "WORKTREEPORT_BASE" in bad.stderr


def test_errors(repo: Path, tmp_path: Path) -> None:
    r = run_cli("--base", "70000", cwd=repo)
    assert r.returncode == 2
    assert "worktreeport: error:" in r.stderr
    assert "Traceback" not in r.stderr
    plain = tmp_path / "plain"
    plain.mkdir()
    r = run_cli("--require-git", cwd=plain)
    assert r.returncode == 1
    assert "not inside a git repository" in r.stderr
    r = run_cli("-C", str(tmp_path / "missing"), cwd=repo)
    assert r.returncode == 1
    assert run_cli("--key", "bogus", cwd=repo).returncode == 2


def test_free_flag_probes(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    import socket

    wt = tmp_path / "freewt"
    git(repo, "worktree", "add", "-q", str(wt), "-b", "freewt")
    det = int(run_cli("--base", "22500", "--span", "100", cwd=wt).stdout)
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", det))
    s.listen()
    try:
        out = json.loads(
            run_cli("--base", "22500", "--span", "100", "--free", "--json", cwd=wt).stdout
        )
    finally:
        s.close()
    assert out["deterministic_port"] == det
    assert out["port"] != det


def test_list_table_and_json(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    for n in range(3):
        git(repo, "worktree", "add", "-q", str(tmp_path / f"t{n}"), "-b", f"t{n}")
    table = run_cli("list", cwd=repo)
    assert table.returncode == 0
    assert "PORT" in table.stdout
    assert "*8000" in table.stdout
    assert "t2" in table.stdout
    data = json.loads(run_cli("list", "--json", cwd=repo).stdout)
    assert len(data) == 4
    assert data[0]["kind"] == "main"
    assert data[0]["current"] is True


def test_list_collision_warning_and_exit_code(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    for n in range(6):
        git(repo, "worktree", "add", "-q", str(tmp_path / f"k{n}"), "-b", f"k{n}")
    r = run_cli("list", "--span", "3", cwd=repo)
    assert r.returncode == 0
    assert "warning" in r.stderr
    assert "salt" in r.stderr
    assert "!" in r.stdout
    r = run_cli("list", "--span", "3", "--fail-on-collision", cwd=repo)
    assert r.returncode == 3
    assert run_cli(
        "list", "--span", "1000", "--fail-on-collision", "--salt", "zz", cwd=repo
    ).returncode in (0, 3)


def test_list_in_bare_repo(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    bare = tmp_path / "x.git"
    git(tmp_path, "clone", "-q", "--bare", str(repo), str(bare))
    r = run_cli("list", cwd=bare)
    assert "(no working trees)" in r.stdout


def test_version_and_help() -> None:
    r = subprocess.run(
        [sys.executable, "-m", "worktreeport", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.stdout.startswith("worktreeport ")
    r = subprocess.run(
        [sys.executable, "-m", "worktreeport", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert "{port,list,status,env,run,stop}" in r.stdout


def test_main_in_process(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["-C", str(repo)]) == 0
    assert capsys.readouterr().out == "8000\n"


def test_console_script_is_installed() -> None:
    import shutil

    from helpers import cli_env

    assert shutil.which("worktreeport", path=cli_env()["PATH"]) is not None
