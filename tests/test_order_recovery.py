import importlib.util
from pathlib import Path

import pytest


@pytest.fixture(params=[
    ("main-pullback.py", "Buy", "set_position_stoploss_long"),
    ("main-short-pullback.py", "Sell", "set_position_stoploss_short"),
])
def bot_case(request):
    filename, side, stop_function = request.param
    path = Path(__file__).parents[1] / filename
    spec = importlib.util.spec_from_file_location("recovery_bot", path)
    bot = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bot)
    return bot, side, stop_function


class Response:
    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data


def test_invalid_fill_close_precedes_notification(bot_case, monkeypatch):
    bot, _, _ = bot_case
    events = []
    monkeypatch.setattr(bot, "close_unprotected_position",
                        lambda *_args: events.append("close"))
    monkeypatch.setattr(bot, "notify_telegram",
                        lambda _message: events.append("notify"))

    bot.close_invalid_fill("BTCUSDT", 1, 100, 101)

    assert events == ["close", "notify"]


def test_crossed_stop_is_not_silently_moved(bot_case, monkeypatch):
    bot, side, stop_function = bot_case
    posts = []
    monkeypatch.setattr(bot, "get_last_price", lambda _symbol: 100)
    monkeypatch.setattr(bot, "_bybit_signed_post",
                        lambda *args: posts.append(args))

    crossed_stop = 101 if side == "Buy" else 99
    assert getattr(bot, stop_function)("BTCUSDT", crossed_stop) is False
    assert not posts


def test_entry_passes_stop_to_reconciled_execution(bot_case, monkeypatch):
    bot, side, _ = bot_case
    monkeypatch.setattr(bot, "get_last_price", lambda _symbol: 100)
    monkeypatch.setattr(bot, "get_instrument_info", lambda _symbol: {
        "qty_step": 0.01, "min_qty": 0.01, "price_step": 0.1,
    })
    monkeypatch.setattr(bot, "get_usdt_balance", lambda: 1000)
    monkeypatch.setattr(bot, "get_bid_price" if side == "Buy" else "get_ask_price",
                        lambda _symbol: 100)
    calls = []
    monkeypatch.setattr(bot, "execute_entry",
                        lambda **kwargs: calls.append(kwargs) or (0.5, 100))

    stop = 95 if side == "Buy" else 105
    market = bot.market_long if side == "Buy" else bot.market_short
    assert market("BTCUSDT", 50, stop) == (0.5, 100)
    assert float(calls[0]["stop"]) == stop
    assert calls[0]["side"] == side


def test_entry_skips_notional_below_minimum_after_quantity_rounding(bot_case, monkeypatch):
    bot, side, _ = bot_case
    monkeypatch.setattr(bot, "get_last_price", lambda _symbol: 350)
    monkeypatch.setattr(bot, "get_instrument_info", lambda _symbol: {
        "qty_step": 0.01, "min_qty": 0.01, "price_step": 0.01, "min_order_amt": 5,
    })
    monkeypatch.setattr(bot, "get_usdt_balance", lambda: 1000)
    monkeypatch.setattr(bot, "get_bid_price" if side == "Buy" else "get_ask_price",
                        lambda _symbol: 350)
    calls = []
    monkeypatch.setattr(bot, "execute_entry", lambda **kwargs: calls.append(kwargs))
    market = bot.market_long if side == "Buy" else bot.market_short

    assert market("XMRUSDT", 6.5, 340 if side == "Buy" else 360) is None
    assert not calls


def test_restart_recovers_time_of_partially_filled_entry(bot_case, monkeypatch):
    bot, side, _ = bot_case
    prefix = "PB-L-" if side == "Buy" else "PB-S-"
    monkeypatch.setattr(bot, "_bybit_signed_get", lambda path, _params: Response(
        {"retCode": 0, "result": {"list": [
            {"side": side, "execType": "Trade", "orderLinkId": prefix + "abc",
             "execTime": "123000"},
        ]}}))

    assert bot.get_entry_time_from_orders("BTCUSDT") == 123


@pytest.mark.parametrize("response", [
    {"retCode": 10001, "retMsg": "request rejected"},
    {"retCode": 0, "result": {}},
])
def test_restart_sync_does_not_treat_failed_response_as_empty(bot_case, monkeypatch, response):
    bot, _, _ = bot_case
    monkeypatch.setattr(bot, "_bybit_signed_get",
                        lambda *_args: Response(response))

    assert bot.sync_positions_from_wallet() is False


def test_restart_sync_reads_all_position_pages(bot_case, monkeypatch):
    bot, _, _ = bot_case
    requests = []

    def get_page(_path, params):
        requests.append(params)
        cursor = "second" if len(requests) == 1 else ""
        return Response({"retCode": 0, "result": {"list": [], "nextPageCursor": cursor}})

    monkeypatch.setattr(bot, "_bybit_signed_get", get_page)

    assert bot.sync_positions_from_wallet() is True
    assert len(requests) == 2
    assert requests[1]["cursor"] == "second"


def test_restart_sync_rejects_position_without_entry_price(bot_case, monkeypatch):
    bot, side, _ = bot_case
    position = {"symbol": "BTCUSDT", "side": side, "size": "1", "avgPrice": ""}
    monkeypatch.setattr(bot, "_bybit_signed_get", lambda *_args: Response(
        {"retCode": 0, "result": {"list": [position]}}))

    assert bot.sync_positions_from_wallet() is False


def test_restart_closes_recovered_position_if_stop_rejected(bot_case, monkeypatch):
    bot, side, stop_function = bot_case
    position = {
        "symbol": "BTCUSDT", "side": side, "size": "1",
        "avgPrice": "100", "stopLoss": "", "trailingStop": "",
    }
    monkeypatch.setattr(bot, "_bybit_signed_get", lambda *_args: Response(
        {"retCode": 0, "result": {"list": [position]}}))
    monkeypatch.setattr(bot, "fetch_klines", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(bot, "get_last_price", lambda _symbol: 100)
    monkeypatch.setattr(bot, "get_entry_time_from_orders", lambda _symbol: 123)
    monkeypatch.setattr(bot, "find_tp_order_long" if side == "Buy" else "find_tp_order_short",
                        lambda _symbol: "")
    monkeypatch.setattr(bot, stop_function, lambda *_args: False)
    closes = []
    monkeypatch.setattr(bot, "close_unprotected_position",
                        lambda symbol, qty: closes.append((symbol, qty)))

    assert bot.sync_positions_from_wallet() is True
    assert closes == [("BTCUSDT", 1)]
    assert "BTCUSDT" in bot.open_positions
