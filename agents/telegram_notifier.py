"""
Agent 7: Telegram Notifier
Все типы уведомлений в Telegram.
"""

import json
import time
import requests
import sys, os
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, MIN_SCORE

_DIR           = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SUBS_FILE     = os.path.join(_DIR, "data", "subscribers.json")


def _send(text):
    """Отправляет сообщение только администратору (TELEGRAM_CHAT_ID)."""
    url  = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    data = {"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"}
    try:
        r = requests.post(url, data=data, timeout=10)
        if r.status_code != 200:
            if "message is too long" in r.text:
                data["text"] = text[:4000] + "\n\n[сообщение обрезано]"
                r = requests.post(url, data=data, timeout=10)
        return r.status_code == 200
    except Exception as e:
        print(f"  [Telegram] Error: {e}")
        return False


def _broadcast(text):
    """
    Рассылает сообщение администратору + всем активным/триальным подписчикам.
    Батчами по 25 с паузой 1 сек, чтобы не превысить лимиты Telegram.
    """
    from datetime import datetime, timezone

    # Сначала шлём администратору
    _send(text)

    # Загружаем подписчиков
    try:
        if not os.path.exists(_SUBS_FILE):
            return
        with open(_SUBS_FILE, "r", encoding="utf-8") as f:
            subs = json.load(f)
    except Exception as e:
        print(f"  [Telegram] Broadcast load error: {e}")
        return

    now     = datetime.now(timezone.utc).isoformat()
    url     = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    sent    = 0
    failed  = 0
    truncated = text[:4000] + "\n\n[обрезано]" if len(text) > 4000 else text

    for i, (cid, info) in enumerate(subs.items()):
        if str(cid) == str(TELEGRAM_CHAT_ID):
            continue  # уже отправлено через _send

        paid_until  = info.get("paid_until")
        trial_until = info.get("trial_until")
        has_access  = (
            (paid_until  and paid_until  > now) or
            (trial_until and trial_until > now)
        )
        if not has_access:
            continue

        data = {"chat_id": cid, "text": truncated, "parse_mode": "HTML"}
        try:
            r = requests.post(url, data=data, timeout=10)
            if r.status_code == 200:
                sent += 1
            else:
                failed += 1
        except Exception:
            failed += 1

        if (i + 1) % 25 == 0:
            time.sleep(1)

    if sent + failed > 0:
        print(f"  [Telegram] Broadcast: +{sent} sent, {failed} failed")


def send_signal(symbol, price, analysis, score, breakdown, macro_filter, leaderboard, orderflow=None):
    """Отправляет торговый сигнал с полным контекстом включая новости"""
    signal   = analysis.get("signal")
    strategy = analysis.get("strategy")
    entry    = analysis.get("entry")
    sl       = analysis.get("sl")
    tp       = analysis.get("tp")
    rr       = analysis.get("rr")
    size     = analysis.get("position_size_pct")
    conf     = analysis.get("confidence")
    reason   = analysis.get("reasoning", "")
    factors  = analysis.get("key_factors", [])
    invalid  = analysis.get("invalidation", "")

    emoji  = "🟢" if signal == "LONG" else "🔴"
    fg     = macro_filter.get("fear_greed", {})
    lb_sum = leaderboard.get("summary", "нет данных")
    dom    = macro_filter.get("btc_dominance", "?")

    # Новости
    news         = macro_filter.get("news", {})
    neg_titles   = news.get("negative_titles", [])
    neg_count    = news.get("negative_count", 0)
    raw_count    = news.get("raw_count", 0)
    news_ai      = macro_filter.get("news_ai", {})

    factors_text = "\n".join([f"  • {f}" for f in factors]) if factors else "  —"

    # Блок новостей — AI анализ RSS (приоритет) + CryptoPanic
    ai_sent   = news_ai.get("sentiment", "")
    ai_score  = news_ai.get("score", 0)
    ai_rec    = news_ai.get("recommendation", "PROCEED")
    ai_sum    = news_ai.get("summary", "")
    ai_risks  = news_ai.get("risk_events", [])
    ai_count  = news_ai.get("count", 0)

    ai_score   = int(ai_score or 0)
    sent_emoji = {"BULLISH": "🟢", "BEARISH": "🔴", "NEUTRAL": "⚪"}.get(ai_sent, "⚪")
    rec_emoji  = {"PROCEED": "✅", "CAUTION": "⚠️", "AVOID": "🚫"}.get(ai_rec, "")

    if ai_sum:
        news_text = (
            f"  {sent_emoji} {ai_sent} (score:{ai_score:+d}) | {rec_emoji} {ai_rec}\n"
            f"  {ai_sum}"
        )
        if ai_risks:
            news_text += "\n  Риски: " + "; ".join(ai_risks[:2])
        if neg_count > 0:
            news_text += f"\n  CryptoPanic: {neg_count} негативных новостей"
    elif neg_count == 0 and raw_count > 0:
        news_text = f"  ✅ Фон чистый ({raw_count} новостей проверено)"
    elif neg_count == 0:
        news_text = "  ✅ Фон чистый"
    else:
        news_text = f"  ⚠️ {neg_count} негативных новостей:\n"
        for title in neg_titles[:3]:
            news_text += f"    — {title[:80]}\n"

    # Предупреждения
    warnings = macro_filter.get("warnings", [])
    warnings_text = ""
    if warnings:
        warnings_text = "\n⚠️ <b>Предупреждения:</b>\n"
        for w in warnings:
            warnings_text += f"  {w}\n"

    msg = (
        f"{emoji} <b>{symbol} — {signal}</b>  |  Score: {score}/100\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📊 Стратегия: <b>{strategy}</b>\n"
        f"💰 Цена: <b>{price}</b>\n\n"
        f"🎯 Entry:  <b>{entry}</b>\n"
        f"🛑 SL:     <b>{sl}</b>\n"
        f"✅ TP:     <b>{tp}</b>\n"
        f"⚖️ R:R:    <b>{rr}</b>\n"
        f"📦 Размер: <b>{size}% депозита</b>\n\n"
        f"📌 <b>Ключевые факторы:</b>\n{factors_text}\n\n"
        f"🔍 <b>Анализ:</b>\n{reason}\n\n"
        f"🌐 <b>Макро контекст:</b>\n"
        f"  Fear & Greed: {fg.get('value', '?')} ({fg.get('label', '?')})\n"
        f"  BTC Dominance: {dom}%\n"
        f"  Топ-трейдеры: {lb_sum}\n\n"
        f"📰 <b>Новостной фон:</b>\n{news_text}\n"
    )

    # Orderflow блок
    of_block = ""
    if orderflow:
        liq = orderflow.get("liquidations", {})
        cvd = orderflow.get("cvd", {})
        ob  = orderflow.get("orderbook", {})
        cvd_div = cvd.get("divergence", "NONE")
        cvd_emoji = "🔵" if cvd_div == "BULLISH" else ("🔴" if cvd_div == "BEARISH" else "⚪")
        of_block = (
            f"\n📊 <b>Order Flow:</b>\n"
            f"  {cvd_emoji} CVD: {cvd.get('signal', 'нет данных')}\n"
            f"  💧 Ликвидации: {liq.get('signal', 'нет данных')}\n"
            f"  📖 Стакан: {ob.get('signal', 'нет данных')}\n"
        )
        ab_bid = ob.get("absorption_bid")
        ab_ask = ob.get("absorption_ask")
        if ab_bid:
            of_block += f"  🛡 Absorption bid: {ab_bid['price']}\n"
        if ab_ask:
            of_block += f"  🧱 Absorption ask: {ab_ask['price']}\n"

    if of_block:
        msg += of_block

    if warnings_text:
        msg += warnings_text + "\n"

    if invalid:
        msg += f"\n⚠️ <b>Отмена сигнала:</b> {invalid}\n"

    chart_url = f"https://www.tradingview.com/chart/?symbol=BINANCE:{symbol}.P"
    msg += f"\n🎚 Уверенность: <b>{conf}</b>"
    msg += f'\n\n<a href="{chart_url}">📊 График {symbol}</a>'

    _broadcast(msg)
    print(f"  [Telegram] ✅ Signal broadcast: {symbol} {signal} score={score}")
    return True


def send_momentum_alert(symbol, price, analysis, score, breakdown, macro_filter, leaderboard, trigger_detail, orderflow=None):
    """
    Momentum / breakout alert.
    Это НЕ базовый сигнал системы и может быть более шумным.
    """
    signal   = analysis.get("signal")
    strategy = analysis.get("strategy")
    entry    = analysis.get("entry")
    sl       = analysis.get("sl")
    tp       = analysis.get("tp")
    rr       = analysis.get("rr")
    size     = analysis.get("position_size_pct")
    conf     = analysis.get("confidence")

    fg     = macro_filter.get("fear_greed", {})
    dom    = macro_filter.get("btc_dominance", "?")

    msg = (
        f"⚡ <b>MOMENTUM ALERT</b>  |  {symbol} — <b>{signal}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Триггер: {trigger_detail}\n\n"
        f"📊 Стратегия: {strategy}\n"
        f"💰 Цена: {price}\n\n"
        f"🎯 Entry:  <b>{entry}</b>\n"
        f"🛑 SL:     <b>{sl}</b>\n"
        f"✅ TP:     <b>{tp}</b>\n"
        f"⚖️ R:R:    <b>{rr}</b>\n"
        f"📦 Размер: <b>{size}%</b>\n\n"
        f"Score: <b>{score}/100</b>  |  Уверенность: <b>{conf}</b>\n"
        f"F&G: {fg.get('value','?')} ({fg.get('label','?')})  |  BTC Dom: {dom}%\n"
        f"\n⚠️ Это алерт по импульсу. Проверь ликвидность и уровень входа перед исполнением."
    )

    _broadcast(msg)
    print(f"  [Telegram] ⚡ Momentum alert: {symbol} {signal} score={score}")
    return True


def send_macro_block(reason, macro_filter):
    """Уведомление о блокировке торговли"""
    fg   = macro_filter.get("fear_greed", {})
    news = macro_filter.get("news", {})
    dom  = macro_filter.get("btc_dominance", "?")

    neg_titles = news.get("negative_titles", [])
    news_text  = ""
    if neg_titles:
        news_text = "\n📰 Негативные новости:\n"
        for t in neg_titles[:3]:
            news_text += f"  — {t[:80]}\n"

    msg = (
        f"🚫 <b>ТОРГОВЛЯ ЗАБЛОКИРОВАНА</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Причина: {reason}\n\n"
        f"Fear & Greed: {fg.get('value', '?')} ({fg.get('label', '?')})\n"
        f"BTC Dominance: {dom}%\n"
        f"{news_text}\n"
        f"Все сигналы приостановлены до улучшения условий."
    )
    _send(msg)


def send_position_event(event):
    """Уведомление о событии по позиции"""
    _send(event["message"])


def send_daily_report(stats, open_positions):
    """Ежедневный отчёт"""
    pos_text = ""
    if open_positions:
        pos_text = "\n\n📂 <b>Открытые позиции:</b>\n"
        for p in open_positions:
            pos_text += (
                f"  • {p['symbol']} {p['direction']} "
                f"entry:{p['entry']} sl:{p['sl']} tp:{p['tp']}\n"
            )

    by_strat = ""
    for s, v in stats.get("by_strategy", {}).items():
        total_s = v["wins"] + v["losses"]
        wr      = round(v["wins"] / total_s * 100, 1) if total_s else 0
        by_strat += f"  • {s}: {v['wins']}W/{v['losses']}L ({wr}%)\n"

    msg = (
        f"📈 <b>ЕЖЕДНЕВНЫЙ ОТЧЁТ</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Всего сигналов: {stats.get('total', 0)}\n"
        f"Завершено: {stats.get('wins', 0)}W / {stats.get('losses', 0)}L\n"
        f"Winrate: {stats.get('winrate', 0)}%\n"
        f"Средний R:R: {stats.get('avg_rr', 0)}\n\n"
        f"📊 <b>По стратегиям:</b>\n{by_strat or '  нет данных'}"
        f"{pos_text}"
    )
    _send(msg)


def send_system_alert(message):
    """Системный алерт"""
    _send(f"⚠️ <b>СИСТЕМА:</b> {message}")


def send_heartbeat(open_count, max_positions, total_trades, winrate):
    """Периодический пульс — подтверждение что система жива"""
    from datetime import datetime, timezone
    ts = datetime.now(timezone.utc).strftime("%H:%M UTC")
    _send(
        f"🛡 <b>Система активна</b>  |  {ts}\n"
        f"Позиций: {open_count}/{max_positions}  |  "
        f"Сделок: {total_trades}  |  Winrate: {winrate}%"
    )


def should_send(analysis, score, required_score=None):
    """Проверяет нужно ли отправлять сигнал"""
    if analysis.get("signal") == "NO TRADE":
        return False
    threshold = required_score if required_score is not None else MIN_SCORE
    if score < threshold:
        return False
    return True
