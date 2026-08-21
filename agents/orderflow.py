"""
Agent: Order Flow
Собирает данные о потоке ордеров для одной пары:
1. Реальные ликвидации с Binance (последние 1000)
2. CVD (Cumulative Volume Delta) из потока сделок
3. Стакан ордеров — детектор absorption уровней

Все данные бесплатные, через Binance Futures REST API.
"""

import requests
import sys, os
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import BINANCE_API_KEY, BINANCE_SECRET

FUTURES_BASE = "https://fapi.binance.com"


def get_liquidations(symbol, limit=100):
    """
    Получает последние принудительные ликвидации по паре.
    Endpoint: GET /fapi/v1/forceOrders

    Возвращает:
    {
        "long_liq_count":  int,   # ликвидировано лонгов
        "short_liq_count": int,   # ликвидировано шортов
        "long_liq_vol":    float, # объём ликвидаций лонгов в USDT
        "short_liq_vol":   float, # объём ликвидаций шортов в USDT
        "total_vol":       float,
        "dominant":        str,   # LONG_LIQD / SHORT_LIQD / NEUTRAL
        "signal":          str,   # интерпретация
        "recent":          list,  # последние 5 ликвидаций
    }
    """
    try:
        r = requests.get(
            f"{FUTURES_BASE}/fapi/v1/forceOrders",
            params={"symbol": symbol, "limit": limit},
            headers={"X-MBX-APIKEY": BINANCE_API_KEY},
            timeout=10
        )

        if r.status_code != 200:
            return _empty_liquidations()

        orders = r.json()

        long_count  = 0
        short_count = 0
        long_vol    = 0.0
        short_vol   = 0.0
        recent      = []

        for o in orders:
            side   = o.get("side", "")
            qty    = float(o.get("origQty", 0))
            price  = float(o.get("price", 0) or o.get("avgPrice", 0))
            vol    = qty * price

            if side == "SELL":   # ликвидация лонга → принудительная продажа
                long_count += 1
                long_vol   += vol
            elif side == "BUY":  # ликвидация шорта → принудительная покупка
                short_count += 1
                short_vol   += vol

            if len(recent) < 5:
                recent.append({
                    "side":  "LONG_LIQ" if side == "SELL" else "SHORT_LIQ",
                    "price": round(price, 4),
                    "vol":   round(vol, 2),
                    "time":  o.get("time", 0),
                })

        total_vol = long_vol + short_vol

        if total_vol == 0:
            dominant = "NEUTRAL"
            signal   = "Ликвидаций нет — рынок спокоен"
        elif long_vol > short_vol * 2:
            dominant = "LONG_LIQD"
            signal   = f"Массовые ликвидации лонгов (${round(long_vol/1000,1)}K) — медвежье давление"
        elif short_vol > long_vol * 2:
            dominant = "SHORT_LIQD"
            signal   = f"Массовые ликвидации шортов (${round(short_vol/1000,1)}K) — бычье давление (сквиз)"
        else:
            dominant = "NEUTRAL"
            signal   = f"Смешанные ликвидации: лонги ${round(long_vol/1000,1)}K, шорты ${round(short_vol/1000,1)}K"

        return {
            "long_liq_count":  long_count,
            "short_liq_count": short_count,
            "long_liq_vol":    round(long_vol, 2),
            "short_liq_vol":   round(short_vol, 2),
            "total_vol":       round(total_vol, 2),
            "dominant":        dominant,
            "signal":          signal,
            "recent":          recent,
        }

    except Exception as e:
        print(f"  [OrderFlow] Liquidations error: {e}")
        return _empty_liquidations()


def _empty_liquidations():
    return {
        "long_liq_count": 0, "short_liq_count": 0,
        "long_liq_vol": 0, "short_liq_vol": 0,
        "total_vol": 0, "dominant": "NEUTRAL",
        "signal": "Нет данных о ликвидациях",
        "recent": [],
    }


def get_cvd(symbol):
    """
    Считает CVD (Cumulative Volume Delta) за последние 15 минут.
    Endpoint: GET /fapi/v1/aggTrades с startTime/endTime

    Вместо лимита по количеству сделок — фиксированное временное окно 15 минут.
    Для BTC limit=1000 покрывал лишь 5-10 секунд. Time-based даёт полные 15 минут.
    Binance max limit для aggTrades = 1000, поэтому используем временной диапазон.

    CVD = сумма (market_buy_vol - market_sell_vol)
    isBuyerMaker=False → market buy (агрессивная покупка)
    isBuyerMaker=True  → market sell (агрессивная продажа)

    Возвращает:
    {
        "cvd":          float,  # текущий CVD
        "cvd_pct":      float,  # CVD как % от общего объёма
        "buy_vol":      float,
        "sell_vol":     float,
        "divergence":   str,    # BULLISH / BEARISH / NONE
        "signal":       str,
        "trade_count":  int,    # количество сделок за 15 минут
    }
    """
    import time as _time
    try:
        end_ms   = int(_time.time() * 1000)
        start_ms = end_ms - (15 * 60 * 1000)   # 15 минут назад

        r = requests.get(
            f"{FUTURES_BASE}/fapi/v1/aggTrades",
            params={"symbol": symbol, "startTime": start_ms, "endTime": end_ms},
            timeout=15
        )

        if r.status_code != 200:
            return _empty_cvd()

        trades = r.json()

        if not trades:
            return _empty_cvd()

        buy_vol  = 0.0
        sell_vol = 0.0

        # Цены первой и последней сделки для детектора дивергенции
        first_price = float(trades[0]["p"])
        last_price  = float(trades[-1]["p"])

        for t in trades:
            qty   = float(t["q"])
            price = float(t["p"])
            vol   = qty * price

            if not t["m"]:   # isBuyerMaker=False → market buy
                buy_vol += vol
            else:            # isBuyerMaker=True → market sell
                sell_vol += vol

        total_vol   = buy_vol + sell_vol
        cvd         = buy_vol - sell_vol
        cvd_pct     = round(cvd / total_vol * 100, 2) if total_vol > 0 else 0
        trade_count = len(trades)

        # Детектор дивергенции
        price_down = last_price < first_price
        price_up   = last_price > first_price
        cvd_up     = cvd > 0
        cvd_down   = cvd < 0

        if price_down and cvd_up:
            divergence = "BULLISH"
            signal     = "Бычья дивергенция CVD: цена падает, покупки растут — вероятен отскок"
        elif price_up and cvd_down:
            divergence = "BEARISH"
            signal     = "Медвежья дивергенция CVD: цена растёт, продажи растут — вероятен разворот"
        elif cvd_up:
            divergence = "NONE"
            signal     = f"CVD положительный (+{cvd_pct}%) — преобладают покупки"
        elif cvd_down:
            divergence = "NONE"
            signal     = f"CVD отрицательный ({cvd_pct}%) — преобладают продажи"
        else:
            divergence = "NONE"
            signal     = "CVD нейтральный — баланс покупок и продаж"

        return {
            "cvd":        round(cvd, 2),
            "cvd_pct":    cvd_pct,
            "buy_vol":    round(buy_vol, 2),
            "sell_vol":   round(sell_vol, 2),
            "divergence": divergence,
            "signal":     signal,
            "price_change_pct": round((last_price - first_price) / first_price * 100, 3),
            "trade_count": trade_count,
        }

    except Exception as e:
        print(f"  [OrderFlow] CVD error: {e}")
        return _empty_cvd()


def _empty_cvd():
    return {
        "cvd": 0, "cvd_pct": 0,
        "buy_vol": 0, "sell_vol": 0,
        "divergence": "NONE",
        "signal": "Нет данных CVD",
        "price_change_pct": 0,
        "trade_count": 0,
    }


def get_orderbook(symbol, depth=100):
    """
    Анализирует стакан ордеров.
    Детектирует крупные absorption уровни.
    Endpoint: GET /fapi/v1/depth

    Возвращает:
    {
        "bid_vol":       float,  # суммарный объём бидов
        "ask_vol":       float,  # суммарный объём асков
        "imbalance_pct": float,  # bid/(bid+ask) * 100
        "imbalance":     str,    # BID_HEAVY / ASK_HEAVY / BALANCED
        "top_bid":       float,  # лучший бид
        "top_ask":       float,  # лучший аск
        "spread_pct":    float,  # спред в %
        "absorption_bid": dict,  # крупный уровень поддержки
        "absorption_ask": dict,  # крупный уровень сопротивления
        "signal":        str,
    }
    """
    try:
        r = requests.get(
            f"{FUTURES_BASE}/fapi/v1/depth",
            params={"symbol": symbol, "limit": depth},
            timeout=10
        )

        if r.status_code != 200:
            return _empty_orderbook()

        data = r.json()
        bids = data.get("bids", [])
        asks = data.get("asks", [])

        if not bids or not asks:
            return _empty_orderbook()

        # Считаем суммарные объёмы
        bid_vol = sum(float(b[1]) for b in bids)
        ask_vol = sum(float(a[1]) for a in asks)
        total   = bid_vol + ask_vol

        imbalance_pct = round(bid_vol / total * 100, 1) if total > 0 else 50

        if imbalance_pct > 65:
            imbalance = "BID_HEAVY"
            signal    = f"Стакан перегружен бидами ({imbalance_pct}%) — покупатели доминируют"
        elif imbalance_pct < 35:
            imbalance = "ASK_HEAVY"
            signal    = f"Стакан перегружен асками ({100-imbalance_pct}%) — продавцы доминируют"
        else:
            imbalance = "BALANCED"
            signal    = f"Стакан сбалансирован ({imbalance_pct}% бид)"

        top_bid = float(bids[0][0])
        top_ask = float(asks[0][0])
        spread  = round((top_ask - top_bid) / top_bid * 100, 4)

        # Ищем крупные уровни (absorption)
        avg_bid_vol = bid_vol / len(bids) if bids else 0
        avg_ask_vol = ask_vol / len(asks) if asks else 0

        absorption_bid = None
        absorption_ask = None

        for price, qty in bids:
            if float(qty) > avg_bid_vol * 3:
                absorption_bid = {
                    "price": float(price),
                    "vol":   round(float(qty), 4),
                    "note":  "Крупный bid — возможная защита уровня"
                }
                break

        for price, qty in asks:
            if float(qty) > avg_ask_vol * 3:
                absorption_ask = {
                    "price": float(price),
                    "vol":   round(float(qty), 4),
                    "note":  "Крупный ask — возможное сопротивление"
                }
                break

        return {
            "bid_vol":        round(bid_vol, 4),
            "ask_vol":        round(ask_vol, 4),
            "imbalance_pct":  imbalance_pct,
            "imbalance":      imbalance,
            "top_bid":        top_bid,
            "top_ask":        top_ask,
            "spread_pct":     spread,
            "absorption_bid": absorption_bid,
            "absorption_ask": absorption_ask,
            "signal":         signal,
        }

    except Exception as e:
        print(f"  [OrderFlow] Orderbook error: {e}")
        return _empty_orderbook()


def _empty_orderbook():
    return {
        "bid_vol": 0, "ask_vol": 0,
        "imbalance_pct": 50, "imbalance": "BALANCED",
        "top_bid": 0, "top_ask": 0,
        "spread_pct": 0,
        "absorption_bid": None, "absorption_ask": None,
        "signal": "Нет данных стакана",
    }


def detect_liquidation_clusters(symbol, current_price, limit=200):
    """
    Группирует последние принудительные ликвидации по ценовым зонам (биннинг).
    Находит TOP-3 кластера по объёму — уровни максимальной концентрации стоп-лоссов.

    Шаг ячейки = 0.5% от текущей цены, чтобы масштаб был адаптивным.
    dominant=LONG_LIQ → зона где сметали лонги (потенциальный магнит для бычьего sweep).
    dominant=SHORT_LIQ → зона где сметали шорты (потенциальный магнит для медвежьего sweep).
    """
    import numpy as np
    from collections import defaultdict

    if not current_price or current_price <= 0:
        return []

    try:
        r = requests.get(
            f"{FUTURES_BASE}/fapi/v1/forceOrders",
            params={"symbol": symbol, "limit": limit},
            headers={"X-MBX-APIKEY": BINANCE_API_KEY},
            timeout=10
        )
        if r.status_code != 200:
            return []

        orders = r.json()
        if not orders:
            return []

        prices = []
        vols   = []
        sides  = []
        for o in orders:
            price = float(o.get("price", 0) or o.get("avgPrice", 0))
            qty   = float(o.get("origQty", 0))
            side  = o.get("side", "")
            if price > 0 and qty > 0:
                prices.append(price)
                vols.append(qty * price)
                sides.append(side)

        if len(prices) < 5:
            return []

        step  = current_price * 0.005   # 0.5% шаг
        min_p = min(prices)
        max_p = max(prices)
        bins  = np.arange(min_p, max_p + step, step)
        if len(bins) < 2:
            return []

        digitized = np.digitize(prices, bins)
        bin_vols  = defaultdict(float)
        bin_sides = defaultdict(list)

        for i, b_idx in enumerate(digitized):
            b_idx = min(b_idx, len(bins) - 1)
            key = bins[b_idx - 1]
            bin_vols[key]  += vols[i]
            bin_sides[key].append(sides[i])

        sorted_clusters = sorted(bin_vols.items(), key=lambda x: x[1], reverse=True)

        clusters = []
        for price_level, vol in sorted_clusters[:3]:
            side_list  = bin_sides[price_level]
            sell_count = side_list.count("SELL")  # ликвидации лонгов
            buy_count  = side_list.count("BUY")   # ликвидации шортов
            dominant   = "LONG_LIQ" if sell_count >= buy_count else "SHORT_LIQ"
            clusters.append({
                "price":       round(float(price_level), 6),
                "volume_usdt": round(vol, 2),
                "dominant":    dominant,
                "type":        "LIQUIDITY_POOL",
            })

        return clusters

    except Exception as e:
        print(f"  [OrderFlow] Liquidation clusters error: {e}")
        return []


def collect(symbol):
    """
    Главная функция — собирает все данные orderflow для пары.
    """
    liq = get_liquidations(symbol)
    cvd = get_cvd(symbol)
    ob  = get_orderbook(symbol)

    # Текущая цена для корректного масштаба ячеек кластеризации
    try:
        r_p = requests.get(
            f"{FUTURES_BASE}/fapi/v1/ticker/price",
            params={"symbol": symbol}, timeout=5
        )
        cur_price = float(r_p.json()["price"]) if r_p.status_code == 200 else 0.0
    except Exception:
        cur_price = 0.0

    clusters = detect_liquidation_clusters(symbol, cur_price) if cur_price > 0 else []

    return {
        "liquidations":         liq,
        "cvd":                  cvd,
        "orderbook":            ob,
        "liquidation_clusters": clusters,
    }


if __name__ == "__main__":
    print("Testing OrderFlow for BTCUSDT...")
    data = collect("BTCUSDT")

    print(f"\nLiquidations: {data['liquidations']['signal']}")
    print(f"CVD:          {data['cvd']['signal']}")
    print(f"Orderbook:    {data['orderbook']['signal']}")

    if data['orderbook']['absorption_bid']:
        print(f"Absorption bid: {data['orderbook']['absorption_bid']}")
    if data['orderbook']['absorption_ask']:
        print(f"Absorption ask: {data['orderbook']['absorption_ask']}")
