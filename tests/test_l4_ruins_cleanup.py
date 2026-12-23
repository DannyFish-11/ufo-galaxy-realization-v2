"""L4 废墟清理的收口契约。

## 删了什么、为什么只删这一层

所有者授权清理 L4 废墟。排查后**只删了能证明零引用的那一层**:

``integration/websocket_server.py``(549 行)——
  - 全仓**零 import**(``integration/__init__.py`` 只导出 event_bus);
  - **零测试依赖**;
  - 没有任何脚本 / CI / Makefile 启动它;
  - 只在几份历史报告里被当作独立入口提到(``python integration/websocket_server.py``)。

2026-12-23 起 ``core/galaxy_main_loop_l4_enhanced.py`` 与整套 ``enhancements/reasoning``
规划器也删了。先前留着它们只因为 ``validate_runtime.py`` 断言前者必须可导入;
所有者看过「常驻注意力循环 → OpenClawd 已经是唯一在跑的那一套」的清单后决定删除,
那条断言随之撤掉。

## 这些用例守什么

删除必须是**干净**的 —— 不留断链、不留骗人的启动指令。仓库里已有先例
(``validate_runtime.py`` 对 post-PR-10 删除文件的断言),这里沿用同一做法。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DELETED = "integration/websocket_server.py"


def test_dead_entrypoint_is_gone():
    assert not (REPO / DELETED).exists(), f"{DELETED} 应已删除(全仓零引用)"


def test_nothing_imports_it():
    """删干净的第一层:没有任何代码还 import 它。"""
    offenders = []
    for path in REPO.rglob("*.py"):
        if any(part in {".git", "__pycache__", "node_modules", ".venv"} for part in path.parts):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"^\s*(from|import)\s+.*integration\.websocket_server", text, re.MULTILINE):
            offenders.append(str(path.relative_to(REPO)))
    assert not offenders, f"仍有文件 import 已删除的模块: {offenders}"


def test_integration_package_still_imports():
    """删除不该把 integration 包本身弄坏 —— event_bus 仍有 80+ 个引用方。"""
    from integration import EventBus, event_bus  # noqa: F401


def test_no_doc_tells_you_to_run_it():
    """留着一条跑不通的启动指令,比留着死代码更坑人 —— 照做的人只会得到
    一个 FileNotFoundError,还以为是自己环境的问题。"""
    offenders = []
    for path in REPO.rglob("*.md"):
        if any(part in {".git", "node_modules"} for part in path.parts):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue  # 已被注释掉的说明行不算指令
            if re.search(r"python\s+integration/websocket_server\.py", stripped):
                offenders.append(f"{path.relative_to(REPO)}: {stripped[:70]}")
    assert not offenders, "文档里仍教人启动一个已删除的文件:\n" + "\n".join(offenders)


def test_the_l4_loop_is_gone_and_nothing_imports_it():
    assert not (REPO / "core" / "galaxy_main_loop_l4_enhanced.py").exists()
    offenders = [
        str(path.relative_to(REPO))
        for path in REPO.rglob("*.py")
        if not {".git", "__pycache__", "node_modules", ".venv"} & set(path.parts)
        and re.search(r"^\s*(from|import)\s+core\.galaxy_main_loop_l4", path.read_text("utf-8", "ignore"), re.MULTILINE)
    ]
    assert not offenders, f"仍有文件 import 已删除的 L4 循环: {offenders}"
