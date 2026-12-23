"""每个节点该在什么时候被拉起来 —— 125 个,一个不落。

问题
====
:mod:`core.activation_policy` 定义了四档策略(``always_on`` / ``on_demand`` /
``lazy`` / ``shared``),但"哪个节点属于哪一档"这件事只在
``registry/device_node_map.yaml`` 里回答过 —— 而那是一张**设备 → 节点**的表,
只覆盖 11 个设备型节点。剩下 114 个没有任何档位:运行时问"该不该起 Node_101"
根本无从回答。

为什么不是手写 114 条
=====================
一度打算把 114 个节点逐条塞进 ``device_node_map.yaml``。那是错的:那张表的
匹配键是 ``device_type`` / ``transport`` / ``capabilities``,而
``Node_101_CodeEngine`` 这类节点**根本不是设备驱动的** —— 没有任何 device_type
能表达"有人要生成代码"。硬塞进去会造出 114 条永远匹配不上的规则,比没有更糟:
它看起来覆盖了,实际一条也不会触发。

改为**推导**,而不是新开一张表
=============================
仓里已有的元数据足够回答这个问题,``node_dependencies.json`` 自己的
``_startup_tier_model`` 也写着它的原则::

    "Tiers are derived from existing startup_policy and group metadata —
     no new governance authority is introduced."

这里沿用同一条原则。判定顺序(先命中先算):

1. ``registry/device_node_map.yaml`` 里有显式 ``startup`` —— 设备型节点以它为准,
   那是人写的、有匹配条件的真实规则。
2. ``node_dependencies.json`` 的 ``startup_policy == "skip"`` —— 永不启动
   (5 个 ``Node_XX_Reserved`` 占位符 + ``Node_130_AutonomousCoding``)。
3. ``group == "core"`` 且 ``startup_policy == "active"`` —— 默认 ``lazy``;``GALAXY_BOOT_NODES=core`` 时 ``always_on``。
4. 其余一律 ``lazy`` —— 首次用到才起,起来后保活。

第 4 条是刻意的默认:**不知道什么时候需要它 ≠ 应该一直开着**。130 个节点全部常驻
既不现实也无必要;而 ``lazy`` 至少保证"真要用的时候它会在"。

覆盖不到的地方要说出来
======================
:func:`activation_policy_coverage` 把"每个磁盘上的节点各自按哪条规则定档"整个吐
出来,让"是不是真的一个不落"成为可验证的事实,而不是一句声明。
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
from typing import Any, Callable, Dict, Optional, Tuple

from core.activation_policy import ActivationPolicy

logger = logging.getLogger(__name__)

__all__ = [
    "NODE_ACTIVATION_POLICY_SENTINEL",
    "resolve_activation_policy",
    "activation_policy_coverage",
    "set_activation_executor",
    "get_activation_executor",
    "ensure_node_started",
]

NODE_ACTIVATION_POLICY_SENTINEL = "NODE_ACTIVATION_POLICY::PER_NODE_TIER_DERIVATION"

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_NODE_DEPS = _REPO_ROOT / "node_dependencies.json"
_NODES_DIR = _REPO_ROOT / "nodes"

#: 判定来源,和返回值一起报出去 —— 出问题时要能说清楚"它为什么是这一档"。
SOURCE_DEVICE_MAP = "device_node_map"
SOURCE_SKIP = "startup_policy:skip"
SOURCE_CORE_GROUP = "group:core"
SOURCE_DEFAULT_LAZY = "default:lazy"


def _load_node_deps() -> Dict[str, dict]:
    try:
        return json.loads(_NODE_DEPS.read_text(encoding="utf-8")).get("nodes", {})
    except Exception as exc:
        logger.warning("读不到 %s(%s)——全部按默认 lazy 处理", _NODE_DEPS.name, exc)
        return {}


def _device_map_startup() -> Dict[str, str]:
    """节点名 → ``device_node_map.yaml`` 里写的 startup 档位。"""
    try:
        from core.device_node_resolver import get_resolver

        resolver = get_resolver()
        resolver._ensure_loaded()
    except Exception as exc:
        logger.warning("读不到设备映射表(%s)——设备型节点将走默认判定", exc)
        return {}

    out: Dict[str, str] = {}
    for m in resolver._mappings:
        impl = m.get("implementation", {})
        node, startup = impl.get("node"), impl.get("startup")
        if not node or not startup:
            continue
        # 同一个节点可能有多条设备映射(Node_33_ADB 有三条)。它们的 startup 一致时
        # 无所谓;不一致时取**最主动**的那一档,宁可早起也不要该起时起不来。
        prev = out.get(node)
        if prev is None or _rank(startup) > _rank(prev):
            out[node] = startup
    return out


_RANK = {
    ActivationPolicy.ALWAYS_ON.value: 3,
    ActivationPolicy.SHARED.value: 2,
    ActivationPolicy.ON_DEMAND.value: 1,
    ActivationPolicy.LAZY.value: 0,
}


def _rank(startup: str) -> int:
    return _RANK.get(startup, -1)


#: 核心组那十几个节点要不要随开机各起一个进程。默认不起(空 / 0);``core`` / ``1`` = 照旧全部常驻。
#:
#: 模型用节点走 ``nodes__invoke`` → 统一执行器,在主进程里直接调节点代码,不经过节点自己的 HTTP 服务 —— 那些
#: 进程起着也没有人连。十三个 Python 进程各占 55–100 MB,笔记本上白付近 1 GB。真有调用方要连它的端口时,
#: 与其他节点一样走 ``lazy``:第一次用到才起,之后一直留着。
BOOT_NODES_ENV = "GALAXY_BOOT_NODES"


def core_nodes_start_at_boot() -> bool:
    return os.environ.get(BOOT_NODES_ENV, "").strip().lower() in ("core", "1", "true", "yes", "on")


def resolve_activation_policy(node_name: str) -> Tuple[Optional[ActivationPolicy], str]:
    """``node_name`` 该在什么时候起,以及**依据是什么**。

    Args:
        node_name: 完整节点名,如 ``"Node_33_ADB"``。

    Returns:
        ``(policy, source)``。``policy`` 为 ``None`` 表示**永不启动**
        (``startup_policy: skip``),此时 ``source`` 是 :data:`SOURCE_SKIP`。
        ``source`` 始终说得出这一档是怎么定的 —— 排障时"它为什么没起来"要有答案。
    """
    dev = _device_map_startup().get(node_name)
    if dev:
        try:
            return ActivationPolicy(dev), SOURCE_DEVICE_MAP
        except ValueError:
            logger.warning("设备映射表里 %s 的 startup=%r 不是合法档位,改按默认判定", node_name, dev)

    cfg = _load_node_deps().get(node_name, {})
    if cfg.get("startup_policy") == "skip":
        return None, SOURCE_SKIP

    if cfg.get("group") == "core" and cfg.get("startup_policy", "active") == "active":
        return (ActivationPolicy.ALWAYS_ON if core_nodes_start_at_boot() else ActivationPolicy.LAZY), SOURCE_CORE_GROUP

    # 不知道什么时候需要它 ≠ 应该一直开着。
    return ActivationPolicy.LAZY, SOURCE_DEFAULT_LAZY


def activation_policy_coverage() -> Dict[str, Dict[str, Optional[str]]]:
    """磁盘上每个节点的档位与判定来源。

    存在的意义是让"一个不落"成为**可验证的事实**:调用方(以及
    ``tests/test_node_activation_policy.py``)据此断言没有节点落在判定之外。
    """
    if not _NODES_DIR.is_dir():
        return {}
    out: Dict[str, Dict[str, Optional[str]]] = {}
    for d in sorted(_NODES_DIR.iterdir()):
        if not (d.is_dir() and (d / "main.py").exists()):
            continue
        policy, source = resolve_activation_policy(d.name)
        out[d.name] = {"policy": policy.value if policy else None, "source": source}
    return out


# ---------------------------------------------------------------------------
# 执行器:算出"该起"之后，谁去把它起起来
# ---------------------------------------------------------------------------
#
# **只有这一个插槽。** 上一版把它挂在 UDMRegistrationHook 上,那时只有"设备注册"
# 一个触发时机;现在 LAZY 档要在"首次能力请求"时也起节点,再挂第二个插槽就又是
# 两套并行实现 —— 那正是这一轮一直在修的毛病。收敛到这里,hook 转发过来。
_executor: Optional[Callable[..., Any]] = None


def set_activation_executor(executor: Optional[Callable[..., Any]]) -> None:
    """登记"真的去把节点拉起来"的那个人。

    决策在 ``core/``,执行在 ``launcher/``(它握着 ``NodeSystemLauncher``)。
    ``core`` 是底层不该反向依赖 —— 所以由 ``launcher`` 在启动时单向注册进来。

    Args:
        executor: ``async (node_name, decision, device_type, transport) -> Any``；
            传 ``None`` 取消登记(测试用)。
    """
    global _executor
    _executor = executor


def get_activation_executor() -> Optional[Callable[..., Any]]:
    """当前登记的执行器；``None`` 表示只记账不执行。"""
    return _executor


async def ensure_node_started(node_name: str, trigger: str) -> Optional[str]:
    """按 ``node_name`` 的档位判断这个触发时机该不该起它，该起就起。

    这是 **LAZY 档唯一的落地点**。仓里定义了
    ``ActivationPolicyEngine.TRIGGER_CAPABILITY_REQUEST``,四档策略里 LAZY 的语义
    也白纸黑字写着"首次能力请求时启动,然后保活" —— 但在此之前**全仓没有任何一处
    发出这个触发**。103 个节点被定成 lazy,而 lazy 永远不会发生。

    Args:
        node_name: 完整节点名。
        trigger: :class:`~core.activation_policy.ActivationPolicyEngine` 的
            ``TRIGGER_*`` 之一。

    Returns:
        真起起来了返回节点名；不该起、没登记执行器、或起失败都返回 ``None``。
        **任何情况下都不抛** —— 拉不起来是"这个能力暂时不可用",不该把调用方的
        主流程也带走。
    """
    policy, source = resolve_activation_policy(node_name)
    if policy is None:
        logger.debug("%s 是 %s,不启动", node_name, source)
        return None

    if _executor is None:
        logger.debug("没有登记激活执行器,%s 的 %s 触发只记账不执行", node_name, trigger)
        return None

    try:
        from core.activation_policy import ActivationDecision, ActivationPolicyEngine

        # 按档位判断这个触发时机成不成立。不能"有触发就起" —— on_demand 的节点
        # 不该被一次能力请求拽起来(它要真实设备),always_on 的也不该在这里重复起。
        should = {
            ActivationPolicyEngine.TRIGGER_CAPABILITY_REQUEST: policy.should_start_on_first_use(),
            ActivationPolicyEngine.TRIGGER_DEVICE_REGISTERED: policy.should_start_on_device_registration(),
            ActivationPolicyEngine.TRIGGER_BOOT: policy.should_start_with_core(),
        }.get(trigger, False)
        if not should:
            logger.debug("%s 是 %s 档,%s 这个时机不该起它", node_name, policy.value, trigger)
            return None

        decision = ActivationDecision(
            node=node_name,
            policy=policy,
            should_start=True,
            reason=f"{policy.value}: {trigger}（档位来源 {source}）",
        )
        return await _executor(node_name=node_name, decision=decision, device_type=None, transport=None)
    except Exception as exc:
        logger.warning("激活 %s 失败(不影响调用方):%s", node_name, exc)
        return None
