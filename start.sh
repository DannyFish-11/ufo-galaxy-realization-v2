#!/usr/bin/env bash
# 装依赖、挑 Python 都在 main.py 里(launcher/first_run.py),这里只负责找到一个 Python。
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

python() {
    local py
    for py in .venv/bin/python python3 python; do
        if command "$py" -c '' 2>/dev/null; then
            exec "$py" "$@"
        fi
    done
    echo "没找到 Python。请先装 Python 3.10 或更新的版本。" >&2
    exit 1
}

python main.py "$@"
