#!/usr/bin/env bash
# 打包随仓库带的 Windows 程序。同一版 Go、同一份源码编出来的字节相同;`./pack.sh --check` 只核对仓库里的是不是现在这份源码编的。
set -euo pipefail
cd "$(dirname "$0")"
out=bin/galaxy-tailnet-windows-amd64.xz
exe=$(mktemp)
trap 'rm -f "$exe"' EXIT
GOOS=windows GOARCH=amd64 CGO_ENABLED=0 GOTOOLCHAIN=go$(sed -n 's/^toolchain go//p' go.mod) \
  go build -trimpath -buildvcs=false -ldflags="-s -w" -o "$exe" .
if [ "${1:-}" = --check ]; then
  xz -dc "$out" | cmp - "$exe" && echo "$out 和源码一致"
else
  mkdir -p bin && xz -9e -c "$exe" >"$out" && ls -l "$out"
fi
