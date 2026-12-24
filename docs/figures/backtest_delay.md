# Selling before kickoff loses about 8.5% after US fees at every delay; holding to the result is negative but not significant

Smart wallets' pre-kickoff moneyline buys replayed through the paper flow over recorded order books, entering $100 per signal at each delay. Candidates come from today's leaderboard, so these results are optimistic.

![Selling before kickoff loses about 8.5% after US fees at every delay; holding to the result is negative but not significant](backtest_delay.png)

## follow1-pnl1-all: mean return per position

Fee models: gross (none), intl (theta 0.05), us (theta 0.0695), us_rebate (theta 0.02085), each `theta * size * p * (1 - p)` per fill. Delay 0 is an oracle. `left out`: entry fills the exit cannot price (the kickoff exit needs a recorded bid book 2 minutes before kickoff; holding needs a known result), so the two exits average different sets of positions.

| delay | exit | positions | markets | gross | intl | us | us_rebate | 95% CI (us) | left out |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 0 s | Sell 2 min before kickoff | 69 | 42 | -2.4% | -6.8% | -8.5% | -4.3% | [-9.7%, -7.4%] | exit no_book 50 |
| 60 s | Sell 2 min before kickoff | 68 | 42 | -2.4% | -6.8% | -8.5% | -4.3% | [-9.7%, -7.4%] | exit no_book 50 |
| 170 s | Sell 2 min before kickoff | 68 | 42 | -2.5% | -6.9% | -8.6% | -4.4% | [-9.8%, -7.6%] | exit no_book 50 |
| 300 s | Sell 2 min before kickoff | 66 | 42 | -2.2% | -6.6% | -8.3% | -4.1% | [-9.5%, -7.1%] | exit no_book 50 |
| 0 s | Hold to the result | 119 | 82 | -4.0% | -6.0% | -6.8% | -4.8% | [-18.0%, +6.2%] | - |
| 60 s | Hold to the result | 118 | 82 | -5.1% | -7.1% | -7.8% | -5.9% | [-19.3%, +5.3%] | - |
| 170 s | Hold to the result | 118 | 82 | -5.1% | -7.1% | -7.8% | -5.9% | [-19.3%, +5.3%] | - |
| 300 s | Hold to the result | 116 | 82 | -3.4% | -5.4% | -6.2% | -4.3% | [-17.7%, +6.7%] | - |
