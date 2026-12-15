# ─────────────────────────────────────────────────────────────────────────────
# STRATEGIA: Trend Following — 4h EMA20 Pullback
#
# Logica:
#   - Ogni 30 min scansiona i top 100 futures Bybit per volume
#   - Filtro trend: coin deve essere sopra EMA50 sul DAILY (uptrend strutturale)
#   - Segnale su ultima candela 4h CHIUSA:
#     • Il minimo ha toccato EMA20(4h) o è passato sotto (pullback al supporto)
#     • La candela è chiusa VERDE sopra EMA20 (rimbalzo confermato)
#     • RSI(14) tra 38 e 62 (pullback sano, non crash né overbought)
#     • Close non più del 3% sopra EMA20 (non già esteso)
#   - SL: sotto lo swing low del pullback (min 3 barre) − 0.3×ATR
#   - Trail: 2.0×ATR(4h) dal massimo, attivo da 1.5R
#   - MAX 5 posizioni | RISK 1% | Leva 5× (più conservativo su 4h)
#   - BTC filter: BTC deve essere sopra EMA50 daily
#
# Razionale:
#   Compriamo SUL SUPPORTO (EMA20 in uptrend), non DOPO uno spike.
#   Il trend giornaliero è già confermato. Il pullback ci dà un entry
#   con SL stretto sotto il minimo recente e obiettivo verso il massimo
#   precedente (almeno 2R). Win rate atteso: 50-60% in mercati bull.
# ─────────────────────────────────────────────────────────────────────────────

import os
import time
import hmac
import hashlib
import json
import re
import threading
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from typing import Optional

import requests
import pandas as pd
from ta.volatility import AverageTrueRange
from ta.momentum import RSIIndicator
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from strategy_gate import order_notional_for_risk, should_allow_live_trading
from live_mean_reversion import get_mean_reversion_signal, load_live_config
from entry_execution import execute_entry, last_entry_execution_time, recover_open_entries
from live_long_breakout import (
    BREAKOUT_PREFIX, MAX_HOLD_BARS as BREAKOUT_MAX_HOLD_BARS,
    breakout_prefix, evaluate_breakout_exit, get_breakout_signal,
    initial_stop_from_link, last_long_bot_execution, signal_already_executed, signal_is_current,
)

# ── ENV VARS ──────────────────────────────────────────────────────────────────
TELEGRAM_TOKEN     = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID   = os.getenv("TELEGRAM_CHAT_ID")
KEY                = os.getenv("BYBIT_API_KEY", "")
SECRET             = os.getenv("BYBIT_API_SECRET", "")
BYBIT_TESTNET      = os.getenv("BYBIT_TESTNET", "false").lower() == "true"
BYBIT_BASE_URL     = "https://api-testnet.bybit.com" if BYBIT_TESTNET else "https://api.bybit.com"
BYBIT_ACCOUNT_TYPE = os.getenv("BYBIT_ACCOUNT_TYPE", "UNIFIED").upper()

# ── PARAMETRI STRATEGIA ───────────────────────────────────────────────────────
RISK_PCT           = float(os.getenv("RISK_PCT", "0.02"))  # 2%: su conto test serve a superare il min notional
DEFAULT_LEVERAGE   = 5        # leva ridotta: 4h = posizioni più lunghe
MAX_OPEN_POSITIONS = 3
MARGIN_USE_PCT     = 0.30
ORDER_USDT_MAX     = float(os.getenv("ORDER_USDT_MAX", "1000"))
MAX_TOTAL_OPEN_RISK_PCT = float(os.getenv("MAX_TOTAL_OPEN_RISK_PCT", "0.06"))
LIVE_STRATEGY_MODE = os.getenv("LIVE_STRATEGY_MODE", "breakout").lower()
MEAN_REV_MODE      = LIVE_STRATEGY_MODE == "mean_reversion"
BREAKOUT_MODE      = LIVE_STRATEGY_MODE == "breakout"
FOUR_HOUR_MODE     = MEAN_REV_MODE or BREAKOUT_MODE
LONG_ENTRIES_ENABLED = os.getenv("LONG_ENTRIES_ENABLED", "false").lower() == "true"

# Esecuzione mean-reversion allineata al backtest (entry ~ open della candela 4h successiva)
BAR_SEC                   = 4 * 3600
SCAN_AFTER_CLOSE_SEC      = 60
MAX_ENTRY_DELAY_SEC       = 900
MAX_ENTRY_DRIFT_R         = 0.25
MAX_NEW_ENTRIES_PER_SCAN  = 2
ENABLE_LONG_SHADOW_MONITOR = os.getenv("ENABLE_LONG_SHADOW_MONITOR", "true").lower() == "true"
LONG_SHADOW_SCAN_INTERVAL_SEC = int(os.getenv("LONG_SHADOW_SCAN_INTERVAL_SEC", "1800"))

SL_ATR_BUFFER    = 0.1   # buffer aggiuntivo sotto swing low (× ATR)
TRAIL_ATR_MULT   = 2.0   # moltiplicatore ATR per il trailing stop dal massimo
PARTIAL_TP_R     = 2.0  # partial TP più tardi: lascia correre i vincenti
PARTIAL_TP_PCT   = 0.20 # quota ridotta al partial TP

# Ratchet floor fissi: (roi_lev_trigger%, floor_lev_garantito%)
# Quando il P&L leveraged supera il trigger, SL si sposta al floor garantito
RATCHET_TABLE = [
    ( 10,   7),
    ( 25,  15),
    ( 40,  25),
    ( 60,  40),
    ( 80,  60),
    (100,  80),
    (125, 100),
    (150, 120),
    (175, 148),
    (200, 173),
    (250, 223),
    (300, 273),
    (400, 370),
    (500, 465),
]
ATR_WINDOW       = 14

# Universo
MIN_VOL_24H_USDT = 10_000_000  # solo coin liquide: >10M USDT/giorno
COINS_TOP_N      = 100         # top N per volume da scansionare
TRADE_TOP_N      = 12          # apre trade solo entro i primi N del ranking 24h

# Filtri segnale — RILASSATI per trend following sui top mover
RSI_MIN_4H     = 30.0   # range più selettivo: evita estremi rumorosi
RSI_MAX_4H     = 70.0
EMA_TOUCH_TOL  = 0.012  # tocco più preciso alla EMA20
MAX_DIST_EMA   = 3.0    # % massima close sopra EMA20 all'entry
CLOSE_BELOW_EMA_TOL = 0.003  # tolleranza 0.3%: accetta close lievemente sotto EMA20
MAX_SL_PCT     = 5.0    # SL massimo accettabile: 5% sotto entry
MIN_BODY_PCT   = 25.0   # evita doji e rimbalzi deboli
MIN_VOL_RATIO  = 0.8    # richiede almeno volume vicino alla media
MAX_DIST_EMA50_D = 20.0 # daily close max 20% sopra EMA50: evita trend overestesi
REQUIRE_SLOPE_CONFIRMATION = True
MIN_CHG_1H_PCT = 0.4
MIN_CHG_4H_PCT = 1.0
BASE_LOOKBACK_BARS = 6
SL_BASE_ATR_BUFFER = 0.1

# Adaptive engine (percentili + ATR-normalized momentum)
ADAPTIVE_LOOKBACK_BARS = 48
ADAPTIVE_BASE_WIDTH_PCTL = 0.97
ADAPTIVE_RVOL_PCTL = 0.45
ADAPTIVE_MOM_PCTL_LONG = 0.60
ADAPTIVE_MIN_NORM_Z_LONG = -0.20
ADAPTIVE_BASE_MIN_PCT = 0.8
ADAPTIVE_BASE_MAX_PCT = 16.0
ADAPTIVE_RVOL_MIN = 0.70
ADAPTIVE_RVOL_MAX = 1.25
MIN_CHG_1H_PCT_FLOOR = 0.15
MIN_CHG_4H_PCT_FLOOR = 0.45
BREAK_CONFIRM_ATR_TOL = 0.35
BREAK_CONFIRM_PCT_TOL = 0.22
TOP_MOVER_RSI_MAX_LONG = 76.0
TOP_MOVER_MAX_DIST_EMA_PCT = 12.0
TOP_MOVER_MAX_CHG1H_PCT = 10.0
TOP_MOVER_MAX_CHG4H_PCT = 18.0
TOP_MOVER_SL_ATR_MULT = 1.2
RR_SWING_LOOKBACK = 24
FALLBACK_TP_ATR_MULT = 2.5
MIN_RR_EST = 1.8

# BTC filter — disabilitato: qualsiasi EMA a lungo periodo su BTC è sopra 65k
# per mesi dopo il picco a 100k. Il filtro individuale daily EMA50 per ogni coin
# è già sufficiente come protezione.
BTC_BULL_CHECK          = False  # disabilitato
BTC_WEEKLY_EMA200_CHECK = False  # disabilitato

# Timing
SCAN_INTERVAL_SEC  = 1800   # 30 min tra scan
TRAIL_SLEEP_SEC    = 60
SL_WATCH_SLEEP_SEC = 600    # 10 min
LONG_IDX           = 1

# Time stop: chiude i trade "coricati" che non vanno da nessuna parte
TIME_STOP_DAYS    = 2 if LIVE_STRATEGY_MODE == "mean_reversion" else 10
TIME_STOP_MIN_LEV = 10.0  # soglia: se P&L lev < 10% dopo N giorni → esci a breakeven

# Circuit breaker: daily loss limit
CIRCUIT_BREAKER_PCT       = 8.0   # coerente con rischio 2%/trade e 3 posizioni
CIRCUIT_BREAKER_COOLDOWN_H = 24   # ore di blocco dopo attivazione
LIVE_TRADING_MIN_TRADES = 30

EXCLUDE_SUBSTRINGS = ["USDC", "BUSD", "DAI", "TUSD", "FRAX",
                      "3LUSDT", "3SUSDT", "BULLUSDT", "BEARUSDT"]
EXCLUDE_SYMBOLS = {
    s.strip().upper() for s in os.getenv("EXCLUDE_SYMBOLS", "").split(",") if s.strip()
}
MIN_ABS_24H_CHANGE = float(os.getenv("MIN_ABS_24H_CHANGE", "3.5"))

# ── STATO GLOBALE ─────────────────────────────────────────────────────────────
open_positions:   set  = set()
blocked_symbols:  set  = set()
position_data:    dict = {}
_state_lock             = threading.RLock()
_instr_lock             = threading.RLock()
_instrument_cache: dict = {}
_price_cache:     dict  = {}
_price_lock             = threading.RLock()
_last_log_times:  dict  = {}
_btc_ok:          bool  = True
_btc_ts:          float = 0.0
_bybit_ts_offset_ms: int = 0

# Circuit breaker state
_cb_equity_day_start: float = 0.0
_cb_last_day:         str   = ""
_cb_triggered:        bool  = False
_cb_triggered_at:     float = 0.0

# Entry cooldown dopo una sequenza negativa
LOSS_STREAK_LIMIT = 2
LOSS_STREAK_COOLDOWN_H = 6
_loss_streak: int = 0
_entry_cooldown_until_ts: float = 0.0

_used_signal_keys: set = set()

# ── HTTP SESSION ──────────────────────────────────────────────────────────────
SESSION = requests.Session()
_retry  = Retry(total=3, backoff_factor=0.5,
                status_forcelist=[429, 500, 502, 503, 504],
                allowed_methods=["GET"])
SESSION.mount("https://", HTTPAdapter(max_retries=_retry, pool_maxsize=30))


# ── LOG ───────────────────────────────────────────────────────────────────────
def log(msg: str) -> None:
    print(time.strftime("[%Y-%m-%d %H:%M:%S]"), msg, flush=True)


def tlog(key: str, msg: str, interval_sec: int = 60) -> None:
    now = time.time()
    if now - _last_log_times.get(key, 0) >= interval_sec:
        _last_log_times[key] = now
        log(msg)


def notify_telegram(msg: str) -> None:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            data={"chat_id": TELEGRAM_CHAT_ID, "text": f"[PULLBACK] {msg}"},
            timeout=10,
        )
    except Exception as e:
        log(f"[TELEGRAM] err: {e}")


def startup_status_message(equity: float) -> str:
    if BREAKOUT_MODE:
        return (
            "BREAKOUT LONG 4H BOT AVVIATO\n"
            "Segnale: breakout massimo 20 barre, RSI 55-78 e regime daily della coin\n"
            "Exit: SL iniziale 20 barre - 1 ATR; trailing 2 ATR dopo 1R; time-stop 24 barre\n"
            f"Nuovi ingressi: {'ATTIVI' if LONG_ENTRIES_ENABLED else 'IN PAUSA'}\n"
            f"Scan ogni 4h | Leva {DEFAULT_LEVERAGE}x | Risk {RISK_PCT*100:.1f}%\n"
            f"Equity: {equity:.2f} USDT"
        )
    if MEAN_REV_MODE:
        config = load_live_config()
        return (
            "MEAN-REVERSION LONG BOT AVVIATO\n"
            "Segnale: washout e recupero 4h + regime daily della coin\n"
            "Regime BTC globale: disattivato\n"
            f"Exit: SL su Bybit + TP limit reduce-only a {config['target_r_multiple']:.1f}R "
            f"+ time-stop {config['max_hold_bars']} barre (48h); no ratchet/partial TP\n"
            f"Nuovi ingressi: {'ATTIVI' if LONG_ENTRIES_ENABLED else 'IN PAUSA'}\n"
            f"Scan ogni 4h | Leva {DEFAULT_LEVERAGE}x | Risk {RISK_PCT*100:.1f}%\n"
            f"Equity: {equity:.2f} USDT"
        )

    first_trigger, first_floor = RATCHET_TABLE[0]
    return (
        "ANTICIPATION LONG BOT AVVIATO\n"
        "Segnale: breakout 1h + trend daily\n"
        f"Exit: ratchet da {first_trigger}% a +{first_floor}% leva + partial "
        f"{PARTIAL_TP_PCT*100:.0f}% a {PARTIAL_TP_R:.1f}R\n"
        f"Nuovi ingressi: {'ATTIVI' if LONG_ENTRIES_ENABLED else 'IN PAUSA'}\n"
        f"Scan ogni {SCAN_INTERVAL_SEC//60}min | Leva {DEFAULT_LEVERAGE}x | Risk {RISK_PCT*100:.1f}%\n"
        f"Equity: {equity:.2f} USDT"
    )


def run_startup_self_checks() -> None:
    errs = []
    if not (0 < RISK_PCT <= 0.05):
        errs.append(f"RISK_PCT fuori range: {RISK_PCT}")
    if not (1 <= DEFAULT_LEVERAGE <= 25):
        errs.append(f"DEFAULT_LEVERAGE fuori range: {DEFAULT_LEVERAGE}")
    if not (0 < PARTIAL_TP_PCT <= 1.0):
        errs.append(f"PARTIAL_TP_PCT fuori range: {PARTIAL_TP_PCT}")
    if not (0 <= RSI_MIN_4H < RSI_MAX_4H <= 100):
        errs.append(f"RSI range invalido: {RSI_MIN_4H}-{RSI_MAX_4H}")
    if not (1 <= TRADE_TOP_N <= COINS_TOP_N):
        errs.append("TRADE_TOP_N invalido")
    if BASE_LOOKBACK_BARS < 4:
        errs.append("BASE_LOOKBACK_BARS troppo basso")
    if MIN_CHG_4H_PCT < MIN_CHG_1H_PCT:
        errs.append("MIN_CHG_4H_PCT deve essere >= MIN_CHG_1H_PCT")
    if ADAPTIVE_LOOKBACK_BARS < 24:
        errs.append("ADAPTIVE_LOOKBACK_BARS troppo basso")
    if not (0.0 < ADAPTIVE_BASE_WIDTH_PCTL < 1.0):
        errs.append("ADAPTIVE_BASE_WIDTH_PCTL fuori range")
    if not (0.0 < ADAPTIVE_RVOL_PCTL < 1.0):
        errs.append("ADAPTIVE_RVOL_PCTL fuori range")
    if not (0.0 < ADAPTIVE_MOM_PCTL_LONG < 1.0):
        errs.append("ADAPTIVE_MOM_PCTL_LONG fuori range")
    if TOP_MOVER_RSI_MAX_LONG <= RSI_MIN_4H:
        errs.append("TOP_MOVER_RSI_MAX_LONG incoerente")
    if TOP_MOVER_MAX_DIST_EMA_PCT <= 0:
        errs.append("TOP_MOVER_MAX_DIST_EMA_PCT fuori range")
    for i in range(1, len(RATCHET_TABLE)):
        prev_t, prev_f = RATCHET_TABLE[i - 1]
        cur_t, cur_f = RATCHET_TABLE[i]
        if cur_t <= prev_t or cur_f <= prev_f:
            errs.append(f"RATCHET_TABLE non crescente in posizione {i}")
            break
    if errs:
        for e in errs:
            log(f"[SELF-CHECK] ❌ {e}")
        raise RuntimeError("Self-check startup fallito")
    log("[SELF-CHECK] ✅ configurazione valida")


# ── FIRMA BYBIT ───────────────────────────────────────────────────────────────
def _signed_ts_ms() -> int:
    return int(time.time() * 1000) + _bybit_ts_offset_ms


def _maybe_adjust_ts_offset(ret_msg: str) -> None:
    global _bybit_ts_offset_ms
    m = re.search(r"req_timestamp\[(\d+)\],server_timestamp\[(\d+)\]", ret_msg)
    if not m:
        return
    req_ts = int(m.group(1))
    srv_ts = int(m.group(2))
    delta = srv_ts - req_ts
    if abs(delta) >= 50:
        _bybit_ts_offset_ms += delta
        tlog("ts_offset",
             f"[TIME] offset aggiustato di {delta}ms (tot={_bybit_ts_offset_ms}ms)",
             120)


def _bybit_signed_get(path: str, params: dict):
    from urllib.parse import urlencode
    last_resp = None
    for _ in range(3):
        qs   = urlencode(sorted(params.items()))
        ts   = str(_signed_ts_ms())
        rw   = "30000"
        sign = hmac.new(SECRET.encode(), f"{ts}{KEY}{rw}{qs}".encode(),
                        hashlib.sha256).hexdigest()
        headers = {"X-BAPI-API-KEY": KEY, "X-BAPI-SIGN": sign,
                   "X-BAPI-TIMESTAMP": ts, "X-BAPI-RECV-WINDOW": rw}
        last_resp = SESSION.get(f"{BYBIT_BASE_URL}{path}?{qs}",
                                headers=headers, timeout=10)
        try:
            data = last_resp.json()
            if data.get("retCode") == 0:
                return last_resp
            msg = str(data.get("retMsg") or "")
            if "server timestamp" in msg or "recv_window" in msg:
                _maybe_adjust_ts_offset(msg)
                continue
        except Exception:
            return last_resp
        return last_resp
    return last_resp


def _bybit_signed_post(path: str, body: dict):
    body_json = json.dumps(body, separators=(",", ":"))
    last_resp = None
    for _ in range(3):
        ts        = str(_signed_ts_ms())
        rw        = "30000"
        sign      = hmac.new(SECRET.encode(), f"{ts}{KEY}{rw}{body_json}".encode(),
                             hashlib.sha256).hexdigest()
        headers   = {"X-BAPI-API-KEY": KEY, "X-BAPI-SIGN": sign,
                     "X-BAPI-TIMESTAMP": ts, "X-BAPI-RECV-WINDOW": rw,
                     "X-BAPI-SIGN-TYPE": "2", "Content-Type": "application/json"}
        last_resp = SESSION.post(f"{BYBIT_BASE_URL}{path}",
                                 headers=headers, data=body_json, timeout=10)
        try:
            data = last_resp.json()
            if data.get("retCode") == 0:
                return last_resp
            msg = str(data.get("retMsg") or "")
            if "server timestamp" in msg or "recv_window" in msg:
                _maybe_adjust_ts_offset(msg)
                continue
        except Exception:
            return last_resp
        return last_resp
    return last_resp


# ── HELPERS STATO ─────────────────────────────────────────────────────────────
def get_position(symbol: str) -> Optional[dict]:
    with _state_lock:
        return position_data.get(symbol)


def set_position(symbol: str, entry: dict) -> None:
    with _state_lock:
        position_data[symbol] = entry


def add_open(symbol: str) -> None:
    with _state_lock:
        open_positions.add(symbol)


def discard_open(symbol: str) -> None:
    with _state_lock:
        open_positions.discard(symbol)


# ── INSTRUMENT INFO ───────────────────────────────────────────────────────────
def get_instrument_info(symbol: str) -> dict:
    now = time.time()
    with _instr_lock:
        cached = _instrument_cache.get(symbol)
        if cached and now - cached["ts"] < 300:
            return cached["data"]
    fallback = {"min_qty": 0.01, "qty_step": 0.01, "precision": 4,
                "price_step": 0.01, "min_order_amt": 5.0}
    try:
        resp = SESSION.get(f"{BYBIT_BASE_URL}/v5/market/instruments-info",
                           params={"category": "linear", "symbol": symbol},
                           timeout=10)
        data = resp.json()
        if data.get("retCode") != 0 or not data.get("result", {}).get("list"):
            return fallback
        info = data["result"]["list"][0]
        lot  = info.get("lotSizeFilter", {})
        pf   = info.get("priceFilter", {})
        parsed = {
            "min_qty":       float(lot.get("minOrderQty",      0.01) or 0.01),
            "qty_step":      float(lot.get("qtyStep",         "0.01") or "0.01"),
            "precision":     int(info.get("priceScale",           4)  or 4),
            "price_step":    float(pf.get("tickSize",         "0.01") or "0.01"),
            "min_order_amt": float(lot.get("minNotionalValue",   "5") or "5"),
        }
        with _instr_lock:
            _instrument_cache[symbol] = {"data": parsed, "ts": now}
        return parsed
    except Exception:
        return fallback


def format_price_bybit(price: float, tick_size: float) -> str:
    step    = Decimal(str(tick_size))
    p       = Decimal(str(price))
    floored = (p // step) * step
    dec     = -step.as_tuple().exponent if step.as_tuple().exponent < 0 else 0
    return f"{floored:.{dec}f}"


def _format_qty_with_step(qty: float, step: float) -> str:
    step_dec = Decimal(str(step))
    q        = Decimal(str(qty))
    floored  = (q // step_dec) * step_dec
    sd = -step_dec.as_tuple().exponent if step_dec.as_tuple().exponent < 0 else 0
    pattern  = Decimal("1." + "0" * sd) if sd > 0 else Decimal("1")
    floored  = floored.quantize(pattern, rounding=ROUND_DOWN)
    return f"{floored:.{sd}f}" if sd > 0 else str(int(floored))


# ── PREZZO ────────────────────────────────────────────────────────────────────
def get_last_price(symbol: str) -> Optional[float]:
    now = time.time()
    with _price_lock:
        c = _price_cache.get(symbol)
        if c and now - c["ts"] <= 2:
            return c["price"]
    try:
        resp = SESSION.get(f"{BYBIT_BASE_URL}/v5/market/tickers",
                           params={"category": "linear", "symbol": symbol},
                           timeout=10)
        data = resp.json()
        if data.get("retCode") == 0:
            item  = data["result"]["list"][0]
            price = float(item["lastPrice"])
            bid1  = float(item.get("bid1Price") or price)
            ask1  = float(item.get("ask1Price") or price)
            with _price_lock:
                _price_cache[symbol] = {"price": price, "bid1": bid1,
                                        "ask1": ask1, "ts": now}
            return price
    except Exception:
        pass
    return None


def get_bid_price(symbol: str) -> Optional[float]:
    get_last_price(symbol)
    with _price_lock:
        c = _price_cache.get(symbol, {})
        return c.get("bid1") or c.get("price")


# ── BILANCIO ──────────────────────────────────────────────────────────────────
def get_usdt_balance() -> float:
    try:
        resp = _bybit_signed_get("/v5/account/wallet-balance",
                                 {"accountType": BYBIT_ACCOUNT_TYPE})
        data = resp.json()
        if data.get("retCode") != 0:
            log(f"[BALANCE] wallet-balance API error retCode={data.get('retCode')} retMsg={data.get('retMsg')}")
            return 0.0
        accounts = data.get("result", {}).get("list", [])
        if not accounts:
            log("[BALANCE] wallet-balance response has no account rows")
            return 0.0
        acct = accounts[0]
        available = acct.get("totalAvailableBalance")
        if available not in (None, ""):
            return max(float(available), 0.0)
        for c in acct.get("coin", []):
            if c.get("coin") == "USDT":
                available = c.get("availableBalance")
                return max(float(available), 0.0) if available not in (None, "") else 0.0
        log(f"[BALANCE] trading balance fields missing accountType={BYBIT_ACCOUNT_TYPE}")
        return 0.0
    except Exception as exc:
        log(f"[BALANCE] wallet-balance exception: {type(exc).__name__}")
        return 0.0


def get_total_equity() -> float:
    try:
        resp = _bybit_signed_get("/v5/account/wallet-balance",
                                 {"accountType": BYBIT_ACCOUNT_TYPE})
        data = resp.json()
        if data.get("retCode") != 0:
            log(f"[BALANCE] wallet-balance API error retCode={data.get('retCode')} retMsg={data.get('retMsg')}")
            return 0.0
        accounts = data.get("result", {}).get("list", [])
        if not accounts:
            log("[BALANCE] wallet-balance response has no account rows")
            return 0.0
        acct = accounts[0]
        total_equity = float(acct.get("totalEquity") or 0.0)
        if total_equity > 0:
            return total_equity
        for coin in acct.get("coin", []):
            if coin.get("coin") == "USDT":
                coin_equity = float(coin.get("equity") or 0.0)
                if coin_equity > 0:
                    return coin_equity
        total_available = max(float(acct.get("totalAvailableBalance") or 0.0), 0.0)
        log(
            f"[BALANCE] equity unavailable accountType={BYBIT_ACCOUNT_TYPE} "
            f"totalEquity={acct.get('totalEquity')} totalAvailableBalance={acct.get('totalAvailableBalance')}"
        )
        return total_available
    except Exception as exc:
        log(f"[BALANCE] wallet-balance exception: {type(exc).__name__}")
        return get_usdt_balance()


def evaluate_live_strategy_gate() -> tuple[bool, dict]:
    """Controlla che la strategia attuale abbia davvero edge prima di aprire nuovi trade."""
    if BREAKOUT_MODE:
        tlog("breakout_gate", "[GATE] breakout selezionato: risultati storici esplorativi, profitto non garantito", 3600)
        return True, {"source": "breakout_selected"}
    if LIVE_STRATEGY_MODE == "mean_reversion":
        try:
            payload = json.loads(Path(__file__).with_name("best_strategy_v2.json").read_text(encoding="utf-8"))
            config = payload.get("config", {})
            metrics = dict(payload.get("test_metrics", {}))
            # Conto di test: il gate blocca solo config assenti/errate, le metriche sono informative.
            if config.get("strategy_family") == "mean_reversion":
                metrics["source"] = "walk_forward_oos"
                tlog("gate_info",
                     f"[GATE] MEAN-REV GO — OOS trade={metrics.get('total_trades', 0)} "
                     f"expectancy={metrics.get('expectancy', 0):.4f} PF={metrics.get('profit_factor', 0):.2f} "
                     f"(train_gate={payload.get('train_gate')} test_gate={payload.get('test_gate')})", 3600)
                return True, metrics
            log("[GATE] MEAN-REV NO-GO — best_strategy_v2.json senza config mean_reversion")
            return False, {"total_trades": 0, "reason": "invalid_config"}
        except Exception as exc:
            log(f"[GATE] MEAN-REV config error: {exc}")
            return False, {"total_trades": 0, "reason": "config_error"}
    try:
        resp = _bybit_signed_get("/v5/position/closed-pnl",
                                 {"category": "linear", "limit": "100"})
        data = resp.json()
        if data.get("retCode") != 0:
            log(f"[GATE] Errore closed-pnl: {data.get('retMsg')}")
            return False, {"total_trades": 0, "reason": "api_error"}
        values = []
        for trade in data.get("result", {}).get("list", []):
            pnl = float(trade.get("closedPnl") or 0.0)
            if pnl != 0:
                values.append(pnl)
        gate_ok, metrics = should_allow_live_trading(values, min_trades=LIVE_TRADING_MIN_TRADES)
        if gate_ok:
            log(f"[GATE] GO — {metrics['total_trades']} trade, expectancy={metrics['expectancy']:.4f}, PF={metrics['profit_factor']:.2f}")
        else:
            log(f"[GATE] NO-GO — {metrics['total_trades']} trade, expectancy={metrics['expectancy']:.4f}, PF={metrics['profit_factor']:.2f}")
        return gate_ok, metrics
    except Exception as exc:
        log(f"[GATE] Eccezione durante valutazione: {exc}")
        return False, {"total_trades": 0, "reason": "exception"}


def estimate_open_risk_usdt() -> float:
    """Somma la perdita teorica fino allo SL di tutte le posizioni LONG aperte."""
    total = 0.0
    for sym in list(open_positions):
        entry = get_position(sym)
        if not entry:
            continue
        qty = float(entry.get("qty", 0) or 0)
        ep = float(entry.get("entry_price", 0) or 0)
        sl = float(entry.get("sl_price", 0) or 0)
        if qty <= 0 or ep <= 0 or sl <= 0:
            continue
        per_unit_risk = ep - sl
        if per_unit_risk <= 0:
            continue
        total += per_unit_risk * qty
    return total


# ── KLINES ────────────────────────────────────────────────────────────────────
def fetch_klines(symbol: str, interval, limit: int = 60) -> Optional[pd.DataFrame]:
    try:
        resp = SESSION.get(
            f"{BYBIT_BASE_URL}/v5/market/kline",
            params={"category": "linear", "symbol": symbol,
                    "interval": str(interval), "limit": limit},
            timeout=10,
        )
        data = resp.json()
        if data.get("retCode") != 0 or not data.get("result", {}).get("list"):
            return None
        klines = list(reversed(data["result"]["list"]))
        df = pd.DataFrame(klines,
                          columns=["timestamp", "Open", "High", "Low",
                                   "Close", "Volume", "Turnover"])
        for col in ["Open", "High", "Low", "Close", "Volume", "Turnover"]:
            df[col] = df[col].astype(float)
        return df
    except Exception:
        return None


# ── POSIZIONI BYBIT ───────────────────────────────────────────────────────────
def get_open_long_qty(symbol: str) -> float:
    try:
        resp = _bybit_signed_get("/v5/position/list",
                                 {"category": "linear", "symbol": symbol})
        data = resp.json()
        if data.get("retCode") != 0:
            return 0.0
        for pos in data.get("result", {}).get("list", []):
            if pos.get("side") == "Buy":
                return float(pos.get("size", 0) or 0)
    except Exception:
        pass
    return 0.0


def get_open_long_fill(symbol: str) -> tuple[float, float]:
    try:
        resp = _bybit_signed_get("/v5/position/list",
                                 {"category": "linear", "symbol": symbol})
        data = resp.json()
        if data.get("retCode") != 0:
            return 0.0, 0.0
        for pos in data.get("result", {}).get("list", []):
            if pos.get("side") == "Buy":
                qty = float(pos.get("size", 0) or 0)
                entry_price = float(pos.get("avgPrice", 0) or 0)
                return qty, entry_price
    except Exception:
        pass
    return 0.0, 0.0


# ── BTC FILTER ────────────────────────────────────────────────────────────────
def _update_btc_filter() -> None:
    """
    Filtro regime semplificato:
      BTC daily close (ultima candela chiusa) > EMA200 daily.
      EMA200 rappresenta il trend strutturale di lungo periodo.
      Nessun check di slope: la slope EMA200 è quasi sempre positiva in bull,
      negativa in bear — non serve calcolarla esplicitamente.
    """
    global _btc_ok, _btc_ts
    if time.time() - _btc_ts < 3600:
        return
    if not BTC_BULL_CHECK:
        _btc_ok = True
        _btc_ts = time.time()
        return
    try:
        df_d = fetch_klines("BTCUSDT", interval="D", limit=210)
        if df_d is not None and len(df_d) >= 201:
            close_d    = df_d["Close"]
            ema200_d   = close_d.ewm(span=200, adjust=False).mean()
            btc_d      = float(close_d.iloc[-2])   # ultima candela CHIUSA
            ema200_now = float(ema200_d.iloc[-2])
            _btc_ok    = btc_d >= ema200_now
            gap_pct    = (btc_d - ema200_now) / ema200_now * 100
            tlog("btc_filter",
                 f"[BTC] EMA200d={ema200_now:,.0f} | BTC={btc_d:,.0f} "
                 f"({gap_pct:+.1f}%) | "
                 f"gate={'OK ✅' if _btc_ok else 'CHIUSO 🚫 (sotto EMA200d)'}", 3600)
        else:
            _btc_ok = True  # dati insufficienti: non bloccare
    except Exception:
        pass
    _btc_ts = time.time()


# ── FILTRO STRUMENTI NON-CRYPTO ───────────────────────────────────────────────
_non_crypto_symbols: set = set()
_non_crypto_ts: float = 0.0


def get_non_crypto_symbols() -> set:
    """Simboli con symbolType valorizzato (stock/ETF/commodity): non sono crypto
    e richiedono termini di trading separati su Bybit. Cache oraria."""
    global _non_crypto_symbols, _non_crypto_ts
    if time.time() - _non_crypto_ts < 3600 and _non_crypto_symbols:
        return _non_crypto_symbols
    try:
        resp = SESSION.get(f"{BYBIT_BASE_URL}/v5/market/instruments-info",
                           params={"category": "linear", "limit": 1000}, timeout=15)
        data = resp.json()
        if data.get("retCode") == 0:
            _non_crypto_symbols = {
                item["symbol"] for item in data["result"]["list"]
                if item.get("symbolType")
            }
            _non_crypto_ts = time.time()
    except Exception as e:
        log(f"[SCAN] Errore fetch non-crypto symbols: {e}")
    return _non_crypto_symbols


# ── SCANSIONE UNIVERSO ────────────────────────────────────────────────────────
def scan_universe(*, include_open_positions: bool = False, include_blocked: bool = False) -> list:
    """
    Ritorna le top COINS_TOP_N coin per momentum rialzista 24h,
    mantenendo il filtro di liquidità (>10M USDT).
    Nessuna soglia hard su momentum: ordina per variazione 24h e prende i migliori.
    Una sola chiamata API.
    """
    try:
        resp = SESSION.get(f"{BYBIT_BASE_URL}/v5/market/tickers",
                           params={"category": "linear"}, timeout=15)
        data = resp.json()
        if data.get("retCode") != 0:
            return []
        tickers = data["result"]["list"]
    except Exception as e:
        log(f"[SCAN] Errore fetch tickers: {e}")
        return []

    non_crypto = get_non_crypto_symbols()
    candidates = []
    for t in tickers:
        sym = t.get("symbol", "")
        if not sym.endswith("USDT"):
            continue
        if any(ex in sym for ex in EXCLUDE_SUBSTRINGS):
            continue
        if sym in EXCLUDE_SYMBOLS:
            continue
        if sym in non_crypto:
            continue
        if sym in blocked_symbols and not include_blocked:
            continue
        if sym in open_positions and not include_open_positions:
            continue
        try:
            vol24h = float(t.get("turnover24h", 0) or 0)
            price  = float(t.get("lastPrice", 0) or 0)
            chg24h = float(t.get("price24hPcnt", 0) or 0) * 100.0
        except Exception:
            continue
        if vol24h < MIN_VOL_24H_USDT or price <= 0:
            continue
        candidates.append({"symbol": sym, "vol24h": vol24h, "chg24h": chg24h})

    if FOUR_HOUR_MODE:
        candidates.sort(key=lambda x: x["vol24h"], reverse=True)
    else:
        # Top gainers prima, poi volume per spezzare i pari-merito.
        candidates.sort(key=lambda x: (x["chg24h"], x["vol24h"]), reverse=True)
    return candidates[:COINS_TOP_N]


# ── FILTRO TREND DAILY ────────────────────────────────────────────────────────
def is_daily_uptrend(symbol: str) -> bool:
    """
    True se la coin è in uptrend strutturale:
    - Last daily close > EMA50 daily
    - EMA50 daily con slope positiva (oggi > 5 barre fa)
    - Trend non overesteso: close <= EMA50 * (1 + MAX_DIST_EMA50_D/100)
    """
    df = fetch_klines(symbol, interval="D", limit=60)
    if df is None or len(df) < 52:
        return False
    close     = df["Close"]
    ema50     = close.ewm(span=50, adjust=False).mean()
    last_c    = float(close.iloc[-2])
    ema50_now = float(ema50.iloc[-2])
    ema50_5d  = float(ema50.iloc[-7])
    if last_c <= ema50_now or ema50_now <= ema50_5d:
        return False
    # Trend non overesteso: se il prezzo è già >20% sopra EMA50, il pullback
    # a EMA20(4h) non è un vero ritorno al supporto
    dist_ema50 = (last_c - ema50_now) / ema50_now * 100
    if dist_ema50 > MAX_DIST_EMA50_D:
        return False
    return True


def _clamp(value: float, min_value: float, max_value: float) -> float:
    return max(min_value, min(max_value, value))


def _safe_quantile(values: list[float], q: float, fallback: float) -> float:
    if not values:
        return fallback
    s = pd.Series(values).dropna()
    if s.empty:
        return fallback
    return float(s.quantile(q))


def _compute_long_adaptive_thresholds(
    c: pd.Series,
    h: pd.Series,
    l: pd.Series,
    v: pd.Series,
    atr_series: pd.Series,
    last_idx: int,
) -> dict:
    lookback = max(24, min(ADAPTIVE_LOOKBACK_BARS, last_idx - 6))

    base_hist = []
    base_start_j = max(BASE_LOOKBACK_BARS, last_idx - lookback + 1)
    for j in range(base_start_j, last_idx + 1):
        close_j = float(c.iloc[j])
        if close_j <= 0:
            continue
        bh = float(h.iloc[j - BASE_LOOKBACK_BARS:j].max())
        bl = float(l.iloc[j - BASE_LOOKBACK_BARS:j].min())
        base_hist.append((bh - bl) / close_j * 100.0)

    rvol_hist = []
    rvol_start_j = max(22, last_idx - lookback + 1)
    for j in range(rvol_start_j, last_idx + 1):
        vol_avg = float(v.iloc[j - 20:j].mean())
        if vol_avg <= 0:
            continue
        rvol_hist.append(float(v.iloc[j]) / vol_avg)

    chg1h_hist = (c.pct_change(1) * 100.0).iloc[max(1, last_idx - lookback + 1):last_idx + 1]
    chg4h_hist = (c.pct_change(4) * 100.0).iloc[max(4, last_idx - lookback + 1):last_idx + 1]
    chg1h_vals = [float(x) for x in chg1h_hist.dropna().tolist()]
    chg4h_vals = [float(x) for x in chg4h_hist.dropna().tolist()]

    norm_hist = []
    norm_start_j = max(1, last_idx - lookback + 1)
    for j in range(norm_start_j, last_idx + 1):
        close_j = float(c.iloc[j])
        atr_j = float(atr_series.iloc[j])
        prev_j = float(c.iloc[j - 1])
        if close_j <= 0 or prev_j <= 0 or atr_j <= 0:
            continue
        atr_pct = atr_j / close_j * 100.0
        if atr_pct <= 0:
            continue
        ret_1h = (close_j / prev_j - 1.0) * 100.0
        norm_hist.append(ret_1h / atr_pct)

    base_thr = _clamp(
        _safe_quantile(base_hist, ADAPTIVE_BASE_WIDTH_PCTL, MAX_DIST_EMA),
        ADAPTIVE_BASE_MIN_PCT,
        ADAPTIVE_BASE_MAX_PCT,
    )
    rvol_thr = _clamp(
        _safe_quantile(rvol_hist, ADAPTIVE_RVOL_PCTL, MIN_VOL_RATIO),
        ADAPTIVE_RVOL_MIN,
        ADAPTIVE_RVOL_MAX,
    )
    min_chg_1h = max(
        MIN_CHG_1H_PCT_FLOOR,
        _safe_quantile(chg1h_vals, ADAPTIVE_MOM_PCTL_LONG, MIN_CHG_1H_PCT),
    )
    min_chg_4h = max(
        MIN_CHG_4H_PCT_FLOOR,
        _safe_quantile(chg4h_vals, ADAPTIVE_MOM_PCTL_LONG, MIN_CHG_4H_PCT),
    )

    norm_series = pd.Series(norm_hist).dropna()
    norm_mu = float(norm_series.mean()) if not norm_series.empty else 0.0
    norm_std = float(norm_series.std(ddof=0)) if len(norm_series) > 1 else 0.0

    return {
        "base_max_pct": base_thr,
        "min_rvol": rvol_thr,
        "min_chg_1h": min_chg_1h,
        "min_chg_4h": max(min_chg_4h, min_chg_1h),
        "norm_mu": norm_mu,
        "norm_std": norm_std,
    }


# ── SIGNAL CHECK 1h (ANTICIPAZIONE BREAKOUT) ─────────────────────────────────
def check_entry_signal(symbol: str, reject_stats: Optional[dict] = None, rank: int = 99) -> Optional[dict]:
    """Entry LONG di anticipazione con soglie adattive su breakout 1h."""
    if BREAKOUT_MODE:
        diagnostics: dict = {}
        signal = get_breakout_signal(symbol, fetch_klines, diagnostics)
        if signal is None and reject_stats is not None:
            reason = str(diagnostics.get("reason", "breakout_not_confirmed"))
            reject_stats[reason] = reject_stats.get(reason, 0) + 1
        return signal
    if LIVE_STRATEGY_MODE == "mean_reversion":
        signal = get_mean_reversion_signal(symbol, "long", fetch_klines)
        if signal is None and reject_stats is not None:
            reject_stats["mean_reversion_not_confirmed"] = reject_stats.get("mean_reversion_not_confirmed", 0) + 1
        return signal
    top_gainer = rank <= 3
    def reject(reason: str) -> Optional[dict]:
        if reject_stats is not None:
            reject_stats[reason] = reject_stats.get(reason, 0) + 1
        return None

    df = fetch_klines(symbol, interval="60", limit=80)
    if df is None or len(df) < 40:
        return reject("kline_insufficient")

    c = df["Close"]
    h = df["High"]
    l = df["Low"]
    o = df["Open"]
    v = df["Volume"]

    ema20      = c.ewm(span=20, adjust=False).mean()
    atr_series = AverageTrueRange(high=h, low=l, close=c,
                                  window=ATR_WINDOW).average_true_range()
    rsi_series = RSIIndicator(close=c, window=14).rsi()

    # Ultima candela CHIUSA su 1h
    last_close = float(c.iloc[-2])
    last_open  = float(o.iloc[-2])
    last_ema20 = float(ema20.iloc[-2])
    last_rsi   = float(rsi_series.iloc[-2])
    last_atr   = float(atr_series.iloc[-2])

    if pd.isna(last_rsi) or pd.isna(last_atr) or last_atr <= 0:
        return reject("invalid_rsi_or_atr")
    if last_ema20 <= 0:
        return reject("invalid_ema20")

    last_idx = len(df) - 2
    if last_idx - BASE_LOOKBACK_BARS < 0 or last_idx - 6 < 0:
        return reject("kline_window_too_short")

    adaptive = _compute_long_adaptive_thresholds(c, h, l, v, atr_series, last_idx)

    base_high = float(h.iloc[last_idx - BASE_LOOKBACK_BARS:last_idx].max())
    base_low = float(l.iloc[last_idx - BASE_LOOKBACK_BARS:last_idx].min())
    base_range_pct = (base_high - base_low) / last_close * 100 if last_close > 0 else 0.0
    if base_range_pct > adaptive["base_max_pct"] and not top_gainer:
        return reject("base_too_wide")

    if top_gainer:
        # Top 3 gainer: entrata trend-following (già sopra la base da ore).
        # Richiediamo trend ma evitiamo condizioni estreme di euforia.
        if last_close < last_ema20:
            return reject("below_ema20")
        if last_rsi >= TOP_MOVER_RSI_MAX_LONG:
            return reject("rsi_out_of_range")
        if last_close <= last_open:
            return reject("not_green_candle")
    else:
        # Breakout confermato: tolleranza minima su close se c'e' wick sopra base.
        close_tol = max(last_atr * BREAK_CONFIRM_ATR_TOL, last_close * BREAK_CONFIRM_PCT_TOL / 100.0)
        broke_with_wick = float(h.iloc[last_idx]) > base_high
        if not (last_close >= (base_high - close_tol) and broke_with_wick):
            return reject("breakout_not_confirmed")

        # Candela di conferma verde.
        if last_close <= last_open:
            return reject("not_green_candle")

        # RSI in area costruttiva, evita inseguimento estremo.
        if not (RSI_MIN_4H <= last_rsi <= RSI_MAX_4H):
            return reject("rsi_out_of_range")

    # Anti-chase: breakout non deve essere troppo distante da EMA20.
    dist_pct = (last_close - last_ema20) / last_ema20 * 100
    if top_gainer and dist_pct > TOP_MOVER_MAX_DIST_EMA_PCT:
        return reject("top_mover_too_extended")
    if not top_gainer:
        if dist_pct < 0:
            return reject("below_ema20")
        if dist_pct > MAX_DIST_EMA:
            return reject("distance_from_ema_too_high")

    # Corpo minimo per evitare false rotture su candele deboli.
    candle_range = float(h.iloc[-2]) - float(l.iloc[-2])
    if candle_range > 0 and not top_gainer:
        body_pct = abs(last_close - last_open) / candle_range * 100
        if body_pct < MIN_BODY_PCT:
            return reject("body_too_small")

    vol_avg = float(v.iloc[-22:-2].mean())
    vol_sig = float(v.iloc[-2])
    rvol = (vol_sig / vol_avg) if vol_avg > 0 else 0.0
    if rvol < adaptive["min_rvol"]:
        return reject("volume_too_low")

    chg_1h_pct = (last_close / float(c.iloc[-3]) - 1.0) * 100.0
    chg_4h_pct = (last_close / float(c.iloc[-6]) - 1.0) * 100.0
    if top_gainer and chg_1h_pct > TOP_MOVER_MAX_CHG1H_PCT:
        return reject("top_mover_momo_exhausted")
    if top_gainer and chg_4h_pct > TOP_MOVER_MAX_CHG4H_PCT:
        return reject("top_mover_momo_exhausted")
    if chg_1h_pct < adaptive["min_chg_1h"]:
        return reject("chg1h_too_low")
    if chg_4h_pct < adaptive["min_chg_4h"]:
        return reject("chg4h_too_low")

    atr_pct = (last_atr / last_close * 100.0) if last_close > 0 else 0.0
    if atr_pct <= 0:
        return reject("invalid_atr_pct")
    norm_move = chg_1h_pct / atr_pct
    norm_std = adaptive["norm_std"]
    norm_z = ((norm_move - adaptive["norm_mu"]) / norm_std) if norm_std > 1e-9 else 0.0
    if norm_z < ADAPTIVE_MIN_NORM_Z_LONG:
        return reject("norm_move_z_too_low")

    # Slope EMA20: vogliamo trend locale già in accelerazione.
    ema20_3ago = float(ema20.iloc[last_idx - 3])
    slope_pct = (last_ema20 - ema20_3ago) / ema20_3ago * 100 if ema20_3ago > 0 else 0.0
    if REQUIRE_SLOPE_CONFIRMATION and slope_pct <= 0 and not top_gainer:
        return reject("ema20_slope_not_up")

    # SL: top gainer usa ATR stretto sotto entry; altri usano base_low.
    if top_gainer:
        sl_price = last_close - TOP_MOVER_SL_ATR_MULT * last_atr
    else:
        sl_price = base_low - SL_BASE_ATR_BUFFER * last_atr
    r_dist    = last_close - sl_price
    sl_pct = r_dist / last_close * 100
    if not top_gainer and (sl_pct > MAX_SL_PCT or r_dist <= 0):
        return reject("sl_too_wide_or_invalid")
    if top_gainer and r_dist <= 0:
        return reject("sl_too_wide_or_invalid")

    # Filtro qualità: richiede un reward/risk minimo già stimabile all'ingresso.
    swing_start = max(0, last_idx - RR_SWING_LOOKBACK)
    tp_ref = float(h.iloc[swing_start:last_idx].max()) if last_idx > swing_start else 0.0
    tp_est = tp_ref if tp_ref > last_close else (last_close + FALLBACK_TP_ATR_MULT * last_atr)
    reward_dist = tp_est - last_close
    if reward_dist <= 0:
        return reject("rr_too_low")
    rr_est = reward_dist / r_dist
    if rr_est < MIN_RR_EST:
        return reject("rr_too_low")

    log(f"[SETUP-ANTI] {symbol} | base={base_range_pct:.2f}%<=<{adaptive['base_max_pct']:.2f}% "
        f"rvol={rvol:.2f}>=<{adaptive['min_rvol']:.2f} "
        f"chg1h={chg_1h_pct:+.2f}% chg4h={chg_4h_pct:+.2f}% "
        f"normZ={norm_z:+.2f} RR={rr_est:.2f} dist={dist_pct:.2f}% RSI={last_rsi:.1f} slope={slope_pct:+.3f}%")

    return {
        "entry_price": last_close,
        "sl_price":    sl_price,
        "r_dist":      r_dist,
        "atr":         last_atr,
        "rsi":         last_rsi,
        "ema20_4h":    last_ema20,
        "dist_ema":    dist_pct,
        "sl_pct":      sl_pct,
        "ema20_slope": slope_pct,
        "chg_1h":      chg_1h_pct,
        "chg_4h":      chg_4h_pct,
        "rvol":        rvol,
        "base_range":  base_range_pct,
        "min_chg_1h":  adaptive["min_chg_1h"],
        "min_chg_4h":  adaptive["min_chg_4h"],
        "min_rvol":    adaptive["min_rvol"],
        "base_max":    adaptive["base_max_pct"],
        "norm_z":      norm_z,
        "rr_est":      rr_est,
        "tp_est":      tp_est,
    }


# ── ORDINI ────────────────────────────────────────────────────────────────────
def set_position_stoploss_long(symbol: str, sl_price: float) -> bool:
    cur = get_last_price(symbol)
    if cur and sl_price >= cur:
        log(f"[SL] {symbol} stop già superato; non viene spostato")
        return False
    info     = get_instrument_info(symbol)
    stop_str = format_price_bybit(sl_price, info.get("price_step", 0.01))
    body = {"category": "linear", "symbol": symbol,
            "stopLoss": stop_str, "slTriggerBy": "MarkPrice",
            "positionIdx": LONG_IDX, "tpslMode": "Full"}
    try:
        data = _bybit_signed_post("/v5/position/trading-stop", body).json()
        ret  = data.get("retCode")
        if ret == 0:             return True
        if ret == 34040:          return True
        log(f"[SL] {symbol} FAIL retCode={ret} {data.get('retMsg')}")
        return False
    except Exception as e:
        log(f"[SL] {symbol} exc: {e}")
        return False


def place_trailing_stop_long(symbol: str, trailing_dist: float) -> bool:
    body = {"category": "linear", "symbol": symbol,
            "trailingStop": str(trailing_dist), "positionIdx": LONG_IDX}
    try:
        data = _bybit_signed_post("/v5/position/trading-stop", body).json()
        ret  = data.get("retCode")
        if ret == 0:
            return True
        log(f"[TRAIL] {symbol} API FAIL retCode={ret} msg={data.get('retMsg')}")
        return False
    except Exception as e:
        log(f"[TRAIL] {symbol} exc: {e}")
        return False


def get_atr_4h(symbol: str) -> Optional[float]:
    """ATR(14) sull'ultima candela 4h chiusa."""
    df = fetch_klines(symbol, interval="240", limit=30)
    if df is None or len(df) < ATR_WINDOW + 2:
        return None
    try:
        atr_s = AverageTrueRange(
            high=df["High"], low=df["Low"], close=df["Close"],
            window=ATR_WINDOW).average_true_range()
        val = float(atr_s.iloc[-2])
        return val if not pd.isna(val) and val > 0 else None
    except Exception:
        return None


def market_close_partial(symbol: str, qty: float) -> bool:
    """Chiude parzialmente la posizione long (reduce-only, market order)."""
    info     = get_instrument_info(symbol)
    qty_step = float(info.get("qty_step", 0.01))
    qty_str  = _format_qty_with_step(qty, qty_step)
    if float(qty_str) <= 0:
        return False
    body = {"category": "linear", "symbol": symbol,
            "side": "Sell", "orderType": "Market",
            "qty": qty_str, "reduceOnly": True,
            "positionIdx": LONG_IDX}
    try:
        data = _bybit_signed_post("/v5/order/create", body).json()
        ret  = data.get("retCode")
        if ret == 0:
            return True
        log(f"[PARTIAL-TP] {symbol} FAIL retCode={ret} {data.get('retMsg')}")
        return False
    except Exception as e:
        log(f"[PARTIAL-TP] {symbol} exc: {e}")
        return False


def close_unprotected_position(symbol: str, qty: float) -> bool:
    requested = market_close_partial(symbol, qty)
    if requested:
        log(f"[ENTRY] {symbol} chiusura di sicurezza richiesta — attesa conferma Bybit")
    else:
        log(f"[ENTRY] {symbol} 🚨 chiusura di sicurezza fallita — posizione ancora monitorata")
        notify_telegram(f"🚨 {symbol}: SL non impostato e chiusura fallita. VERIFICA MANUALE IMMEDIATA")
    return requested


def close_invalid_fill(symbol: str, qty: float, entry_price: float, stop_price: float) -> None:
    set_position(symbol, {
        "entry_price": entry_price, "sl_price": stop_price,
        "r_dist": 0.0, "orig_r_dist": 0.0,
        "qty": qty, "entry_time": time.time(),
    })
    add_open(symbol)
    log(f"[ENTRY] {symbol} 🚨 r_dist non valido dopo fill reale — chiusura di sicurezza")
    close_unprotected_position(symbol, qty)
    notify_telegram(f"🚨 LONG {symbol}: fill oltre lo stop previsto; verifica immediata")


def place_tp_limit_long(symbol: str, qty: float, tp_price: float) -> str:
    """TP a 1.1R come limit reduce-only (maker), identico all'uscita del backtest."""
    info    = get_instrument_info(symbol)
    qty_str = _format_qty_with_step(qty, float(info.get("qty_step", 0.01)))
    if float(qty_str) <= 0:
        return ""
    body = {"category": "linear", "symbol": symbol,
            "side": "Sell", "orderType": "Limit", "timeInForce": "GTC",
            "qty": qty_str,
            "price": format_price_bybit(tp_price, info.get("price_step", 0.01)),
            "reduceOnly": True, "positionIdx": LONG_IDX}
    try:
        data = _bybit_signed_post("/v5/order/create", body).json()
        if data.get("retCode") == 0:
            return str(data.get("result", {}).get("orderId", ""))
        log(f"[TP] {symbol} FAIL retCode={data.get('retCode')} {data.get('retMsg')}")
    except Exception as e:
        log(f"[TP] {symbol} exc: {e}")
    return ""


def find_tp_order_long(symbol: str) -> str:
    try:
        data = _bybit_signed_get("/v5/order/realtime",
                                 {"category": "linear", "symbol": symbol}).json()
        for o in data.get("result", {}).get("list", []):
            if (o.get("side") == "Sell" and o.get("reduceOnly")
                    and o.get("orderType") == "Limit"
                    and int(o.get("positionIdx", 0) or 0) == LONG_IDX):
                return str(o.get("orderId", ""))
    except Exception:
        pass
    return ""


def cancel_order(symbol: str, order_id: str) -> None:
    if not order_id:
        return
    try:
        _bybit_signed_post("/v5/order/cancel",
                           {"category": "linear", "symbol": symbol, "orderId": order_id})
    except Exception:
        pass


def get_entry_time_from_orders(symbol: str) -> float:
    """Orario dell'ultimo ordine di apertura LONG eseguito: evita il reset del time stop al restart."""
    execution_time = last_entry_execution_time(symbol, "Buy", "PB-L-", _bybit_signed_get, log)
    if execution_time is not None:
        return execution_time
    try:
        data = _bybit_signed_get("/v5/order/history",
                                 {"category": "linear", "limit": "50",
                                  "orderStatus": "Filled", "symbol": symbol}).json()
        times = [
            int(o.get("updatedTime") or o.get("createdTime") or 0)
            for o in data.get("result", {}).get("list", [])
            if o.get("side") == "Buy" and not o.get("reduceOnly")
            and int(o.get("positionIdx", 0) or 0) == LONG_IDX
        ]
        if times and max(times) > 0:
            return max(times) / 1000.0
    except Exception as exc:
        log(f"[SYNC] {symbol} errore storico ordini: {exc}")
    log(f"[SYNC] {symbol} orario ingresso non trovato; time-stop riparte dal riavvio")
    return time.time()


def set_leverage(symbol: str) -> None:
    try:
        _bybit_signed_post("/v5/position/set-leverage", {
            "category": "linear", "symbol": symbol,
            "buyLeverage":  str(DEFAULT_LEVERAGE),
            "sellLeverage": str(DEFAULT_LEVERAGE),
        })
    except Exception:
        pass


def market_long(symbol: str, usdt_amount: float, stop_price: float) -> Optional[tuple[float, float]]:
    price = get_last_price(symbol)
    if not price:
        return None
    info         = get_instrument_info(symbol)
    qty_step     = float(info.get("qty_step",      0.01))
    min_qty      = float(info.get("min_qty",        qty_step))
    step_dec     = Decimal(str(qty_step))

    avail        = get_usdt_balance()
    if avail <= 0:
        log(f"[ORDER] {symbol}: margine trading disponibile pari a zero")
        return None
    max_notional = avail * DEFAULT_LEVERAGE * MARGIN_USE_PCT
    amount       = min(usdt_amount, max_notional, ORDER_USDT_MAX)

    raw_qty     = Decimal(str(amount)) / Decimal(str(price))
    qty_aligned = (raw_qty // step_dec) * step_dec
    bid = get_bid_price(symbol) or 0.0
    limit_price = format_price_bybit(bid, info.get("price_step", 0.01)) if bid > 0 else ""
    qty_str = _format_qty_with_step(float(qty_aligned), qty_step)
    check_price = min(Decimal(str(price)), Decimal(limit_price)) if limit_price else Decimal(str(price))
    if (Decimal(qty_str) < Decimal(str(min_qty)) or
            Decimal(qty_str) * check_price < Decimal(str(info.get("min_order_amt", 5.0)))):
        log(f"[ORDER] {symbol}: quantità arrotondata sotto il minimo Bybit; ingresso saltato")
        return None
    return execute_entry(
        symbol=symbol, side="Buy", position_idx=LONG_IDX,
        prefix=breakout_prefix(format_price_bybit(stop_price, info.get("price_step", 0.01))) if BREAKOUT_MODE else "PB-L-",
        qty=qty_str, stop=format_price_bybit(stop_price, info.get("price_step", 0.01)),
        limit_price=limit_price,
        get=_bybit_signed_get, post=_bybit_signed_post, sleep=time.sleep,
        log=log, notify=notify_telegram,
    )


# ── TRAILING WORKER ───────────────────────────────────────────────────────────
def manage_breakout_position(symbol: str, entry: dict, exchange_qty: float, price_now: float) -> None:
    entry_time = float(entry["entry_time"])
    now = time.time()
    deadline = (int(entry_time // BAR_SEC) + BREAKOUT_MAX_HOLD_BARS) * BAR_SEC
    reason = "time_stop" if now >= deadline else ""
    target_stop = 0.0
    if not reason:
        candles = fetch_klines(symbol, interval="240", limit=120)
        try:
            if candles is None:
                raise ValueError("candele 4h non disponibili")
            reason, target_stop = evaluate_breakout_exit(
                candles, entry_time, float(entry["entry_price"]), float(entry["initial_stop"]))
        except (KeyError, TypeError, ValueError) as exc:
            tlog(f"breakout_exit_error:{symbol}", f"[BREAKOUT] {symbol} gestione uscita sospesa: {exc}", 300)
            if not entry.get("breakout_data_alert"):
                notify_telegram(f"🚨 LONG {symbol}: dati breakout incompleti; SL Bybit resta attivo. Verifica.")
                entry["breakout_data_alert"] = True
                set_position(symbol, entry)
            return
        entry["breakout_data_alert"] = False

    if reason == "hold" and target_stop > float(entry.get("sl_price", 0) or 0):
        target_stop = float(format_price_bybit(
            target_stop, get_instrument_info(symbol).get("price_step", 0.01)))
        if target_stop >= price_now:
            reason = "trail_crossed"
        elif target_stop > float(entry.get("sl_price", 0) or 0):
            if set_position_stoploss_long(symbol, target_stop):
                entry["sl_price"] = target_stop
                set_position(symbol, entry)
                log(f"[BREAKOUT] {symbol} SL trailing aggiornato a {target_stop:.6f}")
            else:
                log(f"[BREAKOUT] {symbol} aggiornamento trailing fallito; SL precedente conservato")
                notify_telegram(f"🚨 LONG {symbol}: aggiornamento trailing fallito; verifica SL Bybit.")

    if reason not in ("stop", "time_stop", "trail_crossed"):
        return
    if now - float(entry.get("exit_requested_at", 0) or 0) < TRAIL_SLEEP_SEC:
        return
    qty = exchange_qty if exchange_qty > 0 else float(entry.get("qty", 0) or 0)
    if qty <= 0:
        log(f"[BREAKOUT] {symbol} quantità non valida per uscita {reason}")
        return
    entry["exit_requested_at"] = now
    set_position(symbol, entry)
    if market_close_partial(symbol, qty):
        log(f"[BREAKOUT] {symbol} richiesta uscita {reason}; attesa conferma Bybit")
    else:
        log(f"[BREAKOUT] {symbol} uscita {reason} fallita; posizione ancora monitorata")
        notify_telegram(f"🚨 LONG {symbol}: uscita breakout {reason} fallita. Verifica immediata.")


def trailing_worker() -> None:
    """
    SL management: ratchet floor fissi + ATR trail dal massimo.
    Il SL non scende mai — solo sale. Usa il migliore tra:
      1. Ratchet floor garantito (tabella fissa)
      2. ATR trail: high_water - 2×ATR(4h), attivo appena il ratchet scatta ≥15% lev
    """
    log("[TRAIL] avviato — ratchet + ATR trail")
    while True:
        try:
            for symbol in list(open_positions):
                entry = get_position(symbol)
                if not entry:
                    continue

                # Allinea eventuali drift tra stato interno e avgPrice reale Bybit.
                ex_qty, ex_entry = get_open_long_fill(symbol)
                if ex_entry > 0:
                    saved_entry = float(entry.get("entry_price", 0) or 0)
                    if saved_entry > 0:
                        drift_pct = abs(ex_entry - saved_entry) / saved_entry * 100
                        if drift_pct >= 0.05:
                            entry["entry_price"] = ex_entry
                            if (not entry.get("breakeven_active")
                                    and not entry.get("partial_tp_active")):
                                sl_now = float(entry.get("sl_price", 0) or 0)
                                if 0 < sl_now < ex_entry:
                                    new_r = ex_entry - sl_now
                                    entry["r_dist"] = new_r
                                    entry["orig_r_dist"] = new_r
                            set_position(symbol, entry)
                            log(f"[SYNC-ENTRY] {symbol} avgPrice Bybit {saved_entry:.6f} → {ex_entry:.6f} "
                                f"(drift {drift_pct:.3f}%)")
                            entry = get_position(symbol) or entry

                price_now = get_last_price(symbol)
                if not price_now:
                    continue

                entry_price = float(entry.get("entry_price", 0))
                if entry_price <= 0:
                    continue

                if entry.get("strategy_mode") == "breakout":
                    manage_breakout_position(symbol, entry, ex_qty, price_now)
                    continue

                if entry.get("strategy_mode") == "mean_reversion" or (
                        "strategy_mode" not in entry and MEAN_REV_MODE):
                    # Uscite identiche al backtest: SL, TP limit a 1.1R, time stop a max_hold_bars.
                    cur_qty = ex_qty if ex_qty > 0 else float(entry.get("qty", 0))
                    target  = float(entry.get("target_price", 0) or 0)
                    if (target > 0 and not entry.get("tp_order_id") and cur_qty > 0
                            and int(entry.get("tp_attempts", 0)) < 3):
                        entry["tp_attempts"] = int(entry.get("tp_attempts", 0)) + 1
                        entry["tp_order_id"] = place_tp_limit_long(symbol, cur_qty, target)
                        set_position(symbol, entry)
                    hold_h = (time.time() - float(entry.get("entry_time", time.time()))) / 3600
                    max_hold_h = float(entry.get("max_hold_bars", 12)) * 4
                    hit_target = target > 0 and price_now >= target and not entry.get("tp_order_id")
                    if (hold_h >= max_hold_h or hit_target) and cur_qty > 0:
                        cancel_order(symbol, entry.get("tp_order_id", ""))
                        if market_close_partial(symbol, cur_qty):
                            discard_open(symbol)
                            with _state_lock:
                                position_data.pop(symbol, None)
                            pnl_pct = (price_now - entry_price) / entry_price * 100.0
                            reason = "TARGET" if hit_target else f"TIME-STOP {hold_h:.0f}h"
                            log(f"[MEAN-REV-EXIT] {symbol} {reason} pnl={pnl_pct:+.2f}%")
                            notify_telegram(
                                f"{'🎯' if hit_target else '⏱️'} {reason} {symbol}\n"
                                f"Entry: {entry_price:.4f} → Uscita: {price_now:.4f}\n"
                                f"P&L: {pnl_pct:+.2f}%"
                            )
                    continue

                # P&L leveraged corrente (%)
                pnl_lev = (price_now - entry_price) / entry_price * 100.0 * DEFAULT_LEVERAGE

                # ── High water mark (massimo visto dalla prima attivazione) ──
                high_water = max(price_now, float(entry.get("high_water", price_now)))
                entry["high_water"] = high_water

                # ── Ratchet: trova il floor più alto applicabile ──────────
                best_trigger_lev = None
                best_floor_lev   = None
                for trigger_lev, floor_lev in RATCHET_TABLE:
                    if pnl_lev >= trigger_lev:
                        best_trigger_lev = trigger_lev
                        best_floor_lev   = floor_lev

                floor_price = (
                    entry_price * (1.0 + best_floor_lev / 100.0 / DEFAULT_LEVERAGE)
                    if best_floor_lev is not None else 0.0
                )

                # ── ATR trail dal massimo (solo quando ratchet già scattato) ──
                trail_price = 0.0
                atr_4h_val  = 0.0
                if entry.get("trailing_active"):
                    atr_4h = get_atr_4h(symbol)
                    if atr_4h and atr_4h > 0:
                        atr_4h_val  = atr_4h
                        trail_price = high_water - TRAIL_ATR_MULT * atr_4h

                # ── Candidato migliore: max tra ratchet e ATR trail ────────
                new_sl_cand = float(format_price_bybit(
                    max(floor_price, trail_price),
                    get_instrument_info(symbol).get("price_step", 0.01)))
                current_sl  = float(entry.get("sl_price", 0))

                if new_sl_cand > current_sl * 1.0005:
                    ok = set_position_stoploss_long(symbol, new_sl_cand)
                    if ok:
                        entry["sl_price"]         = new_sl_cand
                        entry["breakeven_active"]  = True
                        if best_floor_lev is not None:
                            entry["trailing_active"] = True  # abilita partial TP
                        set_position(symbol, entry)

                        if trail_price > floor_price:
                            # ATR trail più stretto del ratchet
                            log(f"[TRAIL] {symbol} ✅ ATR trail: "
                                f"hwm={high_water:.4f} atr={atr_4h_val:.4f} "
                                f"SL→{new_sl_cand:.4f} P&L={pnl_lev:+.1f}%")
                            notify_telegram(
                                f"🎯 Trail attivato {symbol}\n"
                                f"Prezzo: {price_now:.4f} | High: {high_water:.4f}\n"
                                f"Trail dist: {TRAIL_ATR_MULT * atr_4h_val:.6f} "
                                f"({TRAIL_ATR_MULT:.1f}×ATR)\n"
                                f"SL → {new_sl_cand:.4f}"
                            )
                        else:
                            # Ratchet floor più alto
                            log(f"[TRAIL] {symbol} ✅ Ratchet: P&L={pnl_lev:+.1f}% "
                                f"→ floor +{best_floor_lev}% lev "
                                f"SL→{new_sl_cand:.4f}")
                            notify_telegram(
                                f"🔒 Ratchet {symbol}\n"
                                f"P&L al trigger: {pnl_lev:+.1f}% lev\n"
                                f"Floor garantito: +{best_floor_lev}% lev\n"
                                f"SL → {new_sl_cand:.4f}"
                            )
                    else:
                        log(f"[TRAIL] {symbol} ⚠️ SL update FAIL "
                            f"cand={new_sl_cand:.4f} pnl={pnl_lev:+.1f}%")

                # ── TIME STOP: trade coricato dopo N giorni ───────────────────
                days_open = (time.time() - float(entry.get("entry_time", time.time()))) / 86400
                if (days_open >= TIME_STOP_DAYS
                    and (LIVE_STRATEGY_MODE == "mean_reversion"
                         or (pnl_lev < TIME_STOP_MIN_LEV
                         and price_now >= entry_price * 0.999))):
                    cur_qty = float(entry.get("qty", 0))
                    if cur_qty > 0:
                        ok = market_close_partial(symbol, cur_qty)
                        if ok:
                            discard_open(symbol)
                            log(f"[TIME-STOP] {symbol} ✅ chiuso dopo {days_open:.1f}gg "
                                f"pnl={pnl_lev:+.1f}% prezzo={price_now:.4f}")
                            notify_telegram(
                                f"⏱️ Time Stop {symbol}\n"
                                f"Trade aperto da {days_open:.0f} giorni senza slancio\n"
                                f"P&L: {pnl_lev:+.1f}% lev | Chiuso a {price_now:.4f}\n"
                                f"Capitale liberato per nuove opportunità"
                            )
                        else:
                            log(f"[TIME-STOP] {symbol} ⚠️ FAIL chiusura dopo {days_open:.1f}gg")
                    continue

                # ── PARTIAL TP a 2R ───────────────────────────────────────────
                if (entry.get("trailing_active")
                        and not entry.get("partial_tp_active")):
                    orig_r_dist = float(entry.get("orig_r_dist") or entry.get("r_dist", 0))
                    if orig_r_dist > 0:
                        partial_trigger = entry_price + PARTIAL_TP_R * orig_r_dist
                        if price_now >= partial_trigger:
                            cur_qty   = float(entry.get("qty", 0))
                            close_qty = cur_qty * PARTIAL_TP_PCT
                            if close_qty > 0:
                                # Controlla se qty è esprimibile con il qty_step del simbolo.
                                # Se è troppo piccola (es. dopo restart con residuo già dimezzato),
                                # segnala e skippa per evitare il loop infinito.
                                instr     = get_instrument_info(symbol)
                                qty_step  = float(instr.get("qty_step", 0.01))
                                qty_check = _format_qty_with_step(close_qty, qty_step)
                                if float(qty_check) <= 0:
                                    entry["partial_tp_active"] = True
                                    set_position(symbol, entry)
                                    log(f"[PARTIAL-TP] {symbol} ⚠️ qty {close_qty:.6f} "
                                        f"< step {qty_step} — partial già fatto, skip")
                                    continue
                                ok = market_close_partial(symbol, close_qty)
                                if ok:
                                    entry["partial_tp_active"] = True
                                    entry["qty"] = cur_qty * (1.0 - PARTIAL_TP_PCT)
                                    set_position(symbol, entry)
                                    log(f"[PARTIAL-TP] {symbol} ✅ {PARTIAL_TP_PCT*100:.0f}% chiuso a "
                                        f"+{PARTIAL_TP_R:.1f}R prezzo={price_now:.4f} "
                                        f"qty={close_qty:.4f}")
                                    notify_telegram(
                                        f"💰 Partial TP {symbol}\n"
                                        f"{PARTIAL_TP_PCT*100:.0f}% chiuso a +{PARTIAL_TP_R:.1f}R | "
                                        f"Prezzo: {price_now:.4f}\n"
                                        f"Resto protetto dal ratchet"
                                    )
                                else:
                                    log(f"[PARTIAL-TP] {symbol} ⚠️ FAIL "
                                        f"prezzo={price_now:.4f}")
        except Exception as e:
            log(f"[TRAIL] exc: {e}")
        time.sleep(TRAIL_SLEEP_SEC)


# ── SL WATCHDOG ───────────────────────────────────────────────────────────────
def sl_watchdog() -> None:
    log("[SL-WATCH] avviato")
    while True:
        time.sleep(SL_WATCH_SLEEP_SEC)
        try:
            resp = _bybit_signed_get("/v5/position/list",
                                     {"category": "linear", "settleCoin": "USDT"})
            data = resp.json()
            if data.get("retCode") != 0:
                continue
            for pos in data.get("result", {}).get("list", []):
                if pos.get("side") != "Buy":
                    continue
                qty = float(pos.get("size", 0) or 0)
                if qty <= 0:
                    continue
                symbol = pos.get("symbol", "")
                sl_val = float(pos.get("stopLoss", 0) or 0)
                if sl_val > 0:
                    continue
                entry    = get_position(symbol)
                if not entry:
                    continue
                sl_price = float(entry.get("sl_price", 0))
                if sl_price <= 0:
                    ep       = float(entry.get("entry_price", 0))
                    rd       = float(entry.get("r_dist", ep * 0.04))
                    sl_price = ep - rd
                cur = get_last_price(symbol)
                if cur and sl_price >= cur:
                    log(f"[SL-WATCH] {symbol} stop superato — chiusura di sicurezza")
                    close_unprotected_position(symbol, qty)
                    continue
                ok = set_position_stoploss_long(symbol, sl_price)
                if not ok:
                    notify_telegram(
                        f"🚨 SL MANCANTE {symbol} — reimpostazione FALLITA!\n"
                        f"SL target: {sl_price:.4f} — VERIFICA MANUALE"
                    )
        except Exception as e:
            log(f"[SL-WATCH] exc: {e}")


# ── SYNC POSIZIONI ALL'AVVIO ──────────────────────────────────────────────────
def sync_positions_from_wallet() -> bool:
    log("[SYNC] Scansione posizioni LONG aperte...")
    try:
        pos_list = []
        cursor = ""
        seen_cursors = set()
        while True:
            params = {"category": "linear", "settleCoin": "USDT"}
            if cursor:
                params["cursor"] = cursor
            data = _bybit_signed_get("/v5/position/list", params).json()
            if data.get("retCode") != 0:
                log(f"[SYNC] Bybit rifiuta la scansione: {data.get('retCode')} {data.get('retMsg')}")
                return False
            result = data.get("result")
            if not isinstance(result, dict) or not isinstance(result.get("list"), list):
                log("[SYNC] risposta posizioni non valida")
                return False
            pos_list.extend(result["list"])
            cursor = result.get("nextPageCursor") or ""
            if not cursor:
                break
            if cursor in seen_cursors:
                log("[SYNC] cursore posizioni ripetuto")
                return False
            seen_cursors.add(cursor)
    except Exception as e:
        log(f"[SYNC] errore: {e}")
        return False

    try:
        for pos in pos_list:
            if pos.get("side") == "Buy" and float(pos.get("size", 0) or 0) > 0:
                if not pos.get("symbol") or float(pos.get("avgPrice") or pos.get("entryPrice") or 0) <= 0:
                    log("[SYNC] posizione LONG aperta senza simbolo o prezzo di ingresso")
                    return False
                float(pos.get("stopLoss") or 0)
                float(pos.get("trailingStop") or 0)
    except (AttributeError, TypeError, ValueError) as e:
        log(f"[SYNC] dati posizione non validi: {e}")
        return False

    trovate = 0
    for pos in pos_list:
        if pos.get("side") != "Buy":
            continue
        qty = float(pos.get("size", 0) or 0)
        if qty <= 0:
            continue
        symbol      = pos["symbol"]
        entry_price = float(pos.get("avgPrice") or pos.get("entryPrice") or 0)
        if entry_price <= 0:
            continue

        try:
            execution = last_long_bot_execution(symbol, _bybit_signed_get)
            strategy_mode = ("breakout" if execution and execution[0].startswith(BREAKOUT_PREFIX)
                             else "mean_reversion")
            initial_breakout_stop = initial_stop_from_link(execution[0]) if strategy_mode == "breakout" and execution else 0.0
        except Exception as exc:
            log(f"[SYNC] {symbol}: recupero strategia fallito: {exc}")
            return False
        entry_time = execution[1] if execution else get_entry_time_from_orders(symbol)
        if strategy_mode == "breakout" and initial_breakout_stop >= entry_price:
            close_invalid_fill(symbol, qty, entry_price, initial_breakout_stop)
            trovate += 1
            continue

        # Leggi lo SL già impostato su Bybit — non ricalcolarlo mai
        # Ricalcolarlo causerebbe SL più larghi ad ogni restart
        sl_from_bybit   = float(pos.get("stopLoss") or 0)
        trailing_active = float(pos.get("trailingStop", 0) or 0) > 0

        if sl_from_bybit > 0 and sl_from_bybit < entry_price * 0.999:
            # Caso normale: SL sotto entry (non ancora breakeven)
            sl_price        = sl_from_bybit
            r_dist          = entry_price - sl_price
            orig_r_dist     = r_dist
            breakeven_active = False
            set_sl_on_bybit = False
        elif sl_from_bybit >= entry_price * 0.999:
            # SL a/sopra entry: il breakeven è già stato applicato.
            # NON sovrascrivere il SL — stima orig_r_dist via ATR.
            sl_price        = sl_from_bybit
            df_s            = fetch_klines(symbol, interval="240", limit=20)
            atr_s           = entry_price * 0.03
            if df_s is not None and len(df_s) > ATR_WINDOW + 2:
                try:
                    atr_s = float(
                        AverageTrueRange(
                            high=df_s["High"], low=df_s["Low"],
                            close=df_s["Close"], window=ATR_WINDOW,
                        ).average_true_range().iloc[-1]
                    )
                except Exception:
                    pass
            orig_r_dist     = atr_s * 2.0
            r_dist          = orig_r_dist
            breakeven_active = True
            set_sl_on_bybit = False
            log(f"[SYNC] {symbol}: SL={sl_price:.4f} ≥ entry — breakeven già attivo")
        else:
            # Fallback: posizione senza SL impostato (non dovrebbe accadere)
            df_s    = fetch_klines(symbol, interval="240", limit=20)
            atr_s   = entry_price * 0.03
            if df_s is not None and len(df_s) > ATR_WINDOW + 2:
                try:
                    atr_s = float(
                        AverageTrueRange(
                            high=df_s["High"], low=df_s["Low"],
                            close=df_s["Close"], window=ATR_WINDOW,
                        ).average_true_range().iloc[-1]
                    )
                except Exception:
                    pass
            orig_r_dist     = atr_s * 2.0
            r_dist          = orig_r_dist
            sl_price        = entry_price - r_dist
            breakeven_active = False
            set_sl_on_bybit = True

        if strategy_mode == "breakout":
            orig_r_dist = entry_price - initial_breakout_stop
            r_dist = orig_r_dist
            sl_price = sl_from_bybit if sl_from_bybit > 0 else initial_breakout_stop
            set_sl_on_bybit = sl_from_bybit <= 0

        # Se trailing già attivo su Bybit, anche breakeven è certamente passato
        if trailing_active:
            breakeven_active = True

        # Determina se il partial TP è già stato eseguito in precedenti run.
        # Se il trailing è attivo e il prezzo corrente è già sopra la soglia 2R,
        # il partial è quasi certamente avvenuto — evita un secondo fire al restart.
        price_now_sync   = get_last_price(symbol) or 0.0
        partial_trigger  = entry_price + PARTIAL_TP_R * orig_r_dist
        partial_tp_done  = (trailing_active
                            and price_now_sync > 0
                            and price_now_sync >= partial_trigger)
        if partial_tp_done:
            log(f"[SYNC] {symbol}: prezzo {price_now_sync:.4f} >= trigger {partial_trigger:.4f} "
                f"— partial TP già eseguito, skip al restart")

        set_position(symbol, {
            "entry_price":       entry_price,
            "strategy_mode":     strategy_mode,
            "initial_stop":      initial_breakout_stop if strategy_mode == "breakout" else sl_price,
            "sl_price":          sl_price,
            "r_dist":            r_dist,
            "orig_r_dist":       orig_r_dist,
            "target_price":      entry_price + float(load_live_config()["target_r_multiple"]) * orig_r_dist if strategy_mode == "mean_reversion" else 0.0,
            "max_hold_bars":     int(load_live_config()["max_hold_bars"]) if strategy_mode == "mean_reversion" else BREAKOUT_MAX_HOLD_BARS,
            "tp_order_id":       find_tp_order_long(symbol) if strategy_mode == "mean_reversion" else "",
            "qty":               qty,
            "entry_time":        entry_time,
            "trailing_active":   trailing_active,
            "breakeven_active":  breakeven_active,
            "partial_tp_active": partial_tp_done,
        })
        add_open(symbol)
        if set_sl_on_bybit:
            if set_position_stoploss_long(symbol, sl_price):
                log(f"[SYNC] LONG: {symbol} qty={qty} entry={entry_price:.4f} "
                    f"SL={sl_price:.4f} (impostato) trail={'SI' if trailing_active else 'NO'} "
                    f"be={'SI' if breakeven_active else 'NO'}")
            else:
                log(f"[SYNC] LONG: {symbol} SL non impostato — chiusura di sicurezza")
                close_unprotected_position(symbol, qty)
        else:
            log(f"[SYNC] LONG: {symbol} qty={qty} entry={entry_price:.4f} "
                f"SL={sl_price:.4f} (da Bybit) trail={'SI' if trailing_active else 'NO'} "
                f"be={'SI' if breakeven_active else 'NO'}")
        trovate += 1

    log(f"[SYNC] {trovate} posizioni recuperate")
    return True


# ── CIRCUIT BREAKER ───────────────────────────────────────────────────────────
def check_circuit_breaker() -> bool:
    """
    Controlla daily loss limit. Se equity scende > CIRCUIT_BREAKER_PCT%
    dal valore di inizio giornata: chiude tutto e blocca per 24h.
    Returns True se il trading è bloccato.
    """
    global _cb_equity_day_start, _cb_last_day, _cb_triggered, _cb_triggered_at

    from datetime import datetime, timezone
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # Reset giornaliero a mezzanotte UTC
    if today != _cb_last_day:
        _cb_last_day          = today
        _cb_equity_day_start  = get_total_equity()
        _cb_triggered         = False
        _cb_triggered_at      = 0.0
        log(f"[CB] Reset giornaliero — equity start: {_cb_equity_day_start:.2f} USDT")
        return False

    # Cooldown scaduto → riattiva trading
    if _cb_triggered:
        elapsed_h = (time.time() - _cb_triggered_at) / 3600
        if elapsed_h >= CIRCUIT_BREAKER_COOLDOWN_H:
            _cb_triggered        = False
            _cb_equity_day_start = get_total_equity()
            log("[CB] Cooldown scaduto — circuit breaker resettato, trading riattivato")
            notify_telegram("✅ Circuit breaker resettato — trading riattivato")
        return _cb_triggered

    if _cb_equity_day_start <= 0:
        _cb_equity_day_start = get_total_equity()
        return False

    current_equity = get_total_equity()
    if current_equity <= 0:
        return False

    drawdown_pct = (_cb_equity_day_start - current_equity) / _cb_equity_day_start * 100

    if drawdown_pct >= CIRCUIT_BREAKER_PCT:
        _cb_triggered    = True
        _cb_triggered_at = time.time()
        log(f"[CB] 🔴 CIRCUIT BREAKER — drawdown={drawdown_pct:.2f}% "
            f"({_cb_equity_day_start:.2f} → {current_equity:.2f} USDT)")

        # Chiudi tutte le posizioni aperte
        closed = []
        for symbol in list(open_positions):
            pos = get_position(symbol)
            if pos:
                qty = float(pos.get("qty", 0))
                if qty > 0 and market_close_partial(symbol, qty):
                    discard_open(symbol)
                    closed.append(symbol)
                    log(f"[CB] {symbol} chiusa")
                else:
                    log(f"[CB] {symbol} ⚠️ FAIL chiusura — verifica manuale!")

        notify_telegram(
            f"🚨 CIRCUIT BREAKER ATTIVATO\n"
            f"Drawdown giornaliero: -{drawdown_pct:.1f}%\n"
            f"Equity: {_cb_equity_day_start:.2f} → {current_equity:.2f} USDT\n"
            f"Chiuse: {', '.join(closed) if closed else 'nessuna'}\n"
            f"Trading bloccato per {CIRCUIT_BREAKER_COOLDOWN_H}h"
        )
        return True

    return False


# ── CICLO PRINCIPALE ──────────────────────────────────────────────────────────
def scan_due(now: float, last_scan_ts: float) -> bool:
    """Mean-reversion: una sola scan per candela 4h, subito dopo la chiusura."""
    if not FOUR_HOUR_MODE:
        return now - last_scan_ts >= SCAN_INTERVAL_SEC
    bar_open = now - (now % BAR_SEC)
    since_close = now - bar_open
    return (SCAN_AFTER_CLOSE_SEC <= since_close <= MAX_ENTRY_DELAY_SEC
            and last_scan_ts < bar_open)


def main_loop() -> None:
    global _loss_streak, _entry_cooldown_until_ts
    last_scan_ts = 0.0

    while True:
        now = time.time()

        # Aggiorna BTC filter
        _update_btc_filter()

        # Controlla chiusure (SL/trail colpiti su Bybit)
        try:
            resp = _bybit_signed_get("/v5/position/list",
                                     {"category": "linear", "settleCoin": "USDT"})
            rdata = resp.json()
            if rdata.get("retCode") == 0:
                live_longs = {
                    p["symbol"]
                    for p in rdata["result"]["list"]
                    if p.get("side") == "Buy" and float(p.get("size", 0) or 0) > 0
                }
                for sym in list(open_positions):
                    if sym not in live_longs:
                        entry = get_position(sym)
                        ep    = float(entry.get("entry_price", 0)) if entry else 0
                        cur   = get_last_price(sym) or 0
                        pnl   = (cur - ep) / ep * 100 if ep else 0
                        log(f"[CLOSE] {sym} chiusa ~{pnl:+.1f}%")
                        if entry:
                            cancel_order(sym, entry.get("tp_order_id", ""))
                        if entry and entry.get("strategy_mode") in ("mean_reversion", "breakout"):
                            pass  # nessun cooldown: non presente nel backtest
                        elif pnl < 0:
                            _loss_streak += 1
                            if _loss_streak >= LOSS_STREAK_LIMIT:
                                _entry_cooldown_until_ts = max(
                                    _entry_cooldown_until_ts,
                                    time.time() + LOSS_STREAK_COOLDOWN_H * 3600,
                                )
                                log(f"[COOLDOWN] attivato per {LOSS_STREAK_COOLDOWN_H}h "
                                    f"dopo {_loss_streak} chiusure negative consecutive")
                                notify_telegram(
                                    f"🧊 Cooldown LONG attivato {LOSS_STREAK_COOLDOWN_H}h\n"
                                    f"Motivo: {_loss_streak} chiusure negative consecutive"
                                )
                        else:
                            _loss_streak = 0
                        notify_telegram(
                            f"📊 Chiusa {sym}\n"
                            f"PnL ~{pnl:+.1f}% | Entry: {ep:.4f} | Uscita ~{cur:.4f}"
                        )
                        discard_open(sym)
                        with _state_lock:
                            position_data.pop(sym, None)
        except Exception as e:
            tlog("pos_check_err", f"[MAIN] check pos exc: {e}", 120)

        # Attendi tra scan
        if not scan_due(now, last_scan_ts):
            time.sleep(10)
            continue

        last_scan_ts = now
        n_open = len(open_positions)
        log(f"[SCAN] ─── Avvio scansione ─── open: {n_open}/{MAX_OPEN_POSITIONS}")

        if check_circuit_breaker():
            tlog("circuit_breaker", "🚨 Circuit breaker attivo — scan bloccata", 1800)
            continue

        if not LONG_ENTRIES_ENABLED:
            tlog("long_entries_paused",
                 "⏸️ LONG: nuovi ingressi in pausa; gestione posizioni e shadow attivi",
                 1800)
            continue

        gate_ok, gate_metrics = evaluate_live_strategy_gate()
        if not gate_ok:
            tlog("live_gate_block",
                 f"⛔ LONG gate NO-GO — trade={gate_metrics.get('total_trades', 0)} expectancy={gate_metrics.get('expectancy', 0):.4f} PF={gate_metrics.get('profit_factor', 0):.2f}",
                 1800)
            continue

        if _entry_cooldown_until_ts > now:
            rem_h = (_entry_cooldown_until_ts - now) / 3600
            tlog("loss_cooldown",
                 f"🧊 Cooldown LONG attivo per {rem_h:.1f}h dopo loss streak",
                 300)
            continue
        if _entry_cooldown_until_ts > 0 and now >= _entry_cooldown_until_ts:
            _entry_cooldown_until_ts = 0.0
            _loss_streak = 0
            log("[COOLDOWN] LONG scaduto — ingressi riattivati")

        if not _btc_ok:
            log("[SCAN] BTC filter attivo — scan sospesa")
            tlog("btc_bear", "⚠️ BTC filter: scan sospesa", 3600)
            continue

        if n_open >= MAX_OPEN_POSITIONS:
            tlog("max_open", f"[SCAN] MAX {MAX_OPEN_POSITIONS} posizioni aperte, attendo", 600)
            continue

        equity_scan = get_total_equity()
        if equity_scan > 0:
            open_risk_usdt = estimate_open_risk_usdt()
            open_risk_pct = open_risk_usdt / equity_scan
            if open_risk_pct >= MAX_TOTAL_OPEN_RISK_PCT:
                tlog("risk_cap_open",
                     f"[RISK-CAP] open risk={open_risk_pct*100:.1f}% >= "
                     f"{MAX_TOTAL_OPEN_RISK_PCT*100:.1f}% — stop nuovi ingressi",
                     300)
                continue

        # 1) Universo: top 100 per volume
        universe = scan_universe()
        log(f"[SCAN] {len(universe)} coin nel universo (vol>{MIN_VOL_24H_USDT/1e6:.0f}M USDT)")
        
        # Diagnostica: mostra top 10 gainers
        if universe:
            top10 = universe[:10]
            top10_str = " | ".join([f"{c['symbol']}:{c['chg24h']:+.1f}%" for c in top10])
            log(f"[SCAN] Top 10 gainers: {top10_str}")

        if not universe:
            continue

        # 2) Per ogni candidato: ranking 24h → segnale di anticipazione 1h
        entered = 0
        checked = 0
        reject_stats_scan = {}
        scan_top_n = COINS_TOP_N if FOUR_HOUR_MODE else TRADE_TOP_N
        for rank_idx, coin in enumerate(universe, start=1):
            if rank_idx > scan_top_n:
                break
            if len(open_positions) >= MAX_OPEN_POSITIONS:
                break
            if entered >= MAX_NEW_ENTRIES_PER_SCAN:
                break
            sym = coin["symbol"]
            chg24h = float(coin["chg24h"])
            if sym in open_positions:
                continue
            time.sleep(0.05)

            checked += 1

            if not FOUR_HOUR_MODE and chg24h < MIN_ABS_24H_CHANGE:
                reject_stats_scan["chg24h_too_low"] = reject_stats_scan.get("chg24h_too_low", 0) + 1
                continue
            # Segnale di anticipazione breakout
            try:
                signal = check_entry_signal(sym, reject_stats_scan, rank=rank_idx)
            except Exception as exc:
                log(f"[SIGNAL] {sym} errore calcolo segnale: {exc}")
                continue
            signal_source = ("SIGNAL-BREAKOUT-4H" if BREAKOUT_MODE else
                             "SIGNAL-MEAN-REV" if MEAN_REV_MODE else "SIGNAL-ANTI")
            if not signal:
                time.sleep(0.05)
                continue

            if BREAKOUT_MODE and not signal_is_current(signal["candle_time"], time.time()):
                reject_stats_scan["stale_signal"] = reject_stats_scan.get("stale_signal", 0) + 1
                continue

            signal_key = f"{sym}:{signal.get('candle_time', '')}"
            if FOUR_HOUR_MODE and signal_key in _used_signal_keys:
                reject_stats_scan["signal_already_used"] = reject_stats_scan.get("signal_already_used", 0) + 1
                continue

            if BREAKOUT_MODE:
                try:
                    prior_execution = last_long_bot_execution(sym, _bybit_signed_get)
                except Exception as exc:
                    log(f"[ENTRY] {sym} verifica segnali precedenti fallita: {exc}")
                    continue
                if signal_already_executed(signal["candle_time"], prior_execution):
                    reject_stats_scan["signal_already_used"] = reject_stats_scan.get("signal_already_used", 0) + 1
                    continue

            if FOUR_HOUR_MODE:
                live_px = get_last_price(sym) or 0.0
                live_r = live_px - signal["sl_price"]
                if (live_px <= 0 or live_r <= 0
                        or abs(live_px - signal["entry_price"]) > MAX_ENTRY_DRIFT_R * signal["r_dist"]
                        or (BREAKOUT_MODE and abs(live_px - signal["entry_price"]) > MAX_ENTRY_DRIFT_R * live_r)):
                    reject_stats_scan["entry_drift"] = reject_stats_scan.get("entry_drift", 0) + 1
                    continue
                signal["entry_price"] = live_px
                signal["r_dist"] = live_r
                signal["sl_pct"] = live_r / live_px * 100.0

            # Calcola size
            equity    = get_total_equity()
            if equity <= 0:
                continue
            risk_usdt = equity * RISK_PCT
            open_risk_usdt = estimate_open_risk_usdt()
            if (open_risk_usdt + risk_usdt) > equity * MAX_TOTAL_OPEN_RISK_PCT:
                reject_stats_scan["portfolio_risk_cap"] = reject_stats_scan.get("portfolio_risk_cap", 0) + 1
                continue
            entry_px  = signal["entry_price"]
            instrument = get_instrument_info(sym)
            signal["sl_price"] = float(format_price_bybit(
                signal["sl_price"], instrument.get("price_step", 0.01)))
            r_dist = entry_px - signal["sl_price"]
            if signal["sl_price"] <= 0 or r_dist <= 0:
                reject_stats_scan["invalid_stop_tick"] = reject_stats_scan.get("invalid_stop_tick", 0) + 1
                continue
            signal["r_dist"] = r_dist
            signal["sl_pct"] = r_dist / entry_px * 100
            min_notional = max(
                5.5,
                float(instrument.get("min_order_amt", 5.0)),
                float(instrument.get("min_qty", 0.0)) * entry_px,
            )
            usdt_val = order_notional_for_risk(entry_px, r_dist, risk_usdt, min_notional)
            if usdt_val is None:
                reject_stats_scan["min_order_exceeds_risk"] = reject_stats_scan.get("min_order_exceeds_risk", 0) + 1
                continue

            log(f"[SIGNAL] {sym} rank#{rank_idx} chg24h={chg24h:+.2f}% src={signal_source} | "
                f"chg1h={signal['chg_1h']:+.2f}% chg4h={signal['chg_4h']:+.2f}% "
                f"rvol={signal['rvol']:.2f}/{signal['min_rvol']:.2f} "
                f"base={signal['base_range']:.2f}%/{signal['base_max']:.2f}% "
                f"normZ={signal['norm_z']:+.2f} RR={signal['rr_est']:.2f} | "
                f"EMA20: {signal['ema20_4h']:.4f} | dist: {signal['dist_ema']:+.1f}% | RSI: {signal['rsi']:.0f} | "
                f"SL: -{signal['sl_pct']:.1f}% | size: {usdt_val:.1f} USDT")

            # Imposta leva e apri
            _used_signal_keys.add(signal_key)
            set_leverage(sym)
            fill = market_long(sym, usdt_val, signal["sl_price"])
            if not fill:
                log(f"[ENTRY] {sym} — ordine fallito")
                continue
            qty, entry_px = fill

            actual_r_dist = entry_px - signal["sl_price"]
            if actual_r_dist <= 0:
                close_invalid_fill(sym, qty, entry_px, signal["sl_price"])
                continue

            # Salva stato e imposta SL
            sl_price = signal["sl_price"]
            sl_pct = actual_r_dist / entry_px * 100
            set_position(sym, {
                "entry_price":       entry_px,
                "strategy_mode":     LIVE_STRATEGY_MODE,
                "sl_price":          sl_price,
                "r_dist":            actual_r_dist,
                "orig_r_dist":       actual_r_dist,   # mai modificato: base per calcolo ratchet
                "initial_stop":      sl_price,
                "target_price":      0.0 if BREAKOUT_MODE else entry_px + float(signal.get("rr_est", 1.1)) * actual_r_dist,
                "max_hold_bars":     int(signal.get("max_hold_bars", 12)),
                "tp_order_id":       "",
                "qty":               qty,
                "entry_time":        time.time(),
                "trailing_active":   False,
                "breakeven_active":  False,
                "partial_tp_active": False,
            })
            add_open(sym)
            time.sleep(0.3)
            sl_ok = set_position_stoploss_long(sym, sl_price)
            if not sl_ok:
                log(f"[ENTRY] {sym} ⚠️ SL non impostato — chiusura di sicurezza")
                close_unprotected_position(sym, qty)
                continue

            if MEAN_REV_MODE:
                pos_state = get_position(sym) or {}
                pos_state["tp_attempts"] = 1
                pos_state["tp_order_id"] = place_tp_limit_long(sym, qty, pos_state.get("target_price", 0))
                set_position(sym, pos_state)

            notify_telegram(
                f"📈 ENTRY {sym} — {signal_source}\n"
                f"Rank: #{rank_idx} | 24h: {chg24h:+.2f}% | Src: {signal_source}\n"
                f"1h: {signal['chg_1h']:+.2f}% | 4h: {signal['chg_4h']:+.2f}% | RVOL: {signal['rvol']:.2f}\n"
                f"Entry: {entry_px:.4f} | SL: {sl_price:.4f} ({sl_pct:.1f}%)\n"
                f"EMA20: {signal['ema20_4h']:.4f} | RSI: {signal['rsi']:.0f}\n"
                f"R-dist: {actual_r_dist:.4f} | Risk: {risk_usdt:.2f} USDT"
            )
            entered += 1
            time.sleep(0.5)

        log(f"[SCAN] {checked} coin verificate | {entered} ingressi | "
            f"posizioni: {len(open_positions)}")
        if reject_stats_scan:
            top_rejects = sorted(reject_stats_scan.items(), key=lambda x: x[1], reverse=True)[:5]
            reject_msg = ", ".join(f"{k}:{v}" for k, v in top_rejects)
            log(f"[REJECT] LONG top motivi: {reject_msg}")


# ── SHADOW LONG WORKER ─────────────────────────────────────────────────────
def long_shadow_worker() -> None:
    try:
        from shadow_long_monitor import load_state, save_state, scan_once
    except Exception as exc:
        log(f"[SHADOW-LONG] import fallito: {exc}")
        return

    try:
        from shadow_long_breakout_monitor import (
            load_state as load_breakout_state,
            save_state as save_breakout_state,
            scan_once as scan_breakout_once,
        )
    except Exception as exc:
        log(f"[SHADOW-LONG-BREAKOUT] import fallito: {exc}")
        load_breakout_state = save_breakout_state = scan_breakout_once = None

    try:
        from shadow_long_trend_continuation import (
            load_state as load_trend_state,
            save_state as save_trend_state,
            scan_once as scan_trend_once,
        )
    except Exception as exc:
        log(f"[SHADOW-LONG-TREND] import fallito: {exc}")
        load_trend_state = save_trend_state = scan_trend_once = None

    state = load_state()
    breakout_state = load_breakout_state() if load_breakout_state else None
    trend_state = load_trend_state() if load_trend_state else None
    log(f"[SHADOW-LONG] mean-reversion + breakout ATR + trend continuation read-only | interval={LONG_SHADOW_SCAN_INTERVAL_SEC}s")
    while True:
        symbols = []
        try:
            universe = scan_universe(include_open_positions=True, include_blocked=True)
            symbols = [coin["symbol"] for coin in universe]
            if not symbols:
                raise RuntimeError("universo live LONG vuoto; shadow scan saltata")
        except Exception as exc:
            state["last_error"] = str(exc)
            log(f"[SHADOW-LONG] errore universo: {exc}")

        if symbols:
            try:
                scan_once(state, symbols=symbols)
            except Exception as exc:
                state["last_error"] = str(exc)
                log(f"[SHADOW-LONG] errore scan: {exc}")
            finally:
                save_state(state)
        else:
            save_state(state)

        if scan_breakout_once and breakout_state is not None and symbols:
            try:
                scan_breakout_once(breakout_state, symbols=symbols)
            except Exception as exc:
                breakout_state["last_error"] = str(exc)
                log(f"[SHADOW-LONG-BREAKOUT] errore scan: {exc}")
            finally:
                save_breakout_state(breakout_state)
        elif breakout_state is not None and save_breakout_state:
            save_breakout_state(breakout_state)

        if scan_trend_once and trend_state is not None and symbols:
            try:
                scan_trend_once(trend_state, symbols=symbols)
            except Exception as exc:
                trend_state["last_error"] = str(exc)
                log(f"[SHADOW-LONG-TREND] errore scan: {exc}")
            finally:
                save_trend_state(trend_state)
        elif trend_state is not None and save_trend_state:
            save_trend_state(trend_state)
        time.sleep(LONG_SHADOW_SCAN_INTERVAL_SEC)


# ── AVVIO ─────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    run_startup_self_checks()
    equity0 = get_total_equity()
    startup_message = startup_status_message(equity0)
    log("=" * 62)
    for line in startup_message.splitlines():
        log(f"  {line}")
    log("=" * 62)

    notify_telegram(startup_message)

    sync_alerted = False
    while not (recover_open_entries(
            side="Buy", position_idx=LONG_IDX, prefix="PB-L-",
            get=_bybit_signed_get, post=_bybit_signed_post, sleep=time.sleep,
            log=log, notify=notify_telegram) and recover_open_entries(
            side="Buy", position_idx=LONG_IDX, prefix=BREAKOUT_PREFIX,
            get=_bybit_signed_get, post=_bybit_signed_post, sleep=time.sleep,
            log=log, notify=notify_telegram) and sync_positions_from_wallet()):
        if not sync_alerted:
            notify_telegram("🚨 LONG: recupero posizioni fallito; nuovi ingressi bloccati, riprovo.")
            sync_alerted = True
        time.sleep(10)
    _update_btc_filter()

    threading.Thread(target=trailing_worker, daemon=True).start()
    threading.Thread(target=sl_watchdog,     daemon=True).start()
    if ENABLE_LONG_SHADOW_MONITOR:
        threading.Thread(target=long_shadow_worker, daemon=True).start()
    else:
        log("[SHADOW-LONG] disabilitato da ENABLE_LONG_SHADOW_MONITOR=false")

    main_loop()
