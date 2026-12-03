"""Micro-benchmarks.  Run: ``python benchmarks/bench.py``."""

from __future__ import annotations

import os
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from worktreeport import clear_cache, get_worktree_port, list_worktree_ports


def median_us(fn: Callable[[], object], iters: int) -> float:
    samples = []
    for _ in range(iters):
        t = time.perf_counter()
        fn()
        samples.append(time.perf_counter() - t)
    return statistics.median(samples) * 1e6


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def main() -> None:
    os.environ.update(
        GIT_AUTHOR_NAME="b",
        GIT_AUTHOR_EMAIL="b@x",
        GIT_COMMITTER_NAME="b",
        GIT_COMMITTER_EMAIL="b@x",
    )
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "main"
        root.mkdir()
        git(root, "init", "-q", "-b", "main")
        git(root, "commit", "-q", "--allow-empty", "-m", "i")
        wt = Path(tmp) / "wt"
        git(root, "worktree", "add", "-q", str(wt), "-b", "feat")
        for n in range(20):
            git(root, "worktree", "add", "-q", str(Path(tmp) / f"x{n}"), "-b", f"x{n}")

        get_worktree_port(path=wt)
        print(f"python {sys.version.split()[0]}")
        print(
            f"cached  get_worktree_port (linked)   : {median_us(lambda: get_worktree_port(path=wt), 20000):8.1f} us"
        )
        print(
            f"cached  get_worktree_port (main)     : {median_us(lambda: get_worktree_port(path=root), 20000):8.1f} us"
        )
        print(
            "cached  get_worktree_port key=branch : "
            f"{median_us(lambda: get_worktree_port(path=wt, key='branch'), 20000):8.1f} us"
        )

        def cold() -> None:
            clear_cache()
            get_worktree_port(path=wt)

        print(f"cold    (one git rev-parse)          : {median_us(cold, 100):8.1f} us")

        def cold_nogit() -> None:
            clear_cache()
            get_worktree_port(path=wt, use_git=False)

        print(f"cold    (use_git=False, file parse)  : {median_us(cold_nogit, 2000):8.1f} us")
        print(
            f"list_worktree_ports (22 worktrees)   : {median_us(lambda: list_worktree_ports(path=root, warn=False), 30):8.1f} us"
        )


if __name__ == "__main__":
    main()
