"""
research_backtest.py — five published intraday strategies on the same year of
MNQ/MES data, coded as published (no parameter tuning).

    1. noise_area    Zarattini, Aziz & Barbon (2024), "Beat the Market: An
                     Effective Intraday Momentum Strategy for S&P500 ETF (SPY)",
                     SSRN 4824172. Noise-area breakout, VWAP trailing stop.
    2. rest_of_day   Baltussen, Da, Lammers & Martens (2021), "Hedging demand
                     and market intraday momentum", JFE. Sign of the return from
                     the previous close to 15:30 -> position 15:30-16:00.
    3. first_half    Gao, Han, Li & Zhou (2018), "Market intraday momentum",
                     JFE. Sign of the return from the previous close to 10:00
                     -> position 15:30-16:00.
    4. orb5          Zarattini & Aziz (2023), "Can Day Trading Really Be
                     Profitable?", SSRN 4416622. Direction of the first 5-min
                     candle, stop at its other end, 10R target, else exit 16:00.
    5. vwap_trend    Zarattini & Aziz (2023), "VWAP: The Holy Grail for Day
                     Trading Systems", SSRN 4631351. Long above session VWAP,
                     short below, flat at the close. The paper uses 1-min bars;
                     this runs on 5-min closes (fewer flips, lower costs).

Every strategy trades 1 contract of MNQ and of MES independently, regular
hours only (09:30-16:00 ET), flat by 16:00 — inside MFFU's 16:10 rule.
Costs: 1 tick slippage on entries and market exits, 2 ticks on stops, none on
targets, $0.74 commission per side (simulator.py). Where a 5-min bar touches
both a stop and a target, the stop is assumed first.

Each strategy is also run with a random direction on every entry (20 seeds by
default): a real edge should beat that. Results are split into the first ~8
months and the last ~4 so one lucky stretch can't carry the year.

Run on the VPS after `backtest.py --fetch-databento`:

    python research_backtest.py
    python research_backtest.py --only orb5 noise_area --random 50
"""

import argparse
import os
import random
import statistics
from dataclasses import dataclass

import pandas as pd

import backtest
import config
import simulator
import strategy

ET = strategy.ET
RTH_BARS = 78                      # 09:30 .. 15:55 five-minute bar starts
MIN_BARS = 75                      # skip early-close / gappy sessions


# ─────────────────────────────────────────
# Sessions
# ─────────────────────────────────────────

@dataclass
class Session:
    day: object                    # ET date
    bars: pd.DataFrame             # RTH 5-min bars, index = "HH:MM" bar start (ET)
    prev_close: float | None       # previous session's 16:00 close
    vwap: pd.Series                # session VWAP at each bar's close
    overnight_range: float | None = None   # Globex high-low from 18:00 ET to the 09:30 open
    pre_open: tuple | None = None          # (high, low) of the 09:00-09:25 bars, if any

    @property
    def open(self):
        return float(self.bars["open"].iloc[0])

    def close_at(self, hhmm_end):
        """Close of the bar that ENDS at hhmm_end (i.e. starts 5 min earlier)."""
        start = (pd.Timestamp(f"2000-01-01 {hhmm_end}") - pd.Timedelta(minutes=5)).strftime("%H:%M")
        return float(self.bars.loc[start, "close"]) if start in self.bars.index else None

    def open_at(self, hhmm):
        return float(self.bars.loc[hhmm, "open"]) if hhmm in self.bars.index else None


def sessions(df5):
    """Split 5-min bars (naive UTC index) into complete RTH sessions."""
    df5 = backtest._naive_utc(df5)
    et = df5.index.tz_localize("UTC").tz_convert(ET)
    hhmm = et.strftime("%H:%M")
    rth = (hhmm >= "09:30") & (hhmm < "16:00") & (et.weekday < 5)
    # Overnight session for each trading day: 18:00 ET the evening before -> 09:25 bar.
    on = (hhmm < "09:30") | (hhmm >= "18:00")
    on_day = (et + pd.to_timedelta((et.hour >= 18).astype(int), unit="D")).date
    on_df = df5[on].assign(day=on_day[on])
    on_rng = (on_df.groupby("day")["high"].max() - on_df.groupby("day")["low"].min()).to_dict()
    pre = (hhmm >= "09:00") & (hhmm < "09:30")
    pre_df = df5[pre].assign(day=et[pre].date)
    pre_hl = {d: (float(g["high"].max()), float(g["low"].min())) for d, g in pre_df.groupby("day")}
    df = df5[rth].copy()
    df["hhmm"] = hhmm[rth]
    df["day"] = et[rth].date
    out, prev_close = [], None
    for day, g in df.groupby("day", sort=True):
        g = g.set_index("hhmm")[["open", "high", "low", "close", "volume"]]
        g = g[~g.index.duplicated(keep="last")]
        complete = len(g) >= MIN_BARS and "09:30" in g.index and "15:55" in g.index
        if complete:
            typical = (g["high"] + g["low"] + g["close"]) / 3
            vwap = (typical * g["volume"]).cumsum() / g["volume"].cumsum().where(lambda v: v > 0)
            out.append(Session(day, g, prev_close, vwap, on_rng.get(day), pre_hl.get(day)))
        prev_close = float(g["close"].iloc[-1])
    return out


# ─────────────────────────────────────────
# Trade bookkeeping
# ─────────────────────────────────────────

def _pick(side, rng):
    """The strategy's side, or a random one for the benchmark."""
    return rng.choice((1, -1)) if rng is not None else side


def _trade(sym, day, side, entry_t, entry_raw, exit_t, exit_raw, reason, risk_pts=None,
           limit_entry=False):
    """limit_entry: a resting limit order fills at its price (no entry slippage)."""
    direction = "Buy" if side > 0 else "Sell"
    entry = round(entry_raw, 2) if limit_entry else simulator.entry_fill(sym, direction, entry_raw)
    exit_ = simulator.exit_fill(sym, direction, reason, exit_raw)
    pv = config.CONTRACT_SPECS.get(sym, 2.0)
    net = (exit_ - entry) * side * pv - simulator.round_trip_commission(sym, 1)
    return {"symbol": sym, "day": day, "side": direction, "entry_time": entry_t,
            "exit_time": exit_t, "entry": entry, "exit": exit_, "reason": reason,
            "net_pnl": round(net, 2),
            "r": round(net / (risk_pts * pv), 3) if risk_pts else None}


def _walk_bracket(sess, start_hhmm, side, stop, target):
    """First bar from start_hhmm that hits the stop/target (pessimistic), else
    the 16:00 close. Returns (exit_time, raw_price, reason)."""
    direction = "Buy" if side > 0 else "Sell"
    for t, b in sess.bars.loc[start_hhmm:].iterrows():
        hit = simulator.resolve_bar(direction, stop, target,
                                    float(b["open"]), float(b["high"]), float(b["low"]))
        if hit:
            return t, hit[1], hit[0]
    return "16:00", float(sess.bars["close"].iloc[-1]), "close"


# ─────────────────────────────────────────
# 1. Noise-area intraday momentum (Zarattini, Aziz & Barbon 2024)
# ─────────────────────────────────────────

CHECKS = [f"{h:02d}:{m:02d}" for h in range(10, 16) for m in (0, 30)]   # 10:00 .. 15:30
LOOKBACK = 14


def noise_area(sym, sess_list, rng=None, delay_after_run=False, vol_gate=False):
    """sigma(HH:MM) = mean |close(HH:MM)/open - 1| over the previous 14 sessions.
    Upper = max(open, prev close)*(1+sigma), lower = min(...)*(1-sigma).
    At each HH:00/HH:30 from 10:00 to 15:30, on the close of the bar ending
    then: above upper -> long, below lower -> short; a long exits below
    max(upper, VWAP), a short above min(lower, VWAP). Fills at the next bar's
    open; flat at 16:00.

    Options (off = as published; used by strategy_lab.py):
      delay_after_run  if the bar that triggered an entry already moved in the
                       trade's direction, enter one bar later (short-horizon
                       mean reversion as an execution overlay, Zarattini &
                       Pagani 2026).
      vol_gate         trade only when the mean daily range of the last 14
                       sessions is at or above its median over the last 252."""
    trades = []
    moves = {t: [] for t in CHECKS}                      # rolling |move| per check time
    ranges = []                                          # daily (high-low)/open, for vol_gate
    for s in sess_list:
        o, pc = s.open, s.prev_close
        gate_ok = True
        if vol_gate:
            gate_ok = (len(ranges) >= 252 and
                       statistics.mean(ranges[-14:]) >= statistics.median(ranges[-252:]))
        sigma = {t: statistics.mean(moves[t][-LOOKBACK:]) for t in CHECKS
                 if len(moves[t]) >= LOOKBACK}
        sig, side, entry = 0, 0, None      # strategy's position; traded side (random in benchmark)
        if gate_ok and pc is not None and len(sigma) == len(CHECKS):
            for t in CHECKS:
                c, fill = s.close_at(t), s.open_at(t)
                if c is None or fill is None:
                    continue
                ub, lb = max(o, pc) * (1 + sigma[t]), min(o, pc) * (1 - sigma[t])
                end_bar = (pd.Timestamp(f"2000-01-01 {t}") - pd.Timedelta(minutes=5)).strftime("%H:%M")
                vw = float(s.vwap.get(end_bar, float("nan")))
                if c > ub:
                    want = 1
                elif c < lb:
                    want = -1
                elif sig == 1 and c < max(ub, vw):
                    want = 0                                  # long trailing stop
                elif sig == -1 and c > min(lb, vw):
                    want = 0                                  # short trailing stop
                else:
                    want = sig
                if want != sig:
                    if sig != 0:
                        trades.append(_trade(sym, s.day, side, entry[0], entry[1], t, fill,
                                             "reverse" if want else "trail"))
                    sig = want
                    if sig != 0:
                        et_, efill = t, fill
                        if delay_after_run:
                            sb = s.bars.loc[end_bar] if end_bar in s.bars.index else None
                            nxt = (pd.Timestamp(f"2000-01-01 {t}") + pd.Timedelta(minutes=5)).strftime("%H:%M")
                            if sb is not None and (float(sb["close"]) - float(sb["open"])) * sig > 0 \
                                    and nxt in s.bars.index and nxt < "16:00":
                                et_, efill = nxt, float(s.bars.loc[nxt, "open"])
                        side, entry = _pick(sig, rng), (et_, efill)
            if sig != 0:
                trades.append(_trade(sym, s.day, side, entry[0], entry[1], "16:00",
                                     float(s.bars["close"].iloc[-1]), "close"))
        ranges.append((float(s.bars["high"].max()) - float(s.bars["low"].min())) / o)
        for t in CHECKS:                                 # today's moves feed tomorrow's sigma
            c = s.close_at(t)
            if c is not None:
                moves[t].append(abs(c / o - 1))
    return trades


# ─────────────────────────────────────────
# 2 & 3. Market intraday momentum (Baltussen et al. 2021; Gao et al. 2018)
# ─────────────────────────────────────────

def _last_half_hour(sym, sess_list, signal_end, rng):
    trades = []
    for s in sess_list:
        if s.prev_close is None:
            continue
        c = s.close_at(signal_end)
        entry = s.open_at("15:30")
        if c is None or entry is None or c == s.prev_close:
            continue
        side = _pick(1 if c > s.prev_close else -1, rng)
        trades.append(_trade(sym, s.day, side, "15:30", entry, "16:00",
                             float(s.bars["close"].iloc[-1]), "close"))
    return trades


def rest_of_day(sym, sess_list, rng=None):
    """Return from the previous 16:00 close to 15:30 -> same-sign position 15:30-16:00."""
    return _last_half_hour(sym, sess_list, "15:30", rng)


def first_half(sym, sess_list, rng=None):
    """Return from the previous 16:00 close to 10:00 -> same-sign position 15:30-16:00."""
    return _last_half_hour(sym, sess_list, "10:00", rng)


# ─────────────────────────────────────────
# 4. 5-minute opening range breakout (Zarattini & Aziz 2023)
# ─────────────────────────────────────────

ORB_TARGET_R = 10


def orb5(sym, sess_list, rng=None, rvol_min=None, wide_overnight=False):
    """First 5-min candle up -> long at the 09:35 open, down -> short, doji ->
    no trade. Stop at the candle's low (long) / high (short); target 10x the
    entry-to-stop distance; otherwise exit at 16:00.

    Options (off = as published; used by strategy_lab.py):
      rvol_min         trade only if the first 5-min bar's volume is at least
                       rvol_min x its average over the previous 14 sessions
                       ("in play", Zarattini, Barbon & Aziz 2024).
      wide_overnight   trade only if the overnight range is at least its
                       average over the previous 14 sessions (expected wide day)."""
    trades = []
    first_vols, on_ranges = [], []
    for s in sess_list:
        first = s.bars.iloc[0]
        fv, onr = float(first["volume"]), s.overnight_range
        skip = False
        if rvol_min is not None:
            skip = len(first_vols) < 14 or fv < rvol_min * statistics.mean(first_vols[-14:])
        if wide_overnight and not skip:
            past = [r for r in on_ranges[-14:] if r is not None]
            skip = onr is None or len(past) < 14 or onr < statistics.mean(past)
        first_vols.append(fv)
        on_ranges.append(onr)
        if skip:
            continue
        entry = s.open_at("09:35")
        if entry is None or first["close"] == first["open"]:
            continue
        side = _pick(1 if first["close"] > first["open"] else -1, rng)
        stop = float(first["low"]) if side > 0 else float(first["high"])
        risk = (entry - stop) * side
        if risk <= 0:                                    # opened beyond the stop
            continue
        target = entry + side * ORB_TARGET_R * risk
        t, px, reason = _walk_bracket(s, "09:35", side, stop, target)
        trades.append(_trade(sym, s.day, side, "09:35", entry, t, px, reason, risk))
    return trades


# ─────────────────────────────────────────
# 5. VWAP trend (Zarattini & Aziz 2023)
# ─────────────────────────────────────────

def vwap_trend(sym, sess_list, rng=None):
    """From the first bar's close: long above session VWAP, short below. Flip
    at the next bar's open when a 5-min bar closes on the other side; flat at
    16:00. With rng, each stretch between flips gets a random side (adjacent
    same-side stretches merge, so the benchmark doesn't pay extra costs)."""
    trades = []
    for s in sess_list:
        idx = list(s.bars.index)
        segs = []                                        # [side, entry_t, entry_px]
        for i, t in enumerate(idx[:-1]):
            c, v = float(s.bars.loc[t, "close"]), float(s.vwap.get(t, float("nan")))
            if v != v or c == v:
                continue
            side = 1 if c > v else -1
            if not segs or segs[-1][0] != side:
                nxt = idx[i + 1]
                segs.append([side, nxt, float(s.bars.loc[nxt, "open"])])
        if rng is not None:
            merged = []
            for seg in segs:
                seg = [_pick(seg[0], rng), seg[1], seg[2]]
                if not merged or merged[-1][0] != seg[0]:
                    merged.append(seg)
            segs = merged
        for k, (side, t, px) in enumerate(segs):
            if k + 1 < len(segs):
                xt, xpx, why = segs[k + 1][1], segs[k + 1][2], "flip"
            else:
                xt, xpx, why = "16:00", float(s.bars["close"].iloc[-1]), "close"
            trades.append(_trade(sym, s.day, side, t, px, xt, xpx, why))
    return trades


STRATEGIES = {
    "noise_area": ("Noise-area intraday momentum (Zarattini, Aziz & Barbon 2024)", noise_area),
    "rest_of_day": ("Rest-of-day momentum, last 30 min (Baltussen et al. 2021, JFE)", rest_of_day),
    "first_half": ("First-half-hour momentum, last 30 min (Gao et al. 2018, JFE)", first_half),
    "orb5": ("5-min opening range breakout, 10R (Zarattini & Aziz 2023)", orb5),
    "vwap_trend": ("VWAP trend, 5-min closes (Zarattini & Aziz 2023)", vwap_trend),
}


# ─────────────────────────────────────────
# Metrics
# ─────────────────────────────────────────

def stats(trades):
    if not trades:
        return {"trades": 0}
    pnl = [t["net_pnl"] for t in trades]
    daily = pd.Series(pnl, index=[t["day"] for t in trades]).groupby(level=0).sum()
    equity = daily.cumsum()
    wins = [p for p in pnl if p > 0]
    losses = [-p for p in pnl if p <= 0]
    sd = daily.std(ddof=1) if len(daily) > 1 else 0.0
    rs = [t["r"] for t in trades if t["r"] is not None]
    return {
        "trades": len(pnl), "days": len(daily), "net": float(sum(pnl)),
        "win_rate": len(wins) / len(pnl),
        "per_trade": statistics.mean(pnl),
        "per_day": float(daily.mean()),
        "t_stat": float(daily.mean() / sd * len(daily) ** 0.5) if sd else 0.0,
        "profit_factor": (sum(wins) / sum(losses)) if losses and sum(losses) else float("inf"),
        "max_dd": float((equity - equity.cummax().clip(lower=0)).min()),
        "worst_day": float(daily.min()), "best_day": float(daily.max()),
        "avg_r": statistics.mean(rs) if rs else None,
        "eval": backtest.eval_attempts(daily),
    }


def split_stats(trades, split_day):
    a = [t for t in trades if t["day"] < split_day]
    b = [t for t in trades if t["day"] >= split_day]
    return stats(a), stats(b)


def random_runs(fn, sym_sessions, seeds):
    nets = []
    for seed in range(seeds):
        rng = random.Random(seed)
        trades = [t for sym, ss in sym_sessions.items() for t in fn(sym, ss, rng)]
        nets.append(sum(t["net_pnl"] for t in trades))
    return nets


def _line(s):
    if not s.get("trades"):
        return "no trades"
    r = f" | avg {s['avg_r']:+.3f}R" if s["avg_r"] is not None else ""
    return (f"{s['trades']} trades over {s['days']} days | win {s['win_rate']:.0%} | "
            f"net ${s['net']:+,.2f} | ${s['per_trade']:+.2f}/trade, ${s['per_day']:+.2f}/day "
            f"(t {s['t_stat']:+.2f}){r} | PF {s['profit_factor']:.2f} | "
            f"max DD ${s['max_dd']:,.0f}")


# ─────────────────────────────────────────
# CLI
# ─────────────────────────────────────────

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-dir", default=backtest.DATA_DIR)
    ap.add_argument("--only", nargs="+", choices=list(STRATEGIES), help="run a subset")
    ap.add_argument("--random", type=int, default=20, metavar="N", help="random-direction seeds")
    ap.add_argument("--split-months", type=int, default=8,
                    help="first N months vs the rest (default 8)")
    args = ap.parse_args(argv)

    symbols = list(config.INSTRUMENTS)
    hist = backtest.load_history(symbols, args.data_dir)
    missing = [s for s in symbols if s not in hist]
    if missing:
        raise SystemExit(f"No data for {missing}. Run backtest.py --fetch-databento first.")
    sym_sessions = {s: sessions(df) for s, df in hist.items()}
    all_days = sorted({x.day for ss in sym_sessions.values() for x in ss})
    split_day = (pd.Timestamp(all_days[0]) + pd.DateOffset(months=args.split_months)).date()
    print(f"Sessions: {all_days[0]} -> {all_days[-1]} | "
          + ", ".join(f"{s} {len(ss)}" for s, ss in sym_sessions.items())
          + f" | split at {split_day}")
    print("1 contract per symbol, regular hours, flat by 16:00, slippage + commission, "
          "published rules (no tuning).")

    rows = []
    for key in (args.only or list(STRATEGIES)):
        label, fn = STRATEGIES[key]
        per_sym = {s: fn(s, ss) for s, ss in sym_sessions.items()}
        trades = [t for ts in per_sym.values() for t in ts]
        s = stats(trades)
        first, last = split_stats(trades, split_day)
        print(f"\n── {label}")
        print(f"   both:  {_line(s)}")
        for sym, ts in per_sym.items():
            print(f"   {sym}:   {_line(stats(ts))}")
        print(f"   first {args.split_months} months: {_line(first)}")
        print(f"   after {split_day}: {_line(last)}")
        if s.get("trades"):
            e = s["eval"]
            print(f"   Builder 25K evals started each day (both symbols): pass {e['pass']:.0%}, "
                  f"fail {e['fail']:.0%}, unresolved {e['unresolved']:.0%}"
                  + (f", median {e['median_days_to_pass']} days to pass"
                     if e["median_days_to_pass"] else ""))
            if args.random:
                nets = random_runs(fn, sym_sessions, args.random)
                beat = sum(n >= s["net"] for n in nets)
                print(f"   random direction ({len(nets)} runs): avg ${statistics.mean(nets):+,.2f} "
                      f"(range ${min(nets):+,.0f} to ${max(nets):+,.0f}); "
                      f"random did as well or better in {beat}/{len(nets)}")
            pd.DataFrame(trades).to_csv(os.path.join(args.data_dir, f"research_{key}.csv"), index=False)
        rows.append((key, s))

    print("\n── ranking by net P&L (both symbols, 1 contract each)")
    for key, s in sorted(rows, key=lambda r: -(r[1].get("net") or -1e18)):
        if s.get("trades"):
            print(f"   {key:12s} net ${s['net']:+9,.2f} | t {s['t_stat']:+.2f} | max DD ${s['max_dd']:,.0f}")
        else:
            print(f"   {key:12s} no trades")
    print(f"\nTrade lists saved to {args.data_dir}/research_*.csv")


if __name__ == "__main__":
    main()
