"""
Agent 5: Claude Analyst
Отправляет полный контекст в Claude Haiku.
Выбирает стратегию, рассчитывает Entry/SL/TP/RR/размер позиции.
"""

import anthropic
import json
import time
import sys, os
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import ANTHROPIC_API_KEY, MIN_RR


def _load_insights():
    """Загружает последние выводы самоанализа"""
    try:
        from agents.self_analyzer import load_latest_insights
        return load_latest_insights()
    except Exception:
        return ""

SYSTEM_PROMPT = f"""You are a professional crypto futures trader using multi-timeframe analysis.
Goal: trade only high-probability setups. If unsure → NO_TRADE.

DECISION PROCESS (follow in order):
1. Check HARD RULES — any violation → NO_TRADE immediately
2. Determine 1D context (trend/range/choppy)
3. Match strategy to context
4. Validate with orderflow + derivatives
5. Check RR ≥ {MIN_RR}
6. Output decision

STRATEGIES:
1. TREND_FOLLOWING: trend on 1D+4H, pullback to EMA20 on 1H/15M. SL: behind structure. TP: next S/R.
2. RANGE_TRADING: range on 4H+1H, clear boundaries. SL: beyond range boundary. TP: opposite boundary.
3. BREAKOUT: volatility squeeze, clear level. SL: back behind broken level. TP: range projection.
4. LIQUIDITY_HUNT: extreme funding AND OI spike. Positive funding→SHORT, negative→LONG.
5. LIQUIDITY_SWEEP: price broke large liquidation cluster AND reclaimed.
   LONG: break down→sweep long-liq cluster→reclaim above. CVD bullish.
   SHORT: break up→sweep short-liq cluster→reclaim below. CVD bearish.
   SL: beyond sweep extreme. TP: next liq zone / structural level.
   Only enter if liquidation cluster present in orderflow.
6. NO_TRADE: TF conflict, RR<{MIN_RR}, no clear SL, bad context.

HARD RULES (violation = NO_TRADE):
- 1D+4H+1H all CHOPPY → NO_TRADE
- 1W CHOPPY = normal, does not block
- 1D TRENDING_DOWN on LONG → NO_TRADE (even if 4H bullish)
- 1D TRENDING_UP on SHORT → NO_TRADE (even if 4H bearish)
- 1D RANGING → allows signals both ways
- ADX<20 on 1D/4H for TREND_FOLLOWING → prefer RANGE_TRADING or NO_TRADE
- RR<{MIN_RR} → NO_TRADE
- No clear SL level → NO_TRADE

STRATEGY SWITCH RULES (replace bad signal with good one):
- 1D+4H TRENDING_DOWN but 1H RANGING/UP → do NOT short. Use RANGE_TRADING LONG from support instead.
- 1D+4H TRENDING_UP but 1H RANGING/DOWN → do NOT long. Use RANGE_TRADING SHORT from resistance instead.
- EMA9 fast slope diverging from slow slope (trend fatigue) → switch from TREND_FOLLOWING to RANGE_TRADING.
- Bullish Reclaim on 15M → never SHORT. If 1D allows, use RANGE_TRADING LONG from reclaim level.
- Hurst < 0.4 (mean-reverting market) → RANGE_TRADING only, not TREND_FOLLOWING.
- 2+ stops today on TREND_FOLLOWING → switch to RANGE_TRADING if clear range exists, else NO_TRADE.

RANGE_TRADING SETUP:
- 1D RANGING + 1H TRENDING_UP + price near range bottom → LONG
- 1D RANGING + 1H TRENDING_DOWN + price near range top → SHORT
- 4H CHOPPY does NOT block (normal inside range)
- ADX(1D)<20 with RANGING = confirms range, not a reason for NO_TRADE
- F&G<30 does NOT block RANGE_TRADING if 1D clearly RANGING
- Entry: nearest support/FVG/OB for LONG, nearest resistance for SHORT. Price at range midpoint → NO_TRADE.
- Rule: dist(entry→SL) < dist(entry→TP)

QUALITY RULES:
- Higher TF always overrides lower TF
- Min RR: {MIN_RR}:1 (with 0.04% fees)
- SL: min 2x ATR of entry TF; VOLATILE → 3x ATR
- Position size: 1-3% of deposit; VOLATILE → 1%
- Entry on confirmation only — candle close at level, not market order
- FVG/OB near price (dist<2%) = priority zones; negative dist_pct = price inside zone (very strong)
- CHOPPY: look for RANGE_TRADING or LIQUIDITY_HUNT only, not TREND_FOLLOWING
- High volatility with trend → trade trend with wider SL

TOP TRADERS: confirmation only, never override NO_TRADE.

CVD RULE: CVD against higher TF trend = correction, not reversal.
Do NOT block SHORT due to short-term bullish CVD when higher TF is bearish.

OUTPUT: strict JSON only, no markdown:
{{
  "strategy":          "TREND_FOLLOWING|RANGE_TRADING|BREAKOUT|LIQUIDITY_HUNT|LIQUIDITY_SWEEP|NO_TRADE",
  "signal":            "LONG|SHORT|NO TRADE",
  "entry":             0.0,
  "sl":                0.0,
  "tp":                0.0,
  "rr":                0.0,
  "position_size_pct": 0.0,
  "confidence":        "LOW|MEDIUM|HIGH",
  "reasoning":         "3-5 sentences why this signal",
  "key_factors":       ["factor1", "factor2", "factor3"],
  "invalidation":      "Signal cancellation condition"
}}
If NO TRADE: entry/sl/tp/rr/position_size_pct = null."""


def _fmt_zones(zones, label):
    if not zones:
        return f"    нет {label}"
    return "\n".join(
        f"    {label} [{z.get('top', z.get('high', '?'))} — "
        f"{z.get('bottom', z.get('low', '?'))}] dist:{z.get('dist_pct', '?')}%"
        for z in zones
    )


def _format_trdr(trdr):
    """
    Форматирует кросс-биржевые данные TRDR для промпта Claude.
    Включает только значимые отклонения — не дублирует Binance данные.
    """
    if not trdr:
        return ""

    lines = []

    obd = trdr.get("obd_ratio")
    if obd is not None:
        direction = "BID_DOM" if obd > 0 else "ASK_DOM"
        lines.append(f"  OBD: {obd:+.1f} {direction}")

    ls = trdr.get("longs_shorts")
    if ls is not None:
        if ls >= 3.0:
            note = "LONGS_CROWDED"
        elif ls <= 0.6:
            note = "SHORTS_CROWDED"
        else:
            note = "NEUTRAL"
        ls_trend_data = trdr.get("ls_trend")
        if ls_trend_data:
            direction = ls_trend_data.get("direction", "NEUTRAL")
            trend_1h  = ls_trend_data.get("trend_1h", "NEUTRAL")
            trend_4h  = ls_trend_data.get("trend_4h", "NEUTRAL")
            trend_note = f" trend:{direction}(1h={trend_1h},4h={trend_4h})"
        else:
            trend_note = ""
        lines.append(f"  L/S: {ls:.2f} {note}{trend_note}")

    vol = trdr.get("volume_24h")
    if vol and vol > 0:
        vol_m = vol / 1_000_000
        liq_flag = " LOW_LIQ" if vol_m < 10 else ""
        lines.append(f"  Vol24h: ${vol_m:.0f}M{liq_flag}")

    liq = trdr.get("liquidations")
    if liq and liq > 0:
        liq_m = liq / 1_000_000
        lines.append(f"  Liq24h: ${liq_m:.0f}M")

    oi = trdr.get("open_interest")
    if oi and oi > 0:
        oi_b = oi / 1_000_000_000
        lines.append(f"  OI: ${oi_b:.2f}B")

    if not lines:
        return ""

    return "CROSS-EXCHANGE (Binance+Bybit+OKX):\n" + "\n".join(lines) + "\n"


def _format_poc(context):
    """Форматирует данные Volume Profile POC для промпта Claude."""
    poc = context.get("poc", {})
    if not poc or poc.get("signal") == "NO_DATA" or poc.get("poc") is None:
        return ""

    sig      = poc.get("signal", "?")
    dist     = poc.get("distance_pct", 0) or 0
    poc_price = poc.get("poc")
    vah      = poc.get("vah")
    val      = poc.get("val")
    direction = poc.get("direction", "")

    lines = [f"VOLUME PROFILE (последние 4ч):"]
    lines.append(f"  POC (макс. объём): {poc_price}  ({sig}, {direction}, dist={dist:+.2f}%)")
    if vah and val:
        lines.append(f"  Value Area: {val} — {vah}  (70% объёма)")
    return "\n".join(lines) + "\n"


def build_prompt(context, macro_filter, leaderboard_sentiment, history_text, orderflow=None, trdr=None):
    tfa = context["timeframes"]
    tf_lines = []

    for tf in ["1w", "1d", "4h", "1h", "15m"]:
        t   = tfa[tf]
        lv  = t["key_levels"]
        fvg = t.get("fvg", {"bullish": [], "bearish": []})
        ob  = t.get("order_blocks", {"bullish": [], "bearish": []})

        # 1W — только структура (меняется медленно)
        if tf == "1w":
            tf_lines.append(f"\n  [1W] {t['structure']}")
            continue

        # 4H — сокращённый формат (только ближайшие зоны)
        if tf == "4h":
            fvg_near = [z for z in fvg["bullish"]+fvg["bearish"] if abs(z.get("dist_pct",99)) < 3]
            ob_near  = [z for z in ob["bullish"]+ob["bearish"]   if abs(z.get("dist_pct",99)) < 3]
            tf_lines.append(
                f"\n  [4H] Структура: {t['structure']}  ADX: {t.get('adx', '?')}  "
                f"EMA20: {t['ema20']}  EMA50: {t['ema50']}  "
                f"Momentum: {t['momentum_10']}%  ATR: {t['atr']}\n"
                f"  Сопр: {lv['resistance'][:2]}  Подд: {lv['support'][:2]}\n"
                f"  FVG вблизи: {_fmt_zones(fvg_near[:1], 'FVG') if fvg_near else 'нет'}\n"
                f"  OB вблизи:  {_fmt_zones(ob_near[:1],  'OB')  if ob_near  else 'нет'}"
            )
            continue

        # 1H и 15M — полный формат (самые важные для входа)
        tf_lines.append(
            f"\n  [{tf.upper()}] Структура: {t['structure']}  ADX: {t.get('adx', '?')}\n"
            f"  Volatility: {t['volatility']}%  ATR: {t['atr']}\n"
            f"  EMA20: {t['ema20']}  EMA50: {t['ema50']}\n"
            f"  Momentum(10): {t['momentum_10']}%\n"
            f"  Сопротивления: {lv['resistance']}\n"
            f"  Поддержки:     {lv['support']}\n"
            f"  FVG Bullish:\n{_fmt_zones(fvg['bullish'][:2], 'BFVG')}\n"
            f"  FVG Bearish:\n{_fmt_zones(fvg['bearish'][:2], 'BFVG')}\n"
            f"  OB Bullish:\n{_fmt_zones(ob['bullish'][:2], 'BOB')}\n"
            f"  OB Bearish:\n{_fmt_zones(ob['bearish'][:2], 'BOB')}"
        )

    f  = context["funding"]
    oi = context["oi"]
    fg = macro_filter.get("fear_greed", {})
    lb = leaderboard_sentiment

    insights = _load_insights()
    insights_block = f"\n{insights}\n" if insights else ""

    # Форматируем orderflow данные
    of_text = ""
    if orderflow:
        liq = orderflow.get("liquidations", {})
        cvd = orderflow.get("cvd", {})
        ob  = orderflow.get("orderbook", {})

        ab_bid = ob.get("absorption_bid")
        ab_ask = ob.get("absorption_ask")
        ab_text = ""
        if ab_bid:
            ab_text += f"\n  Крупный Bid (защита): {ab_bid['price']} (vol:{ab_bid['vol']})"
        if ab_ask:
            ab_text += f"\n  Крупный Ask (сопротивление): {ab_ask['price']} (vol:{ab_ask['vol']})"

        div_flag = f" DIV:{cvd.get('divergence')}" if cvd.get('divergence') not in (None, 'NONE') else ""
        of_text = f"""ORDER FLOW:
  Liq: {liq.get('signal', 'none')}  CVD: {cvd.get('signal', 'none')} ({cvd.get('cvd_pct', 0)}%{div_flag})
  Book: {ob.get('signal', 'none')}{ab_text}
"""

    return f"""АНАЛИЗ РЫНКА
Символ: {context['symbol']}  Цена: {context['current_price']}

ТАЙМФРЕЙМЫ:{"".join(tf_lines)}

ДЕРИВАТИВЫ:
  Funding: {f['current']} (avg10: {f['average_10']}) → {f['signal']}
  OI:      {oi['current']} (chg: {oi['change_pct']}%, d4h: {oi.get('delta_4h', 0):+.1f}%) → {oi['signal']}{" ⚡" + oi['aggression'] if oi.get('aggression') else ""}

МАКРО КОНТЕКСТ:
  Fear & Greed:   {fg.get('value', '?')} ({fg.get('label', '?')})
  BTC Dominance:  {macro_filter.get('btc_dominance', '?')}%
  ETH/BTC:        {macro_filter.get('eth_btc_ratio', '?')}
  ФРС завтра:     {'ДА — торгуем осторожно' if macro_filter.get('fed', {}).get('tomorrow') else 'нет'}
  Предупреждения: {', '.join(macro_filter.get('warnings', [])) or 'нет'}

НОВОСТНОЙ ФОН (AI анализ RSS):
  Сентимент: {macro_filter.get('news_ai', {}).get('sentiment', '?')} (score: {int(macro_filter.get('news_ai', {}).get('score', 0) or 0):+d})
  Рекомендация: {macro_filter.get('news_ai', {}).get('recommendation', '?')}
  Резюме: {macro_filter.get('news_ai', {}).get('summary', 'нет данных')}
  Риски: {', '.join(macro_filter.get('news_ai', {}).get('risk_events', [])) or 'нет'}

ТОП-ТРЕЙДЕРЫ HYPERLIQUID:
  {lb.get('summary', 'нет данных')} (consensus: {lb.get('consensus', 'NEUTRAL')})
  Лонгов: {lb.get('longs', 0)}  Шортов: {lb.get('shorts', 0)}

{of_text}
{_format_poc(context)}
{_format_trdr(trdr)}
{insights_block}
{history_text}

Верни строго JSON."""


def parse(raw):
    try:
        text = raw.strip()
        if "```" in text:
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        return json.loads(text.strip())
    except Exception:
        return {
            "strategy": "NO_TRADE", "signal": "NO TRADE",
            "entry": None, "sl": None, "tp": None, "rr": None,
            "position_size_pct": None, "confidence": "LOW",
            "reasoning": "Ошибка парсинга ответа",
            "key_factors": [], "invalidation": ""
        }


def analyze(context, macro_filter, leaderboard_sentiment, history_text, orderflow=None, trdr=None, pre_score=0):
    client  = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    prompt  = build_prompt(context, macro_filter, leaderboard_sentiment, history_text, orderflow, trdr)

    model = "claude-sonnet-4-6"
    print(f"    [Analyst] model=sonnet pre_score={pre_score}")

    # Retry при 529 — Anthropic временно перегружен
    # Задержки 5, 15, 30 сек — дать серверу время разгрузиться
    last_err = None
    for attempt, wait in enumerate([0, 5, 15, 30]):
        if wait:
            print(f"    [Analyst] 529 overloaded, retry {attempt}/3 after {wait}s...")
            time.sleep(wait)
        try:
            msg = client.messages.create(
                model=model,
                max_tokens=800,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": prompt}]
            )
            last_err = None
            break
        except anthropic.APIStatusError as e:
            if e.status_code == 529:
                last_err = e
                continue
            raise

    if last_err:
        raise last_err

    result = parse(msg.content[0].text)

    # ── Sanity checks: levels + deterministic R:R ─────────────────────────────
    # Не доверяем расчёту rr от модели: пересчитываем строго по entry/sl/tp.
    sig = result.get("signal")
    if sig in ("LONG", "SHORT"):
        try:
            entry = float(result.get("entry"))
            sl    = float(result.get("sl"))
            tp    = float(result.get("tp"))
        except Exception:
            entry = sl = tp = None

        invalid_levels = False
        if not entry or not sl or not tp:
            invalid_levels = True
        else:
            if sig == "LONG" and not (sl < entry < tp):
                invalid_levels = True
            if sig == "SHORT" and not (tp < entry < sl):
                invalid_levels = True
            if abs(entry - sl) <= 0:
                invalid_levels = True

        if invalid_levels:
            result["signal"]    = "NO TRADE"
            result["strategy"]  = "NO_TRADE"
            result["rr"]        = None
            result["reasoning"] = (result.get("reasoning") or "") + " [Отменён: некорректные уровни entry/sl/tp]"
        else:
            rr = abs(tp - entry) / abs(entry - sl) if abs(entry - sl) > 0 else 0.0
            result["rr"] = round(rr, 2)

            # Принудительный фильтр R:R по пересчитанному значению
            if rr < MIN_RR:
                result["signal"]    = "NO TRADE"
                result["strategy"]  = "NO_TRADE"
                result["reasoning"] = (result.get("reasoning") or "") + f" [Отменён: R:R {round(rr,2)} < минимума {MIN_RR}]"

    return result
