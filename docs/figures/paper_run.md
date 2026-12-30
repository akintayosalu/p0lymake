# Over a 5.5-day paper run, 1 of 3 followings ended with positive realized P&L after US fees (-7.5% to +5.1% of bankroll); with 50 to 109 closed positions each, no mean return per position is yet distinguishable from zero

3 smart-wallet followings traded on paper, each with its own portfolio: signals from the followed wallets' live orders, entries sized by the `fixed@2` strategy and filled at the live order book, held to the result, under the risk gate. The followings share wallets and games (one wallet's order can open a position in several of them), so their results are not independent. Fees: the Polymarket US taker fee (theta 0.0695 x shares x p x (1 - p), rounded to the cent) on every fill, so P&L and returns are after fees. Data gaps: the paper run restarted 2026-12-24 08:02-08:03 UTC (state restored from its store); the recorder was down 2026-12-24 15:12-15:43 UTC, so the backtest has no books then; the paper run reads its own feed; both were stopped 2026-12-25 04:00-06:08 UTC, so orders seen then were not traded.

![Over a 5.5-day paper run, 1 of 3 followings ended with positive realized P&L after US fees (-7.5% to +5.1% of bankroll); with 50 to 109 closed positions each, no mean return per position is yet distinguishable from zero](paper_run.png)

## Paper portfolios

Window 2026-12-23 17:59 to 2026-12-29 04:59 UTC. Equity is the bankroll plus realized P&L (open positions at cost). A closed position's return is its P&L over cost plus entry fees; the interval is a 95% bootstrap clustered by market. `open`: positions held at the cut-off, valued at their fresh best bid less entry fees, or at cost without one. Marks: no fresh book (newer than 15m) for 1 of 18 open positions, valued at cost; newest book event: 15m ago. Is `polymake-paper run` running? no usable book for 17 of 18 open positions, valued at cost: the feed disconnected, resynced or stopped since the last snapshot.

| following | bankroll | equity | realized | realized excl. both-sides games | on bankroll | closed | won / lost | win rate | mean return per position | 95% CI | fees paid | open | open P&L at bid |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| follow1-pnl1-all | $10,000.00 | $10,511.86 | $511.86 | $643.82 | +5.12% | 109 | 62 / 47 | 57% | +7.6% | [-5.7%, +21.0%] | $399.24 | 18 (18 at cost) | -$52.77 |
| follow1-pnl2-top20 | $10,000.00 | $9,248.76 | -$751.24 | -$606.31 | -7.51% | 50 | 24 / 26 | 48% | -16.2% | [-37.8%, +3.1%] | $156.22 | 3 (3 at cost) | -$6.90 |
| follow2-pnl1-all | $10,000.00 | $9,928.35 | -$71.65 | -$48.93 | -0.72% | 99 | 52 / 47 | 53% | -0.3% | [-12.1%, +13.6%] | $332.90 | 6 (6 at cost) | -$16.34 |

## Both sides of one game

Games (event slug) where one following held two outcomes at the same time, e.g. after two followed wallets bought opposite teams. The paper run holds both; Polymarket US nets the two sides of one market into one position (`same market`; soccer's team and draw markets are separate instruments), so the paper run has more money at risk than a US account would. P&L: realized plus open positions at bid.

| following | games | same market | positions | realized | P&L |
|---|---:|---:|---:|---:|---:|
| follow1-pnl1-all | 46 | 41 | 98 | -$131.96 | -$166.09 |
| follow1-pnl2-top20 | 9 | 8 | 20 | -$144.93 | -$144.93 |
| follow2-pnl1-all | 37 | 35 | 82 | -$22.71 | -$29.35 |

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
| follow1-pnl1-all | nfl-buf-den-2026-12-25 | 2 | 0 | -$43.92 |
| follow1-pnl1-all | nba-uta-nyk-2026-12-23 | 2 | 0 | $122.30 |
| follow1-pnl1-all | nba-chi-mia-2026-12-23 | 2 | 0 | $175.13 |
| follow1-pnl1-all | nba-phi-lal-2026-12-25 | 2 | 0 | $50.44 |
| follow1-pnl1-all | nba-den-gsw-2026-12-25 | 2 | 0 | -$45.17 |
| follow1-pnl1-all | nba-sas-nyk-2026-12-25 | 2 | 0 | -$44.71 |
| follow1-pnl1-all | nba-okc-min-2026-12-25 | 2 | 0 | $52.93 |
| follow1-pnl1-all | nba-mia-bos-2026-12-25 | 2 | 0 | -$52.54 |
| follow1-pnl1-all | epl-ful-bri-2026-12-26 | 2 | 0 | $113.77 |
| follow1-pnl1-all | epl-ast-lee-2026-12-26 | 2 | 0 | $11.88 |
| follow1-pnl1-all | epl-new-mac-2026-12-26 | 5 | 0 | -$180.54 |
| follow1-pnl1-all | epl-ips-bre-2026-12-26 | 2 | 0 | $26.85 |
| follow1-pnl1-all | epl-hul-liv-2026-12-26 | 4 | 0 | -$5.88 |
| follow1-pnl1-all | nba-cha-atl-2026-12-26 | 2 | 0 | $77.00 |
| follow1-pnl1-all | nba-nop-bkn-2026-12-26 | 2 | 0 | -$28.72 |
| follow1-pnl1-all | nba-ind-uta-2026-12-26 | 2 | 0 | -$27.04 |
| follow1-pnl1-all | nfl-sf-kc-2026-12-27 | 2 | 0 | $38.72 |
| follow1-pnl1-all | nfl-la-sea-2026-12-26 | 2 | 0 | -$52.66 |
| follow1-pnl1-all | nba-det-chi-2026-12-26 | 2 | 0 | -$44.00 |
| follow1-pnl1-all | epl-mun-not-2026-12-27 | 2 | 0 | $142.58 |
| follow1-pnl1-all | epl-cry-ars-2026-12-27 | 3 | 0 | $118.98 |
| follow1-pnl1-all | nba-atl-sas-2026-12-27 | 2 | 0 | -$45.98 |
| follow1-pnl1-all | nba-bkn-nyk-2026-12-27 | 2 | 0 | -$82.42 |
| follow1-pnl1-all | nba-cha-mia-2026-12-27 | 2 | 0 | $247.87 |
| follow1-pnl1-all | nba-mil-orl-2026-12-27 | 2 | 0 | -$69.26 |
| follow1-pnl1-all | nba-okc-hou-2026-12-27 | 2 | 0 | -$82.18 |
| follow1-pnl1-all | nfl-was-min-2026-12-27 | 2 | 0 | $182.98 |
| follow1-pnl1-all | epl-cov-che-2026-12-27 | 2 | 0 | -$35.41 |
| follow1-pnl1-all | nba-was-cle-2026-12-27 | 2 | 0 | -$73.12 |
| follow1-pnl1-all | nfl-jax-dal-2026-12-28 | 2 | 0 | -$43.25 |
| follow1-pnl1-all | nba-ind-den-2026-12-27 | 2 | 0 | -$75.75 |
| follow1-pnl1-all | nba-phi-lac-2026-12-27 | 2 | 0 | -$64.69 |
| follow1-pnl1-all | nba-mem-lal-2026-12-27 | 2 | 0 | -$20.23 |
| follow1-pnl1-all | nba-por-det-2026-12-27 | 2 | 0 | -$16.64 |
| follow1-pnl1-all | nba-min-den-2026-12-28 | 2 | 2 | -$7.15 |
| follow1-pnl1-all | epl-eve-mac-2026-12-29 | 2 | 2 | -$6.95 |
| follow1-pnl1-all | nba-sas-mem-2026-12-29 | 2 | 2 | -$6.41 |
| follow1-pnl1-all | epl-hul-lee-2026-12-29 | 2 | 2 | -$5.03 |
| follow1-pnl1-all | epl-tot-bri-2026-12-29 | 2 | 2 | -$8.59 |
| follow1-pnl2-top20 | nba-den-lal-2026-12-23 | 2 | 0 | $37.78 |
| follow1-pnl2-top20 | nba-uta-nyk-2026-12-23 | 2 | 0 | $161.62 |
| follow1-pnl2-top20 | nba-ind-phx-2026-12-23 | 2 | 0 | $9.39 |
| follow1-pnl2-top20 | epl-hul-liv-2026-12-26 | 2 | 0 | -$190.76 |
| follow1-pnl2-top20 | nfl-sf-kc-2026-12-27 | 2 | 0 | $27.37 |
| follow1-pnl2-top20 | nba-mem-lal-2026-12-27 | 2 | 0 | -$19.31 |
| follow1-pnl2-top20 | epl-cry-ars-2026-12-27 | 4 | 0 | -$71.54 |
| follow1-pnl2-top20 | nfl-cle-bal-2026-12-27 | 2 | 0 | -$38.39 |
| follow1-pnl2-top20 | nba-phi-lac-2026-12-27 | 2 | 0 | -$61.09 |
| follow2-pnl1-all | nba-den-lal-2026-12-23 | 2 | 0 | $37.78 |
| follow2-pnl1-all | nba-okc-nop-2026-12-23 | 2 | 0 | -$30.58 |
| follow2-pnl1-all | nba-det-atl-2026-12-23 | 2 | 0 | -$28.35 |
| follow2-pnl1-all | nba-hou-phi-2026-12-23 | 2 | 0 | -$45.38 |
| follow2-pnl1-all | nba-ind-phx-2026-12-23 | 2 | 0 | $11.50 |
| follow2-pnl1-all | nba-gsw-lac-2026-12-23 | 2 | 0 | $58.70 |
| follow2-pnl1-all | nba-sas-nyk-2026-12-25 | 2 | 0 | -$45.50 |
| follow2-pnl1-all | nba-den-gsw-2026-12-25 | 2 | 0 | -$41.15 |
| follow2-pnl1-all | nba-phi-lal-2026-12-25 | 2 | 0 | $13.34 |
| follow2-pnl1-all | epl-new-mac-2026-12-26 | 3 | 0 | -$117.88 |
| follow2-pnl1-all | epl-ast-lee-2026-12-26 | 2 | 0 | $11.89 |
| follow2-pnl1-all | epl-ips-bre-2026-12-26 | 3 | 0 | -$72.60 |
| follow2-pnl1-all | nba-mia-bos-2026-12-25 | 2 | 0 | -$56.04 |
| follow2-pnl1-all | nfl-sf-kc-2026-12-27 | 2 | 0 | $30.81 |
| follow2-pnl1-all | nba-okc-min-2026-12-25 | 2 | 0 | $43.13 |
| follow2-pnl1-all | nfl-la-sea-2026-12-26 | 2 | 0 | -$52.69 |
| follow2-pnl1-all | epl-hul-liv-2026-12-26 | 4 | 0 | -$16.27 |
| follow2-pnl1-all | epl-ful-bri-2026-12-26 | 3 | 0 | $133.50 |
| follow2-pnl1-all | nba-ind-den-2026-12-27 | 2 | 0 | -$48.83 |
| follow2-pnl1-all | nba-det-chi-2026-12-26 | 2 | 0 | -$36.83 |
| follow2-pnl1-all | epl-eve-sun-2026-12-26 | 2 | 0 | $3.38 |
| follow2-pnl1-all | epl-tot-bou-2026-12-26 | 3 | 0 | -$77.04 |
| follow2-pnl1-all | nba-por-was-2026-12-26 | 2 | 0 | $137.57 |
| follow2-pnl1-all | nfl-was-min-2026-12-27 | 2 | 0 | $178.27 |
| follow2-pnl1-all | epl-cry-ars-2026-12-27 | 4 | 0 | $30.85 |
| follow2-pnl1-all | nba-cha-mia-2026-12-27 | 2 | 0 | $231.95 |
| follow2-pnl1-all | epl-cov-che-2026-12-27 | 2 | 0 | $84.96 |
| follow2-pnl1-all | epl-mun-not-2026-12-27 | 2 | 0 | $3.16 |
| follow2-pnl1-all | nfl-cle-bal-2026-12-27 | 2 | 0 | -$41.12 |
| follow2-pnl1-all | nba-atl-sas-2026-12-27 | 2 | 0 | -$44.69 |
| follow2-pnl1-all | nba-bkn-nyk-2026-12-27 | 2 | 0 | -$73.83 |
| follow2-pnl1-all | nba-phi-lac-2026-12-27 | 2 | 0 | -$69.76 |
| follow2-pnl1-all | nba-was-cle-2026-12-27 | 2 | 0 | -$69.07 |
| follow2-pnl1-all | nba-por-det-2026-12-27 | 2 | 0 | -$15.79 |
| follow2-pnl1-all | nba-min-gsw-2026-12-27 | 2 | 0 | -$7.64 |
| follow2-pnl1-all | nfl-jax-dal-2026-12-28 | 2 | 0 | -$42.45 |
| follow2-pnl1-all | epl-eve-mac-2026-12-29 | 2 | 2 | -$6.64 |

## Paper vs backtest (170 s delay), held to the result

Window 2026-12-23 17:59 to 2026-12-29 04:59 UTC; paper entries are counted over the same window. Each paper following is replayed with the paper's strategy, bankroll, risk limits and tick; its wallets are re-scored at each UTC midnight from the wallets history, where the paper run used the smart sets the wallets job stored. Entries match on token and wallet; `paired` averages the entries in both whose market has resolved, the same entries on each side. Means are after the paper's fee model, over entries whose market has resolved (paper: closed by settlement), with 95% bootstrap intervals clustered by market. The paper run fills at its live book when it sees the order (measured delay p50 ~141 s), the backtest at the recorded book 170 s after the wallet's fill; the backtest's sizing follows equity before fees. Data gaps: the paper run restarted 2026-12-24 08:02-08:03 UTC (state restored from its store); the recorder was down 2026-12-24 15:12-15:43 UTC, so the backtest has no books then; the paper run reads its own feed; both were stopped 2026-12-25 04:00-06:08 UTC, so orders seen then were not traded.

| following | paper entries | backtest entries | in both | paper mean (n) | paper 95% CI | backtest mean (n) | backtest 95% CI | paired: paper (n) | paired: backtest (n) | paired: paper - backtest | 95% CI |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| follow1-pnl1-all | 127 | 127 | 105 | +7.6% (109) | [-5.7%, +21.0%] | +3.6% (109) | [-8.2%, +15.7%] | +9.2% (89) | +9.3% (89) | -0.07% | [-0.23%, +0.05%] |
| follow1-pnl2-top20 | 53 | 42 | 31 | -16.2% (50) | [-37.8%, +3.1%] | -9.4% (39) | [-36.0%, +18.7%] | -6.9% (28) | -7.0% (28) | +0.10% | [-0.00%, +0.33%] |
| follow2-pnl1-all | 105 | 94 | 83 | -0.3% (99) | [-12.1%, +13.6%] | +1.4% (88) | [-12.5%, +15.9%] | -0.8% (77) | -0.8% (77) | -0.09% | [-0.25%, +0.00%] |
