"""
tv_feed.py — real-time MNQ/MES bars from TradingView alerts.

TradingView has no data API for individuals; its sanctioned way to get data
out is a webhook alert. A small Pine script (tradingview/bot_bar_sender.pine)
fires on every confirmed 5-minute bar close and POSTs the bar here as JSON.

This module has two halves:

  Receiver  — `python3 tv_feed.py` runs a tiny HTTP server (standard library
              only) as its own always-on process (see deploy/tv-receiver.service).
              It checks the sender's IP and a shared secret, validates the bar,
              appends it to a daily JSONL file and answers in well under
              TradingView's 3-second timeout.
  Reader    — marketdata.py calls get_frame() to turn the stored bars into the
              same DataFrame shape tt_marketdata.py produced (index "timestamp",
              naive UTC; columns open/high/low/close/volume), building 15-min and
              1-hour bars from complete 5-min buckets only.

Running the receiver separately means bars keep arriving overnight and across
bot restarts, so indicators are warm by the 9:45 ET window. Storage is plain
files: no database, no new dependencies.

TradingView webhook rules this follows (TradingView help center, Nov 2026):
ports 80/443 only, 2FA required on the account, requests cancelled after 3 s,
sent from four published IPs, no retries.
"""
from __future__ import annotations

import hmac
import json
import math
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pandas as pd

from safety import symbol_root

# TradingView's published webhook source addresses.
TRADINGVIEW_IPS = ("52.89.214.238", "34.212.75.30", "54.218.53.128", "52.32.178.7")

BAR_SECONDS = 300            # alerts are sent from 5-minute charts
MAX_BODY_BYTES = 4096        # a bar is ~250 bytes
MAX_FUTURE_SKEW_S = 15       # bar must have closed (allow small clock drift)
MAX_BAR_AGE_DAYS = 7         # reject anything older (replays, typos)
MIN_SECRET_LEN = 16
TF_TO_MINUTES = {"5min": 5, "15min": 15, "1hour": 60}
FILE_PREFIX = "bars-"


class BarRejected(ValueError):
    """A webhook that must not be stored. `status` is the HTTP code to return."""

    def __init__(self, reason: str, status: int = 400):
        super().__init__(reason)
        self.reason = reason
        self.status = status


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
def _price(value, name):
    if isinstance(value, bool):
        raise BarRejected(f"{name} must be a number")
    try:
        out = float(value)
    except (TypeError, ValueError):
        raise BarRejected(f"{name} must be a number")
    if not math.isfinite(out):
        raise BarRejected(f"{name} must be finite")
    return out


def parse_bar(body: bytes, secret: str, instruments=("MNQ", "MES"),
              now: float | None = None) -> dict:
    """
    Validate one webhook body. Returns
    {"symbol": "MNQ", "time": <bar START, epoch s>, "open", "high", "low", "close", "volume"}
    or raises BarRejected. Never includes the secret in an error message.
    """
    now = time.time() if now is None else now
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise BarRejected("body is not valid JSON")
    if not isinstance(data, dict):
        raise BarRejected("body must be a JSON object")

    sent = data.get("secret")
    if not isinstance(sent, str) or not hmac.compare_digest(sent.encode(), secret.encode()):
        raise BarRejected("bad or missing secret", status=401)

    tf = str(data.get("tf", ""))
    if tf != "5":
        raise BarRejected(f"only 5-minute bars are accepted (tf={tf!r})")

    root = symbol_root(str(data.get("symbol", "")))
    if root not in instruments:
        raise BarRejected(f"symbol {data.get('symbol')!r} is not one of {list(instruments)}")

    raw_time = data.get("time")
    if isinstance(raw_time, bool) or not isinstance(raw_time, (int, float)):
        raise BarRejected("time must be the bar open time in epoch milliseconds")
    start = float(raw_time) / 1000.0
    if start % BAR_SECONDS:
        raise BarRejected("time is not on a 5-minute boundary")
    if start + BAR_SECONDS > now + MAX_FUTURE_SKEW_S:
        raise BarRejected("bar has not closed yet (check the alert fires on bar close)")
    if start < now - MAX_BAR_AGE_DAYS * 86400:
        raise BarRejected("bar is older than 7 days")

    o, h, l, c = (_price(data.get(k), k) for k in ("open", "high", "low", "close"))
    v = _price(data.get("volume"), "volume")
    if min(o, h, l, c) <= 0:
        raise BarRejected("prices must be positive")
    if v < 0:
        raise BarRejected("volume must be >= 0")
    if h < max(o, c, l) or l > min(o, c, h):
        raise BarRejected("high/low don't contain open/close")

    return {"symbol": root, "time": int(start), "open": o, "high": h, "low": l,
            "close": c, "volume": v}


# --------------------------------------------------------------------------- #
# Storage: one JSONL file per UTC day, append-only
# --------------------------------------------------------------------------- #
class BarStore:
    def __init__(self, directory):
        self.dir = Path(directory)
        self._lock = threading.Lock()

    def _path(self, epoch: float) -> Path:
        day = datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d")
        return self.dir / f"{FILE_PREFIX}{day}.jsonl"

    def append(self, bar: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        line = json.dumps({**bar, "received": round(time.time(), 3)}, separators=(",", ":"))
        with self._lock, open(self._path(bar["time"]), "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()

    def load(self, symbol: str, days: int = 5, now: float | None = None) -> list[dict]:
        """Bars for one symbol from the last `days` UTC days, oldest first.
        A re-sent bar replaces the earlier copy (last write wins)."""
        now = time.time() if now is None else now
        root = symbol_root(symbol)
        bars: dict[int, dict] = {}
        for d in range(days, -1, -1):
            path = self._path(now - d * 86400)
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except FileNotFoundError:
                continue
            for line in lines:
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue  # a torn last line after a crash
                if rec.get("symbol") == root:
                    bars[int(rec["time"])] = rec
        return [bars[t] for t in sorted(bars)]

    def last_bar_times(self, symbols=("MNQ", "MES")) -> dict[str, str | None]:
        out = {}
        for sym in symbols:
            bars = self.load(sym, days=1)
            out[sym] = (datetime.fromtimestamp(bars[-1]["time"], timezone.utc)
                        .strftime("%Y-%m-%d %H:%M UTC") if bars else None)
        return out


def get_frame(store: BarStore, symbol: str, timeframe: str = "5min", count: int = 100,
              days: int = 5, now: float | None = None) -> pd.DataFrame | None:
    """
    Stored bars as the bot's standard DataFrame, or None if there are none.
    15min / 1hour bars are built from 5-min bars; a bucket is only included once
    its full period has elapsed (in-progress bars are dropped, as with the live
    tastytrade feed). Missing 5-min bars are NOT filled with fake prices.
    """
    minutes = TF_TO_MINUTES.get(timeframe)
    if minutes is None:
        return None
    bars = store.load(symbol, days=days, now=now)
    if not bars:
        return None
    df = pd.DataFrame(bars)
    df.index = pd.to_datetime(df["time"], unit="s").astype("datetime64[ns]")  # naive UTC, like tastytrade
    df.index.name = "timestamp"
    df = df[["open", "high", "low", "close", "volume"]].astype(float)

    if minutes == 5:
        return df.tail(count)

    last_5m_end = df.index[-1] + pd.Timedelta(minutes=5)
    agg = df.resample(f"{minutes}min", label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
    agg = agg.dropna(subset=["open"])                           # periods with no bars at all
    agg = agg[agg.index + pd.Timedelta(minutes=minutes) <= last_5m_end]
    agg.index.name = "timestamp"
    return agg.tail(count)


# --------------------------------------------------------------------------- #
# HTTP receiver
# --------------------------------------------------------------------------- #
def make_handler(store: BarStore, secret: str, allowed_ips, instruments=("MNQ", "MES"),
                 path: str = "/tv", log=print):
    allowed = set(allowed_ips)

    class Handler(BaseHTTPRequestHandler):
        server_version = "tv-feed"
        sys_version = ""

        def log_message(self, *args):  # default logging would print request lines
            pass

        def _reply(self, status: int, text: str) -> None:
            body = (text + "\n").encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            ip = self.client_address[0]
            try:
                if ip not in allowed:
                    raise BarRejected(f"sender {ip} is not an allowed TradingView address", 403)
                if self.path.split("?")[0] != path:
                    raise BarRejected("unknown path", 404)
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    raise BarRejected("empty body")
                if length > MAX_BODY_BYTES:
                    raise BarRejected("body too large", 413)
                bar = parse_bar(self.rfile.read(length), secret, instruments)
                store.append(bar)
            except BarRejected as exc:
                log(f"[tv-feed] REJECTED {exc.status} from {ip}: {exc.reason}")
                self._reply(exc.status, "rejected")
                return
            except Exception as exc:  # never let one bad request kill the server
                log(f"[tv-feed] ERROR from {ip}: {type(exc).__name__}: {exc}")
                self._reply(500, "error")
                return
            stamp = datetime.fromtimestamp(bar["time"], timezone.utc).strftime("%H:%M")
            log(f"[tv-feed] {bar['symbol']} {stamp}Z close {bar['close']}")
            self._reply(200, "ok")

        def do_GET(self):
            # Health check for you, from the VPS itself only.
            if self.client_address[0] not in ("127.0.0.1", "::1") or self.path != "/health":
                self._reply(404, "not found")
                return
            self._reply(200, json.dumps({"last_bars": store.last_bar_times(instruments)}))

    return Handler


def make_server(store: BarStore, secret: str, host: str = "0.0.0.0", port: int = 80,
                allowed_ips=TRADINGVIEW_IPS, instruments=("MNQ", "MES"), log=print):
    if len(secret or "") < MIN_SECRET_LEN:
        raise ValueError(f"TV_WEBHOOK_SECRET must be at least {MIN_SECRET_LEN} characters")
    handler = make_handler(store, secret, allowed_ips, instruments, log=log)
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def main() -> int:
    import config
    secret = getattr(config, "TV_WEBHOOK_SECRET", None) or ""
    port = int(getattr(config, "TV_WEBHOOK_PORT", 80))
    store = BarStore(getattr(config, "TV_BAR_DIR", "tv_bars"))
    allowed = list(getattr(config, "TV_ALLOWED_IPS", TRADINGVIEW_IPS))
    try:
        server = make_server(store, secret, port=port, allowed_ips=allowed,
                             instruments=tuple(config.INSTRUMENTS))
    except ValueError as exc:
        print(f"[tv-feed] {exc}. Generate one with: "
              f"python3 -c \"import secrets; print(secrets.token_urlsafe(24))\"")
        return 2
    print(f"[tv-feed] listening on port {port}, saving bars to {store.dir.resolve()}")
    print(f"[tv-feed] accepting POST /tv from {', '.join(allowed)}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
