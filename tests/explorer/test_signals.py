"""Signals view: dispositions replayed from the stored orders, joined with the stored chain."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest

from polymake.events.base import EventBase
from polymake.events.market import MarketDiscovered
from polymake.events.primitives import Side
from polymake.events.signal import SmartFlowSignal
from polymake.explorer.paper import PaperBook
from polymake.explorer_cli import SignalReplay
from polymake.paper import following_of
from polymake.signals.engine import Following
from tests.conftest import T0
from tests.explorer.paper_events import (
    DEFAULT,
    F1,
    LIMITS,
    Then,
    chain,
    moneyline,
    order,
    settled,
    signal,
    smart_set,
    stored_run,
    us_fee,
    wallet,
)
from tests.paper.scenario import W2, Harness, config, seen
from tests.paper.scenario import market as paper_market
from tests.paper.scenario import smart_set as paper_set

H = timedelta(hours=1)
M = timedelta(minutes=1)
BASE: list[EventBase] = [moneyline(), smart_set(5)]


def other_market(d: MarketDiscovered | None = None) -> MarketDiscovered:
    """``d`` (``moneyline()``) as a second moneyline, ``0xother`` (tokens tokC and tokD)."""
    d = d or moneyline()
    tokens = tuple(
        o.model_copy(update={"token_id": t})
        for o, t in zip(d.payload.market.outcomes, ("tokC", "tokD"), strict=True)
    )
    info = d.payload.market.model_copy(
        update={"condition_id": "0xother", "market_id": "m2", "outcomes": tokens}
    )
    payload = d.payload.model_copy(update={"market": info})
    return d.model_copy(update={"event_id": UUID(int=77), "payload": payload})


async def _view(events: list[EventBase], name: str = "f1", **q: Any) -> dict[str, Any]:
    replay = SignalReplay([F1, *q.pop("more", ())])
    await replay.apply(events)
    book = PaperBook(events, LIMITS, DEFAULT, us_fee)
    view = replay.log.view(name, result=book.entry_result, **q)
    assert view is not None
    return view


def _blocked(s: SmartFlowSignal) -> list[EventBase]:
    return chain(s, 0, "blocked", ("per_market",))


def _resized(s: SmartFlowSignal) -> list[EventBase]:
    return chain(s, 0, "resized", ("total",), shares="50")


def _no_book(s: SmartFlowSignal) -> list[EventBase]:
    return chain(s, 0, rejected="no_book")


def _filled(s: SmartFlowSignal) -> list[EventBase]:
    return chain(s, 0)


def _intent_only(s: SmartFlowSignal) -> list[EventBase]:
    return chain(s, 0)[:1]


def _undecided_fill(s: SmartFlowSignal) -> list[EventBase]:
    return chain(s, 0)[:2]  # risk passed it; no fill or rejection yet


ORDER_C = order(1, token="tokC", cid="0xother")


@pytest.mark.parametrize(
    ("orders", "then", "after", "expected"),
    [
        ([order(1, side=Side.SELL)], {}, [], ("rule:side", None)),
        ([order(1, seen=T0 - 5 * M)], {}, [], ("rule:too_late", None)),
        ([order(1, price="0.93")], {}, [], ("rule:price_band", None)),
        ([order(1, size="50")], {}, [], ("rule:small", None)),  # $20 under follow@1
        ([order(1), order(2)], {}, [], ("rule:repeat", None)),
        ([order(1), order(2, token="tokB")], {}, [], ("rule:two_sided", None)),
        ([order(1, cid="0xother")], {}, [], ("not_followed_market", None)),
        (
            [order(1, token="tokC", cid="0xother"), other_market()],
            {},
            [],
            ("before_discovery", None),
        ),
        ([order(1)], {}, [], ("strategy skip", None)),
        # another wallet's buy of a token the following already entered
        ([order(1), order(2, wallet(1))], {1: _filled}, [], ("held", None)),
        ([order(1)], {1: _blocked}, [], ("blocked:per_market", None)),
        ([order(1)], {1: _resized}, [], ("resized:total → filled", "open")),
        ([order(1)], {1: _no_book}, [], ("rejected:no_book", None)),
        ([order(1)], {1: _intent_only}, [], ("pending:risk", None)),
        ([order(1)], {1: _undecided_fill}, [], ("pending:fill", None)),
        ([order(1)], {1: _filled}, [settled("100", "1", T0 + 2 * H)], ("filled", "won")),
    ],
)
async def test_each_order_ends_in_one_outcome(
    orders: list[EventBase],
    then: dict[int, Then],
    after: list[EventBase],
    expected: tuple[str, str | None],
) -> None:
    events = [*await stored_run([*BASE, *orders], then=then), *after]
    newest = (await _view(events))["rows"][0]
    assert (newest["outcome"], newest["result"]) == expected
    assert newest["label"]


async def test_derived_signal_ids_equal_the_stored_ones() -> None:
    events = await stored_run([*BASE, order(1), order(2, wallet(1))])
    view = await _view(events)
    m = view["mismatches"]
    assert (m["derived"], m["stored"], m["derived_not_stored"], m["stored_not_derived"]) == (
        2,
        2,
        0,
        0,
    )
    assert [r["mismatch"] for r in view["rows"]] == [None, None]


async def test_a_mismatch_is_counted_and_shown() -> None:
    events = await stored_run([*BASE, order(1), order(2, wallet(1))])
    dropped = next(e for e in events if isinstance(e, SmartFlowSignal))
    foreign = signal("tokA", 7, T0 - H).model_copy(update={"causation_id": order(3).event_id})
    sell = order(3, wallet(2), side=Side.SELL)
    renamed = signal("tokA", 8, T0 - H, "renamed")  # a following no longer in the config
    events = [*(e for e in events if e is not dropped), sell, foreign, renamed]

    view = await _view(events)

    m = view["mismatches"]
    assert (m["derived_not_stored"], m["stored_not_derived"], m["unknown_followings"]) == (1, 1, 1)
    assert {e["signal_id"] for e in m["examples"]} == {
        str(dropped.event_id),
        str(foreign.event_id),
    }
    flagged = {r["order_id"]: (r["outcome"], r["mismatch"]) for r in view["rows"] if r["mismatch"]}
    assert flagged[str(order(1).event_id)][0] == "mismatch:not_stored"
    assert "was not derived" in flagged[str(order(3).event_id)][1]


TOP1 = Following(rule=F1.rule, set_key=F1.set_key, max_rank=1, name="top1")


@pytest.mark.parametrize(
    ("everyone", "expected"),
    [
        (False, ["rank_filtered", "strategy skip"]),  # wallets in the active set (X6 a)
        (True, ["not_in_set", "rank_filtered", "strategy skip"]),
    ],
)
async def test_listing_is_the_active_set_unless_everyone(
    everyone: bool, expected: list[str]
) -> None:
    orders = [order(1), order(2, wallet(1), token="tokB"), order(3, wallet(9), seen=T0 - H + M)]
    events = await stored_run([*BASE, *orders], followings=(F1, TOP1))
    view = await _view(events, "top1", more=(TOP1,), everyone=everyone)
    assert sorted(r["outcome"] for r in view["rows"]) == expected
    ranked = {r["outcome"]: r["rank"] for r in view["rows"]}
    assert ranked["rank_filtered"] == 2


async def test_replay_matches_a_paper_run_across_a_restore(tmp_path: Path) -> None:
    """Signal ids derived from a paper run's store equal the ones it stored, both ways."""
    (f1,) = config(tmp_path).model_dump(mode="json")["followings"]
    cfg = config(tmp_path, followings=[f1, {**f1, "name": "top1", "max_rank": 1}])
    live = Harness(cfg)
    await live.feed(paper_market(), paper_set(), seen(1), seen(2, W2))
    restored = Harness(cfg)
    await restored.engine.restore(live.stored)
    fills = tuple(
        f.model_copy(update={"condition_id": "0xother", "token_id": "tokC"})
        for f in seen(5).payload.fills
    )
    elsewhere = seen(5).model_copy(
        update={"payload": seen(5).payload.model_copy(update={"fills": fills})}
    )
    # a repeat, a two-sided buy, then a new market's first signal
    await restored.feed(seen(3), seen(4, W2, token="tokB"), other_market(paper_market()), elsewhere)
    stored = live.stored + restored.stored

    replay = SignalReplay([following_of(f) for f in cfg.followings], cfg.discovery)
    await replay.apply(stored)

    for name in ("f1", "top1"):
        found = replay.log.view(name, result=lambda _: None, everyone=True)
        assert found is not None
        view = cast(dict[str, Any], found)
        m = view["mismatches"]
        assert m["derived_not_stored"] == m["stored_not_derived"] == m["unknown_followings"] == 0
        ids = {
            e.event_id
            for e in stored
            if isinstance(e, SmartFlowSignal) and e.payload.following == name
        }
        assert {UUID(r["signal_id"]) for r in view["rows"] if r["signal_id"]} == ids
        assert m["derived"] == m["stored"] == len(ids) >= 2  # before and after the restore


@pytest.mark.parametrize(
    ("known", "expected"),
    [
        (("NBA · LAL vs BOS · 1 Dec", "BOS"), ("NBA · LAL vs BOS · 1 Dec", "BOS")),
        (("NBA · LAL vs BOS · 1 Dec", None), ("NBA · LAL vs BOS · 1 Dec", "outcome 1")),
        ((None, None), ("EPL · ARS vs CHE · 27 Nov", "outcome 1")),  # from the order's fills
    ],
)
async def test_an_undiscovered_market_is_named_from_the_catalog_else_its_fills(
    known: tuple[str | None, str | None], expected: tuple[str, str]
) -> None:
    events = await stored_run([*BASE, ORDER_C, order(2)])
    asked: list[tuple[str, str]] = []

    def names(cid: str, token: str) -> tuple[str | None, str | None]:
        asked.append((cid, token))
        return known

    rows = (await _view(events, names=names))["rows"]
    undiscovered, discovered = rows[1], rows[0]
    assert (undiscovered["title"], undiscovered["market_outcome"]) == expected
    assert undiscovered["condition_id"] == "0xother"
    assert asked == [("0xother", "tokC")]  # the paper store's own names come first
    assert discovered["market_outcome"] != "?"


DOTA = order(1, token="tokC", cid="0xdota", slug="dota2-legion1-yes-2026-11-27")
VAGUE = order(3, token="tokE", cid="0xvague", slug="will-x-win-the-cup")  # league unknown
PROP = order(4, token="tokF", cid="0xprop")  # an undiscovered market in one of our leagues


@pytest.mark.parametrize(
    ("all_markets", "listed", "shown"),
    [
        (False, {"0xcond1", "0xprop"}, ["0xprop"]),
        (True, {"0xcond1", "0xdota", "0xvague", "0xprop"}, ["0xdota", "0xprop", "0xvague"]),
    ],
)
async def test_rows_default_to_our_leagues_while_counts_cover_every_market(
    all_markets: bool, listed: set[str], shown: list[str]
) -> None:
    events = await stored_run([*BASE, DOTA, order(2), VAGUE, PROP])
    asked: list[list[str]] = []
    view = await _view(events, all_markets=all_markets, show=asked.append)
    assert {r["condition_id"] for r in view["rows"]} == listed
    assert view["total"] == sum(c["n"] for c in view["counts"]) == view["funnel"][0]["n"] == 4
    assert view["other_markets"] == 2
    assert asked == [shown]  # the paper store names 0xcond1 itself
