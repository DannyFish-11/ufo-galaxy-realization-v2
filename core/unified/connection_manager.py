"""
core/unified/connection_manager.py
===================================
Galaxy 系统统一连接管理器（单例）。

职责：
  - 管理所有设备的 WebSocket 连接
  - 提供带超时控制和指数退避重试的消息发送
  - 支持 WebSocket 直连与 HTTP fallback
  - 提供结构化日志
  - 维护 last_seen / routable 在线态（presence backbone）

所有旧 ConnectionManager 实现（core/routes/_shared.py、
galaxy_gateway/websocket_handler.py）均应委托此类处理实际的连接状态与消息发送。
（integration/websocket_server.py 曾是第三处,已因零引用删除。）
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# PR-2 canonical connection authority sentinel.
# UCM is the sole canonical source of connection/presence truth in Galaxy.
# Importing this sentinel from outside this module signals that the caller
# is reading or writing connection/presence state through the canonical path.
#
# Acceptable roles for external connection maps:
#   - websocket/socket lookup cache (transport layer)
#   - compatibility response helper
#   - transport-layer handle registry
#
# NOT acceptable roles after PR-2:
#   - canonical online/offline truth
#   - canonical readiness truth
#   - canonical device-state write source
# ---------------------------------------------------------------------------
UCM_CONNECTION_AUTHORITY = "UCM::CANONICAL_CONNECTION_AND_PRESENCE_AUTHORITY"

import asyncio  # noqa: E402  哨兵权威声明置顶是本仓设计习语
import logging  # noqa: E402  哨兵权威声明置顶是本仓设计习语
import time  # noqa: E402  哨兵权威声明置顶是本仓设计习语
import uuid  # noqa: E402  哨兵权威声明置顶是本仓设计习语
from datetime import datetime, timezone  # noqa: E402  哨兵权威声明置顶是本仓设计习语
from typing import Any, Dict, List, Optional  # noqa: E402  哨兵权威声明置顶是本仓设计习语

from fastapi import WebSocket  # noqa: E402  哨兵权威声明置顶是本仓设计习语

from core import upper_ports  # noqa: E402  哨兵权威声明置顶是本仓设计习语

from .models import UnifiedConnectionInfo, UnifiedConnectionState  # noqa: E402  哨兵权威声明置顶是本仓设计习语

logger = logging.getLogger("Galaxy.Unified.ConnectionManager")


#: 设备断开后,还欠着结果的命令再等它这么久
RECONNECT_GRACE_S = 6.0


class UnifiedConnectionManager:
    """
    统一 WebSocket 连接管理器（进程级单例）。

    公开 API：
        register_connection(device_id, websocket, metadata)
        unregister_connection(device_id)
        send_to_device(device_id, message, *, retries, timeout)
        broadcast(message)
        get_all_devices()
        get_connection(device_id)
    """

    _instance: Optional["UnifiedConnectionManager"] = None

    # 发送重试参数
    _DEFAULT_RETRIES: int = 3
    _DEFAULT_TIMEOUT: float = 10.0
    _BACKOFF_BASE: float = 0.5  # 指数退避基数（秒）
    _MAX_BACKOFF_DELAY: float = 30.0  # 最大退避延迟（秒）

    def __new__(cls) -> "UnifiedConnectionManager":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self) -> None:
        if self._initialized:  # type: ignore[has-type]
            return

        # device_id → WebSocket
        self._websockets: Dict[str, WebSocket] = {}
        # device_id → UnifiedConnectionInfo
        self._connections: Dict[str, UnifiedConnectionInfo] = {}
        # 命令响应 future: command_id → asyncio.Future
        self._pending_responses: Dict[str, asyncio.Future] = {}
        self._inflight: Dict[str, int] = {}  # device_id → 等结果的下发条数
        self._waiting_on: Dict[str, str] = {}  # command_id → 等的是哪台设备
        self._give_up_tasks: set = set()
        # 状态订阅者
        self._status_subscribers: List[WebSocket] = []
        # 非 WebSocket 的在线通道:device_id → channel → {online, routable, last_seen, detail}
        # (见 report_presence;WS 通道仍由上面两张表表达,逻辑不变)
        self._channels: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._lock = asyncio.Lock()
        self._initialized = True

        logger.info(
            "UnifiedConnectionManager initialized",
            extra={"event": "init"},
        )

    # ------------------------------------------------------------------
    # 连接注册 / 注销
    # ------------------------------------------------------------------

    async def register_connection(
        self,
        device_id: str,
        websocket: WebSocket,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """注册设备 WebSocket 连接。"""
        async with self._lock:
            self._websockets[device_id] = websocket
            now = time.time()
            self._connections[device_id] = UnifiedConnectionInfo(
                device_id=device_id,
                state=UnifiedConnectionState.CONNECTED,
                connected_at=datetime.now(timezone.utc),
                last_seen=now,
                routable=True,
                metadata=metadata or {},
            )
        logger.info(
            "Device connection registered",
            extra={"event": "register_connection", "device_id": device_id},
        )
        await self._broadcast_status(
            {
                "type": "device_connected",
                "device_id": device_id,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )

    async def unregister_connection(self, device_id: str) -> None:
        """注销设备 WebSocket 连接。"""
        async with self._lock:
            self._websockets.pop(device_id, None)
            info = self._connections.get(device_id)
            if info:
                info.state = UnifiedConnectionState.DISCONNECTED
                info.routable = False
                self._connections.pop(device_id, None)

        self._stop_waiting_unless_back(device_id)
        logger.info(
            "Device connection unregistered",
            extra={"event": "unregister_connection", "device_id": device_id},
        )
        await self._broadcast_status(
            {
                "type": "device_disconnected",
                "device_id": device_id,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )

    def _stop_waiting_unless_back(self, device_id: str) -> None:
        if device_id not in self._waiting_on.values():
            return
        task = asyncio.get_running_loop().create_task(self._give_up_waiting(device_id))
        self._give_up_tasks.add(task)
        task.add_done_callback(self._give_up_tasks.discard)

    async def _give_up_waiting(self, device_id: str) -> None:
        """设备断开了还欠着结果:等它一小会儿(换网、换协议通常几秒就回来),没回来就把等着的叫醒,不陪着等到超时。"""
        owed = [cid for cid, did in self._waiting_on.items() if did == device_id]
        await asyncio.sleep(RECONNECT_GRACE_S)
        if self.is_device_connected(device_id):
            return
        for command_id in owed:
            self.resolve_command_response(
                command_id, {"error": f"「{device_id}」做到一半断开了,没等到结果;那边做没做完不知道"}
            )

    async def close_device(self, device_id: str, code: int, reason: str) -> bool:
        """由中心断开这台设备此刻的连接（被移除 / 拉黑）；收尾照常走入口的断开流程。没连着返回 False。"""
        websocket = self._websockets.get(device_id)
        if websocket is None:
            return False
        try:
            await websocket.close(code=code, reason=reason)
        except Exception as exc:  # noqa: BLE001 — 已经断了
            logger.debug("close_device(%s): %s", device_id, exc)
        return True

    def get_connection(self, device_id: str) -> Optional[UnifiedConnectionInfo]:
        """返回连接信息，不存在则返回 None。"""
        return self._connections.get(device_id)

    def is_device_connected(self, device_id: str) -> bool:
        """这台设备此刻有没有一条能直接下发的连接（WebSocket，或 WebSocket 断了时顶上的直连）。"""
        return device_id in self._websockets

    def get_socket(self, device_id: str) -> Any:
        """这台设备此刻用的连接：WebSocket，或顶上来的直连（``galaxy_gateway/direct_ingress.py``）；没有返回 None。"""
        return self._websockets.get(device_id)

    # ------------------------------------------------------------------
    # Presence backbone: heartbeat / routable / reconnect / offline
    # ------------------------------------------------------------------

    def update_heartbeat(self, device_id: str) -> bool:
        """记录设备心跳，更新 last_seen 并确保 routable=True。

        若设备不在本地连接表中（仅通过 gateway fallback 连接），静默忽略并返回 False。

        Returns:
            True — 心跳已记录；False — 设备不在本地连接表中。
        """
        info = self._connections.get(device_id)
        if info is None:
            return False
        now = time.time()
        info.last_seen = now
        info.last_heartbeat = datetime.now(timezone.utc)
        info.routable = True
        if info.state not in (
            UnifiedConnectionState.CONNECTED,
            UnifiedConnectionState.CONNECTED.value,
        ):
            info.state = UnifiedConnectionState.CONNECTED
        logger.debug(
            "Heartbeat recorded",
            extra={"event": "heartbeat_recorded", "device_id": device_id, "last_seen": now},
        )
        return True

    def mark_offline(self, device_id: str) -> None:
        """将设备标记为不可路由（保留连接记录，但 routable=False）。

        不删除 _connections 条目，保留历史 last_seen；仅用于心跳超时等
        软性下线场景。若要完全移除请调用 unregister_connection()。
        """
        info = self._connections.get(device_id)
        if info is not None:
            info.routable = False
            info.state = UnifiedConnectionState.DISCONNECTED
        # Always remove from active websocket map on soft-offline
        self._websockets.pop(device_id, None)
        self._stop_waiting_unless_back(device_id)
        logger.info(
            "Device marked offline",
            extra={"event": "mark_offline", "device_id": device_id},
        )

    async def reconnect_patch(
        self,
        device_id: str,
        websocket: WebSocket,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """设备重连时修补现有连接记录（不创建重复 identity）。

        与 register_connection 的区别：重连路径会增加 total_reconnects 计数器
        并将 state 置为 RECONNECTING → CONNECTED，而不是全新注册。
        """
        async with self._lock:
            self._websockets[device_id] = websocket
            now = time.time()
            existing = self._connections.get(device_id)
            if existing is not None:
                existing.state = UnifiedConnectionState.CONNECTED
                existing.last_seen = now
                existing.last_heartbeat = datetime.now(timezone.utc)
                existing.routable = True
                existing.total_reconnects += 1
                if metadata:
                    existing.metadata.update(metadata)
            else:
                self._connections[device_id] = UnifiedConnectionInfo(
                    device_id=device_id,
                    state=UnifiedConnectionState.CONNECTED,
                    connected_at=datetime.now(timezone.utc),
                    last_seen=now,
                    routable=True,
                    metadata=metadata or {},
                )
        logger.info(
            "Device connection reconnect-patched",
            extra={"event": "reconnect_patch", "device_id": device_id},
        )
        await self._broadcast_status(
            {
                "type": "device_reconnected",
                "device_id": device_id,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )

    def check_heartbeat_timeouts(self, timeout_seconds: float = 60.0) -> List[str]:
        """扫描所有连接，将超时设备标记为 offline 并返回其 device_id 列表。

        Args:
            timeout_seconds: 超过此秒数未收到心跳则标记 offline。

        Returns:
            被标记为 offline 的设备 ID 列表。
        """
        now = time.time()
        timed_out: List[str] = []
        for device_id, info in list(self._connections.items()):
            if info.last_seen > 0 and (now - info.last_seen) > timeout_seconds:
                self.mark_offline(device_id)
                timed_out.append(device_id)
                logger.warning(
                    "Device heartbeat timeout — marked offline",
                    extra={
                        "event": "heartbeat_timeout",
                        "device_id": device_id,
                        "idle_seconds": now - info.last_seen,
                    },
                )
        return timed_out

    # ------------------------------------------------------------------
    # 非 WebSocket 在线通道
    # ------------------------------------------------------------------
    #
    # UCM 是在线态的唯一权威,可此前它只认 WebSocket:HA 里的灯、NATS 上的 edge
    # worker、tailnet 节点、局域网广播的设备,各自把"在不在线"记在别处(UDM 状态、
    # MasterBrain 的 worker 表、headscale……)。于是"在线"有四个来源,UCM 名为权威、
    # 实为半个。通道把它们收回来:WS 逻辑逐字不变,其余来源经 report_presence 报进来。

    #: 已知通道。WS 不在其中 —— 它仍由 register_connection / mark_offline 表达。
    PRESENCE_CHANNELS = ("bridge", "nats", "tailnet", "lan", "local")

    #: 靠周期性上报维持的通道,超过这么久没报就不算在线(桥与 tailnet 是事件/对账驱动,不过期)。
    CHANNEL_TTL_S = {"nats": 45.0, "lan": 900.0, "local": 900.0}

    def report_presence(
        self,
        device_id: str,
        channel: str,
        online: bool,
        *,
        routable: Optional[bool] = None,
        detail: Optional[Dict[str, Any]] = None,
    ) -> None:
        """某个非 WS 来源报告一台设备此刻在不在线。"""
        if not device_id or channel not in self.PRESENCE_CHANNELS:
            raise ValueError(f"unknown presence channel {channel!r} (known: {self.PRESENCE_CHANNELS})")
        rec = self._channels.setdefault(device_id, {}).setdefault(channel, {})
        rec.update(
            {
                "online": bool(online),
                "routable": bool(online if routable is None else routable),
                "last_seen": time.time() if online else rec.get("last_seen", 0.0),
                "detail": dict(detail or {}),
            }
        )

    def clear_presence(self, device_id: str, channel: Optional[str] = None) -> None:
        """设备被移除时清掉它的通道记录(channel=None 清全部)。"""
        if channel is None:
            self._channels.pop(device_id, None)
        else:
            self._channels.get(device_id, {}).pop(channel, None)

    def _channel_live(self, channel: str, rec: Dict[str, Any], now: float) -> bool:
        if not rec.get("online"):
            return False
        ttl = self.CHANNEL_TTL_S.get(channel)
        return ttl is None or (now - float(rec.get("last_seen") or 0.0)) <= ttl

    def channel_presence(self, device_id: str) -> Dict[str, Dict[str, Any]]:
        """一台设备在各个通道上的在线情况(含 WS),供面板与智能体解释"为什么在线/不在线"。"""
        now = time.time()
        out: Dict[str, Dict[str, Any]] = {}
        info = self._connections.get(device_id)
        if info is not None:
            transport = getattr(self._websockets.get(device_id), "transport", None)
            out[transport if isinstance(transport, str) else "websocket"] = {
                "online": device_id in self._websockets and bool(info.routable),
                "routable": bool(info.routable),
                "last_seen": info.last_seen,
            }
        for ch, rec in self._channels.get(device_id, {}).items():
            out[ch] = {**rec, "online": self._channel_live(ch, rec, now)}
        return out

    def channel_entries(self, channel: str) -> Dict[str, Dict[str, Any]]:
        """某通道上当前在线的全部设备:device_id → {online, routable, last_seen, detail}。"""
        now = time.time()
        return {
            did: {**rec, "online": True}
            for did, chans in self._channels.items()
            for ch, rec in chans.items()
            if ch == channel and self._channel_live(ch, rec, now)
        }

    def is_present(self, device_id: str) -> bool:
        """任一通道在线。``is_device_connected`` 语义不变(仍只表示有 WS 句柄)。"""
        return any(c.get("online") for c in self.channel_presence(device_id).values())

    def get_presence_view(self) -> Dict[str, Dict[str, Any]]:
        """返回所有已知设备的 presence 快照。

        键为 device_id，值包含：online、routable、last_seen、state。
        这是 UCM 的 authoritative presence projection。
        """
        result: Dict[str, Dict[str, Any]] = {}
        for device_id, info in self._connections.items():
            connected = device_id in self._websockets
            result[device_id] = {
                "device_id": device_id,
                "online": connected and info.routable,
                "routable": info.routable,
                "last_seen": info.last_seen,
                "state": info.state if isinstance(info.state, str) else info.state.value,
                "total_reconnects": info.total_reconnects,
            }
        # 没有 WS 的设备:取非 WS 通道里在线的那一条(WS 条目上面已给,逐字不变)。
        now = time.time()
        for device_id, chans in self._channels.items():
            if device_id in result:
                continue
            live = [(ch, r) for ch, r in chans.items() if self._channel_live(ch, r, now)]
            best_ch, best = max(live, key=lambda cr: cr[1].get("last_seen") or 0.0) if live else (None, None)
            last = max((float(r.get("last_seen") or 0.0) for r in chans.values()), default=0.0)
            result[device_id] = {
                "device_id": device_id,
                "online": best is not None,
                "routable": bool(best and best.get("routable")),
                "last_seen": last,
                "state": "connected" if best is not None else "disconnected",
                "total_reconnects": 0,
                "channel": best_ch,
            }
        return result

    # ------------------------------------------------------------------
    # 消息发送（带超时控制 + 指数退避重试）
    # ------------------------------------------------------------------

    async def send_to_device(
        self,
        device_id: str,
        message: Dict[str, Any],
        *,
        retries: int = _DEFAULT_RETRIES,
        timeout: float = _DEFAULT_TIMEOUT,
    ) -> bool:
        """
        向指定设备发送消息。

        优先使用此刻登记的连接（通常是 WebSocket）；它断了而设备还有直连（TCP / UDP / MQTT / mesh …），换到直连上发；
        都没有再尝试 gateway 的 device_router 或 websocket_manager（HTTP fallback）。

        Returns:
            True 表示发送成功，False 表示发送失败。
        """
        # 1. 本地直连 WebSocket
        ws = self._websockets.get(device_id)
        if ws is not None:
            success = await self._send_with_retry(ws, device_id, message, retries, timeout)
            if success:
                return True
        # 这条发不出去（或本来就没有）：设备在别的协议上还通着就换过去
        try:
            resumed = await upper_ports.resolve("gateway.direct_ingress.resume")(device_id, dropped=ws)
        except Exception as exc:  # noqa: BLE001 — 没有网关那一层时照旧
            logger.debug("direct link unavailable for %s: %s", device_id, exc)
            resumed = False
        if resumed:
            return await self._send_with_retry(self._websockets[device_id], device_id, message, retries, timeout)
        if ws is not None:
            await self.unregister_connection(device_id)

        # 2. 尝试通过 gateway websocket_manager 发送
        try:
            gw_ws_manager = upper_ports.resolve("gateway.app.websocket_manager")

            if gw_ws_manager and gw_ws_manager.is_device_connected(device_id):
                AIPMessage = upper_ports.resolve("gateway.protocol.AIPMessage")
                MessageType = upper_ports.resolve("gateway.protocol.MessageType")

                aip_msg = AIPMessage(
                    type=MessageType.COMMAND,
                    device_id=device_id,
                    payload=message,
                )
                return await asyncio.wait_for(
                    gw_ws_manager.send_message(device_id, aip_msg),
                    timeout=timeout,
                )
        except Exception as exc:
            logger.debug(
                "Gateway websocket_manager unavailable",
                extra={"event": "fallback_gw_ws", "device_id": device_id, "reason": str(exc)},
            )

        # 3. 尝试通过 device_router 发送（保底）
        try:
            device_router = upper_ports.resolve("gateway.device_router.device_router")

            device = device_router.get_device(device_id)
            if device and getattr(device, "websocket", None):
                await asyncio.wait_for(
                    device.websocket.send_json(message),
                    timeout=timeout,
                )
                return True
        except Exception as exc:
            logger.debug(
                "device_router fallback failed",
                extra={"event": "fallback_device_router", "device_id": device_id, "reason": str(exc)},
            )

        logger.warning(
            "Failed to send message to device — device not reachable",
            extra={"event": "send_failed", "device_id": device_id},
        )
        return False

    async def _send_with_retry(
        self,
        websocket: WebSocket,
        device_id: str,
        message: Dict[str, Any],
        retries: int,
        timeout: float,
    ) -> bool:
        """带指数退避的 WebSocket 发送。"""
        delay = self._BACKOFF_BASE
        for attempt in range(1, retries + 1):
            try:
                await asyncio.wait_for(websocket.send_json(message), timeout=timeout)
                logger.debug(
                    "Message sent",
                    extra={"event": "send_ok", "device_id": device_id, "attempt": attempt},
                )
                return True
            except asyncio.TimeoutError:
                logger.warning(
                    "Send timeout",
                    extra={"event": "send_timeout", "device_id": device_id, "attempt": attempt},
                )
            except Exception as exc:
                logger.warning(
                    "Send error",
                    extra={"event": "send_error", "device_id": device_id, "attempt": attempt, "reason": str(exc)},
                )
            if attempt < retries:
                await asyncio.sleep(delay)
                delay = min(delay * 2, self._MAX_BACKOFF_DELAY)
        return False

    # ------------------------------------------------------------------
    # 广播
    # ------------------------------------------------------------------

    async def broadcast(self, message: Dict[str, Any]) -> None:
        """广播消息给所有已连接设备。"""
        failed: List[str] = []
        for device_id, ws in list(self._websockets.items()):
            try:
                await ws.send_json(message)
            except Exception as exc:
                logger.warning(
                    "Broadcast to device failed",
                    extra={"event": "broadcast_fail", "device_id": device_id, "reason": str(exc)},
                )
                failed.append(device_id)
        for device_id in failed:
            await self.unregister_connection(device_id)

    # ------------------------------------------------------------------
    # 设备查询
    # ------------------------------------------------------------------

    def get_all_devices(self) -> Dict[str, Any]:
        """
        返回所有已知设备的合并字典（本地 + gateway + device_router）。

        键为 device_id，值为设备信息 dict。
        """
        result: Dict[str, Any] = {}

        # 本地已注册 WebSocket 连接
        #
        # 在线与否必须【读 routable】,不能写死 True。mark_offline() 的语义就是
        # "软下线":刻意保留 _connections 条目(留住 last_seen 历史),只把
        # routable 置 False、state 置 DISCONNECTED(见第 193-204 行)。此前这里
        # 无脑遍历 _connections 并硬编码 status="online"/online=True,等于把
        # mark_offline 的效果完全抹掉 —— 心跳超时被软下线的设备,在
        # get_all_devices() 里照样是在线,调用方据此继续往一个已经不可路由的
        # 设备派活。
        for device_id, info in self._connections.items():
            _routable = bool(getattr(info, "routable", True))
            result[device_id] = {
                "device_id": device_id,
                "status": "online" if _routable else "offline",
                "online": _routable,
                "source": "unified_ws",
                "connected_at": info.connected_at.isoformat() if info.connected_at else None,
                **info.metadata,
            }

        # 合并 gateway websocket_manager 设备
        try:
            gw_ws_manager = upper_ports.resolve("gateway.app.websocket_manager")

            if gw_ws_manager:
                for did in gw_ws_manager.get_connected_devices():
                    if did not in result:
                        result[did] = {
                            "device_id": did,
                            "device_type": "unknown",
                            "status": "online",
                            "online": True,
                            "source": "gateway_ws",
                        }
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)

        # 合并 device_router 设备
        try:
            device_router = upper_ports.resolve("gateway.device_router.device_router")

            for did, device in device_router.devices.items():
                if did not in result:
                    result[did] = device.to_dict()
                    result[did]["online"] = True
                    result[did]["source"] = "device_router"
                else:
                    result[did]["online"] = True
                    result[did]["status"] = "online"
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)

        return result

    def get_connected_device_ids(self) -> List[str]:
        """返回当前直连的设备 ID 列表。"""
        return list(self._websockets.keys())

    # ------------------------------------------------------------------
    # 状态订阅（供 Dashboard WebSocket 使用）
    # ------------------------------------------------------------------

    async def subscribe_status(self, websocket: WebSocket) -> None:
        """订阅状态推送。"""
        await websocket.accept()
        self._status_subscribers.append(websocket)

    def unsubscribe_status(self, websocket: WebSocket) -> None:
        """取消状态推送订阅。"""
        try:
            self._status_subscribers.remove(websocket)
        except ValueError:
            pass

    async def _broadcast_status(self, status: Dict[str, Any]) -> None:
        failed = []
        for ws in list(self._status_subscribers):
            try:
                await ws.send_json(status)
            except Exception:
                failed.append(ws)
        for ws in failed:
            self.unsubscribe_status(ws)

    # ------------------------------------------------------------------
    # Request-Response 模式（命令 + 等待设备回传）
    # ------------------------------------------------------------------

    async def send_command_and_wait(
        self,
        device_id: str,
        command: str,
        params: Dict[str, Any],
        timeout: float = 15.0,
    ) -> Dict[str, Any]:
        """发送命令并等待设备回传结果（request-response 模式）。"""
        command_id = f"cmd_{uuid.uuid4().hex[:12]}"
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        self._pending_responses[command_id] = future
        self._waiting_on[command_id] = device_id
        self._inflight[device_id] = self._inflight.get(device_id, 0) + 1

        message = {
            "type": "command",
            "command_id": command_id,
            "command": command,
            "params": params,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        try:
            sent = await self.send_to_device(device_id, message)
            if not sent:
                return {"error": f"Failed to send command to device {device_id}"}
            return await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            return {"error": f"Command {command_id} timed out after {timeout}s"}
        finally:
            self._pending_responses.pop(command_id, None)
            self._waiting_on.pop(command_id, None)
            left = self._inflight.get(device_id, 1) - 1
            if left > 0:
                self._inflight[device_id] = left
            else:
                self._inflight.pop(device_id, None)

    def inflight(self, device_id: str) -> int:
        """这台设备此刻有几条下发在等结果(设备整体卡的「忙不忙」)。"""
        return self._inflight.get(device_id, 0)

    def resolve_command_response(self, command_id: str, payload: Dict[str, Any]) -> None:
        """设备回传 command_result 时调用，唤醒等待中的 Future。"""
        future = self._pending_responses.get(command_id)
        if future and not future.done():
            future.set_result(payload)
            logger.debug(
                "Command response resolved",
                extra={"event": "cmd_resolved", "command_id": command_id},
            )

    async def push_command_result(self, command_result_dict: Dict[str, Any]) -> None:
        """推送命令执行结果到所有 status 订阅者。"""
        cmd_id = command_result_dict.get("command_id")
        if cmd_id:
            self.resolve_command_response(cmd_id, command_result_dict)

        payload = {
            "type": "command_result",
            "data": command_result_dict,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._broadcast_status(payload)


# ============================================================================
# 进程级单例访问函数
# ============================================================================


_manager: Optional[UnifiedConnectionManager] = None


def get_unified_connection_manager() -> UnifiedConnectionManager:
    """返回进程级 UnifiedConnectionManager 单例。"""
    global _manager
    if _manager is None:
        _manager = UnifiedConnectionManager()
    return _manager


def reset_unified_connection_manager() -> None:
    """测试用:丢掉单例(连同它的连接表与在线通道)。"""
    global _manager
    _manager = None
    UnifiedConnectionManager._instance = None
