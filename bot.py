"""
bot.py — Main trading bot
Run with: python3 bot.py

SIMULATION_MODE (config.py):
  True  -> paper trading, realistic slippage/commission, Rapid rules, no real orders
  False -> live trading via PickMyTrade webhook
"""

import time
import schedule
import pytz
import sys
import os
from datetime import datetime, date

import config
import marketdata
import strategy
import risk
import simulator
import ecocal as cal
import logger
import notify
import sentiment
import pmt
import safety
import time as _time
_last_trade_time = {}  # symbol -> epoch seconds of last trade (cooldown tracking)

ET = pytz.timezone("America/New_York")
SCHEDULE_TZ = "America/New_York"   # pre-market, EOD close and report times


# ─────────────────────────────────────────
# PERSISTENT LOGGING — every diagnostic line that prints to the
# terminal also gets written to a dated file on disk. This means
# closing Terminal, restarting the Mac, or anything else no longer
# loses the day's diagnostic history — it's always recoverable from
# the logs/ folder afterward.
# ─────────────────────────────────────────
LOGS_DIR = os.path.join(os.path.dirname(__file__), "logs")
os.makedirs(LOGS_DIR, exist_ok=True)


class _TeeOutput:
    """Writes everything to both the real terminal AND a log file"""
    def __init__(self, terminal_stream):
        self.terminal = terminal_stream
        self.log_path = None
        self.log_file = None
        self._open_todays_file()

    def _open_todays_file(self):
        today = datetime.now(ET).strftime("%Y-%m-%d")
        new_path = os.path.join(LOGS_DIR, f"bot_log_{today}.txt")
        if new_path != self.log_path:
            if self.log_file:
                self.log_file.close()
            self.log_path = new_path
            self.log_file = open(self.log_path, "a", buffering=1)  # line-buffered

    def write(self, message):
        self._open_todays_file()  # rolls over to a new file at midnight automatically
        self.terminal.write(message)
        self.log_file.write(message)

    def flush(self):
        self.terminal.flush()
        self.log_file.flush()


sys.stdout = _TeeOutput(sys.stdout)
sys.stderr = _TeeOutput(sys.stderr)


# Globals
risk_manager   = None
sim            = None
market_regime  = "TRENDING"
prev_high      = None
prev_low       = None
gap_detected   = False
session_active = False

# Safety guards (safety.py): kill switch, feed freshness, fill-blind risk
# ledger, single instance. GATE is built in main() once the lock is held.
SAFETY            = safety.SafetySettings.from_config(config)
SAFETY_STATE_FILE = os.path.join(os.path.dirname(__file__), "safety_state.json")
GATE              = None
_INSTANCE_LOCK    = None


def is_trading_day():
    today = date.today()
    if today.weekday() >= 5:
        print("Weekend — no trading today")
        return False
    if today.isoformat() in config.MARKET_HOLIDAYS:
        print("Market holiday — no trading today")
        return False
    return True


def pre_market_setup():
    global risk_manager, sim, market_regime, prev_high, prev_low
    global gap_detected, session_active

    print(f"\n{'='*50}")
    print(f"  BOT WAKING UP — {datetime.now(ET).strftime('%A %B %d %Y')}")
    if config.SIMULATION_MODE:
        print(f"  MODE: SIMULATION ({config.ACCOUNT_PLAN} $25K rules, no real orders)")
    else:
        print(f"  MODE: LIVE ({config.ACCOUNT_PLAN} — PickMyTrade execution)")
    print(f"{'='*50}")

    if not is_trading_day():
        return

    logger.init_log()
    cal.print_todays_schedule()

    if config.SIMULATION_MODE:
        sim = simulator.TradeSimulator()
    else:
        balance      = config.ACCOUNT_SIZE
        risk_manager = risk.RiskManager(balance)
        logger.print_session_header(balance, risk_manager.qualifying_days, risk_manager.total_profit)

    # Load prev day levels using free market data
    for symbol in config.INSTRUMENTS:
        try:
            df_daily = marketdata.get_bars(symbol, "1day", 5)
            if df_daily is not None:
                ph, pl       = strategy.get_prev_day_levels(df_daily)
                prev_high    = ph
                prev_low     = pl
                gap_detected = strategy.detect_gap(df_daily)
                print(f"   {symbol} — Prev High: {ph} | Prev Low: {pl}")
        except Exception as e:
            print(f"   Warning: Could not load {symbol} daily data: {e}")

    # Market regime check
    try:
        df_15min = marketdata.get_bars(config.INSTRUMENTS[0], "15min", 50)
        if df_15min is not None:
            market_regime = strategy.detect_market_regime(df_15min)
            print(f"\nMarket regime: {market_regime}")
            if market_regime == "VOLATILE":
                print("Extreme volatility — sitting out today")
                notify.send_alert("Bot Alert: Volatile Market",
                    "Extreme volatility detected. Bot sitting out today.")
                return
    except Exception as e:
        print(f"Warning: Regime detection failed: {e}")
        market_regime = "TRENDING"

    session_active = True
    mode_label = "PickMyTrade webhook" if not config.SIMULATION_MODE else "Simulation engine"
    print(f"\nPre-market complete — trading begins at {config.MORNING_START} ET")
    print(f"Execution: {mode_label}\n")


def trading_loop():
    global market_regime

    if not session_active:
        return
    if config.SIMULATION_MODE and sim is None:
        return
    if not config.SIMULATION_MODE and risk_manager is None:
        return

    if not strategy.in_trading_window():
        return
    if strategy.past_friday_cutoff():
        return

    # Daily limit checks
    if config.SIMULATION_MODE:
        if config.ACCOUNT_PLAN == "RAPID":
            floor_remaining = sim.remaining_drawdown_buffer()
            if floor_remaining <= 0:
                print(f"SIM: Drawdown floor breached — stopping for today")
                return
            if sim.soft_stop_triggered():
                return
        else:
            cap_room = sim.consistency_cap_remaining()
            if cap_room <= 0:
                print(f"SIM: Flex consistency cap reached for today — stopping new trades")
                return
    else:
        can_trade, reason = risk_manager.check_daily_limits()
        if not can_trade:
            print(f"Paused: {reason}")
            return
        if risk_manager.approaching_daily_limit():
            print("WARNING: Approaching daily loss limit")

    restriction = cal.get_current_restriction()
    if restriction["restricted"] and restriction["action"] == "FULL_STOP":
        print(f"News blackout: {restriction['event']} until {restriction['until']}")
        return

    news_factor = restriction["risk_factor"]

    next_event = cal.next_event_info()
    if next_event and next_event["mins_away"] <= 5:
        print(f"Event in {next_event['mins_away']} min: {next_event['title']} — standing by")
        return

    now_et   = datetime.now(ET)
    time_str = now_et.strftime("%H:%M")

    or_end = f"{config.MORNING_START.split(':')[0]}:{int(config.MORNING_START.split(':')[1]) + config.OPENING_RANGE_MINUTES:02d}"
    if config.MORNING_START <= time_str < or_end:
        return
    if gap_detected and time_str < "09:45":
        print("Gap detected — waiting before trading")
        return

    # Scan instruments using free market data
    signals = {}
    bars_5 = {}
    for symbol in config.INSTRUMENTS:
        try:
            # 100 bars (~8h): session VWAP needs every bar since the 09:30 open
            df_5min  = marketdata.get_bars(symbol, "5min",  100)
            df_15min = marketdata.get_bars(symbol, "15min", 50)
            if df_5min is None or df_15min is None:
                continue
            bars_5[symbol] = df_5min
            signal = strategy.generate_signal(df_5min, df_15min, symbol, prev_high, prev_low)
            signals[symbol] = signal
        except Exception as e:
            print(f"Warning: {symbol} signal error: {e}")
            signals[symbol] = None

    valid_signals = {k: v for k, v in signals.items() if v is not None}
    if not valid_signals:
        return

    if config.USE_CORRELATION and not strategy.signals_agree(valid_signals):
        print("MNQ/MES disagree — skipping both")
        return

    is_mon  = strategy.is_monday()
    is_opex = strategy.is_opex_friday()

    for symbol, signal in valid_signals.items():
        if signal is None:
            continue

        if not sentiment.sentiment_allows_trade(symbol, signal["direction"]):
            print(f"Sentiment blocked {symbol} {signal['direction']}")
            continue

        # ── COOLDOWN GATE ── block re-trading the same symbol too soon.
        # Fixes the over-trading problem: on 2026-07-20 the bot fired the same
        # MES/MNQ short 3x within minutes. Now one trade per symbol per window.
        _cd = config.TRADE_COOLDOWN_MINUTES * 60
        _since = _time.time() - _last_trade_time.get(symbol, 0)
        if _since < _cd:
            print(f"   [{symbol}] cooldown active — {int((_cd - _since)/60)}min left, skipping")
            continue

        # Position sizing
        if config.SIMULATION_MODE:
            contracts = _sim_position_size(symbol, signal, market_regime, news_factor, is_mon, is_opex)
        else:
            can_trade, reason = risk_manager.check_daily_limits()
            if not can_trade:
                print(f"Limit hit: {reason}")
                break
            contracts = risk_manager.calculate_position_size(
                symbol=symbol, risk_per_point=signal["risk"], regime=market_regime,
                news_factor=news_factor, is_monday=is_mon, is_opex=is_opex
            )

        if contracts < 1:
            continue

        logger.print_trade_signal(signal, contracts)

        # Convert point-distance risk to DOLLAR SL/TP for PMT.
        # signal["risk"] = points from entry to stop (per strategy.py).
        # NOTE: this assumes PMT reads dollar_sl as USD for the WHOLE order.
        # pmt_bracket_test.py settles whether that's true.
        action     = "buy" if signal["direction"] == "Buy" else "sell"
        _pv        = config.CONTRACT_SPECS.get(symbol, 2.0)
        _dollar_sl = round(signal["risk"] * _pv * contracts, 2)
        _dollar_tp = round(signal["risk"] * config.PROFIT_TARGET_1 * _pv * contracts, 2)

        intent = safety.EntryIntent(symbol=symbol, side=action, qty=int(contracts),
                                    price=signal["entry"],
                                    dollar_sl=_dollar_sl, dollar_tp=_dollar_tp)
        decision = GATE.check_entry(intent, live=not config.SIMULATION_MODE)

        if config.SIMULATION_MODE:
            if GATE.kill.state():
                print(f"SAFETY: kill switch is set — skipping SIM entry on {symbol}")
                continue
            if not decision:
                # Observe mode keeps trading on proxy data; log what LIVE would refuse.
                print(f"   SAFETY (observe): live mode would block {symbol} — {decision}")
            if sim.has_position(symbol):
                print(f"   SIM: {symbol} position still open — skipping new entry")
                continue
            # Open a sim position; sim_manage_positions() exits it on stop,
            # target1 (the same target PMT gets as dollar_tp) or the 15:45 close.
            sim.open_position(
                symbol      = symbol,
                direction   = signal["direction"],
                signal_entry= signal["entry"],
                stop        = signal["stop"],
                target      = signal["target1"],
                quantity    = contracts,
                entry_after = _bar_close_epoch(bars_5.get(symbol)),
            )
        else:
            if not decision:
                print(f"🚫 SAFETY blocked {action.upper()} {contracts} {symbol}: {decision}")
                continue
            success = pmt.send_trade(
                symbol=symbol, action=action, quantity=contracts,
                dollar_sl=_dollar_sl, dollar_tp=_dollar_tp
            )
            # Booked even if the POST failed: a timeout can still place the order,
            # and the bot can't see fills to find out.
            GATE.ledger.record_entry(f"{symbol}-{datetime.now(ET):%Y%m%d-%H%M%S}",
                                     symbol, int(contracts), _dollar_sl)
            GATE.ledger.save(SAFETY_STATE_FILE)
            print(f"Signal {'sent' if success else 'FAILED'} to PickMyTrade for {symbol}")
            if success:
                _last_trade_time[symbol] = _time.time()
            logger.print_status(risk_manager, market_regime, restriction)


def _bar_close_epoch(df, bar_seconds=300):
    """Epoch second the newest bar in df closed (its start + one bar).
    Naive indexes are UTC, as tt_marketdata builds them."""
    if df is None or len(df) == 0:
        return time.time()
    ts = df.index[-1]
    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts
    return ts.timestamp() + bar_seconds


def sim_manage_positions():
    """SIM: resolve open simulated positions against new closed 5-min bars.
    Runs every minute, inside or outside the entry windows, until the EOD close."""
    if not config.SIMULATION_MODE or sim is None:
        return
    for symbol in sim.open_symbols():
        try:
            sim.update_position(symbol, marketdata.get_bars(symbol, "5min", 50))
        except Exception as e:
            print(f"Warning: SIM position update failed for {symbol}: {e}")


def _sim_close_all(reason):
    """SIM: settle anything the latest bars already decided, then market-close the rest."""
    if sim is None:
        return
    sim_manage_positions()
    for symbol in sim.open_symbols():
        sim.close_position(symbol, reason=reason)


def _sim_position_size(symbol, signal, regime, news_factor, is_monday, is_opex):
    """Position sizing for simulation mode — branches on Flex vs Rapid risk rules"""
    if config.ACCOUNT_PLAN == "RAPID":
        risk_pct = config.RAPID_RISK_PER_TRADE   # 0.6% — tighter for intraday peak floor
    else:
        risk_pct = config.BASE_RISK              # 1% — Flex's EOD drawdown is more forgiving

    if regime == "RANGING":
        risk_pct *= 0.5
    if is_monday:
        risk_pct *= config.MONDAY_RISK_FACTOR
    if is_opex:
        risk_pct *= config.OPEX_RISK_FACTOR
    risk_pct *= news_factor

    risk_amount = sim.state["balance"] * risk_pct

    if config.ACCOUNT_PLAN == "RAPID":
        # Respect remaining intraday drawdown room
        dd_room     = sim.remaining_drawdown_buffer()
        risk_amount = min(risk_amount, dd_room * config.RAPID_DD_ROOM_FRACTION)
        max_contracts = min(config.RAPID_MAX_CONTRACTS, config.LIVE_MAX_CONTRACTS)
    else:
        # Flex: respect remaining consistency cap room instead.
        #
        # IMPORTANT: at BASE_RISK (1%), the risk-based contract math
        # alone wants ~20+ contracts on a typical setup — it always
        # overshoots the confirmed 2-contract account ceiling well
        # before the consistency cap is even relevant. That means the
        # contract count is effectively decided by max_position_contracts,
        # not by risk_amount, UNLESS the cap has shrunk so far that even
        # 1 contract's worth of risk doesn't fit — in which case we
        # genuinely should reduce size or skip, not force 2 anyway.
        cap_room      = sim.consistency_cap_remaining()
        # Never size the sim above what live would trade (LIVE_MAX_CONTRACTS),
        # or sim P&L runs at a multiple of what live would actually do.
        max_contracts = min(simulator.RULES.get("max_position_contracts", 2),
                            config.LIVE_MAX_CONTRACTS)

        if cap_room < float("inf"):
            one_contract_risk = signal["risk"] * config.CONTRACT_SPECS.get(symbol, 2.0)
            if cap_room >= one_contract_risk * max_contracts:
                # Full room available — trade the real account max,
                # don't let the risk-based formula understate it
                contracts = max_contracts
                print(f"   SIM position size: {contracts} {symbol} "
                      f"(full cap room, plan {config.ACCOUNT_PLAN})")
                return contracts
            risk_amount = min(risk_amount, cap_room)
        # else: no cap constraint at all (eval passed) — fall through
        # to normal risk-based sizing below, capped at max_contracts

    point_value = config.CONTRACT_SPECS.get(symbol, 2.0)
    contracts   = max(1, int(risk_amount / (signal["risk"] * point_value)))
    contracts   = min(contracts, max_contracts)

    print(f"   SIM position size: {contracts} {symbol} (risk ${risk_amount:.2f}, plan {config.ACCOUNT_PLAN})")
    return contracts


def end_of_day():
    global session_active

    if not session_active:
        return
    if config.SIMULATION_MODE and sim is None:
        return
    if not config.SIMULATION_MODE and risk_manager is None:
        return

    print(f"\n{'='*50}")
    print("  END OF DAY")
    print(f"{'='*50}")

    if not config.SIMULATION_MODE:
        _close_all_and_book("EOD")
    else:
        _sim_close_all("eod")

    session_active = False
    time.sleep(5)

    if config.SIMULATION_MODE:
        summary = sim.end_of_day()
    else:
        summary = risk_manager.end_of_day()
        for trade in summary.get("trade_log", []):
            logger.log_trade(trade, daily_pnl=summary["daily_pnl"], win_rate=summary["win_rate"])

    print(f"\nDAILY SUMMARY")
    print(f"{'─'*40}")
    print(f"  Trades:   {summary['trades']}")
    print(f"  Day P&L:  ${summary['daily_pnl']:+.2f}")
    print(f"  Balance:  ${summary['balance']:,.2f}")
    print(f"{'─'*40}\n")


def send_report():
    if config.SIMULATION_MODE:
        if sim is None:
            return
        summary = sim.end_of_day()
        notify.send_simulation_report(summary)
    else:
        if risk_manager is None:
            return
        summary = risk_manager.end_of_day()
        notify.send_daily_report(summary)


def health_check():
    pass  # marketdata module is stateless, no reconnect needed


def _close_all_and_book(reason):
    """Flatten via PMT. On success the day's open risk is booked as closed;
    on failure it stays on the ledger (and carries into tomorrow) and you get an alert."""
    if pmt.close_all():
        GATE.ledger.record_flatten()
        GATE.ledger.save(SAFETY_STATE_FILE)
        return True
    print(f"❌ {reason}: close_all FAILED — check Tradovate now")
    try:
        notify.send_alert(f"Bot Alert: {reason} close FAILED",
                          "pmt.close_all() reported a failure. Check Tradovate for open "
                          "positions and working orders, and flatten manually if needed.")
    except Exception as e:
        print(f"   (alert email failed too: {e})")
    return False


def _safety_close(symbol):
    """send_close for the kill switch. Raises on failure so the alert says FAILED."""
    if config.SIMULATION_MODE:
        if sim is not None and sim.has_position(symbol):
            sim.close_position(symbol, reason="kill switch")
        else:
            print(f"   SIM: kill switch — no open {symbol} sim position")
        return
    if not pmt.close_position(symbol):
        raise RuntimeError("pmt.close_position returned False")


def safety_poll():
    """Acts on `python3 safety.py halt --flatten` within 15s, any time of day."""
    if GATE is None:
        return
    results = GATE.poll_kill_switch(send_close=_safety_close, symbols=config.INSTRUMENTS)
    if not results:
        return
    GATE.ledger.save(SAFETY_STATE_FILE)
    summary = ", ".join(f"{k}: {v}" for k, v in results.items())
    print(f"🛑 KILL SWITCH FLATTEN — {summary}")
    try:
        notify.send_alert("Bot Alert: FLATTEN executed",
                          f"{summary}\n\nNew entries stay halted until "
                          f"`python3 safety.py resume`. Confirm flat in Tradovate — "
                          f"the bot cannot see fills.")
    except Exception as e:
        print(f"   (alert email failed: {e})")


def setup_schedule():
    weekdays = ["monday", "tuesday", "wednesday", "thursday", "friday"]
    for day in weekdays:
        # Times are US/Eastern regardless of the host clock. Without the tz
        # argument `schedule` uses local time, and the VPS runs on UTC: the
        # 15:45 force-close fired at 10:45 ET and the afternoon never traded.
        getattr(schedule.every(), day).at("06:00", SCHEDULE_TZ).do(pre_market_setup)
        getattr(schedule.every(), day).at("15:45", SCHEDULE_TZ).do(end_of_day)
        getattr(schedule.every(), day).at("16:05", SCHEDULE_TZ).do(send_report)

    schedule.every(60).seconds.do(trading_loop)
    schedule.every(60).seconds.do(sim_manage_positions)
    schedule.every(15).seconds.do(safety_poll)
    schedule.every(5).minutes.do(health_check)

    print("Schedule configured:")
    print("  Pre-market:  06:00 ET weekdays")
    print("  Trading:     Every 60 seconds")
    if config.SIMULATION_MODE:
        print("  SIM exits:   stop / target / 15:45 close, checked every 60 seconds")
    print("  EOD close:   15:45 ET weekdays")
    print("  Email:       16:05 ET weekdays")
    print("  Kill switch: checked every 15 seconds\n")


def _start_safety():
    """One bot per machine, then build the gate and attach the feed guard."""
    global GATE, _INSTANCE_LOCK
    try:
        _INSTANCE_LOCK = safety.InstanceLock(SAFETY.lock_file).acquire()
    except safety.AlreadyRunning as e:
        print(f"ERROR: {e}")
        return False
    GATE = safety.SafetyGate(SAFETY, ledger=safety.RiskLedger.load(SAFETY_STATE_FILE, SAFETY))
    marketdata.set_feed_guard(GATE.feed)

    print(f"Safety: kill switch {GATE.kill.state() or 'clear'} | "
          f"stop-risk budget ${SAFETY.daily_loss_budget:,.0f}/day | "
          f"dollar_sl mode {SAFETY.sl_mode}")
    if SAFETY.sl_mode == "unverified":
        print("   dollar_sl units unverified — risk sized at worst case. "
              "Run pmt_bracket_test.py on a DEMO account.")
    if not config.SIMULATION_MODE:
        problem = safety.host_problem(SAFETY)
        if problem:
            print(f"   WARNING: {problem} — every live entry will be blocked")
    return True


def main():
    mode = "SIMULATION" if config.SIMULATION_MODE else "LIVE"
    print("\n" + "="*50)
    print(f"  MICRO FUTURES TRADING BOT — {mode}")
    print(f"  MNQ + MES  |  {config.ACCOUNT_PLAN} $25K rules")
    print("="*50 + "\n")

    missing = []
    if not config.GMAIL_ADDRESS:       missing.append("GMAIL_ADDRESS")
    if not config.GMAIL_APP_PASSWORD:  missing.append("GMAIL_APP_PASSWORD")
    if not config.SIMULATION_MODE and not config.PICKMYTRADE_WEBHOOK:
        missing.append("PICKMYTRADE_WEBHOOK")

    if missing:
        print("ERROR: Missing .env credentials:")
        for m in missing:
            print(f"   - {m}")
        return

    print("All required credentials loaded")
    if not _start_safety():
        return
    print(f"Market data source: {marketdata.data_source_status()}")
    if config.FINNHUB_API_KEY:
        print("Finnhub fallback: enabled")
    if config.ALPHA_VANTAGE_API_KEY:
        print("Alpha Vantage fallback: enabled")

    now_et   = datetime.now(ET)
    time_str = now_et.strftime("%H:%M")
    is_week  = now_et.weekday() < 5

    if is_week and "06:00" <= time_str <= "16:00":
        print("Started during market hours — running setup now...")
        pre_market_setup()

    setup_schedule()
    print("Bot running — press Ctrl+C to stop\n")

    while True:
        try:
            schedule.run_pending()
            time.sleep(1)
        except KeyboardInterrupt:
            print("\nBot stopped by user")
            if session_active and not config.SIMULATION_MODE:
                print("Closing positions via PickMyTrade...")
                _close_all_and_book("Shutdown")
            print("Goodbye\n")
            break
        except Exception as e:
            print(f"Unexpected error: {e}")
            print("Restarting in 30 seconds...")
            time.sleep(30)


if __name__ == "__main__":
    main()
