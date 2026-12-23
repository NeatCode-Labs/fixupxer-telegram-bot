FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14

ARG INSTALL_WEBHOOK=0

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    FIXUPXER_DB_PATH=/data/bot_stats.db

WORKDIR /app

COPY requirements.txt requirements-webhook.txt ./
RUN if [ "$INSTALL_WEBHOOK" = "1" ]; then \
        pip install --no-cache-dir -r requirements-webhook.txt; \
    else \
        pip install --no-cache-dir -r requirements.txt; \
    fi

COPY fixupxer_bot.py ./
COPY bot_runtime/ ./bot_runtime/
COPY cleaners/ ./cleaners/

# Persist SQLite DB across container restarts.
RUN mkdir -p /data
VOLUME ["/data"]

# Drop privileges.
RUN useradd --create-home --uid 10001 bot && chown -R bot:bot /data /app
USER bot

CMD ["python", "fixupxer_bot.py"]
