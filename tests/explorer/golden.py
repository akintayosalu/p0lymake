"""The explorer golden fixture: a wallets, a recording and a paper store, built in code.

Every timestamp lies in ``[NOW - 30 d, NOW]`` and every event id is fixed, so two builds
write the same stores. Wallets: A (rank 1 of the newest ``sports_pnl@1``, in the paper set),
B (rank 2, capped), C (only in the older set), D (in no set), E (fetched, never traded). The
paper store is built with ``tests/explorer/paper_events.py`` and the band books with
``tests/conftest.py``: editing those factories changes golden files. Plan:
docs/plans/explorer-memory.md (G1).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import cast
from uuid import UUID

from polymake.backtest.config import FollowingConfig
from polymake.events.base import EventBase
from polymake.events.book import BandSnapshot
from polymake.events.market import (
    LifecyclePayload,
    MarketDiscovered,
    MarketDiscoveredPayload,
    MarketInfo,
    MarketLifecycleChanged,
    OutcomeToken,
)
from polymake.events.order import OrderFilled, OrderRejected
from polymake.events.position import PositionSettled
from polymake.events.primitives import Component, LifecycleState, ResolutionKind, Side, Sport
from polymake.events.risk import RiskDecision
from polymake.events.signal import SmartFlowSignal
from polymake.events.wallet import (
    ClosesResolved,
    ClosesResolvedPayload,
    PositionRun,
    SmartWalletSet,
    SmartWalletSetPayload,
    TokenClose,
    WalletPosition,
    WalletPositionsFetched,
    WalletPositionsPayload,
    WalletScore,
    WalletTrade,
    WalletTradesFetched,
    WalletTradesPayload,
)
from polymake.explorer_cli import App
from polymake.paper import following_of
from polymake.paper_config import PaperConfig
from polymake.paper_config import load_config as load_paper_config
from polymake.store.sqlite import SqliteEventStore
from polymake.wallets.config import WalletsConfig
from polymake.wallets_cli import load_config as load_wallets_config
from tests.conftest import FixedClock, make_band_snapshot
from tests.explorer.paper_events import (
    FOLLOWINGS,
    Then,
    chain,
    exit_,
    moneyline,
    order,
    settled,
)
from tests.explorer.paper_events import stored_run as paper_run

GOLDEN_DIR = Path(__file__).parents[1] / "fixtures" / "explorer_golden"
D = Decimal
M = timedelta(minutes=1)
H = timedelta(hours=1)
DAY = timedelta(days=1)
T0 = datetime(2026, 11, 27, 12, tzinfo=UTC)
"""Kickoff of the paper factories' market (``tests.conftest.T0``)."""
NOW = T0 + DAY
A, B, C, WD, E = ("0x" + c * 40 for c in "abcde")
CR, CP = "0xcond1", "0xcond2"
"""The recorded markets: ``CR`` won by tokA, ``CP`` pending (kickoff tomorrow)."""
M1, M2, M3, M4, M5, M6, M7 = ("0x" + c * 64 for c in "1234567")
SLUGS = {
    CR: "epl-ars-che-2026-11-27",
    CP: "nba-lal-bos-2026-11-29",
    M1: "nba-nyk-mia-2026-11-22",
    M2: "nba-gsw-phx-2026-11-25",
    M3: "nfl-kc-buf-2026-11-23",
    M4: "nfl-dal-nyg-2026-11-24",
    M5: "epl-liv-mci-2026-11-26",
    M6: "lal-rma-bar-2026-11-29",
    M7: "epl-tot-new-2026-11-26",
}
TOKENS = {CR: ("tokA", "tokB"), CP: ("tokC", "tokD")}
BUY, SELL = Side.BUY, Side.SELL
Row = WalletTrade | WalletPosition


def token(cid: str, index: int) -> str:
    return TOKENS[cid][index] if cid in TOKENS else f"{cid[2:4]}-{index}"


def _trade(cid: str, index: int, side: Side, size: str, price: str, at: timedelta) -> WalletTrade:
    """A fill ``at`` before ``NOW``, its names unlike any position's (the views ignore them)."""
    key = f"{cid}/{index}/{side.value}/{size}/{price}/{at}".encode()
    return WalletTrade(
        token_id=token(cid, index),
        condition_id=cid,
        outcome_index=index,
        side=side,
        price=D(price),
        size=D(size),
        at=NOW - at,
        event_slug=SLUGS[cid],
        tx_hash="0x" + hashlib.sha256(key).hexdigest()[:16],
        title=f"trade title {SLUGS[cid]}",
        outcome=f"trade outcome {index}",
    )


def _pos(
    cid: str,
    index: int,
    price: str,
    run: PositionRun = "REDEEMABLE",
    title: str | None = None,
    outcome: str | None = None,
) -> WalletPosition:
    return WalletPosition(
        token_id=token(cid, index),
        condition_id=cid,
        outcome_index=index,
        run=run,
        current_price=D(price),
        avg_price=D("0.5"),
        total_size=D(100),
        realized_pnl=D(0),
        total_pnl=(D(price) - D("0.5")) * 100,
        entry_fees_usdc=D(0),
        first_entry_at=NOW - 6 * DAY,
        last_event_at=NOW - 2 * DAY,
        end_date=None,
        slug=SLUGS[cid],
        event_slug=SLUGS[cid],
        negative_risk=False,
        title=title,
        outcome=outcome,
    )


def _fetch(wallet: str, at: timedelta, *rows: Row, capped: bool = False) -> EventBase:
    """A positions fetch of ``rows`` if they are positions, else a trades fetch."""
    positions = tuple(r for r in rows if isinstance(r, WalletPosition))
    if positions:
        payload = WalletPositionsPayload(
            wallet=wallet, since=None, capped=capped, positions=positions
        )
        return WalletPositionsFetched(ts=NOW - at, source=Component.WALLETS, payload=payload)
    trades = tuple(r for r in rows if isinstance(r, WalletTrade))
    paid = WalletTradesPayload(wallet=wallet, since=None, capped=capped, trades=trades)
    return WalletTradesFetched(ts=NOW - at, source=Component.WALLETS, payload=paid)


def _set(n: int, version: str, at: timedelta, *wallets: tuple[str, bool]) -> SmartWalletSet:
    scores = tuple(
        WalletScore(wallet=w, score=D(10 - i), n_markets=30 - i, capped=capped)
        for i, (w, capped) in enumerate(wallets)
    )
    payload = SmartWalletSetPayload(
        definition_id="sports_pnl", version=version, as_of=NOW - at, candidates=9, wallets=scores
    )
    return SmartWalletSet(
        event_id=UUID(int=n), ts=NOW - at, source=Component.WALLETS, payload=payload
    )


OLD1 = _set(901, "1", 5 * DAY, (C, False), (A, False))
NEW1 = _set(902, "1", 30 * H, (A, False), (B, True))
NEW2 = _set(903, "2", 30 * H, (B, True))


def wallet_events() -> list[EventBase]:
    knicks = "Knicks vs. Heat", "Knicks"
    a_m2 = _trade(M2, 0, BUY, "50", "0.20", 3 * DAY)
    close = TokenClose(
        token_id="tokA", condition_id=CR, kickoff_at=T0, price=D("0.41"), source="band_mid"
    )
    events = [
        # A: three daily fetches of one position (untitled first), and an untitled M6 row
        _fetch(A, 3 * DAY, _pos(M1, 0, "0.55", "CLOSED"), _pos(M6, 1, "0.52", "CLOSED")),
        _fetch(A, 2 * DAY, _pos(M1, 0, "0.60", "CLOSED", *knicks)),
        _fetch(A, DAY, _pos(M1, 0, "1", "REDEEMABLE", *knicks), _pos(M2, 0, "1")),
        _fetch(A, DAY, _pos(M4, 0, "1", "CLOSED")),
        _fetch(
            A,
            4 * DAY,
            _trade(M1, 0, BUY, "200", "0.50", 6 * DAY),
            _trade(M4, 0, BUY, "100", "0.30", 5 * DAY),
            _trade(M4, 0, SELL, "100", "0.45", 4 * DAY + H),  # exited, sold after that day
        ),
        _fetch(
            A,
            H,
            _trade(M1, 0, BUY, "200", "0.50", 6 * DAY),  # fetched twice: one fill
            a_m2,
            a_m2.model_copy(update={"tx_hash": "0xa6"}),  # only the tx hash differs: two fills
            _trade(CR, 0, BUY, "100", "0.40", 29 * H),
        ),
        # B (capped): the lost side of M2, a partial bet on M4's loser, both recorded markets
        _fetch(B, DAY, _pos(M2, 1, "0", "REDEEMABLE_LOST"), capped=True),
        _fetch(
            B,
            H,
            _trade(M4, 1, BUY, "50", "0.60", 5 * DAY),
            _trade(M4, 1, SELL, "80", "0.55", 4 * DAY),
            _trade(M2, 1, BUY, "100", "0.80", 3 * DAY),
            _trade(M3, 0, BUY, "100", "0.45", 3 * DAY),  # trades only: no slug, no result
            _trade(CR, 1, BUY, "100", "0.58", 28 * H),
            _trade(CP, 0, BUY, "100", "0.35", 2 * H),
            capped=True,
        ),
        # C: M5's first 1-vote (D casts the other), and M7's only vote, a 0
        _fetch(C, DAY, _pos(M5, 0, "1"), _pos(M7, 1, "0", "REDEEMABLE_LOST")),
        _fetch(
            C,
            H,
            _trade(M5, 0, BUY, "100", "0.40", 2 * DAY),
            _trade(M7, 0, BUY, "100", "0.30", 2 * DAY),
            _trade(M7, 1, BUY, "100", "0.65", 2 * DAY),
        ),
        # D: M6's only title, a later M1 title that loses to A's, and two fills at one time
        _fetch(
            WD,
            DAY,
            _pos(M6, 0, "0.45", "CLOSED", "Real Madrid vs. Barcelona", "Real Madrid"),
            _pos(M1, 0, "1", "REDEEMABLE", "New York vs. Miami", "New York"),
            _pos(M5, 1, "1"),
        ),
        _fetch(
            WD,
            H,
            _trade(M1, 1, BUY, "100", "0.45", 2 * DAY),  # the only trade on M1's outcome 1
            _trade(M6, 0, BUY, "100", "0.40", DAY),
            _trade(M6, 0, BUY, "50", "0.42", DAY),
        ),
        # E: an empty trades fetch and a positions-only fetch
        _fetch(E, 2 * H),
        _fetch(E, 2 * H, _pos(M2, 0, "1")),
        ClosesResolved(
            ts=NOW - DAY, source=Component.WALLETS, payload=ClosesResolvedPayload(closes=(close,))
        ),
    ]
    pinned = [e.model_copy(update={"event_id": UUID(int=i)}) for i, e in enumerate(events, 1)]
    return [*pinned, OLD1, NEW1, NEW2]


def _market(n: int, cid: str, question: str, names: tuple[str, str], league: str) -> EventBase:
    info = MarketInfo(
        market_id=f"m{n}",
        condition_id=cid,
        slug=None,
        question=question,
        sport=Sport.SOCCER if league == "epl" else Sport.NBA,
        outcomes=tuple(
            OutcomeToken(token_id=t, outcome=o) for t, o in zip(TOKENS[cid], names, strict=True)
        ),
        game_start_at=T0 if cid == CR else NOW + DAY,
        liquidity=None,
        event_slug=SLUGS[cid],
        accepting_orders=None,
        league=league,
        sports_market_type="moneyline",
    )
    payload = MarketDiscoveredPayload(market=info)
    return MarketDiscovered(
        event_id=UUID(int=n), ts=NOW - 2 * DAY, source=Component.DISCOVERY, payload=payload
    )


def recording_events() -> list[EventBase]:
    won = LifecyclePayload(
        market_id="m1",
        condition_id=CR,
        from_state=LifecycleState.IN_PLAY,
        to_state=LifecycleState.RESOLVED,
        resolution_kind=ResolutionKind.NORMAL,
        winning_token_id="tokA",
        accepting_orders=False,
    )
    book = make_band_snapshot(ts=NOW - 5 * M, token_id="tokC")
    return [
        _market(1, CR, "Arsenal vs Chelsea?", ("Arsenal", "Chelsea"), "epl"),
        _market(2, CP, "Lakers vs. Celtics", ("Lakers", "Celtics"), "nba"),
        MarketLifecycleChanged(
            event_id=UUID(int=3), ts=T0 + 3 * H, source=Component.DISCOVERY, payload=won
        ),
        BandSnapshot.create(book.ts, book.payload.model_copy(update={"condition_id": CP})),
    ]


async def paper_events() -> list[EventBase]:
    """A entered (f1), sold part and settled the rest; B's order opened a position (top20)."""
    followings = tuple(following_of(FollowingConfig.model_validate(f)) for f in FOLLOWINGS)

    def entered(following: str, n: int) -> Then:
        def then(sig: SmartFlowSignal) -> list[EventBase]:
            return chain(sig, n) if sig.payload.following == following else []

        return then

    inputs = [
        moneyline(),
        NEW1,
        NEW2,
        order(1, A, seen=T0 - 3 * H),
        order(2, WD, token="tokB", seen=T0 - 2 * H),
        order(3, A, size="50", seen=T0 - 2 * H + M),
        order(4, B, token="tokB", price="0.55", seen=T0 - 90 * M),
        # a market the paper run does not follow: listed only with markets=all
        order(5, A, token="tokX", cid="0xdota", slug="dota2-lgd-spirit-2026-11-27", seen=T0 - H),
    ]
    entries = {1: entered("f1", 0), 4: entered("follow1-pnl2-top20", 1)}
    events = [
        *await paper_run(inputs, followings, entries),
        *exit_(1, "40", "0.70", "0.58", T0 - H),
        settled("60", "1", T0 + 3 * H),
        make_band_snapshot(ts=NOW - 5 * M, token_id="tokB"),
    ]
    # the factories give these a random id; nothing refers to them
    random = (OrderFilled, OrderRejected, PositionSettled, RiskDecision)
    return [
        e.model_copy(update={"event_id": UUID(int=800_000 + i)}) if isinstance(e, random) else e
        for i, e in enumerate(events)
    ]


async def _write(path: Path, events: Sequence[EventBase]) -> None:
    store = await SqliteEventStore.open(path, clock=FixedClock(NOW))
    try:
        await store.append_many(events)
    finally:
        await store.close()


async def append_later_fetch(stores: Stores) -> None:
    """What the next daily job would store: a changed M1 price, a new trade and a new set."""
    later = [
        _fetch(A, 30 * M, _pos(M1, 0, "0", "REDEEMABLE_LOST"), _pos(M3, 1, "1")),
        _fetch(WD, 30 * M, _trade(M3, 1, BUY, "10", "0.50", 2 * H)),
        _set(904, "1", 20 * M, (WD, False), (A, False)),
    ]
    await _write(stores.root / "wallets.sqlite", later)


@dataclass(frozen=True)
class Stores:
    root: Path
    wallets_toml: Path
    paper_toml: Path
    wallets: WalletsConfig
    paper: PaperConfig


def _toml(value: object) -> str:
    """A TOML value: a string, an int or an inline table of those."""
    if isinstance(value, dict):
        items = cast(dict[str, object], value).items()
        return "{ " + ", ".join(f"{k} = {_toml(v)}" for k, v in items) + " }"
    return json.dumps(value)


def build(root: Path) -> Stores:
    """Write the three stores and their configs (TOML, as the CLIs read them) under ``root``."""
    asyncio.run(_write(root / "wallets.sqlite", wallet_events()))
    asyncio.run(_write(root / "events.sqlite", recording_events()))
    asyncio.run(_write(root / "paper.sqlite", asyncio.run(paper_events())))
    wallets_toml, paper_toml = root / "wallets.toml", root / "paper.toml"
    scorers = ", ".join(
        f'{{ kind = "wallet_scorer", definition_id = "sports_pnl", version = "{v}" }}' for v in "12"
    )
    wallets_toml.write_text(
        f"store_path = {json.dumps(str(root / 'wallets.sqlite'))}\n"
        f"recording_store_path = {json.dumps(str(root / 'events.sqlite'))}\n"
        f"scorers = [{scorers}]\n"
    )
    paper_toml.write_text(
        f"wallets_config = {json.dumps(str(wallets_toml))}\n"
        f"store_path = {json.dumps(str(root / 'paper.sqlite'))}\n\n"
        "[portfolio]\nbankroll = 5000\nmax_open = 10\n\n"
        + "".join(
            "\n[[followings]]\n" + "".join(f"{k} = {_toml(v)}\n" for k, v in f.items())
            for f in FOLLOWINGS
        )
    )
    paper = load_paper_config(paper_toml)
    return Stores(root, wallets_toml, paper_toml, load_wallets_config(wallets_toml), paper)


def app(stores: Stores, *, public: bool) -> App:
    """The loaded explorer over ``stores`` at ``NOW``, with no live prices."""
    loaded = App(stores.wallets, FixedClock(NOW), stores.paper, public=public)
    loaded.load()
    return loaded
