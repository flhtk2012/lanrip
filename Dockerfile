FROM debian:bullseye-slim

ENV DEBIAN_FRONTEND=noninteractive

RUN sed -i 's|deb.debian.org|archive.debian.org|g; s|security.debian.org|archive.debian.org|g; s|^deb .*bullseye-updates|# &|' /etc/apt/sources.list && \
    apt-get -o Acquire::Check-Valid-Until=false update && \
    apt-get install -y --no-install-recommends \
    bash \
    streamripper \
    cron \
    procps \
    ca-certificates \
    tzdata \
    && ldconfig \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY src/ /app/src/
COPY entrypoint.sh /entrypoint.sh

RUN chmod +x /entrypoint.sh /app/src/rip.sh && \
    printf '#!/bin/bash\nset -a\nsource /container.env\nset +a\nexec /app/src/rip.sh "$@"\n' > /usr/local/bin/ripnow && \
    chmod +x /usr/local/bin/ripnow

VOLUME ["/data/recordings", "/data/config", "/data/db"]

HEALTHCHECK --interval=60s --timeout=10s --start-period=15s --retries=3 \
    CMD pgrep -x cron >/dev/null || exit 1

ENTRYPOINT ["/entrypoint.sh"]