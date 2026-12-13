"""E1 criteria 3 to 6 and 10: band events, payload validation, `BandBook`, docstrings.

Plan: docs/plans/phase1-book-storage.md sections 2.2, 2.5 and 4 (BS2, BS5, BR1 to BR4).

ASSUMPTIONS where the plan is silent:
- `BAND_NS` is exported by `polymake.events.book` and equals
  `uuid5(NAMESPACE_DNS, "band.polymake")`. Stored data depends on the derived ids never
  changing, and the golden files embed them, so the value is pinned here.
- `BandBook.bids()`/`asks()` return level objects with `.price` and `.size`; order is not
  asserted (the tests sort by price). `best_bid()`/`best_ask()` return a Decimal or None.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any
from uuid import NAMESPACE_DNS, UUID, uuid5

import pytest
from pydantic import ValidationError

from polymake.events.book import (
    BAND_NS,
    BandBook,
    BandDelta,
    BandDeltaPayload,
    BandSnapshot,
    BandSnapshotPayload,
    SideLevel,
    band_event_id,
)
from polymake.events.primitives import Component, Side
from polymake.events.registry import dump_event, parse_event
from tests.conftest import RUN1, T0, make_band_delta, make_band_snapshot, t

R2 = UUID(int=200)


def _lv(side: str, price: str, size: str) -> dict[str, Any]:
    return {"side": side, "price": price, "size": size}


def _delta_payload(**kw: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "token_id": "tokA",
        "condition_id": "0xcond1",
        "run_id": RUN1,
        "local_seq": 42,
        "exchange_timestamp_ms": 1795780800123,
        "exchange_epoch": "P",
        "exchange_seq": 1001,
        "best_bid": "0.5",
        "best_ask": "0.52",
        "changes": [_lv("BUY", "0.48", "250")],
        "entered": [],
    }
    d.update(kw)
    return d


def _snap_payload(**kw: Any) -> dict[str, Any]:
    # Section 4's T6 snapshot: unsequenced, A's band after the gap resync.
    d: dict[str, Any] = {
        "token_id": "tokA",
        "condition_id": "0xcond1",
        "run_id": RUN1,
        "local_seq": 44,
        "exchange_timestamp_ms": 1795780800999,
        "exchange_epoch": None,
        "exchange_seq": None,
        "band_width": "0.05",
        "bids": [{"price": "0.44", "size": "320"}, {"price": "0.48", "size": "250"}],
        "asks": [{"price": "0.55", "size": "100"}, {"price": "0.52", "size": "150"}],
    }
    d.update(kw)
    return d


def _p(price: str, size: str) -> dict[str, str]:
    return {"price": price, "size": size}


# --- criterion 3: derived event id, envelope ----------------------------------------------


def test_band_ns_is_pinned() -> None:
    assert uuid5(NAMESPACE_DNS, "band.polymake") == BAND_NS


def test_band_event_id_is_uuid5_of_token_run_seq() -> None:
    got = band_event_id("A", RUN1, 42)
    assert got == uuid5(BAND_NS, f"A:{RUN1}:42")
    assert got.version == 5
    assert got == band_event_id("A", RUN1, 42)
    assert len({got, band_event_id("B", RUN1, 42), band_event_id("A", R2, 42)}) == 3
    assert got != band_event_id("A", RUN1, 43)


def test_delta_create_sets_derived_event_id() -> None:
    payload = BandDeltaPayload.model_validate(_delta_payload(token_id="A"))
    e = BandDelta.create(T0, payload)
    assert e.event_id == band_event_id("A", RUN1, 42)
    assert e.type == "book.band_delta"
    assert e.schema_version == 1
    assert e.source is Component.MARKETDATA
    assert e.correlation_id is None
    assert e.causation_id is None
    assert e.ts == T0


def test_snapshot_create_sets_derived_event_id() -> None:
    payload = BandSnapshotPayload.model_validate(_snap_payload(token_id="A", local_seq=44))
    e = BandSnapshot.create(T0, payload)
    assert e.event_id == band_event_id("A", RUN1, 44)
    assert e.type == "book.band_snapshot"
    assert e.schema_version == 1
    assert e.source is Component.MARKETDATA
    assert e.correlation_id is None
    assert e.causation_id is None


def test_delta_with_the_derived_id_builds_directly() -> None:
    payload = BandDeltaPayload.model_validate(_delta_payload(token_id="A"))
    e = BandDelta(
        event_id=band_event_id("A", RUN1, 42),
        ts=T0,
        source=Component.MARKETDATA,
        payload=payload,
    )
    assert e == BandDelta.create(T0, payload)


def _delta_event_kwargs(**kw: Any) -> dict[str, Any]:
    payload = BandDeltaPayload.model_validate(_delta_payload(token_id="A"))
    base: dict[str, Any] = {
        "event_id": band_event_id("A", RUN1, 42),
        "ts": T0,
        "source": Component.MARKETDATA,
        "payload": payload,
    }
    base.update(kw)
    return base


@pytest.mark.parametrize(
    "override",
    [
        {"event_id": UUID(int=1)},
        {"event_id": band_event_id("A", RUN1, 43)},
        {"correlation_id": UUID(int=5)},
        {"causation_id": UUID(int=5)},
        {"source": Component.DISCOVERY},
    ],
    ids=["other-id", "other-seq-id", "correlation", "causation", "source-discovery"],
)
def test_delta_envelope_violations_raise(override: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        BandDelta(**_delta_event_kwargs(**override))


@pytest.mark.parametrize(
    "override",
    [
        {"event_id": UUID(int=1)},
        {"correlation_id": UUID(int=5)},
        {"causation_id": UUID(int=5)},
        {"source": Component.DISCOVERY},
    ],
    ids=["other-id", "correlation", "causation", "source-discovery"],
)
def test_snapshot_envelope_violations_raise(override: dict[str, Any]) -> None:
    payload = BandSnapshotPayload.model_validate(_snap_payload(token_id="A"))
    kw: dict[str, Any] = {
        "event_id": band_event_id("A", RUN1, 44),
        "ts": T0,
        "source": Component.MARKETDATA,
        "payload": payload,
    }
    kw.update(override)
    with pytest.raises(ValidationError):
        BandSnapshot(**kw)


def test_schema_version_must_be_one() -> None:
    data = parse_event(dump_event(make_band_delta())).model_dump(mode="json")
    data["schema_version"] = 2
    with pytest.raises(ValidationError):
        BandDelta.model_validate(data)


def test_factories_round_trip_through_the_codec() -> None:
    for e in (make_band_delta(), make_band_snapshot()):
        back = parse_event(dump_event(e))
        assert back == e
        assert type(back) is type(e)


def test_parse_rejects_a_tampered_event_id() -> None:
    data = parse_event(dump_event(make_band_delta())).model_dump(mode="json")
    data["event_id"] = str(UUID(int=77))
    with pytest.raises(ValidationError):
        parse_event(json.dumps(data))


# --- criterion 4: delta payload ------------------------------------------------------------


def test_valid_delta_payload_builds() -> None:
    p = BandDeltaPayload.model_validate(_delta_payload())
    assert p.local_seq == 42
    assert p.changes == (SideLevel(side=Side.BUY, price=Decimal("0.48"), size=Decimal("250")),)
    assert p.entered == ()
    assert p.best_bid == Decimal("0.5")


def test_delta_entered_defaults_to_empty() -> None:
    d = _delta_payload()
    del d["entered"]
    assert BandDeltaPayload.model_validate(d).entered == ()


def test_delta_changes_empty_raises() -> None:
    with pytest.raises(ValidationError):
        BandDeltaPayload.model_validate(_delta_payload(changes=[]))


def test_delta_size_zero_change_is_a_removal_and_builds() -> None:
    p = BandDeltaPayload.model_validate(_delta_payload(changes=[_lv("BUY", "0.5", "0")]))
    assert p.changes[0].size == 0


def test_delta_duplicate_side_price_in_changes_raises() -> None:
    with pytest.raises(ValidationError):
        BandDeltaPayload.model_validate(
            _delta_payload(changes=[_lv("BUY", "0.48", "250"), _lv("BUY", "0.48", "10")])
        )


def test_delta_same_price_on_opposite_sides_is_not_a_duplicate() -> None:
    p = BandDeltaPayload.model_validate(
        _delta_payload(changes=[_lv("BUY", "0.5", "10"), _lv("SELL", "0.5", "10")])
    )
    assert len(p.changes) == 2


def test_delta_duplicate_side_price_in_entered_raises() -> None:
    with pytest.raises(ValidationError):
        BandDeltaPayload.model_validate(
            _delta_payload(entered=[_lv("BUY", "0.44", "300"), _lv("BUY", "0.44", "1")])
        )


def test_delta_entered_with_size_zero_raises() -> None:
    with pytest.raises(ValidationError):
        BandDeltaPayload.model_validate(_delta_payload(entered=[_lv("BUY", "0.44", "0")]))


def test_delta_entered_positive_builds() -> None:
    p = BandDeltaPayload.model_validate(_delta_payload(entered=[_lv("BUY", "0.44", "300")]))
    assert p.entered[0].price == Decimal("0.44")


@pytest.mark.parametrize(
    ("epoch", "seq"), [("P", None), (None, 1001)], ids=["epoch-only", "seq-only"]
)
def test_delta_epoch_and_seq_are_both_or_neither(epoch: str | None, seq: int | None) -> None:
    with pytest.raises(ValidationError):
        BandDeltaPayload.model_validate(_delta_payload(exchange_epoch=epoch, exchange_seq=seq))


def test_delta_unsequenced_epoch_and_seq_both_none_builds() -> None:
    p = BandDeltaPayload.model_validate(_delta_payload(exchange_epoch=None, exchange_seq=None))
    assert p.exchange_epoch is None
    assert p.exchange_seq is None


def test_delta_negative_exchange_seq_raises() -> None:
    with pytest.raises(ValidationError):
        BandDeltaPayload.model_validate(_delta_payload(exchange_seq=-1))


def test_delta_exchange_seq_zero_builds() -> None:
    assert BandDeltaPayload.model_validate(_delta_payload(exchange_seq=0)).exchange_seq == 0


@pytest.mark.parametrize("seq", [0, -1])
def test_delta_local_seq_must_be_at_least_one(seq: int) -> None:
    with pytest.raises(ValidationError):
        BandDeltaPayload.model_validate(_delta_payload(local_seq=seq))


def test_delta_exchange_timestamp_ms_non_negative_or_none() -> None:
    assert BandDeltaPayload.model_validate(_delta_payload(exchange_timestamp_ms=None))
    assert BandDeltaPayload.model_validate(_delta_payload(exchange_timestamp_ms=0))
    with pytest.raises(ValidationError):
        BandDeltaPayload.model_validate(_delta_payload(exchange_timestamp_ms=-1))


def test_delta_sentinel_best_prices_build() -> None:
    p = BandDeltaPayload.model_validate(_delta_payload(best_bid="0", best_ask="1"))
    assert p.best_bid == 0
    assert p.best_ask == 1


def test_delta_best_prices_may_be_none() -> None:
    p = BandDeltaPayload.model_validate(_delta_payload(best_bid=None, best_ask=None))
    assert p.best_bid is None
    assert p.best_ask is None


@pytest.mark.parametrize("field", ["best_bid", "best_ask"])
def test_delta_best_price_more_than_six_dp_raises(field: str) -> None:
    with pytest.raises(ValidationError):
        BandDeltaPayload.model_validate(_delta_payload(**{field: "0.5000001"}))


def test_delta_level_price_more_than_six_dp_or_float_raises() -> None:
    with pytest.raises(ValidationError):
        BandDeltaPayload.model_validate(_delta_payload(changes=[_lv("BUY", "0.4800001", "1")]))
    with pytest.raises(ValidationError):
        BandDeltaPayload.model_validate(
            _delta_payload(changes=[{"side": "BUY", "price": 0.48, "size": "1"}])
        )


def test_delta_payload_is_frozen_and_forbids_extra() -> None:
    p = BandDeltaPayload.model_validate(_delta_payload())
    with pytest.raises(ValidationError):
        p.local_seq = 9  # type: ignore[misc]  # pyright: ignore
    with pytest.raises(ValidationError):
        BandDeltaPayload.model_validate(_delta_payload(hash="0xabc"))
    with pytest.raises(ValidationError):
        BandDeltaPayload.model_validate(_delta_payload(raw="{}"))


# --- criterion 5: snapshot payload ---------------------------------------------------------


def test_section4_t6_snapshot_builds() -> None:
    p = BandSnapshotPayload.model_validate(_snap_payload())
    assert [(x.price, x.size) for x in p.bids] == [
        (Decimal("0.44"), Decimal("320")),
        (Decimal("0.48"), Decimal("250")),
    ]
    assert [(x.price, x.size) for x in p.asks] == [
        (Decimal("0.55"), Decimal("100")),
        (Decimal("0.52"), Decimal("150")),
    ]
    assert p.band_width == Decimal("0.05")
    assert p.exchange_seq is None
    assert p.exchange_epoch is None


def test_snapshot_empty_sides_build() -> None:
    assert BandSnapshotPayload.model_validate(_snap_payload(bids=[], asks=[]))
    only_asks = BandSnapshotPayload.model_validate(_snap_payload(bids=[]))
    assert only_asks.bids == ()
    only_bids = BandSnapshotPayload.model_validate(_snap_payload(asks=[]))
    assert only_bids.asks == ()


def test_snapshot_unsorted_bids_raise() -> None:
    with pytest.raises(ValidationError):
        BandSnapshotPayload.model_validate(
            _snap_payload(bids=[_p("0.48", "250"), _p("0.44", "320")])
        )


def test_snapshot_unsorted_asks_raise() -> None:
    with pytest.raises(ValidationError):
        BandSnapshotPayload.model_validate(
            _snap_payload(asks=[_p("0.52", "150"), _p("0.55", "100")])
        )


def test_snapshot_duplicate_prices_raise() -> None:
    with pytest.raises(ValidationError):
        BandSnapshotPayload.model_validate(_snap_payload(bids=[_p("0.48", "1"), _p("0.48", "2")]))
    with pytest.raises(ValidationError):
        BandSnapshotPayload.model_validate(_snap_payload(asks=[_p("0.52", "1"), _p("0.52", "2")]))


def test_snapshot_level_outside_band_raises() -> None:
    # best bid 0.48, W 0.05: the floor is 0.43.
    with pytest.raises(ValidationError):
        BandSnapshotPayload.model_validate(_snap_payload(bids=[_p("0.40", "9"), _p("0.48", "250")]))
    with pytest.raises(ValidationError):
        BandSnapshotPayload.model_validate(
            _snap_payload(bids=[_p("0.4299", "9"), _p("0.48", "250")])
        )
    # best ask 0.52: the ceiling is 0.57.
    with pytest.raises(ValidationError):
        BandSnapshotPayload.model_validate(_snap_payload(asks=[_p("0.60", "9"), _p("0.52", "150")]))
    with pytest.raises(ValidationError):
        BandSnapshotPayload.model_validate(
            _snap_payload(asks=[_p("0.5701", "9"), _p("0.52", "150")])
        )


def test_snapshot_level_exactly_at_band_edge_builds() -> None:
    assert BandSnapshotPayload.model_validate(
        _snap_payload(bids=[_p("0.43", "9"), _p("0.48", "250")])
    )
    assert BandSnapshotPayload.model_validate(
        _snap_payload(asks=[_p("0.57", "9"), _p("0.52", "150")])
    )


def test_snapshot_level_of_size_zero_raises() -> None:
    with pytest.raises(ValidationError):
        BandSnapshotPayload.model_validate(_snap_payload(bids=[_p("0.44", "0"), _p("0.48", "250")]))
    with pytest.raises(ValidationError):
        BandSnapshotPayload.model_validate(_snap_payload(asks=[_p("0.55", "100"), _p("0.52", "0")]))


@pytest.mark.parametrize("width", ["0", "1.5", "-0.05", "0.0000001"])
def test_snapshot_bad_band_width_raises(width: str) -> None:
    with pytest.raises(ValidationError):
        BandSnapshotPayload.model_validate(_snap_payload(band_width=width))


def test_snapshot_band_width_one_micro_builds() -> None:
    p = BandSnapshotPayload.model_validate(
        _snap_payload(band_width="0.000001", bids=[_p("0.48", "250")], asks=[_p("0.52", "150")])
    )
    assert p.band_width == Decimal("0.000001")


def test_snapshot_local_seq_must_be_at_least_one() -> None:
    with pytest.raises(ValidationError):
        BandSnapshotPayload.model_validate(_snap_payload(local_seq=0))


def test_snapshot_empty_side_holds_every_price_on_the_other_side_is_still_banded() -> None:
    # An empty side has no best price, so it imposes nothing; the populated side is checked.
    with pytest.raises(ValidationError):
        BandSnapshotPayload.model_validate(
            _snap_payload(bids=[], asks=[_p("0.90", "1"), _p("0.52", "150")])
        )


def test_snapshot_payload_is_frozen_and_forbids_extra() -> None:
    p = BandSnapshotPayload.model_validate(_snap_payload())
    with pytest.raises(ValidationError):
        p.local_seq = 9  # type: ignore[misc]  # pyright: ignore
    with pytest.raises(ValidationError):
        BandSnapshotPayload.model_validate(_snap_payload(raw="{}"))


# --- criterion 6: BandBook (section 4 worked example for A) --------------------------------


def _levels(levels: Any) -> list[tuple[Decimal, Decimal]]:
    return sorted((Decimal(x.price), Decimal(x.size)) for x in levels)


def _d(price: str, size: str) -> tuple[Decimal, Decimal]:
    return (Decimal(price), Decimal(size))


def _section4_before() -> Any:
    # Full book bids 0.40x500, 0.44x300, 0.48x200, 0.50x100 / asks 0.52x150, 0.55x100, 0.60x400,
    # restricted to W = 0.05: bids >= 0.45, asks <= 0.57.
    return make_band_snapshot(
        ts=t(0),
        local_seq=41,
        bids=(("0.48", "200"), ("0.5", "100")),
        asks=(("0.55", "100"), ("0.52", "150")),
        exchange_seq=1000,
    )


def test_bandbook_starts_without_a_base() -> None:
    b = BandBook()
    assert b.has_base is False
    assert b.run_id is None
    assert _levels(b.bids()) == []
    assert _levels(b.asks()) == []
    assert b.best_bid() is None
    assert b.best_ask() is None


def test_bandbook_reproduces_section4_for_a() -> None:
    b = BandBook()
    b.apply(_section4_before())
    assert b.has_base is True
    assert b.run_id == RUN1
    assert _levels(b.bids()) == [_d("0.48", "200"), _d("0.50", "100")]
    assert _levels(b.asks()) == [_d("0.52", "150"), _d("0.55", "100")]
    assert b.best_bid() == Decimal("0.50")
    assert b.best_ask() == Decimal("0.52")

    # Frame 1 (local_seq 42): BUY 0.48 -> 250, recorded; 0.40 -> 650 is out of band, not recorded.
    b.apply(
        make_band_delta(
            ts=t(1),
            local_seq=42,
            changes=(("BUY", "0.48", "250"),),
            best_bid="0.5",
            best_ask="0.52",
            exchange_seq=1002,
        )
    )
    assert _levels(b.bids()) == [_d("0.48", "250"), _d("0.50", "100")]
    assert _levels(b.asks()) == [_d("0.52", "150"), _d("0.55", "100")]

    # Frame 2 (local_seq 43): BUY 0.50 -> 0; band floor drops to 0.43, so 0.44x300 enters.
    b.apply(
        make_band_delta(
            ts=t(2),
            local_seq=43,
            changes=(("BUY", "0.5", "0"),),
            entered=(("BUY", "0.44", "300"),),
            best_bid="0.48",
            best_ask="0.52",
            exchange_seq=1003,
        )
    )
    assert _levels(b.bids()) == [_d("0.44", "300"), _d("0.48", "250")]
    assert _levels(b.asks()) == [_d("0.52", "150"), _d("0.55", "100")]
    assert b.best_bid() == Decimal("0.48")
    assert b.best_ask() == Decimal("0.52")


def test_bandbook_t6_snapshot_replaces_both_sides() -> None:
    b = BandBook()
    b.apply(_section4_before())
    b.apply(
        make_band_snapshot(
            ts=t(6),
            local_seq=44,
            bids=(("0.44", "320"), ("0.48", "250")),
            asks=(("0.55", "100"), ("0.52", "150")),
            exchange_epoch=None,
            exchange_seq=None,
        )
    )
    assert _levels(b.bids()) == [_d("0.44", "320"), _d("0.48", "250")]
    assert _levels(b.asks()) == [_d("0.52", "150"), _d("0.55", "100")]


def test_bandbook_ignores_a_delta_without_a_base() -> None:
    b = BandBook()
    b.apply(make_band_delta(local_seq=42))
    assert b.has_base is False
    assert _levels(b.bids()) == []
    assert _levels(b.asks()) == []
    # ...and a later snapshot still establishes a base.
    b.apply(_section4_before())
    assert b.has_base is True


def test_bandbook_prunes_on_a_new_best_bid() -> None:
    b = BandBook()
    b.apply(_section4_before())
    b.apply(
        make_band_delta(
            local_seq=42,
            changes=(("BUY", "0.6", "100"),),
            best_bid="0.6",
            best_ask="0.52",
        )
    )
    # Bids below 0.60 - 0.05 = 0.55 are pruned (0.48 and 0.50); asks are within 0.52 + 0.05.
    assert _levels(b.bids()) == [_d("0.60", "100")]
    assert _levels(b.asks()) == [_d("0.52", "150"), _d("0.55", "100")]
    assert b.best_bid() == Decimal("0.60")


def test_bandbook_prunes_asks_on_a_new_best_ask() -> None:
    b = BandBook()
    b.apply(_section4_before())
    b.apply(
        make_band_delta(
            local_seq=42,
            changes=(("SELL", "0.46", "70"),),
            best_bid="0.5",
            best_ask="0.46",
        )
    )
    # Asks above 0.46 + 0.05 = 0.51 are pruned.
    assert _levels(b.asks()) == [_d("0.46", "70")]
    assert _levels(b.bids()) == [_d("0.48", "200"), _d("0.50", "100")]


def test_bandbook_prune_boundary_is_inclusive() -> None:
    b = BandBook()
    b.apply(_section4_before())
    # New best bid 0.53: floor 0.48 is kept (inclusive), 0.4799 would not be.
    b.apply(make_band_delta(local_seq=42, changes=(("BUY", "0.53", "5"),), best_bid="0.53"))
    assert _levels(b.bids()) == [_d("0.48", "200"), _d("0.50", "100"), _d("0.53", "5")]


def test_bandbook_clears_the_base_on_another_run_id() -> None:
    b = BandBook()
    b.apply(_section4_before())
    b.apply(make_band_delta(local_seq=1, run_id=R2, changes=(("BUY", "0.49", "5"),)))
    assert b.has_base is False
    assert b.run_id is None
    assert _levels(b.bids()) == []
    assert _levels(b.asks()) == []
    # A same-run delta afterwards is also ignored: the base is gone until the next snapshot.
    b.apply(make_band_delta(local_seq=43, changes=(("BUY", "0.49", "5"),)))
    assert b.has_base is False
    assert _levels(b.bids()) == []


def test_bandbook_snapshot_of_a_new_run_replaces_everything() -> None:
    b = BandBook()
    b.apply(_section4_before())
    b.apply(
        make_band_snapshot(
            local_seq=1,
            run_id=R2,
            bids=(("0.3", "10"),),
            asks=(("0.33", "20"),),
            exchange_epoch=None,
            exchange_seq=None,
        )
    )
    assert b.has_base is True
    assert b.run_id == R2
    assert _levels(b.bids()) == [_d("0.30", "10")]
    assert _levels(b.asks()) == [_d("0.33", "20")]


def test_bandbook_snapshot_sets_the_band_width_used_for_pruning() -> None:
    b = BandBook()
    b.apply(
        make_band_snapshot(
            band_width="0.01",
            bids=(("0.49", "10"), ("0.5", "20")),
            asks=(("0.51", "10"),),
        )
    )
    b.apply(
        make_band_delta(
            local_seq=42, changes=(("BUY", "0.52", "5"),), best_bid="0.52", best_ask="0.53"
        )
    )
    # W = 0.01: floor 0.51 prunes 0.49 and 0.50.
    assert _levels(b.bids()) == [_d("0.52", "5")]


def test_bandbook_empty_side_snapshot() -> None:
    b = BandBook()
    b.apply(make_band_snapshot(bids=(), asks=(("0.52", "150"),)))
    assert b.has_base is True
    assert b.best_bid() is None
    assert b.best_ask() == Decimal("0.52")
    # A level arriving on the empty side is simply added.
    b.apply(make_band_delta(local_seq=42, changes=(("BUY", "0.1", "5"),), best_bid="0.1"))
    assert _levels(b.bids()) == [_d("0.10", "5")]


def test_bandbook_removal_of_the_last_level_empties_the_side() -> None:
    b = BandBook()
    b.apply(make_band_snapshot(bids=(("0.48", "10"),), asks=(("0.52", "5"),)))
    b.apply(make_band_delta(local_seq=42, changes=(("BUY", "0.48", "0"),), best_bid="0"))
    assert _levels(b.bids()) == []
    assert b.best_bid() is None


# --- criterion 10: docstrings --------------------------------------------------------------


@pytest.mark.parametrize("cls", [BandDelta], ids=["BandDelta"])
def test_band_delta_docstring_states_the_semantics(cls: type) -> None:
    doc = cls.__doc__
    assert doc is not None
    assert "CF21" in doc
    low = doc.lower()
    assert "sequence gate" in low
    assert "exchange_seq" in low
    assert "gap test" in low


# --- review N4, N7 ----------------------------------------------------------------------------


@pytest.mark.parametrize("seq", [1001, None], ids=["with-seq", "without-seq"])
def test_delta_empty_exchange_epoch_raises(seq: int | None) -> None:
    with pytest.raises(ValidationError):
        BandDeltaPayload.model_validate(_delta_payload(exchange_epoch="", exchange_seq=seq))


def test_snapshot_empty_exchange_epoch_raises() -> None:
    with pytest.raises(ValidationError):
        BandSnapshotPayload.model_validate(_snap_payload(exchange_epoch="", exchange_seq=5))


def test_bandbook_documented_order_is_bids_ascending_asks_descending() -> None:
    b = BandBook()
    b.apply(_section4_before())
    assert [(Decimal(x.price), Decimal(x.size)) for x in b.bids()] == [
        _d("0.48", "200"),
        _d("0.50", "100"),
    ]
    assert [(Decimal(x.price), Decimal(x.size)) for x in b.asks()] == [
        _d("0.55", "100"),
        _d("0.52", "150"),
    ]
    # Order is kept after deltas too (frame 2 of section 4).
    b.apply(
        make_band_delta(
            local_seq=42,
            changes=(("BUY", "0.5", "0"),),
            entered=(("BUY", "0.44", "300"),),
            best_bid="0.48",
        )
    )
    assert [Decimal(x.price) for x in b.bids()] == [Decimal("0.44"), Decimal("0.48")]
    assert [Decimal(x.price) for x in b.asks()] == [Decimal("0.55"), Decimal("0.52")]
