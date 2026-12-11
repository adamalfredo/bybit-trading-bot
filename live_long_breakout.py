"""Live signals and bar-based exits for the long breakout strategy."""

from __future__ import annotations

from typing import Callable, Optional

import pandas as pd

from strategy_v2 import atr, build_signal_frame, ema


RSI_MIN = 55.0
RSI_MAX = 78.0
STOP_LOOKBACK = 20
STOP_ATR_BUFFER = 1.0
TRAIL_TRIGGER_R = 1.0
TRAIL_ATR_MULTIPLE = 2.0
MAX_HOLD_BARS = 24
BAR_SECONDS = 4 * 3600
BREAKOUT_PREFIX = "PB-B-"


def _timestamps(frame: pd.DataFrame) -> pd.Series:
    if "ts" in frame.columns:
        return pd.to_datetime(frame["ts"], utc=True)
    return pd.to_datetime(frame["timestamp"].astype("int64"), unit="ms", utc=True)


def _daily_regime_ok(daily: pd.DataFrame, signal_time: pd.Timestamp) -> bool:
    if len(daily) < 55:
        return False
    dates = _timestamps(daily).dt.normalize()
    cutoff = signal_time.normalize() - pd.Timedelta(days=1)
    valid = daily.loc[dates <= cutoff]
    if len(valid) < 55 or dates.loc[valid.index].iloc[-1] != cutoff:
        return False
    daily_ema = ema(valid["Close"], 50)
    return bool(valid["Close"].iloc[-1] > daily_ema.iloc[-1] > daily_ema.iloc[-6])


def get_breakout_signal(
    symbol: str,
    fetch_klines: Callable[..., Optional[pd.DataFrame]],
    diagnostics: Optional[dict] = None,
) -> Optional[dict]:
    def reject(reason: str) -> None:
        if diagnostics is not None:
            diagnostics["reason"] = reason

    candles = fetch_klines(symbol, interval="240", limit=120)
    daily = fetch_klines(symbol, interval="D", limit=100)
    if candles is None or len(candles) < 70 or daily is None:
        reject("history_unavailable")
        return None

    signal_time = _timestamps(candles).iloc[-2]
    if not _daily_regime_ok(daily, signal_time):
        reject("daily_long_regime_failed")
        return None
    signals = build_signal_frame(
        candles[["Open", "High", "Low", "Close", "Volume"]],
        direction="long", strategy_name="breakout", rsi_min=RSI_MIN, rsi_max=RSI_MAX,
    )
    idx = len(signals) - 2
    if not bool(signals["signal"].iloc[idx]):
        reject("breakout_not_confirmed")
        return None
    entry = float(signals["Close"].iloc[idx])
    atr_value = float(signals["atr14"].iloc[idx])
    stop = float(signals["Low"].iloc[idx - STOP_LOOKBACK + 1:idx + 1].min()) - STOP_ATR_BUFFER * atr_value
    risk = entry - stop
    if not all(pd.notna(v) for v in (entry, atr_value, stop, risk)) or entry <= 0 or atr_value <= 0 or stop <= 0 or risk <= 0:
        reject("invalid_entry_or_stop")
        return None
    previous_close = float(signals["Close"].iloc[idx - 1])
    volume_avg = float(signals["Volume"].iloc[idx - 20:idx].mean())
    ema20 = float(signals["ema20"].iloc[idx])
    if diagnostics is not None:
        diagnostics["reason"] = "signal_confirmed"
    return {
        "candle_time": str(signal_time),
        "entry_price": entry, "sl_price": stop, "r_dist": risk,
        "atr": atr_value, "rsi": float(signals["rsi14"].iloc[idx]),
        "ema20_4h": ema20, "dist_ema": (entry / ema20 - 1) * 100,
        "sl_pct": risk / entry * 100,
        "chg_1h": (entry / previous_close - 1) * 100,
        "chg_4h": (entry / float(signals["Close"].iloc[idx - 4]) - 1) * 100,
        "rvol": float(signals["Volume"].iloc[idx]) / volume_avg if volume_avg > 0 else 0,
        "min_rvol": 0.0, "base_range": 0.0, "base_max": 0.0,
        "norm_z": 0.0, "rr_est": 0.0, "max_hold_bars": MAX_HOLD_BARS,
        "strategy_mode": "breakout",
    }


def breakout_prefix(stop: str) -> str:
    token = stop.replace(".", "_")
    if not token.replace("_", "").isdigit() or token.count("_") > 1:
        raise ValueError("prezzo stop breakout non valido")
    prefix = f"{BREAKOUT_PREFIX}{token}-"
    if len(prefix) > 24:
        raise ValueError("prezzo stop troppo lungo per identificativo Bybit")
    return prefix


def initial_stop_from_link(link_id: str) -> float:
    if not link_id.startswith(BREAKOUT_PREFIX):
        raise ValueError("identificativo non breakout")
    token = link_id[len(BREAKOUT_PREFIX):].split("-", 1)[0]
    if not token.replace("_", "").isdigit() or token.count("_") > 1:
        raise ValueError("stop iniziale assente nell'identificativo breakout")
    stop = float(token.replace("_", "."))
    if stop <= 0:
        raise ValueError("stop iniziale breakout non valido")
    return stop


def last_long_bot_execution(symbol: str, get: Callable) -> Optional[tuple[str, float]]:
    data = get("/v5/execution/list", {
        "category": "linear", "symbol": symbol, "limit": 100,
    }).json()
    result = data.get("result")
    if data.get("retCode") != 0 or not isinstance(result, dict) or not isinstance(result.get("list"), list):
        raise RuntimeError(f"esecuzioni {symbol} non disponibili: {data.get('retCode')} {data.get('retMsg')}")
    executions = []
    for item in result["list"]:
        link = str(item.get("orderLinkId") or "")
        if (item.get("side") == "Buy" and item.get("execType") == "Trade"
                and (link.startswith(BREAKOUT_PREFIX) or link.startswith("PB-L-"))):
            executed_ms = int(item.get("execTime") or 0)
            if executed_ms > 0:
                executions.append((executed_ms, link))
    if not executions:
        return None
    executed_ms, link = max(executions)
    return link, executed_ms / 1000.0


def signal_already_executed(candle_time: str, execution: Optional[tuple[str, float]]) -> bool:
    if not execution or not execution[0].startswith(BREAKOUT_PREFIX):
        return False
    signal_start = pd.Timestamp(candle_time).timestamp()
    return signal_start + BAR_SECONDS <= execution[1] < signal_start + 2 * BAR_SECONDS


def signal_is_current(candle_time: str, now: float) -> bool:
    signal_start = pd.Timestamp(candle_time).timestamp()
    return signal_start == (int(now // BAR_SECONDS) - 1) * BAR_SECONDS


def evaluate_breakout_exit(
    candles: pd.DataFrame, entry_time: float, entry_price: float, initial_stop: float,
) -> tuple[str, float]:
    """Reconstruct the shadow model from closed 4h bars, including after a restart."""
    if len(candles) < 60 or entry_time <= 0 or entry_price <= initial_stop or initial_stop <= 0:
        raise ValueError("dati insufficienti per la gestione breakout")
    times = _timestamps(candles)
    entry_bar = pd.to_datetime(int(entry_time // BAR_SECONDS) * BAR_SECONDS, unit="s", utc=True)
    closed = candles.iloc[:-1].copy()
    closed_times = times.iloc[:-1]
    if closed_times.empty or closed_times.iloc[-1] < entry_bar:
        return "hold", initial_stop
    selected = closed_times >= entry_bar
    trade_times = closed_times[selected]
    if trade_times.empty or trade_times.iloc[0] != entry_bar:
        raise ValueError("candela di ingresso breakout non disponibile")
    if len(trade_times) > 1 and not (trade_times.diff().iloc[1:] == pd.Timedelta(seconds=BAR_SECONDS)).all():
        raise ValueError("candele breakout mancanti")
    atr_values = atr(candles["High"], candles["Low"], candles["Close"], 14).iloc[:-1]
    risk = entry_price - initial_stop
    high_water = entry_price
    stop = initial_stop
    for count, (bar, atr_value) in enumerate(zip(closed.loc[selected].itertuples(), atr_values[selected]), start=1):
        if float(bar.Open) <= stop or float(bar.Low) <= stop:
            return "stop", stop
        high_water = max(high_water, float(bar.High))
        if float(bar.Close) - entry_price >= TRAIL_TRIGGER_R * risk:
            stop = max(stop, high_water - TRAIL_ATR_MULTIPLE * float(atr_value))
        if count >= MAX_HOLD_BARS:
            return "time_stop", stop
    return "hold", stop
