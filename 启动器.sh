#!/bin/bash
set -eu
cd "$(dirname "$0")"
for py in "$(command -v python3 || true)" "$HOME/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/bin/python3" /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
  if [ -x "$py" ] && "$py" -c 'import sys; assert sys.version_info >= (3,9)' >/dev/null 2>&1; then
    case "${1:---打开}" in
      --现在) exec "$py" -B 工作台.py --现在 ;;
      --打开|--启动|--关闭|--重启|--检查) exec "$py" -B 工作台运行.py "${1:---打开}" ;;
      --做应用) shift; here="$PWD"; cd "$OLDPWD"; exec "$py" -B "$here/工作台运行.py" --做应用 "$@" ;;   # 回到原来的位置，相对路径照常认
      *) echo "请选择打开、关闭、重启或查看现在。"; exit 1 ;;
    esac
  fi
done
echo "找不到可用的 Python 3.9 或更新版本。"
exit 1
