"""galaxy_gateway/direct_ingress.py —— 不经 WebSocket 上来的设备消息，走和 WebSocket 同一个入口。

一种消息（AIP v3）、多种协议：设备不一定说得了 WebSocket，所以局域网 TCP / UDP、MQTT、Tailscale 点对点、多跳 mesh
都能把同一种帧送上来。可这些协议此前只有「发」是真的：UDP 收到就丢（留着 TODO），MQTT 从不订阅，Tailscale 点对点发到一个
没人听的事件上，TCP / mesh 交给早已退役的旧处理链（那里的 ``command_result`` 只写一行日志，下命令的那边只能等到超时）；
WebSocket 一断，直连明明还通，中心也当设备不在线。

现在各协议的适配器只管收发字节，收到的帧都交到这里：

* **认人**：和 WebSocket 入口认同一套凭证（配对令牌只认签给的那台设备），不过不受理（:func:`authenticated_sender`）；
* **处理**：交给规范入口 ``AndroidBridge.handle_message``，回包从来的那条协议回去；
* **顶上**：每台设备在每种协议上有一条 :class:`DirectLink`，样子和 WebSocket 一样（``send_json`` / ``close``）。WebSocket 没了、
  直连还在，就把它登记成这台设备此刻的连接（UCM 仍是唯一的连接账本），在线判断、下发、等回包全都照旧；
  WebSocket 回来重新登记，自然换回去。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Dict, Optional

logger = logging.getLogger("Galaxy.Gateway.DirectIngress")

#: 几种直连都通时先用哪种（越靠前越优先）。不丢包、直接连着的在前。
PREFERENCE = ("tcp", "tailscale_p2p", "mqtt", "mesh", "udp")

#: 没有「连接断开」这回事的协议：多久没听到就当它不在了（与设备心跳的 120 秒口径一致）。
SILENCE_LIMIT_S = 120.0
CONNECTIONLESS = frozenset({"udp", "mqtt", "mesh"})

_links: Dict[str, Dict[str, "DirectLink"]] = {}
_turns: set = set()


class DirectLink:
    """一台设备在一种协议上的直连。对上层就是一条连接：``send_json`` 发不出去会抛，``close`` 由中心断开。"""

    def __init__(self, device_id: str, transport: str, adapter: Any) -> None:
        self.device_id = device_id
        self.transport = transport
        self._adapter = adapter
        self.token = ""
        self.heard = time.monotonic()
        self.closed = False

    @property
    def alive(self) -> bool:
        if self.closed:
            return False
        return self.transport not in CONNECTIONLESS or time.monotonic() - self.heard <= SILENCE_LIMIT_S

    async def send_json(self, frame: Dict[str, Any]) -> None:
        if self.closed:
            raise ConnectionError(f"{self.transport} link to {self.device_id} is closed")
        out = await self._adapter.send({k: v for k, v in frame.items() if not str(k).startswith("_")}, self.device_id)
        if not (out or {}).get("success"):
            raise ConnectionError(str((out or {}).get("error") or f"{self.transport} send failed"))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        await self._adapter.drop_peer(self.device_id)
        await lost(self.device_id, self.transport)


def authenticated_sender(message: Dict[str, Any]) -> Optional[str]:
    """这一帧是谁发的：和 WebSocket 入口认同一套凭证（配对令牌只认签给的那台设备）；不过返回 None。"""
    from core.participant_admission import evaluate_ingress_authentication

    verdict = evaluate_ingress_authentication(message)
    if verdict.get("token_valid") or verdict.get("state") == "not_enforced_no_token":
        return str(message.get("device_id") or "").strip() or None
    return None


def handler(transport: str, adapter: Any) -> Callable[[str, Dict[str, Any]], Awaitable[Optional[Dict[str, Any]]]]:
    """某种协议的收信口：适配器认过人之后，把 ``(device_id, 帧)`` 交进来，返回要从原路回去的帧。"""

    async def receive(device_id: str, message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        return await _receive(transport, adapter, device_id, message)

    return receive


async def _receive(transport: str, adapter: Any, device_id: str, message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    from core.participant_admission import extract_ingress_token
    from galaxy_gateway.android_bridge import android_bridge
    from galaxy_gateway.device_turns import runs_an_agent_turn

    if not str(message.get("type") or ""):
        return None  # 无类型帧（如探测）不进处理器
    link = _links.setdefault(device_id, {}).get(transport)
    if link is None or link.closed:
        link = _links[device_id][transport] = DirectLink(device_id, transport, adapter)
    link.heard = time.monotonic()
    link.token = extract_ingress_token(message)[0] or link.token
    message["device_id"] = device_id
    message.setdefault("_ingress_path", f"{transport}://{device_id}")
    message.setdefault("_ingress_classification", "canonical")

    registering = message.get("type") == "device_register"
    socket = _handle(device_id) if registering else None
    if not registering:
        await resume(device_id)
    if runs_an_agent_turn(message):  # 一整轮在后台跑：这一轮里设备的批准、心跳走的是同一条路
        task = asyncio.get_running_loop().create_task(_run_turn(android_bridge, link, message))
        _turns.add(task)
        task.add_done_callback(_turns.discard)
        return None
    response = await android_bridge.handle_message(link, message)
    if registering and (response or {}).get("success") is True:
        if socket is not None and not isinstance(socket, DirectLink):
            await _use(device_id, socket)  # WebSocket 还连着：登记归登记，连接仍用它
        from galaxy_gateway.routes.websocket import _resend_a2a

        task = asyncio.get_running_loop().create_task(_resend_a2a(device_id))
        _turns.add(task)
        task.add_done_callback(_turns.discard)
    if (response or {}).get("type") == "auth_failed":
        await link.send_json(response)
        await link.close()
        return None
    return response


async def _run_turn(bridge: Any, link: DirectLink, message: Dict[str, Any]) -> None:
    try:
        response = await bridge.handle_message(link, message)
        if response is not None:
            await link.send_json(response)
    except Exception as exc:  # noqa: BLE001 — 连接已经断了：这一轮本身照样做完
        logger.info("%s turn reply not delivered for %s: %s", link.transport, link.device_id, exc)


def _handle(device_id: str) -> Any:
    from core.unified.connection_manager import get_unified_connection_manager

    return get_unified_connection_manager().get_socket(device_id)


async def _use(device_id: str, connection: Any) -> None:
    """把 ``connection`` 登记成这台设备此刻的连接（UCM、规范入口、路由器一起换）。"""
    from core.unified.connection_manager import get_unified_connection_manager
    from galaxy_gateway.android_bridge import android_bridge

    await get_unified_connection_manager().reconnect_patch(device_id, connection)
    await android_bridge.reconnect_device(device_id, connection)


def _best(device_id: str) -> Optional[DirectLink]:
    links = _links.get(device_id) or {}
    for transport in PREFERENCE:
        link = links.get(transport)
        # 令牌此刻还作数才能顶上：设备离开 / 被拉黑时中心断的是 WebSocket，不能转头又从直连把它接回来
        if link is not None and link.alive and authenticated_sender({"device_id": device_id, "token": link.token}):
            return link
    return None


async def resume(device_id: str, dropped: Any = None) -> bool:
    """这台设备此刻没有可用的连接（或 ``dropped`` 那条刚断）时，换到还通着的直连上。返回之后有没有连接可用。"""
    from galaxy_gateway.android_bridge import android_bridge

    current = _handle(device_id)
    if current is not None and current is not dropped:
        if not isinstance(current, DirectLink):
            return True  # WebSocket 连着，用不着直连
        best = _best(device_id)
        if best is None or best is current:
            return current.alive
        if current.alive and PREFERENCE.index(current.transport) < PREFERENCE.index(best.transport):
            return True
    else:
        best = _best(device_id)
    if best is None or android_bridge.get_device(device_id) is None:
        return False  # 没登记过的设备先登记（与 WebSocket 入口同一条规矩）
    logger.info("设备 %s 换到 %s 直连", device_id, best.transport)
    await _use(device_id, best)
    return True


async def lost(device_id: str, transport: str) -> None:
    """这台设备在这种协议上的直连没了；它正用着这条的话，换别的，没有别的才算断开。"""
    link = (_links.get(device_id) or {}).pop(transport, None)
    if not _links.get(device_id):
        _links.pop(device_id, None)
    if link is None:
        return
    link.closed = True
    if _handle(device_id) is link:
        from galaxy_gateway.android_bridge import android_bridge

        if not await resume(device_id, dropped=link):
            await android_bridge.disconnect_device(device_id, websocket=link)


async def sweep() -> None:
    """清掉太久没声音的（UDP / MQTT / mesh 没有「断开」这回事，只能按多久没听到判）。"""
    for device_id, links in list(_links.items()):
        for transport, link in list(links.items()):
            if not link.alive:
                await link.close()


def reset() -> None:
    """进程退出 / 测试：忘掉全部直连。"""
    _links.clear()


__all__ = ["DirectLink", "authenticated_sender", "handler", "lost", "resume", "sweep", "reset"]
