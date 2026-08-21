"""
Pre-Filter
Быстрый технический фильтр БЕЗ Claude API.
Считает базовый score только по техническим данным.
Отсеивает явно плохие пары до отправки в Claude.
Экономия: ~60% токенов Claude.
"""

import sys, os
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import FAST_SETUP_MIN_SCORE


def _dist_pct(a, b):
    try:
        a = float(a)
        b = float(b)
        if b == 0:
            return 999.0
        return abs(a - b) / abs(b) * 100.0
    except Exception:
        return 999.0


def detect_fast_setup(context, orderflow=None):
    """
    Ищет внятный технический сетап без LLM.

    Возвращает:
      {
        "ready": bool,
        "score": int,
        "direction": "LONG|SHORT|NONE",
        "setup_type": str,
        "reasons": [..]
      }
    """
    tfa = context["timeframes"]
    cur = float(context.get("current_price") or 0)
    reasons = []

    range_ctx = context.get("range_context") or {}
    range_low = range_ctx.get("range_low")
    range_high = range_ctx.get("range_high")
    breakout_level = range_ctx.get("breakout_level")
    extension_level = range_ctx.get("extension_level")
    range_dir = range_ctx.get("direction")
    range_width = (range_high - range_low) if range_low and range_high else None

    d1 = tfa["1d"]["structure"]
    h4 = tfa["4h"]["structure"]
    h1 = tfa["1h"]["structure"]
    m15 = tfa["15m"]["structure"]

    h1_levels = tfa["1h"].get("key_levels", {}) or {}
    support = (h1_levels.get("support") or [None])[0]
    resistance = (h1_levels.get("resistance") or [None])[0]
    dist_sup = _dist_pct(cur, support) if support else 999.0
    dist_res = _dist_pct(cur, resistance) if resistance else 999.0

    br15 = tfa["15m"].get("breakout_retest", {}) or {}
    br1h = tfa["1h"].get("breakout_retest", {}) or {}
    rc15 = tfa["15m"].get("reclaim", {}) or {}
    rc1h = tfa["1h"].get("reclaim", {}) or {}
    ps15 = tfa["15m"].get("price_stalling", {}) or {}
    poc = context.get("poc", {}) or {}

    long_score = 0
    short_score = 0
    long_setup = []
    short_setup = []

    # 1) Breakout retest — один из лучших минутно/часовых сетапов
    if br15.get("bullish") or br1h.get("bullish"):
        long_score += 18
        long_setup.append("bullish breakout retest")
    if br15.get("bearish") or br1h.get("bearish"):
        short_score += 18
        short_setup.append("bearish breakout retest")

    # 2) Sweep/Reclaim — хороший reversal/continuation после ловушки
    if rc15.get("bullish") or rc1h.get("bullish"):
        long_score += 16
        long_setup.append("bullish reclaim")
    if rc15.get("bearish") or rc1h.get("bearish"):
        short_score += 16
        short_setup.append("bearish reclaim")

    # 3) Trend pullback near level
    if d1 == "TRENDING_UP" and h4 == "TRENDING_UP":
        if h1 in ("RANGING", "CHOPPY", "TRENDING_UP") and dist_sup <= 1.0:
            long_score += 14
            long_setup.append(f"trend pullback near support ({dist_sup:.2f}%)")
    if d1 == "TRENDING_DOWN" and h4 == "TRENDING_DOWN":
        if h1 in ("RANGING", "CHOPPY", "TRENDING_DOWN") and dist_res <= 1.0:
            short_score += 14
            short_setup.append(f"trend pullback near resistance ({dist_res:.2f}%)")

    # 3b) Bear/Bull fatigue reversal — 1D+4H trending, но 1H уже разворачивается
    # При усталости тренда входим в RANGE_TRADING от уровня в обратную сторону.
    if d1 == "TRENDING_DOWN" and h4 == "TRENDING_DOWN" and h1 in ("RANGING", "TRENDING_UP"):
        if dist_sup <= 1.5:
            long_score += 12
            long_setup.append(f"bear fatigue bounce near support ({dist_sup:.2f}%)")
    if d1 == "TRENDING_UP" and h4 == "TRENDING_UP" and h1 in ("RANGING", "TRENDING_DOWN"):
        if dist_res <= 1.5:
            short_score += 12
            short_setup.append(f"bull fatigue fade near resistance ({dist_res:.2f}%)")

    # 4) Range edge — берём только у края диапазона, не из середины
    if d1 in ("CHOPPY", "RANGING") or h4 in ("CHOPPY", "RANGING"):
        if dist_sup <= 0.8 and m15 != "TRENDING_DOWN":
            long_score += 12
            long_setup.append(f"range edge long ({dist_sup:.2f}% to support)")
        if dist_res <= 0.8 and m15 != "TRENDING_UP":
            short_score += 12
            short_setup.append(f"range edge short ({dist_res:.2f}% to resistance)")

    if range_width:
        if range_low <= cur <= range_high:
            long_score += 8
            long_setup.append(f"inside range [{range_low}-{range_high}]")
        if range_dir == "LONG" and cur >= range_high:
            long_score += 10
            long_setup.append(f"breakout above range ({range_high})")
        if range_dir == "SHORT" and cur <= range_low:
            short_score += 10
            short_setup.append(f"breakout below range ({range_low})")
        if range_dir == "LONG" and breakout_level and cur >= breakout_level:
            long_score += 4
            long_setup.append("range breakout momentum")
        if range_dir == "SHORT" and breakout_level and cur <= breakout_level:
            short_score += 4
            short_setup.append("range breakdown momentum")
        if extension_level and range_dir == "LONG" and cur >= extension_level:
            long_score += 3
            long_setup.append(f"extension target {extension_level}")
        if extension_level and range_dir == "SHORT" and cur <= extension_level:
            short_score += 3
            short_setup.append(f"extension target {extension_level}")
        if range_low and range_width:
            if cur - range_low <= range_width * 0.25:
                long_score += 5
                long_setup.append("near range low")
        if range_high and range_width:
            if range_high - cur <= range_width * 0.25:
                short_score += 5
                short_setup.append("near range high")

    # 5) Micro confirmation / stall near edge
    if ps15.get("detected"):
        pos = str(ps15.get("position") or "")
        if pos == "LOW":
            long_score += 5
            long_setup.append("stalling at range low")
        elif pos == "HIGH":
            short_score += 5
            short_setup.append("stalling at range high")

    # 6) POC as location aid
    poc_sig = poc.get("signal", "NO_DATA")
    poc_dir = poc.get("direction", "")
    if poc_sig in ("AT_POC", "NEAR_POC", "APPROACH_POC"):
        if poc_dir == "BELOW":
            long_score += 4
            long_setup.append(f"POC support ({poc_sig})")
        elif poc_dir == "ABOVE":
            short_score += 4
            short_setup.append(f"POC resistance ({poc_sig})")

    # 7) Orderflow only as secondary confirmation, not primary trigger
    if orderflow:
        cvd = orderflow.get("cvd", {}) or {}
        cvd_div = cvd.get("divergence", "NONE")
        if cvd_div == "BULLISH":
            long_score += 4
            long_setup.append("bullish CVD")
        elif cvd_div == "BEARISH":
            short_score += 4
            short_setup.append("bearish CVD")

    if long_score == 0 and short_score == 0:
        return {
            "ready": False,
            "score": 0,
            "direction": "NONE",
            "setup_type": "NONE",
            "reasons": ["нет явного location-based setup"]
        }

    if long_score >= short_score:
        reasons = long_setup or ["long setup"]
        return {
            "ready": long_score >= FAST_SETUP_MIN_SCORE,
            "score": int(long_score),
            "direction": "LONG",
            "setup_type": reasons[0],
            "reasons": reasons,
        }

    reasons = short_setup or ["short setup"]
    return {
        "ready": short_score >= FAST_SETUP_MIN_SCORE,
        "score": int(short_score),
        "direction": "SHORT",
        "setup_type": reasons[0],
        "reasons": reasons,
    }


def quick_score(context, orderflow=None):
    """
    Быстрый score 0-100 без Claude.
    Если score < MIN_QUICK_SCORE → пара пропускается.

    Критерии:
    - Есть ли тренд или боковик хотя бы на 2 из 3 торговых TF
    - Есть ли FVG или OB вблизи цены
    - Нет ли жёстких блоков (CHOPPY на всех TF)
    - Order flow не противоречит направлению
    """
    tfa = context["timeframes"]
    score = 0
    reasons = []

    # ── ЖЁСТКИЙ БЛОК: CHOPPY на 1D+4H+1H ─────────────────
    choppy_key = sum(
        1 for tf in ["1d", "4h", "1h"]
        if tfa[tf]["structure"] == "CHOPPY"
    )
    if choppy_key >= 3:
        return 0, ["БЛОК: все торговые TF в CHOPPY"]

    # ── СТРУКТУРА (макс 40) ────────────────────────────────

    # Считаем сколько TF имеют читаемую структуру
    readable = sum(
        1 for tf in ["1d", "4h", "1h", "15m"]
        if tfa[tf]["structure"] in ("TRENDING_UP", "TRENDING_DOWN", "RANGING")
    )

    if readable >= 3:
        score += 25
        reasons.append(f"+25 ({readable}/4 TF имеют структуру)")
    elif readable >= 2:
        score += 15
        reasons.append(f"+15 ({readable}/4 TF имеют структуру)")
    elif readable >= 1:
        score += 5
        reasons.append(f"+5 ({readable}/4 TF имеют структуру)")
    else:
        return 0, ["БЛОК: ни один торговый TF не имеет структуры"]

    # Совпадение 1D и 4H направления
    d1  = tfa["1d"]["structure"]
    h4  = tfa["4h"]["structure"]
    h1  = tfa["1h"]["structure"]
    m15 = tfa["15m"]["structure"]

    trend_aligned = (
        (d1 == "TRENDING_DOWN" and h4 == "TRENDING_DOWN") or
        (d1 == "TRENDING_UP"   and h4 == "TRENDING_UP")
    )
    if trend_aligned:
        score += 15
        reasons.append(f"+15 (1D и 4H оба {d1})")

    # Младшие TF подтверждают
    if h1 in ("TRENDING_DOWN", "TRENDING_UP"):
        score += 10
        reasons.append(f"+10 (1H имеет тренд: {h1})")
    elif m15 == "RANGING":
        score += 5
        reasons.append("+5 (15M RANGING — возможен вход у уровня)")

    # ── FVG / OB ВБЛИЗИ ЦЕНЫ (макс 20) ───────────────────

    fvg_near = False
    ob_near  = False

    for tf in ["4h", "1h", "15m"]:
        fvg = tfa[tf].get("fvg", {})
        ob  = tfa[tf].get("order_blocks", {})

        for zone in fvg.get("bullish", []) + fvg.get("bearish", []):
            if abs(zone.get("dist_pct", 99)) < 2.0:
                fvg_near = True

        for zone in ob.get("bullish", []) + ob.get("bearish", []):
            if abs(zone.get("dist_pct", 99)) < 2.0:
                ob_near = True

    if fvg_near and ob_near:
        score += 20
        reasons.append("+20 (FVG и OB вблизи цены)")
    elif fvg_near or ob_near:
        score += 10
        reasons.append("+10 (FVG или OB вблизи цены)")

    # ── ORDER FLOW (макс 20) ──────────────────────────────

    if orderflow:
        cvd = orderflow.get("cvd", {})
        ob_data = orderflow.get("orderbook", {})

        cvd_div    = cvd.get("divergence", "NONE")
        imbalance  = ob_data.get("imbalance", "BALANCED")

        # CVD дивергенция — сильный сигнал
        if cvd_div in ("BULLISH", "BEARISH"):
            score += 15
            reasons.append(f"+15 (CVD дивергенция: {cvd_div})")

        # Стакан перекошен
        if imbalance in ("BID_HEAVY", "ASK_HEAVY"):
            score += 5
            reasons.append(f"+5 (стакан: {imbalance})")

    return score, reasons


def screen_rules(context, macro_filter=None):
    """
    Python-версия правил Haiku screener.
    Детерминированная замена quick_screener.py.

    Возвращает:
      {"proceed": bool, "potential": "LONG|SHORT|NONE", "reason": str}
    """
    tfa = context["timeframes"]
    d1  = tfa["1d"]["structure"]
    h4  = tfa["4h"]["structure"]
    h1  = tfa["1h"]["structure"]
    adx_h4 = tfa["4h"].get("adx") or 0
    adx_d1 = tfa["1d"].get("adx") or 0

    f  = context.get("funding", {})
    funding_signal = f.get("signal", "")

    # Блок: все три торговых TF choppy
    if d1 == "CHOPPY" and h4 == "CHOPPY" and h1 == "CHOPPY":
        return {"proceed": False, "potential": "NONE", "reason": "all TF choppy"}

    # Блок: нет ни одного читаемого направления
    all_structures = [d1, h4, h1, tfa["15m"]["structure"]]
    if all(s == "CHOPPY" for s in all_structures):
        return {"proceed": False, "potential": "NONE", "reason": "no structure"}

    # Блок: extreme fear + bearish news + потенциал LONG
    if macro_filter:
        fg_value = macro_filter.get("fear_greed", {}).get("value", 50) or 50
        news_sentiment = macro_filter.get("news_ai", {}).get("sentiment", "") or ""
        if fg_value <= 20 and news_sentiment == "BEARISH":
            if d1 in ("TRENDING_UP", "RANGING") and h4 not in ("TRENDING_DOWN",):
                return {"proceed": False, "potential": "NONE", "reason": "extreme fear + bearish news, no long"}

    # Пропускаем: 1D+4H тренд совпадают
    if d1 == "TRENDING_UP" and h4 == "TRENDING_UP":
        return {"proceed": True, "potential": "LONG", "reason": "1D+4H trend aligned up"}
    if d1 == "TRENDING_DOWN" and h4 == "TRENDING_DOWN":
        return {"proceed": True, "potential": "SHORT", "reason": "1D+4H trend aligned down"}

    # Пропускаем: экстремальный funding → LIQUIDITY_HUNT
    if funding_signal in ("EXTREME_LONG", "EXTREME_SHORT"):
        potential = "SHORT" if funding_signal == "EXTREME_LONG" else "LONG"
        return {"proceed": True, "potential": potential, "reason": f"extreme funding: {funding_signal}"}

    # Пропускаем: 1D trending + ADX > 20
    if d1 == "TRENDING_UP" and adx_d1 > 20:
        return {"proceed": True, "potential": "LONG", "reason": f"1D trend + ADX {adx_d1:.0f}"}
    if d1 == "TRENDING_DOWN" and adx_d1 > 20:
        return {"proceed": True, "potential": "SHORT", "reason": f"1D trend + ADX {adx_d1:.0f}"}

    # Пропускаем: откат в тренде (1D trending + 4H ranging/choppy)
    if d1 == "TRENDING_UP" and h4 in ("RANGING", "CHOPPY"):
        return {"proceed": True, "potential": "LONG", "reason": "1D up + 4H pullback"}
    if d1 == "TRENDING_DOWN" and h4 in ("RANGING", "CHOPPY"):
        return {"proceed": True, "potential": "SHORT", "reason": "1D down + 4H pullback"}

    # Пропускаем: медвежий тренд на 3 TF с сильным ADX
    if d1 == "TRENDING_DOWN" and h4 == "TRENDING_DOWN" and h1 == "TRENDING_DOWN" and adx_h4 > 25:
        return {"proceed": True, "potential": "SHORT", "reason": f"strong 3TF downtrend ADX {adx_h4:.0f}"}

    # ── RANGE_TRADING при боковике 1D ─────────────────────────────────────────
    # Если 1D в RANGING — рынок в диапазоне, LONG у нижней границы, SHORT у верхней.
    # Это добавляет сигналы в оба направления когда трендовые стратегии недоступны.
    if d1 == "RANGING":
        if h1 in ("TRENDING_UP", "RANGING"):
            return {"proceed": True, "potential": "LONG", "reason": "1D ranging + 1H up/ranging → range bounce LONG"}
        if h1 in ("TRENDING_DOWN", "RANGING"):
            return {"proceed": True, "potential": "SHORT", "reason": "1D ranging + 1H down/ranging → range fade SHORT"}
        return {"proceed": True, "potential": "NONE", "reason": "1D ranging, no 1H direction yet"}

    # ── КОНТРТРЕНДОВЫЙ ВХОД при BEAR/BULL FATIGUE ─────────────────────────────
    # BEAR_FATIGUE 4H при 1D+4H DOWN = тренд угасает → RANGE_TRADING отскок вверх.
    # Вместо блокировки SHORT предлагаем LONG (противоположное направление).
    # Проверяем fatigue через структуру: 4H всё ещё DOWN, но 1H уже RANGING/UP.
    if d1 == "TRENDING_DOWN" and h4 == "TRENDING_DOWN" and h1 in ("RANGING", "TRENDING_UP"):
        return {"proceed": True, "potential": "LONG", "reason": "bear fatigue: 1D+4H down but 1H ranging/up → range bounce"}
    if d1 == "TRENDING_UP" and h4 == "TRENDING_UP" and h1 in ("RANGING", "TRENDING_DOWN"):
        return {"proceed": True, "potential": "SHORT", "reason": "bull fatigue: 1D+4H up but 1H ranging/down → range fade"}

    return {"proceed": False, "potential": "NONE", "reason": "no qualifying setup"}


def should_analyze(context, orderflow=None, macro_filter=None, min_score=42):
    """
    Возвращает True если пара заслуживает анализа Claude.
    Включает детерминированные правила screener (без Haiku).
    """
    score, reasons = quick_score(context, orderflow)
    setup = detect_fast_setup(context, orderflow)

    merged_reasons = list(reasons)
    if setup.get("reasons"):
        merged_reasons.append(f"setup:{setup['direction']} score={setup['score']} {setup['setup_type']}")

    if score < min_score or not setup.get("ready"):
        if not setup.get("ready"):
            merged_reasons.append("нет качественного setup для LLM")
        return False, score, merged_reasons, setup

    # Детерминированный screener (замена Haiku)
    screen = screen_rules(context, macro_filter)
    if not screen["proceed"]:
        merged_reasons.append(f"screen_rules: {screen['reason']}")
        return False, score, merged_reasons, setup

    return True, score, merged_reasons, setup


if __name__ == "__main__":
    print("Pre-filter loaded OK")
