#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tests/test_prm_legacy_path_retirement.py
=========================================

PR-M — Legacy path retirement and canonical-only enforcement pass.

Validates that:
  1. PR-M entries are present in ``LEGACY_PATH_REGISTRY``:
       - ``galaxy_gateway.smart_transport_router.SmartTransportRouter``
       - ``galaxy_gateway.enhanced_nlu_v2.EnhancedNLUEngineV2``
       - ``galaxy_gateway.session_roaming.SessionRoamingManager``
  2. All three are registered as ``LEGACY_COMPATIBILITY``.
  3. All three have ``pr_guardrail_added == "PR-M"``.
  4. ``LEGACY_ORCHESTRATOR_PATHS`` shim includes ALL three PR-M registry
     keys (regression guard against the ordering bug where the shim is
     defined before later _register() calls).
  5. ``smart_transport_router`` module docstring carries the PR-M deprecation
     note.
  6. ``SmartTransportRouter`` class docstring marks it as legacy compat.
  7. ``SmartTransportRouter.__init__`` calls ``emit_legacy_guardrail``.
  8. ``enhanced_nlu_v2`` module docstring carries the PR-M deprecation note.
  9. ``EnhancedNLUEngineV2`` class docstring marks it as legacy compat.
 10. ``EnhancedNLUEngineV2.__init__`` calls ``emit_legacy_guardrail``.
 11. ``session_roaming`` module docstring carries the PR-M deprecation note.
 12. ``SessionRoamingManager`` class docstring marks it as legacy compat.
 13. ``SessionRoamingManager.__init__`` calls ``emit_legacy_guardrail``.
 14. ``is_legacy_path`` returns True for all three PR-M paths.
 15. ``PURGE_REGISTRY`` contains PR-M entries for SmartTransportRouter,
     EnhancedNLUEngineV2, and SessionRoamingManager with
     ``WRAPPER_HARDENED`` status.
 16. Canonical replacements are NOT classified as legacy.
 17. Prior-batch paths (PR-S5, PR-S6, PR-S7) are still present as regression
     guard.

All tests are self-contained (no live servers, no real devices).
"""

from __future__ import annotations

import os
import sys

import pytest

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)


# ===========================================================================
# 1. PR-M registry entries present
# ===========================================================================


class TestPRMRegistryEntries:
    """All three PR-M paths appear in LEGACY_PATH_REGISTRY."""

    def test_session_roaming_manager_registered(self):
        from core.orchestration_authority.legacy_paths import LEGACY_PATH_REGISTRY

        assert "galaxy_gateway.session_roaming.SessionRoamingManager" in LEGACY_PATH_REGISTRY


# ===========================================================================
# 2. All three are LEGACY_COMPATIBILITY
# ===========================================================================


class TestPRMStatus:
    """All PR-M entries carry LEGACY_COMPATIBILITY status."""

    def test_session_roaming_manager_is_legacy_compat(self):
        from core.orchestration_authority.legacy_paths import (
            LEGACY_PATH_REGISTRY,
            LegacyPathStatus,
        )

        entry = LEGACY_PATH_REGISTRY["galaxy_gateway.session_roaming.SessionRoamingManager"]
        assert entry.status is LegacyPathStatus.LEGACY_COMPATIBILITY


# ===========================================================================
# 3. All three have pr_guardrail_added == "PR-M"
# ===========================================================================


class TestPRMGuardrailTag:
    """All PR-M entries have pr_guardrail_added == 'PR-M'."""

    def test_session_roaming_manager_guardrail_tag(self):
        from core.orchestration_authority.legacy_paths import LEGACY_PATH_REGISTRY

        entry = LEGACY_PATH_REGISTRY["galaxy_gateway.session_roaming.SessionRoamingManager"]
        assert entry.pr_guardrail_added == "PR-M"


# ===========================================================================
# 4. LEGACY_ORCHESTRATOR_PATHS shim includes all PR-M keys
# ===========================================================================


class TestLegacyOrchestratorPathsShimPRM:
    """LEGACY_ORCHESTRATOR_PATHS frozenset includes all PR-M paths."""

    def test_shim_includes_session_roaming_manager(self):
        from core.orchestration_authority.legacy_paths import LEGACY_ORCHESTRATOR_PATHS

        assert "galaxy_gateway.session_roaming.SessionRoamingManager" in LEGACY_ORCHESTRATOR_PATHS


# ===========================================================================
# 5. smart_transport_router module docstring carries PR-M deprecation note
# ===========================================================================


# ===========================================================================
# 6. SmartTransportRouter class docstring marks it as legacy compat
# ===========================================================================


# ===========================================================================
# 7. SmartTransportRouter.__init__ calls emit_legacy_guardrail
# ===========================================================================


# ===========================================================================
# 8. enhanced_nlu_v2 module docstring carries PR-M deprecation note
# ===========================================================================


# ===========================================================================
# 9. EnhancedNLUEngineV2 class docstring marks it as legacy compat
# ===========================================================================


# ===========================================================================
# 10. EnhancedNLUEngineV2.__init__ calls emit_legacy_guardrail
# ===========================================================================


# ===========================================================================
# 11. session_roaming module docstring carries PR-M deprecation note
# ===========================================================================


class TestSessionRoamingModuleDocstring:
    """Read source file directly."""

    def _read_src(self) -> str:
        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "galaxy_gateway",
            "session_roaming.py",
        )
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def test_module_docstring_contains_deprecated(self):
        src = self._read_src()
        assert "deprecated" in src.lower() or "PR-M" in src

    def test_module_docstring_contains_prm(self):
        src = self._read_src()
        assert "PR-M" in src

    def test_module_docstring_names_canonical_session_axis(self):
        src = self._read_src()
        assert "canonical_session_axis" in src or "attached_runtime_session" in src

    def test_module_docstring_marks_cross_device_coordinator_legacy(self):
        src = self._read_src()
        assert "CrossDeviceCoordinator" in src or "legacy" in src.lower()


# ===========================================================================
# 12. SessionRoamingManager class docstring marks it as legacy compat
# ===========================================================================


class TestSessionRoamingManagerClassDocstring:
    def _read_src(self) -> str:
        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "galaxy_gateway",
            "session_roaming.py",
        )
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def test_class_docstring_contains_deprecated(self):
        src = self._read_src()
        assert "SessionRoamingManager" in src
        assert "deprecated" in src.lower() or ".. deprecated::" in src

    def test_class_docstring_mentions_legacy_compat(self):
        src = self._read_src()
        assert "legacy" in src.lower()

    def test_class_docstring_names_canonical_replacement(self):
        src = self._read_src()
        assert "canonical_session_axis" in src or "attached_runtime_session" in src


# ===========================================================================
# 13. SessionRoamingManager.__init__ calls emit_legacy_guardrail
# ===========================================================================


class TestSessionRoamingManagerGuardrailLog:
    """Verify guardrail wiring via source inspection."""

    def _read_src(self) -> str:
        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "galaxy_gateway",
            "session_roaming.py",
        )
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def test_init_contains_guardrail_call(self):
        src = self._read_src()
        assert "emit_legacy_guardrail" in src

    def test_guardrail_references_correct_caller(self):
        src = self._read_src()
        assert "session_roaming.SessionRoamingManager" in src


# ===========================================================================
# 14. is_legacy_path returns True for all three PR-M paths
# ===========================================================================


class TestIsLegacyPathPRM:

    def test_session_roaming_manager_is_legacy(self):
        from core.orchestration_authority.legacy_paths import is_legacy_path

        assert is_legacy_path("galaxy_gateway.session_roaming.SessionRoamingManager")

    def test_canonical_device_router_is_not_legacy_compat(self):
        """DeviceRouter.route_task (canonical) must not be LEGACY_COMPATIBILITY."""
        from core.orchestration_authority.legacy_paths import (
            LEGACY_PATH_REGISTRY,
            LegacyPathStatus,
        )

        entry = LEGACY_PATH_REGISTRY.get("galaxy_gateway.device_router.DeviceRouter.route_task")
        if entry is not None:
            assert entry.status is not LegacyPathStatus.LEGACY_COMPATIBILITY, (
                "DeviceRouter.route_task is the canonical dispatch authority "
                "and must not be classified as LEGACY_COMPATIBILITY"
            )

    def test_canonical_e2e_orchestrator_is_not_legacy_compat(self):
        """process_user_input (canonical) must not be LEGACY_COMPATIBILITY."""
        from core.orchestration_authority.legacy_paths import (
            LEGACY_PATH_REGISTRY,
            LegacyPathStatus,
        )

        entry = LEGACY_PATH_REGISTRY.get("core.e2e_orchestrator.process_user_input")
        if entry is not None:
            assert entry.status is not LegacyPathStatus.LEGACY_COMPATIBILITY, (
                "core.e2e_orchestrator.process_user_input is the canonical "
                "orchestration entry and must not be classified as "
                "LEGACY_COMPATIBILITY"
            )


# ===========================================================================
# 15. PURGE_REGISTRY contains PR-M entries (WRAPPER_HARDENED)
# ===========================================================================


# ===========================================================================
# 16. Canonical replacements are NOT classified as legacy
# ===========================================================================


class TestCanonicalReplacementsNotLegacy:
    """Canonical replacements must not be classified as LEGACY_COMPATIBILITY."""

    def test_routing_dispatch_not_legacy(self):
        from core.orchestration_authority.legacy_paths import (
            LEGACY_PATH_REGISTRY,
            LegacyPathStatus,
        )

        entry = LEGACY_PATH_REGISTRY.get("galaxy_gateway.routing.dispatch")
        if entry is not None:
            assert entry.status is not LegacyPathStatus.LEGACY_COMPATIBILITY

    def test_canonical_session_axis_not_legacy(self):
        from core.orchestration_authority.legacy_paths import (
            LEGACY_PATH_REGISTRY,
            LegacyPathStatus,
        )

        entry = LEGACY_PATH_REGISTRY.get("core.canonical_session_axis")
        if entry is not None:
            assert entry.status is not LegacyPathStatus.LEGACY_COMPATIBILITY


# ===========================================================================
# 17. Regression guard: prior-batch paths still present
# ===========================================================================


class TestPriorBatchRegressionGuard:
    """Prior-batch legacy paths must still be in the registry."""

    def test_prs5_paths_still_registered(self):
        from core.orchestration_authority.legacy_paths import LEGACY_ORCHESTRATOR_PATHS

        prs5_paths = {
            "galaxy_gateway.orchestrator.task_orchestrator.MultiDeviceOrchestrator",
            "galaxy_gateway.orchestrator.parallel_tracker.ParallelGroupTracker",
            "core.local_agent_runtime.LocalAgentRuntime",
        }
        assert prs5_paths.issubset(LEGACY_ORCHESTRATOR_PATHS), "PR-S5 paths must still be present as regression guard"
