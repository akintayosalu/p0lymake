"""Public mode's pure parts: shortening, resolving short ids, bounding queries."""

from __future__ import annotations

import pytest

from polymake.explorer.public import Ambiguous, Gate, query, resolve, scrub

W = "0x6ac5" + "0" * 32 + "4b6e"
TWIN = "0x6ac5" + "1" * 32 + "4b6e"  # the same short id as W
OTHER = "0x" + "2" * 40
CID = "0x" + "c9" * 32  # a condition id: longer hex, left alone


def test_scrub_shortens_every_address_and_hides_local_texts() -> None:
    body = {
        W: [f"wallet {W} is unknown", CID, 3, None, True],
        "x": ("0x" + W[2:].upper(), {"store": "/tmp/p.sqlite"}),
    }
    assert scrub(body, {"/tmp/p.sqlite": "(hidden)"}) == {
        "0x6ac5…4b6e": ["wallet 0x6ac5…4b6e is unknown", CID, 3, None, True],
        "x": ["0x6ac5…4b6e", {"store": "(hidden)"}],
    }


@pytest.mark.parametrize(
    ("text", "known", "expected"),
    [
        ("0x6ac5…4b6e", [W, OTHER], W),
        ("0x6AC5...4B6E", [W, OTHER], W),
        ("0x6ac5%E2%80%A64b6e", [W], W),  # a hash link the page did not decode
        (W.upper(), [OTHER], W),  # a full address is taken as is
        ("0x6ac5…4b6e", [OTHER], "0x6ac5…4b6e"),  # unknown: no wallet matches it
        ("nonsense", [W], "nonsense"),
    ],
)
def test_resolve(text: str, known: list[str], expected: str) -> None:
    assert resolve(text, known) == expected


def test_an_ambiguous_short_id_is_refused() -> None:
    with pytest.raises(Ambiguous, match="ambiguous"):
        resolve("0x6ac5…4b6e", [W, TWIN, OTHER])


CAPPED = {"limit": "500", "rank_from": "500", "rank_to": "500"}


@pytest.mark.parametrize(
    ("q", "expected"),
    [
        ({"set": "abc", "scope": "all", "orders": "all", "q": "x"}, {"q": "x"}),
        ({"limit": "100000"}, {"limit": "500"}),
        # forms the route's int() also takes ("+" arrives as a space from parse_qs)
        ({"limit": "+100000", "rank_from": " 100000", "rank_to": "100_000"}, CAPPED),
        ({"limit": "\uff19" * 6}, {"limit": "500"}),  # full-width digits
        # what int() refuses is left for the route to reject (400)
        ({"limit": "9" * 5000, "rank_to": "x"}, {"limit": "9" * 5000, "rank_to": "x"}),
        ({"limit": "20", "rank_from": "2"}, {"limit": "20", "rank_from": "2"}),
        ({"wallet": "0x6ac5…4b6e"}, {"wallet": W}),
    ],
)
def test_query_drops_ignored_params_and_caps_sizes(
    q: dict[str, str], expected: dict[str, str]
) -> None:
    assert query(q, lambda w: resolve(w, [W])) == expected


def test_the_gate_turns_away_requests_over_its_size() -> None:
    gate = Gate(2)
    with gate.slot() as a, gate.slot() as b, gate.slot() as c:
        assert (a, b, c) == (True, True, False)
    with gate.slot() as again:
        assert again
