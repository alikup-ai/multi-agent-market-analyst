"""
Agent 2: Context Analyzer
Полный технический анализ всех таймфреймов.
FVG, Order Block, ключевые уровни, структура рынка.
"""

import pandas as pd
import numpy as np
import sys, os
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import FUNDING_EXTREME


def _safe(val, default=0.0):
    return float(val) if val is not None and not np.isnan(val) else default


def calculate_volatility(df, w=20):
    lr = np.log(df["close"] / df["close"].shift(1))
    return _safe(lr.rolling(w).std().iloc[-1])


def calculate_adx(df, w=14):
    """
    Average Directional Index — измеряет СИЛУ тренда (не направление).
    ADX < 20  → тренда нет (боковик, даже если EMA наклонена)
    ADX 20-25 → слабый тренд
    ADX > 25  → уверенный тренд
    ADX > 40  → сильный тренд

    Используется в detect_structure: EMA может показывать "тренд"
    в боковике при накоплении — ADX фильтрует такие ложные сигналы.
    """
    if len(df) < w * 2 + 1:
        return 0.0

    high  = df["high"]
    low   = df["low"]
    close = df["close"]
    pc    = close.shift(1)

    tr        = pd.concat([high - low, (high - pc).abs(), (low - pc).abs()], axis=1).max(axis=1)
    dm_plus_r = high - high.shift(1)
    dm_minus_r = low.shift(1) - low

    dm_plus  = dm_plus_r.where((dm_plus_r  > dm_minus_r) & (dm_plus_r  > 0), 0.0)
    dm_minus = dm_minus_r.where((dm_minus_r > dm_plus_r)  & (dm_minus_r > 0), 0.0)

    atr_s    = tr.ewm(span=w, adjust=False).mean()
    di_plus  = (dm_plus.ewm(span=w,  adjust=False).mean() / atr_s * 100).replace([np.inf, -np.inf], 0)
    di_minus = (dm_minus.ewm(span=w, adjust=False).mean() / atr_s * 100).replace([np.inf, -np.inf], 0)

    di_sum = (di_plus + di_minus).replace(0, np.nan)
    dx     = ((di_plus - di_minus).abs() / di_sum * 100).fillna(0)
    adx    = dx.ewm(span=w, adjust=False).mean()

    return _safe(adx.iloc[-1])


def calculate_atr(df, w=14):
    pc = df["close"].shift(1)
    tr = pd.concat([df["high"]-df["low"],
                    (df["high"]-pc).abs(),
                    (df["low"]-pc).abs()], axis=1).max(axis=1)
    return _safe(tr.rolling(w).mean().iloc[-1])


def ema(df, p):
    return df["close"].ewm(span=p, adjust=False).mean()


def detect_structure(df):
    """
    Определяет структуру рынка.

    Логика:
    1. Сначала ищем тренд через EMA и наклон
    2. Если тренда нет — смотрим на чёткость боковика
    3. Если нет ни тренда ни боковика — CHOPPY (хаос)

    Структуры:
    TRENDING_UP    → тренд вверх (любая волатильность)
    TRENDING_DOWN  → тренд вниз (любая волатильность)
    RANGING        → боковик с чёткими границами
    CHOPPY         → нет структуры, хаотичные движения

    VOLATILE убран — высокая волатильность это возможность,
    а не причина не торговать.
    """
    if len(df) < 50:
        return "INSUFFICIENT_DATA"

    e20   = ema(df, 20)
    e50   = ema(df, 50)
    cur   = df["close"].iloc[-1]

    e20_now  = e20.iloc[-1]
    e50_now  = e50.iloc[-1]

    # Наклон EMA20 за последние 5 свечей (нормализованный)
    slope     = (e20.iloc[-1] - e20.iloc[-6]) / e20.iloc[-6] * 100

    # Насколько цена отклонилась от EMA20
    dist_e20  = (cur - e20_now) / e20_now * 100

    # ADX — сила тренда. Если ADX < 20, тренда нет даже при наклоне EMA.
    adx = calculate_adx(df)

    # ── ТРЕНД ─────────────────────────────────────────────
    # Условия тренда вверх:
    # 1. EMA20 > EMA50
    # 2. Наклон EMA20 положительный
    # 3. Цена выше EMA20
    # 4. ADX >= 20 (тренд реальный, не боковик с наклоном)
    if (e20_now > e50_now and
        slope > 0.05 and
        cur > e20_now):
        return "TRENDING_UP" if adx >= 20 else "RANGING"

    # Условия тренда вниз:
    if (e20_now < e50_now and
        slope < -0.05 and
        cur < e20_now):
        return "TRENDING_DOWN" if adx >= 20 else "RANGING"

    # ── БОКОВИК ───────────────────────────────────────────
    # Боковик: EMA20 почти горизонтальна и цена близко к ней
    if abs(slope) <= 0.1 and abs(dist_e20) < 1.5:
        return "RANGING"

    # ── ЧЁТКИЙ БОКОВИК с трендом ──────────────────────────
    # EMA20 немного наклонена но цена ходит вокруг неё
    if abs(slope) <= 0.2 and abs(dist_e20) < 2.0:
        return "RANGING"

    # ── CHOPPY ────────────────────────────────────────────
    # Нет ни чёткого тренда ни боковика
    # Цена далеко от EMA20 но EMA20 не показывает направления
    return "CHOPPY"


def find_key_levels(df, n=3):
    highs = df["high"].values
    lows  = df["low"].values
    cur   = df["close"].iloc[-1]
    res, sup = [], []
    for i in range(2, len(highs)-2):
        if highs[i] > max(highs[i-1], highs[i-2], highs[i+1], highs[i+2]):
            res.append(round(highs[i], 6))
    for i in range(2, len(lows)-2):
        if lows[i] < min(lows[i-1], lows[i-2], lows[i+1], lows[i+2]):
            sup.append(round(lows[i], 6))
    return {
        "resistance": sorted([r for r in res if r > cur])[:n],
        "support":    sorted([s for s in sup if s < cur], reverse=True)[:n],
    }


def build_range_context(tfa):
    for tf in ("4h", "1d", "1h"):
        tf_data = tfa.get(tf)
        if not tf_data:
            continue
        key_levels = tf_data.get("key_levels", {})
        supports = key_levels.get("support", [])
        resistances = key_levels.get("resistance", [])
        if not supports or not resistances:
            continue
        range_low = supports[0]
        range_high = resistances[0]
        if range_low is None or range_high is None or range_low >= range_high:
            continue
        atr = tf_data.get("atr", 0) or 0
        breakout_level = range_high
        extension_level = round(range_high + max(atr * 1.5, atr or 0.01), 6)
        direction = "LONG" if tf_data.get("structure") in ("TRENDING_UP", "RANGING") else "SHORT"
        return {
            "tf": tf,
            "range_low": range_low,
            "range_high": range_high,
            "breakout_level": breakout_level,
            "extension_level": extension_level,
            "direction": direction,
            "atr": atr,
        }
    return None


def detect_fvg(df, lookback=30):
    """Незакрытые Fair Value Gaps"""
    d   = df.tail(lookback).reset_index(drop=True)
    cur = df["close"].iloc[-1]
    bull, bear = [], []

    for i in range(len(d)-2):
        h0, l0 = d["high"].iloc[i], d["low"].iloc[i]
        h2, l2 = d["high"].iloc[i+2], d["low"].iloc[i+2]

        # Bullish FVG — разрыв вверх
        if l2 > h0:
            if d["low"].iloc[i+2:].min() > h0:
                bull.append({"top": float(round(l2,6)), "bottom": float(round(h0,6)),
                             "dist_pct": float(round((cur - l2)/cur*100, 2))})

        # Bearish FVG — разрыв вниз
        if h2 < l0:
            if d["high"].iloc[i+2:].max() < l0:
                bear.append({"top": float(round(l0,6)), "bottom": float(round(h2,6)),
                             "dist_pct": float(round((h2 - cur)/cur*100, 2))})

    bull = sorted(bull, key=lambda x: abs(x["dist_pct"]))[:2]
    bear = sorted(bear, key=lambda x: abs(x["dist_pct"]))[:2]
    return {"bullish": bull, "bearish": bear}


def detect_order_blocks(df, lookback=50, mult=1.5):
    """Order Blocks — зоны крупных ордеров"""
    d    = df.tail(lookback).reset_index(drop=True)
    cur  = df["close"].iloc[-1]
    avg  = (d["close"] - d["open"]).abs().mean()
    bull, bear = [], []

    for i in range(1, len(d)-1):
        body      = abs(d["close"].iloc[i] - d["open"].iloc[i])
        is_imp    = body > avg * mult
        is_bull   = d["close"].iloc[i] > d["open"].iloc[i]
        is_bear   = d["close"].iloc[i] < d["open"].iloc[i]
        if not is_imp:
            continue
        prev = d.iloc[i-1]

        # Bullish impulse → предыдущая медвежья свеча = Bullish OB
        if is_bull and prev["close"] < prev["open"]:
            oh, ol = round(prev["high"],6), round(prev["low"],6)
            if cur > ol:
                bull.append({"high": oh, "low": ol,
                             "dist_pct": round((cur-oh)/cur*100, 2)})

        # Bearish impulse → предыдущая бычья свеча = Bearish OB
        if is_bear and prev["close"] > prev["open"]:
            oh, ol = round(prev["high"],6), round(prev["low"],6)
            if cur < oh:
                bear.append({"high": oh, "low": ol,
                             "dist_pct": round((ol-cur)/cur*100, 2)})

    bull = sorted(bull, key=lambda x: abs(x["dist_pct"]))[:2]
    bear = sorted(bear, key=lambda x: abs(x["dist_pct"]))[:2]
    return {"bullish": bull, "bearish": bear}


def detect_choch(df, lookback=20, confirm_bars=4):
    """
    Change of Character (CHoCH) — упрощённый детектор смены структуры.

    Логика:
    - Берём «зону структуры» — свечи от -24 до -4 (старые)
    - Берём «зону подтверждения» — последние 4 свечи (свежие)
    - Bullish CHoCH: свежие свечи пробили максимум зоны структуры → слом вниз кончился
    - Bearish CHoCH: свежие свечи пробили минимум зоны структуры → слом вверх кончился

    Используется для фильтрации «запоздалых» входов — если CHoCH уже давно был,
    значит мы входим не в начало движения, а посередине.
    """
    total = lookback + confirm_bars
    if len(df) < total + 1:
        return {"bullish": False, "bearish": False}

    structure_zone = df.iloc[-(total):-(confirm_bars)]   # старые свечи
    confirm_zone   = df.iloc[-(confirm_bars):]            # свежие свечи

    swing_high = float(structure_zone["high"].max())
    swing_low  = float(structure_zone["low"].min())

    recent_high = float(confirm_zone["high"].max())
    recent_low  = float(confirm_zone["low"].min())

    return {
        "bullish":    recent_high > swing_high,  # пробой максимума → бычий CHoCH
        "bearish":    recent_low  < swing_low,   # пробой минимума → медвежий CHoCH
        "swing_high": round(swing_high, 6),
        "swing_low":  round(swing_low, 6),
    }


def detect_price_stalling(df, lookback=8, vol_multiplier=2.0, range_pct=0.003):
    """
    Детектирует айсберг-заявки через Price Stalling.
    Признаки: последние lookback свечей в узком диапазоне (< range_pct),
    но объём в 2x+ выше среднего → крупный игрок поглощает поток.

    BULLISH: застой у нижней границы → покупатель поглощает продажи
    BEARISH: застой у верхней границы → продавец поглощает покупки
    """
    if len(df) < lookback * 3 + 1:
        return {"detected": False}

    recent  = df.tail(lookback)
    history = df.tail(lookback * 3).head(lookback * 2)
    avg_vol = float(history["volume"].mean())
    if avg_vol == 0:
        return {"detected": False}

    price_high = float(recent["high"].max())
    price_low  = float(recent["low"].min())
    mid_price  = (price_high + price_low) / 2
    if mid_price == 0:
        return {"detected": False}

    price_range_pct = (price_high - price_low) / mid_price
    recent_vol      = float(recent["volume"].mean())
    vol_ratio       = recent_vol / avg_vol

    if price_range_pct <= range_pct and vol_ratio >= vol_multiplier:
        cur_price    = float(df["close"].iloc[-1])
        pos_in_range = (
            (cur_price - price_low) / (price_high - price_low)
            if price_high > price_low else 0.5
        )
        if pos_in_range <= 0.35:
            stall_type = "BULLISH"    # застой у дна → покупатель поглощает
        elif pos_in_range >= 0.65:
            stall_type = "BEARISH"   # застой у потолка → продавец поглощает
        else:
            stall_type = "NEUTRAL"

        return {
            "detected":  True,
            "type":      stall_type,
            "vol_ratio": round(vol_ratio, 1),
            "range_pct": round(price_range_pct * 100, 3),
            "level":     round(mid_price, 6),
        }

    return {"detected": False}


def detect_reclaim(df, lookback=20, confirm_bars=5):
    """
    Reclaim Pattern (V-образный разворот / «ложный пробой + возврат»).

    Bullish Reclaim:
      - В зоне подтверждения (последние confirm_bars свечей) цена касалась
        ниже swing_low (собрала стопы), но закрылась обратно выше него.
      → Сквиз завершён, большинство шортов «в минусе», вероятен рост.

    Bearish Reclaim:
      - Цена касалась выше swing_high, но закрылась обратно ниже него.
      → Ложный пробой вверх, лонги «пойманы», вероятно падение.
    """
    total = lookback + confirm_bars
    if len(df) < total + 1:
        return {"bullish": False, "bearish": False}

    structure_zone = df.iloc[-(total):-(confirm_bars)]
    confirm_zone   = df.iloc[-(confirm_bars):]

    swing_high = float(structure_zone["high"].max())
    swing_low  = float(structure_zone["low"].min())

    confirm_low  = float(confirm_zone["low"].min())
    confirm_high = float(confirm_zone["high"].max())
    last_close   = float(df["close"].iloc[-1])

    bullish = confirm_low < swing_low  and last_close > swing_low
    bearish = confirm_high > swing_high and last_close < swing_high

    return {
        "bullish":    bullish,
        "bearish":    bearish,
        "swing_high": round(swing_high, 6),
        "swing_low":  round(swing_low, 6),
    }


def detect_volatility_regime(df, lookback=20):
    """
    Определяет режим волатильности через True Range.
    CONTRACTING: текущий TR < 70% от среднего → сжатие, часто предшествует пробою
    EXPANDING:   текущий TR > 150% от среднего → волатильность уже выросла, поздно входить
    NORMAL:      всё остальное
    """
    if len(df) < lookback + 2:
        return "NORMAL"

    high       = df["high"]
    low        = df["low"]
    close_prev = df["close"].shift(1)
    tr = pd.concat(
        [high - low, (high - close_prev).abs(), (low - close_prev).abs()],
        axis=1
    ).max(axis=1)

    avg_tr = float(tr.iloc[-(lookback + 1):-1].mean())
    cur_tr = float(tr.iloc[-1])

    if avg_tr == 0:
        return "NORMAL"

    ratio = cur_tr / avg_tr
    if ratio < 0.7:
        return "CONTRACTING"
    elif ratio > 1.5:
        return "EXPANDING"
    return "NORMAL"


def detect_volume_absorption(df, lookback=15):
    """
    Ищет свечи поглощения объёма (Volume Absorption / Stopping Volume).
    Признак: объём 2.5x+ от среднего + тело < 30% диапазона.
    Это означает что крупный лимитный игрок принимает в себя маркет-ордера.

    BULLISH — длинная нижняя тень (у поддержки): лонги поглощают продажи.
    BEARISH — длинная верхняя тень (у сопротивления): шорты поглощают покупки.
    """
    if len(df) < lookback + 1:
        return {"detected": False}

    recent  = df.tail(lookback)
    avg_vol = recent["volume"].mean()
    if avg_vol == 0:
        return {"detected": False}

    # Смотрим последние 3 свечи (самые свежие)
    for i in range(len(recent) - 1, max(len(recent) - 4, -1), -1):
        row        = recent.iloc[i]
        vol_ratio  = row["volume"] / avg_vol
        total_rng  = row["high"] - row["low"]

        if total_rng == 0 or vol_ratio < 2.5:
            continue

        body       = abs(row["close"] - row["open"])
        body_ratio = body / total_rng

        if body_ratio >= 0.3:
            continue  # тело слишком большое — не поглощение

        top    = max(row["close"], row["open"])
        bottom = min(row["close"], row["open"])
        wick_up = row["high"] - top
        wick_dn = bottom - row["low"]

        if wick_dn > wick_up * 1.5:      # длинная нижняя тень = бычье поглощение
            return {
                "detected":   True,
                "type":       "BULLISH",
                "price":      float(round(row["low"], 6)),
                "vol_ratio":  round(vol_ratio, 1),
                "body_ratio": round(body_ratio, 2),
            }
        elif wick_up > wick_dn * 1.5:    # длинная верхняя тень = медвежье поглощение
            return {
                "detected":   True,
                "type":       "BEARISH",
                "price":      float(round(row["high"], 6)),
                "vol_ratio":  round(vol_ratio, 1),
                "body_ratio": round(body_ratio, 2),
            }

    return {"detected": False}


def _calculate_rsi(df, period=14):
    """RSI через EWM (Wilder's smoothing)"""
    delta     = df["close"].diff()
    gain      = delta.where(delta > 0, 0.0)
    loss      = (-delta).where(delta < 0, 0.0)
    avg_gain  = gain.ewm(span=period, adjust=False).mean()
    avg_loss  = loss.ewm(span=period, adjust=False).mean()
    last_gain = float(avg_gain.iloc[-1])
    last_loss = float(avg_loss.iloc[-1])
    if np.isnan(last_gain) or np.isnan(last_loss):
        return 50.0
    if last_loss == 0:
        return 100.0 if last_gain > 0 else 50.0
    rs  = last_gain / last_loss
    rsi = 100.0 - 100.0 / (1.0 + rs)
    return float(rsi) if not np.isnan(rsi) else 50.0


def detect_climax(df, lookback=10, vol_multiplier=5.0, rsi_overbought=78, rsi_oversold=22):
    """
    Blow-off Top / Climax Detector на 15M свечах.

    Признаки кульминации:
      - Объём последней свечи в 5x+ от среднего за lookback свечей
      - RSI > 78 (перекупленность) → бычья кульминация (Blow-off top)
      - RSI < 22 (перепроданность) → медвежья кульминация

    Логика: когда все «жадные» уже купили (RSI перегрет + экстремальный объём),
    новых покупателей нет — рынок разворачивается или уходит в пилу.

    Returns:
      {"detected": True, "type": "BULL_CLIMAX"/"BEAR_CLIMAX",
       "vol_ratio": ..., "rsi": ...}
      {"detected": False, "vol_ratio": ..., "rsi": ...}
    """
    if len(df) < lookback + 14 + 1:
        return {"detected": False}

    recent   = df.tail(lookback)
    avg_vol  = float(recent["volume"].iloc[:-1].mean())   # среднее без последней свечи
    if avg_vol == 0:
        return {"detected": False}

    last_vol  = float(df["volume"].iloc[-1])
    vol_ratio = last_vol / avg_vol
    rsi       = _calculate_rsi(df)

    if vol_ratio >= vol_multiplier:
        if rsi >= rsi_overbought:
            return {
                "detected":  True,
                "type":      "BULL_CLIMAX",
                "vol_ratio": round(vol_ratio, 1),
                "rsi":       round(rsi, 1),
            }
        if rsi <= rsi_oversold:
            return {
                "detected":  True,
                "type":      "BEAR_CLIMAX",
                "vol_ratio": round(vol_ratio, 1),
                "rsi":       round(rsi, 1),
            }

    return {"detected": False, "vol_ratio": round(vol_ratio, 1), "rsi": round(rsi, 1)}


def detect_wash_trading(df, lookback=10, vol_threshold=3.0, tick_ratio_threshold=0.5):
    """
    Wash Trading Detector: объём вырос, но кол-во сделок — нет.

    Метрика:
      vol_ratio  = объём последней свечи / средний объём
      tc_ratio   = кол-во сделок последней свечи / среднее кол-во сделок

    Признак манипуляции:
      vol_ratio >= 3× AND tc_ratio < vol_ratio × 0.5
      → Volume spike without proportional trade count:
        мало очень крупных ордеров (бот с собой) вместо толпы мелких.

    Пример: объём ×5 при кол-ве сделок ×1.1 = 4.5× крупнее средней сделки → подозрительно.
    """
    if "trade_count" not in df.columns:
        return {"detected": False}
    if len(df) < lookback + 1:
        return {"detected": False}

    recent  = df.tail(lookback)
    avg_vol = float(recent["volume"].iloc[:-1].mean())
    avg_tc  = float(recent["trade_count"].iloc[:-1].mean())
    if avg_vol == 0 or avg_tc == 0:
        return {"detected": False}

    last_vol = float(df["volume"].iloc[-1])
    last_tc  = float(df["trade_count"].iloc[-1])
    vol_ratio = last_vol / avg_vol
    tc_ratio  = last_tc  / avg_tc

    if vol_ratio >= vol_threshold and tc_ratio < vol_ratio * tick_ratio_threshold:
        avg_size_now  = last_vol / last_tc  if last_tc  > 0 else 0
        avg_size_hist = avg_vol  / avg_tc
        size_ratio = avg_size_now / avg_size_hist if avg_size_hist > 0 else 1.0
        return {
            "detected":   True,
            "vol_ratio":  round(vol_ratio, 1),
            "tc_ratio":   round(tc_ratio, 1),
            "size_ratio": round(size_ratio, 1),
        }

    return {"detected": False, "vol_ratio": round(vol_ratio, 1), "tc_ratio": round(tc_ratio, 1)}


def calculate_hurst(df, min_lag=2, max_lag=20):
    """
    Hurst Exponent через дисперсионный метод (Variance Scaling):
      Var(lag) ~ lag^(2H)  →  std(lag) ~ lag^H
      Slope log(std) vs log(lag) = H

    H > 0.6 → персистентный рынок (тренд продолжается)
    H < 0.4 → антиперсистентный (возврат к среднему)
    H ≈ 0.5 → случайное блуждание (хаос, нет предсказуемости)

    Использует последние 100 свечей. Минимум 50.
    """
    prices = df["close"].values[-100:]
    n = len(prices)
    if n < 50:
        return 0.5

    lags    = list(range(min_lag, min(max_lag + 1, n // 4)))
    tau     = []
    valid_lags = []

    for lag in lags:
        diffs = prices[lag:] - prices[:-lag]
        std   = float(np.std(diffs))
        if std > 0:
            tau.append(std)
            valid_lags.append(lag)

    if len(tau) < 3:
        return 0.5

    log_lags = np.log(np.array(valid_lags, dtype=float))
    log_tau  = np.log(np.array(tau))
    poly     = np.polyfit(log_lags, log_tau, 1)
    H        = float(np.clip(poly[0], 0.0, 1.0))
    return round(H, 3)


def calculate_vwoi(candles_1h, oi_raw):
    """
    OI-Weighted Average Price (VWOI) — средняя цена входа нового ОИ за 4h.

    Алгоритм:
    1. Берём последние 5 часовых снепшотов ОИ и последние 5 1H свечей.
    2. Где ОИ рос (новые позиции открывались) — берём close той свечи как цену входа.
    3. VWOI = sum(oi_change_i × close_i) / sum(oi_change_i)

    Если current_price < VWOI — новые участники рынка «под водой».
    При дельта_4h > 3% сигнал критического давления: стопы = лавина.
    """
    hist_values = oi_raw.get("hist_values", [])
    if len(hist_values) < 5:
        return None

    df = candles_1h.tail(5)
    if len(df) < 5:
        return None

    oi_last = hist_values[-5:]
    weighted_sum  = 0.0
    weight_total  = 0.0

    for i in range(len(df)):
        if i + 1 >= len(oi_last):
            break
        oi_change = oi_last[i + 1] - oi_last[i]
        if oi_change > 0:
            price = float(df["close"].iloc[i])
            weighted_sum += oi_change * price
            weight_total += oi_change

    if weight_total == 0:
        return None
    return round(weighted_sum / weight_total, 6)


def detect_volatility_climax(df, lookback=96, multiplier=3.0):
    """
    Volatility Climax — ATR spike на 15M свечах.

    Сравниваем True Range текущей свечи со средним TR за lookback свечей.
    lookback=96 × 15m = 24 часа (стандартный базис).

    TR >= 3× среднего = «кульминация волатильности»:
    рынок «перегрет», участники в панике — откат почти неизбежен.

    Дополняет detect_climax() (RSI+Volume): тот — перекупленность,
    этот — абсолютная волатильность свечи. Разные механики.

    Returns:
      {"detected": True, "tr_ratio": ..., "direction": "UP"/"DOWN"}
      {"detected": False, "tr_ratio": ...}
    """
    if len(df) < lookback + 2:
        return {"detected": False}

    pc = df["close"].shift(1)
    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - pc).abs(),
        (df["low"]  - pc).abs(),
    ], axis=1).max(axis=1)

    avg_tr = float(tr.iloc[-(lookback + 1):-1].mean())
    cur_tr = float(tr.iloc[-1])

    if avg_tr == 0:
        return {"detected": False}

    tr_ratio = cur_tr / avg_tr
    if tr_ratio >= multiplier:
        last_close = float(df["close"].iloc[-1])
        last_open  = float(df["open"].iloc[-1])
        return {
            "detected":  True,
            "tr_ratio":  round(tr_ratio, 1),
            "direction": "UP" if last_close > last_open else "DOWN",
        }

    return {"detected": False, "tr_ratio": round(tr_ratio, 2)}


def calculate_trend_entropy(df, lookback=20):
    """
    Trend Entropy — «шумность» тренда через соотношение теней к телам.

    Для каждой свечи:
      wick = (high - max(close,open)) + (min(close,open) - low)
      body = abs(close - open)

    entropy = sum(wicks) / sum(bodies)

    entropy < 0.5  → чистый тренд, тела доминируют (институционалы в контроле)
    0.5–1.5        → нормальный рынок
    entropy > 1.5  → шумный рынок, тени доминируют → стоп будет выбит шумом
    entropy > 2.5  → хаос → TREND_FOLLOWING убыточен в таком режиме
    """
    if len(df) < lookback + 1:
        return 1.0

    recent = df.tail(lookback)

    hi_body = recent[["close", "open"]].max(axis=1)
    lo_body = recent[["close", "open"]].min(axis=1)
    wicks  = (recent["high"] - hi_body) + (lo_body - recent["low"])
    bodies = (recent["close"] - recent["open"]).abs()

    sum_wicks  = float(wicks.sum())
    sum_bodies = float(bodies.sum())

    if sum_bodies < 1e-10:
        return 3.0   # все доджи = максимальная энтропия

    return round(sum_wicks / sum_bodies, 3)


def detect_trend_fatigue(df, fast_window=5, slow_window=20):
    """
    Trend Fatigue (Momentum Divergence) — дивергенция наклонов EMA9.

    Сравниваем «быстрый» наклон EMA9 (5 свечей) и «медленный» (20 свечей).

    BULL_FATIGUE: медленный наклон ещё растёт, быстрый — снизился или
      упал ниже 30% от медленного → импульс угасает, тренду 2-3 свечи.
      Не входить в лонг «второй волны».

    BEAR_FATIGUE: медленный наклон ещё падает, быстрый — развернулся или
      восстановился выше 30% от медленного → давление продавцов снижается.
      Не входить в шорт на остатке импульса.
    """
    min_len = slow_window + 15
    if len(df) < min_len:
        return {"detected": False}

    e9 = ema(df, 9)

    # Нормализованные наклоны EMA9 (% за период)
    fast_slope = (float(e9.iloc[-1]) - float(e9.iloc[-fast_window - 1])) / \
                 abs(float(e9.iloc[-fast_window - 1])) * 100
    slow_slope = (float(e9.iloc[-1]) - float(e9.iloc[-slow_window - 1])) / \
                 abs(float(e9.iloc[-slow_window - 1])) * 100

    # BULL_FATIGUE
    # A: медленный вверх, быстрый уже отрицательный (разворот)
    # B: медленный вверх > 0.15%, быстрый упал ниже 30% медленного
    bull_a = slow_slope > 0.05 and fast_slope <= 0
    bull_b = slow_slope > 0.15 and 0 <= fast_slope < slow_slope * 0.30
    if bull_a or bull_b:
        return {
            "detected":   True,
            "type":       "BULL_FATIGUE",
            "fast_slope": round(fast_slope, 4),
            "slow_slope": round(slow_slope, 4),
        }

    # BEAR_FATIGUE
    # A: медленный вниз, быстрый уже положительный (разворот)
    # B: медленный вниз < -0.15%, быстрый восстановился выше 30% медленного
    bear_a = slow_slope < -0.05 and fast_slope >= 0
    bear_b = slow_slope < -0.15 and slow_slope * 0.30 < fast_slope <= 0
    if bear_a or bear_b:
        return {
            "detected":   True,
            "type":       "BEAR_FATIGUE",
            "fast_slope": round(fast_slope, 4),
            "slow_slope": round(slow_slope, 4),
        }

    return {
        "detected":   False,
        "fast_slope": round(fast_slope, 4),
        "slow_slope": round(slow_slope, 4),
    }


def detect_breakout_retest(df, lookback=15, confirm_bars=3, retest_tolerance=0.015):
    """
    Breakout Retest (идеальный вход после пробоя у EMA9/EMA20).

    Bullish: resistance пробита → цена вернулась к уровню → отскок у EMA9/EMA20.
    Bearish: support пробита вниз → цена вернулась к уровню → EMA9/EMA20 сверху.

    Эффект: стоп в 2× короче (за EMA/уровень), R:R ~4.5 vs ~2.0 при простом пробое.
    """
    total = lookback + confirm_bars + 2
    if len(df) < total:
        return {"bullish": False, "bearish": False}

    e9  = ema(df, 9)
    e20 = ema(df, 20)
    ema9_now  = float(e9.iloc[-1])
    ema20_now = float(e20.iloc[-1])
    cur       = float(df["close"].iloc[-1])
    if cur <= 0:
        return {"bullish": False, "bearish": False}

    structure_zone = df.iloc[-(lookback + confirm_bars):-confirm_bars]
    resistance     = float(structure_zone["high"].max())
    support        = float(structure_zone["low"].min())

    # Проверяем только закрытия без последней незакрытой свечи
    confirm_closes = df.iloc[-confirm_bars:-1]["close"]

    # BULLISH: пробой resistance → ретест у EMA9/EMA20
    if resistance > 0 and any(float(c) > resistance for c in confirm_closes):
        dist_to_res  = abs(cur - resistance) / resistance
        ema_dist     = min(abs(cur - ema9_now), abs(cur - ema20_now)) / cur
        price_held   = cur >= resistance * (1.0 - retest_tolerance)
        if dist_to_res < retest_tolerance and ema_dist < 0.006 and price_held:
            return {
                "bullish": True, "bearish": False,
                "level":   round(resistance, 6),
                "ema9":    round(ema9_now, 6),
                "ema20":   round(ema20_now, 6),
            }

    # BEARISH: пробой support вниз → ретест у EMA9/EMA20
    if support > 0 and any(float(c) < support for c in confirm_closes):
        dist_to_sup  = abs(cur - support) / support
        ema_dist     = min(abs(cur - ema9_now), abs(cur - ema20_now)) / cur
        price_held   = cur <= support * (1.0 + retest_tolerance)
        if dist_to_sup < retest_tolerance and ema_dist < 0.006 and price_held:
            return {
                "bullish": False, "bearish": True,
                "level":   round(support, 6),
                "ema9":    round(ema9_now, 6),
                "ema20":   round(ema20_now, 6),
            }

    return {"bullish": False, "bearish": False}


def calculate_monday_levels(df_1d):
    """
    Monday High/Low — магнитные пиводты на всю неделю.

    Максимум и минимум понедельника (UTC) задают диапазон недели:
    - Ретест Monday_Low во вт/ср/чт → ждём сильного отскока (LONG).
    - Закрепление ниже Monday_Low → Bearish тренд недели (SHORT).
    - Ретест Monday_High → зона сопротивления (SHORT / LONG -осторожно).
    - Закрепление выше Monday_High → Bullish тренд недели (LONG бонус).
    """
    if df_1d is None or len(df_1d) < 2:
        return None
    try:
        df = df_1d.copy()
        df["_dt"] = pd.to_datetime(df["time"], unit="ms", utc=True)
        df["_wd"] = df["_dt"].dt.weekday   # 0=Monday
        mondays = df[df["_wd"] == 0]
        if mondays.empty:
            return None
        last_mon = mondays.iloc[-1]
        return {
            "high": round(float(last_mon["high"]), 6),
            "low":  round(float(last_mon["low"]),  6),
            "date": str(last_mon["_dt"].date()),
        }
    except Exception:
        return None


def calculate_asian_range(df_1h):
    """
    Азиатский диапазон (03:00–09:00 UTC включительно, 7 часовых свечей).

    High/Low азиатской сессии — ключевые уровни на весь день.
    Лондон открывается в 11:00 UTC и почти всегда делает ложный пробой
    (fakeout) этих границ для сбора ликвидности.

    Используется в фильтре Asian Range Reclaim в analyze_symbol():
    BREAKOUT у границ азиатского рейнджа в 11:00-12:00 UTC блокируется.
    """
    if df_1h is None or len(df_1h) < 7:
        return None
    try:
        df = df_1h.copy()
        df["_dt"]   = pd.to_datetime(df["time"], unit="ms", utc=True)
        df["_hour"] = df["_dt"].dt.hour

        # Азиатская сессия 03:00–09:00 UTC
        asian = df[df["_hour"].between(3, 9)]
        if asian.empty:
            return None

        # Только свежайший полный цикл (берём последнюю дату с азиатскими свечами)
        last_date   = asian["_dt"].dt.date.max()
        today_asian = asian[asian["_dt"].dt.date == last_date]
        if len(today_asian) < 3:
            return None

        return {
            "high": round(float(today_asian["high"].max()), 6),
            "low":  round(float(today_asian["low"].min()),  6),
            "date": str(last_date),
        }
    except Exception:
        return None


def calculate_rvol(df_1d, lookback=10):
    """
    Relative Volume (RVOL) — текущий дневной объём относительно среднего за N дней.

    RVOL > 2.5 → аномальная активность, пробой подтверждён объёмом → +8 к BREAKOUT
    RVOL < 1.0 → вялый рынок, пробои не держатся → -8 к BREAKOUT
    RVOL < 1.5 → ниже нормы → -4 к BREAKOUT

    Использует предпоследние N свечей как историю (исключая текущую незакрытую).
    """
    if df_1d is None or len(df_1d) < lookback + 1:
        return None
    try:
        closed   = df_1d.iloc[-(lookback + 1):-1]  # N закрытых дней
        avg_vol  = closed["volume"].mean()
        if avg_vol <= 0:
            return None
        current_vol = float(df_1d.iloc[-1]["volume"])
        return round(current_vol / avg_vol, 2)
    except Exception:
        return None


def detect_candle_patterns(df):
    patterns = []
    last5 = df.tail(5)
    last  = df.iloc[-1]

    body  = abs(last["close"] - last["open"])
    rng   = last["high"] - last["low"]
    if rng > 0 and body/rng < 0.1:
        patterns.append("doji")

    reds   = sum(1 for _,r in last5.iterrows() if r["close"] < r["open"])
    greens = sum(1 for _,r in last5.iterrows() if r["close"] > r["open"])
    if reds   >= 4: patterns.append("4+ consecutive bearish")
    if greens >= 4: patterns.append("4+ consecutive bullish")

    avg_b = last5.apply(lambda r: abs(r["close"]-r["open"]), axis=1).mean()
    if avg_b > 0 and body > avg_b*2:
        patterns.append(f"strong {'bullish' if last['close']>last['open'] else 'bearish'} candle")

    return patterns or ["no clear pattern"]


def analyze_funding(funding):
    cur = funding["current"]
    avg = funding["average_10"]
    if   cur >  FUNDING_EXTREME: sig, desc = "EXTREME_LONG",  "Перегрев лонгами"
    elif cur >  0.01:            sig, desc = "HIGH_LONG",     "Преобладают лонги"
    elif cur < -FUNDING_EXTREME: sig, desc = "EXTREME_SHORT", "Перегрев шортами"
    elif cur < -0.01:            sig, desc = "HIGH_SHORT",    "Преобладают шорты"
    else:                        sig, desc = "NEUTRAL",       "Баланс"
    return {"signal": sig, "description": desc,
            "current": cur, "average_10": avg,
            "divergence": round(cur-avg, 6),
            "history":    funding.get("history", [])}


def analyze_oi(oi):
    ch       = oi["change_pct"]
    delta_4h = oi.get("delta_4h", 0)

    if   ch >  10: sig, desc = "SPIKE",   f"OI +{round(ch,1)}%"
    elif ch >   5: sig, desc = "GROWING", f"OI растёт +{round(ch,1)}%"
    elif ch < -10: sig, desc = "DROP",    f"OI -{round(abs(ch),1)}%"
    else:          sig, desc = "STABLE",  "OI стабилен"

    # Детектор агрессии: OI резко растёт за последние 4 часа
    # Сигнал: крупный игрок агрессивно набирает позицию
    if delta_4h > 8:
        aggression = f"OI +{round(delta_4h,1)}% за 4ч — агрессивный вход крупного игрока"
    elif delta_4h < -8:
        aggression = f"OI -{round(abs(delta_4h),1)}% за 4ч — массовое закрытие позиций"
    else:
        aggression = None

    return {
        "signal":       sig,
        "description":  desc,
        "current":      oi["current"],
        "change_pct":   ch,
        "delta_4h":     delta_4h,
        "velocity_15m": oi.get("velocity_15m", 0.0),
        "aggression":   aggression,
    }


def analyze_timeframe(df, tf):
    e50 = round(ema(df,50).iloc[-1], 6) if len(df) >= 50 else None

    # Для старших таймфреймов (4H/1D/1W) зоны FVG и OB остаются
    # актуальными намного дольше — расширяем окно поиска.
    # 1H/15M: стандартные окна (30/50 свечей)
    # 4H/1D/1W: расширенные окна (100/150 свечей)
    is_senior  = tf in ("4h", "1d", "1w")
    fvg_lookback = 100 if is_senior else 30
    ob_lookback  = 150 if is_senior else 50

    return {
        "timeframe":       tf,
        "structure":       detect_structure(df),
        "adx":             round(calculate_adx(df), 1),
        "volatility":      round(calculate_volatility(df)*100, 4),
        "atr":             round(calculate_atr(df), 6),
        "momentum_10":     round(float((df["close"].iloc[-1]/df["close"].iloc[-10]-1)*100)
                                  if len(df) > 10 else 0, 3),
        "key_levels":      find_key_levels(df),
        "fvg":             detect_fvg(df, lookback=fvg_lookback),
        "order_blocks":    detect_order_blocks(df, lookback=ob_lookback),
        "candle_patterns":    detect_candle_patterns(df),
        "volume_absorption":  detect_volume_absorption(df),
        "choch":              detect_choch(df) if tf in ("1h", "15m") else {"bullish": False, "bearish": False},
        "volatility_regime":  detect_volatility_regime(df),
        "price_stalling":     detect_price_stalling(df) if tf in ("1h", "15m") else {"detected": False},
        "reclaim":            detect_reclaim(df)         if tf in ("1h", "15m") else {"bullish": False, "bearish": False},
        "climax":             detect_climax(df)            if tf == "15m"            else {"detected": False},
        "wash_trading":       detect_wash_trading(df)     if tf == "15m"            else {"detected": False},
        "vol_climax":         detect_volatility_climax(df) if tf == "15m"           else {"detected": False},
        "hurst":              calculate_hurst(df)         if tf in ("1h", "4h")     else None,
        "trend_entropy":      calculate_trend_entropy(df)  if tf in ("1h", "4h")    else None,
        "trend_fatigue":      detect_trend_fatigue(df)    if tf in ("1h", "4h")    else {"detected": False},
        "breakout_retest":    detect_breakout_retest(df)  if tf in ("1h", "15m")   else {"bullish": False, "bearish": False},
        "high":               round(df["high"].max(), 6),
        "low":             round(df["low"].min(), 6),
        "ema20":           round(ema(df,20).iloc[-1], 6),
        "ema50":           e50,
    }


def analyze_poc(poc):
    """
    Интерпретирует уровень POC (Point of Control) Volume Profile.
    Определяет позицию цены относительно зоны максимального объёма.
    """
    if not poc or poc.get("poc") is None:
        return {"signal": "NO_DATA", "distance_pct": None, "poc": None,
                "vah": None, "val": None}

    dist = poc.get("distance_pct", 0) or 0
    poc_price = poc.get("poc")
    vah       = poc.get("vah")
    val       = poc.get("val")
    abs_dist  = abs(dist)

    # Позиция цены относительно Value Area
    if abs_dist < 0.3:
        signal   = "AT_POC"       # цена прямо на уровне максимального объёма
        strength = "EXTREME"
    elif abs_dist < 1.5:
        signal   = "NEAR_POC"     # цена в непосредственной близости
        strength = "HIGH"
    elif abs_dist < 3.5:
        signal   = "APPROACH_POC" # цена движется к POC
        strength = "MEDIUM"
    else:
        signal   = "FAR_FROM_POC" # цена далеко от зоны объёма
        strength = "LOW"

    # Направление: выше или ниже POC
    direction = "ABOVE" if dist > 0 else "BELOW"

    return {
        "signal":       signal,
        "strength":     strength,
        "direction":    direction,
        "distance_pct": dist,
        "poc":          poc_price,
        "vah":          vah,
        "val":          val,
    }


def build_context(data):
    tfa = {tf: analyze_timeframe(df, tf) for tf, df in data["candles"].items()}
    return {
        "symbol":              data["symbol"],
        "current_price":       data["current_price"],
        "timeframes":          tfa,
        "funding":             analyze_funding(data["funding"]),
        "oi":                  analyze_oi(data["oi"]),
        "poc":                 analyze_poc(data.get("poc", {})),
        "vwoi":                calculate_vwoi(data["candles"]["1h"], data["oi"]),
        "monday_levels":       calculate_monday_levels(data["candles"]["1d"]),
        "asian_range":         calculate_asian_range(data["candles"]["1h"]),
        "rvol":                calculate_rvol(data["candles"]["1d"]),
        "range_context":       build_range_context(tfa),
        "dominant_structures": [tfa["1d"]["structure"],
                                tfa["4h"]["structure"],
                                tfa["1h"]["structure"]],
    }
