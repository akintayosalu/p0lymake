"""Offline checks of the pure matching helpers in ``scripts/spike_join_lag.py``.

The script itself touches the network and is operator-run; these tests only import it
(no I/O at import time) and exercise the WS-trade to Data-API-row matching.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "spike_join_lag.py"
TS_MS = 1_797_341_554_682  # WS timestamp (ms); API rows carry epoch seconds
RECV = datetime(2026, 12, 16, 20, 0, 0, tzinfo=UTC)
TOKEN = "3957"


@pytest.fixture(scope="module")
def spike() -> ModuleType:
    spec = importlib.util.spec_from_file_location("spike_join_lag", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look the module up while building
    spec.loader.exec_module(module)
    return module


def ws(
    spike: ModuleType,
    size: str = "1.538462",
    price: str = "0.65",
    side: str = "BUY",
    recv: datetime = RECV,
) -> Any:
    """One WS fill (a ``last_trade_price`` event)."""
    return spike.WsTrade(
        asset_id=TOKEN,
        condition_id="0xcfaa",
        side=side,
        price=Decimal(price),
        size=Decimal(size),
        ts_ms=TS_MS,
        recv=recv,
    )


def order(spike: ModuleType, *fills: Any) -> Any:
    """A taker order from the given fills (one default fill when none are given)."""
    return spike.to_order(list(fills) or [ws(spike)])


def row(
    spike: ModuleType,
    size: str = "1.54",
    price: str = "0.65",
    side: str = "BUY",
    ts: int = TS_MS // 1000,
    wallet: str = "0xa",
    token: str = TOKEN,
) -> Any:
    return spike.ApiRow(
        proxy_wallet=wallet,
        side=side,
        token_id=token,
        size=Decimal(size),
        price=Decimal(price),
        timestamp=ts,
        transaction_hash="0xtx",
    )


def test_one_candidate_is_matched(spike: ModuleType) -> None:
    good = row(spike)
    others = [
        row(spike, side="SELL"),
        row(spike, price="0.66"),
        row(spike, token="other"),
        row(spike, size="5"),
    ]
    outcome, found = spike.classify(order(spike), [*others, good])
    assert outcome == "matched"
    assert found == [good]


def test_two_candidates_are_ambiguous(spike: ModuleType) -> None:
    rows = [row(spike, wallet="0xa"), row(spike, wallet="0xb", size="1.5385")]
    outcome, found = spike.classify(order(spike), rows)
    assert outcome == "ambiguous"
    assert len(found) == 2


def test_no_candidate_is_none(spike: ModuleType) -> None:
    outcome, found = spike.classify(order(spike), [row(spike, side="SELL")])
    assert (outcome, found) == ("none", [])
    assert spike.classify(order(spike), [])[0] == "none"


@pytest.mark.parametrize(
    ("ws_size", "api_size", "close"),
    [
        ("1.538462", "1.54", True),  # 6 dp vs 2 dp: within the 0.01 floor
        ("1", "1.01", True),  # exactly the 0.01 floor
        ("1", "1.02", False),  # over the floor (0.5 % of 1 is below it)
        ("1000", "1005", True),  # exactly 0.5 %
        ("1000", "1005.01", False),
        ("1000", "994.99", False),
    ],
)
def test_size_tolerance(spike: ModuleType, ws_size: str, api_size: str, close: bool) -> None:
    assert spike.size_close(Decimal(ws_size), Decimal(api_size)) is close
    outcome, _ = spike.classify(order(spike, ws(spike, size=ws_size)), [row(spike, size=api_size)])
    assert outcome == ("matched" if close else "none")


@pytest.mark.parametrize(
    ("offset_s", "inside"),
    # WS at ...554.682 s; API rows at whole seconds. Window is +-3 s.
    [(0, True), (3, True), (4, False), (-2, True), (-3, False)],
)
def test_time_window(spike: ModuleType, offset_s: int, inside: bool) -> None:
    api = row(spike, ts=TS_MS // 1000 + offset_s)
    outcome, _ = spike.classify(order(spike), [api])
    assert outcome == ("matched" if inside else "none")


def test_price_compares_as_decimal(spike: ModuleType) -> None:
    item = json.loads(
        '{"proxy_wallet":"0xa","side":"buy","token_id":"3957","size":1.54,'
        '"price":0.650,"timestamp":1797341554,"transaction_hash":"0xtx"}',
        parse_float=Decimal,
    )
    api = spike.parse_api_row(item)
    assert api is not None and api.side == "BUY"
    assert spike.classify(order(spike), [api])[0] == "matched"


def test_parse_ws_trades_reads_objects_and_arrays(spike: ModuleType) -> None:
    trade = {
        "event_type": "last_trade_price",
        "market": "0xcfaa",
        "asset_id": TOKEN,
        "price": "0.65",
        "size": "1.538462",
        "fee_rate_bps": "0",
        "side": "BUY",
        "timestamp": str(TS_MS),
        "transaction_hash": "",
    }
    book = {"event_type": "book", "asset_id": TOKEN}
    assert spike.parse_ws_trades(json.dumps(trade), RECV) == [ws(spike)]
    assert spike.parse_ws_trades(json.dumps([book, trade, trade]), RECV) == [ws(spike)] * 2
    assert spike.parse_ws_trades("PONG", RECV) == []


def test_tracker_records_lag_and_claims_rows(spike: ModuleType, tmp_path: Path) -> None:
    tracker = spike.Tracker(tmp_path, 300)
    tracker.add_ws(ws(spike))
    second = dataclasses.replace(ws(spike), ts_ms=TS_MS + 1)  # another order
    tracker.add_ws(second)  # an identical order: must not reuse the claimed row
    tracker.add_rows([row(spike)], RECV + timedelta(seconds=7))
    tracker.resolve(RECV + timedelta(seconds=8))
    assert tracker.counts["matched"] == 1
    assert len(tracker.pending) == 1
    tracker.resolve(RECV + timedelta(seconds=301))
    tracker.close()
    summary = tracker.summary()
    assert summary["orders"] == 2 and summary["fills"] == 2
    assert summary["counts"] == {
        "matched": 1,
        "price_rule_equal": 1,
        "unmatched": 1,
        "pending_at_end": 0,
    }
    assert summary["matched_pct"] == 50.0
    assert summary["lag_s"]["p50"] == 7.0
    lines = (tmp_path / "matches.jsonl").read_text().splitlines()
    assert [json.loads(x)["outcome"] for x in lines] == ["matched", "unmatched"]


def test_fills_group_into_one_order(spike: ModuleType) -> None:
    # Seen live: WS fills 104.77 + 99.03 at one ts_ms = one API row of size 203.80.
    a = ws(spike, size="104.77", price="0.8")
    b = ws(spike, size="99.03", price="0.8", recv=RECV + timedelta(milliseconds=1))
    other_side = ws(spike, size="5", price="0.2", side="SELL")
    orders = spike.group_fills([a, other_side, b])
    assert len(orders) == 2
    buy = orders[0]
    assert (buy.side, buy.fills) == ("BUY", 2)
    assert (buy.size, buy.price) == (Decimal("203.80"), Decimal("0.8"))
    assert buy.prices == (Decimal("0.8"),) and not buy.multi_price
    assert (buy.first_recv, buy.last_recv) == (RECV, RECV + timedelta(milliseconds=1))
    assert orders[1].side == "SELL" and orders[1].fills == 1


def test_multi_price_order_uses_size_weighted_average(spike: ModuleType) -> None:
    o = order(spike, ws(spike, size="30", price="0.60"), ws(spike, size="10", price="0.64"))
    assert o.multi_price
    assert o.size == Decimal("40")
    assert o.price == Decimal("0.61")  # (30 * 0.60 + 10 * 0.64) / 40
    assert o.prices == (Decimal("0.60"), Decimal("0.64"))


def test_summed_order_matches_one_api_row(spike: ModuleType) -> None:
    o = order(spike, ws(spike, size="104.77", price="0.8"), ws(spike, size="99.03", price="0.8"))
    api = row(spike, size="203.80", price="0.8")
    assert spike.classify(o, [api, row(spike, size="104.77", price="0.8")]) == ("matched", [api])
    assert spike.price_rule(o, api) == "equal"
    # A single fill alone does not match the order-sized row.
    assert spike.classify(order(spike, ws(spike, size="104.77", price="0.8")), [api])[0] == "none"


@pytest.mark.parametrize(
    ("api_price", "rule"),
    [
        ("0.61", "vwap"),  # the size-weighted average
        ("0.611", "vwap"),  # within 0.001 of it
        ("0.6089", None),  # just outside
        ("0.64", "fill"),  # equal to a fill price
        ("0.62", None),
    ],
)
def test_multi_price_rules(spike: ModuleType, api_price: str, rule: str | None) -> None:
    o = order(spike, ws(spike, size="30", price="0.60"), ws(spike, size="10", price="0.64"))
    api = row(spike, size="40", price=api_price)
    assert spike.price_rule(o, api) == rule
    assert spike.classify(o, [api])[0] == ("none" if rule is None else "matched")


def test_multi_price_rule_both(spike: ModuleType) -> None:
    o = order(spike, ws(spike, size="1", price="0.600"), ws(spike, size="1000", price="0.601"))
    assert spike.price_rule(o, row(spike, size="1001", price="0.601")) == "vwap+fill"


def test_single_price_order_needs_equal_price(spike: ModuleType) -> None:
    assert spike.price_rule(order(spike), row(spike, price="0.6505")) is None


def test_api_float_noise_still_counts_as_equal(spike: ModuleType) -> None:
    # The Data API returns 0.6499999999 for 0.65 (float noise); it must still match.
    assert spike.price_rule(order(spike), row(spike, price="0.6499999999")) == "equal"


def test_tracker_waits_for_order_to_settle(spike: ModuleType, tmp_path: Path) -> None:
    tracker = spike.Tracker(tmp_path, 900)
    tracker.add_ws(ws(spike, size="104.77", price="0.8"))
    tracker.add_rows([row(spike, size="203.80", price="0.8")], RECV + timedelta(seconds=1))
    tracker.resolve(RECV + timedelta(seconds=1))  # not settled: the second fill is coming
    assert tracker.decisions == []
    tracker.add_ws(ws(spike, size="99.03", price="0.8", recv=RECV + timedelta(seconds=1.5)))
    tracker.resolve(RECV + timedelta(seconds=3))  # 1.5 s after the last fill: still open
    assert tracker.decisions == []
    tracker.resolve(RECV + timedelta(seconds=4))
    assert [d["outcome"] for d in tracker.decisions] == ["matched"]
    assert tracker.decisions[0]["fills_i"] == [0, 1]
    assert tracker.decisions[0]["lag_s"] == -0.5  # row first seen before the last fill
    tracker.add_ws(ws(spike, size="1", price="0.8"))  # same key after the decision
    tracker.close()
    summary = tracker.summary()
    assert summary["orders"] == 1 and summary["fills"] == 3
    assert summary["counts"]["late_fills"] == 1
    assert summary["api_indexing_delay_s"]["n"] == 1


def test_summary_reports_multi_price_and_indexing_delay(spike: ModuleType, tmp_path: Path) -> None:
    tracker = spike.Tracker(tmp_path, 900)
    tracker.add_ws(ws(spike, size="30", price="0.60"))
    tracker.add_ws(ws(spike, size="10", price="0.64"))
    seen = datetime.fromtimestamp(TS_MS // 1000, UTC) + timedelta(seconds=4)
    tracker.add_rows([row(spike, size="40", price="0.61")], seen)
    tracker.resolve(RECV + timedelta(seconds=10))
    tracker.close()
    summary = tracker.summary()
    assert summary["multi_price_orders"] == 1
    assert summary["counts"]["price_rule_vwap"] == 1
    assert summary["api_indexing_delay_s"]["p50"] == 4.0
    assert summary["lag_s"]["n"] == 1 and "p10" in summary["lag_s"]


def test_give_up_default_is_900(spike: ModuleType) -> None:
    assert spike.build_parser().parse_args([]).give_up_seconds == 900


def test_percentile_nearest_rank(spike: ModuleType) -> None:
    values = [float(v) for v in range(1, 101)]
    assert spike.percentile(values, 50) == 50.0
    assert spike.percentile(values, 99) == 99.0
    assert spike.percentile([], 50) is None
