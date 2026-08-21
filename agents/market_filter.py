"""
Agent 3: Market Filter
Макро фильтр — блокирует торговлю при плохом рыночном контексте.
Проверяет: Fear & Greed (CoinMarketCap), BTC Dominance, ФРС, CryptoPanic.
Fear & Greed кэшируется на 6 часов — индекс обновляется раз в сутки.
"""

import requests
from datetime import datetime, date
import sys, os
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import (FEAR_GREED_FEAR, FEAR_GREED_GREED,
                    FED_DATES_2026, CRYPTOPANIC_API_KEY,
                    COINMARKETCAP_API_KEY)
from agents.news_sentiment import get_sentiment as get_news_ai

# Кэш для текущего цикла
_cache = {
    "fear_greed":       None,
    "fear_greed_time":  None,
    "btc_dominance":    None,
    "news":             None,
    "last_news_fetch":  None,
}

CMC_LABELS = {
    range(0,  26): "Extreme Fear",
    range(26, 47): "Fear",
    range(47, 54): "Neutral",
    range(54, 75): "Greed",
    range(75, 101): "Extreme Greed",
}

def _cmc_label(value):
    for r, label in CMC_LABELS.items():
        if value in r:
            return label
    return "Neutral"


def get_fear_greed():
    """
    Fear & Greed Index от CoinMarketCap.
    Основной источник — совпадает с тем что видят большинство трейдеров.
    Кэшируется на 6 часов (индекс обновляется раз в сутки).
    Fallback на alternative.me при ошибке CMC.
    """
    now = datetime.utcnow()

    # Проверяем кэш
    if _cache["fear_greed"] and _cache["fear_greed_time"]:
        hours = (now - _cache["fear_greed_time"]).seconds / 3600
        if hours < 6:
            fg = _cache["fear_greed"]
            print(f"  [MarketFilter] Fear&Greed: {fg['value']} ({fg['label']}) [cached]")
            return fg

    # Пробуем CoinMarketCap
    try:
        r = requests.get(
            "https://pro-api.coinmarketcap.com/v3/fear-and-greed/latest",
            headers={"X-CMC_PRO_API_KEY": COINMARKETCAP_API_KEY},
            timeout=10
        )
        data = r.json()

        if r.status_code == 200 and "data" in data:
            value = int(data["data"]["value"])
            label = _cmc_label(value)
            fg = {"value": value, "label": label, "source": "CoinMarketCap"}
            _cache["fear_greed"]      = fg
            _cache["fear_greed_time"] = now
            print(f"  [MarketFilter] Fear&Greed: {value} ({label}) [CoinMarketCap]")
            return fg
        else:
            raise Exception(f"CMC error: {data.get('status', {}).get('error_message', 'unknown')}")

    except Exception as e:
        print(f"  [MarketFilter] CMC Fear&Greed error: {e} — trying alternative.me")

    # Fallback: alternative.me
    try:
        r = requests.get(
            "https://api.alternative.me/fng/?limit=1",
            timeout=10
        )
        d = r.json()["data"][0]
        value = int(d["value"])
        label = d["value_classification"]
        fg = {"value": value, "label": label, "source": "alternative.me"}
        _cache["fear_greed"]      = fg
        _cache["fear_greed_time"] = now
        print(f"  [MarketFilter] Fear&Greed: {value} ({label}) [alternative.me fallback]")
        return fg

    except Exception as e2:
        print(f"  [MarketFilter] Both F&G sources failed: {e2} — neutral fallback")
        return {"value": 50, "label": "Neutral", "source": "fallback"}


def get_btc_dominance():
    """
    BTC Dominance и ETH/BTC ratio от CoinGecko.
    Оба показателя из одного запроса — без дополнительных API вызовов.

    ETH/BTC ratio = eth_market_cap_pct / btc_market_cap_pct
    Снижение ratio при росте BTC → альты отстают → осторожно с лонгами на альтах.

    Возвращает: {"btc_dominance": float, "eth_btc_ratio": float}
    """
    try:
        r    = requests.get(
            "https://api.coingecko.com/api/v3/global",
            timeout=10
        )
        data = r.json()
        # Поддерживаем оба варианта структуры ответа
        pcts = data["data"]["market_cap_percentage"] if "data" in data else data["market_cap_percentage"]

        btc_pct = float(pcts.get("btc", 0))
        eth_pct = float(pcts.get("eth", 0))

        eth_btc_ratio = round(eth_pct / btc_pct, 4) if btc_pct > 0 else None

        return {
            "btc_dominance":  round(btc_pct, 2),
            "eth_btc_ratio":  eth_btc_ratio,
        }
    except Exception as e:
        print(f"  [MarketFilter] BTC Dominance error: {e}")
        return {"btc_dominance": None, "eth_btc_ratio": None}


def get_crypto_news():
    """
    CryptoPanic — общий сентимент рынка.
    Кэшируется — вызывается максимум 3 раза в день (лимит 100 запросов/месяц).
    """
    now = datetime.utcnow()

    # Проверяем кэш — обновляем не чаще чем раз в 8 часов
    if _cache["last_news_fetch"]:
        hours_since = (now - _cache["last_news_fetch"]).seconds / 3600
        if hours_since < 8 and _cache["news"] is not None:
            return _cache["news"]

    try:
        r = requests.get(
            "https://cryptopanic.com/api/developer/v2/posts/",
            params={
                "auth_token": CRYPTOPANIC_API_KEY,
                "filter":     "important",
                "kind":       "news",
            },
            timeout=10
        )
        results = r.json().get("results", [])

        negative = []
        for item in results[:20]:
            votes          = item.get("votes", {})
            negative_votes = votes.get("negative", 0)
            panic_votes    = votes.get("disliked", 0)
            if negative_votes > 5 or panic_votes > 3:
                negative.append(item.get("title", ""))

        news_data = {
            "negative_count":  len(negative),
            "negative_titles": negative[:3],
            "raw_count":       len(results),
        }

        _cache["news"]           = news_data
        _cache["last_news_fetch"] = now
        return news_data

    except Exception as e:
        print(f"  [MarketFilter] CryptoPanic error: {e}")
        return {"negative_count": 0, "negative_titles": [], "raw_count": 0}


def check_fed_calendar():
    """Проверяет заседания ФРС на сегодня и завтра"""
    today    = date.today().strftime("%Y-%m-%d")
    tomorrow = date.fromordinal(date.today().toordinal() + 1).strftime("%Y-%m-%d")
    return {
        "today":    today    in FED_DATES_2026,
        "tomorrow": tomorrow in FED_DATES_2026,
    }


def run():
    """
    Главная функция — собирает весь макро контекст
    и принимает решение: торгуем или нет.
    """
    print("  [MarketFilter] Running macro checks...")

    fg       = get_fear_greed()
    dom_data = get_btc_dominance()
    fed      = check_fed_calendar()
    news     = get_crypto_news()
    news_ai  = get_news_ai()

    warnings     = []
    block_reason = None

    # ── БЛОКИРУЮЩИЕ УСЛОВИЯ ────────────────────────────────

    if fg["value"] > FEAR_GREED_GREED:
        block_reason = (
            f"Extreme Greed ({fg['value']}) — рынок перегрет. "
            f"NO TRADE для всех пар."
        )

    elif fed["today"]:
        block_reason = (
            "Заседание ФРС сегодня — высокая макро неопределённость. "
            "NO TRADE для всех пар."
        )

    elif news["negative_count"] >= 3:
        block_reason = (
            f"Массовый негативный фон: {news['negative_count']} важных "
            f"негативных новостей. NO TRADE для всех пар."
        )

    elif news_ai["recommendation"] == "AVOID":
        block_reason = (
            f"AI анализ новостей: AVOID — {news_ai['summary']}"
        )

    # ── ПРЕДУПРЕЖДЕНИЯ (не блокируют) ─────────────────────

    if fed["tomorrow"]:
        warnings.append("⚠️ Заседание ФРС завтра — торгуем осторожно")

    if FEAR_GREED_FEAR <= fg["value"] < 30:
        warnings.append(f"⚠️ Fear & Greed низкий ({fg['value']}) — повышенный риск")

    if 70 < fg["value"] <= FEAR_GREED_GREED:
        warnings.append(f"⚠️ Fear & Greed высокий ({fg['value']}) — рынок перегрет")

    if news["negative_count"] >= 1:
        warnings.append(f"⚠️ {news['negative_count']} негативных новостей в рынке")

    if news_ai["recommendation"] == "CAUTION":
        warnings.append(f"⚠️ AI новости: CAUTION — {news_ai['summary'][:80]}")

    if news_ai.get("risk_events"):
        for ev in news_ai["risk_events"][:2]:
            warnings.append(f"⚠️ Риск: {ev[:80]}")

    # ── РЕЗУЛЬТАТ ─────────────────────────────────────────

    trade_allowed = block_reason is None

    extreme_fear = fg["value"] < FEAR_GREED_FEAR

    if extreme_fear:
        warnings.append(
            f"⚠️ Extreme Fear ({fg['value']}) — торгуем только score 85+"
        )

    result = {
        "trade_allowed":  trade_allowed,
        "reason":         block_reason,
        "fear_greed":     fg,
        "btc_dominance":  dom_data.get("btc_dominance"),
        "eth_btc_ratio":  dom_data.get("eth_btc_ratio"),
        "news":           news,
        "news_ai":        news_ai,
        "fed":            fed,
        "warnings":       warnings,
        "extreme_fear":   extreme_fear,
    }

    if trade_allowed:
        eth_btc_str = f" | ETH/BTC: {dom_data.get('eth_btc_ratio', '?')}" if dom_data.get("eth_btc_ratio") else ""
        print(f"  [MarketFilter] ✅ Trade allowed | "
              f"F&G: {fg['value']} ({fg['label']}) [{fg.get('source','')}] | "
              f"BTC Dom: {dom_data.get('btc_dominance')}%{eth_btc_str}")
    else:
        print(f"  [MarketFilter] 🚫 BLOCKED: {block_reason}")

    return result
