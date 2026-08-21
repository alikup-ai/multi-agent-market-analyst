"""
Logger
Единое логирование для всей системы.
Три типа логов: сигналы, позиции, система.
"""

import json
import os
from datetime import datetime, timedelta
import sys
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import LOG_DIR, RESIGNAL_COOLDOWN_MINUTES, RESIGNAL_ENTRY_TOLERANCE_PCT


def _path(category, symbol=None):
    if symbol:
        return os.path.join(LOG_DIR, category, f"{symbol}.json")
    return os.path.join(LOG_DIR, category, "log.json")


def _load(category, symbol=None):
    path = _path(category, symbol)
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        try:
            return json.load(f)
        except Exception:
            return []


def _save(data, category, symbol=None):
    path = _path(category, symbol)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _now():
    return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")


def _parse_time(ts):
    try:
        return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S UTC")
    except Exception:
        return None


def _is_similar_entry(a, b, tolerance_pct=RESIGNAL_ENTRY_TOLERANCE_PCT):
    try:
        a = float(a)
        b = float(b)
        if b == 0:
            return False
        return abs(a - b) / abs(b) * 100 <= tolerance_pct
    except Exception:
        return False


# ─── СИГНАЛЫ ───────────────────────────────────────────────

def save_signal(symbol, context, analysis, score, pre_score=None, pre_reasons=None, score_breakdown=None):
    """Сохраняет сигнал с полным контекстом и score"""
    logs = _load("signals", symbol)

    entry = {
        "id":               len(logs) + 1,
        "timestamp":        _now(),
        "symbol":           symbol,
        "price":            context["current_price"],
        "score":            score,
        "pre_score":        pre_score,
        "pre_reasons":      pre_reasons or [],
        "score_breakdown":  score_breakdown or {},
        "sent_to_telegram": None,
        "alert_type":       None,  # NORMAL/MOMENTUM
        "position_mode":    None,
        "market_structures": {
            tf: context["timeframes"][tf]["structure"]
            for tf in context["timeframes"]
        },
        "funding_signal":   context["funding"]["signal"],
        "oi_signal":        context["oi"]["signal"],
        "fear_greed":       context.get("fear_greed"),
        "btc_dominance":    context.get("btc_dominance"),
        "strategy":         analysis.get("strategy"),
        "signal":           analysis.get("signal"),
        "entry":            analysis.get("entry"),
        "sl":               analysis.get("sl"),
        "tp":               analysis.get("tp"),
        "rr":               analysis.get("rr"),
        "position_size_pct": analysis.get("position_size_pct"),
        "confidence":       analysis.get("confidence"),
        "reasoning":        analysis.get("reasoning"),
        "key_factors":      analysis.get("key_factors", []),
        "invalidation":     analysis.get("invalidation"),
        "outcome":          None,
        "outcome_price":    None,
        "outcome_time":     None,
        "pnl_rr":           None,
    }

    logs.append(entry)
    _save(logs, "signals", symbol)
    return entry["id"]


def _find_signal(logs, signal_id):
    for log in logs:
        if log.get("id") == signal_id:
            return log
    return None


def mark_signal_sent(symbol, signal_id, sent_ok):
    """Помечает, дошёл ли сигнал до Telegram (True/False)."""
    logs = _load("signals", symbol)
    target = _find_signal(logs, signal_id)
    if not target:
        return
    target["sent_to_telegram"] = bool(sent_ok)
    _save(logs, "signals", symbol)


def mark_signal_alert_type(symbol, signal_id, alert_type):
    logs = _load("signals", symbol)
    target = _find_signal(logs, signal_id)
    if not target:
        return
    target["alert_type"] = alert_type
    _save(logs, "signals", symbol)


def mark_signal_position_mode(symbol, signal_id, mode):
    """Сохраняет режим, в котором отслеживается позиция (LIVE/PAPER)."""
    logs = _load("signals", symbol)
    target = _find_signal(logs, signal_id)
    if not target:
        return
    target["position_mode"] = mode
    _save(logs, "signals", symbol)


def update_outcome(symbol, signal_id, outcome, outcome_price):
    """
    WIN / LOSS / CANCELLED.

    Защита от двойной записи:
    - Если запись уже закрыта (outcome != None) — не перезаписываем.
      Это предотвращает ситуацию когда монитор пишет LOSS поверх
      вручную выставленного WIN (race condition).
    - Если signal_id равен None — ищем последнюю незакрытую запись
      по символу (fallback для позиций без signal_id).
    """
    logs   = _load("signals", symbol)
    target = None

    if signal_id is not None:
        for log in logs:
            if log["id"] == signal_id:
                target = log
                break
    else:
        # Fallback: последняя незакрытая запись для символа
        for log in reversed(logs):
            if log.get("outcome") is None and log.get("signal") in ("LONG", "SHORT"):
                target = log
                break

    if target is None:
        return

    # Защита от перезаписи уже установленного исхода
    existing = target.get("outcome")
    if existing is not None and existing != outcome:
        print(f"  [Logger] update_outcome SKIP: {symbol} id={signal_id} "
              f"уже закрыт как {existing}, попытка записать {outcome}")
        return

    target["outcome"]       = outcome
    target["outcome_price"] = outcome_price
    target["outcome_time"]  = _now()

    if target.get("entry") and target.get("sl") and outcome_price:
        risk = abs(target["entry"] - target["sl"])
        pnl  = (outcome_price - target["entry"]) if target["signal"] == "LONG" \
               else (target["entry"] - outcome_price)
        target["pnl_rr"] = round(pnl / risk, 2) if risk > 0 else 0

    _save(logs, "signals", symbol)


def get_recent_signals(symbol, n=5):
    logs = _load("signals", symbol)
    return logs[-n:] if len(logs) >= n else logs


def find_recent_similar_signal(symbol, analysis, cooldown_min=RESIGNAL_COOLDOWN_MINUTES):
    logs = _load("signals", symbol)
    cutoff = datetime.utcnow() - timedelta(minutes=cooldown_min)
    for log in reversed(logs):
        ts = _parse_time(log.get("timestamp"))
        if ts is None or ts < cutoff:
            continue
        if not log.get("sent_to_telegram"):
            continue
        if log.get("signal") != analysis.get("signal"):
            continue
        if log.get("strategy") != analysis.get("strategy"):
            continue
        if not _is_similar_entry(log.get("entry"), analysis.get("entry")):
            continue
        if log.get("outcome") == "WIN":
            continue
        return log
    return None


def get_loss_streak(symbol):
    """Считает текущую серию убытков подряд"""
    logs = _load("signals", symbol)
    completed = [l for l in logs if l["outcome"] in ("WIN", "LOSS")]
    streak = 0
    for log in reversed(completed):
        if log["outcome"] == "LOSS":
            streak += 1
        else:
            break
    return streak


def get_recent_loss_streak_24h(symbol):
    """
    Считает последовательные убытки в последних закрытых сделках,
    при условии что они закрыты в последние 24 часа.

    Используется для динамического cooldown:
    - 2+ стопа подряд за 24h → MIN_SCORE повышается до 90
    - Бот продолжает следить, но берёт только очень сильные сигналы
    """
    from datetime import datetime, timedelta
    logs      = _load("signals", symbol)
    completed = [l for l in logs if l["outcome"] in ("WIN", "LOSS")]
    cutoff    = (datetime.utcnow() - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S UTC")

    streak = 0
    for log in reversed(completed):
        outcome_time = log.get("outcome_time", "")
        if log["outcome"] == "LOSS" and outcome_time >= cutoff:
            streak += 1
        else:
            break
    return streak


def get_strategy_size_multiplier(strategy, min_trades=10):
    """
    Kelly Criterion Lite: корректирует размер позиции на основе
    исторического винрейта стратегии.

    Требует минимум min_trades закрытых сделок по стратегии —
    при меньшей выборке возвращает 1.0 (без изменений).

    Winrate >= 65% → размер × 1.5 (стратегия доказала эффективность)
    Winrate <= 40% → размер × 0.5 (стратегия убыточна — уменьшаем риск)
    Иначе         → размер × 1.0 (нейтрально)
    """
    stats = get_stats()
    s     = stats.get("by_strategy", {}).get(strategy, {})
    wins  = s.get("wins", 0)
    losses = s.get("losses", 0)
    total  = wins + losses

    if total < min_trades:
        return 1.0   # недостаточно данных

    winrate = wins / total
    if winrate >= 0.65:
        return 1.5
    elif winrate <= 0.40:
        return 0.5
    return 1.0


def get_strategy_stops_today(strategy):
    """
    Считает LOSS-исходы конкретной стратегии за последние 24 часа по всем символам.

    Используется Recursive Risk Manager в scoring.py:
    если паттерн сегодня не работает (2+ стопа) — снижаем его score-вес
    в режиме реального времени, не дожидаясь ежедневного self-анализа.

    Returns: int (количество стопов)
    """
    from datetime import datetime, timedelta
    cutoff     = (datetime.utcnow() - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S UTC")
    signals_dir = os.path.join(LOG_DIR, "signals")
    if not os.path.exists(signals_dir):
        return 0

    count = 0
    try:
        for fname in os.listdir(signals_dir):
            if not fname.endswith(".json"):
                continue
            sym  = fname.replace(".json", "")
            logs = _load("signals", sym)
            for log in logs:
                if (log.get("strategy") == strategy and
                        log.get("outcome") == "LOSS" and
                        log.get("outcome_time", "") >= cutoff):
                    count += 1
    except Exception:
        pass
    return count


def get_stats(symbol=None):
    """Статистика по символу или по всем парам"""
    if symbol:
        symbols = [symbol]
    else:
        symbols = [
            f.replace(".json", "")
            for f in os.listdir(os.path.join(LOG_DIR, "signals"))
            if f.endswith(".json")
        ] if os.path.exists(os.path.join(LOG_DIR, "signals")) else []

    total = wins = losses = 0
    by_strategy = {}
    total_rr = 0
    rr_count = 0

    for sym in symbols:
        logs = _load("signals", sym)
        for log in logs:
            if log["outcome"] in ("WIN", "LOSS"):
                total += 1
                if log["outcome"] == "WIN":
                    wins += 1
                else:
                    losses += 1
                s = log.get("strategy", "UNKNOWN")
                if s not in by_strategy:
                    by_strategy[s] = {"wins": 0, "losses": 0}
                by_strategy[s]["wins" if log["outcome"] == "WIN" else "losses"] += 1
                if log.get("pnl_rr"):
                    total_rr += log["pnl_rr"]
                    rr_count += 1

    return {
        "total":        total,
        "wins":         wins,
        "losses":       losses,
        "winrate":      round(wins / total * 100, 1) if total else 0,
        "avg_rr":       round(total_rr / rr_count, 2) if rr_count else 0,
        "by_strategy":  by_strategy,
    }


# ─── ПОЗИЦИИ ───────────────────────────────────────────────

def open_position(symbol, signal_id, entry, sl, tp, direction, size_pct, mode="LIVE", status="OPEN"):
    positions = _load("positions")
    for p in positions:
        if (
            p.get("status") in ("OPEN", "PENDING")
            and p.get("symbol") == symbol
            and p.get("signal_id") == signal_id
            and p.get("mode", "LIVE") == mode
        ):
            return
    now = _now()
    # status:
    # - PENDING: ждём касания entry (лимитный вход)
    # - OPEN: позиция считается открытой, мониторим TP/SL
    opened_at = now if status == "OPEN" else None
    positions.append({
        "symbol":       symbol,
        "signal_id":    signal_id,
        "mode":         mode,
        "direction":    direction,
        "entry":        entry,
        "sl":           sl,
        "tp":           tp,
        "size_pct":     size_pct,
        "partials":     [],
        "sl_moved":     False,
        "sl_moved_2":   False,
        "created_at":   now,
        "opened_at":    opened_at,
        "filled_at":    opened_at,
        "fill_price":   entry if status == "OPEN" else None,
        "status":       status,
    })
    _save(positions, "positions")


def add_partial_close(symbol, signal_id, pct, price=None, mode="LIVE"):
    """
    Записывает факт частичного закрытия (только лог, без исполнения).
    pct: процент от позиции (0-100)
    """
    try:
        pct_f = float(pct)
    except Exception:
        return
    if pct_f <= 0:
        return
    if pct_f > 100:
        pct_f = 100.0

    positions = _load("positions")
    for p in positions:
        if p.get("symbol") != symbol or p.get("status") != "OPEN":
            continue
        if signal_id is not None and p.get("signal_id") != signal_id:
            continue
        if mode is not None and p.get("mode", "LIVE") != mode:
            continue
        part = {
            "time":  _now(),
            "pct":   round(pct_f, 2),
            "price": price,
        }
        p.setdefault("partials", [])
        p["partials"].append(part)
        break
    _save(positions, "positions")

    # Дублируем в лог сигнала (dataset)
    try:
        logs = _load("signals", symbol)
        for log in logs:
            if log.get("id") == signal_id:
                log.setdefault("partials", [])
                log["partials"].append({
                    "time":  _now(),
                    "pct":   round(pct_f, 2),
                    "price": price,
                    "mode":  mode,
                })
                break
        _save(logs, "signals", symbol)
    except Exception:
        pass


def get_open_positions(mode="LIVE"):
    """
    Возвращает открытые позиции.
    mode:
      - "LIVE" (default) -> только уведомлённые позиции (участвуют в лимитах)
      - "PAPER"          -> только paper-позиции
      - None             -> все открытые позиции
    """
    pos = [p for p in _load("positions") if p.get("status") == "OPEN"]
    if mode is None:
        return pos
    return [p for p in pos if p.get("mode", "LIVE") == mode]


def get_pending_positions(mode="LIVE"):
    """Возвращает позиции, ожидающие касания entry (limit/pending)."""
    pos = [p for p in _load("positions") if p.get("status") == "PENDING"]
    if mode is None:
        return pos
    return [p for p in pos if p.get("mode", "LIVE") == mode]


def mark_position_filled(symbol, signal_id, fill_price=None, mode=None):
    """
    Переводит позицию из PENDING -> OPEN при касании entry.
    fill_price: фактическая цена входа (если None, используем entry).
    """
    positions = _load("positions")
    for p in positions:
        if p.get("symbol") != symbol or p.get("status") != "PENDING":
            continue
        if signal_id is not None and p.get("signal_id") != signal_id:
            continue
        if mode is not None and p.get("mode", "LIVE") != mode:
            continue
        now = _now()
        p["status"]     = "OPEN"
        p["opened_at"]  = now
        p["filled_at"]  = now
        p["fill_price"] = fill_price if fill_price is not None else p.get("entry")
        # на всякий: гарантируем флаги под мониторингом
        if "sl_moved" not in p:
            p["sl_moved"] = False
        if "sl_moved_2" not in p:
            p["sl_moved_2"] = False
        if "partials" not in p:
            p["partials"] = []
        break
    _save(positions, "positions")


def update_pending_check(symbol, signal_id=None, mode=None, checked_at=None, note=None):
    """Сохраняет время последней переоценки PENDING-позиции."""
    positions = _load("positions")
    for p in positions:
        if p.get("symbol") != symbol or p.get("status") != "PENDING":
            continue
        if signal_id is not None and p.get("signal_id") != signal_id:
            continue
        if mode is not None and p.get("mode", "LIVE") != mode:
            continue
        p["pending_last_checked_at"] = checked_at or _now()
        if note:
            p["pending_last_note"] = note
        break
    _save(positions, "positions")


def close_pending_position(symbol, outcome, price=None, signal_id=None, mode=None):
    """Закрывает ожидающую PENDING-позицию как EXPIRED/CANCELLED."""
    positions = _load("positions")
    for p in positions:
        if p.get("symbol") != symbol or p.get("status") != "PENDING":
            continue
        if signal_id is not None and p.get("signal_id") != signal_id:
            continue
        if mode is not None and p.get("mode", "LIVE") != mode:
            continue
        p["status"] = outcome
        p["closed_at"] = _now()
        p["close_price"] = price
        break
    _save(positions, "positions")


def close_position(symbol, outcome, price, signal_id=None, mode=None):
    positions = _load("positions")
    for p in positions:
        if p.get("symbol") != symbol or p.get("status") != "OPEN":
            continue
        if signal_id is not None and p.get("signal_id") != signal_id:
            continue
        if mode is not None and p.get("mode", "LIVE") != mode:
            continue
        p["status"]      = outcome
        p["closed_at"]   = _now()
        p["close_price"] = price
        break
    _save(positions, "positions")


def update_position_sl(symbol, new_sl, signal_id=None, mode=None):
    positions = _load("positions")
    for p in positions:
        if p.get("symbol") != symbol or p.get("status") != "OPEN":
            continue
        if signal_id is not None and p.get("signal_id") != signal_id:
            continue
        if mode is not None and p.get("mode", "LIVE") != mode:
            continue
        p["sl"]       = new_sl
        p["sl_moved"] = True
        break
    _save(positions, "positions")


# ─── СИСТЕМА ───────────────────────────────────────────────

def log_system(event, message):
    """Логирует системные события"""
    logs = _load("system")
    logs.append({
        "timestamp": _now(),
        "event":     event,
        "message":   message,
    })
    # Храним только последние 500 записей
    if len(logs) > 500:
        logs = logs[-500:]
    _save(logs, "system")


def log_filter_block(symbol, reason):
    log_system("FILTER_BLOCK", f"{symbol}: {reason}")


def format_history_for_claude(symbol):
    """История последних 5 сигналов для Claude"""
    recent = get_recent_signals(symbol, 5)
    if not recent:
        return f"История сигналов по {symbol} пуста."

    lines = [f"=== ИСТОРИЯ {symbol} ==="]
    for s in recent:
        outcome = s["outcome"] or "ожидает"
        lines.append(
            f"[{s['timestamp']}] {s['signal']} | "
            f"{s['strategy']} | Score:{s['score']} | "
            f"Entry:{s['entry']} SL:{s['sl']} TP:{s['tp']} | "
            f"Результат:{outcome}"
        )

    stats = get_stats(symbol)
    if stats["total"] > 0:
        lines.append(
            f"Статистика: {stats['total']} сделок | "
            f"Winrate: {stats['winrate']}% | "
            f"Avg R:R: {stats['avg_rr']}"
        )

    return "\n".join(lines)
