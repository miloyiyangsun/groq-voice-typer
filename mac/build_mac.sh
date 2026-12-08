#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

python3 -m venv .venv
.venv/bin/python -m pip install -r requirements_mac.txt pyinstaller
.venv/bin/python -m py_compile voice_typer_mac.py
.venv/bin/pyinstaller voice_typer_mac.spec --noconfirm

echo "打包完成：$(pwd)/dist/语音输入.app"
