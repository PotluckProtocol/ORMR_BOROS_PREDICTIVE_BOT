#!/bin/bash
# Production startup script — starts SDK bridge + watchdog
# Used as the Docker CMD or Railway start command

set -e

echo "[start.sh] Starting Boros SDK bridge..."
cd /app/sdk
node dist/server.js &
SDK_PID=$!
echo "[start.sh] SDK bridge PID: $SDK_PID"

sleep 3

echo "[start.sh] Starting trading bot watchdog..."
cd /app
exec python -u watchdog.py
