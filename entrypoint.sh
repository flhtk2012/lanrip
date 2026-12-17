#!/bin/bash
set -euo pipefail

PUID="${PUID:-1001}"
PGID="${PGID:-100}"
CRON_SCHED="${CRON_SCHEDULE:-59 16 * * 5}"

groupadd -o -g "$PGID" dockergroup 2>/dev/null || true
id -u dockeruser >/dev/null 2>&1 || useradd -o -u "$PUID" -g "$PGID" -m -s /bin/bash dockeruser

mkdir -p /data/recordings /data/config /data/db
chown -R "${PUID}:${PGID}" /data/config /data/db

cat <<EOF > /container.env
STREAM_URL='${STREAM_URL:-}'
SHOW_PREFIX='${SHOW_PREFIX:-CtD}'
DURATION_MINUTES='${DURATION_MINUTES:-64}'
TZ='${TZ:-America/New_York}'
EOF
chmod 0644 /container.env

cat <<EOF > /etc/cron.d/lanrip
SHELL=/bin/bash
${CRON_SCHED} dockeruser /usr/local/bin/ripnow >> /proc/1/fd/1 2>&1
EOF

chmod 0644 /etc/cron.d/lanrip
echo "[$(date '+%Y-%m-%d %H:%M:%S')] LANrip started (schedule: ${CRON_SCHED})"
exec cron -f