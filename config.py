# ============================================================
# TRADING FINAL — CONFIG
# Все ключи и настройки в одном месте
# ============================================================

# --- API KEYS (используй переменные окружения!) ---
import os
from dotenv import load_dotenv

# Загружаем переменные из .env файла
load_dotenv()

ANTHROPIC_API_KEY   = os.getenv("ANTHROPIC_API_KEY", "")
BINANCE_API_KEY     = os.getenv("BINANCE_API_KEY", "")
BINANCE_SECRET      = os.getenv("BINANCE_SECRET", "")
TELEGRAM_BOT_TOKEN  = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID    = os.getenv("TELEGRAM_CHAT_ID", "")

# Список chat_id администраторов (через запятую в .env: ADMIN_IDS=123456,789012)
# Если не задан — главным админом считается TELEGRAM_CHAT_ID
_admin_raw = os.getenv("ADMIN_IDS", "")
ADMIN_IDS = (
    [a.strip() for a in _admin_raw.split(",") if a.strip()]
    if _admin_raw else
    [TELEGRAM_CHAT_ID]
)
CRYPTOPANIC_API_KEY = os.getenv("CRYPTOPANIC_API_KEY", "")
COINMARKETCAP_API_KEY = os.getenv("COINMARKETCAP_API_KEY", "")

# --- ОПЛАТА ---
USDT_WALLET              = os.getenv("USDT_WALLET", "")
SUBSCRIPTION_PRICE_USDT  = float(os.getenv("SUBSCRIPTION_PRICE_USDT", "10"))
SUBSCRIPTION_DAYS        = int(os.getenv("SUBSCRIPTION_DAYS", "30"))

# --- ТОРГУЕМЫЕ ПАРЫ ---
SYMBOLS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT",
    "DOGEUSDT", "XRPUSDT", "ADAUSDT", "AVAXUSDT",
    "LINKUSDT", "DOTUSDT", "LTCUSDT",
    "UNIUSDT", "ATOMUSDT", "INJUSDT",
]

# --- ТАЙМФРЕЙМЫ ---
TIMEFRAMES = {
    "1w":  52,   # ~1 год
    "1d":  90,   # ~3 месяца
    "4h":  90,   # ~15 дней
    "1h":  72,   # ~3 дня
    "15m": 96,   # ~24 часа
}

# --- ФИЛЬТРЫ ---
MIN_RR              = 1.5    # минимальный R:R
MIN_VOLUME_24H      = 10_000_000  # минимальный 24h объём в USD ($10M)
MIN_SCORE           = 58     # минимальный score для отправки в Telegram
FUNDING_EXTREME     = 0.03   # порог экстремального funding
FEAR_GREED_FEAR     = 10     # ниже = Extreme Fear → фильтр
FEAR_GREED_GREED    = 92     # выше = Extreme Greed → фильтр
MAX_POSITIONS        = 7      # максимум одновременных позиций
# Порог для отключения LLM-анализа в /positions (по умолчанию не отключаем).
# Можно поставить, например, 5 если хочешь экономить токены.
POSITIONS_CLAUDE_DISABLE_AT_OPEN = 999

# Если активных позиций (OPEN+PENDING) >= этого числа, система перестаёт
# делать полный LLM-анализ всех символов каждые ~15 минут (экономим токены),
# но продолжает минутный мониторинг открытых позиций.
STOP_SYMBOL_ANALYSIS_AT_POSITIONS = 5
LOSS_STREAK_PAUSE    = 8      # пауза после N убытков подряд
WEEKEND_MIN_SCORE    = 63     # повышенный порог в выходные
WEEKEND_MAX_POSITIONS = 4     # позиции в выходные
RISK_PCT_PER_TRADE   = 1.0    # % депозита под риском на одну сделку (для vol-weighted sizing)

# --- BINANCE LEADERBOARD ---
# EncryptedUid топ-трейдеров с публичными позициями
# Можно найти на binance.com/en/futures-activity/leaderboard
KNOWN_HL_TRADERS = [
    "0xeadc152ac1014ace57c6b353f89adf5faffe9d55",
    "0x051c2e6d49cf82ebc47f08f9b85800f94fc9693c",
    "0xea0027b6ea9b6d7d401b5266979cc3b3ca87a918",
    "0x795cfd1b03eafc11c4ec958b8a94cfc9aa64a242",
    "0xb83de012dba672c76a7dbbbf3e459cb59d7d6e36"
]

# --- ЗАСЕДАНИЯ ФРС 2026 ---
FED_DATES_2026 = [
    "2026-01-28", "2026-01-29",
    "2026-03-18", "2026-03-19",
    "2026-05-06", "2026-05-07",
    "2026-06-17", "2026-06-18",
    "2026-07-29", "2026-07-30",
    "2026-09-16", "2026-09-17",
    "2026-11-04", "2026-11-05",
    "2026-12-16", "2026-12-17",
]

# --- СИСТЕМА ---
CYCLE_INTERVAL_MIN      = 15    # интервал цикла в минутах
DELAY_BETWEEN_SYMBOLS   = 1     # пауза между парами (сек)
DAILY_REPORT_HOUR_UTC   = 23    # час отправки ежедневного отчёта

# --- ЛОГИ ---
LOG_DIR = "logs"

# --- PAPER TRADING (research loop) ---
# Если True: система будет открывать "бумажные" позиции по сигналам, даже если
# уведомление в Telegram не отправлялось (для накопления outcome-меток).
PAPER_TRADING_ENABLED = True

# Если False: сигналы, которые scoring пометил как HARD_BLOCK, не будут
# открывать paper-позицию (обычно это низкая ликвидность/аномальный режим).
PAPER_INCLUDE_HARD_BLOCKS = False

# --- MOMENTUM / BREAKOUT ALERTS ---
# Отдельный тип уведомлений: когда рынок уже "поехал" (price-move trigger),
# можно отправить сигнал даже если общий score ниже MIN_SCORE — но только при
# строгих подтверждениях.
MOMENTUM_ALERTS_ENABLED = True
MOMENTUM_MIN_SCORE      = 40     # минимальный score для momentum-уведомления
MOMENTUM_MIN_RR         = 2.0    # минимальный R:R для momentum (после пересчёта rr из entry/sl/tp)
MOMENTUM_PRICE_MOVE_PCT = 1.8    # % за 15 мин из market_monitor для триггера
MOMENTUM_MIN_ADX_15M    = 25.0   # ADX на 15M должен подтверждать импульс
MOMENTUM_MIN_RVOL       = 0.9    # дневной RVOL желательно около нормы (если доступен)

# --- SIGNAL STALENESS / CHASING PROTECTION ---
# Если цена уже "убежала" от Entry, лучше не слать сигнал как торговый:
# это сильно увеличивает количество ложных входов (погоня за ценой).
ENTRY_MAX_CHASE_PCT_RANGE = 0.6   # для RANGE_TRADING (лонг/шорт) допустимое отклонение от Entry
ENTRY_MAX_CHASE_PCT_OTHER = 1.0   # для остальных стратегий (мягче)
ENTRY_MAX_PROGRESS_TO_TP  = 0.7   # если уже >70% пути к TP — сигнал считается устаревшим

# --- FAST SETUP GATE (rule-based before LLM) ---
# Не поднимаем сильно общий порог, но требуем, чтобы у пары был внятный
# технический сетап (location + structure), прежде чем отправлять её в LLM.
FAST_SETUP_MIN_SCORE     = 12   # минимальная сила найденного сетапа
FAST_SETUP_STRONG_SCORE  = 24   # сильный сетап -> можно пропустить Haiku-screen
REGULAR_ANALYSIS_MAX_CANDIDATES = 5  # в плановом цикле глубоко анализируем только top-N shortlist
PENDING_REVALIDATION_MINUTES = 15    # как часто переоценивать PENDING-сигнал
PENDING_MAX_AGE_MINUTES = 90         # после этого времени PENDING истекает, если не был заполнен

# --- TECHNICAL MINUTE TRIGGERS ---
# Лёгкие rule-based триггеры в market_monitor: если есть хороший тех-сетап,
# инициируем внеплановый анализ без ожидания крупного price spike.
TECHNICAL_TRIGGERS_ENABLED = True
TECH_TRIGGER_LEVEL_DIST_PCT = 0.8   # цена должна быть достаточно близко к уровню

# Сколько лучших event-driven кандидатов за одну минутную итерацию
# отправляем в глубокий анализ. Это снижает шум, но не отключает рынок.
TRIGGER_MAX_CANDIDATES_PER_CYCLE = 2
RESIGNAL_COOLDOWN_MINUTES = 90
RESIGNAL_ENTRY_TOLERANCE_PCT = 0.8
