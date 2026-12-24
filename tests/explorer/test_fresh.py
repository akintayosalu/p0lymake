"""The stale banner's thresholds."""

from __future__ import annotations

from datetime import timedelta

import pytest

from polymake.explorer.fresh import SET_MAX_AGE, STORE_MAX_AGE, Source, stale
from tests.conftest import T0

M = timedelta(minutes=1)
H = timedelta(hours=1)


@pytest.mark.parametrize(
    ("max_age", "age", "expected"),
    [
        (STORE_MAX_AGE, 29 * M, []),
        (STORE_MAX_AGE, 31 * M, ["paper is 31 min old (over 30 min). hint"]),
        (SET_MAX_AGE, 35 * H, []),
        (SET_MAX_AGE, 37 * H, ["paper is 37 h old (over 36 h). hint"]),
        (STORE_MAX_AGE, None, ["paper: none found. hint"]),
    ],
)
def test_stale_thresholds(max_age: timedelta, age: timedelta | None, expected: list[str]) -> None:
    at = None if age is None else T0 - age
    assert stale(T0, [Source("paper", at, max_age, "hint")]) == expected
