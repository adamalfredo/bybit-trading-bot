"""Reconcile entry orders with Bybit before allowing a fallback or new trade."""

import time
import uuid
from decimal import Decimal, InvalidOperation
from typing import Callable, Optional


TERMINAL = {"Filled", "Cancelled", "Rejected", "Deactivated"}
DEFINITE_REJECTIONS = {
    10001, 10003, 10004, 10005, 10006, 10007, 10010, 10028,
    110007, 110094, 110125, 110126, 170137,
}


def last_entry_execution_time(symbol, side, prefix, get, log):
    try:
        data = get("/v5/execution/list", {
            "category": "linear", "symbol": symbol, "limit": 100,
        }).json()
        result = data.get("result")
        if data.get("retCode") != 0 or not isinstance(result, dict) or not isinstance(result.get("list"), list):
            log(f"[SYNC] {symbol} esecuzioni non disponibili: {data.get('retCode')} {data.get('retMsg')}")
            return None
        times = [
            int(item.get("execTime") or 0)
            for item in result["list"]
            if item.get("side") == side and item.get("execType") == "Trade"
            and str(item.get("orderLinkId") or "").startswith(prefix)
        ]
        return max(times) / 1000 if times and max(times) > 0 else None
    except Exception as exc:
        log(f"[SYNC] {symbol} errore lettura esecuzioni: {exc}")
        return None


def _read_order(symbol, link_id, get, log):
    params = {"category": "linear", "symbol": symbol, "orderLinkId": link_id}
    for path in ("/v5/order/realtime", "/v5/order/history"):
        try:
            data = get(path, params).json()
            result = data.get("result")
            if data.get("retCode") != 0 or not isinstance(result, dict):
                log(f"[ORDER] {symbol} lettura {path} fallita: {data.get('retCode')} {data.get('retMsg')}")
                continue
            orders = result.get("list")
            if not isinstance(orders, list):
                log(f"[ORDER] {symbol} risposta {path} non valida")
                continue
            if orders:
                order = orders[0]
                if order.get("orderLinkId", link_id) != link_id:
                    log(f"[ORDER] {symbol} identificativo ordine inatteso")
                    continue
                return order
        except Exception as exc:
            log(f"[ORDER] {symbol} errore lettura {path}: {exc}")
    return None


def _cancel(symbol, link_id, post, log):
    try:
        data = post("/v5/order/cancel", {
            "category": "linear", "symbol": symbol, "orderLinkId": link_id,
        }).json()
        if data.get("retCode") != 0:
            log(f"[ORDER] {symbol} richiesta cancel: {data.get('retCode')} {data.get('retMsg')}")
    except Exception as exc:
        log(f"[ORDER] {symbol} richiesta cancel incerta: {exc}")


def _wait_terminal(symbol, link_id, is_limit, get, post, sleep, log, notify,
                   *, cancel_after=6):
    attempts = 0
    alerted = False
    while True:
        order = _read_order(symbol, link_id, get, log)
        if order:
            status = order.get("orderStatus")
            try:
                filled = Decimal(str(order.get("cumExecQty", "")))
                if not filled.is_finite() or filled < 0:
                    raise InvalidOperation
            except (InvalidOperation, ValueError):
                log(f"[ORDER] {symbol} quantità eseguita non valida: {link_id}")
            else:
                if status in TERMINAL and (status != "Filled" or filled > 0):
                    return filled
                if status == "PartiallyFilled":
                    cancel_after = min(cancel_after, attempts)
        if is_limit and attempts >= cancel_after and (attempts - cancel_after) % 5 == 0:
            _cancel(symbol, link_id, post, log)
        attempts += 1
        if attempts >= 20 and not alerted:
            log(f"[ORDER] {symbol} stato non confermato per {link_id}; nuovi ordini sospesi")
            notify(f"🚨 {symbol}: ordine {link_id} non riconciliato; nuovi ordini sospesi.")
            alerted = True
        sleep(0.5)


def _wait_position(symbol, side, position_idx, get, sleep, log, notify):
    attempts = 0
    alerted = False
    while True:
        try:
            data = get("/v5/position/list", {"category": "linear", "symbol": symbol}).json()
            result = data.get("result")
            if data.get("retCode") != 0 or not isinstance(result, dict) or not isinstance(result.get("list"), list):
                log(f"[ORDER] {symbol} posizione non disponibile: {data.get('retCode')} {data.get('retMsg')}")
            else:
                for pos in result["list"]:
                    if pos.get("side") == side and int(pos.get("positionIdx", -1)) == position_idx:
                        qty = float(pos.get("size") or 0)
                        price = float(pos.get("avgPrice") or 0)
                        if qty > 0 and price > 0:
                            return qty, price
        except Exception as exc:
            log(f"[ORDER] {symbol} errore lettura posizione: {exc}")
        attempts += 1
        if attempts >= 20 and not alerted:
            log(f"[ORDER] {symbol} fill confermato ma posizione non verificabile; nuovi ordini sospesi")
            notify(f"🚨 {symbol}: fill confermato ma posizione non verificabile; verifica Bybit.")
            alerted = True
        sleep(0.5)


def _submit(symbol, body, get, post, sleep, log, notify):
    link_id = body["orderLinkId"]
    try:
        data = post("/v5/order/create", body).json()
        ret = data.get("retCode")
        if ret != 0:
            log(f"[ORDER] {symbol} create retCode={ret} {data.get('retMsg')}")
            if ret in DEFINITE_REJECTIONS:
                return None
    except Exception as exc:
        log(f"[ORDER] {symbol} invio incerto {link_id}: {exc}")
    return _wait_terminal(symbol, link_id, body["orderType"] == "Limit",
                          get, post, sleep, log, notify)


def execute_entry(*, symbol: str, side: str, position_idx: int, prefix: str,
                  qty: str, stop: str, limit_price: str,
                  get: Callable, post: Callable, sleep: Callable = time.sleep,
                  log: Callable, notify: Callable) -> Optional[tuple[float, float]]:
    common = {
        "category": "linear", "symbol": symbol, "side": side, "qty": qty,
        "positionIdx": position_idx, "stopLoss": stop, "slTriggerBy": "MarkPrice",
        "tpslMode": "Full",
    }
    if limit_price:
        body = {**common, "orderType": "Limit", "timeInForce": "PostOnly",
                "price": limit_price, "orderLinkId": prefix + uuid.uuid4().hex[:36 - len(prefix)]}
        filled = _submit(symbol, body, get, post, sleep, log, notify)
        if filled is None:
            return None
        if filled > 0:
            return _wait_position(symbol, side, position_idx, get, sleep, log, notify)
    body = {**common, "orderType": "Market",
            "orderLinkId": prefix + uuid.uuid4().hex[:36 - len(prefix)]}
    filled = _submit(symbol, body, get, post, sleep, log, notify)
    if filled is None or filled == 0:
        return None
    return _wait_position(symbol, side, position_idx, get, sleep, log, notify)


def recover_open_entries(*, side: str, position_idx: int, prefix: str,
                         get: Callable, post: Callable, sleep: Callable = time.sleep,
                         log: Callable, notify: Callable) -> bool:
    orders = []
    cursor = ""
    seen = set()
    try:
        while True:
            params = {"category": "linear", "settleCoin": "USDT", "limit": 50}
            if cursor:
                params["cursor"] = cursor
            data = get("/v5/order/realtime", params).json()
            result = data.get("result")
            if data.get("retCode") != 0 or not isinstance(result, dict) or not isinstance(result.get("list"), list):
                log(f"[ORDER] recupero ordini fallito: {data.get('retCode')} {data.get('retMsg')}")
                return False
            orders.extend(result["list"])
            cursor = result.get("nextPageCursor") or ""
            if not cursor:
                break
            if cursor in seen:
                log("[ORDER] cursore ordini ripetuto")
                return False
            seen.add(cursor)
        for order in orders:
            link_id = str(order.get("orderLinkId") or "")
            if not link_id.startswith(prefix):
                continue
            if (order.get("side") != side or int(order.get("positionIdx", -1)) != position_idx
                    or order.get("reduceOnly")):
                log(f"[ORDER] ordine {link_id} non coerente con il bot")
                return False
            symbol = order.get("symbol")
            if not symbol:
                log(f"[ORDER] ordine {link_id} senza simbolo")
                return False
            log(f"[ORDER] recupero e annullamento {symbol} {link_id}")
            _cancel(symbol, link_id, post, log)
            filled = _wait_terminal(symbol, link_id, True, get, post, sleep, log, notify, cancel_after=5)
            if filled > 0:
                _wait_position(symbol, side, position_idx, get, sleep, log, notify)
        return True
    except Exception as exc:
        log(f"[ORDER] errore recupero ordini: {exc}")
        return False
