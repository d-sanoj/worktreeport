"""Worktree-root resolution against real git repositories."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import GitRunner
from worktreeport import (
    NotAGitRepoError,
    _core,
    _git,
    clear_cache,
    get_worktree_port,
    worktree_port_info,
)

# Every scenario runs twice: via `git rev-parse` and via on-disk .git parsing.
pytestmark = pytest.mark.parametrize("use_git", [True, False], ids=["git", "files"])


def info(path: Path, use_git: bool, **kw: object):  # type: ignore[no-untyped-def]
    return worktree_port_info(path=path, use_git=use_git, **kw)  # type: ignore[arg-type]


def test_main_checkout(repo: Path, use_git: bool) -> None:
    i = info(repo, use_git)
    assert i.kind == "main"
    assert i.port == 8000
    assert i.root == _git.normalize_path(str(repo))
    assert i.branch == "main"


def test_subdirectory_resolves_to_root(repo: Path, use_git: bool) -> None:
    deep = repo / "a" / "b" / "c"
    deep.mkdir(parents=True)
    assert info(deep, use_git).root == info(repo, use_git).root
    f = deep / "file.txt"
    f.write_text("x")
    assert info(f, use_git).root == info(repo, use_git).root  # file path accepted


def test_linked_worktree(repo: Path, git: GitRunner, tmp_path: Path, use_git: bool) -> None:
    wt = tmp_path / "wt-feature"
    git(repo, "worktree", "add", "-q", str(wt), "-b", "feature")
    assert (wt / ".git").is_file()  # the .git *file* case
    i = info(wt, use_git)
    assert i.kind == "linked"
    assert i.root == _git.normalize_path(str(wt))
    assert i.branch == "feature"
    assert i.port != 8000
    assert 8000 < i.port < 9000
    sub = wt / "x" / "y"
    sub.mkdir(parents=True)
    assert info(sub, use_git).port == i.port


def test_detached_head(repo: Path, git: GitRunner, tmp_path: Path, use_git: bool) -> None:
    wt = tmp_path / "wt-det"
    git(repo, "worktree", "add", "-q", "--detach", str(wt))
    i = info(wt, use_git, key="branch")
    assert i.kind == "linked"
    assert i.branch is None
    assert i.key == "path"  # fell back to path hashing
    assert i.port == info(wt, use_git).port
    # detached main checkout is still "main"
    git(repo, "checkout", "-q", "--detach")
    assert info(repo, use_git).kind == "main"
    assert info(repo, use_git).port == 8000


def test_unborn_branch(tmp_path: Path, git: GitRunner, use_git: bool) -> None:
    r = tmp_path / "fresh"
    r.mkdir()
    git(r, "init", "-q", "-b", "trunk")
    i = info(r, use_git)
    assert (i.kind, i.branch, i.port) == ("main", "trunk", 8000)


def test_bare_repo(repo: Path, git: GitRunner, tmp_path: Path, use_git: bool) -> None:
    bare = tmp_path / "origin.git"
    git(tmp_path, "clone", "-q", "--bare", str(repo), str(bare))
    i = info(bare, use_git)
    assert i.kind == "bare"
    assert i.port != 8000  # a bare repo never takes the main checkout's port
    wt = tmp_path / "from-bare"
    git(bare, "worktree", "add", "-q", str(wt), "main")
    assert info(wt, use_git).kind == "linked"
    assert info(wt, use_git).root == _git.normalize_path(str(wt))


def test_submodule_is_not_main(repo: Path, git: GitRunner, tmp_path: Path, use_git: bool) -> None:
    sub_src = tmp_path / "sub-src"
    sub_src.mkdir()
    git(sub_src, "init", "-q", "-b", "main")
    git(sub_src, "commit", "-q", "--allow-empty", "-m", "s")
    git(
        repo,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(sub_src),
        "vendor/sub",
    )
    sm = repo / "vendor" / "sub"
    assert (sm / ".git").is_file()
    i = info(sm, use_git)
    assert i.kind == "submodule"
    assert i.root == _git.normalize_path(str(sm))
    assert i.port != 8000  # must not share the superproject's reserved port
    assert info(repo, use_git).port == 8000


def test_separate_git_dir_is_main(tmp_path: Path, git: GitRunner, use_git: bool) -> None:
    work = tmp_path / "work"
    work.mkdir()
    gd = tmp_path / "elsewhere.git"
    git(work, "init", "-q", "-b", "main", "--separate-git-dir", str(gd))
    assert (work / ".git").is_file()
    assert info(work, use_git).kind == "main"


def test_symlinked_path_resolves_to_same_port(
    repo: Path, git: GitRunner, tmp_path: Path, use_git: bool
) -> None:
    wt = tmp_path / "real-wt"
    git(repo, "worktree", "add", "-q", str(wt), "-b", "sl")
    link = tmp_path / "link-to-wt"
    link.symlink_to(wt, target_is_directory=True)
    assert info(link, use_git).port == info(wt, use_git).port
    assert info(link / ".", use_git).root == info(wt, use_git).root
    link_main = tmp_path / "link-main"
    link_main.symlink_to(repo, target_is_directory=True)
    assert info(link_main, use_git).kind == "main"


def test_no_git_directory_falls_back_to_path(tmp_path: Path, use_git: bool) -> None:
    d = tmp_path / "plain"
    d.mkdir()
    i = info(d, use_git)
    assert i.kind == "plain"
    assert i.root == _git.normalize_path(str(d))
    assert i.port == info(d, use_git).port
    with pytest.raises(NotAGitRepoError):
        info(d, use_git, require_git=True)


def test_plain_dir_is_not_cached_so_git_init_is_noticed(
    tmp_path: Path, git: GitRunner, use_git: bool
) -> None:
    d = tmp_path / "later"
    d.mkdir()
    assert info(d, use_git).kind == "plain"
    git(d, "init", "-q", "-b", "main")
    assert info(d, use_git).kind == "main"


def test_inside_dot_git_dir_is_not_a_worktree(repo: Path, use_git: bool) -> None:
    assert info(repo / ".git", use_git).kind == "plain"


def test_missing_path_raises(tmp_path: Path, use_git: bool) -> None:
    with pytest.raises(FileNotFoundError):
        info(tmp_path / "nope", use_git)


def test_inherited_git_dir_env_is_ignored(
    repo: Path, tmp_path: Path, git: GitRunner, monkeypatch: pytest.MonkeyPatch, use_git: bool
) -> None:
    """Inside git hooks GIT_DIR points at the hook's repo; we must still answer for `path`."""
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q", "-b", "main")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    assert info(repo, use_git).root == _git.normalize_path(str(repo))


def test_reftable_head_stub(tmp_path: Path, git: GitRunner, use_git: bool) -> None:
    probe = subprocess.run(
        ["git", "init", "--ref-format=reftable", str(tmp_path / "probe")],
        capture_output=True,
        check=False,
    )
    if probe.returncode != 0:
        pytest.skip("git without reftable support")
    r = tmp_path / "rt"
    r.mkdir()
    git(r, "init", "-q", "-b", "stack", "--ref-format=reftable")
    git(r, "commit", "-q", "--allow-empty", "-m", "i")
    i = info(r, use_git, key="branch")
    assert i.branch in ("stack", None)  # None only when git is unavailable for the stub
    if use_git:
        assert i.branch == "stack"


def test_normalize_path_windows_style(monkeypatch: pytest.MonkeyPatch, use_git: bool) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os.path, "realpath", lambda p: p)
    assert _git.normalize_path("\\\\?\\C:\\Users\\Dev\\Proj\\") == "c:/users/dev/proj"
    assert _git.normalize_path("C:/Users/Dev/Proj") == "c:/users/dev/proj"
    assert _git.normalize_path("\\\\?\\UNC\\Srv\\Share\\X") == "//srv/share/x"


@pytest.mark.skipif(sys.platform == "win32", reason="posix only")
def test_case_insensitive_fs_folds_case(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, use_git: bool
) -> None:
    d = tmp_path / "CaseDir"
    d.mkdir()
    monkeypatch.setattr(_git, "_is_case_insensitive", lambda p: True)
    assert _git.normalize_path(str(d)).endswith("/casedir")
    monkeypatch.setattr(_git, "_is_case_insensitive", lambda p: False)
    assert _git.normalize_path(str(d)).endswith("/CaseDir")


def test_cache_is_used_and_clearable(repo: Path, use_git: bool) -> None:
    get_worktree_port(path=repo, use_git=use_git)
    assert (str(repo), use_git) in _core._CACHE
    clear_cache()
    assert not _core._CACHE


def test_unicode_and_spaces_in_path(tmp_path: Path, git: GitRunner, use_git: bool) -> None:
    r = tmp_path / "my proj ünïcode 日本"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "commit", "-q", "--allow-empty", "-m", "i")
    wt = tmp_path / "wt ünï"
    git(r, "worktree", "add", "-q", str(wt), "-b", "u")
    assert info(r, use_git).kind == "main"
    assert info(wt, use_git).kind == "linked"
    assert info(wt, use_git).root == _git.normalize_path(str(wt))
