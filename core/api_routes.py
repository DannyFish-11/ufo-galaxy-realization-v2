"""
Galaxy - 完整 API 路由模块（规范路由聚合入口）
=================================================

**架构权威声明 (Batch PR-4)**
------------------------------
``core/api_routes.py`` 是 Galaxy 的 **唯一权威 REST API 定义**。
路由所有权由 ``CANONICAL_API_ROUTES_AUTHORITY`` 哨兵声明。

API 路由按域组织于 ``core/routes/`` 子模块，本文件仅负责聚合。
Dashboard/backend 是遗留兼容层，不是 API 权威（见 ``DASHBOARD_LEGACY_SURFACE_AUTHORITY``）。

Domain → 子模块映射：
  /api/v1/system        → core/routes/system.py       （系统状态和管理）
  /api/v1/devices       → core/routes/devices.py      （设备注册和管理）
  /api/v1/nodes         → core/routes/nodes.py        （节点查询和调用）
  /api/v1/agent         → core/routes/nodes.py        （Agent 调度）
  /api/v1/command       → core/routes/command.py      （命令路由引擎）
  /api/v1/ai            → core/routes/ai.py           （AI 意图理解）
  /api/v1/vision        → core/routes/vision.py       （视觉理解）
  /api/v1/tasks         → core/routes/tasks.py        （任务管理）
  /api/v1/chat          → core/routes/chat.py         （对话接口）
  /api/v1/health        → core/routes/health.py       （统一健康管理 ★ Batch PR-4）
  /api/v1/monitoring    → core/routes/monitoring.py   （监控仪表盘 & 告警）
  /api/v1/concurrency   → core/routes/diagnostics.py  （并发状态 ★ Batch PR-4）
  /api/v1/errors        → core/routes/diagnostics.py  （错误追踪 ★ Batch PR-4）
  /api/v1/discovery     → core/routes/diagnostics.py  （节点发现 ★ Batch PR-4）
  /api/v1/security      → core/routes/diagnostics.py  （安全审计 ★ Batch PR-4）
  /api/v1/config        → core/routes/diagnostics.py  （配置管理 ★ Batch PR-4）
  /api/v1/relay         → core/routes/relay.py        （代理转发）
  /api/v1/rag           → core/routes/hybrid.py       （RAG 检索）
  /api/v1/mesh          → core/routes/hybrid.py       （Mesh P2P）
  /api/v1/vault         → core/routes/vault.py        （凭证管理）
  /api/v1/cost          → core/routes/cost.py         （成本追踪）
  /api/v1/channels      → core/routes/channels.py     （渠道插件）
  /api/v1/federation    → core/routes/federation.py   （多实例联邦）
  /api/v1/projection    → core/routes/projection.py   （运行时状态投影）
  /api/v1/operator      → core/routes/operator.py     （算子检查面 ★ PR-510）
  /api/v1/panel         → core/routes/panel.py         （统一面板聚合 ★ PR-1）
  /api/v1/stream        → (inline SSE endpoint below)  （服务端推送流）
  /ws/device            → (create_websocket_routes)    （设备 WebSocket — 兼容路径，非规范主入口，见下文）
  /ws/status            → (create_websocket_routes)    （状态推送 WebSocket）

NOTE — Device WebSocket ingress authority:
  The CANONICAL device ingress is galaxy_gateway/routes/websocket.py /ws/device/{device_id}.
  The /ws/device/{device_id} route in THIS file (core/api_routes.py) is a
  COMPATIBILITY-ONLY path retained for legacy/core-direct clients.  It must NOT
  be treated as a competing primary ingress.  New device clients MUST connect
  through the gateway canonical path instead.
"""

import asyncio
import base64
import binascii
import json
import logging
import os
import time

from core import upper_ports

_startup_time = time.time()
from dataclasses import dataclass  # noqa: E402  启动时间戳须在重导入前捕获
from datetime import datetime  # noqa: E402  启动时间戳须在重导入前捕获
from typing import Any, Dict, List, Optional  # noqa: E402  启动时间戳须在重导入前捕获

from fastapi import (  # noqa: E402  时间戳须先于重导入
    APIRouter,
    Depends,
    FastAPI,
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import JSONResponse, StreamingResponse  # noqa: E402  启动时间戳须在重导入前捕获
from pydantic import BaseModel, Field  # noqa

from core.compat_ws_vocabulary import resolve_compat_ws_branch  # noqa: E402
from core.status_ws_envelope import build_status_frame  # noqa: E402
from core.unified_response import UnifiedChatResponse  # noqa

# 导入鉴权模块
try:
    from .auth import require_auth
except ImportError:
    logging.getLogger("Galaxy.API").warning(
        "core.auth 模块未找到，所有需要鉴权的路由将拒绝访问（HTTP 401）。" "请确保 core/auth.py 存在。"
    )

    async def require_auth():
        raise HTTPException(status_code=401, detail="鉴权模块不可用，拒绝访问")


logger = logging.getLogger("Galaxy.API")

# ---------------------------------------------------------------------------
# Batch PR-4: Canonical API Routes Authority
# ---------------------------------------------------------------------------
# This sentinel declares that ``core/api_routes.py`` (and its ``core/routes/``
# sub-modules) is the **single source of truth** for route ownership, API
# schemas, and status/projection truth.
#
# ``dashboard/backend/main.py`` is a LEGACY SURFACE (see
# ``DASHBOARD_LEGACY_SURFACE_AUTHORITY`` in that module).  It must not be
# treated as an architectural or status authority.
# ---------------------------------------------------------------------------
CANONICAL_API_ROUTES_AUTHORITY = "core.api_routes"

API_COMPATIBILITY_SURFACE_BOUNDARY_POLICY = (
    "API_COMPATIBILITY_SURFACE_BOUNDARY_POLICY_V1: "
    "Compatibility routes must remain explicitly classified as transitional "
    "surfaces and must not be treated as peer authorities to canonical "
    "/api/v1/* and gateway ingress paths."
)

API_COMPATIBILITY_SURFACE_BOUNDARY_PR8_SENTINEL = (
    "API_COMPATIBILITY_SURFACE_BOUNDARY_PR8_SENTINEL_V1: "
    "Compatibility route surfaces are explicitly catalogued in "
    "get_api_compatibility_surface_registry()."
)

CORE_COMPAT_DEVICE_INGRESS_POLICY_AUTHORITY = (
    "CORE_COMPAT_DEVICE_INGRESS_POLICY_AUTHORITY_V1: "
    "core.api_routes compatibility websocket ingress is never production-equivalent. "
    "The canonical Android/V2 device ingress remains galaxy_gateway.routes.websocket "
    "/ws/device/{device_id}; protected cross-device mode blocks the core-direct "
    "compatibility ingress unless an explicit override is set for controlled fallback use."
)

PROTECTED_CORE_COMPAT_WS_OVERRIDE_ENV = "GALAXY_ALLOW_PROTECTED_CORE_COMPAT_WS"
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})


@dataclass(frozen=True)
class APICompatibilitySurface:
    """Explicit compatibility-only route surface metadata."""

    surface_id: str
    path: str
    module: str
    canonical_replacement: str
    compatibility_scope: str

    def to_dict(self) -> Dict[str, str]:
        return {
            "surface_id": self.surface_id,
            "path": self.path,
            "module": self.module,
            "canonical_replacement": self.canonical_replacement,
            "compatibility_scope": self.compatibility_scope,
        }


_API_COMPATIBILITY_SURFACES: tuple[APICompatibilitySurface, ...] = (
    APICompatibilitySurface(
        surface_id="legacy_android_http_device_routes",
        path="/api/devices/*",
        module="core.routes.compat",
        canonical_replacement="/api/v1/devices/* (core.routes.devices)",
        compatibility_scope="legacy_android_http_clients",
    ),
    APICompatibilitySurface(
        surface_id="core_direct_device_websocket_ingress",
        path="/ws/device/{device_id}",
        module="core.api_routes.create_websocket_routes",
        canonical_replacement="/ws/device/{device_id} (galaxy_gateway/routes/websocket.py)",
        compatibility_scope="legacy_core_direct_ws_clients",
    ),
)


def _normalize_chat_context(raw_context: Any) -> Optional[List[Dict]]:
    """Normalize compat-surface chat context to the runtime-shell contract."""
    if isinstance(raw_context, dict):
        return [raw_context]
    if isinstance(raw_context, list):
        return raw_context
    return None


def get_api_compatibility_surface_registry() -> List[Dict[str, str]]:
    """Return an explicit list of compatibility-only API surfaces."""
    return [entry.to_dict() for entry in _API_COMPATIBILITY_SURFACES]


def _env_truthy(value: Any) -> bool:
    """Return True when an env-style value matches the accepted truthy tokens."""
    return str(value or "").strip().lower() in _TRUTHY_ENV_VALUES


def get_core_compat_device_ingress_policy(
    env: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Return the effective activation policy for the core-direct compat WS route."""
    from core.system_mode import resolve_fabric_config

    effective_env = dict(os.environ if env is None else env)
    fabric = resolve_fabric_config(effective_env)
    compat_requested = _env_truthy(effective_env.get("GALAXY_ENABLE_CORE_COMPAT_WS", ""))
    protected_override = _env_truthy(effective_env.get(PROTECTED_CORE_COMPAT_WS_OVERRIDE_ENV, ""))
    protected_mode = fabric.is_cross_device
    blocked_by_protected_mode = compat_requested and protected_mode and not protected_override
    effective_enabled = compat_requested and not blocked_by_protected_mode

    if blocked_by_protected_mode:
        policy_state = "blocked_protected_mode"
        reason = (
            "Protected cross-device mode forbids the core-direct compatibility websocket ingress. "
            f"Use the canonical gateway ingress /ws/device/{{device_id}} or set "
            f"{PROTECTED_CORE_COMPAT_WS_OVERRIDE_ENV}=true only for explicitly controlled fallback use."
        )
    elif effective_enabled:
        policy_state = "enabled"
        reason = (
            "Compatibility websocket ingress is explicitly enabled for non-canonical fallback use."
            if not protected_override
            else "Compatibility websocket ingress override is active in protected mode."
        )
    else:
        policy_state = "disabled"
        reason = (
            "Compatibility websocket ingress is disabled by default; use canonical gateway ingress "
            "/ws/device/{device_id}."
        )

    return {
        "authority": CORE_COMPAT_DEVICE_INGRESS_POLICY_AUTHORITY,
        "compatibility_surface": "/ws/device/{device_id}",
        "compatibility_surface_factory": "core.api_routes.create_websocket_routes",
        "classification": "compatibility-only",
        "canonical_device_ingress": "/ws/device/{device_id}",
        "canonical_device_ingress_module": "galaxy_gateway.routes.websocket",
        "canonical_required_for_production": True,
        "production_equivalent": False,
        "system_mode": fabric.mode.value,
        "cross_device_enabled": fabric.cross_device_enabled,
        "protected_mode": protected_mode,
        "compat_requested": compat_requested,
        "protected_override": protected_override,
        "override_env_var": PROTECTED_CORE_COMPAT_WS_OVERRIDE_ENV,
        "blocked_by_protected_mode": blocked_by_protected_mode,
        "effective_enabled": effective_enabled,
        "policy_state": policy_state,
        "reason": reason,
    }


def get_device_ingress_surface_report(
    env: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Return a machine-readable view of canonical and compatibility ingress surfaces."""
    CANONICAL_DEVICE_INGRESS_AUTHORITY = upper_ports.resolve(
        "gateway.routes.websocket.CANONICAL_DEVICE_INGRESS_AUTHORITY"
    )
    DEVICE_WS_INGRESS_SURFACE_REGISTRY = upper_ports.resolve(
        "gateway.routes.websocket.DEVICE_WS_INGRESS_SURFACE_REGISTRY"
    )

    return {
        "canonical_device_ingress_authority": CANONICAL_DEVICE_INGRESS_AUTHORITY,
        "gateway_device_ingress_surfaces": [dict(entry) for entry in DEVICE_WS_INGRESS_SURFACE_REGISTRY],
        "core_compat_device_ingress_policy": get_core_compat_device_ingress_policy(env),
    }


from core.routes._helpers import _execute_node, _load_node, _node_instances, nodes_root  # noqa
from core.routes._models import (  # noqa
    AIIntentRequest,
    ChatRequest,
    CommandDispatchRequest,
    CommandStatus,
    ConversationRequest,
    DeviceRegisterRequest,
    DeviceStatusUpdate,
    NodeCallRequest,
    OCRRequest,
    TargetResult,
    TaskRequest,
    UnifiedCommandRequest,
    UnifiedCommandResponse,
    VisionRequest,
)

# ---------------------------------------------------------------------------
# Re-export shared state and models for backward compatibility
# (other modules that imported from core.api_routes directly still work)
# ---------------------------------------------------------------------------
from core.routes._shared import (  # noqa
    RouteConnectionPool,
    _sse_queues,
    _sse_queues_lock,
    broadcast_event,
    command_results,
    connection_manager,
    node_status_cache,
    registered_devices,
    task_queue,
)

# ============================================================================
# 创建路由 (assembles all sub-routers)
# ============================================================================


def create_api_routes(service_manager=None, config=None) -> APIRouter:
    """创建完整的 API 路由（组合各子路由模块）"""

    # Batch PR-4: dedicated health and diagnostics domain modules
    from core.routes import ai, channels, chat
    from core.routes import command as cmd_routes
    from core.routes import compat
    from core.routes import computer_use as computer_use_route
    from core.routes import config as config_route
    from core.routes import cost, devices
    from core.routes import diagnostics as diagnostics_routes
    from core.routes import federation
    from core.routes import health as health_routes
    from core.routes import hybrid
    from core.routes import modality as modality_route
    from core.routes import models as models_route
    from core.routes import monitoring, nodes
    from core.routes import onboarding as onboarding_routes
    from core.routes import pairing as pairing_routes
    from core.routes import perception as perception_routes
    from core.routes import relay
    from core.routes import remote_desktop as remote_desktop_routes
    from core.routes import sessions, system, tasks, twin
    from core.routes import ui_act as ui_act_route
    from core.routes import user_providers as user_providers_route
    from core.routes import vault, vision

    try:
        from core.routes import protocols
    except ImportError:
        protocols = None
    try:
        from core.routes import observability
    except ImportError:
        observability = None
    # C阶段功能路由（可选加载）
    try:
        from core.routes import c_stage
    except ImportError:
        c_stage = None
    # GitHub 插件路由（可选加载）
    try:
        from core.routes import github as github_routes
    except ImportError:
        github_routes = None
    # OpenCode 代码生成路由（可选加载）
    try:
        from core.routes import opencode as opencode_routes
    except ImportError:
        opencode_routes = None
    # 治理路由（/api/v1/governance/*）—— 之前定义了 create_router() 但从未挂载，
    # 导致所有治理端点 404。可选加载。
    try:
        from core.routes import governance as governance_routes
    except ImportError:
        governance_routes = None
    # 弹性/断路器路由（/api/v1/resilience/*）—— 同样定义了但从未挂载。可选加载。
    try:
        from core.routes import resilience as resilience_routes
    except ImportError:
        resilience_routes = None

    router = APIRouter()

    # 除健康检查 / 文档 / 可观测 / 设备自注册外都挂这道鉴权(require_auth 自己看 is_auth_enabled):后端听 0.0.0.0,原先对话、
    # 设置、操作电脑、批准、给设备下命令、记忆卡片都没挂,同一局域网不带令牌就能用(网关 app 有全局 Bearer 中间件,这个 app 没有)。
    # 面板与主进程每个请求都带本机令牌(electron/main.js),不受影响。各组为什么挂、没挂的为什么不挂:tests/test_lan_cannot_*。
    _auth_deps = [Depends(require_auth)]

    # 按原始顺序 include 各子路由，确保行为与重构前完全一致
    # Sensitive routes: auth required
    router.include_router(system.create_router(service_manager=service_manager, config=config), dependencies=_auth_deps)
    router.include_router(nodes.create_router(service_manager=service_manager, config=config), dependencies=_auth_deps)
    router.include_router(tasks.create_router(service_manager=service_manager, config=config), dependencies=_auth_deps)
    router.include_router(
        cmd_routes.create_router(service_manager=service_manager, config=config), dependencies=_auth_deps
    )
    router.include_router(relay.create_router(service_manager=service_manager, config=config), dependencies=_auth_deps)
    # 配对与对端信任:签发/接纳名片、调整信任级别、签发能力令牌。
    # 属授权面,必须鉴权 —— 否则任何人都能把自己提成 trusted。
    router.include_router(
        pairing_routes.create_router(service_manager=service_manager, config=config), dependencies=_auth_deps
    )
    # 设备接入平面:候选 → 成员、移除、邀请。能把设备拉进/踢出系统,必须鉴权。
    router.include_router(
        onboarding_routes.create_router(service_manager=service_manager, config=config), dependencies=_auth_deps
    )
    router.include_router(vault.create_router(service_manager=service_manager, config=config), dependencies=_auth_deps)
    router.include_router(
        federation.create_router(service_manager=service_manager, config=config), dependencies=_auth_deps
    )
    # 远程桌面兜底接管(VNC):接管能力,需鉴权
    router.include_router(
        remote_desktop_routes.create_router(service_manager=service_manager, config=config), dependencies=_auth_deps
    )
    # 治理与弹性路由:此前从未挂载(端点 404),补齐注册。均为运维/治理面,需鉴权。
    if governance_routes is not None:
        router.include_router(governance_routes.create_router(), dependencies=_auth_deps)
    if resilience_routes is not None:
        router.include_router(resilience_routes.create_router(), dependencies=_auth_deps)
    # OpenAI 兼容音频端点(/v1/audio/*):仓库已有 /v1/chat/completions,音频那两个一直缺,
    # 于是 6 个 TTS + 2 个 ASR 引擎只能被内部调用。需鉴权——它能驱动本机合成与识别。
    try:
        from core.routes import openai_audio as _openai_audio_routes

        router.include_router(_openai_audio_routes.create_router(), dependencies=_auth_deps)
    except Exception as _e:  # noqa: BLE001 — 音频依赖缺失时不应拖垮整个 API 层
        logger.warning("OpenAI 兼容音频路由加载失败（可选）: %s", _e)

    # 不带令牌能读的只有健康检查、/metrics、客户端配置发现、OAuth 登录(逐条见 tests/test_lan_cannot_drive_*)
    # 修复路由遮蔽:devices 路由含 catch-all GET /api/v1/devices/{device_id}
    # (正则 ^/api/v1/devices/[^/]+$),而 Starlette 按注册顺序、无特异性排序匹配。
    # 若单段字面量端点(/devices/health、/readiness、/cross-device-ready、
    # /participation)注册在其后,会被 {device_id} 抢先匹配、以 device_id="health"
    # 落到 get_device→404,四个文档化列表端点永久不可达。故先注册这些字面量路由。
    try:
        from core.routes.device_health import router as _device_health_router

        router.include_router(_device_health_router, dependencies=_auth_deps)
    except Exception as _e:  # noqa: BLE001
        logger.warning("设备健康路由加载失败（可选）: %s", _e)
    try:
        from core.routes import device_readiness as _device_readiness_routes

        router.include_router(_device_readiness_routes.create_router(), dependencies=_auth_deps)
    except Exception as _e:  # noqa: BLE001
        logger.warning("设备就绪路由加载失败（可选）: %s", _e)
    router.include_router(devices.create_router(service_manager=service_manager, config=config))
    router.include_router(vision.create_router(service_manager, config), dependencies=_auth_deps)
    router.include_router(perception_routes.create_router(service_manager=service_manager, config=config))
    router.include_router(chat.create_router(service_manager, config), dependencies=_auth_deps)
    router.include_router(ai.create_router(service_manager, config), dependencies=_auth_deps)
    router.include_router(monitoring.create_router(service_manager=service_manager, config=config))
    # Batch PR-4: health and diagnostics domain modules (extracted from monitoring)
    router.include_router(health_routes.create_router(service_manager=service_manager, config=config))
    router.include_router(diagnostics_routes.create_router(service_manager, config), dependencies=_auth_deps)
    # 内部诊断索引：各子系统写好了却读不出来的快照（只读，需鉴权，面板不画）
    from core.routes import internals as internals_routes

    router.include_router(internals_routes.create_router(), dependencies=_auth_deps)
    router.include_router(hybrid.create_router(service_manager, config), dependencies=_auth_deps)
    router.include_router(cost.create_router(service_manager, config), dependencies=_auth_deps)
    router.include_router(channels.create_router(service_manager, config), dependencies=_auth_deps)
    router.include_router(compat.create_router(service_manager=service_manager, config=config))
    router.include_router(twin.create_router(service_manager, config), dependencies=_auth_deps)
    router.include_router(sessions.create_router(service_manager, config), dependencies=_auth_deps)
    # OAuth 连接器的浏览器导航端点(authorize 弹窗 / IdP 回调)——不可能携带
    # Bearer 头,必须免鉴权,否则生产模式下授权流程结构性死锁。见 nodes.py。
    router.include_router(nodes.create_oauth_router())
    router.include_router(config_route.router, dependencies=_auth_deps)
    router.include_router(models_route.router, dependencies=_auth_deps)
    router.include_router(user_providers_route.router, dependencies=_auth_deps)  # 「我的模型服务」(用户自加的端点)
    router.include_router(ui_act_route.router, dependencies=_auth_deps)
    router.include_router(computer_use_route.router, dependencies=_auth_deps)
    router.include_router(modality_route.router, dependencies=_auth_deps)
    if protocols:
        router.include_router(protocols.create_router(service_manager, config), dependencies=_auth_deps)
    if observability:
        router.include_router(observability.create_router(service_manager=service_manager, config=config))
    if c_stage:
        router.include_router(c_stage.create_router(service_manager, config), dependencies=_auth_deps)
    if github_routes:
        router.include_router(github_routes.create_router(service_manager, config), dependencies=_auth_deps)
    if opencode_routes:
        router.include_router(opencode_routes.create_router(service_manager, config), dependencies=_auth_deps)

    # 网关侧独有能力并入权威层;为什么这么做见 core/gateway_surface_merge.py。
    try:
        from core.gateway_surface_merge import merge_gateway_only_routers

        merge_gateway_only_routers(router)
    except Exception as _merge_err:  # noqa: BLE001 — 整合层缺席不阻断权威 API
        logger.warning("网关能力并入权威层失败(可选): %s", _merge_err)

    # OAuth 登录面(/auth/oauth/*)。这一族此前**任何进程都没有服务过** ——
    # 详见 core/auth_surface_merge 的模块说明。
    from core.auth_surface_merge import merge_auth_routes

    merge_auth_routes(router)

    # Control Plane Phase 2: audit ledger and HITL approval routes
    try:
        from core.routes import audit as audit_routes

        router.include_router(audit_routes.create_router(), dependencies=_auth_deps)  # 审计轨迹里有对话原文
    except Exception as _e:
        logger.warning("审计路由加载失败（可选）: %s", _e)
    try:
        from core.routes import approvals as approvals_routes

        router.include_router(approvals_routes.create_router(), dependencies=_auth_deps)  # 人在环的批准本身
    except Exception as _e:
        logger.warning("审批路由加载失败（可选）: %s", _e)
    # Control Plane Phase 4: security policy routes
    try:
        from core.routes import security_policy as security_policy_routes

        router.include_router(security_policy_routes.create_router(), dependencies=_auth_deps)
    except Exception as _e:
        logger.warning("安全策略路由加载失败（可选）: %s", _e)
    # Control Plane Phase 5 设备健康 & PR 设备就绪/参与路由已【提前】在 devices
    # catch-all 之前注册(见上方路由遮蔽修复),此处不再重复注册。
    # PR-4 Status Board V2: read-only RuntimeProjection endpoint
    try:
        from core.routes import projection as projection_routes

        router.include_router(projection_routes.create_router(), dependencies=_auth_deps)
    except Exception as _e:
        logger.warning("投影路由加载失败（可选）: %s", _e)
    # PR1114 follow-up: unified operational readiness / clone-to-use acceptance surfaces
    try:
        from core.routes import operational_readiness as operational_readiness_routes

        router.include_router(operational_readiness_routes.create_router(), dependencies=_auth_deps)
    except Exception as _e:
        logger.warning("可操作就绪面路由加载失败（可选）: %s", _e)

    # PR-16: Cross-Plane Contract Map — read-only contract introspection endpoints
    # PR-19: Reliability Contract — GET /api/v1/contracts/reliability is also
    #        served by this router (delivery semantics for existing runtime paths).
    try:
        from core.routes import contracts as contracts_routes

        router.include_router(contracts_routes.create_router(), dependencies=_auth_deps)
    except Exception as _e:
        logger.warning("合约路由加载失败（可选）: %s", _e)

    # PR-20: Capability Runtime State — read-only capability runtime summaries.
    #        GET /api/v1/capabilities/runtime
    #        GET /api/v1/capabilities/runtime/{capability_name}
    try:
        from core.routes import capabilities_runtime as cap_runtime_routes

        router.include_router(cap_runtime_routes.create_router(), dependencies=_auth_deps)
    except Exception as _e:
        logger.warning("能力运行时路由加载失败（可选）: %s", _e)

    # PR-510: Operator Surface API — read-only operator inspection endpoints.
    #         GET /api/v1/operator/snapshot
    #         GET /api/v1/operator/inspect/task/{task_id}
    #         GET /api/v1/operator/inspect/route/{task_id}
    #         GET /api/v1/operator/inspect/executor/{node_id}
    #         GET /api/v1/operator/inspect/failure/{task_id}
    #         GET /api/v1/operator/inspect/lineage/{task_id}
    try:
        from core.routes import operator as operator_routes

        router.include_router(operator_routes.create_router(), dependencies=_auth_deps)
    except Exception as _e:
        logger.warning("算子路由加载失败（可选）: %s", _e)

    # PR-1: Unified Panel Aggregation — single canonical panel/runtime endpoint.
    #        GET /api/v1/panel/unified
    try:
        from core.routes import panel as panel_routes

        router.include_router(panel_routes.create_router(), dependencies=_auth_deps)  # 含记忆卡片、对话主线
    except Exception as _e:
        logger.warning("统一面板路由加载失败（可选）: %s", _e)

    # PR-2: Desktop Existence Surface — unified assistant-like existence endpoint.
    #        GET /api/v1/existence/surface
    try:
        from core.routes import existence as existence_routes

        router.include_router(existence_routes.create_router(), dependencies=_auth_deps)
    except Exception as _e:
        logger.warning("存在面路由加载失败（可选）: %s", _e)

    # PR-512: Runtime Closure Audit — closure gap sweep integration sentinel.
    #         The audit module is loaded lazily here so that its import errors
    #         never block API startup.  The sentinel asserts the audit layer is
    #         present and machine-checkable.
    try:
        from core.runtime_closure_audit import RUNTIME_CLOSURE_AUDIT_AUTHORITY as _RCA_AUTHORITY  # noqa

        RUNTIME_CLOSURE_AUDIT_INTEGRATED: str = "API_ROUTES::RUNTIME_CLOSURE_AUDIT_INTEGRATED_V1"
    except ImportError:
        RUNTIME_CLOSURE_AUDIT_INTEGRATED: str = (  # type: ignore[no-redef]  # noqa: F841
            "API_ROUTES::RUNTIME_CLOSURE_AUDIT_INTEGRATED_UNAVAILABLE"
        )

    # -----------------------------------------------------------------------
    # PR4: Server-Sent Events (SSE) streaming endpoint — /api/v1/stream
    # -----------------------------------------------------------------------
    # Clients that cannot use WebSocket (e.g. HTTP-only proxies, simple JS
    # EventSource) can subscribe here.  The server pushes the same payloads
    # that broadcast_event() emits to WebSocket /ws/status subscribers.
    #
    # Graceful degradation: if the event loop is unavailable or the client
    # disconnects, the generator exits cleanly without raising.
    # -----------------------------------------------------------------------

    # Keep-alive interval (seconds) — also used by StatusPoller in windows_client.
    # Both must stay in sync; see windows_client/main.py StatusPoller.run().
    _SSE_KEEPALIVE_SECS = 30.0

    @router.get("/api/v1/stream", dependencies=_auth_deps)  # 推的是设备 / 能力的实时变化
    async def sse_stream(request: Request):
        """SSE 实时事件流 — 推送 capability_update / device_update / agent_update / mcp_update / skill_update。

        客户端用法 (JavaScript EventSource)::

            const es = new EventSource('/api/v1/stream');
            es.onmessage = (e) => {
              const event = JSON.parse(e.data);
              console.log(event.type, event.data);
            };

        每 30 秒发送一次 keep-alive 注释，防止连接超时。
        """
        queue: asyncio.Queue = asyncio.Queue(maxsize=128)

        async def _register():
            async with _sse_queues_lock:
                _sse_queues.add(queue)

        async def _unregister():
            async with _sse_queues_lock:
                _sse_queues.discard(queue)

        async def event_generator():
            await _register()
            try:
                # Send a welcome event immediately so the client knows it's connected
                welcome = json.dumps(
                    {
                        "type": "connected",
                        "message": "Galaxy SSE stream connected",
                        "timestamp": datetime.now().isoformat(),
                    }
                )
                yield f"data: {welcome}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        payload = await asyncio.wait_for(queue.get(), timeout=_SSE_KEEPALIVE_SECS)
                        yield f"data: {json.dumps(payload)}\n\n"
                    except asyncio.TimeoutError:
                        # Send keep-alive comment
                        yield ": heartbeat\n\n"
                    except asyncio.CancelledError:
                        break
            finally:
                await _unregister()

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    # -----------------------------------------------------------------------
    # NOTE (Batch PR-4): All /api/v1/* inline route handlers below this point
    # were dead code — they were already covered by the sub-module routers
    # included above.  They have been removed to declutter the aggregation
    # file.  Canonical route implementations live in core/routes/ sub-modules.
    # -----------------------------------------------------------------------

    return router


# ============================================================================
# LLM 降级调用 (kept here for WebSocket handler)
# ============================================================================


async def _chat_with_gemini(req: ChatRequest, api_key: str) -> JSONResponse:
    """使用 Gemini API 进行对话"""
    import httpx

    contents = []
    for ctx in req.context[-10:]:
        role = "user" if ctx.get("role") == "user" else "model"
        contents.append({"role": role, "parts": [{"text": ctx.get("content", "")}]})
    contents.append({"role": "user", "parts": [{"text": req.message}]})

    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={api_key}",
            json={
                "contents": contents,
                "systemInstruction": {"parts": [{"text": "你是 Galaxy 智能助手，一个 L4 级自主性 AI 系统。"}]},
            },
        )
        resp.raise_for_status()
        data = resp.json()
        reply = data["candidates"][0]["content"]["parts"][0]["text"]

        return JSONResponse({"success": True, "reply": reply, "model": "gemini-2.0-flash"})


async def _chat_with_openrouter(req: ChatRequest, api_key: str) -> JSONResponse:
    """使用 OpenRouter API 进行对话"""
    import httpx

    messages = [{"role": "system", "content": "你是 Galaxy 智能助手，一个 L4 级自主性 AI 系统。"}]
    for ctx in req.context[-10:]:
        messages.append(ctx)
    messages.append({"role": "user", "content": req.message})

    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"model": "google/gemini-2.0-flash-exp:free", "messages": messages, "max_tokens": 2048},
        )
        resp.raise_for_status()
        data = resp.json()
        reply = data["choices"][0]["message"]["content"]

        return JSONResponse({"success": True, "reply": reply, "model": data.get("model", "openrouter")})


# ============================================================================
# WebSocket 端点
# ============================================================================


def create_websocket_routes(app: FastAPI, service_manager=None):
    """创建 WebSocket 端点 — 兼容层 (非规范设备主入口)

    COMPATIBILITY SURFACE — NOT the canonical device ingress.

    The canonical device ingress is galaxy_gateway/routes/websocket.py
    /ws/device/{device_id}.  The routes registered here are retained for
    legacy/core-direct clients only and must not be introduced as a second
    primary device ingress authority.
    """

    from core.desktop_presence_runtime import get_desktop_presence_runtime as _get_desktop_presence_runtime

    compat_ws_policy = get_core_compat_device_ingress_policy()
    logger.info(
        "Core compat WS ingress policy resolved: state=%s requested=%s enabled=%s " "protected_mode=%s system_mode=%s",
        compat_ws_policy["policy_state"],
        compat_ws_policy["compat_requested"],
        compat_ws_policy["effective_enabled"],
        compat_ws_policy["protected_mode"],
        compat_ws_policy["system_mode"],
    )
    # 这条弃用提示每次桌面启动都会打印一遍(默认路径就会走到这里),对最终用户
    # 是噪音——它面向的是【集成方开发者】,不是运行时故障。降到 info 级别陈述一次
    # 即可,避免真机日志里一条 WARNING 反复吓人。
    logger.info(
        "core/api_routes.py create_websocket_routes() 为兼容层;新客户端应使用 "
        "galaxy_gateway/routes/websocket.py 的 /ws/device/{device_id} 作为唯一"
        "规范设备入口(此兼容路径未来会移除)。"
    )

    def _stamp_problem_closure_to_task_queue(
        task_id: str,
        outcome: Any,
    ) -> None:
        if task_id not in task_queue or outcome is None:
            return
        task_queue[task_id]["problem_execution_closure"] = outcome.problem_execution_closure
        task_queue[task_id]["task_completed"] = outcome.task_completed
        task_queue[task_id]["problem_solved"] = outcome.problem_solved
        task_queue[task_id]["problem_solved_via"] = outcome.problem_solved_via

    def _normalize_compat_status(raw_status: Any) -> str:
        try:
            from core.unified_result_ingress import normalize_status as _normalize_status

            return _normalize_status(raw_status)
        except Exception as exc:
            logger.debug("Fallback triggered: %s", exc)
            _raw = str(raw_status or "").lower().strip()
            if _raw in ("failed", "error"):
                return "failed"
            if _raw == "cancelled":
                return "cancelled"
            if _raw == "degraded":
                return "degraded"
            return "completed"

    # -----------------------------------------------------------------------
    # [COMPAT] /ws/device/{device_id}
    #
    # Compatibility-only device WebSocket path.  This endpoint is NOT the
    # canonical device ingress.  The canonical path is:
    #   galaxy_gateway/routes/websocket.py → /ws/device/{device_id}
    #
    # This route is retained for clients that connect directly to the core
    # layer without going through the gateway.  It must not be extended with
    # new primary-ingress semantics.
    # -----------------------------------------------------------------------
    @app.websocket("/ws/device/{device_id}")
    async def device_websocket(websocket: WebSocket, device_id: str):
        """[COMPAT] 设备 WebSocket 连接 — 兼容路径（非规范主入口）

        Compatibility-only path.  The canonical device ingress is
        galaxy_gateway/routes/websocket.py /ws/device/{device_id}.
        """
        if not compat_ws_policy["effective_enabled"]:
            blocked_by_policy = compat_ws_policy["blocked_by_protected_mode"]
            message_type = "compat_ws_blocked_protected_mode" if blocked_by_policy else "compat_ws_disabled"
            await websocket.accept()
            await websocket.send_json(
                {
                    "type": message_type,
                    "message": compat_ws_policy["reason"],
                    "recommended_canonical_path": f"/ws/device/{device_id}",
                    "system_mode": compat_ws_policy["system_mode"],
                    "policy_state": compat_ws_policy["policy_state"],
                    "override_env_var": compat_ws_policy["override_env_var"],
                    "how_to_enable": (
                        "Set GALAXY_ENABLE_CORE_COMPAT_WS=true explicitly for fallback use."
                        if not blocked_by_policy
                        else (
                            "Unset GALAXY_ENABLE_CORE_COMPAT_WS or move to canonical gateway ingress. "
                            f"Only set {compat_ws_policy['override_env_var']}=true for explicitly "
                            "controlled migration/debug fallback in protected mode."
                        )
                    ),
                }
            )
            await websocket.close(
                code=1008,
                reason=(
                    "Core compat WS blocked by protected-mode policy"
                    if blocked_by_policy
                    else "Core compat WS disabled"
                ),
            )
            return

        logger.warning(
            "Core compat WS ingress used for device_id=%s. "
            "This path is compatibility-only; canonical ingress is gateway /ws/device/{device_id}.",
            device_id,
        )
        await connection_manager.connect_device(websocket, device_id)

        # ── SSOT: propagate connection-online state to UDM first ──────────
        # PR-E: device presence/state is governed by UDM (SSOT).
        # The compat cache (registered_devices) is updated only as a
        # read-only mirror AFTER the UDM write, and only if the entry
        # already exists there.
        try:
            from core.unified.device_manager import get_unified_device_manager as _get_udm

            _get_udm().patch_device(device_id, {"status": "online"})
        except Exception as _udm_err:
            logger.debug("compat_ws: UDM online patch failed for %s — %s", device_id, _udm_err)
        # COMPAT_MIRROR_WRITE: update compat cache AFTER UDM write (non-authoritative)
        if device_id in registered_devices:
            registered_devices[device_id]["last_seen"] = datetime.now().isoformat()  # COMPAT_MIRROR_WRITE
            registered_devices[device_id]["status"] = "online"  # COMPAT_MIRROR_WRITE

        try:
            while True:
                data = await websocket.receive_json()
                # 本面分支名与 AIP 类型名不是一套词汇,按 AIP 归一表改道(见该模块)
                msg_type = resolve_compat_ws_branch(data.get("type", ""))

                if msg_type == "heartbeat":
                    # SSOT: write heartbeat to UDM first
                    try:
                        from core.unified.device_manager import get_unified_device_manager as _get_udm

                        _get_udm().heartbeat(device_id)
                    except Exception as _udm_hb_err:
                        logger.debug("compat_ws: UDM heartbeat failed for %s — %s", device_id, _udm_hb_err)
                    # COMPAT_MIRROR_WRITE: update compat cache AFTER UDM heartbeat
                    if device_id in registered_devices:
                        registered_devices[device_id]["last_seen"] = datetime.now().isoformat()  # COMPAT_MIRROR_WRITE
                    await websocket.send_json({"type": "heartbeat_ack", "timestamp": datetime.now().isoformat()})

                elif msg_type == "status_update":
                    # COMPAT_MIRROR_WRITE: registered_devices is not truth source; update after UDM
                    if device_id in registered_devices:
                        registered_devices[device_id]["status_detail"] = data.get("status", {})  # COMPAT_MIRROR_WRITE
                        registered_devices[device_id]["last_seen"] = datetime.now().isoformat()  # COMPAT_MIRROR_WRITE
                    await connection_manager.broadcast_status(
                        {
                            "type": "device_status_update",
                            "device_id": device_id,
                            "status": data.get("status", {}),
                            "timestamp": datetime.now().isoformat(),
                        }
                    )

                elif msg_type == "command_result":
                    cmd_id = data.get("command_id")
                    if cmd_id:
                        connection_manager.resolve_command_response(cmd_id, data.get("payload", data))
                    await connection_manager.broadcast_status(
                        {
                            "type": "command_result",
                            "device_id": device_id,
                            "data": data,
                            "timestamp": datetime.now().isoformat(),
                        }
                    )

                elif msg_type == "task_result":
                    task_id = data.get("task_id", "")
                    if task_id:
                        _raw_status = data.get("status", "")
                        _mapped_status = _normalize_compat_status(_raw_status)
                        _compat_outcome = None
                        _compat_was_dedup = False
                        try:
                            from core.unified_result_ingress import (
                                NormalizedResultEvent,
                                ResultSourceChannel,
                                ingest_result,
                            )

                            _raw_epoch = (
                                data["continuity_epoch"] if "continuity_epoch" in data else data.get("session_epoch")
                            )
                            _epoch_val: Optional[int] = int(_raw_epoch) if _raw_epoch is not None else None
                            _event = NormalizedResultEvent(
                                task_id=task_id,
                                device_id=device_id,
                                raw_message_type="task_result",
                                normalized_result_kind="task_result",
                                normalized_status=_mapped_status,
                                source_channel=ResultSourceChannel.COMPAT_WS,
                                payload=data,
                                trace_id=data.get("trace_id", ""),
                                raw_message=data,
                                session_epoch=_epoch_val,
                            )
                            _compat_outcome = ingest_result(_event)
                            _compat_was_dedup = _compat_outcome.was_deduplicated
                            if _compat_was_dedup:
                                logger.debug(
                                    "compat_ws: duplicate task_result suppressed "
                                    "(unified ingress): task_id=%s device_id=%s",
                                    task_id,
                                    device_id,
                                )
                        except Exception as _ingress_err:
                            logger.debug(
                                "compat_ws: task_result unified ingress skipped (non-fatal): %s",
                                _ingress_err,
                            )

                        if not _compat_was_dedup:
                            if task_id in task_queue:
                                task_queue[task_id]["status"] = _mapped_status
                                task_queue[task_id]["result"] = data.get("result", {})
                                task_queue[task_id]["completed_at"] = datetime.now().isoformat()
                                _stamp_problem_closure_to_task_queue(
                                    task_id,
                                    _compat_outcome,
                                )

                elif msg_type == "goal_result":
                    # ── goal_result compat-path handler ───────────────────────
                    # Android's OfflineTaskQueue queues goal_result messages
                    # (alongside task_result) and drains them on reconnect with
                    # real status values (success/failed/error/cancelled).
                    # Before this fix there was no handler at all — every
                    # goal_result fell through to the "unknown message type"
                    # branch, meaning goal execution outcomes were silently
                    # discarded on the compat path.
                    #
                    # This handler applies the same three-layer fix that PR #886
                    # applied to task_result:
                    #   1. Idempotency guard  — suppress offline-replay duplicates
                    #   2. Status truth mapping — map Android taxonomy to canonical
                    #   3. Truth chain call    — drive truth_ingress, reconcile,
                    #                           lifecycle update, completion linkage
                    _goal_task_id = data.get("task_id", "") or data.get("goal_id", "")
                    if _goal_task_id:
                        _goal_outcome = None
                        _goal_already_seen = False
                        try:
                            from core.unified_result_ingress import (
                                NormalizedResultEvent,
                                ResultSourceChannel,
                                ingest_result,
                            )
                            from core.unified_result_ingress import normalize_status as _normalize_status

                            _goal_mapped_status = _normalize_status(data.get("status", ""))
                            _goal_raw_epoch = (
                                data["continuity_epoch"] if "continuity_epoch" in data else data.get("session_epoch")
                            )
                            _goal_epoch_val: Optional[int] = (
                                int(_goal_raw_epoch) if _goal_raw_epoch is not None else None
                            )
                            _goal_event = NormalizedResultEvent(
                                task_id=_goal_task_id,
                                device_id=device_id,
                                raw_message_type="goal_result",
                                normalized_result_kind="goal_result",
                                normalized_status=_goal_mapped_status,
                                source_channel=ResultSourceChannel.COMPAT_WS,
                                payload=data,
                                trace_id=data.get("trace_id", ""),
                                raw_message=data,
                                idempotency_key=f"goal_result:{_goal_task_id}",
                                session_epoch=_goal_epoch_val,
                            )
                            _goal_outcome = ingest_result(_goal_event)
                            if _goal_outcome.was_deduplicated:
                                _goal_already_seen = True
                                logger.debug(
                                    "compat_ws: duplicate goal_result suppressed "
                                    "(unified ingress): task_id=%s device_id=%s",
                                    _goal_task_id,
                                    device_id,
                                )
                        except Exception as _goal_ingress_err:
                            logger.debug(
                                "compat_ws: goal_result unified ingress skipped " "(non-fatal): %s",
                                _goal_ingress_err,
                            )

                        if not _goal_already_seen:
                            # ── Status truth mapping ───────────────────────
                            # Android sends real status (success/failed/error/
                            # cancelled/degraded).  Map to canonical V2 status
                            # rather than silently discarding or assuming success.
                            _goal_raw_status = data.get("status", "")
                            _goal_mapped_status = _normalize_compat_status(_goal_raw_status)

                            logger.info(
                                "compat_ws: goal_result task_id=%s status=%s→%s",
                                _goal_task_id,
                                _goal_raw_status,
                                _goal_mapped_status,
                            )

                            if _goal_task_id in task_queue:
                                task_queue[_goal_task_id]["status"] = _goal_mapped_status
                                task_queue[_goal_task_id]["result"] = data.get("result", {})
                                task_queue[_goal_task_id]["completed_at"] = datetime.now().isoformat()
                                _stamp_problem_closure_to_task_queue(
                                    _goal_task_id,
                                    _goal_outcome,
                                )

                elif msg_type == "goal_execution_result":
                    # ── goal_execution_result compat-path handler ──────────────
                    # Android sends goal_execution_result (the canonical result type
                    # for goal_execution tasks) on both live connections AND via
                    # OfflineTaskQueue replay on reconnect.
                    #
                    # Before this fix there was NO handler for goal_execution_result
                    # on the compat path — every goal_execution_result fell through
                    # to the "unknown message type" branch, meaning goal execution
                    # outcomes were silently discarded.
                    #
                    # Idempotency, status mapping, truth chain, and completion
                    # linkage are all delegated to the unified result ingress so
                    # there is a single chain for all source channels.
                    _ger_task_id = (
                        data.get("task_id", "")
                        or (data.get("payload") or {}).get("task_id", "")
                        or data.get("goal_id", "")
                    )
                    if _ger_task_id:
                        # ── Status truth mapping ──────────────────────────────
                        _payload_sub = data.get("payload") or {}
                        _ger_raw_status = _payload_sub.get("status") or data.get("status", "")
                        _ger_mapped_status = _normalize_compat_status(_ger_raw_status)

                        # ── Unified result ingress (idempotency + truth chain +
                        #    completion linkage) ─────────────────────────────────
                        # Idempotency is entirely delegated to ingest_result so
                        # there is no double-check and no premature key recording.
                        _ger_was_dedup = False
                        _ger_outcome = None
                        try:
                            from core.unified_result_ingress import (
                                NormalizedResultEvent,
                                ResultSourceChannel,
                                ingest_result,
                            )

                            _ger_raw_epoch = (
                                data["continuity_epoch"] if "continuity_epoch" in data else data.get("session_epoch")
                            )
                            _ger_epoch_val: Optional[int] = int(_ger_raw_epoch) if _ger_raw_epoch is not None else None
                            _ger_event = NormalizedResultEvent(
                                task_id=_ger_task_id,
                                device_id=device_id,
                                raw_message_type="goal_execution_result",
                                normalized_result_kind="goal_execution_result",
                                normalized_status=_ger_mapped_status,
                                source_channel=ResultSourceChannel.COMPAT_WS,
                                payload=data,
                                trace_id=data.get("trace_id", ""),
                                raw_message=data,
                                session_epoch=_ger_epoch_val,
                            )
                            _ger_outcome = ingest_result(_ger_event)
                            _ger_was_dedup = _ger_outcome.was_deduplicated
                            if _ger_was_dedup:
                                logger.debug(
                                    "compat_ws: duplicate goal_execution_result suppressed " "task_id=%s device_id=%s",
                                    _ger_task_id,
                                    device_id,
                                )
                            elif not _ger_outcome.truth_chain_complete:
                                logger.debug(
                                    "compat_ws: goal_execution_result truth chain incomplete " "task_id=%s: %s",
                                    _ger_task_id,
                                    _ger_outcome.incomplete_reason,
                                )
                        except Exception as _ger_ingress_err:
                            logger.debug(
                                "compat_ws: goal_execution_result unified ingress skipped " "(non-fatal): %s",
                                _ger_ingress_err,
                            )

                        # Update task_queue only for first-seen results.
                        if not _ger_was_dedup:
                            logger.info(
                                "compat_ws: goal_execution_result task_id=%s status=%s→%s",
                                _ger_task_id,
                                _ger_raw_status,
                                _ger_mapped_status,
                            )
                            if _ger_task_id in task_queue:
                                task_queue[_ger_task_id]["status"] = _ger_mapped_status
                                task_queue[_ger_task_id]["result"] = _payload_sub.get("result") or data.get(
                                    "result", {}
                                )
                                task_queue[_ger_task_id]["completed_at"] = datetime.now().isoformat()
                                _stamp_problem_closure_to_task_queue(
                                    _ger_task_id,
                                    _ger_outcome,
                                )

                elif msg_type == "ocr_request":
                    image_b64 = data.get("image", "")
                    mode = data.get("mode", "full")
                    instruction = data.get("instruction", "")
                    # 最大允许图片大小 5MB（base64 编码后约 6.67MB）
                    MAX_IMAGE_SIZE = 5 * 1024 * 1024

                    try:
                        # 限制 base64 图片大小防止 OOM
                        if len(image_b64) > MAX_IMAGE_SIZE * 4 // 3:
                            raise ValueError(f"Image too large: exceeds {MAX_IMAGE_SIZE} bytes limit")
                        image_data = base64.b64decode(image_b64, validate=True)
                        if len(image_data) > MAX_IMAGE_SIZE:
                            raise ValueError(
                                f"Image too large: {len(image_data)} bytes exceeds {MAX_IMAGE_SIZE} bytes limit"
                            )
                        from core.vision_pipeline import get_vision_pipeline

                        # understand() 是协程:原先丢进线程池拿回来的是没 await 的协程对象,发不出去
                        result = await asyncio.wait_for(
                            get_vision_pipeline().understand(
                                image_base64=image_b64, mode=mode, task_context=instruction
                            ),
                            timeout=30.0,
                        )
                        await websocket.send_json(
                            {
                                "type": "ocr_result",
                                "request_id": data.get("request_id", ""),
                                "success": result.success,
                                "result": result.to_dict(),
                            }
                        )
                    except (ValueError, binascii.Error) as e:
                        await websocket.send_json(
                            {
                                "type": "ocr_result",
                                "request_id": data.get("request_id", ""),
                                "success": False,
                                "error": f"Invalid image data: {e}",
                            }
                        )
                    except asyncio.TimeoutError:
                        await websocket.send_json(
                            {
                                "type": "ocr_result",
                                "request_id": data.get("request_id", ""),
                                "success": False,
                                "error": "Image processing timed out after 30 seconds",
                            }
                        )
                    except Exception as e:
                        await websocket.send_json(
                            {
                                "type": "ocr_result",
                                "request_id": data.get("request_id", ""),
                                "success": False,
                                "error": str(e),
                            }
                        )

                elif msg_type == "chat":
                    try:
                        from core.conversation_mainline import window_conversation_id

                        runtime = _get_desktop_presence_runtime()
                        _context = _normalize_chat_context(data.get("context", []))

                        result = await runtime.handle_request(
                            message=data.get("message", ""),
                            source="chat",
                            device_id=device_id,
                            session_id=window_conversation_id(data.get("session_id") or ""),
                            user_id=data.get("user_id") or "default",
                            context=_context,
                            multimodal_context=data.get("multimodal_context"),
                            entry_mode=data.get("entry_mode", "local"),
                        )
                        await websocket.send_json(
                            {
                                "type": "chat_reply",
                                "request_id": data.get("request_id", ""),
                                "reply": result.get("response", result.get("reply", "")),
                                "mode": result.get("intent", "chat"),
                                "success": result.get("success", True),
                                "runtime_session_id": result.get("runtime_session_id"),
                                "problem_execution_spine": result.get("metadata", {}).get(
                                    "problem_execution_spine", {}
                                ),
                            }
                        )
                    except Exception as e:
                        await websocket.send_json(
                            {
                                "type": "chat_reply",
                                "request_id": data.get("request_id", ""),
                                "reply": f"处理消息时出错: {str(e)}",
                            }
                        )

                elif msg_type == "command_dispatch":
                    try:
                        from core.command_router import (
                            CommandMode,
                            CommandRequest,
                            get_command_router,
                        )

                        cmd_router = get_command_router()
                        cmd_req = CommandRequest(
                            source=f"ws:{device_id}",
                            targets=data.get("targets", []),
                            command=data.get("command", ""),
                            params=data.get("params", {}),
                            mode=CommandMode(data.get("mode", "sync")),
                            timeout=data.get("timeout", 30.0),
                            notify_ws=True,
                        )
                        result = await cmd_router.dispatch(cmd_req)
                        await websocket.send_json(
                            {
                                "type": "command_result",
                                "request_id": result.request_id,
                                "data": result.to_dict(),
                            }
                        )
                    except Exception as e:
                        await websocket.send_json(
                            {
                                "type": "command_error",
                                "request_id": data.get("request_id", ""),
                                "error": str(e),
                            }
                        )

                elif msg_type == "relay_request":
                    try:
                        from core.proxy_relay import get_proxy_relay

                        relay = get_proxy_relay()
                        relay.set_sender(connection_manager.send_to_device)
                        relay.set_online_getter(lambda: connection_manager.online_device_ids())
                        result = await relay.handle_relay_request_from_device(device_id, data)
                        await websocket.send_json(
                            {
                                "type": "relay_ack",
                                "relay_id": data.get("relay_id", ""),
                                **result.to_dict(),
                            }
                        )
                    except Exception as e:
                        await websocket.send_json(
                            {
                                "type": "relay_ack",
                                "relay_id": data.get("relay_id", ""),
                                "status": "failed",
                                "error": str(e),
                            }
                        )

                elif msg_type == "relay_reply":
                    try:
                        from core.proxy_relay import get_proxy_relay

                        relay = get_proxy_relay()
                        await relay.handle_relay_reply(
                            relay_id=data.get("relay_id", ""),
                            reply_payload=data.get("payload", {}),
                        )
                    except Exception as e:
                        logger.error(f"Relay reply handling failed: {e}")

                elif msg_type == "peer_announce":
                    try:
                        from core.mesh_coordinator import get_mesh_coordinator

                        mesh = get_mesh_coordinator()
                        peer = mesh.handle_peer_announce(device_id, data)
                        peer_list = mesh.build_peer_exchange(exclude_device=device_id)
                        await websocket.send_json(
                            {
                                "type": "peer_exchange",
                                "peers": peer_list,
                                "your_peer": peer.to_dict(),
                            }
                        )
                    except Exception as e:
                        logger.error(f"Peer announce handling failed: {e}")

                elif msg_type == "peer_exchange_request":
                    try:
                        from core.mesh_coordinator import get_mesh_coordinator

                        mesh = get_mesh_coordinator()
                        peer_list = mesh.build_peer_exchange(exclude_device=device_id)
                        await websocket.send_json(
                            {
                                "type": "peer_exchange",
                                "peers": peer_list,
                            }
                        )
                    except Exception as e:
                        logger.error(f"Peer exchange request failed: {e}")

                elif msg_type == "agent_deploy_ack":
                    manifest_id = data.get("manifest_id", "")
                    logger.info(f"Agent {manifest_id} 已被设备 {device_id} 接收")
                    await connection_manager.broadcast_status(
                        {
                            "type": "agent_deploy_ack",
                            "device_id": device_id,
                            "manifest_id": manifest_id,
                            "timestamp": datetime.now().isoformat(),
                        }
                    )

                elif msg_type == "agent_status":
                    await connection_manager.broadcast_status(
                        {
                            "type": "agent_status",
                            "device_id": device_id,
                            "manifest_id": data.get("manifest_id", ""),
                            "step": data.get("step", {}),
                            "timestamp": datetime.now().isoformat(),
                        }
                    )

                elif msg_type == "agent_result":
                    manifest_id = data.get("manifest_id", "")
                    logger.info(f"Agent {manifest_id} 在设备 {device_id} 执行完成")
                    await connection_manager.broadcast_status(
                        {
                            "type": "agent_result",
                            "device_id": device_id,
                            "manifest_id": manifest_id,
                            "result": data.get("result", {}),
                            "timestamp": datetime.now().isoformat(),
                        }
                    )

                elif msg_type == "ai_intent":
                    try:
                        from core.ai_intent import get_intent_parser

                        parser = get_intent_parser()
                        parsed = await parser.parse(data.get("text", ""))
                        await websocket.send_json(
                            {
                                "type": "ai_intent_result",
                                "request_id": data.get("request_id", ""),
                                **parsed.to_dict(),
                            }
                        )
                    except Exception as e:
                        await websocket.send_json(
                            {
                                "type": "ai_intent_error",
                                "request_id": data.get("request_id", ""),
                                "error": str(e),
                            }
                        )

                else:
                    logger.warning(f"未知消息类型: {msg_type} from {device_id}")
                    await websocket.send_json({"type": "error", "message": f"未知消息类型: {msg_type}"})

        except WebSocketDisconnect:
            connection_manager.disconnect_device(device_id)
            # SSOT: propagate offline state to UDM first
            try:
                from core.unified.device_manager import get_unified_device_manager as _get_udm

                _get_udm().patch_device(device_id, {"status": "offline"})
            except Exception as _udm_off_err:
                logger.debug("compat_ws: UDM offline patch failed for %s — %s", device_id, _udm_off_err)
            # COMPAT_MIRROR_WRITE: update compat cache AFTER UDM write (non-authoritative)
            if device_id in registered_devices:
                registered_devices[device_id]["status"] = "offline"  # COMPAT_MIRROR_WRITE
            await connection_manager.broadcast_status(
                {"type": "device_disconnected", "device_id": device_id, "timestamp": datetime.now().isoformat()}
            )
        except Exception as e:
            logger.error(f"WebSocket 错误 ({device_id}): {e}")
            connection_manager.disconnect_device(device_id)

    @app.websocket("/ws/status")
    async def status_websocket(websocket: WebSocket):
        """
        状态推送 WebSocket - 订阅系统状态变更
        """
        await connection_manager.subscribe_status(websocket)
        try:
            await websocket.send_json(
                build_status_frame(
                    "initial_status",
                    devices_online=len(connection_manager.online_device_ids()),
                    devices_registered=len(registered_devices),
                )
            )

            while True:
                raw = await websocket.receive_text()
                if raw == "ping":
                    await websocket.send_json(build_status_frame("pong"))
                else:
                    try:
                        msg = json.loads(raw)
                        msg_type = msg.get("type", "")

                        if msg_type == "subscribe_commands":
                            await websocket.send_json(build_status_frame("subscribed", channel="command_results"))

                        elif msg_type == "get_metrics":
                            from core.performance import PerformanceMonitor

                            perf = PerformanceMonitor.instance()
                            await websocket.send_json(build_status_frame("metrics", data=perf.get_dashboard()))

                        elif msg_type == "get_health":
                            from core.monitoring import get_monitoring_manager

                            mon = get_monitoring_manager()
                            await websocket.send_json(build_status_frame("health", data=mon.health.get_status()))

                    except (json.JSONDecodeError, ValueError):
                        pass

        except WebSocketDisconnect:
            connection_manager.unsubscribe_status(websocket)
        except Exception as exc:
            logger.debug("WebSocket status error: %s", exc)
            connection_manager.unsubscribe_status(websocket)

    # === Galaxy 桌面覆盖层 WebSocket ===
    _desktop_clients: set = set()
    _desktop_lock = asyncio.Lock()

    @app.websocket("/ws/desktop-presence")
    async def lumiv_desktop_ws(websocket: WebSocket):
        """Galaxy 桌面覆盖层 / 控制面板 — 三态流转事件通道。

        客户端在连接后即注册到 GalaxyPresenceBridge（单例），由桥在三态
        转换时统一广播 state_event。早期实现保留私有 _desktop_clients 集合
        且强制 register 握手，但桥从不向该集合推送、面板也不发握手，导致
        面板 10 秒超时被关、且永远收不到状态更新。这里改为直接注册到桥。
        """
        await websocket.accept()
        bridge = None
        try:
            from core.lumiv_websocket_bridge import GalaxyPresenceBridge

            bridge = GalaxyPresenceBridge.get_instance()
            # 注册即推送一次当前状态（register_client 内部会立即下发）。
            await bridge.register_client(websocket)
        except Exception as exc:  # noqa: BLE001 — 桥不可用时退化为本地集合
            logger.debug("presence bridge register failed: %s", exc)
            async with _desktop_lock:
                _desktop_clients.add(websocket)
        try:
            # register 握手现为可选；缺失不再关闭连接。仅处理保活与显式查询。
            while True:
                raw = await websocket.receive_text()
                if raw == "ping":
                    await websocket.send_json({"type": "pong"})
                    continue
                try:
                    msg = json.loads(raw)
                    if msg.get("type") == "register":
                        await websocket.send_json({"type": "registered", "accepted": True})
                    elif msg.get("type") == "get_state":
                        if bridge is not None:
                            await bridge._send_to(websocket)
                        else:
                            await websocket.send_json(
                                {
                                    "type": "state_event",
                                    "event_category": "ambient_tick",
                                    "payload": {
                                        "phase": "silent",
                                        "intent": 0.0,
                                        "speaking": False,
                                        "depth_factor": 0.05,
                                    },
                                }
                            )
                except (json.JSONDecodeError, ValueError):
                    pass
        except (WebSocketDisconnect, asyncio.TimeoutError):
            pass
        except Exception as exc:
            logger.debug("desktop-presence ws error: %s", exc)
        finally:
            if bridge is not None:
                try:
                    await bridge.unregister_client(websocket)
                except Exception:  # noqa: BLE001
                    pass
            async with _desktop_lock:
                _desktop_clients.discard(websocket)
