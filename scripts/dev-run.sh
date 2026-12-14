#!/bin/bash
# Run WorkTracker from source (for development). Creates .venv on first use.
set -euo pipefail
cd "$(dirname "$0")/.."
[ -d .venv ] || python3 -m venv .venv
.venv/bin/python -m pip install --quiet --upgrade pip
.venv/bin/python -m pip install --quiet rumps
exec .venv/bin/python app/worktracker.py
