"""
tests/test_cooldown.py — the per-symbol trade cooldown in bot.trading_loop().

On 2026-07-20 the bot fired the same MNQ/MES short three times within minutes.
The cooldown allows one trade per symbol per TRADE_COOLDOWN_MINUTES.

Live-mode loop with every outside call stubbed: pmt.send_trade is replaced, so
nothing is ever sent. The signal comes from the recorded MNQ fixture.
"""

import os
import time

import pandas as pd
import pytest

import bot
import config
import strategy

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures")
BARS_5 = pd.read_csv(os.path.join(FIXTURE_DIR, "mnq_5min_recorded.csv"),
                     index_col="timestamp", parse_dates=True)
LONG_SIGNAL_IDX = 35   # real confirmed Buy in the recording (see test_strategy.py)


class FakeRisk:
    def check_daily_limits(self):
        return True, ""

    def approaching_daily_limit(self):
        return False

    def calculate_position_size(self, **kw):
        return 1


class FakeLedger:
    def record_entry(self, *a, **kw):
        return "key"

    def save(self, *a, **kw):
        pass


class FakeGate:
    ledger = FakeLedger()

    def check_entry(self, intent, live):
        class Ok:
            def __bool__(self):
                return True
        return Ok()


@pytest.fixture
def loop(monkeypatch):
    sends = []

    def fake_send(**kw):
        sends.append(kw["symbol"])
        return loop.send_result

    loop.send_result = True
    monkeypatch.setattr(config, "SIMULATION_MODE", False)
    monkeypatch.setattr(config, "INSTRUMENTS", ["MNQ"])
    monkeypatch.setattr(config, "USE_CORRELATION", False)
    monkeypatch.setattr(config, "MORNING_START", "00:00")
    monkeypatch.setattr(config, "OPENING_RANGE_MINUTES", 0)
    monkeypatch.setattr(bot, "session_active", True)
    monkeypatch.setattr(bot, "gap_detected", False)
    monkeypatch.setattr(bot, "risk_manager", FakeRisk())
    monkeypatch.setattr(bot, "GATE", FakeGate())
    monkeypatch.setattr(bot, "_last_trade_time", {})
    monkeypatch.setattr(bot.pmt, "send_trade", fake_send)
    monkeypatch.setattr(bot.logger, "print_trade_signal", lambda *a: None)
    monkeypatch.setattr(bot.logger, "print_status", lambda *a: None)
    monkeypatch.setattr(bot.sentiment, "sentiment_allows_trade", lambda *a: True)
    monkeypatch.setattr(bot.cal, "get_current_restriction",
                        lambda: {"restricted": False, "action": None, "risk_factor": 1.0})
    monkeypatch.setattr(bot.cal, "next_event_info", lambda: None)
    monkeypatch.setattr(strategy, "in_trading_window", lambda: True)
    monkeypatch.setattr(strategy, "past_friday_cutoff", lambda: False)

    real_signal = strategy.generate_signal(BARS_5.iloc[: LONG_SIGNAL_IDX + 1].copy(),
                                           BARS_5.iloc[: LONG_SIGNAL_IDX + 1].copy(),
                                           "MNQ", None, None, verbose=False)
    assert real_signal is not None
    monkeypatch.setattr(bot.marketdata, "get_bars", lambda *a, **kw: BARS_5)
    monkeypatch.setattr(strategy, "generate_signal", lambda *a, **kw: real_signal)
    loop.sends = sends
    return loop


def test_second_signal_inside_cooldown_is_skipped(loop, capsys):
    bot.trading_loop()
    bot.trading_loop()
    assert loop.sends == ["MNQ"]
    assert "cooldown active" in capsys.readouterr().out


def test_trades_again_once_cooldown_has_passed(loop):
    bot.trading_loop()
    bot._last_trade_time["MNQ"] = time.time() - config.TRADE_COOLDOWN_MINUTES * 60 - 1
    bot.trading_loop()
    assert loop.sends == ["MNQ", "MNQ"]


def test_failed_send_does_not_start_cooldown(loop):
    loop.send_result = False
    bot.trading_loop()
    bot.trading_loop()
    assert loop.sends == ["MNQ", "MNQ"]
    assert "MNQ" not in bot._last_trade_time


def test_cooldown_is_per_symbol(loop):
    bot._last_trade_time["MES"] = time.time()   # MES just traded; MNQ is free
    bot.trading_loop()
    assert loop.sends == ["MNQ"]


def test_cooldown_default_is_thirty_minutes():
    assert config.TRADE_COOLDOWN_MINUTES == 30
