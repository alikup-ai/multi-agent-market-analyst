from agents.data_collector import collect
from agents.context_analyzer import build_context

symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]

for symbol in symbols:
    print(f"\n=== {symbol} ===")
    data = collect(symbol)
    ctx = build_context(data)

    for tf, info in ctx["timeframes"].items():
        structure = info["structure"]
        vol = info["volatility"]
        momentum = info["momentum_10"]
        print(f"  {tf}: {structure:15} vol={vol}%  momentum={momentum}%")


# Тест scoring
print("\n\n=== SCORING TEST ===")
from agents.data_collector import collect
from agents.context_analyzer import build_context
from agents.scoring import calculate_score
from agents.market_filter import run as mf
from agents.smart_money import get_all_positions, get_symbol_sentiment

macro = mf()
lb = get_all_positions()

for symbol in ["BTCUSDT", "SOLUSDT"]:
    data = collect(symbol)
    ctx  = build_context(data)
    ctx["fear_greed"]    = macro.get("fear_greed")
    ctx["btc_dominance"] = macro.get("btc_dominance")
    lb_s = get_symbol_sentiment(symbol, lb)

    # Тестируем с фиктивным сигналом SHORT (по тренду)
    fake_analysis = {
        "signal": "SHORT", "strategy": "TREND_FOLLOWING",
        "entry": data["current_price"],
        "sl": data["current_price"] * 1.01,
        "tp": data["current_price"] * 0.97,
        "rr": 3.0, "confidence": "HIGH"
    }

    score, breakdown = calculate_score(ctx, fake_analysis, lb_s, macro)
    print(f"\n{symbol} SHORT score: {score}")
    for k, v in breakdown.items():
        print(f"  {k}: {v}")


# Тест что Claude реально решает
print("\n\n=== CLAUDE DECISION TEST ===")
from agents.analyst import analyze
from agents.logger import format_history_for_claude

for symbol in ["BTCUSDT"]:
    data = collect(symbol)
    ctx  = build_context(data)
    ctx["fear_greed"]    = macro.get("fear_greed")
    ctx["btc_dominance"] = macro.get("btc_dominance")
    lb_s  = get_symbol_sentiment(symbol, lb)
    hist  = format_history_for_claude(symbol)

    from agents.orderflow import collect as collect_of
    of = collect_of(symbol)

    result = analyze(ctx, macro, lb_s, hist, of)
    print(f"\n{symbol}:")
    print(f"  Signal:   {result.get('signal')}")
    print(f"  Strategy: {result.get('strategy')}")
    print(f"  Reasoning: {result.get('reasoning', '')[:200]}")
