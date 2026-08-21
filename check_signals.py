import json
import os

log_dir = "logs/signals"

if not os.path.exists(log_dir):
    print("Нет логов сигналов")
    exit()

all_signals = []
for fname in os.listdir(log_dir):
    if fname.endswith(".json"):
        with open(f"{log_dir}/{fname}", encoding="utf-8") as f:
            data = json.load(f)
            all_signals.extend(data)

# Сортируем по времени
all_signals.sort(key=lambda x: x.get("timestamp", ""))

# Показываем только не NO TRADE
print("\n=== ВСЕ СИГНАЛЫ ===\n")
for s in all_signals:
    if s.get("signal") == "NO TRADE":
        continue

    outcome = s.get("outcome") or "⏳ ожидает"
    entry   = s.get("entry")
    sl      = s.get("sl")
    tp      = s.get("tp")
    rr      = s.get("rr")
    score   = s.get("score", 0)

    print(f"[{s['timestamp']}]")
    print(f"  Пара:     {s['symbol']} {s['signal']}")
    print(f"  Стратегия: {s.get('strategy')}")
    print(f"  Score:    {score}/100")
    print(f"  Entry:    {entry}")
    print(f"  SL:       {sl}")
    print(f"  TP:       {tp}")
    print(f"  R:R:      {rr}")
    print(f"  Outcome:  {outcome}")
    if s.get("outcome_price"):
        print(f"  Закрыто по: {s['outcome_price']}")
    print()

# Итого
completed = [s for s in all_signals if s.get("outcome") in ("WIN", "LOSS")]
wins      = [s for s in completed if s["outcome"] == "WIN"]
losses    = [s for s in completed if s["outcome"] == "LOSS"]
pending   = [s for s in all_signals if s.get("signal") != "NO TRADE" and not s.get("outcome")]

print("=== ИТОГО ===")
print(f"Всего сигналов:    {len([s for s in all_signals if s.get('signal') != 'NO TRADE'])}")
print(f"Завершено:         {len(completed)}")
print(f"WIN:               {len(wins)}")
print(f"LOSS:              {len(losses)}")
print(f"В ожидании:        {len(pending)}")
if completed:
    print(f"Winrate:           {round(len(wins)/len(completed)*100, 1)}%")
