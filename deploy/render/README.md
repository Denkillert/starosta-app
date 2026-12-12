# Бесплатный хостинг: Render + TiDB Cloud

Схема «Путь 1»: веб и бот живут в одном Docker-контейнере на Render Free,
база — TiDB Cloud Starter (MySQL), загруженные документы — в таблице
`stored_files`, потому что диск Render на free-плане стирается при каждом
перезапуске. Карта не нужна ни Render, ни TiDB Cloud Starter.

```
Telegram ──► Render (Docker: uvicorn + бот, HTTPS) ──► TiDB Cloud (MySQL)
                        │
                        └── UptimeRobot пингует /health каждые 5 минут
```

## Что понадобится

- аккаунт GitHub и репозиторий с этим проектом;
- аккаунт Render (вход через GitHub);
- аккаунт TiDB Cloud (вход через GitHub/Google/e-mail);
- аккаунт UptimeRobot (бесплатный, только e-mail);
- локальная копия проекта с `.venv` — чтобы перенести данные.

## 1. Создать базу в TiDB Cloud

1. Зайдите на <https://tidbcloud.com> → **Starter** → **Create Cluster**
   (в консоли — **Create Instance**). Выберите **Free**, а не Scalable:
   для Scalable нужна карта и spending limit.
2. Регион — **Frankfurt (eu-central-1)**, чтобы база была рядом с Render.
3. Задайте пароль root-пользователя и сохраните его.
4. Откройте кластер → **Connect** → **MySQL**:
   - скопируйте `host`, `port`, `user`, пароль;
   - скачайте **CA certificate** (файл вида `isrgrootx1.pem` или
     `tidb-ca.pem`) — без него TiDB не пустит по TLS.
5. Создайте пустую базу `starosta` (SQL Editor в консоли или MySQL-клиент):

   ```sql
   CREATE DATABASE IF NOT EXISTS starosta
     CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;
   ```

Строка подключения для приложения (пароль и спецсимволы закодируйте
URL-кодировкой, например `@` → `%40`):

```
mysql+pymysql://USER:PASSWORD@HOST:4000/starosta?charset=utf8mb4&ssl_ca=/etc/secrets/tidb-ca.pem&ssl_verify_cert=true&ssl_verify_identity=true
```

`/etc/secrets/tidb-ca.pem` — путь, по которому Render кладёт Secret File
(следующий шаг). Локально в этой же строке путь будет обычным файловым.

## 2. Залить сертификат в Render

В Render у сервиса: **Environment** → **Secret Files** → **Add Secret File**:

- File Name: `tidb-ca.pem`
- Contents: содержимое скачанного CA-сертификата.

Путь `/etc/secrets/tidb-ca.pem` в `DATABASE_URL` уже рассчитан на это имя.

## 3. Задеплоить Blueprint

1. Запушьте репозиторий на GitHub (файл `render.yaml` должен быть в корне).
2. В Render: **New** → **Blueprint** → выберите репозиторий.
3. Render прочитает `render.yaml` и спросит секреты:
   - `BOT_TOKEN` — токен из @BotFather;
   - `BOT_USERNAME` — например `Ejournaly_bot`;
   - `DATABASE_URL` — строка из шага 1;
   - `SESSION_SECRET` — длинная случайная строка (не токен бота);
   - `ADMIN_TELEGRAM_IDS` — ваш Telegram ID.
4. Проверьте `WEB_BASE_URL`. В `render.yaml` стоит
   `https://starosta-ejournaly.onrender.com`; если Render выдал другое имя,
   поправьте `name` сервиса и `WEB_BASE_URL`, затем сделайте redeploy.
5. Дождитесь статуса **Live**. Первый старт занимает 1–2 минуты: контейнер
   собирается, `init_db()` создаёт таблицы, запускаются uvicorn и бот.

Проверка: `https://ВАШ-АДРЕС.onrender.com/health` должен вернуть JSON.

## 4. Перенести данные из локальной SQLite

Локально (PowerShell), пока Render уже поднялся:

```powershell
$env:DATABASE_URL = "mysql+pymysql://USER:PASSWORD@HOST:4000/starosta?charset=utf8mb4&ssl_ca=C:/Users/you/tidb-ca.pem&ssl_verify_cert=true&ssl_verify_identity=true"
.\.venv\Scripts\python.exe -m app.cli db-copy --source data/starosta.db --target $env:DATABASE_URL --force
Remove-Item Env:DATABASE_URL
```

Команда сама создаёт таблицы, копирует строки и доводит схему до текущей
(`init-db`), потому что приёмник совпадает с `DATABASE_URL`.

Проверка:

```powershell
$env:DATABASE_URL = "...та же строка..."
.\.venv\Scripts\python.exe -m app.cli show --group 24ИТ-2
Remove-Item Env:DATABASE_URL
```

Если Render уже успел создать пустые таблицы, `--force` очистит их перед
копированием — это ожидаемо. Не запускайте одновременно локального бота:
Telegram разрешает только один long polling, иначе будет `409 Conflict`.

## 5. Не давать Render засыпать

Бесплатный веб-сервис Render засыпает после 15 минут без входящих запросов,
а вместе с ним останавливается бот и планировщик. Лечится внешним пингом:

1. UptimeRobot → **New Monitor** → **HTTP(s)**.
2. URL: `https://ВАШ-АДРЕС.onrender.com/health`.
3. Interval: **5 minutes** (минимум бесплатного плана).
4. Alert contacts — свой e-mail.

Это же показывает, если контейнер упал. 750 бесплатных часов Render в месяц
хватает ровно на один сервис, работающий круглосуточно (31 день = 744 ч),
поэтому не создавайте второй бесплатный web service.

## 6. Telegram Mini App

1. @BotFather → `/setmenubutton` → выберите бота → адрес
   `https://ВАШ-АДРЕС.onrender.com`.
2. Проверьте, что в приложении нет `DEV_MODE=true` — в `render.yaml` уже
   стоит `false`, вход только по подписанному Telegram initData.
3. Откройте Mini App с телефона. Если Telegram ругается на SSL — в
   `WEB_BASE_URL` не HTTPS или стоит чужой домен.

## 7. Резервные копии

Кнопка «Скачать .db» в админ-панели работает только для SQLite, поэтому на
Render берите копию в локальный файл:

```powershell
$env:DATABASE_URL = "...TiDB..."
.\.venv\Scripts\python.exe -m app.cli db-copy --source $env:DATABASE_URL --target data/backup-2026-12-07.db --force
Remove-Item Env:DATABASE_URL
```

`app.cli delete-group` и `app.cli user delete` по-прежнему работают: они
делают экспорт `.db` групп и вычищают связанные строки. Загруженные файлы
живут в `stored_files`; при удалении группы CLI удаляет и их.

## Ограничения и что делать, если что-то не так

- **512 МБ RAM, 0.1 CPU** — хватает на него и небольшую группу; тяжёлые
  выгрузки лучше не делать одновременно.
- **5 ГиБ row storage и 50 млн Request Units в месяц** на один инстанс
  TiDB Cloud Starter (на организацию — до 5 инстансов, 25 ГиБ и 250 млн RU).
  Файлы в базе съедают это место; при активных загрузках следите за объёмом.
  Когда бесплатная квота кончается, инстанс просто замедляется до следующего
  месяца — автоматических списаний нет.
- **Один экземпляр.** Не включайте auto-scaling и не запускайте второй
  контейнер: два бота начнут конфликтовать за Telegram.
- `Can't connect to MySQL server` — проверьте, что Secret File называется
  именно `tidb-ca.pem` и что в URL есть `ssl_ca`, `ssl_verify_cert`,
  `ssl_verify_identity`.
- `Table ... doesn't exist` — `init_db()` не отработал. Посмотрите Logs
  Render; вручную: `python -m app.cli init-db` с `DATABASE_URL` TiDB.
- `409 Conflict` в логах бота — где-то ещё запущен polling с тем же токеном
  (локальный `start.bat` или второй Render-сервис).
- Render free не даёт постоянного диска. Не переключайте
  `STORAGE_BACKEND` на `fs`: после перезапуска файлы исчезнут.

## Альтернатива

Конфигурация для Fly.io с постоянным томом остаётся в `fly.toml` и
`deploy/fly/README.md` — она платная (нужна карта), но не требует TiDB.
