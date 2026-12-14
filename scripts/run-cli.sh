#!/usr/bin/env bash
# 自动挑选可用的 Python 3 解释器后执行 t2_cli.py。
# 用法：bash scripts/run-cli.sh hot --period 24h --limit 10
set -u

dir="$(cd "$(dirname "$0")" && pwd)"
cli="$dir/../cli/t2_cli.py"

for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c "import sys;raise SystemExit(0 if sys.version_info[0]==3 else 1)" >/dev/null 2>&1; then
    exec "$c" "$cli" "$@"
  fi
done

if command -v py >/dev/null 2>&1 && py -3 --version >/dev/null 2>&1; then
  exec py -3 "$cli" "$@"
fi

echo "未找到 Python 3（已尝试 python3 / python / py -3）。请安装 Python 3 后重试。" >&2
exit 127
