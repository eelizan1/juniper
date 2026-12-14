#!/usr/bin/env bash
# Reset the local database and load sample data for a demo.
set -euo pipefail
cd "$(dirname "$0")/.."
juniper reset-db --yes
juniper seed
