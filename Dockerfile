FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    acl \
    bash \
    ca-certificates \
    curl \
    gosu \
    python3 \
    python3-apscheduler \
    python3-flask \
    ffmpeg \
    streamripper \
    tzdata \
    && curl -fsSL https:https://github.com -o /usr/local/bin/yt-dlp \
    && chmod a+rx /usr/local/bin/yt-dlp \
    && yt-dlp --version \
    && python3 -c "import flask, apscheduler, sqlite3; print('Deps OK')" \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY VERSION /app/VERSION
COPY src/ /app/src/
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

EXPOSE 8088
VOLUME ["/data/recordings", "/data/config", "/data/db"]

HEALTHCHECK --interval=60s --timeout=10s --start-period=15s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8088/ >/dev/null || exit 1

ENTRYPOINT ["/entrypoint.sh"]
