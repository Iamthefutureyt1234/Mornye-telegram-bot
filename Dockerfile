# Single-instance private bot: one polling process, secrets from the
# environment, all durable state under /app/data (bind-mounted).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Install pinned dependencies first for better layer caching.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Application code (the bot never ships secrets in the image).
COPY bot ./bot
COPY pyproject.toml ./

# Non-root runtime user owning the data volume.
RUN useradd --create-home --uid 1000 botuser \
    && mkdir -p /app/data \
    && chown -R botuser:botuser /app
USER botuser
VOLUME /app/data

# Defaults for the environment file the operator supplies via
# docker run --env-file .env (or compose "env_file:").
ENV DATABASE_PATH=/app/data/bot.sqlite3 \
    DOWNLOAD_TEMP_DIR=/app/data/tmp \
    MORNYE_CONFIG_DIR=/app/data/mornye

CMD ["python", "-m", "bot"]
