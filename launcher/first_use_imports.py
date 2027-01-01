"""launcher/first_use_imports.py —— 第一次被用到时才在事件循环上 import 的模块,网关一起来就在旁边线程先载(第 12 轮)。

真跑查到:启动那一阵,服务线程在载 sklearn(自主学习引擎),循环上第一次 import 抢不到解释器 ——
第一次对话卡 2.5 秒、第一次任务 1.1 秒、第一台设备连上来 2.9 秒、节点登记 1.0 秒。
由 ``launcher/services.py::_warm_routes`` 在 ``route-warmup`` 线程里调。预热不成不影响服务:第一次用时照旧在那儿 import。
"""

from __future__ import annotations

import ast
import importlib
import logging
from pathlib import Path
from typing import List

logger = logging.getLogger(__name__)

FIRST_USE_MODULES = (
    "anyio._backends._asyncio",  # 第一个走线程池的请求
    "core.execution_policy",  # 第一次对话:desktop_presence_runtime.handle_request
    "core.execution.intent_profile",  # 第一次任务:openclawd._build_intent_profile
    "galaxy_gateway.android_bridge",  # 第一台设备连上规范设备入口:routes/websocket._handle_android_ws
    "core.node_declared_class",  # 节点登记 / 治理门 / 模型的节点目录
    "core.cross_device_policy",  # 投影接口的跨设备路由一段(第 16 轮全接口扫描:循环上第一次 import 0.5 秒)
)


#: 说一句话会走到的文件。它们把很多 import 写在函数里,第一句话就在循环上一个个载 —— 磁盘慢的机器上卡好几秒。
#: 手写名单每加一处就漏一处(这一轮量到漏了六十来个),所以从文件里读。
TALK_PATH = (
    "core/routes/chat.py",
    "core/desktop_presence_runtime.py",
    "core/openclawd.py",
    "core/agent/kernel.py",
    "core/agent/execution_planner.py",
    "core/agent_factory.py",
    "core/multi_llm_router.py",
    "core/unified/llm_router.py",
)


def on_the_way() -> List[str]:
    """:data:`TALK_PATH` 里写到的 ``core.*`` 模块,按出现的先后。"""
    root = Path(__file__).resolve().parent.parent
    names: List[str] = []
    for path in TALK_PATH:
        for node in ast.walk(ast.parse((root / path).read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.level == 0:
                names.append(node.module or "")
            elif isinstance(node, ast.Import):
                names.extend(a.name for a in node.names)
    return [n for n in dict.fromkeys(names) if n.startswith("core.")]


def warm_first_use() -> None:
    """把 :data:`FIRST_USE_MODULES` 和 :func:`on_the_way` 先 import 一遍,节点目录先读一遍,记忆的向量模型先载好。永不抛出。"""
    try:
        talk = on_the_way()
    except Exception as exc:  # noqa: BLE001
        logger.debug("说话要用的模块没读出来: %s", exc)
        talk = []
    for name in (*FIRST_USE_MODULES, *talk):
        try:
            importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001
            logger.debug("预热 import %s 没做成: %s", name, exc)
    try:
        from core.node_catalog import _load_catalog, _num_to_dir

        _load_catalog()
        _num_to_dir()
    except Exception as exc:  # noqa: BLE001
        logger.debug("节点目录预热没做成: %s", exc)
    try:
        from core.memory import get_unified_memory

        # 向量模型第一次用到才载,十几秒:从前全压在第一句话上(真跑过一次 26.8 秒)。放最后,不和上面抢解释器。
        get_unified_memory().recall("你好", top_k=1)
    except Exception as exc:  # noqa: BLE001
        logger.debug("记忆预热没做成: %s", exc)


__all__ = ["FIRST_USE_MODULES", "TALK_PATH", "on_the_way", "warm_first_use"]
