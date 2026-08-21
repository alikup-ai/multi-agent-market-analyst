"""
Проверяет все открытые позиции по текущим ценам с Binance
и показывает их статус. При необходимости закрывает вручную.
"""

from binance.client import Client
from agents.logger import get_open_positions, close_position, update_outcome
from config import BINANCE_API_KEY, BINANCE_SECRET

client = Client(BINANCE_API_KEY, BINANCE_SECRET)

positions = get_open_positions(mode=None)

if not positions:
    print("Нет открытых позиций")
    exit()

print(f"\n=== ПРОВЕРКА {len(positions)} ОТКРЫТЫХ ПОЗИЦИЙ ===\n")

to_close = []

for pos in positions:
    symbol    = pos["symbol"]
    direction = pos["direction"]
    entry     = pos["entry"]
    sl        = pos["sl"]
    tp        = pos["tp"]
    signal_id = pos["signal_id"]
    mode      = pos.get("mode", "LIVE")

    # Получаем текущую цену
    try:
        ticker = client.futures_symbol_ticker(symbol=symbol)
        price  = float(ticker["price"])
    except Exception as e:
        print(f"  {symbol}: ошибка получения цены — {e}")
        continue

    # Считаем P&L
    if direction == "LONG":
        pnl_pct = (price - entry) / entry * 100
        sl_hit  = price <= sl
        tp_hit  = price >= tp
        progress = (price - entry) / (tp - entry) * 100 if tp > entry else 0
    else:
        pnl_pct = (entry - price) / entry * 100
        sl_hit  = price >= sl
        tp_hit  = price <= tp
        progress = (entry - price) / (entry - tp) * 100 if entry > tp else 0

    # Статус
    if sl_hit:
        status = "🔴 SL ПРОБИТ"
        outcome = "LOSS"
    elif tp_hit:
        status = "🟢 TP ДОСТИГНУТ"
        outcome = "WIN"
    else:
        status = f"⏳ В ПОЗИЦИИ ({progress:.1f}% к TP)"
        outcome = None

    print(f"{symbol} {direction}")
    print(f"  Entry:   {entry}")
    print(f"  SL:      {sl}")
    print(f"  TP:      {tp}")
    print(f"  Цена:    {price}")
    print(f"  P&L:     {pnl_pct:+.2f}%")
    print(f"  Статус:  {status}")
    print()

    if outcome:
        to_close.append({
            "symbol":    symbol,
            "signal_id": signal_id,
            "mode":      mode,
            "outcome":   outcome,
            "price":     price,
        })

# Закрываем позиции которые достигли SL или TP
if to_close:
    print("=" * 40)
    print(f"Закрываю {len(to_close)} позиций...\n")
    for item in to_close:
        close_position(
            item["symbol"], item["outcome"], item["price"],
            signal_id=item["signal_id"], mode=item.get("mode")
        )
        update_outcome(item["symbol"], item["signal_id"], item["outcome"], item["price"])
        emoji = "🟢" if item["outcome"] == "WIN" else "🔴"
        print(f"  {emoji} {item['symbol']} закрыт как {item['outcome']} @ {item['price']}")
    print("\nГотово. Запусти check_signals.py для просмотра итогов.")
else:
    print("Все позиции ещё активны — ничего закрывать не нужно.")
