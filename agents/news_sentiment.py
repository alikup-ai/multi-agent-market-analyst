"""
Agent: News Sentiment Analyzer
Парсит RSS крупнейших крипто-изданий за последние 4 часа.
Анализирует заголовки через Claude Haiku — быстро и дёшево.
Кэш 2 часа (новости меняются медленно).
"""

import feedparser
import anthropic
import json
import calendar
from datetime import datetime, timezone, timedelta
import sys, os
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import ANTHROPIC_API_KEY

RSS_FEEDS = [
    ("CoinDesk",      "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("CoinTelegraph", "https://cointelegraph.com/rss"),
    ("Decrypt",       "https://decrypt.co/feed"),
    ("TheBlock",      "https://www.theblock.co/rss.xml"),
]

_cache = {"result": None, "time": None}
CACHE_HOURS = 2


def _fetch_headlines(hours=4):
    """Собирает заголовки из RSS за последние N часов"""
    cutoff    = datetime.now(timezone.utc) - timedelta(hours=hours)
    headlines = []

    for name, url in RSS_FEEDS:
        try:
            feed = feedparser.parse(url)
            for entry in feed.entries[:25]:
                pub = None
                if hasattr(entry, "published_parsed") and entry.published_parsed:
                    # calendar.timegm корректно трактует struct_time как UTC
                    pub = datetime.fromtimestamp(
                        calendar.timegm(entry.published_parsed), tz=timezone.utc
                    )
                # Пропускаем старые новости
                if pub and pub < cutoff:
                    continue
                title = getattr(entry, "title", "").strip()
                if title:
                    headlines.append(f"[{name}] {title}")
        except Exception as e:
            print(f"  [NewsSentiment] {name} RSS error: {e}")

    return headlines


def _analyze(headlines):
    """Анализирует заголовки через Claude Haiku"""
    if not headlines:
        return {
            "sentiment":      "NEUTRAL",
            "score":          0,
            "summary":        "Нет свежих новостей за последние 4 часа",
            "risk_events":    [],
            "recommendation": "PROCEED",
            "count":          0,
        }

    headlines_text = "\n".join(headlines[:30])  # берём максимум 30
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

    prompt = f"""Ты аналитик крипторынка. Проанализируй заголовки новостей и оцени новостной фон для торговли крипто-фьючерсами.

ЗАГОЛОВКИ (последние 4 часа):
{headlines_text}

ВАЖНО: верни ТОЛЬКО валидный JSON одной строкой. Все строковые значения — без переносов строк.

{{"sentiment":"BULLISH|BEARISH|NEUTRAL","score":<-10..+10>,"summary":"1-2 предложения без переносов","risk_events":["событие если есть"],"recommendation":"PROCEED|CAUTION|AVOID"}}

PROCEED=торгуем нормально, CAUTION=осторожно, AVOID=не торгуем (взлом биржи, крах)"""

    msg = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=500,
        messages=[{"role": "user", "content": prompt}]
    )

    try:
        import re
        raw = msg.content[0].text.strip()

        # Убираем markdown-блоки
        if "```" in raw:
            parts = raw.split("```")
            for part in parts:
                part = part.strip()
                if part.startswith("json"):
                    part = part[4:].strip()
                if part.startswith("{"):
                    raw = part
                    break

        # Извлекаем JSON между первой { и последней }
        start = raw.find("{")
        end   = raw.rfind("}") + 1
        if start >= 0 and end > start:
            raw = raw[start:end]

        # Заменяем переносы строк внутри строковых значений на пробел
        raw = re.sub(r'(?<=["\w])\n\s*(?=[^{}\[\]":,])', " ", raw)

        result = json.loads(raw)
        result["count"] = len(headlines)
        return result
    except Exception as e:
        print(f"  [NewsSentiment] Parse error: {e} | raw: {msg.content[0].text[:300]}")
        return {
            "sentiment":      "NEUTRAL",
            "score":          0,
            "summary":        "Ошибка анализа новостей",
            "risk_events":    [],
            "recommendation": "PROCEED",
            "count":          len(headlines),
        }


def get_sentiment():
    """Главная функция. Возвращает результат с кэшем 2 часа."""
    now = datetime.now(timezone.utc)

    if _cache["result"] and _cache["time"]:
        age_min = (now - _cache["time"]).seconds // 60
        if age_min < CACHE_HOURS * 60:
            r = _cache["result"]
            print(f"  [NewsSentiment] Cache ({age_min}min): "
                  f"{r['sentiment']} score:{r['score']}")
            return r

    print("  [NewsSentiment] Fetching RSS feeds...")
    headlines = _fetch_headlines(hours=4)
    print(f"  [NewsSentiment] {len(headlines)} headlines -> analyzing...")

    result = _analyze(headlines)
    _cache["result"] = result
    _cache["time"]   = now

    print(f"  [NewsSentiment] {result['sentiment']} score:{result['score']} "
          f"[{result['recommendation']}] — {result['summary'][:70]}")
    return result
