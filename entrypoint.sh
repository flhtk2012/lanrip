#!/bin/bash
set -euo pipefail

PUID="${PUID:-1000}"
PGID="${PGID:-100}"

setfacl -b / 2>/dev/null || true
find / -maxdepth 1 -mindepth 1 \
    ! -name data ! -name proc ! -name sys ! -name dev ! -name run \
    -exec setfacl -b -R {} + 2>/dev/null || true

groupadd -o -g "$PGID" dockergroup 2>/dev/null || true
id -u dockeruser >/dev/null 2>&1 || \
    useradd -o -u "$PUID" -g "$PGID" -m -s /bin/bash dockeruser

mkdir -p /data/recordings /data/config /data/db
chown -R "${PUID}:${PGID}" /data/config /data/db /app

VER="$(tr -d '\r\n' < /app/VERSION)"
echo "[$(date '+%Y-%m-%d %H:%M:%S')] LANrip v${VER} starting on :8088"
exec gosu dockeruser python3 /app/src/app.py
