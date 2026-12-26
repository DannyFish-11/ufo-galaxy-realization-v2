"""
Galaxy - Node & Agent Routes
===================================

Routes:
  GET  /api/v1/nodes                  - 列出节点（canonical: NodeFabricRegistry）
  GET  /api/v1/nodes/{node_name}      - 节点详情（canonical: NodeFabricRegistry）
  POST /api/v1/nodes/call             - 调用节点
  POST /api/v1/agent/deploy           - 部署 Agent 到设备
  POST /api/v1/agent/autonomous       - 自主调度执行

  GET  /api/v1/nodes/legacy/filesystem  - LEGACY/COMPAT: filesystem-based node list

Architecture note (PR-3)
------------------------
``GET /api/v1/nodes`` and ``GET /api/v1/nodes/{node_name}`` are canonical
node-list/detail surfaces.  They derive node membership and runtime status
from :class:`~core.nodes.node_fabric_registry.NodeFabricRegistry` (the
canonical runtime registry), NOT from raw filesystem scans.

A node that exists on disk but has not been registered in NodeFabricRegistry
will NOT appear in the canonical list/detail responses.  The separate
``GET /api/v1/nodes/legacy/filesystem`` route is an explicitly-marked
legacy/compat surface for diagnostics and administrative tooling; it must
not be treated as canonical runtime authority.

``node_status_cache`` (from core.routes._shared) is a legacy in-memory
cache.  It is no longer consulted by canonical list/detail surfaces.
"""

import asyncio
import json
import logging
import os
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from core.auth import require_auth
from core.node_invocation import InvocationSource, invoke_node
from core.routes._helpers import nodes_root
from core.routes._models import NodeCallRequest
from core.routes._shared import (
    connection_manager,
    registered_devices,
    task_queue,
)

logger = logging.getLogger("Galaxy.API")

# ─── PR-3 policy sentinels (node list/detail canonical surface) ───────────────
# These are imported here so that test/audit code can verify the canonical
# node list/detail refactor has been applied to this module.
try:
    from core.nodes.node_fabric_registry import (  # noqa: F401
        CANONICAL_NODE_LIST_SURFACE_READS_FROM_REGISTRY_POLICY as _POLICY_LIST,
    )
    from core.nodes.node_fabric_registry import (  # noqa: F401
        FILESYSTEM_SCAN_IS_NOT_NODE_MEMBERSHIP_AUTHORITY_POLICY as _POLICY_FS,
    )
    from core.nodes.node_fabric_registry import (  # noqa: F401
        NODE_STATUS_CACHE_IS_NOT_CANONICAL_STATUS_SOURCE_POLICY as _POLICY_CACHE,
    )

    _CANONICAL_NODE_LIST_SURFACE_PR3_ALIGNED = True
except ImportError:  # pragma: no cover
    _CANONICAL_NODE_LIST_SURFACE_PR3_ALIGNED = False


def create_router(service_manager=None, config=None) -> APIRouter:
    """Create node and agent routes router."""
    router = APIRouter()

    from core.scheduler import AutonomousScheduler

    scheduler = AutonomousScheduler(nodes_root)

    # LLM router 惰性取,不在【路由构建期】建。
    #
    # 原先这里是 ``llm_router = get_llm_route_authority().execution_router``,
    # 一行看着人畜无害,实际会一路走到 MultiLLMRouter.__init__ →
    # _discover_providers(),而那里为了探测本机 Ollama 会发**同步阻塞**的
    # httpx.get:先 /api/tags 探默认地址(timeout=2s),命中后再拉一次模型列表
    # (timeout=3s)。也就是说**每次 create_api_routes() 都要在拼路由表的时候
    # 去连一次网**,最坏加 5 秒。
    #
    # 本机没装 Ollama 时它表现为瞬间的 connection refused,所以一直没人注意;
    # 但只要那个端口是被防火墙丢包(而不是拒绝)、或者 OLLAMA_URL 指向局域网里一台
    # 关着的机器,这 5 秒就实打实压在启动路径上 —— 而且是在 uvicorn 绑端口**之前**,
    # 表现为"服务起了半天没反应",没有任何日志指向真正的原因。
    #
    # 路由构建期只该拼路由表。真正需要 router 的只有下面三个处理函数,让它们在
    # 被调用时再取:那时已经在事件循环里、已经对外服务了,探测代价由那一次请求
    # 承担,而不是由整个进程的启动承担。get_llm_route_authority() 内部有缓存,
    # 所以只有第一次真正付出这个代价。
    def _llm_router():
        from core.llm.route_authority import get_llm_route_authority

        return get_llm_route_authority().execution_router

    class AutonomousRequest(BaseModel):
        instruction: str
        context: Dict[str, Any] = {}
        model_alias: Optional[str] = None

    class AgentDeployRequest(BaseModel):
        """Agent 部署请求"""

        target_device: str  # 目标设备 ID
        instruction: str  # 自然语言指令
        execution_mode: str = "react"  # react / sequential / autonomous
        tools: List[Dict[str, Any]] = []  # 工具声明 (可选, 默认使用设备标准工具)
        priority: str = "normal"
        timeout_seconds: int = 300

    @router.get("/api/v1/nodes")
    async def list_nodes():
        """列出所有可用节点（canonical: NodeFabricRegistry）。

        Primary authority: NodeFabricRegistry.
        A node must be registered in NodeFabricRegistry to appear here.
        Filesystem metadata (config.json) is read as supplemental context only.

        Use GET /api/v1/nodes/legacy/filesystem for the legacy filesystem-based
        listing (explicit compat/diagnostics path).
        """
        nodes = []
        try:
            from core.nodes.node_fabric_registry import get_node_fabric_registry

            fab = get_node_fabric_registry()
            for node_info in sorted(fab.list_nodes(), key=lambda n: n.node_id):
                # Supplement with static filesystem metadata (config.json) if present.
                node_config: Dict[str, Any] = {}
                node_dir = os.path.join(nodes_root, node_info.node_id)
                config_file = os.path.join(node_dir, "config.json")
                if os.path.isdir(node_dir) and os.path.exists(config_file):
                    try:
                        with open(config_file, encoding="utf-8") as f:
                            node_config = json.load(f)
                    except Exception as e:
                        logger.debug(f"加载节点配置失败 {config_file}: {e}")

                # Merge: registry metadata takes precedence; config.json fills gaps.
                reg_meta: Dict[str, Any] = node_info.metadata if isinstance(node_info.metadata, dict) else {}
                nodes.append(
                    {
                        "name": node_info.node_id,
                        "description": reg_meta.get("description", node_config.get("description", "")),
                        "group": reg_meta.get("group", node_config.get("group", "")),
                        "status": (
                            node_info.status.value if hasattr(node_info.status, "value") else str(node_info.status)
                        ),
                        "capabilities": (node_info.capability_names() or node_config.get("capabilities", [])),
                        "role": (node_info.role.value if hasattr(node_info.role, "value") else str(node_info.role)),
                        "health_score": round(node_info.health_score(), 4),
                        "registry_source": "canonical",
                    }
                )
        except Exception as e:
            logger.warning(f"list_nodes: NodeFabricRegistry unavailable: {e}")

        return JSONResponse(
            {
                "nodes": nodes,
                "total": len(nodes),
                "registry_authority": "canonical:NodeFabricRegistry",
            }
        )

    @router.get("/api/v1/nodes/roster")
    async def nodes_roster():
        """节点【名单台】:全部 125 个节点的分类静态目录 ⊕ 端口 ⊕ 实时状态。

        面板「端口与节点」页用它按【类型分组、编号排序】展示所有节点(不只已注册的),
        并标出哪些是 OAuth/Key 连接器候选。与上面 canonical 的 /api/v1/nodes 不同:
        那个只列【已在 NodeFabricRegistry 注册】的运行节点;roster 覆盖磁盘上全部节点,
        用于管理/展示(状态取不到时为 unknown)。数据源见 core.node_catalog。
        """
        try:
            from core.node_catalog import get_node_roster

            return JSONResponse(get_node_roster())
        except Exception as e:  # noqa: BLE001
            logger.warning("nodes_roster 失败: %s", e)
            return JSONResponse({"count": 0, "nodes": [], "error": str(e)}, status_code=200)

    @router.post("/api/v1/nodes/{node}/start")
    async def node_start(node: str, mode: str = "subprocess"):
        """一键启动单个节点。mode=subprocess(默认,阶段2a)| container(阶段3,跑进
        所选 Docker/Podman;首次 build 慢,按需逐个起防本机过载)。"""
        try:
            # container_start_node/start_node 是同步函数,内部 subprocess.run 做
            # 容器 build(timeout 高达 1800s)——在 async 处理器里直调会把整个
            # uvicorn 事件循环冻住最长 30 分钟,期间所有 HTTP/WS 全停。放线程跑。
            if mode == "container":
                from core.node_lifecycle import container_start_node

                return JSONResponse(await asyncio.to_thread(container_start_node, node))
            from core.node_lifecycle import start_node

            return JSONResponse(await asyncio.to_thread(start_node, node))
        except Exception as e:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": str(e)}, status_code=200)

    @router.post("/api/v1/nodes/{node}/stop")
    async def node_stop(node: str, mode: str = "subprocess"):
        """一键停止单个节点。mode=container 时停并删该节点容器。"""
        try:
            # 同步 subprocess(容器 stop/rm、taskkill,timeout 至 30s)——async 处理器
            # 里直调会冻事件循环,放线程跑。
            if mode == "container":
                from core.node_lifecycle import container_stop_node

                return JSONResponse(await asyncio.to_thread(container_stop_node, node))
            from core.node_lifecycle import stop_node

            return JSONResponse(await asyncio.to_thread(stop_node, node))
        except Exception as e:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": str(e)}, status_code=200)

    # ── 阶段2b:自建 OAuth 连接器(Gmail/GitHub/Notion/Slack/Discord)──
    @router.get("/api/v1/connectors")
    async def connectors_list():
        """列出连接器 + 状态(needs_config / disconnected / connected)+ 各自 redirect_uri。"""
        try:
            from core.oauth_connectors import list_connectors

            return JSONResponse(list_connectors())
        except Exception as e:  # noqa: BLE001
            return JSONResponse({"connectors": [], "error": str(e)}, status_code=200)

    @router.post("/api/v1/connectors/{service}/credentials")
    async def connector_creds(service: str, request: Request):
        """存该服务自建 OAuth App 的 client_id/secret(首次配置)。"""
        try:
            body = await request.json()
            from core.oauth_connectors import set_credentials

            return JSONResponse(set_credentials(service, body.get("client_id", ""), body.get("client_secret", "")))
        except Exception as e:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": str(e)}, status_code=200)

    # 注:GET /connectors/{service}/authorize 与 /callback 已迁至
    # create_oauth_router()(开放路由组)。两者都是【浏览器导航】端点 ——
    # authorize 由面板弹窗直接打开、callback 由 Google/GitHub 等身份提供方
    # 重定向而来,均不可能携带 Bearer 头;留在本鉴权组里意味着生产模式
    # (强制鉴权)下整条 OAuth 连接器授权流程结构性死锁(弹窗 401、回调 401)。

    @router.post("/api/v1/connectors/{service}/disconnect")
    async def connector_disconnect(service: str):
        """断开连接(删本机 token)。"""
        try:
            from core.oauth_connectors import disconnect

            return JSONResponse(disconnect(service))
        except Exception as e:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": str(e)}, status_code=200)

    @router.get("/api/v1/nodes/legacy/filesystem")
    async def list_nodes_legacy_filesystem():
        """LEGACY/COMPAT: 从磁盘目录扫描列出节点。

        ⚠️  This is an explicit legacy/compat surface for diagnostics and
        administrative tooling ONLY.  It is NOT canonical runtime authority.
        A node appearing here does not mean it belongs to the active system.

        Use GET /api/v1/nodes for the canonical runtime-aligned node list.
        """
        nodes = []
        nodes_dir = nodes_root
        if os.path.isdir(nodes_dir):
            for name in sorted(os.listdir(nodes_dir)):
                node_dir = os.path.join(nodes_dir, name)
                if os.path.isdir(node_dir) and os.path.exists(os.path.join(node_dir, "main.py")):
                    config_file = os.path.join(node_dir, "config.json")
                    node_config: Dict[str, Any] = {}
                    if os.path.exists(config_file):
                        try:
                            with open(config_file, encoding="utf-8") as f:
                                node_config = json.load(f)
                        except Exception as e:
                            logger.warning(f"加载节点配置失败 {config_file}: {e}")
                    nodes.append(
                        {
                            "name": name,
                            "description": node_config.get("description", ""),
                            "group": node_config.get("group", ""),
                            "has_main": True,
                            "has_fusion_entry": os.path.exists(os.path.join(node_dir, "fusion_entry.py")),
                            "capabilities": node_config.get("capabilities", []),
                            "registry_source": "legacy_filesystem",
                        }
                    )

        return JSONResponse(
            {
                "nodes": nodes,
                "total": len(nodes),
                "_compat_warning": (
                    "This endpoint lists nodes by filesystem presence only.  "
                    "It is NOT canonical runtime authority.  "
                    "Use /api/v1/nodes for canonical node list."
                ),
            }
        )

    @router.get("/api/v1/nodes/{node_name}")
    async def get_node(node_name: str):
        """获取节点详情（canonical: NodeFabricRegistry）。

        Primary authority: NodeFabricRegistry.
        Returns 404 if the node is not registered in the canonical registry.
        Filesystem metadata (config.json) is read as supplemental context only.
        """
        try:
            from core.nodes.node_fabric_registry import get_node_fabric_registry

            fab = get_node_fabric_registry()
            node_info = fab.get(node_name)
        except Exception as e:
            logger.warning(f"get_node: NodeFabricRegistry unavailable: {e}")
            node_info = None

        if node_info is None:
            raise HTTPException(
                status_code=404,
                detail=f"节点 {node_name} 未在 canonical registry (NodeFabricRegistry) 中找到",
            )

        # Supplement with static filesystem metadata (config.json) if present.
        node_dir = os.path.join(nodes_root, node_name)
        node_config: Dict[str, Any] = {}
        config_file = os.path.join(node_dir, "config.json")
        if os.path.isdir(node_dir) and os.path.exists(config_file):
            try:
                with open(config_file, encoding="utf-8") as f:
                    node_config = json.load(f)
            except Exception as e:
                logger.debug(f"加载节点配置失败 {config_file}: {e}")

        return JSONResponse(
            {
                "name": node_info.node_id,
                "status": (node_info.status.value if hasattr(node_info.status, "value") else str(node_info.status)),
                "role": (node_info.role.value if hasattr(node_info.role, "value") else str(node_info.role)),
                "health_score": round(node_info.health_score(), 4),
                "capabilities": node_info.capability_names(),
                "host": node_info.host,
                "port": node_info.port,
                "metadata": node_info.metadata if isinstance(node_info.metadata, dict) else {},
                "config": node_config,
                "has_fusion_entry": os.path.exists(os.path.join(node_dir, "fusion_entry.py")),
                "has_dockerfile": os.path.exists(os.path.join(node_dir, "Dockerfile")),
                "registry_source": "canonical",
            }
        )

    @router.post("/api/v1/agent/deploy")
    async def deploy_agent(req: AgentDeployRequest, auth: dict = Depends(require_auth)):
        """
        部署 Agent 到端侧设备

        将 AgentManifest 通过 WebSocket 推送到指定设备,
        设备端的 LocalAgentRuntime 接收后自主执行。
        """
        try:
            from core.agent_manifest import AgentManifest

            manifest = AgentManifest.create_device_control_agent(
                target_device=req.target_device,
                instruction=req.instruction,
                source_device="server",
            )
            manifest.execution_mode = req.execution_mode
            manifest.priority = req.priority
            manifest.timeout_seconds = req.timeout_seconds
            if req.tools:
                manifest.tools = req.tools

            manifest_dict = manifest.to_dict()
            checksum = manifest.checksum()

            ws_message = {
                "type": "agent_deploy",
                "manifest": manifest_dict,
                "checksum": checksum,
            }

            if connection_manager.is_online(req.target_device):
                success = await connection_manager.send_to_device(req.target_device, ws_message)
                if success:
                    logger.info(f"Agent {manifest.manifest_id[:8]} deployed to {req.target_device}")
                    return {
                        "success": True,
                        "manifest_id": manifest.manifest_id,
                        "target_device": req.target_device,
                        "checksum": checksum,
                        "status": "deployed",
                    }
                else:
                    return {"success": False, "error": f"WebSocket send failed to {req.target_device}"}
            else:
                return {
                    "success": False,
                    "error": f"Device {req.target_device} not connected",
                    "manifest_id": manifest.manifest_id,
                    "status": "queued",
                }
        except Exception as e:
            logger.error(f"Agent deploy failed: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @router.post("/api/v1/agent/autonomous")
    async def autonomous_execute(req: AutonomousRequest, auth: dict = Depends(require_auth)):
        """自主调度接口：接收自然语言指令，自动规划并执行节点任务 (ReAct Loop)"""
        try:

            async def node_executor(node_id: str, action: str, params: dict):
                # Route through the unified executor (PR-4 / PR-5) instead of
                # calling _load_node / _execute_node directly.
                result = await invoke_node(
                    node_id,
                    action,
                    params,
                    invocation_source=InvocationSource.CAPABILITY,
                )
                if result.success:
                    return result.result if result.result is not None else {"success": True}
                return {"error": result.error or "Node execution failed"}

            execution_context = req.context.copy()
            execution_context["devices"] = registered_devices
            execution_context["executor"] = node_executor

            try:
                plan_result = await scheduler.plan_and_execute(req.instruction, _llm_router(), execution_context)
                return plan_result
            except ValueError as ve:
                logger.warning(f"LLM not configured, falling back to rule-based: {ve}")
                executed_tasks = []
                if "唤醒" in req.instruction:
                    for did in registered_devices:
                        await connection_manager.send_to_device(
                            did,
                            {"type": "task", "task_type": "wake_up", "payload": {"msg": req.instruction}},
                        )
                        executed_tasks.append(f"Waking up device {did}")
                    return {
                        "success": True,
                        "reply": "已通过规则引擎唤醒所有设备 (请配置 LLM 以启用智能调度)",
                        "steps": [{"action": "wake_up", "result": "success"}],
                    }
                raise HTTPException(status_code=500, detail="LLM not configured and no rule matched")

        except Exception as e:
            logger.error(f"Autonomous execution failed: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    # ─────── Agent Factory Unified API ─────────

    class AgentCreateRequest(BaseModel):
        agent_type: str = "task"  # task / device / twin / fractal
        task_description: str = ""
        template_name: str = ""
        device_id: str = ""
        device_type: str = ""
        context: Dict[str, Any] = {}

    @router.get("/api/v1/agent/templates")
    async def list_agent_templates():
        """列出所有可用 Agent 模板"""
        from core.agent_factory import get_agent_factory

        factory = get_agent_factory(_llm_router())
        return JSONResponse(
            {
                "templates": factory.list_templates(),
                "agent_types": ["task", "device", "twin", "fractal"],
            }
        )

    @router.get("/api/v1/agent/status")
    async def agent_factory_status():
        """Agent 工厂状态"""
        from core.agent_factory import get_agent_factory

        factory = get_agent_factory(_llm_router())
        return JSONResponse(factory.get_status())

    @router.post("/api/v1/agent/create")
    async def create_agent_unified(req: AgentCreateRequest, auth: dict = Depends(require_auth)):
        """统一 Agent 创建接口"""
        from core.agent_factory import get_agent_factory

        factory = get_agent_factory(_llm_router())
        try:
            result = factory.create_unified(
                agent_type=req.agent_type,
                task_description=req.task_description,
                template_name=req.template_name,
                device_id=req.device_id,
                device_type=req.device_type,
                context=req.context,
            )
            return JSONResponse(result)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @router.post("/api/v1/nodes/call")
    async def call_node(req: NodeCallRequest):
        """调用节点执行操作"""
        task_id = str(uuid.uuid4())

        task_queue[task_id] = {
            "task_id": task_id,
            "node_id": req.node_id,
            "action": req.action,
            "params": req.params,
            "status": "pending",
            "created_at": datetime.now().isoformat(),
        }

        task_queue[task_id]["status"] = "running"
        invocation_result = await invoke_node(
            req.node_id,
            req.action,
            req.params or {},
            invocation_source=InvocationSource.REST,
            task_id=task_id,
        )

        if invocation_result.success:
            task_queue[task_id]["status"] = "completed"
            task_queue[task_id]["result"] = invocation_result.result
            return JSONResponse(
                {
                    "success": True,
                    "task_id": task_id,
                    "request_id": invocation_result.request_id,
                    "trace_id": invocation_result.trace_id,
                    "result": invocation_result.result,
                    "duration_ms": invocation_result.duration_ms,
                }
            )
        else:
            task_queue[task_id]["status"] = "failed"
            task_queue[task_id]["error"] = invocation_result.error
            logger.error(f"节点调用失败: {req.node_id}.{req.action}: {invocation_result.error}")
            return JSONResponse(
                {
                    "success": False,
                    "task_id": task_id,
                    "request_id": invocation_result.request_id,
                    "trace_id": invocation_result.trace_id,
                    "error": invocation_result.error,
                    # 在等人批准 / 没批 / 门禁故障时,带上门那一侧的结构化原因(approval_id 等),调用方据此去批或重试
                    **({"gate": invocation_result.eligibility_denial} if invocation_result.eligibility_denial else {}),
                },
                status_code=_call_failure_status(
                    invocation_result.error or "", node_said=invocation_result.node_reported_failure
                ),
            )

    return router


def _call_failure_status(error: str, *, node_said: bool = False) -> int:
    """节点调用没成时的 HTTP 状态:在等人批准不是服务器出错(202,批了重试);没批 / 门禁拦下是 403;找不到节点 404;
    节点自己回的失败(缺 Key、没连设备……)是 502 —— 上游照实说做不成,不是这个接口坏了。"""
    if error.startswith("approval_required"):
        return 202
    if error.startswith(("approval_denied", "gate_fault")) or "denied action" in error or "denied invocation" in error:
        return 403  # 治理门按节点的类别 / 健康拒了(旧编排节点、占位节点……)也是门禁拦下,不是服务器出错
    if "目录未找到" in error:
        return 404
    return 502 if node_said else 500


def create_oauth_router() -> APIRouter:
    """OAuth 连接器的【浏览器导航】端点 —— 必须挂在开放路由组。

    authorize 由面板弹窗直接打开、callback 由身份提供方(Google/GitHub/...)
    重定向而来,两者都不可能携带 Bearer 头;若随 nodes 主路由组一起挂
    require_auth,生产模式(强制鉴权)下整条授权流程结构性死锁。
    XHR 类连接器端点(list/credentials/disconnect)仍留在鉴权组。
    """
    from core.connect_page import connect_page, connected_page

    router = APIRouter()

    @router.get("/api/v1/connectors/{service}/authorize")
    async def connector_authorize(service: str):
        """一键授权:302 跳到服务的 OAuth 授权页(带 redirect_uri + state)。"""
        from fastapi.responses import RedirectResponse

        try:
            from core.oauth_connectors import build_authorize_url

            url, err = build_authorize_url(service)
            if err or not url:
                return JSONResponse({"ok": False, "error": err or "无法生成授权链接"}, status_code=200)
            return RedirectResponse(url)
        except Exception as e:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": str(e)}, status_code=200)

    @router.get("/api/v1/connectors/{service}/callback")
    async def connector_callback(service: str, code: str = "", state: str = ""):
        """OAuth 回调:用 code 换 token 存本机,返回一个可自动关闭的提示页。

        安全:本端点在开放路由组(IdP 重定向不可能带 Bearer 头),所有插进
        HTML 的值(路径参数 service、上游返回的 account/error)一律 html.escape,
        防反射型 XSS(CodeQL 告警确认过:未转义的 service 可注入脚本)。
        """
        from fastapi.responses import HTMLResponse

        from core.oauth_connectors import handle_callback

        return HTMLResponse(connected_page(service, await handle_callback(service, code, state)))

    @router.get("/api/v1/connectors/{service}/connect")
    async def connector_connect(service: str, ticket: str = ""):
        """连接页:贴令牌,或填自建应用的编号后去网页登录。凭 ``ticket`` 认人(见 core.oauth_connectors.connect_url)。"""
        from fastapi.responses import HTMLResponse

        return HTMLResponse(connect_page(service, ticket))

    @router.post("/api/v1/connectors/{service}/connect")
    async def connector_connect_submit(service: str, request: Request):
        from fastapi.responses import HTMLResponse, RedirectResponse

        from core import oauth_connectors as oc

        form = await request.form()
        ticket = str(form.get("ticket") or "")
        if not oc.ticket_ok(service, ticket):
            return HTMLResponse(connect_page(service, ticket), status_code=403)
        if form.get("token"):
            res = await oc.save_pasted_token(service, str(form["token"]))
            if not res["ok"]:
                return HTMLResponse(connect_page(service, ticket, res["error"]))
            oc.spend_ticket(ticket)
            return HTMLResponse(connected_page(service, res))
        if form.get("client_id") and form.get("client_secret"):
            oc.set_credentials(service, str(form["client_id"]), str(form["client_secret"]))
        url, err = oc.build_authorize_url(service)
        if err or not url:
            return HTMLResponse(connect_page(service, ticket, "还没填全"))
        oc.spend_ticket(ticket)
        return RedirectResponse(url, status_code=303)

    return router
