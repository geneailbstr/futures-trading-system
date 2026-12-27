# Algorithmic Futures Trading System

[![tests](https://github.com/geneailbstr/futures-trading-system/actions/workflows/tests.yml/badge.svg)](https://github.com/geneailbstr/futures-trading-system/actions/workflows/tests.yml)

A Python trading bot for MNQ and MES micro futures. It receives real-time CME bars
pushed by TradingView alerts to a small webhook receiver (tastytrade's OAuth/DXLink
feed is kept as an alternative), evaluates an
EMA/RSI/VWAP/ATR strategy across two timeframes on every polling cycle,
sizes and gates each candidate trade through a risk manager built around
MyFundedFutures (MFFU) Flex evaluation rules, and — once explicitly
unlocked — routes the order to Tradovate through a PickMyTrade webhook.
Everything runs from the command line as a scheduled loop; there's no
framework, no database, and no UI. State persists to local JSON files
between runs.

Built solo, from scratch. Runs on live market data.

> **Disclaimer.** This is an engineering portfolio project, not financial advice and not a
> product. Trading leveraged futures carries substantial risk of loss. Nothing here is a
> recommendation to trade, and no performance claims are made.

---

## Why this exists

I wanted a project that forced me to solve the problems real systems have rather than the
problems tutorials have: authenticating against a vendor whose SDK doesn't work, parsing a
streaming protocol with an undocumented handshake, surviving a mid-session crash without
losing state, and deciding what the system should refuse to do.

The trading strategy is almost the least interesting part. The engineering around it —
staged rollout, failure recovery, guardrails — is the point.

---

## Architecture

```mermaid
flowchart LR
    A[tastytrade OAuth] --> B[DXLink WebSocket]
    B --> C[tt_marketdata.py<br/>closed bars only · daily contract lookup]
    C --> D[marketdata.py<br/>LIVE_FEED switch · proxy fallback chain]
    T[TradingView alert<br/>every 5-min bar close] -. backup .-> R[tv_feed.py<br/>webhook receiver · IP + secret]
    R -.-> D

    D --> E{ecocal.py<br/>news blackout?}
    E -- FULL_STOP --> X[skip this cycle]
    E -- clear, or reduced size --> F[strategy.py<br/>trend regime + EMA cross + RSI + VWAP + ATR + volume]

    F -- no trigger --> X
    F -- signal --> G{sentiment.py<br/>Claude headline check}
    G -- blocks --> X
    G -- allows --> H[risk.py<br/>circuit breakers + position sizing]

    H -- limit hit --> X
    H -- sized --> I{SIMULATION_MODE}
    I -- true --> J[simulator.py<br/>paper position · exits on stop / target / 15:45]
    I -- false --> K{PMT_TEMPLATE_VERIFIED}
    K -- false --> X2[send blocked]
    K -- true --> S{safety.py gate<br/>kill switch · fresh real-time bars<br/>stop-risk budget · one live host}
    S -- refuses --> X3[entry blocked + logged]
    S -- allows --> L[pmt.py<br/>webhook payload]
    L --> M[PickMyTrade]
    M --> N[Tradovate<br/>broker account]

    J --> O[(sim_state.json)]
    H --> P[(state.json)]
    H --> Q[logger.py / notify.py]
```

`ecocal.py`'s blackout check and `sentiment.py`'s headline check are both gates *around*
`strategy.py`, not inputs into its indicator math — a full-stop news window skips the scan
entirely before `strategy.py` ever runs, and sentiment only evaluates a signal `strategy.py`
already produced, after the fact. `risk.py` enforces circuit breakers before `bot.py` even
scans for signals, and again immediately before sizing a specific trade.

The broker connection itself is PickMyTrade's webhook integration, external to this
codebase — `pmt.py` only has to speak PickMyTrade's payload schema, not Tradovate's API
directly.

### Modules

| File | Responsibility |
|---|---|
| `bot.py` | Main event loop; schedules pre-market setup, the 60s trading loop, EOD close, and the 16:05 report; wires every component together |
| `config.py` | Central configuration — mode flags, risk parameters, indicator settings, all `.env`-backed credentials |
| `marketdata.py` | Feed abstraction: serves the real-time feed chosen by `LIVE_FEED` (TradingView bars or tastytrade), falls back through yfinance → Finnhub → Alpha Vantage → Databento proxy data, which is observe-only |
| `tv_feed.py` | TradingView webhook receiver (standard library HTTP server, runs as its own service): IP allowlist + shared secret, bar validation, append-only daily JSONL store, 15-min/1-hour bars built from complete 5-min buckets |
| `tt_marketdata.py` | tastytrade OAuth (direct `httpx`, not the SDK) + DXLink live feed: handshake, subscription, candle parsing |
| `strategy.py` | Signal generation — EMA(9/21) crossover confirmed by RSI, session VWAP position, and a rolling-median volume filter, across 5-min and 15-min timeframes; trend-regime gate; reward:risk checked against the real target and any prior-day level in the way |
| `backtest.py` | Replays the live rules on real 5-min history (tastytrade for recent weeks, Databento for a year or more): time gates, guardrails, the safety gate's stop-risk budget, the shared pessimistic exit rules. Reports drawdown, Builder 25K pass rate across start dates, and a random-direction benchmark; `--compare` runs preset variants |
| `research_backtest.py` | Five published intraday strategies (noise-area momentum, rest-of-day and first-half-hour momentum, 5-min ORB, VWAP trend) coded as published and tested on the same data with costs, an 8/4-month split and a random-direction benchmark. See [docs/RESEARCH_STRATEGIES.md](docs/RESEARCH_STRATEGIES.md) |
| `strategy_lab.py` | Pre-registered search for an edge on MNQ: seven candidates with published rationale plus our own DTT Hybrid, a round 3 of five popular manual candle setups (`--round 3`) and a round 4 of 15- and 30-minute opening range breakouts (`--round 4`), with parameters fixed in advance, design (to 2023) / validation (2024–25) / sealed holdout (last 12 months, opened only for survivors), random-direction benchmark and a Builder 25K fit test |
| `risk.py` | Position sizing (adaptive to win/loss streaks), daily circuit breakers, and the MFFU consistency look-back check |
| `simulator.py` | Paper-trading engine used while `SIMULATION_MODE = True`. Signals open a position that later closed bars exit on stop, target or the 15:45 ET close (ambiguous bars count as stops). Models slippage, commissions and the MFFU rule set (eval, funded, payout) |
| `pmt.py` | Builds and sends the PickMyTrade webhook payload; the actual order-routing path when `SIMULATION_MODE = False` |
| `safety.py` | Last gate before any live entry: kill switch, stale/proxy-data guard, fill-blind stop-risk ledger, single-instance lock. Standard library only |
| `pmt_bracket_test.py` | Guided Tradovate **demo** test that settles how PickMyTrade interprets `dollar_sl` and what a `close` alert does |
| `ecocal.py` | Economic-calendar blackout windows (ForexFactory feed) — full-stop on Tier 1 events, reduced size on Tier 2 |
| `sentiment.py` | Optional Claude-based headline sentiment check, gated by `USE_SENTIMENT` (off by default) |
| `logger.py` | CSV trade log + console status printing |
| `notify.py` | Gmail email alerts — daily reports, volatility skips, payout alerts |
| `reset_for_live.py` | One-time Monday-morning helper: archives simulation state so the live eval account starts clean |

---

## Execution gating

Two independent flags stand between a signal and a real order. Both live in `config.py`.

| Flag | Default | Effect |
|---|---|---|
| `SIMULATION_MODE` | `True` | Routes fills to `simulator.py`. No broker contact. |
| `USE_REAL_DATA` | `True` | Pulls the real-time feed even while simulating. |
| `LIVE_FEED` | `"tastytrade"` | Which real-time feed: tastytrade DXLink or `"tradingview"` webhook bars (backup). |
| `PMT_TEMPLATE_VERIFIED` | `False` | Last lock on `pmt.py` sends, independent of `SIMULATION_MODE`. Stays `False` until `pmt_bracket_test.py` passes on a demo account. |
| `LIVE_MAX_CONTRACTS` | `1` | Go-live cap on position size; raise deliberately once live sessions are proven. |
| `TRADE_COOLDOWN_MINUTES` | `30` | Minimum minutes between trades on the same symbol. |

The combination that matters is `SIMULATION_MODE = True` with `USE_REAL_DATA = True` —
**observe mode**. Real market data, real signal generation, real risk evaluation, simulated
fills. It's how the system was validated against live conditions with no capital exposed.

Turning off `SIMULATION_MODE` alone is not enough to place an order; the webhook gate has to
be satisfied separately, and `pmt.py` additionally refuses to send if `PICKMYTRADE_WEBHOOK`,
`PICKMYTRADE_TOKEN` or `TRADOVATE_ACCOUNT_ID` aren't set.

### Live safety gate (`safety.py`)

Every **new live entry** passes one more check, `GATE.check_entry()`, right before `pmt.py`.
Exits, the 15:45 force-close and the kill-switch flatten are never gated.

| Refuses the entry when… | Why |
|---|---|
| A `HALT` file exists (`python3 safety.py halt`) | Kill switch you can trigger over SSH from a phone. `halt --flatten` also closes everything within 15 s. |
| The newest closed 5-min bar is older than 5 min + 90 s | A delayed or stalled feed makes signals fire late. Expired real-time entitlements fail silently, so this is checked on every entry. |
| The bars came from yfinance / Finnhub / Alpha Vantage | Proxy ETFs have different hours, levels and gaps. Fallback keeps the bot running in **observe-only** mode instead of trading on them. |
| Today's total stop risk would exceed the daily loss limit ($500) | Eval accounts have no broker API, so the bot can't see fills. The ledger assumes every stop sent today gets hit. |
| Price / stop / target is missing, or size passes 20 micros | No entry without a stop. Empty price is a known PickMyTrade rejection. |
| This machine isn't `BOT_LIVE_HOST` | Dev laptop and VPS can never both send live orders. A file lock also stops two copies on one machine. |

In observe mode the gate runs too, but only logs what live mode *would* refuse
(`SAFETY (observe): …`), so a reconnected feed can be validated before any money is at risk.

---

## MFFU rule constraints `risk.py` enforces

`risk.py`'s `RiskManager` is the live-mode risk gate (the `SIMULATION_MODE = True` path uses
a separate, more detailed rule model in `simulator.py` — see its `FLEX_RULES`/`RAPID_RULES`
for eval/funded/payout specifics). What `risk.py` itself enforces:

- **Adaptive position sizing** — `calculate_position_size()` starts from `BASE_RISK` (1% of
  balance), scales down to `MIN_RISK` after `ADAPTIVE_LOSS_THRESHOLD` consecutive losses and
  up to `MAX_RISK` after `ADAPTIVE_WIN_THRESHOLD` consecutive wins, then applies a ranging-market
  halving, Monday/OPEX-Friday size reductions, and a news-factor multiplier from `ecocal.py` —
  in that order, all multiplicative, so no modifier can push size back up past what an earlier
  one already reduced it to.
- **Daily circuit breakers** (`check_daily_limits()`) — trading stops for the day if any of:
  `MAX_TRADES_PER_DAY` is reached, `daily_pnl` breaches `-DAILY_LOSS_LIMIT` (2% of starting
  balance), `daily_pnl` reaches `PROFIT_LOCK_PCT` (2.5%, i.e. $625 on a $25K account), or
  `CONSECUTIVE_LOSS_STOP` (4) losses land in a row. `approaching_daily_limit()` fires a warning
  at 80% of the daily loss limit — strictly before the hard stop, not at the same threshold.
- **Why `PROFIT_LOCK_PCT` is 2.5%, specifically** — MFFU's consistency rule caps any single
  day at 50% of total profit. The eval profit target is $1,500, so 50% of that is a $750
  ceiling. Locking profit at $625/day leaves headroom under $750 even if the day's last trade
  runs hot past the lock point before the position actually closes. Changing this constant
  changes eval compliance, not just bot behavior.
- **The consistency ratio is deliberately *not* a live trade blocker.** `check_consistency_ratio()`
  computes best-single-day-profit / total-profit as a look-back, gated on the `eval_passed`
  flag, and `_apply_consistency_cap()` is a passthrough that returns `risk_amount` unchanged.
  An earlier version recalculated a live ceiling off same-day `total_profit` and hard-blocked
  new trades the instant `daily_pnl` crossed it — on day 1, `total_profit` starts at $0, so
  that ceiling was effectively $0, throttling the very first trading day to nothing for no
  rule-based reason. MFFU only checks the ratio when you request a pass; a breach mid-eval
  doesn't fail the account, it just means the pass target moves (`2x` the best day) until
  later profit brings the ratio back under 50%. `risk.py` tracks the ratio for visibility, it
  doesn't gate on it.
- **Qualifying days and payout tracking** (`end_of_day()`) — a day counts toward
  `MIN_QUALIFYING_PROFIT` ($100+) once, persisted in `qualifying_dates` so a day can't
  double-count on a same-day restart. Payout eligibility requires `MIN_PAYOUT_DAYS` (5)
  qualifying days and `MIN_PAYOUT_AMOUNT` ($250) available at `MAX_PAYOUT_PCT` (50% of total
  profit) — matching MFFU's confirmed 80/20 profit split.
- **State persists to `state.json`** after every `end_of_day()` call — consecutive win/loss
  streaks, qualifying days, and total profit all survive a restart instead of resetting.

---

## Setup

```bash
git clone https://github.com/geneailbstr/futures-trading-system.git
cd futures-trading-system

python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# fill in .env with your own credentials — see the table below for what's actually required

python bot.py
```

Real-time data needs the TradingView receiver and two alerts set up once — see
[docs/TRADINGVIEW_SETUP.md](docs/TRADINGVIEW_SETUP.md).

`config.py` ships with `SIMULATION_MODE = True` — the system will not contact a broker until
that's changed deliberately, and `pmt.py` never touches a real account with the defaults as
checked in.

### Environment variables

All credentials load from `.env` (never committed — see `.gitignore`) via `config.py`.
`bot.py`'s startup check is stricter than it might look: **Gmail credentials are required even
in pure simulation mode** — `main()` refuses to start without them, since email is how the
daily report gets delivered regardless of mode.

| Variable | Required when | Used by |
|---|---|---|
| `TRADOVATE_ACCOUNT_ID` | Live mode — no hardcoded fallback, `pmt.py` refuses to send without it | `pmt.py` |
| `BOT_LIVE_HOST` | Live mode — hostname of the one machine allowed to send live orders | `safety.py` |
| `PMT_DEMO_ACCOUNT_ID` | Only for `pmt_bracket_test.py` (must start with `DEMO`) | `pmt_bracket_test.py` |
| `TV_WEBHOOK_SECRET` | Only if `LIVE_FEED = "tradingview"` — shared with the TradingView alert, 16+ characters | `tv_feed.py` |
| `TASTYTRADE_CLIENT_SECRET` / `TASTYTRADE_REFRESH_TOKEN` | Real-time data with `LIVE_FEED = "tastytrade"` (the default) | `tt_marketdata.py` |
| `PICKMYTRADE_TOKEN` / `PICKMYTRADE_WEBHOOK` | Live mode only (`SIMULATION_MODE = False`) | `pmt.py` |
| `DATABENTO_API_KEY` | Optional — enables the Databento proxy/live fallback tier | `marketdata.py` |
| `FINNHUB_API_KEY` | Optional — enables the Finnhub proxy fallback tier | `marketdata.py` |
| `ALPHA_VANTAGE_API_KEY` | Optional — final proxy fallback tier | `marketdata.py` |
| `ANTHROPIC_API_KEY` | Only if `USE_SENTIMENT = True` (default `False`) | `sentiment.py` |
| `GMAIL_ADDRESS` / `GMAIL_APP_PASSWORD` | **Always** — `bot.py` refuses to start without these | `notify.py` |
| `NOTIFY_EMAIL` | Always (destination for alerts/reports) | `notify.py` |

---

## Testing

```bash
pip install -r requirements.txt
pytest tests/ -v
```

336 tests, none of which make an outside network call. CI runs them on every push and pull request
(Python 3.12 and 3.13), along with a dry run of `pmt_bracket_test.py` and `scrub_check.sh`
across the full commit history.

| Suite | Tests | Covers |
|---|---|---|
| `tests/test_risk.py` | 24 | `RiskManager` sizing, circuit breakers and the go-live contract cap |
| `tests/test_strategy.py` | 38 | Signal logic, TRENDING-only regime gate, session VWAP (DST-aware) and the reward:risk room check against recorded MNQ bars |
| `tests/test_safety.py` | 66 | Feed guard, stop-risk ledger, kill switch, lock, PMT payload lint |
| `tests/test_safety_wiring.py` | 6 | `marketdata.py` → feed guard, naive-UTC and tz-aware timestamps |
| `tests/test_pmt_bracket_test.py` | 16 | Demo-test verdict logic, account guard, a full scripted session |
| `tests/test_tv_feed.py` | 37 | Webhook validation, bar store, resampling, a real HTTP receiver on a local port — replaying the recorded MNQ bars |
| `tests/test_tv_marketdata.py` | 8 | `LIVE_FEED` routing, live-mode refusal of proxy data, stale TradingView bars blocking entries |
| `tests/test_strategy_lab.py` | 42 | Lab candidate rules (fast-alpha delay, volatility gate, in-play and wide-day ORB filters, Gao combined, DTT Hybrid's filter/confirmation/timing/hard stop/one-a-day; round 3: Holy Grail, Silver Bullet, Brooks H2, IB breakout, RSI(2); round 4: 15/30-min ORB, relative-volume filter, midpoint stop, noon cut-off), overnight range, stage partition, holdout sealed unless design + validation pass |
| `tests/test_research_backtest.py` | 18 | Each published strategy's entries, stops, targets and exits on hand-built sessions; session building, split stats, random benchmark, CLI |
| `tests/test_backtest.py` | 32 | Backtester replays live rules (time gates, cooldown, one position, daily limits, stop-risk budget, 15:45 close), P&L arithmetic, Builder eval walk, stubbed tastytrade and Databento fetches (cost cap) |
| `tests/test_simulator_exits.py` | 24 | Sim exits: stop, target, same-bar ambiguity, gaps, EOD/kill-switch close, restart, replay of the recorded session |
| `tests/test_schedule_tz.py` | 3 | Pre-market, 15:45 force-close and report pinned to US/Eastern whatever the host clock |
| `tests/test_cooldown.py` | 5 | Per-symbol 30-min cooldown in the live loop (orders stubbed): repeat skipped, failed send doesn't start it |
| `tests/test_tt_marketdata.py` | 17 | tastytrade: forming bar dropped on the real-time feed, daily contract re-lookup, expired-contract skip and roll |

**`tests/test_risk.py`** covers `RiskManager`'s position sizing and daily circuit breakers.
Thresholds are read from `config.py` rather than hardcoded, so retuning risk parameters
doesn't invalidate the tests. `RiskManager` loads persistent state from disk on construction,
so the fixture points `STATE_FILE` at a temp directory via `monkeypatch` — tests never read or
write real trading state.

**`tests/test_strategy.py`** covers the volume filter, ATR-based stops, EMA crossover entry,
and RSI/VWAP confirmation in `strategy.py`, against **real recorded MNQ bars**:
`tests/fixtures/mnq_5min_recorded.csv` and `mnq_15min_recorded.csv` were pulled once via
`tt_marketdata.get_bars_tastytrade()` and frozen to disk — not synthetic data, and not a live
call made during test runs. Every scenario a test depends on (a real EMA crossover, a real
volume spike, a quiet no-trigger stretch) was located by running
`calculate_indicators()`/`generate_signal()` over the recorded window and scanning for a
genuine occurrence, rather than hand-tuning price data to force one. Each `generate_signal()`
call in the suite truncates both timeframes to the timestamp being evaluated, so no test sees
bars from after the moment it's asking about — the same causal constraint the live bot
operates under. A dedicated test also guards against `strategy.py`'s volume-gate multiplier
and `config.VOLUME_MULTIPLIER` silently drifting apart.

---

## Engineering problems worth reading about

**A vendor SDK that couldn't authenticate.**
The official tastytrade client failed partway through the OAuth flow. Rather than abandon the
data source, I traced the request sequence and reimplemented the token exchange with direct
`httpx` calls, caching the token with TTL-based refresh so the system doesn't
re-authenticate on every reconnect. The SDK is no longer a dependency.

**An undocumented streaming handshake.**
The DXLink WebSocket requires a strict ordered sequence — setup, authorization, channel
request, channel open, feed configuration, subscription — and drops the connection silently
on any deviation. Getting it right meant reading protocol traffic rather than documentation.

**Bad data that looked like good signals.**
Two bugs produced plausible-but-wrong output. A volume filter was being inflated by single
spike bars, fixed by switching from a mean to a rolling median. Resampled proxy data emitted
zero-volume bars, fixed with forward-fill. Both were invisible until simulated fills were
compared against what the market actually did — in data pipelines, silence is not the same as
correctness.

**A risk rule that was stricter than the actual eval.** The MFFU consistency check is a
look-back ratio evaluated only when you request a pass — not a rule that should block a trade
mid-day. An earlier version computed a live ceiling off same-day cumulative profit, which was
$0 on day 1 and throttled the very first trading day for no reason tied to the actual rule.
Fixing it meant separating "track this for visibility" from "block on this."

**Provider fallback.**
Market data degrades through a chain: the real-time feed first, then yfinance, Finnhub, and
Alpha Vantage proxy sources if it's unavailable. Each fallback is lower fidelity, so the system
logs which tier it's running on, and the safety gate treats proxy tiers as observe-only. The
status label used to report "yfinance" while actually serving tastytrade bars; it now reports
the real source and when the last bar arrived.

**Real-time data on no data budget.**
tastytrade's free real-time feed lapsed when its trial ended (the entitlement silently dropped
to delayed), and the account verification needed to restore it stalled. The alternatives were
priced out honestly: Databento and Massive at ~$199/month, Interactive Brokers cheap but
another brokerage application, Schwab free but with a forced re-login every 7 days, and
unofficial TradingView scrapers that violate its terms. The bot now uses TradingView's
sanctioned route — a Pine script alert that POSTs each confirmed 5-minute bar (~$20/month).
The receiver is a separate always-on process so bars keep arriving overnight and across bot
restarts; it rejects anything not from TradingView's four published IPs or without the shared
secret, answers well inside TradingView's 3-second timeout, writes append-only daily files,
and never fills a missed bar with an invented one — a gap simply trips the freshness check.
When the tastytrade account was finally funded, its feed became the default again and the
TradingView receiver stayed in the code as a tested backup.

**A bot that died quietly at contract expiry.**
After funding, the server's bot was still logging `0/20 bars`. It had been running since
September and had looked up the front-month contract once, at startup, then cached it forever:
three months later it was still requesting the expired September contract. The lookup now
repeats every Eastern trading day, skips expired and closing-only contracts, and logs the roll
when it happens. The same session showed the real-time feed fills in the still-forming candle
(the delayed feed had sent it as NaNs), so the strategy could have acted on a bar minutes from
closing. Bars are now filtered by close time, not by missing values.

**Server drift.**
Before deploying, a file-by-file diff of the server against the repo turned up four fixes that
had been made directly on the server after a losing July session and never committed: a 30-minute
per-symbol cooldown, a trend-only regime gate, a 1-contract go-live cap, and the PickMyTrade send
lock set to off. Deploying the repo as it stood would have silently removed all four. They're in
the repo now with tests, and the deploy runbook diffs before it copies.

**A schedule on the wrong clock.**
The `schedule` library fires at host local time, and the server runs on UTC, so the "3:45 pm ET"
force-close was actually firing at 10:45 am ET and the afternoon session never traded. Daily
jobs are now pinned to `America/New_York`, and the tests run under several host time zones.

**A simulator that couldn't lose.**
For months the paper-trading engine booked every trade at its profit target the instant the
signal fired. It had no stop-loss path at all, so a long string of simulated wins meant
nothing. Now a signal opens a paper position, and each later closed 5-minute bar decides the
exit: stop, target, or the 3:45 pm ET force-close. When a single bar touches both the stop and
the target, the simulator can't know which came first, so it assumes the stop. A gap past the
stop fills at the open, not at the stop price. Replaying the recorded session shows why it
mattered: the real Buy signal in that recording runs into its stop, a trade the old simulator
would have scored as a win.

**Checking the strategy against what has actually worked.**
Published intraday research on index futures and ETFs points the same way on a few things:
trade with the intraday trend, measure it against the session VWAP (reset at the open), let
winners run with a trailing stop rather than a small fixed target, and test against realistic
costs and a random-direction benchmark, because many published day-trading edges are about
the size of the spread. Comparing the bot against that found three quirks:
- "VWAP" was a 14-bar rolling average (about 70 minutes), not the session VWAP traders mean.
- The reward:risk gate measured against a second target that is always 2.5R by construction,
  so it could never reject a trade.
- The simulator traded 2 contracts while live is capped at 1, doubling sim P&L.
All three are fixed. The exit idea (a VWAP trailing stop) is not switched on: it's one of the
variants `backtest.py --compare` measures on real history first.

**Crash recovery.**
An early version lost position state on a mid-session restart. State now persists after every
trade, so the system resumes from disk rather than from a blank slate.

**Trading blind on fills.**
Prop-firm evaluation accounts don't get Tradovate API access, so the bot can send orders but
never see whether they filled or where they exited. Rather than pretend otherwise, `safety.py`
keeps a deliberately pessimistic ledger: every stop it sends is assumed to be hit, and new
entries stop once that worst case reaches the daily loss limit. An end-to-end test of the live
path caught a bug here before it shipped: two entries booked in the same second shared a
ledger key, and the second silently erased the first one's risk.

**Vendor docs that disagree with themselves.**
PickMyTrade's documentation describes `dollar_sl` as a per-contract dollar amount in one
place and works an example as a price-point distance in another. On MNQ those differ by 2×,
and on MES by 5×. Until it's settled, the risk ledger sizes every stop at the worst of the
three readings, and `pmt_bracket_test.py` walks through a 15-minute demo-account test that
answers it from what Tradovate actually does.

**A secret scanner with a blind spot.**
`scrub_check.sh` matched `account_id = "..."` but not an account number passed as an
`os.getenv()` default, so one sat in `pmt.py` unnoticed. The fallback is gone, and the
scanner now hard-fails on real account-number shapes and flags `getenv` defaults.

---

## Tooling

`scrub_check.sh` is a pre-commit secret scanner written for this repo. It scans tracked files
and the full commit history for hardcoded credentials, verifies `.env` isn't tracked, and
flags state or log files that shouldn't be committed.

```bash
./scrub_check.sh
```

It exits non-zero on a finding, and runs in CI on every push.

---

## Status

Running in observe mode on real-time tastytrade data (TradingView webhook bars are a coded
backup, [setup](docs/TRADINGVIEW_SETUP.md)). The execution path (`pmt.py` → PickMyTrade → Tradovate) is
implemented, but remains gated behind `SIMULATION_MODE`, `PMT_TEMPLATE_VERIFIED` and the
`safety.py` gate.

MFFU discontinued the Flex plan on 5 Aug 2026. Existing Flex accounts keep their rules, and
new accounts move to the Builder 25K plan. The rule changes for Builder (no eval consistency
rule, $600 soft daily loss limit, 50% consistency per payout cycle, payout buffer) are next.
See [CHANGELOG.md](CHANGELOG.md).

## Stack

Python · WebSockets · OAuth 2.0 · REST APIs · HTTP webhooks · Pine Script · pandas · asyncio · pytest

---

## License

MIT — see [LICENSE](LICENSE).
