from __future__ import annotations

from pathlib import Path

import pytest

from conftest import GitRunner
from worktreeport import (
    get_worktree_port,
    get_worktree_ports,
    is_unsafe_port,
    worktree_port_info,
)

BASE, SPAN = 20000, 2000


def add_wt(git: GitRunner, repo: Path, tmp_path: Path, name: str) -> Path:
    wt = tmp_path / name
    git(repo, "worktree", "add", "-q", str(wt), "-b", name)
    return wt


def test_named_port_is_deterministic_and_in_range(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    wt = add_wt(git, repo, tmp_path, "nn")
    a = get_worktree_port(BASE, span=SPAN, path=wt, name="api")
    assert a == get_worktree_port(BASE, span=SPAN, path=wt, name="api")
    assert BASE <= a < BASE + SPAN
    assert a != get_worktree_port(BASE, span=SPAN, path=wt)


def test_named_port_never_equals_default_even_in_tiny_span(repo: Path) -> None:
    default = get_worktree_port(50000, span=4, path=repo)
    for n in range(30):
        port = get_worktree_port(50000, span=4, path=repo, name=f"svc{n}")
        assert port != default
        assert 50000 <= port < 50004


def test_named_ports_in_main_are_hashed_not_base(repo: Path) -> None:
    assert get_worktree_port(BASE, span=SPAN, path=repo) == BASE
    for name in ("api", "web", "db", "cache"):
        assert get_worktree_port(BASE, span=SPAN, path=repo, name=name) != BASE


def test_get_worktree_ports_are_mutually_unique(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    wt = add_wt(git, repo, tmp_path, "uniq")
    names = [f"service-{i}" for i in range(12)]
    ports = get_worktree_ports(
        names, 50000, span=40, path=wt
    )  # 40 slots, 13 ports: clashes certain
    assert set(ports) == set(names)
    values = list(ports.values())
    assert len(set(values)) == 12
    assert get_worktree_port(50000, span=40, path=wt) not in values
    assert all(50000 <= p < 50040 for p in values)
    # deterministic and order independent
    assert get_worktree_ports(list(reversed(names)), 50000, span=40, path=wt) == ports


def test_single_name_matches_set_of_one(repo: Path) -> None:
    assert get_worktree_ports(["api"], BASE, span=SPAN, path=repo) == {
        "api": get_worktree_port(BASE, span=SPAN, path=repo, name="api")
    }


def test_named_ports_differ_between_worktrees(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    ports = {
        get_worktree_port(BASE, span=SPAN, path=add_wt(git, repo, tmp_path, f"w{i}"), name="api")
        for i in range(8)
    }
    assert len(ports) >= 7  # 8 draws from ~2000 slots; at most one coincidence


def test_named_follows_key_branch_and_salt(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    wt = add_wt(git, repo, tmp_path, "keyb")
    a = get_worktree_port(BASE, span=SPAN, path=wt, name="api", key="branch")
    git(repo, "worktree", "remove", "--force", str(wt))
    wt2 = tmp_path / "other-dir"
    git(repo, "worktree", "add", "-q", str(wt2), "keyb")
    assert get_worktree_port(BASE, span=SPAN, path=wt2, name="api", key="branch") == a
    salts = {
        get_worktree_port(BASE, span=SPAN, path=wt2, name="api", salt=str(i)) for i in range(20)
    }
    assert len(salts) > 10


def test_named_never_unsafe(repo: Path) -> None:
    for n in range(200):
        assert not is_unsafe_port(get_worktree_port(5900, span=1200, path=repo, name=f"n{n}"))


def test_span_too_small_raises(repo: Path) -> None:
    with pytest.raises(ValueError, match="too small"):
        get_worktree_ports(["a", "b", "c"], 50000, span=2, path=repo)


@pytest.mark.parametrize("bad", ["", "a\0b"])
def test_bad_names(repo: Path, bad: str) -> None:
    with pytest.raises(ValueError, match="port names"):
        get_worktree_port(path=repo, name=bad)


def test_info_exposes_named(repo: Path) -> None:
    info = worktree_port_info(BASE, span=SPAN, path=repo, names=["api", "web"])
    assert set(info.named) == {"api", "web"}
    assert info.port == BASE


def test_golden_named_port() -> None:
    from worktreeport._core import _assign

    assert _assign("linked", "/home/dev/app", None, 8000, 1000, "path", "", True, "base", "api")[
        0
    ] == (8426)
