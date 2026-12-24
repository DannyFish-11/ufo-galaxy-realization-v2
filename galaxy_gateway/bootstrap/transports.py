"""galaxy_gateway/bootstrap/transports.py — 一个进程装一次传输适配器(AIPTransport,跨设备整体方案阶段 6)。

一种消息(AIP v3)、多种传输、自动选路:``core.aip_transport`` 按消息需求与链路历史挑一条传输发出去。可这些传输
此前只在**独立运行网关**时(``lifecycle.lifespan`` 的 Phase 8)装上;桌面版(``main.py`` → 主 app 挂载网关)
刻意不跑那段 lifespan,于是**一个适配器都没有**:每次 ``get_aip_transport().send`` 都回「没有可用传输」,
调用方再自己直接写 WebSocket。TCP 直连、UDP、多跳 mesh、Tailscale 点对点在桌面版上都不存在。

现在两条启动路径都调这一个函数:

* 同一个进程只装一次(第二次调直接返回上次的结果),不会重复注册、重复绑端口;
* 「websocket」这条传输走规范设备入口上真的连接(``UnifiedConnectionManager``)。此前它接的是网关自己的
  ``WebSocketManager`` —— 那里从没有任何连接(见 ``core/adapters/websocket_adapter.py``),这条传输从没投递成功过;
* 端口被占(同一台机器上另一个 Galaxy 进程已经在听)时,那个适配器只发不收,日志里说清是哪个端口、怎么换
  (``GALAXY_AIP_TCP_PORT`` / ``GALAXY_AIP_UDP_PORT`` / ``GALAXY_MESH_PORT``),不让启动失败;
* MQTT 只在配了 ``MQTT_BROKER`` 时装(没配就是后台对着 localhost:1883 无休止地重连)。

NATS 不在这里:它是任务分发总线,和传输并列,不是一个传输。
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from typing import Any, Dict

logger = logging.getLogger("Galaxy.Gateway.Transports")

#: 本进程装好的结果(适配器 → 状态);装过就不再装。
_status: Dict[str, str] = {}
_tasks: set = set()


class CanonicalSockets:
    """把规范设备入口上真的连接包成 ``WebSocketAdapter`` 要的样子(``send_message`` / ``is_device_connected``)。"""

    @staticmethod
    def _ucm() -> Any:
        from core.unified.connection_manager import get_unified_connection_manager

        return get_unified_connection_manager()

    async def send_message(self, device_id: str, message: Any) -> bool:
        frame = message.model_dump(mode="json") if hasattr(message, "model_dump") else dict(message)
        # 选路用的内部标记(``_transport`` 等)不出现在 AIP v3 帧里;直接写 WebSocket 的那条兜底路径也从不带它们
        frame = {k: v for k, v in frame.items() if not str(k).startswith("_")}
        return bool(await self._ucm().send_to_device(device_id, frame))

    def is_device_connected(self, device_id: str) -> bool:
        """只认真的 WebSocket。直连顶上来的那条归它自己的适配器,不在这里冒充。"""
        from galaxy_gateway.direct_ingress import DirectLink

        connection = self._ucm().get_socket(device_id)
        return connection is not None and not isinstance(connection, DirectLink)


def _port(name: str, default: str) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return int(default)


async def _listen(status: Dict[str, str], name: str, start: Any, port: int, env: str) -> bool:
    try:
        await start()
    except OSError as exc:
        status[name] = f"send-only: port {port} busy"
        logger.warning(
            "传输 %s 的端口 %d 被占(这台机器上可能还有一个 Galaxy 进程):只发不收。要两边都收,给其中一个设 %s=<别的端口>(%s)",
            name,
            port,
            env,
            exc,
        )
        return False
    status[name] = f"listening:{port}"
    return True


def _receives(adapter: Any) -> None:
    """这种协议上收到的帧:认人、处理、断开,都接到同一个收信口。"""
    from galaxy_gateway import direct_ingress

    adapter.set_authenticator(direct_ingress.authenticated_sender)
    adapter.set_message_handler(direct_ingress.handler(adapter.transport_type, adapter))
    adapter.set_peer_lost(direct_ingress.lost)


async def register_transport_adapters() -> Dict[str, str]:
    """给本进程的 AIPTransport 装上全部传输适配器;返回每个适配器的状态。同一进程第二次调用直接返回上次的结果。

    收得到信的(TCP / UDP / MQTT / Tailscale 点对点 / mesh)都接到 ``galaxy_gateway/direct_ingress.py``,与 WebSocket 同一个入口。
    """
    if _status:
        return dict(_status)
    from core.adapters import (
        BLEAdapter,
        CANBusAdapter,
        DBusAdapter,
        MQTTAdapter,
        SerialAdapter,
        TCPAdapter,
        UDPAdapter,
        WebSocketAdapter,
    )
    from core.aip_transport import get_aip_transport
    from galaxy_gateway import direct_ingress

    transport = get_aip_transport()
    status: Dict[str, str] = {}

    transport.register_adapter(WebSocketAdapter(CanonicalSockets()))
    status["websocket"] = "registered"

    # Tailscale 点对点:在同一个 tailnet 里的设备不经网关直连
    try:
        from core.adapters.tailscale_p2p_adapter import TailscaleP2PAdapter

        ts = TailscaleP2PAdapter()
        _receives(ts)
        if await ts.initialize():
            transport.register_adapter(ts)
            status["tailscale_p2p"] = "registered"
            try:
                await ts.start_server()
                status["tailscale_p2p"] = "listening"
            except Exception as exc:  # noqa: BLE001 — 只发不收
                logger.warning("Tailscale 点对点入站没起来(只发不收): %s", exc)
        else:
            status["tailscale_p2p"] = "skipped: tailscale not available"
    except Exception as exc:  # noqa: BLE001
        status["tailscale_p2p"] = f"skipped: {exc}"

    if os.environ.get("MQTT_BROKER", "").strip():
        mqtt = MQTTAdapter()
        _receives(mqtt)
        transport.register_adapter(mqtt)
        status["mqtt"] = "registered"
    else:
        status["mqtt"] = "skipped: MQTT_BROKER not set"

    tcp_port = _port("GALAXY_AIP_TCP_PORT", "19421")
    tcp = TCPAdapter(local_port=tcp_port)
    udp_port = _port("GALAXY_AIP_UDP_PORT", "19422")
    udp = UDPAdapter(local_port=udp_port)
    for adapter in (tcp, udp, BLEAdapter(), SerialAdapter(), DBusAdapter(), CANBusAdapter()):
        transport.register_adapter(adapter)
        status[adapter.transport_type] = "registered"

    _receives(tcp)
    _receives(udp)
    if await _listen(status, "tcp", tcp.start_server, tcp_port, "GALAXY_AIP_TCP_PORT"):
        # 在局域网里广播这个 TCP 入口(lan_discovery 按 _galaxy-aip3 找对端)。zeroconf 注册是阻塞的、
        # 这里要好几秒:放到后台线程,不卡住启动、也不卡住事件循环
        threading.Thread(target=tcp.register_local_service, args=("local",), daemon=True).start()
    await _listen(status, "udp", udp.start, udp_port, "GALAXY_AIP_UDP_PORT")

    # AODV 多跳 mesh:peers 来自局域网发现镜像进 UDM 的 mDNS 记录;没有 peers 时它不可用,单机部署下沉默
    try:
        from core.adapters.mesh_routing_adapter import MeshRoutingAdapter

        mesh_port = _port("GALAXY_MESH_PORT", "19422")
        mesh = MeshRoutingAdapter(node_id=os.getenv("GALAXY_MESH_NODE_ID", "gateway"), local_port=mesh_port)
        if await _listen(status, "mesh", mesh.start_server, mesh_port, "GALAXY_MESH_PORT"):
            mesh.refresh_neighbors_from_discovery()
            mesh.set_message_handler(_mesh_inbound(direct_ingress.handler("mesh", mesh), mesh))
            # 信封桥:发现型邻接指向对端普通 tcp 端口,mesh 信封帧会打到 tcp 适配器
            tcp.set_envelope_handler(mesh.handle_envelope)
        transport.register_adapter(mesh)
    except Exception as exc:  # noqa: BLE001
        status["mesh"] = f"skipped: {exc}"

    sweeper = asyncio.get_running_loop().create_task(_sweep_forever())
    _tasks.add(sweeper)
    _status.update(status)
    logger.info("AIPTransport 传输适配器: %s(选路候选:%s)", status, transport.list_adapters())
    return dict(status)


def _mesh_inbound(receive: Any, mesh: Any) -> Any:
    from galaxy_gateway.direct_ingress import authenticated_sender

    async def on_mesh_message(aip: dict, meta: dict) -> None:
        # 信封里的 src 谁都能填:认帧里的凭证。抛出去,对端会在回执里看到没被受理,不会以为送到了。
        sender = authenticated_sender(aip)
        if sender is None:
            logger.warning("mesh 上来的帧没带有效凭证,不受理: src=%s type=%s", meta.get("src"), aip.get("type"))
            raise PermissionError("not_authenticated")

        async def handle() -> None:
            response = await receive(sender, aip)
            if response is not None:
                await mesh.send(response, sender)

        # 先让回执原路回去(中继的每一跳都开着连接等它),处理与回话另走一帧
        task = asyncio.get_running_loop().create_task(handle())
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)

    return on_mesh_message


async def _sweep_forever() -> None:
    from galaxy_gateway.direct_ingress import sweep

    while True:
        await asyncio.sleep(30)
        try:
            await sweep()
        except Exception as exc:  # noqa: BLE001
            logger.warning("清理没声音的直连失败: %s", exc)


async def close_transport_adapters() -> None:
    """关掉本进程装的适配器的监听(测试与进程退出用);之后可以再装一次。"""
    from core.aip_transport import get_aip_transport
    from galaxy_gateway import direct_ingress

    transport = get_aip_transport()
    for name in list(_status):
        adapter = transport.get_adapter(name)
        close = getattr(adapter, "close", None)
        if close is not None:
            try:
                await close()
            except Exception as exc:  # noqa: BLE001
                logger.debug("关传输 %s 失败: %s", name, exc)
        transport.unregister_adapter(name)
    _status.clear()
    for task in list(_tasks):
        task.cancel()
    _tasks.clear()
    direct_ingress.reset()
