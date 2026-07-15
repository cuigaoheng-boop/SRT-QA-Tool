#!/usr/bin/env bash
# 开发模式启动 GUI（不打包，直接跑）
set -e
cd "$(dirname "$0")"
source venv/bin/activate
exec python qa_gui.py
