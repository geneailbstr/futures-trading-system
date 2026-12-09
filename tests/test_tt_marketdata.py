"""
tests/test_tt_marketdata.py — tastytrade contract lookup and closed-bar filtering.

No network: HTTP and the DXLink stream are replaced with recorded data
(tests/fixtures/mnq_5min_recorded.csv and tastytrade-shaped instrument items).
"""

import asyncio
import csv
import math
import os
import time
from datetime import datetime, timezone

import pandas as pd
import pytest

import tt_marketdata as tt

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "mnq_5min_recorded.csv")


def _ms(ts: str) -> int:
    return int(datetime.fromisoformat(ts).replace(tzinfo=timezone.utc).timestamp() * 1000)


def recorded_candles():
    """The recorded MNQ 5-min fixture as DXLink candle records keyed by ms time."""
    out = {}
    with open(FIXTURE) as fh:
        for row in csv.DictReader(fh):
            t = _ms(row["timestamp"])
            out[t] = {"time": t, "open": row["open"], "high": row["high"],
                      "low": row["low"], "close": row["close"], "volume": row["volume"]}
    return out


@pytest.fixture(autouse=True)
def clean_cache():
    tt._symbol_cache.clear()
    yield
    tt._symbol_cache.clear()


# ── closed-bar filtering ─────────────────────────────────────────────────────

def test_forming_bar_with_values_is_dropped():
    candles = recorded_candles()
    last = max(candles)
    now = last / 1000 + 120            # 2 minutes into the newest bar
    df = tt._to_df(candles, 500, interval_seconds=300, now=now)
    assert df.index[-1] < pd.Timestamp(last, unit="ms")
    assert len(df) == len(candles) - 1


def test_bar_is_kept_once_its_period_ends():
    candles = recorded_candles()
    last = max(candles)
    df = tt._to_df(candles, 500, interval_seconds=300, now=last / 1000 + 300)
    assert df.index[-1] == pd.Timestamp(last, unit="ms")
    assert len(df) == len(candles)


def test_the_case_seen_on_the_vps():
    # 21:25, 21:30 and 21:35 bars received at 21:37 UTC: only two have closed.
    candles = {_ms(f"2026-12-09 21:{m}:00"): {"open": 1e4, "high": 1e4, "low": 1e4,
                                               "close": 1e4, "volume": 1}
               for m in ("25", "30", "35")}
    now = _ms("2026-12-09 21:37:00") / 1000
    df = tt._to_df(candles, 10, interval_seconds=300, now=now)
    assert [t.strftime("%H:%M") for t in df.index] == ["21:25", "21:30"]


def test_nan_candle_still_dropped():
    candles = recorded_candles()
    last = max(candles)
    candles[last] = {**candles[last], "open": "NaN", "close": math.nan}
    df = tt._to_df(candles, 500, interval_seconds=300, now=last / 1000 + 9999)
    assert pd.Timestamp(last, unit="ms") not in df.index


def test_daily_bars_unchanged_without_interval():
    candles = recorded_candles()
    last = max(candles)
    df = tt._to_df(candles, 500, now=last / 1000)   # no interval -> no time filter
    assert len(df) == len(candles)


def test_count_is_applied_after_filtering():
    candles = recorded_candles()
    last = max(candles)
    df = tt._to_df(candles, 20, interval_seconds=300, now=last / 1000 + 60)
    assert len(df) == 20
    assert df.index[-1] < pd.Timestamp(last, unit="ms")


# ── front-month selection ────────────────────────────────────────────────────

def items(z_active=True, z_closing=False):
    return [
        {"symbol": "/MNQU6", "streamer-symbol": "/MNQU26:XCME",
         "expiration-date": "2026-09-18", "active-month": False},
        {"symbol": "/MNQZ6", "streamer-symbol": "/MNQZ26:XCME",
         "expiration-date": "2026-12-18", "active-month": z_active,
         "is-closing-only": z_closing},
        {"symbol": "/MNQH7", "streamer-symbol": "/MNQH27:XCME",
         "expiration-date": "2027-03-19", "active-month": False},
    ]


def test_picks_flagged_active_month():
    assert tt._pick_front_month(items(), "2026-12-09") == "/MNQZ26:XCME"


def test_skips_expired_contract_even_if_still_flagged_active():
    assert tt._pick_front_month(items(), "2026-12-19") == "/MNQH27:XCME"


def test_skips_closing_only_contract():
    assert tt._pick_front_month(items(z_closing=True), "2026-12-09") == "/MNQH27:XCME"


def test_nearest_unexpired_when_none_flagged():
    assert tt._pick_front_month(items(z_active=False), "2026-12-09") == "/MNQZ26:XCME"


def test_none_when_everything_expired():
    assert tt._pick_front_month(items(), "2027-06-01") is None


# ── daily re-resolve ─────────────────────────────────────────────────────────

class FakeHttp:
    def __init__(self):
        self.calls = 0
        self.items = items()

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls += 1
        data = {"data": {"items": self.items}}

        class R:
            status_code = 200
            text = ""
            def json(self_inner):
                return data
        return R()


@pytest.fixture
def http(monkeypatch):
    fake = FakeHttp()
    monkeypatch.setattr(tt.httpx, "get", fake.get)
    monkeypatch.setattr(tt, "_auth_headers", lambda: {})
    return fake


def _et_noon(day: str) -> float:
    return datetime.fromisoformat(f"{day}T12:00:00-05:00").timestamp()


def test_lookup_cached_within_the_same_et_day(http):
    a = tt._resolve_front_month("MNQ", now=_et_noon("2026-12-09"))
    b = tt._resolve_front_month("MNQ", now=_et_noon("2026-12-09") + 3 * 3600)
    assert a == b == "/MNQZ26:XCME"
    assert http.calls == 1


def test_lookup_repeats_on_a_new_et_day(http):
    tt._resolve_front_month("MNQ", now=_et_noon("2026-12-09"))
    tt._resolve_front_month("MNQ", now=_et_noon("2026-12-10"))
    assert http.calls == 2


def test_stale_september_cache_is_replaced(http, capsys):
    # The exact failure on the VPS: started Sep 8, still running in December.
    tt._symbol_cache["MNQ"] = ("/MNQU26:XCME", "2026-09-08")
    assert tt._resolve_front_month("MNQ", now=_et_noon("2026-12-09")) == "/MNQZ26:XCME"
    assert "contract changed: /MNQU26:XCME -> /MNQZ26:XCME" in capsys.readouterr().out


def test_roll_after_expiry(http):
    assert tt._resolve_front_month("MNQ", now=_et_noon("2026-12-18")) == "/MNQZ26:XCME"
    assert tt._resolve_front_month("MNQ", now=_et_noon("2026-12-21")) == "/MNQH27:XCME"


def test_no_unexpired_contract_raises(http):
    with pytest.raises(RuntimeError, match="No unexpired"):
        tt._resolve_front_month("MNQ", now=_et_noon("2027-06-01"))


# ── get_bars_multi wiring ────────────────────────────────────────────────────

def test_empty_result_forgets_contract_and_forming_bar_dropped(monkeypatch):
    # Shift the recorded bars so the newest one started 2 minutes ago.
    rec = recorded_candles()
    shift = int(time.time() * 1000) - 120_000 - max(rec)
    shifted = {t + shift: {**c, "time": t + shift} for t, c in rec.items()}
    newest = max(shifted)

    tt._symbol_cache["MNQ"] = ("/MNQZ26:XCME", tt._et_today())
    tt._symbol_cache["MES"] = ("/MESU26:XCME", tt._et_today())
    monkeypatch.setattr(tt, "_resolve_front_month", lambda s: tt._symbol_cache[s][0])
    monkeypatch.setattr(tt, "_get_quote_token", lambda: ("tok", "wss://example"))

    async def fake_stream(qt, url, resolved, interval, lookback, count):
        return {"MNQ": shifted, "MES": {}}
    monkeypatch.setattr(tt, "_stream", fake_stream)

    out = tt.get_bars_multi(["MNQ", "MES"], "5min", 20)
    assert out["MES"] is None
    assert "MES" not in tt._symbol_cache        # looked up fresh next call
    assert "MNQ" in tt._symbol_cache
    assert len(out["MNQ"]) == 20
    assert out["MNQ"].index[-1] < pd.Timestamp(newest, unit="ms")
