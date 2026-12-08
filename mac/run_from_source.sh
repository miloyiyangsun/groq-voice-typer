#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

python3 -m venv .venv
.venv/bin/python -m pip install -r requirements_mac.txt
.venv/bin/python voice_typer_mac.py "$@"
