"""
start.py — запускает оба процесса одновременно:
1. main.py  — торговая система (анализ + сигналы)
2. telegram_bot.py — интерактивный бот (команды)

Использование:
  python start.py
"""

import subprocess
import sys
import os

def main():
    print("Starting Trading System + Telegram Bot...")
    print("Press Ctrl+C to stop both\n")

    # Запускаем оба процесса
    main_proc = subprocess.Popen(
        [sys.executable, "main.py"],
        cwd=os.path.dirname(os.path.abspath(__file__))
    )

    bot_proc = subprocess.Popen(
        [sys.executable, "agents/telegram_bot.py"],
        cwd=os.path.dirname(os.path.abspath(__file__))
    )

    print(f"Trading system PID: {main_proc.pid}")
    print(f"Telegram bot PID:   {bot_proc.pid}")
    print("\nОба процесса запущены.")
    print("Отправь /help своему боту для списка команд.\n")

    try:
        main_proc.wait()
    except KeyboardInterrupt:
        print("\nStopping both processes...")
        main_proc.terminate()
        bot_proc.terminate()
        main_proc.wait()
        bot_proc.wait()
        print("Done.")


if __name__ == "__main__":
    main()
