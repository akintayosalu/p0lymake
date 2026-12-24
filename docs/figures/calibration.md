# Pre-kickoff prices are well calibrated, and no take-profit rule beats the costs

1,890 resolved moneyline markets with kickoff from 2026-10-23 to 2026-12-21 (bun, epl, fl1, lal, nba, nfl, sea, ucl); 2,407 usable sides from 988 games. Skipped markets: no price history around kickoff 21. Entry half spread 0.5¢, in-play exit half spread 1¢. Standard errors are cluster-robust by game (mirror sides of one game are not independent).

![Pre-kickoff prices are well calibrated, and no take-profit rule beats the costs](calibration.png)

## Calibration: does a side win as often as its pre-kickoff price says?

All sides: NBA and NFL teams, soccer teams and draws. A two-way game gives both p and 1 - p, so sides are not independent; standard errors are clustered by game.

| price band | sides | avg price | won | edge | ± 2 SE |
|---|---:|---:|---:|---:|---:|
| 5-20¢ | 357 | 0.144 | 12.6% | -1.8 pts | 3.4 pts |
| 20-30¢ | 623 | 0.253 | 26.5% | +1.2 pts | 3.2 pts |
| 30-40¢ | 327 | 0.350 | 33.6% | -1.3 pts | 4.6 pts |
| 40-50¢ | 301 | 0.450 | 46.0% | +1.0 pts | 5.7 pts |
| 50-60¢ | 254 | 0.549 | 53.0% | -1.9 pts | 6.3 pts |
| 60-70¢ | 246 | 0.646 | 66.7% | +2.1 pts | 6.0 pts |
| 70-80¢ | 187 | 0.746 | 72.2% | -2.4 pts | 6.6 pts |
| 80-95¢ | 101 | 0.853 | 90.1% | +4.8 pts | 6.0 pts |

## Underdogs 20-50¢, all sports (923 sides)

| rule | target hit | gross | net (intl) | ± 2 SE | net (us) | ± 2 SE |
|---|---:|---:|---:|---:|---:|---:|
| hold to the result | 0% | +0.9% | -2.3% | 8.1% | -3.5% | 8.0% |
| sell at +5¢ | 69% | -1.4% | -6.7% | 4.0% | -8.7% | 3.9% |
| sell at +10¢ | 64% | -1.9% | -7.1% | 4.4% | -9.0% | 4.3% |
| sell at +15¢ | 59% | -2.2% | -7.2% | 4.8% | -9.1% | 4.7% |
| sell at +20¢ | 56% | -0.5% | -5.4% | 5.3% | -7.2% | 5.2% |
| sell at +30¢ | 49% | +0.6% | -3.9% | 5.8% | -5.6% | 5.7% |
| sell at +25% | 65% | -1.7% | -6.9% | 4.2% | -8.8% | 4.2% |
| sell at +50% | 58% | -1.3% | -6.2% | 4.8% | -8.1% | 4.7% |
| sell at +100% | 45% | -1.5% | -5.7% | 6.0% | -7.3% | 5.9% |

## Underdogs 20-50¢, nba (351 sides)

| rule | target hit | gross | net (intl) | ± 2 SE | net (us) | ± 2 SE |
|---|---:|---:|---:|---:|---:|---:|
| hold to the result | 0% | +6.0% | +2.7% | 14.6% | +1.5% | 14.4% |
| sell at +5¢ | 81% | +3.3% | -2.5% | 5.5% | -4.7% | 5.4% |
| sell at +10¢ | 74% | +4.0% | -1.7% | 6.6% | -3.8% | 6.5% |
| sell at +15¢ | 66% | +2.9% | -2.5% | 7.8% | -4.4% | 7.6% |
| sell at +20¢ | 60% | +4.4% | -0.8% | 8.9% | -2.7% | 8.8% |
| sell at +30¢ | 52% | +5.5% | +0.8% | 10.6% | -0.9% | 10.4% |
| sell at +25% | 75% | +3.1% | -2.5% | 6.4% | -4.6% | 6.2% |
| sell at +50% | 64% | +4.3% | -1.0% | 8.1% | -3.0% | 7.9% |
| sell at +100% | 49% | +6.1% | +1.6% | 11.1% | -0.0% | 10.9% |

## Underdogs 20-50¢, nfl (109 sides)

| rule | target hit | gross | net (intl) | ± 2 SE | net (us) | ± 2 SE |
|---|---:|---:|---:|---:|---:|---:|
| hold to the result | 0% | -5.7% | -8.6% | 25.8% | -9.7% | 25.4% |
| sell at +5¢ | 78% | +0.5% | -5.3% | 10.5% | -7.4% | 10.2% |
| sell at +10¢ | 71% | -0.6% | -6.1% | 12.1% | -8.1% | 11.9% |
| sell at +15¢ | 62% | -2.3% | -7.4% | 13.9% | -9.3% | 13.6% |
| sell at +20¢ | 57% | +0.1% | -4.8% | 16.6% | -6.6% | 16.3% |
| sell at +30¢ | 50% | +4.1% | -0.4% | 19.5% | -2.0% | 19.2% |
| sell at +25% | 72% | +0.3% | -5.2% | 11.8% | -7.2% | 11.5% |
| sell at +50% | 61% | +1.4% | -3.7% | 14.8% | -5.6% | 14.5% |
| sell at +100% | 43% | -5.6% | -9.5% | 20.3% | -11.0% | 19.9% |

## Underdogs 20-50¢, soccer (463 sides)

| rule | target hit | gross | net (intl) | ± 2 SE | net (us) | ± 2 SE |
|---|---:|---:|---:|---:|---:|---:|
| hold to the result | 0% | -1.5% | -4.6% | 10.1% | -5.8% | 9.9% |
| sell at +5¢ | 58% | -5.3% | -10.2% | 6.3% | -12.0% | 6.2% |
| sell at +10¢ | 54% | -6.7% | -11.4% | 6.5% | -13.2% | 6.3% |
| sell at +15¢ | 54% | -6.1% | -10.8% | 6.7% | -12.6% | 6.6% |
| sell at +20¢ | 53% | -4.4% | -9.0% | 7.0% | -10.8% | 6.8% |
| sell at +30¢ | 45% | -4.0% | -8.3% | 7.0% | -9.9% | 6.9% |
| sell at +25% | 56% | -5.8% | -10.6% | 6.4% | -12.4% | 6.2% |
| sell at +50% | 53% | -6.2% | -10.8% | 6.6% | -12.5% | 6.4% |
| sell at +100% | 43% | -6.3% | -10.4% | 6.9% | -11.9% | 6.8% |
