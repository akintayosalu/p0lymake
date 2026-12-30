# Results: does following Polymarket's "smart money" work?

POLYMAKE is a signal research platform for Polymarket sports markets. It records order books and
trades, scores wallets, turns their trades into signals, and evaluates those signals with
backtests over recorded books and with live paper trading. This report covers what that
evaluation found for the first signal family: copying the pre-kickoff buys of wallets that
rank well on profit.

Every figure here is rebuilt by a script in [`research/`](../research/README.md) from the
platform's own data. Each figure has a table beside it in [`figures/`](figures/) with the exact
numbers, exclusions and caveats. Wallet addresses are shortened.

## Summary

- **Copying smart wallets does not pay after costs.** Selling 2 minutes before kickoff loses
  about **8.5% per position after US fees**, with a tight interval, at every signal delay from 0
  to 300 seconds. Holding to the result is also negative (−6% to −8%) but not significant.
- **Speed is not the problem.** We see a smart wallet's trade a median **143 s** after it happens,
  and the backtest result barely changes between an oracle (0 s) and 300 s.
- **Past winners do not keep winning.** Among leaderboard wallets, rank correlations of return
  between periods are at most +0.13. Wallets profitable in three periods in a row: **19, against
  19.5 expected by chance**.
- **Agreement adds nothing.** Sides many tracked wallets hold win about as often as their price
  says. Across all bet types, heavy agreement does worse than the price (−5.2 points at 80%+).
- **Prices are calibrated.** Across 988 games, pre-kickoff prices match win rates in every
  price band, and no take-profit rule on underdogs beats the fees.
- **Individual edge exists, but following the leaderboard did not capture it.** The top wallet
  made $2.2M at about +5.6% per dollar, almost all in $10k+ bets.
- **Live paper trading agrees with both the finding and the backtest.** Over 5.5 days one of
  three portfolios made money and no return is distinguishable from zero. On trades taken by
  both, paper and backtest returns differ by at most 0.1 points.
- **Engineering:** the book store uses about **50 times less disk** per order-book update than
  the first design, with every stored book checked exact against the exchange about a million
  times ([details](book-storage-results.md)).

## The question

Polymarket's sports leaderboard shows wallets with large profits. If some of them are skilled,
and we can see their trades fast enough, buying the same side shortly after them should make
money. That needs three things to hold:

1. **We see their trades quickly**, before the price moves.
2. **Their skill persists**: last period's winners are next period's winners.
3. **Copying survives costs**: the spread we cross and the exchange's taker fee.

## Data

| Source | What | Window |
|---|---|---|
| Recorder (CLOB WebSocket) | Order books within 5¢ of the touch and all trades, for NBA, NFL and soccer moneylines | 2026-12-16 onward, 30-day book retention |
| Wallet store (Data API) | Positions and trades of 969 wallets seeded from the top 500 of the sports leaderboard (all-time and monthly PnL) | Positions back to 2025-11, up to 2026-12-23 |
| Shadow signal watcher | When we saw each smart-wallet order, against its fill time | 2026-12-22 to 2026-12-23 |
| Public price history (Gamma, Data API) | Pre-kickoff and in-play prices of 1,890 resolved moneyline markets | Kickoffs 2026-10-23 to 2026-12-21 |
| Paper run | Live paper trading with the full pipeline | 2026-12-23 to 2026-12-29 |

## Method

The same event flow runs live, in paper trading and in backtests:

```
wallet scores → smart sets → signal engine → strategy → risk gate → order manager → position watchers
```

- **Smart sets.** Pluggable, versioned scorers pick wallets with at least 30 sports markets in
  180 days, ROI of at least 5% and at least $1,000 profit without their single best market (and
  not market makers). `sports_pnl@1` ranks them by net ROI, `sports_pnl@2` by profit minus their
  best market. A "following" picks a set and
  a signal rule, for example `follow1-pnl1-all`: one smart wallet buying a moneyline at least 10
  minutes before kickoff.
- **Backtest.** Smart-wallet trades are replayed at a chosen delay over the recorded order books.
  Each signal buys $100 at the recorded ask; the position is sold at the bid 2 minutes before
  kickoff or held to the result. Fees use the exchange formula
  θ × shares × p × (1 − p), with θ = 0.0695 for Polymarket US.
- **Uncertainty.** Intervals are 95% bootstraps clustered by market, or standard errors clustered
  by game, because both sides of a game and a game's markets move together.
- **Selection.** The wallets come from the profit leaderboard, so they were chosen on results in
  the periods studied. That can create or hide correlations, so results are about leaderboard
  wallets, not all bettors. Each table says so.

## Findings

### 1. Copying loses after costs, at every delay

![Selling before kickoff loses about 8.5% after US fees at every delay](figures/backtest_delay.png)

Selling before kickoff loses **−8.3% to −8.6%** per position after US fees, with an interval
of about ±1 point. Before fees it is already −2.4%, and US fees take about 6 more points. Holding to the result averages
**−6.2% to −7.8%**, with an interval from about −19% to +6%. The delay barely matters: the
oracle (0 s) is no better than 300 s. ([table](figures/backtest_delay.md))

### 2. The pipeline is fast enough

![We see a smart wallet's trade about 2.4 minutes after it happens](figures/signal_delay.png)

The watcher sees a smart wallet's order a median **143 s** after its fill (90th percentile
283 s, 27,274 orders); it polls the public Data API for their trades. The paper
run measured the same delay live (p50 141 s, p90 278 s). Finding 1 shows that a faster feed
would not change the answer. ([table](figures/signal_delay.md))

### 3. Entries we could not fill were not hidden winners

![Entries we could not fill were not hidden winners](figures/rejected_entries.png)

Many signals arrive for markets with no recorded book, so the backtest cannot fill them. If
those had won more, the backtest would understate the signals. Scored at the wallet's own
price, unfilled entries returned **−14.2%** against **−3.9%** for filled ones, with overlapping
intervals. ([table](figures/rejected_entries.md))

### 4. Past returns do not predict future returns

![Little persistence among leaderboard-selected wallets](figures/persistence.png)

Wallets were ranked by return per dollar in Apr–Jun, Sep–Oct and Nov–Dec. Rank correlations
between consecutive periods are between −0.44 and +0.13; most intervals include zero. Of 107
wallets active in all three periods on moneylines, **19 were profitable every time, against
19.5 expected if each period were a coin toss** at the observed rates. The right panel shows
the top quarter of Apr–Jun doing worst afterwards. ([table](figures/persistence.md))

### 5. Agreement among smart wallets does not beat the price

![Leaderboard wallets agreeing on a side does not beat its price](figures/consensus.png)

Over 223,045 settled positions, the win rate of a side minus its average entry price is near
zero however many tracked wallets hold it. On moneylines every group is within about 2
standard errors of zero. Across all bet types, the more one-sided the tracked wallets are, the
worse the side does (−2.7 points at 60–80%, −5.2 at 80%+). ([table](figures/consensus.md))

### 6. Prices are calibrated, and take-profit does not help underdogs

![Pre-kickoff prices are well calibrated, and no take-profit rule beats the costs](figures/calibration.png)

Across 988 games and 2,407 sides, every price band wins about as often as its pre-kickoff price
says. For underdogs at 20–50¢ (923 sides), holding to the result returns −3.5% after US fees;
every take-profit rule tested (+5¢ to +30¢, +25% to +100%) does worse, −5.6% to −9.1%,
because each early exit pays the spread and the fee. ([table](figures/calibration.md))

### 7. What a profitable wallet looks like

![Almost all of the top wallet's profit is in $10k+ bets](figures/top_wallet.png)

The top wallet by profit minus its best market, `0x6ac5…4b6e`, made **$2.2M on $39.5M** staked on moneylines
(+5.6% per dollar), almost all from bets of $10k or more. It was chosen for its profit, so this
shows where the profit came from, not that it will continue. Whether a follower captures this
kind of edge is what finding 1 tests for the leaderboard as a whole. ([table](figures/top_wallet.md))

### 8. Paper trading

![Over 5.5 days one of three portfolios made money, and none is distinguishable from zero](figures/paper_run.png)

Three smart-wallet definitions traded live for 5.5 days (2026-12-23 to 2026-12-29), each with
its own $10,000 portfolio, the US fee model and the risk gate (3% per market, 25% per sport,
50% total, 25 open positions, 5% daily loss). Positions are held to the result.

| Following | Realized after fees | Closed | Won / lost | Mean return per position [95% CI] |
|---|---:|---:|---:|---:|
| `follow1-pnl1-all` | +$512 (+5.1%) | 109 | 62 / 47 | +7.6% [−5.7%, +21.0%] |
| `follow1-pnl2-top20` | −$751 (−7.5%) | 50 | 24 / 26 | −16.2% [−37.8%, +3.1%] |
| `follow2-pnl1-all` | −$72 (−0.7%) | 99 | 52 / 47 | −0.3% [−12.1%, +13.6%] |

**No following shows an edge**: every interval includes zero, which fits finding 1. The three
share wallets and games, so they are not independent. After the first day all three were ahead
by $263 to $311, a reminder of how little a short run says. At the end, 27 positions were still
open; they are left out of the returns.

**The backtest reproduces the paper trades.** Replaying the same days at a 170 s delay, 219 of
the 285 paper entries (77%) also appear in the backtest. On the matched entries that have
resolved (89, 28 and 77), the mean return differs by **at most 0.1 points** (−0.07, +0.10 and
−0.09). We did not trace the entries that don't match one by one;
likely reasons are orders seen at different times, smart sets scored at different hours, and
the outages listed with the table. ([table](figures/paper_run.md))

One known simplification: when two followed wallets buy opposite sides of a game, the paper run
holds both. Polymarket US nets them into one position
([notes](polymarket/opposite-side-netting.md)). The P&L is the same either way, but the paper run
counts more money at risk, so it hits its position limits sooner. The games held on both sides
lost money in all three portfolios (−$132, −$145 and −$23).

## Limitations

- **Short windows.** The book recording covers about a week of games, so the backtest has 66 to
  119 positions per delay. The intervals are wide for holding to the result.
- **Leaderboard selection.** All wallet studies use wallets chosen on profit; see Method.
- **Recorded liquidity.** Paper and backtest fills take the recorded book without depleting it.
  At $100 a position this is small but not zero.
- **Moneylines only** for the backtest and paper trading; spreads, totals and props are
  recorded for wallets but not traded.
- **Outcomes** in the wallet studies come from settled prices of 0 or 1; unsettled positions
  are left out.

## What next

The results point away from copying and toward strategies that do not need someone else's
edge to persist:

- **One position per game.** Skip a signal when the portfolio already holds another side of the
  same game (required for Polymarket US, which nets the two sides).
- **Market making.** Quote around fair value and use smart-wallet flow as a warning to widen
  quotes, instead of as a signal to follow.
- **Sharp-book anchoring.** Compare Polymarket prices with sharp sportsbook odds and trade
  only when the gap exceeds costs.
- **In-play reactions.** Record live scores and test whether prices overreact to big moments.

## Reproducing

See [`research/README.md`](../research/README.md). Each script reads the local stores
read-only and rewrites its figure and table; `uv run python -m research.<name>`.
