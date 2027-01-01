#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
UFO Galaxy - 统一设备编排器 (Device Orchestrator)
==================================================

统一设备编排入口，委托到已有模块（DeviceRegistry、NodeRegistry、
ConnectionManager）完成实际工作。提供高层 API 用于设备发现、命令下发、
文件传输、剪贴板同步和遥测采集。

使用方法：
    from core.device_orchestrator import get_device_orchestrator

    orch = get_device_orchestrator()
    devices = await orch.discover_devices(device_type="android")
    result  = await orch.send_command("dev_001", "screenshot", {"quality": 80})

PR-3: Execution Spine Integration
----------------------------------
``DeviceOrchestrator`` is demoted to an **execution facade**.  It retains
its device-discovery and high-level helper API but no longer holds
independent dispatch authority.  All command dispatch is delegated to
the canonical execution spine (``CommandRouter.route_envelope``) via
:mod:`core.execution_spine`.

Import :data:`DEVICE_ORCHESTRATOR_FACADE_AUTHORITY` to assert that this
module is wired into the execution spine rather than dispatching directly.
"""

import asyncio
import logging
import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

logger = logging.getLogger("Galaxy.DeviceOrchestrator")

# ---------------------------------------------------------------------------
# PR-3: Execution Spine Integration — facade authority sentinel
# ---------------------------------------------------------------------------

#: Affirms that DeviceOrchestrator is an execution facade only.
#: All command dispatch is delegated to CommandRouter via the canonical
#: execution spine.  DeviceOrchestrator has no independent dispatch authority.
DEVICE_ORCHESTRATOR_FACADE_AUTHORITY: str = "DEVICE_ORCHESTRATOR_FACADE_V1"

# PR-B: Legacy Ingress Convergence — spine routing sentinel
# ---------------------------------------------------------------------------

#: Affirms that DeviceOrchestrator.send_command now attempts canonical spine
#: routing via CommandRouter.route_envelope() before falling back to the
#: NodeRegistry path.  This convergence was introduced in PR-B to ensure all
#: device command dispatch enters the execution spine.
DEVICE_ORCHESTRATOR_SPINE_CONVERGENCE: str = (
    "DEVICE_ORCHESTRATOR_SPINE_CONVERGENCE_V1: "
    "send_command attempts CommandRouter.route_envelope() before NodeRegistry fallback; "
    "ingress is normalized via core.execution_spine."
)


# ---------------------------------------------------------------------------
# Lazy imports — 避免循环依赖
# ---------------------------------------------------------------------------


def _get_device_registry():
    """延迟导入设备注册表"""
    try:
        from core.device_registry import DeviceRegistry

        return DeviceRegistry.get_instance()
    except Exception as exc:
        logger.warning(f"DeviceRegistry 不可用: {exc}")
        return None


def _get_node_registry():
    """延迟导入节点注册表"""
    try:
        from core.node_registry import get_registry

        return get_registry()
    except Exception as exc:
        logger.warning(f"NodeRegistry 不可用: {exc}")
        return None


def _get_connection_manager():
    """延迟导入连接管理器"""
    try:
        from core.connection_manager import get_connection_manager

        return get_connection_manager()
    except Exception as exc:
        logger.debug(f"ConnectionManager 不可用: {exc}")
        return None


def _resolve_device_type(raw: str):
    """延迟导入设备类型解析"""
    try:
        from core.device_types import resolve_device_type

        return resolve_device_type(raw)
    except Exception:
        return None


#: 智能体所在的这台电脑。它不在设备名册里(名册是别的设备),动作在本机直接做。
THIS_COMPUTER = "computer"


async def _on_device(device_id: str, action: str, params: Dict[str, Any], session_id: str) -> Dict[str, Any]:
    if device_id == THIS_COMPUTER:
        from device_client.executors import select_executor

        executor = select_executor()
        ready, why = executor.available()
        if not ready:
            return {"success": False, "error": why}
        return await asyncio.to_thread(executor.execute, action, params)
    from core.device_onboarding.agent_tools import dispatch_devices_tool

    call = {"device_id": device_id, "action": action, "params": params}
    return await dispatch_devices_tool("invoke", call, session_id=session_id)


def _clipboard_text(reply: Any) -> str:
    """设备回的那段文字。一路上可能包了一两层信封(``result`` / ``payload``)。"""
    while isinstance(reply, dict):
        if isinstance(reply.get("text"), str):
            return reply["text"]
        reply = reply.get("result") or reply.get("payload")
    return ""


# ===========================================================================
# DeviceOrchestrator
# ===========================================================================


class DeviceOrchestrator:
    """统一设备编排器 — 所有设备操作的高层入口。

    内部委托到 DeviceRegistry（设备注册/发现）、NodeRegistry（节点调用）
    和 ConnectionManager（连接管理），在任一模块不可用时优雅降级。
    """

    _instance: Optional["DeviceOrchestrator"] = None

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return
        self._initialized = True
        logger.info("设备编排器已初始化")

    # ------------------------------------------------------------------
    # discover_devices
    # ------------------------------------------------------------------

    async def discover_devices(
        self,
        device_type: Optional[str] = None,
        online_only: bool = True,
    ) -> List[Dict[str, Any]]:
        """发现设备。

        优先使用 Node_71（发现引擎节点）执行网络层发现，
        若不可用则回退到 DeviceRegistry 的本地注册列表。

        Args:
            device_type: 按设备类型过滤（可选）。
            online_only: 是否仅返回在线设备。

        Returns:
            设备信息字典列表。
        """
        # 尝试通过 Node_71 发现引擎
        node_registry = _get_node_registry()
        if node_registry is not None:
            discovery_node = node_registry.get_node("Node_71")
            if discovery_node is not None:
                try:
                    params: Dict[str, Any] = {}
                    if device_type:
                        params["device_type"] = device_type
                    params["online_only"] = online_only
                    result = await node_registry.call_node("Node_71", "discover", params)
                    if result.get("success") and "data" in result:
                        data = result["data"]
                        if isinstance(data, list):
                            return data
                        if isinstance(data, dict) and "devices" in data:
                            return data["devices"]
                except Exception as exc:
                    logger.warning(f"Node_71 发现引擎调用失败，回退到注册表: {exc}")

        # 回退到 DeviceRegistry
        device_registry = _get_device_registry()
        if device_registry is not None:
            try:
                devices = await device_registry.discover(
                    device_type=device_type,
                    online_only=online_only,
                )
                return [d.to_dict() for d in devices]
            except Exception as exc:
                logger.error(f"DeviceRegistry.discover 失败: {exc}")

        logger.warning("无可用发现源，返回空列表")
        return []

    # ------------------------------------------------------------------
    # get_device_status
    # ------------------------------------------------------------------

    async def get_device_status(self, device_id: str) -> Dict[str, Any]:
        """获取设备状态信息。

        Args:
            device_id: 设备唯一标识。

        Returns:
            包含 device_id / status / online / last_seen / telemetry 的字典。
        """
        device_registry = _get_device_registry()
        if device_registry is not None:
            device = device_registry.get(device_id)
            if device is not None:
                return {
                    "device_id": device.device_id,
                    "status": device.status.value if hasattr(device.status, "value") else str(device.status),
                    "online": device.is_online(),
                    "last_seen": datetime.fromtimestamp(device.last_seen).isoformat(),
                    "telemetry": device.metadata.get("telemetry", {}),
                }

        # 尝试通过连接管理器获取连接状态
        conn_mgr = _get_connection_manager()
        if conn_mgr is not None:
            conn_info = conn_mgr.get_connection(device_id)
            if conn_info is not None:
                return {
                    "device_id": device_id,
                    "status": conn_info.state.value,
                    "online": conn_info.state.value == "connected",
                    "last_seen": (conn_info.last_heartbeat.isoformat() if conn_info.last_heartbeat else None),
                    "telemetry": {},
                }

        return {
            "device_id": device_id,
            "status": "unknown",
            "online": False,
            "last_seen": None,
            "telemetry": {},
        }

    # ------------------------------------------------------------------
    # send_command
    # ------------------------------------------------------------------

    async def send_command(
        self,
        device_id: str,
        command: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: int = 30,
    ) -> Dict[str, Any]:
        """向设备发送 AIP v3.0 命令。

        PR-3: Execution Spine Integration.
        This method is an **execution facade**.  It records the ingress via
        the canonical execution spine and attempts to route through
        ``CommandRouter.route_envelope``.  If the spine is unavailable it
        falls back to the legacy NodeRegistry path unchanged.

        Args:
            device_id: 目标设备 ID。
            command: 命令名称。
            params: 命令参数。
            timeout: 超时秒数。

        Returns:
            包含 command_id / status / result / execution_time_ms 的字典。
        """
        command_id = uuid.uuid4().hex[:12]
        params = params or {}
        start = time.monotonic()

        # PR-3: Record ingress in execution spine log.
        try:
            from core.execution_spine import ExecutionIngressSource, record_legacy_ingress

            record_legacy_ingress(
                ExecutionIngressSource.DEVICE_ORCHESTRATOR,
                {"device_id": device_id, "command": command, "params": params},
                reason="DeviceOrchestrator.send_command → execution facade → spine",
            )
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)

        # PR-B: Attempt canonical spine routing via CommandRouter.route_envelope()
        # before falling back to the NodeRegistry path.  This ensures that
        # DeviceOrchestrator.send_command participates in the execution spine
        # rather than bypassing it entirely.
        try:
            from core.command_router import get_command_router as _gcr_do

            _cmd_router_do = _gcr_do()
        except Exception as exc:
            logger.debug("Fallback triggered: %s", exc)
            _cmd_router_do = None

        if _cmd_router_do is not None:
            try:
                from core.execution_spine import ExecutionIngressSource as _EIS_do
                from core.execution_spine import normalize_ingress_to_envelope as _norm_do

                _envelope_do = _norm_do(
                    {
                        "task_id": command_id,
                        "trace_id": "",
                        "tool_name": command,
                        "targets": [device_id] if device_id else [],
                        "args": params,
                    },
                    source=_EIS_do.DEVICE_ORCHESTRATOR,
                )
                _spine_result = await _cmd_router_do.route_envelope(_envelope_do)
                elapsed_ms = (time.monotonic() - start) * 1000
                return {
                    "device_id": device_id,
                    "command_id": command_id,
                    "status": "success" if _spine_result.get("success") else "error",
                    "result": _spine_result.get("data", _spine_result.get("error", _spine_result)),
                    "execution_time_ms": round(elapsed_ms, 2),
                }
            except Exception as _spine_do_err:
                logger.debug(
                    "send_command: spine routing failed (%s); falling back to NodeRegistry",
                    _spine_do_err,
                )

        # 通过 NodeRegistry 调用
        node_registry = _get_node_registry()
        if node_registry is not None:
            try:
                result = await asyncio.wait_for(
                    node_registry.call_node(device_id, command, params),
                    timeout=timeout,
                )
                elapsed_ms = (time.monotonic() - start) * 1000
                return {
                    "device_id": device_id,
                    "command_id": command_id,
                    "status": "success" if result.get("success") else "error",
                    "result": result.get("data", result.get("error")),
                    "execution_time_ms": round(elapsed_ms, 2),
                }
            except asyncio.TimeoutError:
                elapsed_ms = (time.monotonic() - start) * 1000
                return {
                    "device_id": device_id,
                    "command_id": command_id,
                    "status": "timeout",
                    "result": f"命令超时 ({timeout}s)",
                    "execution_time_ms": round(elapsed_ms, 2),
                }
            except Exception as exc:
                logger.debug("Fallback triggered: %s", exc)
                elapsed_ms = (time.monotonic() - start) * 1000
                logger.error(f"send_command 失败 [{device_id}:{command}]: {exc}")
                return {
                    "device_id": device_id,
                    "command_id": command_id,
                    "status": "error",
                    "result": str(exc),
                    "execution_time_ms": round(elapsed_ms, 2),
                }

        elapsed_ms = (time.monotonic() - start) * 1000
        return {
            "device_id": device_id,
            "command_id": command_id,
            "status": "error",
            "result": "NodeRegistry 不可用",
            "execution_time_ms": round(elapsed_ms, 2),
        }

    # ------------------------------------------------------------------
    # parallel_commands
    # ------------------------------------------------------------------

    async def parallel_commands(
        self,
        commands: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """并行向多台设备发送命令。

        Args:
            commands: 命令列表，每项包含 device_id / command / params（可选）/ timeout（可选）。

        Returns:
            结果列表，顺序与输入一致。
        """
        tasks = []
        for cmd in commands:
            device_id = cmd.get("device_id", "")
            command = cmd.get("command", "")
            params = cmd.get("params", {})
            timeout = cmd.get("timeout", 30)
            tasks.append(self.send_command(device_id, command, params, timeout))

        results = await asyncio.gather(*tasks, return_exceptions=True)

        output: List[Dict[str, Any]] = []
        for idx, res in enumerate(results):
            if isinstance(res, Exception):
                output.append(
                    {
                        "device_id": commands[idx].get("device_id", ""),
                        "command_id": "",
                        "status": "error",
                        "result": str(res),
                        "execution_time_ms": 0.0,
                    }
                )
            else:
                output.append(res)
        return output

    # ------------------------------------------------------------------
    # sync_clipboard
    # ------------------------------------------------------------------

    async def sync_clipboard(self, source_device: str, target_device: str, *, session_id: str = "") -> Dict[str, Any]:
        """把一台设备剪贴板里的文字放进另一台的剪贴板。``computer`` 是智能体所在的这台电脑。

        每台设备用它自己报的 ``get_clipboard`` / ``set_clipboard``,和 ``devices__invoke`` 走同一条路(在不在线、
        要不要先问人、一台设备一次一件事)。文字不进返回值 —— 剪贴板里可能是密码,也可能很长,模型用不着看。
        """
        if source_device == target_device:
            return {"success": False, "error": "两边是同一台设备"}
        try:
            got = await _on_device(source_device, "get_clipboard", {}, session_id)
            if not got.get("success"):
                return {**got, "success": False, "error": f"读不到「{source_device}」的剪贴板:{got.get('error') or ''}"}
            text = _clipboard_text(got)
            if not text:
                return {"success": False, "error": f"「{source_device}」的剪贴板里没有文字,没有动「{target_device}」的"}
            put = await _on_device(target_device, "set_clipboard", {"text": text}, session_id)
            if put.get("needs_confirmation"):
                return put
            if not put.get("success"):
                return {**put, "success": False, "error": f"放不进「{target_device}」的剪贴板:{put.get('error') or ''}"}
            return {"success": True, "from": source_device, "to": target_device, "characters": len(text)}
        except Exception as exc:  # noqa: BLE001
            logger.error("剪贴板同步失败: %s", exc)
            return {"success": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # get_telemetry
    # ------------------------------------------------------------------

    async def get_telemetry(self, device_id: str) -> Dict[str, Any]:
        """获取设备遥测数据。

        优先从 DeviceRegistry 元数据获取，回退到向设备发送
        telemetry 命令。

        Args:
            device_id: 设备唯一标识。

        Returns:
            遥测数据字典。
        """
        # 尝试从注册表元数据获取
        device_registry = _get_device_registry()
        if device_registry is not None:
            device = device_registry.get(device_id)
            if device is not None:
                telemetry = device.metadata.get("telemetry")
                if telemetry:
                    return {
                        "device_id": device_id,
                        "source": "registry_cache",
                        "telemetry": telemetry,
                        "timestamp": datetime.fromtimestamp(device.last_seen).isoformat(),
                    }

        # 回退：直接向设备请求
        try:
            result = await self.send_command(device_id, "telemetry", {})
            if result.get("status") == "success":
                return {
                    "device_id": device_id,
                    "source": "device_direct",
                    "telemetry": result.get("result", {}),
                    "timestamp": datetime.now().isoformat(),
                }
        except Exception as exc:
            logger.warning(f"遥测数据获取失败 [{device_id}]: {exc}")

        return {
            "device_id": device_id,
            "source": "unavailable",
            "telemetry": {},
            "timestamp": datetime.now().isoformat(),
        }

    # ------------------------------------------------------------------
    # DevicePoolManager delegation
    # ------------------------------------------------------------------

    def select_device(
        self,
        required_capabilities: Optional[List[str]] = None,
        device_type: Optional[str] = None,
        exclude: Optional[List[str]] = None,
    ) -> Optional[str]:
        """Select an eligible device via the unified DevicePoolManager.

        Delegates to :func:`core.device_pool_manager.get_device_pool_manager`
        so that all scheduling decisions pass through the single pool entry
        point (health scoring, circuit-breaker, quarantine, strategy).

        Args:
            required_capabilities: Capability names the device must have.
            device_type: Optional device-type filter.
            exclude: Device IDs to skip.

        Returns:
            Selected ``device_id``, or ``None`` if no eligible device exists.
        """
        try:
            from core.device_pool_manager import get_device_pool_manager

            pool = get_device_pool_manager()
            return pool.select_device(
                required_capabilities=required_capabilities,
                device_type=device_type,
                exclude=exclude,
            )
        except Exception as exc:
            logger.warning("DevicePoolManager.select_device 失败: %s", exc)
            return None


# ===========================================================================
# 全局单例
# ===========================================================================

_device_orchestrator: Optional[DeviceOrchestrator] = None


def get_device_orchestrator() -> DeviceOrchestrator:
    """获取全局 DeviceOrchestrator 实例。"""
    global _device_orchestrator
    if _device_orchestrator is None:
        _device_orchestrator = DeviceOrchestrator()
    return _device_orchestrator
