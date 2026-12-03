from __future__ import annotations

import socket
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import worktreeport
from conftest import GitRunner
from worktreeport import (
    NoFreePortError,
    NotAGitRepoError,
    WorktreeCollisionWarning,
    find_free_port,
    get_worktree_port,
    is_port_free,
    is_unsafe_port,
    list_worktree_ports,
    worktree_port_info,
)
from worktreeport._core import _assign


def add_wt(git: GitRunner, repo: Path, tmp_path: Path, name: str) -> Path:
    wt = tmp_path / name
    git(repo, "worktree", "add", "-q", str(wt), "-b", name)
    return wt


# ------------------------------------------------------------ golden values


@pytest.mark.parametrize(
    ("identity", "expected"),
    [
        ("/home/dev/app", 8682),
        ("/home/dev/app-feature-login", 8866),
        ("/Users/me/code/proj/.worktrees/billing-v2", 8772),
    ],
)
def test_golden_path_ports(identity: str, expected: int) -> None:
    """Ports are a public contract: changing HASH_SCHEME/mapping needs a major bump."""
    assert _assign("linked", identity, None, 8000, 1000, "path", "", True, "base")[0] == expected


def test_golden_branch_and_salt_ports() -> None:
    assert _assign("linked", "/x", "fix-login", 8000, 1000, "branch", "", True, "base")[0] == 8572
    assert _assign("linked", "/home/dev/app", None, 3000, 100, "path", "s", True, "base")[0] == 3048


# --------------------------------------------------------------- core rules


def test_main_gets_base_port(repo: Path) -> None:
    assert get_worktree_port(path=repo) == 8000
    assert get_worktree_port(3000, path=repo) == 3000
    assert get_worktree_port(3000, span=50, path=repo, salt="anything") == 3000


def test_main_base_port_skips_unsafe_first_port(repo: Path) -> None:
    assert get_worktree_port(6000, path=repo) == 6001
    assert get_worktree_port(6000, path=repo, skip_unsafe=False) == 6000


def test_deterministic_and_idempotent(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    wt = add_wt(git, repo, tmp_path, "feat")
    first = get_worktree_port(path=wt)
    assert all(get_worktree_port(path=wt) == first for _ in range(20))
    worktreeport.clear_cache()
    assert get_worktree_port(path=wt) == first


def test_linked_never_takes_main_port(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    for n in range(25):
        wt = add_wt(git, repo, tmp_path, f"wt{n}")
        assert get_worktree_port(path=wt, span=3) != get_worktree_port(path=repo, span=3)


def test_main_hash_mode_treats_main_like_others(repo: Path) -> None:
    port = get_worktree_port(path=repo, main="hash")
    assert 8000 <= port < 9000
    assert (
        port
        == _assign(
            "main", worktree_port_info(path=repo).root, None, 8000, 1000, "path", "", True, "hash"
        )[0]
    )


def test_span_and_base_respected(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    for n in range(10):
        wt = add_wt(git, repo, tmp_path, f"s{n}")
        assert 9100 <= get_worktree_port(9100, span=7, path=wt) <= 9106
        assert get_worktree_port(65535, span=1, path=wt) == 65535


def test_salt_rerolls_and_is_stable(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    wt = add_wt(git, repo, tmp_path, "salty")
    ports = {get_worktree_port(path=wt, salt=f"s{i}") for i in range(30)}
    assert len(ports) > 15
    assert get_worktree_port(path=wt, salt="x") == get_worktree_port(path=wt, salt="x")


def test_key_branch_follows_branch_not_path(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    a = add_wt(git, repo, tmp_path, "alpha")
    p1 = get_worktree_port(path=a, key="branch")
    assert p1 == _assign("linked", "/ignored", "alpha", 8000, 1000, "branch", "", True, "base")[0]
    # a different directory holding the same branch name gets the same port
    git(repo, "worktree", "remove", "--force", str(a))
    b = tmp_path / "elsewhere-dir"
    git(repo, "worktree", "add", "-q", str(b), "alpha")
    assert get_worktree_port(path=b, key="branch") == p1
    # switching branch changes the port
    git(b, "switch", "-q", "-c", "other")
    assert (
        get_worktree_port(path=b, key="branch")
        == _assign("linked", "", "other", 8000, 1000, "branch", "", True, "base")[0]
    )


def test_key_branch_main_checkout_still_base(repo: Path) -> None:
    assert get_worktree_port(path=repo, key="branch") == 8000


def test_branch_names_with_slashes_and_unicode(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    wt = tmp_path / "slash"
    git(repo, "worktree", "add", "-q", str(wt), "-b", "feature/ünï/x")
    info = worktree_port_info(path=wt, key="branch")
    assert info.branch == "feature/ünï/x"
    assert info.key == "branch"


def test_plain_dir_fallback_and_require_git(tmp_path: Path) -> None:
    d = tmp_path / "notgit"
    d.mkdir()
    p = get_worktree_port(path=d)
    assert 8000 <= p < 9000
    assert get_worktree_port(path=d) == p
    with pytest.raises(NotAGitRepoError):
        get_worktree_port(path=d, require_git=True)
    other = tmp_path / "notgit2"
    other.mkdir()
    assert isinstance(get_worktree_port(path=other), int)


def test_default_path_is_cwd(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sub = repo / "pkg"
    sub.mkdir()
    monkeypatch.chdir(sub)
    assert get_worktree_port() == 8000
    assert worktree_port_info().root.endswith("/proj")


def test_accepts_str_and_pathlike(repo: Path) -> None:
    assert get_worktree_port(path=str(repo)) == get_worktree_port(path=repo)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"base_port": 0},
        {"base_port": 70000},
        {"base_port": 65000, "span": 1000},
        {"span": 0},
        {"key": "nope"},
        {"main": "nope"},
        {"base_port": 6665, "span": 5},
    ],
)
def test_bad_arguments_raise_valueerror(repo: Path, kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError):  # noqa: PT011
        get_worktree_port(path=repo, **kwargs)  # type: ignore[arg-type]


def test_never_returns_unsafe_ports(tmp_path: Path) -> None:
    for base in (5000, 6500, 1, 10000):
        for n in range(60):
            d = tmp_path / f"d{base}-{n}"
            d.mkdir()
            p = get_worktree_port(base, span=1100, path=d)
            assert not is_unsafe_port(p)
            assert base <= p <= base + 1099


# ------------------------------------------------------------------- listing


def test_list_matches_individual_lookups(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    wts = [add_wt(git, repo, tmp_path, f"l{n}") for n in range(5)]
    detached = tmp_path / "det"
    git(repo, "worktree", "add", "-q", "--detach", str(detached))
    entries = list_worktree_ports(path=wts[2], warn=False)
    assert len(entries) == 7
    assert entries[0].kind == "main"
    assert entries[0].port == 8000
    assert sum(e.current for e in entries) == 1
    assert next(e for e in entries if e.current).path.endswith("l2")
    for e in entries:
        assert e.port == get_worktree_port(path=e.path)
        assert e.kind == worktree_port_info(path=e.path).kind
    det = next(e for e in entries if e.path.endswith("det"))
    assert det.branch is None
    assert det.head
    assert {e.branch for e in entries if e.branch} >= {"main", "l0", "l4"}


def test_list_key_branch_consistent(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    for n in range(4):
        add_wt(git, repo, tmp_path, f"kb{n}")
    for e in list_worktree_ports(path=repo, key="branch", warn=False):
        assert e.port == get_worktree_port(path=e.path, key="branch")


def test_list_flags_locked_and_prunable(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    a = add_wt(git, repo, tmp_path, "locked-one")
    b = add_wt(git, repo, tmp_path, "gone-one")
    git(repo, "worktree", "lock", str(a))
    import shutil

    shutil.rmtree(b)
    by_name = {Path(e.path).name: e for e in list_worktree_ports(path=repo, warn=False)}
    assert by_name["locked-one"].locked
    assert by_name["gone-one"].prunable


def test_list_from_bare_skips_bare_entry(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    bare = tmp_path / "b.git"
    git(tmp_path, "clone", "-q", "--bare", str(repo), str(bare))
    wt = tmp_path / "bw"
    git(bare, "worktree", "add", "-q", str(wt), "main")
    entries = list_worktree_ports(path=bare, warn=False)
    assert [Path(e.path).name for e in entries] == ["bw"]
    # no main checkout exists, so the first linked worktree is "linked", hashed
    assert entries[0].kind == "linked"


def test_list_in_plain_dir(tmp_path: Path) -> None:
    (entries) = list_worktree_ports(path=tmp_path, warn=False)
    assert len(entries) == 1
    assert entries[0].kind == "plain"
    with pytest.raises(NotAGitRepoError):
        list_worktree_ports(path=tmp_path, require_git=True)


def test_collisions_are_detected_and_warned(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    for n in range(8):
        add_wt(git, repo, tmp_path, f"c{n}")
    # span=3 -> only 2 slots for 8 linked worktrees: collisions are certain
    with pytest.warns(WorktreeCollisionWarning, match="salt"):
        entries = list_worktree_ports(8000, span=3, path=repo)
    colliding = [e for e in entries if e.collides_with]
    assert len(colliding) == 8
    assert all(e.port != 8000 for e in colliding)
    main = entries[0]
    assert main.collides_with == ()
    for e in colliding:
        for other in e.collides_with:
            peer = next(x for x in entries if x.path == other)
            assert peer.port == e.port
            assert e.path in peer.collides_with


def test_no_warning_without_collisions(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    add_wt(git, repo, tmp_path, "solo")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        entries = list_worktree_ports(path=repo)
    assert not any(e.collides_with for e in entries)


def test_salt_can_resolve_a_collision(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    for n in range(4):
        add_wt(git, repo, tmp_path, f"r{n}")
    for salt in (f"s{i}" for i in range(200)):
        entries = list_worktree_ports(8000, span=40, path=repo, salt=salt, warn=False)
        if not any(e.collides_with for e in entries):
            return
    pytest.fail("no salt in 200 tries produced a collision-free layout (extremely unlikely)")


# ----------------------------------------------------------- find_free_port


@pytest.fixture
def occupy() -> Iterator[Callable[[int], None]]:
    socks: list[socket.socket] = []

    def hold(port: int) -> None:
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))
        s.listen()
        socks.append(s)

    yield hold
    for s in socks:
        s.close()


def test_is_port_free_detects_listener() -> None:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.listen()
    try:
        assert not is_port_free(port)
        assert not is_port_free(port, "127.0.0.1")
    finally:
        s.close()
    assert is_port_free(port)


def test_is_port_free_bad_host(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise socket.gaierror("nope")

    monkeypatch.setattr(socket, "getaddrinfo", boom)
    with pytest.raises(ValueError, match="cannot resolve"):
        is_port_free(8000, "no-such-host.invalid")


def test_find_free_port_returns_deterministic_when_free(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    wt = add_wt(git, repo, tmp_path, "freeok")
    expected = get_worktree_port(21000, span=500, path=wt)
    got = find_free_port(21000, span=500, path=wt)
    if is_port_free(expected):
        assert got == expected


def test_find_free_port_probes_forward(
    repo: Path, git: GitRunner, tmp_path: Path, occupy: Callable[[int], None]
) -> None:
    wt = add_wt(git, repo, tmp_path, "probe")
    base, span = 21600, 300
    det = get_worktree_port(base, span=span, path=wt)
    occupy(det)
    nxt = find_free_port(base, span=span, path=wt)
    assert nxt != det
    assert nxt == det + 1 or nxt == base + 1  # next slot, wrapping past the reserved base
    assert base < nxt < base + span
    assert is_port_free(nxt)


def test_find_free_port_wraps_and_never_uses_reserved_main_port(
    repo: Path,
    git: GitRunner,
    tmp_path: Path,
    occupy: Callable[[int], None],
) -> None:
    wt = add_wt(git, repo, tmp_path, "wrap")
    base, span = 22000, 4  # slots: 22000 (reserved) 22001 22002 22003
    det = get_worktree_port(base, span=span, path=wt)
    occupy(det)
    seen = {det}
    for _ in range(2):
        nxt = find_free_port(base, span=span, path=wt)
        assert nxt not in seen
        assert nxt != base
        seen.add(nxt)
        occupy(nxt)
    with pytest.raises(NoFreePortError):
        find_free_port(base, span=span, path=wt)


def test_find_free_port_main_may_use_whole_range(repo: Path, occupy: Callable[[int], None]) -> None:
    occupy(23000)
    assert find_free_port(23000, span=3, path=repo) in (23001, 23002)


def test_find_free_port_validates_args(repo: Path) -> None:
    with pytest.raises(ValueError):  # noqa: PT011
        find_free_port(70000, path=repo)
