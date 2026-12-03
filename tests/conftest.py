from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Callable

import pytest

import worktreeport

GitRunner = Callable[..., str]


@pytest.fixture(autouse=True)
def _isolated_git_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Hermetic git: no user/system config, fixed identity, no inherited GIT_* state."""
    home = tmp_path_factory.mktemp("home")
    for name in list(os.environ):
        if name.startswith("GIT_") and name not in {"GIT_EXEC_PATH"}:
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "T")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "T")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@example.com")
    worktreeport.clear_cache()


@pytest.fixture
def git() -> GitRunner:
    def run(cwd: Path, *args: str) -> str:
        proc = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
        return proc.stdout.strip()

    return run


@pytest.fixture
def repo(tmp_path: Path, git: GitRunner) -> Path:
    """A main checkout on branch ``main`` with one commit."""
    root = tmp_path / "proj"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "commit", "-q", "--allow-empty", "-m", "init")
    return root


@pytest.fixture
def no_git_on_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Make ``git`` unfindable, as on a machine without it installed."""
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
