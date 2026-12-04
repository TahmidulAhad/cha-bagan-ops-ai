#!/usr/bin/env bash
# CHA-BAGAN OPS AI — start the Phase 1 API server.
# First run creates .venv and installs dependencies.
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -d .venv ]; then
  python3 -m venv .venv
fi
.venv/bin/pip install -q -r requirements.txt
exec .venv/bin/uvicorn app.api.main:app --host 127.0.0.1 --port 8000 --reload
