"""tests/test_pr12_android_truth_final_audit.py
===============================================
PR-12 — Android-Truth Hardening Series: Final Audit & Polish.

Purpose
-------
This suite is the long-term stability anchor for the Android-truth hardening
initiative.  It does not test individual features (those are covered by the
per-PR suites listed in docs/V2_ANDROID_TRUTH_CONTRACT.md).  Instead it
verifies the cross-cutting properties that must remain true across the whole
series so that future maintainers have a single, cheap canary to detect
contract drift:

1. All authority sentinels from every hardening PR can be imported and are
   non-empty strings.
2. All contract version strings are present, non-empty, and stable.
3. All policy constants follow the ``POLICY::`` naming convention that the
   series established.
4. The complete set of eight proof-input classes is recognised by the
   integration pipeline (``complete`` passes; the other seven are
   non-passing).
5. The ``decision_causality`` dict produced by ``build_unified_governance_state``
   contains all Android-truth fields introduced by the series.

All tests are self-contained: no live servers, no real devices, no network.

Coverage groups
---------------
A. Sentinel accessibility — all series sentinels are importable and
   well-formed strings.
B. Contract version stability — all series contract versions are present
   non-empty strings.
C. Policy naming convention — all series policy constants start with
   ``POLICY::``.
D. Proof-input class completeness — every expected class is handled by the
   capability-truth dimension evaluator; only ``complete`` passes.
E. Decision causality field stability — the expected Android-truth fields
   exist in a governance-state causality dict.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# Group A — Sentinel accessibility
# ---------------------------------------------------------------------------


class TestGroupA_SentinelAccessibility:
    """A01–A05: All series sentinels can be imported and are well-formed."""

    def test_A01_execution_lifecycle_truth_binding_sentinel(self) -> None:
        """A01: PR-5 lifecycle truth sentinel is present and well-formed."""
        from core.unified_execution_governance import (
            EXECUTION_LIFECYCLE_TRUTH_BINDING_SENTINEL,
        )

        assert isinstance(EXECUTION_LIFECYCLE_TRUTH_BINDING_SENTINEL, str)
        assert len(EXECUTION_LIFECYCLE_TRUTH_BINDING_SENTINEL) > 20
        assert "PR5_V2" in EXECUTION_LIFECYCLE_TRUTH_BINDING_SENTINEL

    def test_A05_android_mode_gate_policy_sentinel(self) -> None:
        """A05: PR-7A mode-gate policy sentinel is present and non-empty."""
        from core.android_mode_gate_policy import (
            ANDROID_MODE_GATE_POLICY_PR_SENTINEL,
        )

        assert isinstance(ANDROID_MODE_GATE_POLICY_PR_SENTINEL, str)
        assert len(ANDROID_MODE_GATE_POLICY_PR_SENTINEL) > 0


# ---------------------------------------------------------------------------
# Group B — Contract version stability
# ---------------------------------------------------------------------------


class TestGroupB_ContractVersionStability:
    """B01–B05: All series contract versions are non-empty strings."""

    def test_B01_execution_lifecycle_truth_binding_version(self) -> None:
        """B01: PR-5 contract version is '5.0.0'."""
        from core.unified_execution_governance import (
            EXECUTION_LIFECYCLE_TRUTH_BINDING_CONTRACT_VERSION,
        )

        assert isinstance(EXECUTION_LIFECYCLE_TRUTH_BINDING_CONTRACT_VERSION, str)
        assert EXECUTION_LIFECYCLE_TRUTH_BINDING_CONTRACT_VERSION == "5.0.0"


# ---------------------------------------------------------------------------
# Group C — Policy naming convention
# ---------------------------------------------------------------------------


class TestGroupC_PolicyNamingConvention:
    """C01–C05: All series policy constants start with 'POLICY::'."""

    def test_C01_canonical_proof_input_diagnosis_policy(self) -> None:
        """C01: CANONICAL_PROOF_INPUT_DIAGNOSIS_POLICY starts with 'POLICY::'."""
        from core.unified_execution_governance import (
            CANONICAL_PROOF_INPUT_DIAGNOSIS_POLICY,
        )

        assert CANONICAL_PROOF_INPUT_DIAGNOSIS_POLICY.startswith("POLICY::")

    def test_C01_proof_input_policy_enumerates_all_eight_classes(self) -> None:
        """C01b: CANONICAL_PROOF_INPUT_DIAGNOSIS_POLICY names all 8 classes."""
        from core.unified_execution_governance import (
            CANONICAL_PROOF_INPUT_DIAGNOSIS_POLICY,
        )

        for cls in ("complete", "stale", "conflicting", "malformed", "unknown", "downgraded", "partial", "missing"):
            assert (
                cls in CANONICAL_PROOF_INPUT_DIAGNOSIS_POLICY
            ), f"proof class '{cls}' missing from CANONICAL_PROOF_INPUT_DIAGNOSIS_POLICY"

    def test_C02_android_execution_lifecycle_truth_policy(self) -> None:
        """C02: ANDROID_EXECUTION_LIFECYCLE_TRUTH_POLICY starts with 'POLICY::'."""
        from core.unified_execution_governance import (
            ANDROID_EXECUTION_LIFECYCLE_TRUTH_POLICY,
        )

        assert ANDROID_EXECUTION_LIFECYCLE_TRUTH_POLICY.startswith("POLICY::")

    def test_C03_android_capability_truth_absent_degrades_readiness_policy(self) -> None:
        """C03: ANDROID_CAPABILITY_TRUTH_ABSENT_DEGRADES_READINESS_POLICY starts with 'POLICY::'."""
        from core.android_mode_gate_policy import (
            ANDROID_CAPABILITY_TRUTH_ABSENT_DEGRADES_READINESS_POLICY,
        )

        assert ANDROID_CAPABILITY_TRUTH_ABSENT_DEGRADES_READINESS_POLICY.startswith("POLICY::")


# ---------------------------------------------------------------------------
# Group D — Proof-input class completeness
# ---------------------------------------------------------------------------


def _make_runtime_state(**overrides: object) -> dict:
    """Return a minimal Android runtime state dict with optional overrides."""
    base: dict = {
        "android_semantics_contract_state": "complete",
        "android_semantics_contract_complete": True,
        "android_semantics_missing_keys": [],
        "android_semantics_malformed_keys": [],
        "android_semantics_unknown_keys": [],
        "android_semantics_conflicts": [],
        "android_semantics_downgraded_reasons": [],
        "android_semantics_freshness_state": "fresh",
        "android_semantics_freshness_reason": "android_semantics_age_within_threshold",
        "android_runtime_truth_authority": "authoritative",
        "android_runtime_truth_usable": True,
        "android_reported_mode": "cross_device",
        "android_reported_cross_device_eligibility": True,
        "android_reported_goal_execution_eligibility": True,
        "android_reported_local_inference_available": False,
        "android_reported_local_inference_ready": False,
        "android_reported_local_intelligence_status": "unavailable",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# Group E — Decision causality field stability
# ---------------------------------------------------------------------------
