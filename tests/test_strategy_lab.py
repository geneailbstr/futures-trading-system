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
