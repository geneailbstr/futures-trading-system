"""Deterministic synthetic 5-min MNQ/MES bars for backtester tests (no network)."""
import numpy as np, pandas as pd
def synth(days=8, seed=7, start="2026-11-30 23:00"):
    """5-min bars, Globex hours (halt 22:00-23:00 UTC in winter), trending RTH moves."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=days*288, freq="5min")
    idx = idx[(idx.hour != 22)]                                  # 17-18 ET halt (EST)
    idx = idx[~idx.dayofweek.isin([5]) & ~((idx.dayofweek == 6) & (idx.hour < 23))]
    drift = np.where(((idx.hour*60+idx.minute)//90) % 2 == 0, 1.2, -1.0)  # alternating trends
    steps = drift + rng.normal(0, 6, len(idx))
    close = 26000 + np.cumsum(steps)
    open_ = np.r_[close[0], close[:-1]]
    high = np.maximum(open_, close) + rng.uniform(0.5, 6, len(idx))
    low = np.minimum(open_, close) - rng.uniform(0.5, 6, len(idx))
    vol = rng.integers(800, 6000, len(idx)).astype(float)
    mnq = pd.DataFrame({"open": open_, "high": high, "low": low, "close": close, "volume": vol},
                       index=pd.DatetimeIndex(idx, name="timestamp")).round(2)
    mes = (mnq[["open","high","low","close"]] * 0.26).round(2).assign(volume=vol * 0.7)
    return {"MNQ": mnq, "MES": mes}
