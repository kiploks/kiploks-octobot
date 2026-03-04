#!/usr/bin/env bash
# Run Kiploks OctoBot integration from the OctoBot root (so backtesting_path in kiploks.json is relative to it).
# Usage: from repo root containing kiploks-octobot/  ->  ./kiploks-octobot/run.sh
# Or:    cd /path/to/octobot && ./kiploks-octobot/run.sh
set -e
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
# OctoBot root = parent of the folder containing this script (kiploks-octobot)
OCTOBOT_ROOT=$(dirname "$SCRIPT_DIR")
cd "$OCTOBOT_ROOT"
exec python "$SCRIPT_DIR/run.py" "$@"
