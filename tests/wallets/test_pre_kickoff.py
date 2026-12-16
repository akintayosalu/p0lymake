"""S11c: ``pre_kickoff@1`` scorer (plan docs/plans/phase2-wallets.md, S11c, OP7/OP11).

Synthetic trades are copies of a recorded ``/v2/trades`` fixture row with fields overridden;
positions (for the market-maker rule) are copies of the recorded CLOSED positions row.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from polymake.contracts.plugins import PluginRef, ScoringInput
from polymake.events.wallet import TokenClose, WalletPosition, WalletTrade
from polymake.wallets.parse import parse_page, parse_position, parse_trade
from polymake.wallets.scorers import resolve

AS_OF = datetime(2026, 12, 1, tzinfo=UTC)
KICKOFF = AS_OF - timedelta(days=10)
FIX = Path(__file__).parents[1] / "fixtures/data_api"
W1 = "0x" + "1" * 40
D = Decimal

_TRADE = parse_trade(parse_page((FIX / "v2_trades_sample.json").read_text()).rows[0])
_POS = parse_position(
    parse_page((FIX / "v2_positions_closed_sample.json").read_text()).rows[0], run="CLOSED"
)


def slug(i: int, league: str = "nba") -> str:
    return f"{league}-h{i}-a{i}-2026-11-20"


def trade(
    i: int,
    price: str = "0.40",
    size: int = 100,
    *,
    side: str = "BUY",
    at: datetime | None = None,
    league: str = "nba",
) -> WalletTrade:
    return _TRADE.model_copy(
        update={
            "token_id": f"tok-{i}",
            "condition_id": f"0x{i:064x}",
            "outcome_index": 0,
            "side": side,
            "price": D(price),
            "size": D(size),
            "at": at if at is not None else KICKOFF - timedelta(hours=1),
            "event_slug": slug(i, league),
            "tx_hash": f"0x{i:064x}",
        }
    )


def close(
    i: int,
    price: str | None = "0.42",
    kickoff: datetime = KICKOFF,
    source: str = "band_mid",
) -> TokenClose:
    return TokenClose.model_validate(
        {
            "token_id": f"tok-{i}",
            "condition_id": f"0x{i:064x}",
            "kickoff_at": kickoff,
            "price": None if price is None else D(price),
            "source": source,
        }
    )


def run(
    trades: list[WalletTrade],
    closes: list[TokenClose],
    positions: list[WalletPosition] | None = None,
) -> tuple[Decimal, int] | None:
    scorer = resolve(PluginRef(kind="wallet_scorer", definition_id="pre_kickoff", version="1"))
    data = ScoringInput(
        positions={W1: positions or []},
        trades={W1: trades},
        closes={c.token_id: c for c in closes},
    )
    out = {s.wallet: (s.score, s.n_markets) for s in scorer.score(data, as_of=AS_OF)}
    return out.get(W1)


def _second(i: int, price: str, size: int) -> WalletTrade:
    return trade(i, price, size).model_copy(update={"tx_hash": f"0x{i + 1000:064x}"})


def uniform(
    n: int, price: str = "0.40", cl: str = "0.42"
) -> tuple[list[WalletTrade], list[TokenClose]]:
    return [trade(i, price) for i in range(n)], [close(i, cl) for i in range(n)]


def test_selected_at_20_markets_not_at_19() -> None:
    assert run(*uniform(20)) == (D("0.0200"), 20)
    assert run(*uniform(19)) is None


def test_clv_is_size_weighted_within_a_market() -> None:
    trades: list[WalletTrade] = []
    closes: list[TokenClose] = []
    for i in range(20):
        trades += [trade(i, "0.40", 100), _second(i, "0.44", 300)]
        closes.append(close(i, "0.45"))
    # clv_m = (100*0.05 + 300*0.01) / 400 = 0.02 in every market.
    assert run(trades, closes) == (D("0.0200"), 20)


@pytest.mark.parametrize(
    "mean_cl", [("0.41", True), ("0.409", False)], ids=["mean_exactly_0.01", "just_below"]
)
def test_mean_clv_boundary_is_inclusive(mean_cl: tuple[str, bool]) -> None:
    cl, selected = mean_cl
    result = run(*uniform(20, cl=cl))
    assert (result is not None) is selected
    if result:
        assert result[0] == D("0.0100")


def test_beat_share_boundary_is_055_not_050() -> None:
    def build(winners: int) -> tuple[list[WalletTrade], list[TokenClose]]:
        # winners at +0.05, the rest at -0.01 (mean 0.02 at 10/20, 0.023 at 11/20).
        closes = [close(i, "0.45" if i < winners else "0.39") for i in range(20)]
        return [trade(i) for i in range(20)], closes

    assert run(*build(10)) is None
    assert run(*build(11)) == (D("0.0230"), 20)


@pytest.mark.parametrize(
    "case",
    [
        "after_kickoff",
        "sell",
        "close_none",
        "kickoff_after_as_of",
        "older_than_180d",
        "other_league",
    ],
)
def test_ignored_trades_do_not_change_n(case: str) -> None:
    trades, closes = uniform(19)
    extra, c = trade(19), close(19)
    if case == "after_kickoff":
        extra = trade(19, at=KICKOFF + timedelta(minutes=5))
    elif case == "sell":
        extra = trade(19, side="SELL")
    elif case == "other_league":
        extra = trade(19, league="fifwc")
    elif case == "close_none":
        c = close(19, None, source="none")
    elif case == "kickoff_after_as_of":
        k = AS_OF + timedelta(hours=1)
        extra, c = trade(19, at=k - timedelta(hours=1)), close(19, kickoff=k)
    else:
        k = AS_OF - timedelta(days=181)
        extra, c = trade(19, at=k - timedelta(hours=1)), close(19, kickoff=k)
    assert run([*trades, extra], [*closes, c]) is None


def test_buy_exactly_at_kickoff_is_ignored_and_kickoff_at_as_of_is_in() -> None:
    trades, closes = uniform(19)
    assert run([*trades, trade(19, at=KICKOFF)], [*closes, close(19)]) is None
    k = AS_OF
    inc = trade(19, at=k - timedelta(hours=1))
    assert run([*trades, inc], [*closes, close(19, kickoff=k)]) == (D("0.0200"), 20)


def _mm_rows(two_sided: int) -> list[WalletPosition]:
    rows: list[WalletPosition] = []
    for i in range(20):
        for side in (0, 1) if i < two_sided else (0,):
            rows.append(
                _POS.model_copy(
                    update={
                        "token_id": f"tok-{i}-{side}",
                        "condition_id": f"0x{i:064x}",
                        "outcome_index": side,
                        "total_size": D(5000),
                        "last_event_at": AS_OF - timedelta(days=10),
                        "event_slug": slug(i),
                    }
                )
            )
    return rows


@pytest.mark.parametrize(("two_sided", "selected"), [(11, False), (10, True)])
def test_market_maker_exclusion_is_strictly_above_half_two_sided(
    two_sided: int, selected: bool
) -> None:
    result = run(*uniform(20), positions=_mm_rows(two_sided))
    assert (result is not None) is selected


@pytest.mark.parametrize(("size", "selected"), [(50, False), (100, True)])
def test_market_maker_small_size_many_markets_per_game_rule(size: int, selected: bool) -> None:
    # One-sided rows, 5 markets per game (game i // 5); median size 50 < 100 excludes,
    # median exactly 100 does not.
    rows = [
        r.model_copy(update={"total_size": D(size), "event_slug": slug(i // 5)})
        for i, r in enumerate(_mm_rows(0))
    ]
    assert (run(*uniform(20), positions=rows) is not None) is selected


def test_kickoff_exactly_180_days_before_as_of_is_in_window() -> None:
    trades, closes = uniform(19)
    k = AS_OF - timedelta(days=180)
    extra = trade(19, at=k - timedelta(hours=1))
    assert run([*trades, extra], [*closes, close(19, kickoff=k)]) == (D("0.0200"), 20)


def test_score_is_mean_of_market_clv_not_pooled_over_size() -> None:
    # 12 small markets at +0.05, 8 large ones at -0.01: mean 0.026, but pooled by size is negative.
    trades = [trade(i, size=10 if i < 12 else 1000) for i in range(20)]
    closes = [close(i, "0.45" if i < 12 else "0.39") for i in range(20)]
    assert run(trades, closes) == (D("0.0260"), 20)


def test_both_tokens_of_one_condition_are_one_market() -> None:
    trades, closes = uniform(19)
    other = trade(19).model_copy(update={"token_id": "tok-19-b", "tx_hash": "0x" + "b" * 64})
    both = [trade(19), other]
    other_close = close(19).model_copy(update={"token_id": "tok-19-b"})
    assert run([*trades, *both], [*closes, close(19), other_close]) == (D("0.0200"), 20)
    assert run([*trades, *both[1:]], [*closes, other_close]) == (D("0.0200"), 20)
    assert run([*trades, *both[:1]], [*closes, close(19)]) == (D("0.0200"), 20)
    assert run([*uniform(18)[0], *both], [*uniform(18)[1], close(19), other_close]) is None


@pytest.mark.parametrize(("winners", "selected"), [(10, False), (11, True)])
def test_zero_clv_market_does_not_count_toward_beat_share(winners: int, selected: bool) -> None:
    # Winners at +0.03, the rest at exactly 0 (close == price); the mean is >= 0.01 either way.
    closes = [close(i, "0.43" if i < winners else "0.40") for i in range(20)]
    assert (run([trade(i) for i in range(20)], closes) is not None) is selected
