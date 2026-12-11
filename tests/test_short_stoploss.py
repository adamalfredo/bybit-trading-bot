import importlib.util
from pathlib import Path

import pytest


def load_short_bot():
    path = Path(__file__).parents[1] / "main-short-pullback.py"
    spec = importlib.util.spec_from_file_location("short_stoploss_test", path)
    bot = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bot)
    return bot


@pytest.mark.parametrize(
    ("ret_code", "expected"),
    [(0, True), (34040, True), (10001, False)],
)
def test_short_stoploss_reports_exchange_rejection(monkeypatch, ret_code, expected):
    bot = load_short_bot()

    class Response:
        def json(self):
            return {"retCode": ret_code, "retMsg": "parameter error"}

    messages = []
    monkeypatch.setattr(bot, "get_last_price", lambda _symbol: 100.0)
    monkeypatch.setattr(bot, "get_instrument_info", lambda _symbol: {"price_step": 0.01})
    monkeypatch.setattr(bot, "_bybit_signed_post", lambda *_args: Response())
    monkeypatch.setattr(bot, "log", messages.append)

    assert bot.set_position_stoploss_short("BTCUSDT", 105.0) is expected
    if not expected:
        assert any("10001" in message for message in messages)


@pytest.mark.parametrize("accepted", [False, True])
def test_unprotected_short_remains_tracked_until_exchange_confirms_closure(monkeypatch, accepted):
    bot = load_short_bot()
    bot.add_open("BTCUSDT")
    bot.set_position("BTCUSDT", {"qty": 0.1, "sl_price": 105.0})
    alerts = []
    monkeypatch.setattr(bot, "market_close_short", lambda _symbol, _qty: accepted)
    monkeypatch.setattr(bot, "notify_telegram", alerts.append)

    assert bot.close_unprotected_position("BTCUSDT", 0.1) is accepted
    assert "BTCUSDT" in bot.open_positions
    assert bot.get_position("BTCUSDT") is not None
    if not accepted:
        assert alerts and "VERIFICA MANUALE" in alerts[0]


def test_invalid_short_fill_is_tracked_and_closed(monkeypatch):
    bot = load_short_bot()
    alerts = []
    closes = []
    monkeypatch.setattr(bot, "notify_telegram", alerts.append)
    monkeypatch.setattr(bot, "market_close_short", lambda symbol, qty: closes.append((symbol, qty)) or False)

    bot.close_invalid_fill("BTCUSDT", 0.1, 106.0, 105.0)

    assert closes == [("BTCUSDT", 0.1)]
    assert "BTCUSDT" in bot.open_positions
    assert bot.get_position("BTCUSDT")["sl_price"] == 105.0
    assert alerts
