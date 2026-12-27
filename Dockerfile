# Single-instance private bot: one polling process, secrets from the
# environment, all durable state under /app/data (bind-mounted).
#
# Node.js is required at runtime: Mornye's JavaScript download-provider
# extensions run through a Node bridge (Node >= 16), and Mornye's own
# auto-install fallback uses apt, which the non-root botuser cannot run.
# The Node binary is copied from the official node image instead.
FROM node:22-bookworm-slim AS node

# sing-box for the opt-in personal Shadowsocks proxy (bot/proxy.py).
# It never runs unless PROXY_ENABLED + PROXY_PASSWORD are set.
FROM ghcr.io/sagernet/sing-box:v1.12.12 AS singbox

# mtg for the opt-in Telegram MTProto fake-TLS proxy (bot/mtproxy.py).
# It never runs unless MTPROXY_ENABLED + MTPROXY_SECRET are set.
FROM nineseconds/mtg:2.2.8 AS mtg

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

# Node.js runtime for Mornye JS extensions (binary only; no npm needed).
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=singbox /usr/local/bin/sing-box /usr/local/bin/sing-box
COPY --from=mtg /mtg /usr/local/bin/mtg

# Chromium for Mornye's signed-session browser solver: gateway providers
# (qobuz-web, deezer, ...) verify the device through a Turnstile challenge
# solved in a real Chromium. Without it verification fails and the gateway
# pauses the provider ("verification paused after a failed attempt").
# x11vnc is only for the opt-in temporary VNC debugging window
# (VNC_PASSWORD, see bot/vnc.py): it lets the operator click that
# Turnstile checkbox by hand on the server when Cloudflare distrusts the
# host IP. It never runs unless VNC_PASSWORD is set.
RUN apt-get update \
    && apt-get install -y --no-install-recommends chromium xvfb x11vnc \
    && rm -rf /var/lib/apt/lists/*
# NOTE: do not set CHROME_PATH to the apt Chromium: Mornye prefers its
# anti-fingerprint CloakBrowser for Turnstile verification and only uses
# it when CHROME_PATH is unset (or points at CloakBrowser). Apt Chromium
# stays for system libraries/fonts CloakBrowser needs.

WORKDIR /app

# Install pinned dependencies first for better layer caching.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && python -m mornye.extensions.cloakbrowser install /opt/cloakbrowser
ENV CLOAKBROWSER_EXECUTABLE=/opt/cloakbrowser/chrome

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
# /app/data MUST be a persistent volume: it holds the bot database and
# Mornye's signed-session state (see README "Persistent data and backups").
ENV DATABASE_PATH=/app/data/bot.sqlite3 \
    DOWNLOAD_TEMP_DIR=/app/data/tmp \
    MORNYE_CONFIG_DIR=/app/data/mornye

CMD ["python", "-m", "bot"]
