FROM python:3.12-slim

# Не буферизуем вывод (логи видны сразу) и не копим .pyc внутри контейнера.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# ca-certificates — HTTPS к Telegram и polessu.by, tzdata — Europe/Minsk.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/*

# Зависимости отдельным слоем: пересобираются только при изменении файла.
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY bot ./bot
COPY docker/entrypoint.sh /usr/local/bin/starosta-entrypoint

RUN chmod +x /usr/local/bin/starosta-entrypoint \
    && mkdir -p /data/uploads

# Значения по умолчанию для контейнера. На Fly их переопределяет fly.toml,
# на Render — переменные окружения из render.yaml.
ENV DATABASE_URL=sqlite:////data/starosta.db \
    UPLOAD_DIR=/data/uploads \
    HOST=0.0.0.0 \
    PORT=8000

EXPOSE 8000

CMD ["/usr/local/bin/starosta-entrypoint"]
