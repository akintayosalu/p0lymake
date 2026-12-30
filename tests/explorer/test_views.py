"""Explorer views: bets, results, catalog fallbacks, stored sets and the market roll-up."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import pytest

from polymake.events.market import ResolutionKind
from polymake.events.primitives import Component, Side
from polymake.events.wallet import (
    SmartWalletSet,
    SmartWalletSetPayload,
    WalletPosition,
    WalletScore,
    WalletTrade,
)
from polymake.explorer.prices import GammaMarket
from polymake.explorer.views import Catalog, Explorer, pick, stored_sets
from tests.conftest import T0, make_discovered, make_lifecycle

W1 = "0x" + "1" * 40
W2 = "0x" + "2" * 40
W3 = "0x" + "3" * 40
D = Decimal
M = timedelta(minutes=1)
END = T0 + timedelta(days=1)


def fill(
    at: datetime,
    price: str,
    size: str = "100",
    *,
    token: str = "tokA",
    side: Side = Side.BUY,
    cond: str = "0xcond1",
    index: int = 0,
    slug: str = "epl-ars-che",
) -> WalletTrade:
    return WalletTrade(
        token_id=token,
        condition_id=cond,
        outcome_index=index,
        side=side,
        price=D(price),
        size=D(size),
        at=at,
        event_slug=slug,
        tx_hash=f"0x{at.timestamp():.0f}{price}",
    )


def position(token: str, cond: str, pnl: str, **kw: Any) -> WalletPosition:
    return WalletPosition(
        token_id=token,
        condition_id=cond,
        outcome_index=kw.get("index", 0),
        run=kw.get("run", "CLOSED"),
        current_price=D(kw.get("price", "1")),
        avg_price=D("0.5"),
        total_size=D(10),
        realized_pnl=D(pnl),
        total_pnl=D(pnl),
        entry_fees_usdc=D(0),
        first_entry_at=None,
        last_event_at=T0,
        end_date=None,
        slug=kw.get("slug", "nba-lal-bos-2026-12-01-spread-home-3pt5"),
        event_slug="nba-lal-bos-2026-12-01",
        negative_risk=False,
    )


def resolved(winner: str | None, kind: ResolutionKind = ResolutionKind.NORMAL) -> list[Any]:
    events: list[Any] = [make_discovered()]
    if kind is ResolutionKind.FIFTY_FIFTY or winner is not None:
        events.append(
            make_lifecycle(
                2,
                from_state="watching",
                to_state="resolved",
                resolution_kind=kind,
                winning_token_id=winner,
            )
        )
    return events


def explorer(
    trades: dict[str, list[WalletTrade]],
    markets: list[Any],
    positions: dict[str, Any] | None = None,
    capped: frozenset[str] = frozenset(),
) -> Explorer:
    positions = positions or {}
    return Explorer(Catalog(markets, trades, positions), trades, positions, capped)


@pytest.mark.parametrize(
    ("winner", "kind", "fills", "result", "pnl"),
    [
        ("tokA", ResolutionKind.NORMAL, [("0.40", "100", Side.BUY)], "won", 60),
        ("tokB", ResolutionKind.NORMAL, [("0.40", "100", Side.BUY)], "lost", -40),
        (None, ResolutionKind.FIFTY_FIFTY, [("0.40", "100", Side.BUY)], "half", 10),
        (None, None, [("0.40", "100", Side.BUY)], "pending", None),
        # Bought 100 at 0.40, sold 60 at 0.70: 40 shares left pay 1.
        (
            "tokA",
            ResolutionKind.NORMAL,
            [("0.40", "100", Side.BUY), ("0.70", "60", Side.SELL)],
            "won",
            42,
        ),
    ],
)
def test_bet_result_and_pnl(
    winner: str | None,
    kind: ResolutionKind | None,
    fills: list[tuple[str, str, Side]],
    result: str,
    pnl: float | None,
) -> None:
    trades = [fill(T0 - (10 - i) * M, p, s, side=sd) for i, (p, s, sd) in enumerate(fills)]
    markets = resolved(winner, kind) if kind is not None else [make_discovered()]
    (bet,) = explorer({W1: trades}, markets).wallet_detail(W1, T0 - timedelta(days=1), END)["bets"]  # type: ignore[misc]
    assert (bet["result"], bet["pnl"]) == (result, pnl)
    assert bet["outcome"] == "Arsenal"
    assert bet["mins_to_kickoff"] == -10.0
    assert [f["side"] for f in cast(list[dict[str, Any]], bet["fills"])] == [
        s.value for _, _, s in fills
    ]


def test_a_bet_is_in_the_range_of_its_first_buy_with_its_later_fills() -> None:
    start, end = T0, END
    trades = [
        # tokA: first buy in range; a later buy and a sale after the range still count
        fill(T0 + M, "0.40"),
        fill(END + M, "0.50"),
        fill(END + 2 * M, "0.70", "60", side=Side.SELL),
        # tokB: first buy before the range, so not a bet in it
        fill(T0 - M, "0.30", token="tokB", index=1),
        fill(T0 + 2 * M, "0.35", token="tokB", index=1),
        # tokC: only a sale in range
        fill(T0 + 3 * M, "0.60", token="tokC", side=Side.SELL),
        # tokD: a sale before its first buy is not part of the bet
        fill(T0 - 5 * M, "0.20", "10", token="tokD", side=Side.SELL),
        fill(T0 + 4 * M, "0.25", token="tokD"),
        # tokE: first buy at the (exclusive) end; tokG: at the (inclusive) start
        fill(END, "0.50", token="tokE"),
        fill(T0, "0.10", token="tokG"),
        # tokF: sells more than it bought (older shares): partial history, no P&L of ours
        fill(T0 + 5 * M, "0.40", token="tokF"),
        fill(T0 + 6 * M, "0.60", "150", token="tokF", side=Side.SELL),
    ]
    ex = explorer({W1: trades, W2: [fill(T0, "0.50", side=Side.SELL)]}, [])
    assert ex.bets(W2, start, end) == ex.bets(W3, start, end) == ex.bets(W1, start, start) == []
    assert ex.trade_span == (T0 - 5 * M, END + 2 * M)
    bets = ex.bets(W1, start, end)
    assert [(b.token_id, len(b.fills), b.cost, b.proceeds, b.first_buy) for b in bets] == [
        ("tokG", 1, D("10.00"), D(0), T0),
        ("tokA", 3, D("90.00"), D("42.00"), T0 + M),
        ("tokD", 1, D("25.00"), D(0), T0 + 4 * M),
        ("tokF", 2, D("40.00"), D("90.00"), T0 + 5 * M),
    ]
    assert [(b.partial, b.pnl(D(1)) is None) for b in bets] == [
        (False, False),
        (False, False),
        (False, False),
        (True, True),
    ]


def test_unrecorded_market_named_from_its_slug() -> None:
    trades = [
        fill(T0, "0.50", cond="0xspread", token="tokS", index=1, slug="nba-lal-bos-2026-12-01")
    ]
    ex = explorer({W1: trades}, [make_discovered()])
    (bet,) = ex.wallet_detail(W1, T0, END)["bets"]  # type: ignore[misc]
    assert (bet["title"], bet["slug"]) == ("NBA · LAL vs BOS · 1 Dec", "nba-lal-bos-2026-12-01")
    assert (bet["recorded"], bet["league"], bet["outcome"]) == (False, "nba", "outcome 1")
    assert (bet["result"], bet["pnl"], bet["mins_to_kickoff"]) == ("pending", None, None)
    assert bet["pm_pnl"] is None


SPREAD: dict[str, Any] = {
    "cond": "0xspread",
    "token": "tokS",
    "index": 1,
    "slug": "nba-lal-bos-2026-12-01",
}


@pytest.mark.parametrize(
    ("winner", "price", "result", "source", "pnl"),
    [
        # the recording's result wins over the wallet's position
        ("tokA", "1", "lost", "recording", -40),
        # no recorded result: the wallet's position, when 1 or 0
        (None, "1", "won", "polymarket", 60),
        (None, "0", "lost", "polymarket", -40),
        (None, "0.5", "pending", None, None),  # void not verified: half only from the recording
        (None, "0.62", "pending", None, None),
        (None, None, "pending", None, None),
    ],
)
def test_result_from_the_recording_else_positions(
    winner: str | None, price: str | None, result: str, source: str | None, pnl: float | None
) -> None:
    """Bought 100 tokB at 0.40 (Chelsea, the recording's loser when it says tokA won)."""
    trades = [fill(T0 - M, "0.40", token="tokB", index=1)]
    held = {} if price is None else {"tokB": position("tokB", "0xcond1", "7", index=1, price=price)}
    markets = resolved(winner) if winner else [make_discovered()]
    ex = explorer({W1: trades}, markets, {W1: held})
    (bet,) = ex.wallet_detail(W1, T0 - timedelta(days=1), END)["bets"]  # type: ignore[misc]
    assert (bet["result"], bet["result_source"], bet["pnl"]) == (result, source, pnl)
    assert bet["pm_pnl"] == (None if price is None else 7.0)


Row = tuple[str, str, str, str]
"""(wallet, token, current_price, run) of a latest stored position."""


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        # one verdict per market, from every wallet's rows (W3 is not picked)
        ([(W3, "tokS", "1", "REDEEMABLE")], ("Away", "won", "lost")),
        ([(W3, "tokT", "1", "CLOSED")], ("Home", "lost", "won")),  # no row contradicts it
        (
            [(W1, "tokS", "0.62", "CLOSED"), (W3, "tokS", "1", "REDEEMABLE")],
            ("Away", "won", "lost"),
        ),
        # a lost token alone names no winner
        ([(W3, "tokT", "0", "REDEEMABLE_LOST")], ("pending", "pending", "lost")),
        # any conflict, or any 0.5, is pending
        ([(W1, "tokS", "0.5", "CLOSED"), (W1, "tokT", "0.5", "CLOSED")], ("pending",) * 3),
        ([(W1, "tokS", "0.5", "CLOSED"), (W3, "tokS", "1", "REDEEMABLE")], ("pending",) * 3),
        ([(W1, "tokS", "1", "CLOSED"), (W3, "tokT", "1", "REDEEMABLE")], ("pending",) * 3),
        ([(W1, "tokS", "1", "CLOSED"), (W3, "tokS", "0", "REDEEMABLE_LOST")], ("pending",) * 3),
    ],
)
def test_market_verdict_from_every_wallets_positions(
    rows: list[Row], expected: tuple[str, str, str]
) -> None:
    trades = {
        W1: [fill(T0, "0.50", **SPREAD)],
        W2: [fill(T0, "0.20", cond="0xspread", token="tokT", slug="nba-lal-bos-2026-12-01")],
    }
    index = {"tokS": 1, "tokT": 0}
    positions: dict[str, dict[str, WalletPosition]] = {}
    for w, tok, price, run in rows:
        row = position(tok, "0xspread", "0", index=index[tok], price=price, run=run)
        positions.setdefault(w, {})[tok] = row
    ex = explorer(trades, [], positions)
    picked = pick(smart(W1, W2), 1, 2)
    (market,) = ex.market_rows(picked, T0, END)
    detail = ex.market_detail("0xspread", picked, T0, END)
    assert detail is not None
    by_wallet = {b["wallet"]: b["result"] for b in detail["bets"]}  # type: ignore[union-attr]
    assert (market["result"], by_wallet[W1], by_wallet[W2]) == expected
    won = [s["won"] for s in market["sides"]]  # type: ignore[union-attr]
    assert won == [expected[0] == "Home", expected[0] == "Away"]


def test_wallet_rows_tally_only_resolved_bets() -> None:
    trades = {
        W1: [
            fill(T0 - 9 * M, "0.40"),
            fill(T0 - 8 * M, "0.50", cond="0xother", token="tokX", slug="nba-x-y"),
        ]
    }
    (row,) = explorer(trades, resolved("tokA")).wallet_rows(
        pick(None, 1, 1, everyone=[W1]), T0 - M * 60, END
    )
    assert row["rank"] is None
    assert (row["bets"], row["resolved"], row["won"], row["lost"]) == (2, 1, 1, 0)
    assert (row["cost"], row["resolved_cost"], row["pnl"], row["return"]) == (90.0, 40.0, 60.0, 1.5)
    assert row["recorded_cost"] == 40.0


@pytest.mark.parametrize(
    ("sells", "exited", "result", "pnl"),
    [
        ([], False, "lost", -40),
        (["60"], False, "lost", -40 + 42),  # 40 shares still held to the result
        (["100"], True, "lost", 30),  # sold in full at 0.70 before the side lost
        (["100", "20"], False, "lost", None),  # sold older shares: partial history
    ],
)
def test_exited_bet_keeps_the_sides_result_and_its_sale_pnl(
    sells: list[str], exited: bool, result: str, pnl: float | None
) -> None:
    trades = [fill(T0 - 10 * M, "0.40")]
    trades += [fill(T0 - (9 - i) * M, "0.70", s, side=Side.SELL) for i, s in enumerate(sells)]
    detail = explorer({W1: trades}, resolved("tokB")).wallet_detail(W1, T0 - M * 60, END)
    (bet,) = detail["bets"]  # type: ignore[misc]
    assert (bet["exited"], bet["result"], bet["pnl"]) == (exited, result, pnl)


def test_tally_counts_won_lost_only_for_bets_held_to_the_result() -> None:
    """Held tokA (won), exited tokB (lost side), held tokC on another market (lost)."""
    sell = Side.SELL
    trades = {
        W1: [
            fill(T0 - 9 * M, "0.40"),
            fill(T0 - 8 * M, "0.40", token="tokB", index=1),
            fill(T0 - 7 * M, "0.70", token="tokB", index=1, side=sell),
            fill(T0 - 6 * M, "0.50", token="tokC", cond="0xother", slug="nba-x-y"),
        ]
    }
    positions = {W1: {"tokC": position("tokC", "0xother", "-50", price="0")}}
    ex = explorer(trades, resolved("tokA"), positions)
    s = ex.wallet_detail(W1, T0 - M * 60, END)["summary"]
    (row,) = ex.wallet_rows(pick(None, 1, 1, everyone=[W1]), T0 - M * 60, END)
    for t in (s, row):
        assert (t["resolved"], t["won"], t["lost"], t["exited"]) == (3, 1, 1, 1)  # type: ignore[index]
        assert t["pnl"] == 60 + 30 - 50  # type: ignore[index]


@pytest.mark.parametrize(
    ("pnls", "expected"),
    [
        ({"tokA": "25", "tokX": "-7.5"}, 17.5),
        ({"tokA": "25"}, 25.0),  # a bet with no stored position adds nothing
        ({}, None),
    ],
)
def test_polymarket_pnl_per_bet_and_summed(pnls: dict[str, str], expected: float | None) -> None:
    trades = {
        W1: [
            fill(T0 - 9 * M, "0.40"),
            fill(T0 - 8 * M, "0.50", cond="0xother", token="tokX", slug="nba-x-y"),
        ]
    }
    conds = {"tokA": "0xcond1", "tokX": "0xother"}
    positions = {W1: {tok: position(tok, conds[tok], pnl) for tok, pnl in pnls.items()}}
    ex = explorer(trades, [make_discovered()], positions)
    window = (T0 - M * 60, END)
    (row,) = ex.wallet_rows(pick(None, 1, 1, everyone=[W1]), *window)
    detail = ex.wallet_detail(W1, *window)
    assert row["pm_pnl"] == detail["summary"]["pm_pnl"] == expected  # type: ignore[index]
    assert {b["token_id"]: b["pm_pnl"] for b in detail["bets"]} == {  # type: ignore[union-attr]
        tok: float(pnls[tok]) if tok in pnls else None for tok in conds
    }


def test_capped_wallets_are_flagged() -> None:
    trades = {W1: [fill(T0, "0.40")], W2: [fill(T0, "0.50")]}
    ex = explorer(trades, [make_discovered()], capped=frozenset({W1}))
    rows = ex.wallet_rows(pick(None, 1, 1, everyone=[W1, W2]), T0, END)
    assert [(r["wallet"], r["capped"]) for r in rows] == [(W1, True), (W2, False)]
    assert [ex.wallet_detail(w, T0, END)["capped"] for w in (W1, W2)] == [True, False]


def smart(
    *wallets: str, version: str = "2", as_of: datetime = T0, ts: datetime = T0
) -> SmartWalletSet:
    return SmartWalletSet(
        ts=ts,
        source=Component.WALLETS,
        payload=SmartWalletSetPayload(
            definition_id="sports_pnl",
            version=version,
            as_of=as_of,
            candidates=len(wallets),
            wallets=tuple(
                WalletScore(wallet=w, score=D(100 - i), n_markets=1, capped=False)
                for i, w in enumerate(wallets)
            ),
        ),
    )


def test_stored_sets_newest_first_per_scorer() -> None:
    day = timedelta(days=1)
    old = smart(W1, version="2", as_of=T0 - day, ts=T0 - day)
    new = smart(W2, version="2", as_of=T0, ts=T0)
    rewritten = smart(W3, version="2", as_of=T0, ts=T0 + day)  # same as_of, written later
    other = smart(W1, version="1", as_of=T0 - 2 * day)
    sets = stored_sets([new, other, rewritten, old])
    assert {k: [s.event_id for s in v] for k, v in sets.items()} == {
        "sports_pnl@2": [rewritten.event_id, new.event_id, old.event_id],
        "sports_pnl@1": [other.event_id],
    }


@pytest.mark.parametrize(
    ("rank_from", "rank_to", "everyone", "expected"),
    [
        (1, 2, (), [(W1, 1), (W2, 2)]),
        (2, 3, (), [(W2, 2), (W3, 3)]),
        (3, 3, (W1, "0x" + "9" * 40), [(W3, 3), ("0x" + "9" * 40, None)]),
    ],
)
def test_pick_rank_range(
    rank_from: int, rank_to: int, everyone: tuple[str, ...], expected: list[tuple[str, int | None]]
) -> None:
    picked = pick(smart(W1, W2, W3), rank_from, rank_to, everyone=everyone)
    assert [(p.wallet, p.rank) for p in picked] == expected


def test_market_roll_up_and_filters() -> None:
    trades = {
        W1: [fill(T0 - 20 * M, "0.40", "100")],
        W2: [fill(T0 - 5 * M, "0.60", "50", token="tokB", index=1)],
        W3: [fill(T0 - 5 * M, "0.50", "10", cond="0xprop", token="tokP", slug="nba-a-b")],
    }
    ex = explorer(trades, resolved("tokA"))
    picked = pick(smart(W1, W2, W3), 1, 3)
    window = (T0 - timedelta(hours=1), END)
    rows = {r["condition_id"]: r for r in ex.market_rows(picked, *window)}
    m = rows["0xcond1"]
    assert (m["title"], m["result"], m["wallets"], m["cost"]) == (
        "Arsenal vs Chelsea?",
        "Arsenal",
        2,
        70.0,
    )
    assert m["sides"] == [
        {"outcome": "Arsenal", "won": True, "wallets": 1, "cost": 40.0},
        {"outcome": "Chelsea", "won": False, "wallets": 1, "cost": 30.0},
    ]
    assert [r["condition_id"] for r in ex.market_rows(picked, *window, recorded_only=True)] == [
        "0xcond1"
    ]
    assert [r["condition_id"] for r in ex.market_rows(picked, *window, league="nba")] == ["0xprop"]
    assert [r["condition_id"] for r in ex.market_rows(picked, *window, query="arsenal")] == [
        "0xcond1"
    ]

    detail = ex.market_detail("0xcond1", picked, *window)
    assert detail is not None
    assert [(b["rank"], b["wallet"], b["outcome"], b["result"]) for b in detail["bets"]] == [  # type: ignore[union-attr]
        (1, W1, "Arsenal", "won"),
        (2, W2, "Chelsea", "lost"),
    ]
    assert ex.market_detail("0xnope", picked, *window) is None


# --- Gamma fallback for results and names (W2, X9 a) ---------------------------------------


def gamma(
    prices: tuple[str, str] = ("1", "0"),
    *,
    closed: bool = True,
    status: str | None = "resolved",
    cond: str = "0xc2",
    tokens: tuple[str, str] = ("t0", "t1"),
) -> GammaMarket:
    return GammaMarket.model_validate(
        {
            "conditionId": cond,
            "question": "Lakers vs. Celtics",
            "outcomes": '["Lakers", "Celtics"]',
            "clobTokenIds": json.dumps(list(tokens)),
            "outcomePrices": json.dumps(list(prices)),
            "closed": closed,
            "resolutionStatus": status,
        }
    )


def unrecorded(*prices: str | None) -> dict[str, Any]:
    """Wallet positions on 0xc2 (``None``: no position on that outcome)."""
    rows = {
        f"t{i}": position(f"t{i}", "0xc2", "0", index=i, price=p)
        for i, p in enumerate(prices)
        if p is not None
    }
    return {W1: rows}


@pytest.mark.parametrize(
    ("positions", "market", "winner", "source"),
    [
        # the positions' verdict comes before Gamma
        (unrecorded("0", "1"), gamma(("1", "0")), "t1", "polymarket"),
        (unrecorded("0.6", None), gamma(("1", "0")), "t0", "gamma"),
        (unrecorded("0.6", None), gamma(("0", "1")), "t1", "gamma"),
        # Gamma counts only closed, resolved and exactly 1/0; a void stays pending
        (unrecorded("0.6", None), gamma(("0.5", "0.5")), None, None),
        (unrecorded("0.6", None), gamma(("1", "0"), status="active"), None, None),
        (unrecorded("0.6", None), gamma(("0.97", "0.03"), closed=False), None, None),
        # a Gamma winner the positions call lost is ignored
        (unrecorded("0", None), gamma(("1", "0")), None, "polymarket"),
        (unrecorded("0.6", None), None, None, None),
    ],
)
def test_gamma_is_the_result_after_recording_and_positions(
    positions: dict[str, Any], market: GammaMarket | None, winner: str | None, source: str | None
) -> None:
    card = Catalog([], {}, positions, lambda cid: market).card("0xc2")
    assert card is not None
    assert (card.winner, card.source) == (winner, source)


def test_gamma_never_overrides_a_recorded_result_or_name() -> None:
    market = gamma(("0", "1"), cond="0xcond1", tokens=("tokA", "tokB"))
    card = Catalog(resolved("tokA"), {}, {}, lambda cid: market).card("0xcond1")
    assert card is not None
    assert (card.winner, card.source, card.title) == ("tokA", "recording", "Arsenal vs Chelsea?")
    assert card.outcomes == (("tokA", "Arsenal"), ("tokB", "Chelsea"))


@pytest.mark.parametrize(
    ("stored", "market", "title", "sides"),
    [
        (False, None, "NBA · LAL vs BOS · 1 Dec · Spread home 3.5", ["Home"]),
        (False, gamma(("0.6", "0.4"), closed=False), "Lakers vs. Celtics", ["Lakers", "Celtics"]),
        (True, gamma(("0.6", "0.4"), closed=False), "Stored title", ["Stored side", "Celtics"]),
    ],
)
def test_names_stored_then_gamma_then_slug(
    stored: bool, market: GammaMarket | None, title: str, sides: list[str]
) -> None:
    p = position("t0", "0xc2", "0", price="0.6")
    if stored:
        p = p.model_copy(update={"title": "Stored title", "outcome": "Stored side"})
    card = Catalog([], {}, {W1: {"t0": p}}, lambda cid: market).card("0xc2")
    assert card is not None
    assert (card.title, [n for _, n in card.outcomes]) == (title, sides)
