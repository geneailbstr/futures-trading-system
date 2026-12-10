"""
tests/test_backtest.py — the backtester replays the live rules faithfully.

Synthetic bars (tests/synth_bars.py) exercise the full pipeline; hand-placed
signals pin each guardrail. No network: the tastytrade fetch is stubbed with
the recorded MNQ fixture.
"""

import os
import random

import pandas as pd
import pytest

import backtest
import config
import simulator
import tt_marketdata
from tests.synth_bars import synth

ET = backtest.ET


@pytest.fixture(scope="module")
def markets():
    return {s: backtest.Market.build(df) for s, df in synth(days=8).items()}


@pytest.fixture(scope="module")
def events(markets):
    return backtest.generate_events(markets, progress=False)


def utc(et_str):
    """'2026-12-01 10:00' ET -> naive UTC Timestamp."""
    return pd.Timestamp(et_str, tz=ET).tz_convert("UTC").tz_localize(None)


def sig(markets, sym, close_utc, direction="Buy", risk=40.0, rr=1.5):
    px = float(markets[sym].df5.loc[close_utc - backtest.BAR, "close"])
    s = 1 if direction == "Buy" else -1
    return {"direction": direction, "entry": px, "risk": risk,
            "stop": px - s * risk, "target1": px + s * risk * rr}


# ── whole pipeline on synthetic data ─────────────────────────────────────────

def test_pipeline_respects_live_rules(markets, events):
    res = backtest.execute(markets, events)
    assert res.trades, "synthetic trends should produce at least one trade"
    by_sym = {}
    for t in res.trades:
        et_open = t["opened_utc"].tz_localize("UTC").tz_convert(ET)
        et_close = t["closed_utc"].tz_localize("UTC").tz_convert(ET)
        assert backtest._eligible(et_open)
        assert et_close.strftime("%H:%M") <= config.FORCE_CLOSE_TIME
        assert t["qty"] <= config.LIVE_MAX_CONTRACTS
        by_sym.setdefault(t["symbol"], []).append(t)
    for trades in by_sym.values():
        trades.sort(key=lambda t: t["opened_utc"])
        for a, b in zip(trades, trades[1:]):
            assert b["opened_utc"] >= a["closed_utc"]                       # one at a time
            assert b["opened_utc"] - a["opened_utc"] >= pd.Timedelta(minutes=30)  # cooldown
    per_day = pd.Series([t["day"] for t in res.trades]).value_counts()
    assert per_day.max() <= config.MAX_TRADES_PER_DAY


def test_every_event_is_at_an_eligible_time(events):
    for close_utc in events:
        assert backtest._eligible(close_utc.tz_localize("UTC").tz_convert(ET))


def test_pnl_arithmetic(markets, events):
    for t in backtest.execute(markets, events).trades:
        pv = config.CONTRACT_SPECS[t["symbol"]]
        sign = 1 if t["direction"] == "Buy" else -1
        expected = (t["exit"] - t["entry"]) * sign * pv * t["qty"] \
            - simulator.round_trip_commission(t["symbol"], t["qty"])
        assert t["net_pnl"] == pytest.approx(round(expected, 2))


# ── time gates ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("et_time, ok", [
    ("2026-12-01 09:40", False),   # opening range
    ("2026-12-01 09:45", True),
    ("2026-12-01 11:00", True),
    ("2026-12-01 12:00", False),   # midday
    ("2026-12-01 15:40", True),
    ("2026-12-01 15:45", False),   # force-close time
    ("2026-12-04 14:05", False),   # Friday after 14:00
    ("2026-12-05 10:00", False),   # Saturday
])
def test_eligible_times(et_time, ok):
    assert backtest._eligible(pd.Timestamp(et_time, tz=ET)) is ok


# ── guardrails, one at a time ────────────────────────────────────────────────

def test_disagreeing_symbols_are_both_skipped(markets):
    t = utc("2026-12-01 10:00")
    ev = {t: {"MNQ": sig(markets, "MNQ", t, "Buy"), "MES": sig(markets, "MES", t, "Sell", risk=10)}}
    res = backtest.execute(markets, ev)
    assert res.trades == [] and res.blocked == {"MNQ/MES disagree": 1}


@pytest.fixture
def big_budget(monkeypatch):
    """Wide test stops would trip the worst-case stop-risk budget (correctly)."""
    monkeypatch.setattr(config, "SAFETY_DAILY_LOSS_BUDGET", 1e9)


def test_cooldown_and_open_position(markets, big_budget):
    t1, t2, t3 = utc("2026-12-01 10:00"), utc("2026-12-01 10:10"), utc("2026-12-01 10:50")
    ev = {t1: {"MNQ": sig(markets, "MNQ", t1, risk=500)},       # wide: stays open a while
          t2: {"MNQ": sig(markets, "MNQ", t2)}}
    res = backtest.execute(markets, ev)
    assert res.blocked.get("position already open") == 1
    first_close = res.trades[0]["closed_utc"]
    ev2 = {t1: {"MNQ": sig(markets, "MNQ", t1, risk=1.0, rr=1.5)},  # tiny: closes at once
           t2: {"MNQ": sig(markets, "MNQ", t2)}, t3: {"MNQ": sig(markets, "MNQ", t3)}}
    res2 = backtest.execute(markets, ev2)
    assert res2.blocked.get("cooldown") == 1                    # t2 is 10 min after t1
    assert len(res2.trades) == 2                                # t1 and t3
    assert first_close > t2


def test_default_budget_blocks_a_wide_stop(markets):
    # 1 MNQ, 200-pt stop: dollar_sl $400; if PMT read it as points the loss
    # would be $800 — over the $500 budget, so live would refuse it too.
    t = utc("2026-12-01 10:00")
    res = backtest.execute(markets, {t: {"MNQ": sig(markets, "MNQ", t, risk=200)}})
    assert res.trades == [] and res.blocked == {"safety stop-risk budget": 1}


def test_safety_budget_blocks_entries(markets, monkeypatch):
    monkeypatch.setattr(config, "SAFETY_DAILY_LOSS_BUDGET", 100.0)
    t1, t2 = utc("2026-12-01 10:00"), utc("2026-12-01 13:45")
    ev = {t1: {"MNQ": sig(markets, "MNQ", t1, risk=1.0)},
          t2: {"MNQ": sig(markets, "MNQ", t2, risk=30.0)}}     # worst case $120 > budget
    res = backtest.execute(markets, ev)
    assert res.blocked.get("safety stop-risk budget") == 1


def test_open_trade_is_closed_at_1545(markets, big_budget):
    t = utc("2026-12-01 15:00")
    res = backtest.execute(markets, {t: {"MNQ": sig(markets, "MNQ", t, risk=2000)}})
    (trade,) = res.trades
    assert trade["reason"] == "eod"
    assert trade["closed_utc"].tz_localize("UTC").tz_convert(ET).strftime("%H:%M") == "15:45"


def test_vwap_trail_has_no_fixed_target(markets, big_budget):
    t = utc("2026-12-01 10:00")
    res = backtest.execute(markets, {t: {"MNQ": sig(markets, "MNQ", t, risk=200)}}, "vwap_trail")
    assert res.trades[0]["reason"] in ("stop", "eod")


def test_random_benchmark_is_deterministic(markets, events):
    assert backtest.random_benchmark(markets, events, 3) == \
        backtest.random_benchmark(markets, events, 3)


def test_to_side_mirrors_the_bracket():
    s = {"direction": "Buy", "entry": 100.0, "risk": 10.0, "stop": 90.0, "target1": 115.0}
    f = backtest._to_side(s, "Sell")
    assert f["stop"] == 110.0 and f["target1"] == pytest.approx(85.0)


# ── metrics ──────────────────────────────────────────────────────────────────

def _daily(values):
    return pd.Series(values, index=pd.date_range("2026-12-01", periods=len(values)).date)


def test_eval_pass_and_fail():
    e = backtest.eval_attempts(_daily([800, 800]))
    assert e["pass"] == 0.5 and e["median_days_to_pass"] == 2     # from day 1 only
    e = backtest.eval_attempts(_daily([-600, -500]))
    assert e["fail"] == 0.5                                       # -1,100 by day 2


def test_eval_max_loss_trails_the_best_eod_balance():
    # +900 then -950: floor trailed to -100, balance -50... then -100 more -> fail
    e = backtest.eval_attempts(_daily([900, -950, -100]))
    assert e["fail"] > 0


def test_summarize():
    trades = [{"net_pnl": 100.0, "r": 1.5, "day": "d1", "reason": "target"},
              {"net_pnl": -50.0, "r": -1.0, "day": "d1", "reason": "stop"},
              {"net_pnl": -50.0, "r": -1.0, "day": "d2", "reason": "stop"}]
    s = backtest.summarize(trades)
    assert s["trades"] == 3 and s["win_rate"] == pytest.approx(1 / 3)
    assert s["profit_factor"] == pytest.approx(1.0) and s["net"] == 0
    assert s["losing_streak"] == 2 and s["max_dd_eod"] == -50


def test_parse_sets():
    assert backtest.parse_sets(["PROFIT_TARGET_1=2.0", "VWAP_MODE=rolling"]) == \
        {"PROFIT_TARGET_1": 2.0, "VWAP_MODE": "rolling"}
    with pytest.raises(SystemExit):
        backtest.parse_sets(["NOT_A_SETTING=1"])


def test_overrides_are_restored():
    before = config.PROFIT_TARGET_1
    with backtest.overrides({"PROFIT_TARGET_1": 9.0}):
        assert config.PROFIT_TARGET_1 == 9.0
    assert config.PROFIT_TARGET_1 == before


# ── fetch (stubbed) and CLI ──────────────────────────────────────────────────

def test_fetch_writes_closed_bars_only(tmp_path, monkeypatch):
    rec = pd.read_csv(os.path.join(os.path.dirname(__file__), "fixtures", "mnq_5min_recorded.csv"),
                      index_col="timestamp", parse_dates=True)
    now_ms = int(pd.Timestamp.now(tz="UTC").timestamp() * 1000)
    shift = now_ms - 120_000 - int(rec.index[-1].timestamp() * 1000)
    candles = {int(ts.timestamp() * 1000) + shift: r.to_dict() for ts, r in rec.iterrows()}

    async def fake_stream(*a, **kw):
        return {"MNQ": candles}
    monkeypatch.setattr(tt_marketdata, "_resolve_front_month", lambda s: "/MNQZ26:XCME")
    monkeypatch.setattr(tt_marketdata, "_get_quote_token", lambda: ("tok", "wss://x"))
    monkeypatch.setattr(tt_marketdata, "_stream", fake_stream)
    out = backtest.fetch_history(["MNQ"], 5, str(tmp_path))
    assert len(out["MNQ"]) == len(rec) - 1                    # forming bar dropped
    assert (tmp_path / "MNQ_5min.csv").exists()


def test_cli_compare_runs(tmp_path, capsys):
    for s, df in synth(days=4).items():
        df.to_csv(tmp_path / f"{s}_5min.csv")
    backtest.main(["--data-dir", str(tmp_path), "--compare", "--random", "2"])
    out = capsys.readouterr().out
    for label, _, _ in backtest.COMPARE:
        assert label in out
    assert "Builder 25K" in out or "trades: 0" in out


def test_cli_without_data_explains(tmp_path):
    with pytest.raises(SystemExit, match="--fetch"):
        backtest.main(["--data-dir", str(tmp_path)])


# ── Databento loader (stub client: no network, no credits) ───────────────────

class _FakeDatabento:
    def __init__(self, cost=1.25):
        self.cost, self.requests = cost, []
        outer = self

        class Meta:
            def get_dataset_range(self, dataset):
                return {"start": "2010-06-06T00:00:00Z", "end": "2026-12-09T00:00:00Z"}

            def get_cost(self, **kw):
                outer.quote = kw
                return outer.cost

        class TS:
            def get_range(self, **kw):
                outer.requests.append(kw)

                class Store:
                    def to_df(self_inner):
                        idx = pd.date_range("2026-12-08 15:00", periods=12, freq="1min", tz="UTC",
                                            name="ts_event")
                        idx = idx.delete(6)                      # a minute with no trades
                        px = [100.0 + i for i in range(len(idx))]
                        return pd.DataFrame({"open": px, "high": [p + 1 for p in px],
                                             "low": [p - 1 for p in px], "close": px,
                                             "volume": [10] * len(idx), "symbol": "MNQZ6"},
                                            index=idx)
                return Store()

        self.metadata, self.timeseries = Meta(), TS()


def test_databento_builds_5min_bars(tmp_path):
    fake = _FakeDatabento()
    out = backtest.fetch_databento(["MNQ"], 30, str(tmp_path), client=fake)
    df = out["MNQ"]
    assert list(df.index) == [pd.Timestamp("2026-12-08 15:00"), pd.Timestamp("2026-12-08 15:05"),
                              pd.Timestamp("2026-12-08 15:10")]
    first = df.iloc[0]
    assert (first["open"], first["high"], first["low"], first["close"], first["volume"]) == \
        (100.0, 105.0, 99.0, 104.0, 50.0)
    assert df.iloc[1]["volume"] == 40.0                 # 15:06 had no trades
    assert df.index.tz is None                          # naive UTC, like tastytrade data
    assert (tmp_path / "MNQ_5min.csv").exists()
    assert fake.quote["symbols"] == ["MNQ.v.0"] and fake.quote["schema"] == "ohlcv-1m"
    assert fake.quote["end"] == "2026-12-09" and fake.quote["start"] == "2026-11-09"


def test_databento_stops_above_cost_cap(tmp_path):
    fake = _FakeDatabento(cost=12.0)
    with pytest.raises(SystemExit, match="--yes"):
        backtest.fetch_databento(["MNQ"], 365, str(tmp_path), max_cost=5.0, client=fake)
    assert fake.requests == []                          # nothing downloaded
    backtest.fetch_databento(["MNQ"], 365, str(tmp_path), max_cost=5.0, yes=True, client=fake)
    assert len(fake.requests) == 1


def test_databento_needs_a_key(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATABENTO_API_KEY", None, raising=False)
    with pytest.raises(SystemExit, match="DATABENTO_API_KEY"):
        backtest.fetch_databento(["MNQ"], 30, str(tmp_path))


def test_random_benchmark_uses_the_same_overrides(tmp_path, monkeypatch):
    for s, df in synth(days=4).items():
        df.to_csv(tmp_path / f"{s}_5min.csv")
    seen = []
    real = backtest.random_benchmark

    def spy(markets, events, seeds, exit_mode="target"):
        seen.append((config.SAFETY_SL_MODE, exit_mode))
        return real(markets, events, seeds, exit_mode)
    monkeypatch.setattr(backtest, "random_benchmark", spy)
    monkeypatch.setattr(backtest, "summarize", lambda t: {"trades": len(t), "avg_r": 0.0})
    monkeypatch.setattr(backtest, "_fmt", lambda s: [])
    backtest.main(["--data-dir", str(tmp_path), "--set", "SAFETY_SL_MODE=usd_per_order",
                   "--exit", "vwap_trail", "--random", "1"])
    assert seen == [("usd_per_order", "vwap_trail")]
    assert config.SAFETY_SL_MODE == "unverified"          # restored afterwards


def test_databento_downloads_a_year_at_a_time(tmp_path):
    fake = _FakeDatabento(cost=1.0)
    backtest.fetch_databento(["MNQ"], 800, str(tmp_path), client=fake)
    assert len(fake.requests) == 3                       # 366 + 366 + 68 days
    spans = [(r["start"], r["end"]) for r in fake.requests]
    assert spans[0][0] == fake.quote["start"] and spans[-1][1] == fake.quote["end"]
    assert all(a[1] == b[0] for a, b in zip(spans, spans[1:]))   # contiguous, no gaps
