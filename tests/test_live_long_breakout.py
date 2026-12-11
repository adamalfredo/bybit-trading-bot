import importlib.util
from pathlib import Path

import pandas as pd
import pytest

import live_long_breakout as breakout


def load_bot():
    spec = importlib.util.spec_from_file_location(
        "breakout_long_test", Path(__file__).parents[1] / "main-pullback.py")
    bot = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bot)
    return bot


def candles(count=120):
    times = pd.date_range("2026-01-01", periods=count, freq="4h", tz="UTC")
    return pd.DataFrame({
        "timestamp": [str(int(t.timestamp() * 1000)) for t in times],
        "Open": [100.0] * count, "High": [101.0] * count,
        "Low": [99.0] * count, "Close": [100.0] * count,
        "Volume": [1000.0] * count,
    })


def test_signal_uses_closed_bar_and_twenty_bar_stop(monkeypatch):
    bars = candles()
    daily_times = pd.date_range("2025-10-12", periods=100, freq="D", tz="UTC")
    daily = pd.DataFrame({
        "timestamp": [str(int(t.timestamp() * 1000)) for t in daily_times],
        "Close": [100.0 + i for i in range(100)],
    })
    bars.loc[118, "Low"] = 95.0
    bars.loc[119, "Low"] = 1.0

    def signal_frame(frame, **_kwargs):
        frame = frame.copy()
        frame["signal"] = False
        frame.loc[118, "signal"] = True
        frame["atr14"] = 2.0
        frame["rsi14"] = 60.0
        frame["ema20"] = 98.0
        return frame

    monkeypatch.setattr(breakout, "build_signal_frame", signal_frame)
    signal = breakout.get_breakout_signal(
        "BTCUSDT", lambda _s, interval, limit: daily if interval == "D" else bars)

    assert signal["sl_price"] == 93.0
    assert signal["r_dist"] == 7.0
    assert signal["max_hold_bars"] == 24
    assert signal["candle_time"] == str(breakout._timestamps(bars).iloc[-2])


def test_exit_reconstructs_trailing_stop_after_restart(monkeypatch):
    bars = candles()
    entry_index = 116
    bars.loc[116, ["High", "Close"]] = [104.0, 103.0]
    monkeypatch.setattr(breakout, "atr", lambda high, *_args: pd.Series(1.0, index=high.index))
    entry_time = int(bars.loc[entry_index, "timestamp"]) / 1000

    action, stop = breakout.evaluate_breakout_exit(
        bars.iloc[:118], entry_time, entry_price=100, initial_stop=98)
    assert action == "hold"
    assert stop == pytest.approx(102)

    bars.loc[117, ["Open", "High", "Low", "Close"]] = [103, 104, 101.5, 102.5]
    action, stop = breakout.evaluate_breakout_exit(
        bars.iloc[:119], entry_time, entry_price=100, initial_stop=98)
    assert action == "stop"
    assert stop == pytest.approx(102)


def test_exit_after_twenty_four_closed_bars():
    bars = candles()
    entry_time = int(bars.loc[95, "timestamp"]) / 1000
    action, _ = breakout.evaluate_breakout_exit(bars, entry_time, 100, 90)
    assert action == "time_stop"


def test_exit_refuses_missing_candle_history():
    bars = candles().drop(index=114).reset_index(drop=True)
    entry_time = int(bars.loc[110, "timestamp"]) / 1000
    with pytest.raises(ValueError, match="mancanti"):
        breakout.evaluate_breakout_exit(bars, entry_time, 100, 90)


def test_original_stop_survives_order_identifier_roundtrip():
    prefix = breakout.breakout_prefix("0.00123000")
    assert breakout.initial_stop_from_link(prefix + "abcdef") == pytest.approx(0.00123)
    assert len(prefix) <= 24


def test_breakout_is_default_live_mode(monkeypatch):
    monkeypatch.delenv("LIVE_STRATEGY_MODE", raising=False)
    bot = load_bot()
    assert bot.LIVE_STRATEGY_MODE == "breakout"
    assert bot.BREAKOUT_MODE


def test_daily_filter_uses_day_before_signal():
    times = pd.date_range("2025-01-01", periods=80, freq="D", tz="UTC")
    daily = pd.DataFrame({
        "ts": times, "Close": [100.0] * 79 + [200.0],
    })
    assert not breakout._daily_regime_ok(daily, times[-1])
    daily.loc[78, "Close"] = 150.0
    assert breakout._daily_regime_ok(daily, times[-1])


def test_signal_reuses_actual_breakout_predicate():
    values = []
    price = 100.0
    for i in range(180):
        price += 0.04 if i < 70 else (0.12 if i % 2 == 0 else -0.11) if i < 110 else 0.42 if i < 125 else 0.22
        values.append(price)
    bars = candles(180)
    bars["Open"] = [p * 0.999 for p in values]
    bars["High"] = [p * (1.0015 + 0.0005 * (i % 2)) for i, p in enumerate(values)]
    bars["Low"] = [p * (0.9985 - 0.0004 * (i % 2)) for i, p in enumerate(values)]
    bars["Close"] = values
    signals = breakout.build_signal_frame(
        bars[["Open", "High", "Low", "Close", "Volume"]],
        direction="long", strategy_name="breakout", rsi_min=55, rsi_max=78)
    idx = next(i for i in range(70, 179) if signals["signal"].iloc[i])
    selected = bars.iloc[:idx + 2].copy()
    daily = pd.DataFrame({
        "ts": pd.date_range("2025-10-01", periods=120, freq="D", tz="UTC"),
        "Close": [100.0 + i for i in range(120)],
    })
    signal = breakout.get_breakout_signal(
        "BTCUSDT", lambda _s, interval, limit: daily if interval == "D" else selected)
    assert signal is not None
    assert signal["entry_price"] == pytest.approx(values[idx])
    assert signal["sl_price"] == pytest.approx(
        selected["Low"].iloc[idx - 19:idx + 1].min() - signals["atr14"].iloc[idx])


def test_duplicate_signal_detected_after_restart():
    signal_time = "2026-01-01 04:00:00+00:00"
    prefix = breakout.breakout_prefix("95.00")
    executed_at = pd.Timestamp("2026-01-01 08:02:00+00:00").timestamp()
    assert breakout.signal_already_executed(signal_time, (prefix + "abc", executed_at))
    assert not breakout.signal_already_executed(signal_time, ("PB-L-old", executed_at))


def test_stale_signal_and_daily_history_are_rejected():
    now = pd.Timestamp("2026-01-01 08:02:00+00:00").timestamp()
    assert breakout.signal_is_current("2026-01-01 04:00:00+00:00", now)
    assert not breakout.signal_is_current("2026-01-01 00:00:00+00:00", now)
    daily = pd.DataFrame({
        "ts": pd.date_range("2025-09-01", periods=100, freq="D", tz="UTC"),
        "Close": list(range(100, 200)),
    })
    assert not breakout._daily_regime_ok(daily, pd.Timestamp("2026-01-01", tz="UTC"))


def test_sync_recovers_original_breakout_stop_and_strategy(monkeypatch):
    bot = load_bot()
    link = breakout.breakout_prefix("95.00") + "abc"
    position = {
        "symbol": "BTCUSDT", "side": "Buy", "size": "1",
        "avgPrice": "100", "stopLoss": "102", "trailingStop": "",
    }

    class Response:
        def json(self):
            return {"retCode": 0, "result": {"list": [position]}}

    monkeypatch.setattr(bot, "_bybit_signed_get", lambda *_args: Response())
    monkeypatch.setattr(bot, "last_long_bot_execution", lambda *_args: (link, 123456))
    monkeypatch.setattr(bot, "fetch_klines", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(bot, "get_last_price", lambda _symbol: 105)

    assert bot.sync_positions_from_wallet()
    state = bot.get_position("BTCUSDT")
    assert state["strategy_mode"] == "breakout"
    assert state["initial_stop"] == 95
    assert state["sl_price"] == 102
    assert state["orig_r_dist"] == 5
    assert state["entry_time"] == 123456
    assert state["tp_order_id"] == ""


def test_sync_keeps_existing_mean_reversion_position_on_old_exit(monkeypatch):
    bot = load_bot()
    position = {
        "symbol": "BTCUSDT", "side": "Buy", "size": "1",
        "avgPrice": "100", "stopLoss": "95", "trailingStop": "",
    }

    class Response:
        def json(self):
            return {"retCode": 0, "result": {"list": [position]}}

    monkeypatch.setattr(bot, "_bybit_signed_get", lambda *_args: Response())
    monkeypatch.setattr(bot, "last_long_bot_execution", lambda *_args: ("PB-L-abc", 123456))
    monkeypatch.setattr(bot, "get_last_price", lambda _symbol: 100)
    monkeypatch.setattr(bot, "find_tp_order_long", lambda _symbol: "old-tp")
    assert bot.sync_positions_from_wallet()
    state = bot.get_position("BTCUSDT")
    assert state["strategy_mode"] == "mean_reversion"
    assert state["tp_order_id"] == "old-tp"
    assert state["target_price"] == pytest.approx(105.5)


def test_sync_does_not_guess_strategy_when_execution_query_fails(monkeypatch):
    bot = load_bot()
    position = {
        "symbol": "BTCUSDT", "side": "Buy", "size": "1",
        "avgPrice": "100", "stopLoss": "95", "trailingStop": "",
    }

    class Response:
        def json(self):
            return {"retCode": 0, "result": {"list": [position]}}

    monkeypatch.setattr(bot, "_bybit_signed_get", lambda *_args: Response())

    def failed(*_args):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(bot, "last_long_bot_execution", failed)
    assert bot.sync_positions_from_wallet() is False
    assert not bot.open_positions


def test_time_stop_requests_close_but_keeps_position_monitored(monkeypatch):
    bot = load_bot()
    entry_time = 100 * bot.BAR_SEC
    state = {
        "strategy_mode": "breakout", "entry_time": entry_time,
        "entry_price": 100, "initial_stop": 95, "sl_price": 95, "qty": 1,
    }
    bot.set_position("BTCUSDT", state)
    bot.add_open("BTCUSDT")
    monkeypatch.setattr(bot.time, "time", lambda: entry_time + 24 * bot.BAR_SEC)
    closes = []
    monkeypatch.setattr(bot, "market_close_partial",
                        lambda symbol, qty: closes.append((symbol, qty)) or True)

    bot.manage_breakout_position("BTCUSDT", state, 1, 101)
    assert closes == [("BTCUSDT", 1)]
    assert "BTCUSDT" in bot.open_positions
    assert bot.get_position("BTCUSDT") is state


def test_breakout_updates_exchange_stop_without_loosening(monkeypatch):
    bot = load_bot()
    state = {
        "strategy_mode": "breakout", "entry_time": 100 * bot.BAR_SEC,
        "entry_price": 100, "initial_stop": 95, "sl_price": 96, "qty": 1,
    }
    monkeypatch.setattr(bot.time, "time", lambda: 101 * bot.BAR_SEC)
    monkeypatch.setattr(bot, "fetch_klines", lambda *_args, **_kwargs: candles())
    monkeypatch.setattr(bot, "evaluate_breakout_exit", lambda *_args: ("hold", 102))
    monkeypatch.setattr(bot, "get_instrument_info", lambda _symbol: {"price_step": 0.1})
    stops = []
    monkeypatch.setattr(bot, "set_position_stoploss_long",
                        lambda symbol, stop: stops.append(stop) or True)
    bot.set_position("BTCUSDT", state)

    bot.manage_breakout_position("BTCUSDT", state, 1, 103)
    assert stops == [102]
    assert state["sl_price"] == 102
    monkeypatch.setattr(bot, "evaluate_breakout_exit", lambda *_args: ("hold", 99))
    bot.manage_breakout_position("BTCUSDT", state, 1, 103)
    assert stops == [102]


def test_breakout_signal_opens_live_position_without_fixed_take_profit(monkeypatch):
    bot = load_bot()
    signal = {
        "candle_time": "2026-01-01 04:00:00+00:00",
        "entry_price": 100.0, "sl_price": 95.0, "r_dist": 5.0,
        "sl_pct": 5.0, "chg_1h": 1.0, "chg_4h": 2.0, "rvol": 1.0,
        "min_rvol": 0.0, "base_range": 0.0, "base_max": 0.0, "norm_z": 0.0,
        "rr_est": 0.0, "ema20_4h": 98.0, "dist_ema": 2.0, "rsi": 60.0,
        "max_hold_bars": 24,
    }

    class Response:
        def json(self):
            return {"retCode": 0, "result": {"list": []}}

    class StopLoop(Exception):
        pass

    monkeypatch.setattr(bot, "_bybit_signed_get", lambda *_args: Response())
    monkeypatch.setattr(bot, "_update_btc_filter", lambda: None)
    monkeypatch.setattr(bot, "scan_due", lambda *_args: True)
    monkeypatch.setattr(bot, "check_circuit_breaker", lambda: False)
    monkeypatch.setattr(bot, "LONG_ENTRIES_ENABLED", True)
    monkeypatch.setattr(bot, "get_total_equity", lambda: 100.0)
    monkeypatch.setattr(bot, "scan_universe", lambda: [{"symbol": "BTCUSDT", "chg24h": 1.0}])
    monkeypatch.setattr(bot, "check_entry_signal", lambda *_args, **_kwargs: signal.copy())
    monkeypatch.setattr(bot, "last_long_bot_execution", lambda *_args: None)
    monkeypatch.setattr(bot, "get_last_price", lambda _symbol: 100.0)
    monkeypatch.setattr(bot, "get_instrument_info", lambda _symbol: {
        "price_step": 0.01, "min_qty": 0.01, "min_order_amt": 5,
    })
    monkeypatch.setattr(bot, "set_leverage", lambda _symbol: None)
    fills = []
    monkeypatch.setattr(bot, "market_long",
                        lambda symbol, amount, stop: fills.append((symbol, stop)) or (0.4, 100.0))
    monkeypatch.setattr(bot, "set_position_stoploss_long", lambda *_args: True)
    monkeypatch.setattr(bot, "notify_telegram", lambda _message: None)

    def no_tp(*_args):
        pytest.fail("breakout must not place a fixed take-profit")

    def sleep(seconds):
        if seconds == 0.5:
            raise StopLoop()

    monkeypatch.setattr(bot, "place_tp_limit_long", no_tp)
    monkeypatch.setattr(bot.time, "sleep", sleep)
    monkeypatch.setattr(bot.time, "time",
                        lambda: pd.Timestamp("2026-01-01 08:02:00+00:00").timestamp())

    with pytest.raises(StopLoop):
        bot.main_loop()
    assert fills == [("BTCUSDT", 95.0)]
    state = bot.get_position("BTCUSDT")
    assert state["strategy_mode"] == "breakout"
    assert state["initial_stop"] == 95.0
    assert state["target_price"] == 0.0
