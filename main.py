"""
Main Pipeline
Оркестрирует всех агентов.
Запускает полный цикл анализа каждые 15 минут.
"""

import time
from datetime import datetime, timezone
import sys, os
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from agents.data_collector    import collect
from agents.context_analyzer  import build_context, analyze_timeframe
from agents.market_filter     import run as run_market_filter
from agents.smart_money       import get_all_positions, get_symbol_sentiment
from agents.analyst           import analyze
from agents.scoring           import calculate_score
from agents.position_monitor  import monitor_all
from agents.orderflow         import collect as collect_orderflow
from agents.trdr_collector    import collect as collect_trdr, get_symbol as get_trdr_symbol
from agents.pre_filter        import should_analyze
from agents.market_monitor    import check_triggers
from agents.self_analyzer     import run as run_self_analysis
from agents.telegram_notifier import (send_signal, send_macro_block,
                                      send_position_event, send_daily_report,
                                      send_system_alert, send_heartbeat, should_send,
                                      send_momentum_alert)
from agents.logger            import (save_signal, open_position,
                                      get_open_positions, get_pending_positions, get_stats,
                                      get_loss_streak, get_recent_loss_streak_24h,
                                      get_strategy_size_multiplier,
                                      log_system, log_filter_block,
                                      find_recent_similar_signal,
                                      format_history_for_claude,
                                      close_position, update_outcome,
                                      mark_signal_sent, mark_signal_position_mode,
                                      mark_signal_alert_type)
from config                   import (SYMBOLS, BINANCE_API_KEY, BINANCE_SECRET, CYCLE_INTERVAL_MIN,
                                      DELAY_BETWEEN_SYMBOLS, MAX_POSITIONS,
                                      LOSS_STREAK_PAUSE, DAILY_REPORT_HOUR_UTC,
                                      MIN_SCORE, WEEKEND_MIN_SCORE, WEEKEND_MAX_POSITIONS,
                                      RISK_PCT_PER_TRADE,
                                      PAPER_TRADING_ENABLED, PAPER_INCLUDE_HARD_BLOCKS,
                                      STOP_SYMBOL_ANALYSIS_AT_POSITIONS,
                                      REGULAR_ANALYSIS_MAX_CANDIDATES,
                                      TRIGGER_MAX_CANDIDATES_PER_CYCLE,
                                      MOMENTUM_ALERTS_ENABLED, MOMENTUM_MIN_SCORE, MOMENTUM_MIN_RR,
                                      MOMENTUM_PRICE_MOVE_PCT, MOMENTUM_MIN_ADX_15M, MOMENTUM_MIN_RVOL)
from config                   import (ENTRY_MAX_CHASE_PCT_RANGE, ENTRY_MAX_CHASE_PCT_OTHER,
                                      ENTRY_MAX_PROGRESS_TO_TP)

_last_report_hour = None
_macro_blocked_notified = False
_smart_money_cache = {"data": None, "time": 0}
_momentum_last_alert = {}  # {symbol: unix_ts}

MOMENTUM_COOLDOWN_SEC = 60 * 60  # 1h per symbol

# ── REGIME FLIP TRACKER ────────────────────────────────────────────
# Считает сколько пар перевернули направление (direction flipped) за
# последние REGIME_FLIP_WINDOW_MIN минут. Если >= REGIME_FLIP_THRESHOLD
# пар сменили направление в одну сторону — блокируем сигналы против
# этого направления на REGIME_FLIP_BLOCK_MIN минут.
# Факт: 04-02 с 10:00 до 14:00 было 20+ отмен "direction flipped to LONG"
# пока система продолжала генерировать SHORT-сигналы.
_regime_flip_events = []       # list of {"time": unix_ts, "to": "LONG"|"SHORT"}
REGIME_FLIP_WINDOW_MIN  = 90   # окно наблюдения
REGIME_FLIP_THRESHOLD   = 3    # минимум пар для срабатывания
REGIME_FLIP_BLOCK_MIN   = 120  # блок на 2 часа после срабатывания


def record_direction_flip(to_direction: str):
    """Записывает событие смены направления (вызывается из position_monitor)."""
    import time as _time
    _regime_flip_events.append({"time": _time.time(), "to": to_direction})
    # Чистим старые события за пределами окна
    cutoff = _time.time() - REGIME_FLIP_WINDOW_MIN * 60
    _regime_flip_events[:] = [e for e in _regime_flip_events if e["time"] >= cutoff]


def _regime_flip_blocked(direction: str) -> bool:
    """
    Возвращает True если текущее направление direction заблокировано
    из-за массового переворота рынка в противоположную сторону.
    """
    import time as _time
    now = _time.time()
    cutoff = now - REGIME_FLIP_WINDOW_MIN * 60
    opposite = "LONG" if direction == "SHORT" else "SHORT"
    recent_flips_to_opposite = [
        e for e in _regime_flip_events
        if e["time"] >= cutoff and e["to"] == opposite
    ]
    if len(recent_flips_to_opposite) >= REGIME_FLIP_THRESHOLD:
        # Проверяем что последний флип был не позже BLOCK_MIN назад
        last_flip_time = max(e["time"] for e in recent_flips_to_opposite)
        if now - last_flip_time <= REGIME_FLIP_BLOCK_MIN * 60:
            return True
    return False


def _trigger_rank(trig):
    """
    Чем выше score, тем раньше кандидат пойдёт в глубокий анализ.
    Ставим в приоритет структурные TECH-сетапы и сильные движения,
    но не анализируем всё подряд за одну минуту.
    """
    t = str(trig.get("trigger") or "")
    move = float(trig.get("change_pct") or 0.0)
    base = {
        "TECH_BREAKOUT_RETEST": 100,
        "TECH_RECLAIM": 95,
        "EXTREME_FUNDING": 85,
        "TECH_RANGE_EDGE": 80,
        "PRICE_MOVE": 70,
    }.get(t, 50)
    return base + min(move, 10.0)

# Секторальный маппинг для контроля корреляционного риска портфеля.
# Символы одного сектора сильно коррелируют → держать несколько нет смысла.
SECTOR_MAP = {
    "BTCUSDT":  "BTC",
    "ETHUSDT":  "ETH",
    "SOLUSDT":  "L1",
    "AVAXUSDT": "L1",
    "ADAUSDT":  "L1",
    "DOTUSDT":  "L1",
    "ATOMUSDT": "L1",
    "BNBUSDT":  "EXCHANGE",
    "DOGEUSDT": "MEME",
    "XRPUSDT":  "MEME",
    "LTCUSDT":  "MEME",
    "UNIUSDT":  "DEFI",
    "LINKUSDT": "DEFI",
    "INJUSDT":  "DEFI",
}

# Beta-коэффициент: чувствительность к BTC/рыночным движениям.
# HIGH-Beta: летают сильнее рынка в обе стороны.
# LOW-Beta:  более стабильные, первыми показывают разворот.
BETA_MAP = {
    "BTCUSDT":  "LOW",      # задаёт движение сам
    "ETHUSDT":  "LOW",      # устойчивее альтов
    "SOLUSDT":  "HIGH",     # сильная бета к BTC
    "AVAXUSDT": "HIGH",
    "ADAUSDT":  "LOW",      # медленный DeFi L1
    "DOTUSDT":  "LOW",
    "ATOMUSDT": "LOW",
    "BNBUSDT":  "LOW",      # exchange token, стабильнее
    "DOGEUSDT": "HIGH",     # мем, высокая волатильность
    "XRPUSDT":  "HIGH",     # ликвидный, но резкий
    "LTCUSDT":  "LOW",      # «цифровое серебро», стабильнее
    "UNIUSDT":  "LOW",      # DeFi, менее волатилен
    "LINKUSDT": "LOW",      # оракул, умеренная бета
    "INJUSDT":  "HIGH",     # активный DeFi L1
}

# Кэш макро и leaderboard для event-driven триггеров
_macro_cache = {"data": None}
_lb_cache    = {"data": None}

# Кэш результатов анализа: {symbol: {"price": float, "time": float, "no_trade": bool}}
# Option 3 (alive check): пропускаем монеты без движения (< ALIVE_PCT% за 15 мин)
# Option 5 (NO_TRADE cache): пропускаем Sonnet если уже сказал NO_TRADE и цена < NOTRADE_PCT%
_analysis_cache: dict    = {}
ALIVE_PCT                = 0.1   # % — ниже этого рынок "мёртвый", скипаем
NOTRADE_PCT              = 0.3   # % — при кэше NO_TRADE скипаем если цена не ушла дальше
ANALYSIS_CACHE_TTL       = 40 * 60  # 40 мин — кэш действует не более 2-3 циклов


def get_btc_structure():
    """
    Получает структуру BTC (1H и 4H) для корреляционного анализа альтов.
    Вызывается один раз в начале каждого цикла.
    """
    try:
        data = collect("BTCUSDT")
        if data is None:
            return None
        ctx = build_context(data)
        tfa = ctx["timeframes"]
        return {
            "1h_structure":  tfa["1h"]["structure"],
            "4h_structure":  tfa["4h"]["structure"],
            "1h_ema20":      tfa["1h"]["ema20"],
            "4h_ema20":      tfa["4h"]["ema20"],
            "price":         ctx["current_price"],
            "1h_momentum":   tfa["1h"].get("momentum_10", 0),
        }
    except Exception as e:
        print(f"  [BTC] Structure fetch error: {e}")
        return None


def get_eth_structure():
    """
    Получает структуру ETH (1H и 4H) как вторичный рыночный лидер.
    Используется для фильтрации сигналов по альтам.
    """
    try:
        data = collect("ETHUSDT")
        if data is None:
            return None
        ctx = build_context(data)
        tfa = ctx["timeframes"]
        return {
            "1h_structure": tfa["1h"]["structure"],
            "4h_structure": tfa["4h"]["structure"],
            "price":        ctx["current_price"],
        }
    except Exception as e:
        print(f"  [ETH] Structure fetch error: {e}")
        return None


def get_smart_money_cached():
    """Получает позиции топ-трейдеров с кэшем 30 минут"""
    import time as time_module
    now = time_module.time()
    if _smart_money_cache["data"] is None or now - _smart_money_cache["time"] > 1800:
        _smart_money_cache["data"] = get_all_positions()
        _smart_money_cache["time"] = now
        print("  [SmartMoney] Cache updated")
    else:
        age = int((now - _smart_money_cache["time"]) / 60)
        print(f"  [SmartMoney] Using cache ({age} min old)")
    return _smart_money_cache["data"]


def analyze_symbol(symbol, macro_filter, all_lb_positions, trdr_data=None, trigger=None):
    """Полный цикл анализа одной пары"""

    # ── ПОРТФЕЛЬНЫЕ ФИЛЬТРЫ ───────────────────────────────

    # Уже открыта позиция по паре
    # Paper позиции не должны блокировать анализ (иначе мы режем поток данных).
    # LIVE позиции блокируют повторный вход по символу.
    active_pos = get_open_positions(mode=None) + get_pending_positions(mode=None)
    open_pos = [p for p in active_pos if p["symbol"] == symbol]
    if open_pos:
        print(f"  → {symbol:12} SKIP (позиция уже открыта)")
        return None

    # Превышен лимит позиций (в выходные — жёстче)
    is_weekend     = macro_filter.get("is_weekend", False)
    max_pos_now    = WEEKEND_MAX_POSITIONS if is_weekend else MAX_POSITIONS
    min_score_now  = WEEKEND_MIN_SCORE     if is_weekend else MIN_SCORE
    if (len(get_open_positions()) + len(get_pending_positions())) >= max_pos_now:
        print(f"  → {symbol:12} SKIP (лимит {max_pos_now} позиций{' [WE]' if is_weekend else ''})")
        return None

    # Серия убытков — полная блокировка
    streak = get_loss_streak(symbol)
    if streak >= LOSS_STREAK_PAUSE:
        log_filter_block(symbol, f"серия {streak} убытков подряд")
        print(f"  → {symbol:12} SKIP (серия {streak} убытков)")
        return None

    # Динамический cooldown: 2+ стопа за 24h → повышаем порог до 90
    recent_losses = get_recent_loss_streak_24h(symbol)
    if recent_losses >= 2:
        min_score_now = max(min_score_now, 73)
        print(f"  → {symbol:12} [COOLDOWN: {recent_losses} стопа за 24ч — min_score={min_score_now}]")

    # ── СБОР ДАННЫХ ───────────────────────────────────────

    data = collect(symbol)
    if data is None:
        return None

    # ── ТЕХНИЧЕСКИЙ АНАЛИЗ ────────────────────────────────

    context = build_context(data)

    # ── ALIVE CHECK + NO_TRADE CACHE (Option 3 + 5) ───────
    _cur_price = context["current_price"]
    _now_ts    = time.time()
    _cached    = _analysis_cache.get(symbol, {})

    if _cached:
        _delta = abs(_cur_price - _cached["price"]) / _cached["price"] * 100
        _age   = _now_ts - _cached["time"]
        if _age <= ANALYSIS_CACHE_TTL:
            if _delta < NOTRADE_PCT and _cached.get("no_trade"):
                print(f"  → {symbol:12} SKIP (кэш NO_TRADE, цена ±{_delta:.2f}%)")
                return None
            if _delta < ALIVE_PCT:
                print(f"  → {symbol:12} SKIP (alive: ±{_delta:.2f}% — нет движения)")
                return None

    _analysis_cache[symbol] = {"price": _cur_price, "time": _now_ts, "no_trade": False}

    context["fear_greed"]    = macro_filter.get("fear_greed")
    context["btc_dominance"] = macro_filter.get("btc_dominance")

    # ── LEADERBOARD ───────────────────────────────────────

    lb_sentiment = get_symbol_sentiment(symbol, all_lb_positions)

    # ── ИСТОРИЯ ───────────────────────────────────────────

    history = format_history_for_claude(symbol)

    # ── ORDER FLOW ────────────────────────────────────────

    of_data = collect_orderflow(symbol)

    # ── TRDR (кросс-биржевые агрегированные данные) ───────

    context["trdr"] = get_trdr_symbol(symbol, trdr_data)

    # ── PRE-FILTER (без Claude) ───────────────────────────

    passes, pre_score, pre_reasons, setup_gate = should_analyze(context, of_data, macro_filter)
    if not passes:
        print(f"  → {symbol:12} SKIP (pre-filter score:{pre_score} — {pre_reasons[0]})")
        return None

    screen_result = {
        "proceed": True,
        "potential": setup_gate.get("direction", "NONE"),
        "reason": f"setup:{setup_gate.get('setup_type', '')}"
    }

    # ── КЛАСТЕРИЗАЦИЯ СИГНАЛОВ ────────────────────────────
    # Если 2 позиции в одну сторону уже открыты — третью
    # открываем только при подтверждении BTC-тренда.
    # Проверяем до Sonnet чтобы сэкономить токены.

    potential = screen_result.get("potential", "NONE")

    # ── REGIME FLIP BLOCK ─────────────────────────────────
    # Если за последние 90 мин 3+ пар сменили направление в сторону
    # противоположную нашему сигналу — рынок уже развернулся, блокируем.
    # Пример: 04-02 — 20+ "direction flipped to LONG" при продолжении SHORT-сигналов.
    if potential in ("LONG", "SHORT") and _regime_flip_blocked(potential):
        opposite = "LONG" if potential == "SHORT" else "SHORT"
        print(f"  → {symbol:12} SKIP "
              f"(Regime Flip: рынок массово перешёл в {opposite} за 90 мин)")
        log_filter_block(symbol, f"Regime Flip: {REGIME_FLIP_THRESHOLD}+ пар перешли в {opposite}, блок на {REGIME_FLIP_BLOCK_MIN} мин")
        return None

    # ── INVENTORY RISK: перекос позиций по направлению ────────
    # 2 позиции в одну сторону → 3-ю разрешаем ТОЛЬКО при
    # BTC Moonshot: 1H И 4H оба в сильном тренде в ту же сторону.
    # Логика: 3 LONG на альты = 3× риск при любом падении BTC.
    # Требование обоих TF строже предыдущего фильтра (только 1H).

    if potential in ("LONG", "SHORT"):
        open_pos_now = get_open_positions(mode=None) + get_pending_positions(mode=None)
        same_dir     = [p for p in open_pos_now if p["direction"] == potential]
        if len(same_dir) >= 2:
            btc_struct = macro_filter.get("btc_structure") or {}
            btc_h1     = btc_struct.get("1h_structure", "")
            btc_h4     = btc_struct.get("4h_structure", "")
            btc_moonshot = (
                (potential == "LONG"  and (btc_h1 == "TRENDING_UP"   or btc_h4 == "TRENDING_UP"))  or
                (potential == "SHORT" and (btc_h1 == "TRENDING_DOWN"  or btc_h4 == "TRENDING_DOWN"))
            )
            if not btc_moonshot:
                print(f"  → {symbol:12} SKIP "
                      f"(Inventory Risk: {len(same_dir)} {potential} открыто, "
                      f"BTC 1H={btc_h1} 4H={btc_h4} — не Moonshot)")
                log_filter_block(symbol, f"Inventory Risk: {len(same_dir)} {potential}, BTC не Moonshot")
                return None

    # ── КОРРЕЛЯЦИОННЫЙ РИСК ПОРТФЕЛЯ ─────────────────────
    # Если в портфеле уже есть позиция из того же сектора — пропускаем.
    # Пример: SOL + AVAX оба в L1 → при падении BTC бьют стоп одновременно.
    # Исключение: BTC и ETH — самостоятельные активы, всегда разрешены.

    if potential in ("LONG", "SHORT"):
        my_sector    = SECTOR_MAP.get(symbol, "OTHER")
        open_pos_now = get_open_positions(mode=None) + get_pending_positions(mode=None)
        same_sector  = [
            p for p in open_pos_now
            if SECTOR_MAP.get(p["symbol"], "OTHER") == my_sector
            and my_sector not in ("BTC", "ETH", "OTHER")
        ]
        if len(same_sector) >= 2:
            existing = same_sector[0]["symbol"]
            print(f"  → {symbol:12} SKIP "
                  f"(сектор {my_sector} уже занят {len(same_sector)} позициями — корреляционный риск)")
            return None

    # ── AI АНАЛИЗ (Tiered: Sonnet если pre_score>=60, иначе Haiku) ─

    analysis = analyze(context, macro_filter, lb_sentiment, history, of_data,
                       trdr=context.get("trdr"), pre_score=pre_score)

    # Кэшируем результат: NO_TRADE → следующий цикл пропустим если цена не ушла
    if symbol in _analysis_cache:
        _analysis_cache[symbol]["no_trade"] = (analysis.get("signal") == "NO TRADE")

    # ── PERIOD SETTLEMENT: запрет за 5 мин до закрытия 4H свечи ──
    # Закрытие 4H свечи (00:00, 04:00, 08:00, 12:00, 16:00, 20:00 UTC):
    # фонды сводят позиции — «вертолёты» и spike-манипуляции.
    # Ждём первых свечей новой 4H, когда пыль осядет.
    _ps_now = datetime.now(timezone.utc)
    if _ps_now.hour % 4 == 3 and _ps_now.minute >= 55:
        print(f"  → {symbol:12} SKIP (Period Settlement: 5 мин до закрытия 4H)")
        log_filter_block(symbol, "Period Settlement: 5 мин до закрытия 4H")
        return None

    # ── ASIAN RANGE RECLAIM: блок BREAKOUT в London fakeout окне ────
    # Лондон открывается в 11:00 UTC и делает ложный пробой границ
    # азиатской сессии (03:00–09:00 UTC) для сбора ликвидности.
    # BREAKOUT у Asian High/Low в 11:00–12:00 UTC → высокий риск fakeout.

    if analysis.get("strategy") == "BREAKOUT":
        _now_ar = datetime.now(timezone.utc)
        if 11 <= _now_ar.hour < 12:
            asian_range = context.get("asian_range")
            if asian_range:
                cur_p_ar = context["current_price"]
                ar_high  = asian_range.get("high", 0)
                ar_low   = asian_range.get("low",  0)
                near_high = ar_high > 0 and abs(cur_p_ar - ar_high) / ar_high < 0.005
                near_low  = ar_low  > 0 and abs(cur_p_ar - ar_low)  / ar_low  < 0.005
                if near_high or near_low:
                    boundary = "High" if near_high else "Low"
                    print(f"  → {symbol:12} SKIP "
                          f"(Asian Range: BREAKOUT у Asian {boundary} в London open)")
                    log_filter_block(symbol,
                        f"Asian Range: BREAKOUT у Asian {boundary} в London open (11:xx UTC)")
                    return None

    # ── KELLY LITE: размер позиции по винрейту стратегии ──
    # Корректируем position_size_pct на основе исторического винрейта.
    # Работает только при наличии 10+ закрытых сделок по стратегии.

    strategy_name = analysis.get("strategy", "")
    kelly_mult    = get_strategy_size_multiplier(strategy_name, min_trades=5)
    if kelly_mult != 1.0 and analysis.get("position_size_pct"):
        old_size = analysis["position_size_pct"]
        analysis["position_size_pct"] = round(
            min(max(old_size * kelly_mult, 0.5), 5.0), 1
        )
        print(f"  [Kelly] {strategy_name}: mult={kelly_mult} "
              f"→ size {old_size}% -> {analysis['position_size_pct']}%")

    # ── VOLATILITY-WEIGHTED POSITION SIZE ─────────────────
    # Фиксированный риск в USD: размер = RISK% / SL_dist%
    # Большой стоп → маленькая позиция; узкий стоп → большая позиция.
    # Ограничиваем итог: [0.5%, 5.0%].

    entry_vw = analysis.get("entry")
    sl_vw    = analysis.get("sl")
    if entry_vw and sl_vw:
        try:
            entry_f = float(entry_vw)
            sl_f    = float(sl_vw)
            if entry_f > 0:
                sl_dist = abs(entry_f - sl_f) / entry_f
                if sl_dist >= 0.001:
                    base_size = RISK_PCT_PER_TRADE / (sl_dist * 100)
                    vw_size   = round(min(max(base_size * kelly_mult, 0.5), 5.0), 1)
                    old_size  = analysis.get("position_size_pct", "?")
                    if old_size != vw_size:
                        analysis["position_size_pct"] = vw_size
                        print(f"  [VolSize] {symbol}: SL dist {sl_dist*100:.1f}% "
                              f"→ {old_size}%→{vw_size}% (kelly×{kelly_mult})")
        except (ValueError, TypeError):
            pass

    # ── SCORING ───────────────────────────────────────────

    score, breakdown = calculate_score(
        context, analysis, lb_sentiment, macro_filter, of_data
    )

    # ── Staleness / chasing protection ─────────────────────
    # Если цена уже сильно ушла от Entry (особенно в RANGE_TRADING),
    # сигнал становится "догоняющим" и часто даёт ложные входы.
    stale = False
    stale_reason = None
    try:
        sig_dir = analysis.get("signal")
        strat   = analysis.get("strategy") or ""
        entry_v = analysis.get("entry")
        tp_v    = analysis.get("tp")
        cur     = float(context.get("current_price") or 0)
        entry_f = float(entry_v) if entry_v is not None else None
        tp_f    = float(tp_v) if tp_v is not None else None
        if sig_dir in ("LONG", "SHORT") and entry_f and cur > 0:
            max_chase = ENTRY_MAX_CHASE_PCT_RANGE if strat == "RANGE_TRADING" else ENTRY_MAX_CHASE_PCT_OTHER
            if sig_dir == "LONG":
                chase_pct = (cur - entry_f) / entry_f * 100
            else:
                chase_pct = (entry_f - cur) / entry_f * 100

            if chase_pct > max_chase:
                stale = True
                stale_reason = f"Цена ушла от Entry на {chase_pct:.2f}% (лимит {max_chase:.2f}%)"

            # Если уже почти дошли до TP — сигнал поздний
            if (not stale) and tp_f:
                denom = abs(tp_f - entry_f)
                if denom > 0:
                    progress = abs(cur - entry_f) / denom
                    if progress >= ENTRY_MAX_PROGRESS_TO_TP:
                        stale = True
                        stale_reason = f"Уже {progress*100:.1f}% пути к TP (лимит {ENTRY_MAX_PROGRESS_TO_TP*100:.0f}%)"
    except Exception:
        pass

    if stale:
        breakdown["STALE"] = f"SKIP SEND: {stale_reason}"

    # ── ЛОГИРОВАНИЕ ───────────────────────────────────────

    recent_similar = None
    if (not stale) and analysis.get("signal") in ("LONG", "SHORT"):
        recent_similar = find_recent_similar_signal(symbol, analysis)
        if recent_similar:
            prev_ts = recent_similar.get("timestamp", "?")
            prev_entry = recent_similar.get("entry")
            print(f"  → {symbol:12} SKIP (duplicate setup: recent signal at {prev_ts}, entry {prev_entry})")
            log_filter_block(symbol, f"duplicate setup cooldown: recent signal at {prev_ts}")
            return None

    signal_id = save_signal(
        symbol, context, analysis, score,
        pre_score=pre_score, pre_reasons=pre_reasons,
        score_breakdown=breakdown
    )

    # ── ВЫВОД В ТЕРМИНАЛ ──────────────────────────────────

    sig  = analysis.get("signal", "NO TRADE")
    conf = analysis.get("confidence", "LOW")
    rr   = analysis.get("rr")
    rr_s = f"R:R:{rr}" if rr else ""
    sent = ""

    # ── ОТПРАВКА В TELEGRAM ───────────────────────────────

    normal_sent = False
    if (not stale) and should_send(analysis, score) and score >= min_score_now:
        normal_sent = send_signal(
            symbol, data["current_price"],
            analysis, score, breakdown,
            macro_filter, lb_sentiment, of_data
        )
        sent = "✅ SENT" if normal_sent else "⚠️ TG FAIL"

    # ── MOMENTUM ALERT (only from PRICE_MOVE trigger) ─────────────
    momentum_sent = False
    if (not stale) and (not normal_sent) and MOMENTUM_ALERTS_ENABLED and trigger and trigger.get("trigger") == "PRICE_MOVE":
        try:
            now_ts = time.time()
            last_ts = _momentum_last_alert.get(symbol, 0)
            if now_ts - last_ts >= MOMENTUM_COOLDOWN_SEC:
                trig_pct = float(trigger.get("change_pct") or 0)
                trig_dir = str(trigger.get("direction") or "")

                sig_dir = analysis.get("signal")
                rr_val = float(analysis.get("rr") or 0)
                hard_blocked = "HARD_BLOCK" in (breakdown or {})
                adx15 = float((context.get("timeframes", {}).get("15m", {}) or {}).get("adx") or 0)
                rvol_raw = context.get("rvol")
                rvol_val = float(rvol_raw) if rvol_raw is not None else None

                t15 = (context.get("timeframes", {}).get("15m", {}) or {})
                struct15 = t15.get("structure")
                br = t15.get("breakout_retest", {}) or {}
                choch = t15.get("choch", {}) or {}
                reclaim = t15.get("reclaim", {}) or {}

                if trig_dir == "UP":
                    impulse_ok = (
                        struct15 == "TRENDING_UP" or
                        bool(br.get("bullish")) or
                        bool(choch.get("bullish")) or
                        bool(reclaim.get("bullish"))
                    )
                elif trig_dir == "DOWN":
                    impulse_ok = (
                        struct15 == "TRENDING_DOWN" or
                        bool(br.get("bearish")) or
                        bool(choch.get("bearish")) or
                        bool(reclaim.get("bearish"))
                    )
                else:
                    impulse_ok = False

                cvd_div = (of_data.get("cvd", {}) or {}).get("divergence", "NONE")
                of_veto = (trig_dir == "UP" and cvd_div == "BEARISH") or (trig_dir == "DOWN" and cvd_div == "BULLISH")

                passes = (
                    (trig_pct >= MOMENTUM_PRICE_MOVE_PCT) and
                    (score >= MOMENTUM_MIN_SCORE) and
                    (rr_val >= MOMENTUM_MIN_RR) and
                    (not hard_blocked) and
                    (adx15 >= MOMENTUM_MIN_ADX_15M) and
                    (rvol_val is None or rvol_val >= MOMENTUM_MIN_RVOL) and
                    impulse_ok and
                    (not of_veto) and
                    (
                        (trig_dir == "UP" and sig_dir == "LONG") or
                        (trig_dir == "DOWN" and sig_dir == "SHORT")
                    )
                )

                if passes:
                    momentum_sent = send_momentum_alert(
                        symbol, data["current_price"],
                        analysis, score, breakdown,
                        macro_filter, lb_sentiment,
                        trigger_detail=trigger.get("detail", ""),
                        orderflow=of_data
                    )
                    if momentum_sent:
                        _momentum_last_alert[symbol] = now_ts
                        sent = "⚡ MOMENTUM"
        except Exception as _merr:
            log_system("MOMENTUM_ERROR", f"{symbol}: {_merr}")

    sent_any = bool(normal_sent or momentum_sent)

    # Фиксируем факт отправки и тип уведомления
    mark_signal_sent(symbol, signal_id, sent_any)
    if sent_any:
        mark_signal_alert_type(symbol, signal_id, "NORMAL" if normal_sent else "MOMENTUM")

    # ── PAPER/LIVE TRACKING (autolabel outcomes) ───────────
    # Для любого LONG/SHORT (с entry/sl/tp) открываем позицию для мониторинга:
    # - LIVE  если удалось отправить в Telegram
    # - PAPER если не отправляли/не прошли порог, но paper включён
    sig_dir = analysis.get("signal")
    has_levels = analysis.get("entry") is not None and analysis.get("sl") is not None and analysis.get("tp") is not None
    hard_blocked = "HARD_BLOCK" in (breakdown or {})
    allow_paper_open = PAPER_TRADING_ENABLED and (PAPER_INCLUDE_HARD_BLOCKS or not hard_blocked)

    if (not stale) and sig_dir in ("LONG", "SHORT") and has_levels and (sent_any or allow_paper_open):
        mode = "LIVE" if sent_any else "PAPER"
        open_position(
            symbol, signal_id,
            analysis["entry"], analysis["sl"], analysis["tp"],
            sig_dir, analysis.get("position_size_pct", 1.0),
            mode=mode,
            status="PENDING"
        )
        mark_signal_position_mode(symbol, signal_id, mode)

    print(f"  → {symbol:12} {sig:8} | {analysis.get('strategy',''):20} | "
          f"score:{score:3} | {conf:6} | {rr_s:8} {sent}")

    alert_type = "NORMAL" if normal_sent else ("MOMENTUM" if momentum_sent else None)
    return {
        "symbol": symbol,
        "signal": analysis,
        "score": score,
        "id": signal_id,
        "sent": sent_any,
        "alert_type": alert_type,
    }


def run_cycle():
    """Один полный цикл анализа всех пар"""
    global _macro_blocked_notified, _macro_cache, _lb_cache

    now = datetime.now(timezone.utc)
    print(f"\n{'='*65}")
    print(f"  CYCLE: {now.strftime('%Y-%m-%d %H:%M UTC')}")
    print(f"{'='*65}")

    # ── ЧАС ТИШИНЫ: 23:45–00:30 UTC ──────────────────────
    # Смена дневной свечи — зона манипуляций и ложных импульсов.
    # Маркет-мейкеры часто двигают цену перед сменой дневки.
    # Не открываем новые позиции в этот период.
    minute_of_day = now.hour * 60 + now.minute
    in_silence = minute_of_day >= 23 * 60 + 45 or minute_of_day <= 30
    if in_silence:
        print("  🔇 ЧАС ТИШИНЫ (23:45–00:30 UTC) — пропускаем анализ новых входов")
        # Мониторинг позиций продолжается — только новые входы заблокированы
        position_events = monitor_all()
        for event in position_events:
            if event.get("mode", "LIVE") == "LIVE":
                send_position_event(event)
                log_system("POSITION_EVENT", event["message"])
        return []

    # ── FRIDAY SETTLEMENT: после 21:00 UTC пятницы ────────
    # Крипто-деривативы имеют повышенную волатильность и манипуляции
    # перед еженедельным расчётом. Новые входы не открываем.
    if now.weekday() == 4 and now.hour >= 21:
        print("  🔇 FRIDAY SETTLEMENT (21:00+ UTC) — пропускаем анализ новых входов")
        position_events = monitor_all()
        for event in position_events:
            if event.get("mode", "LIVE") == "LIVE":
                send_position_event(event)
                log_system("POSITION_EVENT", event["message"])
        return []

    # ── МОНИТОРИНГ ПОЗИЦИЙ ────────────────────────────────

    position_events = monitor_all()
    for event in position_events:
        if event.get("mode", "LIVE") == "LIVE":
            send_position_event(event)
            log_system("POSITION_EVENT", event["message"])

    # Если уже достаточно активных позиций — не тратим токены на полный анализ всех символов.
    active_pos = get_open_positions(mode=None) + get_pending_positions(mode=None)
    if len(active_pos) >= STOP_SYMBOL_ANALYSIS_AT_POSITIONS:
        print(f"  ⏸ POSITION LIMIT: {len(active_pos)} активных (порог {STOP_SYMBOL_ANALYSIS_AT_POSITIONS}) "
              f"— пропускаем анализ новых входов")
        return []

    # ── МАКРО ФИЛЬТР ──────────────────────────────────────

    macro = run_market_filter()

    if not macro["trade_allowed"]:
        if not _macro_blocked_notified:
            send_macro_block(macro["reason"], macro)
            _macro_blocked_notified = True
        print(f"  🚫 MACRO BLOCKED: {macro['reason']}")
        return []

    _macro_blocked_notified = False

    # Предупреждения
    for w in macro.get("warnings", []):
        print(f"  {w}")

    # ── LEADERBOARD ───────────────────────────────────────

    all_lb_positions = get_smart_money_cached()

    # Weekend Mode — повышенный порог и лимит позиций по выходным
    is_weekend = now.weekday() >= 5   # 5=Saturday, 6=Sunday
    macro["is_weekend"] = is_weekend
    if is_weekend:
        print(f"  ⚠️  WEEKEND MODE: min_score={WEEKEND_MIN_SCORE}, "
              f"max_pos={WEEKEND_MAX_POSITIONS} (сб/вс, низкая ликвидность)")

    # BTC структура для корреляционного анализа альтов
    btc_struct = get_btc_structure()
    macro["btc_structure"] = btc_struct
    if btc_struct:
        print(f"  [BTC] 1H:{btc_struct['1h_structure']} 4H:{btc_struct['4h_structure']} "
              f"price:{btc_struct['price']}")

    # ETH структура как вторичный лидер альтов
    eth_struct = get_eth_structure()
    macro["eth_structure"] = eth_struct
    if eth_struct:
        print(f"  [ETH] 1H:{eth_struct['1h_structure']} 4H:{eth_struct['4h_structure']} "
              f"price:{eth_struct['price']}")

    # Beta-карта для scoring (передаём через macro)
    macro["beta_map"] = BETA_MAP

    # Кэшируем для event-driven триггеров
    _macro_cache["data"] = macro
    _lb_cache["data"]    = all_lb_positions

    print(f"  Scanning {len(SYMBOLS)} symbols for shortlist...\n"
          f"  {'SYMBOL':12} {'FAST':6} | {'SETUP':6} | {'DIR':5} | {'SETUP TYPE'}")
    print(f"  {'-'*72}")

    active_symbols = {
        p["symbol"] for p in (get_open_positions(mode=None) + get_pending_positions(mode=None))
    }
    candidates = []

    for symbol in SYMBOLS:
        try:
            if symbol in active_symbols:
                print(f"  -> {symbol:12} SKIP   | open/pending position")
                continue

            data = collect(symbol)
            if data is None:
                print(f"  -> {symbol:12} SKIP   | no data")
                continue

            context = build_context(data)
            context["fear_greed"] = macro.get("fear_greed")
            context["btc_dominance"] = macro.get("btc_dominance")

            passes, pre_score, _, setup_gate = should_analyze(context, None)
            setup_score = int(setup_gate.get("score", 0) or 0)
            direction = setup_gate.get("direction", "NONE")
            setup_type = setup_gate.get("setup_type", "NONE")

            if not passes:
                print(f"  -> {symbol:12} {pre_score:>6} | {setup_score:>6} | {direction:5} | no shortlist")
                continue

            rank_score = pre_score + setup_score
            candidates.append({
                "symbol": symbol,
                "rank_score": rank_score,
                "pre_score": pre_score,
                "setup_score": setup_score,
                "direction": direction,
                "setup_type": setup_type,
            })
            print(f"  -> {symbol:12} {pre_score:>6} | {setup_score:>6} | {direction:5} | {setup_type}")
        except Exception as e:
            print(f"  -> {symbol:12} ERROR  | shortlist failed: {e}")
            log_system("SHORTLIST_ERROR", f"{symbol}: {e}")

        time.sleep(DELAY_BETWEEN_SYMBOLS)

    candidates.sort(
        key=lambda x: (x["rank_score"], x["setup_score"], x["pre_score"]),
        reverse=True
    )
    shortlist = candidates[:REGULAR_ANALYSIS_MAX_CANDIDATES]

    if shortlist:
        short_names = ", ".join(f"{c['symbol']}({c['rank_score']})" for c in shortlist)
        print(f"\n  [Shortlist] top-{len(shortlist)}: {short_names}")
    else:
        print(f"\n  [Shortlist] no strong candidates this cycle")
        return []

    trdr_data = collect_trdr()

    print(f"\n  Deep analysis for {len(shortlist)} shortlist candidates...\n"
          f"  {'SYMBOL':12} {'SIGNAL':8} | {'STRATEGY':20} | "
          f"{'SCORE':5} | {'CONF':6} | {'R:R':8}")
    print(f"  {'-'*63}")

    results       = []
    signals_sent  = 0

    for candidate in shortlist:
        symbol = candidate["symbol"]
        try:
            result = analyze_symbol(symbol, macro, all_lb_positions, trdr_data)
            if result:
                results.append(result)
                _eff_min = WEEKEND_MIN_SCORE if macro.get("is_weekend") else MIN_SCORE
                if result["score"] >= _eff_min and \
                   result["signal"].get("signal") != "NO TRADE":
                    signals_sent += 1
        except Exception as e:
            print(f"  в†’ {symbol:12} ERROR: {e}")
            log_system("ERROR", f"{symbol}: {e}")

        time.sleep(DELAY_BETWEEN_SYMBOLS)

    print(f"\n  {'='*63}")
    print(f"  Done: {len(results)}/{len(shortlist)} | "
          f"Signals sent: {signals_sent}")

    return results

    # ── TRDR SCREENER (один раз на цикл, кэш 15 мин) ─────
    # Кросс-биржевые данные: OBD, ликвидации, L/S, фандинг.
    # Загружается параллельно с анализом благодаря кэшированию.

    trdr_data = collect_trdr()

    # ── АНАЛИЗ ПАР ────────────────────────────────────────

    print(f"  Analyzing {len(SYMBOLS)} symbols...\n"
          f"  {'SYMBOL':12} {'SIGNAL':8} | {'STRATEGY':20} | "
          f"{'SCORE':5} | {'CONF':6} | {'R:R':8}")
    print(f"  {'-'*63}")

    results       = []
    signals_sent  = 0

    for symbol in SYMBOLS:
        try:
            result = analyze_symbol(symbol, macro, all_lb_positions, trdr_data)
            if result:
                results.append(result)
                _eff_min = WEEKEND_MIN_SCORE if macro.get("is_weekend") else MIN_SCORE
                if result["score"] >= _eff_min and \
                   result["signal"].get("signal") != "NO TRADE":
                    signals_sent += 1
        except Exception as e:
            print(f"  → {symbol:12} ERROR: {e}")
            log_system("ERROR", f"{symbol}: {e}")

        time.sleep(DELAY_BETWEEN_SYMBOLS)

    print(f"\n  {'='*63}")
    print(f"  Done: {len(results)}/{len(SYMBOLS)} | "
          f"Signals sent: {signals_sent}")

    return results


def check_daily_report():
    """Отправляет ежедневный отчёт и запускает самоанализ"""
    global _last_report_hour
    hour = datetime.now(timezone.utc).hour

    if hour == DAILY_REPORT_HOUR_UTC and _last_report_hour != hour:
        _last_report_hour = hour

        # Ежедневный отчёт
        stats    = get_stats()
        open_pos = get_open_positions()
        send_daily_report(stats, open_pos)
        log_system("DAILY_REPORT", f"Sent. Stats: {stats}")
        print("  [Report] Daily report sent.")

        # Самоанализ системы
        run_self_analysis()
        print("  [SelfAnalyzer] Daily self-analysis completed.")


def _check_positions_history(positions):
    """
    При старте системы проверяет что происходило с ценой
    пока система была выключена.
    Смотрит исторические свечи с момента открытия позиции.
    Если цена касалась SL или TP — закрывает позицию.
    """
    from binance.client import Client as BClient

    try:
        client = BClient(BINANCE_API_KEY, BINANCE_SECRET)
    except Exception as e:
        print(f"  [Startup] Binance error: {e}")
        return

    for pos in positions:
        symbol    = pos["symbol"]
        direction = pos["direction"]
        entry     = pos["entry"]
        sl        = pos["sl"]
        tp        = pos["tp"]
        signal_id = pos["signal_id"]
        opened_at = pos.get("opened_at", "")

        # Парсим время открытия
        try:
            dt = datetime.strptime(opened_at, "%Y-%m-%d %H:%M:%S UTC")
            dt = dt.replace(tzinfo=timezone.utc)
            start_ts = int(dt.timestamp() * 1000)
        except Exception:
            print(f"  [Startup] {symbol}: не удалось распарсить время открытия")
            continue

        # Получаем свечи с момента открытия до сейчас
        try:
            klines = client.futures_klines(
                symbol=symbol,
                interval="15m",
                startTime=start_ts,
                limit=500
            )
        except Exception as e:
            print(f"  [Startup] {symbol}: ошибка получения свечей: {e}")
            continue

        if not klines:
            continue

        # Проверяем каждую свечу — касалась ли цена SL или TP
        outcome      = None
        close_price  = None
        close_time   = None

        for k in klines:
            candle_high = float(k[2])
            candle_low  = float(k[3])
            candle_time = k[0]

            if direction == "LONG":
                if candle_low <= sl:
                    outcome     = "LOSS"
                    close_price = sl
                    close_time  = candle_time
                    break
                if candle_high >= tp:
                    outcome     = "WIN"
                    close_price = tp
                    close_time  = candle_time
                    break
            else:  # SHORT
                if candle_high >= sl:
                    outcome     = "LOSS"
                    close_price = sl
                    close_time  = candle_time
                    break
                if candle_low <= tp:
                    outcome     = "WIN"
                    close_price = tp
                    close_time  = candle_time
                    break

        if outcome:
            close_position(symbol, outcome, close_price, signal_id=signal_id, mode=pos.get("mode"))
            update_outcome(symbol, signal_id, outcome, close_price)
            emoji = "🟢" if outcome == "WIN" else "🔴"
            msg   = (f"{emoji} [Startup] {symbol} {direction} — "
                     f"{outcome} @ {close_price} (произошло пока система была выключена)")
            print(f"  {msg}")
            send_position_event({"message": msg})
            log_system("STARTUP_CLOSE", msg)
        else:
            # Получаем текущую цену
            try:
                ticker = client.futures_symbol_ticker(symbol=symbol)
                price  = float(ticker["price"])
                print(f"  [Startup] {symbol}: позиция активна, цена {price} "
                      f"(SL:{sl} TP:{tp})")
            except Exception:
                print(f"  [Startup] {symbol}: позиция активна")


def reconcile_positions():
    """
    Сверка positions.json с реальными позициями Binance Futures.

    Вызывается каждый час. Если бот записал позицию, но она уже закрыта
    на бирже (SL сработал пока бот был недоступен или произошёл сбой) —
    закрываем её в логах и оповещаем пользователя.

    Сравниваем по символу: если у нас OPEN, а на бирже positionAmt == 0 →
    позиция закрыта вне системы → помечаем как CANCELLED.
    """
    local_positions = get_open_positions()
    if not local_positions:
        return

    from binance.client import Client as BClient
    try:
        client = BClient(BINANCE_API_KEY, BINANCE_SECRET)
    except Exception as e:
        log_system("RECONCILE_ERROR", f"Binance init error: {e}")
        return

    try:
        binance_positions = client.futures_position_information()
        # {symbol: positionAmt}
        binance_map = {
            p["symbol"]: float(p["positionAmt"])
            for p in binance_positions
        }
    except Exception as e:
        log_system("RECONCILE_ERROR", f"Не удалось получить позиции Binance: {e}")
        return

    for pos in local_positions:
        symbol    = pos["symbol"]
        direction = pos["direction"]
        binance_amt = binance_map.get(symbol, 0.0)

        # Проверяем соответствие направления
        if direction == "LONG"  and binance_amt > 0:
            continue   # позиция жива
        if direction == "SHORT" and binance_amt < 0:
            continue   # позиция жива

        # Позиция закрыта на бирже, но в логах ещё OPEN
        try:
            ticker      = client.futures_symbol_ticker(symbol=symbol)
            close_price = float(ticker["price"])
        except Exception:
            close_price = None

        close_position(symbol, "CANCELLED", close_price, signal_id=pos.get("signal_id"), mode=pos.get("mode"))
        if pos.get("signal_id"):
            update_outcome(symbol, pos["signal_id"], "CANCELLED", close_price)

        msg = (f"⚠️ [Reconcile] {symbol} {direction} — позиция закрыта вне системы "
               f"(Binance amt={binance_amt}). Помечена CANCELLED.")
        print(f"  {msg}")
        send_system_alert(msg)
        log_system("RECONCILE_CLOSE", msg)


def run_loop():
    """
    Умный цикл с двумя режимами:

    РЕЖИМ 1 — Нет открытых позиций или есть свободные слоты:
      → Полный анализ каждые 15 минут
      → Мониторинг позиций каждую минуту

    РЕЖИМ 2 — Все слоты заняты (3/3 позиции):
      → Только мониторинг позиций каждую минуту
      → Никакого анализа новых пар (экономим API)
      → Как только позиция закрывается — сразу переходим в Режим 1
    """
    print(f"\nTrading System started")
    print(f"Symbols:  {len(SYMBOLS)} pairs")
    print(f"Interval: {CYCLE_INTERVAL_MIN} minutes")
    print(f"Min score to notify: {MIN_SCORE}/100")
    print(f"Max positions: {MAX_POSITIONS}")
    print(f"Press Ctrl+C to stop\n")

    # Проверяем паузу
    from agents.telegram_bot import is_paused

    # ── ПРОВЕРКА ПОЗИЦИЙ ПРИ СТАРТЕ ───────────────────────
    # Система могла быть выключена пока цена достигла SL/TP
    # Проверяем все открытые позиции по текущей цене
    startup_positions = get_open_positions()
    if startup_positions:
        print(f"  [Startup] Проверяю {len(startup_positions)} позиций за период простоя...")
        _check_positions_history(startup_positions)

    send_system_alert("🚀 Trading System запущена")
    log_system("START", "System started")

    last_analysis_cycle = 0
    last_monitor_check  = 0
    last_trigger_check  = 0
    last_heartbeat      = 0
    last_reconcile      = 0
    MONITOR_INTERVAL    = 60        # мониторинг позиций каждые 60 секунд
    TRIGGER_INTERVAL    = 60        # проверка event-триггеров каждые 60 секунд
    HEARTBEAT_INTERVAL  = 4 * 3600  # пульс системы каждые 4 часа
    RECONCILE_INTERVAL  = 3600      # сверка с Binance каждый час

    while True:
        try:
            now = time.time()

            # ── МОНИТОРИНГ ПОЗИЦИЙ (каждые 60 секунд) ────────
            if now - last_monitor_check >= MONITOR_INTERVAL:
                open_pos_before = get_open_positions()
                pending_before  = get_pending_positions()
                active_before   = open_pos_before + pending_before
                if active_before:
                    try:
                        position_events = monitor_all()
                        for event in position_events:
                            if event.get("mode", "LIVE") == "LIVE":
                                send_position_event(event)
                                log_system("POSITION_EVENT", event["message"])

                        # Если позиция закрылась — сразу разрешаем анализ
                        open_pos_after = get_open_positions()
                        if len(open_pos_after) < len(open_pos_before):
                            closed_count = len(open_pos_before) - len(open_pos_after)
                            print(f"  [Monitor] {closed_count} позиция(й) закрыта — возобновляем анализ")
                            last_analysis_cycle = 0
                    except Exception as _mon_err:
                        print(f"  [Monitor] КРИТИЧЕСКАЯ ОШИБКА: {_mon_err}")
                        log_system("MONITOR_ERROR", str(_mon_err))
                        send_system_alert("🚨 КРИТИЧЕСКАЯ ОШИБКА: Мониторинг позиций остановлен!")

                last_monitor_check = now

            # ── EVENT-DRIVEN ТРИГГЕРЫ (каждые 2 мин) ─────────
            if now - last_trigger_check >= TRIGGER_INTERVAL:
                last_trigger_check = now
                macro_cached = _macro_cache.get("data")
                lb_cached    = _lb_cache.get("data")

                if macro_cached and macro_cached.get("trade_allowed") and lb_cached:
                    open_pos_now = get_open_positions(mode=None) + get_pending_positions(mode=None)
                    if len(open_pos_now) < STOP_SYMBOL_ANALYSIS_AT_POSITIONS and not is_paused():
                        triggers = sorted(check_triggers(), key=_trigger_rank, reverse=True)
                        if len(triggers) > TRIGGER_MAX_CANDIDATES_PER_CYCLE:
                            print(f"  [Trigger] shortlisted {TRIGGER_MAX_CANDIDATES_PER_CYCLE}/{len(triggers)} candidates")
                        for trig in triggers[:TRIGGER_MAX_CANDIDATES_PER_CYCLE]:
                            sym    = trig["symbol"]
                            detail = trig["detail"]
                            ttype  = trig["trigger"]
                            print(f"\n  [Trigger] {sym} — {ttype}: {detail}")
                            log_system("TRIGGER", f"{sym}: {ttype} — {detail}")
                            try:
                                result = analyze_symbol(sym, macro_cached, lb_cached, trigger=trig)
                                if result and result.get("sent") and result["signal"].get("signal") != "NO TRADE":
                                    at = result.get("alert_type") or "?"
                                    print(f"  [Trigger] {sym} -> сигнал отправлен ({at})!")
                            except Exception as e:
                                print(f"  [Trigger] {sym} error: {e}")

            # ── RECONCILE (каждый час) ────────────────────────
            # Сверяем positions.json с реальными позициями Binance.
            # Защита от "призрачных" позиций после сбоя или ручного закрытия.
            if now - last_reconcile >= RECONCILE_INTERVAL:
                last_reconcile = now
                try:
                    reconcile_positions()
                except Exception as _rec_err:
                    log_system("RECONCILE_ERROR", str(_rec_err))

            # ── HEARTBEAT (каждые 4 часа) ─────────────────────
            # Подтверждает что система жива. Тишина в чате = сигнал о проблеме.
            if now - last_heartbeat >= HEARTBEAT_INTERVAL:
                last_heartbeat = now
                hb_pos   = get_open_positions()
                hb_stats = get_stats()
                send_heartbeat(
                    open_count    = len(hb_pos),
                    max_positions = MAX_POSITIONS,
                    total_trades  = hb_stats.get("total", 0),
                    winrate       = hb_stats.get("winrate", 0),
                )
                log_system("HEARTBEAT", f"pos={len(hb_pos)}/{MAX_POSITIONS} "
                           f"trades={hb_stats.get('total',0)} wr={hb_stats.get('winrate',0)}%")

            # Пересчитываем ПОСЛЕ мониторинга
            active_pos       = get_open_positions() + get_pending_positions()
            analysis_blocked = len(active_pos) >= STOP_SYMBOL_ANALYSIS_AT_POSITIONS

            # ── АНАЛИЗ НОВЫХ ПАРЫ ─────────────────────────────
            # Запускаем только если есть свободные слоты
            if not analysis_blocked:
                if now - last_analysis_cycle >= CYCLE_INTERVAL_MIN * 60:
                    # Проверяем паузу
                    if is_paused():
                        print("  ⏸ Система на паузе — анализ пропущен")
                        last_analysis_cycle = time.time()
                    else:
                        run_cycle()
                    check_daily_report()
                    last_analysis_cycle = time.time()
                    remaining = CYCLE_INTERVAL_MIN
                    print(f"\n  [{len(get_open_positions())}/{MAX_POSITIONS} позиций] "
                          f"Следующий анализ через {remaining} минут...")
            else:
                # Все слоты заняты — только мониторим
                if now - last_analysis_cycle > 300:  # раз в 5 минут напоминаем
                    last_analysis_cycle = now
                    print(f"  [{MAX_POSITIONS}/{MAX_POSITIONS} позиций] "
                          f"Все слоты заняты — только мониторинг позиций")

            time.sleep(30)

        except KeyboardInterrupt:
            print("\nStopped by user.")
            send_system_alert("⛔ Trading System остановлена")
            log_system("STOP", "Stopped by user")
            break

        except Exception as e:
            msg = f"Fatal error: {e}"
            print(f"\n[FATAL] {msg}")
            log_system("FATAL", msg)
            send_system_alert(f"💥 Ошибка системы: {e}")
            import traceback
            traceback.print_exc()
            print("Retrying in 60 seconds...")
            time.sleep(60)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "once":
        run_cycle()
    else:
        run_loop()
