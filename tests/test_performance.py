from __future__ import annotations

import statistics
import sys
import time
from pathlib import Path

import pytest

from conftest import GitRunner
from worktreeport import get_worktree_port, list_worktree_ports


def best_median_us(fn, rounds: int = 5, iters: int = 2000) -> float:  # type: ignore[no-untyped-def]
    medians = []
    for _ in range(rounds):
        samples = []
        for _ in range(iters):
            t = time.perf_counter()
            fn()
            samples.append(time.perf_counter() - t)
        medians.append(statistics.median(samples))
    return min(medians) * 1e6


@pytest.mark.slow
def test_cached_call_is_well_under_a_millisecond(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    wt = tmp_path / "perf"
    git(repo, "worktree", "add", "-q", str(wt), "-b", "perf")
    get_worktree_port(path=wt)  # warm the cache
    assert best_median_us(lambda: get_worktree_port(path=wt)) < 200  # ~10-30 us typical


@pytest.mark.slow
def test_cached_branch_key_call_is_fast(repo: Path) -> None:
    get_worktree_port(path=repo, key="branch")
    assert best_median_us(lambda: get_worktree_port(path=repo, key="branch")) < 300


@pytest.mark.slow
def test_cold_call_is_one_subprocess(repo: Path) -> None:
    def cold() -> None:
        from worktreeport import clear_cache

        clear_cache()
        get_worktree_port(path=repo)

    assert best_median_us(cold, rounds=3, iters=30) < (
        25_000 if sys.platform.startswith("linux") else 400_000
    )  # one `git rev-parse`


@pytest.mark.slow
def test_list_with_many_worktrees(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    for n in range(40):
        git(repo, "worktree", "add", "-q", str(tmp_path / f"m{n}"), "-b", f"m{n}")
    t = time.perf_counter()
    entries = list_worktree_ports(path=repo, warn=False)
    assert time.perf_counter() - t < 1.0
    assert len(entries) == 41


def test_import_time_is_small() -> None:
    import subprocess

    out = subprocess.run(
        [sys.executable, "-X", "importtime", "-c", "import worktreeport"],
        capture_output=True,
        text=True,
        check=True,
    ).stderr
    total_us = int(out.strip().splitlines()[-1].split("|")[1])
    limit = 60_000 if sys.platform.startswith("linux") else 300_000
    assert total_us < limit, out  # generous: dominated by stdlib (subprocess, socket)
