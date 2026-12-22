#!/bin/bash
set -euo pipefail

PUID="${PUID:-1000}"
PGID="${PGID:-100}"

groupadd -o -g "$PGID" dockergroup 2>/dev/null || true
id -u dockeruser >/dev/null 2>&1 || \
    useradd -o -u "$PUID" -g "$PGID" -m -s /bin/bash dockeruser

mkdir -p /data/recordings /data/config /data/db /data/db/backups
setfacl -b / 2>/dev/null || true
setfacl -b -R /usr /lib /etc /var/tmp /tmp /app 2>/dev/null || true
setfacl -b -R /data/config /data/db /app 2>/dev/null || true
chown -R "${PUID}:${PGID}" /data/config /data/db /app

VER="$(tr -d '\r\n' < /app/VERSION)"
echo "[$(date '+%Y-%m-%d %H:%M:%S')] LANrip v${VER} starting on :8088"
exec gosu dockeruser python3 /app/src/app.py
