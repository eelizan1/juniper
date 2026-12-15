#!/usr/bin/env bash
# Create a virtual environment, install Juniper with demo, dev and twilio extras, and copy .env.example.
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -e ".[demo,dev,twilio]"
if [ ! -f .env ]; then
  cp .env.example .env
  echo "Created .env. Set ANTHROPIC_API_KEY in it before chatting with Juniper."
fi
echo "Done. Activate with: source .venv/bin/activate"
