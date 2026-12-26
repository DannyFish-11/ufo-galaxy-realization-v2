"""
core/agent/capability_registry.py
====================================
PR-002 — Canonical In-Process Capability Catalog (SSOT)

**Canonical role**: ``CapabilityRegistry`` is the *authoritative in-process
inventory* of all capabilities available to the Galaxy system.  Every
capability — regardless of origin — must be registered here before it can
be consumed by ``OpenClawd`` or any other subsystem.

Architecture contract
---------------------
- **Writers / loaders** push entries in:
    - MCP tools     → ``mcp_loader`` calls ``inject_mcp_tool()`` after loading a server
    - Skills         → ``skill_loader`` calls ``inject_skill()`` after loading a skill
    - Node caps      → ``NodeFabricRegistry`` calls ``inject_item()`` after node sync
    - Device caps    → ``register_device()`` (UnifiedDeviceManager calls it)
    - CapabilityBus  → **bridged automatically** (CAPABILITY_BUS_CANONICAL_BRIDGE_ACTIVE)
    - CapabilityManager → **bridged automatically** (CAPABILITY_MANAGER_CANONICAL_BRIDGE_ACTIVE)
    - AutonomousCoder → registers directly via ``inject_item()`` (canonical path)
- **Consumers** (``OpenClawd``, projections, diagnostics) read through
  :class:`~core.unified.capability_resolver.CapabilityResolver`, which applies
  :class:`~core.unified.capability_contract.CapabilityContract` validation
  before returning entries.  Consumers **must not** bypass the resolver to
  hand-roll registry traversal.
- All entries are validated against
  :class:`~core.unified.capability_contract.CapabilityContract` at
  registration time.  Entries that fail validation are rejected and logged.

Sentinel: ``CAPABILITY_REGISTRY_IS_CANONICAL_TRUTH_SOURCE``
  Confirms this module is the single canonical truth source.  All compat
  bridges (CapabilityBus, CapabilityManager) converge here.

Public API
----------
    CapabilityRegistry.get_instance() -> CapabilityRegistry
    CapabilityRegistry.refresh()      — reload all capabilities from sources
    CapabilityRegistry.list_tools()   -> List[CapabilityItem]
    CapabilityRegistry.find(query)    -> List[CapabilityItem]
    CapabilityRegistry.get(name)      -> Optional[CapabilityItem]
    CapabilityRegistry.inject_mcp_tool(...)   — writer entry point (MCP)
    CapabilityRegistry.inject_skill(...)      — writer entry point (Skill)
    CapabilityRegistry.inject_item(item)      — writer entry point (Node/Gateway/compat)
    CapabilityRegistry.register(item)         — writer entry point (general)
    CapabilityRegistry.eject(name)            — removal entry point
    get_capability_registry()         -> CapabilityRegistry  (module-level helper)

Preferred consumer interface
-----------------------------
Use :func:`~core.unified.capability_resolver.get_capability_resolver` and
:meth:`~core.unified.capability_resolver.CapabilityResolver.collect_tool_schemas`
instead of accessing this registry directly from consumer code.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

_BACKGROUND_TASKS: set = set()  # 事件循环只弱引用任务,这里攥着免得半路被回收
logger = logging.getLogger("Galaxy.Agent.CapabilityRegistry")

# ---------------------------------------------------------------------------
# PR-C04: CapabilityRegistry → CapabilityAssimilationLayer integration sentinel
# ---------------------------------------------------------------------------
# When CAPABILITY_REGISTRY_ASSIMILATION_LAYER_INTEGRATION is present, every
# registration method (register / inject_mcp_tool / inject_skill / inject_item)
# also projects the entry into the CapabilityAssimilationLayer so that the
# capability graph, task graph, and network graph runtimes see the node.
# This closes the legacy bypass where entries were written to _items only.
CAPABILITY_REGISTRY_ASSIMILATION_LAYER_INTEGRATION: str = "CAPABILITY_REGISTRY_ASSIMILATION_LAYER_INTEGRATION_V1"

# ---------------------------------------------------------------------------
# Governance sentinel
# ---------------------------------------------------------------------------
# Presence of this sentinel confirms that CapabilityRegistry is the canonical
# in-process truth source for all capabilities.  All compat bridges
# (CapabilityBus, CapabilityManager) converge here.
CAPABILITY_REGISTRY_IS_CANONICAL_TRUTH_SOURCE = True

# ──────────────────────────────────────────────────────────────────────────────
# 数据模型
# ──────────────────────────────────────────────────────────────────────────────


#: 设备登记时能声明的自治能力(metadata 里的键) → 一句说明。
AUTONOMOUS_CAPABILITIES = {
    "goal_execution_enabled": "设备支持高层目标执行（自然语言→端侧自主规划执行）",
    "local_task_planning": "设备支持本地任务规划（无需服务端逐步指令）",
    "local_ui_reasoning": "设备支持本地 UI 语义理解与推理",
    "cross_device_coordination": "设备支持跨设备协同执行",
    "parallel_execution_enabled": "设备支持并行任务执行",
    "local_model_enabled": "设备搭载本地推理模型",
}


@dataclass
class CapabilityItem:
    """统一能力描述条目。"""

    name: str
    """能力标识符（唯一键）"""

    description: str
    """能力功能描述（供 LLM 工具选择）"""

    source: str
    """来源类型: mcp | skill | gateway | node"""

    source_id: str = ""
    """来源 ID（如 mcp server_id、skill_id、device_id）"""

    parameters: Dict[str, Any] = field(default_factory=dict)
    """参数 schema（JSON Schema 格式）"""

    available: bool = True
    """当前是否可用"""

    metadata: Dict[str, Any] = field(default_factory=dict)
    """附加元数据"""

    def to_tool_schema(self) -> Dict[str, Any]:
        """转换为 OpenAI function calling 格式的工具 schema。"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters
                or {
                    "type": "object",
                    "properties": {},
                },
            },
        }


# ──────────────────────────────────────────────────────────────────────────────
# 注册表主体
# ──────────────────────────────────────────────────────────────────────────────


class CapabilityRegistry:
    """统一能力注册表（进程级单例，线程安全）。"""

    _instance: Optional["CapabilityRegistry"] = None
    _lock: threading.Lock = threading.Lock()

    def __new__(cls) -> "CapabilityRegistry":
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def __init__(self) -> None:
        if self._initialized:
            return
        self._initialized = True
        self._items: Dict[str, CapabilityItem] = {}
        self._lock = threading.Lock()  # used by NodeFabricRegistry.expire_stale_capabilities
        self._refresh_lock: Optional[asyncio.Lock] = None  # created lazily in async context
        self._last_refresh: float = 0.0
        self._refresh_interval: float = 120.0  # 2 分钟自动刷新
        self._validation_errors: list = []  # schema 校验错误记录
        self._off: Set[str] = set()  # 人关掉的能力,重新加载来源也不会自己打开
        logger.info("CapabilityRegistry 已初始化")

    @classmethod
    def get_instance(cls) -> "CapabilityRegistry":
        return cls()

    # ──────────────────────────────────────────────────────────────────
    # 查询 API
    # ──────────────────────────────────────────────────────────────────

    def list_tools(self, source: Optional[str] = None) -> List[CapabilityItem]:
        """返回所有（或指定来源的）可用能力列表。"""
        items = [i for i in self._items.values() if i.available and i.name not in self._off]
        if source:
            items = [i for i in items if i.source == source]
        return items

    def list_items(self) -> List[CapabilityItem]:
        """登记过的全部条目,不可用的、关掉的也在内。"""
        return list(self._items.values())

    def get(self, name: str) -> Optional[CapabilityItem]:
        """根据名称获取能力条目。"""
        return self._items.get(name)

    def find(self, query: str) -> List[CapabilityItem]:
        """关键词搜索能力（名称 + 描述匹配）。"""
        q = query.lower()
        return [i for i in self.list_tools() if q in i.name.lower() or q in i.description.lower()]

    def set_enabled(self, name: str, on: bool) -> bool:
        """人开关一个能力:关掉后模型的工具表里就没有它。没登记过返回 False。"""
        if name not in self._items:
            return False
        (self._off.discard if on else self._off.add)(name)
        self._changed()
        return True

    def is_enabled(self, name: str) -> bool:
        return name not in self._off

    @staticmethod
    def _changed() -> None:
        """模型的工具表读 CapabilityResolver 的缓存;表一变就让它重读,不等缓存过期。"""
        from core.unified.capability_resolver import get_capability_resolver

        get_capability_resolver().invalidate_cache()

    # 这里曾有一个 ``find_by_system_integration_id(integration_id)`` —— 按
    # ``metadata["system_integration_id"]`` 做**反向**查找。
    #
    # 它唯一的消费方是 ``core/system_integration.py``,而那个模块已被主干的
    # PR #1564 删除。正向仍然活着(``core/unified/capability_contract.py`` 依旧
    # 写入并读取这个 metadata 键),缺的只是"拿 ID 反查条目"这一个动作 ——
    # 全仓零调用、零测试。
    #
    # 删而不是留:一个 O(n) 线性扫描的反查,真需要时五行就能写回来;留着则是一个
    # 没有调用方、因而也没有任何东西保证它还正确的公开 API。

    def register(self, item: Any) -> None:
        """手动注册一个能力条目或 canonical contract。"""
        try:
            from core.unified.capability_contract import CapabilityContract

            if isinstance(item, CapabilityContract):
                item = CapabilityItem(
                    name=item.name,
                    description=item.description,
                    source=item.source.value if hasattr(item.source, "value") else str(item.source),
                    source_id=item.source_id,
                    parameters=item.parameters,
                    available=item.available,
                    metadata={
                        **dict(item.metadata or {}),
                        "contract_version": item.version,
                        "contract_tags": list(item.tags or []),
                        "contract_created_at": item.created_at,
                    },
                )
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)
        self._normalize_capability_plane_metadata(item)
        self._annotate_unified_capability_plane(item, mutation_source="capability_registry.register")
        if not self._validate_via_contract(item):
            return
        self._items[item.name] = item
        self._changed()
        # PR-C04: project into CapabilityAssimilationLayer so the capability
        # graph, task graph, and network graph see this entry.
        self._assimilate_to_capability_layer(item)
        logger.debug("能力已注册: %s (%s)", item.name, item.source)

    @staticmethod
    def _normalize_capability_plane_metadata(item: CapabilityItem) -> None:
        """Normalize item metadata into canonical capability-plane provider model."""
        try:
            from core.unified.capability_contract import normalize_capability_provider_metadata

            item.metadata = normalize_capability_provider_metadata(
                name=item.name,
                source=item.source,
                source_id=item.source_id,
                metadata=item.metadata or {},
            )
        except Exception as exc:
            logger.debug(
                "capability provider metadata normalization skipped for '%s': %s",
                getattr(item, "name", "?"),
                exc,
            )

    @staticmethod
    def _annotate_unified_capability_plane(
        item: CapabilityItem,
        *,
        mutation_source: str,
    ) -> None:
        """Attach unified-plane lifecycle/runtime metadata to *item*."""
        metadata = dict(item.metadata or {})
        plane = dict(metadata.get("capability_plane") or {})
        runtime_state = dict(metadata.get("runtime_state") or {})
        record_version = int(plane.get("record_version", 0) or 0) + 1
        runtime_state.setdefault(
            "availability",
            "available" if item.available else "unknown",
        )
        runtime_state.setdefault("device_bindings", [])
        runtime_state.setdefault("preferred_device_ids", [])
        runtime_state.setdefault("constraint_flags", {})
        runtime_state.setdefault("reliability_flags", {})
        runtime_state.setdefault("metadata", {})
        runtime_state["last_updated"] = time.time()
        metadata["capability_id"] = item.name
        metadata["authority_lineage"] = [
            "capability_registry",
            "capability_authority",
            "capability_resolver",
        ]
        metadata["capability_plane"] = {
            "authority": "UNIFIED_CAPABILITY_PLANE_AUTHORITY::CapabilityRegistry",
            "record_version": record_version,
            "lifecycle_event": plane.get("lifecycle_event") or "capability_registered",
            "mutation_source": plane.get("mutation_source") or metadata.get("mutation_source") or mutation_source,
            "publication_source": plane.get("publication_source") or item.source_id or item.source,
            "last_updated": runtime_state["last_updated"],
            "authority_lineage": list(metadata["authority_lineage"]),
        }
        try:
            from core.peripheral_capability_boundary import build_capability_registry_ingress_contract

            metadata.setdefault(
                "ingress_boundary_contract",
                build_capability_registry_ingress_contract(),
            )
        except ImportError as exc:
            logger.debug("ingress boundary contract annotation skipped for '%s': %s", item.name, exc)
        metadata["runtime_state"] = runtime_state
        item.metadata = metadata
        item.available = runtime_state.get("availability") in {"available", "degraded"}

    # ── PR-C04: AssimilationLayer projection helper ────────────────────────

    @staticmethod
    def _assimilate_to_capability_layer(item: CapabilityItem) -> None:
        """Project a registered CapabilityItem into the CapabilityAssimilationLayer.

        This is a best-effort, fire-and-forget projection.  Failure is logged at
        DEBUG and never raises — registration into CapabilityRegistry must succeed
        even if the assimilation layer is unavailable.

        The mapping from CapabilityItem.source → assimilation type:
            - "gateway" / "autonomous" → assimilate_device()
            - "mcp"                  → assimilate_mcp_provider()
            - "skill"                → assimilate_skill()
            - "node" / other         → generic record
        """
        try:
            from core.capability_assimilation import (
                NodeParticipantKind,
                assimilate_device,
                assimilate_mcp_provider,
                assimilate_skill,
                get_capability_assimilation_layer,
            )

            source = getattr(item, "source", "") or "unknown"
            name = getattr(item, "name", "") or ""
            source_id = getattr(item, "source_id", "") or name

            if source in ("gateway", "autonomous", "device"):
                # Map device-type sources → assimilate_device
                # 一台设备在图里是一个点:每写一条都带上它全部的动作,否则后写的把先写的盖掉
                caps = self.device_actions(source_id)
                meta = dict(getattr(item, "metadata", {}) or {})
                meta.setdefault("capability_registry_source", source)
                meta.setdefault("capability_registry_name", name)
                # Extract embedded device_capabilities from metadata if caps empty
                embedded_caps = meta.get("device_capabilities", []) or []
                final_caps = caps or embedded_caps
                assimilate_device(
                    device_id=source_id or name,
                    capabilities=final_caps,
                    tags=[source],
                    metadata=meta,
                )
                logger.debug(
                    "PR-C04: assimilated device via register path: source=%s name=%s",
                    source,
                    name,
                )

            elif source == "mcp":
                # Map MCP sources → assimilate_mcp_provider
                server_id = source_id or name
                tool_name = name.split("__")[-1] if "__" in name else name
                assimilate_mcp_provider(
                    provider_id=server_id,
                    tools=[tool_name],
                    tags=["mcp"],
                    metadata={
                        "capability_registry_name": name,
                        "capability_registry_source": source,
                    },
                )
                logger.debug(
                    "PR-C04: assimilated MCP provider via inject_mcp_tool path: %s",
                    name,
                )

            elif source == "skill":
                # Map Skill sources → assimilate_skill
                skill_id = source_id or name
                assimilate_skill(
                    skill_id=skill_id,
                    capabilities=[name],
                    tags=["skill"],
                    metadata={
                        "capability_registry_name": name,
                        "capability_registry_source": source,
                    },
                )
                logger.debug(
                    "PR-C04: assimilated skill via inject_skill path: %s",
                    name,
                )

            else:
                # Generic node path — fall back to direct assimilate() call
                layer = get_capability_assimilation_layer()
                layer.assimilate(
                    node_id=source_id or name,
                    capabilities=[name],
                    participant_kind=NodeParticipantKind.CAPABILITY_PROVIDER,
                    tags=[source],
                    metadata={
                        "capability_registry_source": source,
                        "capability_registry_name": name,
                    },
                )
                logger.debug(
                    "PR-C04: assimilated generic provider via register path: source=%s name=%s",
                    source,
                    name,
                )

        except Exception as exc:
            logger.debug(
                "PR-C04: CapabilityAssimilationLayer projection skipped for '%s': %s",
                getattr(item, "name", "?"),
                exc,
            )

    def _validate_via_contract(self, item: CapabilityItem) -> bool:
        """PR-2: 通过统一能力合同校验 CapabilityItem。

        Uses :func:`~core.unified.capability_contract.validate_capability_contract`
        so that the unified schema rules are enforced at registration time.

        Returns:
            True  — 校验通过
            False — 校验失败（已记录错误，调用方应跳过注入）
        """
        try:
            from core.unified.capability_contract import (
                CapabilityContract,
                CapabilitySource,
                validate_capability_contract,
            )

            src_val = getattr(item, "source", "unknown") or "unknown"
            try:
                src = CapabilitySource(src_val)
            except ValueError:
                src = CapabilitySource.UNKNOWN
            contract = CapabilityContract(
                name=item.name,
                description=item.description,
                source=src,
                source_id=item.source_id,
                parameters=item.parameters or {},
                available=item.available,
                metadata=item.metadata or {},
            )
            validate_capability_contract(contract)
            return True
        except Exception as exc:
            logger.debug("Fallback triggered: %s", exc)
            violations = getattr(exc, "violations", [str(exc)])
            msg = f"capability_contract validation failed for '{item.name}': {violations}"
            logger.warning(msg)
            self._validation_errors.append(
                {
                    "source": getattr(item, "source", "?"),
                    "id": item.name,
                    "error": msg,
                    "violations": violations,
                }
            )
            return False

    def to_tool_schemas(self) -> List[Dict[str, Any]]:
        """返回所有可用能力的 OpenAI function calling 格式 schema 列表。"""
        return [item.to_tool_schema() for item in self.list_tools()]

    def stats(self) -> Dict[str, Any]:
        """返回注册表统计信息（含校验错误，可观测能力总线状态）。"""
        total = len(self._items)
        available = sum(1 for i in self._items.values() if i.available)
        by_source: Dict[str, int] = {}
        for i in self._items.values():
            by_source[i.source] = by_source.get(i.source, 0) + 1
        return {
            "total": total,
            "available": available,
            "by_source": by_source,
            "last_refresh": self._last_refresh,
            "validation_errors": list(self._validation_errors),
        }

    # ──────────────────────────────────────────────────────────────────
    # 快速注入 API（跳过全量刷新，供 mcp_loader / skill_loader 在加载后调用）
    # ──────────────────────────────────────────────────────────────────

    def _validate_parameters_schema(
        self,
        parameters: Any,
        source: str,
        entity_id: str,
    ) -> bool:
        """校验 parameters 必须为 dict（JSON Schema 格式）。

        Returns:
            True  — 校验通过
            False — 校验失败（已记录错误，调用方应跳过注入）
        """
        if parameters is not None and not isinstance(parameters, dict):
            msg = f"{source} {entity_id}: parameters schema 必须为 dict，跳过注入"
            logger.warning(msg)
            self._validation_errors.append({"source": source, "id": entity_id, "error": msg})
            return False
        return True

    def inject_mcp_tool(
        self,
        server_id: str,
        tool_name: str,
        description: str,
        parameters: Dict[str, Any],
        server_name: str = "",
    ) -> None:
        """将单个 MCP 工具直接注入能力总线（unified contract 校验 → 不通过则记录错误并跳过）。"""
        if not tool_name:
            return
        if not self._validate_parameters_schema(parameters, "mcp", f"{server_id}/{tool_name}"):
            return
        key = f"mcp__{server_id}__{tool_name}"
        item = CapabilityItem(
            name=key,
            description=f"[MCP:{server_name or server_id}] {description}",
            source="mcp",
            source_id=server_id,
            parameters=parameters or {},
            available=True,
        )
        self._normalize_capability_plane_metadata(item)
        self._annotate_unified_capability_plane(item, mutation_source="capability_registry.inject_mcp_tool")
        if not self._validate_via_contract(item):
            return
        self._items[key] = item
        self._changed()
        # PR-C04: project MCP tool into CapabilityAssimilationLayer
        self._assimilate_to_capability_layer(item)
        logger.debug("MCP 工具已注入能力总线: %s", key)

    def inject_skill(
        self,
        skill_id: str,
        skill_name: str,
        description: str,
        parameters: Dict[str, Any],
    ) -> None:
        """将单个 Skill 直接注入能力总线（unified contract 校验 → 不通过则记录错误并跳过）。"""
        if not skill_id:
            return
        if not self._validate_parameters_schema(parameters, "skill", skill_id):
            return
        key = f"skill__{skill_id}"
        item = CapabilityItem(
            name=key,
            description=f"[Skill] {description or skill_name}",
            source="skill",
            source_id=skill_id,
            parameters=parameters or {},
            available=True,
        )
        self._normalize_capability_plane_metadata(item)
        self._annotate_unified_capability_plane(item, mutation_source="capability_registry.inject_skill")
        if not self._validate_via_contract(item):
            return
        self._items[key] = item
        self._changed()
        # PR-C04: project Skill into CapabilityAssimilationLayer
        self._assimilate_to_capability_layer(item)
        logger.debug("Skill 已注入能力总线: %s", key)

    def eject(self, name: str) -> None:
        """从能力总线移除一个条目（用于 MCP/Skill 卸载时清理）。"""
        removed = self._items.pop(name, None)
        if removed:
            self._changed()
            logger.debug("能力已从总线移除: %s", name)

    def eject_device(self, device_id: str) -> None:
        """设备注销:它带来的能力全部拿掉(自己声明的、网关上报的、自治的)。"""
        for item in self.list_items():
            if item.source_id == device_id and item.source in ("device", "gateway", "autonomous"):
                self.eject(item.name)

    def inject_item(self, item: CapabilityItem) -> None:
        """
        直接注入任意 CapabilityItem（Block-6：Node Fabric 能力同步入口）。

        与 inject_mcp_tool / inject_skill 不同，本方法接受已构造好的
        CapabilityItem，适用于 NodeFabricRegistry → CapabilityRegistry 同步。

        通过 unified contract 校验后写入；校验失败则记录错误并跳过。
        """
        if not item.name:
            return
        self._normalize_capability_plane_metadata(item)
        self._annotate_unified_capability_plane(item, mutation_source="capability_registry.inject_item")
        if not self._validate_via_contract(item):
            return
        self._items[item.name] = item
        self._changed()
        # PR-C04: project injected item into CapabilityAssimilationLayer
        self._assimilate_to_capability_layer(item)
        logger.debug("CapabilityItem injected: %s (source=%s)", item.name, item.source)

    # ──────────────────────────────────────────────────────────────────
    # 刷新逻辑
    # ──────────────────────────────────────────────────────────────────

    async def refresh(self, force: bool = False) -> None:
        """从所有来源重新加载能力列表（带间隔保护）。"""
        force = await self._pick_up_what_was_added() or force
        now = time.monotonic()
        if not force and (now - self._last_refresh) < self._refresh_interval:
            return

        # 惰性创建 asyncio.Lock（确保在事件循环中创建）
        if self._refresh_lock is None:
            self._refresh_lock = asyncio.Lock()

        async with self._refresh_lock:
            # 双重检查（重新获取当前时间）
            now = time.monotonic()
            if not force and (now - self._last_refresh) < self._refresh_interval:
                return

            logger.info("CapabilityRegistry: 开始刷新能力列表 …")
            new_items: Dict[str, CapabilityItem] = {}

            await asyncio.gather(
                self._load_mcp(new_items),
                self._load_skills(new_items),
                self._load_devices(new_items),
                return_exceptions=True,
            )

            # Converge all source loaders (MCP/Skill/Gateway/Autonomous) through one
            # canonical capability-plane publication normalization step.
            for item in new_items.values():
                self._normalize_capability_plane_metadata(item)

            # 不能整份替换:refresh() 只重载 mcp / skill / gateway / autonomous 四个
            # 源,而节点能力是 NodeFabricRegistry 在节点同步后走 inject_item() 写进来的
            # (见本模块顶部说明第 16 行),四个 loader 一个都不会重新产出它们。此前
            # 直接 self._items = new_items,于是每刷新一次就把所有 inject_item() 注册
            # 过的能力(节点能力、以及桌面运行时等同样走注入口的能力)悄悄抹掉 ——
            # 不报错、不告警,只是能力表凭空少一批。
            #
            # 语义:loader 重新产出的名字以本次刷新为准(覆盖旧值);loader 没产出的
            # 名字保留原有条目(它们本来就不归 loader 管)。
            _preserved = {name: item for name, item in self._items.items() if name not in new_items}
            if _preserved:
                logger.debug("CapabilityRegistry: 刷新保留 %d 项非 loader 来源能力(如节点注入)", len(_preserved))
            new_items.update(_preserved)
            self._items = new_items
            self._last_refresh = time.monotonic()
            self._changed()
            logger.info(
                "CapabilityRegistry: 刷新完成，共 %d 项能力 (mcp=%d skill=%d gateway=%d autonomous=%d)",
                len(new_items),
                sum(1 for i in new_items.values() if i.source == "mcp"),
                sum(1 for i in new_items.values() if i.source == "skill"),
                sum(1 for i in new_items.values() if i.source == "gateway"),
                sum(1 for i in new_items.values() if i.source == "autonomous"),
            )

    # ──────────────────────────────────────────────────────────────────
    # 分源加载
    # ──────────────────────────────────────────────────────────────────

    async def _pick_up_what_was_added(self) -> bool:
        """人往数据目录里新放的技能 / MCP 服务器,下一句话就能用,不用重启。没动过时只是看几个文件的改动时刻。"""
        try:
            from core.mcp_loader import mcp_loader
            from core.skill_md_loader import skill_md_loader

            # MCP 服务器起一个要几秒(npx 第一次还要下载),放后台;起来后它自己登记进能力表
            task = asyncio.get_running_loop().create_task(mcp_loader.sync_user_config())
            _BACKGROUND_TASKS.add(task)
            task.add_done_callback(_BACKGROUND_TASKS.discard)
            return bool(await skill_md_loader.discover())
        except Exception as exc:  # noqa: BLE001
            logger.warning("看有没有新加的技能 / MCP 时出错: %s", exc)
            return False

    async def _load_mcp(self, target: Dict[str, CapabilityItem]) -> None:
        """从 MCPLoader 加载工具列表。"""
        try:
            from core.mcp_loader import MCPLoader, MCPServerStatus

            loader = MCPLoader.get_instance()
            # 直接访问 servers 字典（MCPServerInstance 对象）
            servers: Dict = getattr(loader, "servers", {})

            if not servers:
                return

            for server_id, server in servers.items():
                # 只加载运行中的服务器
                if getattr(server, "status", None) != MCPServerStatus.RUNNING:
                    continue
                server_name = getattr(server, "name", server_id)
                tools = getattr(server, "tools", []) or []
                for tool in tools:
                    tool_name = getattr(tool, "name", "")
                    tool_desc = getattr(tool, "description", "")
                    if not tool_name:
                        continue
                    key = f"mcp__{server_id}__{tool_name}"
                    # MCPTool 使用 inputSchema（不是 input_schema）
                    params = getattr(tool, "inputSchema", {}) or {}
                    target[key] = CapabilityItem(
                        name=key,
                        description=f"[MCP:{server_name}] {tool_desc}",
                        source="mcp",
                        source_id=server_id,
                        parameters=params,
                        available=True,
                    )
            logger.debug("MCP 能力加载: %d 项", sum(1 for i in target.values() if i.source == "mcp"))
        except Exception as exc:
            logger.warning("MCP 能力加载失败: %s", exc)

    async def _load_skills(self, target: Dict[str, CapabilityItem]) -> None:
        """从 SkillLoader 加载技能列表。"""
        try:
            from core.skill_loader import SkillLoader, SkillStatus

            loader = SkillLoader.get_instance()
            # 直接访问 skills 字典（SkillInstance 对象）
            skills: Dict = getattr(loader, "skills", {})

            for skill_id, skill in skills.items():
                # ERROR 状态的技能（schema 校验失败 / handler 缺失）不注入
                if getattr(skill, "status", None) == SkillStatus.ERROR:
                    logger.debug("Skill %s 状态为 ERROR，跳过注入能力总线", skill_id)
                    continue
                key = f"skill__{skill_id}"
                # 通过 to_mcp_tool_schema 获取标准 JSON Schema
                mcp_schema = loader.to_mcp_tool_schema(skill_id)
                params = mcp_schema.get("inputSchema", {}) if mcp_schema else {}
                skill_desc = getattr(skill, "description", "") or ""
                skill_name = getattr(skill, "name", skill_id) or skill_id
                target[key] = CapabilityItem(
                    name=key,
                    description=f"[Skill] {skill_desc or skill_name}",
                    source="skill",
                    source_id=skill_id,
                    parameters=params,
                    available=True,
                )
            # SKILL.md 的技能:一句介绍进工具表,全文等模型要用时再给
            from core.skill_md_loader import skill_md_loader

            for skill_id, skill in skill_md_loader.skills.items():
                target[f"skill__{skill_id}"] = CapabilityItem(
                    name=f"skill__{skill_id}",
                    description=f"[Skill] {skill.description or skill.name}",
                    source="skill",
                    source_id=skill_id,
                    parameters={"type": "object", "properties": {}},
                    available=True,
                )
            logger.debug("Skill 能力加载: %d 项", sum(1 for i in target.values() if i.source == "skill"))
        except Exception as exc:
            logger.warning("Skill 能力加载失败: %s", exc)

    def register_device(self, device: Any) -> int:
        """一台设备能做的事进表;返回条数。表里已经是这样的不重写。"""
        items = self._device_items(device)
        now = {i.name for i in items}
        for old in self.list_items():
            if old.source_id == device.device_id and old.source in ("gateway", "autonomous") and old.name not in now:
                self.eject(old.name)
        for item in items:
            old = self._items.get(item.name)
            if old is None or old.description != item.description:
                self.register(item)
        return len(items)

    def device_items(self, device_id: str) -> List[CapabilityItem]:
        """这台设备现在在表里的动作。"""
        prefix = f"device__{device_id}__"
        return [i for i in self.list_items() if i.name.startswith(prefix)]

    def device_actions(self, device_id: str) -> List[str]:
        """这台设备能做的事:表里的动作 + 登记时说的能力(粗的,如 camera;派活时按它挑设备)。"""
        from core.unified.device_manager import get_unified_device_manager

        device = get_unified_device_manager().get_device(device_id)
        said = [str(c).strip() for c in (device.capabilities if device else None) or []]
        prefix = len(f"device__{device_id}__")
        return list(dict.fromkeys([*(i.name[prefix:] for i in self.device_items(device_id)), *filter(None, said)]))

    def _device_items(self, device: Any) -> List[CapabilityItem]:
        """设备登记时说的能力 + 自治能力(metadata 里声明的)。

        设备后来自己报过动作单的(capability_report),以那份为准:登记时的粗略能力不再往里添 ——
        人在手机上收回的动作,不能下一轮对话又冒出来。
        """
        did = device.device_id
        info = {"device_name": device.device_name or did, "device_type": str(device.device_type)}
        reported = [i for i in self.device_items(did) if (i.metadata or {}).get("exec_mode")]
        caps = [c if isinstance(c, str) else str((c or {}).get("name") or "") for c in device.capabilities or []]
        items = reported or [
            CapabilityItem(
                name=f"device__{did}__{cap}",
                description=f"[Gateway:{info['device_name']}] 设备能力: {cap}",
                source="gateway",
                source_id=did,
                available=True,
                metadata=dict(info),
            )
            for cap in dict.fromkeys(c.strip() for c in caps)
            if cap
        ]
        meta = device.metadata or {}
        return items + [
            CapabilityItem(
                name=f"autonomous__{did}__{key}",
                description=f"[Autonomous:{info['device_name']}] {said}",
                source="autonomous",
                source_id=did,
                available=True,
                metadata={"device_id": did, **info, "capability_key": key},
            )
            for key, said in AUTONOMOUS_CAPABILITIES.items()
            if meta.get(key)
        ]

    async def _load_devices(self, target: Dict[str, CapabilityItem]) -> None:
        """设备名册(UnifiedDeviceManager)里的每一台;表里已有的原样留着(带着在线状态和设备给的说明)。"""
        try:
            from core.unified.device_manager import get_unified_device_manager

            for device in get_unified_device_manager().list_devices():
                for item in self._device_items(device):
                    target[item.name] = self._items.get(item.name) or item
        except Exception as exc:
            logger.warning("设备能力加载失败: %s", exc)


# ──────────────────────────────────────────────────────────────────────────────
# 模块级便捷函数
# ──────────────────────────────────────────────────────────────────────────────


def get_capability_registry() -> CapabilityRegistry:
    """返回全局 CapabilityRegistry 单例。"""
    return CapabilityRegistry.get_instance()
