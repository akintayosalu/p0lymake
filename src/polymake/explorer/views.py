"""Read-only views over wallet trades and markets, for the explorer UI.

Pure: built from shared event types; ``polymake.explorer_cli`` loads the stores and serves
these as JSON. A bet is one wallet's fills on one token from its first buy on; it belongs to
the trade window holding that buy. A result is the recording's, else one verdict per market
from every wallet's latest stored positions: ``current_price`` exactly 1 is a vote for won and
exactly 0 for lost, from any run (a CLOSED row may hold a frozen pre-result price, so any
conflict, or any 0.5, leaves the market pending; "half" comes only from the recording), else
Gamma's when it has the market closed, resolved and priced exactly 1/0 (Gamma is consulted
only through the injected lookup of the live price cache). Names: the recording's, else the
stored position's title and outcome, else Gamma's, else the slug's. Smart sets are the stored
``wallet.smart_set`` events, never rescored here. Plans: docs/plans/explorer.md,
docs/plans/strategies-explorer.md (Wallets tab revisions, steps W1 and W2). Won and lost
count resolved bets held to the result; a bet sold in full before it is ``exited``.
"""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import Literal, Protocol

from polymake.events.base import EventBase
from polymake.events.market import MarketDiscovered, MarketIndex
from polymake.events.primitives import Side
from polymake.events.wallet import PositionRun, SmartWalletSet
from polymake.explorer.names import market_title, side_name
from polymake.explorer.prices import GammaMarket, Price, final_winner, price_json

__all__ = [
    "Bet",
    "Catalog",
    "Explorer",
    "MarketCard",
    "Picked",
    "bets_of",
    "pick",
    "rank_in",
    "scorer_label",
    "set_json",
    "stored_sets",
    "verdicts",
    "with_gamma",
]

Json = dict[str, object]


class TradeRow(Protocol):
    """What the views read of a trade (``fold.Fill``)."""

    @property
    def token_id(self) -> str: ...
    @property
    def condition_id(self) -> str: ...
    @property
    def outcome_index(self) -> int: ...
    @property
    def side(self) -> Side: ...
    @property
    def price(self) -> Decimal: ...
    @property
    def size(self) -> Decimal: ...
    @property
    def at(self) -> datetime: ...
    @property
    def event_slug(self) -> str: ...


class PositionRow(Protocol):
    """What the views read of a position (``fold.Holding``)."""

    @property
    def token_id(self) -> str: ...
    @property
    def condition_id(self) -> str: ...
    @property
    def outcome_index(self) -> int: ...
    @property
    def current_price(self) -> Decimal: ...
    @property
    def total_pnl(self) -> Decimal: ...
    @property
    def run(self) -> PositionRun: ...
    @property
    def slug(self) -> str: ...
    @property
    def event_slug(self) -> str: ...
    @property
    def title(self) -> str | None: ...
    @property
    def outcome(self) -> str | None: ...


Positions = Mapping[str, Mapping[str, PositionRow]]
"""wallet -> token_id -> the latest stored version."""

_HALF = Decimal("0.5")
ResultSource = Literal["recording", "polymarket", "gamma"]
Quote = Callable[[str], Price]
"""The current display price of a token."""


@dataclass(frozen=True, slots=True)
class Verdict:
    winner: str | None
    lost: tuple[str, ...]


def verdicts(positions: Positions) -> dict[str, Verdict]:
    """condition -> what the wallets' latest positions agree on; absent on any conflict (two
    tokens at 1, a token at both 1 and 0, any 0.5) or with no vote at all."""
    won: dict[str, str] = {}
    lost: dict[str, tuple[str, ...]] = {}  # tuples: a set per market doubled the load's peak
    conflicts: set[str] = set()
    for by_token in positions.values():
        for p in by_token.values():
            cid = p.condition_id
            if p.current_price == 1:
                if won.setdefault(cid, p.token_id) != p.token_id:
                    conflicts.add(cid)
            elif p.current_price == 0:
                zeros = lost.get(cid, ())
                if p.token_id not in zeros:
                    lost[cid] = (*zeros, p.token_id)
            elif p.current_price == _HALF:
                conflicts.add(cid)
    return {
        cid: Verdict(won.get(cid), lost.get(cid, ()))
        for cid in won.keys() | lost.keys()
        if cid not in conflicts and won.get(cid) not in lost.get(cid, ())
    }


@dataclass(frozen=True, slots=True)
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
    """Winning ``token_id``, ``"half"``, or ``None`` while unknown."""
    recorded: bool
    source: ResultSource | None = None
    """Where ``winner`` and ``lost`` came from."""
    lost: tuple[str, ...] = ()
    """Tokens known lost while the winner is unknown (positions only)."""
    slug: str = ""
    """The raw Polymarket slug (the market's, else its event's) behind an unrecorded card."""
    fixed: tuple[str, ...] = ()
    """``"title"`` and the token ids whose names came from a stored position (Gamma keeps
    them)."""

    def payout(self, token_id: str) -> Decimal | None:
        if self.winner is None:
            return Decimal(0) if token_id in self.lost else None
        if self.winner == "half":
            return _HALF
        return Decimal(1) if self.winner == token_id else Decimal(0)

    def outcome_name(self, token_id: str) -> str:
        return next((n for t, n in self.outcomes if t == token_id), "?")


def _prefix(event_slug: str) -> str:
    return event_slug.split("-", 1)[0]


def with_gamma(card: MarketCard, m: GammaMarket | None) -> MarketCard:
    """The card with Gamma's names (unrecorded markets, where no stored name) and, while it
    has no result, Gamma's winner; a winner the positions call lost is ignored."""
    if m is None or m.condition_id != card.condition_id:
        return card
    if not card.recorded:
        names = dict(card.outcomes)
        if m.outcomes is not None and len(m.outcomes) == len(m.token_ids):
            names |= {t: n for t, n in zip(m.token_ids, m.outcomes, strict=True) if n}
        stored = {t: n for t, n in card.outcomes if t in card.fixed}
        order = [*m.token_ids, *(t for t, _ in card.outcomes if t not in m.token_ids)]
        title = card.title if "title" in card.fixed or not m.question else m.question
        outcomes = tuple((t, stored.get(t) or names.get(t, "?")) for t in order)
        card = replace(card, title=title, outcomes=outcomes)
    won = final_winner(m)
    if card.winner is None and won is not None and won not in card.lost:
        lost = tuple(t for t in m.token_ids if t != won)
        card = replace(card, winner=won, lost=lost, source="gamma")
    return card


class Catalog:
    """Every market seen in the recording or in any wallet's trades and positions."""

    def __init__(
        self,
        market_events: Iterable[EventBase],
        trades: Mapping[str, Sequence[TradeRow]],
        positions: Positions,
        gamma: Callable[[str], GammaMarket | None] | None = None,
    ) -> None:
        self._gamma = gamma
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
                source=None if won is None else "recording",
            )
        # (market slug, or None when only trades name it, which carry the event slug only)
        slugs: dict[str, tuple[str | None, str]] = {}
        tokens: dict[str, dict[int, str]] = defaultdict(dict)
        titles: dict[str, str] = {}
        sides: dict[str, str] = {}
        for by_token in positions.values():
            for p in by_token.values():
                slugs.setdefault(p.condition_id, (p.slug, p.event_slug))
                tokens[p.condition_id][p.outcome_index] = p.token_id
                if p.title:
                    titles.setdefault(p.condition_id, p.title)
                if p.outcome:
                    sides.setdefault(p.token_id, p.outcome)
        for ts in trades.values():
            for t in ts:
                slugs.setdefault(t.condition_id, (None, t.event_slug))
                tokens[t.condition_id][t.outcome_index] = t.token_id
        for cid, (slug, event_slug) in slugs.items():
            if cid in self._cards:
                continue
            fixed = tuple(tok for tok in tokens[cid].values() if tok in sides)
            self._cards[cid] = MarketCard(
                condition_id=cid,
                title=market_title(slug, event_slug, titles.get(cid)),
                event_slug=event_slug,
                league=_prefix(event_slug),
                market_type=None,
                kickoff_at=None,
                outcomes=tuple(
                    (tok, side_name(slug, i, sides.get(tok)))
                    for i, tok in sorted(tokens[cid].items())
                ),
                winner=None,
                recorded=False,
                slug=slug or event_slug,
                fixed=(*fixed, "title") if cid in titles else fixed,
            )
        for cid, v in verdicts(positions).items():
            card = self._cards.get(cid)
            if card is not None and card.winner is None:
                self._cards[cid] = replace(card, winner=v.winner, lost=v.lost, source="polymarket")

    def card(self, condition_id: str) -> MarketCard | None:
        card = self._cards.get(condition_id)
        if card is None or self._gamma is None:
            return card
        return with_gamma(card, self._gamma(condition_id))

    def leagues(self) -> list[str]:
        return sorted({c.league for c in self._cards.values() if c.league})


@dataclass(frozen=True, slots=True)
class Bet:
    """One wallet's fills on one token, oldest first."""

    wallet: str
    condition_id: str
    token_id: str
    fills: tuple[TradeRow, ...]

    def _sum(self, side: Side, usd: bool) -> Decimal:
        return sum(
            (f.size * f.price if usd else f.size for f in self.fills if f.side is side),
            Decimal(0),
        )

    @property
    def first_buy(self) -> datetime:
        return next(f.at for f in self.fills if f.side is Side.BUY)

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

    @property
    def partial(self) -> bool:
        """Sold more than it bought: shares from before the stored history were sold."""
        return self.sold > self.bought

    @property
    def exited(self) -> bool:
        """Sold every share it bought (and no more), so its P&L is the sale's."""
        return self.sold == self.bought

    def pnl(self, payout: Decimal | None) -> Decimal | None:
        """Profit to the result: net shares paid out, less cost, plus sale proceeds."""
        if payout is None or self.partial:
            return None
        return (self.bought - self.sold) * payout - self.cost + self.proceeds


def _first_buy(b: Bet) -> datetime:
    return b.first_buy


def bets_of(wallet: str, trades: Iterable[TradeRow]) -> list[Bet]:
    """The wallet's bets by first buy, each with every fill from that buy on. Tokens never
    bought are no bet."""
    by_token: dict[str, list[TradeRow]] = defaultdict(list)
    for t in sorted(trades, key=lambda t: t.at):
        if t.side is Side.BUY or t.token_id in by_token:
            by_token[t.token_id].append(t)
    bets = [
        Bet(wallet=wallet, condition_id=fs[0].condition_id, token_id=tok, fills=tuple(fs))
        for tok, fs in by_token.items()
    ]
    return sorted(bets, key=_first_buy)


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


def scorer_label(s: SmartWalletSet) -> str:
    return f"{s.payload.definition_id}@{s.payload.version}"


def stored_sets(sets: Iterable[SmartWalletSet]) -> dict[str, list[SmartWalletSet]]:
    """Each scorer's sets, newest first: by ``as_of``, then the later in ``sets`` first."""
    by_label: dict[str, list[tuple[datetime, int, SmartWalletSet]]] = defaultdict(list)
    for i, s in enumerate(sets):
        by_label[scorer_label(s)].append((s.payload.as_of, i, s))
    return {
        label: [s for _, _, s in sorted(found, key=lambda x: (x[0], x[1]), reverse=True)]
        for label, found in by_label.items()
    }


def set_json(s: SmartWalletSet) -> Json:
    return {
        "id": str(s.event_id),
        "as_of": s.payload.as_of.isoformat(),
        "ts": s.ts.isoformat(),
        "wallets": len(s.payload.wallets),
    }


def rank_in(smart: SmartWalletSet | None, wallet: str) -> int | None:
    if smart is None:
        return None
    return next((i for i, w in enumerate(smart.payload.wallets, 1) if w.wallet == wallet), None)


def _money(d: Decimal | None) -> float | None:
    return None if d is None else float(round(d, 2))


def _price(d: Decimal | None) -> float | None:
    return None if d is None else float(round(d, 4))


def _iso(t: datetime | None) -> str | None:
    return None if t is None else t.isoformat()


def _market_result(card: MarketCard) -> str:
    if card.winner is None:
        return "pending"
    return "half" if card.winner == "half" else card.outcome_name(card.winner)


def _result(payout: Decimal | None) -> str:
    if payout is None:
        return "pending"
    return {Decimal(1): "won", Decimal(0): "lost"}.get(payout, "half")


class Explorer:
    def __init__(
        self,
        catalog: Catalog,
        trades: Mapping[str, Sequence[TradeRow]],
        positions: Positions,
        capped: frozenset[str] = frozenset(),
    ) -> None:
        self.catalog = catalog
        self._positions = positions
        self._capped = capped
        self._bets = {w: bets_of(w, ts) for w, ts in trades.items()}
        self.wallets = frozenset(trades) | frozenset(positions)
        self.trade_span: tuple[datetime, datetime] | None = None
        """The first and last trade's time."""
        if any(trades.values()):
            first = min(t.at for ts in trades.values() for t in ts)
            self.trade_span = first, max(t.at for ts in trades.values() for t in ts)

    def bets(self, wallet: str, start: datetime, end: datetime) -> list[Bet]:
        """The wallet's bets whose first buy is in ``[start, end)``; their later fills count
        also after ``end``."""
        found = self._bets.get(wallet, [])
        lo = bisect_left(found, start, key=_first_buy)
        return found[lo : bisect_left(found, end, key=_first_buy)]

    def market_bets(
        self, picked: Sequence[Picked], start: datetime, end: datetime
    ) -> dict[str, list[tuple[Picked, Bet]]]:
        """The picked wallets' bets in the window, by market."""
        by_market: dict[str, list[tuple[Picked, Bet]]] = defaultdict(list)
        for p in picked:
            for b in self.bets(p.wallet, start, end):
                by_market[b.condition_id].append((p, b))
        return by_market

    def _card(self, bet: Bet) -> MarketCard:
        card = self.catalog.card(bet.condition_id)
        if card is None:  # every traded market is in the catalog; kept for safety
            raise KeyError(bet.condition_id)
        return card

    def bet_json(self, bet: Bet, *, fills: bool, quote: Quote | None = None) -> Json:
        """``quote``: add the token's current price while the result is unknown."""
        card = self._card(bet)
        pos = self._positions.get(bet.wallet, {}).get(bet.token_id)
        payout = card.payout(bet.token_id)
        first = bet.first_buy
        out: Json = {
            "wallet": bet.wallet,
            "condition_id": bet.condition_id,
            "title": card.title,
            "slug": card.slug,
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
            "result_source": None if payout is None else card.source,
            "pnl": _money(bet.pnl(payout)),
            "partial": bet.partial,
            "exited": bet.exited,
            "pm_pnl": None if pos is None else _money(pos.total_pnl),
            "pm_status": None if pos is None else pos.run,
        }
        if quote is not None:
            out["price"] = None if payout is not None else price_json(quote(bet.token_id))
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
        pm = [Decimal(str(r["pm_pnl"])) for r in rows if r["pm_pnl"] is not None]
        held = [r for r in done if not r["exited"]]
        return {
            "bets": len(rows),
            "resolved": len(done),
            "won": sum(1 for r in held if r["result"] == "won"),
            "lost": sum(1 for r in held if r["result"] == "lost"),
            "exited": len(done) - len(held),
            "cost": _money(sum((Decimal(str(r["cost"])) for r in rows), Decimal(0))),
            "resolved_cost": _money(cost),
            "pnl": _money(pnl),
            "return": None if not cost else float(round(pnl / cost, 4)),
            "pm_pnl": _money(sum(pm, Decimal(0))) if pm else None,
        }

    def wallet_rows(self, picked: Sequence[Picked], start: datetime, end: datetime) -> list[Json]:
        out: list[Json] = []
        for p in picked:
            rows = [self.bet_json(b, fills=False) for b in self.bets(p.wallet, start, end)]
            recorded = sum((Decimal(str(r["cost"])) for r in rows if r["recorded"]), Decimal(0))
            tally = self._tally(rows)
            out.append(
                {
                    "wallet": p.wallet,
                    "capped": p.wallet in self._capped,
                    "rank": p.rank,
                    "score": _money(p.score),
                    "n_markets": p.n_markets,
                    "markets": len({r["condition_id"] for r in rows}),
                    "recorded_cost": _money(recorded),
                    **tally,
                }
            )
        return out

    def wallet_detail(
        self, wallet: str, start: datetime, end: datetime, quote: Quote | None = None
    ) -> Json:
        rows = [self.bet_json(b, fills=True, quote=quote) for b in self.bets(wallet, start, end)]
        return {
            "wallet": wallet,
            "capped": wallet in self._capped,
            "summary": self._tally(rows),
            "bets": rows,
        }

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
        for cid, pairs in self.market_bets(picked, start, end).items():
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
                    "slug": card.slug,
                    "event_slug": card.event_slug,
                    "league": card.league,
                    "recorded": card.recorded,
                    "kickoff_at": _iso(card.kickoff_at),
                    "result": _market_result(card),
                    "result_source": card.source,
                    "wallets": len({p.wallet for p, _ in pairs}),
                    "cost": _money(sum((b.cost for _, b in pairs), Decimal(0))),
                    "first_at": _iso(min(b.first_buy for _, b in pairs)),
                    "sides": sides,
                }
            )
        return out

    def market_detail(
        self,
        condition_id: str,
        picked: Sequence[Picked],
        start: datetime,
        end: datetime,
        quote: Quote | None = None,
    ) -> Json | None:
        card = self.catalog.card(condition_id)
        if card is None:
            return None
        pairs = self.market_bets(picked, start, end).get(condition_id, [])
        bets: list[Json] = []
        for p, b in sorted(pairs, key=lambda pb: -pb[1].cost):
            bets.append({"rank": p.rank, **self.bet_json(b, fills=True, quote=quote)})
        return {
            "condition_id": condition_id,
            "title": card.title,
            "slug": card.slug,
            "event_slug": card.event_slug,
            "league": card.league,
            "market_type": card.market_type,
            "recorded": card.recorded,
            "kickoff_at": _iso(card.kickoff_at),
            "outcomes": [
                {
                    "token_id": t,
                    "name": n,
                    "won": card.payout(t) == 1,
                    "price": None if quote is None else price_json(quote(t)),
                }
                for t, n in card.outcomes
            ],
            "winner": card.winner,
            "result": _market_result(card),
            "result_source": card.source,
            "bets": bets,
        }
