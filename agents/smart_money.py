"""
Agent 4: Smart Money
Получает позиции топ-трейдеров с Hyperliquid DEX.
Использует фиксированный список адресов из config.py (KNOWN_HL_TRADERS).
API Hyperliquid публичный — без ключей, реальное время.
"""

import requests
from collections import defaultdict
import sys, os
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import KNOWN_HL_TRADERS

HL_API  = "https://api.hyperliquid.xyz/info"
HEADERS = {"Content-Type": "application/json"}

# Маппинг символов Hyperliquid → Binance USDT формат
SYMBOL_MAP = {
    "BTC":   "BTCUSDT",
    "ETH":   "ETHUSDT",
    "SOL":   "SOLUSDT",
    "BNB":   "BNBUSDT",
    "DOGE":  "DOGEUSDT",
    "XRP":   "XRPUSDT",
    "ADA":   "ADAUSDT",
    "AVAX":  "AVAXUSDT",
    "LINK":  "LINKUSDT",
    "DOT":   "DOTUSDT",
    "MATIC": "MATICUSDT",
    "POL":   "MATICUSDT",  # Matic переименован в POL
    "LTC":   "LTCUSDT",
    "UNI":   "UNIUSDT",
    "ATOM":  "ATOMUSDT",
    "INJ":   "INJUSDT",
}


def get_trader_positions(address):
    """
    Получает открытые фьючерсные позиции одного трейдера.
    Возвращает список позиций или пустой список при ошибке.
    """
    try:
        r = requests.post(
            HL_API,
            json={"type": "clearinghouseState", "user": address},
            headers=HEADERS,
            timeout=10
        )

        if r.status_code != 200:
            return []

        data = r.json()
        positions = []

        for ap in data.get("assetPositions", []):
            pos  = ap.get("position", {})
            coin = pos.get("coin", "")
            szi  = float(pos.get("szi", 0))

            if szi == 0:
                continue

            # Конвертируем в Binance формат
            binance_symbol = SYMBOL_MAP.get(coin)
            if not binance_symbol:
                continue

            entry_px = float(pos.get("entryPx", 0) or 0)
            upnl     = float(pos.get("unrealizedPnl", 0) or 0)

            positions.append({
                "symbol":    binance_symbol,
                "hl_coin":   coin,
                "direction": "LONG" if szi > 0 else "SHORT",
                "size":      abs(szi),
                "entry":     entry_px,
                "upnl":      upnl,
            })

        return positions

    except Exception as e:
        return []


def get_all_positions():
    """
    Получает агрегированные позиции всех трейдеров из KNOWN_HL_TRADERS.

    Возвращает словарь:
    {
        "BTCUSDT": {
            "LONG":    3,
            "SHORT":   1,
            "traders": [{"direction": "LONG", "entry": 69000, "upnl": 1234}]
        },
        ...
    }
    """
    if not KNOWN_HL_TRADERS:
        print("  [SmartMoney] No traders configured in KNOWN_HL_TRADERS")
        return {}

    aggregated = defaultdict(lambda: {"LONG": 0, "SHORT": 0, "traders": []})
    success    = 0

    for addr in KNOWN_HL_TRADERS:
        positions = get_trader_positions(addr)
        if positions:
            success += 1
        for pos in positions:
            sym = pos["symbol"]
            aggregated[sym][pos["direction"]] += 1
            aggregated[sym]["traders"].append({
                "direction": pos["direction"],
                "entry":     pos["entry"],
                "upnl":      pos["upnl"],
            })

    result = dict(aggregated)
    print(f"  [SmartMoney] Got positions from {success}/{len(KNOWN_HL_TRADERS)} traders")

    if result:
        active = {k: v for k, v in result.items() if v["LONG"] + v["SHORT"] > 0}
        print(f"  [SmartMoney] Active symbols: {list(active.keys())}")

    return result


def get_symbol_sentiment(symbol, all_positions):
    """
    Возвращает сентимент топ-трейдеров по конкретной паре.

    consensus:
      STRONG_LONG  — 3+ лонгов, шортов < половины
      STRONG_SHORT — 3+ шортов, лонгов < половины
      SLIGHT_LONG  — небольшой перевес лонгов
      SLIGHT_SHORT — небольшой перевес шортов
      NEUTRAL      — поровну или нет данных
    """
    if symbol not in all_positions:
        return {
            "longs":     0,
            "shorts":    0,
            "consensus": "NEUTRAL",
            "summary":   "Нет данных от топ-трейдеров Hyperliquid",
        }

    data   = all_positions[symbol]
    longs  = data["LONG"]
    shorts = data["SHORT"]
    total  = longs + shorts

    if total == 0:
        consensus = "NEUTRAL"
        summary   = "Нет активных позиций по паре"
    elif longs >= 3 and longs > shorts * 2:
        consensus = "STRONG_LONG"
        summary   = f"Топ-трейдеры: {longs} в лонге, {shorts} в шорте — сильный бычий сигнал"
    elif shorts >= 3 and shorts > longs * 2:
        consensus = "STRONG_SHORT"
        summary   = f"Топ-трейдеры: {shorts} в шорте, {longs} в лонге — сильный медвежий сигнал"
    elif longs > shorts:
        consensus = "SLIGHT_LONG"
        summary   = f"Небольшой перевес лонгов: {longs} vs {shorts}"
    elif shorts > longs:
        consensus = "SLIGHT_SHORT"
        summary   = f"Небольшой перевес шортов: {shorts} vs {longs}"
    else:
        consensus = "NEUTRAL"
        summary   = f"Поровну: {longs} лонг, {shorts} шорт"

    return {
        "longs":     longs,
        "shorts":    shorts,
        "consensus": consensus,
        "summary":   summary,
        "traders":   data.get("traders", [])[:5],
    }


if __name__ == "__main__":
    print(f"Testing Hyperliquid Smart Money...")
    print(f"Traders configured: {len(KNOWN_HL_TRADERS)}")

    positions = get_all_positions()

    if positions:
        print("\nTop positions:")
        for sym, data in list(positions.items())[:10]:
            total = data["LONG"] + data["SHORT"]
            if total > 0:
                print(f"  {sym}: LONG={data['LONG']} SHORT={data['SHORT']}")
    else:
        print("No positions found")
