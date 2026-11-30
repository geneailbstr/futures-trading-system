"""
tests/test_tv_feed.py — TradingView webhook receiver, bar store and frames.

Real MNQ bars (tests/fixtures/mnq_5min_recorded.csv) are replayed as the JSON
the Pine script sends. The HTTP tests run a real server on a random local port;
no outside network calls.
"""

import http.client
import json
import secrets
import threading
import time
from pathlib import Path

import pandas as pd
import pytest

import tv_feed

SECRET = secrets.token_urlsafe(24)   # random per run; no literal secrets in the repo
FIXTURE = Path(__file__).parent / "fixtures" / "mnq_5min_recorded.csv"


def recorded_bars():
    df = pd.read_csv(FIXTURE, parse_dates=["timestamp"])
    return df


def payload(ts: pd.Timestamp, row, symbol="MNQ1!", secret=SECRET, tf="5", **over):
    body = {"secret": secret, "symbol": symbol, "tf": tf,
            "time": int(pd.Timestamp(ts).tz_localize("UTC").timestamp() * 1000),
            "open": row["open"], "high": row["high"], "low": row["low"],
            "close": row["close"], "volume": row["volume"]}
    body.update(over)
    return json.dumps(body).encode()


def now_after(ts) -> float:
    """A clock 10 s after the given bar closed."""
    return pd.Timestamp(ts).tz_localize("UTC").timestamp() + 300 + 10


@pytest.fixture
def bars():
    return recorded_bars()


@pytest.fixture
def store(tmp_path):
    return tv_feed.BarStore(tmp_path / "tv_bars")


# ---------------- parse_bar ----------------
def test_parse_valid_bar(bars):
    ts, row = bars["timestamp"][0], bars.iloc[0]
    bar = tv_feed.parse_bar(payload(ts, row), SECRET, now=now_after(ts))
    assert bar["symbol"] == "MNQ"
    assert bar["time"] == int(pd.Timestamp(ts).tz_localize("UTC").timestamp())
    assert bar["close"] == row["close"] and "secret" not in bar


@pytest.mark.parametrize("symbol", ["MNQ1!", "MNQZ2026", "CME_MINI:MNQ1!".split(":")[-1], "MNQ"])
def test_symbol_formats(bars, symbol):
    ts, row = bars["timestamp"][0], bars.iloc[0]
    assert tv_feed.parse_bar(payload(ts, row, symbol=symbol), SECRET, now=now_after(ts))["symbol"] == "MNQ"


@pytest.mark.parametrize("kwargs,needle,status", [
    ({"secret": "x" * 32}, "secret", 401),
    ({"secret": None}, "secret", 401),
    ({"tf": "15"}, "only 5-minute", 400),
    ({"symbol": "NQ1!"}, "is not one of", 400),
    ({"symbol": "ES1!"}, "is not one of", 400),
    ({"time": "1754419500000"}, "epoch milliseconds", 400),
    ({"time": 1754419560000}, "5-minute boundary", 400),
    ({"close": float("nan")}, "finite", 400),
    ({"close": "abc"}, "must be a number", 400),
    ({"close": True}, "must be a number", 400),
    ({"open": -1}, "positive", 400),
    ({"volume": -5}, "volume", 400),
    ({"high": 1.0}, "high/low", 400),
])
def test_rejections(bars, kwargs, needle, status):
    ts, row = bars["timestamp"][0], bars.iloc[0]
    with pytest.raises(tv_feed.BarRejected) as exc:
        tv_feed.parse_bar(payload(ts, row, **kwargs), SECRET, now=now_after(ts))
    assert needle in exc.value.reason and exc.value.status == status
    assert SECRET not in str(exc.value)


def test_rejects_unclosed_and_ancient_bars(bars):
    ts, row = bars["timestamp"][0], bars.iloc[0]
    start = pd.Timestamp(ts).tz_localize("UTC").timestamp()
    with pytest.raises(tv_feed.BarRejected, match="not closed"):
        tv_feed.parse_bar(payload(ts, row), SECRET, now=start + 120)        # mid-bar
    with pytest.raises(tv_feed.BarRejected, match="older than 7 days"):
        tv_feed.parse_bar(payload(ts, row), SECRET, now=start + 8 * 86400)


@pytest.mark.parametrize("body", [b"not json", b"[1,2]", "{\"secret\": \"ÿ\"".encode("latin-1")])
def test_rejects_garbage(body):
    with pytest.raises(tv_feed.BarRejected):
        tv_feed.parse_bar(body, SECRET)


# ---------------- store ----------------
def _fill(store, bars, symbol="MNQ1!"):
    for i, ts in enumerate(bars["timestamp"]):
        store.append(tv_feed.parse_bar(payload(ts, bars.iloc[i], symbol=symbol), SECRET,
                                       now=now_after(ts)))


def test_store_roundtrip_dedupe_and_order(store, bars):
    rows = list(range(len(bars)))
    for i in reversed(rows):                      # arrive out of order
        ts = bars["timestamp"][i]
        store.append(tv_feed.parse_bar(payload(ts, bars.iloc[i]), SECRET, now=now_after(ts)))
    ts0 = bars["timestamp"][0]                    # re-send bar 0 with a corrected close
    store.append(tv_feed.parse_bar(payload(ts0, bars.iloc[0], close=bars.iloc[0]["high"]),
                                   SECRET, now=now_after(ts0)))
    last = now_after(bars["timestamp"].iloc[-1])
    loaded = store.load("MNQ", now=last)
    assert len(loaded) == len(bars)
    assert [b["time"] for b in loaded] == sorted(b["time"] for b in loaded)
    assert loaded[0]["close"] == bars.iloc[0]["high"]          # last write wins
    assert store.load("MES", now=last) == []                   # symbols kept apart


def test_store_survives_torn_line(store, bars):
    _fill(store, bars)
    path = next(store.dir.glob("bars-*.jsonl"))
    with open(path, "a") as fh:
        fh.write('{"symbol":"MNQ","time":17')                  # crash mid-write
    assert len(store.load("MNQ", now=now_after(bars["timestamp"].iloc[-1]))) == len(bars)


def test_store_splits_files_by_utc_day(store):
    base = pd.Timestamp("2026-11-30 23:50")
    row = {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 10.0}
    for k in range(4):                                         # 23:50 .. 00:05 UTC
        ts = base + pd.Timedelta(minutes=5 * k)
        store.append(tv_feed.parse_bar(payload(ts, row), SECRET, now=now_after(ts)))
    assert sorted(p.name for p in store.dir.iterdir()) == ["bars-2026-11-30.jsonl", "bars-2026-12-01.jsonl"]
    assert len(store.load("MNQ", now=now_after(base + pd.Timedelta(minutes=15)))) == 4


# ---------------- frames ----------------
def test_5min_frame_matches_recorded_bars(store, bars):
    _fill(store, bars)
    df = tv_feed.get_frame(store, "MNQ", "5min", count=1000, now=now_after(bars["timestamp"].iloc[-1]))
    expected = bars.set_index("timestamp")[["open", "high", "low", "close", "volume"]].astype(float)
    expected.index = expected.index.astype("datetime64[ns]")
    expected.index.name = "timestamp"
    pd.testing.assert_frame_equal(df, expected, check_freq=False)
    assert df.index.tz is None                                 # naive UTC, like tastytrade


def test_count_tail(store, bars):
    _fill(store, bars)
    df = tv_feed.get_frame(store, "MNQ", "5min", count=7, now=now_after(bars["timestamp"].iloc[-1]))
    assert len(df) == 7 and df.index[-1] == bars["timestamp"].iloc[-1]


@pytest.mark.parametrize("tf,minutes", [("15min", 15), ("1hour", 60)])
def test_resampled_frames_use_complete_buckets_only(store, bars, tf, minutes):
    _fill(store, bars)
    df = tv_feed.get_frame(store, "MNQ", tf, count=1000, now=now_after(bars["timestamp"].iloc[-1]))
    src = bars.set_index("timestamp")
    last_end = src.index[-1] + pd.Timedelta(minutes=5)
    assert len(df) > 0
    for start, row in df.iterrows():
        chunk = src[(src.index >= start) & (src.index < start + pd.Timedelta(minutes=minutes))]
        assert row["open"] == chunk["open"].iloc[0]
        assert row["high"] == chunk["high"].max()
        assert row["low"] == chunk["low"].min()
        assert row["close"] == chunk["close"].iloc[-1]
        assert row["volume"] == chunk["volume"].sum()
        assert start + pd.Timedelta(minutes=minutes) <= last_end   # never an in-progress bucket


def test_partial_last_bucket_dropped(store, bars):
    first = bars["timestamp"][0]
    aligned = bars[bars["timestamp"] >= first.ceil("15min")].reset_index(drop=True)
    _fill(store, aligned.iloc[:4])                             # one full 15-min bucket + 1 bar
    df = tv_feed.get_frame(store, "MNQ", "15min", now=now_after(aligned["timestamp"][3]))
    assert len(df) == 1


def test_gap_is_not_filled_with_fake_bars(store, bars):
    _fill(store, bars.drop(index=[5, 6]))
    df = tv_feed.get_frame(store, "MNQ", "5min", count=1000, now=now_after(bars["timestamp"].iloc[-1]))
    assert len(df) == len(bars) - 2


def test_empty_store_and_unknown_timeframe(store):
    assert tv_feed.get_frame(store, "MNQ") is None
    assert tv_feed.get_frame(store, "MNQ", "1day") is None


# ---------------- HTTP receiver ----------------
@pytest.fixture
def server(store):
    logs = []
    srv = tv_feed.make_server(store, SECRET, host="127.0.0.1", port=0,
                              allowed_ips=["127.0.0.1"], log=logs.append)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv, logs
    srv.shutdown()
    srv.server_close()


def post(srv, body: bytes, path="/tv", headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
    conn.request("POST", path, body=body, headers=headers or {"Content-Type": "application/json"})
    resp = conn.getresponse()
    status = resp.status
    resp.read()
    conn.close()
    return status


def test_http_accepts_live_bar_quickly(server, store):
    srv, logs = server
    ts = pd.Timestamp.now(tz="UTC").floor("5min").tz_localize(None) - pd.Timedelta(minutes=5)
    row = {"open": 21000.0, "high": 21010.0, "low": 20995.0, "close": 21005.25, "volume": 1234.0}
    t0 = time.perf_counter()
    assert post(srv, payload(ts, row)) == 200
    assert time.perf_counter() - t0 < 1.0                      # TradingView cancels at 3 s
    assert store.load("MNQ")[-1]["close"] == 21005.25
    assert any("MNQ" in line and "21005.25" in line for line in logs)


def test_http_rejections(server, store):
    srv, logs = server
    ts = pd.Timestamp.now(tz="UTC").floor("5min").tz_localize(None) - pd.Timedelta(minutes=5)
    row = {"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}
    assert post(srv, payload(ts, row, secret=secrets.token_urlsafe(24))) == 401
    assert post(srv, b"x" * (tv_feed.MAX_BODY_BYTES + 1)) == 413
    assert post(srv, b"{not json") == 400
    assert post(srv, payload(ts, row), path="/other") == 404
    assert store.load("MNQ") == []
    assert not any(SECRET in line for line in logs)            # secret never logged


def test_http_blocks_unlisted_ip(store):
    srv = tv_feed.make_server(store, SECRET, host="127.0.0.1", port=0,
                              allowed_ips=list(tv_feed.TRADINGVIEW_IPS), log=lambda *_: None)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        ts = pd.Timestamp.now(tz="UTC").floor("5min").tz_localize(None) - pd.Timedelta(minutes=5)
        row = {"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}
        assert post(srv, payload(ts, row)) == 403
        assert store.load("MNQ") == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_http_health_from_localhost(server, store, bars):
    srv, _ = server
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
    conn.request("GET", "/health")
    resp = conn.getresponse()
    assert resp.status == 200 and "last_bars" in json.loads(resp.read())
    conn.close()


def test_refuses_weak_secret(store):
    with pytest.raises(ValueError, match="at least"):
        tv_feed.make_server(store, "short", host="127.0.0.1", port=0)
