"""
tests/test_tv_marketdata.py — marketdata.get_bars() with LIVE_FEED = "tradingview",
and what the safety gate concludes from those bars.
"""

import pandas as pd
import pytest

import config
import marketdata
import safety
import tv_feed


def seed(store, symbol, minutes_ago_last, n=60):
    """n consecutive 5-min bars whose last bar closed `minutes_ago_last` minutes ago."""
    now = pd.Timestamp.now(tz="UTC")
    last_start = (now - pd.Timedelta(minutes=minutes_ago_last + 5)).floor("5min")
    for k in range(n):
        start = last_start - pd.Timedelta(minutes=5 * (n - 1 - k))
        px = 21000.0 + k
        store.append({"symbol": symbol, "time": int(start.timestamp()), "open": px,
                      "high": px + 2, "low": px - 2, "close": px + 1, "volume": 100.0})


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LIVE_FEED", "tradingview")
    monkeypatch.setattr(config, "USE_REAL_DATA", True)
    monkeypatch.setattr(config, "SIMULATION_MODE", True)
    monkeypatch.setattr(config, "TV_BAR_DIR", str(tmp_path / "tv_bars"))
    monkeypatch.setattr(marketdata, "_cache", {})
    settings = safety.SafetySettings.from_config(config)
    settings = safety.SafetySettings(**{**vars(settings), "halt_file": tmp_path / "HALT",
                                        "lock_file": tmp_path / ".lock"})
    guard = safety.FeedGuard(settings)
    marketdata.set_feed_guard(guard)
    yield tv_feed.BarStore(config.TV_BAR_DIR), guard
    marketdata.set_feed_guard(None)


def fake_proxy(*_args, **_kw):
    idx = pd.date_range(end=pd.Timestamp.now(tz="UTC").floor("5min"), periods=40, freq="5min")
    return pd.DataFrame({"open": 600.0, "high": 601.0, "low": 599.0, "close": 600.5,
                         "volume": 1.0}, index=idx.tz_localize(None))


def test_both_real_feeds_are_trusted_and_tastytrade_is_default():
    assert "tradingview" in config.SAFETY_ALLOWED_SOURCES
    assert "dxlink" in config.SAFETY_ALLOWED_SOURCES
    assert config.LIVE_FEED == "tastytrade"


def test_fresh_tradingview_bars_pass_the_gate(env):
    store, guard = env
    for sym in ("MNQ", "MES"):
        seed(store, sym, minutes_ago_last=0)
    df = marketdata.get_bars("MNQ", "5min", 50)
    assert len(df) == 50 and df["close"].iloc[-1] > 21000      # real futures level, not ETF
    marketdata.get_bars("MES", "5min", 50)
    assert guard.problems() == []
    df15 = marketdata.get_bars("MNQ", "15min", 10)
    assert len(df15) == 10


def test_stale_bars_are_served_but_block_live_entries(env, monkeypatch):
    store, guard = env
    monkeypatch.setattr(config, "SIMULATION_MODE", False)
    for sym in ("MNQ", "MES"):
        seed(store, sym, minutes_ago_last=30)                  # alerts expired / receiver down
        marketdata.get_bars(sym, "5min", 50)
    problems = guard.problems()
    assert len(problems) == 2 and all("delayed or stalled" in p for p in problems)


def test_live_mode_refuses_proxy_when_store_empty(env, monkeypatch):
    monkeypatch.setattr(config, "SIMULATION_MODE", False)
    monkeypatch.setattr(marketdata, "_get_bars_yfinance", fake_proxy)
    with pytest.raises(RuntimeError, match="refusing to fall back to proxy"):
        marketdata.get_bars("MNQ", "5min", 50)


def test_observe_mode_falls_back_to_proxy_as_observe_only(env, monkeypatch):
    _, guard = env
    monkeypatch.setattr(marketdata, "_get_bars_yfinance", fake_proxy)
    for sym in ("MNQ", "MES"):
        df = marketdata.get_bars(sym, "5min", 30)
        assert df["close"].iloc[-1] == 600.5
    assert any("observe-only" in p for p in guard.problems())


def test_daily_bars_still_use_historical_path(env, monkeypatch):
    calls = []
    monkeypatch.setattr(marketdata, "_get_bars_tradingview",
                        lambda *a: calls.append(a) or None)
    monkeypatch.setattr(marketdata, "_get_bars_yfinance", fake_proxy)
    monkeypatch.setattr(marketdata, "DATABENTO_KEY", None)
    marketdata.get_bars("MNQ", "1day", 5)
    assert calls == []


def test_tastytrade_switch_still_routes_to_dxlink(env, monkeypatch):
    import types
    import sys
    monkeypatch.setattr(config, "LIVE_FEED", "tastytrade")
    fake_tt = types.SimpleNamespace(get_bars_tastytrade=lambda s, tf, n: fake_proxy())
    monkeypatch.setitem(sys.modules, "tt_marketdata", fake_tt)
    _, guard = env
    marketdata.get_bars("MNQ", "5min", 30)
    assert guard._active_source == "dxlink"


def test_status_label_tells_the_truth(env):
    store, _ = env
    assert "TradingView" in marketdata.data_source_status()
    assert "none yet" in marketdata.data_source_status()
    seed(store, "MNQ", minutes_ago_last=0, n=3)
    assert "MNQ 20" in marketdata.data_source_status()
