"""
Telegram Bot — интерактивные команды
Запускается параллельно с main.py как отдельный процесс.

Команды:
/positions — статус открытых позиций + Claude анализ + рекомендация
/status    — общий статус системы
/market    — макро контекст прямо сейчас
/analyze   — анализ конкретной пары (пример: /analyze BTC)
/stats     — статистика winrate и R:R
/pause     — приостановить выдачу сигналов
/resume    — возобновить
/close     — закрыть позицию вручную (пример: /close BTC WIN)
/signals   — последние 10 сигналов
/insights  — выводы самоанализа системы
/help      — список команд
"""

import requests
import time
import json
import os
import sys
from datetime import datetime, timezone

import re
import threading

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID,
                    BINANCE_API_KEY, BINANCE_SECRET,
                    ANTHROPIC_API_KEY, MAX_POSITIONS, POSITIONS_CLAUDE_DISABLE_AT_OPEN, ADMIN_IDS,
                    USDT_WALLET, SUBSCRIPTION_PRICE_USDT, SUBSCRIPTION_DAYS)

PAUSE_FILE       = "logs/system/paused.txt"
_DIR             = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SUBSCRIBERS_FILE = os.path.join(_DIR, "data", "subscribers.json")
BOT_CACHE_FILE   = os.path.join(_DIR, "data", "bot_cache.json")
USED_TXIDS_FILE  = os.path.join(_DIR, "data", "used_txids.json")

# Контракт USDT TRC20 в сети Tron
_USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"

# ─── РОЛИ ────────────────────────────────────────────────────

def is_admin(chat_id):
    return str(chat_id) in [str(a) for a in ADMIN_IDS]

def get_access_status(chat_id):
    """
    Возвращает статус доступа пользователя:
      'active'  — платная подписка действует
      'trial'   — бесплатный пробный период (2 дня)
      'expired' — триал или подписка истекла
      'none'    — никогда не регистрировался
    Администраторы всегда 'active'.
    """
    if is_admin(chat_id):
        return "active"
    subs = _load_subscribers()
    sub  = subs.get(str(chat_id))
    if not sub:
        return "none"
    now = datetime.now(timezone.utc).isoformat()
    paid_until  = sub.get("paid_until")
    trial_until = sub.get("trial_until")
    if paid_until and paid_until > now:
        return "active"
    if trial_until and trial_until > now:
        return "trial"
    return "expired"


def is_subscriber(chat_id):
    return get_access_status(chat_id) in ("active", "trial")

# ─── ПОДПИСЧИКИ ───────────────────────────────────────────────

_subs_lock = threading.Lock()

def _load_subscribers():
    try:
        if os.path.exists(SUBSCRIBERS_FILE):
            with open(SUBSCRIBERS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {}

def _save_subscribers(subs):
    os.makedirs(os.path.dirname(SUBSCRIBERS_FILE), exist_ok=True)
    with _subs_lock:
        with open(SUBSCRIBERS_FILE, "w", encoding="utf-8") as f:
            json.dump(subs, f, ensure_ascii=False, indent=2)

def add_subscriber(chat_id, username=""):
    from datetime import timedelta
    subs = _load_subscribers()
    # Если уже есть активная/платная подписка — не сбрасываем её
    existing = subs.get(str(chat_id), {})
    if existing.get("paid_until") or existing.get("status") == "active":
        return  # не перезаписываем платного пользователя
    trial_until = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    subs[str(chat_id)] = {
        "username":      username,
        "subscribed_at": datetime.now(timezone.utc).isoformat(),
        "trial_until":   trial_until,
        "paid_until":    None,
        "status":        "trial",
    }
    _save_subscribers(subs)

def remove_subscriber(chat_id):
    subs = _load_subscribers()
    subs.pop(str(chat_id), None)
    _save_subscribers(subs)

def get_all_subscribers():
    """Возвращает список chat_id всех подписчиков включая админов."""
    subs = _load_subscribers()
    all_ids = set(subs.keys()) | {str(a) for a in ADMIN_IDS}
    return list(all_ids)

# ─── КЭШ КОМАНД ──────────────────────────────────────────────

_cache_lock = threading.Lock()

# TTL в секундах для каждой команды
CACHE_TTL = {
    "market":    900,   # 15 мин
    "signals":   300,   # 5 мин
    "positions": 60,    # 1 мин
    "stats":     300,   # 5 мин
    "status":    300,   # 5 мин
}

def _load_bot_cache():
    try:
        if os.path.exists(BOT_CACHE_FILE):
            with open(BOT_CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {}

def _save_bot_cache(cache):
    os.makedirs(os.path.dirname(BOT_CACHE_FILE), exist_ok=True)
    with _cache_lock:
        with open(BOT_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)

def cache_get(key):
    """Возвращает текст из кэша если не истёк TTL, иначе None."""
    cache = _load_bot_cache()
    entry = cache.get(key)
    if not entry:
        return None
    ttl = CACHE_TTL.get(key, 300)
    if time.time() - entry.get("ts", 0) < ttl:
        return entry.get("text")
    return None

def cache_set(key, text):
    """Сохраняет текст в кэш с текущим временем."""
    cache = _load_bot_cache()
    cache[key] = {"text": text, "ts": time.time()}
    _save_bot_cache(cache)

def cache_invalidate(key):
    """Сбрасывает кэш для ключа (после обновления данных)."""
    cache = _load_bot_cache()
    cache.pop(key, None)
    _save_bot_cache(cache)

# ─── RATE LIMITING ───────────────────────────────────────────

_rate_store = {}   # {chat_id: {command: last_ts}}
_rate_lock  = threading.Lock()

# Cooldown в секундах: команда → время между запросами одного пользователя
RATE_LIMITS = {
    "/analyze":   60,   # тяжёлая — 1 раз в минуту
    "/positions": 15,
    "/market":    15,
    "/signals":   10,
    "/stats":     10,
    "/status":    10,
    "/report":    30,
    "/insights":  30,
    "/close":     5,
}

def check_rate_limit(chat_id, command):
    """
    Возвращает True если запрос разрешён, False если слишком часто.
    Обновляет таймер при разрешении.
    """
    cooldown = RATE_LIMITS.get(command, 5)
    now = time.time()
    with _rate_lock:
        user = _rate_store.setdefault(str(chat_id), {})
        last = user.get(command, 0)
        if now - last < cooldown:
            return False
        user[command] = now
        return True

# ─── БЕЗОПАСНОСТЬ: ОШИБКИ И ВАЛИДАЦИЯ ───────────────────────

def _safe_error(e, context=""):
    """
    Логирует полную ошибку в консоль, пользователю отдаёт только
    безопасное сообщение без деталей системы.
    """
    print(f"[Bot] ERROR {context}: {type(e).__name__}: {e}")
    return "❌ Произошла ошибка. Попробуй позже."

def _escape_html(text):
    """Экранирует HTML-спецсимволы в пользовательском вводе."""
    if not text:
        return ""
    return (str(text)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;"))

_SYMBOL_RE = re.compile(r'^[A-Z0-9]{2,20}$')

def _validate_symbol(sym):
    """
    Проверяет что символ — допустимое имя пары.
    Возвращает очищенный символ или None если невалидный.
    """
    s = sym.strip().upper()[:20]
    if not s.endswith("USDT"):
        s += "USDT"
    if not _SYMBOL_RE.match(s):
        return None
    return s

# ─── ПЕРЕВОД ─────────────────────────────────────────────────

_translate_cache = {}   # кэш в памяти на время сессии


def _translate_ru(text):
    """
    Переводит текст на русский через MyMemory (бесплатно, без ключа).
    Лимит ~5000 слов/день. Кэширует результаты в памяти.
    """
    if not text or not text.strip():
        return text

    # Если уже на кириллице — не переводим
    cyrillic = sum(1 for c in text if '\u0400' <= c <= '\u04FF')
    if cyrillic / max(len(text), 1) > 0.3:
        return text

    key = text.strip()
    if key in _translate_cache:
        return _translate_cache[key]

    try:
        resp = requests.get(
            "https://api.mymemory.translated.net/get",
            params={"q": key[:500], "langpair": "en|ru"},
            timeout=5,
        )
        data = resp.json()
        translated = data.get("responseData", {}).get("translatedText", "")
        if translated and data.get("responseStatus") == 200:
            _translate_cache[key] = translated
            return translated
    except Exception:
        pass

    return text   # fallback — оригинал


def _translate_list(texts):
    """Переводит список строк, возвращает новый список."""
    return [_translate_ru(t) for t in texts]


# ─── TELEGRAM HELPERS ──────────────────────────────────────

def set_bot_commands():
    """
    Регистрирует команды в меню Telegram отдельно для каждого admin-чата
    и отдельно как дефолт для всех остальных.
    """
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/setMyCommands"

    user_commands = [
        {"command": "market",    "description": "🌐 Обзор рынка"},
        {"command": "signals",   "description": "📋 Последние сигналы"},
        {"command": "positions", "description": "📂 Открытые позиции"},
        {"command": "stats",     "description": "📊 Статистика"},
        {"command": "status",    "description": "✅ Статус системы"},
        {"command": "pay",       "description": "💳 Оплатить подписку"},
        {"command": "help",      "description": "❓ Помощь"},
    ]
    admin_commands = user_commands + [
        {"command": "analyze",   "description": "🔍 Анализ пары"},
        {"command": "close",     "description": "❌ Закрыть позицию"},
        {"command": "insights",  "description": "🔬 Самоанализ системы"},
        {"command": "report",    "description": "📊 Отчёт по сделкам"},
        {"command": "pause",     "description": "⏸ Пауза сигналов"},
        {"command": "resume",    "description": "▶️ Возобновить"},
        {"command": "subs",      "description": "👥 Подписчики"},
        {"command": "broadcast", "description": "📢 Рассылка"},
        {"command": "approve",   "description": "✅ Активировать доступ"},
        {"command": "revoke",    "description": "🚫 Отозвать доступ"},
    ]

    try:
        # Дефолт для всех пользователей
        requests.post(url, json={"commands": user_commands}, timeout=10)

        # Расширенное меню для каждого администратора
        for aid in ADMIN_IDS:
            requests.post(url, json={
                "commands": admin_commands,
                "scope": {"type": "chat", "chat_id": int(aid)},
            }, timeout=10)

        print("[Bot] Commands menu registered")
    except Exception as e:
        print(f"[Bot] Failed to set commands: {e}")


def get_main_keyboard(admin=False):
    """Постоянная клавиатура внизу экрана — разная для админа и пользователя."""
    if admin:
        return {
            "keyboard": [
                [{"text": "🌐 Рынок"},      {"text": "📋 Сигналы"}],
                [{"text": "📂 Позиции"},    {"text": "📊 Статистика"}],
                [{"text": "🔍 Анализ"},     {"text": "✅ Статус"}],
                [{"text": "❌ Закрыть"},    {"text": "📊 Отчёт"}],
                [{"text": "🔬 Самоанализ"}, {"text": "⏸ Пауза"}],
                [{"text": "▶️ Продолжить"}, {"text": "👥 Подписчики"}],
            ],
            "resize_keyboard": True,
            "persistent": True,
        }
    return {
        "keyboard": [
            [{"text": "🌐 Рынок"},   {"text": "📋 Сигналы"}],
            [{"text": "📂 Позиции"}, {"text": "📊 Статистика"}],
            [{"text": "💳 Оплата"},  {"text": "❓ Помощь"}],
        ],
        "resize_keyboard": True,
        "persistent": True,
    }


def send(text, chat_id=None, with_keyboard=False):
    cid = chat_id or TELEGRAM_CHAT_ID
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    data = {
        "chat_id":    cid,
        "text":       text,
        "parse_mode": "HTML",
    }
    if with_keyboard:
        data["reply_markup"] = json.dumps(get_main_keyboard(admin=is_admin(cid)))
    try:
        r = requests.post(url, data=data, timeout=15)
        if r.status_code != 200 and "too long" in r.text:
            data["text"] = text[:4000] + "\n[обрезано]"
            requests.post(url, data=data, timeout=15)
        return r.json().get("result", {}).get("message_id")
    except Exception as e:
        print(f"[Bot] Send error: {e}")
    return None


def send_with_inline_buttons(text, buttons, chat_id=None):
    """
    Отправляет сообщение с inline-кнопками.
    buttons: [[{"text": "...", "callback_data": "..."}], ...]
    Возвращает message_id или None.
    """
    cid = chat_id or TELEGRAM_CHAT_ID
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    data = {
        "chat_id":    cid,
        "text":       text,
        "parse_mode": "HTML",
        "reply_markup": json.dumps({"inline_keyboard": buttons}),
    }
    try:
        r = requests.post(url, data=data, timeout=15)
        if r.status_code != 200 and "too long" in r.text:
            data["text"] = text[:4000] + "\n[обрезано]"
            r = requests.post(url, data=data, timeout=15)
        return r.json().get("result", {}).get("message_id")
    except Exception as e:
        print(f"[Bot] Send error: {e}")
    return None


def edit_message(chat_id, message_id, new_text):
    """Редактирует текст уже отправленного сообщения (убирает кнопки после нажатия)."""
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/editMessageText"
    try:
        requests.post(url, json={
            "chat_id":    chat_id,
            "message_id": message_id,
            "text":       new_text,
            "parse_mode": "HTML",
        }, timeout=10)
    except Exception:
        pass


def answer_callback(callback_query_id, text="", alert=False):
    """Отвечает на нажатие inline-кнопки (обязательно, иначе кнопка зависает)."""
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/answerCallbackQuery"
    try:
        requests.post(url, json={
            "callback_query_id": callback_query_id,
            "text":              text,
            "show_alert":        alert,
        }, timeout=10)
    except Exception:
        pass


def get_updates(offset=0):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
    try:
        r = requests.get(url, params={"offset": offset, "timeout": 30}, timeout=35)
        return r.json().get("result", [])
    except Exception:
        return []


# ─── СИСТЕМА ПАУЗЫ ─────────────────────────────────────────

def is_paused():
    return os.path.exists(PAUSE_FILE)


def set_pause(paused):
    os.makedirs(os.path.dirname(PAUSE_FILE), exist_ok=True)
    if paused:
        with open(PAUSE_FILE, "w") as f:
            f.write(datetime.now(timezone.utc).isoformat())
    elif os.path.exists(PAUSE_FILE):
        os.remove(PAUSE_FILE)


# ─── КОМАНДЫ ───────────────────────────────────────────────

def cmd_start(chat_id, username=""):
    """Регистрирует пользователя как подписчика."""
    if is_admin(chat_id):
        return "👑 Ты администратор. Все команды доступны."
    add_subscriber(chat_id, username)
    return (
        "✅ <b>Подписка оформлена!</b>\n\n"
        "Ты будешь получать торговые сигналы и обновления рынка.\n\n"
        "Доступные команды:\n"
        "/market    — обзор рынка\n"
        "/signals   — последние сигналы\n"
        "/positions — открытые позиции\n"
        "/stats     — статистика\n"
        "/status    — статус системы\n"
        "/stop      — отписаться"
    )


def cmd_stop(chat_id):
    """Отписывает пользователя."""
    if is_admin(chat_id):
        return "👑 Администраторов нельзя отписать."
    remove_subscriber(chat_id)
    return "❌ Ты отписан. Для повторной подписки: /start"


def cmd_help(chat_id):
    if is_admin(chat_id):
        return (
            "👑 <b>Trading Bot — Админ</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "/market    — обзор рынка\n"
            "/signals   — последние сигналы\n"
            "/positions — открытые позиции + кнопки закрытия\n"
            "/stats     — статистика\n"
            "/status    — состояние системы\n"
            "/analyze SYMBOL — анализ пары\n"
            "/close     — закрыть позицию\n"
            "/insights  — самоанализ системы\n"
            "/report    — отчёт по сделкам\n"
            "/pause     — пауза сигналов\n"
            "/resume    — возобновить\n"
            "/subs      — список подписчиков\n"
            "/broadcast TEXT — рассылка всем подписчикам\n"
            "/approve ID [DAYS] — активировать доступ\n"
            "/revoke ID  — отозвать доступ"
        )
    return (
        "🤖 <b>Trading Bot</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "/market    — обзор рынка\n"
        "/signals   — последние сигналы\n"
        "/positions — открытые позиции\n"
        "/stats     — статистика\n"
        "/status    — статус системы\n"
        "/pay       — оплатить подписку\n"
        "/stop      — отписаться"
    )


def cmd_status(use_cache=True):
    cached = cache_get("status") if use_cache else None
    if cached:
        return cached

    from agents.logger import get_open_positions, get_pending_positions, get_stats, _load
    open_pos = get_open_positions()
    pending_pos = get_pending_positions()
    stats    = get_stats()
    paused   = is_paused()
    sys_logs = _load("system")
    last_event = sys_logs[-1] if sys_logs else {}
    status_emoji = "⏸" if paused else "✅"
    pause_text   = "ПАУЗА" if paused else "АКТИВНА"

    msg = (
        f"{status_emoji} <b>Статус системы: {pause_text}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📂 Открытых позиций: {len(open_pos)}/{MAX_POSITIONS}\n"
        f"📊 Всего сигналов:   {stats.get('total', 0)}\n"
        f"✅ Побед:            {stats.get('wins', 0)}\n"
        f"❌ Поражений:        {stats.get('losses', 0)}\n"
        f"🎯 Winrate:          {stats.get('winrate', 0)}%\n\n"
        f"🕐 Последнее событие:\n"
        f"  {last_event.get('timestamp', '?')} — {last_event.get('event', '?')}"
    )
    cache_set("status", msg)
    return msg


def cmd_positions(chat_id=None):
    """
    Статус позиций + Claude анализ каждой.
    Каждая позиция — отдельное сообщение с inline-кнопками WIN / LOSS.
    Возвращает None (сообщения отправляются внутри).
    """
    from agents.logger import get_open_positions, get_pending_positions
    from agents.orderflow import collect as collect_of
    from agents.market_filter import run as run_mf

    cid      = chat_id or TELEGRAM_CHAT_ID
    open_pos = get_open_positions()
    pending_pos = get_pending_positions()

    if not open_pos and not pending_pos:
        send("📂 <b>Нет открытых позиций</b>\n\nСистема ищет новые сигналы.", cid)
        return None

    # Чтобы не тратить токены, отключаем LLM-анализ когда позиций много.
    claude_enabled = bool(ANTHROPIC_API_KEY) and len(open_pos) < POSITIONS_CLAUDE_DISABLE_AT_OPEN

    macro  = None
    fg     = {}
    client = None
    if claude_enabled and open_pos:
        import anthropic
        macro  = run_mf()
        fg     = macro.get("fear_greed", {})
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

    admin = is_admin(cid)
    header_hint = "Нажми WIN или LOSS чтобы закрыть позицию 👇" if admin else "Текущие позиции системы"
    send(
        f"📂 <b>Открытые позиции ({len(open_pos)}/{MAX_POSITIONS})</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{header_hint}",
        cid
    )

    # PENDING: ждём касания entry, позиция ещё не считается открытой
    for pos in pending_pos:
        symbol    = pos.get("symbol", "?")
        direction = pos.get("direction") or pos.get("signal", "?")
        entry     = pos.get("entry", 0)
        sl        = pos.get("sl", 0)
        tp        = pos.get("tp", 0)
        created   = pos.get("created_at") or pos.get("opened_at", "?")
        text = (
            f"⏳ <b>{symbol} {direction}</b> — PENDING\n"
            f"Entry: {entry}\n"
            f"SL: {sl}   TP: {tp}\n"
            f"Создана: {created}\n"
            f"Открою позицию автоматически, когда цена коснётся entry."
        )
        send(text, cid)

    for pos in open_pos:
        symbol    = pos["symbol"]
        direction = pos.get("direction") or pos.get("signal", "?")
        entry     = pos.get("entry", 0)
        sl        = pos.get("sl", 0)
        tp        = pos.get("tp", 0)
        opened_at = pos.get("opened_at", "?")

        # Текущая цена с Binance
        try:
            from binance.client import Client as BClient
            bc    = BClient(BINANCE_API_KEY, BINANCE_SECRET)
            price = float(bc.futures_symbol_ticker(symbol=symbol)["price"])
        except Exception:
            price = entry

        # P&L
        if direction == "LONG":
            pnl_pct  = (price - entry) / entry * 100 if entry else 0
            progress = (price - entry) / (tp - entry) * 100 if tp != entry else 0
            sl_dist  = (price - sl) / price * 100 if price else 0
        else:
            pnl_pct  = (entry - price) / entry * 100 if entry else 0
            progress = (entry - price) / (entry - tp) * 100 if entry != tp else 0
            sl_dist  = (sl - price) / price * 100 if price else 0

        pnl_emoji = "🟢" if pnl_pct > 0 else "🔴"

        # CVD для контекста
        of_data = collect_of(symbol)
        cvd_sig = of_data.get("cvd", {}).get("signal", "нет данных")

        # Claude анализирует позицию
        prompt = (
            f"Открытая позиция на фьючерсах:\n"
            f"Пара: {symbol}\nНаправление: {direction}\n"
            f"Entry: {entry}\nSL: {sl}\nTP: {tp}\n"
            f"Текущая цена: {price}\nP&L: {pnl_pct:+.2f}%\n"
            f"Прогресс к TP: {progress:.1f}%\nРасстояние до SL: {sl_dist:.2f}%\n"
            f"Открыта: {opened_at}\n\n"
            f"Fear & Greed: {fg.get('value','?')} ({fg.get('label','?')})\n"
            f"CVD сигнал: {cvd_sig}\n\n"
            f"Дай краткую рекомендацию:\n"
            f"РЕКОМЕНДАЦИЯ: ДЕРЖАТЬ / ЗАКРЫТЬ / ЧАСТИЧНО ЗАКРЫТЬ\n"
            f"ПРИЧИНА: (1-2 предложения)\nРИСКИ: (1 предложение)"
        )
        if not (claude_enabled and client):
            claude_rec = "Claude: (анализ отключён)"
        else:
            try:
                resp = client.messages.create(
                    model="claude-haiku-4-5-20251001",
                    max_tokens=200,
                    messages=[{"role": "user", "content": prompt}]
                )
                claude_rec = resp.content[0].text.strip()
            except Exception as e:
                claude_rec = _safe_error(e, "claude positions")

        text = (
            f"{pnl_emoji} <b>{symbol} {direction}</b>\n"
            f"Entry: {entry}  →  Цена: {price}\n"
            f"SL: {sl}   TP: {tp}\n"
            f"P&L: <b>{pnl_pct:+.2f}%</b>  |  Прогресс: {progress:.1f}%  |  До SL: {sl_dist:.2f}%\n"
            f"Открыта: {opened_at}\n\n"
            f"🤖 <b>Claude:</b>\n{claude_rec}"
        )

        # Кнопки управления позицией только для администраторов (ручное исполнение!)
        if admin:
            buttons = [
                [
                    {"text": "✅ WIN",  "callback_data": f"close:{symbol}:WIN"},
                    {"text": "❌ LOSS", "callback_data": f"close:{symbol}:LOSS"},
                ],
                [
                    {"text": "⚙️ BE",   "callback_data": f"be:{symbol}"},
                ],
                [
                    {"text": "➗ 25%",  "callback_data": f"partial:{symbol}:25"},
                    {"text": "➗ 50%",  "callback_data": f"partial:{symbol}:50"},
                    {"text": "➗ 75%",  "callback_data": f"partial:{symbol}:75"},
                ],
            ]
            send_with_inline_buttons(text, buttons, cid)
        else:
            send(text, cid)

    return None


def _handle_close_callback(callback_query, chat_id):
    """
    Обрабатывает нажатие кнопки WIN/LOSS.
    Закрывает позицию, записывает в статистику и логи,
    обновляет сообщение (убирает кнопки).
    """
    from agents.logger import get_open_positions, close_position, update_outcome

    cb_id      = callback_query["id"]
    message_id = callback_query.get("message", {}).get("message_id")
    data       = callback_query.get("data", "")   # "close:BTCUSDT:WIN"

    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "close":
        answer_callback(cb_id, "❓ Неверный формат", alert=True)
        return

    symbol  = parts[1]
    outcome = parts[2]   # WIN или LOSS

    # Проверяем что позиция ещё открыта
    open_pos = get_open_positions()
    pos = next((p for p in open_pos if p["symbol"] == symbol), None)

    if not pos:
        answer_callback(cb_id, f"⚠️ {symbol} уже закрыт или не найден", alert=True)
        if message_id:
            edit_message(chat_id, message_id,
                         f"⚠️ <b>{symbol}</b> — позиция уже закрыта или не найдена")
        return

    # Получаем текущую цену с Binance
    try:
        from binance.client import Client as BClient
        bc    = BClient(BINANCE_API_KEY, BINANCE_SECRET)
        price = float(bc.futures_symbol_ticker(symbol=symbol)["price"])
    except Exception:
        price = pos.get("entry", 0)

    # Сохраняем в статистику и логи
    close_position(symbol, outcome, price, signal_id=pos.get("signal_id"), mode=pos.get("mode"))
    update_outcome(symbol, pos.get("signal_id"), outcome, price)

    # P&L для отчёта
    direction = pos.get("direction") or pos.get("signal", "?")
    entry     = pos.get("entry", 0)
    if direction == "LONG":
        pnl_pct = (price - entry) / entry * 100 if entry else 0
    else:
        pnl_pct = (entry - price) / entry * 100 if entry else 0

    outcome_emoji = "🟢" if outcome == "WIN" else "🔴"
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    # Отвечаем на callback (снимает индикатор загрузки с кнопки)
    answer_callback(cb_id, f"{outcome_emoji} {symbol} закрыт как {outcome}")

    # Редактируем сообщение — убираем кнопки, показываем итог
    if message_id:
        edit_message(
            chat_id, message_id,
            f"{outcome_emoji} <b>{symbol} {direction} — {outcome}</b>\n"
            f"Entry: {entry}  →  Закрыто: {price}\n"
            f"P&L: <b>{pnl_pct:+.2f}%</b>\n"
            f"Закрыто вручную: {now_str}"
        )


def _handle_be_callback(callback_query, chat_id):
    """
    Перевод SL в безубыток (лог/подсказка, без исполнения на бирже).
    """
    from agents.logger import get_open_positions, update_position_sl

    cb_id      = callback_query["id"]
    data       = callback_query.get("data", "")  # "be:BTCUSDT"

    parts = data.split(":")
    if len(parts) != 2 or parts[0] != "be":
        answer_callback(cb_id, "❓ Неверный формат", alert=True)
        return

    symbol = parts[1]
    open_pos = get_open_positions()
    pos = next((p for p in open_pos if p.get("symbol") == symbol), None)
    if not pos:
        answer_callback(cb_id, f"⚠️ {symbol} уже закрыт или не найден", alert=True)
        return

    entry = float(pos.get("entry") or 0)
    direction = pos.get("direction", "")
    if entry <= 0:
        answer_callback(cb_id, "⚠️ Нет entry", alert=True)
        return

    # Безубыток "с учётом комиссий/шума": симметрично логике position_monitor
    if direction == "LONG":
        new_sl = round(entry * 0.999, 8)
    else:
        new_sl = round(entry * 1.001, 8)

    update_position_sl(symbol, new_sl, signal_id=pos.get("signal_id"), mode=pos.get("mode"))
    answer_callback(cb_id, f"⚙️ {symbol}: SL → BE")
    send(f"⚙️ <b>{symbol} {direction}</b> — перевести SL в безубыток\nНовый SL: <b>{new_sl}</b>", chat_id)


def _handle_partial_callback(callback_query, chat_id):
    """
    Частичное закрытие (лог/подсказка, без исполнения на бирже).
    """
    from agents.logger import get_open_positions, add_partial_close

    cb_id = callback_query["id"]
    data  = callback_query.get("data", "")  # "partial:BTCUSDT:50"

    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "partial":
        answer_callback(cb_id, "❓ Неверный формат", alert=True)
        return

    symbol = parts[1]
    try:
        pct = float(parts[2])
    except Exception:
        answer_callback(cb_id, "❓ Неверный процент", alert=True)
        return

    open_pos = get_open_positions()
    pos = next((p for p in open_pos if p.get("symbol") == symbol), None)
    if not pos:
        answer_callback(cb_id, f"⚠️ {symbol} уже закрыт или не найден", alert=True)
        return

    # Текущая цена (если binance недоступен — fallback на entry)
    try:
        from binance.client import Client as BClient
        bc    = BClient(BINANCE_API_KEY, BINANCE_SECRET)
        price = float(bc.futures_symbol_ticker(symbol=symbol)["price"])
    except Exception:
        price = pos.get("entry", 0)

    add_partial_close(symbol, pos.get("signal_id"), pct, price=price, mode=pos.get("mode", "LIVE"))
    answer_callback(cb_id, f"➗ {symbol}: {int(pct)}% logged")
    send(
        f"➗ <b>{symbol} {pos.get('direction','')}</b> — частично закрыть <b>{pct:.0f}%</b>\n"
        f"Цена (для лога): {price}\n"
        f"Действие: закрой {pct:.0f}% вручную на бирже, затем при необходимости нажми BE.",
        chat_id
    )

    # Дополнительное уведомление в чат
    send(
        f"{outcome_emoji} <b>Позиция закрыта вручную</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Пара:    <b>{symbol} {direction}</b>\n"
        f"Entry:   {entry}\n"
        f"Цена:    {price}\n"
        f"P&L:     <b>{pnl_pct:+.2f}%</b>\n"
        f"Итог:    <b>{outcome}</b>\n"
        f"Время:   {now_str}",
        chat_id
    )

    print(f"[Bot] Manual close: {symbol} {outcome} @ {price}")


def cmd_market(use_cache=True):
    """
    Детальный обзор рынка без Claude.
    Разделён на блоки: BTC цена → деривативы → настроение → потоки → новости.
    """
    cached = cache_get("market") if use_cache else None
    if cached:
        return cached
    from agents.market_filter import run as run_mf
    from agents.smart_money import get_all_positions
    from agents.orderflow import collect as collect_of
    from agents.trdr_collector import get_symbol as get_trdr
    from binance.client import Client as BClient

    now_str = datetime.now(timezone.utc).strftime("%d.%m.%Y %H:%M UTC")

    # ── 1. Данные с Binance ───────────────────────────────────
    btc_price = btc_chg = btc_high = btc_low = btc_vol = None
    eth_price = eth_chg = None
    btc_funding = btc_oi = btc_mark = None
    try:
        bc = BClient(BINANCE_API_KEY, BINANCE_SECRET)

        # 24h тикер BTC и ETH
        btc_tick  = bc.futures_ticker(symbol="BTCUSDT")
        eth_tick  = bc.futures_ticker(symbol="ETHUSDT")
        btc_price = float(btc_tick["lastPrice"])
        btc_chg   = float(btc_tick["priceChangePercent"])
        btc_high  = float(btc_tick["highPrice"])
        btc_low   = float(btc_tick["lowPrice"])
        btc_vol   = float(btc_tick["quoteVolume"]) / 1_000_000_000  # в млрд
        eth_price = float(eth_tick["lastPrice"])
        eth_chg   = float(eth_tick["priceChangePercent"])

        # Funding + mark price BTC
        mark_data   = bc.futures_mark_price(symbol="BTCUSDT")
        btc_funding = float(mark_data["lastFundingRate"]) * 100
        btc_mark    = float(mark_data["markPrice"])

        # Open Interest BTC
        oi_data = bc.futures_open_interest(symbol="BTCUSDT")
        btc_oi  = float(oi_data["openInterest"]) * btc_price / 1_000_000_000
    except Exception as e:
        print(f"[market] Binance error: {e}")

    # ── 2. Краткая структура BTC по свечам ───────────────────
    btc_trend_1d = btc_trend_4h = btc_trend_1h = "?"
    btc_ema20_1d = btc_ema20_4h = None
    try:
        import pandas as pd

        def _quick_trend(klines):
            closes = [float(k[4]) for k in klines]
            df = pd.Series(closes)
            ema20 = float(df.ewm(span=20, adjust=False).mean().iloc[-1])
            last  = closes[-1]
            prev5_avg = sum(closes[-6:-1]) / 5
            if last > ema20 * 1.005 and last > prev5_avg:
                return "БЫЧИЙ ↑", round(ema20, 1)
            elif last < ema20 * 0.995 and last < prev5_avg:
                return "МЕДВЕЖИЙ ↓", round(ema20, 1)
            else:
                return "БОКОВИК →", round(ema20, 1)

        k1d = bc.futures_klines(symbol="BTCUSDT", interval="1d", limit=30)
        k4h = bc.futures_klines(symbol="BTCUSDT", interval="4h", limit=30)
        k1h = bc.futures_klines(symbol="BTCUSDT", interval="1h", limit=30)

        btc_trend_1d, btc_ema20_1d = _quick_trend(k1d)
        btc_trend_4h, btc_ema20_4h = _quick_trend(k4h)
        btc_trend_1h, _            = _quick_trend(k1h)
    except Exception:
        pass

    # ── 3. Макро: Fear&Greed, Dominance, ФРС, новости ────────
    macro      = run_mf()
    fg         = macro.get("fear_greed", {})
    dom        = macro.get("btc_dominance", "?")
    fed        = macro.get("fed", {})
    news       = macro.get("news", {})
    news_ai    = macro.get("news_ai", {})
    warnings   = macro.get("warnings", [])

    fg_val   = fg.get("value", "?")
    fg_label = fg.get("label", "?")
    if isinstance(fg_val, int):
        if fg_val >= 75:   fg_emoji = "🤑"
        elif fg_val >= 55: fg_emoji = "😊"
        elif fg_val >= 40: fg_emoji = "😐"
        elif fg_val >= 25: fg_emoji = "😟"
        else:              fg_emoji = "😱"
    else:
        fg_emoji = "😐"

    # Новости: AI-summary (если есть) + сырые заголовки — переводим на русский
    news_lines = []
    ai_sum  = news_ai.get("summary", "")
    ai_rec  = news_ai.get("recommendation", "")
    ai_sent = news_ai.get("sentiment", "")
    if ai_sum:
        sent_emoji = {"BULLISH": "🟢", "BEARISH": "🔴", "NEUTRAL": "⚪"}.get(ai_sent, "⚪")
        rec_emoji  = {"PROCEED": "✅", "CAUTION": "⚠️", "AVOID": "🚫"}.get(ai_rec, "")
        news_lines.append(f"  {sent_emoji} {ai_sent} | {rec_emoji} {ai_rec}")
        news_lines.append(f"  {_translate_ru(ai_sum)[:150]}")

    neg_titles = news.get("negative_titles", [])
    pos_titles = news.get("positive_titles", []) if news.get("positive_titles") else []
    for t in _translate_list(neg_titles[:3]):
        news_lines.append(f"  🔴 {t[:100]}")
    for t in _translate_list(pos_titles[:2]):
        news_lines.append(f"  🟢 {t[:100]}")
    if not news_lines:
        news_lines.append("  ✅ Негативных новостей нет")

    # ── 4. Order Flow BTC ─────────────────────────────────────
    cvd_sig = ob_sig = liq_sig = "?"
    try:
        of = collect_of("BTCUSDT")
        cvd_sig = of.get("cvd", {}).get("signal", "нет данных")
        ob_sig  = of.get("orderbook", {}).get("signal", "нет данных")
        liq_sig = of.get("liquidations", {}).get("signal", "нет данных")
        liq_clusters = of.get("liquidation_clusters", [])
    except Exception:
        liq_clusters = []

    # ── 5. TRDR кросс-биржевые данные BTC ─────────────────────
    trdr_text = ""
    try:
        td = get_trdr("BTCUSDT")
        if td:
            ls      = td.get("longs_shorts")
            obd     = td.get("obd_ratio")
            x_oi    = td.get("open_interest")
            x_liq   = td.get("liquidations")
            x_fund  = td.get("funding")
            ls_trend = td.get("ls_trend") or {}

            parts = []
            if ls is not None:
                crowd = "толпа в лонгах" if ls > 1 else "толпа в шортах"
                ls_dir = ls_trend.get("direction", "")
                trend_sfx = f" → {ls_dir}" if ls_dir and ls_dir != "NEUTRAL" else ""
                parts.append(f"L/S: <b>{ls:.2f}</b> ({crowd}{trend_sfx})")
            if obd is not None:
                parts.append(f"OBD: {obd:+.1f}")
            if x_oi:
                parts.append(f"OI кросс-биржевой: ${x_oi/1e9:.2f}B")
            if x_liq:
                parts.append(f"Liq 24h: ${x_liq/1e6:.0f}M")
            if x_fund is not None:
                parts.append(f"Funding кросс: {x_fund*100:+.4f}%")
            if parts:
                trdr_text = "\n".join(f"  {p}" for p in parts)
    except Exception:
        pass

    # ── 6. Smart Money ────────────────────────────────────────
    lb = get_all_positions()
    btc_lb = lb.get("BTCUSDT", {})
    eth_lb = lb.get("ETHUSDT", {})

    # ── 7. Кластеры ликвидности ───────────────────────────────
    cluster_text = ""
    if liq_clusters:
        lines = []
        for c in liq_clusters[:3]:
            vol_m = c.get("volume_usdt", 0) / 1_000_000
            dom_c = c.get("dominant", "?")
            ctype = "🎯" if c.get("type") == "SWEEP_RECLAIM" else "🧲"
            lines.append(f"  {ctype} ${c['price']:,.0f}  {dom_c}  ${vol_m:.0f}M")
        cluster_text = "\n".join(lines)

    # ── СБОРКА СООБЩЕНИЯ ──────────────────────────────────────
    chg_emoji = "🟢" if (btc_chg or 0) >= 0 else "🔴"
    eth_emoji = "🟢" if (eth_chg or 0) >= 0 else "🔴"

    fed_text = ""
    if fed.get("today"):
        fed_text = "\n\n🏦 <b>⚠️ ЗАСЕДАНИЕ ФРС СЕГОДНЯ</b>"
    elif fed.get("tomorrow"):
        fed_text = "\n\n🏦 ⚠️ Заседание ФРС завтра"

    warn_text = ""
    if warnings:
        warn_text = "\n\n⚠️ " + " | ".join(warnings[:3])

    msg = f"🌐 <b>Обзор рынка</b>  {now_str}\n"
    msg += "━━━━━━━━━━━━━━━━━━━━━━━━\n\n"

    # BTC цена
    msg += "₿ <b>BTC</b>\n"
    if btc_price:
        msg += f"  Цена:  <b>${btc_price:,.0f}</b>  {chg_emoji} {btc_chg:+.2f}% за 24ч\n"
        msg += f"  H/L:   ${btc_high:,.0f} / ${btc_low:,.0f}\n"
        msg += f"  Объём: ${btc_vol:.2f}B за 24ч\n"
        if btc_mark and abs(btc_mark - btc_price) / btc_price > 0.001:
            msg += f"  Mark:  ${btc_mark:,.0f}\n"
    if btc_ema20_1d:
        msg += f"  EMA20 (1D): ${btc_ema20_1d:,.0f}  |  EMA20 (4H): ${btc_ema20_4h:,.0f}\n"
    msg += f"  Тренд: 1D {btc_trend_1d}  4H {btc_trend_4h}  1H {btc_trend_1h}\n"

    # ETH
    if eth_price:
        msg += f"\n{eth_emoji} <b>ETH</b>  ${eth_price:,.2f}  {eth_chg:+.2f}%\n"

    # Деривативы BTC
    msg += "\n📊 <b>Деривативы BTC</b>\n"
    if btc_funding is not None:
        fund_emoji = "🔥" if abs(btc_funding) > 0.05 else ("⚠️" if abs(btc_funding) > 0.02 else "✅")
        msg += f"  Funding:  {fund_emoji} {btc_funding:+.4f}%\n"
    if btc_oi:
        msg += f"  OI (Binance): ${btc_oi:.2f}B\n"

    # Order Flow
    msg += "\n🔄 <b>Order Flow BTC</b>\n"
    msg += f"  CVD:    {cvd_sig}\n"
    msg += f"  Стакан: {ob_sig}\n"
    msg += f"  Ликвидации: {liq_sig}\n"

    if cluster_text:
        msg += f"\n🎯 <b>Кластеры ликвидности</b>\n{cluster_text}\n"

    # TRDR кросс-биржевые
    if trdr_text:
        msg += f"\n🌍 <b>Кросс-биржевые (TRDR)</b>\n{trdr_text}\n"

    # Настроение
    msg += f"\n🧠 <b>Настроение рынка</b>\n"
    msg += f"  {fg_emoji} Fear & Greed: <b>{fg_val} — {fg_label}</b>\n"
    msg += f"  ₿ BTC Dominance: <b>{dom}%</b>\n"
    msg += f"  🏦 Smart Money — BTC: {btc_lb.get('LONG',0)}L/{btc_lb.get('SHORT',0)}S"
    if eth_lb:
        msg += f"  ETH: {eth_lb.get('LONG',0)}L/{eth_lb.get('SHORT',0)}S"

    # Новости
    msg += f"\n\n📰 <b>Новости</b>\n"
    msg += "\n".join(news_lines)

    msg += fed_text
    msg += warn_text

    cache_set("market", msg)
    return msg


def cmd_analyze(symbol_input):
    """Анализ конкретной пары по запросу"""
    from agents.data_collector import collect
    from agents.context_analyzer import build_context
    from agents.market_filter import run as run_mf
    from agents.smart_money import get_all_positions, get_symbol_sentiment
    from agents.analyst import analyze
    from agents.scoring import calculate_score
    from agents.logger import format_history_for_claude
    from agents.orderflow import collect as collect_of

    # Нормализуем и валидируем символ
    sym = _validate_symbol(symbol_input[:20])
    if not sym:
        return "❌ Неверный символ. Пример: /analyze BTC"

    send(f"🔍 Анализирую {_escape_html(sym)}...")

    try:
        data    = collect(sym)
        if not data:
            return f"❌ Не удалось получить данные для {sym}"

        ctx     = build_context(data)
        macro   = run_mf()
        ctx["fear_greed"]    = macro.get("fear_greed")
        ctx["btc_dominance"] = macro.get("btc_dominance")

        lb      = get_all_positions()
        lb_s    = get_symbol_sentiment(sym, lb)
        hist    = format_history_for_claude(sym)
        of_data = collect_of(sym)

        analysis = analyze(ctx, macro, lb_s, hist, of_data)
        score, breakdown = calculate_score(ctx, analysis, lb_s, macro, of_data)

        sig      = analysis.get("signal", "NO TRADE")
        strategy = analysis.get("strategy", "")
        entry    = analysis.get("entry")
        sl_val   = analysis.get("sl")
        tp_val   = analysis.get("tp")
        rr       = analysis.get("rr")
        conf     = analysis.get("confidence", "LOW")
        reason   = analysis.get("reasoning", "")

        emoji = "🟢" if sig == "LONG" else ("🔴" if sig == "SHORT" else "⚪")

        # Структуры по TF
        tfs = ctx["timeframes"]
        tf_text = "  ".join([
            f"{tf.upper()}:{tfs[tf]['structure'][:3]}"
            for tf in ["1w","1d","4h","1h","15m"]
        ])

        msg = (
            f"{emoji} <b>{sym} — {sig}</b>  Score: {score}/100\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📊 {strategy}\n"
            f"💰 Цена: {data['current_price']}\n"
            f"📈 TF: {tf_text}\n\n"
        )

        if sig != "NO TRADE" and entry:
            msg += (
                f"🎯 Entry: {entry}\n"
                f"🛑 SL:    {sl_val}\n"
                f"✅ TP:    {tp_val}\n"
                f"⚖️ R:R:   {rr}\n\n"
            )

        msg += (
            f"🔍 {reason[:300]}\n\n"
            f"🎚 Уверенность: {conf}"
        )

        return msg

    except Exception as e:
        return _safe_error(e, f"cmd_analyze {sym}")


def cmd_stats(use_cache=True):
    """Статистика winrate"""
    cached = cache_get("stats") if use_cache else None
    if cached:
        return cached
    from agents.logger import get_stats, _load
    import os

    # Статистика по всем парам
    stats = get_stats()

    # По каждой паре отдельно
    log_dir = "logs/signals"
    pair_stats = []

    if os.path.exists(log_dir):
        for fname in sorted(os.listdir(log_dir)):
            if not fname.endswith(".json"):
                continue
            sym   = fname.replace(".json", "")
            s     = get_stats(sym)
            total = s.get("total", 0)
            if total > 0:
                pair_stats.append((sym, s))

    by_strat = stats.get("by_strategy", {})
    strat_text = ""
    for s, v in by_strat.items():
        t  = v["wins"] + v["losses"]
        wr = round(v["wins"]/t*100, 1) if t else 0
        strat_text += f"  • {s}: {v['wins']}W/{v['losses']}L ({wr}%)\n"

    pairs_text = ""
    for sym, s in pair_stats[:8]:
        wr = s.get("winrate", 0)
        t  = s.get("total", 0)
        pairs_text += f"  {sym}: {s.get('wins',0)}W/{s.get('losses',0)}L ({wr}%) [{t} сигн]\n"

    msg = (
        f"📊 <b>Статистика системы</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Всего сигналов: {stats.get('total', 0)}\n"
        f"Завершено: {stats.get('wins', 0)}W / {stats.get('losses', 0)}L\n"
        f"Winrate: <b>{stats.get('winrate', 0)}%</b>\n"
        f"Средний R:R: {stats.get('avg_rr', 0)}\n\n"
        f"<b>По стратегиям:</b>\n{strat_text or '  нет данных'}\n"
        f"<b>По парам:</b>\n{pairs_text or '  нет данных'}"
    )
    cache_set("stats", msg)
    return msg


def cmd_signals(use_cache=True):
    """Последние 10 сигналов"""
    cached = cache_get("signals") if use_cache else None
    if cached:
        return cached
    from agents.logger import _load
    import os

    log_dir = "logs/signals"
    all_sigs = []

    if os.path.exists(log_dir):
        for fname in os.listdir(log_dir):
            if fname.endswith(".json"):
                with open(f"{log_dir}/{fname}", encoding="utf-8") as f:
                    try:
                        all_sigs.extend(json.load(f))
                    except Exception:
                        pass

    all_sigs.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
    recent = [s for s in all_sigs if s.get("signal") != "NO TRADE"][:10]

    if not recent:
        return "📋 Нет сигналов в истории"

    lines = ["📋 <b>Последние сигналы</b>\n━━━━━━━━━━━━━━━━━━━━━━━━"]
    for s in recent:
        outcome = s.get("outcome")
        emoji   = "🟢" if outcome == "WIN" else ("🔴" if outcome == "LOSS" else "⏳")
        sig     = s.get("signal", "?")
        score   = s.get("score", 0)
        ts      = (s.get("timestamp") or "")[:16]
        lines.append(
            f"{emoji} {ts} | {s['symbol']} {sig} | "
            f"score:{score} | {outcome or 'ожидает'}"
        )

    result = "\n".join(lines)
    cache_set("signals", result)
    return result


def cmd_insights():
    """Выводы самоанализа системы"""
    from agents.self_analyzer import load_latest_insights
    return f"🔬 <b>Самоанализ системы</b>\n━━━━━━━━━━━━━━━━━━━━━━━━\n{load_latest_insights()}"


def cmd_report():
    """Полный отчёт по последним 20 сделкам прямо в чате"""
    import os

    log_dir  = "logs/signals"
    all_sigs = []

    if os.path.exists(log_dir):
        for fname in os.listdir(log_dir):
            if fname.endswith(".json"):
                with open(f"{log_dir}/{fname}", encoding="utf-8") as f:
                    try:
                        all_sigs.extend(json.load(f))
                    except Exception:
                        pass

    trades = [s for s in all_sigs if s.get("signal") in ("LONG", "SHORT")]
    trades.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
    trades = trades[:20]

    if not trades:
        return "📊 Нет сделок в истории"

    completed = [t for t in trades if t.get("outcome") in ("WIN", "LOSS")]
    wins      = [t for t in completed if t["outcome"] == "WIN"]
    losses    = [t for t in completed if t["outcome"] == "LOSS"]
    pending   = [t for t in trades if not t.get("outcome")]

    total_rr = sum(t.get("pnl_rr") or 0 for t in completed if t.get("pnl_rr"))
    avg_rr   = round(total_rr / len(completed), 2) if completed else 0
    winrate  = round(len(wins) / len(completed) * 100, 1) if completed else 0

    best  = max(completed, key=lambda x: x.get("pnl_rr") or -99) if completed else None
    worst = min(completed, key=lambda x: x.get("pnl_rr") or 99)  if completed else None

    strat_stats = {}
    for t in completed:
        s = t.get("strategy", "?")
        if s not in strat_stats:
            strat_stats[s] = {"w": 0, "l": 0}
        key = "w" if t["outcome"] == "WIN" else "l"
        strat_stats[s][key] += 1

    strat_lines = ""
    for s, v in strat_stats.items():
        total_s = v["w"] + v["l"]
        wr_s    = round(v["w"] / total_s * 100, 0) if total_s else 0
        strat_lines += "  " + s[:15] + ": " + str(v["w"]) + "W/" + str(v["l"]) + "L (" + str(int(wr_s)) + "%)\n"

    lines = [
        "📊 <b>ОТЧЁТ ПО СДЕЛКАМ</b> (последние 20)",
        "━━━━━━━━━━━━━━━━━━━━━━━━",
        "Завершено:  " + str(len(completed)) + " | WIN: " + str(len(wins)) + " | LOSS: " + str(len(losses)),
        "Winrate:    <b>" + str(winrate) + "%</b>",
        "Avg R:R:    <b>" + str(avg_rr) + "</b>",
        "В ожидании: " + str(len(pending)),
    ]

    if best:
        lines.append("🏆 Лучшая: " + str(best.get("symbol")) + " " + str(best.get("signal")) + " R:R " + str(best.get("pnl_rr", "?")))
    if worst:
        lines.append("💀 Худшая: " + str(worst.get("symbol")) + " " + str(worst.get("signal")) + " R:R " + str(worst.get("pnl_rr", "?")))
    if strat_lines:
        lines.append("\n📈 <b>По стратегиям:</b>\n" + strat_lines.rstrip())

    lines.append("\n<b>═══ ИСТОРИЯ СДЕЛОК ═══</b>")

    for i, t in enumerate(trades, 1):
        outcome   = t.get("outcome")
        pnl_rr    = t.get("pnl_rr")
        score     = t.get("score", 0)
        entry     = t.get("entry")
        sl        = t.get("sl")
        tp        = t.get("tp")
        rr        = t.get("rr")
        strategy  = t.get("strategy", "?")[:12]
        ts        = t.get("timestamp") or ""
        date_str  = ts[:10] if ts else "?"
        time_str  = ts[11:16] if len(ts) > 16 else "?"
        close_px  = t.get("outcome_price")
        close_ts  = t.get("outcome_time") or ""
        close_str = close_ts[11:16] if len(close_ts) > 16 else "—"
        out_emoji = "🟢" if outcome == "WIN" else ("🔴" if outcome == "LOSS" else "⏳")
        sig_emoji = "▲" if t.get("signal") == "LONG" else "▼"

        lines.append("\n" + str(i) + ". " + out_emoji + " " + date_str + " " + time_str + " | <b>" + str(t.get("symbol")) + " " + sig_emoji + "</b> | Score:" + str(score))
        lines.append("   📌 " + strategy + " | Entry:" + str(entry) + " → Close:" + str(close_px or "—"))
        lines.append("   SL:" + str(sl) + " TP:" + str(tp) + " R:R:" + str(rr))
        if outcome in ("WIN", "LOSS"):
            pnl_str = ("+%.2fR" % pnl_rr) if pnl_rr else "?"
            lines.append("   Закрыто: " + close_str + " | P&L: <b>" + pnl_str + "</b> | " + outcome)
        else:
            lines.append("   Статус: ожидает")

    return "\n".join(lines)


def cmd_approve(args):
    """
    /approve CHAT_ID [DAYS]
    Активирует платный доступ для пользователя на DAYS дней (по умолчанию 30).
    """
    from datetime import timedelta
    parts = args.strip().split()
    if not parts:
        return "❌ Использование: /approve 123456789 30"
    target_id = parts[0]
    days      = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 30

    subs = _load_subscribers()
    if target_id not in subs:
        subs[target_id] = {
            "username":      "",
            "subscribed_at": datetime.now(timezone.utc).isoformat(),
            "trial_until":   None,
            "paid_until":    None,
            "status":        "active",
        }
    paid_until = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
    subs[target_id]["paid_until"] = paid_until
    subs[target_id]["status"]     = "active"
    _save_subscribers(subs)

    send(
        f"✅ <b>Доступ активирован!</b>\n\n"
        f"Подписка активна до <b>{paid_until[:10]}</b>.\n"
        f"Все сигналы и команды доступны.",
        chat_id=target_id,
    )
    uname = subs[target_id].get("username") or target_id
    return f"✅ Доступ активирован для @{uname} ({target_id}) на {days} дн. до {paid_until[:10]}"


def cmd_revoke(args):
    """
    /revoke CHAT_ID
    Немедленно отзывает доступ пользователя.
    """
    target_id = args.strip()
    if not target_id:
        return "❌ Использование: /revoke 123456789"
    subs = _load_subscribers()
    if target_id not in subs:
        return f"❌ Пользователь {target_id} не найден"
    subs[target_id]["paid_until"]  = None
    subs[target_id]["trial_until"] = None
    subs[target_id]["status"]      = "expired"
    _save_subscribers(subs)
    send(
        "❌ <b>Доступ приостановлен.</b>\n"
        "Для продления подписки свяжись с администратором.",
        chat_id=target_id,
    )
    uname = subs[target_id].get("username") or target_id
    return f"❌ Доступ отозван у @{uname} ({target_id})"


def check_trial_expiry():
    """
    Проверяет подписчиков чей триал истекает завтра — отправляет предупреждение.
    Вызывается один раз в день из polling loop.
    """
    from datetime import timedelta
    subs     = _load_subscribers()
    now      = datetime.now(timezone.utc)
    tomorrow = (now + timedelta(days=1)).isoformat()
    now_iso  = now.isoformat()

    for cid, info in subs.items():
        trial_until = info.get("trial_until")
        paid_until  = info.get("paid_until")
        # Пропускаем у кого есть платная подписка
        if paid_until and paid_until > now_iso:
            continue
        # Предупреждаем если триал истекает в течение суток
        if trial_until and now_iso < trial_until <= tomorrow:
            send(
                "⏰ <b>Пробный период заканчивается завтра</b>\n\n"
                "Твой бесплатный доступ заканчивается через 24 часа.\n"
                "Для продолжения получения сигналов оформи подписку — "
                "нажми кнопку ниже или напиши администратору.",
                chat_id=cid,
            )


# ─── ПЛАТЁЖНАЯ СИСТЕМА (USDT TRC20) ─────────────────────────

def _load_used_txids():
    try:
        if os.path.exists(USED_TXIDS_FILE):
            with open(USED_TXIDS_FILE, "r", encoding="utf-8") as f:
                return set(json.load(f))
    except Exception:
        pass
    return set()


def _save_used_txid(txid):
    txids = _load_used_txids()
    txids.add(txid.strip())
    os.makedirs(os.path.dirname(USED_TXIDS_FILE), exist_ok=True)
    with open(USED_TXIDS_FILE, "w", encoding="utf-8") as f:
        json.dump(list(txids), f)


def _verify_tron_tx(txid):
    """
    Проверяет транзакцию USDT TRC20 через TronGrid API (без ключа).
    Возвращает (ok, amount_usdt, error_msg).
    """
    txid = txid.strip()

    # 1. Статус транзакции
    try:
        r = requests.get(
            f"https://api.trongrid.io/v1/transactions/{txid}",
            headers={"Accept": "application/json"},
            timeout=10,
        )
        if r.status_code == 404:
            return False, 0, "❌ Транзакция не найдена. Проверь TXID."
        data = r.json().get("data", [])
        if not data:
            return False, 0, "❌ Транзакция не найдена."
        tx  = data[0]
        ret = tx.get("ret", [{}])
        if not ret or ret[0].get("contractRet") != "SUCCESS":
            return False, 0, (
                "⏳ Транзакция ещё не подтверждена.\n"
                "Подожди 1–2 минуты и отправь TXID снова."
            )
    except Exception:
        return False, 0, "❌ Ошибка связи с TronGrid. Попробуй через минуту."

    # 2. События TRC20 (Transfer)
    try:
        r = requests.get(
            f"https://api.trongrid.io/v1/transactions/{txid}/events",
            headers={"Accept": "application/json"},
            timeout=10,
        )
        events = r.json().get("data", [])
    except Exception:
        return False, 0, "❌ Ошибка получения событий транзакции."

    for event in events:
        if (event.get("contract_address") == _USDT_CONTRACT and
                event.get("event_name") == "Transfer"):
            result  = event.get("result", {})
            to_addr = result.get("to", "")
            value   = int(result.get("value", 0))
            if to_addr == USDT_WALLET:
                return True, value / 1_000_000, ""

    return False, 0, (
        f"❌ Перевод на наш кошелёк не найден.\n\n"
        f"Убедись:\n"
        f"• Адрес: <code>{USDT_WALLET}</code>\n"
        f"• Сеть: TRC20\n"
        f"• Сумма: не менее ${SUBSCRIPTION_PRICE_USDT:.0f} USDT"
    )


def cmd_pay(chat_id):
    """Инструкция по оплате подписки."""
    if not USDT_WALLET:
        return "❌ Оплата временно недоступна. Свяжись с администратором."

    status = get_access_status(chat_id)
    if status == "active":
        subs       = _load_subscribers()
        paid_until = subs.get(str(chat_id), {}).get("paid_until", "")[:10]
        return f"✅ У тебя активная подписка до <b>{paid_until}</b>."

    trial_line = ""
    if status == "trial":
        subs        = _load_subscribers()
        trial_until = subs.get(str(chat_id), {}).get("trial_until", "")[:10]
        trial_line  = f"⏳ Пробный период до {trial_until}.\n\n"

    return (
        f"💳 <b>Оплата подписки</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"{trial_line}"
        f"Срок:      <b>{SUBSCRIPTION_DAYS} дней</b>\n"
        f"Стоимость: <b>${SUBSCRIPTION_PRICE_USDT:.0f} USDT</b>\n\n"
        f"📤 <b>Переведи USDT на адрес:</b>\n"
        f"<code>{USDT_WALLET}</code>\n\n"
        f"⚠️ Сеть: только <b>TRC20</b> (Tron Network)\n\n"
        f"После перевода отправь хеш транзакции <b>сюда в чат</b>:\n"
        f"<code>/txid ХЕШ_ТРАНЗАКЦИИ</code>\n\n"
        f"Где взять хеш: открой кошелёк → история транзакций → нажми на перевод → скопируй Transaction ID (TXID).\n\n"
        f"Подписка активируется автоматически (~1 минута)."
    )


def cmd_txid(txid_input, chat_id):
    """Проверяет TXID и при успехе автоматически активирует подписку."""
    from datetime import timedelta

    txid = txid_input.strip()
    if not txid or len(txid) < 20:
        return "❌ Укажи корректный хеш: /txid abc123..."

    if not USDT_WALLET:
        return "❌ Оплата временно недоступна."

    # Защита от повторного использования
    if txid in _load_used_txids():
        return "❌ Этот TXID уже был использован."

    ok, amount, err = _verify_tron_tx(txid)
    if not ok:
        return err

    # Проверяем сумму
    if amount < SUBSCRIPTION_PRICE_USDT:
        return (
            f"❌ Сумма перевода ${amount:.2f} USDT меньше требуемой "
            f"${SUBSCRIPTION_PRICE_USDT:.0f} USDT."
        )

    # Активируем подписку
    _save_used_txid(txid)
    subs = _load_subscribers()
    if str(chat_id) not in subs:
        subs[str(chat_id)] = {
            "username":      "",
            "subscribed_at": datetime.now(timezone.utc).isoformat(),
            "trial_until":   None,
            "paid_until":    None,
            "status":        "active",
        }
    paid_until = (datetime.now(timezone.utc) + timedelta(days=SUBSCRIPTION_DAYS)).isoformat()
    subs[str(chat_id)]["paid_until"] = paid_until
    subs[str(chat_id)]["status"]     = "active"
    subs[str(chat_id)]["last_txid"]  = txid
    _save_subscribers(subs)

    # Уведомление администраторам
    uname = subs[str(chat_id)].get("username") or chat_id
    for aid in ADMIN_IDS:
        send(
            f"💰 <b>Оплата получена</b>\n"
            f"Пользователь: @{uname} ({chat_id})\n"
            f"Сумма: ${amount:.2f} USDT\n"
            f"TXID: <code>{txid}</code>\n"
            f"До: {paid_until[:10]}",
            chat_id=str(aid),
        )

    return (
        f"✅ <b>Оплата подтверждена!</b>\n\n"
        f"Получено: <b>${amount:.2f} USDT</b>\n"
        f"Подписка активна до: <b>{paid_until[:10]}</b>\n\n"
        f"Добро пожаловать! Все сигналы и команды доступны."
    )


def cmd_subs():
    """Список подписчиков — только для администраторов."""
    subs = _load_subscribers()
    if not subs:
        return "👥 Подписчиков нет."
    lines = [f"👥 <b>Подписчики ({len(subs)})</b>\n━━━━━━━━━━━━━━━━━━━━━━━━"]
    for cid, info in subs.items():
        uname = info.get("username") or "без имени"
        since = (info.get("subscribed_at") or "")[:10]
        lines.append(f"  {cid}  @{uname}  с {since}")
    admin_ids = [str(a) for a in ADMIN_IDS]
    lines.append(f"\n👑 Администраторы: {', '.join(admin_ids)}")
    return "\n".join(lines)


def cmd_broadcast(text, sender_chat_id=None):
    """
    Рассылка сообщения всем подписчикам.
    Батчами по 25 сообщений с паузой 1 сек между батчами.
    Только для администраторов.
    """
    if not text or not text.strip():
        return "❌ Укажи текст рассылки: /broadcast Текст сообщения"

    all_ids  = get_all_subscribers()
    total    = len(all_ids)
    sent     = 0
    failed   = 0
    msg_text = f"📢 <b>Рассылка</b>\n━━━━━━━━━━━━━━━━━━━━━━━━\n{_escape_html(text)}"

    for i, cid in enumerate(all_ids):
        if cid == str(sender_chat_id):   # не дублируем отправителю
            continue
        try:
            send(msg_text, chat_id=cid)
            sent += 1
        except Exception:
            failed += 1
        if (i + 1) % 25 == 0:
            time.sleep(1)

    return (
        f"✅ <b>Рассылка завершена</b>\n"
        f"Всего получателей: {total}\n"
        f"Отправлено: {sent}\n"
        f"Ошибок: {failed}"
    )


def cmd_pause():
    set_pause(True)
    return "⏸ <b>Система на паузе</b>\nНовые сигналы не будут отправляться.\nДля возобновления: /resume"


def cmd_resume():
    set_pause(False)
    return "▶️ <b>Система возобновлена</b>\nНовые сигналы будут отправляться."


def cmd_close(args, chat_id=None):
    """
    /close без аргументов — показывает список открытых позиций с кнопками WIN/LOSS.
    /close BTC WIN    — совместимость с текстовым форматом (legacy).
    """
    from agents.logger import get_open_positions, close_position, update_outcome

    cid = chat_id or TELEGRAM_CHAT_ID

    # ── Текстовый формат: /close BTC WIN ──────────────────────
    if args and args.strip():
        parts = args.strip().upper().split()
        if len(parts) >= 2:
            sym_input = parts[0]
            outcome   = parts[1]
            if outcome not in ("WIN", "LOSS"):
                return "❌ OUTCOME должен быть WIN или LOSS"
            sym      = sym_input if sym_input.endswith("USDT") else sym_input + "USDT"
            open_pos = get_open_positions()
            pos      = next((p for p in open_pos if p["symbol"] == sym), None)
            if not pos:
                return f"❌ Нет открытой позиции по {sym}"
            try:
                from binance.client import Client as BClient
                bc    = BClient(BINANCE_API_KEY, BINANCE_SECRET)
                price = float(bc.futures_symbol_ticker(symbol=sym)["price"])
            except Exception:
                price = pos.get("entry", 0)
            close_position(sym, outcome, price, signal_id=pos.get("signal_id"), mode=pos.get("mode"))
            update_outcome(sym, pos.get("signal_id"), outcome, price)
            emoji = "🟢" if outcome == "WIN" else "🔴"
            return (
                f"{emoji} <b>{sym} закрыт как {outcome}</b>\n"
                f"Цена закрытия: {price}\n"
                f"Entry был: {pos.get('entry')}"
            )
        return "❌ Использование: /close BTC WIN  или  /close ETH LOSS"

    # ── Без аргументов — интерактивный выбор позиции ──────────
    open_pos = get_open_positions()

    if not open_pos:
        send("📂 <b>Нет открытых позиций</b>", cid)
        return None

    # Получаем текущие цены и показываем каждую позицию с кнопками
    try:
        from binance.client import Client as BClient
        bc = BClient(BINANCE_API_KEY, BINANCE_SECRET)
    except Exception:
        bc = None

    send("🔴 <b>Закрыть позицию</b>\nВыбери позицию и нажми WIN/LOSS, или используй BE/Partial:", cid)

    for pos in open_pos:
        symbol    = pos["symbol"]
        direction = pos.get("direction") or pos.get("signal", "?")
        entry     = pos.get("entry", 0)
        sl        = pos.get("sl", 0)
        tp        = pos.get("tp", 0)
        opened_at = pos.get("opened_at", "?")[:16]

        try:
            price = float(bc.futures_symbol_ticker(symbol=symbol)["price"]) if bc else entry
        except Exception:
            price = entry

        if direction == "LONG":
            pnl_pct = (price - entry) / entry * 100 if entry else 0
        else:
            pnl_pct = (entry - price) / entry * 100 if entry else 0

        pnl_emoji = "🟢" if pnl_pct > 0 else "🔴"

        text = (
            f"{pnl_emoji} <b>{symbol} {direction}</b>\n"
            f"Entry: {entry}  →  Цена сейчас: <b>{price}</b>\n"
            f"SL: {sl}   TP: {tp}\n"
            f"P&L: <b>{pnl_pct:+.2f}%</b>  |  Открыта: {opened_at}"
        )
        buttons = [
            [
                {"text": "✅ WIN",  "callback_data": f"close:{symbol}:WIN"},
                {"text": "❌ LOSS", "callback_data": f"close:{symbol}:LOSS"},
            ],
            [
                {"text": "⚙️ BE",   "callback_data": f"be:{symbol}"},
            ],
            [
                {"text": "➗ 25%",  "callback_data": f"partial:{symbol}:25"},
                {"text": "➗ 50%",  "callback_data": f"partial:{symbol}:50"},
                {"text": "➗ 75%",  "callback_data": f"partial:{symbol}:75"},
            ],
        ]
        send_with_inline_buttons(text, buttons, cid)

    return None


# ─── MAIN POLLING LOOP ─────────────────────────────────────

# Команды только для администраторов
_ADMIN_COMMANDS = {"/analyze", "/close", "/pause", "/resume",
                   "/insights", "/report", "/subs", "/broadcast",
                   "/approve", "/revoke"}

# Публичные команды (доступны всем — подписчикам и даже без подписки)
_PUBLIC_COMMANDS = {"/market", "/signals", "/positions", "/stats",
                    "/status", "/help", "/start", "/stop", "/pay", "/txid"}


# Маппинг текста кнопок → команды
_BUTTON_MAP = {
    "🌐 рынок":        "/market",
    "📋 сигналы":      "/signals",
    "📂 позиции":      "/positions",
    "📊 статистика":   "/stats",
    "✅ статус":       "/status",
    "💳 оплата":       "/pay",
    "❓ помощь":       "/help",
    "🔍 анализ":       "/analyze",
    "❌ закрыть":      "/close",
    "📊 отчёт":        "/report",
    "🔬 самоанализ":   "/insights",
    "⏸ пауза":        "/pause",
    "▶️ продолжить":   "/resume",
    "👥 подписчики":   "/subs",
}


def _extract_command(msg):
    """Извлекает (command, args) из сообщения Telegram."""
    text     = msg.get("text", "").strip()
    entities = msg.get("entities", [])
    command  = ""
    args     = ""

    for entity in entities:
        if entity.get("type") == "bot_command":
            ent_offset = entity["offset"]
            ent_length = entity["length"]
            command    = text[ent_offset:ent_offset + ent_length].lower().split("@")[0]
            args       = text[ent_offset + ent_length:].strip()
            return command, args

    # Проверяем текстовые кнопки (русские названия)
    mapped = _BUTTON_MAP.get(text.lower())
    if mapped:
        return mapped, ""

    # Fallback — если есть слэш
    slash_idx = text.find("/")
    if slash_idx == -1:
        return "", ""
    parts   = text[slash_idx:].split(maxsplit=1)
    command = parts[0].lower().split("@")[0]
    args    = parts[1] if len(parts) > 1 else ""
    return command, args


def _dispatch(command, args, chat_id):
    """
    Маршрутизирует команду с учётом ролей, кэша и rate limit.
    Возвращает строку-ответ или None (если команда отправляет сама).
    """
    # /start, /stop, /pay, /txid — не требуют активной подписки
    if command == "/start":
        return cmd_start(chat_id)
    if command == "/stop":
        return cmd_stop(chat_id)
    if command == "/pay":
        return cmd_pay(chat_id)
    if command == "/txid":
        if not args:
            return "❌ Укажи хеш транзакции: /txid abc123..."
        return cmd_txid(args, chat_id)

    # Неизвестная команда — всем показываем
    if command not in _ADMIN_COMMANDS and command not in _PUBLIC_COMMANDS:
        return f"❓ Неизвестная команда: {command}\nОтправь /help"

    # Проверка доступа
    status = get_access_status(chat_id)
    if status == "none":
        return (
            "🤖 <b>Trading Bot</b>\n\n"
            "Для получения сигналов нажми /start\n"
            "Первые 2 дня — бесплатно 🎁"
        )
    if status == "expired":
        # Сообщение с кнопкой — отправляем напрямую и возвращаем None
        send_with_inline_buttons(
            "⏰ <b>Подписка истекла</b>\n\n"
            "Твой пробный период или подписка закончились.\n"
            "Для продолжения получения сигналов оформи подписку.",
            buttons=[[{"text": "💳 Оформить подписку", "callback_data": "pay:request"}]],
            chat_id=chat_id,
        )
        return None

    # Проверка прав для admin-команд
    if command in _ADMIN_COMMANDS and not is_admin(chat_id):
        return "🔒 Эта команда доступна только администраторам."

    # Rate limiting
    if not check_rate_limit(chat_id, command):
        cooldown = RATE_LIMITS.get(command, 5)
        return f"⏳ Подожди {cooldown} сек. перед повторным запросом."

    # ── Публичные команды (из кэша) ───────────────────────────
    if command == "/help":
        return cmd_help(chat_id)
    if command == "/status":
        return cmd_status(use_cache=not is_admin(chat_id))
    if command == "/market":
        if is_admin(chat_id):
            send("⏳ Собираю данные...", chat_id)
        return cmd_market(use_cache=not is_admin(chat_id))
    if command == "/signals":
        return cmd_signals(use_cache=not is_admin(chat_id))
    if command == "/stats":
        return cmd_stats(use_cache=not is_admin(chat_id))
    if command == "/positions":
        send("⏳ Собираю данные...", chat_id)
        cmd_positions(chat_id)
        return None

    # ── Admin-only команды (реальные запросы) ─────────────────
    if command == "/analyze":
        if not args:
            return "❌ Укажи пару: /analyze BTC"
        send("⏳ Анализирую...", chat_id)
        return cmd_analyze(args)
    if command == "/close":
        cmd_close(args, chat_id)
        return None
    if command == "/pause":
        return cmd_pause()
    if command == "/resume":
        return cmd_resume()
    if command == "/insights":
        return cmd_insights()
    if command == "/report":
        return cmd_report()
    if command == "/subs":
        return cmd_subs()
    if command == "/broadcast":
        return cmd_broadcast(args, sender_chat_id=chat_id)
    if command == "/approve":
        return cmd_approve(args)
    if command == "/revoke":
        return cmd_revoke(args)

    return f"❓ Неизвестная команда: {command}\nОтправь /help"


def run():
    print("[Bot] Starting Telegram bot polling...")
    set_bot_commands()
    send("🤖 <b>Bot запущен</b>\nОтправь /help для списка команд\n\nКнопки меню доступны внизу экрана 👇", with_keyboard=True)

    offset         = 0
    _last_expiry_check = ""   # дата последней проверки триалов "YYYY-MM-DD"

    while True:
        try:
            # Раз в день проверяем истекающие триалы
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if today != _last_expiry_check:
                _last_expiry_check = today
                try:
                    check_trial_expiry()
                except Exception as e:
                    print(f"[Bot] Trial expiry check error: {e}")

            updates = get_updates(offset)

            for update in updates:
                offset = update["update_id"] + 1

                # ── Inline-кнопки (callback_query) ────────────────
                callback = update.get("callback_query")
                if callback:
                    cb_chat_id = str(callback.get("message", {})
                                              .get("chat", {})
                                              .get("id", ""))
                    cb_data    = callback.get("data", "")

                    if cb_data.startswith("pay:"):
                        # Пользователь нажал «Оформить подписку» — показываем инструкцию
                        answer_callback(callback["id"])
                        send(cmd_pay(cb_chat_id), chat_id=cb_chat_id)
                    elif cb_data.startswith("be:") and is_admin(cb_chat_id):
                        try:
                            _handle_be_callback(callback, cb_chat_id)
                        except Exception as e:
                            print(f"[Bot] Callback error: {e}")
                            answer_callback(callback["id"], "❌ Ошибка", alert=True)
                    elif cb_data.startswith("be:"):
                        answer_callback(callback["id"],
                                        "🔒 Только администратор может менять SL",
                                        alert=True)
                    elif cb_data.startswith("partial:") and is_admin(cb_chat_id):
                        try:
                            _handle_partial_callback(callback, cb_chat_id)
                        except Exception as e:
                            print(f"[Bot] Callback error: {e}")
                            answer_callback(callback["id"], "❌ Ошибка", alert=True)
                    elif cb_data.startswith("partial:"):
                        answer_callback(callback["id"],
                                        "🔒 Только администратор может отмечать частичное закрытие",
                                        alert=True)
                    elif cb_data.startswith("close:") and is_admin(cb_chat_id):
                        try:
                            _handle_close_callback(callback, cb_chat_id)
                        except Exception as e:
                            print(f"[Bot] Callback error: {e}")
                            answer_callback(callback["id"], "❌ Ошибка", alert=True)
                    elif cb_data.startswith("close:"):
                        answer_callback(callback["id"],
                                        "🔒 Только администратор может закрывать позиции",
                                        alert=True)
                    else:
                        answer_callback(callback["id"])
                    continue

                # ── Текстовые сообщения ────────────────────────────
                msg = update.get("message", {})
                if not msg:
                    continue

                chat_id  = str(msg.get("chat", {}).get("id", ""))
                username = msg.get("from", {}).get("username", "")

                command, args = _extract_command(msg)
                if not command:
                    continue

                print(f"[Bot] Command: {command} args: {args!r} from: {chat_id}")

                # Обрабатываем /start отдельно — нужен username
                if command == "/start":
                    reply = cmd_start(chat_id, username)
                    send(reply, chat_id, with_keyboard=True)
                    continue

                try:
                    reply = _dispatch(command, args, chat_id)
                except Exception as e:
                    print(f"[Bot] Error: {e}")
                    reply = _safe_error(e, command)

                if reply:
                    send(reply, chat_id, with_keyboard=True)

        except KeyboardInterrupt:
            print("[Bot] Stopped")
            break
        except Exception as e:
            print(f"[Bot] Error: {e}")
            time.sleep(5)


if __name__ == "__main__":
    run()
