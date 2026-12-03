"""Ports must not depend on the interpreter, its hash seed, or the process."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from conftest import GitRunner

SNIPPET = (
    "import sys; from worktreeport import get_worktree_port as g; "
    "print(g(path=sys.argv[1]), g(path=sys.argv[1], key='branch'), g(3000, span=77, path=sys.argv[1], salt='q'))"
)


def run_py(path: Path, seed: str) -> str:
    env = {**os.environ, "PYTHONHASHSEED": seed}
    return subprocess.run(
        [sys.executable, "-c", SNIPPET, str(path)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def test_same_ports_across_processes_and_hash_seeds(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    wt = tmp_path / "det-wt"
    git(repo, "worktree", "add", "-q", str(wt), "-b", "det-branch")
    results = {run_py(wt, seed) for seed in ("0", "1", "42", "random", "999999")}
    assert len(results) == 1


def test_port_is_stable_across_cwd_and_symlinks(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    wt = tmp_path / "stable"
    git(repo, "worktree", "add", "-q", str(wt), "-b", "stable")
    link = tmp_path / "ln"
    link.symlink_to(wt, target_is_directory=True)
    (wt / "deep").mkdir()
    outs = {run_py(p, "3") for p in (wt, link, wt / "deep", link / "deep", wt / "deep" / "..")}
    assert len(outs) == 1


def test_builtin_hash_is_never_called() -> None:
    import ast

    import worktreeport

    pkg = Path(worktreeport.__file__).parent
    for src in pkg.glob("*.py"):
        for node in ast.walk(ast.parse(src.read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "hash", f"builtin hash() used in {src.name}"
    assert "hashlib.sha256" in (pkg / "_ports.py").read_text()
