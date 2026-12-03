from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from worktreeport import UNSAFE_PORTS, collision_probability, is_unsafe_port
from worktreeport._ports import (
    MAX_PORT,
    choose_port,
    digest,
    first_port,
    port_to_slot,
    slot_to_port,
    validate_range,
)

valid_ranges = st.integers(1, MAX_PORT).flatmap(
    lambda base: st.tuples(st.just(base), st.integers(1, MAX_PORT - base + 1))
)


def test_unsafe_table_matches_fetch_standard() -> None:
    assert len(UNSAFE_PORTS) == len(set(UNSAFE_PORTS)) == 83
    for p in (5060, 5061, 6000, 6665, 6666, 6667, 6668, 6669, 6697, 10080, 4045, 3659, 4190):
        assert is_unsafe_port(p)
    for p in (3000, 5000, 5173, 8000, 8080, 8888, 9000):
        assert not is_unsafe_port(p)


@pytest.mark.parametrize(
    ("base", "span", "match"),
    [
        (0, 10, "between 1 and 65535"),
        (65536, 1, "between 1 and 65535"),
        (-5, 10, "between 1 and 65535"),
        (8000, 0, "at least 1"),
        (8000, -1, "at least 1"),
        (65000, 1000, "exceeds 65535"),
        (65535, 2, "exceeds 65535"),
    ],
)
def test_invalid_ranges_raise_valueerror(base: int, span: int, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        validate_range(base, span, True)


@pytest.mark.parametrize("bad", [True, 8000.0, "8000", None])
def test_non_int_rejected(bad: object) -> None:
    with pytest.raises(ValueError, match="must be an int"):
        validate_range(bad, 10, True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="must be an int"):
        validate_range(8000, bad, True)  # type: ignore[arg-type]


def test_range_touching_65535_is_ok() -> None:
    assert validate_range(65535, 1, True) == 1
    assert validate_range(64536, 1000, True) == 1000


def test_all_unsafe_range_raises_only_when_skipping() -> None:
    with pytest.raises(ValueError, match="blocked by browsers"):
        validate_range(6665, 5, True)
    assert validate_range(6665, 5, False) == 5


def test_slot_mapping_skips_unsafe_in_the_middle() -> None:
    # 5999 -> 6001 hops over the blocked 6000.
    assert slot_to_port(5999, 3, 0, True) == 5999
    assert slot_to_port(5999, 3, 1, True) == 6001
    assert validate_range(5999, 3, True) == 2


@given(valid_ranges, st.booleans(), st.integers(0, 2**64 - 1), st.booleans())
def test_choose_port_in_range_and_safe(
    rng: tuple[int, int], skip: bool, h: int, reserve: bool
) -> None:
    base, span = rng
    try:
        slots = validate_range(base, span, skip)
    except ValueError:
        return  # entire range blocked: covered separately
    port = choose_port(base, span, skip, h=h, reserve_first=reserve)
    assert base <= port <= base + span - 1 <= MAX_PORT
    if skip:
        assert not is_unsafe_port(port)
    if reserve and slots > 1:
        assert port != first_port(base, span, skip)


@given(valid_ranges, st.booleans())
def test_slot_port_roundtrip(rng: tuple[int, int], skip: bool) -> None:
    base, span = rng
    try:
        slots = validate_range(base, span, skip)
    except ValueError:
        return
    for slot in {0, slots - 1, slots // 2, min(slots - 1, 7)}:
        port = slot_to_port(base, span, slot, skip)
        assert base <= port < base + span
        assert port_to_slot(base, port, skip) == slot


def test_slot_mapping_is_a_bijection_over_default_range() -> None:
    for base, span in ((8000, 1000), (5000, 2000), (1, 1500), (64536, 1000)):
        slots = validate_range(base, span, True)
        ports = [slot_to_port(base, span, s, True) for s in range(slots)]
        assert len(set(ports)) == slots
        assert ports == sorted(ports)
        assert not any(is_unsafe_port(p) for p in ports)
        assert set(ports) == {p for p in range(base, base + span) if not is_unsafe_port(p)}


def test_digest_is_stable_and_separator_safe() -> None:
    assert digest("a", "bc") != digest("ab", "c")
    # Golden values: if these change, every user's ports change (needs a major bump).
    assert digest("worktreeport/1", "", "path", "/home/dev/app") == 9777380328233602350
    assert digest("x") == 3274422879871479876


def test_digest_handles_undecodable_names() -> None:
    assert isinstance(digest("a\udcffb"), int)


def test_collision_probability_math() -> None:
    assert collision_probability(0, 1000) == 0.0
    assert collision_probability(1, 1000) == 0.0
    assert collision_probability(1001, 1000) == 1.0
    assert collision_probability(2, 1000) == pytest.approx(0.001)
    assert collision_probability(23, 365) == pytest.approx(0.5073, abs=1e-4)
    assert collision_probability(10, 1000) == pytest.approx(0.0438, abs=1e-3)
