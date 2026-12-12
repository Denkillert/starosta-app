# Деплой на Oracle Cloud (Ubuntu 24.04)

Инструкция для Always Free инстанса. Приложение занимает мало ресурсов:
1 ГБ RAM хватает, но на всякий случай скрипт создаёт swap.

> Нет возможности привязать карту к Oracle? Самый простой бесплатный путь —
> Render + TiDB Cloud, см. [`deploy/render/README.md`](render/README.md).
> Вариант на Fly.io — [`deploy/fly/README.md`](fly/README.md): Docker-образ,
> HTTPS `*.fly.dev` и постоянный диск, но без карты Fly даёт только $1
> кредита на ~неделю.

## 0. Что нужно подготовить

1. Аккаунт Oracle Cloud (карта для верификации, регион **Франкфурт** или
   **Амстердам** — домашний регион потом не меняется).
2. Инстанс Ubuntu 24.04 с публичным IPv4.
3. Открытые порты **80** и **443** в Security List (22 уже открыт).
4. SSH-ключ (приватный файл на Windows) и проверенный вход `ubuntu@IP`.
5. Домен: бесплатный поддомен DuckDNS или свой.
6. `BOT_TOKEN` из локального `.env` (в чат и в git его не кладём).

## 1. Аккаунт Oracle

1. Откройте https://www.oracle.com/cloud/free/ → **Start for free**.
2. Заполните страну, имя, email, пароль; подтвердите email и телефон.
3. Привяжите карту. Oracle делает временную проверку (обычно $0–1, не списание).
4. **Home Region** — Франкфурт (`eu-frankfurt-1`) или Амстердам
   (`eu-amsterdam-1`). Позже изменить нельзя, Always Free работает только
   в домашнем регионе.
5. Дождитесь письма о готовности аккаунта.

Если карта или страна не проходят — Oracle может отказать. Тогда варианты:
зарубежная карта, Fly.io, студенческий GitHub Pack или локальный VPS.

## 2. Инстанс

Консоль: **Compute → Instances → Create instance**.

- **Name**: `starosta`
- **Image**: Canonical Ubuntu 24.04 (проверьте метку Always Free eligible)
- **Shape**:
  - `VM.Standard.E2.1.Micro` — 1/8 OCPU, 1 ГБ RAM. Проще получить, для
    приложения достаточно.
  - или `VM.Standard.A1.Flex` — ARM, суммарно бесплатно 2 OCPU / 12 ГБ.
    Если пишет **Out of host capacity**, попробуйте другой Availability
    Domain, подождите или возьмите E2.1.Micro.
- **Boot volume**: 50 ГБ (по умолчанию, входит в бесплатные 200 ГБ).
- **Networking**: создать VCN и public subnet, **Assign a public IPv4** — Yes.
- **SSH keys**: загрузите свой публичный ключ или выберите
  **Generate a key pair** и сразу скачайте приватный ключ. Потеряете — доступ
  только через консоль.
- Нажмите **Create**. Дождитесь состояния **Running** и скопируйте
  **Public IP address**.

## 3. Порты

**Networking → Virtual Cloud Networks → ваша VCN → Security Lists →
Default Security List → Add Ingress Rules**:

| Source | Protocol | Destination Port |
|---|---|---|
| `0.0.0.0/0` | TCP | `80` |
| `0.0.0.0/0` | TCP | `443` |

Правило для `22` обычно уже есть. По возможности ограничьте его своим IP.
Порт `8000` наружу **не открывайте**: uvicorn слушает только localhost,
снаружи стоит Caddy.

## 4. SSH с Windows

В Windows 10/11 есть встроенный OpenSSH. Если ключ скачан в
`C:\Users\user\Downloads\ssh-key-....key`:

```powershell
icacls C:\Users\user\Downloads\ssh-key-....key /inheritance:r
icacls C:\Users\user\Downloads\ssh-key-....key /grant:r "$env:USERNAME:R"
ssh -i C:\Users\user\Downloads\ssh-key-....key ubuntu@<PUBLIC_IP>
```

Если ругается на `UNPROTECTED PRIVATE KEY FILE` — выполните два `icacls` выше.
Пользователь на Ubuntu-образе Oracle — `ubuntu`, не `root`.

## 5. Домен

### DuckDNS (бесплатно)

1. https://www.duckdns.org → войти через GitHub/Google/Reddit.
2. Создайте поддомен, например `starosta-ivan`.
3. В поле **current ip** впишите публичный IP инстанса → **update ip**.
4. Полный адрес: `starosta-ivan.duckdns.org`.
5. Проверьте: `nslookup starosta-ivan.duckdns.org` — должен вернуть IP.

Можно свой домен: A-запись на публичный IP.

## 6. Загрузка проекта

Сначала остановите локальное приложение, чтобы бот не работал в двух местах
и SQLite копировался в спокойном состоянии:

```powershell
cd D:\другое\starosta-app
cmd /c "stop.bat < nul"
```

Создайте каталог для загрузки и скопируйте код с данными (около 3 МБ):

```powershell
ssh -i C:\Users\user\Downloads\ssh-key-....key ubuntu@<PUBLIC_IP> "mkdir -p /tmp/starosta-upload"

scp -i C:\Users\user\Downloads\ssh-key-....key -r `
  app bot data deploy requirements.txt pyproject.toml `
  ubuntu@<PUBLIC_IP>:/tmp/starosta-upload
```

На сервере:

```bash
sudo mkdir -p /opt/starosta
sudo cp -a /tmp/starosta-upload/. /opt/starosta/
sudo chown -R ubuntu:ubuntu /opt/starosta
```

## 7. Настройки

```bash
sudo cp /opt/starosta/deploy/env.production.example /opt/starosta/.env
sudo nano /opt/starosta/.env
```

Заполните:

- `BOT_TOKEN` — токен из локального `.env` (не публикуйте его);
- `BOT_USERNAME` — `Ejournaly_bot` (без `@`);
- `WEB_BASE_URL` — оставьте `https://__DOMAIN__`, скрипт подставит домен;
- `ADMIN_TELEGRAM_IDS` — уже `1376977967`;
- `SESSION_SECRET` — оставьте `__SESSION_SECRET__`, скрипт сгенерирует.

Остальное уже настроено под сервер: SQLite в `/opt/starosta/data`,
`DEV_MODE=false`, uvicorn на `127.0.0.1:8000`.

Сохранить в nano: `Ctrl+O`, `Enter`, `Ctrl+X`.

Важно: `.env` создавайте на сервере, а не копируйте с Windows через `scp`.
Иначе в файле останутся CRLF-переводы строк, и значения могут попасть в
настройки с лишним `\r`.

## 8. Установка

```bash
cd /opt/starosta
sudo bash deploy/install.sh starosta-ivan.duckdns.org
```

Скрипт:

- ставит Python, venv, SQLite, Caddy, ufw;
- создаёт swap 2 ГБ, если RAM меньше 1.8 ГБ;
- ставит зависимости в `.venv`;
- настраивает systemd-сервисы `starosta-web` и `starosta-bot`;
- настраивает Caddy и получает HTTPS-сертификат Let's Encrypt;
- открывает 22/80/443 через ufw;
- включает ежедневный бэкап в 04:17 и обновление DuckDNS каждые 5 минут.

Если `BOT_TOKEN` пуст, бот не запустится. Заполните `.env` и выполните:

```bash
sudo systemctl enable --now starosta-bot
```

## 9. Проверка

```bash
curl -fsS http://127.0.0.1:8000/health
curl -fsS https://starosta-ivan.duckdns.org/health

systemctl status starosta-web starosta-bot caddy --no-pager
journalctl -u starosta-web -u starosta-bot -u caddy -n 50 --no-pager
```

Ожидается `{"status":"ok"}` и активные сервисы.

Дальше:

- откройте бота, `/start`, кнопка «Приложение»;
- `/admin` или кнопка «Админ» в приложении;
- прямой `https://domain/admin` без Telegram специально отдаёт 401.

## 10. Переключение с Windows

Локальное приложение уже остановлено на шаге 6. Убедитесь, что локальный бот
не запущен, иначе Telegram будет отдавать `409 Conflict`:

```powershell
Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
  Where-Object { $_.CommandLine -like '*bot.main*' -or $_.CommandLine -like '*uvicorn*' }
```

Если что-то осталось — `stop.bat`. Теперь единственный бот — на сервере.

## 11. Обновления

С Windows загрузите изменённые файлы (без `data` и `.env`), затем на сервере:

```bash
cd /opt/starosta
sudo -u ubuntu .venv/bin/pip install -r requirements.txt
sudo systemctl restart starosta-web starosta-bot
```

Миграции БД выполняются при старте (`init_db`). Перед крупным обновлением
сделайте бэкап:

```bash
sudo /usr/local/bin/starosta-backup
```

## 12. Бэкапы

- Каталог: `/opt/starosta/backups`
- SQLite: `starosta-YYYYMMDD-HHMMSS.db`
- Загрузки: `uploads-YYYYMMDD-HHMMSS.tar.gz`
- Хранение: 14 дней.

Скачать на Windows:

```powershell
scp -i C:\Users\user\Downloads\ssh-key-....key `
  ubuntu@<PUBLIC_IP>:/opt/starosta/backups/starosta-....db .
```

Восстановление:

```bash
sudo systemctl stop starosta-web starosta-bot
sudo cp /opt/starosta/backups/starosta-....db /opt/starosta/data/starosta.db
sudo chown ubuntu:ubuntu /opt/starosta/data/starosta.db
sudo systemctl start starosta-web starosta-bot
```

## 13. DuckDNS: автообновление IP

Если IP инстанса когда-нибудь изменится (stop/start), DuckDNS обновится сам:

```bash
sudo tee /etc/starosta-duckdns.conf >/dev/null <<'EOF'
DUCKDNS_DOMAIN=starosta-ivan
DUCKDNS_TOKEN=ваш-токен-duckdns
EOF
sudo chmod 600 /etc/starosta-duckdns.conf
```

Cron уже установлен скриптом (`*/5 * * * *`).

## 14. Если что-то не работает

**Caddy не получает сертификат**
- домен ещё не указывает на IP: `nslookup domain`;
- порты 80/443 закрыты в Security List или ufw;
- логи: `journalctl -u caddy -n 100 --no-pager`.

**502 Bad Gateway**
- упал `starosta-web`: `journalctl -u starosta-web -n 100 --no-pager`;
- проверьте `.env` и `curl http://127.0.0.1:8000/health`.

**Бот молчит / 409 Conflict**
- запущен второй экземпляр бота (локальный или на другом сервере);
- `systemctl status starosta-bot`, `journalctl -u starosta-bot -n 50`.

**Out of host capacity**
- смените Availability Domain, попробуйте позже;
- или создайте `VM.Standard.E2.1.Micro` вместо ARM.

**Oracle забрал инстанс**
- по документации Always Free инстанс может быть reclaimed, если 7 дней
  CPU/сеть ниже 20% (для ARM ещё память ниже 20%). Для мелкого бота это
  формально возможно, хотя на практике такие инстансы живут долго.
  Держите бэкапы и будьте готовы пересоздать инстанс.

**Биллинг**
- создавайте только Always Free ресурсы;
- поставьте Budget alert на минимальную сумму;
- не апгрейдите аккаунт в Pay As You Go без необходимости.

## 15. Полезные команды

```bash
sudo systemctl restart starosta-web starosta-bot
sudo systemctl status starosta-web starosta-bot caddy
journalctl -u starosta-web -f
journalctl -u starosta-bot -f
sudo /usr/local/bin/starosta-backup
df -h
free -h
```
