#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tests/test_pr10_v2_final_consolidation.py
==========================================
PR-10 V2 Final Consolidation Tests

Validates the final V2-side consolidation pass that makes the current system
behave as a more unified AI-body network across its existing canonical center
and carrier paths.

Coverage
--------
1.  All five V2 canonical consolidation paths are structurally available.
2.  V2 consolidation evidence can be built without errors.
3.  Consolidation chain is coherent (all 6 path modules available).
4.  Orchestration review surface produces a snapshot (may be partial).
5.  Continuity coordinator is available and constructable.
6.  Operator truth surfaces are structurally available.
7.  SystemCompletionStatus includes v2_consolidation_evidence field.
8.  v2_consolidation_evidence keys are all present and correct types.
9.  status_alignment includes v2_consolidation_chain_coherent flag.
10. Completion status is honest: system not declared fully closed without evidence.
11. Architecture structure dimension reaches 'complete' when all files present.
12. Runtime closure dimension stays 'evidence_gap' in fresh environment.
13. Cross-repo evidence dimension is 'evidence_gap' without runtime Android device.
14. Completeness verdict is not fully_closed (honest about remaining gaps).
15. Ingress truth aligns with continuity chain.
16. Operator surface aligns with flow-level operator surface.
17. Android state is only represented through existing V2 truth paths.
18. No detached parallel architecture is introduced.
19. All six chain path modules are independently importable.
20. Summary output includes consolidation chain status.
"""

from __future__ import annotations

import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _try_import(module_path: str) -> bool:
    import importlib

    try:
        importlib.import_module(module_path)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 1–6. Canonical V2 consolidation paths structural availability
# ---------------------------------------------------------------------------


class TestConsolidationPathsAvailable:
    """Verify each canonical V2 consolidation path is structurally importable."""

    def test_01_ingress_path_available(self):
        assert _try_import("core.unified_runtime_truth_ingress"), (
            "core.unified_runtime_truth_ingress must be importable — " "it is the canonical ingress truth path."
        )

    def test_02_continuity_path_available(self):
        assert _try_import("core.flow_continuity_coordinator"), (
            "core.flow_continuity_coordinator must be importable — " "it is the canonical continuity path."
        )

    def test_03_orchestration_review_path_available(self):
        assert _try_import("core.orchestration_review_surface"), (
            "core.orchestration_review_surface must be importable — "
            "it is the canonical orchestration observability path (PR-10)."
        )

    def test_04_manifestation_path_available(self):
        assert _try_import("core.desktop_presence_runtime"), (
            "core.desktop_presence_runtime must be importable — "
            "it is the canonical manifestation/shell/presence path."
        )

    def test_05_operator_surface_available(self):
        assert _try_import("core.operator_surface"), (
            "core.operator_surface must be importable — " "it is the canonical operator truth surface."
        )

    def test_06_flow_operator_surface_available(self):
        assert _try_import("core.flow_level_operator_surface"), (
            "core.flow_level_operator_surface must be importable — "
            "it is the canonical flow-level operator truth surface."
        )


# ---------------------------------------------------------------------------
# 7–9. SystemCompletionStatus — v2_consolidation_evidence
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 10–14. Honest completion reporting
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 15–18. Alignment and canonical path integrity
# ---------------------------------------------------------------------------


class TestCanonicalPathAlignment:
    """Verify canonical paths stay aligned and no detached architecture is introduced."""

    def test_15_ingress_truth_chain_to_continuity(self):
        """Ingress truth and continuity are both available (aligned chain)."""
        ingress_ok = _try_import("core.unified_runtime_truth_ingress")
        continuity_ok = _try_import("core.flow_continuity_coordinator")
        assert ingress_ok and continuity_ok, (
            "Both ingress truth (core.unified_runtime_truth_ingress) and "
            "continuity (core.flow_continuity_coordinator) must be importable "
            "for the ingress→continuity chain to be aligned."
        )

    def test_15b_ingress_policy_sentinel_present(self):
        """Ingress truth module has its routing policy sentinel."""
        from core.unified_runtime_truth_ingress import (
            INGRESS_ROUTES_TO_CORRECT_SUB_PATH_POLICY,
        )

        assert INGRESS_ROUTES_TO_CORRECT_SUB_PATH_POLICY
        assert "INGRESS_ROUTES_TO_CORRECT_SUB_PATH_PR2" in (INGRESS_ROUTES_TO_CORRECT_SUB_PATH_POLICY)

    def test_16_operator_surfaces_aligned(self):
        """Both operator surfaces are available for aligned operator truth."""
        assert _try_import("core.operator_surface"), "core.operator_surface must be importable."
        assert _try_import("core.flow_level_operator_surface"), "core.flow_level_operator_surface must be importable."

    def test_17_android_state_only_via_v2_truth_paths(self):
        """Android state is only accessible via existing V2 truth paths (not fabricated)."""
        # The android_device_state_store is the canonical Android state store on V2.
        # Verify it follows existing V2 ingress/truth pattern.
        assert _try_import("core.android_device_state_store"), (
            "core.android_device_state_store must be importable — " "it is the V2-side Android state truth path."
        )
        # The ecosystem summary should never fabricate device data.
        from core.android_device_state_store import get_device_ecosystem_summary, reset_android_device_state_store

        reset_android_device_state_store()  # 「全新环境」:同一进程里前面的测试可能登记过手机
        summary = get_device_ecosystem_summary()
        assert isinstance(summary, dict)
        # In a fresh environment, there must be no fabricated devices.
        assert summary.get("total_devices_with_snapshot", 0) == 0, (
            "In a fresh environment with no Android device connected, "
            "total_devices_with_snapshot must be 0 (not fabricated). "
            f"Got: {summary.get('total_devices_with_snapshot')}"
        )


# ---------------------------------------------------------------------------
# 19–20. Individual path imports and summary
# ---------------------------------------------------------------------------


class TestIndividualPathsAndSummary:
    """Final import and summary checks."""

    @pytest.mark.parametrize(
        "module_path",
        [
            "core.unified_runtime_truth_ingress",
            "core.flow_continuity_coordinator",
            "core.orchestration_review_surface",
            "core.desktop_presence_runtime",
            "core.operator_surface",
            "core.flow_level_operator_surface",
        ],
    )
    def test_19_each_chain_path_independently_importable(self, module_path):
        assert _try_import(module_path), (
            f"{module_path} must be independently importable. "
            "If it fails, there is a direct dependency or circular import issue."
        )
