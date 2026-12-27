# Changelog

All notable changes to this project. Dates are when the change landed on `main`.

## [Unreleased]

### Added
- **Lab round 4: 15- and 30-minute opening range breakouts** (`strategy_lab.py --round 4`).
  Fills the gap between the 5-minute ORB (rounds 1–2) and the 60-minute Initial Balance
  breakout (round 3). Four candidates, every setting fixed before the run:
  - `orb15`: 09:30–09:45 range, first close outside before noon, stop at the other side, 2R
  - `orb30`: the same with a 09:30–10:00 range
  - `orb15_rvol`: only when the breakout bar's volume is at least 1.4x its 14-session median
  - `orb15_mid`: stop at the range midpoint, halving the risk per trade

  Same stages and criteria as round 2. The live strategy is unchanged.
- **Lab round 3: five popular manual candle setups** (`strategy_lab.py --round 3`). These
  are the setups traders most often credit with steady wins, coded from their creators' or
  the most-cited mechanical rules, with settings fixed before the run:
  1. Raschke's Holy Grail
  2. the ICT Silver Bullet
  3. Al Brooks' High 2 / Low 2 (1:1 scalp)
  4. the Initial Balance breakout
  5. Connors' RSI(2) on 5-minute bars

  Same stages and criteria as round 2. None was tested on the holdout before, so for them
  it is genuinely sealed. Added limit-order fills without slippage and the 09:00–09:30
  pre-open range to `research_backtest.py` (optional; defaults unchanged).
- **DTT Hybrid, our own strategy, as the lab's eighth candidate.** Built from the pieces with
  evidence behind them, with every setting fixed before round 2 runs:
  - MNQ only, on days with a wide overnight range
  - noise-area breakout confirmed by the first 5-minute candle's direction
  - one-bar entry delay after a run
  - noise-area trailing exit plus a $150 hard stop
  - one trade per day

  Round 1 had already seen the holdout year, so for this candidate the holdout is
  supporting evidence rather than proof. The design and validation years are unseen.
- **`strategy_lab.py`: a pre-registered search for an edge on MNQ.** Seven candidates, each
  with a published rationale and parameters fixed before looking at new data:
  - noise-area momentum (as published)
  - noise-area with a one-bar entry delay after a run (Zarattini & Pagani fast-alpha overlay)
  - noise-area in high-volatility regimes only
  - 5-min ORB (as published)
  - ORB on high-opening-volume days (Stocks in Play)
  - ORB when the overnight range is wide
  - Gao et al.'s combined first-half-hour and 12th-half-hour signal

  Three periods: design to 2023, validation 2024–2025, and a holdout of the last 12 months
  that is only opened for candidates that pass. Pass/fail rules are fixed in advance:
  design t ≥ 2.5 (stricter for seven tests), random direction matching it in no more than
  2/20 runs, validation t ≥ 1, and Builder 25K evaluations passing at least as often as
  failing with 1 MNQ. The new filters are optional arguments in `research_backtest.py`,
  off by default, so the published versions are unchanged.
- `backtest.py --fetch-databento` now downloads a year at a time, so multi-year history fits
  in a small VPS's memory.
- **`research_backtest.py`: five published intraday strategies on the same data.** After the
  bot's own strategy showed no edge over a year (random direction matched it in 11/20 runs),
  this tests the best-documented alternatives as published, without tuning:
  1. noise-area momentum (Zarattini, Aziz & Barbon 2024)
  2. rest-of-day momentum (Baltussen et al. 2021, JFE)
  3. first-half-hour momentum (Gao et al. 2018, JFE)
  4. 5-minute ORB with 10R target (Zarattini & Aziz 2023)
  5. VWAP trend (Zarattini & Aziz 2023)

  Each runs on MNQ and MES (1 contract), regular hours, flat by 16:00. It uses the
  simulator's costs and pessimistic stop/target rule, an 8/4-month split, the Builder 25K
  pass rate and a random-direction benchmark. Rules, sources and replication notes are in
  `docs/RESEARCH_STRATEGIES.md`.
- **Databento history for the backtester** (`backtest.py --fetch-databento --days 365`).
  tastytrade's candle history stops at 8,000 bars (about six weeks), which gave the first
  backtest only 4 trades. The new loader pulls 1-minute CME bars for the volume-rolled
  continuous contract (`MNQ.v.0`, `MES.v.0`) and builds 5-minute bars from them. It quotes the
  price first (free) and refuses to download above `--max-cost` (default $5) unless `--yes`.
  Uses the existing `databento` dependency; no new packages. Contracts aren't back-adjusted,
  so roll days (about four a year) show a price jump.
- **`backtest.py`.** Replays the live rules on real tastytrade 5-min MNQ/MES history:
  entry windows and opening-range wait, Friday cutoff, `strategy.generate_signal()`, MNQ/MES
  agreement, cooldown, one position per symbol, daily trade/loss/profit-lock/losing-streak
  limits, the safety gate's worst-case stop-risk budget and the 1-contract cap. Exits use the
  simulator's rules via the shared `simulator.resolve_bar()`. Reports win rate, average R,
  profit factor, end-of-day drawdown, best-day share, the Builder 25K pass rate for an
  evaluation started on each day, and a random-direction benchmark. `--compare` runs preset
  variants (before today's fixes, VWAP trailing exit, 2R target, trading until 15:55).
  News blackouts aren't modelled (no historical calendar).

### Changed
- **Session VWAP.** `strategy.py` used `ta`'s 14-bar rolling VWAP (about 70 minutes). It now
  uses the standard session VWAP, typical price weighted by volume from the 09:30 ET open,
  DST-aware (`VWAP_MODE = "session"`; `"rolling"` kept for backtest comparison). The bot now
  requests 100 five-minute bars, and tastytrade's 5-min lookback is 9 hours, so the whole
  session is covered.
- **Reward:risk check now does something.** It measured against target2, which is always
  2.5R by construction, so it could never reject a trade. It now measures to target1 (the real
  exit) and, with `RR_ROOM_CHECK`, caps the reward at a prior-day high (longs) or low (shorts)
  sitting between entry and target. With the default 1.5R target and 1.5 minimum, that means
  skipping trades whose target lies beyond yesterday's high/low.
- **Sim size matches live.** The simulator traded up to 2 contracts (Flex limit) while live is
  capped at `LIVE_MAX_CONTRACTS = 1`. It's now capped the same way.

### Fixed
- **Simulator had no stop-loss exit.** Every sim trade was booked at target1 the moment the
  signal fired, so the simulator could never record a losing trade. A sim signal now opens a
  position (persisted in `sim_state.json`), and `bot.sim_manage_positions()` checks it against
  each new closed 5-min bar every minute:
  - stop hit: fills at the stop minus 2 ticks of slippage
  - target1 hit: fills at the target (resting limit)
  - stop and target touched in the same bar: counted as a stop
  - bar opens beyond the stop: fills at the open, not the stop
  - still open at 15:45 ET (or on a kill-switch flatten): market-closed at the last price
    with 1 tick of slippage
  - a new signal on a symbol with an open sim position is skipped

## 2026-12-09

### Fixed
- **Expired contract after a long run.** `tt_marketdata.py` looked up the front-month
  contract once per process and kept it forever. The VPS bot, started in September, was
  still requesting the expired September contract in December and getting 0 bars. The
  contract is now looked up again each ET day, expired or closing-only contracts are
  skipped, an empty result forces a fresh lookup, and a contract change is logged.
- **Forming bar reached the strategy on the real-time feed.** The delayed feed sends the
  in-progress candle as NaNs, which were already dropped. The real-time feed sends it with
  values, so the newest 5-min bar could be minutes from closing. `_to_df` now drops any
  intraday bar whose period hasn't ended. Signals act on closed bars only.

- **Schedule ran on the host clock.** `schedule` uses local time, and the VPS is on UTC,
  so the "15:45 ET" force-close fired at 10:45 ET and ended the session before the
  afternoon window. Pre-market, force-close and report are now pinned to
  `America/New_York` (DST-aware).
- **Server-only fixes brought into the repo.** Four changes made directly on the VPS after
  the 2026-07-20 losing session never reached GitHub, so deploying `main` would have
  silently removed them. They're now in the repo exactly as they run on the server:
  - 30-minute per-symbol cooldown in `bot.py` (the bot had fired the same short 3x in minutes)
  - regime gate in `strategy.py`: signals only when `detect_market_regime` reads TRENDING
  - `LIVE_MAX_CONTRACTS = 1` cap in `risk.py` for the first live sessions
  - `PMT_TEMPLATE_VERIFIED = False` (GitHub had `True`) until the demo bracket test passes

### Changed
- **tastytrade is the default feed again** (`LIVE_FEED = "tastytrade"`). The account is
  funded and the entitlement reads `api` (real-time). TradingView stays as the coded backup.

### Added
- **TradingView live-data feed (`tv_feed.py`).** A backup real-time source for about
  $20/month with no brokerage account, built while the tastytrade entitlement was stalled. A Pine script
  (`tradingview/bot_bar_sender.pine`) POSTs every confirmed 5-min MNQ/MES bar. The receiver:
  - runs as its own always-on service (`deploy/tv-receiver.service`); standard-library HTTP server, no new dependencies
  - checks TradingView's IPs and a shared secret
  - validates each bar and appends it to daily JSONL files
  - lets `marketdata.py` build 15-min and 1-hour bars from complete 5-min buckets only
  - `LIVE_FEED` in `config.py` switches between `"tradingview"` and `"tastytrade"`
  - setup guide: `docs/TRADINGVIEW_SETUP.md`
- **`safety.py` live-entry gate.** Every new live entry is checked right before
  `pmt.py`, and exits are never gated. Entries are refused when:
  - the kill switch is set
  - the newest closed 5-min bar is stale or delayed
  - the bars came from a proxy source (yfinance / Finnhub / Alpha Vantage), which is now observe-only
  - today's total stop risk would pass the daily loss limit
  - price, stop or target is missing, or size would pass 20 micros
  - the machine isn't `BOT_LIVE_HOST`
- **Kill switch:** `python3 safety.py halt [--flatten] | resume | status`. It works over
  SSH, `bot.py` checks it every 15 s, and a flatten sends an email alert.
- **Single-instance lock**, so two copies of the bot can't run on one machine.
- **Fill-blind risk ledger.** The bot can't see fills on eval accounts, so it assumes
  every stop it sends is hit. The ledger persists to `safety_state.json` across same-day
  restarts.
- **`pmt_bracket_test.py`:** a guided Tradovate demo test that settles how PickMyTrade
  reads `dollar_sl` (USD per contract, USD per order, or price points). It also checks
  whether a `close` cancels brackets, whether it's per symbol, and whether it's safe when
  already flat. It refuses non-`DEMO` accounts.
- **Observe-mode logging:** `SAFETY (observe): live mode would block …`, for validating
  the feed before going live.
- **GitHub Actions CI** on every push and PR: tests on Python 3.12 and 3.13, a dry run of
  the demo test, and `scrub_check.sh` over the full commit history.
- 88 new tests (131 total).

### Changed
- `data_source_status()` now reports the real source and the last bar time. It used to
  always say "yfinance", even while serving tastytrade bars.
- `SAFETY_ALLOWED_SOURCES` now includes `"tradingview"`.
- `pmt.py` reads the account ID from `.env` only, and refuses to send if
  `TRADOVATE_ACCOUNT_ID` is unset. It previously fell back to a hardcoded account number.
- `scrub_check.sh` hard-fails on real account-number shapes and flags `os.getenv()`
  defaults containing an account ID. That's the pattern that let the hardcoded number
  above slip through.
- `bot.py`: a failed EOD/shutdown `close_all()` now sends an email alert, and the ledger
  keeps that day's open risk.

### Known issues
- **`dollar_sl` units are unverified.** `bot.py` sends
  `stop points × point value × contracts`, which is correct only if PickMyTrade reads it
  as USD for the whole order. If PMT reads it per contract or as price points, real stops
  are wider than intended. Until `pmt_bracket_test.py` is run, `SAFETY_SL_MODE =
  "unverified"` sizes risk at the worst case. That blocks most 2-contract MES entries.
- **MFFU discontinued the Flex plan on 5 Aug 2026.** The rules in `config.py`,
  `risk.py`, `simulator.py` and `notify.py` still model Flex. Builder 25K is next.
- `schedule` fires at the host machine's local time, so ET session times are only right
  on a machine set to ET. DST ends 1 Nov 2026.

## 2026-08-05
- Rotated a leaked Tradovate secret and stopped hardcoding auth payload fields.
- Added `strategy.py` tests on real recorded MNQ bars.
- Removed dead `tradovate.py` and its orphaned env vars.
- Rewrote the README to match the actual architecture and gating.
- Fixed a stale `VOLUME_MULTIPLIER` comment that contradicted the code.

## 2026-07-28
- Initial public commit.
- Added `RiskManager` unit tests (sizing, circuit breakers).
- Fixed `.env.example` variable names. Added the risk state file to `.gitignore`.
- Removed a false-positive pattern from the secret scanner.
