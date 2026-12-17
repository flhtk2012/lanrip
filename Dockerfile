FROM debian:bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    streamripper \
    cron \
    tzdata \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY src/ /app/src/
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh /app/src/rip.sh

HEALTHCHECK --interval=60s --timeout=5s --start-period=10s --retries=3 \
    CMD pgrep -x cron >/dev/null || exit 1

ENTRYPOINT ["/app/entrypoint.sh"]