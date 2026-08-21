"""
Watcher — Системный сторож
Запускай вместо main.py: python watcher.py

Что делает:
  1. Запускает main.py как дочерний процесс
  2. Каждые 5 минут проверяет:
     - Процесс ещё жив?
     - Системный лог обновлялся последние 20 мин?
  3. Если что-то не так → Telegram алерт + перезапуск main.py

Использование:
  python watcher.py          # запуск с циклом (prod)
  python watcher.py --check  # разовая проверка состояния (debug)
"""

import time
import os
import subprocess
import sys
import requests
from datetime import datetime, timezone, timedelta

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
from config import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, LOG_DIR

CHECK_INTERVAL_SEC = 5 * 60    # проверяем каждые 5 мин
MAX_SILENCE_SEC    = 20 * 60   # тревога если лог молчит 20+ мин
MAIN_SCRIPT        = os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py")

_main_process = None


def _send_telegram(text):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print(f"[Watcher] Telegram не настроен, сообщение: {text}")
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"},
            timeout=10,
        )
    except Exception as e:
        print(f"[Watcher] Telegram error: {e}")


def _get_last_log_time():
    """Время последней записи в системный лог (по mtime файла)."""
    log_path = os.path.join(LOG_DIR, "system", "log.json")
    if not os.path.exists(log_path):
        return None
    try:
        mtime = os.path.getmtime(log_path)
        return datetime.fromtimestamp(mtime, tz=timezone.utc)
    except Exception:
        return None


def _is_running():
    global _main_process
    return _main_process is not None and _main_process.poll() is None


def _start_main():
    global _main_process
    print(f"[Watcher] Запускаю main.py...")
    _main_process = subprocess.Popen(
        [sys.executable, MAIN_SCRIPT],
        stdout=sys.stdout,
        stderr=sys.stderr,
    )
    pid = _main_process.pid
    print(f"[Watcher] main.py запущен (PID={pid})")
    return pid


def _kill_main():
    global _main_process
    if _main_process is None:
        return
    try:
        _main_process.terminate()
        time.sleep(5)
        if _is_running():
            _main_process.kill()
            print("[Watcher] main.py принудительно остановлен (SIGKILL)")
        else:
            print("[Watcher] main.py остановлен (SIGTERM)")
    except Exception as e:
        print(f"[Watcher] Ошибка при остановке: {e}")


def check_status():
    """Разовая проверка состояния системы (для --check режима)."""
    now      = datetime.now(timezone.utc)
    last_log = _get_last_log_time()

    print(f"Время сейчас:    {now:%Y-%m-%d %H:%M UTC}")
    if last_log:
        silence = int((now - last_log).total_seconds())
        print(f"Последний лог:   {last_log:%Y-%m-%d %H:%M UTC}")
        print(f"Молчание:        {silence // 60} мин {silence % 60} сек")
        print(f"Статус лога:     {'OK' if silence < MAX_SILENCE_SEC else 'FROZEN'}")
    else:
        print("Последний лог:   файл не найден")


def run():
    """Основной цикл сторожа."""
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    print(f"[Watcher] Старт {now_str}")

    pid = _start_main()
    _send_telegram(f"✅ <b>Бот запущен</b>\nPID={pid} | {now_str}")

    while True:
        time.sleep(CHECK_INTERVAL_SEC)

        now = datetime.now(timezone.utc)
        ts  = now.strftime("%H:%M UTC")

        # ── Проверка 1: процесс жив? ──────────────────────────
        if not _is_running():
            exit_code = _main_process.returncode if _main_process else "?"
            msg = f"[Watcher {ts}] main.py завершился (exit={exit_code}). Перезапуск..."
            print(msg)
            _send_telegram(f"🔴 <b>БОТ УПАЛ</b>\n{msg}")
            time.sleep(15)
            _start_main()
            continue

        # ── Проверка 2: лог обновлялся недавно? ───────────────
        last_log = _get_last_log_time()
        if last_log is None:
            print(f"[Watcher {ts}] Лог ещё не создан, ждём...")
            continue

        silence_sec = (now - last_log).total_seconds()
        if silence_sec > MAX_SILENCE_SEC:
            msg = (
                f"[Watcher {ts}] Лог не обновлялся "
                f"{int(silence_sec / 60)} мин — бот завис. Перезапуск..."
            )
            print(msg)
            _send_telegram(f"⚠️ <b>БОТ ЗАВИС</b>\n{msg}")
            _kill_main()
            time.sleep(10)
            _start_main()
        else:
            print(f"[Watcher {ts}] OK | лог {int(silence_sec / 60)}м назад | "
                  f"PID={_main_process.pid}")


if __name__ == "__main__":
    if "--check" in sys.argv:
        check_status()
    else:
        run()
