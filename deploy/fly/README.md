# Деплой на Fly.io

Fly.io запускает приложение в Docker-контейнере и сам выдаёт HTTPS-адрес
`https://<имя-приложения>.fly.dev`. Домен, Caddy и Let's Encrypt не нужны.

Внутри одной машины работают оба процесса: `uvicorn` (веб и планировщик
расписания) и `python -m bot.main` (бот). Их запускает
`docker/entrypoint.sh`: если один упадёт, контейнер завершится и Fly
перезапустит машину.

## Что важно знать сразу

- **Без карты Fly даёт $1 кредита, и он сгорает через 7 дней.** Приложение
  стоит около **$4–4,5 в месяц**, так что это тест на неделю, а не
  постоянный хостинг.
- С картой на Free-плане каждый месяц начисляется **$5 бесплатного
  использования**. Наше приложение в этот лимит влезает: списаний не будет,
  карта нужна только для верификации.
- Платный тариф включать не нужно. На Free-плане можно держать до 3 машин.
- Машина **не засыпает по простою** (`auto_stop_machines = "off"`), иначе
  бот перестанет отвечать в Telegram.
- Диск (`Volume`) существует в одном регионе, поэтому машина одна. При
  `fly deploy` будет короткий простой — 10–40 секунд.
- Локальный бот должен быть выключен: два процесса с одним `BOT_TOKEN`
  получают от Telegram `409 Conflict`.

## 0. Установить flyctl (Windows)

В PowerShell:

```powershell
iwr https://fly.io/install.ps1 -useb | iex
```

Закройте и откройте терминал заново, затем проверьте:

```powershell
flyctl version
```

Если команда не находится, используйте полный путь
`$env:USERPROFILE\.fly\bin\flyctl.exe`.

## 1. Войти в аккаунт

```powershell
flyctl auth login
```

Откроется браузер. Выберите вход через Google — тот же аккаунт, которым
регистрировались на fly.io. Проверка:

```powershell
flyctl auth whoami
```

## 2. Выбрать имя и регион

Откройте `fly.toml` в корне проекта:

```toml
app = "starosta-ejournaly"   # должно быть уникально во всём мире
primary_region = "fra"       # Франкфурт; можно "waw" (Варшава) — ближе
```

Если имя занято, Fly скажет об этом при создании приложения. Тогда
поменяйте `app` на своё, например `starosta-pinsk`, и создайте приложение
с этим именем.

## 3. Создать приложение и диск

Из корня проекта (`D:\другое\starosta-app`):

```powershell
cd D:\другое\starosta-app
flyctl apps create starosta-ejournaly
flyctl volumes create starosta_data --region fra --size 1 --yes
```

Имя тома (`starosta_data`) должно совпадать с `source` в секции `[mounts]`
файла `fly.toml`.

## 4. Загрузить секреты

Скрипт читает локальный `.env`, отбирает нужные ключи и передаёт их в Fly.
`BOT_TOKEN` в консоль не выводится.

```powershell
.\deploy\fly\push-secrets.ps1 -App starosta-ejournaly
```

Что попадёт в секреты: `BOT_TOKEN`, `BOT_USERNAME`, `SESSION_SECRET`,
`ADMIN_TELEGRAM_IDS`, числовые настройки, `WEB_BASE_URL=https://<app>.fly.dev`
и `DEV_MODE=false`. Если `SESSION_SECRET` был пуст, скрипт сгенерирует его.

Проверить список (значения скрыты):

```powershell
flyctl secrets list --app starosta-ejournaly
```

## 5. Первый деплой

```powershell
flyctl deploy
```

Первый раз сборка занимает 2–5 минут: Fly собирает образ удалённо, Docker
на компьютере не нужен. В конце появятся адрес и статус машины:

```powershell
flyctl status
curl.exe https://starosta-ejournaly.fly.dev/health
```

`/health` должен вернуть `{"status":"ok"}` (или похожий JSON).

## 6. Перенести базу и загрузки

Сначала **остановите локальное приложение и бота**, чтобы файл базы не
менялся во время копирования:

```powershell
cmd /c "stop.bat < nul"
```

Затем соберите архив и загрузите его:

```powershell
cd D:\другое\starosta-app
tar -czf starosta-data.tar.gz data
flyctl sftp put .\starosta-data.tar.gz /tmp/starosta-data.tar.gz
flyctl ssh console -C "tar -xzf /tmp/starosta-data.tar.gz -C / && rm /tmp/starosta-data.tar.gz && ls -l /data"
flyctl apps restart starosta-ejournaly
```

В архиве только `data/` — база и `uploads`, `.env` туда не попадает.

Пока идёт перенос, приложением лучше не пользоваться: несколько секунд
старая и новая база могут расходиться. После `restart` веб и бот читают уже
перенесённые данные.

## 7. Проверить

1. `https://starosta-ejournaly.fly.dev/health` — открывается.
2. `flyctl logs` — в логах нет ошибок, видно `[config] Mini App готов: ...`.
3. В Telegram: `/start` у бота, кнопка Mini App открывает приложение.
4. Вход в `/admin` под `1376977967`.
5. Загрузка документа и скачивание файла (проверяет запись на Volume).

## Обновления

```powershell
flyctl deploy
```

Секреты после правки `.env`:

```powershell
.\deploy\fly\push-secrets.ps1 -App starosta-ejournaly
```

Правка `.env` на сервере вручную не нужна: переменные приходят из секретов
Fly и из `[env]` в `fly.toml`.

## Бэкапы

Fly делает **ежедневные снапшоты тома**, в `fly.toml` хранение задано
`snapshot_retention = 14` (14 дней). Список:

```powershell
flyctl volumes list
flyctl volumes snapshots list <volume-id>
```

Дополнительно можно скачать базу к себе:

```powershell
New-Item -ItemType Directory -Force .\backups | Out-Null
flyctl sftp get /data/starosta.db ".\backups\starosta-$(Get-Date -Format yyyyMMdd-HHmm).db"
```

Восстановление из своего файла — тем же способом, что и перенос в шаге 6
(`sftp put` в `/tmp`, распаковка/копирование, `restart`).

## Сколько это стоит

| Ресурс | Цена |
| --- | --- |
| Машина `shared-cpu-1x`, 512 МБ, Франкфурт | ≈ $4,3/мес |
| Том 1 ГБ | $0,15/мес |
| Снапшоты до 10 ГБ | бесплатно |
| HTTPS-сертификат, общий IPv4 | бесплатно |
| Исходящий трафик | $0,02/ГБ (у нас — мегабайты) |

Итого ≈ **$4,4–4,6 в месяц**. С картой это покрывается бесплатными $5.
Посмотреть фактические расходы: `flyctl scale show` и раздел **Billing**
в панели Fly.

Если $1 кредита закончится, машины остановятся — приложение перестанет
открываться, но данные на томе останутся. После добавления карты запуск:
`flyctl apps restart starosta-ejournaly`.

## Если что-то не работает

**`app name is taken`** — имя занято. Поменяйте `app` в `fly.toml` и
повторите `flyctl apps create <новое-имя>`.

**Бот молчит, в логах `409 Conflict`** — где-то ещё работает старый бот
(локальный ПК или вторая машина). Остановите его: `cmd /c "stop.bat < nul"`,
затем `flyctl apps restart starosta-ejournaly`.

**`/health` отдаёт 502 или машина перезапускается** — смотрите
`flyctl logs`. Частые причины: пустой `BOT_TOKEN` (бот не стартует, но веб
должен работать), неверный `DATABASE_URL` (нужно ровно
`sqlite:////data/starosta.db` — четыре слэша), не смонтирован том.

**Машина падает с кодом 137** — не хватило памяти. Варианты:
`flyctl scale memory 1024` (дороже примерно на $3/мес) или уменьшить
`SCHEDULER_*`-нагрузку.

**Mini App не открывается, кнопка ведёт на localhost** — в секретах неверный
`WEB_BASE_URL`. Повторите
`.\deploy\fly\push-secrets.ps1 -App starosta-ejournaly` и
`flyctl apps restart starosta-ejournaly`.

**Не пускает в приложение (401)** — это правильно: `DEV_MODE=false`, вход
только по подписанному Telegram `initData`. Открывать нужно из Telegram,
а не в обычном браузере.

**Деплой завис на `Waiting for machine`** — `flyctl logs`, затем
`flyctl deploy --wait-timeout 15m`. Если не помогает:
`flyctl machine list`, `flyctl machine restart <id>`.

**Нужно зайти внутрь** —

```powershell
flyctl ssh console
```

Внутри: `/data/starosta.db`, `/data/uploads`, код в `/app`.
