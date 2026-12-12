#!/usr/bin/env bash
# Запускает веб-процесс (uvicorn) и бота в одном контейнере.
# Если один из них падает — контейнер завершается, и Fly перезапускает машину.
set -uo pipefail

mkdir -p "${UPLOAD_DIR:-/data/uploads}"

echo "[entrypoint] uvicorn на 0.0.0.0:${PORT:-8000}"
uvicorn app.main:app \
    --host 0.0.0.0 \
    --port "${PORT:-8000}" \
    --proxy-headers \
    --forwarded-allow-ips '*' &
web_pid=$!

bot_pid=""
if [[ -n "${BOT_TOKEN:-}" ]]; then
    echo "[entrypoint] бот: python -m bot.main"
    python -m bot.main &
    bot_pid=$!
else
    echo "[entrypoint] BOT_TOKEN не задан — бот не запускается"
fi

shutdown() {
    trap - TERM INT
    echo "[entrypoint] останавливаемся"
    kill -TERM "$web_pid" ${bot_pid:+"$bot_pid"} 2>/dev/null
    wait 2>/dev/null
    exit 0
}
trap shutdown TERM INT

if [[ -n "$bot_pid" ]]; then
    wait -n "$web_pid" "$bot_pid"
else
    wait "$web_pid"
fi
status=$?

echo "[entrypoint] процесс завершился с кодом $status — выходим"
kill -TERM "$web_pid" ${bot_pid:+"$bot_pid"} 2>/dev/null
wait 2>/dev/null
exit "$status"
