"""Finding 6: are pre-kickoff prices calibrated, and do underdog take-profit rules pay?

Public data only: resolved moneyline markets in our leagues from Gamma, and 5-minute
prices from K - 3 h to K + 5 h from the Data API ``prices-history``. Both are cached as JSON
in ``--cache-dir`` and fetched only when a cache file is missing (read-only public GETs,
one request at a time, a generic User-Agent). The pre-kickoff price is the mean of the
last 30 minutes before kickoff. NBA and NFL markets give two sides (team A, team B); a
soccer market is one team (or the draw) to win, bet on its Yes side.

Take-profit rules buy a 20-50 cent underdog at the pre-kickoff price plus a half spread,
sell in play at the first 5-minute price at or above the target (minus a wider in-play half
spread), else hold to the result. Taker fees ``theta * p * (1 - p)`` per share are charged
at each trade price (International theta 0.05, US 0.0695).

Sides are not independent: a two-way game gives the mirror pair p and 1 - p, and a soccer
game gives up to three markets. Standard errors are cluster-robust by game.
Plan: docs/plans/phase4-paper.md.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypedDict, cast

from polymake.backtest.report import FEE_MODELS
from research._common import DEFAULT_CACHE_DIR, Table, base_parser, pct, write_tables
from research._stats import clustered_se

NAME = "calibration"
LEAGUES = frozenset({"nba", "nfl", "epl", "lal", "sea", "ucl", "bun", "fl1"})
SOCCER = LEAGUES - {"nba", "nfl"}
START = datetime(2026, 10, 23, tzinfo=UTC)
END = datetime(2026, 12, 21, 12, tzinfo=UTC)
GAME_LENGTH = {"nba": timedelta(hours=2, minutes=40), "nfl": timedelta(hours=3, minutes=30)}
SOCCER_LENGTH = timedelta(hours=2, minutes=10)
PRE_WINDOW = timedelta(minutes=30)
IN_PLAY_EXTRA = timedelta(hours=1)
ENTRY_HALF_SPREAD = 0.005
EXIT_HALF_SPREAD = 0.01
"""In-play books are thinner."""
THETAS = {"intl": float(FEE_MODELS["intl"].theta), "us": float(FEE_MODELS["us"].theta)}
BANDS = (
    (0.05, 0.2),
    (0.2, 0.3),
    (0.3, 0.4),
    (0.4, 0.5),
    (0.5, 0.6),
    (0.6, 0.7),
    (0.7, 0.8),
    (0.8, 0.95),
)
MIN_BAND = 15
DOG_BAND = (0.2, 0.5)
USER_AGENT = {"User-Agent": "research-script"}
GAMMA = "https://gamma-api.polymarket.com/markets/keyset"
PRICES = "https://data-api.polymarket.com/v2/prices-history"


class Market(TypedDict):
    slug: str
    league: str
    kickoff: str
    prices: list[str]
    """Settlement price of each outcome: "1", "0" or "0.5"."""
    tokens: list[str]


@dataclass(frozen=True)
class Bet:
    sport: str
    kind: str
    """``team`` or ``draw``."""
    p0: float
    """Pre-kickoff price of this side."""
    won: float
    """Payout per share: 1, 0 or 0.5."""
    path: tuple[float, ...]
    """This side's in-play prices, 5 minutes apart."""
    game: str


def bets_of(market: Market, points: Sequence[tuple[float, float]]) -> list[Bet] | str:
    """The bettable sides of one market from its first token's price history, or why not."""
    k = datetime.fromisoformat(market["kickoff"]).timestamp()
    soccer = market["league"] in SOCCER
    length = (SOCCER_LENGTH if soccer else GAME_LENGTH[market["league"]]).total_seconds()
    pre = [p for t, p in points if k - PRE_WINDOW.total_seconds() <= t < k]
    path = tuple(p for t, p in points if k <= t < k + length + IN_PLAY_EXTRA.total_seconds())
    if len(pre) < 2 or len(path) < 6:
        return "no price history around kickoff"
    try:
        pay = float(market["prices"][0])
    except (TypeError, ValueError, IndexError):
        return "bad outcome prices"
    if pay not in (0.0, 0.5, 1.0):
        return "not settled at 0, 0.5 or 1"
    p0 = sum(pre) / len(pre)
    slug = market["slug"]
    if soccer:
        kind = "draw" if slug.endswith("-draw") else "team"
        return [Bet("soccer", kind, p0, pay, path, slug.rsplit("-", 1)[0])]
    sport = market["league"]
    return [
        Bet(sport, "team", p0, pay, path, slug),
        Bet(sport, "team", 1 - p0, 1 - pay, tuple(1 - p for p in path), slug),
    ]


def fee(theta: float, p: float) -> float:
    return theta * p * (1 - p)


@dataclass(frozen=True)
class Band:
    lo: float
    hi: float
    n: int
    avg_price: float
    win_rate: float
    se: float


def calibration_bins(
    bets: Sequence[Bet], bands: Sequence[tuple[float, float]] = BANDS, min_n: int = MIN_BAND
) -> list[Band]:
    """Win rate (0.5 for a half payout) against the average pre-kickoff price, per band."""
    out: list[Band] = []
    for lo, hi in bands:
        g = [b for b in bets if lo <= b.p0 < hi]
        if len(g) < min_n:
            continue
        won = sum(b.won for b in g) / len(g)
        se = clustered_se([b.won for b in g], [b.game for b in g])
        out.append(Band(lo, hi, len(g), sum(b.p0 for b in g) / len(g), won, se))
    return out


@dataclass(frozen=True)
class Rule:
    name: str
    target: Callable[[float], float] | None
    """Sell target from the pre-kickoff price; ``None`` holds to the result."""


def _cents(c: int) -> Rule:
    return Rule(f"sell at +{c}¢", lambda p: p + c / 100)


def _relative(r: int) -> Rule:
    return Rule(f"sell at +{r}%", lambda p: p * (1 + r / 100))


RULES = (
    Rule("hold to the result", None),
    *(_cents(c) for c in (5, 10, 15, 20, 30)),
    *(_relative(r) for r in (25, 50, 100)),
)


@dataclass(frozen=True)
class RuleResult:
    rule: str
    hit_rate: float
    gross: float
    net: Mapping[str, tuple[float, float]]
    """Mean net return per $ and its standard error (clustered by game), by fee model."""


def simulate(bets: Sequence[Bet], rule: Rule) -> RuleResult:
    """Buy before kickoff, sell at the rule's target in play, else hold to the result."""
    hits = 0
    gross: list[float] = []
    net: dict[str, list[float]] = {m: [] for m in THETAS}
    for b in bets:
        buy = b.p0 + ENTRY_HALF_SPREAD
        target = None if rule.target is None else rule.target(b.p0)
        sold = None if target is None else next((p for p in b.path if p >= target), None)
        if sold is not None:
            hits += 1
            out = sold - EXIT_HALF_SPREAD
        else:
            out = b.won
        gross.append((out - buy) / buy)
        for m, theta in THETAS.items():
            cost = buy + fee(theta, buy)
            exit_fee = fee(theta, out) if sold is not None else 0.0
            net[m].append((out - exit_fee - cost) / cost)
    games = [b.game for b in bets]
    return RuleResult(
        rule.name,
        hits / len(bets),
        sum(gross) / len(gross),
        {m: (sum(xs) / len(xs), clustered_se(xs, games)) for m, xs in net.items()},
    )


# --- data -------------------------------------------------------------------------


def _kickoff(m: Mapping[str, Any]) -> datetime | None:
    raw = m.get("gameStartTime")
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("+00"):
        text += ":00"
    try:
        return datetime.fromisoformat(text).astimezone(UTC)
    except ValueError:
        return None


def _get(client: Any, url: str, params: Mapping[str, object]) -> Any:
    for attempt in range(5):
        r = client.get(url, params=params)
        if r.status_code == 429:
            time.sleep(2 + 2 * attempt)
            continue
        r.raise_for_status()
        time.sleep(0.2)
        return r.json()
    raise RuntimeError(f"rate limited: {url}")


def _fetch_markets() -> list[Market]:
    import httpx

    out: list[Market] = []
    cursor: str | None = None
    with httpx.Client(timeout=60, headers=USER_AGENT) as client:
        while True:
            params: dict[str, object] = {
                "sports_market_types": "moneyline",
                "closed": "true",
                "limit": 500,
                "end_date_min": START.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "end_date_max": (END + timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            if cursor:
                params["after_cursor"] = cursor
            body = cast("dict[str, Any]", _get(client, GAMMA, params))
            for m in cast("list[dict[str, Any]]", body.get("markets", [])):
                slug = str(m.get("slug") or "")
                league = slug.split("-", 1)[0]
                k = _kickoff(m)
                if league in LEAGUES and k is not None and START <= k < END:
                    out.append(
                        Market(
                            slug=slug,
                            league=league,
                            kickoff=k.isoformat(),
                            prices=json.loads(m["outcomePrices"]),
                            tokens=json.loads(m["clobTokenIds"]),
                        )
                    )
            cursor = cast("str | None", body.get("next_cursor"))
            print(f"  listed {len(out)} markets", file=sys.stderr)
            if not cursor:
                return out


def _fetch_prices(
    markets: Sequence[Market], cache: dict[str, list[list[float]]], path: Path
) -> None:
    import httpx

    todo = [m for m in markets if m["tokens"][0] not in cache]
    with httpx.Client(timeout=30, headers=USER_AGENT) as client:
        for n, m in enumerate(todo, 1):
            k = int(datetime.fromisoformat(m["kickoff"]).timestamp())
            params = {
                "token_id": m["tokens"][0],
                "start": k - 3 * 3600,
                "end": k + 5 * 3600,
                "bucket_seconds": 300,
            }
            body = cast("dict[str, Any]", _get(client, PRICES, params))
            rows = cast("list[dict[str, float]]", body["data"])
            cache[m["tokens"][0]] = [[p["timestamp"], p["price"]] for p in rows]
            if n % 200 == 0:
                print(f"  prices {n}/{len(todo)}", file=sys.stderr)
                path.write_text(json.dumps(cache))
    path.write_text(json.dumps(cache))


def load(cache_dir: Path) -> tuple[list[Market], dict[str, list[list[float]]]]:
    markets_path = cache_dir / "dog60_markets.json"
    prices_path = cache_dir / "dog60_prices.json"
    cache_dir.mkdir(parents=True, exist_ok=True)
    if markets_path.exists():
        markets = cast("list[Market]", json.loads(markets_path.read_text()))
    else:
        print(f"no {markets_path}: listing markets from Gamma", file=sys.stderr)
        markets = _fetch_markets()
        markets_path.write_text(json.dumps(markets))
    prices: dict[str, list[list[float]]] = {}
    if prices_path.exists():
        prices = cast("dict[str, list[list[float]]]", json.loads(prices_path.read_text()))
    if any(m["tokens"][0] not in prices for m in markets):
        print(f"fetching missing price histories into {prices_path}", file=sys.stderr)
        _fetch_prices(markets, prices, prices_path)
    return markets, prices


# --- output -----------------------------------------------------------------------


def _plot(bands: Sequence[Band], rules: Sequence[RuleResult], n_dogs: int, out_dir: Path) -> None:
    from matplotlib.ticker import MultipleLocator

    from research._chart import COLORS, SECONDARY, new_figure, save, subtitle, zero_line

    fig, (left, right) = new_figure(
        "Pre-kickoff prices are well calibrated, and no take-profit rule beats the costs",
        ncols=2,
    )
    left.plot([0, 100], [0, 100], color=SECONDARY, lw=1, ls="--")
    left.annotate("price = win rate", (62, 47), color=SECONDARY)
    left.errorbar(
        [b.avg_price * 100 for b in bands],
        [b.win_rate * 100 for b in bands],
        yerr=[2 * b.se * 100 for b in bands],
        fmt="o",
        color=COLORS[0],
        capsize=3,
        lw=1.5,
        ms=5,
    )
    left.set_xlim(0, 100)
    left.set_ylim(0, 100)
    left.set_xlabel("Average pre-kickoff price (¢)")
    left.set_ylabel("Win rate (%, ± 2 SE clustered by game)")
    n = sum(b.n for b in bands)
    subtitle(left, f"Reliability, {n:,} sides")

    height = 0.38
    names = [r.rule for r in rules]
    for k, model in enumerate(THETAS):
        y = [i + (k - 0.5) * height for i in range(len(rules))]
        x = [r.net[model][0] * 100 for r in rules]
        e = [2 * r.net[model][1] * 100 for r in rules]
        right.barh(y, x, height=height * 0.9, color=COLORS[k], label=f"{model.upper()} fee")
        right.errorbar(x, y, xerr=e, fmt="none", ecolor=SECONDARY, capsize=2, lw=1)
    zero_line(right, horizontal=False)
    right.set_yticks(range(len(names)), names)
    right.invert_yaxis()
    right.set_xlabel("Net return per $ after fees and spread (%, ± 2 SE)")
    right.xaxis.set_major_locator(MultipleLocator(5))
    right.legend(loc="lower right", fontsize=9)
    lo, hi = DOG_BAND
    subtitle(
        right,
        f"Underdogs priced {lo * 100:.0f}-{hi * 100:.0f}¢, {n_dogs:,} sides; SE clustered by game",
    )
    save(fig, out_dir, NAME)


def main(argv: Sequence[str] | None = None) -> None:
    parser = base_parser(__doc__ or "")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    args = parser.parse_args(argv)
    markets, prices = load(args.cache_dir.expanduser())
    bets: list[Bet] = []
    skipped: dict[str, int] = {}
    for m in markets:
        pts = [(float(t), float(p)) for t, p in prices.get(m["tokens"][0], [])]
        got = bets_of(m, pts)
        if isinstance(got, str):
            skipped[got] = skipped.get(got, 0) + 1
        else:
            bets += got
    games = len({b.game for b in bets})
    bands = calibration_bins(bets)
    lo, hi = DOG_BAND
    dogs = [b for b in bets if b.kind == "team" and lo <= b.p0 < hi]
    results = [simulate(dogs, r) for r in RULES]
    per_sport = {
        sport: [simulate([b for b in dogs if b.sport == sport], r) for r in RULES]
        for sport in ("nba", "nfl", "soccer")
        if sum(1 for b in dogs if b.sport == sport) >= 30
    }
    cal = Table(
        "Calibration: does a side win as often as its pre-kickoff price says?",
        ["price band", "sides", "avg price", "won", "edge", "± 2 SE"],
        [
            [
                f"{b.lo * 100:.0f}-{b.hi * 100:.0f}¢",
                str(b.n),
                f"{b.avg_price:.3f}",
                f"{b.win_rate:.1%}",
                f"{(b.win_rate - b.avg_price) * 100:+.1f} pts",
                f"{2 * b.se * 100:.1f} pts",
            ]
            for b in bands
        ],
        note="All sides: NBA and NFL teams, soccer teams and draws. A two-way game gives "
        "both p and 1 - p, so sides are not independent; standard errors are clustered by "
        "game.",
    )

    def rule_table(title: str, rs: Sequence[RuleResult], n: int) -> Table:
        return Table(
            f"{title} ({n} sides)",
            ["rule", "target hit", "gross", "net (intl)", "± 2 SE", "net (us)", "± 2 SE"],
            [
                [
                    r.rule,
                    f"{r.hit_rate:.0%}",
                    pct(r.gross),
                    pct(r.net["intl"][0]),
                    f"{2 * r.net['intl'][1] * 100:.1f}%",
                    pct(r.net["us"][0]),
                    f"{2 * r.net['us'][1] * 100:.1f}%",
                ]
                for r in rs
            ],
        )

    tables = [
        cal,
        rule_table(f"Underdogs {lo * 100:.0f}-{hi * 100:.0f}¢, all sports", results, len(dogs)),
    ]
    for sport, rs in per_sport.items():
        n = sum(1 for b in dogs if b.sport == sport)
        tables.append(rule_table(f"Underdogs {lo * 100:.0f}-{hi * 100:.0f}¢, {sport}", rs, n))
    skip_text = ", ".join(f"{k} {v}" for k, v in sorted(skipped.items())) or "none"
    write_tables(
        args.out_dir,
        NAME,
        "Pre-kickoff prices are well calibrated, and no take-profit rule beats the costs",
        f"{len(markets):,} resolved moneyline markets with kickoff from {START:%Y-%m-%d} to "
        f"{END:%Y-%m-%d} ({', '.join(sorted(LEAGUES))}); {len(bets):,} usable sides from "
        f"{games:,} games. Skipped markets: {skip_text}. Entry half spread "
        f"{ENTRY_HALF_SPREAD * 100:g}¢, in-play exit half spread {EXIT_HALF_SPREAD * 100:g}¢. "
        "Standard errors are cluster-robust by game (mirror sides of one game are not "
        "independent).",
        tables,
    )
    _plot(bands, results, len(dogs), args.out_dir)


if __name__ == "__main__":
    main()
