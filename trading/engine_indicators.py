"""Pure indicator math extracted from analyze.py (move-only refactor, step 1).

No network, DB, config, logging or module-level state in here on purpose: these
functions are pure pandas/numpy transforms so they can be imported and tested
without pulling in the rest of analyze.py.
"""

import numpy as np
import pandas as pd


def calculate_ema(data: pd.Series, period: int) -> pd.Series:
    return data.ewm(span=period, adjust=False, min_periods=period).mean()


def calculate_rsi(data: pd.Series, period: int) -> pd.Series:
    delta = data.diff()
    gain  = delta.clip(lower=0)
    loss  = -delta.clip(upper=0)
    avg_gain = pd.Series(np.nan, index=data.index, dtype="float64")
    avg_loss = pd.Series(np.nan, index=data.index, dtype="float64")
    if len(data) <= period:
        return pd.Series(np.nan, index=data.index, dtype="float64")
    avg_gain.iloc[period] = gain.iloc[1: period + 1].mean()
    avg_loss.iloc[period] = loss.iloc[1: period + 1].mean()
    for i in range(period + 1, len(data)):
        avg_gain.iloc[i] = (avg_gain.iloc[i - 1] * (period - 1) + gain.iloc[i]) / period
        avg_loss.iloc[i] = (avg_loss.iloc[i - 1] * (period - 1) + loss.iloc[i]) / period
    rs  = avg_gain / avg_loss
    rsi = 100 - (100 / (1 + rs))
    rsi = rsi.where(avg_loss != 0, 100)
    rsi = rsi.where(avg_gain != 0, 0)
    flat = (avg_gain == 0) & (avg_loss == 0)
    rsi = rsi.where(~flat, 50)
    return rsi


def calculate_macd(data: pd.Series, fast=12, slow=26, signal=9):
    ema_fast    = calculate_ema(data, fast)
    ema_slow    = calculate_ema(data, slow)
    macd_line   = ema_fast - ema_slow
    signal_line = macd_line.ewm(span=signal, adjust=False, min_periods=signal).mean()
    return macd_line, signal_line, macd_line - signal_line


def calculate_adx(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Wilder's ADX: objective trend-strength cross-check for the qualitative continuation-vs-chop
    reading already done in the prompts. High ADX = trending (structure-break continuation more
    reliable); low ADX = ranging (breakouts more prone to fail). Direction is NOT read from this —
    only strength; +DI/-DI are intermediate and not exposed."""
    high, low, close = df["high"], df["low"], df["close"]
    prev_high, prev_low, prev_close = high.shift(1), low.shift(1), close.shift(1)

    up_move = high - prev_high
    down_move = prev_low - low
    plus_dm = pd.Series(np.where((up_move > down_move) & (up_move > 0), up_move, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((down_move > up_move) & (down_move > 0), down_move, 0.0), index=df.index)

    tr = pd.concat([
        (high - low), (high - prev_close).abs(), (low - prev_close).abs(),
    ], axis=1).max(axis=1)

    smoothed_tr = tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    plus_di = 100 * plus_dm.ewm(alpha=1 / period, adjust=False, min_periods=period).mean() / smoothed_tr
    minus_di = 100 * minus_dm.ewm(alpha=1 / period, adjust=False, min_periods=period).mean() / smoothed_tr

    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di)
    return dx.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()


def add_indicators(df: pd.DataFrame | None) -> pd.DataFrame | None:
    # No artificial minimum history here beyond what each indicator itself needs to produce a real
    # (non-NaN) value — every calculate_* function below already uses min_periods=<its own period>,
    # so dropna() at the end naturally trims exactly the leading rows that don't have enough history
    # yet. A coin too new to clear an indicator's own min_periods ends up with a short or empty
    # result, which the timeframe-omission logic downstream (see _v50_closed_df, _analysis_row,
    # _missing_critical_timeframes) already handles — Python must not additionally reject a coin's
    # real, available history just because it is short.
    if df is None:
        return None
    r = df.copy()
    r["ema_7"], r["ema_20"], r["ema_25"], r["ema_50"] = (
        calculate_ema(r["close"], 7),
        calculate_ema(r["close"], 20),
        calculate_ema(r["close"], 25),
        calculate_ema(r["close"], 50),
    )
    r["rsi_6"], r["rsi_12"], r["rsi_24"] = (
        calculate_rsi(r["close"], 6),
        calculate_rsi(r["close"], 12),
        calculate_rsi(r["close"], 24),
    )
    r["macd_line"], r["macd_signal"], r["macd_hist"] = calculate_macd(r["close"])
    r["adx_14"] = calculate_adx(r, 14)
    # Baseline excludes the current candle so a real spike isn't diluted by itself.
    r["vol_ma20"]  = r["volume"].shift(1).rolling(20).mean()
    r["vol_ratio"] = r["volume"] / r["vol_ma20"]
    # A fully flat candle run (zero true range) or a zero-volume baseline divides to inf, which
    # dropna() alone doesn't catch — turn those into NaN too so they're dropped like any other
    # incomplete row instead of leaking a literal "inf" into the LLM prompt.
    r = r.replace([np.inf, -np.inf], np.nan)
    return r.dropna().reset_index(drop=True)


def calculate_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high, low, close = df["high"], df["low"], df["close"]
    prev_close = close.shift(1)
    tr = pd.concat([
        (high - low),
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()


def calculate_daily_vwap(df: pd.DataFrame) -> pd.Series:
    tp = (df["high"] + df["low"] + df["close"]) / 3.0
    vol = df["volume"].astype(float)
    try:
        days = pd.to_datetime(df["timestamp"], utc=True).dt.date
    except Exception:
        return pd.Series(np.nan, index=df.index, dtype="float64")
    vwap = pd.Series(np.nan, index=df.index, dtype="float64")
    for _, idx in df.groupby(days).groups.items():
        group_idx = df.index[idx] if not isinstance(idx, list) else idx
        cum_pv = (tp.loc[group_idx] * vol.loc[group_idx]).cumsum()
        cum_v = vol.loc[group_idx].cumsum().replace(0, np.nan)
        vwap.loc[group_idx] = cum_pv / cum_v
    return vwap


def add_indicators_futures(df: pd.DataFrame | None) -> pd.DataFrame | None:
    if df is None:
        return None
    r = df.copy()
    r["ema_20"] = calculate_ema(r["close"], 20)
    r["ema_50"] = calculate_ema(r["close"], 50)
    r["ema_200"] = calculate_ema(r["close"], 200)
    r["rsi_14"] = calculate_rsi(r["close"], 14)
    r["adx_14"] = calculate_adx(r, 14)
    r["atr_14"] = calculate_atr(r, 14)
    r["vol_ma20"] = r["volume"].shift(1).rolling(20).mean()
    r["vol_ratio"] = r["volume"] / r["vol_ma20"]
    r["rng"] = (r["high"] - r["low"]) / r["atr_14"]
    hl_range = (r["high"] - r["low"]).replace(0, np.nan)
    r["cl_pct"] = (r["close"] - r["low"]) / hl_range * 100.0
    r["cl_pct"] = r["cl_pct"].fillna(50.0)
    r["vwap"] = calculate_daily_vwap(r)
    r = r.replace([np.inf, -np.inf], np.nan)
    required = ["ema_20", "ema_50", "rsi_14", "atr_14", "vol_ratio", "rng", "cl_pct"]
    return r.dropna(subset=required).reset_index(drop=True)
