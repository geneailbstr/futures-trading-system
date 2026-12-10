"""
tests/test_simulator_exits.py — sim positions exit on stop, target or the EOD close.

Before this, every sim trade was booked at target1 the instant the signal
fired, so the simulator could not record a loss. These tests pin the new
rules: later closed bars decide the exit, and when a bar can't tell us the
order of events the worse outcome is assumed.
"""

import os

import pandas as pd
import pytest

import bot
import config
import simulator
import strategy

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures")
BARS_5 = pd.read_csv(os.path.join(FIXTURE_DIR, "mnq_5min_recorded.csv"),
                     index_col="timestamp", parse_dates=True)
BARS_15 = pd.read_csv(os.path.join(FIXTURE_DIR, "mnq_15min_recorded.csv"),
                      index_col="timestamp", parse_dates=True)
LONG_SIGNAL_IDX = 35    # real confirmed Buy in the recording (see test_strategy.py)
SHORT_SIGNAL_IDX = 39   # real confirmed Sell

PV = config.CONTRACT_SPECS["MNQ"]
TICK = simulator.TICK_SIZE["MNQ"]


@pytest.fixture
def sim(tmp_path, monkeypatch):
    monkeypatch.setattr(simulator, "STATE_FILE", str(tmp_path / "sim_state.json"))
    return simulator.TradeSimulator()


T0 = pd.Timestamp("2026-12-10 15:00:00")          # naive UTC, like tastytrade


def bars(*ohlc, start=T0):
    idx = pd.date_range(start, periods=len(ohlc), freq="5min", name="timestamp")
    return pd.DataFrame(ohlc, index=idx, columns=["open", "high", "low", "close"]).assign(volume=1.0)


def open_long(sim, entry=100.0, stop=90.0, target=120.0, qty=1):
    return sim.open_position("MNQ", "Buy", entry, stop, target, qty,
                             entry_after=T0.tz_localize("UTC").timestamp())


def open_short(sim, entry=100.0, stop=110.0, target=80.0, qty=1):
    return sim.open_position("MNQ", "Sell", entry, stop, target, qty,
                             entry_after=T0.tz_localize("UTC").timestamp())


def net(points, qty=1):
    return round(points * PV * qty - sim_commission(qty), 2)


def sim_commission(qty):
    return round(simulator.COMMISSION_PER_SIDE["MNQ"] * 2 * qty, 2)


# ── opening ──────────────────────────────────────────────────────────────────

def test_open_books_nothing(sim):
    open_long(sim)
    assert sim.has_position("MNQ")
    assert sim.state["balance"] == 25_000
    assert sim.trades_today == []


def test_entry_fill_has_one_tick_slippage(sim):
    assert open_long(sim)["fill_price"] == 100.0 + TICK
    sim.close_position("MNQ")
    assert open_short(sim)["fill_price"] == 100.0 - TICK


# ── long exits ───────────────────────────────────────────────────────────────

def test_long_target(sim):
    open_long(sim)
    t = sim.update_position("MNQ", bars((101, 110, 99, 105), (105, 121, 104, 118)))
    assert t["exit_reason"] == "target" and t["exit_price"] == 120.0
    assert t["net_pnl"] == net(120.0 - (100.0 + TICK))
    assert not sim.has_position("MNQ")


def test_long_stop_has_two_ticks_slippage(sim):
    open_long(sim)
    t = sim.update_position("MNQ", bars((99, 101, 89, 92)))
    assert t["exit_reason"] == "stop" and t["exit_price"] == 90.0 - 2 * TICK
    assert t["net_pnl"] < 0
    assert t["net_pnl"] == net((90.0 - 2 * TICK) - (100.0 + TICK))


def test_stop_and_target_in_one_bar_counts_as_stop(sim):
    open_long(sim)
    t = sim.update_position("MNQ", bars((100, 125, 85, 110)))
    assert t["exit_reason"] == "stop"


def test_gap_below_stop_fills_at_the_open(sim):
    open_long(sim)
    t = sim.update_position("MNQ", bars((101, 104, 99, 103), (85, 88, 84, 86)))
    assert t["exit_reason"] == "stop" and t["exit_price"] == 85.0 - 2 * TICK


def test_no_exit_keeps_position_and_tracks_prices(sim):
    open_long(sim)
    assert sim.update_position("MNQ", bars((101, 112, 95, 108), (108, 115, 104, 111))) is None
    pos = sim.state["open_positions"]["MNQ"]
    assert pos["last_price"] == 111 and pos["peak_price"] == 115


def test_bars_before_entry_are_ignored(sim):
    open_long(sim)
    before = bars((100, 101, 50, 100), start=T0 - pd.Timedelta(minutes=5))   # would stop out
    assert sim.update_position("MNQ", before) is None
    assert sim.has_position("MNQ")


def test_tz_aware_bars_line_up(sim):
    open_long(sim)
    aware = bars((99, 101, 89, 92)).tz_localize("UTC").tz_convert("America/New_York")
    assert sim.update_position("MNQ", aware)["exit_reason"] == "stop"


# ── short exits ──────────────────────────────────────────────────────────────

def test_short_target(sim):
    open_short(sim)
    t = sim.update_position("MNQ", bars((99, 101, 79, 81)))
    assert t["exit_reason"] == "target" and t["exit_price"] == 80.0
    assert t["net_pnl"] == net((100.0 - TICK) - 80.0)


def test_short_stop(sim):
    open_short(sim)
    t = sim.update_position("MNQ", bars((101, 111, 99, 108)))
    assert t["exit_reason"] == "stop" and t["exit_price"] == 110.0 + 2 * TICK


def test_short_both_in_one_bar_counts_as_stop(sim):
    open_short(sim)
    assert sim.update_position("MNQ", bars((100, 115, 75, 90)))["exit_reason"] == "stop"


# ── market closes ────────────────────────────────────────────────────────────

def test_eod_close_at_last_price_with_slippage(sim):
    open_long(sim)
    sim.update_position("MNQ", bars((101, 110, 99, 105)))
    t = sim.close_position("MNQ", reason="eod")
    assert t["exit_reason"] == "eod" and t["exit_price"] == 105 - TICK


def test_close_with_nothing_open_is_harmless(sim):
    assert sim.close_position("MNQ") is None


# ── persistence and legacy path ──────────────────────────────────────────────

def test_open_position_survives_restart(sim):
    open_long(sim)
    again = simulator.TradeSimulator()          # same tmp STATE_FILE
    assert again.has_position("MNQ")
    assert again.update_position("MNQ", bars((99, 101, 89, 92)))["exit_reason"] == "stop"


def test_record_trade_still_books_immediately(sim):
    t = sim.record_trade("MNQ", "Buy", 100.0, 110.0, 1, exit_reason="target")
    assert t["exit_price"] == 110.0 and sim.trades_today == [t]


# ── replay of the recorded MNQ session ───────────────────────────────────────

def _first_exit_bar(direction, stop, target, after):
    """Independent check: first bar after entry touching stop or target."""
    later = BARS_5[BARS_5.index >= after]
    if direction == "Buy":
        hit = later[(later["low"] <= stop) | (later["high"] >= target)]
    else:
        hit = later[(later["high"] >= stop) | (later["low"] <= target)]
    return None if hit.empty else hit.index[0]


@pytest.mark.parametrize("idx", [LONG_SIGNAL_IDX, SHORT_SIGNAL_IDX])
def test_recorded_signal_resolves_on_the_right_bar(sim, idx):
    sub5 = BARS_5.iloc[: idx + 1]
    sub15 = BARS_15[BARS_15.index <= sub5.index[-1]]
    sig = strategy.generate_signal(sub5.copy(), sub15.copy(), "MNQ", None, None, verbose=False)
    after = sub5.index[-1] + pd.Timedelta(minutes=5)

    sim.open_position("MNQ", sig["direction"], sig["entry"], sig["stop"], sig["target1"], 1,
                      entry_after=bot._bar_close_epoch(sub5))
    trade = sim.update_position("MNQ", BARS_5)
    expected = _first_exit_bar(sig["direction"], sig["stop"], sig["target1"], after)

    if expected is None:
        assert trade is None and sim.has_position("MNQ")
    else:
        assert trade["exit_bar"] == str(expected)
        assert trade["exit_reason"] in ("stop", "target")


# ── bot wiring ───────────────────────────────────────────────────────────────

class _Kill:
    def state(self):
        return None


class _Gate:
    kill = _Kill()

    def check_entry(self, intent, live):
        class Ok:
            def __bool__(self):
                return True
        return Ok()


@pytest.fixture
def sim_loop(sim, monkeypatch):
    monkeypatch.setattr(config, "SIMULATION_MODE", True)
    monkeypatch.setattr(config, "INSTRUMENTS", ["MNQ"])
    monkeypatch.setattr(config, "USE_CORRELATION", False)
    monkeypatch.setattr(config, "MORNING_START", "00:00")
    monkeypatch.setattr(config, "OPENING_RANGE_MINUTES", 0)
    monkeypatch.setattr(bot, "session_active", True)
    monkeypatch.setattr(bot, "gap_detected", False)
    monkeypatch.setattr(bot, "sim", sim)
    monkeypatch.setattr(bot, "GATE", _Gate())
    monkeypatch.setattr(bot, "_last_trade_time", {})
    monkeypatch.setattr(bot.pmt, "send_trade", lambda **kw: pytest.fail("sim must not send"))
    monkeypatch.setattr(bot.time, "sleep", lambda s: None)
    monkeypatch.setattr(bot.logger, "print_trade_signal", lambda *a: None)
    monkeypatch.setattr(bot.sentiment, "sentiment_allows_trade", lambda *a: True)
    monkeypatch.setattr(bot.cal, "get_current_restriction",
                        lambda: {"restricted": False, "action": None, "risk_factor": 1.0})
    monkeypatch.setattr(bot.cal, "next_event_info", lambda: None)
    monkeypatch.setattr(strategy, "in_trading_window", lambda: True)
    monkeypatch.setattr(strategy, "past_friday_cutoff", lambda: False)

    sub5 = BARS_5.iloc[: LONG_SIGNAL_IDX + 1].copy()
    sub15 = BARS_15[BARS_15.index <= sub5.index[-1]].copy()
    sig = strategy.generate_signal(sub5.copy(), sub15.copy(), "MNQ", None, None, verbose=False)
    state = {"bars": sub5}
    monkeypatch.setattr(bot.marketdata, "get_bars",
                        lambda s, tf="5min", n=50: state["bars"] if tf == "5min" else sub15)
    monkeypatch.setattr(strategy, "generate_signal", lambda *a, **kw: sig)
    return state


def test_sim_signal_opens_a_position_instead_of_booking(sim_loop, sim):
    bot.trading_loop()
    assert sim.has_position("MNQ")
    assert sim.trades_today == []


def test_second_signal_while_open_is_skipped(sim_loop, sim, capsys):
    bot.trading_loop()
    bot.trading_loop()
    assert len(sim.open_symbols()) == 1
    assert "position still open" in capsys.readouterr().out


def test_manage_resolves_against_later_bars(sim_loop, sim):
    bot.trading_loop()
    sim_loop["bars"] = BARS_5                     # later bars arrive
    bot.sim_manage_positions()
    # The recorded Buy at bar 35 runs into its stop at 23:30. The old
    # simulator would have booked this exact trade as a target win.
    assert not sim.has_position("MNQ")
    (t,) = sim.trades_today
    assert t["exit_reason"] == "stop" and t["exit_bar"] == "2026-08-05 23:30:00"
    assert t["net_pnl"] < 0


def test_end_of_day_closes_everything(sim_loop, sim):
    bot.trading_loop()
    bot.end_of_day()
    assert sim.open_symbols() == []
    assert len(sim.trades_today) == 1
    assert sim.trades_today[0]["exit_reason"] in ("stop", "target", "eod")


def test_kill_switch_closes_sim_position(sim_loop, sim):
    bot.trading_loop()
    bot._safety_close("MNQ")
    assert not sim.has_position("MNQ")
    assert sim.trades_today[0]["exit_reason"] == "kill switch"


# ── sim size never exceeds what live would trade ─────────────────────────────

def test_sim_size_capped_at_live_max(sim, monkeypatch):
    monkeypatch.setattr(bot, "sim", sim)
    sig = {"risk": 1.0}                                   # tiny stop -> big size
    assert bot._sim_position_size("MNQ", sig, "TRENDING", 1.0, False, False) == config.LIVE_MAX_CONTRACTS
    monkeypatch.setattr(config, "LIVE_MAX_CONTRACTS", 2)
    assert bot._sim_position_size("MNQ", sig, "TRENDING", 1.0, False, False) == 2
