"""
core/nodes/node_fabric_registry.py
=====================================
Galaxy Node Fabric Registry — Block-6 / PR-6

单一注册表统一管理 100+ 节点的生命周期、健康状态、依赖关系和可发现性。

设计原则：
  - 纯内存，线程安全，进程级单例
  - 节点注册/注销/心跳/状态更新
  - 依赖声明与依赖图查询
  - 健康评分（基于心跳 + 错误率）
  - 节点能力声明 → 同步到 CapabilityRegistry
  - 可发现：按类型 / 能力 / 健康状态查询

与 SSOT（UnifiedDeviceManager）的关系：
  NodeFabricRegistry 管理"计算/服务节点"（worker / service / agent 节点），
  UnifiedDeviceManager 管理"物理/虚拟设备"（手机、平板、电脑等终端设备）。
  两者相互补充，不重叠。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Set

from core.data_paths import data_path
from core.persist_batch import PersistBatcher
from core.runtime_truth_governance import (
    RECOVERY_STATUS_LIVE,
    RECOVERY_STATUS_RECOVERED_UNREVALIDATED,
    RECOVERY_STATUS_REVALIDATED,
    TRUTH_GRADE_DURABLE,
    TRUTH_GRADE_RECOVERABLE,
    TRUTH_GRADE_REVALIDATED,
    TRUTH_GRADE_RUNTIME_ONLY,
    build_truth_governance,
    load_json_payload,
    write_json_atomically,
)

logger = logging.getLogger("Galaxy.Nodes.NodeFabricRegistry")

# ─────────────────────────────────────────────────────────────────────────────
# 枚举 / 常量
# ─────────────────────────────────────────────────────────────────────────────

_DEFAULT_HEARTBEAT_TTL: float = 60.0  # 节点心跳超时（秒）
_DEFAULT_STALE_CAP_TTL: float = 300.0  # 能力条目过期（秒）；0 = 永不过期
_NODE_FABRIC_STATE_PATH_ENV: str = "GALAXY_NODE_FABRIC_REGISTRY_STATE_PATH"
_DEFAULT_NODE_FABRIC_STATE_PATH: str = os.getenv(
    _NODE_FABRIC_STATE_PATH_ENV, data_path("runtime", "node_fabric_registry_state.json")
)


class NodeStatus(str, Enum):
    """节点运行状态。"""

    STARTING = "starting"
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"
    OFFLINE = "offline"
    DRAINING = "draining"


class NodeRole(str, Enum):
    """节点角色分类。"""

    WORKER = "worker"  # 通用工作节点
    AGENT = "agent"  # Agent 推理节点
    GATEWAY = "gateway"  # 网关节点
    SCHEDULER = "scheduler"  # 调度节点
    STORAGE = "storage"  # 存储/向量节点
    TOOL = "tool"  # MCP/Tool 服务节点
    MONITOR = "monitor"  # 监控/告警节点
    CUSTOM = "custom"  # 自定义角色


class NodeArchitecturalClass(str, Enum):
    """Node architectural classification for the OpenClawd capability architecture.

    Every registered node must carry one of these classes so that the fabric
    registry—and downstream consumers such as OpenClawd—can determine how to
    treat the node without inspecting its name or role heuristically.

    ``CAPABILITY_NODE``
        Healthy nodes that expose callable capabilities/actions to OpenClawd.
        These are the *only* nodes whose capabilities are surfaced into the
        CapabilityRegistry (capability bus).  They are represented as
        ``node__<node_id>__<action>`` entries and serve OpenClawd directly.

    ``SERVICE_NODE``
        Specialised backend providers (e.g. OCR, vision, knowledge retrieval,
        embedding engines).  They may be invoked through internal service
        adapters but must **not** be treated as capability sources or
        orchestration authorities.  New code should access them through an
        explicit service/provider interface, not via direct node imports.

    ``LEGACY_ORCHESTRATOR_NODE``
        Historical multi-node orchestrator entrypoints that previously acted
        as parallel system brains (e.g. Node_110, Node_81, Node_50).
        These are explicitly demoted: they must not be primary entry surfaces,
        and their orchestration paths are guarded by
        ``core.orchestration_authority.legacy_paths``.  Kept for thin-wrapper
        compatibility only; no new work should depend on them.

    ``EXPERIMENTAL_NODE``
        In-development or prototype nodes not yet promoted to a stable class.
        These are excluded from capability sync until explicitly promoted.

    ``ARCHIVED_NODE``
        Nodes that are kept for historical reference only and should never be
        invoked in a live system.  Capability sync is always skipped.
    """

    CAPABILITY_NODE = "capability_node"
    SERVICE_NODE = "service_node"
    LEGACY_ORCHESTRATOR_NODE = "legacy_orchestrator_node"
    EXPERIMENTAL_NODE = "experimental_node"
    ARCHIVED_NODE = "archived_node"


#: Set of architectural classes whose capabilities are eligible for injection
#: into the CapabilityRegistry (OpenClawd capability bus).
#: Only CAPABILITY_NODE nodes are surfaced as capabilities.
#: Public alias: ``CAPABILITY_SYNC_ELIGIBLE`` (preferred for external consumers).
CAPABILITY_SYNC_ELIGIBLE: frozenset = frozenset(
    {
        NodeArchitecturalClass.CAPABILITY_NODE,
    }
)

# Backward-compatible private alias (retained for code that already imports it).
_CAPABILITY_SYNC_ELIGIBLE: frozenset = CAPABILITY_SYNC_ELIGIBLE


# ─────────────────────────────────────────────────────────────────────────────
# 数据模型
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class NodeCapability:
    """节点声明的单项能力。"""

    name: str
    """能力标识符（如 "llm_inference"、"vision"、"tool_execution"）"""

    description: str = ""
    """能力功能描述"""

    parameters: Dict[str, Any] = field(default_factory=dict)
    """JSON Schema 参数声明（可选）"""

    registered_at: float = field(default_factory=time.monotonic)
    """注册时间戳（monotonic）"""


@dataclass
class NodeInfo:
    """节点注册信息（主记录）。"""

    node_id: str
    """唯一节点 ID（建议格式：<role>-<hostname>-<port> 或 UUID）"""

    role: NodeRole = NodeRole.WORKER
    """节点角色"""

    architectural_class: NodeArchitecturalClass = NodeArchitecturalClass.CAPABILITY_NODE
    """Architectural classification of this node.

    Determines how OpenClawd and the capability bus treat the node:
    - CAPABILITY_NODE: capabilities surfaced to OpenClawd via CapabilityRegistry.
    - SERVICE_NODE: backend-only; not exposed as capabilities.
    - LEGACY_ORCHESTRATOR_NODE: demoted; not exposed as capabilities; guarded.
    - EXPERIMENTAL_NODE / ARCHIVED_NODE: excluded from capability sync.

    Contributors: set this field explicitly when registering a node so that
    its architectural role is unambiguous.  Use CAPABILITY_NODE only if the
    node genuinely exposes actions for OpenClawd to invoke.
    """

    host: str = "localhost"
    """节点主机地址"""

    port: int = 0
    """节点监听端口（0 = 未知）"""

    status: NodeStatus = NodeStatus.STARTING
    """当前运行状态"""

    capabilities: List[NodeCapability] = field(default_factory=list)
    """节点声明的能力列表"""

    dependencies: List[str] = field(default_factory=list)
    """依赖的其他节点 ID 列表"""

    metadata: Dict[str, Any] = field(default_factory=dict)
    """附加元数据（版本、标签等）"""

    activation_policy: Optional[str] = None
    """Node activation policy kind (PR-15 node track).

    When set, this field carries the
    :class:`~core.node_activation_context.NodeActivationPolicyKind` value
    (as a string) for this node.  Valid values: ``"always_active"``,
    ``"topology_conditional"``, ``"demand_activated"``, ``"dormant"``.

    When ``None`` (the default), the activation-context layer defaults to
    ``ALWAYS_ACTIVE`` — the node is unconditionally ready for canonical
    invocation subject to governance eligibility.

    This field is evaluated by
    :func:`~core.node_activation_context.evaluate_node_activation_context`
    inside :func:`~core.node_invocation_governance.evaluate_invocation_governance`.
    It does NOT affect governance eligibility rules (lifecycle/health/class).
    """

    # 运行时字段（不由注册者填写）
    registered_at: float = field(default_factory=time.monotonic)
    last_heartbeat: float = field(default_factory=time.monotonic)
    error_count: int = 0
    heartbeat_count: int = 0
    runtime_host: str = "v2_control_plane"
    session_owner: str = ""
    execution_owner: str = ""
    participant_id: str = ""
    device_id: str = ""

    # ──────────────────────────────────────────────
    # 计算属性
    # ──────────────────────────────────────────────

    def heartbeat_age_secs(self) -> float:
        """距上次心跳的秒数。"""
        return time.monotonic() - self.last_heartbeat

    def health_score(self, heartbeat_ttl: float = _DEFAULT_HEARTBEAT_TTL) -> float:
        """
        健康评分 [0.0, 1.0]。

        算法：
          base = 1.0
          - 心跳超时 → 0.0
          - error_count 扣分：每 error 扣 0.05，最多扣到 0.5
        """
        if self.heartbeat_age_secs() > heartbeat_ttl:
            return 0.0
        error_penalty = min(self.error_count * 0.05, 0.5)
        return max(0.0, 1.0 - error_penalty)

    def is_healthy(self, heartbeat_ttl: float = _DEFAULT_HEARTBEAT_TTL) -> bool:
        return self.health_score(heartbeat_ttl) >= 0.5

    def capability_names(self) -> List[str]:
        return [c.name for c in self.capabilities]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "node_id": self.node_id,
            "role": self.role.value if isinstance(self.role, NodeRole) else self.role,
            "architectural_class": (
                self.architectural_class.value
                if isinstance(self.architectural_class, NodeArchitecturalClass)
                else self.architectural_class
            ),
            "host": self.host,
            "port": self.port,
            "status": self.status.value if isinstance(self.status, NodeStatus) else self.status,
            "capabilities": [c.name for c in self.capabilities],
            "dependencies": list(self.dependencies),
            "metadata": dict(self.metadata),
            "runtime_host": self.runtime_host,
            "session_owner": self.session_owner,
            "execution_owner": self.execution_owner,
            "participant_id": self.participant_id,
            "device_id": self.device_id,
            "activation_policy": self.activation_policy,
            "registered_at": self.registered_at,
            "last_heartbeat": self.last_heartbeat,
            "heartbeat_age_secs": round(self.heartbeat_age_secs(), 2),
            "health_score": round(self.health_score(), 4),
            "error_count": self.error_count,
            "heartbeat_count": self.heartbeat_count,
            "truth_governance": dict(self.metadata.get("_truth_governance") or {}),
        }


# ─────────────────────────────────────────────────────────────────────────────
# 注册表主体
# ─────────────────────────────────────────────────────────────────────────────


class NodeFabricRegistry:
    """
    Node Fabric 统一注册表（进程级单例，线程安全）。

    公开 API：
        register(node_info)          — 注册节点
        unregister(node_id)          — 注销节点
        heartbeat(node_id, ...)      — 更新心跳
        update_status(node_id, ...)  — 更新状态
        record_error(node_id)        — 记录错误
        get(node_id)                 — 获取节点
        list_nodes()                 — 列出所有节点
        list_by_role(role)           — 按角色查询
        list_by_capability(cap)      — 按能力查询
        list_healthy()               — 列出健康节点
        get_dependency_graph()       — 获取依赖图
        sync_capabilities()          — 同步能力到 CapabilityRegistry
        expire_stale_capabilities()  — 清理过期能力
        get_metrics()                — 获取统计指标
    """

    _instance: Optional["NodeFabricRegistry"] = None
    _lock: threading.Lock = threading.Lock()

    def __new__(cls) -> "NodeFabricRegistry":
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def __init__(
        self,
        heartbeat_ttl: float = _DEFAULT_HEARTBEAT_TTL,
        stale_cap_ttl: float = _DEFAULT_STALE_CAP_TTL,
    ) -> None:
        if self._initialized:  # type: ignore[has-type]
            return

        self._nodes: Dict[str, NodeInfo] = {}
        self._rw_lock = threading.RLock()
        self._heartbeat_ttl = heartbeat_ttl
        self._stale_cap_ttl = stale_cap_ttl
        self._state_path = _DEFAULT_NODE_FABRIC_STATE_PATH
        self._last_recovered_at: Optional[float] = None
        self._revalidation_pending: Set[str] = set()
        self._persist = PersistBatcher(self._write_durable_state)
        self._initialized = True

        logger.info(
            "NodeFabricRegistry initialized",
            extra={"event": "init", "heartbeat_ttl": heartbeat_ttl},
        )

    # ──────────────────────────────────────────────────────────────────
    # 生命周期管理
    # ──────────────────────────────────────────────────────────────────

    def register(self, node_info: NodeInfo) -> None:
        """注册一个节点（幂等：重复注册将覆盖）。"""
        with self._rw_lock:
            is_update = node_info.node_id in self._nodes
            self._mark_node_live(node_info)
            self._nodes[node_info.node_id] = node_info
            self._revalidation_pending.discard(node_info.node_id)
            logger.info(
                "Node %s: %s",
                "updated" if is_update else "registered",
                node_info.node_id,
                extra={
                    "event": "node_register",
                    "node_id": node_info.node_id,
                    "role": str(node_info.role),
                    "capabilities": node_info.capability_names(),
                },
            )
        self.persist_durable_state()

    def unregister(self, node_id: str) -> bool:
        """注销节点。返回 True 表示节点存在并已移除。"""
        with self._rw_lock:
            removed = self._nodes.pop(node_id, None)
            self._revalidation_pending.discard(node_id)
            if removed:
                logger.info(
                    "Node unregistered: %s",
                    node_id,
                    extra={"event": "node_unregister", "node_id": node_id},
                )
                self.persist_durable_state()
                return True
            logger.debug("unregister: node not found: %s", node_id)
            return False

    def heartbeat(
        self,
        node_id: str,
        status: Optional[NodeStatus] = None,
        metadata_patch: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        更新节点心跳时间戳。

        Args:
            node_id: 目标节点 ID。
            status: 可选 — 同时更新节点状态。
            metadata_patch: 可选 — 深度合并到节点 metadata。

        Returns:
            True = 节点存在且已更新；False = 节点不存在。
        """
        with self._rw_lock:
            node = self._nodes.get(node_id)
            if node is None:
                logger.debug("heartbeat: unknown node %s", node_id)
                return False
            node.last_heartbeat = time.monotonic()
            node.heartbeat_count += 1
            if status is not None:
                node.status = status
            elif node.status in (NodeStatus.OFFLINE, NodeStatus.UNHEALTHY):
                node.status = NodeStatus.HEALTHY
            if metadata_patch:
                merged = dict(node.metadata)
                merged.update(metadata_patch)
                node.metadata = merged
            self._mark_node_revalidated(node)
            self._revalidation_pending.discard(node_id)
            self.persist_durable_state()
            return True

    def update_status(self, node_id: str, status: NodeStatus) -> bool:
        """显式更新节点状态。"""
        with self._rw_lock:
            node = self._nodes.get(node_id)
            if node is None:
                return False
            node.status = status
            self._mark_node_revalidated(node)
            self.persist_durable_state()
            return True

    def record_error(self, node_id: str) -> None:
        """为节点累加错误计数（影响健康评分）。"""
        with self._rw_lock:
            node = self._nodes.get(node_id)
            if node:
                node.error_count += 1
                if node.error_count >= 10:
                    node.status = NodeStatus.UNHEALTHY
                self.persist_durable_state()

    def mark_offline_if_stale(self) -> List[str]:
        """扫描所有节点，心跳超时的标记为 OFFLINE。返回被标记的节点 ID 列表。"""
        stale: List[str] = []
        with self._rw_lock:
            for node_id, node in self._nodes.items():
                if (
                    node.status not in (NodeStatus.OFFLINE, NodeStatus.DRAINING)
                    and node.heartbeat_age_secs() > self._heartbeat_ttl
                ):
                    node.status = NodeStatus.OFFLINE
                    stale.append(node_id)
        if stale:
            logger.warning(
                "Marked %d stale node(s) as OFFLINE: %s",
                len(stale),
                stale,
                extra={"event": "nodes_offline", "node_ids": stale},
            )
            self.persist_durable_state()
        return stale

    # ──────────────────────────────────────────────────────────────────
    # 查询接口
    # ──────────────────────────────────────────────────────────────────

    def get(self, node_id: str) -> Optional[NodeInfo]:
        """按 ID 获取节点信息。"""
        with self._rw_lock:
            return self._nodes.get(node_id)

    def is_unconfirmed(self, node_id: str) -> bool:
        """这条登记是从上次运行恢复的,这次启动后还没报过活。"""
        with self._rw_lock:
            return node_id in self._revalidation_pending

    def list_nodes(self) -> List[NodeInfo]:
        """返回所有已注册节点的列表副本。"""
        with self._rw_lock:
            return list(self._nodes.values())

    def list_by_role(self, role: NodeRole) -> List[NodeInfo]:
        """按角色过滤节点。"""
        with self._rw_lock:
            return [n for n in self._nodes.values() if n.role == role]

    def list_by_capability(self, capability: str) -> List[NodeInfo]:
        """返回具有指定能力的节点列表。"""
        with self._rw_lock:
            return [n for n in self._nodes.values() if any(c.name == capability for c in n.capabilities)]

    def list_healthy(self) -> List[NodeInfo]:
        """返回所有健康节点（health_score >= 0.5）。"""
        with self._rw_lock:
            return [n for n in self._nodes.values() if n.is_healthy(self._heartbeat_ttl)]

    def list_by_architectural_class(self, architectural_class: NodeArchitecturalClass) -> List[NodeInfo]:
        """Return all nodes with the given :class:`NodeArchitecturalClass`.

        Use this to find, for example, all CAPABILITY_NODE nodes that are
        eligible for capability-bus surfacing, or all LEGACY_ORCHESTRATOR_NODE
        nodes that need guardrail enforcement.
        """
        with self._rw_lock:
            return [n for n in self._nodes.values() if n.architectural_class == architectural_class]

    def count(self) -> int:
        """返回当前注册节点总数。"""
        with self._rw_lock:
            return len(self._nodes)

    # ──────────────────────────────────────────────────────────────────
    # 依赖图
    # ──────────────────────────────────────────────────────────────────

    def get_dependency_graph(self) -> Dict[str, List[str]]:
        """
        返回节点依赖关系图（邻接表）。

        Returns:
            {node_id: [dep_node_id, ...]}
        """
        with self._rw_lock:
            return {n.node_id: list(n.dependencies) for n in self._nodes.values()}

    def get_dependents(self, node_id: str) -> List[str]:
        """返回所有依赖 node_id 的节点（反向依赖）。"""
        with self._rw_lock:
            return [n.node_id for n in self._nodes.values() if node_id in n.dependencies]

    # ──────────────────────────────────────────────────────────────────
    # 能力同步
    # ──────────────────────────────────────────────────────────────────

    def sync_capabilities_to_registry(self) -> int:
        """
        将所有健康的 CAPABILITY_NODE 节点的能力同步注入 CapabilityRegistry（OpenClawd capability bus）。

        Only nodes with ``architectural_class == CAPABILITY_NODE`` are
        synchronised.  SERVICE_NODE, LEGACY_ORCHESTRATOR_NODE, EXPERIMENTAL_NODE,
        and ARCHIVED_NODE nodes are intentionally excluded:

        - SERVICE_NODE   → accessed through explicit service/provider adapters.
        - LEGACY_ORCHESTRATOR_NODE → demoted; guarded by legacy_paths; no
          new capability entries should be created for them.
        - EXPERIMENTAL_NODE / ARCHIVED_NODE → not ready / not active.

        PR-6: Governance eligibility is now evaluated via
        :mod:`core.node_governance_runtime`.  When the module is available,
        lifecycle-stage rules (DEPRECATED, readiness-gap) are also enforced and
        every exclusion decision is logged diagnostically.

        Returns:
            注入的能力条目数量。
        """
        try:
            from core.agent.capability_registry import CapabilityItem, CapabilityRegistry  # noqa: PLC0415
        except ImportError:
            logger.warning("CapabilityRegistry not available; skipping capability sync")
            return 0

        # PR-6: Attempt to load governance runtime eligibility checker.
        _governance_evaluate = None
        _governor = None
        try:
            from core.node_governance_runtime import evaluate_node_governance_eligibility  # noqa: PLC0415

            _governance_evaluate = evaluate_node_governance_eligibility
            try:
                from core.node_lifecycle_governor import get_node_lifecycle_governor  # noqa: PLC0415

                _governor = get_node_lifecycle_governor()
            except Exception as exc:
                logger.warning("Exception suppressed: %s", exc)
        except ImportError:
            pass  # Fallback: arch-class + health filtering only (non-canonical path)

        registry = CapabilityRegistry.get_instance()
        injected = 0
        skipped_non_capability = 0
        skipped_governance = 0

        with self._rw_lock:
            for node in self._nodes.values():
                if _governance_evaluate is not None:
                    # PR-6 canonical governance path: full eligibility check.
                    gov_record = None
                    if _governor is not None:
                        try:
                            gov_record = _governor.get_record(node.node_id)
                        except Exception as exc:
                            logger.warning("Exception suppressed: %s", exc)
                    decision = _governance_evaluate(
                        node,
                        governor_record=gov_record,
                        heartbeat_ttl=self._heartbeat_ttl,
                    )
                    if not decision.eligible:
                        # Classify for metrics.
                        # Note: reason-code strings are compared as literals here
                        # rather than being imported from node_governance_runtime,
                        # because this module (node_fabric_registry) is imported
                        # by node_governance_runtime — a circular import would
                        # result if we imported back.
                        if any(
                            r in decision.exclusion_reasons
                            for r in ("non_capability_architectural_class", "archived_node")
                        ):
                            skipped_non_capability += 1
                        else:
                            skipped_governance += 1
                        logger.debug(
                            "Governance-excluded node %s from capability sync: " "reasons=%s (governor_consulted=%s)",
                            node.node_id,
                            decision.exclusion_reasons,
                            decision.governor_consulted,
                        )
                        continue
                else:
                    # Non-canonical fallback: arch-class + health only.
                    if node.architectural_class not in _CAPABILITY_SYNC_ELIGIBLE:
                        skipped_non_capability += 1
                        logger.debug(
                            "Skipping capability sync for node %s " "(architectural_class=%s; not a CAPABILITY_NODE)",
                            node.node_id,
                            (
                                node.architectural_class.value
                                if isinstance(node.architectural_class, NodeArchitecturalClass)
                                else node.architectural_class
                            ),
                        )
                        continue
                    if not node.is_healthy(self._heartbeat_ttl):
                        skipped_governance += 1
                        continue

                for cap in node.capabilities:
                    key = f"node__{node.node_id}__{cap.name}"
                    item = CapabilityItem(
                        name=key,
                        description=(f"[Node:{node.node_id}:{node.role}] " f"{cap.description or cap.name}"),
                        source="node",
                        source_id=node.node_id,
                        parameters=cap.parameters,
                        available=True,
                        metadata={
                            "node_id": node.node_id,
                            "node_role": str(node.role),
                            "node_architectural_class": (
                                node.architectural_class.value
                                if isinstance(node.architectural_class, NodeArchitecturalClass)
                                else node.architectural_class
                            ),
                            "host": node.host,
                            "port": node.port,
                            "registered_at": cap.registered_at,
                            "governance_eligible": True,
                        },
                    )
                    registry.inject_item(item)
                    injected += 1

        if injected or skipped_non_capability or skipped_governance:
            logger.info(
                "Node capability sync: injected=%d skipped_non_capability=%d "
                "skipped_governance=%d (governance_runtime=%s)",
                injected,
                skipped_non_capability,
                skipped_governance,
                "active" if _governance_evaluate is not None else "fallback",
                extra={
                    "event": "node_capability_sync",
                    "injected": injected,
                    "skipped_non_capability": skipped_non_capability,
                    "skipped_governance": skipped_governance,
                    "governance_runtime": "active" if _governance_evaluate is not None else "fallback",
                },
            )
        return injected

    def expire_stale_capabilities(self, ttl: Optional[float] = None) -> int:
        """
        从 CapabilityRegistry 中移除来源为 "node" 且超过 TTL 的节点能力条目。

        Args:
            ttl: 过期阈值（秒），默认使用实例配置的 stale_cap_ttl。

        Returns:
            移除的条目数量。
        """
        effective_ttl = ttl if ttl is not None else self._stale_cap_ttl
        if effective_ttl <= 0:
            return 0

        try:
            from core.agent.capability_registry import CapabilityRegistry  # noqa: PLC0415
        except ImportError as exc:
            # 与"确实没有过期条目"同取 0 —— 调用方会记一笔"清理了 0 条"，
            # 而真相是清理根本没跑起来，过期能力会一直挂着。
            logger.warning("CapabilityRegistry 不可用，过期能力清理未执行（返回 0 非'无过期'）: %s", exc)
            return 0

        registry = CapabilityRegistry.get_instance()
        now = time.monotonic()
        expired_keys: List[str] = []

        with registry._lock:
            for key, item in list(registry._items.items()):
                if item.source != "node":
                    continue
                registered_at = item.metadata.get("registered_at", now)
                if (now - registered_at) > effective_ttl:
                    expired_keys.append(key)
            for k in expired_keys:
                registry._items.pop(k, None)

        if expired_keys:
            logger.info(
                "Expired %d stale node capability items (ttl=%.0fs)",
                len(expired_keys),
                effective_ttl,
                extra={"event": "capability_expire", "count": len(expired_keys)},
            )
        return len(expired_keys)

    # ──────────────────────────────────────────────────────────────────
    # 指标
    # ──────────────────────────────────────────────────────────────────

    def get_metrics(self) -> Dict[str, Any]:
        """返回节点织物注册表的运行时指标快照。"""
        with self._rw_lock:
            total = len(self._nodes)
            by_status: Dict[str, int] = {}
            by_role: Dict[str, int] = {}
            by_architectural_class: Dict[str, int] = {}
            health_scores: List[float] = []

            for node in self._nodes.values():
                s = str(node.status.value if isinstance(node.status, NodeStatus) else node.status)
                by_status[s] = by_status.get(s, 0) + 1
                r = str(node.role.value if isinstance(node.role, NodeRole) else node.role)
                by_role[r] = by_role.get(r, 0) + 1
                ac = str(
                    node.architectural_class.value
                    if isinstance(node.architectural_class, NodeArchitecturalClass)
                    else node.architectural_class
                )
                by_architectural_class[ac] = by_architectural_class.get(ac, 0) + 1
                health_scores.append(node.health_score(self._heartbeat_ttl))

            healthy_count = sum(1 for s in health_scores if s >= 0.5)
            avg_health = (sum(health_scores) / len(health_scores)) if health_scores else 1.0

        return {
            "total_nodes": total,
            "healthy_nodes": healthy_count,
            "avg_health_score": round(avg_health, 4),
            "by_status": by_status,
            "by_role": by_role,
            "by_architectural_class": by_architectural_class,
            "truth_governance": build_truth_governance(
                TRUTH_GRADE_DURABLE,
                source="core.nodes.node_fabric_registry.NodeFabricRegistry",
                recovery_status=(
                    RECOVERY_STATUS_REVALIDATED
                    if self._last_recovered_at and not self._revalidation_pending
                    else RECOVERY_STATUS_RECOVERED_UNREVALIDATED if self._last_recovered_at else RECOVERY_STATUS_LIVE
                ),
                revalidation_required=bool(self._revalidation_pending),
                degraded=bool(self._revalidation_pending),
                field_truth_grades={
                    "node_membership": (TRUTH_GRADE_RECOVERABLE if self._last_recovered_at else TRUTH_GRADE_DURABLE),
                    "node_liveness": (TRUTH_GRADE_REVALIDATED if self._last_recovered_at else TRUTH_GRADE_RUNTIME_ONLY),
                },
                notes=[
                    "Node registry membership and ownership facts are durably persisted.",
                    "Heartbeat-derived liveness is never restored as live truth without revalidation.",
                ],
                extra={
                    "durable_state_path": self._state_path,
                    "recovered_at": self._last_recovered_at,
                    "revalidation_pending_count": len(self._revalidation_pending),
                },
            ),
        }

    def persist_durable_state(self) -> None:
        self._persist.request()  # 批内只记一笔、批结束写一次；批外立刻写（core/persist_batch.py）

    def batched_persistence(self):
        """``with registry.batched_persistence():`` 里的一连串登记只落盘一次。启动时十几个节点各登记一两次，
        每次都在事件循环里把整张表重新序列化落盘 —— 第 7 轮真跑卡顿记录抓到 0.3 秒。"""
        return self._persist.batch()

    def _write_durable_state(self) -> None:
        write_json_atomically(self._state_path, self._build_durable_payload())

    def restore_durable_state(self) -> int:
        payload = load_json_payload(self._state_path)
        node_payloads = payload.get("nodes")
        if not isinstance(node_payloads, list):
            return 0
        restored = 0
        recovered_at = time.time()
        with self._rw_lock:
            for item in node_payloads:
                node = self._deserialize_node_info(item)
                if node is None or node.node_id in self._nodes:
                    continue
                self._mark_node_recovered(node, recovered_at)
                self._nodes[node.node_id] = node
                self._revalidation_pending.add(node.node_id)
                restored += 1
            if restored:
                self._last_recovered_at = recovered_at
        return restored

    def clear_durable_state(self) -> None:
        try:
            if os.path.exists(self._state_path):
                os.remove(self._state_path)
        except OSError:
            logger.warning("NodeFabricRegistry durable clear failed: %s", self._state_path)

    def _build_durable_payload(self) -> Dict[str, Any]:
        with self._rw_lock:
            nodes = [self._serialize_node_info(node) for node in self._nodes.values()]
            recovered_at = self._last_recovered_at
            pending = sorted(self._revalidation_pending)
        return {
            "contract_version": "node_fabric_registry_durable_v1",
            "persisted_at": time.time(),
            "nodes": nodes,
            "last_recovered_at": recovered_at,
            "revalidation_pending_node_ids": pending,
        }

    def _serialize_node_info(self, node: NodeInfo) -> Dict[str, Any]:
        return {
            "node_id": node.node_id,
            "role": node.role.value if isinstance(node.role, NodeRole) else str(node.role),
            "architectural_class": (
                node.architectural_class.value
                if isinstance(node.architectural_class, NodeArchitecturalClass)
                else str(node.architectural_class)
            ),
            "host": node.host,
            "port": node.port,
            "status": node.status.value if isinstance(node.status, NodeStatus) else str(node.status),
            "capabilities": [
                {
                    "name": cap.name,
                    "description": cap.description,
                    "parameters": dict(cap.parameters),
                    "registered_at": cap.registered_at,
                }
                for cap in node.capabilities
            ],
            "dependencies": list(node.dependencies),
            "metadata": dict(node.metadata),
            "activation_policy": node.activation_policy,
            "runtime_host": node.runtime_host,
            "session_owner": node.session_owner,
            "execution_owner": node.execution_owner,
            "participant_id": node.participant_id,
            "device_id": node.device_id,
            "last_observed_wallclock": time.time(),
        }

    def _deserialize_node_info(self, payload: Any) -> Optional[NodeInfo]:
        if not isinstance(payload, dict):
            return None
        try:
            capabilities = [
                NodeCapability(
                    name=str(cap.get("name") or ""),
                    description=str(cap.get("description") or ""),
                    parameters=dict(cap.get("parameters") or {}),
                    registered_at=float(cap.get("registered_at") or time.monotonic()),
                )
                for cap in (payload.get("capabilities") or [])
                if isinstance(cap, dict) and str(cap.get("name") or "").strip()
            ]
            metadata = dict(payload.get("metadata") or {})
            metadata["recovered_last_known_status"] = str(
                payload.get("status") or payload.get("last_known_status") or ""
            )
            metadata["last_observed_wallclock"] = payload.get("last_observed_wallclock")
            return NodeInfo(
                node_id=str(payload.get("node_id") or ""),
                role=NodeRole(str(payload.get("role") or NodeRole.WORKER.value)),
                architectural_class=NodeArchitecturalClass(
                    str(payload.get("architectural_class") or NodeArchitecturalClass.CAPABILITY_NODE.value)
                ),
                host=str(payload.get("host") or "localhost"),
                port=int(payload.get("port") or 0),
                status=NodeStatus.OFFLINE,
                capabilities=capabilities,
                dependencies=list(payload.get("dependencies") or []),
                metadata=metadata,
                activation_policy=payload.get("activation_policy"),
                runtime_host=str(payload.get("runtime_host") or "v2_control_plane"),
                session_owner=str(payload.get("session_owner") or ""),
                execution_owner=str(payload.get("execution_owner") or ""),
                participant_id=str(payload.get("participant_id") or ""),
                device_id=str(payload.get("device_id") or ""),
                registered_at=time.monotonic(),
                last_heartbeat=time.monotonic() - self._heartbeat_ttl - 1.0,
            )
        except Exception:
            return None

    def _mark_node_live(self, node: NodeInfo) -> None:
        metadata = dict(node.metadata)
        metadata["_truth_governance"] = build_truth_governance(
            TRUTH_GRADE_DURABLE,
            source="core.nodes.node_fabric_registry.NodeFabricRegistry",
            recovery_status=RECOVERY_STATUS_LIVE,
            revalidation_required=False,
            degraded=False,
            field_truth_grades={
                "node_membership": TRUTH_GRADE_DURABLE,
                "node_liveness": TRUTH_GRADE_RUNTIME_ONLY,
            },
            notes=[
                "Node membership/ownership facts are durable registry truth.",
                "Heartbeat and health remain runtime-only and must not be interpreted as cross-restart live truth.",
            ],
        )
        node.metadata = metadata

    def _mark_node_recovered(self, node: NodeInfo, recovered_at: float) -> None:
        metadata = dict(node.metadata)
        metadata["_truth_governance"] = build_truth_governance(
            TRUTH_GRADE_RECOVERABLE,
            source="core.nodes.node_fabric_registry.NodeFabricRegistry",
            recovery_status=RECOVERY_STATUS_RECOVERED_UNREVALIDATED,
            revalidation_required=True,
            degraded=True,
            field_truth_grades={
                "node_membership": TRUTH_GRADE_RECOVERABLE,
                "node_liveness": TRUTH_GRADE_REVALIDATED,
            },
            notes=[
                "Recovered nodes preserve registry identity and ownership facts.",
                "Recovered liveness is explicitly demoted until a fresh heartbeat or status update arrives.",
            ],
            extra={"recovered_at": recovered_at},
        )
        node.metadata = metadata

    def _mark_node_revalidated(self, node: NodeInfo) -> None:
        metadata = dict(node.metadata)
        metadata["_truth_governance"] = build_truth_governance(
            TRUTH_GRADE_DURABLE,
            source="core.nodes.node_fabric_registry.NodeFabricRegistry",
            recovery_status=RECOVERY_STATUS_REVALIDATED,
            revalidation_required=False,
            degraded=False,
            field_truth_grades={
                "node_membership": TRUTH_GRADE_DURABLE,
                "node_liveness": TRUTH_GRADE_REVALIDATED,
            },
            notes=[
                "Recovered registry facts have been revalidated by fresh runtime activity.",
            ],
        )
        node.metadata = metadata


# ─────────────────────────────────────────────────────────────────────────────
# 权威标记 / 哨兵 — 规范运行时节点注册表
# Authority sentinels — canonical runtime node registry
# ─────────────────────────────────────────────────────────────────────────────

#: Declares NodeFabricRegistry as the single canonical runtime node registry.
#: All runtime-facing node presence and status reads must converge on this
#: registry.  core.node_registry.NodeRegistry is a legacy compatibility facade.
CANONICAL_RUNTIME_NODE_REGISTRY_AUTHORITY: str = (
    "core.nodes.node_fabric_registry.NodeFabricRegistry is the single canonical "
    "runtime node registry for the Galaxy system.  All runtime-facing node presence "
    "and status reads must converge on this registry.  "
    "core.node_registry.NodeRegistry is a legacy compatibility facade only."
)

#: Machine-checkable sentinel confirming NodeFabricRegistry is the canonical
#: runtime node registry.  Import this symbol from test and integration code
#: to assert the canonical registry is available.
NODE_FABRIC_IS_CANONICAL_RUNTIME_REGISTRY_SENTINEL: str = (
    "NODE_FABRIC_REGISTRY::CANONICAL_RUNTIME_REGISTRY_AUTHORITY_V1"
)

#: Policy: system status endpoints must derive node runtime truth from
#: NodeFabricRegistry, not from legacy NodeRegistry.metadata dicts.
STATUS_ENDPOINTS_READ_FROM_CANONICAL_REGISTRY_POLICY: str = (
    "NODE_FABRIC_REGISTRY::STATUS_ENDPOINTS_READ_FROM_CANONICAL_REGISTRY_POLICY: "
    "system status endpoints must derive node runtime truth from NodeFabricRegistry, "
    "not from legacy NodeRegistry.metadata dicts.  The /api/v1/nodes/status endpoint "
    "reads from NodeFabricRegistry as the primary source and supplements with legacy "
    "metadata only for nodes not present in the canonical registry."
)

#: Policy: NodeRegistry (core.node_registry) is retained only as a backward-compat
#: facade.  No new runtime-authority logic should be added to NodeRegistry.
LEGACY_NODE_REGISTRY_IS_COMPAT_FACADE_ONLY_POLICY: str = (
    "NODE_FABRIC_REGISTRY::LEGACY_NODE_REGISTRY_IS_COMPAT_FACADE_ONLY_POLICY: "
    "core.node_registry.NodeRegistry is retained as a backward-compat facade. "
    "No new runtime-authority logic should be added to NodeRegistry.  "
    "New code must use NodeFabricRegistry for node runtime presence and status."
)

#: Policy: canonical node list and detail surfaces (GET /api/v1/nodes and
#: GET /api/v1/nodes/{node_name}) must derive node membership from
#: NodeFabricRegistry, not from raw filesystem scans of the nodes/ directory.
CANONICAL_NODE_LIST_SURFACE_READS_FROM_REGISTRY_POLICY: str = (
    "NODE_FABRIC_REGISTRY::CANONICAL_NODE_LIST_SURFACE_READS_FROM_REGISTRY_POLICY: "
    "The canonical GET /api/v1/nodes and GET /api/v1/nodes/{node_name} endpoints "
    "must derive node membership and status from NodeFabricRegistry.  Filesystem "
    "layout (nodes/ directory, main.py presence) must not be used as the primary "
    "authority for node existence on canonical list/detail surfaces.  Filesystem "
    "metadata may be read as supplemental context (e.g. config.json) only after "
    "canonical registry membership is confirmed."
)

#: Policy: raw filesystem scanning of the nodes/ directory (checking for
#: main.py or fusion_entry.py) is NOT authoritative for node existence on
#: canonical runtime-facing surfaces.  Such scanning is only permitted on
#: explicitly-marked legacy/compat paths.
FILESYSTEM_SCAN_IS_NOT_NODE_MEMBERSHIP_AUTHORITY_POLICY: str = (
    "NODE_FABRIC_REGISTRY::FILESYSTEM_SCAN_IS_NOT_NODE_MEMBERSHIP_AUTHORITY_POLICY: "
    "Raw filesystem scanning (nodes/ directory, main.py or fusion_entry.py presence) "
    "must not be used as the primary authority for node existence on canonical "
    "runtime-facing surfaces.  Any route that still performs filesystem-based "
    "enumeration must be explicitly marked as a legacy/compat path and must not "
    "claim canonical node runtime authority."
)

#: Policy: node_status_cache (from core.routes._shared) is a legacy in-memory
#: cache and must NOT be used as the canonical source of node runtime status on
#: list/detail/status surfaces.  Runtime status must be read from
#: NodeFabricRegistry (node.status, node.health_score()).
NODE_STATUS_CACHE_IS_NOT_CANONICAL_STATUS_SOURCE_POLICY: str = (
    "NODE_FABRIC_REGISTRY::NODE_STATUS_CACHE_IS_NOT_CANONICAL_STATUS_SOURCE_POLICY: "
    "core.routes._shared.node_status_cache is a legacy in-memory cache and is NOT "
    "the canonical source of node runtime status.  Canonical list/detail/status "
    "surfaces must read node runtime status from NodeFabricRegistry (node.status, "
    "node.health_score()).  node_status_cache may be retained for legacy/compat "
    "consumers only, and must not be consulted on canonical surfaces."
)

#: Sentinel: NodeInfo.activation_policy field was added by PR-15 (node track).
#: This field stores the NodeActivationPolicyKind value (as a string) for each
#: registered node.  It is consumed by evaluate_node_activation_context() inside
#: evaluate_invocation_governance() as a secondary enrichment layer.
NODE_INFO_ACTIVATION_POLICY_FIELD_PR15_SENTINEL: str = (
    "NODE_FABRIC_REGISTRY::NODE_INFO_ACTIVATION_POLICY_FIELD_PR15_V1: "
    "NodeInfo.activation_policy is the canonical field for storing a node's "
    "NodeActivationPolicyKind (always_active / topology_conditional / "
    "demand_activated / dormant).  It is read by core.node_activation_context."
    "get_activation_policy_kind_for_node() and evaluated inside "
    "evaluate_invocation_governance() as the activation-context enrichment layer."
)


# ─────────────────────────────────────────────────────────────────────────────
# 模块级便捷函数
# ─────────────────────────────────────────────────────────────────────────────


def get_node_fabric_registry() -> NodeFabricRegistry:
    """返回全局 NodeFabricRegistry 单例。"""
    return NodeFabricRegistry()


def reset_node_fabric_registry(*, clear_durable_state: bool = False) -> None:
    """重置 NodeFabricRegistry 单例（测试用）。"""
    if clear_durable_state and NodeFabricRegistry._instance is not None:
        try:
            NodeFabricRegistry._instance.clear_durable_state()
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)
    NodeFabricRegistry._instance = None
