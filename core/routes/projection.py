"""core/routes/projection.py —— 运行时状态的只读投影。

``GET /api/v1/projection/runtime`` 给桌面端一份轻量的当前状态;连续体或拓扑层不在时返回最小的有效投影,不报错。
:func:`_assemble_policy_alignment_payload` 给派发用(``core/runtime/source_dispatch_orchestrator.py``)。
只读:不写状态、不发指令。
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any, Dict, Optional, Tuple

if TYPE_CHECKING:  # pragma: no cover
    from core.continuum.types import ContinuumState

from fastapi import APIRouter
from fastapi.responses import JSONResponse

logger = logging.getLogger("Galaxy.Routes.Projection")


def create_router(service_manager=None, config=None) -> APIRouter:  # noqa: ARG001
    """Create and return the projection router.

    The ``service_manager`` and ``config`` parameters follow the same
    convention used by all other ``core/routes/`` modules and are accepted
    (but not required) to allow uniform registration in ``core/api_routes.py``.
    """
    router = APIRouter()

    # ------------------------------------------------------------------
    # GET /api/v1/projection/runtime
    # ------------------------------------------------------------------

    @router.get("/api/v1/projection/runtime")
    async def get_runtime_projection() -> JSONResponse:
        """Return the current RuntimeProjection as JSON.

        This endpoint is **read-only**.  It assembles a
        :class:`~core.projection.RuntimeProjection` from the live
        ``ContinuumState`` (and optionally the ``TopologyRoutePlan`` if
        the model topology layer has been initialised) and returns a
        stable JSON payload.

        Response schema
        ---------------
        See :class:`~core.projection.RuntimeProjection` for the full field
        reference.  Every field maps directly to a surface in the status board:

        - ``tri_state_phase``        → PhaseSurface
        - ``runtime_domain``         → DomainSurface
        - ``primary_model_id``       → TopologySurface
        - ``support_model_ids``      → TopologySurface
        - ``active_weights``         → TopologySurface
        - ``active_device_ids``      → DeviceSurface
        - ``execution_stage``        → DeviceSurface
        - ``presence_intensity``     → MetricsSurface
        - ``coherence``              → MetricsSurface
        - ``collapse_tendency``      → MetricsSurface
        - ``retreat_tendency``       → MetricsSurface
        """
        payload = _assemble_projection()
        payload.setdefault("projection_surface_role", "runtime_lightweight")
        payload.setdefault("board_facing_default", False)
        return JSONResponse(content=payload)

    return router


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _assemble_projection() -> Dict[str, Any]:
    """Assemble a projection dict from live runtime state.

    Always returns a valid dict.  Individual sub-components (continuum, topology)
    are optional; missing components fall back to safe defaults so that the
    status board is never blocked by a partially initialised system.

    Import errors (e.g. missing optional transitive dependencies) are caught
    and result in the minimal fallback payload rather than a 500 error.
    """
    try:
        from core.continuum.types import ContinuumPhase, ContinuumState  # noqa: F401
        from core.projection import build_runtime_projection
    except Exception as exc:
        logger.warning("Projection imports unavailable, returning minimal payload: %s", exc)
        return _minimal_fallback_payload()

    # --- 1. Continuum state ------------------------------------------------
    continuum_state, continuum_source, continuum_is_live_runtime = _get_continuum_state_with_source()
    if not continuum_is_live_runtime:
        payload = _minimal_fallback_payload()
        payload["projection_authority_context"] = {
            "continuum_source": continuum_source,
            "continuum_is_live_runtime": False,
            "runtime_state_anchor": "not_live_runtime",
        }
        return payload

    # --- 2. Optional topology route plan -----------------------------------
    route_plan = _get_route_plan(continuum_state)

    # --- 3. Optional execution summary ------------------------------------
    execution_summary = _get_execution_summary()

    # --- 4. Build and serialise -------------------------------------------
    try:
        if continuum_state is None:
            return _minimal_fallback_payload()
        projection = build_runtime_projection(
            continuum_state=continuum_state,
            route_plan=route_plan,
            execution_summary=execution_summary,
            timestamp=time.time(),
        )
        payload = projection.to_dict()
    except Exception as exc:  # pragma: no cover
        logger.warning("Projection assembly failed, returning minimal payload: %s", exc)
        return _minimal_fallback_payload()

    # --- 5. PR-514: Enrich with canonical runtime authority (GAP-512-003, GAP-512-005) ---
    # ProjectionSurfaceBridge.enrich_runtime_projection() reads OperatorSurface
    # (canonical operator inspection authority) and other runtime layers, adding
    # active_task_count, executor_count, operator_snapshot_dict, etc. without
    # overwriting projection-derived fields.
    try:
        from core.authority_conflict_elimination import (
            enrich_projection_with_runtime_authority,
        )

        payload = enrich_projection_with_runtime_authority(payload)
    except Exception as exc:
        logger.warning("_assemble_projection: runtime enrichment failed: %s", exc)

    payload["projection_authority_context"] = {
        "continuum_source": continuum_source,
        "continuum_is_live_runtime": True,
        "runtime_state_anchor": "live_runtime",
    }
    return payload


def _get_continuum_state():
    """Return current continuum state for backward-compatible callers.

    Returns a synthetic formless state when no live runtime source is available.
    """
    state, _, _ = _get_continuum_state_with_source()
    return state


def _get_continuum_state_with_source() -> Tuple[Optional["ContinuumState"], str, bool]:
    """Return ``(state, source, is_live_runtime)`` for projection assembly.

    ``state`` is a live/synthetic ContinuumState when available, otherwise ``None``.

    ``source`` is one of:
    - ``"cognitive_field_engine"``
    - ``"desktop_presence_runtime"``
    - ``"synthetic_formless_fallback"``
    - ``"unavailable"``

    ``is_live_runtime`` is ``True`` only when state is read from active runtime
    producers (cognitive field engine or desktop presence runtime); synthetic or
    unavailable fallbacks are always ``False``.
    """
    try:
        # Try the cognitive field engine first (Block-3 integration).
        from core.cognitive.cognitive_field_engine import get_cognitive_field_engine

        engine = get_cognitive_field_engine()
        if engine is not None and hasattr(engine, "get_continuum_state"):
            state = engine.get_continuum_state()
            if state is not None:
                return state, "cognitive_field_engine", True
    except Exception as exc:
        logger.warning("Exception suppressed: %s", exc)

    try:
        # Fallback: desktop presence runtime if available.
        from core.desktop_presence_runtime import get_desktop_presence_runtime

        runtime = get_desktop_presence_runtime()
        if runtime is not None and hasattr(runtime, "get_continuum_state"):
            state = runtime.get_continuum_state()
            if state is not None:
                return state, "desktop_presence_runtime", True
    except Exception as exc:
        logger.warning("Exception suppressed: %s", exc)

    try:
        # Final fallback: minimal silent state so the board always renders.
        from core.continuum.types import ContinuumPhase, ContinuumState

        return ContinuumState(phase=ContinuumPhase.FORMLESS), "synthetic_formless_fallback", False
    except Exception:
        return None, "unavailable", False


def _get_route_plan(continuum_state):
    """Return the current TopologyRoutePlan, or None if topology is not ready.

    目前恒为 None。此前这里调 ``ProviderInventory.from_config()``，那个方法不存在、异常被吞，结果同样恒为
    None —— 现在把这件事写明，不再留一个必然抛错的调用。

    **刻意没有改去调 ``build_inventory_from_config_authority()``**：它读的是 ``runtime/config.json`` 的
    provider 维度，而那几维在运行时没有读取方、是座孤岛（``tests/test_config_json_dims_have_no_runtime_reader.py``
    钉着这个事实）。把它接进只读视图，等于让面板拿一份没有任何运行时遵守的数据当事实。
    要有路由计划，得先有"从运行中的路由器构造清单"的来源。
    """
    return None


def _get_execution_summary() -> Optional[Any]:
    """Return an ExecutionSummary if execution context is available."""
    try:
        from core.projection import ExecutionSummary

        try:
            from core.unified.device_manager import UnifiedDeviceManager

            udm = UnifiedDeviceManager.get_instance()
            if udm is None:
                return None
            online = udm.get_online_devices() if hasattr(udm, "get_online_devices") else []
            device_ids = [d.device_id for d in online] if online else []
            return ExecutionSummary(active_device_ids=device_ids)
        except Exception:
            return None
    except Exception:
        return None


def _minimal_fallback_payload() -> Dict[str, Any]:
    """Return a minimal valid projection payload for failure cases."""
    return {
        "tri_state_phase": "silent",
        "runtime_domain": None,
        "presence_intensity": None,
        "coherence": None,
        "collapse_tendency": None,
        "retreat_tendency": None,
        "primary_model_id": None,
        "support_model_ids": [],
        "active_weights": {},
        "route_reason": None,
        "active_device_ids": [],
        "execution_stage": None,
        "current_task_summary": None,
        "timestamp": time.time(),
        "projection_authority_context": {
            "continuum_source": "fallback_payload",
            "continuum_is_live_runtime": False,
            "runtime_state_anchor": "not_live_runtime",
        },
    }


def _assemble_policy_alignment_payload() -> Dict[str, Any]:
    """Assemble and return the execution policy alignment surface payload (PR-28).

    Builds the projection governance summary (PR-26), the runtime governance
    snapshot (PR-27), and then assembles the execution policy alignment surface
    (PR-28) from all available runtime inputs.  Always returns a valid
    serialisable dict; individual component failures result in graceful defaults
    rather than errors.
    """
    try:
        from core.policy.alignment_surface import build_execution_policy_alignment_surface

        # Get projection governance (PR-26)
        proj_gov = None
        try:
            from core.projection.assembly_governance import assemble_projection_governance

            continuum_state = _get_continuum_state()
            proj_gov = assemble_projection_governance(
                intent_profile=None,
                readiness_result=None,
                fallback_trace=None,
                execution_trace_envelope=None,
                state_continuum=continuum_state,
            )
        except Exception as exc:
            logger.warning("Policy alignment: projection governance unavailable: %s", exc)

        # Get runtime governance snapshot (PR-27)
        runtime_snapshot = None
        try:
            from core.runtime_governance.snapshot import assemble_runtime_governance_snapshot

            runtime_snapshot = assemble_runtime_governance_snapshot(
                projection_governance=proj_gov,
            )
        except Exception as exc:
            logger.warning("Policy alignment: runtime governance snapshot unavailable: %s", exc)

        # Resolve tri_state_phase / runtime_domain from live continuum state
        tri_state_phase: Optional[str] = None
        runtime_domain: Optional[str] = None
        try:
            cs = _get_continuum_state()
            if cs is not None:
                if isinstance(cs, dict):
                    tri_state_phase = cs.get("tri_state_phase")
                    runtime_domain = cs.get("runtime_domain")
                else:
                    phase = getattr(cs, "tri_state_phase", None)
                    domain = getattr(cs, "runtime_domain", None)
                    if phase is not None:
                        tri_state_phase = phase.value if hasattr(phase, "value") else str(phase)
                    if domain is not None:
                        runtime_domain = domain.value if hasattr(domain, "value") else str(domain)
        except Exception as exc:
            logger.warning("Policy alignment: failed to resolve phase/domain: %s", exc)

        alignment = build_execution_policy_alignment_surface(
            runtime_governance_snapshot=runtime_snapshot,
            projection_governance=proj_gov,
            tri_state_phase=tri_state_phase,
            runtime_domain=runtime_domain,
        )
        return alignment.to_dict()

    except Exception as exc:
        logger.warning("Policy alignment assembly failed, returning minimal payload: %s", exc)
        import uuid

        return {
            "alignment_id": str(uuid.uuid4()),
            "trace_id": None,
            "runtime_session_id": None,
            "tri_state_phase": None,
            "runtime_domain": None,
            "aligned": False,
            "blocked": False,
            "degraded": True,
            "confirmation_required": False,
            "policy_posture": "unknown",
            "runtime_policy_summary": {"dimension": "runtime_policy", "available": False},
            "readiness_policy_summary": {"dimension": "readiness_policy", "available": False},
            "fallback_policy_summary": {"dimension": "fallback_policy", "available": False},
            "dispatch_policy_summary": {"dimension": "dispatch_policy", "available": False},
            "projection_policy_summary": {"dimension": "projection_policy", "available": False},
            "mismatches": [],
            "alignment_hints": {
                "can_execute_locally": False,
                "can_expand_cross_device": False,
                "is_confirmation_gated": False,
                "is_blocked": False,
                "is_degraded": True,
                "preferred_domain": None,
                "effective_action_level": "observe",
                "alignment_confidence": 0.0,
                "policy_posture": "unknown",
                "hint_source": "empty",
            },
            "timestamp": time.time(),
        }
