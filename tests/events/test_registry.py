"""S6: registry and codec with golden files (plan section 2.4).

ASSUMPTIONS about the canonical dump (the plan only says "compact, canonical JSON
... a stable key order"): keys sorted alphabetically at every level, separators
",", ":" with no spaces, None fields kept as null, datetimes as ISO 8601 UTC
with a "+00:00" suffix and always six-digit microseconds (fixed width, e.g.
"2026-11-27T12:00:00.000000+00:00"). Golden files follow this and are one line each.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from pydantic import BaseModel, ValidationError

import polymake.events as events_pkg
from polymake.events.base import EventBase
from polymake.events.book import BandDelta, BandSnapshot
from polymake.events.feed import FeedStatus
from polymake.events.market import MarketDiscovered, MarketLifecycleChanged
from polymake.events.marketdata import TickSizeChanged, TradeObserved
from polymake.events.order import OrderFilled, OrderIntent, OrderRejected
from polymake.events.position import PositionSettled
from polymake.events.registry import (
    EVENT_TYPES,
    UnknownEventTypeError,
    dump_event,
    event_type_of,
    parse_event,
)
from polymake.events.risk import RiskDecision
from polymake.events.signal import SmartFlowSignal, WalletTradeSeen
from polymake.events.wallet import (
    ClosesResolved,
    SmartWalletSet,
    WalletPositionsFetched,
    WalletTradesFetched,
)
from tests.conftest import (
    make_band_delta,
    make_band_snapshot,
    make_discovered,
    make_lifecycle,
    make_trade,
    t,
)

GOLDEN = Path(__file__).resolve().parent.parent / "fixtures" / "events" / "golden"

EXPECTED_CLASS: dict[str, type[EventBase]] = {
    "market.discovered.json": MarketDiscovered,
    "market.lifecycle_changed.discovered.json": MarketLifecycleChanged,
    "market.lifecycle_changed.kickoff_moved.json": MarketLifecycleChanged,
    "market.lifecycle_changed.kickoff_unknown.json": MarketLifecycleChanged,
    "market.lifecycle_changed.suspended.json": MarketLifecycleChanged,
    "market.lifecycle_changed.resolved_normal.json": MarketLifecycleChanged,
    "market.lifecycle_changed.resolved_fifty_fifty.json": MarketLifecycleChanged,
    "book.band_snapshot.json": BandSnapshot,
    "book.band_delta.json": BandDelta,
    "trade.observed.json": TradeObserved,
    "feed.status.started.json": FeedStatus,
    "feed.status.connected.json": FeedStatus,
    "feed.status.resync_requested.json": FeedStatus,
    "feed.status.disconnected.json": FeedStatus,
    "book.tick_size_changed.json": TickSizeChanged,
    "wallet.positions_fetched.json": WalletPositionsFetched,
    "wallet.trades_fetched.json": WalletTradesFetched,
    "wallet.closes_resolved.json": ClosesResolved,
    "wallet.smart_set.json": SmartWalletSet,
    "wallet.trade_seen.json": WalletTradeSeen,
    "signal.smart_flow.json": SmartFlowSignal,
    "strategy.order_intent.json": OrderIntent,
    "execution.order_filled.json": OrderFilled,
    "execution.order_rejected.json": OrderRejected,
    "risk.decision.resized.json": RiskDecision,
    "position.settled.json": PositionSettled,
}
GOLDEN_NAMES = sorted(EXPECTED_CLASS)


def _factory_events() -> list[EventBase]:
    return [
        make_discovered(1, raw='{"id":"1"}'),
        make_lifecycle(2),
        make_lifecycle(
            3,
            from_state="watching",
            to_state="watching",
            previous_game_start_at=t(0),
            new_game_start_at=t(7200),
        ),
        make_lifecycle(
            4,
            from_state="in_play",
            to_state="resolved",
            resolution_kind="normal",
            winning_token_id="tokA",
            winning_outcome="Home",
        ),
        make_lifecycle(5, from_state="in_play", to_state="resolved", resolution_kind="fifty_fifty"),
        make_trade(9, price="0.500", size="10.50", causation_id=UUID(int=8), raw="{}"),
        make_trade(10, side=None),
        make_discovered(11, neg_risk=True),
        make_band_snapshot(local_seq=41),
        make_band_snapshot(local_seq=44, bids=(), asks=(), exchange_epoch=None, exchange_seq=None),
        make_band_delta(local_seq=43, entered=(("BUY", "0.44", "300"),)),
        make_band_delta(
            local_seq=45, best_bid="0", best_ask="1", exchange_epoch=None, exchange_seq=None
        ),
    ]


def test_event_types_exact() -> None:
    assert set(EVENT_TYPES) == {
        "market.discovered",
        "market.lifecycle_changed",
        "book.band_snapshot",
        "book.band_delta",
        "trade.observed",
        "feed.status",
        "book.tick_size_changed",
        "wallet.positions_fetched",
        "wallet.trades_fetched",
        "wallet.closes_resolved",
        "wallet.smart_set",
        "wallet.trade_seen",
        "signal.smart_flow",
        "strategy.order_intent",
        "execution.order_filled",
        "execution.order_rejected",
        "risk.decision",
        "position.settled",
    }
    assert len(EVENT_TYPES) == 18


def test_event_types_maps_to_classes_and_is_read_only() -> None:
    assert EVENT_TYPES["trade.observed"] is TradeObserved
    assert EVENT_TYPES["book.band_snapshot"] is BandSnapshot
    assert EVENT_TYPES["book.band_delta"] is BandDelta
    with pytest.raises(TypeError):
        EVENT_TYPES["x"] = TradeObserved  # type: ignore[index]  # pyright: ignore


def test_feed_status_registered() -> None:
    assert EVENT_TYPES["feed.status"] is FeedStatus
    assert EVENT_TYPES["book.tick_size_changed"] is TickSizeChanged


def test_golden_event_ids_are_unique() -> None:
    ids = [json.loads((GOLDEN / n).read_text())["event_id"] for n in GOLDEN_NAMES]
    assert len(set(ids)) == len(ids)
    new = {
        n: json.loads((GOLDEN / n).read_text())["event_id"]
        for n in GOLDEN_NAMES
        if n.startswith("feed.status.") or n == "book.tick_size_changed.json"
    }
    assert sorted(UUID(v).int for v in new.values()) == [11, 12, 13, 14, 15]


def test_sample_stream_still_round_trips() -> None:
    path = GOLDEN.parent / "phase1_sample_stream.jsonl"
    lines = path.read_text().splitlines()
    assert len(lines) == 15  # E2: the 18 legacy book lines were removed
    for line in lines:
        assert dump_event(parse_event(line)) == line


@pytest.mark.parametrize("name", GOLDEN_NAMES)
def test_golden_parses_to_expected_class(name: str) -> None:
    e = parse_event((GOLDEN / name).read_text())
    assert type(e) is EXPECTED_CLASS[name]


@pytest.mark.parametrize("name", GOLDEN_NAMES)
def test_golden_redump_byte_identical(name: str) -> None:
    text = (GOLDEN / name).read_text().rstrip("\n")
    assert dump_event(parse_event(text)) == text


@pytest.mark.parametrize("name", GOLDEN_NAMES)
def test_golden_roundtrip(name: str) -> None:
    e = parse_event((GOLDEN / name).read_bytes())
    again = parse_event(dump_event(e))
    assert again == e
    assert type(again) is type(e)


def test_every_golden_file_is_covered() -> None:
    assert sorted(p.name for p in GOLDEN.glob("*.json")) == GOLDEN_NAMES


@pytest.mark.parametrize("event", _factory_events(), ids=lambda e: f"{e.type}-{e.event_id.int}")
def test_factory_events_roundtrip(event: EventBase) -> None:
    back = parse_event(dump_event(event))
    assert back == event
    assert type(back) is type(event)


def test_trailing_zero_decimals_preserved() -> None:
    e = parse_event(dump_event(make_trade(price="0.500", size="10.50")))
    assert isinstance(e, TradeObserved)
    assert str(e.payload.price) == "0.500"
    assert str(e.payload.size) == "10.50"


def test_causation_id_survives_roundtrip() -> None:
    e = parse_event(dump_event(make_trade(causation_id=UUID(int=99))))
    assert e.causation_id == UUID(int=99)


def test_dump_is_canonical_and_compact() -> None:
    a = make_trade(1, price="0.535")
    b = make_trade(1, price="0.535")
    assert a == b
    s = dump_event(a)
    assert s == dump_event(b)
    assert '"price":"0.535"' in s
    assert "\n" not in s
    assert ": " not in s.replace('\\"', "")
    obj = json.loads(s)
    assert list(obj) == sorted(obj)


def test_dump_returns_str() -> None:
    assert isinstance(dump_event(make_trade()), str)


def test_parse_accepts_bytes_and_str() -> None:
    s = dump_event(make_trade())
    assert parse_event(s.encode()) == parse_event(s)


def test_unknown_type_raises() -> None:
    data = json.loads((GOLDEN / "trade.observed.json").read_text())
    data["type"] = "nope.nothing"
    with pytest.raises(UnknownEventTypeError) as ei:
        parse_event(json.dumps(data))
    assert isinstance(ei.value, ValueError)
    assert issubclass(UnknownEventTypeError, ValueError)


def test_parse_feed_status_body_returns_feed_status() -> None:
    e = parse_event((GOLDEN / "feed.status.connected.json").read_text())
    assert isinstance(e, FeedStatus)
    assert e.payload.token_ids == ("tokA", "tokB")


def test_feed_status_type_without_payload_is_validation_error_not_unknown() -> None:
    body = json.dumps({"type": "feed.status", "schema_version": 1})
    with pytest.raises(ValidationError) as ei:
        parse_event(body)
    assert not isinstance(ei.value, UnknownEventTypeError)


def test_feed_status_schema_version_2_rejected() -> None:
    data: dict[str, Any] = json.loads((GOLDEN / "feed.status.started.json").read_text())
    data["schema_version"] = 2
    with pytest.raises(ValidationError):
        parse_event(json.dumps(data))


def test_feed_status_unsorted_token_ids_rejected_by_parse() -> None:
    data: dict[str, Any] = json.loads((GOLDEN / "feed.status.connected.json").read_text())
    data["payload"]["token_ids"] = ["tokB", "tokA"]
    with pytest.raises(ValidationError):
        parse_event(json.dumps(data))


def test_tick_size_json_number_rejected_by_parse() -> None:
    data: dict[str, Any] = json.loads((GOLDEN / "book.tick_size_changed.json").read_text())
    data["payload"]["new_tick_size"] = 0.001
    with pytest.raises(ValidationError):
        parse_event(json.dumps(data))


def test_unknown_type_still_unknown() -> None:
    with pytest.raises(UnknownEventTypeError):
        parse_event(json.dumps({"type": "feed.statuz", "schema_version": 1}))


def test_schema_version_2_rejected() -> None:
    data: dict[str, Any] = json.loads((GOLDEN / "trade.observed.json").read_text())
    data["schema_version"] = 2
    with pytest.raises(ValidationError):
        parse_event(json.dumps(data))


def test_bad_body_rejected() -> None:
    data: dict[str, Any] = json.loads((GOLDEN / "trade.observed.json").read_text())
    del data["payload"]["token_id"]
    with pytest.raises(ValidationError):
        parse_event(json.dumps(data))


def test_json_number_price_rejected() -> None:
    data: dict[str, Any] = json.loads((GOLDEN / "trade.observed.json").read_text())
    data["payload"]["price"] = 0.5
    with pytest.raises(ValidationError):
        parse_event(json.dumps(data))


def test_event_type_of() -> None:
    assert event_type_of(TradeObserved) == "trade.observed"
    assert event_type_of(BandSnapshot) == "book.band_snapshot"
    assert event_type_of(BandDelta) == "book.band_delta"
    assert event_type_of(MarketLifecycleChanged) == "market.lifecycle_changed"


PUBLIC_NAMES = [
    # 2.1
    "UtcDatetime",
    "utc_now",
    "Price",
    "Size",
    "Side",
    "Sport",
    "Component",
    "LifecycleState",
    "ResolutionKind",
    # 2.2
    "EventBase",
    # 2.3
    "OutcomeToken",
    "MarketInfo",
    "MarketDiscovered",
    "MarketDiscoveredPayload",
    "MarketLifecycleChanged",
    "LifecyclePayload",
    "TradeObserved",
    "TradePayload",
    # market data S1
    "FeedStatus",
    "FeedStatusPayload",
    "FeedStatusKind",
    "FeedReason",
    "FeedName",
    "TickSizeChanged",
    "TickSizeChangedPayload",
    # 2.4
    "AnyEvent",
    "EVENT_TYPES",
    "event_type_of",
    "parse_event",
    "dump_event",
    "UnknownEventTypeError",
    # book-storage E1
    "BandSnapshot",
    "BandSnapshotPayload",
    "BandDelta",
    "BandDeltaPayload",
    "SideLevel",
    "PriceLevel",
    "MicroPrice",
    "MicroSize",
    "to_micros",
    "from_micros",
    # phase 2 S1
    "WalletPositionsFetched",
    "WalletTradesFetched",
    "ClosesResolved",
    "SmartWalletSet",
]


@pytest.mark.parametrize("name", PUBLIC_NAMES)
def test_public_name_importable_from_package(name: str) -> None:
    assert hasattr(events_pkg, name)


def test_zero_microsecond_ts_dumps_fixed_width() -> None:
    s = dump_event(make_trade(ts=t(0)))
    assert '"ts":"2026-11-27T12:00:00.000000+00:00"' in s
    assert "12:00:00+00:00" not in s


def test_all_datetimes_in_dump_are_fixed_width() -> None:
    import re

    for e in _factory_events():
        for m in re.findall(r'"(\d{4}-\d\d-\d\dT[^"]*)"', dump_event(e)):
            assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}\+00:00", m), m


@pytest.mark.parametrize("cls", list(EVENT_TYPES.values()), ids=list(EVENT_TYPES))
def test_payload_annotation_is_concrete_strict_model(cls: type[EventBase]) -> None:
    payload_type = cls.model_fields["payload"].annotation
    assert isinstance(payload_type, type)
    assert issubclass(payload_type, BaseModel)
    assert payload_type is not BaseModel
    assert payload_type.model_config.get("extra") == "forbid"


def test_band_goldens_carry_the_derived_event_id() -> None:
    from polymake.events.book import band_event_id

    for name in ("book.band_snapshot.json", "book.band_delta.json"):
        e = parse_event((GOLDEN / name).read_text())
        assert isinstance(e, BandSnapshot | BandDelta)
        p = e.payload
        assert e.event_id == band_event_id(p.token_id, p.run_id, p.local_seq)


def test_band_event_ids_in_a_stream_are_unique_per_token_run_seq() -> None:
    a = make_band_delta(local_seq=2)
    assert a.event_id != make_band_delta(local_seq=3).event_id
    assert a.event_id != make_band_delta(local_seq=2, token_id="tokB").event_id
    assert a.event_id == make_band_delta(local_seq=2, ts=t(5)).event_id
