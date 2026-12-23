"""
Galaxy - 标准 MCP 加载器
============================

完全兼容 Model Context Protocol 标准协议
支持动态加载任何符合 MCP 标准的服务器

标准协议参考:
https://github.com/modelcontextprotocol/specification

使用方法:
    from core.mcp_loader import mcp_loader

    # 加载 MCP 服务器 (用户自己下载的)
    await mcp_loader.load("my-server", command="node /path/to/server.js")

    # 列出已加载的服务器
    servers = mcp_loader.list_servers()

    # 获取服务器的工具
    tools = await mcp_loader.list_tools("my-server")

    # 调用工具
    result = await mcp_loader.call_tool("my-server", "tool_name", {...})

    # 卸载服务器
    await mcp_loader.unload("my-server")
"""

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.mcp_protocol import (
    STATELESS_PROTOCOL_VERSION,
    attach_protocol_meta,
    handshake_params,
    is_method_not_found,
    negotiated_version,
)
from core.own_process import OWN_GROUP_KW, stop_and_close

# RUF006: retain fire-and-forget create_task results so the event loop's weak
# reference can't let them be garbage-collected mid-execution.
_BACKGROUND_TASKS: set = set()

logger = logging.getLogger("Galaxy.MCP")

# C阶段 2C: 工具调用守护（可选依赖，默认不启用）
try:
    from core.tool_guardian import GuardedCallConfig, ToolGuardianBlockedError, call_with_guardian

    _GUARDIAN_AVAILABLE = True
except ImportError:
    _GUARDIAN_AVAILABLE = False
    GuardedCallConfig = None  # type: ignore
    ToolGuardianBlockedError = None  # type: ignore


# ============================================================================
# MCP 标准协议定义
# ============================================================================


class MCPMessageType(str, Enum):
    """MCP 消息类型"""

    REQUEST = "request"
    RESPONSE = "response"
    NOTIFICATION = "notification"


@dataclass
class MCPRequest:
    """MCP 请求 - 标准格式"""

    jsonrpc: str = "2.0"
    id: Optional[int] = None
    method: str = ""
    params: Dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(
            {
                "jsonrpc": self.jsonrpc,
                "id": self.id,
                "method": self.method,
                "params": self.params,
            }
        )


@dataclass
class MCPResponse:
    """MCP 响应 - 标准格式"""

    jsonrpc: str = "2.0"
    id: Optional[int] = None
    result: Optional[Any] = None
    error: Optional[Dict] = None

    @classmethod
    def from_json(cls, data: str) -> "MCPResponse":
        obj = json.loads(data)
        return cls(
            jsonrpc=obj.get("jsonrpc", "2.0"),
            id=obj.get("id"),
            result=obj.get("result"),
            error=obj.get("error"),
        )


@dataclass
class MCPTool:
    """MCP 工具定义 - 标准格式"""

    name: str
    description: str
    inputSchema: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Dict) -> "MCPTool":
        return cls(
            name=data.get("name", ""),
            description=data.get("description", ""),
            inputSchema=data.get("inputSchema", {}),
        )


@dataclass
class MCPResource:
    """MCP 资源定义 - 标准格式"""

    uri: str
    name: str
    description: str = ""
    mimeType: str = ""

    @classmethod
    def from_dict(cls, data: Dict) -> "MCPResource":
        return cls(
            uri=data.get("uri", ""),
            name=data.get("name", ""),
            description=data.get("description", ""),
            mimeType=data.get("mimeType", ""),
        )


@dataclass
class MCPPrompt:
    """MCP 提示定义 - 标准格式"""

    name: str
    description: str
    arguments: List[Dict] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: Dict) -> "MCPPrompt":
        return cls(
            name=data.get("name", ""),
            description=data.get("description", ""),
            arguments=data.get("arguments", []),
        )


# ============================================================================
# MCP 服务器实例
# ============================================================================


class MCPServerStatus(str, Enum):
    """服务器状态"""

    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    ERROR = "error"


@dataclass
class MCPServerInstance:
    """MCP 服务器实例"""

    id: str
    name: str
    command: List[str]
    args: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    cwd: str = ""

    status: MCPServerStatus = MCPServerStatus.STOPPED
    process: Optional[subprocess.Popen] = None

    #: 本连接**实际生效**的协议版本 —— 老服务端由 initialize 协商回来,
    #: 新服务端(2026-07-28 起无握手)直接就是那一版。此前根本没有这个字段:
    #: 服务端降级了也没地方记。
    protocol_version: str = ""
    error: Optional[str] = None

    # 服务器能力
    tools: List[MCPTool] = field(default_factory=list)
    resources: List[MCPResource] = field(default_factory=list)
    prompts: List[MCPPrompt] = field(default_factory=list)

    # 元数据
    server_info: Dict[str, Any] = field(default_factory=dict)
    capabilities: Dict[str, Any] = field(default_factory=dict)

    created_at: float = field(default_factory=lambda: datetime.now().timestamp())

    def to_dict(self) -> Dict:
        return {
            "id": self.id,
            "name": self.name,
            "command": self.command,
            "args": self.args,
            "status": self.status.value,
            "error": self.error,
            "tools_count": len(self.tools),
            "resources_count": len(self.resources),
            "prompts_count": len(self.prompts),
            "server_info": self.server_info,
            "capabilities": self.capabilities,
            "created_at": self.created_at,
        }


# ============================================================================
# MCP 加载器
# ============================================================================


class MCPLoader:
    """
    标准 MCP 加载器

    完全兼容 Model Context Protocol 标准
    支持动态加载任何符合 MCP 标准的服务器
    """

    _instance = None

    def __init__(self):
        self._user_stamp = 0
        self._user_servers: Dict[str, tuple] = {}  # 名字 → (id, 起它时的那份配置)
        self.servers: Dict[str, MCPServerInstance] = {}
        self._request_id = 0

        logger.info("MCP 加载器初始化")

    @classmethod
    def get_instance(cls) -> "MCPLoader":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    # ========================================================================
    # 能力总线刷新（最佳努力）
    # ========================================================================

    async def _refresh_capability_registry(self, server_id: str, event: str) -> None:
        """MCP 加载/卸载事件后，最佳努力刷新 CapabilityRegistry 并广播事件。

        Args:
            server_id: MCP 服务器 ID（仅用于日志）。
            event: 触发场景描述，如 "load" 或 "unload"。
        """
        # 刷新能力总线
        try:
            from core.agent.capability_registry import get_capability_registry

            reg = get_capability_registry()
            await reg.refresh(force=True)
            logger.info("CapabilityRegistry 已刷新（MCP %s: %s）", server_id, event)
        except Exception as exc:
            logger.debug("CapabilityRegistry 刷新失败（不影响运行）: %s", exc)

        # 广播能力更新事件（最佳努力，事件总线不可用时静默降级）
        try:
            from integration.event_bus import EventType, event_bus

            event_bus.publish_sync(
                EventType.CAPABILITY_UPDATED,
                "mcp_loader",
                {"server_id": server_id, "event": event},
            )
        except Exception as exc:
            logger.warning("MCP capability event publish failed: %s", exc)

        # PR4: 推送 mcp_update + capability_update 到 /ws/status 和 /api/v1/stream 订阅者
        try:
            import asyncio as _aio

            from core.routes._shared import broadcast_event

            loop = None
            try:
                loop = _aio.get_running_loop()
            except RuntimeError:
                pass
            _payload = {"server_id": server_id, "event": event}
            if loop and loop.is_running():
                _bt = loop.create_task(broadcast_event("mcp_update", _payload))
                _BACKGROUND_TASKS.add(_bt)
                _bt.add_done_callback(_BACKGROUND_TASKS.discard)
                _bt = loop.create_task(broadcast_event("capability_update", {"source": "mcp_loader", **_payload}))
                _BACKGROUND_TASKS.add(_bt)
                _bt.add_done_callback(_BACKGROUND_TASKS.discard)
        except Exception as exc:
            logger.warning("MCP broadcast event failed: %s", exc)

    # ========================================================================
    # 加载/卸载
    # =====================================================================

    async def load(
        self,
        name: str,
        command: str | List[str],
        args: List[str] = None,
        env: Dict[str, str] = None,
        cwd: str = "",
        auto_start: bool = True,
    ) -> Dict[str, Any]:
        """
        加载 MCP 服务器

        Args:
            name: 服务器名称 (用户自定义)
            command: 启动命令
                - 字符串: "node /path/to/server.js"
                - 列表: ["node", "/path/to/server.js"]
                - npx: "npx -y @modelcontextprotocol/server-filesystem"
                - python: "python /path/to/server.py"
            args: 命令行参数
            env: 环境变量
            cwd: 工作目录
            auto_start: 是否自动启动

        Returns:
            加载结果
        """
        server_id = self._id_for(name)

        # 解析命令
        if isinstance(command, str):
            command = command.split()

        # 创建服务器实例
        server = MCPServerInstance(
            id=server_id,
            name=name,
            command=command,
            args=args or [],
            env=env or {},
            cwd=cwd,
        )

        self.servers[server_id] = server

        if auto_start:
            success = await self.start(server_id)
            if not success:
                return {
                    "success": False,
                    "error": server.error,
                    "server_id": server_id,
                }

        return {
            "success": True,
            "server_id": server_id,
            "name": name,
            "status": server.status.value,
        }

    def _id_for(self, name: str) -> str:
        """服务器 id = 它的名字(重名或名字里没有可用字符时才用随机的)。

        工具名是 ``mcp__<id>__<工具>``:随机 id 每次启动都变,模型看不出这是谁家的工具,
        工具清单的钉住比对(core/mcp_tool_pins.py)也永远对不上上一次那份。
        """
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:24]
        return slug if slug and slug not in self.servers else uuid.uuid4().hex[:8]

    #: 人自己加的 MCP 服务器写在这份文件里,格式与 Claude Desktop / Cursor 的 ``mcpServers`` 相同
    USER_CONFIG = "mcp.json"

    async def sync_user_config(self) -> Dict[str, Any]:
        """让在跑的服务器与 ``<数据目录>/mcp.json`` 一致:新写的起来,改过的重起,删掉的停掉。没改过就什么都不做。

        启动时叫一次,之后能力表每次刷新时顺手看一眼文件有没有变 —— 加一个工具只要存盘,不用重启。
        """
        from core.data_paths import data_path

        path = Path(data_path(self.USER_CONFIG))
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            stamp = 0
        if stamp == self._user_stamp:
            return {"changed": False}
        self._user_stamp = stamp
        errors: List[str] = []
        wanted: Dict[str, Dict[str, Any]] = {}
        if stamp:
            try:
                spec = json.loads(path.read_text(encoding="utf-8")).get("mcpServers") or {}
                wanted = {n: s for n, s in spec.items() if isinstance(s, dict) and not s.get("disabled")}
            except (OSError, ValueError, AttributeError) as exc:
                logger.error("%s 读不出来,已在跑的不动: %s", path, exc)
                return {"changed": False, "errors": [str(exc)]}
        for name, (server_id, spec) in list(self._user_servers.items()):
            if wanted.get(name) != spec:
                await self.unload(server_id)
                del self._user_servers[name]

        async def _bring_up(name: str, spec: Dict[str, Any]) -> None:
            if not spec.get("command"):
                errors.append(f"{name}: 没有 command(只写了网址的远程 MCP 服务器还不支持)")
                return
            res = await self.load(
                name=name,
                command=[spec["command"]],
                args=[str(a) for a in spec.get("args") or []],
                env=_resolve_env_refs(spec.get("env")),
                cwd=spec.get("cwd") or "",
            )
            if res.get("server_id"):
                self._user_servers[name] = (res["server_id"], spec)
            if not res.get("success"):
                errors.append(f"{name}: {res.get('error')}")

        await asyncio.gather(*(_bring_up(n, s) for n, s in wanted.items() if n not in self._user_servers))
        for err in errors:
            logger.error("MCP 服务器没起来 —— %s", err)
        return {"changed": True, "servers": sorted(self._user_servers), "errors": errors}

    async def unload(self, server_id: str) -> Dict[str, Any]:
        """
        卸载 MCP 服务器

        Args:
            server_id: 服务器 ID

        Returns:
            卸载结果
        """
        if server_id not in self.servers:
            return {"success": False, "error": "服务器不存在"}

        # 先停止
        await self.stop(server_id)

        # 从能力总线移除该服务器的所有工具
        server = self.servers[server_id]
        self._eject_server_from_registry(server_id, server)

        # 移除
        server = self.servers.pop(server_id)

        # 最佳努力刷新 CapabilityRegistry 并广播事件（fire-and-forget）
        try:
            asyncio.ensure_future(self._refresh_capability_registry(server_id, "unload"))
        except Exception as exc:
            logger.warning("Capability registry refresh failed on unload: %s", exc)

        return {
            "success": True,
            "server_id": server_id,
            "name": server.name,
        }

    def _inject_server_to_registry(self, server_id: str) -> None:
        """将 MCP 服务器的工具注入能力总线（在初始化完成后调用）。"""
        try:
            from core.agent.capability_registry import CapabilityRegistry

            server = self.servers.get(server_id)
            if not server:
                return
            from core.capability_bus import get_capability_bus

            reg = CapabilityRegistry.get_instance()
            bus = get_capability_bus()
            for tool in getattr(server, "tools", []):
                reg.inject_mcp_tool(
                    server_id=server_id,
                    tool_name=tool.name,
                    description=tool.description,
                    parameters=tool.inputSchema or {},
                    server_name=server.name,
                )
                # 统一能力总线里同样登记（此前那里只有技能与设备，MCP 工具缺席）
                bus.register_mcp_tool(server_id, tool.name, tool.description, schema=tool.inputSchema or {})
            logger.info(
                "MCP 服务器 %s (%s) 的 %d 个工具已注入能力总线",
                server.name,
                server_id,
                len(server.tools),
            )
        except Exception as exc:
            logger.debug("MCP 工具注入能力总线失败（不影响正常运行）: %s", exc)

    def _eject_server_from_registry(self, server_id: str, server: "MCPServerInstance") -> None:
        """从能力总线移除 MCP 服务器的所有工具。"""
        try:
            from core.agent.capability_registry import CapabilityRegistry
            from core.capability_bus import get_capability_bus

            reg = CapabilityRegistry.get_instance()
            bus = get_capability_bus()
            for tool in getattr(server, "tools", []):
                reg.eject(f"mcp__{server_id}__{tool.name}")
                bus.unregister(f"mcp__{server_id}__{tool.name}")
            logger.info("MCP 服务器 %s 的工具已从能力总线移除", server_id)
        except Exception as exc:
            logger.debug("MCP 工具从能力总线移除失败: %s", exc)

    async def start(self, server_id: str) -> bool:
        """启动服务器"""
        server = self.servers.get(server_id)
        if not server:
            return False

        try:
            server.status = MCPServerStatus.STARTING

            # 准备环境变量
            env = os.environ.copy()
            env.update(server.env)

            if server.process is not None:  # 重启 / 重载:先停掉、收掉上一个,不留孤儿与僵尸
                await asyncio.to_thread(stop_and_close, server.process)
            # 起进程不在事件循环上;自成一组,停的时候连它拉起的子进程(npm exec 拉起的 node)一起停
            # Windows 上 npx / uvx 是 .cmd,只给名字起不来,先找到完整路径
            argv = [shutil.which(server.command[0], path=env.get("PATH")) or server.command[0], *server.command[1:]]
            server.process = await asyncio.to_thread(
                subprocess.Popen,
                argv + server.args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                cwd=server.cwd or None,
                **OWN_GROUP_KW,
            )
            await asyncio.sleep(0.5)  # 等待启动

            if server.process.poll() is not None:
                server.status = MCPServerStatus.ERROR
                server.error = await asyncio.to_thread(stop_and_close, server.process) or "进程一起来就退了"
                server.process = None
                return False
            # 握手没回结果就不是「在跑」:此前不看返回值,一律记成 RUNNING
            if not await self._initialize(server_id):
                raise RuntimeError("服务端没有应答 MCP 握手(initialize 没回结果)")
            server.status = MCPServerStatus.RUNNING
            logger.info(f"MCP 服务器已启动: {server.name} ({server_id})")
            return True

        except Exception as e:
            server.status = MCPServerStatus.ERROR
            server.error = str(e)
            logger.error(f"启动 MCP 服务器失败: {e}")
            if server.process is not None:  # 起来了却没接上:停掉、收掉(撒手不管的进程退了没人 wait,就是僵尸)
                await asyncio.to_thread(stop_and_close, server.process)
                server.process = None
            return False

    async def stop(self, server_id: str) -> bool:
        """停止服务器"""
        server = self.servers.get(server_id)
        if not server:
            return False

        if server.process:  # 连它拉起的子进程一起停、收掉、关管道;在工作线程里等,不占事件循环
            await asyncio.to_thread(stop_and_close, server.process)
            server.process = None

        server.status = MCPServerStatus.STOPPED
        logger.info(f"MCP 服务器已停止: {server.name}")
        return True

    # ========================================================================
    # MCP 协议通信
    # ========================================================================

    async def _send_request(
        self,
        server_id: str,
        method: str,
        params: Dict = None,
    ) -> Optional[MCPResponse]:
        """发送 MCP 请求"""
        server = self.servers.get(server_id)
        if not server or not server.process:
            return None

        self._request_id += 1
        request = MCPRequest(
            id=self._request_id,
            method=method,
            params=params or {},
        )

        # 2026-07-28 要求每个请求自带协议版本/客户端身份/能力(握手没了)。
        # 老服务端会忽略整个 _meta —— 所以这一句对新旧都安全,不必先知道对面是哪版。
        request.params = attach_protocol_meta(request.params)

        def _blocking_roundtrip() -> str:
            # 阻塞式 stdin.write/flush + stdout.readline 必须在线程中执行，
            # 否则会冻结整个 asyncio 事件循环（readline 可能无限阻塞）。
            server.process.stdin.write((request.to_json() + "\n").encode())
            server.process.stdin.flush()
            return server.process.stdout.readline().decode()

        try:
            # 发送请求 + 读取响应（阻塞 I/O 卸载到线程）
            response_line = await asyncio.to_thread(_blocking_roundtrip)
            if response_line:
                return MCPResponse.from_json(response_line)

        except Exception as e:
            logger.error(f"MCP 请求失败: {method} - {e}")

        return None

    async def _initialize(self, server_id: str) -> bool:
        """初始化 MCP 连接"""
        # 发送 initialize 请求
        response = await self._send_request(server_id, "initialize", handshake_params())

        # 2026-07-28 把 initialize 整个删了(SEP-2575)。新版服务端对它回 -32601,
        # 那**不是失败**,是"对面无握手"的信号 —— 每个请求的 _meta 已经把版本/
        # 身份/能力带过去了,直接进入干活阶段即可。
        if response is not None and is_method_not_found({"error": response.error}):
            logger.info(
                "MCP 服务端 %s 没有 initialize —— 按 %s 的无握手形态继续",
                server_id,
                STATELESS_PROTOCOL_VERSION,
            )
            self.servers[server_id].protocol_version = STATELESS_PROTOCOL_VERSION
            await self._after_connect(server_id)
            return True

        if response and response.result:
            server = self.servers[server_id]
            server.server_info = response.result.get("serverInfo", {})
            server.capabilities = response.result.get("capabilities", {})

            # 读回服务端**实际选定**的版本。此前这个字段从来没被读过:服务端
            # 降级了客户端也不知道,继续按自己那版假设走。
            server.protocol_version, warning = negotiated_version(response.result, server_id=server_id)
            if warning:
                logger.warning(warning)

            # 发送 initialized 通知
            await self._send_notification(server_id, "notifications/initialized")

            await self._after_connect(server_id)
            return True

        return False

    async def _after_connect(self, server_id: str) -> None:
        """连上之后要做的事 —— 与**有没有握手无关**。

        单独抽出来,是因为 2026-07-28 的服务端根本不走上面那条握手分支,
        但这些照样要做;写两遍就会漂。
        """
        # 获取工具 / 资源 / 提示列表
        await self._refresh_tools(server_id)
        await self._refresh_resources(server_id)
        await self._refresh_prompts(server_id)

        # 加载完成后自动注入能力总线
        self._inject_server_to_registry(server_id)

        # 最佳努力刷新 CapabilityRegistry 并广播事件（fire-and-forget）
        try:
            asyncio.ensure_future(self._refresh_capability_registry(server_id, "load"))
        except Exception as exc:
            logger.warning("Capability registry refresh failed on load: %s", exc)

    async def _send_notification(self, server_id: str, method: str, params: Dict = None):
        """发送 MCP 通知"""
        server = self.servers.get(server_id)
        if not server or not server.process:
            return

        notification = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params or {},
        }

        def _blocking_write() -> None:
            # 阻塞式 stdin.write/flush 卸载到线程，避免冻结事件循环。
            server.process.stdin.write((json.dumps(notification) + "\n").encode())
            server.process.stdin.flush()

        await asyncio.to_thread(_blocking_write)

    async def _refresh_tools(self, server_id: str):
        """刷新工具列表。

        工具描述与入参 schema 都是**直接进模型上下文**的文本,而它们由服务器给、
        服务器随时能改。此前这里是整表直接替换,没有任何复验 —— 那正是 rug-pull
        的形状(先干净上线、被信任之后再推一次更新把描述换掉)。判据见
        core/mcp_tool_pins.py。
        """
        response = await self._send_request(server_id, "tools/list", {})
        if response and response.result:
            server = self.servers[server_id]
            incoming = [MCPTool.from_dict(t) for t in response.result.get("tools", [])]

            from core.mcp_tool_pins import check as check_tool_pins  # noqa: PLC0415

            verdict = check_tool_pins(server_id, incoming)
            if not verdict.accepted:
                # 拒绝新清单:宁可这台服务器暂时没有工具可用,也不把一份被改过的
                # 描述送进上下文。确认无误后由人重新钉住(mcp_tool_pins.approve)。
                logger.error("MCP 工具清单被拒: %s", verdict.reason)
                return

            server.tools = incoming

    async def _refresh_resources(self, server_id: str):
        """刷新资源列表"""
        response = await self._send_request(server_id, "resources/list", {})
        if response and response.result:
            server = self.servers[server_id]
            server.resources = [MCPResource.from_dict(r) for r in response.result.get("resources", [])]

    async def _refresh_prompts(self, server_id: str):
        """刷新提示列表"""
        response = await self._send_request(server_id, "prompts/list", {})
        if response and response.result:
            server = self.servers[server_id]
            server.prompts = [MCPPrompt.from_dict(p) for p in response.result.get("prompts", [])]

    # ========================================================================
    # 工具调用
    # ========================================================================

    async def call_tool(
        self,
        server_id: str,
        tool_name: str,
        arguments: Dict[str, Any] = None,
        guardian_config: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        调用 MCP 工具

        C阶段 2C: 若传入 guardian_config（GuardedCallConfig, enabled=True），
                  则在调用前进行风险评分/拦截，失败时触发重试/回滚。
                  guardian_config=None 或 enabled=False 时行为与之前完全相同。

        Args:
            server_id:       服务器 ID
            tool_name:       工具名称
            arguments:       参数
            guardian_config: 可选 GuardedCallConfig（C阶段 2C 守护配置）

        Returns:
            执行结果
        """
        server = self.servers.get(server_id)
        if not server:
            return {"success": False, "error": "服务器不存在"}

        if server.status != MCPServerStatus.RUNNING:
            return {"success": False, "error": "服务器未运行"}
        declared_tools = {t.name for t in (server.tools or []) if getattr(t, "name", None)}
        if declared_tools and tool_name not in declared_tools:
            return {
                "success": False,
                "error": f"工具未在服务器能力集中声明: {tool_name}",
                "isError": True,
                "runtime_semantics": "formal_mcp_tool_call",
                "capability_checked": True,
            }

        # 守护包装。此前这里只在**调用方显式传进 guardian_config** 时才生效,
        # 而全仓没有任何一处传过 —— 风险评分、拦截、审计三样都在,三样都没接。
        # 现在没传就用 core.tool_guardian.default_config()(默认开,
        # GALAXY_TOOL_GUARDIAN=off 可关),让这道闸真正落在生产路径上。
        if _GUARDIAN_AVAILABLE and guardian_config is None:
            try:
                from core.tool_guardian import default_config  # noqa: PLC0415

                guardian_config = default_config()
            except Exception as _guard_exc:  # noqa: BLE001 — 取不到默认配置就照旧直通
                logger.debug("守护默认配置取不到,本次直通: %s", _guard_exc)

        if _GUARDIAN_AVAILABLE and guardian_config is not None and getattr(guardian_config, "enabled", False):
            try:
                return await call_with_guardian(
                    fn=self._raw_call_tool,
                    fn_args=(server_id, tool_name, arguments),
                    tool_name=tool_name,
                    config=guardian_config,
                )
            except ToolGuardianBlockedError as blocked:
                return {
                    "success": False,
                    "error": str(blocked),
                    "isError": True,
                    "guardian_blocked": True,
                    "risk": blocked.risk,
                    "runtime_semantics": "formal_mcp_tool_call",
                    "capability_checked": True,
                }

        return await self._raw_call_tool(server_id, tool_name, arguments)

    async def _raw_call_tool(
        self,
        server_id: str,
        tool_name: str,
        arguments: Dict[str, Any] = None,
    ) -> Dict[str, Any]:
        """实际执行 MCP 工具调用（内部方法，供 call_tool 和守护器调用）。"""
        response = await self._send_request(
            server_id,
            "tools/call",
            {
                "name": tool_name,
                "arguments": arguments or {},
            },
        )

        if response:
            if response.error:
                return {
                    "success": False,
                    "error": response.error,
                    "isError": True,
                    "runtime_semantics": "formal_mcp_tool_call",
                    "capability_checked": True,
                }
            # 提取 MCP 标准 isError 字段（工具执行错误 vs 协议错误）
            is_error = False
            if isinstance(response.result, dict):
                is_error = response.result.get("isError", False)
            return {
                "success": not is_error,
                "result": response.result,
                "isError": is_error,
                "runtime_semantics": "formal_mcp_tool_call",
                "capability_checked": True,
            }

        return {
            "success": False,
            "error": "请求失败",
            "isError": True,
            "runtime_semantics": "formal_mcp_tool_call",
            "capability_checked": True,
        }

    async def read_resource(
        self,
        server_id: str,
        uri: str,
    ) -> Dict[str, Any]:
        """读取 MCP 资源"""
        response = await self._send_request(
            server_id,
            "resources/read",
            {"uri": uri},
        )

        if response:
            if response.error:
                return {"success": False, "error": response.error}
            return {"success": True, "result": response.result}

        return {"success": False, "error": "请求失败"}

    async def get_prompt(
        self,
        server_id: str,
        name: str,
        arguments: Dict[str, str] = None,
    ) -> Dict[str, Any]:
        """获取 MCP 提示"""
        response = await self._send_request(
            server_id,
            "prompts/get",
            {
                "name": name,
                "arguments": arguments or {},
            },
        )

        if response:
            if response.error:
                return {"success": False, "error": response.error}
            return {"success": True, "result": response.result}

        return {"success": False, "error": "请求失败"}

    # ========================================================================
    # 查询
    # ========================================================================

    def list_servers(self) -> List[Dict]:
        """列出所有服务器"""
        return [server.to_dict() for server in self.servers.values()]

    async def list_tools(self, server_id: str) -> List[Dict]:
        """列出服务器的工具"""
        server = self.servers.get(server_id)
        if not server:
            return []

        return [
            {
                "name": t.name,
                "description": t.description,
                "inputSchema": t.inputSchema,
            }
            for t in server.tools
        ]

    async def list_resources(self, server_id: str) -> List[Dict]:
        """列出服务器的资源"""
        server = self.servers.get(server_id)
        if not server:
            return []

        return [
            {
                "uri": r.uri,
                "name": r.name,
                "description": r.description,
                "mimeType": r.mimeType,
            }
            for r in server.resources
        ]

    async def list_prompts(self, server_id: str) -> List[Dict]:
        """列出服务器的提示"""
        server = self.servers.get(server_id)
        if not server:
            return []

        return [
            {
                "name": p.name,
                "description": p.description,
                "arguments": p.arguments,
            }
            for p in server.prompts
        ]

    def get_server(self, server_id: str) -> Optional[Dict]:
        """获取服务器详情"""
        if server_id in self.servers:
            return self.servers[server_id].to_dict()
        return None

    # ========================================================================
    # 配置加载（兼容 Galaxy 格式 + Claude Desktop 格式）
    # ========================================================================

    async def load_from_config(self, config_path: str) -> Dict[str, Any]:
        """
        从配置文件加载 MCP 服务器。

        同时支持两种配置格式：
        1. Galaxy 格式::

            {
              "servers": [
                {"name": "fs", "command": "npx -y @modelcontextprotocol/server-filesystem", ...}
              ]
            }

        2. Claude Desktop 格式 (claude_desktop_config.json)::

            {
              "mcpServers": {
                "filesystem": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem"], ...}
              }
            }

        Args:
            config_path: 配置文件路径

        Returns:
            {"loaded": int, "errors": [...]}
        """
        config_file = Path(config_path)
        if not config_file.exists():
            return {"loaded": 0, "errors": [f"配置文件不存在: {config_path}"]}

        with open(config_file, "r", encoding="utf-8") as f:
            config = json.load(f)

        server_defs: List[Dict[str, Any]] = []

        # 检测格式：Claude Desktop 格式（mcpServers 是 dict）
        if "mcpServers" in config and isinstance(config["mcpServers"], dict):
            for name, spec in config["mcpServers"].items():
                cmd = spec.get("command", "")
                args = spec.get("args", [])
                server_defs.append(
                    {
                        "name": name,
                        "command": cmd,
                        "args": args,
                        "env": spec.get("env", {}),
                        "cwd": spec.get("cwd", ""),
                        "auto_start": spec.get("auto_start", False),
                    }
                )

        # Galaxy 格式（servers 是 list）
        elif "servers" in config and isinstance(config["servers"], list):
            for spec in config["servers"]:
                name = spec.get("name", "")
                cmd = spec.get("command", "")
                args = spec.get("args", [])
                server_defs.append(
                    {
                        "name": name,
                        "command": cmd,
                        "args": args,
                        "env": spec.get("env", {}),
                        "cwd": spec.get("cwd", ""),
                        "auto_start": spec.get("auto_start", False),
                    }
                )
        else:
            return {"loaded": 0, "errors": ["未知配置格式：需要 'mcpServers' 或 'servers' 键"]}

        loaded = 0
        errors = []
        for sd in server_defs:
            if not sd["name"] or not sd["command"]:
                continue
            try:
                result = await self.load(
                    name=sd["name"],
                    command=sd["command"],
                    args=sd["args"],
                    env=_resolve_env_refs(sd["env"]),
                    cwd=sd["cwd"],
                    auto_start=sd["auto_start"],
                )
                if result.get("success"):
                    loaded += 1
                else:
                    errors.append(f"{sd['name']}: {result.get('error', '未知错误')}")
            except Exception as e:
                errors.append(f"{sd['name']}: {e}")

        return {"loaded": loaded, "errors": errors}


def _resolve_env_refs(env: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """``"${VAR}"`` 形式的值换成本进程环境变量（配置里不写明文密钥）；其余原样。"""
    if not env:
        return None
    return {
        k: (os.environ.get(v[2:-1], "") if isinstance(v, str) and v.startswith("${") and v.endswith("}") else v)
        for k, v in env.items()
    }


# ============================================================================
# 全局实例
# ============================================================================

mcp_loader = MCPLoader.get_instance()
