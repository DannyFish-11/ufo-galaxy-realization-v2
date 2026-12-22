"""每一处调用 ``handle_request`` 的地方,给的参数都得是它认得的。

``handle_request`` 带着 ``**kwargs``,多给一个参数不会在调用处报错,而是一路传进各个处理函数才炸 —— 设备说的话、
手机发来的图都曾这样整条死掉,而用替身测处理器的用例看不见(替身什么都收)。这里直接对着源码查。
"""

from __future__ import annotations

import ast
import inspect
import re
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TREES = ("core", "galaxy_gateway", "launcher", "nodes", "enhancements")


def _accepted() -> set:
    from core.desktop_presence_runtime import DesktopPresenceRuntime

    source = textwrap.dedent(inspect.getsource(DesktopPresenceRuntime.handle_request))
    known = set(inspect.signature(DesktopPresenceRuntime.handle_request).parameters) - {"self", "kwargs"}
    known |= set(re.findall(r'kwargs\.(?:pop|get)\("(\w+)"', source))
    for node in ast.walk(ast.parse(source)):  # for _dup_key in ("a", "b", …): kwargs.pop(_dup_key, None)
        if isinstance(node, ast.For) and "kwargs.pop" in ast.unparse(node):
            known |= {c.value for c in ast.walk(node.iter) if isinstance(c, ast.Constant)}
    return known


def _calls():
    for tree in TREES:
        for path in (ROOT / tree).rglob("*.py"):
            text = path.read_text(encoding="utf-8", errors="replace")
            if ".handle_request(" not in text:
                continue
            for node in ast.walk(ast.parse(text)):
                if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "handle_request":
                    yield path.relative_to(ROOT), node


def test_every_caller_passes_only_what_the_runtime_shell_takes():
    calls = list(_calls())
    assert len(calls) >= 8, "一处调用都没扫到的话,这条检查就是空的"
    accepted = _accepted()
    wrong = {
        f"{path}:{node.lineno}": sorted(k.arg for k in node.keywords if k.arg and k.arg not in accepted)
        for path, node in calls
    }
    assert not {where: names for where, names in wrong.items() if names}
