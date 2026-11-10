#!/usr/bin/env bash
# zstp 报告工作台一键启动。
# 用法：./start.sh [--port 8765] [--host 127.0.0.1]
# 已装好依赖想直接用当前 Python：ZSTP_NO_VENV=1 ./start.sh
set -euo pipefail
cd "$(dirname "$0")"

PY="${PYTHON:-python3}"

# Python 3.10+ 检查（管线用到 match/联合类型语法）
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
  echo "错误：需要 Python 3.10 或更高版本（当前：$("$PY" --version 2>&1)）" >&2
  echo "可用 PYTHON=/path/to/python3.12 ./start.sh 指定解释器" >&2
  exit 1
fi

if [ -n "${ZSTP_NO_VENV:-}" ]; then
  exec "$PY" -m zstp_app --open "$@"
fi

if [ ! -d .venv ]; then
  "$PY" -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate

STAMP=.venv/.deps-stamp
if [ ! -f "$STAMP" ] || [ requirements.txt -nt "$STAMP" ] || [ requirements-ui.txt -nt "$STAMP" ]; then
  echo "安装依赖（首次启动需要几分钟）…"
  python -m pip install -q --upgrade pip
  python -m pip install -q -r requirements.txt -r requirements-ui.txt
  touch "$STAMP"
fi

exec python -m zstp_app --open "$@"
