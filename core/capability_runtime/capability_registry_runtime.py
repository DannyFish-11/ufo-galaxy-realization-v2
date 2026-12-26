#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
core.capability_runtime.capability_registry_runtime
=====================================================

Runtime-state view (availability, device bindings, constraints) over the one
capability table, :class:`~core.agent.capability_registry.CapabilityRegistry`.

It stores nothing.  Each entry of that table carries its ``runtime_state``;
reads here take it from there and writes go through
:class:`~core.unified.capability_authority.CapabilityAuthority`, so the list
this returns is always the list every other consumer sees.

Reads for unknown capabilities return an ``UNKNOWN`` summary rather than raising.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Dict, List, Optional

from .capability_state import CapabilityAvailability, CapabilityRuntimeState
from .capability_summary import (
    UNKNOWN_CAPABILITY_SUMMARY,
    CapabilityRuntimeSummary,
)

logger = logging.getLogger("Galaxy.CapabilityRuntime.Registry")

_RUNTIME_FIELDS = (
    "availability",
    "device_bindings",
    "preferred_device_ids",
    "constraint_flags",
    "reliability_flags",
    "metadata",
)


class CapabilityRuntimeRegistry:
    """Process-level singleton view of capability runtime states."""

    _instance: Optional["CapabilityRuntimeRegistry"] = None
    _instance_lock: threading.Lock = threading.Lock()

    # ── Singleton accessor ────────────────────────────────────────────────

    @classmethod
    def get_instance(cls) -> "CapabilityRuntimeRegistry":
        """Return the process-level singleton."""
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
        return cls._instance

    @staticmethod
    def _authority() -> Any:
        from core.unified.capability_authority import CapabilityAuthority

        return CapabilityAuthority.get_instance()

    # ── Write API ─────────────────────────────────────────────────────────────

    def register(self, state: CapabilityRuntimeState) -> None:
        """Record the runtime state for *state.name* (every field)."""
        if not state.name:
            logger.warning("CapabilityRuntimeRegistry.register() called with empty name — ignored")
            return
        fields = state.to_dict()
        self._authority().update_runtime(
            state.name,
            **{k: fields[k] for k in _RUNTIME_FIELDS},
            mutation_source="capability_runtime_registry.register",
            lifecycle_event="capability_runtime_registered",
        )

    def update(self, name: str, **fields: Any) -> None:
        """Update only the runtime fields passed; creates the entry if needed."""
        for key in set(fields) - set(_RUNTIME_FIELDS):
            logger.debug("CapabilityRuntimeRegistry.update: unknown field '%s' for '%s' — ignored", key, name)
        self._authority().update_runtime(
            name,
            **{k: v for k, v in fields.items() if k in _RUNTIME_FIELDS},
            mutation_source="capability_runtime_registry.update",
            lifecycle_event="capability_runtime_updated",
        )

    def deregister(self, name: str) -> bool:
        """Forget the runtime state of *name*; ``False`` if there was none."""
        return self._authority().clear_runtime(name, mutation_source="capability_runtime_registry.deregister")

    # ── Read API ──────────────────────────────────────────────────────────────

    def get_state(self, name: str) -> Optional[CapabilityRuntimeState]:
        """Return the full runtime state for *name*, or ``None``."""
        return self._authority().runtime_state(name)

    def get_summary(self, name: str) -> CapabilityRuntimeSummary:
        """Return a public-safe summary for *name*.

        Returns :data:`~core.capability_runtime.capability_summary.UNKNOWN_CAPABILITY_SUMMARY`
        when the capability has no recorded state.
        """
        state = self.get_state(name)
        if state is None:
            return UNKNOWN_CAPABILITY_SUMMARY
        return self._state_to_summary(state)

    def list_states(self) -> List[CapabilityRuntimeState]:
        """Return all registered runtime states (snapshot)."""
        return self._authority().runtime_states()

    def list_summaries(self) -> List[CapabilityRuntimeSummary]:
        """Return public-safe summaries for all registered capabilities."""
        states = self.list_states()
        return [self._state_to_summary(s) for s in states]

    def stats(self) -> Dict[str, Any]:
        """Return observability stats."""
        states = self.list_states()
        availability_counts: Dict[str, int] = {}
        for s in states:
            key = s.availability.value if isinstance(s.availability, CapabilityAvailability) else str(s.availability)
            availability_counts[key] = availability_counts.get(key, 0) + 1

        return {
            "total_registered": len(states),
            "by_availability": availability_counts,
            "available_count": availability_counts.get(CapabilityAvailability.AVAILABLE.value, 0),
            "degraded_count": availability_counts.get(CapabilityAvailability.DEGRADED.value, 0),
            "unavailable_count": availability_counts.get(CapabilityAvailability.UNAVAILABLE.value, 0),
            "unknown_count": availability_counts.get(CapabilityAvailability.UNKNOWN.value, 0),
        }

    # ── Internal helpers ──────────────────────────────────────────────────

    @staticmethod
    def _state_to_summary(state: CapabilityRuntimeState) -> CapabilityRuntimeSummary:
        """Convert a :class:`CapabilityRuntimeState` to a summary."""
        # Resolve active constraint flag names
        constraint_flags: List[str] = []
        cf = state.constraint_flags
        if isinstance(cf, dict):
            constraint_flags = [k for k, v in cf.items() if v]
        elif hasattr(cf, "active_constraints"):
            constraint_flags = cf.active_constraints()

        # Derive a short reliability note from reliability_flags
        rf = state.reliability_flags
        notes_parts = []
        if isinstance(rf, dict):
            for key in ("health_score", "error_rate", "latency_ms"):
                if key in rf:
                    notes_parts.append(f"{key}={rf[key]}")
        reliability_notes = "; ".join(notes_parts) if notes_parts else ""

        avail_value = (
            state.availability.value
            if isinstance(state.availability, CapabilityAvailability)
            else str(state.availability)
        )

        return CapabilityRuntimeSummary(
            capability_name=state.name,
            availability=avail_value,
            preferred_device_ids=list(state.preferred_device_ids),
            constraint_flags=constraint_flags,
            reliability_notes=reliability_notes,
            device_bindings=list(state.device_bindings),
            last_updated=state.last_updated,
            metadata=dict(state.metadata),
        )
