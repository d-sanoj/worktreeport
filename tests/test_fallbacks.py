"""Behaviour when git is missing, broken, or confused by the environment."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

import worktreeport
from conftest import GitRunner
from worktreeport import _git, clear_cache, list_worktree_ports, worktree_port_info


def test_git_is_really_absent(no_git_on_path: None) -> None:
    assert shutil.which("git") is None


def test_main_without_git_on_path(repo: Path, no_git_on_path: None) -> None:
    i = worktree_port_info(path=repo)
    assert (i.kind, i.branch, i.port) == ("main", "main", 8000)


def test_linked_without_git_matches_git_backed(
    repo: Path, git: GitRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wt = tmp_path / "wt-nogit"
    git(repo, "worktree", "add", "-q", str(wt), "-b", "ng")
    with_git = worktree_port_info(path=wt)
    clear_cache()
    monkeypatch.setenv("PATH", str(tmp_path / "nothing-here"))
    assert shutil.which("git") is None
    assert worktree_port_info(path=wt) == with_git


def test_list_without_git_matches_git_backed(
    repo: Path, git: GitRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(3):
        git(repo, "worktree", "add", "-q", str(tmp_path / f"w{n}"), "-b", f"b{n}")
    git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "det"))
    git(repo, "worktree", "lock", str(tmp_path / "w1"))
    expected = list_worktree_ports(path=repo, warn=False)
    monkeypatch.setenv("PATH", str(tmp_path / "nothing-here"))
    got = list_worktree_ports(path=repo, warn=False)
    key = lambda e: e.path  # noqa: E731
    assert sorted(got, key=key) == sorted(expected, key=key)
    assert any(e.locked for e in got)


def test_broken_git_binary_triggers_fallback(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """e.g. 'detected dubious ownership' exits 128: we must still answer from files."""
    fake = repo.parent / "fakebin"
    fake.mkdir()
    exe = fake / "git"
    exe.write_text("#!/bin/sh\nexit 128\n")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake))
    assert worktree_port_info(path=repo).kind == "main"
    assert len(list_worktree_ports(path=repo)) == 1


def test_hanging_git_is_bounded(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = repo.parent / "slowbin"
    fake.mkdir()
    exe = fake / "git"
    exe.write_text("#!/bin/sh\nsleep 30\n")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake))
    monkeypatch.setattr(_git, "_GIT_TIMEOUT", 0.3)
    assert worktree_port_info(path=repo).kind == "main"


def test_relative_gitfile_pointer(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    wt = tmp_path / "rel-wt"
    git(repo, "worktree", "add", "-q", str(wt), "-b", "rel")
    admin = next((repo / ".git" / "worktrees").iterdir())
    import os

    (wt / ".git").unlink()  # may be read-only/hidden on Windows: replace, do not overwrite
    (wt / ".git").write_text(f"gitdir: {os.path.relpath(admin, wt)}\n")
    for use_git in (True, False):
        clear_cache()
        i = worktree_port_info(path=wt, use_git=use_git)
        assert (i.kind, i.branch) == ("linked", "rel")


def test_missing_git_admin_dir_falls_back_to_plain(tmp_path: Path) -> None:
    d = tmp_path / "orphan"
    d.mkdir()
    (d / ".git").write_text("gitdir: /does/not/exist/.git/worktrees/x\n")
    assert worktree_port_info(path=d, use_git=False).kind == "plain"


def test_cli_works_without_git(
    repo: Path, no_git_on_path: None, capsys: pytest.CaptureFixture[str]
) -> None:
    from worktreeport._cli import main

    assert main(["-C", str(repo), "--env"]) == 0
    assert capsys.readouterr().out.strip() == "PORT=8000"
    assert worktreeport.__version__
