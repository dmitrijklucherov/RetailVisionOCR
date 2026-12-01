#!/usr/bin/env bash
# Установка бота на Linux-сервер (Debian/Ubuntu). Запускать от root:
#   sudo APP_DIR=/opt/vk-price-bot ./deploy/install.sh
# Скрипт идемпотентен: повторный запуск доустанавливает только то, чего не хватает.
# Трогает только свой каталог приложения, свою базу и свои systemd-юниты.
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/vk-price-bot}"
RUN_USER="${RUN_USER:-vkbot}"
DB_NAME="${DB_NAME:-vkbot}"
DB_USER="${DB_USER:-vkbot}"
# WITH_DB=0 / WITH_SYSTEMD=0 — проверка установки без создания базы и юнитов
WITH_DB="${WITH_DB:-1}"
WITH_SYSTEMD="${WITH_SYSTEMD:-1}"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

step() { printf '\n=== %s ===\n' "$1"; }
as_app() { sudo -u "$RUN_USER" -H "$@"; }

if [ "$(uname -s)" != "Linux" ]; then
    echo "Установка рассчитана на Linux-сервер со systemd. Текущая система: $(uname -s)"
    exit 1
fi
if [ "$(id -u)" != "0" ]; then
    echo "Нужны права root: sudo ./deploy/install.sh"
    exit 1
fi
if [ ! -f "$SRC_DIR/requirements.txt" ]; then
    echo "Рядом со скриптом нет requirements.txt — проект должен лежать в $SRC_DIR"
    exit 1
fi

step "Системные пакеты"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
# Шрифты обязательны: без них Chromium и EasyOCR видят вместо текста пустые квадраты
apt-get install -y -qq python3 python3-venv python3-pip python3-dev build-essential \
    curl ca-certificates shared-mime-info fonts-dejavu-core fonts-liberation
if [ "$WITH_DB" = "1" ] && ! command -v psql >/dev/null 2>&1; then
    apt-get install -y -qq postgresql postgresql-client
fi

step "Пользователь и каталог приложения"
id -u "$RUN_USER" >/dev/null 2>&1 || \
    adduser --system --group --home "$APP_DIR" --shell /usr/sbin/nologin "$RUN_USER"
mkdir -p "$APP_DIR" "$APP_DIR/logs" "$APP_DIR/data" "$APP_DIR/guest_browse_data"

# Переносим только исходники: профиль браузера, логи и виртуальное окружение не копируются
for file in "$SRC_DIR"/*.py "$SRC_DIR"/schema.sql "$SRC_DIR"/requirements.txt \
            "$SRC_DIR"/README "$SRC_DIR"/.env.example "$SRC_DIR"/deploy; do
    if [ -e "$file" ]; then
        cp -a "$file" "$APP_DIR/"
    fi
done
if [ -d "$SRC_DIR/models" ]; then
    cp -a "$SRC_DIR/models" "$APP_DIR/"
fi
chown -R "$RUN_USER":"$RUN_USER" "$APP_DIR"
chmod 700 "$APP_DIR"

step "Виртуальное окружение"
if [ ! -x "$APP_DIR/.venv/bin/python" ]; then
    as_app python3 -m venv "$APP_DIR/.venv"
fi
as_app "$APP_DIR/.venv/bin/pip" install --upgrade pip setuptools wheel
# torch ради EasyOCR весит около двух гигабайт — это самая долгая часть установки
as_app "$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"

step "Браузер для парсеров"
# -H выше задаёт HOME каталога приложения, туда же playwright кладёт Chromium:
# служба и установка видят один и тот же профиль браузера
as_app "$APP_DIR/.venv/bin/playwright" install --with-deps chromium || \
    as_app "$APP_DIR/.venv/bin/playwright" install chromium

step "Файл окружения"
if [ ! -f "$APP_DIR/.env" ]; then
    cp "$APP_DIR/.env.example" "$APP_DIR/.env"
fi
chmod 600 "$APP_DIR/.env"
chown "$RUN_USER":"$RUN_USER" "$APP_DIR/.env"
if ! grep -q '^VK_TOKEN=..*' "$APP_DIR/.env" || ! grep -q '^ADMIN_IDS=..*' "$APP_DIR/.env"; then
    echo "Внимание: в $APP_DIR/.env не заполнены VK_TOKEN и ADMIN_IDS."
    echo "Без токена бот не подключится, без ADMIN_IDS некому слать доклады и недоступна команда ###."
fi

if [ "$WITH_DB" = "1" ]; then
    step "База PostgreSQL"
    if ! sudo -u postgres psql -tAc "select 1 from pg_roles where rolname = '${DB_USER}'" | grep -q 1; then
        PASS="$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)"
        sudo -u postgres psql -qc "create role ${DB_USER} login password '${PASS}'"
        echo "Роль ${DB_USER} создана, её пароль записан в $APP_DIR/.env"
    fi
    if ! sudo -u postgres psql -tAc "select 1 from pg_database where datname = '${DB_NAME}'" | grep -q 1; then
        sudo -u postgres createdb -O "$DB_USER" "$DB_NAME"
    fi
    if ! grep -q '^DB_PASSWORD=..*' "$APP_DIR/.env"; then
        echo "DB_PASSWORD пуст: заполни его паролем роли ${DB_USER}, потом повтори ./deploy/install.sh"
    else
        step "Схема базы"
        # Миграция идемпотентна: на существующей базе она только досоздаёт недостающее
        as_app "$APP_DIR/.venv/bin/python" "$APP_DIR/migrate.py"
    fi
fi

if [ "$WITH_SYSTEMD" = "1" ]; then
    step "Юниты systemd"
    for unit in vk-price-bot.service vk-price-cron.service vk-price-cron.timer \
                vk-price-digest.service vk-price-digest.timer; do
        if [ -f "$SRC_DIR/deploy/$unit" ]; then
            sed -e "s|/opt/vk-price-bot|${APP_DIR}|g" \
                -e "s|^User=vkbot|User=${RUN_USER}|" \
                -e "s|^Group=vkbot|Group=${RUN_USER}|" "$SRC_DIR/deploy/$unit" \
                > "/etc/systemd/system/$unit"
        fi
    done
    systemctl daemon-reload
    systemctl enable --now vk-price-bot
    systemctl enable --now vk-price-cron.timer
    systemctl enable --now vk-price-digest.timer
    step "Состояние"
    systemctl --no-pager status vk-price-bot vk-price-cron.timer vk-price-digest.timer || true
    echo
    echo "Логи: journalctl -u vk-price-bot -f   и   $APP_DIR/logs/cron_update.log"
    echo "Первый прогон без ожидания таймера: systemctl start vk-price-cron"
    echo "Самопроверка бота из личного сообщения: ### (владелец из ADMIN_IDS)"
fi
