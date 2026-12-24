"""core/nats_dispatch_bridge.py — 把活交给挂在消息总线上的执行端(NATS worker)。

执行端是**干活的机器**,不是设备:没有屏幕、没有人在旁边,只从总线上领活、在不联网的沙箱里跑、交结果。
所以它不进设备名册,也不进「一台设备一次只做一件事」的队列 —— 它自己同时做几件由它自己定。

智能体用同一套设备工具找它:``device_id`` 写 ``worker:<名字>`` 指定一台,写 ``worker:any`` 由任务派发器
(:mod:`core.master_brain`)挑一台会做这件事的、最闲的。派发走命令路由的 ``go_worker`` 那条路
(``CommandRouter.route_envelope`` → 任务派发器 → NATS),任务状态、超时、掉线重算都在任务派发器里,这里不另记一份。
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Dict, List

logger = logging.getLogger("Galaxy.NatsDispatchBridge")

PREFIX = "worker:"
ANY = "any"

#: 起容器、第一次拉镜像、前面还排着活 —— 这些不算进程序自己的时限
OVERHEAD_S = 90.0
DEFAULT_TIMEOUT_S = 60.0
MAX_TIMEOUT_S = 600.0

#: 执行端登记的能力 → 告诉模型怎么用。没写在这里的能力只有名字。
_ACTIONS: Dict[str, str] = {
    "run_code": "run a program in a throw-away sandbox (no network, no files kept) and get stdout / stderr / "
    "exit_code. params: language (python, bash, javascript), code, timeout_s (max 600), memory_limit_mb, env",
    "call_node": "call one node of the system on that machine. params: node_id, action, params",
}


def alive_workers() -> Dict[str, Dict[str, Any]]:
    """此刻在线的执行端;任务派发没开就是空。中心自己那个消费循环不算 —— 活派给自己没有意义。"""
    from core.master_brain import get_master_brain
    from core.worker_runtime import get_worker_runtime

    brain = get_master_brain()
    if brain is None:
        return {}
    own = get_worker_runtime().worker_id
    return {wid: w for wid, w in brain.get_worker_topology().items() if w.get("alive") and wid != own}


def is_worker(target: str) -> bool:
    """``target`` 说的是不是执行端(``worker:…``,或一台在线执行端的名字)。"""
    return target.startswith(PREFIX) or target in alive_workers()


def is_online(target: str) -> bool:
    wid = target.removeprefix(PREFIX)
    workers = alive_workers()
    return bool(workers) if wid == ANY else wid in workers


def _actions(worker: Dict[str, Any]) -> List[str]:
    return [str(c.get("name")) for c in worker.get("capabilities") or [] if c.get("enabled", True)]


def can_do(worker: Dict[str, Any], action: str) -> bool:
    """任务派发器挑执行端时问:它登记过会做这件事吗(没写动作的旧派发不挑)。"""
    return not action or action in _actions(worker)


async def welcome(worker_id: str) -> None:
    """一台执行端登记上了:把完整工具清单广播一遍(后来的看不到之前生成的工具),刚配对的在对话里说一声。不影响登记。"""
    from core.device_onboarding.conversation import note_connected
    from core.mcp_gateway import get_mcp_gateway
    from core.task_utils import create_tracked_task

    try:
        create_tracked_task(get_mcp_gateway().sync_tool_registry(), name="mcp_tool_registry_sync")
        await note_connected(worker_id)
    except Exception as exc:  # noqa: BLE001 — 网关或对话不可用时跳过
        logger.debug("执行端 %s 登记后的广播没做全:%s", worker_id, exc)


def worker_cards() -> List[Dict[str, Any]]:
    """给智能体看的执行端清单。"""
    return [
        {
            "device_id": PREFIX + wid,
            "name": w.get("hostname") or wid,
            "platform": w.get("platform", ""),
            "cpu_cores": w.get("cpu_cores", 0),
            "running_now": int(w.get("active_tasks") or 0),
            "actions": [{"action": a, "does": _ACTIONS.get(a, "")} for a in _actions(w)],
        }
        for wid, w in sorted(alive_workers().items())
    ]


async def run_on_worker(
    target: str, action: str, params: Dict[str, Any], *, session_id: str = "", timeout_s: float = DEFAULT_TIMEOUT_S
) -> Dict[str, Any]:
    """派一件活并等它的结果。"""
    from core.command_router import get_command_router
    from core.schemas.remote_execution import ExecutorTargetType
    from core.schemas.task_envelope import TaskEnvelope

    wid = target.removeprefix(PREFIX)
    workers = alive_workers()
    if wid != ANY and wid not in workers:
        return {"success": False, "error": f"没有在线的执行端「{wid}」" + _who_is_there(workers)}
    if not any(action in _actions(w) for w in (workers.values() if wid == ANY else [workers[wid]])):
        return {"success": False, "error": f"没有在线的执行端会做 {action}" + _who_is_there(workers)}
    try:
        limit = min(max(float(params.get("timeout_s") or timeout_s), 1.0), MAX_TIMEOUT_S)
    except (TypeError, ValueError):
        return {"success": False, "error": "timeout_s 不是数"}
    envelope = TaskEnvelope(
        task_id=f"task_{uuid.uuid4().hex[:16]}",
        trace_id=f"trace_{uuid.uuid4().hex[:12]}",
        session_id=session_id or None,
        source="devices",
        targets=[wid],
        tool_name=action,
        args={**params, "timeout_s": limit},
        timeout=limit + OVERHEAD_S,
        executor_target_type=ExecutorTargetType.go_worker,
    )
    routed = await get_command_router().route_envelope(envelope)
    record = routed.get("result") if isinstance(routed.get("result"), dict) else {}
    out = _outcome(record)
    out["success"] = bool(routed.get("success"))
    if routed.get("worker_id") and routed["worker_id"] != ANY:
        out["device_id"] = PREFIX + str(routed["worker_id"])
    if not out["success"]:
        code = out.get("exit_code")
        out["error"] = str(
            routed.get("error_message") or (f"程序退出码 {code}" if code else "执行端没有做成,也没说原因")
        )
    return out


async def remove_worker(target: str) -> Dict[str, Any]:
    """收回一台执行端的凭据和配对:它当场断开,也连不回来。"""
    import asyncio

    from core.master_brain import get_master_brain
    from core.nats_access import revoke_worker
    from core.peer_trust import get_peer_trust_book
    from core.schemas.contracts import WorkerShutdownModel

    wid = target.removeprefix(PREFIX)
    access = await asyncio.to_thread(revoke_worker, wid)
    pairing = bool(get_peer_trust_book().remove(wid))
    brain = get_master_brain()
    if brain is not None and wid in alive_workers():  # 它被断开后说不了再见;不替它说,派给它的活要等到心跳超时
        await brain.handle_worker_shutdown(WorkerShutdownModel(worker_id=wid, reason="removed"))
    if not (access or pairing):
        return {"success": False, "error": f"没有这个执行端:{wid}"}
    return {"success": True, "device_id": PREFIX + wid, "bus_access": access, "pairing": pairing}


def _outcome(record: Dict[str, Any]) -> Dict[str, Any]:
    result = record.get("result") if isinstance(record.get("result"), dict) else {}
    ran = result.get("execution_output")
    if isinstance(ran, dict):
        return {k: ran.get(k) for k in ("stdout", "stderr", "exit_code", "duration_ms", "timed_out")}
    return {"result": result["result"]} if result.get("result") is not None else {}


def _who_is_there(workers: Dict[str, Dict[str, Any]]) -> str:
    if workers:
        return ";在线的有:" + "、".join(
            f"{PREFIX}{w}({'/'.join(_actions(i)) or '什么都不会'})" for w, i in workers.items()
        )
    return ";现在一台都没有(用 devices__invite kind=worker 加一台)"
