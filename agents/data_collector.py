"""
Agent 1: Data Collector
Собирает все рыночные данные для одной пары.
"""

from binance.client import Client
import pandas as pd
import sys
import os

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import BINANCE_API_KEY, BINANCE_SECRET, TIMEFRAMES, MIN_VOLUME_24H


# ─── КЭШ СВЕЧЕЙ ────────────────────────────────────────────
# TTL в секундах для каждого таймфрейма.
# Свечи обновляются только когда закрывается новая свеча — нет смысла
# скачивать 4H данные каждые 15 минут.
_CANDLE_TTL = {
    "1w":  6 * 24 * 3600,  # 6 дней
    "1d":  23 * 3600,       # 23 часа
    "4h":  3 * 3600 + 30 * 60,   # 3.5 часа
    "1h":  55 * 60,         # 55 минут
    "15m": 0,               # всегда свежие
}
# {(symbol, interval): {"df": DataFrame, "ts": float}}
_candle_cache: dict = {}


def get_candles(client, symbol, interval, limit):
    import time as _time

    ttl   = _CANDLE_TTL.get(interval, 0)
    key   = (symbol, interval)
    entry = _candle_cache.get(key)

    if ttl > 0 and entry and (_time.time() - entry["ts"]) < ttl:
        return entry["df"]   # возвращаем кэшированный DataFrame

    klines = client.futures_klines(symbol=symbol, interval=interval, limit=limit)
    df = pd.DataFrame(klines)[[0,1,2,3,4,5,8]]
    df.columns = ["time","open","high","low","close","volume","trade_count"]
    df["time"] = pd.to_datetime(df["time"], unit="ms")
    for col in ["open","high","low","close","volume","trade_count"]:
        df[col] = df[col].astype(float)

    if ttl > 0:
        _candle_cache[key] = {"df": df, "ts": _time.time()}

    return df


def get_funding(client, symbol):
    rates = [float(f["fundingRate"]) for f in
             client.futures_funding_rate(symbol=symbol, limit=10)]
    return {
        "current":    rates[-1],
        "average_10": sum(rates) / len(rates),
        "history":    rates,
    }


def get_oi(client, symbol):
    current = float(client.futures_open_interest(symbol=symbol)["openInterest"])
    hist_values = []
    try:
        # limit=10 → ~10 часов истории с шагом 1h
        hist    = client.futures_open_interest_hist(symbol=symbol, period="1h", limit=10)
        values  = [float(h["sumOpenInterest"]) for h in hist]
        hist_values = values
        avg     = sum(values) / len(values)
        change  = (current - avg) / avg * 100
        # delta_4h: значение ~4 часа назад — первый элемент из 10h истории
        # values[0] = самое раннее значение (~9-10h назад)
        # values[5] = примерно 4h назад (индекс 5 из 10)
        oi_4h_ago = values[5] if len(values) >= 6 else values[0]
        delta_4h  = (current - oi_4h_ago) / oi_4h_ago * 100 if oi_4h_ago > 0 else 0.0
    except Exception:
        avg      = current
        change   = 0.0
        delta_4h = 0.0

    # OI Velocity — скорость изменения за последние 15 минут.
    # period="5m", limit=4 → 4 снепшота × 5 мин = 20 мин истории.
    # Сравниваем текущий OI со значением ~15 мин назад.
    # Быстрый рост OI при слабой цене = крупный игрок встаёт против движения.
    try:
        hist_5m      = client.futures_open_interest_hist(symbol=symbol, period="5m", limit=4)
        vals_5m      = [float(h["sumOpenInterest"]) for h in hist_5m]
        oi_15m_ago   = vals_5m[0] if vals_5m else current
        velocity_15m = (current - oi_15m_ago) / oi_15m_ago * 100 if oi_15m_ago > 0 else 0.0
    except Exception:
        velocity_15m = 0.0

    return {
        "current":      current,
        "average_10h":  avg,
        "change_pct":   round(change, 2),
        "delta_4h":     round(delta_4h, 2),
        "velocity_15m": round(velocity_15m, 3),
        "hist_values":  hist_values,
    }


def get_poc(client, symbol, hours=4):
    """
    Строит Volume Profile за последние N часов по 1-минутным свечам.
    Каждая свеча: mid-price = (high+low)/2, объём = quoteVolume.
    240 свечей вместо миллионов агрегированных сделок — быстро и точно.
    """
    try:
        limit  = hours * 60          # 4ч = 240 свечей
        klines = client.futures_klines(symbol=symbol, interval="1m", limit=limit)
        if not klines:
            return {"poc": None, "distance_pct": None, "high": None, "low": None}

        prices  = [(float(k[2]) + float(k[3])) / 2 for k in klines]  # (high+low)/2
        volumes = [float(k[7]) for k in klines]                        # quoteVolume

        low  = min(float(k[3]) for k in klines)
        high = max(float(k[2]) for k in klines)
        rng  = high - low
        if rng == 0:
            return {"poc": None, "distance_pct": None, "high": high, "low": low}

        # 50 бинов по диапазону цен
        n_bins = 50
        bin_sz = rng / n_bins
        bins   = [0.0] * n_bins

        for price, vol in zip(prices, volumes):
            idx = min(int((price - low) / bin_sz), n_bins - 1)
            bins[idx] += vol

        poc_idx   = bins.index(max(bins))
        poc_price = round(low + (poc_idx + 0.5) * bin_sz, 6)

        # VAH / VAL — Value Area (70% объёма)
        total_vol  = sum(bins)
        target_vol = total_vol * 0.70
        sorted_idx = sorted(range(n_bins), key=lambda i: bins[i], reverse=True)
        va_indices = set()
        cumvol     = 0.0
        for i in sorted_idx:
            va_indices.add(i)
            cumvol += bins[i]
            if cumvol >= target_vol:
                break
        vah = round(low + (max(va_indices) + 1) * bin_sz, 6)
        val = round(low + min(va_indices) * bin_sz, 6)

        current = float(klines[-1][4])  # close последней свечи
        dist    = round((current - poc_price) / poc_price * 100, 2)

        return {
            "poc":          poc_price,
            "vah":          vah,
            "val":          val,
            "high":         round(high, 6),
            "low":          round(low, 6),
            "distance_pct": dist,
            "hours":        hours,
        }
    except Exception as e:
        print(f"  [POC] {symbol}: {e}")
        return {"poc": None, "distance_pct": None, "high": None, "low": None}


def collect(symbol):
    """Собирает все данные для одной пары. Возвращает dict или None."""
    try:
        client = Client(BINANCE_API_KEY, BINANCE_SECRET)

        # ── Проверка ликвидности (24h объём) ─────────────────
        try:
            ticker     = client.futures_ticker(symbol=symbol)
            volume_24h = float(ticker["quoteVolume"])
            if volume_24h < MIN_VOLUME_24H:
                print(f"  [DataCollector] {symbol}: объём ${volume_24h/1e6:.1f}M "
                      f"< ${MIN_VOLUME_24H/1e6:.0f}M — SKIP (низкая ликвидность)")
                return None
        except Exception:
            pass  # при ошибке не блокируем — продолжаем анализ

        candles = {tf: get_candles(client, symbol, tf, limit)
                   for tf, limit in TIMEFRAMES.items()}
        funding = get_funding(client, symbol)
        oi      = get_oi(client, symbol)
        poc     = get_poc(client, symbol, hours=4)

        return {
            "symbol":        symbol,
            "current_price": candles["15m"]["close"].iloc[-1],
            "candles":       candles,
            "funding":       funding,
            "oi":            oi,
            "poc":           poc,
        }
    except Exception as e:
        print(f"  [DataCollector] ERROR {symbol}: {e}")
        return None
