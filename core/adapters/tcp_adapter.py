"""
core/adapters/tcp_adapter.py — TCP P2P 传输适配器

基于 TCP 的 P2P 直连传输。
适用场景: 同一局域网内设备直连、Mesh 网络点对点通信。

特性:
- 自动发现同一局域网内的 Galaxy 设备 (mDNS/zeroconf)
- 长连接保持，心跳检测
- 自动重连
"""

import asyncio
import json
import logging
import os
import socket
import time
from typing import Any, Dict, List, Optional

from core.aip_transport import TransportAdapter

logger = logging.getLogger("Galaxy.Adapter.TCP")

# mDNS 可选依赖
try:
    import zeroconf

    ZEROCONF_AVAILABLE = True
except ImportError:
    ZEROCONF_AVAILABLE = False

# Galaxy TCP P2P 服务标识
GALAXY_SERVICE_TYPE = "_galaxy-aip3._tcp.local."
DEFAULT_PORT = 19421
HEARTBEAT_INTERVAL = 30.0
# 可配置的最大消息大小（字节），默认 10MB
MAX_MESSAGE_SIZE = int(os.getenv("GALAXY_MAX_MESSAGE_SIZE", "10485760"))


class TCPAdapter(TransportAdapter):
    """TCP P2P 传输适配器。

    通过 TCP socket 直接连接目标设备，不经过网关。
    适用于 Mesh 网络中的点对点通信。
    """

    @property
    def transport_type(self) -> str:
        return "tcp"

    def __init__(self, local_port: int = DEFAULT_PORT) -> None:
        self._local_port = local_port
        self._peers: Dict[str, "PeerConnection"] = {}  # device_id → 此刻用哪条连接(最近说话的那条)
        self._connections: Dict[str, List["PeerConnection"]] = {}  # device_id → 还开着的全部连接
        self._server: Optional[asyncio.Server] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._running = False
        # mesh 信封处理器:async handler(message_dict) -> Optional[dict](应答帧)。
        self._envelope_handler = None

    def set_envelope_handler(self, handler) -> None:
        """接入 mesh 信封消费方(带 message_type 的帧,lifecycle 接 mesh 适配器)。

        为什么在这里分流:mesh 邻接来自 UDM 的 mDNS 记录,端口是各对端广播的
        **本端口**(普通协议端口),不是 mesh 自己的监听端口 —— 信封帧必然打到
        这里。没有这个桥,mesh 经发现建立的邻接发出的每一帧都会被当普通帧丢弃。
        """
        self._envelope_handler = handler

    # -- TransportAdapter 接口 ---------------------------------------------

    async def send(self, message: Dict[str, Any], target: str) -> Dict[str, Any]:
        """通过 TCP 直连发送消息到目标设备。"""
        peer = self._peers.get(target)
        if not peer or not peer.connected:
            # 尝试解析 host:port 连接
            if ":" in target:
                host, port_str = target.rsplit(":", 1)
                try:
                    port = int(port_str)
                    result = await self._connect_and_send(host, port, message, target)
                    return result
                except ValueError:
                    pass
            return {"success": False, "error": f"TCP peer '{target}' not connected"}

        try:
            payload = json.dumps(message, ensure_ascii=False).encode("utf-8")
            peer.writer.write(len(payload).to_bytes(4, "big"))
            peer.writer.write(payload)
            await peer.writer.drain()
            return {"success": True, "via": "tcp", "bytes": len(payload)}
        except (ConnectionError, TimeoutError, OSError) as e:
            logger.warning("TCP send to '%s' failed: %s", target, e)
            await self._drop(peer)
            return {"success": False, "error": str(e)}
        except Exception as e:
            logger.error("TCP send to '%s' unexpected error: %s", target, e)
            await self._drop(peer)
            raise

    def _note(self, conn: "PeerConnection", device_id: str) -> None:
        """这台设备刚在这条连接上说了话:发给它的走这条(断线重连后是一条新连接,旧的那条不算数了)。"""
        if self._peers.get(device_id) is conn:
            return
        conn.device_id = device_id
        conn.connected = True
        opened = self._connections.setdefault(device_id, [])
        if conn not in opened:
            opened.append(conn)
        self._peers[device_id] = conn

    async def _drop(self, conn: "PeerConnection") -> None:
        """这条连接没了:设备还有别的开着的就用别的,一条都没有才报出去。"""
        conn.connected = False
        conn.writer.close()
        opened = self._connections.get(conn.device_id) or []
        if conn not in opened:
            return
        opened.remove(conn)
        if opened:
            if self._peers.get(conn.device_id) is conn:
                self._peers[conn.device_id] = opened[-1]
            return
        self._connections.pop(conn.device_id, None)
        self._peers.pop(conn.device_id, None)
        if self._peer_lost is not None and self._running:
            await self._peer_lost(conn.device_id, self.transport_type)

    async def drop_peer(self, device_id: str) -> None:
        """由中心断开这台设备的全部直连。"""
        for conn in list(self._connections.get(device_id) or []):
            await self._drop(conn)

    async def is_available(self, target: str) -> bool:
        peer = self._peers.get(target)
        return peer is not None and peer.connected

    async def broadcast(self, message: Dict[str, Any]) -> Dict[str, Any]:
        """广播到所有已连接的 TCP peer。"""
        results = {}
        for device_id in list(self._peers.keys()):
            results[device_id] = await self.send(message, device_id)
        # 整体成败必须由各条投递的【真实结果】推导,不能无条件报成功。
        # 这与 websocket_adapter 此前那个"投递失败被当成成功"是同一类缺陷:
        # results 里逐设备的 success 已经拿到了,却被丢在一边不看 —— 上层据此
        # 认为广播已送达,于是不重试、也不改走别的传输,失败的那些无声丢失。
        # 语义:有目标且【全部】成功才算成功;无目标视为成功(没有要送的东西)。
        _failed = [d for d, r in results.items() if not (r or {}).get("success")]
        if _failed:
            logger.warning(
                "TCP broadcast: %d/%d target(s) failed: %s",
                len(_failed),
                len(results),
                _failed[:5],
            )
        return {
            "success": not _failed,
            "via": "tcp",
            "results": results,
            "failed_targets": _failed,
        }

    async def close(self) -> None:
        self._running = False
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
        for peer in [c for opened in self._connections.values() for c in opened]:
            try:
                peer.writer.close()
                await peer.writer.wait_closed()
            except Exception:
                pass
        self._peers.clear()
        self._connections.clear()
        if self._server:
            self._server.close()
            await self._server.wait_closed()

    # -- 服务端启动 --------------------------------------------------------

    async def start_server(self) -> None:
        """启动 TCP 监听，等待其他设备连接。"""
        self._running = True
        self._server = await asyncio.start_server(self._handle_incoming, "0.0.0.0", self._local_port)
        logger.info("TCP P2P server listening on port %d", self._local_port)

        # 启动心跳
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    async def _handle_incoming(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """处理 incoming TCP 连接。"""
        addr = writer.get_extra_info("peername")
        logger.debug("TCP incoming connection from %s", addr)
        _keepalive(writer)
        conn = PeerConnection("", reader, writer)
        identity: Optional[str] = None  # 这条连接认证成了哪台设备
        token = ""  # 认证时带的凭证;后面的帧不必再带,替它补上(处理器照样逐帧校验,令牌作废立刻不受理)

        while self._running:
            try:
                # 读取 4 字节长度头
                len_bytes = await reader.readexactly(4)
                msg_len = int.from_bytes(len_bytes, "big")
                if msg_len > MAX_MESSAGE_SIZE:  # 可配置的消息大小上限
                    logger.warning("TCP message too large: %d bytes", msg_len)
                    break

                # 读取消息体
                data = await reader.readexactly(msg_len)
                message = json.loads(data.decode("utf-8"))

                # mesh 信封帧(有 message_type 无 type):桥接给 mesh,应答原路写回。
                if self._envelope_handler is not None and "message_type" in message:
                    try:
                        env_resp = await self._envelope_handler(message)
                        if env_resp is not None:
                            payload = json.dumps(env_resp, ensure_ascii=False, default=str).encode("utf-8")
                            writer.write(len(payload).to_bytes(4, "big") + payload)
                            await writer.drain()
                    except Exception as env_exc:  # noqa: BLE001
                        logger.warning("mesh 信封帧处理失败(连接保持): %s", env_exc)
                    continue

                if self._authenticator is not None:
                    if identity is None:
                        identity = self._authenticator(message)
                        token = _frame_token(message)
                    if identity is None:
                        logger.warning("TCP 直连没带有效凭证,断开: %s 自称 %s", addr, message.get("device_id"))
                        refusal = {"type": "auth_failed", "reason": "not_authenticated", "auth_enforced": True}
                        payload = json.dumps(refusal).encode("utf-8")
                        writer.write(len(payload).to_bytes(4, "big") + payload)
                        await writer.drain()
                        break
                    message["device_id"] = identity  # 认证成谁就是谁,后面的帧改口也不算
                    if token and not _frame_token(message):
                        message["_ingress_transport_token"] = token

                device_id = message.get("device_id", "")
                if device_id:
                    self._note(conn, device_id)

                logger.debug("TCP RX from %s: %s", device_id, message.get("type", "unknown"))
                response = await self._deliver(device_id, message)
                if response is not None:
                    payload = json.dumps(response, ensure_ascii=False, default=str).encode("utf-8")
                    writer.write(len(payload).to_bytes(4, "big") + payload)
                    await writer.drain()

            except asyncio.IncompleteReadError:
                break
            except Exception as e:
                logger.debug("TCP connection error from %s: %s", addr, e)
                break

        # 清理
        if conn.device_id:
            await self._drop(conn)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass

    # -- 客户端连接 --------------------------------------------------------

    async def connect_to_peer(self, host: str, port: int, device_id: str) -> Dict[str, Any]:
        """主动连接到 P2P 对等端。"""
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=10.0)

            self._note(PeerConnection(device_id, reader, writer), device_id)

            logger.info("TCP P2P connected to %s at %s:%d", device_id, host, port)
            return {"success": True, "device_id": device_id, "host": host, "port": port}

        except Exception as e:
            logger.warning("TCP P2P connect to %s:%d failed: %s", host, port, e)
            return {"success": False, "error": str(e)}

    async def _connect_and_send(self, host: str, port: int, message: Dict[str, Any], device_id: str) -> Dict[str, Any]:
        """临时连接到目标发送消息。"""
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=5.0)

            payload = json.dumps(message, ensure_ascii=False).encode("utf-8")
            writer.write(len(payload).to_bytes(4, "big"))
            writer.write(payload)
            await writer.drain()

            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

            return {"success": True, "via": "tcp", "bytes": len(payload)}

        except Exception as e:
            return {"success": False, "error": f"TCP connect-send failed: {e}"}

    # -- mDNS 服务发现 -----------------------------------------------------

    def register_local_service(self, device_id: str, port: Optional[int] = None) -> None:
        """注册本机 mDNS 服务，让其他设备发现。"""
        if not ZEROCONF_AVAILABLE:
            return

        try:
            from core.lan_address import detect_lan_ip

            # 修复:原来把枚举 IPVersion.AllV4 当 IP 地址列表传给 ServiceInfo
            # ("自动获取 IP"并不是该参数的语义),注册要么直接抛异常被吞、要么
            # 注册出无效记录——本机服务从未真正可被发现。
            #
            # 第二轮:探测收口到 core.lan_address(仓里原有六份各写各的实现)。
            # 原来的退路 gethostbyname(gethostname()) 在 Debian/Ubuntu 上常常解出
            # 127.0.1.1 —— 那会把一个**环回地址广播到局域网**,任何听到的设备拿到
            # 的都是指向它自己的地址。探不到就不注册,比注册一条必然连不通的记录好。
            local_ip = detect_lan_ip()
            if not local_ip:
                logger.warning("mDNS: 未探测到局域网地址,跳过服务注册(不广播环回地址)")
                return

            zc = zeroconf.Zeroconf()
            info = zeroconf.ServiceInfo(
                GALAXY_SERVICE_TYPE,
                f"{device_id}.{GALAXY_SERVICE_TYPE}",
                addresses=[socket.inet_aton(local_ip)],
                port=port or self._local_port,
                properties={"device_id": device_id, "version": "3.0"},
            )
            zc.register_service(info)
            logger.info("mDNS service registered: %s (%s) on port %d", device_id, local_ip, port or self._local_port)
        except Exception as e:
            logger.warning("mDNS register failed: %s", e)

    # -- 心跳 --------------------------------------------------------------

    async def _heartbeat_loop(self) -> None:
        """周期性发送心跳到所有 peer。"""
        while self._running:
            try:
                await asyncio.sleep(HEARTBEAT_INTERVAL)
                for device_id, peer in list(self._peers.items()):
                    if not peer.connected:
                        continue
                    try:
                        hb = {"type": "heartbeat", "device_id": "", "timestamp": int(time.time() * 1000)}
                        payload = json.dumps(hb).encode("utf-8")
                        peer.writer.write(len(payload).to_bytes(4, "big"))
                        peer.writer.write(payload)
                        await peer.writer.drain()
                    except Exception:
                        logger.debug("TCP heartbeat failed for %s, dropping the connection", device_id)
                        await self._drop(peer)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug("Heartbeat loop error: %s", e)


def _frame_token(message: Dict[str, Any]) -> str:
    from core.participant_admission import extract_ingress_token

    return extract_ingress_token(message)[0] or ""


def _keepalive(writer: asyncio.StreamWriter) -> None:
    """对端没打招呼就消失(手机走出 WiFi)时,一分钟左右由系统判断开;不设要等十几分钟。"""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for name, value in (("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3)):
            if hasattr(socket, name):
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)
    except OSError as exc:
        logger.debug("TCP keepalive not set: %s", exc)


class PeerConnection:
    """TCP P2P 对等连接。"""

    def __init__(self, device_id: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.device_id = device_id
        self.reader = reader
        self.writer = writer
        self.connected = False
        self.last_seen = 0.0
