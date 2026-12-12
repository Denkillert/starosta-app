#!/usr/bin/env bash
# Ежедневный бэкап SQLite и загрузок. Запускается из /etc/cron.d/starosta-backup.
set -euo pipefail

APP_DIR=/opt/starosta
DEST="$APP_DIR/backups"
STAMP="$(date +%Y%m%d-%H%M%S)"
mkdir -p "$DEST"

if [[ -f "$APP_DIR/data/starosta.db" ]]; then
    sqlite3 "$APP_DIR/data/starosta.db" ".backup '$DEST/starosta-$STAMP.db'"
fi

if [[ -d "$APP_DIR/data/uploads" ]]; then
    tar -czf "$DEST/uploads-$STAMP.tar.gz" -C "$APP_DIR/data" uploads
fi

find "$DEST" -type f -mtime +14 -delete
