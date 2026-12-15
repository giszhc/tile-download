#!/usr/bin/env bash
# 聆境瓦片下载器 —— macOS / Linux 启动脚本
# 用法：bash run.sh   （或 ./run.sh）
set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN="$DIR/聆境瓦片下载器"

if [ ! -f "$BIN" ]; then
  echo "没找到 聆境瓦片下载器 可执行文件。" >&2
  echo "请到 Releases 页面重新下载对应系统的压缩包（压缩包里带可执行文件）。" >&2
  echo "想用源码跑：克隆仓库后执行 python3 tile_download.py" >&2
  exit 1
fi

chmod +x "$BIN" 2>/dev/null || true
# macOS：下载来的二进制带隔离标记，不去掉会被 Gatekeeper 直接杀掉
if [ "$(uname)" = "Darwin" ]; then
  xattr -d com.apple.quarantine "$BIN" 2>/dev/null || true
fi
exec "$BIN"
