#!/bin/bash
# ============================================================
# deploy.sh — Установка бота на Ubuntu 22.04 / 24.04
# Запускать от root или через sudo
# ============================================================

set -e

BOT_USER="botuser"
BOT_DIR="/opt/trading-bot"
PYTHON="python3"

echo "=== [1/7] Обновление пакетов ==="
apt-get update -q
apt-get install -y python3 python3-pip python3-venv git curl wget

echo "=== [2/7] Создание пользователя $BOT_USER ==="
id "$BOT_USER" &>/dev/null || useradd -r -s /bin/bash -m "$BOT_USER"

echo "=== [3/7] Копирование файлов в $BOT_DIR ==="
mkdir -p "$BOT_DIR"
rsync -a --exclude='.git' --exclude='venv' --exclude='venv_new' \
    --exclude='__pycache__' --exclude='*.pyc' --exclude='data/*.json' \
    ./ "$BOT_DIR/"
chown -R "$BOT_USER:$BOT_USER" "$BOT_DIR"

echo "=== [4/7] Создание виртуального окружения ==="
sudo -u "$BOT_USER" bash -c "
    cd $BOT_DIR
    $PYTHON -m venv venv
    venv/bin/pip install --upgrade pip -q
    venv/bin/pip install -r requirements.txt -q
"

echo "=== [5/7] Установка Playwright Chromium ==="
sudo -u "$BOT_USER" bash -c "
    cd $BOT_DIR
    PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers \
    venv/bin/playwright install chromium
    venv/bin/playwright install-deps chromium
"

echo "=== [6/7] Создание папки data ==="
sudo -u "$BOT_USER" bash -c "mkdir -p $BOT_DIR/data $BOT_DIR/logs"

echo "=== [7/7] Установка systemd-сервиса ==="
cp "$BOT_DIR/trading-bot.service" /etc/systemd/system/trading-bot.service
systemctl daemon-reload
systemctl enable trading-bot
systemctl restart trading-bot

echo ""
echo "✅ Деплой завершён!"
echo ""
echo "Полезные команды:"
echo "  systemctl status trading-bot    — статус сервиса"
echo "  journalctl -fu trading-bot      — логи в реальном времени"
echo "  systemctl restart trading-bot   — перезапуск"
echo "  systemctl stop trading-bot      — остановка"
echo ""
echo "⚠️  Не забудь создать .env файл:"
echo "  cp $BOT_DIR/.env.example $BOT_DIR/.env"
echo "  nano $BOT_DIR/.env"
