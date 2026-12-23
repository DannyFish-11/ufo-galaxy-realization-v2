#!/usr/bin/env python3
"""scripts/check_legacy_regression.py — 已删掉的旧代码不能再被加回来。

两件事:

1. ``core/orchestration_authority/legacy_paths.py`` 里标着 DELETED 的模块,
   文件不能再出现(那张表是"删了什么、改用什么"的唯一出处,这里不另抄一份)。
2. ``windows_client/`` 下不能再出现 ``.bat`` 启动器 —— 启动入口只有
   ``python main.py``(Windows 上是 ``start.bat``)。

用法::

    python scripts/check_legacy_regression.py [--warn-only]

有违规时退出码 1;``--warn-only`` 只打印,退出码恒为 0。
"""

from __future__ import annotations

import argparse
import pathlib
import sys
from typing import List

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

# 包还在、只是旧的入口身份被撤掉的那些:目录存在不算违规。
_PACKAGE_STILL_IN_USE = frozenset({"windows_client"})


def _deleted_modules() -> List[str]:
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    from core.orchestration_authority.legacy_paths import LEGACY_PATH_REGISTRY, LegacyPathStatus

    return [
        path
        for path, entry in LEGACY_PATH_REGISTRY.items()
        if entry.status is LegacyPathStatus.DELETED and path not in _PACKAGE_STILL_IN_USE
    ]


def _reappeared(module_path: str, root: pathlib.Path) -> List[str]:
    """``a.b.C`` 对应的文件(``a/b/C.py``、``a/b/C/``、``a/b.py`` 里的 ``C``)里现在存在的那些。"""
    parts = module_path.split(".")
    base = root.joinpath(*parts)
    found = [p for p in (base.with_suffix(".py"), base.with_suffix(".bat"), base / "__init__.py") if p.exists()]
    if parts[-1][:1].isupper():  # 类名:看它所在的模块
        owner = root.joinpath(*parts[:-1]).with_suffix(".py")
        if owner.exists() and f"class {parts[-1]}" in owner.read_text(encoding="utf-8", errors="replace"):
            found.append(owner)
    return [str(p.relative_to(root)) for p in found]


def find_violations(root: pathlib.Path = _REPO_ROOT) -> List[str]:
    out = [
        f"{rel}: {module} 已删除,不能再加回来(替代者见 core/orchestration_authority/legacy_paths.py)"
        for module in _deleted_modules()
        for rel in _reappeared(module, root)
    ]
    out += [
        f"{bat.relative_to(root)}: windows_client/ 下不放启动器,入口是 python main.py"
        for bat in (root / "windows_client").rglob("*.bat")
    ]
    return out


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--warn-only", action="store_true", help="只打印,退出码恒为 0")
    args = parser.parse_args(argv)

    violations = find_violations()
    if not violations:
        print("check_legacy_regression: OK")
        return 0
    print(f"check_legacy_regression: {len(violations)} 处")
    for v in violations:
        print(f"  {v}")
    return 0 if args.warn_only else 1


if __name__ == "__main__":
    sys.exit(main())
