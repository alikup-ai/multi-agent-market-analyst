"""
Market Monitor — Event-Driven Trigger
Мониторит рынок с минутной/квазиминутной логикой для всех символов.

Триггерит внеплановый анализ при:
  - Движение цены > 1.5% за 15 мин  → потенциальный BREAKOUT
  - |Funding| >= 0.05%              → потенциальный LIQUIDITY_HUNT
  - Технический setup без price spike:
      * breakout retest
      * reclaim / liquidity sweep
      * подход к support/resistance у края range / pullback

Flash Crash Protection:
  - Если цена прошла > 3% за 5 мин — это ликвидационный каскад.
  - Вход замораживается на 15 мин для этого символа.

API оптимизация:
  - futures_mark_price() — один запрос возвращает цену И funding для всех пар.
  - Заменяет N отдельных запросов funding (было: 1 запрос/символ → N*2 запросов).

Cooldown 30 минут на символ — не триггерится повторно.
"""

import time as time_module
from binance.client import Client
import sys, os
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import (
    BINANCE_API_KEY, BINANCE_SECRET, SYMBOLS, TIMEFRAMES,
    TECHNICAL_TRIGGERS_ENABLED, TECH_TRIGGER_LEVEL_DIST_PCT
)
from agents.data_collector import get_candles
from agents.context_analyzer import analyze_timeframe, calculate_asian_range

PRICE_TRIGGER_PCT    = 1.5      # % движение за 15 мин → BREAKOUT триггер
FUNDING_EXTREME      = 0.0005   # 0.05% → LIQUIDITY_HUNT триггер
COOLDOWN_SEC         = 30 * 60  # 30 мин cooldown на символ
HISTORY_WINDOW_SEC   = 16 * 60  # храним 16 мин истории цен
FLASH_CRASH_PCT      = 3.0      # % за 5 мин → ликвидационный каскад, не входим
FLASH_CRASH_WINDOW   = 5 * 60   # окно детекции flash crash (5 мин)
FLASH_CRASH_COOLDOWN = 15 * 60  # заморозка символа после flash crash (15 мин)

# {symbol: [(timestamp, price), ...]}
_price_history: dict = {}

# {symbol: last_trigger_timestamp}
_last_trigger: dict = {}

# {symbol: frozen_until_timestamp}
_flash_crash_until: dict = {}


def _dist_pct(a, b):
    try:
        a = float(a)
        b = float(b)
        if b == 0:
            return 999.0
        return abs(a - b) / abs(b) * 100.0
    except Exception:
        return 999.0


def _build_technical_snapshot(client, symbol, current_price):
    """
    Лёгкий тех-снимок для минутных триггеров.
    Использует кеш свечей из data_collector, чтобы не тянуть лишнее.
    """
    try:
        candles = {
            tf: get_candles(client, symbol, tf, TIMEFRAMES[tf])
            for tf in ("15m", "1h", "4h", "1d")
        }
        tfa = {tf: analyze_timeframe(df, tf) for tf, df in candles.items()}
        return {
            "price": float(current_price),
            "timeframes": tfa,
            "asian_range": calculate_asian_range(candles["1h"]),
        }
    except Exception as e:
        print(f"  [MarketMonitor] snapshot error {symbol}: {e}")
        return None


def _detect_technical_trigger(snapshot):
    """
    Ищет минутные технические сетапы:
    - breakout retest
    - reclaim / sweep
    - range edge / trend pullback near level
    """
    if not snapshot:
        return None

    price = float(snapshot.get("price") or 0)
    tfa = snapshot.get("timeframes", {}) or {}
    if not tfa:
        return None

    d1 = (tfa.get("1d") or {}).get("structure", "")
    h4 = (tfa.get("4h") or {}).get("structure", "")
    h1 = tfa.get("1h") or {}
    m15 = tfa.get("15m") or {}

    h1_sup = ((h1.get("key_levels") or {}).get("support") or [None])[0]
    h1_res = ((h1.get("key_levels") or {}).get("resistance") or [None])[0]
    dist_sup = _dist_pct(price, h1_sup) if h1_sup else 999.0
    dist_res = _dist_pct(price, h1_res) if h1_res else 999.0

    br15 = m15.get("breakout_retest", {}) or {}
    br1h = h1.get("breakout_retest", {}) or {}
    rc15 = m15.get("reclaim", {}) or {}
    rc1h = h1.get("reclaim", {}) or {}
    ps15 = m15.get("price_stalling", {}) or {}

    bullish_regime = d1 == "TRENDING_UP" or h4 == "TRENDING_UP"
    bearish_regime = d1 == "TRENDING_DOWN" or h4 == "TRENDING_DOWN"
    ranging_regime = any(x in ("CHOPPY", "RANGING") for x in (d1, h4, h1.get("structure", "")))

    # 1) Breakout retest
    if (br15.get("bullish") or br1h.get("bullish")) and bullish_regime:
        return {
            "trigger": "TECH_BREAKOUT_RETEST",
            "direction": "UP",
            "detail": "Bullish breakout retest near reclaimed level",
        }
    if (br15.get("bearish") or br1h.get("bearish")) and bearish_regime:
        return {
            "trigger": "TECH_BREAKOUT_RETEST",
            "direction": "DOWN",
            "detail": "Bearish breakout retest near reclaimed level",
        }

    # 2) Reclaim / liquidity sweep
    if (rc15.get("bullish") or rc1h.get("bullish")) and not bearish_regime:
        return {
            "trigger": "TECH_RECLAIM",
            "direction": "UP",
            "detail": "Bullish reclaim / sweep detected",
        }
    if (rc15.get("bearish") or rc1h.get("bearish")) and not bullish_regime:
        return {
            "trigger": "TECH_RECLAIM",
            "direction": "DOWN",
            "detail": "Bearish reclaim / sweep detected",
        }

    # 3) Edge of range / trend pullback
    if dist_sup <= TECH_TRIGGER_LEVEL_DIST_PCT:
        if bullish_regime or ranging_regime:
            tail = " + stalling" if ps15.get("detected") and str(ps15.get("position", "")) == "LOW" else ""
            return {
                "trigger": "TECH_RANGE_EDGE",
                "direction": "UP",
                "change_pct": 0.0,
                "detail": f"Near support {dist_sup:.2f}%{tail}",
            }
    if dist_res <= TECH_TRIGGER_LEVEL_DIST_PCT:
        if bearish_regime or ranging_regime:
            tail = " + stalling" if ps15.get("detected") and str(ps15.get("position", "")) == "HIGH" else ""
            return {
                "trigger": "TECH_RANGE_EDGE",
                "direction": "DOWN",
                "change_pct": 0.0,
                "detail": f"Near resistance {dist_res:.2f}%{tail}",
            }

    return None


def _fetch_all_mark_prices():
    """
    Один batch-запрос: futures_mark_price() без аргументов возвращает
    markPrice + lastFundingRate для ВСЕХ пар одновременно.
    Экономит N-1 запросов по сравнению с поштучным fetch_funding().
    При таймауте делает одну повторную попытку.
    """
    for attempt in range(2):
        try:
            client = Client(BINANCE_API_KEY, BINANCE_SECRET,
                            requests_params={"timeout": 20})
            marks  = client.futures_mark_price()
            return {
                m["symbol"]: {
                    "price":   float(m["markPrice"]),
                    "funding": float(m["lastFundingRate"]),
                }
                for m in marks
            }
        except Exception as e:
            if attempt == 0:
                print(f"  [MarketMonitor] Mark price timeout, retrying...")
            else:
                print(f"  [MarketMonitor] Mark price fetch error: {e}")
    return {}


def _is_flash_crash(symbol, now, price):
    """
    Возвращает True если цена прошла > FLASH_CRASH_PCT% за последние 5 минут.
    Признак ликвидационного каскада — входить сразу опасно.
    """
    hist      = _price_history.get(symbol, [])
    entries5m = [(ts, p) for ts, p in hist
                 if FLASH_CRASH_WINDOW - 30 <= now - ts <= FLASH_CRASH_WINDOW + 30]
    if not entries5m:
        return False
    old_price  = entries5m[0][1]
    change_pct = abs(price - old_price) / old_price * 100
    return change_pct >= FLASH_CRASH_PCT


def check_triggers(symbols=None):
    """
    Проверяет триггеры для всех символов.
    Один API вызов покрывает и цену, и funding.

    Returns:
        list of {
            "symbol":  str,
            "trigger": "PRICE_MOVE" | "EXTREME_FUNDING" | "TECH_*",
            "detail":  str,
        }
    """
    if symbols is None:
        symbols = SYMBOLS

    now      = time_module.time()
    mark_map = _fetch_all_mark_prices()
    fired    = []

    try:
        client = Client(BINANCE_API_KEY, BINANCE_SECRET, requests_params={"timeout": 20})
    except Exception as e:
        print(f"  [MarketMonitor] client init error: {e}")
        client = None

    for symbol in symbols:
        data = mark_map.get(symbol)
        if data is None:
            continue

        price   = data["price"]
        funding = data["funding"]

        # ── Flash Crash — заморозка ────────────────────────────
        if now < _flash_crash_until.get(symbol, 0):
            remaining = int((_flash_crash_until[symbol] - now) / 60)
            # молча пропускаем (уже напечатали при заморозке)
            continue

        # ── Cooldown ───────────────────────────────────────────
        if now - _last_trigger.get(symbol, 0) < COOLDOWN_SEC:
            continue

        # ── Обновляем историю цен ──────────────────────────────
        hist = _price_history.setdefault(symbol, [])
        hist.append((now, price))
        _price_history[symbol] = [
            (ts, p) for ts, p in hist if now - ts <= HISTORY_WINDOW_SEC
        ]

        # ── Flash Crash Detection ──────────────────────────────
        if _is_flash_crash(symbol, now, price):
            _flash_crash_until[symbol] = now + FLASH_CRASH_COOLDOWN
            print(f"  [MarketMonitor] ⚡ {symbol} FLASH CRASH "
                  f"(>{FLASH_CRASH_PCT}% за 5 мин) — вход заморожен на 15 мин")
            continue

        # ── ТРИГГЕР 1: Движение цены > 1.5% за 15 мин ─────────
        old_entries = [(ts, p) for ts, p in _price_history[symbol]
                       if now - ts >= 14 * 60]

        if old_entries:
            old_price  = old_entries[0][1]
            change_pct = (price - old_price) / old_price * 100

            if abs(change_pct) >= PRICE_TRIGGER_PCT:
                direction = "UP" if change_pct > 0 else "DOWN"
                fired.append({
                    "symbol":  symbol,
                    "trigger": "PRICE_MOVE",
                    "direction": direction,
                    "change_pct": round(float(abs(change_pct)), 3),
                    "detail":  (f"Цена {direction} {abs(change_pct):.1f}% за 15 мин "
                                f"({old_price:.4f} -> {price:.4f})"),
                })
                _last_trigger[symbol] = now
                continue  # не проверяем funding если уже триггернули

        # ── ТРИГГЕР 2: Extreme Funding ─────────────────────────
        # Funding уже получен из mark_price — дополнительный запрос не нужен
        if abs(funding) >= FUNDING_EXTREME:
            direction = "LONG-heavy" if funding > 0 else "SHORT-heavy"
            fired.append({
                "symbol":  symbol,
                "trigger": "EXTREME_FUNDING",
                "detail":  (f"Funding {funding*100:.4f}% ({direction}) "
                            f"— потенциал LIQUIDITY_HUNT"),
            })
            _last_trigger[symbol] = now
            continue

        # ── TRIGGER 3: technical setup on minute scan ─────────────────────
        if TECHNICAL_TRIGGERS_ENABLED and client is not None:
            snapshot = _build_technical_snapshot(client, symbol, price)
            tech = _detect_technical_trigger(snapshot)
            if tech:
                fired.append({
                    "symbol": symbol,
                    "trigger": tech["trigger"],
                    "direction": tech.get("direction"),
                    "change_pct": round(float(tech.get("change_pct", 0.0) or 0.0), 3),
                    "detail": tech.get("detail", "technical setup"),
                })
                _last_trigger[symbol] = now

    return fired


def status_line(symbols=None):
    """Возвращает строку с текущим состоянием мониторинга."""
    if symbols is None:
        symbols = SYMBOLS
    now = time_module.time()
    cooldown_count    = sum(1 for s in symbols if now - _last_trigger.get(s, 0) < COOLDOWN_SEC)
    flash_crash_count = sum(1 for s in symbols if now < _flash_crash_until.get(s, 0))
    parts = [f"cooldown: {cooldown_count}/{len(symbols)}"]
    if flash_crash_count:
        parts.append(f"flash_crash: {flash_crash_count}")
    return " | ".join(parts)
