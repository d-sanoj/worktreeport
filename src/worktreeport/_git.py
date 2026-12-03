"""Locate the worktree root and enumerate sibling worktrees.

Strategy
--------
1. Ask git (``git rev-parse``) - one subprocess, results are cached by the caller.
2. If git is missing, refuses to run (e.g. "dubious ownership"), or errors out,
   fall back to reading the ``.git`` file/directory layout directly.  The layout
   is a stable, documented part of git (gitrepository-layout(5)), so the fallback
   yields the same answers for ordinary repositories.
"""

from __future__ import annotations

import os
import subprocess
import sys
import unicodedata
from typing import NamedTuple, Optional

from .errors import NotAGitRepoError

# Kinds of checkout.  Only "main" is eligible for the reserved base port.
MAIN = "main"
LINKED = "linked"
SUBMODULE = "submodule"
BARE = "bare"
PLAIN = "plain"  # not a git work tree at all (fallback)

_GIT_TIMEOUT = 10.0
_HEX = frozenset("0123456789abcdefABCDEF")


def _is_commit_id(text: str) -> bool:
    return len(text) in (40, 64) and _HEX.issuperset(text)


#: Variables git sets for hooks (and users sometimes export) that would make
#: ``git rev-parse`` answer for a *different* repository than the directory asked about.
_SCRUBBED_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY",
    "GIT_NAMESPACE",
    "GIT_CEILING_DIRECTORIES",
)


class RepoInfo(NamedTuple):
    """What we know about the checkout containing a directory."""

    root: str  # real path of the worktree root (git dir for bare, start dir for plain)
    kind: str  # MAIN | LINKED | SUBMODULE | BARE | PLAIN
    git_dir: Optional[str]  # per-worktree git dir (holds HEAD)
    common_dir: Optional[str]  # shared git dir (holds worktrees/)


class WorktreeRecord(NamedTuple):
    """One entry of ``git worktree list``."""

    path: str
    head: Optional[str]
    branch: Optional[str]  # short branch name, None when detached/bare
    detached: bool
    bare: bool
    locked: bool
    prunable: bool


# --------------------------------------------------------------------- paths


def _is_case_insensitive(path: str) -> bool:
    """Best-effort probe: does the filesystem holding ``path`` ignore case?"""
    head, tail = os.path.split(path)
    swapped = tail.swapcase()
    if not tail or swapped == tail:
        return False
    try:
        a = os.stat(path)
        b = os.stat(os.path.join(head, swapped))
    except OSError:
        return False
    return os.path.samestat(a, b)


def normalize_path(path: str) -> str:
    """Canonical string for a directory, used as hash input.

    * symlinks resolved (``realpath``), ``..`` and duplicate separators removed
    * always ``/`` separators, no trailing slash, no ``\\\\?\\`` prefix
    * case-folded on Windows and on case-insensitive filesystems (macOS default)
    * Unicode NFC on macOS (HFS+/APFS hand back NFD names)
    """
    real = os.path.realpath(path)
    if sys.platform == "win32":
        if real.startswith("\\\\?\\UNC\\"):
            real = "\\\\" + real[8:]
        elif real.startswith("\\\\?\\"):
            real = real[4:]
        real = real.replace("\\", "/").lower()
    else:
        if sys.platform == "darwin":
            real = unicodedata.normalize("NFC", real)
        if _is_case_insensitive(real):
            real = real.lower()
    if len(real) > 1:
        real = real.rstrip("/")
    return real or "/"


def in_modules_dir(git_dir: str) -> bool:
    """Heuristic: submodule repositories live under ``<super>/.git/modules/``."""
    return os.sep + "modules" + os.sep in git_dir + os.sep


# ----------------------------------------------------------------- git calls


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _SCRUBBED_ENV}
    env["LC_ALL"] = "C"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git(args: list[str], cwd: str) -> Optional[str]:
    """Run git; return stdout, or ``None`` if git is missing or exits non-zero."""
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=_git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):  # missing git, EACCES, timeout
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", "surrogateescape")


def _resolve_via_git(start: str) -> Optional[RepoInfo]:
    out = _run_git(
        [
            "rev-parse",
            "--is-bare-repository",
            "--is-inside-work-tree",
            "--is-inside-git-dir",
            "--git-dir",
            "--git-common-dir",
            "--show-cdup",
            "--show-superproject-working-tree",
        ],
        start,
    )
    if out is None:
        return None
    lines = out.splitlines()
    if len(lines) < 6:
        return None
    is_bare, in_work_tree, _in_git_dir, git_dir, common_dir, cdup = lines[:6]
    superproject = lines[6].strip() if len(lines) > 6 else ""
    git_dir = os.path.realpath(os.path.join(start, git_dir))
    common_dir = os.path.realpath(os.path.join(start, common_dir))
    if is_bare == "true":
        return RepoInfo(normalize_path(git_dir), BARE, git_dir, common_dir)
    if in_work_tree != "true":  # e.g. cwd is inside .git/
        return RepoInfo(normalize_path(start), PLAIN, None, None)
    root = normalize_path(os.path.join(start, cdup)) if cdup else normalize_path(start)
    if git_dir != common_dir:
        kind = LINKED
    elif superproject or in_modules_dir(common_dir):
        kind = SUBMODULE
    else:
        kind = MAIN
    return RepoInfo(root, kind, git_dir, common_dir)


# --------------------------------------------------------- on-disk fallback


def _read_text(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8", errors="surrogateescape") as fh:
            return fh.read()
    except OSError:
        return None


def _looks_like_git_dir(path: str) -> bool:
    return (
        os.path.isfile(os.path.join(path, "HEAD"))
        and os.path.isdir(os.path.join(path, "objects"))
        and os.path.isdir(os.path.join(path, "refs"))
    )


def _is_bare_config(git_dir: str) -> bool:
    text = _read_text(os.path.join(git_dir, "config")) or ""
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip().lower() == "bare" and value.strip().lower() == "true":
            return True
    return False


def _common_dir_of(git_dir: str) -> str:
    text = _read_text(os.path.join(git_dir, "commondir"))
    if text is None:
        return git_dir
    return os.path.realpath(os.path.join(git_dir, text.strip()))


def _resolve_via_files(start: str) -> RepoInfo:
    current = start
    while True:
        dot_git = os.path.join(current, ".git")
        if os.path.isdir(dot_git):
            git_dir = os.path.realpath(dot_git)
            return RepoInfo(normalize_path(current), MAIN, git_dir, _common_dir_of(git_dir))
        if os.path.isfile(dot_git):
            text = _read_text(dot_git) or ""
            pointer = next(
                (ln[7:].strip() for ln in text.splitlines() if ln.startswith("gitdir:")), ""
            )
            if pointer:
                git_dir = os.path.realpath(os.path.join(current, pointer))
                if os.path.isdir(git_dir):
                    common = _common_dir_of(git_dir)
                    if common != git_dir:
                        kind = LINKED
                    elif in_modules_dir(git_dir):
                        kind = SUBMODULE
                    else:
                        kind = MAIN
                    return RepoInfo(normalize_path(current), kind, git_dir, common)
        elif _looks_like_git_dir(current):
            if _is_bare_config(current):
                real = os.path.realpath(current)
                return RepoInfo(normalize_path(real), BARE, real, _common_dir_of(real))
            break  # inside a ".git" directory: not a work tree
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return RepoInfo(normalize_path(start), PLAIN, None, None)


def resolve(start: str, *, use_git: bool = True, require_git: bool = False) -> RepoInfo:
    """Resolve the checkout containing directory ``start`` (must exist)."""
    info = _resolve_via_git(start) if use_git else None
    if info is None:
        info = _resolve_via_files(start)
    if info.kind == PLAIN and require_git:
        raise NotAGitRepoError(f"{start!r} is not inside a git repository")
    return info


# -------------------------------------------------------------------- HEAD


def _resolve_ref(common_dir: str, ref: str) -> Optional[str]:
    """Commit id for ``ref`` from loose or packed refs (``None`` if unborn)."""
    loose = _read_text(os.path.join(common_dir, *ref.split("/")))
    if loose is not None and _is_commit_id(loose.strip()):
        return loose.strip()
    packed = _read_text(os.path.join(common_dir, "packed-refs")) or ""
    for line in packed.splitlines():
        if line.endswith(" " + ref) and not line.startswith(("#", "^")):
            return line.split(" ", 1)[0]
    return None


def read_head(
    git_dir: Optional[str], common_dir: Optional[str] = None
) -> tuple[Optional[str], Optional[str]]:
    """Return ``(branch, commit)`` for the HEAD stored in ``git_dir``.

    ``branch`` is the short branch name, or ``None`` when HEAD is detached
    (or the repo is unreadable).  ``commit`` is resolved only when
    ``common_dir`` is given (or HEAD is detached).  Works for unborn branches.
    """
    if git_dir is None:
        return None, None
    text = _read_text(os.path.join(git_dir, "HEAD"))
    if text is None:
        return None, None
    text = text.strip()
    if text.startswith("ref:"):
        ref = text[4:].strip()
        if ref.endswith("/.invalid"):  # reftable backend keeps a stub HEAD file
            out = _run_git(["symbolic-ref", "-q", "HEAD"], git_dir)
            if out is None:
                return None, None
            ref = out.strip()
        prefix = "refs/heads/"
        commit = _resolve_ref(common_dir, ref) if common_dir else None
        return (ref[len(prefix) :] if ref.startswith(prefix) else ref), commit
    if _is_commit_id(text):
        return None, text
    return None, None


# --------------------------------------------------------- worktree listing


def _parse_porcelain(data: str, sep: str) -> list[WorktreeRecord]:
    records: list[WorktreeRecord] = []
    cur: dict[str, str] = {}

    def flush() -> None:
        if "worktree" in cur:
            branch = cur.get("branch")
            if branch is not None and branch.startswith("refs/heads/"):
                branch = branch[len("refs/heads/") :]
            records.append(
                WorktreeRecord(
                    path=os.path.normpath(cur["worktree"]),
                    head=cur.get("HEAD"),
                    branch=branch,
                    detached="detached" in cur,
                    bare="bare" in cur,
                    locked="locked" in cur,
                    prunable="prunable" in cur,
                )
            )
        cur.clear()

    for line in data.split(sep):
        if line == "":
            flush()
            continue
        key, _, value = line.partition(" ")
        cur[key] = value
    flush()
    return records


def _list_via_git(info: RepoInfo) -> Optional[list[WorktreeRecord]]:
    cwd = info.root if os.path.isdir(info.root) else (info.common_dir or info.root)
    out = _run_git(["worktree", "list", "--porcelain", "-z"], cwd)
    if out is not None:
        return _parse_porcelain(out, "\0")
    out = _run_git(["worktree", "list", "--porcelain"], cwd)  # git < 2.36 has no -z
    if out is not None:
        return _parse_porcelain(out, "\n")
    return None


def _list_via_files(info: RepoInfo) -> list[WorktreeRecord]:
    common = info.common_dir
    if common is None:
        return []
    records: list[WorktreeRecord] = []
    bare = _is_bare_config(common)
    if bare:
        records.append(
            WorktreeRecord(os.path.normpath(common), None, None, False, True, False, False)
        )
    else:
        main_path = os.path.dirname(common) if os.path.basename(common) == ".git" else common
        main_path = os.path.normpath(main_path)
        branch, commit = read_head(common, common)
        records.append(
            WorktreeRecord(main_path, commit, branch, branch is None, False, False, False)
        )
    wt_dir = os.path.join(common, "worktrees")
    try:
        names = sorted(os.listdir(wt_dir))
    except OSError:
        names = []
    for name in names:
        admin = os.path.join(wt_dir, name)
        pointer = _read_text(os.path.join(admin, "gitdir"))
        if pointer is None:
            continue
        path = os.path.normpath(os.path.dirname(pointer.strip()))
        branch, commit = read_head(admin, common)
        records.append(
            WorktreeRecord(
                path=path,
                head=commit,
                branch=branch,
                detached=branch is None,
                bare=False,
                locked=os.path.exists(os.path.join(admin, "locked")),
                prunable=not os.path.exists(path),
            )
        )
    return records


def list_records(info: RepoInfo, *, use_git: bool = True) -> list[WorktreeRecord]:
    """All worktrees of the repository ``info`` belongs to; main/bare entry first."""
    records = _list_via_git(info) if use_git else None
    if records is None:
        records = _list_via_files(info)
    return records
