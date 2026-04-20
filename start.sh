#!/bin/bash
set -e

# Activate the venv (handles path ordering correctly, no manual PYTHONPATH)
source /home/wq/mineru-env/bin/activate
export HOME=/home/wq

echo "[MinerU] Starting nginx..."
nginx -g "daemon off;" &

echo "[MinerU] Starting API on :8765..."
exec mineru-api --host 0.0.0.0 --port 8765
