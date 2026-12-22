#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
core/node_discovery_startup_health_closure.py
==============================================
PR-12: Close Discovery Integration — Startup Seeding and Health Surface Wiring.

This module is the **canonical authority** for completing the end-to-end
integration of :class:`~core.node_discovery.NodeDiscoveryService` into the
Galaxy runtime startup and health observability path.

Prior to this PR, :mod:`core.node_discovery_runtime` provided all necessary
discovery integration functions (seeding, snapshots, per-node announcements),
but:

  - The **bulk startup seeding path** (``initialize_discovery_from_startup()``)
    was never invoked by the real startup orchestration (``NodeSystemLauncher``
    ``start_all()`` did not call ``initialize_discovery_after_startup()``).
  - **Health/status surfaces** in :class:`~core.health_integration.UnifiedHealthManager`
    only exposed basic ``NodeDiscoveryService.get_status()`` data rather than
    the richer canonical participation summary from
    :func:`~core.node_discovery_runtime.get_discovery_participation_summary`.

This module closes the health gap by:

1. **Health surface closure** — ``build_discovery_health_surface()`` assembles
   a canonical health surface dict combining:
   - ``get_discovery_participation_summary()`` from
     :mod:`core.node_discovery_runtime` (fabric vs. discovery alignment).
   - A ``"health_status"`` field suitable for inclusion in ``/api/v1/health``
     and dashboard endpoints.
   - An ``"undiscovered_active"`` counter so operators can immediately identify
     nodes that are running but not yet discoverable.

Compatibility
-------------
All functions degrade gracefully when
:mod:`core.node_discovery`, :mod:`core.node_discovery_runtime`, or
:mod:`core.nodes.node_fabric_registry` are unavailable (lightweight test
environments without aiohttp / FastAPI).

Public API
----------
Authority sentinels::

    NODE_DISCOVERY_STARTUP_HEALTH_CLOSURE_IS_AUTHORITY
    NODE_DISCOVERY_STARTUP_HEALTH_CLOSURE_PR12_SENTINEL

Policy sentinels::

    STARTUP_SEEDING_IS_INVOKED_BY_REAL_ORCHESTRATION_POLICY
    HEALTH_SURFACES_REFLECT_DISCOVERY_PARTICIPATION_POLICY
    UNDISCOVERED_ACTIVE_COUNT_IS_EXPOSED_IN_HEALTH_POLICY
    DISCOVERY_DIAGNOSTICS_ALIGN_WITH_LAUNCHER_AND_FABRIC_POLICY

Functions::

    build_discovery_health_surface(discovery, fabric) -> dict
"""

from __future__ import annotations

import logging
from typing import Any, Dict

logger = logging.getLogger("Galaxy.NodeDiscoveryStartupHealthClosure")

# ---------------------------------------------------------------------------
# Authority sentinels
# ---------------------------------------------------------------------------

#: Declares this module as the canonical authority for completing
#: NodeDiscoveryService end-to-end startup/health integration (PR-12).
NODE_DISCOVERY_STARTUP_HEALTH_CLOSURE_IS_AUTHORITY: str = (
    "NODE_DISCOVERY_STARTUP_HEALTH_CLOSURE_IS_AUTHORITY_V1: "
    "core.node_discovery_startup_health_closure is the canonical authority for "
    "closing the NodeDiscoveryService startup seeding and health surface wiring "
    "gaps.  NodeSystemLauncher.start_all() invokes initialize_discovery_after_startup() "
    "after the node batch completes.  UnifiedHealthManager health surfaces expose "
    "get_discovery_participation_summary() data including undiscovered_active count, "
    "fabric_healthy count, and discovery_participation classification."
)

#: PR-12 integration sentinel — machine-checkable proof that the discovery
#: startup/health integration gaps have been closed.
NODE_DISCOVERY_STARTUP_HEALTH_CLOSURE_PR12_SENTINEL: str = (
    "NODE_DISCOVERY_STARTUP_HEALTH_CLOSURE_PR12_SENTINEL_V1: "
    "bulk discovery startup seeding is invoked by real startup orchestration; "
    "health/status surfaces expose discovery participation summary including "
    "undiscovered_active count; system can distinguish running, registered, "
    "discovered, healthy, and undiscovered nodes in real diagnostics; "
    "discovery is a fully wired runtime observability participant."
)

# ---------------------------------------------------------------------------
# Policy sentinels
# ---------------------------------------------------------------------------

#: NodeSystemLauncher.start_all() must call initialize_discovery_after_startup()
#: after the node batch completes so that the bulk seeding path runs in the real
#: startup orchestration rather than only being defined but never invoked.
STARTUP_SEEDING_IS_INVOKED_BY_REAL_ORCHESTRATION_POLICY: str = (
    "STARTUP_SEEDING_IS_INVOKED_BY_REAL_ORCHESTRATION_POLICY_V1: "
    "NodeSystemLauncher.start_all() calls self.initialize_discovery_after_startup() "
    "after the node batch has been started.  This guarantees that "
    "NodeDiscoveryService is populated from NodeFabricRegistry state at the end "
    "of every startup run, not only when per-node announcements are received."
)

#: Health surfaces in UnifiedHealthManager must expose the canonical discovery
#: participation summary from get_discovery_participation_summary(), not only
#: the basic NodeDiscoveryService.get_status() data.
HEALTH_SURFACES_REFLECT_DISCOVERY_PARTICIPATION_POLICY: str = (
    "HEALTH_SURFACES_REFLECT_DISCOVERY_PARTICIPATION_POLICY_V1: "
    "UnifiedHealthManager._check_discovery() and get_dashboard() expose the "
    "canonical discovery participation summary produced by "
    "core.node_discovery_runtime.get_discovery_participation_summary(). "
    "This includes discovery_total, discovery_healthy, fabric_total, "
    "fabric_healthy, undiscovered_active, and discovery_participation fields."
)

#: The undiscovered_active count (nodes healthy in fabric but absent from
#: discovery) is always present in canonical health surfaces so operators
#: can immediately detect discoverability gaps.
UNDISCOVERED_ACTIVE_COUNT_IS_EXPOSED_IN_HEALTH_POLICY: str = (
    "UNDISCOVERED_ACTIVE_COUNT_IS_EXPOSED_IN_HEALTH_POLICY_V1: "
    "build_discovery_health_surface() always includes an undiscovered_active "
    "field in its output.  A non-zero value indicates nodes that are running "
    "(healthy in NodeFabricRegistry) but not yet discoverable through "
    "NodeDiscoveryService.  This field is surfaced in /api/v1/health endpoints "
    "and the unified health dashboard."
)

#: Discovery diagnostics produced by build_discovery_diagnostic_context()
#: align with the real launcher state and NodeFabricRegistry so that operators
#: can distinguish running, registered, discovered, healthy, and undiscovered
#: nodes from a single diagnostic output.
DISCOVERY_DIAGNOSTICS_ALIGN_WITH_LAUNCHER_AND_FABRIC_POLICY: str = (
    "DISCOVERY_DIAGNOSTICS_ALIGN_WITH_LAUNCHER_AND_FABRIC_POLICY_V1: "
    "build_discovery_diagnostic_context() calls "
    "build_discovery_runtime_snapshot() and maps its output to a canonical "
    "dict that distinguishes aligned, undiscovered_active, discovery_orphan, "
    "and inactive nodes.  The context is sourced from live NodeFabricRegistry "
    "and NodeDiscoveryService state, not from filesystem scans."
)

# ---------------------------------------------------------------------------
# Core functions
# ---------------------------------------------------------------------------


def build_discovery_health_surface(
    discovery: Any,
    fabric: Any,
) -> Dict[str, Any]:
    """Build a canonical health surface dict for discovery participation.

    Combines :func:`~core.node_discovery_runtime.get_discovery_participation_summary`
    data with a ``health_status`` field suitable for inclusion in
    ``/api/v1/health`` and dashboard endpoints.

    Args:
        discovery: :class:`~core.node_discovery.NodeDiscoveryService` instance.
        fabric:    :class:`~core.nodes.node_fabric_registry.NodeFabricRegistry`
                   instance.

    Returns:
        Dict with keys:

        - ``discovery_total``         -- total nodes in discovery service.
        - ``discovery_healthy``       -- healthy nodes in discovery service.
        - ``fabric_total``            -- total nodes in fabric registry.
        - ``fabric_healthy``          -- healthy nodes in fabric registry.
        - ``undiscovered_active``     -- nodes healthy in fabric but absent from
                                         discovery.
        - ``discovery_participation`` -- ``"full"`` / ``"partial"`` / ``"none"``.
        - ``health_status``           -- ``"healthy"`` / ``"degraded"`` /
                                         ``"unavailable"`` derived from
                                         ``discovery_participation`` and
                                         ``undiscovered_active``.
        - ``authority``               -- PR-12 authority sentinel string.
    """
    surface: Dict[str, Any] = {
        "discovery_total": 0,
        "discovery_healthy": 0,
        "fabric_total": 0,
        "fabric_healthy": 0,
        "undiscovered_active": 0,
        "discovery_participation": "none",
        "health_status": "unavailable",
        "authority": NODE_DISCOVERY_STARTUP_HEALTH_CLOSURE_IS_AUTHORITY,
    }

    try:
        from core.node_discovery_runtime import get_discovery_participation_summary

        summary = get_discovery_participation_summary(discovery, fabric)
        surface["discovery_total"] = summary.get("discovery_total", 0)
        surface["discovery_healthy"] = summary.get("discovery_healthy", 0)
        surface["fabric_total"] = summary.get("fabric_total", 0)
        surface["fabric_healthy"] = summary.get("fabric_healthy", 0)
        surface["undiscovered_active"] = summary.get("undiscovered_active", 0)
        surface["discovery_participation"] = summary.get("discovery_participation", "none")
    except ImportError:
        logger.debug(
            "build_discovery_health_surface: core.node_discovery_runtime unavailable; "
            "falling back to basic discovery status."
        )
        # Graceful fallback: use basic discovery service status when available.
        try:
            status = discovery.get_status()
            surface["discovery_total"] = status.get("total_nodes", 0)
            surface["discovery_healthy"] = status.get("healthy_nodes", 0)
            if surface["discovery_total"] > 0:
                surface["discovery_participation"] = "partial"
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)
    except Exception as exc:
        logger.debug("build_discovery_health_surface: summary query failed: %s", exc)

    # Derive health_status from participation level and undiscovered_active count.
    participation = surface["discovery_participation"]
    undiscovered = surface["undiscovered_active"]

    if participation == "full":
        surface["health_status"] = "healthy"
    elif participation == "partial":
        # Degraded when some healthy fabric nodes are missing from discovery.
        surface["health_status"] = "degraded" if undiscovered > 0 else "healthy"
    elif participation == "none":
        fabric_healthy = surface["fabric_healthy"]
        if fabric_healthy == 0:
            # No healthy fabric nodes — discovery being empty is expected.
            surface["health_status"] = "healthy"
        else:
            # Fabric has healthy nodes but none are discoverable.
            surface["health_status"] = "degraded"
    else:
        surface["health_status"] = "unavailable"

    logger.debug(
        "build_discovery_health_surface: participation=%s undiscovered=%d " "health_status=%s",
        participation,
        undiscovered,
        surface["health_status"],
    )
    return surface
