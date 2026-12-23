"""Read-only views over wallet trades and markets, for the explorer UI.

Pure: built from shared event types; ``polymake.explorer_cli`` loads the stores and serves
these as JSON. A bet is one wallet's fills on one token in the chosen trade window. Results
come only from the recording's resolutions; other markets show the wallet's Data API
position P&L (all-time on that token) instead. Plan: docs/plans/explorer.md.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from polymake.events.base import EventBase
from polymake.events.market import MarketDiscovered, MarketIndex
from polymake.events.primitives import Side
from polymake.events.wallet import SmartWalletSet, WalletPosition, WalletTrade

__all__ = [
    "Bet",
    "Catalog",
    "Explorer",
    "MarketCard",
    "Picked",
    "bets_of",
    "pick",
]

Json = dict[str, object]
Positions = Mapping[str, Mapping[str, Sequence[WalletPosition]]]
"""wallet -> token_id -> every stored version, oldest first."""

_HALF = Decimal("0.5")


@dataclass(frozen=True)
class MarketCard:
    condition_id: str
    title: str
    event_slug: str
    league: str
    """The recording's league, else the event slug's prefix (``nba``, ``epl``...)."""
    market_type: str | None
    kickoff_at: datetime | None
    outcomes: tuple[tuple[str, str], ...]
    """``(token_id, name)`` in outcome order."""
    winner: str | None
    """Winning ``token_id``, ``"half"``, or ``None`` when the recording has no result."""
    recorded: bool

    def payout(self, token_id: str) -> Decimal | None:
        if self.winner is None:
            return None
        if self.winner == "half":
            return _HALF
        return Decimal(1) if self.winner == token_id else Decimal(0)

    def outcome_name(self, token_id: str) -> str:
        return next((n for t, n in self.outcomes if t == token_id), "?")


def _prefix(event_slug: str) -> str:
    return event_slug.split("-", 1)[0]


class Catalog:
    """Every market seen in the recording or in any wallet's trades and positions."""

    def __init__(
        self,
        market_events: Iterable[EventBase],
        trades: Mapping[str, Sequence[WalletTrade]],
        positions: Positions,
    ) -> None:
        index = MarketIndex()
        found: dict[str, MarketDiscovered] = {}
        for e in market_events:
            index.apply(e)
            if isinstance(e, MarketDiscovered):
                found[e.payload.market.condition_id] = e
        self._cards: dict[str, MarketCard] = {}
        for cid, e in found.items():
            m = e.payload.market
            ctx = index.context(cid)
            won = index.outcome(cid)
            self._cards[cid] = MarketCard(
                condition_id=cid,
                title=m.question,
                event_slug=m.event_slug or "",
                league=m.league or _prefix(m.event_slug or "") or m.sport.value,
                market_type=m.sports_market_type,
                kickoff_at=None if ctx is None else ctx.kickoff_at,
                outcomes=tuple((o.token_id, o.outcome) for o in m.outcomes),
                winner=None if won is None else won.removeprefix("won:"),
                recorded=True,
            )
        slugs: dict[str, tuple[str, str]] = {}
        tokens: dict[str, dict[int, str]] = defaultdict(dict)
        for by_token in positions.values():
            for versions in by_token.values():
                p = versions[-1]
                slugs.setdefault(p.condition_id, (p.slug, p.event_slug))
                tokens[p.condition_id][p.outcome_index] = p.token_id
        for ts in trades.values():
            for t in ts:
                slugs.setdefault(t.condition_id, (t.event_slug, t.event_slug))
                tokens[t.condition_id][t.outcome_index] = t.token_id
        for cid, (slug, event_slug) in slugs.items():
            if cid in self._cards:
                continue
            self._cards[cid] = MarketCard(
                condition_id=cid,
                title=slug,
                event_slug=event_slug,
                league=_prefix(event_slug),
                market_type=None,
                kickoff_at=None,
                outcomes=tuple((tok, f"outcome {i}") for i, tok in sorted(tokens[cid].items())),
                winner=None,
                recorded=False,
            )

    def card(self, condition_id: str) -> MarketCard | None:
        return self._cards.get(condition_id)

    def leagues(self) -> list[str]:
        return sorted({c.league for c in self._cards.values() if c.league})


@dataclass(frozen=True)
class Bet:
    """One wallet's fills on one token, oldest first."""

    wallet: str
    condition_id: str
    token_id: str
    fills: tuple[WalletTrade, ...]

    def _sum(self, side: Side, usd: bool) -> Decimal:
        return sum(
            (f.size * f.price if usd else f.size for f in self.fills if f.side is side),
            Decimal(0),
        )

    @property
    def bought(self) -> Decimal:
        return self._sum(Side.BUY, usd=False)

    @property
    def cost(self) -> Decimal:
        return self._sum(Side.BUY, usd=True)

    @property
    def sold(self) -> Decimal:
        return self._sum(Side.SELL, usd=False)

    @property
    def proceeds(self) -> Decimal:
        return self._sum(Side.SELL, usd=True)

    def pnl(self, payout: Decimal | None) -> Decimal | None:
        """Profit to the result: net shares paid out, less cost, plus sale proceeds."""
        if payout is None:
            return None
        return (self.bought - self.sold) * payout - self.cost + self.proceeds


def bets_of(
    wallet: str, trades: Iterable[WalletTrade], start: datetime, end: datetime
) -> list[Bet]:
    """The wallet's bets from its trades in ``[start, end)``, oldest first."""
    by_token: dict[str, list[WalletTrade]] = defaultdict(list)
    for t in sorted(trades, key=lambda t: t.at):
        if start <= t.at < end:
            by_token[t.token_id].append(t)
    return [
        Bet(wallet=wallet, condition_id=fs[0].condition_id, token_id=tok, fills=tuple(fs))
        for tok, fs in by_token.items()
    ]


@dataclass(frozen=True)
class Picked:
    wallet: str
    rank: int | None
    score: Decimal | None
    n_markets: int | None


def pick(
    smart: SmartWalletSet | None,
    rank_from: int,
    rank_to: int,
    *,
    everyone: Iterable[str] = (),
) -> list[Picked]:
    """The set's wallets ranked ``rank_from..rank_to`` (1-based, inclusive), then, if
    ``everyone`` is given, every other wallet in it, unranked."""
    out: list[Picked] = []
    seen: set[str] = set()
    for rank, w in enumerate(() if smart is None else smart.payload.wallets, start=1):
        seen.add(w.wallet)
        if rank_from <= rank <= rank_to:
            out.append(Picked(w.wallet, rank, w.score, w.n_markets))
    out += [Picked(w, None, None, None) for w in sorted(set(everyone) - seen)]
    return out


def _money(d: Decimal | None) -> float | None:
    return None if d is None else float(round(d, 2))


def _price(d: Decimal | None) -> float | None:
    return None if d is None else float(round(d, 4))


def _iso(t: datetime | None) -> str | None:
    return None if t is None else t.isoformat()


def _result(payout: Decimal | None) -> str:
    if payout is None:
        return "pending"
    return {Decimal(1): "won", Decimal(0): "lost"}.get(payout, "half")


class Explorer:
    def __init__(
        self,
        catalog: Catalog,
        trades: Mapping[str, Sequence[WalletTrade]],
        positions: Positions,
    ) -> None:
        self.catalog = catalog
        self._trades = trades
        self._positions = positions

    @property
    def wallets(self) -> frozenset[str]:
        return frozenset(self._trades) | frozenset(self._positions)

    def trade_span(self) -> tuple[datetime, datetime] | None:
        ats = [t.at for ts in self._trades.values() for t in ts]
        return (min(ats), max(ats)) if ats else None

    def _bets(self, wallet: str, start: datetime, end: datetime) -> list[Bet]:
        return bets_of(wallet, self._trades.get(wallet, ()), start, end)

    def _card(self, bet: Bet) -> MarketCard:
        card = self.catalog.card(bet.condition_id)
        if card is None:  # every traded market is in the catalog; kept for safety
            raise KeyError(bet.condition_id)
        return card

    def bet_json(self, bet: Bet, *, fills: bool) -> Json:
        card = self._card(bet)
        payout = card.payout(bet.token_id)
        versions = self._positions.get(bet.wallet, {}).get(bet.token_id, ())
        pos = versions[-1] if versions else None
        first = bet.fills[0].at
        out: Json = {
            "wallet": bet.wallet,
            "condition_id": bet.condition_id,
            "title": card.title,
            "event_slug": card.event_slug,
            "league": card.league,
            "recorded": card.recorded,
            "kickoff_at": _iso(card.kickoff_at),
            "token_id": bet.token_id,
            "outcome": card.outcome_name(bet.token_id),
            "first_at": _iso(first),
            "last_at": _iso(bet.fills[-1].at),
            "mins_to_kickoff": None
            if card.kickoff_at is None
            else round((first - card.kickoff_at).total_seconds() / 60, 1),
            "n_fills": len(bet.fills),
            "cost": _money(bet.cost),
            "avg_buy": _price(bet.cost / bet.bought) if bet.bought else None,
            "proceeds": _money(bet.proceeds),
            "avg_sell": _price(bet.proceeds / bet.sold) if bet.sold else None,
            "result": _result(payout),
            "pnl": _money(bet.pnl(payout)),
            "position": None
            if pos is None
            else {
                "status": pos.run,
                "lost": pos.current_price == 0,
                "pnl": _money(pos.total_pnl),
            },
        }
        if fills:
            out["fills"] = [
                {
                    "at": _iso(f.at),
                    "side": f.side.value,
                    "price": _price(f.price),
                    "size": _money(f.size),
                    "usd": _money(f.size * f.price),
                }
                for f in bet.fills
            ]
        return out

    @staticmethod
    def _tally(rows: Sequence[Json]) -> Json:
        done = [r for r in rows if r["pnl"] is not None]
        cost = sum((Decimal(str(r["cost"])) for r in done), Decimal(0))
        pnl = sum((Decimal(str(r["pnl"])) for r in done), Decimal(0))
        return {
            "bets": len(rows),
            "resolved": len(done),
            "won": sum(1 for r in done if r["result"] == "won"),
            "lost": sum(1 for r in done if r["result"] == "lost"),
            "cost": _money(sum((Decimal(str(r["cost"])) for r in rows), Decimal(0))),
            "resolved_cost": _money(cost),
            "pnl": _money(pnl),
            "return": None if not cost else float(round(pnl / cost, 4)),
        }

    def wallet_rows(self, picked: Sequence[Picked], start: datetime, end: datetime) -> list[Json]:
        out: list[Json] = []
        for p in picked:
            rows = [self.bet_json(b, fills=False) for b in self._bets(p.wallet, start, end)]
            recorded = sum((Decimal(str(r["cost"])) for r in rows if r["recorded"]), Decimal(0))
            tally = self._tally(rows)
            out.append(
                {
                    "wallet": p.wallet,
                    "rank": p.rank,
                    "score": _money(p.score),
                    "n_markets": p.n_markets,
                    "markets": len({r["condition_id"] for r in rows}),
                    "recorded_cost": _money(recorded),
                    **tally,
                }
            )
        return out

    def wallet_detail(self, wallet: str, start: datetime, end: datetime) -> Json:
        rows = [self.bet_json(b, fills=True) for b in self._bets(wallet, start, end)]
        return {"wallet": wallet, "summary": self._tally(rows), "bets": rows}

    def _market_bets(
        self, picked: Sequence[Picked], start: datetime, end: datetime
    ) -> dict[str, list[tuple[Picked, Bet]]]:
        by_market: dict[str, list[tuple[Picked, Bet]]] = defaultdict(list)
        for p in picked:
            for b in self._bets(p.wallet, start, end):
                by_market[b.condition_id].append((p, b))
        return by_market

    def market_rows(
        self,
        picked: Sequence[Picked],
        start: datetime,
        end: datetime,
        *,
        query: str = "",
        league: str = "",
        recorded_only: bool = False,
    ) -> list[Json]:
        q = query.strip().lower()
        out: list[Json] = []
        for cid, pairs in self._market_bets(picked, start, end).items():
            card = self.catalog.card(cid)
            if card is None or (recorded_only and not card.recorded):
                continue
            if league and card.league != league:
                continue
            if q and q not in card.title.lower() and q not in card.event_slug.lower():
                continue
            sides: list[Json] = []
            for tok, name in card.outcomes:
                on = [(p, b) for p, b in pairs if b.token_id == tok]
                sides.append(
                    {
                        "outcome": name,
                        "won": card.payout(tok) == 1,
                        "wallets": len({p.wallet for p, _ in on}),
                        "cost": _money(sum((b.cost for _, b in on), Decimal(0))),
                    }
                )
            out.append(
                {
                    "condition_id": cid,
                    "title": card.title,
                    "event_slug": card.event_slug,
                    "league": card.league,
                    "recorded": card.recorded,
                    "kickoff_at": _iso(card.kickoff_at),
                    "result": "pending"
                    if card.winner is None
                    else "half"
                    if card.winner == "half"
                    else card.outcome_name(card.winner),
                    "wallets": len({p.wallet for p, _ in pairs}),
                    "cost": _money(sum((b.cost for _, b in pairs), Decimal(0))),
                    "first_at": _iso(min(b.fills[0].at for _, b in pairs)),
                    "sides": sides,
                }
            )
        return out

    def market_detail(
        self, condition_id: str, picked: Sequence[Picked], start: datetime, end: datetime
    ) -> Json | None:
        card = self.catalog.card(condition_id)
        if card is None:
            return None
        pairs = self._market_bets(picked, start, end).get(condition_id, [])
        bets: list[Json] = []
        for p, b in sorted(pairs, key=lambda pb: -pb[1].cost):
            bets.append({"rank": p.rank, **self.bet_json(b, fills=True)})
        return {
            "condition_id": condition_id,
            "title": card.title,
            "event_slug": card.event_slug,
            "league": card.league,
            "market_type": card.market_type,
            "recorded": card.recorded,
            "kickoff_at": _iso(card.kickoff_at),
            "outcomes": [
                {"token_id": t, "name": n, "won": card.payout(t) == 1} for t, n in card.outcomes
            ],
            "winner": card.winner,
            "bets": bets,
        }
