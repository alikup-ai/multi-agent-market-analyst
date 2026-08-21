"""
Quick Screener — Claude Haiku
Первый уровень двухуровневого анализа.

Получает сжатый контекст (~300 токенов) и решает:
  proceed=True  → передаём в полный анализ Sonnet
  proceed=False → пропускаем, экономим ~85% стоимости Sonnet

Критерии proceed=True (хотя бы одно):
  - Тренд 1D + 4H совпадают (оба UP или оба DOWN)
  - ADX > 20 хотя бы на 1D или 4H
  - Экстремальный funding → потенциал LIQUIDITY_HUNT
"""

import anthropic
import json
import sys, os
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import ANTHROPIC_API_KEY


def screen(context, macro_filter):
    """
    Быстрый скрининг сетапа через Claude Haiku.

    Returns:
        {"proceed": bool, "potential": "LONG|SHORT|NONE", "reason": str}
    """
    tfa   = context["timeframes"]
    sym   = context["symbol"]
    price = context["current_price"]

    d1  = tfa["1d"]
    h4  = tfa["4h"]
    h1  = tfa["1h"]
    m15 = tfa["15m"]
    f   = context["funding"]
    oi  = context["oi"]
    fg  = macro_filter.get("fear_greed", {})
    na  = macro_filter.get("news_ai", {})

    prompt = f"""Быстрый скрининг: есть ли торговый сетап? Отвечай строго JSON.

{sym} | Цена: {price}

СТРУКТУРА:
  1D:  {d1['structure']:15} ADX: {d1.get('adx', '?')}
  4H:  {h4['structure']:15} ADX: {h4.get('adx', '?')}
  1H:  {h1['structure']:15} ADX: {h1.get('adx', '?')}
  15M: {m15['structure']}

ДЕРИВАТИВЫ:
  Funding: {f['signal']} ({f['current']})
  OI:      {oi['signal']} (change: {oi['change_pct']}%)

МАКРО:
  F&G: {fg.get('value', '?')} ({fg.get('label', '?')})
  Новости: {na.get('sentiment', '?')} score:{int(na.get('score', 0) or 0):+d}

Верни JSON без markdown (reason макс 5 слов):
{{"proceed": true/false, "potential": "LONG|SHORT|NONE", "reason": "кратко"}}

proceed=true если:
- Тренд 1D и 4H совпадают по направлению, ИЛИ
- Funding экстремальный (EXTREME_LONG/EXTREME_SHORT) → LIQUIDITY_HUNT, ИЛИ
- 1D TRENDING + ADX > 20, ИЛИ
- 1D TRENDING_UP + 4H RANGING/CHOPPY → откат в аптренде, лучший R:R (LONG), ИЛИ
- 1D TRENDING_DOWN + 4H RANGING/CHOPPY → коррекция в даунтренде (SHORT), ИЛИ
- 1D + 4H + 1H все TRENDING_DOWN И ADX(4H) > 25 → медвежий тренд, potential=SHORT (ОБЯЗАТЕЛЬНО)

ВАЖНО про CVD при нисходящем тренде:
Если 1D+4H DOWN и CVD кратковременно растёт (отскок) — это НЕ причина для NO_TRADE.
Бычий CVD при нисходящем тренде = коррекционный отскок = лучшая точка для входа в SHORT.
potential=SHORT в этом случае.

proceed=false если:
- 1D + 4H + 1H все CHOPPY, ИЛИ
- Нет никакого направления ни на одном TF, ИЛИ
- F&G экстремальный И новости BEARISH И потенциал=LONG (лонги запрещены при страхе+медвежьем фоне)

ВАЖНО: если F&G экстремальный И новости BEARISH И есть нисходящий тренд → proceed=true, potential=SHORT.
Падающий рынок — это тренд. Шорты в страхе работают."""

    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

    try:
        msg = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=150,
            messages=[{"role": "user", "content": prompt}]
        )

        import re
        raw = msg.content[0].text.strip()
        # Убираем markdown
        if "```" in raw:
            for part in raw.split("```"):
                part = part.strip().lstrip("json").strip()
                if part.startswith("{"):
                    raw = part
                    break
        # Извлекаем JSON
        start = raw.find("{")
        end   = raw.rfind("}") + 1
        if start >= 0 and end > start:
            raw = raw[start:end]
        # Чистим переносы строк внутри строк
        raw = re.sub(r'(?<=["\w])\n\s*(?=[^{}\[\]":,])', " ", raw)
        result = json.loads(raw)
        return result

    except Exception as e:
        # При ошибке — пропускаем (не хотим пропустить сетап)
        print(f"  [Screener] {sym} error: {e} — passing to Sonnet")
        return {"proceed": True, "potential": "UNKNOWN", "reason": "screener error"}
