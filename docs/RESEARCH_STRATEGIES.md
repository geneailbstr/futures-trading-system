# Five published intraday strategies, tested on MNQ/MES

The bot's own strategy (EMA cross + filters) showed no edge over a year of real
data: random direction did as well in 11 of 20 runs. Before inventing anything
new, `research_backtest.py` tests the five best-documented intraday strategies
from the published literature on the same data, coded as published.

## How they were chosen

From the intraday index research we could find, a strategy made the list if it:

- has published results that include trading costs, ideally with independent
  replications;
- trades US equity index exposure (SPY, QQQ, ES/NQ) intraday;
- can run on 5-minute OHLCV bars, using only data available at the time;
- is flat by the close (MFFU requires positions closed by 16:10 ET).

## The five

| # | Strategy | Source | Evidence and replications |
|---|---|---|---|
| 1 | **Noise-area intraday momentum** | Zarattini, Aziz & Barbon (2024), *Beat the Market*, SSRN 4824172 | Paper: SPY 2007–2024, 19.6%/yr, Sharpe 1.33, net of costs. An independent replication on 1-min futures with 1 micro contract after costs: NQ positive (t 2.74), ES slightly negative. An out-of-sample check (May 2024–Mar 2026) reports weaker results than in-sample. |
| 2 | **Rest-of-day momentum** | Baltussen, Da, Lammers & Martens (2021), *Journal of Financial Economics* | 60+ futures, 1974–2020: the return from the previous close to 15:30 predicts the last 30 minutes. Sharpe 0.87–1.73 at the asset-class level. |
| 3 | **First-half-hour momentum** | Gao, Han, Li & Zhou (2018), *Journal of Financial Economics* | SPY 1993–2013: the return from the previous close to 10:00 predicts the last half hour. An independent replication finds it on 2000–2012 and flat on 2013–2019. |
| 4 | **5-minute opening range breakout** | Zarattini & Aziz (2023), *Can Day Trading Really Be Profitable?*, SSRN 4416622 | Paper: QQQ 2016–2023, 33% CAGR, zero slippage assumed. A replication on NQ found the small edge (~0.1R over random) equal to costs. |
| 5 | **VWAP trend** | Zarattini & Aziz (2023), *VWAP: The Holy Grail for Day Trading Systems*, SSRN 4631351 | Paper: QQQ 2018–2023, Sharpe 2.1, no slippage assumed. Replications say 1 tick of slippage removes most of the edge. |

Considered and left out: the opening gap fade (about 60% of index-future gaps
fill the same day, but published tests find no edge beyond chance after
costs); Larry Williams / Toby Crabel volatility breakouts (classic, but little
recent cost-aware evidence); daily-bar strategies like RSI(2) (they hold
overnight).

## Exact rules as coded

All five trade **1 MNQ and 1 MES independently**, 09:30–16:00 ET bars only, and
are flat at 16:00.

1. **Noise area.**
   - σ(HH:MM) is the mean of |close at HH:MM ÷ open − 1| over the previous 14 sessions.
   - Bands: upper = max(open, previous close) × (1 + σ); lower = min(open, previous close) × (1 − σ).
   - At each HH:00 and HH:30 from 10:00 to 15:30, on the close of the bar ending then: above upper → long, below lower → short.
   - A long exits below max(upper, VWAP); a short exits above min(lower, VWAP).
   - Fills at the next bar's open.
2. **Rest-of-day.** Sign of the return from the previous 16:00 close to the 15:30 close. Enter at 15:30, exit at 16:00.
3. **First half hour.** Sign of the return from the previous 16:00 close to the 10:00 close. Enter at 15:30, exit at 16:00.
4. **ORB.**
   - First 5-min candle up → long at the 09:35 open; down → short; doji → no trade.
   - Stop at the candle's low (long) or high (short); target 10× the entry-to-stop distance.
   - Otherwise exit at 16:00.
5. **VWAP trend.**
   - Long when a 5-min bar closes above the session VWAP, short when below; switch at the next bar's open.
   - The paper uses 1-min bars. On 5-min bars it flips less often, which helps it on costs.

Not copied from the papers: volatility-targeted sizing and leverage (we trade
a fixed 1 contract, as a $25K prop account would), and VIX or other filters.

## Costs and fills

- **Same cost model as the live simulator:** 1 tick of slippage on entries and market exits, 2 ticks on stops, none on profit targets, $0.74 commission per side.
- **Stop and target in one bar:** counted as a stop.

## How to read the output

- **Per symbol and combined:** net P&L, per-trade and per-day averages, a t-statistic on daily P&L (about 2 or more is the usual bar), profit factor and max drawdown.
- **Split:** the first ~8 months vs the last ~4, so one lucky stretch can't carry the year.
- **Builder 25K pass rate** for an evaluation started on each day.
- **Random direction:** 20 runs with the same timing and a random side. If random does as well in many runs, the direction signal isn't adding anything.

One year is a short sample for strategies that trade once a day. Treat a
positive result as a reason to keep testing (more history, forward paper
trading), not as proof.

## Run it

```bash
python backtest.py --fetch-databento --days 365     # once; quotes the price first
python research_backtest.py                        # all five + random benchmark
python research_backtest.py --only orb5 --random 50
```

## Round 2: pre-registered lab (`strategy_lab.py`)

Round 1 on one year: only noise-area momentum made money (+$4,712 on MNQ,
t 1.06; MES lost), matching an independent replication (NQ positive, ES not).
ORB's direction beat random but its edge was about the size of costs. The
rest lost.

Round 2 searches for something that holds up, with the protections that make
a search trustworthy:

- **Fixed in advance:** eight candidates (seven from the literature plus our DTT Hybrid), every parameter, the stage dates and the
  pass/fail rules, all in `strategy_lab.py`.
- **Instrument:** MNQ is the decision instrument. MES is shown for context.
- **Design:** June 2019 to 2023. Needs daily t ≥ 2.5, and random direction may match
  it in at most 2 of 20 runs.
- **Validation:** 2024–2025. Still profitable with t ≥ 1, and Builder 25K evaluations
  started each day (1 MNQ) pass at least as often as they fail.
- **Holdout:** the last 12 months, opened only for candidates that pass both.
  Noise-area and ORB were already seen on this year in round 1, so for them it
  isn't fully fresh.

| Candidate | Rationale |
|---|---|
| `na` | Noise-area momentum as published |
| `na_delay` | Enter one bar later if the signal bar already ran your way (Zarattini & Pagani 2026: 5-min streaks mean-revert; useful as an execution overlay) |
| `na_hivol` | Only when the 14-day mean daily range is at or above its 252-day median (intraday momentum is stronger in volatile regimes) |
| `orb` | 5-min ORB as published |
| `orb_inplay` | Only when the first bar's volume is at least its 14-day average (Zarattini, Barbon & Aziz 2024: Stocks in Play, relative volume ≥ 100%) |
| `orb_wide` | Only when the overnight range is at least its 14-day average (a pre-registered NQ study found ORB pays on wide-range days) |
| `gao_combo` | Last half hour only when the first and 12th half-hour returns agree (Gao et al. 2018) |
| `dtt_hybrid` | **Our own**, see below |

### DTT Hybrid (our own strategy)

Designed on 10 Dec 2026, before running round 2, from what the evidence and
round 1 showed. Every setting is fixed in `strategy_lab.py`.

| Rule | Where it comes from |
|---|---|
| MNQ only | Noise-area worked on NQ and not ES, in round 1 and in an independent 2010–2026 replication |
| Trade only when the overnight range ≥ its 14-session average | ORB pays on wide-range days (pre-registered NQ study); overnight range is known before the open |
| Enter on a noise-area breakout at 10:00–15:30 half-hour checks | The only strategy in profit in round 1 |
| …only if the breakout matches the first 5-min candle's direction | ORB's direction beat random in round 1, though its edge was too small to trade alone |
| If the signal bar already ran our way, enter one bar later | 5-min streaks tend to revert (Zarattini & Pagani 2026) |
| Exit on the noise-area trailing rule at half-hour checks, or a **$150 hard stop** checked every bar | Builder 25K fails at −$1,000; noise-area alone drew down over $2,000 |
| One trade per day, flat at 16:00 | Limits churn and daily loss |

The design (to 2023) and validation (2024–2025) years are unseen. Round 1 saw
the holdout year, so for this candidate the holdout is supporting evidence,
not proof. Adding an eighth candidate keeps the design threshold at t ≥ 2.5.

A known risk: a careful pre-registered ORB study on Nasdaq futures passed its
development period, then failed all three of its registered out-of-sample
conditions. Expect most or all candidates here to be rejected. That would
be a real answer, not a failure of the method.

```bash
python backtest.py --fetch-databento --days 2600   # ~7 years; quotes the price first
python strategy_lab.py
```

## Round 3: popular manual candle setups (`strategy_lab.py --round 3`)

Round 2's winner (noise-area momentum, MNQ) wins only about 41% of its trades.
Round 3 asks whether the setups traders say win "trade after trade" hold up
under the same test. These are the five most-cited setups with rules clear
enough to code, every setting fixed before the run:

| Key | Setup | Rules as coded |
|---|---|---|
| `holy_grail` | Linda Raschke, *Street Smarts* (1995) | Armed: ADX(14) > 30 and rising 2 bars, side from ±DI. First bar touching the 20 EMA (ADX still > 30) → stop order 1 tick beyond it (2 bars), protective stop beyond its other end, target the 20-bar high (low). |
| `silver_bullet` | ICT | Range = 09:00–10:00 high/low. 10:00–11:00: the first sweep sets a reversal bias. First fair value gap ≥ 0.5 pt in that direction → limit at its near edge, filled before 11:00. Stop 1 tick beyond the sweep (skip if > 60 pts); target the other side of the range. |
| `brooks_h2` | Al Brooks | A new extreme closing beyond a sloping 20 EMA arms the count. The second pullback attempt (bar trading beyond the prior bar) → stop entry 1 tick beyond the signal bar, stop 1 tick beyond its other end, **1:1 target** (the high-win-rate scalp). |
| `ib_breakout` | Market Profile | IB = 09:30–10:30. First close outside it between 10:30 and 15:00 → enter at the next open; stop at the opposite IB level; target 1.5× the IB range beyond the break. |
| `rsi2` | Connors & Alvarez (2008) | Close > 200-bar SMA and RSI(2) < 5 → long (mirror for shorts); exit when the close crosses the 5-bar SMA or back over the 200. No stop, as Connors used none. |

All five run on 5-minute bars. The ICT and Brooks methods are usually traded on
1-minute charts, so this is an adaptation. Stop entries pay 1 tick of slippage,
limit entries none. On the entry bar only the stop can trigger (pessimistic). An
independent mechanical test of the Silver Bullet on NQ/ES lost money in all 10
of its variants after costs.

```bash
python strategy_lab.py --round 3
```

## Round 4: longer opening ranges (`strategy_lab.py --round 4`)

The opening-range ladder so far: the 5-minute ORB (rounds 1 and 2, edge about
the size of costs) and the 60-minute Initial Balance breakout (round 3). Round 4
tests the two windows in between, the most common ones in the ORB literature
(Toby Crabel, *Day Trading with Short Term Price Patterns and Opening Range
Breakout*, 1990). Every setting was fixed on 27 Dec 2026, before the run:

| Key | Rules as coded |
|---|---|
| `orb15` | Range = 09:30–09:45 high/low. First 5-min close outside it before 12:00 → enter at the next open. Stop at the opposite side of the range, target 2× the entry-to-stop distance, flat at 16:00. One trade a day. |
| `orb30` | The same with a 09:30–10:00 range. |
| `orb15_rvol` | `orb15`, but only if the breakout bar's volume is at least 1.4× the median volume of that same bar over the previous 14 sessions. If the first break fails the filter, no trade that day. |
| `orb15_mid` | `orb15` with the stop at the range midpoint (half the risk per trade; Builder 25K fails at −$1,000). |

Why noon and 1.4×: opening momentum is weakest late in the morning, and the
same pattern showed up in a separate Kalshi BTC breakout test (breaks late in
the hour paid least, breaks on 1.4×+ volume were the rule). Those two numbers
come from that test, not from this data.

Same stages and criteria as rounds 2 and 3. Round 1 saw the holdout year for
the 5-minute ORB, so for these related candidates the holdout is supporting
evidence, not proof. Expect rejections: the 5-minute version's edge was about
the size of costs, and a pre-registered NQ ORB study failed out of sample.

```bash
python strategy_lab.py --round 4
```
