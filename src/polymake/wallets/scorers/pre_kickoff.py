"""``pre_kickoff@1``: pre-kickoff BUYs that beat the close (plan phase2-wallets, S11c, OP11).

Thresholds are pinned here for version "1" (OP6); changing one means a new version.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal

from polymake.contracts.plugins import Description, ScoringInput
from polymake.events.wallet import TokenClose, WalletPosition, WalletScore, WalletTrade
from polymake.wallets.history import known_at
from polymake.wallets.parse import league_of
from polymake.wallets.scorers.common import MarketMakerRule, is_market_maker, leagues_text

__all__ = ["DESCRIPTIONS", "PreKickoffV1"]

LEAGUES = frozenset({"nba", "nfl", "epl", "lal", "bun", "sea", "fl1", "ucl"})
LOOKBACK = timedelta(days=180)
MARKET_MAKER = MarketMakerRule(Decimal("0.5"), Decimal(100), 5)
MIN_MARKETS = 20
MIN_MEAN_CLV = Decimal("0.01")
MIN_BEAT_SHARE = Decimal("0.55")
_QUANTUM = Decimal("0.0001")


class PreKickoffV1:
    """Selects wallets with >= 20 markets, mean CLV >= 1c and CLV > 0 in >= 55% of markets."""

    @property
    def definition_id(self) -> str:
        return "pre_kickoff"

    @property
    def version(self) -> str:
        return "1"

    def score(self, data: ScoringInput, *, as_of: datetime) -> Sequence[WalletScore]:
        since = as_of - LOOKBACK
        selected: list[WalletScore] = []
        for wallet, trades in data.trades.items():
            clvs = _clv_by_market(trades, data.closes, since=since, as_of=as_of)
            rows = [
                p
                for p in data.positions.get(wallet, ())
                if league_of(p.event_slug) in LEAGUES and known_at(p) >= since
            ]
            result = _score_wallet(wallet, list(clvs.values()), rows)
            if result is not None:
                selected.append(result)
        selected.sort(key=lambda s: (-s.score, s.wallet))
        return selected


def _clv_by_market(
    trades: Sequence[WalletTrade],
    closes: Mapping[str, TokenClose],
    *,
    since: datetime,
    as_of: datetime,
) -> dict[str, Decimal]:
    """Per ``condition_id``: size-weighted ``close - price`` over scored BUYs (price units)."""
    gain: dict[str, Decimal] = {}
    size: dict[str, Decimal] = {}
    for t in trades:
        c = closes.get(t.token_id)
        if (
            t.side != "BUY"
            or c is None
            or c.price is None
            or league_of(t.event_slug) not in LEAGUES
            or not since <= c.kickoff_at <= as_of
            or t.at >= c.kickoff_at
        ):
            continue
        gain[t.condition_id] = gain.get(t.condition_id, Decimal(0)) + t.size * (c.price - t.price)
        size[t.condition_id] = size.get(t.condition_id, Decimal(0)) + t.size
    return {m: gain[m] / size[m] for m in gain}


def _score_wallet(
    wallet: str, clvs: Sequence[Decimal], rows: Sequence[WalletPosition]
) -> WalletScore | None:
    n = len(clvs)
    if n < MIN_MARKETS:
        return None
    mean = sum(clvs, Decimal(0)) / n
    beat = Decimal(sum(1 for v in clvs if v > 0)) / n
    if mean < MIN_MEAN_CLV or beat < MIN_BEAT_SHARE or is_market_maker(rows, MARKET_MAKER):
        return None
    score = mean.quantize(_QUANTUM, rounding=ROUND_HALF_EVEN)
    return WalletScore(wallet=wallet, score=score, n_markets=n, capped=False)


DESCRIPTIONS: Mapping[tuple[str, str], Description] = {
    ("pre_kickoff", "1"): Description(
        short="wallets that beat the closing price, ranked by average closing-line value",
        text=(
            f"Wallets whose pre-kickoff BUYs cover at least {MIN_MARKETS} markets in the last "
            f"{LOOKBACK.days} days across {leagues_text(LEAGUES)}, beat the closing price by "
            f"at least {MIN_MEAN_CLV * 100:.0f}¢ on average and in at least "
            f"{MIN_BEAT_SHARE:.0%} of those markets, and are not market makers "
            f"({MARKET_MAKER.text()}). Ranked by the average closing-line value."
        ),
        points=(
            f"Pre-kickoff BUYs in at least {MIN_MARKETS} markets in the last {LOOKBACK.days} "
            f"days across {leagues_text(LEAGUES)}",
            f"Beat the closing price by at least {MIN_MEAN_CLV * 100:.0f}¢ on average",
            f"Beat the closing price in at least {MIN_BEAT_SHARE:.0%} of those markets",
            f"Not a market maker ({MARKET_MAKER.text()})",
            "Ranked by the average closing-line value",
        ),
        unit="price",
    )
}
