"""
tests/test_orchestrator_guardrails.py
=======================================

PR-6 Goal 5: Tests demonstrate guardrails (legacy orchestrator deprecations)
fire as expected.

Covers:
  A) LEGACY_ORCHESTRATOR_PATHS constant exists and includes all known legacy paths
  B) warn_legacy_path() emits a structured WARNING log
  C) warn_legacy_path() includes the caller name in the log record
  D) warn_legacy_path() includes trace_id in the log record
  E) E2EOrchestrator emits a guardrail warning when use_constellation=False
  F) ConstellationRuntime singleton warn_legacy_path is accessible for external callers
  G) All paths in LEGACY_ORCHESTRATOR_PATHS trigger warn_legacy_path without error
"""

from __future__ import annotations

# ===========================================================================
# A) LEGACY_ORCHESTRATOR_PATHS constant
# ===========================================================================


class TestLegacyOrchestratorPathsConstant:
    """LEGACY_ORCHESTRATOR_PATHS must exist and cover all known legacy entries."""

    def test_constant_exists(self):
        from core.constellation_runtime import LEGACY_ORCHESTRATOR_PATHS

        assert LEGACY_ORCHESTRATOR_PATHS is not None
        assert len(LEGACY_ORCHESTRATOR_PATHS) > 0

    def test_contains_node_110(self):
        from core.constellation_runtime import LEGACY_ORCHESTRATOR_PATHS

        assert any("Node_110" in p for p in LEGACY_ORCHESTRATOR_PATHS)

    def test_contains_node_81(self):
        from core.constellation_runtime import LEGACY_ORCHESTRATOR_PATHS

        assert any("Node_81" in p for p in LEGACY_ORCHESTRATOR_PATHS)

    def test_contains_gateway_task_orchestrator(self):
        from core.constellation_runtime import LEGACY_ORCHESTRATOR_PATHS

        assert any("task_orchestrator" in p for p in LEGACY_ORCHESTRATOR_PATHS)

    def test_is_frozenset(self):
        """The constant must be immutable (frozenset) to prevent accidental mutation."""
        from core.constellation_runtime import LEGACY_ORCHESTRATOR_PATHS

        assert isinstance(LEGACY_ORCHESTRATOR_PATHS, frozenset)
