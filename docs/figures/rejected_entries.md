# Entries we could not fill were not hidden winners

Each entry the backtest tried, scored at the smart wallet's own price so filled and unfilled entries are compared on equal terms. If the unfilled ones had won more, the backtest (which can only score filled entries) would understate the signals.

![Entries we could not fill were not hidden winners](rejected_entries.png)

## follow1-pnl1-all, 170 s delay: every entry intent, by fill status

Window 2026-12-16 02:11 to 2026-12-22 02:30 UTC; 118 entry fills in this replay, 118 in the backtest ledger. Returns are gross, per entry, held to the result; the interval is a 95% bootstrap clustered by market. `won` counts only full payouts; its standard error is clustered by market.

| status | entries | resolved | wallet's avg price | won | ± 2 SE | return at wallet's price | 95% CI | return at our fill | our price - wallet's |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Filled | 118 | 118 | 0.553 | 54.2% | 5.8% | -3.9% | [-16.3%, +10.2%] | -5.1% | +0.6¢ |
| No recorded book | 266 | 244 | 0.492 | 43.9% | 8.6% | -14.2% | [-30.8%, +4.6%] | - | - |
| No liquidity at limit | 1 | 1 | 0.170 | 0.0% | - | -100.0% | [-100.0%, -100.0%] | - | - |
