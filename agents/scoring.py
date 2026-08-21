"""
Scoring System
Числовая оценка качества сигнала (0-100).
Каждый фактор добавляет баллы.
Только сигналы с score >= MIN_SCORE отправляются в Telegram.

ИЗМЕНЕНИЯ после анализа первой сделки:
1. Жёсткий блок при 3+ VOLATILE таймфреймах
2. Топ-трейдеры снижены до +5 (только подтверждение, не основной сигнал)
3. Штраф за VOLATILE режим на старших TF при торговле против тренда
"""

import sys, os
from datetime import datetime, timezone
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import MIN_SCORE
from agents.logger import get_strategy_stops_today


def _nearest_round_level(price):
    """
    Возвращает ближайший «магнитный» уровень и дистанцию к нему в %.
    Шаг определяется диапазоном цены.
    """
    if price <= 0:
        return 0, 1.0
    if price >= 10000:
        step = 1000
    elif price >= 1000:
        step = 100
    elif price >= 100:
        step = 10
    elif price >= 10:
        step = 1
    elif price >= 1:
        step = 0.1
    else:
        step = 0.01
    nearest  = round(price / step) * step
    dist_pct = abs(price - nearest) / nearest if nearest else 1.0
    return round(nearest, 6), round(dist_pct * 100, 3)


def calculate_score(context, analysis, leaderboard_sentiment, macro_filter, orderflow=None):
    """
    Считает score от 0 до 100.

    ЖЁСТКИЕ БЛОКИ (обнуляют score):
      Широкий спред > 0.1%                               → score = 0
      1D тренд против сигнала                            → score = 0
      Blow-off Top / Bear Climax 15M                     → score = 0
      Volatility Climax 15M                              → score = 0
      BEAR/BULL_FATIGUE 4H + TREND_FOLLOWING             → score = 0 (WR=0%)
      Bullish Reclaim 15M + SHORT-сигнал                 → score = 0 (WR=0%)
      TREND_FOLLOWING 2+ стопа сегодня                   → score = 0 (WR=0%)
      Hurst < 0.4 + TREND_FOLLOWING                      → score = 0
      Суммарный негатив ≤ -28                            → score = 0

    ТЕХНИЧЕСКИЙ АНАЛИЗ (макс 40):
      Тренд 1W+1D+4H совпадает с сигналом:  +15
      Тренд 1H+15M совпадает с сигналом:    +10
      FVG или OB подтверждает вход:          +10
      Чёткий SL на уровне:                  +5

    ДЕРИВАТИВ КОНТЕКСТ (макс 20):
      Funding нейтральный или в пользу:      +10
      OI стабильный или растёт:             +10

    ВНЕШНИЙ КОНТЕКСТ (макс 20):
      Fear & Greed нейтральный (30-70):     +10
      Топ-трейдеры согласны с сигналом:     +5  ← снижено с 10
      Новостной фон чистый:                 +5

    КАЧЕСТВО СИГНАЛА (макс 20):
      R:R > 3.0:                            +20  ← увеличено
      R:R 2.5-3.0:                          +12
      R:R 2.0-2.5:                          +6
      R:R < 2.0:                            +0
    """

    score     = 0
    breakdown = {}
    signal    = analysis.get("signal", "NO TRADE")
    is_long   = signal == "LONG"
    is_short  = signal == "SHORT"

    if signal == "NO TRADE":
        return 0, {"reason": "NO TRADE"}

    # ── ЖЁСТКИЙ БЛОК: широкий спред ─────────────────────────
    # Спред > 0.1% = аномально низкая ликвидность.
    # Вход в такой рынок даёт мгновенный убыток ещё до движения.
    if orderflow:
        spread = orderflow.get("orderbook", {}).get("spread_pct", 0) or 0
        if spread > 0.1:
            breakdown["HARD_BLOCK"] = (
                f"БЛОК: спред {spread:.3f}% > 0.1% — низкая ликвидность"
            )
            breakdown["TOTAL"]        = 0
            breakdown["MIN_REQUIRED"] = MIN_SCORE
            breakdown["PASS"]         = False
            return 0, breakdown

    tfa = context["timeframes"]

    # ── CHOPPY: мягкий штраф (pre_filter уже блокирует все 3 TF CHOPPY) ──
    # Если дошли до scoring с тремя CHOPPY TF — значит pre_filter не сработал,
    # применяем штраф.
    choppy_key = sum(
        1 for tf in ["1d", "4h", "1h"]
        if tfa[tf]["structure"] == "CHOPPY"
    )
    if choppy_key >= 3:
        score -= 20
        breakdown["choppy_penalty"] = "-20 (все торговые TF в CHOPPY — нет читаемой структуры)"

    # ── ЖЁСТКИЙ БЛОК 2: 1D против сигнала ─────────────────
    # Дневной тренд — главный фильтр. Торговля против 1D — причина №1 убытков.
    # Блокируем при ЛЮБОМ тренде против сигнала на 1D (не только при 1D+4H).
    # Исключение: RANGING на 1D — боковик допускает сигналы в обе стороны.
    d1_structure = tfa["1d"]["structure"]
    h4_structure = tfa["4h"]["structure"]

    d1_against = (
        (is_long  and d1_structure == "TRENDING_DOWN") or
        (is_short and d1_structure == "TRENDING_UP")
    )

    if d1_against:
        breakdown["HARD_BLOCK"] = (
            f"БЛОК: 1D={d1_structure} против сигнала {signal} — "
            f"дневной тренд не допускает этот вход"
        )
        breakdown["TOTAL"]        = 0
        breakdown["MIN_REQUIRED"] = MIN_SCORE
        breakdown["PASS"]         = False
        return 0, breakdown

    # ── ТЕХНИЧЕСКИЙ АНАЛИЗ ─────────────────────────────────

    # Тренд на старших TF
    senior_align = 0
    for tf in ["1w", "1d", "4h"]:
        s = tfa[tf]["structure"]
        if is_long  and s == "TRENDING_UP":   senior_align += 1
        if is_short and s == "TRENDING_DOWN": senior_align += 1

    if senior_align == 3:
        score += 25
        breakdown["senior_trend"] = f"+25 (тройное выравнивание 3/3 старших TF — сильный тренд)"
    elif senior_align == 2:
        score += 15
        breakdown["senior_trend"] = f"+15 (тренд совпадает на 2/3 старших TF)"
    elif senior_align == 1:
        score += 7
        breakdown["senior_trend"] = f"+7 (тренд совпадает на 1/3 старших TF)"
    else:
        breakdown["senior_trend"] = "0 (нет совпадения тренда на старших TF)"

    # Тренд на младших TF
    junior_align = 0
    for tf in ["1h", "15m"]:
        s = tfa[tf]["structure"]
        if is_long  and s in ("TRENDING_UP", "RANGING"):   junior_align += 1
        if is_short and s in ("TRENDING_DOWN", "RANGING"): junior_align += 1

    if junior_align >= 2:
        score += 10
        breakdown["junior_trend"] = "+10 (оба младших TF поддерживают)"
    elif junior_align == 1:
        score += 5
        breakdown["junior_trend"] = "+5 (один младший TF поддерживает)"
    else:
        # Pullback entry: откат против старшего тренда = лучшая точка входа
        # SHORT: 1D+4H оба DOWN, но 1H/15M TRENDING_UP (коррекция) → бонус за откат
        # LONG:  1D+4H оба UP,   но 1H/15M TRENDING_DOWN (коррекция) → бонус за откат
        h1_s   = tfa["1h"]["structure"]
        m15_s  = tfa["15m"]["structure"]
        is_pullback_short = (
            is_short
            and tfa["1d"]["structure"] == "TRENDING_DOWN"
            and tfa["4h"]["structure"] == "TRENDING_DOWN"
            and h1_s in ("TRENDING_UP", "CHOPPY")
        )
        is_pullback_long = (
            is_long
            and tfa["1d"]["structure"] == "TRENDING_UP"
            and tfa["4h"]["structure"] == "TRENDING_UP"
            and h1_s in ("TRENDING_DOWN", "CHOPPY")
        )
        if is_pullback_short or is_pullback_long:
            score += 8
            direction = "SHORT" if is_pullback_short else "LONG"
            breakdown["junior_trend"] = f"+8 (pullback {direction}: откат на 1H в старшем тренде — лучшая точка входа)"
        else:
            breakdown["junior_trend"] = "0 (младшие TF конфликтуют)"

    # FVG или OB подтверждает вход
    fvg_confirms = False
    ob_confirms  = False

    for tf in ["4h", "1h", "15m"]:
        fvg = tfa[tf].get("fvg", {})
        ob  = tfa[tf].get("order_blocks", {})

        if is_long:
            for zone in fvg.get("bullish", []):
                if abs(zone["dist_pct"]) < 2.0:
                    fvg_confirms = True
            for zone in ob.get("bullish", []):
                if abs(zone["dist_pct"]) < 2.0:
                    ob_confirms = True

        if is_short:
            for zone in fvg.get("bearish", []):
                if abs(zone["dist_pct"]) < 2.0:
                    fvg_confirms = True
            for zone in ob.get("bearish", []):
                if abs(zone["dist_pct"]) < 2.0:
                    ob_confirms = True

    if fvg_confirms and ob_confirms:
        score += 10
        breakdown["fvg_ob"] = "+10 (FVG И OB подтверждают вход — двойное подтверждение)"
    elif fvg_confirms or ob_confirms:
        score += 6
        what = "FVG" if fvg_confirms else "OB"
        breakdown["fvg_ob"] = f"+6 ({what} подтверждает вход)"
    else:
        breakdown["fvg_ob"] = "0 (нет FVG/OB вблизи)"

    # Чёткий SL
    if analysis.get("sl"):
        score += 5
        breakdown["sl_level"] = "+5 (есть чёткий SL уровень)"
    else:
        breakdown["sl_level"] = "0 (нет SL)"

    # ── ДЕРИВАТИВ КОНТЕКСТ ─────────────────────────────────

    funding_sig = context["funding"]["signal"]
    if is_long  and funding_sig in ("NEUTRAL", "HIGH_SHORT", "EXTREME_SHORT"):
        score += 10
        breakdown["funding"] = f"+10 (funding благоприятен для лонга: {funding_sig})"
    elif is_short and funding_sig in ("NEUTRAL", "HIGH_LONG", "EXTREME_LONG"):
        score += 10
        breakdown["funding"] = f"+10 (funding благоприятен для шорта: {funding_sig})"
    else:
        breakdown["funding"] = f"0 (funding против сигнала: {funding_sig})"

    oi_change  = context["oi"].get("change_pct", 0) or 0

    # OI + Цена — комбинация даёт точный сигнал качества тренда
    price_mom = tfa["1h"].get("momentum_10", 0) or 0
    price_up  = price_mom >  0.3
    price_dn  = price_mom < -0.3
    oi_up     = oi_change >  1.0
    oi_dn     = oi_change < -1.0

    if is_long:
        if price_up and oi_up:
            score += 10
            breakdown["oi"] = "+10 (Цена+OI оба растут — новые лонги, сильный тренд)"
        elif price_up and oi_dn:
            score += 3
            breakdown["oi"] = "+3 (Цена↑ OI↓ — закрытие шортов, движение выдыхается)"
        elif price_dn and oi_up:
            score -= 5
            breakdown["oi"] = "-5 (Цена↓ OI↑ — медведи наращивают шорты, против лонга)"
        elif price_dn and oi_dn:
            score += 0
            breakdown["oi"] = "0 (Цена↓ OI↓ — капитуляция лонгов, возможное дно)"
        else:
            score += 5
            breakdown["oi"] = "+5 (OI нейтральный)"
    elif is_short:
        if price_dn and oi_up:
            score += 10
            breakdown["oi"] = "+10 (Цена+OI: цена↓ OI↑ — новые шорты, агрессивный даунтренд)"
        elif price_dn and oi_dn:
            score += 5
            breakdown["oi"] = "+5 (Цена↓ OI↓ — капитуляция лонгов, шорт актуален)"
        elif price_up and oi_dn:
            score -= 5
            breakdown["oi"] = "-5 (Цена↑ OI↓ — закрытие шортов, против шорта)"
        elif price_up and oi_up:
            score -= 5
            breakdown["oi"] = "-5 (Цена↑ OI↑ — новые лонги входят, против шорта)"
        else:
            score += 5
            breakdown["oi"] = "+5 (OI нейтральный)"

    # ── OI VELOCITY (15 минут) ────────────────────────────
    # Быстрый детектор: крупный игрок встаёт против движения прямо сейчас.
    # OI резко растёт за 15 мин, а цена почти не движется →
    # кто-то агрессивно заходит в обратную сторону, гася импульс.

    oi_vel = context["oi"].get("velocity_15m", 0.0) or 0.0
    mom_15m = tfa["15m"].get("momentum_10", 0) or 0   # momentum за ~2.5ч на 15m

    if abs(oi_vel) >= 3.0:
        # OI быстро растёт + цена почти стоит = лимитный игрок давит
        if oi_vel > 5.0 and abs(mom_15m) < 0.5:
            if is_long:
                score -= 8
                breakdown["oi_velocity"] = (
                    f"-8 (OI +{oi_vel:.1f}% за 15м при боковой цене "
                    f"— крупный продавец гасит рост)"
                )
            elif is_short:
                score += 5
                breakdown["oi_velocity"] = (
                    f"+5 (OI +{oi_vel:.1f}% за 15м при боковой цене "
                    f"— вход продавцов подтверждает шорт)"
                )
        # OI быстро падает = позиции закрываются
        elif oi_vel < -5.0:
            if is_long:
                score += 3
                breakdown["oi_velocity"] = (
                    f"+3 (OI {oi_vel:.1f}% за 15м — закрытие шортов, давление снято)"
                )
            elif is_short:
                score -= 5
                breakdown["oi_velocity"] = (
                    f"-5 (OI {oi_vel:.1f}% за 15м — шорты закрываются, против шорта)"
                )
        else:
            breakdown["oi_velocity"] = f"0 (OI velocity {oi_vel:+.1f}% за 15м)"
    else:
        breakdown["oi_velocity"] = f"0 (OI velocity {oi_vel:+.1f}% за 15м — нейтрально)"

    # ── BREAKOUT QUALITY (Качество пробоя) ────────────────────────
    # Настоящий пробой = Цена↑/↓ + OI velocity↑ + Trade Count↑ (три фактора).
    strat_r = analysis.get("strategy", "")
    # «Пустой» пробой: OI растёт, но кол-во сделок не растёт →
    # крупный ордер без реального спроса — движение захлебнётся.
    # tc_ratio доступен из detect_wash_trading() без доп. API вызовов.

    if strat_r == "BREAKOUT":
        bq_tc      = tfa["15m"].get("wash_trading", {}).get("tc_ratio", 1.0) or 1.0
        bq_mom_15m = tfa["15m"].get("momentum_10", 0) or 0

        bq_price_ok = (is_long and bq_mom_15m > 0.3) or (is_short and bq_mom_15m < -0.3)
        bq_oi_ok    = (is_long and oi_vel > 2.0)      or (is_short and oi_vel < -2.0)
        bq_tc_ok    = bq_tc > 1.5   # кол-во сделок тоже выросло

        if bq_price_ok and bq_oi_ok and bq_tc_ok:
            score += 8
            breakdown["breakout_quality"] = (
                f"+8 (Качественный пробой: цена + OI + тики — "
                f"OI vel={oi_vel:+.1f}%, ticks×{bq_tc:.1f})"
            )
        elif bq_oi_ok and not bq_tc_ok:
            score -= 6
            breakdown["breakout_quality"] = (
                f"-6 (Пустой пробой: OI vel={oi_vel:+.1f}% без роста сделок "
                f"(ticks×{bq_tc:.1f}) — крупный ордер без толпы, захлебнётся)"
            )
        elif bq_price_ok and not bq_oi_ok:
            score -= 3
            breakdown["breakout_quality"] = (
                f"-3 (Пробой без OI-подтверждения (vel={oi_vel:+.1f}%) "
                f"— слабая убеждённость)"
            )
        else:
            breakdown["breakout_quality"] = (
                f"0 (BREAKOUT: OI={oi_vel:+.1f}%, ticks×{bq_tc:.1f})"
            )

    # ── RVOL (Relative Volume) ────────────────────────────
    # Объёмное подтверждение для BREAKOUT стратегии.
    # Пробой на слабом объёме — ложный. На аномальном — настоящий.
    rvol = context.get("rvol")
    if strat_r == "BREAKOUT" and rvol is not None:
        if rvol >= 2.5:
            score += 8
            breakdown["rvol"] = f"+8 (RVOL={rvol:.2f}x — аномальный объём, пробой подтверждён)"
        elif rvol < 1.0:
            score -= 8
            breakdown["rvol"] = f"-8 (RVOL={rvol:.2f}x — объём ниже нормы, пробой ненадёжен)"
        elif rvol < 1.5:
            score -= 4
            breakdown["rvol"] = f"-4 (RVOL={rvol:.2f}x — вялый объём)"
        else:
            breakdown["rvol"] = f"0 (RVOL={rvol:.2f}x — нормальный объём)"
    elif rvol is not None:
        breakdown["rvol"] = f"0 (RVOL={rvol:.2f}x — не BREAKOUT, не применяется)"

    # ── ВНЕШНИЙ КОНТЕКСТ ──────────────────────────────────

    fg_value = macro_filter.get("fear_greed", {}).get("value", 50)
    if 30 <= fg_value <= 70:
        score += 10
        breakdown["fear_greed"] = f"+10 (F&G нейтральный: {fg_value})"
    elif 20 <= fg_value < 30 or 70 < fg_value <= 80:
        score += 5
        breakdown["fear_greed"] = f"+5 (F&G умеренный: {fg_value})"
    else:
        breakdown["fear_greed"] = f"0 (F&G экстремальный: {fg_value})"

    # Топ-трейдеры — только подтверждение, не основной сигнал.
    # Штраф усилен: STRONG против сигнала = -15 (было -5).
    # В 8/11 убыточных сигналов (02-07.04.2026) топ-трейдеры были ПРОТИВ.
    lb_consensus = leaderboard_sentiment.get("consensus", "NEUTRAL")
    if is_long  and lb_consensus == "STRONG_LONG":
        score += 5
        breakdown["leaderboard"] = f"+5 (топ-трейдеры: STRONG_LONG)"
    elif is_short and lb_consensus == "STRONG_SHORT":
        score += 5
        breakdown["leaderboard"] = f"+5 (топ-трейдеры: STRONG_SHORT)"
    elif is_long  and lb_consensus == "SLIGHT_LONG":
        score += 2
        breakdown["leaderboard"] = f"+2 (топ-трейдеры: SLIGHT_LONG)"
    elif is_short and lb_consensus == "SLIGHT_SHORT":
        score += 2
        breakdown["leaderboard"] = f"+2 (топ-трейдеры: SLIGHT_SHORT)"
    elif lb_consensus == "NEUTRAL":
        score += 2
        breakdown["leaderboard"] = "+2 (нет данных Hyperliquid — нейтрально)"
    elif (is_short and lb_consensus == "STRONG_LONG") or (is_long and lb_consensus == "STRONG_SHORT"):
        # Умные деньги СИЛЬНО против — значительный штраф
        score -= 15
        breakdown["leaderboard"] = (
            f"-15 (топ-трейдеры СИЛЬНО ПРОТИВ сигнала: {lb_consensus} — "
            f"умные деньги в противоположном направлении)"
        )
    else:
        score -= 5
        breakdown["leaderboard"] = f"-5 (топ-трейдеры ПРОТИВ сигнала: {lb_consensus})"

    # Новости
    neg_count = macro_filter.get("news", {}).get("negative_count", 0)
    if neg_count == 0:
        score += 5
        breakdown["news"] = "+5 (новостной фон чистый)"
    elif neg_count == 1:
        score += 2
        breakdown["news"] = "+2 (1 негативная новость)"
    else:
        breakdown["news"] = f"0 ({neg_count} негативных новостей)"

    # ── КАЧЕСТВО СИГНАЛА (с учётом слиппеджа) ─────────────
    # Реальный R:R всегда хуже математического:
    #   Стоп: проскальзывание +0.2% к убытку (broker fills SL worse)
    #   TP:   комиссии+spread -0.1% к прибыли
    # Если "грязный" R:R < минимума — сделка с отрицательным ожиданием.

    rr    = analysis.get("rr") or 0
    entry = analysis.get("entry") or 0
    sl    = analysis.get("sl")    or 0
    tp    = analysis.get("tp")    or 0

    if entry and sl and tp and entry > 0:
        raw_risk   = abs(entry - sl)
        raw_reward = abs(tp - entry)
        adj_risk   = raw_risk   + entry * 0.002   # +0.2% к риску
        adj_reward = raw_reward - entry * 0.001   # -0.1% к прибыли
        adj_rr     = round(adj_reward / adj_risk, 2) if adj_risk > 0 else 0
    else:
        adj_rr = rr   # fallback если Claude не дал уровни

    rr_note = f"R:R {rr} → скорр. {adj_rr}"
    if adj_rr >= 3.0:
        score += 20
        breakdown["rr"] = f"+20 ({rr_note} ≥ 3.0 — отличный)"
    elif adj_rr >= 2.5:
        score += 12
        breakdown["rr"] = f"+12 ({rr_note} 2.5-3.0 — хороший)"
    elif adj_rr >= 2.0:
        score += 6
        breakdown["rr"] = f"+6 ({rr_note} 2.0-2.5 — приемлемый)"
    elif adj_rr >= 1.5:
        breakdown["rr"] = f"0 ({rr_note} < 2.0 после комиссий — слабый)"
    else:
        score -= 5
        breakdown["rr"] = f"-5 ({rr_note} < 1.5 — отрицательное ожидание)"

    # ── VOLUME ABSORPTION ────────────────────────────────
    # Свечи с аномальным объёмом и маленьким телом у уровня —
    # признак крупного игрока, поглощающего маркет-ордера.

    for tf in ["1h", "15m"]:
        ab = tfa[tf].get("volume_absorption", {})
        if not ab.get("detected"):
            continue
        ab_type = ab.get("type", "")
        vol_r   = ab.get("vol_ratio", 0)
        if is_long and ab_type == "BULLISH":
            score += 7
            breakdown["vol_absorption"] = (
                f"+7 (Бычье поглощение объёма на {tf.upper()}: "
                f"x{vol_r} от среднего — крупный игрок защищает уровень)"
            )
            break
        elif is_short and ab_type == "BEARISH":
            score += 7
            breakdown["vol_absorption"] = (
                f"+7 (Медвежье поглощение объёма на {tf.upper()}: "
                f"x{vol_r} от среднего — крупный игрок давит на уровне)"
            )
            break

    # ── ORDER FLOW БОНУСЫ ────────────────────────────────

    if orderflow:
        cvd = orderflow.get("cvd", {})
        liq = orderflow.get("liquidations", {})
        ob  = orderflow.get("orderbook", {})

        # CVD дивергенция
        cvd_div = cvd.get("divergence", "NONE")
        if is_long  and cvd_div == "BULLISH":
            score += 8
            breakdown["cvd"] = "+8 (Бычья CVD дивергенция — покупатели поглощают продажи)"
        elif is_short and cvd_div == "BEARISH":
            score += 8
            breakdown["cvd"] = "+8 (Медвежья CVD дивергенция — продавцы поглощают покупки)"
        elif cvd_div == "NONE":
            breakdown["cvd"] = "0 (CVD без дивергенции)"
        else:
            score -= 5
            breakdown["cvd"] = f"-5 (CVD против сигнала: {cvd_div})"

        # ── Fakeout Filter: BREAKOUT + CVD против пробоя ──────────────────
        # Истинный пробой сопровождается агрессивными покупками/продажами.
        # Если CVD отрицательный при пробое вверх → двигают стопы продавцов,
        # не реальные покупки → признак ложного пробоя (fakeout).
        fakeout_strategy = analysis.get("strategy", "")
        if fakeout_strategy == "BREAKOUT":
            cvd_pct = float(cvd.get("cvd_pct", 0) or 0)
            if is_long and cvd_pct < -5:
                score -= 10
                breakdown["fakeout"] = (
                    f"-10 (BREAKOUT вверх на отриц. дельте CVD={cvd_pct:.1f}% "
                    f"— пробой идёт на стопах, не на покупках)"
                )
            elif is_short and cvd_pct > 5:
                score -= 10
                breakdown["fakeout"] = (
                    f"-10 (BREAKOUT вниз на полож. дельте CVD={cvd_pct:.1f}% "
                    f"— пробой идёт на стопах, не на продажах)"
                )
            else:
                breakdown["fakeout"] = f"0 (CVD={cvd_pct:.1f}% — пробой подтверждён потоком)"

        # Ликвидации
        liq_dom = liq.get("dominant", "NEUTRAL")
        if is_long  and liq_dom == "SHORT_LIQD":
            score += 5
            breakdown["liquidations"] = "+5 (Шорты ликвидируются — бычий сквиз)"
        elif is_short and liq_dom == "LONG_LIQD":
            score += 5
            breakdown["liquidations"] = "+5 (Лонги ликвидируются — медвежий каскад)"
        else:
            breakdown["liquidations"] = f"0 (Ликвидации: {liq_dom})"

        # Стакан (absorption)
        imbalance = ob.get("imbalance", "BALANCED")
        ab_bid    = ob.get("absorption_bid")
        ab_ask    = ob.get("absorption_ask")

        if is_long and imbalance == "BID_HEAVY":
            score += 3
            breakdown["orderbook"] = "+3 (Стакан перегружен бидами — покупатели доминируют)"
        elif is_short and imbalance == "ASK_HEAVY":
            score += 3
            breakdown["orderbook"] = "+3 (Стакан перегружен асками — продавцы доминируют)"
        else:
            breakdown["orderbook"] = "0 (Стакан сбалансирован)"

        if is_long  and ab_bid:
            score += 3
            breakdown["absorption"] = f"+3 (Крупный bid absorption на {ab_bid['price']})"
        elif is_short and ab_ask:
            score += 3
            breakdown["absorption"] = f"+3 (Крупный ask absorption на {ab_ask['price']})"

    # ── CHoCH (Change of Character) ──────────────────────
    # Бычий CHoCH на 15M: цена пробила локальный максимум → начало движения вверх.
    # Медвежий CHoCH на 15M: цена пробила локальный минимум → начало движения вниз.
    # Используем как подтверждение свежести входа.

    choch_15m = tfa["15m"].get("choch", {})
    choch_1h  = tfa["1h"].get("choch", {})

    if is_long:
        if choch_15m.get("bullish") or choch_1h.get("bullish"):
            score += 7
            tf_c = "15M" if choch_15m.get("bullish") else "1H"
            breakdown["choch"] = f"+7 (Бычий CHoCH на {tf_c} — свежий слом структуры в лонг)"
        elif choch_15m.get("bearish"):
            score -= 5
            breakdown["choch"] = "-5 (Медвежий CHoCH на 15M — структура недавно сломалась вниз)"
        else:
            breakdown["choch"] = "0 (CHoCH не обнаружен)"
    elif is_short:
        if choch_15m.get("bearish") or choch_1h.get("bearish"):
            score += 7
            tf_c = "15M" if choch_15m.get("bearish") else "1H"
            breakdown["choch"] = f"+7 (Медвежий CHoCH на {tf_c} — свежий слом структуры в шорт)"
        elif choch_15m.get("bullish"):
            score -= 5
            breakdown["choch"] = "-5 (Бычий CHoCH на 15M — структура недавно сломалась вверх)"
        else:
            breakdown["choch"] = "0 (CHoCH не обнаружен)"

    # ── ПОЗИЦИЯ ЦЕНЫ В БОКОВИКЕ ──────────────────────────
    # Если торгуем RANGE_TRADING — цена должна быть у границы канала.
    # Вход в середину боковика = вероятность 50/50, плохое R:R.
    # Берём ближайшие support/resistance с 1H как границы канала.

    strategy = analysis.get("strategy", "")
    if strategy == "RANGE_TRADING":
        h1_levels  = tfa["1h"]["key_levels"]
        resistance = h1_levels.get("resistance", [])
        support    = h1_levels.get("support", [])
        price      = context["current_price"]

        if resistance and support:
            r = resistance[0]   # ближайшее сопротивление
            s = support[0]      # ближайшая поддержка
            channel_size = r - s

            if channel_size > 0:
                position = (price - s) / channel_size  # 0.0 = дно, 1.0 = топ

                if is_long:
                    if position < 0.33:
                        score += 8
                        breakdown["range_position"] = (
                            f"+8 (цена в нижней трети канала {position:.0%} — "
                            f"идеальный лонг в боковике)"
                        )
                    elif position > 0.67:
                        score -= 15
                        breakdown["range_position"] = (
                            f"-15 (цена в верхней трети канала {position:.0%} — "
                            f"лонг в боковике у сопротивления)"
                        )
                    else:
                        score -= 8
                        breakdown["range_position"] = (
                            f"-8 (цена в середине канала {position:.0%} — "
                            f"вход в боковик без края)"
                        )

                elif is_short:
                    if position > 0.67:
                        score += 8
                        breakdown["range_position"] = (
                            f"+8 (цена в верхней трети канала {position:.0%} — "
                            f"идеальный шорт в боковике)"
                        )
                    elif position < 0.33:
                        score -= 15
                        breakdown["range_position"] = (
                            f"-15 (цена в нижней трети канала {position:.0%} — "
                            f"шорт в боковике у поддержки)"
                        )
                    else:
                        score -= 8
                        breakdown["range_position"] = (
                            f"-8 (цена в середине канала {position:.0%} — "
                            f"вход в боковик без края)"
                        )

    # ── BTC КОРРЕЛЯЦИЯ ───────────────────────────────────
    # Альты следуют за BTC в 80-90% случаев.
    # Лонг по альту когда BTC падает — статистически плохая идея.

    symbol     = context.get("symbol", "")
    btc_struct = macro_filter.get("btc_structure")

    if btc_struct and symbol != "BTCUSDT":
        h1_btc = btc_struct.get("1h_structure", "")
        h4_btc = btc_struct.get("4h_structure", "")

        # Оба старших TF BTC против сигнала — жёсткий штраф
        if is_long and h1_btc == "TRENDING_DOWN" and h4_btc == "TRENDING_DOWN":
            score -= 20
            breakdown["btc_corr"] = (
                "-20 (BTC 1H+4H в даунтренде — лонг альта против рынка)"
            )
        elif is_short and h1_btc == "TRENDING_UP" and h4_btc == "TRENDING_UP":
            score -= 20
            breakdown["btc_corr"] = (
                "-20 (BTC 1H+4H в аптренде — шорт альта против рынка)"
            )
        # Только 1H против сигнала — умеренный штраф
        elif is_long and h1_btc == "TRENDING_DOWN":
            score -= 10
            breakdown["btc_corr"] = (
                "-10 (BTC 1H в даунтренде — лонг с осторожностью)"
            )
        elif is_short and h1_btc == "TRENDING_UP":
            score -= 10
            breakdown["btc_corr"] = (
                "-10 (BTC 1H в аптренде — шорт с осторожностью)"
            )
        # BTC в том же направлении — небольшой бонус
        elif is_long and h1_btc == "TRENDING_UP":
            score += 5
            breakdown["btc_corr"] = "+5 (BTC 1H подтверждает лонг)"
        elif is_short and h1_btc == "TRENDING_DOWN":
            score += 5
            breakdown["btc_corr"] = "+5 (BTC 1H подтверждает шорт)"
        else:
            breakdown["btc_corr"] = f"0 (BTC 1H:{h1_btc} — нейтрально)"

    # ── VOLATILITY REGIME ─────────────────────────────────
    # CONTRACTING на 15M + BREAKOUT: сжатие перед пробоем → хорошая точка входа
    # EXPANDING на 1H: волатильность уже выросла → поздний вход, SL далеко

    vol_15m      = tfa["15m"].get("volatility_regime", "NORMAL")
    vol_1h       = tfa["1h"].get("volatility_regime", "NORMAL")
    strategy_now = analysis.get("strategy", "")

    if vol_15m == "CONTRACTING" and strategy_now == "BREAKOUT":
        score += 6
        breakdown["vol_regime"] = "+6 (15M ATR сжат — CONTRACTING перед пробоем)"
    elif vol_1h == "EXPANDING":
        vr_penalty = -8 if strategy_now == "BREAKOUT" else -5
        score += vr_penalty
        breakdown["vol_regime"] = (
            f"{vr_penalty} (1H ATR расширен — EXPANDING, волатильность уже выросла)"
        )
    else:
        breakdown["vol_regime"] = f"0 (vol: 15M={vol_15m}, 1H={vol_1h})"

    # ── NET R:R ПОСЛЕ УЧЁТА FUNDING COST ──────────────────
    # Funding платится каждые 8h. Высокий funding против позиции
    # съедает часть прибыли при удержании нескольких дней.
    # Корректируем score чтобы не брать дорогие позиции.

    funding_rate = context.get("funding", {}).get("current", 0.0) or 0.0

    if is_long:
        if funding_rate > 0.10:
            score -= 5
            breakdown["funding_cost"] = (
                f"-5 (funding={funding_rate:.3f}% — дорого держать лонг, лонги платят)"
            )
        elif funding_rate > 0.05:
            score -= 3
            breakdown["funding_cost"] = (
                f"-3 (funding={funding_rate:.3f}% — умеренная стоимость удержания лонга)"
            )
        elif funding_rate < -0.03:
            score += 3
            breakdown["funding_cost"] = (
                f"+3 (funding={funding_rate:.3f}% — шорты платят, держать лонг выгодно)"
            )
        else:
            breakdown["funding_cost"] = f"0 (funding={funding_rate:.3f}%)"
    elif is_short:
        if funding_rate < -0.10:
            score -= 5
            breakdown["funding_cost"] = (
                f"-5 (funding={funding_rate:.3f}% — дорого держать шорт, шорты платят)"
            )
        elif funding_rate < -0.05:
            score -= 3
            breakdown["funding_cost"] = (
                f"-3 (funding={funding_rate:.3f}% — умеренная стоимость удержания шорта)"
            )
        elif funding_rate > 0.03:
            score += 3
            breakdown["funding_cost"] = (
                f"+3 (funding={funding_rate:.3f}% — лонги платят, держать шорт выгодно)"
            )
        else:
            breakdown["funding_cost"] = f"0 (funding={funding_rate:.3f}%)"

    # ── ETH СТРУКТУРА (вторичный лидер альтов) ────────────
    # ETH — второй по ликвидности рынок. Его структура подтверждает
    # или опровергает движения альтов (особенно DeFi-токенов).

    eth_struct = macro_filter.get("eth_structure")
    if eth_struct and symbol not in ("BTCUSDT", "ETHUSDT"):
        h1_eth = eth_struct.get("1h_structure", "")
        h4_eth = eth_struct.get("4h_structure", "")

        if is_long and h1_eth == "TRENDING_DOWN" and h4_eth == "TRENDING_DOWN":
            score -= 8
            breakdown["eth_corr"] = "-8 (ETH 1H+4H в даунтренде — лонг альта под давлением)"
        elif is_short and h1_eth == "TRENDING_UP" and h4_eth == "TRENDING_UP":
            score -= 8
            breakdown["eth_corr"] = "-8 (ETH 1H+4H в аптренде — шорт альта против роста ETH)"
        elif is_long and h1_eth == "TRENDING_UP":
            score += 3
            breakdown["eth_corr"] = "+3 (ETH 1H подтверждает лонг)"
        elif is_short and h1_eth == "TRENDING_DOWN":
            score += 3
            breakdown["eth_corr"] = "+3 (ETH 1H подтверждает шорт)"
        else:
            breakdown["eth_corr"] = f"0 (ETH 1H:{h1_eth} — нейтрально)"

    # ── ETH/BTC ОТНОСИТЕЛЬНАЯ СИЛА ────────────────────────────────
    # ETH ведёт альткоины. Когда ETH слабее BTC (ETH↓, BTC↑) —
    # ликвидность ротируется из альтов в BTC → лонги альтов против течения.
    # Когда оба растут или ETH опережает BTC → деньги в альтах.
    # Штрафы применяются только если eth_corr НЕ штрафовал (избегаем двойного штрафа
    # за одно и то же условие «ETH медвежий»).

    eth_str_rs = macro_filter.get("eth_structure", {})
    btc_str_rs = macro_filter.get("btc_structure", {})
    _eth_corr_penalized = breakdown.get("eth_corr", "0").startswith("-")

    if eth_str_rs and btc_str_rs and symbol not in ("BTCUSDT", "ETHUSDT"):
        eth_1h_rs = eth_str_rs.get("1h_structure", "")
        btc_1h_rs = btc_str_rs.get("1h_structure", "")

        eth_up   = eth_1h_rs == "TRENDING_UP"
        eth_down = eth_1h_rs == "TRENDING_DOWN"
        btc_up   = btc_1h_rs == "TRENDING_UP"
        btc_down = btc_1h_rs == "TRENDING_DOWN"

        if is_long and eth_down and btc_up:
            if not _eth_corr_penalized:
                score -= 10
                breakdown["eth_btc_rs"] = (
                    f"-10 (ETH↓ BTC↑ — ликвидность уходит из альтов в BTC, "
                    f"лонг против течения)"
                )
            else:
                breakdown["eth_btc_rs"] = (
                    f"0 (ETH↓ BTC↑ — штраф уже учтён в eth_corr)"
                )
        elif is_long and eth_up and btc_up:
            score += 4
            breakdown["eth_btc_rs"] = (
                f"+4 (ETH↑ BTC↑ — ликвидность в альтах, деньги работают)"
            )
        elif is_long and eth_up and btc_down:
            score += 3
            breakdown["eth_btc_rs"] = (
                f"+3 (ETH держится при слабом BTC — альты показывают силу)"
            )
        elif is_short and eth_down and btc_down:
            score += 4
            breakdown["eth_btc_rs"] = (
                f"+4 (ETH↓ BTC↓ — рынок слабый, шорт альта подтверждён)"
            )
        elif is_short and eth_up and btc_down:
            if not _eth_corr_penalized:
                score -= 6
                breakdown["eth_btc_rs"] = (
                    f"-6 (ETH↑ BTC↓ — ETH тянет альты вверх, шорт против потока)"
                )
            else:
                breakdown["eth_btc_rs"] = (
                    f"0 (ETH↑ BTC↓ — штраф уже учтён в eth_corr)"
                )
        else:
            breakdown["eth_btc_rs"] = (
                f"0 (ETH:{eth_1h_rs}/BTC:{btc_1h_rs} — нейтрально)"
            )

    # ── GAMMA PINS (магнитные уровни — круглые числа) ────────
    # Крупные игроки через опционы «прижимают» цену к круглым числам.
    # В 0.3% от такого уровня цена будет «пилить» — плохая точка входа.

    cur_price              = context["current_price"]
    round_level, dist_pct  = _nearest_round_level(cur_price)
    if dist_pct <= 0.3:
        score -= 6
        breakdown["gamma_pin"] = (
            f"-6 (цена {cur_price} в {dist_pct:.2f}% от уровня {round_level} "
            f"— магнитный уровень, зона манипуляций)"
        )
    else:
        breakdown["gamma_pin"] = f"0 (нет магнита: ближайший {round_level} ({dist_pct:.1f}% далеко))"

    # ── LIQUIDATION EXHAUSTION ────────────────────────────────
    # Если ликвидации лонгов > 5% общего объёма за 15 мин —
    # «те кого надо было смыть, уже смыты». Давление снято — хороший вход в лонг.
    # Зеркально: ликвидации шортов > 5% = сквиз завершён, хороший вход в шорт.

    if orderflow:
        liq_data      = orderflow.get("liquidations", {})
        cvd_data      = orderflow.get("cvd", {})
        long_liq_vol  = float(liq_data.get("long_liq_vol",  0) or 0)
        short_liq_vol = float(liq_data.get("short_liq_vol", 0) or 0)
        buy_vol       = float(cvd_data.get("buy_vol",  0) or 0)
        sell_vol      = float(cvd_data.get("sell_vol", 0) or 0)
        total_vol     = buy_vol + sell_vol

        if total_vol > 0:
            long_liq_pct  = long_liq_vol  / total_vol * 100
            short_liq_pct = short_liq_vol / total_vol * 100

            if is_long and long_liq_pct >= 5:
                score += 8
                breakdown["liq_exhaustion"] = (
                    f"+8 (Истощение продавцов: ликвид. лонгов "
                    f"{long_liq_pct:.1f}% объёма — давление снято)"
                )
            elif is_short and short_liq_pct >= 5:
                score += 8
                breakdown["liq_exhaustion"] = (
                    f"+8 (Истощение покупателей: ликвид. шортов "
                    f"{short_liq_pct:.1f}% объёма — сквиз завершён)"
                )
            else:
                breakdown["liq_exhaustion"] = (
                    f"0 (ликв.: лонги {long_liq_pct:.1f}%, шорты {short_liq_pct:.1f}%)"
                )

    # ── LIQUIDATION CLUSTERS (Stop Hunt / Sweep & Reclaim) ───
    # Зоны максимальной концентрации принудительных ликвидаций —
    # «охотничьи угодья» маркет-мейкеров. Два сценария:
    # 1. МАГНИТ: цена движется к кластеру → давление в его сторону.
    # 2. SWEEP: цена только что прошла через кластер + CVD подтверждает поглощение →
    #    слабые руки выбиты, пути движению нет — вход вместе с крупным игроком.
    if orderflow:
        clusters = orderflow.get("liquidation_clusters", [])
        liq_cluster_logged = False
        for cluster in clusters:
            if liq_cluster_logged:
                break
            cl_price = cluster.get("price", 0)
            cl_vol   = cluster.get("volume_usdt", 0)
            dominant = cluster.get("dominant", "")
            if not cl_price or cl_price <= 0:
                continue
            dist = abs(context["current_price"] - cl_price) / cl_price

            # SWEEP & RECLAIM: цена в зоне кластера + CVD подтверждает поглощение
            if dist <= 0.003:
                if (is_long and dominant == "LONG_LIQ"
                        and cl_price < context["current_price"]
                        and cvd_div == "BULLISH"):
                    score += 15
                    breakdown["liq_sweep"] = (
                        f"+15 (SWEEP RECLAIM: лонги ликвидированы на {cl_price} "
                        f"(${cl_vol/1000:.1f}K), CVD бычий — поглощение подтверждено)"
                    )
                    liq_cluster_logged = True
                elif (is_short and dominant == "SHORT_LIQ"
                      and cl_price > context["current_price"]
                      and cvd_div == "BEARISH"):
                    score += 15
                    breakdown["liq_sweep"] = (
                        f"+15 (SWEEP RECLAIM: шорты ликвидированы на {cl_price} "
                        f"(${cl_vol/1000:.1f}K), CVD медвежий — поглощение подтверждено)"
                    )
                    liq_cluster_logged = True
                else:
                    breakdown["liq_sweep"] = (
                        f"0 (кластер {cl_price} рядом, но CVD не подтверждает поглощение)"
                    )
                    liq_cluster_logged = True

            # МАГНИТ: цена движется к кластеру (0.3%–1.5%)
            elif 0.003 < dist <= 0.015 and not liq_cluster_logged:
                score += 5
                breakdown["liq_magnet"] = (
                    f"+5 (Магнит: кластер ликвидаций ${cl_vol/1000:.1f}K на {cl_price} "
                    f"— цена притягивается)"
                )
                liq_cluster_logged = True

        if not liq_cluster_logged and clusters:
            breakdown["liq_cluster"] = f"0 (кластеры далеко от текущей цены)"

    # ── VELOCITY DIVERGENCE ───────────────────────────────────
    # OI velocity (15м) >> Price velocity (15м) = крупный игрок тормозит движение.
    # Соотношение 10x+ = явный сигнал скрытого продавца/покупателя.

    if orderflow:
        oi_vel_vd    = context["oi"].get("velocity_15m", 0.0) or 0.0
        price_vel_vd = abs(float(orderflow.get("cvd", {}).get("price_change_pct", 0) or 0))

        if abs(oi_vel_vd) >= 3.0 and price_vel_vd > 0.05:
            div_ratio = abs(oi_vel_vd) / price_vel_vd
            if div_ratio >= 10:
                # OI в направлении сигнала, а цена едва движется → кто-то давит
                if (is_long and oi_vel_vd > 0) or (is_short and oi_vel_vd < 0):
                    score -= 10
                    breakdown["vel_divergence"] = (
                        f"-10 (Velocity Divergence: OI {oi_vel_vd:+.1f}%/15м vs "
                        f"цена {price_vel_vd:.2f}% — ratio {div_ratio:.0f}x, "
                        f"крупный игрок подавляет движение)"
                    )
                else:
                    breakdown["vel_divergence"] = f"0 (vel div {div_ratio:.1f}x — OI против сигнала)"
            else:
                breakdown["vel_divergence"] = f"0 (OI/price ratio {div_ratio:.1f}x — норма)"
        elif abs(oi_vel_vd) >= 3.0 and price_vel_vd <= 0.05:
            # OI сильно движется, цена стоит — экстремальный случай
            if (is_long and oi_vel_vd > 0) or (is_short and oi_vel_vd < 0):
                score -= 10
                breakdown["vel_divergence"] = (
                    f"-10 (Velocity Divergence: OI {oi_vel_vd:+.1f}%/15м при цене ≈0 "
                    f"— движение полностью подавлено)"
                )
            else:
                breakdown["vel_divergence"] = "0 (OI velocity без движения цены — нейтрально)"
        else:
            breakdown["vel_divergence"] = f"0 (OI {oi_vel_vd:+.1f}%/15м — нет дивергенции)"

    # ── PRICE STALLING (айсберг-заявки) ─────────────────────
    # Цена топчется в узком диапазоне при аномальном объёме →
    # крупный игрок «поглощает» рыночные ордера невидимой заявкой.
    # BULLISH застой у дна: покупатель накапливает, готовится к росту.
    # BEARISH застой у потолка: продавец накапливает, готовится к падению.

    for _tf_ps in ("15m", "1h"):
        ps = tfa[_tf_ps].get("price_stalling", {})
        if not ps.get("detected"):
            continue
        ps_type  = ps.get("type", "NEUTRAL")
        ps_vol   = ps.get("vol_ratio", 0)
        ps_level = ps.get("level", 0)
        if is_long and ps_type == "BULLISH":
            score += 8
            breakdown["price_stalling"] = (
                f"+8 (Айсберг BULLISH на {_tf_ps.upper()}: застой у {ps_level} "
                f"с объёмом ×{ps_vol} — крупный покупатель поглощает продажи)"
            )
            break
        elif is_short and ps_type == "BEARISH":
            score += 8
            breakdown["price_stalling"] = (
                f"+8 (Айсберг BEARISH на {_tf_ps.upper()}: застой у {ps_level} "
                f"с объёмом ×{ps_vol} — крупный продавец поглощает покупки)"
            )
            break
        elif ps_type == "NEUTRAL":
            breakdown["price_stalling"] = f"0 (нейтральный застой у {ps_level})"
            break

    # ── RECLAIM PATTERN (V-разворот / ложный пробой) ─────────
    # Bullish Reclaim: пробой вниз + быстрый возврат выше уровня →
    #   стопы собраны, шорты в минусе, высокая вероятность роста.
    # Bearish Reclaim: пробой вверх + быстрый возврат ниже уровня →
    #   лонги пойманы, высокая вероятность падения.

    reclaim_15m = tfa["15m"].get("reclaim", {})
    reclaim_1h  = tfa["1h"].get("reclaim",  {})

    if is_long:
        if reclaim_15m.get("bullish") or reclaim_1h.get("bullish"):
            tf_rc = "15M" if reclaim_15m.get("bullish") else "1H"
            score += 9
            breakdown["reclaim"] = (
                f"+9 (Bullish Reclaim на {tf_rc} — ложный пробой вниз + возврат, "
                f"стопы собраны, вероятен рост)"
            )
        elif reclaim_15m.get("bearish"):
            score -= 6
            breakdown["reclaim"] = "-6 (Bearish Reclaim на 15M — ложный пробой вверх, лонги в ловушке)"
        else:
            breakdown["reclaim"] = "0 (Reclaim не обнаружен)"
    elif is_short:
        if reclaim_15m.get("bearish") or reclaim_1h.get("bearish"):
            tf_rc = "15M" if reclaim_15m.get("bearish") else "1H"
            score += 9
            breakdown["reclaim"] = (
                f"+9 (Bearish Reclaim на {tf_rc} — ложный пробой вверх + возврат, "
                f"стопы собраны, вероятно падение)"
            )
        elif reclaim_15m.get("bullish"):
            # ЖЁСТКИЙ БЛОК: Bullish Reclaim 15M при SHORT-сигнале.
            # WR=0% из 4 случаев (анализ 02-07 апреля 2026).
            # Рынок уже сломал структуру вверх — шорты попадают в ловушку.
            breakdown["HARD_BLOCK"] = (
                "БЛОК: Bullish Reclaim 15M — структура сломала вниз и вернулась вверх, "
                "шорты в ловушке (WR=0%)"
            )
            breakdown["TOTAL"]        = 0
            breakdown["MIN_REQUIRED"] = MIN_SCORE
            breakdown["PASS"]         = False
            return 0, breakdown
        else:
            breakdown["reclaim"] = "0 (Reclaim не обнаружен)"

    # ── BREAKOUT RETEST (Reclaim Entry — ретест уровня у EMA) ────────
    # Цена пробила уровень → вернулась к нему → отскочила у EMA9/EMA20.
    # Стоп за EMA/уровень вместо «за хай» → в 2× короче → R:R ~4.5.
    # Применяется для LONG и SHORT, приоритет 15M над 1H.

    br_15m = tfa["15m"].get("breakout_retest", {})
    br_1h  = tfa["1h"].get("breakout_retest",  {})

    if is_long:
        if br_15m.get("bullish") or br_1h.get("bullish"):
            tf_br = "15M" if br_15m.get("bullish") else "1H"
            br    = br_15m if br_15m.get("bullish") else br_1h
            score += 10
            breakdown["breakout_retest"] = (
                f"+10 (Reclaim Entry {tf_br}: ретест {br.get('level')} "
                f"у EMA9={br.get('ema9')} — короткий SL, R:R ~4.5)"
            )
        elif br_15m.get("bearish"):
            score -= 5
            breakdown["breakout_retest"] = (
                "-5 (Bearish retest на 15M — уровень отбивает вниз, против лонга)"
            )
        else:
            breakdown["breakout_retest"] = "0 (нет ретеста уровня пробоя)"
    elif is_short:
        if br_15m.get("bearish") or br_1h.get("bearish"):
            tf_br = "15M" if br_15m.get("bearish") else "1H"
            br    = br_15m if br_15m.get("bearish") else br_1h
            score += 10
            breakdown["breakout_retest"] = (
                f"+10 (Reclaim Entry {tf_br}: ретест {br.get('level')} "
                f"у EMA9={br.get('ema9')} — короткий SL, R:R ~4.5)"
            )
        elif br_15m.get("bullish"):
            score -= 5
            breakdown["breakout_retest"] = (
                "-5 (Bullish retest на 15M — уровень поддерживает вверх, против шорта)"
            )
        else:
            breakdown["breakout_retest"] = "0 (нет ретеста уровня пробоя)"

    # ── TREND FATIGUE (дивергенция наклонов EMA9) ─────────────────────
    # Быстрый наклон EMA9 (5 свечей) снизился, пока медленный (20 свечей) ещё растёт
    # = импульс угасает. Входить «второй волной» — покупать хвост.
    # BULL_FATIGUE → штраф LONG. BEAR_FATIGUE → штраф SHORT.
    # ЖЁСТКИЙ БЛОК при TREND_FOLLOWING + усталость на 4H:
    #   WR=0% из 7 случаев (анализ 02-07 апреля 2026).
    # Проверяем 1H и 4H (более значимый из двух).

    fat_1h = tfa["1h"].get("trend_fatigue", {}) or {}
    fat_4h = tfa["4h"].get("trend_fatigue", {}) or {}
    strat_for_fatigue = analysis.get("strategy", "")

    if is_long:
        if fat_4h.get("detected") and fat_4h.get("type") == "BULL_FATIGUE":
            if strat_for_fatigue == "TREND_FOLLOWING":
                breakdown["HARD_BLOCK"] = (
                    f"БЛОК: BULL_FATIGUE 4H ({fat_4h['fast_slope']:+.3f}% vs {fat_4h['slow_slope']:+.3f}%) "
                    f"+ TREND_FOLLOWING — WR=0%, импульс угас, не входить"
                )
                breakdown["TOTAL"]        = 0
                breakdown["MIN_REQUIRED"] = MIN_SCORE
                breakdown["PASS"]         = False
                return 0, breakdown
            score -= 10
            breakdown["trend_fatigue"] = (
                f"-10 (BULL_FATIGUE 4H: быстрый наклон EMA9 {fat_4h['fast_slope']:+.3f}% "
                f"vs медленный {fat_4h['slow_slope']:+.3f}% — импульс угасает на 4H)"
            )
        elif fat_1h.get("detected") and fat_1h.get("type") == "BULL_FATIGUE":
            score -= 6
            breakdown["trend_fatigue"] = (
                f"-6 (BULL_FATIGUE 1H: быстрый наклон EMA9 {fat_1h['fast_slope']:+.3f}% "
                f"vs медленный {fat_1h['slow_slope']:+.3f}% — импульс угасает на 1H)"
            )
        else:
            fs = fat_1h.get("fast_slope", 0)
            ss = fat_1h.get("slow_slope", 0)
            breakdown["trend_fatigue"] = f"0 (EMA9 slope 1H: fast={fs:+.3f}% slow={ss:+.3f}%)"
    elif is_short:
        if fat_4h.get("detected") and fat_4h.get("type") == "BEAR_FATIGUE":
            if strat_for_fatigue == "TREND_FOLLOWING":
                breakdown["HARD_BLOCK"] = (
                    f"БЛОК: BEAR_FATIGUE 4H ({fat_4h['fast_slope']:+.3f}% vs {fat_4h['slow_slope']:+.3f}%) "
                    f"+ TREND_FOLLOWING — WR=0%, давление угасло, не входить"
                )
                breakdown["TOTAL"]        = 0
                breakdown["MIN_REQUIRED"] = MIN_SCORE
                breakdown["PASS"]         = False
                return 0, breakdown
            score -= 10
            breakdown["trend_fatigue"] = (
                f"-10 (BEAR_FATIGUE 4H: быстрый наклон EMA9 {fat_4h['fast_slope']:+.3f}% "
                f"vs медленный {fat_4h['slow_slope']:+.3f}% — давление снижается на 4H)"
            )
        elif fat_1h.get("detected") and fat_1h.get("type") == "BEAR_FATIGUE":
            score -= 6
            breakdown["trend_fatigue"] = (
                f"-6 (BEAR_FATIGUE 1H: быстрый наклон EMA9 {fat_1h['fast_slope']:+.3f}% "
                f"vs медленный {fat_1h['slow_slope']:+.3f}% — давление снижается на 1H)"
            )
        else:
            fs = fat_1h.get("fast_slope", 0)
            ss = fat_1h.get("slow_slope", 0)
            breakdown["trend_fatigue"] = f"0 (EMA9 slope 1H: fast={fs:+.3f}% slow={ss:+.3f}%)"

    # ── BETA-ГРУППИРОВКА (F&G чувствительность) ──────────────
    # High-Beta альты летают в обе стороны сильнее BTC.
    # В страхе (F&G<30) они падают жёстче — высокий риск.
    # В жадности (F&G>70) они растут быстрее — дополнительный потенциал.
    # Low-Beta первыми показывают разворот при страхе.

    beta_map = macro_filter.get("beta_map", {})
    beta     = beta_map.get(symbol, "LOW")
    fg_val   = int(macro_filter.get("fear_greed", {}).get("value", 50) or 50)

    if is_long or is_short:
        if beta == "HIGH" and fg_val < 30:
            score -= 7
            breakdown["beta"] = (
                f"-7 (High-Beta {symbol} при F&G={fg_val} (страх) — "
                f"высокий риск резкого движения против)"
            )
        elif beta == "HIGH" and fg_val > 70:
            score += 5
            breakdown["beta"] = (
                f"+5 (High-Beta {symbol} при F&G={fg_val} (жадность) — "
                f"сильные альты, дополнительный потенциал)"
            )
        elif beta == "LOW" and fg_val < 30 and is_long:
            score += 3
            breakdown["beta"] = (
                f"+3 (Low-Beta {symbol} при страхе F&G={fg_val} — "
                f"первым показывает силу при развороте)"
            )
        else:
            breakdown["beta"] = f"0 (Beta={beta}, F&G={fg_val})"

    # ── CLIMAX DETECTOR (Blow-off Top) ───────────────────────────
    # Объём 5x+ при RSI > 78 = кульминация, все «жадные» уже купили.
    # HARD_BLOCK на лонг: рынок вот-вот развернётся или уйдёт в долгую пилу.
    # Зеркально: BEAR_CLIMAX = кульминация продаж, HARD_BLOCK на шорт.
    climax_15m = tfa["15m"].get("climax", {})
    if climax_15m.get("detected"):
        climax_type = climax_15m.get("type", "")
        c_vol  = climax_15m.get("vol_ratio", 0)
        c_rsi  = climax_15m.get("rsi", 0)
        if is_long and climax_type == "BULL_CLIMAX":
            breakdown["HARD_BLOCK"] = (
                f"БЛОК: Blow-off Top на 15M — объём ×{c_vol} среднего, RSI={c_rsi} "
                f"(перекупленность + кульминация, ловушка для жадных)"
            )
            breakdown["TOTAL"]        = 0
            breakdown["MIN_REQUIRED"] = MIN_SCORE
            breakdown["PASS"]         = False
            return 0, breakdown
        elif is_short and climax_type == "BEAR_CLIMAX":
            breakdown["HARD_BLOCK"] = (
                f"БЛОК: Bear Climax на 15M — объём ×{c_vol} среднего, RSI={c_rsi} "
                f"(перепроданность + кульминация продаж, шорт на дне)"
            )
            breakdown["TOTAL"]        = 0
            breakdown["MIN_REQUIRED"] = MIN_SCORE
            breakdown["PASS"]         = False
            return 0, breakdown
        else:
            breakdown["climax"] = (
                f"0 (Climax {climax_type} — противоположно направлению, игнорируем)"
            )
    else:
        breakdown["climax"] = "0 (нет кульминации объёма)"

    # ── VOLATILITY CLIMAX (ATR spike) ────────────────────────────────
    # ATR текущей 15M свечи >= 3× среднего за 24ч = «кульминация волатильности».
    # Покупать на пике паники = гарантировать худший fill и немедленный откат.
    # HARD_BLOCK для LONG. Для SHORT — мягкий штраф (риск V-разворота).

    vol_clx = tfa["15m"].get("vol_climax", {})
    if vol_clx.get("detected"):
        vc_ratio = vol_clx.get("tr_ratio", 0)
        vc_dir   = vol_clx.get("direction", "")
        if is_long:
            breakdown["HARD_BLOCK"] = (
                f"БЛОК: Volatility Climax 15M — ATR ×{vc_ratio} среднего за 24ч "
                f"(свеча {vc_dir}) — рынок перегрет, не покупай в панике"
            )
            breakdown["TOTAL"]        = 0
            breakdown["MIN_REQUIRED"] = MIN_SCORE
            breakdown["PASS"]         = False
            return 0, breakdown
        elif is_short and vc_dir == "DOWN":
            # Шорт в капитуляцию — риск V-разворота
            score -= 10
            breakdown["vol_climax"] = (
                f"-10 (Volatility Climax DOWN ×{vc_ratio} — "
                f"шорт в капитуляцию, риск V-разворота)"
            )
        else:
            breakdown["vol_climax"] = (
                f"0 (Vol Climax {vc_dir} ×{vc_ratio} — не мешает шорту)"
            )
    else:
        vc_r = vol_clx.get("tr_ratio", 0)
        breakdown["vol_climax"] = f"0 (ATR ratio={vc_r:.2f} — нет кульминации)"

    # ── FUNDING CONVERGENCE (парадоксальный рост/падение) ─────────
    # «Парадоксальный рост»: цена идёт ВВЕРХ, а funding СНИЖАЕТСЯ —
    # большинство шортит это движение. Их стопы подтолкнут цену выше.
    # Зеркально для шорта: цена падает, funding растёт (лонгисты упорствуют).
    # Используем историю funding: сравниваем текущий с 2-3 периодами назад.

    funding_history = context.get("funding", {}).get("history", [])
    if len(funding_history) >= 4 and entry and entry > 0:
        funding_now  = float(funding_history[-1])
        funding_prev = float(funding_history[-4])   # ~24h назад (3 × 8h периода)
        funding_trend_down = funding_now < funding_prev - 0.002   # снизился на 0.002%+
        funding_trend_up   = funding_now > funding_prev + 0.002   # вырос на 0.002%+

        price_rising  = price_mom >  0.3
        price_falling = price_mom < -0.3

        if is_long and price_rising and funding_trend_down:
            score += 8
            breakdown["funding_conv"] = (
                f"+8 (Парадоксальный рост: цена↑ + funding↓ "
                f"({funding_prev:.4f}→{funding_now:.4f}) — "
                f"большинство шортит движение, сквиз впереди)"
            )
        elif is_short and price_falling and funding_trend_up:
            score += 8
            breakdown["funding_conv"] = (
                f"+8 (Парадоксальное падение: цена↓ + funding↑ "
                f"({funding_prev:.4f}→{funding_now:.4f}) — "
                f"лонгисты держат убыток, каскад ликвидаций впереди)"
            )
        elif is_long and price_rising and funding_trend_up:
            score -= 4
            breakdown["funding_conv"] = (
                f"-4 (Подтверждённый рост: цена↑ + funding↑ — "
                f"лонги платят дорого, движение может выдохнуться)"
            )
        else:
            breakdown["funding_conv"] = (
                f"0 (funding trend нейтральный: {funding_prev:.4f}→{funding_now:.4f})"
            )

    # ── REGIME SWITCHING (соответствие стратегии режиму рынка) ───
    # Стратегия должна соответствовать текущему рыночному режиму.
    # TREND_FOLLOWING в боковике = 50/50, плохое ожидание.
    # RANGE_TRADING в тренде = постоянные стопы на ложных разворотах.
    # BREAKOUT из боковика = лучший сценарий (низкая волатильность + пробой).

    adx_1h      = tfa["1h"].get("adx", 0)
    struct_1h_r = tfa["1h"]["structure"]
    struct_4h_r = tfa["4h"]["structure"]

    trending_1h_r = struct_1h_r in ("TRENDING_UP", "TRENDING_DOWN")
    trending_4h_r = struct_4h_r in ("TRENDING_UP", "TRENDING_DOWN")
    ranging_1h_r  = struct_1h_r == "RANGING"
    ranging_4h_r  = struct_4h_r == "RANGING"

    if (trending_1h_r or trending_4h_r) and adx_1h >= 25:
        market_regime = "TRENDING"
    elif ranging_1h_r and ranging_4h_r:
        market_regime = "RANGING"
    else:
        market_regime = "MIXED"

    strat_r = analysis.get("strategy", "")

    if strat_r == "TREND_FOLLOWING":
        if market_regime == "TRENDING":
            score += 6
            breakdown["regime"] = (
                f"+6 (Режим TRENDING + TREND_FOLLOWING — стратегия соответствует рынку, "
                f"ADX={adx_1h:.0f})"
            )
        elif market_regime == "RANGING":
            score -= 12
            breakdown["regime"] = (
                f"-12 (TREND_FOLLOWING в боковом рынке RANGING — "
                f"ожидание 50/50, ADX={adx_1h:.0f})"
            )
        else:
            breakdown["regime"] = f"0 (TREND_FOLLOWING, режим MIXED, ADX={adx_1h:.0f})"

    elif strat_r == "RANGE_TRADING":
        if market_regime == "RANGING":
            score += 5
            breakdown["regime"] = (
                f"+5 (Режим RANGING + RANGE_TRADING — стратегия соответствует рынку)"
            )
        elif market_regime == "TRENDING":
            score -= 10
            breakdown["regime"] = (
                f"-10 (RANGE_TRADING в тренде — стопы на каждом HH/LL, "
                f"ADX={adx_1h:.0f})"
            )
        else:
            breakdown["regime"] = f"0 (RANGE_TRADING, режим MIXED)"

    elif strat_r == "BREAKOUT":
        if market_regime == "RANGING":
            score += 5
            breakdown["regime"] = (
                f"+5 (BREAKOUT из боковика — наилучший сценарий, "
                f"накопленная энергия)"
            )
        elif market_regime == "TRENDING":
            score -= 5
            breakdown["regime"] = (
                f"-5 (BREAKOUT в тренде — вероятно запоздалый вход, "
                f"ADX={adx_1h:.0f})"
            )
        else:
            breakdown["regime"] = f"0 (BREAKOUT, режим MIXED)"

    else:
        breakdown["regime"] = f"0 (стратегия {strat_r!r}, режим {market_regime})"

    # ── WASH TRADING DETECTOR ────────────────────────────────────
    # Если объём вырос в 3x+, а кол-во сделок — нет (мало очень крупных ордеров),
    # это признак манипуляции: круговые сделки одного бота.
    # Объёмные сигналы (Price Stalling, Volume Absorption) теряют смысл.

    wash = tfa["15m"].get("wash_trading", {})
    if wash.get("detected"):
        w_vol  = wash.get("vol_ratio", 0)
        w_tc   = wash.get("tc_ratio", 0)
        w_size = wash.get("size_ratio", 0)
        score -= 8
        breakdown["wash_trading"] = (
            f"-8 (Wash Trading: объём ×{w_vol} при сделках ×{w_tc} "
            f"— средняя сделка ×{w_size} нормы, искусственный объём)"
        )
        # Дополнительный штраф если объёмные сигналы уже добавили баллы
        vol_based_bonus = (
            ("price_stalling"  in breakdown and "+8" in breakdown.get("price_stalling", "")) or
            ("vol_absorption"  in breakdown and "+7" in breakdown.get("vol_absorption", ""))
        )
        if vol_based_bonus:
            score -= 5
            breakdown["wash_trading"] += " | -5 доп. (объёмные сигналы на фиктивном объёме)"
    else:
        w_vol = wash.get("vol_ratio", 0)
        w_tc  = wash.get("tc_ratio", 0)
        breakdown["wash_trading"] = f"0 (объём ×{w_vol:.1f}, сделки ×{w_tc:.1f} — нет манипуляции)"

    # ── HURST EXPONENT (персистентность рынка) ───────────────────
    # H > 0.6 → тренд персистентен: трендовые стратегии в приоритете.
    # H < 0.4 → рынок антиперсистентен (возврат к среднему): диапазонные стратегии.
    # H ≈ 0.5 → случайное блуждание: ни одна стратегия не имеет преимущества.

    hurst_1h = tfa["1h"].get("hurst", 0.5) or 0.5
    strat_h  = analysis.get("strategy", "")

    if strat_h == "TREND_FOLLOWING":
        if hurst_1h > 0.6:
            score += 6
            breakdown["hurst"] = (
                f"+6 (Hurst={hurst_1h} > 0.6 — персистентный рынок, "
                f"TREND_FOLLOWING в своей стихии)"
            )
        elif hurst_1h < 0.4:
            # ЖЁСТКИЙ БЛОК: антиперсистентный рынок + TREND_FOLLOWING.
            # Hurst < 0.4 означает возврат к среднему — прямая противоположность
            # трендовой стратегии. WR=18% (анализ 02-07.04.2026).
            breakdown["HARD_BLOCK"] = (
                f"БЛОК: Hurst={hurst_1h} < 0.4 — антиперсистентный рынок, "
                f"TREND_FOLLOWING не имеет статистического преимущества"
            )
            breakdown["TOTAL"]        = 0
            breakdown["MIN_REQUIRED"] = MIN_SCORE
            breakdown["PASS"]         = False
            return 0, breakdown
        elif 0.45 <= hurst_1h <= 0.55:
            score -= 5
            breakdown["hurst"] = (
                f"-5 (Hurst={hurst_1h} ≈ 0.5 — случайное блуждание, "
                f"нет преимущества)"
            )
        else:
            breakdown["hurst"] = f"0 (Hurst={hurst_1h} — нейтрально)"

    elif strat_h == "RANGE_TRADING":
        if hurst_1h < 0.4:
            score += 5
            breakdown["hurst"] = (
                f"+5 (Hurst={hurst_1h} < 0.4 — антиперсистентный рынок, "
                f"RANGE_TRADING в своей стихии)"
            )
        elif hurst_1h > 0.6:
            score -= 8
            breakdown["hurst"] = (
                f"-8 (Hurst={hurst_1h} > 0.6 — персистентный тренд, "
                f"RANGE_TRADING против режима)"
            )
        elif 0.45 <= hurst_1h <= 0.55:
            score -= 5
            breakdown["hurst"] = (
                f"-5 (Hurst={hurst_1h} ≈ 0.5 — случайное блуждание, "
                f"нет преимущества)"
            )
        else:
            breakdown["hurst"] = f"0 (Hurst={hurst_1h} — нейтрально)"

    elif strat_h == "BREAKOUT":
        if hurst_1h < 0.4:
            score += 4
            breakdown["hurst"] = (
                f"+4 (Hurst={hurst_1h} < 0.4 — рынок накопил энергию, "
                f"BREAKOUT из антиперсистентного режима — взрывной потенциал)"
            )
        elif hurst_1h > 0.6:
            score -= 4
            breakdown["hurst"] = (
                f"-4 (Hurst={hurst_1h} > 0.6 — тренд уже активен, "
                f"BREAKOUT может быть поздним входом)"
            )
        elif 0.45 <= hurst_1h <= 0.55:
            score -= 4
            breakdown["hurst"] = (
                f"-4 (Hurst={hurst_1h} ≈ 0.5 — случайное блуждание, "
                f"BREAKOUT без структуры)"
            )
        else:
            breakdown["hurst"] = f"0 (Hurst={hurst_1h} — нейтрально)"

    else:
        breakdown["hurst"] = f"0 (Hurst={hurst_1h}, стратегия {strat_h!r})"

    # ── TREND ENTROPY (шумность тренда) ──────────────────────────────
    # Если тени свечей сильно превышают тела — тренд «грязный»:
    # стоп будет выбиваться шумом при каждом откате.
    # Особенно критично для TREND_FOLLOWING и BREAKOUT.
    # Чистый тренд (entropy < 0.5) = тела доминируют = институционалы управляют.

    ent_1h = tfa["1h"].get("trend_entropy", 1.0) or 1.0
    ent_4h = tfa["4h"].get("trend_entropy", 1.0) or 1.0
    ent_avg = round((ent_1h + ent_4h) / 2, 3)

    if strat_r in ("TREND_FOLLOWING", "BREAKOUT"):
        if ent_avg > 2.5:
            score -= 12
            breakdown["trend_entropy"] = (
                f"-12 (Entropy={ent_avg} > 2.5 — хаос, тени в {ent_avg:.1f}× тел, "
                f"{strat_r} убыточен в этом режиме)"
            )
        elif ent_avg > 1.5:
            score -= 7
            breakdown["trend_entropy"] = (
                f"-7 (Entropy={ent_avg} > 1.5 — шумный рынок, тени доминируют, "
                f"стоп будет выбит шумом)"
            )
        elif ent_avg < 0.5:
            score += 5
            breakdown["trend_entropy"] = (
                f"+5 (Entropy={ent_avg} < 0.5 — чистый тренд, тела доминируют, "
                f"институционалы в контроле)"
            )
        else:
            breakdown["trend_entropy"] = f"0 (Entropy={ent_avg} — нормальный рынок)"
    else:
        breakdown["trend_entropy"] = f"0 (Entropy={ent_avg}, стратегия {strat_r!r})"

    # ── RECURSIVE RISK MANAGER (реалтайм-снижение веса паттернов) ───
    # Если стратегия сегодня дала 2+ стопа — рынок не подходит для
    # этого паттерна прямо сейчас. Снижаем score, не ждём daily self-анализа.
    # 2 стопа → -15%, 3+ стопа → -30%. Применяется к итоговому score.

    if strat_r:
        stops_today = get_strategy_stops_today(strat_r)
        if stops_today >= 2 and strat_r == "TREND_FOLLOWING":
            # ЖЁСТКИЙ БЛОК: 2+ стопа сегодня по TREND_FOLLOWING — WR=0% (анализ 02-07.04.2026).
            # RANGE_TRADING оставляем мягкий штраф — у него другой профиль.
            breakdown["HARD_BLOCK"] = (
                f"БЛОК: {strat_r} — {stops_today} стоп(а) сегодня, "
                f"паттерн не работает в текущем режиме рынка (WR=0%)"
            )
            breakdown["TOTAL"]        = 0
            breakdown["MIN_REQUIRED"] = MIN_SCORE
            breakdown["PASS"]         = False
            return 0, breakdown
        elif stops_today >= 3:
            adj = int(score * 0.30)
            score -= adj
            breakdown["recursive_risk"] = (
                f"-{adj} (-30%, {strat_r}: {stops_today} стопа сегодня — "
                f"паттерн не работает на текущем рынке)"
            )
        elif stops_today == 2:
            adj = int(score * 0.15)
            score -= adj
            breakdown["recursive_risk"] = (
                f"-{adj} (-15%, {strat_r}: {stops_today} стопа сегодня — "
                f"снижаем вес паттерна)"
            )
        else:
            breakdown["recursive_risk"] = (
                f"0 ({strat_r}: {stops_today} стоп(а) за 24ч — без коррекции)"
            )

    # ── MONDAY HIGH/LOW (недельные пиводты) ───────────────────────
    # Monday High/Low — магнитные уровни для всей недели.
    # Ретест Monday_Low во вт-чт → ждём отскока (LONG бонус).
    # Закрепление ниже Monday_Low → Bearish тренд недели (SHORT бонус).
    # Ретест Monday_High → зона сопротивления (SHORT бонус / LONG штраф).

    monday = context.get("monday_levels")
    cur_p  = context["current_price"]
    if monday and cur_p > 0:
        mon_high = monday.get("high", 0)
        mon_low  = monday.get("low",  0)
        now_wd   = datetime.now(timezone.utc).weekday()  # 0=Mon, 6=Sun

        if mon_high > 0 and mon_low > 0:
            d_high = (cur_p - mon_high) / mon_high * 100   # + above, - below
            d_low  = (cur_p - mon_low)  / mon_low  * 100   # + above, - below

            if is_long and 1 <= now_wd <= 4 and -1.0 <= d_low <= 1.0:
                # Цена у Monday_Low во вт-пт → сильный магнит снизу → лонг
                score += 6
                breakdown["monday_levels"] = (
                    f"+6 (Monday Low={mon_low} рядом ({d_low:+.1f}%) вт-пт "
                    f"— магнитный уровень, ожидается отскок)"
                )
            elif is_short and d_low < -1.5:
                # Цена закрепилась ниже Monday_Low → Bearish тренд недели
                score += 5
                breakdown["monday_levels"] = (
                    f"+5 (Цена {d_low:.1f}% ниже Monday Low={mon_low} "
                    f"— медвежий тренд недели подтверждён)"
                )
            elif is_short and -1.0 <= d_high <= 1.5:
                # Цена у Monday_High → сопротивление → шорт у уровня
                score += 5
                breakdown["monday_levels"] = (
                    f"+5 (Monday High={mon_high} рядом ({d_high:+.1f}%) "
                    f"— зона сопротивления, шорт у уровня)"
                )
            elif is_long and -1.0 <= d_high <= 1.5:
                # Цена у Monday_High → лонг в сопротивление → штраф
                score -= 5
                breakdown["monday_levels"] = (
                    f"-5 (Monday High={mon_high} рядом ({d_high:+.1f}%) "
                    f"— магнитное сопротивление, лонг у потолка)"
                )
            elif is_long and d_high > 1.5:
                # Цена выше Monday_High → Bullish тренд недели
                score += 4
                breakdown["monday_levels"] = (
                    f"+4 (Цена {d_high:.1f}% выше Monday High={mon_high} "
                    f"— бычий тренд недели, пробой уровня)"
                )
            else:
                breakdown["monday_levels"] = (
                    f"0 (Monday High={mon_high} ({d_high:+.1f}%), "
                    f"Low={mon_low} ({d_low:+.1f}%))"
                )
    else:
        breakdown["monday_levels"] = "0 (нет данных Monday H/L)"

    # Не даём score уйти в минус
    score = max(0, score)

    # ── ИТОГ ─────────────────────────────────────────────

    # ── TRDR (кросс-биржевые агрегированные данные) ──────────
    # Данные агрегированы по Binance + Bybit + OKX + другим биржам.
    # Охватывают ~75% рынка перп-фьючерсов, точнее чем один Binance.

    trdr = context.get("trdr", {})
    if trdr:
        # OBD Ratio: дисбаланс стакана 0-10% от цены (агрегированный)
        # + = bids доминируют (бычий), - = asks доминируют (медвежий)
        obd_ratio = trdr.get("obd_ratio")
        if obd_ratio is not None:
            if is_long and obd_ratio >= 20:
                score += 6
                breakdown["trdr_obd"] = (
                    f"+6 (OBD Ratio {obd_ratio:+.1f} — bids доминируют кросс-биржево, "
                    f"спрос подтверждён)"
                )
            elif is_short and obd_ratio <= -20:
                score += 6
                breakdown["trdr_obd"] = (
                    f"+6 (OBD Ratio {obd_ratio:+.1f} — asks доминируют кросс-биржево, "
                    f"предложение подтверждено)"
                )
            elif is_long and obd_ratio <= -15:
                score -= 5
                breakdown["trdr_obd"] = (
                    f"-5 (OBD Ratio {obd_ratio:+.1f} — asks давят при попытке лонга)"
                )
            elif is_short and obd_ratio >= 15:
                score -= 5
                breakdown["trdr_obd"] = (
                    f"-5 (OBD Ratio {obd_ratio:+.1f} — bids давят при попытке шорта)"
                )
            else:
                breakdown["trdr_obd"] = f"0 (OBD Ratio {obd_ratio:+.1f} — нейтральный стакан)"

        # Longs/Shorts Ratio: позиционирование толпы (кросс-биржевое)
        # Контрарианский сигнал: толпа слишком одностороння = против неё
        ls_ratio = trdr.get("longs_shorts")
        if ls_ratio is not None:
            if ls_ratio >= 3.5:
                # Толпа перегружена лонгами → шорт-сквиз маловероятен, риск слива
                if is_short:
                    score += 6
                    breakdown["trdr_ls"] = (
                        f"+6 (L/S={ls_ratio:.2f} — толпа экстремально long, "
                        f"шорт против перегруженной толпы)"
                    )
                elif is_long:
                    score -= 5
                    breakdown["trdr_ls"] = (
                        f"-5 (L/S={ls_ratio:.2f} — толпа перегружена лонгами, "
                        f"риск каскадных ликвидаций)"
                    )
            elif ls_ratio <= 0.5:
                # Толпа перегружена шортами → лонг-сквиз вероятен
                if is_long:
                    score += 6
                    breakdown["trdr_ls"] = (
                        f"+6 (L/S={ls_ratio:.2f} — толпа экстремально short, "
                        f"лонг против перегруженной толпы)"
                    )
                elif is_short:
                    score -= 5
                    breakdown["trdr_ls"] = (
                        f"-5 (L/S={ls_ratio:.2f} — толпа перегружена шортами, "
                        f"риск сквиза)"
                    )
            else:
                breakdown["trdr_ls"] = f"0 (L/S={ls_ratio:.2f} — нейтральное позиционирование)"

        # Liquidations 24h (кросс-биржевые): подтверждение очистки рынка
        liq_24h = trdr.get("liquidations")
        if liq_24h and liq_24h > 0:
            # Высокие ликвидации = рынок очищен от слабых рук
            liq_m = liq_24h / 1_000_000
            if liq_m >= 500:  # > $500M ликвидаций за 24ч = экстремум
                if is_long:
                    score += 4
                    breakdown["trdr_liq"] = (
                        f"+4 (Кросс-биржевые ликвидации ${liq_m:.0f}M за 24ч — "
                        f"рынок очищен, потенциал отскока)"
                    )
                else:
                    breakdown["trdr_liq"] = (
                        f"0 (Ликвидации ${liq_m:.0f}M за 24ч — высокие, но шорт)"
                    )
            else:
                breakdown["trdr_liq"] = f"0 (Ликвидации ${liq_m:.0f}M за 24ч — норма)"

        # Volume 24h (из левой панели TRDR): ликвидность пары
        # Высокий объём = рынок ликвидный, BREAKOUT сигналы надёжнее
        # Очень низкий объём = пустышка, BREAKOUT рискованный
        strategy = analysis.get("strategy", "")
        vol_24h = trdr.get("volume_24h")
        if vol_24h is not None:
            vol_m = vol_24h / 1_000_000
            if vol_m >= 500 and strategy == "BREAKOUT":
                score += 4
                breakdown["trdr_vol"] = (
                    f"+4 (Volume 24h ${vol_m:.0f}M — высокая ликвидность, "
                    f"BREAKOUT подтверждён)"
                )
            elif vol_m < 20 and strategy == "BREAKOUT":
                score -= 6
                breakdown["trdr_vol"] = (
                    f"-6 (Volume 24h ${vol_m:.1f}M — слабый объём, "
                    f"BREAKOUT ненадёжен)"
                )
            elif vol_m < 5:
                score -= 3
                breakdown["trdr_vol"] = (
                    f"-3 (Volume 24h ${vol_m:.1f}M — очень низкая ликвидность)"
                )
            else:
                breakdown["trdr_vol"] = f"0 (Volume 24h ${vol_m:.0f}M)"

        # L/S Trend: направление толпы во времени
        # Контрарианский: толпа активно наращивает лонги → рынок перегревается
        ls_trend_data = trdr.get("ls_trend")
        if ls_trend_data:
            direction = ls_trend_data.get("direction", "NEUTRAL")
            ls_val = trdr.get("longs_shorts")
            ls_str = f"L/S={ls_val:.2f}" if ls_val else "L/S=?"
            if direction == "GROWING":
                # Толпа наращивает лонги
                if is_long:
                    score -= 4
                    breakdown["trdr_ls_trend"] = (
                        f"-4 (L/S тренд GROWING — толпа массово заходит в лонги, "
                        f"контрарианский риск)"
                    )
                elif is_short:
                    score += 3
                    breakdown["trdr_ls_trend"] = (
                        f"+3 (L/S тренд GROWING — шорт против толпы, нарастающей в лонги)"
                    )
                else:
                    breakdown["trdr_ls_trend"] = f"0 ({ls_str} тренд GROWING)"
            elif direction == "FALLING":
                # Толпа закрывает лонги / наращивает шорты
                if is_short:
                    score -= 4
                    breakdown["trdr_ls_trend"] = (
                        f"-4 (L/S тренд FALLING — толпа массово уходит в шорты, "
                        f"контрарианский риск)"
                    )
                elif is_long:
                    score += 3
                    breakdown["trdr_ls_trend"] = (
                        f"+3 (L/S тренд FALLING — лонг против толпы, уходящей в шорты)"
                    )
                else:
                    breakdown["trdr_ls_trend"] = f"0 ({ls_str} тренд FALLING)"
            else:
                breakdown["trdr_ls_trend"] = f"0 ({ls_str} тренд NEUTRAL)"

    # ── POC — POINT OF CONTROL (Volume Profile) ──────────────────
    poc_ctx  = context.get("poc", {})
    poc_sig  = poc_ctx.get("signal", "NO_DATA")
    poc_dir  = poc_ctx.get("direction", "")
    poc_dist = abs(poc_ctx.get("distance_pct") or 99)

    if poc_sig != "NO_DATA":
        if poc_sig == "AT_POC":
            # Цена на POC — зона принятия решений, высокое качество входа
            score += 6
            breakdown["poc"] = f"+6 (AT_POC {poc_dir} dist={poc_dist:.2f}% — зона максимального объёма)"
        elif poc_sig == "NEAR_POC":
            if (signal == "LONG"  and poc_dir == "BELOW") or \
               (signal == "SHORT" and poc_dir == "ABOVE"):
                # Цена идёт К POC — правильная сторона входа
                score += 4
                breakdown["poc"] = f"+4 (NEAR_POC, движение к зоне объёма, dist={poc_dist:.2f}%)"
            else:
                # Цена уже прошла POC и удаляется
                score += 1
                breakdown["poc"] = f"+1 (NEAR_POC {poc_dir}, dist={poc_dist:.2f}%)"
        elif poc_sig == "APPROACH_POC":
            score += 2
            breakdown["poc"] = f"+2 (APPROACH_POC {poc_dir} dist={poc_dist:.2f}%)"
        else:  # FAR_FROM_POC
            # Вход далеко от зоны объёма — цена может вернуться к POC против позиции
            score -= 4
            breakdown["poc"] = f"-4 (FAR_FROM_POC {poc_dir} dist={poc_dist:.2f}% — высокий риск возврата)"
    else:
        breakdown["poc"] = "0 (POC нет данных)"

    # ── СУММАРНЫЙ НЕГАТИВ (защита от накопленных рисков) ─────────────
    # Если совокупный штраф по всем факторам превышает -28 — в сигнале
    # слишком много предупреждений, даже при высоком общем score.
    # BTC SHORT 05.04.2026: -36 суммарного негатива, score=73 → pnl_rr=-6.73.
    total_negative = sum(
        int(str(v).split(" ")[0]) for v in breakdown.values()
        if isinstance(v, str) and str(v).startswith("-") and str(v)[1:].split(" ")[0].isdigit()
    )
    if total_negative <= -28:
        breakdown["HARD_BLOCK"] = (
            f"БЛОК: суммарный негатив {total_negative} — слишком много предупреждений "
            f"одновременно (порог -28)"
        )
        breakdown["TOTAL"]        = 0
        breakdown["MIN_REQUIRED"] = MIN_SCORE
        breakdown["PASS"]         = False
        return 0, breakdown

    breakdown["TOTAL"]        = score
    breakdown["MIN_REQUIRED"] = MIN_SCORE
    breakdown["PASS"]         = score >= MIN_SCORE

    return score, breakdown
