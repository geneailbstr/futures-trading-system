"""
tests/test_strategy_lab.py — the pre-registered lab: candidate rules, stage
gating, and that the holdout stays sealed unless design + validation pass.
"""

import random

import pandas as pd
import pytest

import research_backtest as rb
import simulator
import strategy_lab as lab
from tests.synth_bars import synth
from tests.test_research_backtest import frame, rth_day


# ── candidate rules ──────────────────────────────────────────────────────────

def _two_days(c10, c15, c1530):
    d1 = rth_day("2026-12-01", [100])
    # bar 09:55 closes at 10:00 (c10), bar 14:55 at 15:00 (c15), bar 15:25 at 15:30 (c1530)
    closes = [100] * 5 + [c10] * 60 + [c15] * 6 + [c1530] * 7
    return rb.sessions(frame(d1, rth_day("2026-12-02", closes)))


def test_gao_combined_trades_when_both_halves_agree():
    (t,) = lab.gao_combined("MNQ", _two_days(c10=103, c15=104, c1530=106))
    assert t["side"] == "Buy" and t["entry_time"] == "15:30"


def test_gao_combined_skips_when_they_disagree():
    assert lab.gao_combined("MNQ", _two_days(c10=103, c15=106, c1530=104)) == []


def _quiet(n, start="2026-11-02"):
    return [rth_day(d.strftime("%Y-%m-%d"), [100.0, 100.1] * 39, opens=[100.0] * 78)
            for d in pd.bdate_range(start, periods=n)]


def test_delay_after_run_enters_one_bar_later():
    quiet = _quiet(14)
    day = pd.bdate_range("2026-11-02", periods=15)[-1].strftime("%Y-%m-%d")
    closes = [100.0] * 5 + [103.0] * 73
    opens = [100.0] * 5 + [100.0] + [103.0] * 72     # 09:55 bar runs 100 -> 103 (with the trade)
    ss = rb.sessions(frame(*quiet, rth_day(day, closes, opens=opens)))
    (plain,) = rb.noise_area("MNQ", ss)
    (delayed,) = rb.noise_area("MNQ", ss, delay_after_run=True)
    assert plain["entry_time"] == "10:00" and delayed["entry_time"] == "10:05"


def test_delay_not_applied_when_signal_bar_went_against():
    quiet = _quiet(14)
    day = pd.bdate_range("2026-11-02", periods=15)[-1].strftime("%Y-%m-%d")
    closes = [100.0] * 5 + [103.0] * 73
    opens = [100.0] * 5 + [104.0] + [103.0] * 72     # 09:55 bar fell 104 -> 103
    ss = rb.sessions(frame(*quiet, rth_day(day, closes, opens=opens)))
    (t,) = rb.noise_area("MNQ", ss, delay_after_run=True)
    assert t["entry_time"] == "10:00"


def test_vol_gate_needs_a_year_of_history():
    ss = {s: rb.sessions(df) for s, df in synth(days=40).items()}
    assert rb.noise_area("MNQ", ss["MNQ"], vol_gate=True) == []
    assert rb.noise_area("MNQ", ss["MNQ"]) != []


def test_orb_inplay_needs_high_opening_volume():
    days = pd.bdate_range("2026-11-02", periods=16)
    up = dict(opens=[100, 102] + [102] * 76, lows=[99.5, 101.75] + [101.75] * 76)
    sess = [rth_day(d.strftime("%Y-%m-%d"), [102, 102.5], vol=1000.0, **up) for d in days[:15]]
    hot = rth_day(days[15].strftime("%Y-%m-%d"), [102, 102.5], vol=1000.0, **up)
    hot.iloc[0, hot.columns.get_loc("volume")] = 5000.0
    ss = rb.sessions(frame(*sess, hot))
    trades = rb.orb5("MNQ", ss, rvol_min=1.0)
    # first 14 sessions: no history; 15th: volume == average (>= 1.0x) trades; 16th: hot
    assert [str(t["day"]) for t in trades] == [str(days[14].date()), str(days[15].date())]
    hot2 = frame(*sess, hot)
    assert len(rb.orb5("MNQ", rb.sessions(hot2), rvol_min=2.0)) == 1


def test_overnight_range_is_measured_from_1800_to_the_open():
    rth = rth_day("2026-12-02", [100])
    on_idx = pd.date_range("2026-12-01 23:00", "2026-12-02 14:25", freq="5min", name="timestamp")
    on = pd.DataFrame({"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
                       "volume": 1.0}, index=on_idx)
    on.iloc[10, on.columns.get_loc("high")] = 110.0
    (s,) = rb.sessions(pd.concat([on, rth]).sort_index())
    assert s.overnight_range == pytest.approx(11.0)


def test_orb_wide_needs_14_days_of_overnight_history():
    ss = {s: rb.sessions(df) for s, df in synth(days=12).items()}
    assert rb.orb5("MNQ", ss["MNQ"], wide_overnight=True) == []


# ── stage gating ─────────────────────────────────────────────────────────────

def _fake_sessions(start, end):
    return [rb.Session(d.date(), None, None, None) for d in pd.bdate_range(start, end)]


def _fake_trade(day, pnl):
    return {"symbol": "MNQ", "day": day, "net_pnl": pnl, "r": None}


@pytest.fixture
def fake_candidates(monkeypatch):
    def winner(sym, ss, rng=None):
        out = []
        for s in ss:
            if rng is None:
                pnl = 20.0 + (5.0 if s.day.day % 2 else -5.0)        # steady, real edge
            else:
                pnl = rng.choice((25.0, -25.0))                      # random side
            out.append(_fake_trade(s.day, pnl))
        return out

    def loser(sym, ss, rng=None):
        r = rng or random.Random(1)
        return [_fake_trade(s.day, r.choice((10.0, -11.0))) for s in ss]

    monkeypatch.setattr(lab, "CANDIDATES", {
        "win": ("winner", "test", winner), "lose": ("loser", "test", loser)})
    return {"MNQ": _fake_sessions("2022-01-03", "2026-12-08")}


def test_holdout_opened_only_for_a_candidate_that_passes(fake_candidates):
    r = lab.evaluate("win", fake_candidates, seeds=5)
    assert r["passed"] and "hold" in r and r["hold"]["trades"] > 0


def test_holdout_stays_sealed_for_a_failure(fake_candidates):
    r = lab.evaluate("lose", fake_candidates, seeds=5)
    assert not r["passed"] and "hold" not in r


def test_stages_partition_the_trades():
    tr = [_fake_trade(pd.Timestamp(d).date(), 1.0)
          for d in ("2023-12-29", "2024-01-02", "2025-12-08", "2025-12-09")]
    a = lab.stage(tr, None, lab.IS_END)
    b = lab.stage(tr, lab.IS_END, lab.VAL_END)
    c = lab.stage(tr, lab.VAL_END, None)
    assert [len(a), len(b), len(c)] == [1, 2, 1]


def test_criteria_are_fixed():
    assert lab.CRITERIA == {"is_t_min": 2.5, "is_random_max": 2, "val_t_min": 1.0, "seeds": 20}
    assert len(lab.CANDIDATES) == 8 and "dtt_hybrid" in lab.CANDIDATES


# ── CLI ──────────────────────────────────────────────────────────────────────

def test_cli_runs_and_warns_about_short_history(tmp_path, capsys):
    for s, df in synth(days=40).items():
        df.to_csv(tmp_path / f"{s}_5min.csv")
    lab.main(["--data-dir", str(tmp_path), "--seeds", "2"])
    out = capsys.readouterr().out
    assert "WARNING" in out and "summary" in out and "sealed" in out
    for key in lab.CANDIDATES:
        assert f"[{key}]" in out


def test_cli_without_data(tmp_path):
    with pytest.raises(SystemExit, match="fetch-databento"):
        lab.main(["--data-dir", str(tmp_path)])


# ── DTT Hybrid (our own) ─────────────────────────────────────────────────────

def _with_overnight(day, rth, on_range):
    """Prefix an RTH session with overnight bars (18:00 ET the evening before) of a given range."""
    start = pd.Timestamp(day) - pd.Timedelta(days=1) + pd.Timedelta(hours=23)   # 18:00 ET (EST)
    idx = pd.date_range(start, pd.Timestamp(day) + pd.Timedelta(hours=14, minutes=25),
                        freq="5min", name="timestamp")
    mid = float(rth["open"].iloc[0])
    on = pd.DataFrame({"open": mid, "high": mid + on_range / 2, "low": mid - on_range / 2,
                       "close": mid, "volume": 1.0}, index=idx)
    return pd.concat([on, rth]).sort_index()


def _hybrid_sessions(last_closes, last_opens=None, last_on=40.0, last_highs=None, last_lows=None):
    """14 quiet days (overnight range 20) + a test day."""
    days = pd.bdate_range("2026-11-02", periods=15)
    parts = []
    for d in days[:14]:
        rth = rth_day(d.strftime("%Y-%m-%d"), [100.0, 100.1] * 39, opens=[100.0] * 78)
        parts.append(_with_overnight(d, rth, 20.0))
    rth = rth_day(days[14].strftime("%Y-%m-%d"), last_closes, opens=last_opens,
                  highs=last_highs, lows=last_lows)
    parts.append(_with_overnight(days[14], rth, last_on))
    return rb.sessions(pd.concat(parts))


def _breakout(up=True, first_up=True):
    """First candle up/down; breakout above/below the band by 10:00; holds."""
    lvl = 103.0 if up else 97.0
    closes = [100.5 if first_up else 99.5] + [100.0] * 4 + [lvl] * 73
    opens = [100.0] + [100.5 if first_up else 99.5] + [100.0] * 3 + [lvl] + [lvl] * 72
    return closes, opens


def test_hybrid_long_when_breakout_matches_opening_candle():
    closes, opens = _breakout(up=True, first_up=True)
    (t,) = lab.dtt_hybrid("MNQ", _hybrid_sessions(closes, opens))
    assert t["side"] == "Buy" and t["entry_time"] == "10:00" and t["reason"] == "close"


def test_hybrid_skips_when_opening_candle_disagrees():
    closes, opens = _breakout(up=True, first_up=False)
    assert lab.dtt_hybrid("MNQ", _hybrid_sessions(closes, opens)) == []


def test_hybrid_skips_quiet_overnight_days():
    closes, opens = _breakout(up=True, first_up=True)
    assert lab.dtt_hybrid("MNQ", _hybrid_sessions(closes, opens, last_on=10.0)) == []


def test_hybrid_waits_a_bar_after_a_run():
    closes, opens = _breakout(up=True, first_up=True)
    opens[5] = 100.0                                   # 09:55 bar runs 100 -> 103 (our way)
    (t,) = lab.dtt_hybrid("MNQ", _hybrid_sessions(closes, opens))
    assert t["entry_time"] == "10:05"


def test_hybrid_hard_stop_caps_the_loss():
    closes, opens = _breakout(up=True, first_up=True)
    lows = [min(o, c) - 0.25 for o, c in zip(opens, closes)]
    lows[8] = 103.0 - 80.0                             # 10:10 bar spikes 80 pts down
    (t,) = lab.dtt_hybrid("MNQ", _hybrid_sessions(closes, opens, last_lows=lows))
    assert t["reason"] == "stop"
    stop_pts = lab.HARD_STOP_USD / 2.0                 # MNQ $2/pt -> 75 pts
    assert t["exit"] == pytest.approx(103.0 - stop_pts - 2 * simulator.TICK_SIZE["MNQ"])
    assert -lab.HARD_STOP_USD - 5 < t["net_pnl"] < -lab.HARD_STOP_USD


def test_hybrid_trails_out_at_a_half_hour_check():
    closes, opens = _breakout(up=True, first_up=True)
    closes[11:] = [100.05] * 67                        # back inside the band by the 10:30 check
    opens[12:] = [100.05] * 66
    (t,) = lab.dtt_hybrid("MNQ", _hybrid_sessions(closes, opens))
    assert t["reason"] == "trail" and t["exit_time"] == "10:30"


def test_hybrid_takes_at_most_one_trade_a_day():
    closes, opens = _breakout(up=True, first_up=True)
    closes[11:23] = [100.05] * 12                      # trail out at 10:30 ...
    opens[12:23] = [100.05] * 11
    closes[23:] = [103.0] * 55                         # ... then break out again later
    opens[23:] = [103.0] * 55
    assert len(lab.dtt_hybrid("MNQ", _hybrid_sessions(closes, opens))) == 1


# ── Round 3: popular manual setups ───────────────────────────────────────────

def _r3(*days):
    lab._SERIES_CACHE.clear()
    return rb.sessions(frame(*days))


def test_ib_breakout_long_on_first_close_above_the_ib():
    closes = [100.0] * 12 + [100.0] * 2 + [106.0] + [107.0] * 63      # 10:40 bar closes above
    highs = [101.0] * 12 + [101.0] * 2 + [106.25] + [108.0] * 63
    lows = [99.0] * 12 + [99.5] * 2 + [100.0] + [106.0] * 63
    (t,) = lab.ib_breakout("MNQ", _r3(rth_day("2026-12-01", closes, highs=highs, lows=lows)))
    assert t["side"] == "Buy" and t["entry_time"] == "10:45"
    assert t["r"] is not None and t["reason"] in ("close", "target", "stop")


def test_ib_breakout_target_is_1_5x_the_range():
    closes = [100.0] * 12 + [102.0] + [105.0] * 65
    highs = [101.0] * 12 + [102.25] + [104.0, 104.5] + [105.0] * 63
    lows = [99.0] * 12 + [100.0] + [101.5] * 65
    day = rth_day("2026-12-01", closes, highs=highs, lows=lows)
    (t,) = lab.ib_breakout("MNQ", _r3(day))
    assert t["reason"] == "target" and t["exit"] == pytest.approx(101.0 + 1.5 * 2.0)


def test_ib_breakout_no_trade_inside_the_range():
    assert lab.ib_breakout("MNQ", _r3(rth_day("2026-12-01", [100.0] * 78))) == []


def _with_preopen(day, rth, hi, lo):
    idx = pd.date_range(pd.Timestamp(day) + pd.Timedelta(hours=14), periods=6, freq="5min",
                        name="timestamp")                              # 09:00-09:25 ET (EST)
    pre = pd.DataFrame({"open": 100.0, "high": hi, "low": lo, "close": 100.0, "volume": 1.0},
                       index=idx)
    return pd.concat([pre, rth]).sort_index()


def test_silver_bullet_long_after_low_sweep_and_bullish_gap():
    # range 98-102. 10:05 sweeps to 97; 10:10-10:20 leave a bullish FVG (99.5 -> 100.5);
    # 10:25 retraces into the gap; later rallies to the range high 102.
    o = [100.0] * 78; h = [101.0] * 78; l = [99.0] * 78; c = [100.0] * 78
    i = lambda hhmm: (pd.Timestamp(f"2000-01-01 {hhmm}") - pd.Timestamp("2000-01-01 09:30")).seconds // 300
    for k in range(i("10:00"), 78):
        o[k], h[k], l[k], c[k] = 100.0, 100.5, 99.5, 100.0
    o[i("10:05")], h[i("10:05")], l[i("10:05")], c[i("10:05")] = 99.0, 99.5, 97.0, 98.0
    o[i("10:10")], h[i("10:10")], l[i("10:10")], c[i("10:10")] = 98.0, 99.5, 97.75, 99.25
    o[i("10:15")], h[i("10:15")], l[i("10:15")], c[i("10:15")] = 99.25, 101.0, 99.25, 100.9
    o[i("10:20")], h[i("10:20")], l[i("10:20")], c[i("10:20")] = 100.9, 101.5, 100.5, 101.2
    o[i("10:25")], h[i("10:25")], l[i("10:25")], c[i("10:25")] = 101.2, 101.3, 100.0, 100.8
    o[i("10:30")], h[i("10:30")], l[i("10:30")], c[i("10:30")] = 100.8, 102.5, 100.6, 102.2
    day = rth_day("2026-12-01", c, opens=o, highs=h, lows=l)
    (t,) = lab.silver_bullet("MNQ", _r3(_with_preopen("2026-12-01", day, 102.0, 98.0)))
    assert t["side"] == "Buy" and t["entry_time"] == "10:25"
    assert t["entry"] == 100.5                                         # limit at the gap: no slippage
    assert t["reason"] == "target" and t["exit"] == 102.0


def test_silver_bullet_needs_the_preopen_range():
    assert lab.silver_bullet("MNQ", _r3(rth_day("2026-12-01", [100.0] * 78))) == []


def _trend_days(n, step=2.0, start="2026-11-02"):
    out, px = [], 1000.0
    for d in pd.bdate_range(start, periods=n):
        closes = [px + step * (k + 1) for k in range(78)]
        opens = [px + step * k for k in range(78)]
        out.append(rth_day(d.strftime("%Y-%m-%d"), closes, opens=opens,
                           highs=[c + 0.5 for c in closes], lows=[o - 0.5 for o in opens]))
        px = closes[-1]
    return out


def test_rsi2_buys_a_sharp_dip_in_an_uptrend_and_exits_on_the_bounce():
    days = _trend_days(3)
    last = rth_day("2026-11-05", [1468.0] * 78)
    base = 1470.0
    closes = [base + 2 * k for k in range(40)] + [base + 78 - 15, base + 78 - 30, base + 78 - 45] \
        + [base + 78 - 10] * 35
    opens = [base + 2 * k - 2 for k in range(40)] + [base + 78, base + 63, base + 48] + \
        [base + 33] + [base + 68] * 34
    day = rth_day("2026-11-05", closes, opens=opens)
    trades = lab.rsi2("MNQ", _r3(*days, day))
    longs = [t for t in trades if t["side"] == "Buy"]
    assert longs and longs[0]["reason"] in ("rule", "close")
    assert not any(t["side"] == "Sell" for t in trades)               # never shorts above the 200 SMA


def _walk_days(n, drift, seed, start="2026-11-02", px=1000.0):
    """Seeded random walk with drift: realistic enough for ADX to rise gradually."""
    import numpy as np
    rng, out = np.random.default_rng(seed), []
    for d in pd.bdate_range(start, periods=n):
        o, c, h, l = [], [], [], []
        for _ in range(78):
            o.append(px); px += drift + rng.normal(0, 3); c.append(px)
            h.append(max(o[-1], c[-1]) + abs(rng.normal(0, 1)))
            l.append(min(o[-1], c[-1]) - abs(rng.normal(0, 1)))
        out.append(rth_day(d.strftime("%Y-%m-%d"), [round(x, 2) for x in c],
                           opens=[round(x, 2) for x in o], highs=[round(x, 2) for x in h],
                           lows=[round(x, 2) for x in l]))
    return out


def _mirror(df, pivot=2000.0):
    """Price-mirror a frame: an uptrend becomes the same downtrend."""
    return pd.DataFrame({"open": pivot - df["open"], "high": pivot - df["low"],
                         "low": pivot - df["high"], "close": pivot - df["close"],
                         "volume": df["volume"]}, index=df.index)


@pytest.mark.parametrize("mirror, side", [(False, "Buy"), (True, "Sell")])
def test_holy_grail_entry_follows_the_rule(mirror, side):
    days = _walk_days(3, 1.5, seed=2)
    ss = _r3(*[_mirror(d) for d in days] if mirror else days)
    trades = lab.holy_grail("MNQ", ss)
    assert trades and trades[0]["side"] == side
    t = trades[0]
    f = lab._series(ss)[t["day"]]
    times = list(f.index)
    k = times.index(t["entry_time"])
    fill = t["entry"] - (0.25 if side == "Buy" else -0.25)            # remove entry slippage
    ok = False
    for j in (k - 1, k - 2):
        bar = f.iloc[j]
        touched = bar["low"] <= bar["ema20"] if side == "Buy" else bar["high"] >= bar["ema20"]
        trig = bar["high"] + 0.25 if side == "Buy" else bar["low"] - 0.25
        expect = max(f.iloc[k]["open"], trig) if side == "Buy" else min(f.iloc[k]["open"], trig)
        ok |= bool(touched and bar["adx"] > 30 and abs(fill - expect) < 1e-6)
    assert ok, "entry must be a stop beyond a setup bar that touched the 20 EMA with ADX > 30"


def test_brooks_h2_enters_on_the_second_attempt_with_a_1r_target():
    d1 = _trend_days(1)[0]                                           # rising 20 EMA underneath
    px = 1000.0 + 2 * 78
    up = [(px + 2 * k, px + 2 * k + 2) for k in range(10)]           # (open, close) up bars
    top = up[-1][1]
    bars = [(o, c, c + 0.5, o - 0.5) for o, c in up]                 # (o, c, h, l)
    bars += [
        (top - 1, top - 4, top - 1.0, top - 5.0),    # p1: lower high -> pullback started
        (top - 4, top - 1, top - 0.5, top - 4.5),    # p2: high > p1 high -> attempt 1 (H1)
        (top - 1.5, top - 6, top - 1.5, top - 7.0),  # p3: lower high (signal bar for H2)
        (top - 6, top - 1.2, top - 1.0, top - 6.5),  # p4: high > p3 high -> H2 entry at top-1.25
        (top - 1.2, top + 6, top + 6.0, top - 1.5),  # p5: rallies through the 1R target
    ]
    bars += [(top + 6, top + 6, top + 6.25, top + 5.75)] * (78 - len(bars))
    d2 = rth_day("2026-11-03", [b[1] for b in bars], opens=[b[0] for b in bars],
                 highs=[b[2] for b in bars], lows=[b[3] for b in bars])
    trades = [t for t in lab.brooks_h2("MNQ", _r3(d1, d2)) if str(t["day"]) == "2026-11-03"]
    assert trades, "expected a High 2 entry"
    t = trades[0]
    assert t["side"] == "Buy" and t["entry_time"] == "10:35"         # p4 is the 14th bar
    assert t["entry"] == pytest.approx(top - 1.25 + 0.25)            # stop above p3 high (+ slippage)
    risk = (top - 1.25) - (top - 7.25)                                # to 1 tick below p3's low
    assert t["reason"] == "target" and t["exit"] == pytest.approx(top - 1.25 + risk)


def test_round3_is_registered_separately():
    assert set(lab.ROUND3) == {"holy_grail", "silver_bullet", "brooks_h2", "ib_breakout", "rsi2"}
    assert lab.ROUNDS[2] is lab.CANDIDATES and len(lab.CANDIDATES) == 8


def test_cli_round3_runs(tmp_path, capsys):
    for s, df in synth(days=40).items():
        df.to_csv(tmp_path / f"{s}_5min.csv")
    lab.main(["--data-dir", str(tmp_path), "--round", "3", "--seeds", "2"])
    out = capsys.readouterr().out
    assert "Round 3: 5 pre-registered" in out
    for key in lab.ROUND3:
        assert f"[{key}]" in out


# ── Round 4: 15- and 30-min opening ranges ───────────────────────────────────

def _orb_day(day="2026-12-01", break_at=3, break_close=102.0, after=109.0, vol=1000.0):
    """Range 99-101 for 09:30-09:40; bar `break_at` closes at break_close; the next
    bar opens there and later bars run to `after`."""
    n = rb.RTH_BARS
    o, h, l, c = [100.0] * n, [101.0] * n, [99.0] * n, [100.0] * n
    for k in range(3, n):
        o[k], h[k], l[k], c[k] = 100.0, 100.5, 99.5, 100.0
    if break_at is not None:
        o[break_at], h[break_at], l[break_at], c[break_at] = 100.0, break_close + 0.25, 100.0, \
            break_close
        for k in range(break_at + 1, n):
            o[k], h[k], l[k], c[k] = break_close, break_close + 0.5, break_close - 0.5, break_close
        k = break_at + 4
        if k < n:
            h[k], c[k] = after, after - 0.5
            for j in range(k + 1, n):
                o[j], h[j], l[j], c[j] = after - 0.5, after, after - 1.0, after - 0.5
    return rth_day(day, c, opens=o, highs=h, lows=l, vol=vol)


def test_orb15_long_hits_its_2r_target():
    (t,) = lab.orb_range("MNQ", rb.sessions(_orb_day()), minutes=15)
    assert t["side"] == "Buy" and t["entry_time"] == "09:50"        # bar after the 09:45 close
    assert t["reason"] == "target"
    assert t["exit"] == pytest.approx(102.0 + 2 * (102.0 - 99.0))    # stop at the range low


def test_orb15_short_stop_is_the_range_high():
    d = _orb_day(break_close=98.0, after=101.75)                     # breaks down, then rips up
    (t,) = lab.orb_range("MNQ", rb.sessions(d), minutes=15)
    assert t["side"] == "Sell" and t["reason"] == "stop"
    assert t["exit"] == pytest.approx(101.0 + 2 * simulator.TICK_SIZE["MNQ"])


def test_orb_no_entry_at_or_after_noon():
    noon = 30                                                        # bar 30 starts at 12:00
    assert lab.orb_range("MNQ", rb.sessions(_orb_day(break_at=noon)), minutes=15) == []
    assert len(lab.orb_range("MNQ", rb.sessions(_orb_day(break_at=noon - 1)), minutes=15)) == 1


def test_orb_inside_the_range_no_trade():
    assert lab.orb_range("MNQ", rb.sessions(_orb_day(break_at=None)), minutes=15) == []


def test_orb30_uses_the_whole_first_half_hour():
    n = rb.RTH_BARS
    o, h, l, c = [100.0] * n, [101.0] * n, [99.0] * n, [100.0] * n
    for k in (3, 4, 5):
        h[k] = 103.0                                                 # 09:45-09:55 push to 103
    for k in range(6, n):
        o[k], h[k], l[k], c[k] = 102.5, 102.75, 102.25, 102.5        # above 101, below 103
    ss = rb.sessions(rth_day("2026-12-01", c, opens=o, highs=h, lows=l))
    (t,) = lab.orb_range("MNQ", ss, minutes=15)
    assert t["entry_time"] == "10:05"
    assert lab.orb_range("MNQ", ss, minutes=30) == []


def test_orb15_rvol_needs_14_sessions_and_a_volume_spike():
    days = pd.bdate_range("2026-11-02", periods=15)
    quiet = [_orb_day(d.strftime("%Y-%m-%d"), break_at=None) for d in days[:14]]
    flat = _orb_day(days[14].strftime("%Y-%m-%d"))
    assert lab.orb_range("MNQ", rb.sessions(frame(*quiet, flat)), minutes=15,
                         rvol=lab.ORB_RVOL) == []                     # volume = median, < 1.4x
    hot = flat.copy()
    hot.iloc[3, hot.columns.get_loc("volume")] = 2000.0
    (t,) = lab.orb_range("MNQ", rb.sessions(frame(*quiet, hot)), minutes=15, rvol=lab.ORB_RVOL)
    assert str(t["day"]) == str(days[14].date())
    assert lab.orb_range("MNQ", rb.sessions(frame(*quiet[:5], hot)), minutes=15,
                         rvol=lab.ORB_RVOL) == []                     # not enough history


def test_orb15_mid_stop_halves_the_risk():
    (t,) = lab.orb_range("MNQ", rb.sessions(_orb_day()), minutes=15, mid_stop=True)
    assert t["reason"] == "target"
    assert t["exit"] == pytest.approx(102.0 + 2 * (102.0 - 100.0))   # stop at the midpoint 100


def test_orb_random_side_mirrors_the_bracket():
    ss = rb.sessions(_orb_day())
    for seed in range(6):
        trades = lab.orb_range("MNQ", ss, random.Random(seed), 15)
        assert len(trades) == 1 and trades[0]["entry_time"] == "09:50"


def test_round4_is_registered_separately():
    assert set(lab.ROUND4) == {"orb15", "orb30", "orb15_rvol", "orb15_mid"}
    assert lab.ROUNDS[4] is lab.ROUND4 and len(lab.CANDIDATES) == 8


def test_cli_round4_runs(tmp_path, capsys):
    for s, df in synth(days=40).items():
        df.to_csv(tmp_path / f"{s}_5min.csv")
    lab.main(["--data-dir", str(tmp_path), "--round", "4", "--seeds", "2"])
    out = capsys.readouterr().out
    assert "Round 4: 4 pre-registered" in out
    for key in lab.ROUND4:
        assert f"[{key}]" in out
