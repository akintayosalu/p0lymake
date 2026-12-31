"""Every smart-wallet order the paper run saw, and what each following made of it.

Rule skips are not stored, so they are derived: ``polymake.explorer_cli`` replays the stored
inputs (smart sets, market events, orders) in write order through a fresh ``SignalEngine``, as
``PaperEngine.restore`` does, and passes each disposition to ``observe`` before the order
reaches ``apply``. A derived signal is then followed down the stored chain:
signal -> entry intent (``causation_id``) -> ``risk.decision`` (``intent_id``) -> fill or
rejection. Derived signal ids must equal the stored ones; every difference is counted and
shown. A signal without an entry intent was skipped by the strategy: ``held`` when its
portfolio already claimed the token (an entry intent not blocked or rejected since, as
``StrategyEngine`` holds it), else ``strategy skip``. An order on a market the engine did not
know is ``before_discovery`` if the market was discovered later, else ``not_followed_market``.
Skip reasons come from this checkout's rule code: a rule change that keeps every signal and
no-signal decision the same cannot show up as a mismatch. A row is named from the paper
store's market, else the injected lookup (stored or Gamma names), else the order's own fills
(Data API title and outcome, else the event slug and ``outcome N``). Rows default to orders on
our leagues' markets: one the paper run discovered (discovery lists only its leagues), else
one whose event slug's league (the injected ``league_of``) is ours; an undeterminable league
is "other". Counts and the funnel always cover every market.

``apply`` takes events in write order and may be called again with only the newer ones. Not
thread-safe: call ``observe``, ``apply`` and ``view`` under one lock.
Plan: docs/plans/strategies-explorer.md (G2, G3).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from uuid import UUID

from polymake.events.base import EventBase
from polymake.events.leagues import DEFAULT_LEAGUE_CODES
from polymake.events.market import MarketDiscovered, MarketInfo
from polymake.events.order import OrderFilled, OrderIntent, OrderRejected
from polymake.events.risk import RiskDecision, RiskDecisionPayload
from polymake.events.signal import SmartFlowSignal, WalletTradeSeen
from polymake.explorer.names import market_title, side_name

__all__ = ["GAP", "Followed", "SignalLog"]

Json = dict[str, object]
GAP = timedelta(minutes=15)
"""No stored order for longer than this: the paper run was probably down."""

_Disp = tuple[str, int | None, UUID | None]
"""(disposition, rank, derived signal id)"""
_NOT_IN_SET: _Disp = ("not_in_set", None, None)
Names = Callable[[str, str], tuple[str | None, str | None]]
"""(condition id, token id) -> (market title, outcome name), each ``None`` when unknown."""

_STAGES = (
    "Orders",
    "Wallet in the set, within rank",
    "Market followed",
    "Passed the rule (signal)",
    "Entered (order intent)",
    "Passed risk",
    "Filled",
)
_RISK = {
    "per_market": "over the per-market limit",
    "per_sport": "over the per-sport limit",
    "total": "over the total exposure limit",
    "open_positions": "at the maximum number of open positions",
    "daily_loss": "the daily loss limit was reached",
    "kill_switch": "the kill switch was on",
    "min_size": "below the minimum size after resizing",
}
_REJECTED = {
    "no_book": "no usable book to fill against",
    "no_liquidity": "too little liquidity in the book at the limit price",
    "retention": "the book was too old to fill against",
}
_FIXED = {
    "not_in_set": "the wallet was not in the strategy's wallet set when the order was seen",
    "before_discovery": "seen before the paper run discovered this market",
    "mismatch:not_stored": "a signal derived here that the paper run did not store",
    "held": "the strategy already held, or was entering, this token",
    "strategy skip": "the strategy did not size an entry for this signal",
    "pending:risk": "no risk decision stored yet",
    "pending:fill": "risk passed it; no fill or rejection stored yet",
    "filled": "copied: the paper order filled",
}


@dataclass(frozen=True)
class Followed:
    """A paper following, as the view needs it."""

    name: str
    max_rank: int | None
    skips: Mapping[str, str]
    """Its rule's skip reasons in plain English."""


@dataclass(frozen=True, slots=True)
class _Order:
    order_id: UUID
    wallet: str
    condition_id: str
    token_id: str
    side: str
    vwap: Decimal
    size: Decimal
    at: datetime
    seen_at: datetime
    league: str | None
    """From the fill's event slug."""
    title: str
    """Readable from the order's fills, for a market named nowhere else."""
    outcome_name: str
    dispositions: tuple[_Disp, ...]
    """One per following, in following order."""


@dataclass(frozen=True, slots=True)
class _Stored:
    following: str | None
    order_id: UUID | None
    held: bool
    """Its portfolio had claimed the token when the signal was stored."""


def _stage(outcome: str) -> int:
    """How far down the funnel (index into ``_STAGES``) a row got."""
    if outcome in ("not_in_set", "rank_filtered"):
        return 0
    if outcome in ("not_followed_market", "before_discovery"):
        return 1
    if outcome.startswith("rule:"):
        return 2
    if outcome in ("held", "strategy skip", "mismatch:not_stored"):
        return 3
    if outcome.startswith("blocked:") or outcome == "pending:risk":
        return 4
    if outcome == "filled" or outcome.startswith("resized:"):
        return 6
    return 5  # rejected or pending:fill


def _iso(t: datetime | None) -> str | None:
    return None if t is None else t.isoformat()


class SignalLog:
    def __init__(
        self,
        followed: Sequence[Followed],
        *,
        default_portfolio: str,
        not_followed: str = "not a market the paper run follows",
        leagues: Collection[str] = DEFAULT_LEAGUE_CODES,
        league_of: Callable[[str], str | None] = lambda _: None,
    ) -> None:
        """``default_portfolio``: the strategy's portfolio for a signal without a following;
        ``not_followed``: why an order's market was never discovered, in plain English;
        ``leagues``: ours, the paper run's discovery leagues; ``league_of``: an event slug's
        league, ``None`` when it can't be told."""
        self._followed = tuple(followed)
        self._leagues = frozenset(leagues)
        self._league_of = league_of
        self._slot = {f.name: i for i, f in enumerate(self._followed)}
        if len(self._slot) != len(self._followed):
            raise ValueError("duplicate following name")
        self._default = default_portfolio
        self._not_followed = not_followed
        self._seen: list[tuple[str, UUID, _Disp]] = []
        self._orders: list[_Order] = []
        self._texts: dict[str, str] = {}
        """One object per repeated wallet, market or name, shared by the orders."""
        self._dispositions: dict[tuple[_Disp, ...], tuple[_Disp, ...]] = {}
        self._markets: dict[str, MarketInfo] = {}
        self._stored: dict[UUID, _Stored] = {}
        self._entries: dict[UUID, UUID] = {}
        """Signal id to its entry intent's id."""
        self._decisions: dict[UUID, RiskDecisionPayload] = {}
        self._rejected: dict[UUID, str] = {}
        self._filled: set[UUID] = set()
        self._claims: dict[tuple[str, str], set[UUID]] = {}
        self._claim_of: dict[UUID, tuple[str, str]] = {}

    @property
    def orders(self) -> int:
        return len(self._orders)

    def observe(
        self,
        name: str,
        order_id: UUID,
        disposition: str,
        signal_id: UUID | None,
        rank: int | None,
    ) -> None:
        """One following's disposition of the order ``apply`` gets next."""
        self._seen.append((name, order_id, (disposition, rank, signal_id)))

    def apply(self, events: Iterable[EventBase]) -> None:
        for e in events:
            if isinstance(e, WalletTradeSeen):
                self._add_order(e)
            elif isinstance(e, MarketDiscovered):
                self._markets[e.payload.market.condition_id] = e.payload.market
            elif isinstance(e, SmartFlowSignal):
                p = e.payload
                key = (p.following or self._default, p.token_id)
                held = bool(self._claims.get(key))
                self._stored[e.event_id] = _Stored(p.following, e.causation_id, held)
            elif isinstance(e, OrderIntent):
                if e.payload.purpose == "entry" and e.causation_id is not None:
                    self._entries.setdefault(e.causation_id, e.event_id)
                    key = (e.payload.portfolio, e.payload.token_id)
                    self._claims.setdefault(key, set()).add(e.event_id)
                    self._claim_of[e.event_id] = key
            elif isinstance(e, RiskDecision):
                self._decisions[e.payload.intent_id] = e.payload
                if e.payload.verdict == "blocked":
                    self._release(e.payload.intent_id)
            elif isinstance(e, OrderRejected):
                self._rejected.setdefault(e.payload.intent_id, e.payload.reason)
                self._release(e.payload.intent_id)
            elif isinstance(e, OrderFilled):
                self._filled.add(e.payload.intent_id)

    def _release(self, intent_id: UUID) -> None:
        key = self._claim_of.pop(intent_id, None)
        if key is not None:
            self._claims[key].discard(intent_id)

    def _add_order(self, e: WalletTradeSeen) -> None:
        found: list[_Disp] = [_NOT_IN_SET] * len(self._followed)
        for name, order_id, disp in self._seen:
            if order_id != e.event_id:
                raise ValueError(f"disposition of order {order_id} observed before {e.event_id}")
            found[self._slot[name]] = _NOT_IN_SET if disp == _NOT_IN_SET else disp
        self._seen.clear()
        p = e.payload
        f = p.fills[0]
        league = self._league_of(f.event_slug)
        disps = tuple(found)
        self._orders.append(
            _Order(
                e.event_id,
                self._text(p.wallet),
                self._text(p.condition_id),
                self._text(p.token_id),
                p.side.value,
                p.vwap,
                p.size,
                p.at,
                p.seen_at,
                None if league is None else self._text(league),
                self._text(market_title(None, f.event_slug, f.title)),
                self._text(side_name(None, f.outcome_index, f.outcome)),
                # only a signal's id is unique; the rest repeat across orders
                disps
                if any(d[2] is not None for d in disps)
                else self._dispositions.setdefault(disps, disps),
            )
        )

    def _text(self, s: str) -> str:
        return self._texts.setdefault(s, s)

    # --- view ------------------------------------------------------------------------------

    def _ours(self, o: _Order) -> bool:
        info = self._markets.get(o.condition_id)
        if info is not None:
            return info.league is None or info.league in self._leagues
        return o.league in self._leagues

    def _outcome(self, disp: _Disp, condition_id: str) -> tuple[str, UUID | None]:
        """The row's outcome and, once one exists, its entry intent's id."""
        disposition, _, signal_id = disp
        if disposition == "unknown_market":
            later = condition_id in self._markets
            return ("before_discovery" if later else "not_followed_market"), None
        if disposition != "signal" or signal_id is None:
            return disposition, None
        stored = self._stored.get(signal_id)
        if stored is None:
            return "mismatch:not_stored", None
        entry = self._entries.get(signal_id)
        if entry is None:
            return ("held" if stored.held else "strategy skip"), None
        decision = self._decisions.get(entry)
        if decision is None:
            return "pending:risk", entry
        if decision.verdict == "blocked":
            return f"blocked:{','.join(decision.reasons)}", entry
        if (reason := self._rejected.get(entry)) is not None:
            return f"rejected:{reason}", entry
        if entry not in self._filled:
            return "pending:fill", entry
        if decision.verdict == "resized":
            return f"resized:{','.join(decision.reasons)} → filled", entry
        return "filled", entry

    def _label(self, slot: int, outcome: str) -> str:
        kind, _, detail = outcome.partition(":")
        if outcome in _FIXED:
            return _FIXED[outcome]
        if outcome == "not_followed_market":
            return self._not_followed
        if outcome == "rank_filtered":
            top = self._followed[slot].max_rank
            return f"the wallet ranked below the strategy's top {top}"
        if kind == "rule":
            return self._followed[slot].skips.get(detail, detail)
        if kind == "rejected":
            return _REJECTED.get(detail, detail)
        reasons = "; ".join(_RISK.get(r, r) for r in detail.split(" ")[0].split(","))
        if kind == "blocked":
            return f"risk blocked it: {reasons}"
        return f"risk resized it ({reasons}), then it filled"

    def _mismatches(self, slot: int, name: str) -> tuple[Json, dict[UUID, str]]:
        """Derived signals not stored and stored ones not derived; the orders they flag."""
        derived: set[UUID] = set()
        flagged: dict[UUID, str] = {}
        examples: list[Json] = []
        for o in self._orders:
            disposition, _, sid = o.dispositions[slot]
            if disposition == "signal" and sid is not None:
                derived.add(sid)
                if sid not in self._stored:
                    flagged[o.order_id] = f"derived signal {sid} is not stored"
                    examples.append({"order_id": str(o.order_id), "signal_id": str(sid)})
        not_stored = len(examples)
        stored = [(sid, s) for sid, s in self._stored.items() if s.following == name]
        for sid, s in stored:
            if sid in derived:
                continue
            examples.append({"order_id": _str(s.order_id), "signal_id": str(sid)})
            if s.order_id is not None:
                flagged[s.order_id] = f"stored signal {sid} was not derived"
        body: Json = {
            "derived": len(derived),
            "stored": len(stored),
            "unknown_followings": sum(
                1 for x in self._stored.values() if x.following not in self._slot
            ),
            "derived_not_stored": not_stored,
            "stored_not_derived": len(examples) - not_stored,
            "examples": examples[:20],
        }
        return body, flagged

    def _gaps(self) -> list[Json]:
        times = sorted(o.seen_at for o in self._orders)
        gaps: list[Json] = [
            {
                "from": a.isoformat(),
                "to": b.isoformat(),
                "minutes": round((b - a) / timedelta(minutes=1)),
            }
            for a, b in pairwise(times)
            if b - a > GAP
        ]
        return gaps[::-1]

    def view(
        self,
        name: str,
        *,
        result: Callable[[UUID], str | None],
        outcome: str = "",
        wallet: str = "",
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 500,
        everyone: bool = False,
        all_markets: bool = False,
        names: Names | None = None,
        show: Callable[[list[str]], None] | None = None,
    ) -> Json | None:
        """The following's orders, newest first; ``None`` for an unknown following.

        Without ``everyone`` only orders by wallets in its active set (rank-filtered ones
        too). ``wallet``, ``start`` and ``end`` (on the seen time) narrow the counts and rows;
        ``outcome``, ``limit`` and, without ``all_markets``, our leagues only the rows.
        ``show`` gets the condition ids of the rows' markets the paper store does not name.
        """
        slot = self._slot.get(name)
        if slot is None:
            return None
        wallet = wallet.lower()
        scoped: list[tuple[_Order, str, UUID | None]] = []
        for o in reversed(self._orders):
            disp = o.dispositions[slot]
            if not everyone and disp[0] == "not_in_set":
                continue
            if wallet and o.wallet != wallet:
                continue
            if (start is not None and o.seen_at < start) or (end is not None and o.seen_at >= end):
                continue
            scoped.append((o, *self._outcome(disp, o.condition_id)))
        scoped.sort(key=lambda r: r[0].seen_at, reverse=True)  # ties: newest written first
        counts = Counter(r[1] for r in scoped)
        stages = Counter(_stage(k) for k in counts.elements())
        mismatches, flagged = self._mismatches(slot, name)
        mine = [self._ours(r[0]) for r in scoped]
        listed = [r for r, m in zip(scoped, mine, strict=True) if all_markets or m]
        chosen = [r for r in listed if not outcome or r[1] == outcome]
        shown = chosen[:limit]
        if show is not None:
            unnamed = {o.condition_id for o, _, _ in shown if o.condition_id not in self._markets}
            show(sorted(unnamed))
        return {
            "name": name,
            "orders": "all" if everyone else "set",
            "markets": "all" if all_markets else "ours",
            "leagues": sorted(self._leagues),
            "total": len(scoped),
            "other_markets": mine.count(False),
            "matched": len(chosen),
            "counts": [
                {"outcome": k, "n": n, "label": self._label(slot, k), "stage": _stage(k)}
                for k, n in sorted(counts.items(), key=lambda kv: (_stage(kv[0]), -kv[1], kv[0]))
            ],
            "funnel": [
                {"stage": label, "n": sum(n for s, n in stages.items() if s >= i)}
                for i, label in enumerate(_STAGES)
            ],
            "mismatches": mismatches,
            "gaps": self._gaps(),
            "rows": [self._row(o, slot, k, entry, result, flagged, names) for o, k, entry in shown],
        }

    def _row(
        self,
        o: _Order,
        slot: int,
        outcome: str,
        entry: UUID | None,
        result: Callable[[UUID], str | None],
        flagged: dict[UUID, str],
        names: Names | None,
    ) -> Json:
        info = self._markets.get(o.condition_id)
        title = None if info is None else info.question
        name = None
        if info is not None:
            name = next((x.outcome for x in info.outcomes if x.token_id == o.token_id), None)
        if (title is None or name is None) and names is not None:
            known_title, known_name = names(o.condition_id, o.token_id)
            title, name = title or known_title, name or known_name
        _, rank, signal_id = o.dispositions[slot]
        filled = outcome == "filled" or outcome.startswith("resized:")
        return {
            "order_id": str(o.order_id),
            "wallet": o.wallet,
            "rank": rank,
            "condition_id": o.condition_id,
            "token_id": o.token_id,
            "title": title or o.title,
            "market_outcome": name or o.outcome_name,
            "kickoff_at": None if info is None else _iso(info.game_start_at),
            "side": o.side,
            "vwap": float(round(o.vwap, 4)),
            "size": float(round(o.size, 2)),
            "notional": float(round(o.size * o.vwap, 2)),
            "at": o.at.isoformat(),
            "seen_at": o.seen_at.isoformat(),
            "lag_s": round((o.seen_at - o.at).total_seconds()),
            "outcome": outcome,
            "label": self._label(slot, outcome),
            "result": result(entry) if filled and entry is not None else None,
            "signal_id": None if signal_id is None else str(signal_id),
            "entry_id": None if entry is None else str(entry),
            "mismatch": flagged.get(o.order_id),
        }


def _str(u: UUID | None) -> str | None:
    return None if u is None else str(u)
