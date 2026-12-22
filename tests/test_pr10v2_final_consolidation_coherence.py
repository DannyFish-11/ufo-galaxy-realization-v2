"""tests/test_pr10v2_final_consolidation_coherence.py
==========================================================

PR-10 V2 — Final V2-Side Consolidation Coherence Tests
-------------------------------------------------------

Tests covering:

A.  Sentinel and authority fields are present and non-empty.
B.  V2ConsolidationCoherenceReport structure is correct.
C.  assess_v2_consolidation_coherence() runs without error.
D.  All five coherence dimensions are present.
E.  Dimension names match expected canonical paths.
F.  ingress_continuity dimension is coherent (desktop_presence_runtime,
    unified_continuity_legality_authority, canonical_dispatch_slot_authority).
G.  orchestration_runtime_truth dimension is coherent (orchestration spine,
    review surface, routing explanation, observability, hybrid continuity).
H.  manifestation_operator dimension is coherent (OperatorSnapshot PR-8 V2
    fields, presence director, flow-level operator surface).
I.  android_truth_paths dimension is coherent (device state store,
    unified runtime truth ingress, operator ecosystem).
J.  completion_status_coherence dimension is coherent (system completion
    status buildable, acceptance verdict honest, status_alignment present).
K.  overall_coherent is True (all five dimensions coherent together).
L.  V2ConsolidationCoherenceReport.to_dict() is JSON-serialisable.
M.  reset/get singleton helpers work correctly.
N.  system_completion_status includes v2_consolidation_coherence field.
O.  system_completion_status.to_dict() includes v2_consolidation_coherence.
P.  status_alignment includes v2_consolidation_coherence_complete key.
Q.  SYSTEM_COMPLETION_STATUS_PR10_V2_SENTINEL is present and non-empty.
R.  Consolidation does not bypass canonical paths (no detached module).
S.  Android-originated state only flows through V2 truth paths.
T.  system_completion_status summary mentions PR-10 V2 coherence.
U.  Completeness review architecture_structure now reports 'complete'.
V.  Completeness review architecture_structure has no gaps.
W.  Completeness review includes PR-7/8/9 V2 consolidation modules in
    completed_items.
X.  Completeness review verdict remains partial_closure_gaps_present
    (not falsely upgraded to fully_closed).
Y.  Completeness review architecture_structure test_references include
    PR-10 V2 coherence test.
"""

from __future__ import annotations

import importlib
import json
import uuid
from typing import Any, Dict, List

# ===========================================================================
# Helpers
# ===========================================================================


def _try_import(module_path: str) -> bool:
    try:
        importlib.import_module(module_path)
        return True
    except Exception:
        return False


# ===========================================================================
# Group A — Sentinel / authority
# ===========================================================================


# ===========================================================================
# Group B — CoherenceDimensionResult structure
# ===========================================================================


# ===========================================================================
# Group C — assess_v2_consolidation_coherence() execution
# ===========================================================================


# ===========================================================================
# Group D — Five dimensions present
# ===========================================================================


class TestFiveDimensionsPresent:
    """Group D: all five coherence dimensions are present."""

    def test_D1_five_dimensions(self, report):
        """D1: exactly five dimensions in the report."""
        assert len(report.dimensions) == 5, f"Expected 5 dimensions, got {len(report.dimensions)}"


# ===========================================================================
# Group E — Dimension names
# ===========================================================================


class TestDimensionNames:
    """Group E: dimension names match expected canonical paths."""

    EXPECTED_DIMENSIONS = {
        "ingress_continuity",
        "orchestration_runtime_truth",
        "manifestation_operator",
        "android_truth_paths",
        "completion_status_coherence",
    }

    def test_E1_dimension_names_match(self, report):
        """E1: dimension names match expected canonical paths."""
        names = {d.dimension for d in report.dimensions}
        assert (
            names == self.EXPECTED_DIMENSIONS
        ), f"Dimension names mismatch: got {names}, expected {self.EXPECTED_DIMENSIONS}"

    def test_E2_each_dimension_has_module_references(self, report):
        """E2: each dimension has at least one module reference."""
        for dim in report.dimensions:
            assert len(dim.module_references) > 0, f"Dimension '{dim.dimension}' has no module_references"


# ===========================================================================
# Group F — Ingress/continuity coherence
# ===========================================================================


class TestIngressContinuityCoherence:
    """Group F: ingress_continuity dimension is coherent."""

    def test_F1_ingress_continuity_coherent(self, dim):
        """F1: ingress_continuity dimension is coherent (no gaps)."""
        assert dim.is_coherent is True, f"ingress_continuity has gaps: {dim.gaps}"

    def test_F2_desktop_presence_runtime_referenced(self, dim):
        """F2: desktop_presence_runtime is in module_references."""
        assert any(
            "desktop_presence_runtime" in m for m in dim.module_references
        ), "ingress_continuity must reference core.desktop_presence_runtime"

    def test_F3_continuity_legality_authority_referenced(self, dim):
        """F3: unified_continuity_legality_authority is in module_references."""
        assert any(
            "continuity_legality" in m for m in dim.module_references
        ), "ingress_continuity must reference unified_continuity_legality_authority"

    def test_F4_ingress_carrier_context_mentioned_in_evidence(self, dim):
        """F4: evidence mentions ingress_carrier_context."""
        evidence_text = " ".join(dim.evidence).lower()
        assert (
            "ingress_carrier_context" in evidence_text
        ), "ingress_continuity evidence must mention ingress_carrier_context"

    def test_F5_control_session_id_mentioned_in_evidence(self, dim):
        """F5: evidence mentions control_session_id."""
        evidence_text = " ".join(dim.evidence).lower()
        assert "control_session_id" in evidence_text, "ingress_continuity evidence must mention control_session_id"


# ===========================================================================
# Group G — Orchestration/runtime-state-truth coherence
# ===========================================================================


class TestOrchestrationRuntimeTruthCoherence:
    """Group G: orchestration_runtime_truth dimension is coherent."""

    def test_G1_orchestration_runtime_truth_coherent(self, dim):
        """G1: orchestration_runtime_truth dimension is coherent."""
        assert dim.is_coherent is True, f"orchestration_runtime_truth has gaps: {dim.gaps}"

    def test_G2_orchestration_spine_referenced(self, dim):
        """G2: unified_orchestration_spine is in module_references."""
        assert any(
            "orchestration_spine" in m for m in dim.module_references
        ), "orchestration_runtime_truth must reference unified_orchestration_spine"

    def test_G3_routing_explanation_referenced(self, dim):
        """G3: routing_explanation is in module_references."""
        assert any(
            "routing_explanation" in m for m in dim.module_references
        ), "orchestration_runtime_truth must reference routing_explanation"

    def test_G4_evidence_mentions_dispatch_slot_authority(self, dim):
        """G4: evidence mentions dispatch-slot authority (canonical 10-dimension gate)."""
        evidence_text = " ".join(dim.evidence).lower()
        assert (
            "dispatch" in evidence_text and "slot" in evidence_text
        ), "orchestration_runtime_truth evidence must mention dispatch-slot authority"

    def test_G5_routing_observability_referenced(self, dim):
        """G5: routing_observability is in module_references."""
        assert any(
            "routing_observability" in m for m in dim.module_references
        ), "orchestration_runtime_truth must reference routing_observability"


# ===========================================================================
# Group H — Manifestation/operator coherence
# ===========================================================================


class TestManifestationOperatorCoherence:
    """Group H: manifestation_operator dimension is coherent."""

    def test_H1_manifestation_operator_coherent(self, dim):
        """H1: manifestation_operator dimension is coherent."""
        assert dim.is_coherent is True, f"manifestation_operator has gaps: {dim.gaps}"

    def test_H2_operator_surface_referenced(self, dim):
        """H2: operator_surface is in module_references."""
        assert any(
            "operator_surface" in m for m in dim.module_references
        ), "manifestation_operator must reference core.operator_surface"

    def test_H3_evidence_mentions_desktop_shell_state(self, dim):
        """H3: evidence mentions desktop_shell_state (PR-8 V2 field)."""
        evidence_text = " ".join(dim.evidence).lower()
        assert (
            "desktop_shell_state" in evidence_text
        ), "manifestation_operator evidence must mention desktop_shell_state"

    def test_H4_evidence_mentions_presence_tristate(self, dim):
        """H4: evidence mentions presence_tristate (PR-8 V2 field)."""
        evidence_text = " ".join(dim.evidence).lower()
        assert "presence_tristate" in evidence_text, "manifestation_operator evidence must mention presence_tristate"

    def test_H5_evidence_mentions_manifestation_summary(self, dim):
        """H5: evidence mentions manifestation_summary (PR-8 V2 field)."""
        evidence_text = " ".join(dim.evidence).lower()
        assert (
            "manifestation_summary" in evidence_text
        ), "manifestation_operator evidence must mention manifestation_summary"


# ===========================================================================
# Group I — Android truth paths coherence
# ===========================================================================


class TestAndroidTruthPathsCoherence:
    """Group I: android_truth_paths dimension is coherent."""

    def test_I1_android_truth_paths_coherent(self, dim):
        """I1: android_truth_paths dimension is coherent."""
        assert dim.is_coherent is True, f"android_truth_paths has gaps: {dim.gaps}"

    def test_I2_device_state_store_referenced(self, dim):
        """I2: android_device_state_store is in module_references."""
        assert any(
            "android_device_state_store" in m for m in dim.module_references
        ), "android_truth_paths must reference core.android_device_state_store"

    def test_I3_unified_truth_ingress_referenced(self, dim):
        """I3: unified_runtime_truth_ingress is in module_references."""
        assert any(
            "unified_runtime_truth_ingress" in m for m in dim.module_references
        ), "android_truth_paths must reference core.unified_runtime_truth_ingress"

    def test_I4_no_parallel_write_policy_mentioned(self, dim):
        """I4: evidence mentions the no-parallel-write policy."""
        evidence_text = " ".join(dim.evidence).lower()
        assert (
            "no_parallel_write" in evidence_text or "parallel" in evidence_text
        ), "android_truth_paths evidence must mention the no-parallel-write policy"

    def test_I5_operator_ecosystem_path_mentioned(self, dim):
        """I5: evidence mentions android_ecosystem operator path."""
        evidence_text = " ".join(dim.evidence).lower()
        assert (
            "android_ecosystem" in evidence_text or "ecosystem" in evidence_text
        ), "android_truth_paths evidence must mention android_ecosystem operator path"


# ===========================================================================
# Group J — Completion status coherence
# ===========================================================================


class TestCompletionStatusCoherence:
    """Group J: completion_status_coherence dimension is coherent."""

    def test_J1_completion_status_coherence_coherent(self, dim):
        """J1: completion_status_coherence dimension is coherent."""
        assert dim.is_coherent is True, f"completion_status_coherence has gaps: {dim.gaps}"

    def test_J3_evidence_mentions_closure_cap_guard(self, dim):
        """J3: evidence mentions the closure cap guard against false 100% reporting."""
        evidence_text = " ".join(dim.evidence).lower()
        assert (
            "closure" in evidence_text or "cap" in evidence_text or "max_closure" in evidence_text
        ), "completion_status_coherence evidence must mention closure cap/guard"

    def test_J4_evidence_mentions_is_fully_closed(self, dim):
        """J4: evidence mentions is_fully_closed or fully_closed (honest gap reporting)."""
        evidence_text = " ".join(dim.evidence).lower()
        assert (
            "fully_closed" in evidence_text or "is_fully_closed" in evidence_text or "fully closed" in evidence_text
        ), "completion_status_coherence evidence must mention fully_closed state"


# ===========================================================================
# Group K — Overall coherence
# ===========================================================================


class TestOverallCoherence:
    """Group K: overall_coherent is True (all five dimensions coherent)."""

    def test_K1_overall_coherent_true(self, report):
        """K1: overall_coherent is True (all dimensions coherent)."""
        incoherent = [d for d in report.dimensions if not d.is_coherent]
        assert report.overall_coherent is True, (
            f"overall_coherent is False; incoherent dimensions: "
            f"{[d.dimension for d in incoherent]}; gaps: {[d.gaps for d in incoherent]}"
        )

    def test_K2_incoherent_count_zero(self, report):
        """K2: incoherent_count is 0."""
        assert report.incoherent_count == 0, f"incoherent_count={report.incoherent_count}, expected 0"

    def test_K3_summary_non_empty(self, report):
        """K3: summary is a non-empty string."""
        assert isinstance(report.summary, str) and len(report.summary) > 0

    def test_K4_summary_mentions_coherent(self, report):
        """K4: summary mentions coherent status."""
        lower = report.summary.lower()
        assert "coherent" in lower or "一致" in report.summary, "summary must mention coherent status"


# ===========================================================================
# Group L — JSON serialisation
# ===========================================================================


class TestJsonSerialisation:
    """Group L: V2ConsolidationCoherenceReport.to_dict() is JSON-serialisable."""

    def test_L1_to_dict_returns_dict(self, report):
        """L1: to_dict() returns a dict."""
        assert isinstance(report.to_dict(), dict)

    def test_L2_to_dict_json_serialisable(self, report):
        """L2: to_dict() produces a JSON-serialisable structure."""
        d = report.to_dict()
        json.dumps(d)  # must not raise

    def test_L3_to_dict_has_required_keys(self, report):
        """L3: to_dict() has all required top-level keys."""
        d = report.to_dict()
        for key in (
            "report_id",
            "generated_at",
            "authority",
            "sentinel",
            "dimensions",
            "overall_coherent",
            "incoherent_count",
            "summary",
        ):
            assert key in d, f"Key {key!r} missing from to_dict()"


# ===========================================================================
# Group M — Singleton helpers
# ===========================================================================


# ===========================================================================
# Group N — system_completion_status integration
# ===========================================================================


class TestSystemCompletionStatusIntegration:
    """Group N-P: system_completion_status includes v2_consolidation_coherence."""

    def test_N1_system_completion_status_has_v2_coherence_field(self, status):
        """N1: SystemCompletionStatus has v2_consolidation_coherence field."""
        assert hasattr(status, "v2_consolidation_coherence")

    def test_N2_v2_coherence_field_is_dict(self, status):
        """N2: v2_consolidation_coherence is a dict."""
        assert isinstance(status.v2_consolidation_coherence, dict)

    def test_O1_to_dict_includes_v2_consolidation_coherence(self, status):
        """O1: to_dict() includes v2_consolidation_coherence key."""
        d = status.to_dict()
        assert "v2_consolidation_coherence" in d

    def test_O2_to_dict_v2_coherence_is_dict(self, status):
        """O2: to_dict()['v2_consolidation_coherence'] is a dict."""
        d = status.to_dict()
        assert isinstance(d["v2_consolidation_coherence"], dict)

    def test_P1_status_alignment_has_v2_consolidation_key(self, status):
        """P1: status_alignment includes v2_consolidation_coherence_complete key."""
        assert "v2_consolidation_coherence_complete" in status.status_alignment

    def test_P2_v2_consolidation_coherence_complete_is_bool(self, status):
        """P2: status_alignment['v2_consolidation_coherence_complete'] is bool."""
        val = status.status_alignment.get("v2_consolidation_coherence_complete")
        assert isinstance(val, bool)


# ===========================================================================
# Group Q — PR-10 V2 sentinel
# ===========================================================================


# ===========================================================================
# Group R — No detached architecture
# ===========================================================================


# ===========================================================================
# Group S — Android state only via V2 truth paths
# ===========================================================================


class TestAndroidStateViaV2TruthPaths:
    """Group S: Android-originated state flows only through V2 truth paths."""

    def test_S1_unified_runtime_truth_ingress_has_no_parallel_write_policy(self):
        """S1: unified_runtime_truth_ingress exports no-parallel-write policy."""
        from core.unified_runtime_truth_ingress import (
            NO_PARALLEL_WRITE_TO_CANONICAL_STATE_POLICY,
        )

        assert isinstance(NO_PARALLEL_WRITE_TO_CANONICAL_STATE_POLICY, str)
        assert len(NO_PARALLEL_WRITE_TO_CANONICAL_STATE_POLICY) > 10

    def test_S2_android_device_state_store_has_authority_sentinel(self):
        """S2: android_device_state_store exports ANDROID_DEVICE_STATE_STORE_AUTHORITY."""
        from core.android_device_state_store import ANDROID_DEVICE_STATE_STORE_AUTHORITY

        assert isinstance(ANDROID_DEVICE_STATE_STORE_AUTHORITY, str)
        assert len(ANDROID_DEVICE_STATE_STORE_AUTHORITY) > 10


# ===========================================================================
# Group T — Summary mentions PR-10 V2 coherence
# ===========================================================================


# ===========================================================================
# Group U-Y — Completeness review architecture_structure changes
# ===========================================================================


class TestCompletenessReviewArchitectureStructure:
    """Group U-Y: completeness review architecture_structure reflects consolidation."""

    def test_V1_architecture_structure_no_gaps(self, arch_entry):
        """V1: architecture_structure has no gap_items."""
        assert arch_entry.gap_items == [], f"architecture_structure must have no gaps; found: {arch_entry.gap_items}"

    def test_W1_completed_items_mention_consolidation_modules(self, arch_entry):
        """W1: completed_items mention PR-7/8/9 V2 consolidation modules."""
        completed_text = " ".join(arch_entry.completed_items).lower()
        assert (
            "consolidation" in completed_text
            or "pr-7" in completed_text
            or "pr-8" in completed_text
            or "pr-9" in completed_text
        ), "architecture_structure completed_items must mention consolidation modules"

    def test_Y1_test_references_include_pr10v2_test(self, arch_entry):
        """Y1: architecture_structure test_references include PR-10 V2 coherence test."""
        assert any(
            "pr10v2" in ref.lower() or "consolidation_coherence" in ref.lower() for ref in arch_entry.test_references
        ), ("architecture_structure test_references must include " "test_pr10v2_final_consolidation_coherence.py")
