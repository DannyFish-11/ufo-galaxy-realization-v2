#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
core/node_invocation_governance.py
====================================
PR-11: Enforce Governance Eligibility at Invocation Time.

This module is the **canonical authority** for governance eligibility checks
at *invocation time* — i.e. the gate that runs inside
:class:`~core.node_invocation.UnifiedNodeExecutor` before any node is loaded
or executed.

Background
----------
PR-6 (:mod:`core.node_governance_runtime`) introduced runtime governance as a
real filter at *capability/tool-surface exposure* time: archived, deprecated,
unhealthy, and readiness-gap nodes are excluded from what callers can *see*.

However, a node hidden from capability surfaces could still be *directly invoked*
by a caller that already knew the ``node_id``, because the unified executor
(:func:`~core.node_invocation.invoke_node`) did not consult governance before
executing.  PR-11 closes this gap.

Design
------
When :meth:`~core.node_invocation.UnifiedNodeExecutor.execute` receives an
invocation envelope it now performs the following gate **before** loading or
executing the node:

1. Look up the node in :class:`~core.nodes.node_fabric_registry.NodeFabricRegistry`.
2. If the node **is registered**, call
   :func:`~core.node_governance_runtime.evaluate_node_governance_eligibility`
   on the registry record.  If the decision is ``eligible=False``, deny the
   invocation and return a structured :class:`~core.node_invocation.NodeInvocationResult`
   with ``success=False`` and an ``eligibility_denial`` diagnostic payload.
3. If the node is **not registered** in the fabric registry, execution proceeds
   under a "unregistered/unmanaged node" warning — this preserves backward
   compatibility for nodes loaded directly from the filesystem that have not yet
   been enrolled in the managed registry.  The result carries a diagnostic
   ``governance_status=unregistered_unmanaged`` tag.
4. If the invocation envelope carries
   ``governance_override=NodeInvocationGovernanceOverride.COMPAT_INTERNAL``,
   the governance gate is bypassed entirely.  This path is explicitly auditable
   via structured log output and the ``execution_source`` field in the result.
   It MUST NOT be used by any canonical callsite.

Sentinels
---------
All sentinel constants are machine-checkable strings exported for use by
external verifiers (e.g. ``core/routes/projection.py``)::

    NODE_INVOCATION_GOVERNANCE_IS_AUTHORITY
    NODE_INVOCATION_GOVERNANCE_PR11_SENTINEL
    GOVERNANCE_GATE_ENFORCED_AT_INVOCATION_TIME_POLICY
    INELIGIBLE_NODES_CANNOT_BE_CANONICALLY_INVOKED_POLICY
    INVOCATION_DENIAL_CARRIES_STRUCTURED_DIAGNOSTICS_POLICY
    OVERRIDE_PATH_IS_EXPLICIT_AUDITABLE_NON_CANONICAL_POLICY
    UNREGISTERED_NODES_PROCEED_WITH_UNMANAGED_WARNING_POLICY

Public API
----------
Enums::

    NodeInvocationGovernanceOverride

Dataclass::

    NodeInvocationGovernanceDecision

Functions::

    evaluate_invocation_governance(node_id, *, registry=None, governor=None, heartbeat_ttl=60.0)
    build_invocation_denial_diagnostics(decision)
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional

logger = logging.getLogger("Galaxy.NodeInvocation.Governance")

# Module-level optional import for NodeFabricRegistry singleton access.
# Imported here so that tests can patch `core.node_invocation_governance.get_node_fabric_registry`.
try:
    from core.nodes.node_fabric_registry import get_node_fabric_registry  # noqa: F401
except ImportError:
    get_node_fabric_registry = None  # type: ignore[assignment]

# ===========================================================================
# Authority sentinels
# ===========================================================================

NODE_INVOCATION_GOVERNANCE_IS_AUTHORITY: str = (
    "NODE_INVOCATION_GOVERNANCE::PR11_AUTHORITY_V1: "
    "core/node_invocation_governance.py is the canonical authority for "
    "governance eligibility enforcement at node *invocation* time.  "
    "UnifiedNodeExecutor.execute() MUST consult this module before loading "
    "or executing any node.  Governance-ineligible nodes (archived, "
    "deprecated, unhealthy, readiness-gap) are denied canonical invocation "
    "with a structured diagnostic payload.  The only permitted bypass is the "
    "explicitly-scoped COMPAT_INTERNAL override path, which is non-canonical "
    "and fully auditable."
)

NODE_INVOCATION_GOVERNANCE_PR11_SENTINEL: str = "NODE_INVOCATION_GOVERNANCE::PR11_SENTINEL_V1"

# ===========================================================================
# Policy sentinels
# ===========================================================================

GOVERNANCE_GATE_ENFORCED_AT_INVOCATION_TIME_POLICY: str = (
    "NODE_INVOCATION_GOVERNANCE::GATE_AT_INVOCATION_POLICY_V1: "
    "Governance eligibility is enforced at invocation time, not only at "
    "capability/tool-surface exposure time.  UnifiedNodeExecutor.execute() "
    "consults NodeFabricRegistry and evaluate_node_governance_eligibility() "
    "before loading or running any node on the canonical path."
)

INELIGIBLE_NODES_CANNOT_BE_CANONICALLY_INVOKED_POLICY: str = (
    "NODE_INVOCATION_GOVERNANCE::INELIGIBLE_NOT_INVOCABLE_POLICY_V1: "
    "A node that is governance-ineligible (archived, deprecated, unhealthy, "
    "or readiness-gap) cannot be executed through canonical node invocation "
    "paths, even if the caller supplies a known node_id directly.  "
    "Canonical invocation denial is enforced identically to canonical "
    "exposure exclusion."
)

INVOCATION_DENIAL_CARRIES_STRUCTURED_DIAGNOSTICS_POLICY: str = (
    "NODE_INVOCATION_GOVERNANCE::DENIAL_DIAGNOSTICS_POLICY_V1: "
    "When canonical invocation is denied due to governance ineligibility, "
    "the returned NodeInvocationResult carries a structured diagnostic payload "
    "under the 'eligibility_denial' key.  The payload includes node_id, "
    "exclusion_reasons, diagnostic_context, and governor_consulted so that "
    "callers and operators can understand exactly why execution was refused."
)

OVERRIDE_PATH_IS_EXPLICIT_AUDITABLE_NON_CANONICAL_POLICY: str = (
    "NODE_INVOCATION_GOVERNANCE::OVERRIDE_AUDITABLE_POLICY_V1: "
    "The only permitted bypass of the invocation-time governance gate is "
    "NodeInvocationGovernanceOverride.COMPAT_INTERNAL.  This path is "
    "explicitly logged at WARNING level, reflected in the result's "
    "execution_source field, and MUST NOT be used by canonical callsites.  "
    "It exists solely for tightly-scoped internal compatibility transitions."
)

UNREGISTERED_NODES_PROCEED_WITH_UNMANAGED_WARNING_POLICY: str = (
    "NODE_INVOCATION_GOVERNANCE::UNREGISTERED_UNMANAGED_POLICY_V1: "
    "Nodes that are not enrolled in NodeFabricRegistry cannot have their "
    "governance eligibility evaluated.  Such nodes are allowed to proceed "
    "under a WARNING-level log message and are tagged with "
    "governance_status=unregistered_unmanaged in the invocation result.  "
    "This preserves backward compatibility for filesystem-only nodes that "
    "have not yet been enrolled in managed runtime governance."
)

# PR-15 (node track) — Activation context enrichment sentinels

ACTIVATION_CONTEXT_EVALUATED_WITHIN_GOVERNANCE_GATE_SENTINEL: str = (
    "NODE_INVOCATION_GOVERNANCE::ACTIVATION_CONTEXT_WITHIN_GATE_PR15_V1: "
    "evaluate_invocation_governance() now includes node activation-context "
    "evaluation (PR-15 node track) as a secondary enrichment layer *inside* "
    "the canonical invocation gate.  Activation-context evaluation is invoked "
    "after governance eligibility is confirmed.  DORMANT nodes and "
    "TOPOLOGY_CONDITIONAL nodes without topology connectivity are denied with "
    "governance_status='activation_context_blocked' and a structured "
    "activation_context_denial payload in diagnostic_context."
)

ACTIVATION_CONTEXT_DENIAL_IS_DISTINCT_FROM_GOVERNANCE_DENIAL_SENTINEL: str = (
    "NODE_INVOCATION_GOVERNANCE::ACTIVATION_CONTEXT_DENIAL_DISTINCT_PR15_V1: "
    "Invocation denials caused by the activation-context layer carry "
    "governance_status='activation_context_blocked' (not 'ineligible_denied') "
    "so that operators and callers can distinguish governance/lifecycle "
    "ineligibility from activation-context readiness blocks."
)

# PR-18: Activation budget narrowing is compatible with hard governance gates.
ACTIVATION_BUDGET_NARROWING_COMPATIBLE_WITH_GOVERNANCE_PR18: str = (
    "NODE_INVOCATION_GOVERNANCE::ACTIVATION_BUDGET_NARROWING_PR18_V1: "
    "evaluate_invocation_governance() accepts an optional activation_budget "
    "parameter (ActivationBudget from core.cognitive.cognitive_activation_budget).  "
    "When present, the budget's breadth_mode and budget_value are recorded in "
    "diagnostic_context as 'activation_budget_context'.  The budget is ADVISORY "
    "only — it does not alter the hard-gate allow/deny decision.  Hard governance "
    "gates remain the sole authority for invocation_allowed."
)

# PR-20: Unified runtime decision observability context is embedded in
# governance diagnostic_context so operators can see task-semantic, budget,
# and memory influence layers alongside the governance allow/deny decision.
RUNTIME_DECISION_OBSERVABILITY_ALIGNED_GOVERNANCE_PR20: str = (
    "NODE_INVOCATION_GOVERNANCE::RUNTIME_DECISION_OBSERVABILITY_PR20_V1: "
    "evaluate_invocation_governance() embeds a compact PR-20 observability "
    "context dict under diagnostic_context['pr20_observability_context'] when "
    "activation_budget, memory_bias, or task_hint parameters are present.  "
    "This context is advisory and does not alter the hard-gate decision."
)


# ===========================================================================
# Override enum
# ===========================================================================


class NodeInvocationGovernanceOverride(str, Enum):
    """Controls whether the invocation-time governance gate is bypassed.

    Attributes
    ----------
    NONE:
        No override — the canonical governance gate runs normally.
    COMPAT_INTERNAL:
        Bypass the governance gate for tightly-scoped internal/compatibility
        purposes.  This path is auditable: it is logged at WARNING level and
        reflected in ``execution_source``.  MUST NOT be used by canonical
        callsites.
    """

    NONE = "none"
    COMPAT_INTERNAL = "compat_internal"


# ===========================================================================
# Decision dataclass
# ===========================================================================


@dataclass
class NodeInvocationGovernanceDecision:
    """Result of an invocation-time governance eligibility check.

    Attributes
    ----------
    node_id:
        The node identifier being evaluated.
    invocation_allowed:
        ``True`` when the node may proceed to execution on the canonical path.
    denial_reasons:
        Ordered list of reason codes explaining why invocation is denied.
        Empty when ``invocation_allowed=True``.
    diagnostic_context:
        Structured human-readable dict with decision details.
    governance_status:
        High-level classification:
        - ``"eligible"`` — node is governance-eligible, invocation allowed.
        - ``"ineligible_denied"`` — node is governance-ineligible, invocation denied.
        - ``"unregistered_unmanaged"`` — node not in registry, proceeds with warning.
        - ``"override_compat_internal"`` — override path; governance gate bypassed.
        - ``"activation_context_blocked"`` — governance-eligible but blocked by
          activation-context layer (DORMANT, topology-unreachable, or missing
          demand context).  See ``diagnostic_context["activation_context_denial"]``
          for details.
    registry_consulted:
        Whether NodeFabricRegistry was consulted during the check.
    governor_consulted:
        Whether NodeLifecycleGovernor was consulted during the check.
    activation_context_status:
        Short summary of the activation-context evaluation outcome.
        - ``"not_evaluated"`` — activation context was not evaluated (override /
          unregistered / governance failure paths).
        - ``"ready"`` — activation-context check passed.
        - ``"blocked_dormant"`` — blocked because policy is DORMANT.
        - ``"blocked_topology_unreachable"`` — blocked because TOPOLOGY_CONDITIONAL
          and node is unreachable.
        - ``"blocked_demand_context_missing"`` — blocked because DEMAND_ACTIVATED
          without demand context.
        - ``"evaluation_error_skipped"`` — activation-context evaluation failed;
          governance decision is based on governance eligibility only.
    activation_context_evaluated:
        Whether the activation-context layer was evaluated for this decision.
    evaluated_at:
        Unix epoch timestamp when this decision was made.
    """

    node_id: str
    invocation_allowed: bool
    denial_reasons: List[str] = field(default_factory=list)
    diagnostic_context: Dict[str, Any] = field(default_factory=dict)
    governance_status: str = "eligible"
    registry_consulted: bool = False
    governor_consulted: bool = False
    activation_context_status: str = "not_evaluated"
    activation_context_evaluated: bool = False
    evaluated_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        """Serialise to a plain dict for logging and result payloads."""
        return {
            "node_id": self.node_id,
            "invocation_allowed": self.invocation_allowed,
            "denial_reasons": list(self.denial_reasons),
            "diagnostic_context": dict(self.diagnostic_context),
            "governance_status": self.governance_status,
            "registry_consulted": self.registry_consulted,
            "governor_consulted": self.governor_consulted,
            "activation_context_status": self.activation_context_status,
            "activation_context_evaluated": self.activation_context_evaluated,
            "evaluated_at": self.evaluated_at,
            "authority": NODE_INVOCATION_GOVERNANCE_IS_AUTHORITY,
        }


# ===========================================================================
# Core gate function
# ===========================================================================


def _declared_class_denial(
    node_id: str, registry_consulted: bool, budget_context: Optional[dict]
) -> Optional["NodeInvocationGovernanceDecision"]:
    """没登记的节点按它**声明的**类别判:不是能力节点就拒(与登记了的节点同一条规则、同样的原因码)。"""
    try:
        from core.node_declared_class import declared_class, why_not_callable  # noqa: PLC0415
        from core.node_governance_runtime import REASON_ARCHIVED, REASON_NON_CAPABILITY_CLASS  # noqa: PLC0415
        from core.nodes.node_fabric_registry import NodeArchitecturalClass  # noqa: PLC0415

        cls = declared_class(node_id)
    except Exception as exc:  # noqa: BLE001 — 判不出类别:照旧放行(与登记表不可用时一致)
        logger.debug("governance gate: declared class unavailable for %s: %s", node_id, exc)
        return None
    if cls is NodeArchitecturalClass.CAPABILITY_NODE:
        return None
    reason = REASON_ARCHIVED if cls is NodeArchitecturalClass.ARCHIVED_NODE else REASON_NON_CAPABILITY_CLASS
    diag: dict = {
        "node_id": node_id,
        "registry_consulted": registry_consulted,
        "declared_class": cls.value,
        "checked_at": time.time(),
        "note": why_not_callable(node_id),
    }
    if budget_context is not None:
        diag["activation_budget_context"] = budget_context
    return NodeInvocationGovernanceDecision(
        node_id=node_id,
        invocation_allowed=False,
        denial_reasons=[reason],
        diagnostic_context=diag,
        governance_status="unregistered_declared_class_excluded",
        registry_consulted=registry_consulted,
        governor_consulted=False,
    )


def evaluate_invocation_governance(
    node_id: str,
    *,
    registry: Optional[Any] = None,
    governor: Optional[Any] = None,
    heartbeat_ttl: float = 60.0,
    override: NodeInvocationGovernanceOverride = NodeInvocationGovernanceOverride.NONE,
    demand_context: Optional[str] = None,
    topology_runtime: Optional[Any] = None,
    activation_budget: Optional[Any] = None,
    memory_bias: Optional[Any] = None,
    task_hint: Optional[str] = None,
) -> NodeInvocationGovernanceDecision:
    """Evaluate whether *node_id* may be invoked on the canonical path.

    Parameters
    ----------
    node_id:
        The node identifier to check.
    registry:
        An optional :class:`~core.nodes.node_fabric_registry.NodeFabricRegistry`
        instance.  When ``None``, the module-level singleton is retrieved via
        :func:`~core.nodes.node_fabric_registry.get_node_fabric_registry`.
    governor:
        An optional :class:`~core.node_lifecycle_governor.NodeLifecycleGovernor`
        instance.  When ``None``, only architectural-class and health rules
        apply (fallback mode as per PR-6 compatibility semantics).
    heartbeat_ttl:
        Heartbeat TTL in seconds forwarded to
        :func:`~core.node_governance_runtime.evaluate_node_governance_eligibility`.
    override:
        When :attr:`NodeInvocationGovernanceOverride.COMPAT_INTERNAL`, the gate
        is bypassed entirely and an auditable override decision is returned.
    demand_context:
        Optional demand context token for ``DEMAND_ACTIVATED`` nodes (PR-15).
        When ``None``, demand-activated nodes will be blocked.
    topology_runtime:
        Optional :class:`~core.network_topology_runtime.NetworkTopologyRuntime`
        instance.  Consulted *only* for ``TOPOLOGY_CONDITIONAL`` nodes (PR-15).
        Has no effect on any other activation policy kind.
    activation_budget:
        PR-18 — Optional :class:`~core.cognitive.cognitive_activation_budget.ActivationBudget`.
        When provided, the budget's ``breadth_mode`` and ``budget_value`` are
        recorded in ``diagnostic_context["activation_budget_context"]`` for
        observability.  The budget is **advisory only** and does NOT change the
        hard-gate allow/deny decision.
    memory_bias:
        PR-20 — Optional :class:`~core.cognitive.memory_bias_layer.MemoryBias`.
        When provided, the bias posture is recorded in the PR-20 observability
        context embedded in ``diagnostic_context["pr20_observability_context"]``.
        Advisory only; does not alter the hard-gate decision.
    task_hint:
        PR-20 — Optional task-semantic hint string (from PR-17 classify_task).
        When provided, recorded in the PR-20 observability context.
        Advisory only; does not alter the hard-gate decision.

    Returns
    -------
    NodeInvocationGovernanceDecision
        Decision record.  ``invocation_allowed=True`` means the node may
        proceed to canonical execution.
    """
    # ------------------------------------------------------------------
    # PR-18: Extract budget context for diagnostics (advisory only)
    # ------------------------------------------------------------------
    _budget_context: Optional[dict] = None
    if activation_budget is not None:
        try:
            _budget_context = {
                "breadth_mode": getattr(activation_budget, "breadth_mode", "unknown"),
                "budget_value": float(getattr(activation_budget, "budget_value", 0.0)),
                "intensity": getattr(activation_budget, "intensity", "unknown"),
                "cognitive_region": getattr(activation_budget, "cognitive_region", "unknown"),
                "influenced_by_budget": bool(getattr(activation_budget, "influenced_by_budget", False)),
                "note": "advisory_only: budget does not alter hard governance decision",
            }
        except Exception as _be:
            logger.debug("governance gate: activation_budget context extraction failed: %s", _be)
            _budget_context = {"error": str(_be), "note": "budget_context_extraction_failed"}

    # ------------------------------------------------------------------
    # PR-20: Extract memory_bias and task_hint for observability context
    # ------------------------------------------------------------------
    _memory_bias_hint: Optional[dict] = None
    if memory_bias is not None:
        try:
            from core.cognitive.memory_bias_layer import build_memory_bias_diagnostics as _build_mbd

            _memory_bias_hint = _build_mbd(memory_bias)
        except Exception:
            try:
                _memory_bias_hint = {
                    "posture": getattr(memory_bias, "posture", "unknown"),
                    "influenced_by_memory": bool(getattr(memory_bias, "influenced_by_memory", False)),
                }
            except Exception as exc:
                logger.debug("Fallback triggered: %s", exc)
                _memory_bias_hint = None
    # ------------------------------------------------------------------
    if override == NodeInvocationGovernanceOverride.COMPAT_INTERNAL:
        logger.warning(
            "governance gate bypassed via COMPAT_INTERNAL override | node_id=%s",
            node_id,
        )
        return NodeInvocationGovernanceDecision(
            node_id=node_id,
            invocation_allowed=True,
            denial_reasons=[],
            diagnostic_context={
                "node_id": node_id,
                "override": override.value,
                "checked_at": time.time(),
                "note": (
                    "Governance gate bypassed via COMPAT_INTERNAL override.  "
                    "This path is non-canonical and auditable."
                ),
            },
            governance_status="override_compat_internal",
            registry_consulted=False,
            governor_consulted=False,
        )

    # ------------------------------------------------------------------
    # Resolve NodeFabricRegistry
    # ------------------------------------------------------------------
    resolved_registry = registry
    if resolved_registry is None:
        try:
            # Use module-level get_node_fabric_registry (patchable in tests)
            _get_reg = get_node_fabric_registry
            if _get_reg is None:
                # Module-level import failed; try inline
                from core.nodes.node_fabric_registry import get_node_fabric_registry as _get_reg  # noqa: PLC0415
            resolved_registry = _get_reg()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "governance gate: could not resolve NodeFabricRegistry for node_id=%s: %s",
                node_id,
                exc,
            )

    # ------------------------------------------------------------------
    # Look up node in registry
    # ------------------------------------------------------------------
    node_info = None
    registry_consulted = False
    if resolved_registry is not None:
        try:
            node_info = resolved_registry.get(node_id)
            registry_consulted = True
            # 从上次运行恢复出来、这次还没人报过活的登记不算数:按没登记走(能在本进程里起)。
            # 否则重启以后,上次登记过的节点反而一直被拒,从没登记过的倒能用
            if (
                node_info is not None
                and getattr(resolved_registry, "is_unconfirmed", lambda _n: False)(node_id) is True
            ):
                node_info = None
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "governance gate: registry lookup failed for node_id=%s: %s",
                node_id,
                exc,
            )

    # ------------------------------------------------------------------
    # Unregistered / unmanaged node — allow with warning
    # ------------------------------------------------------------------
    if node_info is None:
        # 没登记(本进程里起的节点就不登记):健康 / 心跳无从谈起,但**声明的类别**照样算数 ——
        # 旧编排节点、占位节点不走规范调用路径(core/node_declared_class.py)
        _declared_denial = _declared_class_denial(node_id, registry_consulted, _budget_context)
        if _declared_denial is not None:
            return _declared_denial
        logger.debug(
            "governance gate: node_id=%s 不在 NodeFabricRegistry(本进程里起的节点不登记);声明的类别是能力节点,放行",
            node_id,
        )
        _unrg_diag: dict = {
            "node_id": node_id,
            "registry_consulted": registry_consulted,
            "checked_at": time.time(),
            "note": (
                "Node not found in NodeFabricRegistry.  Proceeding as "
                "unregistered/unmanaged.  Governance eligibility not enforced."
            ),
        }
        # PR-18: embed activation budget context even on unregistered path
        if _budget_context is not None:
            _unrg_diag["activation_budget_context"] = _budget_context
        # PR-20: embed observability context on unregistered path
        try:
            from core.runtime_decision_observability import (
                enrich_governance_decision_with_observability as _enrich_gov_obs,
            )

            _enrich_gov_obs(
                _unrg_diag,
                activation_budget_hint=_budget_context,
                memory_bias_hint=_memory_bias_hint,
                task_hint=task_hint,
            )
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)
        return NodeInvocationGovernanceDecision(
            node_id=node_id,
            invocation_allowed=True,
            denial_reasons=[],
            diagnostic_context=_unrg_diag,
            governance_status="unregistered_unmanaged",
            registry_consulted=registry_consulted,
            governor_consulted=False,
        )

    # ------------------------------------------------------------------
    # Resolve governor record if governor is provided
    # ------------------------------------------------------------------
    governor_record = None
    if governor is not None:
        try:
            governor_record = governor.get_record(node_id)
        except Exception as exc:
            logger.debug("Suppressed: %s", exc)

    # ------------------------------------------------------------------
    # Evaluate governance eligibility via PR-6 function
    # ------------------------------------------------------------------
    try:
        from core.node_declared_class import with_declared_class  # noqa: PLC0415
        from core.node_governance_runtime import evaluate_node_governance_eligibility  # noqa: PLC0415

        eligibility = evaluate_node_governance_eligibility(
            with_declared_class(node_info),  # 旧快照里登记错了类别的,按声明判
            governor_record=governor_record,
            heartbeat_ttl=heartbeat_ttl,
        )
    except Exception as exc:  # noqa: BLE001
        # If governance evaluation itself fails, allow execution with a
        # warning rather than silently blocking everything.
        logger.warning(
            "governance gate: eligibility evaluation failed for node_id=%s: %s; "
            "allowing invocation in degraded mode",
            node_id,
            exc,
        )
        return NodeInvocationGovernanceDecision(
            node_id=node_id,
            invocation_allowed=True,
            denial_reasons=[],
            diagnostic_context={
                "node_id": node_id,
                "evaluation_error": str(exc),
                "checked_at": time.time(),
                "note": "Governance evaluation failed; proceeding in degraded mode.",
            },
            governance_status="evaluation_error_degraded",
            registry_consulted=registry_consulted,
            governor_consulted=False,
        )

    # ------------------------------------------------------------------
    # Apply eligibility decision
    # ------------------------------------------------------------------
    if eligibility.eligible:
        # ------------------------------------------------------------------
        # PR-15: Activation-context enrichment layer
        # Evaluate activation-context readiness *inside* the governance gate
        # after governance eligibility is confirmed.
        # ------------------------------------------------------------------
        activation_context_status = "not_evaluated"
        activation_context_evaluated = False
        activation_context_denial: Optional[dict] = None

        try:
            from core.node_activation_context import (  # noqa: PLC0415
                build_activation_context_denial_diagnostics,
                evaluate_node_activation_context,
                get_activation_policy_kind_for_node,
            )

            policy_kind = get_activation_policy_kind_for_node(node_info)
            ac_decision = evaluate_node_activation_context(
                node_id,
                policy_kind,
                demand_context=demand_context,
                topology_runtime=topology_runtime,
            )
            activation_context_evaluated = True

            if not ac_decision.ready:
                # Map denial_reason to activation_context_status
                reason = ac_decision.denial_reason
                if reason == "dormant":
                    activation_context_status = "blocked_dormant"
                elif reason == "topology_unreachable":
                    activation_context_status = "blocked_topology_unreachable"
                elif reason == "demand_context_missing":
                    activation_context_status = "blocked_demand_context_missing"
                else:
                    activation_context_status = f"blocked_{reason}" if reason else "blocked"

                activation_context_denial = build_activation_context_denial_diagnostics(ac_decision)
                denial_diag = dict(eligibility.diagnostic_context)
                denial_diag["activation_context_denial"] = activation_context_denial
                denial_diag["activation_context_status"] = activation_context_status

                logger.warning(
                    "governance gate: BLOCKED by activation context | node_id=%s status=%s",
                    node_id,
                    activation_context_status,
                )
                return NodeInvocationGovernanceDecision(
                    node_id=node_id,
                    invocation_allowed=False,
                    denial_reasons=[f"activation_context:{reason}"],
                    diagnostic_context=denial_diag,
                    governance_status="activation_context_blocked",
                    registry_consulted=registry_consulted,
                    governor_consulted=eligibility.governor_consulted,
                    activation_context_status=activation_context_status,
                    activation_context_evaluated=True,
                )
            else:
                activation_context_status = "ready"
        except Exception as exc:  # noqa: BLE001
            # Activation-context evaluation failure must never silently block
            # invocation.  Fall through with a diagnostic note.
            logger.debug(
                "governance gate: activation-context evaluation failed for node_id=%s: %s; "
                "skipping (governance eligibility used)",
                node_id,
                exc,
            )
            activation_context_status = "evaluation_error_skipped"

        logger.debug(
            "governance gate: ALLOWED | node_id=%s governor_consulted=%s activation_context=%s",
            node_id,
            eligibility.governor_consulted,
            activation_context_status,
        )
        gov_diag = dict(eligibility.diagnostic_context)
        gov_diag["activation_context_status"] = activation_context_status
        # PR-18: embed activation budget context in diagnostics (advisory, does not alter decision)
        if _budget_context is not None:
            gov_diag["activation_budget_context"] = _budget_context
        # PR-20: embed observability context in allowed decision
        try:
            from core.runtime_decision_observability import (
                enrich_governance_decision_with_observability as _enrich_gov_obs,
            )

            _enrich_gov_obs(
                gov_diag,
                activation_budget_hint=_budget_context,
                memory_bias_hint=_memory_bias_hint,
                task_hint=task_hint,
            )
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)
        return NodeInvocationGovernanceDecision(
            node_id=node_id,
            invocation_allowed=True,
            denial_reasons=[],
            diagnostic_context=gov_diag,
            governance_status="eligible",
            registry_consulted=registry_consulted,
            governor_consulted=eligibility.governor_consulted,
            activation_context_status=activation_context_status,
            activation_context_evaluated=activation_context_evaluated,
        )
    else:
        logger.warning(
            "governance gate: DENIED | node_id=%s reasons=%s",
            node_id,
            eligibility.exclusion_reasons,
        )
        _denied_diag = dict(eligibility.diagnostic_context)
        # PR-18: embed activation budget context in denied decision diagnostics (advisory)
        if _budget_context is not None:
            _denied_diag["activation_budget_context"] = _budget_context
        # PR-20: embed observability context in denied decision
        try:
            from core.runtime_decision_observability import (
                enrich_governance_decision_with_observability as _enrich_gov_obs,
            )

            _enrich_gov_obs(
                _denied_diag,
                activation_budget_hint=_budget_context,
                memory_bias_hint=_memory_bias_hint,
                task_hint=task_hint,
            )
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)
        return NodeInvocationGovernanceDecision(
            node_id=node_id,
            invocation_allowed=False,
            denial_reasons=list(eligibility.exclusion_reasons),
            diagnostic_context=_denied_diag,
            governance_status="ineligible_denied",
            registry_consulted=registry_consulted,
            governor_consulted=eligibility.governor_consulted,
            activation_context_status="not_evaluated",
            activation_context_evaluated=False,
        )


# ===========================================================================
# Denial diagnostics helper
# ===========================================================================


def build_invocation_denial_diagnostics(
    decision: NodeInvocationGovernanceDecision,
) -> Dict[str, Any]:
    """Build a structured denial diagnostic payload from a governance decision.

    This payload is embedded in the ``NodeInvocationResult.result`` field
    (under the key ``eligibility_denial``) when invocation is denied, so
    that callers receive actionable, machine-readable information about
    why execution was refused.

    Parameters
    ----------
    decision:
        A :class:`NodeInvocationGovernanceDecision` with
        ``invocation_allowed=False``.

    Returns
    -------
    dict
        Structured denial payload with keys:
        - ``node_id``
        - ``denial_reasons`` — list of exclusion reason codes
        - ``governance_status`` — e.g. ``"ineligible_denied"``
        - ``diagnostic_context`` — per-rule detail from eligibility check
        - ``registry_consulted``
        - ``governor_consulted``
        - ``denied_at``
        - ``sentinel`` — PR-11 authority sentinel
    """
    return {
        "node_id": decision.node_id,
        "denial_reasons": list(decision.denial_reasons),
        "governance_status": decision.governance_status,
        "diagnostic_context": dict(decision.diagnostic_context),
        "registry_consulted": decision.registry_consulted,
        "governor_consulted": decision.governor_consulted,
        "denied_at": time.time(),
        "sentinel": NODE_INVOCATION_GOVERNANCE_PR11_SENTINEL,
    }
