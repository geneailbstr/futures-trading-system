"""
backtest.py — replay the live strategy on real 5-minute MNQ/MES history.

Every rule the live bot applies is replayed bar by bar: entry windows, the
opening-range wait, Friday cutoff, strategy.generate_signal(), MNQ/MES
agreement, the 30-minute cooldown, one position per symbol, the daily
guardrails, the safety gate's worst-case stop-risk budget and the 1-contract
cap. Exits use simulator.resolve_bar(), the same pessimistic rules as the
observe-mode simulator (stop and target in one bar = stop; gaps fill at the
open), plus slippage and commission.

Not modelled: the economic-calendar news blackout (no historical calendar)
and sentiment (off). Results are a research tool, not a forecast.

Run on the VPS (the tastytrade credentials live there):

    python backtest.py --fetch --days 60     # pull history into backtest_data/
    python backtest.py --fetch-databento --days 365   # longer history (Databento credits)
    python backtest.py                       # current settings on cached data
    python backtest.py --compare             # current vs variants + random benchmark
    python backtest.py --set PROFIT_TARGET_1=2.0 --exit vwap_trail
"""

import argparse
import ast
import contextlib
import os
import random
import statistics
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import pandas as pd

import config
import safety
import simulator
import strategy

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backtest_data")
BAR = pd.Timedelta(minutes=5)
WINDOW_5 = 100          # bars the live bot requests (bot.trading_loop)
WINDOW_15 = 50
ET = strategy.ET

# Builder 25K evaluation (MFFU): $1,500 target, $1,000 end-of-day max loss.
# The MLL is modelled as trailing the best end-of-day balance until it
# reaches the starting balance — the stricter reading.
EVAL_TARGET = 1500.0
EVAL_MLL = 1000.0


# ─────────────────────────────────────────
# Data
# ─────────────────────────────────────────

def fetch_history(symbols, days, data_dir=DATA_DIR, timeout=120):
    """Pull 5-min candles for the current front-month contracts from
    tastytrade DXLink and cache them as CSV. Returns {symbol: DataFrame}."""
    import asyncio
    import tt_marketdata as tt

    resolved = {s: tt._resolve_front_month(s) for s in symbols}
    token, url = tt._get_quote_token()
    print(f"Fetching {days} days of 5-min bars for {resolved} (up to {timeout}s)...")
    raw = asyncio.run(tt._stream(token, url, resolved, "5m", days * 24,
                                 count=10_000_000, timeout=timeout))
    os.makedirs(data_dir, exist_ok=True)
    out = {}
    for sym in symbols:
        df = tt._to_df(raw.get(sym, {}), 10_000_000, interval_seconds=300)
        if df is None or df.empty:
            print(f"   {sym}: no bars returned")
            continue
        df.to_csv(os.path.join(data_dir, f"{sym}_5min.csv"))
        out[sym] = df
        print(f"   {sym} ({resolved[sym]}): {len(df)} bars, "
              f"{df.index[0]} -> {df.index[-1]} UTC")
    return out


DATABENTO_DATASET = "GLBX.MDP3"
# ".v.0" = continuous front contract chosen by volume, so the series follows the
# contract people actually trade and rolls when volume moves (no back-adjustment:
# expect a price jump on roll days, about four times a year).
DATABENTO_SYMBOLS = {"MNQ": "MNQ.v.0", "MES": "MES.v.0"}


def minute_to_5min(df1):
    """1-minute bars -> 5-minute bars. Minutes with no trades simply have no
    1-min bar; a 5-min bucket is kept if any minute in it traded."""
    g = df1.resample("5min", label="left", closed="left")
    out = g.agg({"open": "first", "high": "max", "low": "min",
                 "close": "last", "volume": "sum"})
    return out[g.size() > 0].dropna()


def fetch_databento(symbols, days, data_dir=DATA_DIR, max_cost=5.0, yes=False, client=None):
    """Pull 1-min CME bars from Databento Historical, build 5-min bars, cache as
    CSV. Quotes the price first (free) and stops above `max_cost` unless `yes`."""
    if client is None:
        key = getattr(config, "DATABENTO_API_KEY", None)
        if not key:
            raise SystemExit("DATABENTO_API_KEY is not set in .env")
        try:
            import databento as db
        except ImportError:
            raise SystemExit("databento isn't installed: /root/botenv/bin/pip install databento==0.80.0")
        client = db.Historical(key)

    avail_end = pd.Timestamp(client.metadata.get_dataset_range(dataset=DATABENTO_DATASET)["end"])
    end = min(avail_end.tz_convert("UTC") if avail_end.tzinfo else avail_end.tz_localize("UTC"),
              pd.Timestamp.now(tz="UTC")).floor("D")
    start = end - pd.Timedelta(days=days)
    query = dict(dataset=DATABENTO_DATASET, schema="ohlcv-1m", stype_in="continuous",
                 start=start.strftime("%Y-%m-%d"), end=end.strftime("%Y-%m-%d"))
    db_syms = [DATABENTO_SYMBOLS.get(s, f"{s}.v.0") for s in symbols]

    cost = float(client.metadata.get_cost(symbols=db_syms, **query))
    print(f"Databento quote: {', '.join(db_syms)} 1-min bars {query['start']} -> "
          f"{query['end']}: ${cost:.2f}")
    if cost > max_cost and not yes:
        raise SystemExit(f"That's above the ${max_cost:.2f} cap. Re-run with --yes to "
                         f"download, or ask for fewer --days.")

    os.makedirs(data_dir, exist_ok=True)
    # Download a year at a time: seven years of 1-minute bars in one frame is
    # more than a small VPS's memory comfortably holds.
    windows, a = [], start
    while a < end:
        b = min(a + pd.Timedelta(days=366), end)
        windows.append((a.strftime("%Y-%m-%d"), b.strftime("%Y-%m-%d")))
        a = b
    out = {}
    for sym, db_sym in zip(symbols, db_syms):
        parts = []
        for w_start, w_end in windows:
            df1 = client.timeseries.get_range(
                symbols=[db_sym], **{**query, "start": w_start, "end": w_end}).to_df()
            if df1 is None or df1.empty:
                continue
            df1 = _naive_utc(df1[["open", "high", "low", "close", "volume"]].astype(float))
            parts.append(minute_to_5min(df1))
        if not parts:
            print(f"   {sym}: no bars returned")
            continue
        df5 = pd.concat(parts).sort_index()
        df5 = df5[~df5.index.duplicated(keep="last")]
        df5.index.name = "timestamp"
        df5.to_csv(os.path.join(data_dir, f"{sym}_5min.csv"))
        out[sym] = df5
        print(f"   {sym} ({db_sym}): {len(df5)} five-minute bars, "
              f"{df5.index[0]} -> {df5.index[-1]} UTC")
    return out


def load_history(symbols, data_dir=DATA_DIR):
    out = {}
    for sym in symbols:
        path = os.path.join(data_dir, f"{sym}_5min.csv")
        if os.path.exists(path):
            out[sym] = pd.read_csv(path, index_col="timestamp", parse_dates=True).sort_index()
    return out


def _naive_utc(df):
    idx = pd.DatetimeIndex(df.index)
    if idx.tz is not None:
        idx = idx.tz_convert("UTC").tz_localize(None)
    return df.set_axis(idx).sort_index()


def resample_complete(df5, minutes):
    """Higher-timeframe bars from COMPLETE 5-min buckets only (as tv_feed does)."""
    g = df5.resample(f"{minutes}min", label="left", closed="left")
    out = g.agg({"open": "first", "high": "max", "low": "min",
                 "close": "last", "volume": "sum"})
    return out[g.size() == minutes // 5].dropna()


def globex_day(et_index):
    return (et_index + pd.to_timedelta((et_index.hour >= 18).astype(int), unit="D")).date


@dataclass
class Market:
    """One symbol's history, prepared once."""
    df5: pd.DataFrame
    df15: pd.DataFrame
    et_close: pd.DatetimeIndex          # ET close time of each 5-min bar
    end15: pd.DatetimeIndex             # UTC end time of each 15-min bar
    prev_levels: dict                   # globex day -> (prev high, prev low)
    vwap: pd.Series                     # full-history session VWAP (for trailing exits)

    @classmethod
    def build(cls, df5):
        df5 = _naive_utc(df5)
        df5 = df5[~df5.index.duplicated(keep="last")]
        df15 = resample_complete(df5, 15)
        close_utc = (df5.index + BAR).tz_localize("UTC")
        et_close = close_utc.tz_convert(ET)
        days = globex_day(df5.index.tz_localize("UTC").tz_convert(ET))
        hl = df5.groupby(days).agg(high=("high", "max"), low=("low", "min"))
        prev = {}
        keys = list(hl.index)
        for i, d in enumerate(keys):
            prev[d] = ((float(hl.iloc[i - 1]["high"]), float(hl.iloc[i - 1]["low"]))
                       if i > 0 else (None, None))
        return cls(df5, df15, et_close, df15.index + pd.Timedelta(minutes=15),
                   prev, strategy.session_vwap(df5))


# ─────────────────────────────────────────
# Settings overrides
# ─────────────────────────────────────────

@contextlib.contextmanager
def overrides(values):
    old = {k: getattr(config, k) for k in values}
    try:
        for k, v in values.items():
            setattr(config, k, v)
        yield
    finally:
        for k, v in old.items():
            setattr(config, k, v)


def parse_sets(items):
    out = {}
    for item in items or []:
        key, _, raw = item.partition("=")
        key = key.strip()
        if not hasattr(config, key):
            raise SystemExit(f"--set: config has no setting named {key}")
        try:
            out[key] = ast.literal_eval(raw)
        except (ValueError, SyntaxError):
            out[key] = raw
    return out


# ─────────────────────────────────────────
# Phase 1: signals (the expensive part)
# ─────────────────────────────────────────

def _eligible(et_close):
    """Same time gates as bot.trading_loop, applied at a bar's close."""
    hhmm = et_close.strftime("%H:%M")
    h, m = config.MORNING_START.split(":")          # same arithmetic as bot.py
    or_end = f"{h}:{int(m) + config.OPENING_RANGE_MINUTES:02d}"
    if et_close.weekday() >= 5:
        return False
    if not strategy.in_trading_window(et_close):
        return False
    if strategy.past_friday_cutoff(et_close):
        return False
    if config.MORNING_START <= hhmm < or_end:
        return False
    return hhmm < config.FORCE_CLOSE_TIME


def generate_events(markets, progress=True):
    """Every signal the strategy would have produced, keyed by bar close (UTC)."""
    events = {}
    for sym, m in markets.items():
        n = len(m.df5)
        for i in range(n):
            if progress and i and i % 5000 == 0:
                print(f"   {sym}: {i}/{n} bars scanned", file=sys.stderr, flush=True)
            et = m.et_close[i]
            if not _eligible(et):
                continue
            lo = max(0, i - WINDOW_5 + 1)
            df5 = m.df5.iloc[lo:i + 1]
            if len(df5) < 30:
                continue
            close_utc = m.df5.index[i] + BAR
            j = m.end15.searchsorted(close_utc, side="right")
            df15 = m.df15.iloc[max(0, j - WINDOW_15):j]
            if len(df15) < 30:
                continue
            day = globex_day(pd.DatetimeIndex([et]))[0]
            ph, pl = m.prev_levels.get(day, (None, None))
            sig = strategy.generate_signal(df5.copy(), df15.copy(), sym, ph, pl, verbose=False)
            if sig:
                events.setdefault(close_utc, {})[sym] = sig
    return events


# ─────────────────────────────────────────
# Phase 2: execution (cheap; reruns per variant / random seed)
# ─────────────────────────────────────────

@dataclass
class Position:
    symbol: str
    direction: str
    signal_price: float
    fill: float
    stop: float
    target: float | None
    qty: int
    entry_after: pd.Timestamp
    opened: pd.Timestamp
    risk_dollars: float


@dataclass
class Result:
    trades: list = field(default_factory=list)
    blocked: dict = field(default_factory=dict)

    def block(self, why):
        self.blocked[why] = self.blocked.get(why, 0) + 1


def _to_side(sig, side):
    """Random-direction benchmark: same entry, risk and R multiple, given side."""
    if side == sig["direction"]:
        return sig
    e, r = sig["entry"], sig["risk"]
    sign = 1 if side == "Buy" else -1
    return {**sig, "direction": side, "stop": e - sign * r,
            "target1": e + sign * r * config.PROFIT_TARGET_1}


def execute(markets, events, exit_mode="target", rng=None):
    res = Result()
    settings = safety.SafetySettings.from_config(config)
    ledger = safety.RiskLedger(settings)
    open_pos = {}
    last_entry = {}
    day = None
    day_pnl = trades_today = losses_row = 0
    day_risk = 0.0
    times = sorted(set().union(*[set(m.df5.index) for m in markets.values()]))
    rows = {s: m.df5 for s, m in markets.items()}

    def close(pos, raw, reason, when):
        nonlocal day_pnl, losses_row
        exit_px = simulator.exit_fill(pos.symbol, pos.direction, reason, raw)
        pv = config.CONTRACT_SPECS.get(pos.symbol, 2.0)
        sign = 1 if pos.direction == "Buy" else -1
        net = ((exit_px - pos.fill) * sign * pv * pos.qty
               - simulator.round_trip_commission(pos.symbol, pos.qty))
        res.trades.append({
            "symbol": pos.symbol, "direction": pos.direction,
            "opened_utc": pos.opened, "closed_utc": when,
            "day": when.tz_localize("UTC").tz_convert(ET).date(),
            "entry": pos.fill, "stop": pos.stop, "exit": exit_px, "reason": reason,
            "qty": pos.qty, "net_pnl": round(net, 2),
            "r": round(net / pos.risk_dollars, 3) if pos.risk_dollars else 0.0,
        })
        day_pnl += net
        losses_row = losses_row + 1 if net <= 0 else 0
        del open_pos[pos.symbol]

    for ts in times:
        close_utc = ts + BAR
        et = close_utc.tz_localize("UTC").tz_convert(ET)
        if et.date() != day:
            day, day_pnl, trades_today, losses_row, day_risk = et.date(), 0.0, 0, 0, 0.0

        # 1. exits on this bar
        for sym in list(open_pos):
            df = rows[sym]
            if ts not in df.index:
                continue
            pos = open_pos[sym]
            if ts < pos.entry_after:
                continue
            b = df.loc[ts]
            hit = simulator.resolve_bar(pos.direction, pos.stop, pos.target,
                                        float(b["open"]), float(b["high"]), float(b["low"]))
            if hit:
                close(pos, hit[1], hit[0], close_utc)
                continue
            if exit_mode == "vwap_trail":
                v = markets[sym].vwap.get(ts)
                if v is not None and v == v:
                    pos.stop = max(pos.stop, float(v)) if pos.direction == "Buy" \
                        else min(pos.stop, float(v))

        # 2. force-close
        if et.strftime("%H:%M") >= config.FORCE_CLOSE_TIME:
            for sym in list(open_pos):
                if ts in rows[sym].index:
                    close(open_pos[sym], float(rows[sym].loc[ts, "close"]), "eod", close_utc)

        # 3. entries
        sigs = events.get(close_utc)
        if not sigs:
            continue
        if config.USE_CORRELATION and not strategy.signals_agree(sigs):
            res.block("MNQ/MES disagree")
            continue
        if rng is not None:                  # benchmark: one random side per moment
            side = rng.choice(["Buy", "Sell"])
            sigs = {s: _to_side(g, side) for s, g in sigs.items()}
        for sym in config.INSTRUMENTS:
            sig = sigs.get(sym)
            if sig is None:
                continue
            if sym in open_pos:
                res.block("position already open"); continue
            prev_entry = last_entry.get(sym)
            if prev_entry is not None and (close_utc - prev_entry) < pd.Timedelta(
                    minutes=config.TRADE_COOLDOWN_MINUTES):
                res.block("cooldown"); continue
            if trades_today >= config.MAX_TRADES_PER_DAY:
                res.block("max trades per day"); continue
            if day_pnl <= -config.ACCOUNT_SIZE * config.DAILY_LOSS_LIMIT:
                res.block("daily loss limit"); continue
            if day_pnl >= config.ACCOUNT_SIZE * config.PROFIT_LOCK_PCT:
                res.block("profit lock"); continue
            if losses_row >= config.CONSECUTIVE_LOSS_STOP:
                res.block("consecutive losses"); continue

            pv = config.CONTRACT_SPECS.get(sym, 2.0)
            risk_amt = config.ACCOUNT_SIZE * config.BASE_RISK
            if et.weekday() == 0:
                risk_amt *= config.MONDAY_RISK_FACTOR
            qty = min(config.LIVE_MAX_CONTRACTS, max(1, int(risk_amt / (sig["risk"] * pv))))
            dollar_sl = round(sig["risk"] * pv * qty, 2)
            worst = ledger.risk_for(qty, dollar_sl, sym)
            if day_risk + worst > settings.daily_loss_budget:
                res.block("safety stop-risk budget"); continue

            fill = simulator.entry_fill(sym, sig["direction"], sig["entry"])
            open_pos[sym] = Position(
                sym, sig["direction"], sig["entry"], fill, sig["stop"],
                None if exit_mode == "vwap_trail" else sig["target1"], qty,
                entry_after=close_utc, opened=close_utc,
                risk_dollars=abs(fill - sig["stop"]) * pv * qty)
            last_entry[sym] = close_utc
            trades_today += 1
            day_risk += worst

    for sym in list(open_pos):               # data ended mid-trade
        last = rows[sym].index[-1]
        close(open_pos[sym], float(rows[sym].iloc[-1]["close"]), "data end", last + BAR)
    return res


# ─────────────────────────────────────────
# Metrics
# ─────────────────────────────────────────

def summarize(trades):
    if not trades:
        return {"trades": 0}
    pnl = [t["net_pnl"] for t in trades]
    wins = [p for p in pnl if p > 0]
    losses = [p for p in pnl if p <= 0]
    daily = pd.Series(pnl, index=[t["day"] for t in trades]).groupby(level=0).sum()
    equity = daily.cumsum()
    dd = (equity - equity.cummax().clip(lower=0)).min()
    gross_loss = -sum(losses)
    streak = worst_streak = 0
    for p in pnl:
        streak = streak + 1 if p <= 0 else 0
        worst_streak = max(worst_streak, streak)
    total = sum(pnl)
    best_day = daily.max()
    return {
        "trades": len(pnl),
        "days": len(daily),
        "win_rate": len(wins) / len(pnl),
        "avg_win": statistics.mean(wins) if wins else 0.0,
        "avg_loss": statistics.mean(losses) if losses else 0.0,
        "profit_factor": (sum(wins) / gross_loss) if gross_loss else float("inf"),
        "avg_r": statistics.mean(t["r"] for t in trades),
        "net": total,
        "max_dd_eod": float(dd),
        "worst_day": float(daily.min()),
        "best_day": float(best_day),
        "losing_streak": worst_streak,
        "best_day_share": (best_day / total) if total > 0 else None,
        "exits": pd.Series([t["reason"] for t in trades]).value_counts().to_dict(),
        "eval": eval_attempts(daily),
    }


def eval_attempts(daily):
    """Start a Builder 25K evaluation on every trading day in the sample and
    walk forward: pass at +$1,500, fail when the end-of-day balance touches
    the trailing max loss."""
    days = list(daily.index)
    passed, failed, open_, to_pass = 0, 0, 0, []
    for s in range(len(days)):
        bal = peak = 0.0
        outcome = None
        for k, d in enumerate(days[s:], start=1):
            bal += daily[d]
            peak = max(peak, bal)
            if bal >= EVAL_TARGET:
                outcome = "pass"; to_pass.append(k); break
            if bal <= min(peak - EVAL_MLL, 0.0):
                outcome = "fail"; break
        passed += outcome == "pass"
        failed += outcome == "fail"
        open_ += outcome is None
    n = len(days) or 1
    return {"attempts": len(days), "pass": passed / n, "fail": failed / n,
            "unresolved": open_ / n,
            "median_days_to_pass": statistics.median(to_pass) if to_pass else None}


def _fmt(s):
    if s.get("trades", 0) == 0:
        return ["trades: 0"]
    e = s["eval"]
    share = "n/a" if s["best_day_share"] is None else f"{s['best_day_share']:.0%}"
    return [
        f"trades {s['trades']} over {s['days']} days | win rate {s['win_rate']:.0%} | "
        f"avg win ${s['avg_win']:.2f} / avg loss ${s['avg_loss']:.2f}",
        f"net ${s['net']:+,.2f} | avg {s['avg_r']:+.3f}R per trade | "
        f"profit factor {s['profit_factor']:.2f}",
        f"max drawdown (EOD) ${s['max_dd_eod']:,.2f} | worst day ${s['worst_day']:,.2f} | "
        f"best day ${s['best_day']:,.2f} ({share} of net) | losing streak {s['losing_streak']}",
        f"exits {s['exits']}",
        f"Builder 25K evals started each day: pass {e['pass']:.0%}, fail {e['fail']:.0%}, "
        f"unresolved {e['unresolved']:.0%}"
        + (f", median {e['median_days_to_pass']} trading days to pass"
           if e["median_days_to_pass"] else ""),
    ]


def random_benchmark(markets, events, seeds, exit_mode="target"):
    """Same signal times and brackets, random direction. A real edge should
    beat this; the gap is the edge (Zarattini/Aziz ORB replication method)."""
    rs = []
    for seed in range(seeds):
        t = execute(markets, events, exit_mode, rng=random.Random(seed)).trades
        if t:
            rs.append(statistics.mean(x["r"] for x in t))
    return rs


# ─────────────────────────────────────────
# CLI
# ─────────────────────────────────────────

COMPARE = [
    ("current settings", {}, "target"),
    ("before today's fixes (rolling VWAP, no room check)",
     {"VWAP_MODE": "rolling", "RR_ROOM_CHECK": False}, "target"),
    ("VWAP trailing exit (no fixed target)", {}, "vwap_trail"),
    ("2R target", {"PROFIT_TARGET_1": 2.0}, "target"),
    ("trade until 15:55 ET", {"AFTERNOON_END": "15:55", "FORCE_CLOSE_TIME": "15:55"}, "target"),
]


def run(markets, sets, exit_mode, cache, label, out_dir=None):
    key = tuple(sorted(sets.items()))
    with overrides(sets):
        if key not in cache:
            print(f"Scanning signals for: {label} ...", file=sys.stderr)
            cache[key] = generate_events(markets)
        res = execute(markets, cache[key], exit_mode)
    s = summarize(res.trades)
    print(f"\n── {label}")
    for line in _fmt(s):
        print("   " + line)
    if res.blocked:
        print(f"   signals skipped: {dict(sorted(res.blocked.items()))}")
    if out_dir and res.trades:
        name = "".join(c if c.isalnum() else "_" for c in label)[:40]
        pd.DataFrame(res.trades).to_csv(os.path.join(out_dir, f"trades_{name}.csv"), index=False)
    return s, cache[key]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fetch", action="store_true", help="pull history from tastytrade first")
    ap.add_argument("--fetch-databento", action="store_true",
                    help="pull longer history from Databento (uses credits; quotes first)")
    ap.add_argument("--days", type=int, default=None,
                    help="history to fetch (default 60 for tastytrade, 365 for Databento)")
    ap.add_argument("--max-cost", type=float, default=5.0,
                    help="Databento: stop if the quote is above this many USD (default 5)")
    ap.add_argument("--yes", action="store_true", help="Databento: download even above --max-cost")
    ap.add_argument("--data-dir", default=DATA_DIR)
    ap.add_argument("--set", action="append", metavar="KEY=VALUE", help="override a config value")
    ap.add_argument("--exit", choices=["target", "vwap_trail"], default="target")
    ap.add_argument("--compare", action="store_true", help="current vs preset variants")
    ap.add_argument("--random", type=int, default=None, metavar="N",
                    help="random-direction benchmark with N seeds (default 20 with --compare)")
    args = ap.parse_args(argv)

    symbols = list(config.INSTRUMENTS)
    if args.fetch_databento:
        hist = fetch_databento(symbols, args.days or 365, args.data_dir, args.max_cost, args.yes)
    elif args.fetch:
        hist = fetch_history(symbols, args.days or 60, args.data_dir)
    else:
        hist = load_history(symbols, args.data_dir)
    missing = [s for s in symbols if s not in hist]
    if missing:
        raise SystemExit(f"No data for {missing}. Run with --fetch first (on the VPS).")
    markets = {s: Market.build(df) for s, df in hist.items()}
    first = min(m.df5.index[0] for m in markets.values())
    last = max(m.df5.index[-1] for m in markets.values())
    print(f"Data: {first} -> {last} UTC | {', '.join(f'{s} {len(m.df5)} bars' for s, m in markets.items())}")
    print("Assumes 1 contract (LIVE_MAX_CONTRACTS), slippage + commission, no news blackout.")

    cache = {}
    bench_sets, bench_exit = {}, "target"
    if args.compare:
        results = []
        for label, sets, mode in COMPARE:
            s, ev = run(markets, sets, mode, cache, label, args.data_dir)
            results.append((label, s))
            if label == "current settings":
                current_events = ev
                current = s
        seeds = args.random if args.random is not None else 20
    else:
        sets = parse_sets(args.set)
        label = "custom: " + (", ".join(f"{k}={v}" for k, v in sets.items()) or "current settings") \
            + ("" if args.exit == "target" else f", exit={args.exit}")
        current, current_events = run(markets, sets, args.exit, cache, label, args.data_dir)
        bench_sets, bench_exit = sets, args.exit
        seeds = args.random or 0

    if seeds and current.get("trades"):
        with overrides(bench_sets):       # same settings and exits as the run it's judging
            rs = random_benchmark(markets, current_events, seeds, bench_exit)
        if rs:
            better = sum(r >= current["avg_r"] for r in rs)
            print(f"\n── random-direction benchmark ({len(rs)} runs, same entries and brackets)")
            print(f"   random avg {statistics.mean(rs):+.3f}R (range {min(rs):+.3f} to {max(rs):+.3f}); "
                  f"strategy {current['avg_r']:+.3f}R; random did as well or better in "
                  f"{better}/{len(rs)} runs")
    print(f"\nTrade lists saved to {args.data_dir}/trades_*.csv")


if __name__ == "__main__":
    main()
