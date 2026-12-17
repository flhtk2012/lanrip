FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    bash \
    libtinfo6 \
    ncurses-base \
    streamripper \
    cron \
    procps \
    ca-certificates \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY src/ /app/src/
COPY entrypoint.sh /entrypoint.sh

RUN chmod +x /entrypoint.sh /app/src/rip.sh && \
    printf '#!/bin/sh\n. /container.env\nexec /app/src/rip.sh "$@"\n' > /usr/local/bin/ripnow && \
    chmod +x /usr/local/bin/ripnow

VOLUME ["/data/recordings", "/data/config", "/data/db"]

HEALTHCHECK --interval=60s --timeout=10s --start-period=15s --retries=3 \
    CMD pgrep -x cron >/dev/null || exit 1

ENTRYPOINT ["/entrypoint.sh"]