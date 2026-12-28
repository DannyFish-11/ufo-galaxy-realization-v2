"""
core/node_invocation.py
=======================
Unified Node Invocation Envelope and Executor  (PR-4)
------------------------------------------------------

This module is the **single canonical entry point** for all local node
execution in the Galaxy system.  Every invocation path (OpenClawd tool
dispatch, REST ``POST /api/v1/nodes/call``, command-router node bridge,
capability-orchestrator node path, system-integration HTTP fallback) MUST
construct a :class:`NodeInvocationEnvelope` and call
:func:`invoke_node` (or :meth:`UnifiedNodeExecutor.execute`) instead of
calling ``_load_node`` / ``_execute_node`` directly.

Canonical invocation contract
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Ingress path  ->  build NodeInvocationEnvelope  ->  invoke_node()
                                                     |
                                                     v
                                           UnifiedNodeExecutor.execute()
                                                     |
                                           governance eligibility gate
                                           (core.node_invocation_governance)
                                                     |
                                           _load_node / _execute_node
                                           (core.routes._helpers)
                                                     |
                                                     v
                                           NodeInvocationResult

Policy sentinels
~~~~~~~~~~~~~~~~
All sentinel constants in this module are machine-checkable strings that
confirm the unified invocation contract is in force.  They are re-exported
from ``core/routes/projection.py`` so that external verifiers can import
them without knowledge of internal paths.

Non-goals
~~~~~~~~~
- This module does NOT change discovery or registry architecture.
- This module does NOT modify governance eligibility rules beyond what is
  strictly required for unified invocation plumbing.

PR-11 additions
~~~~~~~~~~~~~~~
- :attr:`NodeInvocationEnvelope.governance_override` — set to
  :attr:`~core.node_invocation_governance.NodeInvocationGovernanceOverride.COMPAT_INTERNAL`
  to bypass the governance gate on tightly-scoped non-canonical paths.
- :class:`UnifiedNodeExecutor` now calls
  :func:`~core.node_invocation_governance.evaluate_invocation_governance`
  before loading or executing any node.  Governance-ineligible nodes are
  denied with a structured ``eligibility_denial`` diagnostic payload.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Optional

# RUF006: retain fire-and-forget create_task results so the event loop's weak
# reference can't let them be garbage-collected mid-execution.
_BACKGROUND_TASKS: set = set()

logger = logging.getLogger("Galaxy.NodeInvocation")

# ---------------------------------------------------------------------------
# Authority and policy sentinels
# ---------------------------------------------------------------------------

UNIFIED_NODE_INVOCATION_AUTHORITY: str = (
    "UNIFIED_NODE_INVOCATION::AUTHORITY_V1: "
    "core.node_invocation is the single canonical entry point for all local "
    "node execution.  All invocation paths (openclawd, rest, command, "
    "capability, system) MUST construct a NodeInvocationEnvelope and call "
    "invoke_node() / UnifiedNodeExecutor.execute() instead of calling "
    "_load_node / _execute_node directly."
)

UNIFIED_NODE_INVOCATION_PR4_SENTINEL: str = "UNIFIED_NODE_INVOCATION::PR4_SENTINEL_V1"

ALL_INVOCATION_PATHS_CONVERGE_ON_UNIFIED_EXECUTOR_POLICY: str = (
    "UNIFIED_NODE_INVOCATION::ALL_PATHS_CONVERGE_POLICY_V1: "
    "openclawd node__ dispatch, POST /api/v1/nodes/call, _command_node_executor, "
    "CanonicalDispatcher._dispatch_node, and system_integration._execute_node "
    "all construct NodeInvocationEnvelope and call invoke_node()."
)

INVOCATION_ENVELOPE_IS_CANONICAL_TRACE_SCHEMA_POLICY: str = (
    "UNIFIED_NODE_INVOCATION::CANONICAL_TRACE_SCHEMA_POLICY_V1: "
    "NodeInvocationEnvelope carries request_id, trace_id, task_id, session_id, "
    "node_id, action, params, invocation_source, route_mode, execution_domain, "
    "started_at, and timeout_ms.  NodeInvocationResult carries success, result, "
    "error, duration_ms, execution_mode, and execution_source."
)

RESULT_ENVELOPE_IS_CANONICAL_RESULT_CONTRACT_POLICY: str = (
    "UNIFIED_NODE_INVOCATION::CANONICAL_RESULT_CONTRACT_POLICY_V1: "
    "NodeInvocationResult is the canonical result shape returned by all node "
    "invocation paths.  Existing external interfaces receive a backward-compat "
    "bridge dict derived from NodeInvocationResult."
)

GOVERNANCE_ELIGIBILITY_ENFORCED_AT_INVOCATION_TIME_PR11_SENTINEL: str = (
    "UNIFIED_NODE_INVOCATION::GOVERNANCE_GATE_PR11_SENTINEL_V1: "
    "UnifiedNodeExecutor.execute() consults core.node_invocation_governance "
    "before loading or executing any node.  Governance-ineligible nodes are "
    "denied canonical invocation with a structured eligibility_denial payload."
)

CANONICAL_INVOCATION_DENIES_INELIGIBLE_NODES_PR11_POLICY: str = (
    "UNIFIED_NODE_INVOCATION::INELIGIBLE_DENIED_PR11_POLICY_V1: "
    "Nodes that are governance-ineligible (archived, deprecated, unhealthy, "
    "or readiness-gap) cannot be executed through canonical invoke_node() / "
    "UnifiedNodeExecutor.execute() regardless of whether the caller knows the "
    "node_id.  The COMPAT_INTERNAL override bypasses this gate but is "
    "non-canonical, auditable, and must not be used by canonical callsites."
)


# ---------------------------------------------------------------------------
# InvocationSource enum
# ---------------------------------------------------------------------------


class InvocationSource(str, Enum):
    """Identifies which ingress path triggered a node invocation."""

    OPENCLAWD = "openclawd"
    REST = "rest"
    COMMAND = "command"
    CAPABILITY = "capability"
    SYSTEM = "system"
    UNKNOWN = "unknown"


# ---------------------------------------------------------------------------
# Canonical invocation envelope
# ---------------------------------------------------------------------------


@dataclass
class NodeInvocationEnvelope:
    """Canonical invocation envelope for a single node execution.

    All invocation entry points MUST populate this envelope before calling
    :func:`invoke_node`.  Fields that callers cannot supply (e.g. ``trace_id``
    when not already tracked) receive auto-generated defaults so that every
    invocation is fully traceable.
    """

    node_id: str
    action: str
    params: Dict[str, Any] = field(default_factory=dict)

    # Tracing / correlation
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])
    trace_id: str = field(default_factory=lambda: "trace_" + uuid.uuid4().hex[:12])
    task_id: Optional[str] = None
    session_id: Optional[str] = None

    # Source metadata
    invocation_source: InvocationSource = InvocationSource.UNKNOWN
    route_mode: str = "local"
    execution_domain: str = "local"

    # Governance override — set to COMPAT_INTERNAL to bypass the invocation-time
    # governance gate on tightly-scoped non-canonical paths.  This field is
    # intentionally Optional so callers that do not supply it default to NONE
    # (full governance enforcement).
    governance_override: Optional[str] = None

    # 结构化界面态(AG-UI): 序列化的 core.schemas.ui_element.UIGraph。设备操作类
    # 节点据此做"结构优先"grounding(点名为『发送』的控件),而非像素坐标。随
    # TASK_ASSIGN 一并流转、可闭环校验。缺省 None——不影响非操作类节点。
    ui_graph: Optional[Dict[str, Any]] = None

    # Timing
    started_at: float = field(default_factory=time.time)
    timeout_ms: float = 30_000.0


# ---------------------------------------------------------------------------
# Canonical result envelope
# ---------------------------------------------------------------------------


def why_failed(answer: Any) -> Optional[str]:
    """节点的一份回答里说没说「没做成」:说了就给原因,没说是 ``None``。

    两种说法都算:``{"success": False, …}``;没写 success、只回了一个 ``{"error": "…"}``。
    """
    if not isinstance(answer, dict):
        return None
    if answer.get("success") is False or ("success" not in answer and answer.get("error")):
        why = answer.get("error") or answer.get("message") or answer.get("stderr")
        return str(why or f"节点只说没做成,没说原因:{str(answer)[:200]}")
    return None


@dataclass
class NodeInvocationResult:
    """Canonical result envelope returned by :func:`invoke_node`.

    All invocation entry points SHOULD propagate or bridge this result to their
    callers.  Legacy callers that expect a plain ``dict`` can use
    :meth:`to_legacy_dict`.
    """

    success: bool
    node_id: str
    action: str
    request_id: str
    trace_id: str

    result: Any = None
    error: Optional[str] = None
    duration_ms: float = 0.0
    execution_mode: str = "local"
    execution_source: str = InvocationSource.UNKNOWN.value

    # PR-11: governance denial diagnostics — populated when invocation is
    # refused due to governance ineligibility.
    eligibility_denial: Optional[Dict[str, Any]] = None
    #: 执行器调到了节点,是节点自己回的失败(缺 Key、没连设备、没有这个动作……),不是这一侧出错
    node_reported_failure: bool = False

    def __post_init__(self) -> None:
        # 调到了节点 ≠ 节点做成了。节点(或它的 fusion 入口)回 {"success": False} 就是失败 —— 此前外层照报
        # success=True,模型、REST 调用方、核对线看到的都是「成功」,里面裹着一句错误(第 8 轮真跑:112 个节点的
        # 进程内入口回「No executable method found」,/api/v1/nodes/call 照样 200 + success:true)。
        if not self.success or not isinstance(self.result, dict):
            return
        layers = [self.result] + [self.result[k] for k in ("data", "result") if isinstance(self.result.get(k), dict)]
        why = next((w for w in map(why_failed, layers) if w), None)
        if why is not None:
            self.success = False
            self.node_reported_failure = True
            self.error = self.error or why

    def to_legacy_dict(self) -> Dict[str, Any]:
        """Return a backward-compatible dict shaped like the old execution result.

        The returned dict preserves the pre-PR-4 ``success`` / ``data`` /
        ``error`` keys expected by callers that have not yet been updated to
        consume :class:`NodeInvocationResult` directly.
        """
        d: Dict[str, Any] = {
            "success": self.success,
            "request_id": self.request_id,
            "trace_id": self.trace_id,
            "node_id": self.node_id,
            "action": self.action,
            "duration_ms": self.duration_ms,
            "execution_mode": self.execution_mode,
            "execution_source": self.execution_source,
        }
        if self.success:
            d["result"] = self.result
            # Preserve legacy "data" key for callers that expect it.
            if isinstance(self.result, dict) and "data" in self.result:
                d["data"] = self.result["data"]
            elif self.result is not None:
                d["data"] = self.result
        else:
            d["error"] = self.error
        if self.eligibility_denial is not None:
            d["eligibility_denial"] = self.eligibility_denial
        return d


# ---------------------------------------------------------------------------
# UnifiedNodeExecutor
# ---------------------------------------------------------------------------


class UnifiedNodeExecutor:
    """Single canonical node executor.

    All node invocation paths MUST call :meth:`execute` with a fully
    populated :class:`NodeInvocationEnvelope`.  This class is intentionally
    stateless (no instance variables modified during execution) so that it
    can be used as a shared singleton.
    """

    # Root path to the nodes/ directory — populated lazily from _helpers so
    # that this module does not impose a hard startup-order constraint.
    _nodes_root: Optional[str] = None

    def _get_nodes_root(self) -> str:
        if self._nodes_root is None:
            try:
                from core.routes._helpers import nodes_root

                UnifiedNodeExecutor._nodes_root = nodes_root
            except Exception as exc:
                logger.debug("Fallback triggered: %s", exc)
                UnifiedNodeExecutor._nodes_root = os.path.join(os.path.dirname(os.path.dirname(__file__)), "nodes")
        return self._nodes_root  # type: ignore[return-value]

    async def execute(self, envelope: NodeInvocationEnvelope) -> NodeInvocationResult:
        """Execute a node invocation described by *envelope*.

        Loads the node's ``fusion_entry.py`` via the shared helpers, calls
        the node's ``execute`` method, and returns a :class:`NodeInvocationResult`
        with full timing and source metadata.

        PR-MESH-NATS-FUSION: Before local loading, attempts to resolve the
        device through device_node_map and route via NodeActionRouter for
        remote-capable devices. Falls back to local loading on any failure.

        Errors are caught and surfaced as a failed :class:`NodeInvocationResult`
        so that callers always receive a stable result shape.
        """
        started = envelope.started_at
        node_id = envelope.node_id
        action = envelope.action

        # PR-AIPV3-LOCAL: Emit TASK_ASSIGN for unified tracing
        self._emit_aip_v3_task_assign(envelope)

        logger.debug(
            "invoke node | node_id=%s action=%s source=%s request_id=%s trace_id=%s",
            node_id,
            action,
            envelope.invocation_source.value,
            envelope.request_id,
            envelope.trace_id,
        )

        # -- governance eligibility gate (PR-11) ----------------------------
        try:
            from core.node_invocation_governance import (  # noqa: PLC0415
                NodeInvocationGovernanceOverride,
                build_invocation_denial_diagnostics,
                evaluate_invocation_governance,
            )

            gov_override_raw = envelope.governance_override
            gov_override = NodeInvocationGovernanceOverride.NONE
            if gov_override_raw == NodeInvocationGovernanceOverride.COMPAT_INTERNAL.value:
                gov_override = NodeInvocationGovernanceOverride.COMPAT_INTERNAL

            gov_decision = evaluate_invocation_governance(
                node_id,
                override=gov_override,
            )

            if not gov_decision.invocation_allowed:
                denial_payload = build_invocation_denial_diagnostics(gov_decision)
                logger.warning(
                    "invoke node DENIED by governance gate | node_id=%s reasons=%s " "request_id=%s",
                    node_id,
                    gov_decision.denial_reasons,
                    envelope.request_id,
                )
                result = NodeInvocationResult(
                    success=False,
                    node_id=node_id,
                    action=action,
                    request_id=envelope.request_id,
                    trace_id=envelope.trace_id,
                    error=(
                        f"Node {node_id} denied invocation due to governance "
                        f"eligibility check failure: {gov_decision.denial_reasons}"
                    ),
                    duration_ms=(time.time() - started) * 1000.0,
                    execution_mode=envelope.execution_domain,
                    execution_source=envelope.invocation_source.value,
                    eligibility_denial=denial_payload,
                )
                self._emit_aip_v3_task_result(envelope, result)
                return result
        except Exception as _gov_exc:  # noqa: BLE001
            # If governance module itself is unavailable, log and proceed
            # (graceful degradation — do not block invocation on import errors).
            logger.warning(
                "invoke node: governance gate unavailable for node_id=%s: %s; proceeding",
                node_id,
                _gov_exc,
            )

        # -- 动作权限门禁(manifest 声明 · fail-closed) ------------------------
        # 治理门管"节点当前状态可不可以被调";本门管"节点被允许做这个动作吗"。
        # 声明了白名单的节点,动作不在名单内 → 拒绝(即使 prompt 注入也无法越权);
        # 未声明节点 legacy 放行(GALAXY_PERM_STRICT=1 收紧)。
        try:
            from core.node_action_permissions import evaluate_action_permission  # noqa: PLC0415

            perm = evaluate_action_permission(node_id, action)
            if not perm.allowed:
                logger.warning(
                    "invoke node DENIED by action-permission gate | node_id=%s action=%s " "reason=%s request_id=%s",
                    node_id,
                    action,
                    perm.reason,
                    envelope.request_id,
                )
                result = NodeInvocationResult(
                    success=False,
                    node_id=node_id,
                    action=action,
                    request_id=envelope.request_id,
                    trace_id=envelope.trace_id,
                    error=(
                        f"Node {node_id} denied action {action!r} by declared " f"permission manifest: {perm.reason}"
                    ),
                    duration_ms=(time.time() - started) * 1000.0,
                    execution_mode=envelope.execution_domain,
                    execution_source=envelope.invocation_source.value,
                    eligibility_denial={"permission_denial": perm.to_dict()},
                )
                self._emit_aip_v3_task_result(envelope, result)
                return result
        except Exception as _perm_exc:  # noqa: BLE001 — 门禁自身出错:读照放,写不执行(fail closed)
            gate_fault = self._gate_fault(envelope, started, "action-permission", _perm_exc)
            if gate_fault is not None:
                return gate_fault

        # -- 自治拨盘门(GALAXY_AUTONOMY: safe/guided/autonomous) ---------------
        # 权限门管"允许不允许",本门管"这次要不要先问人"。问人的唯一入口是 core.approval_gate:
        # 有人在等就当场问(电脑发起的在电脑面板上批,手机/手表发起的在那边批),没人在等就排进
        # 审批队列(面板上看得见),返回 approval_required,批了之后重试即通过。
        try:
            from core.approval_gate import gate_node_call  # noqa: PLC0415

            verdict = await gate_node_call(
                node_id, action, envelope.params if isinstance(envelope.params, dict) else {}
            )
            if not verdict.proceed:
                logger.info(
                    "invoke node HELD by autonomy gate | node_id=%s action=%s request_id=%s why=%s",
                    node_id,
                    action,
                    envelope.request_id,
                    verdict.error,
                )
                result = NodeInvocationResult(
                    success=False,
                    node_id=node_id,
                    action=action,
                    request_id=envelope.request_id,
                    trace_id=envelope.trace_id,
                    error=verdict.error,
                    duration_ms=(time.time() - started) * 1000.0,
                    execution_mode=envelope.execution_domain,
                    execution_source=envelope.invocation_source.value,
                    eligibility_denial=verdict.denial,
                )
                self._emit_aip_v3_task_result(envelope, result)
                return result
        except Exception as _auto_exc:  # noqa: BLE001 — 门禁自身出错:读照放,写不执行(fail closed)
            gate_fault = self._gate_fault(envelope, started, "autonomy", _auto_exc)
            if gate_fault is not None:
                return gate_fault

        # -- PR-GOLDEN-PATH: Golden Path node resolution + local facade ----
        # Try the unified device-node resolution first. If a mapping exists
        # in device_node_map, use LocalNodeFacade for direct Python calls.
        # This is the Golden Path: device_node_map → resolver → facade → execute.
        # If no mapping or execution fails, fall back to legacy fusion_entry loading.
        golden_result = await self._try_golden_path(envelope)
        # _try_golden_path 返回 None 即"未走 Golden Path,退回 legacy";返回
        # NodeInvocationResult(dataclass,无 .get())即真命中。此前误对 dataclass
        # 调 .get("fallback") 会抛 AttributeError——但因上面漏 return 从没触发过。
        if golden_result is not None:
            self._emit_aip_v3_task_result(envelope, golden_result)
            self._record_feedback(envelope, golden_result)
            return golden_result

        nodes_root = self._get_nodes_root()
        # 安全:node_id 可能源自不可信入口(REST /ui/act、/nodes/call 等),会用于
        # os.path.join + 目录 fuzzy 匹配。用【规范化 + 包含性校验】杜绝路径穿越——
        # 先拒绝分隔符/绝对路径,再核实 realpath 仍在 nodes_root 之内(即使符号链接
        # 也逃不出根)。在 sink 处消毒,任何调用方都受保护。
        _root_real = os.path.realpath(nodes_root)
        node_dir = os.path.realpath(os.path.join(nodes_root, node_id))
        _bad_id = os.sep in node_id or (os.altsep and os.altsep in node_id) or ".." in node_id or os.path.isabs(node_id)
        if _bad_id or not (node_dir == _root_real or node_dir.startswith(_root_real + os.sep)):
            return self._fail(envelope, f"非法 node_id(疑似路径穿越): {node_id!r}", started)

        # -- locate node directory -------------------------------------------
        if not os.path.isdir(node_dir):
            # Fuzzy match: accept partial node_id (e.g. "Node_01" matching
            # "Node_01_OneAPI").
            matched_dir: Optional[str] = None
            matched_id: Optional[str] = None
            try:
                for name in os.listdir(nodes_root):
                    if name == node_id or name.startswith(node_id + "_") or node_id in name:
                        candidate = os.path.join(nodes_root, name)
                        if os.path.isdir(candidate):
                            matched_dir = candidate
                            matched_id = name
                            break
            except OSError:
                pass

            if matched_dir is None:
                return self._fail(
                    envelope,
                    f"节点 {node_id} 目录未找到",
                    started,
                )
            node_dir = matched_dir
            node_id = matched_id  # type: ignore[assignment]

        # -- locate fusion_entry.py ------------------------------------------
        fusion_path = os.path.join(node_dir, "fusion_entry.py")
        if not os.path.exists(fusion_path):
            return self._fail(
                envelope,
                f"节点 {node_id} 无 fusion_entry.py",
                started,
            )

        # -- load & execute --------------------------------------------------
        try:
            from core.routes._helpers import _execute_node, _load_node

            node_info = _load_node(node_id, node_dir, fusion_path)
            if not node_info:
                return self._fail(
                    envelope,
                    f"节点 {node_id} 加载失败 (fusion_entry 无可调用 execute 方法)",
                    started,
                )

            params = envelope.params if isinstance(envelope.params, dict) else {}
            from core.node_actions import use_routes_directly
            from core.node_route_bridge import call_route, no_entry

            timeout_s = envelope.timeout_ms / 1000
            if use_routes_directly(node_info):  # 通用入口调不了(没载成 main / 「入口」其实是一条路由):直接按路由调
                raw_result = await call_route(node_id, node_info, action, params, timeout_s=timeout_s)
            else:
                raw_result = await _execute_node(node_info, action, params)
                if no_entry(raw_result):  # 通用入口在节点模块上找不到方法:接到节点自己同名的那条路由
                    raw_result = await call_route(node_id, node_info, action, params, timeout_s=timeout_s)
            duration_ms = (time.time() - started) * 1000.0

            logger.debug(
                "invoke node ok | node_id=%s action=%s duration_ms=%.1f request_id=%s",
                node_id,
                action,
                duration_ms,
                envelope.request_id,
            )

            result = NodeInvocationResult(
                success=True,
                node_id=node_id,
                action=action,
                request_id=envelope.request_id,
                trace_id=envelope.trace_id,
                result=raw_result,
                duration_ms=duration_ms,
                execution_mode=envelope.execution_domain,
                execution_source=envelope.invocation_source.value,
            )
            self._emit_aip_v3_task_result(envelope, result)
            self._record_feedback(envelope, result)
            return result

        except asyncio.TimeoutError:
            return self._fail(
                envelope,
                f"节点 {node_id}.{action} 执行超时",
                started,
                node_id=node_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "invoke node error | node_id=%s action=%s error=%s request_id=%s",
                node_id,
                action,
                exc,
                envelope.request_id,
            )
            return self._fail(
                envelope,
                str(exc),
                started,
                node_id=node_id,
            )

    # ------------------------------------------------------------------
    # PR-GOLDEN-PATH: Golden Path local facade integration
    # ------------------------------------------------------------------

    async def _try_golden_path(self, envelope: NodeInvocationEnvelope) -> Optional[NodeInvocationResult]:
        """Route invocation through the Golden Path (device_node_map → resolver → facade).

        PR-GOLDEN-PATH: This is the primary path for device-node execution.
        1. Resolve the node via DeviceNodeResolver (device_node_map.yaml).
        2. If mapped, use LocalNodeFacade for direct Python calls.
        3. If no mapping or execution fails (fallback=True), return None
           so the caller falls back to legacy fusion_entry.py loading.

        This is the **strangler fig** layer — over time all nodes migrate
        to device_node_map entries and this path becomes the default.
        """
        t0 = time.time()
        try:
            from core.node_facade_local import get_local_node_facade  # noqa: PLC0415

            facade = get_local_node_facade()
            result = await facade.invoke(
                node_id=envelope.node_id,
                action=envelope.action,
                params=envelope.params if isinstance(envelope.params, dict) else {},
                device_id=getattr(envelope, "device_id", ""),
                timeout_ms=int(envelope.timeout_ms),
                trace_id=envelope.trace_id,
            )

            # Check if we should fall back
            if result.get("fallback"):
                logger.debug(
                    "Golden Path: %s → fallback to legacy (reason: %s)",
                    envelope.node_id,
                    result.get("error", "unknown"),
                )
                return None

            # Golden Path succeeded
            duration_ms = (time.time() - t0) * 1000.0
            logger.debug(
                "Golden Path OK | node=%s action=%s duration_ms=%.1f",
                envelope.node_id,
                envelope.action,
                duration_ms,
            )
            golden_result = NodeInvocationResult(
                success=result.get("success", False),
                node_id=envelope.node_id,
                action=envelope.action,
                request_id=envelope.request_id,
                trace_id=envelope.trace_id,
                result=result.get("result"),
                error=result.get("error", ""),
                duration_ms=result.get("duration_ms", duration_ms),
                execution_mode=result.get("via", "golden_path"),
                execution_source=envelope.invocation_source.value,
            )
            # 关键:构造后必须 return——此前漏了 return,Golden Path 成功也返回 None,
            # 每次调用都白走一遍 facade 再退回 legacy fusion_entry 加载(strangler
            # 层形同虚设)。
            return golden_result

        except Exception as _exc:  # noqa: BLE001
            logger.debug(
                "Golden Path error for node=%s: %s — falling back to legacy",
                envelope.node_id,
                _exc,
            )
            return None

    # PR-AIPV3-LOCAL: AIP v3 message emission for local node tracing

    def _record_feedback(self, envelope: NodeInvocationEnvelope, result: NodeInvocationResult) -> None:
        """Record execution result to feedback loop for learning.

        PR-STABILITY-FEEDBACK: Every node invocation result is recorded
        for feedback-loop analysis (success rate, duration trends, etc.).
        Best-effort: never raises.
        """
        try:
            from core.feedback_loop import get_feedback_loop  # noqa: PLC0415

            feedback = get_feedback_loop()
            feedback.record_result(
                task_id=envelope.request_id,
                device_id=getattr(envelope, "device_id", "local"),
                action=envelope.action,
                success=result.success,
                duration_ms=int(result.duration_ms),
                error_message=result.error or "",
            )
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)

    def _emit_aip_v3_task_assign(self, envelope: NodeInvocationEnvelope) -> None:
        """Emit TASK_ASSIGN AIP v3 message before local node execution.

        Best-effort: published via NATS if connected, otherwise logged only.
        This makes local node invocation observable in the unified AIP v3 trace.
        """
        try:
            import asyncio

            from core.nats_bus import get_nats_bus  # noqa: PLC0415
            from core.schemas.aip_v3 import TaskAssignMsg  # noqa: PLC0415

            msg = TaskAssignMsg(
                device_id="local",
                task_id=envelope.request_id,
                action=envelope.action,
                params=envelope.params if isinstance(envelope.params, dict) else {},
                trace_id=envelope.trace_id,
                ui_graph=envelope.ui_graph,  # 结构化界面态随 TASK_ASSIGN 流转(有则带)
            )
            nats = get_nats_bus()
            if nats.is_usable():
                _bt = asyncio.get_running_loop().create_task(nats.publish_task_assign(msg))
                _BACKGROUND_TASKS.add(_bt)
                _bt.add_done_callback(_BACKGROUND_TASKS.discard)
            else:
                logger.debug("AIPV3-LOCAL TASK_ASSIGN: %s", msg.model_dump_json(exclude_none=True))
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)

    def _gate_fault(
        self, envelope: NodeInvocationEnvelope, started: float, gate: str, exc: BaseException
    ) -> Optional[NodeInvocationResult]:
        """门禁自身出错时怎么办:读操作照放(返回 None),写操作不执行并说原因。

        原先两道门出错一律 ``proceeding`` —— 门坏了等于门开着,方向是反的。读(截图、查状态)不改变
        任何东西,照放不出事;写不知道该不该放,就不放。
        """
        from core.autonomy_policy import is_read_action  # noqa: PLC0415 — 纯函数,不会再出错

        if is_read_action(envelope.action):
            logger.warning(
                "invoke node: %s gate failed for %s.%s (read action, proceeding): %s",
                gate,
                envelope.node_id,
                envelope.action,
                exc,
            )
            return None
        logger.warning(
            "invoke node: %s gate failed for %s.%s — not executed: %s", gate, envelope.node_id, envelope.action, exc
        )
        result = NodeInvocationResult(
            success=False,
            node_id=envelope.node_id,
            action=envelope.action,
            request_id=envelope.request_id,
            trace_id=envelope.trace_id,
            error=f"gate_fault: {gate} 门禁自身出错({exc}),写操作不执行",
            duration_ms=(time.time() - started) * 1000.0,
            execution_mode=envelope.execution_domain,
            execution_source=envelope.invocation_source.value,
            eligibility_denial={"gate_fault": {"gate": gate, "error": str(exc)}},
        )
        self._emit_aip_v3_task_result(envelope, result)
        return result

    def _emit_aip_v3_task_result(self, envelope: NodeInvocationEnvelope, result: NodeInvocationResult) -> None:
        """Emit TASK_RESULT AIP v3 message after local node execution.

        Best-effort: published via NATS if connected, otherwise logged only.
        """
        try:
            import asyncio

            from core.nats_bus import get_nats_bus  # noqa: PLC0415
            from core.schemas.aip_v3 import TaskResultMsg  # noqa: PLC0415

            msg = TaskResultMsg(
                device_id="local",
                task_id=envelope.request_id,
                status="completed" if result.success else "failed",
                result=result.result if isinstance(result.result, dict) else {"value": result.result},
                error=result.error or "",
                duration_ms=result.duration_ms,
                trace_id=envelope.trace_id,
            )
            nats = get_nats_bus()
            if nats.is_usable():
                _bt = asyncio.get_running_loop().create_task(nats.publish_task_result(msg))
                _BACKGROUND_TASKS.add(_bt)
                _bt.add_done_callback(_BACKGROUND_TASKS.discard)
            else:
                logger.debug("AIPV3-LOCAL TASK_RESULT: %s", msg.model_dump_json(exclude_none=True))
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _fail(
        envelope: NodeInvocationEnvelope,
        error: str,
        started: float,
        *,
        node_id: Optional[str] = None,
        eligibility_denial: Optional[Dict[str, Any]] = None,
    ) -> NodeInvocationResult:
        return NodeInvocationResult(
            success=False,
            node_id=node_id or envelope.node_id,
            action=envelope.action,
            request_id=envelope.request_id,
            trace_id=envelope.trace_id,
            error=error,
            duration_ms=(time.time() - started) * 1000.0,
            execution_mode=envelope.execution_domain,
            execution_source=envelope.invocation_source.value,
            eligibility_denial=eligibility_denial,
        )


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_executor_singleton: Optional[UnifiedNodeExecutor] = None


def get_unified_node_executor() -> UnifiedNodeExecutor:
    """Return the module-level :class:`UnifiedNodeExecutor` singleton."""
    global _executor_singleton
    if _executor_singleton is None:
        _executor_singleton = UnifiedNodeExecutor()
    return _executor_singleton


# ---------------------------------------------------------------------------
# Convenience entry-point
# ---------------------------------------------------------------------------


async def invoke_node(
    node_id: str,
    action: str,
    params: Optional[Dict[str, Any]] = None,
    *,
    invocation_source: InvocationSource = InvocationSource.UNKNOWN,
    request_id: Optional[str] = None,
    trace_id: Optional[str] = None,
    task_id: Optional[str] = None,
    session_id: Optional[str] = None,
    route_mode: str = "local",
    timeout_ms: float = 30_000.0,
    ui_graph: Optional[Dict[str, Any]] = None,
) -> NodeInvocationResult:
    """Convenience wrapper: build an envelope and call the unified executor.

    This is the preferred single call-site for all code that needs to execute
    a local node action.  It constructs a :class:`NodeInvocationEnvelope`
    with all tracing fields populated and delegates to
    :class:`UnifiedNodeExecutor`.

    Parameters
    ----------
    node_id:
        The node directory name (e.g. ``"Node_01_OneAPI"``).  Partial names
        such as ``"Node_01"`` are accepted and resolved via fuzzy matching.
    action:
        The action string forwarded to the node's ``execute`` method.
    params:
        Keyword parameters dict forwarded to the node.
    invocation_source:
        Which subsystem is initiating this call.  Used in logs and traces.
    request_id / trace_id / task_id / session_id:
        Caller-supplied IDs for correlation.  Auto-generated when omitted.
    route_mode:
        Routing hint stored in the envelope (default ``"local"``).
    timeout_ms:
        Execution timeout in milliseconds (default 30 000 ms).
    """
    envelope = NodeInvocationEnvelope(
        node_id=node_id,
        action=action,
        params=params or {},
        invocation_source=invocation_source,
        route_mode=route_mode,
        timeout_ms=timeout_ms,
        ui_graph=ui_graph,
    )
    if request_id is not None:
        envelope.request_id = request_id
    if trace_id is not None:
        envelope.trace_id = trace_id
    if task_id is not None:
        envelope.task_id = task_id
    if session_id is not None:
        envelope.session_id = session_id

    # 关键:此前这里是个【裸 return】(返回 None)——invoke_node 号称"所有本地节点
    # 执行的唯一首选入口",却对每一次调用都返回 None(REST /nodes/call、命令路由、
    # OpenClawd 工具派发、能力分发器全部拿到 None)。补上真正的委派。
    #
    # 观测(未激活时零成本 no-op):invoke_node 是【所有】本地节点执行的唯一入口(in-process
    # ReAct / REST / 命令路由 / worker 都经此),故在此开一个 span 即覆盖全路径,把 bespoke
    # trace_id 作为属性带上以便在 OTel 后端关联。默认无条件开(GALAXY_OTEL_ENABLED=0 才关)。
    # 未装 opentelemetry 时仍是纯 no-op、零开销。
    from core.otel_tracing import record_exception, set_attribute, start_span

    with start_span(
        "galaxy.node.invoke",
        {
            "galaxy.trace_id": envelope.trace_id,
            "galaxy.task_id": envelope.task_id,
            "galaxy.node_id": node_id,
            "galaxy.action": action,
            "galaxy.invocation_source": getattr(invocation_source, "value", str(invocation_source)),
        },
    ) as _span:
        try:
            _res = await get_unified_node_executor().execute(envelope)
            set_attribute(_span, "galaxy.success", bool(getattr(_res, "success", False)))
            return _res
        except Exception as _exc:  # noqa: BLE001 — 追踪不改变异常传播语义
            record_exception(_span, _exc)
            raise
