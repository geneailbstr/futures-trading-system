"""
tests/test_research_backtest.py — each published strategy follows its paper's rules.

Hand-built 5-min sessions pin the exact entries, stops, targets and exits;
synthetic multi-day bars (tests/synth_bars.py) run the full CLI. No network.
"""

import random

import pandas as pd
import pytest

import research_backtest as rb
import simulator
from tests.synth_bars import synth

TICK = simulator.TICK_SIZE["MNQ"]
COMM = simulator.round_trip_commission("MNQ", 1)


def rth_day(day, closes, opens=None, highs=None, lows=None, vol=1000.0):
    """One RTH session (EST dates: 09:30 ET = 14:30 UTC) of 78 five-minute bars.
    Unspecified bars repeat the last given close."""
    closes = list(closes) + [closes[-1]] * (rb.RTH_BARS - len(closes))
    opens = list(opens) if opens else [closes[0]] + closes[:-1]
    opens += [closes[-1]] * (rb.RTH_BARS - len(opens))
    highs = list(highs) if highs else [max(o, c) + 0.25 for o, c in zip(opens, closes)]
    lows = list(lows) if lows else [min(o, c) - 0.25 for o, c in zip(opens, closes)]
    highs += [closes[-1] + 0.25] * (rb.RTH_BARS - len(highs))
    lows += [closes[-1] - 0.25] * (rb.RTH_BARS - len(lows))
    idx = pd.date_range(f"{day} 14:30", periods=rb.RTH_BARS, freq="5min", name="timestamp")
    return pd.DataFrame({"open": opens, "high": highs, "low": lows, "close": closes,
                         "volume": vol}, index=idx)


def frame(*days):
    return pd.concat(days)


# ── sessions ─────────────────────────────────────────────────────────────────

def test_sessions_chain_previous_close_and_skip_short_days():
    d1 = rth_day("2026-12-01", [100, 101, 102])
    d2 = rth_day("2026-12-02", [110]).iloc[:40]                      # early close: skipped
    d3 = rth_day("2026-12-03", [120])
    ss = rb.sessions(frame(d1, d2, d3))
    assert [str(s.day) for s in ss] == ["2026-12-01", "2026-12-03"]
    assert ss[0].prev_close is None
    assert ss[1].prev_close == 110                                    # last bar of the short day
    assert ss[0].bars.index[0] == "09:30" and ss[0].bars.index[-1] == "15:55"


def test_close_at_means_bar_ending_then():
    s = rb.sessions(rth_day("2026-12-01", list(range(100, 178))))[0]
    assert s.close_at("10:00") == 105        # bar 09:55-10:00 is the 6th bar
    assert s.open_at("15:30") == s.bars.loc["15:30", "open"]


# ── 4. ORB ───────────────────────────────────────────────────────────────────

def test_orb_long_hits_10r_target():
    # first bar 100 -> 102 (up), low 99.5. Entry at 09:35 open 102: risk 2.5, target 127.
    closes = [102, 103] + [128] * 5
    opens = [100, 102] + [103] * 5
    lows = [99.5, 101.75] + [102.5] * 5
    day = rth_day("2026-12-01", closes, opens=opens, lows=lows)
    (t,) = rb.orb5("MNQ", rb.sessions(day))
    assert t["side"] == "Buy" and t["entry_time"] == "09:35"
    assert t["reason"] == "target" and t["exit"] == 127.0
    assert t["net_pnl"] == pytest.approx(round((127.0 - (102 + TICK)) * 2 - COMM, 2))


def test_orb_short_stopped_at_first_bar_high():
    closes, opens = [98, 97, 101], [100, 98, 97]
    highs = [100.5, 98.25, 101.5]
    day = rth_day("2026-12-01", closes, opens=opens, highs=highs)
    (t,) = rb.orb5("MNQ", rb.sessions(day))
    assert t["side"] == "Sell" and t["reason"] == "stop"
    assert t["exit"] == 100.5 + 2 * TICK
    assert t["r"] < -1                                               # costs on top of 1R


def test_orb_doji_skips_the_day():
    day = rth_day("2026-12-01", [100, 101], opens=[100, 100])
    assert rb.orb5("MNQ", rb.sessions(day)) == []


def test_orb_holds_to_close_without_stop_or_target():
    closes, opens, lows = [101, 101.5, 103], [100, 101, 101.5], [99.75, 100.9, 101.25]
    (t,) = rb.orb5("MNQ", rb.sessions(rth_day("2026-12-01", closes, opens=opens, lows=lows)))
    assert t["reason"] == "close" and t["exit_time"] == "16:00"


# ── 2 & 3. last-half-hour momentum ───────────────────────────────────────────

def test_rest_of_day_trades_sign_of_return_to_1530():
    d1 = rth_day("2026-12-01", [100])
    up = [100] * 71 + [105] * 7                    # 15:25 bar closes 105 > prev close 100
    d2 = rth_day("2026-12-02", up)
    trades = rb.rest_of_day("MNQ", rb.sessions(frame(d1, d2)))
    (t,) = trades
    assert t["side"] == "Buy" and t["entry_time"] == "15:30" and t["exit_time"] == "16:00"


def test_first_half_uses_return_to_1000():
    d1 = rth_day("2026-12-01", [100])
    d2 = rth_day("2026-12-02", [99] * 6 + [104] * 72)      # down at 10:00, up later
    (t,) = rb.first_half("MNQ", rb.sessions(frame(d1, d2)))
    assert t["side"] == "Sell"
    (t2,) = rb.rest_of_day("MNQ", rb.sessions(frame(d1, d2)))
    assert t2["side"] == "Buy"


def test_last_half_hour_needs_a_previous_close():
    assert rb.rest_of_day("MNQ", rb.sessions(rth_day("2026-12-01", [100]))) == []


# ── 5. VWAP trend ────────────────────────────────────────────────────────────

def test_vwap_trend_flips_on_a_close_across_vwap():
    closes = [101, 102, 103, 104] + [90] * 74      # above VWAP, then well below
    trades = rb.vwap_trend("MNQ", rb.sessions(rth_day("2026-12-01", closes)))
    assert [t["side"] for t in trades] == ["Buy", "Sell"]
    assert trades[0]["reason"] == "flip" and trades[1]["reason"] == "close"
    assert trades[0]["exit_time"] == trades[1]["entry_time"]


def test_vwap_random_merges_same_side_stretches():
    closes = ([105] * 3 + [95] * 3) * 13
    ss = rb.sessions(rth_day("2026-12-01", closes))
    for seed in range(10):
        trades = rb.vwap_trend("MNQ", ss, random.Random(seed))
        sides = [t["side"] for t in trades]
        assert all(a != b for a, b in zip(sides, sides[1:]))


# ── 1. Noise area ────────────────────────────────────────────────────────────

def _quiet_days(n, start="2026-11-02"):
    days = pd.bdate_range(start, periods=n)
    return [rth_day(d.strftime("%Y-%m-%d"), [100.0, 100.1] * 39, opens=[100.0] * 78) for d in days]


def test_noise_area_needs_14_days_of_history():
    assert rb.noise_area("MNQ", rb.sessions(frame(*_quiet_days(14)))) == []


def test_noise_area_breakout_goes_long_at_next_bar_open():
    quiet = _quiet_days(14)
    day = pd.bdate_range("2026-11-02", periods=15)[-1].strftime("%Y-%m-%d")
    closes = [100.0] * 5 + [103.0] * 73            # 10:00 close (bar 09:55) well above band
    trades = rb.noise_area("MNQ", rb.sessions(frame(*quiet, rth_day(day, closes))))
    (t,) = trades
    assert t["side"] == "Buy" and t["entry_time"] == "10:00" and t["reason"] == "close"


def test_noise_area_trailing_stop_exits_long():
    quiet = _quiet_days(14)
    day = pd.bdate_range("2026-11-02", periods=15)[-1].strftime("%Y-%m-%d")
    closes = [100.0] * 5 + [103.0] * 6 + [100.05] * 67   # back inside the band by 10:30
    (t,) = rb.noise_area("MNQ", rb.sessions(frame(*quiet, rth_day(day, closes))))
    assert t["reason"] == "trail" and t["exit_time"] == "10:30"


# ── metrics, benchmark, CLI ──────────────────────────────────────────────────

def test_stats_and_split():
    tr = [{"net_pnl": 10.0, "day": pd.Timestamp("2026-01-05").date(), "r": None},
          {"net_pnl": -4.0, "day": pd.Timestamp("2026-09-05").date(), "r": None}]
    s = rb.stats(tr)
    assert s["net"] == 6.0 and s["win_rate"] == 0.5 and s["profit_factor"] == 2.5
    a, b = rb.split_stats(tr, pd.Timestamp("2026-08-01").date())
    assert a["net"] == 10.0 and b["net"] == -4.0


def test_random_runs_are_deterministic():
    ss = {s: rb.sessions(df) for s, df in synth(days=10).items()}
    assert rb.random_runs(rb.orb5, ss, 3) == rb.random_runs(rb.orb5, ss, 3)


def test_cli_runs_all_five(tmp_path, capsys):
    for s, df in synth(days=30).items():
        df.to_csv(tmp_path / f"{s}_5min.csv")
    rb.main(["--data-dir", str(tmp_path), "--random", "2"])
    out = capsys.readouterr().out
    for label, _ in rb.STRATEGIES.values():
        assert label in out
    assert "ranking by net P&L" in out


def test_cli_without_data_explains(tmp_path):
    with pytest.raises(SystemExit, match="fetch-databento"):
        rb.main(["--data-dir", str(tmp_path)])
