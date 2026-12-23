#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""规范模块不得被登记成旧兼容路径。

PR-S7 降级的那几个旧实现（TaskDecomposer / IntelligentTaskPlanner / GatewayCapabilityRegistry）
已经整个删掉，这里只留下对规范模块的检查。
"""

from __future__ import annotations

import logging
import os
import sys

import pytest

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)


# ===========================================================================
# 1. PR-S7 registry entries present
# ===========================================================================


# ===========================================================================
# 2. All three are LEGACY_COMPATIBILITY
# ===========================================================================


# ===========================================================================
# 3. All three have pr_guardrail_added == "PR-S7"
# ===========================================================================


# ===========================================================================
# 4. LEGACY_ORCHESTRATOR_PATHS shim includes all PR-S7 keys
# ===========================================================================


# ===========================================================================
# 5. task_decomposer module docstring carries the deprecation note
# ===========================================================================


# ===========================================================================
# 6. TaskDecomposer class docstring marks it as legacy compat
# ===========================================================================


# ===========================================================================
# 7. TaskDecomposer.__init__ emits LEGACY PATH GUARDRAIL
#    (verified via source inspection to avoid import chain issues)
# ===========================================================================


# ===========================================================================
# 8. IntelligentTaskPlanner class docstring marks it as legacy compat
# ===========================================================================


# ===========================================================================
# 9. IntelligentTaskPlanner.__init__ emits LEGACY PATH GUARDRAIL
#    (verified via source inspection to avoid import chain issues)
# ===========================================================================


# ===========================================================================
# 10. capability_registry module docstring carries the deprecation note
# ===========================================================================


# ===========================================================================
# 11. GatewayCapabilityRegistry class docstring marks it as legacy compat
# ===========================================================================


# ===========================================================================
# 12. GatewayCapabilityRegistry.__init__ emits LEGACY PATH GUARDRAIL
#    (verified via source inspection to avoid import chain issues)
# ===========================================================================


# ===========================================================================
# 13. is_legacy_path returns True for all three PR-S7 paths
# ===========================================================================


class TestIsLegacyPathPRS7:

    def test_canonical_capability_bus_is_not_legacy_compat(self):
        """CapabilityBus (canonical) must not appear as LEGACY_COMPATIBILITY."""
        from core.orchestration_authority.legacy_paths import (
            LEGACY_PATH_REGISTRY,
            LegacyPathStatus,
        )

        entry = LEGACY_PATH_REGISTRY.get("core.capability_bus.CapabilityBus")
        if entry is not None:
            assert entry.status is not LegacyPathStatus.LEGACY_COMPATIBILITY, (
                "core.capability_bus.CapabilityBus is the canonical capability "
                "authority and must not be classified as LEGACY_COMPATIBILITY"
            )

    def test_canonical_task_graph_is_not_legacy_compat(self):
        """core.task_graph.TaskGraph (canonical) must not be legacy-compat."""
        from core.orchestration_authority.legacy_paths import (
            LEGACY_PATH_REGISTRY,
            LegacyPathStatus,
        )

        entry = LEGACY_PATH_REGISTRY.get("core.task_graph.TaskGraph")
        if entry is not None:
            assert entry.status is not LegacyPathStatus.LEGACY_COMPATIBILITY, (
                "core.task_graph.TaskGraph is the canonical task planning "
                "authority and must not be classified as LEGACY_COMPATIBILITY"
            )


# ===========================================================================
# 14. PURGE_REGISTRY contains PR-S7 entries
# ===========================================================================
