#!/usr/bin/env bash
# Обновляет A-запись DuckDNS. Конфиг: /etc/starosta-duckdns.conf
#   DUCKDNS_DOMAIN=starosta-ivan
#   DUCKDNS_TOKEN=xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
set -euo pipefail

CONF=/etc/starosta-duckdns.conf
[[ -f "$CONF" ]] || exit 0
# shellcheck disable=SC1090
source "$CONF"
: "${DUCKDNS_DOMAIN:?}"
: "${DUCKDNS_TOKEN:?}"

curl -fsS --max-time 20 \
    "https://www.duckdns.org/update?domains=${DUCKDNS_DOMAIN}&token=${DUCKDNS_TOKEN}&ip=" \
    >/dev/null
