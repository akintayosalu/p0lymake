# Little persistence among leaderboard-selected wallets: rank correlations at most +0.13

969 wallets from the wallets store, settled positions placed from 2026-04-01 to 2026-12-23 (exclusive), dated by first entry. Moneylines are team-to-win markets (draws, spreads, totals and props excluded).

Selection: the wallets come from the top 500 of the Polymarket sports leaderboard by all and by month PnL, so they were chosen on profits made in the same periods compared here, and on still trading recently. Selecting on the outcome can create or hide correlations (Berkson's bias): read these results as about leaderboard wallets, not all bettors.

![Little persistence among leaderboard-selected wallets: rank correlations at most +0.13](persistence.png)

## Rank correlation of earlier vs later return

Wallets with at least 10 settled bets in both periods; returns are PnL per dollar staked. The interval uses Fisher's z. An interval that excludes zero is flagged; a negative one can be mean reversion, but selecting wallets on profit in these periods can produce it too.

| bet types | bet sizes | periods | wallets | Spearman rho | 95% CI | note |
|---|---:|---:|---:|---:|---:|---:|
| Moneylines | all bets | Apr-Jun → Sep-Oct | 117 | -0.08 | [-0.27, +0.10] |  |
| Moneylines | all bets | Sep-Oct → Nov-Dec | 285 | +0.04 | [-0.08, +0.15] |  |
| Moneylines | $10k+ bets | Apr-Jun → Sep-Oct | 42 | -0.25 | [-0.52, +0.06] |  |
| Moneylines | $10k+ bets | Sep-Oct → Nov-Dec | 80 | +0.01 | [-0.22, +0.24] |  |
| All bet types | all bets | Apr-Jun → Sep-Oct | 164 | +0.04 | [-0.12, +0.19] |  |
| All bet types | all bets | Sep-Oct → Nov-Dec | 362 | +0.13 | [+0.03, +0.24] | positive |
| All bet types | $10k+ bets | Apr-Jun → Sep-Oct | 49 | -0.44 | [-0.64, -0.17] | negative: mean reversion, or an artefact of selecting on profit |
| All bet types | $10k+ bets | Sep-Oct → Nov-Dec | 108 | -0.01 | [-0.20, +0.18] |  |

## Profitable in all three periods vs chance

Wallets with at least 10 settled bets in each of Apr-Jun, Sep-Oct, Nov-Dec. Expected: wallets x the product of each period's share of profitable wallets.

| bet types | wallets | share profitable per period | profitable in all | expected |
|---|---:|---:|---:|---:|
| Moneylines | 107 | 64%, 49%, 59% | 19 | 19.5 |
| All bet types | 144 | 65%, 55%, 62% | 36 | 31.9 |

## Settled positions per period by market kind

`other type`: a game market with another suffix (draw, spread, total, prop). `unrecognised slug`: no `<league>-<a>-<b>-<date>` prefix, counted only in the all types rows; a large count would mean an old slug format the moneyline rows miss.

| period | positions | moneyline | other type | unrecognised slug |
|---|---:|---:|---:|---:|
| Apr-Jun | 58,077 | 21,707 | 36,370 | 0 |
| Sep-Oct | 136,798 | 39,275 | 97,523 | 0 |
| Nov-Dec | 487,631 | 87,388 | 400,243 | 0 |

## Moneylines, all bets, Apr-Jun → Sep-Oct: by Apr-Jun return quarter

| group | wallets | Apr-Jun return | Sep-Oct return | Sep-Oct per bet | profitable in Sep-Oct |
|---|---:|---:|---:|---:|---:|
| top quarter | 29 | +17.5% | -8.3% | +7.6% | 15/29 |
| 2nd quarter | 29 | +5.9% | -7.0% | -3.7% | 10/29 |
| 3rd quarter | 30 | -0.2% | -0.6% | -1.4% | 18/30 |
| bottom quarter | 29 | -41.2% | +4.7% | -7.9% | 17/29 |
| all | 117 | +5.2% | -3.8% | -2.3% | 60/117 |

## Moneylines, all bets, Sep-Oct → Nov-Dec: by Sep-Oct return quarter

| group | wallets | Sep-Oct return | Nov-Dec return | Nov-Dec per bet | profitable in Nov-Dec |
|---|---:|---:|---:|---:|---:|
| top quarter | 71 | +12.6% | +1.6% | +12.4% | 47/71 |
| 2nd quarter | 71 | +3.5% | +0.6% | -0.3% | 48/71 |
| 3rd quarter | 72 | -1.9% | +1.0% | +3.7% | 45/72 |
| bottom quarter | 71 | -25.4% | +4.3% | +28.4% | 36/71 |
| all | 285 | -1.7% | +1.5% | +10.0% | 176/285 |

## Moneylines, $10k+ bets, Apr-Jun → Sep-Oct: by Apr-Jun return quarter

| group | wallets | Apr-Jun return | Sep-Oct return | Sep-Oct per bet | profitable in Sep-Oct |
|---|---:|---:|---:|---:|---:|
| top quarter | 10 | +17.2% | -11.7% | -13.7% | 1/10 |
| 2nd quarter | 11 | +7.5% | -14.3% | -5.9% | 5/11 |
| 3rd quarter | 11 | +1.6% | +2.2% | +0.1% | 6/11 |
| bottom quarter | 10 | -33.1% | +3.7% | -4.2% | 5/10 |
| all | 42 | +6.7% | -5.8% | -6.4% | 17/42 |

## Moneylines, $10k+ bets, Sep-Oct → Nov-Dec: by Sep-Oct return quarter

| group | wallets | Sep-Oct return | Nov-Dec return | Nov-Dec per bet | profitable in Nov-Dec |
|---|---:|---:|---:|---:|---:|
| top quarter | 20 | +13.4% | +0.0% | +0.1% | 13/20 |
| 2nd quarter | 20 | +4.5% | +2.3% | +0.8% | 15/20 |
| 3rd quarter | 20 | -1.5% | +1.9% | +1.7% | 14/20 |
| bottom quarter | 20 | -27.1% | +3.4% | +1.8% | 11/20 |
| all | 80 | -1.3% | +1.7% | +1.1% | 53/80 |

## All bet types, all bets, Apr-Jun → Sep-Oct: by Apr-Jun return quarter

| group | wallets | Apr-Jun return | Sep-Oct return | Sep-Oct per bet | profitable in Sep-Oct |
|---|---:|---:|---:|---:|---:|
| top quarter | 41 | +18.0% | -7.7% | +3.3% | 21/41 |
| 2nd quarter | 41 | +6.8% | -6.3% | +7.5% | 25/41 |
| 3rd quarter | 41 | -0.6% | +2.2% | +0.4% | 24/41 |
| bottom quarter | 41 | -36.2% | -1.1% | -13.9% | 19/41 |
| all | 164 | +2.1% | -2.9% | -5.3% | 89/164 |

## All bet types, all bets, Sep-Oct → Nov-Dec: by Sep-Oct return quarter

| group | wallets | Sep-Oct return | Nov-Dec return | Nov-Dec per bet | profitable in Nov-Dec |
|---|---:|---:|---:|---:|---:|
| top quarter | 90 | +13.4% | +1.1% | +12.3% | 62/90 |
| 2nd quarter | 91 | +4.5% | +1.4% | -0.1% | 54/91 |
| 3rd quarter | 91 | -2.3% | +0.4% | +3.3% | 56/91 |
| bottom quarter | 90 | -24.1% | +0.5% | +4.8% | 44/90 |
| all | 362 | -1.1% | +0.8% | +4.0% | 216/362 |

## All bet types, $10k+ bets, Apr-Jun → Sep-Oct: by Apr-Jun return quarter

| group | wallets | Apr-Jun return | Sep-Oct return | Sep-Oct per bet | profitable in Sep-Oct |
|---|---:|---:|---:|---:|---:|
| top quarter | 12 | +17.7% | -13.1% | -15.6% | 3/12 |
| 2nd quarter | 12 | +7.1% | -13.1% | -2.9% | 5/12 |
| 3rd quarter | 13 | +0.9% | +2.4% | -0.5% | 9/13 |
| bottom quarter | 12 | -18.9% | +5.4% | +4.0% | 9/12 |
| all | 49 | +4.0% | -3.5% | -2.9% | 26/49 |

## All bet types, $10k+ bets, Sep-Oct → Nov-Dec: by Sep-Oct return quarter

| group | wallets | Sep-Oct return | Nov-Dec return | Nov-Dec per bet | profitable in Nov-Dec |
|---|---:|---:|---:|---:|---:|
| top quarter | 27 | +14.2% | -0.6% | +2.4% | 18/27 |
| 2nd quarter | 27 | +4.4% | +2.7% | -0.2% | 18/27 |
| 3rd quarter | 27 | -2.9% | +1.2% | +0.7% | 17/27 |
| bottom quarter | 27 | -26.4% | -1.0% | -1.6% | 16/27 |
| all | 108 | -0.5% | +1.0% | +0.3% | 69/108 |
