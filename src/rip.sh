#!/bin/bash
set -euo pipefail

STAMP=$(date +%Y_%m_%d_%a%H%M%P)
URL="${STREAM_URL:?STREAM_URL is required}"
PREFIX="${SHOW_PREFIX:-CtD}"
MINS="${DURATION_MINUTES:-64}"
DURATION_SEC=$((MINS * 60))
OUT_DIR="/data/recordings"
OUT_FILE="${PREFIX}_${STAMP}"

echo "[$(date '+%Y-%m-%d %H:%M:%S')] Starting rip: ${OUT_FILE} (${DURATION_SEC}s)"
streamripper "$URL" -d "$OUT_DIR" -l "$DURATION_SEC" -a "$OUT_FILE" -o always
echo "[$(date '+%Y-%m-%d %H:%M:%S')] Completed rip: ${OUT_FILE}"