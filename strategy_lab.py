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


def stage(trades, lo, hi):
    return [t for t in trades if (lo is None or t["day"] > lo) and (hi is None or t["day"] <= hi)]


def daily(trades):
    if not trades:
        return pd.Series(dtype=float)
    return pd.Series([t["net_pnl"] for t in trades],
                     index=[t["day"] for t in trades]).groupby(level=0).sum()


def evaluate(key, sym_sessions, seeds=CRITERIA["seeds"], primary="MNQ"):
    """Run one candidate through the stages. Returns a dict with the verdict."""
    label, why, fn = CANDIDATES[key]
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
    else:
        print("   holdout stays sealed (did not pass design + validation)")
    for sym, s in r["context"].items():
        print(f"   context, {sym} whole period: {rb._line(s)}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-dir", default=backtest.DATA_DIR)
    ap.add_argument("--only", nargs="+", choices=list(CANDIDATES))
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
    keys = args.only or list(CANDIDATES)
    print(f"{len(keys)} pre-registered candidates, 1 MNQ each, costs included, no tuning.")

    results = [evaluate(k, sym_sessions, args.seeds) for k in keys]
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
