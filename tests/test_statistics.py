"""Distribution quality of the hash -> port mapping (deterministic inputs, so not flaky)."""

from __future__ import annotations

import pytest

from worktreeport import collision_probability, is_unsafe_port
from worktreeport._core import _assign
from worktreeport._ports import first_port, validate_range

N = 200_000


def chi_square(counts: dict[int, int], bins: int, n: int) -> float:
    expected = n / bins
    seen = sum((counts.get(k, 0) - expected) ** 2 / expected for k in counts)
    missing = bins - len(counts)
    return seen + missing * expected


@pytest.mark.slow
def test_uniform_over_default_range() -> None:
    counts: dict[int, int] = {}
    for i in range(N):
        port, _ = _assign(
            "linked", f"/home/u/work/repo-{i}", None, 8000, 1000, "path", "", True, "base"
        )
        counts[port] = counts.get(port, 0) + 1
    slots = validate_range(8000, 1000, True)  # 1000 minus none unsafe in 8000..8999
    assert slots == 1000
    assert 8000 not in counts  # reserved for main
    assert all(8001 <= p <= 8999 for p in counts)
    assert len(counts) == 999
    # chi-square with 998 dof: mean 998, sd ~44.7; +-5 sd band
    chi = chi_square(counts, 999, N)
    assert 998 - 5 * 44.7 < chi < 998 + 5 * 44.7, chi
    assert max(counts.values()) < 1.3 * N / 999
    assert min(counts.values()) > 0.7 * N / 999


@pytest.mark.slow
def test_uniform_when_range_contains_unsafe_ports() -> None:
    counts: dict[int, int] = {}
    base, span = 5900, 1200  # contains 5060? no; contains 6000, 6566, 6665-6669 etc.
    for i in range(N):
        port, _ = _assign(
            "linked", f"/srv/wt/{i:x}", None, base, span, "path", "salt", True, "base"
        )
        counts[port] = counts.get(port, 0) + 1
    assert not any(is_unsafe_port(p) for p in counts)
    slots = validate_range(base, span, True)
    assert len(counts) == slots - 1
    assert first_port(base, span, True) not in counts
    chi = chi_square(counts, slots - 1, N)
    dof = slots - 2
    assert dof - 5 * (2 * dof) ** 0.5 < chi < dof + 5 * (2 * dof) ** 0.5, chi


def test_branch_keys_are_uniform_too() -> None:
    counts: dict[int, int] = {}
    for i in range(50_000):
        port, how = _assign(
            "linked", "/x", f"feature/ticket-{i}", 8000, 100, "branch", "", True, "base"
        )
        assert how == "branch"
        counts[port] = counts.get(port, 0) + 1
    assert len(counts) == 99
    assert max(counts.values()) < 1.25 * 50_000 / 99


def test_empirical_collision_rate_matches_birthday_math() -> None:
    """P(any collision among n worktrees) simulated vs the formula used in the README."""
    slots = 999  # span 1000 minus the slot reserved for main
    for n in (5, 10, 20, 40):
        trials = 4000
        hits = 0
        for t in range(trials):
            ports = {
                _assign("linked", f"/t{t}/wt{i}", None, 8000, 1000, "path", "", True, "base")[0]
                for i in range(n)
            }
            hits += len(ports) < n
        expected = collision_probability(n, slots)
        sd = (expected * (1 - expected) / trials) ** 0.5
        assert abs(hits / trials - expected) < 5 * sd + 0.002, (n, hits / trials, expected)
