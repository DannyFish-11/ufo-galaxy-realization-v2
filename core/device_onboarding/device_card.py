"""core/device_onboarding/device_card.py — 模型看到的「设备整体卡」。

整体方案第二条原则:不给设备登记死的能力和角色,每台设备当成一个**整体**交给模型,由模型的泛化能力
加上工程流程约束决定它做什么(见 ``docs/CROSS_DEVICE_OVERALL_PLAN.md``「智能体怎么决定设备做什么」)。
规则只做过滤(在不在名册、在不在线、有没有权限),不替模型挑设备;固定的「感知 / 动作 / 在场」角色
(``core/mesh/body_mesh_registry.py``)不给模型看,只留作观测标签。

一张卡回答六件事,都取自已有的权威,不另存一份:

    是什么        名称、自报类型、一句形态描述            设备自述(core/device_self.py)/ UDM
    能做什么      设备自己报的每个动作,附一句说明和做了    能力权威面 + 设备自述(effect、needs_human);
                  会怎样;此刻做不了的附原因                此刻做不了的在自述的 unavailable
    现在怎么样    在线、电量、网络路径、忙不忙、能否打扰  UCM / UDM 状态上报 / 可打扰性登记
    能否接 Agent  设备自己声明能装(hosts_agent)          设备自己的声明 / 自报的运行时姿态;装上了没有看桥接 Agent
    处在什么位置  有界相对主体 / 成员 / 被接入设备 /       taxonomy.position_of,由设备自己说的话推出
                  只观测设备;有没有对话窗口
    最近做过什么  最近几次下发与结果                    任务流程图(task_graph_runtime)

卡要短:它进模型上下文,动作最多列 ``MAX_ACTIONS`` 个、最近做过的最多 ``MAX_RECENT`` 条。
"""

from __future__ import annotations

import ipaddress
import logging
import time
import uuid
from typing import Any, Dict, List, Optional

from core.device_onboarding.taxonomy import FULL_RUNTIME_HOST
from core.smart_home_tools import ACTION_WORDS

logger = logging.getLogger("Galaxy.Onboarding.DeviceCard")

MAX_ACTIONS = 24
MAX_RECENT = 3

#: 设备没给说明时,常见动作的一句话说明(说的是效果,不是实现)。
ACTION_GLOSSARY: Dict[str, str] = {
    "notify": "在设备上弹一条通知给人看",
    "haptic": "让设备震动提醒",
    "get_status": "读设备当前状态(电量、连接等)",
    "screenshot": "截一张当前屏幕",
    "tap": "点屏幕上的一个位置",
    "click": "点击屏幕上的一个位置或控件",
    "swipe": "在屏幕上滑动",
    "scroll": "滚动当前界面",
    "input_text": "往当前输入框里输入文字",
    "type": "用键盘输入文字",
    "key": "按一个按键或组合键",
    "open_app": "打开一个应用",
    "launch_app": "打开一个应用",
    "go_home": "回到主屏幕",
    "back": "返回上一页",
    "run_command": "在设备上执行一条命令",
    "shell": "在设备上执行一条命令",
    "read_file": "读设备上的一个文件",
    "write_file": "往设备上写一个文件",
    "speak": "让设备把一段文字念出来",
    "play_audio": "在设备上播放一段声音",
    **ACTION_WORDS,
    "read_state": "读它现在的状态",
    "goal_execution": "把一个完整目标交给设备自己规划完成",
}

_GENERIC_DESCRIPTION_PREFIX = "[Gateway:"


def form_of(view: Dict[str, Any]) -> str:
    """一个词说清它是什么形态:手表 / 手机 / 电脑 / 载体 / 家居 / 设备。

    只是给模型看的描述(取自设备自报的类型与形态),**不拿来决定任何行为** —— 能做什么、能不能接 Agent、
    能不能问人,都看设备自己报的动作和声明。
    """
    ff = str(view.get("form_factor") or "").lower()
    t = str(view.get("type") or "").lower()
    if view.get("bridge_id") or str(view.get("attached_via") or "").startswith(("ha:", "mcp:")):
        return "home"
    if ff == "watch" or "wear" in t or "watch" in t:
        return "watch"
    if ff in ("phone", "tablet") or t.startswith(("android_phone", "android_tablet", "ios_")):
        return "phone"
    if t.startswith(("cloud_", "container_", "virtual_")) or ff in ("server", "cloud"):
        return "carrier"
    if ff in ("desktop", "laptop") or t.startswith(("windows_", "macos_", "linux_")):
        return "computer"
    return "device"


def can_take_agent(view: Dict[str, Any], metadata: Optional[Dict[str, Any]] = None) -> bool:
    """能不能接中心派来的 Agent:设备自己声明能跑 Agent(报能力时声明 ``bridge_agent``),或登记时自报是
    完整运行时(``join_runtime``)。不看设备是什么。"""
    meta = metadata or {}
    if meta.get("can_host_agent") is True or meta.get("agent_runtime") is True:
        return True
    if meta.get("can_host_agent") is False:
        return False
    return str(view.get("role") or "") == FULL_RUNTIME_HOST


def _actions(
    device_id: str, raw_capabilities: List[str], described: Optional[Dict[str, Dict[str, Any]]] = None
) -> List[Dict[str, Any]]:
    """设备自己报的动作(能力权威面里 ``device__<id>__<action>``),附一句说明;
    设备在自述里说了做了会怎样(``effect``)、要不要人在设备上点(``needs_human``)的,一并带上。"""
    described = described or {}
    out: List[Dict[str, Any]] = []
    try:
        from core.unified.capability_authority import CapabilityAuthority

        authority = CapabilityAuthority.get_instance()
        registry = authority._get_registry()
        prefix = f"device__{device_id}__"
        names = sorted(n for n in getattr(registry, "_items", {}) if str(n).startswith(prefix))
        for name in names[:MAX_ACTIONS]:
            rec = authority.get_record(name)
            action = name[len(prefix) :]
            desc = str(getattr(rec, "description", "") or "")
            if desc.startswith(_GENERIC_DESCRIPTION_PREFIX):
                desc = ""
            item: Dict[str, Any] = {"name": action, "does": desc or ACTION_GLOSSARY.get(action, "")}
            said = described.get(action) or {}
            if said.get("effect"):
                item["effect"] = said["effect"]
            if said.get("needs_human"):
                item["needs_human"] = True
            out.append(item)
    except Exception as exc:  # noqa: BLE001 — 卡片是只读视图,拿不到动作不该让整张表失败
        logger.debug("device card: actions unavailable for %s: %s", device_id, exc)
    if not out:
        # 没经 capability_report 报过动作的(桥接设备、旧客户端):原始能力串当动作名
        for cap in raw_capabilities[:MAX_ACTIONS]:
            out.append({"name": cap, "does": ACTION_GLOSSARY.get(cap, "")})
    return out


def _network(device_id: str) -> str:
    """它现在经哪条路连着:tailnet / 局域网 / 本机 / 公网;没有 WebSocket 连接时说通道名。"""
    try:
        from core.unified.connection_manager import get_unified_connection_manager

        ucm = get_unified_connection_manager()
        ws = getattr(ucm, "_websockets", {}).get(device_id)
        host = str(getattr(getattr(ws, "client", None), "host", "") or "")
        if host:
            ip = ipaddress.ip_address(host)
            if ip.is_loopback:
                return "local"
            if ip in ipaddress.ip_network("100.64.0.0/10"):
                return "tailnet"
            return "lan" if ip.is_private else "internet"
        for ch, rec in ucm.channel_presence(device_id).items():
            if rec.get("online"):
                return str(ch)
    except Exception as exc:  # noqa: BLE001
        logger.debug("device card: network path unknown for %s: %s", device_id, exc)
    return ""


def status_now(view: Dict[str, Any], metadata: Dict[str, Any], now: float) -> Dict[str, Any]:
    """此刻的状态只有两种来源:中心看到的(在线、最后见到、网络路径、有没有命令在跑)和设备自己报的
    (``core/device_state.py``:电量、屏幕、戴没戴着、能不能打扰……)。设备没报的不写,不替它推断。"""
    from core.device_state import current  # noqa: PLC0415

    device_id = view["device_id"]
    status: Dict[str, Any] = {"online": bool(view.get("online"))}
    last_seen = float(view.get("last_seen") or 0.0)
    if last_seen:
        status["seen_s_ago"] = int(max(0.0, now - last_seen))
    status.update(current(metadata, online=status["online"], now=now))
    net = _network(device_id) if status["online"] else ""
    if net:
        status["network"] = net
    try:
        from core.unified.connection_manager import get_unified_connection_manager

        status["busy"] = get_unified_connection_manager().inflight(device_id) > 0
    except Exception:  # noqa: BLE001
        pass
    return status


def _bridge(device_id: str) -> Dict[str, Any]:
    """中心派来的桥接 Agent 在这台设备上的状态(装上了才能 ``devices__delegate`` 整段目标)。"""
    try:
        from core.phone_bridge import bridge_state

        return bridge_state(device_id)
    except Exception:  # noqa: BLE001
        return {}


def _recent(device_id: str, now: float) -> List[Dict[str, Any]]:
    """最近几次给它的下发与结果(任务流程图)。"""
    try:
        from core.task_graph_runtime import get_task_graph_runtime

        nodes = [n for n in get_task_graph_runtime().all_nodes() if n.device_id == device_id]
    except Exception as exc:  # noqa: BLE001
        logger.debug("device card: task graph unavailable: %s", exc)
        return []
    nodes.sort(key=lambda n: n.queued_at, reverse=True)
    out = []
    for n in nodes[:MAX_RECENT]:
        item: Dict[str, Any] = {
            "what": n.tool_name,
            "state": n.state.value if hasattr(n.state, "value") else str(n.state),
            "s_ago": int(max(0.0, now - (n.completed_at or n.queued_at))),
        }
        if n.error:
            item["error"] = n.error[:120]
        elif n.result_summary:
            item["result"] = n.result_summary[:120]
        out.append(item)
    return out


def build_device_card(view: Dict[str, Any], metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """一台成员的整体卡。``view`` 是 ``OnboardingService.member_view`` 的结果。"""
    now = time.time()
    meta = dict(metadata or {})
    bridge = _bridge(view["device_id"])
    raw_caps = [str(c) for c in (view.get("capabilities") or [])]
    from core.device_self import described  # noqa: PLC0415

    said = described(meta)
    name = view.get("name") or ""
    if not name or name == view["device_id"]:
        name = said.get("name") or view["device_id"]
    card: Dict[str, Any] = {
        "device_id": view["device_id"],
        "name": name,
        "type": view.get("type") or "",
        # 在整套系统里的位置(taxonomy.DevicePosition)和有没有对话窗口:说给模型听,代码不按它分支
        "position": view.get("position_label") or "",
        "has_window": bool(view.get("has_window")),
        "status": status_now(view, meta, now),
        "actions": _actions(
            view["device_id"], raw_caps, {a["name"]: a for a in said.get("actions") or [] if a.get("name")}
        ),
        "can_take_agent": can_take_agent(view, meta) or bool(bridge.get("hosted")),
        # 设备自己声明的:能把问题摆到人面前、把回答交回来(core.device_declarations)
        "answers_decisions": meta.get("answers_decisions") is True,
        "agent_installed": bool(bridge.get("installed")),
        "recent": _recent(view["device_id"], now),
        "attached_via": view.get("bridge_id") or view.get("transport") or "",
    }
    if said.get("source") == "self_description":
        # 设备自己说的是什么(自报类型名只是描述)、此刻做不了的动作和原因 —— 模型照实转告人、告诉人怎么打开
        card["kind"] = said.get("kind") or card["type"]
        if said.get("about"):
            card["about"] = said["about"]
        if said.get("unavailable"):
            card["unavailable"] = said["unavailable"][:MAX_ACTIONS]
    else:
        # 没有自述的旧版设备:按它登记的类型 / 形态给一个词,只是描述
        card["form"] = form_of(view)
    if raw_caps:
        card["raw_capabilities"] = raw_caps[:MAX_ACTIONS]
    classes = [str(c) for c in (view.get("capability_classes") or [])]
    if classes:
        # 能力同化归出的类:只用于检索和过滤(「哪台能截图」),不替模型决定
        card["capability_classes"] = classes[:MAX_ACTIONS]
    driver = view.get("driver")
    if isinstance(driver, dict) and driver.get("kind") not in (None, "native"):
        card["driver"] = driver
    return card


# ── 每次单动作下发都进任务流程图 ────────────────────────────────────────────────


#: 发出去、还没回来的下发(task_id → 是什么)。只在内存里:进程没了,等它的人也没了。
_live: Dict[str, Dict[str, Any]] = {}
#: 等结果的那一侧被中途取消时没人来销账;超过单件事的最长时限就不再算
_LIVE_MAX_S = 3600.0


def live_dispatches() -> List[Dict[str, Any]]:
    """此刻正在各台设备上做的:``device_id``、``action``、``title``、属于手上哪一件事(``work``)。"""
    from core.carry_on import get_unfinished

    now, hand = time.time(), get_unfinished()
    for task_id, one in list(_live.items()):
        if now - one["at"] > _LIVE_MAX_S or (one["work"] and not hand.has(one["work"])):
            _live.pop(task_id, None)
    return list(_live.values())


def record_dispatch(
    device_id: str,
    action: str,
    session_id: str = "",
    metadata: Optional[Dict[str, Any]] = None,
    *,
    title: str = "",
    awaited: bool = True,
) -> str:
    """登记一次给设备的下发,返回 task_id;登记不了返回空串(只是观测,不挡下发)。

    ``title``:给人看的一句(不给就按动作说);``awaited=False``:发出即止、没人等结果的,不算「正在做」。

    节点标 ``observation_only``:下发是在等结果的调用方做的,进程重启后调用方不在了,
    重启续跑不该拿一个没有载荷的节点去重派(多步计划自己续跑,见 core/task_plan.py)。
    """
    try:
        from core.task_graph_runtime import GraphNodeState, WorkflowContributorKind, get_task_graph_runtime

        task_id = f"dev_{uuid.uuid4().hex[:12]}"
        rt = get_task_graph_runtime()
        rt.register_node_raw(
            task_id,
            tool_name=action,
            session_id=session_id,
            device_id=device_id,
            contributor=WorkflowContributorKind.UNKNOWN,
            metadata={"kind": "device_action", "observation_only": True, **(metadata or {})},
        )
        rt.transition(task_id, GraphNodeState.DISPATCH, reason="device_action_dispatch")
        if awaited:
            from core.carry_on import now as in_hand

            _live[task_id] = {
                "device_id": device_id,
                "action": action,
                "title": title,
                "at": time.time(),
                "work": (in_hand() or {}).get("id", ""),
                "plan_id": (metadata or {}).get("plan_id", ""),
            }
            _tell_panel()
        return task_id
    except Exception as exc:  # noqa: BLE001
        logger.debug("device card: dispatch not recorded: %s", exc)
        return ""


def _tell_panel() -> None:
    from core.lumiv_websocket_bridge import panel_feed_changed

    panel_feed_changed()


def record_result(task_id: str, ok: bool, summary: str = "", error: str = "") -> None:
    if not task_id:
        return
    if _live.pop(task_id, None) is not None:
        _tell_panel()
    try:
        from core.task_graph_runtime import GraphNodeState, get_task_graph_runtime

        get_task_graph_runtime().transition(
            task_id,
            GraphNodeState.COMPLETED if ok else GraphNodeState.FAILED,
            reason="device_action_result",
            result_summary=summary[:200],
            error=error[:200],
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("device card: result not recorded: %s", exc)
