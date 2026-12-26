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
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from core.mcp_connection import McpConnection, McpConnectionLost, McpSessionGone, without_secrets

# RUF006: retain fire-and-forget create_task results so the event loop's weak
# reference can't let them be garbage-collected mid-execution.
_BACKGROUND_TASKS: set = set()

logger = logging.getLogger("Galaxy.MCP")

#: 网不通的远程服务器,隔这么久才再试一次
RETRY_S = 30.0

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

    #: 远程服务器:写网址就不用 command。``transport="sse"`` 是旧式远程,其余走 Streamable HTTP
    url: str = ""
    headers: Dict[str, str] = field(default_factory=dict)
    transport: str = ""

    status: MCPServerStatus = MCPServerStatus.STOPPED
    connection: Optional[McpConnection] = None
    #: 上次因为网不通没连上的时刻(不是配置错、不是登录被拒):过后值得自己再试。0 = 不是这种情况
    offline_at: float = 0.0

    #: 本连接**实际生效**的协议版本(和对面谈出来的那一版)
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
            "url": without_secrets(self.url),
            "protocol_version": self.protocol_version,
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
        command: str | List[str] = "",
        args: List[str] = None,
        env: Dict[str, str] = None,
        cwd: str = "",
        auto_start: bool = True,
        url: str = "",
        headers: Dict[str, str] = None,
        transport: str = "",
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
            url: 远程服务器的网址(给了它就不用 command)
            headers: 连远程服务器时带的请求头(比如 Authorization)
            transport: "sse" = 旧式远程;其余一律 Streamable HTTP

        Returns:
            加载结果
        """
        if not command and not url:
            return {"success": False, "error": "command(本机命令)和 url(远程网址)至少给一个"}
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
            url=url,
            headers=headers or {},
            transport=transport,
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
            # 开机时还没连上网、中途断过网的远程服务器:网回来了自己接上
            mine = [self.servers[i] for i, _ in self._user_servers.values() if i in self.servers]
            due = [s.id for s in mine if s.offline_at and time.monotonic() - s.offline_at > RETRY_S]
            await asyncio.gather(*(self.start(i) for i in due))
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
            res = await self.load(name=name, auto_start=False, **_launch_args(spec))
            if not res.get("success"):
                errors.append(f"{name}: {res.get('error')}")
                return
            # 先记名再起:起它可能要等下载、等人登录,这段时间里文件又改了也认得出它已经在起
            self._user_servers[name] = (res["server_id"], spec)
            if not await self.start(res["server_id"]):
                server = self.servers.get(res["server_id"])
                errors.append(f"{name}: {server.error if server else '起的时候被删掉了'}")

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
        """连上(本机的先起进程)。已经连着的先断开再连,不留孤儿进程。"""
        server = self.servers.get(server_id)
        if not server:
            return False
        if server.connection is not None:
            await server.connection.close()

        server.status, server.error, server.offline_at = MCPServerStatus.STARTING, None, 0.0
        server.connection = mine = McpConnection(server, lambda: self._tools_changed(server_id))
        try:
            client = await mine.open()
            server.protocol_version = client.protocol_version
            server.server_info = _dump(client.server_info)
            server.capabilities = _dump(client.server_capabilities)
            await self._after_connect(server_id)
        except Exception as e:  # noqa: BLE001 — 起不来的原因要留给人看
            await mine.close()
            if server.connection is mine:  # 没有被另一次重启接过去
                server.connection = None
                server.status, server.error = MCPServerStatus.ERROR, str(e)
                if server.url and isinstance(e, McpConnectionLost):
                    server.offline_at = time.monotonic()
            logger.error("MCP 服务器没连上 %s: %s", server.name, e)
            return False
        server.status = MCPServerStatus.RUNNING
        logger.info("MCP 服务器已连上: %s (%s, 协议 %s)", server.name, server_id, server.protocol_version)
        return True

    async def stop(self, server_id: str) -> bool:
        """断开;本机的连它拉起的子进程一起停。"""
        server = self.servers.get(server_id)
        if not server:
            return False
        connection, server.connection = server.connection, None
        if connection is not None:
            await connection.close()
        server.status = MCPServerStatus.STOPPED
        logger.info(f"MCP 服务器已停止: {server.name}")
        return True

    async def _ask(self, server_id: str, call: Callable[[Any], Any]) -> Dict[str, Any]:
        """发一个请求。连接已经没了就当场重连一次;请求只在确定对面没受理时才重发。"""
        server = self.servers.get(server_id)
        if server is None or server.connection is None:
            raise McpConnectionLost("服务器没有连上")
        try:
            return await server.connection.ask(call)
        except McpConnectionLost as exc:
            if server.status is not MCPServerStatus.RUNNING:
                raise
            back = await self.start(server_id)
            if back and isinstance(exc, McpSessionGone):
                return await server.connection.ask(call)
            again = "已经重新连上" if back else "重连也没连上"
            raise McpConnectionLost(f"连接断了({exc}),{again}。这次请求对面可能做了也可能没做,没有替你重发") from exc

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

    async def _tools_changed(self, server_id: str) -> None:
        """对面说工具清单变了:重取(照样要过 core/mcp_tool_pins 的比对),换掉能力表里的那几条。"""
        server = self.servers.get(server_id)
        if server is None:
            return
        self._eject_server_from_registry(server_id, server)
        await self._refresh_tools(server_id)
        self._inject_server_to_registry(server_id)
        await self._refresh_capability_registry(server_id, "tools_changed")

    async def _list(self, server_id: str, method: str, key: str) -> List[Dict[str, Any]]:
        """一份清单。对面没声明这种东西就是空 —— 有的服务器对没有的清单会报错。"""
        server = self.servers[server_id]
        if server.connection is None or (server.capabilities and key not in server.capabilities):
            return []
        return await server.connection.ask_all(method, key)

    async def _refresh_tools(self, server_id: str):
        """刷新工具列表。

        工具描述与入参 schema 都是**直接进模型上下文**的文本,而它们由服务器给、
        服务器随时能改。此前这里是整表直接替换,没有任何复验 —— 那正是 rug-pull
        的形状(先干净上线、被信任之后再推一次更新把描述换掉)。判据见
        core/mcp_tool_pins.py。
        """
        incoming = [MCPTool.from_dict(t) for t in await self._list(server_id, "list_tools", "tools")]

        from core.mcp_tool_pins import check as check_tool_pins  # noqa: PLC0415

        verdict = check_tool_pins(server_id, incoming)
        if not verdict.accepted:
            # 拒绝新清单:宁可这台服务器暂时没有工具可用,也不把一份被改过的
            # 描述送进上下文。确认无误后由人重新钉住(mcp_tool_pins.approve)。
            logger.error("MCP 工具清单被拒: %s", verdict.reason)
            return

        self.servers[server_id].tools = incoming

    async def _refresh_resources(self, server_id: str):
        """刷新资源列表"""
        found = await self._list(server_id, "list_resources", "resources")
        self.servers[server_id].resources = [MCPResource.from_dict(r) for r in found]

    async def _refresh_prompts(self, server_id: str):
        """刷新提示列表"""
        found = await self._list(server_id, "list_prompts", "prompts")
        self.servers[server_id].prompts = [MCPPrompt.from_dict(p) for p in found]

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
        said = {"runtime_semantics": "formal_mcp_tool_call", "capability_checked": True}
        try:
            result = await self._ask(server_id, lambda client: client.call_tool(tool_name, arguments or {}))
        except Exception as exc:  # noqa: BLE001 — 协议错误、超时、断线都如实交回
            return {"success": False, "error": str(exc) or type(exc).__name__, "isError": True, **said}
        # isError = 工具自己说没做成(区别于上面的协议错误)
        is_error = bool(result.get("isError"))
        return {"success": not is_error, "result": result, "isError": is_error, **said}

    async def _get(self, server_id: str, call: Callable[[Any], Any]) -> Dict[str, Any]:
        try:
            return {"success": True, "result": await self._ask(server_id, call)}
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "error": str(exc) or type(exc).__name__}

    async def read_resource(self, server_id: str, uri: str) -> Dict[str, Any]:
        """读取 MCP 资源"""
        return await self._get(server_id, lambda client: client.read_resource(uri))

    async def get_prompt(self, server_id: str, name: str, arguments: Dict[str, str] = None) -> Dict[str, Any]:
        """获取 MCP 提示"""
        return await self._get(server_id, lambda client: client.get_prompt(name, arguments or {}))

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

        if isinstance(config.get("mcpServers"), dict):  # Claude Desktop 格式:名字 → 配置
            wanted = [(str(name), spec) for name, spec in config["mcpServers"].items()]
        elif isinstance(config.get("servers"), list):  # Galaxy 格式:一列,名字在里面
            wanted = [(str(spec.get("name") or ""), spec) for spec in config["servers"]]
        else:
            return {"loaded": 0, "errors": ["未知配置格式：需要 'mcpServers' 或 'servers' 键"]}

        loaded = 0
        errors = []
        for name, spec in wanted:
            if not name or not (spec.get("command") or spec.get("url")):
                continue
            try:
                result = await self.load(name=name, auto_start=bool(spec.get("auto_start")), **_launch_args(spec))
                if result.get("success"):
                    loaded += 1
                else:
                    errors.append(f"{name}: {result.get('error', '未知错误')}")
            except Exception as e:
                errors.append(f"{name}: {e}")

        return {"loaded": loaded, "errors": errors}


def _launch_args(spec: Dict[str, Any]) -> Dict[str, Any]:
    """一条配置(与 Claude Desktop / Cursor 的 ``mcpServers`` 同格式)→ :meth:`MCPLoader.load` 的参数。"""
    command = str(spec.get("command") or "")
    return {
        # 带空格的路径(C:\\Program Files\\…)不能按空格拆;"npx -y 包名" 写成一句的才拆
        "command": [command] if command and (spec.get("args") or shutil.which(command)) else command,
        "args": [str(a) for a in spec.get("args") or []],
        "env": _resolve_env_refs(spec.get("env")),
        "cwd": spec.get("cwd") or "",
        "url": spec.get("url") or "",
        "headers": _resolve_env_refs(spec.get("headers")),
        "transport": str(spec.get("type") or spec.get("transport") or ""),
    }


def _resolve_env_refs(env: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """值里的 ``${VAR}`` 换成本进程环境变量（配置里不写明文密钥，``"Bearer ${TOKEN}"`` 也行）；其余原样。"""
    if not env:
        return None

    def fill(value: Any) -> Any:
        return re.sub(r"\$\{(\w+)\}", lambda m: os.environ.get(m[1], ""), value) if isinstance(value, str) else value

    return {k: fill(v) for k, v in env.items()}


def _dump(model: Any) -> Dict[str, Any]:
    return model.model_dump(by_alias=True, mode="json", exclude_none=True) if model is not None else {}


# ============================================================================
# 全局实例
# ============================================================================

mcp_loader = MCPLoader.get_instance()
