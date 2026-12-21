FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    acl bash ca-certificates curl gosu python3 python3-apscheduler \
    python3-flask ffmpeg python3-pip streamripper tzdata unzip \
    && ARCH="$(uname -m)" \
    && case "$ARCH" in aarch64|arm64) DARCH="aarch64-unknown-linux-gnu" ;; *) DARCH="x86_64-unknown-linux-gnu" ;; esac \
    && curl -fsSL "https://github.com/denoland/deno/releases/latest/download/deno-${DARCH}.zip" -o /tmp/deno.zip \
    && curl -fsSL "https://github.com/denoland/deno/releases/latest/download/deno-${DARCH}.zip" -o /tmp/deno.zip \
    && chmod 755 /usr/local/bin/deno \
    && pip3 install --no-cache-dir --break-system-packages -U "yt-dlp[default]" \
    && apt-get purge -y --auto-remove python3-pip unzip \
    && rm -rf /var/lib/apt/lists/* /root/.cache /tmp/* \
    && deno --version && yt-dlp --version \
    && python3 -c "import flask, apscheduler, sqlite3; print('Deps OK')"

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
