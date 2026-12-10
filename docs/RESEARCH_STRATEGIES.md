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
