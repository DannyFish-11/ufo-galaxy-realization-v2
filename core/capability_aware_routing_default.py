#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
core/capability_aware_routing_default.py
==========================================
Capability-aware routing as the default main path.

Problem addressed
-----------------
Prior to this module, capability-aware routing was only activated when callers
explicitly declared ``required_capabilities``.  When a cross-device dispatch
carried an explicit ``device_id`` but no ``required_capabilities``, the
capability gate was silently skipped — ``device_id`` became the effective
routing decision rather than capability-driven participant selection.

This introduced three structural gaps:

1. Android capability declarations did not become true decision factors in
   the default dispatch main path.
2. The system defaulted to "hard-coded target dispatch" rather than
   "capability-driven intelligent selection".
3. Capability mismatch remained warning-only rather than a routing constraint.

This module closes those gaps by:

1. Declaring **capability-aware routing as the default main path** via policy
   sentinels and enforcement machinery.
2. Making explicit ``device_id`` the **exception path** (override / debug /
   forced routing scenarios), not the default dispatch mechanism.  Exception-
   path requests still run the capability gate.
3. Declaring capability mismatch as a **routing constraint** — the system
   must reroute to a capable alternative or produce a structured rejection,
   never silently proceed with an incapable device.
4. Providing :func:`infer_dispatch_capabilities`, which the canonical dispatch
   paths use to fill in requirements the caller omitted.

Design principles
-----------------
- **Default ON** — capability-aware routing runs on every cross-device dispatch
  regardless of whether ``required_capabilities`` is declared.  Capability
  inference from the tool/command name fills the gap when the caller omits
  explicit requirements.
- **Explicit routing is the exception** — passing an explicit ``device_id``
  moves the request to an override path that still runs the capability gate.
- **Mismatch is a constraint** — a capability mismatch produces a structured
  routing decision (reroute to capable alternative, or reject) rather than a
  warning log entry.
- **Additive only** — does not modify ``capability_routing_gate``,
  ``mainline_routing_enforcement``, or ``capability_enforcement_hardener``.

Public API
----------
Sentinels::

    CAPABILITY_AWARE_ROUTING_DEFAULT_AUTHORITY
    CAPABILITY_AWARE_ROUTING_IS_DEFAULT_MAINLINE_POLICY
    EXPLICIT_DEVICE_ID_IS_EXCEPTION_PATH_POLICY
    CAPABILITY_MISMATCH_IS_ROUTING_CONSTRAINT_POLICY

Enumerations::

    CapabilityRoutingOutcome

Data class::

    CapabilityAwareRoutingDecision

Functions::

    infer_dispatch_capabilities(tool_name) -> List[str]
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import List

logger = logging.getLogger("Galaxy.CapabilityAwareRoutingDefault")

__all__ = [
    # Sentinels
    "CAPABILITY_AWARE_ROUTING_DEFAULT_AUTHORITY",
    "CAPABILITY_AWARE_ROUTING_IS_DEFAULT_MAINLINE_POLICY",
    "EXPLICIT_DEVICE_ID_IS_EXCEPTION_PATH_POLICY",
    "CAPABILITY_MISMATCH_IS_ROUTING_CONSTRAINT_POLICY",
    # Enumerations
    "CapabilityRoutingOutcome",
    # Data class
    "CapabilityAwareRoutingDecision",
    # Functions
    "infer_dispatch_capabilities",
]

# ---------------------------------------------------------------------------
# Policy sentinels
# ---------------------------------------------------------------------------

CAPABILITY_AWARE_ROUTING_DEFAULT_AUTHORITY: str = (
    "CAPABILITY_AWARE_ROUTING_DEFAULT_AUTHORITY_V1: "
    "core.capability_aware_routing_default is the canonical module that "
    "promotes capability-aware routing to the default main path for all "
    "cross-device dispatch.  Callers that omit required_capabilities receive "
    "capability inference from the tool/command name.  Explicit device_id is "
    "the exception path, not the default dispatch mechanism.  All canonical "
    "dispatch paths (route_envelope, process) must wire this module."
)

CAPABILITY_AWARE_ROUTING_IS_DEFAULT_MAINLINE_POLICY: str = (
    "POLICY::CAPABILITY_AWARE_ROUTING_IS_DEFAULT_MAINLINE_V1: "
    "Cross-device participant selection MUST default to capability-driven "
    "routing via the capability graph / routing policy.  Capability inference "
    "from the tool/command name provides a default capability set when callers "
    "omit required_capabilities.  The system does NOT default to explicit "
    "device_id dispatch.  This policy is enforced in route_envelope() and "
    "process().  Resolves the structural gap where capability declarations "
    "were not true decision factors in the default dispatch main path."
)

EXPLICIT_DEVICE_ID_IS_EXCEPTION_PATH_POLICY: str = (
    "POLICY::EXPLICIT_DEVICE_ID_IS_EXCEPTION_PATH_V1: "
    "An explicit device_id in a cross-device dispatch request is an EXCEPTION "
    "PATH (override / debug / forced routing).  It is NOT the default main "
    "path.  Explicit device_id requests still run the capability gate.  When "
    "the explicit target fails the capability gate, the system MUST either "
    "reroute to a capable alternative or reject the dispatch.  Silently "
    "proceeding with an incapable device is prohibited on all canonical "
    "dispatch paths."
)

CAPABILITY_MISMATCH_IS_ROUTING_CONSTRAINT_POLICY: str = (
    "POLICY::CAPABILITY_MISMATCH_IS_ROUTING_CONSTRAINT_V1: "
    "A capability mismatch is a routing constraint, not an advisory warning.  "
    "When a device cannot satisfy the task requirements, the routing system "
    "MUST select an alternative capable device (reroute) or return a structured "
    "CAPABILITY_MISMATCH error (reject).  Proceeding with an incapable device "
    "while only emitting a log warning is prohibited on all canonical dispatch "
    "paths.  This policy closes the gap where mismatch remained warning-only "
    "rather than a hard behavioural constraint."
)


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class CapabilityRoutingOutcome(str, Enum):
    """Outcome of a capability-aware routing decision."""

    CAPABILITY_MATCHED = "capability_matched"
    """The explicit or selected target(s) satisfy all required capabilities."""

    CAPABILITY_REROUTED = "capability_rerouted"
    """Explicit target(s) failed capability gate; rerouted to capable
    alternatives found in the capability graph."""

    CAPABILITY_REJECTED = "capability_rejected"
    """No device satisfies the required capabilities; dispatch must be
    rejected with a structured CAPABILITY_MISMATCH error."""

    EXPLICIT_OVERRIDE = "explicit_override"
    """Explicit device_id provided but no capabilities were inferrable for
    the tool/command; proceeding as an audited exception-path override."""

    NO_REQUIREMENTS = "no_requirements"
    """No capabilities are required or inferrable; routing proceeds without
    the capability gate (backward-compatible no-op path)."""

    INSUFFICIENT_DATA = "insufficient_data"
    """The capability graph has no executor data; routing proceeds with an
    INSUFFICIENT_DATA record for observability."""


# ---------------------------------------------------------------------------
# Data class
# ---------------------------------------------------------------------------


@dataclass
class CapabilityAwareRoutingDecision:
    """Result of a capability-aware routing decision.

    Attributes
    ----------
    outcome:
        The routing outcome classification.
    recommended_targets:
        Device IDs recommended by the capability-aware decision.  Empty
        when ``outcome`` is ``CAPABILITY_REJECTED``.
    inferred_capabilities:
        Capabilities inferred from the tool/command name.  May be empty
        when none were inferrable or when explicit capabilities were provided.
    applied_capabilities:
        Effective required capabilities used in the gate (explicit or
        inferred).  Empty when ``outcome`` is ``NO_REQUIREMENTS``.
    original_explicit_targets:
        The device ID(s) provided by the caller before any gate redirection.
        Empty when no explicit target was supplied.
    reason:
        Human-readable explanation of the routing decision.
    is_explicit_override:
        ``True`` when the decision is an exception-path explicit override
        (tool had no inferrable capabilities and an explicit target was
        supplied).
    """

    outcome: CapabilityRoutingOutcome
    recommended_targets: List[str] = field(default_factory=list)
    inferred_capabilities: List[str] = field(default_factory=list)
    applied_capabilities: List[str] = field(default_factory=list)
    original_explicit_targets: List[str] = field(default_factory=list)
    reason: str = ""
    is_explicit_override: bool = False

    def to_dict(self) -> dict:
        """Serialise to a plain dict for response metadata / audit records."""
        return {
            "outcome": self.outcome.value,
            "recommended_targets": list(self.recommended_targets),
            "inferred_capabilities": list(self.inferred_capabilities),
            "applied_capabilities": list(self.applied_capabilities),
            "original_explicit_targets": list(self.original_explicit_targets),
            "reason": self.reason,
            "is_explicit_override": self.is_explicit_override,
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def infer_dispatch_capabilities(tool_name: str) -> List[str]:
    """Infer required capabilities for *tool_name*.

    Delegates to
    :func:`~core.gateway_capability_default_enforcement.infer_required_capabilities`
    which consults the canonical command-to-capability table.

    Parameters
    ----------
    tool_name:
        Tool or command name (e.g. ``"take_photo"``, ``"screen_click"``).

    Returns
    -------
    list[str]
        Inferred capability strings, or an empty list when none are
        inferrable.
    """
    if not tool_name:
        return []
    try:
        from core.gateway_capability_default_enforcement import (
            infer_required_capabilities,
        )

        return infer_required_capabilities(tool_name)
    except Exception as exc:
        logger.debug(
            "infer_dispatch_capabilities: inference unavailable for tool=%r: %s",
            tool_name,
            exc,
        )
        return []
