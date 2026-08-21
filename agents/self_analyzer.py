"""
Agent 8: Self Analyzer
Периодически анализирует логи системы.
Отправляет статистику в Claude — получает выводы и рекомендации.
Сохраняет insights которые используются в будущих анализах.
Запускается автоматически раз в день или после каждых 10 закрытых сделок.
"""

import json
import os
import anthropic
from datetime import datetime, timezone
from collections import defaultdict
import sys
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import ANTHROPIC_API_KEY, LOG_DIR
from agents.logger import _load, log_system
from agents.telegram_notifier import send_system_alert


INSIGHTS_FILE = os.path.join(LOG_DIR, "system", "insights.json")

SYSTEM_PROMPT = """Ты аналитик торговой системы.
Тебе предоставляется статистика сигналов AI торговой системы на крипто-фьючерсах.
Твоя задача — честно проанализировать что работает и что нет, и дать конкретные рекомендации.

Отвечай строго в JSON без markdown:
{
  "analysis_date":    "дата анализа",
  "total_analyzed":   число закрытых сделок,
  "working_well":     ["список того что работает хорошо — конкретно"],
  "not_working":      ["список того что не работает — конкретно"],
  "adjustments":      ["конкретные рекомендации по улучшению"],
  "avoid":            ["чего система должна избегать"],
  "best_conditions":  ["лучшие условия для входа которые выявила статистика"],
  "worst_conditions": ["худшие условия которых нужно избегать"],
  "score_threshold_recommendation": число (рекомендуемый минимальный score),
  "session_insights": ["рекомендации по торговым сессиям — в какие часы лучше/хуже"],
  "summary":          "краткий вывод в 2-3 предложения"
}"""


# ─── СБОР СТАТИСТИКИ ───────────────────────────────────────

def load_all_signals():
    """Загружает все сигналы по всем парам"""
    signals_dir = os.path.join(LOG_DIR, "signals")
    all_signals = []

    if not os.path.exists(signals_dir):
        return []

    for fname in os.listdir(signals_dir):
        if not fname.endswith(".json"):
            continue
        path = os.path.join(signals_dir, fname)
        try:
            with open(path, "r", encoding="utf-8") as f:
                signals = json.load(f)
                all_signals.extend(signals)
        except Exception:
            continue

    return all_signals


def calculate_strategy_stats(signals):
    """Статистика по стратегиям"""
    stats = defaultdict(lambda: {"wins": 0, "losses": 0, "pending": 0,
                                  "total_rr": 0, "rr_count": 0})

    for s in signals:
        strat = s.get("strategy", "UNKNOWN")
        if s["outcome"] == "WIN":
            stats[strat]["wins"] += 1
            if s.get("pnl_rr"):
                stats[strat]["total_rr"] += s["pnl_rr"]
                stats[strat]["rr_count"] += 1
        elif s["outcome"] == "LOSS":
            stats[strat]["losses"] += 1
            if s.get("pnl_rr"):
                stats[strat]["total_rr"] += s["pnl_rr"]
                stats[strat]["rr_count"] += 1
        else:
            stats[strat]["pending"] += 1

    result = {}
    for strat, v in stats.items():
        total = v["wins"] + v["losses"]
        result[strat] = {
            "wins":     v["wins"],
            "losses":   v["losses"],
            "pending":  v["pending"],
            "winrate":  round(v["wins"]/total*100, 1) if total else 0,
            "avg_rr":   round(v["total_rr"]/v["rr_count"], 2) if v["rr_count"] else 0,
        }
    return result


def calculate_symbol_stats(signals):
    """Статистика по парам"""
    stats = defaultdict(lambda: {"wins": 0, "losses": 0})

    for s in signals:
        sym = s.get("symbol", "UNKNOWN")
        if s["outcome"] == "WIN":
            stats[sym]["wins"] += 1
        elif s["outcome"] == "LOSS":
            stats[sym]["losses"] += 1

    result = {}
    for sym, v in stats.items():
        total = v["wins"] + v["losses"]
        if total > 0:
            result[sym] = {
                "wins":    v["wins"],
                "losses":  v["losses"],
                "winrate": round(v["wins"]/total*100, 1),
            }

    # Сортируем по winrate
    return dict(sorted(result.items(),
                       key=lambda x: x[1]["winrate"], reverse=True))


def calculate_session_stats(signals):
    """
    Статистика по торговым сессиям (UTC).
    Азия: 00-08, Лондон: 08-13, Нью-Йорк: 13-21, Поздняя: 21-24.
    Помогает выявить в какие часы стратегии работают лучше/хуже.
    """
    sessions = {
        "Asia (00-08 UTC)":     {"wins": 0, "losses": 0, "by_strategy": defaultdict(lambda: {"wins": 0, "losses": 0})},
        "London (08-13 UTC)":   {"wins": 0, "losses": 0, "by_strategy": defaultdict(lambda: {"wins": 0, "losses": 0})},
        "New York (13-21 UTC)": {"wins": 0, "losses": 0, "by_strategy": defaultdict(lambda: {"wins": 0, "losses": 0})},
        "Late (21-24 UTC)":     {"wins": 0, "losses": 0, "by_strategy": defaultdict(lambda: {"wins": 0, "losses": 0})},
    }

    completed = [s for s in signals if s["outcome"] in ("WIN", "LOSS")]

    for s in completed:
        ts = s.get("timestamp", "")
        try:
            dt  = datetime.strptime(ts[:16], "%Y-%m-%d %H:%M")
            hour = dt.hour
        except Exception:
            continue

        if 0 <= hour < 8:    session = "Asia (00-08 UTC)"
        elif 8 <= hour < 13: session = "London (08-13 UTC)"
        elif 13 <= hour < 21: session = "New York (13-21 UTC)"
        else:                 session = "Late (21-24 UTC)"

        outcome_key = "wins" if s["outcome"] == "WIN" else "losses"
        strategy    = s.get("strategy", "UNKNOWN")

        sessions[session][outcome_key] += 1
        sessions[session]["by_strategy"][strategy][outcome_key] += 1

    result = {}
    for name, data in sessions.items():
        total = data["wins"] + data["losses"]
        strat_summary = {}
        for strat, v in data["by_strategy"].items():
            t = v["wins"] + v["losses"]
            strat_summary[strat] = {
                "wins": v["wins"], "losses": v["losses"],
                "winrate": round(v["wins"]/t*100, 1) if t else 0,
            }
        result[name] = {
            "wins":    data["wins"],
            "losses":  data["losses"],
            "winrate": round(data["wins"]/total*100, 1) if total else 0,
            "by_strategy": strat_summary,
        }

    return result


def calculate_condition_stats(signals):
    """Статистика по условиям входа"""
    completed = [s for s in signals if s["outcome"] in ("WIN", "LOSS")]

    # По Fear & Greed диапазонам
    fg_buckets = {
        "0-30 (Fear)":    {"wins": 0, "losses": 0},
        "30-50 (Neutral-Fear)": {"wins": 0, "losses": 0},
        "50-70 (Neutral-Greed)": {"wins": 0, "losses": 0},
        "70-100 (Greed)": {"wins": 0, "losses": 0},
    }

    for s in completed:
        fg = s.get("fear_greed", {})
        val = fg.get("value", 50) if isinstance(fg, dict) else 50
        if val < 30:      bucket = "0-30 (Fear)"
        elif val < 50:    bucket = "30-50 (Neutral-Fear)"
        elif val < 70:    bucket = "50-70 (Neutral-Greed)"
        else:             bucket = "70-100 (Greed)"
        fg_buckets[bucket]["wins" if s["outcome"]=="WIN" else "losses"] += 1

    # По score диапазонам
    score_buckets = {
        "76-80":  {"wins": 0, "losses": 0},
        "81-85":  {"wins": 0, "losses": 0},
        "86-90":  {"wins": 0, "losses": 0},
        "91-100": {"wins": 0, "losses": 0},
    }

    for s in completed:
        score = s.get("score", 0)
        if 76 <= score <= 80:   bucket = "76-80"
        elif 81 <= score <= 85: bucket = "81-85"
        elif 86 <= score <= 90: bucket = "86-90"
        elif score > 90:        bucket = "91-100"
        else:                   continue
        score_buckets[bucket]["wins" if s["outcome"]=="WIN" else "losses"] += 1

    # По funding сигналу
    funding_stats = defaultdict(lambda: {"wins": 0, "losses": 0})
    for s in completed:
        fsig = s.get("funding_signal", "UNKNOWN")
        funding_stats[fsig]["wins" if s["outcome"]=="WIN" else "losses"] += 1

    # Считаем winrate для каждого bucket
    def add_winrate(d):
        for k, v in d.items():
            t = v["wins"] + v["losses"]
            v["winrate"] = round(v["wins"]/t*100, 1) if t else 0
        return d

    return {
        "by_fear_greed": add_winrate(fg_buckets),
        "by_score":      add_winrate(score_buckets),
        "by_funding":    add_winrate({k: dict(v) for k, v in funding_stats.items()}),
    }


def get_recent_completed(signals, n=10):
    """Последние N закрытых сделок с контекстом"""
    completed = [s for s in signals if s["outcome"] in ("WIN", "LOSS")]
    completed = sorted(completed, key=lambda x: x.get("timestamp", ""), reverse=True)

    result = []
    for s in completed[:n]:
        result.append({
            "timestamp":  s.get("timestamp"),
            "symbol":     s.get("symbol"),
            "strategy":   s.get("strategy"),
            "signal":     s.get("signal"),
            "score":      s.get("score"),
            "entry":      s.get("entry"),
            "sl":         s.get("sl"),
            "tp":         s.get("tp"),
            "rr":         s.get("rr"),
            "outcome":    s.get("outcome"),
            "pnl_rr":     s.get("pnl_rr"),
            "funding":    s.get("funding_signal"),
            "oi":         s.get("oi_signal"),
            "fear_greed": s.get("fear_greed"),
            "structures": s.get("market_structures"),
            "reasoning":  s.get("reasoning", "")[:200],  # первые 200 символов
        })

    return result


# ─── ОТПРАВКА В CLAUDE ─────────────────────────────────────

def build_analysis_prompt(all_signals):
    """Формирует промпт для Claude"""
    completed  = [s for s in all_signals if s["outcome"] in ("WIN", "LOSS")]
    pending    = [s for s in all_signals if s["outcome"] is None]
    total_win  = sum(1 for s in completed if s["outcome"] == "WIN")
    total_loss = sum(1 for s in completed if s["outcome"] == "LOSS")
    winrate    = round(total_win/len(completed)*100, 1) if completed else 0

    strat_stats   = calculate_strategy_stats(completed)
    symbol_stats  = calculate_symbol_stats(completed)
    cond_stats    = calculate_condition_stats(completed)
    session_stats = calculate_session_stats(all_signals)
    recent        = get_recent_completed(all_signals, 10)

    # Лучшие и худшие пары
    top_symbols    = list(symbol_stats.items())[:5]
    bottom_symbols = list(symbol_stats.items())[-5:] if len(symbol_stats) > 5 else []

    prompt = f"""АНАЛИЗ ТОРГОВОЙ СИСТЕМЫ
Дата: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}

ОБЩАЯ СТАТИСТИКА:
  Всего сигналов: {len(all_signals)}
  Закрыто: {len(completed)} (WIN: {total_win}, LOSS: {total_loss})
  В ожидании: {len(pending)}
  Общий Winrate: {winrate}%

СТАТИСТИКА ПО СТРАТЕГИЯМ:
{json.dumps(strat_stats, ensure_ascii=False, indent=2)}

ЛУЧШИЕ ПАРЫ (по winrate):
{json.dumps(dict(top_symbols), ensure_ascii=False, indent=2)}

ХУДШИЕ ПАРЫ (по winrate):
{json.dumps(dict(bottom_symbols), ensure_ascii=False, indent=2)}

СТАТИСТИКА ПО УСЛОВИЯМ:
По Fear & Greed:
{json.dumps(cond_stats['by_fear_greed'], ensure_ascii=False, indent=2)}

По Score диапазонам:
{json.dumps(cond_stats['by_score'], ensure_ascii=False, indent=2)}

По Funding:
{json.dumps(cond_stats['by_funding'], ensure_ascii=False, indent=2)}

СТАТИСТИКА ПО СЕССИЯМ (UTC):
{json.dumps(session_stats, ensure_ascii=False, indent=2)}

ПОСЛЕДНИЕ 10 ЗАКРЫТЫХ СДЕЛОК:
{json.dumps(recent, ensure_ascii=False, indent=2)}

Проанализируй эти данные. Обрати особое внимание на сессионную статистику —
в какие часы UTC система работает лучше и хуже, и почему.
Дай честные выводы и рекомендации.
Верни строго JSON."""

    return prompt


def ask_claude(prompt):
    """Отправляет анализ в Claude"""
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

    msg = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=1000,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": prompt}]
    )

    raw = msg.content[0].text.strip()
    if "```" in raw:
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]

    try:
        return json.loads(raw.strip())
    except Exception:
        return {
            "analysis_date":   datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "total_analyzed":  0,
            "working_well":    [],
            "not_working":     [],
            "adjustments":     [],
            "avoid":           [],
            "best_conditions": [],
            "worst_conditions":[],
            "score_threshold_recommendation": 76,
            "summary":         "Ошибка парсинга ответа Claude"
        }


# ─── СОХРАНЕНИЕ И ЗАГРУЗКА INSIGHTS ───────────────────────

def save_insights(insights):
    """Сохраняет выводы в файл"""
    os.makedirs(os.path.dirname(INSIGHTS_FILE), exist_ok=True)

    # Загружаем историю insights
    history = []
    if os.path.exists(INSIGHTS_FILE):
        try:
            with open(INSIGHTS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                # Поддерживаем и старый формат (dict) и новый (list)
                history = data if isinstance(data, list) else [data]
        except Exception:
            history = []

    history.append(insights)

    # Храним только последние 30 анализов
    if len(history) > 30:
        history = history[-30:]

    with open(INSIGHTS_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


def load_latest_insights():
    """
    Загружает последние выводы для использования в analyst.py
    Возвращает отформатированный текст для промпта Claude
    """
    if not os.path.exists(INSIGHTS_FILE):
        return "История самоанализа системы пуста — нет данных."

    try:
        with open(INSIGHTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        history  = data if isinstance(data, list) else [data]
        latest   = history[-1]

        lines = [
            "=== ВЫВОДЫ ИЗ САМОАНАЛИЗА СИСТЕМЫ ===",
            f"Дата анализа: {latest.get('analysis_date', '?')}",
            f"Проанализировано сделок: {latest.get('total_analyzed', '?')}",
            "",
            "Что работает хорошо:",
        ]
        for item in latest.get("working_well", []):
            lines.append(f"  ✓ {item}")

        lines.append("\nЧего избегать:")
        for item in latest.get("avoid", []):
            lines.append(f"  ✗ {item}")

        lines.append("\nЛучшие условия для входа:")
        for item in latest.get("best_conditions", []):
            lines.append(f"  → {item}")

        lines.append("\nХудшие условия:")
        for item in latest.get("worst_conditions", []):
            lines.append(f"  → {item}")

        rec = latest.get("score_threshold_recommendation", 76)
        lines.append(f"\nРекомендуемый минимальный score: {rec}")

        lines.append(f"\nВывод: {latest.get('summary', '')}")

        return "\n".join(lines)

    except Exception as e:
        return f"Ошибка чтения insights: {e}"


# ─── ПРОВЕРКА НУЖНО ЛИ ЗАПУСКАТЬ ──────────────────────────

def should_run_today():
    """Проверяет запускался ли анализ сегодня"""
    if not os.path.exists(INSIGHTS_FILE):
        return True

    try:
        with open(INSIGHTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        history = data if isinstance(data, list) else [data]
        latest_date = history[-1].get("analysis_date", "")
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return latest_date != today
    except Exception:
        return True


def has_enough_new_data(min_completed=10):
    """Проверяет есть ли достаточно закрытых сделок для анализа"""
    all_signals = load_all_signals()
    completed   = [s for s in all_signals if s["outcome"] in ("WIN", "LOSS")]
    return len(completed) >= min_completed


# ─── ГЛАВНАЯ ФУНКЦИЯ ───────────────────────────────────────

def run(force=False):
    """
    Запускает самоанализ системы.
    force=True — запускает принудительно игнорируя проверки.
    Возвращает insights dict или None если не запущен.
    """
    print("  [SelfAnalyzer] Checking if analysis needed...")

    # Проверяем нужно ли запускать
    if not force:
        if not should_run_today():
            print("  [SelfAnalyzer] Already ran today. Skipping.")
            return None

        if not has_enough_new_data():
            print("  [SelfAnalyzer] Not enough completed trades. Skipping.")
            return None

    print("  [SelfAnalyzer] Running self-analysis...")

    all_signals = load_all_signals()
    completed   = [s for s in all_signals if s["outcome"] in ("WIN", "LOSS")]

    if not completed:
        print("  [SelfAnalyzer] No completed trades to analyze.")
        return None

    # Строим промпт и спрашиваем Claude
    prompt   = build_analysis_prompt(all_signals)
    insights = ask_claude(prompt)
    insights["analysis_date"]  = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    insights["total_analyzed"] = len(completed)

    # Сохраняем
    save_insights(insights)
    log_system("SELF_ANALYSIS", f"Completed. Analyzed {len(completed)} trades.")

    # Отправляем краткий отчёт в Telegram
    summary = insights.get("summary", "")
    reco    = insights.get("score_threshold_recommendation", 76)
    working = insights.get("working_well", [])
    avoid   = insights.get("avoid", [])

    working_text = "\n".join([f"  ✓ {w}" for w in working[:3]]) or "  нет данных"
    avoid_text   = "\n".join([f"  ✗ {a}" for a in avoid[:3]])   or "  нет данных"

    msg = (
        f"🔬 <b>САМОАНАЛИЗ СИСТЕМЫ</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Проанализировано сделок: {len(completed)}\n\n"
        f"✅ Работает хорошо:\n{working_text}\n\n"
        f"❌ Избегать:\n{avoid_text}\n\n"
        f"📊 Рекомендуемый min score: {reco}\n\n"
        f"💡 Вывод: {summary}"
    )

    send_system_alert(msg)

    print(f"  [SelfAnalyzer] Done. Summary: {summary[:100]}")
    return insights


if __name__ == "__main__":
    # Тест — запуск принудительно
    result = run(force=True)
    if result:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("No analysis performed.")
