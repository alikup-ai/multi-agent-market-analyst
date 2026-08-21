"""
Agent 6: Position Monitor
Следит за открытыми позициями каждую минуту.
Трейлинг SL срабатывает только один раз на каждый уровень.
"""

from binance.client import Client
import pandas as pd
import time as _time_module
from datetime import datetime, timezone
import sys, os
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import (
    BINANCE_API_KEY,
    BINANCE_SECRET,
    PENDING_REVALIDATION_MINUTES,
    PENDING_MAX_AGE_MINUTES,
)
from agents.data_collector import collect
from agents.context_analyzer import build_context
from agents.pre_filter import should_analyze
from agents.logger import (
    get_open_positions,
    get_pending_positions,
    mark_position_filled,
    update_pending_check,
    close_pending_position,
    close_position,
    update_position_sl,
    update_outcome,
)

NETWORK_RETRIES = 3
NETWORK_RETRY_DELAY_SEC = 0.35
_binance_client = None


def _get_client():
    global _binance_client
    if _binance_client is None:
        _binance_client = Client(BINANCE_API_KEY, BINANCE_SECRET)
    return _binance_client


def _call_binance(fn_name, *args, **kwargs):
    global _binance_client
    last_error = None
    for attempt in range(NETWORK_RETRIES):
        try:
            client = _get_client()
            return getattr(client, fn_name)(*args, **kwargs)
        except Exception as e:
            last_error = e
            msg = str(e).lower()
            recoverable = any(
                token in msg
                for token in ("proxyerror", "max retries exceeded", "winerror 10055", "timed out", "connection aborted")
            )
            if not recoverable or attempt == NETWORK_RETRIES - 1:
                break
            _binance_client = None
            _time_module.sleep(NETWORK_RETRY_DELAY_SEC * (attempt + 1))
    raise last_error

TIME_STOP_MINUTES  = 150   # 2.5 часа без движения = временной стоп
TIME_STOP_MIN_ATR  = 0.5   # минимальный прогресс от entry в ATR единицах

MOONBAG_ADX_THRESHOLD = 35  # ADX выше этого → рекомендуем Moonbag


def _get_current_funding(symbol):
    """
    Возвращает текущую ставку фандинга для символа.
    Используется для предупреждения перед списанием крупного фандинга.
    """
    try:
        mark = _call_binance("futures_mark_price", symbol=symbol)
        return float(mark["lastFundingRate"])
    except Exception:
        return 0.0


def _get_ema9_trail_data(symbol):
    """
    Получает EMA9 (15M), ADX (15M) и закрытие последней закрытой свечи.
    Используется для EMA9-трейлинга в сильных трендах (ADX > 30).
    """
    try:
        klines = _call_binance("futures_klines", symbol=symbol, interval="15m", limit=50)
        df = pd.DataFrame(klines, columns=[
            "t","open","high","low","close","vol",
            "ct","qv","n","tb","tq","ignore"
        ])[["high","low","close"]].astype(float)
        ema9        = float(df["close"].ewm(span=9, adjust=False).mean().iloc[-2])  # последняя ЗАКРЫТАЯ
        last_close  = float(df["close"].iloc[-2])                                    # закрытие той же свечи
        from agents.context_analyzer import calculate_adx
        adx         = round(calculate_adx(df), 1)
        return {"ema9": ema9, "adx": adx, "last_close": last_close}
    except Exception:
        return None


def _get_current_adx(symbol):
    """Быстро получает ADX 1H для оценки силы тренда при TP."""
    try:
        klines = _call_binance("futures_klines", symbol=symbol, interval="1h", limit=50)
        df     = pd.DataFrame(klines, columns=[
            "t","open","high","low","close","vol",
            "ct","qv","n","tb","tq","ignore"
        ])[["high","low","close"]].astype(float)
        from agents.context_analyzer import calculate_adx
        return round(calculate_adx(df), 1)
    except Exception:
        return 0.0


def _get_current_atr(symbol, interval="1h", period=14):
    """
    Получает ATR 1H для динамического trailing stop.
    ATR отражает текущую волатильность — при высоком ATR стоп шире,
    при низком — ближе, что позволяет забирать больше движения.
    """
    try:
        klines = _call_binance("futures_klines", symbol=symbol, interval=interval, limit=50)
        df     = pd.DataFrame(klines, columns=[
            "t","open","high","low","close","vol",
            "ct","qv","n","tb","tq","ignore"
        ])[["high","low","close"]].astype(float)
        from agents.context_analyzer import calculate_atr
        return round(calculate_atr(df, period), 6)
    except Exception:
        return 0.0


def get_current_price(symbol):
    try:
        ticker = _call_binance("futures_symbol_ticker", symbol=symbol)
        return float(ticker["price"])
    except Exception as e:
        print(f"  [Monitor] Price error {symbol}: {e}")
        return None


def _entry_touched(symbol, entry):
    """
    Проверяет касание цены entry по 1m свече (high/low).
    Это надёжнее, чем сравнивать только текущую цену (можем пропустить wick).
    """
    try:
        klines = _call_binance("futures_klines", symbol=symbol, interval="1m", limit=2)
        if not klines:
            return False
        k = klines[-1]  # текущая 1m свеча (включает intra-minute high/low)
        high = float(k[2])
        low  = float(k[3])
        return low <= float(entry) <= high
    except Exception as e:
        print(f"  [Monitor] Entry touch error {symbol}: {e}")
        return False


def _parse_utc(ts):
    if not ts:
        return None
    try:
        return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _pending_age_minutes(position):
    created = _parse_utc(position.get("created_at"))
    if not created:
        return 0.0
    return max((datetime.now(timezone.utc) - created).total_seconds() / 60.0, 0.0)


def _pending_revalidation_due(position):
    last_checked = _parse_utc(position.get("pending_last_checked_at"))
    if not last_checked:
        return True
    age_sec = (datetime.now(timezone.utc) - last_checked).total_seconds()
    return age_sec >= PENDING_REVALIDATION_MINUTES * 60


def _revalidate_pending(position):
    """
    Лёгкая переоценка PENDING-сигнала без LLM.
    Возвращает dict:
      {"ok": bool, "outcome": "EXPIRED|CANCELLED|None", "reason": str}
    """
    symbol = position.get("symbol")
    direction = position.get("direction")
    entry = position.get("entry")
    signal_id = position.get("signal_id")
    mode = position.get("mode")

    age_min = _pending_age_minutes(position)
    if age_min >= PENDING_MAX_AGE_MINUTES:
        close_pending_position(symbol, "EXPIRED", price=entry, signal_id=signal_id, mode=mode)
        update_outcome(symbol, signal_id, "EXPIRED", entry)
        return {"ok": False, "outcome": "EXPIRED", "reason": f"pending aged {age_min:.0f}m"}

    data = collect(symbol)
    if data is None:
        update_pending_check(symbol, signal_id=signal_id, mode=mode, note="revalidation:no_data")
        return {"ok": True, "outcome": None, "reason": "revalidation skipped: no data"}

    context = build_context(data)
    passes, pre_score, pre_reasons, setup_gate = should_analyze(context, None)
    setup_dir = setup_gate.get("direction", "NONE")
    setup_score = int(setup_gate.get("score", 0) or 0)
    reason = "; ".join((pre_reasons or [])[:2]) or "setup invalidated"

    if not passes:
        close_pending_position(symbol, "CANCELLED", price=context.get("current_price"), signal_id=signal_id, mode=mode)
        update_outcome(symbol, signal_id, "CANCELLED", context.get("current_price"))
        return {"ok": False, "outcome": "CANCELLED", "reason": f"pre-filter failed: {reason}"}

    if setup_dir not in ("NONE", direction):
        # Уведомляем Regime Flip Tracker о смене направления
        try:
            from main import record_direction_flip
            record_direction_flip(setup_dir)
        except Exception:
            pass
        update_pending_check(
            symbol,
            signal_id=signal_id,
            mode=mode,
            note=f"soft flip ignored: {direction}->{setup_dir}, score={pre_score} setup={setup_score}",
        )
        return {
            "ok": True,
            "outcome": None,
            "reason": f"soft flip ignored: {direction}->{setup_dir}, score={pre_score} setup={setup_score}"
        }

    update_pending_check(
        symbol,
        signal_id=signal_id,
        mode=mode,
        note=f"ok score={pre_score} setup={setup_score} dir={setup_dir}",
    )
    return {"ok": True, "outcome": None, "reason": f"ok score={pre_score} setup={setup_score}"}


def check_pending_position(position):
    """
    Для PENDING:
    - раз в 15 минут делаем лёгкую переоценку актуальности
    - при касании entry повторно проверяем, что сетап ещё жив
    - если рынок изменился, помечаем сигнал EXPIRED/CANCELLED
    Возвращает события (для LIVE будут отправлены в Telegram).
    """
    try:
        if position.get("status") != "PENDING":
            return []
        symbol    = position.get("symbol")
        direction = position.get("direction", "?")
        entry     = position.get("entry")
        if not symbol or entry is None:
            return []

        if _pending_revalidation_due(position):
            check = _revalidate_pending(position)
            if not check["ok"]:
                icon = "⌛" if check["outcome"] == "EXPIRED" else "⚪"
                return [{
                    "type": check["outcome"],
                    "symbol": symbol,
                    "price": entry,
                    "mode": position.get("mode", "LIVE"),
                    "message": f"{icon} {symbol} {direction} — {check['outcome']} ({check['reason']})"
                }]

        if not _entry_touched(symbol, entry):
            return []

        check = _revalidate_pending(position)
        if not check["ok"]:
            icon = "⌛" if check["outcome"] == "EXPIRED" else "⚪"
            return [{
                "type": check["outcome"],
                "symbol": symbol,
                "price": entry,
                "mode": position.get("mode", "LIVE"),
                "message": f"{icon} {symbol} {direction} — {check['outcome']} before fill ({check['reason']})"
            }]

        mark_position_filled(symbol, position.get("signal_id"), fill_price=entry, mode=position.get("mode"))
        return [{
            "type":   "ENTRY_FILLED",
            "symbol": symbol,
            "price":  entry,
            "mode":   position.get("mode", "LIVE"),
            "message": f"✅ {symbol} {direction} — Entry достигнут @ {entry} (позиция открыта)"
        }]
    except Exception as e:
        print(f"  [Monitor] Pending check error: {e}")
        return []


def check_position(position):
    """
    Проверяет одну позицию.
    Трейлинг SL срабатывает только один раз на каждый уровень:
      sl_moved=False → первый трейлинг (50% пути → безубыток)
      sl_moved=True  → второй трейлинг (75% пути → 25% прибыли)
      sl_moved_2=True → больше не двигаем SL автоматически
    """
    symbol    = position["symbol"]
    direction = position["direction"]
    entry     = position["entry"]
    sl        = position["sl"]
    tp        = position["tp"]
    sl_moved  = position.get("sl_moved", False)
    sl_moved_2 = position.get("sl_moved_2", False)

    price = get_current_price(symbol)
    if price is None:
        return []

    events = []

    # ── FUNDING ALERT ────────────────────────────────────────────
    # Funding payments: 00:00, 08:00, 16:00 UTC.
    # За 10 минут до списания — предупреждаем если ставка > 0.05%
    # в сторону открытой позиции (лонги платят при >0, шорты при <0).
    # Флаг funding_alerted_{hour} гарантирует уведомление раз за период.
    now_utc     = datetime.now(timezone.utc)
    hour_utc    = now_utc.hour
    minute_utc  = now_utc.minute

    # Окно: за 10 минут до каждой из трёх выплат
    in_funding_window = (
        (hour_utc == 23 and minute_utc >= 50) or   # перед 00:00
        (hour_utc ==  7 and minute_utc >= 50) or   # перед 08:00
        (hour_utc == 15 and minute_utc >= 50)       # перед 16:00
    )
    if in_funding_window:
        period_key = f"funding_alerted_{hour_utc}"
        if not position.get(period_key):
            funding_rate = _get_current_funding(symbol)
            FUNDING_WARN_THRESHOLD = 0.0005   # 0.05%
            expensive = (
                (direction == "LONG"  and funding_rate >  FUNDING_WARN_THRESHOLD) or
                (direction == "SHORT" and funding_rate < -FUNDING_WARN_THRESHOLD)
            )
            if expensive:
                rate_pct = abs(funding_rate * 100)
                payer    = "лонги платят" if direction == "LONG" else "шорты платят"
                _set_alert_flag(position, period_key)
                events.append({
                    "type":    "FUNDING_ALERT",
                    "symbol":  symbol,
                    "price":   price,
                    "message": (
                        f"💸 {symbol} {direction} — FUNDING ALERT\n"
                        f"Через ~10 мин. выплата фандинга: <b>{rate_pct:.3f}%</b>\n"
                        f"({payer}) — рассмотри закрытие позиции заранее"
                    )
                })

    if direction == "LONG":
        reward   = tp - entry
        progress = (price - entry) / reward if reward > 0 else 0
        pct_str  = f"{round(progress*100,1)}%"

        # SL достигнут — позиция закрывается
        if price <= sl:
            close_position(symbol, "LOSS", price, signal_id=position.get("signal_id"), mode=position.get("mode"))
            update_outcome(symbol, position["signal_id"], "LOSS", price)
            events.append({
                "type":    "SL_HIT",
                "symbol":  symbol,
                "price":   price,
                "message": f"🔴 {symbol} LONG — SL достигнут @ {price}"
            })

        # TP достигнут — позиция закрывается
        elif price >= tp:
            close_position(symbol, "WIN", price, signal_id=position.get("signal_id"), mode=position.get("mode"))
            update_outcome(symbol, position["signal_id"], "WIN", price)
            adx = _get_current_adx(symbol)
            if adx >= MOONBAG_ADX_THRESHOLD:
                events.append({
                    "type":    "TP_HIT",
                    "symbol":  symbol,
                    "price":   price,
                    "message": (
                        f"🟢 {symbol} LONG — TP достигнут @ {price}\n"
                        f"🌙 ADX={adx} (сильный тренд!) — Moonbag рекомендован:\n"
                        f"   Закрой 70% позиции, оставь 30% с трейлинг-стопом по EMA20"
                    )
                })
            else:
                events.append({
                    "type":    "TP_HIT",
                    "symbol":  symbol,
                    "price":   price,
                    "message": f"🟢 {symbol} LONG — TP достигнут @ {price}"
                })

        else:
            # Позиция в прибыли — проверяем уведомления и трейлинг.
            # Несколько событий могут сработать одновременно (TP2 + SL_MOVED_2).

            # ── TIME STOP: позиция зависла без движения ──────────────
            # Сильный сигнал должен отрабатывать быстро.
            # Если через 2.5ч цена не прошла 0.5 ATR от входа — импульс пропал.
            # Уведомляем один раз (флаг time_stop_warned).
            if not position.get("sl_moved") and not position.get("time_stop_warned"):
                try:
                    opened_dt   = datetime.strptime(
                        position.get("opened_at", ""), "%Y-%m-%d %H:%M:%S UTC"
                    ).replace(tzinfo=timezone.utc)
                    elapsed_min = (_time_module.time() - opened_dt.timestamp()) / 60
                except Exception:
                    elapsed_min = 0

                if elapsed_min >= TIME_STOP_MINUTES:
                    atr = _get_current_atr(symbol)
                    if atr > 0:
                        actual_move = price - entry   # для LONG
                        min_needed  = TIME_STOP_MIN_ATR * atr
                        if actual_move < min_needed:
                            _set_alert_flag(position, "time_stop_warned")
                            events.append({
                                "type":    "TIME_STOP",
                                "symbol":  symbol,
                                "price":   price,
                                "message": (
                                    f"⏰ {symbol} LONG — ВРЕМЕННОЙ СТОП\n"
                                    f"Прошло {int(elapsed_min/60)}ч {int(elapsed_min%60)}м, "
                                    f"движение {round(actual_move/atr,2)} ATR < {TIME_STOP_MIN_ATR} ATR\n"
                                    f"Импульс угас — рассмотри закрытие позиции"
                                )
                            })

            # ── Уведомление TP1: 33% пути (≈1R для 3:1 сделок) ──────
            if progress >= 0.33 and not position.get("tp1_alerted", False):
                _set_alert_flag(position, "tp1_alerted")
                price_1r = round(entry + reward * 0.33, 6)
                events.append({
                    "type":    "TP1_ALERT",
                    "symbol":  symbol,
                    "price":   price,
                    "message": (f"💰 {symbol} LONG @ {price} ({pct_str} к TP)\n"
                                f"⚡ Рекомендую зафиксировать 30–40% позиции")
                })

            # ── Уведомление TP2: 67% пути (≈2R для 3:1 сделок) ──────
            if progress >= 0.67 and not position.get("tp2_alerted", False):
                _set_alert_flag(position, "tp2_alerted")
                events.append({
                    "type":    "TP2_ALERT",
                    "symbol":  symbol,
                    "price":   price,
                    "message": (f"💰 {symbol} LONG @ {price} ({pct_str} к TP)\n"
                                f"⚡ Рекомендую зафиксировать ещё 30–35% позиции")
                })

            # ── Трейлинг 1: 50% пути → SL в безубыток ───────────────
            if progress >= 0.5 and not sl_moved:
                new_sl = round(entry * 0.999, 6)
                _update_sl_with_flag(position, new_sl, flag="sl_moved")
                events.append({
                    "type":    "SL_MOVED",
                    "symbol":  symbol,
                    "price":   price,
                    "message": (f"⚙️ {symbol} LONG — Передвинь SL в безубыток "
                                f"@ {new_sl} (цена: {price}, {pct_str})")
                })

            # ── Трейлинг 2: 75% пути → ATR-based trailing ───────────
            # Используем 1.5 * ATR(1H) вместо фиксированного 25% прибыли.
            # При высокой волатильности стоп шире (не выбивает шумом),
            # при низкой — ближе (фиксируем больше прибыли).
            if progress >= 0.75 and sl_moved and not sl_moved_2:
                atr      = _get_current_atr(symbol)
                atr_sl   = round(price - 1.5 * atr, 6) if atr > 0 else 0
                fixed_sl = round(entry + reward * 0.25, 6)
                # Берём лучший из двух: ATR или фиксированный (защита от нулевого ATR)
                new_sl   = atr_sl if atr_sl > fixed_sl else fixed_sl
                _update_sl_with_flag(position, new_sl, flag="sl_moved_2")
                atr_note = f" (ATR={round(atr,4)})" if atr > 0 else ""
                events.append({
                    "type":    "SL_MOVED_2",
                    "symbol":  symbol,
                    "price":   price,
                    "message": (f"⚙️ {symbol} LONG — Трейлинг SL @ {new_sl}{atr_note} "
                                f"(цена: {price}, {pct_str})")
                })

            # ── EMA9 TRAIL: динамический выход в сильном тренде ──────
            # ADX 15M > 30 = сильный тренд → держим позицию пока свеча
            # не закроется ниже EMA9 15M. Игнорируем TP — берём 3-4 движения.
            # Активен только после безубытка (sl_moved = True).
            # Срабатывает ОДИН раз, рекомендует закрытие (не автозакрытие).
            if sl_moved and not position.get("ema9_trail_alerted"):
                trail = _get_ema9_trail_data(symbol)
                if trail and trail["adx"] >= 30 and trail["last_close"] < trail["ema9"]:
                    _set_alert_flag(position, "ema9_trail_alerted")
                    events.append({
                        "type":    "EMA9_TRAIL",
                        "symbol":  symbol,
                        "price":   price,
                        "message": (
                            f"📈 {symbol} LONG — EMA9 TRAIL\n"
                            f"15M закрылась ниже EMA9={trail['ema9']:.4f} "
                            f"(ADX={trail['adx']:.0f})\n"
                            f"Тренд ослабевает — рекомендую закрыть позицию\n"
                            f"(подтверди на следующей 15M свече)"
                        )
                    })

    elif direction == "SHORT":
        reward   = entry - tp
        progress = (entry - price) / reward if reward > 0 else 0
        pct_str  = f"{round(progress*100,1)}%"

        # SL достигнут — позиция закрывается
        if price >= sl:
            close_position(symbol, "LOSS", price, signal_id=position.get("signal_id"), mode=position.get("mode"))
            update_outcome(symbol, position["signal_id"], "LOSS", price)
            events.append({
                "type":    "SL_HIT",
                "symbol":  symbol,
                "price":   price,
                "message": f"🔴 {symbol} SHORT — SL достигнут @ {price}"
            })

        # TP достигнут — позиция закрывается
        elif price <= tp:
            close_position(symbol, "WIN", price, signal_id=position.get("signal_id"), mode=position.get("mode"))
            update_outcome(symbol, position["signal_id"], "WIN", price)
            adx = _get_current_adx(symbol)
            if adx >= MOONBAG_ADX_THRESHOLD:
                events.append({
                    "type":    "TP_HIT",
                    "symbol":  symbol,
                    "price":   price,
                    "message": (
                        f"🟢 {symbol} SHORT — TP достигнут @ {price}\n"
                        f"🌙 ADX={adx} (сильный тренд!) — Moonbag рекомендован:\n"
                        f"   Закрой 70% позиции, оставь 30% с трейлинг-стопом по EMA20"
                    )
                })
            else:
                events.append({
                    "type":    "TP_HIT",
                    "symbol":  symbol,
                    "price":   price,
                    "message": f"🟢 {symbol} SHORT — TP достигнут @ {price}"
                })

        else:
            # ── TIME STOP для SHORT ───────────────────────────────────
            if not position.get("sl_moved") and not position.get("time_stop_warned"):
                try:
                    opened_dt   = datetime.strptime(
                        position.get("opened_at", ""), "%Y-%m-%d %H:%M:%S UTC"
                    ).replace(tzinfo=timezone.utc)
                    elapsed_min = (_time_module.time() - opened_dt.timestamp()) / 60
                except Exception:
                    elapsed_min = 0

                if elapsed_min >= TIME_STOP_MINUTES:
                    atr = _get_current_atr(symbol)
                    if atr > 0:
                        actual_move = entry - price   # для SHORT
                        min_needed  = TIME_STOP_MIN_ATR * atr
                        if actual_move < min_needed:
                            _set_alert_flag(position, "time_stop_warned")
                            events.append({
                                "type":    "TIME_STOP",
                                "symbol":  symbol,
                                "price":   price,
                                "message": (
                                    f"⏰ {symbol} SHORT — ВРЕМЕННОЙ СТОП\n"
                                    f"Прошло {int(elapsed_min/60)}ч {int(elapsed_min%60)}м, "
                                    f"движение {round(actual_move/atr,2)} ATR < {TIME_STOP_MIN_ATR} ATR\n"
                                    f"Импульс угас — рассмотри закрытие позиции"
                                )
                            })

            # ── Уведомление TP1: 33% пути ────────────────────────────
            if progress >= 0.33 and not position.get("tp1_alerted", False):
                _set_alert_flag(position, "tp1_alerted")
                events.append({
                    "type":    "TP1_ALERT",
                    "symbol":  symbol,
                    "price":   price,
                    "message": (f"💰 {symbol} SHORT @ {price} ({pct_str} к TP)\n"
                                f"⚡ Рекомендую зафиксировать 30–40% позиции")
                })

            # ── Уведомление TP2: 67% пути ────────────────────────────
            if progress >= 0.67 and not position.get("tp2_alerted", False):
                _set_alert_flag(position, "tp2_alerted")
                events.append({
                    "type":    "TP2_ALERT",
                    "symbol":  symbol,
                    "price":   price,
                    "message": (f"💰 {symbol} SHORT @ {price} ({pct_str} к TP)\n"
                                f"⚡ Рекомендую зафиксировать ещё 30–35% позиции")
                })

            # ── Трейлинг 1: 50% пути → SL в безубыток ───────────────
            if progress >= 0.5 and not sl_moved:
                new_sl = round(entry * 1.001, 6)
                _update_sl_with_flag(position, new_sl, flag="sl_moved")
                events.append({
                    "type":    "SL_MOVED",
                    "symbol":  symbol,
                    "price":   price,
                    "message": (f"⚙️ {symbol} SHORT — Передвинь SL в безубыток "
                                f"@ {new_sl} (цена: {price}, {pct_str})")
                })

            # ── Трейлинг 2: 75% пути → ATR-based trailing ───────────
            if progress >= 0.75 and sl_moved and not sl_moved_2:
                atr      = _get_current_atr(symbol)
                atr_sl   = round(price + 1.5 * atr, 6) if atr > 0 else 0
                fixed_sl = round(entry - reward * 0.25, 6)
                # Берём лучший из двух: ATR или фиксированный (защита от нулевого ATR)
                new_sl   = atr_sl if (atr_sl > 0 and atr_sl < fixed_sl) else fixed_sl
                _update_sl_with_flag(position, new_sl, flag="sl_moved_2")
                atr_note = f" (ATR={round(atr,4)})" if atr > 0 else ""
                events.append({
                    "type":    "SL_MOVED_2",
                    "symbol":  symbol,
                    "price":   price,
                    "message": (f"⚙️ {symbol} SHORT — Трейлинг SL @ {new_sl}{atr_note} "
                                f"(цена: {price}, {pct_str})")
                })

            # ── EMA9 TRAIL: динамический выход в сильном тренде ──────
            if sl_moved and not position.get("ema9_trail_alerted"):
                trail = _get_ema9_trail_data(symbol)
                if trail and trail["adx"] >= 30 and trail["last_close"] > trail["ema9"]:
                    _set_alert_flag(position, "ema9_trail_alerted")
                    events.append({
                        "type":    "EMA9_TRAIL",
                        "symbol":  symbol,
                        "price":   price,
                        "message": (
                            f"📉 {symbol} SHORT — EMA9 TRAIL\n"
                            f"15M закрылась выше EMA9={trail['ema9']:.4f} "
                            f"(ADX={trail['adx']:.0f})\n"
                            f"Тренд ослабевает — рекомендую закрыть позицию\n"
                            f"(подтверди на следующей 15M свече)"
                        )
                    })

    for ev in events:
        ev.setdefault("mode", position.get("mode", "LIVE"))
    return events


def _update_sl_with_flag(position, new_sl, flag):
    """Обновляет SL и устанавливает флаг что этот трейлинг уже сработал"""
    import json
    from agents.logger import _load, _save

    symbol    = position.get("symbol")
    signal_id = position.get("signal_id")
    mode      = position.get("mode", "LIVE")
    positions = _load("positions")
    for p in positions:
        if (
            p.get("symbol") == symbol
            and p.get("status") == "OPEN"
            and p.get("signal_id") == signal_id
            and p.get("mode", "LIVE") == mode
        ):
            p["sl"]    = new_sl
            p[flag]    = True
            # Убеждаемся что оба флага присутствуют
            if "sl_moved" not in p:
                p["sl_moved"] = False
            if "sl_moved_2" not in p:
                p["sl_moved_2"] = False
            break
    _save(positions, "positions")


def _set_alert_flag(position, flag):
    """Устанавливает флаг уведомления (TP1/TP2) без изменения SL"""
    from agents.logger import _load, _save

    symbol    = position.get("symbol")
    signal_id = position.get("signal_id")
    mode      = position.get("mode", "LIVE")
    positions = _load("positions")
    for p in positions:
        if (
            p.get("symbol") == symbol
            and p.get("status") == "OPEN"
            and p.get("signal_id") == signal_id
            and p.get("mode", "LIVE") == mode
        ):
            p[flag] = True
            break
    _save(positions, "positions")


def monitor_all():
    """Проверяет все открытые позиции. Возвращает список событий."""
    pending = get_pending_positions(mode=None)
    opened  = get_open_positions(mode=None)
    if not pending and not opened:
        return []

    print(f"  [Monitor] Checking {len(opened)} open / {len(pending)} pending position(s)...")

    all_events = []

    # 1) Сначала пытаемся заполнить лимитные входы (PENDING -> OPEN).
    for pos in pending:
        all_events.extend(check_pending_position(pos))

    # 2) После возможных fill — перечитываем OPEN и мониторим TP/SL.
    opened = get_open_positions(mode=None)
    for pos in opened:
        all_events.extend(check_position(pos))

    return all_events
