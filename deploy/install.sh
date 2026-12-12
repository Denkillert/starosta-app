#!/usr/bin/env bash
# Установка приложения «Староста» на Ubuntu 24.04 (Oracle Cloud).
# Запуск: sudo bash deploy/install.sh starosta.example.com
set -euo pipefail

DOMAIN="${1:-}"
if [[ -z "$DOMAIN" ]]; then
    echo "Использование: sudo bash deploy/install.sh <домен>" >&2
    echo "Пример: sudo bash deploy/install.sh starosta-ivan.duckdns.org" >&2
    exit 1
fi
if [[ $EUID -ne 0 ]]; then
    echo "Запустите через sudo." >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
APP_USER="${APP_USER:-ubuntu}"

if [[ "$APP_DIR" != "/opt/starosta" ]]; then
    echo "Ожидается каталог /opt/starosta, а проект лежит в $APP_DIR." >&2
    echo "Переместите его в /opt/starosta (см. deploy/README.md)." >&2
    exit 1
fi
if ! id "$APP_USER" >/dev/null 2>&1; then
    echo "Пользователь $APP_USER не найден. Задайте APP_USER=<имя>." >&2
    exit 1
fi
if [[ ! -f "$APP_DIR/.env" ]]; then
    echo "Нет файла $APP_DIR/.env." >&2
    echo "Скопируйте deploy/env.production.example в .env и заполните BOT_TOKEN." >&2
    exit 1
fi

echo "== 1/7 Пакеты"
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y \
    python3 python3-venv python3-pip sqlite3 rsync curl ca-certificates \
    openssl ufw gnupg

if ! command -v caddy >/dev/null 2>&1; then
    echo "== Caddy из официального репозитория"
    apt-get install -y debian-keyring debian-archive-keyring apt-transport-https
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
        | gpg --yes --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
        > /etc/apt/sources.list.d/caddy-stable.list
    apt-get update
    apt-get install -y caddy
fi

echo "== 2/7 Часовой пояс и swap"
timedatectl set-timezone Europe/Minsk || true
if [[ ! -f /swapfile ]]; then
    MEM_MB="$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)"
    if (( MEM_MB < 1800 )); then
        echo "RAM ${MEM_MB} МБ — создаю swap 2 ГБ"
        fallocate -l 2G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none
        chmod 600 /swapfile
        mkswap /swapfile >/dev/null
        swapon /swapfile
        grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
        printf 'vm.swappiness=10\n' > /etc/sysctl.d/99-starosta-swap.conf
        sysctl -q vm.swappiness=10
    fi
fi

echo "== 3/7 Python-окружение"
cd "$APP_DIR"
python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' \
    || { echo "Нужен Python 3.11+." >&2; exit 1; }
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip wheel
.venv/bin/pip install -r requirements.txt

echo "== 4/7 Каталоги и права"
mkdir -p data/uploads backups
chown -R "$APP_USER:$APP_USER" "$APP_DIR"
chmod 600 "$APP_DIR/.env"
chmod 700 "$APP_DIR/backups"

echo "== 5/7 systemd"
install -m 644 "$SCRIPT_DIR/starosta-web.service" /etc/systemd/system/starosta-web.service
install -m 644 "$SCRIPT_DIR/starosta-bot.service" /etc/systemd/system/starosta-bot.service
systemctl daemon-reload

echo "== 6/7 Caddy"
mkdir -p /etc/caddy
if [[ -f /etc/caddy/Caddyfile ]]; then
    cp /etc/caddy/Caddyfile "/etc/caddy/Caddyfile.bak.$(date +%s)"
fi
sed "s|__DOMAIN__|$DOMAIN|g" "$SCRIPT_DIR/Caddyfile" > /etc/caddy/Caddyfile
sed -i "s|__DOMAIN__|$DOMAIN|g" "$APP_DIR/.env"
if grep -q '__SESSION_SECRET__' "$APP_DIR/.env"; then
    SECRET="$(openssl rand -hex 32)"
    sed -i "s|__SESSION_SECRET__|$SECRET|" "$APP_DIR/.env"
fi
chown "$APP_USER:$APP_USER" "$APP_DIR/.env"
chmod 600 "$APP_DIR/.env"
caddy validate --config /etc/caddy/Caddyfile >/dev/null

echo "== 7/7 Запуск"
systemctl enable caddy starosta-web >/dev/null
systemctl restart caddy
systemctl restart starosta-web
sleep 2

if grep -qE '^BOT_TOKEN=.+' "$APP_DIR/.env"; then
    systemctl enable starosta-bot >/dev/null
    systemctl restart starosta-bot
else
    echo "BOT_TOKEN пуст: бот не запущен. Заполните .env и выполните:"
    echo "  sudo systemctl enable --now starosta-bot"
fi

install -m 755 "$SCRIPT_DIR/backup.sh" /usr/local/bin/starosta-backup
install -m 755 "$SCRIPT_DIR/duckdns-update.sh" /usr/local/bin/starosta-duckdns
printf '17 4 * * * root /usr/local/bin/starosta-backup >> /var/log/starosta-backup.log 2>&1\n' \
    > /etc/cron.d/starosta-backup
printf '*/5 * * * * root /usr/local/bin/starosta-duckdns >/dev/null 2>&1\n' \
    > /etc/cron.d/starosta-duckdns
chmod 644 /etc/cron.d/starosta-backup /etc/cron.d/starosta-duckdns

# SSH, HTTP, HTTPS. Порт 8000 наружу не открываем.
ufw allow OpenSSH >/dev/null
ufw allow 80/tcp >/dev/null
ufw allow 443/tcp >/dev/null
ufw --force enable >/dev/null

sleep 2
if curl -fsS --max-time 5 http://127.0.0.1:8000/health >/dev/null; then
    echo "Веб-сервер отвечает локально: OK"
else
    echo "Веб-сервер не отвечает. Смотрите: journalctl -u starosta-web -n 50" >&2
fi

echo
echo "Готово. Проверьте: https://$DOMAIN/health"
echo "Логи: journalctl -u starosta-web -u starosta-bot -u caddy -f"
