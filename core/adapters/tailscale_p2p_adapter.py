"""
core.adapters.tailscale_p2p_adapter — Tailscale P2P Direct Transport Adapter
================================================================================
PR-28 — Tailscale WireGuard tunnel direct P2P transport for AIPTransport.

Tailscale creates an encrypted WireGuard overlay network where each device
gets a 100.x.x.x IP. Devices on the same tailnet can reach each other
directly via these IPs, even across NATs and firewalls.

This adapter enables AIPTransport to send AIP v3 messages directly through
Tailscale tunnels, bypassing the Galaxy Gateway WebSocket relay entirely.

Path characteristics:
    Same tailnet P2P:  latency ~5-20ms, encrypted WireGuard, NAT-traversal
    DERP relay fallback: latency ~80-300ms, still encrypted, global reach

Design:
- Persistent TCP connection pool (one per target device)
- Thread-safe connection management (asyncio.Lock)
- Periodic connection health check (60s interval, dead conns auto-purged)
- Explicit device_id → tailscale_ip registration (from MeshCoordinator)
- Peer cache from `tailscale status --json` (hostname → ts_ip)
- Fuzzy matching for device_id resolution

Usage:
    Registered automatically in lifecycle.py Phase 8 if Tailscale is available.
    AIPTransport auto-selects this adapter when target is on same tailnet.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any, Dict, Optional, Tuple

from core.aip_transport import TransportAdapter

logger = logging.getLogger("Galaxy.Adapter.TailscaleP2P")

# ── Constants ────────────────────────────────────────────────────────────

_DEFAULT_P2P_PORT = 19721  # Tailscale P2P direct port
_CONNECT_TIMEOUT = 5.0  # seconds
_READ_TIMEOUT = 10.0  # seconds: 一帧的正文(长度已经到了)要在这么久内到齐
_PEER_CACHE_TTL = 60.0  # seconds: peer cache freshness
_HEALTH_CHECK_INTERVAL = 60.0  # seconds: connection pool health check
_MAX_MSG_SIZE = 10 * 1024 * 1024  # 10MB max message
_MAX_CONNECTIONS = 50  # max pooled connections (LRU eviction)
_CONN_IDLE_TIMEOUT = 300.0  # seconds: idle connection eviction
_NOT_LISTENING_TTL = 60.0  # seconds: 探过没人听的地址,这么久之后再探


class _ConnectionEntry:
    """A pooled connection with metadata."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        device_id: str,
        ts_ip: str,
    ) -> None:
        self.reader = reader
        self.writer = writer
        self.device_id = device_id
        self.ts_ip = ts_ip
        self.created_at = time.time()
        self.last_used = time.time()
        self.msg_count = 0
        self.token = ""  # 对端在这条连接上认证时带的凭证
        self.acks: Dict[str, asyncio.Future] = {}  # message_id → 等对端说「收到了」
        self.reading: Optional[asyncio.Task] = None
        self.order = asyncio.Lock()  # 收到的帧一帧一帧处理,按到达顺序

    @property
    def is_alive(self) -> bool:
        return not self.writer.is_closing() and (self.reading is None or not self.reading.done())

    async def write(self, frame: Dict[str, Any]) -> None:
        payload = json.dumps(frame, ensure_ascii=False, default=str).encode("utf-8")
        if len(payload) > _MAX_MSG_SIZE:
            raise ValueError("Message too large")
        self.writer.write(len(payload).to_bytes(4, "big") + payload)  # Frame: 4-byte length prefix + JSON
        await self.writer.drain()

    def touch(self) -> None:
        self.last_used = time.time()
        self.msg_count += 1


class TailscaleP2PAdapter(TransportAdapter):
    """Tailscale P2P transport adapter for AIPTransport.

    Sends AIP v3 messages directly to target devices via their Tailscale
    100.x.x.x IPs through the WireGuard tunnel. No Galaxy Gateway relay.

    Requirements:
    - Tailscale must be installed and running on this device
    - Target device must be on the same tailnet (have a 100.x IP)
    - Target device must be listening on the P2P port via this adapter
    """

    @property
    def transport_type(self) -> str:
        return "tailscale_p2p"

    def __init__(self, p2p_port: int = _DEFAULT_P2P_PORT) -> None:
        self._p2p_port = p2p_port
        self._available = False
        self._my_ts_ip: Optional[str] = None
        self._my_hostname: str = ""
        # Explicit device_id → ts_ip registration (from MeshCoordinator etc.)
        self._device_registry: Dict[str, str] = {}
        # Peer cache from tailscale status: hostname → (ts_ip, timestamp)
        self._peer_cache: Dict[str, Tuple[str, float]] = {}
        # Connection pool: device_id → _ConnectionEntry
        self._connections: Dict[str, _ConnectionEntry] = {}
        self._conn_lock = asyncio.Lock()
        # Health check task
        self._health_task: Optional[asyncio.Task] = None
        self._running = False
        self._server: Optional[asyncio.Server] = None
        self._tasks: set = set()
        self._not_listening: Dict[str, float] = {}  # ts_ip → 在这之前不再探
        # peer 缓存刷新是否正处于连续失败状态(用于日志去重,避免周期循环刷屏)
        self._peer_refresh_failing = False

    # ── TransportAdapter interface ──────────────────────────────────

    async def initialize(self) -> bool:
        """Detect Tailscale and populate peer cache."""
        try:
            self._my_ts_ip, self._my_hostname = await self._detect_self()
            if self._my_ts_ip:
                self._available = True
                await self._refresh_peer_cache()
                self._running = True
                # Start health check loop
                self._health_task = asyncio.create_task(
                    self._health_check_loop(),
                    name="tailscale_p2p_health",
                )
                logger.info(
                    "TailscaleP2PAdapter initialized | ip=%s host=%s peers=%d",
                    self._my_ts_ip,
                    self._my_hostname,
                    len(self._peer_cache),
                )
                return True
        except Exception as exc:
            logger.debug("TailscaleP2PAdapter init failed: %s", exc)
        self._available = False
        return False

    async def send(self, message: Dict[str, Any], target: str) -> Dict[str, Any]:
        """Send AIP v3 message to target device via Tailscale P2P."""
        if not self._available:
            return {"success": False, "error": "TailscaleP2P not available"}

        ts_ip = self._resolve_target(target)
        if not ts_ip:
            return {"success": False, "error": f"Target {target} not in tailnet registry"}

        start = time.time()
        entry: Optional[_ConnectionEntry] = None
        ack_id = str(message.get("message_id") or message.get("id") or uuid.uuid4())
        try:
            entry = await self._acquire_connection(target, ts_ip)
            # 对端说「收到了」才算送到:写进一条对面早已关掉的连接,第一次写是不报错的
            ack = entry.acks[ack_id] = asyncio.get_running_loop().create_future()
            await entry.write({**message, "message_id": ack_id})
            await asyncio.wait_for(ack, timeout=_CONNECT_TIMEOUT)
            entry.touch()

            rtt = (time.time() - start) * 1000
            return {"success": True, "via": "tailscale_p2p", "rtt_ms": round(rtt, 2)}
        except Exception as exc:
            # Remove broken connection
            async with self._conn_lock:
                if entry is not None and self._connections.get(target) is entry:
                    self._connections.pop(target, None)
                    entry.writer.close()
            logger.debug("Tailscale P2P send to %s (%s) failed: %r", target, ts_ip, exc)
            return {"success": False, "error": f"Tailscale P2P failed: {exc or type(exc).__name__}"}
        finally:
            if entry is not None:
                entry.acks.pop(ack_id, None)

    async def is_available(self, target: str) -> bool:
        """Check if target is reachable via Tailscale P2P."""
        if not self._available:
            return False
        ts_ip = self._resolve_target(target)
        if not ts_ip:
            return False
        entry = self._connections.get(target)
        if entry is not None and entry.is_alive:
            return True
        if time.monotonic() < self._not_listening.get(ts_ip, 0.0):
            return False
        # Quick TCP probe
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(ts_ip, self._p2p_port),
                timeout=1.5,
            )
            writer.close()
            return True
        except Exception:
            # 大多数设备(手机、手表)不听这个端口:记一会儿,别让每条消息都为它等上 1.5 秒
            self._not_listening[ts_ip] = time.monotonic() + _NOT_LISTENING_TTL
            return False

    async def broadcast(self, message: Dict[str, Any]) -> Dict[str, Any]:
        """Broadcast to all known tailnet peers."""
        if not self._available:
            return {"success": False, "error": "TailscaleP2P not available"}

        # Combine registry + peer cache
        all_targets: Dict[str, str] = {}
        for did, ts_ip in self._device_registry.items():
            all_targets[did] = ts_ip
        for hostname, (ts_ip, _) in self._peer_cache.items():
            if hostname not in all_targets:
                all_targets[hostname] = ts_ip

        results = {}
        for device_id, ts_ip in all_targets.items():
            try:
                result = await self.send(message, device_id)
                results[device_id] = result
            except Exception as exc:
                results[device_id] = {"success": False, "error": str(exc)}

        ok = sum(1 for r in results.values() if r.get("success"))
        return {
            "success": ok > 0,
            "via": "tailscale_p2p",
            "sent": ok,
            "total": len(results),
            "results": results,
        }

    async def close(self) -> None:
        """Close all persistent connections and stop health check."""
        self._running = False
        if self._server is not None:
            self._server.close()
            self._server = None
        if self._health_task and not self._health_task.done():
            self._health_task.cancel()
            try:
                await self._health_task
            except asyncio.CancelledError:
                pass

        async with self._conn_lock:
            for entry in list(self._connections.values()):
                try:
                    entry.writer.close()
                    await entry.writer.wait_closed()
                except Exception:
                    pass
            self._connections.clear()
        logger.debug("TailscaleP2PAdapter closed")

    # ── Device registration (called by MeshCoordinator etc.) ────────

    def register_device(self, device_id: str, tailscale_ip: str) -> None:
        """Explicitly register a device_id → tailscale_ip mapping.

        Called by MeshCoordinator when a peer announces with tailscale_ip.
        This is the primary way device_ids are mapped to Tailscale IPs.
        """
        if tailscale_ip:
            self._device_registry[device_id] = tailscale_ip
            logger.debug("Registered device %s → %s", device_id, tailscale_ip)

    def unregister_device(self, device_id: str) -> None:
        """Remove a device registration."""
        self._device_registry.pop(device_id, None)
        # Also close any connection
        entry = self._connections.pop(device_id, None)
        if entry:
            try:
                entry.writer.close()
            except Exception:
                pass

    def list_registered_devices(self) -> Dict[str, str]:
        """Return all registered device_id → ts_ip mappings."""
        return dict(self._device_registry)

    def get_stats(self) -> Dict[str, Any]:
        """Return connection pool stats for monitoring."""
        return {
            "available": self._available,
            "my_ts_ip": self._my_ts_ip,
            "registry_size": len(self._device_registry),
            "peer_cache_size": len(self._peer_cache),
            "connection_pool_size": len(self._connections),
            "connections": {
                did: {
                    "ts_ip": e.ts_ip,
                    "alive": e.is_alive,
                    "msg_count": e.msg_count,
                    "idle_seconds": round(time.time() - e.last_used, 1),
                }
                for did, e in self._connections.items()
            },
        }

    # ── Internal: connection management ─────────────────────────────

    async def _acquire_connection(self, device_id: str, ts_ip: str) -> _ConnectionEntry:
        """Get or create a pooled connection (thread-safe).

        Enforces MAX_CONNECTIONS limit via LRU eviction of oldest idle connections.
        """
        async with self._conn_lock:
            # Check existing connection
            entry = self._connections.get(device_id)
            if entry is not None:
                if entry.is_alive and entry.ts_ip == ts_ip:
                    return entry
                # Stale or wrong IP — remove
                try:
                    entry.writer.close()
                except Exception:
                    pass
                del self._connections[device_id]

            # Capacity check: LRU eviction if at limit
            if len(self._connections) >= _MAX_CONNECTIONS:
                # Evict oldest idle connection
                lru_device = min(
                    self._connections,
                    key=lambda did: self._connections[did].last_used,
                )
                lru_entry = self._connections.pop(lru_device)
                try:
                    lru_entry.writer.close()
                except Exception:
                    pass
                logger.debug("LRU evicted P2P connection to %s", lru_device)

            # Create new connection
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(ts_ip, self._p2p_port),
                timeout=_CONNECT_TIMEOUT,
            )
            entry = _ConnectionEntry(reader, writer, device_id, ts_ip)
            self._connections[device_id] = entry
            entry.reading = asyncio.create_task(self._read(entry), name="tailscale_p2p_read")
            logger.debug("New P2P connection: %s → %s:%d", device_id, ts_ip, self._p2p_port)
            return entry

    async def _health_check_loop(self) -> None:
        """Periodic health check: purge dead connections, refresh peer cache."""
        while self._running:
            try:
                await asyncio.sleep(_HEALTH_CHECK_INTERVAL)
            except asyncio.CancelledError:
                break
            if not self._running:
                break

            # Purge dead + idle connections
            now = time.time()
            async with self._conn_lock:
                to_remove = [
                    did
                    for did, e in list(self._connections.items())
                    if not e.is_alive or (now - e.last_used) > _CONN_IDLE_TIMEOUT
                ]
                for did in to_remove:
                    entry = self._connections.pop(did, None)
                    if entry:
                        try:
                            entry.writer.close()
                        except Exception:
                            pass
                    reason = "dead" if (entry and not entry.is_alive) else "idle"
                    logger.debug("Health check: purged %s connection to %s", reason, did)

            # Refresh peer cache
            #
            # 此前这里是裸 except: pass。刷新一旦持续失败,_peer_cache 就会永久
            # 停在旧内容上,而上层看到的仍是一份"正常的"peer 列表 —— 于是按早已
            # 失效的 tailnet 地址去建连。循环是周期性的,不能每轮都刷日志:
            # 首次失败告警一次,恢复时再说一句,中间降到 debug。
            try:
                await self._refresh_peer_cache()
                if self._peer_refresh_failing:
                    self._peer_refresh_failing = False
                    logger.warning("Tailscale peer cache refresh recovered")
            except Exception as exc:
                if not self._peer_refresh_failing:
                    self._peer_refresh_failing = True
                    logger.warning(
                        "Tailscale peer cache refresh FAILED (%s); cache is now stale "
                        "and will not update until this recovers (further occurrences at debug)",
                        exc,
                    )
                else:
                    logger.debug("Tailscale peer cache refresh still failing: %s", exc)

    # ── Internal: Tailscale discovery ───────────────────────────────

    async def _detect_self(self) -> Tuple[Optional[str], str]:
        """Detect own Tailscale IP and hostname."""
        import shutil
        import subprocess

        if not shutil.which("tailscale"):
            return None, ""
        try:
            # async 路径:tailscaled 卡住时同步 run 会冻事件循环最长 10s,放线程
            result = await asyncio.to_thread(
                subprocess.run,
                ["tailscale", "status", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            if result.returncode == 0:
                status = json.loads(result.stdout)
                self_info = status.get("Self", {})
                ts_ips = self_info.get("TailscaleIPs", [])
                ts_ip = ts_ips[0] if ts_ips else None
                hostname = self_info.get("HostName", "")
                return ts_ip, hostname
        except Exception:
            pass
        return None, ""

    async def _refresh_peer_cache(self) -> None:
        """Refresh peer cache from tailscale status."""
        import shutil
        import subprocess

        if not shutil.which("tailscale"):
            return
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                ["tailscale", "status", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            if result.returncode == 0:
                status = json.loads(result.stdout)
                peers = status.get("Peer", {})
                now = time.time()
                for key, peer_info in peers.items():
                    ts_ips = peer_info.get("TailscaleIPs", [])
                    hostname = peer_info.get("HostName", key)
                    if ts_ips:
                        self._peer_cache[hostname] = (ts_ips[0], now)
        except Exception as exc:
            logger.debug("Peer cache refresh failed: %s", exc)

    def _resolve_target(self, target: str) -> Optional[str]:
        """Resolve device_id to Tailscale IP.

        Resolution order:
        1. Explicit device registry (device_id → ts_ip)
        2. Peer cache exact match
        3. Peer cache fuzzy match
        4. None
        """
        # 1. Explicit registry (most reliable)
        ts_ip = self._device_registry.get(target)
        if ts_ip:
            return ts_ip

        # 2. Peer cache exact match
        cached = self._peer_cache.get(target)
        if cached:
            return cached[0]

        # 3. Peer cache fuzzy match
        target_lower = target.lower()
        for hostname, (ts_ip, ts) in self._peer_cache.items():
            if target_lower in hostname.lower() or hostname.lower() in target_lower:
                # Cache the match for next time
                self._device_registry[target] = ts_ip
                return ts_ip

        return None

    # ── Server side (inbound) ───────────────────────────────────────

    async def start_server(self, host: str = "", port: int = 0) -> asyncio.Server:
        """Start TCP server for inbound Tailscale P2P connections."""
        bind_host = host or self._my_ts_ip or "0.0.0.0"
        bind_port = port or self._p2p_port

        server = self._server = await asyncio.start_server(
            self._handle_inbound,
            host=bind_host,
            port=bind_port,
        )
        logger.info("Tailscale P2P server on %s:%d", bind_host, bind_port)
        return server

    async def _handle_inbound(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Handle inbound P2P connection."""
        peer_addr = writer.get_extra_info("peername") or ("", 0)
        logger.debug("Inbound P2P from %s", peer_addr)
        await self._read(_ConnectionEntry(reader, writer, "", str(peer_addr[0])))

    async def _read(self, entry: _ConnectionEntry) -> None:
        """读一条连接(别人连进来的、自己连出去的都一样)直到断开。

        空闲不断:对端把连接留着复用(``_CONN_IDLE_TIMEOUT``),这边十秒没消息就关,它下一条就写进了一条死连接。
        """
        try:
            while True:
                # readexactly 才是长度前缀帧协议的正确读法(不足时抛 IncompleteReadError = 真断连)
                size = int.from_bytes(await entry.reader.readexactly(4), "big")
                if size > _MAX_MSG_SIZE:
                    logger.warning("Oversized message from %s: %d bytes", entry.ts_ip, size)
                    break
                raw = await asyncio.wait_for(entry.reader.readexactly(size), timeout=_READ_TIMEOUT)
                message = json.loads(raw.decode("utf-8"))
                if message.get("type") == "ack" and message.get("received_via") == self.transport_type:
                    waiting = entry.acks.get(str(message.get("ack_for") or ""))
                    if waiting is not None and not waiting.done():
                        waiting.set_result(True)
                    continue
                if not await self._accept(entry, message):
                    break
        except asyncio.IncompleteReadError:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.debug("P2P connection with %s error: %r", entry.ts_ip, exc)
        finally:
            entry.writer.close()
            if entry.device_id and self._connections.get(entry.device_id) is entry:
                self._connections.pop(entry.device_id, None)
                if self._peer_lost is not None and self._running:
                    await self._peer_lost(entry.device_id, self.transport_type)

    async def _accept(self, entry: _ConnectionEntry, message: Dict[str, Any]) -> bool:
        """收下一帧:认人 → 说「收到了」→ 交给收信口 → 回话从原路回。没认出来的返回 False(断开)。"""
        from core.participant_admission import extract_ingress_token

        token = extract_ingress_token(message)[0]
        if token:
            entry.token = token
        elif entry.token:
            message["_ingress_transport_token"] = entry.token
        if entry.device_id and entry.token:
            message["device_id"] = entry.device_id  # 认证成谁就是谁,后面的帧改口也不算
        device_id = self._sender(message)
        if device_id is None:
            logger.warning("Tailscale 点对点来的帧没带有效凭证,断开: %s 自称 %s", entry.ts_ip, message.get("device_id"))
            await entry.write({"type": "auth_failed", "reason": "not_authenticated", "auth_enforced": True})
            return False
        if self._connections.get(device_id) is not entry:
            entry.device_id = device_id
            self._connections[device_id] = entry  # 发给它的就从这条走,它自己不必听端口
            self._device_registry[device_id] = entry.ts_ip
        await entry.write(
            {
                "type": "ack",
                "ack_for": message.get("message_id") or message.get("id") or "",
                "received_via": self.transport_type,
                "timestamp": time.time(),
            }
        )
        # 处理放到读循环外面:处理途中要是得发东西给这台设备,等的「收到了」正要靠读循环读
        task = asyncio.create_task(self._answer(entry, device_id, message))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def _answer(self, entry: _ConnectionEntry, device_id: str, message: Dict[str, Any]) -> None:
        async with entry.order:
            response = await self._deliver(device_id, message)
            if response is None:
                return
            try:
                await entry.write(response)
            except Exception as exc:  # noqa: BLE001
                logger.debug("P2P reply not delivered to %s: %s", device_id, exc)

    async def drop_peer(self, device_id: str) -> None:
        entry = self._connections.get(device_id)
        if entry is not None:
            entry.writer.close()  # 读循环随之结束、收尾
