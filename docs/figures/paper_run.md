# Over a 23-hour paper run, all 3 followings ended with positive realized P&L after US fees (+2.6% to +3.1% of bankroll); with 14 to 24 closed positions each, no mean return per position is yet distinguishable from zero

3 smart-wallet followings traded on paper, each with its own portfolio: signals from the followed wallets' live orders, entries sized by the `fixed@2` strategy and filled at the live order book, held to the result, under the risk gate. The followings share wallets and games (one wallet's order can open a position in several of them), so their results are not independent. Fees: the Polymarket US taker fee (theta 0.0695 x shares x p x (1 - p), rounded to the cent) on every fill, so P&L and returns are after fees. Data gaps: the paper run restarted 2026-12-24 08:02-08:03 UTC (state restored from its store); the recorder was down 2026-12-24 15:12-15:43 UTC, so the backtest has no books then; the paper run reads its own feed.

![Over a 23-hour paper run, all 3 followings ended with positive realized P&L after US fees (+2.6% to +3.1% of bankroll); with 14 to 24 closed positions each, no mean return per position is yet distinguishable from zero](paper_run.png)

## Paper portfolios

Window 2026-12-23 17:59 to 2026-12-24 16:57 UTC. Equity is the bankroll plus realized P&L (open positions at cost). A closed position's return is its P&L over cost plus entry fees; the interval is a 95% bootstrap clustered by market. `open`: positions held at the cut-off, valued at their fresh best bid less entry fees, or at cost without one.

| following | bankroll | equity | realized | realized excl. both-sides games | on bankroll | closed | won / lost | win rate | mean return per position | 95% CI | fees paid | open | open P&L at bid |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| follow1-pnl1-all | $10,000.00 | $10,303.97 | $303.97 | $365.83 | +3.04% | 24 | 14 / 10 | 58% | +14.2% | [-16.6%, +50.2%] | $111.23 | 11 (0 at cost) | -$79.58 |
| follow1-pnl2-top20 | $10,000.00 | $10,262.73 | $262.73 | $53.94 | +2.63% | 14 | 9 / 5 | 64% | +19.1% | [-16.3%, +48.9%] | $37.89 | 0 (0 at cost) | $0.00 |
| follow2-pnl1-all | $10,000.00 | $10,311.08 | $311.08 | $307.43 | +3.11% | 17 | 10 / 7 | 59% | +21.0% | [-12.8%, +65.4%] | $60.37 | 3 (0 at cost) | -$16.65 |

## Both sides of one game

Games (event slug) where one following held two outcomes at the same time, e.g. after two followed wallets bought opposite teams. The paper run holds both; Polymarket US nets the two sides of one market into one position (`same market`; soccer's team and draw markets are separate instruments), so the paper run has more money at risk than a US account would. P&L: realized plus open positions at bid.

| following | games | same market | positions | realized | P&L |
|---|---:|---:|---:|---:|---:|
| follow1-pnl1-all | 13 | 13 | 26 | -$61.86 | -$103.29 |
| follow1-pnl2-top20 | 3 | 3 | 6 | $208.79 | $208.79 |
| follow2-pnl1-all | 6 | 6 | 12 | $3.66 | $3.66 |

## Both-sides games

| following | game | positions | open | P&L |
|---|---:|---:|---:|---:|
| follow1-pnl1-all | nba-sas-bkn-2026-12-23 | 2 | 0 | -$75.60 |
| follow1-pnl1-all | nba-tor-mem-2026-12-23 | 2 | 0 | -$58.81 |
| follow1-pnl1-all | nba-okc-nop-2026-12-23 | 2 | 0 | -$30.58 |
| follow1-pnl1-all | nba-det-atl-2026-12-23 | 2 | 0 | -$28.35 |
| follow1-pnl1-all | nba-cle-was-2026-12-23 | 2 | 0 | -$62.24 |
| follow1-pnl1-all | nba-hou-phi-2026-12-23 | 2 | 0 | -$45.38 |
| follow1-pnl1-all | nba-dal-sac-2026-12-23 | 2 | 0 | -$58.34 |
| follow1-pnl1-all | nba-uta-nyk-2026-12-23 | 2 | 0 | $122.30 |
| follow1-pnl1-all | nba-chi-mia-2026-12-23 | 2 | 0 | $175.13 |
| follow1-pnl1-all | nfl-buf-den-2026-12-25 | 2 | 2 | -$13.00 |
| follow1-pnl1-all | nba-phi-lal-2026-12-25 | 2 | 2 | -$12.43 |
| follow1-pnl1-all | nba-sas-nyk-2026-12-25 | 2 | 2 | -$6.48 |
| follow1-pnl1-all | nba-mia-bos-2026-12-25 | 2 | 2 | -$9.52 |
| follow1-pnl2-top20 | nba-den-lal-2026-12-23 | 2 | 0 | $37.78 |
| follow1-pnl2-top20 | nba-uta-nyk-2026-12-23 | 2 | 0 | $161.62 |
| follow1-pnl2-top20 | nba-ind-phx-2026-12-23 | 2 | 0 | $9.39 |
| follow2-pnl1-all | nba-den-lal-2026-12-23 | 2 | 0 | $37.78 |
| follow2-pnl1-all | nba-okc-nop-2026-12-23 | 2 | 0 | -$30.58 |
| follow2-pnl1-all | nba-det-atl-2026-12-23 | 2 | 0 | -$28.35 |
| follow2-pnl1-all | nba-hou-phi-2026-12-23 | 2 | 0 | -$45.38 |
| follow2-pnl1-all | nba-ind-phx-2026-12-23 | 2 | 0 | $11.50 |
| follow2-pnl1-all | nba-gsw-lac-2026-12-23 | 2 | 0 | $58.70 |

## Paper vs backtest (170 s delay), held to the result

Window 2026-12-23 17:59 to 2026-12-24 15:24 UTC (the backtest ends at the wallets store's last fetch); paper entries are counted over the same window. Each paper following is replayed with the paper's strategy, bankroll, risk limits and tick; its wallets are re-scored at each UTC midnight from the wallets history, where the paper run used the smart sets the wallets job stored. Entries match on token and wallet; `paired` averages the entries in both whose market has resolved, the same entries on each side. Means are after the paper's fee model, over entries whose market has resolved (paper: closed by settlement), with 95% bootstrap intervals clustered by market. The paper run fills at its live book when it sees the order (measured delay p50 ~141 s), the backtest at the recorded book 170 s after the wallet's fill; the backtest's sizing follows equity before fees. Data gaps: the paper run restarted 2026-12-24 08:02-08:03 UTC (state restored from its store); the recorder was down 2026-12-24 15:12-15:43 UTC, so the backtest has no books then; the paper run reads its own feed.

| following | paper entries | backtest entries | in both | paper mean (n) | paper 95% CI | backtest mean (n) | backtest 95% CI | paired: paper (n) | paired: backtest (n) | paired: paper - backtest | 95% CI |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| follow1-pnl1-all | 34 | 33 | 27 | +14.2% (24) | [-16.6%, +50.2%] | +4.9% (23) | [-18.0%, +30.1%] | +1.2% (18) | +1.2% (18) | +0.00% | [+0.00%, +0.00%] |
| follow1-pnl2-top20 | 14 | 9 | 9 | +19.1% (14) | [-16.3%, +48.9%] | +29.8% (9) | [-30.1%, +75.7%] | +29.8% (9) | +29.8% (9) | +0.00% | [+0.00%, +0.00%] |
| follow2-pnl1-all | 19 | 17 | 13 | +21.0% (17) | [-12.8%, +65.4%] | +19.8% (15) | [-19.4%, +67.1%] | +23.4% (11) | +27.0% (11) | -3.59% | [-9.87%, +0.00%] |
