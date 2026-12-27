"""
strategy_lab.py — a pre-registered search for an intraday edge on MNQ.

The bot's strategy and four of five published intraday strategies lost money
on the last year of data. The one that didn't (noise-area momentum) wasn't
statistically significant. Searching hundreds of variations until one looks
good is how backtests fool people, so this lab fixes everything up front:

  * Seven published-rationale candidates plus our own DTT Hybrid, with every
    parameter chosen BEFORE looking at the new data (listed in CANDIDATES).
  * Three periods. Design (in-sample) through 2023, validation 2024-2025, and
    a final holdout (the last 12 months) that is only opened for candidates
    that pass the first two.
  * Pass/fail rules set in advance (CRITERIA), stricter in-sample because
    seven candidates are tested at once (a Bonferroni-style t >= 2.5).
  * A random-direction benchmark: same timing, random side, 20 seeds.
  * A prop-account check: with 1 MNQ, Builder 25K evaluations started on each
    validation day must pass at least as often as they fail.

MNQ is the decision instrument (the noise-area replication found NQ positive
and ES not); MES results are printed for context only.

Needs several years of history (MNQ began trading in May 2019):

    python backtest.py --fetch-databento --days 2600     # quotes first
    python strategy_lab.py
"""

import argparse
import random
import statistics

import pandas as pd

import backtest
import simulator
import config
import research_backtest as rb

IS_END = pd.Timestamp("2023-12-31").date()       # design period ends
VAL_END = pd.Timestamp("2025-12-08").date()      # validation ends; holdout after

CRITERIA = {
    "is_t_min": 2.5,         # in-sample daily t-stat (7 candidates -> stricter than 2)
    "is_random_max": 2,      # random direction may match it in at most 2/20 runs
    "val_t_min": 1.0,        # validation must still lean the right way
    "seeds": 20,
}


def gao_combined(sym, sess_list, rng=None):
    """Gao, Han, Li & Zhou (2018): trade the last half hour only when the first
    half-hour return (previous close -> 10:00) and the 12th half-hour return
    (15:00 -> 15:30) have the same sign; position in that direction 15:30-16:00."""
    trades = []
    for s in sess_list:
        if s.prev_close is None:
            continue
        c10, c15, c1530 = s.close_at("10:00"), s.close_at("15:00"), s.close_at("15:30")
        entry = s.open_at("15:30")
        if None in (c10, c15, c1530, entry):
            continue
        r1, r12 = c10 - s.prev_close, c1530 - c15
        if r1 == 0 or r12 == 0 or (r1 > 0) != (r12 > 0):
            continue
        side = rb._pick(1 if r1 > 0 else -1, rng)
        trades.append(rb._trade(sym, s.day, side, "15:30", entry, "16:00",
                                float(s.bars["close"].iloc[-1]), "close"))
    return trades


# ─────────────────────────────────────────
# Our own strategy: DTT Hybrid
# ─────────────────────────────────────────
# Designed on 2026-12-10 from what the published evidence and round 1 showed,
# before any of the 2019-2025 data was looked at. Every setting is fixed here.
#
#   Day filter   overnight range >= its 14-session average   (ORB pays on wide days)
#   Direction    noise-area breakout at HH:00/HH:30, 10:00-15:30 (the one strategy
#                that made money; NQ positive in an independent replication)
#   Confirm      breakout side must match the first 5-min candle's direction
#                (ORB's direction beat random in round 1; its edge was too small
#                to trade alone)
#   Timing       if the signal bar already ran our way, enter one bar later
#                (5-min streaks mean-revert, Zarattini & Pagani 2026)
#   Exits        noise-area trailing exit at the half-hour checks, plus a hard
#                stop of HARD_STOP_USD per contract checked on every bar
#                (Builder 25K fails at -$1,000; noise-area alone drew down $2,000+)
#   Limits       one trade per day; flat at 16:00
#
# The design years (to 2023) and validation (2024-2025) are unseen. The holdout
# year was seen in round 1 (for noise-area and ORB), so for this candidate it is
# not fully independent — say so when reporting.

HARD_STOP_USD = 150.0


def dtt_hybrid(sym, sess_list, rng=None):
    pv = config.CONTRACT_SPECS.get(sym, 2.0)
    stop_pts = HARD_STOP_USD / pv
    trades = []
    moves = {t: [] for t in rb.CHECKS}
    on_hist = []
    for s in sess_list:
        o, pc = s.open, s.prev_close
        sigma = {t: statistics.mean(moves[t][-rb.LOOKBACK:]) for t in rb.CHECKS
                 if len(moves[t]) >= rb.LOOKBACK}
        past_on = [r for r in on_hist[-14:] if r is not None]
        wide = (s.overnight_range is not None and len(past_on) >= 14
                and s.overnight_range >= statistics.mean(past_on))
        first = s.bars.iloc[0]
        fc, fo = float(first["close"]), float(first["open"])
        orb_dir = 1 if fc > fo else (-1 if fc < fo else 0)
        if wide and orb_dir and pc is not None and len(sigma) == len(rb.CHECKS):
            t_ = _hybrid_day(sym, s, o, pc, sigma, int(orb_dir), stop_pts, rng)
            if t_:
                trades.append(t_)
        on_hist.append(s.overnight_range)
        for t in rb.CHECKS:
            c = s.close_at(t)
            if c is not None:
                moves[t].append(abs(c / o - 1))
    return trades


def _bands(o, pc, sig):
    return max(o, pc) * (1 + sig), min(o, pc) * (1 - sig)


def _prev_bar(hhmm):
    return (pd.Timestamp(f"2000-01-01 {hhmm}") - pd.Timedelta(minutes=5)).strftime("%H:%M")


def _hybrid_day(sym, s, o, pc, sigma, orb_dir, stop_pts, rng):
    """At most one trade. Returns the trade dict or None."""
    for t in rb.CHECKS:
        c = s.close_at(t)
        if c is None or t not in s.bars.index:
            continue
        ub, lb = _bands(o, pc, sigma[t])
        signal = 1 if c > ub else (-1 if c < lb else 0)
        if signal == 0 or signal != orb_dir:
            continue
        entry_t = t
        sb = s.bars.loc[_prev_bar(t)] if _prev_bar(t) in s.bars.index else None
        nxt = (pd.Timestamp(f"2000-01-01 {t}") + pd.Timedelta(minutes=5)).strftime("%H:%M")
        if sb is not None and (float(sb["close"]) - float(sb["open"])) * signal > 0 \
                and nxt in s.bars.index:
            entry_t = nxt
        side = rb._pick(signal, rng)
        entry = float(s.bars.loc[entry_t, "open"])
        stop = entry - side * stop_pts
        direction = "Buy" if side > 0 else "Sell"
        for bt, b in s.bars.loc[entry_t:].iterrows():
            if bt in sigma and bt != entry_t and bt in rb.CHECKS:      # half-hour trailing check
                cc = s.close_at(bt)
                ub2, lb2 = _bands(o, pc, sigma[bt])
                vw = float(s.vwap.get(_prev_bar(bt), float("nan")))
                if cc is not None and ((side > 0 and cc < max(ub2, vw)) or
                                       (side < 0 and cc > min(lb2, vw))):
                    return rb._trade(sym, s.day, side, entry_t, entry, bt,
                                     float(b["open"]), "trail", stop_pts)
            hit = simulator.resolve_bar(direction, stop, None,
                                        float(b["open"]), float(b["high"]), float(b["low"]))
            if hit:
                return rb._trade(sym, s.day, side, entry_t, entry, bt, hit[1], "stop", stop_pts)
        return rb._trade(sym, s.day, side, entry_t, entry, "16:00",
                         float(s.bars["close"].iloc[-1]), "close", stop_pts)
    return None


CANDIDATES = {
    "na": ("Noise-area momentum, as published",
           "Zarattini, Aziz & Barbon 2024; replication: NQ positive after costs 2010-2026",
           lambda sym, ss, rng=None: rb.noise_area(sym, ss, rng)),
    "na_delay": ("Noise-area + wait one bar after a run (fast-alpha timing)",
                 "Zarattini & Pagani 2026: 5-min streaks mean-revert; useful as an entry overlay",
                 lambda sym, ss, rng=None: rb.noise_area(sym, ss, rng, delay_after_run=True)),
    "na_hivol": ("Noise-area, high-volatility regimes only",
                 "Intraday momentum is stronger when volatility is high (paper's regime tests)",
                 lambda sym, ss, rng=None: rb.noise_area(sym, ss, rng, vol_gate=True)),
    "orb": ("5-min ORB, 10R, as published",
            "Zarattini & Aziz 2023",
            lambda sym, ss, rng=None: rb.orb5(sym, ss, rng)),
    "orb_inplay": ("5-min ORB, only when opening volume >= 14-day average",
                   "Zarattini, Barbon & Aziz 2024 'Stocks in Play': relative volume >= 100%",
                   lambda sym, ss, rng=None: rb.orb5(sym, ss, rng, rvol_min=1.0)),
    "orb_wide": ("5-min ORB, only when the overnight range >= 14-day average",
                 "ORB pays on wide-range days (pre-registered NQ study); overnight range "
                 "is a tradable stand-in",
                 lambda sym, ss, rng=None: rb.orb5(sym, ss, rng, wide_overnight=True)),
    "gao_combo": ("Last half hour when first and 12th half-hours agree",
                  "Gao, Han, Li & Zhou 2018 (JFE), combined signal",
                  gao_combined),
    "dtt_hybrid": ("DTT Hybrid (our own): wide day + noise-area breakout confirmed by the "
                   "opening candle, one-bar timing, $150 hard stop, 1 trade/day",
                   "Combines the pieces with evidence behind them; designed before seeing "
                   "2019-2025 (holdout year seen in round 1)",
                   dtt_hybrid),
}


# ═════════════════════════════════════════
# ROUND 3 — five popular manual candle setups (pre-registered 2026-12-10)
# ═════════════════════════════════════════
# The setups traders most often credit with consistent wins, coded from their
# creators' or the most-cited mechanical rules, every setting fixed here before
# running. Same stages and criteria as round 2; MNQ decides, MES is context.
# None of these was tested on any period before, so the holdout is fresh.
# Run with:  python strategy_lab.py --round 3

TICK = 0.25
LAST_ENTRY = "15:30"


def _series(sess_list):
    """Indicators on the continuous regular-hours 5-min series (cached)."""
    key = id(sess_list)
    if key in _SERIES_CACHE:
        return _SERIES_CACHE[key]
    import ta
    frames = []
    for s in sess_list:
        f = s.bars[["open", "high", "low", "close"]].copy()
        f["day"], f["hhmm"] = s.day, f.index
        frames.append(f.reset_index(drop=True))
    df = pd.concat(frames, ignore_index=True)
    df["ema20"] = df["close"].ewm(span=20, adjust=False).mean()
    adx = ta.trend.ADXIndicator(df["high"], df["low"], df["close"], window=14)
    df["adx"], df["pdi"], df["mdi"] = adx.adx(), adx.adx_pos(), adx.adx_neg()
    df["rsi2"] = ta.momentum.RSIIndicator(df["close"], window=2).rsi()
    df["sma5"] = df["close"].rolling(5).mean()
    df["sma200"] = df["close"].rolling(200).mean()
    out = {d: g.set_index("hhmm") for d, g in df.groupby("day", sort=False)}
    _SERIES_CACHE[key] = out
    return out


_SERIES_CACHE = {}


def _manage(sym, s, k, side, entry, stop, target, entry_t, risk, limit_entry=False,
            exit_rule=None):
    """Hold from bar index k (the entry bar). Entry bar: stop only (pessimistic).
    Later bars: stop/target via resolve_bar, or exit_rule(i) -> exit at next open."""
    bars = s.bars
    times = list(bars.index)
    direction = "Buy" if side > 0 else "Sell"
    for i in range(k, len(times)):
        o, h, l = (float(bars.iloc[i][c]) for c in ("open", "high", "low"))
        if i == k:
            if stop is not None and ((l <= stop) if side > 0 else (h >= stop)):
                return rb._trade(sym, s.day, side, entry_t, entry, times[i], stop, "stop",
                                 risk, limit_entry)
            continue
        if stop is not None:
            hit = simulator.resolve_bar(direction, stop, target, o, h, l)
            if hit:
                return rb._trade(sym, s.day, side, entry_t, entry, times[i], hit[1], hit[0],
                                 risk, limit_entry)
        if exit_rule is not None and exit_rule(i) and i + 1 < len(times):
            return rb._trade(sym, s.day, side, entry_t, entry, times[i + 1],
                             float(bars.iloc[i + 1]["open"]), "rule", risk, limit_entry)
    return rb._trade(sym, s.day, side, entry_t, entry, "16:00", float(bars["close"].iloc[-1]),
                     "close", risk, limit_entry)


def _stop_fill(o, h, l, side, trigger):
    if side > 0 and h >= trigger:
        return max(o, trigger)
    if side < 0 and l <= trigger:
        return min(o, trigger)
    return None


def holy_grail(sym, sess_list, rng=None):
    """Raschke & Connors (Street Smarts, 1995). Armed when ADX(14) > 30 and has
    risen two bars in a row; direction from +DI vs -DI. First bar afterwards that
    touches the 20 EMA (low <= EMA for longs) with ADX still > 30 is the setup
    bar: stop order 1 tick beyond its high (valid 2 bars), protective stop 1 tick
    beyond its low, target the highest high (lowest low) of the 20 bars before
    it. One setup per arming; re-arms after ADX falls to 30 or below."""
    ind = _series(sess_list)
    trades = []
    armed = 0                                    # +1 long, -1 short, 0 idle
    used = False
    for s in sess_list:
        f = ind[s.day]
        t = list(f.index)
        busy_until = -1
        i = 2
        while i < len(t):
            adx = f["adx"].iloc
            if adx[i] <= 30:
                armed, used = 0, False
            elif not armed and not used and adx[i] > adx[i - 1] > adx[i - 2]:
                armed = 1 if f["pdi"].iloc[i] > f["mdi"].iloc[i] else -1
            elif armed and not used and i > busy_until and "09:45" <= t[i] < LAST_ENTRY:
                lo, hi, ema = f["low"].iloc[i], f["high"].iloc[i], f["ema20"].iloc[i]
                if (armed > 0 and lo <= ema) or (armed < 0 and hi >= ema):
                    used = True
                    look = f.iloc[max(0, i - 20):i]
                    trig = hi + TICK if armed > 0 else lo - TICK
                    stop = lo - TICK if armed > 0 else hi + TICK
                    target = look["high"].max() if armed > 0 else look["low"].min()
                    if (target - trig) * armed > TICK:
                        for k in range(i + 1, min(i + 3, len(t))):
                            fill = _stop_fill(float(f["open"].iloc[k]), float(f["high"].iloc[k]),
                                              float(f["low"].iloc[k]), armed, trig)
                            if fill is not None:
                                side = rb._pick(armed, rng)
                                st, tg = (stop, target) if side == armed else \
                                    (fill + (fill - stop), fill - (target - fill))
                                tr = _manage(sym, s, k, side, fill, st, tg, t[k],
                                             abs(fill - st))
                                trades.append(tr)
                                busy_until = t.index(tr["exit_time"]) if tr["exit_time"] in t else len(t)
                                break
            i += 1
    return trades


def silver_bullet(sym, sess_list, rng=None):
    """ICT Silver Bullet, mechanical version used in public NQ backtests. Range =
    09:00-10:00 ET high/low (pre-open + first half hour). 10:00-11:00: the first
    sweep of either side sets a reversal bias. Then the first fair value gap
    (>= 0.5 pt) in that direction formed inside the window: limit at its near
    edge, filled before 11:00; stop 1 tick beyond the sweep extreme (skip if risk
    > 60 pts); target the opposite side of the range. 5-min bars (repos use 1-min)."""
    trades = []
    for s in sess_list:
        b = s.bars
        t = list(b.index)
        first = b.loc["09:30":"09:55"]
        if s.pre_open is None or len(first) < 6:
            continue
        hi = max(s.pre_open[0], float(first["high"].max()))
        lo = min(s.pre_open[1], float(first["low"].min()))
        win = [i for i, x in enumerate(t) if "10:00" <= x < "11:00"]
        bias, sweep_ext, gap = 0, None, None
        for i in win:
            h, l = float(b["high"].iloc[i]), float(b["low"].iloc[i])
            if bias == 0:
                if l < lo:
                    bias, sweep_ext = 1, l
                elif h > hi:
                    bias, sweep_ext = -1, h
                continue
            sweep_ext = min(sweep_ext, l) if bias > 0 and gap is None else sweep_ext
            sweep_ext = max(sweep_ext, h) if bias < 0 and gap is None else sweep_ext
            if gap is None and i >= 2 and t[i - 2] >= "10:00":
                c1h, c1l = float(b["high"].iloc[i - 2]), float(b["low"].iloc[i - 2])
                mid_up = b["close"].iloc[i - 1] > b["open"].iloc[i - 1]
                if bias > 0 and mid_up and l - c1h >= 0.5:
                    gap = l                                   # near edge (top) of a bullish FVG
                elif bias < 0 and not mid_up and c1l - h >= 0.5:
                    gap = h
                continue
            if gap is not None:
                o = float(b["open"].iloc[i])
                filled = (bias > 0 and l <= gap - TICK) or (bias < 0 and h >= gap + TICK)
                if filled:
                    entry = min(o, gap) if bias > 0 else max(o, gap)
                    stop = sweep_ext - TICK if bias > 0 else sweep_ext + TICK
                    target = hi if bias > 0 else lo
                    risk = abs(entry - stop)
                    if risk <= 60 and (target - entry) * bias > 0:
                        side = rb._pick(bias, rng)
                        st, tg = (stop, target) if side == bias else \
                            (entry + (entry - stop), entry - (target - entry))
                        trades.append(_manage(sym, s, i, side, entry, st, tg, t[i], risk,
                                              limit_entry=True))
                    break
    return trades


def brooks_h2(sym, sess_list, rng=None):
    """Al Brooks' second entry (High 2 / Low 2). A bar making a new trend extreme
    and closing beyond a rising (falling) 20 EMA arms the count; pullback attempts
    are counted each time a bar trades above the prior bar's high (below its low
    for L counts). On the second attempt, entry is the stop 1 tick beyond the
    signal (prior) bar, protective stop 1 tick beyond its other end, target 1x
    risk (the scalp version). Entries 09:45-15:30, one position at a time."""
    ind = _series(sess_list)
    trades = []
    for s in sess_list:
        f = ind[s.day]
        t = list(f.index)
        state = None            # dict(side, ext, pulled, count)
        busy_until = -1
        for i in range(1, len(t)):
            o, h, l, c = (float(f[x].iloc[i]) for x in ("open", "high", "low", "close"))
            ph, pl = float(f["high"].iloc[i - 1]), float(f["low"].iloc[i - 1])
            ema, pema = f["ema20"].iloc[i], f["ema20"].iloc[i - 1]
            if state and i > busy_until and "09:45" <= t[i] < LAST_ENTRY:
                sd = state["side"]
                attempt = (h > ph) if sd > 0 else (l < pl)
                if state["pulled"] and attempt:
                    state["count"] += 1
                    if state["count"] == 2:
                        trig = ph + TICK if sd > 0 else pl - TICK
                        fill = max(o, trig) if sd > 0 else min(o, trig)
                        stop = pl - TICK if sd > 0 else ph + TICK
                        risk = abs(fill - stop)
                        if risk > 0:
                            side = rb._pick(sd, rng)
                            st = stop if side == sd else fill + (fill - stop)
                            tg = fill + side * risk
                            tr = _manage(sym, s, i, side, fill, st, tg, t[i], risk)
                            trades.append(tr)
                            busy_until = t.index(tr["exit_time"]) if tr["exit_time"] in t else len(t)
                        state = None
                        continue
                if (h <= ph) if sd > 0 else (l >= pl):
                    state["pulled"] = True
            # A new trend extreme that closes beyond a sloping 20 EMA (re)arms the count.
            bull_bar, bear_bar = c > ema > pema, c < ema < pema
            if bull_bar and (state is None or state["side"] < 0 or h > state["ext"]):
                state = {"side": 1, "ext": h, "pulled": False, "count": 0}
            elif bear_bar and (state is None or state["side"] > 0 or l < state["ext"]):
                state = {"side": -1, "ext": l, "pulled": False, "count": 0}
    return trades


def ib_breakout(sym, sess_list, rng=None):
    """Initial Balance breakout (Market Profile). IB = 09:30-10:30 high/low.
    First 5-min close outside the IB between 10:30 and 15:00 -> enter at the next
    bar's open in that direction; stop at the opposite IB level; target 1.5x the
    IB range beyond the broken level; flat at 16:00. One trade a day."""
    trades = []
    for s in sess_list:
        b = s.bars
        t = list(b.index)
        ib = b.loc["09:30":"10:25"]
        if len(ib) < 12:
            continue
        hi, lo = float(ib["high"].max()), float(ib["low"].min())
        rng_ = hi - lo
        for i, x in enumerate(t):
            if not ("10:30" <= x < "15:00") or i + 1 >= len(t):
                continue
            c = float(b["close"].iloc[i])
            sig = 1 if c > hi else (-1 if c < lo else 0)
            if sig:
                entry = float(b["open"].iloc[i + 1])
                side = rb._pick(sig, rng)
                if side == sig:
                    stop = lo if sig > 0 else hi
                    target = hi + 1.5 * rng_ if sig > 0 else lo - 1.5 * rng_
                else:                                         # random side: mirrored bracket
                    d_stop, d_tgt = abs(entry - (lo if sig > 0 else hi)), \
                        abs((hi + 1.5 * rng_ if sig > 0 else lo - 1.5 * rng_) - entry)
                    stop, target = entry - side * d_stop, entry + side * d_tgt
                if (entry - stop) * side > 0:
                    trades.append(_manage(sym, s, i + 1, side, entry, stop, target, t[i + 1],
                                          abs(entry - stop)))
                break
    return trades


def rsi2(sym, sess_list, rng=None):
    """Connors & Alvarez RSI(2), intraday on 5-min bars. Long when close > 200-bar
    SMA and RSI(2) < 5; short when close < 200-bar SMA and RSI(2) > 95; enter at
    the next bar's open. Exit (next open) when the close crosses the 5-bar SMA
    the profitable way, or crosses back over the 200-bar SMA. No stop (Connors
    used none). No entries after 15:30; flat at 16:00."""
    ind = _series(sess_list)
    trades = []
    for s in sess_list:
        f = ind[s.day]
        t = list(f.index)
        i = 0
        while i < len(t) - 1:
            c, r = f["close"].iloc[i], f["rsi2"].iloc[i]
            s200 = f["sma200"].iloc[i]
            sig = 0
            if t[i] < LAST_ENTRY and s200 == s200 and r == r:
                sig = 1 if (c > s200 and r < 5) else (-1 if (c < s200 and r > 95) else 0)
            if not sig:
                i += 1
                continue
            side = rb._pick(sig, rng)
            closes, s5, s2 = f["close"], f["sma5"], f["sma200"]

            def exit_rule(j, side=side):
                cj = closes.iloc[j]
                return (cj > s5.iloc[j] or cj < s2.iloc[j]) if side > 0 else \
                    (cj < s5.iloc[j] or cj > s2.iloc[j])
            tr = _manage(sym, s, i + 1, side, float(f["open"].iloc[i + 1]), None, None,
                         t[i + 1], None, exit_rule=exit_rule)
            trades.append(tr)
            i = t.index(tr["exit_time"]) if tr["exit_time"] in t else len(t)
    return trades


ROUND3 = {
    "holy_grail": ("Raschke 'Holy Grail': ADX>30 rising, first pullback to 20 EMA",
                   "Raschke & Connors, Street Smarts (1995)", holy_grail),
    "silver_bullet": ("ICT Silver Bullet: 10-11am sweep of the 9am range, FVG entry",
                      "ICT; mechanical rules from public NQ backtests", silver_bullet),
    "brooks_h2": ("Al Brooks High 2 / Low 2 second entry, 1:1 scalp",
                  "Brooks, Reading Price Charts Bar by Bar (2009) and Trading Price Action",
                  brooks_h2),
    "ib_breakout": ("Initial Balance breakout: first close outside 9:30-10:30 range",
                    "Market Profile (Steidlmayer, Dalton); common mechanical rules", ib_breakout),
    "rsi2": ("Connors RSI(2) mean reversion on 5-min bars, no stop",
             "Connors & Alvarez, Short Term Trading Strategies That Work (2008)", rsi2),
}


# ═════════════════════════════════════════
# ROUND 4 — longer opening ranges (pre-registered 2026-12-27)
# ═════════════════════════════════════════
# The opening-range ladder so far: 5-min ORB (rounds 1-2, edge about the size
# of costs) and the 60-min Initial Balance breakout (round 3). Round 4 fills in
# the 15- and 30-minute ranges, the most common ORB windows in trading
# literature (Crabel, "Day Trading with Short Term Price Patterns and Opening
# Range Breakout", 1990). Every setting is fixed here before running:
#
#   Range       09:30 to 09:45 (orb15) or 09:30 to 10:00 (orb30) high/low
#   Entry       first 5-min close outside the range before 12:00 -> next bar's
#               open; one trade a day (late-morning breaks are where opening
#               momentum is weakest; the same cut-off showed up in the Kalshi
#               BTC breakout test, where breaks late in the hour paid least)
#   Stop        the opposite side of the range
#   Target      2x the entry-to-stop distance (2R); otherwise flat at 16:00
#   Volume      orb15_rvol only: the breakout bar's volume must be at least
#               1.4x the median volume of that same bar over the previous 14
#               sessions (relative volume; the 1.4x matches the Kalshi rule)
#   Tight stop  orb15_mid only: stop at the range midpoint, target 2R, which
#               halves the risk per trade (Builder 25K fails at -$1,000)
#
# Round 1 saw the holdout year for the 5-min ORB, so for these related
# candidates the holdout is supporting evidence, not fully fresh.
# Run with:  python strategy_lab.py --round 4

ORB_LAST_ENTRY = "12:00"
ORB_TARGET_R4 = 2.0
ORB_RVOL = 1.4
ORB_RVOL_DAYS = 14


def orb_range(sym, sess_list, rng=None, minutes=15, rvol=None, mid_stop=False):
    """Opening range breakout on an N-minute range. See the ROUND 4 notes."""
    trades = []
    end = (pd.Timestamp("2000-01-01 09:30") + pd.Timedelta(minutes=minutes)).strftime("%H:%M")
    vol_hist = {}                                    # bar time -> volumes, earlier sessions
    for s in sess_list:
        b = s.bars
        t = list(b.index)
        opening = b.loc[[x for x in t if x < end]]
        if len(opening) >= minutes // 5:
            hi, lo = float(opening["high"].max()), float(opening["low"].min())
            for i, x in enumerate(t):
                if not (end <= x < ORB_LAST_ENTRY) or i + 1 >= len(t):
                    continue
                c = float(b["close"].iloc[i])
                sig = 1 if c > hi else (-1 if c < lo else 0)
                if not sig:
                    continue
                if rvol is not None:
                    past = vol_hist.get(x, [])[-ORB_RVOL_DAYS:]
                    if len(past) < ORB_RVOL_DAYS or \
                            float(b["volume"].iloc[i]) < rvol * statistics.median(past):
                        break                        # first break failed the filter: no trade
                entry = float(b["open"].iloc[i + 1])
                far = lo if sig > 0 else hi
                stop0 = (hi + lo) / 2 if mid_stop else far
                d_stop = (entry - stop0) * sig
                if d_stop <= 0:                      # opened back through the stop
                    break
                side = rb._pick(sig, rng)
                stop = entry - side * d_stop
                target = entry + side * ORB_TARGET_R4 * d_stop
                trades.append(_manage(sym, s, i + 1, side, entry, stop, target, t[i + 1],
                                      d_stop))
                break
        for x in t:
            vol_hist.setdefault(x, []).append(float(b.loc[x, "volume"]))
    return trades


ROUND4 = {
    "orb15": ("15-min ORB: first close outside 9:30-9:45 before noon, stop other side, 2R",
              "Crabel (1990) opening range breakout; fills the gap between 5-min and 60-min",
              lambda sym, ss, rng=None: orb_range(sym, ss, rng, 15)),
    "orb30": ("30-min ORB: first close outside 9:30-10:00 before noon, stop other side, 2R",
              "Crabel (1990); the other common opening-range window",
              lambda sym, ss, rng=None: orb_range(sym, ss, rng, 30)),
    "orb15_rvol": ("15-min ORB, breakout bar volume >= 1.4x its 14-session median",
                   "Breaks with volume behind them (Stocks in Play; the Kalshi BTC rule)",
                   lambda sym, ss, rng=None: orb_range(sym, ss, rng, 15, rvol=ORB_RVOL)),
    "orb15_mid": ("15-min ORB, stop at the range midpoint, 2R",
                  "Half the risk per trade for the Builder 25K -$1,000 limit",
                  lambda sym, ss, rng=None: orb_range(sym, ss, rng, 15, mid_stop=True)),
}
ROUNDS = {2: CANDIDATES, 3: ROUND3, 4: ROUND4}


def stage(trades, lo, hi):
    return [t for t in trades if (lo is None or t["day"] > lo) and (hi is None or t["day"] <= hi)]


def daily(trades):
    if not trades:
        return pd.Series(dtype=float)
    return pd.Series([t["net_pnl"] for t in trades],
                     index=[t["day"] for t in trades]).groupby(level=0).sum()


def evaluate(key, sym_sessions, seeds=CRITERIA["seeds"], primary="MNQ", pool=None):
    """Run one candidate through the stages. Returns a dict with the verdict."""
    label, why, fn = (pool or CANDIDATES)[key]
    ss = sym_sessions[primary]
    trades = fn(primary, ss)
    is_t, val_t, hold_t = stage(trades, None, IS_END), stage(trades, IS_END, VAL_END), \
        stage(trades, VAL_END, None)
    s_is, s_val = rb.stats(is_t), rb.stats(val_t)

    beat = None
    if s_is.get("trades"):
        nets = []
        for seed in range(seeds):
            rt = stage(fn(primary, ss, random.Random(seed)), None, IS_END)
            nets.append(sum(t["net_pnl"] for t in rt))
        beat = sum(n >= s_is["net"] for n in nets)

    fit = backtest.eval_attempts(daily(val_t)) if val_t else None
    checks = {
        "in-sample t >= %.1f" % CRITERIA["is_t_min"]:
            bool(s_is.get("trades")) and s_is["net"] > 0 and s_is["t_stat"] >= CRITERIA["is_t_min"],
        "beats random (<= %d/%d match it)" % (CRITERIA["is_random_max"], seeds):
            beat is not None and beat <= CRITERIA["is_random_max"],
        "validation positive, t >= %.1f" % CRITERIA["val_t_min"]:
            bool(s_val.get("trades")) and s_val["net"] > 0 and s_val["t_stat"] >= CRITERIA["val_t_min"],
        "Builder 25K: passes >= fails (validation)":
            fit is not None and fit["pass"] >= fit["fail"],
    }
    passed = all(checks.values())
    out = {"key": key, "label": label, "why": why, "is": s_is, "val": s_val,
           "random_beat": beat, "fit": fit, "checks": checks, "passed": passed}
    if passed:                                # the holdout is only opened for survivors
        out["hold"] = rb.stats(hold_t)
        out["hold_fit"] = backtest.eval_attempts(daily(hold_t)) if hold_t else None
    other = [s for s in sym_sessions if s != primary]
    out["context"] = {s: rb.stats(fn(s, sym_sessions[s])) for s in other}
    return out


def report(r, seeds):
    print(f"\n── {r['label']}  [{r['key']}]")
    print(f"   why: {r['why']}")
    print(f"   design (to {IS_END}):      {rb._line(r['is'])}")
    if r["random_beat"] is not None:
        print(f"   random direction matched it in {r['random_beat']}/{seeds} runs (design period)")
    print(f"   validation (to {VAL_END}): {rb._line(r['val'])}")
    if r["fit"]:
        f = r["fit"]
        print(f"   Builder 25K evals in validation: pass {f['pass']:.0%}, fail {f['fail']:.0%}")
    for name, ok in r["checks"].items():
        print(f"   [{'PASS' if ok else 'fail'}] {name}")
    if r["passed"]:
        print(f"   HOLDOUT (after {VAL_END}): {rb._line(r['hold'])}")
        if r.get("hold_fit"):
            f = r["hold_fit"]
            print(f"   Builder 25K evals in holdout: pass {f['pass']:.0%}, fail {f['fail']:.0%}")
        ok = r["hold"].get("trades") and r["hold"]["net"] > 0
        print(f"   VERDICT: {'survived the holdout' if ok else 'failed the holdout'}")
        if r["key"] == "dtt_hybrid":
            print("   note: this design was made after round 1 had seen the holdout year, "
                  "so the holdout is supporting evidence, not proof")
        if r["key"] in ROUND4:
            print("   note: round 1 had seen the holdout year for the 5-min ORB, so for this "
                  "related candidate the holdout is supporting evidence, not proof")
    else:
        print("   holdout stays sealed (did not pass design + validation)")
    for sym, s in r["context"].items():
        print(f"   context, {sym} whole period: {rb._line(s)}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-dir", default=backtest.DATA_DIR)
    ap.add_argument("--round", type=int, choices=[2, 3, 4], default=2,
                    help="2 = published-rationale candidates + DTT Hybrid; 3 = popular manual "
                         "setups; 4 = 15- and 30-min opening range breakouts")
    ap.add_argument("--only", nargs="+", choices=list(CANDIDATES) + list(ROUND3) + list(ROUND4))
    ap.add_argument("--seeds", type=int, default=CRITERIA["seeds"])
    args = ap.parse_args(argv)

    hist = backtest.load_history(list(config.INSTRUMENTS), args.data_dir)
    if "MNQ" not in hist:
        raise SystemExit("No MNQ data. Run: python backtest.py --fetch-databento --days 2600")
    sym_sessions = {s: rb.sessions(df) for s, df in hist.items()}
    days = [x.day for x in sym_sessions["MNQ"]]
    print(f"MNQ sessions {days[0]} -> {days[-1]} ({len(days)}) | design to {IS_END}, "
          f"validation to {VAL_END}, holdout after")
    if days[0] > pd.Timestamp("2021-01-01").date():
        print("WARNING: less than three years of design data; results will be weak. "
              "Fetch more history first.")
    pool = ROUNDS[args.round]
    keys = [k for k in (args.only or list(pool)) if k in pool]
    print(f"Round {args.round}: {len(keys)} pre-registered candidates, 1 MNQ each, "
          f"costs included, no tuning.")

    results = [evaluate(k, sym_sessions, args.seeds, pool=pool) for k in keys]
    for r in results:
        report(r, args.seeds)

    survivors = [r for r in results if r["passed"] and r["hold"].get("trades") and r["hold"]["net"] > 0]
    print("\n── summary")
    for r in results:
        tag = "WINNER" if r in survivors else ("passed design+validation, failed holdout"
                                               if r["passed"] else "rejected")
        print(f"   {r['key']:11s} {tag}")
    if not survivors:
        print("   No candidate met every pre-registered condition.")


if __name__ == "__main__":
    main()
