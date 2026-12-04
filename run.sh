#!/usr/bin/env bash
# CHA-BAGAN OPS AI — start one API instance.
#   ./run.sh            # port 8000, with --reload (dev)
#   ./run.sh 8001       # port 8001, no reload (R17 instance 1)
#   ./run.sh 8002       # port 8002, no reload (R17 instance 2)
# First run creates .venv and installs dependencies.
set -euo pipefail
cd "$(dirname "$0")"

PORT="${1:-8000}"

if [ ! -d .venv ]; then
  python3 -m venv .venv
fi
.venv/bin/pip install -q -r requirements.txt
if [ "$PORT" = "8000" ]; then
  exec .venv/bin/uvicorn app.api.main:app --host 127.0.0.1 --port 8000 --reload
else
  exec .venv/bin/uvicorn app.api.main:app --host 127.0.0.1 --port "$PORT"
fi
