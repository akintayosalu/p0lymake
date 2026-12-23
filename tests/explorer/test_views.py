"""Explorer views: bets, results, catalog fallbacks and the market roll-up."""

from __future__ import annotations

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
from polymake.explorer.views import Catalog, Explorer, bets_of, pick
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
        run="CLOSED",
        current_price=D(1),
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


def explorer(trades: dict[str, list[WalletTrade]], markets: list[Any], **pos: Any) -> Explorer:
    positions = pos.get("positions", {})
    return Explorer(Catalog(markets, trades, positions), trades, positions)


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


def test_bets_group_by_token_within_the_window() -> None:
    trades = [
        fill(T0 - 5 * M, "0.40"),
        fill(T0 - 3 * M, "0.50"),
        fill(T0 - 2 * M, "0.60", token="tokB", index=1),
        fill(END, "0.90"),  # end is exclusive
    ]
    bets = bets_of(W1, trades, T0 - timedelta(hours=1), END)
    assert [(b.token_id, len(b.fills), b.cost) for b in bets] == [
        ("tokA", 2, D("90.00")),
        ("tokB", 1, D("60.00")),
    ]


def test_unrecorded_market_falls_back_to_slug_and_position_pnl() -> None:
    trades = [
        fill(T0, "0.50", cond="0xspread", token="tokS", index=1, slug="nba-lal-bos-2026-12-01")
    ]
    positions = {
        W1: {
            "tokS": [
                position("tokS", "0xspread", "-3", index=1),
                position("tokS", "0xspread", "25", index=1),
            ]
        }
    }
    ex = explorer({W1: trades}, [make_discovered()], positions=positions)
    (bet,) = ex.wallet_detail(W1, T0, END)["bets"]  # type: ignore[misc]
    assert bet["title"] == "nba-lal-bos-2026-12-01-spread-home-3pt5"
    assert (bet["recorded"], bet["league"], bet["outcome"]) == (False, "nba", "outcome 1")
    assert (bet["result"], bet["pnl"], bet["mins_to_kickoff"]) == ("pending", None, None)
    assert bet["position"] == {"status": "CLOSED", "lost": False, "pnl": 25.0}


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


def smart(*wallets: str) -> SmartWalletSet:
    return SmartWalletSet(
        ts=T0,
        source=Component.WALLETS,
        payload=SmartWalletSetPayload(
            definition_id="sports_pnl",
            version="2",
            as_of=T0,
            candidates=len(wallets),
            wallets=tuple(
                WalletScore(wallet=w, score=D(100 - i), n_markets=1, capped=False)
                for i, w in enumerate(wallets)
            ),
        ),
    )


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
